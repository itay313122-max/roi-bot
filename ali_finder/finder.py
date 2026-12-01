"""Video/photo (Instagram/TikTok) -> product identification -> best-matching AliExpress products.

Pipeline:
  1. download video (yt-dlp) + caption
  2. extract many frames, keep the sharpest ones
  3. vision model identifies the product, picks the clearest frame, writes search queries
  4. candidates from: AliExpress Affiliate API (several queries) + Google Lens image search (SerpAPI)
  5. vision model visually compares every candidate image to the video frame and scores it
  6. results sorted by visual match, then orders
"""
import base64
import glob
import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests
import yt_dlp
from dotenv import load_dotenv
from groq import Groq
from PIL import Image, ImageFilter, ImageStat

load_dotenv()
VISION_MODEL = os.getenv("VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
MAX_IMAGES_PER_CALL = 5  # Groq vision limit
_groq = None


def groq():
    global _groq
    if _groq is None:
        _groq = Groq(api_key=os.environ["GROQ_API_KEY"])
    return _groq


# ---------- helpers ----------
def _jpeg_b64(img: Image.Image, max_side: int = 768) -> str:
    img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def _img_part(img: Image.Image) -> dict:
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{_jpeg_b64(img)}"}}


def _ask_json(content: list, max_tokens: int = 600):
    resp = groq().chat.completions.create(
        model=VISION_MODEL, messages=[{"role": "user", "content": content}],
        max_tokens=max_tokens, temperature=0.1,
        response_format={"type": "json_object"})
    return json.loads(resp.choices[0].message.content)


def _fetch_image(url: str):
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        return Image.open(io.BytesIO(r.content)).convert("RGB")
    except Exception:
        return None


# ---------- 1-2. video -> frames ----------
def download_video(url: str, workdir: str) -> tuple[str, str]:
    opts = {"outtmpl": os.path.join(workdir, "video.%(ext)s"), "format": "mp4/best",
            "quiet": True, "noplaylist": True}
    if os.getenv("YTDLP_COOKIES"):  # cookies.txt for Instagram login-walled posts
        opts["cookiefile"] = os.getenv("YTDLP_COOKIES")
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = glob.glob(os.path.join(workdir, "video.*"))
    if not files:
        raise RuntimeError("ההורדה נכשלה")
    caption = " ".join(filter(None, [info.get("title"), info.get("description"),
                                     " ".join(info.get("tags") or [])]))[:800]
    return files[0], caption


def _sharpness(img: Image.Image) -> float:
    return ImageStat.Stat(img.convert("L").filter(ImageFilter.FIND_EDGES)).var[0]


def extract_frames(video_path: str, workdir: str, sample: int = 12, keep: int = 4) -> list[Image.Image]:
    """Sample frames evenly, drop blurry/dark ones, keep the sharpest `keep` (in time order)."""
    dur = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", video_path],
        capture_output=True, text=True).stdout.strip() or 10)
    frames = []
    for i in range(sample):
        out = os.path.join(workdir, f"f{i}.jpg")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * (i + 0.5) / sample:.2f}",
                        "-i", video_path, "-frames:v", "1", "-q:v", "2", out])
        if os.path.exists(out):
            img = Image.open(out).convert("RGB")
            if ImageStat.Stat(img.convert("L")).mean[0] > 25:  # skip black frames
                frames.append((i, _sharpness(img), img))
    best = sorted(frames, key=lambda f: -f[1])[:keep]
    return [f[2] for f in sorted(best, key=lambda f: f[0])]


# ---------- 3. identify ----------
IDENTIFY_PROMPT = """These are {n} frames (numbered 0..{last}) from a short social-media video promoting a product.
Identify the MAIN product being sold. Be very specific (type, shape, color, material, mechanism, distinctive features).
Reply with JSON only:
{{
  "product_he": "short product name in Hebrew",
  "description_he": "one sentence in Hebrew: what it is and what it does",
  "visual_details": "precise English description of how the product looks, for visual matching",
  "best_frame": <index of the frame where the product is most clearly and fully visible>,
  "queries": ["4 English AliExpress-style search queries, from most specific to more general, 3-7 words each"]
}}
Caption/hashtags of the video (may help, may be noise): {caption}"""


def identify_product(frames: list[Image.Image], caption: str = "") -> dict:
    frames = frames[:MAX_IMAGES_PER_CALL]
    content = [_img_part(f) for f in frames]
    content.append({"type": "text", "text": IDENTIFY_PROMPT.format(
        n=len(frames), last=len(frames) - 1, caption=caption or "(none)")})
    data = _ask_json(content)
    bf = data.get("best_frame", len(frames) // 2)
    data["best_frame"] = bf if isinstance(bf, int) and 0 <= bf < len(frames) else len(frames) // 2
    data["queries"] = [q for q in data.get("queries", []) if isinstance(q, str) and q.strip()][:4]
    return data


# ---------- 4. candidates ----------
def aliexpress_search_url(query: str) -> str:
    return ("https://www.aliexpress.com/w/wholesale-" + urllib.parse.quote(query.replace(" ", "-"))
            + ".html?SortType=total_tranpro_desc")


def _ali_call(method: str, **extra) -> dict:
    key, secret = os.getenv("ALI_APP_KEY"), os.getenv("ALI_APP_SECRET")
    params = {"app_key": key, "method": method, "timestamp": str(int(time.time() * 1000)),
              "sign_method": "md5", "v": "2.0", "format": "json", **extra}
    if os.getenv("ALI_TRACKING_ID"):
        params["tracking_id"] = os.getenv("ALI_TRACKING_ID")
    raw = secret + "".join(f"{k}{params[k]}" for k in sorted(params)) + secret
    params["sign"] = hashlib.md5(raw.encode()).hexdigest().upper()
    return requests.get("https://api-sg.aliexpress.com/sync", params=params, timeout=20).json()


def affiliate_search(query: str, limit: int = 10) -> list[dict]:
    if not (os.getenv("ALI_APP_KEY") and os.getenv("ALI_APP_SECRET")):
        return []
    try:
        data = _ali_call("aliexpress.affiliate.product.query", keywords=query, page_size=str(limit),
                         sort="LAST_VOLUME_DESC", target_currency="USD", target_language="EN",
                         ship_to_country=os.getenv("ALI_SHIP_TO", "IL"))
        items = data["aliexpress_affiliate_product_query_response"]["resp_result"]["result"]["products"]["product"]
    except Exception:
        return []
    return [{
        "id": str(p.get("product_id")),
        "title": (p.get("product_title") or "")[:90],
        "price": p.get("target_sale_price") or p.get("sale_price"),
        "orders": int(p.get("lastest_volume") or 0),
        "rating": p.get("evaluate_rate"),
        "url": p.get("promotion_link") or p.get("product_detail_url"),
        "image": p.get("product_main_image_url"),
        "source": "api",
    } for p in items]


def _public_image_url(img: Image.Image) -> str | None:
    """Upload the frame to imgbb so Google Lens can see it."""
    key = os.getenv("IMGBB_API_KEY")
    if not key:
        return None
    try:
        r = requests.post("https://api.imgbb.com/1/upload", params={"key": key, "expiration": 600},
                          data={"image": _jpeg_b64(img, 1024)}, timeout=30).json()
        return r["data"]["url"]
    except Exception:
        return None


def lens_search(img: Image.Image, limit: int = 15) -> list[dict]:
    """Visual search with Google Lens (SerpAPI), keep only AliExpress results."""
    key = os.getenv("SERPAPI_KEY")
    url = _public_image_url(img) if key else None
    if not url:
        return []
    try:
        data = requests.get("https://serpapi.com/search.json", timeout=60, params={
            "engine": "google_lens", "url": url, "api_key": key, "q": "aliexpress"}).json()
    except Exception:
        return []
    out = []
    for m in data.get("visual_matches", []):
        link = m.get("link", "")
        if "aliexpress." not in link:
            continue
        pid = link.split("/item/")[-1].split(".html")[0] if "/item/" in link else link
        price = (m.get("price") or {}).get("extracted_value")
        out.append({"id": pid, "title": m.get("title", "")[:90], "price": price, "orders": 0,
                    "rating": None, "url": link, "image": m.get("thumbnail"), "source": "lens"})
    return out[:limit]


def _to_affiliate(urls: list[str]) -> dict:
    """Convert plain AliExpress links into affiliate links (if API keys present)."""
    if not (urls and os.getenv("ALI_APP_KEY") and os.getenv("ALI_TRACKING_ID")):
        return {}
    try:
        data = _ali_call("aliexpress.affiliate.link.generate", promotion_link_type="0",
                         source_values=",".join(urls))
        links = data["aliexpress_affiliate_link_generate_response"]["resp_result"]["result"]["promotion_links"]["promotion_link"]
        return {l["source_value"]: l["promotion_link"] for l in links}
    except Exception:
        return {}


# ---------- 5. visual re-ranking ----------
RANK_PROMPT = """Image 0 is a product seen in a video. Target product: {details}
Images 1..{n} are AliExpress listings. For each listing, score 0-10 how likely it is the SAME product
(same type, shape, design, mechanism; color variants are OK). 10 = identical, 5 = similar category, 0 = different.
Reply JSON only: {{"scores": [<score for image 1>, ..., <score for image {n}>]}}"""


def _rank_batch(target: Image.Image, details: str, batch: list[dict]) -> list[float]:
    imgs = [c["_img"] for c in batch]
    content = [_img_part(target)] + [_img_part(i) for i in imgs]
    content.append({"type": "text", "text": RANK_PROMPT.format(details=details, n=len(imgs))})
    try:
        scores = _ask_json(content, 200).get("scores", [])
        return [float(s) for s in scores][:len(imgs)] + [0.0] * (len(imgs) - len(scores))
    except Exception:
        return [0.0] * len(imgs)


def rerank(target: Image.Image, details: str, candidates: list[dict]) -> list[dict]:
    with ThreadPoolExecutor(8) as ex:
        imgs = list(ex.map(lambda c: _fetch_image(c["image"]) if c.get("image") else None, candidates))
    cands = [dict(c, _img=i) for c, i in zip(candidates, imgs) if i is not None]
    step = MAX_IMAGES_PER_CALL - 1
    batches = [cands[i:i + step] for i in range(0, len(cands), step)]
    with ThreadPoolExecutor(4) as ex:
        all_scores = list(ex.map(lambda b: _rank_batch(target, details, b), batches))
    for b, scores in zip(batches, all_scores):
        for c, s in zip(b, scores):
            c["score"] = s
    for c in cands:
        c.pop("_img", None)
    return sorted(cands, key=lambda c: (-c.get("score", 0), -c.get("orders", 0)))


# ---------- main entry ----------
def find_from_frames(frames: list[Image.Image], caption: str = "", min_score: float = 6) -> dict:
    product = identify_product(frames, caption)
    target = frames[product["best_frame"]]
    queries = product["queries"]

    with ThreadPoolExecutor(6) as ex:
        api_jobs = [ex.submit(affiliate_search, q) for q in queries]
        lens_job = ex.submit(lens_search, target)
        candidates = lens_job.result() + [p for j in api_jobs for p in j.result()]

    seen, unique = set(), []
    for c in candidates:
        if c["id"] not in seen:
            seen.add(c["id"])
            unique.append(c)

    ranked = rerank(target, product.get("visual_details", product.get("product_he", "")), unique[:32]) if unique else []
    good = [c for c in ranked if c.get("score", 0) >= min_score]

    aff = _to_affiliate([c["url"] for c in good if c["source"] == "lens"][:10])
    for c in good:
        c["url"] = aff.get(c["url"], c["url"])

    buf = io.BytesIO()
    target.save(buf, "JPEG", quality=90)
    product.update(products=good[:6], near=[c for c in ranked if c not in good][:3] if not good else [],
                   search_links=[(q, aliexpress_search_url(q)) for q in queries[:3]],
                   frame=buf.getvalue())
    return product


def find_on_aliexpress(video_url: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        video, caption = download_video(video_url, tmp)
        frames = extract_frames(video, tmp)
    if not frames:
        raise RuntimeError("לא הצלחתי לחלץ תמונות מהסרטון")
    return find_from_frames(frames, caption)


def find_from_video_file(path: str, caption: str = "") -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        frames = extract_frames(path, tmp)
    if not frames:
        raise RuntimeError("לא הצלחתי לחלץ תמונות מהסרטון")
    return find_from_frames(frames, caption)


def find_from_image_bytes(data: bytes, caption: str = "") -> dict:
    return find_from_frames([Image.open(io.BytesIO(data)).convert("RGB")], caption)


if __name__ == "__main__":
    import sys
    r = find_on_aliexpress(sys.argv[1])
    r.pop("frame")
    print(json.dumps(r, ensure_ascii=False, indent=2))

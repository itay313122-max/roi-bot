"""Video (Instagram/TikTok) -> product identification -> AliExpress links."""
import base64
import glob
import hashlib
import json
import os
import subprocess
import tempfile
import time
import urllib.parse

import requests
import yt_dlp
from dotenv import load_dotenv
from groq import Groq

load_dotenv()
VISION_MODEL = os.getenv("VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
_groq = Groq(api_key=os.getenv("GROQ_API_KEY"))

PROMPT = """These are frames from a short social-media video that promotes a product.
Identify the main product being sold/shown. Reply with JSON only:
{
  "product_he": "short product name in Hebrew",
  "description_he": "one sentence in Hebrew: what it is and what it does",
  "queries": ["3 short English search queries as a seller would title it on AliExpress, most specific first"]
}
Use the caption as a hint if helpful: """


def download_video(url: str, workdir: str) -> tuple[str, str]:
    """Download the video; return (path, caption)."""
    opts = {
        "outtmpl": os.path.join(workdir, "video.%(ext)s"),
        "format": "mp4/best",
        "quiet": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = glob.glob(os.path.join(workdir, "video.*"))
    if not files:
        raise RuntimeError("ההורדה נכשלה")
    caption = " ".join(filter(None, [info.get("title"), info.get("description")]))[:500]
    return files[0], caption


def extract_frames(video_path: str, workdir: str, count: int = 4) -> list[str]:
    """Grab `count` evenly spaced frames."""
    dur = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", video_path],
        capture_output=True, text=True).stdout.strip() or 10)
    frames = []
    for i in range(count):
        t = dur * (i + 1) / (count + 1)
        out = os.path.join(workdir, f"f{i}.jpg")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(t), "-i", video_path,
                        "-frames:v", "1", "-vf", "scale=768:-2", out])
        if os.path.exists(out):
            frames.append(out)
    return frames


def identify_product(frames: list[str], caption: str = "") -> dict:
    content = []
    for f in frames:
        b64 = base64.b64encode(open(f, "rb").read()).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    content.append({"type": "text", "text": PROMPT + (caption or "(none)")})
    resp = _groq.chat.completions.create(
        model=VISION_MODEL, messages=[{"role": "user", "content": content}],
        max_tokens=400, temperature=0.2)
    text = resp.choices[0].message.content
    text = text[text.find("{"): text.rfind("}") + 1]
    return json.loads(text)


def aliexpress_search_url(query: str) -> str:
    return "https://www.aliexpress.com/w/wholesale-" + urllib.parse.quote(query.replace(" ", "-")) + ".html?SortType=total_tranpro_desc"


def affiliate_search(query: str, limit: int = 5) -> list[dict]:
    """Real products via the official AliExpress Affiliate API (optional; needs keys)."""
    key, secret = os.getenv("ALI_APP_KEY"), os.getenv("ALI_APP_SECRET")
    if not key or not secret:
        return []
    params = {
        "app_key": key, "method": "aliexpress.affiliate.product.query",
        "timestamp": str(int(time.time() * 1000)), "sign_method": "md5", "v": "2.0",
        "format": "json", "keywords": query, "page_size": str(limit),
        "sort": "LAST_VOLUME_DESC", "target_currency": "USD", "target_language": "EN",
        "ship_to_country": os.getenv("ALI_SHIP_TO", "IL"),
    }
    if os.getenv("ALI_TRACKING_ID"):
        params["tracking_id"] = os.getenv("ALI_TRACKING_ID")
    raw = secret + "".join(f"{k}{params[k]}" for k in sorted(params)) + secret
    params["sign"] = hashlib.md5(raw.encode()).hexdigest().upper()
    try:
        data = requests.get("https://api-sg.aliexpress.com/sync", params=params, timeout=20).json()
        resp = data["aliexpress_affiliate_product_query_response"]["resp_result"]["result"]
        items = resp["products"]["product"]
    except Exception:
        return []
    return [{
        "title": p.get("product_title", "")[:90],
        "price": p.get("target_sale_price") or p.get("sale_price"),
        "orders": p.get("lastest_volume"),
        "url": p.get("promotion_link") or p.get("product_detail_url"),
        "image": p.get("product_main_image_url"),
    } for p in items]


def find_on_aliexpress(video_url: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        video, caption = download_video(video_url, tmp)
        frames = extract_frames(video, tmp)
        if not frames:
            raise RuntimeError("לא הצלחתי לחלץ תמונות מהסרטון")
        product = identify_product(frames, caption)
        best_frame = open(frames[len(frames) // 2], "rb").read()
    queries = product.get("queries", [])[:3]
    product["search_links"] = [(q, aliexpress_search_url(q)) for q in queries]
    product["products"] = affiliate_search(queries[0]) if queries else []
    product["frame"] = best_frame
    return product


if __name__ == "__main__":
    import sys
    r = find_on_aliexpress(sys.argv[1])
    r.pop("frame")
    print(json.dumps(r, ensure_ascii=False, indent=2))

"""Telegram bot: send an Instagram/TikTok link, a video, or a photo -> AliExpress matches."""
import asyncio
import html
import io
import os
import re
import tempfile

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from finder import find_from_image_bytes, find_from_video_file, find_on_aliexpress

load_dotenv()
URL_RE = re.compile(r"https?://\S*(tiktok\.com|instagram\.com|youtube\.com/shorts|facebook\.com|fb\.watch)\S*", re.I)
_cache: dict[str, dict] = {}


def _stars(score: float) -> str:
    return "🟢" if score >= 8 else "🟡"


def format_result(r: dict) -> str:
    e = html.escape
    lines = [f"🛍 <b>{e(r.get('product_he', 'מוצר'))}</b>", e(r.get("description_he", "")), ""]
    if r["products"]:
        lines.append("✅ <b>התאמות באלי אקספרס</b> (🟢 כמעט בטוח · 🟡 דומה מאוד):")
        for i, p in enumerate(r["products"], 1):
            meta = [f"${p['price']}" if p.get("price") else None,
                    f"{p['orders']:,} הזמנות" if p.get("orders") else None,
                    f"⭐ {p['rating']}" if p.get("rating") else None]
            lines.append(f"{i}. {_stars(p['score'])} <a href=\"{e(p['url'])}\">{e(p['title'])}</a>")
            if any(meta):
                lines.append("    " + " · ".join(m for m in meta if m))
        lines.append("")
    elif r.get("near"):
        lines.append("🤔 <b>לא מצאתי התאמה ודאית. הכי קרובים:</b>")
        for p in r["near"]:
            lines.append(f"• <a href=\"{e(p['url'])}\">{e(p['title'])}</a>")
        lines.append("")
    lines.append("🔎 <b>חיפוש ידני (לפי הכי נמכר):</b>")
    for q, link in r["search_links"]:
        lines.append(f"• <a href=\"{e(link)}\">{e(q)}</a>")
    return "\n".join(lines)


async def _reply(update: Update, r: dict):
    await update.message.reply_photo(io.BytesIO(r["frame"]), caption="זה המוצר שזיהיתי 👇")
    await update.message.reply_text(format_result(r), parse_mode="HTML", disable_web_page_preview=True)


async def _run(update: Update, fn, *args, key: str | None = None):
    if key and key in _cache:
        return await _reply(update, _cache[key])
    msg = await update.message.reply_text("⏳ מנתח ומחפש באלי אקספרס... (עד דקה)")
    try:
        r = await asyncio.to_thread(fn, *args)
    except Exception as ex:
        await msg.edit_text(f"❌ לא הצלחתי: {ex}\nאפשר לנסות לשלוח את הסרטון עצמו או צילום מסך.")
        return
    if key:
        _cache[key] = r
    await msg.delete()
    await _reply(update, r)


async def start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "שלחו לי אחד מאלה ואמצא את המוצר באלי אקספרס 🛒\n"
        "• קישור לסרטון טיקטוק / אינסטגרם\n• את הסרטון עצמו\n• צילום מסך של המוצר")


async def on_text(update: Update, _: ContextTypes.DEFAULT_TYPE):
    m = URL_RE.search(update.message.text or "")
    if not m:
        return await update.message.reply_text("שלחו קישור, סרטון או צילום מסך 🙏")
    url = m.group(0).split("?")[0]
    await _run(update, find_on_aliexpress, m.group(0), key=url)


async def on_video(update: Update, _: ContextTypes.DEFAULT_TYPE):
    v = update.message.video or update.message.document
    f = await v.get_file()
    tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    await f.download_to_drive(tmp.name)
    try:
        await _run(update, find_from_video_file, tmp.name, update.message.caption or "")
    finally:
        os.unlink(tmp.name)


async def on_photo(update: Update, _: ContextTypes.DEFAULT_TYPE):
    f = await update.message.photo[-1].get_file()
    data = bytes(await f.download_as_bytearray())
    await _run(update, find_from_image_bytes, data, update.message.caption or "")


def main():
    app = Application.builder().token(os.environ["ALI_BOT_TOKEN"]).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, on_video))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()

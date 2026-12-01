"""Telegram bot: send an Instagram/TikTok link, get AliExpress links."""
import asyncio
import io
import os
import re

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from finder import find_on_aliexpress

load_dotenv()
URL_RE = re.compile(r"https?://\S*(tiktok\.com|instagram\.com)\S*", re.I)


def format_result(r: dict) -> str:
    lines = [f"🛍 *{r.get('product_he', 'מוצר')}*", r.get("description_he", ""), ""]
    if r["products"]:
        lines.append("🔥 *מוצרים מתאימים באלי אקספרס:*")
        for i, p in enumerate(r["products"], 1):
            lines.append(f"{i}. [{p['title']}]({p['url']}) — ${p['price']} · {p['orders'] or 0} הזמנות")
        lines.append("")
    lines.append("🔎 *חיפושים באלי אקספרס (ממוין לפי הכי נמכר):*")
    for q, link in r["search_links"]:
        lines.append(f"• [{q}]({link})")
    return "\n".join(lines)


async def start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("שלחו לי קישור לסרטון מטיקטוק או אינסטגרם ואמצא את המוצר באלי אקספרס 🛒")


async def handle(update: Update, _: ContextTypes.DEFAULT_TYPE):
    m = URL_RE.search(update.message.text or "")
    if not m:
        await update.message.reply_text("שלחו קישור לסרטון מטיקטוק או אינסטגרם 🙏")
        return
    msg = await update.message.reply_text("⏳ מוריד ומנתח את הסרטון...")
    try:
        r = await asyncio.to_thread(find_on_aliexpress, m.group(0))
    except Exception as e:
        await msg.edit_text(f"❌ לא הצלחתי לעבד את הסרטון: {e}")
        return
    await msg.delete()
    await update.message.reply_photo(io.BytesIO(r["frame"]), caption="זה המוצר שזיהיתי 👇")
    await update.message.reply_text(format_result(r), parse_mode="Markdown", disable_web_page_preview=True)


def main():
    app = Application.builder().token(os.environ["ALI_BOT_TOKEN"]).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle))
    app.run_polling()


if __name__ == "__main__":
    main()

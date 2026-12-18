import os
import re
import shutil
import asyncio
import logging
import tempfile
import time

import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("yt-bot")

# ---------- Config ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
MAX_DURATION = int(os.getenv("MAX_DURATION", "1800"))     # ثانیه (پیش‌فرض ۳۰ دقیقه)
COOLDOWN = int(os.getenv("COOLDOWN", "10"))
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").replace(" ", "").split(",") if x}
MAX_BYTES = 49 * 1024 * 1024                              # سقف آپلود بات تلگرام ~۵۰MB

COOKIES_PATH = None
if os.getenv("YT_COOKIES"):                               # متن کامل cookies.txt (اختیاری)
    COOKIES_PATH = "/tmp/yt_cookies.txt"
    with open(COOKIES_PATH, "w") as f:
        f.write(os.environ["YT_COOKIES"])

URL_RE = re.compile(r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/\S+", re.I)
slots = asyncio.Semaphore(2)                              # حداکثر ۲ دانلود همزمان


# ---------- yt-dlp ----------
def base_opts():
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
    if COOKIES_PATH:
        o["cookiefile"] = COOKIES_PATH
    return o


def get_info(url: str):
    with yt_dlp.YoutubeDL(base_opts()) as y:
        return y.extract_info(url, download=False)


def download(url: str, choice: str, outdir: str):
    o = base_opts()
    o["outtmpl"] = os.path.join(outdir, "%(id)s.%(ext)s")
    o["max_filesize"] = MAX_BYTES
    if choice == "mp3":
        o["format"] = "bestaudio[ext=m4a]/bestaudio/best"
        o["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}
        ]
    else:
        h = int(choice)
        o["format"] = (
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"best[height<={h}][ext=mp4]/best[height<={h}]"
        )
        o["merge_output_format"] = "mp4"
    with yt_dlp.YoutubeDL(o) as y:
        info = y.extract_info(url, download=True)
    files = [os.path.join(outdir, f) for f in os.listdir(outdir)]
    return info, (max(files, key=os.path.getsize) if files else None)


def fmt_duration(sec) -> str:
    sec = int(sec or 0)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def friendly_error(e: Exception) -> str:
    t = str(e)
    if "Sign in to confirm" in t or "not a bot" in t:
        return "یوتیوب IP سرور رو به‌عنوان ربات شناخته. باید کوکی (YT_COOKIES) تنظیم بشه."
    if "Private video" in t or "members-only" in t:
        return "این ویدیو خصوصیه یا فقط برای اعضاست."
    if "unavailable" in t.lower():
        return "این ویدیو در دسترس نیست."
    return f"خطا: {type(e).__name__}"


# ---------- Telegram ----------
def allowed(update: Update) -> bool:
    return not ALLOWED or update.effective_user.id in ALLOWED


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "سلام! لینک ویدیوی یوتیوب رو بفرست، کیفیت یا MP3 رو انتخاب کن تا برات بفرستم.\n"
        "(سقف حجم فایل ۵۰ مگابایته؛ برای ویدیوهای بلند کیفیت پایین‌تر یا MP3 انتخاب کن.)"
    )


async def on_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    m = URL_RE.search(update.message.text or "")
    if not m:
        await update.message.reply_text("لینک یوتیوب معتبر نفرستادی.")
        return
    if time.time() - ctx.user_data.get("last", 0) < COOLDOWN:
        await update.message.reply_text("یکم صبر کن ⏳")
        return
    ctx.user_data["last"] = time.time()

    url = m.group(0)
    msg = await update.message.reply_text("در حال بررسی لینک... 🔎")
    try:
        info = await asyncio.to_thread(get_info, url)
    except Exception as e:
        log.exception("info failed")
        await msg.edit_text(friendly_error(e))
        return

    if info.get("is_live"):
        await msg.edit_text("لایو پشتیبانی نمیشه.")
        return
    dur = info.get("duration") or 0
    if dur > MAX_DURATION:
        await msg.edit_text(f"ویدیو خیلی بلنده ({fmt_duration(dur)}). سقف: {fmt_duration(MAX_DURATION)}")
        return

    ctx.user_data["url"] = url
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("360p", callback_data="yt:360"),
         InlineKeyboardButton("480p", callback_data="yt:480"),
         InlineKeyboardButton("720p", callback_data="yt:720")],
        [InlineKeyboardButton("🎵 MP3", callback_data="yt:mp3")],
    ])
    await msg.edit_text(
        f"🎬 {info.get('title', '')}\n⏱ {fmt_duration(dur)}\n\nکیفیت رو انتخاب کن:",
        reply_markup=kb,
    )


async def on_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    url = ctx.user_data.get("url")
    if not url:
        await q.message.reply_text("لینک رو دوباره بفرست.")
        return
    choice = q.data.split(":", 1)[1]

    status = await q.message.reply_text("در صف دانلود... ⏳")
    outdir = tempfile.mkdtemp(prefix="yt_")
    try:
        async with slots:
            await status.edit_text("در حال دانلود... ⬇️")
            info, path = await asyncio.to_thread(download, url, choice, outdir)

        if not path or os.path.getsize(path) > MAX_BYTES:
            await status.edit_text("فایل از ۵۰ مگابایت بزرگ‌تره. کیفیت پایین‌تر یا MP3 رو امتحان کن.")
            return

        await status.edit_text("در حال آپلود... ⬆️")
        title = (info.get("title") or "")[:200]
        with open(path, "rb") as f:
            if choice == "mp3":
                await q.message.reply_audio(
                    f, title=title, duration=int(info.get("duration") or 0),
                    performer=info.get("uploader"),
                )
            else:
                await q.message.reply_video(
                    f, caption=title, supports_streaming=True,
                    duration=int(info.get("duration") or 0),
                    width=info.get("width"), height=info.get("height"),
                )
        await status.delete()
    except Exception as e:
        log.exception("download failed")
        await status.edit_text(friendly_error(e))
    finally:
        shutil.rmtree(outdir, ignore_errors=True)


def main():
    app = (
        ApplicationBuilder().token(BOT_TOKEN)
        .connect_timeout(30).read_timeout(120).write_timeout(300)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^yt:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_link))
    log.info("YT bot started")
    app.run_polling()


if __name__ == "__main__":
    main()

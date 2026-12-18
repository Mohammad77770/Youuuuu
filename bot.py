import os
import re
import shutil
import asyncio
import logging
import tempfile
import time

import yt_dlp
from telethon import TelegramClient, events, Button
from telethon.tl.types import DocumentAttributeAudio

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("yt-bot")

# ---------- Config ----------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
MAX_DURATION = int(os.getenv("MAX_DURATION", "7200"))      # ثانیه (پیش‌فرض ۲ ساعت)
MAX_MB = int(os.getenv("MAX_MB", "1900"))                  # سقف حجم فایل (سقف تلگرام ~۲ گیگ)
MAX_BYTES = MAX_MB * 1024 * 1024
COOLDOWN = int(os.getenv("COOLDOWN", "10"))
CONCURRENCY = int(os.getenv("CONCURRENCY", "1"))           # دانلود همزمان
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").replace(" ", "").split(",") if x}

COOKIES_PATH = None
_cookies_text = None
if os.getenv("YT_COOKIES_B64"):                            # cookies.txt به‌صورت base64 (مطمئن‌تر)
    import base64
    _cookies_text = base64.b64decode(os.environ["YT_COOKIES_B64"]).decode()
elif os.getenv("YT_COOKIES"):                              # متن کامل cookies.txt
    _cookies_text = os.environ["YT_COOKIES"]
if _cookies_text:
    COOKIES_PATH = "/tmp/yt_cookies.txt"
    with open(COOKIES_PATH, "w") as f:
        f.write(_cookies_text)

URL_RE = re.compile(r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/\S+", re.I)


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
            f"bestvideo[height<={h}][vcodec^=avc1]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}]+bestaudio/"
            f"best[height<={h}]/best"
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
        return "یوتیوب IP سرور رو به‌عنوان ربات شناخته. باید کوکی (YT_COOKIES) تنظیم یا تازه بشه."
    if "Requested format is not available" in t:
        return "فرمت ویدیو در دسترس نیست. معمولا یعنی JavaScript runtime (deno) روی سرور نصب نیست یا کوکی مشکل داره."
    if "Private video" in t or "members-only" in t:
        return "این ویدیو خصوصیه یا فقط برای اعضاست."
    if "unavailable" in t.lower():
        return "این ویدیو در دسترس نیست."
    return f"خطا: {type(e).__name__}"


def progress(status):
    state = {"t": 0.0}

    async def cb(sent, total):
        if time.time() - state["t"] < 5:
            return
        state["t"] = time.time()
        try:
            await status.edit(f"در حال آپلود... ⬆️ {sent * 100 // total}%")
        except Exception:
            pass

    return cb


# ---------- Telegram (MTProto، آپلود تا ~۲ گیگ) ----------
def register(client: TelegramClient):
    slots = asyncio.Semaphore(CONCURRENCY)
    pending = {}
    last_use = {}

    def ok(e) -> bool:
        return not ALLOWED or e.sender_id in ALLOWED

    @client.on(events.NewMessage(pattern=r"^/start"))
    async def start(e):
        if not ok(e):
            return
        await e.respond(
            "سلام! لینک ویدیوی یوتیوب رو بفرست، کیفیت یا MP3 رو انتخاب کن تا برات بفرستم.\n"
            f"(سقف حجم فایل حدود {MAX_MB} مگابایت)"
        )

    @client.on(events.NewMessage(
        incoming=True,
        func=lambda e: e.is_private and not (e.raw_text or "").startswith("/"),
    ))
    async def on_link(e):
        if not ok(e):
            return
        m = URL_RE.search(e.raw_text or "")
        if not m:
            await e.respond("لینک یوتیوب معتبر نفرستادی.")
            return
        if time.time() - last_use.get(e.sender_id, 0) < COOLDOWN:
            await e.respond("یکم صبر کن ⏳")
            return
        last_use[e.sender_id] = time.time()

        url = m.group(0)
        msg = await e.respond("در حال بررسی لینک... 🔎")
        try:
            info = await asyncio.to_thread(get_info, url)
        except Exception as ex:
            log.exception("info failed")
            await msg.edit(friendly_error(ex))
            return

        if info.get("is_live"):
            await msg.edit("لایو پشتیبانی نمیشه.")
            return
        dur = info.get("duration") or 0
        if dur > MAX_DURATION:
            await msg.edit(f"ویدیو خیلی بلنده ({fmt_duration(dur)}). سقف: {fmt_duration(MAX_DURATION)}")
            return

        pending[e.sender_id] = url
        buttons = [
            [Button.inline("360p", b"yt:360"), Button.inline("480p", b"yt:480"),
             Button.inline("720p", b"yt:720")],
            [Button.inline("1080p", b"yt:1080"), Button.inline("🎵 MP3", b"yt:mp3")],
        ]
        await msg.edit(
            f"🎬 {info.get('title', '')}\n⏱ {fmt_duration(dur)}\n\nکیفیت رو انتخاب کن:",
            buttons=buttons,
        )

    @client.on(events.CallbackQuery(pattern=rb"^yt:"))
    async def on_pick(e):
        await e.answer()
        if not ok(e):
            return
        url = pending.get(e.sender_id)
        if not url:
            await e.respond("لینک رو دوباره بفرست.")
            return
        choice = e.data.decode().split(":", 1)[1]

        status = await e.respond("در صف دانلود... ⏳")
        outdir = tempfile.mkdtemp(prefix="yt_")
        try:
            async with slots:
                await status.edit("در حال دانلود... ⬇️")
                info, path = await asyncio.to_thread(download, url, choice, outdir)

            if not path or os.path.getsize(path) > MAX_BYTES:
                await status.edit(f"فایل از {MAX_MB} مگابایت بزرگ‌تره. کیفیت پایین‌تر یا MP3 رو امتحان کن.")
                return

            await status.edit("در حال آپلود... ⬆️")
            title = (info.get("title") or "")[:200]
            kwargs = {}
            if choice == "mp3":
                kwargs["attributes"] = [DocumentAttributeAudio(
                    duration=int(info.get("duration") or 0),
                    title=title, performer=info.get("uploader"),
                )]
            else:
                kwargs["supports_streaming"] = True
            await client.send_file(
                e.chat_id, path, caption=title,
                progress_callback=progress(status), **kwargs,
            )
            await status.delete()
        except Exception as ex:
            log.exception("download/upload failed")
            try:
                await status.edit(friendly_error(ex))
            except Exception:
                pass
        finally:
            shutil.rmtree(outdir, ignore_errors=True)


async def main():
    client = TelegramClient("/tmp/yt_bot", API_ID, API_HASH)
    register(client)
    await client.start(bot_token=BOT_TOKEN)
    log.info("YT bot started (MTProto, max %s MB)", MAX_MB)
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
  

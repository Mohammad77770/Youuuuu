import os
import re
import json
import shutil
import random
import asyncio
import logging
import tempfile
import time
import base64
import datetime
import hashlib
from collections import OrderedDict

import requests
import yt_dlp
from telethon import TelegramClient, events, Button
from telethon.errors import FloodWaitError, MessageNotModifiedError
from telethon.tl.types import DocumentAttributeAudio

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("telethon").setLevel(logging.WARNING)
log = logging.getLogger("yt-bot")

# ======================= Config =======================
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
MAX_DURATION = int(os.getenv("MAX_DURATION", "0"))        # ثانیه؛ 0 = بدون محدودیت
MAX_MB = int(os.getenv("MAX_MB", "1900"))
MAX_BYTES = MAX_MB * 1024 * 1024
COOLDOWN = int(os.getenv("COOLDOWN", "6"))
CONCURRENCY = int(os.getenv("CONCURRENCY", "1"))
MAX_PER_DAY = int(os.getenv("MAX_PER_DAY", "20"))         # سهمیه روزانه هر کاربر
EDIT_EVERY = float(os.getenv("EDIT_EVERY", "3"))
SUB_INTERVAL = max(600, int(os.getenv("SUB_INTERVAL", "1800")))
SUBS_MAX = int(os.getenv("SUBS_MAX", "5"))
PL_MAX = int(os.getenv("PL_MAX", "15"))
CLIP_MAX = int(os.getenv("CLIP_MAX", "1800"))
CH_LIST = int(os.getenv("CH_LIST", "40"))                # تعداد آیتم لیست کانال
SEL_MAX = int(os.getenv("SEL_MAX", "99"))                # حداکثر انتخاب در هر دسته
PL_PICK_MAX = int(os.getenv("PL_PICK_MAX", "99"))         # حداکثر فولدر انتخابی همزمان
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").replace(" ", "").split(",") if x}
STATE_PATH = os.getenv("STATE_PATH", "/data/state.json" if os.path.isdir("/data") else "/tmp/state.json")

_cookies_text = None
if os.getenv("YT_COOKIES_B64"):
    _cookies_text = base64.b64decode(os.environ["YT_COOKIES_B64"]).decode()
elif os.getenv("YT_COOKIES"):
    _cookies_text = os.environ["YT_COOKIES"]
COOKIES_PATH = None
if _cookies_text:
    COOKIES_PATH = "/tmp/yt_cookies.txt"
    with open(COOKIES_PATH, "w") as f:
        f.write(_cookies_text)

URL_RE = re.compile(r"(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/\S+", re.I)
HANDLE_RE = re.compile(r"^@[\w.-]{3,40}$")
PL_RE = re.compile(r"youtube\.com/playlist\?\S*list=([\w-]+)", re.I)
CH_RE = re.compile(
    r"youtube\.com/(@[\w.%-]+|channel/[\w-]+|c/[\w.%-]+|user/[\w.%-]+)(?:/(videos|shorts|streams|playlists))?/?(?:\?\S*)?$", re.I)
RANGE_RE = re.compile(r"^\s*(\d+(?::\d+){0,2})\s*[-–]\s*(\d+(?::\d+){0,2})\s*$")
STD_HEIGHTS = (360, 480, 720, 1080, 1440)
AUDIO = {"mp3", "mp3hq", "m4a"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
STYLE = {"on": False}


# ======================= State (persistent) =======================
def load_state():
    try:
        with open(STATE_PATH) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("users", {})
    s.setdefault("banned", [])
    s.setdefault("subs", {})
    return s


STATE = load_state()


def save_state():
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(STATE, f)
        os.replace(tmp, STATE_PATH)
    except Exception:
        log.exception("save_state failed")


def U(uid) -> dict:
    return STATE["users"].setdefault(str(uid), {"q": "ask", "doc": False, "cap": True, "hist": []})


# ======================= Helpers =======================
def human(n) -> str:
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u in ("B", "KB") else f"{n:.1f} {u}"
        n /= 1024


def fmt_duration(sec) -> str:
    sec = int(sec or 0)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def to_seconds(t: str) -> int:
    parts = [int(p) for p in t.split(":")]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def bar(pct: int, width: int = 12) -> str:
    filled = int(width * max(0, min(100, pct)) / 100)
    return "▰" * filled + "▱" * (width - filled)


def friendly_error(e: Exception) -> str:
    t = str(e)
    if "cancelled" in t.lower():
        return "لغو شد."
    if "Sign in to confirm" in t or "not a bot" in t:
        return "یوتیوب IP سرور رو به‌عنوان ربات شناخته. کوکی (YT_COOKIES) باید تنظیم یا تازه بشه."
    if "Requested format is not available" in t:
        return "این فرمت در دسترس نیست. کیفیت دیگه‌ای امتحان کن (یا کوکی/deno رو چک کن)."
    if "Private video" in t or "members-only" in t:
        return "این ویدیو خصوصیه یا فقط برای اعضاست."
    if "unavailable" in t.lower():
        return "این ویدیو در دسترس نیست."
    return f"خطا: {type(e).__name__}"


def pick_quality(meta: dict, pref: str) -> str:
    if pref in AUDIO:
        return pref
    avail = sorted(meta["qualities"])
    want = int(pref)
    below = [h for h in avail if h <= want]
    return str(below[-1] if below else avail[0])


def render(st: dict, sp: str) -> str:
    head = f"{st.get('label', '')}{st['title'][:60]}\n\n" if st.get("title") else ""
    ph = st["phase"]
    if ph == "info":
        return f"در حال بررسی لینک {sp}"
    if ph == "queue":
        return f"{head}در صف قرار گرفتی {sp}\nنوبتت که بشه شروع می‌کنم."
    if ph == "download":
        speed = f"{human(st['speed'])}/s" if st.get("speed") else "..."
        eta = fmt_duration(st["eta"]) if st.get("eta") is not None else "..."
        return f"{head}در حال دانلود {sp}\n{bar(st['pct'])} {st['pct']}%\nسرعت: {speed}   باقی‌مانده: {eta}"
    if ph == "process":
        return f"{head}در حال پردازش {sp}\n(ترکیب تصویر و صدا / برش)"
    if ph == "upload":
        return f"{head}در حال آپلود {sp}\n{bar(st['pct'])} {st['pct']}%"
    return "..."


async def animate(status, st: dict, stop: asyncio.Event):
    """انیمیشن + نوار پیشرفت؛ ادیت‌ها throttle میشن تا به محدودیت تلگرام نخوریم."""
    i, last = 0, None
    while not stop.is_set():
        text = render(st, SPINNER[i % len(SPINNER)])
        i += 1
        if text != last:
            kw = {} if st.get("buttons") is None else {"buttons": st["buttons"]}
            try:
                await status.edit(text, **kw)
                last = text
            except FloodWaitError as f:
                await asyncio.sleep(f.seconds + 1)
            except Exception:
                pass
        try:
            await asyncio.wait_for(stop.wait(), EDIT_EVERY)
        except asyncio.TimeoutError:
            pass


# ----- دکمه‌های رنگی (تجربی؛ اگه نسخه Telethon پشتیبانی نکنه خودکار غیرفعال میشه) -----
def init_style():
    if os.getenv("STYLED_BUTTONS", "1") == "0":
        return
    try:
        from telethon.tl.types import KeyboardButtonCallback, KeyboardButtonStyle
        bytes(KeyboardButtonCallback(text="x", data=b"x", style=KeyboardButtonStyle(bg_primary=True)))
        STYLE["on"] = True
    except Exception:
        STYLE["on"] = False
    log.info("styled buttons: %s", STYLE["on"])


def btn(text: str, data: bytes, kind: str = None, styled: bool = False):
    if styled and kind:
        try:
            from telethon.tl.types import KeyboardButtonCallback, KeyboardButtonStyle
            kw = {"bg_primary": True} if kind == "primary" else \
                 {"bg_success": True} if kind == "success" else {"bg_danger": True}
            return KeyboardButtonCallback(text=text, data=data, style=KeyboardButtonStyle(**kw))
        except Exception:
            pass
    return Button.inline(text, data)


# ======================= yt-dlp =======================
def base_opts():
    o = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "socket_timeout": 30, "retries": 5, "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
    }
    if COOKIES_PATH:
        o["cookiefile"] = COOKIES_PATH
    return o


def get_info(url: str):
    with yt_dlp.YoutubeDL(base_opts()) as y:
        return y.extract_info(url, download=False)


def list_flat(url: str, n: int, kind: str = "video"):
    o = base_opts()
    o.update({"extract_flat": "in_playlist", "playlistend": n, "noplaylist": False})
    with yt_dlp.YoutubeDL(o) as y:
        info = y.extract_info(url, download=False)
    raw = [x for x in (info.get("entries") or []) if x and x.get("id")]
    entries = [x for x in raw if len(str(x["id"])) == 11] if kind == "video" else raw
    return info, entries


def sub_langs(info: dict):
    manual = [l for l in (info.get("subtitles") or {}) if l != "live_chat"]
    if manual:
        return manual[:8]
    auto = list((info.get("automatic_captions") or {}).keys())
    orig = [l for l in auto if l.endswith("-orig")]
    return (orig or auto)[:2]


def summarize(info: dict) -> dict:
    fmts = info.get("formats") or []
    vids = [f for f in fmts if f.get("vcodec") not in (None, "none") and f.get("height")]
    auds = [f for f in fmts if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]
    a_size = max([(f.get("filesize") or f.get("filesize_approx") or 0) for f in auds], default=0)
    qualities = {}
    if vids:
        for h in STD_HEIGHTS:
            if not any(f["height"] >= h for f in vids):
                continue
            top = max(f["height"] for f in vids if f["height"] <= h)
            v_size = max([(f.get("filesize") or f.get("filesize_approx") or 0)
                          for f in vids if f["height"] == top], default=0)
            qualities[h] = (v_size + a_size) if v_size else None
    if not qualities:
        qualities = {360: None, 480: None, 720: None}
    vid = info.get("id")
    return {
        "id": vid, "title": info.get("title") or "", "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0, "views": info.get("view_count"),
        "date": info.get("upload_date") or "", "qualities": qualities, "subs": sub_langs(info),
        "live": bool(info.get("is_live")), "url": f"https://www.youtube.com/watch?v={vid}",
    }


def download(url: str, choice: str, outdir: str, st: dict, trim=None):
    def hook(d):
        if st.get("cancel"):
            raise yt_dlp.utils.DownloadCancelled("cancelled")
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            st["pct"] = int(d.get("downloaded_bytes", 0) * 100 / total) if total else 0
            st["speed"], st["eta"] = d.get("speed"), d.get("eta")
        elif d["status"] == "finished":
            st["phase"] = "process"

    o = base_opts()
    o["outtmpl"] = os.path.join(outdir, "%(id)s.%(ext)s")
    o["max_filesize"] = MAX_BYTES
    o["progress_hooks"] = [hook]
    if choice in ("mp3", "mp3hq"):
        o["format"] = "bestaudio[ext=m4a]/bestaudio/best"
        o["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                "preferredquality": "320" if choice == "mp3hq" else "128"}]
    elif choice == "m4a":
        o["format"] = "bestaudio[ext=m4a]/bestaudio/best"
    else:
        h = int(choice)
        o["format"] = (f"bestvideo[height<={h}][vcodec^=avc1]+bestaudio[ext=m4a]/"
                       f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best")
        o["merge_output_format"] = "mp4"
    if trim:
        o["download_ranges"] = yt_dlp.utils.download_range_func(None, [trim])
        o["force_keyframes_at_cuts"] = True
    with yt_dlp.YoutubeDL(o) as y:
        info = y.extract_info(url, download=True)
    files = [os.path.join(outdir, f) for f in os.listdir(outdir)]
    return info, (max(files, key=os.path.getsize) if files else None)


def get_subs(url: str, lang: str, outdir: str):
    o = base_opts()
    o.update({
        "skip_download": True, "writesubtitles": True, "writeautomaticsub": True,
        "subtitleslangs": [lang], "subtitlesformat": "srt/vtt/best",
        "outtmpl": os.path.join(outdir, "%(title).80s.%(ext)s"),
        "postprocessors": [{"key": "FFmpegSubtitlesConvertor", "format": "srt"}],
    })
    with yt_dlp.YoutubeDL(o) as y:
        y.download([url])
    files = [os.path.join(outdir, f) for f in os.listdir(outdir) if f.endswith(".srt")]
    return files[0] if files else None


def fetch_thumb(vid: str, outdir: str):
    try:
        r = requests.get(f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg", timeout=15)
        if r.ok and len(r.content) < 190_000:
            p = os.path.join(outdir, "thumb.jpg")
            with open(p, "wb") as f:
                f.write(r.content)
            return p
    except Exception:
        pass
    return None


# ======================= Bot =======================
def register(client: TelegramClient):
    slots = asyncio.Semaphore(CONCURRENCY)
    pending, playlists, cache = OrderedDict(), OrderedDict(), OrderedDict()
    selections, channels, tabpick = OrderedDict(), OrderedDict(), OrderedDict()
    active, busy, cancelled, awaiting = {}, set(), set(), {}
    last_use, usage, stats = {}, {}, {"downloads": 0, "cache_hits": 0}
    last_alert = [0.0]

    def cap(d, n):
        while len(d) > n:
            d.popitem(last=False)

    def ok(e) -> bool:
        if e.sender_id in STATE["banned"]:
            return False
        return not ALLOWED or e.sender_id in ALLOWED

    def quota_left(uid) -> int:
        if uid == ADMIN_ID:
            return 999
        d, c = usage.get(uid, (None, 0))
        return MAX_PER_DAY - (c if d == datetime.date.today() else 0)

    def quota_take(uid, n=1):
        today = datetime.date.today()
        d, c = usage.get(uid, (None, 0))
        usage[uid] = (today, max(0, (c if d == today else 0) + n))

    async def alert(text):
        if ADMIN_ID and time.time() - last_alert[0] > 3600:
            last_alert[0] = time.time()
            try:
                await client.send_message(ADMIN_ID, text)
            except Exception:
                pass

    def remember(meta):
        pending[meta["id"]] = meta
        cap(pending, 300)

    async def ensure_meta(vid):
        if vid in pending:
            return pending[vid]
        info = await asyncio.to_thread(get_info, f"https://www.youtube.com/watch?v={vid}")
        meta = summarize(info)
        remember(meta)
        return meta

    def make_caption(uid, meta, kind="", size=None, trim=None):
        if not U(uid)["cap"]:
            return meta["title"]
        lines = [meta["title"], meta["uploader"]]
        extra = " | ".join(x for x in [kind, human(size) if size else "",
                                       f"برش {fmt_duration(trim[0])}-{fmt_duration(trim[1])}" if trim else ""] if x)
        if extra:
            lines.append(extra)
        return "\n".join(l for l in lines if l)

    # ---------------- Card ----------------
    def card_rows(meta, styled):
        vid = meta["id"]
        q_btns = []
        for h, size in meta["qualities"].items():
            if size and size > MAX_BYTES:
                continue
            kind = "success" if h <= 480 else ("primary" if h <= 720 else "danger")
            label = f"{h}p" + (f"   {human(size)}" if size else "")
            q_btns.append(btn(label, f"yt:{vid}:{h}".encode(), kind, styled))
        rows = [q_btns[i:i + 2] for i in range(0, len(q_btns), 2)]
        d = meta["duration"]
        rows.append([
            btn(f"MP3 128   {human(d * 16000)}", f"yt:{vid}:mp3".encode(), "primary", styled),
            btn(f"MP3 320   {human(d * 40000)}", f"yt:{vid}:mp3hq".encode(), "primary", styled),
        ])
        rows.append([btn("M4A (کیفیت اصلی صدا)", f"yt:{vid}:m4a".encode())])
        extra = [btn("کاور", f"yt:{vid}:cover".encode())]
        if meta["subs"]:
            extra.append(btn("زیرنویس", f"yt:{vid}:subs".encode()))
        extra.append(btn("برش", f"yt:{vid}:clip".encode()))
        rows.append(extra)
        return rows

    def card_caption(meta, header=None):
        views = f"{meta['views']:,} بازدید" if meta.get("views") else ""
        d = meta["date"]
        date = f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else ""
        info_line = " | ".join(x for x in [fmt_duration(meta["duration"]), views, date] if x)
        head = f"{header}\n\n" if header else ""
        return f"{head}{meta['title']}\n{meta['uploader']}\n{info_line}\n\nکیفیت رو انتخاب کن"

    async def send_card(chat_id, uid, url, header=None, auto=True):
        msg = await client.send_message(chat_id, "در حال بررسی لینک ...")
        st, stop = {"phase": "info"}, asyncio.Event()
        ticker = asyncio.create_task(animate(msg, st, stop))
        try:
            info = await asyncio.to_thread(get_info, url)
            meta = summarize(info)
        except Exception as ex:
            log.exception("info failed")
            stop.set(); await ticker
            await msg.edit(friendly_error(ex))
            return
        stop.set(); await ticker
        if meta["live"]:
            await msg.edit("لایو پشتیبانی نمیشه.")
            return
        if MAX_DURATION and meta["duration"] > MAX_DURATION:
            await msg.edit(f"ویدیو خیلی بلنده ({fmt_duration(meta['duration'])}). سقف: {fmt_duration(MAX_DURATION)}")
            return
        remember(meta)
        prefs = U(uid)
        await msg.delete()

        if auto and prefs["q"] != "ask":   # دانلود مستقیم با کیفیت پیش‌فرض
            if uid in busy:
                await client.send_message(chat_id, "یه دانلود در حال انجامه؛ تموم که شد دوباره بفرست.")
                return
            busy.add(uid)
            try:
                await deliver(chat_id, uid, meta["id"], pick_quality(meta, prefs["q"]))
            finally:
                busy.discard(uid)
            return

        caption = card_caption(meta, header)
        thumb_url = f"https://i.ytimg.com/vi/{meta['id']}/hqdefault.jpg"

        async def go(styled):
            rows = card_rows(meta, styled)
            try:
                await client.send_file(chat_id, thumb_url, caption=caption, buttons=rows)
            except Exception:
                if styled:
                    raise
                await client.send_message(chat_id, caption, buttons=rows)

        try:
            await go(STYLE["on"])
        except Exception:
            STYLE["on"] = False
            await go(False)

    # ---------------- Download / upload ----------------
    async def deliver(chat_id, uid, vid, choice, label="", trim=None):
        try:
            meta = await ensure_meta(vid)
        except Exception as ex:
            await client.send_message(chat_id, friendly_error(ex))
            return False

        if meta["live"]:
            await client.send_message(chat_id, f"لایو در جریان پشتیبانی نمیشه: {meta['title'][:60]}")
            return False
        if MAX_DURATION and meta["duration"] > MAX_DURATION:
            await client.send_message(chat_id, f"ویدیو خیلی بلنده و رد شد: {meta['title'][:60]}")
            return False

        key = (vid, choice, trim)
        cached = cache.get(key)
        if cached:
            try:
                await client.send_file(chat_id, cached, caption=make_caption(uid, meta))
                stats["cache_hits"] += 1
                return True
            except Exception:
                cache.pop(key, None)

        if quota_left(uid) <= 0:
            await client.send_message(chat_id, f"سهمیه امروزت تموم شده ({MAX_PER_DAY} دانلود). فردا دوباره امتحان کن.")
            return False
        quota_take(uid)

        st = {"phase": "queue", "pct": 0, "title": meta["title"], "label": label, "cancel": False,
              "buttons": [[Button.inline("لغو", f"cx:{uid}".encode())]]}
        active[uid] = st
        status = await client.send_message(chat_id, render(st, SPINNER[0]), buttons=st["buttons"])
        stop = asyncio.Event()
        ticker = asyncio.create_task(animate(status, st, stop))
        outdir = tempfile.mkdtemp(prefix="yt_")
        success = False
        try:
            async with slots:
                if st["cancel"]:
                    raise RuntimeError("cancelled")
                st["phase"] = "download"
                info, path = await asyncio.to_thread(download, meta["url"], choice, outdir, st, trim)

            if not path or os.path.getsize(path) > MAX_BYTES:
                stop.set(); await ticker
                await status.edit(f"حجم فایل از {MAX_MB} مگابایت بیشتره. کیفیت پایین‌تر یا MP3 رو امتحان کن.", buttons=[])
                return False

            st.update(phase="upload", pct=0, buttons=[])
            size = os.path.getsize(path)
            is_audio = choice in AUDIO
            prefs = U(uid)
            kind = {"mp3": "MP3 128", "mp3hq": "MP3 320", "m4a": "M4A"}.get(choice, f"{choice}p")
            caption = make_caption(uid, meta, kind, size, trim)

            kwargs = {}
            if is_audio:
                kwargs["attributes"] = [DocumentAttributeAudio(
                    duration=int(trim[1] - trim[0]) if trim else int(meta["duration"]),
                    title=meta["title"][:100], performer=meta["uploader"][:100])]
            else:
                if prefs["doc"]:
                    kwargs["force_document"] = True
                else:
                    kwargs["supports_streaming"] = True
                thumb = await asyncio.to_thread(fetch_thumb, vid, outdir)
                if thumb:
                    kwargs["thumb"] = thumb

            def up_cb(sent, total):
                st["pct"] = int(sent * 100 / total) if total else 0

            sent_msg = await client.send_file(chat_id, path, caption=caption, progress_callback=up_cb, **kwargs)
            success = True
            stats["downloads"] += 1
            if getattr(sent_msg, "media", None):
                cache[key] = sent_msg.media
                cap(cache, 100)
            hist = prefs["hist"]
            hist.append({"id": vid, "t": meta["title"][:60], "c": kind, "ts": int(time.time())})
            del hist[:-10]
            save_state()
            stop.set(); await ticker
            await status.delete()
            return True
        except Exception as ex:
            log.exception("job failed")
            stop.set()
            try:
                await ticker
            except Exception:
                pass
            try:
                await status.edit(friendly_error(ex), buttons=[])
            except Exception:
                pass
            if "cancelled" not in str(ex).lower():
                await alert(f"خطا در دانلود {vid}: {type(ex).__name__}")
            return False
        finally:
            stop.set()
            active.pop(uid, None)
            shutil.rmtree(outdir, ignore_errors=True)
            if not success:
                quota_take(uid, -1)

    async def run_playlist(chat_id, uid, ids, choice):
        cancelled.discard(uid)
        for i, vid in enumerate(ids, 1):
            if uid in cancelled or quota_left(uid) <= 0:
                break
            await deliver(chat_id, uid, vid, choice, label=f"({i}/{len(ids)}) ")
            await asyncio.sleep(random.uniform(2, 5))
        cancelled.discard(uid)
        await client.send_message(chat_id, "دانلود دسته‌ای تموم شد.")

    # ---------------- Commands ----------------
    HELP = (
        "راهنما\n\n"
        "- لینک ویدیو، Shorts، پلی‌لیست یا کانال یوتیوب بفرست\n"
        "- لینک کانال: بخش‌ها (ویدیو، شورتز، لایو) و فولدرها رو می‌بینی و چندتا رو با هم تیک می‌زنی\n"
        "- یا یه متن بفرست تا توی یوتیوب جستجو کنم\n"
        "- کیفیت رو انتخاب کن: 360 تا 1440، MP3 (128 یا 320)، M4A\n"
        "- کاور، زیرنویس (SRT) و برش بخشی از ویدیو (مثلا 1:20-2:45)\n"
        "- چند لینک توی یه پیام (تا ۳ تا) هم قبوله\n\n"
        "دستورها:\n"
        "/settings  تنظیمات (کیفیت پیش‌فرض، ارسال به‌صورت فایل، کپشن)\n"
        "/history  ۱۰ دانلود آخر\n"
        "/sub لینک_کانال  اعلان ویدیوی جدید کانال\n"
        "/subs  کانال‌های زیر نظر\n"
        "/limit  سهمیه باقی‌مانده امروز\n\n"
        f"سقف حجم {MAX_MB} مگابایت | سقف طول {fmt_duration(MAX_DURATION) if MAX_DURATION else 'نامحدود'} | سهمیه روزانه {MAX_PER_DAY}"
    )

    @client.on(events.NewMessage(pattern=r"^/(start|help)"))
    async def start(e):
        if not ok(e):
            return
        U(e.sender_id); save_state()
        await e.respond("سلام! لینک یوتیوب بفرست تا دانلود کنم.\n\n" + HELP)

    @client.on(events.NewMessage(pattern=r"^/limit"))
    async def limit(e):
        if not ok(e):
            return
        left = quota_left(e.sender_id)
        await e.respond("نامحدود" if left >= 999 else f"امروز {max(left, 0)} دانلود دیگه داری.")

    @client.on(events.NewMessage(pattern=r"^/history"))
    async def history(e):
        if not ok(e):
            return
        h = U(e.sender_id)["hist"]
        if not h:
            await e.respond("هنوز دانلودی نداری.")
            return
        lines = [f"{i}. {x['t']} ({x['c']})\nhttps://youtu.be/{x['id']}" for i, x in enumerate(reversed(h), 1)]
        await e.respond("دانلودهای اخیر:\n\n" + "\n\n".join(lines), link_preview=False)

    # ---- settings ----
    def settings_view(uid):
        p = U(uid)
        names = {"ask": "هر بار بپرس", "360": "360p", "480": "480p", "720": "720p", "1080": "1080p", "mp3": "MP3"}

        def b(label, val):
            return Button.inline(f"[{label}]" if p["q"] == val else label, f"st:q:{val}".encode())

        rows = [
            [b("بپرس", "ask"), b("360p", "360"), b("480p", "480")],
            [b("720p", "720"), b("1080p", "1080"), b("MP3", "mp3")],
            [Button.inline(f"ارسال به‌صورت: {'فایل' if p['doc'] else 'ویدیو'}", b"st:doc")],
            [Button.inline(f"کپشن: {'روشن' if p['cap'] else 'خاموش'}", b"st:cap")],
        ]
        text = (f"تنظیمات\n\nکیفیت پیش‌فرض: {names[p['q']]}\n"
                f"ارسال به‌صورت: {'فایل (بدون فشرده‌سازی تلگرام)' if p['doc'] else 'ویدیو'}\n"
                f"کپشن: {'روشن' if p['cap'] else 'خاموش'}\n\n"
                "اگه کیفیت پیش‌فرض بذاری، با فرستادن لینک بلافاصله دانلود میشه.")
        return text, rows

    @client.on(events.NewMessage(pattern=r"^/settings"))
    async def settings(e):
        if not ok(e):
            return
        text, rows = settings_view(e.sender_id)
        await e.respond(text, buttons=rows)

    @client.on(events.CallbackQuery(pattern=rb"^st:"))
    async def on_settings(e):
        if not ok(e):
            await e.answer()
            return
        p = U(e.sender_id)
        parts = e.data.decode().split(":")
        if parts[1] == "q":
            p["q"] = parts[2]
        elif parts[1] == "doc":
            p["doc"] = not p["doc"]
        elif parts[1] == "cap":
            p["cap"] = not p["cap"]
        save_state()
        text, rows = settings_view(e.sender_id)
        try:
            await e.edit(text, buttons=rows)
        except Exception:
            pass
        await e.answer("ذخیره شد")

    # ---- channel subscriptions ----
    @client.on(events.NewMessage(pattern=r"^/sub\s+(\S+)"))
    async def sub_cmd(e):
        if not ok(e):
            return
        url = e.pattern_match.group(1)
        if "youtube.com" not in url:
            await e.respond("لینک کانال یوتیوب بده. مثال: /sub https://youtube.com/@name")
            return
        mine = [k for k, s in STATE["subs"].items() if e.chat_id in s["chats"]]
        if len(mine) >= SUBS_MAX:
            await e.respond(f"حداکثر {SUBS_MAX} کانال مجازه. با /subs یکی رو حذف کن.")
            return
        if not re.search(r"/(videos|streams|shorts)/?$", url):
            url = url.rstrip("/") + "/videos"
        msg = await e.respond("در حال بررسی کانال ...")
        try:
            info, entries = await asyncio.to_thread(list_flat, url, 5)
        except Exception as ex:
            await msg.edit(friendly_error(ex))
            return
        key = str(info.get("channel_id") or info.get("id") or abs(hash(url)))
        title = (info.get("channel") or info.get("title") or "کانال")[:60]
        sub = STATE["subs"].setdefault(key, {"title": title, "url": url, "chats": [], "seen": [x["id"] for x in entries]})
        if e.chat_id not in sub["chats"]:
            sub["chats"].append(e.chat_id)
        save_state()
        await msg.edit(f"کانال «{title}» زیر نظر گرفته شد. هر {SUB_INTERVAL // 60} دقیقه چک می‌کنم.")

    @client.on(events.NewMessage(pattern=r"^/subs"))
    async def subs_cmd(e):
        if not ok(e):
            return
        mine = [(k, s) for k, s in STATE["subs"].items() if e.chat_id in s["chats"]]
        if not mine:
            await e.respond("کانالی زیر نظر نداری. با /sub لینک_کانال اضافه کن.")
            return
        rows = [[Button.inline(f"حذف: {s['title']}", f"us:{k}".encode())] for k, s in mine]
        await e.respond("کانال‌های زیر نظر (برای حذف بزن):", buttons=rows)

    @client.on(events.CallbackQuery(pattern=rb"^us:"))
    async def unsub(e):
        key = e.data.decode().split(":", 1)[1]
        sub = STATE["subs"].get(key)
        if sub and e.chat_id in sub["chats"]:
            sub["chats"].remove(e.chat_id)
            if not sub["chats"]:
                STATE["subs"].pop(key, None)
            save_state()
            await e.answer("حذف شد")
            try:
                await e.edit("حذف شد.")
            except Exception:
                pass
        else:
            await e.answer()

    async def sub_loop():
        await asyncio.sleep(90)
        while True:
            for key, sub in list(STATE["subs"].items()):
                if not sub["chats"]:
                    continue
                try:
                    _, entries = await asyncio.to_thread(list_flat, sub["url"], 5)
                except Exception as ex:
                    log.warning("sub check failed %s: %s", sub["title"], ex)
                    await asyncio.sleep(random.uniform(3, 8))
                    continue
                new = [x["id"] for x in entries if x["id"] not in sub["seen"]]
                if new:
                    sub["seen"] = (new + sub["seen"])[:50]
                    save_state()
                    for vid in reversed(new):
                        for chat in list(sub["chats"]):
                            try:
                                await send_card(chat, chat, f"https://www.youtube.com/watch?v={vid}",
                                                header=f"ویدیوی جدید از {sub['title']}", auto=False)
                            except Exception:
                                log.exception("sub notify failed")
                await asyncio.sleep(random.uniform(3, 8))
            await asyncio.sleep(SUB_INTERVAL)

    # ---- admin ----
    @client.on(events.NewMessage(pattern=r"^/stats"))
    async def stats_cmd(e):
        if e.sender_id != ADMIN_ID:
            return
        await e.respond(f"دانلودها: {stats['downloads']}\nاز کش: {stats['cache_hits']}\n"
                        f"کاربران: {len(STATE['users'])}\nکانال‌های زیر نظر: {len(STATE['subs'])}\n"
                        f"فعال الان: {len(active)}\nمسدود: {len(STATE['banned'])}")

    @client.on(events.NewMessage(pattern=r"^/(ban|unban)\s+(\d+)"))
    async def ban_cmd(e):
        if e.sender_id != ADMIN_ID:
            return
        uid = int(e.pattern_match.group(2))
        if e.pattern_match.group(1) == "ban":
            if uid not in STATE["banned"]:
                STATE["banned"].append(uid)
        else:
            if uid in STATE["banned"]:
                STATE["banned"].remove(uid)
        save_state()
        await e.respond("انجام شد.")

    @client.on(events.NewMessage(pattern=r"^/broadcast\s+([\s\S]+)"))
    async def broadcast(e):
        if e.sender_id != ADMIN_ID:
            return
        text, n = e.pattern_match.group(1), 0
        for uid in list(STATE["users"].keys()):
            try:
                await client.send_message(int(uid), text)
                n += 1
            except Exception:
                pass
            await asyncio.sleep(0.1)
        await e.respond(f"برای {n} کاربر ارسال شد.")

    # ---------------- Text / links / search ----------------
    async def show_playlist(chat_id, url, plid):
        msg = await client.send_message(chat_id, "در حال بررسی پلی‌لیست ...")
        try:
            info, entries = await asyncio.to_thread(list_flat, url, PL_MAX)
        except Exception as ex:
            await msg.edit(friendly_error(ex))
            return
        if not entries:
            await msg.edit("پلی‌لیست خالیه یا در دسترس نیست.")
            return
        playlists[plid] = [x["id"] for x in entries]
        cap(playlists, 50)

        async def go(styled):
            rows = [
                [btn("360p", f"pl:{plid}:360".encode(), "success", styled),
                 btn("480p", f"pl:{plid}:480".encode(), "success", styled)],
                [btn("720p", f"pl:{plid}:720".encode(), "primary", styled),
                 btn("1080p", f"pl:{plid}:1080".encode(), "danger", styled)],
                [btn("MP3 128", f"pl:{plid}:mp3".encode(), "primary", styled),
                 btn("MP3 320", f"pl:{plid}:mp3hq".encode(), "primary", styled)],
            ]
            await msg.edit(f"پلی‌لیست: {(info.get('title') or '')[:80]}\n"
                           f"تعداد: {len(entries)} ویدیو (حداکثر {PL_MAX})\n\nکیفیت دانلود همه رو انتخاب کن", buttons=rows)

        try:
            await go(STYLE["on"])
        except Exception:
            await go(False)

    @client.on(events.CallbackQuery(pattern=rb"^pl:"))
    async def on_playlist(e):
        if not ok(e):
            await e.answer()
            return
        _, plid, choice = e.data.decode().split(":", 2)
        ids = playlists.get(plid)
        if not ids:
            await e.answer("منقضی شده؛ لینک پلی‌لیست رو دوباره بفرست.", alert=True)
            return
        uid = e.sender_id
        if uid in busy:
            await e.answer("یه دانلود در حال انجامه.", alert=True)
            return
        await e.answer("شروع شد")
        busy.add(uid)
        try:
            await run_playlist(e.chat_id, uid, ids, choice)
        finally:
            busy.discard(uid)

    # ---------------- Channel browser (tabs + multi-select) ----------------
    TABS = [("videos", "ویدیوها"), ("shorts", "شورتز"), ("streams", "لایو (پخش‌های زنده)"), ("playlists", "فولدرها (پلی‌لیست‌ها)")]

    async def with_style(fn):
        try:
            return await fn(STYLE["on"])
        except MessageNotModifiedError:
            return None
        except Exception:
            if STYLE["on"]:
                STYLE["on"] = False
                try:
                    return await fn(False)
                except MessageNotModifiedError:
                    return None
            raise

    MENU_TEXT = "کدوم بخش‌ها رو می‌خوای؟ چندتا رو می‌تونی با هم تیک بزنی و بعد «ادامه» رو بزنی."
    TAB_SHORT = {"videos": "ویدیو", "shorts": "شورتز", "streams": "لایو"}

    def channel_menu_rows(ck, uid):
        picked = tabpick.get(f"{ck}:{uid}", set())
        rows = []
        for tab, label in TABS:
            if tab == "playlists":
                continue
            mark = "[x]" if tab in picked else "[ ]"
            rows.append([Button.inline(f"{mark} {label}", f"ct:{ck}:{tab}".encode())])
        n = len(picked)
        rows.append([Button.inline(f"ادامه ({n} بخش)", f"cg:{ck}".encode())])
        rows.append([Button.inline("فولدرها (پلی‌لیست‌ها) - چندتا رو انتخاب کن", f"ch:{ck}:playlists".encode())])
        return rows

    async def open_channel(chat_id, uid, handle, tab):
        base = "https://www.youtube.com/" + handle
        ck = hashlib.md5(base.encode()).hexdigest()[:8]
        channels[ck] = base
        cap(channels, 100)
        if tab:
            await open_tab(chat_id, uid, ck, tab)
            return
        await client.send_message(
            chat_id, f"کانال: {handle}\n\n{MENU_TEXT}", buttons=channel_menu_rows(ck, uid))

    async def open_tabs(chat_id, uid, ck, tabs, edit_target=None):
        """لیست چند بخش کانال (ویدیو/شورتز/لایو) رو یکجا میاره و تو یه لیست قابل‌انتخاب میذاره."""
        base = channels.get(ck)
        if not base:
            await client.send_message(chat_id, "منقضی شده؛ لینک کانال رو دوباره بفرست.")
            return
        names = [dict(TABS)[t] for t in tabs]
        joined = " + ".join(names)
        wait_text = f"در حال دریافت لیست {joined} ..."
        msg = edit_target
        if msg is not None:
            await msg.edit(wait_text)
        else:
            msg = await client.send_message(chat_id, wait_text)
        items, seen, last_ex = [], set(), None
        for t in tabs:
            try:
                _, entries = await asyncio.to_thread(list_flat, f"{base}/{t}", CH_LIST, "video")
            except Exception as ex:
                last_ex = ex
                continue
            for x in entries:
                if x["id"] in seen:
                    continue
                seen.add(x["id"])
                title = x.get("title") or x["id"]
                if len(tabs) > 1:
                    title = f"[{TAB_SHORT.get(t, t)}] {title}"
                items.append({"id": x["id"], "title": title, "dur": x.get("duration")})
        if not items:
            await msg.edit(friendly_error(last_ex) if last_ex else f"چیزی توی بخش {joined} پیدا نشد.")
            return
        sk = hashlib.md5(f"{ck}{'+'.join(tabs)}{time.time()}".encode()).hexdigest()[:6]
        selections[sk] = {
            "uid": uid, "kind": "videos", "ck": ck, "tab": "+".join(tabs),
            "title": joined, "page": 0, "chosen": set(), "items": items,
        }
        cap(selections, 60)
        await show_selection(msg, sk)

    async def open_tab(chat_id, uid, ck, tab, edit_target=None):
        if tab != "playlists":
            await open_tabs(chat_id, uid, ck, [tab], edit_target)
            return
        base = channels.get(ck)
        if not base:
            await client.send_message(chat_id, "منقضی شده؛ لینک کانال رو دوباره بفرست.")
            return
        label = dict(TABS)[tab]
        wait_text = f"در حال دریافت لیست {label} ..."
        msg = edit_target
        if msg is not None:
            await msg.edit(wait_text)
        else:
            msg = await client.send_message(chat_id, wait_text)
        try:
            _, entries = await asyncio.to_thread(
                list_flat, f"{base}/{tab}", CH_LIST, "playlist" if tab == "playlists" else "video")
        except Exception as ex:
            await msg.edit(friendly_error(ex))
            return
        if not entries:
            await msg.edit(f"چیزی توی بخش {label} پیدا نشد.")
            return
        sk = hashlib.md5(f"{ck}{tab}{time.time()}".encode()).hexdigest()[:6]
        selections[sk] = {
            "uid": uid, "kind": "playlists" if tab == "playlists" else "videos", "ck": ck, "tab": tab,
            "title": label, "page": 0, "chosen": set(),
            "items": [{"id": x["id"], "title": x.get("title") or x["id"], "dur": x.get("duration")} for x in entries],
        }
        cap(selections, 60)
        await show_selection(msg, sk)

    def sel_rows(sk, styled):
        s = selections[sk]
        items, page, per = s["items"], s["page"], 8
        pages = (len(items) + per - 1) // per
        start = page * per
        rows = []
        for i in range(start, min(start + per, len(items))):
            it = items[i]
            dur = f" ({fmt_duration(it['dur'])})" if it.get("dur") else ""
            mark = "[x]" if i in s["chosen"] else "[ ]"
            rows.append([Button.inline(f"{mark} {i + 1}. {it['title'][:34]}{dur}", f"sl:{sk}:{i}".encode())])
        nav = []
        if page > 0:
            nav.append(Button.inline("قبلی", f"sp:{sk}:{page - 1}".encode()))
        nav.append(Button.inline(f"{page + 1}/{pages}", b"noop"))
        if start + per < len(items):
            nav.append(Button.inline("بعدی", f"sp:{sk}:{page + 1}".encode()))
        rows.append(nav)
        rows.append([
            Button.inline("انتخاب همه", f"sa:{sk}:all".encode()),
            Button.inline("انتخاب این صفحه", f"sa:{sk}:page".encode()),
            Button.inline("پاک کردن", f"sa:{sk}:none".encode()),
        ])
        go = f"sc:{sk}" if s["kind"] == "videos" else f"pc:{sk}"
        rows.append([btn(f"ادامه ({len(s['chosen'])} انتخاب)", go.encode(), "success", styled)])
        rows.append([Button.inline("بخش‌های کانال", f"cm:{s['ck']}".encode())])
        return rows

    def sel_text(sk):
        s = selections[sk]
        if s["kind"] == "videos":
            return (f"{s['title']} - {len(s['items'])} مورد\n"
                    "روی هر مورد بزن تا انتخاب بشه، بعد «ادامه» رو بزن.\n"
                    f"انتخاب‌شده: {len(s['chosen'])}")
        return (f"{s['title']} - {len(s['items'])} مورد\n"
                "روی هر فولدر بزن تا تیک بخوره (چندتا رو می‌تونی با هم انتخاب کنی)، بعد «ادامه» رو بزن.\n"
                f"انتخاب‌شده: {len(s['chosen'])}")

    async def show_selection(target, sk):
        await with_style(lambda styled: target.edit(sel_text(sk), buttons=sel_rows(sk, styled)))

    def own_sel(e, sk):
        s = selections.get(sk)
        return s if s and s["uid"] == e.sender_id else None

    @client.on(events.CallbackQuery(pattern=rb"^(?:(?:ch|ct|cg|sl|sp|sa|sc|sq|op|pc|cm):|noop$)"))
    async def on_browser(e):
        if not ok(e):
            await e.answer()
            return
        data = e.data.decode()
        parts = data.split(":")
        action = parts[0]
        if action == "noop":
            await e.answer()
            return

        if action == "ch":                      # باز کردن یک بخش کانال
            await e.answer()
            await open_tab(e.chat_id, e.sender_id, parts[1], parts[2], edit_target=await e.get_message())
            return
        if action == "ct":                      # تیک زدن یک بخش کانال
            picked = tabpick.setdefault(f"{parts[1]}:{e.sender_id}", set())
            picked.symmetric_difference_update({parts[2]})
            cap(tabpick, 200)
            await e.answer()
            try:
                await e.edit(MENU_TEXT, buttons=channel_menu_rows(parts[1], e.sender_id))
            except MessageNotModifiedError:
                pass
            return
        if action == "cg":                      # ادامه با بخش‌های تیک‌خورده
            picked = tabpick.get(f"{parts[1]}:{e.sender_id}", set())
            tabs = [t for t, _ in TABS if t != "playlists" and t in picked]
            if not tabs:
                await e.answer("اول حداقل یک بخش رو تیک بزن.", alert=True)
                return
            await e.answer()
            await open_tabs(e.chat_id, e.sender_id, parts[1], tabs, edit_target=await e.get_message())
            return
        if action == "cm":                      # برگشت به منوی کانال
            await e.answer()
            try:
                await e.edit(MENU_TEXT, buttons=channel_menu_rows(parts[1], e.sender_id))
            except MessageNotModifiedError:
                pass
            return

        sk = parts[1]
        s = own_sel(e, sk)
        if not s:
            await e.answer("منقضی شده؛ لینک کانال رو دوباره بفرست.", alert=True)
            return

        if action == "sp":                      # صفحه‌بندی
            s["page"] = int(parts[2])
            await e.answer()
            await show_selection(await e.get_message(), sk)
        elif action == "sl":                    # تیک زدن یک مورد
            i = int(parts[2])
            s["chosen"].symmetric_difference_update({i})
            await e.answer()
            await show_selection(await e.get_message(), sk)
        elif action == "sa":                    # همه / صفحه / هیچ
            mode = parts[2]
            if mode == "all":
                s["chosen"] = set(range(len(s["items"])))
            elif mode == "page":
                s["chosen"] |= set(range(s["page"] * 8, min((s["page"] + 1) * 8, len(s["items"]))))
            else:
                s["chosen"] = set()
            await e.answer()
            await show_selection(await e.get_message(), sk)
        elif action == "op":                    # باز کردن یک پلی‌لیست از تب فولدرها
            i = int(parts[2])
            pl = s["items"][i]
            await e.answer()
            msg = await e.get_message()
            await msg.edit("در حال دریافت ویدیوهای پلی‌لیست ...")
            try:
                _, entries = await asyncio.to_thread(
                    list_flat, f"https://www.youtube.com/playlist?list={pl['id']}", CH_LIST)
            except Exception as ex:
                await msg.edit(friendly_error(ex))
                return
            if not entries:
                await msg.edit("این پلی‌لیست خالیه یا در دسترس نیست.")
                return
            nsk = hashlib.md5(f"{pl['id']}{time.time()}".encode()).hexdigest()[:6]
            selections[nsk] = {
                "uid": s["uid"], "kind": "videos", "ck": s["ck"], "tab": "playlist", "page": 0, "chosen": set(),
                "title": f"پلی‌لیست {pl['title'][:40]}",
                "items": [{"id": x["id"], "title": x.get("title") or x["id"], "dur": x.get("duration")} for x in entries],
            }
            cap(selections, 60)
            await show_selection(msg, nsk)
        elif action == "pc":                    # ادامه با چند فولدر تیک‌خورده
            if not s["chosen"]:
                await e.answer("اول حداقل یک فولدر رو انتخاب کن.", alert=True)
                return
            chosen = [s["items"][i] for i in sorted(s["chosen"])][:PL_PICK_MAX]
            await e.answer()
            msg = await e.get_message()
            items, seen, last_ex = [], set(), None
            for n, pl in enumerate(chosen, 1):
                try:
                    await msg.edit(f"در حال دریافت ویدیوهای فولدرها ({n}/{len(chosen)}) ...")
                except Exception:
                    pass
                try:
                    _, entries = await asyncio.to_thread(
                        list_flat, f"https://www.youtube.com/playlist?list={pl['id']}", CH_LIST)
                except Exception as ex:
                    last_ex = ex
                    continue
                for x in entries:
                    if x["id"] in seen:
                        continue
                    seen.add(x["id"])
                    items.append({"id": x["id"], "title": x.get("title") or x["id"], "dur": x.get("duration")})
            if not items:
                await msg.edit(friendly_error(last_ex) if last_ex else "فولدرهای انتخابی خالی‌ان یا در دسترس نیستن.")
                return
            nsk = hashlib.md5(f"{sk}{time.time()}".encode()).hexdigest()[:6]
            selections[nsk] = {
                "uid": s["uid"], "kind": "videos", "ck": s["ck"], "tab": "playlists-multi", "page": 0,
                "chosen": set(), "title": f"{len(chosen)} فولدر انتخابی", "items": items,
            }
            cap(selections, 60)
            await show_selection(msg, nsk)
        elif action == "sc":                    # ادامه: انتخاب کیفیت
            if not s["chosen"]:
                await e.answer("اول حداقل یک مورد رو انتخاب کن.", alert=True)
                return
            n = min(len(s["chosen"]), SEL_MAX)
            await e.answer()

            async def go(styled):
                rows = [
                    [btn("360p", f"sq:{sk}:360".encode(), "success", styled),
                     btn("480p", f"sq:{sk}:480".encode(), "success", styled)],
                    [btn("720p", f"sq:{sk}:720".encode(), "primary", styled),
                     btn("1080p", f"sq:{sk}:1080".encode(), "danger", styled)],
                    [btn("MP3 128", f"sq:{sk}:mp3".encode(), "primary", styled),
                     btn("MP3 320", f"sq:{sk}:mp3hq".encode(), "primary", styled)],
                    [Button.inline("برگشت به لیست", f"sp:{sk}:{s['page']}".encode())],
                ]
                note = f"\n(حداکثر {SEL_MAX} مورد در هر دسته؛ بقیه نادیده گرفته میشن)" if len(s["chosen"]) > SEL_MAX else ""
                await e.edit(f"{n} مورد انتخاب شد. کیفیت رو انتخاب کن:{note}", buttons=rows)

            await with_style(go)
        elif action == "sq":                    # شروع دانلود دسته‌ای
            uid = e.sender_id
            if uid in busy:
                await e.answer("یه دانلود در حال انجامه.", alert=True)
                return
            ids = [s["items"][i]["id"] for i in sorted(s["chosen"])][:SEL_MAX]
            if not ids:
                await e.answer("چیزی انتخاب نشده.", alert=True)
                return
            await e.answer("شروع شد")
            try:
                await e.edit(f"دانلود {len(ids)} مورد شروع شد. هر کدوم آماده شد جدا فرستاده میشه.", buttons=[])
            except Exception:
                pass
            busy.add(uid)
            try:
                await run_playlist(e.chat_id, uid, ids, parts[2])
            finally:
                busy.discard(uid)

    @client.on(events.NewMessage(
        incoming=True,
        func=lambda e: e.is_private and not (e.raw_text or "").startswith("/"),
    ))
    async def on_text(e):
        if not ok(e):
            return
        uid, text = e.sender_id, (e.raw_text or "").strip()
        U(uid)

        # ---- برش: منتظر بازه زمانی ----
        aw = awaiting.get(uid)
        if aw:
            if text in ("لغو", "cancel"):
                awaiting.pop(uid, None)
                await e.respond("لغو شد.")
                return
            mt = RANGE_RE.match(text)
            if not mt:
                await e.respond("فرمت درست نیست. مثال: 1:20-2:45  (برای انصراف بنویس: لغو)")
                return
            start, end = to_seconds(mt.group(1)), to_seconds(mt.group(2))
            try:
                meta = await ensure_meta(aw["vid"])
            except Exception as ex:
                awaiting.pop(uid, None)
                await e.respond(friendly_error(ex))
                return
            if end <= start or end > meta["duration"] or end - start > CLIP_MAX:
                await e.respond(f"بازه نامعتبره (طول ویدیو {fmt_duration(meta['duration'])}، حداکثر برش {fmt_duration(CLIP_MAX)}).")
                return
            awaiting.pop(uid, None)
            if uid in busy:
                await e.respond("یه دانلود در حال انجامه.")
                return
            pref = U(uid)["q"]
            choice = pick_quality(meta, pref if pref != "ask" else "720")
            busy.add(uid)
            try:
                await deliver(e.chat_id, uid, meta["id"], choice, trim=(start, end))
            finally:
                busy.discard(uid)
            return

        # ---- لینک ----
        urls = [u if u.lower().startswith("http") else "https://" + u for u in URL_RE.findall(text)[:3]]
        if HANDLE_RE.match(text):
            urls = [f"https://www.youtube.com/{text}"]
        if urls:
            if time.time() - last_use.get(uid, 0) < COOLDOWN:
                await e.respond("یکم صبر کن و دوباره بفرست.")
                return
            last_use[uid] = time.time()
            for url in urls:
                pm = PL_RE.search(url)
                cm = CH_RE.search(url)
                try:
                    if cm:
                        await open_channel(e.chat_id, uid, cm.group(1), (cm.group(2) or "").lower())
                    elif pm:
                        await show_playlist(e.chat_id, url, pm.group(1))
                    else:
                        await send_card(e.chat_id, uid, url)
                except Exception:
                    log.exception("handle url failed")
            return

        # ---- جستجو ----
        if 2 <= len(text) <= 100:
            if time.time() - last_use.get(uid, 0) < COOLDOWN:
                await e.respond("یکم صبر کن و دوباره بفرست.")
                return
            last_use[uid] = time.time()
            msg = await e.respond("در حال جستجو ...")
            try:
                _, entries = await asyncio.to_thread(list_flat, f"ytsearch6:{text}", 6)
            except Exception as ex:
                await msg.edit(friendly_error(ex))
                return
            if not entries:
                await msg.edit("چیزی پیدا نشد.")
                return
            rows = []
            for i, x in enumerate(entries, 1):
                dur = f" ({fmt_duration(x['duration'])})" if x.get("duration") else ""
                rows.append([Button.inline(f"{i}. {(x.get('title') or '')[:38]}{dur}", f"sr:{x['id']}".encode())])
            await msg.edit(f"نتایج جستجو برای «{text}»:", buttons=rows)
            return

    @client.on(events.CallbackQuery(pattern=rb"^sr:"))
    async def on_search_pick(e):
        if not ok(e):
            await e.answer()
            return
        vid = e.data.decode().split(":", 1)[1]
        await e.answer()
        await send_card(e.chat_id, e.sender_id, f"https://www.youtube.com/watch?v={vid}")

    # ---------------- Callbacks ----------------
    @client.on(events.CallbackQuery(pattern=rb"^cx:"))
    async def on_cancel(e):
        uid = int(e.data.decode().split(":")[1])
        st = active.get(uid)
        if e.sender_id == uid and st:
            st["cancel"] = True
            cancelled.add(uid)
            await e.answer("در حال لغو ...")
        else:
            await e.answer()

    @client.on(events.CallbackQuery(pattern=rb"^sb:"))
    async def on_sub_pick(e):
        if not ok(e):
            await e.answer()
            return
        _, vid, lang = e.data.decode().split(":", 2)
        await e.answer("در حال دریافت زیرنویس")
        outdir = tempfile.mkdtemp(prefix="sub_")
        try:
            meta = await ensure_meta(vid)
            path = await asyncio.to_thread(get_subs, meta["url"], lang, outdir)
            if not path:
                await client.send_message(e.chat_id, "زیرنویس این زبان در دسترس نیست.")
                return
            await client.send_file(e.chat_id, path, caption=f"{meta['title'][:150]}\nزیرنویس: {lang}", force_document=True)
        except Exception as ex:
            await client.send_message(e.chat_id, friendly_error(ex))
        finally:
            shutil.rmtree(outdir, ignore_errors=True)

    @client.on(events.CallbackQuery(pattern=rb"^yt:"))
    async def on_pick(e):
        if not ok(e):
            await e.answer()
            return
        _, vid, choice = e.data.decode().split(":", 2)
        uid = e.sender_id

        if choice == "cover":
            await e.answer()
            await client.send_file(e.chat_id, f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg")
            return

        try:
            meta = await ensure_meta(vid)
        except Exception as ex:
            await e.answer("خطا در دریافت اطلاعات ویدیو.", alert=True)
            return

        if choice == "subs":
            await e.answer()
            if not meta["subs"]:
                await client.send_message(e.chat_id, "این ویدیو زیرنویس نداره.")
                return
            btns = [Button.inline(l, f"sb:{vid}:{l}".encode()) for l in meta["subs"]]
            rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
            await client.send_message(e.chat_id, "زبان زیرنویس رو انتخاب کن:", buttons=rows)
            return

        if choice == "clip":
            awaiting[uid] = {"vid": vid}
            await e.answer()
            await client.send_message(
                e.chat_id,
                f"بازه‌ی زمانی رو بفرست. مثال: 1:20-2:45\n"
                f"(طول ویدیو {fmt_duration(meta['duration'])}، حداکثر برش {fmt_duration(CLIP_MAX)}؛ برای انصراف بنویس: لغو)")
            return

        if uid in busy:
            await e.answer("یه دانلود در حال انجامه؛ صبر کن تموم بشه.", alert=True)
            return
        await e.answer("شروع شد")
        busy.add(uid)
        try:
            await deliver(e.chat_id, uid, vid, choice)
        finally:
            busy.discard(uid)

    return sub_loop


async def set_commands(client):
    try:
        from telethon.tl.functions.bots import SetBotCommandsRequest
        from telethon.tl.types import BotCommand, BotCommandScopeDefault
        cmds = [("start", "شروع"), ("help", "راهنما"), ("settings", "تنظیمات"), ("history", "دانلودهای اخیر"),
                ("sub", "اعلان ویدیوی جدید کانال"), ("subs", "کانال‌های زیر نظر"), ("limit", "سهمیه امروز")]
        await client(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(), lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in cmds]))
    except Exception:
        log.warning("set_commands failed", exc_info=True)


async def main():
    init_style()
    client = TelegramClient("/tmp/yt_bot", API_ID, API_HASH)
    client.parse_mode = None  # متن ساده
    sub_loop = register(client)
    await client.start(bot_token=BOT_TOKEN)
    await set_commands(client)
    asyncio.create_task(sub_loop())
    log.info("YT bot started (max %s MB, state=%s)", MAX_MB, STATE_PATH)
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())

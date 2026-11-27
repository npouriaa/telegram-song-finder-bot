"""Song finder bot: reply «آهنگش؟» to a video/voice/audio in a group (or send one in private).
Message 1: cover, title, artist, album. Message 2: the song file.
Recognition: Shazam (unofficial, via shazamio). File: YouTube search via yt-dlp.
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import contextvars
import datetime as dt
from pathlib import Path

import aiohttp
import jdatetime
import imageio_ffmpeg
import yt_dlp
from aiohttp_retry import ExponentialRetry
from shazamio import HTTPClient, Shazam

HERE = Path(__file__).parent
for line in (HERE / ".env").read_text().splitlines():
    m = re.match(r"\s*([A-Z_]+)\s*=\s*(.*)\s*$", line)
    if m:
        os.environ.setdefault(m[1], m[2])
TOKEN = os.environ["BOT_TOKEN"]
PROXY = os.environ.get("HTTPS_PROXY") or None
API = f"https://api.telegram.org/bot{TOKEN}"
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
MAX_IN = 20 * 1024 * 1024  # bots cannot download bigger files
MAX_SONG_SECONDS = 15 * 60
JOBS = asyncio.Semaphore(2)  # at most two songs processed at once
CACHE_FILE = HERE / "cache.json"
cache = json.loads(CACHE_FILE.read_text()) if CACHE_FILE.exists() else {}
if not isinstance(cache.get("audio"), dict):  # older flat layout
    cache = {"audio": cache, "media": {}}
# cache["audio"]: shazam key -> Telegram file_id of the song we sent (no second download)
# cache["media"]: Telegram file_unique_id of a video/voice -> [info, sure] (no second Shazam call)


def save_cache():
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False))

# ---------- logs ----------
# Every line: Tehran date and time, who, where, what. The "who | where" part is set once per
# update and follows the work into tasks and threads (contextvars).
TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))
WHO = contextvars.ContextVar("who", default="-")


def log(*parts, **_):
    now = dt.datetime.now(TEHRAN)
    stamp = jdatetime.datetime.fromgregorian(datetime=now).strftime("%Y/%m/%d %H:%M:%S")
    print(f"[{stamp}] {WHO.get()} | " + " ".join(str(p) for p in parts), flush=True)


def describe(user: dict | None, chat: dict | None) -> str:
    u = user or {}
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "?"
    who = f"{name}" + (f" (@{u['username']})" if u.get("username") else "") + f" id:{u.get('id')}"
    c = chat or {}
    where = "پی‌وی" if c.get("type") == "private" else f"گروه «{c.get('title', '?')}» id:{c.get('id')}"
    return f"{who} | {where}"


def norm(s: str) -> str:
    s = re.sub("[يى]", "ی", s).replace("ك", "ک").replace("آ", "ا")
    s = re.sub("[‌‎‏ـ؟?!.]", " ", s)
    return re.sub(r"\s+", " ", s).strip().lower()


# matched after norm(): آ→ا, ?/؟ and spaces ignored, so «آهنگش ؟» and «اهنگش?» are the same.
# Built the same way for each word people use for a song.
NOUNS = ["اهنگ", "موزیک", "ترک"]
# the whole message must be one of these, so «موزیکش قشنگه» under a video stays quiet
TRIGGERS = {norm(p.format(n=n)) for n in NOUNS for p in (
    "{n}ش", "{n}ش چیه", "اسم {n}", "اسم {n}ش", "اسم {n} چیه", "اسم {n}ش چیه", "{n} چیه", "{n}ه چیه",
    "این {n} چیه", "این {n}ه چیه", "اسم این {n} چیه", "چه {n}یه", "{n}و بگو", "{n}ش رو بگو", "{n}شو بگو")}
# «آهنگ؟» only counts as the whole message and with a question mark,
# so «آهنگ» or «آهنگ قشنگیه» under a video stays quiet
EXACT = {n + end for n in NOUNS for end in ("", "ه", "و", "ا")}
# what /words shows people (spaces, ?, ؟ and آ/ا never matter)
WORDS_HELP = ["آهنگ؟ / موزیک؟ / ترک؟", "آهنگش؟ / موزیکش؟ / ترکش؟", "اسم آهنگ؟ / اسم موزیک؟ / اسم ترک؟",
              "اسم آهنگش؟ / اسم موزیکش؟ / اسم ترکش؟", "آهنگ چیه؟ / موزیک چیه؟ / ترک چیه؟",
              "این آهنگ چیه؟ / این موزیک چیه؟ / این ترک چیه؟", "چه آهنگیه؟ / چه موزیکیه؟ / چه ترکیه؟",
              "آهنگو بگو / موزیکو بگو / ترکو بگو", "/song"]
session: aiohttp.ClientSession
BOT_USER = ""


def esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def api(method: str, data=None, **kw):
    async with session.post(f"{API}/{method}", json=data if data is not None and not isinstance(data, aiohttp.FormData) else None,
                            data=data if isinstance(data, aiohttp.FormData) else None, proxy=PROXY, **kw) as r:
        j = await r.json()
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]


def media_of(msg: dict):
    """The file in a message that may carry a song, with its duration."""
    for kind in ("video", "voice", "audio", "video_note"):
        if msg.get(kind):
            return msg[kind]
    doc = msg.get("document")
    if doc and re.match(r"(audio|video)/", doc.get("mime_type", "")):
        return doc
    return None


def is_trigger(msg: dict) -> bool:
    text = msg.get("text") or ""
    if text.startswith("/"):
        return False
    t = norm(text)
    if t in EXACT:
        return bool(re.search(r"[?؟]", text))  # «آهنگ؟» yes, a bare «آهنگ» no
    return t in TRIGGERS


async def reply(chat_id, to_id, text):
    return await api("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                     "reply_parameters": {"message_id": to_id, "allow_sending_without_reply": True}})


async def edit(chat_id, mid, text, markup=None):
    body = {"chat_id": chat_id, "message_id": mid, "text": text}
    if markup:
        body["reply_markup"] = markup
    try:
        await api("editMessageText", body)
    except RuntimeError as e:
        log("edit:", e, flush=True)


# "try again" buttons: what to redo, kept in memory (a restart forgets them; the button then says so)
RETRIES: dict[str, tuple] = {}


def retry_kb(kind: str, *payload) -> dict:
    rid = os.urandom(4).hex()
    RETRIES[rid] = (kind, *payload)
    if len(RETRIES) > 500:  # keep it small
        RETRIES.pop(next(iter(RETRIES)))
    return {"inline_keyboard": [[{"text": "🔄 تلاش دوباره", "callback_data": "retry:" + rid}]]}


async def delete(chat_id, mid):
    try:
        await api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
    except RuntimeError:
        pass


# ---------- recognition ----------
def cut(src: Path, dst: Path, start: float):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", str(start), "-t", "12", "-i", str(src),
                    "-vn", "-ac", "1", "-ar", "16000", str(dst)], check=True, timeout=60)


# fail fast instead of shazamio's default 20 retries (up to ~2 minutes when Shazam throttles)
class RateLimited(Exception):
    pass


COOLDOWN = 15  # seconds to leave Shazam alone after it says "rate limited" (it recovers in ~10s)
MIN_GAP = 3  # seconds between any two Shazam calls
limited_until = 0.0
last_call = 0.0
shazam = Shazam(http_client=HTTPClient(retry_options=ExponentialRetry(attempts=3, start_timeout=1, max_timeout=4)))


MIX_WORDS = re.compile(r"remix|\bmix\b|medley|mashup|megamix|party|dorehami|دورهمی|ریمیکس|میکس", re.I)


def is_mix(t: dict) -> bool:
    """A DJ set or party medley: Shazam often lands on these when the original is inside them."""
    info = track_info(t)
    return info["artist"].lower().startswith("dj") or bool(MIX_WORDS.search(f"{info['title']} {info['album'] or ''}"))


def windows(duration: float, spots) -> list[float]:
    if duration <= 15:
        return [0.0]
    last = duration - 12
    return [round(last * p, 1) for p in spots]


async def recognize(src: Path, duration: float, work: Path, on_wait):
    """Returns (track, sure, mix, alt); alt is the remix when the original was found inside it.
    Two windows that agree are trusted; if they disagree a third breaks the tie (one window alone
    is easily fooled when people talk over the music). If the answer is a DJ mix or remix, a few
    more windows look for the plain single inside it. Shazam throttles bursts, so calls are capped."""

    async def one(i, s):
        global limited_until, last_call
        clip = work / f"clip{i}.ogg"
        await asyncio.to_thread(cut, src, clip, s)
        for _ in range(4):
            # one shared pace for all jobs: a gap between calls, and a pause after "rate limited"
            now = time.time()
            if limited_until > now:
                await on_wait()
                await asyncio.sleep(limited_until - now)
            gap = last_call + MIN_GAP - time.time()
            if gap > 0:
                await asyncio.sleep(gap)
            last_call = time.time()
            try:
                res = await shazam.recognize(clip.read_bytes(), proxy=PROXY)
            except Exception as e:
                if "rate limit" in str(e).lower():
                    limited_until = time.time() + COOLDOWN
                    continue
                log("recognize:", e, flush=True)  # too short or silent piece
                return None
            return res.get("track")
        raise RateLimited()

    found = []
    best, sure = None, False
    for i, s in enumerate(windows(duration, [0.3, 0.8, 0.55])):
        t = await one(i, s)
        log(f"تیکه‌ی ثانیه‌ی {s:.0f}:", f"{t.get('title')} - {t.get('subtitle')}" if t else "چیزی پیدا نشد")
        if t:
            found.append(t)
        keys = [x["key"] for x in found]
        top = max(set(keys), key=keys.count) if keys else None
        if top and keys.count(top) >= 2:
            best, sure = next(x for x in found if x["key"] == top), True
            break
        if i == 1 and not found:
            return None, False, False, None  # nothing in two windows: probably no music Shazam knows
    if not found:
        return None, False, False, None
    if not best:
        best, sure = found[0], duration <= 15

    if is_mix(best):
        # look for the original single inside the mix
        # short clips: shift the start a little instead
        extra = windows(duration, [0.95, 0.05, 0.55]) if duration > 15 else [1.5, 3.0]
        for j, s in enumerate(extra):
            t = await one(10 + j, s)
            log(f"تیکه‌ی ثانیه‌ی {s:.0f} (دنبال آهنگ اصلی):", f"{t.get('title')} - {t.get('subtitle')}" if t else "چیزی پیدا نشد")
            if t and not is_mix(t):
                log("آهنگ اصلی داخل میکس پیدا شد:", t.get("title"), "-", t.get("subtitle"), "| ریمیکس:", best.get("title"), "-", best.get("subtitle"))
                return t, False, False, best
        log("فقط میکس پیدا شد:", best.get("title"), "-", best.get("subtitle"))
        return best, False, True, None
    log("پیدا شد:", best.get("title"), "-", best.get("subtitle"), "(مطمئن)" if sure else "(نامطمئن)")
    return best, sure, False, None


def track_info(t: dict) -> dict:
    meta = {}
    for sec in t.get("sections", []):
        if sec.get("type") == "SONG":
            for m in sec.get("metadata", []):
                meta[m.get("title")] = m.get("text")
    cover = (t.get("images") or {}).get("coverarthq") or (t.get("images") or {}).get("coverart")
    return {"key": t.get("key"), "title": t.get("title", ""), "artist": t.get("subtitle", ""),
            "album": meta.get("Album"), "year": meta.get("Released"), "cover": cover}


# ---------- the file ----------
class NoFile(Exception):
    """Why the song file could not be fetched, in words for the user."""


def fetch_song(query: str, work: Path) -> Path | None:
    """Search YouTube and take the first result that is song-length (skips hour-long mixes)."""
    base = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "proxy": PROXY,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "js_runtimes": {"node": {"path": shutil.which("node") or "/usr/bin/node"}},
    }
    found = []
    for attempt in range(3):
        try:
            with yt_dlp.YoutubeDL({**base, "extract_flat": True}) as y:
                found = y.extract_info(f"ytsearch6:{query}", download=False).get("entries") or []
            break
        except yt_dlp.utils.DownloadError as e:
            log(f"search try {attempt + 1}:", str(e)[:120], flush=True)
            if attempt == 2:
                raise
            time.sleep(2)
    pick = next((e for e in found if 60 <= (e.get("duration") or 0) <= MAX_SONG_SECONDS), None)
    log(f"جستجوی یوتیوب «{query}» ← «{pick and pick.get('title')}» ({pick and pick.get('duration')} ثانیه)")
    if not pick:
        raise NoFile("تو یوتیوب فقط نسخه‌های خیلی طولانی (میکس یا لایو) ازش بود، نسخه‌ی معمولی آهنگ پیدا نشد.")
    opts = {
        **base,
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(work / "song.%(ext)s"),
        "ffmpeg_location": FFMPEG,
        # m4a from YouTube is copied as is (no re-encoding, so almost no CPU)
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "160"}],
    }
    url = pick.get("url") or f"https://www.youtube.com/watch?v={pick['id']}"
    t0 = time.time()
    for attempt in range(3):  # the proxy sometimes drops a TLS handshake; try again before giving up
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                y.download([url])
            break
        except yt_dlp.utils.DownloadError as e:
            log(f"download try {attempt + 1}:", str(e)[:120], flush=True)
            if attempt == 2:
                raise
            time.sleep(2)
    out = work / "song.m4a"
    log(f"دانلود از یوتیوب تموم شد ({time.time() - t0:.0f} ثانیه)")
    return out if out.exists() else None


async def send_file(chat_id, to_id, info: dict, work: Path, status=None):
    if info["key"] in cache["audio"]:  # sent before: reuse Telegram's copy, no download
        try:
            await api("sendAudio", {"chat_id": chat_id, "audio": cache["audio"][info["key"]],
                                    "reply_parameters": {"message_id": to_id, "allow_sending_without_reply": True}})
            if status:
                await delete(chat_id, status)
            return log(f"✅ آهنگ «{info['title']}» از «{info['artist']}» فرستاده شد (فوری، از قبل تو تلگرام بود)")
        except RuntimeError:
            cache["audio"].pop(info["key"], None)
    if status:
        await edit(chat_id, status, "⏳ در حال ارسال آهنگ…")
    else:
        status = (await reply(chat_id, to_id, "⏳ در حال ارسال آهنگ…"))["message_id"]
    t0 = time.time()
    why, again = None, True
    try:
        path = await asyncio.wait_for(asyncio.to_thread(fetch_song, f"{info['artist']} - {info['title']}", work), 180)
        if not path:
            why = "دانلود تموم شد ولی فایلش ساخته نشد."
        elif path.stat().st_size > 49 * 1024 * 1024:
            why, again = "فایلش بیشتر از ۵۰ مگه و تلگرام اجازه نمیده ربات فایل به این بزرگی بفرسته.", False
    except NoFile as e:
        why, again = str(e), False
    except asyncio.TimeoutError:
        why = "دانلودش خیلی طول کشید (اینترنت سرور کند بود)."
    except Exception as e:
        log("download:", e, flush=True)
        why = "اتصال به سرور دانلود قطع شد."
    if why:
        log("فایل نیومد:", info["title"], "| دلیل:", why)
        return await edit(chat_id, status, f"😕 فایل این آهنگ رو نتونستم بیارم.\nدلیلش: {why}",
                          retry_kb("file", to_id, info) if again else None)
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("title", info["title"])
    form.add_field("performer", info["artist"])
    form.add_field("reply_parameters", json.dumps({"message_id": to_id, "allow_sending_without_reply": True}))
    form.add_field("audio", path.open("rb"), filename=f"{info['artist']} - {info['title']}"[:110] + ".m4a", content_type="audio/mp4")
    if info["cover"]:
        try:
            async with session.get(info["cover"].replace("400x400", "320x320"), proxy=PROXY) as r:
                if r.status == 200:
                    form.add_field("thumbnail", await r.read(), filename="cover.jpg", content_type="image/jpeg")
        except aiohttp.ClientError:
            pass
    try:
        sent = await api("sendAudio", form, timeout=aiohttp.ClientTimeout(total=300))
    except Exception as e:
        log("upload:", e, flush=True)
        return await edit(chat_id, status, "😕 فایل این آهنگ رو نتونستم بفرستم.\nدلیلش: ارسال فایل به تلگرام قطع شد.",
                          retry_kb("file", to_id, info))
    await delete(chat_id, status)
    log(f"✅ آهنگ «{info['title']}» از «{info['artist']}» فرستاده شد ({time.time() - t0:.0f} ثانیه)")
    cache["audio"][info["key"]] = sent["audio"]["file_id"]
    save_cache()


async def download(media: dict, work: Path) -> Path:
    f = await api("getFile", {"file_id": media["file_id"]})
    src = work / "in"
    async with session.get(f"https://api.telegram.org/file/bot{TOKEN}/{f['file_path']}", proxy=PROXY) as r:
        src.write_bytes(await r.read())
    return src


# ---------- one request ----------
async def handle(chat_id: int, to_id: int, media: dict, status=None):
    if media.get("file_size", 0) > MAX_IN:
        return await reply(chat_id, to_id, "😕 این فایل بیشتر از ۲۰ مگه.\nدلیلش: تلگرام به ربات‌ها اجازه نمیده فایل بالای ۲۰ مگ رو دانلود کنن.\nیه تیکه‌ی کوتاه‌تر از ویدیو رو بفرست، یا از صداش ویس بگیر.")
    if status:
        await edit(chat_id, status, "🔎 دارم آهنگشو پیدا می‌کنم…")
    else:
        status = (await reply(chat_id, to_id, "🔎 دارم آهنگشو پیدا می‌کنم…"))["message_id"]
    async with JOBS:
        work = Path(tempfile.mkdtemp(prefix="song-"))
        try:
            uid = media.get("file_unique_id")
            log("درخواست", uid, "(تو حافظه هست)" if uid in cache["media"] else "(جدید)")
            if uid and uid in cache["media"]:  # same video/voice was found before (forwards keep this id)
                info, sure, *rest = cache["media"][uid]
                alt = rest[0] if rest else None
                log("از حافظه:", info["title"], "-", info["artist"],
                    f"| ریمیکس: {alt['title']} - {alt['artist']}" if alt else "")
            else:
                src = await download(media, work)
                waited = False

                async def on_wait():
                    nonlocal waited
                    if not waited:
                        waited = True
                        await edit(chat_id, status, "⏳ سرور یکم شلوغه، چند ثانیه صبر کن…")

                try:
                    track, sure, mix, alt_track = await recognize(src, float(media.get("duration") or 0), work, on_wait)
                except RateLimited:
                    return await edit(chat_id, status, "😕 سرور الان خیلی شلوغه؛ چند لحظه دیگه دوباره امتحان کن.",
                                      retry_kb("find", to_id, media))
                if not track:
                    log("آهنگ پیدا نشد")
                    return await edit(chat_id, status, "آهنگشو پیدا نکردم 😕\nاگه صدای حرف زدن یا نویز زیاده، یه تیکه‌ی دیگه رو امتحان کن.")
                info = track_info(track)
                info["mix"] = mix
                alt = track_info(alt_track) if alt_track else None
                if uid:  # remember every answer, so a forward or second reply is instant
                    cache["media"][uid] = [info, sure, alt]
                    save_cache()
            await delete(chat_id, status)
            status = None
            if alt:  # both the original and a remix: let the person choose which file
                log(f"دو گزینه نشون داده شد: ۱) اصلی: {info['title']} - {info['artist']}  ۲) ریمیکس: {alt['title']} - {alt['artist']}")
                return await offer_choice(chat_id, to_id, info, alt)
            if info.get("mix"):
                lines = ["🎛 این یه میکس یا ریمیکسه؛ آهنگ اصلی ممکنه داخلش باشه:"]
            else:
                lines = [] if sure else ["🤔 مطمئن نیستم، ولی احتمالاً اینه:"]
            lines += [f"🎵 <b>{esc(info['title'])}</b>", f"🎤 {esc(info['artist'])}"]
            if info["album"]:
                lines.append(f"💿 {esc(info['album'])}")
            if info["year"]:
                lines.append(f"📅 {esc(info['year'])}")
            caption = "\n".join(lines)
            log(f"اسم و کاور فرستاده شد: {info['title']} - {info['artist']}"
                + (" (میکس)" if info.get("mix") else "" if sure else " (نامطمئن)"))
            rp = {"message_id": to_id, "allow_sending_without_reply": True}
            if info["cover"]:
                try:
                    await api("sendPhoto", {"chat_id": chat_id, "photo": info["cover"], "caption": caption, "parse_mode": "HTML", "reply_parameters": rp})
                except RuntimeError:
                    await reply(chat_id, to_id, caption)
            else:
                await reply(chat_id, to_id, caption)
            await send_file(chat_id, to_id, info, work)
        except Exception as e:
            log("job failed:", e, flush=True)
            if status:
                await edit(chat_id, status, "😕 یه مشکلی پیش اومد (احتمالاً اتصال قطع شد).", retry_kb("find", to_id, media))
        finally:
            shutil.rmtree(work, ignore_errors=True)


CHOICES: dict[str, tuple] = {}  # original-or-remix buttons (kept in memory, like RETRIES)


async def offer_choice(chat_id, to_id, original: dict, remix: dict):
    rid = os.urandom(4).hex()
    CHOICES[rid] = (to_id, original, remix)
    if len(CHOICES) > 500:
        CHOICES.pop(next(iter(CHOICES)))
    caption = ("🎶 <b>دو تا نسخه پیدا کردم:</b>\n\n"
               f"🎵 اصلی: <b>{esc(original['title'])}</b> — {esc(original['artist'])}\n"
               f"🎛 ریمیکس: <b>{esc(remix['title'])}</b> — {esc(remix['artist'])}\n\n"
               "کدومو می‌خوای؟ 👇")
    kb = {"inline_keyboard": [[{"text": "🎵 آهنگ اصلی", "callback_data": f"pick:{rid}:o"},
                               {"text": "🎛 ریمیکس", "callback_data": f"pick:{rid}:r"}]]}
    body = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML", "reply_markup": kb,
            "reply_parameters": {"message_id": to_id, "allow_sending_without_reply": True}}
    cover = original["cover"] or remix["cover"]
    try:
        if not cover:
            raise RuntimeError("no cover")
        await api("sendPhoto", {**body, "photo": cover})
    except RuntimeError:
        body["text"] = body.pop("caption")
        await api("sendMessage", body)
    log("دکمه‌های «🎵 آهنگ اصلی» و «🎛 ریمیکس» نشون داده شد")


async def on_pick(q: dict, rid: str, which: str):
    job = CHOICES.get(rid)  # not removed: both buttons can be used
    await api("answerCallbackQuery", {"callback_query_id": q["id"],
                                      "text": ("🎵 آهنگ اصلی" if which == "o" else "🎛 ریمیکس") + " رو می‌فرستم…"
                                      if job else "این دکمه منقضی شده؛ دوباره ریپلای بزن."})
    if not job:
        return
    to_id, original, remix = job
    chosen = original if which == "o" else remix
    log("انتخاب کرد:", "آهنگ اصلی" if which == "o" else "ریمیکس", f"({chosen['title']} - {chosen['artist']})")
    work = Path(tempfile.mkdtemp(prefix="song-"))
    try:
        async with JOBS:
            await send_file(q["message"]["chat"]["id"], to_id, original if which == "o" else remix, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------- private chat ----------
OWNER = "npouriaa"


def add_url():
    return f"https://t.me/{BOT_USER}?startgroup=true"


def menu_kb():
    return {"inline_keyboard": [
        [{"text": "📖 راهنما", "callback_data": "help"}, {"text": "ℹ️ درباره‌ی ربات", "callback_data": "info"}],
        [{"text": "🗣 کلمه‌ها", "callback_data": "words"}, {"text": "💡 نکته‌ها", "callback_data": "tips"}],
        [{"text": "📊 آمار", "callback_data": "stats"}],
        [{"text": "➕ افزودن ربات به گروه", "url": add_url()}],
    ]}


def back_kb():
    return {"inline_keyboard": [[{"text": "⬅️ برگشت", "callback_data": "home"}], [{"text": "➕ افزودن ربات به گروه", "url": add_url()}]]}


def page(name: str, first_name: str = "") -> str:
    hi = f"سلام {esc(first_name)} 👋" if first_name else "سلام 👋"
    if name == "home":
        return (f"{hi}\n\n🎧 <b>آهنگ‌یاب</b>\n"
                "یه ویدیو، ویس، فایل صوتی یا ویدیو مسیج بفرست؛\n"
                "اسم آهنگ، خواننده، آلبوم و کاورش رو میگم و خود آهنگ رو هم برات می‌فرستم 🎵\n\n"
                "👇 همین الان یه ویدیو بفرست یا از منوی زیر شروع کن\n\n"
                "⚠️ <i>این نسخه‌ی اولیه‌ی رباته؛ ممکنه یکم کند باشه یا گاهی مشکل داشته باشه. "
                f"اگه مشکلی دیدی به سازنده (@{OWNER}) بگو 🙏</i>")
    if name == "help":
        return ("📖 <b>راهنما</b>\n\n"
                "<b>تو پی‌وی:</b>\n"
                "ویدیو، ویس، آهنگ یا ویدیو مسیج رو بفرست یا فوروارد کن. همین!\n\n"
                "<b>تو گروه:</b>\n"
                "۱) رباتو به گروه اضافه کن\n"
                "۲) رو پیامی که آهنگ داره ریپلای بزن و بنویس:\n"
                "«آهنگ؟» یا «آهنگش؟» یا «اسم آهنگ؟» یا /song\n"
                "(همه‌ی کلمه‌ها: /words)\n\n"
                "<b>دستورها:</b>\n"
                "/start منوی اصلی\n"
                "/help همین راهنما\n"
                "/words کلمه‌هایی که ربات بهشون گوش میده\n"
                "/tips برای اینکه بهتر پیدا کنه\n"
                "/stats آمار ربات\n"
                "/add افزودن به گروه\n"
                "/info درباره‌ی ربات و سازنده")
    if name == "words":
        return ("🗣 <b>ربات به این کلمه‌ها گوش میده</b>\n\n"
                "رو ویدیو، ویس، ویدیو مسیج یا فایل صوتی ریپلای بزن و یکی از اینا رو بنویس:\n\n"
                + "\n".join(f"• {esc(w)}" for w in WORDS_HELP)
                + "\n\nفاصله و «آ» یا «ا» فرقی نمی‌کنه («اهنگش ؟» هم کار می‌کنه).\n"
                "فقط تک‌کلمه‌ای‌ها (آهنگ، موزیک، ترک) حتماً علامت سؤال می‌خوان: «ترک؟»")
    if name == "tips":
        return ("💡 <b>برای اینکه بهتر پیدا کنه</b>\n\n"
                "• هر چی آهنگ بلندتر و حرف زدن روش کمتر، بهتر\n"
                "• حداقل ۱۰ ثانیه از آهنگ تو ویدیو باشه\n"
                "• اگه اولش حرف می‌زنید، ربات خودش تیکه‌های دیگه رو هم گوش میده\n"
                "• میکس‌ها و ریمیکس‌ها رو مشخص می‌کنه و دنبال آهنگ اصلی می‌گرده\n"
                "• فایل‌های بالای ۲۰ مگ رو تلگرام به ربات نمیده\n"
                "• آهنگی که یه بار پیدا شده، دفعه‌ی بعد فوری میاد ⚡️")
    if name == "info":
        return ("ℹ️ <b>درباره‌ی آهنگ‌یاب</b>\n\n"
                f"👨‍💻 ساخته‌ی: @{OWNER}\n"
                "🎧 کارش: پیدا کردن اسم و خود آهنگ از روی ویدیو و صدا\n"
                "🌍 آهنگای ایرانی و خارجی رو می‌شناسه\n"
                "👥 تو پی‌وی و گروه کار می‌کنه\n\n"
                f"پیشنهاد، مشکل یا سفارش ربات داشتی، به @{OWNER} پیام بده 🙌")
    if name == "stats":
        return ("📊 <b>آمار</b>\n\n"
                f"🎵 ویدیو و صداهایی که آهنگشون پیدا شده: {len(cache['media'])}\n"
                f"📥 آهنگ‌هایی که فایلشون ارسال شده: {len(cache['audio'])}")
    return ""


async def show_page(chat_id, name, first_name="", message_id=None):
    body = {"chat_id": chat_id, "text": page(name, first_name), "parse_mode": "HTML",
            "reply_markup": menu_kb() if name == "home" else back_kb(), "link_preview_options": {"is_disabled": True}}
    if message_id:
        try:
            return await api("editMessageText", {**body, "message_id": message_id})
        except RuntimeError:
            pass
    return await api("sendMessage", body)


async def on_callback(q: dict):
    m = q.get("message")
    WHO.set(describe(q.get("from"), m and m.get("chat")))
    label = next((b.get("text") for row in ((m or {}).get("reply_markup") or {}).get("inline_keyboard", [])
                  for b in row if b.get("callback_data") == q.get("data")), q.get("data"))
    log(f"زد رو دکمه‌ی «{label}»")
    data = q.get("data") or ""
    if m and data.startswith("pick:"):
        _, rid, which = data.split(":")
        return await on_pick(q, rid, which)
    if m and data.startswith("retry:"):
        job = RETRIES.pop(data[6:], None)
        await api("answerCallbackQuery", {"callback_query_id": q["id"],
                                          "text": "دوباره دارم امتحان می‌کنم…" if job else "این دکمه منقضی شده؛ دوباره ریپلای بزن."})
        if not job:
            return
        chat_id, mid = m["chat"]["id"], m["message_id"]
        if job[0] == "find":
            return await handle(chat_id, job[1], job[2], status=mid)
        work = Path(tempfile.mkdtemp(prefix="song-"))
        try:
            async with JOBS:
                await send_file(chat_id, job[1], job[2], work, status=mid)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return
    try:
        await api("answerCallbackQuery", {"callback_query_id": q["id"]})
    except RuntimeError:
        pass
    if m and q.get("data") in ("home", "help", "info", "stats", "tips", "words"):
        await show_page(m["chat"]["id"], q["data"], q["from"].get("first_name", ""), m["message_id"])


def command(msg: dict):
    m = re.match(r"^/(\w+)(?:@(\w+))?", (msg.get("text") or "").strip())
    if not m or (m[2] and m[2].lower() != BOT_USER.lower()):
        return None
    return m[1].lower()


def kind_of(msg: dict) -> str:
    names = {"video": "ویدیو", "voice": "ویس", "audio": "فایل صوتی", "video_note": "ویدیو مسیج", "document": "فایل"}
    return next((v for k, v in names.items() if msg.get(k)), "?")


async def on_message(msg: dict):
    WHO.set(describe(msg.get("from"), msg.get("chat")))
    chat_id = msg["chat"]["id"]
    private = msg["chat"]["type"] == "private"
    cmd = command(msg)
    target = msg.get("reply_to_message")
    target_media = media_of(target) if target else None

    if private:
        if (is_trigger(msg) or cmd == "song") and target_media:
            log(f"ریپلای «{msg.get('text')}» روی {kind_of(target)}")
            return await handle(chat_id, target["message_id"], target_media)
        media = media_of(msg)
        if media:
            log(f"{kind_of(msg)} فرستاد ({media.get('duration', '?')} ثانیه، {round(media.get('file_size', 0) / 1e6, 1)} مگ)")
            return await handle(chat_id, msg["message_id"], media)
        if cmd:
            log("کامند /" + cmd)
        name = {"start": "home", "menu": "home", "help": "help", "info": "info", "about": "info",
                "stats": "stats", "tips": "tips", "words": "words"}.get(cmd or "")
        if cmd == "add":
            return await api("sendMessage", {"chat_id": chat_id, "text": "👇 رو دکمه بزن و گروهتو انتخاب کن",
                                             "reply_markup": {"inline_keyboard": [[{"text": "➕ افزودن ربات به گروه", "url": add_url()}]]}})
        if name:
            return await show_page(chat_id, name, msg["from"].get("first_name", ""))
        return  # plain text or anything else: no reaction

    # groups
    if cmd in ("help", "start", "info", "words"):
        log("کامند /" + cmd)
    if cmd in ("help", "start"):
        return await api("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML", "text":
            "🎧 <b>آهنگ‌یاب</b>\nرو هر ویدیو، ویس یا آهنگی ریپلای بزن و بنویس «آهنگ؟» یا «آهنگش؟» (یا /song) تا اسم آهنگ و خودش بیاد 🎵\nهمه‌ی کلمه‌ها: /words"})
    if cmd in ("info", "words"):
        return await api("sendMessage", {"chat_id": chat_id, "text": page(cmd), "parse_mode": "HTML"})
    if not (is_trigger(msg) or cmd == "song"):
        return
    log(f"ریپلای «{msg.get('text')}» روی {kind_of(target) if target else 'هیچی'}")
    if not target_media:
        return  # replied to text, a photo, or nothing: stay quiet
    await handle(chat_id, target["message_id"], target_media)


async def safe(coro):
    try:
        await coro
    except Exception as e:
        log("update failed:", e, flush=True)


async def main():
    global session, BOT_USER
    # tunnels through the proxy are slow to open, so keep them open and warm (same as the tagger bot)
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120), connector=aiohttp.TCPConnector(keepalive_timeout=120))
    me = await api("getMe")
    BOT_USER = me["username"]
    log("running as @" + BOT_USER, flush=True)
    await api("setMyCommands", {"scope": {"type": "all_private_chats"}, "commands": [
        {"command": "start", "description": "منوی اصلی"},
        {"command": "help", "description": "راهنما"},
        {"command": "words", "description": "کلمه‌هایی که ربات بهشون گوش میده"},
        {"command": "tips", "description": "برای اینکه بهتر پیدا کنه"},
        {"command": "stats", "description": "آمار ربات"},
        {"command": "add", "description": "افزودن ربات به گروه"},
        {"command": "info", "description": "درباره‌ی ربات و سازنده"},
    ]})
    await api("setMyCommands", {"scope": {"type": "all_group_chats"}, "commands": [
        {"command": "song", "description": "رو ویدیو ریپلای کن تا آهنگش بیاد"},
        {"command": "words", "description": "کلمه‌هایی که ربات بهشون گوش میده"},
        {"command": "help", "description": "راهنما"},
        {"command": "info", "description": "درباره‌ی ربات"},
    ]})
    await api("setMyDescription", {"description": "🎧 آهنگ‌یاب\nویدیو، ویس یا ویدیو مسیج بفرست؛ اسم آهنگ، خواننده، کاور و خود آهنگ رو برات می‌فرستم.\nتو گروه هم رو پیام ریپلای بزن «آهنگش؟»\n\nسازنده: @npouriaa"})
    await api("setMyShortDescription", {"short_description": "🎧 اسم و خود آهنگ رو از روی ویدیو و ویس پیدا می‌کنم. سازنده: @npouriaa"})
    async def warm():
        while True:
            await asyncio.sleep(25)
            try:
                await api("getMe")
            except Exception:
                pass

    tasks = {asyncio.create_task(warm())}
    offset = 0
    while True:
        try:
            updates = await api("getUpdates", {"offset": offset, "timeout": 50, "allowed_updates": ["message", "callback_query"]},
                                timeout=aiohttp.ClientTimeout(total=70))
        except Exception as e:
            log("poll:", e, flush=True)
            await asyncio.sleep(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            if "message" in u or "callback_query" in u:
                job = on_message(u["message"]) if "message" in u else on_callback(u["callback_query"])
                t = asyncio.create_task(safe(job))
                tasks.add(t)
                t.add_done_callback(tasks.discard)


if __name__ == "__main__":
    asyncio.run(main())

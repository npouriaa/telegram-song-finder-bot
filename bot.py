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
import urllib.parse
import contextvars
import threading
import datetime as dt
from pathlib import Path

import aiohttp
import jdatetime
import imageio_ffmpeg
import yt_dlp
from aiohttp_retry import ExponentialRetry
from shazamio import HTTPClient, Shazam

from usage import Usage

HERE = Path(__file__).parent
OWNER_ID = 1080038230  # only this account gets an answer to /stats
USAGE = Usage(HERE / "usage.json")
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
CANCEL = contextvars.ContextVar("cancel", default=None)  # a threading.Event the running job's download watches
ACTIVE: dict[tuple, set] = {}  # (chat, user) -> the tasks that person has running, for /cancel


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


LINK_RE = re.compile(r"https?://(?:[\w-]+\.)*(?:tiktok\.com|youtube\.com|youtu\.be|instagram\.com|x\.com|twitter\.com)/[^\s<>\"]+", re.I)


def link_media(msg: dict | None):
    """A video link (TikTok, YouTube, Instagram, X) in a message's text or caption, shaped like the media handle() takes."""
    if not msg:
        return None
    text = (msg.get("text") or msg.get("caption") or "")
    for e in msg.get("entities") or msg.get("caption_entities") or ():
        if e.get("type") == "text_link" and e.get("url"):
            text += " " + e["url"]
    m = LINK_RE.search(text)
    if not m:
        return None
    url = m[0].rstrip(".,)!؟،")
    return {"url": url, "file_unique_id": "link:" + url.split("?")[0].rstrip("/") if "youtu" not in url else "link:" + url}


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
        for _ in range(7):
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
                res = await asyncio.wait_for(shazam.recognize(clip.read_bytes(), proxy=PROXY), 12)
            except asyncio.TimeoutError:  # the shared proxy sometimes stalls a call: try again
                log("Shazam جواب نداد، دوباره")
                continue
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


YT_BASE = {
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


# YouTube refuses some exits ("confirm you're not a bot"): each route is tried in turn until one answers, and the one
# that worked is used first next time. 20811.. are xray-song's one-server ports (see ~/.config/xray-song/build.py),
# 10809 is the server's main proxy.
YT_ROUTES = ["http://127.0.0.1:20811", "http://127.0.0.1:20812", "http://127.0.0.1:20813", "http://127.0.0.1:10809"]
_yt_good = 0


def yt_try(fn):
    """fn(opts) with each YouTube route in turn; the first that answers wins."""
    global _yt_good
    last = None
    for k in range(len(YT_ROUTES)):
        i = (_yt_good + k) % len(YT_ROUTES)
        try:
            out = fn({**YT_BASE, "proxy": YT_ROUTES[i]})
        except yt_dlp.utils.DownloadError as e:
            last = e
            log(f"یوتیوب از مسیر {i + 1} جواب نداد:", str(e)[:100], flush=True)
            continue
        if i != _yt_good:
            log(f"مسیر یوتیوب شد {i + 1}", flush=True)
            _yt_good = i
        return out
    raise last


def fetch_song(query: str, work: Path) -> Path | None:
    """Search YouTube and take the first result that is song-length (skips hour-long mixes)."""
    def search(base):
        with yt_dlp.YoutubeDL({**base, "extract_flat": True}) as y:
            return y.extract_info(f"ytsearch6:{query}", download=False).get("entries") or []
    found = yt_try(search)
    pick = next((e for e in found if 60 <= (e.get("duration") or 0) <= MAX_SONG_SECONDS), None)
    log(f"جستجوی یوتیوب «{query}» ← «{pick and pick.get('title')}» ({pick and pick.get('duration')} ثانیه)")
    if not pick:
        raise NoFile("تو یوتیوب فقط نسخه‌های خیلی طولانی (میکس یا لایو) ازش بود، نسخه‌ی معمولی آهنگ پیدا نشد.")
    return download_url(pick.get("url") or f"https://www.youtube.com/watch?v={pick['id']}", work)


def download_url(url: str, work: Path) -> Path | None:
    """The audio of one YouTube video as m4a."""
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(work / "song.%(ext)s"),
        "ffmpeg_location": FFMPEG,
        # m4a from YouTube is copied as is (no re-encoding, so almost no CPU)
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "160"}],
    }
    t0 = time.time()
    def get(base):
        with yt_dlp.YoutubeDL({**base, **opts}) as y:
            y.download([url])
    yt_try(get)
    out = work / "song.m4a"
    log(f"دانلود از یوتیوب تموم شد ({time.time() - t0:.0f} ثانیه)")
    return out if out.exists() else None



# ---- lyrics (LRCLIB: free, no key; has Persian too) ----
def lyr_kb(info: dict) -> dict:
    """The «متن آهنگ» button under a sent song; the song's name is kept in the cache so it works after a restart."""
    lid = __import__("hashlib").md5(info["key"].encode()).hexdigest()[:10]
    cache.setdefault("lyr", {})[lid] = [info["artist"], info["title"], info.get("duration")]
    return {"inline_keyboard": [[{"text": "📜 متن آهنگ", "callback_data": "ly:" + lid}]]}


def _clean(t: str) -> str:
    t = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", t or "")  # (Official Video), [HQ]
    t = re.sub(r"\b(official|music|video|audio|lyrics?|hq|hd|4k|remix)\b", " ", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -–—|")


async def find_lyrics(artist: str, title: str):
    a, t = _clean(artist), _clean(title)
    if a and t.lower().startswith(a.lower()):  # "Artist - Song" titles
        t = t[len(a):].strip(" -–—|")
    queries = [{"track_name": t, "artist_name": a}, {"q": f"{a} {t}".strip()}]
    words = lambda x: {w for w in re.findall(r"\w+", x.lower()) if len(w) > 2}
    for qs in queries:
        if not (qs.get("track_name") or qs.get("q")):
            continue
        try:
            async with session.get("https://lrclib.net/api/search", params=qs, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    continue
                rows = await r.json()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue
        for row in rows:
            if not row.get("plainLyrics") or row.get("instrumental"):
                continue
            # exactly this song: the artist shares a name word AND the title matches; anything looser shows another song's words
            same_artist = bool(words(a) & words(row.get("artistName") or ""))
            rt, tt = (row.get("trackName") or "").lower(), t.lower()
            same_title = bool(tt) and (tt in rt or rt in tt or words(tt) == words(rt))
            if same_artist and same_title:
                return row["plainLyrics"].strip()
    return None



# reply on a song with one of these (or /lyrics) to get its lyrics; the song need not come from this bot
LYRIC_WORDS = {norm(w) for w in (
    "متن", "متنش", "متن اهنگ", "متن اهنگش", "متن این اهنگ", "متن موزیک", "متن موزیکش", "متن این موزیک", "متن ترک", "متن ترکش",
    "متنو بده", "متنش رو بده", "متنشو بده", "متن اهنگشو بده", "متن اهنگش رو بده", "متن اهنگ چیه", "متنش چیه", "متن اهنگو بده", "متن اهنگ رو بده", "لیریک", "لیریکش", "lyrics", "lyric", "lyrics please")}


def is_lyrics(msg: dict, cmd) -> bool:
    text = msg.get("text") or ""
    return cmd == "lyrics" or (not text.startswith("/") and norm(text) in LYRIC_WORDS)


async def handle_lyrics(chat_id: int, to_id: int, target: dict, media: dict):
    """Name from the file's own tags, or from memory, or by listening (same as «آهنگش؟»); then only the lyrics."""
    tag = target.get("audio") or {}
    if tag.get("title") and tag.get("performer"):
        artist, title = tag["performer"], tag["title"]
    else:
        status = (await reply(chat_id, to_id, "🔎 دارم آهنگشو پیدا می‌کنم…"))["message_id"]
        uid = media.get("file_unique_id")
        work = Path(tempfile.mkdtemp(prefix="song-"))
        try:
            async with JOBS:
                if uid and uid in cache["media"]:
                    info = cache["media"][uid][0]
                else:
                    if media.get("file_size", 0) > MAX_IN:
                        return await edit(chat_id, status, "😕 این فایل بیشتر از ۲۰ مگه و تلگرام اجازه نمیده ربات دانلودش کنه.")
                    src = await download(media, work)
                    async def no_wait():
                        pass

                    try:
                        track, *_ = await recognize(src, float(media.get("duration") or 0), work, no_wait)
                    except RateLimited:
                        return await edit(chat_id, status, "😕 سرور الان خیلی شلوغه؛ چند لحظه دیگه دوباره امتحان کن.")
                    if not track:
                        return await edit(chat_id, status, "آهنگشو پیدا نکردم 😕")
                    info = track_info(track)
            artist, title = info["artist"], info["title"]
        finally:
            shutil.rmtree(work, ignore_errors=True)
        await delete(chat_id, status)
    text = await find_lyrics(artist, title)
    if not text:
        return await reply(chat_id, to_id, f"😕 متن «{esc(title)}» رو پیدا نکردم.")
    await send_lyrics(chat_id, to_id, artist, title, text)


def is_english(text: str) -> bool:
    latin = len(re.findall(r"[A-Za-z]", text))
    arabic = len(re.findall(r"[\u0600-\u06FF]", text))
    return latin > 40 and arabic < latin * 0.05


async def send_lyrics(chat_id, to_id, artist, title, text):
    head = f"📜 <b>{esc(title)}</b> — {esc(artist)}\n\n"
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3600:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    kb = None
    if is_english(text):  # the translate button is only for English lyrics
        tid = __import__("hashlib").md5(f"{artist}|{title}".lower().encode()).hexdigest()[:10]
        cache.setdefault("tl", {})[tid] = [artist, title]
        kb = {"inline_keyboard": [[{"text": "🇮🇷 ترجمه‌ی فارسی", "callback_data": "tr:" + tid}]]}
    for i, c in enumerate(chunks):
        body = {"chat_id": chat_id, "text": (head if i == 0 else "") + esc(c.strip()), "parse_mode": "HTML",
                "reply_parameters": {"message_id": to_id, "allow_sending_without_reply": True}}
        if kb and i == len(chunks) - 1:
            body["reply_markup"] = kb
        await api("sendMessage", body)
    save_cache()
    log(f"📜 متن «{title}» فرستاده شد")


TR_LOCK = asyncio.Lock()
TR_PROMPT = ("Translate these song lyrics into natural, fluent Persian (Farsi). Translate the meaning and feeling, "
             "not word for word; keep it poetic where the original is, and keep slang and idioms natural in Persian. "
             "Keep the same line breaks and blank lines. Output only the Persian translation, nothing else.")


async def translate_fa(text: str):
    """Free keyless LLM endpoint (Pollinations). Lyrics go in pieces of ~3300 characters (the free tier allows 1 reply per 45 s per IP, so we wait and retry); None if it fails."""
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) > 3300 and cur:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    parts.append(cur)
    out = []
    for p in parts:
        done = None
        for _ in range(4):
            try:
                async with TR_LOCK, session.post("https://text.pollinations.ai/openai", timeout=aiohttp.ClientTimeout(total=90),
                                                 json={"model": "openai", "messages": [{"role": "system", "content": TR_PROMPT},
                                                                                       {"role": "user", "content": p.strip()}]}) as r:
                    if r.status == 200:
                        done = ((await r.json())["choices"][0]["message"]["content"] or "").strip()
                        if done:
                            break
                    elif r.status == 402:  # free limit: one reply per 45 s per IP
                        log("ترجمه: محدودیت رایگان، ۴۶ ثانیه صبر")
                        await asyncio.sleep(46)
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, ValueError):
                await asyncio.sleep(3)
        if not done:
            return None
        out.append(done)
    return "\n\n".join(out)


async def on_translate(q: dict, tid: str):
    m = q["message"]
    song = cache.get("tl", {}).get(tid)
    if not song:
        return await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "این دکمه منقضی شده."})
    chat_id, mid = m["chat"]["id"], m["message_id"]
    done = cache.setdefault("trans", {}).get(tid)
    if not done:
        await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "دارم ترجمه می‌کنم… چند ثانیه صبر کن"})
        status = (await reply(chat_id, mid, "⏳ دارم ترجمه می‌کنم… ممکنه تا ۲ دقیقه طول بکشه"))["message_id"]
        text = await find_lyrics(song[0], song[1])
        done = text and await translate_fa(text)
        await delete(chat_id, status)
        if not done:
            return await reply(chat_id, mid, "😕 ترجمه الان جواب نمیده؛ چند دقیقه دیگه دوباره دکمه رو بزن.")
        cache["trans"][tid] = done
        save_cache()
    else:
        await api("answerCallbackQuery", {"callback_query_id": q["id"]})
    chunks, cur = [], ""
    for line in done.split("\n"):
        if len(cur) + len(line) + 1 > 3600:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for i, c in enumerate(chunks):
        await reply(chat_id, mid, ("🇮🇷 <b>ترجمه‌ی فارسی</b>\n\n" if i == 0 else "") + esc(c.strip()))
    log(f"🇮🇷 ترجمه‌ی «{song[1]}» فرستاده شد")


async def on_lyrics(q: dict, lid: str):
    m = q["message"]
    song = cache.get("lyr", {}).get(lid)
    if not song:
        return await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "این دکمه منقضی شده."})
    await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "دارم متن رو می‌گیرم…"})
    chat_id, mid = m["chat"]["id"], m["message_id"]
    text = await find_lyrics(song[0], song[1])
    if not text:
        return await reply(chat_id, mid, "😕 متن این آهنگ رو پیدا نکردم.")
    await send_lyrics(chat_id, mid, song[0], song[1], text)


async def send_file(chat_id, to_id, info: dict, work: Path, status=None):
    if info["key"] in cache["audio"]:  # sent before: reuse Telegram's copy, no download
        try:
            await api("sendAudio", {"chat_id": chat_id, "audio": cache["audio"][info["key"]],
                                    "reply_parameters": {"message_id": to_id, "allow_sending_without_reply": True},
                                    "reply_markup": lyr_kb(info)})
            if status:
                await delete(chat_id, status)
            USAGE.count("files")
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
        path = await asyncio.wait_for(
            asyncio.to_thread(download_url, info["url"], work) if info.get("url")
            else asyncio.to_thread(fetch_song, f"{info['artist']} - {info['title']}", work), 180)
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
    form.add_field("reply_markup", json.dumps(lyr_kb(info)))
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
    USAGE.count("files")
    cache["audio"][info["key"]] = sent["audio"]["file_id"]
    save_cache()


# the downloader bot saves {code: video link} here; its «آهنگش رو می‌خوام» button opens /start dl_<code>
HANDOFF = Path.home() / "apps" / ".bot-handoff.json"
IG_COOKIES = Path.home() / "apps" / "downloader-bot" / "cookies.txt"


def handoff_url(code: str) -> str | None:
    try:
        return json.loads(HANDOFF.read_text()).get(code)
    except (OSError, json.JSONDecodeError):
        return None


class NoAudio(Exception):
    """The video from the link has no sound (Instagram hides it from visitors who are not logged in)."""


def fetch_link_audio(url: str, work: Path) -> tuple[Path, float]:
    """Only the sound of a video from its link (the smallest audio there is), and its length."""
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "proxy": PROXY,
            "socket_timeout": 30, "retries": 5, "extractor_retries": 2,
            "js_runtimes": {"node": {"path": shutil.which("node") or "/usr/bin/node"}},
            "format": "worstaudio/bestaudio/worst/best", "outtmpl": str(work / "in.%(ext)s")}
    ev = CANCEL.get()
    if ev:  # /cancel: the download stops at the next bit it gets
        def stop(_d):
            if ev.is_set():
                raise yt_dlp.utils.DownloadCancelled("cancelled")
        opts["progress_hooks"] = [stop]
    # logged out first; the downloader bot's Instagram login (a copy, so the two bots never write one file) only
    # when that fails or the video comes without sound, so the account is used as rarely as possible
    for login in (False, True):
        if login:
            if not IG_COOKIES.exists():
                break
            shutil.copy(IG_COOKIES, work / "cookies.txt")
            opts["cookiefile"] = str(work / "cookies.txt")
        for old in work.glob("in.*"):
            old.unlink()
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(url, download=True)
        except yt_dlp.utils.DownloadError:
            if login or not IG_COOKIES.exists():
                raise
            continue
        src = next(work.glob("in.*"))
        out = subprocess.run([FFMPEG, "-i", str(src)], capture_output=True, text=True).stderr
        if "Audio:" in out:
            break
        if login or not IG_COOKIES.exists():
            raise NoAudio()
    else:
        raise NoAudio()
    secs = float(info.get("duration") or 0)
    if not secs:  # some sites do not say; ask ffmpeg
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
        secs = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0
    return src, secs


async def download(media: dict, work: Path) -> Path:
    if media.get("url"):  # a video sent by the downloader bot: fetch only its sound
        t0 = time.time()
        src, media["duration"] = await asyncio.wait_for(asyncio.to_thread(fetch_link_audio, media["url"], work), 120)
        log(f"صدای ویدیو از لینک گرفته شد ({src.stat().st_size / 1e6:.1f} مگ، {media['duration']:.0f} ثانیه، "
            f"{time.time() - t0:.0f} ثانیه طول کشید)")
        return src
    f = await api("getFile", {"file_id": media["file_id"]})
    src = work / "in"
    async with session.get(f"https://api.telegram.org/file/bot{TOKEN}/{f['file_path']}", proxy=PROXY) as r:
        src.write_bytes(await r.read())
    return src


# ---- links from music sites: the song itself (Spotify, Apple Music, SoundCloud) ----
MUSIC_RE = re.compile(r"https?://(?:[\w-]+\.)*(?:open\.spotify\.com|spotify\.link|music\.apple\.com|soundcloud\.com)/[^\s<>\"]+", re.I)
MAX_TRACKS = 10  # one album or playlist link sends at most this many songs


def music_link(msg: dict | None) -> str | None:
    """A Spotify, Apple Music or SoundCloud link in a message's text or caption."""
    if not msg:
        return None
    text = (msg.get("text") or msg.get("caption") or "")
    for e in msg.get("entities") or msg.get("caption_entities") or ():
        if e.get("type") == "text_link" and e.get("url"):
            text += " " + e["url"]
    m = MUSIC_RE.search(text)
    return m[0].rstrip(".,)!؟،") if m else None


async def get_text(url: str) -> str:
    async with session.get(url, proxy=PROXY, headers={"User-Agent": "Mozilla/5.0"}, timeout=aiohttp.ClientTimeout(total=30)) as r:
        if r.status != 200:
            raise NoFile("صفحه‌ی این لینک باز نشد.")
        return await r.text()


async def spotify_tracks(url: str) -> list[dict]:
    if "spotify.link" in url:  # short link: follow it
        async with session.get(url, proxy=PROXY, headers={"User-Agent": "Mozilla/5.0"}) as r:
            url = str(r.url)
    m = re.search(r"open\.spotify\.com/(?:intl-\w+/)?(track|album|playlist)/(\w+)", url)
    if not m:
        raise NoFile("فقط لینک آهنگ، آلبوم یا پلی‌لیست اسپاتیفای پشتیبانی میشه.")
    kind, sid = m[1], m[2]
    html = await get_text(f"https://open.spotify.com/embed/{kind}/{sid}")
    nd = re.search(r'__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not nd:
        raise NoFile("اطلاعات این لینک از اسپاتیفای نیومد.")
    pp = json.loads(nd[1])["props"]["pageProps"]
    e = (pp.get("state") or {}).get("data", {}).get("entity")
    if pp.get("status") == 404 or not e:
        raise NoFile("اسپاتیفای این لینک رو پیدا نکرد. یا خصوصیه یا پاک شده؛ پلی‌لیست باید عمومی (Public) باشه.")
    cover = None
    try:
        o = json.loads(await get_text(f"https://open.spotify.com/oembed?url=" + urllib.parse.quote(f"https://open.spotify.com/{kind}/{sid}")))
        cover = o.get("thumbnail_url")
    except Exception:
        pass
    if kind == "track":
        artist = ", ".join(a["name"] for a in e.get("artists") or []) or e.get("subtitle", "")
        year = ((e.get("releaseDate") or {}).get("isoString") or "")[:4] or None
        return [{"title": e.get("name") or e.get("title"), "artist": artist, "cover": cover, "album": None, "year": year}]
    album = e.get("name") or e.get("title") if kind == "album" else None
    return [{"title": t.get("title"), "artist": t.get("subtitle", "").replace("\xa0", " "), "cover": cover, "album": album,
             "year": ((e.get("releaseDate") or {}).get("isoString") or "")[:4] or None}
            for t in (e.get("trackList") or []) if t.get("title")]


async def apple_tracks(url: str) -> list[dict]:
    p = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(p.query))
    parts = p.path.strip("/").split("/")
    country = parts[0] if len(parts[0]) == 2 else "us"
    ids = [x for x in parts if x.isdigit()]
    if "/playlist/" in p.path:
        raise NoFile("پلی‌لیست اپل موزیک فعلاً پشتیبانی نمیشه؛ لینک آهنگ یا آلبوم رو بفرست.")
    tid = q.get("i") or ("/song/" in p.path and ids and ids[-1])
    lookup = f"https://itunes.apple.com/lookup?country={country}&id=" + (tid or (ids[-1] if ids else ""))
    if not tid:
        lookup += "&entity=song&limit=200"
    rows = [r for r in json.loads(await get_text(lookup)).get("results", []) if r.get("wrapperType") == "track"]
    if not rows:
        raise NoFile("این آهنگ تو اپل موزیک پیدا نشد.")
    big = lambda r: (r.get("artworkUrl100") or "").replace("100x100bb", "600x600bb") or None
    return [{"title": r["trackName"], "artist": r["artistName"], "cover": big(r), "album": r.get("collectionName"),
             "year": (r.get("releaseDate") or "")[:4] or None} for r in rows]


def soundcloud_track(url: str) -> dict:
    with yt_dlp.YoutubeDL({**YT_BASE, "noplaylist": True}) as y:  # SoundCloud: the bot's own tunnel
        i = y.extract_info(url, download=False)
    if i.get("entries"):
        raise NoFile("لینک پلی‌لیست ساندکلاد فعلاً پشتیبانی نمیشه؛ لینک یه آهنگ رو بفرست.")
    return {"title": i.get("track") or i.get("title") or "?", "artist": i.get("artist") or i.get("uploader") or "",
            "cover": i.get("thumbnail"), "url": i.get("webpage_url") or url, "album": i.get("album"),
            "year": (i.get("release_year") or (i.get("upload_date") or "")[:4]) or None}


async def handle_music_link(chat_id: int, to_id: int, url: str):
    site = "spotify" if "spotify" in url.lower() else "apple" if "apple.com" in url.lower() else "soundcloud"
    USAGE.count("music_links")
    log(f"لینک موزیک ({site}):", url)
    status = (await reply(chat_id, to_id, "🔎 دارم لینک رو باز می‌کنم…"))["message_id"]
    work = Path(tempfile.mkdtemp(prefix="song-"))
    try:
        try:
            if site == "soundcloud":
                tracks = [await asyncio.wait_for(asyncio.to_thread(soundcloud_track, url), 60)]
            else:
                tracks = await asyncio.wait_for(spotify_tracks(url) if site == "spotify" else apple_tracks(url), 60)
        except NoFile as e:
            return await edit(chat_id, status, f"😕 {e}")
        except Exception as e:
            log("music link:", repr(e)[:150], flush=True)
            return await edit(chat_id, status, "😕 لینک رو نتونستم باز کنم (اتصال قطع شد یا لینک درست نیست).")
        tracks = [t for t in tracks if t.get("title")][:MAX_TRACKS]
        if not tracks:
            return await edit(chat_id, status, "😕 تو این لینک آهنگی پیدا نشد.")
        async with JOBS:
            # the album and the year the site did not give come from Apple's index (the same lookup a recognized song uses)
            if any(not t.get("year") or not t.get("album") for t in tracks[:1]):
                found = await itunes_info(f"{tracks[0]['artist']} {tracks[0]['title']}", f"{tracks[0]['artist']} {tracks[0]['title']}")
                if found:
                    for t in tracks:
                        t["year"] = t.get("year") or found.get("year")
                        if len(tracks) == 1:
                            t["album"] = t.get("album") or found.get("album")
                        t["cover"] = t.get("cover") or found.get("cover")
            rp = {"message_id": to_id, "allow_sending_without_reply": True}

            async def card(lines, cover):
                try:
                    if not cover:
                        raise RuntimeError("no cover")
                    await api("sendPhoto", {"chat_id": chat_id, "photo": cover, "caption": "\n".join(lines),
                                            "parse_mode": "HTML", "reply_parameters": rp})
                except RuntimeError:
                    await reply(chat_id, to_id, "\n".join(lines))

            if len(tracks) > 1:  # an album or playlist: one card for it, then the songs
                t0 = tracks[0]
                lines = [f"💿 <b>{esc(t0['album'])}</b>" if t0.get("album") else f"🎶 <b>{len(tracks)} آهنگ</b>"]
                if t0.get("album") and t0.get("artist"):
                    lines.append(f"🎤 {esc(t0['artist'])}")
                if t0.get("year"):
                    lines.append(f"📅 {esc(t0['year'])}")
                lines.append(f"🎶 {len(tracks)} آهنگ")
                await delete(chat_id, status)
                await card(lines, t0.get("cover"))
            for n, t in enumerate(tracks):
                key = "sc:" + t["url"].split("?")[0] if t.get("url") else "q:" + norm(f"{t['artist']} - {t['title']}")
                info = {"key": key, "title": t["title"], "artist": t["artist"], "cover": t.get("cover"),
                        "album": t.get("album"), "year": t.get("year"), "url": t.get("url")}
                if len(tracks) == 1:  # one song: its cover, name, album and year first, like a recognized song
                    lines = [f"🎵 <b>{esc(info['title'])}</b>"] + ([f"🎤 {esc(info['artist'])}"] if info["artist"] else [])
                    if info["album"]:
                        lines.append(f"💿 {esc(info['album'])}")
                    if info["year"]:
                        lines.append(f"📅 {esc(info['year'])}")
                    await card(lines, info["cover"])
                    await send_file(chat_id, to_id, info, work, status)
                else:
                    await send_file(chat_id, to_id, info, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------- one request ----------
async def handle(chat_id: int, to_id: int, media: dict, status=None):
    if media.get("file_size", 0) > MAX_IN:
        return await reply(chat_id, to_id, "😕 این فایل بیشتر از ۲۰ مگه.\nدلیلش: تلگرام به ربات‌ها اجازه نمیده فایل بالای ۲۰ مگ رو دانلود کنن.\nیه تیکه‌ی کوتاه‌تر از ویدیو رو بفرست، یا از صداش ویس بگیر.")
    if status:
        await edit(chat_id, status, "🔎 دارم آهنگشو پیدا می‌کنم…")
    else:
        status = (await reply(chat_id, to_id, "🔎 دارم آهنگشو پیدا می‌کنم…"))["message_id"]
    stop_ev = threading.Event()
    CANCEL.set(stop_ev)
    async with JOBS:
        work = Path(tempfile.mkdtemp(prefix="song-"))
        try:
            USAGE.count("requests")
            uid = media.get("file_unique_id")
            log("درخواست", uid, "(تو حافظه هست)" if uid in cache["media"] else "(جدید)")
            if uid and uid in cache["media"]:  # same video/voice was found before (forwards keep this id)
                info, sure, *rest = cache["media"][uid]
                alt = rest[0] if rest else None
                USAGE.count("found")
                USAGE.count("from_memory")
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
                    USAGE.count("busy")
                    return await edit(chat_id, status, "😕 سرور الان خیلی شلوغه؛ چند لحظه دیگه دوباره امتحان کن.",
                                      retry_kb("find", to_id, media))
                if not track:
                    USAGE.count("notfound")
                    log("آهنگ پیدا نشد")
                    return await edit(chat_id, status, "آهنگشو پیدا نکردم 😕\nاگه صدای حرف زدن یا نویز زیاده، یه تیکه‌ی دیگه رو امتحان کن.")
                USAGE.count("found")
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
        except asyncio.CancelledError:  # /cancel
            stop_ev.set()
            USAGE.count("cancelled")
            log("🛑 کنسل شد")
            if status:
                try:
                    await delete(chat_id, status)
                except Exception:
                    pass
            raise
        except NoAudio:
            insta = "instagram.com" in (media.get("url") or "")
            log("ویدیوی لینک صدا نداشت" + (" (اینستا بدون لاگین صداشو نداد)" if insta else ""))
            if status:
                if insta:
                    text = ("😕 نتونستم صدای این ویدیو رو بگیرم.\n"
                            "دلیلش: اینستاگرام صدای این ویدیو رو فقط به کاربرهای لاگین‌شده میده.\n\n"
                            "👈 اگه خود ویدیو رو (با صدا) از اینستا برام بفرستی، آهنگشو پیدا می‌کنم.")
                else:
                    text = "🔇 این ویدیو اصلاً صدا نداره، پس آهنگی توش نیست که پیدا کنم."
                await edit(chat_id, status, text)
        except yt_dlp.utils.DownloadError as e:
            log("لینک باز نشد:", str(e)[:160])
            if status:
                await edit(chat_id, status, "😕 از این لینک ویدیو نگرفتم.\nیا ویدیو نیست (مثلا عکسه)، یا خصوصیه، یا پاک شده.\n\n👈 اگه خود ویدیو رو بفرستی آهنگشو پیدا می‌کنم.",
                           retry_kb("find", to_id, media) if "rate" in str(e).lower() else None)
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


# ---------- search by name ----------
PAGE = 5  # results per page
SEARCHES: dict[str, dict] = {}  # rid -> {"to": message to reply to, "q": query, "items": [...]} (in memory, like RETRIES)
USAGE_TEXT = "🔎 اسم آهنگ یا یه خط از متنش رو بعد از دستور بنویس:\n/search عشق تو خوابی بود و بس"


def search_query(msg: dict, cmd: str | None, private: bool) -> str | None:
    """The song name typed as text: «/search name» (or «/song name») anywhere, any plain text in private."""
    text = (msg.get("text") or "").strip()
    if cmd in ("search", "song"):
        q = re.sub(r"^/\w+(?:@\w+)?\s*", "", text)
    elif cmd or not private:
        return None
    else:
        q = "" if is_trigger(msg) else text
    q = q.strip()
    return q if 2 <= len(q) <= 100 else None


def replied_text(msg: dict | None) -> str | None:
    """A text message that someone answered with «آهنگش؟» is the thing to search (a link or media is handled elsewhere)."""
    if not msg or media_of(msg) or link_media(msg):
        return None
    t = (msg.get("text") or "").strip()
    return t[:100] if len(t) >= 2 and not t.startswith("/") else None


def search_youtube(query: str) -> list[dict]:
    """Up to 20 song-length results (skips mixes and clips), as {id, title, artist, secs}."""
    def search(base):
        with yt_dlp.YoutubeDL({**base, "extract_flat": True}) as y:
            return y.extract_info(f"ytsearch20:{query}", download=False).get("entries") or []
    found = yt_try(search)
    return [{"id": e["id"], "title": e.get("title") or "?", "artist": e.get("uploader") or e.get("channel") or "",
             "secs": int(e["duration"])}
            for e in found if e.get("id") and 45 <= (e.get("duration") or 0) <= MAX_SONG_SECONDS]


JUNK = (r"official(?:\s+(?:music|lyric|lyrics|audio|video|visuali[sz]er|track|clip))*|(?:music|lyric|lyrics|audio|video)\s+video"
        r"|lyrics?|lyric\s+video|visuali[sz]er|audio|clip|track|hd|4k|8k|new|\u0627\u0647\u0646\u06af\u062c\u062f\u06cc\u062f|\u0645\u0648\u0632\u06cc\u06a9\s+\u0648\u06cc\u062f\u06cc\u0648|\u0645\u062a\u0646")
JUNK_RE = re.compile(rf"[\(\[]\s*(?:{JUNK})\s*[\)\]]|\s+(?:{JUNK})\s*$", re.I)


def clean_title(yt_title: str, channel: str) -> tuple[str, str]:
    """«Artist - Title (Official Audio) | tags» -> (title, artist): the same plain shape the Shazam answers have."""
    t = yt_title.split("|")[0]
    # "Official Video" / "Music Video" in the middle (before a Persian copy or the channel), with the "I" or "|" people put before it
    t = re.sub(r"\s+(?:[Il/\\]\s+)?(?:official(?:\s+(?:music|lyric|lyrics|audio|video|visuali[sz]er|track|clip))+|(?:music|lyric|lyrics|audio)\s+video)(?=[\s)\]]|$)", " ", t, flags=re.I)
    for _ in range(3):  # peel "(Official Video)", "[Lyric Video]" and trailing "Official Audio"
        t = JUNK_RE.sub(" ", t).strip()
    if re.search(r"[A-Za-z]", t):  # an English name with its Persian copy: keep the English
        t = re.sub(r"[\(\[][^()\[\]]*[\u0600-\u06ff][^()\[\]]*[\)\]]", " ", t)
        t = re.sub(r"\s+[\u0600-\u06ff\u0640][\u0600-\u06ff\u0640\s\-]*$", "", t)
    t = re.sub(r"[\"“”«»]", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—_")
    if " - " in t:
        artist, title = t.split(" - ", 1)
        head, sep, tail = title.rpartition(" - ")  # "Artist - Title - Persian Music Group": drop the channel name
        if sep and (norm(tail) in norm(channel) or re.search(r"\b(music|group|records?|media|production|entertainment|tv|channel)\b", tail, re.I)):
            title = head
        return title.strip() or t, artist.strip()
    return t or yt_title, channel


async def itunes_info(query: str, yt_title: str) -> dict | None:
    """Shazam-format info (title, artist, album, year, cover) from Apple's index, only if it is plainly the same song."""
    try:
        tracks = await asyncio.wait_for(shazam.search_tracks_via_itunes(query, limit=3, proxy=PROXY), 30)
    except Exception as e:
        log("itunes:", repr(e)[:120], flush=True)
        return None
    low = norm(yt_title)
    for t in tracks:
        info = track_info(t)
        name = norm(re.sub(r"\(.*?\)", "", info["title"]))  # «Begoo Yadete (feat. …)» -> «begoo yadete»
        if name and name in low and not is_mix(t):
            return info
    return None


def video_meta(vid: str) -> dict:
    """Title, artist, album, year and cover of one YouTube video (music uploads carry real track data)."""
    def meta(base):
        with yt_dlp.YoutubeDL(base) as y:
            return y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    try:
        i = yt_try(meta)
    except yt_dlp.utils.DownloadError as e:
        log("meta failed:", str(e)[:120], flush=True)
        return {}
    year = i.get("release_year") or (i.get("upload_date") or "")[:4] or None
    return {"title": i.get("track") or i.get("title"),
            "artist": i.get("artist") or i.get("creator") or i.get("uploader") or i.get("channel"),
            "album": i.get("album"), "year": year}


def search_view(rid: str, n: int) -> tuple[str, dict]:
    """Page n of a search: the numbered list and the buttons (1-5, then previous / next)."""
    sr = SEARCHES[rid]
    items = sr["items"]
    pages = (len(items) + PAGE - 1) // PAGE
    chunk = items[n * PAGE:(n + 1) * PAGE]
    lines = [f"🔎 <b>{esc(sr['q'])}</b>" + (f"  (صفحه {n + 1} از {pages})" if pages > 1 else ""), ""]
    for i, it in enumerate(chunk, n * PAGE + 1):
        lines.append(f"{i}. <b>{esc(it['title'])}</b>\n    🎤 {esc(it['artist'])} · {it['secs'] // 60}:{it['secs'] % 60:02d}")
    lines.append("\nشماره‌ی آهنگ رو بزن 👇")
    rows = [[{"text": str(i), "callback_data": f"sr:{rid}:{i - 1}"} for i in range(n * PAGE + 1, n * PAGE + len(chunk) + 1)]]
    nav = []
    if n > 0:
        nav.append({"text": "◀️ قبلی", "callback_data": f"sp:{rid}:{n - 1}"})
    if n + 1 < pages:
        nav.append({"text": "بعدی ▶️", "callback_data": f"sp:{rid}:{n + 1}"})
    if nav:
        rows.append(nav)
    return "\n".join(lines), {"inline_keyboard": rows}


async def do_search(chat_id, to_id, query: str, status=None):
    if status:
        await edit(chat_id, status, "🔎 دارم سرچ می‌کنم…")
    else:
        status = (await reply(chat_id, to_id, "🔎 دارم سرچ می‌کنم…"))["message_id"]
    USAGE.count("searches")
    log(f"جستجوی اسم «{query}»")
    try:
        items = await asyncio.wait_for(asyncio.to_thread(search_youtube, query), 90)
    except Exception as e:
        log("search failed:", e, flush=True)
        return await edit(chat_id, status, "😕 سرچ انجام نشد (اتصال قطع شد یا کند بود).", retry_kb("search", to_id, query))
    if not items:
        return await edit(chat_id, status, "😕 چیزی پیدا نکردم. اسم آهنگ رو با اسم خواننده امتحان کن.")
    rid = os.urandom(4).hex()
    SEARCHES[rid] = {"to": to_id, "q": query, "items": items}
    if len(SEARCHES) > 300:
        SEARCHES.pop(next(iter(SEARCHES)))
    text, kb = search_view(rid, 0)
    try:
        await api("editMessageText", {"chat_id": chat_id, "message_id": status, "text": text, "parse_mode": "HTML",
                                      "reply_markup": kb, "link_preview_options": {"is_disabled": True}})
    except RuntimeError as e:
        log("edit:", e, flush=True)
    log(f"{len(items)} نتیجه نشون داده شد")


async def on_search_page(q: dict, rid: str, n: int):
    if rid not in SEARCHES:
        return await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "این لیست منقضی شده؛ دوباره اسم آهنگ رو بفرست."})
    await api("answerCallbackQuery", {"callback_query_id": q["id"]})
    m = q["message"]
    text, kb = search_view(rid, n)
    try:
        await api("editMessageText", {"chat_id": m["chat"]["id"], "message_id": m["message_id"], "text": text,
                                      "parse_mode": "HTML", "reply_markup": kb, "link_preview_options": {"is_disabled": True}})
    except RuntimeError as e:
        log("edit:", e, flush=True)


async def on_search_pick(q: dict, rid: str, idx: int):
    sr = SEARCHES.pop(rid, None)  # the list goes away with the pick (a second tap on it says "expired")
    if not sr or idx >= len(sr["items"]):
        return await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "این لیست منقضی شده؛ دوباره اسم آهنگ رو بفرست."})
    it = sr["items"][idx]
    await api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "دارم می‌فرستم…"})
    log("انتخاب کرد:", f"{idx + 1}. {it['title']} - {it['artist']}")
    chat_id, to_id = q["message"]["chat"]["id"], sr["to"]
    await delete(chat_id, q["message"]["message_id"])
    cover = f"https://i.ytimg.com/vi/{it['id']}/hqdefault.jpg"
    info = {"key": "yt:" + it["id"], "title": it["title"], "artist": it["artist"], "cover": cover, "album": None,
            "year": None, "url": f"https://www.youtube.com/watch?v={it['id']}"}
    work = Path(tempfile.mkdtemp(prefix="song-"))
    try:
        async with JOBS:
            title, artist = clean_title(it["title"], it["artist"])
            info.update(title=title, artist=artist)
            found = await itunes_info(f"{artist} {title}", it["title"])
            if found:
                info.update({k: found[k] for k in ("title", "artist", "album", "year") if found.get(k)})
                info["cover"] = found["cover"] or cover
            log(f"مشخصات: {info['title']} - {info['artist']}" + (" (از اپل)" if found else " (از عنوان ویدیو)"))
            lines = [f"🎵 <b>{esc(info['title'])}</b>", f"🎤 {esc(info['artist'])}"]
            if info["album"]:
                lines.append(f"💿 {esc(info['album'])}")
            if info["year"]:
                lines.append(f"📅 {esc(info['year'])}")
            caption = "\n".join(lines)
            rp = {"message_id": to_id, "allow_sending_without_reply": True}
            try:
                await api("sendPhoto", {"chat_id": chat_id, "photo": cover, "caption": caption, "parse_mode": "HTML", "reply_parameters": rp})
            except RuntimeError:
                await reply(chat_id, to_id, caption)
            await send_file(chat_id, to_id, info, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------- private chat ----------
OWNER = "npouriaa"


def stats_text() -> str:
    c = USAGE.counts
    lines = [f"🎧 <b>درخواست تشخیص آهنگ:</b> {c.get('requests', 0)}",
             f"   • پیدا شد: {c.get('found', 0)} (از حافظه، فوری: {c.get('from_memory', 0)})",
             f"   • پیدا نشد: {c.get('notfound', 0)}",
             f"   • سرور شلوغ بود: {c.get('busy', 0)}",
             f"   • فایل آهنگ فرستاده شده: {c.get('files', 0)}",
             f"   • از ربات دانلودر اومدن: {c.get('from_downloader', 0)}",
             "", f"💾 <b>تو حافظه:</b> {len(cache['media'])} ویدیو و صدا، {len(cache['audio'])} فایل آهنگ"]
    return USAGE.report("آهنگ‌یاب", lines)


def add_url():
    return f"https://t.me/{BOT_USER}?startgroup=true"


def menu_kb():
    return {"inline_keyboard": [
        [{"text": "📖 راهنما", "callback_data": "help"}, {"text": "ℹ️ درباره‌ی ربات", "callback_data": "info"}],
        [{"text": "🗣 کلمه‌ها", "callback_data": "words"}, {"text": "💡 نکته‌ها", "callback_data": "tips"}],
        [{"text": "➕ افزودن ربات به گروه", "url": add_url()}],
    ]}


def back_kb():
    return {"inline_keyboard": [[{"text": "⬅️ برگشت", "callback_data": "home"}], [{"text": "➕ افزودن ربات به گروه", "url": add_url()}]]}


def page(name: str, first_name: str = "") -> str:
    hi = f"سلام {esc(first_name)} 👋" if first_name else "سلام 👋"
    if name == "home":
        return (f"{hi}\n\n🎧 <b>آهنگ‌یاب</b>\n"
                "یه ویدیو، ویس، فایل صوتی یا ویدیو مسیج بفرست،\n"
                "یا لینک ویدیو از TikTok، YouTube، Instagram یا X؛\n"
                "اسم آهنگ، خواننده، آلبوم و کاورش رو میگم و خود آهنگ رو هم برات می‌فرستم 🎵\n\n"
                "👇 همین الان یه ویدیو بفرست یا از منوی زیر شروع کن\n\n"
                "⚠️ <i>این نسخه‌ی اولیه‌ی رباته؛ ممکنه یکم کند باشه یا گاهی مشکل داشته باشه. "
                f"اگه مشکلی دیدی به سازنده (@{OWNER}) بگو 🙏</i>")
    if name == "help":
        return ("📖 <b>راهنما</b>\n\n"
                "<b>تو پی‌وی:</b>\n"
                "ویدیو، ویس، آهنگ یا ویدیو مسیج رو بفرست یا فوروارد کن. همین!\n"
                "لینک ویدیو هم میشه: TikTok، YouTube، Instagram و X (باید لینک ویدیو باشه، نه عکس)\n"
                "🔎 اسم آهنگ (با خواننده یا بدون خواننده) یا یه خط از متنش رو بنویس تا لیست نتیجه‌ها بیاد، شماره‌ی آهنگ رو بزن تا فایلش بیاد\n\n"
                "<b>تو گروه:</b>\n"
                "۱) رباتو به گروه اضافه کن\n"
                "۲) رو پیامی که آهنگ یا لینک ویدیو (TikTok، YouTube، Instagram، X) داره ریپلای بزن و بنویس:\n"
                "«آهنگ؟» یا «آهنگش؟» یا «اسم آهنگ؟» یا /song\n"
                "(همه‌ی کلمه‌ها: /words)\n"
                "🔎 سرچ با اسم یا یه خط از متن: /search اسم یا متن (یا روی یه پیام متنی ریپلای بزن و بنویس «آهنگش؟»)\n\n"
                "<b>دستورها:</b>\n"
                "/start منوی اصلی\n"
                "/help همین راهنما\n"
                "/words کلمه‌هایی که ربات بهشون گوش میده\n"
                "/tips برای اینکه بهتر پیدا کنه\n"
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
    USAGE.used(q.get("from"), m and m.get("chat"))
    label = next((b.get("text") for row in ((m or {}).get("reply_markup") or {}).get("inline_keyboard", [])
                  for b in row if b.get("callback_data") == q.get("data")), q.get("data"))
    log(f"زد رو دکمه‌ی «{label}»")
    data = q.get("data") or ""
    if m and data.startswith("pick:"):
        _, rid, which = data.split(":")
        return await on_pick(q, rid, which)
    if m and data.startswith("tr:"):
        return await on_translate(q, data[3:])
    if m and data.startswith("ly:"):
        return await on_lyrics(q, data[3:])
    if m and data.startswith("sp:"):
        _, rid, n = data.split(":")
        return await on_search_page(q, rid, int(n))
    if m and data.startswith("sr:"):
        _, rid, idx = data.split(":")
        return await on_search_pick(q, rid, int(idx))
    if m and data.startswith("retry:"):
        job = RETRIES.pop(data[6:], None)
        await api("answerCallbackQuery", {"callback_query_id": q["id"],
                                          "text": "دوباره دارم امتحان می‌کنم…" if job else "این دکمه منقضی شده؛ دوباره ریپلای بزن."})
        if not job:
            return
        chat_id, mid = m["chat"]["id"], m["message_id"]
        if job[0] == "find":
            return await handle(chat_id, job[1], job[2], status=mid)
        if job[0] == "search":
            return await do_search(chat_id, job[1], job[2], status=mid)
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
    if m and q.get("data") in ("home", "help", "info", "tips", "words"):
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
    if not private:
        USAGE.group_seen(msg["chat"])
    if cmd == "stats":  # the owner only; anyone else gets no answer at all
        if msg.get("from", {}).get("id") == OWNER_ID:
            log("آمار رو دید")
            await api("sendMessage", {"chat_id": chat_id, "text": stats_text(), "parse_mode": "HTML"})
        return

    if cmd == "cancel":
        USAGE.used(msg.get("from"), msg["chat"])
        me = asyncio.current_task()
        mine = [t for t in ACTIVE.get((chat_id, (msg.get("from") or {}).get("id")), ()) if t is not me and not t.done()]
        log(f"کامند /cancel | {len(mine)} کار در حال انجام")
        for t in mine:
            t.cancel()
        return await reply(chat_id, msg["message_id"], "🛑 کنسل شد." if mine else "الان کاری ندارم که کنسل کنم 🙂")

    if is_lyrics(msg, cmd):
        USAGE.used(msg.get("from"), msg["chat"])
        if not target_media:
            return await reply(chat_id, msg["message_id"], "رو یه آهنگ، ویس یا ویدیو ریپلای بزن و بنویس «متن آهنگ» 📜") if cmd == "lyrics" else None
        log(f"درخواست متن روی {kind_of(target)}")
        return await handle_lyrics(chat_id, target["message_id"], target, target_media)

    if private:
        USAGE.used(msg.get("from"), msg["chat"])
        start = re.match(r"^/start\s+dl_(\w+)", msg.get("text") or "")
        if start:  # came from the downloader bot's «آهنگش رو می‌خوام» button
            USAGE.count("from_downloader")
            url = handoff_url(start[1])
            log(f"از ربات دانلودر اومد (کد {start[1]}) ←", url or "کد پیدا نشد")
            if not url:
                return await reply(chat_id, msg["message_id"], "😕 این ویدیو پیدا نشد؛ از ربات دانلودر دوباره دکمه رو بزن یا خود ویدیو رو برام بفرست.")
            return await handle(chat_id, msg["message_id"], {"url": url, "file_unique_id": "link:" + start[1]})
        if (is_trigger(msg) or cmd == "song") and target_media:
            log(f"ریپلای «{msg.get('text')}» روی {kind_of(target)}")
            return await handle(chat_id, target["message_id"], target_media)
        if (is_trigger(msg) or cmd == "song") and not target_media and music_link(target):
            return await handle_music_link(chat_id, target["message_id"], music_link(target))
        if (is_trigger(msg) or cmd == "song") and not target_media and link_media(target):
            lm = link_media(target)
            log("ریپلای روی لینک:", lm["url"])
            return await handle(chat_id, target["message_id"], lm)
        ml = music_link(msg) if not cmd or cmd == "song" else None
        if ml:  # a Spotify, Apple Music or SoundCloud link sent here: the song itself
            return await handle_music_link(chat_id, msg["message_id"], ml)
        lm = link_media(msg) if not cmd or cmd == "song" else None
        if lm:
            log("لینک فرستاد:", lm["url"])
            return await handle(chat_id, msg["message_id"], lm)
        media = media_of(msg)
        if media:
            log(f"{kind_of(msg)} فرستاد ({media.get('duration', '?')} ثانیه، {round(media.get('file_size', 0) / 1e6, 1)} مگ)")
            return await handle(chat_id, msg["message_id"], media)
        q = search_query(msg, cmd, private=True)
        if q:
            return await do_search(chat_id, msg["message_id"], q)
        if cmd == "search":
            return await reply(chat_id, msg["message_id"], USAGE_TEXT)
        q = is_trigger(msg) and replied_text(target)
        if q:  # «آهنگش؟» under a plain text: search that text
            log("ریپلای روی متن:", q)
            return await do_search(chat_id, target["message_id"], q)
        if cmd:
            log("کامند /" + cmd)
        name = {"start": "home", "menu": "home", "help": "help", "info": "info", "about": "info",
                "tips": "tips", "words": "words"}.get(cmd or "")
        if cmd == "add":
            return await api("sendMessage", {"chat_id": chat_id, "text": "👇 رو دکمه بزن و گروهتو انتخاب کن",
                                             "reply_markup": {"inline_keyboard": [[{"text": "➕ افزودن ربات به گروه", "url": add_url()}]]}})
        if name:
            return await show_page(chat_id, name, msg["from"].get("first_name", ""))
        return  # plain text or anything else: no reaction

    # groups
    if cmd in ("help", "start", "info", "words"):
        USAGE.used(msg.get("from"), msg["chat"])
        log("کامند /" + cmd)
    if cmd in ("help", "start"):
        return await api("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML", "text":
            "🎧 <b>آهنگ‌یاب</b>\nرو هر ویدیو، ویس یا آهنگی ریپلای بزن و بنویس «آهنگ؟» یا «آهنگش؟» (یا /song) تا اسم آهنگ و خودش بیاد 🎵\nهمه‌ی کلمه‌ها: /words"})
    if cmd in ("info", "words"):
        return await api("sendMessage", {"chat_id": chat_id, "text": page(cmd), "parse_mode": "HTML"})
    q = search_query(msg, cmd, private=False)
    if q:
        USAGE.used(msg.get("from"), msg["chat"])
        return await do_search(chat_id, msg["message_id"], q)
    if cmd == "search":
        USAGE.used(msg.get("from"), msg["chat"])
        return await reply(chat_id, msg["message_id"], USAGE_TEXT)
    if not (is_trigger(msg) or cmd == "song"):
        return
    USAGE.used(msg.get("from"), msg["chat"])
    log(f"ریپلای «{msg.get('text')}» روی {kind_of(target) if target else 'هیچی'}")
    if not target_media:
        ml = music_link(target) or music_link(msg)  # a music-site link: the song itself
        if ml:
            return await handle_music_link(chat_id, (target or msg)["message_id"], ml)
        lm = link_media(target) or link_media(msg)  # reply on a message with a video link, or the link in the same message
        if lm:
            log("لینک:", lm["url"])
            return await handle(chat_id, (target or msg)["message_id"], lm)
        q = is_trigger(msg) and replied_text(target)
        if q:  # «آهنگش؟» under a plain text: search that text
            log("ریپلای روی متن:", q)
            return await do_search(chat_id, target["message_id"], q)
        return  # replied to a photo, or nothing: stay quiet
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
    private_cmds = [
        {"command": "start", "description": "منوی اصلی"},
        {"command": "help", "description": "راهنما"},
        {"command": "words", "description": "کلمه‌هایی که ربات بهشون گوش میده"},
        {"command": "tips", "description": "برای اینکه بهتر پیدا کنه"},
        {"command": "search", "description": "سرچ آهنگ با اسم یا یه خط از متنش"},
        {"command": "lyrics", "description": "رو آهنگ ریپلای کن تا متنش بیاد"},
        {"command": "add", "description": "افزودن ربات به گروه"},
        {"command": "cancel", "description": "کنسل کردن کاری که الان انجام میشه"},
        {"command": "info", "description": "درباره‌ی ربات و سازنده"},
    ]
    await api("setMyCommands", {"scope": {"type": "all_private_chats"}, "commands": private_cmds})
    # the owner also sees /stats in the menu
    await api("setMyCommands", {"scope": {"type": "chat", "chat_id": OWNER_ID},
                                "commands": private_cmds + [{"command": "stats", "description": "آمار (فقط برای تو)"}]})
    await api("setMyCommands", {"scope": {"type": "all_group_chats"}, "commands": [
        {"command": "search", "description": "سرچ آهنگ با اسم یا یه خط از متنش"},
        {"command": "song", "description": "رو ویدیو ریپلای کن تا آهنگش بیاد"},
        {"command": "lyrics", "description": "رو آهنگ ریپلای کن تا متنش بیاد"},
        {"command": "words", "description": "کلمه‌هایی که ربات بهشون گوش میده"},
        {"command": "cancel", "description": "کنسل کردن پیدا کردنی که زدی"},
        {"command": "help", "description": "راهنما"},
        {"command": "info", "description": "درباره‌ی ربات"},
    ]})
    await api("setMyDescription", {"description": "🎧 آهنگ‌یاب\nویدیو، ویس یا ویدیو مسیج بفرست، یا لینک ویدیو از TikTok، YouTube، Instagram و X (فقط ویدیو)؛ اسم آهنگ، خواننده، کاور و خود آهنگ رو برات می‌فرستم.\nتو گروه هم رو پیام ریپلای بزن «آهنگش؟»\n\nسازنده: @npouriaa"})
    await api("setMyShortDescription", {"short_description": "🎧 آهنگ ویدیو و ویس و لینک TikTok، YouTube، Instagram، X رو پیدا می‌کنم. سازنده: @npouriaa"})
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
            updates = await api("getUpdates", {"offset": offset, "timeout": 50, "allowed_updates": ["message", "callback_query", "my_chat_member"]},
                                timeout=aiohttp.ClientTimeout(total=70))
        except Exception as e:
            log("poll:", e, flush=True)
            await asyncio.sleep(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            if "my_chat_member" in u:  # added to or removed from a group
                cm = u["my_chat_member"]
                WHO.set(describe(cm.get("from"), cm.get("chat")))
                if cm["chat"]["type"] != "private":
                    if cm["new_chat_member"]["status"] in ("member", "administrator"):
                        USAGE.group_seen(cm["chat"])
                        log("ربات به گروه اضافه شد")
                    elif cm["new_chat_member"]["status"] in ("left", "kicked"):
                        USAGE.group_left(cm["chat"])
                        log("ربات از گروه حذف شد")
            if "message" in u or "callback_query" in u:
                job = on_message(u["message"]) if "message" in u else on_callback(u["callback_query"])
                t = asyncio.create_task(safe(job))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
                m = u.get("message") or (u["callback_query"].get("message") or {})
                who = (m.get("chat", {}).get("id"), (u.get("message") or u["callback_query"]).get("from", {}).get("id"))
                ACTIVE.setdefault(who, set()).add(t)
                t.add_done_callback(lambda t, who=who: (ACTIVE.get(who, set()).discard(t), ACTIVE.get(who) == set() and ACTIVE.pop(who, None)))


if __name__ == "__main__":
    asyncio.run(main())

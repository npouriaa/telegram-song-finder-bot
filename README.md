# song_finder_bot

Telegram bot that names the song in a video, voice message, video note or audio file, then sends
the song itself.

- In a private chat: send or forward the file.
- In a group: reply to it with «آهنگش؟», «اسم آهنگ؟», «موزیکش؟», «ترکش؟» and similar, or `/song`
  (the full list: `/words`). Text, photos and GIFs are ignored.

How it works:

1. `ffmpeg` cuts short pieces of the sound; Shazam (through `shazamio`) names the song. Two pieces
   that agree are trusted; a third breaks a tie. When the answer is a DJ mix or remix, more pieces
   look for the original inside it, and the user picks «آهنگ اصلی» or «ریمیکس».
2. The first message is the cover, title, artist, album and year; the second is the song, found on
   YouTube with `yt-dlp` (m4a, not re-encoded).
3. `cache.json` remembers each video's answer and Telegram's copy of each song sent, so repeats are
   instant. No media is kept on disk.

Shazam is used unofficially and throttles bursts; the bot paces its calls, waits and retries, and
shows a «تلاش دوباره» button when a step fails.

## Run

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill BOT_TOKEN; HTTPS_PROXY if Telegram/Shazam/YouTube need one
.venv/bin/python -u bot.py
```

In BotFather set `/setprivacy` to Disable, or the bot cannot see «آهنگش؟» in groups.
Logs: one line per action, with Tehran date and time, user and chat.

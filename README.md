# Telegram Song Finder Bot

A Telegram bot that recognizes the song playing in a video, voice message, video note or audio file, then sends you its name, cover and the song itself.

Try it: [@Pouria_song_finder_bot](https://t.me/Pouria_song_finder_bot)

<div dir="rtl">

**ربات پیدا کردن آهنگ تلگرام:** یه ویدیو، ویس، ویدیو مسیج یا فایل صوتی بفرست، ربات اسم آهنگ، خواننده، آلبوم و کاورش رو می‌گه و بعد خود آهنگ رو هم برات می‌فرسته. تو گروه هم کافیه روی پیام ریپلای بزنی و بنویسی «آهنگش؟».

</div>

## Features

- **Works in private chats and groups.** In private, send or forward the file. In a group, reply to the message with a trigger phrase.
- **Two messages per answer:** first the cover with title, artist, album and year, then the song file (m4a, not re-encoded).
- **Accurate on noisy clips.** Several short pieces of the sound are checked; the answer is trusted when two pieces agree. People talking over the music is fine.
- **Original or remix.** When the match is a DJ mix or remix, the bot looks for the original song inside it and lets the user choose with two buttons.
- **Remembers results.** Each video's answer and Telegram's copy of each sent song are cached, so repeats are instant. No media is kept on disk.
- **Clear failures.** If something goes wrong (file over 20 MB, nothing found, connection dropped, server busy) the bot says why and shows a retry button.
- **Ignores everything else.** Plain text, photos and GIFs get no reaction.
- **Detailed logs:** one line per action with Tehran date and time, user, chat and the button pressed.

## Usage

### In a group

Reply to a video, voice message, video note or audio file with any of:

| Phrase | Examples |
| --- | --- |
| «…ش؟» | آهنگش؟ · موزیکش؟ · ترکش؟ |
| «اسم …» | اسم آهنگ؟ · اسم آهنگش چیه · اسم این موزیک چیه |
| «… چیه» | آهنگ چیه · این ترکه چیه |
| A bare noun **with a question mark** | آهنگ؟ · موزیک ؟ · ترک؟ |
| Command | `/song` |

Spacing, «آ» or «ا», and «?» or «؟» do not matter. Send `/words` for the full list.

### In private

Send or forward the file. Nothing else is needed.

### Commands

| Command | Where | What it does |
| --- | --- | --- |
| `/start` | private | Main menu |
| `/help` | both | How to use the bot |
| `/words` | both | Phrases the bot listens to |
| `/tips` | private | How to get better results |
| `/stats` | private | Bot statistics |
| `/add` | private | Add the bot to a group |
| `/info` | both | About the bot and its maker |
| `/song` | group | Reply to a video to find its song |
| `/cancel` | both | Stop what the bot is doing for you right now |

## How it works

1. The file is downloaded from Telegram and `ffmpeg` cuts a few 12-second pieces from different parts of it.
2. Each piece is sent to Shazam through [`shazamio`](https://github.com/shazamio/ShazamIO). Two pieces that agree are trusted; a third one breaks a tie. Calls are paced, and when Shazam asks to slow down the bot waits and retries.
3. The song is found on YouTube with [`yt-dlp`](https://github.com/yt-dlp/yt-dlp): the first result of song length is taken and its audio is sent as m4a.
4. `cache.json` stores the answers and Telegram's file ids so the same video or song is never processed twice.

## Setup

Requirements: Python 3.10+ and Node.js (used by `yt-dlp` to read YouTube). `ffmpeg` comes from the `imageio-ffmpeg` package, so no system install is needed.

```bash
git clone https://github.com/npouriaa/telegram-song-finder-bot.git
cd telegram-song-finder-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | yes | The token from [@BotFather](https://t.me/BotFather) |
| `HTTPS_PROXY` | no | A proxy for Telegram, Shazam and YouTube, if your server cannot reach them directly |

In BotFather, run `/setprivacy` and choose **Disable**, or the bot cannot see «آهنگش؟» in groups. If the bot was already in a group, remove it and add it again after changing this.

Run it:

```bash
.venv/bin/python -u bot.py
```

### Keep it running with pm2

```bash
pm2 start .venv/bin/python --name song-bot --interpreter none -- -u bot.py
pm2 save
pm2 logs song-bot          # live logs
```

## Limits

- Telegram lets bots download files up to **20 MB** and upload up to **50 MB**. Larger files get a message explaining why.
- Two songs are processed at the same time; the rest wait their turn.
- Shazam is used through an unofficial API. It can throttle bursts of requests or change without notice.

## Disclaimer

This project is for personal and educational use. It is not affiliated with Shazam, Apple, YouTube or Telegram. Respect copyright and the terms of the services it uses.

## License

[MIT](LICENSE) © Pouria ([@npouriaa](https://t.me/npouriaa))

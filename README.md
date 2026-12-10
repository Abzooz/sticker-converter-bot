# Sticker Pack Converter Bot

Telegram bot that converts sticker packs to GIF + JSON (Lottie) files.

## Setup

1. Create a bot via [@BotFather](https://t.me/BotFather) and get your token
2. Clone this repo
3. Copy `.env.example` to `.env` and set your `BOT_TOKEN`
4. Install dependencies: `pip install -r requirements.txt`
5. Run: `python bot.py`

## Deploy on Railway (Free)

1. Fork this repo to your GitHub
2. Go to [railway.app](https://railway.app) → New Project → Deploy from GitHub
3. Select your repo
4. Add environment variable: `BOT_TOKEN` = your token
5. Deploy!

## Features

- Supports WEBP, TGS, and WEBM sticker formats
- Each sticker outputs: `<id>.gif` + `<id>.json`
- Files sent individually (not zipped)
- Per-chat queue: one conversion at a time per chat
- Per-user isolation: multiple users can use simultaneously
- No total size limit
- Progress updates every 5 stickers
- Rate-limit safe (0.5s delay between stickers)

## Limits

- Max 200 stickers per pack
- Telegram rate limits apply (handled automatically)

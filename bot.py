"""
Telegram Sticker Pack Converter Bot
Converts sticker packs to GIF + JSON (Lottie) files.

Output: ONE ZIP file containing folders for each sticker.
Structure inside ZIP:
    sticker_set_name/
        file_unique_id_1/
            file_unique_id_1.gif
            file_unique_id_1.json
        file_unique_id_2/
            file_unique_id_2.gif
            file_unique_id_2.json
        ...

Features:
- Per-chat queue (one conversion at a time per chat)
- Per-user isolation (multiple users can use simultaneously)
- Duplicate detection with confirmation (inline keyboard)
- Conversion history logging (SQLite)
- No total size limit
- Progress updates every 5 stickers
- Rate-limit safe (0.5s delay between stickers)

Deploy on Railway: https://railway.app
"""

import asyncio
import io
import json
import logging
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

import aiohttp
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.markdown import hbold, hcode

from converters import StickerConverter

# ─── Logging ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
log = logging.getLogger("sticker-bot")

# File-based log handler
LOG_DIR = Path(tempfile.gettempdir()) / "sticker_bot_logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
file_handler = logging.FileHandler(LOG_DIR / "bot.log", encoding="utf-8")
file_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"))
log.addHandler(file_handler)

# ─── Config ───────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set in environment")

MAX_STICKERS = int(os.getenv("MAX_STICKERS", "200"))
DB_PATH = os.getenv("DB_PATH", str(Path(tempfile.gettempdir()) / "sticker_bot.db"))

# ─── Database (SQLite) ────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            sticker_set_name TEXT NOT NULL,
            sticker_count INTEGER DEFAULT 0,
            converted INTEGER DEFAULT 0,
            failed INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def log_conversion(user_id: int, chat_id: int, name: str, total: int, converted: int, failed: int):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO conversions (user_id, chat_id, sticker_set_name, sticker_count, converted, failed, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, chat_id, name, total, converted, failed, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def get_last_conversion(user_id: int, name: str) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM conversions WHERE user_id = ? AND sticker_set_name = ? ORDER BY created_at DESC LIMIT 1",
        (user_id, name),
    ).fetchone()
    conn.close()
    if row:
        return dict(row)
    return None


init_db()

# ─── Bot & Dispatcher ─────────────────────────────────────
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)

converter = StickerConverter()

# ─── Per-chat queue ───────────────────────────────────────
_chat_queues: dict[int, asyncio.Queue] = {}
_chat_workers: dict[int, asyncio.Task] = {}


def get_chat_queue(chat_id: int) -> asyncio.Queue:
    if chat_id not in _chat_queues:
        _chat_queues[chat_id] = asyncio.Queue()
    return _chat_queues[chat_id]


async def chat_worker(chat_id: int):
    q = get_chat_queue(chat_id)
    while True:
        task_data = await q.get()
        try:
            await _process_conversion(chat_id, task_data)
        except Exception as e:
            log.exception(f"Conversion error in chat {chat_id}")
            try:
                await bot.send_message(chat_id, f"❌ خطأ غير متوقع: {e}")
            except Exception:
                pass
        finally:
            q.task_done()


def start_chat_worker(chat_id: int):
    if chat_id not in _chat_workers or _chat_workers[chat_id].done():
        _chat_workers[chat_id] = asyncio.create_task(chat_worker(chat_id))


# ─── Helpers ──────────────────────────────────────────────
def extract_sticker_set_name(text: str) -> Optional[str]:
    text = text.strip()
    prefixes = [
        "https://t.me/addstickers/",
        "https://t.me/addemoji/",
        "http://t.me/addstickers/",
        "http://t.me/addemoji/",
        "t.me/addstickers/",
        "t.me/addemoji/",
    ]
    for p in prefixes:
        if text.startswith(p):
            return text[len(p):].split("?")[0].split("/")[0]
    if text and not text.startswith("http") and " " not in text:
        return text
    return None


async def download_file(session: aiohttp.ClientSession, file_path: str) -> bytes:
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    async with session.get(url) as resp:
        resp.raise_for_status()
        return await resp.read()


async def get_sticker_set(session: aiohttp.ClientSession, name: str) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getStickerSet"
    async with session.post(url, json={"name": name}) as resp:
        data = await resp.json()
        if not data.get("ok"):
            raise ValueError(data.get("description", "Unknown error"))
        return data["result"]


async def get_file_info(session: aiohttp.ClientSession, file_id: str) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getFile"
    async with session.post(url, json={"file_id": file_id}) as resp:
        data = await resp.json()
        if not data.get("ok"):
            raise ValueError(data.get("description", "Unknown error"))
        return data["result"]


def sanitize_filename(name: str, fallback: str) -> str:
    """Sanitize filename for ZIP entry."""
    safe = "".join(c for c in name if c.isalnum() or c in ("_", "-", ".", "@"))
    return safe[:100] if safe else fallback


# ─── Core conversion ──────────────────────────────────────
async def _process_conversion(chat_id: int, data: dict):
    message = data["message"]
    name = data["name"]
    user_id = data["user_id"]

    status_msg = await bot.send_message(
        chat_id, f"🔍 جاري جلب الحزمة: <code>{name}</code>…"
    )

    async with aiohttp.ClientSession() as session:
        try:
            sticker_set = await get_sticker_set(session, name)
            stickers = sticker_set.get("stickers", [])
            title = sticker_set.get("title", name)
            sticker_type = sticker_set.get("sticker_type", "regular")

            if not stickers:
                await status_msg.edit_text("❌ الحزمة فارغة.")
                return

            if len(stickers) > MAX_STICKERS:
                await status_msg.edit_text(
                    f"❌ الحزمة تحتوي {len(stickers)} ملصق، الحد الأقصى {MAX_STICKERS}."
                )
                return

            await status_msg.edit_text(
                f"📦 <b>{title}</b> ({len(stickers)} ملصق)\n"
                f"⬇️ جاري التحميل والتحويل…"
            )

            # Create ZIP in memory
            zip_buffer = io.BytesIO()
            converted = 0
            failed = 0

            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                root_folder = sanitize_filename(name, "sticker_pack")

                for idx, sticker in enumerate(stickers, 1):
                    file_id = sticker.get("file_id")
                    file_unique_id = sticker.get("file_unique_id", f"sticker_{idx}")

                    try:
                        file_info = await get_file_info(session, file_id)
                        file_path = file_info["file_path"]
                        file_bytes = await download_file(session, file_path)

                        is_animated = sticker.get("is_animated", False)
                        is_video = sticker.get("is_video", False)

                        if is_video or file_path.endswith(".webm"):
                            ext = "webm"
                        elif is_animated or file_path.endswith(".tgs"):
                            ext = "tgs"
                        else:
                            ext = "webp"

                        gif_bytes, json_bytes = await converter.convert(
                            file_bytes, ext, file_unique_id
                        )

                        # Each sticker gets its own folder inside ZIP
                        folder = sanitize_filename(file_unique_id, f"sticker_{idx:03d}")
                        zf.writestr(f"{root_folder}/{folder}/{folder}.gif", gif_bytes)
                        zf.writestr(f"{root_folder}/{folder}/{folder}.json", json_bytes)

                        converted += 1

                    except Exception as e:
                        log.warning(f"Failed sticker {idx} ({file_unique_id}): {e}")
                        failed += 1

                    if idx % 5 == 0 or idx == len(stickers):
                        await status_msg.edit_text(
                            f"📦 <b>{title}</b> — {idx}/{len(stickers)} ملصق…\n"
                            f"✅ {converted}  ❌ {failed}"
                        )

                    await asyncio.sleep(0.5)

            zip_buffer.seek(0)
            zip_size = len(zip_buffer.getvalue())

            # Send ZIP
            await status_msg.edit_text(
                f"✅ تم التحويل! جاري الإرسال… ({zip_size // 1024} KB)"
            )

            zip_file = BufferedInputFile(
                zip_buffer.getvalue(),
                filename=f"{sanitize_filename(name, 'sticker_pack')}.zip"
            )
            await message.reply_document(
                document=zip_file,
                caption=(
                    f"📦 <b>{title}</b>\n"
                    f"📊 {converted} ناجح، {failed} فاشل\n"
                    f"📁 حجم الملف: {zip_size // 1024} KB\n"
                    f"🎯 كل ملصق في مجلد خاص: GIF + JSON (Lottie)"
                )
            )
            await status_msg.delete()

            # Log conversion to database
            log_conversion(user_id, chat_id, name, len(stickers), converted, failed)
            log.info(f"Conversion complete: user={user_id} set={name} total={len(stickers)} ok={converted} fail={failed}")

        except ValueError as e:
            await status_msg.edit_text(f"❌ خطأ: {e}")
        except Exception as e:
            log.exception("Unexpected error")
            await status_msg.edit_text(f"❌ خطأ غير متوقع: {e}")


# ─── Handlers ─────────────────────────────────────────────
@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        f"👋 {hbold('مرحباً!')} أنا بوت تحويل حزم الملصقات.\n\n"
        "📥 أرسل لي رابط حزمة ملصقات وسأحولها لـ GIF + JSON (Lottie).\n\n"
        "🔗 <b>الصيغ المدعومة:</b>\n"
        "• <code>https://t.me/addstickers/name</code>\n"
        "• <code>https://t.me/addemoji/name</code>\n"
        "• <code>t.me/addstickers/name</code>\n"
        "• اسم الحزمة فقط: <code>name</code>\n\n"
        "📦 <b>النتيجة:</b> ملف ZIP واحد يحتوي على:\n"
        "  <code>اسم_الحزمة/</code>\n"
        "    <code>file_unique_id_1/</code>\n"
        "      <code>file_unique_id_1.gif</code>\n"
        "      <code>file_unique_id_1.json</code>\n"
        "    <code>file_unique_id_2/</code>\n"
        "      ...\n\n"
        "⚙️ <b>الحدود:</b> حتى 200 ملصق.\n"
        "🔒 كل مستخدم مستقل — يمكن لعدة مستخدمين استخدام البوت في نفس الوقت.\n"
        "📋 سجل التحويلات محفوظ — إذا أرسلت رابطاً مكرراً، سأسألك للتأكيد."
    )


@router.message(Command("help"))
async def cmd_help(message: Message):
    await cmd_start(message)


@router.message(F.text)
async def handle_text(message: Message):
    name = extract_sticker_set_name(message.text)
    if not name:
        await message.reply(
            "❌ لم أتمكن من استخراج اسم الحزمة.\n"
            "أرسل الرابط بصيغة: <code>https://t.me/addstickers/name</code>"
        )
        return

    user_id = message.from_user.id
    chat_id = message.chat.id

    # Check for duplicate conversion
    last = get_last_conversion(user_id, name)
    if last:
        created = last["created_at"][:10]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ نعم، تحويل مرة أخرى", callback_data=f"convert:{name}"),
                InlineKeyboardButton(text="❌ لا، إلغاء", callback_data=f"cancel:{name}"),
            ]
        ])
        await message.reply(
            f"📋 <b>تحويل سابق</b>\n"
            f"لقد حولت حزمة <code>{name}</code> في {created}\n"
            f"({last['converted']}/{last['sticker_count']} ملصق)\n\n"
            f"هل تريد تحويلها مرة أخرى؟",
            reply_markup=kb,
        )
        return

    # No duplicate — proceed directly
    await _enqueue_conversion(message, name, user_id, chat_id)


@router.callback_query(F.data.startswith("convert:"))
async def on_confirm_convert(callback: types.CallbackQuery):
    name = callback.data.split(":", 1)[1]
    await callback.answer()
    await callback.message.edit_text(f"✅ تمت الموافقة. بدء التحويل…")
    await _enqueue_conversion(callback.message, name, callback.from_user.id, callback.message.chat.id)


@router.callback_query(F.data.startswith("cancel:"))
async def on_cancel_convert(callback: types.CallbackQuery):
    await callback.answer()
    await callback.message.edit_text("❌ تم الإلغاء.")


async def _enqueue_conversion(message: Message, name: str, user_id: int, chat_id: int):
    start_chat_worker(chat_id)
    q = get_chat_queue(chat_id)

    if q.qsize() > 0:
        position = q.qsize() + 1
        await message.reply(
            f"⏳ يوجد تحويل قيد المعالجة. تمت إضافة طلبك إلى قائمة الانتظار.\n"
            f"📍 موقعك في القائمة: {position}"
        )
    else:
        await message.reply("✅ تمت إضافة طلبك. بدء المعالجة…")

    await q.put({"message": message, "name": name, "user_id": user_id})


# ─── Main ─────────────────────────────────────────────────
async def main():
    log.info("Starting bot…")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped")

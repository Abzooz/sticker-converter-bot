"""
Telegram Sticker Pack Converter Bot
Converts Telegram sticker packs to GIF + JSON and sends one ZIP.
Each sticker is stored in its own folder:
sticker_set_name/file_unique_id/file_unique_id.gif
sticker_set_name/file_unique_id/file_unique_id.json
"""

import asyncio
import io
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

from converters import StickerConverter

# ─── Logging ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
log = logging.getLogger("sticker-bot")

LOG_DIR = Path(tempfile.gettempdir()) / "sticker_bot_logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
file_handler = logging.FileHandler(LOG_DIR / "bot.log", encoding="utf-8")
file_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
)
log.addHandler(file_handler)

# ─── Config ───────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set in environment")

MAX_STICKERS = int(os.getenv("MAX_STICKERS", "200"))
# Number of stickers downloaded/converted at the same time.
CONCURRENCY = max(1, min(int(os.getenv("CONCURRENCY", "4")), 8))
DB_PATH = os.getenv(
    "DB_PATH",
    str(Path(tempfile.gettempdir()) / "sticker_bot.db"),
)

# ─── Database (SQLite) ────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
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
        """
    )
    conn.commit()
    conn.close()


def log_conversion(
    user_id: int,
    chat_id: int,
    name: str,
    total: int,
    converted: int,
    failed: int,
):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        INSERT INTO conversions
        (user_id, chat_id, sticker_set_name, sticker_count,
         converted, failed, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            chat_id,
            name,
            total,
            converted,
            failed,
            datetime.now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


def get_last_conversion(user_id: int, name: str) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT * FROM conversions
        WHERE user_id = ? AND sticker_set_name = ?
        ORDER BY created_at DESC LIMIT 1
        """,
        (user_id, name),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


init_db()

# ─── Bot & Dispatcher ─────────────────────────────────────
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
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
    queue = get_chat_queue(chat_id)
    while True:
        task_data = await queue.get()
        try:
            await _process_conversion(chat_id, task_data)
        except Exception as exc:
            log.exception("Conversion error in chat %s", chat_id)
            try:
                await bot.send_message(chat_id, f"❌ خطأ غير متوقع: {exc}")
            except Exception:
                pass
        finally:
            queue.task_done()


def start_chat_worker(chat_id: int):
    if chat_id not in _chat_workers or _chat_workers[chat_id].done():
        _chat_workers[chat_id] = asyncio.create_task(chat_worker(chat_id))


# ─── Helpers ──────────────────────────────────────────────
def extract_sticker_set_name(text: str) -> Optional[str]:
    text = text.strip()
    prefixes = (
        "https://t.me/addstickers/",
        "https://t.me/addemoji/",
        "http://t.me/addstickers/",
        "http://t.me/addemoji/",
        "t.me/addstickers/",
        "t.me/addemoji/",
    )
    for prefix in prefixes:
        if text.startswith(prefix):
            return text[len(prefix):].split("?")[0].split("/")[0]

    if text and not text.startswith("http") and " " not in text:
        return text
    return None


async def download_file(session: aiohttp.ClientSession, file_path: str) -> bytes:
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    async with session.get(url) as response:
        response.raise_for_status()
        return await response.read()


async def get_sticker_set(session: aiohttp.ClientSession, name: str) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getStickerSet"
    async with session.post(url, json={"name": name}) as response:
        data = await response.json()
        if not data.get("ok"):
            raise ValueError(data.get("description", "Unknown Telegram API error"))
        return data["result"]


async def get_file_info(
    session: aiohttp.ClientSession,
    file_id: str,
) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getFile"
    async with session.post(url, json={"file_id": file_id}) as response:
        data = await response.json()
        if not data.get("ok"):
            raise ValueError(data.get("description", "Unknown Telegram API error"))
        return data["result"]


def sanitize_filename(name: str, fallback: str) -> str:
    safe = "".join(
        char for char in name
        if char.isalnum() or char in ("_", "-", ".", "@")
    )
    return safe[:100] if safe else fallback


def convert_in_thread(file_bytes: bytes, ext: str, unique_id: str):
    """
    StickerConverter.convert is async in its interface but its current
    image/Lottie work is synchronous. Run it in a worker thread so it
    does not block Telegram polling or other downloads.
    """
    return asyncio.run(converter.convert(file_bytes, ext, unique_id))


async def process_one_sticker(
    session: aiohttp.ClientSession,
    sticker: dict,
    index: int,
    semaphore: asyncio.Semaphore,
):
    unique_id = sticker.get("file_unique_id") or f"sticker_{index:03d}"

    async with semaphore:
        try:
            file_id = sticker.get("file_id")
            if not file_id:
                raise ValueError("Sticker has no file_id")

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

            gif_bytes, json_bytes = await asyncio.to_thread(
                convert_in_thread,
                file_bytes,
                ext,
                unique_id,
            )
            return index, unique_id, gif_bytes, json_bytes, None

        except Exception as exc:
            log.warning(
                "Failed sticker %s (%s): %s",
                index,
                unique_id,
                exc,
            )
            return index, unique_id, None, None, str(exc)


# ─── Core conversion ──────────────────────────────────────
async def _process_conversion(chat_id: int, data: dict):
    message = data["message"]
    name = data["name"]
    user_id = data["user_id"]

    status_msg = await bot.send_message(
        chat_id,
        f"🔍 جاري جلب الحزمة: 
<code>{name}</code>…",
    )

    timeout = aiohttp.ClientTimeout(total=180, connect=30, sock_read=90)
    connector = aiohttp.TCPConnector(limit=CONCURRENCY * 2)

    async with aiohttp.ClientSession(
        timeout=timeout,
        connector=connector,
    ) as session:
        try:
            sticker_set = await get_sticker_set(session, name)
            stickers = sticker_set.get("stickers", [])
            title = sticker_set.get("title", name)

            if not stickers:
                await status_msg.edit_text("❌ الحزمة فارغة.")
                return

            if len(stickers) > MAX_STICKERS:
                await status_msg.edit_text(
                    f"❌ الحزمة تحتوي {len(stickers)} ملصق، "
                    f"والحد الأقصى {MAX_STICKERS}."
                )
                return

            await status_msg.edit_text(
                f"📦 
<b>{title}</b> ({len(stickers)} ملصق)\n"
                f"⬇️ جاري التحميل والتحويل بالتوازي…"
            )

            semaphore = asyncio.Semaphore(CONCURRENCY)
            progress_lock = asyncio.Lock()
            completed = 0
            converted = 0
            failed = 0
            total = len(stickers)

            async def run_and_report(sticker: dict, index: int):
                nonlocal completed, converted, failed

                result = await process_one_sticker(
                    session,
                    sticker,
                    index,
                    semaphore,
                )

                async with progress_lock:
                    completed += 1
                    if result[2] is not None:
                        converted += 1
                    else:
                        failed += 1

                    if completed % 5 == 0 or completed == total:
                        try:
                            await status_msg.edit_text(
                                f"📦 
<b>{title}</b>\n"
                                f"⚙️ تمت معالجة {completed}/{total}\n"
                                f"✅ {converted}  ❌ {failed}"
                            )
                        except Exception as edit_error:
                            log.debug("Progress edit skipped: %s", edit_error)

                return result

            # gather preserves the input order in its returned list.
            results = await asyncio.gather(
                *(
                    run_and_report(sticker, index)
                    for index, sticker in enumerate(stickers, 1)
                )
            )

            # Build ZIP in the original sticker order.
            zip_buffer = io.BytesIO()
            root_folder = sanitize_filename(name, "sticker_pack")

            with zipfile.ZipFile(
                zip_buffer,
                "w",
                compression=zipfile.ZIP_DEFLATED,
            ) as zip_file:
                for index, unique_id, gif_bytes, json_bytes, error in results:
                    if error is not None:
                        continue

                    folder = sanitize_filename(
                        unique_id,
                        f"sticker_{index:03d}",
                    )
                    zip_file.writestr(
                        f"{root_folder}/{folder}/{folder}.gif",
                        gif_bytes,
                    )
                    zip_file.writestr(
                        f"{root_folder}/{folder}/{folder}.json",
                        json_bytes,
                    )

            zip_buffer.seek(0)
            zip_data = zip_buffer.getvalue()
            zip_size = len(zip_data)

            if converted == 0:
                await status_msg.edit_text(
                    "❌ لم ينجح تحويل أي ملصق. راجع سجلات الاستضافة."
                )
                return

            await status_msg.edit_text(
                f"✅ انتهى التحويل. جاري إرسال الملف… "
                f"({zip_size // 1024} KB)"
            )

            zip_file = BufferedInputFile(
                zip_data,
                filename=f"{sanitize_filename(name, 'sticker_pack')}.zip",
            )
            await message.reply_document(
                document=zip_file,
                caption=(
                    f"📦 
<b>{title}</b>\n"
                    f"📊 {converted} ناجح، {failed} فاشل\n"
                    f"📁 حجم الملف: {zip_size // 1024} KB\n"
                    f"🎯 كل ملصق داخل مجلد مستقل: GIF + JSON"
                ),
            )
            await status_msg.delete()

            log_conversion(
                user_id,
                chat_id,
                name,
                total,
                converted,
                failed,
            )
            log.info(
                "Conversion complete: user=%s set=%s total=%s ok=%s fail=%s",
                user_id,
                name,
                total,
                converted,
                failed,
            )

        except ValueError as exc:
            await status_msg.edit_text(f"❌ خطأ: {exc}")
        except Exception as exc:
            log.exception("Unexpected conversion error")
            try:
                await status_msg.edit_text(f"❌ خطأ غير متوقع: {exc}")
            except Exception:
                pass


# ─── Handlers ─────────────────────────────────────────────
@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 
<b>مرحباً!</b> أنا بوت تحويل حزم الملصقات.\n\n"
        "📥 أرسل رابط حزمة ملصقات وسأحولها إلى GIF + JSON.\n\n"
        "🔗 
<b>الصيغ المدعومة:</b>\n"
        "• 
<code>https://t.me/addstickers/name</code>\n"
        "• 
<code>https://t.me/addemoji/name</code>\n"
        "• 
<code>t.me/addstickers/name</code>\n"
        "• اسم الحزمة فقط: 
<code>name</code>\n\n"
        "📦 
<b>النتيجة:</b> ملف ZIP واحد، وكل ملصق داخل مجلد مستقل.\n"
        f"⚙️ الحد الأقصى: {MAX_STICKERS} ملصق.\n"
        "🔒 الطلبات في قائمة انتظار مستقلة لكل محادثة."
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
            "أرسل الرابط بصيغة: "
            "
<code>https://t.me/addstickers/name</code>"
        )
        return

    user_id = message.from_user.id
    chat_id = message.chat.id

    last = get_last_conversion(user_id, name)
    if last:
        created = last["created_at"][:10]
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ نعم، تحويل مرة أخرى",
                        callback_data=f"convert:{name}",
                    ),
                    InlineKeyboardButton(
                        text="❌ لا، إلغاء",
                        callback_data=f"cancel:{name}",
                    ),
                ]
            ]
        )
        await message.reply(
            f"📋 
<b>تحويل سابق</b>\n"
            f"سبق تحويل الحزمة 
<code>{name}</code> بتاريخ {created}\n"
            f"({last['converted']}/{last['sticker_count']} ملصق)\n\n"
            "هل تريد تحويلها مرة أخرى؟",
            reply_markup=keyboard,
        )
        return

    await _enqueue_conversion(message, name, user_id, chat_id)


@router.callback_query(F.data.startswith("convert:"))
async def on_confirm_convert(callback: types.CallbackQuery):
    name = callback.data.split(":", 1)[1]
    await callback.answer()
    await callback.message.edit_text("✅ تمت الموافقة. بدء التحويل…")
    await _enqueue_conversion(
        callback.message,
        name,
        callback.from_user.id,
        callback.message.chat.id,
    )


@router.callback_query(F.data.startswith("cancel:"))
async def on_cancel_convert(callback: types.CallbackQuery):
    await callback.answer()
    await callback.message.edit_text("❌ تم الإلغاء.")


async def _enqueue_conversion(
    message: Message,
    name: str,
    user_id: int,
    chat_id: int,
):
    start_chat_worker(chat_id)
    queue = get_chat_queue(chat_id)

    if queue.qsize() > 0:
        position = queue.qsize() + 1
        await message.reply(
            "⏳ يوجد تحويل قيد المعالجة. تمت إضافة طلبك إلى قائمة الانتظار.\n"
            f"📍 موقعك في القائمة: {position}"
        )
    else:
        await message.reply("✅ تمت إضافة طلبك. بدء المعالجة…")

    await queue.put(
        {
            "message": message,
            "name": name,
            "user_id": user_id,
        }
    )


# ─── Main ─────────────────────────────────────────────────
async def main():
    log.info(
        "Starting bot (concurrency=%s, max_stickers=%s)…",
        CONCURRENCY,
        MAX_STICKERS,
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped")

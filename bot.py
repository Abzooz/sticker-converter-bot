import asyncio
import html
import io
import logging
import os
import re
import sqlite3
import tempfile
import time
import zipfile

from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from converters import StickerConverter


BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")


MAX_STICKERS = max(1, int(os.getenv("MAX_STICKERS", "200")))
CONCURRENCY = max(1, min(int(os.getenv("CONCURRENCY", "4")), 8))
MAX_ZIP_MB = max(1, int(os.getenv("MAX_ZIP_MB", "48")))

DB_PATH = os.getenv(
    "DB_PATH",
    str(Path(tempfile.gettempdir()) / "sticker_bot.db"),
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

log = logging.getLogger("sticker-bot")


bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(
        parse_mode=ParseMode.HTML
    ),
)

dp = Dispatcher()
router = Router()
dp.include_router(router)

converter = StickerConverter()

chat_queues = {}
chat_workers = {}
pending_repeats = {}


# --------------------------------------------------
# DATABASE
# --------------------------------------------------

def init_db():
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute("PRAGMA journal_mode=WAL")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                sticker_set_name TEXT NOT NULL,
                sticker_count INTEGER NOT NULL DEFAULT 0,
                converted INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)


def save_history(user_id, chat_id, name, total, converted, failed):
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute(
            """
            INSERT INTO conversions
            (
                user_id,
                chat_id,
                sticker_set_name,
                sticker_count,
                converted,
                failed,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                chat_id,
                name,
                total,
                converted,
                failed,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def get_history(user_id, name):
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        return conn.execute(
            """
            SELECT sticker_count, converted, created_at
            FROM conversions
            WHERE user_id = ? AND sticker_set_name = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id, name),
        ).fetchone()


# --------------------------------------------------
# HELPERS
# --------------------------------------------------

def safe_name(value, fallback="sticker_pack"):
    value = re.sub(
        r"[^A-Za-z0-9_.@-]+",
        "_",
        str(value),
    )

    value = value.strip("._")

    return value[:80] or fallback


def extract_pack_name(text):
    text = (text or "").strip()

    match = re.search(
        r"(?:https?://)?t\.me/(?:addstickers|addemoji)/([A-Za-z0-9_]+)",
        text,
    )

    if match:
        return match.group(1)

    if (
        text
        and not text.startswith("/")
        and not any(char.isspace() for char in text)
    ):
        return text

    return None


async def telegram_api(session, method, payload):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"

    async with session.post(url, json=payload) as response:
        response.raise_for_status()
        result = await response.json()

    if not result.get("ok"):
        raise RuntimeError(
            result.get("description", f"{method} failed")
        )

    return result["result"]


async def download_file(session, file_path):
    url = (
        f"https://api.telegram.org/file/"
        f"bot{BOT_TOKEN}/{file_path}"
    )

    async with session.get(url) as response:
        response.raise_for_status()
        return await response.read()


# --------------------------------------------------
# CONVERT ONE STICKER
# --------------------------------------------------

async def convert_one(session, sticker, index, semaphore):
    unique_id = (
        sticker.get("file_unique_id")
        or f"sticker_{index}"
    )

    async with semaphore:
        try:
            file_id = sticker.get("file_id")

            if not file_id:
                raise ValueError("Sticker has no file_id")

            file_info = await telegram_api(
                session,
                "getFile",
                {"file_id": file_id},
            )

            file_path = file_info["file_path"]

            file_bytes = await download_file(
                session,
                file_path,
            )

            lower_path = file_path.lower()

            if sticker.get("is_video") or lower_path.endswith(".webm"):
                extension = "webm"

            elif sticker.get("is_animated") or lower_path.endswith(".tgs"):
                extension = "tgs"

            else:
                extension = "webp"

            started_at = time.monotonic()

            log.info(
                "Converting sticker %s (%s)",
                index,
                extension,
            )

            gif_data, json_data = await asyncio.wait_for(
                asyncio.to_thread(
                    converter.convert,
                    file_bytes,
                    extension,
                    unique_id,
                ),
                timeout=180,
            )

            if not gif_data or not json_data:
                raise ValueError("Converter returned empty output")

            log.info(
                "Converted sticker %s (%s) in %.1fs",
                index,
                extension,
                time.monotonic() - started_at,
            )

            return (
                index,
                unique_id,
                gif_data,
                json_data,
                None,
            )

        except Exception as exc:
            log.exception(
                "Sticker conversion failed: %s",
                unique_id,
            )

            return (
                index,
                unique_id,
                None,
                None,
                str(exc),
            )


# --------------------------------------------------
# PROCESS STICKER PACK
# --------------------------------------------------

async def process_pack(chat_id, job):
    message = job["message"]
    name = job["name"]
    user_id = job["user_id"]

    status = await bot.send_message(
        chat_id,
        f"🔎 جاري جلب الحزمة <code>{html.escape(name)}</code>...",
    )

    timeout = aiohttp.ClientTimeout(
        total=300,
        connect=30,
        sock_read=120,
    )

    connector = aiohttp.TCPConnector(
        limit=CONCURRENCY * 2,
    )

    try:
        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
        ) as session:

            pack = await telegram_api(
                session,
                "getStickerSet",
                {"name": name},
            )

            stickers = pack.get("stickers", [])
            title = pack.get("title") or name

            if not stickers:
                await status.edit_text("❌ الحزمة فارغة.")
                return

            if len(stickers) > MAX_STICKERS:
                await status.edit_text(
                    f"❌ عدد الملصقات {len(stickers)}. "
                    f"الحد الأقصى المسموح {MAX_STICKERS}."
                )
                return

            total = len(stickers)

            await status.edit_text(
                f"📦 <b>{html.escape(title)}</b>\n"
                f"عدد الملصقات: {total}\n"
                "⚙️ جاري التحميل والتحويل بالتوازي..."
            )

            semaphore = asyncio.Semaphore(CONCURRENCY)
            progress_lock = asyncio.Lock()

            completed = 0
            successful = 0
            failed = 0

            async def tracked(sticker, index):
                nonlocal completed, successful, failed

                result = await convert_one(
                    session,
                    sticker,
                    index,
                    semaphore,
                )

                async with progress_lock:
                    completed += 1

                    if result[2] is not None:
                        successful += 1
                    else:
                        failed += 1

                    log.info(
                        "Sticker %s/%s finished: %s",
                        result[0],
                        total,
                        "ok" if result[2] is not None else "failed",
                    )

                    if completed % 5 == 0 or completed == total:
                        try:
                            await status.edit_text(
                                f"📦 <b>{html.escape(title)}</b>\n"
                                f"⚙️ التقدم: {completed}/{total}\n"
                                f"✅ ناجح: {successful} | "
                                f"❌ فاشل: {failed}"
                            )
                        except Exception:
                            pass

                return result

            root = safe_name(name)
            used_folders = set()
            limit_bytes = MAX_ZIP_MB * 1024 * 1024

            zip_parts = []
            archive = None
            part_size = 0

            def _open_part():
                nonlocal archive, part_size

                fd, path = tempfile.mkstemp(suffix=".zip")
                os.close(fd)
                zip_parts.append(path)
                archive = zipfile.ZipFile(
                    path,
                    mode="w",
                    compression=zipfile.ZIP_DEFLATED,
                )
                part_size = 0

            try:
                _open_part()

                tasks = [
                    asyncio.create_task(tracked(sticker, index))
                    for index, sticker in enumerate(stickers, 1)
                ]

                for done_task in asyncio.as_completed(tasks):
                    (
                        index,
                        unique_id,
                        gif_data,
                        json_data,
                        error,
                    ) = await done_task

                    if error is not None:
                        continue

                    folder = safe_name(
                        unique_id,
                        f"sticker_{index}",
                    )

                    if folder in used_folders:
                        folder = f"{folder}_{index}"

                    used_folders.add(folder)

                    entry_size = len(gif_data) + len(json_data)

                    if part_size > 0 and part_size + entry_size > limit_bytes:
                        archive.close()
                        _open_part()

                    archive.writestr(
                        f"{root}/{folder}/{folder}.gif",
                        gif_data,
                    )

                    archive.writestr(
                        f"{root}/{folder}/{folder}.json",
                        json_data,
                    )

                    part_size += entry_size

                    del gif_data, json_data

                archive.close()
                archive = None

                if successful == 0:
                    await status.edit_text(
                        "❌ لم ينجح تحويل أي ملصق. "
                        "راجع سجلات Hostless."
                    )
                    return

                await status.edit_text(
                    "📤 انتهى التحويل، جاري إرسال الملفات..."
                )

                total_parts = len(zip_parts)

                for part_index, part_path in enumerate(zip_parts, 1):
                    part_name = (
                        f"{root}.zip"
                        if total_parts == 1
                        else f"{root}_part{part_index}.zip"
                    )

                    caption = (
                        f"📦 <b>{html.escape(title)}</b>\n"
                        f"✅ ناجح: {successful}\n"
                        f"❌ فاشل: {failed}\n"
                        "كل ملصق داخل مجلد مستقل يحتوي GIF وJSON."
                    )

                    if total_parts > 1:
                        caption += f"\n📁 الجزء {part_index} من {total_parts}"

                    await message.reply_document(
                        document=FSInputFile(
                            part_path,
                            filename=part_name,
                        ),
                        caption=caption,
                    )

            finally:
                try:
                    if archive is not None:
                        archive.close()
                except Exception:
                    pass

                for part_path in zip_parts:
                    try:
                        os.unlink(part_path)
                    except OSError:
                        pass

            try:
                await status.delete()
            except Exception:
                pass

            save_history(
                user_id,
                chat_id,
                name,
                total,
                successful,
                failed,
            )

            log.info(
                "Pack %s completed: %s successful, %s failed",
                name,
                successful,
                failed,
            )

    except Exception as exc:
        log.exception(
            "Pack processing failed: %s",
            name,
        )

        try:
            await status.edit_text(
                f"❌ حدث خطأ: {html.escape(str(exc)[:500])}"
            )
        except Exception:
            pass


# --------------------------------------------------
# QUEUE
# --------------------------------------------------

def get_queue(chat_id):
    if chat_id not in chat_queues:
        chat_queues[chat_id] = asyncio.Queue()

    return chat_queues[chat_id]


async def chat_worker(chat_id):
    queue = get_queue(chat_id)

    while True:
        job = await queue.get()

        try:
            await process_pack(chat_id, job)

        except Exception:
            log.exception(
                "Chat worker failed: %s",
                chat_id,
            )

        finally:
            queue.task_done()


def ensure_worker(chat_id):
    task = chat_workers.get(chat_id)

    if task is None or task.done():
        chat_workers[chat_id] = asyncio.create_task(
            chat_worker(chat_id)
        )


async def enqueue(message, name, user_id, chat_id):
    ensure_worker(chat_id)

    queue = get_queue(chat_id)
    position = queue.qsize() + 1

    await queue.put({
        "message": message,
        "name": name,
        "user_id": user_id,
    })

    if position > 1:
        await message.reply(
            f"⏳ تمت إضافة طلبك إلى قائمة الانتظار. "
            f"قبلك {position - 1} طلب."
        )
    else:
        await message.reply(
            "✅ تم استلام طلبك، سيبدأ التحويل الآن."
        )


# --------------------------------------------------
# COMMANDS
# --------------------------------------------------

@router.message(CommandStart())
async def start_handler(message: Message):
    await message.answer(
        "👋 <b>مرحبًا بك في بوت تحويل الملصقات</b>\n\n"
        "أرسل رابط حزمة الملصقات:\n"
        "<code>https://t.me/addstickers/اسم_الحزمة</code>\n\n"
        "أو رابط حزمة الإيموجي:\n"
        "<code>https://t.me/addemoji/اسم_الحزمة</code>\n\n"
        "سيصلك ملف ZIP يحتوي GIF وJSON لكل ملصق."
    )


@router.message(F.text)
async def handle_text(message: Message):
    name = extract_pack_name(message.text)

    if not name:
        await message.reply(
            "❌ أرسل رابط حزمة صحيحًا من Telegram."
        )
        return

    user_id = (
        message.from_user.id
        if message.from_user
        else message.chat.id
    )

    previous = get_history(user_id, name)

    if previous:
        count, converted, created = previous

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="إعادة التحويل",
                        callback_data="again",
                    ),
                    InlineKeyboardButton(
                        text="إلغاء",
                        callback_data="cancel",
                    ),
                ]
            ]
        )

        sent = await message.reply(
            f"سبق تحويل الحزمة <code>{html.escape(name)}</code> "
            f"بتاريخ {created[:10]}.\n"
            f"النتيجة السابقة: {converted}/{count}\n"
            "هل تريد تحويلها مرة أخرى؟",
            reply_markup=keyboard,
        )

        pending_repeats[sent.message_id] = {
            "message": message,
            "name": name,
            "user_id": user_id,
            "chat_id": message.chat.id,
        }

        return

    await enqueue(
        message,
        name,
        user_id,
        message.chat.id,
    )


# --------------------------------------------------
# CALLBACKS
# --------------------------------------------------

@router.callback_query(F.data == "cancel")
async def cancel_callback(callback: types.CallbackQuery):
    await callback.answer("تم الإلغاء")

    pending_repeats.pop(
        callback.message.message_id,
        None,
    )

    await callback.message.edit_text(
        "❌ تم إلغاء الطلب."
    )


@router.callback_query(F.data == "again")
async def again_callback(callback: types.CallbackQuery):
    data = pending_repeats.pop(
        callback.message.message_id,
        None,
    )

    if not data:
        await callback.answer(
            "انتهت صلاحية الطلب. أرسل رابط الحزمة مجددًا.",
            show_alert=True,
        )
        return

    if callback.from_user.id != data["user_id"]:
        await callback.answer(
            "هذا الطلب ليس لك.",
            show_alert=True,
        )
        return

    await callback.answer("تمت الموافقة")

    await callback.message.edit_text(
        "✅ تمت الموافقة، تمت إضافة الطلب."
    )

    await enqueue(
        data["message"],
        data["name"],
        data["user_id"],
        data["chat_id"],
    )


# --------------------------------------------------
# HEALTH SERVER (for PaaS health checks)
# --------------------------------------------------

_health_task = None


async def _run_health_server():
    try:
        from aiohttp import web

        async def health(_request):
            return web.Response(text="OK")

        app = web.Application()
        app.router.add_get("/", health)
        app.router.add_get("/health", health)

        port = int(os.getenv("PORT", "8080"))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        log.info("Health server listening on port %s", port)
        await asyncio.Event().wait()
    except Exception as exc:
        log.warning(
            "Health server failed to start (bot will continue): %s",
            exc,
        )


# --------------------------------------------------
# START
# --------------------------------------------------

async def main():
    init_db()

    log.info(
        "Bot starting. Concurrency=%s, max stickers=%s",
        CONCURRENCY,
        MAX_STICKERS,
    )

    global _health_task
    _health_task = asyncio.create_task(_run_health_server())

    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except (KeyboardInterrupt, SystemExit):
        log.info("Bot stopped")

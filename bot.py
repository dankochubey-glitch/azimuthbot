import asyncio
import calendar
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Dict, List, Tuple

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

from parser import SkyLCAuthError, SkyLCParser
from renderer import fmt_minutes, parse_dt, render_schedule_images

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
SKYLC_LOGIN = os.getenv("SKYLC_LOGIN", "")
SKYLC_PASSWORD = os.getenv("SKYLC_PASSWORD", "")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))

DB_PATH = os.path.join(os.getenv("DATA_DIR", "."), "schedule.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS_RU = [
    "", "янв", "фев", "мар", "апр", "мая", "июн",
    "июл", "авг", "сен", "окт", "ноя", "дек"
]
MONTHS_NOM_UP = [
    "", "ЯНВАРЬ", "ФЕВРАЛЬ", "МАРТ", "АПРЕЛЬ", "МАЙ", "ИЮНЬ",
    "ИЮЛЬ", "АВГУСТ", "СЕНТЯБРЬ", "ОКТЯБРЬ", "НОЯБРЬ", "ДЕКАБРЬ"
]


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                uid TEXT PRIMARY KEY,
                data_json TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)


def load_snapshot() -> Tuple[bool, Dict[str, dict]]:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("SELECT value FROM meta WHERE key = 'initialized'")
        initialized = cur.fetchone() is not None
        rows = conn.execute("SELECT uid, data_json FROM events").fetchall()
        return initialized, {uid: json.loads(data) for uid, data in rows}


def save_snapshot(events: Dict[str, dict]):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM events")
        conn.executemany(
            "INSERT INTO events (uid, data_json) VALUES (?, ?)",
            [(uid, json.dumps(ev, ensure_ascii=False)) for uid, ev in events.items()],
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('initialized', ?)",
            (datetime.now().isoformat(),),
        )


def fmt_date_short(dt: datetime) -> str:
    return f"{dt.day:02d} {MONTHS_RU[dt.month]} ({WEEKDAYS_RU[dt.weekday()]})"


def fmt_time_range(ev: dict) -> str:
    if not ev.get("plan_start"):
        return ""
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"]) if ev.get("plan_end") else st
    dur = fmt_minutes(max(0, int((en - st).total_seconds() // 60)))

    if ev["plan_type"] in (4, 14):
        return f"по {en.strftime('%d.%m.%Y')}"

    if st.date() == en.date():
        return f"{st.strftime('%H:%M')} — {en.strftime('%H:%M')} ({dur})"
    return f"{st.strftime('%H:%M')} — {en.strftime('%d.%m %H:%M')} ({dur})"


def compute_diff(old_map: Dict[str, dict], new_map: Dict[str, dict]) -> List[str]:
    changes: List[str] = []
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    for uid, new_ev in sorted(new_map.items(), key=lambda x: x[1]["plan_start"]):
        if uid not in old_map:
            dt = parse_dt(new_ev["plan_start"])
            route = new_ev.get("route") or new_ev.get("title", "")
            changes.append(
                f"➕ <b>Добавлено | {fmt_date_short(dt)}</b>\n"
                f"   🕒 <code>{fmt_time_range(new_ev)}</code>\n"
                f"   📍 {route}"
            )

    for uid, old_ev in sorted(old_map.items(), key=lambda x: x[1]["plan_start"]):
        if uid not in new_map:
            end_dt = parse_dt(old_ev["plan_end"] or old_ev["plan_start"])
            if end_dt >= today_start:
                st_dt = parse_dt(old_ev["plan_start"])
                route = old_ev.get("route") or old_ev.get("title", "")
                changes.append(
                    f"❌ <b>Удалено | {fmt_date_short(st_dt)}</b>\n"
                    f"   🕒 <code>{fmt_time_range(old_ev)}</code>\n"
                    f"   📍 {route}"
                )

    for uid, new_ev in sorted(new_map.items(), key=lambda x: x[1]["plan_start"]):
        if uid not in old_map:
            continue
        old_ev = old_map[uid]
        diffs = []

        if old_ev["plan_start"] != new_ev["plan_start"] or old_ev["plan_end"] != new_ev["plan_end"]:
            diffs.append(
                f"   🕒 Время:\n"
                f"      Было: <code>{fmt_time_range(old_ev)}</code>\n"
                f"      Стало: <code>{fmt_time_range(new_ev)}</code>"
            )

        if old_ev["route"] != new_ev["route"]:
            diffs.append(f"   📍 Маршрут: <s>{old_ev['route']}</s> → <b>{new_ev['route']}</b>")

        if not old_ev["has_asterisk"] and new_ev["has_asterisk"]:
            diffs.append("   ❗️ Появилась отметка об изменении (<code>*</code>)")

        if diffs:
            dt = parse_dt(new_ev["plan_start"])
            route = new_ev.get("route") or new_ev.get("title", "")
            changes.append(
                f"✏️ <b>Изменено | {fmt_date_short(dt)}</b>\n"
                f"   📍 <b>{route}</b>\n" + "\n".join(diffs)
            )

    return changes


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Ближайшие 7 дней"), KeyboardButton(text="🔄 Проверить сейчас")],
            [KeyboardButton(text="🗓 Текущий месяц"), KeyboardButton(text="⏭ Следующий месяц")],
        ],
        resize_keyboard=True,
    )


async def send_images(bot: Bot, chat_id: int, images: List[bytes], prefix: str):
    if len(images) == 1:
        photo = BufferedInputFile(images[0], filename=f"{prefix}.png")
        await bot.send_photo(chat_id, photo=photo, reply_markup=main_keyboard())
    else:
        media = [
            InputMediaPhoto(media=BufferedInputFile(img_bytes, filename=f"{prefix}_{i}.png"))
            for i, img_bytes in enumerate(images, start=1)
        ]
        await bot.send_media_group(chat_id, media=media)


async def check_schedule_job(bot: Bot, parser: SkyLCParser, manual: bool = False):
    try:
        new_events = await parser.fetch_two_months()
        initialized, old_events = load_snapshot()

        if not initialized:
            save_snapshot(new_events)
            await bot.send_message(
                ALLOWED_USER_ID,
                f"✅ Мониторинг SkyLC запущен. Событий в базе: <b>{len(new_events)}</b>.",
                reply_markup=main_keyboard(),
            )
            return

        changes = compute_diff(old_events, new_events)
        save_snapshot(new_events)

        if changes:
            text = "🔄 <b>Обнаружены изменения в плане:</b>\n\n" + "\n\n".join(changes)
            await bot.send_message(ALLOWED_USER_ID, text, reply_markup=main_keyboard())

            today = datetime.now().date()
            imgs = render_schedule_images(
                new_events, today, today + timedelta(days=6), "ОБНОВЛЁННЫЙ ПЛАН НА 7 ДНЕЙ"
            )
            await send_images(bot, ALLOWED_USER_ID, imgs, "week_updated")
        elif manual:
            now_str = datetime.now().strftime("%H:%M")
            await bot.send_message(
                ALLOWED_USER_ID,
                f"✅ Изменений нет (проверено в {now_str}).",
                reply_markup=main_keyboard(),
            )

    except SkyLCAuthError as e:
        logger.error("Auth error: %s", e)
        await bot.send_message(ALLOWED_USER_ID, f"⚠️ {e}")
    except Exception as e:
        logger.exception("Error checking schedule")
        if manual:
            await bot.send_message(ALLOWED_USER_ID, f"⚠️ Ошибка при запросе к SkyLC: <code>{e}</code>")


async def scheduler_loop(bot: Bot, parser: SkyLCParser):
    while True:
        await check_schedule_job(bot, parser, manual=False)
        await asyncio.sleep(CHECK_INTERVAL * 60)


async def main():
    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    parser = SkyLCParser(SKYLC_LOGIN, SKYLC_PASSWORD)

    @dp.message(CommandStart())
    async def cmd_start(message: Message):
        if message.from_user.id != ALLOWED_USER_ID:
            return
        await message.answer("Бот мониторинга SkyLC готов.", reply_markup=main_keyboard())

    @dp.message(F.text == "🔄 Проверить сейчас")
    async def btn_check(message: Message):
        if message.from_user.id != ALLOWED_USER_ID:
            return
        await message.answer("⏳ Проверяю план в SkyLC...")
        await check_schedule_job(bot, parser, manual=True)

    @dp.message(F.text == "📅 Ближайшие 7 дней")
    async def btn_week(message: Message):
        if message.from_user.id != ALLOWED_USER_ID:
            return
        _, events = load_snapshot()
        today = datetime.now().date()
        end_date = today + timedelta(days=6)
        imgs = render_schedule_images(events, today, end_date, "РАСПИСАНИЕ НА НЕДЕЛЮ")
        await send_images(bot, message.chat.id, imgs, "week")

    @dp.message(F.text == "🗓 Текущий месяц")
    async def btn_curr_month(message: Message):
        if message.from_user.id != ALLOWED_USER_ID:
            return
        _, events = load_snapshot()
        today = datetime.now().date()
        start_date = today.replace(day=1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        end_date = today.replace(day=last_day)
        title = f"ПЛАН НА {MONTHS_NOM_UP[today.month]} {today.year}"
        imgs = render_schedule_images(events, start_date, end_date, title)
        await send_images(bot, message.chat.id, imgs, "curr_month")

    @dp.message(F.text == "⏭ Следующий месяц")
    async def btn_next_month(message: Message):
        if message.from_user.id != ALLOWED_USER_ID:
            return
        _, events = load_snapshot()
        today = datetime.now().date()
        if today.month == 12:
            start_date = today.replace(year=today.year + 1, month=1, day=1)
        else:
            start_date = today.replace(month=today.month + 1, day=1)
        last_day = calendar.monthrange(start_date.year, start_date.month)[1]
        end_date = start_date.replace(day=last_day)
        title = f"ПЛАН НА {MONTHS_NOM_UP[start_date.month]} {start_date.year}"
        imgs = render_schedule_images(events, start_date, end_date, title)
        await send_images(bot, message.chat.id, imgs, "next_month")

    bg_task = asyncio.create_task(scheduler_loop(bot, parser))
    try:
        await dp.start_polling(bot)
    finally:
        bg_task.cancel()
        await parser.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

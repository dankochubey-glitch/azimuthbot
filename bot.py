import asyncio
import calendar
import json
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

from parser import SkyLCAuthError, SkyLCParser
from renderer import clean_crew_names, fmt_minutes, parse_dt, render_schedule_images

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DEFAULT_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
DEFAULT_LOGIN = os.getenv("SKYLC_LOGIN", "")
DEFAULT_PASSWORD = os.getenv("SKYLC_PASSWORD", "")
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
EVENT_TYPE_LABELS = {
    1: "✈️ Рейс",
    3: "📚 Подготовка",
    4: "🌴 Отпуск",
    14: "🌴 Отпуск",
    5: "⏳ Резерв",
}


class AuthStates(StatesGroup):
    waiting_login = State()
    waiting_password = State()


# --- Работа с многопользовательской БД SQLite ---
def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                tg_user_id INTEGER PRIMARY KEY,
                login TEXT NOT NULL,
                password TEXT NOT NULL,
                initialized INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_events (
                tg_user_id INTEGER NOT NULL,
                uid TEXT NOT NULL,
                data_json TEXT NOT NULL,
                PRIMARY KEY (tg_user_id, uid)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recent_removals (
                tg_user_id INTEGER NOT NULL,
                uid TEXT NOT NULL,
                removed_at TEXT NOT NULL,
                data_json TEXT NOT NULL,
                PRIMARY KEY (tg_user_id, uid)
            )
        """)

        if DEFAULT_USER_ID and DEFAULT_LOGIN and DEFAULT_PASSWORD:
            conn.execute("""
                INSERT INTO users (tg_user_id, login, password, initialized, created_at)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(tg_user_id) DO UPDATE SET
                    login = excluded.login,
                    password = excluded.password
            """, (DEFAULT_USER_ID, DEFAULT_LOGIN, DEFAULT_PASSWORD, datetime.now(timezone.utc).isoformat()))

            old_table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if old_table:
                existing_count = conn.execute(
                    "SELECT COUNT(*) FROM user_events WHERE tg_user_id = ?", (DEFAULT_USER_ID,)
                ).fetchone()[0]
                if existing_count == 0:
                    old_rows = conn.execute("SELECT uid, data_json FROM events").fetchall()
                    if old_rows:
                        conn.executemany(
                            "INSERT INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
                            [(DEFAULT_USER_ID, uid, data) for uid, data in old_rows],
                        )
                        conn.execute(
                            "UPDATE users SET initialized = 1 WHERE tg_user_id = ?",
                            (DEFAULT_USER_ID,),
                        )


def get_user(tg_user_id: int) -> Optional[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT tg_user_id, login, password, initialized FROM users WHERE tg_user_id = ?",
            (tg_user_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "tg_user_id": row[0],
            "login": row[1],
            "password": row[2],
            "initialized": bool(row[3]),
        }


def get_all_users() -> List[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT tg_user_id, login, password, initialized FROM users"
        ).fetchall()
        return [
            {
                "tg_user_id": r[0],
                "login": r[1],
                "password": r[2],
                "initialized": bool(r[3]),
            }
            for r in rows
        ]


def upsert_user(tg_user_id: int, login: str, password: str, initialized: bool = False):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO users (tg_user_id, login, password, initialized, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tg_user_id) DO UPDATE SET
                login = excluded.login,
                password = excluded.password,
                initialized = excluded.initialized
        """, (tg_user_id, login, password, int(initialized), datetime.now(timezone.utc).isoformat()))


def delete_user(tg_user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM recent_removals WHERE tg_user_id = ?", (tg_user_id,))
        conn.execute("DELETE FROM user_events WHERE tg_user_id = ?", (tg_user_id,))
        conn.execute("DELETE FROM users WHERE tg_user_id = ?", (tg_user_id,))


def load_user_snapshot(tg_user_id: int) -> Tuple[bool, Dict[str, dict]]:
    with sqlite3.connect(DB_PATH) as conn:
        u_row = conn.execute(
            "SELECT initialized FROM users WHERE tg_user_id = ?", (tg_user_id,)
        ).fetchone()
        initialized = bool(u_row[0]) if u_row else False
        rows = conn.execute(
            "SELECT uid, data_json FROM user_events WHERE tg_user_id = ?", (tg_user_id,)
        ).fetchall()
        return initialized, {uid: json.loads(data) for uid, data in rows}


def save_user_snapshot(tg_user_id: int, events: Dict[str, dict]):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM user_events WHERE tg_user_id = ?", (tg_user_id,))
        conn.executemany(
            "INSERT INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
            [(tg_user_id, uid, json.dumps(ev, ensure_ascii=False)) for uid, ev in events.items()],
        )
        conn.execute("UPDATE users SET initialized = 1 WHERE tg_user_id = ?", (tg_user_id,))


def load_recent_removals(tg_user_id: int) -> Dict[str, dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM recent_removals WHERE tg_user_id = ? AND removed_at < ?",
            (tg_user_id, cutoff),
        )
        rows = conn.execute(
            "SELECT uid, data_json FROM recent_removals WHERE tg_user_id = ?",
            (tg_user_id,),
        ).fetchall()
        return {uid: json.loads(data) for uid, data in rows}


def save_recent_removals(tg_user_id: int, removals_map: Dict[str, dict], newly_removed: List[dict]):
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM recent_removals WHERE tg_user_id = ?", (tg_user_id,))
        rows_to_insert = [
            (tg_user_id, uid, now_iso, json.dumps(ev, ensure_ascii=False))
            for uid, ev in removals_map.items()
        ]
        for ev in newly_removed:
            rows_to_insert.append(
                (tg_user_id, ev["uid"], now_iso, json.dumps(ev, ensure_ascii=False))
            )
        if rows_to_insert:
            conn.executemany(
                "INSERT OR REPLACE INTO recent_removals (tg_user_id, uid, removed_at, data_json) VALUES (?, ?, ?, ?)",
                rows_to_insert,
            )


# --- Форматирование diff и поиск замен ---
def fmt_date_short(dt: datetime) -> str:
    return f"{dt.day:02d} {MONTHS_RU[dt.month]} ({WEEKDAYS_RU[dt.weekday()]})"


def fmt_time_range(ev: dict) -> str:
    if not ev.get("plan_start"):
        return ""
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"]) if ev.get("plan_end") else st
    dur = fmt_minutes(max(0, int((en - st).total_seconds() // 60)))

    if ev.get("plan_type") in (4, 14):
        return f"по {en.strftime('%d.%m.%Y')}"

    if st.date() == en.date():
        return f"{st.strftime('%H:%M')} — {en.strftime('%H:%M')} ({dur})"
    return f"{st.strftime('%H:%M')} — {en.strftime('%d.%m %H:%M')} ({dur})"


def _event_label(ev: dict) -> str:
    kind = EVENT_TYPE_LABELS.get(ev.get("plan_type", 1), "📌 Событие")
    route = ev.get("route") or ""
    title = ev.get("title") or ""
    if ev.get("plan_type") == 3 and title and route:
        desc = f"{title} • {route}"
    else:
        desc = route or title
    return f"{kind}: {desc}".strip(": ")


def _format_shift_delta(old_st: datetime, new_st: datetime) -> str:
    delta_mins = int((new_st - old_st).total_seconds() // 60)
    if delta_mins == 0:
        return ""
    sign = "+" if delta_mins > 0 else "-"
    return f" (сдвиг <code>{sign}{fmt_minutes(abs(delta_mins))}</code>)"


def _events_match_for_replacement(old_ev: dict, new_ev: dict) -> Optional[float]:
    """Возвращает дистанцию в секундах, если события относятся к одному дню/слоту, иначе None."""
    old_st = parse_dt(old_ev["plan_start"])
    old_en = parse_dt(old_ev["plan_end"] or old_ev["plan_start"])
    new_st = parse_dt(new_ev["plan_start"])
    new_en = parse_dt(new_ev["plan_end"] or new_ev["plan_start"])

    same_date = old_st.date() == new_st.date()
    overlaps = old_st < new_en and new_st < old_en
    diff_sec = abs((new_st - old_st).total_seconds())
    close_in_time = diff_sec <= 12 * 3600

    if same_date or overlaps or close_in_time:
        return diff_sec
    return None


def compute_diff(
    tg_user_id: int, old_map: Dict[str, dict], new_map: Dict[str, dict]
) -> Tuple[List[str], List[date]]:
    """Возвращает (список текстовых блоков изменений, список затронутых дат)."""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    records: List[Tuple[datetime, str]] = []
    affected_dates: List[date] = []

    added_events: List[dict] = []
    removed_events: List[dict] = []

    for uid, new_ev in new_map.items():
        if uid not in old_map and new_ev.get("plan_start"):
            end_dt = parse_dt(new_ev["plan_end"] or new_ev["plan_start"])
            if end_dt >= today_start:
                added_events.append(new_ev)

    for uid, old_ev in old_map.items():
        if uid not in new_map and old_ev.get("plan_start"):
            end_dt = parse_dt(old_ev["plan_end"] or old_ev["plan_start"])
            if end_dt >= today_start:
                removed_events.append(old_ev)

    added_events.sort(key=lambda x: x["plan_start"])
    removed_events.sort(key=lambda x: x["plan_start"])

    # Загружаем события, снятые в течение последних 24 часов (на случай двухэтапной замены в SkyLC)
    prev_removals = load_recent_removals(tg_user_id)
    # Если событие вернулось под тем же uid, убираем его из очереди старых удалений
    for ev in added_events:
        if ev["uid"] in prev_removals and ev["uid"] not in {r["uid"] for r in removed_events}:
            removed_events.append(prev_removals.pop(ev["uid"]))

    unmatched_removed = list(removed_events)
    still_unmatched_added: List[dict] = []

    # 1. Ищем замены в рамках текущей проверки (сняли старый рейс -> поставили новый)
    for add_ev in added_events:
        best_idx = None
        best_dist = None
        for idx, rem_ev in enumerate(unmatched_removed):
            dist = _events_match_for_replacement(rem_ev, add_ev)
            if dist is not None and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_idx = idx

        if best_idx is not None:
            old_ev = unmatched_removed.pop(best_idx)
            st_dt = parse_dt(add_ev["plan_start"])
            affected_dates.append(st_dt.date())
            crew = clean_crew_names(add_ev.get("pilots", ""), add_ev.get("tab_no", ""))
            crew_line = f"\n   👥 Экипаж: {crew}" if crew else ""
            block = (
                f"🔄 <b>Замена | {fmt_date_short(st_dt)}</b>\n"
                f"   ❌ Было: <code>{fmt_time_range(old_ev)}</code> | {_event_label(old_ev)}\n"
                f"   ✅ Стало: <code>{fmt_time_range(add_ev)}</code> | {_event_label(add_ev)}{crew_line}"
            )
            records.append((st_dt, block))
        else:
            still_unmatched_added.append(add_ev)

    # 2. Проверяем оставшиеся добавления против рейсов, снятых в течение последних 24 часов
    truly_added: List[dict] = []
    for add_ev in still_unmatched_added:
        best_uid = None
        best_dist = None
        for uid, prev_ev in prev_removals.items():
            if not prev_ev.get("plan_start"):
                continue
            dist = _events_match_for_replacement(prev_ev, add_ev)
            if dist is not None and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_uid = uid

        if best_uid is not None:
            old_ev = prev_removals.pop(best_uid)
            st_dt = parse_dt(add_ev["plan_start"])
            affected_dates.append(st_dt.date())
            crew = clean_crew_names(add_ev.get("pilots", ""), add_ev.get("tab_no", ""))
            crew_line = f"\n   👥 Экипаж: {crew}" if crew else ""
            block = (
                f"🔄 <b>Замена (вместо снятого ранее) | {fmt_date_short(st_dt)}</b>\n"
                f"   ❌ Было: <code>{fmt_time_range(old_ev)}</code> | {_event_label(old_ev)}\n"
                f"   ✅ Стало: <code>{fmt_time_range(add_ev)}</code> | {_event_label(add_ev)}{crew_line}"
            )
            records.append((st_dt, block))
        else:
            truly_added.append(add_ev)

    # 3. Непарные удаления (запоминаем в БД на 24ч, если позже на этот день поставят замену)
    for old_ev in unmatched_removed:
        st_dt = parse_dt(old_ev["plan_start"])
        affected_dates.append(st_dt.date())
        block = (
            f"❌ <b>Удалено | {fmt_date_short(st_dt)}</b>\n"
            f"   🕒 <code>{fmt_time_range(old_ev)}</code>\n"
            f"   📍 {_event_label(old_ev)}"
        )
        records.append((st_dt, block))

    # 4. Чистые добавления (на выходной или свободный слот)
    for new_ev in truly_added:
        st_dt = parse_dt(new_ev["plan_start"])
        affected_dates.append(st_dt.date())
        crew = clean_crew_names(new_ev.get("pilots", ""), new_ev.get("tab_no", ""))
        crew_line = f"\n   👥 Экипаж: {crew}" if crew else ""
        block = (
            f"➕ <b>Добавлено | {fmt_date_short(st_dt)}</b>\n"
            f"   🕒 <code>{fmt_time_range(new_ev)}</code>\n"
            f"   📍 {_event_label(new_ev)}{crew_line}"
        )
        records.append((st_dt, block))

    save_recent_removals(tg_user_id, prev_removals, unmatched_removed)

    # 5. Изменения внутри существующих событий (с тем же plan_id)
    for uid, new_ev in new_map.items():
        if uid not in old_map or not new_ev.get("plan_start"):
            continue
        old_ev = old_map[uid]
        end_dt = parse_dt(new_ev["plan_end"] or new_ev["plan_start"])
        if end_dt < today_start:
            continue

        diffs = []
        old_st = parse_dt(old_ev["plan_start"])
        new_st = parse_dt(new_ev["plan_start"])

        if old_ev["plan_start"] != new_ev["plan_start"] or old_ev["plan_end"] != new_ev["plan_end"]:
            shift_str = _format_shift_delta(old_st, new_st)
            diffs.append(
                f"   🕒 Время (UTC){shift_str}:\n"
                f"      Было: <code>{fmt_time_range(old_ev)}</code>\n"
                f"      Стало: <code>{fmt_time_range(new_ev)}</code>"
            )

        if (old_ev.get("route") or "") != (new_ev.get("route") or ""):
            diffs.append(
                f"   📍 Маршрут: <s>{old_ev.get('route') or '—'}</s> → <b>{new_ev.get('route') or '—'}</b>"
            )

        if (old_ev.get("title") or "") != (new_ev.get("title") or ""):
            diffs.append(
                f"   🔢 Рейс / код: <s>{old_ev.get('title') or '—'}</s> → <b>{new_ev.get('title') or '—'}</b>"
            )

        old_crew = clean_crew_names(old_ev.get("pilots", ""), old_ev.get("tab_no", ""))
        new_crew = clean_crew_names(new_ev.get("pilots", ""), new_ev.get("tab_no", ""))
        if old_crew != new_crew:
            diffs.append(
                f"   👥 Экипаж: <s>{old_crew or '—'}</s> → <b>{new_crew or '—'}</b>"
            )

        old_ac = " ".join(filter(None, [old_ev.get("plane_type"), old_ev.get("bort")])).strip()
        new_ac = " ".join(filter(None, [new_ev.get("plane_type"), new_ev.get("bort")])).strip()
        if old_ac != new_ac and (old_ac or new_ac):
            diffs.append(
                f"   🛩 Борт: <s>{old_ac or '—'}</s> → <b>{new_ac or '—'}</b>"
            )

        if (old_ev.get("comment") or "") != (new_ev.get("comment") or ""):
            diffs.append(
                f"   💬 Примечание: <b>{new_ev.get('comment') or 'удалено'}</b>"
            )

        if not old_ev.get("has_asterisk") and new_ev.get("has_asterisk"):
            diffs.append("   ❗️ Появилась отметка об изменении (<code>*</code>)")

        if diffs:
            affected_dates.append(new_st.date())
            block = (
                f"✏️ <b>Изменено | {fmt_date_short(new_st)}</b>\n"
                f"   📍 <b>{_event_label(new_ev)}</b>\n" + "\n".join(diffs)
            )
            records.append((new_st, block))

    records.sort(key=lambda x: x[0])
    return [b for _, b in records], sorted(set(affected_dates))


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Ближайшие 7 дней"), KeyboardButton(text="🔄 Проверить сейчас")],
            [KeyboardButton(text="🗓 Текущий месяц"), KeyboardButton(text="⏭ Следующий месяц")],
            [KeyboardButton(text="👤 Аккаунт SkyLC")],
        ],
        resize_keyboard=True,
    )


def account_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Сменить логин / пароль", callback_data="acc_change")],
            [InlineKeyboardButton(text="🗑 Удалить аккаунт из бота", callback_data="acc_delete")],
        ]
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


async def send_long_html(bot: Bot, chat_id: int, header: str, blocks: List[str]):
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}"
        if len

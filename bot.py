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
from renderer import (
    clean_crew_names,
    fmt_minutes,
    get_period_clickable_events,
    is_multiday_trip,
    parse_dt,
    render_schedule_images,
)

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
MONTHS_RU = ["", "янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
MONTHS_NOM_UP = [
    "", "ЯНВАРЬ", "ФЕВРАЛЬ", "МАРТ", "АПРЕЛЬ", "МАЙ", "ИЮНЬ",
    "ИЮЛЬ", "АВГУСТ", "СЕНТЯБРЬ", "ОКТЯБРЬ", "НОЯБРЬ", "ДЕКАБРЬ",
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
        return {"tg_user_id": row[0], "login": row[1], "password": row[2], "initialized": bool(row[3])}


def get_all_users() -> List[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT tg_user_id, login, password, initialized FROM users").fetchall()
        return [
            {"tg_user_id": r[0], "login": r[1], "password": r[2], "initialized": bool(r[3])}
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


def save_single_user_event(tg_user_id: int, event: dict):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
            (tg_user_id, event["uid"], json.dumps(event, ensure_ascii=False)),
        )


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

    prev_removals = load_recent_removals(tg_user_id)
    for ev in added_events:
        if ev["uid"] in prev_removals and ev["uid"] not in {r["uid"] for r in removed_events}:
            removed_events.append(prev_removals.pop(ev["uid"]))

    unmatched_removed = list(removed_events)
    still_unmatched_added: List[dict] = []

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

    for old_ev in unmatched_removed:
        st_dt = parse_dt(old_ev["plan_start"])
        affected_dates.append(st_dt.date())
        block = (
            f"❌ <b>Удалено | {fmt_date_short(st_dt)}</b>\n"
            f"   🕒 <code>{fmt_time_range(old_ev)}</code>\n"
            f"   📍 {_event_label(old_ev)}"
        )
        records.append((st_dt, block))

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


def build_flights_inline_keyboard(flight_events: List[dict]) -> Optional[InlineKeyboardMarkup]:
    if not flight_events:
        return None
    buttons = []
    for ev in flight_events[:30]:
        st = parse_dt(ev["plan_start"])
        icon = "🧳" if is_multiday_trip(ev) else "✈️"
        route_short = (ev.get("route") or ev.get("title") or "").replace(" // ", " / ")
        if len(route_short) > 26:
            route_short = route_short[:25] + "…"
        label = f"{icon} {st.day:02d} {MONTHS_RU[st.month]} • {route_short}"
        buttons.append(InlineKeyboardButton(text=label, callback_data=f"leg:{ev['uid']}"))

    per_row = 2 if len(buttons) > 6 else 1
    rows = [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_legs_message(ev: dict) -> str:
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"] or ev["plan_start"])
    total_dur = max(0, int((en - st).total_seconds() // 60))

    header_icon = "🧳 <b>Детали командировки</b>" if is_multiday_trip(ev) else "✈️ <b>Детали рейса</b>"
    route_full = ev.get("route") or ev.get("title") or ""
    lines = [
        f"{header_icon} | <b>{fmt_date_short(st)}</b>",
        f"📍 <b>{route_full}</b>",
        f"🕒 Наряд (UTC): <code>{fmt_time_range(ev)}</code>",
        "",
    ]

    legs = ev.get("legs") or []
    if not legs:
        lines.append("<i>Подробная разбивка по легам недоступна для этого события.</i>")
    else:
        for leg in legs:
            g_before = leg.get("ground_before_mins", 0)
            if g_before > 0:
                stop_label = "Эстафета / отдых" if g_before >= 360 else "Стоянка"
                lines.append(f"⏳ <i>{stop_label}: {fmt_minutes(g_before)}</i>")

            l_dep = parse_dt(leg["dep"])
            l_arr = parse_dt(leg["arr"])
            if l_dep.date() == l_arr.date():
                t_str = f"{l_dep.strftime('%H:%M')} — {l_arr.strftime('%H:%M')}"
            else:
                t_str = f"{l_dep.strftime('%d.%m %H:%M')} — {l_arr.strftime('%d.%m %H:%M')}"

            f_no = f" ({leg['flight_no']})" if leg.get("flight_no") else ""
            dur_str = fmt_minutes(leg.get("duration_mins", 0))
            lines.append(
                f"<b>Лег {leg['num']}{f_no}:</b> {leg['route']}\n"
                f"   🛫 <code>{t_str}</code> UTC (<b>{dur_str}</b>)"
            )

    lines.append("")
    summary_parts = []
    if ev.get("flight_minutes"):
        summary_parts.append(f"Полётное: <b>{fmt_minutes(ev['flight_minutes'])}</b>")
    if ev.get("ground_minutes"):
        summary_parts.append(f"Стоянки: <b>{fmt_minutes(ev['ground_minutes'])}</b>")
    summary_parts.append(f"Всего: <b>{fmt_minutes(total_dur)}</b>")
    lines.append("📊 " + " • ".join(summary_parts))

    crew = clean_crew_names(ev.get("pilots", ""), ev.get("tab_no", ""))
    if crew:
        lines.append(f"👥 Экипаж: {crew}")
    ac = " ".join(filter(None, [ev.get("plane_type"), ev.get("bort")])).strip()
    if ac:
        lines.append(f"🛩 ВС: {ac}")

    return "\n".join(lines)


async def send_images(
    bot: Bot,
    chat_id: int,
    images: List[bytes],
    prefix: str,
    flight_events: Optional[List[dict]] = None,
):
    inline_kb = build_flights_inline_keyboard(flight_events or [])
    if len(images) == 1:
        photo = BufferedInputFile(images[0], filename=f"{prefix}.png")
        caption = "👇 Нажмите на рейс, чтобы открыть леги:" if inline_kb else None
        await bot.send_photo(
            chat_id,
            photo=photo,
            caption=caption,
            reply_markup=inline_kb or main_keyboard(),
        )
    else:
        media = [
            InputMediaPhoto(media=BufferedInputFile(img_bytes, filename=f"{prefix}_{i}.png"))
            for i, img_bytes in enumerate(images, start=1)
        ]
        await bot.send_media_group(chat_id, media=media)
        if inline_kb:
            await bot.send_message(
                chat_id,
                "👇 Нажмите на рейс или командировку, чтобы открыть леги:",
                reply_markup=inline_kb,
            )


async def send_long_html(bot: Bot, chat_id: int, header: str, blocks: List[str]):
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}"
        if len(candidate) > 3800:
            await bot.send_message(chat_id, current, reply_markup=main_keyboard())
            current = block
        else:
            current = candidate
    if current:
        await bot.send_message(chat_id, current, reply_markup=main_keyboard())


async def check_single_user(bot: Bot, user: dict, manual: bool = False):
    tg_id = user["tg_user_id"]
    parser = SkyLCParser(user["login"], user["password"])
    try:
        new_events = await parser.fetch_two_months()
        initialized, old_events = load_user_snapshot(tg_id)

        if not initialized:
            save_user_snapshot(tg_id, new_events)
            await bot.send_message(
                tg_id,
                f"✅ Мониторинг SkyLC (<code>{user['login']}</code>, UTC) запущен.\n"
                f"Событий загружено: <b>{len(new_events)}</b>.",
                reply_markup=main_keyboard(),
            )
            return

        changes, affected_dates = compute_diff(tg_id, old_events, new_events)
        save_user_snapshot(tg_id, new_events)

        if changes:
            await send_long_html(bot, tg_id, "🔄 <b>Обнаружены изменения в плане:</b>", changes)

            today = datetime.now(timezone.utc).date()
            future_dates = [d for d in affected_dates if d >= today]
            if future_dates and min(future_dates) > today + timedelta(days=6):
                pic_start = min(future_dates)
            else:
                pic_start = today
            pic_end = pic_start + timedelta(days=6)

            imgs = render_schedule_images(
                new_events, pic_start, pic_end, "АКТУАЛЬНЫЙ ПЛАН НА 7 ДНЕЙ"
            )
            period_flights = get_period_clickable_events(new_events, pic_start, pic_end)
            await send_images(bot, tg_id, imgs, "week_updated", period_flights)
        elif manual:
            now_str = datetime.now(timezone.utc).strftime("%H:%M")
            await bot.send_message(
                tg_id,
                f"✅ Изменений нет (проверено в {now_str} UTC).",
                reply_markup=main_keyboard(),
            )

    except SkyLCAuthError:
        await bot.send_message(
            tg_id,
            f"⚠️ Не удалось войти в SkyLC под логином <code>{user['login']}</code> "
            f"(возможно, сменился пароль). Нажмите <b>«👤 Аккаунт SkyLC»</b>, чтобы обновить данные.",
            reply_markup=main_keyboard(),
        )
    except Exception as e:
        logger.exception("Error checking schedule for user %s", tg_id)
        if manual:
            await bot.send_message(tg_id, f"⚠️ Ошибка при запросе к SkyLC: <code>{e}</code>")
    finally:
        await parser.close()


async def scheduler_loop(bot: Bot):
    while True:
        users = get_all_users()
        for user in users:
            await check_single_user(bot, user, manual=False)
            await asyncio.sleep(2)
        await asyncio.sleep(CHECK_INTERVAL * 60)


async def ensure_registered(message: Message, state: FSMContext) -> Optional[dict]:
    user = get_user(message.from_user.id)
    if user:
        return user
    await state.set_state(AuthStates.waiting_login)
    await message.answer(
        "👋 Для просмотра расписания привяжите свой аккаунт SkyLC.\n\n"
        "Введите ваш <b>логин</b> (например, <code>i.ivanov</code>):\n"
        "<i>Для отмены введите /cancel</i>"
    )
    return None


async def main():
    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    @dp.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Действие отменено.", reply_markup=main_keyboard())

    @dp.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext):
        await state.clear()
        user = await ensure_registered(message, state)
        if user:
            await message.answer(
                f"Бот мониторинга SkyLC активен (логин: <code>{user['login']}</code>, время: <b>UTC</b>).",
                reply_markup=main_keyboard(),
            )

    @dp.message(F.text == "👤 Аккаунт SkyLC")
    async def btn_account(message: Message, state: FSMContext):
        await state.clear()
        user = get_user(message.from_user.id)
        if not user:
            await ensure_registered(message, state)
            return
        await message.answer(
            f"👤 <b>Подключённый аккаунт SkyLC</b>\n\n"
            f"Логин: <code>{user['login']}</code>\n"
            f"Часовой пояс: <b>UTC</b>\n"
            f"Автопроверка: каждые <b>{CHECK_INTERVAL} мин</b>",
            reply_markup=account_inline_keyboard(),
        )

    @dp.callback_query(F.data == "acc_change")
    async def cb_acc_change(callback: CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.set_state(AuthStates.waiting_login)
        await callback.message.answer(
            "Введите новый <b>логин</b> от SkyLC (например, <code>i.ivanov</code>):\n"
            "<i>Для отмены введите /cancel</i>"
        )

    @dp.callback_query(F.data == "acc_delete")
    async def cb_acc_delete(callback: CallbackQuery, state: FSMContext):
        await state.clear()
        delete_user(callback.from_user.id)
        await callback.answer("Аккаунт удалён")
        await callback.message.answer(
            "🗑 Ваш логин, пароль и история расписания удалены из бота.\n"
            "Чтобы подключиться снова, нажмите <b>«👤 Аккаунт SkyLC»</b>.",
            reply_markup=main_keyboard(),
        )

    @dp.callback_query(F.data == "del_msg")
    async def cb_del_msg(callback: CallbackQuery):
        await callback.answer()
        try:
            await callback.message.delete()
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("leg:"))
    async def cb_leg_details(callback: CallbackQuery):
        uid = callback.data.split(":", 1)[1]
        user = get_user(callback.from_user.id)
        if not user:
            await callback.answer("Сначала привяжите аккаунт SkyLC.", show_alert=True)
            return

        _, events = load_user_snapshot(user["tg_user_id"])
        ev = events.get(uid)
        if not ev:
            await callback.answer("Рейс не найден в актуальном плане.", show_alert=True)
            return

        if not ev.get("legs") and ev.get("plan_type") == 1:
            await callback.answer("Загружаю леги из SkyLC...")
            parser = SkyLCParser(user["login"], user["password"])
            try:
                await parser.login()
                ev = await parser.enrich_single_event(ev)
                save_single_user_event(user["tg_user_id"], ev)
            except Exception:
                pass
            finally:
                await parser.close()
        else:
            await callback.answer()

        close_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✖️ Закрыть", callback_data="del_msg")]]
        )
        await callback.message.answer(format_legs_message(ev), reply_markup=close_kb)

    @dp.message(AuthStates.waiting_login)
    async def process_login(message: Message, state: FSMContext):
        login_text = (message.text or "").strip()
        if not login_text or login_text.startswith("/"):
            await message.answer("Введите корректный логин от SkyLC (или /cancel для отмены):")
            return
        await state.update_data(login=login_text)
        await state.set_state(AuthStates.waiting_password)
        await message.answer(
            "Теперь введите <b>пароль</b> от SkyLC:\n"
            "<i>(Сообщение с паролем будет сразу удалено из чата)</i>"
        )

    @dp.message(AuthStates.waiting_password)
    async def process_password(message: Message, state: FSMContext):
        password_text = (message.text or "").strip()
        try:
            await message.delete()
        except Exception:
            pass

        data = await state.get_data()
        login_text = data.get("login", "")
        await state.clear()

        status_msg = await message.answer("⏳ Проверяю вход в SkyLC и загружаю расписание...")
        parser = SkyLCParser(login_text, password_text)
        try:
            await parser.login()
            events = await parser.fetch_two_months()
            upsert_user(message.from_user.id, login_text, password_text, initialized=True)
            save_user_snapshot(message.from_user.id, events)

            await status_msg.edit_text(
                f"✅ Аккаунт <code>{login_text}</code> успешно привязан (время: <b>UTC</b>)!\n"
                f"Загружено событий: <b>{len(events)}</b>. Проверка обновлений — каждые <b>{CHECK_INTERVAL} мин</b>."
            )
            today = datetime.now(timezone.utc).date()
            end_date = today + timedelta(days=6)
            imgs = render_schedule_images(events, today, end_date, "РАСПИСАНИЕ НА НЕДЕЛЮ")
            period_flights = get_period_clickable_events(events, today, end_date)
            await send_images(bot, message.chat.id, imgs, "week_init", period_flights)
        except SkyLCAuthError:
            await status_msg.edit_text(
                "❌ Не удалось войти: неверный логин или пароль от SkyLC.\n"
                "Нажмите <b>«👤 Аккаунт SkyLC»</b>, чтобы попробовать снова."
            )
        except Exception as e:
            logger.exception("Registration error")
            await status_msg.edit_text(f"⚠️ Ошибка при подключении к SkyLC: <code>{e}</code>")
        finally:
            await parser.close()

    @dp.message(F.text == "🔄 Проверить сейчас")
    async def btn_check(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        await message.answer("⏳ Проверяю план в SkyLC...")
        await check_single_user(bot, user, manual=True)

    @dp.message(F.text == "📅 Ближайшие 7 дней")
    async def btn_week(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        _, events = load_user_snapshot(user["tg_user_id"])
        today = datetime.now(timezone.utc).date()
        end_date = today + timedelta(days=6)
        imgs = render_schedule_images(events, today, end_date, "РАСПИСАНИЕ НА НЕДЕЛЮ")
        period_flights = get_period_clickable_events(events, today, end_date)
        await send_images(bot, message.chat.id, imgs, "week", period_flights)

    @dp.message(F.text == "🗓 Текущий месяц")
    async def btn_curr_month(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        _, events = load_user_snapshot(user["tg_user_id"])
        today = datetime.now(timezone.utc).date()
        start_date = today.replace(day=1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        end_date = today.replace(day=last_day)
        title = f"ПЛАН НА {MONTHS_NOM_UP[today.month]} {today.year}"
        imgs = render_schedule_images(events, start_date, end_date, title)
        period_flights = get_period_clickable_events(events, start_date, end_date)
        await send_images(bot, message.chat.id, imgs, "curr_month", period_flights)

    @dp.message(F.text == "⏭ Следующий месяц")
    async def btn_next_month(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        _, events = load_user_snapshot(user["tg_user_id"])
        today = datetime.now(timezone.utc).date()
        if today.month == 12:
            start_date = today.replace(year=today.year + 1, month=1, day=1)
        else:
            start_date = today.replace(month=today.month + 1, day=1)
        last_day = calendar.monthrange(start_date.year, start_date.month)[1]
        end_date = start_date.replace(day=last_day)
        title = f"ПЛАН НА {MONTHS_NOM_UP[start_date.month]} {start_date.year}"
        imgs = render_schedule_images(events, start_date, end_date, title)
        period_flights = get_period_clickable_events(events, start_date, end_date)
        await send_images(bot, message.chat.id, imgs, "next_month", period_flights)

    bg_task = asyncio.create_task(scheduler_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        bg_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

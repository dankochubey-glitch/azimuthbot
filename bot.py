import asyncio
import calendar
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import httpx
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
    format_bort,
    get_period_clickable_events,
    is_multiday_trip,
    is_zvh_event,
    parse_dt,
    render_schedule_images,
)

load_dotenv()


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
DEFAULT_USER_ID = _env_int("ALLOWED_USER_ID", 0)
DEFAULT_LOGIN = os.getenv("SKYLC_LOGIN", "")
DEFAULT_PASSWORD = os.getenv("SKYLC_PASSWORD", "")
CHECK_INTERVAL = max(1, _env_int("CHECK_INTERVAL_MINUTES", 30))
CHECK_TIMEOUT_SEC = max(30, _env_int("CHECK_TIMEOUT_SEC", 150))
BORT_NOTIFY_HOURS = _env_int("BORT_NOTIFY_HOURS", 12)
DB_PATH = os.path.join(os.getenv("DATA_DIR", "."), "schedule.db")

BUTTONS_PER_PAGE = 8
MAX_HISTORY_PER_USER = 30

BTN_WEEK = "Ближайшие 7 дней"
BTN_CHECK = "Проверить сейчас"
BTN_CURR_MONTH = "Текущий месяц"
BTN_NEXT_MONTH = "Следующий месяц"
BTN_HISTORY = "История правок"
BTN_EXPORT = "Экспорт (.ics)"
BTN_ACCOUNT = "Аккаунт SkyLC"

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

USER_LOCKS: Dict[int, asyncio.Lock] = {}


def get_user_lock(tg_user_id: int) -> asyncio.Lock:
    lock = USER_LOCKS.get(tg_user_id)
    if lock is None:
        lock = asyncio.Lock()
        USER_LOCKS[tg_user_id] = lock
    return lock


@contextmanager
def db_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def esc(val: object) -> str:
    return html.escape(str(val or ""), quote=False)


def _format_exc(exc: BaseException) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _safe_parse_dt(val: object) -> Optional[datetime]:
    if not val:
        return None
    s = str(val).strip().replace("T", " ")
    if len(s) < 16:
        return None
    try:
        return parse_dt(s[:16])
    except (ValueError, TypeError):
        return None


def _has_valid_dt(val: object) -> bool:
    return _safe_parse_dt(val) is not None


def _has_valid_event(ev: object) -> bool:
    return isinstance(ev, dict) and _has_valid_dt(ev.get("plan_start"))


def _safe_event_bounds_utc(ev: dict) -> Optional[Tuple[datetime, datetime]]:
    st = _safe_parse_dt(ev.get("plan_start"))
    if st is None:
        return None
    en = _safe_parse_dt(ev.get("plan_end")) or st
    if is_zvh_event(ev):
        day_start = st.replace(hour=0, minute=0)
        end_ref = (en - timedelta(minutes=1)).date() if en > st else st.date()
        if end_ref < st.date():
            end_ref = st.date()
        day_end = datetime(end_ref.year, end_ref.month, end_ref.day) + timedelta(days=1)
        return day_start, day_end
    return st, en


def fmt_route_title(route_str: str) -> str:
    raw = re.sub(r"\s+", " ", (route_str or "")).strip()
    if not raw:
        return ""
    return raw.title()


def fmt_button_route(ev: dict) -> str:
    raw_route = (ev.get("route") or "").strip()
    if not raw_route:
        return (ev.get("title") or "").strip()

    chains = [c.strip() for c in raw_route.split("//") if c.strip()]
    if len(chains) == 1:
        points = [p.strip() for p in re.split(r"\s*→\s*", chains[0]) if p.strip()]
        if len(points) == 3 and points[0].lower() == points[2].lower():
            return f"{fmt_route_title(points[0])} ↔ {fmt_route_title(points[1])}"
        return "→".join(fmt_route_title(p) for p in points)

    return "/".join(
        "→".join(fmt_route_title(p.strip()) for p in re.split(r"\s*→\s*", c) if p.strip())
        for c in chains
    )


def _format_ac_label(ev: dict) -> str:
    pt = (ev.get("plane_type") or "").strip()
    bort = format_bort(ev.get("bort"))
    if pt and ev.get("plan_type") == 1:
        return f"{pt} · {bort}"
    if pt:
        return pt
    return bort if bort != "—" else ("—" if ev.get("plan_type") == 1 else "")


def _fmt_zvh_dates(ev: dict) -> str:
    bounds = _safe_event_bounds_utc(ev)
    if not bounds:
        return "—"
    z_st, z_en = bounds
    end_day = (z_en - timedelta(minutes=1)).date()
    if z_st.date() == end_day:
        return f"{z_st.strftime('%d.%m.%Y')} (24ч, UTC)"
    return f"{z_st.strftime('%d.%m')} — {end_day.strftime('%d.%m.%Y')} (24ч/сут., UTC)"


class AuthStates(StatesGroup):
    waiting_login = State()
    waiting_password = State()


def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with db_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS change_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                summary_html TEXT NOT NULL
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
    with db_conn() as conn:
        row = conn.execute(
            "SELECT tg_user_id, login, password, initialized FROM users WHERE tg_user_id = ?",
            (tg_user_id,),
        ).fetchone()
        if not row:
            return None
        return {"tg_user_id": row[0], "login": row[1], "password": row[2], "initialized": bool(row[3])}


def get_all_users() -> List[dict]:
    with db_conn() as conn:
        rows = conn.execute("SELECT tg_user_id, login, password, initialized FROM users").fetchall()
        return [
            {"tg_user_id": r[0], "login": r[1], "password": r[2], "initialized": bool(r[3])}
            for r in rows
        ]


def upsert_user(tg_user_id: int, login: str, password: str, initialized: bool = False):
    with db_conn() as conn:
        conn.execute("""
            INSERT INTO users (tg_user_id, login, password, initialized, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tg_user_id) DO UPDATE SET
                login = excluded.login,
                password = excluded.password,
                initialized = excluded.initialized
        """, (tg_user_id, login, password, int(initialized), datetime.now(timezone.utc).isoformat()))


def delete_user(tg_user_id: int):
    with db_conn() as conn:
        conn.execute("DELETE FROM change_history WHERE tg_user_id = ?", (tg_user_id,))
        conn.execute("DELETE FROM recent_removals WHERE tg_user_id = ?", (tg_user_id,))
        conn.execute("DELETE FROM user_events WHERE tg_user_id = ?", (tg_user_id,))
        conn.execute("DELETE FROM users WHERE tg_user_id = ?", (tg_user_id,))


def load_user_snapshot(tg_user_id: int) -> Tuple[bool, Dict[str, dict]]:
    with db_conn() as conn:
        u_row = conn.execute(
            "SELECT initialized FROM users WHERE tg_user_id = ?", (tg_user_id,)
        ).fetchone()
        initialized = bool(u_row[0]) if u_row else False
        rows = conn.execute(
            "SELECT uid, data_json FROM user_events WHERE tg_user_id = ?", (tg_user_id,)
        ).fetchall()

    events: Dict[str, dict] = {}
    for uid, data in rows:
        try:
            ev = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Skipping corrupt JSON in user_events user=%s uid=%s", tg_user_id, uid)
            continue
        if not _has_valid_event(ev):
            logger.warning(
                "Skipping event without valid plan_start in DB user=%s uid=%s raw_start=%r",
                tg_user_id, uid, ev.get("plan_start") if isinstance(ev, dict) else None,
            )
            continue
        events[uid] = ev
    return initialized, events


def save_user_snapshot(tg_user_id: int, events: Dict[str, dict]):
    clean_events = {uid: ev for uid, ev in events.items() if _has_valid_event(ev)}
    with db_conn() as conn:
        conn.execute("DELETE FROM user_events WHERE tg_user_id = ?", (tg_user_id,))
        if clean_events:
            conn.executemany(
                "INSERT INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
                [(tg_user_id, uid, json.dumps(ev, ensure_ascii=False)) for uid, ev in clean_events.items()],
            )
        conn.execute("UPDATE users SET initialized = 1 WHERE tg_user_id = ?", (tg_user_id,))


def save_single_user_event(tg_user_id: int, event: dict):
    if not _has_valid_event(event) or not event.get("uid"):
        logger.warning("Refused to save invalid event user=%s uid=%r", tg_user_id, event.get("uid") if isinstance(event, dict) else None)
        return
    with db_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
            (tg_user_id, event["uid"], json.dumps(event, ensure_ascii=False)),
        )


def commit_user_state(
    tg_user_id: int,
    events: Dict[str, dict],
    kept_removals: Dict[str, Tuple[str, dict]],
    newly_removed: List[dict],
):
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_events = {uid: ev for uid, ev in events.items() if _has_valid_event(ev)}
    rem_rows = [
        (tg_user_id, uid, rem_at, json.dumps(ev, ensure_ascii=False))
        for uid, (rem_at, ev) in kept_removals.items()
        if _has_valid_event(ev)
    ]
    for ev in newly_removed:
        if _has_valid_event(ev) and ev.get("uid"):
            rem_rows.append((tg_user_id, ev["uid"], now_iso, json.dumps(ev, ensure_ascii=False)))

    with db_conn() as conn:
        conn.execute("DELETE FROM user_events WHERE tg_user_id = ?", (tg_user_id,))
        if clean_events:
            conn.executemany(
                "INSERT INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
                [(tg_user_id, uid, json.dumps(ev, ensure_ascii=False)) for uid, ev in clean_events.items()],
            )
        conn.execute("DELETE FROM recent_removals WHERE tg_user_id = ?", (tg_user_id,))
        if rem_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO recent_removals (tg_user_id, uid, removed_at, data_json) VALUES (?, ?, ?, ?)",
                rem_rows,
            )
        conn.execute("UPDATE users SET initialized = 1 WHERE tg_user_id = ?", (tg_user_id,))


def append_change_history(tg_user_id: int, blocks: List[str]):
    if not blocks:
        return
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    with db_conn() as conn:
        conn.executemany(
            "INSERT INTO change_history (tg_user_id, created_at, summary_html) VALUES (?, ?, ?)",
            [(tg_user_id, now_iso, b) for b in blocks],
        )
        conn.execute("""
            DELETE FROM change_history
            WHERE tg_user_id = ?
              AND id NOT IN (
                  SELECT id FROM change_history
                  WHERE tg_user_id = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
        """, (tg_user_id, tg_user_id, MAX_HISTORY_PER_USER))


def load_change_history(tg_user_id: int, limit: int = 15) -> List[Tuple[str, str]]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT created_at, summary_html FROM change_history WHERE tg_user_id = ? ORDER BY id DESC LIMIT ?",
            (tg_user_id, limit),
        ).fetchall()
        return [(r[0], r[1]) for r in rows]


def load_recent_removals(tg_user_id: int) -> Dict[str, Tuple[str, dict]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with db_conn() as conn:
        conn.execute(
            "DELETE FROM recent_removals WHERE tg_user_id = ? AND removed_at < ?",
            (tg_user_id, cutoff),
        )
        rows = conn.execute(
            "SELECT uid, removed_at, data_json FROM recent_removals WHERE tg_user_id = ?",
            (tg_user_id,),
        ).fetchall()

    out: Dict[str, Tuple[str, dict]] = {}
    fallback_iso = datetime.now(timezone.utc).isoformat()
    for uid, removed_at, data in rows:
        try:
            ev = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Skipping corrupt JSON in recent_removals user=%s uid=%s", tg_user_id, uid)
            continue
        if not _has_valid_event(ev):
            logger.warning("Skipping invalid event in recent_removals user=%s uid=%s", tg_user_id, uid)
            continue
        out[uid] = (str(removed_at or fallback_iso), ev)
    return out


def _merge_missing_legs(old_events: Dict[str, dict], new_events: Dict[str, dict]) -> None:
    for uid, new_ev in new_events.items():
        if new_ev.get("plan_type") != 1 or new_ev.get("legs"):
            continue
        old_ev = old_events.get(uid)
        if not old_ev or not old_ev.get("legs"):
            continue
        if (
            old_ev.get("plan_start") == new_ev.get("plan_start")
            and (old_ev.get("plan_end") or "") == (new_ev.get("plan_end") or "")
            and (old_ev.get("route") or "") == (new_ev.get("route") or "")
        ):
            new_ev["legs"] = old_ev["legs"]
            if new_ev.get("flight_minutes") is None:
                new_ev["flight_minutes"] = old_ev.get("flight_minutes")
            if new_ev.get("ground_minutes") is None:
                new_ev["ground_minutes"] = old_ev.get("ground_minutes")


def _is_suspicious_empty_response(old_events: Dict[str, dict], new_events: Dict[str, dict]) -> bool:
    first_curr = datetime.now(timezone.utc).date().replace(day=1)
    first_curr_dt = datetime(first_curr.year, first_curr.month, first_curr.day)

    def _count_active(ev_map: Dict[str, dict]) -> int:
        cnt = 0
        for ev in ev_map.values():
            bounds = _safe_event_bounds_utc(ev)
            if bounds and bounds[1] >= first_curr_dt:
                cnt += 1
        return cnt

    old_active = _count_active(old_events)
    new_active = _count_active(new_events)

    if old_active >= 4 and new_active == 0:
        return True
    if old_active >= 10 and new_active < int(old_active * 0.25):
        return True
    return False


def fmt_date_short(dt: datetime) -> str:
    return f"{dt.day:02d} {MONTHS_RU[dt.month]} ({WEEKDAYS_RU[dt.weekday()]})"


def fmt_time_range(ev: dict) -> str:
    st = _safe_parse_dt(ev.get("plan_start"))
    if st is None:
        return ""
    if is_zvh_event(ev):
        return "24ч (весь день, UTC)"
    en = _safe_parse_dt(ev.get("plan_end")) or st
    dur = fmt_minutes(max(0, int((en - st).total_seconds() // 60)))

    if ev.get("plan_type") in (4, 14):
        return f"по {en.strftime('%d.%m.%Y')}"

    if st.date() == en.date():
        return f"{st.strftime('%H:%M')} — {en.strftime('%H:%M')} ({dur})"
    return f"{st.strftime('%H:%M')} — {en.strftime('%d.%m %H:%M')} ({dur})"


def fmt_time_range_compact(ev: dict) -> str:
    st = _safe_parse_dt(ev.get("plan_start"))
    if st is None:
        return ""
    if is_zvh_event(ev):
        return "24ч (весь день)"
    en = _safe_parse_dt(ev.get("plan_end")) or st
    dur = fmt_minutes(max(0, int((en - st).total_seconds() // 60)))

    if ev.get("plan_type") in (4, 14):
        return f"по {en.strftime('%d.%m.%Y')}"

    if st.date() == en.date():
        return f"{st.strftime('%H:%M')}–{en.strftime('%H:%M')} ({dur})"
    return f"{st.strftime('%H:%M')}–{en.strftime('%d.%m %H:%M')} ({dur})"


def _fmt_leg_span(dep_str: str, arr_str: str) -> str:
    dep_dt = _safe_parse_dt(dep_str)
    arr_dt = _safe_parse_dt(arr_str)
    if dep_dt is None or arr_dt is None:
        return f"{dep_str or '—'} — {arr_str or '—'}"
    if dep_dt.date() == arr_dt.date():
        return f"{dep_dt.strftime('%d.%m %H:%M')} — {arr_dt.strftime('%H:%M')}"
    return f"{dep_dt.strftime('%d.%m %H:%M')} — {arr_dt.strftime('%d.%m %H:%M')}"


def _event_label(ev: dict) -> str:
    kind = EVENT_TYPE_LABELS.get(ev.get("plan_type", 1), "📌 Событие")
    route = ev.get("route") or ""
    title = ev.get("title") or ""
    if ev.get("plan_type") == 3 and title and route:
        desc = f"{title} • {route}"
    else:
        desc = route or title
    return esc(f"{kind}: {desc}".strip(": "))


def _format_shift_delta(old_st: datetime, new_st: datetime) -> str:
    delta_mins = int((new_st - old_st).total_seconds() // 60)
    if delta_mins == 0:
        return ""
    sign = "+" if delta_mins > 0 else "-"
    return f" (сдвиг <code>{sign}{fmt_minutes(abs(delta_mins))}</code>)"


def _diff_legs(old_ev: dict, new_ev: dict) -> List[str]:
    old_legs = old_ev.get("legs") or []
    new_legs = new_ev.get("legs") or []
    if not old_legs or not new_legs:
        return []

    diffs: List[str] = []
    if len(old_legs) != len(new_legs):
        diffs.append(
            f"   🧩 Изменилось число легов: <s>{len(old_legs)}</s> → <b>{len(new_legs)}</b>"
        )
        return diffs

    for idx, (ol, nl) in enumerate(zip(old_legs, new_legs), start=1):
        leg_notes = []
        o_dep = ol.get("dep") or ""
        o_arr = ol.get("arr") or ""
        n_dep = nl.get("dep") or ""
        n_arr = nl.get("arr") or ""
        if o_dep != n_dep or o_arr != n_arr:
            shift_s = ""
            o_dep_dt = _safe_parse_dt(o_dep)
            n_dep_dt = _safe_parse_dt

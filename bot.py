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
            n_dep_dt = _safe_parse_dt(n_dep)
            if o_dep_dt and n_dep_dt:
                shift_s = _format_shift_delta(o_dep_dt, n_dep_dt)
            leg_notes.append(
                f"время{shift_s}: <code>{_fmt_leg_span(o_dep, o_arr)}</code> → "
                f"<code>{_fmt_leg_span(n_dep, n_arr)}</code>"
            )
        if (ol.get("route") or "") != (nl.get("route") or ""):
            leg_notes.append(f"маршрут: <s>{esc(ol.get('route') or '—')}</s> → <b>{esc(nl.get('route') or '—')}</b>")
        if (ol.get("flight_no") or "") != (nl.get("flight_no") or ""):
            leg_notes.append(f"рейс: <s>{esc(ol.get('flight_no') or '—')}</s> → <b>{esc(nl.get('flight_no') or '—')}</b>")

        if "is_passenger" in ol and "is_passenger" in nl:
            if bool(ol.get("is_passenger")) != bool(nl.get("is_passenger")):
                old_p = "П (пасс.)" if ol.get("is_passenger") else (ol.get("purpose") or "Р")
                new_p = "П (пасс.)" if nl.get("is_passenger") else (nl.get("purpose") or "Р")
                leg_notes.append(f"цель: <s>{esc(old_p)}</s> → <b>{esc(new_p)}</b>")

        if leg_notes:
            f_tag = f" {esc(nl.get('flight_no'))}" if nl.get("flight_no") else ""
            diffs.append(f"   🔹 <b>Лег {idx}{f_tag}</b> ({esc(nl.get('route') or '')}): " + "; ".join(leg_notes))

    return diffs


def _events_match_for_replacement(old_ev: dict, new_ev: dict) -> Optional[float]:
    old_bounds = _safe_event_bounds_utc(old_ev)
    new_bounds = _safe_event_bounds_utc(new_ev)
    if not old_bounds or not new_bounds:
        return None
    old_st, old_en = old_bounds
    new_st, new_en = new_bounds

    same_date = old_st.date() == new_st.date()
    overlaps = old_st < new_en and new_st < old_en
    diff_sec = abs((new_st - old_st).total_seconds())
    close_in_time = diff_sec <= 12 * 3600

    if same_date or overlaps or close_in_time:
        return diff_sec
    return None


def _events_semantically_same_for_restore(old_ev: dict, new_ev: dict) -> bool:
    if is_zvh_event(old_ev) and is_zvh_event(new_ev):
        time_same = _safe_event_bounds_utc(old_ev) == _safe_event_bounds_utc(new_ev)
    else:
        time_same = (
            old_ev.get("plan_start") == new_ev.get("plan_start")
            and (old_ev.get("plan_end") or "") == (new_ev.get("plan_end") or "")
        )
    old_crew = clean_crew_names(old_ev.get("pilots", ""), old_ev.get("tab_no", ""))
    new_crew = clean_crew_names(new_ev.get("pilots", ""), new_ev.get("tab_no", ""))
    return (
        time_same
        and (old_ev.get("route") or "") == (new_ev.get("route") or "")
        and (old_ev.get("title") or "") == (new_ev.get("title") or "")
        and old_crew == new_crew
        and format_bort(old_ev.get("bort")) == format_bort(new_ev.get("bort"))
        and (old_ev.get("comment") or "") == (new_ev.get("comment") or "")
    )


def compute_diff(
    old_map: Dict[str, dict],
    new_map: Dict[str, dict],
    prev_removals: Dict[str, Tuple[str, dict]],
) -> Tuple[List[str], List[date], bool, Dict[str, Tuple[str, dict]], List[dict]]:
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    bort_window = timedelta(hours=BORT_NOTIFY_HOURS)
    records: List[Tuple[datetime, str]] = []
    affected_dates: List[date] = []
    has_non_bort_changes = False

    kept_removals: Dict[str, Tuple[str, dict]] = dict(prev_removals)
    added_events: List[dict] = []
    removed_events: List[dict] = []

    for uid, new_ev in new_map.items():
        if uid not in old_map and _has_valid_event(new_ev):
            bounds = _safe_event_bounds_utc(new_ev)
            if bounds and bounds[1] >= today_start:
                added_events.append(new_ev)

    for uid, old_ev in old_map.items():
        if uid not in new_map and _has_valid_event(old_ev):
            bounds = _safe_event_bounds_utc(old_ev)
            if bounds and bounds[1] >= today_start:
                removed_events.append(old_ev)

    added_events.sort(key=lambda x: x["plan_start"])
    removed_events.sort(key=lambda x: x["plan_start"])

    # 1. Сначала обрабатываем точные возвраты по тому же uid из recent_removals
    remaining_added: List[dict] = []
    for add_ev in added_events:
        uid = add_ev.get("uid", "")
        if uid in kept_removals:
            _, old_ev = kept_removals.pop(uid)
            st_dt = _safe_parse_dt(add_ev.get("plan_start"))
            if st_dt is None:
                continue
            has_non_bort_changes = True
            affected_dates.append(st_dt.date())
            crew = clean_crew_names(add_ev.get("pilots", ""), add_ev.get("tab_no", ""))
            crew_line = f"\n   👥 Экипаж: {esc(crew)}" if crew else ""
            if _events_semantically_same_for_restore(old_ev, add_ev):
                block = (
                    f"🔄 <b>Восстановлено | {fmt_date_short(st_dt)}</b>\n"
                    f"   🕒 <code>{fmt_time_range(add_ev)}</code>\n"
                    f"   📍 {_event_label(add_ev)}{crew_line}"
                )
            else:
                block = (
                    f"🔄 <b>Восстановлено с изменениями | {fmt_date_short(st_dt)}</b>\n"
                    f"   ❌ Было: <code>{fmt_time_range(old_ev)}</code> | {_event_label(old_ev)}\n"
                    f"   ✅ Стало: <code>{fmt_time_range(add_ev)}</code> | {_event_label(add_ev)}{crew_line}"
                )
            records.append((st_dt, block))
        else:
            remaining_added.append(add_ev)

    # 2. Замены среди событий, исчезнувших и появившихся в этой же проверке
    unmatched_removed = list(removed_events)
    still_unmatched_added: List[dict] = []

    for add_ev in remaining_added:
        best_idx = None
        best_dist = None
        for idx, rem_ev in enumerate(unmatched_removed):
            dist = _events_match_for_replacement(rem_ev, add_ev)
            if dist is not None and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_idx = idx

        if best_idx is not None:
            old_ev = unmatched_removed.pop(best_idx)
            st_dt = _safe_parse_dt(add_ev.get("plan_start"))
            if st_dt is None:
                continue
            has_non_bort_changes = True
            affected_dates.append(st_dt.date())
            crew = clean_crew_names(add_ev.get("pilots", ""), add_ev.get("tab_no", ""))
            crew_line = f"\n   👥 Экипаж: {esc(crew)}" if crew else ""
            block = (
                f"🔄 <b>Замена | {fmt_date_short(st_dt)}</b>\n"
                f"   ❌ Было: <code>{fmt_time_range(old_ev)}</code> | {_event_label(old_ev)}\n"
                f"   ✅ Стало: <code>{fmt_time_range(add_ev)}</code> | {_event_label(add_ev)}{crew_line}"
            )
            records.append((st_dt, block))
        else:
            still_unmatched_added.append(add_ev)

    # 3. Замены вместо событий, снятых ранее (за последние 24ч)
    truly_added: List[dict] = []
    for add_ev in still_unmatched_added:
        best_uid = None
        best_dist = None
        for uid, (_, prev_ev) in kept_removals.items():
            dist = _events_match_for_replacement(prev_ev, add_ev)
            if dist is not None and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_uid = uid

        if best_uid is not None:
            _, old_ev = kept_removals.pop(best_uid)
            st_dt = _safe_parse_dt(add_ev.get("plan_start"))
            if st_dt is None:
                continue
            has_non_bort_changes = True
            affected_dates.append(st_dt.date())
            crew = clean_crew_names(add_ev.get("pilots", ""), add_ev.get("tab_no", ""))
            crew_line = f"\n   👥 Экипаж: {esc(crew)}" if crew else ""
            block = (
                f"🔄 <b>Замена (вместо снятого ранее) | {fmt_date_short(st_dt)}</b>\n"
                f"   ❌ Было: <code>{fmt_time_range(old_ev)}</code> | {_event_label(old_ev)}\n"
                f"   ✅ Стало: <code>{fmt_time_range(add_ev)}</code> | {_event_label(add_ev)}{crew_line}"
            )
            records.append((st_dt, block))
        else:
            truly_added.append(add_ev)

    for old_ev in unmatched_removed:
        st_dt = _safe_parse_dt(old_ev.get("plan_start"))
        if st_dt is None:
            continue
        has_non_bort_changes = True
        affected_dates.append(st_dt.date())
        block = (
            f"❌ <b>Удалено | {fmt_date_short(st_dt)}</b>\n"
            f"   🕒 <code>{fmt_time_range(old_ev)}</code>\n"
            f"   📍 {_event_label(old_ev)}"
        )
        records.append((st_dt, block))

    for new_ev in truly_added:
        st_dt = _safe_parse_dt(new_ev.get("plan_start"))
        if st_dt is None:
            continue
        has_non_bort_changes = True
        affected_dates.append(st_dt.date())
        crew = clean_crew_names(new_ev.get("pilots", ""), new_ev.get("tab_no", ""))
        crew_line = f"\n   👥 Экипаж: {esc(crew)}" if crew else ""
        block = (
            f"➕ <b>Добавлено | {fmt_date_short(st_dt)}</b>\n"
            f"   🕒 <code>{fmt_time_range(new_ev)}</code>\n"
            f"   📍 {_event_label(new_ev)}{crew_line}"
        )
        records.append((st_dt, block))

    # 4. Точечные изменения существующих событий
    for uid, new_ev in new_map.items():
        if uid not in old_map or not _has_valid_event(new_ev):
            continue
        old_ev = old_map[uid]
        if not _has_valid_event(old_ev):
            continue
        new_bounds = _safe_event_bounds_utc(new_ev)
        if not new_bounds or new_bounds[1] < today_start:
            continue

        old_st = _safe_parse_dt(old_ev.get("plan_start"))
        new_st = _safe_parse_dt(new_ev.get("plan_start"))
        if old_st is None or new_st is None:
            continue

        diffs = []
        event_non_bort = False
        bort_changed = False
        raw_bort_changed = False
        star_changed = False

        within_bort_window = timedelta(0) <= (new_st - now_utc) <= bort_window
        both_zvh = is_zvh_event(old_ev) and is_zvh_event(new_ev)

        if both_zvh:
            old_bounds = _safe_event_bounds_utc(old_ev)
            time_changed = old_bounds != new_bounds
        else:
            time_changed = (
                old_ev.get("plan_start") != new_ev.get("plan_start")
                or (old_ev.get("plan_end") or "") != (new_ev.get("plan_end") or "")
            )

        if time_changed:
            event_non_bort = True
            if both_zvh:
                diffs.append(
                    "   🕒 Дата (UTC):\n"
                    f"      Было: <code>{_fmt_zvh_dates(old_ev)}</code>\n"
                    f"      Стало: <code>{_fmt_zvh_dates(new_ev)}</code>"
                )
            else:
                shift_str = _format_shift_delta(old_st, new_st)
                diffs.append(
                    f"   🕒 Время (UTC){shift_str}:\n"
                    f"      Было: <code>{fmt_time_range(old_ev)}</code>\n"
                    f"      Стало: <code>{fmt_time_range(new_ev)}</code>"
                )

        if (old_ev.get("route") or "") != (new_ev.get("route") or ""):
            event_non_bort = True
            diffs.append(
                f"   📍 Маршрут: <s>{esc(old_ev.get('route') or '—')}</s> → <b>{esc(new_ev.get('route') or '—')}</b>"
            )

        if (old_ev.get("title") or "") != (new_ev.get("title") or ""):
            event_non_bort = True
            diffs.append(
                f"   🔢 Рейс / код: <s>{esc(old_ev.get('title') or '—')}</s> → <b>{esc(new_ev.get('title') or '—')}</b>"
            )

        leg_diffs = _diff_legs(old_ev, new_ev)
        if leg_diffs:
            event_non_bort = True
            diffs.extend(leg_diffs)

        old_crew = clean_crew_names(old_ev.get("pilots", ""), old_ev.get("tab_no", ""))
        new_crew = clean_crew_names(new_ev.get("pilots", ""), new_ev.get("tab_no", ""))
        if old_crew != new_crew:
            event_non_bort = True
            diffs.append(
                f"   👥 Экипаж: <s>{esc(old_crew or '—')}</s> → <b>{esc(new_crew or '—')}</b>"
            )

        old_pt = (old_ev.get("plane_type") or "").strip()
        new_pt = (new_ev.get("plane_type") or "").strip()
        if old_pt != new_pt and (old_pt or new_pt):
            event_non_bort = True
            diffs.append(
                f"   🛩 Тип ВС: <s>{esc(old_pt or '—')}</s> → <b>{esc(new_pt or '—')}</b>"
            )

        old_bort = format_bort(old_ev.get("bort"))
        new_bort = format_bort(new_ev.get("bort"))
        if old_bort != new_bort:
            raw_bort_changed = True
            if within_bort_window:
                bort_changed = True
                diffs.append(
                    f"   🛩 Борт: <s>{esc(old_bort)}</s> → <b>{esc(new_bort)}</b>"
                )

        if (old_ev.get("comment") or "") != (new_ev.get("comment") or ""):
            event_non_bort = True
            diffs.append(
                f"   💬 Примечание: <b>{esc(new_ev.get('comment') or 'удалено')}</b>"
            )

        if not old_ev.get("has_asterisk") and new_ev.get("has_asterisk"):
            star_changed = True

        if star_changed and not raw_bort_changed:
            event_non_bort = True

        if star_changed and (event_non_bort or bort_changed):
            diffs.append("   ❗️ Появилась отметка об изменении (<code>*</code>)")

        if diffs:
            if event_non_bort:
                has_non_bort_changes = True
                affected_dates.append(new_st.date())
            event_bort_only = bort_changed and not event_non_bort
            if event_bort_only:
                route_label = fmt_route_title(new_ev.get("route") or "") or (new_ev.get("title") or "").strip()
                lines = [
                    f"Обновлён борт: {fmt_date_short(new_st)}",
                    esc(route_label),
                    f"{esc(old_bort)} → {esc(new_bort)}",
                ]
                if star_changed:
                    lines.append("Отметка: *")
                block = "\n".join(lines)
            else:
                block = (
                    f"✏️ <b>Изменено | {fmt_date_short(new_st)}</b>\n"
                    f"   📍 <b>{_event_label(new_ev)}</b>\n" + "\n".join(diffs)
                )
            records.append((new_st, block))

    records.sort(key=lambda x: x[0])
    return (
        [b for _, b in records],
        sorted(set(affected_dates)),
        has_non_bort_changes,
        kept_removals,
        unmatched_removed,
    )


def _ics_escape(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _ics_fold(line: str) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    chunks = []
    cur = ""
    cur_bytes = 0
    limit = 75
    for ch in line:
        b = len(ch.encode("utf-8"))
        if cur_bytes + b > limit:
            chunks.append(cur)
            cur = " " + ch
            cur_bytes = 1 + b
        else:
            cur += ch
            cur_bytes += b
    if cur:
        chunks.append(cur)
    return "\r\n".join(chunks)


def build_ics_bytes(events: Dict[str, dict]) -> bytes:
    now_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    first_curr = datetime.now(timezone.utc).date().replace(day=1)
    first_curr_dt = datetime(first_curr.year, first_curr.month, first_curr.day)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//SkyLC Monitor//Azimuth Schedule//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Расписание Азимут (SkyLC)",
        "X-WR-TIMEZONE:UTC",
    ]

    sorted_events = sorted(
        [ev for ev in events.values() if _has_valid_event(ev)],
        key=lambda x: x["plan_start"],
    )

    for ev in sorted_events:
        bounds = _safe_event_bounds_utc(ev)
        if not bounds:
            continue
        st, en = bounds
        if en < first_curr_dt:
            continue

        ptype = ev.get("plan_type", 1)
        uid_base = ev["uid"]
        crew = clean_crew_names(ev.get("pilots", ""), ev.get("tab_no", ""))
        ac = _format_ac_label(ev)

        def _add_vevent(v_uid: str, summary: str, dt_start_line: str, dt_end_line: str, desc_lines: List[str]):
            lines.append("BEGIN:VEVENT")
            lines.append(f"UID:{v_uid}@skylc-monitor")
            lines.append(f"DTSTAMP:{now_stamp}")
            lines.append(dt_start_line)
            lines.append(dt_end_line)
            lines.append(_ics_fold(f"SUMMARY:{_ics_escape(summary)}"))
            desc = "\n".join(x for x in desc_lines if x)
            if desc:
                lines.append(_ics_fold(f"DESCRIPTION:{_ics_escape(desc)}"))
            lines.append("END:VEVENT")

        legs = sorted(ev.get("legs") or [], key=lambda l: l.get("dep") or "")

        if ptype in (4, 14):
            end_vac_date = (en - timedelta(minutes=1)).date() if en > st else en.date()
            excl_end = end_vac_date + timedelta(days=1)
            _add_vevent(
                uid_base,
                f"🌴 {ev.get('title') or 'Отпуск'}",
                f"DTSTART;VALUE=DATE:{st.strftime('%Y%m%d')}",
                f"DTEND;VALUE=DATE:{excl_end.strftime('%Y%m%d')}",
                [ev.get("comment") or ""],
            )
        elif is_zvh_event(ev):
            z_title = f"📚 {ev.get('title') or 'ЗВХ'}{' • ' + ev['route'] if ev.get('route') else ''}"
            _add_vevent(
                uid_base,
                z_title,
                f"DTSTART:{st.strftime('%Y%m%dT000000Z')}",
                f"DTEND:{en.strftime('%Y%m%dT000000Z')}",
                [ev.get("comment") or ""],
            )
        elif ptype == 1 and is_multiday_trip(ev):
            desc = [
                f"Маршрут: {ev.get('route') or ev.get('title') or ''}",
                f"Рейсы: {ev.get('title')}" if ev.get("title") else "",
                f"Экипаж: {crew}" if crew else "",
                f"ВС: {ac}" if ac else "",
                ev.get("comment") or "",
            ]
            _add_vevent(
                uid_base,
                f"🧳 Команд.: {ev.get('route') or ev.get('title') or ''}",
                f"DTSTART:{st.strftime('%Y%m%dT%H%M00Z')}",
                f"DTEND:{en.strftime('%Y%m%dT%H%M00Z')}",
                desc,
            )
            for idx, leg in enumerate(legs, start=1):
                ld = _safe_parse_dt(leg.get("dep"))
                la = _safe_parse_dt(leg.get("arr"))
                if not ld or not la:
                    continue
                is_p = bool(leg.get("is_passenger"))
                tag = "🚶 [П]" if is_p else "✈️"
                f_no = f" {leg['flight_no']}" if leg.get("flight_no") else ""
                l_desc = [
                    f"Командировка {ev.get('route') or ''}",
                    "Цель полёта: Пассажиром (П)" if is_p else (f"Цель полёта: {leg.get('purpose')}" if leg.get("purpose") else ""),
                    f"Экипаж: {crew}" if crew else "",
                    f"ВС: {leg.get('ac_type') or ac}" if (leg.get("ac_type") or ac) else "",
                ]
                _add_vevent(
                    f"{uid_base}-leg{leg.get('num', idx)}",
                    f"{tag}{f_no} {leg.get('route') or ''}",
                    f"DTSTART:{ld.strftime('%Y%m%dT%H%M00Z')}",
                    f"DTEND:{la.strftime('%Y%m%dT%H%M00Z')}",
                    l_desc,
                )
        else:
            if ptype == 1:
                all_pass = bool(legs) and all(l.get("is_passenger") for l in legs)
                prefix = "🚶 [П] " if all_pass else "✈️ "
                summary = f"{prefix}{ev.get('title') + ' ' if ev.get('title') else ''}{ev.get('route') or ''}".strip()
            elif ptype == 3:
                summary = f"📚 {ev.get('title') or 'Подготовка'}{' • ' + ev['route'] if ev.get('route') else ''}"
            elif ptype == 5:
                summary = f"⏳ {ev.get('title') or 'Резерв'}{' • ' + ev['route'] if ev.get('route') else ''}"
            else:
                summary = f"{ev.get('title') or ''} {ev.get('route') or ''}".strip() or "Событие SkyLC"

            desc = []
            for idx, leg in enumerate(legs, start=1):
                ld = _safe_parse_dt(leg.get("dep"))
                la = _safe_parse_dt(leg.get("arr"))
                if not ld or not la:
                    continue
                p_mark = " [П]" if leg.get("is_passenger") else ""
                f_no = f"{leg['flight_no']} " if leg.get("flight_no") else ""
                desc.append(f"Лег {leg.get('num', idx)}: {f_no}{leg.get('route') or ''} {ld.strftime('%H:%M')}-{la.strftime('%H:%M')} UTC{p_mark}")
            if crew:
                desc.append(f"Экипаж: {crew}")
            if ac:
                desc.append(f"ВС: {ac}")
            if ev.get("comment"):
                desc.append(ev["comment"])

            _add_vevent(
                uid_base,
                summary,
                f"DTSTART:{st.strftime('%Y%m%dT%H%M00Z')}",
                f"DTEND:{en.strftime('%Y%m%dT%H%M00Z')}",
                desc,
            )

    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_WEEK), KeyboardButton(text=BTN_CHECK)],
            [KeyboardButton(text=BTN_CURR_MONTH), KeyboardButton(text=BTN_NEXT_MONTH)],
            [KeyboardButton(text=BTN_HISTORY), KeyboardButton(text=BTN_EXPORT)],
            [KeyboardButton(text=BTN_ACCOUNT)],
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


def build_flights_inline_keyboard(
    flight_events: List[dict],
    start_date: date,
    end_date: date,
    page: int = 0,
) -> Optional[InlineKeyboardMarkup]:
    valid_events = [ev for ev in flight_events if _has_valid_event(ev)]
    if not valid_events:
        return None

    total_pages = max(1, math.ceil(len(valid_events) / BUTTONS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    slice_events = valid_events[page * BUTTONS_PER_PAGE : (page + 1) * BUTTONS_PER_PAGE]

    buttons = []
    for ev in slice_events:
        st = _safe_parse_dt(ev.get("plan_start"))
        if st is None:
            continue
        legs = ev.get("legs") or []
        all_pass = bool(legs) and all(l.get("is_passenger") for l in legs)
        tag = ""
        if is_multiday_trip(ev):
            tag = "[К] "
        elif all_pass:
            tag = "[П] "

        route_short = fmt_button_route(ev)
        label = f"{st.day:02d} {MONTHS_RU[st.month]} {tag}{route_short}"
        if len(label) > 48:
            label = label[:47] + "…"
        buttons.append(InlineKeyboardButton(text=label, callback_data=f"leg:{ev['uid']}"))

    if not buttons:
        return None

    per_row = 2 if len(buttons) > 4 else 1
    rows = [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]

    if total_pages > 1:
        s_str = start_date.strftime("%Y%m%d")
        e_str = end_date.strftime("%Y%m%d")
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="Назад", callback_data=f"lp:{s_str}:{e_str}:{page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="Вперёд", callback_data=f"lp:{s_str}:{e_str}:{page + 1}"))
        rows.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_legs_message(ev: dict) -> str:
    st = _safe_parse_dt(ev.get("plan_start"))
    if st is None:
        return "Данные о времени этого события недоступны."
    en = _safe_parse_dt(ev.get("plan_end")) or st
    total_dur = max(0, int((en - st).total_seconds() // 60))

    header_prefix = "Командировка · " if is_multiday_trip(ev) else ""
    route_full = fmt_route_title(ev.get("route") or "") or (ev.get("title") or "").strip()
    lines = [
        f"{header_prefix}{fmt_date_short(st)} · UTC",
        esc(route_full),
        f"Наряд: {fmt_time_range_compact(ev)}",
        "",
    ]

    legs = sorted(ev.get("legs") or [], key=lambda l: l.get("dep") or "")
    if not legs:
        lines.append("Подробная разбивка по легам недоступна для этого события.")
    else:
        for idx, leg in enumerate(legs):
            g_before = leg.get("ground_before_mins", 0)
            if g_before > 0:
                stop_label = "Эстафета / отдых" if g_before >= 360 else "Стоянка"
                lines.append(f"{stop_label}: {fmt_minutes(g_before)}")
            if idx > 0:
                lines.append("")

            l_dep = _safe_parse_dt(leg.get("dep"))
            l_arr = _safe_parse_dt(leg.get("arr"))
            if l_dep and l_arr:
                if l_dep.date() == l_arr.date():
                    t_str = f"{l_dep.strftime('%H:%M')}–{l_arr.strftime('%H:%M')}"
                else:
                    t_str = f"{l_dep.strftime('%d.%m %H:%M')}–{l_arr.strftime('%d.%m %H:%M')}"
            else:
                t_str = f"{leg.get('dep') or '—'}–{leg.get('arr') or '—'}"

            f_no = esc(leg["flight_no"]) if leg.get("flight_no") else f"Лег {leg.get('num', idx + 1)}"
            leg_route = esc(fmt_route_title(leg.get("route") or ""))
            pass_tag = " · Пасс. (П)" if leg.get("is_passenger") else ""
            dur_str = fmt_minutes(leg.get("duration_mins", 0))
            lines.append(f"{f_no} · {leg_route}{pass_tag}")
            lines.append(f"{t_str} ({dur_str})")

    lines.append("")
    summary_parts = []
    f_mins = ev.get("flight_minutes") or 0
    g_mins = ev.get("ground_minutes") or 0
    if f_mins:
        summary_parts.append(f"Полётное: {fmt_minutes(f_mins)}")
    if g_mins:
        summary_parts.append(f"Стоянки: {fmt_minutes(g_mins)}")
    if (not f_mins and not g_mins) or (f_mins + g_mins != total_dur):
        summary_parts.append(f"Всего: {fmt_minutes(total_dur)}")
    lines.append(" · ".join(summary_parts))

    crew = clean_crew_names(ev.get("pilots", ""), ev.get("tab_no", ""))
    if crew:
        lines.append(f"Экипаж: {esc(crew)}")
    ac = _format_ac_label(ev)
    if ac:
        lines.append(f"ВС: {esc(ac)}")
    if ev.get("comment"):
        lines.append(f"Примечание: {esc(ev['comment'])}")

    return "\n".join(lines)


async def send_images(
    bot: Bot,
    chat_id: int,
    images: List[bytes],
    prefix: str,
    flight_events: Optional[List[dict]] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
):
    if not images:
        return
    inline_kb = None
    if flight_events and start_date and end_date:
        inline_kb = build_flights_inline_keyboard(flight_events, start_date, end_date, page=0)

    if len(images) == 1:
        photo = BufferedInputFile(images[0], filename=f"{prefix}.png")
        caption = "Открыть леги:" if inline_kb else None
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
                "Открыть леги:",
                reply_markup=inline_kb,
            )


async def send_long_html(bot: Bot, chat_id: int, header: str, blocks: List[str]):
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > 3800:
            await bot.send_message(chat_id, current, reply_markup=main_keyboard())
            current = block
        else:
            current = candidate
    if current:
        await bot.send_message(chat_id, current, reply_markup=main_keyboard())


async def check_single_user(bot: Bot, user: dict, manual: bool = False):
    tg_id = user["tg_user_id"]
    lock = get_user_lock(tg_id)

    if lock.locked() and manual:
        await bot.send_message(
            tg_id,
            "⏳ Проверка уже выполняется, подождите пару секунд.",
            reply_markup=main_keyboard(),
        )
        return

    async with lock:
        t0 = time.monotonic()
        logger.info("check_single_user start user=%s manual=%s", tg_id, manual)
        parser = SkyLCParser(user["login"], user["password"])
        try:
            initialized, old_events = load_user_snapshot(tg_id)
            enrich_from = (datetime.now(timezone.utc).date() - timedelta(days=1)) if (initialized and old_events) else None
            new_events = await asyncio.wait_for(
                parser.fetch_two_months(enrich_min_date=enrich_from),
                timeout=CHECK_TIMEOUT_SEC,
            )

            if not initialized:
                save_user_snapshot(tg_id, new_events)
                await bot.send_message(
                    tg_id,
                    f"✅ Мониторинг SkyLC (<code>{esc(user['login'])}</code>, UTC) запущен.\n"
                    f"Событий загружено: <b>{len(new_events)}</b>.",
                    reply_markup=main_keyboard(),
                )
                return

            if _is_suspicious_empty_response(old_events, new_events):
                logger.warning(
                    "Suspicious empty/partial response for user %s: old=%d, new=%d",
                    tg_id, len(old_events), len(new_events),
                )
                if manual:
                    await bot.send_message(
                        tg_id,
                        "⚠️ SkyLC вернул пустой или неполный план. Старый снимок сохранён без изменений — попробуйте позже.",
                        reply_markup=main_keyboard(),
                    )
                return

            _merge_missing_legs(old_events, new_events)

            prev_removals = load_recent_removals(tg_id)
            changes, affected_dates, has_non_bort_changes, kept_removals, newly_removed = compute_diff(
                old_events, new_events, prev_removals
            )
            commit_user_state(tg_id, new_events, kept_removals, newly_removed)

            if changes:
                append_change_history(tg_id, changes)
                header_txt = "🔄 <b>Обнаружены изменения в плане:</b>" if has_non_bort_changes else ""
                await send_long_html(bot, tg_id, header_txt, changes)

                if has_non_bort_changes:
                    try:
                        today = datetime.now(timezone.utc).date()
                        future_dates = [d for d in affected_dates if d >= today]
                        if future_dates and min(future_dates) > today + timedelta(days=6):
                            pic_start = min(future_dates)
                        else:
                            pic_start = today
                        pic_end = pic_start + timedelta(days=6)

                        imgs = await asyncio.to_thread(
                            render_schedule_images,
                            new_events, pic_start, pic_end, "АКТУАЛЬНЫЙ ПЛАН НА 7 ДНЕЙ",
                        )
                        period_flights = get_period_clickable_events(new_events, pic_start, pic_end)
                        await send_images(bot, tg_id, imgs, "week_updated", period_flights, pic_start, pic_end)
                    except Exception:
                        logger.exception("Failed to render/send updated schedule image for user %s", tg_id)
                        if manual:
                            await bot.send_message(
                                tg_id,
                                f"⚠️ Изменения сохранены, но не удалось отправить картинку. Нажмите «{BTN_WEEK}».",
                                reply_markup=main_keyboard(),
                            )
            elif manual:
                now_str = datetime.now(timezone.utc).strftime("%H:%M")
                await bot.send_message(
                    tg_id,
                    f"✅ Изменений нет (проверено в {now_str} UTC).",
                    reply_markup=main_keyboard(),
                )

            logger.info(
                "check_single_user done user=%s manual=%s changes=%d elapsed=%.2fs",
                tg_id, manual, len(changes), time.monotonic() - t0,
            )

        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            logger.warning(
                "Timeout checking schedule for user %s (%s) after %.2fs",
                tg_id, type(exc).__name__, time.monotonic() - t0,
            )
            if manual:
                await bot.send_message(
                    tg_id,
                    "SkyLC не ответил вовремя (таймаут). Попробуйте позже.",
                    reply_markup=main_keyboard(),
                )
        except SkyLCAuthError:
            await bot.send_message(
                tg_id,
                f"⚠️ Не удалось войти в SkyLC под логином <code>{esc(user['login'])}</code> "
                f"(возможно, сменился пароль). Нажмите «{BTN_ACCOUNT}», чтобы обновить данные.",
                reply_markup=main_keyboard(),
            )
        except Exception as e:
            logger.exception("Error checking schedule for user %s", tg_id)
            if manual:
                await bot.send_message(
                    tg_id,
                    f"⚠️ Ошибка при запросе к SkyLC: <code>{esc(_format_exc(e))}</code>",
                )
        finally:
            await parser.close()


async def scheduler_loop(bot: Bot):
    await asyncio.sleep(3)
    while True:
        users = get_all_users()
        for user in users:
            try:
                await check_single_user(bot, user, manual=False)
            except Exception:
                logger.exception("Unhandled scheduler error for user %s", user.get("tg_user_id"))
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
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения.")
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
                f"Бот мониторинга SkyLC активен (логин: <code>{esc(user['login'])}</code>, время: <b>UTC</b>).",
                reply_markup=main_keyboard(),
            )

    @dp.message(F.text.in_({BTN_ACCOUNT, f"👤 {BTN_ACCOUNT}"}))
    async def btn_account(message: Message, state: FSMContext):
        await state.clear()
        user = get_user(message.from_user.id)
        if not user:
            await ensure_registered(message, state)
            return
        await message.answer(
            f"👤 <b>Подключённый аккаунт SkyLC</b>\n\n"
            f"Логин: <code>{esc(user['login'])}</code>\n"
            f"Часовой пояс: <b>UTC</b>\n"
            f"Автопроверка: каждые <b>{CHECK_INTERVAL} мин</b>",
            reply_markup=account_inline_keyboard(),
        )

    @dp.callback_query(F.data == "noop")
    async def cb_noop(callback: CallbackQuery):
        await callback.answer()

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
            f"Чтобы подключиться снова, нажмите «{BTN_ACCOUNT}».",
            reply_markup=main_keyboard(),
        )

    @dp.callback_query(F.data == "del_msg")
    async def cb_del_msg(callback: CallbackQuery):
        await callback.answer()
        try:
            await callback.message.delete()
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("lp:"))
    async def cb_leg_page(callback: CallbackQuery):
        parts = callback.data.split(":")
        if len(parts) != 4:
            await callback.answer()
            return
        _, s_str, e_str, page_str = parts
        try:
            s_date = datetime.strptime(s_str, "%Y%m%d").date()
            e_date = datetime.strptime(e_str, "%Y%m%d").date()
            page = int(page_str)
        except ValueError:
            await callback.answer()
            return

        user = get_user(callback.from_user.id)
        if not user:
            await callback.answer("Сначала привяжите аккаунт SkyLC.", show_alert=True)
            return

        _, events = load_user_snapshot(user["tg_user_id"])
        period_flights = get_period_clickable_events(events, s_date, e_date)
        kb = build_flights_inline_keyboard(period_flights, s_date, e_date, page=page)
        await callback.answer()
        if kb:
            try:
                await callback.message.edit_reply_markup(reply_markup=kb)
            except Exception:
                pass

    @dp.callback_query(F.data.startswith("leg:"))
    async def cb_leg_details(callback: CallbackQuery):
        t0 = time.monotonic()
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

        legs = ev.get("legs") or []
        needs_refresh = ev.get("plan_type") == 1 and (not legs or "is_passenger" not in legs[0])
        if needs_refresh:
            await callback.answer("Загружаю детали из SkyLC...")
            parser = SkyLCParser(user["login"], user["password"])
            try:
                await asyncio.wait_for(parser.login(), timeout=30)
                ev = await asyncio.wait_for(parser.enrich_single_event(ev), timeout=30)
                save_single_user_event(user["tg_user_id"], ev)
            except Exception as exc:
                logger.warning("Failed to refresh leg details uid=%s user=%s: %s", uid, user["tg_user_id"], _format_exc(exc))
            finally:
                await parser.close()
        else:
            await callback.answer()

        close_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Закрыть", callback_data="del_msg")]]
        )
        await callback.message.answer(format_legs_message(ev), reply_markup=close_kb)
        logger.info("cb_leg_details uid=%s user=%s elapsed=%.2fs", uid, user["tg_user_id"], time.monotonic() - t0)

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
            events = await asyncio.wait_for(parser.fetch_two_months(), timeout=CHECK_TIMEOUT_SEC)
            upsert_user(message.from_user.id, login_text, password_text, initialized=True)
            save_user_snapshot(message.from_user.id, events)

            await status_msg.edit_text(
                f"✅ Аккаунт <code>{esc(login_text)}</code> успешно привязан (время: <b>UTC</b>)!\n"
                f"Загружено событий: <b>{len(events)}</b>. Проверка обновлений — каждые <b>{CHECK_INTERVAL} мин</b>."
            )
            today = datetime.now(timezone.utc).date()
            end_date = today + timedelta(days=6)
            imgs = await asyncio.to_thread(render_schedule_images, events, today, end_date, "РАСПИСАНИЕ НА НЕДЕЛЮ")
            period_flights = get_period_clickable_events(events, today, end_date)
            await send_images(bot, message.chat.id, imgs, "week_init", period_flights, today, end_date)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            await status_msg.edit_text("SkyLC не ответил вовремя (таймаут). Попробуйте снова позже.")
        except SkyLCAuthError:
            await status_msg.edit_text(
                f"❌ Не удалось войти: неверный логин или пароль от SkyLC.\n"
                f"Нажмите «{BTN_ACCOUNT}», чтобы попробовать снова."
            )
        except Exception as e:
            logger.exception("Registration error")
            await status_msg.edit_text(f"⚠️ Ошибка при подключении к SkyLC: <code>{esc(_format_exc(e))}</code>")
        finally:
            await parser.close()

    @dp.message(F.text.in_({BTN_CHECK, f"🔄 {BTN_CHECK}"}))
    async def btn_check(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        await message.answer("⏳ Проверяю план в SkyLC...", reply_markup=main_keyboard())
        await check_single_user(bot, user, manual=True)

    @dp.message(F.text.in_({BTN_HISTORY, f"📜 {BTN_HISTORY}"}))
    async def btn_history(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        rows = load_change_history(user["tg_user_id"], limit=15)
        if not rows:
            await message.answer(
                "📜 История правок пока пуста — здесь будут сохраняться последние изменения плана.",
                reply_markup=main_keyboard(),
            )
            return
        blocks = [f"<i>[{ts} UTC]</i>\n{summary}" for ts, summary in rows]
        await send_long_html(bot, message.chat.id, "📜 <b>Последние изменения в расписании:</b>", blocks)

    @dp.message(F.text.in_({BTN_EXPORT, f"📆 {BTN_EXPORT}"}))
    async def btn_export_ics(message: Message, state: FSMContext):
        user = await ensure_registered(message, state)
        if not user:
            return
        _, events = load_user_snapshot(user["tg_user_id"])
        if not events:
            await message.answer("Нет данных для экспорта.", reply_markup=main_keyboard())
            return
        ics_bytes = build_ics_bytes(events)
        doc = BufferedInputFile(ics_bytes, filename="azimuth_schedule.ics")
        await bot.send_document(
            message.chat.id,
            document=doc,
            caption="📆 Файл календаря (UTC). Откройте его на телефоне, чтобы импортировать рейсы в Google или Apple Calendar.",
            reply_markup=main_keyboard(),
        )

    @dp.message(F.text.in_({BTN_WEEK, f"📅 {BTN_WEEK}"}))
    async def btn_week(message: Message, state: FSMContext):
        t0 = time.monotonic()
        logger.info("btn_week start user=%s", message.from_user.id)
        user = await ensure_registered(message, state)
        if not user:
            return
        _, events = load_user_snapshot(user["tg_user_id"])
        today = datetime.now(timezone.utc).date()
        end_date = today + timedelta(days=6)
        imgs = await asyncio.to_thread(render_schedule_images, events, today, end_date, "РАСПИСАНИЕ НА НЕДЕЛЮ")
        period_flights = get_period_clickable_events(events, today, end_date)
        await send_images(bot, message.chat.id, imgs, "week", period_flights, today, end_date)
        logger.info("btn_week done user=%s elapsed=%.2fs", message.from_user.id, time.monotonic() - t0)

    @dp.message(F.text.in_({BTN_CURR_MONTH, f"🗓 {BTN_CURR_MONTH}"}))
    async def btn_curr_month(message: Message, state: FSMContext):
        t0 = time.monotonic()
        logger.info("btn_curr_month start user=%s", message.from_user.id)
        user = await ensure_registered(message, state)
        if not user:
            return
        _, events = load_user_snapshot(user["tg_user_id"])
        today = datetime.now(timezone.utc).date()
        start_date = today.replace(day=1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        end_date = today.replace(day=last_day)
        title = f"ПЛАН НА {MONTHS_NOM_UP[today.month]} {today.year}"
        imgs = await asyncio.to_thread(render_schedule_images, events, start_date, end_date, title)
        period_flights = get_period_clickable_events(events, start_date, end_date)
        await send_images(bot, message.chat.id, imgs, "curr_month", period_flights, start_date, end_date)
        logger.info("btn_curr_month done user=%s elapsed=%.2fs", message.from_user.id, time.monotonic() - t0)

    @dp.message(F.text.in_({BTN_NEXT_MONTH, f"⏭ {BTN_NEXT_MONTH}"}))
    async def btn_next_month(message: Message, state: FSMContext):
        t0 = time.monotonic()
        logger.info("btn_next_month start user=%s", message.from_user.id)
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
        imgs = await asyncio.to_thread(render_schedule_images, events, start_date, end_date, title)
        period_flights = get_period_clickable_events(events, start_date, end_date)
        await send_images(bot, message.chat.id, imgs, "next_month", period_flights, start_date, end_date)
        logger.info("btn_next_month done user=%s elapsed=%.2fs", message.from_user.id, time.monotonic() - t0)

    bg_task = asyncio.create_task(scheduler_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        bg_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import calendar
import html
import json
import logging
import math
import os
import re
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
    format_comment_note,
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

BUTTONS_PER_PAGE = 8
MAX_HISTORY_PER_USER = 30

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

# Блокировки на пользователя: исключают гонку между автопроверкой и кнопкой «Проверить сейчас»
USER_LOCKS: Dict[int, asyncio.Lock] = {}


def get_user_lock(tg_user_id: int) -> asyncio.Lock:
    lock = USER_LOCKS.get(tg_user_id)
    if lock is None:
        lock = asyncio.Lock()
        USER_LOCKS[tg_user_id] = lock
    return lock


def esc(val: object) -> str:
    return html.escape(str(val or ""), quote=False)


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
                            [(DEFAULT_USER_ID, uid, data) for uid, data

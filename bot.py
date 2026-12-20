import asyncio
import calendar
import copy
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
    get_event_bounds_utc,
    get_period_clickable_events,
    is_multiday_trip,
    is_zvh_event,
    parse_dt,
    render_schedule_images,
)

load_dotenv()

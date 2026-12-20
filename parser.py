import asyncio
import html
import json
import logging
import re
from datetime import datetime, date, timedelta, timezone
from typing import Dict, List, Optional, Tuple
import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://links.azimuth.ru"
DEFAULT_WORKPLAN_URL = f"{BASE_URL}/workplan/sm-46"
DETAILS_URL = f"{BASE_URL}/workplan/view-1/ajax-1"


class SkyLCAuthError(Exception):
    pass


class SkyLCParser:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.workplan_url: Optional[str] = None
        self._home_html: Optional[str] = None
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0),
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                )
            },
        )

    async def close(self):
        await self.client.aclose()

    async def login(self) -> None:
        resp = await self.client.get(f"{BASE_URL}/")
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        form = soup.find("form", {"name": "login"})
        if not form:

import asyncio
import html
import json
import re
from datetime import datetime, date, timezone
from typing import Dict, List, Optional, Tuple
import httpx
from bs4 import BeautifulSoup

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
        self.client = httpx.AsyncClient(
            timeout=30.0,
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
            await self._resolve_workplan_url()
            return

        payload: Dict[str, str] = {}
        for inp in form.find_all("input"):
            name = inp.get("name")
            if not name:
                continue
            inp_type = (inp.get("type") or "").lower()
            if inp_type == "password":
                payload[name] = self.password
            elif name == "username":
                payload[name] = self.username
            else:
                payload[name] = inp.get("value", "")

        files = {k: (None, v) for k, v in payload.items()}
        post_resp = await self.client.post(f"{BASE_URL}/", files=files)
        post_resp.raise_for_status()

        if 'name="login"' in post_resp.text and 'id="form_login"' in post_resp.text:
            raise SkyLCAuthError("Неверный логин или пароль от SkyLC.")

        if "/workplan" in str(post_resp.url):
            self.workplan_url = str(post_resp.url).split("?")[0]
        else:
            await self._resolve_workplan_url()

    async def _resolve_workplan_url(self) -> str:
        if self.workplan_url:
            return self.workplan_url
        try:
            resp = await self.client.get(f"{BASE_URL}/workplan/")
            if resp.status_code == 200 and "/workplan" in str(resp.url):
                self.workplan_url = str(resp.url).split("?")[0]
                return self.workplan_url
        except Exception:
            pass
        self.workplan_url = DEFAULT_WORKPLAN_URL
        return self.workplan_url

    async def _fetch_month_html(self, target_date: date) -> str:
        target_url = await self._resolve_workplan_url()
        date_str = target_date.strftime("01.%m.%Y")
        data = {
            "dateFrom": date_str,
            "time_type": "UTC",
        }
        resp = await self.client.post(target_url, data=data)
        resp.raise_for_status()

        if 'id="form_login"' in resp.text or 'name="username"' in resp.text:
            await self.login()
            target_url = await self._resolve_workplan_url()
            resp = await self.client.post(target_url, data=data)
            resp.raise_for_status()

        return resp.text

    @staticmethod
    def _parse_flight_details_html(details_html: str) -> Tuple[Optional[int], Optional[int]]:
        soup = BeautifulSoup(details_html, "html.parser")
        legs = []

        for tr in soup.find_all("tr", class_="tr-hover"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 6:
                continue
            dep_str = tds[4].get_text(strip=True)
            arr_str = tds[5].get_text(strip=True)
            try:
                dep_dt = datetime.strptime(dep_str[:16], "%d-%m-%Y %H:%M")
                arr_dt = datetime.strptime(arr_str[:16], "%d-%m-%Y %H:%M")
                legs.append((dep_dt, arr_dt))
            except ValueError:
                continue

        if not legs:
            return None, None

        legs.sort(key=lambda x: x[0])
        flight_mins = 0
        ground_mins = 0

        for i, (dep_dt, arr_dt) in enumerate(legs):
            dur = int((arr_dt - dep_dt).total_seconds() // 60)
            if dur > 0:
                flight_mins += dur
            if i > 0:
                prev_arr = legs[i - 1][1]
                stop = int((dep_dt - prev_arr).total_seconds() // 60)
                if stop > 0:
                    ground_mins += stop

        return flight_mins, ground_mins

    async def _enrich_flight_details(self, event: dict, sem: asyncio.Semaphore) -> None:
        if event.get("plan_type") != 1:
            return
        id_para = event.get("id_para") or event.get("plan_id")
        min_date = event.get("min_para_date_local") or ""
        if not id_para:
            return

        payload = {
            "info": "1",
            "id_para": str(id_para),
            "min_para_date_local": str(min_date),
            "comment": "",
            "plan_type": "1",
        }
        async with sem:
            try:
                resp = await self.client.post(DETAILS_URL, data=payload)
                resp.raise_for_status()
                flight_mins, ground_mins = self._parse_flight_details_html(resp.text)
                event["flight_minutes"] = flight_mins
                event["ground_minutes"] = ground_mins
            except Exception:
                pass

    @staticmethod
    def _extract_asterisk_ids(page_html: str) -> set:
        soup = BeautifulSoup(page_html, "html.parser")
        asterisk_ids = set()
        hronology = soup.find("div", class_="hronology")
        if not hronology:
            return asterisk_ids

        for row in hronology.find_all("tr"):
            if row.find("i", class_="glyphicon-asterisk"):
                btn = row.find("button", onclick=True)
                if btn:
                    m = re.search(r"work_plan\('(\d+)'", btn["onclick"])
                    if m:
                        asterisk_ids.add(str(m.group(1)))
        return asterisk_ids

    @staticmethod
    def _extract_balanced_json(text: str, start_idx: int) -> str:
        open_ch = text[start_idx]
        close_ch = "]" if open_ch == "[" else "}"
        depth = 0
        in_str: Optional[str] = None
        escape = False
        for i in range(start_idx, len(text)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1]
        raise ValueError(f"Не найдена закрывающая скобка {close_ch} в CreateTablet.")

    @staticmethod
    def _extract_tablet_json(page_html: str) -> List[dict]:
        marker = re.search(r"CreateTablet\(\s*['\"]UTC['\"]\s*,\s*", page_html)
        if not marker:
            raise ValueError("Не найден блок CreateTablet('UTC') на странице расписания.")

        start_idx = marker.end()
        while start_idx < len(page_html) and page_html[start_idx].isspace():
            start_idx += 1

        rest = page_html[start_idx:]
        if re.match(r"^(null|undefined|false|['\"]\s*['\"]|\))", rest, flags=re.IGNORECASE):
            return []

        if not rest.startswith(("[", "{")):
            snippet = rest[:80].replace("\n", " ")
            raise ValueError(f"Неожиданный формат данных в CreateTablet: {snippet}")

        decoder = json.JSONDecoder(strict=False)
        try:
            data, _ = decoder.raw_decode(page_html, start_idx)
        except json.JSONDecodeError as orig_err:
            raw_json = SkyLCParser._extract_balanced_json(page_html, start_idx)
            cleaned = re.sub(r",\s*([\]}])", r"\1", raw_json)
            cleaned = re.sub(r":\s*undefined\b", ": null", cleaned)
            try:
                data = json.loads(cleaned, strict=False)
            except json.JSONDecodeError:
                err_ctx = page_html[max(0, orig_err.pos - 40) : orig_err.pos + 40].replace("\n", " ")
                raise ValueError(f"Ошибка разбора JSON SkyLC ({orig_err.msg}): ...{err_ctx}...")

        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            return [item for item in data.values() if isinstance(item, dict)]
        return []

    @staticmethod
    def _clean_text(val: Optional[str]) -> str:
        if not val:
            return ""
        text = html.unescape(str(val))
        text = re.sub(r"<br\s*/?>", ", ", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"\s+", " ", text).strip(" ,")
        return text

    def _normalize_item(self, raw: dict, asterisk_ids: set) -> dict:
        plan_type = int(raw.get("plan_type") or 0)
        plan_id = str(raw.get("plan_id") or "")
        uid = f"{plan_type}_{plan_id}"

        raw_route = self._clean_text(raw.get("flight_route"))
        clean_route = re.sub(r"\s*\[(прил\.|до)\s+.*?\]$", "", raw_route).strip()
        clean_route = clean_route.replace(" / ", " → ")

        title = self._clean_text(raw.get("flight_no"))
        plane_type = self._clean_text(raw.get("plane_type"))
        bort = self._clean_text(raw.get("bort_numbers"))
        pilots = self._clean_text(raw.get("pilots"))
        comment = self._clean_text(raw.get("comment_text"))

        return {
            "uid": uid,
            "plan_type": plan_type,
            "plan_id": plan_id,
            "tab_no": str(raw.get("tab_no") or ""),
            "id_para": raw.get("id_para"),
            "min_para_date_local": raw.get("min_para_date_local") or raw.get("min_para_date_utc"),
            "plan_date": raw.get("plan_date") or "",
            "plan_start": (raw.get("plan_start") or "")[:16],
            "plan_end": (raw.get("plan_end") or "")[:16],
            "is_early": bool(raw.get("is_early")),
            "title": title,
            "route": clean_route,
            "raw_route": raw_route,
            "plane_type": plane_type,
            "bort": bort,
            "pilots": pilots,
            "comment": comment,
            "has_asterisk": plan_id in asterisk_ids,
            "flight_minutes": None,
            "ground_minutes": None,
        }

    async def fetch_two_months(self, base_date: Optional[date] = None) -> Dict[str, dict]:
        today = base_date or datetime.now(timezone.utc).date()
        first_curr = today.replace(day=1)

        if first_curr.month == 12:
            first_next = first_curr.replace(year=first_curr.year + 1, month=1)
        else:
            first_next = first_curr.replace(month=first_curr.month + 1)

        events: Dict[str, dict] = {}
        for month_start in (first_curr, first_next):
            page_html = await self._fetch_month_html(month_start)
            asterisk_ids = self._extract_asterisk_ids(page_html)
            raw_items = self._extract_tablet_json(page_html)
            for raw in raw_items:
                norm = self._normalize_item(raw, asterisk_ids)
                events[norm["uid"]] = norm

        sem = asyncio.Semaphore(5)
        tasks = [
            self._enrich_flight_details(ev, sem)
            for ev in events.values()
            if ev.get("plan_type") == 1
        ]
        if tasks:
            await asyncio.gather(*tasks)

        return events

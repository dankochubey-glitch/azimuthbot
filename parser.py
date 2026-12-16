import asyncio
import html
import json
import re
from datetime import datetime, date, timedelta, timezone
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
    def _clean_text(val: Optional[str]) -> str:
        if not val:
            return ""
        text = html.unescape(str(val))
        text = re.sub(r"<br\s*/?>", ", ", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"\s+", " ", text).strip(" ,")
        return text

    @staticmethod
    def _split_route_into_legs(route_str: str) -> List[Tuple[str, str]]:
        pairs: List[Tuple[str, str]] = []
        if not route_str:
            return pairs
        for chain in route_str.split("//"):
            pts = [p.strip() for p in re.split(r"\s*(?:→|/)\s*", chain) if p.strip()]
            for i in range(len(pts) - 1):
                pairs.append((pts[i], pts[i + 1]))
        return pairs

    @classmethod
    def _parse_flight_details_html(
        cls,
        details_html: str,
        route_str: str = "",
        plan_start_str: str = "",
    ) -> Tuple[Optional[int], Optional[int], List[dict]]:
        soup = BeautifulSoup(details_html, "html.parser")
        raw_legs = []

        for tr in soup.find_all("tr", class_="tr-hover"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 6:
                continue
            cells = [cls._clean_text(td.get_text(" ", strip=True)) for td in tds]
            dep_str = cells[4]
            arr_str = cells[5]
            try:
                dep_dt = datetime.strptime(dep_str[:16], "%d-%m-%Y %H:%M")
                arr_dt = datetime.strptime(arr_str[:16], "%d-%m-%Y %H:%M")
            except ValueError:
                continue

            flight_no = ""
            airports: List[str] = []
            for idx, val in enumerate(cells[:4]):
                if not val or val in ("-", "—"):
                    continue
                if re.match(r"^\d{1,2}$", val):
                    continue
                if not flight_no and re.match(r"^(?:[A-ZА-Я0-9]{2}\s*-?\s*)?\d{2,4}[A-ZА-Я]?$", val):
                    flight_no = val
                elif not re.search(r"\d{2}-\d{2}-\d{4}", val):
                    airports.append(val)

            dep_ap = airports[0] if len(airports) >= 1 else ""
            arr_ap = airports[1] if len(airports) >= 2 else ""

            raw_legs.append({
                "flight_no": flight_no,
                "dep_ap": dep_ap,
                "arr_ap": arr_ap,
                "dep_dt": dep_dt,
                "arr_dt": arr_dt,
            })

        if not raw_legs:
            return None, None, []

        raw_legs.sort(key=lambda x: x["dep_dt"])

        # Приводим времена легов к UTC, если таблица ajax-1 вернула местное время
        tz_shift = timedelta(0)
        if plan_start_str:
            try:
                utc_start = datetime.strptime(plan_start_str[:16], "%Y-%m-%d %H:%M")
                diff_sec = (utc_start - raw_legs[0]["dep_dt"]).total_seconds()
                diff_hours = round(diff_sec / 3600)
                if abs(diff_hours) <= 12 and abs(diff_sec - diff_hours * 3600) < 60:
                    tz_shift = timedelta(hours=diff_hours)
            except ValueError:
                pass

        route_pairs = cls._split_route_into_legs(route_str)
        use_route_fallback = len(route_pairs) == len(raw_legs)

        flight_mins = 0
        ground_mins = 0
        parsed_legs: List[dict] = []

        for i, item in enumerate(raw_legs):
            dep_dt = item["dep_dt"] + tz_shift
            arr_dt = item["arr_dt"] + tz_shift
            dur = max(0, int((arr_dt - dep_dt).total_seconds() // 60))
            flight_mins += dur

            dep_ap = item["dep_ap"] or (route_pairs[i][0] if use_route_fallback else "")
            arr_ap = item["arr_ap"] or (route_pairs[i][1] if use_route_fallback else "")

            ground_after: Optional[int] = None
            if i + 1 < len(raw_legs):
                next_dep = raw_legs[i + 1]["dep_dt"] + tz_shift
                stop = int((next_dep - arr_dt).total_seconds() // 60)
                if stop > 0:
                    ground_mins += stop
                    ground_after = stop
                else:
                    ground_after = 0

            parsed_legs.append({
                "flight_no": item["flight_no"],
                "dep_ap": dep_ap,
                "arr_ap": arr_ap,
                "dep": dep_dt.strftime("%Y-%m-%d %H:%M"),
                "arr": arr_dt.strftime("%Y-%m-%d %H:%M"),
                "flight_mins": dur,
                "ground_after_mins": ground_after,
            })

        return flight_mins, ground_mins, parsed_legs

    async def enrich_single_event(self, event: dict) -> None:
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
        try:
            resp = await self.client.post(DETAILS_URL, data=payload)
            resp.raise_for_status()
            if 'id="form_login"' in resp.text or 'name="username"' in resp.text:
                await self.login()
                resp = await self.client.post(DETAILS_URL, data=payload)
                resp.raise_for_status()

            flight_mins, ground_mins, legs = self._parse_flight_details_html(
                resp.text,
                route_str=event.get("route") or "",
                plan_start_str=event.get("plan_start") or "",
            )
            event["flight_minutes"] = flight_mins
            event["ground_minutes"] = ground_mins
            event["legs"] = legs
        except Exception:
            pass

    async def _enrich_flight_details(self, event: dict, sem: asyncio.Semaphore) -> None:
        async with sem:
            await self.enrich_single_event(event)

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
        marker = re.search(r"CreateTablet\(\s*['\"]UTC['\"]\s*,\s*", page_html) if not marker: raise ValueError("Не найден блок CreateTablet('UTC') на странице расписания.")          start_idx = marker.end() while start_idx < len(page_html) and page_html[start_idx].isspace(): start_idx += 1          rest = page_html[start_idx:] if re.match(r"^(null\vert{}undefined\vert{}false\vert{}['\"]\s*['\"]\vert{}\))", rest, flags=re.IGNORECASE):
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

    def _normalize_item(self, raw: dict, asterisk_ids: set) -> dict:
        plan_type = int(raw.get("plan_type") or 0)
        plan_id = str(raw.get("plan_id") or "")
        uid = f"{plan_type}_{plan_id}"

        raw_route = self._clean_text(raw.get("flight_route"))
        clean_route = re.sub(r"\s*\[(прил\.|до)\s+.*?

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
            self._home_html = resp.text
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
            self._home_html = None
            self.workplan_url = str(post_resp.url).split("?")[0]
        else:
            self._home_html = post_resp.text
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
    def _build_route_leg_pairs(clean_route: str) -> List[str]:
        if not clean_route:
            return []
        pairs: List[str] = []
        chains = [c.strip() for c in clean_route.split("//") if c.strip()]
        for chain in chains:
            points = [p.strip() for p in chain.split("→") if p.strip()]
            if len(points) >= 2:
                for i in range(len(points) - 1):
                    pairs.append(f"{points[i]} → {points[i + 1]}")
        return pairs

    @staticmethod
    def _normalize_leg_route(raw_leg_route: str) -> str:
        # Сохраняем дефисы внутри названий (ПУЛКОВО-1, КРАСНДАР-2, РОСТОВ-НА-ДОНУ)
        text = re.sub(r"\s+[-–—/]\s+", " → ", raw_leg_route.strip())
        text = re.sub(r"\s+", " ", text).strip()
        return text

    @staticmethod
    def _parse_modal_dt(raw_str: str) -> Optional[datetime]:
        clean = re.sub(r"\s+", " ", raw_str).strip()
        m = re.search(r"(\d{2})[.\-](\d{2})[.\-](\d{4})\s+(\d{2}:\d{2})", clean)
        if not m:
            return None
        day_s, mon_s, yr_s, hm_s = m.groups()
        try:
            return datetime.strptime(f"{day_s}-{mon_s}-{yr_s} {hm_s}", "%d-%m-%Y %H:%M")
        except ValueError:
            return None

    @staticmethod
    def _is_passenger_purpose(purpose_raw: str) -> bool:
        p = re.sub(r"\s+", " ", (purpose_raw or "")).strip().upper()
        # В OpenSky кириллица: "П" = пассажиром (DH), "Р" (визуально похоже на лат. "P") = рейсовый/регулярный
        return p == "П" or p.startswith("ПАСС")

    @classmethod
    def _extract_modal_comment(cls, soup: BeautifulSoup) -> str:
        """Извлекает поле 'Комментарий' / 'Примечание' из модального окна OpenSky."""
        junk_markers = (
            "щелкните по строке",
            "щёлкните по строке",
            "полетное задание",
            "полётное задание",
            "дополнительная информация",
        )

        def _is_valid_comment(val: str) -> bool:
            if not val or len(val) > 300:
                return False
            low = val.lower()
            if low in ("комментарий", "примечание", "-", "—", "нет"):
                return False
            return not any(m in low for m in junk_markers)

        def _read_el_value(el) -> str:
            if el.name == "textarea":
                return cls._clean_text(el.get_text(" ", strip=True) or el.get("value"))
            if el.name == "input":
                return cls._clean_text(el.get("value"))
            inner_field = el.find(["textarea", "input"])
            if inner_field:
                v = (
                    inner_field.get_text(" ", strip=True)
                    if inner_field.name == "textarea"
                    else inner_field.get("value")
                )
                return cls._clean_text(v)
            return cls._clean_text(el.get_text(" ", strip=True))

        # 1. Любой <textarea>
        for ta in soup.find_all("textarea"):
            val = _read_el_value(ta)
            if _is_valid_comment(val):
                return val

        # 2. <input> с name/id, похожим на comment / комментар
        for inp in soup.find_all("input"):
            key = f"{inp.get('name') or ''} {inp.get('id') or ''}".lower()
            if "comment" in key or "комментар" in key or "примечан" in key:
                val = _read_el_value(inp)
                if _is_valid_comment(val):
                    return val

        # 3. Заголовок "Комментарий" / "Примечание" -> соседний элемент (или сосед родителя)
        for tag in soup.find_all(["label", "div", "span", "p", "th", "td", "b", "strong", "h4", "h5"]):
            lbl = cls._clean_text(tag.get_text(" ", strip=True)).lower().rstrip(": ")
            if lbl not in ("комментарий", "примечание"):
                continue

            sib = tag.find_next_sibling()
            if sib:
                val = _read_el_value(sib)
                if _is_valid_comment(val):
                    return val

            if tag.parent is not None:
                p_sib = tag.parent.find_next_sibling()
                if p_sib:
                    val = _read_el_value(p_sib)
                    if _is_valid_comment(val):
                        return val

        return ""

    @classmethod
    def _parse_flight_details_html(
        cls,
        details_html: str,
        route_pairs: Optional[List[str]] = None,
        plan_start_utc: str = "",
    ) -> Tuple[Optional[int], Optional[int], List[dict], str]:
        """Парсит HTML модального окна 'Дополнительная информация' (/workplan/view-1/ajax-1).

        Точная структура колонок OpenSky:
          0: №
          1: Тип ВС (например, RRJ-95)
          2: № рейса (например, A46039)
          3: Маршрут (например, МИНВОДЫ - САРАНСК)
          4: Дата и время вылета (DD-MM-YYYY HH:MM)
          5: Дата и время прилета (DD-MM-YYYY HH:MM)
          6: Цель полета ("Р" = регулярный / "П" = пассажиром)
          7: Полетное задание ("ПЗ не найдено" / номер)
          8: Кнопка "i"
        """
        soup = BeautifulSoup(details_html, "html.parser")
        modal_comment = cls._extract_modal_comment(soup)

        candidate_rows = soup.find_all("tr", class_="tr-hover")
        if not candidate_rows:
            candidate_rows = soup.find_all("tr")

        raw_rows = []
        for tr in candidate_rows:
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 6:
                continue
            dep_dt = cls._parse_modal_dt(tds[4].get_text(" ", strip=True))
            arr_dt = cls._parse_modal_dt(tds[5].get_text(" ", strip=True))
            if not dep_dt or not arr_dt:
                continue

            ac_type = cls._clean_text(tds[1].get_text(" ", strip=True)) if len(tds) > 1 else ""
            flight_no = cls.normalize_flight_code(tds[2].get_text(" ", strip=True)) if len(tds) > 2 else ""
            route_cell = cls._clean_text(tds[3].get_text(" ", strip=True)) if len(tds) > 3 else ""
            purpose = cls._clean_text(tds[6].get_text(" ", strip=True)) if len(tds) > 6 else ""
            pz_text = cls._clean_text(tds[7].get_text(" ", strip=True)) if len(tds) > 7 else ""

            raw_rows.append((dep_dt, arr_dt, ac_type, flight_no, route_cell, purpose, pz_text))

        if not raw_rows:
            return None, None, [], modal_comment

        raw_rows.sort(key=lambda x: x[0])

        # Автоматическая поправка часового пояса, если сервер вернул не UTC
        tz_offset = timedelta(0)
        if plan_start_utc and len(plan_start_utc) >= 16:
            try:
                st_utc = datetime.strptime(plan_start_utc[:16], "%Y-%m-%d %H:%M")
                diff = raw_rows[0][0] - st_utc
                if abs(diff) <= timedelta(hours=14) and int(diff.total_seconds()) % 1800 == 0:
                    tz_offset = diff
            except ValueError:
                pass

        flight_mins = 0
        ground_mins = 0
        legs_out: List[dict] = []
        use_route_pairs = bool(route_pairs) and len(route_pairs) == len(raw_rows)

        for i, (dep_raw, arr_raw, ac_type, flight_no, route_cell, purpose, pz_text) in enumerate(raw_rows):
            dep_utc = dep_raw - tz_offset
            arr_utc = arr_raw - tz_offset
            dur = max(0, int((arr_utc - dep_utc).total_seconds() // 60))
            flight_mins += dur

            ground_before = 0
            if i > 0:
                prev_arr_utc = raw_rows[i - 1][1] - tz_offset
                stop = max(0, int((dep_utc - prev_arr_utc).total_seconds() // 60))
                ground_mins += stop
                ground_before = stop

            if route_cell:
                leg_route = cls._normalize_leg_route(route_cell)
            elif use_route_pairs:
                leg_route = route_pairs[i]
            else:
                leg_route = f"Участок {i + 1}"

            purpose_clean = purpose.upper()
            is_pass = cls._is_passenger_purpose(purpose_clean)

            legs_out.append({
                "num": i + 1,
                "ac_type": ac_type,
                "flight_no": flight_no,
                "route": leg_route,
                "dep": dep_utc.strftime("%Y-%m-%d %H:%M"),
                "arr": arr_utc.strftime("%Y-%m-%d %H:%M"),
                "duration_mins": dur,
                "ground_before_mins": ground_before,
                "purpose": purpose_clean,
                "is_passenger": is_pass,
                "pz": pz_text,
            })

        return flight_mins, ground_mins, legs_out, modal_comment

    async def enrich_single_event(self, event: dict, sem: Optional[asyncio.Semaphore] = None) -> dict:
        if event.get("plan_type") != 1:
            return event
        id_para = event.get("id_para") or event.get("plan_id")
        min_date = event.get("min_para_date_local") or ""
        if not id_para:
            return event

        payload = {
            "info": "1",
            "id_para": str(id_para),
            "min_para_date_local": str(min_date),
            "comment": "",
            "plan_type": "1",
        }
        route_pairs = self._build_route_leg_pairs(event.get("route") or "")

        async def _do_request():
            resp = await self.client.post(DETAILS_URL, data=payload)
            resp.raise_for_status()
            f_mins, g_mins, legs, modal_comment = self._parse_flight_details_html(
                resp.text,
                route_pairs=route_pairs,
                plan_start_utc=event.get("plan_start") or "",
            )
            if f_mins is not None:
                event["flight_minutes"] = f_mins
            if g_mins is not None:
                event["ground_minutes"] = g_mins
            if legs:
                event["legs"] = legs
            if modal_comment:
                base_c = (event.get("comment") or "").strip()
                if not base_c:
                    event["comment"] = modal_comment
                elif modal_comment.lower() not in base_c.lower():
                    event["comment"] = f"{base_c}; {modal_comment}"
            event["comment_parsed"] = True

        try:
            if sem is not None:
                async with sem:
                    await _do_request()
            else:
                await _do_request()
        except Exception as exc:
            logger.warning(
                "Не удалось загрузить детали рейса id_para=%s: %s", id_para, exc
            )
        return event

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

        raw_title = self._clean_text(raw.get("flight_no"))
        title = self.normalize_flight_code(raw_title) if plan_type == 1 else raw_title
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
            "legs": [],
            "comment_parsed": False,
        }

    _FLIGHT_HOMOGLYPHS = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")

    @classmethod
    def normalize_flight_code(cls, val: Optional[str]) -> str:
        if not val:
            return ""
        cleaned = re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()
        parts = re.split(r"(\s*/\s*|\s*,\s*|\s+)", cleaned)
        out = []
        for part in parts:
            if not part or re.fullmatch(r"[\s/,]+", part):
                out.append(part)
                continue
            cand = part.upper().translate(cls._FLIGHT_HOMOGLYPHS)
            if re.fullmatch(r"[A-Z0-9]{2}\d{2,5}[A-Z]?", cand) and re.search(r"\d", cand):
                out.append(cand)
            else:
                out.append(part)
        return "".join(out).strip()

    @staticmethod
    def _parse_briefing_dt(raw_str: str) -> Optional[str]:
        clean = re.sub(r"\s+", " ", (raw_str or "").replace("\xa0", " ")).strip()
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})(?::\d{2})?", clean)
        if m:
            y, mo, d, h, mi = m.groups()
            try:
                return datetime(int(y), int(mo), int(d), int(h), int(mi)).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                return None
        m2 = re.search(r"(\d{2})[.\-](\d{2})[.\-](\d{4})\s+(\d{2}):(\d{2})(?::\d{2})?", clean)
        if m2:
            d, mo, y, h, mi = m2.groups()
            try:
                return datetime(int(y), int(mo), int(d), int(h), int(mi)).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                return None
        return None

    @classmethod
    def parse_briefing_html(cls, page_html: str) -> Tuple[bool, List[dict]]:
        soup = BeautifulSoup(page_html, "html.parser")
        target_panel = None
        for panel in soup.find_all("div", class_="panel"):
            heading = panel.find("div", class_="panel-heading")
            if heading and "брифинг" in cls._clean_text(heading.get_text(" ", strip=True)).lower():
                target_panel = panel
                break

        table = target_panel.find("table") if target_panel else None
        panel_found = target_panel is not None

        if table is None:
            for cand in soup.find_all("table"):
                hdr = cand.find("thead") or cand.find("tr") or cand
                hdr_text = cls._clean_text(hdr.get_text(" ", strip=True)).lower()
                if "отправление" in hdr_text and "прибытие" in hdr_text:
                    table = cand
                    panel_found = True
                    break

        if not panel_found or table is None:
            return panel_found, []

        tbody = table.find("tbody") or table
        items: List[dict] = []
        seen = set()

        for tr in tbody.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 5:
                continue
            flight_no = cls.normalize_flight_code(tds[0].get_text(" ", strip=True))
            ac_type = cls._clean_text(tds[1].get_text(" ", strip=True))
            route = cls._clean_text(tds[2].get_text(" ", strip=True))
            dep = cls._parse_briefing_dt(tds[3].get_text(" ", strip=True))
            arr = cls._parse_briefing_dt(tds[4].get_text(" ", strip=True)) or ""

            if not flight_no or not dep:
                continue
            if arr and arr < dep:
                logger.warning("Брифинг: arr < dep для %s (%s / %s), arr сброшен", flight_no, dep, arr)
                arr = ""

            dedup_key = (flight_no, dep, arr)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            items.append({
                "flight_no": flight_no,
                "ac_type": ac_type,
                "route": route,
                "dep": dep,
                "arr": arr,
            })

        return True, items

    async def fetch_briefing(self) -> Tuple[bool, List[dict]]:
        try:
            if self._home_html:
                found, items = self.parse_briefing_html(self._home_html)
                if found:
                    return True, items

            resp = await self.client.get(f"{BASE_URL}/")
            resp.raise_for_status()
            if 'id="form_login"' in resp.text or 'name="username"' in resp.text:
                await self.login()
                if self._home_html:
                    return self.parse_briefing_html(self._home_html)
                return False, []

            self._home_html = resp.text
            return self.parse_briefing_html(resp.text)
        except Exception as exc:
            logger.warning("Не удалось загрузить таблицу «Брифинг»: %s", exc)
            return False, []

    async def fetch_two_months(self, base_date: Optional[date] = None) -> Dict[str, dict]:
        today = base_date or datetime.now(timezone.utc).date()
        first_curr = today.replace(day=1)

        if first_curr.month == 12:
            first_next = first_curr.replace(year=first_curr.year + 1, month=1)
        else:
            first_next = first_curr.replace(month=first_curr.month + 1)

        events: Dict[str, dict] = {}
        seen_bad_uids = set()
        for month_start in (first_curr, first_next):
            page_html = await self._fetch_month_html(month_start)
            asterisk_ids = self._extract_asterisk_ids(page_html)
            raw_items = self._extract_tablet_json(page_html)
            for raw in raw_items:
                norm = self._normalize_item(raw, asterisk_ids)
                if not self._parse_briefing_dt(norm["plan_start"]):
                    if norm["uid"] not in seen_bad_uids:
                        seen_bad_uids.add(norm["uid"])
                        logger.warning("Skip event without valid plan_start: uid=%s title=%s", norm["uid"], norm["title"])
                    continue
                events[norm["uid"]] = norm

        sem = asyncio.Semaphore(5)
        tasks = [
            self.enrich_single_event(ev, sem)
            for ev in events.values()
            if ev.get("plan_type") == 1
        ]
        if tasks:
            await asyncio.gather(*tasks)

        return events
```[cite: 26]

---

### 2. Полный готовый `bot.py`

```python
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

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DEFAULT_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
DEFAULT_LOGIN = os.getenv("SKYLC_LOGIN", "")
DEFAULT_PASSWORD = os.getenv("SKYLC_PASSWORD", "")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))
CHECK_TIMEOUT_SEC = 90
BORT_NOTIFY_HOURS = 12
BRIEFING_MATCH_HOURS = 18
DB_PATH = os.path.join(os.getenv("DATA_DIR", "."), "schedule.db")

BUTTONS_PER_PAGE = 8
MAX_HISTORY_PER_USER = 30

# Тексты кнопок нижней панели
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

# Блокировки на пользователя: исключают гонку между автопроверкой и кнопкой «Проверить сейчас»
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


def fmt_route_title(route_str: str) -> str:
    """Безопасно переводит маршрут из КАПСА в обычный регистр без словарей ИАТА."""
    raw = re.sub(r"\s+", " ", (route_str or "")).strip()
    if not raw:
        return ""
    return raw.title()


def fmt_button_route(ev: dict) -> str:
    """Компактный маршрут для inline-кнопки: A → B → A схлопывается в A ↔ B."""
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
    z_st, z_en = get_event_bounds_utc(ev)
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
        return initialized, {uid: json.loads(data) for uid, data in rows}


def save_user_snapshot(tg_user_id: int, events: Dict[str, dict]):
    with db_conn() as conn:
        conn.execute("DELETE FROM user_events WHERE tg_user_id = ?", (tg_user_id,))
        conn.executemany(
            "INSERT INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
            [(tg_user_id, uid, json.dumps(ev, ensure_ascii=False)) for uid, ev in events.items()],
        )
        conn.execute("UPDATE users SET initialized = 1 WHERE tg_user_id = ?", (tg_user_id,))


def save_single_user_event(tg_user_id: int, event: dict):
    with db_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_events (tg_user_id, uid, data_json) VALUES (?, ?, ?)",
            (tg_user_id, event["uid"], json.dumps(event, ensure_ascii=False)),
        )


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


def load_recent_removals(tg_user_id: int) -> Dict[str, dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with db_conn() as conn:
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
    with db_conn() as conn:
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


def _norm_space(val: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (val or "").replace("\xa0", " ")).strip()


def _norm_flight_key(val: Optional[str]) -> str:
    return re.sub(r"\s+", "", SkyLCParser.normalize_flight_code(val)).upper()


def _try_parse_dt(val: Optional[str]) -> Optional[datetime]:
    if not val or len(val) < 16:
        return None
    try:
        return parse_dt(val)
    except ValueError:
        return None


def _sanitize_events_map(events: Dict[str, dict], source: str) -> Dict[str, dict]:
    clean: Dict[str, dict] = {}
    bad_uids: List[str] = []
    for uid, ev in events.items():
        if _try_parse_dt(ev.get("plan_start")) is None:
            bad_uids.append(uid)
            continue
        clean[uid] = ev
    if bad_uids:
        logger.warning(
            "Skipping %d event(s) without valid plan_start (%s): %s",
            len(bad_uids), source, ", ".join(bad_uids[:5]),
        )
    return clean


def _get_raw_start(ev: dict) -> str:
    return ev.get("raw_plan_start") or ev.get("plan_start") or ""


def _get_raw_end(ev: dict) -> str:
    return ev.get("raw_plan_end") or ev.get("plan_end") or ""


def _get_raw_legs(ev: dict) -> List[dict]:
    if ev.get("raw_legs") is not None:
        return ev["raw_legs"]
    return ev.get("legs") or []


def _ensure_raw_fields(ev: dict) -> None:
    if "raw_plan_start" not in ev:
        ev["raw_plan_start"] = ev.get("plan_start") or ""
    if "raw_plan_end" not in ev:
        ev["raw_plan_end"] = ev.get("plan_end") or ""
    if "raw_legs" not in ev:
        ev["raw_legs"] = copy.deepcopy(ev.get("legs") or [])


def _recalc_event_from_legs(ev: dict, legs: List[dict]) -> None:
    flight_mins = 0
    ground_mins = 0
    has_conflict = False

    for i, leg in enumerate(legs):
        leg["num"] = i + 1
        dep_dt = _try_parse_dt(leg.get("dep"))
        arr_dt = _try_parse_dt(leg.get("arr"))
        if dep_dt and arr_dt:
            dur = max(0, int((arr_dt - dep_dt).total_seconds() // 60))
            leg["duration_mins"] = dur
            flight_mins += dur

        if i > 0:
            prev_dep = _try_parse_dt(legs[i - 1].get("dep"))
            prev_arr = _try_parse_dt(legs[i - 1].get("arr"))
            if dep_dt and prev_dep and dep_dt < prev_dep:
                has_conflict = True
            if dep_dt and prev_arr:
                stop_raw = int((dep_dt - prev_arr).total_seconds() // 60)
                if stop_raw < 0:
                    has_conflict = True
                stop = max(0, stop_raw)
                leg["ground_before_mins"] = stop
                ground_mins += stop
            else:
                leg["ground_before_mins"] = 0
        else:
            leg["ground_before_mins"] = 0

    ev["legs"] = legs
    if legs:
        valid_deps = [l["dep"] for l in legs if _try_parse_dt(l.get("dep"))]
        valid_arrs = [l["arr"] for l in legs if _try_parse_dt(l.get("arr"))]
        if valid_deps:
            ev["plan_start"] = min(valid_deps)
        if valid_arrs:
            ev["plan_end"] = max(valid_arrs)
        ev["flight_minutes"] = flight_mins
        ev["ground_minutes"] = ground_mins
    ev["briefing_conflict"] = has_conflict


def apply_briefing_overrides(
    old_events: Dict[str, dict],
    new_events: Dict[str, dict],
    briefing_items: List[dict],
    briefing_ok: bool,
) -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")

    for uid, new_ev in new_events.items():
        if new_ev.get("plan_type") != 1 or _try_parse_dt(new_ev.get("plan_start")) is None:
            continue
        _ensure_raw_fields(new_ev)
        old_ev = old_events.get(uid) or {}
        old_ovs = old_ev.get("briefing_overrides") or {}
        kept: Dict[str, dict] = {}
        raw_legs = new_ev["raw_legs"]

        if raw_legs:
            legs_by_key = {
                f"{_norm_flight_key(l.get('flight_no'))}|{l.get('dep') or ''}": l
                for l in raw_legs
            }
            for key, ov in old_ovs.items():
                if key in legs_by_key:
                    leg = legs_by_key[key]
                    if ov.get("raw_dep") == (leg.get("dep") or "") and ov.get("raw_arr") == (leg.get("arr") or ""):
                        kept[key] = dict(ov)
                elif key.startswith("EVENT|"):
                    ov_fno = _norm_flight_key(ov.get("flight_no"))
                    for l_key, leg in legs_by_key.items():
                        if _norm_flight_key(leg.get("flight_no")) == ov_fno and (leg.get("dep") or "") == ov.get("raw_dep"):
                            migrated = dict(ov)
                            migrated["raw_arr"] = leg.get("arr") or ""
                            migrated["pos"] = "leg"
                            if not migrated.get("arr"):
                                migrated["arr"] = leg.get("arr") or ""
                            kept[l_key] = migrated
                            break
        else:
            for key, ov in old_ovs.items():
                if (
                    key.startswith("EVENT|")
                    and ov.get("raw_dep") == new_ev["raw_plan_start"]
                    and ov.get("raw_arr") == new_ev["raw_plan_end"]
                ):
                    kept[key] = dict(ov)

        new_ev["briefing_overrides"] = kept

    if briefing_ok and briefing_items:
        candidates = []
        for uid, ev in new_events.items():
            if ev.get("plan_type") != 1 or _try_parse_dt(ev.get("raw_plan_start")) is None:
                continue
            raw_legs = ev["raw_legs"]
            if raw_legs:
                for leg in raw_legs:
                    fno = _norm_flight_key(leg.get("flight_no"))
                    r_dep = leg.get("dep") or ""
                    r_arr = leg.get("arr") or ""
                    r_dep_dt = _try_parse_dt(r_dep)
                    if fno and r_dep_dt:
                        candidates.append((ev, f"{fno}|{r_dep}", fno, r_dep, r_arr, r_dep_dt, "leg"))
            else:
                tokens = [
                    _norm_flight_key(t)
                    for t in re.split(r"[/,]", ev.get("title") or "")
                    if t.strip()
                ]
                r_dep = ev["raw_plan_start"]
                r_arr = ev["raw_plan_end"]
                r_dep_dt = _try_parse_dt(r_dep)
                if tokens and r_dep_dt:
                    pos = "only" if len(tokens) == 1 else "first"
                    candidates.append((ev, f"EVENT|{tokens[0]}|{r_dep}", tokens[0], r_dep, r_arr, r_dep_dt, pos))

        max_delta = BRIEFING_MATCH_HOURS * 3600
        for item in briefing_items:
            b_fno = _norm_flight_key(item.get("flight_no"))
            b_dep = item.get("dep") or ""
            b_arr = item.get("arr") or ""
            b_dep_dt = _try_parse_dt(b_dep)
            if not b_fno or not b_dep_dt:
                continue

            best = None
            best_rank = None
            for cand in candidates:
                ev, ov_key, c_fno, r_dep, r_arr, r_dep_dt, pos = cand
                if c_fno != b_fno:
                    continue
                diff_sec = (b_dep_dt - r_dep_dt).total_seconds()
                if abs(diff_sec) > max_delta:
                    continue
                rank = (abs(diff_sec), 0 if diff_sec >= 0 else 1)
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    best = (ev, ov_key, r_dep, r_arr, r_dep_dt, pos)

            if not best:
                continue

            ev, ov_key, r_dep, r_arr, r_dep_dt, pos = best
            target_arr = b_arr
            if not target_arr and pos in ("leg", "only"):
                r_arr_dt = _try_parse_dt(r_arr)
                if r_arr_dt:
                    target_arr = (r_arr_dt + (b_dep_dt - r_dep_dt)).strftime("%Y-%m-%d %H:%M")

            if pos == "first":
                matches_raw = (b_dep == r_dep)
            else:
                matches_raw = (b_dep == r_dep) and (not b_arr or target_arr == r_arr)

            if matches_raw:
                if ev["briefing_overrides"].pop(ov_key, None) is not None:
                    logger.info("Briefing override cleared uid=%s key=%s reason=matches_raw", ev["uid"], ov_key)
            else:
                prev_ov = ev["briefing_overrides"].get(ov_key)
                ev["briefing_overrides"][ov_key] = {
                    "flight_no": item["flight_no"],
                    "dep": b_dep,
                    "arr": target_arr,
                    "raw_dep": r_dep,
                    "raw_arr": r_arr,
                    "pos": pos,
                    "updated_at": now_iso,
                }
                if not prev_ov or prev_ov.get("dep") != b_dep or prev_ov.get("arr") != target_arr:
                    logger.info(
                        "Briefing override applied uid=%s flight=%s %s->%s (arr %s->%s)",
                        ev["uid"], item["flight_no"], r_dep, b_dep, r_arr, target_arr,
                    )

    for uid, ev in new_events.items():
        if ev.get("plan_type") != 1 or _try_parse_dt(ev.get("raw_plan_start")) is None:
            continue
        ev["plan_start"] = ev["raw_plan_start"]
        ev["plan_end"] = ev["raw_plan_end"]
        ev["briefing_conflict"] = False
        legs = copy.deepcopy(ev["raw_legs"])
        ovs = ev.get("briefing_overrides") or {}

        if ovs:
            if legs:
                for leg in legs:
                    l_key = f"{_norm_flight_key(leg.get('flight_no'))}|{leg.get('dep') or ''}"
                    ov = ovs.get(l_key)
                    if ov:
                        leg["dep"] = ov["dep"]
                        if ov.get("arr"):
                            leg["arr"] = ov["arr"]
                        leg["from_briefing"] = True
                _recalc_event_from_legs(ev, legs)
            else:
                for ov in ovs.values():
                    if ov.get("pos") == "only":
                        ev["plan_start"] = ov["dep"]
                        if ov.get("arr"):
                            ev["plan_end"] = ov["arr"]
                    elif ov.get("pos") == "first":
                        ev["plan_start"] = ov["dep"]
                        if ov.get("arr") and ov["arr"] > ev["plan_end"]:
                            ev["plan_end"] = ov["arr"]
                            ev["briefing_conflict"] = True
                ev["legs"] = legs
        else:
            ev["legs"] = legs


def _merge_missing_legs(old_events: Dict[str, dict], new_events: Dict[str, dict]) -> None:
    """Если AJAX для рейса временно не ответил, сохраняем прошлые леги, когда основные поля не менялись."""
    for uid, new_ev in new_events.items():
        if new_ev.get("plan_type") != 1 or new_ev.get("legs"):
            continue
        old_ev = old_events.get(uid)
        old_raw_legs = _get_raw_legs(old_ev) if old_ev else []
        if not old_ev or not old_raw_legs:
            continue
        if (
            _get_raw_start(old_ev) == _get_raw_start(new_ev)
            and _get_raw_end(old_ev) == _get_raw_end(new_ev)
            and _norm_space(old_ev.get("route")) == _norm_space(new_ev.get("route"))
        ):
            new_ev["legs"] = copy.deepcopy(old_raw_legs)
            new_ev["raw_legs"] = copy.deepcopy(old_raw_legs)
            if new_ev.get("flight_minutes") is None:
                new_ev["flight_minutes"] = old_ev.get("flight_minutes")
            if new_ev.get("ground_minutes") is None:
                new_ev["ground_minutes"] = old_ev.get("ground_minutes")


def _is_suspicious_empty_response(old_events: Dict[str, dict], new_events: Dict[str, dict]) -> bool:
    """Предохранитель от пустого или оборванного ответа SkyLC (защита от массовых ложных удалений)."""
    first_curr = datetime.now(timezone.utc).date().replace(day=1)
    first_curr_str = first_curr.strftime("%Y-%m-%d 00:00")

    def _count_active(ev_map: Dict[str, dict]) -> int:
        cnt = 0
        for ev in ev_map.values():
            p_end = ev.get("plan_end") or ev.get("plan_start") or ""
            if p_end >= first_curr_str:
                cnt += 1
        return cnt

    old_active = _count_active(old_events)
    new_active = _count_active(new_events)

    if old_active >= 4 and new_active == 0:
        return True
    if old_active >= 10 and new_active < int(old_active * 0.25):
        return True
    return False


# --- Форматирование diff (включая леги внутри командировок) ---
def fmt_date_short(dt: datetime) -> str:
    return f"{dt.day:02d} {MONTHS_RU[dt.month]} ({WEEKDAYS_RU[dt.weekday()]})"


def fmt_time_range(ev: dict) -> str:
    if not ev.get("plan_start"):
        return ""
    if is_zvh_event(ev):
        return "24ч (весь день, UTC)"
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"]) if ev.get("plan_end") else st
    dur = fmt_minutes(max(0, int((en - st).total_seconds() // 60)))

    if ev.get("plan_type") in (4, 14):
        return f"по {en.strftime('%d.%m.%Y')}"

    if st.date() == en.date():
        return f"{st.strftime('%H:%M')} — {en.strftime('%H:%M')} ({dur})"
    return f"{st.strftime('%H:%M')} — {en.strftime('%d.%m %H:%M')} ({dur})"


def fmt_time_range_compact(ev: dict) -> str:
    if not ev.get("plan_start"):
        return ""
    if is_zvh_event(ev):
        return "24ч (весь день)"
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"]) if ev.get("plan_end") else st
    dur = fmt_minutes(max(0, int((en - st).total_seconds() // 60)))

    if ev.get("plan_type") in (4, 14):
        return f"по {en.strftime('%d.%m.%Y')}"

    if st.date() == en.date():
        return f"{st.strftime('%H:%M')}–{en.strftime('%H:%M')} ({dur})"
    return f"{st.strftime('%H:%M')}–{en.strftime('%d.%m %H:%M')} ({dur})"


def _fmt_leg_span(dep_str: str, arr_str: str) -> str:
    dep_dt = parse_dt(dep_str)
    arr_dt = parse_dt(arr_str)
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
    """Сравнивает внутренние леги рейса/командировки поэлементно."""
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
        if ol.get("dep") != nl.get("dep") or ol.get("arr") != nl.get("arr"):
            shift_s = ""
            if ol.get("dep") and nl.get("dep"):
                shift_s = _format_shift_delta(parse_dt(ol["dep"]), parse_dt(nl["dep"]))
            leg_notes.append(
                f"время{shift_s}: <code>{_fmt_leg_span(ol['dep'], ol['arr'])}</code> → "
                f"<code>{_fmt_leg_span(nl['dep'], nl['arr'])}</code>"
            )
        if _norm_space(ol.get("route")) != _norm_space(nl.get("route")):
            leg_notes.append(f"маршрут: <s>{esc(ol.get('route') or '—')}</s> → <b>{esc(nl.get('route') or '—')}</b>")
        if _norm_flight_key(ol.get("flight_no")) != _norm_flight_key(nl.get("flight_no")):
            leg_notes.append(f"рейс: <s>{esc(ol.get('flight_no') or '—')}</s> → <b>{esc(nl.get('flight_no') or '—')}</b>")

        if "is_passenger" in ol and "is_passenger" in nl:
            if bool(ol.get("is_passenger")) != bool(nl.get("is_passenger")):
                old_p = "П (пасс.)" if ol.get("is_passenger") else (ol.get("purpose") or "Р")
                new_p = "П (пасс.)" if nl.get("is_passenger") else (nl.get("purpose") or "Р")
                leg_notes.append(f"цель: <s>{esc(old_p)}</s> → <b>{esc(new_p)}</b>")

        if leg_notes:
            f_tag = f" {esc(nl.get('flight_no'))}" if nl.get("flight_no") else ""
            b_tag = " [Брифинг]" if nl.get("from_briefing") and (ol.get("dep") != nl.get("dep") or ol.get("arr") != nl.get("arr")) else ""
            diffs.append(f"   🔹 <b>Лег {idx}{f_tag}{b_tag}</b> ({esc(nl.get('route') or '')}): " + "; ".join(leg_notes))

    return diffs


def _events_match_for_replacement(old_ev: dict, new_ev: dict) -> Optional[float]:
    old_st, old_en = get_event_bounds_utc(old_ev)
    new_st, new_en = get_event_bounds_utc(new_ev)

    same_date = old_st.date() == new_st.date()
    overlaps = old_st < new_en and new_st < old_en
    diff_sec = abs((new_st - old_st).total_seconds())
    close_in_time = diff_sec <= 12 * 3600

    if same_date or overlaps or close_in_time:
        return diff_sec
    return None


def compute_diff(
    tg_user_id: int, old_map: Dict[str, dict], new_map: Dict[str, dict]
) -> Tuple[List[str], List[date], bool]:
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    bort_window = timedelta(hours=BORT_NOTIFY_HOURS)
    records: List[Tuple[datetime, str]] = []
    affected_dates: List[date] = []
    has_non_bort_changes = False

    added_events: List[dict] = []
    removed_events: List[dict] = []

    for uid, new_ev in new_map.items():
        if uid not in old_map and new_ev.get("plan_start"):
            _, end_dt = get_event_bounds_utc(new_ev)
            if end_dt >= today_start:
                added_events.append(new_ev)

    for uid, old_ev in old_map.items():
        if uid not in new_map and old_ev.get("plan_start"):
            _, end_dt = get_event_bounds_utc(old_ev)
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
        st_dt = parse_dt(old_ev["plan_start"])
        has_non_bort_changes = True
        affected_dates.append(st_dt.date())
        block = (
            f"❌ <b>Удалено | {fmt_date_short(st_dt)}</b>\n"
            f"   🕒 <code>{fmt_time_range(old_ev)}</code>\n"
            f"   📍 {_event_label(old_ev)}"
        )
        records.append((st_dt, block))

    for new_ev in truly_added:
        st_dt = parse_dt(new_ev["plan_start"])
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

    save_recent_removals(tg_user_id, prev_removals, unmatched_removed)

    for uid, new_ev in new_map.items():
        if uid not in old_map or not new_ev.get("plan_start"):
            continue
        old_ev = old_map[uid]
        _, end_dt = get_event_bounds_utc(new_ev)
        if end_dt < today_start:
            continue

        diffs = []
        event_non_bort = False
        bort_changed = False
        raw_bort_changed = False
        star_changed = False

        old_st = parse_dt(old_ev["plan_start"])
        new_st = parse_dt(new_ev["plan_start"])
        within_bort_window = (timedelta(0) <= (new_st - now_utc) <= bort_window) or (timedelta(0) <= (old_st - now_utc) <= bort_window)
        both_zvh = is_zvh_event(old_ev) and is_zvh_event(new_ev)

        if both_zvh:
            old_z_st, old_z_en = get_event_bounds_utc(old_ev)
            new_z_st, new_z_en = get_event_bounds_utc(new_ev)
            time_changed = (old_z_st != new_z_st) or (old_z_en != new_z_en)
        else:
            time_changed = (
                old_ev["plan_start"] != new_ev["plan_start"]
                or old_ev["plan_end"] != new_ev["plan_end"]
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
                is_briefing_time = bool(new_ev.get("briefing_overrides")) and (
                    new_ev["plan_start"] != _get_raw_start(new_ev)
                    or new_ev["plan_end"] != _get_raw_end(new_ev)
                )
                src_tag = "UTC, Брифинг" if is_briefing_time else "UTC"
                shift_str = _format_shift_delta(old_st, new_st)
                diffs.append(
                    f"   🕒 Время ({src_tag}){shift_str}:\n"
                    f"      Было: <code>{fmt_time_range(old_ev)}</code>\n"
                    f"      Стало: <code>{fmt_time_range(new_ev)}</code>"
                )
                if new_ev.get("briefing_conflict"):
                    diffs.append("   ⚠️ Пересечение по времени со следующим легом (расчётная стоянка &lt; 0)!")

        if _norm_space(old_ev.get("route")) != _norm_space(new_ev.get("route")):
            event_non_bort = True
            diffs.append(
                f"   📍 Маршрут: <s>{esc(old_ev.get('route') or '—')}</s> → <b>{esc(new_ev.get('route') or '—')}</b>"
            )

        old_t = _norm_flight_key(old_ev.get("title")) if old_ev.get("plan_type") == 1 else _norm_space(old_ev.get("title"))
        new_t = _norm_flight_key(new_ev.get("title")) if new_ev.get("plan_type") == 1 else _norm_space(new_ev.get("title"))
        if old_t != new_t:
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

        # Если вместе со сменой борта появилась только звёздочка — картинку не пересылаем.
        # Если смена борта отфильтрована окном 12ч и других правок нет — звёздочку тоже не шлём.
        # Если звёздочка появилась одна (без замены борта) — считаем полноценным изменением.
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
    return [b for _, b in records], sorted(set(affected_dates)), has_non_bort_changes


# --- Экспорт расписания в календарь (.ics, RFC 5545, без напоминаний) ---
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
        [ev for ev in events.values() if ev.get("plan_start")],
        key=lambda x: x["plan_start"],
    )

    for ev in sorted_events:
        st, en = get_event_bounds_utc(ev)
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
            legs = sorted(ev.get("legs") or [], key=lambda l: l.get("dep", ""))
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
            for leg in legs:
                ld = parse_dt(leg["dep"])
                la = parse_dt(leg["arr"])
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
                    f"{uid_base}-leg{leg['num']}",
                    f"{tag}{f_no} {leg.get('route') or ''}",
                    f"DTSTART:{ld.strftime('%Y%m%dT%H%M00Z')}",
                    f"DTEND:{la.strftime('%Y%m%dT%H%M00Z')}",
                    l_desc,
                )
        else:
            legs = sorted(ev.get("legs") or [], key=lambda l: l.get("dep", ""))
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
            for leg in legs:
                ld = parse_dt(leg["dep"])
                la = parse_dt(leg["arr"])
                p_mark = " [П]" if leg.get("is_passenger") else ""
                f_no = f"{leg['flight_no']} " if leg.get("flight_no") else ""
                desc.append(f"Лег {leg['num']}: {f_no}{leg['route']} {ld.strftime('%H:%M')}-{la.strftime('%H:%M')} UTC{p_mark}")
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


# --- Клавиатуры и постраничные inline-кнопки рейсов ---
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
    if not flight_events:
        return None

    total_pages = max(1, math.ceil(len(flight_events) / BUTTONS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    slice_events = flight_events[page * BUTTONS_PER_PAGE : (page + 1) * BUTTONS_PER_PAGE]

    buttons = []
    for ev in slice_events:
        st = parse_dt(ev["plan_start"])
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
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"] or ev["plan_start"])
    total_dur = max(0, int((en - st).total_seconds() // 60))

    header_prefix = "Командировка · " if is_multiday_trip(ev) else ""
    route_full = fmt_route_title(ev.get("route") or "") or (ev.get("title") or "").strip()
    lines = [
        f"{header_prefix}{fmt_date_short(st)} · UTC",
        esc(route_full),
        f"Наряд: {fmt_time_range_compact(ev)}",
        "",
    ]

    legs = sorted(ev.get("legs") or [], key=lambda l: l.get("dep", ""))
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

            l_dep = parse_dt(leg["dep"])
            l_arr = parse_dt(leg["arr"])
            if l_dep.date() == l_arr.date():
                t_str = f"{l_dep.strftime('%H:%M')}–{l_arr.strftime('%H:%M')}"
            else:
                t_str = f"{l_dep.strftime('%d.%m %H:%M')}–{l_arr.strftime('%d.%m %H:%M')}"

            f_no = esc(leg["flight_no"]) if leg.get("flight_no") else f"Лег {leg['num']}"
            leg_route = esc(fmt_route_title(leg.get("route") or ""))
            pass_tag = " · Пасс. (П)" if leg.get("is_passenger") else ""
            dur_str = fmt_minutes(leg.get("duration_mins", 0))
            b_tag = " · Брифинг" if leg.get("from_briefing") else ""
            lines.append(f"{f_no} · {leg_route}{pass_tag}{b_tag}")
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
            async def _fetch_all():
                await parser.login()
                events_map = await parser.fetch_two_months()
                b_ok, b_items = await parser.fetch_briefing()
                return events_map, b_ok, b_items

            new_events, briefing_ok, briefing_items = await asyncio.wait_for(_fetch_all(), timeout=CHECK_TIMEOUT_SEC)
            logger.info("Briefing parsed user=%s found=%s items=%d", tg_id, briefing_ok, len(briefing_items))

            new_events = _sanitize_events_map(new_events, "skylc")
            initialized, old_events = load_user_snapshot(tg_id)
            old_events = _sanitize_events_map(old_events, "db")

            if not initialized:
                apply_briefing_overrides({}, new_events, briefing_items, briefing_ok)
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
            apply_briefing_overrides(old_events, new_events, briefing_items, briefing_ok)

            changes, affected_dates, has_non_bort_changes = compute_diff(tg_id, old_events, new_events)
            save_user_snapshot(tg_id, new_events)

            if changes:
                append_change_history(tg_id, changes)
                header_txt = "🔄 <b>Обнаружены изменения в плане:</b>" if has_non_bort_changes else ""
                await send_long_html(bot, tg_id, header_txt, changes)

                if has_non_bort_changes:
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

        except asyncio.TimeoutError:
            logger.warning(
                "Timeout checking schedule for user %s after %.2fs",
                tg_id, time.monotonic() - t0,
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
                await bot.send_message(tg_id, f"⚠️ Ошибка при запросе к SkyLC: <code>{esc(e)}</code>")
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
                await asyncio.wait_for(parser.login(), timeout=20)
                raw_ev = copy.deepcopy(ev)
                raw_ev["plan_start"] = _get_raw_start(ev)
                raw_ev["plan_end"] = _get_raw_end(ev)
                raw_ev = await asyncio.wait_for(parser.enrich_single_event(raw_ev), timeout=20)
                if raw_ev.get("legs"):
                    ev["raw_legs"] = copy.deepcopy(raw_ev["legs"])
                    ev["flight_minutes"] = raw_ev.get("flight_minutes")
                    ev["ground_minutes"] = raw_ev.get("ground_minutes")
                if raw_ev.get("comment"):
                    ev["comment"] = raw_ev["comment"]
                ev["comment_parsed"] = raw_ev.get("comment_parsed", ev.get("comment_parsed", False))
                apply_briefing_overrides({uid: ev}, {uid: ev}, [], False)
                save_single_user_event(user["tg_user_id"], ev)
            except Exception:
                logger.warning("Failed to refresh leg details uid=%s user=%s", uid, user["tg_user_id"])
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
            await asyncio.wait_for(parser.login(), timeout=25)
            events = await asyncio.wait_for(parser.fetch_two_months(), timeout=CHECK_TIMEOUT_SEC)
            b_ok, b_items = await asyncio.wait_for(parser.fetch_briefing(), timeout=15)
            events = _sanitize_events_map(events, "skylc")
            apply_briefing_overrides({}, events, b_items, b_ok)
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
        except asyncio.TimeoutError:
            await status_msg.edit_text("SkyLC не ответил вовремя (таймаут). Попробуйте снова позже.")
        except SkyLCAuthError:
            await status_msg.edit_text(
                f"❌ Не удалось войти: неверный логин или пароль от SkyLC.\n"
                f"Нажмите «{BTN_ACCOUNT}», чтобы попробовать снова."
            )
        except Exception as e:
            logger.exception("Registration error")
            await status_msg.edit_text(f"⚠️ Ошибка при подключении к SkyLC: <code>{esc(e)}</code>")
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
```[cite: 25]

Перезапусти бота и нажми **«Проверить сейчас»** — в логах появится строка `Briefing parsed user=... found=True items=...`.

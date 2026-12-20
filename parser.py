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

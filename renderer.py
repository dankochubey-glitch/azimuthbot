import os
import re
from datetime import datetime, date, timedelta, timezone
from io import BytesIO
from typing import Dict, List, Optional, Tuple
import httpx
from PIL import Image, ImageDraw, ImageFont

# Палитра Dark Aero
BG_COLOR = (13, 19, 33)              # Основной фон (#0D1321)
HEADER_BG = (24, 34, 54)             # Фон шапки (#182236)
CARD_FLIGHT = (26, 38, 60)           # Обычный рейс (#1A263C)
CARD_TRIP = (26, 35, 72)             # Командировка — полётный день (#1A2348)
CARD_TRIP_LAYOVER = (19, 27, 56)     # Командировка — эстафета / отдых (#131B38)
CARD_REST = (19, 42, 38)             # Выходной / отпуск (#132A26)
CARD_GROUND = (37, 30, 58)           # Наземная подготовка / КТС / ВЛЭК / ЗВХ (#251E3A)
CARD_RESERVE = (46, 39, 25)          # Резерв (#2E2719)
CARD_ARRIVAL_STRIP = (20, 31, 50)    # Компактная плашка прилёта с прошлого дня
PILL_DARK = (15, 23, 42)             # Тёмная плашка
DIVIDER_COLOR = (51, 65, 85)

TEXT_WHITE = (248, 250, 252)
TEXT_LIGHT = (203, 213, 225)
TEXT_MUTED = (148, 163, 184)
TEXT_DIM = (100, 116, 139)

CYAN = (56, 189, 248)                # Обычные рейсы
INDIGO = (129, 140, 248)             # Командировки (>= 24ч)
INDIGO_SOFT = (99, 102, 241)         # Эстафета внутри командировки
GREEN = (34, 197, 94)                # Выходные / Отпуск
PURPLE = (168, 85, 247)              # Наземная подготовка
AMBER = (245, 158, 11)               # Резерв / Пассажиром (П) / Замена борта
GREEN_SOFT = (134, 239, 172)         # Мягкий зелёный для примечаний
RED = (239, 68, 68)                  # Красная звёздочка *

WEEKDAYS_RU = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"]
MONTHS_SHORT_UP = [
    "", "ЯНВ", "ФЕВ", "МАР", "АПР", "МАЯ", "ИЮН",
    "ИЮЛ", "АВГ", "СЕН", "ОКТ", "НОЯ", "ДЕК"
]
MONTHS_GEN_UP = [
    "", "ЯНВАРЯ", "ФЕВРАЛЯ", "МАРТА", "АПРЕЛЯ", "МАЯ", "ИЮНЯ",
    "ИЮЛЯ", "АВГУСТА", "СЕНТЯБРЯ", "ОКТЯБРЯ", "НОЯБРЯ", "ДЕКАБРЯ"
]

FONT_URLS = {
    False: [
        "https://cdn.jsdelivr.net/npm/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans.ttf",
        "https://unpkg.com/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans.ttf",
    ],
    True: [
        "https://cdn.jsdelivr.net/npm/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans-Bold.ttf",
        "https://unpkg.com/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans-Bold.ttf",
    ],
}

_FONT_PATH_CACHE: Dict[bool, Optional[str]] = {}


def _resolve_font_path(bold: bool) -> Optional[str]:
    if bold in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[bold]

    filename = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    data_fonts_dir = os.path.join(os.getenv("DATA_DIR", "."), "fonts")
    local_candidates = [
        filename,
        os.path.join(data_fonts_dir, filename),
    ]

    if os.name == "nt":
        win_dir = os.environ.get("WINDIR", "C:\\Windows")
        win_files = ["segoeuib.ttf", "arialbd.ttf"] if bold else ["segoeui.ttf", "arial.ttf"]
        local_candidates.extend(os.path.join(win_dir, "Fonts", f) for f in win_files)
    else:
        local_candidates.extend([
            f"/usr/share/fonts/truetype/dejavu/{filename}",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ])

    for path in local_candidates:
        if os.path.exists(path) and os.path.getsize(path) > 10_000:
            _FONT_PATH_CACHE[bold] = path
            return path

    os.makedirs(data_fonts_dir, exist_ok=True)
    target_path = os.path.join(data_fonts_dir, filename)
    for url in FONT_URLS[bold]:
        try:
            resp = httpx.get(url, timeout=15.0, follow_redirects=True)
            if resp.status_code == 200 and len(resp.content) > 50_000:
                with open(target_path, "wb") as f:
                    f.write(resp.content)
                _FONT_PATH_CACHE[bold] = target_path
                return target_path
        except Exception:
            continue

    _FONT_PATH_CACHE[bold] = None
    return None


def load_font(bold: bool, size: int) -> ImageFont.ImageFont:
    path = _resolve_font_path(bold)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default(size=size)


def parse_dt(dt_str: str) -> datetime:
    return datetime.strptime(dt_str[:16], "%Y-%m-%d %H:%M")


def safe_parse_dt(dt_str: object) -> Optional[datetime]:
    if not dt_str:
        return None
    s = str(dt_str).strip().replace("T", " ")
    if len(s) < 16:
        return None
    try:
        return parse_dt(s[:16])
    except (ValueError, TypeError):
        return None


def has_valid_dt(dt_str: object) -> bool:
    return safe_parse_dt(dt_str) is not None


def _valid_legs(ev: dict) -> List[dict]:
    legs = ev.get("legs") or []
    out = [
        l for l in legs
        if isinstance(l, dict) and has_valid_dt(l.get("dep")) and has_valid_dt(l.get("arr"))
    ]
    out.sort(key=lambda l: str(l.get("dep") or ""))
    return out


def fmt_minutes(total_minutes: int) -> str:
    if total_minutes <= 0:
        return "0м"
    hours = total_minutes // 60
    mins = total_minutes % 60
    if hours > 0 and mins > 0:
        return f"{hours}ч {mins:02d}м"
    if hours > 0:
        return f"{hours}ч"
    return f"{mins}м"


def clean_crew_names(pilots_str: str, my_tab_no: str = "") -> str:
    if not pilots_str:
        return ""
    parts = [p.strip() for p in pilots_str.split(",") if p.strip()]
    others = []
    for p in parts:
        if my_tab_no and f"({my_tab_no})" in p:
            continue
        p_clean = re.sub(r"\s*\(\d+\)", "", p).strip()
        if p_clean:
            others.append(p_clean)
    return ", ".join(others)


def format_bort(bort_str: Optional[str]) -> str:
    if not bort_str:
        return "—"
    nums = re.findall(r"(?<!\d)\d{5}(?!\d)", str(bort_str))
    if not nums:
        return "—"
    out: List[str] = []
    for n in nums:
        if not out or out[-1] != n:
            out.append(n)
    return "→".join(out)


def is_zvh_event(ev: dict) -> bool:
    return ev.get("plan_type") == 3 and bool(
        re.search(r"\bзвх\b", ev.get("title") or "", re.IGNORECASE)
    )


def get_event_bounds_utc(ev: dict) -> Tuple[datetime, datetime]:
    st = safe_parse_dt(ev.get("plan_start"))
    if st is None:
        raise ValueError(f"Invalid plan_start for event {ev.get('uid')}")
    en = safe_parse_dt(ev.get("plan_end")) or st
    if is_zvh_event(ev):
        day_start = st.replace(hour=0, minute=0)
        end_ref = (en - timedelta(minutes=1)).date() if en > st else st.date()
        if end_ref < st.date():
            end_ref = st.date()
        day_end = datetime(end_ref.year, end_ref.month, end_ref.day) + timedelta(days=1)
        return day_start, day_end
    return st, en


def _get_item_raw_route(item: dict) -> str:
    ev = item["event"]
    kind = item["kind"]
    if kind == "trip_flight":
        return _chain_legs_route(item.get("day_legs") or []) or ev.get("route") or ev.get("title") or ""
    raw_route = ev.get("route") or ev.get("title") or ""
    if kind == "event" and ev.get("plan_type") == 3 and ev.get("title") and ev.get("route"):
        raw_route = f"{ev['title']} • {ev['route']}"
    return raw_route


def _wrap_route_lines(
    draw: ImageDraw.ImageDraw,
    raw_route: str,
    font: ImageFont.ImageFont,
    first_max_w: float,
    next_max_w: float,
) -> List[str]:
    result: List[str] = []
    segments = [r.strip() for r in raw_route.split("//") if r.strip()]
    for seg in segments:
        cur_max = first_max_w if not result else next_max_w
        if draw.textlength(seg, font=font) <= cur_max:
            result.append(seg)
            continue
        tokens = [t.strip() for t in re.split(r"\s*→\s*", seg) if t.strip()]
        if len(tokens) < 2:
            result.append(seg)
            continue
        cur = tokens[0]
        for tok in tokens[1:]:
            cand = f"{cur} → {tok}"
            if draw.textlength(cand, font=font) <= cur_max:
                cur = cand
            else:
                result.append(cur + " →")
                cur = tok
                cur_max = next_max_w
        result.append(cur)
    return result


def is_multiday_trip(ev: dict) -> bool:
    if ev.get("plan_type") != 1:
        return False
    st = safe_parse_dt(ev.get("plan_start"))
    en = safe_parse_dt(ev.get("plan_end"))
    if st is None or en is None:
        return False
    dur_mins = max(0, int((en - st).total_seconds() // 60))
    return dur_mins >= 24 * 60


def get_trip_dates(ev: dict) -> List[date]:
    st = safe_parse_dt(ev.get("plan_start"))
    if st is None:
        return []
    en = safe_parse_dt(ev.get("plan_end")) or st
    if not is_multiday_trip(ev):
        return [st.date()]

    end_date = en.date()
    if en > st and en.hour == 0 and en.minute == 0:
        end_date = (en - timedelta(minutes=1)).date()

    days: List[date] = []
    curr = st.date()
    while curr <= end_date:
        days.append(curr)
        curr += timedelta(days=1)
    return days


def _split_leg_points(route_str: str) -> Tuple[str, str]:
    parts = [p.strip() for p in re.split(r"\s*→\s*", route_str or "") if p.strip()]
    if len(parts) >= 2:
        return parts[0], parts[-1]
    if len(parts) == 1:
        return parts[0], parts[0]
    return "", ""


def _chain_legs_route(legs: List[dict]) -> str:
    if not legs:
        return ""
    segments: List[List[str]] = []
    for leg in legs:
        dep_ap, arr_ap = _split_leg_points(leg.get("route") or "")
        if not dep_ap:
            continue
        if segments and segments[-1][-1] == dep_ap:
            segments[-1].append(arr_ap)
        else:
            segments.append([dep_ap, arr_ap] if arr_ap != dep_ap else [dep_ap])
    if not segments:
        return ""
    return " // ".join(" → ".join(seg) for seg in segments)


def _compute_day_legs_metrics(day_legs: List[dict]) -> Tuple[int, int]:
    flight_mins = 0
    ground_mins = 0
    prev_arr: Optional[datetime] = None
    for leg in day_legs:
        dep_dt = safe_parse_dt(leg.get("dep"))
        arr_dt = safe_parse_dt(leg.get("arr"))
        if dep_dt is None or arr_dt is None:
            continue
        flight_mins += max(0, int((arr_dt - dep_dt).total_seconds() // 60))
        if prev_arr is not None:
            ground_mins += max(0, int((dep_dt - prev_arr).total_seconds() // 60))
        prev_arr = arr_dt
    return flight_mins, ground_mins


def _infer_layover_info(ev: dict, target_date: date) -> Tuple[str, Optional[int], str]:
    legs = _valid_legs(ev)
    if not legs:
        return "", None, ""

    prev_leg = None
    next_leg = None
    for leg in legs:
        dep_dt = safe_parse_dt(leg.get("dep"))
        if dep_dt is None:
            continue
        dep_d = dep_dt.date()
        if dep_d < target_date:
            prev_leg = leg
        elif dep_d > target_date and next_leg is None:
            next_leg = leg
            break

    city = ""
    layover_mins = None
    layover_span = ""
    if prev_leg:
        _, city = _split_leg_points(prev_leg.get("route") or "")
        if next_leg:
            p_arr = safe_parse_dt(prev_leg.get("arr"))
            n_dep = safe_parse_dt(next_leg.get("dep"))
            if p_arr and n_dep:
                layover_mins = max(0, int((n_dep - p_arr).total_seconds() // 60))
                layover_span = f"{p_arr.strftime('%d.%m %H:%M')} — {n_dep.strftime('%d.%m %H:%M')}"
    return city, layover_mins, layover_span


def _passenger_flag(legs: List[dict]) -> Optional[str]:
    if not legs:
        return None
    pass_count = sum(1 for l in legs if l.get("is_passenger"))
    if pass_count == 0:
        return None
    if pass_count == len(legs):
        return "ПАСС. (П)"
    return "+ ПАСС. (П)"


def format_comment_note(comment: str) -> Tuple[str, bool]:
    c = (comment or "").strip()
    if not c:
        return "", False
    low = c.lower()
    is_weekly_rest = "еженедельн" in low and "отдых" in low
    if is_weekly_rest and "42" not in c:
        return f"{c} (план: 42ч)", True
    return c, is_weekly_rest


def compute_rest_between_events(all_events: Dict[str, dict]) -> Dict[str, int]:
    work_events: List[Tuple[datetime, datetime, str]] = []
    for ev in all_events.values():
        if not has_valid_dt(ev.get("plan_start")) or not has_valid_dt(ev.get("plan_end")):
            continue
        if ev.get("plan_type") in (4, 14):
            continue
        st, en = get_event_bounds_utc(ev)
        work_events.append((st, en, ev["uid"]))

    work_events.sort(key=lambda x: x[0])
    rest_after: Dict[str, int] = {}

    for i in range(len(work_events) - 1):
        _, curr_end, curr_uid = work_events[i]
        next_start, _, _ = work_events[i + 1]
        diff_mins = int((next_start - curr_end).total_seconds() // 60)
        if diff_mins > 0:
            rest_after[curr_uid] = diff_mins

    return rest_after


def get_period_clickable_events(
    all_events: Dict[str, dict], start_date: date, end_date: date
) -> List[dict]:
    result: List[dict] = []
    seen = set()
    sorted_events = sorted(
        [ev for ev in all_events.values() if has_valid_dt(ev.get("plan_start")) and ev.get("plan_type") == 1],
        key=lambda x: x["plan_start"],
    )
    for ev in sorted_events:
        trip_days = get_trip_dates(ev)
        if any(start_date <= d <= end_date for d in trip_days):
            if ev["uid"] not in seen:
                seen.add(ev["uid"])
                result.append(ev)
    return result


def build_day_groups(all_events: Dict[str, dict], start_date: date, end_date: date) -> List[dict]:
    rest_after_map = compute_rest_between_events(all_events)
    sorted_events = sorted(
        [ev for ev in all_events.values() if has_valid_dt(ev.get("plan_start"))],
        key=lambda x: x["plan_start"],
    )

    trip_days_map: Dict[str, List[date]] = {}
    for ev in sorted_events:
        if is_multiday_trip(ev):
            trip_days_map[ev["uid"]] = get_trip_dates(ev)

    groups: List[dict] = []
    curr = start_date
    while curr <= end_date:
        items: List[dict] = []
        arrivals_today: List[dict] = []
        covering_vacation = None

        for ev in sorted_events:
            st, en = get_event_bounds_utc(ev)
            ptype = ev.get("plan_type", 1)

            if ptype in (4, 14):
                end_vac_date = (en - timedelta(minutes=1)).date() if en > st else en.date()
                if st.date() <= curr <= end_vac_date:
                    covering_vacation = ev
                continue

            if ev["uid"] in trip_days_map:
                t_days = trip_days_map[ev["uid"]]
                if curr in t_days:
                    day_idx = t_days.index(curr) + 1
                    total_days = len(t_days)
                    all_legs = _valid_legs(ev)
                    day_legs = [l for l in all_legs if safe_parse_dt(l.get("dep")).date() == curr]

                    sort_key = day_legs[0]["dep"] if day_legs else (
                        ev["plan_start"] if day_idx == 1 else f"{curr.isoformat()} 00:00"
                    )

                    if day_legs:
                        block_start = parse_dt(day_legs[0]["dep"])
                        block_end = parse_dt(day_legs[-1]["arr"])
                        items.append({
                            "kind": "trip_flight",
                            "event": ev,
                            "trip_day": day_idx,
                            "trip_total": total_days,
                            "day_legs": day_legs,
                            "block_start": block_start,
                            "block_end": block_end,
                            "sort_key": sort_key,
                            "rest_after_mins": rest_after_map.get(ev["uid"]) if day_idx == total_days else None,
                        })
                    elif all_legs:
                        city, layover_mins, layover_span = _infer_layover_info(ev, curr)
                        items.append({
                            "kind": "trip_layover",
                            "event": ev,
                            "trip_day": day_idx,
                            "trip_total": total_days,
                            "layover_city": city,
                            "layover_mins": layover_mins,
                            "layover_span": layover_span,
                            "sort_key": sort_key,
                            "rest_after_mins": rest_after_map.get(ev["uid"]) if day_idx == total_days else None,
                        })
                    else:
                        items.append({
                            "kind": "trip_fallback",
                            "event": ev,
                            "trip_day": day_idx,
                            "trip_total": total_days,
                            "sort_key": sort_key,
                            "rest_after_mins": rest_after_map.get(ev["uid"]) if day_idx == total_days else None,
                        })
            else:
                if st.date() == curr:
                    items.append({
                        "kind": "event",
                        "event": ev,
                        "trip_day": 1,
                        "trip_total": 1,
                        "day_legs": _valid_legs(ev),
                        "block_start": st,
                        "block_end": en,
                        "sort_key": st.strftime("%Y-%m-%d %H:%M"),
                        "rest_after_mins": rest_after_map.get(ev["uid"]),
                    })
                elif st.date() < curr <= en.date() and not (en.hour == 0 and en.minute == 0 and en.date() == curr):
                    arrivals_today.append(ev)

        items.sort(key=lambda x: x["sort_key"])

        for i in range(len(items) - 1):
            curr_it = items[i]
            next_it = items[i + 1]
            c_end = curr_it.get("block_end") or get_event_bounds_utc(curr_it["event"])[1]
            n_start = next_it.get("block_start") or get_event_bounds_utc(next_it["event"])[0]
            gap = int((n_start - c_end).total_seconds() // 60)
            curr_it["rest_after_mins"] = gap if gap > 0 else None

        if items:
            strip_items = []
            for arr_ev in arrivals_today:
                _, arr_end = get_event_bounds_utc(arr_ev)
                first_start = items[0].get("block_start") or get_event_bounds_utc(items[0]["event"])[0]
                gap_mins = int((first_start - arr_end).total_seconds() // 60)
                if arr_end <= first_start:
                    strip_items.append({
                        "kind": "arrival_strip",
                        "event": arr_ev,
                        "arr_dt": arr_end,
                        "rest_after_mins": gap_mins if gap_mins > 0 else None,
                    })

            groups.append({
                "date": curr,
                "kind": "multi" if (len(items) + len(strip_items)) > 1 else "single",
                "items": strip_items + items,
            })
        elif covering_vacation:
            groups.append({
                "date": curr,
                "kind": "vacation",
                "items": [{"kind": "vacation", "event": covering_vacation}],
            })
        else:
            last_arr_dt = (
                safe_parse_dt(arrivals_today[-1].get("plan_end"))
                or safe_parse_dt(arrivals_today[-1].get("plan_start"))
                if arrivals_today
                else None
            )
            groups.append({
                "date": curr,
                "kind": "rest",
                "items": [{
                    "kind": "rest",
                    "post_flight": bool(arrivals_today),
                    "arr_dt": last_arr_dt,
                }],
            })

        curr += timedelta(days=1)

    return groups


def _truncate_to_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: float) -> str:
    if not text or max_w <= 20:
        return ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    out = text
    while len(out) > 1 and draw.textlength(out + "…", font=font) > max_w:
        out = out[:-1]
    return out.rstrip(" ,•·") + "…"


def _calc_item_height(
    item: dict,
    measure_draw: Optional[ImageDraw.ImageDraw] = None,
    f_route: Optional[ImageFont.ImageFont] = None,
    f_pill: Optional[ImageFont.ImageFont] = None,
    avail_w: float = 720,
) -> int:
    kind = item["kind"]
    if kind in ("rest", "vacation"):
        return 88
    if kind == "arrival_strip":
        return 54
    ev = item["event"]
    is_trip = kind in ("trip_flight", "trip_layover", "trip_fallback")
    trip_day = item.get("trip_day", 1)
    note_txt, _ = format_comment_note(ev.get("comment", ""))
    show_note = bool(note_txt) and (not is_trip or trip_day == 1)
    note_h = 26 if show_note else 0

    if is_zvh_event(ev):
        return 88 + (28 if show_note else 0)
    if kind == "trip_layover":
        return 126 + note_h

    raw_route = _get_item_raw_route(item)
    if measure_draw is not None and f_route is not None and f_pill is not None:
        show_bort = kind in ("event", "trip_flight", "trip_fallback") and ev.get("plan_type") == 1
        bort_res = (
            int(measure_draw.textlength(format_bort(ev.get("bort")), font=f_pill)) + 34
            if show_bort
            else 0
        )
        route_lines = _wrap_route_lines(measure_draw, raw_route, f_route, avail_w - bort_res, avail_w)
    else:
        route_lines = [r.strip() for r in raw_route.split("//") if r.strip()]

    extra_h = max(0, len(route_lines) - 1) * 26
    return 142 + extra_h + note_h


def _get_item_palette(item: dict) -> Tuple[Tuple[int, int, int], Tuple[int, int, int]]:
    kind = item["kind"]
    if kind in ("rest", "vacation"):
        return CARD_REST, GREEN
    if kind == "arrival_strip":
        return CARD_ARRIVAL_STRIP, CYAN
    if kind == "trip_layover":
        return CARD_TRIP_LAYOVER, INDIGO_SOFT
    if kind in ("trip_flight", "trip_fallback"):
        return CARD_TRIP, INDIGO
    ptype = item["event"].get("plan_type", 1)
    if ptype == 3:
        return CARD_GROUND, PURPLE
    if ptype == 5:
        return CARD_RESERVE, AMBER
    return CARD_FLIGHT, CYAN


def _render_single_page(groups: List[dict], title: str, subtitle: str, page_label: str = "") -> bytes:
    width = 960
    margin_x = 32
    header_h = 132
    footer_h = 46
    group_gap = 14
    sub_gap = 4

    left_col_w = 132
    sep_x = margin_x + left_col_w
    content_x = sep_x + 22
    right_x = width - margin_x - 22
    avail_w = right_x - content_x

    f_title = load_font(True, 28)
    f_sub = load_font(False, 15)
    f_wd_pill = load_font(True, 14)
    f_pill = load_font(True, 15)
    f_rest_pill = load_font(True, 15)
    f_date = load_font(True, 20)
    f_time = load_font(True, 26)
    f_trip_head = load_font(True, 22)
    f_route = load_font(True, 19)
    f_meta = load_font(False, 16)
    f_note = load_font(False, 15)
    f_strip = load_font(False, 15)
    f_rest_title = load_font(True, 19)
    f_rest_sub = load_font(False, 14)

    measure_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    group_heights: List[Tuple[int, List[int]]] = []
    for grp in groups:
        i_heights = [_calc_item_height(it, measure_draw, f_route, f_pill, avail_w) for it in grp["items"]]
        total_gh = sum(i_heights) + sub_gap * max(0, len(i_heights) - 1)
        group_heights.append((total_gh, i_heights))

    total_height = header_h + sum(gh for gh, _ in group_heights) + group_gap * max(0, len(groups) - 1) + footer_h + 20
    img = Image.new("RGB", (width, total_height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    # Шапка
    draw.rounded_rectangle([margin_x, 20, width - margin_x, header_h - 12], radius=16, fill=HEADER_BG)
    full_title = f"{title} {page_label}".strip()
    draw.text((width // 2, 52), full_title, font=f_title, fill=TEXT_WHITE, anchor="mm")
    draw.text((width // 2, 92), subtitle, font=f_sub, fill=TEXT_MUTED, anchor="mm")

    y = header_h + 4

    for grp, (gh, i_heights) in zip(groups, group_heights):
        d: date = grp["date"]
        items = grp["items"]

        primary_item = next((it for it in items if it["kind"] != "arrival_strip"), items[0])
        group_bg, group_accent = _get_item_palette(primary_item)

        draw.rounded_rectangle([margin_x, y, width - margin_x, y + gh], radius=14, fill=group_bg)
        draw.rounded_rectangle([margin_x, y, margin_x + 8, y + gh], radius=4, fill=group_accent)

        date_str = f"{d.day:02d} {MONTHS_SHORT_UP[d.month]}"
        wd_str = WEEKDAYS_RU[d.weekday()]
        draw.text((margin_x + 68, y + gh // 2 - 15), date_str, font=f_date, fill=TEXT_WHITE, anchor="mm")

        badge_w, badge_h = 56, 26
        bx = margin_x + 68 - badge_w // 2
        by = y + gh // 2 + 5
        draw.rounded_rectangle([bx, by, bx + badge_w, by + badge_h], radius=7, fill=group_accent)
        draw.text((bx + badge_w // 2, by + badge_h // 2), wd_str, font=f_wd_pill, fill=BG_COLOR, anchor="mm")

        draw.line([(sep_x, y + 12), (sep_x, y + gh - 12)], fill=DIVIDER_COLOR, width=1)

        iy = y
        for idx, (item, ch) in enumerate(zip(items, i_heights)):
            kind = item["kind"]
            card_bg, accent = _get_item_palette(item)

            if len(items) > 1:
                r_top_right = 14 if idx == 0 else 6
                r_bot_right = 14 if idx == len(items) - 1 else 6
                draw.rectangle([sep_x + 2, iy, width - margin_x - 10, iy + ch], fill=card_bg)
                draw.rounded_rectangle([sep_x + 2, iy, width - margin_x, iy + ch], radius=min(r_top_right, r_bot_right), fill=card_bg)
                if idx > 0:
                    draw.line([(sep_x + 12, iy - sub_gap // 2), (width - margin_x - 14, iy - sub_gap // 2)], fill=DIVIDER_COLOR, width=1)
                if accent != group_accent:
                    draw.rounded_rectangle([sep_x + 6, iy + 10, sep_x + 11, iy + ch - 10], radius=2, fill=accent)

            if kind in ("rest", "vacation"):
                dot_y = iy + ch // 2
                if kind == "vacation":
                    draw.ellipse([content_x, dot_y - 7, content_x + 14, dot_y + 7], fill=GREEN)
                    label = (item["event"].get("title") or "ОТПУСК").upper()
                    draw.text((content_x + 24, dot_y), label, font=f_rest_title, fill=GREEN, anchor="lm")
                elif item.get("post_flight"):
                    label = "ВЫХОДНОЙ / ПОСЛЕПОЛЁТНЫЙ ОТДЫХ"
                    if item.get("arr_dt"):
                        draw.ellipse([content_x, dot_y - 17, content_x + 14, dot_y - 3], fill=GREEN)
                        draw.text((content_x + 24, dot_y - 10), label, font=f_rest_title, fill=GREEN, anchor="lm")
                        arr_note = f"Завершение рейса в {item['arr_dt'].strftime('%H:%M')} UTC"
                        draw.text((content_x + 24, dot_y + 15), arr_note, font=f_rest_sub, fill=TEXT_MUTED, anchor="lm")
                    else:
                        draw.ellipse([content_x, dot_y - 7, content_x + 14, dot_y + 7], fill=GREEN)
                        draw.text((content_x + 24, dot_y), label, font=f_rest_title, fill=GREEN, anchor="lm")
                else:
                    draw.ellipse([content_x, dot_y - 7, content_x + 14, dot_y + 7], fill=GREEN)
                    draw.text((content_x + 24, dot_y), "ВЫХОДНОЙ", font=f_rest_title, fill=GREEN, anchor="lm")

            elif kind == "arrival_strip":
                ev = item["event"]
                arr_dt: datetime = item["arr_dt"]
                st_orig = parse_dt(ev["plan_start"])
                rest_mins = item.get("rest_after_mins")
                right_edge = right_x
                cy = iy + ch // 2
                if rest_mins is not None:
                    rest_text = f"До след.: {fmt_minutes(rest_mins)}"
                    rw = int(draw.textlength(rest_text, font=f_rest_pill)) + 22
                    rx = right_x - rw
                    draw.rounded_rectangle([rx, cy - 14, right_x, cy + 14], radius=7, fill=PILL_DARK)
                    draw.text((rx + rw // 2, cy), rest_text, font=f_rest_pill, fill=CYAN, anchor="mm")
                    right_edge = rx - 14

                route_txt = (ev.get("route") or ev.get("title") or "").replace(" // ", " / ")
                strip_txt = f"Прилёт с {st_orig.strftime('%d.%m')} в {arr_dt.strftime('%H:%M')} UTC  •  {route_txt}"
                strip_txt = _truncate_to_width(draw, strip_txt, f_strip, right_edge - content_x)
                draw.text((content_x, cy), strip_txt, font=f_strip, fill=TEXT_LIGHT, anchor="lm")

            elif kind == "trip_layover":
                ev = item["event"]
                trip_day = item["trip_day"]
                trip_total = item["trip_total"]
                city = item.get("layover_city") or ""
                lay_mins = item.get("layover_mins")
                lay_span = item.get("layover_span") or ""
                st = parse_dt(ev["plan_start"])
                en = parse_dt(ev["plan_end"] or ev["plan_start"])

                head_text = f"КОМАНДИРОВКА • ДЕНЬ {trip_day}/{trip_total}"
                time_y = iy + 20
                draw.text((content_x, time_y), head_text, font=f_trip_head, fill=TEXT_WHITE, anchor="lt")
                tb = draw.textbbox((content_x, time_y), head_text, font=f_trip_head, anchor="lt")
                tcy = (tb[1] + tb[3]) // 2

                note_txt, is_weekly_rest = format_comment_note(ev.get("comment", ""))
                show_note = bool(note_txt) and trip_day == 1
                pill_h = 28
                cursor_x = int(tb[2] + 14)
                if lay_mins:
                    badge_lbl = f"Эстафета {fmt_minutes(lay_mins)}"
                    bw = int(draw.textlength(badge_lbl, font=f_pill)) + 20
                    if cursor_x + bw <= right_x:
                        draw.rounded_rectangle([cursor_x, tcy - pill_h // 2, cursor_x + bw, tcy + pill_h // 2], radius=8, fill=PILL_DARK)
                        draw.text((cursor_x + bw // 2, tcy), badge_lbl, font=f_pill, fill=INDIGO, anchor="mm")
                        cursor_x += bw + 8

                if is_weekly_rest and show_note:
                    wrest_lbl = "42ч отдых"
                    ww = int(draw.textlength(wrest_lbl, font=f_pill)) + 18
                    if cursor_x + ww <= right_x:
                        draw.rounded_rectangle([cursor_x, tcy - pill_h // 2, cursor_x + ww, tcy + pill_h // 2], radius=8, fill=PILL_DARK)
                        draw.text((cursor_x + ww // 2, tcy), wrest_lbl, font=f_pill, fill=GREEN, anchor="mm")

                route_label = f"ЭСТАФЕТА / ОТДЫХ  •  {city}" if city else "ЭСТАФЕТА / ОТДЫХ В КОМАНДИРОВКЕ"
                route_label = _truncate_to_width(draw, route_label, f_route, right_x - content_x)
                draw.text((content_x, iy + 58), route_label, font=f_route, fill=TEXT_LIGHT, anchor="lt")

                if show_note:
                    note_line = _truncate_to_width(draw, f"Прим.: {note_txt}", f_note, right_x - content_x)
                    draw.text((content_x, iy + 90), note_line, font=f_note, fill=GREEN_SOFT if is_weekly_rest else TEXT_LIGHT, anchor="lt")

                meta_parts = []
                if lay_span:
                    meta_parts.append(f"Отдых: {lay_span}")
                else:
                    meta_parts.append(f"Наряд: {st.strftime('%d.%m %H:%M')} — {en.strftime('%d.%m %H:%M')}")
                crew = clean_crew_names(ev.get("pilots", ""), ev.get("tab_no", ""))
                if crew:
                    meta_parts.append(f"Экипаж: {crew}")

                meta_txt = _truncate_to_width(
                    draw, "  •  ".join(meta_parts), f_meta, right_x - content_x
                )
                draw.text((content_x, iy + ch - 31), meta_txt, font=f_meta, fill=TEXT_MUTED, anchor="lt")

            elif is_zvh_event(item["event"]):
                ev = item["event"]
                zvh_title = f"{ev['title']} • {ev['route']}" if (ev.get("title") and ev.get("route")) else (ev.get("title") or "ЗВХ")
                note_txt, is_weekly_rest = format_comment_note(ev.get("comment", ""))
                show_note = bool(note_txt)
                show_star = bool(ev.get("has_asterisk"))
                star_txt = "! *"
                star_w = (int(draw.textlength(star_txt, font=f_pill)) + 16) if show_star else 0

                title_y = (iy + 32) if (show_note or show_star) else (iy + ch // 2)
                rest_mins = item.get("rest_after_mins")
                right_limit = right_x
                if rest_mins is not None:
                    rest_text = f"До след.: {fmt_minutes(rest_mins)}"
                    rw = int(draw.textlength(rest_text, font=f_rest_pill)) + 24
                    rx = right_x - rw
                    draw.rounded_rectangle([rx, title_y - 14, right_x, title_y + 14], radius=8, fill=PILL_DARK)
                    draw.text((rx + rw // 2, title_y), rest_text, font=f_rest_pill, fill=CYAN, anchor="mm")
                    right_limit = rx - 10

                pill_w = int(draw.textlength("24ч", font=f_pill)) + 20
                title_max_w = right_limit - content_x - pill_w - 14
                zvh_fit = _truncate_to_width(draw, zvh_title, f_trip_head, title_max_w)
                draw.text((content_x, title_y), zvh_fit, font=f_trip_head, fill=TEXT_WHITE, anchor="lm")
                tb = draw.textbbox((content_x, title_y), zvh_fit, font=f_trip_head, anchor="lm")

                px = int(tb[2] + 14)
                draw.rounded_rectangle([px, title_y - 13, px + pill_w, title_y + 13], radius=8, fill=PILL_DARK)
                draw.text((px + pill_w // 2, title_y), "24ч", font=f_pill, fill=PURPLE, anchor="mm")

                if show_note:
                    note_max_w = right_x - content_x - ((star_w + 14) if star_w else 0)
                    note_line = _truncate_to_width(draw, f"Прим.: {note_txt}", f_note, note_max_w)
                    draw.text((content_x, iy + 64), note_line, font=f_note, fill=GREEN_SOFT if is_weekly_rest else TEXT_LIGHT, anchor="lt")

                if show_star:
                    draw.rounded_rectangle([right_x - star_w, iy + ch - 37, right_x, iy + ch - 11], radius=6, fill=RED)
                    draw.text((right_x - star_w // 2, iy + ch - 24), star_txt, font=f_pill, fill=TEXT_WHITE, anchor="mm")

            else:
                ev = item["event"]
                is_trip_card = kind in ("trip_flight", "trip_fallback")
                trip_day = item.get("trip_day", 1)
                trip_total = item.get("trip_total", 1)
                day_legs = item.get("day_legs") or []

                st_full = parse_dt(ev["plan_start"])
                en_full = parse_dt(ev["plan_end"] or ev["plan_start"])

                if kind == "trip_flight" and day_legs:
                    st_show = parse_dt(day_legs[0]["dep"])
                    en_show = parse_dt(day_legs[-1]["arr"])
                    dur_mins = max(0, int((en_show - st_show).total_seconds() // 60))
                    head_text = f"{st_show.strftime('%H:%M')} — {en_show.strftime('%H:%M' if st_show.date() == en_show.date() else '%d.%m %H:%M')}"
                    head_font = f_time
                    raw_route = _chain_legs_route(day_legs) or ev.get("route") or ev.get("title") or ""
                    f_mins, g_mins = _compute_day_legs_metrics(day_legs)
                    pass_badge = _passenger_flag(day_legs)
                elif kind == "trip_fallback" and trip_day > 1:
                    dur_mins = max(0, int((en_full - st_full).total_seconds() // 60))
                    head_text = f"КОМАНДИРОВКА • ДЕНЬ {trip_day}/{trip_total}"
                    head_font = f_trip_head
                    raw_route = ev.get("route") or ev.get("title") or ""
                    f_mins = ev.get("flight_minutes")
                    g_mins = ev.get("ground_minutes")
                    pass_badge = _passenger_flag(ev.get("legs") or [])
                else:
                    dur_mins = max(0, int((en_full - st_full).total_seconds() // 60))
                    head_text = f"{st_full.strftime('%H:%M')} — {en_full.strftime('%H:%M' if st_full.date() == en_full.date() else '%d.%m %H:%M')}"
                    head_font = f_time
                    raw_route = _get_item_raw_route(item)
                    f_mins = ev.get("flight_minutes")
                    g_mins = ev.get("ground_minutes")
                    pass_badge = _passenger_flag(ev.get("legs") or [])

                time_y = iy + 20 if head_font == f_time else iy + 22
                draw.text((content_x, time_y), head_text, font=head_font, fill=TEXT_WHITE, anchor="lt")
                tb = draw.textbbox((content_x, time_y), head_text, font=head_font, anchor="lt")
                tcy = (tb[1] + tb[3]) // 2

                rest_mins = item.get("rest_after_mins")
                right_pill_left = right_x
                pill_h = 30
                dur_y = tcy - pill_h // 2
                if rest_mins is not None:
                    rest_text = f"До след.: {fmt_minutes(rest_mins)}"
                    rw = int(draw.textlength(rest_text, font=f_rest_pill)) + 24
                    rx = right_x - rw
                    draw.rounded_rectangle([rx, dur_y, right_x, dur_y + pill_h], radius=8, fill=PILL_DARK)
                    draw.text((rx + rw // 2, tcy), rest_text, font=f_rest_pill, fill=CYAN, anchor="mm")
                    right_pill_left = rx - 10

                cursor_x = int(tb[2] + 14)
                dur_label = fmt_minutes(dur_mins)
                dur_w = int(draw.textlength(dur_label, font=f_pill)) + 22
                if cursor_x + dur_w <= right_pill_left:
                    draw.rounded_rectangle([cursor_x, dur_y, cursor_x + dur_w, dur_y + pill_h], radius=8, fill=accent)
                    draw.text((cursor_x + dur_w // 2, tcy), dur_label, font=f_pill, fill=BG_COLOR, anchor="mm")
                    cursor_x += dur_w + 8

                if kind == "trip_flight" or (kind == "trip_fallback" and trip_day == 1):
                    day_tag = f"Команд. {trip_day}/{trip_total}"
                    tw = int(draw.textlength(day_tag, font=f_pill)) + 20
                    if cursor_x + tw <= right_pill_left:
                        draw.rounded_rectangle([cursor_x, dur_y, cursor_x + tw, dur_y + pill_h], radius=8, fill=PILL_DARK)
                        draw.text((cursor_x + tw // 2, tcy), day_tag, font=f_pill, fill=INDIGO, anchor="mm")
                        cursor_x += tw + 8

                note_txt, is_weekly_rest = format_comment_note(ev.get("comment", ""))
                show_note = bool(note_txt) and (not is_trip_card or trip_day == 1)

                if pass_badge:
                    pw = int(draw.textlength(pass_badge, font=f_pill)) + 18
                    if cursor_x + pw <= right_pill_left:
                        draw.rounded_rectangle([cursor_x, dur_y, cursor_x + pw, dur_y + pill_h], radius=8, fill=AMBER)
                        draw.text((cursor_x + pw // 2, tcy), pass_badge, font=f_pill, fill=BG_COLOR, anchor="mm")
                        cursor_x += pw + 8

                if is_weekly_rest and show_note:
                    wrest_lbl = "42ч отдых"
                    ww = int(draw.textlength(wrest_lbl, font=f_pill)) + 18
                    if cursor_x + ww <= right_pill_left:
                        draw.rounded_rectangle([cursor_x, dur_y, cursor_x + ww, dur_y + pill_h], radius=8, fill=PILL_DARK)
                        draw.text((cursor_x + ww // 2, tcy), wrest_lbl, font=f_pill, fill=GREEN, anchor="mm")

                # Маршрут с переносом и бейджем бортового номера справа
                show_bort = ev.get("plan_type") == 1
                bort_txt = format_bort(ev.get("bort")) if show_bort else ""
                bort_w = (int(draw.textlength(bort_txt, font=f_pill)) + 20) if show_bort else 0
                bort_reserved = (bort_w + 14) if show_bort else 0

                first_max_w = right_x - content_x - bort_reserved
                next_max_w = right_x - content_x
                route_lines = _wrap_route_lines(draw, raw_route, f_route, first_max_w, next_max_w)

                ry = iy + 64
                if show_bort:
                    bort_color = AMBER if "→" in bort_txt else (TEXT_DIM if bort_txt == "—" else TEXT_LIGHT)
                    bort_x = right_x - bort_w
                    bcy = ry + 9
                    draw.rounded_rectangle([bort_x, bcy - 13, right_x, bcy + 13], radius=7, fill=PILL_DARK)
                    draw.text((bort_x + bort_w // 2, bcy), bort_txt, font=f_pill, fill=bort_color, anchor="mm")

                for l_idx, rline in enumerate(route_lines):
                    line_max_w = first_max_w if l_idx == 0 else next_max_w
                    rline_fit = _truncate_to_width(draw, rline, f_route, line_max_w)
                    draw.text((content_x, ry), rline_fit, font=f_route, fill=TEXT_WHITE, anchor="lt")
                    ry += 26

                if show_note:
                    note_line = _truncate_to_width(draw, f"Прим.: {note_txt}", f_note, right_x - content_x)
                    draw.text((content_x, ry + 6), note_line, font=f_note, fill=GREEN_SOFT if is_weekly_rest else TEXT_LIGHT, anchor="lt")

                bottom_parts = []
                if kind == "trip_flight" and day_legs:
                    fn_list = [l["flight_no"] for l in day_legs if l.get("flight_no")]
                    if fn_list:
                        bottom_parts.append("/".join(fn_list))
                elif kind == "trip_fallback" and trip_day > 1:
                    bottom_parts.append(f"{st_full.strftime('%d.%m %H:%M')}–{en_full.strftime('%d.%m %H:%M')}")

                if f_mins:
                    bottom_parts.append(f"Полётное: {fmt_minutes(f_mins)}")
                elif not is_trip_card:
                    bottom_parts.append(f"Наряд: {fmt_minutes(dur_mins)}")

                if g_mins:
                    bottom_parts.append(f"Стоянка: {fmt_minutes(g_mins)}")

                crew = clean_crew_names(ev.get("pilots", ""), ev.get("tab_no", ""))
                if crew:
                    bottom_parts.append(f"Экипаж: {crew}")

                show_star = bool(ev.get("has_asterisk")) and not is_trip_card
                star_txt = "! *"
                star_w = (int(draw.textlength(star_txt, font=f_pill)) + 16) if show_star else 0
                star_reserved = (star_w + 14) if star_w else 0

                sep_str = " • " if (kind == "trip_fallback" and trip_day > 1) else "  •  "
                meta_line = _truncate_to_width(
                    draw, sep_str.join(bottom_parts), f_meta, right_x - content_x - star_reserved
                )
                draw.text((content_x, iy + ch - 33), meta_line, font=f_meta, fill=TEXT_WHITE, anchor="lt")

                if show_star:
                    draw.rounded_rectangle(
                        [right_x - star_w, iy + ch - 37, right_x, iy + ch - 11],
                        radius=6,
                        fill=RED,
                    )
                    draw.text((right_x - star_w // 2, iy + ch - 24), star_txt, font=f_pill, fill=TEXT_WHITE, anchor="mm")

            iy += ch + sub_gap

        y += gh + group_gap

    # Подвал
    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M")
    footer_text = f"Обновлено: {now_str} UTC  •  Время UTC  •  SkyLC Monitor"
    draw.text((width // 2, total_height - 22), footer_text, font=f_sub, fill=TEXT_DIM, anchor="mm")

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_schedule_images(
    all_events: Dict[str, dict],
    start_date: date,
    end_date: date,
    title: str,
    days_per_page: int = 8,
) -> List[bytes]:
    """Генерирует одну или несколько PNG-картинок (делит строго по целым дням, по days_per_page дней)."""
    groups = build_day_groups(all_events, start_date, end_date)
    subtitle = (
        f"{start_date.day:02d} {MONTHS_GEN_UP[start_date.month]} — "
        f"{end_date.day:02d} {MONTHS_GEN_UP[end_date.month]} {end_date.year}  •  UTC"
    )

    if len(groups) <= days_per_page:
        return [_render_single_page(groups, title, subtitle)]

    pages: List[bytes] = []
    chunks = [groups[i : i + days_per_page] for i in range(0, len(groups), days_per_page)]
    for idx, chunk in enumerate(chunks, start=1):
        pages.append(_render_single_page(chunk, title, subtitle, page_label=f"({idx}/{len(chunks)})"))
    return pages

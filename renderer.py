import os
import re
from datetime import datetime, date, timedelta, timezone
from io import BytesIO
from typing import Dict, List, Optional
import httpx
from PIL import Image, ImageDraw, ImageFont

# Палитра Dark Aero
BG_COLOR = (13, 19, 33)            # Основной фон (#0D1321)
HEADER_BG = (24, 34, 54)           # Фон шапки (#182236)
CARD_FLIGHT = (26, 38, 60)         # Карточка обычного рейса (#1A263C)
CARD_TRIP = (26, 33, 68)           # Карточка многодневной командировки (#1A2144)
CARD_REST = (19, 42, 38)           # Карточка выходного/отпуска (#132A26)
CARD_GROUND = (37, 30, 58)         # Карточка наземки/КТС/ВЛЭК (#251E3A)
CARD_RESERVE = (46, 39, 25)        # Карточка резерва (#2E2719)
PILL_DARK = (15, 23, 42)           # Темная плашка

TEXT_WHITE = (248, 250, 252)
TEXT_MUTED = (148, 163, 184)
TEXT_DIM = (100, 116, 139)

CYAN = (56, 189, 248)              # Обычные рейсы
INDIGO = (129, 140, 248)           # Командировки (>= 24ч)
GREEN = (34, 197, 94)              # Выходные / Отпуск
PURPLE = (168, 85, 247)            # Наземная подготовка
AMBER = (245, 158, 11)             # Резерв / Внимание
RED = (239, 68, 68)                # Красная звёздочка *

MULTI_DAY_THRESHOLD_MINS = 24 * 60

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
        if not my_tab_no and "Кочубей" in p_clean:
            continue
        if p_clean:
            others.append(p_clean)
    return ", ".join(others)


def is_multi_day_trip(ev: dict) -> bool:
    if ev.get("plan_type") != 1 or not ev.get("plan_start") or not ev.get("plan_end"):
        return False
    st = parse_dt(ev["plan_start"])
    en = parse_dt(ev["plan_end"])
    dur_mins = int((en - st).total_seconds() // 60)
    end_trip_date = (en - timedelta(minutes=1)).date() if en > st else en.date()
    return dur_mins >= MULTI_DAY_THRESHOLD_MINS and end_trip_date > st.date()


def compute_rest_between_events(all_events: Dict[str, dict]) -> Dict[str, int]:
    """Считает точный интервал (в минутах) от окончания каждого рабочего события до начала следующего."""
    work_events = []
    for ev in all_events.values():
        if not ev.get("plan_start") or not ev.get("plan_end"):
            continue
        if ev.get("plan_type") in (4, 14):
            continue
        work_events.append(ev)

    work_events.sort(key=lambda x: x["plan_start"])
    rest_after: Dict[str, int] = {}

    for i in range(len(work_events) - 1):
        curr_ev = work_events[i]
        next_ev = work_events[i + 1]
        curr_end = parse_dt(curr_ev["plan_end"])
        next_start = parse_dt(next_ev["plan_start"])
        diff_mins = int((next_start - curr_end).total_seconds() // 60)
        if diff_mins > 0:
            rest_after[curr_ev["uid"]] = diff_mins

    return rest_after


def build_day_slots(all_events: Dict[str, dict], start_date: date, end_date: date) -> List[dict]:
    """Формирует список дней от start_date до end_date с выделением многодневных командировок."""
    rest_after_map = compute_rest_between_events(all_events)
    sorted_events = sorted(
        [ev for ev in all_events.values() if ev.get("plan_start")],
        key=lambda x: x["plan_start"],
    )

    slots: List[dict] = []
    curr = start_date
    while curr <= end_date:
        day_slots: List[dict] = []
        covering_vacation = None
        post_flight_rest = False

        for ev in sorted_events:
            st = parse_dt(ev["plan_start"])
            en = parse_dt(ev["plan_end"] or ev["plan_start"])
            ptype = ev.get("plan_type", 1)

            if ptype in (4, 14):
                end_vac_date = (en - timedelta(minutes=1)).date() if en > st else en.date()
                if st.date() <= curr <= end_vac_date:
                    covering_vacation = ev
            elif is_multi_day_trip(ev):
                end_trip_date = (en - timedelta(minutes=1)).date() if en > st else en.date()
                if st.date() <= curr <= end_trip_date:
                    total_days = (end_trip_date - st.date()).days + 1
                    full_days = max(0, (end_trip_date - st.date()).days - 1)
                    day_idx = (curr - st.date()).days + 1
                    if curr == st.date():
                        trip_role = "trip_start"
                        rest_val = None
                    elif curr == end_trip_date:
                        trip_role = "trip_end"
                        rest_val = rest_after_map.get(ev["uid"])
                    else:
                        trip_role = "trip_mid"
                        rest_val = None

                    day_slots.append({
                        "date": curr,
                        "kind": trip_role,
                        "event": ev,
                        "rest_after_mins": rest_val,
                        "trip_day_idx": day_idx,
                        "trip_total_days": total_days,
                        "trip_full_days": full_days,
                    })
            else:
                if st.date() == curr:
                    day_slots.append({
                        "date": curr,
                        "kind": "event",
                        "event": ev,
                        "rest_after_mins": rest_after_map.get(ev["uid"]),
                    })
                elif st.date() < curr <= en.date():
                    post_flight_rest = True

        if day_slots:
            slots.extend(day_slots)
        elif covering_vacation:
            slots.append({
                "date": curr,
                "kind": "vacation",
                "event": covering_vacation,
                "rest_after_mins": None,
            })
        else:
            slots.append({
                "date": curr,
                "kind": "rest",
                "post_flight": post_flight_rest,
                "event": None,
                "rest_after_mins": None,
            })

        curr += timedelta(days=1)

    return slots


def _render_single_page(slots: List[dict], title: str, subtitle: str, page_label: str = "") -> bytes:
    width = 960
    margin_x = 32
    header_h = 132
    footer_h = 46
    card_gap = 14

    card_heights = []
    for slot in slots:
        if slot["kind"] in ("rest", "vacation"):
            card_heights.append(88)
        else:
            ev = slot["event"]
            route_lines = [r.strip() for r in (ev.get("route") or ev.get("title") or "").split("//") if r.strip()]
            extra_h = max(0, len(route_lines) - 1) * 28
            card_heights.append(142 + extra_h)

    total_height = header_h + sum(card_heights) + card_gap * max(0, len(slots) - 1) + footer_h + 20
    img = Image.new("RGB", (width, total_height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = load_font(True, 28)
    f_sub = load_font(False, 15)
    f_wd_pill = load_font(True, 14)
    f_pill = load_font(True, 16)
    f_rest_pill = load_font(True, 16)
    f_date = load_font(True, 20)
    f_time = load_font(True, 28)
    f_trip_head = load_font(True, 23)
    f_route = load_font(True, 19)
    f_meta = load_font(False, 17)
    f_rest_title = load_font(True, 19)

    # Шапка
    draw.rounded_rectangle([margin_x, 20, width - margin_x, header_h - 12], radius=16, fill=HEADER_BG)
    full_title = f"{title} {page_label}".strip()
    draw.text((width // 2, 52), full_title, font=f_title, fill=TEXT_WHITE, anchor="mm")
    draw.text((width // 2, 92), subtitle, font=f_sub, fill=TEXT_MUTED, anchor="mm")

    y = header_h + 4
    for slot, ch in zip(slots, card_heights):
        d: date = slot["date"]
        kind = slot["kind"]
        ev: Optional[dict] = slot["event"]

        if kind in ("rest", "vacation"):
            card_bg = CARD_REST
            accent = GREEN
        elif kind in ("trip_start", "trip_mid", "trip_end"):
            card_bg = CARD_TRIP
            accent = INDIGO
        else:
            ptype = ev.get("plan_type", 1)
            if ptype == 3:
                card_bg = CARD_GROUND
                accent = PURPLE
            elif ptype == 5:
                card_bg = CARD_RESERVE
                accent = AMBER
            else:
                card_bg = CARD_FLIGHT
                accent = CYAN

        draw.rounded_rectangle([margin_x, y, width - margin_x, y + ch], radius=14, fill=card_bg)
        draw.rounded_rectangle([margin_x, y, margin_x + 8, y + ch], radius=4, fill=accent)

        # Левая колонка: Дата + плашка дня недели
        date_str = f"{d.day:02d} {MONTHS_SHORT_UP[d.month]}"
        wd_str = WEEKDAYS_RU[d.weekday()]
        draw.text((margin_x + 68, y + ch // 2 - 16), date_str, font=f_date, fill=TEXT_WHITE, anchor="mm")

        badge_w, badge_h = 56, 26
        bx = margin_x + 68 - badge_w // 2
        by = y + ch // 2 + 4
        draw.rounded_rectangle([bx, by, bx + badge_w, by + badge_h], radius=7, fill=accent)
        draw.text((bx + badge_w // 2, by + badge_h // 2), wd_str, font=f_wd_pill, fill=BG_COLOR, anchor="mm")

        sep_x = margin_x + 132
        draw.line([(sep_x, y + 14), (sep_x, y + ch - 14)], fill=(51, 65, 85), width=1)

        content_x = sep_x + 22
        right_x = width - margin_x - 22

        if kind in ("rest", "vacation"):
            dot_y = y + ch // 2
            draw.ellipse([content_x, dot_y - 7, content_x + 14, dot_y + 7], fill=GREEN)
            if kind == "vacation":
                label = (ev.get("title") or "ОТПУСК").upper()
            elif slot.get("post_flight"):
                label = "ВЫХОДНОЙ / ПОСЛЕПОЛЁТНЫЙ ОТДЫХ"
            else:
                label = "ВЫХОДНОЙ"
            draw.text((content_x + 24, dot_y), label, font=f_rest_title, fill=GREEN, anchor="lm")
        else:
            st = parse_dt(ev["plan_start"])
            en = parse_dt(ev["plan_end"] or ev["plan_start"])
            dur_mins = max(0, int((en - st).total_seconds() // 60))
            pill_h = 32

            if kind in ("trip_start", "trip_mid", "trip_end"):
                day_idx = slot["trip_day_idx"]
                total_days = slot["trip_total_days"]
                full_days = slot["trip_full_days"]

                if kind == "trip_start":
                    head_str = f"{st.strftime('%H:%M')} — {en.strftime('%d.%m %H:%M')}"
                    head_font = f_time
                    dur_label = fmt_minutes(dur_mins)
                elif kind == "trip_mid":
                    head_str = "КОМАНДИРОВКА • ПОЛНЫЙ ДЕНЬ"
                    head_font = f_trip_head
                    dur_label = f"День {day_idx}/{total_days}"
                else:
                    head_str = f"КОМАНДИРОВКА • ДО {en.strftime('%H:%M')}"
                    head_font = f_trip_head
                    dur_label = f"День {day_idx}/{total_days}"

                time_y = y + 20 if head_font == f_time else y + 23
                draw.text((content_x, time_y), head_str, font=head_font, fill=TEXT_WHITE, anchor="lt")
                head_bbox = draw.textbbox((content_x, time_y), head_str, font=head_font, anchor="lt")
                head_center_y = (head_bbox[1] + head_bbox[3]) // 2

                dur_w = int(draw.textlength(dur_label, font=f_pill)) + 24
                dur_x = int(head_bbox[2] + 16)
                dur_y = head_center_y - pill_h // 2
                draw.rounded_rectangle([dur_x, dur_y, dur_x + dur_w, dur_y + pill_h], radius=8, fill=INDIGO)
                draw.text((dur_x + dur_w // 2, head_center_y), dur_label, font=f_pill, fill=BG_COLOR, anchor="mm")

                if kind == "trip_start":
                    if full_days > 0:
                        right_badge = f"День 1/{total_days} • {full_days} полн. дн."
                    else:
                        right_badge = f"Командировка • День 1/{total_days}"
                    rw = int(draw.textlength(right_badge, font=f_rest_pill)) + 24
                    rx = right_x - rw
                    draw.rounded_rectangle([rx, dur_y, right_x, dur_y + pill_h], radius=8, fill=PILL_DARK)
                    draw.text((rx + rw // 2, head_center_y), right_badge, font=f_rest_pill, fill=INDIGO, anchor="mm")
                elif kind == "trip_end":
                    rest_mins = slot.get("rest_after_mins")
                    if rest_mins is not None:
                        rest_text = f"До след.: {fmt_minutes(rest_mins)}"
                        rw = int(draw.textlength(rest_text, font=f_rest_pill)) + 26
                        rx = right_x - rw
                        draw.rounded_rectangle([rx, dur_y, right_x, dur_y + pill_h], radius=8, fill=PILL_DARK)
                        draw.text((rx + rw // 2, head_center_y), rest_text, font=f_rest_pill, fill=CYAN, anchor="mm")
            else:
                if st.date() == en.date():
                    time_str = f"{st.strftime('%H:%M')} — {en.strftime('%H:%M')}"
                else:
                    time_str = f"{st.strftime('%H:%M')} — {en.strftime('%d.%m %H:%M')}"

                time_y = y + 20
                draw.text((content_x, time_y), time_str, font=f_time, fill=TEXT_WHITE, anchor="lt")
                time_bbox = draw.textbbox((content_x, time_y), time_str, font=f_time, anchor="lt")
                time_center_y = (time_bbox[1] + time_bbox[3]) // 2

                dur_label = fmt_minutes(dur_mins)
                dur_w = int(draw.textlength(dur_label, font=f_pill)) + 24
                dur_x = int(time_bbox[2] + 16)
                dur_y = time_center_y - pill_h // 2
                draw.rounded_rectangle([dur_x, dur_y, dur_x + dur_w, dur_y + pill_h], radius=8, fill=accent)
                draw.text((dur_x + dur_w // 2, time_center_y), dur_label, font=f_pill, fill=BG_COLOR, anchor="mm")

                rest_mins = slot.get("rest_after_mins")
                if rest_mins is not None:
                    rest_text = f"До след.: {fmt_minutes(rest_mins)}"
                    rw = int(draw.textlength(rest_text, font=f_rest_pill)) + 26
                    rx = right_x - rw
                    draw.rounded_rectangle([rx, dur_y, right_x, dur_y + pill_h], radius=8, fill=PILL_DARK)
                    draw.text((rx + rw // 2, time_center_y), rest_text, font=f_rest_pill, fill=CYAN, anchor="mm")

            # Маршрут или название подготовки
            raw_route = ev.get("route") or ev.get("title") or ""
            if ev.get("plan_type") == 3 and ev.get("title") and ev.get("route"):
                raw_route = f"{ev['title']} • {ev['route']}"

            route_lines = [r.strip() for r in raw_route.split("//") if r.strip()]
            ry = y + 66
            for line in route_lines:
                draw.text((content_x, ry), line, font=f_route, fill=TEXT_WHITE, anchor="lt")
                ry += 28

            # Нижняя строка
            bottom_parts = []
            if kind in ("trip_mid", "trip_end"):
                bottom_parts.append(f"Весь наряд: {fmt_minutes(dur_mins)}")

            if ev.get("flight_minutes"):
                bottom_parts.append(f"Полётное: {fmt_minutes(ev['flight_minutes'])}")
            elif kind not in ("trip_mid", "trip_end"):
                bottom_parts.append(f"Наряд: {fmt_minutes(dur_mins)}")

            if ev.get("ground_minutes"):
                bottom_parts.append(f"Стоянка: {fmt_minutes(ev['ground_minutes'])}")

            crew = clean_crew_names(ev.get("pilots", ""), ev.get("tab_no", ""))
            if crew:
                if len(crew) > 28:
                    crew = crew[:27] + "…"
                bottom_parts.append(f"Экипаж: {crew}")
            elif ev.get("comment"):
                bottom_parts.append(ev["comment"][:34])

            meta_line = "  •  ".join(bottom_parts)
            draw.text((content_x, y + ch - 34), meta_line, font=f_meta, fill=TEXT_WHITE, anchor="lt")

            if ev.get("has_asterisk"):
                star_txt = "! *"
                sw = int(draw.textlength(star_txt, font=f_pill)) + 16
                draw.rounded_rectangle(
                    [right_x - sw, y + ch - 38, right_x, y + ch - 12],
                    radius=6,
                    fill=RED,
                )
                draw.text((right_x - sw // 2, y + ch - 25), star_txt, font=f_pill, fill=TEXT_WHITE, anchor="mm")

        y += ch + card_gap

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
    """Генерирует одну или несколько PNG-картинок (если период длинный, режет по 8 дней)."""
    slots = build_day_slots(all_events, start_date, end_date)
    subtitle = (
        f"{start_date.day:02d} {MONTHS_GEN_UP[start_date.month]} — "
        f"{end_date.day:02d} {MONTHS_GEN_UP[end_date.month]} {end_date.year}  •  UTC"
    )

    if len(slots) <= days_per_page:
        return [_render_single_page(slots, title, subtitle)]

    pages: List[bytes] = []
    chunks = [slots[i : i + days_per_page] for i in range(0, len(slots), days_per_page)]
    for idx, chunk in enumerate(chunks, start=1):
        pages.append(_render_single_page(chunk, title, subtitle, page_label=f"({idx}/{len(chunks)})"))
    return pages

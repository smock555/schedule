import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

OUT_JSON = Path("widget_8g.json")
STATE_FILE = Path("state.json")
DUMP_FILE = Path("nikasoft_dump.json")

PAGE_URL = "https://raspisanie.nikasoft.ru/66310116.html"
FALLBACK_JS = "https://raspisanie.nikasoft.ru/static/public/66310116_20261224133404.js"
CLASS_ID = "051"   # 8 Ж
PERIOD_ID = "10"
MSK = timezone(timedelta(hours=3))

WEEKDAY_RU = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"]


def make_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=3, backoff_factor=1.5, status_forcelist=[429, 500, 502, 503, 504])
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0",
        "Referer": "https://raspisanie.nikasoft.ru/",
    })
    return s


def to_min(hhmm: str) -> int:
    h, m = map(int, hhmm.strip().split(":")[:2])
    return h * 60 + m


def short_teacher(full_name: str) -> str:
    parts = [p.strip() for p in full_name.split(",") if p.strip()]
    out = []
    for p in parts:
        tokens = p.split()
        if len(tokens) >= 3:
            out.append(f"{tokens[0]} {tokens[1][0]}.{tokens[2][0]}.")
        else:
            out.append(p)
    return ", ".join(out)


def pick_names(mapping: dict, val) -> str:
    if val is None:
        return "—"
    if isinstance(val, list):
        parts = [pick_names(mapping, x) for x in val]
        return ", ".join(dict.fromkeys(p for p in parts if p and p != "—")) or "—"
    return str(mapping.get(str(val), val)).strip()


def split_slot(slot_key: str) -> tuple[int, str]:
    digits = "".join(ch for ch in str(slot_key) if ch.isdigit())
    if len(digits) >= 3:
        return int(digits[:-2]), str(int(digits[-2:]))
    return 1, str(int(digits)) if digits else str(slot_key)


def build_base_day(cs_class: dict, weekday_py: int) -> dict[str, dict]:
    if not isinstance(cs_class, dict):
        return {}
    grouped: dict[int, dict[str, dict]] = {}
    for k, v in cs_class.items():
        if isinstance(v, dict):
            day_num, lesson_num = split_slot(k)
            grouped.setdefault(day_num, {})[lesson_num] = v
    for cand in (weekday_py + 1, weekday_py):
        if cand in grouped:
            return grouped[cand]
    return {}


def fetch_schedule_data(session: requests.Session) -> tuple[dict, str]:
    js_url = FALLBACK_JS
    try:
        r_page = session.get(PAGE_URL, timeout=(10, 25))
        r_page.raise_for_status()
        matches = re.findall(r"66310116_[0-9]+\.js", r_page.text)
        if matches:
            js_url = f"https://raspisanie.nikasoft.ru/static/public/{matches[-1]}"
    except requests.RequestException:
        pass

    r_js = session.get(js_url, timeout=(10, 45))
    r_js.raise_for_status()
    r_js.encoding = r_js.apparent_encoding or "utf-8"
    raw = r_js.text

    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        raise RuntimeError("JSON не найден в JS")
    data = json.loads(raw[start : end + 1])
    digest = hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return data, digest


def build_widget_payload(data: dict, digest: str, now: datetime) -> dict:
    date_str = now.strftime("%d.%m.%Y")
    hhmm = now.strftime("%H:%M")
    now_m = now.hour * 60 + now.minute

    subjects = data.get("SUBJECTS", {})
    rooms = data.get("ROOMS", {})
    teachers = data.get("TEACHERS", {})
    groups = data.get("CLASSGROUPS", {})
    bells = data.get("LESSON_TIMES", {})

    cs_class = data.get("CLASS_SCHEDULE", {}).get(PERIOD_ID, {}).get(CLASS_ID, {})
    base_day = build_base_day(cs_class, now.weekday())
    day_ex = data.get("CLASS_EXCHANGE", {}).get(CLASS_ID, {}).get(date_str, {})

    lesson_nums = sorted(
        set(base_day.keys()) | set(str(k) for k in day_ex.keys()),
        key=lambda x: int(x) if x.isdigit() else 999,
    )

    lessons = []
    for num in lesson_nums:
        t_start, t_end = bells.get(str(num), ["00:00", "00:00"])
        base = base_day.get(num) or {}
        ex = day_ex.get(num)

        if ex == "F" or (isinstance(ex, dict) and ex.get("s") == "F"):
            lessons.append({
                "lesson": num,
                "start": t_start,
                "end": t_end,
                "subject": "Отмена",
                "room": "—",
                "teacher": "",
                "changed": True,
                "cancelled": True,
            })
            continue

        subj_raw = ex.get("s") if isinstance(ex, dict) and "s" in ex else base.get("s")
        room_raw = ex.get("r") if isinstance(ex, dict) and "r" in ex else base.get("r")
        teach_raw = ex.get("t") if isinstance(ex, dict) and "t" in ex else base.get("t")
        group_raw = ex.get("g") if isinstance(ex, dict) and "g" in ex else base.get("g")

        subject = pick_names(subjects, subj_raw)
        grp_text = pick_names(groups, group_raw) if group_raw is not None else ""
        if grp_text and grp_text.lower() not in subject.lower():
            subject_display = f"{subject} ({grp_text})"
        else:
            subject_display = subject

        lessons.append({
            "lesson": num,
            "start": t_start,
            "end": t_end,
            "subject": subject_display,
            "room": pick_names(rooms, room_raw),
            "teacher": short_teacher(pick_names(teachers, teach_raw)),
            "changed": bool(ex),
            "cancelled": False,
        })

    current = None
    next_lesson = None
    progress_pct = 0

    for idx, item in enumerate(lessons):
        if item["start"] == "00:00" or item["end"] == "00:00":
            continue
        s_m, e_m = to_min(item["start"]), to_min(item["end"])
        if s_m <= now_m < e_m:
            current = item
            progress_pct = max(0, min(100, int((now_m - s_m) * 100 / max(1, e_m - s_m))))
            for nxt in lessons[idx + 1 :]:
                if not nxt["cancelled"]:
                    next_lesson = nxt
                    break
            break

    if current is None:
        for item in lessons:
            if item["start"] != "00:00" and not item["cancelled"] and now_m < to_min(item["start"]):
                next_lesson = item
                break
        current = {
            "lesson": "",
            "start": "",
            "end": "",
            "subject": "Перемена",
            "room": "—",
            "teacher": "",
            "changed": False,
            "cancelled": False,
        }

has_current = bool(current.get("lesson"))
    has_next = bool(next_lesson and next_lesson.get("lesson"))

    if has_current:
        status_label = "Идёт урок"
    elif has_next:
        status_label = "Перемена"
    elif lessons:
        status_label = "Уроки окончены"
    else:
        status_label = "Занятий нет"

    return {
        "class": data.get("CLASSES", {}).get(CLASS_ID, "8 Ж"),
        "weekday": WEEKDAY_RU[now.weekday()],
        "date": date_str,
        "time": hhmm,
        "sha256": digest[:16],
        "status_label": status_label,
        "progress_pct": progress_pct,
        "current": current,
        "next": next_lesson or {"lesson": "", "subject": "Конец дня", "room": "—"},
        "lessons": lessons,
    }
    
    return {
        "class": data.get("CLASSES", {}).get(CLASS_ID, "8 Ж"),
        "weekday": WEEKDAY_RU[now.weekday()],
        "date": date_str,
        "time": hhmm,
        "sha256": digest[:16],
        "progress_pct": progress_pct,
        "current": current,
        "next": next_lesson or {"lesson": "", "subject": "Конец дня", "room": "—"},
        "lessons": lessons,
    }


def main() -> None:
    session = make_session()
    prev_hash = ""
    if STATE_FILE.exists():
        prev_hash = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("sha256", "")

    now_msk = datetime.now(MSK)
    try:
        data, digest = fetch_schedule_data(session)
        STATE_FILE.write_text(
            json.dumps({"sha256": digest, "updated_at": now_msk.isoformat()}, indent=2),
            encoding="utf-8",
        )
        DUMP_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        print(f"[WARN] Ошибка сети: {exc}")
        if not DUMP_FILE.exists():
            return
        data = json.loads(DUMP_FILE.read_text(encoding="utf-8"))
        digest = prev_hash or "cached"

    payload = build_widget_payload(data, digest, now_msk)
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Готово: {payload['current']['subject']} ({payload['time']} МСК)")


if __name__ == "__main__":
    main()

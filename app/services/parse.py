"""入力の読み取り（画面・API・取り込みフォルダで共通）。読めないときは ValueError（理由は画面にそのまま出す）。"""

from __future__ import annotations

import re
from datetime import date, datetime, time

WEEKDAYS = "月火水木金土日"  # 0=月〜6=日（詳細設計書 2章 staffing_requirement）
YES = {"はい", "○", "〇", "有", "あり", "1", "true", "yes", "y", "可"}
NO = {"いいえ", "×", "無", "なし", "0", "false", "no", "n", "不可", ""}


def cell(v) -> str:
    """セルの値を文字列にする（Excel の数値・日付もそのまま扱えるように）。"""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M") if (v.hour or v.minute) else v.strftime("%Y-%m-%d")
    if isinstance(v, (date, time)):
        return v.isoformat()
    return str(v).strip()


def parse_date(v) -> str:
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = cell(v).replace("/", "-").replace(".", "-")
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s.split(" ")[0])
    if not m:
        raise ValueError(f"日付が読めません（{cell(v)}）")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()


def parse_time(v) -> str:
    """"9:00" "09:00" "900" や Excel の時刻を "HH:MM" にする。"""
    if isinstance(v, (datetime, time)):
        return f"{v.hour:02d}:{v.minute:02d}"
    s = cell(v).replace("：", ":")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", s) or re.fullmatch(r"(\d{1,2})(\d{2})", s)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"時刻が読めません（{cell(v)}）。例 9:00")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def parse_weekday(v) -> int:
    s = cell(v).replace("曜日", "").replace("曜", "")
    if s in WEEKDAYS and len(s) == 1:
        return WEEKDAYS.index(s)
    if s.isdigit() and 0 <= int(s) <= 6:
        return int(s)
    raise ValueError(f"曜日が読めません（{cell(v)}）。例 月")


def parse_weekdays(v) -> str:
    """"月,水,金" "月水金" を "0,2,4" にする。空なら空文字。"""
    s = re.sub(r"[、,・\s/]", "", cell(v)).replace("曜日", "").replace("曜", "")
    if not s:
        return ""
    if s.isdigit():
        days = sorted({int(c) for c in s})
        if any(d > 6 for d in days):
            raise ValueError(f"曜日が読めません（{cell(v)}）")
        return ",".join(map(str, days))
    bad = [c for c in s if c not in WEEKDAYS]
    if bad:
        raise ValueError(f"曜日が読めません（{cell(v)}）。例 月,水,金")
    return ",".join(str(WEEKDAYS.index(c)) for c in sorted(set(s), key=WEEKDAYS.index))


def weekdays_label(s: str | None) -> str:
    if not s:
        return ""
    return ",".join(WEEKDAYS[int(x)] for x in s.split(",") if x != "")


def parse_int(v, label: str, minimum: int | None = 0, allow_empty: bool = False) -> int | None:
    s = cell(v).replace(",", "").replace("円", "").replace("¥", "")
    if s == "":
        if allow_empty:
            return None
        raise ValueError(f"{label}が空です")
    try:
        n = int(float(s))
    except ValueError:
        raise ValueError(f"{label}は数字で入力してください（{cell(v)}）")
    if minimum is not None and n < minimum:
        raise ValueError(f"{label}は{minimum}以上にしてください（{n}）")
    return n


def parse_bool(v, default: bool = False) -> bool:
    s = cell(v).lower()
    if s == "":
        return default
    if s in YES:
        return True
    if s in NO:
        return False
    raise ValueError(f"「はい」か「いいえ」で入力してください（{cell(v)}）")


def split_names(v) -> list[str]:
    return [x.strip() for x in re.split(r"[、,・/]", cell(v)) if x.strip()]

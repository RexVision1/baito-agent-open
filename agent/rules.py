"""勤務ルールのチェック（詳細設計書 第4章 H1〜H5）。プログラムで確実に判定し、AIには任せない。

戻り値は「種別、日付、スタッフ、内容、重大度（error/warning）」の一覧。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any


def _minutes(a: str, b: str) -> int:
    ah, am = map(int, a.split(":"))
    bh, bm = map(int, b.split(":"))
    m = (bh * 60 + bm) - (ah * 60 + am)
    return m if m > 0 else m + 24 * 60  # 日またぎ


def check_rules(shifts: list[dict[str, Any]], patterns: dict[str, tuple[str, str]], staff: list[dict[str, Any]],
                day_offs: list[dict[str, Any]], max_consecutive: int = 6, night_from: str = "22:00") -> list[dict[str, Any]]:
    info = {p["name"]: p for p in staff}
    out = []
    by_staff_day: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for s in shifts:
        by_staff_day[(s["staff_name"], s["date"])].append(s)

    # H1：1日に2つ以上の勤務
    for (name, d), rows in by_staff_day.items():
        if len(rows) > 1:
            out.append({"rule": "H1", "date": d, "staff": name, "severity": "error",
                        "message": f"{name}さんが {d} に{len(rows)}つの勤務に入っています"})

    # H2：勤務できない日／希望休
    offs = {(o["staff_name"], o["date"]): o["kind"] for o in day_offs}
    for (name, d) in by_staff_day:
        k = offs.get((name, d))
        if k == "unavailable":
            out.append({"rule": "H2", "date": d, "staff": name, "severity": "error",
                        "message": f"{name}さんは {d} は勤務できない日です"})
        elif k == "wish":
            out.append({"rule": "P3", "date": d, "staff": name, "severity": "warning",
                        "message": f"{name}さんの {d} は希望休です"})

    # H3：週（月曜始まり）の勤務時間の上限
    week_min: dict[tuple[str, str], int] = defaultdict(int)
    for s in shifts:
        if s["pattern_name"] not in patterns:
            continue
        d = date.fromisoformat(s["date"])
        mon = (d - timedelta(days=d.weekday())).isoformat()
        week_min[(s["staff_name"], mon)] += _minutes(*patterns[s["pattern_name"]])
    for (name, mon), m in week_min.items():
        cap = info.get(name, {}).get("weekly_max_h")
        if cap and m > cap * 60:
            out.append({"rule": "H3", "date": mon, "staff": name, "severity": "error",
                        "message": f"{name}さんの {mon} の週は {m / 60:.1f}時間で、上限{cap}時間を超えています"})

    # H4：18歳未満の22時以降
    for s in shifts:
        if info.get(s["staff_name"], {}).get("is_minor") and s["pattern_name"] in patterns:
            start, end = patterns[s["pattern_name"]]
            if end > night_from or end < start:
                out.append({"rule": "H4", "date": s["date"], "staff": s["staff_name"], "severity": "error",
                            "message": f"{s['staff_name']}さんは18歳未満なので、{night_from}以降にかかる{s['pattern_name']}には入れません"})

    # H5：連続勤務
    days_by_staff: dict[str, set[date]] = defaultdict(set)
    for (name, d) in by_staff_day:
        days_by_staff[name].add(date.fromisoformat(d))
    for name, days in days_by_staff.items():
        run = 0
        prev = None
        for d in sorted(days):
            run = run + 1 if prev and d - prev == timedelta(days=1) else 1
            if run == max_consecutive + 1:
                out.append({"rule": "H5", "date": d.isoformat(), "staff": name, "severity": "error",
                            "message": f"{name}さんが {d.isoformat()} で{run}日連続の勤務になります（上限{max_consecutive}日）"})
            prev = d
    return sorted(out, key=lambda r: (r["date"], r["staff"], r["rule"]))

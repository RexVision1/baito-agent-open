"""文書チャンク分割と日次記録サマリー生成（詳細設計書 12.3 準拠）。

- 文書：見出し（# / ## / ###）ごとに分割し、長い節は約500文字ごとに文境界で分割する。
- 記録：日ごとに「シフト・勤怠（遅刻・欠勤・打刻漏れ）・体温（出勤停止）・売上・混雑・季節商品」
        の要約文を作って 1 件の検索対象ドキュメントとする。
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_WEEKDAYS = "月火水木金土日"
_SEASONAL_PRODUCTS = frozenset({"年越しそば", "おせち（小）", "うなぎ蒲焼", "恵方巻", "アイス"})


def chunk_markdown(text: str, max_chars: int = 500) -> list[dict[str, str]]:
    """Markdown 文書を見出しごと・約 max_chars 文字ごとに分割する。"""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = []
    cur_heading = ""
    cur_lines: list[str] = []

    for line in lines:
        m = _HEADING_RE.match(line)
        if m:
            if cur_lines:
                sections.append((cur_heading, cur_lines))
                cur_lines = []
            cur_heading = m.group(2).strip()
        else:
            cur_lines.append(line)
    if cur_lines or cur_heading:
        sections.append((cur_heading, cur_lines))

    chunks: list[dict[str, str]] = []
    for heading, sec_lines in sections:
        body = "\n".join(sec_lines).strip()
        if not body and not heading:
            continue
        prefix = f"【{heading}】\n" if heading else ""
        if len(prefix) + len(body) <= max_chars:
            chunks.append({"heading": heading, "text": (prefix + body).strip()})
            continue

        # 段落・文単位で max_chars 以内に分割
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", body) if p.strip()]
        buf = ""
        for para in paragraphs:
            if len(prefix) + len(para) > max_chars:
                # 1段落自体が長い場合は句点「。」または改行で分割
                sents = [s for s in re.split(r"(?<=。)|\n", para) if s.strip()]
                for sent in sents:
                    if buf and len(prefix) + len(buf) + len(sent) + 1 > max_chars:
                        chunks.append({"heading": heading, "text": (prefix + buf).strip()})
                        buf = sent
                    else:
                        buf = f"{buf}\n{sent}".strip() if buf else sent
            elif buf and len(prefix) + len(buf) + len(para) + 1 > max_chars:
                chunks.append({"heading": heading, "text": (prefix + buf).strip()})
                buf = para
            else:
                buf = f"{buf}\n{para}".strip() if buf else para
        if buf:
            chunks.append({"heading": heading, "text": (prefix + buf).strip()})

    return chunks or [{"heading": "", "text": text.strip()}]


def build_daily_summaries(
    con: sqlite3.Connection,
    from_date: str | None = None,
    to_date: str | None = None,
    late_grace_min: int = 1,
) -> list[dict[str, Any]]:
    """SQLite のシフト・勤怠・体温・売上・会計数から日別サマリーを一括生成する。"""
    date_cond_shift = []
    params_shift: list[Any] = []
    if from_date:
        date_cond_shift.append("sh.date >= ?")
        params_shift.append(from_date)
    if to_date:
        date_cond_shift.append("sh.date <= ?")
        params_shift.append(to_date)
    w_shift = f"WHERE {' AND '.join(date_cond_shift)}" if date_cond_shift else ""

    # 1. 対象日付を収集（shift と sale_line の和集合）
    dates_set: set[str] = set()
    for r in con.execute(f"SELECT DISTINCT sh.date FROM shift sh {w_shift}", params_shift):
        dates_set.add(r[0])

    sale_cond = []
    sale_params: list[Any] = []
    if from_date:
        sale_cond.append("sold_date >= ?")
        sale_params.append(from_date)
    if to_date:
        sale_cond.append("sold_date <= ?")
        sale_params.append(to_date)
    w_sale = f"WHERE {' AND '.join(sale_cond)}" if sale_cond else ""
    for r in con.execute(f"SELECT DISTINCT sold_date FROM sale_line {w_sale}", sale_params):
        dates_set.add(r[0])

    if not dates_set:
        return []

    min_d, max_d = min(dates_set), max(dates_set)

    # 2. 日別シフト一覧
    shifts_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in con.execute(
        """
        SELECT sh.date, sh.staff_id, st.name AS staff_name,
               sp.name AS pattern_name, sp.start_time, t.name AS task_name
        FROM shift sh
        JOIN staff st ON st.id = sh.staff_id
        JOIN shift_pattern sp ON sp.id = sh.pattern_id
        LEFT JOIN task t ON t.id = sh.task_id
        WHERE sh.date >= ? AND sh.date <= ?
        ORDER BY sh.date, sp.id, st.id
        """,
        (min_d, max_d),
    ):
        shifts_by_day[r["date"]].append(dict(r))

    # 3. 日別打刻
    punches_by_day_staff: dict[tuple[str, int], dict[str, str]] = defaultdict(dict)
    for r in con.execute(
        """
        SELECT substr(at, 1, 10) AS d, staff_id, at, kind
        FROM punch
        WHERE substr(at, 1, 10) >= ? AND substr(at, 1, 10) <= ? AND COALESCE(voided, 0) = 0
        ORDER BY at
        """,
        (min_d, max_d),
    ):
        key = (r["d"], r["staff_id"])
        if r["kind"] == "in" and "in" not in punches_by_day_staff[key]:
            punches_by_day_staff[key]["in"] = r["at"]
        elif r["kind"] == "out":
            punches_by_day_staff[key]["out"] = r["at"]

    # 4. 体調チェック（発熱・出勤停止）
    health_stops_by_day: dict[str, list[str]] = defaultdict(list)
    for r in con.execute(
        """
        SELECT substr(hc.at, 1, 10) AS d, st.name AS staff_name, hc.temp_c, hc.self_report
        FROM health_check hc
        JOIN staff st ON st.id = hc.staff_id
        WHERE substr(hc.at, 1, 10) >= ? AND substr(hc.at, 1, 10) <= ? AND hc.result = 'stopped'
        ORDER BY hc.at
        """,
        (min_d, max_d),
    ):
        detail = f"{r['temp_c']}℃" if r["temp_c"] is not None else (r["self_report"] or "申告")
        health_stops_by_day[r["d"]].append(f"{r['staff_name']}（{detail}）")

    # 5. 日別売上合計
    sales_total_by_day: dict[str, tuple[int, int]] = {}
    for r in con.execute(
        """
        SELECT sold_date, SUM(amount) AS amt, SUM(quantity) AS qty
        FROM sale_line
        WHERE sold_date >= ? AND sold_date <= ?
        GROUP BY sold_date
        """,
        (min_d, max_d),
    ):
        sales_total_by_day[r["sold_date"]] = (int(r["amt"] or 0), int(r["qty"] or 0))

    # 6. 日別×商品売上（上位3件と季節商品）
    top_products_by_day: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    seasonal_by_day: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    for r in con.execute(
        """
        SELECT sl.sold_date, p.name AS product, SUM(sl.quantity) AS qty, SUM(sl.amount) AS amt
        FROM sale_line sl JOIN product p ON p.id = sl.product_id
        WHERE sl.sold_date >= ? AND sl.sold_date <= ?
        GROUP BY sl.sold_date, p.id, p.name
        ORDER BY sl.sold_date, amt DESC
        """,
        (min_d, max_d),
    ):
        d = r["sold_date"]
        item = (r["product"], int(r["qty"]), int(r["amt"]))
        if len(top_products_by_day[d]) < 3:
            top_products_by_day[d].append(item)
        if r["product"] in _SEASONAL_PRODUCTS:
            seasonal_by_day[d].append(item)

    # 7. 日別会計数・ピーク時間帯
    checkouts_by_day: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for r in con.execute(
        """
        SELECT sold_date, sold_hour, checkouts
        FROM hourly_checkouts
        WHERE sold_date >= ? AND sold_date <= ?
        """,
        (min_d, max_d),
    ):
        checkouts_by_day[r["sold_date"]].append((int(r["sold_hour"]), int(r["checkouts"])))

    # 8. 要約テキストの組み立て
    summaries: list[dict[str, Any]] = []
    for d_str in sorted(dates_set):
        d_obj = date.fromisoformat(d_str)
        wd = _WEEKDAYS[d_obj.weekday()]
        title = f"{d_str}（{wd}）の営業記録"

        parts = [f"日付：{d_str}（{wd}曜日）"]

        # 売上・混雑
        amt, qty = sales_total_by_day.get(d_str, (0, 0))
        chk_list = checkouts_by_day.get(d_str, [])
        total_chk = sum(c for _, c in chk_list)
        if amt > 0 or total_chk > 0:
            peak_str = ""
            if chk_list:
                peak_h, peak_c = max(chk_list, key=lambda x: x[1])
                peak_str = f"、ピーク{peak_h}時台（会計{peak_c}件）"
            busy_note = "、繁忙日" if amt >= 350000 or total_chk >= 500 else ""
            parts.append(f"売上：{amt:,}円（販売点数{qty:,}点、会計合計{total_chk:,}件{peak_str}{busy_note}）")

        tops = top_products_by_day.get(d_str, [])
        if tops:
            top_txt = "、".join(f"{name}({a:,}円/{q}個)" for name, q, a in tops)
            parts.append(f"売れ筋上位：{top_txt}")

        seas = seasonal_by_day.get(d_str, [])
        if seas:
            sea_txt = "、".join(f"{name}({q}個/{a:,}円)" for name, q, a in seas)
            parts.append(f"季節商品：{sea_txt}")

        # シフト・勤怠
        day_shifts = shifts_by_day.get(d_str, [])
        absent: list[str] = []
        late: list[str] = []
        missing_out: list[str] = []
        stop_names = {s.split("（")[0] for s in health_stops_by_day.get(d_str, [])}

        for sh in day_shifts:
            p = punches_by_day_staff.get((d_str, sh["staff_id"]), {})
            pin = p.get("in")
            pout = p.get("out")
            sname = sh["staff_name"]
            if not pin:
                if sname not in stop_names:
                    absent.append(f"{sname}({sh['pattern_name']}/{sh['task_name'] or ''})")
            else:
                sched_dt = datetime.fromisoformat(f"{d_str}T{sh['start_time']}")
                in_dt = datetime.fromisoformat(pin)
                if in_dt >= sched_dt + timedelta(minutes=late_grace_min):
                    diff_m = int((in_dt - sched_dt).total_seconds() // 60)
                    late.append(f"{sname}(+{diff_m}分)")
                if not pout:
                    missing_out.append(sname)

        if day_shifts:
            pat_counts: dict[str, int] = defaultdict(int)
            for sh in day_shifts:
                pat_counts[sh["pattern_name"]] += 1
            pat_txt = "・".join(f"{k}{v}人" for k, v in pat_counts.items())
            parts.append(f"シフト：{len(day_shifts)}枠（{pat_txt}）")

        if health_stops_by_day.get(d_str):
            parts.append("発熱による出勤停止：" + "、".join(health_stops_by_day[d_str]))
        if absent:
            parts.append("当日欠勤（打刻なし）：" + "、".join(absent))
        if late:
            parts.append("遅刻：" + "、".join(late))
        if missing_out:
            parts.append("退勤打刻漏れ：" + "、".join(missing_out))

        summaries.append({
            "source": "record",
            "ref_date": d_str,
            "title": title,
            "text": "\n".join(parts),
        })
    return summaries

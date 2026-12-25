"""バックエンドができるまでの仮のサービス（メモリ上の見本データ）。テストと画面の試作に使う。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from .rules import check_rules as _check_rules
from .support import forecast_day_yearly


def _prev_month(d: date) -> date:
    last_prev = d.replace(day=1) - timedelta(days=1)
    return last_prev.replace(day=min(d.day, last_prev.day))


class StubServices:
    def __init__(self) -> None:
        self.staff = [
            {"name": "佐藤", "tasks": ["レジ", "品出し"], "weekly_max_h": 20},
            {"name": "田中", "tasks": ["レジ"], "weekly_max_h": 28},
            {"name": "鈴木", "tasks": ["品出し", "総菜"], "weekly_max_h": 16},
            {"name": "高橋", "tasks": ["レジ", "品出し"], "weekly_max_h": 12, "is_minor": True},
        ]
        self.shifts: list[dict[str, Any]] = [
            {"date": "2026-12-04", "staff_name": "田中", "pattern_name": "早番", "task_name": "レジ"},
        ]
        self.patterns = {"早番": ("09:00", "15:00"), "遅番": ("15:00", "22:00")}
        self.punches: list[dict[str, Any]] = []        # {"staff_name", "at"(ISO), "kind": in/out, "method"}
        self.punch_revisions: list[dict[str, Any]] = []  # 打刻の修正の履歴（修正前・修正後・理由）
        # 商品ごとの売上（売れ筋・前の期間との比べ用。日別×商品）
        self.product_sales: list[dict[str, Any]] = [
            {"date": d, "product": p, "quantity": q, "amount": q * price}
            for d, items in {
                "2026-10-15": {"唐揚げ弁当": 40, "幕の内弁当": 22, "牛乳": 55, "寿司パック": 12},
                "2026-11-15": {"唐揚げ弁当": 52, "幕の内弁当": 18, "牛乳": 50, "寿司パック": 20},
                "2026-11-28": {"唐揚げ弁当": 61, "幕の内弁当": 25, "牛乳": 47, "寿司パック": 26},
            }.items() for p, q in items.items()
            for price in [{"唐揚げ弁当": 498, "幕の内弁当": 598, "牛乳": 228, "寿司パック": 798}[p]]]
        self.health_checks: list[dict[str, Any]] = []  # {"staff_name", "at", "temps", "result"}
        self.checkouts: list[str] = []                 # 会計の時刻（ISO）。混雑の判定に使う
        # いつもの会計数（過去4週の同じ曜日・時間帯の平均、30分あたり）
        self.usual_checkouts = {(4, 17): 20.0, (4, 18): 30.0, (4, 19): 18.0}  # (曜日 0=月, 時)
        self.day_offs: list[dict[str, Any]] = []
        self.support_requests: list[dict[str, Any]] = []
        # 過去の金曜 17〜19時の売上（円）
        self.sales = {(d, h): v for d, vals in {
            "2026-11-27": {17: 42000, 18: 61000, 19: 38000},
            "2026-11-20": {17: 40000, 18: 58000, 19: 35000},
            "2026-11-13": {17: 45000, 18: 64000, 19: 40000},
            "2026-11-06": {17: 39000, 18: 57000, 19: 36000},
        }.items() for h, v in vals.items()}
        self.docs = [
            {"source": "document", "title": "勤務ルール", "text": "連続勤務は6日まで。18歳未満は22時以降は勤務しない。"},
            {"source": "record", "title": "2026-11-27 の記録", "text": "金曜18時台は会計が多く、レジ2人では列ができた。"},
        ]

    # --- 参照 ---
    def search_index(self, query: str) -> list[dict[str, Any]]:
        words = [w for w in query.replace("、", " ").split() if w]
        hits = [d for d in self.docs if any(w in d["text"] or w in d["title"] for w in words)]
        return [{"title": d["title"], "source": d["source"], "text": d["text"]} for d in hits[:5]]

    def list_staff(self, active_only: bool = True) -> list[dict[str, Any]]:
        return self.staff

    def get_shifts(self, from_: str, to: str, staff_name: str | None = None) -> list[dict[str, Any]]:
        return [s for s in self.shifts if from_ <= s["date"] <= to and (staff_name in (None, s["staff_name"]))]

    def find_substitute(self, date: str, pattern_name: str, task_name: str | None = None) -> list[dict[str, Any]]:
        busy = {s["staff_name"] for s in self.shifts if s["date"] == date}
        off = {d["staff_name"] for d in self.day_offs if d["date"] == date}
        return [{"name": p["name"], "reason": "その日にシフトがなく、業務を担当できる"}
                for p in self.staff
                if p["name"] not in busy | off and (task_name is None or task_name in p["tasks"])]

    def get_attendance(self, date: str) -> list[dict[str, Any]]:
        """その日のシフトごとに、予定の開始時刻と出勤の打刻を並べる。"""
        rows = []
        for sh in self.shifts:
            if sh["date"] != date:
                continue
            start, end = self.patterns.get(sh["pattern_name"], ("", ""))
            ins = [p["at"] for p in self.punches
                   if p["staff_name"] == sh["staff_name"] and p["kind"] == "in" and p["at"].startswith(date)]
            rows.append({**sh, "start": start, "end": end, "punched_in": ins[0] if ins else None})
        return rows

    def get_sales(self, from_: str, to: str, group_by: str, product_name: str | None = None) -> list[dict[str, Any]]:
        rows = [{"date": d, "hour": h, "amount": v} for (d, h), v in self.sales.items() if from_ <= d <= to]
        return sorted(rows, key=lambda r: (r["date"], r["hour"]))

    def forecast_staffing(self, date_: str) -> list[dict[str, Any]]:
        sched = {17: 1, 18: 2, 19: 1}
        fc = forecast_day_yearly(date.fromisoformat(date_), [17, 18, 19], self.sales, sched, sales_per_staff=20000)
        return [f.__dict__ for f in fc]

    def get_health_checks(self, from_: str, to: str) -> list[dict[str, Any]]:
        return [h for h in self.health_checks if from_ <= h["at"][:10] <= to]

    def summarize_hours(self, month: str, staff_name: str | None = None) -> list[dict[str, Any]]:
        """打刻（出勤・退勤）から、月の勤務日数と勤務時間を集計する。"""
        rows = {}
        ins = {}
        for p in sorted((p for p in self.punches if p["at"].startswith(month)), key=lambda p: p["at"]):
            n = p["staff_name"]
            if staff_name and n != staff_name:
                continue
            r = rows.setdefault(n, {"staff_name": n, "days": 0, "minutes": 0, "missing_out": 0})
            if p["kind"] == "in":
                if n in ins:
                    r["missing_out"] += 1
                ins[n] = p["at"]
            elif p["kind"] == "out" and n in ins:
                t = datetime.fromisoformat(p["at"]) - datetime.fromisoformat(ins.pop(n))
                r["days"] += 1
                r["minutes"] += int(t.total_seconds() // 60)
        for n in ins:
            rows[n]["missing_out"] += 1
        return [{**r, "hours": round(r["minutes"] / 60, 1)} for r in rows.values()]

    def sales_ranking(self, from_: str, to: str, order: str = "top", limit: int = 5) -> list[dict[str, Any]]:
        tot: dict[str, dict[str, int]] = {}
        for r in self.product_sales:
            if from_ <= r["date"] <= to:
                t = tot.setdefault(r["product"], {"quantity": 0, "amount": 0})
                t["quantity"] += r["quantity"]
                t["amount"] += r["amount"]
        rows = sorted(({"product": k, **v} for k, v in tot.items()), key=lambda x: x["amount"], reverse=(order != "bottom"))
        return rows[:limit]

    def compare_sales(self, from_: str, to: str, base: str = "prev_month") -> list[dict[str, Any]]:
        a, b = date.fromisoformat(from_), date.fromisoformat(to)
        if base == "prev_week":
            sh = timedelta(days=7)
            pa, pb = a - sh, b - sh
        elif base == "prev_year":
            pa, pb = a.replace(year=a.year - 1), b.replace(year=b.year - 1)
        else:  # prev_month：同じ日付の1か月前（月末は前の月の末日にそろえる）
            pa, pb = _prev_month(a), _prev_month(b)
        cur = {r["product"]: r["amount"] for r in self.sales_ranking(from_, to, limit=999)}
        prev = {r["product"]: r["amount"] for r in self.sales_ranking(pa.isoformat(), pb.isoformat(), limit=999)}
        out = []
        for p in sorted(set(cur) | set(prev)):
            c, pv = cur.get(p, 0), prev.get(p, 0)
            out.append({"product": p, "amount": c, "base_amount": pv, "diff": c - pv,
                        "rate": None if pv == 0 else round((c - pv) / pv * 100, 1), "new": pv == 0})
        return sorted(out, key=lambda r: r["diff"], reverse=True)  # 増えた順（「よく売れている」の問いにそのまま答えられるように）

    def check_rules(self, from_: str, to: str) -> list[dict[str, Any]]:
        sh = [s for s in self.shifts if from_ <= s["date"] <= to]
        return _check_rules(sh, self.patterns, self.staff, self.day_offs)

    def checkout_count(self, start: datetime, end: datetime) -> int:
        return sum(1 for t in self.checkouts if start.isoformat() <= t < end.isoformat())

    def usual_checkout_avg(self, weekday: int, hour: int) -> float:
        return self.usual_checkouts.get((weekday, hour), 0.0)

    def add_punch(self, staff_name: str, at: datetime, kind: str = "in") -> None:
        self.punches.append({"staff_name": staff_name, "at": at.isoformat(), "kind": kind, "method": "face"})

    def add_health_check(self, staff_name: str, at: datetime, temps: list, result: str) -> None:
        self.health_checks.append({"staff_name": staff_name, "at": at.isoformat(), "temps": temps, "result": result})

    def shift_of(self, staff_name: str, date: str) -> dict[str, Any] | None:
        return next((s for s in self.shifts if s["staff_name"] == staff_name and s["date"] == date), None)

    # --- 更新（確定後にだけ呼ばれる） ---
    def assign_shift(self, date: str, staff_name: str, pattern_name: str, task_name: str | None = None) -> Any:
        if staff_name not in {p["name"] for p in self.staff}:
            raise ValueError(f"{staff_name} さんは登録されていません")
        row = {"date": date, "staff_name": staff_name, "pattern_name": pattern_name, "task_name": task_name}
        self.shifts.append(row)
        return row

    def remove_shift(self, date: str, staff_name: str, pattern_name: str) -> Any:
        hit = [s for s in self.shifts if (s["date"], s["staff_name"], s["pattern_name"]) == (date, staff_name, pattern_name)]
        if not hit:
            raise ValueError(f"{date} の{pattern_name}に {staff_name} さんのシフトはありません")
        for s in hit:
            self.shifts.remove(s)
        return {"removed": len(hit)}

    def fix_attendance(self, staff_name: str, date: str, kind: str, time: str, reason: str) -> Any:
        """打刻を追加・修正する。元の打刻は消さずに履歴に残す。"""
        new_at = f"{date}T{time}"
        old = next((p for p in self.punches if p["staff_name"] == staff_name and p["kind"] == kind and p["at"].startswith(date)), None)
        before = dict(old) if old else None
        if old:
            old["at"], old["method"] = new_at, "manual"
        else:
            self.punches.append({"staff_name": staff_name, "at": new_at, "kind": kind, "method": "manual"})
        self.punch_revisions.append({"staff_name": staff_name, "date": date, "before": before,
                                     "after": {"kind": kind, "at": new_at}, "reason": reason})
        return {"ok": True, "before": before, "after": new_at}

    def add_day_off(self, staff_name: str, date: str, kind: str) -> Any:
        row = {"staff_name": staff_name, "date": date, "kind": kind}
        self.day_offs.append(row)
        return row

    def request_support(self, date: str, hour: int, staff_names: list[str]) -> Any:
        row = {"date": date, "hour": hour, "staff_names": staff_names, "status": "draft"}
        self.support_requests.append(row)
        return row

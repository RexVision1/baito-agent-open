"""自分から気づいて知らせるしくみ（ミッション「気づいて動くAI」の中心）。

決まった間隔で記録を見直し、問題を見つけたら店長への通知（Alert）を作る。
通知には「次の一手」の操作案（確認カード）を付ける。実行するのは店長が確定したときだけ。

見張るもの（詳細設計書 第8章・第12章）
- 欠勤：シフトの開始時刻になっても出勤の打刻がない → その時点で知らせ、代わりの人の候補と、シフトに入れる案
- 人数不足の予測（混雑への備え）：混んでから人を呼んでも遅いので、前の年の同じ時期から年単位で
  必要人数を予測し、シフトが足りない時間を前もって知らせる → 応援の候補と、応援を頼む案
（12/08 決定：熱で出勤停止はやめた。混んでからの検知 check_rush は参考として残すが、既定では動かさない）
数字の判定はすべてプログラムで行い、AI には任せない。同じ通知は1回だけ出す。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .support import is_rush
from .tools import ToolRegistry


@dataclass
class Alert:
    key: str                 # 同じ通知を2回出さないための印
    kind: str                # absence / rush / shortage / health_stop
    at: str
    message: str             # 店長に見せる文
    basis: dict[str, Any]    # 根拠にした数字
    candidates: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)  # 確認カード {"id", "summary"}


class Watcher:
    def __init__(self, sv, registry: ToolRegistry, absence_after_min: int = 0, rush_ratio: float = 1.5,
                 max_candidates: int = 3):
        self.sv = sv
        self.reg = registry
        self.absence_after = timedelta(minutes=absence_after_min)
        self.rush_ratio = rush_ratio
        self.max_candidates = max_candidates
        self.sent: set[str] = set()
        self.substitutes: set[tuple[str, str, str]] = set()  # 代わりとして案を出した (日付, 勤務, 名前)。遅刻の判定から外す
        self.alerts: list[Alert] = []

    # --- 共通 ---
    def _propose(self, tool: str, args: dict[str, Any], now: datetime) -> dict[str, Any]:
        out = self.reg.call(tool, json.dumps(args, ensure_ascii=False), now)
        return {"id": out["pending_action"], "summary": out["summary"]}

    def _emit(self, alert: Alert) -> Alert | None:
        if alert.key in self.sent:
            return None
        self.sent.add(alert.key)
        self.alerts.append(alert)
        return alert

    def _substitute(self, date: str, pattern: str, task: str | None, now: datetime, why: str,
                    kind: str, key: str, basis: dict[str, Any]) -> Alert | None:
        if key in self.sent:
            return None
        cands = [c["name"] for c in self.sv.find_substitute(date, pattern, task)][: self.max_candidates]
        actions = []
        if cands:
            self.substitutes.add((date, pattern, cands[0]))
            actions.append(self._propose("assign_shift", {"date": date, "staff_name": cands[0],
                                                          "pattern_name": pattern, **({"task_name": task} if task else {})}, now))
            msg = f"{why}代わりの候補：{'、'.join(c + 'さん' for c in cands)}。{cands[0]}さんに入ってもらう案を用意しました。"
        else:
            msg = f"{why}代わりに入れる人が見つかりません。営業時間や人数の調整を検討してください。"
        return self._emit(Alert(key, kind, now.isoformat(timespec="minutes"), msg, basis, cands, actions))

    # --- 見張る項目 ---
    def check_absence(self, now: datetime) -> list[Alert]:
        out = []
        today = now.date().isoformat()
        for row in self.sv.get_attendance(today):
            if row.get("punched_in") or not row.get("start"):
                continue
            if (today, row["pattern_name"], row["staff_name"]) in self.substitutes:
                continue  # 途中から代わりに入った人は、開始時刻で遅刻と決めない
            start = datetime.fromisoformat(f"{today}T{row['start']}")
            if now < start + self.absence_after:
                continue
            late = int((now - start).total_seconds() // 60)
            a = self._substitute(today, row["pattern_name"], row.get("task_name"), now,
                                 (f"{row['staff_name']}さんが{row['pattern_name']}（{row['start']}〜）の開始時刻になっても打刻していません"
                                 + (f"（{late}分経過）。" if late else "。")),
                                 "absence", f"absence:{today}:{row['staff_name']}:{row['pattern_name']}",
                                 {"shift_start": row["start"], "minutes_late": late})
            if a:
                out.append(a)
        return out

    def check_health_stops(self, now: datetime) -> list[Alert]:
        out = []
        today = now.date().isoformat()
        for h in self.sv.get_health_checks(today, today):
            if h["result"] != "stopped":
                continue
            sh = self.sv.shift_of(h["staff_name"], today)
            temps = "、".join(f"{t}℃" for t in h.get("temps", []) if t is not None) or "本人の申告"
            why = f"{h['staff_name']}さんは体調チェックで出勤を止めました（{temps}）。"
            key = f"health:{today}:{h['staff_name']}"
            if sh:
                a = self._substitute(today, sh["pattern_name"], sh.get("task_name"), now, why, "health_stop", key,
                                     {"temps": h.get("temps")})
            else:
                a = self._emit(Alert(key, "health_stop", now.isoformat(timespec="minutes"), why, {"temps": h.get("temps")}))
            if a:
                out.append(a)
        return out

    def _support(self, now: datetime, date: str, hour: int, why: str, kind: str, key: str,
                 basis: dict[str, Any]) -> Alert | None:
        if key in self.sent:
            return None
        busy = {s["staff_name"] for s in self.sv.get_shifts(date, date)}
        cands = [p["name"] for p in self.sv.list_staff() if p["name"] not in busy][: self.max_candidates]
        actions = []
        if cands:
            actions.append(self._propose("request_support", {"date": date, "hour": hour, "staff_names": cands}, now))
            msg = f"{why}応援の候補：{'、'.join(c + 'さん' for c in cands)}。応援を頼む案を用意しました。"
        else:
            msg = f"{why}応援を頼める人がいません。"
        return self._emit(Alert(key, kind, now.isoformat(timespec="minutes"), msg, basis, cands, actions))

    def check_rush(self, now: datetime) -> list[Alert]:
        recent = self.sv.checkout_count(now - timedelta(minutes=30), now)
        usual = self.sv.usual_checkout_avg(now.weekday(), now.hour)
        if not is_rush(recent, usual, self.rush_ratio):
            return []
        date = now.date().isoformat()
        a = self._support(now, date, now.hour,
                          f"いま混んでいます（直近30分の会計 {recent}件、いつもは約{usual:.0f}件）。",
                          "rush", f"rush:{date}:{now.hour}", {"recent": recent, "usual": usual})
        return [a] if a else []

    def check_shortage(self, now: datetime, date: str) -> list[Alert]:
        out = []
        for f in self.sv.forecast_staffing(date):
            if f["short"] <= 0:
                continue
            a = self._support(now, date, f["hour"],
                              f"{date} の{f['hour']}時台は{f['short']}人足りない見込みです（必要{f['needed']}人、シフト{f['scheduled']}人。"
                              f"予測売上 {f['avg_sales']:,}円から計算）。",
                              "shortage", f"shortage:{date}:{f['hour']}", f)
            if a:
                out.append(a)
        return out

    def run_once(self, now: datetime, forecast_dates: list[str] | None = None, live_rush: bool = False) -> list[Alert]:
        """定期実行の1回分。新しく出た通知だけを返す。

        forecast_dates：人数不足を予測する日（シフトを作るときに、次の期間の日付を渡す）。
        live_rush：混んでからの検知も使うか（既定は使わない）。熱の出勤停止は使わない。
        """
        out = self.check_absence(now) + (self.check_rush(now) if live_rush else [])
        for d in forecast_dates or []:
            out += self.check_shortage(now, d)
        return out

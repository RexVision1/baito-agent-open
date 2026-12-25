"""data パッケージ（SQLite スキーマ・SQLiteServices・Watcher 連携）の自動テスト。

実行（リポジトリのルートで）:
  python3 -m unittest discover -s data/tests -t .
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from agent.builtin_tools import build_registry
from agent.watcher import Watcher
from data.init_db import init_database
from data.schema import connect, ensure_schema
from data.service import SQLiteServices


def _seed_mini_db(db_path: Path) -> None:
    """単体テスト用の小規模スーパー DB を作成する。"""
    con = connect(db_path)
    ensure_schema(con)
    con.executemany("INSERT INTO task(id, name) VALUES (?, ?)", [(1, "レジ"), (2, "品出し"), (3, "総菜")])
    con.executemany(
        "INSERT INTO shift_pattern(id, name, start_time, end_time, break_minutes) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "早番", "08:30", "14:00", 45),
            (2, "中番", "11:00", "17:00", 45),
            (3, "遅番", "15:30", "21:30", 45),
            (4, "深夜", "17:00", "22:30", 45),
        ],
    )
    con.executemany(
        """
        INSERT INTO staff(id, staff_no, name, available_weekdays, available_from, available_to,
                          weekly_max_minutes, is_minor, joined_on, left_on, active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2024-01-01', '', 1)
        """,
        [
            (1, "S001", "田中 太郎", "0,1,2,3,4,5,6", "08:30", "21:30", 1800, 0),
            (2, "S002", "佐藤 花子", "0,1,2,3,4,5,6", "08:30", "21:30", 1500, 0),
            (3, "S003", "鈴木 次郎", "0,1,2,3,4,5,6", "08:30", "21:30", 960, 0),
            (4, "S004", "高橋 優斗", "0,1,2,3,4,5,6", "08:30", "22:30", 1200, 1),
        ],
    )
    con.executemany(
        "INSERT INTO staff_skill(staff_id, task_id) VALUES (?, ?)",
        [(1, 1), (2, 1), (2, 2), (3, 2), (3, 3), (4, 1), (4, 2)],
    )
    con.execute(
        "INSERT INTO shift(id, date, staff_id, pattern_id, task_id, status) VALUES (1, '2026-12-04', 1, 1, 1, 'published')"
    )
    con.executemany("INSERT INTO product_category(id, name) VALUES (?, ?)", [(1, "総菜"), (2, "日配")])
    con.executemany(
        "INSERT INTO product(id, code, name, category_id, price, active) VALUES (?, ?, ?, ?, ?, 1)",
        [(1, "49000001", "唐揚げ弁当", 1, 500), (2, "49000002", "牛乳", 2, 200)],
    )
    # 過去4週の金曜18時台の売上（2026-12-04 は金曜）
    sales = []
    sid = 1
    for d_str, qty in [("2026-11-06", 100), ("2026-11-13", 120), ("2026-11-20", 110), ("2026-11-27", 130)]:
        sales.append((sid, f"{d_str}T18:00", d_str, 18, 1, qty, qty * 500))
        sid += 1
    # 先月（10月）の比較用データ
    sales.append((sid, "2026-10-15T12:00", "2026-10-15", 12, 1, 80, 40000))
    sales.append((sid + 1, "2026-10-15T12:00", "2026-10-15", 12, 2, 50, 10000))
    con.executemany(
        "INSERT INTO sale_line(id, sold_at, sold_date, sold_hour, product_id, quantity, amount) VALUES (?, ?, ?, ?, ?, ?, ?)",
        sales,
    )
    # 通常の金曜18時台の会計数（1時間40件 → 30分20件）
    con.executemany(
        "INSERT INTO hourly_checkouts(sold_date, sold_hour, checkouts) VALUES (?, ?, ?)",
        [("2026-11-20", 18, 40), ("2026-11-27", 18, 40)],
    )
    con.commit()
    con.close()


class SQLiteServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        _seed_mini_db(self.db_path)
        self.sv = SQLiteServices(self.db_path)
        self.reg = build_registry(self.sv)

    def tearDown(self):
        self.sv.close()
        self.tmp.cleanup()

    def _read(self, tool: str, **args):
        return self.reg.call(tool, json.dumps(args, ensure_ascii=False), datetime(2026, 12, 4, 9, 0))["result"]

    def test_staff_name_resolution_and_list(self):
        staff = self._read("list_staff")
        self.assertEqual(len(staff), 4)
        # 名字・敬称つきでシフト取得できる
        shifts = self._read("get_shifts", **{"from": "2026-12-04", "to": "2026-12-04", "staff_name": "田中さん"})
        self.assertEqual(len(shifts), 1)
        self.assertEqual(shifts[0]["staff_name"], "田中 太郎")

    def test_watcher_absence_to_substitute_and_confirm(self):
        w = Watcher(self.sv, self.reg)
        # 早番 08:30 開始 → 08:35 はまだ、08:41 で欠勤疑い通知
        self.assertEqual(w.check_absence(datetime(2026, 12, 4, 8, 35)), [])
        alerts = w.check_absence(datetime(2026, 12, 4, 8, 41))
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual(a.kind, "absence")
        self.assertIn("田中 太郎", a.message)
        self.assertIn("佐藤 花子", a.candidates)
        # 確定前はシフト数が増えない（未承認実行 0件）
        self.assertEqual(len(self.sv.get_shifts("2026-12-04", "2026-12-04")), 1)
        # 確定後に DB へ反映され、audit_log と日次インデックスも更新される
        self.reg.confirm(a.actions[0]["id"], datetime(2026, 12, 4, 8, 42))
        self.assertEqual(len(self.sv.get_shifts("2026-12-04", "2026-12-04")), 2)
        audit_cnt = self.sv.con.execute("SELECT COUNT(*) FROM audit_log WHERE action='assign_shift'").fetchone()[0]
        self.assertEqual(audit_cnt, 1)

    def test_sales_queries_and_forecast(self):
        by_day = self._read("get_sales", **{"from": "2026-11-01", "to": "2026-11-30", "group_by": "day"})
        self.assertEqual(len(by_day), 4)
        by_cat = self._read("get_sales", **{"from": "2026-11-01", "to": "2026-11-30", "group_by": "category"})
        self.assertEqual(by_cat[0]["category"], "総菜")
        top = self._read("sales_ranking", **{"from": "2026-11-01", "to": "2026-11-30"})
        self.assertEqual(top[0]["product"], "唐揚げ弁当")
        cmp_rows = self._read("compare_sales", **{"from": "2026-11-01", "to": "2026-11-30", "base": "prev_month"})
        by_prod = {r["product"]: r for r in cmp_rows}
        self.assertGreater(by_prod["唐揚げ弁当"]["diff"], 0)
        fc = self._read("forecast_staffing", date="2026-12-04")
        h18 = next(r for r in fc if r["hour"] == 18)
        self.assertEqual(h18["avg_sales"], 57500)
        self.assertEqual(h18["needed"], 3)

    def test_attendance_fix_preserves_history_and_voids_old(self):
        self.sv.add_punch("佐藤", datetime(2026, 12, 2, 9, 15), "in")
        self.sv.add_punch("佐藤", datetime(2026, 12, 2, 14, 0), "out")
        out = self.reg.call(
            "fix_attendance",
            json.dumps(
                {"staff_name": "佐藤", "date": "2026-12-02", "kind": "in", "time": "08:30", "reason": "打刻忘れ"},
                ensure_ascii=False,
            ),
            datetime(2026, 12, 4, 9, 0),
        )
        # 確定前は何も変わらない
        revs_before = self.sv.con.execute("SELECT COUNT(*) FROM punch_revision").fetchone()[0]
        self.assertEqual(revs_before, 0)
        self.reg.confirm(out["pending_action"], datetime(2026, 12, 4, 9, 1))
        # 元の打刻は物理削除されず voided=1 になり、新しい打刻と履歴が残る
        voided_cnt = self.sv.con.execute("SELECT COUNT(*) FROM punch WHERE voided = 1").fetchone()[0]
        active_cnt = self.sv.con.execute("SELECT COUNT(*) FROM punch WHERE COALESCE(voided, 0) = 0").fetchone()[0]
        rev_cnt = self.sv.con.execute("SELECT COUNT(*) FROM punch_revision").fetchone()[0]
        self.assertEqual(voided_cnt, 1)
        self.assertEqual(active_cnt, 2)
        self.assertEqual(rev_cnt, 1)
        summary = self._read("summarize_hours", month="2026-12", staff_name="佐藤")
        self.assertEqual(summary[0]["days"], 1)
        self.assertGreater(summary[0]["hours"], 4.0)

    def test_rules_check_h2_h4_h5(self):
        # 高橋（18歳未満）を22時以降の深夜へ
        self.sv.assign_shift("2026-12-06", "高橋", "深夜", "レジ")
        # 鈴木を7連勤＋勤務不可日に割り当て
        self.sv.add_day_off("鈴木", "2026-12-03", "unavailable")
        for day in range(1, 8):
            self.sv.assign_shift(f"2026-12-{day:02d}", "鈴木", "早番", "品出し")
        violations = self._read("check_rules", **{"from": "2026-12-01", "to": "2026-12-10"})
        rules = {v["rule"] for v in violations}
        self.assertTrue({"H2", "H4", "H5"} <= rules)

    def test_rush_and_support_request(self):
        w = Watcher(self.sv, self.reg)
        now = datetime(2026, 12, 4, 18, 30)
        # いつも 20件/30分 → 1.5倍=30件超で混雑
        self.sv.add_checkout_events([(now - timedelta(seconds=30 * i)).isoformat() for i in range(1, 36)])
        alerts = w.check_rush(now)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].kind, "rush")
        aid = alerts[0].actions[0]["id"]
        self.reg.confirm(aid, now)
        cnt = self.sv.con.execute("SELECT COUNT(*) FROM support_request").fetchone()[0]
        self.assertEqual(cnt, 1)

    def test_init_database_idempotent(self):
        init_database(self.db_path, zip_path=None, reset=False)
        tables = {
            r[0]
            for r in self.sv.con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertTrue({"index_doc", "index_chunk", "index_fts", "setting", "audit_log"} <= tables)


if __name__ == "__main__":
    unittest.main()

"""AIエージェントの試験。本物のAIは使わず、決まった返事をする偽物のAIで流れを確かめる。

実行：リポジトリの一番上で  python -m unittest discover -s agent/tests -t .
"""
from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timedelta

from agent.builtin_tools import build_registry
from agent.dialog import AI_DOWN_MESSAGE, MAX_TOOL_CALLS, Dialog
from agent.health import judge
from agent.llm_client import LLMError, LLMReply, ToolCall
from agent.stub_services import StubServices
from agent.support import forecast_day, is_rush

NOW = datetime(2026, 12, 1, 10, 0)


class FakeLLM:
    """決めておいた返事を順番に返す。"""
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def chat(self, messages, tools):
        self.seen.append(messages)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def call(name, **args):
    return LLMReply(tool_calls=[ToolCall(id=f"c_{name}", name=name, arguments=json.dumps(args, ensure_ascii=False))])


class DialogTest(unittest.TestCase):
    def setUp(self):
        self.sv = StubServices()
        self.reg = build_registry(self.sv)

    def test_read_tool_then_answer(self):
        llm = FakeLLM([call("search_index", query="金曜 レジ"), call("forecast_staffing", date="2026-12-04"),
                       LLMReply(content="12月4日の18時台は1人足りません（出どころ：2026-11-27 の記録）")])
        res = Dialog(llm, self.reg, auto_search=False).ask("今週の金曜、人は足りてる？", NOW)
        self.assertEqual(res.tools_used, ["search_index", "forecast_staffing"])
        self.assertIn("足りません", res.text)
        self.assertEqual(res.pending_actions, [])
        # システムプロンプトに今日の日付とインデックス検索の指示が入っている
        sys_msg = llm.seen[0][0]["content"]
        self.assertIn("2026-12-01", sys_msg)
        self.assertIn("search_index", sys_msg)

    def test_auto_search_and_calendar(self):
        llm = FakeLLM([LLMReply(content="連続勤務は6日までです（出どころ：勤務ルール）")])
        res = Dialog(llm, self.reg, auto_search=True).ask("連続勤務 何日まで", NOW)
        self.assertEqual(res.tools_used, ["search_index(自動)"])  # AIに頼まずプログラムが検索
        sent = llm.seen[0]
        self.assertIn("【参考：お店のルール・記録の検索結果", sent[-1]["content"])
        self.assertIn("勤務ルール", sent[-1]["content"])
        self.assertIn("来週 2026-12-07〜2026-12-13", sent[0]["content"])  # 日付の表（NOW=12/1）

    def test_update_tool_needs_confirm(self):
        llm = FakeLLM([call("request_support", date="2026-12-04", hour=18, staff_names=["佐藤", "鈴木"]),
                       LLMReply(content="応援の依頼を用意しました。確定してください。")])
        res = Dialog(llm, self.reg).ask("金曜18時に応援を頼んで", NOW)
        self.assertEqual(len(res.pending_actions), 1)
        self.assertEqual(self.sv.support_requests, [])  # 確定前は実行されない
        aid = res.pending_actions[0]["id"]
        self.reg.confirm(aid, NOW + timedelta(minutes=1))
        self.assertEqual(len(self.sv.support_requests), 1)
        self.assertEqual(self.reg.audit[-1]["source"], "ai")
        with self.assertRaises(ValueError):  # 2回は確定できない
            self.reg.confirm(aid, NOW + timedelta(minutes=2))

    def test_pending_expires_after_30min(self):
        llm = FakeLLM([call("add_day_off", staff_name="佐藤", date="2026-12-20", kind="wish"), LLMReply(content="ok")])
        res = Dialog(llm, self.reg).ask("佐藤さん20日休み", NOW)
        with self.assertRaises(ValueError):
            self.reg.confirm(res.pending_actions[0]["id"], NOW + timedelta(minutes=31))
        self.assertEqual(self.sv.day_offs, [])

    def test_cancel(self):
        llm = FakeLLM([call("add_day_off", staff_name="佐藤", date="2026-12-20", kind="wish"), LLMReply(content="ok")])
        res = Dialog(llm, self.reg).ask("佐藤さん20日休み", NOW)
        self.reg.cancel(res.pending_actions[0]["id"])
        with self.assertRaises(ValueError):
            self.reg.confirm(res.pending_actions[0]["id"], NOW)

    def test_bad_tool_retry_once(self):
        llm = FakeLLM([call("no_such_tool"), call("search_index", query="ルール"), LLMReply(content="連続勤務は6日までです")])
        res = Dialog(llm, self.reg).ask("ルールは？", NOW)
        self.assertEqual(res.text, "連続勤務は6日までです")
        llm2 = FakeLLM([call("no_such_tool"), call("get_shifts", to="2026-12-07")])  # 2回続けて不正
        res2 = Dialog(llm2, build_registry(StubServices()), auto_search=False).ask("シフト見せて", NOW)
        self.assertIn("うまく処理できませんでした", res2.text)

    def test_missing_arg_is_error(self):
        out = None
        llm = FakeLLM([call("get_shifts", to="2026-12-07"), LLMReply(content="期間を教えてください")])
        res = Dialog(llm, self.reg).ask("シフト", NOW)
        tool_msg = [m for m in llm.seen[1] if m["role"] == "tool"][0]
        out = json.loads(tool_msg["content"])
        self.assertFalse(out["ok"])
        self.assertIn("from", out["error"])
        self.assertEqual(res.text, "期間を教えてください")

    def test_tool_call_limit(self):
        replies = [call("search_index", query=f"q{i}") for i in range(MAX_TOOL_CALLS + 1)] + [LLMReply(content="まとめ")]
        res = Dialog(FakeLLM(replies), self.reg, auto_search=False).ask("いろいろ調べて", NOW)
        self.assertEqual(len(res.tools_used), MAX_TOOL_CALLS)
        self.assertEqual(res.text, "まとめ")

    def test_ai_down(self):
        res = Dialog(FakeLLM([LLMError("接続できない")]), self.reg).ask("こんにちは", NOW)
        self.assertTrue(res.ai_down)
        self.assertEqual(res.text, AI_DOWN_MESSAGE)


class WatcherTest(unittest.TestCase):
    def setUp(self):
        from agent.watcher import Watcher
        self.sv = StubServices()
        self.reg = build_registry(self.sv)
        self.w = Watcher(self.sv, self.reg)

    def test_absence(self):
        # 田中さんは 12/4 早番（9:00〜）。8:59 はまだ、開始時刻の 9:00 で通知
        self.assertEqual(self.w.check_absence(datetime(2026, 12, 4, 8, 59)), [])
        alerts = self.w.check_absence(datetime(2026, 12, 4, 9, 0))
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertIn("田中さん", a.message)
        self.assertNotIn("田中", a.candidates)
        self.assertEqual(len(a.actions), 1)
        self.assertEqual(self.sv.shifts[-1]["staff_name"], "田中")  # 確定前は何も変わらない
        self.reg.confirm(a.actions[0]["id"], datetime(2026, 12, 4, 9, 12))
        self.assertEqual(self.sv.shifts[-1]["staff_name"], a.candidates[0])
        self.assertEqual(self.w.check_absence(datetime(2026, 12, 4, 9, 20)), [])  # 同じ通知は1回だけ

    def test_no_absence_when_punched(self):
        self.sv.add_punch("田中", datetime(2026, 12, 4, 8, 55))
        self.assertEqual(self.w.check_absence(datetime(2026, 12, 4, 9, 30)), [])

    def test_rush(self):
        now = datetime(2026, 12, 4, 18, 30)  # 金曜18時台、いつもは30件
        self.sv.checkouts = [(now - timedelta(seconds=40 * i)).isoformat() for i in range(1, 41)]  # 30分以内に40件
        self.assertEqual(self.w.check_rush(now), [])  # 40件は 30×1.5=45 以下
        self.sv.checkouts += [(now - timedelta(seconds=30 + i)).isoformat() for i in range(10)]  # 50件
        alerts = self.w.check_rush(now)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].kind, "rush")
        self.assertEqual(self.sv.support_requests, [])  # 頼むのは確定後

    def test_shortage(self):
        alerts = self.w.check_shortage(datetime(2026, 12, 3, 10, 0), "2026-12-04")
        hours = sorted(a.basis["hour"] for a in alerts)
        self.assertEqual(hours, [17, 18, 19])
        self.assertTrue(all(a.actions for a in alerts))

    def test_health_stop(self):
        from agent.thermal import FakeThermal, check_in
        now = datetime(2026, 12, 4, 8, 55)
        d, temps = check_in("田中", FakeThermal(seed=1, fever={"田中": 38.2}))
        self.sv.add_health_check("田中", now, temps, d.result)
        alerts = self.w.check_health_stops(now)
        self.assertEqual(len(alerts), 1)
        self.assertIn("38", alerts[0].message)
        self.assertTrue(alerts[0].actions)


class MoreToolsTest(unittest.TestCase):
    def setUp(self):
        self.sv = StubServices()
        self.reg = build_registry(self.sv)

    def read(self, tool, **args):
        return self.reg.call(tool, json.dumps(args, ensure_ascii=False), NOW)["result"]

    def test_summarize_hours(self):
        self.sv.add_punch("田中", datetime(2026, 11, 2, 8, 55))
        self.sv.add_punch("田中", datetime(2026, 11, 2, 15, 5), "out")
        self.sv.add_punch("田中", datetime(2026, 11, 3, 9, 0))  # 退勤の打刻漏れ
        r = self.read("summarize_hours", month="2026-11", staff_name="田中さん")[0]
        self.assertEqual((r["days"], r["hours"], r["missing_out"]), (1, 6.2, 1))

    def test_ranking_and_compare(self):
        top = self.read("sales_ranking", **{"from": "2026-11-01", "to": "2026-11-30"})
        self.assertEqual(top[0]["product"], "唐揚げ弁当")
        bottom = self.read("sales_ranking", **{"from": "2026-11-01", "to": "2026-11-30", "order": "bottom", "limit": 1})
        self.assertEqual(len(bottom), 1)
        cmp = {r["product"]: r for r in self.read("compare_sales", **{"from": "2026-11-01", "to": "2026-11-30"})}
        self.assertEqual(cmp["幕の内弁当"]["diff"], (18 + 25 - 22) * 598)  # 前の月（10月）と比べる

    def test_check_rules(self):
        for d in range(1, 9):  # 8日連続
            self.sv.shifts.append({"date": f"2026-12-{d:02d}", "staff_name": "鈴木", "pattern_name": "早番"})
        self.sv.patterns["締め"] = ("17:00", "22:30")
        self.sv.shifts.append({"date": "2026-12-05", "staff_name": "高橋", "pattern_name": "遅番"})  # 22:00 終わりは問題なし
        self.sv.shifts.append({"date": "2026-12-06", "staff_name": "高橋", "pattern_name": "締め"})  # 18歳未満で22時以降
        self.sv.day_offs.append({"staff_name": "鈴木", "date": "2026-12-03", "kind": "unavailable"})
        rules = {r["rule"] for r in self.read("check_rules", **{"from": "2026-12-01", "to": "2026-12-10"})}
        self.assertTrue({"H2", "H3", "H5"} <= rules)  # 勤務不可日・週の上限(16h)・連勤
        h4 = [r for r in self.read("check_rules", **{"from": "2026-12-01", "to": "2026-12-10"}) if r["rule"] == "H4"]
        self.assertEqual([r["date"] for r in h4], ["2026-12-06"])

    def test_remove_and_fix_need_confirm(self):
        out = self.reg.call("remove_shift", json.dumps({"date": "2026-12-04", "staff_name": "田中", "pattern_name": "早番"}), NOW)
        self.assertEqual(len(self.sv.shifts), 1)  # 確定前は消えない
        self.reg.confirm(out["pending_action"], NOW)
        self.assertEqual(self.sv.shifts, [])
        self.sv.add_punch("佐藤", datetime(2026, 12, 2, 9, 20))
        out = self.reg.call("fix_attendance", json.dumps({"staff_name": "佐藤", "date": "2026-12-02", "kind": "in",
                                                          "time": "08:58", "reason": "打刻機の不具合"}, ensure_ascii=False), NOW)
        self.reg.confirm(out["pending_action"], NOW)
        self.assertEqual(self.sv.punches[0]["at"], "2026-12-02T08:58")
        self.assertEqual(self.sv.punch_revisions[0]["before"]["at"], "2026-12-02T09:20:00")


class ArgNormalizeTest(unittest.TestCase):
    def test_honorific_and_enum(self):
        sv = StubServices()
        reg = build_registry(sv)
        out = reg.call("add_day_off", json.dumps({"staff_name": "佐藤さん", "date": "2026-12-20", "kind": "wish"}), NOW)
        self.assertIn("佐藤 さん", out["summary"])
        from agent.tools import ToolArgError
        with self.assertRaises(ToolArgError):  # 選択肢にない値は AI にやり直させる
            reg.call("add_day_off", json.dumps({"staff_name": "佐藤", "date": "2026-12-20", "kind": "休み"}), NOW)
        out = reg.call("request_support", json.dumps({"date": "2026-12-04", "hour": 18, "staff_names": ["佐藤くん", "鈴木さん"]}), NOW)
        self.assertIn("佐藤・鈴木 さん", out["summary"])


class SupportTest(unittest.TestCase):
    def test_forecast(self):
        sales = {("2026-11-27", 18): 61000, ("2026-11-20", 18): 58000, ("2026-11-13", 18): 64000, ("2026-11-06", 18): 57000}
        fc = forecast_day(date(2026, 12, 4), [18, 19], sales, {18: 2}, sales_per_staff=20000)
        self.assertEqual(fc[0].avg_sales, 60000)
        self.assertEqual(fc[0].needed, 3)
        self.assertEqual(fc[0].short, 1)
        self.assertEqual(len(fc[0].basis), 4)
        self.assertEqual(fc[1].needed, 1)  # データがない時間帯は最低人数
        self.assertEqual(fc[1].basis, [])

    def test_forecast_yearly(self):
        from agent.support import forecast_day_yearly
        # ふつうの日：直近8週の同じ曜日の1日の合計の中央値 × 時間の割合
        t = date(2026, 12, 4)
        sales = {}
        for w, tot in zip(range(1, 9), [100, 100, 100, 40, 100, 100, 100, 100]):  # 4週前は雨（外れ）
            d = (t - timedelta(weeks=w)).isoformat()
            sales[(d, 17)] = tot * 400   # 17時は合計の4割
            sales[(d, 18)] = tot * 600   # 18時は6割
        fc = forecast_day_yearly(t, [17, 18], sales, {18: 2}, sales_per_staff=20000)
        self.assertEqual(fc[0].avg_sales, 40000)  # 外れの週に引っぱられない
        self.assertEqual(fc[1].avg_sales, 60000)
        self.assertEqual(fc[1].short, 1)

    def test_forecast_yearly_special_day(self):
        from agent.support import forecast_day_yearly
        # 年末は前の年の同じ日付。曜日の違いを直す（ふつうの日はどの曜日も同じ客数 → 係数1）
        t = date(2026, 12, 30)
        sales = {}
        for i in range(1, 800):
            d = (t - timedelta(days=i)).isoformat()
            sales[(d, 18)] = 50000
        sales[("2025-12-30", 18)] = 120000
        fc = forecast_day_yearly(t, [18], sales, {}, sales_per_staff=20000)
        self.assertEqual(fc[0].avg_sales, 120000)
        self.assertIn("2025-12-30", fc[0].basis)

    def test_forecast_yearly_fallback(self):
        from agent.support import forecast_day_yearly
        sales = {("2026-11-27", 18): 60000}
        fc = forecast_day_yearly(date(2026, 12, 4), [18], sales, {}, sales_per_staff=20000)
        self.assertEqual(fc[0].avg_sales, 60000)  # データが足りなければ過去4週

    def test_forecast_needs_setting(self):
        with self.assertRaises(ValueError):
            forecast_day(date(2026, 12, 4), [18], {}, {}, sales_per_staff=0)

    def test_rush(self):
        self.assertTrue(is_rush(16, 10))
        self.assertFalse(is_rush(15, 10))
        self.assertFalse(is_rush(5, 0))


class HealthTest(unittest.TestCase):
    def test_normal(self):
        self.assertEqual(judge(36.4).result, "ok")

    def test_retry_then_stop(self):
        self.assertEqual(judge(37.8).result, "retry")
        self.assertEqual(judge(37.6, retried=True).result, "stopped")
        self.assertEqual(judge(37.2, retried=True).result, "ok")

    def test_boundary(self):
        self.assertEqual(judge(37.5).result, "retry")
        self.assertEqual(judge(37.49).result, "ok")

    def test_self_report(self):
        self.assertEqual(judge(None).result, "ask_report")
        self.assertEqual(judge(None, self_report="熱がある").result, "stopped")
        self.assertEqual(judge(None, self_report="少し不調").result, "ok")
        with self.assertRaises(ValueError):
            judge(None, self_report="不明")


class ThermalTest(unittest.TestCase):
    def test_normal_staff_ok(self):
        from agent.thermal import FakeThermal, check_in
        d, temps = check_in("佐藤", FakeThermal(seed=1))
        self.assertEqual(d.result, "ok")
        self.assertTrue(all(36.0 <= t <= 36.9 for t in temps))

    def test_fever_staff_stopped_after_retry(self):
        from agent.thermal import FakeThermal, check_in
        d, temps = check_in("鈴木", FakeThermal(seed=1, fever={"鈴木": 38.1}))
        self.assertEqual(d.result, "stopped")
        self.assertEqual(len(temps), 2)  # 再測定している

    def test_camera_broken_asks_report(self):
        from agent.thermal import FakeThermal, check_in
        d, _ = check_in("佐藤", FakeThermal(unavailable=True))
        self.assertEqual(d.result, "ask_report")
        d, _ = check_in("佐藤", FakeThermal(unavailable=True), self_report="熱がある")
        self.assertEqual(d.result, "stopped")


if __name__ == "__main__":
    unittest.main()


class DropUnaskedNameTest(unittest.TestCase):
    """調べるだけのツールで、頼んだ文にない人の名前は外す（12/17 デモで見つけた答えもれ）"""

    def test_drop_and_keep(self):
        from agent.builtin_tools import build_registry
        from agent.dialog import _drop_unasked_name
        from agent.stub_services import StubServices
        reg = build_registry(StubServices())
        a = '{"from": "2026-12-04", "to": "2026-12-04", "staff_name": "佐藤"}'
        self.assertNotIn("staff_name", json.loads(_drop_unasked_name(reg, "get_shifts", a, "今日のシフトを見せて")))
        self.assertEqual(_drop_unasked_name(reg, "get_shifts", a, "佐藤さんの今日のシフトは？"), a)
        upd = '{"date": "2026-12-04", "staff_name": "佐藤", "pattern_name": "早番"}'
        self.assertEqual(_drop_unasked_name(reg, "assign_shift", upd, "その人を入れて"), upd)  # 更新は確認カードで止まるので触らない

"""システムプロンプト（詳細設計書 第8章 ＋ 第12章：インデックスを必ず検索する）。"""
from __future__ import annotations

from datetime import date, timedelta

WEEKDAYS = "月火水木金土日"


def calendar_hint(today: date) -> str:
    """日付の計算は AI にさせず、プログラムが表にして渡す。"""
    mon = today - timedelta(days=today.weekday())
    first = today.replace(day=1)
    prev_last = first - timedelta(days=1)
    nxt_first = (first + timedelta(days=32)).replace(day=1)
    rng = lambda a, b: f"{a.isoformat()}〜{b.isoformat()}"
    lines = [
        "【日付の表（この表の日付をそのまま使うこと）】",
        f"今日 {today.isoformat()}（{WEEKDAYS[today.weekday()]}）、昨日 {(today - timedelta(days=1)).isoformat()}、"
        f"おととい {(today - timedelta(days=2)).isoformat()}、明日 {(today + timedelta(days=1)).isoformat()}",
        f"今週（月〜日）{rng(mon, mon + timedelta(days=6))}、来週 {rng(mon + timedelta(days=7), mon + timedelta(days=13))}、"
        f"先週 {rng(mon - timedelta(days=7), mon - timedelta(days=1))}",
        f"今月 {rng(first, nxt_first - timedelta(days=1))}（今日まで {rng(first, today)}）、"
        f"先月 {rng(prev_last.replace(day=1), prev_last)}",
        "今週と来週の曜日：" + "、".join(
            f"{'今週' if i < 7 else '来週'}{WEEKDAYS[i % 7]} {(mon + timedelta(days=i)).isoformat()}" for i in range(14)),
    ]
    return "\n".join(lines)


def system_prompt(today: date, store_hours: str, calendar: bool = False, auto_search: bool = False) -> str:
    return "\n".join(([calendar_hint(today)] if calendar else []) + [
        "あなたは店長を手伝う、シフト・勤怠・売上・応援のアシスタントです。",
        f"今日は {today.isoformat()}（{WEEKDAYS[today.weekday()]}）、営業時間は {store_hours} です。",
        ("お店の記録とルールの検索結果は【検索結果】として渡します。使ったときは出どころ（日付・文書名）を添えてください。"
         if auto_search else
         "答える前に、必ず search_index でお店の記録とルールを検索し、答えに出どころ（日付・文書名）を添えてください。"),
        "数字・氏名・日付は、ツールの結果だけを使ってください。推測で答えず、分からなければ聞き返してください。",
        ("「来週」「金曜」などは、上の日付の表から日付（YYYY-MM-DD）を選んでツールを呼んでください。" if calendar else
         "「来週」「金曜」などは、具体的な日付（YYYY-MM-DD）に直してからツールを呼んでください。"),
        "登録・変更・送信は更新ツールを使います。確定するのは店長です。確定前に「完了した」と言わないでください。",
        "日本語で、短く答えてください。",
    ])

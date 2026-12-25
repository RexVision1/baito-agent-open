"""体調不良者の出勤ストップの判断（チャレンジ目標、要件定義書 12.3、詳細設計書 12.4）。

AI には任せず、決まった手順で判定する。最後に出勤を認めるかは店長が決める。
"""
from __future__ import annotations

from dataclasses import dataclass

SELF_REPORTS = ("元気", "少し不調", "熱がある")


@dataclass
class HealthDecision:
    result: str        # "ok" / "retry" / "stopped" / "ask_report"
    message: str       # 打刻画面に出す文


def judge(temp_c: float | None, retried: bool = False, self_report: str | None = None,
          threshold: float = 37.5) -> HealthDecision:
    """1回目が基準以上 → もう一度測る。2回目も基準以上 → 停止。

    カメラの値がないときは本人の申告で判断する。「熱がある」なら停止。
    """
    if temp_c is None:
        if self_report is None:
            return HealthDecision("ask_report", "体調を選んでください（元気／少し不調／熱がある）")
        if self_report not in SELF_REPORTS:
            raise ValueError(f"申告の値が不正です: {self_report}")
        if self_report == "熱がある":
            return HealthDecision("stopped", "今日は出勤できません。店長に連絡してください。")
        return HealthDecision("ok", "打刻しました。")
    if temp_c < threshold:
        return HealthDecision("ok", "打刻しました。")
    if not retried:
        return HealthDecision("retry", "もう一度測ります。30秒ほど待ってから、カメラの前に立ってください。")
    return HealthDecision("stopped", "体温が高めです。今日は出勤できません。店長に連絡してください。")

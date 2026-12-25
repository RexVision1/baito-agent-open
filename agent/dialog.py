"""1回の対話の流れ（基本設計書 第7章、詳細設計書 第8章）。

1. 直近10往復とシステムプロンプト、ツール定義を AI に送る
2. ツール呼び出しがあれば実行して結果を返し、再送（1回の発言で最大5回）
3. ツール名・引数が不正なら、エラーを返して1回だけやり直させる
4. 最終応答文と、作られた確認カード（操作案）を返す
5. AI が応答しないときは、画面から操作するよう案内する
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .llm_client import LLMClient, LLMError
from .prompts import system_prompt
from .tools import READ, ToolArgError, ToolRegistry

MAX_TOOL_CALLS = 5
MAX_HISTORY_TURNS = 10
AI_DOWN_MESSAGE = "AIが応答しません。画面から操作してください。"


@dataclass
class DialogResult:
    text: str
    pending_actions: list[dict[str, Any]] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    ai_down: bool = False


class Dialog:
    def __init__(self, llm: LLMClient, registry: ToolRegistry, store_hours: str = "09:00〜22:00",
                 calendar: bool = True, auto_search: bool = True):
        self.llm = llm
        self.registry = registry
        self.store_hours = store_hours
        self.calendar = calendar        # 日付の表をプログラムが渡す（AIに日付の計算をさせない）
        self.auto_search = auto_search  # 検索はAIに頼まず、プログラムが必ず先に行う
        self.history: list[dict[str, Any]] = []  # 当日分の user/assistant のやり取り

    def _messages(self, today: date) -> list[dict[str, Any]]:
        recent = self.history[-MAX_HISTORY_TURNS * 2:]
        return [{"role": "system", "content": system_prompt(today, self.store_hours, self.calendar, self.auto_search)}] + recent

    def ask(self, user_text: str, now: datetime | None = None) -> DialogResult:
        now = now or datetime.now()
        self.history.append({"role": "user", "content": user_text})
        msgs = self._messages(now.date())
        result = DialogResult(text="")
        if self.auto_search and "search_index" in self.registry.tools:
            found = self.registry.call("search_index", json.dumps({"query": user_text}, ensure_ascii=False), now)
            result.tools_used.append("search_index(自動)")
            hits = found.get("result", [])
            if hits:  # 見つかったときだけ添える（空の結果で AI がツールを呼ばずに答えないように）
                msgs[-1] = {"role": "user", "content": user_text + "\n\n【参考：お店のルール・記録の検索結果。"
                            "シフト・勤怠・売上などの数字は、これに頼らず必ずツールで調べること】" +
                            json.dumps(hits, ensure_ascii=False)}
        calls_left = MAX_TOOL_CALLS
        retried = False
        while True:
            try:
                reply = self.llm.chat(msgs, self.registry.schemas())
            except LLMError:
                result.text, result.ai_down = AI_DOWN_MESSAGE, True
                return result
            if not reply.tool_calls:
                result.text = reply.content
                break
            msgs.append({"role": "assistant", "content": reply.content, "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                for c in reply.tool_calls]})
            bad = False
            for c in reply.tool_calls:
                if calls_left <= 0:
                    out = {"ok": False, "error": "ツールの呼び出し回数の上限です。今ある情報で答えてください。"}
                else:
                    calls_left -= 1
                    try:
                        out = self.registry.call(c.name, _drop_unasked_name(self.registry, c.name, c.arguments, user_text), now)
                        result.tools_used.append(c.name)
                        if "pending_action" in out:
                            result.pending_actions.append(
                                {"id": out["pending_action"], "summary": out["summary"]})
                    except ToolArgError as e:
                        out = {"ok": False, "error": str(e)}
                        bad = True
                msgs.append({"role": "tool", "tool_call_id": c.id, "content": json.dumps(out, ensure_ascii=False)})
            if bad:
                if retried:  # やり直しは1回だけ
                    result.text = "うまく処理できませんでした。言い方を変えるか、画面から操作してください。"
                    break
                retried = True
        if result.pending_actions:  # まだ確定していないのに「確定しました」と言わせない。文はプログラムが決める
            result.text = "\n".join(p["summary"] for p in result.pending_actions) + \
                "\nまだ確定していません。よければ「確定」を押してください。"
        self.history.append({"role": "assistant", "content": result.text})
        return result


def _drop_unasked_name(registry, name: str, arguments: str, user_text: str) -> str:
    """調べるだけのツールで、頼んだ文に出てこない人の名前が付いていたら外す。
    （前の会話に引きずられて「今日のシフト」を1人分だけ調べるのを防ぐ。12/17 デモで見つけた）"""
    tool = registry.tools.get(name)
    if tool is None or tool.kind != READ:
        return arguments
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return arguments
    if not isinstance(args, dict) or not args.get("staff_name"):
        return arguments
    if str(args["staff_name"]).removesuffix("さん") in user_text:
        return arguments
    args.pop("staff_name")
    return json.dumps(args, ensure_ascii=False)

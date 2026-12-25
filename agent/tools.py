"""AI が使うツールの登録と実行。

基本設計書 第7章／詳細設計書 第8章・第12章：
- 参照ツール：すぐ実行して結果を AI に返す
- 更新ツール：実行せず「操作案（pending_action）」として保存し、店長が確定したときだけ実行する
- 体調による出勤の停止はプログラムが行い、AI には任せない（ツールを用意しない）
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

READ = "参照"
UPDATE = "更新"


HONORIFICS = ("さん", "くん", "君", "ちゃん", "様")


def strip_honorific(name: str) -> str:
    """「佐藤さん」→「佐藤」。名前の解決はツール側で行う（詳細設計書 第8章）。"""
    name = name.strip()
    for h in HONORIFICS:
        if name.endswith(h) and len(name) > len(h):
            return name[: -len(h)]
    return name


class ToolArgError(Exception):
    """引数が足りない・型が違うなど、AI に直させたいエラー。"""


@dataclass
class Tool:
    name: str
    kind: str  # READ / UPDATE
    description: str
    params: dict[str, dict[str, Any]]  # JSON Schema の properties
    required: list[str]
    func: Callable[..., Any]
    summary: Callable[[dict[str, Any]], str] | None = None  # 更新ツールの確認カードの文

    def schema(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name,
            "description": f"[{self.kind}] {self.description}",
            "parameters": {"type": "object", "properties": self.params, "required": self.required},
        }}


@dataclass
class PendingAction:
    id: str
    tool: str
    args: dict[str, Any]
    summary: str
    expires_at: datetime
    status: str = "waiting"  # waiting / done / cancelled / expired


@dataclass
class ToolRegistry:
    tools: dict[str, Tool] = field(default_factory=dict)
    pending: dict[str, PendingAction] = field(default_factory=dict)
    audit: list[dict[str, Any]] = field(default_factory=list)
    pending_ttl: timedelta = timedelta(minutes=30)

    def add(self, tool: Tool) -> None:
        self.tools[tool.name] = tool

    def schemas(self) -> list[dict[str, Any]]:
        return [t.schema() for t in self.tools.values()]

    def _parse(self, tool: Tool, arguments: str) -> dict[str, Any]:
        try:
            args = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError as e:
            raise ToolArgError(f"引数のJSONが不正です: {e}") from e
        if not isinstance(args, dict):
            raise ToolArgError("引数はオブジェクトで渡してください")
        missing = [k for k in tool.required if k not in args or args[k] in (None, "")]
        if missing:
            raise ToolArgError(f"必須の引数がありません: {', '.join(missing)}")
        unknown = [k for k in args if k not in tool.params]
        if unknown:
            raise ToolArgError(f"知らない引数です: {', '.join(unknown)}")
        for k, v in list(args.items()):
            if k.endswith("name") and isinstance(v, str):
                args[k] = strip_honorific(v)
            elif k.endswith("names") and isinstance(v, list):
                args[k] = [strip_honorific(x) for x in v if isinstance(x, str)]
            allowed = tool.params[k].get("enum")
            if allowed and args[k] not in allowed:
                raise ToolArgError(f"{k} は {' / '.join(allowed)} のどれかにしてください（受け取った値: {args[k]}）")
        return args

    def call(self, name: str, arguments: str, now: datetime) -> dict[str, Any]:
        """AI からの呼び出し。戻り値は AI に返す JSON（dict）。"""
        tool = self.tools.get(name)
        if tool is None:
            raise ToolArgError(f"そのツールはありません: {name}（使えるもの: {', '.join(self.tools)}）")
        args = self._parse(tool, arguments)
        if tool.kind == READ:
            return {"ok": True, "result": tool.func(**args)}
        # 更新ツール：ここで検証だけ行い、実行はしない
        summary = tool.summary(args) if tool.summary else f"{tool.name} を実行します: {args}"
        pa = PendingAction(id=uuid.uuid4().hex[:12], tool=name, args=args, summary=summary,
                           expires_at=now + self.pending_ttl)
        self.pending[pa.id] = pa
        return {"ok": True, "pending_action": pa.id, "summary": summary,
                "note": "店長の確定待ちです。まだ実行されていません。完了したと言わないでください。"}

    def confirm(self, action_id: str, now: datetime) -> Any:
        """店長が確定ボタンを押したとき。実行の直前に再検証する。"""
        pa = self.pending.get(action_id)
        if pa is None or pa.status != "waiting":
            raise ValueError("この操作案は確定できません（存在しないか、処理済み）")
        if now > pa.expires_at:
            pa.status = "expired"
            raise ValueError("この操作案は30分を過ぎたため無効です。もう一度AIに依頼してください")
        tool = self.tools[pa.tool]
        self._parse(tool, json.dumps(pa.args))  # 再検証
        result = tool.func(**pa.args)
        pa.status = "done"
        self.audit.append({"at": now.isoformat(), "source": "ai", "action": pa.tool, "detail": pa.args})
        return result

    def cancel(self, action_id: str) -> None:
        pa = self.pending.get(action_id)
        if pa and pa.status == "waiting":
            pa.status = "cancelled"

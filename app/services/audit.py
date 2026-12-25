"""操作履歴（audit_log）。データを変える操作はすべてここで記録する。"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app.models.common import AuditLog


def record(db: Session, actor: str, source: str, action: str, target: str | None = None,
           detail: dict | None = None) -> None:
    db.add(AuditLog(actor=actor, source=source, action=action, target=target,
                    detail=None if detail is None else json.dumps(detail, ensure_ascii=False)))

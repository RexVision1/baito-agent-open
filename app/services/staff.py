"""スタッフの管理（S-01 のうち、打刻に必要な氏名・スタッフ番号・暗証番号・有効/無効）。"""

from __future__ import annotations

import re

import bcrypt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.attendance import FaceEmbedding
from app.models.staff import Staff
from app.services import audit

NAME_MAX = 40
PIN_RE = re.compile(r"^\d{4,6}$")


class StaffError(ValueError):
    """入力の誤り。メッセージはそのまま画面に出す。"""


def hash_pin(pin: str) -> str:
    if not PIN_RE.match(pin or ""):
        raise StaffError("暗証番号は4〜6桁の数字にしてください")
    return bcrypt.hashpw(pin.encode(), bcrypt.gensalt()).decode()


def check_pin(staff: Staff, pin: str) -> bool:
    if not staff.pin_hash or not pin:
        return False
    return bcrypt.checkpw(pin.encode(), staff.pin_hash.encode())


def _clean(name: str, staff_no: str) -> tuple[str, str]:
    name, staff_no = (name or "").strip(), (staff_no or "").strip()
    if not name or len(name) > NAME_MAX:
        raise StaffError(f"氏名は1〜{NAME_MAX}文字で入力してください")
    if not staff_no or len(staff_no) > 20:
        raise StaffError("スタッフ番号は1〜20文字で入力してください")
    return name, staff_no


def list_staff(db: Session, active_only: bool = False) -> list[Staff]:
    q = select(Staff).order_by(Staff.active.desc(), Staff.staff_no)
    if active_only:
        q = q.where(Staff.active == 1)
    return list(db.scalars(q))


def get_staff(db: Session, staff_id: int) -> Staff:
    staff = db.get(Staff, staff_id)
    if staff is None:
        raise StaffError("スタッフが見つかりません")
    return staff


def face_counts(db: Session) -> dict[int, int]:
    """スタッフごとの顔の登録件数。"""
    rows = db.execute(select(FaceEmbedding.staff_id, func.count()).group_by(FaceEmbedding.staff_id))
    return {sid: n for sid, n in rows}


def create_staff(db: Session, name: str, staff_no: str, pin: str | None, actor: str) -> Staff:
    name, staff_no = _clean(name, staff_no)
    if db.scalar(select(Staff).where(Staff.staff_no == staff_no)):
        raise StaffError(f"スタッフ番号 {staff_no} はすでに使われています")
    staff = Staff(name=name, staff_no=staff_no, pin_hash=hash_pin(pin) if pin else None)
    db.add(staff)
    db.flush()
    audit.record(db, actor, "screen", "staff.create", f"staff:{staff.id}",
                 {"name": name, "staff_no": staff_no, "pin": "設定" if pin else "なし"})
    return staff


def update_staff(db: Session, staff: Staff, name: str, staff_no: str, active: bool, actor: str) -> None:
    name, staff_no = _clean(name, staff_no)
    other = db.scalar(select(Staff).where(Staff.staff_no == staff_no, Staff.id != staff.id))
    if other:
        raise StaffError(f"スタッフ番号 {staff_no} はすでに使われています")
    before = {"name": staff.name, "staff_no": staff.staff_no, "active": staff.active}
    staff.name, staff.staff_no, staff.active = name, staff_no, int(active)
    after = {"name": staff.name, "staff_no": staff.staff_no, "active": staff.active}
    if before != after:
        audit.record(db, actor, "screen", "staff.update", f"staff:{staff.id}", {"before": before, "after": after})


def set_pin(db: Session, staff: Staff, pin: str, actor: str) -> None:
    """暗証番号の再設定（本人が忘れたときに店長が行う）。ロックも解除する。"""
    staff.pin_hash = hash_pin(pin)
    staff.pin_failed = 0
    staff.pin_locked_until = None
    audit.record(db, actor, "screen", "staff.pin_reset", f"staff:{staff.id}")

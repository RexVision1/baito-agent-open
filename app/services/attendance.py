"""打刻（K-01 暗証番号、K-02 顔認証の確定後の記録）。詳細設計書 6章。

どの方法でも同じ punch レコードを作る。遅刻・早退などの判定は保存せず、表示のときにシフトと突き合わせる
（シフトとの照合 K-04 は勤怠の本体側で作る）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_setting, iso, now, parse_iso
from app.models.attendance import Punch
from app.models.staff import Staff
from app.services import audit
from app.services.staff import check_pin

KINDS = {"in": "出勤", "out": "退勤", "break_start": "休憩開始", "break_end": "休憩終了"}
METHODS = {"pin": "暗証番号", "face": "顔認証", "manual": "店長修正"}

# 直前の打刻がこの種別のときだけ、次の打刻の順序が正しい（それ以外は「確認が必要」）
VALID_AFTER: dict[str, set[str | None]] = {
    "in": {None, "out"},
    "out": {"in", "break_end"},
    "break_start": {"in", "break_end"},
    "break_end": {"break_start"},
}
# 直前の打刻として見る範囲（日またぎの勤務も1回の勤務として扱う）
SHIFT_WINDOW = timedelta(hours=16)


class PunchError(Exception):
    """打刻できないとき。メッセージはそのまま打刻画面に出す。"""


@dataclass
class PunchResult:
    staff_name: str
    kind: str
    at: str
    method: str
    duplicated: bool     # 3分以内の同じ打刻を返した
    needs_review: bool   # 順序がおかしい（店長の確認が必要）

    def to_dict(self) -> dict:
        dt = parse_iso(self.at)
        return {"staff_name": self.staff_name, "kind": self.kind, "kind_label": KINDS[self.kind],
                "at": self.at, "time": dt.strftime("%H:%M"), "method": self.method,
                "duplicated": self.duplicated, "needs_review": self.needs_review}


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise PunchError("打刻の種別が正しくありません")


def verify_pin(db: Session, staff: Staff, pin: str, at: datetime | None = None) -> None:
    """暗証番号を照合する。5回続けて間違えると5分ロック（設定で変更可）。成功したら失敗回数を0に戻す。"""
    at = at or now()
    if staff.pin_locked_until and parse_iso(staff.pin_locked_until) > at:
        remain = parse_iso(staff.pin_locked_until) - at
        minutes = max(1, int(remain.total_seconds() + 59) // 60)
        raise PunchError(f"暗証番号を続けて間違えたため、ロックしています。{minutes}分後にもう一度お試しください")
    if not staff.pin_hash:
        raise PunchError("暗証番号が登録されていません。店長に設定してもらってください")
    if check_pin(staff, pin):
        staff.pin_failed = 0
        staff.pin_locked_until = None
        return
    max_failures = int(get_setting(db, "kiosk.pin_max_failures"))
    staff.pin_failed = (staff.pin_failed or 0) + 1
    if staff.pin_failed >= max_failures:
        staff.pin_failed = 0
        staff.pin_locked_until = iso(at + timedelta(minutes=int(get_setting(db, "kiosk.pin_lock_min"))))
        audit.record(db, staff.name, "kiosk", "pin.locked", f"staff:{staff.id}")
        raise PunchError(f"暗証番号を{max_failures}回続けて間違えたため、ロックしました。"
                         f"{get_setting(db, 'kiosk.pin_lock_min')}分後にもう一度お試しください")
    raise PunchError(f"暗証番号が違います（残り{max_failures - staff.pin_failed}回）")


def record_punch(db: Session, staff: Staff, kind: str, method: str, device_id: int | None,
                 at: datetime | None = None) -> PunchResult:
    _check_kind(kind)
    if not staff.active:
        raise PunchError("このスタッフは無効になっています")
    at = at or now()

    # 二重打刻の防止：同じ種別の打刻が3分以内にあれば、新しく作らずにそれを返す
    since = iso(at - timedelta(minutes=int(get_setting(db, "kiosk.double_punch_min"))))
    dup = db.scalar(select(Punch).where(Punch.staff_id == staff.id, Punch.kind == kind, Punch.voided == 0,
                                        Punch.at >= since).order_by(Punch.at.desc()))
    if dup is not None:
        return PunchResult(staff.name, kind, dup.at, dup.method, True, bool(dup.needs_review))

    # 順序のチェック：出勤なしの退勤なども記録はして、「確認が必要」を付ける
    last = db.scalar(select(Punch).where(Punch.staff_id == staff.id, Punch.voided == 0,
                                         Punch.at >= iso(at - SHIFT_WINDOW), Punch.at <= iso(at))
                     .order_by(Punch.at.desc()))
    needs_review = (last.kind if last else None) not in VALID_AFTER[kind]

    punch = Punch(staff_id=staff.id, at=iso(at), kind=kind, method=method, device_id=device_id,
                  needs_review=int(needs_review))
    db.add(punch)
    db.flush()
    return PunchResult(staff.name, kind, punch.at, method, False, needs_review)


def punch_by_pin(db: Session, staff_id: int, pin: str, kind: str, device_id: int | None) -> PunchResult:
    _check_kind(kind)
    staff = db.get(Staff, staff_id)
    if staff is None or not staff.active:
        raise PunchError("スタッフが見つかりません")
    verify_pin(db, staff, pin)
    return record_punch(db, staff, kind, "pin", device_id)


def list_punches(db: Session, day: str) -> list[tuple[Punch, Staff]]:
    """その日（日本時間）の打刻一覧（新しい順）。"""
    start = datetime.fromisoformat(day).replace(tzinfo=now().tzinfo)
    rows = db.execute(select(Punch, Staff).join(Staff, Staff.id == Punch.staff_id)
                      .where(Punch.at >= iso(start), Punch.at < iso(start + timedelta(days=1)))
                      .order_by(Punch.at.desc()))
    return [(p, s) for p, s in rows]

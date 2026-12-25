"""サービス層の試験（打刻・暗証番号・顔の登録と照合）。"""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pytest
from sqlalchemy import select

from app.config import now, set_setting
from app.models.attendance import FaceEmbedding, Punch
from app.services.attendance import PunchError, punch_by_pin, record_punch, verify_pin
from app.services.face import FaceError, Gallery, best_match
from app.services.face_engine import has_blink
from app.services.staff import StaffError, create_staff, set_pin
from tests.conftest import blink_frames, make_image


def staff(db, no="001", name="佐藤", pin="1234"):
    return create_staff(db, name, no, pin, "店長")


# ---------------------------------------------------------------- まばたき・照合

@pytest.mark.parametrize("states, expected", [
    ([True, False, True], True),
    ([True, None, False, False, True], True),
    ([True, True, True], False),                 # 閉じていない
    ([False, True], False),                      # 開→閉→開 になっていない
    ([True, False, False], False),               # 開き直していない
    ([True, False, False, False, False, True], False),  # 長く閉じている（目を閉じた写真の出し入れ）
    ([None, None], False),
])
def test_has_blink(states, expected):
    assert has_blink(states) is expected


def unit(v):
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v)


def test_best_match_threshold_and_margin():
    g = Gallery(np.array([1, 1, 2]), np.stack([unit([1, 0, 0]), unit([1, 0.1, 0]), unit([0, 1, 0])]))
    assert best_match(unit([1, 0.05, 0]), g, 0.45, 0.05)[0] == 1
    assert best_match(unit([0, 0, 1]), g, 0.45, 0.05)[0] is None           # しきい値未満
    assert best_match(unit([0.9, 1, 0]), g, 0.45, 0.05)[0] is None         # 2人に同じくらい似ている
    assert best_match(unit([1, 0, 0]), Gallery(np.zeros(0), np.zeros((0, 3))), 0.45, 0.05) == (None, None)


# ---------------------------------------------------------------- 暗証番号・打刻

def test_pin_rules(db):
    with pytest.raises(StaffError):
        staff(db, pin="12")
    s = staff(db)
    verify_pin(db, s, "1234")
    with pytest.raises(PunchError, match="残り4回"):
        verify_pin(db, s, "0000")
    verify_pin(db, s, "1234")
    assert s.pin_failed == 0


def test_pin_lock_after_five_failures(db):
    s = staff(db)
    for _ in range(4):
        with pytest.raises(PunchError, match="違います"):
            verify_pin(db, s, "0000")
    with pytest.raises(PunchError, match="ロックしました"):
        verify_pin(db, s, "0000")
    with pytest.raises(PunchError, match="ロックしています"):
        verify_pin(db, s, "1234")  # 正しくてもロック中は通さない
    verify_pin(db, s, "1234", at=now() + timedelta(minutes=6))
    set_pin(db, s, "5678", "店長")
    verify_pin(db, s, "5678")


def test_double_punch_and_order(db):
    s = staff(db)
    t = now()
    r1 = record_punch(db, s, "in", "pin", None, at=t)
    assert not r1.duplicated and not r1.needs_review
    r2 = record_punch(db, s, "in", "face", None, at=t + timedelta(minutes=2))
    assert r2.duplicated and r2.at == r1.at
    assert record_punch(db, s, "break_end", "pin", None, at=t + timedelta(minutes=10)).needs_review
    assert not record_punch(db, s, "out", "pin", None, at=t + timedelta(hours=5)).needs_review
    assert len(db.scalars(select(Punch)).all()) == 3


def test_out_without_in_needs_review(db):
    s = staff(db)
    assert record_punch(db, s, "out", "pin", None).needs_review


def test_punch_by_pin_rejects_inactive_and_bad_kind(db):
    s = staff(db)
    with pytest.raises(PunchError):
        punch_by_pin(db, s.id, "1234", "lunch", None)
    s.active = 0
    with pytest.raises(PunchError):
        punch_by_pin(db, s.id, "1234", "in", None)


# ---------------------------------------------------------------- 顔の登録・照合

def test_register_requires_consent_and_image_count(app, db):
    face = app.state.face
    s = staff(db)
    with pytest.raises(FaceError, match="同意"):
        face.register(db, s, [make_image(1)] * 3, False, "店長")
    with pytest.raises(FaceError, match="3〜5枚"):
        face.register(db, s, [make_image(1)] * 2, True, "店長")
    with pytest.raises(FaceError, match="2枚目: 顔が見つかりません"):
        face.register(db, s, [make_image(1), make_image(0), make_image(1)], True, "店長")
    with pytest.raises(FaceError, match="複数の人"):
        face.register(db, s, [make_image(1, faces=2)] * 3, True, "店長")


def test_register_stores_encrypted_features_and_replaces(app, db):
    face = app.state.face
    s = staff(db)
    assert face.register(db, s, [make_image(1)] * 4, True, "店長") == 4
    assert face.register(db, s, [make_image(1)] * 3, True, "店長") == 3  # 登録し直すと置き換わる
    rows = db.scalars(select(FaceEmbedding)).all()
    assert len(rows) == 3 and all(r.consented_at and r.model == "fake" for r in rows)
    plain = face.engine.embed(np.zeros((1, 1, 3), np.uint8) + 1, None).tobytes()
    assert all(plain not in r.vector for r in rows)  # 平文の特徴量は入っていない


def test_identify(app, db):
    face = app.state.face
    a, b = staff(db, "001", "佐藤"), staff(db, "002", "田中")
    assert face.identify(db, blink_frames(1)).status == "no_registered"
    face.register(db, a, [make_image(1)] * 3, True, "店長")
    face.register(db, b, [make_image(2)] * 3, True, "店長")

    r = face.identify(db, blink_frames(1))
    assert (r.status, r.staff_id, r.staff_name) == ("ok", a.id, "佐藤")
    assert face.identify(db, blink_frames(2)).staff_id == b.id
    assert face.identify(db, blink_frames(3)).status == "no_match"            # 登録していない人
    assert face.identify(db, [make_image(1)] * 5).status == "no_blink"        # 写真（まばたきなし）
    assert face.identify(db, [make_image(0)] * 5).status == "no_face"
    assert face.identify(db, [make_image(1, s, faces=2) for s in (True, False, True)]).status == "multiple"

    set_setting(db, "attendance.face_liveness", False)
    assert face.identify(db, [make_image(1)] * 2).status == "ok"

    b.active = 0  # 無効にしたスタッフとは照合しない
    assert face.identify(db, blink_frames(2)).status == "no_match"

    face.delete(db, a, "店長")
    assert face.identify(db, blink_frames(1)).status == "no_registered"

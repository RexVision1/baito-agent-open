"""本物のモデルを読み込めるかの試験。models/ にモデルがないときは飛ばす（Git にはモデルを上げないため）。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from app.config import load_settings
from app.services.face_engine import DetectedFace, FaceEngine

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("kind, model, dim", [("arcface", "w600k_r50.onnx", 512), ("sface", "face_sface.onnx", 128)])
def test_real_model_loads(kind, model, dim):
    det, rec = ROOT / "models/face_yunet.onnx", ROOT / "models" / model
    if not (det.is_file() and rec.is_file()):
        pytest.skip(f"models/ に {model} がありません")
    e = FaceEngine(kind, det, rec)
    img = np.full((480, 640, 3), 128, np.uint8)
    assert e.detect(img)[1] == []
    lm = np.array([[250, 200], [390, 200], [320, 260], [270, 320], [370, 320]], np.float32)
    face = DetectedFace((200, 120, 240, 280), lm, 0.9, np.array([200, 120, 240, 280, *lm.reshape(-1), 0.9], np.float32))
    v = e.embed(img, face)
    assert v.shape == (dim,) and abs(float(np.linalg.norm(v)) - 1) < 1e-3


def test_settings_toml_points_to_arcface():
    s = load_settings(ROOT / "settings.toml")
    assert s.face_engine == "arcface" and s.recognizer_model.name == "w600k_r50.onnx"

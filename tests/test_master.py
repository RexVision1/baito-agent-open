"""マスタ管理の API と入力の読み取りの試験。"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.services.parse import parse_bool, parse_date, parse_time, parse_weekday, parse_weekdays


@pytest.mark.parametrize("v, expected", [("2026/12/1", "2026-12-01"), ("2026-12-01", "2026-12-01"),
                                         (datetime(2026, 12, 1, 0, 0), "2026-12-01"), (date(2026, 1, 2), "2026-01-02")])
def test_parse_date(v, expected):
    assert parse_date(v) == expected


@pytest.mark.parametrize("v, expected", [("9:00", "09:00"), ("09:05", "09:05"), ("900", "09:00"), ("21：30", "21:30"),
                                         (time(8, 30), "08:30")])
def test_parse_time(v, expected):
    assert parse_time(v) == expected


def test_parse_misc():
    assert parse_weekdays("月,水,金") == "0,2,4" and parse_weekdays("土日") == "5,6" and parse_weekdays("") == ""
    assert parse_weekday("土曜日") == 5
    assert parse_bool("はい") and not parse_bool("いいえ") and parse_bool("", default=True)
    for bad, fn in (("25:00", parse_time), ("2026/13/01", parse_date), ("月x", parse_weekdays), ("たぶん", parse_bool)):
        with pytest.raises(ValueError):
            fn(bad)


def test_master_api(admin):
    assert admin.post("/api/admin/tasks", json={"name": "レジ"}).status_code == 200
    assert admin.post("/api/admin/tasks", json={"name": "レジ"}).status_code == 400
    p = admin.post("/api/admin/patterns", json={"name": "早番", "start_time": "8:30", "end_time": "14:00",
                                                 "break_minutes": 45}).json()
    assert p["start_time"] == "08:30"
    assert admin.post("/api/admin/patterns", json={"name": "x", "start_time": "25:00", "end_time": "1:00"}).status_code == 400
    p2 = admin.put(f"/api/admin/patterns/{p['id']}", json={"name": "早番", "start_time": "9:00", "end_time": "14:00"}).json()
    assert p2["start_time"] == "09:00"

    tid = admin.get("/api/admin/tasks").json()[0]["id"]
    r = admin.post("/api/admin/requirements", json={"weekday": 5, "pattern_id": p["id"], "task_id": tid, "required": 2})
    assert r.json()["weekday_label"] == "土"
    admin.put("/api/admin/requirements", json={"weekday": 5, "pattern_id": p["id"], "task_id": tid, "required": 3})
    assert [x["required"] for x in admin.get("/api/admin/requirements").json()] == [3]

    sid = admin.post("/api/admin/staff", json={"name": "佐藤", "staff_no": "S001", "available_weekdays": "月,火",
                                                "skills": ["レジ", "品出し"], "is_minor": True}).json()["id"]
    st = admin.get("/api/admin/staff").json()[0]
    assert st["available_weekdays"] == "月,火" and st["skills"] == ["レジ", "品出し"] and st["is_minor"]
    # 勤務条件を送らなければ変えない
    admin.put(f"/api/admin/staff/{sid}", json={"name": "佐藤 一郎", "staff_no": "S001"})
    assert admin.get("/api/admin/staff").json()[0]["skills"] == ["レジ", "品出し"]

    d = admin.post("/api/admin/day-offs", json={"staff_id": sid, "date": "2026/12/24"}).json()
    assert (d["date"], d["kind_label"], d["staff_name"]) == ("2026-12-24", "希望休", "佐藤 一郎")
    got = admin.get("/api/admin/day-offs", params={"date_from": "2026-12-01", "date_to": "2026-12-31"}).json()
    assert len(got) == 1
    assert admin.delete(f"/api/admin/day-offs/{d['id']}").json() == {"ok": True}

    pr = admin.post("/api/admin/products", json={"code": "1", "name": "パン", "category": "パン類", "price": 120}).json()
    assert pr["category"] == "パン類"
    assert admin.post("/api/admin/products", json={"code": "1", "name": "別"}).status_code == 400
    assert admin.get("/api/admin/categories").json()[0]["name"] == "パン類"

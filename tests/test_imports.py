"""取り込みフォルダの試験（詳細設計書 8章、要件定義書 D-01〜D-06）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select

from app.config import set_setting
from app.models import (DayOff, FileImport, Product, Punch, PunchRevision, SaleLine, SalesImport, ShiftPattern, Staff,
                        StaffingRequirement, StaffSkill)
from app.services.imports import FOLDERS, TEMPLATES, ensure_layout


def xlsx(path: Path, rows: list[list]) -> Path:
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    wb.save(path)
    return path


def statuses(app) -> list[tuple[str, str]]:
    with app.state.db.session() as db:
        return [(f.file_name, f.status) for f in db.scalars(select(FileImport).order_by(FileImport.id))]


def last(app) -> FileImport:
    with app.state.db.session() as db:
        return db.scalar(select(FileImport).order_by(FileImport.id.desc()))


def count(app, model) -> int:
    with app.state.db.session() as db:
        return db.scalar(select(func.count()).select_from(model))


# ---------------------------------------------------------------- フォルダとテンプレート（D-01、D-02）

def test_layout_and_templates(import_base):
    made = ensure_layout(import_base)
    for folder, group, kinds in FOLDERS:
        assert (import_base / folder).is_dir()
        if group:
            assert (import_base / folder / "取り込み済み").is_dir() and (import_base / folder / "エラー").is_dir()
        for k in kinds:
            t = TEMPLATES[k]
            ws = load_workbook(import_base / folder / t.file_name).worksheets[0]
            rows = list(ws.iter_rows(values_only=True))
            assert list(rows[0]) == list(t.headers) and str(rows[1][0]).startswith("例")
    assert (import_base / "お読みください.txt").exists()
    assert made
    # 店長が書き換えたテンプレートは上書きしない。消えたものは作り直す
    tpl = import_base / "01_スタッフ" / TEMPLATES["staff"].file_name
    tpl.write_bytes(b"edited")
    (import_base / "05_商品" / TEMPLATES["product"].file_name).unlink()
    again = ensure_layout(import_base)
    assert tpl.read_bytes() == b"edited"
    assert again == [str(import_base / "05_商品" / TEMPLATES["product"].file_name)]


# ---------------------------------------------------------------- 種類ごとの取り込み

def test_staff_import_create_and_update(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    xlsx(import_base / "01_スタッフ" / "スタッフ一覧.xlsx", [
        list(TEMPLATES["staff"].headers),
        list(TEMPLATES["staff"].example),                       # 記入例は無視する
        ["S001", "佐藤 一郎", "月,水,金", "9:00", "17:00", 20, "いいえ", "レジ,品出し", "", "", "はい"],
        ["S002", "田中 花", "土日", "", "", "", "はい", "レジ", "", "", ""],
        ["S003", "", "", "", "", "", "", "", "", "", ""],         # 氏名なし → エラー行
    ])
    assert imp.scan()["new"] == 1
    fi = last(app)
    pv = json.loads(fi.preview)
    assert fi.status == "waiting" and pv["summary"] == {"new": 2, "update": 0, "skip": 0, "error": 1}
    assert any("レジ" in w for w in pv["warnings"])  # 未登録の業務

    r = admin.post(f"/api/admin/imports/{fi.id}/confirm")
    assert r.status_code == 200, r.text
    assert r.json()["counts"]["new"] == 2
    staff = admin.get("/api/admin/staff").json()
    sato = next(s for s in staff if s["staff_no"] == "S001")
    assert sato["available_weekdays"] == "月,水,金" and sato["weekly_max_minutes"] == 1200
    assert sato["skills"] == ["レジ", "品出し"] and not sato["has_pin"]
    tanaka = next(s for s in staff if s["staff_no"] == "S002")
    assert tanaka["is_minor"] and tanaka["available_weekdays"] == "土,日"

    # 取り込み済みへ「YYYYMMDD_HHMM_元の名前」で移る
    done = list((import_base / "01_スタッフ" / "取り込み済み").iterdir())
    assert len(done) == 1 and done[0].name.endswith("_スタッフ一覧.xlsx")
    assert not (import_base / "01_スタッフ" / "スタッフ一覧.xlsx").exists()

    # 同じスタッフ番号なら更新する
    xlsx(import_base / "01_スタッフ" / "更新.xlsx", [list(TEMPLATES["staff"].headers),
                                                   ["S001", "佐藤 一郎", "火", "", "", "", "", "精肉", "", "", "いいえ"]])
    imp.scan()
    fi = last(app)
    assert json.loads(fi.preview)["summary"]["update"] == 1
    admin.post(f"/api/admin/imports/{fi.id}/confirm")
    sato = next(s for s in admin.get("/api/admin/staff").json() if s["staff_no"] == "S001")
    assert sato["available_weekdays"] == "火" and sato["skills"] == ["精肉"] and not sato["active"]


def test_shift_folder_detects_kind_by_header(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    admin.post("/api/admin/staff", json={"name": "佐藤", "staff_no": "S001"})
    admin.post("/api/admin/tasks", json={"name": "レジ"})
    shift = import_base / "02_シフト"
    xlsx(shift / "パターン.xlsx", [list(TEMPLATES["pattern"].headers), ["早番", "8:30", "14:00", 45],
                                   ["遅番", "15:30", "21:30", ""]])
    imp.scan()
    admin.post(f"/api/admin/imports/{last(app).id}/confirm")
    assert count(app, ShiftPattern) == 2

    xlsx(shift / "人数.xlsx", [list(TEMPLATES["requirement"].headers), ["土", "早番", "レジ", 2], ["日", "早番", "", 1],
                               ["月", "中番", "", 1]])  # 中番は未登録 → エラー行
    imp.scan()
    fi = last(app)
    assert fi.kind == "requirement" and json.loads(fi.preview)["summary"]["error"] == 1
    admin.post(f"/api/admin/imports/{fi.id}/confirm")
    reqs = admin.get("/api/admin/requirements").json()
    assert {(r["weekday_label"], r["required"]) for r in reqs} == {("土", 2), ("日", 1)}

    xlsx(shift / "希望休.xlsx", [list(TEMPLATES["day_off"].headers), ["S001", "2026/12/24", "希望休", ""],
                                 ["S999", "2026/12/25", "", ""]])
    imp.scan()
    fi = last(app)
    assert fi.kind == "day_off"
    admin.post(f"/api/admin/imports/{fi.id}/confirm")
    with app.state.db.session() as db:
        assert [(d.date, d.kind) for d in db.scalars(select(DayOff))] == [("2026-12-24", "wish")]


def test_punch_fix_import(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    admin.post("/api/admin/staff", json={"name": "佐藤", "staff_no": "S001"})
    xlsx(import_base / "03_勤怠" / "紙の打刻.xlsx", [
        list(TEMPLATES["punch"].headers),
        ["S001", "2026/12/24", "9:02", "出勤", "PC停止"],
        ["S001", "2026/12/24", "17:00", "退勤", ""],        # 理由なし → エラー
    ])
    imp.scan()
    fi = last(app)
    assert json.loads(fi.preview)["summary"] == {"new": 1, "update": 0, "skip": 0, "error": 1}
    admin.post(f"/api/admin/imports/{fi.id}/confirm")
    with app.state.db.session() as db:
        p = db.scalar(select(Punch))
        assert (p.at, p.kind, p.method) == ("2026-12-24T09:02:00+09:00", "in", "manual")
        assert db.scalar(select(PunchRevision)).reason == "PC停止"

    # 同じ時刻・種別の打刻は取り込まない
    xlsx(import_base / "03_勤怠" / "再送.xlsx", [list(TEMPLATES["punch"].headers), ["S001", "2026-12-24", "09:02", "出勤", "再"]])
    imp.scan()
    fi = last(app)
    admin.post(f"/api/admin/imports/{fi.id}/confirm")
    assert count(app, Punch) == 1


def test_products_import(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    xlsx(import_base / "05_商品" / "商品.xlsx", [list(TEMPLATES["product"].headers),
                                              ["49000001", "キャベツ", "野菜", 198, "はい"], ["", "コロッケ", "総菜", "", ""]])
    imp.scan()
    admin.post(f"/api/admin/imports/{last(app).id}/confirm")
    prods = admin.get("/api/admin/products").json()
    assert {(p["name"], p["category"], p["price"]) for p in prods} == {("キャベツ", "野菜", 198), ("コロッケ", "総菜", None)}
    # 商品コードが同じなら更新
    xlsx(import_base / "05_商品" / "値上げ.xlsx", [list(TEMPLATES["product"].headers), ["49000001", "キャベツ", "", 228, "はい"]])
    imp.scan()
    admin.post(f"/api/admin/imports/{last(app).id}/confirm")
    cab = next(p for p in admin.get("/api/admin/products").json() if p["code"] == "49000001")
    assert cab["price"] == 228 and cab["category"] == "野菜"


# ---------------------------------------------------------------- 売上（レジの CSV と自動確定）

POS_CSV = ("売上日時,商品コード,商品名,数量,金額,取引区分\n"
           "2026/12/01 09:15,49000001,キャベツ,2,396,通常\n"
           "2026/12/01 10:40,49000002,コロッケ,3,270,通常\n"
           "2026/12/01 10:41,49000002,コロッケ,1,90,取消\n"
           "2026/12/02 18:05,49000001,キャベツ,1,198,通常\n")


def test_pos_csv_shift_jis_and_auto_confirm(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    admin.post("/api/admin/products", json={"code": "49000001", "name": "キャベツ", "price": 198})
    admin.post("/api/admin/products", json={"code": "49000002", "name": "コロッケ", "price": 90})
    (import_base / "04_売上" / "レジ_12月.csv").write_bytes(POS_CSV.encode("cp932"))
    imp.scan()
    fi = last(app)
    # 未登録商品・エラー・重複がないので、売上は自動で確定する（既定）
    assert fi.status == "done", fi.error_detail
    with app.state.db.session() as db:
        si = db.scalar(select(SalesImport))
        assert (si.period_from, si.period_to, si.row_count) == ("2026-12-01", "2026-12-02", 3)
        assert sorted((l.sold_hour, l.amount) for l in db.scalars(select(SaleLine))) == [(9, 396), (10, 270), (18, 198)]
        assert Path(si.file_path).exists() and "imports" in si.file_path  # 原本を data/imports/ に残す

    # 同じファイルをもう一度入れても取り込まない
    (import_base / "04_売上" / "レジ_12月_コピー.csv").write_bytes(POS_CSV.encode("cp932"))
    imp.scan()
    fi = last(app)
    assert fi.status == "skipped" and "取り込み済み" in fi.error_detail
    assert (import_base / "04_売上" / "エラー" / "レジ_12月_コピー_エラー内容.txt").exists()


def test_sales_overlap_and_unknown_wait_for_manager(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    (import_base / "04_売上" / "1回目.csv").write_text(POS_CSV, encoding="utf-8-sig")
    imp.scan()
    fi = last(app)
    assert fi.status == "waiting"  # 未登録の商品があるので自動では確定しない
    assert len(json.loads(fi.preview)["extra"]["unknown_products"]) == 2
    assert admin.post(f"/api/admin/imports/{fi.id}/confirm").status_code == 200
    assert count(app, Product) == 2

    # 期間が重なるファイル：選ばないと確定できない（409）、選べば前の取り込みを取り消して入れ替える
    (import_base / "04_売上" / "2回目.csv").write_text(POS_CSV.replace(",2,396,", ",5,990,"), encoding="utf-8")
    imp.scan()
    fi = last(app)
    assert fi.status == "waiting" and json.loads(fi.preview)["extra"]["overlaps"]
    assert admin.post(f"/api/admin/imports/{fi.id}/confirm").status_code == 409
    r = admin.post(f"/api/admin/imports/{fi.id}/confirm", json={"replace_overlap": True})
    assert r.status_code == 200, r.text
    with app.state.db.session() as db:
        assert [s.status for s in db.scalars(select(SalesImport).order_by(SalesImport.id))] == ["voided", "done"]
        assert db.scalar(select(func.sum(SaleLine.amount))) == 990 + 270 + 198


def test_manual_sales_template(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    admin.post("/api/admin/products", json={"code": "49000001", "name": "キャベツ", "price": 198})
    xlsx(import_base / "04_売上" / "手入力.xlsx", [list(TEMPLATES["sales"].headers),
                                                ["2026/12/03", 17, "49000001", "", 3, ""], ["2026/12/03", "", "", "キャベツ", 1, 150]])
    imp.scan()
    fi = last(app)
    assert fi.status == "done", fi.preview
    with app.state.db.session() as db:
        assert sorted([(l.sold_hour, l.amount) for l in db.scalars(select(SaleLine))], key=str) == [(17, 594), (None, 150)]


# ---------------------------------------------------------------- 読めないファイル・取り消し・自動確定の設定

def test_unreadable_files_go_to_error_folder(app, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    (import_base / "05_商品" / "古い形式.xls").write_bytes(b"x")
    (import_base / "05_商品" / "見出し違い.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (import_base / "04_売上" / "列が合わない.csv").write_text("日,品,個\n1,2,3\n", encoding="utf-8")
    (import_base / "05_商品" / "~$開いている.xlsx").write_bytes(b"x")      # Excel の一時ファイルは無視
    imp.scan()
    st = dict(statuses(app))
    assert st == {"古い形式.xls": "error", "見出し違い.csv": "error", "列が合わない.csv": "error"}
    note = (import_base / "05_商品" / "エラー" / "見出し違い_エラー内容.txt").read_text(encoding="utf-8-sig")
    assert "見出し行" in note
    assert (import_base / "05_商品" / "~$開いている.xlsx").exists()


def test_cancel_and_auto_confirm_setting(app, admin, import_base):
    imp = app.state.imports
    ensure_layout(import_base)
    with app.state.db.session() as db:
        set_setting(db, "import.auto_confirm", {"product": True})
    xlsx(import_base / "05_商品" / "a.xlsx", [list(TEMPLATES["product"].headers), ["1", "パン", "", 100, ""]])
    imp.scan()
    assert last(app).status == "done"  # 商品も自動確定にした

    with app.state.db.session() as db:
        set_setting(db, "import.auto_confirm", {})
    xlsx(import_base / "05_商品" / "b.xlsx", [list(TEMPLATES["product"].headers), ["2", "牛乳", "", 200, ""]])
    imp.scan()
    fi = last(app)
    assert fi.status == "waiting"
    assert admin.post(f"/api/admin/imports/{fi.id}/cancel").json() == {"ok": True}
    assert last(app).status == "skipped" and count(app, Product) == 1
    assert (import_base / "05_商品" / "エラー" / "b.xlsx").exists()
    assert admin.post(f"/api/admin/imports/{fi.id}/confirm").status_code == 400  # もう取り込み待ちではない


def test_waits_until_file_is_stable(app, import_base):
    imp = app.state.imports
    imp.stable_sec = 60
    ensure_layout(import_base)
    xlsx(import_base / "05_商品" / "書き込み中.xlsx", [list(TEMPLATES["product"].headers), ["1", "パン", "", 100, ""]])
    assert imp.scan() == {"new": 0, "waiting_write": 1}
    assert statuses(app) == []


def test_imports_api_and_pages(app, admin, import_base):
    ensure_layout(import_base)
    xlsx(import_base / "05_商品" / "a.xlsx", [list(TEMPLATES["product"].headers), ["1", "パン", "", 100, ""]])
    assert admin.post("/api/admin/imports/scan").json()["new"] == 1
    items = admin.get("/api/admin/imports").json()["items"]
    assert items[0]["status"] == "waiting" and items[0]["kind_label"] == "商品"
    assert admin.get(f"/api/admin/imports/{items[0]['id']}").json()["preview"]["rows"][0]["name"] == "パン"
    for path in ("/admin", "/admin/imports", f"/admin/imports/{items[0]['id']}"):
        r = admin.get(path)
        assert r.status_code == 200 and "a.xlsx" in r.text, path
    r = admin.post(f"/admin/imports/{items[0]['id']}/confirm", data={"csrf": admin.headers["X-CSRF-Token"]},
                   follow_redirects=False)
    assert r.status_code == 303 and "msg" in r.headers["location"]
    from fastapi.testclient import TestClient
    assert TestClient(app).get("/api/admin/imports").status_code == 401

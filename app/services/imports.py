"""取り込みフォルダによるデータ取得（詳細設計書 8章、要件定義書 D-01〜D-06）。

    バイトAI_データ/
    ├─ 01_スタッフ/  スタッフ一覧_テンプレート.xlsx
    ├─ 02_シフト/    希望休・必要人数・勤務パターンのテンプレート
    ├─ 03_勤怠/      打刻修正_テンプレート.xlsx
    ├─ 04_売上/      レジのCSV、売上手入力_テンプレート.xlsx
    ├─ 05_商品/      商品一覧_テンプレート.xlsx
    ├─ 06_出力/      システムが作るファイル
    └─ お読みください.txt

流れ：見つける → 書き込み完了を確かめる → 重複を確かめる → 種類を決めて読み取り・検証（プレビュー）
→ 「取り込み待ち」にする（設定によっては自動で確定）→ 店長が確定 → 反映して「取り込み済み」へ移す。
読めないファイルは理由を書いたメモと一緒に「エラー」へ移す。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_setting, iso, now
from app.db import Database
from app.models.attendance import Punch, PunchRevision
from app.models.common import FileImport
from app.models.staff import Staff
from app.services import audit, master, sales
from app.services.attendance import KINDS as PUNCH_KINDS
from app.services.parse import (cell, parse_bool, parse_date, parse_int, parse_time, parse_weekday, parse_weekdays,
                                split_names)

log = logging.getLogger(__name__)

DONE_DIR, ERROR_DIR = "取り込み済み", "エラー"
READABLE = {".csv", ".xlsx"}
UNREADABLE = {".xls", ".xlsm", ".xlsb", ".ods", ".tsv", ".txt", ".numbers"}  # 置かれたら理由を付けて「エラー」へ
EXAMPLE_PREFIX = "例"


@dataclass(frozen=True)
class Template:
    file_name: str
    kind: str
    headers: tuple[str, ...]
    example: tuple[str, ...]
    note: str


TEMPLATES = {
    "staff": Template("スタッフ一覧_テンプレート.xlsx", "staff",
                      ("スタッフ番号", "氏名", "勤務できる曜日", "勤務できる時間（開始）", "勤務できる時間（終了）",
                       "週の上限時間", "18歳未満", "担当できる業務", "連絡手段", "連絡先", "在籍"),
                      ("例：S001", "山田 花子", "月,水,金", "9:00", "17:00", "20", "いいえ", "レジ,品出し", "line", "", "はい"),
                      "スタッフ番号が同じ人は更新します。暗証番号は取り込みません（管理画面で設定）。週の上限時間は時間で書きます"),
    "day_off": Template("希望休_テンプレート.xlsx", "day_off", ("スタッフ番号", "日付", "種類", "メモ"),
                        ("例：S001", "2026/12/24", "希望休", "家の用事"),
                        "種類は「希望休」か「勤務不可」。同じスタッフ・同じ日付なら更新します"),
    "requirement": Template("必要人数_テンプレート.xlsx", "requirement", ("曜日", "勤務パターン", "業務", "必要人数"),
                            ("例：土", "早番", "レジ", "2"),
                            "業務が空なら業務の指定なし。曜日・勤務パターン・業務が同じなら更新します"),
    "pattern": Template("勤務パターン_テンプレート.xlsx", "pattern", ("勤務パターン名", "開始", "終了", "休憩（分）"),
                        ("例：早番", "8:30", "14:00", "45"),
                        "名前が同じなら更新します。日をまたぐときは終了を開始より前の時刻にします"),
    "punch": Template("打刻修正_テンプレート.xlsx", "punch", ("スタッフ番号", "日付", "時刻", "種類", "理由"),
                      ("例：S001", "2026/12/24", "9:02", "出勤", "PCが止まっていたため紙に記入"),
                      "紙の打刻表からの入力用。種類は出勤・退勤・休憩開始・休憩終了。理由が空の行は取り込みません"),
    "sales": Template("売上手入力_テンプレート.xlsx", "sales", tuple(sales.MANUAL_HEADERS),
                      ("例：2026/12/24", "17", "49000001", "キャベツ", "3", "594"),
                      "レジのCSVはそのまま入れてください。手で入れるときはこのテンプレートを使います。金額が空なら価格×数量"),
    "product": Template("商品一覧_テンプレート.xlsx", "product", ("商品コード", "商品名", "カテゴリ", "価格", "販売中"),
                        ("例：49000001", "キャベツ", "野菜", "198", "はい"),
                        "商品コード、なければ商品名が同じ商品は更新します。価格は税込の円"),
}

# フォルダ名、自動確定の設定のキー、置けるテンプレート
FOLDERS: list[tuple[str, str | None, list[str]]] = [
    ("01_スタッフ", "staff", ["staff"]),
    ("02_シフト", "shift", ["day_off", "requirement", "pattern"]),
    ("03_勤怠", "punch", ["punch"]),
    ("04_売上", "sales", ["sales"]),
    ("05_商品", "product", ["product"]),
    ("06_出力", None, []),
]
FOLDER_GROUP = {name: group for name, group, _ in FOLDERS}
KIND_LABELS = {"staff": "スタッフ", "day_off": "希望休", "requirement": "必要人数", "pattern": "勤務パターン",
               "punch": "打刻修正", "sales": "売上", "product": "商品"}
README = """バイトAI のデータ取り込みフォルダ

ファイルを該当のフォルダに入れると、バイトAI が自動で読み取り、管理画面のホームに「取り込み待ち」として出します。
内容を確かめて「確定」を押すと取り込みます（売上はエラーがなければ自動で取り込みます。設定で変えられます）。

01_スタッフ … スタッフ一覧（テンプレートに記入）
02_シフト   … 希望休・必要人数・勤務パターン（それぞれのテンプレートに記入）
03_勤怠     … 打刻修正（紙の打刻表からの入力。理由は必ず書く）
04_売上     … レジから出力したCSVをそのまま入れる。手で入れるときは売上手入力のテンプレート
05_商品     … 商品一覧（テンプレートに記入）
06_出力     … バイトAI が作るファイル（勤怠CSV・シフト表・売上集計）

・テンプレートは「〇〇_テンプレート.xlsx」です。コピーして名前を変えてから記入してください
  （テンプレートそのものは読み取りません。消してしまっても、バイトAI を起動すると作り直します）
・2行目の「例」で始まる行は記入例です。読み取りでは無視します
・読めるのは .csv と .xlsx です
・取り込んだファイルは「取り込み済み」へ、読めなかったファイルは理由のメモと一緒に「エラー」へ移します
"""


class ImportError_(ValueError):
    """ファイルを読めないとき（理由は「エラー」に置くメモと画面に出す）。"""


# ---------------------------------------------------------------- フォルダの場所と作成

def base_dir(db: Session) -> Path:
    v = get_setting(db, "import.base_dir")
    if v:
        return Path(v)
    return Path(os.environ.get("USERPROFILE") or Path.home()) / "Documents" / "バイトAI_データ"


def ensure_layout(base: Path) -> list[str]:
    """フォルダ・テンプレート・お読みください.txt を、なければ作る（店長が書き換えたものは上書きしない）。作ったものを返す。"""
    made = []
    base.mkdir(parents=True, exist_ok=True)
    readme = base / "お読みください.txt"
    if not readme.exists():
        readme.write_text(README, encoding="utf-8-sig")
        made.append(str(readme))
    for folder, group, kinds in FOLDERS:
        d = base / folder
        if not d.exists():
            d.mkdir()
            made.append(str(d))
        if group is None:
            continue
        for sub in (DONE_DIR, ERROR_DIR):
            (d / sub).mkdir(exist_ok=True)
        for k in kinds:
            t = TEMPLATES[k]
            p = d / t.file_name
            if not p.exists():
                write_template(p, t)
                made.append(str(p))
    return made


def write_template(path: Path, t: Template) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = KIND_LABELS[t.kind]
    ws.append(list(t.headers))
    ws.append(list(t.example))
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="DDEBF7")
    for c in ws[2]:
        c.font = Font(italic=True, color="808080")
    for i, h in enumerate(t.headers, 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, len(h) * 2 + 2)
    ws.freeze_panes = "A2"
    note = wb.create_sheet("書き方")
    note.append([t.note])
    note.append(["2行目の「例」で始まる行は記入例です。読み取りでは無視します。3行目から書いてください"])
    note.column_dimensions["A"].width = 100
    wb.save(path)


# ---------------------------------------------------------------- ファイルの読み取り

def read_table(path: Path) -> tuple[list[str], list[tuple[int, list]]]:
    """(見出し, [(行番号, 値の一覧)])。記入例（「例」で始まる行）と空行は除く。"""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        try:
            _, rows = sales.decode_csv(path.read_bytes())
        except sales.SalesError as e:
            raise ImportError_(str(e))
        values: list[list] = rows
    elif suffix == ".xlsx":
        from openpyxl import load_workbook

        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception as e:  # 壊れたファイル・パスワード付きなど
            raise ImportError_(f"Excel ファイルを開けません（{type(e).__name__}）")
        try:
            ws = wb.worksheets[0]
            values = [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    else:
        raise ImportError_("読めるのは .csv と .xlsx です")
    if not values:
        raise ImportError_("ファイルが空です")
    header = [cell(h) for h in values[0]]
    body = []
    for n, r in enumerate(values[1:], 2):
        if not any(cell(v) for v in r):
            continue
        if cell(r[0]).startswith(EXAMPLE_PREFIX):
            continue
        body.append((n, r))
    return header, body


def _norm(h: str) -> str:
    return h.replace("(", "（").replace(")", "）").replace(" ", "").replace("　", "").strip()


def match_template(header: list[str], kinds: list[str]) -> Template | None:
    hs = {_norm(h) for h in header}
    for k in kinds:
        t = TEMPLATES[k]
        if all(_norm(h) in hs for h in t.headers):
            return t
    return None


def column_index(header: list[str], t: Template) -> dict[str, int]:
    pos = {_norm(h): i for i, h in enumerate(header)}
    return {h: pos[_norm(h)] for h in t.headers}


def _getter(header, t):
    idx = column_index(header, t)

    def get(r, h):
        i = idx[h]
        return r[i] if i < len(r) else None
    return get


# ---------------------------------------------------------------- 種類ごとの検証（プレビュー）と反映

@dataclass
class Plan:
    """読み取りと検証の結果。apply で反映する。"""
    kind: str
    rows: list[dict]
    errors: list[dict]
    warnings: list[str]
    extra: dict          # 売上のプレビュー（未登録商品・期間の重複など）
    parsed_sales: object = None

    def to_preview(self) -> dict:
        new = sum(1 for r in self.rows if r.get("action") == "new")
        upd = sum(1 for r in self.rows if r.get("action") == "update")
        skip = sum(1 for r in self.rows if r.get("action") == "skip")
        return {"kind": self.kind, "kind_label": KIND_LABELS[self.kind], "rows": self.rows[:200],
                "row_total": len(self.rows), "errors": self.errors, "warnings": self.warnings,
                "summary": {"new": new, "update": upd, "skip": skip, "error": len(self.errors)}, "extra": self.extra}

    @property
    def clean(self) -> bool:
        """エラー・未登録・重複がない（自動確定してよい）。"""
        if self.errors:
            return False
        if self.kind == "sales":
            return not self.extra.get("unknown_products") and not self.extra.get("overlaps")
        return not self.warnings


def _staff_by_no(db: Session) -> dict[str, Staff]:
    return {s.staff_no: s for s in db.scalars(select(Staff))}


def plan_file(db: Session, path: Path, folder: str) -> Plan:
    group = FOLDER_GROUP.get(folder)
    kinds = next(k for f, _, k in FOLDERS if f == folder)
    header, body = read_table(path)
    t = match_template(header, kinds)
    if t is None and group == "sales":
        return _plan_pos(db, path, header)
    if t is None:
        expected = " / ".join("・".join(TEMPLATES[k].headers) for k in kinds)
        raise ImportError_(f"見出し行がテンプレートと合いません。1行目の見出しは「{expected}」にしてください")
    return {"staff": _plan_staff, "day_off": _plan_day_off, "requirement": _plan_requirement,
            "pattern": _plan_pattern, "punch": _plan_punch, "sales": _plan_sales_manual,
            "product": _plan_product}[t.kind](db, header, body, t)


def _row_errors(fn, body, errors):
    out = []
    for n, r in body:
        try:
            item = fn(r)
            if item is not None:
                item["row"] = n
                out.append(item)
        except ValueError as e:
            errors.append({"row": n, "message": str(e)})
    return out


def _plan_staff(db, header, body, t):
    get, errors, warnings = _getter(header, t), [], []
    existing, tasks = _staff_by_no(db), {x.name for x in master.list_tasks(db)}
    seen = set()

    def row(r):
        no = cell(get(r, "スタッフ番号"))
        name = cell(get(r, "氏名"))
        if not no or not name:
            raise ValueError("スタッフ番号と氏名は必須です")
        if no in seen:
            raise ValueError(f"スタッフ番号 {no} がファイルの中で重なっています")
        seen.add(no)
        hours = parse_int(get(r, "週の上限時間"), "週の上限時間", allow_empty=True)
        skills = split_names(get(r, "担当できる業務"))
        for s in skills:
            if s not in tasks:
                msg = f"業務「{s}」は未登録です（確定すると業務として追加します）"
                if msg not in warnings:
                    warnings.append(msg)
        return {"staff_no": no, "name": name, "weekdays": parse_weekdays(get(r, "勤務できる曜日")),
                "from": parse_time(get(r, "勤務できる時間（開始）")) if cell(get(r, "勤務できる時間（開始）")) else None,
                "to": parse_time(get(r, "勤務できる時間（終了）")) if cell(get(r, "勤務できる時間（終了）")) else None,
                "weekly_max_minutes": None if hours is None else hours * 60,
                "minor": parse_bool(get(r, "18歳未満")), "skills": skills,
                "channel": cell(get(r, "連絡手段")).lower() or None, "address": cell(get(r, "連絡先")) or None,
                "active": parse_bool(get(r, "在籍"), default=True),
                "action": "update" if no in existing else "new"}
    rows = _row_errors(row, body, errors)
    return Plan("staff", rows, errors, warnings, {})


def _plan_day_off(db, header, body, t):
    get, errors = _getter(header, t), []
    staff = _staff_by_no(db)
    kinds = {"希望休": "wish", "勤務不可": "unavailable", "wish": "wish", "unavailable": "unavailable"}

    def row(r):
        no = cell(get(r, "スタッフ番号"))
        if no not in staff:
            raise ValueError(f"スタッフ番号 {no or '（空）'} のスタッフがいません")
        kind = kinds.get(cell(get(r, "種類")) or "希望休")
        if kind is None:
            raise ValueError("種類は「希望休」か「勤務不可」にしてください")
        d = parse_date(get(r, "日付"))
        from app.models.shift import DayOff
        cur = db.scalar(select(DayOff).where(DayOff.staff_id == staff[no].id, DayOff.date == d))
        return {"staff_no": no, "name": staff[no].name, "staff_id": staff[no].id, "date": d, "kind": kind,
                "memo": cell(get(r, "メモ")) or None, "action": "update" if cur else "new"}
    return Plan("day_off", _row_errors(row, body, errors), errors, [], {})


def _plan_pattern(db, header, body, t):
    get, errors = _getter(header, t), []

    def row(r):
        name = cell(get(r, "勤務パターン名"))
        if not name:
            raise ValueError("勤務パターン名は必須です")
        brk = parse_int(get(r, "休憩（分）"), "休憩（分）", allow_empty=True) or 0
        return {"name": name, "start": parse_time(get(r, "開始")), "end": parse_time(get(r, "終了")), "break": brk,
                "action": "update" if master.pattern_by_name(db, name) else "new"}
    return Plan("pattern", _row_errors(row, body, errors), errors, [], {})


def _plan_requirement(db, header, body, t):
    get, errors = _getter(header, t), []
    tasks = {x.name: x.id for x in master.list_tasks(db)}

    def row(r):
        wd = parse_weekday(get(r, "曜日"))
        pname = cell(get(r, "勤務パターン"))
        p = master.pattern_by_name(db, pname)
        if p is None:
            raise ValueError(f"勤務パターン「{pname}」が登録されていません（先に勤務パターンを取り込んでください）")
        tname = cell(get(r, "業務"))
        if tname and tname not in tasks:
            raise ValueError(f"業務「{tname}」が登録されていません")
        req = parse_int(get(r, "必要人数"), "必要人数")
        return {"weekday": wd, "pattern": pname, "pattern_id": p.id, "task": tname or None,
                "task_id": tasks.get(tname) if tname else None, "required": req, "action": "update"}
    return Plan("requirement", _row_errors(row, body, errors), errors, [], {})


def _plan_punch(db, header, body, t):
    get, errors = _getter(header, t), []
    staff = _staff_by_no(db)
    labels = {v: k for k, v in PUNCH_KINDS.items()} | {k: k for k in PUNCH_KINDS}

    def row(r):
        no = cell(get(r, "スタッフ番号"))
        if no not in staff:
            raise ValueError(f"スタッフ番号 {no or '（空）'} のスタッフがいません")
        kind = labels.get(cell(get(r, "種類")))
        if kind is None:
            raise ValueError("種類は出勤・退勤・休憩開始・休憩終了のどれかにしてください")
        reason = cell(get(r, "理由"))
        if not reason:
            raise ValueError("理由が空です（打刻の修正には理由が必要です）")
        at = f"{parse_date(get(r, '日付'))}T{parse_time(get(r, '時刻'))}:00+09:00"
        dup = db.scalar(select(Punch).where(Punch.staff_id == staff[no].id, Punch.kind == kind, Punch.at == at,
                                            Punch.voided == 0))
        return {"staff_no": no, "name": staff[no].name, "staff_id": staff[no].id, "at": at, "kind": kind,
                "reason": reason, "action": "skip" if dup else "new"}
    rows = _row_errors(row, body, errors)
    warnings = [f"{sum(1 for x in rows if x['action'] == 'skip')}行は同じ時刻・種別の打刻がすでにあるため取り込みません"] \
        if any(x["action"] == "skip" for x in rows) else []
    return Plan("punch", rows, errors, warnings, {})


def _plan_product(db, header, body, t):
    get, errors = _getter(header, t), []

    def row(r):
        code, name = cell(get(r, "商品コード")), cell(get(r, "商品名"))
        if not name:
            raise ValueError("商品名は必須です")
        price = parse_int(get(r, "価格"), "価格", allow_empty=True)
        cur = master.find_product(db, code, name)
        return {"code": code or None, "name": name, "category": cell(get(r, "カテゴリ")) or None, "price": price,
                "active": parse_bool(get(r, "販売中"), default=True), "action": "update" if cur else "new"}
    return Plan("product", _row_errors(row, body, errors), errors, [], {})


def _sales_plan(db, parsed) -> Plan:
    pv = sales.preview(db, parsed)
    rows = [{"row": r.row, "sold_at": r.sold_at, "code": r.code, "name": r.name, "quantity": r.quantity,
             "amount": r.amount, "action": "new"} for r in parsed.rows]
    warnings = []
    if pv["unknown_products"]:
        warnings.append(f"未登録の商品が{len(pv['unknown_products'])}種類あります（確定すると商品として登録します）")
    if pv["overlaps"]:
        warnings.append("取り込み済みの期間と重なっています（確定するには、重なる期間を取り消して取り込むことを選んでください）")
    if pv["no_hour_rows"]:
        warnings.append(f"{pv['no_hour_rows']}行は時刻がないため、時間帯別の集計には入りません")
    plan = Plan("sales", rows, parsed.errors, warnings, pv)
    plan.parsed_sales = parsed
    return plan


def _plan_sales_manual(db, header, body, t):
    get = _getter(header, t)
    rows = [[get(r, h) for h in t.headers] for _, r in body]
    parsed = sales.parse_manual(rows, db=db)
    # parse_manual は2行目からの連番を振るので、実際の行番号に直す
    lines = [n for n, _ in body]
    for r in parsed.rows:
        r.row = lines[r.row - 2]
    for e in parsed.errors:
        e["row"] = lines[e["row"] - 2]
    return _sales_plan(db, parsed)


def _plan_pos(db, path, header) -> Plan:
    profile = sales.match_profile(db, header)
    if profile is None:
        raise ImportError_("レジのCSVの列の対応が登録されていません（見出し：" + "、".join(h for h in header if h)
                           + "）。売上の画面で列の対応を設定するか、売上手入力のテンプレートを使ってください")
    _, raw = sales.decode_csv(path.read_bytes(), json.loads(profile.mapping).get("encoding", "auto"))
    return _sales_plan(db, sales.parse_pos(raw[0], raw[1:], profile))


def apply_plan(db: Session, plan: Plan, fi: FileImport, actor: str, source: str, data_dir: Path,
               register_unknown: bool = True, replace_overlap: bool = False) -> dict:
    """検証した内容を反映する（エラー行は取り込まない）。件数を返す。"""
    counts = {"new": 0, "update": 0, "skip": 0, "error": len(plan.errors)}
    if plan.kind == "sales":
        if replace_overlap is False and plan.extra.get("overlaps"):
            raise sales.SalesError("取り込み済みの期間と重なっています。重なる期間を取り消して取り込むか、取り消してください")
        copy = _save_original(Path(fi.file_path), data_dir)
        imp = sales.commit(db, plan.parsed_sales, fi.file_name, str(copy), actor, register_unknown,
                           replace_overlap, source)
        counts["new"] = imp.row_count
        counts["sales_import_id"] = imp.id
        return counts
    for r in plan.rows:
        act = r["action"]
        if plan.kind == "staff":
            from app.services.staff import create_staff, update_staff
            st = db.scalar(select(Staff).where(Staff.staff_no == r["staff_no"]))
            if st is None:
                st = create_staff(db, r["name"], r["staff_no"], None, actor)
            else:
                update_staff(db, st, r["name"], r["staff_no"], r["active"], actor)
            st.active = int(r["active"])
            master.set_staff_profile(db, st, master.StaffProfile(
                r["weekdays"], r["from"], r["to"], r["weekly_max_minutes"], r["minor"], r["channel"], r["address"],
                r["skills"]), actor, source)
        elif plan.kind == "day_off":
            master.set_day_off(db, r["staff_id"], r["date"], r["kind"], r["memo"], actor, source)
        elif plan.kind == "pattern":
            master.upsert_pattern(db, r["name"], r["start"], r["end"], r["break"], actor, source)
        elif plan.kind == "requirement":
            master.set_requirement(db, r["weekday"], r["pattern_id"], r["task_id"], r["required"], actor, source)
        elif plan.kind == "punch":
            if act == "skip":
                counts["skip"] += 1
                continue
            p = Punch(staff_id=r["staff_id"], at=r["at"], kind=r["kind"], method="manual", device_id=None)
            db.add(p)
            db.flush()
            db.add(PunchRevision(punch_id=p.id, before=None,
                                 after=json.dumps({"at": r["at"], "kind": r["kind"]}, ensure_ascii=False),
                                 reason=r["reason"]))
            audit.record(db, actor, source, "punch.add", f"punch:{p.id}",
                         {"staff_id": r["staff_id"], "at": r["at"], "kind": r["kind"], "reason": r["reason"]})
        elif plan.kind == "product":
            master.upsert_product(db, r["code"], r["name"], r["category"], r["price"], r["active"], actor, source)
        counts[act] = counts.get(act, 0) + 1
    return counts


def _save_original(path: Path, data_dir: Path) -> Path:
    """売上CSVの原本を data/imports/ に残す（詳細設計書 7章。取り込み直せるように）。"""
    d = data_dir / "imports"
    d.mkdir(parents=True, exist_ok=True)
    dst = d / f"{now():%Y%m%d_%H%M%S}_{path.name}"
    shutil.copy2(path, dst)
    return dst


# ---------------------------------------------------------------- 見つける・片付ける

def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _unique(dst: Path) -> Path:
    if not dst.exists():
        return dst
    for i in range(2, 1000):
        c = dst.with_name(f"{dst.stem}_{i}{dst.suffix}")
        if not c.exists():
            return c
    raise RuntimeError("同じ名前のファイルが多すぎます")


def move_done(path: Path) -> Path:
    dst = _unique(path.parent / DONE_DIR / f"{now():%Y%m%d_%H%M}_{path.name}")
    shutil.move(str(path), dst)
    return dst


def move_error(path: Path, reason: str) -> Path:
    dst = _unique(path.parent / ERROR_DIR / path.name)
    shutil.move(str(path), dst)
    dst.with_name(f"{dst.stem}_エラー内容.txt").write_text(
        f"{now():%Y/%m/%d %H:%M}\n{path.name} を取り込めませんでした。\n\n理由：{reason}\n\n"
        "直したファイルを、もう一度もとのフォルダに入れてください。\n", encoding="utf-8-sig")
    return dst


class ImportService:
    """取り込みフォルダの見張りと取り込み。見張りのスレッドと画面の両方から使うため、処理は1つずつ行う。"""

    def __init__(self, db: Database, data_dir: Path, stable_sec: float = 3):
        self.db = db
        self.data_dir = data_dir
        self.stable_sec = stable_sec
        self._lock = threading.RLock()
        self._seen: dict[str, tuple[int, float, float]] = {}  # パス → (大きさ, 更新時刻, 最初に見た時刻)

    def base(self) -> Path:
        with self.db.session() as s:
            return base_dir(s)

    def ensure_layout(self) -> list[str]:
        return ensure_layout(self.base())

    # ------------------------------------------------------------ 見つける

    def _ready(self, path: Path) -> bool:
        """書き込みが終わっているか（大きさが stable_sec 秒変わらず、ほかのアプリに開かれていない）。"""
        try:
            st = path.stat()
        except FileNotFoundError:
            return False
        key, t = str(path), time.monotonic()
        prev = self._seen.get(key)
        if prev is None or prev[:2] != (st.st_size, st.st_mtime):
            self._seen[key] = (st.st_size, st.st_mtime, t)
            if self.stable_sec > 0:
                return False
        elif t - prev[2] < self.stable_sec:
            return False
        try:
            with path.open("rb+"):
                pass
        except OSError:  # Excel などが開いている
            return False
        return True

    def scan(self) -> dict:
        """全フォルダを見て、新しいファイルを取り込み待ちにする。{"new": 件数, "waiting_write": 書き込み中の件数}。"""
        with self._lock:
            base = self.base()
            ensure_layout(base)
            found = waiting = 0
            for folder, group, _ in FOLDERS:
                if group is None:
                    continue
                for path in sorted((base / folder).iterdir()):
                    if not path.is_file() or path.name.startswith("~$") or path.name.startswith("."):
                        continue
                    suffix = path.suffix.lower()
                    if path.stem.endswith("_テンプレート") or suffix not in READABLE | UNREADABLE:
                        continue
                    if not self._ready(path):
                        waiting += 1
                        continue
                    if self._known(path):
                        continue
                    self._detect(path, folder)
                    found += 1
            return {"new": found, "waiting_write": waiting}

    def _known(self, path: Path) -> bool:
        with self.db.session() as s:
            return s.scalar(select(FileImport.id).where(FileImport.file_path == str(path),
                                                        FileImport.status == "waiting")) is not None

    def _detect(self, path: Path, folder: str) -> None:
        self._seen.pop(str(path), None)
        h = file_hash(path)
        with self.db.session() as s:
            fi = FileImport(file_name=path.name, folder=folder, hash=h, status="waiting", file_path=str(path))
            s.add(fi)
            s.flush()
            dup = s.scalar(select(FileImport).where(FileImport.hash == h, FileImport.status == "done",
                                                    FileImport.id != fi.id))
            if dup is not None:
                reason = f"同じファイルが取り込み済みです（{dup.done_at[:16].replace('T', ' ')} に {dup.file_name}）"
                fi.status, fi.error_detail, fi.done_at = "skipped", reason, iso(now())
                fi.file_path = str(move_error(path, reason))
                audit.record(s, "取り込みフォルダ", "job", "import.skip", f"file_import:{fi.id}", {"reason": reason})
                return
            if path.suffix.lower() in UNREADABLE:
                self._fail(s, fi, path, "読めるのは .csv と .xlsx です（Excel で「名前を付けて保存」から .xlsx か .csv にしてください）")
                return
            try:
                plan = plan_file(s, path, folder)
            except ImportError_ as e:
                self._fail(s, fi, path, str(e))
                return
            fi.kind = plan.kind
            fi.preview = json.dumps(plan.to_preview(), ensure_ascii=False)
            if not plan.rows:
                self._fail(s, fi, path, "取り込める行がありません" + (
                    "（" + "、".join(f'{e["row"]}行目：{e["message"]}' for e in plan.errors[:5]) + "）" if plan.errors else ""))
                return
            audit.record(s, "取り込みフォルダ", "job", "import.detect", f"file_import:{fi.id}",
                         {"file": path.name, "kind": plan.kind, "rows": len(plan.rows), "errors": len(plan.errors)})
            group = FOLDER_GROUP[folder]
            auto = (get_setting(s, "import.auto_confirm") or {}).get(group, False)
            fid = fi.id
        if auto and plan.clean:
            try:
                self.confirm(fid, "自動確定", source="job")
            except Exception as e:  # 自動確定できなければ、取り込み待ちのまま店長に任せる
                log.warning("自動確定できませんでした（file_import:%s）：%s", fid, e)

    def _fail(self, s: Session, fi: FileImport, path: Path, reason: str) -> None:
        fi.status, fi.error_detail, fi.done_at = "error", reason, iso(now())
        fi.file_path = str(move_error(path, reason))
        audit.record(s, "取り込みフォルダ", "job", "import.error", f"file_import:{fi.id}",
                     {"file": path.name, "reason": reason})
        log.info("取り込めませんでした：%s（%s）", path.name, reason)

    # ------------------------------------------------------------ 確定・取り消し

    def confirm(self, import_id: int, actor: str, source: str = "screen", register_unknown: bool = True,
                replace_overlap: bool = False) -> dict:
        """取り込み待ちを確定する。確定のときにもう一度読み取って検証する（待っている間に変わっていてもよいように）。"""
        with self._lock, self.db.session() as s:
            fi = s.get(FileImport, import_id)
            if fi is None or fi.status != "waiting":
                raise ImportError_("取り込み待ちのファイルが見つかりません")
            path = Path(fi.file_path)
            if not path.exists():
                fi.status, fi.error_detail, fi.done_at = "error", "ファイルが見つかりません（移動・削除された）", iso(now())
                raise ImportError_("ファイルが見つかりません。もう一度フォルダに入れてください")
            if file_hash(path) != fi.hash:
                raise ImportError_("取り込み待ちの間にファイルが書き換えられました。少し待つと読み取り直します")
            plan = plan_file(s, path, fi.folder)
            counts = apply_plan(s, plan, fi, actor, source, self.data_dir, register_unknown, replace_overlap)
            fi.status, fi.done_at = "done", iso(now())
            fi.result = json.dumps(counts, ensure_ascii=False)
            fi.file_path = str(move_done(path))
            audit.record(s, actor, source, "import.confirm", f"file_import:{fi.id}",
                         {"file": fi.file_name, "kind": plan.kind, "counts": counts})
            return counts

    def cancel(self, import_id: int, actor: str) -> None:
        """取り込まない。ファイルは理由のメモと一緒に「エラー」へ移す。"""
        with self._lock, self.db.session() as s:
            fi = s.get(FileImport, import_id)
            if fi is None or fi.status != "waiting":
                raise ImportError_("取り込み待ちのファイルが見つかりません")
            reason = "店長が取り込みを取り消しました"
            path = Path(fi.file_path)
            if path.exists():
                fi.file_path = str(move_error(path, reason))
            fi.status, fi.error_detail, fi.done_at = "skipped", reason, iso(now())
            audit.record(s, actor, "screen", "import.cancel", f"file_import:{fi.id}", {"file": fi.file_name})


def list_imports(db: Session, status: str | None = None, limit: int = 100) -> list[FileImport]:
    q = select(FileImport).order_by(FileImport.id.desc()).limit(limit)
    if status:
        q = q.where(FileImport.status == status)
    return list(db.scalars(q))


def import_dict(fi: FileImport, with_preview: bool = False) -> dict:
    d = {"id": fi.id, "file_name": fi.file_name, "folder": fi.folder, "kind": fi.kind,
         "kind_label": KIND_LABELS.get(fi.kind or "", ""), "status": fi.status, "detected_at": fi.detected_at,
         "done_at": fi.done_at, "error_detail": fi.error_detail,
         "result": json.loads(fi.result) if fi.result else None}
    if fi.preview:
        pv = json.loads(fi.preview)
        d["summary"] = pv.get("summary")
        d["warnings"] = pv.get("warnings")
        if with_preview:
            d["preview"] = pv
    return d

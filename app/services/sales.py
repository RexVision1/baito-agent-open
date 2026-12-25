"""売上の取り込み（詳細設計書 7章）。取り込みフォルダ（8章）の 04_売上 と、画面からのアップロードで共通。

- レジの CSV は csv_profile（列の対応）で読む。文字コードは BOM・UTF-8 を試し、だめなら Shift_JIS（cp932）
- 商品の対応：商品コード一致 → 商品名完全一致 → どちらもなければ「未登録商品」
- 取り込み済み（status=done）の期間と重なれば警告し、「重なる期間を取り消して取り込む」か「中止」を選ばせる
- 確定は1トランザクションで sales_import と sale_line を作る。エラー行は取り込まない
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.sales import CsvProfile, Product, SaleLine, SalesImport
from app.services import audit
from app.services.master import find_product, upsert_product
from app.services.parse import cell, parse_date, parse_int, parse_time

# 詳細設計書 7章の mapping の例をそのまま既定のプロファイルにする
DEFAULT_PROFILE_NAME = "標準"
DEFAULT_MAPPING = {
    "encoding": "auto",
    "header_row": 1,
    "columns": {"sold_at": "売上日時", "product_code": "商品コード", "product_name": "商品名",
                "quantity": "数量", "amount": "金額"},
    "datetime_format": "%Y/%m/%d %H:%M",
    "date_column": None,
    "time_column": None,
    "skip_if": {"取引区分": ["取消", "返品"]},
}
# 取り込みフォルダの「売上手入力_テンプレート」の見出し
MANUAL_HEADERS = ["日付", "時", "商品コード", "商品名", "数量", "金額"]


class SalesError(ValueError):
    pass


@dataclass
class SaleRow:
    row: int                 # ファイルの行番号（1始まり）
    sold_at: str
    sold_date: str
    sold_hour: int | None
    code: str
    name: str
    quantity: int
    amount: int


@dataclass
class ParsedSales:
    rows: list[SaleRow] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)   # {"row": 行番号, "message": 理由}
    skipped: int = 0                                     # 取消・返品などで読み飛ばした行
    profile_id: int | None = None
    profile_name: str = ""


def decode_csv(data: bytes, encoding: str = "auto") -> tuple[str, list[list[str]]]:
    """(使った文字コード, 行の一覧)。"""
    tried = ["utf-8-sig", "cp932"] if encoding in ("auto", "", None) else [encoding]
    for enc in tried:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        return enc, [r for r in csv.reader(io.StringIO(text))]
    raise SalesError("文字コードを判定できません（UTF-8 か Shift_JIS で保存してください）")


def ensure_default_profile(db: Session) -> CsvProfile:
    p = db.scalar(select(CsvProfile).where(CsvProfile.name == DEFAULT_PROFILE_NAME))
    if p is None:
        p = CsvProfile(name=DEFAULT_PROFILE_NAME, encoding="auto", mapping=json.dumps(DEFAULT_MAPPING, ensure_ascii=False))
        db.add(p)
        db.flush()
    return p


def _required_columns(m: dict) -> list[str]:
    cols = m["columns"]
    need = [cols["quantity"], cols["amount"]]
    need += [m["date_column"]] if m.get("date_column") else [cols["sold_at"]]
    if m.get("time_column"):
        need.append(m["time_column"])
    return need


def match_profile(db: Session, header: list[str]) -> CsvProfile | None:
    """見出し行に必要な列がそろっているプロファイル。"""
    ensure_default_profile(db)
    hs = {h.strip() for h in header}
    for p in db.scalars(select(CsvProfile).order_by(CsvProfile.id)):
        m = json.loads(p.mapping)
        cols = m["columns"]
        has_product = cols.get("product_code") in hs or cols.get("product_name") in hs
        if has_product and all(c in hs for c in _required_columns(m)):
            return p
    return None


def parse_pos(header: list[str], body: list[list[str]], profile: CsvProfile, first_row: int = 2) -> ParsedSales:
    """レジの CSV をプロファイルで読む。"""
    m = json.loads(profile.mapping)
    cols, idx = m["columns"], {h.strip(): i for i, h in enumerate(header)}
    out = ParsedSales(profile_id=profile.id, profile_name=profile.name)

    def get(r, name):
        i = idx.get(name) if name else None
        return r[i].strip() if i is not None and i < len(r) else ""

    for n, r in enumerate(body, first_row):
        if not any(c.strip() for c in r):
            continue
        if any(get(r, col) in vals for col, vals in (m.get("skip_if") or {}).items()):
            out.skipped += 1
            continue
        try:
            if m.get("date_column"):
                d = parse_date(get(r, m["date_column"]))
                t = get(r, m["time_column"]) if m.get("time_column") else ""
                hour = int(parse_time(t)[:2]) if t else None
                sold_at = f"{d}T{parse_time(t)}" if t else d
            else:
                raw = get(r, cols["sold_at"])
                try:
                    dt = datetime.strptime(raw, m.get("datetime_format") or "%Y/%m/%d %H:%M")
                except ValueError:
                    try:
                        dt = datetime.fromisoformat(raw.replace("/", "-"))
                    except ValueError:
                        raise ValueError(f"日時が読めません（{raw}）")
                d, hour, sold_at = dt.date().isoformat(), dt.hour, dt.strftime("%Y-%m-%dT%H:%M")
            code, name = get(r, cols.get("product_code")), get(r, cols.get("product_name"))
            if not code and not name:
                raise ValueError("商品コードも商品名もありません")
            qty = parse_int(get(r, cols["quantity"]), "数量", minimum=None)
            amt = parse_int(get(r, cols["amount"]), "金額", minimum=None)
            out.rows.append(SaleRow(n, sold_at, d, hour, code, name, qty, amt))
        except ValueError as e:
            out.errors.append({"row": n, "message": str(e) or "日時が読めません"})
    return out


def parse_manual(rows: list[list], first_row: int = 2, db: Session | None = None) -> ParsedSales:
    """「売上手入力_テンプレート」（日付、時、商品コード、商品名、数量、金額）を読む。金額が空なら価格×数量。"""
    out = ParsedSales(profile_name="売上手入力")
    for n, r in enumerate(rows, first_row):
        r = list(r) + [""] * (6 - len(r))
        if not any(cell(c) for c in r[:6]):
            continue
        try:
            d = parse_date(r[0])
            hour = parse_int(r[1], "時", allow_empty=True)
            if hour is not None and not 0 <= hour <= 23:
                raise ValueError("時は0〜23で入力してください")
            code, name = cell(r[2]), cell(r[3])
            if not code and not name:
                raise ValueError("商品コードか商品名を入れてください")
            qty = parse_int(r[4], "数量", minimum=None)
            amt = parse_int(r[5], "金額", minimum=None, allow_empty=True)
            if amt is None:
                p = find_product(db, code, name) if db is not None else None
                if p is None or p.price is None:
                    raise ValueError("金額が空で、商品の価格も登録されていません")
                amt = p.price * qty
            sold_at = f"{d}T{hour:02d}:00" if hour is not None else d
            out.rows.append(SaleRow(n, sold_at, d, hour, code, name, qty, amt))
        except ValueError as e:
            out.errors.append({"row": n, "message": str(e)})
    return out


# ---------------------------------------------------------------- プレビュー

def preview(db: Session, parsed: ParsedSales) -> dict:
    """件数・期間・合計金額・未登録商品・期間の重複を調べる。"""
    unknown: dict[tuple[str, str], int] = {}
    for r in parsed.rows:
        if find_product(db, r.code, r.name) is None:
            unknown[(r.code, r.name)] = unknown.get((r.code, r.name), 0) + 1
    dates = [r.sold_date for r in parsed.rows]
    period = (min(dates), max(dates)) if dates else (None, None)
    overlaps = []
    if dates:
        for imp in db.scalars(select(SalesImport).where(SalesImport.status == "done",
                                                        SalesImport.period_from <= period[1],
                                                        SalesImport.period_to >= period[0])):
            overlaps.append({"id": imp.id, "file_name": imp.file_name, "period_from": imp.period_from,
                             "period_to": imp.period_to, "row_count": imp.row_count})
    no_hour = sum(1 for r in parsed.rows if r.sold_hour is None)
    return {
        "count": len(parsed.rows), "errors": parsed.errors, "skipped": parsed.skipped,
        "period_from": period[0], "period_to": period[1], "total_amount": sum(r.amount for r in parsed.rows),
        "unknown_products": [{"code": c, "name": n, "rows": k} for (c, n), k in unknown.items()],
        "overlaps": overlaps, "no_hour_rows": no_hour, "profile": parsed.profile_name,
    }


# ---------------------------------------------------------------- 確定・取り消し

def commit(db: Session, parsed: ParsedSales, file_name: str, file_path: str | None, actor: str,
           register_unknown: bool = True, replace_overlap: bool = False, source: str = "screen") -> SalesImport:
    """取り込みを確定する（呼び出し側のトランザクションの中で）。"""
    pv = preview(db, parsed)
    if not parsed.rows:
        raise SalesError("取り込める行がありません")
    if pv["overlaps"] and not replace_overlap:
        names = "、".join(f'{o["file_name"]}（{o["period_from"]}〜{o["period_to"]}）' for o in pv["overlaps"])
        raise SalesError(f"取り込み済みの期間と重なっています：{names}。重なる期間を取り消して取り込むか、中止してください")
    if pv["unknown_products"] and not register_unknown:
        raise SalesError("未登録の商品があります。商品を登録してから取り込んでください")
    for o in pv["overlaps"]:
        void_import(db, o["id"], actor, source)
    imp = SalesImport(file_name=file_name, file_path=file_path, period_from=pv["period_from"],
                      period_to=pv["period_to"], profile_id=parsed.profile_id, row_count=len(parsed.rows), status="done")
    db.add(imp)
    db.flush()
    cache: dict[tuple[str, str], int] = {}
    created = []
    for r in parsed.rows:
        key = (r.code, r.name)
        if key not in cache:
            p = find_product(db, r.code, r.name)
            if p is None:
                p, _ = upsert_product(db, r.code or None, r.name or r.code, None, None, True, actor, source)
                created.append(p.name)
            cache[key] = p.id
        db.add(SaleLine(sold_at=r.sold_at, sold_date=r.sold_date, sold_hour=r.sold_hour, product_id=cache[key],
                        quantity=r.quantity, amount=r.amount, import_id=imp.id))
    audit.record(db, actor, source, "sales.import", f"sales_import:{imp.id}",
                 {"file": file_name, "rows": len(parsed.rows), "period": [pv["period_from"], pv["period_to"]],
                  "new_products": created, "replaced": [o["id"] for o in pv["overlaps"]]})
    return imp


def void_import(db: Session, import_id: int, actor: str, source: str = "screen") -> int:
    """取り込みを取り消す（status=voided、その取り込みの sale_line を削除。原本は残るので取り込み直せる）。"""
    imp = db.get(SalesImport, import_id)
    if imp is None or imp.status != "done":
        raise SalesError("取り消せる取り込みが見つかりません")
    n = db.execute(delete(SaleLine).where(SaleLine.import_id == import_id)).rowcount
    imp.status = "voided"
    audit.record(db, actor, source, "sales.void", f"sales_import:{import_id}", {"deleted_lines": n})
    return n

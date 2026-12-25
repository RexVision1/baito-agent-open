"""マスタ管理の API（詳細設計書 3章）：/api/admin/tasks、/patterns、/requirements、/day-offs、/categories、/products。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import AdminSession, admin_api
from app.models.staff import Staff
from app.services import master
from app.services.master import DAY_OFF_KINDS, MasterError
from app.services.parse import WEEKDAYS

router = APIRouter(prefix="/api/admin")


def _run(request: Request, fn):
    """1トランザクションで実行し、入力の誤りは 400 にする。"""
    try:
        with request.app.state.db.session() as db:
            return fn(db)
    except MasterError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------- 業務

class TaskIn(BaseModel):
    name: str


@router.get("/tasks")
def tasks(request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: [{"id": t.id, "name": t.name} for t in master.list_tasks(db)])


@router.post("/tasks")
def task_create(body: TaskIn, request: Request, s: AdminSession = Depends(admin_api)):
    def fn(db):
        t, created = master.get_or_create_task(db, body.name, s.user)
        if not created:
            raise MasterError(f"業務「{t.name}」はすでにあります")
        return {"id": t.id, "name": t.name}
    return _run(request, fn)


@router.put("/tasks/{task_id}")
def task_update(task_id: int, body: TaskIn, request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: (lambda t: {"id": t.id, "name": t.name})(
        master.rename_task(db, task_id, body.name, s.user)))


# ---------------------------------------------------------------- 勤務パターン

class PatternIn(BaseModel):
    name: str
    start_time: str
    end_time: str
    break_minutes: int = 0


def _pattern(p) -> dict:
    return {"id": p.id, "name": p.name, "start_time": p.start_time, "end_time": p.end_time,
            "break_minutes": p.break_minutes}


@router.get("/patterns")
def patterns(request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: [_pattern(p) for p in master.list_patterns(db)])


@router.post("/patterns")
def pattern_create(body: PatternIn, request: Request, s: AdminSession = Depends(admin_api)):
    def fn(db):
        if master.pattern_by_name(db, body.name):
            raise MasterError(f"勤務パターン「{body.name}」はすでにあります")
        return _pattern(master.upsert_pattern(db, body.name, body.start_time, body.end_time, body.break_minutes,
                                              s.user)[0])
    return _run(request, fn)


@router.put("/patterns/{pattern_id}")
def pattern_update(pattern_id: int, body: PatternIn, request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: _pattern(master.upsert_pattern(
        db, body.name, body.start_time, body.end_time, body.break_minutes, s.user, pattern_id=pattern_id)[0]))


# ---------------------------------------------------------------- 必要人数

class RequirementIn(BaseModel):
    weekday: int            # 0=月〜6=日
    pattern_id: int
    task_id: int | None = None
    required: int


def _req(r) -> dict:
    return {"id": r.id, "weekday": r.weekday, "weekday_label": WEEKDAYS[r.weekday], "pattern_id": r.pattern_id,
            "task_id": r.task_id, "required": r.required}


@router.get("/requirements")
def requirements(request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: [_req(r) for r in master.list_requirements(db)])


@router.post("/requirements")
@router.put("/requirements")
def requirement_set(body: RequirementIn, request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: _req(master.set_requirement(db, body.weekday, body.pattern_id, body.task_id,
                                                                body.required, s.user)[0]))


# ---------------------------------------------------------------- 希望休・勤務不可

class DayOffIn(BaseModel):
    staff_id: int
    date: str
    kind: str = "wish"      # wish / unavailable
    memo: str | None = None


def _day_off(d, names: dict[int, str]) -> dict:
    return {"id": d.id, "staff_id": d.staff_id, "staff_name": names.get(d.staff_id), "date": d.date, "kind": d.kind,
            "kind_label": DAY_OFF_KINDS[d.kind], "memo": d.memo}


def _names(db) -> dict[int, str]:
    from sqlalchemy import select
    return {sid: n for sid, n in db.execute(select(Staff.id, Staff.name))}


@router.get("/day-offs")
def day_offs(request: Request, date_from: str, date_to: str, staff_id: int | None = None,
             s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: [_day_off(d, _names(db)) for d in
                                     master.list_day_offs(db, date_from, date_to, staff_id)])


@router.post("/day-offs")
def day_off_set(body: DayOffIn, request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: _day_off(master.set_day_off(db, body.staff_id, body.date, body.kind, body.memo,
                                                                s.user)[0], _names(db)))


@router.delete("/day-offs/{day_off_id}")
def day_off_delete(day_off_id: int, request: Request, s: AdminSession = Depends(admin_api)):
    _run(request, lambda db: master.delete_day_off(db, day_off_id, s.user))
    return {"ok": True}


# ---------------------------------------------------------------- 商品・カテゴリ

class CategoryIn(BaseModel):
    name: str


@router.get("/categories")
def categories(request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: [{"id": c.id, "name": c.name} for c in master.list_categories(db)])


@router.post("/categories")
def category_create(body: CategoryIn, request: Request, s: AdminSession = Depends(admin_api)):
    def fn(db):
        c, created = master.get_or_create_category(db, body.name, s.user)
        if not created:
            raise MasterError(f"カテゴリ「{c.name}」はすでにあります")
        return {"id": c.id, "name": c.name}
    return _run(request, fn)


class ProductIn(BaseModel):
    name: str
    code: str | None = None
    category: str | None = None   # カテゴリ名（なければ作る）
    price: int | None = None
    active: bool = True


def _product(p, cats: dict[int, str]) -> dict:
    return {"id": p.id, "code": p.code, "name": p.name, "category_id": p.category_id,
            "category": cats.get(p.category_id), "price": p.price, "active": bool(p.active)}


def _cats(db) -> dict[int, str]:
    return {c.id: c.name for c in master.list_categories(db)}


@router.get("/products")
def products(request: Request, active_only: bool = False, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: [_product(p, _cats(db)) for p in master.list_products(db, active_only)])


@router.post("/products")
def product_create(body: ProductIn, request: Request, s: AdminSession = Depends(admin_api)):
    def fn(db):
        if master.find_product(db, body.code, None if body.code else body.name):
            raise MasterError("同じ商品がすでにあります（商品コードか商品名が同じ）")
        return _product(master.upsert_product(db, body.code, body.name, body.category, body.price, body.active,
                                              s.user)[0], _cats(db))
    return _run(request, fn)


@router.put("/products/{product_id}")
def product_update(product_id: int, body: ProductIn, request: Request, s: AdminSession = Depends(admin_api)):
    return _run(request, lambda db: _product(master.upsert_product(
        db, body.code, body.name, body.category, body.price, body.active, s.user, product_id=product_id)[0], _cats(db)))

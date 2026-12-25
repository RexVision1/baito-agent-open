"""マスタ管理（A-08）：業務、勤務パターン、必要人数、希望休、商品カテゴリ、商品、スタッフの勤務条件・担当業務。

画面・API・取り込みフォルダの3か所から同じ関数を呼ぶ。入力の誤りは MasterError（メッセージは画面にそのまま出す）。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.sales import Product, ProductCategory
from app.models.shift import DayOff, ShiftPattern, StaffingRequirement
from app.models.staff import Staff, StaffSkill, Task
from app.services import audit
from app.services.parse import parse_date, parse_time, parse_weekdays

DAY_OFF_KINDS = {"wish": "希望休", "unavailable": "勤務不可"}


class MasterError(ValueError):
    pass


def _name(v: str | None, label: str, max_len: int = 40) -> str:
    v = (v or "").strip()
    if not v or len(v) > max_len:
        raise MasterError(f"{label}は1〜{max_len}文字で入力してください")
    return v


def _wrap(fn):
    """parse.* の ValueError を MasterError にそろえる。"""
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except MasterError:
            raise
        except ValueError as e:
            raise MasterError(str(e))
    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    return inner


# ---------------------------------------------------------------- 業務

def list_tasks(db: Session) -> list[Task]:
    return list(db.scalars(select(Task).order_by(Task.id)))


def get_or_create_task(db: Session, name: str, actor: str, source: str = "screen") -> tuple[Task, bool]:
    name = _name(name, "業務名", 20)
    task = db.scalar(select(Task).where(Task.name == name))
    if task:
        return task, False
    task = Task(name=name)
    db.add(task)
    db.flush()
    audit.record(db, actor, source, "task.create", f"task:{task.id}", {"name": name})
    return task, True


def rename_task(db: Session, task_id: int, name: str, actor: str) -> Task:
    task = db.get(Task, task_id) or _missing("業務")
    name = _name(name, "業務名", 20)
    if db.scalar(select(Task).where(Task.name == name, Task.id != task_id)):
        raise MasterError(f"業務「{name}」はすでにあります")
    audit.record(db, actor, "screen", "task.update", f"task:{task_id}", {"before": task.name, "after": name})
    task.name = name
    return task


def _missing(label: str):
    raise MasterError(f"{label}が見つかりません")


# ---------------------------------------------------------------- 勤務パターン

@_wrap
def upsert_pattern(db: Session, name: str, start: str, end: str, break_minutes: int, actor: str,
                   source: str = "screen", pattern_id: int | None = None) -> tuple[ShiftPattern, bool]:
    """勤務パターンを登録・更新する。pattern_id がなければ名前で探す。(パターン, 新規か)。"""
    name = _name(name, "勤務パターン名", 20)
    start, end = parse_time(start), parse_time(end)
    if start == end:
        raise MasterError("開始と終了が同じです")
    if break_minutes is None or break_minutes < 0 or break_minutes > 180:
        raise MasterError("休憩は0〜180分にしてください")
    if pattern_id is not None:
        p = db.get(ShiftPattern, pattern_id) or _missing("勤務パターン")
        if db.scalar(select(ShiftPattern).where(ShiftPattern.name == name, ShiftPattern.id != pattern_id)):
            raise MasterError(f"勤務パターン「{name}」はすでにあります")
    else:
        p = db.scalar(select(ShiftPattern).where(ShiftPattern.name == name))
    created = p is None
    if created:
        p = ShiftPattern(name=name)
        db.add(p)
    before = None if created else {"name": p.name, "start": p.start_time, "end": p.end_time, "break": p.break_minutes}
    p.name, p.start_time, p.end_time, p.break_minutes = name, start, end, int(break_minutes)
    db.flush()
    audit.record(db, actor, source, "pattern.create" if created else "pattern.update", f"shift_pattern:{p.id}",
                 {"before": before, "after": {"name": name, "start": start, "end": end, "break": break_minutes}})
    return p, created


def list_patterns(db: Session) -> list[ShiftPattern]:
    return list(db.scalars(select(ShiftPattern).order_by(ShiftPattern.start_time, ShiftPattern.id)))


def pattern_by_name(db: Session, name: str) -> ShiftPattern | None:
    return db.scalar(select(ShiftPattern).where(ShiftPattern.name == (name or "").strip()))


# ---------------------------------------------------------------- 必要人数

def set_requirement(db: Session, weekday: int, pattern_id: int, task_id: int | None, required: int, actor: str,
                    source: str = "screen") -> tuple[StaffingRequirement, bool]:
    """曜日×勤務パターン×業務の必要人数を決める（あれば更新）。(行, 新規か)。"""
    if not 0 <= weekday <= 6:
        raise MasterError("曜日が正しくありません")
    if db.get(ShiftPattern, pattern_id) is None:
        raise MasterError("勤務パターンが見つかりません")
    if task_id is not None and db.get(Task, task_id) is None:
        raise MasterError("業務が見つかりません")
    if required is None or not 0 <= required <= 50:
        raise MasterError("必要人数は0〜50人にしてください")
    q = select(StaffingRequirement).where(StaffingRequirement.weekday == weekday,
                                          StaffingRequirement.pattern_id == pattern_id)
    q = q.where(StaffingRequirement.task_id.is_(None) if task_id is None else StaffingRequirement.task_id == task_id)
    row = db.scalar(q)
    created = row is None
    if created:
        row = StaffingRequirement(weekday=weekday, pattern_id=pattern_id, task_id=task_id, required=required)
        db.add(row)
    before = None if created else row.required
    row.required = required
    db.flush()
    audit.record(db, actor, source, "requirement.set", f"staffing_requirement:{row.id}",
                 {"weekday": weekday, "pattern_id": pattern_id, "task_id": task_id, "before": before, "after": required})
    return row, created


def list_requirements(db: Session) -> list[StaffingRequirement]:
    return list(db.scalars(select(StaffingRequirement).order_by(
        StaffingRequirement.weekday, StaffingRequirement.pattern_id, StaffingRequirement.task_id)))


# ---------------------------------------------------------------- 希望休・勤務不可

@_wrap
def set_day_off(db: Session, staff_id: int, day: str, kind: str, memo: str | None, actor: str,
                source: str = "screen") -> tuple[DayOff, bool]:
    if kind not in DAY_OFF_KINDS:
        raise MasterError("種類は wish（希望休）か unavailable（勤務不可）にしてください")
    if db.get(Staff, staff_id) is None:
        raise MasterError("スタッフが見つかりません")
    day = parse_date(day)
    row = db.scalar(select(DayOff).where(DayOff.staff_id == staff_id, DayOff.date == day))
    created = row is None
    if created:
        row = DayOff(staff_id=staff_id, date=day, kind=kind)
        db.add(row)
    row.kind, row.memo = kind, (memo or None)
    db.flush()
    audit.record(db, actor, source, "day_off.set", f"day_off:{row.id}",
                 {"staff_id": staff_id, "date": day, "kind": kind})
    return row, created


def delete_day_off(db: Session, day_off_id: int, actor: str) -> None:
    row = db.get(DayOff, day_off_id) or _missing("希望休")
    audit.record(db, actor, "screen", "day_off.delete", f"day_off:{day_off_id}",
                 {"staff_id": row.staff_id, "date": row.date, "kind": row.kind})
    db.delete(row)


@_wrap
def list_day_offs(db: Session, date_from: str, date_to: str, staff_id: int | None = None) -> list[DayOff]:
    q = select(DayOff).where(DayOff.date >= parse_date(date_from), DayOff.date <= parse_date(date_to))
    if staff_id is not None:
        q = q.where(DayOff.staff_id == staff_id)
    return list(db.scalars(q.order_by(DayOff.date, DayOff.staff_id)))


# ---------------------------------------------------------------- 商品・カテゴリ

def get_or_create_category(db: Session, name: str, actor: str, source: str = "screen") -> tuple[ProductCategory, bool]:
    name = _name(name, "カテゴリ名", 30)
    c = db.scalar(select(ProductCategory).where(ProductCategory.name == name))
    if c:
        return c, False
    c = ProductCategory(name=name)
    db.add(c)
    db.flush()
    audit.record(db, actor, source, "category.create", f"product_category:{c.id}", {"name": name})
    return c, True


def list_categories(db: Session) -> list[ProductCategory]:
    return list(db.scalars(select(ProductCategory).order_by(ProductCategory.id)))


def find_product(db: Session, code: str | None, name: str | None) -> Product | None:
    """商品コード、なければ商品名で探す（詳細設計書 8章）。"""
    code, name = (code or "").strip(), (name or "").strip()
    if code:
        p = db.scalar(select(Product).where(Product.code == code))
        if p:
            return p
    if name:
        return db.scalar(select(Product).where(Product.name == name).order_by(Product.active.desc(), Product.id))
    return None


def upsert_product(db: Session, code: str | None, name: str, category: str | None, price: int | None,
                   active: bool, actor: str, source: str = "screen",
                   product_id: int | None = None) -> tuple[Product, bool]:
    name = _name(name, "商品名", 60)
    code = (code or "").strip() or None
    if price is not None and price < 0:
        raise MasterError("価格は0円以上にしてください")
    p = (db.get(Product, product_id) or _missing("商品")) if product_id else find_product(db, code, name)
    if code:
        other = db.scalar(select(Product).where(Product.code == code))
        if other and (p is None or other.id != p.id):
            raise MasterError(f"商品コード {code} はすでに「{other.name}」で使われています")
    cat_id = get_or_create_category(db, category, actor, source)[0].id if (category or "").strip() else None
    created = p is None
    if created:
        p = Product(name=name)
        db.add(p)
    before = None if created else {"code": p.code, "name": p.name, "category_id": p.category_id, "price": p.price,
                                   "active": p.active}
    p.code, p.name, p.price, p.active = code, name, price, int(active)
    if cat_id is not None or created:
        p.category_id = cat_id
    db.flush()
    audit.record(db, actor, source, "product.create" if created else "product.update", f"product:{p.id}",
                 {"before": before, "after": {"code": code, "name": name, "category_id": p.category_id,
                                              "price": price, "active": int(active)}})
    return p, created


def list_products(db: Session, active_only: bool = False) -> list[Product]:
    q = select(Product).order_by(Product.active.desc(), Product.category_id, Product.id)
    if active_only:
        q = q.where(Product.active == 1)
    return list(db.scalars(q))


# ---------------------------------------------------------------- スタッフの勤務条件・担当業務

@dataclass
class StaffProfile:
    available_weekdays: str | None = None   # "月,水,金" または "0,2,4"
    available_from: str | None = None
    available_to: str | None = None
    weekly_max_minutes: int | None = None
    is_minor: bool = False
    notify_channel: str | None = None
    notify_address: str | None = None
    skills: list[str] | None = None          # 業務名。None なら変えない


NOTIFY_CHANNELS = {"line", "slack", "mail"}


@_wrap
def set_staff_profile(db: Session, staff: Staff, prof: StaffProfile, actor: str, source: str = "screen") -> list[str]:
    """勤務条件と担当業務を設定する。新しく作った業務名の一覧を返す。"""
    wd = parse_weekdays(prof.available_weekdays) if prof.available_weekdays else ""
    af = parse_time(prof.available_from) if prof.available_from else None
    at = parse_time(prof.available_to) if prof.available_to else None
    if prof.weekly_max_minutes is not None and not 0 <= prof.weekly_max_minutes <= 7 * 24 * 60:
        raise MasterError("週の上限時間が正しくありません")
    ch = (prof.notify_channel or "").strip().lower() or None
    if ch is not None and ch not in NOTIFY_CHANNELS:
        raise MasterError("連絡手段は line・slack・mail のどれかにしてください")
    before = {"weekdays": staff.available_weekdays, "from": staff.available_from, "to": staff.available_to,
              "weekly_max": staff.weekly_max_minutes, "minor": staff.is_minor}
    staff.available_weekdays = wd or None
    staff.available_from, staff.available_to = af, at
    staff.weekly_max_minutes = prof.weekly_max_minutes
    staff.is_minor = int(prof.is_minor)
    staff.notify_channel = ch
    staff.notify_address = (prof.notify_address or "").strip() or None
    created_tasks: list[str] = []
    if prof.skills is not None:
        ids = []
        for n in prof.skills:
            task, new = get_or_create_task(db, n, actor, source)
            ids.append(task.id)
            if new:
                created_tasks.append(task.name)
        db.execute(delete(StaffSkill).where(StaffSkill.staff_id == staff.id))
        for tid in sorted(set(ids)):
            db.add(StaffSkill(staff_id=staff.id, task_id=tid))
    db.flush()
    audit.record(db, actor, source, "staff.profile", f"staff:{staff.id}",
                 {"before": before, "after": {"weekdays": staff.available_weekdays, "from": af, "to": at,
                                              "weekly_max": staff.weekly_max_minutes, "minor": staff.is_minor,
                                              "skills": prof.skills}})
    return created_tasks


def staff_skills(db: Session) -> dict[int, list[str]]:
    rows = db.execute(select(StaffSkill.staff_id, Task.name).join(Task, Task.id == StaffSkill.task_id)
                      .order_by(Task.id))
    out: dict[int, list[str]] = {}
    for sid, name in rows:
        out.setdefault(sid, []).append(name)
    return out

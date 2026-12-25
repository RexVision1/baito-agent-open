"""取り込みフォルダの API（詳細設計書 8章）：GET /api/admin/imports、POST /api/admin/imports/{id}/confirm、/cancel。

POST /api/admin/imports/scan（今すぐ全フォルダを見直す）と GET /api/admin/imports/{id}（プレビュー）は、画面のために足したもの。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import AdminSession, admin_api
from app.models.common import FileImport
from app.services.imports import ImportError_, import_dict, list_imports
from app.services.master import MasterError
from app.services.sales import SalesError
from app.services.staff import StaffError

router = APIRouter(prefix="/api/admin/imports")


@router.get("")
def imports(request: Request, status: str | None = None, s: AdminSession = Depends(admin_api)):
    with request.app.state.db.session() as db:
        return {"base_dir": str(request.app.state.imports.base()),
                "items": [import_dict(fi) for fi in list_imports(db, status)]}


@router.post("/scan")
def scan(request: Request, s: AdminSession = Depends(admin_api)):
    try:
        return request.app.state.imports.scan()
    except OSError as e:
        raise HTTPException(500, f"取り込みフォルダを読めません（{e}）")


@router.get("/{import_id}")
def detail(import_id: int, request: Request, s: AdminSession = Depends(admin_api)):
    with request.app.state.db.session() as db:
        fi = db.get(FileImport, import_id)
        if fi is None:
            raise HTTPException(404, "見つかりません")
        return import_dict(fi, with_preview=True)


class ConfirmIn(BaseModel):
    register_unknown: bool = True    # 売上：未登録の商品を登録して取り込む
    replace_overlap: bool = False    # 売上：取り込み済みの期間と重なるとき、それを取り消して取り込む


@router.post("/{import_id}/confirm")
def confirm(import_id: int, request: Request, body: ConfirmIn | None = None, s: AdminSession = Depends(admin_api)):
    body = body or ConfirmIn()
    try:
        counts = request.app.state.imports.confirm(import_id, s.user, register_unknown=body.register_unknown,
                                                   replace_overlap=body.replace_overlap)
    except (ImportError_, SalesError, MasterError, StaffError) as e:
        raise HTTPException(409 if isinstance(e, SalesError) else 400, str(e))
    return {"ok": True, "counts": counts}


@router.post("/{import_id}/cancel")
def cancel(import_id: int, request: Request, s: AdminSession = Depends(admin_api)):
    try:
        request.app.state.imports.cancel(import_id, s.user)
    except ImportError_ as e:
        raise HTTPException(400, str(e))
    return {"ok": True}

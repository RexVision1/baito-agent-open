"""起動（詳細設計書 1章 main.py）。

    python -m app.main                       # settings.toml を使う
    python -m app.main --settings 別の.toml
"""

from __future__ import annotations

import argparse
import logging
from contextlib import asynccontextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.auth import LoginRequired, LoginThrottle, SessionStore
from app.config import AppSettings, load_settings
from app.db import Database
from app.jobs.import_watch import ImportWatcher
from app.routers import admin_pages, api_admin, api_imports, api_master, kiosk
from app.services.face import FaceCipher, FaceService, PendingFacePunches
from app.services.face_engine import FaceEngine
from app.services.imports import ImportService

log = logging.getLogger("app")
ROOT = Path(__file__).resolve().parent.parent


def create_app(settings: AppSettings, face: FaceService | None = None) -> FastAPI:
    """アプリを作る。face を渡さなければ settings.toml のモデルを読み込む（試験では偽物を渡す）。"""
    db = Database(settings.db_path)
    db.create_all()

    face_error = ""
    if face is None:
        try:
            engine = FaceEngine(settings.face_engine, settings.detector_model, settings.recognizer_model)
            face = FaceService(engine, FaceCipher(settings.face_key_path))
        except Exception as e:  # モデルがなくても、暗証番号での打刻と管理画面は使えるようにする
            face_error = str(e)
            log.error("顔認証を使えません: %s", e)

    imports = ImportService(db, settings.data_dir, settings.import_stable_sec)
    watcher = ImportWatcher(imports, settings.import_scan_interval_sec, settings.import_stable_sec)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.import_watch:
            watcher.start()  # 取り込みフォルダを作り、見張りを始める（起動時に1回全フォルダを見る）
        yield
        watcher.stop()

    app = FastAPI(title="バイト先用AIエージェント", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.face = face
    app.state.face_error = face_error
    app.state.sessions = SessionStore(settings.session_hours)
    app.state.throttle = LoginThrottle()
    app.state.pending = PendingFacePunches()
    app.state.imports = imports

    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(admin_pages.router)
    app.include_router(api_admin.router)
    app.include_router(api_master.router)
    app.include_router(api_imports.router)
    app.include_router(kiosk.router)

    @app.exception_handler(LoginRequired)
    def _login_required(request: Request, exc: LoginRequired):
        return RedirectResponse("/admin/login", status_code=303)

    @app.get("/")
    def _root():
        return RedirectResponse("/admin", status_code=303)

    return app


def setup_logging(logs_dir: Path) -> None:
    """アプリログを日ごとのファイルに出し、90日分残す（基本設計書 10章）。暗証番号・パスワード・顔画像は出さない。"""
    logs_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file = TimedRotatingFileHandler(logs_dir / "app.log", when="midnight", backupCount=90, encoding="utf-8")
    file.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file)
    root.addHandler(console)


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="バイト先用AIエージェント")
    ap.add_argument("--settings", default=str(ROOT / "settings.toml"))
    args = ap.parse_args()
    settings = load_settings(args.settings)
    setup_logging(settings.logs_dir)
    app = create_app(settings)
    ssl = {}
    if settings.ssl_certfile and settings.ssl_keyfile:
        ssl = {"ssl_certfile": str(settings.ssl_certfile), "ssl_keyfile": str(settings.ssl_keyfile)}
    log.info("起動します（http%s://%s:%d）", "s" if ssl else "", settings.host, settings.port)
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None, **ssl)


if __name__ == "__main__":
    main()

"""取り込みフォルダの見張り（詳細設計書 8章「検知」）。

- watchdog でフォルダを見張り、ファイルが置かれたら少し待って（書き込み完了を待つ）読み取る
- 取りこぼし対策として、起動時と scan_interval_sec ごと（既定5分）にも全フォルダを見直す
- 書き込み中のファイルがあれば、1秒ごとに見直す
- 設定でフォルダの場所（import.base_dir）が変わったら、見張る場所を切り替える（10秒ごとに確かめる）
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from app.services.imports import ImportService

log = logging.getLogger(__name__)
BASE_CHECK_SEC = 10


class ImportWatcher:
    def __init__(self, service: ImportService, interval_sec: float, stable_sec: float):
        self.service = service
        self.interval = interval_sec
        self.stable = stable_sec
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._observer = None
        self._watched: Path | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="import-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._stop_observer()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ------------------------------------------------------------ watchdog

    def _stop_observer(self) -> None:
        if self._observer is not None:
            self._observer.stop()
            self._observer = None

    def _watch(self, base: Path) -> None:
        """base を見張る（フォルダを作ってから）。watchdog が使えなければ定期の見直しだけにする。"""
        self._stop_observer()
        self._watched = base
        try:
            self.service.ensure_layout()
        except OSError as e:
            log.error("取り込みフォルダを作れません（%s）：%s", base, e)
            return
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            log.warning("watchdog がないため、%d秒ごとの見直しだけで取り込みます", self.interval)
            return
        wake = self._wake

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if not event.is_directory:
                    wake.set()

        try:
            obs = Observer()
            obs.schedule(Handler(), str(base), recursive=True)
            obs.daemon = True
            obs.start()
            self._observer = obs
            log.info("取り込みフォルダを見張っています：%s", base)
        except OSError as e:
            log.warning("フォルダを見張れません（%s）。%d秒ごとの見直しだけで取り込みます", e, self.interval)

    # ------------------------------------------------------------ ループ

    def _scan(self) -> dict:
        try:
            return self.service.scan()
        except Exception:
            log.exception("取り込みフォルダの見直しで問題が起きました")
            return {"waiting_write": 0}

    def _loop(self) -> None:
        next_scan = 0.0  # 起動時にまず1回見る
        while not self._stop.is_set():
            try:
                base = self.service.base()
                if base != self._watched:
                    self._watch(base)
                    next_scan = 0.0
            except Exception:
                log.exception("取り込みフォルダの場所を確かめられません")
            wait = max(0.0, min(next_scan - time.monotonic(), BASE_CHECK_SEC))
            if self._wake.wait(timeout=wait):
                self._wake.clear()
                if self._stop.wait(self.stable + 0.5):  # 書き込みが落ち着くのを待つ
                    return
                next_scan = 0.0
            if self._stop.is_set():
                return
            if time.monotonic() >= next_scan:
                r = self._scan()
                next_scan = time.monotonic() + (1.0 if r.get("waiting_write") else self.interval)

"""运行日志层。

特性：
  * 双通道输出：全局 logs/app.log + 按场次归档的 logs/sessions/*.log
  * 内存环形缓冲 + 队列，供 UI 增量拉取，避免跨线程直接操作 Tk 控件
  * 单行结构化格式：[时间.毫秒] [级别] [来源] 消息
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")
MAX_APP_LOG_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Record:
    ts: float
    level: str
    source: str
    message: str

    def format(self) -> str:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.ts))
        millis = int((self.ts % 1) * 1000)
        return f"[{stamp}.{millis:03d}] [{self.level:<5}] [{self.source}] {self.message}"

    def clock(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.ts)) + f".{int((self.ts % 1) * 1000):03d}"


class EventLog:
    def __init__(self, app_path: Path, memory_size: int = 4000) -> None:
        self._lock = threading.Lock()
        self._records: deque[Record] = deque(maxlen=memory_size)
        self._pending: list[Record] = []
        self._app_path = Path(app_path)
        self._app_fh = None
        self._session_path: Path | None = None
        self._session_fh = None
        self._rotate_app_log()
        try:
            self._app_fh = open(self._app_path, "a", encoding="utf-8", buffering=1)
        except OSError:
            self._app_fh = None

    # ------------------------------------------------------------------ #
    def _rotate_app_log(self) -> None:
        try:
            if self._app_path.exists() and self._app_path.stat().st_size > MAX_APP_LOG_BYTES:
                backup = self._app_path.with_name("app.log.1")
                if backup.exists():
                    backup.unlink()
                self._app_path.rename(backup)
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    def log(self, level: str, message: str, source: str = "app") -> Record:
        level = level.upper() if level.upper() in LEVELS else "INFO"
        record = Record(ts=time.time(), level=level, source=source, message=message)
        line = record.format()
        with self._lock:
            self._records.append(record)
            self._pending.append(record)
            for fh in (self._app_fh, self._session_fh):
                if fh is None:
                    continue
                try:
                    fh.write(line + "\n")
                    fh.flush()
                except (OSError, ValueError):
                    pass
        return record

    def debug(self, message: str, source: str = "app") -> None:
        self.log("DEBUG", message, source)

    def info(self, message: str, source: str = "app") -> None:
        self.log("INFO", message, source)

    def warn(self, message: str, source: str = "app") -> None:
        self.log("WARN", message, source)

    def error(self, message: str, source: str = "app") -> None:
        self.log("ERROR", message, source)

    # ------------------------------------------------------------------ #
    def open_session(self, path: Path, header: str = "") -> None:
        with self._lock:
            self.close_session_locked()
            try:
                self._session_fh = open(path, "a", encoding="utf-8", buffering=1)
                self._session_path = Path(path)
                if header:
                    self._session_fh.write(f"# {header}\n")
                    self._session_fh.flush()
            except OSError:
                self._session_fh = None
                self._session_path = None

    def close_session(self) -> None:
        with self._lock:
            self.close_session_locked()

    def close_session_locked(self) -> None:
        if self._session_fh is not None:
            try:
                self._session_fh.close()
            except OSError:
                pass
        self._session_fh = None
        self._session_path = None

    @property
    def session_path(self) -> Path | None:
        return self._session_path

    # ------------------------------------------------------------------ #
    def drain(self) -> list[Record]:
        """取出自上次调用以来新增的记录（供 UI 定时器消费）。"""
        with self._lock:
            if not self._pending:
                return []
            items = self._pending
            self._pending = []
            return items

    def snapshot(self) -> list[Record]:
        with self._lock:
            return list(self._records)

    def close(self) -> None:
        with self._lock:
            self.close_session_locked()
            if self._app_fh is not None:
                try:
                    self._app_fh.close()
                except OSError:
                    pass
                self._app_fh = None

"""配置持久化层。

职责：JSON 读写、原子写入、损坏文件隔离。不含任何业务判断。
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from .models import AppConfig


class ConfigStore:
    """把 AppConfig 落盘到 <base_dir>/data/config.json。"""

    def __init__(self, base_dir: Path | str) -> None:
        self.base_dir = Path(base_dir)
        self.data_dir = self.base_dir / "data"
        self.logs_dir = self.base_dir / "logs"
        self.sessions_dir = self.logs_dir / "sessions"
        for directory in (self.data_dir, self.logs_dir, self.sessions_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "config.json"
        self.backup_path = self.data_dir / "config.bak.json"
        self.tmp_path = self.data_dir / "config.json.tmp"

    # ------------------------------------------------------------------ #
    def load(self) -> tuple[AppConfig, str | None]:
        """读取配置。返回 (配置, 警告信息)。

        文件不存在 -> 返回空配置且不报警告（首次启动的正常情况）。
        文件损坏   -> 隔离为 config.corrupt-<ts>.json，返回空配置并给出警告。
        """
        if not self.path.exists():
            return AppConfig(), None
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("配置文件根节点不是对象")
            return AppConfig.from_dict(data), None
        except Exception as exc:  # noqa: BLE001 - 任何解析失败都走隔离流程
            stamp = time.strftime("%Y%m%d-%H%M%S")
            quarantine = self.data_dir / f"config.corrupt-{stamp}.json"
            try:
                shutil.copy2(self.path, quarantine)
            except OSError:
                quarantine = None  # type: ignore[assignment]
            where = f"已备份到 {quarantine.name}" if quarantine else "备份失败"
            return AppConfig(), f"配置文件无法解析（{exc}），{where}，本次以空配置启动。"

    # ------------------------------------------------------------------ #
    def save(self, config: AppConfig) -> None:
        """原子写入：先写临时文件并 fsync，再 os.replace 覆盖，避免断电损坏。"""
        payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
        with open(self.tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if self.path.exists():
            try:
                shutil.copy2(self.path, self.backup_path)
            except OSError:
                pass
        os.replace(self.tmp_path, self.path)

    # ------------------------------------------------------------------ #
    def session_log_path(self, plan_name: str) -> Path:
        """为一次监控生成按场次归档的日志文件路径。"""
        safe = "".join(ch for ch in plan_name if ch.isalnum() or ch in "-_")[:32] or "plan"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return self.sessions_dir / f"{stamp}_{safe}.log"

    def app_log_path(self) -> Path:
        return self.logs_dir / "app.log"

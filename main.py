"""抢票准备助手 —— 程序入口。

用法：
    python main.py            启动图形界面
    python main.py --check    只做环境与逻辑自检，不弹窗口
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def enable_dpi_awareness() -> None:
    """让高分屏下的文字不糊。失败无所谓。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[name-defined]
        except Exception:  # noqa: BLE001
            pass


def run_self_check() -> int:
    """无界面自检：验证依赖、配置读写、时间解析与调度逻辑。"""
    from core.clock import Clock
    from core.eventlog import EventLog
    from core.models import Plan, Settings, TicketTier, parse_dt, validate_plan
    from core.scheduler import MonitorEngine, fmt_countdown
    from core.store import ConfigStore

    print(f"Python {sys.version.split()[0]}")
    try:
        import tkinter

        print(f"Tkinter {tkinter.TkVersion} 可用")
    except ImportError:
        print("Tkinter 不可用：请安装带 tcl/tk 的官方 Python 发行版")
        return 2

    store = ConfigStore(BASE_DIR)
    cfg, warning = store.load()
    print(f"配置目录 {store.data_dir}（方案 {len(cfg.plans)} 个，观演人 {len(cfg.attendees)} 位）")
    if warning:
        print(f"配置警告：{warning}")

    import json

    from core.models import AppConfig

    payload = json.dumps(cfg.to_dict(), ensure_ascii=False)
    AppConfig.from_dict(json.loads(payload))
    print("配置序列化往返正常（未写入磁盘）")

    sale = parse_dt("2026-12-20 12:00:00")
    assert sale is not None, "时间解析失败"
    plan = Plan(
        title="自检方案",
        sale_time="2026-12-20 12:00:00",
        session_time="2027-01-10 19:30",
        tiers=[TicketTier(name="内场", price=1880)],
        attendee_ids=["att-demo"],
    )
    errors = validate_plan(plan)
    print(f"校验结果：{errors or '通过'}")

    log = EventLog(store.app_log_path())
    engine = MonitorEngine(Clock(), log)
    ok, message = engine.start(plan, Settings())
    print(f"调度引擎：{'启动成功' if ok else '启动失败'} — {message}")
    if ok:
        print(f"剩余时间 {fmt_countdown(engine.remaining())}")
        engine.stop("自检结束")
    log.close()
    print("自检完成")
    return 0


def _fatal(message: str) -> None:
    """用 pythonw 启动时没有控制台，异常必须用系统弹窗告诉用户，否则完全静默。"""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "抢票准备助手 · 启动失败", 0x10)
            return
        except Exception:  # noqa: BLE001
            pass
    print(message)


def main() -> int:
    if "--check" in sys.argv:
        return run_self_check()

    enable_dpi_awareness()
    try:
        from ui.app import App
    except ImportError as exc:
        _fatal(
            f"缺少依赖：{exc}\n\n"
            "请使用带有 tkinter 的官方 Python 运行，例如：\n"
            "    py -3.12 main.py\n\n"
            "如不确定，可先运行 python main.py --check 做环境自检。"
        )
        return 2

    try:
        app = App(BASE_DIR)
    except Exception as exc:  # noqa: BLE001
        _fatal(f"初始化界面失败：\n{exc}")
        return 3

    try:
        app.mainloop()
    except Exception as exc:  # noqa: BLE001
        _fatal(f"运行过程中出现未处理的异常：\n{exc}")
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

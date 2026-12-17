"""倒计时与提醒调度引擎。

纯逻辑模块：不引用 Tkinter、不弹窗、不打开浏览器。对外只暴露
start / stop / poll 三个动作，所有需要副作用的行为（响铃、开页面、
高亮界面）都以事件形式交给 UI 层执行，便于单独测试与替换。

事件类型：
  reminder   {minutes, remaining}   到达某个提醒节点
  checklist  {lead}                 进入开售前核对窗口
  open       {url, auto}            建议打开购票页
  onsale     {remaining}            已到开售时刻
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .clock import Clock
from .eventlog import EventLog
from .models import Plan, Settings


@dataclass
class MonitorSession:
    plan_id: str
    plan_title: str
    purchase_url: str
    sale_ts: float
    started_ts: float
    started_wall: float
    reminders: list[int] = field(default_factory=list)
    auto_open: bool = False
    auto_open_lead: int = 60
    checklist_lead: int = 60
    fired: set[str] = field(default_factory=set)
    browser_opened: bool = False
    checklist_announced: bool = False
    onsale_logged: bool = False


class MonitorEngine:
    def __init__(self, clock: Clock, log: EventLog) -> None:
        self._clock = clock
        self._log = log
        self._session: MonitorSession | None = None

    # ------------------------------------------------------------------ #
    @property
    def running(self) -> bool:
        return self._session is not None

    @property
    def session(self) -> MonitorSession | None:
        return self._session

    def remaining(self) -> float | None:
        if self._session is None:
            return None
        return self._session.sale_ts - self._clock.now()

    # ------------------------------------------------------------------ #
    def start(self, plan: Plan, settings: Settings) -> tuple[bool, str]:
        """启动监控。返回 (是否成功, 提示信息)。"""
        if self._session is not None:
            return False, "已有监控任务在运行，请先停止。"

        sale_ts = plan.sale_ts
        if sale_ts is None:
            return False, "开售时间无效，请先在方案里填写正确的时间。"

        remaining = sale_ts - self._clock.now()
        if remaining <= 0:
            return False, (
                f"该方案的开售时间已过（{plan.sale_time}）。\n"
                "请更新开售时间后再启动；如需复盘上一场，请查看 logs/sessions 下的历史日志。"
            )

        session = MonitorSession(
            plan_id=plan.id,
            plan_title=plan.display_name,
            purchase_url=plan.purchase_url.strip(),
            sale_ts=sale_ts,
            started_ts=self._clock.now(),
            started_wall=time.time(),
            reminders=sorted(set(plan.reminders), reverse=True),
            auto_open=settings.auto_open_browser,
            auto_open_lead=max(0, settings.auto_open_lead),
            checklist_lead=max(0, settings.checklist_lead),
        )
        # 启动时已越过的提醒节点直接标记为已触发，避免一次弹出多条过期提醒
        for minutes in session.reminders:
            if minutes * 60 > remaining:
                session.fired.add(f"rem:{minutes}")

        self._session = session
        self._log.info(
            f"监控启动 | 方案={plan.display_name} | 场次={plan.session_time or '未填'} | "
            f"开售={plan.sale_time} | 距开售={fmt_duration(remaining)} | 票档={plan.tier_text()} | "
            f"预算={(f'¥{plan.budget:.0f}' if plan.budget else '未设')} | 提醒节点={plan.reminder_text()}",
            source="engine",
        )
        if settings.auto_open_browser:
            self._log.info(
                f"已启用自动打开购票页：开售前 {settings.auto_open_lead} 秒跳转（仅打开页面，不代替人工操作）",
                source="engine",
            )
        return True, "监控已启动。"

    def stop(self, reason: str = "用户手动停止") -> None:
        if self._session is None:
            return
        # 用墙钟计算时长：中途校准会改变 clock.now() 的基准，用它算差值可能为负
        elapsed = time.time() - self._session.started_wall
        self._log.info(
            f"监控结束 | 方案={self._session.plan_title} | 原因={reason} | 本次监控时长={fmt_duration(elapsed)}",
            source="engine",
        )
        self._session = None

    # ------------------------------------------------------------------ #
    def poll(self) -> list[tuple[str, dict]]:
        """由 UI 定时器周期性调用，返回本周期需要处理的事件。"""
        session = self._session
        if session is None:
            return []

        remaining = session.sale_ts - self._clock.now()
        events: list[tuple[str, dict]] = []

        # 1) 开售前核对窗口
        if not session.checklist_announced and 0 < remaining <= session.checklist_lead:
            session.checklist_announced = True
            events.append(("checklist", {"lead": session.checklist_lead}))

        # 2) 自动打开购票页（仅打开页面，不进行任何页面内操作）
        if session.auto_open and not session.browser_opened and -300 < remaining <= session.auto_open_lead:
            session.browser_opened = True
            events.append(("open", {"url": session.purchase_url, "auto": True}))

        # 3) 分级提醒（从大到小，同一周期最多触发一条，避免刷屏）
        for minutes in session.reminders:
            key = f"rem:{minutes}"
            if key in session.fired:
                continue
            if remaining <= minutes * 60:
                session.fired.add(key)
                events.append(("reminder", {"minutes": minutes, "remaining": remaining}))
                break

        # 4) 开售
        if not session.onsale_logged and remaining <= 0:
            session.onsale_logged = True
            events.append(("onsale", {"remaining": remaining}))

        return events


def phase_label(remaining: float | None) -> str:
    if remaining is None:
        return "待启动"
    if remaining <= 0:
        return "已开售"
    if remaining > 3600:
        return "预热中"
    if remaining > 600:
        return "准备中"
    if remaining > 60:
        return "就绪"
    return "冲刺"


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}小时{minutes}分{secs}秒"
    if minutes:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


def fmt_countdown(remaining: float | None) -> str:
    if remaining is None:
        return "--:--:--"
    # 已开售就停在 0，不再显示负数：负号混在大字号里容易被误读成"还剩 4 分钟"
    total = max(0.0, remaining)
    hours = int(total // 3600)
    minutes = int(total % 3600 // 60)
    seconds = total % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:05.2f}"

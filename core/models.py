"""数据模型层。

只包含纯数据结构与校验逻辑，不依赖 UI、网络或磁盘 IO。
所有持久化对象都提供 to_dict / from_dict，保证配置文件的向前兼容。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

SCHEMA_VERSION = 1

# 允许用户输入的开售时间格式（按优先级尝试）
DT_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
)

# 可选提醒节点（分钟）
REMINDER_CHOICES = (60, 30, 15, 10, 5, 3, 1)
DEFAULT_REMINDERS = (30, 10, 5, 1)

# 开售前核对清单（人工确认项）
CHECKLIST_ITEMS = (
    "账号已登录，实名认证已完成",
    "观演人信息、限购数量已核对",
    "收货地址已设为默认（如需纸质票）",
    "支付方式可用（余额 / 银行卡 / 免密额度）",
    "网络稳定，已关闭占用带宽的程序",
    "场次、日期、票档与预算已最终确认",
)


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def parse_dt(text: str) -> datetime | None:
    """解析用户输入的时间字符串，失败返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in DT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def fmt_dt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _s(value: Any, default: str = "") -> str:
    return default if value is None else str(value)


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _b(value: Any, default: bool = False) -> bool:
    return value if isinstance(value, bool) else default


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


# --------------------------------------------------------------------------- #
# 观演人
# --------------------------------------------------------------------------- #
@dataclass
class Attendee:
    id: str = ""
    name: str = ""
    id_type: str = "身份证"
    id_number: str = ""
    phone: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = new_id("att")

    @property
    def label(self) -> str:
        return self.name or "（未命名观演人）"

    def masked_number(self) -> str:
        n = self.id_number.strip()
        if len(n) > 8:
            return f"{n[:4]}{'*' * (len(n) - 8)}{n[-4:]}"
        return n

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "id_type": self.id_type,
            "id_number": self.id_number,
            "phone": self.phone,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Attendee":
        return cls(
            id=_s(data.get("id")) or new_id("att"),
            name=_s(data.get("name")),
            id_type=_s(data.get("id_type"), "身份证") or "身份证",
            id_number=_s(data.get("id_number")),
            phone=_s(data.get("phone")),
            note=_s(data.get("note")),
        )


# --------------------------------------------------------------------------- #
# 收货地址
# --------------------------------------------------------------------------- #
@dataclass
class Address:
    id: str = ""
    receiver: str = ""
    phone: str = ""
    region: str = ""
    detail: str = ""
    is_default: bool = False

    def __post_init__(self) -> None:
        if not self.id:
            self.id = new_id("addr")

    @property
    def label(self) -> str:
        head = "★ " if self.is_default else ""
        return f"{head}{self.receiver} {self.phone} — {self.region}{self.detail}".strip()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "receiver": self.receiver,
            "phone": self.phone,
            "region": self.region,
            "detail": self.detail,
            "is_default": self.is_default,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Address":
        return cls(
            id=_s(data.get("id")) or new_id("addr"),
            receiver=_s(data.get("receiver")),
            phone=_s(data.get("phone")),
            region=_s(data.get("region")),
            detail=_s(data.get("detail")),
            is_default=_b(data.get("is_default")),
        )


# --------------------------------------------------------------------------- #
# 票档
# --------------------------------------------------------------------------- #
@dataclass
class TicketTier:
    """票档。列表顺序即为优先顺序（第 1 项最想买）。"""

    name: str = ""
    price: float = 0.0
    note: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "price": self.price, "note": self.note}

    @classmethod
    def from_dict(cls, data: dict) -> "TicketTier":
        return cls(name=_s(data.get("name")), price=_f(data.get("price")), note=_s(data.get("note")))


# --------------------------------------------------------------------------- #
# 抢票方案
# --------------------------------------------------------------------------- #
@dataclass
class Plan:
    id: str = ""
    title: str = ""
    city: str = ""
    venue: str = ""
    session_time: str = ""
    sale_time: str = ""
    purchase_url: str = ""
    budget: float = 0.0
    tiers: list[TicketTier] = field(default_factory=list)
    attendee_ids: list[str] = field(default_factory=list)
    address_id: str = ""
    reminders: list[int] = field(default_factory=lambda: list(DEFAULT_REMINDERS))
    note: str = ""
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = new_id("plan")

    # -- 派生属性 -------------------------------------------------------- #
    @property
    def sale_dt(self) -> datetime | None:
        return parse_dt(self.sale_time)

    @property
    def session_dt(self) -> datetime | None:
        return parse_dt(self.session_time)

    @property
    def sale_ts(self) -> float | None:
        dt = self.sale_dt
        return dt.timestamp() if dt else None

    @property
    def display_name(self) -> str:
        return self.title.strip() or "（未命名方案）"

    def tier_text(self) -> str:
        if not self.tiers:
            return "未设置"
        parts = []
        for tier in self.tiers:
            price = f"¥{tier.price:g}" if tier.price else "价格未填"
            parts.append(f"{tier.name or '未命名'}({price})")
        return " > ".join(parts)

    def reminder_text(self) -> str:
        if not self.reminders:
            return "未设置"
        return " / ".join(f"{m}分" for m in sorted(self.reminders, reverse=True))

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "city": self.city,
            "venue": self.venue,
            "session_time": self.session_time,
            "sale_time": self.sale_time,
            "purchase_url": self.purchase_url,
            "budget": self.budget,
            "tiers": [t.to_dict() for t in self.tiers],
            "attendee_ids": list(self.attendee_ids),
            "address_id": self.address_id,
            "reminders": sorted({_i(m) for m in self.reminders if _i(m) > 0}, reverse=True),
            "note": self.note,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Plan":
        return cls(
            id=_s(data.get("id")) or new_id("plan"),
            title=_s(data.get("title")),
            city=_s(data.get("city")),
            venue=_s(data.get("venue")),
            session_time=_s(data.get("session_time")),
            sale_time=_s(data.get("sale_time")),
            purchase_url=_s(data.get("purchase_url")),
            budget=_f(data.get("budget")),
            tiers=[TicketTier.from_dict(t) for t in _list(data.get("tiers")) if isinstance(t, dict)],
            attendee_ids=[_s(a) for a in _list(data.get("attendee_ids")) if _s(a)],
            address_id=_s(data.get("address_id")),
            reminders=[_i(m) for m in _list(data.get("reminders")) if _i(m) > 0] or list(DEFAULT_REMINDERS),
            note=_s(data.get("note")),
            created_at=_s(data.get("created_at")),
            updated_at=_s(data.get("updated_at")),
        )


# --------------------------------------------------------------------------- #
# 全局设置
# --------------------------------------------------------------------------- #
@dataclass
class Settings:
    auto_open_browser: bool = False     # 开售前自动打开购票页
    auto_open_lead: int = 60            # 提前多少秒打开
    checklist_lead: int = 60            # 提前多少秒进入清单核对状态
    sound_enabled: bool = True
    http_timeout: float = 3.0

    def to_dict(self) -> dict:
        return {
            "auto_open_browser": self.auto_open_browser,
            "auto_open_lead": self.auto_open_lead,
            "checklist_lead": self.checklist_lead,
            "sound_enabled": self.sound_enabled,
            "http_timeout": self.http_timeout,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        return cls(
            auto_open_browser=_b(data.get("auto_open_browser")),
            auto_open_lead=max(0, _i(data.get("auto_open_lead"), 60)),
            checklist_lead=max(0, _i(data.get("checklist_lead"), 60)),
            sound_enabled=_b(data.get("sound_enabled"), True),
            http_timeout=max(0.5, _f(data.get("http_timeout"), 3.0)),
        )


# --------------------------------------------------------------------------- #
# 根配置
# --------------------------------------------------------------------------- #
@dataclass
class AppConfig:
    schema_version: int = SCHEMA_VERSION
    settings: Settings = field(default_factory=Settings)
    attendees: list[Attendee] = field(default_factory=list)
    addresses: list[Address] = field(default_factory=list)
    plans: list[Plan] = field(default_factory=list)
    active_plan_id: str = ""

    # -- 查询 ------------------------------------------------------------ #
    def find_plan(self, plan_id: str) -> Plan | None:
        return next((p for p in self.plans if p.id == plan_id), None)

    def find_attendee(self, att_id: str) -> Attendee | None:
        return next((a for a in self.attendees if a.id == att_id), None)

    def find_address(self, addr_id: str) -> Address | None:
        return next((a for a in self.addresses if a.id == addr_id), None)

    def attendee_names(self, plan: Plan) -> str:
        names = [a.name for a in (self.find_attendee(i) for i in plan.attendee_ids) if a and a.name]
        return "、".join(names) if names else "未选择"

    def address_label(self, plan: Plan) -> str:
        addr = self.find_address(plan.address_id)
        return addr.label if addr else "未选择"

    # -- 序列化 ---------------------------------------------------------- #
    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "settings": self.settings.to_dict(),
            "attendees": [a.to_dict() for a in self.attendees],
            "addresses": [a.to_dict() for a in self.addresses],
            "plans": [p.to_dict() for p in self.plans],
            "active_plan_id": self.active_plan_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AppConfig":
        cfg = cls(
            schema_version=_i(data.get("schema_version"), SCHEMA_VERSION),
            settings=Settings.from_dict(data.get("settings") or {}),
            attendees=[Attendee.from_dict(a) for a in _list(data.get("attendees")) if isinstance(a, dict)],
            addresses=[Address.from_dict(a) for a in _list(data.get("addresses")) if isinstance(a, dict)],
            plans=[Plan.from_dict(p) for p in _list(data.get("plans")) if isinstance(p, dict)],
            active_plan_id=_s(data.get("active_plan_id")),
        )
        # 清理指向已删除对象的悬空引用
        att_ids = {a.id for a in cfg.attendees}
        addr_ids = {a.id for a in cfg.addresses}
        for plan in cfg.plans:
            plan.attendee_ids = [i for i in plan.attendee_ids if i in att_ids]
            if plan.address_id and plan.address_id not in addr_ids:
                plan.address_id = ""
        if cfg.active_plan_id and not cfg.find_plan(cfg.active_plan_id):
            cfg.active_plan_id = cfg.plans[0].id if cfg.plans else ""
        return cfg


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def validate_plan(plan: Plan) -> list[str]:
    """返回阻塞性问题列表；为空表示可以进入执行环节。"""
    errors: list[str] = []
    if not plan.title.strip():
        errors.append("演唱会名称不能为空。")
    if not plan.sale_time.strip():
        errors.append("开售时间不能为空，格式如 2026-12-20 12:00:00。")
    elif plan.sale_dt is None:
        errors.append(f"开售时间格式无法识别：「{plan.sale_time}」，请使用 2026-12-20 12:00:00 这样的格式。")
    if plan.session_time.strip() and plan.session_dt is None:
        errors.append(f"场次时间格式无法识别：「{plan.session_time}」。")
    if plan.sale_dt and plan.session_dt and plan.session_dt <= plan.sale_dt:
        errors.append("场次时间应晚于开售时间，请检查是否填反。")
    if not plan.tiers:
        errors.append("至少需要配置一个票档，否则开售时无法判断优先级。")
    if not plan.attendee_ids:
        errors.append("至少需要选择一位观演人。")
    if plan.budget < 0:
        errors.append("预算上限不能为负数。")
    if plan.purchase_url.strip() and not plan.purchase_url.strip().lower().startswith(("http://", "https://")):
        errors.append("购票页链接需以 http:// 或 https:// 开头。")
    return errors


def validate_attendee(att: Attendee) -> list[str]:
    errors: list[str] = []
    if not att.name.strip():
        errors.append("观演人姓名不能为空。")
    if not att.id_number.strip():
        errors.append("证件号码不能为空。")
    return errors


def validate_address(addr: Address) -> list[str]:
    errors: list[str] = []
    if not addr.receiver.strip():
        errors.append("收货人不能为空。")
    if not addr.detail.strip():
        errors.append("详细地址不能为空。")
    return errors

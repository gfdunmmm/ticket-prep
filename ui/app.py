"""UI 层：Tkinter 主窗口。

只负责三件事：把配置渲染成控件、把控件读回配置、把引擎事件翻译成界面反馈。
所有业务判断都在 core 包里，这里不做任何倒计时计算或时间补偿。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from core.clock import Clock, Calibration
from core.eventlog import EventLog, Record
from core.models import (
    CHECKLIST_ITEMS,
    DEFAULT_REMINDERS,
    REMINDER_CHOICES,
    Address,
    Attendee,
    Plan,
    TicketTier,
    fmt_dt,
    parse_dt,
    validate_address,
    validate_attendee,
    validate_plan,
)
from core.scheduler import MonitorEngine, fmt_countdown, fmt_duration, phase_label
from core.store import ConfigStore

APP_NAME = "抢票准备助手"
APP_SUBTITLE = "开售提醒 · 票档排序 · 清单核对 · 全程留痕"

COLOR = {
    "ok": "#15803d",
    "warn": "#b45309",
    "danger": "#b91c1c",
    "idle": "#6b7280",
    "accent": "#1f6feb",
    "muted": "#9ca3af",
}

UI_FONT = ("Microsoft YaHei UI", 10)
UI_FONT_BOLD = ("Microsoft YaHei UI", 10, "bold")
UI_FONT_SMALL = ("Microsoft YaHei UI", 9)
UI_FONT_TITLE = ("Microsoft YaHei UI", 16, "bold")
MONO_BIG = ("Consolas", 46, "bold")

LEVEL_ORDER = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}


def short_sale_time(text: str) -> str:
    """列表里只显示 月-日 时:分，避免被列宽截断；完整时间在表单和监控页里看。"""
    dt = parse_dt(text)
    if dt is not None:
        return dt.strftime("%m-%d %H:%M")
    return (text or "").strip() or "未设置"


# --------------------------------------------------------------------------- #
# 通用控件
# --------------------------------------------------------------------------- #
class ScrollFrame(ttk.Frame):
    """带纵向滚动条的容器，内容放在 self.body 里。"""

    def __init__(self, master: tk.Misc) -> None:
        super().__init__(master)
        self._canvas = tk.Canvas(self, borderwidth=0, highlightthickness=0)
        vbar = ttk.Scrollbar(self, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=vbar.set)
        self._canvas.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        self.body = ttk.Frame(self._canvas, padding=(2, 2, 12, 8))
        self._window = self._canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", self._on_body_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self._canvas.bind("<Enter>", self._bind_wheel)
        self._canvas.bind("<Leave>", self._unbind_wheel)

    def _on_body_configure(self, _event: tk.Event) -> None:
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self._canvas.itemconfigure(self._window, width=event.width)

    def _bind_wheel(self, _event: tk.Event) -> None:
        self._canvas.bind_all("<MouseWheel>", self._on_wheel)

    def _unbind_wheel(self, _event: tk.Event) -> None:
        self._canvas.unbind_all("<MouseWheel>")

    def _on_wheel(self, event: tk.Event) -> None:
        self._canvas.yview_scroll(int(-event.delta / 120), "units")


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self, base_dir: Path) -> None:
        super().__init__()
        # 高 DPI 适配：Tk 会按系统 DPI 放大字号，但像素尺寸（窗口、列宽）不会自动跟着放大。
        # 统一用 scale 因子换算，保证 150% / 200% 缩放下布局比例与 100% 一致。
        self.scale = max(1.0, self.winfo_fpixels("1i") / 96.0)
        self.base_dir = Path(base_dir)
        self.store = ConfigStore(self.base_dir)
        self.log = EventLog(self.store.app_log_path())
        self.clock = Clock()
        self.engine = MonitorEngine(self.clock, self.log)

        self.cfg, self._load_warning = self.store.load()
        self._ui_queue: queue.Queue = queue.Queue()

        # 表单状态
        self._current_plan_id: str = ""
        self._form_snapshot: str = ""
        self._tier_rows: list[TicketTier] = []
        self._reminder_vars: dict[int, tk.IntVar] = {}
        self._checklist_vars: list[tk.IntVar] = []
        self._att_ids: list[str] = []
        self._addr_ids: list[str] = []
        self._monitor_ids: list[str] = []
        self._log_count = 0
        self._tick_error_logged = False

        self._setup_window()
        self._setup_style()
        self._build_header()
        self._build_notebook()
        self._build_statusbar()

        self.log.info(f"{APP_NAME} 启动 | 数据目录 {self.store.data_dir}")
        if self._load_warning:
            self.log.warn(self._load_warning)
            messagebox.showwarning("配置读取异常", self._load_warning)

        self._refresh_all()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._tick)
        self.after(800, lambda: self._calibrate(quiet=True))

    # ------------------------------------------------------------------ #
    # 初始化
    # ------------------------------------------------------------------ #
    def _px(self, value: float) -> int:
        return int(round(value * self.scale))

    def _setup_window(self) -> None:
        self.title(f"{APP_NAME} — {APP_SUBTITLE}")
        self.minsize(self._px(1000), self._px(680))
        width, height = self._px(1180), self._px(840)
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - self._px(24))
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _setup_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", font=UI_FONT)
        style.configure("TButton", padding=(12, 6))
        style.configure("TNotebook.Tab", padding=(16, 8), font=UI_FONT)
        style.configure("Treeview", font=UI_FONT, rowheight=self._px(28))
        style.configure("Treeview.Heading", font=UI_FONT_BOLD)
        style.configure("TLabelframe.Label", font=UI_FONT_BOLD)
        style.configure("Muted.TLabel", foreground=COLOR["muted"], font=UI_FONT_SMALL)
        style.configure("Hint.TLabel", foreground=COLOR["idle"], font=UI_FONT_SMALL)
        style.configure("Ok.TLabel", foreground=COLOR["ok"], font=UI_FONT_BOLD)
        style.configure("Warn.TLabel", foreground=COLOR["warn"], font=UI_FONT_BOLD)
        style.configure("Danger.TLabel", foreground=COLOR["danger"], font=UI_FONT_BOLD)
        for name, color in (
            ("Idle", COLOR["idle"]),
            ("Accent", COLOR["accent"]),
            ("Warn", COLOR["warn"]),
            ("Danger", COLOR["danger"]),
            ("Done", COLOR["idle"]),
        ):
            style.configure(f"{name}.Countdown.TLabel", font=MONO_BIG, foreground=color)
        style.configure("Alert.TLabelframe.Label", foreground=COLOR["danger"])

    def _build_header(self) -> None:
        header = ttk.Frame(self, padding=(18, 14, 18, 10))
        header.pack(fill="x")

        left = ttk.Frame(header)
        left.pack(side="left")
        ttk.Label(left, text=APP_NAME, font=UI_FONT_TITLE).pack(anchor="w")
        ttk.Label(left, text=APP_SUBTITLE, style="Muted.TLabel").pack(anchor="w", pady=(2, 0))

        right = ttk.Frame(header)
        right.pack(side="right")
        self.clock_label = ttk.Label(right, text="时钟：未校准（使用本机时间）", style="Warn.TLabel")
        self.clock_label.pack(anchor="e")
        row = ttk.Frame(right)
        row.pack(anchor="e", pady=(6, 0))
        self.calib_btn = ttk.Button(row, text="校准时间", width=10, command=lambda: self._calibrate())
        self.calib_btn.pack(side="left")
        ttk.Label(row, text="  建议开售前 10 分钟再校准一次", style="Muted.TLabel").pack(side="left")

        ttk.Separator(self, orient="horizontal").pack(fill="x")

    def _build_notebook(self) -> None:
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=14, pady=(10, 0))
        self._build_plan_tab()
        self._build_library_tab()
        self._build_monitor_tab()
        self._build_log_tab()
        self._build_help_tab()

    def _build_statusbar(self) -> None:
        bar = ttk.Frame(self, padding=(18, 6))
        bar.pack(fill="x")
        self.status_left = ttk.Label(bar, text="就绪", style="Hint.TLabel")
        self.status_left.pack(side="left")
        self.status_right = ttk.Label(bar, text="", style="Hint.TLabel")
        self.status_right.pack(side="right")

    # ------------------------------------------------------------------ #
    # Tab 1：方案配置
    # ------------------------------------------------------------------ #
    def _build_plan_tab(self) -> None:
        tab = ttk.Frame(self.nb, padding=(12, 10))
        self.nb.add(tab, text="① 抢票方案")
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)

        # --- 左侧方案列表 ---
        left = ttk.Frame(tab, width=self._px(260))
        left.grid(row=0, column=0, sticky="ns", padx=(0, 14))
        left.grid_propagate(False)
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)

        ttk.Label(left, text="方案列表", font=UI_FONT_BOLD).grid(row=0, column=0, sticky="w")
        self.plan_tree = ttk.Treeview(
            left, columns=("title", "sale"), show="headings", selectmode="browse", height=14
        )
        self.plan_tree.heading("title", text="演唱会 / 方案")
        self.plan_tree.heading("sale", text="开售时间")
        self.plan_tree.column("title", width=self._px(150), anchor="w")
        self.plan_tree.column("sale", width=self._px(104), anchor="center")
        self.plan_tree.grid(row=1, column=0, sticky="nsew", pady=(6, 6))
        self.plan_tree.bind("<<TreeviewSelect>>", self._on_plan_select)

        btns = ttk.Frame(left)
        btns.grid(row=2, column=0, sticky="ew")
        ttk.Button(btns, text="新建", width=6, command=self._new_plan).pack(side="left")
        ttk.Button(btns, text="复制", width=6, command=self._duplicate_plan).pack(side="left", padx=4)
        ttk.Button(btns, text="删除", width=6, command=self._delete_plan).pack(side="left")

        self.plan_empty_hint = ttk.Label(
            left, text="", style="Hint.TLabel", wraplength=self._px(230), justify="left"
        )
        self.plan_empty_hint.grid(row=3, column=0, sticky="w", pady=(10, 0))

        # --- 右侧表单 ---
        right = ttk.Frame(tab)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)

        self.form = ScrollFrame(right)
        self.form.grid(row=0, column=0, sticky="nsew")
        body = self.form.body
        body.columnconfigure(1, weight=1)

        row = [0]

        def add_row(label: str, widget: tk.Widget, hint: str = "") -> None:
            ttk.Label(body, text=label).grid(row=row[0], column=0, sticky="ne", padx=(0, 12), pady=5)
            widget.grid(row=row[0], column=1, sticky="ew", pady=5)
            if hint:
                ttk.Label(body, text=hint, style="Hint.TLabel").grid(
                    row=row[0] + 1, column=1, sticky="w", pady=(0, 4)
                )
                row[0] += 1
            row[0] += 1

        ttk.Label(body, text="基本信息", font=UI_FONT_BOLD).grid(row=row[0], column=0, columnspan=2, sticky="w")
        row[0] += 1

        self.var_title = tk.StringVar()
        add_row("演唱会名称 *", ttk.Entry(body, textvariable=self.var_title))

        place = ttk.Frame(body)
        ttk.Label(place, text="城市").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.var_city = tk.StringVar()
        ttk.Entry(place, textvariable=self.var_city, width=18).grid(row=0, column=1, sticky="w")
        ttk.Label(place, text="场馆").grid(row=0, column=2, sticky="w", padx=(20, 6))
        self.var_venue = tk.StringVar()
        ttk.Entry(place, textvariable=self.var_venue).grid(row=0, column=3, sticky="ew")
        place.columnconfigure(3, weight=1)
        add_row("城市 / 场馆", place)

        self.var_session = tk.StringVar()
        add_row("场次时间", ttk.Entry(body, textvariable=self.var_session), "格式 2027-01-10 19:30")

        self.var_sale = tk.StringVar()
        add_row("开售时间 *", ttk.Entry(body, textvariable=self.var_sale), "格式 2026-12-20 12:00:00，精确到秒")

        self.var_url = tk.StringVar()
        add_row("购票页链接", ttk.Entry(body, textvariable=self.var_url), "开售前可一键打开，例如 https://detail.damai.cn/item.htm?id=xxx")

        self.var_budget = tk.StringVar()
        add_row("预算上限（元）", ttk.Entry(body, textvariable=self.var_budget, width=14), "超出预算的票档请在下方列表中移除")

        # --- 票档 ---
        tier_box = ttk.LabelFrame(body, text="票档优先级（自上而下依次尝试，第 1 行为首选）", padding=10)
        tier_box.grid(row=row[0], column=0, columnspan=2, sticky="ew", pady=(12, 6))
        tier_box.columnconfigure(0, weight=1)
        row[0] += 1

        self.tier_tree = ttk.Treeview(
            tier_box, columns=("idx", "name", "price", "note"), show="headings", height=4
        )
        for col, text, width, anchor in (
            ("idx", "序", 46, "center"),
            ("name", "票档名称", 190, "w"),
            ("price", "价格（元）", 100, "e"),
            ("note", "备注", 240, "w"),
        ):
            self.tier_tree.heading(col, text=text)
            self.tier_tree.column(col, width=self._px(width), anchor=anchor)
        self.tier_tree.grid(row=0, column=0, sticky="ew")
        self.tier_tree.bind("<<TreeviewSelect>>", self._on_tier_select)

        tier_edit = ttk.Frame(tier_box)
        tier_edit.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(tier_edit, text="名称").pack(side="left")
        self.tier_name = ttk.Entry(tier_edit, width=16)
        self.tier_name.pack(side="left", padx=(4, 10))
        ttk.Label(tier_edit, text="价格").pack(side="left")
        self.tier_price = ttk.Entry(tier_edit, width=9)
        self.tier_price.pack(side="left", padx=(4, 10))
        ttk.Label(tier_edit, text="备注").pack(side="left")
        self.tier_note = ttk.Entry(tier_edit, width=16)
        self.tier_note.pack(side="left", padx=(4, 12))
        ttk.Button(tier_edit, text="添加", width=6, command=self._tier_add).pack(side="left")
        ttk.Button(tier_edit, text="更新", width=6, command=self._tier_update).pack(side="left", padx=3)
        ttk.Button(tier_edit, text="删除", width=6, command=self._tier_delete).pack(side="left")
        ttk.Button(tier_edit, text="↑", width=3, command=lambda: self._tier_move(-1)).pack(side="left", padx=(10, 2))
        ttk.Button(tier_edit, text="↓", width=3, command=lambda: self._tier_move(1)).pack(side="left")

        # --- 观演人 ---
        att_box = ttk.LabelFrame(body, text="观演人（按住 Ctrl 可多选，强实名场次须与证件一致）", padding=10)
        att_box.grid(row=row[0], column=0, columnspan=2, sticky="ew", pady=(10, 6))
        att_box.columnconfigure(0, weight=1)
        row[0] += 1

        att_wrap = ttk.Frame(att_box)
        att_wrap.grid(row=0, column=0, sticky="ew")
        att_wrap.columnconfigure(0, weight=1)
        self.att_listbox = tk.Listbox(
            att_wrap, selectmode="extended", height=5, font=UI_FONT, activestyle="none", exportselection=False
        )
        self.att_listbox.grid(row=0, column=0, sticky="ew")
        att_bar = ttk.Scrollbar(att_wrap, orient="vertical", command=self.att_listbox.yview)
        att_bar.grid(row=0, column=1, sticky="ns")
        self.att_listbox.configure(yscrollcommand=att_bar.set)

        att_btns = ttk.Frame(att_box)
        att_btns.grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Button(att_btns, text="全选", width=6, command=lambda: self.att_listbox.select_set(0, "end")).pack(side="left")
        ttk.Button(att_btns, text="清空", width=6, command=lambda: self.att_listbox.selection_clear(0, "end")).pack(side="left", padx=4)
        ttk.Label(att_btns, text="在「② 资料库」里维护观演人名单", style="Hint.TLabel").pack(side="left", padx=(10, 0))

        # --- 地址 ---
        self.var_addr = tk.StringVar()
        self.addr_combo = ttk.Combobox(body, textvariable=self.var_addr, state="readonly")
        add_row("收货地址", self.addr_combo, "纸质票需要；电子票可留空")

        # --- 提醒 ---
        remind_box = ttk.LabelFrame(body, text="提醒节点（分钟，可多选）", padding=10)
        remind_box.grid(row=row[0], column=0, columnspan=2, sticky="ew", pady=(10, 6))
        row[0] += 1
        remind_inner = ttk.Frame(remind_box)
        remind_inner.grid(row=0, column=0, sticky="w")
        for minutes in REMINDER_CHOICES:
            var = tk.IntVar(value=1 if minutes in DEFAULT_REMINDERS else 0)
            self._reminder_vars[minutes] = var
            ttk.Checkbutton(remind_inner, text=f"{minutes}", variable=var).pack(side="left", padx=(0, 10))
        ttk.Label(remind_inner, text="（开售前 60 秒会自动进入清单核对状态）", style="Hint.TLabel").pack(side="left")

        # --- 备注 ---
        note_box = ttk.LabelFrame(body, text="备注", padding=10)
        note_box.grid(row=row[0], column=0, columnspan=2, sticky="ew", pady=(10, 6))
        note_box.columnconfigure(0, weight=1)
        row[0] += 1
        self.note_text = tk.Text(note_box, height=3, font=UI_FONT, wrap="word", relief="solid", borderwidth=1)
        self.note_text.grid(row=0, column=0, sticky="ew")

        # --- 固定操作栏（不随表单滚动，保证保存按钮永远可见）---
        actions = ttk.Frame(right)
        actions.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(actions, text="保存方案", command=self._save_plan_clicked).pack(side="left")
        ttk.Button(actions, text="校验配置", command=self._validate_clicked).pack(side="left", padx=6)
        ttk.Button(actions, text="撤销修改", command=lambda: self._load_plan_into_form(self._current_plan_id)).pack(side="left")
        self.plan_hint = ttk.Label(actions, text="", style="Hint.TLabel")
        self.plan_hint.pack(side="left", padx=12)

    # ------------------------------------------------------------------ #
    # Tab 2：资料库
    # ------------------------------------------------------------------ #
    def _build_library_tab(self) -> None:
        tab = ttk.Frame(self.nb, padding=(12, 10))
        self.nb.add(tab, text="② 资料库")
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)

        # --- 观演人 ---
        att = ttk.LabelFrame(tab, text="观演人名单", padding=10)
        att.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        att.columnconfigure(0, weight=1)
        att.rowconfigure(0, weight=1)

        self.att_tree = ttk.Treeview(att, columns=("name", "type", "no", "phone"), show="headings", height=8)
        for col, text, width in (("name", "姓名", 90), ("type", "证件类型", 80), ("no", "证件号", 190), ("phone", "手机", 110)):
            self.att_tree.heading(col, text=text)
            self.att_tree.column(col, width=self._px(width), anchor="w")
        self.att_tree.grid(row=0, column=0, sticky="nsew")
        att_sb = ttk.Scrollbar(att, orient="vertical", command=self.att_tree.yview)
        att_sb.grid(row=0, column=1, sticky="ns")
        self.att_tree.configure(yscrollcommand=att_sb.set)
        self.att_tree.bind("<<TreeviewSelect>>", self._on_att_select)

        att_form = ttk.Frame(att)
        att_form.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        att_form.columnconfigure(1, weight=1)
        att_form.columnconfigure(3, weight=1)

        ttk.Label(att_form, text="姓名").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.att_name = ttk.Entry(att_form)
        self.att_name.grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Label(att_form, text="证件类型").grid(row=0, column=2, sticky="w", padx=(12, 6))
        self.att_type = ttk.Combobox(att_form, values=("身份证", "护照", "港澳通行证", "台湾通行证", "外国人永居证"), state="readonly", width=14)
        self.att_type.set("身份证")
        self.att_type.grid(row=0, column=3, sticky="ew", pady=3)

        ttk.Label(att_form, text="证件号").grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.att_no = ttk.Entry(att_form)
        self.att_no.grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(att_form, text="手机").grid(row=1, column=2, sticky="w", padx=(12, 6))
        self.att_phone = ttk.Entry(att_form)
        self.att_phone.grid(row=1, column=3, sticky="ew", pady=3)

        att_btns = ttk.Frame(att)
        att_btns.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(att_btns, text="新增", width=7, command=self._att_add).pack(side="left")
        ttk.Button(att_btns, text="保存修改", width=9, command=self._att_update).pack(side="left", padx=4)
        ttk.Button(att_btns, text="删除", width=7, command=self._att_delete).pack(side="left")
        ttk.Label(att_btns, text="  证件号仅保存在本机 data/config.json", style="Hint.TLabel").pack(side="left")

        # --- 地址 ---
        addr = ttk.LabelFrame(tab, text="收货地址", padding=10)
        addr.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        addr.columnconfigure(0, weight=1)
        addr.rowconfigure(0, weight=1)

        self.addr_tree = ttk.Treeview(addr, columns=("receiver", "phone", "detail", "default"), show="headings", height=8)
        for col, text, width in (("receiver", "收货人", 80), ("phone", "电话", 110), ("detail", "地址", 220), ("default", "默认", 50)):
            self.addr_tree.heading(col, text=text)
            self.addr_tree.column(col, width=self._px(width), anchor="w")
        self.addr_tree.grid(row=0, column=0, sticky="nsew")
        addr_sb = ttk.Scrollbar(addr, orient="vertical", command=self.addr_tree.yview)
        addr_sb.grid(row=0, column=1, sticky="ns")
        self.addr_tree.configure(yscrollcommand=addr_sb.set)
        self.addr_tree.bind("<<TreeviewSelect>>", self._on_addr_select)

        addr_form = ttk.Frame(addr)
        addr_form.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        addr_form.columnconfigure(1, weight=1)
        addr_form.columnconfigure(3, weight=1)

        ttk.Label(addr_form, text="收货人").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.addr_receiver = ttk.Entry(addr_form)
        self.addr_receiver.grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Label(addr_form, text="电话").grid(row=0, column=2, sticky="w", padx=(12, 6))
        self.addr_phone = ttk.Entry(addr_form)
        self.addr_phone.grid(row=0, column=3, sticky="ew", pady=3)

        ttk.Label(addr_form, text="省市区").grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.addr_region = ttk.Entry(addr_form)
        self.addr_region.grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(addr_form, text="详细地址").grid(row=1, column=2, sticky="w", padx=(12, 6))
        self.addr_detail = ttk.Entry(addr_form)
        self.addr_detail.grid(row=1, column=3, sticky="ew", pady=3)

        self.var_addr_default = tk.IntVar(value=0)
        addr_btns = ttk.Frame(addr)
        addr_btns.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(addr_btns, text="新增", width=7, command=self._addr_add).pack(side="left")
        ttk.Button(addr_btns, text="保存修改", width=9, command=self._addr_update).pack(side="left", padx=4)
        ttk.Button(addr_btns, text="删除", width=7, command=self._addr_delete).pack(side="left")
        ttk.Checkbutton(addr_btns, text="设为默认", variable=self.var_addr_default).pack(side="left", padx=(12, 0))

    # ------------------------------------------------------------------ #
    # Tab 3：执行监控
    # ------------------------------------------------------------------ #
    def _build_monitor_tab(self) -> None:
        tab = ttk.Frame(self.nb, padding=(18, 14))
        self.nb.add(tab, text="③ 执行监控")
        tab.columnconfigure(0, weight=1)

        top = ttk.Frame(tab)
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="监控方案").pack(side="left")
        self.monitor_combo = ttk.Combobox(top, state="readonly", width=54)
        self.monitor_combo.pack(side="left", padx=8)
        self.monitor_combo.bind("<<ComboboxSelected>>", self._on_monitor_plan_change)
        ttk.Button(top, text="刷新列表", command=self._refresh_all).pack(side="left")

        self.countdown_label = ttk.Label(tab, text="--:--:--", style="Idle.Countdown.TLabel", anchor="center")
        self.countdown_label.grid(row=1, column=0, sticky="ew", pady=(18, 4))

        self.phase_label = ttk.Label(tab, text="阶段：待启动", anchor="center", style="Muted.TLabel")
        self.phase_label.grid(row=2, column=0, sticky="ew")

        self.alert_label = ttk.Label(tab, text="", anchor="center", style="Warn.TLabel")
        self.alert_label.grid(row=3, column=0, sticky="ew", pady=(8, 0))

        info = ttk.LabelFrame(tab, text="当前方案", padding=12)
        info.grid(row=4, column=0, sticky="ew", pady=(14, 0))
        info.columnconfigure(1, weight=1)
        info.columnconfigure(3, weight=1)
        self.info_labels: dict[str, ttk.Label] = {}
        fields = (
            ("场次", 0, 0), ("开售时间", 0, 2),
            ("票档顺序", 1, 0), ("预算上限", 1, 2),
            ("观演人", 2, 0), ("收货地址", 2, 2),
            ("当前时间", 3, 0), ("时钟状态", 3, 2),
        )
        for name, r, c in fields:
            ttk.Label(info, text=f"{name}：", style="Hint.TLabel").grid(row=r, column=c, sticky="ne", pady=3, padx=(0, 4))
            lbl = ttk.Label(info, text="—")
            lbl.grid(row=r, column=c + 1, sticky="w", pady=3, padx=(0, 24))
            self.info_labels[name] = lbl

        actions = ttk.Frame(tab)
        actions.grid(row=5, column=0, sticky="w", pady=(14, 0))
        self.start_btn = ttk.Button(actions, text="开始监控", width=12, command=self._start_monitor)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(actions, text="停止", width=8, command=self._stop_monitor, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(actions, text="打开购票页", width=12, command=lambda: self._open_purchase(False)).pack(side="left")
        ttk.Button(actions, text="查看日志", width=10, command=lambda: self.nb.select(3)).pack(side="left", padx=6)

        opts = ttk.Frame(tab)
        opts.grid(row=6, column=0, sticky="w", pady=(12, 0))
        self.var_auto_open = tk.IntVar(value=0)
        self.var_sound = tk.IntVar(value=1)
        ttk.Checkbutton(
            opts,
            text="开售前自动打开购票页（仅打开页面，不进行任何页面内操作）",
            variable=self.var_auto_open,
            command=self._save_settings,
        ).pack(side="left")
        ttk.Checkbutton(opts, text="提醒时响铃", variable=self.var_sound, command=self._save_settings).pack(
            side="left", padx=(20, 0)
        )

        self.check_box = ttk.LabelFrame(tab, text="开售前核对清单", padding=12)
        self.check_box.grid(row=7, column=0, sticky="ew", pady=(16, 0))
        self.check_box.columnconfigure(0, weight=1)
        self.check_box.columnconfigure(1, weight=1)
        for index, text in enumerate(CHECKLIST_ITEMS):
            var = tk.IntVar(value=0)
            self._checklist_vars.append(var)
            ttk.Checkbutton(
                self.check_box, text=text, variable=var, command=lambda i=index: self._on_checklist_toggle(i)
            ).grid(row=index // 2, column=index % 2, sticky="w", pady=4)

        self.check_status = ttk.Label(tab, text="尚未核对（0/6）", style="Muted.TLabel")
        self.check_status.grid(row=8, column=0, sticky="w", pady=(8, 0))

        ttk.Label(
            tab,
            text="本工具只做倒计时、提醒、票档排序与清单核对；下单与支付必须由你本人在官方页面手动完成。",
            style="Hint.TLabel",
            wraplength=self._px(920),
            justify="left",
        ).grid(row=9, column=0, sticky="w", pady=(14, 0))

    # ------------------------------------------------------------------ #
    # Tab 4：日志
    # ------------------------------------------------------------------ #
    def _build_log_tab(self) -> None:
        tab = ttk.Frame(self.nb, padding=(12, 10))
        self.nb.add(tab, text="④ 运行日志")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(bar, text="级别").pack(side="left")
        self.log_level = ttk.Combobox(bar, values=("全部", "INFO 及以上", "WARN 及以上", "仅 ERROR"), state="readonly", width=14)
        self.log_level.current(0)
        self.log_level.pack(side="left", padx=(6, 14))
        self.log_level.bind("<<ComboboxSelected>>", lambda e: self._render_logs())

        self.var_autoscroll = tk.IntVar(value=1)
        ttk.Checkbutton(bar, text="自动滚动", variable=self.var_autoscroll).pack(side="left")
        ttk.Button(bar, text="清空显示", width=10, command=self._clear_log_view).pack(side="left", padx=(14, 4))
        ttk.Button(bar, text="打开日志目录", width=13, command=self._open_log_dir).pack(side="left")

        wrap = ttk.Frame(tab)
        wrap.grid(row=1, column=0, sticky="nsew")
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)

        self.log_text = tk.Text(wrap, font=("Consolas", 9), wrap="none", relief="solid", borderwidth=1, state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.log_text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.tag_configure("DEBUG", foreground=COLOR["muted"])
        self.log_text.tag_configure("INFO", foreground="#111827")
        self.log_text.tag_configure("WARN", foreground=COLOR["warn"])
        self.log_text.tag_configure("ERROR", foreground=COLOR["danger"])

        ttk.Label(
            tab,
            text="全局日志 logs/app.log；每次监控会另存一份按场次归档的明细到 logs/sessions/，便于事后复盘每一步的耗时。",
            style="Hint.TLabel",
        ).grid(row=2, column=0, sticky="w", pady=(8, 0))

    # ------------------------------------------------------------------ #
    # Tab 5：使用说明
    # ------------------------------------------------------------------ #
    def _build_help_tab(self) -> None:
        tab = ttk.Frame(self.nb, padding=(12, 10))
        self.nb.add(tab, text="⑤ 使用说明")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)

        text = tk.Text(tab, font=UI_FONT, wrap="word", relief="flat", borderwidth=0, padx=14, pady=12)
        text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(tab, orient="vertical", command=text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=sb.set)
        text.tag_configure("h", font=("Microsoft YaHei UI", 12, "bold"), spacing1=10, spacing3=6)
        text.tag_configure("p", spacing3=6, lmargin1=4, lmargin2=4)
        text.tag_configure("warn", foreground=COLOR["danger"], spacing3=6, lmargin1=4, lmargin2=4)

        blocks = [
            ("h", "这个工具做什么"),
            ("p", "把「抢票前该准备的东西」结构化保存下来，并在开售前按节点提醒你、把该核对的项目摆在你面前。"
                  "它不代替你下单，也不代替你付款——这两步必须你本人在官方页面完成。"),
            ("h", "三步用起来"),
            ("p", "1. 在「② 资料库」录入观演人与收货地址，一次录入可反复使用。"),
            ("p", "2. 在「① 抢票方案」新建方案：填演唱会、场次、开售时间、购票页链接，按想买的顺序排好票档，勾选观演人和提醒节点，保存。"),
            ("p", "3. 开售前进入「③ 执行监控」，选好方案点「开始监控」。倒计时归零前的 60 秒会自动进入清单核对状态，逐项打勾即可。"),
            ("h", "关键机制"),
            ("p", "· 时间校准：点右上角「校准时间」，用公共网站的服务器时间估算本机时钟偏差。偏差 2 秒在抢票里足以决定成败，"
                  "建议开售前 10 分钟再校准一次。"),
            ("p", "· 分级提醒：默认 30 / 10 / 5 / 1 分钟四档，每档响铃次数不同，不必盯着屏幕。"),
            ("p", "· 自动打开购票页：在方案页底部勾选后，开售前 60 秒自动用默认浏览器打开购票页。只打开页面，不做任何页面内操作。"),
            ("p", "· 日志：全局日志在 logs/app.log，每次监控另存一份 logs/sessions/<时间>_<场次>.log，"
                  "记录启动、每次提醒、开售、人工核对动作的精确时间，用来复盘「哪一步慢了」。"),
            ("h", "常见情况怎么办"),
            ("p", "· 开售时间已过：程序会拒绝启动并提示，因为此时只能人工去官方页面看是否有回流票。"),
            ("p", "· 校准失败：所有授时源都不可达（通常是断网或代理拦截），此时回退到本机时间，界面上会明确标注「未校准」。"),
            ("p", "· 库存不足 / 排队失败：这是官方页面的正常结果，本工具无法干预。可以关注官方的候补购票与回流票，热门场次的成交占比不低。"),
            ("h", "边界与合规"),
            ("warn", "本工具不提供、也不会提供以下能力：自动提交订单、识别或绕过验证码、规避风控、多账号并发、库存探测。"),
            ("p", "《大麦网用户服务协议》禁止使用自动化程序操作其服务；文旅部与公安部自 2023 年起将抢票软件列为专项整治对象。"
                  "使用自动化下单工具的后果通常是账号封禁、订单强制取消、身份信息进入黑名单——对个人而言风险远大于收益。"),
            ("p", "本工具的全部行为都发生在你本机的配置管理与计时提醒层面，不向任何第三方服务器发送你的购票信息。"
                  "数据只存在 data/config.json 里，证件号请自行注意本机安全。"),
        ]
        for tag, content in blocks:
            text.insert("end", content + "\n", tag)
        text.configure(state="disabled")

    # ------------------------------------------------------------------ #
    # 数据刷新
    # ------------------------------------------------------------------ #
    def _refresh_all(self) -> None:
        self.var_auto_open.set(1 if self.cfg.settings.auto_open_browser else 0)
        self.var_sound.set(1 if self.cfg.settings.sound_enabled else 0)
        self._refresh_library_views()
        self._refresh_plan_list()
        self._refresh_monitor_combo()

        if not self._current_plan_id and self.cfg.plans:
            self._current_plan_id = self.cfg.plans[0].id
        self._load_plan_into_form(self._current_plan_id)
        self._update_monitor_info()
        self._update_countdown()

    def _refresh_plan_list(self) -> None:
        self.plan_tree.delete(*self.plan_tree.get_children())
        for plan in sorted(self.cfg.plans, key=lambda p: (p.sale_ts or 0)):
            self.plan_tree.insert("", "end", iid=plan.id, values=(plan.display_name, short_sale_time(plan.sale_time)))
        self.plan_empty_hint.configure(
            text="" if self.cfg.plans else "还没有方案。点「新建」创建第一个，右侧填写演唱会信息后保存。"
        )
        if self._current_plan_id and self.cfg.find_plan(self._current_plan_id):
            self.plan_tree.selection_set(self._current_plan_id)
            self.plan_tree.focus(self._current_plan_id)

    def _refresh_monitor_combo(self) -> None:
        self._monitor_ids = [p.id for p in sorted(self.cfg.plans, key=lambda p: (p.sale_ts or 0))]
        names = []
        for pid in self._monitor_ids:
            plan = self.cfg.find_plan(pid)
            names.append(f"{plan.display_name}  ·  {short_sale_time(plan.sale_time)}")
        self.monitor_combo.configure(values=names)
        if self._monitor_ids:
            index = 0
            if self._current_plan_id in self._monitor_ids:
                index = self._monitor_ids.index(self._current_plan_id)
            self.monitor_combo.current(index)
        else:
            self.monitor_combo.set("")

    def _refresh_library_views(self) -> None:
        self.att_tree.delete(*self.att_tree.get_children())
        for att in self.cfg.attendees:
            self.att_tree.insert("", "end", iid=att.id, values=(att.name, att.id_type, att.masked_number(), att.phone))

        self.addr_tree.delete(*self.addr_tree.get_children())
        for addr in self.cfg.addresses:
            self.addr_tree.insert(
                "", "end", iid=addr.id,
                values=(addr.receiver, addr.phone, f"{addr.region}{addr.detail}", "★" if addr.is_default else ""),
            )

        # 观演人下拉（表单内 listbox）
        self.att_listbox.delete(0, "end")
        self._att_ids = []
        for att in self.cfg.attendees:
            self._att_ids.append(att.id)
            self.att_listbox.insert("end", f"{att.name}  ·  {att.id_type} {att.masked_number()}")

        # 地址下拉
        self._addr_ids = []
        labels = []
        for addr in self.cfg.addresses:
            self._addr_ids.append(addr.id)
            labels.append(addr.label)
        self.addr_combo.configure(values=labels)

    # ------------------------------------------------------------------ #
    # 方案表单
    # ------------------------------------------------------------------ #
    def _load_plan_into_form(self, plan_id: str) -> None:
        plan = self.cfg.find_plan(plan_id) if plan_id else None
        if plan is None:
            plan = Plan()
        self._current_plan_id = plan.id if self.cfg.find_plan(plan.id) else ""

        self.var_title.set(plan.title)
        self.var_city.set(plan.city)
        self.var_venue.set(plan.venue)
        self.var_session.set(plan.session_time)
        self.var_sale.set(plan.sale_time)
        self.var_url.set(plan.purchase_url)
        self.var_budget.set(f"{plan.budget:g}" if plan.budget else "")

        self._tier_rows = [TicketTier(name=t.name, price=t.price, note=t.note) for t in plan.tiers]
        self._refresh_tier_tree()

        self.att_listbox.selection_clear(0, "end")
        for att_id in plan.attendee_ids:
            if att_id in self._att_ids:
                self.att_listbox.selection_set(self._att_ids.index(att_id))

        if plan.address_id and plan.address_id in self._addr_ids:
            self.addr_combo.current(self._addr_ids.index(plan.address_id))
        else:
            self.addr_combo.set("")

        for minutes, var in self._reminder_vars.items():
            var.set(1 if minutes in plan.reminders else 0)

        self.note_text.delete("1.0", "end")
        self.note_text.insert("1.0", plan.note)

        self._form_snapshot = self._snapshot(self._collect_plan(validate=False))
        self.plan_hint.configure(text=f"上次保存：{plan.updated_at or '尚未保存'}")

    def _collect_plan(self, validate: bool = False) -> Plan:
        """把控件内容读回 Plan 对象。"""
        existing = self.cfg.find_plan(self._current_plan_id)
        budget_text = self.var_budget.get().strip()
        try:
            budget = float(budget_text) if budget_text else 0.0
        except ValueError:
            budget = 0.0

        selected = self.att_listbox.curselection()
        attendee_ids = [self._att_ids[i] for i in selected if i < len(self._att_ids)]

        addr_index = self.addr_combo.current()
        address_id = self._addr_ids[addr_index] if 0 <= addr_index < len(self._addr_ids) else ""

        plan = Plan(
            id=self._current_plan_id or "",
            title=self.var_title.get().strip(),
            city=self.var_city.get().strip(),
            venue=self.var_venue.get().strip(),
            session_time=self.var_session.get().strip(),
            sale_time=self.var_sale.get().strip(),
            purchase_url=self.var_url.get().strip(),
            budget=budget,
            tiers=[TicketTier(name=t.name, price=t.price, note=t.note) for t in self._tier_rows],
            attendee_ids=attendee_ids,
            address_id=address_id,
            reminders=[m for m, var in self._reminder_vars.items() if var.get()],
            note=self.note_text.get("1.0", "end").strip(),
            created_at=existing.created_at if existing else "",
            updated_at=existing.updated_at if existing else "",
        )
        return plan

    @staticmethod
    def _snapshot(plan: Plan) -> str:
        data = plan.to_dict()
        data.pop("updated_at", None)
        data.pop("created_at", None)
        return json.dumps(data, sort_keys=True, ensure_ascii=False)

    def _has_unsaved_changes(self) -> bool:
        if not self._current_plan_id:
            return False
        try:
            return self._snapshot(self._collect_plan()) != self._form_snapshot
        except Exception:  # noqa: BLE001
            return True

    def _maybe_save_pending(self) -> bool:
        if not self._has_unsaved_changes():
            return True
        answer = messagebox.askyesnocancel("未保存的修改", "当前方案有未保存的修改，是否保存？")
        if answer is None:
            return False
        if answer:
            return self._save_plan(silent=True)
        return True

    def _on_plan_select(self, _event: tk.Event) -> None:
        selection = self.plan_tree.selection()
        if not selection:
            return
        plan_id = selection[0]
        if plan_id == self._current_plan_id:
            return
        if not self._maybe_save_pending():
            if self._current_plan_id:
                self.plan_tree.selection_set(self._current_plan_id)
            return
        self._current_plan_id = plan_id
        self.cfg.active_plan_id = plan_id
        self._load_plan_into_form(plan_id)
        self._refresh_monitor_combo()
        self._update_monitor_info()
        self._persist_quiet()

    def _save_plan_clicked(self) -> None:
        self._save_plan(silent=False)

    def _save_plan(self, silent: bool = False) -> bool:
        plan = self._collect_plan()
        errors = validate_plan(plan)
        if errors:
            detail = "\n".join(f"· {e}" for e in errors)
            if silent:
                self.log.warn(f"方案「{plan.display_name}」保存时存在配置问题：{'；'.join(errors)}")
            else:
                if not messagebox.askyesno(
                    "配置尚不完整",
                    f"检测到以下问题：\n\n{detail}\n\n仍要保存为草稿吗？（草稿可以保存，但无法启动监控）",
                ):
                    return False

        plan.updated_at = fmt_dt(datetime.now())
        if not plan.created_at:
            plan.created_at = plan.updated_at

        existing = self.cfg.find_plan(plan.id)
        if existing is not None:
            index = self.cfg.plans.index(existing)
            self.cfg.plans[index] = plan
        else:
            self.cfg.plans.append(plan)
        self._current_plan_id = plan.id
        self.cfg.active_plan_id = plan.id

        try:
            self.store.save(self.cfg)
        except OSError as exc:
            messagebox.showerror("保存失败", f"无法写入配置文件：\n{exc}")
            self.log.error(f"配置保存失败：{exc}")
            return False

        self._form_snapshot = self._snapshot(plan)
        self._refresh_plan_list()
        self._refresh_monitor_combo()
        self._update_monitor_info()
        self.plan_hint.configure(text=f"已保存于 {plan.updated_at}")
        self.log.info(f"方案已保存 | {plan.display_name} | 开售 {plan.sale_time or '未设置'} | 票档 {plan.tier_text()}")
        self._set_status(f"方案「{plan.display_name}」已保存")
        return True

    def _persist_quiet(self) -> None:
        try:
            self.store.save(self.cfg)
        except OSError as exc:
            self.log.warn(f"配置写入失败：{exc}")

    def _save_settings(self) -> None:
        self.cfg.settings.auto_open_browser = bool(self.var_auto_open.get())
        self.cfg.settings.sound_enabled = bool(self.var_sound.get())
        self._persist_quiet()

    def _new_plan(self) -> None:
        if not self._maybe_save_pending():
            return
        plan = Plan(title="新方案", reminders=list(DEFAULT_REMINDERS), updated_at=fmt_dt(datetime.now()))
        self.cfg.plans.append(plan)
        self._current_plan_id = plan.id
        self.cfg.active_plan_id = plan.id
        self._persist_quiet()
        self._refresh_plan_list()
        self._refresh_monitor_combo()
        self._load_plan_into_form(plan.id)
        self.log.info("新建方案草稿")
        self._set_status("已新建方案，请填写演唱会信息后保存")

    def _duplicate_plan(self) -> None:
        source = self.cfg.find_plan(self._current_plan_id)
        if source is None:
            messagebox.showinfo("提示", "请先在左侧选择一个方案。")
            return
        if not self._maybe_save_pending():
            return
        data = source.to_dict()
        data.pop("id", None)
        data["title"] = f"{source.display_name} 副本"
        data["created_at"] = fmt_dt(datetime.now())
        data["updated_at"] = data["created_at"]
        clone = Plan.from_dict(data)
        self.cfg.plans.append(clone)
        self._current_plan_id = clone.id
        self._persist_quiet()
        self._refresh_plan_list()
        self._refresh_monitor_combo()
        self._load_plan_into_form(clone.id)
        self.log.info(f"复制方案：{source.display_name} -> {clone.display_name}")

    def _delete_plan(self) -> None:
        plan = self.cfg.find_plan(self._current_plan_id)
        if plan is None:
            messagebox.showinfo("提示", "请先在左侧选择一个方案。")
            return
        if not messagebox.askyesno("删除方案", f"确定删除「{plan.display_name}」吗？此操作不可撤销。"):
            return
        self.cfg.plans.remove(plan)
        self._current_plan_id = self.cfg.plans[0].id if self.cfg.plans else ""
        self.cfg.active_plan_id = self._current_plan_id
        self._persist_quiet()
        self._refresh_plan_list()
        self._refresh_monitor_combo()
        self._load_plan_into_form(self._current_plan_id)
        self.log.info(f"删除方案：{plan.display_name}")

    def _validate_clicked(self) -> None:
        plan = self._collect_plan()
        errors = validate_plan(plan)
        if errors:
            self.log.warn(f"配置校验未通过：{'；'.join(errors)}")
            messagebox.showwarning("配置校验", "发现以下问题：\n\n" + "\n".join(f"· {e}" for e in errors))
        else:
            self.log.info("配置校验通过")
            messagebox.showinfo("配置校验", "配置完整，可以进入执行监控。")

    # ------------------------------------------------------------------ #
    # 票档编辑
    # ------------------------------------------------------------------ #
    def _refresh_tier_tree(self) -> None:
        self.tier_tree.delete(*self.tier_tree.get_children())
        for index, tier in enumerate(self._tier_rows, start=1):
            self.tier_tree.insert(
                "", "end", iid=str(index - 1),
                values=(index, tier.name, f"{tier.price:g}" if tier.price else "", tier.note),
            )

    def _on_tier_select(self, _event: tk.Event) -> None:
        selection = self.tier_tree.selection()
        if not selection:
            return
        index = int(selection[0])
        if not 0 <= index < len(self._tier_rows):
            return
        tier = self._tier_rows[index]
        self.tier_name.delete(0, "end")
        self.tier_name.insert(0, tier.name)
        self.tier_price.delete(0, "end")
        self.tier_price.insert(0, f"{tier.price:g}" if tier.price else "")
        self.tier_note.delete(0, "end")
        self.tier_note.insert(0, tier.note)

    def _read_tier_inputs(self) -> TicketTier | None:
        name = self.tier_name.get().strip()
        if not name:
            messagebox.showinfo("提示", "请填写票档名称，例如「内场 VIP」或「看台 380」。")
            return None
        price_text = self.tier_price.get().strip()
        try:
            price = float(price_text) if price_text else 0.0
        except ValueError:
            messagebox.showinfo("提示", "价格需要填写数字，可以留空。")
            return None
        return TicketTier(name=name, price=price, note=self.tier_note.get().strip())

    def _tier_add(self) -> None:
        tier = self._read_tier_inputs()
        if tier is None:
            return
        self._tier_rows.append(tier)
        self._refresh_tier_tree()
        self.tier_name.delete(0, "end")
        self.tier_price.delete(0, "end")
        self.tier_note.delete(0, "end")
        self.tier_tree.selection_set(str(len(self._tier_rows) - 1))

    def _tier_update(self) -> None:
        selection = self.tier_tree.selection()
        if not selection:
            messagebox.showinfo("提示", "请先在列表中选中要更新的票档。")
            return
        index = int(selection[0])
        tier = self._read_tier_inputs()
        if tier is None:
            return
        self._tier_rows[index] = tier
        self._refresh_tier_tree()
        self.tier_tree.selection_set(str(index))

    def _tier_delete(self) -> None:
        selection = self.tier_tree.selection()
        if not selection:
            messagebox.showinfo("提示", "请先在列表中选中要删除的票档。")
            return
        index = int(selection[0])
        self._tier_rows.pop(index)
        self._refresh_tier_tree()

    def _tier_move(self, delta: int) -> None:
        selection = self.tier_tree.selection()
        if not selection:
            return
        index = int(selection[0])
        target = index + delta
        if not 0 <= target < len(self._tier_rows):
            return
        self._tier_rows[index], self._tier_rows[target] = self._tier_rows[target], self._tier_rows[index]
        self._refresh_tier_tree()
        self.tier_tree.selection_set(str(target))

    # ------------------------------------------------------------------ #
    # 资料库：观演人
    # ------------------------------------------------------------------ #
    def _on_att_select(self, _event: tk.Event) -> None:
        selection = self.att_tree.selection()
        if not selection:
            return
        att = self.cfg.find_attendee(selection[0])
        if att is None:
            return
        self.att_name.delete(0, "end")
        self.att_name.insert(0, att.name)
        self.att_type.set(att.id_type)
        self.att_no.delete(0, "end")
        self.att_no.insert(0, att.id_number)
        self.att_phone.delete(0, "end")
        self.att_phone.insert(0, att.phone)

    def _att_form_values(self) -> Attendee | None:
        att = Attendee(
            name=self.att_name.get().strip(),
            id_type=self.att_type.get().strip() or "身份证",
            id_number=self.att_no.get().strip(),
            phone=self.att_phone.get().strip(),
        )
        errors = validate_attendee(att)
        if errors:
            messagebox.showinfo("提示", "\n".join(errors))
            return None
        return att

    def _att_add(self) -> None:
        att = self._att_form_values()
        if att is None:
            return
        self.cfg.attendees.append(att)
        self._persist_quiet()
        self._refresh_library_views()
        self.att_tree.selection_set(att.id)
        self.log.info(f"新增观演人：{att.name}（{att.id_type}）")

    def _att_update(self) -> None:
        selection = self.att_tree.selection()
        if not selection:
            messagebox.showinfo("提示", "请先在列表中选择观演人。")
            return
        target = self.cfg.find_attendee(selection[0])
        if target is None:
            return
        att = self._att_form_values()
        if att is None:
            return
        target.name, target.id_type = att.name, att.id_type
        target.id_number, target.phone = att.id_number, att.phone
        self._persist_quiet()
        self._refresh_library_views()
        self._load_plan_into_form(self._current_plan_id)
        self.att_tree.selection_set(target.id)
        self.log.info(f"更新观演人：{target.name}")

    def _att_delete(self) -> None:
        selection = self.att_tree.selection()
        if not selection:
            messagebox.showinfo("提示", "请先在列表中选择观演人。")
            return
        target = self.cfg.find_attendee(selection[0])
        if target is None:
            return
        if not messagebox.askyesno("删除观演人", f"确定删除「{target.name}」吗？相关方案中的引用会被同时移除。"):
            return
        self.cfg.attendees.remove(target)
        for plan in self.cfg.plans:
            plan.attendee_ids = [i for i in plan.attendee_ids if i != target.id]
        self._persist_quiet()
        self._refresh_library_views()
        self._load_plan_into_form(self._current_plan_id)
        self.log.info(f"删除观演人：{target.name}")

    # ------------------------------------------------------------------ #
    # 资料库：地址
    # ------------------------------------------------------------------ #
    def _on_addr_select(self, _event: tk.Event) -> None:
        selection = self.addr_tree.selection()
        if not selection:
            return
        addr = self.cfg.find_address(selection[0])
        if addr is None:
            return
        self.addr_receiver.delete(0, "end")
        self.addr_receiver.insert(0, addr.receiver)
        self.addr_phone.delete(0, "end")
        self.addr_phone.insert(0, addr.phone)
        self.addr_region.delete(0, "end")
        self.addr_region.insert(0, addr.region)
        self.addr_detail.delete(0, "end")
        self.addr_detail.insert(0, addr.detail)
        self.var_addr_default.set(1 if addr.is_default else 0)

    def _addr_form_values(self) -> Address | None:
        addr = Address(
            receiver=self.addr_receiver.get().strip(),
            phone=self.addr_phone.get().strip(),
            region=self.addr_region.get().strip(),
            detail=self.addr_detail.get().strip(),
            is_default=bool(self.var_addr_default.get()),
        )
        errors = validate_address(addr)
        if errors:
            messagebox.showinfo("提示", "\n".join(errors))
            return None
        return addr

    def _addr_add(self) -> None:
        addr = self._addr_form_values()
        if addr is None:
            return
        if addr.is_default:
            for other in self.cfg.addresses:
                other.is_default = False
        self.cfg.addresses.append(addr)
        self._persist_quiet()
        self._refresh_library_views()
        self.addr_tree.selection_set(addr.id)
        self.log.info(f"新增收货地址：{addr.receiver}")

    def _addr_update(self) -> None:
        selection = self.addr_tree.selection()
        if not selection:
            messagebox.showinfo("提示", "请先在列表中选择地址。")
            return
        target = self.cfg.find_address(selection[0])
        if target is None:
            return
        addr = self._addr_form_values()
        if addr is None:
            return
        if addr.is_default:
            for other in self.cfg.addresses:
                other.is_default = False
        target.receiver, target.phone = addr.receiver, addr.phone
        target.region, target.detail, target.is_default = addr.region, addr.detail, addr.is_default
        self._persist_quiet()
        self._refresh_library_views()
        self._load_plan_into_form(self._current_plan_id)
        self.addr_tree.selection_set(target.id)
        self.log.info(f"更新收货地址：{target.receiver}")

    def _addr_delete(self) -> None:
        selection = self.addr_tree.selection()
        if not selection:
            messagebox.showinfo("提示", "请先在列表中选择地址。")
            return
        target = self.cfg.find_address(selection[0])
        if target is None:
            return
        if not messagebox.askyesno("删除地址", f"确定删除「{target.receiver}」的地址吗？"):
            return
        self.cfg.addresses.remove(target)
        for plan in self.cfg.plans:
            if plan.address_id == target.id:
                plan.address_id = ""
        self._persist_quiet()
        self._refresh_library_views()
        self._load_plan_into_form(self._current_plan_id)
        self.log.info(f"删除收货地址：{target.receiver}")

    # ------------------------------------------------------------------ #
    # 执行监控
    # ------------------------------------------------------------------ #
    def _monitor_plan(self) -> Plan | None:
        index = self.monitor_combo.current()
        if 0 <= index < len(self._monitor_ids):
            return self.cfg.find_plan(self._monitor_ids[index])
        return None

    def _on_monitor_plan_change(self, _event: tk.Event) -> None:
        plan = self._monitor_plan()
        if plan:
            self._current_plan_id = plan.id
            self._update_monitor_info()
            self._update_countdown()

    def _update_monitor_info(self) -> None:
        plan = self._monitor_plan()
        labels = self.info_labels
        if plan is None:
            for key in labels:
                labels[key].configure(text="—")
            labels["时钟状态"].configure(text=self._clock_text())
            return
        labels["场次"].configure(text=plan.session_time or "未填写")
        labels["开售时间"].configure(text=plan.sale_time or "未填写")
        labels["票档顺序"].configure(text=plan.tier_text())
        labels["预算上限"].configure(text=f"¥{plan.budget:g}" if plan.budget else "未设置")
        labels["观演人"].configure(text=self.cfg.attendee_names(plan))
        labels["收货地址"].configure(text=self.cfg.address_label(plan))
        labels["时钟状态"].configure(text=self._clock_text())

    def _clock_text(self) -> str:
        calibration = self.clock.calibration
        if calibration is None:
            return "未校准"
        if not calibration.ok:
            return "校准失败（使用本机时间）"
        return calibration.describe()

    def _start_monitor(self) -> None:
        if self.engine.running:
            messagebox.showinfo("提示", "监控已经在运行中。")
            return
        plan = self._monitor_plan()
        if plan is None:
            messagebox.showinfo("提示", "请先在「① 抢票方案」里创建并保存一个方案。")
            return

        errors = validate_plan(plan)
        if errors:
            self.log.warn(f"启动被拒绝：方案「{plan.display_name}」配置不完整")
            messagebox.showwarning(
                "无法启动",
                "方案配置不完整，请先补全：\n\n" + "\n".join(f"· {e}" for e in errors),
            )
            return

        if self.clock.calibration is None or not self.clock.calibration.ok:
            if not messagebox.askyesno(
                "时钟未校准",
                "当前尚未成功校准系统时间，倒计时将直接使用本机时钟。\n"
                "本机时钟偏差几十毫秒到数秒都很常见，建议先点右上角「校准时间」。\n\n仍要继续吗？",
            ):
                return

        session_path = self.store.session_log_path(plan.display_name)
        self.log.open_session(session_path, header=f"方案：{plan.display_name} | 开售：{plan.sale_time}")
        ok, message = self.engine.start(plan, self.cfg.settings)
        if not ok:
            self.log.close_session()
            messagebox.showerror("无法启动", message)
            return

        self.log.info(f"本次监控明细日志：{session_path.name}", source="app")
        for var in self._checklist_vars:
            var.set(0)
        self._set_checklist_alert(False)
        self.alert_label.configure(text="")
        self._update_checklist_status()
        self._update_monitor_buttons()
        self.nb.select(2)
        self._set_status(f"正在监控「{plan.display_name}」")

    def _stop_monitor(self) -> None:
        if not self.engine.running:
            return
        self.engine.stop()
        self.log.close_session()
        self._update_monitor_buttons()
        self.alert_label.configure(text="")
        self._set_status("监控已停止")

    def _update_monitor_buttons(self) -> None:
        running = self.engine.running
        self.start_btn.state(["disabled"] if running else ["!disabled"])
        self.stop_btn.state(["!disabled"] if running else ["disabled"])
        self.monitor_combo.configure(state="disabled" if running else "readonly")

    def _open_purchase(self, auto: bool) -> None:
        plan = None
        session = self.engine.session
        if session is not None:
            plan = self.cfg.find_plan(session.plan_id)
        if plan is None:
            plan = self._monitor_plan()
        url = plan.purchase_url.strip() if plan else ""
        if not url:
            messagebox.showinfo("提示", "该方案还没有填写购票页链接。")
            self.log.warn("尝试打开购票页失败：链接为空")
            return
        try:
            webbrowser.open(url)
            origin = "自动" if auto else "手动"
            self.log.info(f"{origin}打开购票页：{url}", source="action")
            self._set_status("已在浏览器中打开购票页，请手动完成登录与下单")
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"打开浏览器失败：{exc}")
            messagebox.showerror("打开失败", f"无法调用默认浏览器：\n{exc}")

    def _on_checklist_toggle(self, index: int) -> None:
        checked = bool(self._checklist_vars[index].get())
        item = CHECKLIST_ITEMS[index]
        self.log.info(f"核对项{'完成' if checked else '取消'}：{item}", source="action")
        self._update_checklist_status()

    def _update_checklist_status(self) -> None:
        done = sum(1 for v in self._checklist_vars if v.get())
        total = len(self._checklist_vars)
        if done == total:
            self.check_status.configure(text=f"全部核对完成（{done}/{total}），可以进入冲刺状态", style="Ok.TLabel")
        else:
            self.check_status.configure(text=f"已核对 {done}/{total}", style="Muted.TLabel")

    def _set_checklist_alert(self, active: bool) -> None:
        self.check_box.configure(
            text="⚠ 开售前核对清单 —— 现在逐项确认" if active else "开售前核对清单"
        )

    # ------------------------------------------------------------------ #
    # 事件处理
    # ------------------------------------------------------------------ #
    def _handle_event(self, kind: str, payload: dict) -> None:
        if kind == "reminder":
            minutes = payload.get("minutes", 0)
            remaining = payload.get("remaining", 0)
            self.log.warn(f"提醒触发：距开售 {minutes} 分钟（剩余 {fmt_duration(remaining)}）", source="engine")
            self.alert_label.configure(text=f"⏰ 距开售 {minutes} 分钟 —— {fmt_duration(remaining)}")
            self._beep("reminder", minutes)
            self._set_status(f"距开售 {minutes} 分钟")
        elif kind == "checklist":
            self.log.warn("进入开售前核对窗口，请逐项确认清单", source="engine")
            self.alert_label.configure(text="⚠ 进入最后 60 秒，请核对清单并打开购票页")
            self._set_checklist_alert(True)
            self._beep("checklist", 1)
        elif kind == "open":
            url = payload.get("url", "")
            if url:
                self._open_purchase(True)
            else:
                self.log.warn("已到自动打开时间，但该方案没有填写购票页链接", source="engine")
        elif kind == "onsale":
            self.log.warn("已到开售时刻，请立即在官方页面手动完成下单与支付", source="engine")
            self.alert_label.configure(text="🔔 已开售 —— 请立即在浏览器中手动操作")
            self._beep("onsale", 1)
            self._set_status("已开售，等待人工操作")
            self._update_monitor_buttons()

    def _beep(self, kind: str, minutes: int) -> None:
        if not self.cfg.settings.sound_enabled:
            return
        try:
            self.bell()
        except tk.TclError:
            pass

        def worker() -> None:
            try:
                import winsound
            except ImportError:
                return
            try:
                if kind == "onsale":
                    for freq in (1200, 900, 1200, 900, 1500):
                        winsound.Beep(freq, 170)
                elif kind == "checklist":
                    for _ in range(2):
                        winsound.Beep(1100, 120)
                else:
                    times = 1 if minutes >= 30 else 2 if minutes >= 10 else 3 if minutes >= 5 else 4
                    for _ in range(times):
                        winsound.Beep(950, 110)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------ #
    # 时钟校准
    # ------------------------------------------------------------------ #
    def _calibrate(self, quiet: bool = False) -> None:
        self.calib_btn.state(["disabled"])
        self.clock_label.configure(text="时钟：校准中…", style="Warn.TLabel")
        self._set_status("正在校准系统时间…")

        def worker() -> None:
            calibration = self.clock.calibrate(self.cfg.settings.http_timeout)
            self._ui_queue.put(("calibration", calibration))

        threading.Thread(target=worker, daemon=True).start()
        if not quiet:
            self.log.info("开始校准系统时间")

    def _apply_calibration(self, calibration: Calibration) -> None:
        self.calib_btn.state(["!disabled"])
        if calibration.ok:
            self.clock_label.configure(text=f"时钟：{calibration.describe()}", style="Ok.TLabel")
            self.log.info(
                f"时间校准成功 | 偏差={calibration.offset * 1000:+.0f}ms | "
                f"精度=±{calibration.accuracy * 1000:.0f}ms | {calibration.detail()}"
            )
            self._set_status(f"时间已校准，偏差 {calibration.offset * 1000:+.0f}ms")
        else:
            self.clock_label.configure(text="时钟：校准失败（使用本机时间）", style="Danger.TLabel")
            self.log.warn(f"时间校准失败：{calibration.message}")
            self._set_status("时间校准失败，已回退到本机时间")
        self._update_monitor_info()

    # ------------------------------------------------------------------ #
    # 日志视图
    # ------------------------------------------------------------------ #
    def _append_log(self, record: Record) -> None:
        if not self._log_passes_filter(record.level):
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", record.format() + "\n", record.level)
        self._log_count += 1
        if self._log_count > 4000:
            self.log_text.delete("1.0", "600.0")
            self._log_count -= 600
        self.log_text.configure(state="disabled")
        if self.var_autoscroll.get():
            self.log_text.see("end")

    def _log_passes_filter(self, level: str) -> bool:
        index = self.log_level.current()
        thresholds = {0: 0, 1: 1, 2: 2, 3: 3}
        return LEVEL_ORDER.get(level, 1) >= thresholds.get(index, 0)

    def _render_logs(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self._log_count = 0
        for record in self.log.snapshot():
            if not self._log_passes_filter(record.level):
                continue
            self.log_text.insert("end", record.format() + "\n", record.level)
            self._log_count += 1
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def _clear_log_view(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._log_count = 0

    def _open_log_dir(self) -> None:
        path = str(self.store.logs_dir)
        try:
            if sys.platform == "win32":
                os.startfile(path)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打开失败", f"无法打开日志目录：\n{exc}")

    # ------------------------------------------------------------------ #
    # 主循环
    # ------------------------------------------------------------------ #
    def _tick(self) -> None:
        try:
            self._drain_ui_queue()
            for record in self.log.drain():
                self._append_log(record)
            if self.engine.running:
                for kind, payload in self.engine.poll():
                    self._handle_event(kind, payload)
            self._update_countdown()
        except Exception as exc:  # noqa: BLE001
            if not self._tick_error_logged:
                self._tick_error_logged = True
                self.log.error(f"界面刷新异常：{exc}")
        finally:
            self.after(100, self._tick)

    def _drain_ui_queue(self) -> None:
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                return
            if kind == "calibration":
                self._apply_calibration(payload)

    def _update_countdown(self) -> None:
        if self.engine.running:
            remaining = self.engine.remaining()
            suffix = ""
        else:
            plan = self._monitor_plan()
            remaining = (plan.sale_ts - self.clock.now()) if (plan and plan.sale_ts) else None
            suffix = "（预览，未启动监控）" if remaining is not None else ""

        self.countdown_label.configure(text=fmt_countdown(remaining))
        if remaining is None:
            style_name = "Idle"
        elif remaining <= 0:
            style_name = "Done"
        elif remaining <= 60:
            style_name = "Danger"
        elif remaining <= 600:
            style_name = "Warn"
        else:
            style_name = "Accent"
        self.countdown_label.configure(style=f"{style_name}.Countdown.TLabel")

        self.phase_label.configure(text=f"阶段：{phase_label(remaining)}{suffix}")
        self.info_labels["当前时间"].configure(text=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock.now())))
        self.info_labels["时钟状态"].configure(text=self._clock_text())
        self.status_right.configure(text=f"校准时间 {time.strftime('%H:%M:%S', time.localtime(self.clock.now()))}")

    def _set_status(self, message: str) -> None:
        self.status_left.configure(text=message)

    # ------------------------------------------------------------------ #
    def _on_close(self) -> None:
        if self.engine.running:
            if not messagebox.askyesno("退出", "监控仍在运行，确定退出吗？"):
                return
            self.engine.stop("程序退出")
        if self._has_unsaved_changes():
            answer = messagebox.askyesnocancel("退出", "当前方案有未保存的修改，是否保存后退出？")
            if answer is None:
                return
            if answer:
                self._save_plan(silent=True)
        self.log.info(f"{APP_NAME} 退出")
        self.log.close()
        self.destroy()

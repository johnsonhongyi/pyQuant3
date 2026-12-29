# -*- coding: utf-8 -*-
"""
crypto_tide_v3/ui/main_dialog.py
--------------------------------
独立 24×7 数字货币潮汐钟摆 V3 全自动模拟交易机主看板窗口。

设计要点：
1. 独立顶层窗口 `super().__init__(None)`，`WA_DeleteOnClose=False`，零污染 ATS 布局；
2. 复用 `ats.ui.styles` 暗黑主题与配置持久化、`ats.ui.proxy_dialog.ProxySettingsDialog`
   与 `GLOBAL_PROXY_EVENT_BRIDGE`、`tk_gui_modules.magnetic_dock.bind_qt_magnetic_dock`；
3. **24×7 磁吸后台运行**：窗口隐藏/磁吸停靠时仅暂停表格高频重绘（保留 5s 轻量把手标题刷新），
   绝不停止 `CryptoAutoEngineService`；点击右上角关闭且勾选「磁吸后台24×7」时自动磁吸至屏幕边缘继续运行；
4. 双击雷达表、持仓表、成交表任意行 → 打开/复用 `CryptoV3FollowStrategyDialog` 跟单策略视图；
5. 内置「🧪 快速历史回放」后台线程验证各 V3 变体表现。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QByteArray, QEvent, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from crypto_tide_v3.config import (
    NETWORK_MODE_LABELS,
    NETWORK_MODES,
    STRATEGY_VARIANT_LABELS,
    STRATEGY_VARIANTS,
    format_crypto_price,
)
from crypto_tide_v3.service import CryptoAutoEngineService
from crypto_tide_v3.ui.follow_strategy_view import CryptoV3FollowStrategyDialog

_dialog_instance: Optional["CryptoTideV3Dialog"] = None

_COLOR_UP = "#ff5252"     # A股/ATS标准：上涨 / 盈利红
_COLOR_DOWN = "#00e676"   # A股/ATS标准：下跌 / 亏损绿
_COLOR_FLAT = "#cbd5e1"   # 平盘 / 0 灰白


def _pnl_qcolor(val: float) -> QColor:
    if val > 0:
        return QColor(_COLOR_UP)
    if val < 0:
        return QColor(_COLOR_DOWN)
    return QColor(_COLOR_FLAT)


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _layout_config_path(explicit_path: Optional[str | Path] = None) -> Path:
    if explicit_path is not None and str(explicit_path).strip():
        return Path(explicit_path)
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "pytest_crypto_tide_v3_ui_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("crypto_tide_v3_ui_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "crypto_tide_v3_ui_layout.json"


def should_auto_open_crypto_tide_v3(layout_path: Optional[str | Path] = None) -> bool:
    """读取加密潮汐 V3 窗口持久化开关：仅当上次退出 ATS 时仍保持打开/磁吸态才自动随 ATS 启动。"""
    p = _layout_config_path(layout_path)
    try:
        if not p.is_file():
            return False
        data = json.loads(p.read_text(encoding="utf-8"))
        return bool(data.get("is_open", False)) if isinstance(data, dict) else False
    except Exception:
        return False


class CryptoTideV3Dialog(QDialog):
    """🪙 独立 24×7 数字货币潮汐钟摆 V3 全自动模拟交易与诊断终端。"""

    _sig_replay_done = pyqtSignal(dict)
    _sig_log_line = pyqtSignal(str)

    def __init__(
        self,
        parent_window: Optional[QWidget] = None,
        *,
        service: Optional[CryptoAutoEngineService] = None,
        auto_start_service: bool = True,
        layout_path: Optional[str | Path] = None,
    ) -> None:
        super().__init__(None)
        self.parent_window = parent_window
        self.service = service or CryptoAutoEngineService(on_log=lambda line: self._sig_log_line.emit(line))
        self._follow_dlg: Optional[CryptoV3FollowStrategyDialog] = None
        self._force_exit: bool = False
        self._magnetic_dock = None
        self._layout_path: Path = _layout_config_path(layout_path)
        self._is_open_state: bool = True
        self._closing_with_ats: bool = False
        self._restoring_layout: bool = False

        # 磁吸标准契约属性（与 FollowStrategyManagerDialog / QtMagneticDockAdapter 对齐）
        self.anchor_edge: Optional[str] = None
        self.is_hidden_state: bool = False
        self.normal_geometry: Optional[QRect] = None
        self.stays_on_top: bool = False
        self.hover_ticks: int = 0
        self.leave_ticks: int = 0
        self._is_dragging: bool = False
        self._in_snap_action: bool = False
        self.anim_group = None
        self._last_show_time: float = 0.0
        self._has_hovered_since_show: bool = False
        self._is_auto_popping: bool = False
        self._closed: bool = False

        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._check_hover)

        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(350)
        self.snap_timer.timeout.connect(self._detect_and_snap)

        self._radar_sort_col: int = 8  # 默认按赛马分降序
        self._radar_sort_desc: bool = True
        self._only_pinned: bool = False
        self._pos_sort_col: int = 4    # 默认按浮盈%降序
        self._pos_sort_desc: bool = True
        self._trade_sort_col: int = 0  # 默认按时间降序
        self._trade_sort_desc: bool = True

        self.setWindowTitle("🪙 加密潮汐V3 | 等待启动")
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)

        try:
            from ats.ui.styles import apply_dark_theme
            apply_dark_theme(self)
        except Exception:
            pass

        self._sig_replay_done.connect(self._on_replay_finished)
        self._sig_log_line.connect(self._append_log_line)

        self._init_ui()
        self._bind_magnetic_dock()
        self._restore_geometry()
        self._connect_proxy_bridge()

        self._ui_timer = QTimer(self)
        self._ui_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._ui_timer.setInterval(2000)
        self._ui_timer.timeout.connect(self._refresh_ui)

        self._title_timer = QTimer(self)
        self._title_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        self._title_timer.setInterval(5000)
        self._title_timer.timeout.connect(self._refresh_dock_title_only)
        self._title_timer.start()

        if auto_start_service and not self.service.is_running():
            self.service.start()

        self._refresh_ui()

    def _detect_and_snap(self) -> None:
        if getattr(self, "_magnetic_dock", None):
            self._magnetic_dock.detect_and_snap()

    def _check_hover(self) -> None:
        if getattr(self, "_magnetic_dock", None):
            self._magnetic_dock.check_hover()

    def _toggle_stay_on_top(self) -> None:
        self.stays_on_top = not self.stays_on_top
        if self.stays_on_top and hasattr(self, "snap_timer"):
            self.snap_timer.stop()
        if self.stays_on_top and hasattr(self, "hover_timer"):
            self.hover_timer.stop()
        try:
            was_vis = self.isVisible()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self.stays_on_top)
            if was_vis:
                self.show()
        except Exception:
            pass
        dock = getattr(self, "_magnetic_dock", None)
        if dock is not None and hasattr(dock, "on_stays_on_top_changed"):
            try:
                dock.on_stays_on_top_changed(self.stays_on_top)
            except Exception:
                pass

    def dock_now(self) -> None:
        """一键立即磁吸停靠至屏幕边缘（已停靠隐藏时自动弹出）。"""
        dock = getattr(self, "_magnetic_dock", None)
        if dock is None:
            return
        if self.is_hidden_state:
            dock.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)
            return
        if self.stays_on_top:
            self._toggle_stay_on_top()
        try:
            self.service.request_compress()
        except Exception:
            pass
        if not self.anchor_edge:
            dock.detect_and_snap(force_nearest=True)
        dock.hide_to_edge()

    def _bind_magnetic_dock(self) -> None:
        try:
            from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
            self._magnetic_dock = bind_qt_magnetic_dock(
                self,
                title="加密V3",
                accent_color="#f59e0b",
                margin=35,
                allow_bottom=True,
                min_width=640,
                min_height=420,
                on_state_saved=self._save_geometry,
                on_status_message=self._on_dock_status_message,
            )
        except Exception:
            self._magnetic_dock = None

    def _on_dock_status_message(self, message: str) -> None:
        if hasattr(self, "lbl_dock_status") and self.lbl_dock_status is not None:
            self.lbl_dock_status.setText(str(message or ""))

    def _connect_proxy_bridge(self) -> None:
        try:
            from ats.ui.proxy_dialog import GLOBAL_PROXY_EVENT_BRIDGE
            GLOBAL_PROXY_EVENT_BRIDGE.proxy_changed_signal.connect(self._on_global_proxy_changed)
        except Exception:
            pass

    def _on_global_proxy_changed(self, _cfg: dict) -> None:
        self.service.reset_proxy_route()

    def _create_card(self, title: str, accent: str) -> Dict[str, Any]:
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame {{ background-color: #151c28; border: 1px solid #263242; border-left: 3px solid {accent}; border-radius: 4px; }}"
        )
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("color: #94a3b8; font-size: 8.5pt; border: none;")
        lbl_v = QLabel("--")
        lbl_v.setStyleSheet(f"color: {accent}; font-size: 12pt; font-weight: bold; border: none;")
        lbl_s = QLabel("--")
        lbl_s.setStyleSheet("color: #cbd5e1; font-size: 8pt; border: none;")
        lay.addWidget(lbl_t)
        lay.addWidget(lbl_v)
        lay.addWidget(lbl_s)
        return {"frame": frame, "value": lbl_v, "sub": lbl_s}

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # 顶栏控制区（紧凑双行布局，避免单行过宽撑出屏幕右边界导致无法磁吸）
        chk_qss = (
            "QCheckBox { color:#e2e8f0; spacing:5px; font-weight:bold; }"
            "QCheckBox::indicator { width:15px; height:15px; border:1px solid #64748b; border-radius:3px; background:#0f172a; }"
            "QCheckBox::indicator:checked { background:#10b981; border:2px solid #6ee7b7; }"
        )
        top_row1 = QHBoxLayout()
        top_row1.setSpacing(6)

        self.chk_auto_trade = QCheckBox("🤖 自动模拟")
        self.chk_auto_trade.setStyleSheet(chk_qss)
        self.chk_auto_trade.setChecked(self.service.cfg.auto_trade_enabled)
        self.chk_auto_trade.toggled.connect(self._on_config_control_changed)
        top_row1.addWidget(self.chk_auto_trade)

        self.chk_bg_24x7 = QCheckBox("后台24×7")
        self.chk_bg_24x7.setStyleSheet(chk_qss)
        self.chk_bg_24x7.setToolTip("勾选后关闭窗口会自动缩入边缘磁吸把手，保持后台运行")
        self.chk_bg_24x7.setChecked(self.service.cfg.keep_running_in_background)
        self.chk_bg_24x7.toggled.connect(self._on_config_control_changed)
        top_row1.addWidget(self.chk_bg_24x7)

        self.chk_follow_power = QCheckBox("🌙 随低功耗休眠")
        self.chk_follow_power.setStyleSheet(chk_qss)
        self.chk_follow_power.setToolTip("勾选后在管理器低功耗时段暂停拉流与写盘（0 网络/0 写盘）；取消勾选则 24×7 通宵拉流")
        self.chk_follow_power.setChecked(bool(getattr(self.service.cfg, "follow_power_plan", True)))
        self.chk_follow_power.toggled.connect(self._on_config_control_changed)
        top_row1.addWidget(self.chk_follow_power)

        self.btn_dock_now = QPushButton("🧲 磁吸(Q)")
        self.btn_dock_now.setToolTip("立即贴边磁吸成后台把手（也可按 Q 键或将窗口拖至屏幕边缘松手自动吸附）")
        self.btn_dock_now.setStyleSheet(
            "QPushButton { background:#3b260c; color:#fde68a; border:1px solid #f59e0b; border-radius:3px; padding:3px 8px; font-weight:bold; }"
            "QPushButton:hover { background:#f59e0b; color:#0b0f14; }"
        )
        self.btn_dock_now.clicked.connect(self.dock_now)
        top_row1.addWidget(self.btn_dock_now)

        self.lbl_dock_status = QLabel("")
        self.lbl_dock_status.setStyleSheet("color:#94a3b8; font-size:8pt;")
        top_row1.addWidget(self.lbl_dock_status, 1)

        self.btn_exit = QPushButton("🛑 彻底退出")
        self.btn_exit.setStyleSheet("QPushButton { background:#7f1d1d; color:#fecaca; border:1px solid #ef4444; font-weight:bold; }")
        self.btn_exit.clicked.connect(self._on_force_exit_clicked)
        top_row1.addWidget(self.btn_exit)
        root.addLayout(top_row1)

        top_row2 = QHBoxLayout()
        top_row2.setSpacing(6)

        self.cmb_variant = QComboBox()
        self.cmb_variant.setMaximumWidth(230)
        for v in STRATEGY_VARIANTS:
            self.cmb_variant.addItem(STRATEGY_VARIANT_LABELS.get(v, v), v)
        idx_v = self.cmb_variant.findData(self.service.cfg.strategy_variant)
        if idx_v >= 0:
            self.cmb_variant.setCurrentIndex(idx_v)
        self.cmb_variant.currentIndexChanged.connect(self._on_config_control_changed)
        top_row2.addWidget(self.cmb_variant)

        self.cmb_net = QComboBox()
        self.cmb_net.setMaximumWidth(170)
        for m in NETWORK_MODES:
            self.cmb_net.addItem(NETWORK_MODE_LABELS.get(m, m), m)
        idx_m = self.cmb_net.findData(self.service.cfg.network_mode)
        if idx_m >= 0:
            self.cmb_net.setCurrentIndex(idx_m)
        self.cmb_net.currentIndexChanged.connect(self._on_config_control_changed)
        top_row2.addWidget(self.cmb_net)

        self.btn_proxy = QPushButton("🌐 代理")
        self.btn_proxy.clicked.connect(self._open_proxy_settings)
        top_row2.addWidget(self.btn_proxy)

        self.btn_backfill = QPushButton("🔄 回补对齐")
        self.btn_backfill.clicked.connect(self.service.request_backfill)
        top_row2.addWidget(self.btn_backfill)

        self.btn_compress = QPushButton("🗜️ 立即压缩")
        self.btn_compress.clicked.connect(self.service.request_compress)
        top_row2.addWidget(self.btn_compress)

        self.btn_replay = QPushButton("🧪 快速回放")
        self.btn_replay.clicked.connect(self._run_replay_async)
        top_row2.addWidget(self.btn_replay)

        top_row2.addStretch(1)
        root.addLayout(top_row2)

        # 4 张摘要卡片
        cards = QHBoxLayout()
        cards.setSpacing(6)
        self.card_wave = self._create_card("🌊 全市场潮汐与水量", "#38bdf8")
        self.card_account = self._create_card("💰 模拟净值与收益率", "#00e676")
        self.card_perf = self._create_card("📊 胜率 / PF / 最大回撤", "#facc15")
        self.card_storage = self._create_card("🗜️ Zstd压缩与路由健康", "#f59e0b")
        cards.addWidget(self.card_wave["frame"])
        cards.addWidget(self.card_account["frame"])
        cards.addWidget(self.card_perf["frame"])
        cards.addWidget(self.card_storage["frame"])
        root.addLayout(cards)

        # 主 Tab 区
        self.tabs = QTabWidget()

        # Tab 1: V3 赛马与逃逸雷达
        t_radar = QWidget()
        l_radar = QVBoxLayout(t_radar)
        l_radar.setContentsMargins(4, 4, 4, 4)

        radar_bar = QHBoxLayout()
        radar_bar.setSpacing(6)
        self.chk_only_pinned = QCheckBox("⭐ 仅看优先关注")
        self.chk_only_pinned.toggled.connect(self._on_only_pinned_toggled)
        radar_bar.addWidget(self.chk_only_pinned)

        btn_reset_pins = QPushButton("📌 重置关注(BTC/ETH/SOL/BNB)")
        btn_reset_pins.clicked.connect(self._on_reset_pinned_clicked)
        radar_bar.addWidget(btn_reset_pins)

        lbl_hint = QLabel("💡 点击任意列头升降序排序 · 右键置顶/取消优先关注 · 双击打开跟单策略视图")
        lbl_hint.setStyleSheet("color: #94a3b8; font-size: 8.5pt;")
        radar_bar.addWidget(lbl_hint, 1)
        l_radar.addLayout(radar_bar)

        self.tbl_radar = QTableWidget(0, 12)
        self.tbl_radar.setHorizontalHeaderLabels([
            "代码", "名称", "现价", "日涨跌%", "24h%", "VWAP乖离%",
            "动能状态", "紧凑生态", "赛马分", "RankVB%", "吸水倍数", "触发变体",
        ])
        self.tbl_radar.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_radar.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_radar.setSortingEnabled(False)
        self.tbl_radar.verticalHeader().setVisible(False)
        r_hdr = self.tbl_radar.horizontalHeader()
        r_hdr.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        r_hdr.setStretchLastSection(True)
        r_hdr.setSectionsClickable(True)
        r_hdr.setSortIndicatorShown(True)
        r_hdr.setSortIndicator(self._radar_sort_col, Qt.SortOrder.DescendingOrder)
        r_hdr.sectionClicked.connect(self._on_radar_header_clicked)
        self.tbl_radar.cellDoubleClicked.connect(self._on_radar_double_clicked)
        self.tbl_radar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_radar.customContextMenuRequested.connect(self._show_radar_context_menu)
        l_radar.addWidget(self.tbl_radar, 1)
        self.tabs.addTab(t_radar, "🌊 V3赛马与逃逸雷达")

        # Tab 2: 自动模拟持仓与成交账本
        t_trade = QWidget()
        l_trade = QVBoxLayout(t_trade)
        l_trade.setContentsMargins(4, 4, 4, 4)
        sp = QSplitter(Qt.Orientation.Vertical)

        pos_box = QWidget()
        pl = QVBoxLayout(pos_box)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addWidget(QLabel("当前模拟持仓（双击查看跟单视图）："))
        self.tbl_pos = QTableWidget(0, 9)
        self.tbl_pos.setHorizontalHeaderLabels([
            "代码", "数量", "成本价", "现价", "浮盈%", "止损红线", "TP1止盈", "原型", "护盾",
        ])
        self.tbl_pos.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_pos.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_pos.setSortingEnabled(False)
        self.tbl_pos.verticalHeader().setVisible(False)
        p_hdr = self.tbl_pos.horizontalHeader()
        p_hdr.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        p_hdr.setSectionsClickable(True)
        p_hdr.setSortIndicatorShown(True)
        p_hdr.setSortIndicator(self._pos_sort_col, Qt.SortOrder.DescendingOrder)
        p_hdr.sectionClicked.connect(self._on_pos_header_clicked)
        self.tbl_pos.cellDoubleClicked.connect(self._on_pos_double_clicked)
        pl.addWidget(self.tbl_pos)
        sp.addWidget(pos_box)

        tr_box = QWidget()
        tl = QVBoxLayout(tr_box)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addWidget(QLabel("最近模拟成交账本（双击查看跟单视图）："))
        self.tbl_trades = QTableWidget(0, 8)
        self.tbl_trades.setHorizontalHeaderLabels([
            "时间", "代码", "方向", "规则", "成交价", "盈亏%", "盈亏$", "理由",
        ])
        from crypto_tide_v3.config import get_local_tz_label
        if self.tbl_trades.horizontalHeaderItem(0) is not None:
            self.tbl_trades.horizontalHeaderItem(0).setToolTip(f"系统本地时区 ({get_local_tz_label()})")
        self.tbl_trades.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_trades.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_trades.setSortingEnabled(False)
        self.tbl_trades.verticalHeader().setVisible(False)
        t_hdr = self.tbl_trades.horizontalHeader()
        t_hdr.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        t_hdr.setStretchLastSection(True)
        t_hdr.setSectionsClickable(True)
        t_hdr.setSortIndicatorShown(True)
        t_hdr.setSortIndicator(self._trade_sort_col, Qt.SortOrder.DescendingOrder)
        t_hdr.sectionClicked.connect(self._on_trade_header_clicked)
        self.tbl_trades.cellDoubleClicked.connect(self._on_trade_double_clicked)
        tl.addWidget(self.tbl_trades)
        sp.addWidget(tr_box)
        l_trade.addWidget(sp, 1)
        self.tabs.addTab(t_trade, "🤖 自动模拟持仓与账本")

        # Tab 3: V3 诊断与快速历史回放
        t_diag = QWidget()
        l_diag = QVBoxLayout(t_diag)
        l_diag.setContentsMargins(4, 4, 4, 4)

        self.tbl_replay = QTableWidget(0, 7)
        self.tbl_replay.setHorizontalHeaderLabels([
            "策略变体", "平仓笔数", "胜率%", "盈亏比(PF)", "净收益率%", "均盈%", "最大回撤%",
        ])
        self.tbl_replay.verticalHeader().setVisible(False)
        self.tbl_replay.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        l_diag.addWidget(QLabel("快速 V3 多变体消融回放对比（基于本地 Zstd 压缩数据）："))
        l_diag.addWidget(self.tbl_replay)

        self.lbl_evolution = QLabel("📈 自动迭代审计闭环: 统计中...")
        self.lbl_evolution.setWordWrap(True)
        self.lbl_evolution.setStyleSheet("background:#151d2a; border:1px solid #263242; border-radius:4px; padding:6px; color:#cbd5e1; font-size:8.5pt;")
        l_diag.addWidget(self.lbl_evolution)

        l_diag.addWidget(QLabel("实时运行与压缩回补日志："))
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setStyleSheet("background:#0b0f14; color:#cbd5e1; font-family:Consolas; font-size:8.5pt;")
        l_diag.addWidget(self.txt_log, 1)
        self.tabs.addTab(t_diag, "🔬 V3诊断与快速回放")

        root.addWidget(self.tabs, 1)

    def _on_config_control_changed(self) -> None:
        cfg = self.service.cfg
        from crypto_tide_v3.config import CryptoEngineConfig
        new_cfg = CryptoEngineConfig.from_dict({
            **cfg.to_dict(),
            "auto_trade_enabled": self.chk_auto_trade.isChecked(),
            "keep_running_in_background": self.chk_bg_24x7.isChecked(),
            "follow_power_plan": self.chk_follow_power.isChecked(),
            "strategy_variant": str(self.cmb_variant.currentData() or cfg.strategy_variant),
            "network_mode": str(self.cmb_net.currentData() or cfg.network_mode),
        })
        self.service.update_config(new_cfg, save=True)

    def _open_proxy_settings(self) -> None:
        try:
            from ats.ui.proxy_dialog import ProxySettingsDialog
            dlg = ProxySettingsDialog(parent=self)
            dlg.exec()
        except Exception as exc:
            QMessageBox.warning(self, "代理设置", f"打开代理设置失败: {exc}")

    def _run_replay_async(self) -> None:
        self.btn_replay.setEnabled(False)
        self.btn_replay.setText("⏳ 回放中…")

        def _worker():
            rep = self.service.run_replay_now(days=3)
            self._sig_replay_done.emit(rep)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_replay_finished(self, report: Dict[str, Any]) -> None:
        self.btn_replay.setEnabled(True)
        self.btn_replay.setText("🧪 快速回放")
        self._render_replay_table(report)
        self.tabs.setCurrentIndex(2)

    def _render_replay_table(self, report: Dict[str, Any]) -> None:
        rows = report.get("results") or []
        self.tbl_replay.setRowCount(len(rows))
        for r, item in enumerate(rows):
            var = str(item.get("variant", ""))
            vals = [
                STRATEGY_VARIANT_LABELS.get(var, var),
                str(item.get("closed_trades", 0)),
                f"{float(item.get('win_rate_pct', 0.0)):.1f}%",
                f"{float(item.get('profit_factor', 0.0)):.2f}",
                f"{float(item.get('total_return_pct', 0.0)):+.2f}%",
                f"{float(item.get('avg_pnl_pct', 0.0)):+.2f}%",
                f"{float(item.get('max_drawdown_pct', 0.0)):.2f}%",
            ]
            for c, txt in enumerate(vals):
                it = QTableWidgetItem(txt)
                if c == 4:
                    it.setForeground(_pnl_qcolor(float(item.get("total_return_pct", 0.0))))
                elif c == 5:
                    it.setForeground(_pnl_qcolor(float(item.get("avg_pnl_pct", 0.0))))
                self.tbl_replay.setItem(r, c, it)

    def _append_log_line(self, line: str) -> None:
        if hasattr(self, "txt_log") and self.txt_log is not None:
            self.txt_log.append(line)

    def _row_symbol(self, table: QTableWidget, row: int, col: int = 0) -> str:
        it = table.item(row, col)
        if it is None:
            return ""
        raw = it.data(Qt.ItemDataRole.UserRole)
        if raw:
            return str(raw).strip().upper()
        return str(it.text() or "").replace("📌", "").strip().upper()

    def _on_only_pinned_toggled(self, checked: bool) -> None:
        self._only_pinned = bool(checked)
        self._refresh_ui()

    def _on_reset_pinned_clicked(self) -> None:
        self.service.reset_pinned_symbols()
        self._refresh_ui()

    def _on_radar_header_clicked(self, col: int) -> None:
        if col == self._radar_sort_col:
            self._radar_sort_desc = not self._radar_sort_desc
        else:
            self._radar_sort_col = col
            self._radar_sort_desc = col not in (0, 1, 6)
        order = Qt.SortOrder.DescendingOrder if self._radar_sort_desc else Qt.SortOrder.AscendingOrder
        self.tbl_radar.horizontalHeader().setSortIndicator(self._radar_sort_col, order)
        self._refresh_ui()

    def _on_pos_header_clicked(self, col: int) -> None:
        if col == self._pos_sort_col:
            self._pos_sort_desc = not self._pos_sort_desc
        else:
            self._pos_sort_col = col
            self._pos_sort_desc = col not in (0, 7)
        order = Qt.SortOrder.DescendingOrder if self._pos_sort_desc else Qt.SortOrder.AscendingOrder
        self.tbl_pos.horizontalHeader().setSortIndicator(self._pos_sort_col, order)
        self._refresh_ui()

    def _on_trade_header_clicked(self, col: int) -> None:
        if col == self._trade_sort_col:
            self._trade_sort_desc = not self._trade_sort_desc
        else:
            self._trade_sort_col = col
            self._trade_sort_desc = col not in (1, 2, 3, 7)
        order = Qt.SortOrder.DescendingOrder if self._trade_sort_desc else Qt.SortOrder.AscendingOrder
        self.tbl_trades.horizontalHeader().setSortIndicator(self._trade_sort_col, order)
        self._refresh_ui()

    def _sort_radar_rows(self, rows: List[Dict[str, Any]], pinned_symbols: List[str]) -> List[Dict[str, Any]]:
        pin_order = {str(s).upper(): i for i, s in enumerate(pinned_symbols)}
        filtered = [r for r in rows if (not self._only_pinned) or (str(r.get("symbol", "")).upper() in pin_order)]

        def _col_val(r: Dict[str, Any]) -> Any:
            c = self._radar_sort_col
            if c == 0:
                return str(r.get("symbol", ""))
            if c == 1:
                return str(r.get("name", ""))
            if c == 2:
                return float(r.get("price", 0.0) or 0.0)
            if c == 3:
                return float(r.get("day_pct", 0.0) or 0.0)
            if c == 4:
                return float(r.get("pct_24h", 0.0) or 0.0)
            if c == 5:
                return float(r.get("vwap_bias_pct", 0.0) or 0.0)
            if c == 6:
                return int(r.get("kinetic_state", 0) or 0)
            if c == 7:
                return float(r.get("compact_fs", 0.0) or 0.0)
            if c == 8:
                return float(r.get("horse_race_score", 0.0) or 0.0)
            if c == 9:
                return float(r.get("rank_vb_pct", 0.0) or 0.0)
            if c == 10:
                return float(r.get("water_conc", 0.0) or 0.0)
            if c == 11:
                return (len(r.get("triggered_variants") or []), float(r.get("horse_race_score", 0.0) or 0.0))
            return float(r.get("horse_race_score", 0.0) or 0.0)

        pinned = [r for r in filtered if str(r.get("symbol", "")).upper() in pin_order]
        others = [r for r in filtered if str(r.get("symbol", "")).upper() not in pin_order]
        pinned.sort(key=lambda r: pin_order[str(r.get("symbol", "")).upper()])
        others.sort(key=_col_val, reverse=self._radar_sort_desc)
        return pinned + others

    def _show_radar_context_menu(self, pos) -> None:
        item = self.tbl_radar.itemAt(pos)
        if item is None:
            return
        sym = self._row_symbol(self.tbl_radar, item.row(), 0)
        if not sym:
            return
        is_pinned = sym in set(self.service.cfg.pinned_symbols)
        menu = QMenu(self)
        act_toggle = menu.addAction(f"📌 取消优先关注 ({sym})" if is_pinned else f"📌 优先关注 ({sym})")
        act_top = menu.addAction(f"⬆️ 移至优先关注首位 ({sym})")
        menu.addSeparator()
        act_open = menu.addAction(f"🎯 打开潮汐钟摆 V3 跟单策略视图 ({sym})")
        menu.addSeparator()
        act_reset = menu.addAction("🔄 恢复默认优先关注 (BTC/ETH/SOL/BNB)")

        chosen = menu.exec(self.tbl_radar.viewport().mapToGlobal(pos))
        if chosen == act_toggle:
            self.service.toggle_pinned_symbol(sym, move_top=False)
            self._refresh_ui()
        elif chosen == act_top:
            self.service.toggle_pinned_symbol(sym, move_top=True)
            self._refresh_ui()
        elif chosen == act_open:
            self._open_follow_strategy_view(sym)
        elif chosen == act_reset:
            self.service.reset_pinned_symbols()
            self._refresh_ui()

    def _open_follow_strategy_view(self, symbol: str) -> Optional[CryptoV3FollowStrategyDialog]:
        sym = str(symbol or "").replace("📌", "").strip().upper()
        if not sym:
            return None
        # 按主看板雷达表当前排序传递兄弟币种纯净代码，供跟单视图 ↑↓ 顺滑翻币
        siblings: List[str] = []
        for r in range(self.tbl_radar.rowCount()):
            s = self._row_symbol(self.tbl_radar, r, 0)
            if s:
                siblings.append(s)
        if not siblings:
            siblings = list(self.service.cfg.symbols)

        from PyQt6.sip import isdeleted
        if self._follow_dlg is None or isdeleted(self._follow_dlg):
            self._follow_dlg = CryptoV3FollowStrategyDialog(
                self.service,
                symbol=sym,
                parent=self,
                sibling_symbols=siblings,
            )
            self._follow_dlg.action_executed.connect(self._append_log_line)
        else:
            self._follow_dlg.set_symbol(sym, sibling_symbols=siblings)
        self._follow_dlg.show()
        self._follow_dlg.raise_()
        self._follow_dlg.activateWindow()
        return self._follow_dlg

    def _on_radar_double_clicked(self, row: int, _col: int) -> None:
        sym = self._row_symbol(self.tbl_radar, row, 0)
        if sym:
            self._open_follow_strategy_view(sym)

    def _on_pos_double_clicked(self, row: int, _col: int) -> None:
        sym = self._row_symbol(self.tbl_pos, row, 0)
        if sym:
            self._open_follow_strategy_view(sym)

    def _on_trade_double_clicked(self, row: int, _col: int) -> None:
        sym = self._row_symbol(self.tbl_trades, row, 1)
        if sym:
            self._open_follow_strategy_view(sym)

    def _format_title(self, snap: Dict[str, Any]) -> str:
        fm = snap.get("frame_meta") or {}
        diag = snap.get("diagnostics") or {}
        wave = str(fm.get("wave_label") or "待启动")
        pos_c = int(diag.get("open_positions", 0))
        ret_p = float(diag.get("total_return_pct", 0.0))
        btc = str(snap.get("btc_price_text") or "--")
        return f"🪙 加密V3 | {wave} · 持{pos_c} 净{ret_p:+.2f}% · BTC {btc}"

    def _is_low_power_sleep(self) -> bool:
        if not bool(getattr(self.service.cfg, "follow_power_plan", True)):
            return False
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            return bool(_pmb_is_low())
        except Exception:
            return False

    def _refresh_dock_title_only(self) -> None:
        desired = 180000 if self._is_low_power_sleep() else 5000
        if self._title_timer.interval() != desired:
            self._title_timer.setInterval(desired)
        snap = self.service.get_ui_snapshot()
        self.setWindowTitle(self._format_title(snap))

    def _refresh_ui(self) -> None:
        desired = 60000 if self._is_low_power_sleep() else 2000
        if self._ui_timer.interval() != desired:
            self._ui_timer.setInterval(desired)
        snap = self.service.get_ui_snapshot()
        self.setWindowTitle(self._format_title(snap))

        fm = snap.get("frame_meta") or {}
        diag = snap.get("diagnostics") or {}
        st = snap.get("storage") or {}
        net = snap.get("network") or {}

        self.card_wave["value"].setText(str(fm.get("wave_label", "--")))
        self.card_wave["sub"].setText(
            f"水量 {fm.get('mkt_water_vr', 1.0):.2f}x | 上涨宽度 {fm.get('mkt_up_ratio', 50.0):.1f}% | "
            f"{fm.get('tz_label', '本地')} {fm.get('local_hhmm_str') or fm.get('hhmm_str', '--:--')}"
        )

        ret_pct = float(diag.get("total_return_pct", 0.0) or 0.0)
        acc_col = _COLOR_UP if ret_pct > 0 else (_COLOR_DOWN if ret_pct < 0 else _COLOR_FLAT)
        self.card_account["frame"].setStyleSheet(
            f"QFrame {{ background-color: #151c28; border: 1px solid #263242; border-left: 3px solid {acc_col}; border-radius: 4px; }}"
        )
        self.card_account["value"].setStyleSheet(
            f"color: {acc_col}; font-size: 12pt; font-weight: bold; border: none;"
        )
        self.card_account["value"].setText(f"${diag.get('equity', 0.0):,.2f} ({ret_pct:+.2f}%)")
        self.card_account["sub"].setText(
            f"现金 ${diag.get('cash', 0.0):,.0f} | 持仓 {diag.get('open_positions', 0)} 只 | 手续费 ${diag.get('total_fees', 0.0):.2f}"
        )

        self.card_perf["value"].setText(f"胜率 {diag.get('win_rate_pct', 0.0):.1f}% · PF {diag.get('profit_factor', 0.0):.2f}")
        self.card_perf["sub"].setText(
            f"平仓 {diag.get('closed_trades', 0)} 笔 | 均盈 {diag.get('avg_pnl_pct', 0.0):+.2f}% | 回撤 {diag.get('max_drawdown_pct', 0.0):.2f}%"
        )

        self.card_storage["value"].setText(f"{st.get('codec', 'ctv4+zstd').upper()} {st.get('total_disk_kb', 0.0):.0f}KB ({st.get('last_compression_ratio', 0.0):.1f}x)")
        self.card_storage["sub"].setText(
            f"{net.get('last_source', '--')}/{net.get('last_route', '--')} {net.get('last_latency_ms', 0.0):.0f}ms | {snap.get('status_text', '--')}"
        )

        # 回填日志框（防止错过启动阶段产生的历史日志）
        if hasattr(self, "txt_log") and self.txt_log is not None and not self.txt_log.toPlainText().strip():
            hist_logs = snap.get("logs") or []
            if hist_logs:
                self.txt_log.setPlainText("\n".join(hist_logs))

        # 差量更新雷达表（优先关注置顶 + 纯数值排序）
        pinned_list = list((snap.get("config") or {}).get("pinned_symbols") or self.service.cfg.pinned_symbols)
        pinned_set = set(pinned_list)
        r_rows = self._sort_radar_rows(snap.get("radar_rows") or [], pinned_list)
        pin_bg = QColor("#262114")
        normal_bg = QColor("#18181c")

        if self.tbl_radar.rowCount() != len(r_rows):
            self.tbl_radar.setRowCount(len(r_rows))
        for r, row in enumerate(r_rows):
            sym_clean = str(row.get("symbol", "")).upper()
            is_pin = sym_clean in pinned_set
            sym_disp = f"📌 {sym_clean}" if is_pin else sym_clean
            tr_txt = ",".join(row.get("triggered_variants") or [])
            vals = [
                sym_disp,
                row.get("name", ""),
                row.get("price_text", "--"),
                f"{row.get('day_pct', 0.0):+.2f}%",
                f"{row.get('pct_24h', 0.0):+.2f}%",
                f"{row.get('vwap_bias_pct', 0.0):+.2f}%",
                row.get("kinetic_label", ""),
                f"{row.get('compact_sector', '')} {row.get('compact_fs', 0.0):.0f}",
                f"{row.get('horse_race_score', 0.0):.1f}",
                f"{row.get('rank_vb_pct', 0.0):.1f}%",
                f"{row.get('water_conc', 1.0):.2f}x",
                tr_txt,
            ]
            for c, txt in enumerate(vals):
                it = self.tbl_radar.item(r, c)
                if it is None:
                    it = QTableWidgetItem(txt)
                    self.tbl_radar.setItem(r, c, it)
                elif it.text() != txt:
                    it.setText(txt)
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, sym_clean)
                    it.setForeground(QColor("#ffd700") if is_pin else QColor("#e2e8f0"))
                    f = it.font()
                    f.setBold(is_pin)
                    it.setFont(f)
                elif c in (3, 4, 5):
                    key = "day_pct" if c == 3 else ("pct_24h" if c == 4 else "vwap_bias_pct")
                    v = float(row.get(key, 0.0))
                    it.setForeground(_pnl_qcolor(v))
                elif c == 11 and tr_txt:
                    it.setForeground(QColor("#facc15"))
                else:
                    it.setForeground(QColor("#e2e8f0"))
                it.setBackground(pin_bg if is_pin else normal_bg)

        # 更新持仓表（支持点击列头数值排序）
        pos_rows = list(snap.get("positions") or [])
        pos_key_map = {
            0: lambda p: str(p.get("symbol", "")),
            1: lambda p: float(p.get("qty", 0.0) or 0.0),
            2: lambda p: float(p.get("entry_price", 0.0) or 0.0),
            3: lambda p: float(p.get("last_price", 0.0) or 0.0),
            4: lambda p: float(p.get("unrealized_pnl_pct", 0.0) or 0.0),
            5: lambda p: float(p.get("stop_price", 0.0) or 0.0),
            6: lambda p: float(p.get("tp1_price", 0.0) or 0.0),
            7: lambda p: str(p.get("entry_pattern", "")),
            8: lambda p: 1 if p.get("shield_active") else 0,
        }
        pos_rows.sort(key=pos_key_map.get(self._pos_sort_col, pos_key_map[4]), reverse=self._pos_sort_desc)
        if self.tbl_pos.rowCount() != len(pos_rows):
            self.tbl_pos.setRowCount(len(pos_rows))
        for r, p in enumerate(pos_rows):
            sym_p = str(p.get("symbol", "")).upper()
            vals = [
                sym_p,
                f"{float(p.get('qty', 0.0)):.4f}",
                format_crypto_price(float(p.get("entry_price", 0.0))),
                format_crypto_price(float(p.get("last_price", 0.0))),
                f"{float(p.get('unrealized_pnl_pct', 0.0)):+.2f}%",
                format_crypto_price(float(p.get("stop_price", 0.0))),
                format_crypto_price(float(p.get("tp1_price", 0.0))),
                str(p.get("entry_pattern", "")),
                "🛡️" if p.get("shield_active") else "-",
            ]
            for c, txt in enumerate(vals):
                it = self.tbl_pos.item(r, c)
                if it is None:
                    it = QTableWidgetItem(txt)
                    self.tbl_pos.setItem(r, c, it)
                elif it.text() != txt:
                    it.setText(txt)
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, sym_p)
                if c == 4:
                    pv = float(p.get("unrealized_pnl_pct", 0.0))
                    it.setForeground(_pnl_qcolor(pv))

        # 更新成交表（支持点击列头数值排序）
        tr_rows = list(snap.get("trades") or [])[:80]
        tr_key_map = {
            0: lambda t: int(t.get("ts_sec", 0) or 0),
            1: lambda t: str(t.get("symbol", "")),
            2: lambda t: str(t.get("side", "")),
            3: lambda t: str(t.get("rule_id", "")),
            4: lambda t: float(t.get("price", 0.0) or 0.0),
            5: lambda t: float(t.get("pnl_pct", 0.0) or 0.0),
            6: lambda t: float(t.get("pnl_usd", 0.0) or 0.0),
            7: lambda t: str(t.get("reason", "")),
        }
        tr_rows.sort(key=tr_key_map.get(self._trade_sort_col, tr_key_map[0]), reverse=self._trade_sort_desc)
        show_tr = tr_rows
        if self.tbl_trades.rowCount() != len(show_tr):
            self.tbl_trades.setRowCount(len(show_tr))
        for r, t in enumerate(show_tr):
            sym_t = str(t.get("symbol", "")).upper()
            pnl_s = f"{float(t.get('pnl_pct', 0.0)):+.2f}%" if t.get("side") == "SELL" else "--"
            usd_s = f"{float(t.get('pnl_usd', 0.0)):+.2f}" if t.get("side") == "SELL" else "--"
            vals = [
                str(t.get("time_str", ""))[5:],
                sym_t,
                str(t.get("side", "")),
                str(t.get("rule_id", "")),
                format_crypto_price(float(t.get("price", 0.0))),
                pnl_s,
                usd_s,
                str(t.get("reason", ""))[:60],
            ]
            for c, txt in enumerate(vals):
                it = self.tbl_trades.item(r, c)
                if it is None:
                    it = QTableWidgetItem(txt)
                    self.tbl_trades.setItem(r, c, it)
                elif it.text() != txt:
                    it.setText(txt)
                if c == 1:
                    it.setData(Qt.ItemDataRole.UserRole, sym_t)
                if c == 2:
                    it.setForeground(QColor(_COLOR_UP) if t.get("side") == "BUY" else QColor(_COLOR_DOWN))
                elif c == 5:
                    if t.get("side") == "SELL":
                        it.setForeground(_pnl_qcolor(float(t.get("pnl_pct", 0.0))))
                    else:
                        it.setForeground(QColor(_COLOR_FLAT))
                elif c == 6:
                    if t.get("side") == "SELL":
                        it.setForeground(_pnl_qcolor(float(t.get("pnl_usd", 0.0))))
                    else:
                        it.setForeground(QColor(_COLOR_FLAT))

        rep = snap.get("replay") or {}
        if rep.get("results") and self.tbl_replay.rowCount() == 0:
            self._render_replay_table(rep)

        evo = snap.get("evolution") or {}
        if hasattr(self, "lbl_evolution") and self.lbl_evolution is not None:
            top_g = evo.get("top_near_miss_gates") or []
            gate_s = f" | 高频拦截: {top_g[0]['gate']}({top_g[0]['count']})" if top_g else ""
            sugg = (evo.get("suggestions") or [""])[0]
            self.lbl_evolution.setText(
                f"📈 自动迭代审计闭环: 买入 {evo.get('total_buy_orders', 0)} · 已平 {evo.get('total_closed_waves', 0)} · "
                f"近失 {evo.get('near_miss_count', 0)} · MFE {evo.get('avg_mfe_pct', 0.0):+.2f}% / MAE {evo.get('avg_mae_pct', 0.0):+.2f}%{gate_s}"
                + (f"\n💡 {sugg}" if sugg else "")
            )

    def _restore_geometry(self) -> None:
        self._restoring_layout = True
        try:
            if self._layout_path.is_file():
                d = json.loads(self._layout_path.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    hex_g = d.get("geometry")
                    if isinstance(hex_g, str) and hex_g:
                        self.restoreGeometry(QByteArray.fromHex(hex_g.encode("utf-8")))
                    else:
                        self.resize(1160, 720)
                    saved_top = bool(d.get("stays_on_top", False))
                    if saved_top != self.stays_on_top:
                        self._toggle_stay_on_top()
                    saved_edge = d.get("anchor_edge", None)
                    saved_hidden = bool(d.get("is_hidden_state", False))
                    saved_max = bool(d.get("is_maximized", False))
                    if not self.stays_on_top and not saved_max and saved_edge in ("left", "right", "top", "bottom"):
                        self.anchor_edge = saved_edge
                        self.normal_geometry = QRect(self.geometry())
                        if getattr(self, "_magnetic_dock", None) is not None:
                            prep = getattr(self._magnetic_dock, "prepare_restored_dock", None)
                            if callable(prep):
                                prep(saved_hidden)
                    return
            from ats.ui.styles import load_config_node
            hex_g = load_config_node("crypto_tide_v3_dialog_geometry", None)
            if hex_g:
                self.restoreGeometry(QByteArray.fromHex(hex_g.encode("utf-8")))
                return
        except Exception:
            pass
        finally:
            self._restoring_layout = False
        self.resize(1160, 720)

    def _save_geometry(self) -> None:
        if getattr(self, "_restoring_layout", False):
            return
        try:
            is_max = bool(self.isMaximized() or self.isFullScreen())
            hex_g = self.saveGeometry().toHex().data().decode("utf-8")
            data = {
                "geometry": hex_g,
                "stays_on_top": bool(self.stays_on_top),
                "anchor_edge": None if (self.stays_on_top or is_max) else self.anchor_edge,
                "is_hidden_state": False if (self.stays_on_top or is_max) else bool(self.is_hidden_state),
                "is_maximized": is_max,
                "is_open": bool(self._is_open_state),
            }
            self._layout_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._layout_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(self._layout_path))
        except Exception:
            pass
        try:
            from ats.ui.styles import save_config_node
            hex_g = self.saveGeometry().toHex().data().decode("utf-8")
            save_config_node("crypto_tide_v3_dialog_geometry", hex_g)
        except Exception:
            pass

    def _on_force_exit_clicked(self) -> None:
        self._is_open_state = False
        self._force_exit = True
        self.shutdown_service(preserve_open_state=False)
        self.close()

    def shutdown_service(self, *, preserve_open_state: bool = False) -> None:
        """安全落盘并停止后台 24×7 交易机服务（随 ATS 退出时传 preserve_open_state=True 保留下次自动打开状态）。"""
        if not preserve_open_state:
            self._is_open_state = False
        self._force_exit = True
        self._closed = True
        for tname in ("_ui_timer", "_title_timer", "snap_timer", "hover_timer"):
            t = getattr(self, tname, None)
            if t is not None:
                t.stop()
        self._save_geometry()
        dock = getattr(self, "_magnetic_dock", None)
        if dock is not None:
            try:
                dock.on_window_closed()
            except Exception:
                pass
        try:
            self.service.stop(flush=True, timeout=4.0)
        except Exception:
            pass
        if self._follow_dlg is not None:
            try:
                self._follow_dlg.close()
            except Exception:
                pass

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if not hasattr(self, "snap_timer"):
            return
        if (
            self.is_hidden_state
            or self.isMaximized()
            or self.isFullScreen()
            or self.stays_on_top
            or self._in_snap_action
        ):
            self.snap_timer.stop()
            return
        if self.isVisible():
            self._is_dragging = True
            self.snap_timer.start(350)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if (
            getattr(self, "anchor_edge", None)
            and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen() or self._in_snap_action)
        ):
            self.normal_geometry = self.geometry()

    def changeEvent(self, event) -> None:  # noqa: N802
        try:
            if (
                event is not None
                and event.type() == QEvent.Type.WindowStateChange
                and (self.isMaximized() or self.isFullScreen())
            ):
                if hasattr(self, "snap_timer"):
                    self.snap_timer.stop()
                if hasattr(self, "hover_timer"):
                    self.hover_timer.stop()
                self._in_snap_action = False
                self._is_dragging = False
                self.anchor_edge = None
                self.normal_geometry = None
        except Exception:
            pass
        super().changeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        dock = getattr(self, "_magnetic_dock", None)
        if dock is not None and dock.handle_key_press(event):
            return
        key = event.key()
        if key == Qt.Key.Key_T and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            self._toggle_stay_on_top()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            if self.anchor_edge and not self.is_hidden_state and not self.stays_on_top and dock is not None:
                dock.hide_to_edge()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        was_closed = self._closed
        self._closed = False
        self._closing_with_ats = False
        self._is_open_state = True
        if was_closed and getattr(self, "_magnetic_dock", None):
            try:
                self._magnetic_dock.on_window_reopened()
            except Exception:
                pass
        super().showEvent(event)
        if not self._ui_timer.isActive():
            self._ui_timer.start()
        if not self.is_hidden_state and self.anchor_edge and not self.stays_on_top and not self.hover_timer.isActive():
            self.hover_timer.start()
        elif (
            not self.anchor_edge
            and not self.is_hidden_state
            and not self.stays_on_top
            and not self.isMaximized()
            and not self.isFullScreen()
            and hasattr(self, "snap_timer")
        ):
            self.snap_timer.start(350)
        self._save_geometry()
        self._refresh_ui()

    def hideEvent(self, event) -> None:  # noqa: N802
        # 仅暂停高频表格刷新，绝不停止后台 24×7 交易机；保留 _title_timer 刷新把手摘要
        self._ui_timer.stop()
        if hasattr(self, "snap_timer"):
            self.snap_timer.stop()
        if hasattr(self, "hover_timer"):
            self.hover_timer.stop()
        self._save_geometry()
        try:
            self.service.request_compress()
        except Exception:
            pass
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        closing_with_ats = bool(
            getattr(self, "_closing_with_ats", False)
            or getattr(self.parent_window, "_is_closing", False)
            or getattr(self.parent_window, "_is_exiting", False)
            or os.environ.get("ATS_IS_CLOSING") == "1"
        )
        if closing_with_ats:
            # 随 ATS 退出：保留当前 is_open_state 与磁吸停靠位置，供下次启动自动恢复
            self._save_geometry()
            self.shutdown_service(preserve_open_state=True)
            super().closeEvent(event)
            return

        if not self._force_exit and self.chk_bg_24x7.isChecked() and self._magnetic_dock is not None:
            try:
                self._is_open_state = True
                self.service.request_compress()
                if not self.anchor_edge:
                    self._magnetic_dock.detect_and_snap(force_nearest=True)
                self._magnetic_dock.hide_to_edge()
                self._save_geometry()
                event.ignore()
                return
            except Exception:
                pass

        if self._force_exit:
            self._save_geometry()
            self.shutdown_service(preserve_open_state=False)
        else:
            # 用户主动关闭（未勾选后台 24×7）：置 is_open=False，下次 ATS 启动不再自动打开
            self._is_open_state = False
            self._save_geometry()
            try:
                self.service.flush_now(force=False)
            except Exception:
                pass
        super().closeEvent(event)


def open_crypto_tide_v3_dialog(
    parent_window: Optional[QWidget] = None,
    *,
    cold_start: bool = False,
) -> CryptoTideV3Dialog:
    """单例调起/激活独立 24×7 加密潮汐钟摆 V3 模拟交易看板。"""
    global _dialog_instance
    from PyQt6.sip import isdeleted

    if _dialog_instance is not None and not isdeleted(_dialog_instance):
        if _dialog_instance.isMinimized():
            _dialog_instance.showNormal()
        if not _dialog_instance.service.is_running():
            _dialog_instance._force_exit = False
            _dialog_instance.service.start()
        dock = getattr(_dialog_instance, "_magnetic_dock", None)
        if not cold_start:
            if dock is not None:
                dock.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)
            else:
                _dialog_instance.show()
                _dialog_instance.raise_()
                _dialog_instance.activateWindow()
        elif dock is None or not (
            (hasattr(dock, "is_hidden") and dock.is_hidden())
            or (hasattr(dock, "is_restore_hide_pending") and dock.is_restore_hide_pending())
        ):
            _dialog_instance.show()
        return _dialog_instance

    _dialog_instance = CryptoTideV3Dialog(parent_window=parent_window)
    dock = getattr(_dialog_instance, "_magnetic_dock", None)
    if not cold_start:
        _dialog_instance.show()
        _dialog_instance.raise_()
        _dialog_instance.activateWindow()
    elif dock is None or not (
        (hasattr(dock, "is_hidden") and dock.is_hidden())
        or (hasattr(dock, "is_restore_hide_pending") and dock.is_restore_hide_pending())
    ):
        _dialog_instance.show()
    return _dialog_instance

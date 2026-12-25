# -*- coding: utf-8 -*-
"""
ats/ui/follow_strategy_manager_dialog.py
----------------------------------------
极限性能实盘跟单多日 VWAP 策略检测与信号处理 UI 管理器。

设计要点：
- 独立非模态顶层窗口（super().__init__(None)），支持边缘磁吸 + 置顶快捷键 T + 隐藏/关闭停表零消耗；
- 数据链路彻底绕开全市场 IPC 大宽表延迟：
  后台线程加载 tdd.get_tdx_Exp_day_to_df (两段式) + RAMDisk minute_kline_cache.pkl / sina_MultiIndex_data.h5
  + TDXConnectionPoolFactory 1~5s 批量 Quotes 直连迭代；
- FollowPositionsTableModel(QAbstractTableModel) 差量发射 dataChanged，杜绝全表重建与滚动跳动；
- 内嵌原生 QPainter 双副图 MiniMultiDayVWAPWidget（主图多日分时+VW/3V/5V/20V+支撑阻力+黄圈；副图量能+OBV30/MAOBV30）；
- 绝不自动向券商下单，所有成交均为人工一键确认核销并写入跟单纪律审计日志。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPointF,
    QRect,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ats.execution_follow.contracts import (
    ACT_BUY_TRIGGER,
    ACT_EXIT_ALL,
    ACT_REDUCE_33,
    ACT_REDUCE_50,
    PHASE_EXIT_URGENT,
    PHASE_EXIT_URGENT_RESIDUAL,
    PHASE_REDUCED_1,
    PHASE_T0_LOCKED,
    URG_P0,
    URG_P1,
    FollowPositionState,
    MultiDayVWAPFeatures,
    StrategySignal,
    norm_code6,
)
from ats.execution_follow.feature_engine import IncrementalVWAPFeatureEngine
from ats.execution_follow.position_manager import (
    DisciplineEscalator,
    FollowPositionManager,
)
from ats.execution_follow.ramdisk_tdx_feed import RamdiskTdxDataFeed
from ats.execution_follow.replay_evaluator import run_replay_scorecard
from ats.execution_follow.strategy_base import StrategyRegistry, get_strategy_registry

logger = logging.getLogger("ats.follow_strategy_ui")

_COLS = [
    "策略", "代码", "名称", "总仓/可卖", "成本/现价", "浮盈%",
    "日线定位", "VW/3V/5V/20V", "量·换手·OBV", "仓位阶段",
    "机械指令/建议股数", "防守红线", "拖延代价",
]

_PHASE_LABEL = {
    "WATCHING": "观察池",
    "T0_LOCKED": "🔒T+0锁定",
    "HOLDING": "持有中",
    "REDUCED_1": "已减仓1次",
    "EXIT_URGENT": "🔴急需清仓",
    "EXIT_URGENT_RESIDUAL": "🔴尾仓未清!",
    "CLOSED": "已清仓",
}

_ZONE_LABEL = {
    "LOW_REVERSAL": "🟢低位拐点",
    "MID_TREND": "中继趋势",
    "HIGH_EXHAUSTION": "🟠高位力竭",
    "BEAR_PRESSURE": "🔴空头压制",
    "UNKNOWN": "-",
}


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _layout_config_path() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "ats_test_follow_strategy_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("follow_strategy_ui_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "follow_strategy_ui_layout.json"


# ── 1. 差量表格模型（绝不全表 reset 跳滚动条）──────────────────────────────────
class FollowPositionsTableModel(QAbstractTableModel):
    """基于行级指纹比对的极速差量表格模型。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: List[Dict[str, Any]] = []
        self._codes: List[str] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(_COLS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(_COLS):
                return _COLS[section]
        return None

    def update_rows(self, new_rows: List[Dict[str, Any]]) -> None:
        new_codes = [str(r.get("code", "")) for r in new_rows]
        if new_codes != self._codes:
            self.beginResetModel()
            self._rows = list(new_rows)
            self._codes = new_codes
            self.endResetModel()
            return
        for row_idx, (old_r, new_r) in enumerate(zip(self._rows, new_rows)):
            if old_r != new_r:
                self._rows[row_idx] = new_r
                self.dataChanged.emit(
                    self.index(row_idx, 0),
                    self.index(row_idx, len(_COLS) - 1),
                )

    def get_row(self, row: int) -> Optional[Dict[str, Any]]:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def find_row_by_code(self, code: str) -> int:
        c6 = norm_code6(code)
        try:
            return self._codes.index(c6)
        except ValueError:
            return -1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r = self._rows[index.row()]
        c = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            keys = (
                "strategy_name", "code", "name", "shares_text", "price_text", "pnl_text",
                "daily_text", "vwap_text", "vol_obv_text", "phase_text",
                "action_text", "inval_text", "delay_text",
            )
            return r.get(keys[c], "")

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if c in (1, 3, 4, 5, 11, 12):
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ForegroundRole:
            urg = r.get("urgency", "")
            phase = r.get("phase", "")
            pnl = float(r.get("pnl_pct", 0.0) or 0.0)
            if c == 5:
                return QColor("#ff5252" if pnl > 0 else ("#00e676" if pnl < 0 else "#cbd5e1"))
            if c in (9, 10, 12):
                if phase == PHASE_EXIT_URGENT_RESIDUAL or urg == URG_P0:
                    return QColor("#ff5252")
                if urg == URG_P1:
                    return QColor("#ffd54f")
                if r.get("action") == ACT_BUY_TRIGGER:
                    return QColor("#00e676")
            if c == 8 and r.get("obv_below_maobv"):
                return QColor("#fbbf24")
            return QColor("#e2e8f0")

        if role == Qt.ItemDataRole.BackgroundRole:
            phase = r.get("phase", "")
            if phase == PHASE_EXIT_URGENT_RESIDUAL:
                return QColor("#3f1515")
            if phase == PHASE_EXIT_URGENT:
                return QColor("#2f1616")
            return None

        if role == Qt.ItemDataRole.ToolTipRole:
            return str(r.get("reason_cn", "") or "")
        return None


# ── 2. 原生极速 QPainter 多日分时 VWAP + 量能/OBV(30) 双副图 ───────────────────
class MiniMultiDayVWAPWidget(QWidget):
    """极速原生 QPainter 双副图（< 4ms 重绘，零 matplotlib/pyqtgraph 对象泄漏）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(190)
        self._payload: Dict[str, Any] = {}
        self._cost_price: float = 0.0
        self._inval_price: float = 0.0

    def set_payload(self, payload: Dict[str, Any], *, cost_price: float = 0.0, inval_price: float = 0.0) -> None:
        self._payload = payload or {}
        self._cost_price = float(cost_price or 0.0)
        self._inval_price = float(inval_price or 0.0)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor("#0c1118"))

        prices = self._payload.get("prices") or []
        if len(prices) < 2:
            p.setPen(QColor("#64748b"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "选择持仓/观察股后展示多日 VWAP (VW/3V/5V/20V) 与 OBV(30) 结构图")
            return

        vwaps = self._payload.get("vwaps") or []
        volumes = self._payload.get("volumes") or []
        obvs = self._payload.get("obvs") or []
        maobvs = self._payload.get("maobvs") or []
        dates = self._payload.get("dates") or []
        hhmms = self._payload.get("hhmms") or []

        left_pad, right_pad, top_pad, bot_pad = 8, 56, 20, 8
        plot_w = max(40, w - left_pad - right_pad)
        split_y = int(h * 0.68)
        top_h = max(40, split_y - top_pad - 4)
        bot_top = split_y + 4
        bot_h = max(30, h - bot_top - bot_pad)

        # 计算主图纵轴范围
        y_vals = list(prices) + [v for v in vwaps if v > 0]
        for k in ("v3", "v5", "v10", "v20", "support_today", "resist_today", "reversal_line"):
            fv = float(self._payload.get(k, 0.0) or 0.0)
            if fv > 0:
                y_vals.append(fv)
        if self._cost_price > 0:
            y_vals.append(self._cost_price)
        if self._inval_price > 0:
            y_vals.append(self._inval_price)
        y_min = min(y_vals)
        y_max = max(y_vals)
        if y_max <= y_min:
            y_max = y_min * 1.02 + 0.01
        pad = (y_max - y_min) * 0.08
        y_min -= pad
        y_max += pad

        n = len(prices)
        def _x(i: int) -> float:
            return left_pad + (i / max(1, n - 1)) * plot_w
        def _yt(v: float) -> float:
            return top_pad + (1.0 - (v - y_min) / (y_max - y_min)) * top_h

        # 分日网格分隔线
        p.setPen(QPen(QColor("#1e293b"), 1, Qt.PenStyle.DashLine))
        for i in range(1, len(dates)):
            if dates[i] != dates[i - 1]:
                xi = _x(i)
                p.drawLine(QPointF(xi, top_pad), QPointF(xi, h - bot_pad))
        p.drawLine(QPointF(left_pad, split_y), QPointF(left_pad + plot_w, split_y))

        # 辅助水平线（3V/5V/20V/支撑阻力/成本/红线）
        def _hline(val: float, color: str, style=Qt.PenStyle.SolidLine, label: str = ""):
            if val <= 0 or not (y_min <= val <= y_max):
                return
            yy = _yt(val)
            p.setPen(QPen(QColor(color), 1, style))
            p.drawLine(QPointF(left_pad, yy), QPointF(left_pad + plot_w, yy))
            if label:
                p.drawText(int(left_pad + plot_w + 3), int(yy + 4), f"{label}:{val:.2f}")

        _hline(float(self._payload.get("v3", 0.0) or 0.0), "#c084fc", Qt.PenStyle.SolidLine, "3V")
        _hline(float(self._payload.get("v5", 0.0) or 0.0), "#e2e8f0", Qt.PenStyle.DotLine, "5V")
        _hline(float(self._payload.get("v20", 0.0) or 0.0), "#22c55e", Qt.PenStyle.DotLine, "20V")
        _hline(float(self._payload.get("support_today", 0.0) or 0.0), "#38bdf8", Qt.PenStyle.DashLine, "支")
        _hline(float(self._payload.get("resist_today", 0.0) or 0.0), "#f97316", Qt.PenStyle.DashLine, "阻")
        _hline(self._cost_price, "#facc15", Qt.PenStyle.DashLine, "成")
        _hline(self._inval_price, "#ef4444", Qt.PenStyle.DashDotLine, "红")

        # VWAP 橙线
        if len(vwaps) == n:
            p.setPen(QPen(QColor("#f59e0b"), 1.3))
            for i in range(1, n):
                if vwaps[i - 1] > 0 and vwaps[i] > 0 and (len(dates) != n or dates[i] == dates[i - 1]):
                    p.drawLine(QPointF(_x(i - 1), _yt(vwaps[i - 1])), QPointF(_x(i), _yt(vwaps[i])))

        # 分时价格白线
        p.setPen(QPen(QColor("#f8fafc"), 1.4))
        for i in range(1, n):
            p.drawLine(QPointF(_x(i - 1), _yt(prices[i - 1])), QPointF(_x(i), _yt(prices[i])))

        # 黄圈反抽受阻标记
        rejects = self._payload.get("reject_markers") or []
        if rejects and hhmms:
            p.setPen(QPen(QColor("#facc15"), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            for hm, px, _vr in rejects:
                idx = -1
                for j in range(len(hhmms) - 1, -1, -1):
                    if hhmms[j] == hm:
                        idx = j
                        break
                if idx >= 0 and y_min <= px <= y_max:
                    p.drawEllipse(QPointF(_x(idx), _yt(px)), 5.0, 5.0)

        # 副图：量能柱 + OBV(30) / MAOBV(30)
        if volumes:
            vmax = max(volumes) if max(volumes) > 0 else 1.0
            bw = max(1.0, plot_w / max(1, n) * 0.7)
            for i, v in enumerate(volumes):
                up = (i == 0) or (prices[i] >= prices[i - 1])
                bar_h = (v / vmax) * (bot_h * 0.55)
                p.fillRect(
                    int(_x(i) - bw / 2),
                    int(bot_top + bot_h - bar_h),
                    max(1, int(bw)),
                    max(1, int(bar_h)),
                    QColor("#7f1d1d" if up else "#14532d"),
                )

        if len(obvs) == n:
            ob_all = list(obvs) + list(maobvs[:n])
            omin, omax = min(ob_all), max(ob_all)
            if omax <= omin:
                omax = omin + 1.0
            def _yb(val: float) -> float:
                return bot_top + (1.0 - (val - omin) / (omax - omin)) * bot_h
            p.setPen(QPen(QColor("#f8fafc"), 1.2))
            for i in range(1, n):
                p.drawLine(QPointF(_x(i - 1), _yb(obvs[i - 1])), QPointF(_x(i), _yb(obvs[i])))
            if len(maobvs) == n:
                p.setPen(QPen(QColor("#facc15"), 1.1))
                for i in range(1, n):
                    p.drawLine(QPointF(_x(i - 1), _yb(maobvs[i - 1])), QPointF(_x(i), _yb(maobvs[i])))

        # 顶部角标
        code = self._payload.get("code", "")
        name = self._payload.get("name", "")
        turn = float(self._payload.get("turnover_pct", 0.0) or 0.0)
        vt = float(self._payload.get("virtual_turnover_ratio", 1.0) or 1.0)
        tds = int(self._payload.get("td_sell", 0) or 0)
        tdb = int(self._payload.get("td_buy", 0) or 0)
        rc = int(self._payload.get("vwap_reject_count", 0) or 0)
        lhc = int(self._payload.get("lower_high_count", 0) or 0)
        badge = f"{code} {name}  |  换手:{turn:.2f}% ({vt:.2f}x)  受阻:{rc}次  高点下移:{lhc}  TD买:{tdb} 卖:{tds}"
        p.setPen(QColor("#cbd5e1"))
        p.setFont(QFont("Microsoft YaHei", 8))
        p.drawText(left_pad + 4, 14, badge)


# ── 3. 策略参数热调对话框 ─────────────────────────────────────────────────────
class FollowStrategyParamDialog(QDialog):
    """根据 StrategyRegistry.param_metadata() 自动生成可视化热调表单。"""

    def __init__(self, registry: StrategyRegistry, strategy_id: str, parent=None):
        super().__init__(parent)
        self._registry = registry
        self._strategy = registry.get(strategy_id)
        self._widgets: Dict[str, Any] = {}
        self.setWindowTitle(f"⚙️ 策略参数热调 - {self._strategy.display_name} (v{self._strategy.version})")
        self.resize(480, 460)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        for meta in self._strategy.param_metadata():
            key = meta["key"]
            val = self._strategy.params.get(key)
            ptype = meta.get("type", "float")
            if ptype == "choice":
                w = QComboBox()
                w.addItems(list(meta.get("choices", [])))
                w.setCurrentText(str(val))
            elif ptype == "int":
                w = QSpinBox()
                w.setRange(int(meta.get("min", 0)), int(meta.get("max", 9999)))
                w.setValue(int(val or 0))
            elif ptype == "bool":
                w = QCheckBox()
                w.setChecked(bool(val))
            else:
                w = QDoubleSpinBox()
                w.setDecimals(2)
                w.setRange(float(meta.get("min", -999.0)), float(meta.get("max", 999.0)))
                w.setSingleStep(float(meta.get("step", 0.1)))
                w.setValue(float(val or 0.0))
            w.setToolTip(str(meta.get("help", "")))
            self._widgets[key] = (ptype, w)
            form.addRow(meta.get("label", key), w)
        lay.addLayout(form)

        self.ed_note = QLineEdit()
        self.ed_note.setPlaceholderText("调参备注（写入 changelog 便于回溯对比）")
        lay.addWidget(self.ed_note)

        btns = QHBoxLayout()
        btns.addStretch()
        b_ok = QPushButton("💾 保存并热生效")
        b_cancel = QPushButton("取消")
        b_ok.clicked.connect(self._save)
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_ok)
        btns.addWidget(b_cancel)
        lay.addLayout(btns)

    def _save(self) -> None:
        new_p: Dict[str, Any] = {}
        for k, (ptype, w) in self._widgets.items():
            if ptype == "choice":
                new_p[k] = w.currentText()
            elif ptype == "int":
                new_p[k] = w.value()
            elif ptype == "bool":
                new_p[k] = w.isChecked()
            else:
                new_p[k] = w.value()
        self._registry.update_strategy_params(
            self._strategy.strategy_id,
            new_p,
            note=self.ed_note.text().strip() or "UI热调参数",
            persist=True,
        )
        self.accept()


# ── 4. 主管理器窗口 ───────────────────────────────────────────────────────────
class FollowStrategyManagerDialog(QWidget):
    """独立轻量顶层实盘跟单策略管理器（支持磁吸、置顶、隐藏停表、零主线程 IO）。"""

    code_selected = pyqtSignal(str, str)
    open_sbc_requested = pyqtSignal(str, str)
    _sig_cycle_ready = pyqtSignal(dict)
    _sig_replay_ready = pyqtSignal(dict)

    def __init__(
        self,
        parent=None,
        *,
        feed: Optional[RamdiskTdxDataFeed] = None,
        pos_manager: Optional[FollowPositionManager] = None,
        registry: Optional[StrategyRegistry] = None,
        feature_engine: Optional[IncrementalVWAPFeatureEngine] = None,
        auto_start_timer: bool = True,
        layout_config_path: Optional[str | Path] = None,
    ):
        super().__init__(None)
        self._py_parent = parent
        self.setObjectName("FollowStrategyManagerDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle("⚡ 实盘跟单策略管理器 (RAMDisk+TDD+TDX直连 · 只读机械执行)")
        self.resize(1360, 760)
        self.setMinimumSize(640, 380)

        self._feed = feed or RamdiskTdxDataFeed()
        self._pos_mgr = pos_manager or FollowPositionManager()
        self._registry = registry or get_strategy_registry()
        self._engine = feature_engine or IncrementalVWAPFeatureEngine()
        self._escalator = DisciplineEscalator(90)
        self._layout_path = Path(layout_config_path) if layout_config_path else _layout_config_path()

        self._closed = False
        self._cycle_running = False
        self._replay_running = False
        self._seeded_codes: set[str] = set()
        self._selected_code: str = ""
        self._last_rows: List[Dict[str, Any]] = []
        self._last_signals: Dict[str, StrategySignal] = {}
        self._poll_sec: int = 2

        # 磁吸标准属性
        self.anchor_edge: Optional[str] = None
        self.is_hidden_state: bool = False
        self.normal_geometry: Optional[QRect] = None
        self.stays_on_top: bool = False
        self.hover_ticks: int = 0
        self.leave_ticks: int = 0
        self._is_dragging: bool = False
        self._in_snap_action: bool = False
        self.anim_group = None

        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )

        self._sig_cycle_ready.connect(self._apply_cycle_payload)
        self._sig_replay_ready.connect(self._apply_replay_summary)

        self._build_ui()
        self._restore_layout()
        try:
            from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
            self._magnetic_dock = bind_qt_magnetic_dock(
                self, title="跟单策略", accent_color="#00e676",
                margin=35, allow_bottom=True, min_width=640, min_height=380,
                on_state_saved=self._save_layout,
            )
        except Exception:
            self._magnetic_dock = None

        self._timer = QTimer(self)
        self._timer.setInterval(self._poll_sec * 1000)
        self._timer.timeout.connect(self.refresh_async)
        if auto_start_timer:
            self._timer.start()
            QTimer.singleShot(80, self.refresh_async)

    def _build_ui(self) -> None:
        self.setStyleSheet("""
            QWidget#FollowStrategyManagerDialog { background-color: #0d121a; color: #e2e8f0; }
            QTableView, QTableWidget { background-color: #111827; color: #e2e8f0; gridline-color: #1f2937; selection-background-color: #1e3a5f; font-size: 9pt; }
            QHeaderView::section { background-color: #1a2332; color: #94a3b8; border: 1px solid #263242; padding: 3px; font-size: 8.5pt; }
            QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 4px; padding: 4px 8px; font-size: 8.5pt; }
            QPushButton:hover { background-color: #334155; }
            QComboBox, QSpinBox { background-color: #131a24; color: #e2e8f0; border: 1px solid #334155; border-radius: 3px; padding: 2px 4px; }
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # 顶栏状态与工具按钮
        top = QHBoxLayout()
        self.lbl_status = QLabel("⚡ 就绪 | 仅跟踪持仓与自选池，零主线程IO")
        self.lbl_status.setStyleSheet("color: #ffd54f; font-weight: bold; font-size: 9.5pt;")
        top.addWidget(self.lbl_status, 1)

        self.btn_import = QPushButton("📂 导入TDX成交")
        self.btn_paste = QPushButton("📋 粘贴TDX")
        self.btn_add = QPushButton("➕ 登记持仓/观察")
        self.btn_mode = QPushButton("🌅 尾盘模式")
        self.btn_params = QPushButton("⚙️ 参数热调")
        self.btn_replay = QPushButton("📊 历史回放")
        self.chk_show_obs = QCheckBox("小仓观察(<=100)")
        self.chk_show_obs.setChecked(True)
        self.chk_on_top = QCheckBox("📌置顶")
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(1, 10)
        self.spin_interval.setValue(self._poll_sec)
        self.spin_interval.setSuffix("s")
        self.spin_interval.setToolTip("TDX 直连轮询间隔 (秒)")

        self.btn_import.clicked.connect(self._on_import_tdx_file)
        self.btn_paste.clicked.connect(self._on_paste_tdx)
        self.btn_add.clicked.connect(self._on_add_position)
        self.btn_mode.clicked.connect(self._on_toggle_entry_mode)
        self.btn_params.clicked.connect(self._on_open_params)
        self.btn_replay.clicked.connect(self._on_run_replay)
        self.chk_show_obs.toggled.connect(lambda _v: self.refresh_async())
        self.chk_on_top.toggled.connect(self._on_toggle_top)
        self.spin_interval.valueChanged.connect(self._on_interval_changed)

        for w in (
            self.btn_import, self.btn_paste, self.btn_add, self.btn_mode,
            self.btn_params, self.btn_replay, self.spin_interval,
            self.chk_show_obs, self.chk_on_top,
        ):
            top.addWidget(w)
        root.addLayout(top)

        # 主分割器
        split = QSplitter(Qt.Orientation.Vertical)

        # 上区：差量 QTableView + 快捷执行栏
        up_w = QWidget()
        ul = QVBoxLayout(up_w)
        ul.setContentsMargins(0, 0, 0, 0)
        self.model = FollowPositionsTableModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.clicked.connect(self._on_row_clicked)
        self.table.doubleClicked.connect(self._on_row_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        ul.addWidget(self.table, 1)

        act_bar = QHBoxLayout()
        self.btn_ack = QPushButton("✅ 按建议确认执行")
        self.btn_ack_custom = QPushButton("✏️ 自定义部分成交")
        self.btn_snooze = QPushButton("🔕 暂缓复鸣5分钟")
        self.btn_refresh = QPushButton("🔄 立即刷新")
        self.btn_ack.clicked.connect(self._on_confirm_suggested)
        self.btn_ack_custom.clicked.connect(self._on_confirm_custom)
        self.btn_snooze.clicked.connect(self._on_snooze_selected)
        self.btn_refresh.clicked.connect(self.refresh_async)
        for b in (self.btn_ack, self.btn_ack_custom, self.btn_snooze, self.btn_refresh):
            act_bar.addWidget(b)
        act_bar.addStretch()
        self.lbl_perf = QLabel("单帧耗时: - ms")
        self.lbl_perf.setStyleSheet("color: #64748b; font-size: 8.5pt;")
        act_bar.addWidget(self.lbl_perf)
        ul.addLayout(act_bar)
        split.addWidget(up_w)

        # 下区：双 Tab（微缩双副图 + 回放诊断）
        self.tabs = QTabWidget()
        self.mini_chart = MiniMultiDayVWAPWidget()
        self.tabs.addTab(self.mini_chart, "📈 多日 VWAP (VW/3V/5V/20V) + OBV(30) 结构微缩图")

        rep_w = QWidget()
        rl = QVBoxLayout(rep_w)
        self.lbl_replay_summary = QLabel("点击右上角【📊 历史回放】对最近 TDX 历史成交执行严格因果回放评分卡")
        self.lbl_replay_summary.setStyleSheet("color: #cbd5e1; font-size: 9pt;")
        rl.addWidget(self.lbl_replay_summary)
        self.tbl_replay = QTableWidget(0, 8)
        self.tbl_replay.setHorizontalHeaderLabels(["代码", "名称", "买入日", "实盘盈亏", "策略首报", "首报规则", "策略盈亏", "净改善"])
        self.tbl_replay.horizontalHeader().setStretchLastSection(True)
        rl.addWidget(self.tbl_replay, 1)
        self.tabs.addTab(rep_w, "📊 历史成交回放诊断与迭代评分卡")

        split.addWidget(self.tabs)
        split.setSizes([430, 250])
        root.addWidget(split, 1)

    # ── 后台轮询周期 ──────────────────────────────────────────────────────────
    def refresh_async(self) -> None:
        if self._closed or self._cycle_running:
            return
        self._cycle_running = True
        threading.Thread(target=self._run_cycle_worker, name="FollowStrategyPoll", daemon=True).start()

    def _run_cycle_worker(self) -> None:
        try:
            positions = self._pos_mgr.list_positions(
                include_closed=False,
                include_observers=self.chk_show_obs.isChecked(),
            )
            codes = [p.code for p in positions]
            if not codes:
                self._sig_cycle_ready.emit({"rows": [], "perf": self._engine.get_latency_stats(), "alerts": []})
                return

            # Stage 1 & 多日分时缓存懒加载
            for c in codes:
                d_ctx = self._feed.load_daily_context(c, full=False)
                self._engine.set_daily_context(c, d_ctx)
                self._feed.schedule_full_daily_enrich(c, on_done=lambda ctx, _c=c: self._engine.set_daily_context(_c, ctx))
                if c not in self._seeded_codes:
                    bars = self._feed.load_multiday_bars(c, max_days=5)
                    today_bars = self._feed.fetch_today_minute_bars(c)
                    if today_bars:
                        today_d = today_bars[-1].date
                        bars = [b for b in bars if b.date != today_d] + today_bars
                    if bars:
                        self._engine.seed_multiday_bars(c, bars)
                    self._seeded_codes.add(c)

            # L3: TDX 批量直连 Quotes
            quotes = self._feed.fetch_batch_quotes(codes)
            now_ts = time.time()
            rows: List[Dict[str, Any]] = []
            alerts: List[Tuple[FollowPositionState, StrategySignal]] = []
            total_delay_cost = 0.0
            p0_cnt = 0
            p1_cnt = 0
            buy_cnt = 0

            for pos in positions:
                q = quotes.get(pos.code) or {"code": pos.code, "name": pos.name, "price": 0.0}
                feat = self._engine.update_quote(q, now_ts=now_ts)
                strat = self._registry.get_for_code(pos.code)
                if pos.current_shares > 0:
                    sig = strat.evaluate_position(pos, feat, now_ts)
                    pos = self._pos_mgr.update_signal_state(pos.code, sig, current_price=feat.price, now_ts=now_ts)
                else:
                    sig = strat.evaluate_entry(feat, now_ts)

                delay_sec, delay_yuan, delay_pct = self._pos_mgr.compute_delay_cost(pos, feat.price, now_ts=now_ts)
                if delay_yuan < 0:
                    total_delay_cost += delay_yuan
                if sig.urgency == URG_P0 and sig.is_sell_action:
                    p0_cnt += 1
                elif sig.urgency == URG_P1 and sig.is_sell_action:
                    p1_cnt += 1
                elif sig.action == ACT_BUY_TRIGGER:
                    buy_cnt += 1

                if self._escalator.should_alert(pos, sig, now_ts=now_ts):
                    self._pos_mgr.mark_alerted(pos.code, now_ts=now_ts)
                    alerts.append((pos, sig))

                pnl_pct = ((feat.price / pos.cost_price - 1.0) * 100.0) if (pos.cost_price > 0 and feat.price > 0) else 0.0
                daily = feat.daily
                z_lbl = _ZONE_LABEL.get(daily.daily_zone if daily else "UNKNOWN", "-")
                td_txt = f" 卖{daily.td_sell}" if (daily and daily.td_sell >= 5) else (f" 买{daily.td_buy}" if (daily and daily.td_buy >= 5) else "")
                vwap_txt = (
                    f"{feat.vw_today:.2f}/{feat.v3:.2f}/{feat.v5:.2f}/{feat.v20:.2f}"
                    if feat.is_valid
                    else "-"
                )
                obv_tag = "OBV弱" if feat.obv_below_maobv else "OBV强"
                if feat.obv_top_divergence:
                    obv_tag = "OBV顶背离"
                vol_obv_txt = f"{feat.turnover_pct:.1f}%({feat.virtual_turnover_ratio:.1f}x) {obv_tag}"
                if feat.vwap_reject_count > 0:
                    vol_obv_txt += f" 阻×{feat.vwap_reject_count}"

                act_txt = f"{sig.rule_tag}"
                if sig.suggested_shares > 0:
                    act_txt += f" {sig.suggested_shares}股"
                delay_txt = (
                    f"{int(delay_sec//60):02d}:{int(delay_sec%60):02d} {delay_yuan:+,.0f}({delay_pct:+.2f}%)"
                    if pos.pending_action and delay_sec > 0
                    else "-"
                )

                rows.append({
                    "code": pos.code,
                    "name": feat.name or pos.name or pos.code,
                    "strategy_id": strat.strategy_id,
                    "strategy_name": strat.display_name[:8],
                    "shares_text": f"{pos.current_shares}/{pos.sellable_shares}",
                    "price_text": f"{pos.cost_price:.2f}/{feat.price:.2f}" if feat.price > 0 else f"{pos.cost_price:.2f}/-",
                    "pnl_pct": round(pnl_pct, 2),
                    "pnl_text": f"{pnl_pct:+.2f}%" if (pos.cost_price > 0 and feat.price > 0) else "-",
                    "daily_text": z_lbl + td_txt,
                    "vwap_text": vwap_txt,
                    "vol_obv_text": vol_obv_txt,
                    "obv_below_maobv": feat.obv_below_maobv,
                    "phase": pos.phase,
                    "phase_text": _PHASE_LABEL.get(pos.phase, pos.phase),
                    "action": sig.action,
                    "urgency": sig.urgency,
                    "action_text": act_txt,
                    "inval_text": f"{sig.invalidation_price:.2f}" if sig.invalidation_price > 0 else "-",
                    "delay_text": delay_txt,
                    "reason_cn": sig.reason_cn,
                    "cost_price": pos.cost_price,
                    "inval_price": sig.invalidation_price,
                    "current_price": feat.price,
                    "suggested_shares": sig.suggested_shares,
                    "rule_id": sig.rule_id,
                })

            self._sig_cycle_ready.emit({
                "rows": rows,
                "perf": self._engine.get_latency_stats(),
                "p0": p0_cnt, "p1": p1_cnt, "buy": buy_cnt,
                "total_delay_cost": round(total_delay_cost, 1),
                "alerts": alerts,
                "tdx_err": self._feed.last_tdx_error,
            })
        except Exception as exc:
            logger.debug("[FollowStrategyManagerDialog] 轮询异常: %s", exc)
        finally:
            self._cycle_running = False

    def _apply_cycle_payload(self, payload: Dict[str, Any]) -> None:
        if self._closed:
            return
        rows = payload.get("rows") or []
        self._last_rows = rows
        self.model.update_rows(rows)

        perf = payload.get("perf") or {}
        err = payload.get("tdx_err") or ""
        p0 = int(payload.get("p0", 0) or 0)
        p1 = int(payload.get("p1", 0) or 0)
        buy = int(payload.get("buy", 0) or 0)
        dcost = float(payload.get("total_delay_cost", 0.0) or 0.0)
        self.lbl_status.setText(
            f"⚡ 监控 {len(rows)} 只 | 🔴清仓:{p0}  🟡减仓:{p1}  🟢出手:{buy}  "
            f"| 拖延代价:{dcost:+,.0f}元" + (f"  | ⚠TDX:{err[:24]}" if err else "")
        )
        self.lbl_perf.setText(
            f"单帧耗时: p50={perf.get('p50_ms', 0):.2f}ms p95={perf.get('p95_ms', 0):.2f}ms max={perf.get('max_ms', 0):.2f}ms"
        )

        # 刷新当前选中微缩图
        if not self._selected_code and rows:
            self._selected_code = rows[0]["code"]
        if self._selected_code:
            self._update_mini_chart(self._selected_code)

        # 语音/弹窗复鸣（测试环境自动静音）
        alerts = payload.get("alerts") or []
        if alerts and not _is_pytest():
            self._dispatch_alerts(alerts)

    def _dispatch_alerts(self, alerts: List[Tuple[FollowPositionState, StrategySignal]]) -> None:
        try:
            from ats.alert_notifier import AlertNotifier
            notifier = AlertNotifier.get_instance()
            for pos, sig in alerts[:2]:
                src = "跟单清仓预警" if sig.urgency == URG_P0 else "跟单策略执行"
                msg = f"{sig.rule_tag} {sig.suggested_shares}股 | {sig.reason_cn}"
                notifier.notify_trading_signal(
                    code=pos.code, name=pos.name, action=sig.rule_tag,
                    price=sig.trigger_price, reason=msg, source=src, parent=self,
                )
        except Exception as exc:
            logger.debug("[FollowStrategyManagerDialog] 播报通知异常: %s", exc)

    def _update_mini_chart(self, code: str) -> None:
        pl = self._engine.get_mini_chart_payload(code)
        row = next((r for r in self._last_rows if r["code"] == norm_code6(code)), None)
        cost = float(row.get("cost_price", 0.0) or 0.0) if row else 0.0
        inval = float(row.get("inval_price", 0.0) or 0.0) if row else 0.0
        self.mini_chart.set_payload(pl, cost_price=cost, inval_price=inval)

    def focus_code(self, code: str) -> None:
        c6 = norm_code6(code)
        r = self.model.find_row_by_code(c6)
        if r >= 0:
            self.table.selectRow(r)
            self._selected_code = c6
            self._update_mini_chart(c6)

    # ── 交互动作 ──────────────────────────────────────────────────────────────
    def _selected_row_dict(self) -> Optional[Dict[str, Any]]:
        idxs = self.table.selectionModel().selectedRows()
        if not idxs:
            return None
        return self.model.get_row(idxs[0].row())

    def _on_row_clicked(self, idx: QModelIndex) -> None:
        row = self.model.get_row(idx.row())
        if not row:
            return
        self._selected_code = row["code"]
        self._update_mini_chart(row["code"])
        self.code_selected.emit(row["code"], row["name"])

    def _on_row_double_clicked(self, idx: QModelIndex) -> None:
        row = self.model.get_row(idx.row())
        if row:
            self.open_sbc_requested.emit(row["code"], row["name"])

    def _on_context_menu(self, pos) -> None:
        row = self._selected_row_dict()
        if not row:
            return
        menu = QMenu(self)
        a_ack = menu.addAction("✅ 按建议确认执行")
        a_custom = menu.addAction("✏️ 自定义部分成交")
        a_snooze = menu.addAction("🔕 暂缓复鸣 5 分钟")
        a_sbc = menu.addAction("📈 打开 SBC 分时图")
        a_del = menu.addAction("🗑 移除跟踪")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen == a_ack:
            self._on_confirm_suggested()
        elif chosen == a_custom:
            self._on_confirm_custom()
        elif chosen == a_snooze:
            self._on_snooze_selected()
        elif chosen == a_sbc:
            self.open_sbc_requested.emit(row["code"], row["name"])
        elif chosen == a_del:
            self._pos_mgr.remove_position(row["code"])
            self.refresh_async()

    def _on_confirm_suggested(self) -> None:
        row = self._selected_row_dict()
        if not row:
            return
        qty = int(row.get("suggested_shares", 0) or 0)
        if qty <= 0:
            QMessageBox.information(self, "提示", "当前标的暂无待执行卖出指令。")
            return
        self._pos_mgr.confirm_execution(
            row["code"],
            sold_shares=qty,
            exec_price=float(row.get("current_price", 0.0) or row.get("cost_price", 0.0)),
            action=str(row.get("action", "")),
            rule_id=str(row.get("rule_id", "")),
        )
        self.refresh_async()

    def _on_confirm_custom(self) -> None:
        row = self._selected_row_dict()
        if not row:
            return
        qty, ok = QInputDialog.getInt(self, "自定义部分成交", f"{row['code']} {row['name']} 实际卖出股数:", int(row.get("suggested_shares", 100) or 100), 1, 10_000_000, 100)
        if not ok:
            return
        px, ok2 = QInputDialog.getDouble(self, "成交价格", "实际成交价:", float(row.get("current_price", 0.0) or row.get("cost_price", 10.0)), 0.01, 100000.0, 3)
        if not ok2:
            return
        self._pos_mgr.confirm_execution(
            row["code"], sold_shares=qty, exec_price=px,
            action=str(row.get("action", "")), rule_id=str(row.get("rule_id", "")),
        )
        self.refresh_async()

    def _on_snooze_selected(self) -> None:
        row = self._selected_row_dict()
        if row:
            self._pos_mgr.snooze(row["code"], 300)
            self.lbl_status.setText(f"🔕 已暂缓 {row['code']} {row['name']} 复鸣 5 分钟")

    def _on_import_tdx_file(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(self, "选择 TDX 历史成交/持仓文件", "", "Text/CSV (*.txt *.csv *.tsv);;All (*.*)")
        if not fp:
            return
        cnt = self._pos_mgr.import_from_tdx_file(fp)
        self._seeded_codes.clear()
        QMessageBox.information(self, "导入完成", f"已导入/更新 {cnt} 只标的（仅只读解析，绝不自动下单）。")
        self.refresh_async()

    def _on_paste_tdx(self) -> None:
        txt = QApplication.clipboard().text()
        if not txt:
            return
        cnt = self._pos_mgr.import_from_tdx_text(txt)
        self._seeded_codes.clear()
        self.lbl_status.setText(f"📋 已从剪贴板导入 {cnt} 只标的")
        self.refresh_async()

    def _on_add_position(self) -> None:
        code, ok = QInputDialog.getText(self, "登记持仓/观察", "输入 6 位股票代码:")
        if not ok or not norm_code6(code):
            return
        c6 = norm_code6(code)
        shares, ok2 = QInputDialog.getInt(self, "持仓股数", "输入股数 (0 表示仅加入买点观察池):", 0, 0, 10_000_000, 100)
        if not ok2:
            return
        cost = 0.0
        bdate = ""
        if shares > 0:
            cost, ok3 = QInputDialog.getDouble(self, "成本价", "买入成本价:", 10.0, 0.01, 100000.0, 3)
            if not ok3:
                return
            bdate = datetime.datetime.now().strftime("%Y-%m-%d")
        self._pos_mgr.upsert_position(code=c6, shares=shares, cost_price=cost, buy_date=bdate)
        self._seeded_codes.discard(c6)
        self.refresh_async()

    def _on_toggle_entry_mode(self) -> None:
        strat = self._registry.get("vwap_multiday_structure")
        cur = str(strat.params.get("entry_mode", "tail_priority"))
        nxt = "all_day" if cur == "tail_priority" else "tail_priority"
        self._registry.update_strategy_params(strat.strategy_id, {"entry_mode": nxt}, note="切换买入时段模式")
        self.btn_mode.setText("🌅 尾盘模式" if nxt == "tail_priority" else "⏱ 全天模式")
        self.refresh_async()

    def _on_open_params(self) -> None:
        dlg = FollowStrategyParamDialog(self._registry, "vwap_multiday_structure", self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh_async()

    def _on_interval_changed(self, sec: int) -> None:
        self._poll_sec = int(sec)
        self._timer.setInterval(self._poll_sec * 1000)

    def _on_toggle_top(self, checked: bool) -> None:
        self.stays_on_top = bool(checked)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self.stays_on_top)
        self.show()

    # ── 回放诊断 ──────────────────────────────────────────────────────────────
    def _on_run_replay(self) -> None:
        if self._replay_running:
            return
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择历史成交查询文本执行回放",
            str(Path(os.path.expanduser("~")) / "Documents"),
            "Text/CSV (*.txt *.csv *.tsv);;All (*.*)",
        )
        if not fp:
            return
        self._replay_running = True
        self.lbl_replay_summary.setText("⏳ 正在基于 RAMDisk + tdd 执行严格因果回放...")
        self.tabs.setCurrentIndex(1)

        def _work() -> None:
            try:
                strat = self._registry.get("vwap_multiday_structure")
                res = run_replay_scorecard(fp, feed=self._feed, strategy=strat)
                self._sig_replay_ready.emit(res)
            except Exception as exc:
                self._sig_replay_ready.emit({"error": str(exc)})
            finally:
                self._replay_running = False

        threading.Thread(target=_work, name="FollowReplayWorker", daemon=True).start()

    def _apply_replay_summary(self, res: Dict[str, Any]) -> None:
        if res.get("error"):
            self.lbl_replay_summary.setText(f"❌ 回放失败: {res['error']}")
            return
        self.lbl_replay_summary.setText(
            f"覆盖 {res.get('covered_trips', 0)}/{res.get('total_trips', 0)} 笔 | "
            f"实盘:{res.get('actual_pnl_total', 0):+,.0f}元 | "
            f"策略:{res.get('strat_pnl_total', 0):+,.0f}元 | "
            f"净改善:{res.get('delta_pnl_total', 0):+,.0f}元 | 报告: {os.path.basename(res.get('md_path', ''))}"
        )
        rows = [r for r in (res.get("results") or []) if not str(r.get("note", "")).startswith("无买后分钟缓存")]
        self.tbl_replay.setRowCount(len(rows))
        for i, r in enumerate(rows):
            vals = [
                r["code"], r["name"], r["buy_date"],
                f"{r['actual_pnl']:+,.0f} ({r['actual_pnl_pct']:+.1f}%)",
                r["strat_first_signal_dt"] or "-",
                r["strat_first_signal_rule"] or "-",
                f"{r['strat_pnl']:+,.0f} ({r['strat_pnl_pct']:+.1f}%)",
                f"{r['delta_pnl']:+,.0f}",
            ]
            for j, v in enumerate(vals):
                self.tbl_replay.setItem(i, j, QTableWidgetItem(str(v)))

    # ── 布局持久化与生命周期 ──────────────────────────────────────────────────
    def _save_layout(self) -> None:
        try:
            g = self.normalGeometry() if self.isMaximized() else self.geometry()
            data = {"x": g.x(), "y": g.y(), "w": g.width(), "h": g.height(), "poll_sec": self._poll_sec}
            self._layout_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._layout_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(self._layout_path))
        except Exception:
            pass

    def _restore_layout(self) -> None:
        if not self._layout_path.is_file():
            return
        try:
            d = json.loads(self._layout_path.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("w", 0) >= 500 and d.get("h", 0) >= 320:
                self.resize(int(d["w"]), int(d["h"]))
                self.move(int(d.get("x", 100)), int(d.get("y", 100)))
            ps = int(d.get("poll_sec", self._poll_sec) or self._poll_sec)
            if 1 <= ps <= 10:
                self._poll_sec = ps
                self.spin_interval.setValue(ps)
        except Exception:
            pass

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._closed and not _is_pytest():
            self._timer.start()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        self._timer.stop()
        self._save_layout()
        self._feed.close()
        super().closeEvent(event)

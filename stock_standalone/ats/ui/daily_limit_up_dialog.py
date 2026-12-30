# -*- coding: utf-8 -*-
"""
ats/ui/daily_limit_up_dialog.py — ATS 每日涨停分析与多日强势股天梯看板 (Daily Limit-Up & Momentum Leaderboard)
特点：
1. 【市场核心涨停 KPI 实时大盘看板】：
   - 顶部实时统计当日涨停家数、连板家数、炸板家数、封板率、最高连板高度、平均封流比与封单总额；
2. 【全维封单比与量能比数据呈现】：
   - 买一封单额 (万元/亿元)、封流比 (封单占流通盘比例 %)、封成比 (封单占当日成交量比 %)、买盘压强与封板质量评分；
   - 真实流通换手率 (%)、量比与成交额 (亿元)；
3. 【多日强势股与连板天梯快速切换】：
   - 支持 今日涨停 / 3日强势 / 5日强势 / 10日强势 / 连板天梯 / 历史日期回溯等不同视角的极速切换；
   - 自动统计 N 日 M 板 (如 5日3板、10日6板)、区间累计涨幅与强势梯队；
4. 【跟随 ATS 的 dff 等策略特征与 ats_col 动态自定义列】：
   - 完整继承 ATS 核心指标：dff, dff2, dff3, rank, perc3d, 大盘偏离, 大盘共振；
   - 动态提取与渲染 cct.ats_col 自定义指标列，并支持列宽自适应记忆与数值排序；
5. 【全端联动与极速磁吸】：
   - 具备磁吸边沿吸附、自动贴边隐藏、窗口置顶、平滑动画与位置记忆；
   - 单击联动通达信/同花顺及可视化器，双击调起 SBC 日内分时走势图。
"""

import os
import json
import time
import math
import datetime
import threading
from typing import Optional, List, Dict, Any, Tuple

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QLabel, QHBoxLayout, QDialog, QTableWidget, 
    QTableWidgetItem, QHeaderView, QAbstractItemView, QCheckBox, 
    QPushButton, QFrame, QMenu, QApplication, QComboBox, QLineEdit, 
    QFileDialog, QMessageBox
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer, QRect, QPropertyAnimation, QEasingCurve, QParallelAnimationGroup, QPoint, QByteArray
from PyQt6.QtGui import QBrush, QColor, QFont, QAction
import pandas as pd

from tk_gui_modules.window_mixin import WindowMixin
from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
from tk_gui_modules.qt_table_utils import NumericTableWidgetItem
from logger_utils import LoggerFactory
from ats.ui.styles import (
    COLOR_UP, COLOR_DOWN, COLOR_INFO, COLOR_ACCENT, COLOR_WARN, 
    auto_fit_columns_once, setup_header_persistence, save_config_node, save_config_nodes, load_config_node,
    apply_dark_theme, ColorPreservingItemDelegate, bind_top_shortcut, set_seamless_stay_on_top,
    parse_bool_config, TOOLTIP_STYLE, apply_dark_tooltip_palette
)
from ats.ui.favorite_panel import get_ats_extra_cols
from ats.limit_up_engine import LimitUpEngine, get_ats_custom_extra_cols, extract_turnover_rate
from JohnsonUtil import commonTips as cct
from tk_gui_modules.window_opacity import set_window_opacity_safe

logger = LoggerFactory.getLogger(__name__)
_CONFIG_FILE_LOCK = threading.RLock()

# 梯队权威排序权重映射（数值越大强度越高）
# 同一个梯队标签内用二级字符串排序，确保同类聚合 (same-category grouping)
TIER_WEIGHTS: dict = {
    # ── 最强梯队：空间高度龙 ──
    "空间高度龙": 100, "👑 空间高度龙": 100, "【👑 空间高度龙】": 100,
    # ── 👑 顶级擒龙：竞价破顶与破红线高开高走 (易点天下/四方精创模式) ──
    "竞价破顶": 98, "👑 竞价破顶": 98, "👑 竞价破前高红线": 98, "【👑 竞价破顶】": 98,
    "破红线主升": 96, "👑 破红线主升": 96, "破红线高开高走": 96, "👑 破红线高开高走": 96,
    # ── 强势连板 ──
    "连板接力": 90, "连板梯队": 90, "🚀 连板接力梯队": 90, "【🚀 连板接力梯队】": 90,
    "强势连板": 90, "涨停接力": 90,
    # ── 首板强势 ──
    "首板": 80, "换手首板": 80, "强势换手首板": 80, "🔥 强势换手首板": 80, "【🔥 强势换手首板】": 80,
    "强势首板": 80, "爆量首板": 80, "高换手首板": 80,
    # ── 强势拉升 / 脉冲 ──
    "强势拉升": 75, "🔥 强势拉升": 75, "拉升": 75, "强势冲高": 75,
    # ── 强势反包 ──
    "强势反包": 70, "反包板": 70, "💥 强势反包": 70, "【💥 强势反包】": 70,
    "冰点强反包": 70, "反包涨停": 70, "缩量反包": 70, "强反包": 70,
    # ── 弱转强 ──
    "弱转强": 65, "⚡ 弱转强抢筹": 65, "【⚡ 弱转强抢筹】": 65,
    "弱转强抢筹": 65, "弱转强爆量": 65,
    # ── 稳健中军 ──
    "稳健中军": 60, "🛡️ 稳健中军": 60, "【🛡️ 稳健中军】": 60, "中军": 60,
    # ── 低开高走系列 ──
    "低开高走": 50, "低开放量": 50, "低开急拉": 50,
    "低开强拉": 48, "低开缩量": 45, "低开": 45,
    # ── 平开系列 ──
    "平开脉冲": 40, "平开急速点火": 42, "平开高走": 40, "平开放量": 40,
    "平开急拉": 38, "平开强拉": 38, "平开缩量": 35, "平开": 35,
    "平开震荡": 32, "点火": 40,
    # ── 步步高升 ──
    "步步高升": 36, "阶梯上攻": 36, "逐步抬升": 36,
    # ── 高开系列 ──
    "高开蓄势": 30, "💎 高开蓄势": 30, "高开放量": 30, "高开冲板": 30,
    "高开回踩": 28, "高开缩量": 25, "高开震荡": 22, "高开": 25,
    # ── 冲板未封 ──
    "大阳冲板未封": 20, "冲板未封": 20, "⚡ 大阳冲板未封": 20, "【⚡ 大阳冲板未封】": 20,
    "大阳线": 18, "放量冲板": 18,
    # ── 冰点反身 ──
    "冰点反身": 15, "极弱反弹": 12, "反身性": 15,
    # ── 炸板 ──
    "炸板未回封": 8, "炸板": 8, "💔 炸板未回封": 8, "【💔 炸板未回封】": 8,
    "炸板回封": 5,
    # ── 弱势 ──
    "高开低走": 4, "高开后低走": 4,
    "震荡整理": 3, "横盘整理": 3,
}

# 梯队权重查找（子串匹配，返回最高权重）
def _get_tier_weight(tag: str) -> int:
    """查找梯队标签对应的强度权重，支持精确匹配优先、子串模糊匹配兜底"""
    if not tag or tag in ("--", "-", "None"):
        return 0
    # 精确匹配
    if tag in TIER_WEIGHTS:
        return TIER_WEIGHTS[tag]
    # 子串匹配：取命中的最高权重
    best = 0
    for k, w in TIER_WEIGHTS.items():
        if k in tag and w > best:
            best = w
    return best


def compute_ladder_quality_sort_score(r: Dict[str, Any]) -> float:
    """
    计算天梯形态与质量的绝对量化排序得分 (对齐龙头突击排序分级功能与竞价破顶擒龙模型)：
    1. 梯队 1：👑双加速 + 👑破红线/竞价破顶 (基准 100,000分，顶配主升破阻力)；
    2. 梯队 2：👑双加速 (基准 90,000分，开盘即最低+跳空缺口双重极速)；
    3. 梯队 3：🚀缺口加速/⚡光脚加速 + 👑破红线/竞价破顶 (基准 80,000分，跳空破红线如易点天下/四方精创)；
    4. 梯队 4：👑破红线高开高走 / 👑竞价破顶 (基准 70,000分，常规跨越阻力红线起爆)；
    5. 梯队 5：🚀缺口加速 (基准 60,000分)；
    6. 梯队 6：⚡光脚加速 (基准 50,000分)；
    7. 梯队 7：常规形态 (基准 30,000分)；
    8. 梯队 8：⚠️炸板分歧/尾盘偷袭 (基准 5,000分)；
    同梯队内部微观决胜：
    - 动能评分加成 (score * 10.0，0~1000分)
    - 20cm带头大哥涨幅动能 (gain_bonus，0~100分，20cm胜过10cm)
    - 连板阶梯高度加成 (cb * 20.0，0~100分)
    - 开盘下影微小度 (low_diff_bonus，0~50分，下影越小越强)
    """
    if not r:
        return 0.0
    desc = str(r.get("pattern_desc", ""))
    accel = str(r.get("accel_tag", ""))
    tier = str(r.get("tier_tag", ""))

    is_dual = bool(r.get("is_dual_accel") or ("双加速" in desc) or ("双加速" in accel))
    is_gap = bool(r.get("is_gap_accel") or ("缺口加速" in desc) or ("缺口加速" in accel))
    is_open_low = bool(r.get("is_open_low_accel") or ("光脚加速" in desc) or ("光脚加速" in accel))
    is_break_red = bool(r.get("is_bidding_break_red") or r.get("is_break_red_run") or r.get("is_break_red") or
                        ("破红线" in desc) or ("竞价破顶" in desc) or ("破红线" in accel) or ("竞价破顶" in accel) or ("破红线" in tier) or ("竞价破顶" in tier))
    is_broken = bool(r.get("is_broken") or ("炸板" in desc) or ("炸板" in tier))

    score = _safe_float(r.get("momentum_score", r.get("seal_quality_score", 0.0)))
    if score <= 0.0 and desc:
        import re
        m = re.search(r'\((\d+)\s*分?\)', desc)
        if m:
            try:
                score = float(m.group(1))
            except Exception:
                pass

    diff_pct = _safe_float(r.get("low_diff_pct", 999.0), 999.0)
    low_diff_bonus = max(0.0, 50.0 - min(50.0, diff_pct * 100.0)) # 0 ~ 50分
    pct = _safe_float(r.get("pct", 0.0))
    gain_bonus = min(20.0, max(0.0, pct)) * 5.0 # 0 ~ 100分 (20cm带头大哥赋能)
    cb = _safe_int(r.get("consecutive_boards", r.get("max_consecutive", 0)))
    cb_bonus = min(100.0, cb * 20.0) # 连板加成

    # 刚性形态梯队基准分 (确保分层绝对单调递减，同层内用 score + 微观特征决胜，绝不越层)
    if is_broken:
        base = 5000.0
    elif is_dual and is_break_red:
        base = 100000.0
    elif is_dual:
        base = 90000.0
    elif (is_gap or is_open_low) and is_break_red:
        base = 80000.0
    elif is_break_red:
        base = 70000.0
    elif is_gap:
        base = 60000.0
    elif is_open_low:
        base = 50000.0
    else:
        base = 30000.0

    total = base + score * 10.0 + gain_bonus + cb_bonus + low_diff_bonus
    return round(total, 3)



class SortKeyStr:
    """支持元组多级排序中字符串自定义升降序比较的键包装类"""
    __slots__ = ('s', 'is_desc')
    def __init__(self, s: str, is_desc: bool):
        self.s = str(s or "")
        self.is_desc = is_desc
    def __lt__(self, other):
        if isinstance(other, SortKeyStr):
            return self.s > other.s if self.is_desc else self.s < other.s
        return NotImplemented
    def __le__(self, other):
        if isinstance(other, SortKeyStr):
            return self.s >= other.s if self.is_desc else self.s <= other.s
        return NotImplemented
    def __gt__(self, other):
        if isinstance(other, SortKeyStr):
            return self.s < other.s if self.is_desc else self.s > other.s
        return NotImplemented
    def __ge__(self, other):
        if isinstance(other, SortKeyStr):
            return self.s <= other.s if self.is_desc else self.s >= other.s
        return NotImplemented
    def __eq__(self, other):
        if isinstance(other, SortKeyStr):
            return self.s == other.s
        return NotImplemented


def _safe_float(val: Any, default: float = 0.0) -> float:
    """健壮的浮点数安全转换函数，杜绝 '-', '--', 'None', NaN, Inf 抛出异常"""
    if val is None or val == "" or val == "-" or val == "--" or val == "null" or val == "None":
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    """安全转换为 int"""
    if val is None or val == "" or val == "-" or val == "--" or val == "null" or val == "None":
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return int(f)
    except (TypeError, ValueError):
        return default


def get_limit_up_table_headers(extra_cols=None) -> Tuple[List[str], List[str]]:
    """生成每日涨停与强势股天梯看板的标准表头字段与动态自定义列列表"""
    if extra_cols is None:
        extra_cols = get_ats_custom_extra_cols()
    try:
        col_map = getattr(cct, 'vis_column_map', {}) or {}
    except Exception:
        col_map = {}

    base_headers = [
        "代码", "名称", "现价", "涨幅%", "连板数", "梯队分类", "形态与质量",
        "封单额(万)", "封流比%", "封成比%", "换手%", "量比", "成交额(亿)", 
        "距今%", "DFF", "Rank", "DFF2", "DFF3", "大盘偏离", "共振状态"
    ]
    extra_headers = [col_map.get(c, c) for c in extra_cols]
    tail_headers = ["所属板块"]
    full_headers = base_headers + extra_headers + tail_headers
    return full_headers, extra_cols


class DailyLimitUpDialog(QWidget, WindowMixin):
    """
    每日涨停分析与多日强势股天梯看板独立窗口
    支持磁吸边沿吸附、自动贴边隐藏、独立窗口模式、多日时序分析与全端联动。
    """
    code_clicked = pyqtSignal(str, str) # 单击联动 (code, name)
    code_double_clicked = pyqtSignal(str, str) # 双击查看详情 (code, name)
    scan_done_signal = pyqtSignal(list, bool, str) # 后台扫描完成跨线程信号 (records, is_trade_day, today_str)
    scan_failed_signal = pyqtSignal(str, int)
    mode_scan_done_signal = pyqtSignal(object)
    since_pct_done_signal = pyqtSignal() # 距今涨幅后台拉取完成跨线程信号

    def __init__(self, parent=None, restore_state=None):
        super().__init__(None) # 必须为 None，确保是系统级独立窗口，不依附于主窗口层级
        self._py_parent = parent
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("🔥 每日涨停分析与强势股天梯 (Limit-Up & Multi-Day Momentum)")
        self.resize(1280, 720)
        self.setMinimumWidth(360)
        self.setMinimumHeight(240)
        apply_dark_theme(self)
        apply_dark_tooltip_palette(self)

        # ⚡ 跨线程信号绑定（保障后台扫描结果 100% 安全切回 Qt 主线程渲染）
        self.scan_done_signal.connect(self._on_scan_done)
        self.scan_failed_signal.connect(self._on_today_scan_failed)
        self.mode_scan_done_signal.connect(self._on_mode_scan_done)
        self.since_pct_done_signal.connect(self._refresh_since_pct_columns)


        self.engine = LimitUpEngine.get_instance()
        self.current_df: Optional[pd.DataFrame] = None
        self.current_records: List[Dict[str, Any]] = []
        self.current_mode: str = "TODAY"  # "TODAY", "3D", "5D", "10D", "LADDER", "HISTORY"
        self.selected_history_date: Optional[str] = None
        self.last_sh_pct: float = 0.0
        self.is_narrow_mode: bool = False
        self._last_wide_width: int = 1280
        # 极窄模式下保留的精选核心列索引：代码(0), 名称(1), 现价(2), 涨幅%(3), 连板数(4), 梯队(5), 形态与质量(6), 封单额(7), 封流比(8), 换手(10), DFF(14), Rank(15)
        self._narrow_cols_to_keep = {0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 14, 15}
        self._latest_price_cache: Dict[str, Tuple[float, float]] = {}

        # 重点关注管理器与多级排序状态 (对齐赛马面板)
        try:
            from global_favorites import GlobalFavoriteManager
            self.fav_manager = GlobalFavoriteManager()
        except Exception:
            self.fav_manager = None

        self.sort_level1_col: Optional[int] = None
        self.sort_level1_asc: bool = False
        self.sort_level2_col: Optional[int] = None
        self.sort_level2_asc: bool = False
        self.sort_level3_col: Optional[int] = None
        self.sort_level3_asc: bool = False
        self._sort_col: Optional[int] = 3
        self._sort_order: Qt.SortOrder = Qt.SortOrder.DescendingOrder

        # 内存列宽与多级排序字典 Cache (零 I/O 延迟，用户手动调整微调时防抖落盘)
        self._column_widths_cache: Dict[str, List[int]] = {}
        self._sort_states_cache: Dict[str, Dict[str, Any]] = {}
        self._is_programmatic_resize: bool = False
        self._col_save_debounce_timer = QTimer(self)
        self._col_save_debounce_timer.setInterval(500)
        self._col_save_debounce_timer.setSingleShot(True)
        self._col_save_debounce_timer.timeout.connect(self._save_current_column_widths)

        self.btn_autofit: Optional[QPushButton] = None
        self.btn_narrow_mode: Optional[QPushButton] = None

        # 🎯 策略过滤持久化开关 (专属独立持久化，默认关闭)
        saved_filter = load_config_node("daily_limitup_filter_enabled", False)
        self.filter_enabled = parse_bool_config(saved_filter, default=False)

        # 空间龙头当前标的
        self.current_top_leader_code: str = ""
        self.current_top_leader_name: str = ""

        # 顶部 KPI 卡片交互点选过滤状态集合 ("ZT", "LADDER", "BROKEN") 与时间片记忆恢复
        self.active_kpi_filters: Set[str] = set()
        self._saved_time_slice_before_kpi: Optional[str] = None

        # 键盘上下键与单元格平滑防抖联动
        self._pending_linkage_row: int = -1
        self._last_emitted_code: str = ""
        self._last_linked_code: Optional[str] = None
        self._last_linked_date: Optional[str] = None
        self._last_linked_time: float = 0.0
        self._is_populating: bool = False
        self._linkage_timer = QTimer(self)
        self._linkage_timer.setInterval(60)
        self._linkage_timer.setSingleShot(True)
        self._linkage_timer.timeout.connect(self._fire_linkage_debounced)

        # 实时数据推送节流定时器 (1500ms 智能合并，杜绝无谓重复计算与主线程卡顿)
        self._pending_df: Optional[pd.DataFrame] = None
        self._pending_sh_pct: float = 0.0
        self._last_refresh_time: float = 0.0
        self._last_disk_save_time: float = 0.0
        self._refresh_throttle_timer = QTimer(self)
        self._refresh_throttle_timer.setInterval(1500)
        self._refresh_throttle_timer.setSingleShot(True)
        self._refresh_throttle_timer.timeout.connect(self._on_throttle_refresh)

        # 0. Magnetic snap setup (必须在 restore_state 前初始化)
        self.anchor_edge = None
        self.is_hidden_state = False
        self.normal_geometry = None
        self.hover_ticks = 0
        self.leave_ticks = 0
        self._in_snap_action = False
        self.anim_group = None
        self._is_dragging = False
        self._last_show_time = 0.0
        self._has_hovered_since_show = False
        self._is_auto_popping = False

        # 悬停与离开监控定时器 (默认保持停止，仅在贴边或隐藏感应态激活，0 额外开销)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._check_hover)

        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(400)
        self.snap_timer.timeout.connect(self._detect_and_snap)

        from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title="今日涨停",
            accent_color="#ef4444",
            margin=35,
            allow_bottom=True,
            min_width=360,
            min_height=240,
            on_after_show=lambda _was_hidden: self.ensure_rendered(),
        )

        # 1. 独立窗口模式与置顶配置 (默认不置顶，完全独立窗口)
        self.stays_on_top = self._load_stays_on_top()
        flags = Qt.WindowType.Window | Qt.WindowType.WindowMinimizeButtonHint | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowCloseButtonHint
        if self.stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

        self._init_ui()

        # 2. 恢复几何布局与磁吸状态
        if restore_state:
            self._apply_restore_state(restore_state)
        else:
            self._load_saved_geometry()

        # 3. 首次加载与恢复模式完整状态
        self._switch_mode(self.current_mode)
        if self.is_narrow_mode:
            self._apply_narrow_mode_layout()

        # 4. 实盘时钟周期巡检定时器 (每 5 秒巡检一次时钟跨越，自动平滑切片)
        self._last_time_slice_cache = ""
        self._clock_tick_timer = QTimer(self)
        self._clock_tick_timer.setInterval(5000)
        self._clock_tick_timer.timeout.connect(self._on_clock_tick)
        self._clock_tick_timer.start()
        self._update_time_label()

    def _on_clock_tick(self):
        """实盘时钟巡检：若处于【自动实盘跟随】且跨越了时间窗口，自动无缝平滑切片"""
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms, get_power_mode as _pmb_mode
            pmode = _pmb_mode()
            desired_ms = 5000 if pmode == "trading" else (30000 if pmode == "standby" else 120000)
            if self._clock_tick_timer.interval() != desired_ms:
                self._clock_tick_timer.setInterval(desired_ms)
            if pmode == "deep_low_power":
                return
        except Exception:
            pass
        raw_slice = self.combo_time_slice.currentText() if hasattr(self, "combo_time_slice") else ""
        if "自动实盘跟随" in raw_slice:
            from ats.limit_up_engine import get_live_time_slice_name
            live_slice = get_live_time_slice_name()
            if live_slice != getattr(self, "_last_time_slice_cache", ""):
                self._last_time_slice_cache = live_slice
                self._apply_filter()
                return
        self._update_time_label()

    def _load_stays_on_top(self) -> bool:
        try:
            if os.path.exists(WINDOW_CONFIG_FILE):
                with _CONFIG_FILE_LOCK:
                    with open(WINDOW_CONFIG_FILE, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        return data.get("daily_limit_up_dialog", {}).get("stays_on_top", False)
        except Exception:
            pass
        return False

    def _flush_all_caches_to_disk(self, is_open: Optional[bool] = None):
        """【统一持久化】将内存 Cache 中的所有模式列宽、多级排序状态与窗口布局一次性安全原子落盘至 window_config.json"""
        try:
            current_mode = getattr(self, "current_mode", "TODAY")
            curr_header_key = self._get_current_header_config_key(current_mode)
            curr_sort_key = self._get_current_sort_config_key(current_mode)

            if hasattr(self, "table") and self.table:
                # 仅当 cache 中尚未收录且非极窄/非程序临时排版时做初次底板填充，绝不覆盖已有自定义列宽
                if curr_header_key not in self._column_widths_cache and not getattr(self, 'is_narrow_mode', False) and not getattr(self, '_is_programmatic_resize', False):
                    col_count = self.table.columnCount()
                    curr_w = [self.table.columnWidth(i) for i in range(col_count)]
                    if sum(curr_w) >= 100:
                        self._column_widths_cache[curr_header_key] = curr_w

            nodes_to_save = {}

            # 1. 统一落盘所有模式的列宽
            for k, w_list in self._column_widths_cache.items():
                if w_list and len(w_list) > 0 and sum(w_list) >= 100:
                    nodes_to_save[f"{k}_widths"] = w_list

            # 2. 统一落盘所有模式的多级排序状态
            for sk, s_dict in self._sort_states_cache.items():
                if s_dict:
                    nodes_to_save[sk] = s_dict

            # 3. 当前模式排序状态
            nodes_to_save[curr_sort_key] = {
                'sortby_col': self._sort_col,
                'sortby_col_ascend': (self._sort_order == Qt.SortOrder.AscendingOrder),
                'sort_level1_col': self.sort_level1_col,
                'sort_level1_asc': self.sort_level1_asc,
                'sort_level2_col': self.sort_level2_col,
                'sort_level2_asc': self.sort_level2_asc,
                'sort_level3_col': self.sort_level3_col,
                'sort_level3_asc': self.sort_level3_asc,
            }

            # 4. 窗口几何布局与置顶配置
            geom = self.normal_geometry if (self.is_hidden_state and self.normal_geometry) else self.geometry()
            node = load_config_node("daily_limit_up_dialog") or {}
            node.update({
                "x": geom.x(),
                "y": geom.y(),
                "width": geom.width(),
                "height": geom.height(),
                "anchor_edge": None if self.stays_on_top else self.anchor_edge,
                "is_hidden": False if self.stays_on_top else self.is_hidden_state,
                "stays_on_top": self.stays_on_top,
                "current_mode": current_mode,
                "is_narrow_mode": self.is_narrow_mode,
                "last_wide_width": self._last_wide_width
            })
            saved_w = self._column_widths_cache.get(curr_header_key)
            if saved_w and len(saved_w) > 0 and sum(saved_w) >= 100:
                node["column_widths"] = list(saved_w)
            elif hasattr(self, 'table') and self.table and not getattr(self, 'is_narrow_mode', False):
                node["column_widths"] = [self.table.columnWidth(i) for i in range(self.table.columnCount())]
            if is_open is not None:
                node["is_open"] = is_open

            nodes_to_save["daily_limit_up_dialog"] = node

            # 统一原子写入 window_config.json
            save_config_nodes(nodes_to_save)
            logger.debug(f"[DailyLimitUpDialog] Unified flush {len(nodes_to_save)} config nodes to disk successfully.")
        except Exception as e:
            logger.debug(f"Unified flush failed: {e}")

    def _save_current_column_widths(self):
        """持久化保存当前所有可见/隐藏列的精确列宽"""
        self._flush_all_caches_to_disk()

    def _save_window_states(self, is_open: Optional[bool] = None):
        self._flush_all_caches_to_disk(is_open=is_open)

    def _apply_restore_state(self, state: Dict[str, Any]):
        try:
            x = state.get("x")
            y = state.get("y")
            w = state.get("width", 1280)
            h = state.get("height", 720)
            self._last_wide_width = state.get("last_wide_width", 1280)

            rx = int(x) if x is not None else 100
            ry = int(y) if y is not None else 100
            rw = max(350, int(w))
            rh = max(250, int(h))

            from gui_utils import clamp_window_to_screens
            rx, ry = clamp_window_to_screens(rx, ry, rw, rh)
            # 在 Qt 逻辑坐标系下校验屏幕边界，杜绝高分屏 DPI 缩放下窗口越界或消失
            from PyQt6.QtCore import QPoint
            _scr = QApplication.screenAt(QPoint(rx, ry)) or QApplication.primaryScreen()
            if _scr:
                _s_geo = _scr.availableGeometry()
                rx = max(_s_geo.left(), min(rx, _s_geo.right() - rw))
                ry = max(_s_geo.top(), min(ry, _s_geo.bottom() - rh))
            self.normal_geometry = QRect(rx, ry, rw, rh)

            self.stays_on_top = state.get("stays_on_top", False)
            if self.chk_ontop:
                self.chk_ontop.setChecked(self.stays_on_top)

            if self.stays_on_top:
                self.anchor_edge = None
                self.is_hidden_state = False
                self.setGeometry(rx, ry, rw, rh)
                set_window_opacity_safe(self, 1.0)
            else:
                self.anchor_edge = state.get("anchor_edge")
                self.setGeometry(rx, ry, rw, rh)
                set_window_opacity_safe(self, 1.0)
                is_hidden = state.get("is_hidden", state.get("is_hidden_state", False))
                self._magnetic_dock.prepare_restored_dock(is_hidden)
                if not is_hidden and self.anchor_edge in ("top", "bottom", "left", "right"):
                    if hasattr(self, 'hover_timer') and self.hover_timer and not self.hover_timer.isActive():
                        self.hover_timer.start()

            self.current_mode = state.get("current_mode", "TODAY")
            self.is_narrow_mode = state.get("is_narrow_mode", False)
            if getattr(self, "btn_narrow_mode", None):
                self.btn_narrow_mode.setChecked(self.is_narrow_mode)
        except Exception as e:
            logger.debug(f"恢复每日涨停看板状态异常: {e}")

    def _load_saved_geometry(self):
        try:
            data = load_config_node("daily_limit_up_dialog") or {}
            if data:
                self._apply_restore_state(data)
        except Exception as e:
            logger.debug(f"加载每日涨停看板窗口几何配置异常: {e}")

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(6)

        # ── 1. 顶部 KPI 卡片摘要栏 (情绪与防猎状态，支持点击快速分拣) ──
        kpi_layout = QHBoxLayout()
        kpi_layout.setSpacing(8)

        self.btn_kpi_zt = QPushButton("🔴 涨停: 0 家")
        self.btn_kpi_zt.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_kpi_zt.setToolTip("点击快速过滤：仅看涨停标的 (再次点击取消，支持多选组合)")
        self.btn_kpi_zt.setStyleSheet("background-color: #241414; color: #ff4444; border: 1px solid #552222; border-radius: 4px; padding: 4px 8px; font-weight: bold;")
        self.btn_kpi_zt.clicked.connect(lambda: self._toggle_kpi_filter("ZT"))
        kpi_layout.addWidget(self.btn_kpi_zt)
        self.lbl_kpi_zt = self.btn_kpi_zt  # 兼容属性引用

        self.btn_kpi_ladder = QPushButton("👑 连板: 0 家")
        self.btn_kpi_ladder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_kpi_ladder.setToolTip("点击快速过滤：仅看连板(>=2板)梯队标的 (再次点击取消，支持多选组合)")
        self.btn_kpi_ladder.setStyleSheet("background-color: #242014; color: #ffd700; border: 1px solid #554422; border-radius: 4px; padding: 4px 8px; font-weight: bold;")
        self.btn_kpi_ladder.clicked.connect(lambda: self._toggle_kpi_filter("LADDER"))
        kpi_layout.addWidget(self.btn_kpi_ladder)
        self.lbl_kpi_ladder = self.btn_kpi_ladder  # 兼容属性引用

        self.btn_kpi_broken = QPushButton("💥 炸板: 0 家")
        self.btn_kpi_broken.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_kpi_broken.setToolTip("点击快速过滤：仅看今日炸板未回封标的 (再次点击取消，支持多选组合)")
        self.btn_kpi_broken.setStyleSheet("background-color: #241a14; color: #ff9900; border: 1px solid #553322; border-radius: 4px; padding: 4px 8px; font-weight: bold;")
        self.btn_kpi_broken.clicked.connect(lambda: self._toggle_kpi_filter("BROKEN"))
        kpi_layout.addWidget(self.btn_kpi_broken)
        self.lbl_kpi_broken = self.btn_kpi_broken  # 兼容属性引用

        self.lbl_kpi_seal = QLabel("💰 封单比: 0.00%")
        self.lbl_kpi_seal.setStyleSheet("background-color: #14241e; color: #00ff88; border: 1px solid #225533; border-radius: 4px; padding: 4px 8px; font-weight: bold;")
        kpi_layout.addWidget(self.lbl_kpi_seal)

        # 保持属性兼容，总计信息统一呈现于窗口顶层标题栏中 (对齐涨跌分布个股明细标题规范)
        self.btn_kpi_total = QPushButton("📋 总计: 0 家")
        self.lbl_kpi_total = self.btn_kpi_total

        # 模式与时间片切换栏 (支持自动持久化记忆最后使用的类型，如全天全时段)
        self.combo_time_slice = QComboBox()
        self.combo_time_slice.addItems([
            "⚡ 自动实盘跟随",
            "⏱️ 全天全时段",
            "🌅 集合竞价 (09:15-09:25)",
            "🚀 早盘进攻 (09:30-10:00)",
            "☕ 盘中定型 (10:00-11:30)",
            "🎯 午盘接力 (13:00-14:30)",
            "🏁 尾盘回封 (14:30-15:00)"
        ])
        saved_slice = load_config_node("daily_limitup_time_slice", "")
        if saved_slice:
            idx = self.combo_time_slice.findText(str(saved_slice))
            if idx >= 0:
                self.combo_time_slice.setCurrentIndex(idx)
            else:
                for i in range(self.combo_time_slice.count()):
                    txt = self.combo_time_slice.itemText(i)
                    if str(saved_slice) in txt or txt in str(saved_slice):
                        self.combo_time_slice.setCurrentIndex(i)
                        break

        self.combo_time_slice.setStyleSheet("""
            QComboBox {
                background-color: #1a1a24;
                color: #ffd700;
                border: 1px solid #ffaa00;
                border-radius: 4px;
                padding: 3px 8px;
                font-weight: bold;
            }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView {
                background-color: #121218;
                color: #e2e2e5;
                selection-background-color: #ffaa00;
                selection-color: #000000;
            }
        """)
        self.combo_time_slice.currentTextChanged.connect(self._on_time_slice_changed)
        kpi_layout.addWidget(self.combo_time_slice)

        self.combo_tier_filter = QComboBox()
        self.combo_tier_filter.addItems(["全部梯队", "👑 空间高度龙", "🚀 连板梯队", "🔥 首板", "💥 强势反包", "⚡ 弱转强", "🛡️ 稳健中军", "大阳冲板未封", "💔 炸板未回封", "高开低走/震荡"])
        self.combo_tier_filter.setStyleSheet("""
            QComboBox {
                background-color: #12241a;
                color: #00ff88;
                border: 1px solid #00aa55;
                border-radius: 4px;
                padding: 3px 8px;
                font-weight: bold;
            }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView {
                background-color: #121814;
                color: #e2e2e5;
                selection-background-color: #00ff88;
                selection-color: #000000;
            }
        """)
        self.combo_tier_filter.currentIndexChanged.connect(self._apply_filter)
        kpi_layout.addWidget(self.combo_tier_filter)

        self.btn_top_leader = QPushButton("🏆 空间龙头: --")
        self.btn_top_leader.setStyleSheet("""
            QPushButton {
                background-color: #2b1424;
                color: #ff55ff;
                font-weight: bold;
                border: 1px solid #882255;
                border-radius: 4px;
                padding: 4px 8px;
            }
            QPushButton:hover {
                background-color: #441a38;
                color: #ffffff;
            }
        """)
        self.btn_top_leader.clicked.connect(self._on_top_leader_clicked)
        kpi_layout.addWidget(self.btn_top_leader)
        self.is_voice_alert_enabled = self._load_voice_alert_enabled()
        self.btn_voice_alert = QPushButton("🟢 语音预警" if self.is_voice_alert_enabled else "⚪ 语音静音")
        self.btn_voice_alert.setCheckable(True)
        self.btn_voice_alert.setChecked(self.is_voice_alert_enabled)
        self._update_voice_btn_style()
        self.btn_voice_alert.clicked.connect(self._toggle_voice_alert)
        kpi_layout.addWidget(self.btn_voice_alert)

        main_layout.addLayout(kpi_layout)

        # ── 2. 模式切换工具栏 (今日涨停 / 起点雷达 / 盘中上车雷达 / 3日 / 5日 / 10日 / 连板天梯 / 历史回溯) ──
        ctrl_layout = QHBoxLayout()
        ctrl_layout.setSpacing(6)

        self.btn_mode_today = QPushButton("🔥 今日涨停")
        self.btn_mode_today.setCheckable(True)
        self.btn_mode_today.setChecked(True)
        self.btn_mode_today.setStyleSheet(self._get_btn_style(True))
        self.btn_mode_today.clicked.connect(lambda: self._switch_mode("TODAY"))
        ctrl_layout.addWidget(self.btn_mode_today)

        self.btn_mode_bubble = QPushButton("🎯 起点雷达")
        self.btn_mode_bubble.setCheckable(True)
        self.btn_mode_bubble.setStyleSheet(self._get_btn_style(False))
        self.btn_mode_bubble.setToolTip("盘中异动起点雷达：基于异动评分梯队分类，捕获启动脉冲与反身性龙头")
        self.btn_mode_bubble.clicked.connect(lambda: self._switch_mode("BUBBLE"))
        ctrl_layout.addWidget(self.btn_mode_bubble)

        self.btn_mode_radar = QPushButton("盘中上车雷达")
        self.btn_mode_radar.setCheckable(True)
        self.btn_mode_radar.setStyleSheet(self._get_btn_style(False))
        self.btn_mode_radar.clicked.connect(lambda: self._switch_mode("RADAR"))
        ctrl_layout.addWidget(self.btn_mode_radar)

        self.btn_mode_3d = QPushButton("📌 3日强势")
        self.btn_mode_3d.setCheckable(True)
        self.btn_mode_3d.setStyleSheet(self._get_btn_style(False))
        self.btn_mode_3d.clicked.connect(lambda: self._switch_mode("3D"))
        ctrl_layout.addWidget(self.btn_mode_3d)

        self.btn_mode_5d = QPushButton("⚡ 5日强势")
        self.btn_mode_5d.setCheckable(True)
        self.btn_mode_5d.setStyleSheet(self._get_btn_style(False))
        self.btn_mode_5d.clicked.connect(lambda: self._switch_mode("5D"))
        ctrl_layout.addWidget(self.btn_mode_5d)

        self.btn_mode_10d = QPushButton("👑 10日强势")
        self.btn_mode_10d.setCheckable(True)
        self.btn_mode_10d.setStyleSheet(self._get_btn_style(False))
        self.btn_mode_10d.clicked.connect(lambda: self._switch_mode("10D"))
        ctrl_layout.addWidget(self.btn_mode_10d)

        self.btn_mode_ladder = QPushButton("👑 连板天梯")
        self.btn_mode_ladder.setCheckable(True)
        self.btn_mode_ladder.setStyleSheet(self._get_btn_style(False))
        self.btn_mode_ladder.clicked.connect(lambda: self._switch_mode("LADDER"))
        ctrl_layout.addWidget(self.btn_mode_ladder)

        # 历史回溯下拉框
        lbl_hist = QLabel("📅 历史回溯:")
        lbl_hist.setStyleSheet("color: #a0a0b0; font-size: 9pt;")
        ctrl_layout.addWidget(lbl_hist)

        self.combo_history_date = QComboBox()
        self.combo_history_date.addItem("实时今日")
        self.combo_history_date.setStyleSheet("""
            QComboBox {
                background-color: #1a1a24;
                color: #c0c0d0;
                border: 1px solid #333344;
                border-radius: 4px;
                padding: 2px 6px;
            }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView {
                background-color: #121218;
                color: #e2e2e5;
                selection-background-color: #3b1818;
                selection-color: #ff5555;
            }
        """)
        self._populate_history_dates()
        self.combo_history_date.currentIndexChanged.connect(self._on_history_date_selected)
        ctrl_layout.addWidget(self.combo_history_date)

        ctrl_layout.addStretch()

        # 快速搜索过滤
        self.edit_search = QLineEdit()
        self.edit_search.setPlaceholderText("🔍 搜索代码/名称/板块...")
        self.edit_search.setStyleSheet("""
            QLineEdit {
                background-color: #18181f;
                color: #e2e2e5;
                border: 1px solid #33333f;
                border-radius: 4px;
                padding: 3px 8px;
                min-width: 130px;
            }
        """)
        self.edit_search.textChanged.connect(self._apply_filter)
        ctrl_layout.addWidget(self.edit_search)

        # 自选股过滤按钮
        self.btn_fav_filter = QPushButton("⭐ 自选股")
        self.btn_fav_filter.setCheckable(True)
        self.btn_fav_filter.setStyleSheet("""
            QPushButton { background-color: #1e1e24; color: #ffd700; border: 1px solid #33333f; border-radius: 4px; padding: 3px 8px; font-weight: bold; }
            QPushButton:checked { background-color: #4a3b10; color: #ffeb3b; border: 1px solid #ffd700; }
            QPushButton:hover { background-color: #2e2e36; }
        """)
        self.btn_fav_filter.clicked.connect(self._apply_filter)
        ctrl_layout.addWidget(self.btn_fav_filter)

        # 刷新与导出按钮
        self.btn_refresh = QPushButton("🔄 刷新")
        self.btn_refresh.setStyleSheet("""
            QPushButton { background-color: #1a2a1a; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 4px; padding: 3px 8px; }
            QPushButton:hover { background-color: #00ff88; color: #000000; }
        """)
        self.btn_refresh.clicked.connect(self._on_btn_refresh_clicked)
        ctrl_layout.addWidget(self.btn_refresh)


        self.btn_export = QPushButton("📤 导出")
        self.btn_export.setStyleSheet("""
            QPushButton { background-color: #1e1e24; color: #8e8e93; border: 1px solid #33333f; border-radius: 4px; padding: 3px 8px; }
            QPushButton:hover { background-color: #2e2e36; color: #ffffff; }
        """)
        self.btn_export.clicked.connect(self._export_to_csv)
        ctrl_layout.addWidget(self.btn_export)

        # 交易日志流水按钮
        self.btn_trade_flow = QPushButton("📋 交易日志")
        self.btn_trade_flow.setStyleSheet("""
            QPushButton { background-color: #1a2a3a; color: #38bdf8; font-weight: bold; border: 1px solid #0284c7; border-radius: 4px; padding: 3px 8px; }
            QPushButton:hover { background-color: #0284c7; color: #ffffff; }
        """)
        self.btn_trade_flow.clicked.connect(self._open_trade_flow)
        ctrl_layout.addWidget(self.btn_trade_flow)

        # 置顶保持勾选 (快捷键: T)
        self.chk_ontop = QCheckBox("置顶 (T)")
        self.chk_ontop.setChecked(self.stays_on_top)
        self.chk_ontop.setToolTip("开启/关闭窗口置顶 (快捷键: T)")
        self.chk_ontop.setStyleSheet("color: #ffd700; font-size: 9pt;")
        self.chk_ontop.toggled.connect(self._on_stays_on_top_toggled)
        ctrl_layout.addWidget(self.chk_ontop)
        bind_top_shortcut(self)

        main_layout.addLayout(ctrl_layout)

        # ── 3. 主数据表格 ──
        headers, self.extra_cols = get_limit_up_table_headers()
        self._base_headers = list(headers)
        self.table = QTableWidget()
        self.table.setItemDelegate(ColorPreservingItemDelegate(self.table))
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setColumnHidden(13, True)  # 默认非历史回溯模式下隐藏距今%列 (仅当回溯非最近交易日时动态展示)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSortingEnabled(False)  # 由多级排序引擎精确接管排序
        self.table.setStyleSheet("""
            QTableWidget {
                background-color: #121214;
                alternate-background-color: #17171c;
                color: #e2e2e5;
                gridline-color: #282830;
                border: 1px solid #282830;
                selection-background-color: #1e334d;
            }
            QHeaderView::section {
                background-color: #18181f;
                color: #8e8e93;
                font-weight: bold;
                border: 1px solid #282830;
                padding: 4px 6px;
            }
        """ + TOOLTIP_STYLE)

        # 键盘上下键与鼠标点击统一驱动实时防抖联动
        self.table.currentCellChanged.connect(self._on_current_cell_changed)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        # 表头右键菜单支持与手动拖拽列宽防抖持久化监听
        header = self.table.horizontalHeader()
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_header_context_menu)
        header.sectionClicked.connect(self._on_header_section_clicked)
        header.sectionResized.connect(self._on_header_section_resized)

        self._is_restoring_header = False

        self._restore_sort_states_for_mode(self.current_mode)
        self._restore_header_state_for_mode(self.current_mode)
        main_layout.addWidget(self.table)

        # ── 4. 底部状态栏 ──
        bottom_frame = QFrame()
        bottom_frame.setStyleSheet("background: transparent; border: none;")
        bottom_lay = QHBoxLayout(bottom_frame)
        bottom_lay.setContentsMargins(0, 2, 0, 0)
        bottom_lay.setSpacing(8)

        self.lbl_status = QLabel("就绪。实时监控全市场涨停与封单比数据。")
        self.lbl_status.setStyleSheet("color: #8e8e93; font-size: 8.5pt;")
        bottom_lay.addWidget(self.lbl_status)

        bottom_lay.addStretch()

        # 🎯 策略过滤提示信息 (专属独立标签，显示在策略过滤按钮左侧，杜绝被左侧状态覆盖)
        self.lbl_filter_info = QLabel("")
        self.lbl_filter_info.setStyleSheet("color: #00ff88; font-size: 8.5pt;")
        bottom_lay.addWidget(self.lbl_filter_info)

        # 🎯 策略过滤持久化开关按钮 (红圈位置，对齐板块明细 SSOT)
        self.btn_toggle_filter = QPushButton()
        self._update_filter_button_ui()
        self.btn_toggle_filter.clicked.connect(self.toggle_filter_state)
        bottom_lay.addWidget(self.btn_toggle_filter)

        # ⏱️ 实时更新/非交易休眠指示 (蓝圈位置，对齐龙头突击跟单榜)
        self.lbl_update_time = QLabel("更新: --:--:--")
        self.lbl_update_time.setStyleSheet("color: #778899; font-size: 8.5pt;")
        bottom_lay.addWidget(self.lbl_update_time)

        main_layout.addWidget(bottom_frame)

    def toggle_filter_state(self):
        """切换策略公式过滤状态并全局持久化"""
        self.filter_enabled = not getattr(self, 'filter_enabled', False)
        save_config_node("daily_limitup_filter_enabled", bool(self.filter_enabled))
        self._update_filter_button_ui()
        self._apply_filter()

    def _update_filter_button_ui(self):
        """更新策略过滤按钮的高亮与状态文案 (对齐板块明细 SSOT 规范)"""
        if not hasattr(self, 'btn_toggle_filter') or self.btn_toggle_filter is None:
            return
        if getattr(self, 'filter_enabled', False):
            self.btn_toggle_filter.setText("🎯 策略过滤 (开)")
            self.btn_toggle_filter.setStyleSheet("""
                QPushButton {
                    background-color: #1a3322;
                    color: #00ff88;
                    font-weight: bold;
                    border: 1.5px solid #00ff88;
                    border-radius: 3px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                    height: 20px;
                }
                QPushButton:hover {
                    background-color: #00ff88;
                    color: #000000;
                }
            """)
            self.btn_toggle_filter.setToolTip("当前状态：【已开启】自动根据主窗口策略公式过滤涨停天梯标的 (点击可关闭)")
        else:
            if hasattr(self, 'lbl_filter_info') and self.lbl_filter_info:
                self.lbl_filter_info.setText("")
            self.btn_toggle_filter.setText("🎯 策略过滤 (关)")
            self.btn_toggle_filter.setStyleSheet("""
                QPushButton {
                    background-color: #222228;
                    color: #888888;
                    font-weight: bold;
                    border: 1px solid #44444f;
                    border-radius: 3px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                    height: 20px;
                }
                QPushButton:hover {
                    background-color: #33333d;
                    color: #ffffff;
                    border-color: #777788;
                }
            """)
            self.btn_toggle_filter.setToolTip("当前状态：【已关闭】展示当前模式全部标的 (点击开启根据策略公式过滤)")

    def _get_active_query_expr(self) -> str:
        """获取当前活跃的策略公式"""
        parent_mw = getattr(self, '_py_parent', None) or getattr(self, 'parent', lambda: None)()
        if parent_mw and hasattr(parent_mw, 'query_expr') and parent_mw.query_expr:
            return str(parent_mw.query_expr).strip()
        for w in QApplication.topLevelWidgets():
            if hasattr(w, 'query_expr') and w.query_expr:
                return str(w.query_expr).strip()
        saved_q = load_config_node("ats_query_expr", "")
        return str(saved_q).strip() if saved_q else ""

    def _filter_records_by_query(self, records: list, query_expr: str) -> list:
        """根据策略表达式过滤天梯标的 (0ms 极速哈希 + 动态切片兜底)"""
        if not records or not query_expr:
            return records
        try:
            from stock_logic_utils import query_engine
            # 1. 优先从主窗口获取已预计算的过滤代码集合 (0ms 极速命中匹配)
            parent_mw = getattr(self, '_py_parent', None) or getattr(self, 'parent', lambda: None)()
            if not parent_mw:
                for w in QApplication.topLevelWidgets():
                    if hasattr(w, 'filtered_codes_set') and hasattr(w, 'query_expr'):
                        parent_mw = w
                        break
            if (parent_mw and getattr(parent_mw, '_filter_result_query', None) == query_expr
                    and hasattr(parent_mw, 'filtered_codes_set')):
                fset = parent_mw.filtered_codes_set
                return [r for r in records if str(r.get('code', '')).strip().zfill(6) in fset]

            # 2. 否则从当前数据底座动态切片执行 query_engine.execute
            current_df = getattr(self, 'current_df', None)
            if current_df is None or current_df.empty:
                if parent_mw and hasattr(parent_mw, 'current_df'):
                    current_df = parent_mw.current_df

            row_codes = [str(r.get('code', '')).strip().zfill(6) for r in records]
            if current_df is not None and not current_df.empty and row_codes:
                sub_df = None
                if 'code' in current_df.columns:
                    c_ser = current_df['code'].astype(str).str.strip().str.zfill(6)
                    sub_df = current_df[c_ser.isin(row_codes)].copy()
                else:
                    idx_ser = current_df.index.astype(str).str.strip().str.zfill(6)
                    sub_df = current_df[idx_ser.isin(row_codes)].copy()

                if sub_df is not None and not sub_df.empty:
                    res = query_engine.execute(sub_df, query_expr)
                    if isinstance(res, pd.DataFrame) and not res.empty:
                        if 'code' in res.columns:
                            hit_codes = set(res['code'].astype(str).str.strip().str.zfill(6))
                        else:
                            hit_codes = set(res.index.astype(str).str.strip().str.zfill(6))
                        return [r for r in records if str(r.get('code', '')).strip().zfill(6) in hit_codes]
                    else:
                        return []

            # 3. 备用兜底: 将 records 自身转为临时 DataFrame 评估
            df_rows = pd.DataFrame(records)
            if 'code' in df_rows.columns:
                df_rows['code'] = df_rows['code'].astype(str).str.strip().str.zfill(6)
                df_rows.set_index('code', inplace=True, drop=False)
            if 'pct' in df_rows.columns and 'percent' not in df_rows.columns:
                df_rows['percent'] = df_rows['pct']
            res = query_engine.execute(df_rows, query_expr)
            if isinstance(res, pd.DataFrame) and not res.empty:
                hit_codes = set(res.index.astype(str).str.strip().str.zfill(6))
                return [r for r in records if str(r.get('code', '')).strip().zfill(6) in hit_codes]
            return []
        except Exception as e:
            logger.debug(f"DailyLimitUpDialog _filter_records_by_query error: {e}")
            return records

    def _update_time_label(self):
        """更新底栏右侧时间与非交易休眠指示 (对齐龙头突击跟单榜 SSOT 规范)"""
        if not hasattr(self, "lbl_update_time") or self.lbl_update_time is None:
            return
        try:
            from ats.tdx_realtime_fetcher import is_trading_time
            is_trading, _ = is_trading_time()
            if not is_trading:
                self.lbl_update_time.setText(f"💤 非交易休眠 ({time.strftime('%H:%M:%S')})")
            else:
                self.lbl_update_time.setText(time.strftime("更新: %H:%M:%S"))
        except Exception:
            self.lbl_update_time.setText(time.strftime("更新: %H:%M:%S"))

    def on_global_filter_changed(self, query_expr: str):
        """主窗口策略公式变更全局广播回调"""
        if getattr(self, 'filter_enabled', False):
            self._apply_filter()

    def _get_current_header_config_key(self, mode: Optional[str] = None) -> str:
        """获取当前模式对应的列宽持久化 key（起点雷达 BUBBLE 单独持久化，其余模式共用原始主 key）"""
        target_mode = mode or getattr(self, "current_mode", "TODAY")
        if target_mode == "BUBBLE":
            return "ats_daily_limit_up_table_bubble"
        return "ats_daily_limit_up_table"

    def _get_current_sort_config_key(self, mode: Optional[str] = None) -> str:
        """获取当前模式对应的排序持久化 key（起点雷达 BUBBLE 单独持久化，其余模式共用原始主 key）"""
        target_mode = mode or getattr(self, "current_mode", "TODAY")
        if target_mode == "BUBBLE":
            return "ats_daily_limit_up_sort_bubble"
        return "ats_daily_limit_up_sort"

    def _apply_default_column_widths(self):
        """应用各列默认标准紧凑列宽，确保所有 21 列在标准 1280~1440 屏幕下完全清晰可见无需横向滚动条"""
        default_widths = {
            0: 62, 1: 72, 2: 60, 3: 65, 4: 56, 5: 85,
            6: 78, 7: 68, 8: 65, 9: 60, 10: 58, 11: 72,
            12: 58, 13: 48, 14: 52, 15: 52, 16: 68, 17: 72
        }
        col_count = self.table.columnCount()
        self.table.horizontalHeader().blockSignals(True)
        for col in range(col_count):
            if col == col_count - 1:
                w = 80  # 所属板块默认 80px
            elif col == col_count - 2:
                w = 85  # 形态与质量默认 85px
            else:
                w = default_widths.get(col, 65)
            self.table.setColumnWidth(col, w)
        self.table.horizontalHeader().blockSignals(False)

    def _save_current_header_state(self, mode: Optional[str] = None):
        """保存当前模式的列宽状态至内存 Cache"""
        if getattr(self, '_is_populating', False) or getattr(self, '_is_restoring_header', False) or getattr(self, '_is_programmatic_resize', False):
            return
        if getattr(self, 'is_narrow_mode', False):
            return
        key = self._get_current_header_config_key(mode)
        header = self.table.horizontalHeader()
        if header and hasattr(self, 'table') and self.table:
            try:
                if key not in self._column_widths_cache:
                    col_count = self.table.columnCount()
                    widths = [self.table.columnWidth(i) for i in range(col_count)]
                    if sum(widths) >= 100:
                        self._column_widths_cache[key] = widths
            except Exception as e:
                logger.debug(f"Save header cache failed for {key}: {e}")

    def _restore_header_state_for_mode(self, mode: str):
        """根据当前模式恢复列宽状态 (优先读内存 Cache，其次读磁盘配置，兜底默认紧凑布局)"""
        self._is_restoring_header = True
        key = self._get_current_header_config_key(mode)
        header = self.table.horizontalHeader()
        if not header:
            self._is_restoring_header = False
            return

        try:
            # 1. 优先读取内存 Cache
            widths = self._column_widths_cache.get(key)
            if not widths:
                widths = load_config_node(f"{key}_widths")
                if not widths and mode == "BUBBLE":
                    widths = load_config_node("ats_daily_limit_up_table_widths")

            hidden_cols = load_config_node(f"{key}_hidden")

            restored = False
            # 2. 优先使用真实整数宽度列表进行 100% 确定性精确还原 (对齐赛马面板)
            if widths and isinstance(widths, list) and len(widths) > 0 and not all(w == 100 for w in widths):
                header.blockSignals(True)
                for i, w in enumerate(widths):
                    if i < self.table.columnCount() and isinstance(w, (int, float)) and w > 10:
                        self.table.setColumnWidth(i, int(w))
                header.blockSignals(False)
                self._column_widths_cache[key] = [int(w) for w in widths]
                restored = True

            # 3. 恢复隐藏列状态
            if hidden_cols is not None and isinstance(hidden_cols, list):
                for i in range(self.table.columnCount()):
                    self.table.setColumnHidden(i, i in hidden_cols)

            if not restored:
                self._apply_default_column_widths()
                self._column_widths_cache[key] = [self.table.columnWidth(i) for i in range(self.table.columnCount())]

        except Exception as e:
            logger.debug(f"Restore header failed for {key}: {e}")
            self._apply_default_column_widths()
        finally:
            header.blockSignals(True)
            for col in range(self.table.columnCount()):
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            header.blockSignals(False)
            self._is_restoring_header = False

    def _on_header_section_resized(self, logicalIndex: int, oldSize: int, newSize: int):
        """当用户手动拖拽调整表格列宽时触发持久化：
        除非一键自适应列宽或者极窄模式后手动调整了列宽才进行持久化；
        代码程序级自适应或极窄布局调整绝不触发此逻辑。
        """
        if getattr(self, '_is_programmatic_resize', False):
            return
        if getattr(self, '_is_populating', False) or getattr(self, '_is_restoring_header', False):
            return
        if not self.isVisible() or oldSize <= 0 or newSize <= 0 or oldSize == newSize:
            return
        key = self._get_current_header_config_key(getattr(self, "current_mode", "TODAY"))
        col_count = self.table.columnCount() if (hasattr(self, 'table') and self.table) else 0
        if col_count <= 0:
            return

        widths = list(self._column_widths_cache.get(key) or [])
        if len(widths) < col_count:
            widths = [self.table.columnWidth(i) if not self.table.isColumnHidden(i) else 65 for i in range(col_count)]

        # 用户进行了手动微调：
        # 若之前经历过一键自适应或极窄模式，本次手动拖拽代表认可当前排版并微调，
        # 将当前所有非隐藏列的实际尺寸采纳为用户自定义基础，隐藏列保留原有尺寸（防止被置0）
        for i in range(col_count):
            if not self.table.isColumnHidden(i):
                actual_w = self.table.columnWidth(i)
                if actual_w > 10:
                    widths[i] = actual_w

        if 0 <= logicalIndex < len(widths) and newSize > 10:
            widths[logicalIndex] = int(newSize)

        self._column_widths_cache[key] = widths

        # 启动防抖定时器，500ms 后保存到磁盘 window_config.json
        if hasattr(self, '_col_save_debounce_timer'):
            self._col_save_debounce_timer.start()

    def _save_sort_states(self, mode: Optional[str] = None):
        """保存当前模式的多级排序状态至内存 Cache"""
        key = self._get_current_sort_config_key(mode)
        sort_dict = {
            'sortby_col': self._sort_col,
            'sortby_col_ascend': (self._sort_order == Qt.SortOrder.AscendingOrder),
            'sort_level1_col': self.sort_level1_col,
            'sort_level1_asc': self.sort_level1_asc,
            'sort_level2_col': self.sort_level2_col,
            'sort_level2_asc': self.sort_level2_asc,
            'sort_level3_col': self.sort_level3_col,
            'sort_level3_asc': self.sort_level3_asc,
        }
        self._sort_states_cache[key] = sort_dict

    def _restore_sort_states_for_mode(self, mode: str):
        """加载当前模式的多级排序设置 (优先从内存 Cache 读取)"""
        key = self._get_current_sort_config_key(mode)
        try:
            sort_dict = self._sort_states_cache.get(key)
            if not sort_dict:
                sort_dict = load_config_node(key)

            if isinstance(sort_dict, dict) and sort_dict:
                self.sort_level1_col = sort_dict.get('sort_level1_col', None)
                self.sort_level1_asc = sort_dict.get('sort_level1_asc', False)
                self.sort_level2_col = sort_dict.get('sort_level2_col', None)
                self.sort_level2_asc = sort_dict.get('sort_level2_asc', False)
                self.sort_level3_col = sort_dict.get('sort_level3_col', None)
                self.sort_level3_asc = sort_dict.get('sort_level3_asc', False)
                self._sort_col = sort_dict.get('sortby_col', 3)
                self._sort_order = Qt.SortOrder.AscendingOrder if sort_dict.get('sortby_col_ascend', False) else Qt.SortOrder.DescendingOrder
                self._sort_states_cache[key] = dict(sort_dict)
                self._update_header_labels()
                return
        except Exception as e:
            logger.warning(f"Failed to restore sort states for mode {mode}: {e}")

        # 默认初始状态：无 L1/L2/L3 多级排序，默认按涨幅%降序
        self.sort_level1_col = None
        self.sort_level1_asc = False
        self.sort_level2_col = None
        self.sort_level2_asc = False
        self.sort_level3_col = None
        self.sort_level3_asc = False
        self._sort_col = 3
        self._sort_order = Qt.SortOrder.DescendingOrder
        self._update_header_labels()

    def _show_header_context_menu(self, pos: QPoint):
        """表头右键菜单：支持 🔴[主]排序、🟡[从]排序、🟢[次]排序、取消当前列与清除全部多级排序"""
        header = self.table.horizontalHeader()
        logical_index = header.logicalIndexAt(pos)
        if logical_index < 0:
            logical_index = max(0, min(header.count() - 1, int(pos.x() / max(1, header.defaultSectionSize()))))

        col_name = self._base_headers[logical_index] if (hasattr(self, "_base_headers") and logical_index < len(self._base_headers)) else f"第{logical_index+1}列"

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #1A1A1E; color: #FFF; border: 1px solid #333; }
            QMenu::item:selected { background-color: #004488; }
        """)

        action_l1 = menu.addAction(f"设为 🔴[主]排序 ({col_name})")
        action_l2 = menu.addAction(f"设为 🟡[从]排序 ({col_name})")
        action_l3 = menu.addAction(f"设为 🟢[次]排序 ({col_name})")

        menu.addSeparator()
        action_clear_col = menu.addAction(f"取消当前列多级排序 ({col_name})")
        action_clear_all = menu.addAction("清除全部多级排序")

        menu.addSeparator()
        action_autofit = menu.addAction("📐 一键自适应列宽")
        action_restore_custom = menu.addAction("🔄 恢复自定义的列宽数据")
        action_narrow = menu.addAction("📱 极窄模式 (Narrow Mode)")
        action_narrow.setCheckable(True)
        action_narrow.setChecked(self.is_narrow_mode)

        # 列显隐子菜单
        col_menu = menu.addMenu("👁️ 显示/隐藏各列...")
        col_menu.setStyleSheet(menu.styleSheet())
        col_actions = []
        for i in range(self.table.columnCount()):
            hdr_text = self._base_headers[i] if (hasattr(self, "_base_headers") and i < len(self._base_headers)) else (self.table.horizontalHeaderItem(i).text() if self.table.horizontalHeaderItem(i) else f"第{i+1}列")
            act = col_menu.addAction(hdr_text)
            act.setCheckable(True)
            act.setChecked(not self.table.isColumnHidden(i))
            col_actions.append((act, i))

        global_pos = header.mapToGlobal(pos)
        selected_action = menu.exec(global_pos)
        if not selected_action:
            return

        if selected_action == action_l1:
            self.sort_level1_col = logical_index
            self.sort_level1_asc = False  # 默认降序
        elif selected_action == action_l2:
            self.sort_level2_col = logical_index
            self.sort_level2_asc = False
        elif selected_action == action_l3:
            self.sort_level3_col = logical_index
            self.sort_level3_asc = False
        elif selected_action == action_clear_col:
            if self.sort_level1_col == logical_index: self.sort_level1_col = None
            if self.sort_level2_col == logical_index: self.sort_level2_col = None
            if self.sort_level3_col == logical_index: self.sort_level3_col = None
        elif selected_action == action_clear_all:
            self.sort_level1_col = None
            self.sort_level2_col = None
            self.sort_level3_col = None
            self._sort_col = 3
            self._sort_order = Qt.SortOrder.DescendingOrder
        elif selected_action == action_autofit:
            self.auto_fit_columns()
            return
        elif selected_action == action_restore_custom:
            self.restore_custom_columns()
            return
        elif selected_action == action_narrow:
            self.toggle_narrow_mode()
            return
        else:
            for act, col_idx in col_actions:
                if selected_action == act:
                    self.table.setColumnHidden(col_idx, not act.isChecked())
                    self._save_current_header_state()
                    break
            return

        self._update_header_labels()
        self._save_sort_states()
        self._apply_filter()

    def _on_header_section_clicked(self, logical_index: int):
        """表头左键点击：
        1. 若未设置主排序（sort_level1_col is None）：纯单列全局排序，不自动设置主排序；
        2. 若已设置主排序：
           - 点击主/从/次排序列，翻转对应升降序；
           - 点击其他列，作为动态从/次排序切换。
        """
        # 情况 1：未设置主排序 -> 纯单列全局排序 (不自动设置 sort_level1_col)
        if getattr(self, "sort_level1_col", None) is None:
            if getattr(self, "_sort_col", None) == logical_index:
                # 相同列翻转升降序
                if self._sort_order == Qt.SortOrder.DescendingOrder:
                    self._sort_order = Qt.SortOrder.AscendingOrder
                else:
                    self._sort_order = Qt.SortOrder.DescendingOrder
            else:
                # 新列默认降序
                self._sort_col = logical_index
                self._sort_order = Qt.SortOrder.DescendingOrder

        # 情况 2：已显式设置主排序
        else:
            if logical_index == getattr(self, "sort_level1_col", None):
                self.sort_level1_asc = not self.sort_level1_asc
            elif logical_index == getattr(self, "sort_level2_col", None):
                self.sort_level2_asc = not self.sort_level2_asc
            elif logical_index == getattr(self, "sort_level3_col", None):
                self.sort_level3_asc = not self.sort_level3_asc
            else:
                # 点击其他未绑定列：作为动态从/次排序
                if getattr(self, "_sort_col", None) == logical_index:
                    if self._sort_order == Qt.SortOrder.DescendingOrder:
                        self._sort_order = Qt.SortOrder.AscendingOrder
                    else:
                        self._sort_order = Qt.SortOrder.DescendingOrder
                else:
                    self._sort_col = logical_index
                    self._sort_order = Qt.SortOrder.DescendingOrder

        self._update_header_labels()
        self._save_sort_states()
        self._apply_filter()

    def _update_header_labels(self):
        """更新表头文字上的 🔴[主]、🟡[从]、🟢[次] 及方向修饰符 (对齐赛马面板)"""
        if not hasattr(self, "_base_headers") or not self._base_headers:
            headers, _ = get_limit_up_table_headers(getattr(self, "extra_cols", None))
            self._base_headers = list(headers)

        bound_cols = set()
        if getattr(self, "sort_level1_col", None) is not None:
            bound_cols.add(self.sort_level1_col)
        if getattr(self, "sort_level2_col", None) is not None:
            bound_cols.add(self.sort_level2_col)
        if getattr(self, "sort_level3_col", None) is not None:
            bound_cols.add(self.sort_level3_col)

        for col in range(self.table.columnCount()):
            if col < len(self._base_headers):
                base_name = self._base_headers[col]
            else:
                base_name = self.table.horizontalHeaderItem(col).text() if self.table.horizontalHeaderItem(col) else f"第{col+1}列"

            label = base_name
            if getattr(self, "sort_level1_col", None) == col:
                arrow = "↑" if getattr(self, "sort_level1_asc", False) else "↓"
                label = f"🔴[主] {arrow} {base_name}"
            elif getattr(self, "sort_level2_col", None) == col:
                arrow = "↑" if getattr(self, "sort_level2_asc", False) else "↓"
                label = f"🟡[从] {arrow} {base_name}"
            elif getattr(self, "sort_level3_col", None) == col:
                arrow = "↑" if getattr(self, "sort_level3_asc", False) else "↓"
                label = f"🟢[次] {arrow} {base_name}"
            elif getattr(self, "sort_level1_col", None) is not None and col not in bound_cols and getattr(self, "_sort_col", None) == col:
                # 当已有主排序时，点击其他未绑定列，动态显示为 从/次 排序
                arrow = "↑" if getattr(self, "_sort_order", Qt.SortOrder.DescendingOrder) == Qt.SortOrder.AscendingOrder else "↓"
                bound_cnt = len(bound_cols)
                if bound_cnt == 1:
                    label = f"🟡[从] {arrow} {base_name}"
                elif bound_cnt == 2:
                    label = f"🟢[次] {arrow} {base_name}"
                else:
                    label = f"{arrow} {base_name}"
            elif getattr(self, "sort_level1_col", None) is None and getattr(self, "_sort_col", None) == col:
                # 未设置主排序时，仅普通单列排序，绝不带 [主]！
                arrow = "↑" if getattr(self, "_sort_order", Qt.SortOrder.DescendingOrder) == Qt.SortOrder.AscendingOrder else "↓"
                label = f"{arrow} {base_name}"

            item = self.table.horizontalHeaderItem(col)
            if item:
                item.setText(label)
            else:
                self.table.setHorizontalHeaderItem(col, QTableWidgetItem(label))

    def _get_btn_style(self, active: bool) -> str:
        if active:
            return """
                QPushButton {
                    background-color: #3b1818;
                    color: #ff5555;
                    font-weight: bold;
                    border: 1px solid #ff4444;
                    border-radius: 4px;
                    padding: 3px 10px;
                }
            """
        return """
            QPushButton {
                background-color: #1e1e24;
                color: #c0c0c8;
                border: 1px solid #33333f;
                border-radius: 4px;
                padding: 3px 10px;
            }
            QPushButton:hover {
                background-color: #2a2a36;
                color: #ffffff;
            }
        """

    def _populate_history_dates(self):
        curr_text = self.combo_history_date.currentText() if hasattr(self, 'combo_history_date') else ""
        self.combo_history_date.blockSignals(True)
        self.combo_history_date.clear()
        self.combo_history_date.addItem("实时今日")
        archived_dates = self.engine.get_all_archived_dates()
        target_idx = 0
        today_str = time.strftime("%Y-%m-%d")
        valid_idx = 1
        for d in reversed(archived_dates):
            if d > today_str or d.startswith("2099"):
                continue
            self.combo_history_date.addItem(d)
            if d == curr_text:
                target_idx = valid_idx
            valid_idx += 1
        if target_idx > 0:
            self.combo_history_date.setCurrentIndex(target_idx)
        self.combo_history_date.blockSignals(False)

    def _switch_mode(self, mode: str):
        # 1. 先保存旧模式的排序和列宽状态至内存 Cache
        old_mode = getattr(self, "current_mode", "TODAY")
        if old_mode != mode:
            self._scan_request_revision = getattr(self, "_scan_request_revision", 0) + 1
            try:
                self._save_sort_states(old_mode)
                self._save_current_header_state(old_mode)
            except Exception:
                pass

        self.current_mode = mode
        self.btn_mode_today.setChecked(mode == "TODAY")
        if hasattr(self, "btn_mode_bubble"):
            self.btn_mode_bubble.setChecked(mode == "BUBBLE")
        self.btn_mode_radar.setChecked(mode == "RADAR")
        self.btn_mode_3d.setChecked(mode == "3D")
        self.btn_mode_5d.setChecked(mode == "5D")
        self.btn_mode_10d.setChecked(mode == "10D")
        self.btn_mode_ladder.setChecked(mode == "LADDER")

        self.btn_mode_today.setStyleSheet(self._get_btn_style(mode == "TODAY"))
        if hasattr(self, "btn_mode_bubble"):
            self.btn_mode_bubble.setStyleSheet(self._get_btn_style(mode == "BUBBLE"))
        self.btn_mode_radar.setStyleSheet(self._get_btn_style(mode == "RADAR"))
        self.btn_mode_3d.setStyleSheet(self._get_btn_style(mode == "3D"))
        self.btn_mode_5d.setStyleSheet(self._get_btn_style(mode == "5D"))
        self.btn_mode_10d.setStyleSheet(self._get_btn_style(mode == "10D"))
        self.btn_mode_ladder.setStyleSheet(self._get_btn_style(mode == "LADDER"))

        if mode != "HISTORY":
            self.combo_history_date.blockSignals(True)
            self.combo_history_date.setCurrentIndex(0)
            self.combo_history_date.blockSignals(False)

        # 2. 恢复新模式的排序状态与列宽
        try:
            self._restore_sort_states_for_mode(mode)
            self._restore_header_state_for_mode(mode)
        except Exception:
            pass

        if old_mode != mode and mode in ("TODAY", "RADAR", "BUBBLE"):
            self.current_records = []
            self._apply_filter()
            self.lbl_status.setText("视图【{}】正在扫描…".format(mode))
        self._refresh_data_for_mode()

    def _on_history_date_selected(self, index: int):
        if index == 0:
            self._switch_mode("TODAY")
        else:
            date_str = self.combo_history_date.currentText()
            self.selected_history_date = date_str
            self._scan_request_revision = getattr(self, "_scan_request_revision", 0) + 1
            self.current_mode = "HISTORY"
            btns = [self.btn_mode_today, self.btn_mode_radar, self.btn_mode_3d, self.btn_mode_5d, self.btn_mode_10d, self.btn_mode_ladder]
            if hasattr(self, "btn_mode_bubble"):
                btns.append(self.btn_mode_bubble)
            for btn in btns:
                btn.setChecked(False)
                btn.setStyleSheet(self._get_btn_style(False))
            self._refresh_data_for_mode()

    def _update_docked_handle_title(self, df: Optional[pd.DataFrame]) -> None:
        """磁吸停靠时极轻量（<1ms）后台跟随 cct.duration_sleep_time 刷新把手上的涨停计数，无需手动展开窗口。"""
        if df is None or getattr(df, 'empty', True) or getattr(self, 'current_mode', 'TODAY') != 'TODAY':
            return
        now = time.time()
        try:
            throttle_sec = max(10.0, float(getattr(cct, 'duration_sleep_time', getattr(getattr(cct, 'CFG', None), 'duration_sleep_time', 45)) or 45))
        except Exception:
            throttle_sec = 45.0
        if (now - getattr(self, '_last_dock_title_ts', 0.0)) < throttle_sec:
            return
        self._last_dock_title_ts = now
        try:
            pct_col = 'percent' if 'percent' in df.columns else ('per1d' if 'per1d' in df.columns else None)
            if pct_col is None:
                return
            pct = pd.to_numeric(df[pct_col], errors='coerce').to_numpy()
            codes = df.index.astype(str)
            is_20 = codes.str.startswith(('300', '301', '688', '689'))
            is_30 = codes.str.startswith(('920', '8', '4'))
            is_st = df['name'].astype(str).str.contains('ST', na=False) if 'name' in df.columns else False
            thr = np.where(is_st, 4.85, np.where(is_30, 29.5, np.where(is_20, 19.6, 9.75)))
            cnt = int(np.count_nonzero(np.isfinite(pct) & (pct >= thr)))
            base_title = "🔥 每日涨停分析与强势股天梯 (Limit-Up & Multi-Day Momentum)"
            self.setWindowTitle(f"{base_title} | 【今日涨停】 (共 {cnt} 只)")
        except Exception:
            pass

    def update_data_payload(self, current_df: Optional[pd.DataFrame] = None, sh_pct: float = 0.0):
        """【外部实时数据注入入口】由 ATS 主窗口在收到 IPC 或轮询数据时驱动，内置节流合并"""
        if current_df is not None and not current_df.empty:
            self.current_df = current_df
            self._pending_df = current_df
        self.last_sh_pct = sh_pct
        self._pending_sh_pct = sh_pct

        # 如果窗口未显示且未隐藏贴边，仅缓存数据并标记脏挂起，跳过耗时计算与 UI 渲染
        if not self.isVisible() or self.isMinimized() or getattr(self, 'is_hidden_state', False):
            self._needs_render = True
            if getattr(self, 'is_hidden_state', False) and not self.isMinimized():
                self._update_docked_handle_title(current_df)
            return

        self._needs_render = False

        # 如果用户正在拖拽窗口，暂缓计算重绘，避免拖动掉帧卡顿
        if getattr(self, '_is_dragging', False):
            if not self._refresh_throttle_timer.isActive():
                self._refresh_throttle_timer.start(500)
            return

        now = time.time()
        elapsed = now - getattr(self, '_last_refresh_time', 0.0)
        # 1.5s 智能节流：距离上次更新 >= 1.5s 则立即刷新，否则单次定时器延时合并刷新
        if elapsed >= 1.5:
            self._last_refresh_time = now
            self._refresh_data_for_mode()
        else:
            remaining_ms = max(50, int((1.5 - elapsed) * 1000))
            if not self._refresh_throttle_timer.isActive():
                self._refresh_throttle_timer.start(remaining_ms)

    def ensure_rendered(self):
        """当外部恢复显示、Tab 切换或激活面板时调用，确保挂起的数据瞬间补齐渲染"""
        if getattr(self, '_needs_render', False) or not getattr(self, 'current_records', None):
            self._needs_render = False
            self._last_refresh_time = 0.0
            self._refresh_data_for_mode()

    def _on_throttle_refresh(self):
        """节流定时器到期回调：合并高频推送后执行单次完整计算与渲染"""
        if getattr(self, '_is_dragging', False):
            self._refresh_throttle_timer.start(500)
            return
        self._last_refresh_time = time.time()
        self._refresh_data_for_mode()

    def _resolve_active_strategy_df(self) -> Optional[pd.DataFrame]:
        """【统一感知接口】复用 SectorDataAggregator 递归感知探测系统当前运行中的量化策略主 DataFrame"""
        try:
            from ats.sector_data_aggregator import SectorDataAggregator
            df, _ = SectorDataAggregator.get_instance().resolve_active_strategy_df(self._py_parent or self)
            if df is not None and not df.empty:
                self.current_df = df
                return df
        except Exception:
            pass
        if self.current_df is not None and not self.current_df.empty:
            return self.current_df
        return None

    def _on_btn_refresh_clicked(self):
        """合并刷新请求，保留在途扫描的互斥状态。"""
        self._scan_request_revision = getattr(self, "_scan_request_revision", 0) + 1
        self._scan_refresh_pending = bool(getattr(self, "_scan_worker_busy", False))
        self._last_refresh_time = 0.0
        self._refresh_data_for_mode()

    def _refresh_data_for_mode(self):

        """根据当前选定的视图模式计算并刷新数据
        ⚡ 极限性能优化 (2026-09-11):
        - TODAY、RADAR、BUBBLE 的扫描在后台执行并合并请求。
        """
        if not self.isVisible() or self.isMinimized() or getattr(self, 'is_hidden_state', False):
            self._needs_render = True
            return
        df = self._resolve_active_strategy_df()
        today_str = time.strftime("%Y-%m-%d")
        is_trade_day = cct.get_trade_date_status() if hasattr(cct, "get_trade_date_status") else True
        effective_trade_date = today_str if is_trade_day else (cct.get_last_trade_date() if hasattr(cct, "get_last_trade_date") else today_str)

        if self.current_mode in ("TODAY", "RADAR", "BUBBLE") and getattr(self, "_scan_worker_busy", False):
            self._scan_refresh_pending = True
            return

        if self.current_mode in ("RADAR", "BUBBLE"):
            mode = self.current_mode
            revision = getattr(self, "_scan_request_revision", 0)
            self._scan_worker_busy = True
            engine = self.engine

            def _bg_mode_scan():
                try:
                    scan = engine.get_intraday_radar_records if mode == "RADAR" else engine.get_opening_bubble_records
                    records = scan(current_df=df)
                    self.mode_scan_done_signal.emit((mode, effective_trade_date, revision, records, None))
                except Exception as exc:
                    logger.exception("[DailyLimitUpDialog] %s scan failed", mode)
                    self.mode_scan_done_signal.emit((mode, effective_trade_date, revision, None, str(exc)))

            threading.Thread(target=_bg_mode_scan, daemon=True, name="LimitUpModeScanWorker").start()
            return

        if self.current_mode == "TODAY":
            # ⚡ TODAY 模式：全部移入后台线程（scan 含 TDX API 阻塞，不可在主线程执行）
            if df is None or df.empty:
                self.current_records = self.engine.get_records_by_date(effective_trade_date)
                if not self.current_records:
                    # 🛡️ 容错回退：若今日尚无归档（如盘前/新交易日刚开盘），自动加载最近一个有数据的归档日作为底板
                    archived = self.engine.get_all_archived_dates()
                    if archived:
                        fallback_date = archived[-1]
                        self.current_records = self.engine.get_records_by_date(fallback_date)
                        effective_trade_date = fallback_date
                summary = self.engine.get_market_limit_up_summary(effective_trade_date, current_df=df)
                self._update_kpi_display(summary)
                self._apply_filter()
                return
            # ⚡ 乐观先行首帧渲染：若当前列表尚空，先基于内存纯量价 0ms 瞬间渲染首帧底板，消除白屏等待
            if not getattr(self, 'current_records', None):
                fast_recs = list(getattr(self.engine, "_current_live_records", []))
                if fast_recs:
                    self.current_records = fast_recs
                    summary = self.engine.get_market_limit_up_summary(effective_trade_date, current_df=df)
                    self._update_kpi_display(summary)
                    self._apply_filter()

            self._scan_worker_busy = True
            self._active_scan_revision = getattr(self, "_scan_request_revision", 0)
            _df_snap = df
            _engine = self.engine
            _extra_cols = self.extra_cols
            _is_trade_day = is_trade_day
            _today_str = today_str
            _revision = self._active_scan_revision


            def _bg_scan():
                try:
                    records = _engine.scan_limit_up_records_from_df(
                        _df_snap, fetch_l2_quotes=True, extra_cols=_extra_cols
                    )
                except Exception as _e:
                    logger.exception("[DailyLimitUpDialog] TODAY scan failed")
                    self.scan_failed_signal.emit(_today_str, _revision)
                    return
                # 必须使用 Qt 原生跨线程信号，确保在主线程事件循环中执行
                self.scan_done_signal.emit(records, _is_trade_day, _today_str)

            threading.Thread(target=_bg_scan, daemon=True, name="LimitUpScanWorker").start()
            return  # 主线程立即返回，等待 scan_done_signal 信号回调


        elif self.current_mode == "3D":
            self.current_records = self.engine.aggregate_multi_day_strong_stocks(days=3, min_limit_ups=1, current_df=df)
        elif self.current_mode == "5D":
            self.current_records = self.engine.aggregate_multi_day_strong_stocks(days=5, min_limit_ups=1, current_df=df)
        elif self.current_mode == "10D":
            self.current_records = self.engine.aggregate_multi_day_strong_stocks(days=10, min_limit_ups=1, current_df=df)
        elif self.current_mode == "LADDER":
            all_strong = self.engine.aggregate_multi_day_strong_stocks(days=5, min_limit_ups=1, current_df=df)
            self.current_records = [r for r in all_strong if _safe_int(r.get("max_consecutive", r.get("consecutive_boards", 1))) >= 2]
        elif self.current_mode == "HISTORY" and self.selected_history_date:
            self.current_records = self.engine.get_records_by_date(self.selected_history_date)

        # 更新顶部 KPI 卡片
        summary = self.engine.get_market_limit_up_summary(self.selected_history_date if self.current_mode == "HISTORY" else effective_trade_date, current_df=df)
        self._update_kpi_display(summary)
        self._apply_filter()

    def _on_today_scan_failed(self, date, revision) -> None:
        self._scan_worker_busy = False
        pending = getattr(self, "_scan_refresh_pending", False)
        self._scan_refresh_pending = False
        valid = (self.current_mode == "TODAY" and date == time.strftime("%Y-%m-%d") and
                 revision == getattr(self, "_scan_request_revision", 0))
        paused = not self.isVisible() or self.isMinimized() or getattr(self, "is_hidden_state", False)
        if valid and not paused:
            self.lbl_status.setText("视图【TODAY】扫描失败，保留上次结果")
        if paused:
            self._needs_render = True
        elif (pending or not valid) and self.current_mode in ("TODAY", "RADAR", "BUBBLE"):
            QTimer.singleShot(0, self._refresh_data_for_mode)

    def _on_mode_scan_done(self, result) -> None:
        mode, trade_date, revision, records, error = result
        self._scan_worker_busy = False
        today = time.strftime("%Y-%m-%d")
        is_trade_day = cct.get_trade_date_status() if hasattr(cct, "get_trade_date_status") else True
        current_date = today if is_trade_day else (cct.get_last_trade_date() if hasattr(cct, "get_last_trade_date") else today)
        valid = (mode == self.current_mode and trade_date == current_date and
                 revision == getattr(self, "_scan_request_revision", 0))
        paused = (not self.isVisible() or self.isMinimized() or getattr(self, 'is_hidden_state', False))
        if valid and error is None:
            self.current_records = records
            if paused:
                self._needs_render = True
            else:
                summary = self.engine.get_market_limit_up_summary(trade_date, current_df=self.current_df)
                self._update_kpi_display(summary)
                self._apply_filter()
        elif valid and error is not None and not paused:
            self.lbl_status.setText("视图【{}】扫描失败，保留上次结果".format(mode))
        pending = getattr(self, "_scan_refresh_pending", False)
        self._scan_refresh_pending = False
        if (pending or not valid) and paused:
            self._needs_render = True
        elif (pending or not valid) and self.current_mode in ("TODAY", "RADAR", "BUBBLE"):
            QTimer.singleShot(0, self._refresh_data_for_mode)

    def _on_scan_done(self, records: list, is_trade_day: bool, today_str: str) -> None:
        """后台扫描完成回调 — 在主线程执行 UI 渲染（由 QTimer.singleShot(0) 保证线程安全）"""
        self._scan_worker_busy = False
        if (self.current_mode != "TODAY" or today_str != time.strftime("%Y-%m-%d") or
                getattr(self, "_active_scan_revision", 0) != getattr(self, "_scan_request_revision", 0)):
            self._scan_refresh_pending = False
            if self.current_mode in ("TODAY", "RADAR", "BUBBLE"):
                QTimer.singleShot(0, self._refresh_data_for_mode)
            return
        self.current_records = records

        # 异步归档（非交易日不写磁盘）
        if is_trade_day:
            now = time.time()
            is_post_trading = time.strftime("%H:%M") >= "15:00"
            if is_post_trading or (now - getattr(self, '_last_disk_save_time', 0.0) >= 300.0):
                self._last_disk_save_time = now
                recs_copy = list(self.current_records)
                threading.Thread(
                    target=self.engine.save_daily_records_atomic,
                    args=(today_str, recs_copy),
                    kwargs={"force": is_post_trading, "is_eod": is_post_trading},
                    daemon=True
                ).start()

        if not self.isVisible() or self.isMinimized() or getattr(self, 'is_hidden_state', False):
            self._needs_render = True
            self._scan_refresh_pending = False
            return

        # 更新 KPI 卡片与表格
        try:
            df = self._resolve_active_strategy_df()
            effective_date = today_str
            summary = self.engine.get_market_limit_up_summary(effective_date, current_df=df)
            self._update_kpi_display(summary)
        except Exception:
            pass
        self._apply_filter()

        if getattr(self, "_scan_refresh_pending", False):
            self._scan_refresh_pending = False
            QTimer.singleShot(0, self._refresh_data_for_mode)

    def _make_column_subkey(self, r: Dict[str, Any], col_idx: int, is_descending: bool) -> tuple:
        """
        为单列生成 (group_flag, sort_value) 排序子键。
        - group_flag: 0 表示有效数据，1 表示无数据/--/0连板/0封单等无效数据
        - 任何排序下 group_flag=1 的项绝对强制沉底在最下方，绝不污染正常排序！
        """
        # 0. 代码
        if col_idx == 0:
            c = str(r.get("code", "")).strip()
            if c:
                return (0, SortKeyStr(c, is_descending))
            return (1, SortKeyStr("", is_descending))

        # 1. 名称
        elif col_idx == 1:
            n = str(r.get("name", "")).strip()
            if n and n not in ("--", "-", "None"):
                return (0, SortKeyStr(n, is_descending))
            return (1, SortKeyStr("", is_descending))

        # 2. 现价
        elif col_idx == 2:
            p = _safe_float(r.get("price", 0.0))
            if p > 0.0:
                return (0, -p if is_descending else p)
            return (1, 0.0)

        # 3. 涨幅% (允许正负，有数值即为有效数据)
        elif col_idx == 3:
            raw_pct = r.get("pct", None)
            if raw_pct is not None and str(raw_pct).strip() not in ("", "-", "--", "None", "nan"):
                pct = _safe_float(raw_pct, 0.0)
                return (0, -pct if is_descending else pct)
            return (1, 0.0)

        # 4. 连板数 (同板数内部形态与质量动能优先，同类型后再对比评分与开盘最低差异)
        elif col_idx == 4:
            cb = _safe_int(r.get("consecutive_boards", r.get("max_consecutive", 0)))
            is_zt = r.get("is_limit_up")
            if is_zt is None:
                is_zt = (cb >= 1)
            if cb >= 1:
                q_score = compute_ladder_quality_sort_score(r)
                tag = str(r.get("tier_tag", "")).strip()
                tier_w = _get_tier_weight(tag)
                pct = _safe_float(r.get("pct", 0.0))
                if is_descending:
                    return (0, -float(cb), -q_score, -tier_w, -pct)
                else:
                    return (0, float(cb), q_score, tier_w, pct)
            return (1, 0.0, 0.0, 0, 0.0)

        # 5. 梯队分类 (核心修复：必须按 梯队基础权重 + 连板数 + 形态质量量化动能)
        elif col_idx == 5:
            tag = str(r.get("tier_tag", "")).strip()
            if tag and tag not in ("--", "-", "None"):
                tier_w = _get_tier_weight(tag)
                if tier_w == 0:
                    tier_w = 1
                # 提取板数：优先从 record 获取，若为 0 则尝试从 tag 正则提取 (例如 "连板接力 (3板)" -> 3)
                cb = _safe_int(r.get("consecutive_boards", r.get("max_consecutive", 0)))
                if cb <= 0:
                    import re
                    m = re.search(r'(\d+)\s*板', tag)
                    if m:
                        try:
                            cb = int(m.group(1))
                        except Exception:
                            cb = 0
                q_score = compute_ladder_quality_sort_score(r)
                if is_descending:
                    return (0, -tier_w, -cb, -q_score)
                else:
                    return (0, tier_w, cb, q_score)
            return (1, 0, 0, 0.0)

        # 6. 形态与质量 (👑核心对齐龙头突击排序分级功能与竞价破顶擒龙模型)
        elif col_idx == 6:
            score = _safe_float(r.get("momentum_score", r.get("seal_quality_score", 0.0)))
            desc = str(r.get("pattern_desc", "")).strip()
            if score > 0.0 or (desc and desc not in ("--", "-", "None")):
                q_score = compute_ladder_quality_sort_score(r)
                if is_descending:
                    return (0, -q_score)
                else:
                    return (0, q_score)
            return (1, 0.0)

        # 7. 封单额(万) (必须 > 0 才是有效封单，0/-- 沉底)
        elif col_idx == 7:
            amt = _safe_float(r.get("seal_amount_wan", 0.0))
            if amt > 0.0:
                return (0, -amt if is_descending else amt)
            return (1, 0.0)

        # 8. 封流比% (必须 > 0 才是有效数据，0/-- 沉底)
        elif col_idx == 8:
            sc = _safe_float(r.get("seal_to_circ_ratio", 0.0))
            if sc > 0.0:
                return (0, -sc if is_descending else sc)
            return (1, 0.0)

        # 9. 封成比% (必须 > 0 才是有效数据，0/-- 沉底)
        elif col_idx == 9:
            sv = _safe_float(r.get("seal_to_vol_ratio", 0.0))
            if sv > 0.0:
                return (0, -sv if is_descending else sv)
            return (1, 0.0)

        # 10. 换手% (必须 0 < turnover <= 100)
        elif col_idx == 10:
            t = extract_turnover_rate(r)
            if 0.0 < t <= 100.0:
                return (0, -t if is_descending else t)
            return (1, 0.0)

        # 11. 量比 (必须 > 0)
        elif col_idx == 11:
            vr = _safe_float(r.get("vol_ratio", 0.0))
            if vr > 0.0:
                return (0, -vr if is_descending else vr)
            return (1, 0.0)

        # 12. 成交额(亿) (必须 > 0)
        elif col_idx == 12:
            a_yi = _safe_float(r.get("amount_yi", 0.0))
            if a_yi > 0.0:
                return (0, -a_yi if is_descending else a_yi)
            return (1, 0.0)

        # 13. 距今% (计算从历史交易日价格距今的累计涨跌幅，允许正负，有数值即为有效数据)
        elif col_idx == 13:
            v = r.get("since_pct", None)
            if v is not None and str(v).strip() not in ("", "-", "--", "None", "nan"):
                f_v = _safe_float(v, 0.0)
                return (0, -f_v if is_descending else f_v)
            return (1, 0.0)

        # 14. DFF
        elif col_idx == 14:
            v = r.get("dff", None)
            if v is not None and str(v).strip() not in ("", "-", "--", "None", "nan"):
                f_v = _safe_float(v, 0.0)
                return (0, -f_v if is_descending else f_v)
            return (1, 0.0)

        # 15. Rank 列 (1 <= rank <= 9999 为有效全市场排名，越小越强)
        elif col_idx == 15:
            rk = _safe_int(r.get("rank", r.get("Rank", 0)), 0)
            if rk > 0:
                return (0, float(rk) if is_descending else -float(rk))
            return (1, 99999.0)

        # 16. DFF2
        elif col_idx == 16:
            v = r.get("dff2", None)
            if v is not None and str(v).strip() not in ("", "-", "--", "None", "nan"):
                f_v = _safe_float(v, 0.0)
                return (0, -f_v if is_descending else f_v)
            return (1, 0.0)

        # 17. DFF3
        elif col_idx == 17:
            v = r.get("dff3", None)
            if v is not None and str(v).strip() not in ("", "-", "--", "None", "nan"):
                f_v = _safe_float(v, 0.0)
                return (0, -f_v if is_descending else f_v)
            return (1, 0.0)

        # 18. 大盘偏离 (rs_val / topR)
        elif col_idx == 18:
            v = r.get("rs_val", r.get("topR", None))
            if v is not None and str(v).strip() not in ("", "-", "--", "None", "nan"):
                f_v = _safe_float(v, 0.0)
                return (0, -f_v if is_descending else f_v)
            return (1, 0.0)

        # 19. 市场共振
        elif col_idx == 19:
            res = str(r.get("resonance", "")).strip()
            if res and res not in ("--", "-", "None"):
                res_map = {"大盘共振": 3, "逆市抗跌": 2, "同步整理": 1, "同步走弱": 0}
                res_w = res_map.get(res, 1)
                if is_descending:
                    return (0, -res_w, SortKeyStr(res, True))
                else:
                    return (0, res_w, SortKeyStr(res, False))
            return (1, 0, SortKeyStr("", is_descending))

        # 20. ch_bc2
        elif col_idx == 20:
            v = r.get("ch_bc2", None)
            if v is not None and str(v).strip() not in ("", "-", "--", "None", "nan"):
                f_v = _safe_float(v, 0.0)
                return (0, -f_v if is_descending else f_v)
            return (1, 0.0)

        # 扩展列或末尾所属板块
        else:
            extra_idx = col_idx - 21
            if hasattr(self, "extra_cols") and 0 <= extra_idx < len(self.extra_cols):
                ec_name = self.extra_cols[extra_idx]
                extras = r.get("extra_cols", {})
                raw_e = extras.get(ec_name, None)
                if raw_e is not None and str(raw_e).strip() not in ("", "-", "--", "None", "nan"):
                    try:
                        f_e = float(raw_e)
                        return (0, -f_e if is_descending else f_e)
                    except (ValueError, TypeError):
                        s_e = str(raw_e).strip()
                        return (0, SortKeyStr(s_e, is_descending))
                return (1, 0.0)
            cat = str(r.get("category", "")).strip()
            if cat and cat not in ("--", "-", "None"):
                return (0, SortKeyStr(cat, is_descending))
            return (1, SortKeyStr("", is_descending))

    def _apply_multi_level_sort(self, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        【主 -> 从 -> 次 严格复合元组级联排序引擎】
        100% 对齐赛马面板的排序铁律：
        1. 重点关注/自选标的 (⭐) 永远第一优先级绝对置顶；
        2. 🔴[主]排序 绝对主导整个列表，从/次级排序仅在主排序列相等的分组内生效，绝不可能打乱主排序！
        3. 🟡[从]排序 仅在主排序相等时生效；
        4. 🟢[次]排序 仅在从排序相等时生效；
        5. 任何无数据/占位符/--/0封单/0连板的标的，在任何排序下均强制沉底在列表最下方！
        """
        if not records:
            return records

        fav_stocks = self.fav_manager.get_favorite_stocks() if hasattr(self, 'fav_manager') and self.fav_manager else set()

        # 收集生效的层级配置：[(col_idx, is_descending)]
        levels = []
        bound_cols = set()

        # 1. 🔴[主]排序 Level 1
        if self.sort_level1_col is not None:
            is_desc = not self.sort_level1_asc
            levels.append((self.sort_level1_col, is_desc))
            bound_cols.add(self.sort_level1_col)

        # 2. 🟡[从]排序 Level 2
        if self.sort_level2_col is not None:
            is_desc = not self.sort_level2_asc
            levels.append((self.sort_level2_col, is_desc))
            bound_cols.add(self.sort_level2_col)

        # 3. 🟢[次]排序 Level 3
        if self.sort_level3_col is not None:
            is_desc = not self.sort_level3_asc
            levels.append((self.sort_level3_col, is_desc))
            bound_cols.add(self.sort_level3_col)

        # 4. 临时单列后缀排序 (若未在 L1~L3 中绑定)
        if self._sort_col is not None and self._sort_col not in bound_cols:
            is_desc = (self._sort_order == Qt.SortOrder.DescendingOrder)
            levels.append((self._sort_col, is_desc))

        if not levels and not fav_stocks:
            return records

        def compound_sort_key(r: Dict[str, Any]) -> tuple:
            code = str(r.get("code", "")).zfill(6)
            # 👑 重点关注标的拥有第一优先级绝对置顶特权 (0: 重点关注, 1: 普通项)
            fav_rank = 0 if code in fav_stocks else 1

            subkeys = []
            for col_idx, is_desc in levels:
                subkeys.append(self._make_column_subkey(r, col_idx, is_desc))

            # 默认级联兜底（保证相同排序列内部按量化梯队与质量强度严格对齐，破红线加速/竞价破顶/双加速绝对优先）
            # 1. 梯队分类权重 (降序: 空间高度龙 > 竞价破顶/破红线主升 > 连板接力 > 首板)
            tier_subkey = self._make_column_subkey(r, 5, True)
            # 2. 连板数 (降序)
            board_subkey = self._make_column_subkey(r, 4, True)
            # 3. 形态与质量评分 (降序: 绝对量化得分对齐龙头突击)
            quality_subkey = self._make_column_subkey(r, 6, True)
            # 4. 涨幅% (降序)
            pct_subkey = self._make_column_subkey(r, 3, True)
            # 5. 封流比% (降序)
            seal_circ_subkey = self._make_column_subkey(r, 8, True)
            # 6. 代码 (升序)
            code_subkey = (0, code)

            return (fav_rank, *subkeys, tier_subkey, board_subkey, quality_subkey, pct_subkey, seal_circ_subkey, code_subkey)

        data_copy = list(records)
        data_copy.sort(key=compound_sort_key)
        return data_copy

    def _compute_since_pct_for_records(self, records: List[Dict[str, Any]]):
        """
        当选择历史回溯且不是最近交易日时，计算各标的从历史价格距今的最新涨跌幅并注入 record['since_pct']。
        若非历史回溯或为最近交易日，清理 since_pct 为 None。

        ⚡ 极限性能优化 (2026-09-11):
        - 主线程只读 df/缓存，0 网络 IO
        - missing_codes 的 TDX 拉取完全移入后台线程，完成后 QTimer.singleShot 触发局部刷新
        """
        active_date = self._get_active_history_date_if_not_latest()
        if not active_date or not records:
            for r in records:
                r["since_pct"] = None
            return

        # 准备提取最新现价
        df = self.current_df
        df_indexed = None
        if df is not None and not df.empty:
            if 'code' in df.columns and df.index.name != 'code':
                try:
                    df_indexed = df.set_index('code')
                except Exception:
                    df_indexed = df
            else:
                df_indexed = df

        now_t = time.time()
        missing_codes = []

        # 1. 优先从 df / 本地价格缓存中获取最新价格（主线程，零阻塞）
        for r in records:
            code = str(r.get("code", "")).zfill(6)
            hist_p = _safe_float(r.get("price", 0.0))
            if hist_p <= 0.0:
                r["since_pct"] = None
                continue

            now_p = 0.0
            # 尝试从 df 获取
            if df_indexed is not None and code in df_indexed.index:
                try:
                    row = df_indexed.loc[code]
                    if isinstance(row, pd.DataFrame):
                        row = row.iloc[0]
                    now_p = _safe_float(row.get("trade", row.get("close", row.get("price", 0.0))))
                except Exception:
                    now_p = 0.0

            # 尝试从内存 TTL 缓存获取
            if now_p <= 0.0 and hasattr(self, "_latest_price_cache"):
                cached = self._latest_price_cache.get(code)
                if cached:
                    c_p, c_ts = cached
                    if now_t - c_ts < 120.0 and c_p > 0.0:
                        now_p = c_p

            if now_p > 0.0:
                since_pct = ((now_p - hist_p) / hist_p) * 100.0
                r["since_pct"] = since_pct
                if hasattr(self, "_latest_price_cache"):
                    self._latest_price_cache[code] = (now_p, now_t)
            else:
                missing_codes.append(code)
                r["since_pct"] = None  # 先用 None 渲染，后台拉取后刷新

        # 2. 对缺失的标的，后台线程拉取 TDX（不阻塞主线程！）
        if missing_codes and not getattr(self, '_since_pct_bg_busy', False):
            self._since_pct_bg_busy = True
            _records_ref = records  # 注意：list 引用，后台可写入
            _missing = list(missing_codes)
            _price_cache = getattr(self, '_latest_price_cache', {})
            _now_t = now_t

            def _bg_fetch_prices():
                try:
                    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                    fetcher = TDXRealtimeFetcher.get_instance()
                    quotes = fetcher.get_security_quotes_safe(_missing)
                    price_map = {}
                    for q in quotes:
                        c_q = str(q.get("code", "")).zfill(6)
                        p_q = _safe_float(q.get("price", q.get("last_close", 0.0)))
                        if p_q > 0.0:
                            price_map[c_q] = p_q
                            _price_cache[c_q] = (p_q, _now_t)

                    if price_map:
                        for r in _records_ref:
                            code = str(r.get("code", "")).zfill(6)
                            if code in price_map:
                                hist_p = _safe_float(r.get("price", 0.0))
                                now_p = price_map[code]
                                if hist_p > 0.0 and now_p > 0.0:
                                    r["since_pct"] = ((now_p - hist_p) / hist_p) * 100.0

                        # 后台拉取完成，触发主线程局部刷新 (Qt 跨线程信号)
                        self.since_pct_done_signal.emit()

                except Exception as e:
                    logger.debug(f"批量获取最新价计算距今涨幅异常(后台): {e}")
                finally:
                    self._since_pct_bg_busy = False

            threading.Thread(target=_bg_fetch_prices, daemon=True, name="SincePctBgFetcher").start()

    def _refresh_since_pct_columns(self) -> None:
        """后台拉取距今涨幅完成后，局部更新表格中的 since_pct 列（不重建整表）"""
        try:
            if not hasattr(self, 'current_records') or not self.current_records:
                return
            # 找 since_pct 列的列索引（固定列序中寻找"距今涨跌"）
            since_pct_col_idx = -1
            for ci in range(self.table.columnCount()):
                header_item = self.table.horizontalHeaderItem(ci)
                if header_item and "距今" in header_item.text():
                    since_pct_col_idx = ci
                    break
            if since_pct_col_idx < 0:
                return

            code_col_idx = 0  # 代码列在第 0 列
            for row_idx in range(self.table.rowCount()):
                code_item = self.table.item(row_idx, code_col_idx)
                if not code_item:
                    continue
                code = str(code_item.text()).strip().zfill(6)
                # 找对应 record
                rec = next((r for r in self.current_records if str(r.get("code", "")).zfill(6) == code), None)
                if rec is None:
                    continue
                since_pct = rec.get("since_pct")
                if since_pct is None:
                    continue
                cell_item = self.table.item(row_idx, since_pct_col_idx)
                sign = "+" if since_pct >= 0 else ""
                text = f"{sign}{since_pct:.2f}%"
                color = QColor(COLOR_UP) if since_pct >= 0 else QColor(COLOR_DOWN)
                if cell_item:
                    cell_item.setText(text)
                    cell_item.setForeground(QBrush(color))
                else:
                    new_item = QTableWidgetItem(text)
                    new_item.setForeground(QBrush(color))
                    self.table.setItem(row_idx, since_pct_col_idx, new_item)
        except Exception as _e:
            logger.debug(f"[DailyLimitUp] _refresh_since_pct_columns 异常: {_e}")



    def _on_time_slice_changed(self, text: str):
        """用户切换盘中时间片生命周期选项：自动持久化并触发过滤"""
        if text and not getattr(self, '_restoring_time_slice', False):
            try:
                save_config_node("daily_limitup_time_slice", str(text).strip())
            except Exception as e:
                logger.debug(f"持久化天梯时间片配置异常: {e}")
        self._apply_filter()

    def _apply_filter(self):
        """【三维精准分拣】联合时间片生命周期、梯队分类与搜索文本进行实时原位过滤"""
        if not hasattr(self, "current_records") or not self.current_records:
            self._populate_table_rows([])
            is_hist_diff = bool(self._get_active_history_date_if_not_latest())
            if getattr(self, "is_narrow_mode", False):
                self.table.setColumnHidden(13, True)
            else:
                self.table.setColumnHidden(13, not is_hist_diff)
            return

        # 🎯 若处于历史回溯且非最近交易日，动态计算距今累计涨跌幅
        self._compute_since_pct_for_records(self.current_records)

        raw_slice = self.combo_time_slice.currentText() if hasattr(self, "combo_time_slice") else "⚡ 自动实盘跟随"
        if getattr(self, "current_mode", "TODAY") in ("HISTORY", "3D", "5D", "10D", "LADDER") and "自动实盘跟随" in raw_slice:
            # 历史回溯与多日天梯模式下，若选择自动实盘跟随，默认展示全量数据，不应受当前本地时钟截断
            time_slice = "⏱️ 全天全时段"
        elif "全天全时段" in raw_slice:

            # 用户明确选择【全天全时段】时，锁定全量展示，绝不自动切换
            time_slice = "⏱️ 全天全时段"
        elif "自动实盘跟随" in raw_slice:
            # 自动根据当前实盘本地/A股时钟切换对应时间片动能
            from ats.limit_up_engine import get_live_time_slice_name
            time_slice = get_live_time_slice_name()
        else:
            time_slice = raw_slice

        tier_filter = self.combo_tier_filter.currentText() if hasattr(self, "combo_tier_filter") else "全部梯队"
        edit_widget = getattr(self, "search_edit", getattr(self, "edit_search", None))
        kw = edit_widget.text().strip().lower() if edit_widget else ""
        fav_only = self.btn_fav_filter.isChecked() if hasattr(self, "btn_fav_filter") else False
        fav_set = self.fav_manager.get_favorite_stocks() if (fav_only and hasattr(self, 'fav_manager') and self.fav_manager) else set()

        filtered = []
        for r in self.current_records:
            code = str(r.get("code", "")).zfill(6)

            # 0. 自选股快速过滤
            if fav_only and code not in fav_set:
                continue

            # 0.1 今日涨停视图默认仅展示真实涨停标的 (避免 7%+ 非涨停大阳线/炸板股混入导致数量与 KPI 涨停家数不一致)
            if (
                getattr(self, "current_mode", "TODAY") == "TODAY"
                and not self.active_kpi_filters
                and tier_filter not in ("大阳冲板未封", "💔 炸板未回封")
            ):
                if not bool(r.get("is_limit_up", False)):
                    continue

            # 1. 关键词搜索
            if kw:
                c = code.lower()
                n = str(r.get("name", "")).lower()
                cat = str(r.get("category", "")).lower()
                if kw not in c and kw not in n and kw not in cat:
                    continue

            # 2. 🎯 KPI 卡片交互点选过滤 (支持 涨停 ZT、连板 LADDER、炸板 BROKEN 单选与多选组合)
            if self.active_kpi_filters:
                kpi_matched = False
                tier_tag = str(r.get("tier_tag", ""))
                is_broken = bool(r.get("is_broken", False)) or ("炸板" in tier_tag) or ("冲板未封" in tier_tag) or ("未回封" in tier_tag)
                is_zt = (bool(r.get("is_limit_up", False)) or _safe_float(r.get("pct", 0.0)) >= 9.5) and not is_broken
                consecutive = _safe_int(r.get("consecutive_boards", r.get("max_consecutive", 1)))
                is_ladder = (consecutive >= 2) or ("连板" in tier_tag) or ("空间" in tier_tag) or ("加速" in tier_tag)

                if "ZT" in self.active_kpi_filters and (is_zt or ("首板" in tier_tag and not is_broken) or (is_ladder and is_zt)):
                    kpi_matched = True
                if "LADDER" in self.active_kpi_filters and is_ladder:
                    kpi_matched = True
                if "BROKEN" in self.active_kpi_filters and is_broken:
                    kpi_matched = True

                if not kpi_matched:
                    continue

            # 3. 梯队与开盘形态过滤
            if tier_filter != "全部梯队":
                tag = str(r.get("tier_tag", ""))
                p_tag = str(r.get("pattern_tag", ""))
                p_desc = str(r.get("pattern_desc", ""))
                p_type = str(r.get("pattern_type", ""))

                matched = False
                if tier_filter in tag or tier_filter in p_tag or tier_filter in p_desc:
                    matched = True
                elif tier_filter == "🌅 开盘起点与跃迁" and (r.get("is_bubble_hit", False) or "跃迁" in p_tag or "低开" in p_tag or "高开" in p_tag):
                    matched = True
                elif "低开高走" in tier_filter and ("低开高走" in tag or "低开高走" in p_tag or p_type == "LOW_OPEN_HIGH_CLIMB"):
                    matched = True
                elif "高开放量" in tier_filter and ("高开" in tag or "高开" in p_tag or p_type == "HIGH_OPEN_CONSOLIDATION"):
                    matched = True
                elif "步步高升" in tier_filter and ("步步高升" in tag or "步步高升" in p_tag or p_type == "STEP_BUBBLE_UP"):
                    matched = True
                elif "平开" in tier_filter and ("平开" in tag or "平开" in p_tag or p_type == "FLAT_OPEN_SPARK"):
                    matched = True
                elif "高开低走" in tier_filter and ("高开低走" in tag or "高开低走" in p_tag or p_type == "HIGH_OPEN_DROP"):
                    matched = True

                if not matched:
                    continue

            # 3. ⏱️ 盘中时间片生命周期过滤 (全天全时段、多日模式或激活 KPI 过滤时跳过过滤，确保天梯与 KPI 标的 100% 完整展示)
            if "全天全时段" in time_slice or self.active_kpi_filters or getattr(self, "current_mode", "TODAY") in ("3D", "5D", "10D", "LADDER"):
                pass
            elif "黄金定龙" in time_slice or "早盘进攻" in time_slice:
                # 09:30~10:00 黄金定龙期标的
                t_phase = str(r.get("time_phase", ""))
                is_zt = r.get("is_limit_up", False)
                pct = _safe_float(r.get("pct", 0.0))
                if "黄金定龙" not in t_phase and "早盘进攻" not in t_phase and not is_zt and pct < 7.0:
                    continue
            elif "分歧低吸" in time_slice or "盘中定型" in time_slice:
                # 10:00~11:30 分歧回踩低吸标的 (真实涨停标的与大涨标的直接放行展示)
                is_zt = bool(r.get("is_limit_up", False)) or (_safe_float(r.get("pct", 0.0)) >= 9.5)
                stage = str(r.get("entry_stage", ""))
                is_supp = r.get("is_support_bounce", False)
                if not is_zt and "低吸" not in stage and "潜伏" not in stage and not is_supp:
                    continue
            elif "午后助攻" in time_slice or "午盘接力" in time_slice:
                is_zt = bool(r.get("is_limit_up", False)) or (_safe_float(r.get("pct", 0.0)) >= 9.5)
                t_phase = str(r.get("time_phase", ""))
                stage = str(r.get("entry_stage", ""))
                if not is_zt and "午后" not in t_phase and "午盘" not in t_phase and "点火" not in stage and "先锋" not in stage:
                    continue
            elif "尾盘诱多" in time_slice:
                # 尾盘脉冲高危标的
                is_zt = bool(r.get("is_limit_up", False)) or (_safe_float(r.get("pct", 0.0)) >= 9.5)
                stage = str(r.get("entry_stage", ""))
                tier = str(r.get("tier_tag", ""))
                if not is_zt and "尾盘" not in stage and "尾盘" not in tier and not r.get("is_broken", False):
                    continue
            elif "尾盘定盘" in time_slice or "尾盘回封" in time_slice:
                if not r.get("is_limit_up", False):
                    continue

            filtered.append(r)

        # 🎯 策略公式过滤 (若开启且存在有效公式)
        total_before_strat = len(filtered)
        query_expr = self._get_active_query_expr()
        is_strat_on = getattr(self, 'filter_enabled', False) and bool(query_expr)
        if is_strat_on:
            filtered = self._filter_records_by_query(filtered, query_expr)

        # 4. 多级排序引擎：主 -> 从 -> 次 级联复合排序（无数据标的永远强制沉底，重点关注标的绝对置顶）
        if getattr(self, "sort_level1_col", None) is not None or getattr(self, "sort_level2_col", None) is not None or getattr(self, "sort_level3_col", None) is not None or getattr(self, "_sort_col", None) is not None:
            filtered = self._apply_multi_level_sort(filtered)
        else:
            all_favs = self.fav_manager.get_favorite_stocks() if hasattr(self, 'fav_manager') and self.fav_manager else set()
            if "全天全时段" not in time_slice:
                filtered.sort(key=lambda x: (
                    0 if str(x.get("code", "")).zfill(6) in all_favs else 1,
                    0 if x.get("is_dual_accel") else (1 if (x.get("is_open_low_accel") or x.get("is_gap_accel")) else 2),
                    -_safe_float(x.get("momentum_score", 0.0)),
                    _safe_float(x.get("low_diff_pct", 999.0), 999.0),
                    -_safe_int(x.get("consecutive_boards", 1)),
                    -_safe_float(x.get("seal_to_circ_ratio", 0.0)),
                    -_safe_float(x.get("pct", 0.0))
                ))
            elif all_favs or any(x.get("is_dual_accel") for x in filtered):
                filtered.sort(key=lambda x: (
                    0 if str(x.get("code", "")).zfill(6) in all_favs else 1,
                    0 if x.get("is_dual_accel") else (1 if (x.get("is_open_low_accel") or x.get("is_gap_accel")) else 2),
                    -_safe_float(x.get("momentum_score", 0.0)),
                    _safe_float(x.get("low_diff_pct", 999.0), 999.0)
                ))

        self._populate_table_rows(filtered)
        top_focus_cnt = min(5, len(filtered))
        kpi_tag_desc = ""
        if self.active_kpi_filters:
            kpi_names = []
            if "ZT" in self.active_kpi_filters: kpi_names.append("涨停")
            if "LADDER" in self.active_kpi_filters: kpi_names.append("连板")
            if "BROKEN" in self.active_kpi_filters: kpi_names.append("炸板")
            kpi_tag_desc = f"🎯 KPI卡片【{'+'.join(kpi_names)}】 "
        fav_set_now = self.fav_manager.get_favorite_stocks() if hasattr(self, 'fav_manager') and self.fav_manager else set()
        fav_cnt = sum(1 for r in filtered if str(r.get("code", "")).zfill(6) in fav_set_now)
        fav_str = f" ⭐关注: {fav_cnt} |" if fav_cnt > 0 else ""

        # 🚀 顶部标题栏动态展示当前模式与标的总计 (与涨跌分布个股明细完全同构: 共 X 只)
        mode_names = {
            "TODAY": "今日涨停",
            "BUBBLE": "起点雷达",
            "RADAR": "盘中上车雷达",
            "3D": "3日强势",
            "5D": "5日强势",
            "10D": "10日强势",
            "LADDER": "连板天梯",
            "HISTORY": f"历史回溯·{getattr(self, 'selected_history_date', '')}"
        }
        mode_str = mode_names.get(self.current_mode, self.current_mode)
        tot_cnt = len(filtered)
        base_title = "🔥 每日涨停分析与强势股天梯 (Limit-Up & Multi-Day Momentum)"

        self.lbl_status.setText(f"{kpi_tag_desc}数据已过滤:{fav_str} 视图【{self.current_mode}】时间片【{time_slice}】精选 Top {top_focus_cnt} / 共 {tot_cnt} 只")

        if hasattr(self, 'lbl_filter_info') and self.lbl_filter_info:
            if is_strat_on:
                self.lbl_filter_info.setText(f"(过滤后: {tot_cnt} 只 / 共 {total_before_strat} 只)")
            else:
                self.lbl_filter_info.setText("")

        if is_strat_on:
            self.setWindowTitle(f"{base_title} | 【{mode_str}】 (过滤后 {tot_cnt} 只 / 共 {total_before_strat} 只) [🎯策略过滤]")
        else:
            self.setWindowTitle(f"{base_title} | 【{mode_str}】 (共 {tot_cnt} 只)")

        self._update_time_label()

        if hasattr(self, 'btn_kpi_total'):
            self.btn_kpi_total.setText(f"📋 总计: {tot_cnt} 家")

        # 🚀 历史回溯模式且非最近交易日时动态展示“距今%”列 (索引13)
        is_hist_diff = bool(self._get_active_history_date_if_not_latest())
        if getattr(self, "is_narrow_mode", False):
            self.table.setColumnHidden(13, True)
        else:
            self.table.setColumnHidden(13, not is_hist_diff)

        # 🔔 自动触发时间片重点标的与大盘退潮雪崩语音弹窗通知 (精选 3-5 个)
        self._check_and_notify_slice_highlights(filtered, time_slice)

    def _load_voice_alert_enabled(self) -> bool:
        try:
            if os.path.exists(WINDOW_CONFIG_FILE):
                with _CONFIG_FILE_LOCK:
                    with open(WINDOW_CONFIG_FILE, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        return data.get("daily_limit_up_dialog", {}).get("voice_alert_enabled", True)
        except Exception:
            pass
        return True

    def _save_voice_alert_enabled(self, enabled: bool):
        try:
            from ats.ui.styles import save_config_nested_nodes
            if not save_config_nested_nodes("daily_limit_up_dialog", {"voice_alert_enabled": enabled}, WINDOW_CONFIG_FILE):
                logger.warning("Save voice_alert_enabled failed")
        except Exception as e:
            logger.debug(f"Save voice_alert_enabled failed: {e}")

    def _toggle_voice_alert(self):
        self.is_voice_alert_enabled = not self.is_voice_alert_enabled
        self._save_voice_alert_enabled(self.is_voice_alert_enabled)
        self._update_voice_btn_style()
        status_text = "开启" if self.is_voice_alert_enabled else "关闭"
        self.lbl_status.setText(f"🔔 语音与弹窗预警已【{status_text}】 ({time.strftime('%H:%M:%S')})")

    def _update_voice_btn_style(self):
        if not hasattr(self, 'btn_voice_alert'):
            return
        if self.is_voice_alert_enabled:
            self.btn_voice_alert.setText("🟢 语音预警")
            self.btn_voice_alert.setStyleSheet("""
                QPushButton {
                    background-color: #102a1e;
                    color: #00ff88;
                    font-weight: bold;
                    font-size: 9.5pt;
                    border: 1px solid #00cc66;
                    border-radius: 4px;
                    padding: 3px 8px;
                }
                QPushButton:hover {
                    background-color: #00cc66;
                    color: #ffffff;
                }
            """)
        else:
            self.btn_voice_alert.setText("⚪ 语音静音")
            self.btn_voice_alert.setStyleSheet("""
                QPushButton {
                    background-color: #24242e;
                    color: #8e8e93;
                    font-weight: bold;
                    font-size: 9.5pt;
                    border: 1px solid #444455;
                    border-radius: 4px;
                    padding: 3px 8px;
                }
                QPushButton:hover {
                    background-color: #333344;
                    color: #ffffff;
                }
            """)

    def locate_stock_in_table(self, code: str, auto_popup: bool = False, reason: str = ""):
        """【全端联动定位】在表格中高亮并居中滚动到指定股票代码，同时在状态栏显示信号来源"""
        if not code or not hasattr(self, 'table'):
            return
        c = str(code).strip().zfill(6)
        for row in range(self.table.rowCount()):
            code_item = self.table.item(row, 0)
            if code_item and code_item.text().strip().zfill(6) == c:
                self.table.selectRow(row)
                self.table.scrollToItem(code_item, QAbstractItemView.ScrollHint.PositionAtCenter)
                name_item = self.table.item(row, 1)
                n = name_item.text().strip() if name_item else c
                if reason:
                    self.lbl_status.setText(f"🎯 点击弹窗来源: 【{n}({c})】 {reason} ({time.strftime('%H:%M:%S')})")
                else:
                    self.lbl_status.setText(f"🎯 已自动定位信号标的: {n}({c}) ({time.strftime('%H:%M:%S')})")
                self._broadcast_link_stock(c, n)
                if auto_popup:
                    if hasattr(self, 'isMinimized') and self.isMinimized():
                        self.showNormal()
                    if hasattr(self, 'isHidden') and self.isHidden():
                        self.show()
                    self.show()
                    self.raise_()
                    self.activateWindow()
                break

    def _check_and_notify_ladder_highlights(self, filtered_records: List[Dict[str, Any]], time_slice: str = ""):
        """连板天梯重点标的环形轮动通知别名"""
        if not hasattr(self, "_ladder_notify_seq"):
            self._ladder_notify_seq = 0
        self._ladder_notify_seq += 1
        ts = time_slice or f"SLOT_{time.time()}_{self._ladder_notify_seq}"
        return self._check_and_notify_slice_highlights(filtered_records, ts)

    def _check_and_notify_slice_highlights(self, filtered_records: List[Dict[str, Any]], time_slice: str):
        """【时间片重点标的异动通知：采用环形游标轮动与单股冷却机制依次推送核心龙头标的】"""
        if not getattr(self, "is_voice_alert_enabled", True):
            return

        last_slice = getattr(self, "_last_notified_time_slice", None)
        if time_slice == last_slice:
            return
        self._last_notified_time_slice = time_slice

        try:
            from ats.alert_notifier import AlertNotifier
            notifier = AlertNotifier.get_instance()
        except Exception:
            return

        if not filtered_records:
            return

        if not hasattr(self, "_notify_slice_cd"):
            self._notify_slice_cd: Dict[str, float] = {}
        if not hasattr(self, "_ladder_rotation_cursor"):
            self._ladder_rotation_cursor: int = 0
        now_ts = time.time()
        CD_SECS = 600.0  # 单股天梯轮动冷却周期：10分钟 (600秒)

        # 1. 收集达标天梯优质标的 (未炸板，双加速优先，其次动能评分 >= 88.0 核心标的)
        dual_cands = [r for r in filtered_records if r.get("is_dual_accel") and not r.get("is_broken", False)]
        other_cands = []
        for r in filtered_records:
            if r.get("is_dual_accel") or r.get("is_broken", False):
                continue
            score = _safe_float(r.get("momentum_score", 0.0))
            if score >= 88.0:
                other_cands.append(r)

        pool = (dual_cands + other_cands)[:12]
        if not pool:
            return

        selected_cand = None
        selected_idx = -1
        n_cands = len(pool)

        # 2. 环形游标轮询扫描 (Round-Robin Scan)：
        for step in range(n_cands):
            curr_idx = (self._ladder_rotation_cursor + step) % n_cands
            cand = pool[curr_idx]
            c = str(cand.get("code", "")).zfill(6)
            last_cd = self._notify_slice_cd.get(c, 0.0)

            if (now_ts - last_cd) >= CD_SECS:
                selected_cand = cand
                selected_idx = curr_idx
                break

        if selected_cand is None:
            return

        # 3. 推进游标并记录该股冷却
        self._ladder_rotation_cursor = (selected_idx + 1) % n_cands
        c = str(selected_cand.get("code", "")).zfill(6)
        self._notify_slice_cd[c] = now_ts

        n = str(selected_cand.get("name", c))
        score = _safe_float(selected_cand.get("momentum_score", 88.0))
        tier = str(selected_cand.get("tier_tag", ""))
        desc = str(selected_cand.get("pattern_desc", ""))
        pct_txt = f"{_safe_float(selected_cand.get('pct', 0.0)):+.1f}%"

        reason = f"{tier} | {desc} | 涨幅{pct_txt}"
        al_grad = 0
        al_sources: tuple = ()
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            al = CatcherAlignmentEngine.get_instance().get_stock_alignment(c)
            if al:
                al_grad = int(al.get("gradient") or 0)
                al_sources = tuple(al.get("sources_seen") or ())
                if al.get("resonance_count", 0) >= 2:
                    reason += f" | 多维:{al.get('resonance_badge')}({al.get('gradient_label')}) 跟踪{al.get('days_tracked', 1)}日浮盈{al.get('cum_return_pct', 0):+.1f}%"
                if int(al.get("ebb_level") or 0) >= 1:
                    reason += f" | 警示:{al.get('ebb_label')}"
                v3_b = CatcherAlignmentEngine.get_instance().get_v3_linkage_badge(c)
                if v3_b.get("kinetic_tag"):
                    reason += f" | V3:{v3_b['short_badge']}"
        except Exception:
            pass
        try:
            from ats.signal_convergence_hub import SignalCandidate, SignalConvergenceHub
            pct_v = _safe_float(selected_cand.get("pct", 0.0))
            px_v = _safe_float(selected_cand.get("price", 0.0))
            vb_v = _safe_float(selected_cand.get("vwap_dev_pct", selected_cand.get("vwap_bias", 0.0)))
            vr_v = _safe_float(selected_cand.get("vol_ratio", selected_cand.get("volume_ratio", 0.0)))
            amt_v = _safe_float(selected_cand.get("amount", 0.0))
            is_sealed = bool(selected_cand.get("is_zt", False) and not selected_cand.get("is_broken", False))
            dec = SignalConvergenceHub.get_instance().evaluate_and_admit(
                SignalCandidate(
                    code=c,
                    name=n,
                    source="每日天梯",
                    direction="BUY",
                    signal_kind=str(tier or "LADDER_HIGH"),
                    reason=reason,
                    raw_score=score,
                    price=px_v,
                    day_pct=pct_v,
                    vwap_bias_pct=vb_v,
                    vol_ratio=vr_v,
                    amount_yuan=amt_v,
                    is_sealed_limit=is_sealed,
                    is_open_low=("光脚" in desc or "一字" in desc),
                    gradient=al_grad,
                    resonance_sources=al_sources,
                    route_id=f"每日天梯:{tier or 'LADDER'}",
                    ts=now_ts,
                    owner="ats",
                )
            )
            if not dec.admit:
                _rec_fn = getattr(notifier, "_record_alert_event", None)
                if callable(_rec_fn):
                    _rec_fn(
                        {"code": c, "name": n, "reason": reason, "score": score, "source": "每日天梯", "ts": now_ts, "price": px_v, "day_pct": pct_v},
                        dec.decision_code or "HOLD_IN_POOL",
                    )
                return
            if dec.merged_reason:
                reason = dec.merged_reason
        except Exception:
            pass
        _tel = {
            "price": _safe_float(selected_cand.get("price", 0.0)),
            "day_pct": _safe_float(selected_cand.get("pct", 0.0)),
            "vb": _safe_float(selected_cand.get("vwap_dev_pct", selected_cand.get("vwap_bias", 0.0))),
            "vr": _safe_float(selected_cand.get("vol_ratio", selected_cand.get("volume_ratio", 0.0))),
            "g": al_grad,
            "ol": 1 if ("光脚" in desc or "一字" in desc) else 0,
        }
        notifier.notify_special_signal(code=c, name=n, reason=reason, score=score, parent=self, source="每日天梯", telemetry=_tel, pre_converged=True)

    def _toggle_kpi_filter(self, filter_key: str):
        """
        【🎯 KPI 卡片交互过滤】：
        点击卡片快速过滤对应重点信息（涨停、连板、炸板），支持多选组合，再次点击取消。
        自动记忆与恢复【自动实盘跟随】等时间片状态：
        - 激活 KPI 卡片时：自动记忆当前时间片选择（如【⚡ 自动实盘跟随】），并平滑切换为【⏱️ 全天全时段】，确保全量展示所有涨停/连板/炸板标的；
        - 全部取消 KPI 过滤时：自动恢复之前记忆的时间片状态（如恢复为【⚡ 自动实盘跟随】）。
        """
        was_empty = (len(self.active_kpi_filters) == 0)

        if filter_key in self.active_kpi_filters:
            self.active_kpi_filters.remove(filter_key)
        else:
            self.active_kpi_filters.add(filter_key)

        now_has_filter = (len(self.active_kpi_filters) > 0)

        # 1. 首次激活 KPI 过滤：记忆当前时间片选择，并平滑切换为【全天全时段】
        if was_empty and now_has_filter:
            if hasattr(self, 'combo_time_slice'):
                curr_slice = self.combo_time_slice.currentText()
                self._saved_time_slice_before_kpi = curr_slice
                if "全天全时段" not in curr_slice:
                    for idx in range(self.combo_time_slice.count()):
                        if "全天全时段" in self.combo_time_slice.itemText(idx):
                            self.combo_time_slice.blockSignals(True)
                            self.combo_time_slice.setCurrentIndex(idx)
                            self.combo_time_slice.blockSignals(False)
                            break

        # 2. 全部取消 KPI 过滤：自动平滑恢复先前记忆的时间片状态
        elif not now_has_filter and getattr(self, '_saved_time_slice_before_kpi', None):
            if hasattr(self, 'combo_time_slice'):
                saved_text = self._saved_time_slice_before_kpi
                for idx in range(self.combo_time_slice.count()):
                    if self.combo_time_slice.itemText(idx) == saved_text:
                        self.combo_time_slice.blockSignals(True)
                        self.combo_time_slice.setCurrentIndex(idx)
                        self.combo_time_slice.blockSignals(False)
                        break
            self._saved_time_slice_before_kpi = None

        self._update_kpi_styles()
        self._apply_filter()

    def _reset_all_filters(self):
        """【一键重置】点击顶部总计卡片：一键重置所有搜索、自选股过滤与 KPI 临时过滤，还原全量视图"""
        has_filter = bool(self.active_kpi_filters or (hasattr(self, 'edit_search') and self.edit_search.text().strip()) or (hasattr(self, 'btn_fav_filter') and self.btn_fav_filter.isChecked()))
        self.active_kpi_filters.clear()
        if getattr(self, '_saved_time_slice_before_kpi', None) and hasattr(self, 'combo_time_slice'):
            saved_text = self._saved_time_slice_before_kpi
            for idx in range(self.combo_time_slice.count()):
                if self.combo_time_slice.itemText(idx) == saved_text:
                    self.combo_time_slice.blockSignals(True)
                    self.combo_time_slice.setCurrentIndex(idx)
                    self.combo_time_slice.blockSignals(False)
                    break
            self._saved_time_slice_before_kpi = None

        self._update_kpi_styles()
        if hasattr(self, 'edit_search'):
            self.edit_search.blockSignals(True)
            self.edit_search.clear()
            self.edit_search.blockSignals(False)
        if hasattr(self, 'btn_fav_filter'):
            self.btn_fav_filter.blockSignals(True)
            self.btn_fav_filter.setChecked(False)
            self.btn_fav_filter.setStyleSheet(self._get_btn_style(False) if hasattr(self, '_get_btn_style') else "")
            self.btn_fav_filter.blockSignals(False)
        self._apply_filter()
        if has_filter:
            self.lbl_status.setText("✅ 已重置所有过滤条件，恢复全量标的展示")

    def _update_kpi_styles(self):
        """根据当前选中的 KPI 过滤状态动态更新卡片的高亮边框与视觉风格"""
        # 1. 涨停卡片
        if "ZT" in self.active_kpi_filters:
            self.btn_kpi_zt.setStyleSheet("""
                QPushButton {
                    background-color: #551414;
                    color: #ffffff;
                    border: 2px solid #ff3344;
                    border-radius: 4px;
                    padding: 3px 7px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #661818; }
            """)
        else:
            self.btn_kpi_zt.setStyleSheet("""
                QPushButton {
                    background-color: #241414;
                    color: #ff4444;
                    border: 1px solid #552222;
                    border-radius: 4px;
                    padding: 4px 8px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #331818; }
            """)

        # 2. 连板卡片
        if "LADDER" in self.active_kpi_filters:
            self.btn_kpi_ladder.setStyleSheet("""
                QPushButton {
                    background-color: #554414;
                    color: #ffffff;
                    border: 2px solid #ffd700;
                    border-radius: 4px;
                    padding: 3px 7px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #665518; }
            """)
        else:
            self.btn_kpi_ladder.setStyleSheet("""
                QPushButton {
                    background-color: #242014;
                    color: #ffd700;
                    border: 1px solid #554422;
                    border-radius: 4px;
                    padding: 4px 8px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #332b18; }
            """)

        # 3. 炸板卡片
        if "BROKEN" in self.active_kpi_filters:
            self.btn_kpi_broken.setStyleSheet("""
                QPushButton {
                    background-color: #552a14;
                    color: #ffffff;
                    border: 2px solid #ff9900;
                    border-radius: 4px;
                    padding: 3px 7px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #663318; }
            """)
        else:
            brk_cnt = getattr(self, "_last_broken_count", 0)
            rate = getattr(self, "_last_seal_rate", 100.0)
            if rate < 50.0 and brk_cnt >= 10:
                text_col = "#ff3344"
                border_col = "#662222"
            else:
                text_col = "#ff9900"
                border_col = "#553322"
            self.btn_kpi_broken.setStyleSheet(f"""
                QPushButton {{
                    background-color: #241a14;
                    color: {text_col};
                    border: 1px solid {border_col};
                    border-radius: 4px;
                    padding: 4px 8px;
                    font-weight: bold;
                }}
                QPushButton:hover {{ background-color: #332218; }}
            """)

    def _update_kpi_display(self, s: Dict[str, Any]):
        self._last_market_summary = s
        zt_cnt = s.get("zt_count", 0)
        max_b = s.get("max_boards", 0)
        multi_b = s.get("multi_boards_count", 0)
        brk_cnt = s.get("broken_count", 0)
        rate = s.get("seal_rate", 0.0)
        brk_rate = s.get("broken_rate", 0.0)
        total_att = s.get("total_attempts", 0)
        temp_val = s.get("market_temp", 50.0)
        avg_seal = s.get("avg_seal_circ_ratio", 0.0)
        tot_amt = s.get("total_seal_amount_yi", 0.0)
        leader = s.get("top_leader", "--")
        self.current_top_leader_code = s.get("top_leader_code", "")
        self.current_top_leader_name = s.get("top_leader_name", "")
        self._last_broken_count = brk_cnt
        self._last_seal_rate = rate
        self._last_broken_rate = brk_rate

        # 市场情绪与防猎状态
        s_phase = s.get("sentiment_phase", "⚖️ 均衡博弈期")
        s_defense = s.get("defense_status", "")
        is_avalanche = s.get("is_avalanche", False)
        up_cnt = s.get("up_cnt", 0)
        down_cnt = s.get("down_cnt", 0)
        limit_down_cnt = s.get("limit_down_cnt", 0)

        if up_cnt > 0 or down_cnt > 0:
            self.btn_kpi_zt.setText(f"🔴 涨停: {zt_cnt} 家 ({up_cnt}涨/{down_cnt}跌 | {temp_val:.1f}℃)")
        else:
            self.btn_kpi_zt.setText(f"🔴 涨停: {zt_cnt} 家")

        self.btn_kpi_ladder.setText(f"👑 连板: {multi_b} 家 (最高 {max_b} 板)")
        
        # 炸板率恶化时的防猎高亮警示 (严格基于真实炸板率与充分冲板样本，绝不用0样本误报100%炸板)
        if total_att >= 5 and brk_rate >= 35.0:
            self.btn_kpi_broken.setText(f"🚨 炸板: {brk_cnt} 家 (炸板率 {brk_rate:.1f}% 退潮高危!)")
        elif total_att > 0:
            self.btn_kpi_broken.setText(f"💥 炸板: {brk_cnt} 家 (封板率 {rate:.1f}%/炸板率 {brk_rate:.1f}%)")
        else:
            self.btn_kpi_broken.setText(f"💥 炸板: {brk_cnt} 家")

        self.lbl_kpi_seal.setText(f"💰 平均封流比: <b>{avg_seal:.2f}%</b> | 封单总额: <b>{tot_amt:.2f}</b> 亿")
        self._update_kpi_styles()
        
        btn_text = f"🏆 空间龙头: {leader}"
        if self.current_top_leader_code:
            btn_text += " ⚡"
        self.btn_top_leader.setText(btn_text)

        if is_avalanche:
            self.lbl_status.setStyleSheet("color: #ff3344; font-weight: bold; background-color: #330000; padding: 2px 6px; border-radius: 3px;")
            self.lbl_status.setText(f"🚨 触发全局防猎熔断: {s_defense}")
            # 触发退潮雪崩全局语音播报 (严格守卫：仅在盘中连续竞价时段播报，非交易时段/休市/盘后坚决静音)
            if getattr(self, "is_voice_alert_enabled", True):
                try:
                    from ats.tdx_realtime_fetcher import is_trading_time
                    is_trading, _ = is_trading_time()
                    if is_trading:
                        now_ts = time.time()
                        if now_ts - getattr(self, "_last_avalanche_voice_ts", 0.0) > 300.0:
                            self._last_avalanche_voice_ts = now_ts
                            from ats.alert_notifier import AlertNotifier
                            if total_att >= 5:
                                alert_msg = f"全市场退潮雪崩，市场温度{temp_val:.1f}℃，真实炸板率{brk_rate:.1f}%，下跌{down_cnt}家，注意防范回落风险"
                            else:
                                alert_msg = f"全市场情绪退潮，市场温度{temp_val:.1f}℃，下跌{down_cnt}家(跌停{limit_down_cnt}家)，严格控制仓位规避风险"
                            AlertNotifier.get_instance().notify_special_signal("000001", "全市场退潮", alert_msg, score=99.0, parent=self)
                except Exception as e_voice:
                    logger.debug(f"[DailyLimitUpDialog] avalanche voice notify error: {e_voice}")

    def _on_top_leader_clicked(self):
        """点击顶部空间龙头按钮：立即联动切股并在表格中高亮定位"""
        if not self.current_top_leader_code:
            return
        c = self.current_top_leader_code
        n = self.current_top_leader_name
        self._broadcast_link_stock(c, n, force=True)

        # 遍历表格，高亮并滚动到该龙头股票所在行
        found = False
        for row in range(self.table.rowCount()):
            code_item = self.table.item(row, 0)
            if code_item and code_item.text().strip() == c:
                self.table.selectRow(row)
                self.table.scrollToItem(code_item, QAbstractItemView.ScrollHint.PositionAtCenter)
                found = True
                break
        self.lbl_status.setText(f"🏆 已联动并定位空间龙头: {c} {n} ({time.strftime('%H:%M:%S')})")

    def _set_table_item(self, row: int, col: int, text: str, user_data: Any = None, 
                        fg: Optional[QColor] = None, bg: Optional[QColor] = None,
                        align: int = Qt.AlignmentFlag.AlignCenter,
                        is_bold: bool = False, tooltip: Optional[str] = None,
                        is_pinned: bool = False, pin_rank: int = 999):
        """【高性能单元格复用与脏检查】复用已有 QTableWidgetItem，杜绝高频垃圾回收与重绘风暴，支持重点关注置顶特权"""
        item = self.table.item(row, col)
        if item is None:
            item = NumericTableWidgetItem(text, is_pinned=is_pinned, pin_rank=pin_rank)
            self.table.setItem(row, col, item)
        else:
            if hasattr(item, 'set_pin_status'):
                item.set_pin_status(is_pinned, pin_rank)
            if item.text() != text:
                item.setText(text)

        if user_data is not None:
            if item.data(Qt.ItemDataRole.UserRole) != user_data:
                item.setData(Qt.ItemDataRole.UserRole, user_data)
        else:
            if item.data(Qt.ItemDataRole.UserRole) is not None:
                item.setData(Qt.ItemDataRole.UserRole, None)
            if hasattr(item, '_raw_value'):
                item._raw_value = None

        if fg is not None:
            item.setForeground(QBrush(fg))
        else:
            item.setForeground(QBrush(QColor("#e2e2e5")))

        if bg is not None:
            item.setBackground(QBrush(bg))
        else:
            item.setBackground(QBrush(QColor(0, 0, 0, 0)))

        item.setTextAlignment(align)

        font = item.font()
        if is_bold != font.bold():
            font.setBold(is_bold)
            item.setFont(font)

        if tooltip:
            item.setToolTip(tooltip)
        elif item.toolTip():
            item.setToolTip("")

    def _populate_table_rows(self, records: List[Dict[str, Any]]):
        """Render changed rows in bounded slices; newer refreshes replace pending work."""
        if not hasattr(self, "_table_render_timer"):
            self._table_render_timer = QTimer(self)
            self._table_render_timer.timeout.connect(self._render_pending_table_rows)
        fav_stocks = self.fav_manager.get_favorite_stocks() if getattr(self, "fav_manager", None) else set()
        context = (frozenset(fav_stocks), tuple(self.extra_cols), self.table.columnCount(),
                   getattr(self, "selected_history_date", ""))
        snapshots = [dict(r, extra_cols=dict(r.get("extra_cols") or {})) for r in records]
        fingerprints = [repr(r) for r in snapshots]
        cache = getattr(self, "_row_render_fingerprints", [])
        if context != getattr(self, "_table_render_context", None):
            cache = []
        self._table_render_context = context
        if (getattr(self, "_table_render_state", None) is None and cache == fingerprints
                and self.table.rowCount() == len(snapshots)):
            return
        self._table_render_timer.stop()
        previous_state = getattr(self, "_table_render_state", None)
        current = self.table.item(self.table.currentRow(), 0) if self.table.currentRow() >= 0 else None
        self._table_render_state = {
            "records": snapshots, "fingerprints": fingerprints, "cursor": 0,
            "fav_stocks": set(fav_stocks),
            "selected_code": previous_state["selected_code"] if previous_state else (current.text().strip() if current else None),
            "scroll_v": self.table.verticalScrollBar().value(),
            "scroll_h": self.table.horizontalScrollBar().value(),
        }
        self._row_render_fingerprints = (cache + [None] * len(snapshots))[:len(snapshots)]
        self._is_populating = True
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(snapshots))
        self._render_pending_table_rows()

    def _render_pending_table_rows(self):
        state = getattr(self, "_table_render_state", None)
        if state is None:
            self._table_render_timer.stop()
            return
        state["scroll_v"] = self.table.verticalScrollBar().value()
        state["scroll_h"] = self.table.horizontalScrollBar().value()
        previous_signals = self.table.blockSignals(True)
        previous_updates = self.table.updatesEnabled()
        self.table.setUpdatesEnabled(False)
        try:
            deadline = time.perf_counter() + 0.012
            rendered = 0
            while state["cursor"] < len(state["records"]) and rendered < 8:
                row = state["cursor"]
                fingerprint = state["fingerprints"][row]
                if self._row_render_fingerprints[row] != fingerprint:
                    self._render_table_rows([state["records"][row]], row, state["fav_stocks"])
                    self._row_render_fingerprints[row] = fingerprint
                    rendered += 1
                state["cursor"] += 1
                if time.perf_counter() >= deadline:
                    break
        except Exception as exc:
            logger.debug("Ladder table rendering failed: %s", exc)
            state["cursor"] += 1
        finally:
            self.table.blockSignals(previous_signals)
            self.table.setUpdatesEnabled(previous_updates)
        if state["cursor"] < len(state["records"]):
            if not self.isVisible() or self.isMinimized() or getattr(self, 'is_hidden_state', False):
                self._table_render_timer.stop()
                self._needs_render = True
            elif not self._table_render_timer.isActive():
                self._table_render_timer.start(16)
            return
        self._table_render_timer.stop()
        self._table_render_state = None
        selected_code = state["selected_code"]
        if selected_code:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item and item.text().strip() == selected_code:
                    self.table.setCurrentCell(row, 0)
                    break
        self.table.verticalScrollBar().setValue(state["scroll_v"])
        self.table.horizontalScrollBar().setValue(state["scroll_h"])
        self._is_populating = False

    def _render_table_rows(self, records: List[Dict[str, Any]], start_row: int, fav_stocks: set):
        if records:
            for row_idx, r in enumerate(records, start=start_row):
                code = str(r.get("code", "")).zfill(6)
                name = str(r.get("name", code))
                price = _safe_float(r.get("price", 0.0))
                pct = _safe_float(r.get("pct", 0.0))
                consecutive = _safe_int(r.get("consecutive_boards", r.get("max_consecutive", 1)))
                tier_tag = str(r.get("tier_tag", "🔥 首板"))
                seal_amt_wan = _safe_float(r.get("seal_amount_wan", 0.0))
                seal_to_circ = _safe_float(r.get("seal_to_circ_ratio", 0.0))
                seal_to_vol = _safe_float(r.get("seal_to_vol_ratio", 0.0))
                turnover = extract_turnover_rate(r)
                vol_ratio = _safe_float(r.get("vol_ratio", 1.0))
                amt_yi = _safe_float(r.get("amount_yi", 0.0))
                last_close = _safe_float(r.get("last_close", price))

                dff = _safe_float(r.get("dff", r.get("DFF", 0.0)))
                rank_val = _safe_int(r.get("rank", r.get("Rank", r.get("排名", 0))), 0)
                dff2 = _safe_float(r.get("dff2", r.get("DFF2", 0.0)))
                dff3 = _safe_float(r.get("dff3", r.get("DFF3", 0.0)))
                rs_val = _safe_float(r.get("rs_val", 0.0))
                resonance = str(r.get("resonance", "同步整理"))
                category = str(r.get("category", "--"))
                extra_dict = r.get("extra_cols", {})

                # 判定重点关注标的
                is_fav = (code in fav_stocks)
                pin_rank = 0 if is_fav else 999
                fav_bg = QColor(60, 45, 12, 110) if is_fav else None

                # 颜色设定
                color_pct = QColor(COLOR_UP) if pct > 0 else (QColor(COLOR_DOWN) if pct < 0 else QColor("#e2e2e5"))
                color_seal = QColor("#ffd700") if seal_to_circ >= 5.0 else QColor("#ffffff")

                col = 0
                # 0. 代码 (重点关注金色高亮)
                code_fg = QColor("#ffd700") if is_fav else QColor("#00ffcc")
                self._set_table_item(row_idx, col, code, fg=code_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter, is_bold=is_fav,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 1. 名称 (重点关注加 ⭐ 徽章并尊荣金色高亮)
                disp_name = f"⭐ {name}" if is_fav and not name.startswith("⭐") else name
                name_fg = QColor("#ffd700") if (is_fav or consecutive >= 3) else QColor("#ffffff")
                self._set_table_item(row_idx, col, disp_name, fg=name_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter,
                                     is_bold=(is_fav or consecutive >= 3),
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 2. 现价
                self._set_table_item(row_idx, col, f"{price:.2f}", user_data=price, fg=QColor("#ffffff"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 3. 涨幅%
                self._set_table_item(row_idx, col, f"{pct:+.2f}%", user_data=pct, fg=color_pct, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, is_bold=True,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 4. 连板数
                is_zt = r.get("is_limit_up", False)
                cons_text = f"{consecutive}板" if (consecutive >= 1 and is_zt) else "--"
                cons_data = consecutive if (consecutive >= 1 and is_zt) else None
                cons_fg = QColor("#ff55ff") if (consecutive >= 3 and is_zt) else (QColor("#ffd700") if (consecutive == 2 and is_zt) else QColor("#e2e2e5"))
                self._set_table_item(row_idx, col, cons_text, user_data=cons_data, fg=cons_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 5. 梯队分类
                tier_fg = QColor("#e2e2e5")
                tier_bold = False
                if "冰点反身" in tier_tag:
                    tier_fg = QColor("#00ffff") # 荧光亮青
                    tier_bold = True
                elif "空间高度龙" in tier_tag:
                    tier_fg = QColor("#ff3399") # 亮洋红
                    tier_bold = True
                elif "统治级" in tier_tag:
                    tier_fg = QColor("#00ffcc") # 碧青极强
                    tier_bold = True
                elif "支撑阳包阴" in tier_tag:
                    tier_fg = QColor("#ff55ff") # 亮紫粉
                    tier_bold = True
                elif "20cm" in tier_tag:
                    tier_fg = QColor("#ffd700") # 金黄
                    tier_bold = True
                elif "连板接力" in tier_tag:
                    tier_fg = QColor("#ffaa00") # 亮橙黄
                elif "黄金潜伏" in tier_tag:
                    tier_fg = QColor("#00e676") # 翠绿
                elif "半路点火" in tier_tag:
                    tier_fg = QColor("#ffea00") # 亮黄
                elif "冲板未封" in tier_tag or "跟涨" in tier_tag:
                    tier_fg = QColor("#aad4ff") # 浅蓝
                elif "炸板" in tier_tag:
                    tier_fg = QColor("#ff8800") # 橙色
                self._set_table_item(row_idx, col, tier_tag, fg=tier_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter, is_bold=tier_bold,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 6. 形态与质量
                quality_score = _safe_float(r.get("seal_quality_score", 70.0))
                momentum_score = _safe_float(r.get("momentum_score", quality_score))
                desc_tag = str(r.get("pattern_desc", f"动能 {momentum_score:.0f}分"))
                is_bullish_engulfing = r.get("is_bullish_engulfing", False)
                is_support_bounce = r.get("is_support_bounce", False)
                is_reflex_lead = r.get("is_reflexivity_leader", False)
                pct_yesterday = _safe_float(r.get("pct_yesterday", 0.0))
                supp_dist_pct = _safe_float(r.get("supp_dist_pct", 0.0))

                desc_fg = QColor("#e2e2e5")
                desc_bold = False
                accel_tag = str(r.get("accel_tag", ""))
                is_break_red = bool(r.get("is_bidding_break_red") or r.get("is_break_red_run") or r.get("is_break_red") or 
                                    ("破红线" in desc_tag) or ("竞价破顶" in desc_tag) or ("破红线" in accel_tag) or ("竞价破顶" in accel_tag))
                if is_break_red:
                    desc_fg = QColor("#00e5ff") # 电光青尊荣高亮 (擒龙带头大哥标识)
                    desc_bold = True
                elif "双加速" in desc_tag or accel_tag == "👑双加速":
                    desc_fg = QColor("#ffd700") # 金黄尊荣
                    desc_bold = True
                elif "光脚加速" in desc_tag or accel_tag == "⚡光脚加速":
                    desc_fg = QColor("#ffaa00") # 亮橙黄
                    desc_bold = True
                elif "缺口加速" in desc_tag or accel_tag == "🚀缺口加速":
                    desc_fg = QColor("#ff55bb") # 亮粉紫
                    desc_bold = True
                elif is_reflex_lead:
                    desc_fg = QColor("#00ffff")
                    desc_bold = True
                elif momentum_score >= 95 and is_zt:
                    desc_fg = QColor("#ff3399")
                    desc_bold = True
                elif is_support_bounce and is_bullish_engulfing and is_zt:
                    desc_fg = QColor("#ff55ff")
                    desc_bold = True
                elif is_zt:
                    desc_fg = QColor("#00ffcc")
                elif "黄金潜伏" in desc_tag or "低吸" in desc_tag:
                    desc_fg = QColor("#00e676")
                elif "冲板未封" in desc_tag:
                    desc_fg = QColor("#aad4ff")
                elif r.get("is_broken"):
                    desc_fg = QColor("#ff8800")

                entry_stage = str(r.get("entry_stage", "📋 蓄势观察区"))
                entry_advice = str(r.get("entry_advice", "分时震荡蓄势"))
                bid_p = _safe_float(r.get("bid_pressure", 50.0))
                vwap_val = _safe_float(r.get("vwap", price))
                vwap_dev = _safe_float(r.get("vwap_dev_pct", 0.0))
                open_v = _safe_float(r.get("open", 0.0))
                low_v = _safe_float(r.get("low", 0.0))
                diff_v = _safe_float(r.get("low_diff_pct", 0.0))
                open_jump_v = _safe_float(r.get("open_jump_pct", 0.0))

                n_d_m_b = str(r.get("n_days_m_boards", f"{consecutive}板"))
                zt_3d_v = _safe_int(r.get("zt_cnt_3d", 0))
                zt_5d_v = _safe_int(r.get("zt_cnt_5d", 0))
                is_launch_v = r.get("is_launch_accel", False)

                tip = (
                    f"【{code} {name} 盘中潜伏与上车深度透视】\n"
                    f"────────────────────────\n"
                    f"• 👑 加速结构: {accel_tag if accel_tag else '常规形态'}"
                    f"{' (👑跨越前高阻力红线起爆)' if is_break_red else ''}"
                    f"{' (双加速: 跳空高开+开盘即最低)' if '双加速' in accel_tag else (' (开盘即最低/极小下影)' if '光脚加速' in accel_tag else (' (跳空高开且缺口未补)' if '缺口加速' in accel_tag else ''))}\n"
                    f"• 📈 多日强势底蕴: {n_d_m_b} (近3日{zt_3d_v}板 | 近5日{zt_5d_v}板) | {'⚡【启动加速】' if is_launch_v else '正常推进'}\n"
                    f"• 📊 盘口开低跳空: 开{open_v:.2f} | 低{low_v:.2f} (下影差异: {diff_v:.2f}%) | 昨收{last_close:.2f} (跳空幅度: {open_jump_v:+.2f}%)\n"
                    f"• ⏰ 介入时机评估: {r.get('time_phase', '稳健定盘期')} ({r.get('time_tip', '')})\n"
                    f"• 上车信号梯度: {entry_stage}\n"
                    f"• 实战操作建议: {entry_advice}\n"
                    f"• 梯队动能评分: {momentum_score:.0f} 分 (统治力梯队: {tier_tag})\n"
                    f"• 日内VWAP均线: {vwap_val:.2f} 元 (偏离度: {vwap_dev:+.1f}%)\n"
                    f"• 盘口买盘压强: {bid_p:.1f}% | 量比: {vol_ratio:.2f} | 换手: {turnover:.2f}%\n"
                    f"• 2日情绪反包: 昨日涨跌 {pct_yesterday:+.2f}% ➔ 今日涨跌 {pct:+.2f}%"
                    f"{' (🔥阳包阴反转)' if is_bullish_engulfing else ''}\n"
                    f"• 关键支撑位状态: 偏离支撑 {supp_dist_pct:+.1f}%"
                    f"{' (🎯回踩支撑起爆)' if is_support_bounce else ''}\n"
                    f"• 多日趋势强度: DFF={dff:+.2f} | DFF2={dff2:+.1f} | DFF3={dff3:+.1f}\n"
                    f"• 封单指标: 封单额 {seal_amt_wan:,.0f}万 | 封流比 {seal_to_circ:.2f}%\n"
                    f"• 大盘共振偏离: {rs_val:+.2f}% ({resonance})"
                )
                try:
                    from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                    al = CatcherAlignmentEngine.get_instance().get_stock_alignment(code)
                    if al:
                        ebb_note = f" | 退潮:{al.get('ebb_label')}({al.get('ebb_reason', '')})" if int(al.get("ebb_level") or 0) >= 1 else ""
                        tip += (
                            f"\n• 🌊 多维捕手对齐: {al.get('gradient_label')} | {al.get('resonance_badge')} "
                            f"| 板块跟随{al.get('sector_follow_strength', 0):.0f} | 跟踪{al.get('days_tracked', 1)}日 "
                            f"浮盈{al.get('cum_return_pct', 0):+.1f}%({al.get('profit_state', '')}){ebb_note}"
                        )
                        v3_b = CatcherAlignmentEngine.get_instance().get_v3_linkage_badge(code)
                        if v3_b.get("detail_line"):
                            tip += f"\n• 🐎 潮汐钟摆V3: {v3_b['detail_line']}"
                except Exception:
                    pass
                q_sort_score = compute_ladder_quality_sort_score(r)
                self._set_table_item(row_idx, col, desc_tag, user_data=q_sort_score, fg=desc_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter, is_bold=desc_bold, tooltip=tip,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 7. 封单额(万)
                seal_amt_txt = f"{seal_amt_wan:,.0f}" if (seal_amt_wan > 0 and is_zt) else "--"
                seal_amt_data = seal_amt_wan if (seal_amt_wan > 0 and is_zt) else None
                self._set_table_item(row_idx, col, seal_amt_txt, user_data=seal_amt_data, fg=color_seal, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 8. 封流比%
                seal_circ_txt = f"{seal_to_circ:.2f}%" if (seal_to_circ > 0 and is_zt) else "--"
                seal_circ_data = seal_to_circ if (seal_to_circ > 0 and is_zt) else None
                seal_circ_fg = QColor("#ffd700") if (seal_to_circ >= 10.0 and is_zt) else (QColor("#ff9900") if (seal_to_circ >= 5.0 and is_zt) else QColor("#ffffff"))
                self._set_table_item(row_idx, col, seal_circ_txt, user_data=seal_circ_data, fg=seal_circ_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 9. 封成比%
                seal_vol_txt = f"{seal_to_vol:.1f}%" if (seal_to_vol > 0 and is_zt) else "--"
                seal_vol_data = seal_to_vol if (seal_to_vol > 0 and is_zt) else None
                self._set_table_item(row_idx, col, seal_vol_txt, user_data=seal_vol_data, fg=QColor("#ffffff"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 10. 换手% (对齐龙头突击跟单榜标准：有效换手显示百分比，<=0 或异常显示 "--")
                turn_str = f"{turnover:.2f}%" if (0.0 < turnover <= 100.0) else "--"
                turn_data = turnover if (0.0 < turnover <= 100.0) else None
                self._set_table_item(row_idx, col, turn_str, user_data=turn_data, fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 11. 量比
                self._set_table_item(row_idx, col, f"{vol_ratio:.2f}", user_data=vol_ratio, fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 12. 成交额(亿)
                amt_txt = f"{amt_yi:.2f}" if amt_yi > 0 else "--"
                amt_data = amt_yi if amt_yi > 0 else None
                self._set_table_item(row_idx, col, amt_txt, user_data=amt_data, fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 13. 距今% (计算从历史交易日价格距今的最新累计涨跌幅)
                since_pct = r.get("since_pct", None)
                if since_pct is not None and not (isinstance(since_pct, float) and math.isnan(since_pct)):
                    since_fg = QColor(COLOR_UP) if since_pct > 0 else (QColor(COLOR_DOWN) if since_pct < 0 else QColor("#e2e2e5"))
                    since_txt = f"{since_pct:+.2f}%"
                    since_data = since_pct
                else:
                    since_fg = QColor("#8e8e93")
                    since_txt = "--"
                    since_data = None
                hist_d_str = r.get("date", getattr(self, "selected_history_date", ""))
                self._set_table_item(row_idx, col, since_txt, user_data=since_data, fg=since_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, is_bold=True,
                                     tooltip=f"自历史回溯日({hist_d_str})收盘至当前的累计涨跌幅: {since_txt}",
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 14. DFF
                dff_fg = QColor(COLOR_UP) if dff > 0 else (QColor(COLOR_DOWN) if dff < 0 else QColor("#8e8e93"))
                self._set_table_item(row_idx, col, f"{dff:+.2f}", user_data=dff, fg=dff_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 15. Rank (全市场 1~9999 排名精准展示，0 或缺失显示 --)
                rank_txt = str(rank_val) if rank_val > 0 else "--"
                rank_data = rank_val if rank_val > 0 else None
                self._set_table_item(row_idx, col, rank_txt, user_data=rank_data, fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 16. DFF2
                self._set_table_item(row_idx, col, f"{dff2:+.1f}", user_data=dff2, fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 17. DFF3
                self._set_table_item(row_idx, col, f"{dff3:+.1f}", user_data=dff3, fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 18. 大盘偏离
                rs_fg = QColor(COLOR_UP) if rs_val > 0 else QColor(COLOR_DOWN)
                self._set_table_item(row_idx, col, f"{rs_val:+.2f}%", user_data=rs_val, fg=rs_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 19. 共振状态
                res_fg = QColor("#ff55ff") if resonance == "逆市抗跌" else (QColor("#00ff88") if resonance == "大盘共振" else QColor("#e2e2e5"))
                self._set_table_item(row_idx, col, resonance, fg=res_fg, bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 20. 动态 ats_col 自定义列
                for ec in self.extra_cols:
                    raw_val = extra_dict.get(ec, extra_dict.get(ec.lower(), extra_dict.get(ec.upper(), r.get(ec, r.get(ec.lower(), "--")))))
                    self._set_table_item(row_idx, col, str(raw_val), fg=QColor("#e2e2e5"), bg=fav_bg,
                                         align=Qt.AlignmentFlag.AlignCenter,
                                         is_pinned=is_fav, pin_rank=pin_rank); col += 1

                # 21. 所属板块
                self._set_table_item(row_idx, col, category if category else "--", fg=QColor("#e2e2e5"), bg=fav_bg,
                                     align=Qt.AlignmentFlag.AlignCenter,
                                     is_pinned=is_fav, pin_rank=pin_rank); col += 1



    def _on_current_cell_changed(self, currentRow: int, currentColumn: int, previousRow: int, previousColumn: int):
        """键盘上下键导航与鼠标点击行统一防抖入口 (即时更新状态栏决策提示，防抖合并真实切股联动)"""
        if self._is_populating or currentRow < 0 or currentRow >= self.table.rowCount():
            return

        # 0. 视觉即时响应：状态栏决策提示 0ms 更新 (现价、梯队、封流比、Alt+C 挂单提示)
        code_item = self.table.item(currentRow, 0)
        name_item = self.table.item(currentRow, 1)
        if code_item:
            code = code_item.text().strip().zfill(6)
            name = name_item.text().strip() if name_item else code
            price_item = self.table.item(currentRow, 2)
            pct_item = self.table.item(currentRow, 3)
            tier_item = self.table.item(currentRow, 5)
            seal_item = self.table.item(currentRow, 8)
            price_str = price_item.text().strip() if price_item else "--"
            pct_str = pct_item.text().strip() if pct_item else "--"
            tier_str = tier_item.text().strip() if tier_item else ""
            seal_str = seal_item.text().strip() if seal_item else "--"
            self.lbl_status.setText(f"【选定】{code} {name} | 现价:{price_str} ({pct_str}) | 梯队:{tier_str} | 封流比:{seal_str}% | [按Alt+C一键挂单]")
            self.lbl_status.setStyleSheet("color: #00ffcc; font-weight: bold; font-size: 9pt;")

        # 1. 行级防抖过滤：若同一行内切换不同列，绝不重复触发联动
        if currentRow == self._pending_linkage_row:
            return
        self._pending_linkage_row = currentRow
        self._linkage_timer.start()

    def _fire_linkage_debounced(self):
        """防抖定时器到期后执行真实切股联动 (跟随系统底层联动逻辑，同 code 绝不重复触发)"""
        row = self._pending_linkage_row
        if row < 0 or self._is_populating or row >= self.table.rowCount():
            return
        code_item = self.table.item(row, 0)
        name_item = self.table.item(row, 1)
        if not code_item:
            return
        c = code_item.text().strip().zfill(6)
        n = name_item.text().strip() if name_item else c
        if not c or c == "N/A":
            return
        h_date = self._get_active_history_date_if_not_latest()
        # 底层联动逻辑：同样的 code (且同日期) 绝不触发外部物理联动
        if c == getattr(self, "_last_linked_code", None) and h_date == getattr(self, "_last_linked_date", None):
            return
        self._last_emitted_code = c
        self._broadcast_link_stock(c, n, date=h_date)
        date_tip = f" [{h_date}]" if h_date else ""
        self.lbl_status.setText(f"🔗 已联动: {c} {n}{date_tip} (第 {row+1}/{self.table.rowCount()} 行)")

    def _get_active_history_date_if_not_latest(self) -> Optional[str]:
        """获取当前生效的历史回溯日期 (仅当选择的历史回溯日期不是最近的交易日时返回具体日期，否则返回 None)"""
        try:
            curr_mode = getattr(self, "current_mode", "TODAY")
            hist_idx = self.combo_history_date.currentIndex() if hasattr(self, 'combo_history_date') else 0
            if curr_mode != "HISTORY" or hist_idx <= 0:
                return None
            
            # 获取选中的历史回溯日期文本
            hist_text = self.combo_history_date.currentText().strip() if hasattr(self, 'combo_history_date') else ""
            if not hist_text or hist_text == "实时今日":
                return None
            
            # 提取日期 (标准 YYYY-MM-DD)
            date_str = hist_text[:10]
            if len(date_str) != 10 or date_str[4] != '-' or date_str[7] != '-':
                return None
            
            # 对比今日与最近有效交易日
            today_str = time.strftime("%Y-%m-%d")
            latest_trade_date = ""
            try:
                from JohnsonUtil import commonTips as cct
                if cct and hasattr(cct, "get_last_trade_date"):
                    latest_trade_date = cct.get_last_trade_date()
            except Exception:
                pass
            
            # 当选择的历史回溯不是最近的交易日（既非今天，也非最新交易日）时返回
            if date_str != today_str and (not latest_trade_date or date_str != latest_trade_date):
                return date_str
        except Exception as e:
            logger.debug(f"获取历史回溯日期异常: {e}")
        return None

    def _send_to_visualizer_direct(self, code: str, date: Optional[str] = None):
        """直接异步向 trade_visualizer_qt6 (26668端口) 发送可视化联动指令 (与 TK popularity_resonance_gui 同构)"""
        import socket
        import threading
        
        def _send():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    s.connect(('127.0.0.1', 26668))
                    if date:
                        msg = f"TIME_LINK|{code}|{date}|label=历史回溯"
                    else:
                        msg = f"CODE|{code}"
                    s.sendall(msg.encode("utf-8"))
            except Exception:
                pass
        threading.Thread(target=_send, daemon=True).start()

    def _broadcast_link_stock(self, code: str, name: str = "", date: Optional[str] = None, force: bool = False):
        """向全局主窗口与外部行情终端广播联动 (统一走 ATS 联动体系，尊重 cb_tdx/cb_ths/cb_vis 开关，单通道派发杜绝重复)"""
        try:
            code_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
            if not code_clean:
                return

            if not date:
                date = self._get_active_history_date_if_not_latest()

            # 0. 遵循系统底层联动逻辑：相同的 code (且日期一致) 绝不重复触发物理联动 (除非 force=True)
            last_code = getattr(self, "_last_linked_code", None)
            last_date = getattr(self, "_last_linked_date", None)
            now = time.time()
            if not force and last_code == code_clean and last_date == date:
                return
            self._last_linked_code = code_clean
            self._last_linked_time = now
            self._last_linked_date = date

            # 发射 Qt 信号通知外部监听 (供主界面/测试用例统一监听)
            self.code_clicked.emit(code_clean, name)

            # 1. 单通道分发机制：优先使用 parent 主窗口联动 (杜绝双重调用)
            main_win = getattr(self, '_py_parent', None) or (self.parent() if hasattr(self, 'parent') else None)
            if main_win and hasattr(main_win, "link_stock"):
                try:
                    main_win.link_stock(code_clean, name, date=date, force=force)
                except TypeError:
                    try:
                        main_win.link_stock(code_clean, name, date=date)
                    except TypeError:
                        main_win.link_stock(code_clean, name)
                return

            # 2. 从全局 QApplication 获取 ATSMainWindow 统一分发联动 (含外部终端开关与VIS通信)
            from ats.ui.main_window import ATSMainWindow
            app = QApplication.instance()
            if hasattr(app, 'main_window') and isinstance(app.main_window, ATSMainWindow):
                try:
                    app.main_window.link_stock(code_clean, name, date=date, force=force)
                except TypeError:
                    try:
                        app.main_window.link_stock(code_clean, name, date=date)
                    except TypeError:
                        app.main_window.link_stock(code_clean, name)
                return

            # 3. 兜底保护：若脱离 ATS 独立运行，直接向 trade_visualizer_qt6 发送 socket 指令，并推送 TDX
            self._send_to_visualizer_direct(code_clean, date=date)
            from linkage_service import get_link_manager
            if get_link_manager:
                get_link_manager().push(code_clean, flags={'tdx': True, 'ths': False, 'dfcf': False})
        except Exception as ex:
            logger.debug(f"天梯联动广播异常: {ex}")


    def keyPressEvent(self, event):
        """键盘事件处理：Alt+C 挂单，T 切换置顶，回车打开SBC分时图，空格切换关注，Escape 关闭/磁吸"""
        from ats.ui.styles import is_editing_text
        key = event.key()
        modifiers = event.modifiers()
        
        # 1. 优先响应 Alt+C 快捷直连挂单
        if key == Qt.Key.Key_C and (modifiers & Qt.KeyboardModifier.AltModifier):
            self.on_quick_order_action()
            event.accept()
            return
            
        # 2. 快捷键 T 切换置顶 (非文本输入框打字状态下)
        if key == Qt.Key.Key_T and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            if not is_editing_text(self):
                if hasattr(self, 'chk_ontop'):
                    self.chk_ontop.toggle()
                    event.accept()
                    return

        # 2.5 快捷键 F/Q 统一磁吸分组整理与同侧整组显隐
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            if self._magnetic_dock.handle_key_press(event):
                return

        # 3. 回车打开 SBC
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            row = self.table.currentRow()
            if row >= 0:
                self._on_cell_double_clicked(row, 0)
                event.accept()
                return

        # 4. 空格切换自选关注
        elif key == Qt.Key.Key_Space:
            if not is_editing_text(self):
                row = self.table.currentRow()
                if row >= 0:
                    code_item = self.table.item(row, 0)
                    if code_item:
                        c = code_item.text().strip().replace("⭐", "").strip()
                        try:
                            from ats.ui.favorite_actions import submit_favorite_action
                            submit_favorite_action(
                                self, "toggle_favorite_stock_result", c,
                                on_complete=lambda owner, result, error: (
                                    owner.lbl_status.setText(
                                        f"⭐ {'保存失败' if error else '关注已保存'}: {c}"
                                    ),
                                    owner._apply_filter() if error is None else None,
                                ),
                            )
                        except Exception as error:
                            self.lbl_status.setText(f"⭐ 保存失败: {error}")
                        event.accept()
                        return

        # 5. Esc 键磁吸或关闭
        elif key == Qt.Key.Key_Escape:
            if getattr(self, 'anchor_edge', None):
                self.hide_to_edge()
            else:
                self.close()
            event.accept()
            return

        super().keyPressEvent(event)

    def _on_cell_clicked(self, row: int, col: int):
        code_item = self.table.item(row, 0)
        name_item = self.table.item(row, 1)
        if code_item and name_item:
            c = code_item.text().strip()
            n = name_item.text().strip()
            self._broadcast_link_stock(c, n)

    def _on_cell_double_clicked(self, row: int, col: int):
        code_item = self.table.item(row, 0)
        name_item = self.table.item(row, 1)
        if code_item and name_item:
            c = code_item.text().strip()
            n = name_item.text().strip()
            self.code_double_clicked.emit(c, n)
            # 调起 SBC 日内分时图与详情
            try:
                from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
                open_sbc_chart_dialog(self, c)
            except Exception as e:
                logger.debug(f"打开 SBC 分时窗口异常: {e}")

    def auto_fit_columns(self):
        """一键自适应调整所有可见列宽（纯视图临时排版，绝不自动持久化列宽数据）"""
        self._is_programmatic_resize = True
        try:
            header = self.table.horizontalHeader()
            if header:
                header.blockSignals(True)

            col_count = self.table.columnCount()
            for col in range(col_count):
                if self.table.isColumnHidden(col):
                    continue
                self.table.resizeColumnToContents(col)
                w = self.table.columnWidth(col)
                # 增加 12px 安全内边距
                new_w = max(48, w + 12)
                if col == 0:    # 代码
                    new_w = max(58, min(80, new_w))
                elif col == 1:  # 名称
                    new_w = max(68, min(105, new_w))
                elif col == 2:  # 现价
                    new_w = max(56, min(80, new_w))
                elif col == 3:  # 涨幅%
                    new_w = max(62, min(85, new_w))
                elif col == 4:  # 连板数
                    new_w = max(52, min(75, new_w))
                elif col == 5:  # 梯队分类
                    new_w = max(75, min(120, new_w))
                elif col in (12, 13, 14, 15): # DFF / Rank / DFF2 / DFF3
                    new_w = max(48, min(75, new_w))
                elif col == col_count - 1: # 最后一列：所属板块 (严格限制列宽)
                    new_w = max(65, min(95, new_w))
                elif col == col_count - 2: # 倒数第二列：形态与质量
                    new_w = max(70, min(100, new_w))
                self.table.setColumnWidth(col, new_w)

            if header:
                header.blockSignals(False)

            self.lbl_status.setText(f"📐 已完成一键自适应列宽 (临时排版未持久化，手动微调列宽后将自动保存) ({time.strftime('%H:%M:%S')})")
        except Exception as e:
            logger.debug(f"自适应列宽异常: {e}")
        finally:
            self._is_programmatic_resize = False

    def restore_custom_columns(self):
        """恢复自定义的列宽数据（若未检测到历史自定义列宽，则兜底恢复默认紧凑列宽）"""
        self._is_programmatic_resize = True
        try:
            key = self._get_current_header_config_key(getattr(self, "current_mode", "TODAY"))
            widths = self._column_widths_cache.get(key)
            if not widths or len(widths) < self.table.columnCount() or sum(widths) < 100:
                widths = load_config_node(f"{key}_widths")
                if not widths and getattr(self, "current_mode", "TODAY") == "BUBBLE":
                    widths = load_config_node("ats_daily_limit_up_table_widths")

            header = self.table.horizontalHeader()
            if header:
                header.blockSignals(True)

            applied_custom = False
            col_count = self.table.columnCount()
            if widths and isinstance(widths, list) and len(widths) >= col_count and sum(widths) >= 100:
                for i in range(col_count):
                    w = widths[i]
                    if isinstance(w, (int, float)) and w > 10:
                        self.table.setColumnWidth(i, int(w))
                self._column_widths_cache[key] = [int(w) for w in widths[:col_count]]
                applied_custom = True
            else:
                self._apply_default_column_widths()

            if header:
                header.blockSignals(False)

            if applied_custom:
                self.lbl_status.setText(f"🔄 已恢复自定义的列宽数据 ({time.strftime('%H:%M:%S')})")
            else:
                self.lbl_status.setText(f"🔄 未检测到历史自定义列宽，已恢复默认标准列宽 ({time.strftime('%H:%M:%S')})")
        except Exception as e:
            logger.debug(f"恢复自定义列宽异常: {e}")
        finally:
            self._is_programmatic_resize = False

    def reset_default_columns(self):
        """兼容保留：恢复自定义的列宽数据"""
        self.restore_custom_columns()

    def toggle_narrow_mode(self, enabled: Optional[bool] = None):
        """切换极窄紧凑盯盘模式 / 宽屏全景模式"""
        if enabled is None:
            self.is_narrow_mode = not self.is_narrow_mode
        else:
            self.is_narrow_mode = bool(enabled)

        if getattr(self, 'btn_narrow_mode', None):
            self.btn_narrow_mode.blockSignals(True)
            self.btn_narrow_mode.setChecked(self.is_narrow_mode)
            self.btn_narrow_mode.blockSignals(False)

        self._apply_narrow_mode_layout()
        self._save_window_states()

    def _apply_narrow_mode_layout(self):
        """根据当前是否为极窄模式动态调整列显隐、窗口尺寸与 KPI 布局"""
        col_count = self.table.columnCount()

        if self.is_narrow_mode:
            # 1. 隐藏非核心次要列
            for col in range(col_count):
                if col in self._narrow_cols_to_keep:
                    self.table.setColumnHidden(col, False)
                else:
                    self.table.setColumnHidden(col, True)

            # 2. 调整窗口尺寸收敛为极窄宽度
            if self.width() > 620:
                self._last_wide_width = self.width()
                self.resize(480, self.height())
            self.setMinimumWidth(320)

            # 3. 精简顶部 KPI 卡片
            if hasattr(self, 'lbl_kpi_seal') and self.lbl_kpi_seal:
                self.lbl_kpi_seal.setVisible(False)
            if hasattr(self, 'lbl_top_leader') and self.lbl_top_leader:
                self.lbl_top_leader.setVisible(False)

            self.lbl_status.setText(f"📱 已切换为【极窄紧凑模式】 (核心11列, 适合侧边挂靠)")
            # 极窄模式临时自适应可见列宽（纯视图排版，绝不持久化覆盖自定义列宽！）
            self.auto_fit_columns()
        else:
            # 1. 恢复展示全部列 (若非历史非最近日，距今%保持隐藏)
            is_hist_diff = bool(self._get_active_history_date_if_not_latest())
            for col in range(col_count):
                self.table.setColumnHidden(col, False)
            if not is_hist_diff and col_count > 13:
                self.table.setColumnHidden(13, True)

            # 2. 恢复宽屏尺寸
            if self.width() < 700:
                target_w = max(1120, self._last_wide_width)
                self.resize(target_w, self.height())
            self.setMinimumWidth(480)

            # 3. 恢复顶部全量 KPI 卡片
            if hasattr(self, 'lbl_kpi_seal') and self.lbl_kpi_seal:
                self.lbl_kpi_seal.setVisible(True)
            if hasattr(self, 'lbl_top_leader') and self.lbl_top_leader:
                self.lbl_top_leader.setVisible(True)

            self.lbl_status.setText(f"🖥️ 已切换为【宽屏全量模式】 (全字段+自定义列)")
            # 退出极窄模式恢复宽屏时：恢复用户的自定义列宽数据！
            self.restore_custom_columns()

    def _show_context_menu(self, pos):
        """表格区域右键菜单（支持一键自适应列宽、极窄模式切换及个股深度诊断）"""
        row = self.table.rowAt(pos.y())
        has_stock = False
        c, n = "", ""
        if row >= 0:
            code_item = self.table.item(row, 0)
            name_item = self.table.item(row, 1)
            if code_item:
                c = code_item.text().strip()
                n = name_item.text().strip() if name_item else c
                has_stock = True

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #1e1e24; color: #e2e2e5; border: 1px solid #33333f; padding: 4px; }
            QMenu::item:selected { background-color: #2a3b4c; color: #ffffff; }
        """)

        # ── 1. 布局与列宽操作项 ──
        act_autofit = menu.addAction("📐 一键自适应列宽")
        act_restore_custom = menu.addAction("🔄 恢复自定义的列宽数据")
        act_narrow = menu.addAction("📱 极窄模式 (Narrow Mode)")
        act_narrow.setCheckable(True)
        act_narrow.setChecked(self.is_narrow_mode)
        menu.addSeparator()

        # ── 2. 个股联动与分析项 ──
        act_link = None
        act_sbc = None
        act_60f = None
        act_fav = None
        act_copy = None
        act_copy_name = None

        if has_stock:
            clean_n = n.replace("⭐", "").strip()
            clean_c = c.replace("⭐", "").strip()
            act_link = menu.addAction(f"🔗 联动行情终端 ({clean_c} {clean_n})")
            act_sbc = menu.addAction(f"📊 打开 SBC 日内分时走势图")
            act_60f = menu.addAction(f"🎯 60f 通道底部反转测算")
            menu.addSeparator()

            try:
                from global_favorites import GlobalFavoriteManager
                fav_mgr = GlobalFavoriteManager()
                is_fav = clean_c in fav_mgr.get_favorite_stocks()
                fav_txt = f"❌ 取消重点关注 ({clean_c})" if is_fav else f"⭐ 设为重点关注 ({clean_c})"
                act_fav = menu.addAction(fav_txt)
            except Exception:
                pass

            menu.addSeparator()
            act_copy = menu.addAction(f"📋 复制代码 {clean_c}")
            act_copy_name = menu.addAction(f"📋 复制名称 {clean_n}")
            menu.addSeparator()

        # ── 3. 全局刷新与导出 ──
        act_refresh = menu.addAction("🔄 刷新当前视图数据")
        act_export = menu.addAction("📤 导出为 CSV 文件")
        act_trade_flow = menu.addAction("📋 打开今日交易流水日志 (Trade Flow)")

        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if not action:
            return

        clean_c = c.replace("⭐", "").strip()
        clean_n = n.replace("⭐", "").strip()

        if action == act_autofit:
            self.auto_fit_columns()
        elif action == act_restore_custom:
            self.restore_custom_columns()
        elif action == act_narrow:
            self.toggle_narrow_mode()
        elif action == act_trade_flow:
            self._open_trade_flow()
        elif act_link and action == act_link:
            self._broadcast_link_stock(clean_c, clean_n, force=True)
        elif act_sbc and action == act_sbc:
            try:
                from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
                open_sbc_chart_dialog(self, clean_c)
            except Exception as ex:
                logger.warning(f"打开 SBC 分时走势异常: {ex}")
        elif act_60f and action == act_60f:
            try:
                from ats.channel_bottom_reversal_strategy import ChannelBottomReversalStrategy
                from ats.ui.channel_scan_result_dialog import ChannelReversalScanResultDialog
                strategy = ChannelBottomReversalStrategy()
                df_matched = strategy.scan_stocks_tdx([clean_c], count=120)
                if getattr(df_matched, 'attrs', {}).get('busy'):
                    QMessageBox.information(self, "扫描暂不可用", "前一批 TDX 请求仍未结束，请稍后重试。")
                    return
                if not df_matched.empty:
                    df_matched["name"] = clean_n
                diag = ChannelReversalScanResultDialog(parent=self, df_results=df_matched, total_scanned=1, source_tab_name="每日涨停")
                diag.show()
            except Exception as ex:
                logger.debug(f"测算 60f 通道异常: {ex}")
        elif act_fav and action == act_fav:
            try:
                from ats.ui.favorite_actions import submit_favorite_action
                submit_favorite_action(
                    self, "toggle_favorite_stock_result", clean_c,
                    on_complete=lambda owner, result, error: (
                        owner.lbl_status.setText(
                            f"⭐ {'保存失败' if error else '关注已保存'}: {clean_c}"
                        ),
                        owner._apply_filter() if error is None else None,
                    ),
                )
            except Exception as error:
                self.lbl_status.setText(f"⭐ 保存失败: {error}")
        elif act_copy and action == act_copy:
            cb = QApplication.clipboard()
            if cb:
                cb.setText(clean_c)
        elif act_copy_name and action == act_copy_name:
            cb = QApplication.clipboard()
            if cb:
                cb.setText(clean_n)
        elif action == act_refresh:
            self._refresh_data_for_mode()
        elif action == act_export:
            self._export_to_csv()

    def _open_trade_flow(self):
        """打开 ATS 今日交易流水日志独立窗口"""
        try:
            from ats.ui.trade_flow import open_trade_flow_dialog
            open_trade_flow_dialog(self)
        except Exception as e:
            logger.error(f"打开交易流水异常: {e}")



    def _on_cell_double_clicked(self, row: int, col: int):
        """双击打开 SBC 日内分时走势图"""
        if row < 0 or row >= self.table.rowCount():
            return
        code_item = self.table.item(row, 0)
        if not code_item:
            return
        code = code_item.text().strip().zfill(6)
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(self, code)
        except Exception as ex:
            logger.warning(f"双击打开 SBC 分时走势异常: {ex}")

    def on_quick_order_action(self):
        """[🚀 核心实战] 天梯一键直连挂单执行：0.5秒内将目标代码、价格与仓位推送到交易终端"""
        row = self.table.currentRow()
        if row < 0 or row >= self.table.rowCount():
            return
        code_item = self.table.item(row, 0)
        name_item = self.table.item(row, 1)
        price_item = self.table.item(row, 2)
        tier_item = self.table.item(row, 5)

        if not code_item:
            return
        code = code_item.text().strip().zfill(6)
        name = name_item.text().strip() if name_item else code
        price_val = _safe_float(price_item.text()) if price_item else 0.0
        tier_tag = tier_item.text().strip() if tier_item else "连板龙头"

        try:
            from popularity_resonance_service import QuickOrderExecutor
            executor = QuickOrderExecutor.get_instance()
            res = executor.execute_quick_buy(
                code=code,
                name=name,
                target_price=price_val,
                shares=1000,
                strategy_tag=f"👑 天梯连板·{tier_tag}"
            )
            self.lbl_status.setText(f"✅ {res.get('msg', '一键挂单成功')}")
            self.lbl_status.setStyleSheet("color: #ff3b30; font-weight: bold; font-size: 9.5pt;")
        except Exception as e:
            logger.error(f"天梯一键挂单异常: {e}")



    def _export_to_csv(self):
        if not self.current_records:
            QMessageBox.information(self, "提示", "当前列表无数据可导出！")
            return
        fname, _ = QFileDialog.getSaveFileName(self, "导出涨停分析数据", f"ats_limit_up_{self.current_mode}_{time.strftime('%Y%m%d_%H%M%S')}.csv", "CSV Files (*.csv)")
        if fname:
            try:
                df_export = pd.DataFrame(self.current_records)
                df_export.to_csv(fname, index=False, encoding="utf-8-sig")
                QMessageBox.information(self, "成功", f"数据已成功导出至:\n{fname}")
            except Exception as e:
                QMessageBox.critical(self, "导出失败", f"导出文件异常: {e}")

    def _on_stays_on_top_toggled(self, checked: bool):
        self.stays_on_top = checked
        if checked:
            self.snap_timer.stop()
            if hasattr(self, 'hover_timer') and self.hover_timer:
                self.hover_timer.stop()
            if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                self._magnetic_dock.on_stays_on_top_changed(True)
            elif self.is_hidden_state:
                self.show_normal_position()
            self.anchor_edge = None
            self.normal_geometry = None
            set_window_opacity_safe(self, 1.0)
        else:
            if hasattr(self, 'hover_timer') and self.hover_timer:
                self.hover_timer.start()
        set_seamless_stay_on_top(self, checked)
        self._save_window_states()

    def start_slide_animation(self, target_geo: QRect, target_opacity: float = 1.0, duration: int = 250, is_snap_feedback: bool = False):
        if self.anim_group:
            self.anim_group.stop()
            
        self.anim_group = QParallelAnimationGroup(self)
        self.geom_anim = QPropertyAnimation(self, b"geometry", self)
        self.geom_anim.setDuration(duration)
        self.geom_anim.setStartValue(self.geometry())
        self.geom_anim.setEndValue(target_geo)
        self.geom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        
        self.opacity_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self.opacity_anim.setDuration(duration)
        self.opacity_anim.setStartValue(self.windowOpacity())
        self.opacity_anim.setEndValue(target_opacity)
        if is_snap_feedback:
            self.opacity_anim.setKeyValueAt(0.5, 0.4)
        self.opacity_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        
        self.anim_group.addAnimation(self.geom_anim)
        self.anim_group.addAnimation(self.opacity_anim)
        self._in_snap_action = True
        
        def on_finished():
            self._in_snap_action = False
            if self.is_hidden_state:
                set_window_opacity_safe(self, 0.35)
            else:
                set_window_opacity_safe(self, 1.0)
            self._save_window_states(is_open=True)
                
        self.anim_group.finished.connect(on_finished)
        self.anim_group.start()

    def _detect_and_snap(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.detect_and_snap()

    def hide_to_edge(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.hide_to_edge()

    def show_normal_position(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def _check_hover(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.check_hover()

    def _get_main_app(self):
        curr = getattr(self, '_py_parent', None) or (self.parent() if hasattr(self, 'parent') else None)
        from PyQt6.sip import isdeleted
        try:
            while curr:
                if not isdeleted(curr) and curr.__class__.__name__ == 'ATSMainWindow':
                    return curr
                curr = curr.parent() if hasattr(curr, 'parent') else None
        except Exception:
            pass
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app:
            if getattr(app, 'main_window', None) is not None:
                try:
                    mw = app.main_window
                    if not isdeleted(mw) and mw.__class__.__name__ == 'ATSMainWindow':
                        return mw
                except Exception:
                    pass
            try:
                for widget in app.topLevelWidgets():
                    if not isdeleted(widget) and widget.__class__.__name__ == 'ATSMainWindow':
                        return widget
            except Exception:
                pass
        return None

    def moveEvent(self, event):
        super().moveEvent(event)
        # 【置顶与磁吸严格互斥】：置顶状态下绝对禁止触发磁吸贴边
        if self.stays_on_top:
            self.snap_timer.stop()
            self.anchor_edge = None
            self.normal_geometry = None
            return
        if not self.is_hidden_state and not getattr(self, "_in_snap_action", False):
            self._is_dragging = True
            self.anchor_edge = None
            self.snap_timer.start()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.WindowStateChange and not self.isMinimized():
            if getattr(self, '_needs_render', False):
                QTimer.singleShot(0, self.ensure_rendered)
        if event.type() == event.Type.ActivationChange:
            if self.isActiveWindow() and self.is_hidden_state:
                self._is_auto_popping = True
                QTimer.singleShot(500, lambda: setattr(self, '_is_auto_popping', False))
                self.show_normal_position()

    def closeEvent(self, event):
        if hasattr(self, "_table_render_timer"):
            self._table_render_timer.stop()
            self._table_render_state = None
            self._is_populating = False
        self.hover_timer.stop()
        self.snap_timer.stop()
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_closed()

        # 关闭前确保当日最新涨停分析数据即时原子落盘并完成 Gzip 压缩打包（仅限实际交易日）
        is_trade_day = cct.get_trade_date_status() if hasattr(cct, "get_trade_date_status") else True
        if is_trade_day and getattr(self, "current_mode", "") == "TODAY" and hasattr(self, "current_records") and self.current_records:
            today_str = time.strftime("%Y-%m-%d")
            recs_copy = list(self.current_records)
            threading.Thread(
                target=self.engine.save_daily_records_atomic,
                args=(today_str, recs_copy),
                kwargs={"force": True, "is_eod": True},
                daemon=True
            ).start()

        main_app = self._get_main_app()
        is_app_exiting = bool(os.environ.get("ATS_IS_CLOSING") == "1")
        if main_app:
            if not main_app.isVisible() or getattr(main_app, '_is_closing', False) or getattr(main_app, '_is_exiting', False):
                is_app_exiting = True
                
        is_open = True if (is_app_exiting or getattr(self, 'is_hidden_state', False)) else False
        # 统一一次性原子落盘所有模式的列宽、多级排序与窗口几何状态
        self._flush_all_caches_to_disk(is_open=is_open)
        event.accept()

    def hideEvent(self, event):
        if getattr(self, "_dock_hiding_to_handle", False):
            super().hideEvent(event)
            return
        if hasattr(self, "_table_render_timer"):
            self._table_render_timer.stop()
        if hasattr(self, 'hover_timer') and self.hover_timer and self.hover_timer.isActive():
            self.hover_timer.stop()
        is_trade_day = cct.get_trade_date_status() if hasattr(cct, "get_trade_date_status") else True
        if is_trade_day and getattr(self, "current_mode", "") == "TODAY" and hasattr(self, "current_records") and self.current_records:
            today_str = time.strftime("%Y-%m-%d")
            recs_copy = list(self.current_records)
            threading.Thread(
                target=self.engine.save_daily_records_atomic,
                args=(today_str, recs_copy),
                kwargs={"force": True, "is_eod": True},
                daemon=True
            ).start()

        main_app = self._get_main_app()
        is_app_exiting = bool(os.environ.get("ATS_IS_CLOSING") == "1")
        if main_app:
            if not main_app.isVisible() or getattr(main_app, '_is_closing', False) or getattr(main_app, '_is_exiting', False):
                is_app_exiting = True
                
        is_open = True if (is_app_exiting or getattr(self, 'is_hidden_state', False)) else False
        self._flush_all_caches_to_disk(is_open=is_open)
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, '_needs_render', False):
            self.ensure_rendered()
        # 仅在处于磁吸边缘或感应隐藏条状态时恢复定时器，普通正常居中展示时保持停止
        if getattr(self, "_table_render_state", None) is not None:
            self._is_populating = True
            self._table_render_timer.start(16)
        if (self.anchor_edge is not None or getattr(self, "is_hidden_state", False)) and not getattr(self, "stays_on_top", False):
            if hasattr(self, 'hover_timer') and self.hover_timer and not self.hover_timer.isActive():
                self.hover_timer.start()
        if self.layout():
            self.layout().activate()
        self._save_window_states(is_open=True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.layout():
            self.layout().setGeometry(self.rect())
        if not self.is_hidden_state and not getattr(self, "_in_snap_action", False):
            if self.anchor_edge:
                self.normal_geometry = self.geometry()


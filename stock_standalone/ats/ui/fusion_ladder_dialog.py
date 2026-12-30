# -*- coding: utf-8 -*-
"""ats/ui/fusion_ladder_dialog.py — 融合梯度监视器（所见即所得）。

三个页签对应三种"看得见"：
    1. 实时梯度：直接读 `logs/fusion_shadow/<day>.jsonl`，按选择日期加载，支持实盘与回补数据呈现；
    2. 按日回放：历史结果写入独立迭代档案；
    3. 验收与复盘：填几只"走出来的答案"（如 688787,300296），看系统哪一天、几点、几级抓到。

设计约束（对齐 ATS 专业看板体系）：
    - 系统级独立顶层窗口 (super().__init__(None) 剥离 HWND Owner 从属，任务栏独立显示，支持自由最小化/最大化)；
    - 完整支持磁吸贴边功能 (35px 舒适感应贴边、平滑动画、移开 400ms 折叠隐藏至 5px 观察条、悬停 200ms 滑出展开)；
    - 磁吸与置顶互斥切换，快捷键 T 切换置顶，Esc 贴边折叠；
    - 完整补齐股票名称（name）列、当时现价（price）列与当时涨幅（pct%）列；
    - 所有列头均配备字典级 ToolTip 悬浮说明（RAR/位/接/意/环/MFE/MAE定义与好坏标准）；
    - 采用 NumericTableWidgetItem 支持所有列精准数值/文本升降序排序；
    - 完整联动：点击联动、键盘上下键移动联动 link_stock(code, name)；
    - 双击任意行秒开通达信同款 SBC 分时走势图 (open_sbc_chart_dialog)；
    - 标准 ATS 右键菜单（📈 查看分时图 / 🔍 个股详情 / ⭐ 关注 / 📋 复制）；
    - 全 Tab 极窄列模式 (Narrow Mode) 支持与列宽自动防抖持久化；
    - 迭代档案与生产影子流、会话快照分开保存。
"""

from __future__ import annotations

import datetime
from html import escape
import gzip
import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple
import numpy as np

from PyQt6.QtCore import (
    QDate,
    QEasingCurve,
    QEvent,
    QObject,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QRect,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import QAction, QColor, QCursor, QFont, QKeyEvent, QPainter, QPalette, QPen, QTextCharFormat, QTextLayout
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCalendarWidget,
    QDialog,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSizePolicy,
    QStyle,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ats.fusion.adapter import today_str
from ats.performance_trace import perf_logger
from ats.fusion.names import name_of
from ats.fusion.panel import build_panel, render_panel
from ats.fusion.replay import DayReplay, ReplayConfig, render_focus, render_report, retain_minute_cache
from ats.fusion.review import load_records, render_markdown, suggest_cuts, summarize
from ats.fusion.tracker import deploy_path
from ats.ui.fusion_focus_item import FusionFocusItem
from ats.ui.styles import (
    ColorPreservingItemDelegate,
    NumericTableWidgetItem,
    load_config_node,
    save_config_node,
    save_config_node_async,
    save_config_nodes_async,
    set_seamless_stay_on_top,
)
from global_favorites import GlobalFavoriteManager
from tk_gui_modules.window_mixin import WINDOW_CONFIG_FILE, WindowMixin
from tk_gui_modules.window_opacity import set_window_opacity_safe

logger = logging.getLogger(__name__)


_HOT_POOL_NOTIFY_ENABLED: Optional[bool] = None


def is_hot_pool_notification_enabled() -> bool:
    """查询梯度热榜桌面弹窗与语音通知开关 (优先存活UI控件，其次内存状态，兜底磁盘持久化，默认开启)。"""
    global _HOT_POOL_NOTIFY_ENABLED
    try:
        from PyQt6.sip import isdeleted
        if _INSTANCE is not None and not isdeleted(_INSTANCE) and hasattr(_INSTANCE, "chk_hp_notify"):
            val = bool(_INSTANCE.chk_hp_notify.isChecked())
            _HOT_POOL_NOTIFY_ENABLED = val
            return val
    except Exception:
        pass

    if _HOT_POOL_NOTIFY_ENABLED is not None:
        return _HOT_POOL_NOTIFY_ENABLED

    try:
        loaded = load_config_node("fusion_hot_pool_notify_enabled", True)
        val = bool(loaded) if loaded is not None else True
        _HOT_POOL_NOTIFY_ENABLED = val
        return val
    except Exception:
        return True


def set_hot_pool_notification_enabled(enabled: bool) -> None:
    """设置梯度热榜通知开关：同步更新内存、存活UI控件、落盘配置，关闭时立即清除队列与弹窗。"""
    global _HOT_POOL_NOTIFY_ENABLED
    enabled = bool(enabled)
    _HOT_POOL_NOTIFY_ENABLED = enabled

    # 1. 安全同步存活的 UI 复选框 (blockSignals 防重入)
    try:
        from PyQt6.sip import isdeleted
        if _INSTANCE is not None and not isdeleted(_INSTANCE) and hasattr(_INSTANCE, "chk_hp_notify"):
            if _INSTANCE.chk_hp_notify.isChecked() != enabled:
                _INSTANCE.chk_hp_notify.blockSignals(True)
                _INSTANCE.chk_hp_notify.setChecked(enabled)
                _INSTANCE.chk_hp_notify.blockSignals(False)
    except Exception:
        pass

    # 2. 异步落盘持久化
    try:
        save_config_node_async("fusion_hot_pool_notify_enabled", enabled)
    except Exception as e:
        logger.warning(f"保存梯度热榜通知开关失败: {e}")

    # 3. 若为关闭动作，立即通知 AlertNotifier 清空队列积压并关闭当前弹窗
    if not enabled:
        try:
            from ats.alert_notifier import get_alert_notifier
            notifier = get_alert_notifier()
            if notifier is not None and hasattr(notifier, "purge_hot_pool_alerts"):
                notifier.purge_hot_pool_alerts()
        except Exception as e:
            logger.warning(f"清理热榜待播报队列失败: {e}")


def _hot_pool_log(level, message, *args, exc_info=False):
    """手动刷新同时进入模块日志和已初始化的主程序异步日志队列。"""
    logger.log(level, message, *args, exc_info=exc_info)
    factory = sys.modules.get("JohnsonUtil.LoggerFactory")
    app_logger = getattr(factory, "_GLOBAL_LOGGER", None)
    if app_logger is not None and app_logger is not logger and not logger.name.startswith(app_logger.name + "."):
        app_logger.log(level, message, *args, exc_info=exc_info)


def _change_color(value):
    try:
        number = float(value)
        if not np.isfinite(number) or number == 0:
            return None
        return QColor("#ff5c5c" if number > 0 else "#00ff88")
    except (TypeError, ValueError, OverflowError):
        return None


class _FusionSortCache:
    """缓存单元格排序解析，写入内容时失效。"""

    def __init__(self, *args, **kwargs):
        self._fusion_sort_cache = {}
        super().__init__(*args, **kwargs)

    def setData(self, role, value):
        self._fusion_sort_cache.clear()
        return super().setData(role, value)

    def setText(self, text):
        self._fusion_sort_cache.clear()
        return super().setText(text)

    def set_raw_value(self, value):
        self._fusion_sort_cache.clear()
        return super().set_raw_value(value)

    def _is_empty(self):
        cache = self._fusion_sort_cache
        if 'empty' not in cache:
            cache['empty'] = super()._is_empty()
        return cache['empty']

    def _get_sort_val(self, target=None):
        item = self if target is None else target
        if item is not self:
            if isinstance(item, _FusionSortCache):
                return item._get_sort_val()
            return super()._get_sort_val(item)
        cache = self._fusion_sort_cache
        if 'value' not in cache:
            cache['value'] = super()._get_sort_val(self)
        return cache['value']


class FusionSortItem(_FusionSortCache, NumericTableWidgetItem):
    pass


class FusionSortFocusItem(_FusionSortCache, FusionFocusItem):
    pass


class SignedPercentDelegate(ColorPreservingItemDelegate):
    """同一轨迹单元格中逐个百分比着色，保留原文本、排序和选中背景。"""
    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget else QApplication.style()
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, opt.widget)
        text = opt.fontMetrics.elidedText(opt.text, opt.textElideMode, max(0, rect.width()))
        opt.text = ""
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        layout = QTextLayout(text, opt.font)
        formats = []
        for match in re.finditer(r"[+-]?\d+(?:\.\d+)?%", text):
            color = _change_color(match.group()[:-1])
            if color is not None:
                span = QTextLayout.FormatRange()
                span.start, span.length = match.start(), len(match.group())
                span.format.setForeground(color)
                formats.append(span)
        layout.setFormats(formats)
        layout.beginLayout()
        line = layout.createLine()
        if line.isValid():
            line.setLineWidth(max(0, rect.width()))
        layout.endLayout()
        painter.save()
        painter.setClipRect(rect)
        painter.setPen(opt.palette.color(QPalette.ColorRole.Text))
        painter.translate(rect.left(), rect.top() + (rect.height() - layout.boundingRect().height()) / 2)
        layout.draw(painter, layout.position())
        painter.restore()

_DARK_QSS = """
QWidget { background-color: #17171c; color: #d8d8e0; font-size: 9pt; }
QLabel { color: #b9b9c8; }
QCheckBox { color: #d8d8e0; spacing: 5px; }
QCheckBox[hitOnly="true"] { color: #4dd0e1; font-weight: bold; }
QCheckBox[structureOnly="true"] { color: #ffd24d; font-weight: bold; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #3a3a48; border-radius: 3px; background: #202028; }
QCheckBox::indicator:checked { background: #5a4b81; border-color: #a97bff; }
QPushButton {
    background-color: #24242e; color: #e6e6f0; border: 1px solid #3a3a48;
    border-radius: 3px; padding: 2px 8px; font-size: 8.5pt;
}
QPushButton:hover { background-color: #30303e; border-color: #5a5a72; }
QPushButton:disabled { color: #666677; border-color: #2c2c36; }
QComboBox, QLineEdit, QSpinBox {
    background-color: #202028; color: #e6e6f0; border: 1px solid #3a3a48;
    border-radius: 3px; padding: 2px 6px;
}
QTabWidget::pane { border: 1px solid #2c2c36; }
QTabBar::tab {
    background: #1d1d24; color: #9a9aac; padding: 4px 12px;
    border: 1px solid #2c2c36; border-bottom: none;
}
QTabBar::tab:selected { background: #2a2a36; color: #ffcc66; }
QTableWidget {
    background-color: #14141a; alternate-background-color: #191921;
    gridline-color: #26262f; color: #d8d8e0; border: none;
    selection-background-color: #2a3a5a; selection-color: #ffffff;
}
QHeaderView::section {
    background-color: #23232d; color: #9fa4b8; border: none;
    border-right: 1px solid #2c2c36; border-bottom: 1px solid #2c2c36; padding: 3px 4px;
    font-weight: bold;
}
QProgressBar { border: 1px solid #2c2c36; border-radius: 3px; text-align: center; color: #cfcfda; }
QProgressBar::chunk { background-color: #3a6ea5; }
QTextBrowser { background-color: #14141a; border: 1px solid #2c2c36; }
QMenu {
    background-color: #202028; color: #e6e6f0; border: 1px solid #3a3a48; padding: 4px;
}
QMenu::item:selected { background-color: #38384a; color: #00ff88; }
/* ToolTip 深色金融质感样式，彻底根治 Windows 原生白底白字缺陷 */
QToolTip {
    background-color: #1e1f24;
    color: #eceff4;
    border: 1px solid #3d4048;
    border-radius: 6px;
    padding: 8px 12px;
    font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 9pt;
}
"""

def get_effective_ats_trade_date(now_dt: Optional[datetime.datetime] = None) -> Tuple[str, bool, str]:
    """[DRY] 获取与 ATS 及 cct 权威日历对齐的交易日信息。
    返回: (自然日 cur_today, 是否法定交易日 is_trade_day, 最后一个有效交易日 last_trade_day)
    """
    if now_dt is None:
        now_dt = datetime.datetime.now()
    cur_today = now_dt.strftime("%Y-%m-%d")
    try:
        from JohnsonUtil import commonTips as cct
        is_trade_day = bool(cct.get_day_istrade_date(now_dt.date()))
    except Exception:
        try:
            from JohnsonUtil import commonTips as cct
            is_trade_day = bool(cct.get_trade_date_status())
        except Exception:
            is_trade_day = now_dt.weekday() < 5
    try:
        from JohnsonUtil import commonTips as cct
        last_trade_day = cct.get_last_trade_date(cur_today)
        if hasattr(last_trade_day, 'strftime'):
            last_trade_day = last_trade_day.strftime('%Y-%m-%d')
        last_trade_day = str(last_trade_day).strip()[:10]
    except Exception:
        last_trade_day = cur_today
    return cur_today, is_trade_day, last_trade_day


_TIER_COLORS = {
    4: QColor("#ff5c5c"),
    3: QColor("#ffa64d"),
    2: QColor("#ffd75e"),
    1: QColor("#7fb3d5"),
    0: QColor("#6b6b7b"),
}

# 💡 专业列头悬浮说明：对齐 TK 指标悬浮卡片（指标名 / 一句话定义 / 判断依据）
def _tip(title: str, desc: str, rule: str) -> str:
    """生成统一版式的悬浮卡片 HTML：标题 + 定义 + 判断依据（配色对齐 TK 指标卡）。"""
    return (
        '<div style="max-width:360px;">'
        '<div style="font-size:13px;font-weight:600;color:#4dd0e1;">{}</div>'
        '<div style="font-size:12px;color:#eceff4;margin-top:5px;line-height:150%;">{}</div>'
        '<div style="font-size:12px;color:#c3e88d;margin-top:6px;line-height:150%;">判断依据：{}</div>'
        '</div>'
    ).format(title, desc, rule)


HEADER_TOOLTIPS: Dict[str, str] = {
    "时间": _tip(
        "🕒 时间 (time)",
        "该条信号被写入影子流的分时时点。",
        "09:30~10:00 先手爆发力最强；10:30 之后每过 10 分钟，追进的容错空间都在收窄。",
    ),
    "代码": _tip(
        "🔖 代码 (code)",
        "6 位证券代码。单击联动主图，上下键跟随，双击打开 SBC 分时图。",
        "仅展示当日进入评估池的标的，未进入池子的票不会出现在这里。",
    ),
    "名称": _tip("🏷 名称 (name)", "证券中文简称。", "名称与代码一一对应，缺失时按本地映射表回填。"),
    "现价": _tip(
        "💲 现价 (price)",
        "信号触发瞬间的分时成交价，是仓位与止损的计算基准。",
        "显示 -- 表示该条记录没有落行情（旧版本记录），不代表价格为 0。",
    ),
    "涨幅%": _tip(
        "📈 涨幅% (percent)",
        "信号发出时的当日涨幅，最新价相对昨收盘价的涨跌百分比。",
        "0%~5% 是最佳起爆区间；>6% 日内已透支，追高风险剧增；<0% 属于逆势信号，仅观察。",
    ),
    "级别": _tip(
        "🧬 梯度级别 · L0~L4",
        "按 RAR 分档给出的执行级别，级别直接决定仓位上限与进场方式。",
        "L4 主攻 30% / L3 参与 18% / L2 试仓 10% / L1 观察 4% / L0 仅记录；"
        "级别还会被大盘温度与先手时间双重封顶。",
    ),
    "RAR": _tip(
        "⚖️ RAR 风险调整分 (Risk-Adjusted Rating)",
        "综合买入位置、承接盘压、资金意图、大盘环境、相对强度，再扣除追高/拥挤/流动性风险后的总分（0~100）。",
        "分档按当日横截面分位（p98/p92/p80/p60）+ 绝对下限 68/60/52/45，当天排名越靠前级别越高，历史基准 ≥80分 为极强。",
    ),
    "位": _tip(
        "📍 位 · 位置质量 (position)",
        "买在这里的盈亏比：离止损多远、上方还有多少空间、处于日内什么位置。",
        "止损距离 2%~4.5% 最佳（太近易被扫、太远亏太多）；日内位置 0.2~0.8 加分，>0.85 顶部重罚。",
    ),
    "接": _tip(
        "🤝 接 · 承接质量 (support)",
        "拉上去之后有没有人接盘，衡量真实承接力度而不是涨幅本身。",
        "外盘买入占比 ≥60% 且五档买压 ≥60% 视为优质承接；这两项缺失时按剩余项归一，不按 0 分打死。",
    ),
    "意": _tip(
        "🎯 意 · 资金意图 (intent)",
        "拉升是果断主攻还是散户脉冲：看攻角、主力意图分、净拉升速度与增量量能。",
        "攻角 ≥70、意图分 ≥75、带量突破为佳；缺攻角/意图数据时按剩余项归一并在覆盖%里标注。",
    ),
    "环": _tip(
        "🌡 环 · 大盘环境 (regime)",
        "大盘温度、翻转状态与所属板块共振度的配合情况。",
        "45~62℃ 温和活跃最有利；<30℃ 冰点时首个排头兵最值钱；退潮期非龙头重罚。",
    ),
    "仓位%": _tip(
        "💰 建议仓位%",
        "级别基准仓位 × 温度系数 × 先手衰减系数，得到单票可用资金占比上限。",
        "单票上限 35%；组合总仓位上限 85%；L4 同时最多 2 只，超额自动降档而不是全砍。",
    ),
    "进场": _tip(
        "🚪 进场区间",
        "建议挂单或低吸的合理价格带，由当前价与 VWAP 推导。",
        "L2 只在 VWAP±0.5% 低吸不追价；L3 突破前高 2 根确认；L4 首波放量突破后回踩不破 VWAP。",
    ),
    "止损": _tip(
        "🛑 止损参考",
        "触发离场的硬性价格：底台/SBC 支撑 → 分时均价，逐级兜底。",
        "跌破即失效；L1/L2 用支撑-1.0%~VWAP-1.2%，L3/L4 用 VWAP-0.6%/支撑-0.5%。",
    ),
    "先手min": _tip(
        "⏱ 先手min (age)",
        "距离当日首次异动已过去的分钟数。先手越晚成本越高，回撤来临时操盘来不及响应，所以必须按时间衰减。",
        "≤10min 可到 L4；≤25min 封顶 L3；≤45min 封顶 L2；≤70min 封顶 L1；>70min 直接失效。",
    ),
    "来源": _tip(
        "🔗 来源 (source)",
        "这条梯度由谁产出。",
        "live_strategy = 实盘观测答案；回放档案独立保存，仅在对照页比较，不合并为实盘记录。",
    ),
    "更新时间": _tip(
        "🕘 更新时间",
        "该标的最后一次影子记录写入的时刻（HH:MM:SS）。",
        "超过 60 秒未更新即判定断流，此时价格与涨幅不再代表当前行情，状态栏会高亮告警。",
    ),
    "命中": _tip(
        "✅ 命中标记",
        "本次融合结论是否达到可执行梯度。",
        "✅ = 级别 ≥L2 或旧策略给出买入；空白 = 仅观察，不构成任何操作依据。",
    ),
    "覆盖%": _tip(
        "📶 覆盖% (coverage)",
        "参与加权的四轴中，有多少比例来自真实行情字段，用来判断这条结论有多可信。",
        "≥80% 视为完整；<80% 表示缺外盘/买压/攻角/意图/结构清晰度，结论标记为临时，只能作观察。",
    ),
    "MFE%": _tip(
        "🚀 MFE% 最大浮盈",
        "买入后全天最高价相对买入价的最大涨幅，衡量止盈空间。",
        "≥6% 说明有足够的止盈余量；<2% 表示上行天花板很低，不值得占仓位。",
    ),
    "MAE%": _tip(
        "🌊 MAE% 最大回撤",
        "买入后全天最低价相对买入价的最大跌幅，衡量回踩压力。",
        "回撤超过止损距离说明止损会被打掉；接近 0 说明进场点极稳。",
    ),
    "终收%": _tip(
        "🏁 终收%（全天最终收盘涨跌幅）",
        "标的在当日 15:00 最终收盘时的绝对涨跌幅（相对昨日收盘价）。",
        "【自动后验对照】：对比「涨幅%」（入局触发时）与「终收%」（全天收盘），\n"
        "若终收% > 涨幅%，说明入局后持续走强甚至封板；\n"
        "若终收% < 涨幅%，说明入局后发生冲高回落。",
    ),
    "收盘%": _tip(
        "🏁 收盘收益%",
        "持有至当天收盘的收益率，衡量日内封板或承接的最终结果。",
        ">0 表示信号方向正确；显著低于 MFE 说明盘中冲高回落、止盈未执行。",
    ),
    "温度℃": _tip(
        "🌡 市场温度",
        "全市场多头情绪指标，0~100℃。",
        "<30℃ 冰点（首发排头兵最值钱）；45~62℃ 温和活跃；>65℃ 过热，非龙头容易被埋。",
    ),
    "买入": _tip("🟢 买入时间", "T+1 模拟成交的执行时间。", "仅在回放/模拟链路出现，实盘以实际成交为准。"),
    "买入价": _tip("🟢 买入价", "模拟成交价格。", "用于计算该笔交易的盈亏与回撤基准。"),
    "时段": _tip("🕒 执行时段", "成交所在的分时时间窗口。", "早盘与尾盘的滑点特征不同，复盘时需分开看。"),
    "卖出": _tip("🔴 卖出时间", "次日按 T+1 规则离场的时间。", "A 股 T+1，当日买入无法当日卖出。"),
    "卖出价": _tip("🔴 卖出价", "次日平仓成交价格。", "用于结算该笔交易的最终盈亏。"),
    "盈亏%": _tip(
        "📊 盈亏%",
        "该笔交易扣除滑点后的最终盈亏百分比。",
        ">0 盈利；<0 亏损；结合 MFE/MAE 判断是信号问题还是执行问题。",
    ),
    "当日最低%": _tip(
        "📉 当日最低%",
        "买入当日盘中承受的最大下探幅度。",
        "下探超过止损线说明当日已被扫损，但因 T+1 无法离场，属于被锁风险。",
    ),
    "被锁止损": _tip(
        "🔒 被锁止损",
        "因 T+1 规则导致日内触及止损却无法当天卖出的锁定状态。",
        "出现即说明该笔交易的风险敞口被规则放大，需在仓位设计上预留缓冲。",
    ),
    "原因": _tip("📝 离场原因", "止盈减半、止损清仓或时间到期等退场归因。", "用于统计各类离场规则的胜率与盈亏比。"),
    "入局": _tip(
        "🚩 入局时间",
        "通过发令枪与证据链确认、进入实盘入局阶段的时间。",
        "入局越早（首异动后 3~10 分钟）胜率越高；超过 20 分钟才入局多为追高。",
    ),
    "入局价": _tip("🚩 入局价", "入局确认瞬间的现价。", "作为该次跟踪的盈亏基准。"),
    "当时涨幅%": _tip("📈 当时涨幅%", "入局确认时的日内涨幅。", "3%~6% 为常见入局区间，>8% 追高风险显著。"),
    "首异动": _tip(
        "⚡ 首异动时间",
        "该股全天首次被系统捕捉到放量/形态突破的时间。",
        "首异动与入局的时间差越小，说明信号确认越快、先手越足。",
    ),
    "首异动涨幅%": _tip("⚡ 首异动涨幅%", "首次异动时的涨幅。", "首异动涨幅越低，后续空间通常越大。"),
    "首→入%": _tip(
        "➡️ 首→入%",
        "从首次异动到确认入局之间的涨幅跨度。",
        "跨度 <2% 说明入局及时；>5% 说明确认过程消耗了大部分空间。",
    ),
    "持续分": _tip(
        "🧱 持续分 (persist)",
        "异动后分时维持在均价上方与高位承接的持续性得分。",
        "≥70 走势稳健；<40 多为脉冲拉升，容易一日游。",
    ),
    "证据数": _tip("🧾 证据数", "盘中累积确认的结构性量价证据笔数。", "证据越多结论越可靠，通常 ≥3 条才算成立。"),
    "证据链": _tip("🧾 证据链", "突破形态、放量特征、板块带头等连续判断的证据明细。", "可逐条回溯，用于复盘为什么给/不给这个级别。"),
    "之后MFE%": _tip("🚀 入局后 MFE%", "入局后全天达到的最高浮动收益。", "≥5% 说明入局点选得好；接近 0 说明入局即高点。"),
    "近10日上榜": _tip("📅 近10日上榜天数", "统计最近可用交易日内进入过梯度热榜的日期数，允许中间缺席后再次上榜。", "日期来自逐日热榜留痕、当日席位、结构合格或有效梯度事件；悬浮可查看命中日期和档案范围。"),
    "龙头突击联动": _tip("🚀 ATS 龙头突击联动", "匹配已运行龙头突击榜的最近内存结果。", "报价时段、计算时间和逐股行情时间均有效时才显示名次；未纳入扫描、缺报价、过期与历史日期分别标记。"),
    "涨停天梯联动": _tip("👑 ATS 涨停天梯联动", "匹配已运行涨停天梯的最近内存扫描。", "仅在行情时段内且扫描时间、输入帧时间和逐股行情时间均有效时展示；未纳入、过期与历史日期分开标记。"),
    "55188后验题材": _tip("🧭 55188 后验题材", "展示本地55188快照中已记录的题材标签和可见时间。", "仅用于事后对照，不作为盘中催化、梯度准入或真实资金净流入证据。"),
    "潮汐捕手联动": _tip("🌊 ATS 潮汐捕手联动", "匹配潮汐3D捕手实时内存快照的板块跟随强度与排位。", "展示该股在潮汐捕手中的Top名次与所属主线强度。"),
    "信号梯度": _tip("📶 多维信号梯度 (G0~G4)", "综合潮汐、热榜、龙头突击、天梯共振与板块跟随强度的分级。", "G4主升领涨 > G3共振确认 > G2板块跟强 > G1首现观察 > G0走弱淘汰。"),
    "跟踪天数": _tip("📅 跨日持续跟踪天数", "从首次挖掘日期起持续跟踪的交易日天数。", "支持多日优势股连续跟踪与主升浪验证。"),
    "累计浮盈%": _tip("💰 捕手基准累计浮盈%", "以首次捕手挖掘基准价为起点计算的观测累计浮盈百分比。", "仅作客观观测收益统计，不代表实盘成交。"),
    "盈利状态": _tip("🏆 多日盈利状态", "结合累计浮盈、峰值回撤与后半场退潮判定当前趋势盈利阶段。", "🔥主升盈利 / 📈稳健浮盈 / ⚠️回撤观察 / 🛑破位止损 / 🟡退潮预警 / 🔴退潮破位。"),
}


class _TipCard(QWidget):
    """自绘深色卡片：不依赖 QSS 与系统主题，底色/对比度稳定。

    为什么不用 QLabel + QSS：带 ToolTip 标志的顶层窗口在部分环境下不会绘制
    QSS 背景，浅色文字会直接落在系统白底上（实测就是"看不清"）。
    这里改为 WA_TranslucentBackground + paintEvent 自己画圆角矩形。
    """

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._body = QLabel(self)
        self._body.setTextFormat(Qt.TextFormat.RichText)
        self._body.setWordWrap(True)
        self._body.setStyleSheet("background:transparent;border:none;color:#eceff4;font-family:'Microsoft YaHei','Segoe UI',sans-serif;font-size:9pt;")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.addWidget(self._body)

    def set_html(self, html: str, max_width: int = 480) -> None:
        self._body.setMaximumWidth(max_width)
        self._body.setText(html)
        self._body.adjustSize()
        self.adjustSize()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setBrush(QColor("#1e1f24"))
        p.setPen(QPen(QColor("#3d4048"), 1))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 8, 8)


def _format_tip_card_html(raw_text: str) -> str:
    """将任意纯文本或富文本提示转换对齐图2设计的深色卡片 HTML 规范。"""
    raw_text = str(raw_text or "").strip()
    if not raw_text:
        return ""
    if re.match(r"<(?:div|html|table|p|span)\b", raw_text, re.IGNORECASE):
        return '<div style="color:#eceff4;font-family:Microsoft YaHei,Segoe UI,sans-serif;font-size:12px;line-height:150%;">' + raw_text + '</div>'

    lines = raw_text.splitlines()
    html_parts = ['<div style="color:#eceff4;font-family:Microsoft YaHei,Segoe UI,sans-serif;font-size:12px;line-height:150%;">']
    for idx, line in enumerate(lines):
        line = line.strip()
        line = escape(line)
        if not line:
            html_parts.append('<div style="height:5px;"></div>')
            continue
        if idx == 0 and ("：" not in line or len(line) <= 28):
            html_parts.append(f'<div style="font-size:13px;font-weight:600;color:#4dd0e1;margin-bottom:4px;">{line}</div>')
        elif line.startswith("判断依据：") or line.startswith("依据："):
            html_parts.append(f'<div style="color:#c3e88d;margin-top:4px;">{line}</div>')
        elif line.startswith("说明：") or line.startswith("提示：") or line.startswith("注意："):
            html_parts.append(f'<div style="color:#ffd75e;margin-top:4px;">{line}</div>')
        elif line.startswith("否决：") or "否决" in line:
            html_parts.append(f'<div style="color:#ff8080;margin-top:4px;">{line}</div>')
        else:
            html_parts.append(f'<div>{line}</div>')
    html_parts.append('</div>')
    return "".join(html_parts)


class UnifiedToolTipFilter(QObject):
    """全局深色卡片 ToolTip 拦截器。
    彻底拦截 Windows 原生 QTipLabel 白底白字渲染 Bug，100% 呈现 _TipCard 统一设计样式。
    """

    def __init__(self, parent_window: QWidget):
        super().__init__(parent_window)
        self.window = parent_window
        self._tip_card = _TipCard()

    def _hide_card(self) -> None:
        try:
            if self._tip_card is not None and self._tip_card.isVisible():
                if not (QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
                    self._tip_card.hide()
        except Exception:
            pass

    def eventFilter(self, obj, event):  # noqa: N802
        try:
            # 拖拽或鼠标按住期间绝不弹出/操作外部卡片，杜绝 Windows Input-Synchronous 循环崩溃 (0x8001010d)
            if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
                return False

            if not isinstance(obj, QWidget):
                return False

            # 仅处理隶属于当前监视器窗口体系的组件
            if obj != self.window and not self.window.isAncestorOf(obj) and getattr(obj, "window", lambda: None)() != self.window:
                return False

            et = event.type()

            if et == QEvent.Type.ToolTip:
                tip_text = ""
                view = obj if isinstance(obj, QAbstractItemView) else (
                    obj.parentWidget() if isinstance(obj, QWidget) else None)
                if isinstance(view, QHeaderView):
                    return False  # 列头由 HeaderToolTip 使用同款卡片处理。
                if isinstance(view, QAbstractItemView):
                    pos = view.viewport().mapFrom(obj, event.pos())
                    index = view.indexAt(pos)
                    if index.isValid():
                        tip_text = str(index.data(Qt.ItemDataRole.ToolTipRole) or "")
                        cold_value = index.data(Qt.ItemDataRole.UserRole + 100)
                        if isinstance(cold_value, (tuple, dict)):
                            from ats.fusion.observation import observation_summary
                            from ats.fusion.shadow_io import hydrate
                            evidence = (hydrate({"_raw_ref": cold_value[0], "_raw_digest": cold_value[1]}).get("observation_evidence")
                                        if isinstance(cold_value, tuple) else cold_value)
                            tip_text += "\n" + observation_summary(evidence)
                        title = str(view.model().headerData(index.column(), Qt.Orientation.Horizontal) or "")
                        if tip_text and title and not re.match(r"\s*<", tip_text):
                            tip_text = title + "\n" + tip_text
                if not tip_text and isinstance(obj, QWidget):
                    tip_text = obj.toolTip()

                if tip_text:
                    html = _format_tip_card_html(tip_text)
                    gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
                    screen = QApplication.screenAt(gpos) or QApplication.primaryScreen()
                    geo = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
                    self._tip_card.set_html(html, max_width=max(80, min(480, geo.width() - 44)))
                    card_w = self._tip_card.width()
                    card_h = self._tip_card.height()

                    target_x = gpos.x() + 14
                    target_y = gpos.y() + 18
                    if target_x + card_w > geo.right() - 8:
                        target_x = max(geo.left() + 8, gpos.x() - card_w - 6)
                    if target_y + card_h > geo.bottom() - 8:
                        target_y = max(geo.top() + 8, gpos.y() - card_h - 6)
                    target_x = max(geo.left() + 8, min(target_x, geo.right() - card_w - 8))
                    target_y = max(geo.top() + 8, min(target_y, geo.bottom() - card_h - 8))

                    self._tip_card.move(target_x, target_y)
                    self._tip_card.show()
                    self._tip_card.raise_()
                    return True
            elif et in (
                QEvent.Type.Leave,
                QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonDblClick,
                QEvent.Type.KeyPress,
                QEvent.Type.Wheel,
                QEvent.Type.WindowDeactivate,
                QEvent.Type.Hide,
            ):
                self._hide_card()
            elif et == QEvent.Type.MouseMove and self._tip_card.isVisible():
                self._hide_card()
        except Exception:
            pass
        try:
            return super().eventFilter(obj, event)
        except Exception:
            return False


class FusionCalendarDialog(QDialog):
    """交易日历模式选择器：深色金融终端风，高亮有影子/回放数据的交易日。"""

    def __init__(self, available_days: List[str], current_day: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📅 交易日历选择")
        self.setFixedSize(360, 420)
        self.setStyleSheet("""
            QDialog { background-color: #17171c; color: #eceff4; }
            QLabel { color: #d8d8e0; font-size: 9pt; }
            QCalendarWidget QWidget { alternate-background-color: #17171c; }
            QCalendarWidget QAbstractItemView:enabled {
                background-color: #14141a;
                color: #eceff4;
                selection-background-color: #3d4a68;
                selection-color: #00ff88;
                font-size: 9pt;
            }
            QCalendarWidget QToolButton {
                background-color: #24242e;
                color: #ffd75e;
                font-weight: bold;
                border: 1px solid #3a3a48;
                border-radius: 3px;
                padding: 4px;
            }
            QCalendarWidget QSpinBox {
                background-color: #202028;
                color: #eceff4;
                border: 1px solid #3a3a48;
            }
            QPushButton {
                background-color: #24242e;
                color: #e6e6f0;
                border: 1px solid #3a3a48;
                border-radius: 3px;
                padding: 4px 12px;
                font-size: 9pt;
            }
            QPushButton:hover { background-color: #30303e; border-color: #5a5a72; }
        """)
        self.selected_day = current_day
        self.available_days_set = set(available_days or [])

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        tip = QLabel("红色日期有有效分时缓存；无数据日期不可选择回放")
        tip.setStyleSheet("color:#ff6868; background:#202028; padding:5px 8px; border-radius:4px;")
        lay.addWidget(tip)

        self.calendar = QCalendarWidget(self)
        self.calendar.setGridVisible(False)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        unavailable_fmt = QTextCharFormat()
        unavailable_fmt.setForeground(QColor("#707078"))
        for weekday in Qt.DayOfWeek:
            self.calendar.setWeekdayTextFormat(weekday, unavailable_fmt)

        cur_qdate = QDate.fromString(current_day, "yyyy-MM-dd")
        if cur_qdate.isValid():
            self.calendar.setSelectedDate(cur_qdate)

        avail_fmt = QTextCharFormat()
        avail_fmt.setForeground(QColor("#ff6868"))
        f = avail_fmt.font()
        f.setBold(True)
        avail_fmt.setFont(f)

        for d_str in self.available_days_set:
            qd = QDate.fromString(d_str, "yyyy-MM-dd")
            if qd.isValid():
                self.calendar.setDateTextFormat(qd, avail_fmt)

        self.calendar.activated.connect(self._on_date_selected)
        self.calendar.selectionChanged.connect(self._guard_selection)
        lay.addWidget(self.calendar)

        btn_box = QHBoxLayout()
        btn_today = QPushButton("🎯 最后一个交易日")
        btn_today.clicked.connect(self._select_last_trade_day)
        btn_box.addWidget(btn_today)

        btn_ok = QPushButton("确认选择")
        btn_ok.setEnabled(bool(self.available_days_set))
        btn_ok.setStyleSheet("background-color: #2a3a5a; color: #00ff88; font-weight: bold;")
        btn_ok.clicked.connect(self._on_ok)
        btn_box.addWidget(btn_ok)

        lay.addLayout(btn_box)
        if self.selected_day not in self.available_days_set:
            self.selected_day = max(self.available_days_set, default="")
            if self.selected_day:
                self.calendar.setSelectedDate(QDate.fromString(self.selected_day, "yyyy-MM-dd"))

    def _guard_selection(self):
        day = self.calendar.selectedDate().toString("yyyy-MM-dd")
        if day in self.available_days_set:
            self.selected_day = day
        elif self.selected_day:
            self.calendar.blockSignals(True)
            self.calendar.setSelectedDate(QDate.fromString(self.selected_day, "yyyy-MM-dd"))
            self.calendar.blockSignals(False)

    def _on_date_selected(self, qdate: QDate) -> None:
        if qdate.toString("yyyy-MM-dd") not in self.available_days_set:
            return
        self.selected_day = qdate.toString("yyyy-MM-dd")
        self.accept()

    def _select_last_trade_day(self) -> None:
        last_trade_day = max(self.available_days_set, default="")
        qd = QDate.fromString(last_trade_day, "yyyy-MM-dd")
        if qd.isValid():
            self.calendar.setSelectedDate(qd)
            self.selected_day = last_trade_day

    def _on_ok(self) -> None:
        qd = self.calendar.selectedDate()
        if qd.toString("yyyy-MM-dd") not in self.available_days_set:
            return
        self.selected_day = qd.toString("yyyy-MM-dd")
        self.accept()


class _KeyNavLinker(QObject):
    """上下键联动：键盘移动当前行后主动联动主图。

    为什么不只靠 selectionModel().currentChanged：
    表格每 2 秒会按影子文件变化重建，重建过程中 current 索引会被清空/恢复，
    期间键盘移动产生的 currentChanged 可能被吞掉，表现为"只有点击联动"。
    这里在按键后延迟一拍读当前行，直接联动，不依赖信号时序。
    """

    _KEYS = (
        Qt.Key.Key_Up,
        Qt.Key.Key_Down,
        Qt.Key.Key_PageUp,
        Qt.Key.Key_PageDown,
        Qt.Key.Key_Home,
        Qt.Key.Key_End,
    )

    def __init__(self, dialog, table: QTableWidget):
        super().__init__(table)
        self.dialog = dialog
        self.table = table
        table.installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802
        try:
            if event.type() == QEvent.Type.KeyPress and event.key() in self._KEYS:
                QTimer.singleShot(0, self._link_current)
        except Exception:
            pass
        return False

    def _link_current(self) -> None:
        try:
            row = self.table.currentRow()
            if row < 0:
                return
            code, name = self.dialog._get_row_code_name(self.table, row)
            if code:
                self.dialog._link_main_stock(code, name)
        except Exception:
            pass


class HeaderToolTip(QObject):
    """表头悬浮说明：深色卡片（对齐 TK 指标悬浮样式），替代 Qt 默认灰底纯文本提示。

    - 悬停表头即弹出「指标名 / 定义 / 判断依据」三段式卡片；
    - 自动避开屏幕边缘，鼠标移出表头立即收起；
    - 不拦截点击，不抢焦点。
    """

    def __init__(self, table: QTableWidget):
        super().__init__(table)
        self.table = table
        self._label: Optional["_TipCard"] = None
        self._hover_idx = -1
        self._pending_html = ""
        self._pending_pos = None
        header = table.horizontalHeader()
        header.setMouseTracking(True)
        header.installEventFilter(self)
        try:
            header.viewport().installEventFilter(self)
        except Exception:
            pass
        # 用"悬停 450ms"驱动卡片，不依赖 Qt 的 ToolTip 事件路由（实测会被系统提示抢走）
        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.setInterval(450)
        self._delay.timeout.connect(self._show_pending)

    def _ensure_label(self) -> "_TipCard":
        if self._label is not None:
            try:
                self._label.isVisible()   # C++ 对象已被销毁时会抛 RuntimeError
                return self._label
            except RuntimeError:
                self._label = None
        self._label = _TipCard()
        return self._label

    def _hide(self) -> None:
        lbl = self._label
        if lbl is None:
            return
        try:
            if lbl.isVisible():
                lbl.hide()
        except RuntimeError:
            self._label = None

    def _show(self, gpos, html: str) -> None:
        lbl = self._ensure_label()
        lbl.set_html(html)
        w, h = lbl.width(), lbl.height()
        x, y = gpos.x() + 14, gpos.y() + 20
        try:
            screen = QApplication.screenAt(gpos) or QApplication.primaryScreen()
            geo = screen.availableGeometry() if screen else None
            if geo is not None:
                if x + w > geo.right():
                    x = geo.right() - w - 6
                if y + h > geo.bottom():
                    y = gpos.y() - h - 10
                x = max(geo.left() + 4, x)
                y = max(geo.top() + 4, y)
        except Exception:
            pass
        lbl.move(x, y)
        lbl.show()
        lbl.raise_()

    def _get_logical_index(self, obj, pos) -> int:
        header = self.table.horizontalHeader()
        try:
            p = pos
            if obj is header and hasattr(header, "viewport") and header.viewport():
                p = header.viewport().mapFrom(header, pos)
            return int(header.logicalIndexAt(p))
        except Exception:
            return -1

    def _html_at_index(self, idx: int) -> str:
        """取指定逻辑列索引的说明 HTML；取不到返回空串。"""
        if idx < 0:
            return ""
        item = self.table.horizontalHeaderItem(int(idx))
        if item is None:
            return ""
        text = item.text().strip()
        if text in HEADER_TOOLTIPS:
            return HEADER_TOOLTIPS[text]
        for k, v in HEADER_TOOLTIPS.items():
            if k == text or text.startswith(k) or k.startswith(text):
                return v
        return ""

    def _show_pending(self) -> None:
        # 若鼠标左键按下（正拖拽调整列宽）或窗口正在移动，绝不弹出卡片打断 Windows 输入同步循环
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            self._pending_html = ""
            self._pending_pos = None
            return
        if self._pending_html and self._pending_pos is not None:
            self._show(self._pending_pos, self._pending_html)

    def eventFilter(self, obj, event):  # noqa: N802
        try:
            et = event.type()
            if et == QEvent.Type.MouseMove:
                if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
                    self._delay.stop()
                    self._hide()
                    self._hover_idx = -1
                    return False
                idx = self._get_logical_index(obj, event.pos())
                if idx != self._hover_idx:
                    self._hover_idx = idx
                    self._delay.stop()
                    self._hide()
                    if idx >= 0:
                        html = self._html_at_index(idx)
                        if html:
                            self._pending_html = html
                            self._pending_pos = (
                                event.globalPosition().toPoint()
                                if hasattr(event, "globalPosition")
                                else event.globalPos()
                            )
                            self._delay.start()
                return False
            if et == QEvent.Type.ToolTip:
                idx = self._get_logical_index(obj, event.pos())
                if idx >= 0:
                    html = self._html_at_index(idx)
                    if html:
                        self._pending_html = html
                        self._pending_pos = (
                            event.globalPosition().toPoint()
                            if hasattr(event, "globalPosition")
                            else event.globalPos()
                        )
                        self._show_pending()
                        return True
                return False
            if et in (
                QEvent.Type.Leave,
                QEvent.Type.MouseButtonPress,
                QEvent.Type.Hide,
                QEvent.Type.Scroll,
            ):
                self._delay.stop()
                self._hover_idx = -1
                self._hide()
        except Exception:
            self._hide()
        return False



class FusionSearchLineEdit(QLineEdit):
    """梯度监视器专用快速搜索输入框。

    特性：
    - 支持股票代码 (code) 与名称 (name) 模糊查询；
    - 支持右键弹出中文菜单一键粘贴 (📋 粘贴)，剪切，复制，清空；
    - 鼠标中键一键粘贴剪贴板代码；
    - 带有清除按钮 (ClearButton)；
    - 支持 Enter/Return 快速选中第一个匹配行并联动主图；
    - 支持 Esc 键清空搜索。
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("🔍 搜索代码/名称...")
        self.setClearButtonEnabled(True)
        self.setToolTip("输入股票代码 (如 600688/688) 或名称 (如 上海石化) 模糊查询\n支持右键菜单一键黏贴，按 Enter 键快速定位联动")
        self.setStyleSheet(
            "QLineEdit { "
            "  background-color: #202028; color: #e6e6f0; "
            "  border: 1px solid #3a3a48; border-radius: 3px; "
            "  padding: 2px 6px; font-size: 8.5pt; "
            "  min-width: 140px; max-width: 180px; "
            "} "
            "QLineEdit:focus { border: 1px solid #7fb3d5; background-color: #252530; }"
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            clip = QApplication.clipboard()
            text = clip.text().strip() if clip else ""
            if text:
                self.setText(text)
                event.accept()
                return
        super().mousePressEvent(event)

    def contextMenuEvent(self, event) -> None:
        """支持右键菜单一键粘贴及常用快捷操作。"""
        menu = QMenu(self)
        clip = QApplication.clipboard()
        clip_text = clip.text().strip() if clip else ""

        # 1. 粘贴 (支持直接黏贴剪贴板内容)
        act_paste = menu.addAction("📋 粘贴 (Paste)")
        act_paste.setShortcut("Ctrl+V")
        act_paste.setEnabled(bool(clip_text))

        def _do_paste() -> None:
            c_text = QApplication.clipboard().text().strip()
            if c_text:
                if self.hasSelectedText():
                    self.insert(c_text)
                elif not self.text():
                    self.setText(c_text)
                else:
                    self.insert(c_text)

        act_paste.triggered.connect(_do_paste)

        menu.addSeparator()

        # 2. 剪切
        act_cut = menu.addAction("✂️ 剪切 (Cut)")
        act_cut.setShortcut("Ctrl+X")
        act_cut.setEnabled(self.hasSelectedText() and not self.isReadOnly())
        act_cut.triggered.connect(self.cut)

        # 3. 复制
        act_copy = menu.addAction("📄 复制 (Copy)")
        act_copy.setShortcut("Ctrl+C")
        act_copy.setEnabled(self.hasSelectedText())
        act_copy.triggered.connect(self.copy)

        # 4. 全选
        act_select_all = menu.addAction("全选 (Select All)")
        act_select_all.setShortcut("Ctrl+A")
        act_select_all.setEnabled(bool(self.text()))
        act_select_all.triggered.connect(self.selectAll)

        menu.addSeparator()

        # 5. 清空
        act_clear = menu.addAction("❌ 清空 (Clear)")
        act_clear.setEnabled(bool(self.text()))
        act_clear.triggered.connect(self.clear)

        menu.exec(event.globalPos())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self.text():
                self.clear()
                event.accept()
                return
        super().keyPressEvent(event)


def get_ats_custom_extra_cols() -> List[str]:
    """获取用户在 global.ini 中配置的 ats_col 自定义扩展列（排除已有的基础固定字段）"""
    try:
        from JohnsonUtil import commonTips as cct
        cfg_cols = getattr(cct, 'ats_col', []) or getattr(cct.CFG, 'ats_col', []) or []
    except Exception:
        cfg_cols = ['ch_bc2']

    BASE_EXCLUDE = {
        'code', 'name', 'price', 'close', 'trade', 'pct', 'percent',
        'tier', 'rar', 'size_pct', 'entry', 'stop', 'mfe', 'mae', 'time',
        'update_time', 'source', 'hit', 'coverage', 'temp', 'position',
        'support', 'intent', 'regime', 'enter_time', 'enter_price',
        'enter_pct', 'first_time', 'first_pct', 'since_first_pct',
        'persist', 'evidence_n', 'chain', 'close_ret', 'day_close', 'day_close_pct'
    }
    extra = []
    seen = set(BASE_EXCLUDE)
    for c in cfg_cols:
        c_str = str(c).strip()
        if c_str and c_str.lower() not in seen:
            extra.append(c_str)
            seen.add(c_str.lower())
    return extra


def get_ats_col_display_name(col_name: str) -> str:
    """根据 vis_column_map 将自定义列名转换为界面中文/展示名"""
    try:
        from JohnsonUtil import commonTips as cct
        col_map = getattr(cct, 'vis_column_map', {}) or {}
    except Exception:
        col_map = {}
    return col_map.get(col_name, col_map.get(col_name.lower(), col_name.upper()))


# 各表基础固定表头定义
_LIVE_BASE_HEADERS = [
    "级别", "代码", "名称", "现价", "涨幅%", "RAR", "位", "接", "意", "环", "仓位%", "进场", "止损", "先手min", "来源",
    "更新时间", "命中", "覆盖%",
]

_REPLAY_BASE_HEADERS = [
    "时间", "代码", "名称", "现价", "涨幅%", "终收%", "级别", "RAR", "仓位%", "MFE%", "MAE%", "收盘%", "温度℃",
    "历史换手%", "历史量比", "特征日期",
]

_TRADES_BASE_HEADERS = [
    "代码", "名称", "买入", "买入价", "时段", "卖出", "卖出价", "盈亏%", "当日最低%", "被锁止损", "原因",
]

_TRACK_BASE_HEADERS = [
    "代码", "名称", "入局", "入局价", "当时涨幅%", "首异动", "首异动涨幅%", "首→入%",
    "持续分", "证据数", "证据链", "之后MFE%", "MAE%", "收盘%",
]

_HOT_POOL_HEADERS = [
    "席位", "代码", "名称", "板块确认", "所属板块/脉冲", "席位分", "领先时差",
    "现价", "涨幅%", "板块超额%", "10V状态", "分时承接", "首次观察",
    "首次提示", "入池来源", "持续根数", "分时观测回撤%", "状态/退榜原因",
    "优先级", "末次有效价", "数据更新于", "方向成交额估算(万)", "真实资金核验", "流通市值(亿)", "成交额(亿)",
    "近5次强度(时序)", "较前日Δ", "最近结构变化", "历史结构梯度",
    "近10日上榜", "龙头突击联动", "涨停天梯联动", "55188后验题材",
    "潮汐捕手联动", "信号梯度", "跟踪天数", "累计浮盈%", "盈利状态",
]

# 各表默认列宽（仅在从未保存过布局时使用；用户调整后由 ATS 表头持久化接管）
_DEFAULT_COL_WIDTHS: Dict[str, List[int]] = {
    "tbl_live": [56, 74, 104, 76, 78, 64, 52, 52, 52, 52, 64, 108, 78, 70, 104, 82, 52, 62],
    "tbl_replay": [70, 74, 104, 76, 78, 78, 56, 64, 64, 64, 64, 64, 62, 82, 76, 100],
    "tbl_trades": [74, 104, 64, 76, 60, 64, 76, 72, 78, 78, 200],
    "tbl_track": [74, 104, 60, 76, 84, 76, 88, 72, 64, 60, 220, 74, 64, 64],
    "tbl_hot_pool": [112, 74, 94, 88, 110, 76, 76, 74, 74, 78, 100, 110, 100, 80, 100, 64, 74, 120,
                     130, 90, 122, 132, 100, 112, 112, 250, 78, 130, 110, 112, 145, 135, 170,
                     125, 96, 76, 84, 92],
}


_RAMDISK_DIR_CACHE: List[Optional[str]] = []


def _detect_ramdisk_dir() -> Optional[str]:
    """系统自适应探测影子 RAMDisk 目录（严格禁止硬编码盘符或盲目写入探针触发阻塞）。"""
    if _RAMDISK_DIR_CACHE:
        return _RAMDISK_DIR_CACHE[0]
    try:
        from JohnsonUtil import commonTips as cct
        candidate = cct.get_ramdisk_path("fusion_shadow")
        if candidate and os.path.isdir(os.path.dirname(candidate)):
            os.makedirs(candidate, exist_ok=True)
            _RAMDISK_DIR_CACHE.append(candidate)
            return candidate
    except Exception:
        pass
    _RAMDISK_DIR_CACHE.append(None)
    return None


def _shadow_dir_candidates() -> List[str]:
    """所有可能存放影子日志的目录，按"当前运行根优先"排序。

    为什么需要多根：换构建/换部署目录后 app_root 会变，当日流水还留在旧目录，
    只接受显式配置根和 get_app_root，避免工作目录或解包目录混入持久化入口。
    """
    selected_root = str(load_config_node("fusion_trade_center_root", "") or "").strip()
    if selected_root:
        return [os.path.join(selected_root, "logs", "fusion_shadow")]
    roots: List[str] = []
    env_root = os.environ.get("INSTOCK_APP_ROOT")
    if env_root:
        roots.append(env_root)
    try:
        from sys_utils import get_app_root  # type: ignore

        roots.append(get_app_root())
    except Exception:
        pass

    dirs: List[str] = []
    for root in roots:
        if not root:
            continue
        d = os.path.join(root, "logs", "fusion_shadow")
        if d not in dirs:
            dirs.append(d)
    return dirs


def _day_file_candidates(day: str) -> List[str]:
    """当日影子文件的所有候选路径（Ramdisk 优先）。"""
    from ats.fusion.shadow_io import day_paths, log_directories
    paths = []
    for directory in _shadow_dir_candidates():
        paths.extend(day_paths(log_directories(directory), day or today_str()))
    # 兼容旧版 UI 快照目录，生产新分片使用按应用根隔离的目录。
    if not str(load_config_node("fusion_trade_center_root", "") or "").strip():
        ram = _detect_ramdisk_dir()
        if ram:
            paths.extend(day_paths([ram], day or today_str()))
    return paths


def _resolve_day_file(day: str) -> Optional[str]:
    """当日的可读文件：多个候选里取修改时间最新的那个（Ramdisk 更新时用 Ramdisk）。"""
    best: Optional[str] = None
    best_mtime = -1.0
    for p in _day_file_candidates(day):
        try:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                if p.endswith(".gz") and best and not best.endswith(".gz"):
                    continue
                if best and best.endswith(".gz") and not p.endswith(".gz"):
                    best, best_mtime = p, -1.0
                m = os.path.getmtime(p)
                if m > best_mtime:
                    best, best_mtime = p, m
        except Exception:
            continue
    return best


def _resolved_day_paths(path, day):
    """合并所选应用根的全部 PID 分片，避免把不同部署目录混成一条流。"""
    from ats.fusion.shadow_io import day_paths, log_directories
    directory = os.path.normcase(os.path.dirname(os.path.abspath(path)))
    for root in _shadow_dir_candidates():
        directories = log_directories(root)
        if directory in {os.path.normcase(os.path.abspath(p)) for p in directories}:
            return day_paths(directories, day)
    return day_paths([os.path.dirname(path)], day)


def _resolve_shadow_file(day: str) -> Tuple[Optional[str], str]:
    """返回 (文件路径, 实际交易日)。当日无数据时回退到最近一个有数据的交易日，永不返回白板。"""
    d_str = day or today_str()
    path = _resolve_day_file(d_str)
    if path:
        return path, d_str

    # 当日没有任何数据：找所有候选目录里最近的一个交易日文件
    newest_path: Optional[str] = None
    newest_day = ""
    newest_mtime = -1.0
    from ats.fusion.shadow_io import log_directories, LOG_NAME
    directories = [p for directory in _shadow_dir_candidates() for p in log_directories(directory)]
    if not str(load_config_node("fusion_trade_center_root", "") or "").strip() and _detect_ramdisk_dir():
        directories.append(_detect_ramdisk_dir())
    for d in directories:
        if not d or not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for nm in names:
            if not LOG_NAME.fullmatch(nm):
                continue
            p = os.path.join(d, nm)
            try:
                if os.path.getsize(p) <= 0:
                    continue
                m = os.path.getmtime(p)
            except Exception:
                continue
            if m > newest_mtime:
                newest_path, newest_day, newest_mtime = p, nm[:10], m
    return newest_path, (newest_day or d_str)


def _shadow_storage_paths(day: str = "") -> Tuple[str, Optional[str]]:
    """返回 (本地主落盘路径, Ramdisk高速快照路径) 双通道元组"""
    d_str = day or today_str()
    from sys_utils import get_app_root
    root = get_app_root()
    primary_path = os.path.join(root, "logs", "fusion_shadow", "{}.jsonl".format(d_str))

    ramdisk_dir = _detect_ramdisk_dir()
    ramdisk_path = os.path.join(ramdisk_dir, "{}.jsonl".format(d_str)) if ramdisk_dir else None
    return primary_path, ramdisk_path


def _shadow_log_path(day: str = "") -> str:
    primary, _ = _shadow_storage_paths(day)
    return primary


def _plain_tip(html: str) -> str:
    """把卡片 HTML 降级成纯文本，作为系统提示的兜底（白底黑字至少可读）。"""
    txt = re.sub(r"<br\s*/?>", "\n", html or "")
    txt = re.sub(r"</div>", "\n", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    return txt.strip()


def _fmt_hms(ts: float) -> str:
    """epoch 秒 → HH:MM:SS；无效值返回空串。"""
    try:
        v = float(ts)
    except Exception:
        return ""
    if v <= 0:
        return ""
    try:
        return datetime.datetime.fromtimestamp(v).strftime("%H:%M:%S")
    except Exception:
        return ""


def _in_trading_session(ts: float, allow_premarket: bool = False) -> bool:
    """记录是否落在交易时段。默认仅认连续竞价时段（09:30~11:30, 13:00~15:00）。

    09:15~09:29 为集合竞价阶段，未发生正式连续竞价撮合，报价为虚拟快照；
    赛马跟踪入局必须从 09:30 正式开盘连续竞价开始，绝不能把集合竞价试盘假价格当作入局点。
    """
    try:
        v = float(ts)
    except Exception:
        return False
    if v <= 0:
        return False
    try:
        hm = datetime.datetime.fromtimestamp(v).strftime("%H:%M:%S")
        if allow_premarket:
            return "09:15:00" <= hm <= "15:05:00"
        return ("09:30:00" <= hm <= "11:30:05") or ("13:00:00" <= hm <= "15:00:05")
    except Exception:
        return False


def _row_is_hit(rec: Dict[str, Any]) -> bool:
    """梯度命中以融合结果为准；仅旧格式缺少融合结果时兼容旧策略。"""
    try:
        tier = int((rec.get("fusion") or {}).get("tier") or 0)
    except Exception:
        tier = 0
    if isinstance(rec.get("fusion"), dict) and "tier" in rec["fusion"]:
        return tier >= 2
    if "hit" in rec:
        return bool(rec["hit"])
    action = str((rec.get("legacy") or {}).get("action") or "")
    return action in ("买入", "加仓", "BUY", "ADD")


def _row_is_structure_opportunity(rec: Dict[str, Any]) -> bool:
    """判断单行是否属于多周期 VWAP 【结构机会】黄金标的。

    操盘手核心实战心法：
    1. 命中 10 日 VWAP 结构预判 (is_structure_prejudged == 1.0)；
    2. 或昨日洗盘充分重心不破底 (wash_quality == 1.0)；
    3. 或昨日大阳突破带头总龙头 (prev_strong_vwap == 1.0 或 is_prime_leader == 1.0)；
    4. 或分时命中核心形态：结构预判验证、十日洗盘悬空突破、箱体悬空突破；
    5. 或证据链中明确包含结构预判、总龙头等关键词。
    """
    if not isinstance(rec, dict):
        return False
    fusion = rec.get("fusion") or {}
    extra = rec.get("extra") or fusion.get("extra") or {}
    struct = rec.get("struct") or {}
    patterns = list(rec.get("patterns") or fusion.get("patterns") or fusion.get("evidence") or [])
    p_str = " ".join(str(p) for p in patterns)

    # 0. 结构时间轴优先：已失守/已剔除的票不再算"结构机会"（价格走坏了就要让位）
    _status = str(struct.get("status") or rec.get("struct_status") or "")
    if _status in ("BROKEN", "EVICTED"):
        return False
    if _status == "CONFIRMED":
        return True
    if (rec.get("launch_signal") or {}).get("type") in ("A", "B"):
        return True

    # 1. 优先从紧凑结构字典 struct、顶层字段或 extra 提取结构预判标识
    if float(struct.get("is_structure_prejudged") or rec.get("is_structure_prejudged") or extra.get("is_structure_prejudged") or 0.0) == 1.0:
        return True
    if float(struct.get("wash_quality") or rec.get("wash_quality") or extra.get("wash_quality") or 0.0) == 1.0:
        return True
    if float(struct.get("prev_strong_vwap") or rec.get("prev_strong_vwap") or extra.get("prev_strong_vwap") or 0.0) == 1.0:
        return True
    if float(struct.get("is_prime_leader") or rec.get("is_prime_leader") or extra.get("is_prime_leader") or 0.0) == 1.0:
        return True

    # 2. 命中核心结构形态
    for pat in ("结构预判验证", "十日洗盘悬空突破", "箱体悬空突破", "多周期VWAP金叉"):
        if pat in p_str:
            return True

    # 3. 证据链关键词兜底 (补齐 结构验证、🎯结构验证、🚀板块总龙头)
    chain = str((fusion.get("tracker") or {}).get("chain") or " ".join(str(e) for e in (fusion.get("evidence") or [])))
    if any(k in chain for k in ("结构预判", "结构验证", "结构强势", "十日洗盘", "总龙头", "3V10V粘合")):
        return True
    return False


_SHADOW_CURSORS: Dict[Tuple[str, Tuple[str, ...]], Any] = {}
_SHADOW_ROWS_SNAPSHOT: Dict[Tuple[str, Tuple[str, ...]], Tuple[int, List[Dict[str, Any]]]] = {}
_SHADOW_SERIES_SNAPSHOT = {}  # at most two dates, one compressed version per date
_SHADOW_RETENTION_DEFAULT = 20000
_SHADOW_CACHE_LOCK = threading.RLock()


def _shadow_retention_records() -> int:
    """内存驻留条数上限（可配）。

    实测单条记录解析后约 38KB，2 万条约 750MB；赛马视图需要当日过程序列，
    因此默认不压缩。内存吃紧时把 `fusion_shadow_retention_records` 调到
    8000 可省约 440MB，代价是当日更早的序列点被裁掉。
    """
    try:
        value = int(load_config_node("fusion_shadow_retention_records", _SHADOW_RETENTION_DEFAULT) or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value >= 500 else _SHADOW_RETENTION_DEFAULT


def _shadow_dataset(paths: Sequence[str], src_day: str, max_records: int = 20000):
    """当日分片的唯一增量游标：看板与赛马共用一次解析。

    旧实现 rows/series 各建一份"按文件指纹"的缓存，交易时段文件每几秒追加一次，
    指纹必然变化 → 缓存必然失效 → 每次刷新把 200MB+ 分片整份重解析两遍（实测
    12.6 秒/次），并把最多 8~12 份全量副本留在内存里。现在改为按字节偏移增量
    读取：稳态零解析，新增一行只解析一行。
    """
    from ats.fusion.shadow_io import DayLogCursor

    key = (src_day, tuple(str(p) for p in paths))
    cursor = _SHADOW_CURSORS.get(key)
    if cursor is None:
        for stale in [k for k in _SHADOW_CURSORS if k[0] == src_day]:
            _SHADOW_CURSORS.pop(stale, None)
            _SHADOW_ROWS_SNAPSHOT.pop(stale, None)
        # 浏览历史日期时限制驻留天数，避免每切一天就累积一份 2 万条记录。
        while len(_SHADOW_CURSORS) >= 2:
            stale = next(iter(_SHADOW_CURSORS))
            _SHADOW_CURSORS.pop(stale, None)
            _SHADOW_ROWS_SNAPSHOT.pop(stale, None)
        cursor = DayLogCursor(max_records=max_records, compact=True)
        _SHADOW_CURSORS[key] = cursor
    else:
        # dict 保持插入顺序；命中日期移到末尾，淘汰最久未查看的日期。
        _SHADOW_CURSORS.pop(key)
        _SHADOW_CURSORS[key] = cursor
    cursor.refresh(paths)
    if cursor.errors:
        logger.warning("[FusionLadder] 影子读取异常: %s", cursor.errors[:5])
    return key, cursor


def _shadow_rows(paths: Sequence[str], src_day: str, max_records: int = 20000) -> List[Dict[str, Any]]:
    """游标内记录的只读快照；同一版本号内不重复复制列表。"""
    with _SHADOW_CACHE_LOCK:
        key, cursor = _shadow_dataset(paths, src_day, max_records)
        cached = _SHADOW_ROWS_SNAPSHOT.get(key)
        if cached is not None and cached[0] == cursor.version:
            return cached[1]
        rows = cursor.rows()
        _SHADOW_ROWS_SNAPSHOT[key] = (cursor.version, rows)
        return rows


def load_live_series(day: str = "", max_lines: int = None, allow_fallback: bool = True) -> Dict[str, List[Dict[str, Any]]]:
    """按 code 返回当日全部影子记录（时间升序），供赛马跟踪等"过程类"视图使用。

    与 `load_live_rows` 的区别：那个只保留每只票最新一条（看板用），
    这个保留整条时间序列，才能算出入局时间、入局后 MFE/MAE、持续分。
    过程视图保留全日记录；压缩缓存按分片版本失效，不使用展示游标的尾部截断。
    """
    path = _resolve_shadow_file(day)[0] if allow_fallback else _resolve_day_file(day)
    if not path or not os.path.exists(path):
        return {}
    path_day = os.path.basename(path)[:10]
    try:
        from ats.fusion.shadow_io import record_ts, read_paths, file_signature
        paths = _resolved_day_paths(path, path_day)
        signature = file_signature(paths)
        key = (path_day, tuple(paths), max_lines)
        with _SHADOW_CACHE_LOCK:
            cached = _SHADOW_SERIES_SNAPSHOT.get(key)
            if cached and cached[0] == signature:
                return cached[1]
        records, errors = read_paths(paths, packed=True)
        if errors:
            logger.warning("[FusionLadder] 历史分片读取异常: %s", errors[:5])
        tail = sorted((r for r in records if record_ts(r) is not None), key=record_ts)
        if max_lines and max_lines > 0:
            tail = tail[-int(max_lines):]
    except (OSError, ValueError, TypeError):
        logger.exception("[FusionLadder] 影子分片读取失败")
        return {}

    series: Dict[str, List[Dict[str, Any]]] = {}
    for rec in tail:
        from ats.fusion.source_identity import record_matches_day, is_replay_record
        decoded = rec.decode()
        if is_replay_record(decoded) or not record_matches_day(decoded, path_day):
            continue
        code = str(rec.get("code") or "").split(".")[0].zfill(6)
        if not code:
            continue
        if not decoded.get("name"):
            rec._name = name_of(code)
        series.setdefault(code, []).append(rec)
    for recs in series.values():
        recs.sort(key=lambda r: float(r.get("ts") or 0.0))
    with _SHADOW_CACHE_LOCK:
        for stale in list(_SHADOW_SERIES_SNAPSHOT):
            if stale[0] == path_day:
                _SHADOW_SERIES_SNAPSHOT.pop(stale)
        while len(_SHADOW_SERIES_SNAPSHOT) >= 2:
            _SHADOW_SERIES_SNAPSHOT.pop(next(iter(_SHADOW_SERIES_SNAPSHOT)))
        _SHADOW_SERIES_SNAPSHOT[key] = (signature, series)
    return series


def _record_key(rec: Dict[str, Any]) -> Tuple[str, float]:
    code = str(rec.get("code") or "").split(".")[0].zfill(6)
    try:
        ts = round(float(rec.get("ts") or 0.0), 3)
    except Exception:
        ts = 0.0
    return (code, ts)


def _merge_records(path: str, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把新记录并入已有流水：按 (code, ts) 去重追加，绝不丢弃已有行。

    旧实现是"用新列表整体覆盖文件"，收盘沉淀与回放回补都会把当日几万行流水
    截断成几十行（10-23 的文件只剩 772 字节就是这么来的）。
    """
    kept: List[Dict[str, Any]] = []
    seen = set()
    try:
        if os.path.exists(path):
            from ats.fusion.shadow_compression import open_text_auto
            with open_text_auto(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    key = _record_key(rec)
                    if key in seen:
                        continue
                    seen.add(key)
                    kept.append(rec)
    except Exception as exc:
        logger.debug("[FusionLadder] 合并读取旧流水失败: %s", exc)

    added = 0
    for rec in records:
        key = _record_key(rec)
        if key in seen:
            continue
        seen.add(key)
        kept.append(rec)
        added += 1
    logger.debug("[FusionLadder] 影子流水合并: 已有 %d 行, 新增 %d 行", len(kept) - added, added)
    return kept


def _atomic_write_lines(path: str, records: List[Dict[str, Any]]) -> None:
    """对齐 ATS 底层持久化：目录跨进程写锁 + Windows 共享冲突重试 + 原子替换。"""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp_p = path + ".tmp"
    try:
        from ats.persistence_lock import directory_write_lock, replace_with_retry

        with directory_write_lock(directory, timeout=2.0):
            with open(tmp_p, "w", encoding="utf-8") as f:
                for r in records:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            replace_with_retry(tmp_p, path)
    except Exception:
        # 锁不可用（被其他进程占用超时）时，退回无锁原子替换，绝不静默丢数据
        try:
            with open(tmp_p, "w", encoding="utf-8") as f:
                for r in records:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                f.flush()
            os.replace(tmp_p, path)
        finally:
            if os.path.exists(tmp_p):
                try:
                    os.remove(tmp_p)
                except Exception:
                    pass


def persist_shadow_records(records: List[Dict[str, Any]], day: str = "", merge: bool = True) -> int:
    """双通道原子持久化：同时写入 Ramdisk (微秒级) 与 logs/fusion_shadow (高可靠物理落盘)

    merge=True（默认）时与已有流水合并后落盘，只追加不截断。
    写入走 ATS 统一的目录写锁 + Windows 重试，避免被占用时静默失败。
    """
    if not records:
        return 0
    from ats.fusion.source_identity import is_replay_record
    if any(not isinstance(record, dict) or is_replay_record(record) for record in records):
        logger.warning("拒绝将回放或无效记录写入生产影子日志")
        return 0
    from ats.fusion.source_identity import record_matches_day
    day = day or today_str()
    if any(not record_matches_day(record, day) for record in records):
        logger.warning("拒绝跨日期或无有效时间戳的影子记录：%s", day)
        return 0
    primary, ramdisk = _shadow_storage_paths(day)
    payload = _merge_records(primary, records) if merge else list(records)

    # 1. 写入 Ramdisk (高速内存虚拟盘，实盘零阻塞防崩溃)
    if ramdisk:
        try:
            _atomic_write_lines(ramdisk, payload)
        except Exception as e:
            logger.debug(f"[FusionLadder] Ramdisk 写入异常: {e}")

    # 2. 写入物理主落盘 logs/fusion_shadow/{day}.jsonl
    try:
        _atomic_write_lines(primary, payload)
    except Exception as e:
        logger.warning(f"[FusionLadder] 主落盘写入异常: {e}")

    return len(records)


def load_live_rows(day: str = "", max_lines: int = 5000, allow_fallback: bool = True) -> List[Dict[str, Any]]:
    """读影子日志（多根取最新），按 code 取最新一条，按级别+RAR 排序。

    allow_fallback=True 时，当日无数据会回退到最近一个有数据的交易日，
    并在每行打上 `_source_day`，由界面显式标注"展示的是哪一天"，不伪装成今日数据。
    内置文件指纹 (path, size, mtime) 缓存，文件未变化时 0 磁盘 IO 直接返回。
    """
    started = time.perf_counter()
    if allow_fallback:
        target_path, src_day = _resolve_shadow_file(day)
    else:
        target_path, src_day = _resolve_day_file(day), (day or today_str())

    if not target_path or not os.path.exists(target_path):
        return []
    try:
        from ats.fusion.shadow_io import record_ts
        paths = _resolved_day_paths(target_path, src_day)
        records = _shadow_rows(paths, src_day, _shadow_retention_records())
        read_done = time.perf_counter()
        tail = sorted((r for r in records if record_ts(r) is not None), key=record_ts)[-max_lines:]
    except (OSError, ValueError, TypeError):
        logger.exception("[FusionLadder] 影子分片读取失败")
        return []

    latest: Dict[str, Dict[str, Any]] = {}
    for rec in tail:
        from ats.fusion.source_identity import record_matches_day, is_replay_record
        if is_replay_record(rec) or not record_matches_day(rec, src_day):
            continue
        code = str(rec.get("code") or "")
        if not code:
            continue
        code = code.split(".")[0].zfill(6)
        if not rec.get("name"):
            rec["name"] = name_of(code)
        prev = latest.get(code)
        if prev is None or float(rec.get("ts") or 0) >= float(prev.get("ts") or 0):
            latest[code] = rec

    # 记录由游标长期持有，这里只做浅拷贝再打来源标记，避免把 _source_* 写回共享记录。
    rows = [dict(r, _source_day=src_day, _source_file=target_path) for r in latest.values()]
    rows.sort(key=lambda r: (int((r.get("fusion") or {}).get("tier") or 0),
                             float((r.get("fusion") or {}).get("rar") or 0)), reverse=True)
    perf_logger.debug("[FusionPerf] day=%s shadow_read_ms=%.1f aggregate_sort_ms=%.1f records=%d rows=%d",
                 src_day, (read_done - started) * 1000, (time.perf_counter() - read_done) * 1000,
                 len(records), len(rows))
    return rows


def _replay_hot_pool_state(result):
    """将隔离回放结果投影到热榜；不读取或写入生产状态。"""
    if result is None or not (getattr(result, "meta", {}).get("hot_pool_enabled")
                              or getattr(result, "hot_pool_seats", None)
                              or getattr(result, "hot_pool_candidates", None)):
        return None
    from ats.fusion.hot_pool import HotPoolState, StockSeatState, SectorPulse, CandidateActivation
    state = HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = result.day
    state.seats = {c: StockSeatState.from_dict(d) for c, d in result.hot_pool_seats.items()}
    state.candidates = {c: CandidateActivation.from_dict(d)
                        for c, d in getattr(result, "hot_pool_candidates", {}).items()}
    state.sector_engine.pulses = {k: SectorPulse.from_dict(d)
        for k, d in result.meta.get("hot_pool_pulses", {}).items()}
    state.frame_diagnostics = result.meta.get("hot_pool_diagnostics", {})
    import copy
    state.observation_history = copy.deepcopy(result.meta.get("hot_pool_history", {}))
    state.history_diagnostics = copy.deepcopy(result.meta.get("hot_pool_history_diagnostics", {}))
    state._is_replay_projection = True
    return state


class _ReplayCancelled(Exception):
    """用户/退出流程取消回放时，用于从进度回调里快速退出。"""


class ReplayCalendarWorker(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def run(self):
        try:
            replay = DayReplay(config=ReplayConfig(persist_context=False, market_path=os.devnull,
                                                   use_production_history=False))
            days = replay.days()
            if not self.isInterruptionRequested():
                self.done.emit(days)
        except Exception as exc:
            self.failed.emit(str(exc))


class ReplayWorker(QThread):
    progress = pyqtSignal(int, int)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    already_archived = pyqtSignal(str, str)
    auto_close_deferred = pyqtSignal(str)

    def __init__(self, day: str, focus: List[str], top_n: int = 300, step: int = 1,
                 cuts_mode: str = "percentile", parent=None, iterate=False, history_root=""):
        super().__init__(parent)
        self.day = day
        self.focus = focus
        self.top_n = top_n
        self.step = step
        self.cuts_mode = cuts_mode
        self.iterate = iterate
        self.history_root = history_root
        self.auto_close_day = ""

    def _on_progress(self, cur: int, total: int) -> None:
        # 回放主循环在进度回调中响应取消。
        if self.isInterruptionRequested():
            raise _ReplayCancelled()
        self.progress.emit(cur, total)

    def run(self) -> None:  # noqa: D401
        from concurrent.futures import CancelledError
        from contextlib import ExitStack
        try:
            if not self.auto_close_day:
                self._run_replay()
                return
            from ats.fusion.iteration import _completed_auto_close, _iteration_output_root
            from ats.ui.styles import _config_process_lock
            output_root = _iteration_output_root()
            os.makedirs(output_root, exist_ok=True)
            # Cross-session owner lock. Contention returns to the regular retry timer.
            with ExitStack() as locks:
                try:
                    locks.enter_context(_config_process_lock(os.path.join(output_root, ".auto-close"), timeout_ms=0))
                except TimeoutError:
                    self.auto_close_deferred.emit(self.auto_close_day)
                    return
                if self.isInterruptionRequested():
                    raise CancelledError()
                existing = _completed_auto_close(output_root, self.auto_close_day)
                if existing is not None:
                    self._save_auto_replay_day()
                    self.already_archived.emit(self.auto_close_day, str(existing))
                else:
                    self._run_replay(output_root)
        except (_ReplayCancelled, CancelledError):
            logger.info("[FusionLadder] 回放已按请求中断")
        except Exception as exc:  # 线程内异常必须自己吞，否则整个窗口崩
            self.failed.emit("{}: {}".format(type(exc).__name__, exc))

    def _save_auto_replay_day(self):
        day = self.auto_close_day
        try:
            if not save_config_node("fusion_last_auto_replay_day", day):
                logger.warning("[FusionLadder] 收盘回放 %s 已归档，完成日期持久化失败", day)
        except OSError:
            logger.warning("[FusionLadder] 收盘回放 %s 已归档，完成日期持久化失败", day, exc_info=True)

    def _run_replay(self, output_root=None):
        from ats.fusion.iteration import render_iteration, run_iterations
        rp = DayReplay(config=ReplayConfig(
            top_n=self.top_n, step=self.step,
            focus_codes=tuple(self.focus), cuts_mode=self.cuts_mode,
            persist_context=False, market_path=os.devnull, max_records=100000,
            history_root=self.history_root, use_production_history=False,
            enable_hot_pool=True,
        ))
        if not rp.cache:
            self.failed.emit("找不到分钟线缓存（cct ramdisk: minute_kline_cache.pkl）")
            return
        available = rp.days()
        day = self.auto_close_day or self.day or (available[-1] if available else today_str())
        days = [d for d in available if d <= day]
        if day not in days:
            self.failed.emit("{} 不在分钟缓存中".format(day))
            return
        selected = days[-5:] if self.iterate else [day]

        def on_iteration_progress(index, count, cur, total):
            self._on_progress(index * 100 + int(cur * 100 / max(1, total)), count * 100)

        output = run_iterations(days=selected, focus=self.focus, replay=rp, output_root=output_root,
                                history_root=self.history_root or None, progress=on_iteration_progress,
                                should_cancel=self.isInterruptionRequested, auto_close_day=self.auto_close_day)
        del rp  # Let replay-only tracking and caches go before notifying the UI.
        if self.auto_close_day:
            self._save_auto_replay_day()
        if self.iterate:
            self.done.emit(output)
        else:
            result = output["last_result"]
            result.meta["iteration_dir"] = output["run_dir"]
            result.meta["iteration_report"] = render_iteration(output)
            self.done.emit(result)


class CrossDayWorker(QThread):
    done = pyqtSignal(object, str)
    failed = pyqtSignal(str)

    def __init__(self, days, day, parent=None, root="", replay_run=""):
        super().__init__(parent)
        self.days, self.day = days, day
        self.root = root
        self.replay_run = replay_run
        self.shadow_summary_cache = {}
        self.replay_summary_cache = {}

    def run(self):
        from concurrent.futures import CancelledError
        from ats.fusion.paper_follow import read_paper_account, read_cross_day_signals, build_paper_follow
        from ats.fusion.replay_follow import read_replay_follow
        from ats.fusion.replay import load_minute_cache
        from sys_utils import get_app_root
        try:
            signals, errors = read_cross_day_signals(self.root, self.day, self.shadow_summary_cache,
                                                     self.isInterruptionRequested)
            if self.isInterruptionRequested():
                return
            paper = build_paper_follow(read_paper_account(self.root), signals, self.day)
            if self.isInterruptionRequested():
                return
            minute_cache = load_minute_cache()
            if self.isInterruptionRequested():
                return
            replay = read_replay_follow([os.path.join(self.root, "logs", "fusion_iterations"),
                                         os.path.join(get_app_root(), "logs", "fusion_iterations"),
                                         os.path.join(get_app_root(), "artifacts", "fusion_research", "iterations")],
                                        self.day, self.replay_run, price_days=self.days,
                                        minute_cache=minute_cache, should_cancel=self.isInterruptionRequested,
                                        cache=self.replay_summary_cache)
            if self.isInterruptionRequested():
                return
            self.done.emit({"signals": signals, "paper": paper, "root": self.root,
                            "shadow_errors": errors, "replay": replay,
                            "requested_replay": self.replay_run}, self.day)
        except CancelledError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            self.failed.emit("跨日/PAPER读取失败：{}".format(exc))


class _ShadowRefreshContext:
    """后台只持有行情和名称快照，不访问 QWidget 或宿主方法。"""

    def __init__(self, parents):
        columns = ("code", "trade", "price", "close", "high", "low", "percent", "pct",
                   "change_pct", "chg", "day_pct", "last_close", "lastp", "prev_close",
                   "preclose", "llastp")
        snapshots = []
        for parent in parents:
            attrs = {}
            for attr in ("df_realtime", "current_df"):
                frame = getattr(parent, attr, None)
                if frame is not None and not frame.empty:
                    attrs[attr] = frame.loc[:, frame.columns.isin(columns)].copy(deep=True)
            attrs["name_cache"] = dict(getattr(parent, "name_cache", None) or {})
            snapshots.append(SimpleNamespace(**attrs))
        self._py_parent, self.parent_window = snapshots

    def _get_batch_quotes_snapshot(self, codes):
        return FusionLadderDialog._get_batch_quotes_snapshot(self, codes)

    def _resolve_name(self, code, fallback_dict=None):
        return FusionLadderDialog._resolve_name(self, code, fallback_dict)


class FusionLadderDialog(QWidget, WindowMixin):
    _LIVE_BASE_HEADERS = _LIVE_BASE_HEADERS
    _REPLAY_BASE_HEADERS = _REPLAY_BASE_HEADERS
    _TRADES_BASE_HEADERS = _TRADES_BASE_HEADERS
    _TRACK_BASE_HEADERS = _TRACK_BASE_HEADERS
    _HOT_POOL_HEADERS = _HOT_POOL_HEADERS
    """融合梯度监视器主窗口（系统级独立顶层窗口，对齐 ATS 专业看板体系）。"""

    @property
    def log_dir(self) -> str:
        """获取当前配置的首选影子日志目录。"""
        root = ""
        if hasattr(self, "ed_trade_root") and self.ed_trade_root:
            root = self.ed_trade_root.text().strip()
        if not root:
            root = str(load_config_node("fusion_trade_center_root", "") or "").strip()
        if root:
            return os.path.join(root, "logs", "fusion_shadow")
        from sys_utils import get_app_root
        return os.path.join(get_app_root(), "logs", "fusion_shadow")

    def __init__(self, parent=None):
        # [🚀 独立顶层解耦] 必须传 None，彻底切断 Win32 HWND Owner 从属关系，成为系统级独立窗口
        super().__init__(None)
        self._py_parent = parent
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("🧬 融合梯度监视器 · SFL")
        self.setStyleSheet(_DARK_QSS)
        self.setMinimumSize(500, 320)

        # 1. 磁吸与隐藏状态初始化 (置顶状态下停用磁吸并还原)
        self.anchor_edge: Optional[str] = None
        self.is_hidden_state: bool = False
        self.normal_geometry: Optional[QRect] = None
        self.hover_ticks: int = 0
        self.leave_ticks: int = 0
        self._is_dragging: bool = False
        self._in_snap_action: bool = False
        self.anim_group: Optional[QParallelAnimationGroup] = None
        self._last_show_time: float = 0.0
        self._has_hovered_since_show: bool = False
        self._is_auto_popping: bool = False

        # 悬停与离开监控定时器 (默认保持停止，仅在贴边或隐藏感应态激活，0 额外开销)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._check_hover)

        # 拖拽结束防抖定时器
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(400)
        self.snap_timer.timeout.connect(self._detect_and_snap)
        self._state_save_timer = QTimer(self)
        self._state_save_timer.setSingleShot(True)
        self._state_save_timer.setInterval(10000)
        self._state_save_timer.timeout.connect(self._persist_window_states)
        self._pending_window_states = None

        from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title="融合梯队",
            accent_color="#10b981",
            margin=35,
            allow_bottom=True,
            min_width=500,
            min_height=320,
            on_after_show=lambda was_hidden: QTimer.singleShot(0, self._refresh_visible_shadow_tab) if was_hidden else None,
        )

        # 2. 独立窗口 flags 与置顶配置
        self.stays_on_top = self._load_stays_on_top()
        flags = (
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        if self.stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

        self.fav_manager = GlobalFavoriteManager()
        self.is_narrow_mode = bool(load_config_node("fusion_ladder_narrow_mode", False))
        self._worker: Optional[ReplayWorker] = None
        self._follow_worker = None
        self._shadow_summary_cache = {}
        self._replay_summary_cache = {}
        self._minute_cache_pin = retain_minute_cache()
        QApplication.instance().aboutToQuit.connect(self._wait_fusion_workers_on_quit)
        self._result = None
        self._replay_follow_dir = ""
        self._replay_days: List[str] = []

        # 盘后自动沉淀与每日上下文定时检查
        self._last_auto_settle_day = str(load_config_node("fusion_last_auto_settle_day", ""))
        self._auto_replay_day = str(load_config_node("fusion_last_auto_replay_day", ""))
        self._auto_replay_retry = ("", 0.0)
        self._closing_settle_timer = QTimer(self)
        self._closing_settle_timer.timeout.connect(self._check_and_auto_settle_closing)
        self._closing_settle_timer.start(15000)

        # 实时梯度自动刷新：30s 巡检一次。看板展示的是"每票最新一条"，
        # 该行集通常几分钟才变化一次，2s 一次纯属空转（每次要重建 3 万多个单元格）。
        self._live_sig = None
        self._live_render_fp = None
        self._tab_signatures: Dict[int, Any] = {}
        self._last_init_scan_t = 0.0
        self._init_scan_started = False
        self._replay_backfill_started = False
        self._live_timer = QTimer(self)
        self._live_timer.timeout.connect(self._auto_refresh_live)
        self._live_timer.start(30000)
        if not perf_logger.disabled:
            self._ui_probe_samples = []
            self._ui_probe_expected = time.monotonic() + 0.25
            self._ui_probe_timer = QTimer(self)
            self._ui_probe_timer.setTimerType(Qt.TimerType.CoarseTimer)
            self._ui_probe_timer.timeout.connect(self._record_ui_event_lag)
            self._ui_probe_timer.start(250)

        # 启动即初始化：每次打开窗口都保证跑一次（非交易时段自动豁免），绝不白板
        QTimer.singleShot(1200, self._startup_init_scan)

        # 注入全局深色卡片 ToolTip 拦截器与暗黑调色板，彻底消除 Windows 原生白底白字缺陷
        from ats.ui.styles import apply_dark_tooltip_palette
        apply_dark_tooltip_palette(self)
        self._tooltip_filter = UnifiedToolTipFilter(self)
        try:
            self.installEventFilter(self._tooltip_filter)
        except Exception:
            pass

        self._init_ui()
        self._load_saved_geometry()
        self._init_days()
        self.refresh_live()
        self._follow_timer = QTimer(self)
        self._follow_timer.timeout.connect(self._refresh_cross_day_if_visible)
        self._follow_timer.start(30000)

        # 热榜轻量巡检周期受TK更新间隔约束；无新数据不重建表格
        self._hot_pool_timer = QTimer(self)
        self._hot_pool_notification_started_ts = time.time()
        self._hot_pool_timer.timeout.connect(self._refresh_hot_pool_if_visible)
        from ats.fusion.hot_pool_feed import refresh_interval
        self._hot_pool_timer.start(max(1, int(refresh_interval() * 1000)))

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(5)

        # ---- 顶部控制条 ----
        bar = QHBoxLayout()
        bar.setSpacing(4)
        bar.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.lbl_status = QLabel("状态：就绪")
        self.lbl_status.setStyleSheet("color:#8fd18f; font-weight:bold;")
        self.lbl_status.setWordWrap(False)
        self.lbl_status.setFixedSize(
            self.lbl_status.fontMetrics().horizontalAdvance("状态：2026-10-30 重点10/10 ⚠") + 16,
            self.lbl_status.fontMetrics().lineSpacing() + 8,
        )
        bar.addWidget(self.lbl_status)

        # 极窄模式切换开关
        self.chk_narrow = QCheckBox("窄屏")
        self.chk_narrow.setChecked(self.is_narrow_mode)
        self.chk_narrow.setToolTip("开启极窄列模式：仅保留核心关键列，适合靠边停靠或小屏查看")
        self.chk_narrow.toggled.connect(self._on_narrow_mode_toggled)
        bar.addWidget(self.chk_narrow)

        # 📊 自定义列扩展开关
        self.show_custom_cols = self._load_show_custom_cols()
        self.chk_custom_cols = QCheckBox("扩展列")
        self.chk_custom_cols.setChecked(self.show_custom_cols)
        self.chk_custom_cols.setToolTip("开启/关闭 ATS 策略 DataFrame 动态自定义列扩展 (如 DFF, Rank, ch_bc2 等)")
        self.chk_custom_cols.toggled.connect(self._on_custom_cols_toggled)
        bar.addWidget(self.chk_custom_cols)

        # 置顶复选框 (置顶与磁吸互斥)
        self.chk_on_top = QCheckBox("置顶")
        self.chk_on_top.setChecked(self.stays_on_top)
        self.chk_on_top.setToolTip("开启置顶 (快捷键 T)；置顶状态下窗口始终浮于最前，停用边缘折叠隐藏")
        self.chk_on_top.toggled.connect(self._on_stays_on_top_toggled)
        bar.addWidget(self.chk_on_top)

        # 只看命中：梯度层是"打分命中"，不是把异动列表再显示一遍。
        # 文字里不带 ✅（勾号会和复选框状态混淆），改用颜色表达选中态。
        self.chk_hit_only = QCheckBox("命中")
        self.chk_hit_only.setToolTip(
            "显示融合梯度 L2 及以上，以及逆势收复观察信号；观察信号不代表可执行梯度。\n"
            "关掉可看全池梯度分布，用于观察 L0/L1 的边缘标的。"
        )
        try:
            self.chk_hit_only.setChecked(bool(load_config_node("fusion_ladder_hit_only", False)))
        except Exception:
            pass
        self.chk_hit_only.toggled.connect(self._on_hit_only_toggled)
        self._style_hit_only(self.chk_hit_only.isChecked())
        bar.addWidget(self.chk_hit_only)

        self.chk_focus_only = QCheckBox("重点")
        self.chk_focus_only.setChecked(True)
        self.chk_focus_only.setToolTip("实时页最多标记10只当前重点；回放页标记当日14:45前首次进入重点的记录，全天累计可能超过10只。重点排序置前；观察不代表买入。")
        self.chk_focus_only.toggled.connect(self._on_focus_toggled)
        bar.addWidget(self.chk_focus_only)

        # 🎯 只看结构机会：操盘手核心过滤，过滤95%无结构脉冲杂音，聚焦真正具备主升浪潜力的黄金机会
        self.chk_structure_only = QCheckBox("结构")
        self.chk_structure_only.setToolTip(
            "【操盘手核心铁律】只看结构机会：\n"
            "仅保留符合多周期 VWAP 结构预判（尾盘收盘站稳 10V/3V、洗盘充分重心不破底、板块总龙头或悬空突破验证）的黄金标的。\n"
            "坚决过滤全池 95% 无结构支撑的脉冲杂音、水下抽搐、走弱反抽与不过前高诱多，聚焦主升浪持有底气！"
        )
        try:
            self.chk_structure_only.setChecked(bool(load_config_node("fusion_ladder_structure_only", False)))
        except Exception:
            pass
        self.chk_structure_only.toggled.connect(self._on_structure_only_toggled)
        self._style_structure_only(self.chk_structure_only.isChecked())
        bar.addWidget(self.chk_structure_only)
        for control in (self.chk_narrow, self.chk_custom_cols, self.chk_on_top,
                        self.chk_hit_only, self.chk_focus_only, self.chk_structure_only):
            control.setStyleSheet(
                "QCheckBox { spacing: 3px; margin: 0px; padding: 0px; }"
                "QCheckBox::indicator { width: 14px; height: 14px; }"
            )

        bar.addWidget(QLabel("实盘日"))
        self.cmb_day = QComboBox()
        self.cmb_day.setMinimumWidth(105)
        self.cmb_day.currentTextChanged.connect(self._on_day_changed)
        self.cmb_day.setToolTip("实盘观测与对照答案日期；不受回放分钟缓存保留期限限制。")
        bar.addWidget(self.cmb_day)
        bar.addWidget(QLabel("回放日"))
        self.cmb_replay_day = QComboBox()
        self.cmb_replay_day.setMinimumWidth(105)
        self.cmb_replay_day.setEnabled(False)
        self.cmb_replay_day.setToolTip("独立回放日期；与右侧日历一致，只列有效分时缓存日期。")
        bar.addWidget(self.cmb_replay_day)

        self.btn_calendar = QPushButton("📅")
        self.btn_calendar.setToolTip("后台核验分时缓存：红色日期可回放，无有效缓存的日期禁止选择；影子文件存在不代表可回放。")
        self.btn_calendar.setFixedWidth(28)
        self.btn_calendar.clicked.connect(self._open_calendar_mode)
        bar.addWidget(self.btn_calendar)

        bar.addWidget(QLabel("标的"))
        self.spin_top = QSpinBox()
        self.spin_top.setRange(50, 2000)
        self.spin_top.setSingleStep(50)
        self.spin_top.setValue(300)
        bar.addWidget(self.spin_top)

        bar.addWidget(QLabel("步长"))
        self.cmb_step = QComboBox()
        for s in (1, 2, 3):
            self.cmb_step.addItem("每{}根".format(s), s)
        bar.addWidget(self.cmb_step)

        self.btn_run = QPushButton("▶ 跑回放")
        self.btn_run.setToolTip("按所选日期回放并保存独立档案，不覆盖生产梯度或会话快照")
        self.btn_run.clicked.connect(self.run_replay)
        bar.addWidget(self.btn_run)

        self.btn_iteration = QPushButton("📊 逐日迭代")
        self.btn_iteration.setToolTip("按时间顺序回放所选日期及之前最多五个缓存交易日，生成跨日比较和独立档案")
        self.btn_iteration.clicked.connect(self.run_iteration)
        bar.addWidget(self.btn_iteration)

        self.btn_refresh = QPushButton("🔄 刷新影子")
        self.btn_refresh.setToolTip("加载当前所选交易日已持久化的影子记录")
        self.btn_refresh.clicked.connect(self.refresh_live)
        bar.addWidget(self.btn_refresh)

        root.addLayout(bar)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setMaximumHeight(6)
        root.addWidget(self.progress)

        # ---- 页签 ----
        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)
        self.status_details = QLineEdit(self)
        self.status_details.setReadOnly(True)
        self.status_details.setFrame(False)
        self.status_details.setMinimumWidth(0)
        self.status_details.setFixedHeight(self.status_details.fontMetrics().lineSpacing() + 8)
        self.status_details.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.status_details.setPlaceholderText("统计、数据来源与告警信息")
        self.status_details.setStyleSheet("color:#b8bec9; background:transparent; font-size:9pt;")
        root.addWidget(self.status_details)

        # 获取用户配置的动态自定义扩展列 (ats_col)
        self.extra_cols = get_ats_custom_extra_cols()
        extra_headers = [get_ats_col_display_name(c) for c in self.extra_cols]

        # Tab 0: 实时梯度 [级别, 代码, 名称, 现价, 涨幅%, RAR, 位, 接, 意, 环, 仓位%, 进场, 止损, 先手min, 来源, 更新时间, 命中, 覆盖%] + 自定义列
        self.tbl_live = self._create_interactive_table(self._LIVE_BASE_HEADERS + extra_headers, "tbl_live")
        self.tbl_live.sortItems(1, Qt.SortOrder.AscendingOrder)
        self.tabs.addTab(self.tbl_live, "实时梯度（影子流）")

        # Tab 🔥: 梯度热榜（去弱留强）
        page_hot_pool = QWidget()
        v_hp = QVBoxLayout(page_hot_pool)
        v_hp.setContentsMargins(4, 4, 4, 4)
        from ats.ui.responsive_flow import ResponsiveFlow
        row_hp = ResponsiveFlow(spacing=5)

        self.cb_hp_seat = QComboBox()
        self.cb_hp_seat.addItems([
            "全部在池 (核心+趋势+底部+候补跟踪)",
            "全部席位 (含淘汰)",
            "👑 核心领涨席",
            "📈 10V 趋势观察席",
            "🌱 底部潜伏观察席",
            "🔎 候补持续跟踪",
            "📉 降级/淘汰记录席",
        ])
        _orig_seat_set_text = self.cb_hp_seat.setCurrentText
        def _smart_set_seat_text(text: str):
            idx = self.cb_hp_seat.findText(text)
            if idx >= 0:
                self.cb_hp_seat.setCurrentIndex(idx)
                return
            for i in range(self.cb_hp_seat.count()):
                if text and text in self.cb_hp_seat.itemText(i):
                    self.cb_hp_seat.setCurrentIndex(i)
                    return
            _orig_seat_set_text(text)
        self.cb_hp_seat.setCurrentText = _smart_set_seat_text
        row_hp.addWidget(QLabel("席位筛选:"))
        row_hp.addWidget(self.cb_hp_seat)

        self.cb_hp_pulse = QComboBox()
        self.cb_hp_pulse.addItem("全部板块脉冲")
        row_hp.addWidget(QLabel("板块脉冲:"))
        row_hp.addWidget(self.cb_hp_pulse)

        self.lbl_hp_stats = QLabel("热榜就绪")
        self.lbl_hp_stats.setStyleSheet("color:#ffaa00; font-weight:bold; margin-left:10px;")
        self.lbl_hp_stats.setWordWrap(False)
        self.lbl_hp_stats.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        btn_hp_ref = QPushButton("🔄 刷新热榜")
        btn_hp_ref.clicked.connect(self._manual_refresh_hot_pool)
        hp_header = QHBoxLayout()
        hp_header.addLayout(row_hp, 1)
        from ats.ui.hot_pool_controls import install_pager
        hp_header.addWidget(install_pager(self), 0, Qt.AlignmentFlag.AlignTop)
        v_hp.addLayout(hp_header)

        self.tbl_hot_pool = self._create_interactive_table(self._HOT_POOL_HEADERS, "tbl_hot_pool")
        self.tbl_hot_pool.setSortingEnabled(False)
        hp_header_view = self.tbl_hot_pool.horizontalHeader()
        hp_header_view.setSortIndicatorShown(False)
        def sort_hot_pool_section(column):
            previous = getattr(self, "_hp_header_sort", None)
            descending = not previous[1] if previous and previous[0] == column else False
            self._hp_header_sort = (column, descending)
            self._hp_page = 0
            hp_header_view.setSortIndicator(column, Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder)
            hp_header_view.setSortIndicatorShown(True)
            self._hp_render_signature = None
            self.refresh_hot_pool()
        hp_header_view.sectionClicked.connect(sort_hot_pool_section)
        if not load_config_node("fusion_hot_pool_evidence_columns_v1", False):
            header = self.tbl_hot_pool.horizontalHeader()
            header.moveSection(header.visualIndex(18), 0)
            header.moveSection(header.visualIndex(19), header.visualIndex(7) + 1)
            header.moveSection(header.visualIndex(20), header.visualIndex(19) + 1)
            save_config_node_async("fusion_hot_pool_evidence_columns_v1", True)
        from ats.ui.hot_pool_controls import install, install_quick_buttons
        self.cb_hp_seat.setMaximumWidth(285)
        self.cb_hp_pulse.setMaximumWidth(190)
        try:
            self.cb_hp_seat.view().setMinimumWidth(285)
            self.cb_hp_pulse.view().setMinimumWidth(290)
        except Exception:
            pass
        install(self, v_hp, load_config_node, save_config_node_async, flow=row_hp, defer_quick=True)
        row_hp.addWidget(btn_hp_ref)
        self.chk_hp_notify = QCheckBox("🔔 信号通知")
        self.chk_hp_notify.setToolTip("开启后，梯度热榜新发现标的、晋级与核心领涨将弹出桌面卡片并语音提醒；取消勾选则保持静默。设置自动持久化保存。")
        self.chk_hp_notify.setStyleSheet("QCheckBox { color: #e2e8f0; font-size: 12px; margin-left: 4px; }")
        init_notify = is_hot_pool_notification_enabled()
        self.chk_hp_notify.setChecked(bool(init_notify))
        self.chk_hp_notify.toggled.connect(self._on_hp_notify_toggled)
        row_hp.addWidget(self.chk_hp_notify)
        btn_hp_alpha = QPushButton("🚀 龙头突击")
        btn_hp_alpha.setToolTip("打开 ATS 龙头突击板块跟单榜；行内联动只读其已刷新缓存")
        btn_hp_alpha.clicked.connect(self._on_click_hot_sector)
        row_hp.addWidget(btn_hp_alpha)
        btn_hp_ladder = QPushButton("👑 连板天梯")
        btn_hp_ladder.setToolTip("打开 ATS 每日涨停与强势股天梯；行内联动只读其已刷新缓存")
        btn_hp_ladder.clicked.connect(self._on_click_limit_up)
        row_hp.addWidget(btn_hp_ladder)
        install_quick_buttons(self, row_hp)
        if not load_config_node("fusion_hot_pool_gradient_columns_v3", False):
            def show_gradient_columns():
                if getattr(self, "_is_closing", False):
                    return
                header = self.tbl_hot_pool.horizontalHeader()
                for visual, logical in enumerate((18, 1, 2, 0, 4, 29, 30, 31, 32, 5, 7, 20)):
                    header.moveSection(header.visualIndex(logical), visual)
                save_config_node_async("fusion_hot_pool_gradient_columns_v3", True)
            QTimer.singleShot(0, show_gradient_columns)
        self.lbl_hp_overview = QLabel("量价主线：等待热榜数据")
        self.lbl_hp_overview.setStyleSheet("color:#e5c07b; font-weight:bold; margin:2px 4px;")
        self.lbl_hp_overview.setWordWrap(True)
        self.lbl_hp_overview.setToolTip("主线来自热榜板块量价脉冲；真实资金净额缺失或过期时保持未知。")
        v_hp.addWidget(self.lbl_hp_overview)
        v_hp.addWidget(self.lbl_hp_stats)
        v_hp.addWidget(self.tbl_hot_pool, 1)

        self.tabs.addTab(page_hot_pool, "🔥 梯度热榜（去弱留强）")

        # Tab 1: 按日回放 [时间, 代码, 名称, 现价, 涨幅%, 终收%, 级别, RAR, 仓位%, MFE%, MAE%, 收盘%, 温度℃] + 自定义列
        self.tbl_replay = self._create_interactive_table(self._REPLAY_BASE_HEADERS + extra_headers, "tbl_replay")
        self.tabs.addTab(self.tbl_replay, "按日回放")

        # Tab 2: T+1 订单与成交
        self.tbl_trades = self._create_interactive_table(self._TRADES_BASE_HEADERS, "tbl_trades")
        self.tabs.addTab(self.tbl_trades, "T+1 订单与成交")

        # Tab 3: 赛马跟踪 [代码, 名称, 入局, 入局价, 当时涨幅%, 首异动, 首异动涨幅%, 首→入%, 持续分, 证据数, 证据链, 之后MFE%, MAE%, 收盘%] + 自定义列
        self.tbl_track = self._create_interactive_table(self._TRACK_BASE_HEADERS + extra_headers, "tbl_track")
        self.tabs.addTab(self.tbl_track, "赛马跟踪（第一波入局）")

        # Tab 4: 信号面板
        page_panel = QWidget()
        vp = QVBoxLayout(page_panel)
        vp.setContentsMargins(4, 4, 4, 4)
        self.txt_panel = QTextBrowser()
        self.txt_panel.setOpenExternalLinks(False)
        vp.addWidget(self.txt_panel, 1)
        self.tabs.addTab(page_panel, "信号面板（全部信号统计）")

        # Tab 5: 验收与复盘
        page3 = QWidget()
        v3 = QVBoxLayout(page3)
        v3.setContentsMargins(4, 4, 4, 4)
        row3 = QHBoxLayout()
        row3.addWidget(QLabel("验收标的"))
        self.ed_focus = QLineEdit("688787,300296")
        self.ed_focus.setPlaceholderText("逗号分隔，如 688787,300296")
        row3.addWidget(self.ed_focus, 1)
        self.btn_focus = QPushButton("跑验收")
        self.btn_focus.clicked.connect(self.run_focus)
        row3.addWidget(self.btn_focus)
        v3.addLayout(row3)
        self.txt_report = QTextBrowser()
        self.txt_report.setOpenExternalLinks(False)
        v3.addWidget(self.txt_report, 1)
        self.tabs.addTab(page3, "验收与复盘")

        cross_page = QWidget()
        cross_layout = QVBoxLayout(cross_page)
        cross_layout.setContentsMargins(4, 4, 4, 4)
        self.lbl_cross_status = QLabel("跨日跟踪：等待加载生产与回放来源。")
        self.lbl_cross_status.setWordWrap(True)
        cross_layout.addWidget(self.lbl_cross_status)
        self.tbl_cross_day = self._create_interactive_table(
            ["代码", "信号来源", "名称", "首次信号日", "首次时间", "参考价", "最新记录日", "最新时间", "最新记录价", "相对参考%", "记录天数", "数据状态", "采样MFE%", "采样MAE%", "信号状态", "逐日轨迹", "PAPER交易状态", "双流对照"],
            "tbl_cross_day")
        cross_layout.addWidget(self.tbl_cross_day)
        for column in (15, 17):
            self.tbl_cross_day.setItemDelegateForColumn(column, SignedPercentDelegate(self.tbl_cross_day))
        for column in (9, 12, 13):
            self.tbl_cross_day.setItemDelegateForColumn(column, ColorPreservingItemDelegate(self.tbl_cross_day))
        self.tabs.addTab(cross_page, "跨日信号跟踪")
        self.tbl_cross_day.setToolTip("分别展示生产影子和兼容回放档案的跨日轨迹；回放不关联PAPER成交，缺失日期不填零。")

        from sys_utils import get_app_root
        paper_page = QWidget()
        paper_layout = QVBoxLayout(paper_page)
        source_bar = QHBoxLayout()
        source_bar.addWidget(QLabel("交易中心目录"))
        self.ed_trade_root = QLineEdit(str(load_config_node("fusion_trade_center_root", "") or get_app_root()))
        source_bar.addWidget(self.ed_trade_root, 1)
        self.btn_paper_refresh = QPushButton("刷新 PAPER 全程")
        self.btn_paper_refresh.clicked.connect(self._refresh_paper_source)
        self.ed_trade_root.returnPressed.connect(self._refresh_paper_source)
        source_bar.addWidget(self.btn_paper_refresh)
        paper_layout.addLayout(source_bar)
        self.lbl_paper_status = QLabel("PAPER 成交按账户原账本读取；不下单、不回写账户。")
        self.lbl_paper_status.setWordWrap(True)
        paper_layout.addWidget(self.lbl_paper_status)
        self.tbl_paper_follow = self._create_interactive_table(
            ["代码", "名称", "观察日", "观察参考价", "买入时间", "买入均价", "买入股数", "卖出股数",
             "持仓股数", "可卖股数", "末成交/快照价", "浮盈%", "已实现盈亏", "已实现%", "平仓时间",
             "生命周期", "关联依据", "逐笔链路", "价格/数量口径"], "tbl_paper_follow")
        paper_layout.addWidget(self.tbl_paper_follow)
        for column in (11, 12, 13):
            self.tbl_paper_follow.setItemDelegateForColumn(column, ColorPreservingItemDelegate(self.tbl_paper_follow))
        self.tabs.addTab(paper_page, "交易中心 PAPER 全程")

        # [UnifiedLedger V2] 末尾挂载只读「一票一主卡 + 实证红黑榜」Tab，不改变 0..8 既有索引
        self.unified_ledger_tab = None
        self._unified_ledger_tab_index = -1
        try:
            from ats.ui.unified_ledger_tab import UnifiedLedgerTabWidget
            self.unified_ledger_tab = UnifiedLedgerTabWidget(
                self,
                persist_prefix="ats_unified_ledger",
                df_provider=self._get_unified_ledger_live_df,
                quote_provider=self._get_batch_quotes_snapshot,
            )
            self.unified_ledger_tab.code_clicked.connect(self._link_main_stock)
            self.unified_ledger_tab.code_double_clicked.connect(self.open_sbc_chart)
            self.unified_ledger_tab.install_cards_context_menu(
                lambda pos: self._on_table_context_menu(self.unified_ledger_tab.tbl_cards, pos)
            )
            self._unified_ledger_tab_index = self.tabs.addTab(self.unified_ledger_tab, "🎯 统一台账与红黑榜")
        except Exception as _ul_tab_exc:
            logger.debug("[FusionLadder] UnifiedLedgerTabWidget mount skipped: %s", _ul_tab_exc)

        # ---- 选项卡右上角搜索栏 (代码/名称模糊查询 + 右键黏贴) ----
        search_box = QWidget(self.tabs)
        search_box.setStyleSheet("background: transparent;")
        sb_layout = QHBoxLayout(search_box)
        sb_layout.setContentsMargins(0, 0, 6, 2)
        sb_layout.setSpacing(6)

        self.lbl_search_count = QLabel("")
        self.lbl_search_count.setStyleSheet(
            "font-size: 8.5pt; color: #8fd18f; font-weight: bold; background: transparent;"
        )
        self.lbl_search_count.hide()
        sb_layout.addWidget(self.lbl_search_count)

        self.ed_search = FusionSearchLineEdit(search_box)
        self.ed_search.textChanged.connect(self._on_search_text_changed)
        self.ed_search.returnPressed.connect(self._on_search_return_pressed)
        sb_layout.addWidget(self.ed_search)

        self.tabs.setCornerWidget(search_box, Qt.Corner.TopRightCorner)

        self._apply_all_narrow_modes()

        global _INSTANCE
        _INSTANCE = self

    # ------------------------------------------------------------------
    # 交互表格工厂 (精准数值排序 + 上下键联动 + 双击SBC + 右键菜单 + 列头 ToolTip)
    # ------------------------------------------------------------------
    def _create_interactive_table(self, headers: List[str], name: str) -> QTableWidget:
        tbl = QTableWidget(0, len(headers))
        tbl.setObjectName(name)
        tbl.setHorizontalHeaderLabels(headers)
        tbl.verticalHeader().setVisible(False)
        tbl.setAlternatingRowColors(True)
        tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        tbl.horizontalHeader().setStretchLastSection(True)
        tbl.setSortingEnabled(True)
        tbl.horizontalHeader().sectionClicked.connect(
            lambda _section, table=tbl: QTimer.singleShot(0, table.scrollToTop)
        )

        # 💡 设置字典级专业列头 ToolTip（富文本三段式，供自绘卡片使用；
        #    系统提示只放纯文本兜底，避免白底浅字看不清）
        for col_idx, h_name in enumerate(headers):
            item = tbl.horizontalHeaderItem(col_idx)
            if item:
                tip = HEADER_TOOLTIPS.get(h_name) or _tip(
                    h_name, "该列的数值含义。", "点击列头可按数值升/降序切换排序。"
                )
                item.setToolTip(_plain_tip(tip))

        # 🖱 深色卡片式表头悬浮说明（对齐 TK 指标悬浮样式）
        try:
            tbl._header_tip = HeaderToolTip(tbl)
        except Exception as exc:
            logger.debug("[FusionLadder] 表头悬浮说明挂载失败 %s: %s", name, exc)

        # 🔗 直接复用 ATS 成熟的表头持久化（列宽/列序/隐藏 + 退出前 flush），不重复实现。
        # 用独立布局文件：window_config.json 会被其他窗口/退出流程反复整体重写，
        # 与本窗口的异步布局写入互相覆盖，正是"重启 ATS 后列宽丢失"的根因之一。
        try:
            from ats.ui.styles import setup_header_persistence
            from sys_utils import get_app_root, get_conf_path

            layout_path = get_conf_path("fusion_ladder_layout.json", get_app_root())
            def_widths = list(_DEFAULT_COL_WIDTHS.get(name, []))
            if len(def_widths) < len(headers):
                def_widths.extend([68] * (len(headers) - len(def_widths)))
            setup_header_persistence(
                tbl,
                config_key="fusion_ladder_{}_state".format(name),
                default_widths=def_widths,
                storage_path=layout_path,
            )
            # 恢复完成后重新套用极窄模式，避免历史隐藏状态覆盖当前模式
            flt = getattr(tbl, "_show_event_filter", None)
            if flt is not None:
                prev_cb = getattr(flt, "restore_callback", None)

                def _restore_then_narrow(_prev=prev_cb):
                    if callable(_prev):
                        _prev()
                    self._apply_all_narrow_modes()

                flt.restore_callback = _restore_then_narrow

            # 调整结束后将表头状态排入后台写入队列。
            _flush_timer = QTimer(tbl)
            _flush_timer.setSingleShot(True)
            _flush_timer.setInterval(800)

            def _persist_layout_now(_tbl=tbl):
                try:
                    _tbl.save_header_state(sync=False)
                except Exception as exc:
                    logger.debug("[FusionLadder] 布局落盘失败 %s: %s", name, exc)

            _flush_timer.timeout.connect(_persist_layout_now)
            _hdr = tbl.horizontalHeader()
            _hdr.sectionResized.connect(lambda *_: _flush_timer.start())
            _hdr.sectionMoved.connect(lambda *_: _flush_timer.start())
            tbl._layout_flush_timer = _flush_timer
        except Exception as exc:
            logger.debug("[FusionLadder] 表头持久化挂载失败 %s: %s", name, exc)

        # 1. 鼠标点击联动
        tbl.itemClicked.connect(self._on_table_item_clicked)
        # 2. 键盘上下键行移动联动
        tbl.selectionModel().currentChanged.connect(
            lambda cur, prev, t=tbl: self._on_table_current_changed(t, cur)
        )
        # 2b. 键盘联动兜底：重建表格期间 currentChanged 可能被吞，按键后主动补一次
        tbl._key_nav_linker = _KeyNavLinker(self, tbl)
        # 3. 双击秒开通达信同款 SBC 分时走势图
        tbl.itemDoubleClicked.connect(self._on_table_item_double_clicked)
        # 4. ATS 标准右键上下文菜单
        tbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tbl.customContextMenuRequested.connect(
            lambda pos, t=tbl: self._on_table_context_menu(t, pos)
        )
        return tbl

    def _get_row_code_name(self, tbl: QTableWidget, row: int) -> tuple[str, str]:
        if row < 0 or row >= tbl.rowCount():
            return "", ""
        code = ""
        name = ""
        for col in range(tbl.columnCount()):
            header = tbl.horizontalHeaderItem(col)
            if not header:
                continue
            h_text = header.text().strip()
            it = tbl.item(row, col)
            if not it:
                continue
            if "代码" in h_text and not code:
                raw_code = it.text().strip()
                if raw_code:
                    code = raw_code.split(".")[0].zfill(6)
            elif "名称" in h_text and not name:
                name = it.text().strip()
        if code and not name:
            name = name_of(code)
        return code, name


    # ------------------------------------------------------------------
    # 搜索与过滤逻辑（代码/名称模糊查询 + 右键黏贴 + 回车联动）
    # ------------------------------------------------------------------
    def _get_active_table(self) -> Optional[QTableWidget]:
        """获取当前激活选项卡中的表格组件。"""
        idx = self.tabs.currentIndex()
        if idx == 0:
            return self.tbl_live
        elif idx == 1:
            return self.tbl_hot_pool
        elif idx == 2:
            return self.tbl_replay
        elif idx == 3:
            return self.tbl_trades
        elif idx == 4:
            return self.tbl_track
        elif idx == 7:
            return self.tbl_cross_day
        elif idx == 8:
            return self.tbl_paper_follow
        elif idx == getattr(self, "_unified_ledger_tab_index", -1) and getattr(self, "unified_ledger_tab", None) is not None:
            return self.unified_ledger_tab.tbl_cards
        return None

    def _apply_search_filter(self, target_tbl: Optional[QTableWidget] = None) -> None:
        """根据搜索框内容对目标表格执行行级模糊过滤。"""
        tbl = target_tbl if target_tbl is not None else self._get_active_table()
        if tbl is None:
            if hasattr(self, "lbl_search_count"):
                self.lbl_search_count.hide()
            return

        raw_kw = self.ed_search.text().strip() if hasattr(self, "ed_search") else ""
        n_rows = tbl.rowCount()

        if not raw_kw:
            # 清空关键词：恢复显示全量行
            for r in range(n_rows):
                tbl.setRowHidden(r, False)
            if hasattr(self, "lbl_search_count"):
                self.lbl_search_count.setText("")
                self.lbl_search_count.hide()
            self._sync_window_title_stats()
            return

        kw = raw_kw.lower()
        # 清洗市场前缀 (如 sh600688 / sz002526 / bj832089 -> 纯代码)
        pure_kw = kw.replace("sh", "").replace("sz", "").replace("bj", "")

        # 占位提示单行不隐藏 (如"当前无符合..."或"非交易时段暂无当日记录")
        if n_rows == 1:
            c0, n0 = self._get_row_code_name(tbl, 0)
            if not c0 and not n0:
                tbl.setRowHidden(0, False)
                if hasattr(self, "lbl_search_count"):
                    self.lbl_search_count.hide()
                return

        match_count = 0
        total_count = 0
        for r in range(n_rows):
            code, name = self._get_row_code_name(tbl, r)
            if not code and not name:
                # 非数据行若在搜索状态下隐藏
                tbl.setRowHidden(r, True)
                continue

            total_count += 1
            c_clean = code.lower().replace("sh", "").replace("sz", "").replace("bj", "")
            n_clean = name.lower()

            is_matched = bool(
                (pure_kw and pure_kw in c_clean)
                or (kw in code.lower())
                or (kw in n_clean)
            )

            tbl.setRowHidden(r, not is_matched)
            if is_matched:
                match_count += 1

        if hasattr(self, "lbl_search_count"):
            self.lbl_search_count.setText(f"{match_count}/{total_count}")
            if match_count > 0:
                self.lbl_search_count.setStyleSheet(
                    "font-size: 8.5pt; color: #8fd18f; font-weight: bold; background: transparent;"
                )
            else:
                self.lbl_search_count.setStyleSheet(
                    "font-size: 8.5pt; color: #ffa64d; font-weight: bold; background: transparent;"
                )
            self.lbl_search_count.show()
        self._sync_window_title_stats()

    def _sync_window_title_stats(self) -> None:
        """同步当前页签名称与有效条数到窗口标题，供磁吸把手实时展示。"""
        if not hasattr(self, "tabs"):
            return
        idx = self.tabs.currentIndex()
        raw_tab = str(self.tabs.tabText(idx) or "").strip()
        tab_label = raw_tab.split("（", 1)[0].split("(", 1)[0].strip() or "融合梯队"
        tbl = self._get_active_table()
        if tbl is None:
            self.setWindowTitle(f"🧬 融合梯度监视器 · SFL | {tab_label}")
            return
        n_rows = tbl.rowCount()
        if n_rows == 1:
            c0, n0 = self._get_row_code_name(tbl, 0)
            if not c0 and not n0:
                self.setWindowTitle(f"🧬 融合梯度监视器 · SFL | {tab_label} (共 0 只)")
                return
        visible_cnt = sum(1 for r in range(n_rows) if not tbl.isRowHidden(r))
        if visible_cnt != n_rows:
            self.setWindowTitle(f"🧬 融合梯度监视器 · SFL | {tab_label} (过滤后 {visible_cnt} 只 / 共 {n_rows} 只)")
        else:
            self.setWindowTitle(f"🧬 融合梯度监视器 · SFL | {tab_label} (共 {n_rows} 只)")

    def _on_search_text_changed(self, text: str) -> None:
        """输入框内容变化实时响应过滤。"""
        if self.tabs.currentIndex() == 1:
            self._hp_page = 0
            self.refresh_hot_pool()  # 先查询全部热榜，再截取展示上限，避免查不到第61只。
            return
        self._apply_search_filter()

    def _on_search_return_pressed(self) -> None:
        """回车键响应：自动选中并联动第一条匹配的标的。"""
        tbl = self._get_active_table()
        if tbl is None:
            return
        for r in range(tbl.rowCount()):
            if not tbl.isRowHidden(r):
                old_row = tbl.currentRow()
                tbl.selectRow(r)
                it = tbl.item(r, 0)
                if it:
                    tbl.scrollToItem(it)
                if old_row == r:
                    code, name = self._get_row_code_name(tbl, r)
                    if code:
                        self._link_main_stock(code, name)
                tbl.setFocus()
                break

    def _on_table_item_clicked(self, item: QTableWidgetItem) -> None:
        if not item:
            return
        tbl = item.tableWidget()
        if not tbl:
            return
        code, name = self._get_row_code_name(tbl, item.row())
        if code:
            self._link_main_stock(code, name, force=True)

    def _on_table_current_changed(self, tbl: QTableWidget, current) -> None:
        if not current.isValid():
            return
        code, name = self._get_row_code_name(tbl, current.row())
        if code:
            self._link_main_stock(code, name)

    def _trigger_catcher_backfill(self) -> None:
        if getattr(self, "_catcher_bf_running", False):
            return
        self._catcher_bf_running = True
        self._set_status("正在后台回补近5日多日捕手跟踪账本...")
        from PyQt6.QtCore import QRunnable, QThreadPool

        class _HpBfResult(QObject):
            ready = pyqtSignal(object)

        res_obj = _HpBfResult(self)

        def _on_done(payload):
            self._catcher_bf_running = False
            if getattr(self, "_is_closing", False):
                return
            if isinstance(payload, dict) and payload.get("status") == "ok":
                self._set_status(
                    f"多日回补完成({len(payload.get('days', ()))}日) · 跟踪{payload.get('tracked_total', 0)}股 · 胜率{payload.get('win_rate', 0):.1f}%"
                )
                self._hp_render_signature = None
                self.refresh_hot_pool()
            else:
                self._set_status("多日回补未完成或无可用缓存")

        res_obj.ready.connect(_on_done)

        class _HpBfJob(QRunnable):
            def run(self):
                try:
                    from ats.fusion.catcher_backfill import backfill_multiday_ledger
                    out = backfill_multiday_ledger(days=5)
                except Exception as exc:
                    out = {"status": "error", "error": str(exc)}
                try:
                    res_obj.ready.emit(out)
                except RuntimeError:
                    pass

        QThreadPool.globalInstance().start(_HpBfJob())

    def _on_table_item_double_clicked(self, item: QTableWidgetItem) -> None:
        if not item:
            return
        tbl = item.tableWidget()
        if not tbl:
            return
        if tbl is getattr(self, "tbl_hot_pool", None) and item.column() in (35, 36, 37):
            code, _ = self._get_row_code_name(tbl, item.row())
            if code:
                from ats.ui.catcher_stock_detail_dialog import open_catcher_track_detail
                open_catcher_track_detail(
                    code,
                    parent=self,
                    on_link_stock=lambda c, n: self._link_main_stock(c, n, force=True),
                )
                return
        if tbl is getattr(self, "tbl_hot_pool", None) and item.column() == 14:
            payload = item.data(Qt.ItemDataRole.UserRole + 101)
            if payload:
                from ats.ui.hot_pool_presenter import details
                stock, history, info = payload
                dialog = QDialog(self)
                dialog.setWindowTitle(f"{stock.code} 连续观察详情")
                dialog.resize(560, 640)
                layout = QVBoxLayout(dialog)
                browser = QTextBrowser(dialog)
                browser.setHtml(details(stock, history, info, all_history=True))
                layout.addWidget(browser)
                dialog.exec()
                return
        code, name = self._get_row_code_name(tbl, item.row())
        if code:
            self.open_sbc_chart(code, name)

    def _link_main_stock(self, code: str, name: str = "", force: bool = False) -> None:
        code = str(code or "").split(".")[0].zfill(6)
        if not code or code == "000000":
            return
        now = time.time()
        last_code = getattr(self, "_last_link_code", "")
        last_time = getattr(self, "_last_link_time", 0.0)

        # 🛡️ 快速防抖 (120ms)：防止鼠标一次点击同时触发 itemClicked 与 currentChanged 造成瞬间双重联动与卡顿
        if last_code == code and (now - last_time) < 0.12:
            return

        # 去重：表格每 2 秒重建会重新 selectRow，若不去重会反复联动同一只票、
        # 把主图刷得来回跳，用户就会觉得"键盘联动没生效"。但用户显式鼠标点击或 Toast 定位时 force=True 强制放行！
        if not force and last_code == code:
            return
        self._last_link_code = code
        self._last_link_time = now
        main_app = self._get_main_app()
        if main_app and hasattr(main_app, "link_stock"):
            try:
                try:
                    main_app.link_stock(code, name, force=force)
                except TypeError:
                    main_app.link_stock(code, name)
            except Exception as e:
                logger.debug(f"[FusionLadderDialog] 联动异常: {e}")

    def link_stock(self, code: str, name: str = "", force: bool = True) -> None:
        """兼容公开联动入口：转调 _link_main_stock。"""
        self._link_main_stock(code, name, force=force)

    def open_sbc_chart(self, code: str, name: str = "") -> None:
        """双击秒开通达信同款 SBC 分时走势图独立窗口"""
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog

            c_clean = str(code).split(".")[0].zfill(6)
            open_sbc_chart_dialog(parent_win=self.window(), code=c_clean, period_mode="10d")
        except Exception as exc:
            logger.warning(f"[FusionLadderDialog] 调起SBC走势图异常: {exc}")

    def _on_click_limit_up(self) -> None:
        mw = self._get_main_app()
        if mw and hasattr(mw, "open_daily_limit_up_analyzer"):
            mw.open_daily_limit_up_analyzer()

    def _on_click_hot_sector(self) -> None:
        mw = self._get_main_app()
        if mw and hasattr(mw, "open_hot_sector_leaderboard"):
            mw.open_hot_sector_leaderboard()

    def _on_click_miner(self) -> None:
        mw = self._get_main_app()
        if mw and hasattr(mw, "open_sector_rotation_miner"):
            mw.open_sector_rotation_miner()
        else:
            try:
                from ats.ui.sector_rotation_miner_dialog import open_sector_rotation_miner_dialog
                open_sector_rotation_miner_dialog(parent_window=self.window())
            except Exception as e:
                logger.warning(f"[FusionLadderDialog] 打开主线回踩深挖异常: {e}")

    def _on_table_context_menu(self, tbl: QTableWidget, pos) -> None:
        """ATS 资金主线级标准右键菜单 (带异动联动推送、SBC、详情、次新超短、DNA审计、重点关注与深挖)"""
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1a1a1f;
                color: #e2e2e5;
                border: 1px solid #30363d;
                padding: 4px;
            }
            QMenu::item {
                padding: 5px 20px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #1f6feb;
                color: #ffffff;
            }
            QMenu::separator {
                height: 1px;
                background-color: #30363d;
                margin: 4px 6px;
            }
        """)

        item = tbl.itemAt(pos)
        # 点击空白区域时的通用菜单
        if not item:
            if tbl is getattr(self, "tbl_hot_pool", None):
                act_bf_empty = menu.addAction("📥 回补近5日多日捕手账本")
                act_bf_empty.triggered.connect(self._trigger_catcher_backfill)
                menu.addSeparator()
            act_ladder = menu.addAction("🔥 打开每日涨停天梯看板")
            act_ladder.triggered.connect(self._on_click_limit_up)

            act_radar = menu.addAction("📊 打开板块雷达")
            act_radar.triggered.connect(self._on_click_hot_sector)

            act_miner = menu.addAction("🔄 打开主线回踩深挖")
            act_miner.triggered.connect(self._on_click_miner)

            menu.addSeparator()
            is_ul_tbl = bool(
                getattr(self, "unified_ledger_tab", None) is not None
                and tbl is getattr(self.unified_ledger_tab, "tbl_cards", None)
            )
            act_refresh = menu.addAction("🔄 刷新统一主卡与红黑榜" if is_ul_tbl else "🔄 手动刷新实时梯度数据")
            act_refresh.triggered.connect(
                (lambda: self.unified_ledger_tab.refresh_async(ingest=True)) if is_ul_tbl else self.refresh_live
            )

            menu.exec(tbl.viewport().mapToGlobal(pos))
            return

        row = item.row()
        code, name = self._get_row_code_name(tbl, row)
        if not code:
            return

        # 1. 📋 复制股票代码 (首项，一键直达剪贴板)
        copy_label = f"📋 复制股票代码 {code}"
        if name:
            copy_label += f" ({name})"
        act_copy = menu.addAction(copy_label)
        act_copy.triggered.connect(lambda: QApplication.clipboard().setText(f"{code} {name}".strip()))

        menu.addSeparator()

        # 2. ⚡ 发送到异动联动 (named pipe)
        act_linkage = menu.addAction(f"⚡ 发送到异动联动 {code}")

        def _on_send_linkage():
            try:
                from ats.ui.base_table import send_to_linkage
                send_to_linkage(code, name, self)
                self._set_status(f"⚡ 已发送 {name}({code}) 到异动联动")
                mw = self._get_main_app()
                if mw and hasattr(mw, "statusBar") and mw.statusBar():
                    mw.statusBar().showMessage(f"⚡ 已发送 {name}({code}) 到异动联动", 3000)
            except Exception as e:
                logger.error(f"[FusionLadderDialog] 发送异动联动异常: {e}")

        act_linkage.triggered.connect(_on_send_linkage)

        # 3. 📈 打开 SBC 通道走势图与个股详情
        act_sbc = menu.addAction(f"📈 打开 {name}({code}) SBC 通道走势图 (R)")
        act_sbc.triggered.connect(lambda: self.open_sbc_chart(code, name))

        act_detail = menu.addAction(f"🔍 查看 {name}({code}) 个股详情")

        def _view_detail():
            self._link_main_stock(code, name, force=True)
            mw = self._get_main_app()
            if mw and hasattr(mw, "on_stock_clicked"):
                try:
                    mw.on_stock_clicked(code, name, {})
                except Exception as exc:
                    logger.debug(f"[FusionLadderDialog] 查看详情联动失败 {code}: {exc}")

        act_detail.triggered.connect(_view_detail)

        act_track_curve = menu.addAction(f"📈 查看 {name}({code}) 多日轨迹与盈利曲线")

        def _view_track_curve():
            from ats.ui.catcher_stock_detail_dialog import open_catcher_track_detail
            open_catcher_track_detail(
                code,
                parent=self,
                on_link_stock=lambda c, n: self._link_main_stock(c, n, force=True),
            )

        act_track_curve.triggered.connect(_view_track_curve)

        if tbl is getattr(self, "tbl_hot_pool", None):
            act_bf = menu.addAction("📥 回补近5日多日捕手账本")
            act_bf.triggered.connect(self._trigger_catcher_backfill)

        # 4. 🎯 发送到新股次新超短检测工具
        act_ipo = menu.addAction(f"🎯 发送到新股次新超短检测工具 ({code})")

        def _on_send_ipo():
            try:
                from ats.ui.ipo_detector_ipc import send_stock_to_ipo_detector
                send_stock_to_ipo_detector(code, name)
                self._set_status(f"🎯 已发送 {name}({code}) 到新股次新超短检测工具")
            except Exception as e:
                logger.error(f"[FusionLadderDialog] 发送到次新超短检测工具异常: {e}")

        act_ipo.triggered.connect(_on_send_ipo)

        # 5. 🧬 调出 DNA 特征审计报告
        act_dna = menu.addAction(f"🧬 调出 {name or code} DNA 特征审计报告")

        def _on_dna_audit():
            try:
                from ats.ui.multi_period_dialog import run_dna_audit_batch_qt
                codes_map = {}
                sel_rows = sorted({i.row() for i in tbl.selectedItems()})
                for r in (sel_rows[:50] if len(sel_rows) > 1 else [row]):
                    c_r, n_r = self._get_row_code_name(tbl, r)
                    if c_r:
                        codes_map[c_r] = n_r
                run_dna_audit_batch_qt(codes_map or {code: name}, parent=self.window())
            except Exception as e:
                logger.error(f"[FusionLadderDialog] 调出 DNA 审计报告异常: {e}")

        act_dna.triggered.connect(_on_dna_audit)

        menu.addSeparator()

        # 6. ⭐ 全系统重点关注管理
        is_fav = False
        if self.fav_manager:
            try:
                is_fav = self.fav_manager.is_favorite_stock(code)
            except Exception:
                try:
                    is_fav = self.fav_manager.is_favorite(code)
                except Exception:
                    is_fav = False

        fav_text = f"❌ 取消全系统重点关注: {name} ({code})" if is_fav else f"⭐ 设为全系统重点关注: {name} ({code})"
        act_fav = menu.addAction(fav_text)

        def _toggle_fav():
            if self.fav_manager:
                try:
                    if hasattr(self.fav_manager, "toggle_favorite"):
                        self.fav_manager.toggle_favorite(code)
                    else:
                        self.fav_manager.toggle_favorite_stock_result(code)
                    self._set_status(f"⭐ 已更新重点关注: {name}({code})")
                except Exception as ex:
                    logger.warning(f"[FusionLadderDialog] 重点关注切换异常: {ex}")

        act_fav.triggered.connect(_toggle_fav)

        menu.addSeparator()

        # 7. 全局大看板与深挖工具
        act_ladder = menu.addAction("🔥 打开每日涨停天梯看板")
        act_ladder.triggered.connect(self._on_click_limit_up)

        act_radar = menu.addAction("📊 打开板块雷达")
        act_radar.triggered.connect(self._on_click_hot_sector)

        act_miner = menu.addAction("🔄 打开主线回踩深挖")
        act_miner.triggered.connect(self._on_click_miner)

        menu.exec(tbl.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------
    # 极窄列模式与自适应持久化
    # ------------------------------------------------------------------
    def _on_narrow_mode_toggled(self, checked: bool) -> None:
        self.is_narrow_mode = bool(checked)
        save_config_node_async("fusion_ladder_narrow_mode", self.is_narrow_mode)
        self._apply_all_narrow_modes()

    def _load_show_custom_cols(self) -> bool:
        try:
            return bool(load_config_node("fusion_ladder_show_custom_cols", False))
        except Exception:
            return False

    def _on_custom_cols_toggled(self, checked: bool) -> None:
        self.show_custom_cols = bool(checked)
        save_config_node_async("fusion_ladder_show_custom_cols", self.show_custom_cols)
        self._apply_all_narrow_modes()

    def _resolve_ats_strategy_df(self) -> Optional[pd.DataFrame]:
        """递归获取当前系统运行中的策略主 DataFrame (提取 dff, rank, custom_cols)"""
        try:
            from ats.sector_data_aggregator import SectorDataAggregator
            df, _ = SectorDataAggregator.get_instance().resolve_active_strategy_df(self)
            if df is not None and not df.empty:
                return df
        except Exception:
            pass
        main_app = self._get_main_app()
        if main_app is not None:
            for attr in ('current_df', '_last_flat_df', 'last_result_df', 'flat_df', 'result_df', 'df_all', 'top_now'):
                cand = getattr(main_app, attr, None)
                if cand is not None and not cand.empty:
                    return cand
        return None

    @staticmethod
    def _custom_code_lookup(df):
        if df is None or df.empty or 'code' not in df.columns:
            return {}
        lookup = {}
        for position, code in enumerate(df['code'].astype(str).str.zfill(6)):
            lookup.setdefault(code, position)
        return lookup

    def _extract_stock_custom_val(self, df: Optional[pd.DataFrame], code: str, col_key: str,
                                  code_lookup=None) -> tuple[str, Any]:
        """从策略 DataFrame 中提取指定股票代码的自定义列值与数值表示 (供 NumericTableWidgetItem 排序)"""
        if df is None or df.empty:
            return "--", 0.0
        try:
            from JohnsonUtil import commonTips as cct
            format_fn = getattr(cct, 'format_col_value', None)
        except Exception:
            format_fn = None

        cd = str(code).split(".")[0].zfill(6)
        row = None
        if cd in df.index:
            row = df.loc[cd]
        elif 'code' in df.columns:
            if code_lookup is None:
                matched = df[df['code'].astype(str).str.zfill(6) == cd]
                if not matched.empty:
                    row = matched.iloc[0]
            elif cd in code_lookup:
                row = df.iloc[code_lookup[cd]]

        if row is not None:
            for k in (col_key, col_key.lower(), col_key.upper()):
                if k in row:
                    raw_v = row[k]
                    if raw_v is None or (isinstance(raw_v, float) and np.isnan(raw_v)):
                        return "--", 0.0
                    txt = format_fn(col_key, raw_v) if callable(format_fn) else str(raw_v)
                    try:
                        num_v = float(raw_v)
                        if not np.isfinite(num_v):
                            num_v = 0.0
                    except (ValueError, TypeError):
                        num_v = str(raw_v)
                    return txt, num_v
        return "--", 0.0

    def _apply_all_narrow_modes(self) -> None:
        if self.is_narrow_mode:
            # 极窄模式下仅显示核心列，自定义列全部自动隐藏
            self._set_cols_visibility(self.tbl_live, [0, 1, 2, 3, 4, 5, 10, 11, 12])
            self._set_cols_visibility(self.tbl_replay, [0, 1, 2, 3, 4, 5, 6, 7, 11])
            self._set_cols_visibility(self.tbl_trades, [0, 1, 3, 6, 7, 10])
            self._set_cols_visibility(self.tbl_track, [0, 1, 3, 4, 8, 10, 13])
        else:
            # 非极窄模式下：基础列全部展示，自定义列依据 self.show_custom_cols 状态展示/隐藏
            for tbl, base_len in (
                (self.tbl_live, len(self._LIVE_BASE_HEADERS)),
                (self.tbl_replay, len(self._REPLAY_BASE_HEADERS)),
                (self.tbl_trades, len(self._TRADES_BASE_HEADERS)),
                (self.tbl_track, len(self._TRACK_BASE_HEADERS)),
            ):
                col_count = tbl.columnCount()
                for c in range(col_count):
                    if c < base_len:
                        tbl.setColumnHidden(c, False)
                    else:
                        tbl.setColumnHidden(c, not self.show_custom_cols)

    @staticmethod
    def _set_cols_visibility(tbl: QTableWidget, keep_cols: Optional[List[int]]) -> None:
        for c in range(tbl.columnCount()):
            if keep_cols is None:
                tbl.setColumnHidden(c, False)
            else:
                tbl.setColumnHidden(c, c not in keep_cols)

    def _get_main_app(self):
        """寻找 ATSMainWindow 实例，支持跨窗口联动"""
        curr = getattr(self, "_py_parent", None) or (self.parent() if hasattr(self, "parent") else None)
        from PyQt6.sip import isdeleted

        try:
            while curr:
                if not isdeleted(curr) and curr.__class__.__name__ == "ATSMainWindow":
                    return curr
                curr = curr.parent() if hasattr(curr, "parent") else None
        except Exception:
            pass

        app = QApplication.instance()
        if app:
            if getattr(app, "main_window", None) is not None:
                try:
                    mw = app.main_window
                    if not isdeleted(mw) and mw.__class__.__name__ == "ATSMainWindow":
                        return mw
                except Exception:
                    pass
            try:
                for widget in app.topLevelWidgets():
                    if not isdeleted(widget) and widget.__class__.__name__ == "ATSMainWindow":
                        return widget
            except Exception:
                pass
        return None

    def _open_calendar_mode(self) -> None:
        self._calendar_requested = True
        self._refresh_replay_days()

    def _refresh_replay_days(self) -> None:
        if getattr(self, "_is_closing", False):
            return
        worker = getattr(self, "_calendar_worker", None)
        if worker is not None and worker.isRunning():
            return
        self.btn_calendar.setEnabled(False)
        if getattr(self, "_calendar_requested", False):
            self._set_status("状态：后台核验回放分时缓存日期…")
        self._calendar_worker = ReplayCalendarWorker(self)
        self._calendar_worker.done.connect(self._show_verified_calendar)
        self._calendar_worker.failed.connect(self._on_calendar_failed)
        self._calendar_worker.finished.connect(self._release_finished_worker)
        self._calendar_worker.start()

    def _on_calendar_failed(self, message):
        if getattr(self, "_is_closing", False):
            return
        self._apply_verified_days([])
        self._set_status("日历读取失败：" + message)

    def _apply_verified_days(self, days):
        """下拉框与日历共享同一份经过分时缓存核验的日期集合。"""
        days = sorted(set(days))
        current = self.cmb_replay_day.currentText().strip()
        self._available_minute_days = set(days)
        self._replay_days = days
        self.cmb_replay_day.blockSignals(True)
        try:
            self.cmb_replay_day.clear()
            for day in days:
                self.cmb_replay_day.addItem(day)
                self.cmb_replay_day.setItemData(self.cmb_replay_day.count() - 1, QColor("#ff6868"), Qt.ItemDataRole.ForegroundRole)
            target = current if current in self._available_minute_days else (days[-1] if days else "")
            self.cmb_replay_day.setCurrentIndex(self.cmb_replay_day.findText(target))
        finally:
            self.cmb_replay_day.blockSignals(False)
        self.cmb_replay_day.setEnabled(bool(days))

    def _show_verified_calendar(self, days):
        if getattr(self, "_is_closing", False):
            return
        self._apply_verified_days(days)
        if not getattr(self, "_calendar_requested", False):
            return
        self._calendar_requested = False
        current = self.cmb_replay_day.currentText().strip()
        dlg = FusionCalendarDialog(days, current, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            day = dlg.selected_day
            if day in self._available_minute_days:
                index = self.cmb_replay_day.findText(day)
                if index < 0:
                    self.cmb_replay_day.addItem(day)
                    index = self.cmb_replay_day.findText(day)
                self.cmb_replay_day.setCurrentIndex(index)

    def _init_days(self) -> None:
        """初始化下拉列表日期（严格对齐 ATS 权威交易日历，打开默认显示最后一个交易日数据）。

        严禁在 Qt UI 主线程实例化 DayReplay()（会反序列化 21MB minute_kline_cache.pkl 导致界面冻结 600ms+）。
        """
        cur_today, is_trade_day, last_trade_day = get_effective_ats_trade_date()
        days_set = set()
        try:
            cand_dirs = list(_shadow_dir_candidates())
            cand_dirs.insert(0, os.path.join(self.ed_trade_root.text().strip(), "logs", "fusion_shadow"))
            ram_d = _detect_ramdisk_dir()
            if ram_d:
                cand_dirs.append(ram_d)
            from ats.fusion.shadow_io import log_days, log_directories
            directories = [p for directory in cand_dirs for p in log_directories(directory)]
            days_set.update(log_days(directories))
            try:
                from ats.fusion.session_ctx import default_store

                st_dir = getattr(default_store(), "dir", "")
                if st_dir and os.path.isdir(st_dir):
                    for nm in os.listdir(st_dir):
                        if nm.endswith(".json") and len(nm) == 15 and nm[:4].isdigit():
                            days_set.add(nm[:-5])
            except Exception:
                pass

            now_hm = datetime.datetime.now().strftime("%H:%M")
            # 只要是法定交易日，候选列表中必须包含今天 (避免盘前开盘后无法切日)
            if is_trade_day or (cur_today in days_set):
                days_set.add(cur_today)

            # 确保最后一个有效交易日也在候选中
            if last_trade_day:
                days_set.add(last_trade_day)

            self._production_days = sorted(days_set) if days_set else [last_trade_day or cur_today]
        except Exception:
            self._production_days = [last_trade_day or cur_today]

        # 确定“打开默认显示的交易日”：
        # 只要已进入 09:15 开盘时段且为法定交易日，坚决默认选中今日 (绝不退回昨日白板)；盘前则默认展示上一交易日并标记待开盘切日
        now_hm = datetime.datetime.now().strftime("%H:%M")
        if is_trade_day and now_hm >= "09:15":
            target_default_day = cur_today
            self._pre_market_pending_rollover = False
        else:
            # 盘前或非交易日：优先选择有实际影子数据记录的有效历史交易日
            days_with_data = [d for d in self._production_days if d in days_set and d != cur_today]
            if days_with_data:
                target_default_day = days_with_data[-1]
            else:
                target_default_day = last_trade_day if last_trade_day in self._production_days else self._production_days[-1]
            if is_trade_day and target_default_day == last_trade_day:
                self._pre_market_pending_rollover = True
            else:
                self._pre_market_pending_rollover = False

        self.cmb_day.blockSignals(True)
        self.cmb_day.clear()
        for d in self._production_days:
            self.cmb_day.addItem(d)

        # 默认高亮选中最后一个有效交易日
        sel_idx = self.cmb_day.findText(target_default_day)
        if sel_idx >= 0:
            self.cmb_day.setCurrentIndex(sel_idx)
        else:
            self.cmb_day.setCurrentIndex(len(self._production_days) - 1)
        self.cmb_day.blockSignals(False)
        # 临时候选仅用于启动时显示；核验完成前禁止选择，避免把日志日期当作分时日期。
        self.cmb_replay_day.setEnabled(False)
        QTimer.singleShot(0, self._refresh_replay_days)

    def _on_day_changed(self, text: str) -> None:
        day = text.strip()
        if day:
            self._hot_pool_selection_generation = getattr(self, "_hot_pool_selection_generation", 0) + 1
            self._hot_pool_manual_request_id = None
            self._live_sig = None
            self._tab_signatures.clear()
            index = self.tabs.currentIndex()
            if index in (0, 4):
                self._queue_shadow_refresh(index)
            elif index == 1:
                self.refresh_hot_pool()
            if self.tabs.currentIndex() in (7, 8):
                self._start_cross_day(day)

    def _on_hit_only_toggled(self, checked: bool) -> None:
        try:
            save_config_node_async("fusion_ladder_hit_only", bool(checked))
        except Exception:
            pass
        self._style_hit_only(bool(checked))
        self._live_sig = None
        self._queue_shadow_refresh(0)

    def _style_hit_only(self, checked: bool) -> None:
        """选中态用颜色表达：走窗口 QSS 的属性选择器，避免覆盖原生指示器样式。"""
        try:
            self.chk_hit_only.setProperty("hitOnly", "true" if checked else "false")
            st = self.chk_hit_only.style()
            st.unpolish(self.chk_hit_only)
            st.polish(self.chk_hit_only)
            self.chk_hit_only.update()
        except Exception:
            pass

    def _style_structure_only(self, checked: bool) -> None:
        """结构机会选中态用高亮金黄色表达。"""
        try:
            if hasattr(self, "chk_structure_only") and self.chk_structure_only:
                self.chk_structure_only.setProperty("structureOnly", "true" if checked else "false")
                st = self.chk_structure_only.style()
                st.unpolish(self.chk_structure_only)
                st.polish(self.chk_structure_only)
                self.chk_structure_only.update()
        except Exception:
            pass

    def _on_structure_only_toggled(self, checked: bool) -> None:
        """只看结构机会切换：持久化并即时刷新全界面。"""
        try:
            save_config_node_async("fusion_ladder_structure_only", bool(checked))
        except Exception:
            pass
        self._style_structure_only(bool(checked))
        # 未显示的表格只标记过期；赛马页可能读取大量记录并请求行情，
        # 不能在用户操作其他页面时同步执行。
        self._live_sig = None
        getattr(self, "_tab_signatures", {}).pop(4, None)
        active_tab = self.tabs.currentIndex()
        if active_tab == 0:
            self._queue_shadow_refresh(0)
            return
        if active_tab == 1:
            self.refresh_hot_pool()
            return
        if active_tab != 4:
            return
        try:
            self._queue_shadow_refresh(4)
        except Exception:
            pass

    def _resolve_name(self, code: str, fallback_dict: Optional[Dict[str, Any]] = None) -> str:
        """多通道极速解析股票名称，带多层兜底与常驻缓存，确保绝不返回空白。"""
        cd = str(code or "").strip().split(".")[0].zfill(6)
        if not cd or cd == "000000":
            return ""
        # 1. 优先从 fallback_dict 中获取现有有效中文名
        if fallback_dict and isinstance(fallback_dict, dict):
            fn = str(fallback_dict.get("name") or "").strip()
            if fn and fn != cd and not fn.isdigit() and not fn.startswith("个股_") and fn != "未知":
                return fn
        # 2. 调起加强版 name_of
        nm = name_of(cd)
        if nm and nm != cd and not nm.isdigit() and not nm.startswith("个股_") and nm != "未知":
            return nm
        # 3. 尝试从父窗口/主程序的 name_cache 提取
        for p_obj in (getattr(self, "_py_parent", None), getattr(self, "parent_window", None)):
            if p_obj is not None:
                nc = getattr(p_obj, "name_cache", None)
                if isinstance(nc, dict) and cd in nc:
                    v = str(nc[cd]).strip()
                    if v and v != cd and not v.isdigit() and not v.startswith("个股_") and v != "未知":
                        return v
                if hasattr(p_obj, "get_stock_name"):
                    try:
                        v = str(p_obj.get_stock_name(cd)).strip()
                        if v and v != cd and not v.isdigit() and not v.startswith("个股_") and v != "未知":
                            return v
                    except Exception:
                        pass
        # 4. 终极兜底：调起全局权威解析器 sys_utils.resolve_stock_name
        try:
            from sys_utils import resolve_stock_name
            sn = resolve_stock_name(cd, cached_only=True)
            if sn and sn != cd and not sn.isdigit() and not sn.startswith("个股_") and sn != "未知":
                return sn
        except Exception:
            pass
        return nm or cd

    def _get_live_quote_snapshot(self, code: str) -> Tuple[float, float, float]:
        """微秒级获取个股的 (现价, 当日最高, 当日最低)，无锁只读内存缓存，0 网络 I/O。"""
        cd = str(code or "").strip().split(".")[0].zfill(6)
        if not cd:
            return 0.0, 0.0, 0.0
        # 1. 尝试从父窗口的 current_df / df_realtime 获取
        for p_obj in (getattr(self, "_py_parent", None), getattr(self, "parent_window", None)):
            if p_obj is not None:
                for attr in ("df_realtime", "current_df"):
                    df = getattr(p_obj, attr, None)
                    if df is not None and not getattr(df, "empty", True):
                        try:
                            row = None
                            if cd in df.index:
                                row = df.loc[cd]
                            elif "code" in df.columns:
                                m = df[df["code"] == cd]
                                if not m.empty:
                                    row = m.iloc[0]
                            if row is not None:
                                p = float(row.get("trade", row.get("price", 0.0)) or 0.0)
                                h = float(row.get("high", p) or p)
                                l = float(row.get("low", p) or p)
                                if p > 0:
                                    return p, h, l
                        except Exception:
                            pass
        # 2. 尝试从 TDXGlobalCachePool 内存缓存获取
        try:
            from ats.tdx_realtime_fetcher import TDXGlobalCachePool
            pool = getattr(TDXGlobalCachePool, "_instance", None)
            if pool is not None:
                bars = pool.get_today_bars(cd) if hasattr(pool, "get_today_bars") else None
                if bars and len(bars) > 0:
                    last_b = bars[-1]
                    p = float(last_b.get("close", 0.0) or 0.0)
                    h = max(float(b.get("high", 0.0) or 0.0) for b in bars)
                    l = min(float(b.get("low", 999999.0) or 999999.0) for b in bars)
                    if p > 0:
                        return p, h, l
        except Exception:
            pass
        return 0.0, 0.0, 0.0

    def _get_unified_ledger_live_df(self):
        """无锁只读获取 ATS 当前可用的最新内存行情 DataFrame（df_realtime / current_df）。"""
        candidates = [
            getattr(self, "_py_parent", None),
            getattr(self, "parent_window", None),
        ]
        get_main = getattr(self, "_get_main_app", None)
        if callable(get_main):
            try:
                mw = get_main()
                if mw is not None and mw not in candidates:
                    candidates.append(mw)
            except Exception:
                pass
        for p_obj in candidates:
            if p_obj is None:
                continue
            for attr in ("df_realtime", "current_df"):
                try:
                    df = getattr(p_obj, attr, None)
                    if df is not None and not getattr(df, "empty", True):
                        return df
                except Exception:
                    continue
        return None

    def _get_batch_quotes_snapshot(self, codes: List[str]) -> Dict[str, Dict[str, float]]:
        """批量获取标的权威行情快照（通达信实时/收盘对齐），包含 price, high, low, last_close, day_pct"""
        out: Dict[str, Dict[str, float]] = {}
        clean_codes = [str(c).split(".")[0].zfill(6) for c in codes if c]
        if not clean_codes:
            return out
        # 1. 优先从父窗口 current_df / df_realtime 批量读取
        for p_obj in (getattr(self, "_py_parent", None), getattr(self, "parent_window", None)):
            if p_obj is not None:
                for attr in ("df_realtime", "current_df"):
                    df = getattr(p_obj, attr, None)
                    if df is not None and not getattr(df, "empty", True):
                        # 一次建索引，避免每只股票都对整列 code 做布尔扫描。
                        code_lookup = None
                        if "code" in df.columns and any(cd not in df.index for cd in clean_codes):
                            code_lookup = df.drop_duplicates(subset="code").set_index("code", drop=False)
                        for cd in clean_codes:
                            if cd in out:
                                continue
                            try:
                                row = None
                                if cd in df.index:
                                    row = df.loc[cd]
                                elif code_lookup is not None and cd in code_lookup.index:
                                    row = code_lookup.loc[cd]
                                if row is not None:
                                    p = float(row.get("trade", row.get("price", row.get("close", 0.0))) or 0.0)
                                    h = float(row.get("high", p) or p)
                                    l = float(row.get("low", p) or p)
                                    # 优先提取权威 percent / pct
                                    dp = None
                                    for k in ("percent", "pct", "change_pct", "chg", "day_pct"):
                                        if k in row and row[k] is not None:
                                            try:
                                                v = float(row[k])
                                                if np.isfinite(v):
                                                    dp = v
                                                    break
                                            except Exception:
                                                pass
                                    # 提取真正昨收 (严禁使用 close 避免差值为 0)
                                    lc = None
                                    for k in ("last_close", "lastp", "prev_close", "preclose", "llastp"):
                                        if k in row and row[k] is not None:
                                            try:
                                                v = float(row[k])
                                                if v > 0:
                                                    lc = v
                                                    break
                                            except Exception:
                                                pass
                                    if dp is None and p > 0 and lc is not None and lc > 0:
                                        dp = (p - lc) / lc * 100.0
                                    if lc is None and p > 0 and dp is not None and abs(dp + 100.0) > 1e-4:
                                        lc = p / (1.0 + dp / 100.0)
                                    if p > 0:
                                        out[cd] = {
                                            "price": p,
                                            "high": h,
                                            "low": l,
                                            "last_close": round(lc if lc is not None else p, 3),
                                            "day_pct": round(dp if dp is not None else 0.0, 2),
                                        }
                            except Exception:
                                pass
        # 2. 剩余未命中的代码，通过 TDX 批量极速拉取（0.1s 内完成）
        missing = [c for c in clean_codes if c not in out]
        if missing:
            try:
                from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                fetcher = TDXRealtimeFetcher.get_instance()
                qs = fetcher.get_security_quotes_safe(missing)
                for q in qs or []:
                    cd = str(q.get("code") or "").split(".")[0].zfill(6)
                    p = float(q.get("price") or 0.0)
                    h = float(q.get("high") or p)
                    l = float(q.get("low") or p)
                    lc = float(q.get("last_close") or p)
                    dp = None
                    for k in ("percent", "pct", "day_pct"):
                        if k in q and q[k] is not None:
                            try:
                                v = float(q[k])
                                if np.isfinite(v):
                                    dp = v
                                    break
                            except Exception:
                                pass
                    if dp is None and p > 0 and lc > 0 and abs(p - lc) > 1e-4:
                        dp = (p - lc) / lc * 100.0
                    if p > 0:
                        out[cd] = {
                            "price": p,
                            "high": h,
                            "low": l,
                            "last_close": lc,
                            "day_pct": round(dp if dp is not None else 0.0, 2),
                        }
            except Exception:
                pass
        return out

    def _set_status(self, message, summary=None):
        full = str(message)
        primary = summary if summary is not None else full.split("｜", 1)[0].replace("\n", " ")
        if len(primary) > 30:
            primary = primary[:29] + "…"
        self.lbl_status.setText(primary)
        self.lbl_status.setToolTip(full)
        details = getattr(self, "status_details", None)
        if details is not None:
            details.setText(full)
            details.setCursorPosition(0)
            details.setToolTip(full)

    @staticmethod
    def _num_item(text: Any, raw_val: Any = None, color: Optional[QColor] = None, bold: bool = False) -> NumericTableWidgetItem:
        """基于 ATS NumericTableWidgetItem 构建支持高精度数值比对的单元格"""
        it = FusionSortItem(value=text, raw_val=raw_val)
        if color is not None:
            it.setForeground(color)
        if bold:
            f = QFont()
            f.setBold(True)
            it.setFont(f)
        it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        return it

    # ------------------------------------------------------------------
    # 窗口持久化与置顶控制
    # ------------------------------------------------------------------
    def _load_stays_on_top(self) -> bool:
        try:
            val = load_config_node("fusion_ladder_stays_on_top", False)
            return bool(val)
        except Exception:
            return False

    def _on_stays_on_top_toggled(self, checked: bool) -> None:
        self.stays_on_top = bool(checked)
        if checked:
            if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                self._magnetic_dock.on_stays_on_top_changed(True)
            elif self.is_hidden_state:
                self.show_normal_position()
            self.is_hidden_state = False
            self.anchor_edge = None
            self.normal_geometry = None
            if hasattr(self, "snap_timer") and self.snap_timer:
                self.snap_timer.stop()
            if hasattr(self, "hover_timer") and self.hover_timer:
                self.hover_timer.stop()
            set_window_opacity_safe(self, 1.0)
        else:
            if hasattr(self, "hover_timer") and self.hover_timer:
                self.hover_timer.start()

        set_seamless_stay_on_top(self, self.stays_on_top)
        self._save_window_states(is_open=True)

    def _load_saved_geometry(self) -> None:
        """从持久化配置加载窗口几何位置与磁吸状态"""
        try:
            data = load_config_node("fusion_ladder_dialog") or {}
            screen = self.screen() or QApplication.primaryScreen()
            s_geo = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

            if data and isinstance(data, dict):
                rx = int(data.get("x", s_geo.left() + 50))
                ry = int(data.get("y", s_geo.top() + 50))
                rw = int(data.get("width", 1220))
                rh = int(data.get("height", 760))
                rw = max(500, min(rw, s_geo.width()))
                rh = max(320, min(rh, s_geo.height()))
                rx = max(s_geo.left(), min(rx, s_geo.right() - rw))
                ry = max(s_geo.top(), min(ry, s_geo.bottom() - rh))

                self.normal_geometry = QRect(rx, ry, rw, rh)
                self.setGeometry(rx, ry, rw, rh)

                if not self.stays_on_top:
                    saved_edge = data.get("anchor_edge")
                    is_hidden = data.get("is_hidden", False)
                    if saved_edge in ("top", "bottom", "left", "right"):
                        self.anchor_edge = saved_edge
                        self._magnetic_dock.prepare_restored_dock(is_hidden)
                        if not is_hidden and hasattr(self, "hover_timer") and not self.hover_timer.isActive():
                            self.hover_timer.start()
            else:
                self.resize(1220, 760)
                self.normal_geometry = self.geometry()
        except Exception as e:
            logger.debug(f"[FusionLadderDialog] 加载几何位置异常: {e}")
            self.resize(1220, 760)
            self.normal_geometry = self.geometry()

    def _save_window_states(self, is_open: Optional[bool] = None) -> None:
        """保存窗口位置、尺寸、置顶与磁吸隐藏状态"""
        try:
            geom = self.normal_geometry if (self.is_hidden_state and self.normal_geometry) else self.geometry()
            width = max(500, int(geom.width()))
            height = max(320, int(geom.height()))
            x = int(geom.x())
            y = int(geom.y())

            if is_open is None:
                is_open = self.isVisible()

            node_data = {
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "stays_on_top": self.stays_on_top,
                "anchor_edge": None if self.stays_on_top else self.anchor_edge,
                "is_hidden": False if self.stays_on_top else self.is_hidden_state,
                "is_open": is_open,
            }
            self._pending_window_states = {
                "fusion_ladder_dialog": node_data,
                "fusion_ladder_stays_on_top": self.stays_on_top,
                "fusion_ladder_anchor_edge": None if self.stays_on_top else self.anchor_edge,
                "fusion_ladder_is_hidden": False if self.stays_on_top else self.is_hidden_state,
            }
            self._state_save_timer.start()
        except Exception as e:
            logger.debug(f"[FusionLadderDialog] 保存窗口状态异常: {e}")

    def _persist_window_states(self) -> None:
        updates = self._pending_window_states
        if updates is None:
            return
        if save_config_nodes_async(updates):
            self._pending_window_states = None
        else:
            logger.warning("[FusionLadderDialog] 窗口状态未能加入配置写入队列")
            self._state_save_timer.start()

    # ------------------------------------------------------------------
    # 磁吸贴边与平滑展开/隐藏动效
    # ------------------------------------------------------------------
    def start_slide_animation(
        self,
        target_geo: QRect,
        target_opacity: float = 1.0,
        duration: int = 250,
        is_snap_feedback: bool = False,
    ) -> None:
        """平滑滑动与透明度双属性复合动画控制器"""
        if self.anim_group:
            try:
                self.anim_group.stop()
                self.anim_group.deleteLater()
            except Exception:
                pass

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
            self.opacity_anim.setKeyValueAt(0.5, 0.45)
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

    def _detect_and_snap(self) -> None:
        """拖拽结束检测边缘磁吸吸附 (35px 阈值，支持 top / bottom / left / right)"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.detect_and_snap()

    def hide_to_edge(self) -> None:
        """贴边后收缩为独立置顶自适应磁吸把手条"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.hide_to_edge()

    def show_normal_position(self) -> None:
        """鼠标滑过/点击把手条或窗口激活时，平滑展开至原始尺寸与位置 (透明度 1.0)"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def _check_hover(self) -> None:
        """贴边展开态离开自动折叠巡检"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.check_hover()

    # ------------------------------------------------------------------
    # Qt 事件系统处理
    # ------------------------------------------------------------------
    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if self.isMaximized() or self.isFullScreen():
            if hasattr(self, "snap_timer") and self.snap_timer:
                self.snap_timer.stop()
            return
        if getattr(self, "stays_on_top", False):
            if hasattr(self, "snap_timer") and self.snap_timer:
                self.snap_timer.stop()
            self.anchor_edge = None
            self.normal_geometry = None
            return
        if not self.is_hidden_state and not getattr(self, "_in_snap_action", False):
            self._is_dragging = True
            self.anchor_edge = None
            if hasattr(self, "snap_timer") and self.snap_timer:
                self.snap_timer.start(400)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._is_closing = False
        if hasattr(self, "_hot_pool_timer") and not self._hot_pool_timer.isActive():
            from ats.fusion.hot_pool_feed import refresh_interval
            self._hot_pool_timer.start(max(1, int(refresh_interval() * 1000)))
        if getattr(self, "_live_render_suspended", False):
            self._live_render_suspended = False
            QTimer.singleShot(0, self._refresh_visible_shadow_tab)
        if getattr(self, "_shadow_refresh_closed", False):
            self._shadow_refresh_closed = False
            index = self.tabs.currentIndex()
            if getattr(self, "_shadow_refresh_thread", None) is not None:
                self._shadow_refresh_pending = (index, self.cmb_day.currentText().strip() or today_str(), True)
                self._shadow_refresh_timer.start()
            elif index in (0, 4):
                self._queue_shadow_refresh(index)
        if (self.anchor_edge is not None or getattr(self, "is_hidden_state", False)) and not getattr(self, "stays_on_top", False):
            if hasattr(self, "hover_timer") and not self.hover_timer.isActive():
                self.hover_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "hover_timer") and self.hover_timer.isActive():
            self.hover_timer.stop()
        if hasattr(self, "snap_timer") and self.snap_timer.isActive():
            self.snap_timer.stop()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        """系统事件响应：当窗口被系统/Alt+R激活时，若处于边缘折叠隐藏状态，自动平滑展开"""
        try:
            if (event and event.type() == QEvent.Type.WindowStateChange
                    and (self.isMaximized() or self.isFullScreen())):
                self.snap_timer.stop()
                self.hover_timer.stop()
                if self.anim_group:
                    self.anim_group.stop()
                self._in_snap_action = False
                self._is_dragging = False
                self.anchor_edge = None
                self.is_hidden_state = False
                self.normal_geometry = None
                if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                    self._magnetic_dock.hide_handle_only()
                set_window_opacity_safe(self, 1.0)
            if event and event.type() == QEvent.Type.ActivationChange:
                if self.isActiveWindow() and getattr(self, "is_hidden_state", False):
                    self._is_auto_popping = True
                    QTimer.singleShot(500, lambda: setattr(self, "_is_auto_popping", False))
                    self.show_normal_position()
            if (event and event.type() == QEvent.Type.WindowStateChange and not self.isMinimized()
                    and getattr(self, "_live_render_suspended", False)):
                self._live_render_suspended = False
                QTimer.singleShot(0, self._refresh_visible_shadow_tab)
        except Exception:
            pass
        try:
            super().changeEvent(event)
        except Exception:
            pass

    def _check_and_auto_settle_closing(self) -> None:
        """盘后自动执行设计的自动持久化及上下文功能，每日自动更新上下文，无需反复重启"""
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            _desired_settle_ms = int(_pmb_ms(15000, 30000, 180000))
            if hasattr(self, "_closing_settle_timer") and self._closing_settle_timer.interval() != _desired_settle_ms:
                self._closing_settle_timer.setInterval(_desired_settle_ms)
        except Exception:
            pass
        try:
            now_dt = datetime.datetime.now()
            t_str = now_dt.strftime("%H:%M:%S")
            cur_today, is_trade_day, last_trade_day = get_effective_ats_trade_date(now_dt)

            # 1. 挂机与开盘时段自动平滑切入今日实际交易日 (彻底解决开盘前打开导致开盘后一直卡在昨日的问题)
            last_sys_day = getattr(self, "_last_tracked_calendar_day", cur_today)
            is_cross_day = (cur_today != last_sys_day)
            self._last_tracked_calendar_day = cur_today
            if is_trade_day and t_str >= "09:15:00":
                curr_combo_day = self.cmb_day.currentText().strip()
                # 触发切日场景：(1)跨日挂机 (2)盘前启动并在开盘时仍处于上一交易日
                is_pre_market_pending = getattr(self, "_pre_market_pending_rollover", False)
                if (is_cross_day or is_pre_market_pending) and curr_combo_day == last_trade_day:
                    idx = self.cmb_day.findText(cur_today)
                    if idx < 0:
                        self.cmb_day.addItem(cur_today)
                        idx = self.cmb_day.findText(cur_today)
                    self.cmb_day.setCurrentIndex(idx)
                    self._pre_market_pending_rollover = False
                    logger.info(f"[FusionLadder] 开盘时段自动从上一交易日({curr_combo_day})平滑切换至今日实际交易日({cur_today})")
                    self.refresh_live()

            # 2. 盘后自动沉淀：15:00 以后自动执行收盘持久化（仅限工作日/交易日执行）
            if is_trade_day and t_str >= "15:00:00":
                if self._last_auto_settle_day != cur_today:
                    self._execute_closing_session_settlement(cur_today)
                else:
                    self._maybe_auto_replay_after_close(cur_today)
        except Exception as exc:
            logger.warning(f"[FusionLadderDialog] 自动沉淀巡检异常: {exc}")

    def _execute_closing_session_settlement(self, day: str) -> None:
        """执行收盘自动持久化、上下文固化与次日 handoff 交接"""
        try:
            from ats.fusion.session_ctx import default_store
            store = default_store()

            # 只读当日文件，绝不把"回退展示的其他交易日"写进今天
            live_rows = load_live_rows(day, allow_fallback=False)
            # 日志由生产写入进程落盘；UI 不复制 PID 分片回旧单文件。

            store.close_day(
                day,
                phase_path=[{"time": "15:00", "phase": "收盘完成", "note": f"有效梯度标的{len(live_rows)}只"}],
                amount_wan=None,
                # 巡检不测资金量能：传 None 而不是占位 1.0，避免覆盖回放算出的真实比值
                capital_ratio=None,
            )
            try:
                handoff_data = store.handoff(day)
                ho_label = handoff_data.get('label') or (f"{handoff_data.get('from', '')}~{handoff_data.get('to', '')} (共{handoff_data.get('days', 0)}日)" if handoff_data.get('days') else handoff_data.get('note', ''))
                logger.info(f"[FusionLadderDialog] 今日收盘上下文已自动沉淀并完成次日交接: {ho_label}")
            except Exception:
                pass

            self._last_auto_settle_day = day
            save_config_node("fusion_last_auto_settle_day", day)
            self._set_status(f"✅ 今日收盘上下文已自动沉淀 (session_ctx/{day}.json)")

            # 收盘后补跑当日回放：T+1 订单 / 信号面板 / 验收复盘 三张表的数据源是回放结果，
            # 实盘影子流不产生成交，不补跑就会一直是空的。
            self._maybe_auto_replay_after_close(day)
        except Exception as e:
            logger.warning(f"[FusionLadderDialog] 收盘沉淀失败: {e}")

    def _maybe_auto_replay_after_close(self, day: str) -> None:
        """Retry this trade day's replay until a worker commits the archive."""
        try:
            if getattr(self, "_is_closing", False) or self._auto_replay_day == day or self._worker is not None:
                return
            if any(getattr(dialog._worker, "auto_close_day", "") == day for dialog in _CLOSING_DIALOGS):
                return
            result = self._result
            if result is not None and result.day == day and result.meta.get("iteration_dir"):
                return
            now = time.monotonic()
            retry_day, retry_at = self._auto_replay_retry
            if retry_day == day and now < retry_at:
                return
            self._auto_replay_retry = (day, now + 60)
            if load_config_node("fusion_last_auto_replay_day", "") == day:
                self._auto_replay_day = day
                return
            if not bool(load_config_node("fusion_auto_replay_after_close", True)):
                return
            idx = self.cmb_replay_day.findText(day)
            if idx < 0:
                self._refresh_replay_days()
                self._set_status("状态：自动收盘沉淀已完成；该日分时缓存待核验，未启动回放")
                return
            self.cmb_replay_day.setCurrentIndex(idx)
            logger.info("[FusionLadder] 收盘后自动回放 %s：补齐 T+1/信号面板/验收复盘", day)
            if self._start_worker([], auto_close_day=day):
                self._set_status(f"状态：今日收盘上下文已自动沉淀，自动回放 {day} 中…")
        except Exception as exc:
            logger.warning("[FusionLadder] 收盘后自动回放触发失败: %s", exc)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        """快捷键：T 切换置顶，F 同侧磁吸分组整理，Q 同侧分组最前显示/隐藏，Escape 优先贴边隐藏"""
        if event.key() == Qt.Key.Key_T:
            if hasattr(self, "chk_on_top"):
                self.chk_on_top.setChecked(not self.chk_on_top.isChecked())
            return
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            if self._magnetic_dock.handle_key_press(event):
                return
        if event.key() == Qt.Key.Key_Escape:
            if self.anchor_edge and not self.is_hidden_state and not self.stays_on_top:
                self.hide_to_edge()
                return
            self.close()
            return
        super().keyPressEvent(event)

    def _on_hp_notify_toggled(self, checked: bool) -> None:
        """用户切换梯度热榜通知开关，原子异步持久化落盘并联动清理队列。"""
        try:
            set_hot_pool_notification_enabled(checked)
            if checked:
                self._hot_pool_notification_started_ts = time.time()
            logger.info(f"🔔 [HotPool] 梯度热榜信号通知开关已更新并原子持久化落盘: {checked}")
        except Exception as e:
            logger.warning(f"保存梯度热榜通知开关失败: {e}")

    # ------------------------------------------------------------------
    # 实时与回补数据展示
    # ------------------------------------------------------------------
    def _manual_refresh_hot_pool(self) -> None:
        """用户手动强制刷新热榜；回放态只重新展示已有结果，不重新计算。"""
        flush_options = getattr(self, "_flush_hot_pool_options", None)
        if flush_options is not None:
            flush_options()
        self._hp_render_signature = None
        request_id = int(getattr(self, "_hot_pool_request_sequence", 0)) + 1
        self._hot_pool_request_sequence = request_id
        self._hot_pool_manual_request_id = None
        day = self.cmb_day.currentText().strip() or today_str()
        result = getattr(self, "_result", None)
        replay_meta = getattr(result, "meta", {}) if result is not None else {}
        replay_seats = getattr(result, "hot_pool_seats", {}) if result is not None else {}
        replay_candidates = getattr(result, "hot_pool_candidates", {}) if result is not None else {}
        replay_has_hot_pool = bool((replay_meta or {}).get("hot_pool_enabled")
                                   or replay_seats or replay_candidates)
        replay_mode = (getattr(self, "_hot_pool_use_replay", True) and replay_has_hot_pool
                       and getattr(result, "day", "") == day)
        if replay_mode:
            started = time.perf_counter()
            _hot_pool_log(logging.INFO, "[HotPoolManual] request=%s day=%s source=replay_existing action=display start",
                        request_id, day)
            try:
                replay_state = _replay_hot_pool_state(result)
                self.refresh_hot_pool()
                if "热榜展示失败" in self.lbl_status.text():
                    self.lbl_hp_stats.setText(f"手动刷新#{request_id} {day} 回放展示失败")
                    self.lbl_status.setText(f"状态：热榜刷新失败 #{request_id}")
                    return
                metrics = self._hot_pool_manual_metrics(replay_state)
                elapsed = time.perf_counter() - started
                message = (f"手动刷新#{request_id} {day} 回放已重新展示（未重算） | 来源:{metrics['source']}"
                           f" | 快照报价:{metrics['quotes']}/快照新鲜:{metrics['fresh']} | 候选:{metrics['candidates']}"
                           f" | 主榜:{metrics['main']} | 候补:{metrics['reserve']} | 淘汰:{metrics['evicted']}"
                           f" | 筛选:{metrics['filtered']}" + (" | 空榜" if metrics["empty"] else ""))
                self.lbl_hp_stats.setText(message)
                self.lbl_hp_stats.setToolTip(message + f"\nframe_diagnostics={metrics['diagnostics']}")
                self.lbl_status.setText(f"状态：刷新#{request_id} {day} 回放已展示 | {elapsed:.2f}s")
                self.lbl_status.setToolTip(message)
                _hot_pool_log(logging.INFO, "[HotPoolManual] request=%s day=%s source=replay_existing completed elapsed=%.3fs quotes=%d fresh_snapshot=%d candidates=%d main=%d reserve=%d evicted=%d filtered=%d frame_source=%s empty=%s",
                            request_id, day, elapsed, metrics["quotes"], metrics["fresh"], metrics["candidates"],
                            metrics["main"], metrics["reserve"], metrics["evicted"], metrics["filtered"],
                            metrics["source"], metrics["empty"])
                _hot_pool_log(logging.INFO, "[HotPoolManual] request=%s rejection_counts=%s quote_contract=%s",
                            request_id, metrics["diagnostics"].get("rejection_counts", {}),
                            metrics["diagnostics"].get("quote_contract", {}))
            except Exception:
                _hot_pool_log(logging.ERROR, "[HotPoolManual] request=%s day=%s source=replay_existing failed",
                              request_id, day, exc_info=True)
                self.lbl_hp_stats.setText(f"手动刷新#{request_id} {day} 回放展示失败")
                self.lbl_status.setText(f"状态：热榜刷新失败 #{request_id}")
            return

        self._hot_pool_manual_request_id = request_id
        generation = getattr(self, "_hot_pool_selection_generation", 0)
        started = time.perf_counter()
        message = f"手动刷新#{request_id} {day} 实盘观察：请求已提交，后台读取中…"
        self.lbl_hp_stats.setText(message)
        self.lbl_hp_stats.setToolTip(message)
        self.lbl_status.setText(f"状态：{message}")
        _hot_pool_log(logging.INFO, "[HotPoolManual] request=%s day=%s source=live_poll start", request_id, day)
        try:
            self._start_hot_pool_poll(day, force=True, request_id=request_id,
                                      request_generation=generation, manual_started=started)
        except Exception:
            _hot_pool_log(logging.ERROR, "[HotPoolManual] request=%s day=%s source=live_poll dispatch failed",
                          request_id, day, exc_info=True)
            self.lbl_hp_stats.setText(f"手动刷新#{request_id} {day} 请求失败")
            self.lbl_status.setText(f"状态：热榜刷新失败 #{request_id}")

    def _hot_pool_request_is_current(self, request) -> bool:
        request_id = request.get("request_id")
        if request_id is None:
            return True
        selected_day = self.cmb_day.currentText().strip() or today_str()
        return (request_id == getattr(self, "_hot_pool_manual_request_id", None)
                and request.get("request_generation") == getattr(self, "_hot_pool_selection_generation", 0)
                and request.get("day") == selected_day
                and request.get("log_dir", self.log_dir) == self.log_dir)

    def _hot_pool_filtered_count(self, hp_state) -> int:
        if hp_state is None:
            return 0
        from ats.ui.hot_pool_controls import select_rows
        _, count = select_rows(self, hp_state, time.time(), getattr(hp_state, "_is_replay_projection", False))
        return count

    def _hot_pool_manual_metrics(self, hp_state) -> dict:
        diagnostics = getattr(hp_state, "frame_diagnostics", {}) if hp_state is not None else {}
        seats = hp_state.seats.values() if hp_state is not None else ()
        n_core = n_trend = n_bottom = n_reserve = n_evicted = 0
        for st in seats:
            quote_ts = float(st.evidence.get("last_quote_ts") or st.last_valid_ts or 0)
            current = (getattr(hp_state, "_is_replay_projection", False)
                       or (quote_ts > 0 and abs(time.time() - quote_ts) <= 60
                           and hp_state._seat_is_current(st, time.time())))
            n_core += current and st.seat == "CORE_LEADER"
            n_trend += current and st.seat == "TREND_WATCH"
            n_bottom += current and st.seat == "BOTTOM_WATCH"
            reserve = bool(st.evidence.get("tracking_reserve"))
            n_reserve += current and reserve
            n_evicted += st.seat == "EVICTED" and not reserve
        return {
            "source": diagnostics.get("source") or "unknown",
            "quotes": int(diagnostics.get("quote_count", 0) or 0),
            "fresh": int(diagnostics.get("fresh_quote_count", 0) or 0),
            "candidates": len(hp_state.candidates) if hp_state is not None else 0,
            "main": n_core + n_trend + n_bottom,
            "reserve": n_reserve,
            "evicted": n_evicted,
            "filtered": self._hot_pool_filtered_count(hp_state),
            "empty": hp_state is None or (not hp_state.candidates and not hp_state.seats),
            "diagnostics": diagnostics,
        }

    def refresh_hot_pool(self) -> None:
        """刷新梯度热榜表格与统计信息。"""
        try:
            from ats.fusion.hot_pool import load_hot_pool_state, translate_reason_to_cn, TRANSITION_CN
            day = self.cmb_day.currentText().strip() or today_str()
            log_dir = getattr(self, "log_dir", "")
            if getattr(self, "_hp_page_day", day) != day:
                self._hp_page = 0
            self._hp_page_day = day

            # 明确展示刚完成的同日回放，不能被生产空快照覆盖。
            res = getattr(self, "_result", None)
            is_replay = False
            hp_state = None
            if (getattr(self, "_hot_pool_use_replay", True) and res is not None
                    and getattr(res, "day", "") == day):
                if getattr(self, "_hot_pool_replay_result", None) is not res:
                    self._hot_pool_replay_state = _replay_hot_pool_state(res)
                    self._hot_pool_replay_result = res
                hp_state = self._hot_pool_replay_state
                is_replay = hp_state is not None

            # 快照由后台线程读取；UI 只消费已完成的内存结果。
            cached = getattr(self, "_hot_pool_loaded_snapshot", None)
            if not is_replay:
                if cached is None or cached[:2] != (day, log_dir):
                    self._start_hot_pool_poll(day)
                    return
                hp_state = cached[2]
            source_label = "回放·分钟量价代理" if is_replay else "实盘观察"
            diag = hp_state.frame_diagnostics if hp_state is not None else {}
            diagnostic_text = (f"帧报价{diag.get('quote_count', 0)} / 帧内新鲜{diag.get('fresh_quote_count', 0)}"
                               f" / 候选{len(hp_state.candidates) if hp_state else 0}"
                               f" / 结构合格{diag.get('structure_qualified', 0)}"
                               f" / 配额待评{diag.get('structure_deferred', 0)}")
            if hp_state is not None:
                diagnostic_text += (f" / 历史轨迹{len(hp_state.observation_history)}"
                                    f"（{hp_state.history_diagnostics.get('status', 'not_loaded')}）")
                old_names = getattr(self, "_hp_names", {})
                self._hp_names = {code: old_names.get(code) or name_of(code) for code in hp_state.seats}
                from ats.ui.hot_pool_presenter import market_route_overview
                route_text, route_tip = market_route_overview(
                    hp_state, time.time(), self._hp_names, replay=is_replay)
            else:
                route_text = "量价主线：未知（尚未读取热榜状态）"
                route_tip = "状态快照尚未载入；当前没有可核验的板块脉冲或资金证据。"
            overview_label = getattr(self, "lbl_hp_overview", None)
            if overview_label is not None:
                overview_label.setText(route_text)
                overview_label.setToolTip(route_tip)
            if hp_state is not None and not is_replay and "quote_count" not in diag:
                diagnostic_text = (f"行情诊断缺失（未知，不代表报价为0） / 候选{len(hp_state.candidates)}"
                                   "；请核对行情写入进程是否已更新并重启")
            elif diag.get("quote_count", 0) and not diag.get("fresh_quote_count", 0):
                diagnostic_text += "；全部报价时间缺失或过期（60秒门禁）"
            warmup = (diag.get("quote_contract") or {}).get("volume_warmup_count", 0)
            if warmup:
                diagnostic_text += f"；短窗量能积累{warmup}只"
            self.lbl_hp_stats.setToolTip(f"{source_label} | {diagnostic_text}\n"
                f"结构扫描拒绝计数: {diag.get('rejection_counts', {})}\n"
                f"行情字段诊断: {diag.get('quote_contract', {})}\n"
                "结构力度为量价观察证据，不能据此确认主力资金身份。")

            from ats.ui.hot_pool_controls import (
                evaluate_projection, options, preserve_table, update_facet_counts, update_pager,
            )
            now = time.time()

            def _sync_pulse_dropdown(pulse_total: int, pulse_counts: Dict[str, int]) -> None:
                if hp_state is None:
                    return
                confirmed_pulses = [p for p in hp_state.sector_engine.pulses.values() if p.is_confirmed]
                confirmed_pulses.sort(
                    key=lambda cp: (
                        pulse_counts.get(cp.sector_key, 0) > 0,
                        pulse_counts.get(cp.sector_key, 0),
                        cp.active_count,
                    ),
                    reverse=True,
                )
                pulse_items = [(f"全部板块脉冲 ({pulse_total})", None)]
                for cp in confirmed_pulses:
                    t_str = time.strftime("%H:%M", time.localtime(cp.first_pulse_ts)) if cp.first_pulse_ts > 0 else "--:--"
                    p_cnt = pulse_counts.get(cp.sector_key, 0)
                    pulse_items.append((
                        f"{cp.sector_name} · {p_cnt}只 (群起{cp.active_count}/{cp.valid_count} 覆盖{int(cp.coverage_ratio*100)}% 始于{t_str})",
                        cp.sector_key,
                    ))
                pulse_sig = tuple(pulse_items)
                if pulse_sig == getattr(self, "_hp_pulse_items_sig", None):
                    return
                curr_data = self.cb_hp_pulse.currentData()
                curr_sel = self.cb_hp_pulse.currentText()
                pulse_inited = getattr(self, "_hp_pulse_initialized", False)
                self.cb_hp_pulse.blockSignals(True)
                self.cb_hp_pulse.clear()
                for text_item, data_item in pulse_items:
                    self.cb_hp_pulse.addItem(text_item, data_item)
                saved_pulse = getattr(self, "_hp_options", {}).get("pulse")
                target_data = curr_data if (pulse_inited or curr_data is not None) else saved_pulse
                idx = self.cb_hp_pulse.findData(target_data) if target_data is not None else 0
                if idx >= 0:
                    self.cb_hp_pulse.setCurrentIndex(idx)
                self.cb_hp_pulse.blockSignals(False)
                if target_data is not None and idx < 0:
                    self._hp_options["pulse"] = None
                    self._hp_page = 0
                    save_options = getattr(self, "_save_hot_pool_options", None)
                    if callable(save_options):
                        save_options()
                self._hp_pulse_initialized = True
                self._hp_pulse_items_sig = pulse_sig

            if hp_state is None or not hp_state.seats:
                if getattr(self, "_hp_pulse_initialized", False):
                    _sync_pulse_dropdown(0, {})
                elif self.cb_hp_pulse.count():
                    self.cb_hp_pulse.setItemText(0, "全部板块脉冲 (0)")
                update_facet_counts(self, {})
                self._hp_page = 0
                self._hp_page_count = 1
                update_pager(self, 0, 1)
                hint = (f"{source_label}暂无席位；{diagnostic_text}" if hp_state is not None else
                        "未读取到当日热榜状态；可运行按日回放重算观察榜")
                self._fill_table_hint(self.tbl_hot_pool, f"{day} {hint}")
                self.lbl_hp_stats.setText(f"{day} {hint}")
                FusionLadderDialog._set_status(self, f"{day} {hint}")
                return

            header_sort = getattr(self, "_hp_header_sort", None)
            projected, filtered_count, facets = evaluate_projection(self, hp_state, now, is_replay, all_rows=bool(header_sort))
            _sync_pulse_dropdown(facets.get("pulse_total", 0), facets.get("pulse_counts") or {})
            update_facet_counts(self, facets)
            update_pager(self, self._hp_page, self._hp_page_count)

            from ats.ui.hot_pool_presenter import ats_linkage_snapshot
            linkage = ats_linkage_snapshot(time.time(), day, replay=is_replay)
            session_days = hp_state.history_diagnostics.get("days") or []

            SEAT_DISPLAY = {
                "CORE_LEADER": "👑 核心领涨",
                "TREND_WATCH": "📈 趋势观察",
                "BOTTOM_WATCH": "🌱 底部潜伏",
                "EVICTED": "📉 降级/淘汰",
            }
            CONFIRM_DISPLAY = {
                "SECTOR_CONFIRMED": "✅ 已确认",
                "CONFIRMED": "✅ 已确认",
                "PENDING_SECTOR": "⏳ 待板块确认",
                "DECAY_WATCH": "⚠️ 脉冲衰减",
                "UNCONFIRMED": "⏳ 待确认",
            }
            SOURCE_DISPLAY = {
                "premarket_seed": "盘前种子",
                "intraday_sector_pulse": "脉冲激活",
                "intraday_structure": "独立结构发现",
                "historical_strength": "历史结构接续",
                "fused_signal": "融合梯度接续",
                "cross_day_carry": "跨日继承",
                "delayed_budget_activation": "预算延迟激活",
                "seed": "盘前种子",
                "pulse_activate": "脉冲激活",
                "carry": "跨日继承",
            }


            def build_hot_pool_row(st, info, for_sort=False):
                s_disp = SEAT_DISPLAY.get(st.seat, st.seat)
                history = hp_state.observation_history.get(st.code, [])
                historical_only = st.seat == "NONE" and st.evidence.get("historical_observation")
                if historical_only:
                    s_disp = "历史轨迹·" + info["historical_grade"]
                tracking_reserve = bool(st.evidence.get("tracking_reserve"))
                if tracking_reserve:
                    s_disp = "🔎 候补持续跟踪"
                quote_status = st.evidence.get("freshness")
                replay_retained = is_replay and quote_status == "stale"
                stale_quote = quote_status in ("stale", "awaiting_quote", "warming_up") and not replay_retained
                quote_ts = float(st.evidence.get("last_quote_ts") or st.last_valid_ts or 0)
                if not is_replay and not (quote_ts > 0 and abs(time.time() - quote_ts) <= 60):
                    stale_quote = True
                if stale_quote:
                    s_disp += "（留存·已过期/待更新）"
                elif replay_retained:
                    s_disp += "（末次有效观察）"
                nm = self._hp_names.get(st.code) or name_of(st.code)
                pulse = hp_state.sector_engine.pulses.get(st.primary_sector)
                sec_disp = pulse.sector_name if pulse else (st.primary_sector.split(":", 1)[-1] if ":" in st.primary_sector else st.primary_sector)

                obs_today = float(getattr(st, "first_observed_ts_today", 0.0) or 0.0)
                obs_any = float(getattr(st, "first_observed_ts", 0.0) or 0.0)
                actual_times = [r.get("first_observed_ts", 0) for r in history if r.get("first_observed_ts", 0) > 0]
                if actual_times:
                    obs_any = min(actual_times + ([obs_any] if obs_any > 0 else []))
                cand = hp_state.candidates.get(st.code) if hp_state and hp_state.candidates else None
                source_raw = cand.source if cand else "seed"

                lead_sec_str = "--"
                if pulse and pulse.first_pulse_ts > 0:
                    if obs_today > 0:
                        diff_s = int(obs_today - pulse.first_pulse_ts)
                        if abs(diff_s) > 28800 or (source_raw in ("carry", "cross_day_carry") and diff_s < -3600):
                            lead_sec_str = "跨日先手"
                        elif diff_s <= 0:
                            lead_sec_str = f"率先+{abs(diff_s)}s"
                        else:
                            lead_sec_str = f"跟风+{diff_s}s"
                    elif obs_any > 0:
                        if source_raw in ("carry", "cross_day_carry") or (pulse.first_pulse_ts - obs_any) > 28800:
                            lead_sec_str = "跨日先手"
                        else:
                            diff_s = int(obs_any - pulse.first_pulse_ts)
                            if diff_s <= 0:
                                lead_sec_str = f"率先+{abs(diff_s)}s"
                            else:
                                lead_sec_str = f"跟风+{diff_s}s"

                confirm_disp = CONFIRM_DISPLAY.get(st.sector_confirm_state, st.sector_confirm_state)
                source_str = SOURCE_DISPLAY.get(source_raw, source_raw)
                if history:
                    source_str += f"·{len(history)}日轨迹"
                    if len(history) > 1:
                        delta = (history[-1].get("score", 0) or 0) - (history[-2].get("score", 0) or 0)
                        source_str += "·增强" if delta > 0 else "·减弱" if delta < 0 else "·持平"
                strength = st.evidence.get("structure_strength") or {}
                stage_name = {"BREAKOUT": "结构突破", "TREND_HOLD": "趋势承接",
                              "TREND_RETEST": "趋势回测", "RECLAIM": "结构收复"}.get(strength.get("stage"), "")
                if stage_name:
                    source_str += f"·{stage_name}"

                if tracking_reserve:
                    reason_disp = "主榜让位，结构仍受跟踪"
                elif st.eviction_reason:
                    reason_disp = translate_reason_to_cn(st.eviction_reason)
                else:
                    reason_disp = "观察中" if st.seat != "EVICTED" else "破位淘汰"

                t_obs = (time.strftime("%H:%M:%S" if today_str(obs_any) == day else "%m-%d %H:%M",
                                       time.localtime(obs_any)) if obs_any > 0 else "--:--:--")
                t_alr = time.strftime("%H:%M:%S", time.localtime(st.first_alert_ts)) if st.first_alert_ts > 0 else "--:--:--"

                cur_px = getattr(st, "price", 0.0) or st.peak_price
                cur_pct = getattr(st, "pct", 0.0)
                # 10V 状态显式区分当前是否仍在线上 (线上 vs 失守/水下)
                is_above = getattr(st, "is_above_10v", False)
                if st.ref_10v <= 0:
                    v10_disp = "基准不可用"
                elif is_above:
                    v10_disp = "线上"
                elif st.first_10v_reclaim_ts > 0:
                    v10_disp = "失守(线下)"
                else:
                    v10_disp = "水下"

                vals = [
                    s_disp, st.code, nm, confirm_disp, sec_disp,
                    st.evidence.get("tracking_score", st.watch_score) if tracking_reserve else st.watch_score,
                    lead_sec_str, cur_px, f"{cur_pct:+.2f}%",
                    f"{st.alpha_vs_sector:+.2f}%", v10_disp,
                    "承接" if st.evidence.get("intraday_supported") or strength.get("vwap_supported") else "待确认", t_obs, t_alr, source_str,
                    st.evidence.get("tracking_reserve_bars", 0) if tracking_reserve else st.sustained_bars,
                    f"{st.max_drawdown_pct:.1f}%", reason_disp
                ]
                if st.evidence.get("sector_freshness") == "unavailable":
                    vals[9] = "--"
                if stale_quote:
                    for col in (5, 7, 8, 9, 10, 11):
                        vals[col] = "--"
                    if history:
                        vals[5] = f"历史{history[-1].get('score', '--')}"
                if history and not obs_any:
                    first_history = next((r.get("first_qualified_ts") for r in history if r.get("first_qualified_ts")), None)
                    if first_history:
                        vals[12] = "历史" + time.strftime("%m-%d %H:%M", time.localtime(first_history))
                if historical_only:
                    vals[15] = sum(r.get("supported_bars", 0) for r in history)
                    vals[17] = "历史结构待今日确认" if stale_quote else "今日结构待确认"

                from ats.ui.hot_pool_presenter import details, linkage_cell, finite
                info["fresh"] = not stale_quote
                if stale_quote and history:
                    vals[5] = f"历史{info['score']:.2f}" if info["score"] is not None else "--"
                if replay_retained:
                    info["status_label"] = "回放留存（末次有效观察）"
                source_tip = details(st, history, info) if not for_sort else ""
                if self.tbl_hot_pool.columnCount() > 18:
                    external = info["evidence"]
                    local = info["local"]
                    def amount_text(value, scale):
                        from ats.ui.hot_pool_presenter import finite
                        numeric = finite(value)
                        return f"{numeric / scale:.2f}" if numeric is not None else "未知"
                    direction = local.get("direction_amount_yuan")
                    direction_text = amount_text(direction, 1e4)
                    if direction is None and local.get("estimated_direction_amount_yuan") is not None:
                        direction_text = "估" + amount_text(local["estimated_direction_amount_yuan"], 1e4)
                    vals += [info["label"], amount_text(info["last_price"], 1), info["observed_date"],
                             direction_text,
                             "有效" if external.get("funds_status") == "valid" else "未知/过期",
                             amount_text(external.get("float_cap_yuan"), 1e8),
                             amount_text(external.get("liquidity_amount_yuan"), 1e8)]
                    if self.tbl_hot_pool.columnCount() > 25:
                        vals += [info["sequence_compact"] or "无历史强度", f"{info['delta']:+.2f}" if info["delta"] is not None else "--",
                                 time.strftime("%m-%d %H:%M", time.localtime(info["changed_ts"])) if info["changed_ts"] else "--", info["historical_grade"]]
                    if self.tbl_hot_pool.columnCount() > 29:
                        alpha_value, alpha_tip = linkage_cell(linkage, "alpha", st.code)
                        ladder_value, ladder_tip = linkage_cell(linkage, "ladder", st.code)
                        posthoc = external.get("posthoc") or {}
                        theme = posthoc.get("theme_name") or posthoc.get("hot_tag")
                        reason = posthoc.get("hot_reason") or posthoc.get("theme_logic")
                        posthoc_value = ("55188·" + str(theme).replace("\n", " ")[:24]
                                         if theme else "无可用本地记录")
                        available_ts = finite(external.get("posthoc_available_ts"))
                        posthoc_tip = ((f"55188 后验题材：{escape(str(theme or '无题材名'))}；原因：{escape(str(reason or '未记录'))}；"
                            f"可见时间：{time.strftime('%m-%d %H:%M:%S', time.localtime(available_ts)) if available_ts else '未知'}。"
                            "仅作事后对照，不表示信号前已有催化或真实资金流入。") if posthoc else
                            "55188：当前本地证据中无可用匹配；这不表示题材或催化不存在。")
                        tide_value, tide_tip = linkage_cell(linkage, "tide", st.code)
                        align_info = None
                        try:
                            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                            c_eng = CatcherAlignmentEngine.get_instance()
                            align_info = c_eng.get_stock_alignment(st.code)
                            v3_b = c_eng.get_v3_linkage_badge(st.code)
                            if v3_b.get("detail_line"):
                                tide_tip = f"{tide_tip}\n• 🐎 潮汐钟摆V3: {v3_b['detail_line']}"
                        except Exception:
                            align_info = None
                        grad_val = str(align_info.get("gradient_label") or "--") if align_info else "--"
                        days_val = f"{int(align_info.get('days_tracked', 1))}日" if align_info else "--"
                        cum_val = f"{float(align_info.get('cum_return_pct', 0.0)):+.2f}%" if align_info else "--"
                        pstate_val = (
                            str(align_info.get("ebb_label") or ("🔴退潮破位" if int(align_info.get("ebb_level") or 0) >= 2 else "🟡退潮预警"))
                            if (align_info and int(align_info.get("ebb_level") or 0) >= 1)
                            else (str(align_info.get("profit_state") or "--") if align_info else "--")
                        )
                        vals += [
                            info["listing_days_label"], alpha_value, ladder_value, posthoc_value,
                            tide_value, grad_val, days_val, cum_val, pstate_val,
                        ][:max(0, self.tbl_hot_pool.columnCount() - len(vals))]
                retained = st.evidence.get("retained_quote") or {}
                retained_matches_price = retained.get("price") == info["last_price"]
                if stale_quote and retained.get("percent") is not None and retained_matches_price:
                    vals[8] = f"留存{retained['percent']:+.2f}%"
                if stale_quote and history and self.tbl_hot_pool.columnCount() > 18:
                    past_strength = history[-1].get("strength") or {}
                    past_ref = past_strength.get("ref_10v")
                    past_price = history[-1].get("last_price")
                    if past_ref and past_price:
                        vals[10] = "历史线上" if past_price >= past_ref else "历史线下"
                    else:
                        vals[10] = "历史未核验"
                    vals[11] = "历史承接" if past_strength.get("vwap_supported") else "历史待修复"
                    if info["local"].get("continuous_positive"):
                        vals[11] += "·连续正向"
                if stale_quote:
                    vals[16] = f"{info['drawdown']:.2f}%" if info["drawdown"] is not None else "--"
                    if info["observed_ts"] and time.strftime("%Y-%m-%d", time.localtime(info["observed_ts"])) == day:
                        vals[7] = f"留存{info['last_price']:.2f}"
                    if (retained.get("percent") is None or not retained_matches_price) and st.last_valid_ts > 0 and quote_ts > 0 and time.strftime("%Y-%m-%d", time.localtime(quote_ts)) == day:
                        vals[8] = f"留存{st.pct:+.2f}%"
                if vals[6] == "--":
                    vals[6] = "无共振基准"
                if vals[13] == "--:--:--":
                    vals[13] = "未提示"
                return vals, source_tip, history, tracking_reserve, alpha_tip if len(vals) > 30 else "", ladder_tip if len(vals) > 31 else "", posthoc_tip if len(vals) > 32 else "", tide_tip if len(vals) > 33 else ""

            if header_sort:
                column, descending = header_sort
                keyed = []
                for st, info in projected:
                    vals, *_ = build_hot_pool_row(st, info, for_sort=True)
                    val = vals[column] if column < len(vals) else None
                    item = FusionSortItem(str(val) if val is not None else "--")
                    item.set_raw_value(val)
                    if column in (5, 7, 18, 19, 20, 26, 27):
                        raw = {5: info["score"], 7: info["last_price"], 18: info["priority"], 19: info["last_price"], 20: info["observed_ts"], 26: info["delta"], 27: info["changed_ts"]}[column]
                        item.set_raw_value(raw / 60 if column in (20, 27) and raw is not None else raw)
                    keyed.append((item, st, info))
                valid = [entry for entry in keyed if not entry[0]._is_empty()]
                empty = [entry for entry in keyed if entry[0]._is_empty()]
                valid.sort(key=lambda entry: entry[0], reverse=descending)
                projected = [(st, info) for _, st, info in valid + empty]
                limit = options(self).get("limit", 0)
                if limit:
                    projected = projected[self._hp_page * limit:(self._hp_page + 1) * limit]
            # 🎯 强制保底定位注入：若外部指定了待定位标的且被当前过滤/条数排查在外，强制将其保底注入到表格首行
            force_code = getattr(self, "_hp_force_target_code", None)
            if force_code and hp_state is not None and getattr(hp_state, "seats", None):
                force_code_clean = str(force_code).strip().zfill(6)
                if not any(s.code == force_code_clean for s, _ in projected):
                    target_st = hp_state.seats.get(force_code_clean)
                    if target_st:
                        from ats.ui.hot_pool_presenter import presentation
                        projected.insert(0, (target_st, presentation(target_st,
                            hp_state.observation_history.get(target_st.code, []), now, is_replay,
                            hp_state.history_diagnostics.get("days"), day)))
            target_seats = [st for st, _ in projected]

            # 统计
            current_rows = [s for s in hp_state.seats.values() if is_replay or (
                float(s.evidence.get("last_quote_ts") or s.last_valid_ts or 0) > 0
                and abs(time.time() - float(s.evidence.get("last_quote_ts") or s.last_valid_ts)) <= 60
                and hp_state._seat_is_current(s, time.time()))]
            n_core = sum(1 for s in current_rows if s.seat == "CORE_LEADER")
            n_trend = sum(1 for s in current_rows if s.seat == "TREND_WATCH")
            n_bottom = sum(1 for s in current_rows if s.seat == "BOTTOM_WATCH")
            n_reserve = sum(bool(s.evidence.get("tracking_reserve")) for s in current_rows)
            n_evicted = sum(1 for s in hp_state.seats.values() if s.seat == "EVICTED" and not s.evidence.get("tracking_reserve"))
            newest = max((float(s.evidence.get("last_quote_ts") or s.last_valid_ts or 0)
                          for s in hp_state.seats.values()), default=0)
            newest = max(newest, max((float((s.evidence.get("retained_quote") or {}).get("ts", 0))
                                      for s in hp_state.seats.values()), default=0))
            stamp = newest or max((float(r.get("last_ts", 0)) for rows in hp_state.observation_history.values()
                                   for r in rows), default=0)
            updated = time.strftime("%m-%d %H:%M:%S", time.localtime(stamp)) if stamp else "未知"
            read_time = time.strftime("%H:%M:%S")
            stats = (f"{source_label} | 核心:{n_core} | 趋势:{n_trend} | 底部:{n_bottom} | 候补:{n_reserve}"
                     f" | 淘汰:{n_evicted} | 历史轨迹:{len(hp_state.observation_history)}"
                     f" | 筛选:{filtered_count} / 展示:{len(target_seats)}"
                     f" | 数据:{updated} | 读取:{read_time}"
                     f" | 留存报价:{diag.get('retained_quote_count', 0)}"
                     f" | 资金核验有效:{diag.get('real_flow_valid', 0)}（缺失未知） | {diagnostic_text}")
            retained_seats = sum(s.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH") and s.last_valid_ts > 0
                                 for s in hp_state.seats.values())
            opts = options(self)
            active_filters = [name for key,name in (("exclude_chasing","排除延伸"),("equity_only","个股"),("cap_only","50–100亿"),("liquid_only","额≥1亿")) if opts.get(key)]
            if opts.get("quality", "all") != "all":
                active_filters.append({"repair":"连续修复","fresh":"当前有效","preferred":"承接优选","history":"历史观察"}.get(opts["quality"],"类别筛选"))
            if opts.get("quick_signals"):
                from ats.ui.hot_pool_presenter import QUICK_SIGNAL_SPECS
                q_labels = dict((k, lbl) for k, lbl, _ in QUICK_SIGNAL_SPECS)
                active_filters.extend(q_labels.get(k, k) for k in opts["quick_signals"])
            if opts.get("min_score", 0):
                active_filters.append(f"分≥{opts['min_score']}")
            if opts.get("query") or (hasattr(self, "ed_search") and self.ed_search.text().strip()):
                active_filters.append("搜索")
            if self.cb_hp_pulse.currentData():
                active_filters.append("板块")
            catcher_stat_txt = ""
            try:
                tide_lk = linkage.get("tide") or {}
                c_stats = tide_lk.get("stats") or {}
                v3_sum = tide_lk.get("v3_summary") or {}
                v3_part = ""
                nvr = v3_sum.get("mkt_water_norm_vr")
                if nvr is not None:
                    v3_part += f" · 💧水量{float(nvr):.2f}x({v3_sum.get('wave_short', '震荡轮动')})"
                if v3_sum.get("handoff_text"):
                    v3_part += f" · {v3_sum['handoff_text']}"
                if c_stats.get("total", 0) > 0:
                    gc = c_stats.get("gradient_counts") or {}
                    ebb_cnt = int(c_stats.get("ebb_warn_count") or 0)
                    ebb_part = f" · 🌊退潮{ebb_cnt}只" if ebb_cnt > 0 else ""
                    catcher_stat_txt = (
                        f" · 捕手跟踪{c_stats['total']}股(留强{c_stats['active_strong']} · "
                        f"胜率{c_stats['win_rate']:.0f}% · 均盈{c_stats['avg_return_pct']:+.1f}% · "
                        f"G4:{gc.get(4,0)} G3:{gc.get(3,0)} · 共振{c_stats['multi_resonance_count']}{ebb_part}{v3_part})"
                    )
                elif v3_part:
                    catcher_stat_txt = v3_part
            except Exception:
                pass
            self.lbl_hp_stats.setText(f"{source_label} · 当前席位{n_core+n_trend+n_bottom} · 趋势:{n_trend} · 候补:{n_reserve} · 留存席位{retained_seats} · 历史{len(hp_state.observation_history)}"
                f" · 筛选{filtered_count}/展示{len(target_seats)} · 数据{updated} · 读取{read_time}"
                f" · 条件:{'/'.join(active_filters) or '无'}"
                + (f" · 旧写端已补齐{diag['legacy_enriched']}只" if diag.get("legacy_enriched") else "")
                + catcher_stat_txt)
            FusionLadderDialog._set_status(self, stats, f"热榜 当前{n_core+n_trend+n_bottom} / 展示{len(target_seats)}")
            signature = (day, is_replay, hp_state.last_valid_ts, n_core, n_trend, n_bottom, n_reserve,
                         route_text, linkage["signature"], tuple(session_days),
                         repr(options(self)), tuple((st.code, st.last_valid_ts, st.watch_score, st.price,
                             (hp_state.observation_history.get(st.code) or [{}])[-1].get("last_ts"),
                             abs(time.time() - float(st.evidence.get("last_quote_ts") or st.last_valid_ts or 0)) <= 60,
                             abs(time.time() - float((st.evidence.get("selection_evidence") or {}).get("source_ts") or 0)) <= 300,
                             (st.evidence.get("retained_quote") or {}).get("ts"),
                             (st.evidence.get("retained_quote") or {}).get("price"),
                             (st.evidence.get("retained_quote") or {}).get("amount_yuan"),
                             (st.evidence.get("local_turnover") or {}).get("last_ts"),
                             (st.evidence.get("selection_evidence") or {}).get("liquidity_amount_yuan"),
                             (hp_state.observation_history.get(st.code) or [{}])[-1].get("observed_max_drawdown_pct"),
                             tuple((r["trade_date"],r.get("score"),r.get("stage"),r.get("qualified")) for r in hp_state.observation_history.get(st.code, [])),
                             repr((st.evidence.get("selection_evidence") or {}).get("posthoc")),
                             (st.evidence.get("selection_evidence") or {}).get("posthoc_available_ts"))
                             for st in target_seats))
            if signature == getattr(self, "_hp_render_signature", None):
                return
            if not target_seats:
                self._fill_table_hint(self.tbl_hot_pool, f"{source_label}：筛选无在席（当前条件无匹配）；点击“清空筛选”恢复全部。{diagnostic_text}")
                self._hp_render_signature = signature
                return

            with preserve_table(self.tbl_hot_pool):
                self.tbl_hot_pool.setSortingEnabled(False)
                self.tbl_hot_pool.clearSpans()
                self.tbl_hot_pool.setRowCount(len(target_seats))
                self._sync_window_title_stats()

                for row_idx, (st, info) in enumerate(projected):
                    row_res = build_hot_pool_row(st, info)
                    vals, source_tip, history, tracking_reserve, alpha_tip, ladder_tip, posthoc_tip = row_res[:7]
                    tide_tip = row_res[7] if len(row_res) > 7 else ""
                    for col_idx, val in enumerate(vals):
                        item = self.tbl_hot_pool.item(row_idx, col_idx)
                        if item is None:
                            item = FusionSortItem(str(val))
                        else:
                            item.setText(str(val))
                        if hasattr(item, "set_raw_value"):
                            item.set_raw_value(val)
                        item.setToolTip("")
                        item.setData(Qt.ItemDataRole.UserRole + 101, None)
                        item.setForeground(QColor("#c8ced9"))
                        if col_idx in (5, 7, 18, 19, 20, 26, 27) and hasattr(item, "set_raw_value"):
                            raw = {5: info["score"], 7: info["last_price"], 18: info["priority"], 19: info["last_price"], 20: info["observed_ts"], 26: info["delta"], 27: info["changed_ts"]}[col_idx]
                            if col_idx in (20,27) and raw is not None:
                                raw /= 60  # 复用通用排序器的数值范围，保留分钟时间顺序。
                            item.set_raw_value(raw)
                        if col_idx == 14:
                            item.setToolTip(source_tip)
                            item.setData(Qt.ItemDataRole.UserRole + 101, (st, history, info))
                        elif col_idx == 29:
                            listed = info["listing_days"]
                            hit_dates = "、".join(day[5:] for day in listed.get("days", [])) or "无"
                            period = f"最近{listed.get('window_days', 0)}个可用交易日" if listed.get("period_known") else "可用历史行（交易日范围未知）"
                            item.setToolTip(f"{period}内上榜 {listed.get('count') if listed.get('count') is not None else '未知'}日；"
                                f"命中日期：{hit_dates}。日期允许间隔；历史档案不完整时请结合数据状态判断。")
                        elif col_idx == 30:
                            item.setToolTip(alpha_tip)
                        elif col_idx == 31:
                            item.setToolTip(ladder_tip)
                        elif col_idx == 32:
                            item.setToolTip(posthoc_tip)
                        elif col_idx == 33:
                            item.setToolTip(tide_tip)
                        elif col_idx == 34:
                            if "G4" in str(val):
                                item.setForeground(QColor("#ffd700"))
                            elif "G3" in str(val):
                                item.setForeground(QColor("#38bdf8"))
                            elif "G2" in str(val):
                                item.setForeground(QColor("#4ade80"))
                            elif "G0" in str(val):
                                item.setForeground(QColor("#64748b"))
                        elif col_idx == 36:
                            c_col = _change_color(str(val).replace("%", "").replace("+", ""))
                            if c_col is not None:
                                item.setForeground(c_col)
                        elif col_idx == 37:
                            if "主升" in str(val):
                                item.setForeground(QColor("#ffd700"))
                            elif "浮盈" in str(val):
                                item.setForeground(QColor("#ff5c5c"))
                            elif "破位" in str(val):
                                item.setForeground(QColor("#22c55e"))
                        if col_idx == 0:
                            if tracking_reserve:
                                item.setForeground(QColor("#69bfff"))
                            elif st.seat == "CORE_LEADER":
                                item.setForeground(QColor("#ff3344"))
                            elif st.seat == "TREND_WATCH":
                                item.setForeground(QColor("#ffaa00"))
                            elif st.seat == "BOTTOM_WATCH":
                                item.setForeground(QColor("#00e676"))
                            elif st.seat == "EVICTED":
                                item.setForeground(QColor("#888888"))
                        elif col_idx in (8, 9):
                            item.setForeground(QColor("#ff5c5c" if "+" in str(val) else "#00ff88"))
                        if self.tbl_hot_pool.item(row_idx, col_idx) is not item:
                            self.tbl_hot_pool.setItem(row_idx, col_idx, item)

                if hasattr(self, "_apply_search_filter"):
                    self._apply_search_filter(self.tbl_hot_pool)

            self._hp_render_signature = signature
            if not is_replay:
                self._consume_hot_pool_alerts(hp_state, bool(cached[3]), day)
        except Exception:
            logger.exception("[UI] refresh_hot_pool 异常")
            try:
                self.lbl_hp_stats.setText("热榜展示失败")
                self.lbl_status.setText("状态：热榜展示失败")
            except Exception:
                pass

    def _consume_hot_pool_alerts(self, hp_state, used_in_process_ssot, day):
        """主线程投递；失败不确认，后台轮询与当前页签、显示状态无关。"""
        from ats.fusion.hot_pool import translate_reason_to_cn, TRANSITION_CN
        import sys
        if hp_state is None or day != today_str():
            return
        seen = getattr(self, "_seen_hot_pool_alert_keys", None)
        if seen is None or getattr(self, "_seen_hot_pool_day", day) != day:
            seen = self._seen_hot_pool_alert_keys = set()
        self._seen_hot_pool_day = day
        started = getattr(self, "_hot_pool_notification_started_ts", time.time())
        initialized = getattr(self, "_hot_pool_initialized", False)
        for alr in hp_state.alerts_log:
            key = (alr.get("trade_date"), alr.get("code"), alr.get("transition"), alr.get("pulse_id"))
            if key in seen:
                continue
            if alr.get("trade_date") != day:
                continue
            reason = str(alr.get("reason", ""))
            ts = float(alr.get("ts") or 0)
            if ((used_in_process_ssot and alr.get("notification_delivered", True))
                    or alr.get("notification_suppressed") or (not initialized and ts < started)
                    or (alr.get("transition") == "EVICTED" and "capacity_exceeded" in reason)):
                seen.add(key)
                continue
            if ts <= 0 or ts > time.time() + 60:
                continue
            if (os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules) and not getattr(self, "_enable_cross_process_toast", False):
                continue
            # 🔔 梯度热榜信号通知开关：若用户关闭通知，跳过桌面弹窗与语音投递 (关闭期间不把鲜活key强行置为已见，确保重新开启后能敏捷接收)
            if not is_hot_pool_notification_enabled():
                continue
            try:
                from ats.fusion.hot_pool_alerts import claim_hot_pool_ui_alert
                code = str(alr.get("code", "")).strip()
                if not claim_hot_pool_ui_alert(
                    day, code, str(alr.get("transition") or ""),
                    pulse_id=str(alr.get("pulse_id") or ""),
                ):
                    seen.add(key)
                    continue
                from ats.alert_notifier import get_alert_notifier
                notifier = get_alert_notifier()
                if notifier is None:
                    continue
                name = alr.get("name") or name_of(code)
                text = alr.get("alert_reason") or "【梯度热榜】{} {}：{}".format(
                    name, TRANSITION_CN.get(alr.get("transition"), alr.get("transition", "")),
                    translate_reason_to_cn(reason))
                _alr_det = alr.get("detail") if isinstance(alr.get("detail"), dict) else {}
                _hp_tel = {}
                for _tk, _src_keys in (
                    ("price", ("price", "trigger_price")),
                    ("day_pct", ("pct", "percent", "day_pct")),
                    ("vb", ("vb", "vwap_bias", "vwap_bias_pct")),
                    ("vr", ("vr", "vol_ratio")),
                ):
                    for _sk in _src_keys:
                        _rv = _alr_det.get(_sk) if _sk in _alr_det else alr.get(_sk)
                        if _rv not in (None, ""):
                            try:
                                _fv = float(_rv)
                                if _fv == _fv and _fv != 0.0:
                                    _hp_tel[_tk] = round(_fv, 2)
                                    break
                            except (TypeError, ValueError):
                                pass
                if alr.get("transition") == "OPEN_LOW_VWAP_CONFIRMED" or "开盘即最低" in str(text):
                    _hp_tel["ol"] = 1
                result = notifier.notify_special_signal(code=code, name=name, reason=text,
                    score=float(alr.get("watch_score") or 0), is_force=False,
                    source="梯度热榜", alert_only=True,
                    telemetry=_hp_tel or None)
                reject_reason = getattr(notifier, "_last_reject_reason", None)
                if (
                    result is not False
                    or reject_reason in ("throttled", "cooldown", "overflow", "duplicate", "hold_in_pool", "disabled")
                    or str(reject_reason or "").startswith("suppress")
                ):
                    seen.add(key)
            except Exception:
                logger.warning("[UI] 热榜告警投递失败，将重试: %s", key, exc_info=True)
        self._hot_pool_initialized = True

    def _start_hot_pool_poll(self, day=None, force=False, request_id=None,
                             request_generation=None, manual_started=None):
        if getattr(self, "_is_closing", False):
            return
        day = day or today_str()
        log_dir = self.log_dir
        request = dict(day=day, log_dir=log_dir, force=bool(force), request_id=request_id,
                       request_generation=request_generation, manual_started=manual_started)
        current = getattr(self, "_hot_pool_poll_thread", None)
        if current is not None and current.is_alive():
            if request_id is None and not force:
                return  # 自动轮询不排队，不将同一在途读取循环刷入主日志。
            pending = getattr(self, "_hot_pool_poll_pending", None)
            preserve_manual = (pending is not None and pending.get("request_id") is not None
                               and self._hot_pool_request_is_current(pending)
                               and request_id is None)
            if not preserve_manual:
                self._hot_pool_poll_pending = request
            _hot_pool_log(logging.INFO if request_id is not None else logging.DEBUG, "[HotPoolPoll] request=%s day=%s pending merged=%s force=%s",
                        request_id or "auto", day, not preserve_manual, bool(force))
            return
        if current is not None:
            self._finish_hot_pool_poll()
        self._hot_pool_poll_pending = None
        from ats.ui.hot_pool_enrichment import LegacyEnricher
        enricher = getattr(self, "_hp_legacy_enricher", None)
        if enricher is None:
            enricher = self._hp_legacy_enricher = LegacyEnricher()
        cached = getattr(self, "_hot_pool_loaded_snapshot", None)
        result = {}
        def read_snapshot():
            try:
                from ats.fusion.hot_pool import HotPoolState, load_hot_pool_ui_state
                from ats.fusion.shadow import FusionShadow
                shadow = FusionShadow.get_active_instance()
                state = getattr(shadow, "hot_pool", None)
                same_process = state is not None and state.current_trade_date == day
                acquired = same_process and state._state_lock.acquire(timeout=0.2)
                try:
                    old = cached[2] if cached and cached[:2] == (day, log_dir) else None
                    unchanged = (acquired and old is not None and cached[3] and old.last_valid_ts == state.last_valid_ts
                                 and old.history_diagnostics == state.history_diagnostics
                                 and len(old.observation_history) == len(state.observation_history)
                                 and len(old.seats) == len(state.seats) and len(old.candidates) == len(state.candidates))
                    snapshot = old if unchanged else (state.create_ui_snapshot() if (acquired and hasattr(state, "create_ui_snapshot")) else (HotPoolState.from_dict(state.to_dict()) if acquired else load_hot_pool_ui_state(day, log_dir)))
                    same_process = bool(acquired)
                finally:
                    if acquired:
                        state._state_lock.release()
                if not unchanged:
                    snapshot = enricher.enrich(snapshot, time.time())
                if day == today_str() and not FusionLadderDialog._is_trading_window(self):
                    last_ret_ts = float(getattr(self, "_hp_last_retained_ts", 0.0) or 0.0)
                    if not unchanged or bool(request_id and force) or (time.time() - last_ret_ts >= 30.0):
                        from ats.ui.hot_pool_retained import load_retained, overlay
                        snapshot = overlay(snapshot, load_retained(day, time.time(), force=bool(request_id and force)))
                        self._hp_last_retained_ts = time.time()
                result["snapshot"] = (day, log_dir, snapshot, same_process)
                result["source"] = "same_process" if same_process else "snapshot_file"
            except Exception as exc:
                result["error"] = str(exc)
                _hot_pool_log(logging.ERROR, "[HotPoolPoll] request=%s day=%s async read failed",
                              request_id or "auto", day, exc_info=True)
            result["request"] = request
        if not hasattr(self, "_hot_pool_result_timer"):
            self._hot_pool_result_timer = QTimer(self)
            self._hot_pool_result_timer.setInterval(100)
            self._hot_pool_result_timer.timeout.connect(self._finish_hot_pool_poll)
        self._hot_pool_poll_result = result
        self._hot_pool_poll_thread = threading.Thread(target=read_snapshot, name="HotPoolPoll", daemon=True)
        self._hot_pool_poll_thread.start()
        self._hot_pool_result_timer.start()

    def _finish_hot_pool_poll(self):
        thread = getattr(self, "_hot_pool_poll_thread", None)
        if thread is None or thread.is_alive():
            return
        self._hot_pool_result_timer.stop()
        self._hot_pool_poll_thread = None
        if getattr(self, "_is_closing", False):
            return
        result = self._hot_pool_poll_result
        request = result.get("request") or {}
        request_id = request.get("request_id")
        manual_current = request_id is not None and self._hot_pool_request_is_current(request)
        stale_manual = request_id is not None and not manual_current
        if stale_manual:
            _hot_pool_log(logging.INFO, "[HotPoolPoll] request=%s day=%s discarded stale result", request_id, request.get("day"))
        elif "error" in result:
            _hot_pool_log(logging.ERROR, "[HotPoolPoll] request=%s day=%s failed: %s",
                         request_id or "auto", request.get("day", ""), result["error"])
            if manual_current:
                self.lbl_hp_stats.setText(f"手动刷新#{request_id} {request.get('day')} 读取失败")
                self.lbl_status.setText(f"状态：热榜刷新失败 #{request_id}")
        elif "snapshot" in result:
            day, log_dir, state, same_process = result["snapshot"]
            self._hot_pool_loaded_snapshot = (day, log_dir, state, same_process)
            self._consume_hot_pool_alerts(state, same_process, day)
            pending = getattr(self, "_hot_pool_poll_pending", None)
            pending_manual = (pending is not None and pending.get("request_id") is not None
                              and self._hot_pool_request_is_current(pending))
            suppress_auto_render = request_id is None and pending_manual
            if (self.isVisible() and not self.isMinimized() and not getattr(self, "is_hidden_state", False)
                    and self.tabs.currentIndex() == 1 and self.cmb_day.currentText().strip() == day
                    and log_dir == self.log_dir and not suppress_auto_render):
                self.refresh_hot_pool()
            # 🎯 自愈检查：若存在异步暂存的待定位标的，在快照加载并渲染后自动唤醒定位与联动
            pending_loc = getattr(self, "_pending_locate_target", None)
            if pending_loc:
                self._pending_locate_target = None
                p_code, p_reason = pending_loc
                QTimer.singleShot(0, lambda c=p_code, r=p_reason: self.locate_stock_in_table(c, auto_popup=True, reason=r))
            if manual_current:
                if "热榜展示失败" in self.lbl_status.text():
                    self.lbl_hp_stats.setText(f"手动刷新#{request_id} {day} 数据已读取，展示失败")
                    self.lbl_status.setText(f"状态：热榜展示失败 #{request_id}")
                    _hot_pool_log(logging.ERROR, "[HotPoolManual] request=%s day=%s read completed but render failed",
                                 request_id, day)
                    pending = getattr(self, "_hot_pool_poll_pending", None)
                    self._hot_pool_poll_pending = None
                    if pending is not None and (pending.get("request_id") is None
                            or self._hot_pool_request_is_current(pending)):
                        QTimer.singleShot(0, lambda p=pending: self._start_hot_pool_poll(
                            p["day"], force=p["force"], request_id=p["request_id"],
                            request_generation=p["request_generation"], manual_started=p["manual_started"]))
                    return
                metrics = self._hot_pool_manual_metrics(state)
                source = "进程实时状态" if same_process else "快照文件"
                frame_ts = float((state.last_valid_ts if state is not None else 0.0)
                                 or metrics["diagnostics"].get("event_ts") or 0.0)
                age = max(0.0, time.time() - frame_ts) if frame_ts > 0 else None
                frame_key = (day, log_dir)
                previous_frames = getattr(self, "_hot_pool_manual_frame_times", {})
                previous_ts = previous_frames.get(frame_key)
                if frame_ts <= 0:
                    frame_change = "帧时间未知"
                elif previous_ts is None:
                    frame_change = "首次读取"
                elif frame_ts > previous_ts:
                    frame_change = "有新帧"
                elif frame_ts == previous_ts:
                    frame_change = "与上次相同（无新帧）"
                else:
                    frame_change = "帧时间回退"
                if frame_ts > 0:
                    previous_frames[frame_key] = frame_ts
                    self._hot_pool_manual_frame_times = previous_frames
                age_text = f"{age:.0f}s" if age is not None else "未知"
                diag_source = metrics["source"]
                log_dir_text = str(log_dir)
                started = request.get("manual_started") or time.perf_counter()
                elapsed = max(0.0, time.perf_counter() - started)
                summary = (f"手动刷新#{request_id} {day} {source} | {frame_change} @{frame_ts or '未知'} age:{age_text}"
                           f" | 快照报价:{metrics['quotes']}/快照新鲜:{metrics['fresh']} | 候选:{metrics['candidates']}"
                           f" | 主榜:{metrics['main']} | 候补:{metrics['reserve']} | 淘汰:{metrics['evicted']}"
                           f" | 筛选:{metrics['filtered']} | log_dir={log_dir_text}"
                           + (" | 空数据" if metrics["empty"] else ""))
                if state is not None and "quote_count" not in metrics["diagnostics"]:
                    summary = summary.replace("快照报价:0/快照新鲜:0", "快照报价:未知/快照新鲜:未知")
                    summary += " | 行情诊断缺失：请核对行情写入进程是否已更新并重启"
                self.lbl_hp_stats.setText(summary)
                self.lbl_hp_stats.setToolTip(summary + f"\nframe_source={diag_source}\nframe_diagnostics={metrics['diagnostics']}")
                self.lbl_status.setText(f"状态：刷新#{request_id} {day} {frame_change} age:{age_text} | {elapsed:.2f}s")
                FusionLadderDialog._set_status(self, summary)
                _hot_pool_log(logging.INFO, "[HotPoolManual] request=%s day=%s source=%s completed log_dir=%s last_valid_ts=%.3f age_seconds=%s frame_change=%s frame_source=%s elapsed=%.3fs quote_count=%d fresh_snapshot=%d candidates=%d main=%d reserve=%d evicted=%d filtered=%d empty=%s",
                            request_id, day, source, log_dir_text, frame_ts, age_text, frame_change, diag_source,
                            elapsed, metrics["quotes"], metrics["fresh"], metrics["candidates"], metrics["main"],
                            metrics["reserve"], metrics["evicted"], metrics["filtered"], metrics["empty"])
                _hot_pool_log(logging.INFO, "[HotPoolManual] request=%s rejection_counts=%s quote_contract=%s",
                            request_id, metrics["diagnostics"].get("rejection_counts", {}),
                            metrics["diagnostics"].get("quote_contract", {}))
        pending = getattr(self, "_hot_pool_poll_pending", None)
        self._hot_pool_poll_pending = None
        if pending is not None:
            if pending.get("request_id") is not None and not self._hot_pool_request_is_current(pending):
                return
            QTimer.singleShot(0, lambda p=pending: self._start_hot_pool_poll(
                p["day"], force=p["force"], request_id=p["request_id"],
                request_generation=p["request_generation"], manual_started=p["manual_started"]))

    def locate_stock_in_table(self, code: str, auto_popup: bool = True, reason: str = "") -> bool:
        """实现 AlertNotifier 通信协议：在当前对话框中高亮定位指定标的并联动。"""
        if not code or getattr(self, "_is_closing", False):
            return False
        code_str = str(code).strip().zfill(6)

        # 1. 自动切换到 Tab 1 (梯度热榜)
        if hasattr(self, "tabs") and self.tabs.currentIndex() != 1:
            self.tabs.setCurrentIndex(1)

        # 2. 在热榜表格中查找代码 (第 1 列)
        found_row = -1
        tbl = getattr(self, "tbl_hot_pool", None)
        if tbl is not None:
            for r in range(tbl.rowCount()):
                it = tbl.item(r, 1)
                if it and it.text().strip().zfill(6) == code_str:
                    found_row = r
                    break

        # 3. 若当前过滤条件隐藏了该标的 (如被席位、板块脉冲或搜索框隐藏)，自动清除全维度过滤阻碍并重新检索
        if found_row < 0 and tbl is not None:
            need_refresh = False
            # 3.1 席位筛选恢复为全部席位
            if hasattr(self, "cb_hp_seat"):
                cur_seat_filter = self.cb_hp_seat.currentText()
                if "全部席位" not in cur_seat_filter:
                    self.cb_hp_seat.blockSignals(True)
                    idx = self.cb_hp_seat.findText("全部席位 (含淘汰)", Qt.MatchFlag.MatchContains)
                    if idx >= 0:
                        self.cb_hp_seat.setCurrentIndex(idx)
                    else:
                        self.cb_hp_seat.setCurrentText("全部席位 (含淘汰)")
                    self.cb_hp_seat.blockSignals(False)
                    if hasattr(self, "_hp_options") and isinstance(self._hp_options, dict):
                        self._hp_options["seat"] = self.cb_hp_seat.currentIndex()
                    need_refresh = True

            # 3.2 板块脉冲筛选恢复为"全部板块脉冲"
            if hasattr(self, "cb_hp_pulse") and self.cb_hp_pulse.currentIndex() != 0:
                self.cb_hp_pulse.blockSignals(True)
                self.cb_hp_pulse.setCurrentIndex(0)
                self.cb_hp_pulse.blockSignals(False)
                if hasattr(self, "_hp_options") and isinstance(self._hp_options, dict):
                    self._hp_options["pulse"] = None
                need_refresh = True

            # 3.3 清空可能遮蔽标的的快捷信号多选过滤
            clear_quick = getattr(self, "_clear_quick_signals", None)
            if callable(clear_quick) and clear_quick(refresh=False):
                self._hp_page = 0
                save_options = getattr(self, "_save_hot_pool_options", None)
                if callable(save_options):
                    save_options()
                need_refresh = True

            # 3.3 搜索框若不包含该标的，清空搜索关键词
            if hasattr(self, "ed_search") and self.ed_search.text().strip():
                if code_str not in self.ed_search.text().strip():
                    self.ed_search.clear()
                    need_refresh = True

            # 3.4 设定保底强制注入标记，确保即便受到条数限制或严苛过滤也能注入表格
            self._hp_force_target_code = code_str

            # 立即刷新表格
            self.refresh_hot_pool()
            self._hp_force_target_code = None

            # 重新全量扫描行
            for r in range(tbl.rowCount()):
                it = tbl.item(r, 1)
                if it and it.text().strip().zfill(6) == code_str:
                    found_row = r
                    break

        # 4. 定位与高亮并触发联动
        if found_row >= 0 and tbl is not None:
            sm = tbl.selectionModel()
            if sm is not None:
                sm.blockSignals(True)
            tbl.selectRow(found_row)
            if sm is not None:
                sm.blockSignals(False)
            item = tbl.item(found_row, 1)
            if item:
                from PyQt6.QtWidgets import QAbstractItemView
                tbl.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)
            tbl.setFocus()

            # 唤醒并置顶窗口 (强化 Windows 前台保护，杜绝失焦)
            if auto_popup:
                if hasattr(self, "isMinimized") and self.isMinimized():
                    self.showNormal()
                if getattr(self, "is_hidden_state", False):
                    if hasattr(self, "_expand_window"):
                        self._expand_window()
                self.show()
                self.raise_()
                self.activateWindow()
                if sys.platform == "win32":
                    try:
                        import ctypes
                        hwnd = int(self.winId())
                        ctypes.windll.user32.SetForegroundWindow(hwnd)
                    except Exception:
                        pass

            nm = name_of(code_str)
            if reason:
                self.lbl_status.setText(f"🎯 梯度热榜已精准定位: {nm} ({code_str}) - {reason}")
            else:
                self.lbl_status.setText(f"🎯 梯度热榜已精准定位: {nm} ({code_str})")

            # 🔥 核心修复：显式调用全链路股票联动！force=True 放行去重保护
            self._link_main_stock(code_str, nm, force=True)
            return True
        else:
            # 若快照尚在后台读取中，暂存定位请求，待读取渲染完毕后自愈定位
            self._pending_locate_target = (code_str, reason)
            return False

    def refresh_live(self) -> None:
        self._hot_pool_use_replay = False
        # 🛡️ 开盘时段智能对齐：若盘前启动遗留且已到 09:15 开盘时段，手动刷新时自动切入今日
        try:
            if getattr(self, "_pre_market_pending_rollover", False):
                cur_today, is_trade_day, last_trade_day = get_effective_ats_trade_date()
                now_hm = datetime.datetime.now().strftime("%H:%M")
                if is_trade_day and now_hm >= "09:15":
                    curr_day = self.cmb_day.currentText().strip()
                    if curr_day == last_trade_day:
                        idx = self.cmb_day.findText(cur_today)
                        if idx < 0:
                            self.cmb_day.addItem(cur_today)
                            idx = self.cmb_day.findText(cur_today)
                        self.cmb_day.setCurrentIndex(idx)
                        self._pre_market_pending_rollover = False
        except Exception:
            pass
        self._queue_shadow_refresh(0, force=True)

    def _refresh_visible_shadow_tab(self):
        if not getattr(self, "_is_closing", False):
            self._queue_shadow_refresh(self.tabs.currentIndex())

    def _queue_shadow_refresh(self, index: int, force: bool = True) -> None:
        """同进程单任务读取：忙时只保留最后一次请求，Qt 线程仅负责落表。"""
        if index not in (0, 4) or getattr(self, "_shadow_refresh_closed", False) or index != self.tabs.currentIndex():
            return
        day = self.cmb_day.currentText().strip() or today_str()
        page_days = getattr(self, "_shadow_page_days", None)
        if page_days is None:
            page_days = self._shadow_page_days = {}
        if page_days.get(index) != day:
            table = getattr(self, "tbl_live" if index == 0 else "tbl_track", None)
            if table is not None:
                self._fill_table_hint(table, "正在加载 {} 数据…".format(day))
            page_days[index] = day
        task = (index, day, force)
        thread = getattr(self, "_shadow_refresh_thread", None)
        if thread is not None:
            if task[:2] != self._shadow_refresh_task[:2]:
                self._shadow_refresh_pending = task
            else:
                self._shadow_refresh_pending = None
                self._shadow_refresh_force = self._shadow_refresh_force or force
            return
        signature = self._live_source_signature(day)
        if self.chk_focus_only.isChecked() and day == today_str() and self._is_trading_window():
            signature = (signature, int(time.time() // 30))
        context = (_ShadowRefreshContext((getattr(self, "_py_parent", None),
                                          getattr(self, "parent_window", None)))
                   if index == 4 else None)
        result = {}
        submitted_at = time.perf_counter()

        def prepare():
            worker_started = time.perf_counter()
            try:
                result["data"] = (load_live_rows(day, allow_fallback=False) if index == 0 else
                                  FusionLadderDialog._track_entries_from_shadow(context, day))
            except Exception as exc:
                result["error"] = "{}: {}".format(type(exc).__name__, exc)
            finally:
                perf_logger.debug("[FusionPerf] day=%s tab=%s worker_wait_ms=%.1f worker_ms=%.1f",
                             day, index, (worker_started - submitted_at) * 1000,
                             (time.perf_counter() - worker_started) * 1000)

        if not hasattr(self, "_shadow_refresh_timer"):
            self._shadow_refresh_timer = QTimer(self)
            self._shadow_refresh_timer.setInterval(50)
            self._shadow_refresh_timer.timeout.connect(self._finish_shadow_refresh)
        self._shadow_refresh_task = task
        self._shadow_refresh_force = force
        self._shadow_refresh_signature = signature
        self._shadow_refresh_result = result
        self._shadow_refresh_pending = None
        # 只读 daemon 不持有 Qt 对象；关闭窗口无需在主线程等网络或销毁运行中的 QThread。
        thread = threading.Thread(target=prepare, name="FusionShadowRefresh", daemon=True)
        self._shadow_refresh_thread = thread
        try:
            thread.start()
        except RuntimeError:
            self._shadow_refresh_thread = None
            self._tab_signatures.pop(index, None)
            logger.exception("[FusionLadder] 无法启动后台刷新")
            self._set_status("状态：{} 后台刷新无法启动，请重试".format(day))
            return
        self._shadow_refresh_timer.start()

    def _finish_shadow_refresh(self) -> None:
        thread = getattr(self, "_shadow_refresh_thread", None)
        if thread is None or thread.is_alive():
            return
        self._shadow_refresh_timer.stop()
        self._shadow_refresh_thread = None
        index, day, _ = self._shadow_refresh_task
        force = self._shadow_refresh_force
        pending = self._shadow_refresh_pending
        self._shadow_refresh_pending = None
        result, self._shadow_refresh_result = self._shadow_refresh_result, None
        if getattr(self, "_shadow_refresh_closed", False):
            return
        if pending is not None:
            self._queue_shadow_refresh(pending[0], force=pending[2])
            return
        if (index != self.tabs.currentIndex() or
                day != (self.cmb_day.currentText().strip() or today_str())):
            return
        if "error" in result:
            self._tab_signatures.pop(index, None)
            self._shadow_page_days.pop(index, None)
            logger.warning("[FusionLadder] 后台刷新失败 (%s): %s", day, result["error"])
            self._fill_table_hint(self.tbl_live if index == 0 else self.tbl_track,
                                  "{} 数据加载失败，请重试".format(day))
            self._set_status("状态：{} 数据刷新失败｜{}".format(day, result["error"]))
            return
        try:
            if index == 0:
                self._render_live(force=force, rows=result["data"],
                                  source_sig=self._shadow_refresh_signature)
            else:
                table = self.tbl_track
                previous = table.updatesEnabled()
                table.setUpdatesEnabled(False)
                try:
                    self._render_track_from_shadow(day, entries=result["data"])
                finally:
                    table.setUpdatesEnabled(previous)
        except Exception:
            self._tab_signatures.pop(index, None)
            logger.exception("[FusionLadder] 后台结果渲染失败 (%s)", day)
            self._set_status("状态：{} 表格更新失败，请重试".format(day))

    def _live_source_signature(self, day: str) -> tuple:
        """影子文件指纹：路径 + 大小 + 修改时间。用于判断是否需要重绘。"""
        try:
            path, src_day = _resolve_shadow_file(day)
            if not path or not os.path.exists(path):
                return (day, "", 0, 0.0)
            from ats.fusion.shadow_io import file_signature
            return (day, src_day, file_signature(_resolved_day_paths(path, src_day)))
        except Exception:
            return (day, "", 0, 0.0)

    def _record_ui_event_lag(self) -> None:
        now = time.monotonic()
        if not self.isVisible() or self.isMinimized() or getattr(self, "is_hidden_state", False):
            self._ui_probe_expected = now + 0.25
            return
        lag = max(0.0, now - self._ui_probe_expected)
        self._ui_probe_expected += (int(lag / 0.25) + 1) * 0.25
        self._ui_probe_samples.append(lag * 1000)
        if len(self._ui_probe_samples) >= 100:
            values = sorted(self._ui_probe_samples)
            perf_logger.debug("[FusionPerf] ui_event_lag_ms p95=%.1f p99=%.1f max=%.1f samples=%d",
                         values[int((len(values) - 1) * .95)], values[int((len(values) - 1) * .99)],
                         values[-1], len(values))
            self._ui_probe_samples.clear()

    def _refresh_hot_pool_if_visible(self) -> None:
        """后台轻量轮询独立于窗口与页签；只有渲染受可见状态约束。"""
        trading = FusionLadderDialog._is_trading_window(self)
        from ats.fusion.hot_pool_feed import refresh_interval
        interval = max(1, int(refresh_interval(trading) * 1000))
        if not trading:
            try:
                from power_mode_bridge import is_deep_low_power as _pmb_is_low
                if _pmb_is_low():
                    interval = max(interval, 180000)
            except Exception:
                pass
        timer = getattr(self, "_hot_pool_timer", None)
        if timer is not None and timer.interval() != interval:
            timer.setInterval(interval)
        now = time.monotonic()
        if now - getattr(self, "_hot_pool_last_auto_poll", -1e9) < interval / 1000:
            return
        self._hot_pool_last_auto_poll = now
        self._start_hot_pool_poll(today_str())
        selected_day = self.cmb_day.currentText().strip()
        if self.tabs.currentIndex() == 1 and selected_day != today_str() and self.isVisible():
            self.refresh_hot_pool()

    def _auto_refresh_live(self) -> None:
        """定时静默刷新：只有影子文件真的变了才重绘，避免无谓重建表格。"""
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms, is_deep_low_power as _pmb_is_low
            desired_live = int(_pmb_ms(30000, 60000, 180000))
            if hasattr(self, "_live_timer") and self._live_timer.interval() != desired_live:
                self._live_timer.setInterval(desired_live)
            if _pmb_is_low() and getattr(self, "_live_sig", None) is not None:
                return
        except Exception:
            pass
        if (getattr(self, "_is_closing", False) or not self.isVisible() or self.isMinimized()
                or getattr(self, "is_hidden_state", False)):
            return
        idx = self.tabs.currentIndex()
        # The hot-pool timer already renders on poll completion (also when quotes age).
        if idx not in (0, 4):
            return
        if self._worker is not None and self._worker.isRunning():
            return
        day = self.cmb_day.currentText().strip() or today_str()
        sig = self._live_source_signature(day)
        if self.chk_focus_only.isChecked() and day == today_str() and self._is_trading_window():
            sig = (sig, int(time.time() // 30))
        tab_sig_map = getattr(self, "_tab_signatures", None)
        if tab_sig_map is None:
            tab_sig_map = self._tab_signatures = {}
        last_sig = tab_sig_map.get(idx)
        if sig == last_sig:
            if idx == 0:
                self._maybe_ensure_data()
                if getattr(self, "_loaded_live_day", None) == day:
                    self._render_live(force=False, rows=self._loaded_live_rows, source_sig=sig)
            return
        tab_sig_map[idx] = sig
        self._queue_shadow_refresh(idx, force=False)

    # ------------------------------------------------------------------
    # 初始化扫描（永远执行一次；非交易时段豁免；永不白板）
    # ------------------------------------------------------------------
    def _is_trading_window(self) -> bool:
        """交易时段判定：工作日 09:15~15:05（非交易时段豁免自动扫描）。"""
        try:
            now = datetime.datetime.now()
            if now.weekday() >= 5:
                return False
            hm = now.strftime("%H:%M")
            if not ("09:15" <= hm <= "15:05"):
                return False
            try:
                from ats.tdx_realtime_fetcher import TDXGlobalCachePool

                today = now.strftime("%Y-%m-%d")
                return bool(TDXGlobalCachePool.is_trading_day(today))
            except Exception:
                return True
        except Exception:
            return False

    def _trigger_host_scan(self) -> bool:
        """请宿主（TK 主控 / ATS 主窗）跑一轮实时逻辑扫描，产出影子记录。"""
        targets = []
        parent = getattr(self, "_py_parent", None)
        if parent is not None:
            targets.append(parent)
            for attr in ("master", "app", "_tk_app", "_root_window"):
                obj = getattr(parent, attr, None)
                if obj is not None:
                    targets.append(obj)
        if not targets:
            # TK 入口打开窗口时 parent 传 None，这里仅在运行时内存已存在主控时回落到全局实例（杜绝静态 import 导致打包污染）
            try:
                import sys

                _tk = sys.modules.get("instock_MonitorTK")
                if _tk is not None:
                    app_inst = getattr(_tk, "_global_app_instance", None)
                    if app_inst is not None:
                        targets.append(app_inst)
            except Exception:
                pass
        for obj in targets:
            fn = getattr(obj, "_run_live_strategy_process", None)
            if not callable(fn):
                continue
            try:
                schedule = getattr(obj, "_schedule_after", None)
                if callable(schedule):
                    schedule(0, lambda f=fn: f(manual_scan=True))
                else:
                    fn(manual_scan=True)
                logger.info("[FusionLadder] 已请求宿主执行一轮实时逻辑扫描（初始化）")
                return True
            except Exception as exc:
                logger.debug("[FusionLadder] 触发宿主扫描失败: %s", exc)
        return False

    def _startup_init_scan(self) -> None:
        """窗口打开后的初始化：先渲染已有数据，再确保交易时段内至少跑过一轮扫描。"""
        if getattr(self, "_is_closing", False):
            return
        try:
            self.refresh_live()
        except Exception as exc:
            logger.debug("[FusionLadder] 首次渲染异常: %s", exc)
        try:
            if not self._is_trading_window():
                logger.info("[FusionLadder] 非交易时段，跳过初始化扫描（豁免）")
                return
            self._init_scan_started = True
            self._maybe_ensure_data()
        except Exception as exc:
            logger.warning("[FusionLadder] 初始化扫描异常: %s", exc)

    def _maybe_ensure_data(self) -> None:
        """交易时段内：当日无数据或数据断流超过 180s 时，自动拉起一次初始化扫描（5 分钟限频）。"""
        if not self._is_trading_window():
            return
        if self._worker is not None and self._worker.isRunning():
            return
        now = time.time()
        if (now - float(getattr(self, "_last_init_scan_t", 0.0) or 0.0)) < 300:
            return
        day = self.cmb_day.currentText().strip() or today_str()
        # 优先使用已缓存的最新记录时间戳，避免每 2 秒无变化时仍在 UI 线程重读文件
        cached_day = getattr(self, "_latest_live_day", "")
        cached_ts = float(getattr(self, "_latest_live_ts", 0.0) or 0.0)
        if cached_day == day and cached_ts > 0 and (now - cached_ts) <= 180:
            return
        # 数据读取由后台刷新负责，空表/断流巡检不再在 UI 线程重复读盘。
        if getattr(self, "_loaded_live_day", None) != day:
            self._queue_shadow_refresh(0, force=False)
            return
        rows = self._loaded_live_rows
        has_data = bool(rows)
        if has_data:
            try:
                latest = max(float(r.get("ts") or 0.0) for r in rows)
            except Exception:
                latest = 0.0
            self._latest_live_day = day
            self._latest_live_ts = latest
            if latest > 0 and (now - latest) <= 180:
                return
        self._last_init_scan_t = now
        if self._trigger_host_scan():
            self._set_status("状态：{} 已请求主程序执行一轮逻辑扫描，等待影子数据…".format(day))
            self.lbl_status.setStyleSheet("color:#ffd75e; font-weight:bold;")
            return
        # 宿主没有扫描入口时不自动跑全市场回放：回放要加载全量分钟缓存，
        # 与实时扫描抢 CPU，且线程长跑难以在退出时收敛。这里给出明确指引，仍不白板。
        self._set_status(
            "状态：{} 未找到实盘扫描入口｜请确认主程序运行；回放不会生成实盘观测".format(day)
        )
        self.lbl_status.setStyleSheet("color:#ffa64d; font-weight:bold;")

    def _on_focus_toggled(self, _checked) -> None:
        self._live_sig = None
        self._queue_shadow_refresh(0)
        result = getattr(self, "_result", None)
        if result is not None:
            self._on_replay_done(result)

    @staticmethod
    def _mark_focus_row(table, row, identity_columns):
        """所有列参与重点置顶，代码和名称使用红色提示。"""
        for column in range(table.columnCount()):
            item = table.item(row, column)
            if item is None:
                continue
            if hasattr(item, "set_pin_status"):
                if not item.is_pinned:
                    item.set_pin_status(True)
            if item.background().color() != QColor("#4b2026"):
                item.setBackground(QColor("#4b2026"))
            if column in identity_columns:
                if item.foreground().color() != QColor("#ff6868"):
                    item.setForeground(QColor("#ff6868"))
                font = item.font()
                if not font.bold():
                    font.setBold(True)
                    item.setFont(font)

    @staticmethod
    def _update_live_cell(table, row, column, replacement):
        """Retain an existing item and copy all display and sorting state."""
        item = table.item(row, column)
        if item is None or type(item) is not type(replacement):
            table.setItem(row, column, replacement)
            return
        if item.text() != replacement.text():
            item.setText(replacement.text())
        if getattr(item, '_raw_value', None) != getattr(replacement, '_raw_value', None):
            item.set_raw_value(getattr(replacement, '_raw_value', None))
        for getter, setter in (('foreground', 'setForeground'), ('background', 'setBackground'),
                               ('font', 'setFont'), ('toolTip', 'setToolTip'),
                               ('textAlignment', 'setTextAlignment'), ('flags', 'setFlags')):
            value = getattr(replacement, getter)()
            if getattr(item, getter)() != value:
                getattr(item, setter)(value)
        role = Qt.ItemDataRole.UserRole + 100
        if item.data(role) != replacement.data(role):
            item.setData(role, replacement.data(role))
        if hasattr(item, 'focus_rank'):
            item.focus_rank = replacement.focus_rank
        item.set_pin_status(replacement.is_pinned, replacement.pin_rank)

    @staticmethod
    def _rows_fingerprint(rows: Sequence[Dict[str, Any]]) -> int:
        """包含完整记录，避免名称、覆盖率或证据变化被旧指纹遗漏。"""
        return hash(tuple(repr(row) for row in rows))

    @staticmethod
    def _live_sort_fingerprint(row, code, name, custom_values, column):
        fusion = row.get("fusion") or {}
        axes = fusion.get("axes") or {}
        entry = fusion.get("entry") or {}
        stop = fusion.get("stop") or {}
        coverage = row.get("coverage")
        if coverage is None:
            coverage = fusion.get("coverage")
        values = (fusion.get("tier"), code, name, row.get("price"), row.get("pct"),
                  fusion.get("rar"), axes.get("position"), axes.get("support"),
                  axes.get("intent"), axes.get("regime"), fusion.get("size_pct"),
                  (entry.get("price_lo"), entry.get("price_hi")), stop.get("price"),
                  fusion.get("age_min"), fusion.get("sources"), row.get("ts"),
                  _row_is_hit(row), coverage)
        if column < 0:
            return None
        value = values[column] if column < len(values) else (
            custom_values[column - len(values)] if column - len(values) < len(custom_values) else None)
        return repr((row.get("focus_rank"), value))

    @staticmethod
    def _price_order_stays_fixed(table, rows, codes):
        """Only skip sorting when old, intermediate and new prices cannot cross."""
        if not table.isSortingEnabled() or len(rows) != table.rowCount():
            return False
        by_code = dict(zip(codes, rows))
        if len(by_code) != len(rows) or any(row.get("focus_rank") for row in rows):
            return False
        descending = table.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        previous = None
        for index in range(table.rowCount()):
            code_item = table.item(index, 1)
            item = table.item(index, 3)
            if code_item is None or item is None or getattr(item, "is_pinned", False):
                return False
            code = code_item.text().strip().split(".")[0].zfill(6)
            row = by_code.get(code)
            if row is None:
                return False
            raw = row.get("price")
            old = item._get_sort_val() if hasattr(item, "_get_sort_val") else None
            if not isinstance(raw, (int, float)) or not isinstance(old, (int, float)):
                return False
            if not (0 < raw < 99999900 and 0 < old < 99999900 and np.isfinite(raw) and np.isfinite(old)):
                return False
            # setText reparses the rounded display before set_raw_value restores raw precision.
            rounded = float("{:.2f}".format(raw))
            bounds = (min(float(old), float(raw), rounded), max(float(old), float(raw), rounded))
            if previous is not None:
                if descending and previous[0] <= bounds[1]:
                    return False
                if not descending and previous[1] >= bounds[0]:
                    return False
            previous = bounds
        return True

    def _live_render_context(self):
        return (self.cmb_day.currentText().strip() or today_str(),
                self.chk_focus_only.isChecked(),
                bool(getattr(self, "chk_hit_only", None) and self.chk_hit_only.isChecked()),
                bool(getattr(self, "chk_structure_only", None) and self.chk_structure_only.isChecked()),
                tuple(getattr(self, "extra_cols", ())),
                getattr(self, "show_custom_cols", False), getattr(self, "is_narrow_mode", False))

    def _render_live(self, force: bool = True, rows=None, source_sig=None) -> None:
        """包一层重绘开关：整表重建期间关闭重绘，避免 3 万个单元格逐个触发刷新。"""
        context = self._live_render_context()
        if getattr(self, "_live_render_dispatch_scheduled", False):
            self._live_render_pending = (force, rows, source_sig)
            return
        if getattr(self, "_live_render_active", False):
            if context == getattr(self, "_live_active_context", None):
                self._live_render_pending = (force, rows, source_sig)
                return
            self._live_render_generation += 1
            self._live_render_active = False
            self._live_render_pending = None
        tbl = getattr(self, "tbl_live", None)
        if tbl is None:
            return self._render_live_inner(force=force, rows=rows, source_sig=source_sig)
        previous = tbl.updatesEnabled()
        tbl.setUpdatesEnabled(False)
        try:
            self._render_live_inner(force=force, rows=rows, source_sig=source_sig)
        finally:
            if previous:
                tbl.setUpdatesEnabled(True)

    def _schedule_live_render_slice(self, callback) -> None:
        timer = getattr(self, "_live_slice_timer", None)
        if timer is None:
            timer = self._live_slice_timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._run_live_render_slice)
        self._live_slice_callback = callback
        timer.start(0)

    def _run_live_render_slice(self):
        callback, self._live_slice_callback = self._live_slice_callback, None
        if callback is not None and not getattr(self, "_is_closing", False):
            callback()

    def _render_live_inner(self, force: bool = True, rows=None, source_sig=None) -> None:
        render_started = time.perf_counter()
        day = self.cmb_day.currentText().strip() or today_str()
        sig = source_sig if source_sig is not None else self._live_source_signature(day)
        if source_sig is None and self.chk_focus_only.isChecked() and day == today_str() and self._is_trading_window():
            sig = (sig, int(time.time() // 30))
        if rows is None:
            rows = load_live_rows(day, allow_fallback=False)
        self._loaded_live_day, self._loaded_live_rows = day, rows
        tbl = self.tbl_live
        total_rows = len(rows)
        if self.chk_focus_only.isChecked():
            from ats.fusion.focus import select_focus
            asof_ts = time.time() if day == today_str() and self._is_trading_window() else max([float(r.get("ts") or 0) for r in rows] or [0])
            focus_ranks = {r["code"]: r["focus_rank"] for r in select_focus(rows, asof_ts)}
            rows = [dict(r, focus_rank=focus_ranks.get(r.get("code"), 0)) for r in rows]
        hit_only = bool(getattr(self, "chk_hit_only", None) is not None and self.chk_hit_only.isChecked())
        structure_only = bool(getattr(self, "chk_structure_only", None) is not None and self.chk_structure_only.isChecked())

        self._live_render_generation = getattr(self, "_live_render_generation", 0) + 1
        if structure_only and rows:
            rows = [r for r in rows if r.get("focus_rank") or _row_is_structure_opportunity(r)]
            if not rows:
                self._live_row_fingerprints = {}
                tbl.setSortingEnabled(False)
                tbl.setRowCount(0)
                tbl.insertRow(0)
                it = self._num_item("当前无符合10日VWAP结构预判的黄金机会——取消勾选 [🎯 只看结构机会] 可查看全池标的", "no_struct")
                it.setForeground(QColor("#ffd24d"))
                tbl.setItem(0, 0, it)
                for c in range(1, tbl.columnCount()):
                    tbl.setItem(0, c, self._num_item("", 0))
                tbl.setSpan(0, 0, 1, max(1, tbl.columnCount()))
                self._set_status(
                    "状态：{} 全池 {} 条｜🎯 结构机会 0｜等待尾盘站稳10V/3V及次日验证点火标的（取消勾选可看全池）".format(day, total_rows)
                )
                self.lbl_status.setStyleSheet("color:#ffd24d; font-weight:bold;")
                tbl.setSortingEnabled(True)
                return

        if hit_only and rows:
            rows = [r for r in rows if r.get("focus_rank") or _row_is_hit(r) or {"逆势收复启动", "逆势收复持稳"} & set(r.get("patterns") or [])]
            if not rows:
                self._live_row_fingerprints = {}
                tbl.setSortingEnabled(False)
                tbl.setRowCount(0)
                tbl.insertRow(0)
                it = self._num_item("当前无命中（L2 及以上）——取消勾选 [只看命中] 可查看全池 L0/L1 梯度", "no_hit")
                it.setForeground(QColor("#ffa64d"))
                tbl.setItem(0, 0, it)
                for c in range(1, tbl.columnCount()):
                    tbl.setItem(0, c, self._num_item("", 0))
                tbl.setSpan(0, 0, 1, max(1, tbl.columnCount()))
                self._set_status(
                    "状态：{} 全池 {} 条｜命中 0｜等待 L2+ 信号（取消勾选可看全池）".format(day, total_rows)
                )
                self.lbl_status.setStyleSheet("color:#ffa64d; font-weight:bold;")
                tbl.setSortingEnabled(True)
                return

        # 保留滚动位置与当前选中代码，避免定时刷新把用户视线拽走
        scroll = tbl.verticalScrollBar().value()
        had_focus = tbl.hasFocus()
        selected_code = ""
        try:
            cur = tbl.currentRow()
            if cur >= 0:
                selected_code = self._get_row_code_name(tbl, cur)[0]
        except Exception:
            selected_code = ""

        self._live_render_generation = getattr(self, "_live_render_generation", 0) + 1
        generation = self._live_render_generation
        self._live_sig = sig
        if not rows:
            self._live_row_fingerprints = {}
            tbl.setSortingEnabled(False)
            tbl.setRowCount(0)
            tbl.clearSpans()
            # 永不白板：放一行占位说明，并按交易时段自动拉起初始化
            tbl.insertRow(0)
            hint = ("正在初始化扫描…（交易时段会自动拉起一轮逻辑扫描，无需手动操作）"
                    if self._is_trading_window() else
                    "实盘通道：{} 无有效观测记录；回放结果独立保存，不能补成实盘答案".format(day))
            it = self._num_item(hint, hint)
            it.setForeground(QColor("#ffa64d"))
            tbl.setItem(0, 0, it)
            for c in range(1, tbl.columnCount()):
                tbl.setItem(0, c, self._num_item("", 0))
            tbl.setSpan(0, 0, 1, max(1, tbl.columnCount()))
            self._set_status("状态：{} 暂无影子记录｜{}".format(day, "初始化中" if self._is_trading_window() else "非交易时段"))
            self.lbl_status.setStyleSheet("color:#ffa64d; font-weight:bold;")
            tbl.setSortingEnabled(False)
            self._maybe_ensure_data()
            return

        source_day = str(rows[0].get("_source_day") or day)
        # 写盘进程版本自检：旧版本写的记录没有 price/pct/coverage，
        # 界面必须直接说明"是 exe 旧"而不是让用户以为数据没更新。
        try:
            schema_ver = int(rows[0].get("schema") or 0)
        except Exception:
            schema_ver = 0
        schema_note = "" if schema_ver >= 2 else "｜⚠ 记录由旧版 exe 写入（无现价/涨幅/覆盖），请更新 exe"
        writer_note = ""
        try:
            _wexe = str(rows[0].get("writer_exe") or "")
            _wpid = rows[0].get("writer_pid")
            if _wexe:
                writer_note = "｜写:{}".format(_wexe if not _wpid else "{}#{}".format(_wexe, _wpid))
        except Exception:
            writer_note = ""

        tier_count = {4: 0, 3: 0, 2: 0, 1: 0, 0: 0}
        coverage_sum = 0.0
        coverage_n = 0
        latest_ts = 0.0
        hit_count = 0
        df_strat = self._resolve_ats_strategy_df()
        custom_lookup = self._custom_code_lookup(df_strat) if getattr(self, "extra_cols", None) else None
        codes = [str(r.get("code", "")).split(".")[0].zfill(6) for r in rows]
        names = [self._resolve_name(code, r) for code, r in zip(codes, rows)]
        custom_values = [[self._extract_stock_custom_val(df_strat, code, ec, custom_lookup)
                          for ec in getattr(self, "extra_cols", ())] for code in codes]
        context = (day, tuple(getattr(self, "extra_cols", ())), tbl.columnCount(),
                   getattr(self, "show_custom_cols", False), getattr(self, "is_narrow_mode", False),
                   getattr(self, "_display_config_revision", 0))
        cache = getattr(self, "_live_row_fingerprints", {}) if context == getattr(self, "_live_row_context", None) else {}
        previous_context = getattr(self, "_live_row_context", None)
        unique = (len(set(codes)) == len(codes) and
                  (previous_context is None or previous_context[0] == day))
        existing = {}
        if unique:
            for row_index in range(tbl.rowCount()):
                item = tbl.item(row_index, 1)
                code = item.text().strip().split(".")[0].zfill(6) if item else ""
                if not code or code in existing:
                    unique = False
                    break
                existing[code] = row_index
        signatures = [repr((r, name, values, context)) for r, name, values in zip(rows, names, custom_values)]
        changed = (not unique or set(existing) != set(codes) or
                   any(cache.get(code) != fp for code, fp in zip(codes, signatures)))
        sort_column = tbl.horizontalHeader().sortIndicatorSection()
        sort_cache = getattr(self, "_live_sort_fingerprints", {}) if context == getattr(self, "_live_row_context", None) else {}
        sort_signatures = [self._live_sort_fingerprint(r, code, name, values, sort_column)
                           for r, code, name, values in zip(rows, codes, names, custom_values)]
        sort_changed = (not unique or set(existing) != set(codes) or
                        getattr(self, "_live_sort_column", None) != sort_column or
                        any(sort_cache.get(code) != fp for code, fp in zip(codes, sort_signatures)) or
                        any(r.get("focus_rank") and cache.get(code) != fp
                            for r, code, fp in zip(rows, codes, signatures)))
        if (sort_changed and unique and sort_column == 3 and set(existing) == set(codes)
                and getattr(self, "_live_sort_column", None) == sort_column
                and self._price_order_stays_fixed(tbl, rows, codes)):
            sort_changed = False
        code_set = set(codes)
        self._live_row_context = context
        self._live_row_fingerprints = cache

        def render_rows():
            nonlocal coverage_sum, coverage_n, latest_ts, hit_count, existing, cache, sort_cache
            if changed:
                if sort_changed:
                    tbl.setSortingEnabled(False)
                tbl.clearSpans()
                if not unique:
                    tbl.setRowCount(0)
                    cache = {}
                    sort_cache = {}
                    self._live_row_fingerprints = cache
                    existing = {}
                    yield
                else:
                    for code, row_index in sorted(existing.items(), key=lambda pair: pair[1], reverse=True):
                        if code not in code_set:
                            tbl.removeRow(row_index)
                            cache.pop(code, None)
                            sort_cache.pop(code, None)
                            yield
                    existing = {}
                    for row_index in range(tbl.rowCount()):
                        item = tbl.item(row_index, 1)
                        if item:
                            existing[item.text().strip().split(".")[0].zfill(6)] = row_index
            for input_index, r in enumerate(rows):
                code_key = codes[input_index]
                if not unique or code_key not in existing:
                    i = tbl.rowCount()
                    tbl.insertRow(i)
                    if unique:
                        existing[code_key] = i
                else:
                    i = existing[code_key]
                fusion = r.get("fusion") or {}
                tier = int(fusion.get("tier") or 0)
                tier_count[tier] = tier_count.get(tier, 0) + 1
                axes = fusion.get("axes") or {}
                entry = fusion.get("entry") or {}
                stop = fusion.get("stop") or {}
                band = ""
                if entry.get("price_lo") and entry.get("price_hi"):
                    band = "{:.2f}~{:.2f}".format(float(entry["price_lo"]), float(entry["price_hi"]))

                code = codes[input_index]
                name = names[input_index]

                # 现价/涨幅必须来自真实落盘行情；缺失就显示 "--"，绝不伪造成 0.00%
                raw_price = r.get("price")
                raw_pct = r.get("pct")
                price = float(raw_price) if isinstance(raw_price, (int, float)) else 0.0
                pct = float(raw_pct) if isinstance(raw_pct, (int, float)) else None
                price_txt = "{:.2f}".format(price) if price > 0 else "--"
                pct_txt = "{:+.2f}%".format(pct) if pct is not None else "--"

                ts = float(r.get("ts") or 0.0)
                latest_ts = max(latest_ts, ts)
                time_txt = datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts > 0 else "--"

                cov = r.get("coverage")
                if cov is None:
                    cov = fusion.get("coverage")
                cov_val = float(cov) if isinstance(cov, (int, float)) else 0.0
                if isinstance(cov, (int, float)):
                    coverage_sum += cov_val
                    coverage_n += 1

                legacy_action = str((r.get("legacy") or {}).get("action") or "")
                hit = _row_is_hit(r)
                if hit:
                    hit_count += 1

                if unique and cache.get(code) == signatures[input_index]:
                    sort_cache[code] = sort_signatures[input_index]
                    yield
                    continue

                pct_color = QColor("#c8c8d0") if pct is None else (QColor("#ff5c5c") if pct >= 0 else QColor("#00ff88"))

                # 各列严格接入 NumericTableWidgetItem 保证高精度数值排序
                # 表头: [级别, 代码, 名称, 现价, 涨幅%, RAR, 位, 接, 意, 环, 仓位%, 进场, 止损, 先手min, 来源, 更新时间, 命中, 覆盖%]
                self._update_live_cell(tbl, i, 0, self._num_item(f"L{tier}", tier, _TIER_COLORS.get(tier), bold=True))
                for col, text in ((1, code), (2, name)):
                    item = FusionSortFocusItem(text, r.get("focus_rank"))
                    if r.get("focus_rank"):
                        item.setForeground(QColor("#ff6868"))
                        item.setBackground(QColor("#4b2026"))
                        font = item.font()
                        font.setBold(True)
                        item.setFont(font)
                        item.setToolTip("当前逆势重点 #{}；承接站稳优先、低追高距离优先。\n观察不等于可执行；否决：{}".format(r["focus_rank"], fusion.get("veto_reason") or "无"))
                    self._update_live_cell(tbl, i, col, item)
                self._update_live_cell(tbl, i, 3, self._num_item(price_txt, price))
                pct_item = self._num_item(pct_txt, pct if pct is not None else 0.0, color=pct_color, bold=True)
                pct_source = r.get("pct_source")
                if pct_source == "price_prev_close":
                    pct_item.setToolTip("按该记录的现价和昨收计算；原始上报涨幅：{}".format(r.get("reported_pct")))
                elif pct_source == "reported":
                    pct_item.setToolTip("缺少同源昨收，显示上报值，尚未校验。")
                else:
                    pct_item.setToolTip("旧记录或缺少可信涨幅，不能确认口径。")
                self._update_live_cell(tbl, i, 4, pct_item)
                self._update_live_cell(tbl, i, 5, self._num_item(fusion.get("rar", 0), float(fusion.get("rar", 0) or 0)))
                self._update_live_cell(tbl, i, 6, self._num_item(axes.get("position", 0), float(axes.get("position", 0) or 0)))
                self._update_live_cell(tbl, i, 7, self._num_item(axes.get("support", 0), float(axes.get("support", 0) or 0)))
                self._update_live_cell(tbl, i, 8, self._num_item(axes.get("intent", 0), float(axes.get("intent", 0) or 0)))
                self._update_live_cell(tbl, i, 9, self._num_item(axes.get("regime", 0), float(axes.get("regime", 0) or 0)))
                self._update_live_cell(tbl, i, 10, self._num_item(f"{fusion.get('size_pct', 0)}%", float(fusion.get("size_pct", 0) or 0)))
                self._update_live_cell(tbl, i, 11, self._num_item(band, band))
                self._update_live_cell(tbl, i, 12, self._num_item(stop.get("price", "-"), float(stop.get("price") or 0) if stop.get("price") not in ("-", None) else 0.0))
                self._update_live_cell(tbl, i, 13, self._num_item(fusion.get("age_min", 0), float(fusion.get("age_min", 0) or 0)))
                sources = ",".join(fusion.get("sources") or [])
                pats = r.get("patterns") or []
                observing = "逆势收复启动" in pats or "逆势收复持稳" in pats
                source_item = self._num_item(("重点{} · ".format(r["focus_rank"]) if r.get("focus_rank") else "") + (("逆势收复持稳" if "逆势收复持稳" in pats else "逆势收复观察") if observing else sources), sources)
                launch = r.get("launch_signal") or {}
                if launch.get("type") in ("A", "B"):
                    state_cn = "人工确认许可" if launch.get("permission") == "MANUAL_CONFIRM" else "结构观察"
                    if launch.get("reentry_permission") == "MANUAL_CONFIRM":
                        state_cn = "重新介入·人工确认（持仓未核实）"
                    source_item.setText("{}型·{} {}".format(launch["type"], state_cn, sources))
                    source_item.setToolTip("{} | {}\n{}".format(launch.get("label", ""), state_cn, launch.get("reason", "")))
                first_ts = r.get("counter_reclaim_first_ts")
                if observing and first_ts:
                    source_item.setToolTip("首次发现：{}；仅为观察信号，梯度及否决原因以本行为准".format(
                        datetime.datetime.fromtimestamp(float(first_ts)).strftime("%H:%M:%S")))
                # Qt 单元格只保存回读位置，不复制整条记录或证据。
                cold_value = ((r["_raw_ref"], r.get("_raw_digest"))
                              if r.get("_has_observation_evidence") and r.get("_raw_ref")
                              else r.get("observation_evidence"))
                if cold_value is not None:
                    source_item.setData(Qt.ItemDataRole.UserRole + 100, cold_value)
                source_item.setToolTip(source_item.toolTip() or "观察证据：旧记录未保存，不能回填推断")
                self._update_live_cell(tbl, i, 14, source_item)
                self._update_live_cell(tbl, i, 15, self._num_item(time_txt, ts))
                self._update_live_cell(tbl, i, 16, self._num_item("✅" if hit else "", 1 if hit else 0,
                                                 color=QColor("#ffd24d") if hit else None, bold=hit))
                self._update_live_cell(tbl, i, 17, self._num_item(f"{cov_val * 100:.0f}%", cov_val,
                                                  color=QColor("#8fd18f") if cov_val >= 0.8 else QColor("#ffa64d")))

                # 动态自定义列 (ats_col)
                if getattr(self, "extra_cols", None):
                    for idx_ec, ec in enumerate(self.extra_cols):
                        val_txt, val_raw = custom_values[input_index][idx_ec]
                        self._update_live_cell(tbl, i, 18 + idx_ec, self._num_item(val_txt, val_raw))
                if r.get("focus_rank"):
                    self._mark_focus_row(tbl, i, (1, 2))
                if unique:
                    cache[code] = signatures[input_index]
                    sort_cache[code] = sort_signatures[input_index]
                yield

            self._live_sort_fingerprints = sort_cache
            self._live_sort_column = sort_column
            if sort_changed or not tbl.isSortingEnabled():
                sort_started = time.perf_counter()
                tbl.setSortingEnabled(True)
                sort_ms[0] = (time.perf_counter() - sort_started) * 1000

            if selected_code:
                try:
                    for r_i in range(tbl.rowCount()):
                        if self._get_row_code_name(tbl, r_i)[0] == selected_code:
                            tbl.selectRow(r_i)
                            break
                except Exception:
                    pass
            try:
                tbl.verticalScrollBar().setValue(scroll)
            except Exception:
                pass
            if had_focus:
                # 重建后把焦点还给表格，否则方向键会落到别的控件上，联动就"失灵"了
                try:
                    tbl.setFocus(Qt.FocusReason.OtherFocusReason)
                except Exception:
                    pass

            cov_avg = (coverage_sum / coverage_n) if coverage_n else 0.0
            if source_day == day and latest_ts > 0:
                self._latest_live_day = day
                self._latest_live_ts = latest_ts
            now_txt = datetime.datetime.now().strftime("%H:%M:%S")
            stale = ""
            if latest_ts > 0:
                age_s = time.time() - latest_ts
                if age_s > 60:
                    stale = "｜⚠ 最新记录已 {}s 未更新".format(int(age_s))
            day_note = ""
            if source_day and source_day != day:
                day_note = "｜⚠ 今日暂无记录，展示 {} 数据".format(source_day)
            focus_evidence_missing = False
            if self.chk_focus_only.isChecked():
                count_txt = "重点 {} / 上限10｜展示{} / 原始{}条".format(sum(bool(r.get("focus_rank")) for r in rows), len(rows), total_rows)
                if rows and not any(r.get("reclaim_detail") for r in rows):
                    focus_evidence_missing = True
                    count_txt += "｜⚠ 来源记录缺少重点所需证据"
            elif structure_only:
                count_txt = "🎯 结构机会 {} / 共 {} 条 (已过滤脉冲杂音)".format(len(rows), total_rows)
            elif hit_only:
                count_txt = "命中 {} / 共 {} 条".format(len(rows), total_rows)
            else:
                count_txt = "影子 {} 条".format(len(rows))
            warn = bool(stale or day_note or schema_note or focus_evidence_missing)
            brief = "状态：{} {}{}".format(
                day,
                "重点{}/10".format(sum(bool(r.get("focus_rank")) for r in rows)) if self.chk_focus_only.isChecked()
                else "{}条".format(len(rows)),
                " ⚠" if warn else "",
            )
            self._set_status(
                "状态：{} {}｜L4 {} / L3 {} / L2 {} / L1 {} / L0 {}｜命中 {}｜覆盖 {:.0f}%｜刷新 {}{}{}{}{}".format(
                    day, count_txt, tier_count[4], tier_count[3], tier_count[2], tier_count[1], tier_count[0],
                    hit_count, cov_avg * 100, now_txt, stale, day_note, schema_note, writer_note,
                ), summary=brief
            )
            self.lbl_status.setStyleSheet("color:#ffa64d; font-weight:bold;" if warn else "color:#8fd18f; font-weight:bold;")
            self._apply_search_filter(tbl)

        iterator = render_rows()
        prepared_at = time.perf_counter()
        render_cpu = [0.0]
        sort_ms = [0.0]
        self._live_render_active = True
        self._live_active_context = self._live_render_context()

        def render_slice():
            if generation != getattr(self, "_live_render_generation", 0):
                return
            if self._live_active_context != self._live_render_context():
                self._live_render_active = False
                self._live_render_pending = None
                tbl.setSortingEnabled(True)
                return
            if not self.isVisible() or self.isMinimized() or getattr(self, "is_hidden_state", False):
                self._live_render_active = False
                self._live_render_pending = None
                self._live_render_suspended = True
                return
            deadline = time.perf_counter() + 0.010
            slice_started = time.perf_counter()
            previous = tbl.updatesEnabled()
            tbl.setUpdatesEnabled(False)
            try:
                while time.perf_counter() < deadline:
                    try:
                        next(iterator)
                    except StopIteration:
                        self._live_render_active = False
                        self._live_render_suspended = False
                        latest = latest_ts
                        perf_logger.debug("[FusionPerf] day=%s prepare_ms=%.1f qt_ms=%.1f sort_ms=%.1f wall_ms=%.1f data_age_ms=%s rows=%d",
                                     day, (prepared_at - render_started) * 1000,
                                     (render_cpu[0] + time.perf_counter() - slice_started) * 1000,
                                     sort_ms[0], (time.perf_counter() - render_started) * 1000,
                                     round((time.time() - latest) * 1000) if latest else "unknown", len(rows))
                        pending = getattr(self, "_live_render_pending", None)
                        if pending is not None:
                            self._live_render_dispatch_scheduled = True

                            def dispatch_pending():
                                self._live_render_dispatch_scheduled = False
                                latest_pending = self._live_render_pending
                                self._live_render_pending = None
                                if latest_pending is not None:
                                    self._render_live(*latest_pending)

                            self._schedule_live_render_slice(dispatch_pending)
                        return
            except Exception:
                self._live_render_active = False
                self._live_render_pending = None
                self._live_row_fingerprints = {}
                tbl.setSortingEnabled(True)
                logger.exception("[FusionLadder] 增量渲染失败")
                self._set_status("状态：表格更新失败，请重试")
                return
            finally:
                tbl.setUpdatesEnabled(previous)
                render_cpu[0] += time.perf_counter() - slice_started
            self._schedule_live_render_slice(render_slice)

        render_slice()

    # ------------------------------------------------------------------
    # 赛马跟踪（实盘影子流直出，不依赖回放）
    # ------------------------------------------------------------------
    def _track_entries_from_shadow(self, day: str) -> List[Dict[str, Any]]:
        """从当日影子时间序列还原"第一波入局"清单，严格对齐连续竞价交易与通达信权威行情。

        入局口径：该票当日在正式开盘连续竞价（09:30~15:00）首次达到 L2（可执行梯度）的那一条记录。
        彻底排除 09:15~09:29 集合竞价撮合前的虚拟未成交报价，杜绝假价格污染。
        入局后 MFE/MAE/收盘% 接入通达信权威行情（日内最高、最低与最新收盘价），实现点对点精准对齐。
        """
        series = load_live_series(day, allow_fallback=False)
        # 1. 批量获取权威行情快照，实现通达信全口径对齐
        # 仅对当日或显式注入/测试 mock 的场景获取快照，历史普通回放使用时间切片内极值
        quotes_map = {}
        if (day == today_str() or hasattr(self, "_custom_quotes_snapshot")
                or "_get_batch_quotes_snapshot" in vars(self)):
            try:
                quotes_map = self._get_batch_quotes_snapshot(list(series.keys()))
            except Exception:
                quotes_map = {}

        out: List[Dict[str, Any]] = []
        for code, recs in series.items():
            from ats.fusion.shadow_io import PackedShadowRecord
            # A single code is transiently decoded once, never cached as a full day.
            recs = [r.decode() if isinstance(r, PackedShadowRecord) else r for r in recs]
            # 必须只取正式连续竞价时段（09:30~11:30, 13:00~15:00），严格剔除集合竞价假价格
            recs = [r for r in recs if _in_trading_session(r.get("ts"), allow_premarket=False)]
            if not recs:
                continue
            # 严格时序排序：确保时间戳递增
            recs = sorted(recs, key=lambda x: float(x.get("ts") or 0.0))

            # 1. 寻找当日首异动帧 (First Anomaly Frame)：首次出现 tier>=1 或形态识别的记录，若无则取首根
            first_rec = None
            for r in recs:
                t_val = int((r.get("fusion") or {}).get("tier") or 0)
                pats = (r.get("patterns") or (r.get("fusion") or {}).get("evidence") or [])
                if t_val >= 1 or pats:
                    first_rec = r
                    break
            if first_rec is None:
                first_rec = recs[0]

            # 2. 寻找当日入局帧 (Entry Frame)：首次达到可执行梯度（tier>=2）的记录
            entry_i = None
            for i, r in enumerate(recs):
                try:
                    tier = int((r.get("fusion") or {}).get("tier") or 0)
                except Exception:
                    tier = 0
                if tier >= 2:
                    entry_i = i
                    break
            if entry_i is None:
                continue

            entry_rec = recs[entry_i]
            ep = float(entry_rec.get("price") or 0.0)
            after = recs[entry_i:]
            prices = [float(x.get("price") or 0.0) for x in after if float(x.get("price") or 0.0) > 0]
            if not prices and ep > 0:
                prices = [ep]

            # 3. 获取通达信权威行情
            q = quotes_map.get(code, {})
            q_price = float(q.get("price") or 0.0)
            q_last_close = float(q.get("last_close") or 0.0)
            q_day_pct = q.get("day_pct")
            q_high = float(q.get("high") or 0.0)
            q_low = float(q.get("low") or 0.0)

            # 4. 买入后时序因果性：
            max_p = max(prices) if prices else ep
            min_p = min(prices) if prices else ep
            if q_high > max_p:
                max_p = q_high
            if q_low > 0 and q_low < min_p:
                min_p = q_low

            # 收盘/最新价：优先通达信权威当前价/收盘价，其次采样点末尾
            cur_price = q_price if q_price > 0 else (prices[-1] if prices else ep)

            # 若当前最新价在买入后创出新高或新低，将其纳入买入后的极值对比
            if cur_price > 0:
                if cur_price > max_p:
                    max_p = cur_price
                if cur_price < min_p:
                    min_p = cur_price

            # 严格计算 MFE 与 MAE
            if ep > 0:
                mfe = max(0.0, (max_p - ep) / ep * 100.0)
                # MAE 是买入后的最大回撤（只能 <= 0，若买入后价格始终高于买入价，回撤为 0.00%）
                mae = min(0.0, (min_p - ep) / ep * 100.0)
                holding_ret = (cur_price - ep) / ep * 100.0
            else:
                mfe = mae = holding_ret = 0.0

            # 当日真实收盘涨跌幅（对齐通达信权威行情）
            if q_day_pct is not None and abs(float(q_day_pct)) > 1e-4:
                day_close_pct = float(q_day_pct)
            elif q_price > 0 and q_last_close > 0 and abs(q_price - q_last_close) > 1e-4:
                day_close_pct = (q_price - q_last_close) / q_last_close * 100.0
            elif recs and recs[-1].get("pct") is not None:
                day_close_pct = float(recs[-1].get("pct"))
            elif entry_rec.get("pct") is not None and abs(float(entry_rec.get("pct") or 0.0)) > 1e-4:
                day_close_pct = float(entry_rec.get("pct"))
            elif first_rec.get("pct") is not None and abs(float(first_rec.get("pct") or 0.0)) > 1e-4:
                day_close_pct = float(first_rec.get("pct"))
            else:
                day_close_pct = float(q_day_pct if q_day_pct is not None else (entry_rec.get("pct") or 0.0))

            keep = 0
            for x in after:
                try:
                    t = int((x.get("fusion") or {}).get("tier") or 0)
                except Exception:
                    t = 0
                if t >= 1:
                    keep += 1
            ev = list((entry_rec.get("fusion") or {}).get("evidence") or [])
            from ats.fusion.shadow_io import hydrate
            te = hydrate(entry_rec).get("track_entry") or entry_rec.get("track") or {}

            # 5. 首异动与入局点数据精确提取（严密对齐时序）
            # 入局：
            te_enter_ts = float(te.get("enter_ts") or 0.0)
            te_enter_price = float(te.get("enter_price") or 0.0)
            if te_enter_ts > 0 and te_enter_price > 0 and te.get("enter_pct") is not None:
                enter_ts = te_enter_ts
                enter_price_val = te_enter_price
                enter_pct = float(te.get("enter_pct"))
            else:
                enter_ts = float(entry_rec.get("ts") or 0.0)
                enter_price_val = ep
                enter_pct = float(entry_rec.get("pct") if entry_rec.get("pct") is not None else 0.0)

            # 首异动：
            first_ts = float(first_rec.get("ts") or enter_ts)
            first_pct = float(first_rec.get("pct") if first_rec.get("pct") is not None else enter_pct)

            te_first_ts = float(te.get("first_ts") or 0.0)
            te_first_pct = te.get("first_pct")
            if te_first_ts > 0 and te_first_ts <= enter_ts and te_first_pct is not None:
                first_ts = te_first_ts
                first_pct = float(te_first_pct)

            # 若时序倒挂（首异动晚于入局），则守卫对齐
            if first_ts > enter_ts and enter_ts > 0:
                first_ts = enter_ts
                first_pct = enter_pct

            since_first = round(enter_pct - first_pct, 2)

            persist_val = float(te.get("persist") or round(keep * 100.0 / max(1, len(after)), 1))
            chain_txt = str(te.get("chain") or " · ".join(ev))[:160]
            ev_n = int(te.get("evidence_n") or len(ev) or (1 if chain_txt else 0))
            is_struct = _row_is_structure_opportunity(entry_rec) or _row_is_structure_opportunity(first_rec)
            out.append({
                "code": code,
                "name": self._resolve_name(code, entry_rec),
                "is_structure": is_struct,
                "tier": int((entry_rec.get("fusion") or {}).get("tier") or 0),
                "enter_ts": enter_ts,
                "enter_price": enter_price_val,
                "enter_pct": enter_pct,
                "first_ts": first_ts,
                "first_pct": first_pct,
                "since_first": since_first,
                "persist": round(persist_val, 1),
                "evidence_n": ev_n,
                "chain": chain_txt,
                "mfe": round(mfe, 2),
                "mae": round(mae, 2),
                "holding_ret": round(holding_ret, 2),
                "day_close_pct": round(day_close_pct, 2),
                "close_ret": round(holding_ret, 2),
                "cur_price": round(cur_price, 3),
                "max_p": round(max_p, 3),
                "min_p": round(min_p, 3),
            })
        out.sort(key=lambda e: (-e["tier"], -e["persist"]))
        return out

    def _render_track_from_shadow(self, day: str, entries=None) -> None:
        t3 = self.tbl_track
        df_strat = self._resolve_ats_strategy_df()
        custom_lookup = self._custom_code_lookup(df_strat) if getattr(self, "extra_cols", None) else None
        if entries is None:
            entries = self._track_entries_from_shadow(day)
        structure_only = bool(getattr(self, "chk_structure_only", None) is not None and self.chk_structure_only.isChecked())
        if structure_only and entries:
            entries = [e for e in entries if e.get("is_structure")]
        t3.setSortingEnabled(False)
        t3.clearSpans()
        t3.setRowCount(0)
        if not entries:
            self._fill_table_hint(
                t3,
                "今日暂无 L2+ 入局（赛马跟踪只收录命中 L2 及以上的标的）。"
                "若要看全池过程，请在[实时梯度]取消勾选[只看命中]。",
            )
            t3.setSortingEnabled(True)
            return
        t3.setRowCount(len(entries))
        for i, e in enumerate(entries):
            day_pct = float(e.get("day_close_pct") if e.get("day_close_pct") is not None else (e.get("close_ret") or 0.0))
            holding_ret = float(e.get("holding_ret") if e.get("holding_ret") is not None else (e.get("close_ret") or 0.0))
            color_ret = QColor("#ff5c5c") if day_pct >= 0 else QColor("#00ff88")
            mfe_v = float(e.get("mfe") or 0.0)
            mae_v = float(e.get("mae") or 0.0)

            t3.setItem(i, 0, self._num_item(e["code"], e["code"]))
            t3.setItem(i, 1, self._num_item(e["name"], e["name"]))
            t3.setItem(i, 2, self._num_item(_fmt_hms(e["enter_ts"]), e["enter_ts"]))
            t3.setItem(i, 3, self._num_item(f"{e['enter_price']:.2f}" if e["enter_price"] > 0 else "--", e["enter_price"]))
            t3.setItem(i, 4, self._num_item(f"{e['enter_pct']:+.2f}%", e["enter_pct"]))
            t3.setItem(i, 5, self._num_item(_fmt_hms(e["first_ts"]), e["first_ts"]))
            t3.setItem(i, 6, self._num_item(f"{e['first_pct']:+.2f}%", e["first_pct"]))
            # 优化首→入%展示：
            # 若入局即首异动 (first_ts == enter_ts)，但入局后最新价相比入局价已有涨幅走阔 (holding_ret != 0)，
            # 显性呈现 "+0.00% (现+X.XX%)"，让操盘手清晰看到入局后走阔空间，彻底根除全表死 "+0.00%" 的误解；
            # 若 enter_ts > first_ts，展示真实的确认消耗跨度 "+X.XX%"
            sf_val = float(e.get("since_first") or 0.0)
            if e.get("enter_ts", 0) > 0 and e.get("first_ts", 0) > 0 and abs(e["enter_ts"] - e["first_ts"]) < 1e-3:
                if abs(holding_ret) >= 0.05:
                    sf_txt = f"+0.00% (现{holding_ret:+.2f}%)"
                else:
                    sf_txt = "+0.00%"
            else:
                sf_txt = f"{sf_val:+.2f}%"
            item_sf = self._num_item(sf_txt, sf_val)
            item_sf.setToolTip(
                f"首异动时间: {_fmt_hms(e.get('first_ts', 0))} 涨幅: {e.get('first_pct', 0.0):+.2f}%\n"
                f"入局确认时间: {_fmt_hms(e.get('enter_ts', 0))} 涨幅: {e.get('enter_pct', 0.0):+.2f}%\n"
                f"确认跨度: {sf_val:+.2f}% ｜ 入局后持仓走阔: {holding_ret:+.2f}%"
            )
            t3.setItem(i, 7, item_sf)
            t3.setItem(i, 8, self._num_item(e["persist"], float(e["persist"]), bold=True))
            t3.setItem(i, 9, self._num_item(e["evidence_n"], int(e["evidence_n"])))
            t3.setItem(i, 10, self._num_item(e["chain"], e["chain"]))
            t3.setItem(i, 11, self._num_item(f"{mfe_v:+.2f}%", mfe_v, color=QColor("#ff5c5c") if mfe_v > 0 else QColor("#b9b9c8")))
            t3.setItem(i, 12, self._num_item(f"{mae_v:+.2f}%", mae_v, color=QColor("#00ff88") if mae_v < 0 else QColor("#b9b9c8")))

            # 收盘%：与通达信盘口收盘涨幅 100% 对齐，同时兼顾入局后收益
            display_ret = f"{day_pct:+.2f}% (入{holding_ret:+.2f}%)" if abs(day_pct - holding_ret) > 0.05 else f"{day_pct:+.2f}%"
            item_ret = self._num_item(display_ret, day_pct, color=color_ret, bold=True)
            item_ret.setToolTip(
                f"收盘价: {e.get('cur_price', 0.0):.2f} ｜ 当日收盘: {day_pct:+.2f}% ｜ 入局收益: {holding_ret:+.2f}%\n"
                f"全天最高: {e.get('max_p', 0.0):.2f} ｜ 全天最低: {e.get('min_p', 0.0):.2f}"
            )
            t3.setItem(i, 13, item_ret)
            if getattr(self, "extra_cols", None):
                for idx_ec, ec in enumerate(self.extra_cols):
                    val_txt, val_raw = self._extract_stock_custom_val(df_strat, e["code"], ec, custom_lookup)
                    t3.setItem(i, 14 + idx_ec, self._num_item(val_txt, val_raw))
        t3.setSortingEnabled(True)
        self._apply_search_filter(t3)

    def _fill_table_hint(self, tbl: QTableWidget, text: str) -> None:
        """空表占位：写清"为什么没有数据"，不留白板。"""
        if tbl is getattr(self, "tbl_hot_pool", None):
            self._hp_render_signature = None
        tbl.clearSpans()
        tbl.setRowCount(0)
        tbl.insertRow(0)
        it = self._num_item(text, text)
        it.setForeground(QColor("#ffa64d"))
        tbl.setItem(0, 0, it)
        for c in range(1, tbl.columnCount()):
            tbl.setItem(0, c, self._num_item("", 0))
        try:
            tbl.setSpan(0, 0, 1, max(1, tbl.columnCount()))
        except Exception:
            pass

    def _on_tab_changed(self, index: int) -> None:
        day = self.cmb_day.currentText().strip() or today_str()
        if index == 0:
            try:
                self._queue_shadow_refresh(0, force=False)
            except Exception as exc:
                logger.debug("[FusionLadder] 实时梯度刷新失败: %s", exc)
        elif index == 1:
            try:
                self.refresh_hot_pool()
            except Exception as exc:
                logger.debug("[FusionLadder] 梯度热榜刷新失败: %s", exc)
        elif index == 4:
            try:
                self._queue_shadow_refresh(4)
            except Exception as exc:
                logger.debug("[FusionLadder] 赛马跟踪渲染失败: %s", exc)
        elif index in (7, 8):
            self._start_cross_day(day)
        elif index == 3 and self.tbl_trades.rowCount() == 0:
            self._fill_table_hint(
                self.tbl_trades,
                "T+1 订单由回放撮合产生：实盘影子流不下单。点 [▶ 跑回放] 后这里显示当日模拟成交。",
            )
        elif index == 5 and not self.txt_panel.toPlainText().strip():
            self.txt_panel.setPlainText(
                "信号面板由回放统计生成。实盘阶段可先看[实时梯度]与[赛马跟踪]；"
                "收盘后点 [▶ 跑回放] 即可得到完整统计。"
            )
        elif index == getattr(self, "_unified_ledger_tab_index", -1):
            ul_tab = getattr(self, "unified_ledger_tab", None)
            if ul_tab is not None:
                ul_tab.refresh_async(ingest=True)
        self._apply_search_filter()

    # ------------------------------------------------------------------
    # 回放与回补持久化
    # ------------------------------------------------------------------
    def _start_worker(self, focus: List[str], iterate: bool = False, *, auto_close_day="") -> bool:
        if self._worker is not None:
            self._set_status("状态：回放进行中，请稍候…")
            return False
        day = self.cmb_replay_day.currentText().strip()
        if not day:
            self._set_status("状态：无已核验的回放日期，请刷新回放日历")
            return False
        # worker 每次读取最新缓存校验日期，不能用上次日历快照阻止新增交易日。
        self.progress.setValue(0)
        self.btn_run.setEnabled(False)
        self.btn_focus.setEnabled(False)
        self.btn_iteration.setEnabled(False)
        self._set_status("状态：回放 {} 中…".format(day))
        self.lbl_status.setStyleSheet("color:#ffd75e; font-weight:bold;")

        try:
            self._worker = ReplayWorker(
                day=day, focus=focus, top_n=self.spin_top.value(),
                step=int(self.cmb_step.currentData() or 1),
                parent=self, iterate=iterate, history_root=os.path.abspath(self.ed_trade_root.text().strip()),
            )
            self._worker.auto_close_day = auto_close_day
            self._worker.progress.connect(self._on_progress)
            self._worker.done.connect(self._on_iteration_done if iterate else self._on_replay_done)
            self._worker.failed.connect(self._on_replay_failed)
            self._worker.already_archived.connect(self._on_auto_replay_archived)
            self._worker.auto_close_deferred.connect(self._on_auto_replay_deferred)
            self._worker.finished.connect(self._release_finished_worker)
            self._worker.start()
        except Exception as exc:
            if self._worker is not None:
                self._worker.deleteLater()
            self._worker = None
            self._on_replay_failed(str(exc))
            return False
        # 进程退出时若回放线程仍在跑，QThread 被销毁会触发 Qt Fatal；退出前做一次有界等待
        try:
            import atexit

            if not getattr(self, "_exit_wait_registered", False):
                atexit.register(self._wait_worker_on_exit)
                self._exit_wait_registered = True
        except Exception:
            pass
        return True

    def _wait_worker_on_exit(self) -> None:
        try:
            w = self._worker
            if w is not None and w.isRunning():
                w.requestInterruption()
                w.wait(3000)
        except Exception:
            pass

    def _on_progress(self, cur: int, total: int) -> None:
        if getattr(self, "_is_closing", False):
            return
        pct = int(cur * 100 / max(1, total))
        self.progress.setValue(pct)

    def _on_replay_failed(self, msg: str) -> None:
        if getattr(self, "_is_closing", False):
            return
        day = getattr(self.sender(), "auto_close_day", "")
        if day:
            self._auto_replay_retry = (day, time.monotonic() + 60)
        self.btn_run.setEnabled(True)
        self.btn_focus.setEnabled(True)
        self.btn_iteration.setEnabled(True)
        self._set_status("状态：回放失败 — {}".format(msg))
        self.lbl_status.setStyleSheet("color:#ff5c5c; font-weight:bold;")

    def _on_auto_replay_archived(self, day, run_dir):
        self._auto_replay_day = day
        if getattr(self, "_is_closing", False):
            return
        self._replay_follow_dir = run_dir
        self.btn_run.setEnabled(True)
        self.btn_focus.setEnabled(True)
        self.btn_iteration.setEnabled(True)
        self.progress.setValue(100)
        self._set_status("状态：{} 收盘回放已归档".format(day))
        self.lbl_status.setStyleSheet("color:#8fd18f; font-weight:bold;")
        self._refresh_cross_day_if_visible()

    def _on_auto_replay_deferred(self, day):
        if getattr(self, "_is_closing", False):
            return
        self._auto_replay_retry = (day, time.monotonic() + 60)
        self.btn_run.setEnabled(True)
        self.btn_focus.setEnabled(True)
        self.btn_iteration.setEnabled(True)
        self._set_status("状态：等待其他会话完成 {} 收盘回放".format(day))
        self.lbl_status.setStyleSheet("color:#ffd75e; font-weight:bold;")

    def _persist_replay_shadow_and_context(self, result) -> int:
        """停用旧回补入口；独立回放由 run_iterations 写入隔离档案。"""
        logger.warning("旧回放回补入口已停用：禁止写入生产影子日志和会话快照")
        return 0

    def _on_replay_done(self, result) -> None:
        run_dir = result.meta.get("iteration_dir") or ""
        day = getattr(self.sender(), "auto_close_day", "")
        if day and day == result.day and run_dir:
            self._auto_replay_day = day
        if getattr(self, "_is_closing", False):
            return
        self._result = result
        self._hot_pool_use_replay = True
        self.refresh_hot_pool()
        if run_dir and run_dir != self._replay_follow_dir:
            self._replay_follow_dir = run_dir
            self._start_cross_day(self.cmb_day.currentText().strip() or result.day)
        self.btn_run.setEnabled(True)
        self.btn_focus.setEnabled(True)
        self.btn_iteration.setEnabled(True)
        self.progress.setValue(100)

        # Tab 1: 按日回放表格渲染
        # 表头: [时间(0), 代码(1), 名称(2), 现价(3), 涨幅%(4), 终收%(5), 级别(6), RAR(7), 仓位%(8), MFE%(9), MAE%(10), 收盘%(11), 温度℃(12)] + 自定义列
        df_strat = self._resolve_ats_strategy_df()
        custom_lookup = self._custom_code_lookup(df_strat) if getattr(self, "extra_cols", None) else None
        # 展示首次发现优先，避免最高分帧淹没早期观察。
        first_by_code = {}
        records = sorted(result.records, key=lambda r: float(r.get("ts") or 0))
        for record in records:
            first_by_code.setdefault(record.get("code"), record)
        focus_rows = []
        if self.chk_focus_only.isChecked():
            selected = (result.meta.get("focus_selection") or {}).get("first_selected") or []
            by_identity = {(str(r.get("code")), float(r.get("ts") or 0)): r for r in records}
            for item in selected:
                code = str(item.get("code") or "")
                record = by_identity.get((code, float(item.get("ts") or 0)))
                if record is not None:
                    focus_rows.append(dict(record, focus_rank=item.get("focus_rank") or 1,
                                           focus_selected_time=item.get("time") or ""))
            focus_codes = {r.get("code") for r in focus_rows}
            rows = (focus_rows + [r for c, r in first_by_code.items() if c not in focus_codes])[:1000]
        else:
            rows = list(first_by_code.values())[:1000]
        tbl = self.tbl_replay
        tbl.setSortingEnabled(False)
        tbl.setRowCount(0)
        for r in rows:
            i = tbl.rowCount()
            tbl.insertRow(i)
            cd = str(r["code"]).split(".")[0].zfill(6)
            nm = self._resolve_name(cd, r)
            entry_p = float(r.get("entry") or 0.0)
            pct_v = float(r.get("pct") or 0.0)
            tier = r["tier"]

            tbl.setItem(i, 0, self._num_item(r["time"], r["time"]))
            tbl.setItem(i, 1, self._num_item(cd, cd))
            tbl.setItem(i, 2, self._num_item(nm, nm))
            tbl.setItem(i, 3, self._num_item(f"{entry_p:.2f}" if entry_p > 0 else "-", entry_p))
            tbl.setItem(i, 4, self._num_item(f"{pct_v:+.2f}%", pct_v, color=QColor("#ff5c5c") if pct_v >= 0 else QColor("#00ff88"), bold=True))

            # 🌟 自动后验能力：终收% (全天最终收盘涨跌幅)
            day_close_pct = r.get("day_close_pct")
            if day_close_pct is None:
                close_evidence = r.get("close_ret")
                day_close_pct = ((1 + pct_v / 100) * (1 + float(close_evidence) / 100) - 1) * 100 if close_evidence is not None else None
            else:
                day_close_pct = float(day_close_pct)
            close_p = float(r.get("day_close") or 0.0)
            close_ret_v = float(r.get("close_ret") or 0.0)

            item_day_close = self._num_item(
                f"{day_close_pct:+.2f}%" if day_close_pct is not None else "--",
                day_close_pct,
                color=(QColor("#ff5c5c") if day_close_pct >= 0 else QColor("#00ff88")) if day_close_pct is not None else None,
                bold=True
            )
            item_day_close.setToolTip(
                f"【自动后验对照】\n"
                f"• 标的代码: {cd} {nm}\n"
                f"• 触发时间: {r['time']}（当时入局涨幅: {pct_v:+.2f}%）\n"
                + ("• 终收涨幅: 未知" if day_close_pct is None else f"• 终收涨幅: {day_close_pct:+.2f}%") + (f" (全天收盘价: {close_p:.2f})" if close_p > 0 else "") + "\n"
                f"• 入局后收益: {close_ret_v:+.2f}%\n"
                f"• 最大浮盈 MFE: {float(r.get('mfe') or 0):+.2f}% | 最大回撤 MAE: {float(r.get('mae') or 0):+.2f}%\n"
                f"说明: 若终收% > 触发涨幅%，说明入局后持续冲高走强；反之冲高回落。"
            )
            tbl.setItem(i, 5, item_day_close)

            tbl.setItem(i, 6, self._num_item(r["tier_name"], tier, _TIER_COLORS.get(tier), bold=True))
            tbl.setItem(i, 7, self._num_item(r["rar"], float(r["rar"] or 0)))
            tbl.setItem(i, 8, self._num_item(f"{r['size_pct']}%", float(r["size_pct"] or 0)))
            tbl.setItem(i, 9, self._num_item(f"{r['mfe']:+.2f}%", float(r["mfe"] or 0)))
            tbl.setItem(i, 10, self._num_item(f"{r['mae']:+.2f}%", float(r["mae"] or 0)))
            tbl.setItem(i, 11, self._num_item(f"{close_ret_v:+.2f}%", close_ret_v, color=QColor("#ff5c5c") if close_ret_v >= 0 else QColor("#00ff88"), bold=True))
            tbl.setItem(i, 12, self._num_item(f"{r['temp']}℃", float(r["temp"] or 0)))

            liquidity = (result.meta.get("liquidity_history") or {}).get(cd) or {}
            history = liquidity.get("history") or []
            latest = history[0] if history else {}
            turnover, vol_ratio, feature_day = latest.get("turnover_pct"), latest.get("volume_ratio"), latest.get("date")
            evidence = "历史归档：{}；只取回放日前日期，逐行写入时间未知，不参与评分。量比1.0可能为归档默认值。".format(liquidity.get("source") or "不可用")
            for column, value in ((13, turnover), (14, vol_ratio), (15, feature_day)):
                text = "--" if value is None else "{:.2f}".format(value) if isinstance(value, (int, float)) else str(value)
                item = self._num_item(text, value)
                item.setToolTip(evidence)
                tbl.setItem(i, column, item)

            # 动态自定义列 (ats_col)
            if getattr(self, "extra_cols", None):
                for idx_ec, ec in enumerate(self.extra_cols):
                    if df_strat is not None and not df_strat.empty:
                        val_txt, val_raw = self._extract_stock_custom_val(df_strat, cd, ec, custom_lookup)
                    else:
                        val_txt, val_raw = "--", 0.0
                    item = self._num_item(val_txt, val_raw)
                    if val_txt != "--":
                        item.setToolTip(
                            "ATS 自定义列按股票代码 {} 从当前策略 DataFrame 对齐。\n"
                            "此值是当前策略快照，回放档案未保存 {} 的历史时点值。"
                            .format(cd, result.day)
                        )
                    else:
                        item.setToolTip(
                            "未找到代码 {} 的 ATS 自定义列值；回放档案未保存 {} 的历史时点值。"
                            .format(cd, result.day)
                        )
                    tbl.setItem(i, len(self._REPLAY_BASE_HEADERS) + idx_ec, item)
            if r.get("focus_rank"):
                self._mark_focus_row(tbl, i, (1, 2))
                for column in (1, 2):
                    tbl.item(i, column).setToolTip(
                        "当日首次进入重点：{}；该条行情时间：{}。历史重点不代表当前重点或买入。".format(
                            r.get("focus_selected_time") or r["time"], r["time"]))
        tbl.setSortingEnabled(True)

        # Tab 2: T+1 订单与成交
        t2 = self.tbl_trades
        t2.setSortingEnabled(False)
        t2.setRowCount(0)
        for tr in sorted(getattr(result, "trades", []), key=lambda x: x.entry_ts):
            d = tr.to_dict()
            i = t2.rowCount()
            t2.insertRow(i)
            cd = str(d["code"]).split(".")[0].zfill(6)
            nm = self._resolve_name(cd, d)
            pnl = float(d["pnl_pct"] or 0)
            color = QColor("#ff5c5c") if pnl >= 0 else QColor("#00ff88")

            t2.setItem(i, 0, self._num_item(cd, cd))
            t2.setItem(i, 1, self._num_item(nm, nm))
            t2.setItem(i, 2, self._num_item(d["entry_time"], d["entry_time"]))
            t2.setItem(i, 3, self._num_item(d["entry_price"], float(d["entry_price"] or 0)))
            t2.setItem(i, 4, self._num_item(d["window"], d["window"]))
            t2.setItem(i, 5, self._num_item(d["exit_time"], d["exit_time"]))
            t2.setItem(i, 6, self._num_item(d["exit_price"] or "-", float(d["exit_price"] or 0)))
            t2.setItem(i, 7, self._num_item(f"{pnl:+.2f}%", pnl, color=color, bold=True))
            t2.setItem(i, 8, self._num_item(f"{d['day0_mae_pct']:+.2f}%", float(d["day0_mae_pct"] or 0)))
            t2.setItem(i, 9, self._num_item("是" if d["stop_blocked"] else "否", 1 if d["stop_blocked"] else 0))
            t2.setItem(i, 10, self._num_item(d["exit_reason"], d["exit_reason"]))
        t2.setSortingEnabled(True)

        # Tab 3: 赛马跟踪：入局清单（带旧信号）
        t3 = self.tbl_track
        t3.setSortingEnabled(False)
        t3.setRowCount(0)
        for e in sorted(getattr(result, "entries", []) or [], key=lambda x: -float(x.get("persist") or 0)):
            i = t3.rowCount()
            t3.insertRow(i)
            cd = str(e.get("code", "")).split(".")[0].zfill(6)
            nm = self._resolve_name(cd, e)
            ret = float(e.get("close_ret") or 0)
            day_pct = float(e.get("day_close_pct") if e.get("day_close_pct") is not None else ret)
            color_ret = QColor("#ff5c5c") if day_pct >= 0 else QColor("#00ff88")
            display_ret = f"{day_pct:+.2f}% (入{ret:+.2f}%)" if abs(day_pct - ret) > 0.05 else f"{day_pct:+.2f}%"

            t3.setItem(i, 0, self._num_item(cd, cd))
            t3.setItem(i, 1, self._num_item(nm, nm))
            ep_val = float(e.get("enter_price") if e.get("enter_price") is not None else (e.get("price") or 0.0))
            ep_pct = float(e.get("enter_pct") if e.get("enter_pct") is not None else (e.get("pct") or 0.0))
            f_pct = float(e.get("first_pct") if e.get("first_pct") is not None else ep_pct)
            sf_pct = float(e.get("since_first_pct") if e.get("since_first_pct") is not None else (ep_pct - f_pct))
            t3.setItem(i, 2, self._num_item(e.get("enter_time") or e.get("first_time", ""), e.get("enter_time") or e.get("first_time", "")))
            t3.setItem(i, 3, self._num_item(f"{ep_val:.2f}" if ep_val > 0 else "--", ep_val))
            t3.setItem(i, 4, self._num_item(f"{ep_pct:+.2f}%", ep_pct))
            t3.setItem(i, 5, self._num_item(e.get("first_time", ""), e.get("first_time", "")))
            t3.setItem(i, 6, self._num_item(f"{f_pct:+.2f}%", f_pct))
            t3.setItem(i, 7, self._num_item(f"{sf_pct:+.2f}%", sf_pct))
            t3.setItem(i, 8, self._num_item(e.get("persist", 0), float(e.get("persist") or 0), bold=True))
            t3.setItem(i, 9, self._num_item(e.get("evidence_n", 0), int(e.get("evidence_n") or 0)))
            t3.setItem(i, 10, self._num_item(e.get("chain", ""), e.get("chain", "")))
            t3.setItem(i, 11, self._num_item(f"{e.get('mfe', 0):+.2f}%", float(e.get("mfe") or 0), color=color_ret))
            t3.setItem(i, 12, self._num_item(f"{e.get('mae', 0):+.2f}%", float(e.get("mae") or 0)))
            item_ret = self._num_item(display_ret, day_pct, color=color_ret, bold=True)
            item_ret.setToolTip(
                f"【收盘表现后验】\n"
                f"• 当日收盘涨幅: {day_pct:+.2f}%\n"
                f"• 入局后真实收益: {ret:+.2f}%\n"
                f"提示: 点击表头可按【收盘涨幅%】升降序排序。"
            )
            t3.setItem(i, 13, item_ret)
            if getattr(self, "extra_cols", None):
                for idx_ec, ec in enumerate(self.extra_cols):
                    val_txt, val_raw = self._extract_stock_custom_val(df_strat, cd, ec, custom_lookup)
                    t3.setItem(i, 14 + idx_ec, self._num_item(val_txt, val_raw))
        t3.setSortingEnabled(True)

        # Tab 4: 信号面板
        try:
            dep_n = sum(1 for e in (getattr(result, "entries", []) or []) if deploy_path(e))
            panel = build_panel(records=result.records, entries=getattr(result, "entries", []) or [],
                                meta=result.meta, deploy_count=dep_n)
            self.txt_panel.setPlainText(render_panel(panel))
        except Exception as exc:
            self.txt_panel.setPlainText("信号面板生成失败：{}".format(exc))

        self.txt_report.setPlainText(render_report(result) + "\n\n" + result.meta.get("iteration_report", ""))

        # 更新极窄列显示
        self._apply_all_narrow_modes()
        self._apply_search_filter()

        self._set_status(
            "状态：{} 回放完成｜独立档案 {}｜评估 {}｜入局 {}｜14:45前历史重点 {}".format(
                result.day, result.meta.get("iteration_dir", "--"), result.meta.get("evaluations"),
                result.meta.get("entries", 0), len(focus_rows),
            )
        )
        self.lbl_status.setStyleSheet("color:#8fd18f; font-weight:bold;")

    def run_replay(self) -> None:
        self._start_worker([])

    def _start_cross_day(self, day: str) -> None:
        if getattr(self, "_is_closing", False):
            return
        if self._follow_worker is not None and self._follow_worker.isRunning():
            self._follow_pending_day = day
            return
        days = [d for d in sorted(set(self._replay_days) | set(getattr(self, "_production_days", []))
                                 | set(getattr(self, "_comparison_archive_days", []))) if d <= day]
        self._follow_pending_day = None
        root = os.path.abspath(self.ed_trade_root.text().strip())
        self._follow_worker = CrossDayWorker(days, day, self, root=root, replay_run=self._replay_follow_dir)
        self._follow_worker.shadow_summary_cache = self._shadow_summary_cache
        self._follow_worker.replay_summary_cache = self._replay_summary_cache
        self._follow_worker.done.connect(self._render_cross_day)
        self._follow_worker.failed.connect(self._on_cross_day_failed)
        self._follow_worker.finished.connect(self._on_follow_finished)
        self._follow_worker.finished.connect(self._release_finished_worker)
        self._follow_worker.start()

    def _on_follow_finished(self) -> None:
        if getattr(self, "_is_closing", False):
            return
        pending = getattr(self, "_follow_pending_day", None)
        if pending:
            self._follow_pending_day = None
            QTimer.singleShot(0, lambda: self._start_cross_day(pending))

    def _on_cross_day_failed(self, message) -> None:
        if not getattr(self, "_is_closing", False):
            self.lbl_paper_status.setText(message)

    def _refresh_cross_day_if_visible(self) -> None:
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms, is_deep_low_power as _pmb_is_low
            desired_follow = int(_pmb_ms(30000, 60000, 180000))
            if hasattr(self, "_follow_timer") and self._follow_timer.interval() != desired_follow:
                self._follow_timer.setInterval(desired_follow)
            if _pmb_is_low():
                return
        except Exception:
            pass
        if self.isVisible() and self.tabs.currentIndex() in (7, 8):
            self._start_cross_day(self.cmb_day.currentText().strip() or today_str())

    def _refresh_paper_source(self) -> None:
        root = os.path.abspath(self.ed_trade_root.text().strip())
        save_config_node("fusion_trade_center_root", root)
        day = self.cmb_day.currentText().strip() or today_str()
        self._init_days()
        if self.cmb_day.findText(day) >= 0:
            self.cmb_day.setCurrentText(day)
        self._start_cross_day(day)

    def _render_cross_day(self, output, day: str) -> None:
        if getattr(self, "_is_closing", False):
            return
        if (os.path.normcase(output["root"]) != os.path.normcase(os.path.abspath(self.ed_trade_root.text().strip()))
                or day != self.cmb_day.currentText().strip()
                or output.get("requested_replay", "") != self._replay_follow_dir):
            self._follow_pending_day = self.cmb_day.currentText().strip() or today_str()
            return
        replay = output.get("replay") or {"rows": [], "status": "unavailable", "sources": {}, "errors": []}
        self._comparison_archive_days = set(replay.get("sources") or {})
        from ats.fusion.replay_follow import compare_signal_streams
        independent = replay.get("independent") is True
        replay_label = ("独立回放" if independent else
                        "回放含生产证据" if replay.get("production_history") is True else "回放来源待核")
        comparison = compare_signal_streams(output["signals"], replay["rows"]) if independent else {
            row["code"]: "回放输入非独立或未核，不能独立验证" for row in output["signals"] + replay["rows"]}
        rows = [(row, "生产影子") for row in output["signals"]] + [(row, replay_label) for row in replay["rows"]]
        replay_note = ("回放 {} 条 / {} 个档案日｜{}".format(len(replay["rows"]), len(replay["sources"]), replay.get("run_dir", ""))
                       if replay.get("status") == "ready" else "未发现可用回放档案，请运行逐日迭代")
        if replay.get("compatibility_note"):
            replay_note += "｜" + replay["compatibility_note"]
        if replay.get("status") == "ready":
            replay_note += "｜" + replay_label
        self.lbl_cross_status.setText("生产影子 {} 条｜{}｜信号流独立、共用行情缓存；回放不关联PAPER".format(len(output["signals"]), replay_note)
                                      + ("｜档案提示：" + "；".join(replay["errors"][:3]) if replay.get("errors") else ""))
        self._render_paper_follow(output["paper"], output["shadow_errors"])
        paper_by_code = {}
        for cycle in output["paper"]["rows"]:
            if cycle["remaining"] > 0 or cycle["code"] not in paper_by_code:
                paper_by_code[cycle["code"]] = cycle
        table = self.tbl_cross_day
        table.setSortingEnabled(False)
        table.setRowCount(0)
        for row, source in rows:
            i = table.rowCount()
            table.insertRow(i)
            values = [row["code"], source, row["name"], row["first_day"], _fmt_hms(row["first_ts"]),
                      "{:.2f}".format(row["reference"]), row["last_day"], _fmt_hms(row["last_ts"]),
                      "{:.2f}".format(row["last_price"]), "{:+.2f}%".format(row["return_pct"]),
                      len(row["days"]), row["status"], "{:+.2f}%".format(row["mfe_pct"]),
                      "{:+.2f}%".format(row["mae_pct"]), row["signal_status"],
                      " → ".join("{} {:+.2f}%".format(d["day"][5:], d["return_pct"]) for d in row["timeline"]),
                      ("未关联（回放）" if source != "生产影子" else
                       paper_by_code[row["code"]]["status"] if row["code"] in paper_by_code else
                       "无PAPER成交" if output["paper"]["account"].get("read_status") == "READY" else "PAPER源不可用"),
                      comparison.get(row["code"], "来源不足")]
            for col, value in enumerate(values):
                changes = {9: row["return_pct"], 12: row["mfe_pct"], 13: row["mae_pct"]}
                raw = changes.get(col, value)
                item = self._num_item(str(value), raw, _change_color(raw) if col in changes else None)
                note = "回放记录" if source != "生产影子" else "生产影子"
                paths = "\n".join("{}：{}".format(d["day"], replay["sources"].get(d["day"], "仅分钟行情，无回放档案")) for d in row["timeline"]) if source != "生产影子" else ""
                item.setToolTip("{}参考价；MFE/MAE仅含信号后采样价格，非完整行情极值；最新记录不等于收盘价。\n".format(note) + "\n".join("{}：{}条决策记录，状态{}，末价{:.2f}{}".format(d["day"], d.get("signal_records", d["records"]), d.get("signal_status", "未知"), d["last_price"], "（分钟缓存采样）" if d.get("price_source") else "") for d in row["timeline"]) + ("\n" + paths if paths else ""))
                if col == 15:
                    from ats.fusion.observation import observation_summary
                    item.setToolTip(item.toolTip() + "\n" + "\n".join(
                        d["day"] + "：" + observation_summary(d.get("observation_evidence")) for d in row["timeline"]))
                if col == len(values) - 1:
                    item.setToolTip("逐日比较同代码共同记录日的首条决策记录；时间差=回放时间−生产时间。相差不超过3分钟才显示参考价差，不代表成交或两套决策完全一致。\n" + comparison.get(row["code"], "来源不足").replace("｜", "\n"))
                table.setItem(i, col, item)
        table.setSortingEnabled(True)
        if not rows:
            self._fill_table_hint(table, "没有可用生产或回放观察；请运行逐日迭代并确认档案目录。")
        if replay.get("errors"):
            self.lbl_paper_status.setText(self.lbl_paper_status.text() + "｜回放档案提示：" + "；".join(replay["errors"][:3]))
        self._apply_search_filter(table)

    def _render_paper_follow(self, output, shadow_errors=0) -> None:
        account, rows = output["account"], output["rows"]
        reconciliation = account.get("reconciliation") or {}
        self.lbl_paper_status.setText(
            "PAPER｜{}｜快照日 {}｜订单 {} / 持仓 {}｜{}｜影子坏行 {}｜{}".format(
                account.get("source_path", ""), account.get("trade_date") or "未知",
                len(account.get("orders") or []), len(account.get("positions") or {}),
                "账户可执行" if reconciliation.get("paper_execution_ready") is True else "账户未就绪/待对账",
                shadow_errors, account.get("error") or reconciliation.get("block_reason") or ""))
        table = self.tbl_paper_follow
        table.setSortingEnabled(False)
        table.clearSpans()
        table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            chain = " → ".join("{} {} {}@{} #{}".format(e.get("timestamp"), e.get("action"), e.get("volume"), e.get("price"), e.get("order_id")) for e in row["events"])
            values = [row["code"], row["name"] or row["code"], row["signal_day"], row["signal_price"],
                      row["entry_time"], row["buy_price"], row["bought"], row["sold"], row["remaining"],
                      row.get("sellable"), row["last_price"], row["floating_pct"], row["realized"], row["realized_pct"],
                      row["exit_time"], row["status"], row["association"], chain, row["data_status"]]
            tooltip = chain + "\n" + "；".join(row["issues"]) + "\n指令ID：" + row["directive"]
            for col, value in enumerate(values):
                text = "--" if value is None else "{:.2f}".format(value) if isinstance(value, float) else str(value)
                item = self._num_item(text, value, _change_color(value) if col in (11, 12, 13) else None)
                item.setToolTip(tooltip)
                if row["issues"] and col not in (11, 12, 13):
                    item.setForeground(QColor("#ffd166"))
                table.setItem(i, col, item)
        table.setSortingEnabled(True)
        if not rows:
            self._fill_table_hint(table, "所选日之前没有可用PAPER成交；" + str(account.get("error") or "请核对交易中心目录与快照日期。"))
        self._apply_search_filter(table)

    def run_iteration(self) -> None:
        self._start_worker([], iterate=True)

    def _on_iteration_done(self, output) -> None:
        if getattr(self, "_is_closing", False):
            return
        from ats.fusion.iteration import render_iteration
        result = output.get("last_result")
        if result is not None:
            result.meta["iteration_dir"] = output["run_dir"]
            self._on_replay_done(result)
        self.btn_run.setEnabled(True)
        self.btn_focus.setEnabled(True)
        self.btn_iteration.setEnabled(True)
        self.progress.setValue(100)
        self.txt_report.setPlainText(render_iteration(output))
        self.tabs.setCurrentIndex(6)
        self._set_status("状态：逐日迭代完成｜档案 {}".format(output["run_dir"]))
        self.lbl_status.setStyleSheet("color:#8fd18f; font-weight:bold;")

    def run_focus(self) -> None:
        codes = [c.strip() for c in self.ed_focus.text().split(",") if c.strip()]
        self.tabs.setCurrentIndex(6)
        self._start_worker(codes)

    # ------------------------------------------------------------------
    # 复盘
    # ------------------------------------------------------------------
    def refresh_review(self) -> None:
        day = self.cmb_day.currentText().strip()
        records = load_records(day)
        md = render_markdown(summarize(records), suggest_cuts(records), day)
        self.txt_report.setPlainText(md)

    @pyqtSlot()
    def _release_finished_worker(self):
        worker = self.sender()
        for name in ("_calendar_worker", "_worker", "_follow_worker"):
            if getattr(self, name, None) is worker:
                setattr(self, name, None)
                if name == "_worker" and getattr(self, "_exit_wait_registered", False):
                    import atexit
                    atexit.unregister(self._wait_worker_on_exit)
                    self._exit_wait_registered = False
                elif name == "_calendar_worker" and not getattr(self, "_is_closing", False):
                    self.btn_calendar.setEnabled(True)
        worker.deleteLater()
        if getattr(self, "_close_pending", False):
            self.close()

    def _active_fusion_workers(self):
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(self):
                return []
        except Exception:
            pass
        workers = []
        try:
            candidates = (getattr(self, "_calendar_worker", None), self._worker, self._follow_worker)
        except RuntimeError:
            return []
        for worker in candidates:
            if worker is None:
                continue
            try:
                if worker.isRunning():
                    workers.append(worker)
            except RuntimeError:
                continue
        return workers

    def _wait_fusion_workers_on_quit(self):
        # The Qt application owns the widgets and cannot defer their destruction
        # once the main event loop stops processing finished signals.
        try:
            self._is_closing = True
            active = self._active_fusion_workers()
        except RuntimeError:
            return
        for worker in active:
            try:
                worker.requestInterruption()
            except RuntimeError:
                pass
        for worker in active:
            try:
                worker.wait()
            except RuntimeError:
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        """Hide immediately; finalize deletion only after Qt workers finish."""
        self._is_closing = True
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_closed()
        if getattr(self, "unified_ledger_tab", None) is not None:
            try:
                self.unified_ledger_tab.save_layout_state(sync=False)
            except Exception:
                pass
        flush_options = getattr(self, "_flush_hot_pool_options", None)
        if flush_options is not None:
            flush_options()
        for table in self.findChildren(QTableWidget):
            timer = getattr(table, "_layout_flush_timer", None)
            if timer is not None and timer.isActive():
                table.save_header_state(sync=False)
        for timer in self.findChildren(QTimer):
            timer.stop()
        self._shadow_refresh_closed = True
        self._shadow_refresh_pending = self._hot_pool_poll_pending = None
        self._live_render_pending = self._live_slice_callback = None
        self._follow_pending_day = None
        if self.anim_group:
            self.anim_group.stop()
        active = self._active_fusion_workers()
        if active:
            self._close_pending = True
            _CLOSING_DIALOGS.add(self)  # Reopening may replace _INSTANCE before workers finish.
            for worker in active:
                worker.requestInterruption()
            event.ignore()
            self.hide()
            return
        self._close_pending = False
        _CLOSING_DIALOGS.discard(self)
        self._shadow_summary_cache.clear()
        self._replay_summary_cache.clear()
        self._minute_cache_pin = None
        self._result = self._hot_pool_replay_state = self._hot_pool_replay_result = None
        self._hot_pool_loaded_snapshot = self._hot_pool_poll_result = self._shadow_refresh_result = None
        self._loaded_live_rows = []
        self._hp_legacy_enricher = None
        if getattr(self, "_exit_wait_registered", False):
            import atexit
            atexit.unregister(self._wait_worker_on_exit)
            self._exit_wait_registered = False
        if hasattr(self, "_tooltip_filter") and self._tooltip_filter is not None:
            try:
                self._tooltip_filter._hide_card()
                self.removeEventFilter(self._tooltip_filter)
            except Exception:
                pass
        self._save_window_states(is_open=False)
        self._state_save_timer.stop()
        self._persist_window_states()
        global _INSTANCE
        if _INSTANCE is self:
            _INSTANCE = None
        super().closeEvent(event)


_INSTANCE: Optional[FusionLadderDialog] = None
_CLOSING_DIALOGS = set()


def open_fusion_ladder_dialog(parent_window=None) -> Optional[FusionLadderDialog]:
    """单例打开（系统级独立顶层窗口，不抢焦点，支持折叠自动弹开）。"""
    global _INSTANCE
    try:
        from PyQt6.sip import isdeleted

        if _INSTANCE is not None and not isdeleted(_INSTANCE) and not getattr(_INSTANCE, "_is_closing", False):
            if getattr(_INSTANCE, "is_hidden_state", False):
                _INSTANCE.show_normal_position()
            else:
                if _INSTANCE.isMinimized():
                    _INSTANCE.showNormal()
                else:
                    _INSTANCE.show()
                _INSTANCE.raise_()
                _INSTANCE.activateWindow()
            _INSTANCE.refresh_live()
            return _INSTANCE
    except Exception:
        _INSTANCE = None

    try:
        dlg = FusionLadderDialog(parent=parent_window)
        dlg.show()
        _INSTANCE = dlg
        return dlg
    except Exception as exc:
        logger.error(f"[open_fusion_ladder_dialog] 创建窗口失败: {exc}")
        return None


def get_open_fusion_ladder_dialog() -> Optional[FusionLadderDialog]:
    """获取当前已打开且存活的融合信号梯度监视器单例 (供 Alt+R 轮转与外部直接获取)"""
    global _INSTANCE
    if _INSTANCE is not None:
        try:
            from PyQt6.sip import isdeleted

            if not isdeleted(_INSTANCE) and _INSTANCE.isVisible():
                return _INSTANCE
        except Exception:
            pass
    return None


# -*- coding: utf-8 -*-
"""
Sector Bidding Panel v3 - 竞价及尾盘板块联动监控面板
优化：紧凑布局、表格排序、TDX/可视化器联动、窗口位置持久化
"""
from datetime import datetime
from typing import Any, Dict, List, Optional
from JohnsonUtil import LoggerFactory
from sys_utils import get_app_root
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QCheckBox,
    QDoubleSpinBox, QSpinBox, QSplitter, QListWidget, QListWidgetItem,
    QTableWidget, QTableWidgetItem, QHeaderView, QMenu,
    QGroupBox, QToolBar, QSizePolicy, QPushButton, QFrame,
    QStyledItemDelegate, QStyleOptionViewItem, QDialog, QLineEdit,
    QMessageBox, QFileDialog, QAbstractItemView, QCalendarWidget, QStyle, QComboBox
)
from PyQt6.QtCore import Qt, QTimer, QSize, QPoint, QRect, QThread, pyqtSignal, QObject, QByteArray, QDate, QEvent
from PyQt6.QtGui import QColor, QFont, QAction, QPen, QPainter, QTextCharFormat, QIntValidator
import pyqtgraph as pg
import numpy as np
import pandas as pd

from tk_gui_modules.window_mixin import WindowMixin
try:
    from bidding_momentum_detector import BiddingMomentumDetector
    from JohnsonUtil import commonTips as cct
    from JSONData import tdx_data_Day as tdd
    from JSONData import stockFilter as stf
except ImportError:
    from stock_standalone.bidding_momentum_detector import BiddingMomentumDetector
    from stock_standalone.JohnsonUtil import commonTips as cct
    from stock_standalone.JSONData import tdx_data_Day as tdd
    from stock_standalone.JSONData import stockFilter as stf
# [REMOVED] DataHubService Imports
import time
import re
import os
import json
import traceback

# [OPTIMIZE] 预编译高频正则
_RE_NON_DIGIT = re.compile(r'[^\d]')
_RE_BIDDING_DATE = re.compile(r'bidding_(\d+)')
_RE_DATE_8 = re.compile(r'(\d{8})')
_RE_QUERY_BRACKET = re.compile(r'^(.*?)\s*\((.*)\)$')
_RE_CHINESE_COND = re.compile(r'[\u4e00-\u9fa5\-]')
_RE_MACRO_COND = re.compile(r'(涨幅|现价|量比)(>=|<=|>|<|==|=)([-+]?\d*\.?\d+)')

from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE, SEARCH_HISTORY_FILE
try:
    from history_manager import quick_save_specific_history
    from query_engine_util import query_engine
except ImportError:
    from stock_standalone.history_manager import quick_save_specific_history
    from stock_standalone.query_engine_util import query_engine


logger = LoggerFactory.getLogger()

SETTINGS_SECTION = "sector_bidding_panel_persistence"



def _ascii_kline(klines: List[dict], width: int = 24, last_close: float = 0) -> str:
    """最近 N 根分钟 K 线 → 文字条形迷你图"""
    if not klines:
        return "─" * width
    closes = [float(k.get('close', 0)) for k in klines[-width:]]
    if not closes:
        return "─" * width
    
    # [NEW] 如果只有 1 根 K 线但有昨收，将昨收作为第一条，形成对比
    if len(closes) == 1 and last_close > 0:
        closes = [last_close] + closes

    mn, mx = min(closes), max(closes)
    if mx == mn:
        return "─" * len(closes)
    bars = '▁▂▃▅▇'
    return ''.join(bars[min(4, int((c - mn) / (mx - mn) * 4.99))] for c in closes)


class SearchHistoryDelegate(QStyledItemDelegate):
    """自定义委托：为 QComboBox 下拉项添加右侧删除按钮"""
    delete_clicked = pyqtSignal(int)
    
    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index):
        # 1. 绘制标准背景与文字
        super().paint(painter, option, index)
        
        # 保护常驻项
        if index.data() == "龙头":
            return
            
        # 2. 绘制右侧 'x' 按钮
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        # 计算按钮区域 (右侧 28 像素宽)
        btn_rect = self.get_btn_rect(option)
        
        # 判定状态
        is_hovered = option.state & QStyle.StateFlag.State_Selected
        
        # [NEW] 绘制微透明圆形衬底，增加点击反馈感
        if is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 68, 68, 45)) # 淡淡的珊瑚红背景
            # 按钮中心绘制圆形
            circle_r = 10
            painter.drawEllipse(btn_rect.center(), circle_r, circle_r)
        
        # [NEW] 精致化 'x' 图标
        painter.setPen(QPen(QColor("#FF4444" if is_hovered else "#929292"), 1.8))
        
        icon_margin = 9
        painter.drawLine(btn_rect.left() + icon_margin, btn_rect.top() + icon_margin,
                         btn_rect.right() - icon_margin, btn_rect.bottom() - icon_margin)
        painter.drawLine(btn_rect.right() - icon_margin, btn_rect.top() + icon_margin,
                         btn_rect.left() + icon_margin, btn_rect.bottom() - icon_margin)
        
        painter.restore()

    @staticmethod
    def get_btn_rect(option: QStyleOptionViewItem) -> QRect:
        r = option.rect
        btn_w = 28
        return QRect(r.right() - btn_w, r.top(), btn_w, r.height())

    # [REMOVED] editorEvent 交互逻辑移至 Panel 的 eventFilter 中处理以提高稳定性


class NumericTableWidgetItem(QTableWidgetItem):
    """支持数值排序的表格项"""
    def __lt__(self, other):
        if not isinstance(other, QTableWidgetItem):
            return super().__lt__(other)
        try:
            # 提取主要数值：处理 "38.5 (↑1.2)" 这种格式，只取前面的 38.5
            def get_val(item):
                text = item.text().replace('%', '').replace('+', '').strip()
                if '(' in text:
                    text = text.split('(')[0].strip()
                return float(text)
            
            return get_val(self) < get_val(other)
        except (ValueError, TypeError, IndexError):
            return super().__lt__(other)


class TrendDelegate(QStyledItemDelegate):
    """自定义委派：在单元格内绘制图形化分时走势和均价线"""
    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index):
        pdata = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(pdata, dict) or 'prices' not in pdata:
            super().paint(painter, option, index)
            return

        prices = pdata['prices']
        last_close = pdata.get('last_close', 0)
        
        if not prices and last_close <= 0:
            super().paint(painter, option, index)
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        rect = option.rect
        margin_h, margin_v = 4, 4
        draw_rect = rect.adjusted(margin_h, margin_v, -margin_h, -margin_v)
        
        display_prices = list(prices)
        if not display_prices:
            now_p = pdata.get('now_price', 0)
            if now_p <= 0:
                now_p = last_close
            
            if now_p > 0:
                display_prices = [now_p, now_p]
            else:
                painter.restore()
                return

        if len(display_prices) == 1:
            if last_close > 0:
                display_prices = [last_close] + display_prices
            else:
                display_prices = [display_prices[0], display_prices[0]]

        p_min, p_max = min(display_prices), max(display_prices)
        if last_close > 0:
            p_min, p_max = min(p_min, last_close), max(p_max, last_close)
            
        rng = p_max - p_min if p_max > p_min else p_max * 0.01
        if rng == 0: rng = 1.0
        
        def to_y(p):
            # 将价格限制在绘图区内，保留 10% 的上下缓冲
            val = (p - (p_min - rng*0.1)) / (rng * 1.2)
            return draw_rect.bottom() - val * draw_rect.height()

        # 1. 绘制昨收基准线 (蓝色虚线)
        if last_close > 0:
            y_lc = to_y(last_close)
            painter.setPen(QPen(QColor(64, 156, 255, 180), 1, Qt.PenStyle.DotLine))
            painter.drawLine(draw_rect.left(), int(y_lc), draw_rect.right(), int(y_lc))

        # 2. 绘制黄色均价线 (点划线)
        p_avg = sum(display_prices) / len(display_prices)
        y_avg = to_y(p_avg)
        painter.setPen(QPen(QColor(255, 255, 0, 150), 1, Qt.PenStyle.DashDotLine))
        painter.drawLine(draw_rect.left(), int(y_avg), draw_rect.right(), int(y_avg))

        # 3. 绘制微型成交量柱状图 (底部 25% 区域)
        vols = pdata.get('volumes', [])
        if vols:
            v_max = np.percentile(vols, 98) if len(vols) > 5 else max(vols)
            if v_max <= 0: v_max = 1.0
            v_rect = draw_rect.adjusted(0, int(draw_rect.height() * 0.75), 0, 0)
            
            v_step = v_rect.width() / max(1, len(vols) - 1) if len(vols) > 1 else v_rect.width()
            for i, v in enumerate(vols):
                vh = (v / v_max) * v_rect.height()
                vx = v_rect.left() + i * v_step
                vy = v_rect.bottom() - vh
                
                # 颜色逻辑：对应价格升降
                is_up = True
                if i > 0 and i < len(display_prices):
                    is_up = display_prices[i] >= display_prices[i-1]
                
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(255, 68, 68, 120) if is_up else QColor(68, 255, 68, 120))
                painter.drawRect(int(vx), int(vy), max(1, int(v_step - 1)), int(vh))

        # 4. 绘制价格走势线 (红/绿)
        base_ref = (last_close if last_close > 0 else display_prices[0])
        pen_color = QColor(255, 68, 68) if display_prices[-1] >= base_ref else QColor(68, 255, 68)
        painter.setPen(QPen(pen_color, 1.8))
        
        if len(display_prices) >= 2:
            step = draw_rect.width() / (len(display_prices) - 1)
            for i in range(len(display_prices) - 1):
                x1 = draw_rect.left() + i * step
                y1 = to_y(display_prices[i])
                x2 = draw_rect.left() + (i + 1) * step
                y2 = to_y(display_prices[i+1])
                painter.drawLine(QPoint(int(x1), int(y1)), QPoint(int(x2), int(y2)))
        elif len(display_prices) == 1:
            y = to_y(display_prices[0])
            painter.drawLine(draw_rect.left(), int(y), draw_rect.right(), int(y))
            
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(85, 30)



class SBCTestThread(QThread):
    """SBC 模式验证后台线程，防止 GUI 卡死"""
    finished_data = pyqtSignal(dict)
    error_occurred = pyqtSignal(str)

    def __init__(self, code: str, use_live: bool, hdf5_lock=None, extra_lines=None):
        super().__init__()
        self.code = code
        self.use_live = use_live
        self.hdf5_lock = hdf5_lock
        self.extra_lines = extra_lines

    def run(self):
        try:
            try:
                import verify_sbc_pattern
            except ImportError:
                from stock_standalone import verify_sbc_pattern
            # 调用验证函数，不开启可视化(同步弹窗)，仅返回计算结果包
            result = verify_sbc_pattern.verify_with_real_data(
                self.code, 
                use_live=self.use_live, 
                show_viz=False,
                hdf5_lock=self.hdf5_lock,
                extra_lines=self.extra_lines
            )
            if result and isinstance(result, dict):
                self.finished_data.emit(result)
            else:
                self.error_occurred.emit(f"未能获取 {self.code} 的验证数据或数据格式不正确")
        except Exception as e:
            import traceback
            error_msg = f"SBC 线程执行失败: {str(e)}"
            logger.error(f"{error_msg}\n{traceback.format_exc()}")
            self.error_occurred.emit(error_msg)


class TimeAxisItem(pg.AxisItem):
    """自定义时间轴，支持索引到时间的映射，消除非交易时段空隙"""
    def __init__(self, ts_list, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ts_list = ts_list

    def tickStrings(self, values, scale, spacing):
        ticks = []
        for v in values:
            idx = int(v)
            if 0 <= idx < len(self.ts_list):
                ts = self.ts_list[idx]
                try:
                    dt = datetime.fromtimestamp(ts)
                    # 如果跨度超过一天，显示日期；否则仅显示时间
                    if len(self.ts_list) > 240 or (self.ts_list[-1] - self.ts_list[0] > 86400):
                        ticks.append(dt.strftime('%m-%d %H:%M'))
                    else:
                        ticks.append(dt.strftime('%H:%M'))
                except Exception:
                    ticks.append("")
            else:
                ticks.append("")
        return ticks



class DetailedChartDialog(QDialog, WindowMixin):
    """双击弹出的详细分时图窗口 (带成交量、多重参考线及全量实时数据)"""
    def __init__(self, code, name, klines, meta, parent=None):
        super().__init__(parent)
        self.code_target = code # 为 WindowMixin 提供唯一标识
        self.setWindowTitle(f"📊 分时详情: {name} ({code})")
        
        # 提取附加信息 (从 meta 或 DataPublisher 获取)
        pop = meta.get('popularity', 'N/A')
        emotion = meta.get('emotion', 50.0)
        topic = meta.get('theme', 'N/A')
        last_close = meta.get('last_close', 0)
        
        # 计算当前涨跌幅
        curr_price = klines[-1].get('close', 0) if klines else 0
        pc = 0.0
        if last_close > 0 and curr_price > 0:
            pc = (curr_price - last_close) / last_close * 100
        
        self.setWindowTitle(f"📊 {name} ({code}) | 涨幅:{pc:+.2f}% | 人气:{pop} | 题材:{topic}")
        self.resize(1100, 700)
        lay = QVBoxLayout(self)
        
        # 顶部信息栏
        info_lay = QHBoxLayout()
        pc_color = '#ff4444' if pc >= 0 else '#44cc44'
        info_lbl = QLabel(
            f"<b>{name} ({code})</b> | 涨幅: <font color='{pc_color}'><b>{pc:+.2f}%</b></font> | "
            f"题材: <font color='#409cff'>{topic}</font> | 实时情绪: <font color='#ff9900'>{emotion:.1f}</font>"
        )
        info_lbl.setFont(QFont("Microsoft YaHei", 11))
        info_lay.addWidget(info_lbl)
        info_lay.addStretch()
        lay.addLayout(info_lay)
        
        # [NEW] Restore Geometry
        self._restore_geometry()
        
        # [NEW] 补全模拟 K 线逻辑：竞价或刚开盘没有分钟 K 时，至少显示一段平线
        if not klines:
            last_c = meta.get('last_close', 0)
            now_p = meta.get('now_price', last_c) 
            # 尝试获取基准时间，历史模式下使用 snapshot 时间，实时模式下使用当前时间
            parent = self.parent() if hasattr(self, 'parent') else None
            detector = getattr(parent, 'detector', None) if parent else None
            base_ts = getattr(detector, 'baseline_time', time.time()) if detector else time.time()
            if not base_ts or base_ts <= 0: base_ts = time.time()

            if now_p > 0:
                # 模拟两个点形成一条直线，使用 Unix 时间戳
                klines = [
                    {'time': base_ts - 60, 'close': now_p, 'volume': 0},
                    {'time': base_ts, 'close': now_p, 'volume': 0}
                ]
            elif last_c > 0:
                klines = [
                    {'time': base_ts - 60, 'close': last_c, 'volume': 0},
                    {'time': base_ts, 'close': last_c, 'volume': 0}
                ]
            else:
                return # 彻底没数据
        
        # [FIX] 如果只有一个点，模拟成两个点以确保护眼可见的线段
        if len(klines) == 1:
            k = klines[0]
            k_prev = k.copy()
            # 时间戳减去一分钟，如果是数值则减 60，如果是字符串则保持
            if isinstance(k_prev.get('time'), (int, float)):
                k_prev['time'] -= 60
            klines = [k_prev, k]

        # 提取数据，增强对非数字时间戳的兼容
        prices = [float(k.get('close', 0)) for k in klines]
        vols = [float(k.get('volume', 0)) for k in klines]
        
        raw_times = []
        for k in klines:
            t_val = k.get('time', 0)
            try:
                raw_times.append(float(t_val))
            except (ValueError, TypeError):
                # 如果依然是字符串格式，尝试 fallback (虽然上面已修复，但此处做二重保险)
                raw_times.append(time.time())
        times = list(range(len(prices)))
        
        # 使用自定义时间轴 (传入原始时间序列)
        self.pw = pg.PlotWidget(
            title=f"分时走势与成交量 (样本数:{len(klines)})",
            axisItems={'bottom': TimeAxisItem(ts_list=raw_times, orientation='bottom')}
        )
        self.pw.setBackground('#0d1b2a')
        self.pw.showGrid(x=True, y=True, alpha=0.3)
        lay.addWidget(self.pw)
        
        # 存储初始数据和元信息
        self.meta = meta
        self.name = name
        self._current_klines_len = 0
        
        # 初始渲染
        self._render_chart(klines)
        
        # [NEW] Restore Geometry
        self._restore_geometry()
        
        # [NEW] 动态定时刷新
        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self.update_live_data)
        
        # 使用配置中的刷新间隔 (s -> ms)
        try:
            interval = float(getattr(cct.CFG, 'duration_sleep_time', 30.0))
            if interval < 30.0: interval = 30.0
        except:
            interval = 30.0
        self._refresh_timer.start(int(interval * 1000)) 

    def _render_chart(self, klines):
        """核心渲染逻辑，支持重用"""
        if not klines: return
        self._current_klines_len = len(klines)
        
        # 清理旧图形
        self.pw.clear()
        
        # 提取数据
        prices = [float(k.get('close', 0)) for k in klines]
        vols = [float(k.get('volume', k.get('vol', 0))) for k in klines]
        
        raw_times = []
        for k in klines:
            t_val = k.get('time', 0)
            try:
                raw_times.append(float(t_val))
            except (ValueError, TypeError):
                raw_times.append(time.time())
        times = list(range(len(prices)))
        
        # 更新时间轴
        axis_bottom = self.pw.getAxis('bottom')
        if hasattr(axis_bottom, 'ts_list'):
            axis_bottom.ts_list = raw_times
        
        last_close = self.meta.get('last_close', 0)
        high_day = self.meta.get('high_day', 0)
        low_day = self.meta.get('low_day', 0)
        last_high = self.meta.get('last_high', 0)
        last_low = self.meta.get('last_low', 0)

        # 比例与美化优化：Y轴范围
        y_min = min(prices) if prices else 0
        y_max = max(prices) if prices else 0
        if high_day > 0: y_max = max(y_max, high_day)
        if low_day > 0: y_min = min(y_min, low_day)
        if last_close > 0:
            y_min = min(y_min, last_close)
            y_max = max(y_max, last_close)
        
        if y_max > y_min:
            padding = (y_max - y_min) * 0.1
        else:
            padding = y_min * 0.05 if y_min > 0 else 1.0
        self.pw.setYRange(y_min - padding, y_max + padding, padding=0)
        
        # 1. 昨收/昨日最高/最低参考线
        if last_close > 0:
            inf_lc = pg.InfiniteLine(pos=last_close, angle=0, pen=pg.mkPen('#409cff', width=1, style=Qt.PenStyle.DashLine), 
                                     label="昨收 {value:.2f}", labelOpts={'position': 0.9, 'color': '#409cff'})
            self.pw.addItem(inf_lc)
        
        if last_high > 0 and last_high != last_close:
            inf_lh = pg.InfiniteLine(pos=last_high, angle=0, pen=pg.mkPen('#ff4444', width=0.8, style=Qt.PenStyle.DotLine), 
                                     label="昨高", labelOpts={'position': 0.8})
            self.pw.addItem(inf_lh)
            
        if last_low > 0 and last_low != last_close:
            inf_ll = pg.InfiniteLine(pos=last_low, angle=0, pen=pg.mkPen('#44cc44', width=0.8, style=Qt.PenStyle.DotLine), 
                                     label="昨低", labelOpts={'position': 0.8})
            self.pw.addItem(inf_ll)

        # 2. 今日最高/最低实线
        if high_day > 0:
            inf_hi = pg.InfiniteLine(pos=high_day, angle=0, pen=pg.mkPen('#ff4444', width=1.2, style=Qt.PenStyle.SolidLine), 
                                     label="今高", labelOpts={'position': 0.7})
            self.pw.addItem(inf_hi)
        if low_day > 0:
            inf_lo = pg.InfiniteLine(pos=low_day, angle=0, pen=pg.mkPen('#44cc44', width=1.2, style=Qt.PenStyle.SolidLine), 
                                     label="今低", labelOpts={'position': 0.7})
            self.pw.addItem(inf_lo)

        # 3. 价格曲线
        p_color = '#FF4444' if (last_close > 0 and prices[-1] >= last_close) or (prices[-1] >= prices[0]) else '#44CC44'
        self.pw.plot(times, prices, pen=pg.mkPen(p_color, width=3), name="价格")
        
        # 均价线 (金黄色虚线)
        avg_price = np.cumsum(prices, dtype=float) / np.arange(1, len(prices) + 1)
        self.pw.plot(times, avg_price, pen=pg.mkPen('#FFFF00', width=1.5, style=Qt.PenStyle.DashLine), name="均价")
        
        # 4. 成交量 (在主图下方叠加，自动缩放)
        if vols and len(prices) > 0:
            prices_np = np.array(prices)
            vols_np = np.array(vols)
            
            p_min_real, p_max_real = np.min(prices_np), np.max(prices_np)
            price_range = (p_max_real - p_min_real) if p_max_real > p_min_real else p_max_real * 0.05
            if price_range <= 0: price_range = 1.0
            
            # 使用 99 分位数或最大值
            v_max = np.percentile(vols_np, 99) if len(vols_np) > 10 else np.max(vols_np)
            if v_max <= 0: v_max = 1
            v_scale = (price_range * 0.2) / v_max

            brushes = []
            pens = []
            for i in range(len(times)):
                is_up = prices[i] >= prices[i-1] if i > 0 else prices[i] >= (last_close if last_close > 0 else prices[0])
                c = '#FF4444' if is_up else '#44CC44'
                brushes.append(pg.mkBrush(c))
                pens.append(pg.mkPen(c, width=0.5))
            
            v_bars = pg.BarGraphItem(x=times, height=vols_np * v_scale, width=0.7, brushes=brushes, pens=pens)
            v_bars.setPos(0, y_min - price_range * 0.05) 
            self.pw.addItem(v_bars)

    def update_live_data(self):
        """保持详情弹窗动态更新"""
        try:
            parent = self.parent()
            if not parent or not hasattr(parent, 'detector'): return
            ts = parent.detector._tick_series.get(self.code_target)
            if not ts or not ts.klines: return
            new_klines = list(ts.klines)
            if len(new_klines) > self._current_klines_len:
                self._render_chart(new_klines)
                last_c = self.meta.get('last_close', 0)
                curr_p = new_klines[-1].get('close', 0)
                if last_c > 0:
                    pc = (curr_p - last_c) / last_c * 100
                    self.setWindowTitle(f"📊 {self.name} ({self.code_target}) | 实时涨幅:{pc:+.2f}%")
        except Exception as e:
            logger.debug(f"[DetailDialog] Refresh failed: {e}")

    # ── [FIX] Persistence Support (DetailedChartDialog) ───────────────
    def _get_config_key(self):
        return self.__class__.__name__

    def _restore_geometry(self):
        try:
            if not os.path.exists(WINDOW_CONFIG_FILE): return
            with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                config = json.load(f)
            data = config.get(self._get_config_key(), {})
            geom_hex = data.get("geometry")
            if geom_hex:
                self.restoreGeometry(QByteArray.fromHex(geom_hex.encode('ascii')))
        except Exception: pass

    def _save_geometry(self):
        """保存详细图表窗口几何信息 (原子化+DPI适配)"""
        try:
            scale = self._get_dpi_scale_factor()
            config_file_path = self._get_config_file_path(WINDOW_CONFIG_FILE, scale)
            
            config = {}
            if os.path.exists(config_file_path):
                try:
                    with open(config_file_path, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                except: pass
            
            key = self._get_config_key()
            if key not in config: config[key] = {}
            
            geometry_hex = bytes(self.saveGeometry().toHex().data()).decode('ascii')
            # 变化检查
            if config[key].get("geometry") == geometry_hex:
                return
                
            config[key]["geometry"] = geometry_hex
            config[key]["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            
            tmp_file = config_file_path + ".tmp"
            try:
                with open(tmp_file, 'w', encoding='utf-8') as f:
                    json.dump(config, f, ensure_ascii=False, indent=4)
                os.replace(tmp_file, config_file_path)
            except Exception as e:
                logger.error(f"DetailedChartDialog save failed: {e}")
                if os.path.exists(tmp_file): os.remove(tmp_file)
        except Exception: pass


    def closeEvent(self, event):
        self._save_geometry()
        super().closeEvent(event)


class HistoricalTrackerWorker(QThread):
    """异步多日追踪工作线程：聚合历史异动并分析板块龙头的‘强弱链接’"""
    finished = pyqtSignal(list)
    progress = pyqtSignal(str)

    def __init__(self, snapshot_paths, realtime_service):
        super().__init__()
        self.snapshot_paths = snapshot_paths
        self.realtime_service = realtime_service

    def run(self):
        try:
            all_candidate_dict = {} # code -> data
            sector_stats = {}       # name -> {hits, codes}
            
            # STEP 1: 聚合历史快照中的异动个股
            for path in self.snapshot_paths:
                match = _RE_BIDDING_DATE.search(os.path.basename(path))
                date_str = match.group(1) if match else "Unknown"
                self.progress.emit(f"📁 聚合 {date_str} 的竞价快照...")
                
                temp_detector = BiddingMomentumDetector(realtime_service=self.realtime_service, simulation_mode=True)
                if not temp_detector.load_from_snapshot(path): continue

                for code, snap in temp_detector._global_snap_cache.items():
                    if snap.get('score', 0) >= 3.6 or snap.get('pct', 0) > 8.5:
                        sn = snap.get('sector', 'N/A')
                        if sn not in sector_stats: sector_stats[sn] = {'hits': 0, 'codes': set()}
                        sector_stats[sn]['hits'] += 1
                        sector_stats[sn]['codes'].add(code)
                        
                        if code not in all_candidate_dict:
                            p_val = float(snap.get('price', 0.0))
                            all_candidate_dict[code] = {
                                'code': code, 'name': snap.get('name', code), 'sector': sn,
                                'hist_hits': 1, 'hist_scores': {date_str: snap.get('score', 0)},
                                'hist_price': p_val,
                                'curr_price': p_val, # 默认将最近（最新）一日的快照价格作为现价兜底
                                'roi': 0.0, 
                                'curr_score': float(snap.get('score', 0.0)), # 默认将最近一日的 score 作为当前分兜底
                                'momentum': float(snap.get('pct', 0.0)), # 默认将最近一日的涨幅作为动能兜底
                                'pattern': '--', 'label': '', 'is_main': False, 'klines': [],
                                'potential_score': 0.0, 'meta': snap
                            }
                        else:
                            all_candidate_dict[code]['hist_hits'] += 1
                            all_candidate_dict[code]['hist_scores'][date_str] = snap.get('score', 0)
                            # [FIX] 持续更新基准价。由于遍历顺序是从新到旧，最终会保留最早（最旧）一天的价格作为基准
                            p = float(snap.get('price', 0.0))
                            if p > 0:
                                all_candidate_dict[code]['hist_price'] = p

            # STEP 2: 深度刷新实时行情并执行“重点”判定
            all_codes = list(all_candidate_dict.keys())
            self.progress.emit(f"📡 深度扫描 {len(all_codes)} 只历史强势股的实时强度...")
            
            for code in all_codes:
                item = all_candidate_dict[code]
                if self.realtime_service:
                    klines = self.realtime_service.kline_cache.get_klines(code, n=120)
                    if klines:
                        item['klines'] = klines
                        item['curr_price'] = klines[-1].get('close', 0.0)
                        p_start = klines[-20].get('close', item['curr_price']) if len(klines) >= 20 else klines[0].get('close', item['curr_price'])
                        item['momentum'] = (item['curr_price'] / p_start - 1) * 100 if p_start > 0 else 0
                        item['curr_score'] = self.realtime_service.emotion_tracker.get_score(code)
                    
                    if item['hist_price'] <= 0 and klines:
                        item['hist_price'] = float(klines[0].get('close', 0))
                    if item['sector'] == 'N/A' or not item['sector']:
                        e_data = self.realtime_service.get_55188_data(code)
                        if e_data: item['sector'] = e_data.get('theme_name', e_data.get('concept', 'N/A'))
                
                # 计算 ROI (独立于 realtime_service 的有无，确保始终有正确的周期追踪回报)
                if item['hist_price'] > 0 and item['curr_price'] > 0:
                    item['roi'] = (item['curr_price'] / item['hist_price'] - 1) * 100

            # STEP 3: 板块效应与龙、一致性判定
            results = list(all_candidate_dict.values())
            sector_leaders = {}
            for item in results:
                p_score = item['curr_score'] * 0.4 + item['hist_hits'] * 12.0 + item['momentum'] * 2.5
                if 2.0 < item['roi'] < 10.0: p_score += 15
                item['potential_score'] = p_score
                s = item['sector']
                if s not in sector_leaders or p_score > all_candidate_dict[sector_leaders[s]]['potential_score']:
                    sector_leaders[s] = item['code']

            for item in results:
                s = item['sector']
                is_leader = (item['code'] == sector_leaders.get(s))
                phase = "震荡蓄势"
                if is_leader:
                    item['label'] = "🏆"
                    if item['momentum'] > 1.0: phase = "强势加速"
                    elif item['momentum'] < -0.8: phase = "龙头分歧/炸板"
                else:
                    item['label'] = "📌"
                    l_code = sector_leaders.get(s)
                    l_mom = all_candidate_dict[l_code]['momentum'] if l_code else 0
                    if l_mom > 0.8 and item['momentum'] > 0.5: phase = "板块共振一致"
                    elif l_mom < -1.0 and item['momentum'] > 0.3: phase = "逆势补涨"
                    elif l_mom < -1.0: phase = "板块集体退潮"
                
                if item['roi'] < -5 and item['momentum'] > 0.5 and item['hist_hits'] >= 3:
                    phase = "核心龙回头"
                    item['potential_score'] += 20
                item['pattern'] = f"[{s}] {phase}"
                if is_leader or "共振" in phase or "加速" in phase:
                    item['potential_score'] += 15
                    item['is_main'] = True

            results.sort(key=lambda x: x['potential_score'], reverse=True)
            self.finished.emit(results)
        except Exception as e:
            logger.error(f"HistoricalTracker Error: {e}")
            self.progress.emit(f"❌ 分析出错: {str(e)}")


class HistoricalTrackerDialog(QDialog, WindowMixin):
    """历史多日追踪对比窗口 (增强型：支持键盘上下联动)"""
    def __init__(self, all_snap_paths, realtime_service, parent=None):
        super().__init__(parent)
        self.all_snap_paths = all_snap_paths
        self.realtime_service = realtime_service
        self.detector = getattr(parent, 'detector', None)
        self.code_target = "multi_day_track"
        self._all_results = []
        self._is_populating = False
        
        self.setWindowTitle("🔍 最近多日强势股自动追踪对比")
        self.resize(1280, 800)
        self._init_ui()
        self._restore_geometry()
        self._start_analysis(3)

    def _init_ui(self):
        lay = QVBoxLayout(self)
        tool_lay = QHBoxLayout()
        tool_lay.addWidget(QLabel("📅 分析多日:"))
        self.spin_days = QSpinBox()
        self.spin_days.setRange(1, min(60, len(self.all_snap_paths)))
        self.spin_days.setValue(3)
        self.spin_days.setFixedWidth(50)
        tool_lay.addWidget(self.spin_days)
        
        self.btn_reanalyze = QPushButton("🚀 刷新追踪")
        self.btn_reanalyze.setStyleSheet("background-color: #2c3e50; color: white; padding: 4px 10px; font-weight: bold;")
        self.btn_reanalyze.clicked.connect(lambda: self._start_analysis(self.spin_days.value()))
        tool_lay.addWidget(self.btn_reanalyze)
        tool_lay.addStretch()
        
        self.status_bar = QLabel("🚀 准备就绪")
        self.status_bar.setStyleSheet("color: #ff9900; font-weight: bold;")
        tool_lay.addWidget(self.status_bar)
        lay.addLayout(tool_lay)
        
        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels(['代码', '名称', '命中次数', '所属板块', '分值(历史)', '分值(当前)', '追踪基准', '现价', 'ROI', '形态/效应'])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        # [NEW] 排序后自动滚动到顶部
        self.table.horizontalHeader().sortIndicatorChanged.connect(lambda: self.table.scrollToTop())
        self.table.horizontalHeader().setSectionResizeMode(9, QHeaderView.ResizeMode.Stretch)
        
        self.table.cellClicked.connect(self._on_row_clicked)
        self.table.cellDoubleClicked.connect(self._on_row_dblclick)
        self.table.currentItemChanged.connect(self._on_current_changed)
        lay.addWidget(self.table)
        
        btm_lay = QHBoxLayout()
        tip = QLabel("💡 提示：🏆龙头 📌跟随。支持键盘 ↑ ↓ 联动主面板。")
        tip.setStyleSheet("color: #888; font-style: italic;")
        btm_lay.addWidget(tip)
        # [NEW] 龙头竞赛开关
        self.cb_dragon_race = QCheckBox("龙头竞赛")
        self.cb_dragon_race.setChecked(getattr(self.detector, 'use_dragon_race', False))
        self.cb_dragon_race.toggled.connect(self._on_dragon_race_toggled)
        self.cb_dragon_race.setStyleSheet("color: #aad4ff; font-weight: bold;")
        btm_lay.addWidget(self.cb_dragon_race)

        btm_lay.addStretch()
        
        self.btn_rearrange = QPushButton("🔳 铺满窗口")
        self.btn_rearrange.clicked.connect(self._on_rearrange_clicked)
        btm_lay.addWidget(self.btn_rearrange)
        lay.addLayout(btm_lay)

    def _start_analysis(self, days: int):
        target_snaps = self.all_snap_paths[:days]
        self.status_bar.setText(f"⏳ 正在聚合板块效应与强弱链接...")
        self.btn_reanalyze.setEnabled(False)
        self.worker = HistoricalTrackerWorker(target_snaps, self.realtime_service)
        self.worker.finished.connect(self._on_data_ready)
        self.worker.progress.connect(lambda t: self.status_bar.setText(t))
        self.worker.start()

    def _on_data_ready(self, data):
        self._all_results = data
        self._is_populating = True
        self.status_bar.setText(f"✅ 完成！精选 {len(data)} 只种子股。")
        self.btn_reanalyze.setEnabled(True)
        self.table.setUpdatesEnabled(False)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        for i, item in enumerate(data):
            self.table.insertRow(i)
            code, label = item['code'], item.get('label', '')
            c_item = QTableWidgetItem(f"{label}{code}")
            if label == "🏆": c_item.setForeground(QColor("#FF4444")); f = c_item.font(); f.setBold(True); c_item.setFont(f)
            self.table.setItem(i, 0, c_item)
            self.table.setItem(i, 1, QTableWidgetItem(item.get('name', '--')))
            hit_item = NumericTableWidgetItem(str(item['hist_hits']))
            hit_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if item['hist_hits'] >= 3: hit_item.setForeground(QColor("#FFCC00"))
            self.table.setItem(i, 2, hit_item)
            self.table.setItem(i, 3, QTableWidgetItem(item.get('sector', 'N/A')))
            
            # [RESTORED] Column 4: History Score (Most Recent)
            scores = item.get('hist_scores', {})
            last_date = sorted(scores.keys())[-1] if scores else "?"
            h_score = scores.get(last_date, 0.0)
            self.table.setItem(i, 4, NumericTableWidgetItem(f"{h_score:.1f}"))
            
            self.table.setItem(i, 5, NumericTableWidgetItem(f"{item['curr_score']:.1f}"))
            self.table.setItem(i, 6, NumericTableWidgetItem(f"{item['hist_price']:.2f}"))
            self.table.setItem(i, 7, NumericTableWidgetItem(f"{item['curr_price']:.2f}"))
            roi = item['roi']
            roi_item = NumericTableWidgetItem(f"{roi:+.2f}%")
            if roi > 0: roi_item.setForeground(QColor("#FF4444"))
            elif roi < 0: roi_item.setForeground(QColor("#44CC44"))
            self.table.setItem(i, 8, roi_item)
            pat_item = QTableWidgetItem(item['pattern'])
            if item['is_main']: pat_item.setForeground(QColor("#FF9900"))
            self.table.setItem(i, 9, pat_item)
        self.table.setSortingEnabled(True)
        self.table.setUpdatesEnabled(True)
        self.table.sortItems(2, Qt.SortOrder.DescendingOrder)
        self._is_populating = False

    def _on_current_changed(self, current, previous):
        if self._is_populating or not current or not self.table.hasFocus(): return
        item = self.table.item(current.row(), 0)
        if item:
            code = _RE_NON_DIGIT.sub('', item.text())
            # [SAFE] Use a timer that is property managed
            if not hasattr(self, '_link_timer'):
                self._link_timer = QTimer(self)
                self._link_timer.setSingleShot(True)
                self._link_timer.timeout.connect(self._exec_delayed_link)
            
            self._pending_link_code = code
            self._link_timer.start(50)

    def _exec_delayed_link(self):
        """执行延迟代码联动"""
        try:
            if hasattr(self, '_pending_link_code') and self.parent():
                self.parent()._link_code(self._pending_link_code, focus_widget=self.table)
        except RuntimeError: pass

    def _on_row_clicked(self, row, col):
        if col > 1: return
        item = self.table.item(row, 0)
        if item:
            code = re.sub(r'[^\d]', '', item.text())
            self.parent()._link_code(code, focus_widget=self.table)

    def _on_row_dblclick(self, row, col):
        item = self.table.item(row, 0)
        if not item: return
        code = re.sub(r'[^\d]', '', item.text())
        target = next((d for d in self._all_results if d['code'] == code), None)
        if target:
            meta = target.get('meta', {}).copy()
            meta.update({'last_close': target.get('hist_price', 0.0), 'theme': target.get('sector', 'N/A')})
            dialog = DetailedChartDialog(target['code'], target['name'], target['klines'], meta, self)
            dialog.exec()

    def _on_rearrange_clicked(self):
        if self.parent() and hasattr(self.parent(), '_on_rearrange_clicked'):
            self.parent()._on_rearrange_clicked()

    # ── [FIX] Persistence Support (HistoricalTrackerDialog) ──────────
    def _get_config_key(self):
        return self.__class__.__name__

    def _restore_geometry(self):
        try:
            if not os.path.exists(WINDOW_CONFIG_FILE): return
            with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                config = json.load(f)
            data = config.get(self._get_config_key(), {})
            geom_hex = data.get("geometry")
            if geom_hex:
                self.restoreGeometry(QByteArray.fromHex(geom_hex.encode('ascii')))
        except Exception: pass

    def _save_geometry(self):
        """保存板块详情窗口几何信息 (原子化+DPI适配)"""
        try:
            scale = self._get_dpi_scale_factor()
            config_file_path = self._get_config_file_path(WINDOW_CONFIG_FILE, scale)
            
            config = {}
            if os.path.exists(config_file_path):
                try:
                    with open(config_file_path, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                except: pass
            
            key = self._get_config_key()
            if key not in config: config[key] = {}
            
            geometry_hex = bytes(self.saveGeometry().toHex().data()).decode('ascii')
            # 变化检查
            if config[key].get("geometry") == geometry_hex:
                return

            config[key]["geometry"] = geometry_hex
            config[key]["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            
            tmp_file = config_file_path + ".tmp"
            try:
                with open(tmp_file, 'w', encoding='utf-8') as f:
                    json.dump(config, f, ensure_ascii=False, indent=4)
                os.replace(tmp_file, config_file_path)
            except Exception as e:
                logger.error(f"SectorDetailDialog save failed: {e}")
                if os.path.exists(tmp_file): os.remove(tmp_file)
        except Exception: pass


    def closeEvent(self, event):
        self._save_geometry()
        super().closeEvent(event)

    def _on_dragon_race_toggled(self, checked):
        """同步龙头竞赛设置到主面板与检测器"""
        parent = self.parent()
        if parent and hasattr(parent, 'cb_dragon_race'):
            # blockSignals 禁止递归刷新
            parent.cb_dragon_race.blockSignals(True)
            parent.cb_dragon_race.setChecked(checked)
            parent.cb_dragon_race.blockSignals(False)
            
            # 手动调用父类的逻辑 slot 以执行实际的 detector 切换和刷新
            if hasattr(parent, '_on_dragon_race_toggled'):
                parent._on_dragon_race_toggled(checked)
        elif self.detector:
            self.detector.use_dragon_race = checked
            if hasattr(self.detector, 'reconstruct_all_from_cache'):
                self.detector.reconstruct_all_from_cache()



class SnapshotCalendarDialog(QDialog):
    """日历模式快照选择器 - 增强体验，红色显示有数据的日期"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📅 历史复盘日期选择")
        self.resize(380, 480)
        
        self.selected_file = None
        # 统一路径获取方式
        self.snapshots_dir = os.path.join(cct.get_app_root(), "snapshots")
        
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)
        
        tip_lbl = QLabel("💡 红色字体日期代表已有快照文件")
        tip_lbl.setStyleSheet("color: #aad4ff; font-weight: bold; background: #2a3a4a; padding: 5px; border-radius: 4px;")
        lay.addWidget(tip_lbl)
        
        self.calendar = QCalendarWidget()
        # 🚀 [FIX] 交易日智能判定：如果是交易日则用今天，否则用上个交易日
        if not cct.get_trade_date_status():
            last_trade_date = cct.get_last_trade_date() 
            if last_trade_date:
                # 注意：cct.get_last_trade_date 返回格式通常为 %Y-%m-%d
                qdate = QDate.fromString(last_trade_date, "yyyy-MM-dd")
                if qdate.isValid():
                    self.calendar.setSelectedDate(qdate)

        self.calendar.setGridVisible(False)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)

        # 【最终强效修复：覆盖所有星期表头格式】
        # 这种方式优先级最高，能绕过任何系统的 QSS 限制
        header_fmt = QTextCharFormat()
        header_fmt.setForeground(QColor("#90caf9")) #⭐ 淡天蓝色，高亮且护眼
        header_fmt.setBackground(QColor("#2b2b2b"))
        f = header_fmt.font()
        f.setBold(True)
        header_fmt.setFont(f)

        for day in [
            Qt.DayOfWeek.Monday, Qt.DayOfWeek.Tuesday, Qt.DayOfWeek.Wednesday,
            Qt.DayOfWeek.Thursday, Qt.DayOfWeek.Friday, Qt.DayOfWeek.Saturday,
            Qt.DayOfWeek.Sunday
        ]:
            self.calendar.setWeekdayTextFormat(day, header_fmt)

        # 调色板兜底：强制背景为深色
        pal = self.calendar.palette()
        dark_color = QColor("#2b2b2b")
        pal.setColor(pal.ColorRole.Window, dark_color)
        pal.setColor(pal.ColorRole.Base, dark_color)
        pal.setColor(pal.ColorRole.Button, dark_color)
        pal.setColor(pal.ColorRole.ButtonText, QColor("#90caf9"))
        self.calendar.setPalette(pal)

        # 样式表全局覆盖
        self.calendar.setStyleSheet("""
            QCalendarWidget { background: #2b2b2b; color: #dddddd; }
            QCalendarWidget QWidget#qt_calendar_navigationbar { background: #333333; }
            QCalendarWidget QToolButton { color: #00ff88; font-weight: bold; background: transparent; padding: 5px; }
            /* 针对表格格子的核心样式 */
            QCalendarWidget QAbstractItemView {
                background: #2b2b2b;
                color: #dddddd;
                selection-background-color: #409cff;
                selection-color: white;
            }
        """)
        
        # 初始标记
        self._highlight_snapshot_dates()
        
        # 当月份或日期改变时刷新标记或状态
        self.calendar.currentPageChanged.connect(self._highlight_snapshot_dates)
        self.calendar.selectionChanged.connect(self._on_selection_changed)
        # 【新增：双击日期或回车支持快速加载】
        self.calendar.activated.connect(self._on_calendar_activated)
        
        lay.addWidget(self.calendar)
        
        self.info_lbl = QLabel("请从日历中选择日期...")
        self.info_lbl.setStyleSheet("color: #888; font-style: italic; padding: 5px;")
        self.info_lbl.setWordWrap(True)
        lay.addWidget(self.info_lbl)
        
        btn_lay = QHBoxLayout()
        
        # [NEW] 手动选择文件按钮
        self.btn_browse = QPushButton("📁 浏览文件...")
        self.btn_browse.setFixedHeight(35)
        self.btn_browse.setToolTip("手动选择特定的 .json.gz 快照文件")
        self.btn_browse.clicked.connect(self._on_browse_clicked)
        btn_lay.addWidget(self.btn_browse)
        
        btn_lay.addStretch()
        
        self.btn_ok = QPushButton("🚀 确认加载")
        self.btn_ok.setEnabled(False)
        self.btn_ok.setFixedHeight(35)
        self.btn_ok.setStyleSheet("background-color: #2a3a4a; color: #00ff88; font-weight: bold;")
        self.btn_ok.clicked.connect(self.accept)
        
        btn_cancel = QPushButton("取消")
        btn_cancel.setFixedHeight(35)
        btn_cancel.clicked.connect(self.reject)
        
        btn_lay.addWidget(btn_cancel)
        btn_lay.addWidget(self.btn_ok)
        lay.addLayout(btn_lay)
        
        # 如果当前已经选了日期，触发一下检查
        self._on_selection_changed()
        
    def _highlight_snapshot_dates(self):
        """遍历快照目录，并在日历上标红有快照的日期"""
        if not os.path.exists(self.snapshots_dir):
            return
            
        fmt = QTextCharFormat()
        # 现实红色 (Display Red)
        fmt.setForeground(QColor("#FF4444")) 
        f = fmt.font()
        f.setBold(True)
        f.setUnderline(True)
        fmt.setFont(f)
        
        # 获取所有快照文件名并提取日期
        try:
            files = os.listdir(self.snapshots_dir)
            for f_name in files:
                if f_name.startswith("bidding_") and f_name.endswith(".json.gz"):
                    match = _RE_BIDDING_DATE.search(f_name)
                    if match:
                        date_str = match.group(1) 
                        qdate = QDate.fromString(date_str, "yyyyMMdd")
                        if qdate.isValid():
                            self.calendar.setDateTextFormat(qdate, fmt)
        except Exception as e:
            logger.debug(f"[Calendar] Highlight error: {e}")

    def _on_selection_changed(self):
        qdate = self.calendar.selectedDate()
        date_str = qdate.toString("yyyyMMdd")
        fname = f"bidding_{date_str}.json.gz"
        fpath = os.path.join(self.snapshots_dir, fname)
        
        if os.path.exists(fpath):
            self.selected_file = fpath
            self.info_lbl.setText(f"✅ 已选中: {fname}\n可以加载该日期的历史快照。")
            self.info_lbl.setStyleSheet("color: #00ff88; font-weight: bold; background: #1a2a1a; border-radius: 3px;")
            self.btn_ok.setEnabled(True)
            self.btn_ok.setStyleSheet("background-color: #1a3a1a; color: #00ff88; font-weight: bold; border: 1px solid #00ff88;")
        else:
            self.selected_file = None
            self.info_lbl.setText(f"❌ 日期 {date_str} 暂无快照文件。\n请选择标记为红色的日期。")
            self.info_lbl.setStyleSheet("color: #FF4444; background: #2a1a1a; border-radius: 3px;")
            self.btn_ok.setEnabled(False)
            self.btn_ok.setStyleSheet("background-color: #222; color: #555;")

    def _on_calendar_activated(self, qdate):
        """处理双击或回车：如果有数据则直接加载"""
        self._on_selection_changed()
        if self.btn_ok.isEnabled() and self.selected_file:
            self.accept()

    def _on_browse_clicked(self):
        """手动浏览文件系统选择快照"""
        # 统一路径获取方式
        start_dir = self.snapshots_dir
        if not os.path.exists(start_dir):
            try:
                os.makedirs(start_dir, exist_ok=True)
            except:
                start_dir = get_app_root()
            
        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择历史快照文件", start_dir, "快照文件 (*.json.gz);;所有文件 (*.*)"
        )
        if file_path:
            self.selected_file = file_path
            self.accept()


from queue import Queue, Empty
import time
import threading
import traceback

from PyQt6.QtCore import (
    QThread,
    pyqtSignal,
    Qt,
)

# =============================================================================
# 🚀 Production Grade DataProcessWorker
# -----------------------------------------------------------------------------
# 特性：
# 1. 使用 QThread（兼容 PyQt6 / Nuitka Onefile）
# 2. 分片计算（防止长时间霸占 GIL）
# 3. 动态 Yield（避免 UI 假死）
# 4. Queue 防堆积
# 5. Emit 节流
# 6. Logging 节流
# 7. 安全退出
# 8. 极端异常保护
# =============================================================================

class DataProcessWorker(QThread):

    # UI 更新信号
    data_updated = pyqtSignal(object)

    # Worker 停止信号
    stopped = pyqtSignal()

    def __init__(self, detector, score_in_worker=True):
        super().__init__()

        self.setObjectName("DataProcessWorker")

        self.detector = detector
        self.score_in_worker = bool(score_in_worker)

        # =========================================================================
        # Queue
        # =========================================================================
        self.df_queue = Queue(maxsize=3)
        self.force_queue = Queue(maxsize=1)

        # =========================================================================
        # Runtime Flags
        # =========================================================================
        self._is_running = True

        # =========================================================================
        # 节流控制
        # =========================================================================
        self._last_emit_ts = 0.0
        self._last_error_log_ts = 0.0
        self._score_request_count = 0

        # =========================================================================
        # Emit 最小间隔（秒）
        # 避免 Qt Event Queue 爆炸
        # =========================================================================
        self.emit_interval = 0.15

        # =========================================================================
        # 分片大小
        # 建议：
        # 50~150 最稳定
        # =========================================================================
        self.chunk_size = 100

        # =========================================================================
        # 单批次处理后 Yield 时间
        # =========================================================================
        self.chunk_sleep = 0.001

        # =========================================================================
        # Worker 空闲 Sleep
        # =========================================================================
        self.idle_sleep = 0.05

        # =========================================================================
        # 高负载 Sleep
        # =========================================================================
        self.busy_sleep = 0.02
        self._wake_event = threading.Event()

    # =========================================================================
    # Public APIs
    # =========================================================================

    def stop(self):
        self._is_running = False
        ev = getattr(self, "_wake_event", None)
        if ev is not None:
            ev.set()

    def add_data(self, df, score_requested=False, force_score=False):

        # 防止 Queue 无限堆积
        while self.df_queue.qsize() >= 2:
            try:
                stale = self.df_queue.get_nowait()
                if isinstance(stale, tuple) and len(stale) == 3:
                    _, stale_score, stale_force = stale
                    score_requested = score_requested or stale_score
                    force_score = force_score or stale_force
            except Exception:
                break

        try:
            self.df_queue.put_nowait((df, score_requested, force_score))
            ev = getattr(self, "_wake_event", None)
            if ev is not None:
                ev.set()
            return True
        except Exception:
            return False

    def trigger_recalc(self):

        # 保证只保留一个 force 信号
        while not self.force_queue.empty():
            try:
                self.force_queue.get_nowait()
            except Exception:
                break

        try:
            self.force_queue.put_nowait(True)
            ev = getattr(self, "_wake_event", None)
            if ev is not None:
                ev.set()
        except Exception:
            pass

    # =========================================================================
    # Thread Entry
    # =========================================================================

    def run(self):

        try:

            self._safe_log_info(
                "🚀 [Worker] QThread started."
            )

            # 延迟初始化
            self._background_init()

            # 主循环
            self._main_loop()

        except Exception:

            self._safe_log_error(
                "[Worker] Fatal thread crash:\n"
                + traceback.format_exc()
            )

        finally:

            self._safe_log_info(
                "🏁 [Worker] Thread exited safely."
            )

            try:
                self.stopped.emit()
            except Exception:
                pass

    # =========================================================================
    # Background Init
    # =========================================================================

    def _background_init(self):

        try:

            # 复用全局恢复任务，禁止再次在主进程解压并构建完整会话。
            ready = threading.Event()
            self.detector.ensure_data_ready_async(on_ready_callback=ready.set)
            while self._is_running:
                if ready.wait(0.05):
                    self._safe_log_info("✅ [Worker] Shared detector loading completed.")
                    return
                if not getattr(self.detector, '_loading_in_progress', False):
                    self._safe_log_warning("[Worker] Detector restore failed; continuing with live data.")
                    return

        except Exception:

            self._safe_log_error(
                "[Worker] Background init failed:\n"
                + traceback.format_exc()
            )

    # =========================================================================
    # Main Loop
    # =========================================================================

    def _main_loop(self):

        while self._is_running:

            ev = getattr(self, "_wake_event", None)
            if ev is not None:
                ev.clear()
            has_work = False


            try:

                # ================================================================
                # 获取最新 DF
                # Queue.get(timeout)
                # 内部会释放 GIL
                # ================================================================

                df = None
                score_requested = False
                force_score = False

                try:
                    request = self.df_queue.get(timeout=0.05)
                    if isinstance(request, tuple) and len(request) == 3:
                        df, score_requested, force_score = request
                    else:
                        df = request
                except Empty:
                    pass

                # ================================================================
                # 丢弃旧数据
                # 只保留最新帧
                # ================================================================

                if df is not None:

                    dropped = 0

                    while True:

                        try:
                            newer = self.df_queue.get_nowait()
                            if isinstance(newer, tuple) and len(newer) == 3:
                                newer_df, newer_score, newer_force = newer
                            else:
                                newer_df, newer_score, newer_force = newer, False, False
                            df = newer_df
                            score_requested = score_requested or newer_score
                            force_score = force_score or newer_force
                            dropped += 1

                        except Empty:
                            break

                    if dropped > 0:
                        self._safe_log_warning(
                            f"⏩ [Worker] Dropped stale frames: {dropped}"
                        )

                    self._process_df_chunked(
                        df, score_requested=score_requested, force_score=force_score
                    )

                    has_work = True

                # ================================================================
                # Force Recalc
                # ================================================================

                force = False

                try:
                    force = self.force_queue.get_nowait()
                except Empty:
                    pass

                if force:

                    self._safe_log_info(
                        "⚡ [Worker] Force recalc triggered."
                    )

                    self._process_force_recalc()

                    has_work = True

            except Exception:

                self._safe_log_error(
                    "[Worker] Runtime error:\n"
                    + traceback.format_exc()
                )

            # ================================================================
            # 动态 Sleep
            # ================================================================



            if has_work:
                time.sleep(self.busy_sleep)
            else:
                try:
                    from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                    _idle_s = float(_pmb_sec(self.idle_sleep, 1.0, 15.0))
                except Exception:
                    _idle_s = 0.5 if (hasattr(self.detector, "is_active_session") and not self.detector.is_active_session()) else self.idle_sleep
                if hasattr(self.detector, "is_active_session") and not self.detector.is_active_session():
                    _idle_s = max(_idle_s, 0.5)
                ev = getattr(self, "_wake_event", None)
                if ev is not None:
                    ev.wait(_idle_s)
                else:
                    time.sleep(_idle_s)

    # =========================================================================
    # Chunked Processing
    # =========================================================================

    def _process_df_chunked(self, df, score_requested=False, force_score=False):

        try:

            if df is None:
                return

            should_score = self.score_in_worker or score_requested
            if not should_score:
                # The TK global DataPublisher owns this shared detector's feed
                # and scoring during the live session. The panel only keeps its
                # latest display source unless the caller requests a fallback feed.
                self.latest_df = df
                return

            # EOD/history feeds can have a RangeIndex after reset_index().
            raw_codes = df['code'] if 'code' in df.columns else df.index
            active_codes = []
            for raw_code in raw_codes:
                code = str(raw_code).strip()
                if len(code) != 6 or not code.isdigit():
                    code = _RE_NON_DIGIT.sub('', code).zfill(6)[-6:]
                if len(code) == 6 and code.isdigit() and code != '000000':
                    active_codes.append(code)

            # ================================================================
            # 注册代码
            # ================================================================

            total = len(active_codes)

            def register_and_score():
                if hasattr(self.detector, "register_codes"):
                    self.detector.register_codes(df)
                self.latest_df = df
                if total > 0 or force_score:
                    self.detector.update_scores(
                        active_codes=active_codes if total > 0 else None,
                        force=bool(force_score),
                    )
                    self._score_request_count += 1

            # Manual force must not be dropped when the shared scheduler is busy.
            # Reserve its score lock across register+start so this frame is present
            # before the forced sweep is accepted.
            score_lock = getattr(self.detector, '_score_lock', None)
            if force_score and score_lock is not None:
                while self._is_running:
                    submitted = False
                    with score_lock:
                        if not getattr(self.detector, '_score_active', False):
                            try:
                                register_and_score()
                                submitted = True
                            except Exception:
                                self._safe_log_error(
                                    "[Worker] update_scores failed:\n"
                                    + traceback.format_exc()
                                )
                            break
                    if submitted:
                        break
                    time.sleep(0.05)
            else:
                try:
                    register_and_score()
                except Exception:
                    self._safe_log_error(
                        "[Worker] update_scores failed:\n"
                        + traceback.format_exc()
                    )


            time.sleep(0)  # [YIELD] 强制物理让出 GIL 给主 UI 线程

            # ================================================================
            # 保存最新行情
            # ================================================================
            self.latest_df = df

            # [🚀 PERF] 异步分片模式下，此处立即 emit 会导致空刷新抢占 _last_refresh_ts，
            # 从而使真正的打分完毕回调因 5s 节流被丢弃。一切刷新统一由 on_score_finished 回调触发。

        except Exception:
            self._safe_log_error(
                "[Worker] Chunk processing failed:\n"
                + traceback.format_exc()
            )

    # =========================================================================
    # Force Recalc
    # =========================================================================

    def _process_force_recalc(self):

        try:

            self.detector.update_scores(force=True)

            time.sleep(0)  # [YIELD] 强制物理让出 GIL 给主 UI 线程


            # [FIX] data_version 由 update_scores 内部统一管理
            self.latest_df = None

        except Exception:
            self._safe_log_error(
                "[Worker] Force recalc failed:\n"
                + traceback.format_exc()
            )

    # =========================================================================
    # Safe Logging
    # =========================================================================

    def _safe_log_debug(self, msg):
        try:
            logger.debug(msg)
        except Exception:
            pass

    def _safe_log_info(self, msg):

        try:
            logger.info(msg)
        except Exception:
            pass

    def _safe_log_warning(self, msg):

        try:
            logger.warning(msg)
        except Exception:
            pass

    def _safe_log_error(self, msg):

        try:

            now = time.time()

            # 防止错误日志风暴
            if now - self._last_error_log_ts < 2:
                return

            self._last_error_log_ts = now

            logger.error(msg)

        except Exception:
            pass


class DataLoaderThread(QThread):
    """[🚀 极致稳定性] 专门用于异步加载重型数据快照，防止 UI 线程产生任何 I/O 阻塞"""
    finished = pyqtSignal(bool, str)

    def __init__(self, detector: BiddingMomentumDetector, file_path: str):
        super().__init__()
        self.detector = detector
        self.file_path = file_path

    def run(self):
        try:
            # 此时 detector 内部已经优化为“原子替换”，大部分耗时操作均在锁外
            success = self.detector.load_from_snapshot(self.file_path)
            self.finished.emit(success, self.file_path)
        except Exception as e:
            logger.error(f"💥 [DataLoader] Async load failed: {e}")
            self.finished.emit(False, str(e))


class SectorBiddingPanel(QWidget, WindowMixin):
    """竞价和尾盘板块联动监控面板 v3"""
    macro_query_ready = pyqtSignal(object)

    def _on_history_load_clicked(self):
        """弹出【增强型日历】选择框加载历史快照 (异步非阻塞版)"""
        dialog = SnapshotCalendarDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            file_path = dialog.selected_file
            if not file_path: return
            
            # 1. 设置 UI 为加载中状态
            self.status_lbl.setText("⏳ 正在后台加载历史数据，请稍候...")
            self.btn_load_history.setEnabled(False)
            
            # 2. 启动异步加载线程
            self._loader_thread = DataLoaderThread(self.detector, file_path)
            self._loader_thread.finished.connect(self._on_history_load_finished)
            self._loader_thread.start()

    def _on_history_load_finished(self, success: bool, file_path: str):
        """异步加载完成后的回调"""
        self.btn_load_history.setEnabled(True)
        if success:
            self._is_history_mode = True
            self.detector.in_history_mode = True
            # 从文件名尝试提取日期 bidding_20260312.json.gz
            date_match = _RE_DATE_8.search(os.path.basename(file_path))
            if date_match:
                self._history_date = date_match.group(1)
                self.title_lbl.setText(f"📅 板块赛道复盘 - [{self._history_date}]")
                self.btn_load_history.setText(f"🔄 正在复盘: {self._history_date}")
                self.btn_load_history.setStyleSheet("background-color: #5856D6; color: white; border: 1px solid #00FFCC;")
            
            # 3. 强制触发 UI 刷新并置脏，确保新数据立即可见
            self.refresh_data(force=True)
            self.status_lbl.setText(f"✅ 历史数据加载成功: {os.path.basename(file_path)}")
            logger.debug(f"✅ [HistoryMode] 已成功切入历史复盘状态: {file_path}")
        else:
            self.status_lbl.setText("❌ 历史数据加载失败，请检查文件格式")
            QMessageBox.warning(self, "加载失败", "无法读取该快照文件，可能已损坏。")


    @classmethod
    def preload_persistence_bundle(cls, scale: Optional[float] = None) -> Dict[str, Any]:
        """在后台线程预加载面板持久化配置与搜索历史，避免 UI 主线程同步磁盘 I/O。"""
        try:
            eff_scale = 1.0 if scale is None else float(scale)
        except Exception:
            eff_scale = 1.0

        try:
            config_file_path = cls._get_config_file_path(None, WINDOW_CONFIG_FILE, eff_scale)
        except Exception:
            config_file_path = WINDOW_CONFIG_FILE

        window_config = None
        fallback_window_config = None
        search_history_data = None
        configs_by_path: Dict[str, Optional[Dict[str, Any]]] = {}

        candidate_paths = []
        for s_val in (eff_scale, 1.0, 2.0):
            try:
                c_path = cls._get_config_file_path(None, WINDOW_CONFIG_FILE, s_val)
            except Exception:
                c_path = WINDOW_CONFIG_FILE
            if c_path and c_path not in candidate_paths:
                candidate_paths.append(c_path)
        if WINDOW_CONFIG_FILE and WINDOW_CONFIG_FILE not in candidate_paths:
            candidate_paths.append(WINDOW_CONFIG_FILE)

        for c_path in candidate_paths:
            try:
                if os.path.exists(c_path):
                    with open(c_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                        configs_by_path[c_path] = loaded if isinstance(loaded, dict) else None
                else:
                    configs_by_path[c_path] = None
            except Exception as e:
                logger.debug(f"[SectorPanel] Preload window_config ({c_path}) failed: {e}")
                configs_by_path[c_path] = None

        window_config = configs_by_path.get(config_file_path)
        if window_config is None and config_file_path != WINDOW_CONFIG_FILE:
            fallback_window_config = configs_by_path.get(WINDOW_CONFIG_FILE)

        try:
            if SEARCH_HISTORY_FILE and os.path.exists(SEARCH_HISTORY_FILE):
                with open(SEARCH_HISTORY_FILE, "r", encoding="utf-8") as f:
                    loaded_hist = json.load(f)
                    if isinstance(loaded_hist, dict):
                        search_history_data = loaded_hist
        except Exception as e:
            logger.debug(f"[SectorPanel] Preload search_history failed: {e}")

        return {
            "window_config": window_config,
            "fallback_window_config": fallback_window_config,
            "configs_by_path": configs_by_path,
            "search_history_data": search_history_data,
            "config_file_path": config_file_path,
        }

    # ------------------------------------------------------------------ init
    def __init__(
        self,
        main_window: Any,
        allow_real_close: bool = False,
        defer_finalize: bool = False,
        preloaded_bundle: Optional[Dict[str, Any]] = None,
    ):
        # 🚀 [NEW] Centralized Data Hub Initialization (Multi-Point Protection)
        # Ensure DataHub is ready in the Bidding Panel process
        # self.data_hub = DataHubService.get_instance()
        pass
        
        super().__init__(None)         # 独立窗口
        self.main_window = main_window
        
        rs = getattr(main_window, 'realtime_service', None)
        # [ROOT-FIX] 优先使用主窗口已经构建的全局统一 racing_detector，确保全系统数据一致性
        main_detector = getattr(main_window, 'racing_detector', None)
        if main_detector:
            logger.debug("📡 [SectorPanel] Using unified global BiddingMomentumDetector from main_window.")
            self.detector = main_detector
            self._is_global_detector = True
        else:
            logger.warning("📡 [SectorPanel] No global racing_detector found on main_window. Instantiating local fallback.")
            self.detector = BiddingMomentumDetector(realtime_service=rs, lazy_load=True)
            self._is_global_detector = False

        # [ROOT-FIX] 使用 LinkageManagerProxy 替代原始 StockSender 以防 IO 阻塞
        from linkage_service import get_link_manager
        self.link_manager = get_link_manager()
        self.sender = None # 废弃旧 sender

        self._force_full_view = False # [NEW] 强制全量显示标记
        # 排序状态：(col_index, ascending)
        self._sort_col = 4             # 默认按涨幅排序
        self._sort_asc = False

        # 状态记录
        self._is_populating = False
        self._last_selected_code = None
        self._last_refresh_ts = 0
        self._force_update_requested = False
        self._fallback_df = None
        self._sbc_test_windows = []     # 持有 SBC 测试窗口引用，防止 GC
        self._is_history_mode = False   # [NEW] 历史复盘模式标志
        self._history_date = ""         # [NEW] 历史数据日期
        self._allow_real_close = allow_real_close  # [NEW] 区分隐藏还是彻底关闭 (X按钮隐藏，工具栏按钮关闭)
        self._preloaded_bundle = preloaded_bundle
        self._finalize_completed = False
        self._last_rendered_data_version = -1
        self._last_rendered_stock_cache = {} # sector -> version
        self._search_history = []           # [NEW] 搜索历史记录
        self._last_source_df = None         # [NEW] 缓存最新的全量行情 DataFrame (用于宏观查询)
        self._is_leader_search_mode = False # [NEW] 龙头搜索模式标志
        self._active_search_query = ""
        # Initialize favorites version-tracking and start polling loop
        try:
            from global_favorites import GlobalFavoriteManager
            self._last_favorites_version = GlobalFavoriteManager().version
        except Exception:
            self._last_favorites_version = 0

        self._favorites_poll_timer = QTimer(self)
        try:
            self._favorites_poll_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        except Exception:
            pass
        self._favorites_poll_timer.setInterval(500)
        self._favorites_poll_timer.timeout.connect(self._poll_favorites_loop)
        # 立即对齐 DPI 感知的配置路径，确保 GlobalFavoriteManager 与 _save_ui_state 读写同一个文件
        try:
            _scale = self._get_dpi_scale_factor()
            _cfg_path = self._get_config_file_path(WINDOW_CONFIG_FILE, _scale)
            GlobalFavoriteManager().set_config_path(_cfg_path)
        except Exception:
            pass

        # 🚀 [Performance] Pre-cached UI Resources
        self._color_red = QColor("#FF4444")
        self._color_green = QColor("#44CC44")
        self._color_orange = QColor("#FF9900")
        self._color_yellow = QColor("#FFCC00")
        self._color_blue = QColor("#409cff")
        self._color_gray = QColor("#888888")
        self._color_light_blue = QColor("#aad4ff")
        
        self._bold_font = QFont("Microsoft YaHei", 9)
        self._bold_font.setBold(True)
        self._small_font = QFont("Microsoft YaHei", 8)
        
        # 🔒 [Thread Safety]
        import threading
        self._update_lock = threading.Lock()
        
        # [NEW] Macro Query State
        self._macro_query_str = ""
        self._macro_filtered_codes = set()
        self._is_macro_active = False
        self._macro_source_version = 0
        self._macro_completed_key = None
        self._macro_running_key = None
        self._macro_pending_job = None
        self._macro_future = None
        self._panel_closing = False
        self._row_action_jobs = {}
        self._table_render_jobs = {}
        self._table_render_callbacks = {}
        self._sector_selection_serial = 0
        self._watchlist_selection_serial = 0
        self._stock_selection_serial = 0
        self.macro_query_ready.connect(self._on_macro_query_ready, Qt.ConnectionType.QueuedConnection)
        self._snapshot_retry_timer = QTimer(self)
        self._snapshot_retry_timer.setSingleShot(True)
        self._snapshot_retry_timer.timeout.connect(self._flush_worker_refresh)

        # 动态获取列配置
        self.stock_cols = getattr(cct.CFG, 'bidding_window_col', ["code", "name", "role", "price", "percent", "score", "price_diff", "dff", "trend", "hint"])
        
        # 英文列名到中文列名的映射
        self.col_map = {
            "code": "代码",
            "name": "名称",
            "role": "角色",
            "price": "现价",
            "percent": "涨幅%",
            "score": "情绪",
            "price_diff": "涨跌",
            "dff": "dff",
            "trend": "分时走势",
            "hint": "形态暗示(安)"
        }
        
        # 英文列名到默认宽度的映射
        self.col_width_map = {
            "code": 65,
            "name": 75,
            "role": 60,
            "price": 65,
            "percent": 75,
            "score": 55,
            "price_diff": 120,
            "dff": 60,
            "trend": 95,
            "hint": 150
        }

        # 重新修正默认排序列索引
        try:
            self._sort_col = self.stock_cols.index("percent")
        except ValueError:
            self._sort_col = 0

        self.setWindowTitle("🚀 竞价/尾盘板块联动监控 (Tick 订阅)")
        self.resize(1100, 680)
        
        # # Async Data Processing Worker - MUST be before UI init
        # self._worker_thread = QThread()  # No parent - managed manually
        # self._worker = DataProcessWorker(self.detector)
        # self._worker.moveToThread(self._worker_thread)
        # self._worker_thread.started.connect(self._worker.process_data)
        # self._worker.finished.connect(self._on_worker_finished)
        # self._worker_thread.start()


        # Async Data Processing Worker - MUST be before UI init
        # A shared detector is already fed and scored by DataPublisher.update_batch.
        # The panel worker only retains its display source; local fallback detectors
        # keep the original worker-owned update path.
        self._worker = DataProcessWorker(
            self.detector, score_in_worker=not self._is_global_detector
        )
        # try:
        #     from tk_gil_monitor import get_monitor
        #     _m = get_monitor()
        #     if _m:
        #         _m.register_queue("df_queue", self._worker.df_queue)
        #         _m.register_queue("force_queue", self._worker.force_queue)
        # except Exception:
        #     pass

        # 线程结束后清理
        self._worker.finished.connect(self._worker.deleteLater)

        # UI层回调
        # [FIX] 连接数据处理信号到刷新函数，而不是停止信号
        self._worker.data_updated.connect(self._on_worker_finished)

        self._is_initializing = True
        self._ui_init_steps = self._init_ui()
        if defer_finalize:
            next(self._ui_init_steps)
        else:
            self.finish_ui_construction()

        # UI 刷新计时器 (保持定义但默认不启动，作为 fallback 或数据中断时的兜底)
        self._refresh_timer = QTimer(self)
        try:
            self._refresh_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self._refresh_timer.timeout.connect(self._refresh_sector_list)
        # self._refresh_timer.start(2000) # [CHANGE] 改为数据驱动

        # 评分聚合计时器
        self._score_timer = QTimer(self)
        try:
            self._score_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self._score_timer.timeout.connect(self.detector.update_scores)
        # self._score_timer.start(5000) # [CHANGE] 改为数据驱动

        if not defer_finalize:
            self.finalize_deferred_init()

        # 🚀 [Proactive] 启动引导初始化
        if hasattr(self.main_window, 'df_all') and self.main_window.df_all is not None and not self.main_window.df_all.empty:
             # 🚀 [GIL-FIX] 不要在构造函数返回前急着向后台线程喂数，防止高负载全量计算霸占 GIL 饿死正准备返回的主线程！
             # 改为由 showEvent 里面的 singleShot 在 500ms 后安全触发首次喂数与评分，保障主线程瞬间初始化完成并返回。
             logger.debug("📡 [SectorPanel] Cold start scheduled with main window's df_all")
        else:
             if hasattr(self, 'status_lbl'):
                 self.status_lbl.setText("⏳ 等待主窗口数据或手动刷新...")

    def finish_ui_construction(self):
        """Complete the remaining UI stage on the GUI thread."""
        steps = getattr(self, '_ui_init_steps', None)
        if steps is not None:
            for _ in steps:
                pass
            self._ui_init_steps = None
            self._favorites_poll_timer.start()

    def finalize_deferred_init(self):
        """完成延迟初始化：恢复布局与 UI 状态，再订阅 detector 回调并启动后台工作线程（幂等）。"""
        if getattr(self, '_finalize_completed', False) or getattr(self, '_panel_closing', False):
            return
        self.finish_ui_construction()
        bundle = getattr(self, '_preloaded_bundle', None)
        try:
            self._is_initializing = True
            # [FIX] Implementation of geometry methods locally
            self._restore_geometry(preloaded_bundle=bundle)
            self._restore_ui_state(preloaded_bundle=bundle)
        finally:
            self._is_initializing = False
            self._finalize_completed = True

        if getattr(self, '_panel_closing', False):
            return

        # UI、锁和信号桥全部就绪后才订阅；已预热的 detector 可能立即回调。
        self.detector.on_score_finished = self._on_score_finished_callback
        self.detector.ensure_data_ready_async(on_ready_callback=self._on_detector_ready)
        if not self._worker.isRunning():
            self._worker.start()

    def _global_detector_is_empty(self):
        detector_lock = getattr(self.detector, '_lock', None)
        if detector_lock is not None and not detector_lock.acquire(blocking=False):
            return False
        try:
            return not any((
                getattr(self.detector, '_tick_series', {}),
                getattr(self.detector, 'active_sectors', {}),
                getattr(self.detector, 'daily_watchlist', {}),
            ))
        finally:
            if detector_lock is not None:
                detector_lock.release()

    def showEvent(self, event):
        """窗口显示时，尝试触发初次刷新以填补白板"""
        super().showEvent(event)
        # 即使数据还未到，先清空加载一次状态
        if self.sector_table.rowCount() == 0:
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("🔄 准备首次数据评分映射...")
            df_all = getattr(self.main_window, 'df_all', None)
            should_seed_detector = False
            if (self._is_global_detector and df_all is not None
                    and not getattr(df_all, 'empty', True)):
                should_seed_detector = self._global_detector_is_empty()
            if should_seed_detector:
                self.on_realtime_data_arrived(
                    df_all, force_update=True, score_if_needed=True
                )
                return
            # Reuse warm detector data; showing a window must not rescore all stocks.
            with self._update_lock:
                self._force_update_requested = True
            QTimer.singleShot(0, self._on_worker_finished)
        else:
            with self._update_lock:
                self._force_update_requested = True
                self._ui_refresh_pending = True
            QTimer.singleShot(0, self._flush_worker_refresh)

    def hideEvent(self, event):
        self._snapshot_retry_timer.stop()
        for timer, _ in self._row_action_jobs.values():
            timer.stop()
        for table, (timer, _) in list(self._table_render_jobs.items()):
            timer.stop()
            self._table_render_jobs[table] = (timer, None)
        self._table_render_callbacks.clear()
        super().hideEvent(event)

    def _on_btn_close_clicked(self):
        """工具栏'关闭'按钮触发的彻底退出"""
        self._allow_real_close = True
        self.close()

    def _on_dragon_race_toggled(self, checked):
        """切换龙头竞赛模式"""
        self.detector.use_dragon_race = checked
        logger.debug(f"🔄 [SectorPanel] Dragon Race Mode: {'ENABLED (追涨模式)' if checked else 'DISABLED (挖掘模式)'}")
        
        # [NEW] 同步到追踪 Dialog 的状态 (双向同步)
        if hasattr(self, '_hist_tracker_dialog'):
            try:
                if self._hist_tracker_dialog.isVisible():
                    self._hist_tracker_dialog.cb_dragon_race.blockSignals(True)
                    self._hist_tracker_dialog.cb_dragon_race.setChecked(checked)
                    self._hist_tracker_dialog.cb_dragon_race.blockSignals(False)
            except (RuntimeError, AttributeError): pass # 即使窗口已销毁也不触发报错

        if self._is_history_mode:
            # [FIX] 历史模式下，直接触发全量缓存重映射，无需重选文件
            self.detector.reconstruct_all_from_cache()
            self._refresh_sector_list()
            # [NEW] 强制刷新当前选中的板块右侧表格，确保龙头角色和位次立即更新
            self._on_sector_table_selection_changed(link_software=False)
        else:
            # 实时模式处理
            self.detector._last_gc_ts = 0 
            self.manual_refresh()
        
        if hasattr(self, 'status_lbl'):
            mode_str = "竞赛模式 (追涨)" if checked else "挖掘模式 (先锋)"
            self.status_lbl.setText(f"⚙️ 模式切换: {mode_str}")
            self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")
            # 3秒后还原
            QTimer.singleShot(3000, lambda: self.status_lbl.setText("准备就绪"))

    def closeEvent(self, event):
        """处理窗口关闭事件，执行资源回收"""
        if not self._allow_real_close:
            self.hide()
            event.ignore()
            return

        # ✅ [FIX] 清除主窗口中的引用，防止对象已销毁但引用依然存在的异常
        self._panel_closing = True
        self._snapshot_retry_timer.stop()
        for timer, _ in self._row_action_jobs.values():
            timer.stop()
        self._row_action_jobs.clear()
        for timer, _ in self._table_render_jobs.values():
            timer.stop()
        self._table_render_jobs.clear()
        self._table_render_callbacks.clear()
        table_executor = getattr(self, '_table_prepare_executor', None)
        if table_executor is not None:
            table_executor.shutdown(wait=False, cancel_futures=True)
        self._macro_pending_job = None
        if self._macro_future is not None:
            self._macro_future.cancel()
        owned_executor = getattr(self, '_macro_owned_executor', None)
        if owned_executor is not None:
            owned_executor.shutdown(wait=False, cancel_futures=True)
        if hasattr(self.main_window, 'sector_bidding_panel'):
           self.main_window.sector_bidding_panel = None
           
        # Stop favorites poll timer
        if hasattr(self, '_favorites_poll_timer') and self._favorites_poll_timer:
            self._favorites_poll_timer.stop()
            
        # --- 以下是真正关闭时的资源回收和保存 ---
        # 1. 先停止定时器，不产生新任务
        if hasattr(self, '_refresh_timer'):
            self._refresh_timer.stop()
        if hasattr(self, '_score_timer'):
            self._score_timer.stop()
        # 2. 告知 worker 停止循环并等待退出（最多 3 秒）
        if hasattr(self, '_worker') and self._worker is not None:
            thread = self._worker
            try:
                thread.stop()
            except Exception:
                pass
            if thread.isRunning():
                thread.quit()
                if not thread.wait(3000):
                    logger.warning("[SectorBiddingPanel] Worker thread did not stop in time, terminating...")
                    thread.terminate()
                    thread.wait(500)
            self._worker = None

        # A cancelled cold open has never subscribed or restored a layout.
        # Do not save incomplete controls or clear the shared detector callback.
        if getattr(self, '_ui_init_steps', None) is not None:
            self._ui_init_steps.close()
            self._ui_init_steps = None
            event.accept()
            return
            
        # 4. 安全清理 SBC 测试线程
        if hasattr(self, '_sbc_thread') and self._sbc_thread.isRunning():
            try:
                self._sbc_thread.quit()
                if not self._sbc_thread.wait(2000):
                    logger.warning("[SectorBiddingPanel] SBC thread did not stop in time, terminating...")
                    self._sbc_thread.terminate()
                    self._sbc_thread.wait(500)
                self._sbc_thread.deleteLater()
            except Exception as e:
                logger.error(f"[SectorBiddingPanel] Failed to cleanup SBC thread: {e}")
        
        # [NEW] Persist scores and layout on close
        self._save_geometry()
        self._save_ui_state()
        if hasattr(self, 'detector') and self.detector:
            # 清理回调绑定，防止野指针与内存泄露
            self.detector.on_score_finished = None
            if not getattr(self, '_is_global_detector', False):
                try:
                    self.detector.stop() # 🛑 强力取消打分器后台 Timer 与打分循环，根治退出假死与冲突
                except Exception as ex:
                    logger.warning(f"[SectorBiddingPanel] Failed to stop detector: {ex}")
            # 这里是真正关闭，我们保存数据
            if not getattr(self, '_close_data_saved', False):
                self.detector.save_persistent_data()
            
        event.accept()

    def _save_ui_state(self):
        """保存表格布局和状态"""
        # [🛡️ 安全保护] 如果初始化未完成（信号提前触发），静默退出
        if getattr(self, '_is_initializing', False):
            return
        if not hasattr(self, 'sector_table') or not hasattr(self, 'stock_table') or not hasattr(self, 'watchlist_table'):
            return

        try:
            scale = self._get_dpi_scale_factor()
            data_to_save = {}
            
            # 保存各表状态 (Hex 格式)
            data_to_save['sector_table_state'] = self.sector_table.horizontalHeader().saveState().toHex().data().decode()
            data_to_save['sector_table_cols_count'] = self.sector_table.columnCount()
            data_to_save['stock_table_state'] = self.stock_table.horizontalHeader().saveState().toHex().data().decode()
            data_to_save['stock_table_cols'] = list(self.stock_cols)
            data_to_save['watchlist_table_state'] = self.watchlist_table.horizontalHeader().saveState().toHex().data().decode()
            
            # 保存 Splitter 状态
            if hasattr(self, 'splitter'):
                data_to_save['splitter_h_state'] = self.splitter.saveState().toHex().data().decode()
            if hasattr(self, 'v_splitter'):
                data_to_save['v_splitter_state'] = self.v_splitter.saveState().toHex().data().decode()
            
            # [NEW] 保存搜索历史与宏观查询状态
            data_to_save['search_history'] = self._search_history
            data_to_save['history_group_index'] = self.history_selector.currentIndex() if hasattr(self, 'history_selector') else 4
            data_to_save['macro_query'] = self.query_input.currentText() if hasattr(self, 'query_input') else ""
            data_to_save['use_dragon_race'] = self.cb_dragon_race.isChecked() if hasattr(self, 'cb_dragon_race') else False
            data_to_save['watchlist_mode'] = getattr(self, '_watchlist_mode', "NORMAL")
            data_to_save['favorite_sectors'] = list(self.favorite_sectors)
            data_to_save['favorite_stocks'] = list(self.favorite_stocks)

            config_file_path = self._get_config_file_path(WINDOW_CONFIG_FILE, scale)
            
            # 读取并合并现有配置
            full_data = {}
            if os.path.exists(config_file_path):
                try:
                    with open(config_file_path, "r", encoding="utf-8") as f:
                        full_data = json.load(f)
                except Exception: pass
            
            full_data[SETTINGS_SECTION + "_ui_state"] = data_to_save
            with open(config_file_path, "w", encoding="utf-8") as f:
                json.dump(full_data, f, ensure_ascii=False, indent=2)
                
            logger.debug(f"📊 [SectorPanel] UI state saved to {config_file_path}")
        except Exception as e:
            logger.error(f"Failed to save UI state: {e}")

    def _restore_ui_state(self, preloaded_bundle: Optional[Dict[str, Any]] = None):
        """恢复表格列宽、Splitter 状态等 UI 设置"""
        try:
            scale = self._get_dpi_scale_factor()
            config_file_path = self._get_config_file_path(WINDOW_CONFIG_FILE, scale)
            full_data = None
            used_preloaded = False
            if isinstance(preloaded_bundle, dict):
                configs_by_path = preloaded_bundle.get("configs_by_path")
                bundle_path = preloaded_bundle.get("config_file_path")
                if isinstance(configs_by_path, dict) and config_file_path in configs_by_path:
                    used_preloaded = True
                    if isinstance(configs_by_path.get(config_file_path), dict):
                        full_data = configs_by_path[config_file_path]
                elif bundle_path is None or bundle_path == config_file_path:
                    used_preloaded = True
                    if isinstance(preloaded_bundle.get("window_config"), dict):
                        full_data = preloaded_bundle["window_config"]

            if not used_preloaded:
                if not os.path.exists(config_file_path):
                    return
                with open(config_file_path, "r", encoding="utf-8") as f:
                    full_data = json.load(f)

            if not isinstance(full_data, dict):
                return
            
            ui_state = full_data.get(SETTINGS_SECTION + "_ui_state")
            if not ui_state:
                return
            
            # 恢复各表列状态
            if 'sector_table_state' in ui_state:
                saved_count = ui_state.get('sector_table_cols_count', 0)
                if saved_count == self.sector_table.columnCount():
                    self.sector_table.horizontalHeader().restoreState(QByteArray.fromHex(ui_state['sector_table_state'].encode()))
                else:
                    logger.info("📊 [SectorPanel] sector_table column count changed, bypassing restoreState.")
            if 'stock_table_state' in ui_state:
                # 检查保存的列配置是否与当前完全一致
                saved_cols = ui_state.get('stock_table_cols', [])
                if list(saved_cols) == list(self.stock_cols):
                    self.stock_table.horizontalHeader().restoreState(QByteArray.fromHex(ui_state['stock_table_state'].encode()))
                else:
                    logger.info("📊 [SectorPanel] stock_table columns configuration changed, bypassing restoreState to apply default widths.")
            if 'watchlist_table_state' in ui_state:
                self.watchlist_table.horizontalHeader().restoreState(QByteArray.fromHex(ui_state['watchlist_table_state'].encode()))
            
            # 恢复 Splitter 比例
            if 'splitter_h_state' in ui_state:
                self.splitter.restoreState(QByteArray.fromHex(ui_state['splitter_h_state'].encode()))
            if 'v_splitter_state' in ui_state:
                self.v_splitter.restoreState(QByteArray.fromHex(ui_state['v_splitter_state'].encode()))
            
            # [NEW] 恢复搜索历史
            if 'search_history' in ui_state:
                self._search_history = ui_state['search_history']
                self._update_search_combo_list()
            
            # [NEW] 恢复历史分组与宏观过滤状态
            if 'history_group_index' in ui_state and hasattr(self, 'history_selector'):
                idx = ui_state['history_group_index']
                # 阻塞信号防止在恢复期间触发多次无意义更新
                self.history_selector.blockSignals(True)
                self.history_selector.setCurrentIndex(idx)
                self.history_selector.blockSignals(False)
                # 手动触发一次加载逻辑以填充 ComboBox
                self._load_current_history_to_combo()
                
            if 'macro_query' in ui_state and hasattr(self, 'query_input'):
                q_str = ui_state['macro_query']
                self.query_input.setCurrentText(q_str)
                if self.query_input.lineEdit():
                    self.query_input.lineEdit().setCursorPosition(0)
                # [ADJUST] 启动时根据查询框是否有内容决定是否自动执行，保持状态一致
                if q_str.strip():
                    QTimer.singleShot(1500, self._on_query_triggered)
            
            # [NEW] 局部搜索同步启动：如果上次有搜索词，也建议同步触发一次
            if hasattr(self, 'search_input') and self.search_input.currentText().strip():
                # 无需 timer，populate 过程会自动读取 _active_search_query
                self._on_search_triggered()
            
            # [NEW] 恢复竞赛模式状态
            if 'use_dragon_race' in ui_state and hasattr(self, 'cb_dragon_race'):
                checked = ui_state['use_dragon_race']
                self.detector.use_dragon_race = checked
                self.cb_dragon_race.blockSignals(True)
                self.cb_dragon_race.setChecked(checked)
                self.cb_dragon_race.blockSignals(False)
            
            if 'watchlist_mode' in ui_state:
                self._watchlist_mode = ui_state['watchlist_mode']
                if self._watchlist_mode == "DRAGON_3D" and hasattr(self, 'btn_dragon_3d'):
                    self.btn_dragon_3d.setStyleSheet("background-color: #ff9900; color: #ffffff; font-weight: bold; border-radius: 4px; border: 1px solid #ffffff;")
            
            # [GlobalFavorites] 通过单例直接加载，避免通过 setter 触发 save_to_config + notify 副作用
            # GlobalFavoriteManager 已在 __init__ 的 set_config_path 时完成初始化加载，这里仅做幂等刷新
            try:
                from global_favorites import GlobalFavoriteManager
                GlobalFavoriteManager().load_from_config(config_file_path)
            except Exception as _e:
                logger.debug(f"GlobalFavorites reload skipped: {_e}")
            
            logger.debug("📊 [SectorPanel] UI state restored (including History Group & Macro Query)")
        except Exception as e:
            logger.error(f"Failed to restore UI state: {e}")


    # ------------------------------------------------------------------ UI
    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(2)

        # ── 紧凑工具栏 ──────────────────────────────────────────────────
        bar = QFrame()
        bar.setFrameShape(QFrame.Shape.StyledPanel)
        bar_lay_main = QVBoxLayout(bar)
        bar_lay_main.setContentsMargins(4, 2, 4, 2)
        bar_lay_main.setSpacing(2)
        
        # 第一排工具栏
        bar_lay_1 = QHBoxLayout()
        bar_lay_1.setSpacing(6)

        bold = QFont()
        bold.setBold(True)

        # 策略开关
        self.cb_new_high   = self._make_cb("新高",    'new_high',        bar_lay_1)
        self.cb_ma_rebound = self._make_cb("MA回踩高开", 'ma_rebound',   bar_lay_1)
        self.cb_surge_vol  = self._make_cb("放量",     'surge_vol',       bar_lay_1)
        self.cb_consec     = self._make_cb("连续拉升", 'consecutive_up',  bar_lay_1)
        
        # [NEW] 龙头竞赛开关
        self.cb_dragon_race = QCheckBox("竞赛模式")
        self.cb_dragon_race.setToolTip("开启后切换到‘追涨模式’，更强调涨幅和防回撤；关闭则回到‘挖掘模式’，更侧重早盘异动先锋。")
        self.cb_dragon_race.setChecked(getattr(self.detector, 'use_dragon_race', False))
        self.cb_dragon_race.toggled.connect(self._on_dragon_race_toggled)
        self.cb_dragon_race.setStyleSheet("color: #aad4ff; font-weight: bold;")
        bar_lay_1.addWidget(self.cb_dragon_race)

        bar_lay_1.addStretch()
        # 🚀 [NEW] Rearrange Button
        self.btn_tile = QPushButton("窗口重排")
        self.btn_tile.setMinimumWidth(65)
        self.btn_tile.setStyleSheet("background-color: #444; color: #00ff88; border: 1px solid #00ff88;")
        self.btn_tile.clicked.connect(self._on_rearrange_clicked)
        bar_lay_1.addWidget(self.btn_tile)

        bar_lay_1.addWidget(self._sep())

        bar_lay_1.addWidget(QLabel("放量倍≥"))
        self.spin_vol_ratio = self._make_spin(1.0, 10.0, 0.1,
            self.detector.strategies['surge_vol']['min_ratio'])
        bar_lay_1.addWidget(self.spin_vol_ratio)

        bar_lay_1.addWidget(QLabel(" 涨幅%"))
        self.spin_pct_min = self._make_spin(-20, 20, 0.5,
            self.detector.strategies['pct_change']['min'])
        bar_lay_1.addWidget(self.spin_pct_min)
        bar_lay_1.addWidget(QLabel("~"))
        self.spin_pct_max = self._make_spin(-20, 20, 0.5,
            self.detector.strategies['pct_change']['max'])
        bar_lay_1.addWidget(self.spin_pct_max)

        for w in [self.spin_vol_ratio, self.spin_pct_min, self.spin_pct_max]:
            w.valueChanged.connect(self._on_strategy_changed)

        bar_lay_1.addSpacing(4)
        bar_lay_1.addWidget(self._sep())
        
        # [NEW] History Group Selector (Integrates with history_manager.py)
        bar_lay_1.addWidget(QLabel("📂历史:"))
        self.history_selector = QComboBox()
        self.history_selector.addItems(["history1", "history2", "history3", "history4", "history5"])
        # [NEW] 按反馈：宏观搜索默认使用 history5
        self.history_selector.setCurrentIndex(4)  
        self.history_selector.setMinimumWidth(70)
        self.history_selector.currentIndexChanged.connect(self._on_history_group_changed)
        bar_lay_1.addWidget(self.history_selector)

        # [NEW] Local Search Bar (Original functionality: Name/Code/Leader) - 局部搜索 (回归原位)
        bar_lay_1.addWidget(QLabel(" 🧐搜索:"))
        self.search_input = QComboBox()
        self.search_input.setEditable(True)
        self.search_input.setDuplicatesEnabled(False)
        self.search_input.setInsertPolicy(QComboBox.InsertPolicy.InsertAtTop)
        self.search_input.setPlaceholderText("龙头")
        self.search_input.setMinimumWidth(80)
        self.search_input.lineEdit().returnPressed.connect(self._on_search_triggered)
        self.search_input.activated.connect(self._on_search_triggered)
        # 添加默认常驻选项
        self.search_input.addItem("龙头")
        # 为历史列表项应用委托与右键菜单
        self.search_input.view().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.search_input.view().customContextMenuRequested.connect(self._on_search_history_context_menu)
        self.history_delegate = SearchHistoryDelegate(self.search_input)
        self.history_delegate.delete_clicked.connect(self._delete_history_item_by_row)
        self.search_input.view().setItemDelegate(self.history_delegate)
        self.search_input.view().viewport().installEventFilter(self)
        bar_lay_1.addWidget(self.search_input)
        
        self.btn_search = QPushButton("查询")
        self.btn_search.setMinimumWidth(50)
        self.btn_search.clicked.connect(self._on_search_triggered)
        bar_lay_1.addWidget(self.btn_search)
        
        self.btn_clear_search = QPushButton("清除")
        self.btn_clear_search.setMinimumWidth(50)
        self.btn_clear_search.clicked.connect(self._on_search_cleared)
        bar_lay_1.addWidget(self.btn_clear_search)
        
        bar_lay_1.addStretch()
        bar_lay_main.addLayout(bar_lay_1)

        # 第二排工具栏
        bar_lay_2 = QHBoxLayout()
        bar_lay_2.setSpacing(6)
        
        self.btn_refresh = QPushButton("刷新 🔄")
        self.btn_refresh.setMinimumWidth(60)
        self.btn_refresh.setToolTip("刷新评分并更新表格内容\n快捷键: F5 或双击空白处")
        self.btn_refresh.clicked.connect(self.manual_refresh)
        bar_lay_2.addWidget(self.btn_refresh)

        self.cb_log = QCheckBox("Log")
        self.cb_log.setToolTip("开启/关闭后台日志输出")
        self.cb_log.setChecked(self.detector.enable_log)
        self.cb_log.stateChanged.connect(self._on_strategy_changed)
        bar_lay_2.addWidget(self.cb_log)

        self.btn_close = QPushButton("关闭 ✖")
        self.btn_close.setMinimumWidth(50)
        self.btn_close.clicked.connect(self._on_btn_close_clicked)
        bar_lay_2.addWidget(self.btn_close)

        bar_lay_2.addWidget(self._sep())

        self.btn_history = QPushButton("历史复盘 📂")
        self.btn_history.setMinimumWidth(80)
        self.btn_history.clicked.connect(self._on_history_load_clicked)
        bar_lay_2.addWidget(self.btn_history)

        self.btn_track = QPushButton("🔍 历史追踪")
        self.btn_track.setMinimumWidth(80)
        self.btn_track.setStyleSheet("background-color: #2a3a4a; color: #ff9900;")
        self.btn_track.setToolTip("选择快照并对比当前走势，寻找 10 个潜力结构")
        self.btn_track.clicked.connect(self._on_history_track_clicked)
        bar_lay_2.addWidget(self.btn_track)

        self.btn_live = QPushButton("实时 📡")
        self.btn_live.setMinimumWidth(60)
        self.btn_live.setStyleSheet("background-color: #2a3a4a; color: #00ff88; font-weight: bold;")
        self.btn_live.clicked.connect(self._on_back_to_live_clicked)
        self.btn_live.setVisible(False) # 初始隐藏
        bar_lay_2.addWidget(self.btn_live)


        # ── [NEW] SBC Test Buttons ──
        bar_lay_2.addWidget(self._sep())
        
        self.btn_sbc_live = QPushButton("SBC实时⚡")
        self.btn_sbc_live.setMinimumWidth(80)
        self.btn_sbc_live.setStyleSheet("background-color: #2a3a4a; color: #00ff88; font-weight: bold;")
        self.btn_sbc_live.setToolTip("使用Sina实时数据验证SBC信号 (需在个股表选中代码)")
        self.btn_sbc_live.clicked.connect(lambda: self._run_sbc_test(True))
        bar_lay_2.addWidget(self.btn_sbc_live)

        self.btn_sbc_replay = QPushButton("SBC回放")
        self.btn_sbc_replay.setMinimumWidth(70)
        self.btn_sbc_replay.setStyleSheet("background-color: #2a3a4a; color: #aad4ff;")
        self.btn_sbc_replay.setToolTip("使用本地缓存/日线数据执行SBC逻辑回放")
        self.btn_sbc_replay.clicked.connect(lambda: self._run_sbc_test(False))
        bar_lay_2.addWidget(self.btn_sbc_replay)

        # [REPOSITIONED] 重置今日按钮移动至此处，减少误触风险
        self.btn_reset_today = QPushButton("🔄 重置今日")
        self.btn_reset_today.setMinimumWidth(80)
        self.btn_reset_today.setStyleSheet("background-color: #3d0000; color: #ff6060; font-weight: bold; border: 1.5px solid #ff4444; border-radius: 4px;")
        self.btn_reset_today.setToolTip("⚠️ 清除全部历史缓存(重点表/评分/锚点)，强制从零开始采集（不可撤销）")
        self.btn_reset_today.clicked.connect(self._on_reset_today_clicked)
        bar_lay_2.addWidget(self.btn_reset_today)

        bar_lay_2.addWidget(self._sep())

        self.status_lbl = QLabel("等待数据...")
        self.status_lbl.setStyleSheet("color:#FFA500;font-weight:bold;")
        self.status_lbl.setWordWrap(True) # [UPGRADE] 允许自适应换行 (2-3行)
        self.status_lbl.setMinimumWidth(100)
        bar_lay_2.addWidget(self.status_lbl, 1) # 给一个伸缩系数，占据中间空余空间

        # [SUPER] 龙头三日跟踪按钮
        self.btn_dragon_3d = QPushButton("🐉 龙头三日")
        self.btn_dragon_3d.setMinimumWidth(85)
        self.btn_dragon_3d.setToolTip("切换到‘龙头三日跟踪’模型：展示最近三日挖掘到的潜力领袖及实时表现")
        self.btn_dragon_3d.setStyleSheet("background-color: #1a2a3a; color: #ff9900; font-weight: bold; border-radius: 4px; border: 1px solid #ff9900;")
        self.btn_dragon_3d.clicked.connect(self._on_dragon_3d_clicked)
        self._watchlist_mode = "NORMAL"
        bar_lay_2.addWidget(self.btn_dragon_3d)

        bar_lay_2.addWidget(self._sep())


        # [NEW] Macro Query Bar Moved Here (Next to Replay Info)
        bar_lay_2.addWidget(QLabel(" 🔍查询:"))
        
        # [NEW] 历史刷新按钮
        self.btn_reload_query = QPushButton("🔄")
        self.btn_reload_query.setMinimumWidth(28)
        self.btn_reload_query.setToolTip("重新加载历史查询记录库 (无需切换分组)")
        self.btn_reload_query.setStyleSheet("QPushButton { color: #aad4ff; background: #2a3a4a; border: 1px solid #444; border-radius: 3px; } QPushButton:hover { background: #34495e; }")
        self.btn_reload_query.clicked.connect(self._load_current_history_to_combo_with_tip)
        bar_lay_2.addWidget(self.btn_reload_query)

        self.query_input = QComboBox()
        self.query_input.setEditable(True)
        self.query_input.setDuplicatesEnabled(False)
        self.query_input.setInsertPolicy(QComboBox.InsertPolicy.InsertAtTop)
        self.query_input.setPlaceholderText("宏观过滤: 涨幅>3 and score>10")
        self.query_input.setMinimumWidth(50) # [CHANGE] Allow shrinking
        self.query_input.setMaximumWidth(200) # [CHANGE] Allow shrinking
        self.query_input.lineEdit().returnPressed.connect(self._on_query_triggered)
        self.query_input.activated.connect(self._on_query_triggered)

        # 为查询框应用可视化删除委托
        self.query_history_delegate = SearchHistoryDelegate(self.query_input)
        self.query_input.view().setItemDelegate(self.query_history_delegate)
        self.query_input.view().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.query_input.view().customContextMenuRequested.connect(self._on_query_history_context_menu)
        self.query_input.view().viewport().installEventFilter(self)
        bar_lay_2.addWidget(self.query_input)
        
        bar_lay_main.addLayout(bar_lay_2)

        # 第三排工具栏：门槛与灵敏度
        bar_lay_3 = QHBoxLayout()
        bar_lay_3.setSpacing(6)

        bar_lay_3.addWidget(QLabel("🎯 个股分≥"))
        self.spin_score_threshold = self._make_spin(0.0, 20.0, 0.5, self.detector.score_threshold)
        bar_lay_3.addWidget(self.spin_score_threshold)
        
        # [RE-ADDED] [FIXED] 补全缺失的板块过滤参数，防止 AttributeError
        bar_lay_3.addWidget(QLabel(" 🎯 板块个股偏置≥"))
        self.spin_sector_min_score = self._make_spin(0.0, 10.0, 0.5, self.detector.sector_min_score)
        bar_lay_3.addWidget(self.spin_sector_min_score)
        
        bar_lay_3.addWidget(QLabel(" 🔥 板块强度≥"))
        self.spin_sector_score_threshold = self._make_spin(-10.0, 10.0, 0.1, self.detector.sector_score_threshold)
        bar_lay_3.addWidget(self.spin_sector_score_threshold)

        bar_lay_3.addWidget(self._sep())
        
        bar_lay_3.addWidget(QLabel(" 观测时长:"))
        self.btn_sub_10 = QPushButton("-10m")
        self.btn_sub_10.setMinimumWidth(40)
        self.btn_sub_10.clicked.connect(lambda: self._adjust_interval(-10))
        bar_lay_3.addWidget(self.btn_sub_10)
        
        self.lbl_interval = QLineEdit(str(int(self.detector.comparison_interval / 60)))
        self.lbl_interval.setStyleSheet("background: #1C1C1E; color: #00ff88; font-weight: bold; border: 1px solid #3A3A3C; border-radius: 3px; min-width: 35px; max-width: 35px; padding: 2px;")
        self.lbl_interval.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_interval.setValidator(QIntValidator(1, 9999))
        self.lbl_interval.editingFinished.connect(self._on_interval_edited)
        bar_lay_3.addWidget(self.lbl_interval)
        
        bar_lay_3.addWidget(QLabel("m"))
        
        self.btn_add_10 = QPushButton("+10m")
        self.btn_add_10.setMinimumWidth(40)
        self.btn_add_10.clicked.connect(lambda: self._adjust_interval(10))
        bar_lay_3.addWidget(self.btn_add_10)

        bar_lay_3.addWidget(self._sep())
        
        # [NEW] 全局 DNA 审计按钮 (智能识别焦点面板)
        self.btn_dna_audit_global = QPushButton("🧬 DNA审计")
        self.btn_dna_audit_global.setFixedWidth(85)
        self.btn_dna_audit_global.setToolTip("智能识别当前选中的 [板块/个股/重点表] 面板，并对前 20 只进行 DNA 基因审计")
        self.btn_dna_audit_global.setStyleSheet("""
            QPushButton { 
                background: #2C2C2E; 
                color: #ffffff; 
                border: 1px solid #555; 
                border-radius: 4px; 
                padding: 3px; 
                font-size: 8.5pt; 
                font-weight: bold; 
            } 
            QPushButton:hover { background: #3A3A3C; border-color: #00ff88; }
        """)
        self.btn_dna_audit_global.clicked.connect(self._run_dna_audit_focused)
        bar_lay_3.addWidget(self.btn_dna_audit_global)

        bar_lay_3.addStretch()

        bar_lay_3.addWidget(QLabel(" 📉 最小振幅%:"))
        self.spin_amplitude_min = self._make_spin(0.0, 10.0, 0.5, self.detector.strategies['amplitude']['min'])
        bar_lay_3.addWidget(self.spin_amplitude_min)

        bar_lay_3.addWidget(QLabel(" 🧱 连红K棒:"))
        self.spin_consec_bars = self._make_spin(1, 10, 1, self.detector.strategies['consecutive_up']['bars'])
        bar_lay_3.addWidget(self.spin_consec_bars)

        for w in [self.spin_score_threshold, self.spin_sector_min_score, 
                 self.spin_sector_score_threshold, self.spin_amplitude_min, self.spin_consec_bars]:
            w.valueChanged.connect(self._on_strategy_changed)

        bar_lay_3.addStretch()
        bar_lay_main.addLayout(bar_lay_3)

        root.addWidget(bar)

        # The normal constructor consumes both stages synchronously.  The TK
        # cold-open path yields here so its event loop can service pending input.
        yield

        # ── 主体：Splitter ───────────────────────────────────────────────
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)

        # 左：板块排行
        left = QWidget()
        llay = QVBoxLayout(left)
        llay.setContentsMargins(0, 0, 0, 0)
        llay.setSpacing(2)
        lbl_sec = QLabel(" 活跃板块 (双击联动)")
        lbl_sec.setStyleSheet("font-weight:bold;background:#2a2a3e;color:#aad4ff;padding:2px;")
        llay.addWidget(lbl_sec)

        self.sector_table = QTableWidget(0, 6)
        self.sector_table.setHorizontalHeaderLabels(['板块', '强度', '涨跌', '龙头', 'cout', '状态'])
        self.sector_table.setAlternatingRowColors(True)
        self.sector_table.setFont(QFont("Microsoft YaHei", 9))
        self.sector_table.verticalHeader().setVisible(False)
        self.sector_table.verticalHeader().setDefaultSectionSize(25) # 紧凑行高
        self.sector_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.sector_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.sector_table.setAlternatingRowColors(True)
        self.sector_table.setFont(QFont("Microsoft YaHei", 9))
        self.sector_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # self.sector_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.sector_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.sector_table.setSortingEnabled(False) # [PURE PYTHON SORT]
        self.sector_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.sector_table.customContextMenuRequested.connect(self._on_sector_context_menu)
        
        self.sector_table.horizontalHeader().sectionClicked.connect(self._on_sector_header_clicked)
        
        self.sector_table.itemSelectionChanged.connect(self._on_sector_table_selection_changed)
        self.sector_table.cellDoubleClicked.connect(self._on_sector_table_dblclick)
        self.sector_table.cellClicked.connect(self._on_sector_table_cell_clicked)
        # [NEW] 排序后自动滚动到顶部
        self.sector_table.horizontalHeader().sortIndicatorChanged.connect(lambda: self.sector_table.scrollToTop())
        llay.addWidget(self.sector_table)
        self.splitter.addWidget(left)

        # 右：个股明细
        right = QWidget()
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(0, 0, 0, 0)
        rlay.setSpacing(2)

        # 龙头迷你 K 线
        self.kline_lbl = QLabel("─" * 40)
        self.kline_lbl.setFont(QFont("Courier New", 11))
        self.kline_lbl.setStyleSheet(
            "background:#0d1b2a;color:#00ff88;padding:3px 6px;border-radius:3px;"
        )
        rlay.addWidget(self.kline_lbl)

        # 🚀 [NEW] Sorting State Initialization
        self._sector_sort_col = 1 # Default: Score
        self._sector_sort_asc = False 
        self._watchlist_sort_col = 4 # Default: Time
        self._watchlist_sort_asc = False

        self.leader_lbl = QLabel("")
        self.leader_lbl.setStyleSheet("color:#FF6666;font-weight:bold;font-size:12px;")
        self.leader_lbl.setWordWrap(True) # [FIX] 防止长过滤条件撑开窗口宽度
        rlay.addWidget(self.leader_lbl)

        # 个股表（带排序）
        COLS = [self.col_map.get(col_key, col_key) for col_key in self.stock_cols]
        self.stock_table = QTableWidget(0, len(COLS))
        self.stock_table.setHorizontalHeaderLabels(COLS)
        hdr = self.stock_table.horizontalHeader()
        if hdr:
            hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
            # 🚀 动态设置各列初始宽度与伸缩行为
            for col_idx, col_key in enumerate(self.stock_cols):
                width = self.col_width_map.get(col_key, 80)
                self.stock_table.setColumnWidth(col_idx, width)
            
            # 最后一列设置为自动拉伸，确保前面的列位置固定
            hdr.setSectionResizeMode(len(COLS)-1, QHeaderView.ResizeMode.Stretch)
            
            hdr.sectionClicked.connect(self._on_header_clicked)
        self.stock_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.stock_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.stock_table.customContextMenuRequested.connect(self._show_context_menu)
        self.stock_table.cellClicked.connect(self.on_stock_clicked)  # 点击联动
        self.stock_table.cellDoubleClicked.connect(self._on_stock_double_clicked) # 双击放大
        self.stock_table.currentCellChanged.connect(self.on_stock_cell_changed) # 键盘光标联动
        self.stock_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.stock_table.setAlternatingRowColors(True)
        self.stock_table.setFont(QFont("Microsoft YaHei", 9))
        self.stock_table.setSortingEnabled(False)   # 手动排序
        if "trend" in self.stock_cols:
            self.stock_table.setItemDelegateForColumn(self.stock_cols.index("trend"), TrendDelegate(self)) # [FIX] 对准分时走势列
        self.stock_table.horizontalHeader().sortIndicatorChanged.connect(lambda: self.stock_table.scrollToTop())
        vh = self.stock_table.verticalHeader()
        if vh: vh.setDefaultSectionSize(32) # 紧凑行高
        rlay.addWidget(self.stock_table)
        self.splitter.addWidget(right)

        # [MODIFIED] Default ratio 4.5:5.5
        self.splitter.setSizes([495, 605]) 
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)

        # ── [NEW] 底部：当日重点表 (Watchlist) ───────────────────────────
        self.v_splitter = QSplitter(Qt.Orientation.Vertical)
        self.v_splitter.setChildrenCollapsible(False)
        self.v_splitter.addWidget(self.splitter)

        self.watchlist_group = QGroupBox("") # [RECOVERY] 原生标题置空以腾出空间
        self.watchlist_group.setStyleSheet("QGroupBox { border: 1px solid #333; margin-top: 0.5em; } QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 3px; }")
        w_lay = QVBoxLayout(self.watchlist_group)
        w_lay.setContentsMargins(2, 6, 2, 2)
        
        # [NEW] 宏观过滤状态显示 (位于当日重点表顶部右侧)
        # [RECOVERY] 整合标题与按钮至单行
        h_header_lay = QHBoxLayout()
        h_header_lay.setContentsMargins(5, 2, 5, 0)
        h_header_lay.setSpacing(10)
        
        # 自定义标题 Label，模仿 QGroupBox 样式
        self.watchlist_title_lbl = QLabel("📋 当日重点表")
        self.watchlist_title_lbl.setStyleSheet("font-weight:bold; color:#aad4ff; font-family: Microsoft YaHei; font-size: 12px;")
        h_header_lay.addWidget(self.watchlist_title_lbl)
        
        h_header_lay.addStretch()
        
        self.macro_info_lbl = QLabel("")
        self.macro_info_lbl.setStyleSheet("color: #00ff88; font-weight: bold; font-family: Microsoft YaHei;")
        h_header_lay.addWidget(self.macro_info_lbl)
        
        # [NEW] 写入板块功能按钮 - 移至右侧并缩小尺寸
        # [NEW] 手动强制持久化按钮
        self.btn_manual_persist = QPushButton("💾 强制保存")
        self.btn_manual_persist.setToolTip("手动强制持久化竞价与赛马数据（无视时间限制与检查）")
        self.btn_manual_persist.setStyleSheet("QPushButton { background: #2b3a4a; color: #aad4ff; font-size: 11px; padding: 1px 5px; border: 1px solid #4a6fa5; border-radius: 3px; } QPushButton:hover { background: #3b4e63; }")
        self.btn_manual_persist.clicked.connect(self._manual_persist_data)
        h_header_lay.addWidget(self.btn_manual_persist)

        self.btn_dna_audit_watchlist = QPushButton("🧬 DNA审计")
        self.btn_dna_audit_watchlist.setToolTip("执行批量 DNA 审计与特征提炼分析")
        self.btn_dna_audit_watchlist.setStyleSheet("QPushButton { background: #333; color: white; font-size: 11px; padding: 1px 5px; border: 1px solid #555; border-radius: 3px; } QPushButton:hover { background: #444; }")
        self.btn_dna_audit_watchlist.clicked.connect(lambda: self._run_dna_audit_selected(self.watchlist_table))
        h_header_lay.addWidget(self.btn_dna_audit_watchlist)

        self.btn_append_blk = QPushButton("➕ 追加板块")
        self.btn_append_blk.setToolTip("将当前重点表数据‘追加’到 TDX 自定义板块")
        self.btn_append_blk.setStyleSheet("QPushButton { background: #1a2a1a; color: #00ff88; font-size: 11px; padding: 1px 5px; border: 1px solid #00ff88; border-radius: 3px; } QPushButton:hover { background: #1b3d1b; }")
        self.btn_append_blk.clicked.connect(lambda: self.write_to_blk(append=True))
        h_header_lay.addWidget(self.btn_append_blk)

        self.btn_rewrite_blk = QPushButton("📝 覆写板块")
        self.btn_rewrite_blk.setToolTip("将当前重点表数据‘覆写’到 TDX 自定义板块")
        self.btn_rewrite_blk.setStyleSheet("QPushButton { background: #2a1a1a; color: #ff6060; font-size: 11px; padding: 1px 5px; border: 1px solid #ff6060; border-radius: 3px; } QPushButton:hover { background: #3d1b1b; }")
        self.btn_rewrite_blk.clicked.connect(lambda: self.write_to_blk(append=False))
        h_header_lay.addWidget(self.btn_rewrite_blk)
        w_lay.addLayout(h_header_lay)
        
        W_COLS = ['代码', '名称', '涨幅%', '核心板块', '触发时间', '分值', '状态/原因']
        self.watchlist_table = QTableWidget(0, len(W_COLS))
        self.watchlist_table.setHorizontalHeaderLabels(W_COLS)
        self.watchlist_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # self.watchlist_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.watchlist_table.verticalHeader().setVisible(False)
        self.watchlist_table.verticalHeader().setDefaultSectionSize(25) # 紧凑行高
        self.watchlist_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.watchlist_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.watchlist_table.setAlternatingRowColors(True)
        self.watchlist_table.setFont(QFont("Microsoft YaHei", 9))
        self.watchlist_table.setSortingEnabled(False) # [PURE PYTHON SORT]
        self.watchlist_table.horizontalHeader().sectionClicked.connect(self._on_watchlist_header_clicked)
        # [NEW] 排序后自动滚动到顶部
        self.watchlist_table.horizontalHeader().sortIndicatorChanged.connect(lambda: self.watchlist_table.scrollToTop())
        
        # 启用右键菜单支持 (用于联动活跃板块)
        self.watchlist_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.watchlist_table.customContextMenuRequested.connect(self._on_watchlist_context_menu)
        
        # [FIX] 补齐联动信号
        self.watchlist_table.cellClicked.connect(self._on_watchlist_clicked)
        self.watchlist_table.cellDoubleClicked.connect(self._on_watchlist_dblclick)
        self.watchlist_table.currentCellChanged.connect(self._on_watchlist_cell_changed)
        
        w_lay.addWidget(self.watchlist_table)
        self.v_splitter.addWidget(self.watchlist_group)
        self.v_splitter.setSizes([500, 180]) # 默认分配比例
        
        root.addWidget(self.v_splitter, 1)   # stretch=1 撑满剩余高度

        # [NEW] 焦点监控：用于处理排序回顶与选中项跟踪的动态切换
        self._last_focused_widget = None
        for table in [self.sector_table, self.stock_table, self.watchlist_table]:
            table.installEventFilter(self)
            table._reset_on_next_sort = False
            
        # [🚀 最终关联] 确保所有组件初始化完成后才开启持久化监听
        self.stock_table.horizontalHeader().sectionResized.connect(self._save_ui_state)
        self.sector_table.horizontalHeader().sectionResized.connect(self._save_ui_state)
        self.watchlist_table.horizontalHeader().sectionResized.connect(self._save_ui_state)

    # ------------------------------------------------------------------ helpers
    def eventFilter(self, obj, event):
        """[UX] 监控焦点切换，自动处理排序重置逻辑"""
        if event.type() == QEvent.Type.FocusIn:
            if obj in [self.sector_table, self.stock_table, self.watchlist_table]:
                if self._last_focused_widget != obj:
                    obj._reset_on_next_sort = True
                    self._last_focused_widget = obj
                    # logger.debug(f"[Focus] Reset sort top for {obj.objectName()}")
        return super().eventFilter(obj, event)

    def _make_cb(self, text: str, key: str, layout: QHBoxLayout) -> QCheckBox:
        cb = QCheckBox(text)
        cb.setChecked(self.detector.strategies[key]['enabled'])
        cb.stateChanged.connect(self._on_strategy_changed)
        layout.addWidget(cb)
        return cb

    @staticmethod
    def _make_spin(lo, hi, step, val) -> QDoubleSpinBox:
        sp = QDoubleSpinBox()
        sp.setRange(lo, hi)
        sp.setSingleStep(step)
        sp.setValue(val)
        sp.setMinimumWidth(50)
        return sp

    @staticmethod
    def _sep() -> QFrame:
        f = QFrame()
        f.setFrameShape(QFrame.Shape.VLine)
        f.setStyleSheet("color:#555;")
        return f

    # ------------------------------------------------------------------ data
    def refresh_data(self, force=False):
        """[COMPAT] 强制刷新并恢复实时数据展示"""
        if force:
            self._last_data_version = -1 # 强制触发重绘
            
        # 如果处于历史模式且被强制触发，可能是切回实时的指令
        if self._is_history_mode and force:
            self.detector.in_history_mode = False
            self._is_history_mode = False
            self.btn_live.setVisible(False)
            
        self.manual_refresh()

    def manual_refresh(self):
        """手动触发评分计算和 UI 刷新 (增加防抖和状态反馈)"""
        if not hasattr(self, 'btn_refresh'): return
        
        # [NEW] 历史模式专门路径
        if self._is_history_mode:
            self._refresh_sector_list()
            self._populate_watchlist()
            # [FIX] 搜索时右侧表无法及时更新：强制同步当前板块详情
            if self.sector_table.currentRow() >= 0:
                self._on_sector_table_selection_changed(link_software=False)
            return

        try:
            # 1. 按钮防抖与反馈
            self.btn_refresh.setEnabled(False)
            self.btn_refresh.setText("扫描中...")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("⏳ [计算中] 正在扫描板块动量评分...")
                self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")
            
            # [FIX] 利用现有的 QThread (_worker) 安全执行
            if hasattr(self, '_worker'):
                # self.detector.reset_observation_anchors() # [REM] 手动刷新不再重置锚点，防止涨跌变动被清零
                with self._update_lock:
                    self._force_update_requested = True
                
                if hasattr(self.main_window, 'df_all') and self.main_window.df_all is not None:
                    # 如果有实盘数据，推入队列，触发计算
                    self.on_realtime_data_arrived(
                        self.main_window.df_all,
                        force_update=True,
                        score_if_needed=True,
                        force_score=True,
                    )
                else:
                    # 否则触发全量异步 sweep
                    self._worker.trigger_recalc()
            
            # 使用更安全的定时恢复 (避免已销毁组件的 lambda crash)
            QTimer.singleShot(2500, self._restore_refresh_button_state)
            
        except Exception as e:
            logger.error(f"Manual refresh failed: {e}")
            self._restore_refresh_button_state()

    def _restore_refresh_button_state(self):
        """安全恢复刷新按钮状态"""
        try:
            if hasattr(self, 'btn_refresh'):
                self.btn_refresh.setEnabled(True)
                self.btn_refresh.setText("刷新 🔄")
        except RuntimeError: pass # Handle C++ object deleted

    def _run_sbc_test(self, use_live: bool, code: str = None, extra_lines: dict = None, is_multi: bool = None):
        """调用 SBC 信号验证逻辑"""
        # 检查是否已有线程正在运行
        if hasattr(self, '_sbc_thread') and self._sbc_thread.isRunning():
            QMessageBox.information(self, "请稍候", f"后台正在对 {self._sbc_thread.code} 进行验证，请等待完成后再试。")
            return

        if not code:
            code = self._get_selected_stock()
            
        if not code:
            QMessageBox.warning(self, "未选中个股", "请在个股表或重点表中先选中一只个股再执行测试。")
            return
            
        if is_multi is None:
            from PyQt6.QtGui import QGuiApplication
            from PyQt6.QtCore import Qt
            modifiers = QGuiApplication.keyboardModifiers()
            is_multi_window = bool(modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier))
        else:
            is_multi_window = is_multi

        self._sbc_test_is_multi = is_multi_window
        
        # 尝试获取主窗口的 HDF5 锁
        hdf5_lock = getattr(self.main_window, 'hdf5_mutex', None)
        
        # 记录正在测试的状态
        status_msg = f"正在测试 {code} ({'实时' if use_live else '回放'})..."
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText(f"⏳ {status_msg}")
            self.status_lbl.setStyleSheet("color: yellow; font-weight: bold;")
        
        # 创建并启动后台线程
        self._sbc_thread = SBCTestThread(code, use_live, hdf5_lock=hdf5_lock, extra_lines=extra_lines)
        self._sbc_thread.finished_data.connect(self._on_sbc_test_finished)
        self._sbc_thread.error_occurred.connect(self._on_sbc_test_error)
        self._sbc_thread.start()
        
        logger.info(f"⏳ SBC 信号测试已启动后台线程: {code} (Live Mode: {use_live})")

    def _on_score_finished_callback(self):
        """[ROOT-FIX] 打分分片计算全部结束后的回调。
        通过 QObject 信号桥梁将刷新动作安全、线程合规地调度回主线程，彻底消除 QTimer 警告！"""
        if getattr(getattr(self, 'main_window', None), '_is_closing', False):
            return
        logger.debug("🔔 [SectorPanel] Async scoring completed. Triggering UI refresh via SignalBridge.")
        # 后台评分完成遵守行情刷新间隔；强制刷新仅由用户操作或首次就绪请求。
        with self._update_lock:
            if not getattr(self, '_has_scoring_result', False):
                self._has_scoring_result = True
                self._force_update_requested = True
        if hasattr(self, '_worker') and self._worker is not None:
            self._worker.data_updated.emit(None)

    def _on_detector_ready(self):
        """[ROOT-FIX] 异步加载回调：数据就绪后通过 SignalBridge 触发首次刷新，绝对防范跨线程 Timer 崩溃"""
        if getattr(getattr(self, 'main_window', None), '_is_closing', False):
            return
        logger.debug("📡 [SectorPanel] Detector data ready, triggering initial refresh via SignalBridge.")
        with self._update_lock:
            self._force_update_requested = True
        
        if hasattr(self, '_worker') and self._worker is not None:
            self._worker.data_updated.emit(None)

    def _on_sbc_test_finished(self, data: dict):
        """SBC 测试完成回调"""
        if getattr(self.main_window, '_is_closing', False):
            return
        try:
            # 动态导入可视化函数
            try:
                from stock_visual_utils import show_chart_with_signals
            except ImportError:
                from stock_standalone.stock_visual_utils import show_chart_with_signals
            
            # 管理窗口引用，防止被回收
            if not hasattr(self, '_sbc_test_windows'):
                self._sbc_test_windows = []
            
            # [CLEANUP] Remove destroyed windows
            self._sbc_test_windows = [w for w in self._sbc_test_windows if w and not w.isHidden()]
            
            is_multi = getattr(self, '_sbc_test_is_multi', False)
            existing_win = self._sbc_test_windows[-1] if self._sbc_test_windows and not is_multi else None
            
            # 使用返回的结果包调用可视化
            win = show_chart_with_signals(
                data["viz_df"],
                data["signals"],
                data["title"],
                avg_series=data["avg_series"],
                time_labels=data["time_labels"],
                use_line=data["use_line"],
                extra_lines=data.get("extra_lines"),
                existing_win=existing_win
            )
            
            if win and win not in self._sbc_test_windows:
                self._sbc_test_windows.append(win)
                logger.debug(f"✅ SBC 可视化窗口已创建: {data['title']}")
            
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText(f"✅ SBC 测试完成: {data['title']}")
                self.status_lbl.setStyleSheet("color: #00FF00; font-weight: bold;")
                # 5秒后还原
                QTimer.singleShot(5000, lambda: self.status_lbl.setText("准备就绪"))
                
        except Exception as e:
            logger.error(f"SBC 可视化显示失败: {e}")
            self._on_sbc_test_error(f"渲染图表失败: {str(e)}")

    def _on_sbc_test_error(self, err_msg: str):
        """线程出错回调"""
        logger.error(f"❌ SBC 测试线程出错: {err_msg}")
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText("❌ SBC 错误")
            self.status_lbl.setStyleSheet("color: red; font-weight: bold;")
        QMessageBox.critical(self, "SBC 测试错误", err_msg)

    def _manual_persist_data(self):
        """手动强制持久化竞价与赛马数据，无视时间限制与检查"""
        if not getattr(self, 'detector', None):
            QMessageBox.warning(self, "保存失败", "探测器尚未初始化，无法保存。")
            return
        
        try:
            logger.info("⏳ 手动触发强制持久化竞价与赛马数据 (无视时间与检查)...")
            self.detector.update_scores(skip_evaluate=True)
            self.detector.save_persistent_data(force=True, bypass_checks=True)
            logger.info("✅ 竞价与赛马数据手动强制持久化保存成功。")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("💾 竞价数据已强制保存")
                self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")
                QTimer.singleShot(3000, lambda: self.status_lbl.setText("准备就绪"))
            QMessageBox.information(self, "保存成功", "竞价与赛马数据已成功强制持久化落盘！")
        except Exception as e:
            logger.error(f"❌ 手动强制持久化失败: {e}")
            QMessageBox.critical(self, "保存出错", f"手动持久化发生异常: {str(e)}")

    # ── [NEW] TDX Block Support ─────────────────────────────────────
    def write_to_blk(self, append=True):
        """将当前显示的重点表数据写入通达信板块"""
        codes = []
        for row in range(self.watchlist_table.rowCount()):
            item = self.watchlist_table.item(row, 0)
            if item:
                # 去除图标等非数字字符
                code = re.sub(r'[^\d]', '', item.text())
                if code:
                    codes.append(code)
        
        if not codes:
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("⚠️ 重点表无数据，取消写入")
            return
            
        # 确定板块名称：优先从全局获取，否则使用默认值
        blkname = getattr(cct.CFG, 'sector_write_blk',  "061.blk")

        if hasattr(self.main_window, 'global_values'):
            blkname = self.main_window.global_values.getkey("blkname") or "060.blk"
        
        try:
            # 统一路径获取方式
            if not hasattr(tdd, 'get_tdx_dir_blocknew'):
                 # Fallback to cct or a standard path if tdd doesn't have it (though grep showed it's in cct)
                 # Grep results showed: JohnsonUtil\commonTips.py:2989:def get_tdx_dir_blocknew():
                 # And instock_MonitorTK.py:14575: block_path = tdd.get_tdx_dir_blocknew() + self.blkname
                 # This means tdd (tdx_data_Day) likely has it.
                 pass

            block_path = tdd.get_tdx_dir_blocknew() + blkname
            cct.write_to_blocknew(block_path, codes, append=append, doubleFile=False, keep_last=0, dfcf=False, reappend=True)
            
            # 反馈
            msg = f"wri ok: {blkname} count: {len(codes)}"
            logger.info(msg)
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText(f"✅ {msg}")
                self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")
            
            # [USER REQUEST] 如果有 status_var2 (在 instock_MonitorTK 中有)，则尝试同步
            if hasattr(self.main_window, 'status_var2'):
                host = self.main_window
                def _update_host_status():
                    if not getattr(host, '_is_closing', False):
                        host.status_var2.set(msg)
                if hasattr(host, '_put_deduped_task'):
                    host._put_deduped_task('sector_write_status', _update_host_status)
                elif hasattr(host, 'tk_dispatch_queue'):
                    host.tk_dispatch_queue.put_nowait(_update_host_status)
                
        except Exception as e:
            err_msg = f"写入板块失败: {e}"
            logger.error(err_msg)
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText(f"❌ {err_msg}")

    def _get_selected_stock(self) -> Optional[str]:
        """提取当前选中的个股代码"""
        # 1. 优先检查中间个股明细表
        row = self.stock_table.currentRow()
        if row >= 0:
            it = self.stock_table.item(row, 0)
            if it: return it.text()
            
        # 2. 兜底检查底部重点表
        row = self.watchlist_table.currentRow()
        if row >= 0:
            it = self.watchlist_table.item(row, 0)
            if it: return it.text()
            
        return None

    def on_realtime_data_arrived(
        self, df_all, force_update=False, score_if_needed=False, force_score=False
    ):
        """主线程调用，将数据推入后台线程避免卡顿 UI"""
        
        if self._is_history_mode:
            return

        try:
            explicit_score_request = bool(score_if_needed)
            auto_fallback_request = False
            if self._is_global_detector and not force_score:
                service = getattr(self.main_window, 'realtime_service', None)
                fallback_needed = (
                    df_all is not None
                    and not getattr(df_all, 'empty', True)
                    and (
                        service is None
                        or not getattr(service, 'is_ready', False)
                        or bool(getattr(service, 'paused', False))
                        or self._global_detector_is_empty()
                    )
                )
                if df_all is not None and not getattr(df_all, 'empty', True):
                    try:
                        fallback_needed = fallback_needed or not cct.get_work_time_duration()
                    except Exception:
                        fallback_needed = True
                auto_fallback_request = fallback_needed

            score_requested = bool(
                force_score or explicit_score_request or auto_fallback_request
            )
            if score_requested and not force_score and df_all is self._fallback_df:
                score_requested = False

            with self._update_lock:
                self._force_update_requested = self._force_update_requested or force_update

            previous_fallback_df = self._fallback_df
            if score_requested:
                self._fallback_df = df_all
            # 推入最新数据
            queued = self._worker.add_data(
                df_all, score_requested=score_requested, force_score=force_score
            )  # [THREAD-SAFETY] 外部调用点已提供不可变快照
            if score_requested and not queued:
                self._fallback_df = previous_fallback_df

        except Exception as e:
            import traceback
            traceback.print_exc()
            logger.error(f"[SectorBiddingPanel] queue realtime_data failed: {e}")

    def _on_worker_finished(self, _=None):
        """在主线程被调用，由后台真正计算完毕后触发UI更新"""
        if getattr(self, '_panel_closing', False):
            return
        self._ui_snapshot_ts = -1
        self._ui_snapshot_version = -1
        df = getattr(self._worker, 'latest_df', None)
        # [NEW] 捕获并更新最新的全量行情数据源，确保宏观查询使用的是包含 nclose, ral 等全量字段的 df
        if df is not None:
            if df is not getattr(self, '_last_source_df', None):
                self._macro_source_version = getattr(self, '_macro_source_version', 0) + 1
            self._last_source_df = df
        if hasattr(self, 'isVisible') and not self.isVisible():
            return
            
        try:
            now = time.time()
            
            # [ALIGN] 完全遵从 duration_sleep_time：后台数据刷新多慢，UI 就多慢。
            # 仅在用户触发（_force_update_requested）时可绕过时间门控立即刷新。
            try:
                limit = float(getattr(cct.CFG, 'duration_sleep_time', 30.0))
                limit = max(5.0, limit)  # 最低 5s，避免极端配置下失控；不再强制 1s
            except:
                limit = 30.0
                
            with self._update_lock:
                # 只有触发强制刷新（如用户交互）或行情周期到了才真正重绘
                should_refresh = self._force_update_requested or (now - self._last_refresh_ts >= limit) 
                if (not should_refresh or getattr(self, '_ui_refresh_pending', False)
                        or (hasattr(self, '_snapshot_retry_timer') and self._snapshot_retry_timer.isActive())):
                    return
                self._ui_refresh_pending = True
            
            QTimer.singleShot(0, self._flush_worker_refresh)

        except Exception as e:
            with self._update_lock:
                self._ui_refresh_pending = False
            logger.error(f"[SectorBiddingPanel] _on_worker_finished err: {e}")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText(f"❌ 刷新出错: {e}")
                self.status_lbl.setStyleSheet("color: #ff6666;")

    def _flush_worker_refresh(self):
        """同一批完成通知只渲染一次，宏查询使用执行时的最新行情。"""
        if getattr(self, '_panel_closing', False):
            return
        try:
            if hasattr(self, 'isVisible') and not self.isVisible():
                if hasattr(self, '_snapshot_retry_timer'):
                    self._snapshot_retry_timer.stop()
                return
            if hasattr(self, '_get_detector_ui_snapshot'):
                self._get_detector_ui_snapshot()
                if not getattr(self, '_ui_snapshot_fresh', True):
                    if hasattr(self, '_snapshot_retry_timer') and not self._snapshot_retry_timer.isActive():
                        self._snapshot_retry_timer.start(100)
                    return
            with self._update_lock:
                self._force_update_requested = False
            if getattr(self, '_is_macro_active', False) and getattr(self, '_macro_query_str', ''):
                self._run_macro_query_internal(self._macro_query_str, is_auto_refresh=True)
            self._refresh_sector_list()
            self._last_refresh_ts = time.time()
            host = getattr(self, 'main_window', None)
            hud = getattr(host, 'spatial_follow_hud', None)
            if hud and hud.isVisible():
                QTimer.singleShot(100, lambda: hud.update_hud_data(hud.sector_name))
        except Exception:
            logger.exception("[SectorBiddingPanel] UI refresh failed")
        finally:
            with self._update_lock:
                self._ui_refresh_pending = False

    @staticmethod
    def _copy_detector_ui_snapshot(detector):
        # A bounded wait in a worker; GUI callbacks never acquire detector locks.
        if not detector._lock.acquire(timeout=0.05):
            return None
        try:
            version = detector.data_version
            def copy_row(info):
                row = dict(info)
                for key in ('followers', 'race_candidates'):
                    if key in row:
                        row[key] = [dict(item) if isinstance(item, dict) else item
                                    for item in row[key]]
                return row
            sectors = [dict(copy_row(info), sector=info.get('sector', name))
                       for name, info in detector.active_sectors.items() if isinstance(info, dict)]
            snapshot = (sectors, [copy_row(info) for info in detector.daily_watchlist.values()])
        finally:
            detector._lock.release()
        sectors.sort(key=lambda row: row.get('score', 0), reverse=True)
        return version, snapshot

    def _get_detector_ui_snapshot(self):
        detector = getattr(self, 'detector', None)
        if detector is None:
            self._ui_snapshot_fresh = True
            return getattr(self, '_ui_detector_snapshot', ([], []))
        future = getattr(self, '_ui_snapshot_future', None)
        if future is not None and future.done():
            self._ui_snapshot_future = None
            try:
                result = future.result()
                if result is not None:
                    self._ui_snapshot_version, self._ui_detector_snapshot = result
                    self._ui_snapshot_ts = time.monotonic()
                    # Render a completed coherent frame even if another tick has
                    # arrived; requiring exact latest version would starve UI.
                    self._ui_snapshot_fresh = True
                    return self._ui_detector_snapshot
            except Exception:
                logger.exception('Detector UI snapshot preparation failed')
        if (hasattr(self, '_ui_detector_snapshot') and
                getattr(self, '_ui_snapshot_version', -1) == getattr(detector, 'data_version', -1)):
            self._ui_snapshot_fresh = True
            return self._ui_detector_snapshot
        if getattr(self, '_ui_snapshot_future', None) is None and not getattr(self, '_panel_closing', False):
            executor = self._get_table_prepare_executor()
            self._ui_snapshot_future = executor.submit(type(self)._copy_detector_ui_snapshot, detector)
        self._ui_snapshot_fresh = False
        if (not getattr(self, '_panel_closing', False) and
                not self._snapshot_retry_timer.isActive()):
            self._snapshot_retry_timer.start(100)
        return getattr(self, '_ui_detector_snapshot', ([], []))

    def _get_ui_active_sectors(self):
        return self._get_detector_ui_snapshot()[0]

    def _get_ui_daily_watchlist(self):
        return self._get_detector_ui_snapshot()[1]

    def _refresh_sector_list(self, reset_to_top: bool = False):
        self._start_table_render(self.sector_table, self._iter_sector_rows(reset_to_top))

    @staticmethod
    def _prepare_sector_rows(sectors, favorite_sectors, favorite_stocks, options, col, asc):
        from types import SimpleNamespace
        self = SimpleNamespace(**options)
        self._evaluate_search_condition = lambda query, row: SectorBiddingPanel._evaluate_search_condition(None, query, row)
        self._get_filtered_stock_count = lambda data, favorites: SectorBiddingPanel._get_filtered_stock_count(self, data, favorites)
        sectors = [dict(row) for row in sectors]
        # 计算每个板块符合当前过滤条件的个股数并存入 _filtered_count
        for sdata in sectors:
            sdata['_filtered_count'] = self._get_filtered_stock_count(sdata, favorites=favorite_stocks)

        is_fav = lambda x: 1 if x.get('sector', '') in favorite_sectors else 0

        if col == 0: sectors.sort(key=lambda x: x.get('sector', ''), reverse=not asc)
        elif col == 1: sectors.sort(key=lambda x: x.get('score', 0), reverse=not asc)
        elif col == 2: sectors.sort(key=lambda x: x.get('avg_pct_diff', 0.0), reverse=not asc)
        elif col == 3: sectors.sort(key=lambda x: x.get('leader_name', ''), reverse=not asc)
        elif col == 4: sectors.sort(key=lambda x: x.get('_filtered_count', 0), reverse=not asc)

        sectors.sort(key=is_fav, reverse=True)

        return sectors

    def _iter_sector_rows(self, reset_to_top=False):
        favorite_sectors = self.favorite_sectors
        favorite_stocks = self.favorite_stocks
        # 1. 安全检查
        if not hasattr(self, '_worker') or self._worker is None:
            return

        # 2. 状态判断：不再直接访问 Queue（关键修复）
        qsize = self._worker.df_queue.qsize() if self._worker else 0

        if qsize > 0:
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText(
                    f"📡 正在拉取个股分时 (队列: {qsize})..."
                )
                self.status_lbl.setStyleSheet(
                    "color: #FFD700; font-weight: bold;"
                )

        # 3. 获取板块数据
        sectors = list(self._get_ui_active_sectors())

        if not sectors:
            if hasattr(self, 'status_lbl') and qsize == 0:
                self.status_lbl.setText("📝 目前无满足门槛的活跃板块 (或正在计算中)")
                self.status_lbl.setStyleSheet("color: #AAAAAA;")

            self._cancel_table_render(self.stock_table)
            self.sector_table.setRowCount(0)
            self.stock_table.setRowCount(0)
            self.stock_table._last_populated_sector = None
            self._populate_watchlist()
            return

        now_str = datetime.now().strftime("%H:%M:%S")
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText(
                f"✅ 刷新完成 ({now_str}) | 活跃板块: {len(sectors)}"
            )
            self.status_lbl.setStyleSheet("color: #aad4ff; font-weight: bold;")

        # 4. 记住选中项 (为复用做准备)
        selected_sector = ""
        items = self.sector_table.selectedItems()
        if items:
            selected_sector = self.sector_table.item(items[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        selection_serial = self._sector_selection_serial
        target_row = -1

        # [NEW] 5. Python Level Sorting
        col, asc = self._sector_sort_col, self._sector_sort_asc
        
        # # [NEW] 应用宏观查询过滤到板块列表
        # if self._is_macro_active:
        #     filtered_sectors = []
        #     for s in sectors:
        #         # 判准逻辑：如果板块龙头或跟随者中有任何一个满足宏观查询，则显示该板块
        #         all_involved = [s.get('leader')] + [f.get('code') for f in s.get('followers', [])]
        #         if any(c in self._macro_filtered_codes for c in all_involved if c):
        #             filtered_sectors.append(s)
        #     sectors = filtered_sectors

        options = {
            '_active_search_query': getattr(self, '_active_search_query', ''),
            '_force_show_all_in_stock_table': getattr(self, '_force_show_all_in_stock_table', False),
            '_is_macro_active': self._is_macro_active,
            '_macro_filtered_codes': frozenset(self._macro_filtered_codes),
        }
        sectors = yield from self._prepare_table_rows(
            'sectors', type(self)._prepare_sector_rows, sectors, favorite_sectors,
            favorite_stocks, options, col, asc)

        # 6. 表格渲染 (Dirty Check Update)
        current_rows = self.sector_table.rowCount()
        new_count = len(sectors)
        if current_rows != new_count:
            self.sector_table.setRowCount(new_count)

        # 6. 填充数据 (Reuse & Diff Update)
        for i, sdata in enumerate(sectors):
            sn = sdata['sector']
            sc = sdata['score']
            tags = sdata.get('tags', '')
            lp = sdata.get('leader_pct', 0)
            ln = sdata.get('leader_name', '未知')
            fc = sdata.get('_filtered_count', 0)

            # Pre-compute search blob (avoid concat in eval)
            sdata['_search_blob'] = f"{sn} {tags} {ln}".lower()

            if sc >= 15:
                color = self._color_red
                icon_char = "🔥"
            elif sc >= 8:
                color = self._color_orange
                icon_char = "⚡"
            else:
                color = self._color_gray
                icon_char = "📊"

            # Col 0: Name
            display_name = f"⭐ {icon_char} {sn}" if sn in favorite_sectors else f"{icon_char} {sn}"
            self._update_cell(self.sector_table, i, 0, display_name, 
                            color=color, user_role=sn)

            avg_pct_diff = sdata.get('avg_pct_diff', 0.0)

            # Col 1: Score (强度)
            self._update_cell(self.sector_table, i, 1, f"{sc:.1f}", 
                            color=color, alignment=Qt.AlignmentFlag.AlignCenter, 
                            is_numeric=True)

            # Col 2: Avg Pct (Rise/Fall)
            diff_text = f"{avg_pct_diff:+.2f}%" if avg_pct_diff != 0 else "0.00%"
            diff_color = self._color_red if avg_pct_diff > 0 else (self._color_green if avg_pct_diff < 0 else color)
            self._update_cell(self.sector_table, i, 2, diff_text, 
                            color=diff_color, alignment=Qt.AlignmentFlag.AlignCenter, 
                            is_numeric=True)

            # Col 3: Leader
            self._update_cell(self.sector_table, i, 3, f"{ln} ({lp:+.1f}%)", 
                            alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

            # Col 4: cout (符合条件的个股数量)
            self._update_cell(self.sector_table, i, 4, str(fc), 
                            color=color, alignment=Qt.AlignmentFlag.AlignCenter, 
                            is_numeric=True)

            # Col 5: Tags
            display_tags = f"[★重点] {tags}" if sn in favorite_sectors else tags
            self._update_cell(self.sector_table, i, 5, display_tags, font=self._small_font)

            if sn == selected_sector:
                target_row = i
            yield

        # 8. 默认选中
        if target_row >= 0 and selection_serial == self._sector_selection_serial and not reset_to_top:
            self.sector_table.selectRow(target_row)
        elif not self.sector_table.selectedItems() and self.sector_table.rowCount() > 0:
            self.sector_table.selectRow(0)
            
        if reset_to_top and self.sector_table.rowCount() > 0:
            self.sector_table.selectRow(0)
            self.sector_table.scrollToTop()

        self._ui_refreshing = False

        # 9. 联动刷新 (手动触发时，由于 _ui_refreshing=False，可以正常执行)
        if self.sector_table.selectedItems():
            self._on_sector_table_selection_changed(link_software=False)

        # 10. 状态栏最终更新
        sub_cnt = len(self.detector._subscribed)
        sess = self._session_str()

        if hasattr(self, '_active_search_query') and self._active_search_query:
            self.status_lbl.setText(
                f"[{sess}] 过滤模式 | 关键字: {self._active_search_query}"
            )
        else:
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText(
                    f"[{sess}] 订阅:{sub_cnt}  活跃板块:{len(sectors)}"
                )

        # 11. 重点表刷新
        self._populate_watchlist()

    def _on_dragon_3d_clicked(self):
        """切换龙头追踪模式 (循环：普通 -> 三日 -> 五日 -> 七日 -> 十日)"""
        if self._watchlist_mode == "NORMAL":
            self._watchlist_mode = "DRAGON_3D"
            self.btn_dragon_3d.setStyleSheet("background-color: #ff9900; color: #ffffff; font-weight: bold; border-radius: 4px; border: 1px solid #ffffff;")
            self.btn_dragon_3d.setText("🐉 龙头五日")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("💡 已切换至 [龙头三日跟踪] 视角 (基准: 3日内最早)")
        elif self._watchlist_mode == "DRAGON_3D":
            self._watchlist_mode = "DRAGON_5D"
            self.btn_dragon_3d.setStyleSheet("background-color: #cc0000; color: #ffffff; font-weight: bold; border-radius: 4px; border: 1px solid #ffffff;")
            self.btn_dragon_3d.setText("🐉 龙头七日")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("🔥 已切换至 [龙头五日跟踪] 视角 (基准: 5日内最早)")
        elif self._watchlist_mode == "DRAGON_5D":
            self._watchlist_mode = "DRAGON_7D"
            self.btn_dragon_3d.setStyleSheet("background-color: #008080; color: #ffffff; font-weight: bold; border-radius: 4px; border: 1px solid #ffffff;")
            self.btn_dragon_3d.setText("🐉 龙头十日")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("🛸 已切换至 [龙头七日跟踪] 视角 (基准: 7日内最早)")
        elif self._watchlist_mode == "DRAGON_7D":
            self._watchlist_mode = "DRAGON_10D"
            self.btn_dragon_3d.setStyleSheet("background-color: #990099; color: #ffffff; font-weight: bold; border-radius: 4px; border: 1px solid #ffffff;")
            self.btn_dragon_3d.setText("📋 当日重点")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("🚀 已切换至 [龙头十日跟踪] 视角 (基准: 10日内最早)")
        else:
            self._watchlist_mode = "NORMAL"
            self.btn_dragon_3d.setStyleSheet("background-color: #1a2a3a; color: #ff9900; font-weight: bold; border-radius: 4px; border: 1px solid #ff9900;")
            self.btn_dragon_3d.setText("🐉 龙头三日")
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("💡 已切换至 [当日重点] 视角")
        
        # 立即局部刷新重点表
        self._populate_watchlist()
        
    # ------------------------------------------------------------------ sector select
    def _on_sector_table_selection_changed(self, link_software=True):
        """板块表选中项变更 → 刷新个股列表"""
        if getattr(self, '_ui_refreshing', False):
            return
        if link_software:
            self._sector_selection_serial += 1
            
        curr_row = self.sector_table.currentRow()
        if curr_row < 0:
            self._cancel_table_render(self.stock_table)
            self.stock_table.setRowCount(0)
            return

        # 获取当前单元格的内容，Data 被存在第一列
        item = self.sector_table.item(curr_row, 0)
        if not item: return
        
        sn = item.data(Qt.ItemDataRole.UserRole)
        # [OPTIMIZE] 仅当版本变化或强制请求时更新
        current_version = getattr(self.detector, 'data_version', 0)
        
        # 遍历探测器中的活跃板块，找到匹配的数据
        for d in self._get_ui_active_sectors():
            if d['sector'] == sn:
                # [OPTIMIZE] 检查是否需要更新
                with self._update_lock:
                    force = self._force_update_requested
                
                # [UX] 响应个股标题点击传导的重置信号，或者检测到板块切换时也自动回顶
                reset_to_top = getattr(self.stock_table, '_temp_reset_to_top', False)
                if not reset_to_top:
                    last_sect = getattr(self.stock_table, '_last_populated_sector', None)
                    if last_sect != sn:
                        reset_to_top = True

                self.stock_table._temp_reset_to_top = False # 消费掉
                    
                self._populate_table(d, reset_to_top=reset_to_top)
                
                # [NEW] 联动逻辑：如果是用户光标切换（且不是正在刷新的静默状态），自动联动龙头
                if link_software and self.sector_table.hasFocus():
                    leader_code = d.get('leader')
                    if leader_code:
                        self._link_code(leader_code, focus_widget=self.sector_table)
                
                # 同步更新 HUD 状态
                if hasattr(self.main_window, 'spatial_follow_hud') and self.main_window.spatial_follow_hud is not None:
                    if self.main_window.spatial_follow_hud.isVisible():
                        try:
                            self.main_window.spatial_follow_hud.update_hud_data(sn)
                        except Exception as e:
                            logger.error(f"[HUD Sync] Failed to update HUD for sector {sn}: {e}")
                return

    def _on_sector_table_cell_clicked(self, row, col):
        """点击板块表单元格 → 自动联动龙头"""
        item = self.sector_table.item(row, 0)
        if not item: return
        
        sn = item.data(Qt.ItemDataRole.UserRole)
        for d in self._get_ui_active_sectors():
            if d['sector'] == sn:
                # 无论点击哪一列，都联动该板块的龙头
                self._link_code(d['leader'], focus_widget=self.sector_table)
                break

    def _on_sector_table_dblclick(self, row, col):
        """双击板块行 → 将龙头代码同步联动 (TK/Qt) + 复制板块名称"""
        item = self.sector_table.item(row, 0)
        if not item: return
        
        sn = item.data(Qt.ItemDataRole.UserRole)
        # 复制板块名称到剪贴板
        self._copy_to_clipboard(str(sn))
        
        for d in self._get_ui_active_sectors():
            if d['sector'] == sn:
                # 执行代码联动 (Link Code)
                self._link_code(d['leader'])
                break

    # [DEPRECATED] 兼容性占位
    def _on_sector_selected(self, cur, _prev):
        pass

    def _on_sector_dblclick(self, item):
        pass

    # ------------------------------------------------------------------ Event Handling
    def eventFilter(self, source, event):
        """拦截并处理特定组件的底层事件"""
        # 🛡️ [FIXED] 针对 "wrapped C/C++ object has been deleted" 异常的极致加固
        # 统一保护搜索/查询框的历史删除按钮交互，支持 search_input 与 query_input
        for attr_name in ['search_input', 'query_input']:
            try:
                combo = getattr(self, attr_name, None)
                # 必须检查 combo 及其视图是否还存活
                if combo is not None and not isinstance(combo, str):
                    view = combo.view()
                    if view and source == view.viewport():
                        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                            pos = event.pos()
                            index = view.indexAt(pos)
                            if index.isValid():
                                visual_rect = view.visualRect(index)
                                # 模拟 option 以复用 Delegate 的位置算法
                                option = QStyleOptionViewItem()
                                option.rect = visual_rect
                                
                                btn_rect = SearchHistoryDelegate.get_btn_rect(option)
                                if btn_rect.contains(pos):
                                    # 确认为删除按钮点击
                                    if index.data() != "龙头":
                                        if attr_name == 'search_input':
                                            self._delete_history_item_by_row(index.row())
                                        else:
                                            # query_input 暂时仅作交互拦截，不联动底层删除
                                            pass
                                    return True
            except (RuntimeError, AttributeError, Exception):
                # 捕获并跳过所有 C++ 对象销毁相关的底层错误
                continue
        
        return super().eventFilter(source, event)
        

    # ------------------------------------------------------------------ search functionality
    def _on_search_triggered(self):
        query = self.search_input.currentText().strip()
        if not query:
            query = self.search_input.placeholderText().replace("例如:", "").strip()
            self.search_input.setCurrentText(query)
        
        # [UX] 龙头特殊逻辑
        if query == "龙头":
            self._is_leader_search_mode = True
            self._active_search_query = ""
        else:
            self._is_leader_search_mode = False
            self._active_search_query = query
        
        self._force_show_all_in_stock_table = False # 重置特殊显示状态
        
        # [NEW] 维护历史记录 (置顶并去重)
        if query not in self._search_history:
            self._search_history.insert(0, query)
        else:
            self._search_history.remove(query)
            self._search_history.insert(0, query)
        
        # 保持 ComboBox 列表同步 (仅保留最近 20 条)
        self._search_history = self._search_history[:20]
        self._update_search_combo_list(current_text=query)
        
        self.manual_refresh()
        
    def _on_query_triggered(self):
        """执行宏观查询 (Stage 1 Filtering)"""
        # [MOD] 优先从 userData 获取原始查询语句，兼容 "备注 (查询)" 格式
        query = self.query_input.currentData()
        if query is None or not isinstance(query, str):
            query = self.query_input.currentText().strip()
        else:
            query = query.strip()
            
        # [NEW] 拆分 "备注 (逻辑)" 格式 (来自 UI 组合框显示)，优先提取核心逻辑以防 NameError
        if '(' in query and query.endswith(')'):
            m = _RE_QUERY_BRACKET.match(query)
            if m:
                p1, p2 = m.groups()
                # 判定为 UI 标签格式：左侧含中文/破折号，右侧含逻辑符且较长
                if _RE_CHINESE_COND.search(p1) and any(op in p2.lower() for op in ['>', '<', '=', '&', '|', 'and', 'or']):
                    logger.debug(f"🔍 [SectorPanel] Detached UI label '{p1}' from query.")
                    query = p2.strip()
        
        # [MOD] 宏搜索按反馈采用“只读模式”，不再自动写盘同步（仅由用户通过其他方式或不作持久化）

        # 2. 执行查询引擎逻辑
        if not query:
            self._reset_macro_filter()
        else:
            self._force_show_all_in_stock_table = True
            self._run_macro_query_internal(query)

        # 触发全局刷新
        self.manual_refresh()
        
        # [NEW] 强制将光标移至最前，确保长查询语句下备注(Note)可见
        if self.query_input.lineEdit():
            self.query_input.lineEdit().setCursorPosition(0)

    def _run_macro_query_internal(self, query: str, is_auto_refresh: bool = False):
        """One background query at a time, retaining only the newest pending request."""
        if getattr(self, '_panel_closing', False):
            return
        if query != self._macro_query_str:
            self._macro_filtered_codes = set()
        self._is_macro_active = True
        self._macro_query_str = query
        df = self._last_source_df
        if df is None or df.empty:
            if not is_auto_refresh:
                self.status_lbl.setText('🔭 等待首轮完整行情到达后即可查询...')
            return
        key = (query, self._macro_source_version)
        if key == self._macro_completed_key or key == self._macro_running_key:
            return
        self._macro_pending_job = (df, query, is_auto_refresh, key)
        if self._macro_future is None:
            self._start_macro_query()

    def _start_macro_query(self):
        job = self._macro_pending_job
        self._macro_pending_job = None
        if job is None or getattr(self, '_panel_closing', False):
            return
        df, query, auto, key = job
        self._macro_running_key = key

        def compute():
            try:
                frame = df.copy()
                if query_engine:
                    engine = type(query_engine)()
                    result = engine.execute(frame, query)
                    if engine.last_error:
                        return key, auto, len(df), set(), engine.last_error
                else:
                    result = frame.query(query)
                codes = set(result['code'].astype(str) if 'code' in result.columns
                            else result.index.astype(str))
                return key, auto, len(df), codes, ''
            except Exception as exc:
                logger.exception('[MacroQuery] 后台查询失败')
                return key, auto, len(df), set(), str(exc)

        def completed(future):
            if getattr(self, '_panel_closing', False) or future.cancelled():
                return
            try:
                self.macro_query_ready.emit(future.result())
            except RuntimeError:
                pass  # Qt object was destroyed during shutdown.
        try:
            executor = getattr(self.main_window, 'view_executor', None)
            if executor is None:
                from concurrent.futures import ThreadPoolExecutor
                executor = getattr(self, '_macro_owned_executor', None)
                if executor is None:
                    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bidding_query')
                    self._macro_owned_executor = executor
            self._macro_future = executor.submit(compute)
            self._macro_future.add_done_callback(completed)
        except RuntimeError:
            self._macro_future = None
            self._macro_running_key = None
            if not getattr(self, '_panel_closing', False):
                logger.exception('[MacroQuery] 无法提交查询')

    def _on_macro_query_ready(self, result):
        self._macro_future = None
        self._macro_running_key = None
        if getattr(self, '_panel_closing', False):
            return
        key, auto, source_count, codes, error = result
        try:
            if not self._is_macro_active or key[0] != self._macro_query_str:
                return
            self._macro_filtered_codes = codes
            self._macro_completed_key = key
            count = len(codes)
            if error:
                self.status_lbl.setText(f'❌ 查询语法错误: {error}')
                self.macro_info_lbl.setText('❌ 语法错误')
            else:
                if not auto:
                    self.status_lbl.setText(f'✅ 过滤完成: {count} 只个股 (Source: {source_count})')
                self.macro_info_lbl.setText(f'🔍 宏过滤: {count} 只命中')
                self.macro_info_lbl.setStyleSheet('color: #00ff88;' if count else 'color: #888888;')
            with self._update_lock:
                self._force_update_requested = True
                if not getattr(self, '_ui_refresh_pending', False):
                    self._ui_refresh_pending = True
                    QTimer.singleShot(0, self._flush_worker_refresh)
        finally:
            self._start_macro_query()

    def _on_query_history_context_menu(self, pos):
        """处理查询历史下拉项的右键删除逻辑"""
        index = self.query_input.view().indexAt(pos)
        if not index.isValid(): return
        item_text = self.query_input.itemText(index.row())
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2c3e50; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #34495e; }")
        del_action = menu.addAction("❌ 删除此条查询")
        if menu.exec(self.query_input.view().viewport().mapToGlobal(pos)) == del_action:
            self.query_input.removeItem(index.row())
            self._save_persistence()

    def _on_search_history_context_menu(self, pos):
        """处理搜索历史下拉项的右键删除逻辑"""
        index = self.search_input.view().indexAt(pos)
        if not index.isValid():
            return
        
        item_text = self.search_input.itemText(index.row())
        if item_text == "龙头": # 保留默认核心项
            return
            
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2c3e50; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #34495e; }")
        
        del_action = menu.addAction("❌ 删除此条记录")
        menu.addSeparator()
        clear_action = menu.addAction("🗑️ 清空所有历史")
        
        action = menu.exec(self.search_input.view().mapToGlobal(pos))
        if action == del_action:
            self._delete_history_item_by_row(index.row())
        elif action == clear_action:
            self._search_history = []
            self._update_search_combo_list()
            self._save_ui_state()

    def _delete_history_item_by_row(self, row: int):
        """按行号删除搜索历史"""
        item_text = self.search_input.itemText(row)
        if not item_text or item_text == "龙头":
            return
            
        if item_text in self._search_history:
            self._search_history.remove(item_text)
        
        self._update_search_combo_list()
        self._save_ui_state()
        # logger.debug(f"🗑️ [SectorPanel] Deleted history: {item_text}")

    # ── [NEW] History Manager Integration Methods ────────────────────
    def _on_history_group_changed(self):
        """当历史分组切换时，加载新的查询列表（不自动触发刷新，由用户手动点击选择）"""
        self._load_current_history_to_combo()
        
        # 切换后自动保存设置
        self._save_geometry()

    def _load_current_history_to_combo_with_tip(self):
        """刷新历史并给出 UI 提示"""
        self._load_current_history_to_combo()
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText("✅ 历史列表已重新加载")
            self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")
            QTimer.singleShot(2000, lambda: self.status_lbl.setText("准备就绪"))

    def _load_current_history_to_combo(self):
        """[REFINED] 统一加载所有搜索框的历史记录：宏观查询跟随下拉，局部搜索固定分组"""
        if not hasattr(self, 'history_selector'): return
        
        history_key = self.history_selector.currentText()
        
        # 1. 刷新【宏观查询】框 (跟随 history_selector 选择的分组)
        if hasattr(self, 'query_input'):
            self._set_combo_history(self.query_input, history_key)
            
        # 2. 刷新【局部搜索】框已由 _load_persistence 和 _update_search_combo_list 独立管理
        # 不再强制关联 history1，避免污染宏观查询的分组数据

    def _set_combo_history(self, combo: QComboBox, history_key: str, add_leader=False):
        """原子化填充 ComboBox 历史，并保留当前输入内容"""
        history_items = []  # 存储列表项: {"label": str, "query": str, "has_note": bool}
        seen_queries = set()
        data = None
        used_preloaded = False

        if getattr(self, '_is_initializing', False):
            bundle = getattr(self, '_preloaded_bundle', None)
            if isinstance(bundle, dict) and 'search_history_data' in bundle:
                data = bundle.get('search_history_data')
                used_preloaded = True

        if not used_preloaded and os.path.exists(SEARCH_HISTORY_FILE):
            try:
                with open(SEARCH_HISTORY_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = None

        if isinstance(data, dict):
            try:
                raw_items = data.get(history_key, [])
                for item in raw_items:
                    if isinstance(item, dict):
                        q = item.get("query", "")
                        note = item.get("note", "")
                    else:
                        q = str(item)
                        note = ""
                        
                    if q and q not in seen_queries:
                        seen_queries.add(q)
                        label = f"{note} ({q})" if note else q
                        history_items.append({
                            "label": label,
                            "query": q,
                            "has_note": bool(note)
                        })
            except Exception:
                pass
            
        # ⭐ 排序：有备注的排在前面
        history_items.sort(key=lambda x: 0 if x["has_note"] else 1)
        
        cur_text = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        
        if add_leader: 
            combo.addItem("龙头", userData="龙头")
            
        for item in history_items[:35]: 
            combo.addItem(item["label"], userData=item["query"])
        
        # [REVERT] 恢复之前的逻辑：在切换分组时不再强制同步为最新的历史记录，而是保留当前文本
        # 以防止自动刷新导致用户当前正在分析的操作被覆盖
        if cur_text:
            combo.setCurrentText(cur_text)
        else:
            combo.setCurrentIndex(-1)
            combo.lineEdit().clear()
        combo.blockSignals(False)


    def _update_search_combo_list(self, current_text: str = None):
        """统一管理搜索下拉框列表，确保'龙头'始终在首位"""
        self.search_input.blockSignals(True)
        self.search_input.clear()
        # 1. 强制添加龙头
        self.search_input.addItem("龙头")
        # 2. 添加其余历史记录 (排除龙头)
        other_history = [it for it in self._search_history if it != "龙头"]
        self.search_input.addItems(other_history)
        
        if current_text is not None:
            self.search_input.setCurrentText(current_text)
        else:
            # [FIX] 不再默认选中“龙头”，保持输入框空白或显示 Placeholder
            self.search_input.setCurrentIndex(-1)
            self.search_input.lineEdit().clear()
            
        self.search_input.blockSignals(False)
            
    def _on_search_cleared(self):
        """[ENHANCED] 清除全部搜索与过滤状态，并重置 UI 为全量显示"""
        # 1. 重置局部搜索 (Name/Code/Leader)
        self.search_input.setCurrentText("")
        self.search_input.lineEdit().clear()
        self._active_search_query = ""
        self._is_leader_search_mode = False
        
        # 2. 重置宏观查询
        if hasattr(self, 'query_input'):
            self.query_input.setCurrentIndex(-1)
            self.query_input.setEditText("")
        
        # 3. 调用原子重置函数
        self._reset_macro_filter()
            
        # 4. 触发物理刷新
        self.manual_refresh()

    def _reset_macro_filter(self):
        """彻底恢复全量数据视图（唯一可信入口）"""
        # 1. 状态变量重置
        self._is_macro_active = False
        self._macro_query_str = ""
        self._macro_filtered_codes = set()
        self._macro_pending_job = None
        self._macro_completed_key = None
        self._force_show_all_in_stock_table = False 

        # 2. UI 组件状态重置
        if hasattr(self, 'pie_widget'):
            self.pie_widget.selected_category = None
            if hasattr(self.pie_widget, 'clear_cache'):
                self.pie_widget.clear_cache()
            
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText("🔍 宏过滤已解除 (显示全量)")
            self.status_lbl.setStyleSheet("color: #888888;")
            
        if hasattr(self, 'macro_info_lbl'):
            self.macro_info_lbl.setText("🔍 宏过滤: 已解除")
            self.macro_info_lbl.setStyleSheet("color: #888888;")

        # 3. 强制标记
        self._force_full_view = True
        
        logger.info("🔍 [SectorPanel] 宏过滤已重置，全量视图强制恢复")
        
    def _evaluate_search_condition(self, query_str: str, row_data: dict) -> bool:
        """
        Evaluate natural queries like "MA60反转 涨幅>3 涨幅<8".
        Returns True if row_data matches ALL whitespace-separated conditions.
        """
        if not query_str:
            return True
            
        conditions = query_str.split()
        
        for cond in conditions:
            # Check for numeric comparators: >, <, >=, <=, =
            match = _RE_MACRO_COND.search(cond)
            if match:
                field, op, val_str = match.groups()
                try:
                    target_val = float(val_str)
                    actual_val = 0.0
                    
                    if field == '涨幅':
                        actual_val = row_data.get('pct', 0.0)
                        if 'leader_pct' in row_data:
                            actual_val = row_data.get('leader_pct', 0.0) 
                    elif field == '现价':
                        actual_val = row_data.get('price', 0.0)
                        if 'leader_price' in row_data:
                             actual_val = row_data.get('leader_price', 0.0)
                    elif field == '量比':
                        # [FIX] 从元数据或当前行情中尝试提取量比，如果没有则默认为 0
                        actual_val = row_data.get('vol_ratio', row_data.get('meta', {}).get('vol_ratio', 0.0))
                    
                    # [FIX] 运算符归一化映射
                    op_map = {
                        '>=': '>=', '=>': '>=',
                        '<=': '<=', '=<': '<=',
                        '>': '>', '<': '<',
                        '=': '==', '==': '=='
                    }
                    real_op = op_map.get(op, '==')
                    
                    if real_op == '>':
                        if not actual_val > target_val: return False
                    elif real_op == '<':
                        if not actual_val < target_val: return False
                    elif real_op == '>=':
                        if not actual_val >= target_val: return False
                    elif real_op == '<=':
                        if not actual_val <= target_val: return False
                    elif real_op == '==':
                        if not abs(actual_val - target_val) < 0.01: return False
                        
                except ValueError:
                    continue # Ignore invalid floats
            else:
                # [OPTIMIZE] Use pre-computed search blob
                search_blob = row_data.get('_search_blob')
                if not search_blob:
                    # Fallback compute once if missing
                    search_blob = (
                        str(row_data.get('code', '')) + 
                        str(row_data.get('name', '')) + 
                        str(row_data.get('hint', '')) + 
                        str(row_data.get('pattern_hint', '')) + 
                        str(row_data.get('leader_name', '')) +
                        str(row_data.get('role', '')) +
                        str(row_data.get('tags', ''))
                    ).lower()
                    row_data['_search_blob'] = search_blob
                
                if cond.lower() not in search_blob:
                    return False
                    
        return True

    def _get_filtered_stock_count(self, data: dict, favorites=None) -> int:
        """[ignoring loop detection]
        统计板块内个股中符合当前过滤条件（宏观过滤+搜索过滤）的数量。
        """
        favorites = self.favorite_stocks if favorites is None else favorites
        active_query = getattr(self, '_active_search_query', '')
        penetrating = getattr(self, '_force_show_all_in_stock_table', False)
        if not active_query or penetrating:
            if not self._is_macro_active:
                candidates = data.get('race_candidates', [])
                if candidates and not penetrating:
                    return len(candidates)
                return int(bool(data.get('leader'))) + len(data.get('followers', []))
            # Counts need only codes; avoid building a display dictionary for every stock.
            from itertools import chain
            candidates = data.get('race_candidates', [])
            if candidates and not penetrating:
                codes = (candidate['code'] for candidate in candidates)
            else:
                leader = data.get('leader')
                codes = chain((leader,) if leader else (),
                              (follower['code'] for follower in data.get('followers', [])))
            if not self._is_macro_active:
                return sum(1 for _ in codes)
            return sum(1 for code in codes if code in self._macro_filtered_codes or code in favorites)
        stocks = []
        leader_code = data.get('leader', '')
        leader_name = data.get('leader_name', '未知')
        race_candidates = data.get('race_candidates', [])
        is_penetrating = getattr(self, '_force_show_all_in_stock_table', False)

        if race_candidates and not is_penetrating:
            followers_by_code = {f['code']: f for f in data.get('followers', [])}
            for rc in race_candidates:
                code = rc['code']
                r_data = None
                if code == leader_code:
                    r_data = {
                        'pct_diff': data.get('leader_pct_diff', 0.0),
                        'price_diff': data.get('leader_price_diff', 0.0),
                        'dff': data.get('leader_dff', 0.0),
                        'score': data.get('leader_score', data.get('score', 0.0)),
                        'hint': data.get('pattern_hint', '主力拉升'),
                        'untradable': data.get('is_untradable', False),
                        'is_counter': data.get('is_counter_trend', False)
                    }
                else:
                    r_data = followers_by_code.get(code)
                    if not r_data:
                        r_data = rc
                
                if self._is_macro_active:
                    if code not in self._macro_filtered_codes and code not in favorites:
                        continue
                
                row_item = {
                    'code': code,
                    'name': rc.get('name', '未知'),
                    'role': rc.get('role', '跟随📌'),
                    'pct': rc.get('pct', 0.0),
                    'price': r_data.get('price', 0.0) if hasattr(r_data, 'get') else 0.0,
                    'pct_diff': r_data.get('pct_diff', 0.0) if hasattr(r_data, 'get') else 0.0,
                    'price_diff': r_data.get('price_diff', 0.0) if hasattr(r_data, 'get') else 0.0,
                    'dff': r_data.get('dff', 0.0) if hasattr(r_data, 'get') else 0.0,
                    'score': r_data.get('score', 0.0) if hasattr(r_data, 'get') else 0.0,
                    'hint': r_data.get('hint', r_data.get('pattern_hint', '板块联动')) if hasattr(r_data, 'get') else '板块联动',
                    'untradable': r_data.get('untradable', r_data.get('is_untradable', False)) if hasattr(r_data, 'get') else False,
                    'is_counter': r_data.get('is_counter', False) if hasattr(r_data, 'get') else False,
                    'category': data.get('sector', '--')
                }
                stocks.append(row_item)
        else:
            l_pass = True
            if self._is_macro_active:
                if leader_code not in self._macro_filtered_codes and leader_code not in favorites:
                    l_pass = False
            if l_pass and leader_code:
                stocks.append({
                    'code': leader_code,
                    'name': leader_name,
                    'role': '👑龙头',
                    'pct': data.get('leader_pct', 0.0),
                    'price': data.get('leader_price', 0.0),
                    'pct_diff': data.get('leader_pct_diff', 0.0),
                    'price_diff': data.get('leader_price_diff', 0.0),
                    'dff': data.get('leader_dff', 0.0),
                    'score': data.get('leader_score', data.get('score', 0.0)),
                    'hint': data.get('pattern_hint', '板块联动'),
                    'untradable': data.get('is_untradable', False),
                    'is_counter': data.get('is_counter_trend', False),
                    'category': data.get('sector', '--')
                })
            for f in data.get('followers', []):
                f_code = f['code']
                if self._is_macro_active:
                    if f_code not in self._macro_filtered_codes and f_code not in favorites:
                        continue
                stocks.append({
                    'code': f_code,
                    'name': f['name'],
                    'role': f.get('role', '📌跟随'),
                    'pct': f['pct'],
                    'price': f['price'],
                    'pct_diff': f.get('pct_diff', 0.0),
                    'price_diff': f.get('price_diff', 0.0),
                    'dff': f.get('dff', 0.0),
                    'score': f.get('score', 0.0),
                    'hint': f.get('pattern_hint', '板块联动'),
                    'untradable': f.get('untradable', False),
                    'is_counter': False,
                    'category': data.get('sector', '--')
                })

        active_query = getattr(self, '_active_search_query', '')
        if active_query and not is_penetrating:
            filtered_count = 0
            for r in stocks:
                if (r.get('code') in favorites) or self._evaluate_search_condition(active_query, r):
                    filtered_count += 1
            return filtered_count
        else:
            return len(stocks)

    # ------------------------------------------------------------------ table fill
    def _populate_table(self, data: dict, reset_to_top: bool = False):
        self._start_table_render(self.stock_table, self._iter_stock_rows(data, reset_to_top))

    @staticmethod
    def _prepare_stock_rows(data, favorite_stocks, options):
        """Pure row assembly/filter/sort; the worker owns no QWidget references."""
        from types import SimpleNamespace
        self = SimpleNamespace(**options)
        self._evaluate_search_condition = lambda query, row: SectorBiddingPanel._evaluate_search_condition(None, query, row)
        leader_code   = data.get('leader', '')
        leader_name   = data.get('leader_name', leader_code)
        leader_pct    = data.get('leader_pct', 0.0)
        leader_price  = data.get('leader_price', 0.0)
        leader_klines = data.get('leader_klines', [])
        followers     = data.get('followers', [])

        # [NEW] 支撑精细化角色显示 (龙头竞赛逻辑)
        race_candidates = data.get('race_candidates', [])
        rows = []
        
        # [UX] 如果处于搜索穿透模式，则忽略竞赛截断逻辑，显示全量个股
        is_penetrating = getattr(self, '_force_show_all_in_stock_table', False)
        if race_candidates and not is_penetrating:
            # 优先采用 detector 算好的竞赛明细
            followers_by_code = {f['code']: f for f in followers}
            for rc in race_candidates:
                code = rc['code']
                # 尝试补充详情 (从 followers 或 global_snap_cache)
                r_data = None
                # 先找 leader
                if code == leader_code:
                    r_data = {
                        'pct_diff': data.get('leader_pct_diff', 0.0),
                        'price_diff': data.get('leader_price_diff', 0.0),
                        'dff': data.get('leader_dff', 0.0),
                        'score': data.get('leader_score', data.get('score', 0.0)),
                        'momentum_score': data.get('leader_momentum_score', data.get('momentum_score', 0.0)),
                        'klines': leader_klines,
                        'last_close': data.get('leader_last_close', 0),
                        'high_day': data.get('leader_high_day', 0),
                        'low_day': data.get('leader_low_day', 0),
                        'last_high': data.get('leader_last_high', 0),
                        'last_low': data.get('leader_last_low', 0),
                        'hint': data.get('pattern_hint', '主力拉升'),
                        'untradable': data.get('is_untradable', False),
                        'is_counter': data.get('is_counter_trend', False)
                    }
                else:
                    # 再从 followers 中找
                    r_data = followers_by_code.get(code)
                    
                    # [🚀 FIX] 如果在 followers 里没找到（可能被截断了），则回退到 rc 自带的基础数据
                    if not r_data:
                        r_data = rc
                
                # [NEW] 增加对宏观查询条件过滤的支持 (Stage 1 Filtering)
                if self._is_macro_active:
                    if code not in self._macro_filtered_codes and code not in favorite_stocks:
                        continue

                if r_data:
                    f_klines = r_data.get('klines', [])
                    row_item = {
                        'code': code, 'name': rc.get('name', '未知'),
                        'role': rc.get('role', '跟随📌'),
                        'pct': rc.get('pct', 0.0), 'price': r_data.get('price', 0.0),
                        'pct_diff': r_data.get('pct_diff', 0.0),
                        'price_diff': r_data.get('price_diff', 0.0),
                        'dff': r_data.get('dff', 0.0),
                        'score': r_data.get('score', 0.0),
                        'momentum_score': r_data.get('momentum_score', 0.0),
                        'klines': f_klines,
                        'k_cache': {
                            'prices': [float(k.get('close', 0)) for k in f_klines],
                            'volumes': [float(k.get('volume', k.get('vol', 0))) for k in f_klines]
                        },
                        'last_close': r_data.get('last_close', 0),
                        'high_day': r_data.get('high_day', 0),
                        'low_day': r_data.get('low_day', 0),
                        'last_high': r_data.get('last_high', 0),
                        'last_low': r_data.get('last_low', 0),
                        'hint': r_data.get('hint', r_data.get('pattern_hint', '板块联动')),
                        'untradable': r_data.get('untradable', r_data.get('is_untradable', False)),
                        'is_counter': r_data.get('is_counter', False)
                    }
                    for col_key in self.stock_cols:
                        if col_key not in row_item:
                            val = r_data.get(col_key, rc.get(col_key, data.get(col_key)))
                            if val is not None:
                                row_item[col_key] = val
                    rows.append(row_item)
        else:
            # Fallback: 使用传统的 Leader + Followers 结构
            rows = []
             # 龙头过滤
            if not self._is_macro_active or (leader_code in self._macro_filtered_codes) or (leader_code in favorite_stocks):
                row_item = {
                    'code': leader_code, 
                    'name': leader_name,
                    'role': '🏆龙头',
                    'pct': leader_pct, 
                    'price': leader_price,
                    'pct_diff': data.get('leader_pct_diff', data.get('pct_diff', 0.0)),
                    'price_diff': data.get('leader_price_diff', 0.0),
                    'dff': data.get('leader_dff', 0.0),
                    'score': data.get('leader_score', data.get('score', 0.0)),
                    'momentum_score': data.get('leader_momentum_score', 0.0),
                    'klines': leader_klines,
                    'last_close': data.get('leader_last_close', 0),
                    'high_day': data.get('leader_high_day', 0),
                    'low_day': data.get('leader_low_day', 0),
                    'last_high': data.get('leader_last_high', 0),
                    'last_low': data.get('leader_last_low', 0),
                    'hint': data.get('pattern_hint', '主力拉升'),
                    'untradable': data.get('is_untradable', False),
                    'is_counter': data.get('is_counter_trend', False),
                    'k_cache': {
                        'prices': [float(k.get('close', 0)) for k in leader_klines],
                        'volumes': [float(k.get('volume', k.get('vol', 0))) for k in leader_klines]
                    }
                }
                for col_key in self.stock_cols:
                    if col_key not in row_item:
                        val = data.get(f"leader_{col_key}", data.get(col_key))
                        if val is not None:
                            row_item[col_key] = val
                rows.append(row_item)
            
            # 跟随股过滤
            for f in data.get('followers', []):
                if self._is_macro_active:
                    if f['code'] not in self._macro_filtered_codes and f['code'] not in favorite_stocks:
                        continue
                f_klines = f.get('klines', [])
                row_item = {
                    'code': f['code'], 'name': f['name'],
                    'role': '📌跟随',
                    'pct': f['pct'], 'price': f['price'],
                    'pct_diff': f.get('pct_diff', 0.0),
                    'price_diff': f.get('price_diff', 0.0),
                    'dff': f.get('dff', 0.0),
                    'score': f.get('score', 0.0),
                    'momentum_score': f.get('momentum_score', 0.0),
                    'klines': f_klines,
                    'k_cache': {
                        'prices': [float(k.get('close', 0)) for k in f_klines],
                        'volumes': [float(k.get('volume', k.get('vol', 0))) for k in f_klines]
                    },
                    'last_close': f.get('last_close', 0),
                    'high_day': f.get('high_day', 0),
                    'low_day': f.get('low_day', 0),
                    'last_high': f.get('last_high', 0),
                    'last_low': f.get('last_low', 0),
                    'hint': f.get('pattern_hint', '板块联动'),
                    'untradable': f.get('untradable', False),
                    'is_counter': False
                }
                for col_key in self.stock_cols:
                    if col_key not in row_item:
                        val = f.get(col_key)
                        if val is not None:
                            row_item[col_key] = val
                rows.append(row_item)

        # Filter based on active search
        active_query = getattr(self, '_active_search_query', '')
        force_show_all = getattr(self, '_force_show_all_in_stock_table', False)
        if active_query and not force_show_all:
            filtered_rows = []
            for r in rows:
                # 重点关注个股强制显示，绕过搜索过滤
                if (r.get('code') in favorite_stocks) or self._evaluate_search_condition(active_query, r):
                    filtered_rows.append(r)
            rows = filtered_rows
        
        # 应用排序 (Manual Sort)
        col = self._sort_col
        rev = not self._sort_asc
        
        # 动态找出排序列 of col_key
        col_key = ""
        if 0 <= col < len(self.stock_cols):
            col_key = self.stock_cols[col]
            
        if col_key == "code":    # 代码
            rows.sort(key=lambda r: r.get('code', ''), reverse=rev)
        elif col_key == "name":  # 名称
            rows.sort(key=lambda r: r.get('name', ''), reverse=rev)
        elif col_key == "role":  # 角色
            rows.sort(key=lambda r: r.get('role', ''), reverse=rev)
        elif col_key == "price":  # 现价
            rows.sort(key=lambda r: r.get('price', 0.0), reverse=rev)
        elif col_key == "percent":  # 涨幅
            rows.sort(key=lambda r: r.get('pct', 0.0), reverse=rev)
        elif col_key == "score":  # 情绪 (score)
            rows.sort(key=lambda r: r.get('score', 0.0), reverse=rev)
        elif col_key == "price_diff":  # 涨跌 (切片涨跌/价格差值)
            rows.sort(key=lambda r: r.get('price_diff', 0.0), reverse=rev)
        elif col_key.startswith("dff"):  # dff/dff2 (切片力度)
            rows.sort(key=lambda r: r.get(col_key, 0.0), reverse=rev)
        else:
            # 自动针对自定义列值进行排序 (支持数字与字符串)
            def get_sort_val(r):
                val = r.get(col_key)
                if val is None:
                    return -999999.0 if not rev else 999999.0
                try:
                    return float(val)
                except (ValueError, TypeError):
                    return str(val)
            rows.sort(key=get_sort_val, reverse=rev)
            
        # 稳定二次排序：确保重点关注的个股以及龙头在任何情况下都在最顶层优先展示
        # 优先级：重点关注个股优先展示在最上方，其次是龙头个股，其余跟随股按原本排序规则排列
        rows.sort(key=lambda r: (
            1 if r.get('code') in favorite_stocks else 0,
            1 if '龙头' in r.get('role', '') else 0
        ), reverse=True)
        
        # [NEW] Pre-compute search blobs for all rows (bulk move to worker context eventually)
        for r in rows:
            if '_search_blob' not in r:
                r['_search_blob'] = (f"{r['code']} {r['name']} {r['hint']} {r['role']}").lower()
 
        return rows

    def _get_table_prepare_executor(self):
        from concurrent.futures import ThreadPoolExecutor
        executor = getattr(self, '_table_prepare_executor', None)
        if executor is None:
            executor = self._table_prepare_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix='bidding_rows')
            self._table_prepare_futures = {}
        return executor

    def _prepare_table_rows(self, key, prepare, *args):
        """Only one outstanding job per table; abandoned refreshes never build a queue."""
        executor = self._get_table_prepare_executor()
        previous = self._table_prepare_futures.get(key)
        while previous is not None and not previous.done():
            yield False
        if getattr(self, '_panel_closing', False):
            return []
        future = executor.submit(prepare, *args)
        self._table_prepare_futures[key] = future
        while not future.done():
            yield False
        return future.result()

    def _iter_stock_rows(self, data, reset_to_top=False):
        favorite_stocks = self.favorite_stocks
        selection_serial = self._stock_selection_serial
        options = {
            'stock_cols': tuple(self.stock_cols),
            '_force_show_all_in_stock_table': getattr(self, '_force_show_all_in_stock_table', False),
            '_is_macro_active': self._is_macro_active,
            '_macro_filtered_codes': frozenset(self._macro_filtered_codes),
            '_active_search_query': getattr(self, '_active_search_query', ''),
            '_sort_col': self._sort_col, '_sort_asc': self._sort_asc,
        }
        rows = yield from self._prepare_table_rows(
            'stocks', type(self)._prepare_stock_rows, data, favorite_stocks, options)
        leader_code = data.get('leader', '')
        leader_name = data.get('leader_name', leader_code)
        leader_klines = data.get('leader_klines', [])
        mini = _ascii_kline(leader_klines, width=44, last_close=data.get('leader_last_close', 0))
        self.kline_lbl.setText(f"龙头分时: {mini}")
        self.leader_lbl.setText(
            f"🏆 {leader_name} [{leader_code}]  现价:{data.get('leader_price', 0.0):.2f}  "
            f"涨幅:{data.get('leader_pct', 0.0):+.2f}%  K线:{len(leader_klines)}棒")
        active_query = options['_active_search_query']
        if active_query:
            status = " [搜索穿透]" if options['_force_show_all_in_stock_table'] else f" [过滤🔍:{active_query}]"
            self.leader_lbl.setText(self.leader_lbl.text() + status)

        # 💡 [ENHANCEMENT] 如果用户没有主动点击排序，默认将龙头置顶
        # (这仅在上述 col 匹配不到或强制恢复时生效)
        # if col == -1: ...
        # 龙头始终置顶
        # [FIX] 减少闪烁并保持选择状态
        # 记录当前选中的代码，以便恢复
        if not self._last_selected_code and not reset_to_top:
            curr_row = self.stock_table.currentRow()
            if curr_row >= 0:
                try:
                    code_idx = self.stock_cols.index("code")
                except ValueError:
                    code_idx = 0
                item = self.stock_table.item(curr_row, code_idx)
                if item: self._last_selected_code = item.text()
        
        if reset_to_top:
            self._last_selected_code = None # 强制清除记忆以防干扰

        cur_rows = self.stock_table.rowCount()
        if cur_rows != len(rows):
            self.stock_table.setRowCount(len(rows))

        target_row = -1
        for i, r in enumerate(rows):
            # [HOT-FIX] 多级自愈行情补齐：若个股处于冷启动或增量不活跃状态导致现价为0或数据不全，强制从 detector 全局内存或 tick_series 中拉取最新高频行情进行覆盖补齐
            if (r.get('price', 0) <= 0 or not r.get('klines') or r.get('last_close', 0) <= 0) and hasattr(self, 'detector') and self.detector:
                code = r['code']
                snap_data = self.detector._global_snap_cache.get(code)
                if snap_data:
                    if r.get('price', 0) <= 0 and snap_data.get('price', 0) > 0:
                        r['price'] = snap_data['price']
                    if r.get('last_close', 0) <= 0 and snap_data.get('last_close', 0) > 0:
                        r['last_close'] = snap_data['last_close']
                    if not r.get('klines') and snap_data.get('klines'):
                        r['klines'] = snap_data['klines']
                        r['k_cache'] = {
                            'prices': [float(k.get('close', r['price'])) for k in r['klines']],
                            'volumes': [float(k.get('volume', k.get('vol', 0))) for k in r['klines']]
                        }
                    if r.get('last_close', 0) > 0 and r.get('price', 0) > 0:
                        r['pct'] = (r['price'] - r['last_close']) / r['last_close'] * 100
                
                # 第二级补齐：TickSeries
                if r.get('price', 0) <= 0 or not r.get('klines') or r.get('last_close', 0) <= 0:
                    ts_obj = self.detector._tick_series.get(code)
                    if ts_obj:
                        if r.get('price', 0) <= 0 and ts_obj.current_price > 0:
                            r['price'] = ts_obj.current_price
                        if r.get('last_close', 0) <= 0 and ts_obj.last_close > 0:
                            r['last_close'] = ts_obj.last_close
                        if not r.get('klines') and ts_obj.klines:
                            r['klines'] = list(ts_obj.klines)
                            r['k_cache'] = {
                                'prices': [float(k.get('close', r['price'])) for k in r['klines']],
                                'volumes': [float(k.get('volume', k.get('vol', 0))) for k in r['klines']]
                            }
                        if r.get('last_close', 0) > 0 and r.get('price', 0) > 0:
                            r['pct'] = (r['price'] - r['last_close']) / r['last_close'] * 100
                
                # 第三级补齐：从实时行情接口拉取并同步 (解决冷启动分时数据缺失)
                if not r.get('klines'):
                    k_list = self._follower_klines(code)
                    if k_list:
                        r['klines'] = k_list
                        r['k_cache'] = {
                            'prices': [float(k.get('close', r.get('price', 0))) for k in k_list],
                            'volumes': [float(k.get('volume', k.get('vol', 0))) for k in k_list]
                        }
                elif not r.get('k_cache'):
                    k_list = r['klines']
                    r['k_cache'] = {
                        'prices': [float(k.get('close', r.get('price', 0))) for k in k_list],
                        'volumes': [float(k.get('volume', k.get('vol', 0))) for k in k_list]
                    }

            # 动态写入列
            for col_idx, col_key in enumerate(self.stock_cols):
                if col_key == "code":
                    self._update_cell(self.stock_table, i, col_idx, r['code'], 
                                    user_role_v1=data.get('sector', '未知'))
                elif col_key == "name":
                    disp_name = f"⭐ {r['name']}" if r['code'] in favorite_stocks else r['name']
                    self._update_cell(self.stock_table, i, col_idx, disp_name)
                elif col_key == "role":
                    role_c = self._color_red if '龙头' in r['role'] else None
                    role_f = self._bold_font if '龙头' in r['role'] else None
                    self._update_cell(self.stock_table, i, col_idx, r['role'], color=role_c, font=role_f)
                elif col_key == "price":
                    self._update_cell(self.stock_table, i, col_idx, f"{r['price']:.2f}")
                elif col_key == "percent":
                    pct_c = self._color_red if r['pct'] > 0 else self._color_green
                    self._update_cell(self.stock_table, i, col_idx, f"{r['pct']:+.2f}%", color=pct_c)
                elif col_key == "score":
                    s_val = r.get('score', 0.0)
                    s_c = self._color_yellow if s_val > 10 else (QColor("#FFA500") if s_val > 5 else None)
                    self._update_cell(self.stock_table, i, col_idx, f"{s_val:.1f}", color=s_c, is_numeric=True)
                elif col_key == "price_diff":
                    p_diff = r.get('price_diff', 0.0)
                    pct_slc = r.get('pct_diff', 0.0)
                    diff_c = self._color_red if (p_diff > 0.001 or pct_slc > 0.01) else (self._color_green if (p_diff < -0.001 or pct_slc < -0.01) else self._color_gray)
                    self._update_cell(self.stock_table, i, col_idx, f"{p_diff:+.2f}", 
                                    color=diff_c, alignment=Qt.AlignmentFlag.AlignCenter, is_numeric=True)
                elif col_key.startswith("dff"):
                    dff_val = r.get(col_key, 0.0)
                    dff_c = self._color_yellow if dff_val > 0 else (QColor("#00FFFF") if dff_val < 0 else None)
                    self._update_cell(self.stock_table, i, col_idx, f"{dff_val:+.2f}", 
                                    color=dff_c, is_numeric=True)
                elif col_key == "trend":
                    k_cache = r.get('k_cache', {})
                    k_data = {
                        'klines': r.get('klines', []),      
                        'prices': k_cache.get('prices', []),
                        'volumes': k_cache.get('volumes', []),
                        'last_close': r.get('last_close', 0),
                        'now_price': r.get('price', 0)
                    }
                    self._update_cell(self.stock_table, i, col_idx, "", user_role=k_data)
                elif col_key == "hint":
                    hint_str = r['hint']
                    if r['untradable']: hint_str = "🚫一字板 " + hint_str
                    if r['is_counter']: hint_str = "🔥逆势 " + hint_str
                    
                    hint_c = None
                    if "今日主杀" in hint_str or "破均价线" in hint_str: hint_c = QColor("#FF1111")
                    elif "新高" in hint_str or "突破" in hint_str or "放量" in hint_str: hint_c = self._color_yellow
                    elif "支撑" in hint_str or "多头" in hint_str: hint_c = QColor("#FF99CC")
                    elif r['untradable']: hint_c = self._color_gray
                    elif r['is_counter']: hint_c = self._color_yellow
                        
                    self._update_cell(self.stock_table, i, col_idx, hint_str, color=hint_c)
                else:
                    # 自定义列自动渲染与通用取值逻辑
                    val = r.get(col_key)
                    is_num = False
                    if val is None:
                        val_str = ""
                    else:
                        if isinstance(val, (int, float)):
                            is_num = True
                            if isinstance(val, float):
                                if val.is_integer():
                                    val_str = str(int(val))
                                else:
                                    val_str = str(val)
                            else:
                                val_str = str(val)
                        else:
                            val_str = str(val)
                            try:
                                float(val_str)
                                is_num = True
                            except ValueError:
                                pass
                    self._update_cell(self.stock_table, i, col_idx, val_str, is_numeric=is_num)

            if r['code'] == self._last_selected_code:
                target_row = i
            yield

        self.stock_table._last_populated_sector = data.get('sector')

        # 恢复选中状态
        if self._last_selected_code and selection_serial != self._stock_selection_serial:
            code_col = self.stock_cols.index('code') if 'code' in self.stock_cols else 0
            target_row = next((row for row in range(self.stock_table.rowCount())
                               if self.stock_table.item(row, code_col) is not None and
                               self.stock_table.item(row, code_col).text() == self._last_selected_code), -1)
        if reset_to_top and selection_serial == self._stock_selection_serial and self.stock_table.rowCount() > 0:
            self.stock_table.setCurrentCell(0, 0)
            self.stock_table.scrollToTop()
        elif target_row >= 0:
            # [OPTIMIZE] Only set if focus or manually requested to avoid jumpy UI
            if self.stock_table.currentRow() != target_row:
                self.stock_table.setCurrentCell(target_row, 0)
        elif self.stock_table.rowCount() > 0 and not self.stock_table.selectedItems():
            # 没有任何选中的时候默认选第1个
            self.stock_table.setCurrentCell(0, 0)
        
    def _on_sector_header_clicked(self, col):
        """Python-level sort for sector table"""
        if self._sector_sort_col == col:
            self._sector_sort_asc = not self._sector_sort_asc
        else:
            self._sector_sort_col = col
            self._sector_sort_asc = False
            
        self.sector_table.horizontalHeader().setSortIndicator(col, Qt.SortOrder.AscendingOrder if self._sector_sort_asc else Qt.SortOrder.DescendingOrder)
        
        # [UX] 手动点击排序项始终回顶，并清理焦点重置标记
        reset_top = True
        self.sector_table._reset_on_next_sort = False
            
        self._refresh_sector_list(reset_to_top=reset_top)
        
    def _on_watchlist_header_clicked(self, col):
        """Python-level sort for watchlist table"""
        if self._watchlist_sort_col == col:
            self._watchlist_sort_asc = not self._watchlist_sort_asc
        else:
            self._watchlist_sort_col = col
            self._watchlist_sort_asc = False
            
        self.watchlist_table.horizontalHeader().setSortIndicator(col, Qt.SortOrder.AscendingOrder if self._watchlist_sort_asc else Qt.SortOrder.DescendingOrder)
        
        # [UX] 手动点击排序项始终回顶，并清理焦点重置标记
        reset_top = True
        self.watchlist_table._reset_on_next_sort = False
             
        self._populate_watchlist(reset_to_top=reset_top)

    def _cancel_table_render(self, table):
        job = self._table_render_jobs.get(table)
        if job is not None:
            job[0].stop()
            self._table_render_jobs[table] = (job[0], None)
        self._table_render_callbacks.pop(table, None)

    def _start_table_render(self, table, rows):
        """Replace pending paint work; each GUI turn renders at most 24 rows / 6ms."""
        if getattr(self, '_panel_closing', False) or not self.isVisible():
            return
        job = self._table_render_jobs.get(table)
        if job is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda t=table: self._advance_table_render(t))
        else:
            timer = job[0]
            timer.stop()
        self._table_render_jobs[table] = (timer, rows)
        timer.start(0)

    def _advance_table_render(self, table):
        job = self._table_render_jobs.get(table)
        if getattr(self, '_panel_closing', False) or job is None or job[1] is None:
            return
        timer, rows = job
        if not self.isVisible():
            self._table_render_jobs[table] = (timer, None)
            return
        old_signals = table.blockSignals(True)
        old_updates = table.updatesEnabled()
        old_refreshing = getattr(self, '_ui_refreshing', False)
        old_populating = self._is_populating
        if table is self.sector_table:
            self._ui_refreshing = True
        else:
            self._is_populating = True
        table.setUpdatesEnabled(False)
        finished = False
        failed = False
        waiting = False
        try:
            deadline = time.perf_counter() + 0.006
            for _ in range(24):
                waiting = next(rows) is False
                if waiting or time.perf_counter() >= deadline:
                    break
        except StopIteration:
            finished = True
        except Exception:
            finished = True
            failed = True
            logger.exception('[SectorBiddingPanel] Table render failed')
        finally:
            self._ui_refreshing = old_refreshing
            self._is_populating = old_populating
            table.blockSignals(old_signals)
            table.setUpdatesEnabled(old_updates)
        if self._table_render_jobs.get(table) is not job:
            return
        if finished:
            self._table_render_jobs[table] = (timer, None)
            callback = self._table_render_callbacks.pop(table, None)
            if callback is not None and not failed:
                try:
                    callback()
                except Exception:
                    logger.exception('[SectorBiddingPanel] Selection restore failed')
        else:
            timer.start(8 if waiting else 1)

    def _after_table_render(self, table, callback):
        job = self._table_render_jobs.get(table)
        if job is not None and job[1] is not None:
            self._table_render_callbacks[table] = callback
        else:
            callback()

    def _update_cell(self, table, row, col, text, color=None, font=None, alignment=None, 
                     user_role=None, user_role_v1=None, is_numeric=False):
        """[INDUSTRIAL] Reuses table items and only updates if changed to minimize UI jitter."""
        item = table.item(row, col)
        if not item:
            if is_numeric:
                item = NumericTableWidgetItem(str(text))
            else:
                item = QTableWidgetItem(str(text))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row, col, item)
        
        # 1. Text Update (Dirty Check)
        if item.text() != str(text):
            item.setText(str(text))
            
        # 2. Visual Style (Cached check would be faster but Qt QColor/QFont internal check is decent)
        if getattr(item, '_cell_color', None) != color:
            if color is None:
                item.setData(Qt.ItemDataRole.ForegroundRole, None)
            else:
                item.setForeground(color)
            item._cell_color = color
        if getattr(item, '_cell_font', None) != font:
            if font is None:
                item.setData(Qt.ItemDataRole.FontRole, None)
            else:
                item.setFont(font)
            item._cell_font = font
        if getattr(item, '_cell_alignment', None) != alignment:
            if alignment is None:
                item.setData(Qt.ItemDataRole.TextAlignmentRole, None)
            else:
                item.setTextAlignment(alignment)
            item._cell_alignment = alignment
        
        # 3. Metadata
        if user_role is not None:
            # For dict/objects, simple equality check might be slow but it's better than full rebuild
            if item.data(Qt.ItemDataRole.UserRole) != user_role:
                item.setData(Qt.ItemDataRole.UserRole, user_role)
        if user_role_v1 is not None:
             if item.data(Qt.ItemDataRole.UserRole + 1) != user_role_v1:
                item.setData(Qt.ItemDataRole.UserRole + 1, user_role_v1)
        return item

    def _set_item(self, row, col, text):
        """[DEPRECATED] Use _update_cell instead."""
        return self._update_cell(self.stock_table, row, col, text)

    def _search_sectors_by_stock(self, query: str) -> List[dict]:
        """[NEW] 在当前所有活跃板块中，搜索包含 query(代码或名称) 的板块并返回板块条目"""
        results = []
        detector = self.detector
        q_lower = query.lower()
        cached_query, cached_results = getattr(self, '_ui_stock_search_cache', ('', []))
        if not detector._lock.acquire(blocking=False):
            return cached_results if cached_query == query else []
        try:
            # 遍历所有活跃板块 (detector.active_sectors 是一个 dict {sector_name: info})
            for s_name, info in detector.active_sectors.items():
                leader_code = info.get('leader', '')
                leader_name = info.get('leader_name', leader_code)
                followers = info.get('followers', [])
                count = len(followers) + 1 # 加上龙头
                
                # A. 检查龙头
                match_stock = ""
                if q_lower in leader_code or q_lower in leader_name.lower():
                    match_stock = leader_name
                
                # B. 检查跟随股
                if not match_stock:
                    for f in followers:
                        if q_lower in f['code'] or q_lower in f['name'].lower():
                            match_stock = f['name']
                            break
                
                if match_stock:
                    # 获取该板块匹配到的具体个股代码 (如果有)
                    m_code = ""
                    if q_lower in leader_code or q_lower in leader_name.lower():
                        m_code = leader_code
                    else:
                        for f in followers:
                            if q_lower in f['code'] or q_lower in f['name'].lower():
                                m_code = f['code']
                                break

                    # 找到了包含该股的活跃板块
                    results.append({
                        'code': leader_code,        # 以板块龙头代码作为标识
                        'name': f"{s_name} ({count}只)",  # 名称处显示板块名+数量
                        'pct': info.get('leader_pct', 0.0), # 使用龙头涨幅代表板块
                        'sector': s_name,           # 板块列显示板块名
                        'reason': f"🔍 包含个股: {match_stock}",
                        'time_str': '--:--:--',
                        '_is_sector_entry': True,   # 标记为板块追溯项
                        '_match_code': m_code       # 记录命中的代码用于后续精准选中
                    })
        
            # detector 使用 RLock，索引回退也在已取得的锁内完成，避免再次等待后台。
            if not results:
                results = detector.search_by_index(query)
            self._ui_stock_search_cache = (query, results)
            return results
        finally:
            detector._lock.release()

    # ── [NEW] Watchlist Support ──────────────────────────────────────
    def _populate_watchlist(self, reset_to_top: bool = False):
        self._start_table_render(self.watchlist_table, self._iter_watchlist_rows(reset_to_top))

    def _iter_watchlist_rows(self, reset_to_top=False):
        """填充底部当日重点表/龙头三日跟踪表"""
        favorite_stocks = self.favorite_stocks
        mode = getattr(self, '_watchlist_mode', "NORMAL")
        selection_serial = self._watchlist_selection_serial
        
        if mode in ["DRAGON_3D", "DRAGON_5D", "DRAGON_7D", "DRAGON_10D"]:
            # Sector aggregation publishes the tracker; rendering only reads its snapshot.
            all_history = getattr(self.detector, 'dragon_3day_history', []) # 实际已扩充至10日
            if not all_history:
                self.watchlist_table.setRowCount(0)
                return

            # 1. 确定时间窗口
            all_dates = sorted(list({d['date'] for d in all_history}), reverse=True)
            if mode == "DRAGON_3D": window_days = 3
            elif mode == "DRAGON_5D": window_days = 5
            elif mode == "DRAGON_7D": window_days = 7
            else: window_days = 10
            valid_dates = set(all_dates[:window_days])
            
            # 2. 精准去重聚合：最新的评分信息 + 最早的基准价
            # history_data 是 Newest -> Oldest 排列的
            history_data = [d for d in all_history if d['date'] in valid_dates]
            
            unique_leaders = {} # code -> merged_record
            for d in history_data: # 按从新到旧遍历
                yield
                code = d['code']
                if code not in unique_leaders:
                    # 首次遇到 (最新的)：保留状态、分值、原因
                    record = d.copy()
                    # [FIX] 兼容性处理：优先取 base_price (最低价起点)，fallback 到 price (发现价)
                    record['_base_p_found'] = d.get('base_price') or d.get('price', 0.0)
                    record['_base_score_found'] = d.get('score', 0)
                    record['_base_date_found'] = d.get('date', '')
                    unique_leaders[code] = record
                else:
                    # 再次遇到 (更旧的)：持续更新基准价，从而锁定在该窗口内最早的那次
                    p_old = d.get('base_price') or d.get('price', 0.0)
                    if p_old > 0:
                        unique_leaders[code]['_base_p_found'] = p_old
                        unique_leaders[code]['_base_date_found'] = d.get('date', '')
                        unique_leaders[code]['_base_score_found'] = d.get('score', 0)

            # 3. 计算实时涨幅与封装渲染对象
            watchlist = []
            snap = self.detector._global_snap_cache
            for code, d in unique_leaders.items():
                yield
                curr_price = 0.0
                curr_vol_ratio = 0.0
                if code in snap:
                    curr_price = snap[code].get('price', 0.0)
                    curr_vol_ratio = snap[code].get('vol_ratio', 0.0)
                
                # [FALLBACK] 如果不在今日活跃缓存，或量比缺失，从全量实时池 TickSeries 获取
                if curr_price <= 0 or curr_vol_ratio <= 0:
                    ts = self.detector._tick_series.get(code)
                    if ts:
                        if curr_price <= 0: curr_price = ts.now_price
                        if curr_vol_ratio <= 0: curr_vol_ratio = ts.vol_ratio
                
                # 基准对比：使用在该窗口内找到的最早基准价
                pct_long = 0.0
                base_p = d['_base_p_found']
                if base_p > 0 and curr_price > 0:
                    pct_long = (curr_price - base_p) / base_p * 100
                
                watchlist.append({
                    'code': code,
                    'name': d['name'],
                    'pct': round(pct_long, 2), # 存入在该周期内的累计涨幅
                    'sector': d.get('sector', ''),
                    'reason': f"初始分:{d.get('_base_score_found', d.get('score', 0))}",
                    'score': d.get('score', 0), 
                    'time_str': d['_base_date_found'], # 显示最早发现日期 
                    'vol_ratio': round(curr_vol_ratio, 2),
                    '_is_3d_mode': True
                })
                    # 'reason': float(d.get('score', 0)),
                    # 'reason': f"初始分:{d.get('score', 0)}",
            
            # 渲染前重新按日期降序排列
            watchlist.sort(key=lambda x: x['time_str'], reverse=True)
        elif getattr(self, '_is_leader_search_mode', False):
            watchlist = []
            seen_codes = set()
            sectors = self._get_ui_active_sectors()
            for d in sectors:
                yield
                code = d.get('leader', '')
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                
                # [NEW] 获取精准挖掘时间 (first_breakout_ts)
                trigger_ts = 0
                # 尝试从探测器内部状态直接获取该个股的历史触发时间
                ts_obj = self.detector._tick_series.get(code)
                if ts_obj:
                    trigger_ts = ts_obj.first_breakout_ts
                
                # 如果尚未记录挖掘时间（可能属于刚领涨但未达爆发分值的萌芽股），使用数据流最后更新时间
                if trigger_ts <= 0:
                    trigger_ts = self.detector.last_data_ts if self.detector.last_data_ts > 0 else time.time()
                
                time_str = datetime.fromtimestamp(trigger_ts).strftime('%H:%M:%S')
                
                watchlist.append({
                    'code': code,
                    'name': d.get('leader_name', ''),
                    'pct': d.get('leader_pct', 0.0),
                    'sector': d.get('sector', ''),
                    'reason': '核心龙头',
                    'time_str': time_str
                })
        else:
            watchlist = self._get_ui_daily_watchlist()
        
        # [NEW] Filter based on active search
        active_query = getattr(self, '_active_search_query', '')
        if active_query:
            # Check if we should supplement results for direct code/name search
            # (Matches 6-digit code or Chinese name, and query is not a condition like ">")
            is_direct_stock_search = len(active_query) >= 2 and not any(op in active_query for op in ['>', '<', '='])
            
            filtered_wl = []
            seen_codes_in_wl = set()
            
            # Step 1: Filter existing watchlist items
            for w in watchlist:
                yield
                # [NEW] 同时满足宏观查询 (如果激活)
                if self._is_macro_active:
                    if w['code'] not in self._macro_filtered_codes:
                        continue

                row_mock = {
                    'code': w['code'],
                    'name': w['name'],
                    'pct': w.get('pct', 0.0),
                    'sector': w.get('sector', ''),
                    'reason': w.get('reason', '')
                }
                if self._evaluate_search_condition(active_query, row_mock):
                    filtered_wl.append(w)
                    seen_codes_in_wl.add(w['code'])
            
            # Step 2: If it's a direct stock search, prioritize finding sectors containing this stock
            if is_direct_stock_search:
                sector_results = self._search_sectors_by_stock(active_query)
                for sr in sector_results:
                    yield
                    # 避免重复 (如果已经是 watchlist 个股则跳过)
                    if sr['code'] not in seen_codes_in_wl or sr.get('_is_sector_entry'):
                        filtered_wl.append(sr)
                        seen_codes_in_wl.add(sr['code'])
            
            watchlist = filtered_wl
        
        # 记录当前选中代码以便恢复
        selected_code = ""
        if not reset_to_top:
            curr_row = self.watchlist_table.currentRow()
            if curr_row >= 0:
                item = self.watchlist_table.item(curr_row, 0)
                if item: selected_code = item.text()

        cur_w_rows = self.watchlist_table.rowCount()
        new_count = len(watchlist)
        
        # [NEW] Pre-compute search blobs for watchlist (O(1) logic)
        for w in watchlist:
            yield
            if '_search_blob' not in w:
                w['_search_blob'] = (f"{w['code']} {w['name']} {w.get('sector', '')} {w.get('reason', '')}").lower()
        
        # [NEW] Python Level Sorting for Watchlist
        w_col, w_asc = self._watchlist_sort_col, self._watchlist_sort_asc
        if w_col == 0: watchlist.sort(key=lambda x: x.get('code', ''), reverse=not w_asc)
        elif w_col == 1: watchlist.sort(key=lambda x: x.get('name', ''), reverse=not w_asc)
        elif w_col == 2: watchlist.sort(key=lambda x: x.get('pct', 0), reverse=not w_asc)
        elif w_col == 3: watchlist.sort(key=lambda x: x.get('sector', ''), reverse=not w_asc)
        elif w_col == 4: watchlist.sort(key=lambda x: x.get('time_str', x.get('time', '')), reverse=not w_asc)
        elif w_col == 5: watchlist.sort(key=lambda x: x.get('score', 0), reverse=not w_asc)
        elif w_col == 6: watchlist.sort(key=lambda x: x.get('vol_ratio', x.get('reason', '')), reverse=not w_asc)
        
        # [OPTIMIZE] Only toggle layout changes if row count changed
        row_count_changed = (cur_w_rows != new_count)
        if row_count_changed:
            self.watchlist_table.setRowCount(new_count)

        # [NEW] 动态调整表头，适应三日/五日/七日/十日跟踪视角
        if mode == "DRAGON_3D":
             self.watchlist_table.setHorizontalHeaderLabels(['代码', '名称', '3D累计%', '板块', '日期', '初始分', '现量比'])
        elif mode == "DRAGON_5D":
             self.watchlist_table.setHorizontalHeaderLabels(['代码', '名称', '5D累计%', '板块', '日期', '初始分', '现量比'])
        elif mode == "DRAGON_7D":
             self.watchlist_table.setHorizontalHeaderLabels(['代码', '名称', '7D累计%', '板块', '日期', '初始分', '现量比'])
        elif mode == "DRAGON_10D":
             self.watchlist_table.setHorizontalHeaderLabels(['代码', '名称', '10D累计%', '板块', '日期', '初始分', '现量比'])
        else:
             self.watchlist_table.setHorizontalHeaderLabels(['代码', '名称', '涨幅%', '核心板块', '触发时间', '分值', '状态/原因'])
        
        target_row = -1
        
        for i, w in enumerate(watchlist):
            yield
            # 1. 代码
            self._update_cell(self.watchlist_table, i, 0, w['code'])
            
            # 2. 名称
            disp_name = f"⭐ {w['name']}" if w['code'] in favorite_stocks else w['name']
            self._update_cell(self.watchlist_table, i, 1, disp_name)
            
            # 3. 涨幅
            p_val = w.get('pct', 0)
            p_c = self._color_red if p_val > 0 else self._color_green
            self._update_cell(self.watchlist_table, i, 2, f"{p_val:+.2f}%", color=p_c, is_numeric=True)
            
            # 4. 核心板块
            s_val = w.get('sector', '')
            # 过滤掉市场标签
            market_tags = ['科创板', '创业板', '主板', '中小板', '北证']
            all_cats = [c.strip() for c in re.split(r'[;；,，/|]', s_val) if c.strip()]
            cats = [c for c in all_cats if c not in market_tags]
            sector_short = cats[0] if cats else (all_cats[0] if all_cats else 'N/A')
            self._update_cell(self.watchlist_table, i, 3, sector_short)
            
            # 5. 时间/日期
            self._update_cell(self.watchlist_table, i, 4, str(w.get('time_str', '--:--:--')))
            
            # 6. 分值
            v_score = w.get('score', 0)
            self._update_cell(self.watchlist_table, i, 5, f"{v_score:.1f}", is_numeric=True)

            # 7. 状态/量比
            if mode in ["DRAGON_3D", "DRAGON_5D", "DRAGON_7D", "DRAGON_10D"]:
                vr = w.get('vol_ratio', 0.0)
                vr_c = self._color_red if vr >= 2.0 else (self._color_green if vr < 0.8 else None)
                self._update_cell(self.watchlist_table, i, 6, f"{vr:.2f}", color=vr_c, is_numeric=True)
            else:
                reason = w.get('reason', '')
                r_c = QColor("#FF1493") if isinstance(reason, str) and '涨停' in reason else None
                self._update_cell(self.watchlist_table, i, 6, reason, color=r_c)

            # [NEW] 存入核心元数据：板块追溯标记及匹配代码
            c_item = self.watchlist_table.item(i, 0)
            if c_item:
                if w.get('_is_sector_entry'):
                    c_item.setData(Qt.ItemDataRole.UserRole + 2, True)
                    c_item.setData(Qt.ItemDataRole.UserRole + 10, w.get('_match_code', ''))
                else:
                    c_item.setData(Qt.ItemDataRole.UserRole + 2, False)
                    c_item.setData(Qt.ItemDataRole.UserRole + 10, "")

            if w['code'] == selected_code:
                target_row = i
            yield

        if reset_to_top and self.watchlist_table.rowCount() > 0:
            self.watchlist_table.setCurrentCell(0, 0)
            self.watchlist_table.scrollToTop()
        elif target_row >= 0 and selection_serial == self._watchlist_selection_serial:
            # [OPTIMIZE] Selection Debouncing: Only set if the jump is significant or no current selection
            curr_w_row = self.watchlist_table.currentRow()
            if curr_w_row < 0 or abs(curr_w_row - target_row) > 0:
                self.watchlist_table.setCurrentCell(target_row, 0)
        elif self.watchlist_table.rowCount() > 0 and not self.watchlist_table.selectedItems():
            self.watchlist_table.setCurrentCell(0, 0)
                
        # [NEW] Update Watchlist title stats (History/Search/Stats integrated into single-row Label)
        search_suffix = ""
        if getattr(self, '_is_leader_search_mode', False):
            search_suffix = " | 🔍 龙头汇总"
        elif getattr(self, '_active_search_query', ''):
            search_suffix = f" | 🔍 筛选: {self._active_search_query}"

        hist_suffix = ""
        if self._is_history_mode:
            try:
                # 显示完整日期时间
                f_dt = datetime.fromtimestamp(self.detector.baseline_time).strftime('%Y-%m-%d %H:%M:%S')
                hist_suffix = f" | 🎬 [复盘: {f_dt}]"
            except:
                hist_suffix = " | 🎬 [复盘]"
                
        title_prefix = "📋 当日重点表"
        if mode == "DRAGON_3D": title_prefix = "🐉 龙头三日跟踪"
        elif mode == "DRAGON_5D": title_prefix = "🔥 龙头五日跟踪"
        elif mode == "DRAGON_7D": title_prefix = "🛸 龙头七日跟踪"
        elif mode == "DRAGON_10D": title_prefix = "🚀 龙头十日跟踪"
        
        self.watchlist_title_lbl.setText(f"{title_prefix} (共 {len(watchlist)} 只){search_suffix}{hist_suffix}")
        
        # [RECOVERY] 确保原生 QGroupBox 标题始终为空，防止样式冲突带来的双行显示
        self.watchlist_group.setTitle("")
        
        # [UX] 状态列自适应
        self.watchlist_table.resizeColumnToContents(5)

    def _on_watchlist_clicked(self, row, col, link_software=True):
        """重点表点击联动：1. 代码外部联动(可选) 2. 自动定位板块 3. 在个股表中选中"""
        if row < 0: return
        self._cancel_row_action(self.watchlist_table)
        self._watchlist_selection_serial += 1
        item_code = self.watchlist_table.item(row, 0)
        item_sect = self.watchlist_table.item(row, 3) 
        item_date = self.watchlist_table.item(row, 4)
        if not item_code: return
        
        code = item_code.text()
        sector_name = item_sect.text().strip() if item_sect else ""
        
        # [NEW] 提取特定日期 (用于龙头多日追踪的可视化联动)
        specific_date = item_date.text().strip() if item_date else ""
        # 判定是否是日期格式 (如 20260420)
        if len(specific_date) == 8 and specific_date.isdigit():
             # 转换为 YYYY-MM-DD 格式以适配下游 link_to_visualizer
             specific_date = f"{specific_date[:4]}-{specific_date[4:6]}-{specific_date[6:]}"
        else:
             specific_date = ""

        # 1. 执行外部代码联动 (TDX/可视化器) - 仅在点击时，键盘上下键不触发
        if link_software:
            self._link_code(code, focus_widget=self.watchlist_table, specific_date=specific_date)

        sector_job = self._table_render_jobs.get(self.sector_table)
        if sector_job is not None and sector_job[1] is not None:
            def navigate_after_render():
                current_row = self.watchlist_table.currentRow()
                current_item = self.watchlist_table.item(current_row, 0) if current_row >= 0 else None
                if current_item is not None and current_item.text() == code:
                    self._on_watchlist_clicked(current_row, col, link_software=False)
            self._after_table_render(self.sector_table, navigate_after_render)
            return
        
        # 2. 个股/板块定位：如果板块名存在，尝试联动左侧板块表并切换右侧个股视图
        if sector_name:
            # [UX] 检查是否是板块溯源条目
            is_sector_entry = item_code.data(Qt.ItemDataRole.UserRole + 2) == True
            match_code = item_code.data(Qt.ItemDataRole.UserRole + 10) # 溯源时匹配到的个股
            
            if is_sector_entry:
                # 这种情况下，强制顶层表格显示该板块所有股票，不被搜索词过滤
                self._force_show_all_in_stock_table = True
            
            # 找到板块并选中
            target_sector = None
            parts = [p.strip() for p in re.split(r'[;；,，/|]', sector_name) if p.strip()]
            
            # [UX] 如果点击的是板块溯源记录 (名称列就是板块名)，优先按名称定位
            item_name = self.watchlist_table.item(row, 1)
            name_text = item_name.text() if item_name else ""
            if '(' in name_text: name_text = name_text.split('(')[0].strip() # 剔除数量
            
            for i in range(self.sector_table.rowCount()):
                sector_item = self.sector_table.item(i, 0)
                if sector_item is None:
                    continue
                sn = sector_item.data(Qt.ItemDataRole.UserRole)
                if sn == name_text or sn == sector_name or sn in parts or any(p in sn for p in parts):
                    # 如果当前已经选中了这一行，则 setCurrentCell 可能不会触发 refresh
                    # 我们手动触发以确保 _force_show_all 被应用
                    if self.sector_table.currentRow() == i:
                        self._on_sector_table_selection_changed(link_software=False)
                    else:
                        self.sector_table.setCurrentCell(i, 0)
                    target_sector = sn
                    break
            
            # 3. 深度联动：如果已经成功切换到板块，尝试在右侧 stock_table 中直接选中该个股
            if target_sector:
                # 给 populate_table 一点渲染完成的时间
                def _select_in_stock_table():
                    current_row = self.watchlist_table.currentRow()
                    current_item = self.watchlist_table.item(current_row, 0) if current_row >= 0 else None
                    if (getattr(self, '_panel_closing', False) or current_item is None or current_item.text() != code or
                            getattr(self.stock_table, '_last_populated_sector', None) != target_sector):
                        return
                    # 如果点击的是板块溯源记录，则优先精准定位到 match_code
                    search_id = match_code if (is_sector_entry and match_code) else code
                    found = False
                    for r in range(self.stock_table.rowCount()):
                        c_item = self.stock_table.item(r, 0)
                        if c_item and c_item.text() == search_id:
                            self.stock_table.setCurrentCell(r, 0)
                            found = True
                            break
                    
                    if not found and self.stock_table.rowCount() > 0:
                        self.stock_table.setCurrentCell(0, 0)
                    
                    # 保持焦点以便键盘操作
                    self.watchlist_table.setFocus()
                    
                self._after_table_render(self.stock_table, _select_in_stock_table)

    def _on_watchlist_dblclick(self, row, col):
        """重点表双击：对应列执行不同动作"""
        code_item = self.watchlist_table.item(row, 0)
        name_item = self.watchlist_table.item(row, 1)
        if not code_item: return
        code, name = code_item.text(), (name_item.text() if name_item else "")

        # [NEW] 1. 复制功能：代码(0)复制代码, 名称(1)复制名称, 核心板块(3)复制板块
        if col == 0:
            self._copy_to_clipboard(code)
            return
        elif col == 1:
            self._copy_to_clipboard(name)
            return
        elif col == 3:
            sect_item = self.watchlist_table.item(row, 3)
            if sect_item: self._copy_to_clipboard(sect_item.text().strip())
            return

        # 2. 如果是代码/名称列，弹出详细走势图 (联动)
        if col <= 1:
            klines = self._follower_klines(code)
            meta = {'sector': self.watchlist_table.item(row, 3).text() if self.watchlist_table.item(row, 3) else 'N/A'}
            dlg = DetailedChartDialog(code, name, klines, meta, parent=self)
            dlg.exec()
            
            if hasattr(self, 'status_lbl'):
                sess = self._session_str()
                self.status_lbl.setText(f"[{sess}] 📊 已打开个股详情: {name} ({code})")

    def _on_watchlist_context_menu(self, pos):
        """重点表右键点击"""
        item = self.watchlist_table.itemAt(pos)
        if not item: return
        
        row = item.row()
        col = item.column()
        code = (self.watchlist_table.item(row, 0) or QTableWidgetItem()).text()
        name = (self.watchlist_table.item(row, 1) or QTableWidgetItem()).text()
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #005BB7; }")
        
        sector_name = (self.watchlist_table.item(row, 3) or QTableWidgetItem()).text().strip()
        if sector_name:
            menu.addAction(f"📂 定位所属板块: {sector_name[:12]}...", lambda: self._locate_sector(sector_name))
            
        menu.addSeparator()
        
        selected_rows = set([it.row() for it in self.watchlist_table.selectedItems()])
        title_dna = f"🧬 执行 DNA 审计 ({len(selected_rows)}只...)" if len(selected_rows) > 1 else f"🧬 执行 DNA 审计 ({name})"
        act_dna = menu.addAction(title_dna)
        act_dna.triggered.connect(lambda: self._run_dna_audit_selected(self.watchlist_table))
        
        menu.addSeparator()
        # 🚀 [NEW] tk_dispatch_queue 语音预警与推送逻辑 (避开 GIL)
        mw = self.main_window
        if mw and hasattr(mw, 'tk_dispatch_queue'):
            menu.addAction("🔔 加入语音预警", lambda: mw.tk_dispatch_queue.put(
                lambda c=code, n=name: mw.add_voice_monitor_dialog(c, n) if hasattr(mw, 'add_voice_monitor_dialog') else None
            ))
            menu.addAction("🚀 发送到关联软件", lambda: mw.tk_dispatch_queue.put(
                lambda c=code: mw.original_push_logic(c) if hasattr(mw, 'original_push_logic') else None
            ))
        menu.addSeparator()
        if code in self.favorite_stocks:
            menu.addAction("❌ 取消重点个股", lambda c=code: self._remove_favorite_stock(c))
        else:
            menu.addAction("⭐ 设为重点个股", lambda c=code: self._add_favorite_stock(c))
        menu.addSeparator()

        menu.addAction("📋 复制代码", lambda: self._copy_to_clipboard(code))
        
        menu.exec(self.watchlist_table.viewport().mapToGlobal(pos))

    def _run_dna_audit_focused(self):
        """🚀 [DNA-BATCH] 智能审计：探测当前焦点表格并执行审计"""
        # 优先级：上次点击/获得焦点的组件
        target_table = self._last_focused_widget
        
        # 兜底探测
        if not target_table or not isinstance(target_table, QTableWidget):
            # 尝试根据当前选区判定
            if self.stock_table.selectedItems(): target_table = self.stock_table
            elif self.watchlist_table.selectedItems(): target_table = self.watchlist_table
            elif self.sector_table.selectedItems(): target_table = self.sector_table
            else: target_table = self.stock_table # Final fallback
            
        self._run_dna_audit_selected(target_table)

    def _run_dna_audit_selected(self, table_widget):
        """🚀 [DNA-BATCH] 极限审计：支持多选审计，单个选中则从当前行开始往下审计 20 只"""
        row_count = table_widget.rowCount()
        if row_count == 0:
            return
            
        # 1. 动态获取代码和名称列索引 (适配个股表 vs 板块表)
        code_col, name_col = -1, -1
        for i in range(table_widget.columnCount()):
            header = table_widget.horizontalHeaderItem(i)
            if header:
                txt = header.text()
                # 板块表用 "龙头" 列，个股表用 "代码" 列
                if txt in ["代码", "龙头"]: code_col = i
                if txt in ["名称", "龙头名称"]: name_col = i
        
        if code_col == -1: return

        # 2. 确定目标行集合
        selected_items = table_widget.selectedItems()
        selected_rows = sorted(list(set([item.row() for item in selected_items])))
        
        if len(selected_rows) > 1:
            # 多选模式：仅审计选中的 (上限 50)
            target_rows = selected_rows[:50]
        elif len(selected_rows) == 1:
            # 单选模式：从当前选中行开始向下选取 20 只 (包含选中行本身)
            start_idx = selected_rows[0]
            target_rows = range(start_idx, min(start_idx + 20, row_count))
        else:
            # 无选区：默认前 20 只
            target_rows = range(min(20, row_count))
            
        # 3. 提取代码与名称
        code_to_name = {}
        for row in target_rows:
            c_item = table_widget.item(row, code_col)
            n_item = table_widget.item(row, name_col) if name_col != -1 else None
            if c_item:
                c = str(c_item.text()).strip()
                c = _RE_NON_DIGIT.sub('', c)
                if len(c) < 6 and c.isdigit(): c = c.zfill(6)
                
                n = str(n_item.text()).strip() if n_item else ""
                if n.startswith("🔔"): n = n.replace("🔔", "")
                
                if c and c != "N/A" and len(c) == 6:
                    code_to_name[c] = n
                    
        if code_to_name:
            main_app = getattr(self, 'main_window', None)
            if main_app and hasattr(main_app, 'tk_dispatch_queue') and hasattr(main_app, '_run_dna_audit_batch'):
                # 🚀 [NEW] 历史复盘模式自动透传截止日期
                end_date = self._history_date if getattr(self, '_is_history_mode', False) else None
                main_app.tk_dispatch_queue.put(lambda c=code_to_name, ed=end_date: main_app._run_dna_audit_batch(c, end_date=ed))
            else:
                logger.error("未连接到主监视器程序，无法启动 DNA 审计")

    def _on_watchlist_cell_changed(self, row, col, old_row, old_col):
        """重点表键盘光标联动"""
        if self._is_populating or row < 0 or row == old_row:
            return
        if not self.watchlist_table.hasFocus():
            return
        self._watchlist_selection_serial += 1
        item = self.watchlist_table.item(row, 0)
        if item:
            code = item.text()
            # 键盘切换时延迟触发联动，支持外部软件联动 (TDX 等)
            from PyQt6.QtCore import QTimer
            self._queue_row_action(self.watchlist_table, row,
                                   lambda r: self._on_watchlist_clicked(r, 0, link_software=True))

    def _follower_klines(self, code: str) -> List[dict]:
        if not hasattr(self, '_ui_kline_snapshot'):
            self._ui_kline_snapshot = {}
        cached = self._ui_kline_snapshot.get(code, [])
        if not self.detector._lock.acquire(blocking=False):
            return cached
        try:
            ts = self.detector._tick_series.get(code)
            klines = list(ts.klines)[-35:] if ts else []
        finally:
            self.detector._lock.release()

        # UI reads memory only; never wait for live ingestion or write TickSeries.
        if not klines and self.detector.realtime_service:
            cache = self.detector.realtime_service.kline_cache
            if not cache._lock.acquire(blocking=False):
                return cached
            try:
                klines = cache.get_klines(code, n=35)
            finally:
                cache._lock.release()
        if klines:
            self._ui_kline_snapshot[code] = klines
        return klines or cached

    def _render_kline_sparkline(self, klines: List[dict]) -> str:
        """简单的文本趋势图渲染 (增强版：支持更长趋势和相对均价指示)"""
        if not klines: return "───"
        try:
            # 提取收盘价
            prices = [float(k['close']) for k in klines]
            if len(prices) < 2: return "───"
            
            # 缩放窗口：增加到 30 个采样点，让趋势更绵长
            subset = prices[-30:] 
            p_min, p_max = min(subset), max(subset)
            p_avg = sum(subset) / len(subset)
            rng = p_max - p_min
            
            # 基础文本符号
            chars = " ▂▃▄▅▆▇█"
            
            res = []
            for p in subset:
                if rng == 0:
                    res.append("─")
                else:
                    idx = int((p - p_min) / rng * (len(chars) - 1))
                    res.append(chars[idx])
            
            # 计算总趋势点缀
            # 📈/📉 代表末尾对比开头的方向
            # 🟢/🔴 代表当前价格对比这段时间均价的位置 (强势度)
            trend_icon = "📈" if subset[-1] >= subset[0] else "📉"
            power_dot  = "●" if subset[-1] >= p_avg else "○" 
            
            return f"{power_dot}{trend_icon} " + "".join(res)
        except Exception as e:
            logger.debug(f"sparkline error: {e}")
            return "───"

    # ------------------------------------------------------------------ sort
    def _on_header_clicked(self, col: int):
        if self._sort_col == col:
            self._sort_asc = not self._sort_asc
        else:
            self._sort_col = col
            self._sort_asc = False # Default descending for scores/pct
            
        # Update header icons or sort indicators manually
        self.stock_table.horizontalHeader().setSortIndicator(col, Qt.SortOrder.AscendingOrder if self._sort_asc else Qt.SortOrder.DescendingOrder)
            
        # [UX] 手动点击排序项始终回顶，并清理焦点重置标记
        reset_top = True
        self.stock_table._reset_on_next_sort = False
            
        curr_row = self.sector_table.currentRow()
        if curr_row >= 0:
            # 内部调用 _populate_table 时，如果我们需要 reset，可以通过某种方式告知
            # 这里简单起见，我们直接设置属性让后续刷新感知
            self.stock_table._temp_reset_to_top = reset_top
            self._on_sector_table_selection_changed(link_software=False)
        else:
            # 兜底：如果左侧没选，尝试用缓存的板块刷新
            current_sector = getattr(self.stock_table, '_last_populated_sector', None)
            if current_sector:
                for d in self._get_ui_active_sectors():
                    if d['sector'] == current_sector:
                        self._populate_table(d, reset_to_top=reset_top)
                        break
    # ------------------------------------------------------------------ linkage
    def _on_stock_double_clicked(self, row, col):
        try:
            idx_code = self.stock_cols.index("code")
            idx_name = self.stock_cols.index("name")
        except ValueError:
            return
        code_item = self.stock_table.item(row, idx_code)
        name_item = self.stock_table.item(row, idx_name)
        if not code_item: return
        code = code_item.text()
        name = name_item.text() if name_item else code

        # 复制功能：代码列复制代码，名称列复制名称
        if col == idx_code:
            self._copy_to_clipboard(code)
            return
        elif col == idx_name:
            self._copy_to_clipboard(name)
            return

        try:
            idx_trend = self.stock_cols.index("trend")
        except ValueError:
            idx_trend = -1

        # 双击功能只在分时走势上有效
        if col != idx_trend:
            return

        # 💡 [ENHANCEMENT] 尝试从 realtime_service 获取全量 K 线 (n=240, 约一整天)
        klines = []
        meta = {
            'last_close': 0, 'high_day': 0, 'low_day': 0,
            'last_high': 0, 'last_low': 0,
            'emotion': 50.0, 'popularity': 'N/A', 'theme': 'N/A'
        }
        
        if self.detector.realtime_service:
            rs = self.detector.realtime_service
            # 后台分时写入时使用表格快照，双击不能等待缓存锁。
            cache = rs.kline_cache
            if cache._lock.acquire(blocking=False):
                try:
                    klines = rs.get_minute_klines(code, n=240)
                finally:
                    cache._lock.release()
            # 获取情绪分
            meta['emotion'] = rs.get_emotion_score(code)
            # 获取 55188 题材/人气等元数据
            ext = rs.get_55188_data(code)
            if ext:
                meta['popularity'] = ext.get('rank', 'N/A')
                meta['theme'] = ext.get('theme_name', ext.get('concept', 'N/A'))

        # 获取该行对应的基础价格元数据 (对应 _populate_table 中的 k_item 所在列 8)
        k_item = self.stock_table.item(row, 8)
        if k_item:
            pdata = k_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(pdata, dict):
                # [FIX] 优先从表格缓存获取 K 线 (支持历史快照)
                if not klines:
                    klines = pdata.get('klines', [])
                
                meta['last_close'] = pdata.get('last_close', 0)
                # 记录当前现价，以便在没有 K 线时补全
                meta['now_price'] = pdata.get('prices')[-1] if pdata.get('prices') else 0
        
        if self.detector._lock.acquire(blocking=False):
            try:
                ts = self.detector._tick_series.get(code)
                if ts:
                    if not klines:
                        klines = list(ts.klines)
                    meta['high_day'] = ts.high_day
                    meta['low_day'] = ts.low_day
                    meta['last_high'] = ts.last_high
                    meta['last_low'] = ts.last_low
                    if meta['last_close'] == 0:
                        meta['last_close'] = ts.last_close
            finally:
                self.detector._lock.release()

        dlg = DetailedChartDialog(code, name, klines, meta, self)
        dlg.exec()

    def on_stock_clicked(self, row, col, force_link=False):
        """点击个股行时触发联动 (TDX/可视化器)"""
        if row < 0: return
        self._cancel_row_action(self.stock_table)
        self._stock_selection_serial += 1
        
        # [REFINED-FIX] 核心修复：彻底废弃 col > 1 的限制逻辑。
        # 原因是 _populate_table 会默认选中 Row 0，导致点击首行时 currentCellChanged 信号失效。
        # 此时只能依靠 cellClicked 触发联动。若还限制列索引，会导致点中“现价/涨幅”等列时由于 return 逻辑而无反应。
        # 现在改为全行点击均联动，且强制获取焦点以增强稳定性。
        try:
            idx_code = self.stock_cols.index("code")
        except ValueError:
            idx_code = 0
        code_item = self.stock_table.item(row, idx_code)
        if code_item:
            code = code_item.text()
            if not self.stock_table.hasFocus():
                self.stock_table.setFocus()
            self._link_code(code, focus_widget=self.stock_table)

    def _link_code(self, code: str, focus_widget=None, specific_date: str = ""):
        """将股票代码同步联动到主界面或外挂工具"""
        host = self.main_window
        if not host: return
        if getattr(self, '_panel_closing', False) or getattr(host, '_is_closing', False):
            return
        link_key = (str(code), specific_date, self._is_history_mode, self._history_date)
        now = time.monotonic()
        if (link_key == getattr(self, '_last_link_request', None) and
                now - getattr(self, '_last_link_request_ts', 0) < 0.15):
            return
        self._last_link_request = link_key
        self._last_link_request_ts = now
        
        try:
            # 🚀 [NEW] 核心修复：判断可视化窗口是否已打开，避免点击冷启动导致的 GIL 锁
            is_viz_open = False
            if hasattr(host, 'qt_process') and host.qt_process and host.qt_process.is_alive():
                is_viz_open = True

            is_history = getattr(self, '_is_history_mode', False)
            history_date = getattr(self, '_history_date', "")
            
            def _do_linkage_in_main_thread():
                if getattr(self, '_panel_closing', False) or getattr(host, '_is_closing', False):
                    return
                if link_key != self._last_link_request:
                    return
                # 🚀 [FIXED] 统一联动逻辑：竞价面板核心在于时间对齐
                # [OPTIMIZE] 优先使用表格中透传的特定日期 (龙头多日追踪)，否则使用全局复盘日期
                target_date = specific_date if specific_date else history_date
                today_str = datetime.now().strftime("%Y-%m-%d")
                
                # 1. 优先调用 link_to_visualizer (代码切换 + 时间标记)
                if target_date and target_date != today_str:
                    if hasattr(host, 'link_to_visualizer'):
                         host.link_to_visualizer(code, target_date)
                         # logger.info(f"[SectorPanel] Linked {code} at {target_date} (Specific/History Linkage Mode)")
                         return

                # 2. 正常实盘模式或无历史日期时
                sender_handled = False
                if hasattr(host, 'open_visualizer'):
                    host.open_visualizer(code)
                    vis_var = getattr(host, 'vis_var', None)
                    sender_handled = vis_var is None or bool(vis_var.get())
                
                # 2. 只有在没有综合接口时，才回退到简单的代码切换信号
                else:
                    if hasattr(host, 'scroll_to_code_signal'):
                        host.scroll_to_code_signal.emit(code)
                    elif hasattr(host, 'tree_scroll_to_code'):
                        host.tree_scroll_to_code(code, vis=is_viz_open)
        
                # 3. 如果主界面有 sender 对象，通过它发送 (处理 TDX/THS 联动)
                # 在主线程调用以保证安全提取 Tk 变量并防止剪贴板竞争
                if not sender_handled and hasattr(host, 'sender') and host.sender:
                    host.sender.send(code)
                elif not sender_handled and hasattr(self, 'sender') and self.sender:
                    # [NEW] 当独立运行或主窗口不具备 sender 时，使用本地 sender 联动
                    self.sender.send(code)

            # Qt callbacks must not call Tcl/Tk, even on the same OS thread.
            # Hand over Python-only intent; Tk performs variable reads and linkage.
            if hasattr(host, 'tk_dispatch_queue'):
                if hasattr(host, '_put_deduped_task'):
                    host._put_deduped_task('sector_code_link', _do_linkage_in_main_thread)
                else:
                    host.tk_dispatch_queue.put_nowait(_do_linkage_in_main_thread)
            else:
                # 兜底方案：使用 Qt 异步定时器 (适用于纯 Qt 宿主或旧版本)
                from PyQt6.QtCore import QTimer
                QTimer.singleShot(0, _do_linkage_in_main_thread)
        
            # 4. [FIX] 交互优化：根据来源恢复焦点，点击哪里光标留在哪里
            if focus_widget and focus_widget.isVisible():
                focus_widget.setFocus()
            elif not focus_widget and self.stock_table.isVisible():
                # 默认回退到个股表
                self.stock_table.setFocus()
            
            # 更新状态记录
            self._last_selected_code = code
            logger.debug(f"[SectorPanel] Linked code: {code} (viz_active:{is_viz_open})")
                 
        except Exception as e:
            logger.error(f"Error linking code {code}: {e}")

    def on_stock_cell_changed(self, row, col, old_row, old_col):
        """键盘上下键切换行时触发联动"""
        if self._is_populating:
            return
        if row < 0 or row == old_row:
            return
            
        # 只有在表格有焦点时，才是用户主动通过键盘切换的
        if not self.stock_table.hasFocus():
            return
        self._stock_selection_serial += 1
            
        # 记录当前选中的代码
        try:
            idx_code = self.stock_cols.index("code")
        except ValueError:
            idx_code = 0
        item = self.stock_table.item(row, idx_code)
        if item:
            self._last_selected_code = item.text()

        # 联动逻辑同点击，强制触发联动
        from PyQt6.QtCore import QTimer
        self._queue_row_action(self.stock_table, row,
                               lambda r: self.on_stock_clicked(r, col, force_link=True))

    def _cancel_row_action(self, table):
        job = self._row_action_jobs.get(table)
        if job is not None:
            job[0].stop()

    def _queue_row_action(self, table, row, callback):
        """Keep the latest keyboard selection; never act on a row replaced by refresh."""
        code_col = self.stock_cols.index('code') if table is self.stock_table and 'code' in self.stock_cols else 0
        item = table.item(row, code_col)
        if item is None:
            return
        code = item.text()
        job = self._row_action_jobs.get(table)
        if job is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda t=table: self._flush_row_action(t))
        else:
            timer = job[0]
        self._row_action_jobs[table] = (timer, (code_col, code, callback))
        timer.start(40)

    def _flush_row_action(self, table):
        if getattr(self, '_panel_closing', False) or not self.isVisible() or not table.hasFocus():
            return
        _, (code_col, code, callback) = self._row_action_jobs[table]
        row = table.currentRow()
        item = table.item(row, code_col) if row >= 0 else None
        if item is not None and item.text() == code:
            callback(row)

    def _show_context_menu(self, pos):
        item = self.stock_table.itemAt(pos)
        if not item:
            return
        row = item.row()
        try:
            idx_code = self.stock_cols.index("code")
            idx_name = self.stock_cols.index("name")
        except ValueError:
            idx_code = 0
            idx_name = 1
        code = (self.stock_table.item(row, idx_code) or QTableWidgetItem()).text()
        name = (self.stock_table.item(row, idx_name) or QTableWidgetItem()).text()
        if not code:
            return

        menu = QMenu(self)
        menu.addAction(f"🔗 联动 [{code}] {name}",
                       lambda: self.on_stock_clicked(row, idx_code))
        menu.addAction(f"📈 主窗口定位",
                       lambda: self.on_stock_clicked(row, idx_code))
        
        # [NEW] 定位所属板块
        sector_name = (self.stock_table.item(row, idx_code) or QTableWidgetItem()).data(Qt.ItemDataRole.UserRole + 1)
        if sector_name:
            menu.addAction(f"📂 定位所属板块: {sector_name}", lambda: self._locate_sector(sector_name))
            
        menu.addSeparator()
        if code in self.favorite_stocks:
            menu.addAction("❌ 取消重点个股", lambda c=code: self._remove_favorite_stock(c))
        else:
            menu.addAction("⭐ 设为重点个股", lambda c=code: self._add_favorite_stock(c))
        menu.addSeparator()
        
        selected_rows = set([it.row() for it in self.stock_table.selectedItems()])
        title_dna = f"🧬 执行 DNA 审计 ({len(selected_rows)}只...)" if len(selected_rows) > 1 else f"🧬 执行 DNA 审计 ({name})"
        act_dna = menu.addAction(title_dna)
        act_dna.triggered.connect(lambda: self._run_dna_audit_selected(self.stock_table))

        menu.addSeparator()
        # 🚀 [NEW] tk_dispatch_queue 语音预警与推送逻辑 (避开 GIL)
        mw = self.main_window
        if mw and hasattr(mw, 'tk_dispatch_queue'):
            menu.addAction("🔔 加入语音预警", lambda: mw.tk_dispatch_queue.put(
                lambda c=code, n=name: mw.add_voice_monitor_dialog(c, n) if hasattr(mw, 'add_voice_monitor_dialog') else None
            ))
            menu.addAction("🚀 发送到关联软件", lambda: mw.tk_dispatch_queue.put(
                lambda c=code: mw.original_push_logic(c) if hasattr(mw, 'original_push_logic') else None
            ))
            menu.addSeparator()

        menu.addAction("📋 复制代码", lambda: self._copy_to_clipboard(code))
        menu.addAction("📋 复制名称", lambda: self._copy_to_clipboard(name))
        menu.exec(self.stock_table.mapToGlobal(pos))

    def _add_to_hotlist(self, code: str, name: str):
        mw = self.main_window
        if mw and hasattr(mw, 'tk_dispatch_queue'):
            try:
                mw.tk_dispatch_queue.put_nowait(
                    (lambda c=code: mw.original_push_logic(c, select_win=True))
                    if hasattr(mw, 'original_push_logic') else (lambda: None)
                )
                return
            except Exception as e:
                logger.warning(f"[linkage] tk_dispatch_queue fail: {e}")
        # if hasattr(mw, 'original_push_logic'):
        #     mw.original_push_logic(code, select_win=False)
        elif hasattr(mw, 'current_code') and hasattr(mw, '_add_to_hotlist'):
            old = mw.current_code
            mw.current_code = code
            mw._add_to_hotlist()
            mw.current_code = old

    def _copy_to_clipboard(self, code: str):
        from PyQt6.QtWidgets import QApplication
        QApplication.clipboard().setText(code)

    @property
    def favorite_sectors(self) -> set:
        from global_favorites import GlobalFavoriteManager
        return GlobalFavoriteManager().get_favorite_sectors()

    @favorite_sectors.setter
    def favorite_sectors(self, value):
        from global_favorites import GlobalFavoriteManager
        manager = GlobalFavoriteManager()
        with manager._lock:
            manager.favorite_sectors = set(value)
        manager.save_to_config()
        manager.notify_subscribers()

    @property
    def favorite_stocks(self) -> set:
        from global_favorites import GlobalFavoriteManager
        return GlobalFavoriteManager().get_favorite_stocks()

    @favorite_stocks.setter
    def favorite_stocks(self, value):
        from global_favorites import GlobalFavoriteManager
        manager = GlobalFavoriteManager()
        with manager._lock:
            manager.favorite_stocks = set(value)
        manager.save_to_config()
        manager.notify_subscribers()

    def _on_favorites_changed(self):
        # 跨线程安全派发到 Qt 主线程
        QTimer.singleShot(0, self._refresh_ui_for_favorites)

    def _poll_favorites_loop(self):
        try:
            if hasattr(self, '_favorites_poll_timer') and self._favorites_poll_timer is not None:
                from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                _want_ms = int(_pmb_ms(500, 5000, 60000))
                if self._favorites_poll_timer.interval() != _want_ms:
                    self._favorites_poll_timer.setInterval(_want_ms)
        except Exception:
            pass
        try:
            from global_favorites import GlobalFavoriteManager
            current_version = GlobalFavoriteManager().version
            if current_version != getattr(self, '_last_favorites_version', 0):
                self._last_favorites_version = current_version
                self._on_favorites_changed()
        except Exception:
            pass

    def _refresh_ui_for_favorites(self):
        if not hasattr(self, '_is_populating') or self._is_populating:
            return
        try:
            self._refresh_sector_list()
            self._populate_watchlist()
            if self.sector_table.currentRow() >= 0:
                self._on_sector_table_selection_changed(link_software=False)
        except Exception as e:
            logger.debug(f"Refresh favorites UI error: {e}")

    def _add_favorite_stock(self, code: str):
        if not code:
            return
        from ats.ui.favorite_actions import submit_favorite_action
        submit_favorite_action(
            self, "add_favorite_stock_result", code,
            on_complete=lambda owner, result, error: owner._refresh_ui_for_favorites()
            if error is None else None,
        )

    def _remove_favorite_stock(self, code: str):
        if not code:
            return
        from ats.ui.favorite_actions import submit_favorite_action
        submit_favorite_action(
            self, "remove_favorite_stock_result", code,
            on_complete=lambda owner, result, error: owner._refresh_ui_for_favorites()
            if error is None else None,
        )

    # ------------------------------------------------------------------ strategy
    def _on_threshold_changed(self, val):
        """同步强度门槛到 detector 并刷新列表"""
        self.detector.sector_score_threshold = float(val)
        # 板块分改变，通常也意味着观测锚点的重新审视 (可选：不一定要重置锚点)
        self._refresh_sector_list()

    def _adjust_interval(self, delta_m: int):
        """调节对比时长 (分钟)"""
        curr_m = int(self.detector.comparison_interval / 60)
        new_m = max(1, curr_m + delta_m)
        self.detector.comparison_interval = new_m * 60
        self.lbl_interval.setText(str(new_m))
        
        # [NEW] 防抖机制，避免连续点击造成重复计算
        if not hasattr(self, '_interval_debounce_timer'):
            self._interval_debounce_timer = QTimer(self)
            self._interval_debounce_timer.setSingleShot(True)
            self._interval_debounce_timer.timeout.connect(self._on_interval_debounce_timeout)
            
        self._interval_debounce_timer.start(2000)  # 2秒内狂点只触发最后一次

    def _on_interval_debounce_timeout(self):
        """防抖定时器回调：保存 UI 状态并执行刷新"""
        self._save_ui_state()
        self.manual_refresh()

    def _on_interval_edited(self):
        """手动直接输入对比时长"""
        try:
            val_text = self.lbl_interval.text().strip()
            if not val_text:
                return
            new_m = int(val_text)
            if new_m < 1:
                new_m = 1
                self.lbl_interval.setText("1")
            
            # 只有在数值真的改变时才更新并触发防抖刷新
            if self.detector.comparison_interval != new_m * 60:
                self.detector.comparison_interval = new_m * 60
                
                if not hasattr(self, '_interval_debounce_timer'):
                    self._interval_debounce_timer = QTimer(self)
                    self._interval_debounce_timer.setSingleShot(True)
                    self._interval_debounce_timer.timeout.connect(self._on_interval_debounce_timeout)
                
                self._interval_debounce_timer.start(2000)
        except Exception as e:
            self.lbl_interval.setText(str(int(self.detector.comparison_interval / 60)))


    def _on_strategy_changed(self):
        s = self.detector.strategies
        s['new_high']['enabled']       = self.cb_new_high.isChecked()
        s['ma_rebound']['enabled']     = self.cb_ma_rebound.isChecked()
        s['surge_vol']['enabled']      = self.cb_surge_vol.isChecked()
        s['consecutive_up']['enabled'] = self.cb_consec.isChecked()
        s['surge_vol']['min_ratio']    = self.spin_vol_ratio.value()
        s['pct_change']['min']         = self.spin_pct_min.value()
        s['pct_change']['max']         = self.spin_pct_max.value()
        
        # [NEW] Real-time Thresholds
        if hasattr(self, 'spin_score_threshold'):
            self.detector.score_threshold = self.spin_score_threshold.value()
        if hasattr(self, 'spin_sector_min_score'):
            self.detector.sector_min_score = self.spin_sector_min_score.value()
        if hasattr(self, 'spin_sector_score_threshold'):
            self.detector.sector_score_threshold = self.spin_sector_score_threshold.value()
        
        # [NEW] Extended Strategy Params
        s['amplitude']['min'] = self.spin_amplitude_min.value()
        s['consecutive_up']['bars'] = int(self.spin_consec_bars.value())
        
        # [NEW] Log state
        if hasattr(self, 'cb_log'):
            self.detector.enable_log = self.cb_log.isChecked()
            
        # [FIX] 防抖3秒后再统一刷新，避免连续加减卡顿
        if not hasattr(self, '_strategy_debounce_timer'):
            self._strategy_debounce_timer = QTimer(self)
            self._strategy_debounce_timer.setSingleShot(True)
            self._strategy_debounce_timer.timeout.connect(self._apply_strategy_and_refresh)
        
        # 重新启动计时器 (3000ms延时)
        self._strategy_debounce_timer.start(3000)

    def _apply_strategy_and_refresh(self):
        self.manual_refresh()
        if self.sector_table.currentRow() >= 0:
             self._on_sector_table_selection_changed(link_software=False)

    # ------------------------------------------------------------------ window state
    def _restore_geometry(self, preloaded_bundle: Optional[Dict[str, Any]] = None):
        """[NEW] 从 window_config.json 恢复 UI 布局 (DPI 适配版)"""
        try:
            scale = self._get_dpi_scale_factor()
            config_file_path = self._get_config_file_path(WINDOW_CONFIG_FILE, scale)

            config = None
            used_preloaded = False
            if isinstance(preloaded_bundle, dict):
                configs_by_path = preloaded_bundle.get("configs_by_path")
                bundle_path = preloaded_bundle.get("config_file_path")
                if isinstance(configs_by_path, dict) and config_file_path in configs_by_path:
                    used_preloaded = True
                    if isinstance(configs_by_path.get(config_file_path), dict):
                        config = configs_by_path[config_file_path]
                    elif isinstance(configs_by_path.get(WINDOW_CONFIG_FILE), dict):
                        config = configs_by_path[WINDOW_CONFIG_FILE]
                elif bundle_path is None or bundle_path == config_file_path:
                    used_preloaded = True
                    if isinstance(preloaded_bundle.get("window_config"), dict):
                        config = preloaded_bundle["window_config"]
                    elif isinstance(preloaded_bundle.get("fallback_window_config"), dict):
                        config = preloaded_bundle["fallback_window_config"]

            if not used_preloaded:
                if not os.path.exists(config_file_path):
                    # 尝试降级加载无缩放版本，防止首次切换缩放后参数丢失
                    if os.path.exists(WINDOW_CONFIG_FILE):
                        config_file_path = WINDOW_CONFIG_FILE
                    else:
                        return
                
                with open(config_file_path, 'r', encoding='utf-8') as f:
                    config = json.load(f)

            if not isinstance(config, dict) or not config:
                return

            
            p_data = config.get(SETTINGS_SECTION, {})
            if not isinstance(p_data, dict) or not p_data:
                return

            # Helper: Hex string -> QByteArray
            def to_qba(hex_str: Any) -> Optional[QByteArray]:
                if not isinstance(hex_str, str) or not hex_str:
                    return None
                return QByteArray.fromHex(hex_str.encode('ascii'))

            # 恢复窗口几何形状
            geom_hex = p_data.get("geometry")
            q_geom = to_qba(geom_hex)
            if q_geom:
                self.restoreGeometry(q_geom)
            
            # 恢复分割条状态
            if hasattr(self, 'splitter') and self.splitter:
                s_state_hex = p_data.get("splitter_state")
                q_s_state = to_qba(s_state_hex)
                if q_s_state:
                    self.splitter.restoreState(q_s_state)
            
            if hasattr(self, 'v_splitter') and self.v_splitter:
                vs_state_hex = p_data.get("v_splitter_state")
                q_vs_state = to_qba(vs_state_hex)
                if q_vs_state:
                    self.v_splitter.restoreState(q_vs_state)
            
            # [NEW] 恢复业务参数
            try:
                if "score_threshold" in p_data:
                    self.spin_score_threshold.setValue(p_data["score_threshold"])
                if "pct_min" in p_data:
                    self.spin_pct_min.setValue(p_data["pct_min"])
                if "pct_max" in p_data:
                    self.spin_pct_max.setValue(p_data["pct_max"])
                if "vol_ratio" in p_data:
                    self.spin_vol_ratio.setValue(p_data["vol_ratio"])
                if "comparison_interval_min" in p_data:
                    ival = p_data["comparison_interval_min"]
                    self.detector.comparison_interval = ival * 60
                    self.lbl_interval.setText(str(ival))
                
                # 恢复勾选状态
                strat_data = p_data.get("strategies", {})
                if strat_data:
                    self.cb_new_high.setChecked(strat_data.get('new_high', True))
                    self.cb_ma_rebound.setChecked(strat_data.get('ma_rebound', True))
                    self.cb_surge_vol.setChecked(strat_data.get('surge_vol', True))
                    self.cb_consec.setChecked(strat_data.get('consecutive_up', True))
                
                if "cb_log" in p_data:
                    self.cb_log.setChecked(p_data["cb_log"])

                # [NEW] 补充缺失的持久化参数
                if "sector_min_score" in p_data:
                    self.spin_sector_min_score.setValue(p_data["sector_min_score"])
                if "amplitude_min" in p_data:
                    self.spin_amplitude_min.setValue(p_data["amplitude_min"])
                if "consec_bars" in p_data:
                    self.spin_consec_bars.setValue(p_data["consec_bars"])
                if "sector_score_threshold" in p_data:
                    # 优先使用 spin_sector_score_threshold
                    val = p_data["sector_score_threshold"]
                    if val >= 1.0:
                        val = 0.0
                    self.spin_sector_score_threshold.setValue(val)

                # 同步到 detector
                self._on_strategy_changed()

                # [NEW] 恢复历史分组选择
                history_idx = p_data.get("history_selector_index", 4)
                if hasattr(self, 'history_selector'):
                    self.history_selector.blockSignals(True)
                    self.history_selector.setCurrentIndex(history_idx)
                    self.history_selector.blockSignals(False)
                
                # 恢复完成后加载一次数据
                self._load_current_history_to_combo()
            except Exception as e:
                logger.warning(f"Error restoring business settings: {e}")
                
            logger.debug(f"♻️ [UI] 布局已从 {os.path.basename(WINDOW_CONFIG_FILE)} 恢复")
        except Exception as e:
            logger.warning(f"⚠️ [UI] 恢复布局失败: {e}")

    def _save_geometry(self):
        """[NEW] 将 UI 布局保存至 window_config.json (带变化检测与初始化保护)"""
        # 1. 初始化保护：防止在加载过程中由于各种信号导致的自动存盘
        if getattr(self, '_is_initializing', False):
            return
            
        try:
            # [DPI AWARE] 使用适配缩放的文件名
            scale = self._get_dpi_scale_factor()
            config_file_path = self._get_config_file_path(WINDOW_CONFIG_FILE, scale)

            config: dict[str, Any] = {}
            if os.path.exists(config_file_path):
                try:
                    with open(config_file_path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        if isinstance(data, dict):
                            config = data
                except: pass
            elif os.path.exists(WINDOW_CONFIG_FILE):
                try:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        if isinstance(data, dict):
                            config = data
                except: pass

            def to_hex(qba: QByteArray) -> str:
                return bytes(qba.toHex().data()).decode('ascii')

            # 2. 提取当前业务与几何状态
            p_data_new = {
                "geometry": to_hex(self.saveGeometry()),
                "splitter_state": to_hex(self.splitter.saveState()),
                "v_splitter_state": to_hex(self.v_splitter.saveState()),
                "score_threshold": self.spin_score_threshold.value(),
                "sector_score_threshold": self.spin_sector_score_threshold.value(),
                "sector_min_score": self.spin_sector_min_score.value(),
                "amplitude_min": self.spin_amplitude_min.value(),
                "consec_bars": self.spin_consec_bars.value(),
                "pct_min": self.spin_pct_min.value(),
                "pct_max": self.spin_pct_max.value(),
                "vol_ratio": self.spin_vol_ratio.value(),
                "comparison_interval_min": int(self.detector.comparison_interval / 60),
                "strategies": {k: v.get('enabled', False) for k, v in self.detector.strategies.items()},
                "cb_log": self.cb_log.isChecked(),
                "history_selector_index": self.history_selector.currentIndex() if hasattr(self, 'history_selector') else 4,
                "macro_query": self.query_input.currentText() if hasattr(self, 'query_input') else ""
            }
            
            # 3. 变化检测 (Dirty Check)
            # 对比 cache 中的数据或文件中已有的数据
            old_p_data = config.get(SETTINGS_SECTION, {})
            if isinstance(old_p_data, dict):
                is_changed = False
                for k, v in p_data_new.items():
                    if old_p_data.get(k) != v:
                        is_changed = True
                        break
                if not is_changed:
                    # logger.debug("🚫 [UI] 检测到数据无变化，跳过存盘")
                    return

            # 如果有变化，更新时间并保存
            p_data_new["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            config[SETTINGS_SECTION] = p_data_new
            
            # 4. 原子化写入
            tmp_file = config_file_path + ".tmp"
            try:
                with open(tmp_file, 'w', encoding='utf-8') as f:
                    json.dump(config, f, ensure_ascii=False, indent=4)
                os.replace(tmp_file, config_file_path)
                logger.debug(f"💾 [UI] 布局参数由于检测到变化已同步至 {os.path.basename(config_file_path)}")
            except Exception as e:
                logger.error(f"❌ [UI] 原子存盘物理 IOError: {e}")
                if os.path.exists(tmp_file): os.remove(tmp_file)
        except Exception as e:
            logger.error(f"❌ [UI] 计算存盘逻辑异常: {e}")


    def _on_history_load_clicked(self):
        """弹出【增强型日历】选择框加载历史快照"""
        dialog = SnapshotCalendarDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            file_path = dialog.selected_file
            if file_path and self.detector.load_from_snapshot(file_path):
                self._is_history_mode = True
                self.detector.in_history_mode = True
                # 从文件名尝试提取日期 bidding_20260312.json.gz
                match = _RE_BIDDING_DATE.search(os.path.basename(file_path))
                self._history_date = match.group(1) if match else "Unknown"
                
                # 更新 UI 状态
                self.btn_live.setVisible(True)
                self.btn_history.setStyleSheet("background-color: #4a3a2a; color: #ff9900; border: 1px solid #ff9900;")
                self.btn_refresh.setEnabled(False) # 历史模式下不能“刷新”实时数据
                
                # 触发一次 UI 刷新
                self._refresh_sector_list()
                self._populate_watchlist()
                
                if hasattr(self, 'status_lbl'):
                    self.status_lbl.setText(f"🎬 [历史复盘] 📅 {self._history_date} | 快照已就绪")
                    self.status_lbl.setStyleSheet("color: #ff9900; font-weight: bold;")
                
                # [NEW] 同步更新窗口标题，防止被搜索信息覆盖
                self.setWindowTitle(f"🎞️ [历史复盘] {self._history_date} | 竞价及联动监控")
                    
                # 触发重点表标题刷新
                self._populate_watchlist()
            else:
                if dialog.selected_file:
                    QMessageBox.warning(self, "加载失败", "无法读取该快照文件，可能已损坏或格式不正确。")

    def _on_history_track_clicked(self):
        """[NEW] 自动选择最近几日的快照进行强势股追踪分析"""
        snapshots_dir = os.path.join(cct.get_app_root(), "snapshots")
        if not os.path.exists(snapshots_dir):
            os.makedirs(snapshots_dir, exist_ok=True)
            
        # 自动获取所有快照文件 (精确匹配 bidding_YYYYMMDD.json.gz 格式，避免混入 UI 配置等文件)
        all_snaps = []
        for f in os.listdir(snapshots_dir):
            if f.startswith('bidding_') and f.endswith('.json.gz'):
                name_part = f.replace('.json.gz', '').replace('bidding_', '')
                if name_part.isdigit() and len(name_part) == 8:
                    all_snaps.append(os.path.join(snapshots_dir, f))
        all_snaps.sort(reverse=True) # 最近的在前
        
        # 剔除过于小的文件（可能是损坏的）
        valid_snaps = [s for s in all_snaps if os.path.getsize(s) > 10240]
        
        if not valid_snaps:
            QMessageBox.information(self, "未找到数据", "snapshots/ 目录下未找到有效的历史快照文件。")
            return
            
        rs = getattr(self.main_window, 'realtime_service', None)
        # 传入所有快照，供 Dialog 自由选择
        # [FIX] 存储引用并同步状态
        self._hist_tracker_dialog = HistoricalTrackerDialog(valid_snaps, rs, self)
        self._hist_tracker_dialog.show()


    def _on_back_to_live_clicked(self):
        """切回实时模式 (优化版：从内存恢复实盘，不重置锚点)"""
        # 1. 尝试从内存恢复实盘状态
        if self.detector.restore_live_session():
            self._is_history_mode = False
            self.btn_live.setVisible(False)
            self.btn_history.setStyleSheet("")
            self.btn_refresh.setEnabled(True)
            self._history_date = ""
            # 2. 强制触发一次 UI 刷新
            self.refresh_data(force=True)
            
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("📡 已恢复今日实盘监控数据")
                self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")
        else:
            # 兜底：如果恢复失败，则按旧逻辑重置
            self._is_history_mode = False
            self.detector.in_history_mode = False
            self.btn_live.setVisible(False)
            self.detector.reset_observation_anchors()
            self.manual_refresh()
        
        # [NEW] 恢复默认窗口标题
        self.setWindowTitle("🚀 竞价/尾盘板块联动监控 (Tick 订阅)")
            
        # 触发重点表标题刷新
        self._populate_watchlist()

    def _on_reset_today_clicked(self):
        """
        [NEW] 手动重置今日数据：清除所有历史缓存/看板，强制从零开始采集。
        用于解决重启后昨日数据污染问题，无需重启程序。
        """
        reply = QMessageBox.warning(
            self,
            "⚠️ 确认重置",
            "此操作将清除当前所有监控数据（重点表、板块评分、个股评分），\n"
            "让今日监控从零开始重新采集。\n\n"
            "❗ 操作不可撤销，确认继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            now_dt = datetime.now()
            # 1. 调用 detector 的统一重置方法
            self.detector._reset_daily_state(now_dt)
            # 2. 同步更新 _last_data_date 为今日，防止 _check_day_switch 再触发
            self.detector._last_data_date = now_dt.strftime('%Y-%m-%d')
            # 3. 确保退出历史模式
            if self._is_history_mode:
                self._is_history_mode = False
                self.detector.in_history_mode = False
                self.btn_live.setVisible(False)
                self.btn_history.setStyleSheet("")
            # 4. 重置搜索状态
            self._active_search_query = ""
            self._is_leader_search_mode = False
            # 5. 全量刷新 UI
            self.manual_refresh()
            self._populate_watchlist(reset_to_top=True)
            # 6. 更新状态栏
            if hasattr(self, 'status_lbl'):
                self.status_lbl.setText("🔄 已重置！正在重新采集今日数据...")
                self.status_lbl.setStyleSheet("color: #ff9900; font-weight: bold;")
            logger.debug("[Panel] 用户手动触发今日数据重置，所有历史缓存已清除。")
        except Exception as e:
            logger.error(f"[Panel] 重置今日数据失败: {e}")
            QMessageBox.critical(self, "重置失败", f"操作出错：{e}")


    def _locate_sector(self, sector_name: str):
        """在左侧板块表中找到并滚动到指定的板块"""
        if not sector_name: return
        for i in range(self.sector_table.rowCount()):
            item = self.sector_table.item(i, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == sector_name:
                self.sector_table.selectRow(i)
                self.sector_table.scrollToItem(item, QTableWidget.ScrollHint.PositionAtCenter)
                # 触发联动刷新右侧表
                self._on_sector_table_selection_changed(link_software=False)
                break

    # ------------------------------------------------------------------ misc
    @staticmethod
    def _session_str() -> str:
        n = datetime.now()
        hm = n.hour * 100 + n.minute
        if 915 <= hm <= 945:
            return "集合竞价"
        if 1430 <= hm <= 1500:
            return "尾盘异动"
        return "盘中监控"

    def _on_rearrange_clicked(self):
        """Trigger global window tiling."""
        try:
            try:
                from .qt_window_utils import tile_all_windows
            except (ImportError, ValueError):
                from qt_window_utils import tile_all_windows
            tile_all_windows()
        except Exception as e:
            logger.error(f"Rearrange error: {e}")


    # ── [NEW] Context Menu Handlers ──────────────────────────────
    def _on_sector_context_menu(self, pos):
        """板块列表右键菜单"""
        item = self.sector_table.itemAt(pos)
        if item is None:
            return
            
        row = self.sector_table.row(item)
        sector_name = self.sector_table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2a2a3e; color: #aad4ff; border: 1px solid #4a4a6e; } QMenu::item:selected { background-color: #3e3e5e; }")
        
        # 添加/删除 重点关注板块
        if sector_name in self.favorite_sectors:
            act_fav = menu.addAction("❌ 取消重点关注")
            act_fav.triggered.connect(lambda: self._remove_favorite_sector(sector_name))
        else:
            act_fav = menu.addAction("⭐ 设为重点关注")
            act_fav.triggered.connect(lambda: self._add_favorite_sector(sector_name))
            
        menu.addSeparator()
        act_reconstruct = menu.addAction("🛠️ 手工重建跟随股 (针对旧快照)")
        act_reconstruct.triggered.connect(lambda: self._handle_reconstruct_followers(sector_name))
        
        menu.exec(self.sector_table.viewport().mapToGlobal(pos))
        
    def _add_favorite_sector(self, sector_name):
        from ats.ui.favorite_actions import submit_favorite_action
        def _report(owner, _result, error):
            if hasattr(owner, 'status_lbl'):
                owner.status_lbl.setText(
                    f"{'⚠️ 保存失败' if error else '⭐ 已设为重点关注'}: {sector_name}"
                )
                owner.status_lbl.setStyleSheet("color: #ffaa00; font-weight: bold;" if error
                                               else "color: #00ff88; font-weight: bold;")
        submit_favorite_action(self, "add_favorite_sector_result", sector_name, on_complete=_report)
            
    def _remove_favorite_sector(self, sector_name):
        from ats.ui.favorite_actions import submit_favorite_action
        def _report(owner, _result, error):
            if hasattr(owner, 'status_lbl'):
                owner.status_lbl.setText(
                    f"{'⚠️ 保存失败' if error else '❌ 已取消重点关注'}: {sector_name}"
                )
                owner.status_lbl.setStyleSheet("color: #ffaa00; font-weight: bold;" if error
                                               else "color: #ffaa00; font-weight: bold;")
        submit_favorite_action(self, "remove_favorite_sector_result", sector_name, on_complete=_report)
        
    def _handle_reconstruct_followers(self, sector_name):
        """调用 detector 重建跟随股并刷新 UI"""
        self.detector.reconstruct_followers(sector_name)
        # 刷新板块列表（内部会重新填充）
        self._refresh_sector_list()
        
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText(f"✅ 板块 [{sector_name}] 跟随股已智能找回")
            self.status_lbl.setStyleSheet("color: #00ff88; font-weight: bold;")


if __name__ == "__main__":
    import sys
    from PyQt6.QtWidgets import QApplication

    # # 配置基础日志
    # logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

    # 简单的 MockMainWindow 以满足初始化需求
    class MockMainWindow:
        def __init__(self):
            self.realtime_service = None
    app = QApplication(sys.argv)
    
    # 尝试设置美观的暗色风格 (如果系统支持)
    app.setStyle('Fusion')
    
    mock_win = MockMainWindow()
    window = SectorBiddingPanel(main_window=mock_win, allow_real_close=True)
    window.show()
    
    sys.exit(app.exec())

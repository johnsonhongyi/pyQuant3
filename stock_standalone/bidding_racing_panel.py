# -*- coding: utf-8 -*-
import math
import os
import sys
import json
import time
import datetime
import re
import traceback
import threading
import gzip
import heapq
import hashlib
import pandas as pd
from typing import Dict, List, Any, Optional

# [🚀 预编译正则] 提升高频调用性能
_RE_NON_DIGIT = re.compile(r'[^\d]')
_RE_CAT_SPLIT = re.compile(r'[;；,，/|]')
_RE_BRACKET_CODE = re.compile(r'\((\d{6})\)')
_RE_QUERY_BRACKET = re.compile(r'^(.*?)\s*\((.*)\)$')
_RE_CHINESE_COND = re.compile(r'[\u4e00-\u9fa5\-]')

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QSlider, 
    QFrame, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QGraphicsDropShadowEffect, QPushButton,
    QMenu, QApplication, QDialog, QSplitter, QComboBox, QFileDialog, QMessageBox,
    QScrollArea, QCheckBox
)
from PyQt6.QtCore import Qt, pyqtSignal, QRect, QPoint, QPointF, QSize, QTimer, QByteArray, QEvent
from PyQt6.QtGui import (
    QPainter, QColor, QFont, QPen, QBrush, QConicalGradient, 
    QLinearGradient, QRadialGradient, QPolygon, QPainterPath
)

from tk_gui_modules.qt_table_utils import EnhancedTableWidget, NumericTableWidgetItem

from stock_logic_utils import toast_messageQT as toast_message

class LabeledStockItem(QTableWidgetItem):
    """支持信号优先级排序的表格项 - 确保 ⚡ 和 🔔 能够被排在最前面 (权重越大越靠前)"""
    def __init__(self, text, sort_prio=0):
        super().__init__(text)
        self.sort_prio = sort_prio # 2:⚡, 1:🔔, 0:普通

    def __lt__(self, other):
        try:
            if hasattr(other, 'sort_prio'):
                if self.sort_prio != other.sort_prio:
                    # Qt 排序: Ascending 时调用 __lt__，由于我们要 Descending 时 ⚡ 在前，
                    # 那么 Ascending 时 ⚡ 应该在后，即 ⚡(2) > 普通(0)
                    return self.sort_prio < other.sort_prio
            return super().__lt__(other)
        except: return super().__lt__(other)

from tk_gui_modules.window_mixin import WindowMixin
from JohnsonUtil import LoggerFactory, commonTips as cct
from alert_manager import get_alert_manager

from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE, SEARCH_HISTORY_FILE
try:
    from history_manager import quick_save_specific_history
    from query_engine_util import query_engine
except ImportError:
    from stock_standalone.history_manager import quick_save_specific_history
    from stock_standalone.query_engine_util import query_engine

logger = LoggerFactory.getLogger(name=__name__, level=LoggerFactory.WARNING)

# [NEW] 全局活动赛马详情窗口注册中心，用于跨窗口多级排序即时广播同步
_active_racing_detail_dialogs = []

SEARCH_HISTORY_GROUP = "bidding_racing"

# [🚀 DNA Process Management] 全局审计进程句柄，用于窗口复用
_DNA_AUDIT_PROCESS = None
_DNA_AUDIT_QUEUE = None
_QT_DNA_WIN_PERSIST = None

def _get_df_all_cascading(widget) -> Optional[pd.DataFrame]:
    """
    智能级联寻址 df_all
    1. 优先从 widget 自身获取 df_all
    2. 其次从 widget.main_app 获取 df_all
    3. 再次从 widget.parent() 获取 df_all 或 widget.parent().main_app 获取 df_all
    4. 最后从 widget.detector.main_app 获取 df_all
    """
    if widget is None:
        return None
    # 1. 自身
    df_all = getattr(widget, 'df_all', None)
    if df_all is not None and not df_all.empty:
        return df_all
    # 2. 自身的 main_app
    main_app = getattr(widget, 'main_app', None)
    if main_app is not None:
        df_all = getattr(main_app, 'df_all', None)
        if df_all is not None and not df_all.empty:
            return df_all
    # 3. 自身的 parent()
    parent_func = getattr(widget, 'parent', None)
    if parent_func is not None and callable(parent_func):
        p = parent_func()
        if p is not None:
            df_all = getattr(p, 'df_all', None)
            if df_all is not None and not df_all.empty:
                return df_all
            p_main = getattr(p, 'main_app', None)
            if p_main is not None:
                df_all = getattr(p_main, 'df_all', None)
                if df_all is not None and not df_all.empty:
                    return df_all
    # 4. 自身的 detector.main_app
    detector = getattr(widget, 'detector', None)
    if detector is not None:
        d_main = getattr(detector, 'main_app', None)
        if d_main is not None:
            df_all = getattr(d_main, 'df_all', None)
            if df_all is not None and not df_all.empty:
                return df_all
    return None

def _get_df_all_and_lock_cascading(widget):
    """
    智能级联寻址 df_all 及其对应的线程锁 _df_lock
    返回 (df_all, df_lock) 二元组
    """
    if widget is None:
        return None, None
    # 1. 自身
    df_all = getattr(widget, 'df_all', None)
    if df_all is not None and not df_all.empty:
        return df_all, getattr(widget, '_df_lock', None)
    # 2. 自身的 main_app
    main_app = getattr(widget, 'main_app', None)
    if main_app is not None:
        df_all = getattr(main_app, 'df_all', None)
        if df_all is not None and not df_all.empty:
            return df_all, getattr(main_app, '_df_lock', None)
    # 3. 自身的 parent()
    parent_func = getattr(widget, 'parent', None)
    if parent_func is not None and callable(parent_func):
        p = parent_func()
        if p is not None:
            df_all = getattr(p, 'df_all', None)
            if df_all is not None and not df_all.empty:
                return df_all, getattr(p, '_df_lock', None)
            p_main = getattr(p, 'main_app', None)
            if p_main is not None:
                df_all = getattr(p_main, 'df_all', None)
                if df_all is not None and not df_all.empty:
                    return df_all, getattr(p_main, '_df_lock', None)
    # 4. 自身的 detector.main_app
    detector = getattr(widget, 'detector', None)
    if detector is not None:
        d_main = getattr(detector, 'main_app', None)
        if d_main is not None:
            df_all = getattr(d_main, 'df_all', None)
            if df_all is not None and not df_all.empty:
                return df_all, getattr(d_main, '_df_lock', None)
    return None, None


def _safe_extract_dff2(df_all, code, detector=None) -> float:
    """从全局 df_all 安全提取 dff2 列，如果不存在或数据为空，优先使用 detector 中的 TickSeries 实时计算，其次使用 buy/trade 与 llow/low 自动计算"""
    dff2 = 0.0

    # 0. 【核心加固】优先从 df_all 中提取最权威的日内最低价 llow / low 作为基准最低价
    df_llow = None
    if df_all is not None and code in df_all.index:
        try:
            if 'llow' in df_all.columns:
                df_llow = df_all.loc[code, 'llow']
            elif 'low' in df_all.columns:
                df_llow = df_all.loc[code, 'low']
            
            if hasattr(df_llow, 'iloc'):
                df_llow = df_llow.iloc[0]
            if df_llow is not None:
                df_llow = float(df_llow)
                if df_llow <= 0.001:
                    df_llow = None
        except Exception:
            df_llow = None

    # 1. 优先尝试从 detector 实时 TickSeries 数据中计算 (回放及实盘最稳健、最准时的实时数据源)
    if detector is not None:
        try:
            with detector._lock:
                ts = detector._tick_series.get(code)
                if ts is not None:
                    # 现价优先使用 ts.current_price
                    buy_f = ts.current_price
                    # 最低价：【核心修复】优先使用从 df_all 中获取的最权威 llow (df_llow)，其次使用 ts.low_day，其次 open_price，其次 last_close
                    llow_f = df_llow if df_llow is not None else ts.low_day
                    if llow_f <= 0.001:
                        llow_f = ts.open_price
                    if llow_f <= 0.001:
                        llow_f = ts.last_close
                    
                    if buy_f > 0.001 and llow_f > 0.001:
                        dff2 = round((buy_f - llow_f) / llow_f * 100, 1)
                        return dff2
        except Exception:
            pass

    # 2. 如果 detector 提取不成功或未提供，再尝试从 df_all 提取 dff2 字段
    if df_all is not None and code in df_all.index:
        if 'dff2' in df_all.columns:
            try:
                val = df_all.loc[code, 'dff2']
                if hasattr(val, 'iloc'):
                    val = val.iloc[0]
                if val is not None and str(val) != 'nan':
                    dff2 = float(val)
                    if dff2 != 0.0:
                        return dff2
            except Exception:
                pass

        # 3. 如果还是没有提取到有效的 dff2，使用 buy/trade 与 llow/low 自动计算
        try:
            buy_val = None
            if 'buy' in df_all.columns:
                buy_val = df_all.loc[code, 'buy']
            elif 'trade' in df_all.columns:
                buy_val = df_all.loc[code, 'trade']
                
            if hasattr(buy_val, 'iloc'):
                buy_val = buy_val.iloc[0]
                
            # 最低价：优先使用已提取的 df_llow
            llow_f = df_llow
            if llow_f is None:
                llow_val = None
                if 'llow' in df_all.columns:
                    llow_val = df_all.loc[code, 'llow']
                elif 'low' in df_all.columns:
                    llow_val = df_all.loc[code, 'low']
                    
                if hasattr(llow_val, 'iloc'):
                    llow_val = llow_val.iloc[0]
                if llow_val is not None:
                    llow_f = float(llow_val)

            if buy_val is not None and llow_f is not None and llow_f > 0.001:
                buy_f = float(buy_val)
                dff2 = round((buy_f - llow_f) / llow_f * 100, 1)
        except Exception:
            pass
            
    return dff2

from PyQt6.QtWidgets import QStyledItemDelegate, QStyleOptionViewItem, QStyle
from PyQt6.QtGui import QPainter, QPen, QColor, QPalette, QTextDocument, QTextOption
from PyQt6.QtCore import QRect, pyqtSignal, QSize, Qt
import html

class HitHighlightDelegate(QStyledItemDelegate):
    """只将 [Hit: N] 部分渲染为蓝色，其余文字保持默认颜色，并支持长文本自动换行"""
    HIT_COLOR = QColor("#00BFFF")
    HIT_MARKER = "[Hit:"

    def paint(self, painter, option, index):
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        self.initStyleOption(option, index)

        # 强制清除背景，防止透明重叠导致的重影 (Ghosting)
        painter.fillRect(option.rect, QColor("#2C2C2E"))

        # 先用默认逻辑画背景（选中/悬停效果）
        style = option.widget.style() if option.widget else QApplication.style()
        opt_no_text = QStyleOptionViewItem(option)
        opt_no_text.text = ""  # 不让默认渲染画文字
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt_no_text, painter, option.widget)

        painter.save()
        # 严格裁剪绘制区域，防止文字溢出边界
        painter.setClipRect(option.rect)
        
        rect = option.rect.adjusted(6, 4, -4, -4)

        # 确定正文颜色（选中时用 HighlightedText，否则用 Text）
        if option.state & QStyle.StateFlag.State_Selected:
            normal_color = option.palette.color(QPalette.ColorRole.HighlightedText).name()
        else:
            normal_color = option.palette.color(QPalette.ColorRole.Text).name()

        hit_pos = text.find(self.HIT_MARKER)
        if hit_pos >= 0:
            # 三段分割: [正文] [Hit: ] [数字]
            colon_pos = text.find(': ', hit_pos)
            if colon_pos >= 0:
                normal_part = text[:colon_pos + 2]
                blue_part   = text[colon_pos + 2:]
            else:
                normal_part = text[:hit_pos]
                blue_part   = text[hit_pos:]

            html_normal = html.escape(normal_part).replace('\n', '<br>')
            html_blue = html.escape(blue_part).replace('\n', '<br>')
            html_text = f"<span style='color:{normal_color}'>{html_normal}</span><span style='color:{self.HIT_COLOR.name()}'>{html_blue}</span>"
        else:
            html_text = f"<span style='color:{normal_color}'>{html.escape(text).replace(chr(10), '<br>')}</span>"

        doc = QTextDocument()
        doc.setDefaultFont(option.font)
        
        # 强制任意位置换行，防止无空格的长文本无法折行而溢出
        text_option = doc.defaultTextOption()
        text_option.setWrapMode(QTextOption.WrapMode.WrapAnywhere)
        doc.setDefaultTextOption(text_option)
        
        doc.setTextWidth(rect.width())
        doc.setDocumentMargin(0)
        doc.setHtml(html_text)

        painter.translate(rect.topLeft())
        doc.drawContents(painter)
        painter.restore()

    def sizeHint(self, option, index):
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        self.initStyleOption(option, index)
        
        hit_pos = text.find(self.HIT_MARKER)
        if hit_pos >= 0:
            colon_pos = text.find(': ', hit_pos)
            if colon_pos >= 0:
                normal_part = text[:colon_pos + 2]
                blue_part   = text[colon_pos + 2:]
            else:
                normal_part = text[:hit_pos]
                blue_part   = text[hit_pos:]
            html_text = f"<span>{html.escape(normal_part)}</span><span>{html.escape(blue_part)}</span>"
        else:
            html_text = f"<span>{html.escape(text)}</span>"

        doc = QTextDocument()
        doc.setDefaultFont(option.font)
        
        text_option = doc.defaultTextOption()
        text_option.setWrapMode(QTextOption.WrapMode.WrapAnywhere)
        doc.setDefaultTextOption(text_option)
        
        # 精确匹配 paint 中的宽度计算，防止高度预估不足导致上下重影
        if option.widget:
            # 引入 minimumWidth 兜底，防止视图未完全显示或高频刷新时 viewport().width() 返回小值导致高度估算偏大
            available_w = max(option.widget.viewport().width(), option.widget.minimumWidth())
            # [🚀 核心加固] 扣除垂直滚动条预估宽度 (约16-25px) 及 adjusted(6, 4, -4, -4) 边缘缩进 10px，
            # 确保 sizeHint 的估算宽度略小于或等于实际绘制宽度，从而计算出足够安全的行高。
            available_w -= 35
        elif self.parent() and hasattr(self.parent(), 'width'):
            # 如果 parent 是 QComboBox，它的 view() 可能设置了 minimumWidth
            parent_widget = self.parent()
            combo_w = parent_widget.width()
            view_min_w = 0
            if hasattr(parent_widget, 'view') and parent_widget.view():
                view_min_w = parent_widget.view().minimumWidth()
            available_w = max(combo_w, view_min_w) - 35
        else:
            available_w = option.rect.width() - 10
            
        if available_w < 50:
            available_w = 650  # 与 view().setMinimumWidth 默认值对齐，保证默认良好的排版宽度
            
        doc.setTextWidth(max(10, available_w))
        doc.setDocumentMargin(0)
        doc.setHtml(html_text)
        
        return QSize(int(doc.idealWidth()) + 10, int(doc.size().height()) + 14)

GLOBAL_SCROLLBAR_STYLE = """
QScrollBar:vertical {
    border: none;
    background: transparent;
    width: 4px;
    margin: 0px;
}
QScrollBar::handle:vertical {
    background: #3A3A3C;
    min-height: 20px;
    border-radius: 2px;
}
QScrollBar::handle:vertical:hover {
    background: #555555;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}

QScrollBar:horizontal {
    border: none;
    background: transparent;
    height: 4px;
    margin: 0px;
}
QScrollBar::handle:horizontal {
    background: #3A3A3C;
    min-width: 20px;
    border-radius: 2px;
}
QScrollBar::handle:horizontal:hover {
    background: #555555;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: transparent;
}
"""


# [🚀 渲染优化] 赛马明细窗 Top-K 渲染上限 (支持命令行 -display-k 修改)
RENDER_TOP_K = 200

def _standalone_dna_audit_process_entry(input_queue, initial_data=None):
    """
    独立进程入口：Tkinter + 回测审计安全隔离版本（稳定修复版）
    支持通过 input_queue 接收新审计任务实现窗口复用
    """
    import tkinter as tk
    import queue

    try:
        from backtest_feature_auditor import (
            audit_multiple_codes,
            show_dna_audit_report_window
        )

        root = tk.Tk()
        root.withdraw()

        # 窗口句柄存储，用于复用
        audit_win = None

        is_exiting = False
        def safe_exit():
            nonlocal is_exiting
            if is_exiting: return
            is_exiting = True
            try:
                root.quit()
            except: pass
            try:
                root.destroy()
            except: pass
            finally:
                os._exit(0)

        # =========================
        # ✔ 信号处理
        # =========================
        import signal
        def handler(signum, frame):
            logger.info(f"📍 DNA Audit Process received signal {signum}, exiting safely...")
            try:
                root.after(0, safe_exit)
            except:
                os._exit(0)
        
        signal.signal(signal.SIGTERM, handler)
        if hasattr(signal, 'SIGBREAK'):
            signal.signal(signal.SIGBREAK, handler)

        # =========================
        # ✔ 窗口关闭事件
        # =========================
        root.protocol("WM_DELETE_WINDOW", safe_exit)

        def check_queue():
            """[🚀 NEW] 轮询任务队列，实现窗口内容热更新"""
            nonlocal audit_win
            try:
                # 尽可能处理完队列中所有堆积的任务
                while not input_queue.empty():
                    code_to_name = input_queue.get_nowait()
                    if code_to_name == "QUIT":
                        safe_exit()
                        return
                    
                    if not isinstance(code_to_name, dict):
                        continue
                        
                    # 执行审计逻辑
                    codes = list(code_to_name.keys())
                    summaries = audit_multiple_codes(codes, code_to_name=code_to_name)

                    if summaries:
                        # 检查窗口是否存在且未被销毁
                        if audit_win and audit_win.winfo_exists():
                            # 🚀 窗口复用：更新现有窗口内容
                            logger.info(f"🔄 Reusing DNA Audit Window for {len(summaries)} stocks")
                            audit_win.update_report(summaries)
                        else:
                            # 🚀 创建新窗口
                            logger.info(f"🧬 Creating new DNA Audit Window for {len(summaries)} stocks")
                            audit_win = show_dna_audit_report_window(summaries, parent=root)
                    else:
                        logger.warning("📍 DNA Audit produced no summaries.")
            except Exception as e:
                # 队列为空或其他异常不终止，仅记录
                pass
            
            # 每 500ms 检查一次队列
            root.after(500, check_queue)

        # =========================
        # ✔ 启动逻辑
        # =========================
        if initial_data:
            input_queue.put(initial_data)
            
        root.after(100, check_queue)
        root.mainloop()

    except Exception as e:
        print(f"❌ Standalone DNA Process Crash: {e}")
        sys.exit(1)

# [🚀 DNA 统一分发] 模块级分发中枢：兼容 Tkinter 宿统与 Standalone Qt 进程
def dispatch_dna_audit(code_to_name, parent_widget=None):
    """
    DNA 审计分发中枢（支持窗口复用与进程单例）
    """
    if not code_to_name:
        return

    # =========================
    # 1. Tk 主程序模式（优先）
    # =========================
    main_app = None
    p = parent_widget
    while p:
        if hasattr(p, 'main_app'):
            main_app = getattr(p, 'main_app', None)
            if main_app:
                break
        p = p.parent()

    if main_app and hasattr(main_app, 'tk_dispatch_queue') and hasattr(main_app, '_run_dna_audit_batch'):
        main_app.tk_dispatch_queue.put(
            lambda: main_app._run_dna_audit_batch(code_to_name)
        )
        return

    # =========================
    # 2. 本地 Qt 模式 (如果在 Qt 运行环境中)
    # =========================
    # 既然已经有了 QtDnaAuditReportWindow，且在 Qt 主线程中，我们可以直接在主线程中加载/显示，无需启动独立 Tk 进程！
    from PyQt6.QtWidgets import QApplication
    if QApplication.instance():
        global _QT_DNA_WIN_PERSIST
        try:
            from backtest_feature_auditor import audit_multiple_codes
            from ats.ui.multi_period_dialog import QtDnaAuditReportWindow
            from PyQt6.QtCore import Qt
            from PyQt6.QtWidgets import QMessageBox

            # 设置等待光标
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            QApplication.processEvents()

            _period_data = None
            p = parent_widget if parent_widget else QApplication.activeWindow()
            while p:
                for attr in ('_last_flat_df', 'last_result_df', 'flat_df', 'result_df', 'df_all', 'current_df', 'top_now'):
                    df_cand = getattr(p, attr, None)
                    if df_cand is not None and not df_cand.empty:
                        _period_data = df_cand
                        break
                if _period_data is not None:
                    break
                p = p.parent() if hasattr(p, 'parent') and callable(p.parent) else None

            summaries = audit_multiple_codes(
                list(code_to_name.keys()),
                end_date=None,
                code_to_name=code_to_name,
                progress_callback=None,
                resample='d',
                period_data=_period_data
            )

            if summaries:
                # 寻找或者绑定窗口到 parent_widget 上，防止被 GC
                win_parent = parent_widget if parent_widget else QApplication.activeWindow()
                
                # 为了防止窗口对象被垃圾回收，挂载到全局
                _QT_DNA_WIN_PERSIST = QtDnaAuditReportWindow(summaries, parent=win_parent, end_date=None, resample='d')
                _QT_DNA_WIN_PERSIST.show()
                logger.info(f"🧬 Created native Qt DNA Audit Window for {len(summaries)} stocks")
                return None
            else:
                QMessageBox.warning(parent_widget, "DNA 审计", "没有产生审计数据或结论。")
                return None
        except Exception as e:
            logger.error(f"❌ [Racing] 本地 Qt DNA 审计执行失败: {e}", exc_info=True)
            # 失败则不返回，继续执行下面的独立进程降级逻辑
        finally:
            QApplication.restoreOverrideCursor()

    # =========================
    # 3. 独立进程模式（Qt fallback）
    # =========================
    global _DNA_AUDIT_PROCESS, _DNA_AUDIT_QUEUE
    
    import multiprocessing as mp
    
    # 检查现有进程是否存活
    if _DNA_AUDIT_PROCESS and _DNA_AUDIT_PROCESS.is_alive():
        logger.info("🚀 Reusing existing DNA Audit Process")
        _DNA_AUDIT_QUEUE.put(code_to_name)
        return _DNA_AUDIT_PROCESS

    # 否则，启动新进程
    logger.warning(
        f"📍 [Racing] 启动 DNA 降级审计 (Process-Isolated) - 共 {len(code_to_name)} 只个股"
    )

    try:
        # Windows / macOS / Linux 统一稳定模式
        ctx = mp.get_context("spawn")
        _DNA_AUDIT_QUEUE = ctx.Queue()
        
        _DNA_AUDIT_PROCESS = ctx.Process(
            target=_standalone_dna_audit_process_entry,
            args=(_DNA_AUDIT_QUEUE, code_to_name),
            daemon=False  # ❗必须 False（否则 Tk 未执行完会被杀）
        )

        _DNA_AUDIT_PROCESS.start()
        return _DNA_AUDIT_PROCESS

    except Exception as e:
        logger.error(f"❌ [Racing] 无法启动 DNA 独立进程: {e}")
        return None
    

# [🚀 极致性能] 模块级配置持久化 (GZIP + JSON)
def _get_racing_config_path():
    """获取标准化的绝对路径，确保集成与独立模式路径对齐"""
    try:
        base_dir = cct.get_app_root()
        path = os.path.join(base_dir, "snapshots", "bidding_racing_ui_state_v3.json.gz")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path
    except:
        return "snapshots/bidding_racing_ui_state_v3.json.gz"

RACING_CONFIG_LOCK = threading.RLock() # [🚀 修复] 提升为可重入锁，确保嵌套读写时不会发生死锁

def _get_racing_config():
    """读取全局持久化配置 - [🚀 增强版] 支持 Gzip/Zlib/Plain 自动识别，并具备备份自愈恢复机制"""
    path = _get_racing_config_path()
    
    def try_read_file(filepath):
        """尝试安全读取和解析文件"""
        if not os.path.exists(filepath):
            return None
        try:
            with open(filepath, "rb") as f:
                raw_data = f.read()
            if not raw_data:
                return None
            
            # 自适应解压
            try:
                if raw_data.startswith(b'\x1f\x8b'):
                    import gzip
                    data = gzip.decompress(raw_data).decode('utf-8')
                elif raw_data.startswith(b'\x78\x9c'):
                    import zlib
                    data = zlib.decompress(raw_data).decode('utf-8')
                else:
                    data = raw_data.decode('utf-8')
                return json.loads(data)
            except Exception:
                return None
        except Exception:
            return None

    with RACING_CONFIG_LOCK:
        # 1. 优先尝试读取主配置文件
        config = try_read_file(path)
        if config is not None and isinstance(config, dict) and len(config) > 0:
            return config
            
        # 2. [🔒 容灾自愈] 如果主配置损坏、无法读取或为空，尝试从历史每日备份中恢复
        try:
            base_dir = os.path.dirname(path)
            if os.path.exists(base_dir):
                base_name = os.path.basename(path).replace(".json.gz", "")
                # 扫描备份格式 v3_YYYYMMDD.json.gz
                pattern = re.compile(rf"{re.escape(base_name)}_(\d{{8}})\.json\.gz")
                
                backups = []
                for f in os.listdir(base_dir):
                    match = pattern.match(f)
                    if match:
                        date_str = match.group(1)
                        backups.append((date_str, os.path.join(base_dir, f)))
                
                if backups:
                    # 按照日期倒序排列，最鲜活的排在最前
                    backups.sort(key=lambda x: x[0], reverse=True)
                    for date_str, backup_file in backups:
                        logger.warning(f"⚠️ [RacingConfig] 主配置读取失败，正在尝试从备份恢复: {backup_file}")
                        restored_conf = try_read_file(backup_file)
                        if restored_conf is not None and isinstance(restored_conf, dict) and len(restored_conf) > 0:
                            logger.info(f"✅ [RacingConfig] 成功从备份 {date_str} 中自愈恢复配置数据！")
                            # 尝试紧急物理修复损坏的主配置文件
                            try:
                                import gzip
                                conf_data = json.dumps(restored_conf).encode('utf-8')
                                with gzip.open(path, "wb") as f_main:
                                    f_main.write(conf_data)
                            except Exception:
                                pass
                            return restored_conf
        except Exception as err:
            logger.debug(f"Backup recovery process crashed: {err}")
            
        return {}

def _save_racing_config(conf: dict, force=False):
    """保存配置并合并历史记录 - [🔒 原子写入防崩溃防空刷版]"""
    # [🔒 安全加固] 确保持久化数据仅在交易日保存，防止非交易日空刷覆盖
    # 如果是强制保存 (如用户手动触发合并/重置)，则绕过交易日检查
    if not force and not cct.get_trade_date_status():
        return
        
    path = _get_racing_config_path()
    with RACING_CONFIG_LOCK:
        try:
            # 1. 读取已有主配置并合并本次更新项
            old_conf = _get_racing_config()
            for k, v in conf.items():
                old_conf[k] = v
            
            # [🔒 最终屏障] 如果合并后的全量配置依然是空的，绝对不允许写入，防止将配置文件毁坏式覆盖为空
            if not old_conf:
                logger.warning("⚠️ [RacingConfig] 合并后的配置为空，已强制拦截此次覆盖式落盘，保护历史资产。")
                return
                
            conf_data = json.dumps(old_conf).encode('utf-8')
            
            # [🚀 原子物理存盘] 先写入临时的 .tmp 文件，最后使用 rename 物理覆盖，彻底杜绝写入时断电等物理损坏导致的数据毁灭
            dir_name = os.path.dirname(path)
            import tempfile
            fd, temp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
            try:
                with os.fdopen(fd, 'wb') as tmp:
                    with gzip.GzipFile(fileobj=tmp, mode='wb') as f:
                        f.write(conf_data)
                # os.replace 保证了在任何操作系统下都是原子性的秒级覆盖
                os.replace(temp_path, path)
            except Exception as inner_e:
                if os.path.exists(temp_path):
                    try: os.remove(temp_path)
                    except: pass
                raise inner_e
                
            # 2. [🚀 自动备份] 生成每日独立快照
            today_str = datetime.datetime.now().strftime("%Y%m%d")
            backup_path = path.replace(".json.gz", f"_{today_str}.json.gz")
            if not os.path.exists(backup_path):
                # 仅在当天第一个备份不存在时写入，节省 IO
                # 备份写入也进行原子化防护
                fd_b, temp_path_b = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
                try:
                    with os.fdopen(fd_b, 'wb') as tmp_b:
                        with gzip.GzipFile(fileobj=tmp_b, mode='wb') as f_b:
                            f_b.write(conf_data)
                    os.replace(temp_path_b, backup_path)
                    logger.info(f"📅 [RacingConfig] 已创建今日备份: {today_str}")
                except Exception:
                    if os.path.exists(temp_path_b):
                        try: os.remove(temp_path_b)
                        except: pass
                
                # 3. [🔒 自动轮转] 清理 10 天前的旧数据
                _rotate_racing_configs(path)

        except Exception as e:
            logger.error(f"❌ [RacingConfig] Save Failed: {e}")

def _rotate_racing_configs(main_path: str):
    """[自动清理] 保留最近 10 天的备份文件"""
    try:
        base_dir = os.path.dirname(main_path)
        base_name = os.path.basename(main_path).replace(".json.gz", "")
        
        # 扫描目录下的备份文件 (匹配 v3_YYYYMMDD.json.gz)
        pattern = re.compile(rf"{re.escape(base_name)}_(\d{{8}})\.json\.gz")
        
        backups = []
        for f in os.listdir(base_dir):
            match = pattern.match(f)
            if match:
                date_str = match.group(1)
                backups.append((date_str, os.path.join(base_dir, f)))
        
        if not backups: return
        
        # 按日期排序
        backups.sort(key=lambda x: x[0], reverse=True)
        
        # 保留最近 10 个
        if len(backups) > 10:
            for date_str, f_path in backups[10:]:
                try:
                    os.remove(f_path)
                    logger.info(f"🗑️ [Cleanup] 已删除 10 天前的过期配置: {os.path.basename(f_path)}")
                except: pass
    except Exception as e:
        logger.debug(f"⚠️ [Cleanup] Rotation Error: {e}")

def get_racing_role(ts):
    if not ts: return "静默"
    # 增加属性存在性与 None 检查
    score = getattr(ts, 'score', 0) or 0
    current_pct = getattr(ts, 'current_pct', 0) or 0
    market_role = getattr(ts, 'market_role', "") or ""
    first_breakout_ts = getattr(ts, 'first_breakout_ts', 0) or 0
    pattern_hint = getattr(ts, 'pattern_hint', "") or ""

    is_leader = (market_role == "主帅" or (score > 60 and first_breakout_ts > 0))
    if is_leader: return "龙头"
    
    is_confirmed = any(word in pattern_hint for word in ["确认", "突破", "确核", "V反", "SBC"])
    if is_confirmed: return "确核"
    
    # [🚀 门槛下调] 只要有涨跌幅，就算作“跟涨”，确保饼图有颜色
    if score > 0.5 or abs(current_pct) > 0.01: return "跟涨"
    return "静默"


class RacingPieWidget(QWidget):
    """
    高性能交互式饼图 - 赛马场分类筛选指挥台
    """
    category_selected = pyqtSignal(str) # 筛选信号
    category_double_clicked = pyqtSignal(str) # 双击信号

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(150, 150)
        self.setMouseTracking(True)
        self.data = {"龙头": 0, "确核": 0, "跟涨": 0, "静默": 100}
        self.colors = {
            "龙头": QColor("#FF3B30"),  # 苹果红 (更有力)
            "确核": QColor("#FF9500"),  # 橙色
            "跟涨": QColor("#5856D6"),  # 紫色
            "静默": QColor("#3A3A3C")   # 稍亮一点的深灰，防止背景融合
        }
        self.selected_category = None
        self._hover_category = None
        self._angles_cache = {} 
        self._grad_cache = {} 
        self._animation_angle = 0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_animation)
        self._timer.start(200) 
        
    def closeEvent(self, event):
        if hasattr(self, '_timer') and self._timer:
            try:
                self._timer.stop()
                self._timer.deleteLater()
                self._timer = None
            except: pass
        super().closeEvent(event) 
        
    def _update_animation(self):
        if self.data.get("静默", 0) >= 99 or self.selected_category:
             return
        self._animation_angle = (self._animation_angle + 2) % 360 
        self.update()

    def set_data(self, distribution: Dict[str, int]):
        if self.data != distribution:
            self.data = distribution
            self.update()

    def _get_grad(self, color):
        key = color.name()
        if key not in self._grad_cache:
            grad = QConicalGradient(QPointF(0, 0), 270)
            grad.setColorAt(0, color)
            grad.setColorAt(1, color.lighter(130))
            self._grad_cache[key] = grad
        return self._grad_cache[key]

    def _get_hit_category(self, pos: QPoint):
        rect = self.rect()
        center = rect.center()
        dist = math.sqrt((pos.x() - center.x())**2 + (pos.y() - center.y())**2)
        side = min(rect.width(), rect.height()) - 40
        if dist < side * 0.3: return "ALL"
        if dist > side * 0.5: return None
        
        angle = math.degrees(math.atan2(-(pos.y() - center.y()), pos.x() - center.x()))
        if angle < 0: angle += 360
        
        for cat, (start, span) in self._angles_cache.items():
            real_start = (start / 16) % 360
            real_span = (span / 16)
            if real_span < 0:
                a_end = real_start
                a_start = real_start + real_span
            else:
                a_start = real_start
                a_end = real_start + real_span
                
            hit = False
            if a_start < 0:
                if angle >= (a_start + 360) or angle <= a_end: hit = True
            elif a_end > 360:
                if angle >= a_start or angle <= (a_end - 360): hit = True
            else:
                if a_start <= angle <= a_end: hit = True
            if hit: return cat
        return None

    def mousePressEvent(self, event):
        cat = self._get_hit_category(event.pos())
        if cat:
            self.selected_category = cat if cat != "ALL" else None
            self.category_selected.emit(cat)
            self.update()

    def mouseDoubleClickEvent(self, event):
        cat = self._get_hit_category(event.pos())
        if cat and cat != "ALL":
            self.category_double_clicked.emit(cat)

    def mouseMoveEvent(self, event):
        old_hover = self._hover_category
        self._hover_category = self._get_hit_category(event.pos())
        if old_hover != self._hover_category:
            self.update()
            if self._hover_category and self._hover_category != "ALL":
                from PyQt6.QtWidgets import QToolTip
                count = self.data.get(self._hover_category, 0)
                total = sum(self.data.values()) or 1
                percent = count / total * 100
                QToolTip.showText(event.globalPosition().toPoint(), f"<b>{self._hover_category}</b><br/>数量: {count} 只<br/>占比: {percent:.1f}%")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        rect = self.rect()
        side = min(rect.width(), rect.height()) - 40
        center = rect.center()
        pie_rect = QRect((rect.width()-side)//2, (rect.height()-side)//2, side, side)
        
        total = sum(self.data.values())
        if total == 0: total = 1
        
        start_angle = 90 * 16
        self._angles_cache = {}
        
        glow = QRadialGradient(QPointF(center), side/2)
        glow.setColorAt(1.0, QColor(255, 255, 255, 5))
        painter.setBrush(glow)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(pie_rect.adjusted(-5, -5, 5, 5))

        for label, val in self.data.items():
            if val == 0: continue
            span_angle = -int((val / total) * 360 * 16)
            self._angles_cache[label] = (start_angle, span_angle)
            
            color = self.colors.get(label, Qt.GlobalColor.gray)
            if self.selected_category == label:
                color = color.lighter(130)
                draw_rect = pie_rect.adjusted(-2, -2, 2, 2)
            elif self._hover_category == label:
                color = color.lighter(115)
                draw_rect = pie_rect
            else:
                draw_rect = pie_rect

            grad = self._get_grad(color)
            grad.setCenter(QPointF(center))
            grad.setAngle(270 - self._animation_angle)
            
            painter.setBrush(grad)
            # 强化边界感，确保 100% 占比时也能看到一个完整的圆环
            painter.setPen(QPen(QColor(255, 255, 255, 30), 1))
            painter.drawPie(draw_rect, start_angle, span_angle)
            start_angle += span_angle

        inner_side = side * 0.6
        inner_rect = QRect((rect.width()-inner_side)//2, (rect.height()-inner_side)//2, inner_side, inner_side)
        inner_grad = QLinearGradient(QPointF(inner_rect.topLeft()), QPointF(inner_rect.bottomRight()))
        inner_grad.setColorAt(0, QColor(30, 30, 35, 255))
        inner_grad.setColorAt(1, QColor(5, 5, 8, 255))
        painter.setBrush(inner_grad)
        painter.setPen(QPen(QColor(255, 255, 255, 40), 1))
        painter.drawEllipse(inner_rect)
        
        painter.setPen(Qt.GlobalColor.white)
        font = QFont("Microsoft YaHei", 11)
        font.setBold(True)
        painter.setFont(font)
        
        if self.selected_category:
            title = f"筛选: {self.selected_category}"
            count_txt = f"{self.data.get(self.selected_category, 0)} 只"
        else:
            title = "赛马分布"
            count_txt = f"总量: {sum(self.data.values())}"
            
        painter.drawText(inner_rect.adjusted(0, -10, 0, -10), Qt.AlignmentFlag.AlignCenter, title)
        font.setPointSize(9); font.setBold(False); painter.setFont(font)
        painter.drawText(inner_rect.adjusted(0, 15, 0, 15), Qt.AlignmentFlag.AlignCenter, count_txt)

class SectorDetailDialog(QDialog, WindowMixin):
    """板块成分股详情弹窗 - 结构与领军个股一致"""
    def __init__(self, sector_name, detector, linkage_cb, parent=None):
        super().__init__(None) # [🚀 独立窗口解耦] 传入 None，在 Windows 任务栏和 OS 窗口管理中完全解耦父子拥有关系，实现单独操作
        self._py_parent = parent
        # 必须最先赋值
        self.detector = detector
        self.linkage_cb = linkage_cb
        self.sector_name = sector_name
        
        self.setWindowTitle(f"🔭 板块详情: {sector_name}")
        self.resize(850, 520)
        flags = self.windowFlags()
        flags &= ~Qt.WindowType.Dialog
        flags |= Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setStyleSheet("""
            QWidget { background-color: #060608; color: #E0E0E0; font-family: 'Segoe UI', 'Microsoft YaHei'; }
            QDialog { border: 1px solid #333; }
        """)

        # 恢复物理位置与大小持久化
        self._restore_geometry()
        
        self.setUpdatesEnabled(False)
        self._sort_col = 2 # 默认排序: 结构分
        self._sort_order = Qt.SortOrder.DescendingOrder
        
        # [NEW] 注册到全局活动详情窗口列表
        if self not in _active_racing_detail_dialogs:
            _active_racing_detail_dialogs.append(self)
            
        # [NEW] 加载赛马详情共用多级排序状态
        self._apply_saved_racing_detail_sort()
        
        # [NEW] 启动保护锁，防止初始化时的自动布局覆盖用户保存的列宽
        self._boot_lock = True
        self._is_height_doubled = False # [NEW] 高度翻倍状态位
        self._show_reason = False       # [NEW] 形态详情/理由显示标志 (默认关闭)
        
        # [🚀 极限性能] 状态追踪
        self._last_rendered_version = -1
        self._last_rendered_ts = 0.0
        self._dirty = False
        self._init_refresh_count = 0  # [NEW] 初始强制刷新计数器
        
        self._init_ui()
        
        # 延迟恢复表头状态 (确保窗口布局已初步完成)
        QTimer.singleShot(150, self._restore_header_state)
        
        # 1秒后解除保护锁
        QTimer.singleShot(1000, self._release_boot_lock)
        
        # 启动定时刷新
        self.timer = QTimer(self)
        try:
            self.timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.timer.timeout.connect(self.refresh_data)
        self.timer.start(500) 
        self.refresh_data()
        self._update_header_labels()
        self.setUpdatesEnabled(True)
        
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
        self._favorites_poll_timer.start()

    def _restore_geometry(self):
        """从 window_config.json 恢复竞价板块详情弹窗位置与大小"""
        try:
            from sys_utils import get_app_root, get_conf_path
            import json, os
            from PyQt6.QtCore import QByteArray
            cfg_path = get_conf_path("window_config.json", get_app_root())
            if os.path.exists(cfg_path):
                with open(cfg_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                geom = data.get("ats_racing_sector_detail_dialog_geom")
                if geom:
                    self.restoreGeometry(QByteArray.fromHex(geom.encode('utf-8')))
        except Exception:
            pass

    def _save_geometry(self):
        """原子写盘持久化竞价板块详情弹窗位置与大小至 window_config.json"""
        try:
            from sys_utils import get_app_root, get_conf_path
            from ats.ui.styles import CONFIG_FILE_LOCK
            import json, os
            cfg_path = get_conf_path("window_config.json", get_app_root())
            with CONFIG_FILE_LOCK:
                data = {}
                if os.path.exists(cfg_path):
                    try:
                        with open(cfg_path, 'r', encoding='utf-8') as f:
                            data = json.load(f)
                    except Exception:
                        data = {}
                data["ats_racing_sector_detail_dialog_geom"] = self.saveGeometry().toHex().data().decode('utf-8')
                tmp_path = cfg_path + ".tmp_racing_sector_detail"
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, cfg_path)
        except Exception:
            pass

    def closeEvent(self, event):
        """关闭时自动持久化窗口大小与位置"""
        self._save_geometry()
        if self in _active_racing_detail_dialogs:
            try: _active_racing_detail_dialogs.remove(self)
            except: pass
        super().closeEvent(event)

    def hideEvent(self, event):
        """隐藏时自动持久化窗口大小与位置"""
        self._save_geometry()
        super().hideEvent(event)

    def parent(self):
        """重写 parent 方法，为 Python 层业务逻辑保留对主窗口 of 引用"""
        return getattr(self, "_py_parent", None)

    def get_ui_state(self):
        """导出窗口状态用于统一管理"""
        try:
            return {
                "geometry": self.saveGeometry().toHex().data().decode(),
                "column_widths": [self.table.columnWidth(i) for i in range(self.table.columnCount())],
                "show_reason": self._show_reason
            }
        except:
            return None

    def apply_ui_state(self, state, _retry_ts=None):
        """应用外部恢复的状态（带启动保护锁 + 超时兜底）"""
        if not state:
            return
        
        self._show_reason = state.get("show_reason", False)
        if hasattr(self, 'table'):
            self.table.setColumnHidden(8, not self._show_reason)

        # 初始化首次时间戳
        if _retry_ts is None:
            _retry_ts = time.time()

        try:
            # --- 启动保护锁 ---
            if hasattr(self, '_boot_lock') and self._boot_lock:
                # 超时 3 秒强制执行
                if time.time() - _retry_ts < 3:
                    QTimer.singleShot(
                        100, 
                        lambda: self.apply_ui_state(state, _retry_ts)
                    )
                    return
                # 超时后继续执行（兜底）
                # print("[UI_STATE] boot lock timeout, force apply")

            # --- 恢复 geometry ---
            if "geometry" in state:
                self.restoreGeometry(
                    QByteArray.fromHex(state["geometry"].encode())
                )

            # --- 恢复列宽 ---
            widths = state.get("column_widths")
            if widths:
                header = self.table.horizontalHeader()
                header.blockSignals(True)
                try:
                    for i, w in enumerate(widths):
                        if i < self.table.columnCount() and w > 10:
                            self.table.setColumnWidth(i, w)
                finally:
                    header.blockSignals(False)

        except Exception as e:
            # 建议至少打日志，裸 except 很危险
            print(f"[UI_STATE] apply failed: {e}")

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        
        # [🚀 标题栏交互增强] 创建可交互标题区域
        self.header_frame = QFrame()
        self.header_frame.setObjectName("header_frame")
        self.header_frame.setStyleSheet("""
            QFrame#header_frame { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1A1A1E, stop:1 #060608); border-bottom: 2px solid #222; }
        """)
        self.header_frame.mouseDoubleClickEvent = lambda e: self._on_header_double_click(e)
        header_layout = QHBoxLayout(self.header_frame)
        header_layout.setContentsMargins(6, 4, 6, 4)
        header_layout.setSpacing(10)
        
        self.title_lbl = QLabel(f"🔥 {self.sector_name} - 个股明细")
        self.title_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #00FFCC; letter-spacing: 1px;")
        header_layout.addWidget(self.title_lbl)
        
        header_layout.addStretch()
        
        self.btn_toggle_reason = QPushButton("理由: 关")
        self.btn_toggle_reason.setCheckable(True)
        self.btn_toggle_reason.setChecked(self._show_reason)
        self.btn_toggle_reason.setText("理由: 开" if self._show_reason else "理由: 关")
        self.btn_toggle_reason.setStyleSheet("""
            QPushButton { background-color: #333; color: #AAA; border: 1px solid #555; padding: 4px 8px; border-radius: 4px; font-size: 11px; }
            QPushButton:checked { background-color: #005BB7; color: white; border: 1px solid #00FFCC; }
            QPushButton:hover { border: 1px solid white; }
        """)
        self.btn_toggle_reason.clicked.connect(self._toggle_reason_column)
        header_layout.addWidget(self.btn_toggle_reason)

        self.btn_dna = QPushButton("🚀 DNA审计")
        self.btn_dna.setStyleSheet("background-color: #333; color: white; border: 1px solid #555; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        self.btn_dna.clicked.connect(self._run_dna_audit_top20)
        header_layout.addWidget(self.btn_dna)
        
        layout.addWidget(self.header_frame)
        
        self.table = EnhancedTableWidget(0, 9)
        self.table.setSortingEnabled(False) # [🚀 性能优化] 禁用 Qt 内部排序，防止与 Python 手动排序冲突
        self.table.setHorizontalHeaderLabels(["代码", "名称", "结构分", "活跃", "涨幅", "起点", "DFF", "DFF2", "形态详情"])
        if self.table.horizontalHeaderItem(6):
            self.table.horizontalHeaderItem(6).setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if self.table.horizontalHeaderItem(7):
            self.table.horizontalHeaderItem(7).setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        
        # [NEW] 形态详情列控制
        self.table.setColumnHidden(8, not self._show_reason)
        if self._show_reason:
            self.table.setColumnWidth(8, 180)

        self.table.setAlternatingRowColors(True)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #060608; alternate-background-color: #0C0C10; color: #EEE; gridline-color: #1A1A1A; outline: none; border: none; }
            QHeaderView::section { background-color: #1A1A1E; color: #AAA; padding: 6px; border: none; border-right: 1px solid #222; border-bottom: 1px solid #222; font-weight: bold; }
            QTableWidget::item:selected { background-color: #004488; }
        """ + GLOBAL_SCROLLBAR_STYLE)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setDefaultSectionSize(90)
        
        self.table.code_clicked.connect(lambda c, n: self.linkage_cb(c, n, source="sector_dialog_link"))
        self.table.code_double_clicked.connect(lambda c, n: self.linkage_cb(c, n, source="sector_dialog_double"))
        
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        self.table.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.horizontalHeader().customContextMenuRequested.connect(self._on_header_context_menu)
        # [统一管理] 停用实时列宽保存，由主面板统一落盘
        # self.table.horizontalHeader().sectionResized.connect(self._save_header_state)
        # 右键菜单支持 - [🚀 直出一层] 禁用基类默认菜单干扰
        self.table._enable_default_menu = False
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        
        layout.addWidget(self.table)
        

        
        # [🚀 新增] 底部统计信息栏
        self.status_lbl = QLabel("统计: --")
        self.status_lbl.setStyleSheet("color: #AAA; font-size: 11px; padding: 2px; background-color: #111; border-top: 1px solid #333;")
        layout.addWidget(self.status_lbl)

    def _on_header_double_click(self, event):
        """[🚀 交互增强] 双击标题栏高度翻倍/恢复"""
        if not self._is_height_doubled:
            # 记录当前高度并翻倍
            self._original_height_snap = self.height()
            screen_h = QApplication.primaryScreen().availableGeometry().height()
            # 计算翻倍后的高度，但不超过屏幕高度
            target_h = min(self._original_height_snap * 2, screen_h - 100)
            self.resize(self.width(), target_h)
            self._is_height_doubled = True
            logger.debug(f"📐 [Detail] {self.sector_name} 高度已翻倍至 {target_h}")
        else:
            # 恢复高度
            h = getattr(self, '_original_height_snap', 500)
            self.resize(self.width(), h)
            self._is_height_doubled = False
            logger.debug(f"📐 [Detail] {self.sector_name} 高度已恢复至 {h}")

    def _get_synthetic_score(self, ts):
        """[🚀 性能加速版] 动态合成显示分数"""
        try:
            # 优先尝试直接访问，消除 getattr 的字典查找开销
            main_score = ts.score
            if main_score < 0.01:
                activity_score = (getattr(ts, 'signal_count', 0) * 1.5) + (abs(ts.current_pct) * 0.2)
                return max(activity_score, getattr(ts, 'momentum_score', 0) * 0.05)
            return main_score
        except AttributeError:
            return 0.0

    def refresh_data(self):
        try:
            if hasattr(self, 'timer') and self.timer is not None:
                from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                _want_ms = int(_pmb_ms(500, 5000, 180000))
                if self.timer.interval() != _want_ms:
                    self.timer.setInterval(_want_ms)
        except Exception:
            pass
        # [🚀 极速视口过滤] 如果窗口不可见，拒绝执行昂贵的重绘逻辑
        if not self.isVisible(): 
            return

        # [🚀 极限性能] 版本脏检查：如果数据没变且没被强制置脏，直接跳过
        curr_ver = getattr(self.detector, 'data_version', 0)
        curr_ts = getattr(self.detector, 'last_data_ts', 0.0)
        
        # [FIX] 1. 窗口开启初期强制刷新 10 轮 (5秒)，确保冷启动数据灌入
        is_init_phase = False
        init_count = getattr(self, '_init_refresh_count', 0)
        if init_count < 10:
            self._init_refresh_count = init_count + 1
            is_init_phase = True
            
        # [FIX] 2. 增强刷新判定：只要 版本号变化 OR 时间戳变化 OR 手动置脏 OR 处于初始化期，就允许刷新
        is_data_changed = (curr_ver != getattr(self, '_last_rendered_version', -1)) or \
                         (abs(curr_ts - getattr(self, '_last_rendered_ts', 0.0)) > 0.1)
        
        if not is_init_phase and not getattr(self, '_dirty', False) and not is_data_changed:
            return

        # [🚀 动态寻踪] 若当前探测器丢失，尝试从父面板动态“夺取”最新引用
        if not getattr(self, 'detector', None):
            if self.parent() and hasattr(self.parent(), 'detector'):
                self.detector = self.parent().detector
                
        if not self.detector:
            self.status_lbl.setText("❌ 探测器连接丢失，等待主程序响应...")
            return

        # --- [⚡ 报警专用逻辑] 优先级最高，用于处理虚拟板块 ---
        if self.sector_name == "🔔 实时报警":
            # [FIX] 从 active_sectors 直接获取已注册成员，确保与看板数据绝对对齐
            sec_dict = self.detector.active_sectors.get(self.sector_name, {})
            followers = sec_dict.get('followers', [])
            members = [f['code'] for f in followers]
            if not members:
                # 兜底：尝试从 AlertManager 获取（仅作实盘回退）
                members = get_alert_manager().get_alerted_codes()
            
            if not members:
                self.status_lbl.setText("ℹ️ 当前会话暂无报警品种...")
                self.table.setRowCount(0)
                return
            members = set(members)
        else:
            # [🚀 暴力自愈逻辑] 若映射表缺失，全量扫描并强制回写（彻底解决同步孤岛）
            members = self.detector.sector_map.get(self.sector_name)
            if not members:
                new_members = set()
                target_name = self.sector_name.strip()
                with self.detector._lock:
                    for raw_code, ts in self.detector._tick_series.items():
                        # [🚀 格式规范化] 强制提取 6 位数字代码用于匹配与去重
                        code = _RE_NON_DIGIT.sub('', str(raw_code))
                        if len(code) < 6: code = code.zfill(6)
                        elif len(code) > 6: code = code[-6:]
                        
                        if not code or code == '000000': continue

                        # [🚀 多维字段匹配 + 复杂正则切分] 对齐主面板推导逻辑
                        cat_val = str(getattr(ts, 'category', '')) + " " + str(getattr(ts, 'block', ''))
                        if not cat_val or len(cat_val) < 2: continue
                        
                        cats = [c.strip() for c in _RE_CAT_SPLIT.split(cat_val) if c.strip()]
                        if target_name in cats: 
                            new_members.add(code)
                
                if new_members:
                    self.detector.sector_map[self.sector_name] = new_members
                    members = new_members
                else:
                    self.status_lbl.setText(f"❌ '{self.sector_name}' 成员库仍处于冷启动状态...")
                    return
            
            # [🚀 新增] 更新标题栏强度得分
            sec_score = self.detector.active_sectors.get(self.sector_name, {}).get('score', 0.0)
            self.title_lbl.setText(f"{self.sector_name} - 明细 ({sec_score:.1f})")

        render_start_t = time.time()
        
        # [🚀 极致性能] 非阻塞锁：后台正在进行重算时，UI 层拒绝等待直接返回
        if not self.detector._lock.acquire(blocking=False): return
            
        try:
            # [🚀 绝对去重防御] 即使底层数据存在 600000 与 600000.SH，此处也仅保留一个对象
            unique_members = {}
            if members:
                for raw_code in members:
                    # 彻底剔除非数字后缀
                    norm_code = _RE_NON_DIGIT.sub('', str(raw_code))
                    if len(norm_code) < 6: norm_code = norm_code.zfill(6)
                    elif len(norm_code) > 6: norm_code = norm_code[-6:]
                    
                    if not norm_code or norm_code in unique_members: continue
                    
                    # 尝试寻找最匹配的对象 (优先原键，次选标准键)
                    ts = self.detector._tick_series.get(raw_code) or self.detector._tick_series.get(norm_code)
                    if ts:
                        unique_members[norm_code] = ts
            
            # [NEW] 宏观过滤集成：板块明细也受主查询条件约束
            if self.parent() and getattr(self.parent(), '_is_macro_active', False):
                f_set = getattr(self.parent(), '_macro_filtered_codes_set', set())
                data_list = [ts for code, ts in unique_members.items() if code in f_set]
            else:
                data_list = list(unique_members.values())
        finally:
            self.detector._lock.release()
            
        if not data_list:
            # [🚀 极速提示] 即使无数据也不白屏，显示占位
            self.table.setRowCount(0)
            self.status_lbl.setText(f"⚠️ '{self.sector_name}' 当前暂无活跃成分股行情")
            # 注意：此处不更新 _last_rendered_version，让它在下一秒继续尝试“穿透”刷新
            return
            
        # [🚀 渲染闭环] 只有在成功获取数据并准备渲染时，才更新版本号与时间戳
        self._dirty = False
        self._last_rendered_version = curr_ver
        self._last_rendered_ts = curr_ts

        # --- [🔒 锁外计算] 排序与统计全部移到临界区外执行，降低 GIL 竞争 ---
        # [🚀 性能加速] 提到循环外，避免在排序 lambda 中重复查找
        tracker = None
        if self.detector and self.detector.realtime_service:
            tracker = getattr(self.detector.realtime_service, 'emotion_tracker', None)
        sbc_registry = getattr(tracker, '_sbc_signals_registry', {}) if tracker else {}
        alert_manager = get_alert_manager()
        
        # 智能级联寻址最精准的 df_all 缓存
        df_all = _get_df_all_cascading(self)
        
        # 预计算合成评分 (用于锁外高性能排序)
        score_cache = {ts.code: self._get_synthetic_score(ts) for ts in data_list}

        # [GlobalFavorites] 从单例读取重点关注个股，用于排序置顶
        try:
            from global_favorites import GlobalFavoriteManager
            _fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
        except Exception:
            _fav_stocks = set()

        # 级联排序准备：逆序依次对各个层级进行稳定排序
        data_to_sort = list(data_list)
        sort_levels = []
        
        # 最底层：临时后缀排序 (即 self._sort_col)
        is_suffix_desc = (self._sort_order == Qt.SortOrder.DescendingOrder)
        sort_levels.append((self._sort_col, is_suffix_desc))
        
        # 往上：L3, L2, L1
        if getattr(self, 'sort_level3_col', None) is not None:
            sort_levels.append((self.sort_level3_col, not self.sort_level3_asc))
        if getattr(self, 'sort_level2_col', None) is not None:
            sort_levels.append((self.sort_level2_col, not self.sort_level2_asc))
        if getattr(self, 'sort_level1_col', None) is not None:
            sort_levels.append((self.sort_level1_col, not self.sort_level1_asc))
            
        # 预计算所有排序列的值，消除排序循环中的锁竞争和复杂运算，并强行对齐类型以避免比较时的 TypeError
        sort_values_cache = {}
        import pandas as pd
        import numpy as np
        with self.detector._lock:
            for ts in data_to_sort:
                cp = getattr(ts, 'current_pct', 0.0)
                if cp is None or pd.isna(cp) or np.isnan(cp): cp = 0.0
                else: cp = float(cp)
                
                pd_val = getattr(ts, 'pct_diff', 0.0)
                if pd_val is None or pd.isna(pd_val) or np.isnan(pd_val): pd_val = 0.0
                else: pd_val = float(pd_val)
                
                # 预先计算 dff2（在锁内一次性计算）
                df_llow = None
                if df_all is not None and ts.code in df_all.index:
                    try:
                        if 'llow' in df_all.columns:
                            df_llow = df_all.loc[ts.code, 'llow']
                        elif 'low' in df_all.columns:
                            df_llow = df_all.loc[ts.code, 'low']
                        if hasattr(df_llow, 'iloc'):
                            df_llow = df_llow.iloc[0]
                        if df_llow is not None:
                            df_llow = float(df_llow)
                            if df_llow <= 0.001:
                                df_llow = None
                    except Exception:
                        df_llow = None
                        
                buy_f = ts.current_price
                llow_f = df_llow if df_llow is not None else ts.low_day
                if llow_f <= 0.001:
                    llow_f = ts.open_price
                if llow_f <= 0.001:
                    llow_f = ts.last_close
                
                dff2_val = 0.0
                if buy_f > 0.001 and llow_f > 0.001:
                    dff2_val = round((buy_f - llow_f) / llow_f * 100, 1)
                elif df_all is not None and ts.code in df_all.index and 'dff2' in df_all.columns:
                    try:
                        dff2_val = float(df_all.loc[ts.code, 'dff2'])
                    except Exception:
                        pass
                if dff2_val is None or pd.isna(dff2_val) or np.isnan(dff2_val):
                    dff2_val = 0.0
                else:
                    dff2_val = float(dff2_val)
                
                score_val = score_cache.get(ts.code, 0.0)
                if score_val is None or pd.isna(score_val) or np.isnan(score_val): score_val = 0.0
                else: score_val = float(score_val)
                
                sig_val = getattr(ts, 'signal_count', 0)
                if sig_val is None or pd.isna(sig_val) or np.isnan(sig_val): sig_val = 0.0
                else: sig_val = float(sig_val)

                sort_values_cache[ts.code] = {
                    'code': str(ts.code or ''),
                    'name': str(getattr(ts, 'name', '') or ts.code or ''),
                    'score': score_val,
                    'signal_count': sig_val,
                    'current_pct': cp,
                    'start_pct': cp - pd_val,
                    'pct_diff': pd_val,
                    'dff2': dff2_val
                }

        for col_idx, is_descending in sort_levels:
            self._perform_single_sort_level(data_to_sort, col_idx, is_descending, sort_values_cache)
            
        # 最顶层：重点关注/SBC/报警优先级置顶排序 (稳定排序)
        def prio_key(ts):
            has_alert = alert_manager.is_alerted(ts.code)
            has_sbc = ts.code in sbc_registry
            is_fav = ts.code in _fav_stocks
            return 3 if is_fav else (2 if has_sbc else (1 if has_alert else 0))
            
        data_to_sort.sort(key=prio_key, reverse=True)
        
        # 截取 RenderTopK 个元素
        DISPLAY_K = RENDER_TOP_K
        data_to_sort = data_to_sort[:DISPLAY_K]
        
        flattened = []
        seen_codes_render = set()
        for ts in data_to_sort:
            r_code = _RE_NON_DIGIT.sub('', str(ts.code))[-6:].zfill(6)
            if r_code in seen_codes_render: continue
            seen_codes_render.add(r_code)
            
            has_alert = alert_manager.is_alerted(ts.code)
            has_sbc = ts.code in sbc_registry
            is_fav = ts.code in _fav_stocks

            # [自适应节流] 理由提取
            reason = ""
            if self._show_reason:
                if has_sbc: reason = sbc_registry[ts.code].get('desc', '')
                if not reason: reason = getattr(ts, 'pattern_hint', "")

            # [🚀 名称兜底]
            ts_name = getattr(ts, 'name', '')
            if not ts_name or ts_name == ts.code or ts_name == '未知':
                ts_name = getattr(self.detector, '_code_index', {}).get(ts.code, ts_name)
                if (not ts_name or ts_name == ts.code or ts_name == '未知') and df_all is not None:
                    if ts.code in df_all.index:
                        ts_name = str(df_all.loc[ts.code, 'name'])

            # [DFF2 提取]
            dff2 = _safe_extract_dff2(df_all, ts.code, self.detector)

            flattened.append((
                ts.code, ts_name or '未知', score_cache.get(ts.code, 0), 
                getattr(ts, 'signal_count', 0) or 0,
                getattr(ts, 'current_pct', 0) or 0,
                (getattr(ts, 'current_pct', 0) or 0) - (getattr(ts, 'pct_diff', 0) or 0),
                getattr(ts, 'pct_diff', 0) or 0,
                dff2,
                reason,
                has_alert,
                is_fav,
            ))

        total = len(data_list)
        up = sum(1 for x in data_list if (getattr(x, 'current_pct', 0) or 0) > 0)
        down = sum(1 for x in data_list if (getattr(x, 'current_pct', 0) or 0) < 0)
        avg_pct = sum((getattr(x, 'current_pct', 0) or 0) for x in data_list) / total if total > 0 else 0
        
        stats_text = (
            f"📊 共 {total} 只{' (仅显Top%d)' % RENDER_TOP_K if total > RENDER_TOP_K else ''} | 涨跌: <span style='color:#FF4444;'>{up}</span>/<span style='color:#44CC44;'>{down}</span> | "
            f"🏁 均涨: <span style='color:{'#FF4444' if avg_pct >= 0 else '#44CC44'};'>{avg_pct:+.2f}%</span> | "
            f"📡 同步: {datetime.datetime.now().strftime('%H:%M:%S')}"
        )
        self.status_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.status_lbl.setText(stats_text)

        self._render_table(flattened)

    def _render_table(self, data):
        if self.table.rowCount() != len(data):
            self.table.setRowCount(len(data))
        for i, row in enumerate(data):
            code, name, score, sig, pct, start_pct, dff, dff2, reason, is_alerted, is_fav = row
            
            # [⚡ 报警核验]
            # is_alerted = get_alert_manager().is_alerted(code) # 已在 refresh_data 预计算
            bg_c = QColor("#4B0082") if is_alerted else None
            txt_c = QColor("#FFFFFF") if is_alerted else None
            # 名称装饰：重点个股 ⭐ 优先于报警 🔔
            if is_fav:
                d_name = f"⭐ {name}"
                if not is_alerted:
                    bg_c = QColor("#1A2A1A")  # 深绿底色区分重点关注
                    txt_c = QColor("#00FF88")
            elif is_alerted:
                d_name = f"🔔{name}"
            else:
                d_name = name

            self._update_dialog_cell(i, 0, code, color=txt_c, bg_color=bg_c)
            self._update_dialog_cell(i, 1, d_name, color=txt_c, bg_color=bg_c)
            self._update_dialog_cell(i, 2, score, color=QColor("#FFD700") if not is_alerted else txt_c, bg_color=bg_c, fmt="{:.1f}")
            self._update_dialog_cell(i, 3, sig, color=QColor("#00FFCC") if not is_alerted else txt_c, align=Qt.AlignmentFlag.AlignCenter, bg_color=bg_c, fmt="{}")
            
            c_pct = QColor("#FF4444") if pct > 0.001 else (QColor("#44CC44") if pct < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_pct = txt_c
            self._update_dialog_cell(i, 4, pct, color=c_pct, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")
            
            c_start = QColor("#FF4444") if start_pct > 0.001 else (QColor("#44CC44") if start_pct < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_start = txt_c
            self._update_dialog_cell(i, 5, start_pct, color=c_start, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")
            
            c_dff = QColor("#FF4444") if dff > 0.001 else (QColor("#44CC44") if dff < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_dff = txt_c
            self._update_dialog_cell(i, 6, dff, color=c_dff, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")

            # 7. DFF2
            c_dff2 = QColor("#FF4444") if dff2 > 0.001 else (QColor("#44CC44") if dff2 < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_dff2 = txt_c
            self._update_dialog_cell(i, 7, dff2, color=c_dff2, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")

            # [自适应渲染] 只有在列可见时才更新单元格内容
            if self._show_reason:
                c_reason = QColor("#00FFCC") if ("🚀" in reason or "🔥" in reason) else QColor("#AAAAAA")
                if is_alerted: c_reason = txt_c
                self._update_dialog_cell(i, 8, reason, c_reason, bg_color=bg_c)

    def _update_dialog_cell(self, row, col, val, color=None, align=None, bg_color=None, fmt=None):
        it = self.table.item(row, col)
        
        # [🚀 极限性能] 数值脏检查：只有当原始数值变动时，才允许进入昂贵的 f-string 格式化
        # [FIX] 增加对有效文本内容的检查：如果当前 item 为空或者文本只有 code (冷启动态)，强制执行更新
        if it and it.text() and it.text() != str(val) and it.data(Qt.ItemDataRole.UserRole) == val:
            # 数值没变，但颜色或背景可能随报警状态变动
            if color and it.foreground().color() != color:
                it.setForeground(color)
            if bg_color:
                if it.background().color() != bg_color:
                    it.setBackground(bg_color)
            elif it.background().color().alpha() != 0:
                it.setBackground(QColor(0,0,0,0))
            return

        text = fmt.format(val) if (fmt and val is not None) else str(val if val is not None else "")
        if not it:
            from tk_gui_modules.qt_table_utils import NumericTableWidgetItem
            it = NumericTableWidgetItem(text)
            it.setData(Qt.ItemDataRole.UserRole, val)
            if color: it.setForeground(color)
            if bg_color: it.setBackground(bg_color)
            if align: it.setTextAlignment(align)
            self.table.setItem(row, col, it)
        else:
            it.setData(Qt.ItemDataRole.UserRole, val)
            it.setText(text)
            if color: it.setForeground(color)
            if bg_color: it.setBackground(bg_color)
            elif it.background().color().alpha() != 0:
                it.setBackground(QColor(0,0,0,0))

    def _release_boot_lock(self):
        self._boot_lock = False
        logger.debug("🔓 [Detail] 初始化保护已解除，开始监听用户列宽调整")

    def _save_header_state(self):
        """保存明细表各列宽度 (内存优先)"""
        # 如果处于启动保护期，不保存 (防止覆盖已恢复的值)
        if hasattr(self, '_boot_lock') and self._boot_lock:
            return 
        # 如果主面板正在关闭，避免重复写入磁盘引起卡顿
        if getattr(self, '_is_main_closing', False):
            return
            
        try:
            widths = [self.table.columnWidth(i) for i in range(self.table.columnCount())]
            # 过滤掉全为 0 的异常状态（通常发生在窗口关闭瞬间）
            if sum(widths) < 100: return
            
            # [🚀 增强] 将窗口位置也存入内存快照
            geom = self.saveGeometry().toHex().data().decode()
            _save_racing_config({
                "detail_column_widths": widths,
                "detail_geometry": geom
            })
            logger.debug(f"💾 [Detail] 已保存内存状态与列宽快照")
        except: pass

    def _restore_header_state(self):
        """恢复明细表各列宽度 (内存优先)"""
        try:
            conf = _get_racing_config()
            # 优先还原几何位置
            if "detail_geometry" in conf:
                self.restoreGeometry(QByteArray.fromHex(conf["detail_geometry"].encode()))
                
            widths = conf.get("detail_column_widths")
            if widths and len(widths) == self.table.columnCount():
                self.table.horizontalHeader().blockSignals(True)
                for i, w in enumerate(widths):
                    if w > 10: self.table.setColumnWidth(i, w)
                self.table.horizontalHeader().blockSignals(False)
                logger.debug(f"✅ [Detail] 成功还原 {self.sector_name} 内存状态")
        except: pass

    def _on_context_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item: return
        row = item.row()
        code = self.table.item(row, 0).text()
        name = self.table.item(row, 1).text()
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #005BB7; }")
        
        # [NEW] 重点关注个股切换支持
        clean_code = code.replace("⭐ ", "").replace("⚡", "").replace("🔔", "").strip()
        from global_favorites import GlobalFavoriteManager
        fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
        if clean_code in fav_stocks:
            act_fav = menu.addAction("❌ 取消重点个股")
        else:
            act_fav = menu.addAction("⭐ 设为重点个股")
        act_fav.triggered.connect(lambda: self._toggle_favorite_stock(clean_code))
        
        menu.addSeparator()
        
        act_viz = menu.addAction(f"📊 联动可视化 ({name})")
        act_viz.triggered.connect(lambda: self.linkage_cb(code, name, source="sector_dialog_context"))
        
        menu.addSeparator()
        
        # [NEW] 形态详情开关
        act_toggle_reason = menu.addAction(f"{'👁️ 隐藏' if self._show_reason else '👁️ 显示'} 形态详情")
        act_toggle_reason.triggered.connect(self._toggle_reason_column)

        menu.addSeparator()
        
        # 穿透到主面板执行
        act_sector = menu.addAction(f"🚀 关联最强板块详情")
        if self.parent() and hasattr(self.parent(), '_show_strongest_sector'):
            act_sector.triggered.connect(lambda: self.parent()._show_strongest_sector(code))

        menu.addSeparator()
        
        selected_rows = set([it.row() for it in self.table.selectedItems()])
        title_dna = f"🚀 执行 DNA 审计 ({len(selected_rows)}只...)" if len(selected_rows) > 1 else f"🚀 执行 DNA 审计 ({name})"
        act_dna = menu.addAction(title_dna)
        act_dna.triggered.connect(self._run_dna_audit_top20)

        # 🚀 [NEW] tk_dispatch_queue 语音预警与推送逻辑 (避开 GIL)
        main_app = None
        p = self.parent()
        while p:
            if hasattr(p, 'main_app') and p.main_app:
                main_app = p.main_app
                break
            p = p.parent()
        
        if main_app and hasattr(main_app, 'tk_dispatch_queue'):
            menu.addSeparator()
            clean_name = name.replace("🔔", "").strip()
            menu.addAction("🔔 加入语音预警", lambda c=code, n=clean_name: main_app.tk_dispatch_queue.put(
                lambda: main_app.add_voice_monitor_dialog(c, n) if hasattr(main_app, 'add_voice_monitor_dialog') else None
            ))
            menu.addAction("🚀 发送到关联软件", lambda c=code: main_app.tk_dispatch_queue.put(
                lambda: main_app.original_push_logic(c) if hasattr(main_app, 'original_push_logic') else None
            ))

        menu.addSeparator()
        
        # [🚀 全局重置] 用户明确要求：重置活跃是全局重置，不是针对单个
        act_reset = menu.addAction("🔄 重置全局活跃")
        act_reset.triggered.connect(self._reset_stock_active)

        menu.addSeparator()
        act_copy = menu.addAction("📋 复制代码")
        act_copy.triggered.connect(lambda: QApplication.clipboard().setText(code))
        
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _toggle_reason_column(self):
        """切换理由列的可见性 - 实时同步至全局"""
        new_val = not self._show_reason
        if hasattr(self.parent(), '_set_global_show_reason'):
            self.parent()._set_global_show_reason(new_val)
        else:
            self.apply_show_reason_manual(new_val)

    def apply_show_reason_manual(self, val):
        """供主面板调用的手动状态同步"""
        self._show_reason = val
        self.table.setColumnHidden(8, not val)
        if val:
            self.table.setColumnWidth(8, 180)
            
        # 同步更新 UI 按钮状态
        if hasattr(self, 'btn_toggle_reason'):
            self.btn_toggle_reason.blockSignals(True)
            self.btn_toggle_reason.setChecked(val)
            self.btn_toggle_reason.setText("理由: 开" if val else "理由: 关")
            self.btn_toggle_reason.blockSignals(False)
            
        # 通知主面板保存状态
        if hasattr(self.parent(), '_save_ui_state'):
            self.parent()._save_ui_state()

        # 即时通知主面板保存状态
        if hasattr(self.parent(), '_save_ui_state'):
            self.parent()._save_ui_state()
        elif self.parent() and hasattr(self.parent().parent(), '_save_ui_state'):
            self.parent().parent()._save_ui_state()

    def _reset_stock_active(self, selected_rows=None):
        """手动全量重置活跃计数 - 修改为全局重置以响应用户需求"""
        if hasattr(self, 'detector') and self.detector:
            # [🚀 深度重置] 调用 Detector 的全局重置逻辑
            self.detector.reset_observation_anchors()
            
            # [🚀 深度重置] 同时也清空报警历史，防止列表无限堆积 (响应用户 "越来越多了" 的痛点)
            # get_alert_manager().clear_alert_history()
            
            self.detector.data_version += 1
            logger.info("🔄 [Detail] 用户通过详情窗触发了全局个股活跃计数与报警历史重置")
            
            self.refresh_data()
            # 尝试通过父对象触发主界面刷新
            if hasattr(self.parent(), 'update_visuals'):
                self.parent().update_visuals()
            elif self.parent() and hasattr(self.parent().parent(), 'update_visuals'):
                self.parent().parent().update_visuals()

    def _on_header_clicked(self, logical_index):
        # 1. 检查当前是否点击了多级排序列之一 (L1-L3)
        is_multi_clicked = False
        if logical_index == getattr(self, "sort_level1_col", None):
            self.sort_level1_asc = not self.sort_level1_asc
            is_multi_clicked = True
        elif logical_index == getattr(self, "sort_level2_col", None):
            self.sort_level2_asc = not self.sort_level2_asc
            is_multi_clicked = True
        elif logical_index == getattr(self, "sort_level3_col", None):
            self.sort_level3_asc = not self.sort_level3_asc
            is_multi_clicked = True
            
        if is_multi_clicked:
            self._update_header_labels()
            self._save_racing_detail_sort_states()
            self.table.scrollToTop()
            self._dirty = True
            self.refresh_data()
            return
            
        # 2. 如果当前有 L1 主排序，点击全新列时，设为临时从/次排序后缀
        if getattr(self, "sort_level1_col", None) is not None:
            if self._sort_col == logical_index:
                self._sort_order = Qt.SortOrder.AscendingOrder if self._sort_order == Qt.SortOrder.DescendingOrder else Qt.SortOrder.DescendingOrder
            else:
                self._sort_col = logical_index
                self._sort_order = Qt.SortOrder.DescendingOrder
        else:
            # 一键自动解除所有多级排序，切回单列排序
            self.sort_level1_col = None
            self.sort_level2_col = None
            self.sort_level3_col = None
            self._sort_col = logical_index
            self._sort_order = Qt.SortOrder.AscendingOrder if self._sort_order == Qt.SortOrder.DescendingOrder else Qt.SortOrder.DescendingOrder
            
        self._update_header_labels()
        self._save_racing_detail_sort_states()
        self.table.scrollToTop()
        self._dirty = True
        self.refresh_data()

    def _on_header_context_menu(self, pos):
        header = self.table.horizontalHeader()
        logical_index = header.logicalIndexAt(pos)
        if logical_index < 0: return
        
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #1A1A1E; color: #FFF; border: 1px solid #333; }
            QMenu::item:selected { background-color: #004488; }
        """)
        
        action_l1 = menu.addAction("设为 🔴[主]排序")
        action_l2 = menu.addAction("设为 🟡[从]排序")
        action_l3 = menu.addAction("设为 🟢[次]排序")
        
        menu.addSeparator()
        action_clear_col = menu.addAction("取消当前列多级排序")
        action_clear_all = menu.addAction("清除全部多级排序")
        
        global_pos = header.mapToGlobal(pos)
        selected_action = menu.exec(global_pos)
        
        if not selected_action: return
        
        if selected_action == action_l1:
            self.sort_level1_col = logical_index
            self.sort_level1_asc = True
        elif selected_action == action_l2:
            self.sort_level2_col = logical_index
            self.sort_level2_asc = True
        elif selected_action == action_l3:
            self.sort_level3_col = logical_index
            self.sort_level3_asc = True
        elif selected_action == action_clear_col:
            if self.sort_level1_col == logical_index: self.sort_level1_col = None
            if self.sort_level2_col == logical_index: self.sort_level2_col = None
            if self.sort_level3_col == logical_index: self.sort_level3_col = None
        elif selected_action == action_clear_all:
            self.sort_level1_col = None
            self.sort_level2_col = None
            self.sort_level3_col = None
            self._sort_col = 2
            self._sort_order = Qt.SortOrder.DescendingOrder
            
        self._update_header_labels()
        self._save_racing_detail_sort_states()
        self.table.scrollToTop()
        self._dirty = True
        self.refresh_data()

    def _apply_saved_racing_detail_sort(self):
        """从 window_config.json 加载共用的赛马详情窗口多级排序配置"""
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            if os.path.exists(WINDOW_CONFIG_FILE):
                with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                persistence = config.get('ui_persistence', {}).get('bidding_racing_detail_sort', {})
                if persistence:
                    self.sort_level1_col = persistence.get('sort_level1_col', None)
                    self.sort_level1_asc = persistence.get('sort_level1_asc', True)
                    self.sort_level2_col = persistence.get('sort_level2_col', None)
                    self.sort_level2_asc = persistence.get('sort_level2_asc', True)
                    self.sort_level3_col = persistence.get('sort_level3_col', None)
                    self.sort_level3_asc = persistence.get('sort_level3_asc', True)
                    self._sort_col = persistence.get('sortby_col', 2)
                    self._sort_order = Qt.SortOrder.DescendingOrder if not persistence.get('sortby_col_ascend', False) else Qt.SortOrder.AscendingOrder
                    return
        except Exception as e:
            logger.warning(f"加载赛马详情窗口多级排序状态失败: {e}")
        
        self.sort_level1_col = None
        self.sort_level1_asc = True
        self.sort_level2_col = None
        self.sort_level2_asc = True
        self.sort_level3_col = None
        self.sort_level3_asc = True
        self._sort_col = 2
        self._sort_order = Qt.SortOrder.DescendingOrder

    def _save_racing_detail_sort_states(self):
        """保存赛马详情窗口的多级排序，并广播同步到所有其他打开的详情窗口"""
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            config = {}
            if os.path.exists(WINDOW_CONFIG_FILE):
                try:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                except:
                    pass
            
            if 'ui_persistence' not in config:
                config['ui_persistence'] = {}
                
            detail_sort = {
                'sortby_col': self._sort_col,
                'sortby_col_ascend': (self._sort_order == Qt.SortOrder.AscendingOrder),
                'sort_level1_col': self.sort_level1_col,
                'sort_level1_asc': self.sort_level1_asc,
                'sort_level2_col': self.sort_level2_col,
                'sort_level2_asc': self.sort_level2_asc,
                'sort_level3_col': self.sort_level3_col,
                'sort_level3_asc': self.sort_level3_asc,
            }
            config['ui_persistence']['bidding_racing_detail_sort'] = detail_sort
            
            with open(WINDOW_CONFIG_FILE, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=4, ensure_ascii=False)
            
            # 广播同步给所有其他打开的赛马详情窗口
            for dialog in _active_racing_detail_dialogs:
                if dialog != self:
                    dialog.sort_level1_col = self.sort_level1_col
                    dialog.sort_level1_asc = self.sort_level1_asc
                    dialog.sort_level2_col = self.sort_level2_col
                    dialog.sort_level2_asc = self.sort_level2_asc
                    dialog.sort_level3_col = self.sort_level3_col
                    dialog.sort_level3_asc = self.sort_level3_asc
                    dialog._sort_col = self._sort_col
                    dialog._sort_order = self._sort_order
                    dialog._update_header_labels()
                    dialog._dirty = True
                    dialog.refresh_data()
        except Exception as e:
            logger.error(f"Error saving racing detail sort states: {e}")

    def _update_header_labels(self):
        """更新表头上的🔴[主]、🟡[从]、🟢[次]等排序修饰文字"""
        base_headers = ["代码", "名称", "结构分", "信号数", "当前涨幅", "起点涨幅", "切片涨幅", "dff2"]
        bound_cols = set()
        if self.sort_level1_col is not None:
            bound_cols.add(self.sort_level1_col)
        if self.sort_level2_col is not None:
            bound_cols.add(self.sort_level2_col)
        if self.sort_level3_col is not None:
            bound_cols.add(self.sort_level3_col)
            
        for col_idx in range(self.table.columnCount()):
            item = self.table.horizontalHeaderItem(col_idx)
            if not item: continue
            
            text = base_headers[col_idx] if col_idx < len(base_headers) else item.text()
            for prefix in ["🔴[主] ", "🟡[从] ", "🟢[次] ", "↓ ", "↑ "]:
                text = text.replace(prefix, "")
            
            prefix = ""
            asc = True
            is_sorted = False
            
            if self.sort_level1_col == col_idx:
                prefix = "🔴[主] "
                asc = self.sort_level1_asc
                is_sorted = True
            elif self.sort_level2_col == col_idx:
                prefix = "🟡[从] "
                asc = self.sort_level2_asc
                is_sorted = True
            elif self.sort_level3_col == col_idx:
                prefix = "🟢[次] "
                asc = self.sort_level3_asc
                is_sorted = True
                
            if self.sort_level1_col is not None and col_idx not in bound_cols:
                if self._sort_col == col_idx:
                    bound_cnt = len(bound_cols)
                    if bound_cnt == 1:
                        prefix = "🟡[从] "
                    elif bound_cnt >= 2:
                        prefix = "🟢[次] "
                    asc = (self._sort_order == Qt.SortOrder.AscendingOrder)
                    is_sorted = True
            elif self.sort_level1_col is None:
                if self._sort_col == col_idx:
                    asc = (self._sort_order == Qt.SortOrder.AscendingOrder)
                    is_sorted = True
                    
            if is_sorted:
                arrow = "↑ " if asc else "↓ "
                item.setText(f"{arrow}{prefix}{text}")
            else:
                item.setText(text)

    def _get_col_value_for_sort(self, ts, col_idx):
        col_attr_map = {0:'code', 1:'name', 2:'score', 3:'signal_count', 4:'current_pct', 5:'start_pct', 6:'pct_diff', 7:'dff2'}
        attr = col_attr_map.get(col_idx, 'score')
        
        df_all = _get_df_all_cascading(self)
        cp = getattr(ts, 'current_pct', 0) or 0
        pd = getattr(ts, 'pct_diff', 0) or 0
        
        if attr == 'start_pct': val = cp - pd
        elif attr == 'pct_diff': val = pd
        elif attr == 'score': val = self._get_synthetic_score(ts)
        elif attr == 'dff2': val = _safe_extract_dff2(df_all, ts.code, self.detector)
        else: val = getattr(ts, attr, 0) or 0
        return val

    def _perform_single_sort_level(self, items, col_idx, is_descending, sort_values_cache):
        col_attr_map = {0:'code', 1:'name', 2:'score', 3:'signal_count', 4:'current_pct', 5:'start_pct', 6:'pct_diff', 7:'dff2'}
        attr = col_attr_map.get(col_idx, 'score')
        is_num = (attr not in ('code', 'name'))
        
        def sort_key(ts):
            val = sort_values_cache.get(ts.code, {}).get(attr, None)
            if val is None:
                if is_num:
                    return -999999.0 if is_descending else 999999.0
                else:
                    return ""
            return val
            
        try:
            items.sort(key=sort_key, reverse=is_descending)
        except TypeError:
            # 最后的防崩溃兜底，但在规整类型后基本不会触发
            items.sort(key=lambda ts: str(sort_key(ts)), reverse=is_descending)


    def closeEvent(self, event):
        # [NEW] 注销全局活动详情窗口列表
        if self in _active_racing_detail_dialogs:
            _active_racing_detail_dialogs.remove(self)
            
        if hasattr(self, 'timer') and self.timer:
            try:
                self.timer.stop()
                self.timer.deleteLater()
                self.timer = None
            except: pass
        
        # Stop favorites poll timer
        if hasattr(self, '_favorites_poll_timer') and self._favorites_poll_timer:
            self._favorites_poll_timer.stop()

        # [统一管理] 不再独立存档，由主面板 closeEvent 统一调用状态导出
        self._save_header_state()
        # self.save_window_position_qt_visual(self, "SectorDetail_Unified")
        super().closeEvent(event)

    def _toggle_favorite_stock(self, code: str):
        """切换个股重点关注状态"""
        from ats.ui.favorite_actions import submit_favorite_action
        def _report(_owner, result, error):
            if error is not None:
                logger.warning("Favorite toggle failed for %s: %s", code, error)
                return
            action = result.get("status")
            logger.info(f"{'⭐ 设为' if action == 'added' else '❌ 取消'}重点个股: {code}")
            if hasattr(_owner, "_on_favorites_changed"):
                _owner._on_favorites_changed()
        submit_favorite_action(self, "toggle_favorite_stock_result", code, on_complete=_report)

    def _on_favorites_changed(self):
        """GlobalFavoriteManager 回调，刷新列表"""
        self._dirty = True
        QTimer.singleShot(0, self.refresh_data)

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

    def _run_dna_audit_top20(self):
        """🚀 [DNA-BATCH] 极限审计：选取最高20只 (包含选定项)，或者按多选触发"""
        row_count = self.table.rowCount()
        if row_count == 0:
            return
            
        selected_items = self.table.selectedItems()
        selected_rows = sorted(list(set([item.row() for item in selected_items])))
        
        if len(selected_rows) > 1:
            target_rows = selected_rows[:50]
        elif len(selected_rows) == 1:
            start_idx = selected_rows[0]
            target_rows = range(start_idx, min(start_idx + 20, row_count))
        else:
            target_rows = range(min(20, row_count))
            
        code_to_name = {}
        for row in target_rows:
            if row >= row_count: break
            c_item = self.table.item(row, 0)
            n_item = self.table.item(row, 1)
            if c_item:
                c = str(c_item.text()).strip()
                c = _RE_NON_DIGIT.sub('', c)
                if len(c) < 6 and c.isdigit(): c = c.zfill(6)
                
                n = str(n_item.text()).strip() if n_item else ""
                if n.startswith("🔔"): n = n.replace("🔔", "")
                
                if c and c != "N/A" and len(c) == 6:
                    code_to_name[c] = n
                    
        if code_to_name:
            # [🚀 方案 1] 保存 process 引用 (存入主面板)
            if self.parent() and hasattr(self.parent(), 'audit_process'):
                 self.parent().audit_process = dispatch_dna_audit(code_to_name, parent_widget=self)
            else:
                 dispatch_dna_audit(code_to_name, parent_widget=self)

class CategoryDetailDialog(QDialog, WindowMixin):
    """饼图分类成分股详情弹窗 - 结构与板块详情一致"""
    def __init__(self, category_name, detector, linkage_cb, parent=None):
        super().__init__(None) # [🚀 独立窗口解耦] 传入 None，在 Windows 任务栏 and OS 窗口管理中完全解耦父子拥有关系，实现单独操作
        self._py_parent = parent
        self.detector = detector
        self.linkage_cb = linkage_cb
        self.category_name = category_name
        
        self.setWindowTitle(f"🔭 赛马详情: {category_name}")
        # [✨ 面板高度调整] 默认显示前30左右的高度
        self.resize(800, 800)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.setStyleSheet("background-color: #000; color: #EEE;")

        # 记忆位置
        self.load_window_position_qt(self, f"CategoryDetail_{category_name}")
        
        self.setUpdatesEnabled(False)
        self._sort_col = 2 # 默认排序: 结构分
        self._sort_order = Qt.SortOrder.DescendingOrder
        
        # [NEW] 注册到全局活动详情窗口列表
        if self not in _active_racing_detail_dialogs:
            _active_racing_detail_dialogs.append(self)
            
        # [NEW] 加载赛马详情共用多级排序状态
        self._apply_saved_racing_detail_sort()
        
        self._boot_lock = True
        self._is_height_doubled = False
        self._show_reason = False
        
        # [🚀 极限性能] 状态追踪
        self._last_rendered_version = -1
        self._last_rendered_ts = 0.0
        self._dirty = False
        self._init_refresh_count = 0 # [NEW] 初始强制刷新计数器
        
        self._init_ui()
        QTimer.singleShot(150, self._restore_header_state)
        QTimer.singleShot(1000, self._release_boot_lock)
        
        self.timer = QTimer(self)
        try:
            self.timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.timer.timeout.connect(self.refresh_data)
        self.timer.start(500) 
        self.refresh_data()
        self._update_header_labels()
        self.setUpdatesEnabled(True)
        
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
        self._favorites_poll_timer.start()

    def parent(self):
        """重写 parent 方法，为 Python 层业务逻辑保留对主窗口 of 引用"""
        return getattr(self, "_py_parent", None)

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        
        # [🚀 标题栏交互增强] 创建可交互标题区域
        self.header_frame = QFrame()
        self.header_frame.setObjectName("header_frame")
        self.header_frame.mouseDoubleClickEvent = lambda e: self._on_header_double_click(e)
        header_layout = QHBoxLayout(self.header_frame)
        header_layout.setContentsMargins(4, 2, 4, 2)
        header_layout.setSpacing(10)
        
        title_lbl = QLabel(f"🔥 {self.category_name} - 个股明细")
        title_lbl.setStyleSheet("font-size: 16px; font-weight: bold; color: #00FFCC;")
        header_layout.addWidget(title_lbl)
        
        self.btn_toggle_reason = QPushButton("理由: 关")
        self.btn_toggle_reason.setCheckable(True)
        self.btn_toggle_reason.setChecked(self._show_reason)
        self.btn_toggle_reason.setText("理由: 开" if self._show_reason else "理由: 关")
        self.btn_toggle_reason.setStyleSheet("""
            QPushButton { background-color: #222; color: #AAA; border: 1px solid #444; padding: 4px 10px; border-radius: 4px; font-size: 11px; }
            QPushButton:checked { background-color: #005BB7; color: white; border: 1px solid #00FFCC; }
            QPushButton:hover { border: 1px solid white; }
        """)
        self.btn_toggle_reason.clicked.connect(self._toggle_reason_column)
        header_layout.addWidget(self.btn_toggle_reason)

        self.btn_dna = QPushButton("🚀 DNA审计")
        self.btn_dna.setStyleSheet("background-color: #333; color: white; border: 1px solid #555; padding: 4px 8px; border-radius: 4px;")
        self.btn_dna.clicked.connect(self._run_dna_audit_top20)
        header_layout.addWidget(self.btn_dna)
        
        layout.addWidget(self.header_frame)
        
        self.table = EnhancedTableWidget(0, 9)
        self.table.setSortingEnabled(False) # [🚀 性能优化] 禁用 Qt 内部排序
        self.table.setHorizontalHeaderLabels(["代码", "名称", "结构分", "活跃", "涨幅", "起点", "DFF", "DFF2", "形态详情"])
        if self.table.horizontalHeaderItem(6):
            self.table.horizontalHeaderItem(6).setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if self.table.horizontalHeaderItem(7):
            self.table.horizontalHeaderItem(7).setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        
        # [NEW] 形态详情列默认隐藏
        self.table.setColumnHidden(8, not self._show_reason)
        if self._show_reason:
            self.table.setColumnWidth(8, 180)
        self.table.setAlternatingRowColors(True)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #000; alternate-background-color: #111; color: #FFF; gridline-color: #222; outline: none; }
            QHeaderView::section { background-color: #222; color: #BBB; padding: 4px; border: 1px solid #333; }
        """ + GLOBAL_SCROLLBAR_STYLE)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setDefaultSectionSize(90)
        
        self.table.code_clicked.connect(lambda c, n: self.linkage_cb(c, n, source="category_dialog_link"))
        self.table.code_double_clicked.connect(lambda c, n: self.linkage_cb(c, n, source="category_dialog_double"))
        
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        self.table.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.horizontalHeader().customContextMenuRequested.connect(self._on_header_context_menu)
        # [统一管理] 停用实时列宽保存
        # self.table.horizontalHeader().sectionResized.connect(self._save_header_state)
        
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        # [🚀 直出一层] 禁用基类默认菜单干扰
        self.table._enable_default_menu = False
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        
        layout.addWidget(self.table)
        

        
        # [🚀 新增] 底部统计信息栏
        self.status_lbl = QLabel("统计: --")
        self.status_lbl.setStyleSheet("color: #AAA; font-size: 11px; padding: 2px; background-color: #111; border-top: 1px solid #333;")
        layout.addWidget(self.status_lbl)

    def _on_header_double_click(self, event):
        """[🚀 交互增强] 双击标题栏高度翻倍/恢复"""
        if not self._is_height_doubled:
            self._original_height_snap = self.height()
            screen_h = QApplication.primaryScreen().availableGeometry().height()
            target_h = min(self._original_height_snap * 2, screen_h - 100)
            self.resize(self.width(), target_h)
            self._is_height_doubled = True
            logger.debug(f"📐 [Detail] {self.category_name} 高度已翻倍至 {target_h}")
        else:
            h = getattr(self, '_original_height_snap', 800)
            self.resize(self.width(), h)
            self._is_height_doubled = False
            logger.debug(f"📐 [Detail] {self.category_name} 高度已恢复至 {h}")

    def _get_synthetic_score(self, ts):
        try:
            main_score = ts.score
            if main_score < 0.01:
                activity_score = (getattr(ts, 'signal_count', 0) * 1.5) + (abs(ts.current_pct) * 0.2)
                return max(activity_score, getattr(ts, 'momentum_score', 0) * 0.05)
            return main_score
        except AttributeError:
            return 0.0

    def refresh_data(self):
        try:
            if hasattr(self, 'timer') and self.timer is not None:
                from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                _want_ms = int(_pmb_ms(500, 5000, 180000))
                if self.timer.interval() != _want_ms:
                    self.timer.setInterval(_want_ms)
        except Exception:
            pass
        # [🚀 极速视口过滤] 只有在可见状态下才参与绘制，防止多窗口堆叠导致的 CPU 溢出
        if not self.isVisible(): 
            return

        # [🚀 极限性能] 版本脏检查
        curr_ver = getattr(self.detector, 'data_version', 0)
        curr_ts = getattr(self.detector, 'last_data_ts', 0.0)
        
        # [FIX] 1. 初始强制刷新 10 轮
        is_init_phase = False
        init_count = getattr(self, '_init_refresh_count', 0)
        if init_count < 10:
            self._init_refresh_count = init_count + 1
            is_init_phase = True
            
        is_data_changed = (curr_ver != getattr(self, '_last_rendered_version', -1)) or \
                         (abs(curr_ts - getattr(self, '_last_rendered_ts', 0.0)) > 0.1)

        if not is_init_phase and not getattr(self, '_dirty', False) and not is_data_changed:
            return

        if not hasattr(self, 'detector') or not self.detector: return
        
        if not self.detector._lock.acquire(blocking=False): return
        try:
            # [🚀 性能优化] 提到循环外，大幅降低 5000+ 品种扫描时的开销
            tracker = None
            if self.detector.realtime_service:
                tracker = getattr(self.detector.realtime_service, 'emotion_tracker', None)
            reg = getattr(tracker, '_sbc_signals_registry', {}) if tracker else {}
            alert_manager = get_alert_manager()

            target_role = self.category_name
            is_alert_cat = (target_role == "🔔 实时报警")

            data_list = []
            seen_codes = set()
            for ts in self.detector._tick_series.values():
                if not ts: continue
                
                # [🚀 唯一性校验] 强制规范化 code 键，防止由于 600000 与 600000.SH 同时存在导致的 UI 冗余
                raw_code = getattr(ts, 'code', '')
                norm_code = _RE_NON_DIGIT.sub('', str(raw_code))
                if len(norm_code) < 6: norm_code = norm_code.zfill(6)
                elif len(norm_code) > 6: norm_code = norm_code[-6:]
                
                if not norm_code or norm_code in seen_codes: continue
                seen_codes.add(norm_code)
                
                is_alerted = False
                # 只有在报警分类或需要显示详情时，才执行昂贵的报警校验
                if is_alert_cat or self._show_reason:
                    is_alerted = alert_manager.is_alerted(norm_code) or norm_code in reg

                if is_alert_cat:
                    if is_alerted:
                        # [NEW] 宏观过滤集成：报警分类也受主查询条件约束
                        if self.parent() and getattr(self.parent(), '_is_macro_active', False):
                            f_set = getattr(self.parent(), '_macro_filtered_codes_set', set())
                            if norm_code not in f_set:
                                continue
                        data_list.append(ts)
                else:
                    if get_racing_role(ts) == target_role:
                        # [NEW] 宏观过滤集成：个股明细也受主查询条件约束
                        if self.parent() and getattr(self.parent(), '_is_macro_active', False):
                            f_set = getattr(self.parent(), '_macro_filtered_codes_set', set())
                            if norm_code not in f_set:
                                continue
                        data_list.append(ts)
        finally:
            self.detector._lock.release()
            
        if not data_list:
            if self.table.rowCount() > 0: self.table.setRowCount(0)
            return

        # [🚀 渲染闭环] 只有在成功获取数据并准备渲染时，才更新版本号
        self._dirty = False
        self._last_rendered_version = curr_ver
        self._last_rendered_ts = curr_ts

        # [🚀 锁外计算] 预提取所有排序所需属性
        # 智能级联寻址最精准的 df_all 缓存 (锁外一键预提取，彻底规避循环内部重复 lookup 与 getattr 损耗)
        df_all = _get_df_all_cascading(self)
        
        alert_manager = get_alert_manager()
        score_cache = {ts.code: self._get_synthetic_score(ts) for ts in data_list}
        
        # [GlobalFavorites] 从单例读取重点关注个股，用于排序置顶
        try:
            from global_favorites import GlobalFavoriteManager
            _fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
        except Exception:
            _fav_stocks = set()

        # 级联排序准备：逆序依次对各个层级进行稳定排序
        data_to_sort = list(data_list)
        sort_levels = []
        
        # 最底层：临时后缀排序 (即 self._sort_col)
        is_suffix_desc = (self._sort_order == Qt.SortOrder.DescendingOrder)
        sort_levels.append((self._sort_col, is_suffix_desc))
        
        # 往上：L3, L2, L1
        if getattr(self, 'sort_level3_col', None) is not None:
            sort_levels.append((self.sort_level3_col, not self.sort_level3_asc))
        if getattr(self, 'sort_level2_col', None) is not None:
            sort_levels.append((self.sort_level2_col, not self.sort_level2_asc))
        if getattr(self, 'sort_level1_col', None) is not None:
            sort_levels.append((self.sort_level1_col, not self.sort_level1_asc))
            
        # 预计算所有排序列的值，消除排序循环中的锁竞争和复杂运算，并强行对齐类型以避免比较时的 TypeError
        sort_values_cache = {}
        import pandas as pd
        import numpy as np
        with self.detector._lock:
            for ts in data_to_sort:
                cp = getattr(ts, 'current_pct', 0.0)
                if cp is None or pd.isna(cp) or np.isnan(cp): cp = 0.0
                else: cp = float(cp)
                
                pd_val = getattr(ts, 'pct_diff', 0.0)
                if pd_val is None or pd.isna(pd_val) or np.isnan(pd_val): pd_val = 0.0
                else: pd_val = float(pd_val)
                
                # 预先计算 dff2（在锁内一次性计算）
                df_llow = None
                if df_all is not None and ts.code in df_all.index:
                    try:
                        if 'llow' in df_all.columns:
                            df_llow = df_all.loc[ts.code, 'llow']
                        elif 'low' in df_all.columns:
                            df_llow = df_all.loc[ts.code, 'low']
                        if hasattr(df_llow, 'iloc'):
                            df_llow = df_llow.iloc[0]
                        if df_llow is not None:
                            df_llow = float(df_llow)
                            if df_llow <= 0.001:
                                df_llow = None
                    except Exception:
                        df_llow = None
                        
                buy_f = ts.current_price
                llow_f = df_llow if df_llow is not None else ts.low_day
                if llow_f <= 0.001:
                    llow_f = ts.open_price
                if llow_f <= 0.001:
                    llow_f = ts.last_close
                
                dff2_val = 0.0
                if buy_f > 0.001 and llow_f > 0.001:
                    dff2_val = round((buy_f - llow_f) / llow_f * 100, 1)
                elif df_all is not None and ts.code in df_all.index and 'dff2' in df_all.columns:
                    try:
                        dff2_val = float(df_all.loc[ts.code, 'dff2'])
                    except Exception:
                        pass
                if dff2_val is None or pd.isna(dff2_val) or np.isnan(dff2_val):
                    dff2_val = 0.0
                else:
                    dff2_val = float(dff2_val)
                
                score_val = score_cache.get(ts.code, 0.0)
                if score_val is None or pd.isna(score_val) or np.isnan(score_val): score_val = 0.0
                else: score_val = float(score_val)
                
                sig_val = getattr(ts, 'signal_count', 0)
                if sig_val is None or pd.isna(sig_val) or np.isnan(sig_val): sig_val = 0.0
                else: sig_val = float(sig_val)

                sort_values_cache[ts.code] = {
                    'code': str(ts.code or ''),
                    'name': str(getattr(ts, 'name', '') or ts.code or ''),
                    'score': score_val,
                    'signal_count': sig_val,
                    'current_pct': cp,
                    'start_pct': cp - pd_val,
                    'pct_diff': pd_val,
                    'dff2': dff2_val
                }

        for col_idx, is_descending in sort_levels:
            self._perform_single_sort_level(data_to_sort, col_idx, is_descending, sort_values_cache)
            
        # 最顶层：重点关注/SBC/报警优先级置顶排序 (稳定排序)
        def prio_key(ts):
            has_alert = alert_manager.is_alerted(ts.code)
            has_sbc = ts.code in reg
            is_fav = ts.code in _fav_stocks
            return 3 if is_fav else (2 if has_sbc else (1 if has_alert else 0))
            
        data_to_sort.sort(key=prio_key, reverse=True)
        
        # 截取 RenderTopK 个元素
        DISPLAY_K = RENDER_TOP_K
        data_to_sort = data_to_sort[:DISPLAY_K]
        
        flattened = []
        seen_codes_render = set()
        for ts in data_to_sort:
            r_code = _RE_NON_DIGIT.sub('', str(ts.code))[-6:].zfill(6)
            if r_code in seen_codes_render: continue
            seen_codes_render.add(r_code)
            
            has_alert = alert_manager.is_alerted(ts.code)
            has_sbc = ts.code in reg
            is_fav = ts.code in _fav_stocks

            # [自适应节流] 理由提取
            reason = ""
            if self._show_reason:
                if has_sbc: reason = reg[ts.code].get('desc', '')
                if not reason: reason = getattr(ts, 'pattern_hint', "")

            # [🚀 名称兜底]
            ts_name = getattr(ts, 'name', '')
            if not ts_name or ts_name == ts.code or ts_name == '未知':
                ts_name = getattr(self.detector, '_code_index', {}).get(ts.code, ts_name)
                if (not ts_name or ts_name == ts.code or ts_name == '未知') and df_all is not None:
                    if ts.code in df_all.index:
                        ts_name = str(df_all.loc[ts.code, 'name'])

            # [DFF2 提取]
            dff2 = _safe_extract_dff2(df_all, ts.code, self.detector)

            flattened.append((
                ts.code, ts_name or '未知', score_cache.get(ts.code, 0), 
                getattr(ts, 'signal_count', 0) or 0,
                getattr(ts, 'current_pct', 0) or 0,
                (getattr(ts, 'current_pct', 0) or 0) - (getattr(ts, 'pct_diff', 0) or 0),
                getattr(ts, 'pct_diff', 0) or 0,
                dff2,
                reason,
                has_alert,
                is_fav,
            ))
        avg_pct = sum((getattr(x, 'current_pct', 0) or 0) for x in data_list) / len(data_list) if data_list else 0
        total_count = len(data_list)
        stats_text = (f"📊 统计: 共 {total_count} 只{' (仅显Top%d)' % RENDER_TOP_K if total_count > RENDER_TOP_K else ''} | "
                      f"🏁 均幅: <span style='color:{'#FF4444' if avg_pct >= 0 else '#44CC44'}; font-weight:bold;'>{avg_pct:+.2f}%</span>")
        if hasattr(self, 'status_lbl') and self.status_lbl:
            self.status_lbl.setTextFormat(Qt.TextFormat.RichText)
            self.status_lbl.setText(stats_text)

        if not hasattr(self, 'table') or not self.table:
            return

        self._render_table(flattened)

    def _render_table(self, data):
        if self.table.rowCount() != len(data):
            self.table.setRowCount(len(data))
        for i, row in enumerate(data):
            code, name, score, sig, pct, start_pct, dff, dff2, reason, is_alerted, is_fav = row
            
            # [⚡ 报警核验]
            # is_alerted = get_alert_manager().is_alerted(code) # 已预计算
            bg_c = QColor("#4B0082") if is_alerted else None
            txt_c = QColor("#FFFFFF") if is_alerted else None
            # 名称装饰：重点个股 ⭐ 优先于报警 🔔
            if is_fav:
                d_name = f"⭐ {name}"
                if not is_alerted:
                    bg_c = QColor("#1A2A1A")  # 深绿底色区分重点关注
                    txt_c = QColor("#00FF88")
            elif is_alerted:
                d_name = f"🔔{name}"
            else:
                d_name = name

            self._update_dialog_cell(i, 0, code, color=txt_c, bg_color=bg_c)
            self._update_dialog_cell(i, 1, d_name, color=txt_c, bg_color=bg_c)
            self._update_dialog_cell(i, 2, score, color=QColor("#FFD700") if not is_alerted else txt_c, bg_color=bg_c, fmt="{:.1f}")
            self._update_dialog_cell(i, 3, sig, color=QColor("#00FFCC") if not is_alerted else txt_c, align=Qt.AlignmentFlag.AlignCenter, bg_color=bg_c, fmt="{}")
            
            c_pct = QColor("#FF4444") if pct > 0.001 else (QColor("#44CC44") if pct < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_pct = txt_c
            self._update_dialog_cell(i, 4, pct, color=c_pct, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")
            
            c_start = QColor("#FF4444") if start_pct > 0.001 else (QColor("#44CC44") if start_pct < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_start = txt_c
            self._update_dialog_cell(i, 5, start_pct, color=c_start, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")
            
            c_dff = QColor("#FF4444") if dff > 0.001 else (QColor("#44CC44") if dff < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_dff = txt_c
            self._update_dialog_cell(i, 6, dff, color=c_dff, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")

            # 7. DFF2
            c_dff2 = QColor("#FF4444") if dff2 > 0.001 else (QColor("#44CC44") if dff2 < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_dff2 = txt_c
            self._update_dialog_cell(i, 7, dff2, color=c_dff2, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, bg_color=bg_c, fmt="{:+.2f}%")

            # [自适应渲染] 只有在列可见时才更新单元格内容
            if self._show_reason:
                c_reason = QColor("#00FFCC") if ("🚀" in reason or "🔥" in reason) else QColor("#AAAAAA")
                if is_alerted: c_reason = txt_c
                self._update_dialog_cell(i, 8, reason, color=c_reason, bg_color=bg_c)

    def _update_dialog_cell(self, row, col, val, color=None, align=None, bg_color=None, fmt=None):
        it = self.table.item(row, col)
        
        # [🚀 极限性能] 数值脏检查
        # [FIX] 增加对有效文本内容的检查：如果当前 item 为空或者文本只有 code (冷启动态)，强制执行更新
        if it and it.text() and it.text() != str(val) and it.data(Qt.ItemDataRole.UserRole) == val:
            if color and it.foreground().color() != color:
                it.setForeground(color)
            if bg_color:
                if it.background().color() != bg_color:
                    it.setBackground(bg_color)
            elif it.background().color().alpha() != 0:
                it.setBackground(QColor(0,0,0,0))
            return

        text = fmt.format(val) if (fmt and val is not None) else str(val if val is not None else "")
        if not it:
            from tk_gui_modules.qt_table_utils import NumericTableWidgetItem
            it = NumericTableWidgetItem(text)
            it.setData(Qt.ItemDataRole.UserRole, val)
            if color: it.setForeground(color)
            if bg_color: it.setBackground(bg_color)
            if align: it.setTextAlignment(align)
            self.table.setItem(row, col, it)
        else:
            it.setData(Qt.ItemDataRole.UserRole, val)
            it.setText(text)
            if color: it.setForeground(color)
            if bg_color: it.setBackground(bg_color)
            elif it.background().color().alpha() != 0:
                it.setBackground(QColor(0,0,0,0))

    def _release_boot_lock(self):
        self._boot_lock = False

    def get_ui_state(self):
        return {
            "show_reason": self._show_reason
        }

    def apply_ui_state(self, state):
        if not state: return
        self._show_reason = state.get("show_reason", False)
        if hasattr(self, 'table'):
            self.table.setColumnHidden(8, not self._show_reason)

    def _save_header_state(self):
        if hasattr(self, '_boot_lock') and self._boot_lock:
            return 
        # 如果主面板正在关闭，避免重复写入磁盘引起卡顿
        if getattr(self, '_is_main_closing', False):
            return
        try:
            widths = [self.table.columnWidth(i) for i in range(self.table.columnCount())]
            if sum(widths) < 100: return
            geom = self.saveGeometry().toHex().data().decode()
            _save_racing_config({
                f"cat_detail_widths_{self.category_name}": widths,
                f"cat_detail_geometry_{self.category_name}": geom
            })
        except: pass

    def _restore_header_state(self):
        try:
            conf = _get_racing_config()
            geom_key = f"cat_detail_geometry_{self.category_name}"
            if geom_key in conf:
                self.restoreGeometry(QByteArray.fromHex(conf[geom_key].encode()))
                
            widths = conf.get(f"cat_detail_widths_{self.category_name}")
            if widths:
                self.table.horizontalHeader().blockSignals(True)
                for i, w in enumerate(widths):
                    if i < self.table.columnCount() and w > 10:
                        self.table.setColumnWidth(i, w)
                self.table.horizontalHeader().blockSignals(False)
        except: pass

    def _on_context_menu(self, pos):
        """分类/明细表右键菜单 - 扁平化直出"""
        item = self.table.itemAt(pos)
        if not item: return
        row = item.row()
        code = self.table.item(row, 0).text()
        name = self.table.item(row, 1).text()
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #005BB7; }")
        
        # [NEW] 重点关注个股切换支持
        clean_code = code.replace("⭐ ", "").replace("⚡", "").replace("🔔", "").strip()
        from global_favorites import GlobalFavoriteManager
        fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
        if clean_code in fav_stocks:
            act_fav = menu.addAction("❌ 取消重点个股")
        else:
            act_fav = menu.addAction("⭐ 设为重点个股")
        act_fav.triggered.connect(lambda: self._toggle_favorite_stock(clean_code))
        
        menu.addSeparator()
        
        act_viz = menu.addAction(f"📊 联动可视化 ({name})")
        act_viz.triggered.connect(lambda: self.linkage_cb(code, name, source="category_dialog_context"))
        
        menu.addSeparator()
        
        # [NEW] 形态详情开关
        act_toggle_reason = menu.addAction(f"{'👁️ 隐藏' if self._show_reason else '👁️ 显示'} 形态详情")
        act_toggle_reason.triggered.connect(self._toggle_reason_column)

        menu.addSeparator()
        
        # 穿透到主面板执行
        act_sector = menu.addAction(f"🚀 关联最强板块详情")
        if self.parent() and hasattr(self.parent(), '_show_strongest_sector'):
            act_sector.triggered.connect(lambda: self.parent()._show_strongest_sector(code))

        menu.addSeparator()
        
        selected_rows = set([it.row() for it in self.table.selectedItems()])
        title_dna = f"🚀 执行 DNA 审计 ({len(selected_rows)}只...)" if len(selected_rows) > 1 else f"🚀 执行 DNA 审计 ({name})"
        act_dna = menu.addAction(title_dna)
        act_dna.triggered.connect(self._run_dna_audit_top20)

        # 🚀 [NEW] tk_dispatch_queue 语音预警与推送逻辑 (避开 GIL)
        main_app = None
        p = self.parent()
        while p:
            if hasattr(p, 'main_app') and p.main_app:
                main_app = p.main_app
                break
            p = p.parent()
            
        if main_app and hasattr(main_app, 'tk_dispatch_queue'):
            menu.addSeparator()
            clean_name = name.replace("🔔", "").strip()
            menu.addAction("🔔 加入语音预警", lambda c=code, n=clean_name: main_app.tk_dispatch_queue.put(
                lambda: main_app.add_voice_monitor_dialog(c, n) if hasattr(main_app, 'add_voice_monitor_dialog') else None
            ))
            menu.addAction("🚀 发送到关联软件", lambda c=code: main_app.tk_dispatch_queue.put(
                lambda: main_app.original_push_logic(c) if hasattr(main_app, 'original_push_logic') else None
            ))

        menu.addSeparator()

        # [NEW] 重置活跃功能
        selected_rows = sorted(list(set([it.row() for it in self.table.selectedItems()])))
        if not selected_rows: selected_rows = [row]
        
        title_reset = f"🔄 重置活跃 ({len(selected_rows)}只)" if len(selected_rows) > 1 else f"🔄 重置活跃 ({name})"
        act_reset = menu.addAction(title_reset)
        act_reset.triggered.connect(lambda: self._reset_stock_active(selected_rows))

        menu.addSeparator()
        act_copy = menu.addAction("📋 复制代码")
        act_copy.triggered.connect(lambda: QApplication.clipboard().setText(code))
        
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _toggle_reason_column(self):
        """切换理由列的可见性 - 实时同步至全局"""
        new_val = not self._show_reason
        # 委托给主面板进行全局管理
        if hasattr(self.parent(), '_set_global_show_reason'):
            self.parent()._set_global_show_reason(new_val)
        else:
            self.apply_show_reason_manual(new_val)

    def apply_show_reason_manual(self, val):
        """供主面板调用的手动状态同步"""
        self._show_reason = val
        self.table.setColumnHidden(8, not val)
        if val:
            self.table.setColumnWidth(8, 180)

        # 同步更新 UI 按钮状态
        if hasattr(self, 'btn_toggle_reason'):
            self.btn_toggle_reason.blockSignals(True)
            self.btn_toggle_reason.setChecked(val)
            self.btn_toggle_reason.setText("理由: 开" if val else "理由: 关")
            self.btn_toggle_reason.blockSignals(False)

        # 通知主面板保存状态
        if hasattr(self.parent(), '_save_ui_state'):
            self.parent()._save_ui_state()

    def _reset_stock_active(self, selected_rows: list):
        """手动重置选中个股的活跃计数"""
        if not self.detector: return
        codes = []
        for r in selected_rows:
            c_item = self.table.item(r, 0)
            if c_item:
                c = str(c_item.text()).strip()
                c = _RE_NON_DIGIT.sub('', c)
                if len(c) < 6 and c.isdigit(): c = c.zfill(6)
                if c and len(c) == 6:
                    codes.append(c)
        if codes:
            self.detector.reset_stock_active(codes)
            logger.info(f"🔄 [Detail] 用户重置了 {len(codes)} 只个股的活跃计数")
            self.refresh_data()

    def _on_header_clicked(self, logical_index):
        # 1. 检查当前是否点击了多级排序列之一 (L1-L3)
        is_multi_clicked = False
        if logical_index == getattr(self, "sort_level1_col", None):
            self.sort_level1_asc = not self.sort_level1_asc
            is_multi_clicked = True
        elif logical_index == getattr(self, "sort_level2_col", None):
            self.sort_level2_asc = not self.sort_level2_asc
            is_multi_clicked = True
        elif logical_index == getattr(self, "sort_level3_col", None):
            self.sort_level3_asc = not self.sort_level3_asc
            is_multi_clicked = True
            
        if is_multi_clicked:
            self._update_header_labels()
            self._save_racing_detail_sort_states()
            self.table.scrollToTop()
            self._dirty = True
            self.refresh_data()
            return
            
        # 2. 如果当前有 L1 主排序，点击全新列时，设为临时从/次排序后缀
        if getattr(self, "sort_level1_col", None) is not None:
            if self._sort_col == logical_index:
                self._sort_order = Qt.SortOrder.AscendingOrder if self._sort_order == Qt.SortOrder.DescendingOrder else Qt.SortOrder.DescendingOrder
            else:
                self._sort_col = logical_index
                self._sort_order = Qt.SortOrder.DescendingOrder
        else:
            # 一键自动解除所有多级排序，切回单列排序
            self.sort_level1_col = None
            self.sort_level2_col = None
            self.sort_level3_col = None
            self._sort_col = logical_index
            self._sort_order = Qt.SortOrder.AscendingOrder if self._sort_order == Qt.SortOrder.DescendingOrder else Qt.SortOrder.DescendingOrder
            
        self._update_header_labels()
        self._save_racing_detail_sort_states()
        self.table.scrollToTop()
        self._dirty = True
        self.refresh_data()

    def _on_header_context_menu(self, pos):
        header = self.table.horizontalHeader()
        logical_index = header.logicalIndexAt(pos)
        if logical_index < 0: return
        
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #1A1A1E; color: #FFF; border: 1px solid #333; }
            QMenu::item:selected { background-color: #004488; }
        """)
        
        action_l1 = menu.addAction("设为 🔴[主]排序")
        action_l2 = menu.addAction("设为 🟡[从]排序")
        action_l3 = menu.addAction("设为 🟢[次]排序")
        
        menu.addSeparator()
        action_clear_col = menu.addAction("取消当前列多级排序")
        action_clear_all = menu.addAction("清除全部多级排序")
        
        global_pos = header.mapToGlobal(pos)
        selected_action = menu.exec(global_pos)
        
        if not selected_action: return
        
        if selected_action == action_l1:
            self.sort_level1_col = logical_index
            self.sort_level1_asc = True
        elif selected_action == action_l2:
            self.sort_level2_col = logical_index
            self.sort_level2_asc = True
        elif selected_action == action_l3:
            self.sort_level3_col = logical_index
            self.sort_level3_asc = True
        elif selected_action == action_clear_col:
            if self.sort_level1_col == logical_index: self.sort_level1_col = None
            if self.sort_level2_col == logical_index: self.sort_level2_col = None
            if self.sort_level3_col == logical_index: self.sort_level3_col = None
        elif selected_action == action_clear_all:
            self.sort_level1_col = None
            self.sort_level2_col = None
            self.sort_level3_col = None
            self._sort_col = 2
            self._sort_order = Qt.SortOrder.DescendingOrder
            
        self._update_header_labels()
        self._save_racing_detail_sort_states()
        self.table.scrollToTop()
        self._dirty = True
        self.refresh_data()

    def _apply_saved_racing_detail_sort(self):
        """从 window_config.json 加载共用的赛马详情窗口多级排序配置"""
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            if os.path.exists(WINDOW_CONFIG_FILE):
                with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                persistence = config.get('ui_persistence', {}).get('bidding_racing_detail_sort', {})
                if persistence:
                    self.sort_level1_col = persistence.get('sort_level1_col', None)
                    self.sort_level1_asc = persistence.get('sort_level1_asc', True)
                    self.sort_level2_col = persistence.get('sort_level2_col', None)
                    self.sort_level2_asc = persistence.get('sort_level2_asc', True)
                    self.sort_level3_col = persistence.get('sort_level3_col', None)
                    self.sort_level3_asc = persistence.get('sort_level3_asc', True)
                    self._sort_col = persistence.get('sortby_col', 2)
                    self._sort_order = Qt.SortOrder.DescendingOrder if not persistence.get('sortby_col_ascend', False) else Qt.SortOrder.AscendingOrder
                    return
        except Exception as e:
            logger.warning(f"加载赛马详情窗口多级排序状态失败: {e}")
        
        self.sort_level1_col = None
        self.sort_level1_asc = True
        self.sort_level2_col = None
        self.sort_level2_asc = True
        self.sort_level3_col = None
        self.sort_level3_asc = True
        self._sort_col = 2
        self._sort_order = Qt.SortOrder.DescendingOrder

    def _save_racing_detail_sort_states(self):
        """保存赛马详情窗口的多级排序，并广播同步到所有其他打开的详情窗口"""
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            config = {}
            if os.path.exists(WINDOW_CONFIG_FILE):
                try:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                except:
                    pass
            
            if 'ui_persistence' not in config:
                config['ui_persistence'] = {}
                
            detail_sort = {
                'sortby_col': self._sort_col,
                'sortby_col_ascend': (self._sort_order == Qt.SortOrder.AscendingOrder),
                'sort_level1_col': self.sort_level1_col,
                'sort_level1_asc': self.sort_level1_asc,
                'sort_level2_col': self.sort_level2_col,
                'sort_level2_asc': self.sort_level2_asc,
                'sort_level3_col': self.sort_level3_col,
                'sort_level3_asc': self.sort_level3_asc,
            }
            config['ui_persistence']['bidding_racing_detail_sort'] = detail_sort
            
            with open(WINDOW_CONFIG_FILE, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=4, ensure_ascii=False)
            
            # 广播同步给所有其他打开的赛马详情窗口
            for dialog in _active_racing_detail_dialogs:
                if dialog != self:
                    dialog.sort_level1_col = self.sort_level1_col
                    dialog.sort_level1_asc = self.sort_level1_asc
                    dialog.sort_level2_col = self.sort_level2_col
                    dialog.sort_level2_asc = self.sort_level2_asc
                    dialog.sort_level3_col = self.sort_level3_col
                    dialog.sort_level3_asc = self.sort_level3_asc
                    dialog._sort_col = self._sort_col
                    dialog._sort_order = self._sort_order
                    dialog._update_header_labels()
                    dialog._dirty = True
                    dialog.refresh_data()
        except Exception as e:
            logger.error(f"Error saving racing detail sort states: {e}")

    def _update_header_labels(self):
        """更新表头上的🔴[主]、🟡[从]、🟢[次]等排序修饰文字"""
        base_headers = ["代码", "名称", "结构分", "信号数", "当前涨幅", "起点涨幅", "切片涨幅", "dff2"]
        bound_cols = set()
        if self.sort_level1_col is not None:
            bound_cols.add(self.sort_level1_col)
        if self.sort_level2_col is not None:
            bound_cols.add(self.sort_level2_col)
        if self.sort_level3_col is not None:
            bound_cols.add(self.sort_level3_col)
            
        for col_idx in range(self.table.columnCount()):
            item = self.table.horizontalHeaderItem(col_idx)
            if not item: continue
            
            text = base_headers[col_idx] if col_idx < len(base_headers) else item.text()
            for prefix in ["🔴[主] ", "🟡[从] ", "🟢[次] ", "↓ ", "↑ "]:
                text = text.replace(prefix, "")
            
            prefix = ""
            asc = True
            is_sorted = False
            
            if self.sort_level1_col == col_idx:
                prefix = "🔴[主] "
                asc = self.sort_level1_asc
                is_sorted = True
            elif self.sort_level2_col == col_idx:
                prefix = "🟡[从] "
                asc = self.sort_level2_asc
                is_sorted = True
            elif self.sort_level3_col == col_idx:
                prefix = "🟢[次] "
                asc = self.sort_level3_asc
                is_sorted = True
                
            if self.sort_level1_col is not None and col_idx not in bound_cols:
                if self._sort_col == col_idx:
                    bound_cnt = len(bound_cols)
                    if bound_cnt == 1:
                        prefix = "🟡[从] "
                    elif bound_cnt >= 2:
                        prefix = "🟢[次] "
                    asc = (self._sort_order == Qt.SortOrder.AscendingOrder)
                    is_sorted = True
            elif self.sort_level1_col is None:
                if self._sort_col == col_idx:
                    asc = (self._sort_order == Qt.SortOrder.AscendingOrder)
                    is_sorted = True
                    
            if is_sorted:
                arrow = "↑ " if asc else "↓ "
                item.setText(f"{arrow}{prefix}{text}")
            else:
                item.setText(text)

    def _get_col_value_for_sort(self, ts, col_idx):
        col_attr_map = {0:'code', 1:'name', 2:'score', 3:'signal_count', 4:'current_pct', 5:'start_pct', 6:'pct_diff', 7:'dff2'}
        attr = col_attr_map.get(col_idx, 'score')
        
        df_all = _get_df_all_cascading(self)
        cp = getattr(ts, 'current_pct', 0) or 0
        pd = getattr(ts, 'pct_diff', 0) or 0
        
        if attr == 'start_pct': val = cp - pd
        elif attr == 'pct_diff': val = pd
        elif attr == 'score': val = self._get_synthetic_score(ts)
        elif attr == 'dff2': val = _safe_extract_dff2(df_all, ts.code, self.detector)
        else: val = getattr(ts, attr, 0) or 0
        return val

    def _perform_single_sort_level(self, items, col_idx, is_descending, sort_values_cache):
        col_attr_map = {0:'code', 1:'name', 2:'score', 3:'signal_count', 4:'current_pct', 5:'start_pct', 6:'pct_diff', 7:'dff2'}
        attr = col_attr_map.get(col_idx, 'score')
        is_num = (attr not in ('code', 'name'))
        
        def sort_key(ts):
            val = sort_values_cache.get(ts.code, {}).get(attr, None)
            if val is None:
                if is_num:
                    return -999999.0 if is_descending else 999999.0
                else:
                    return ""
            return val
            
        try:
            items.sort(key=sort_key, reverse=is_descending)
        except TypeError:
            # 最后的防崩溃兜底，但在规整类型后基本不会触发
            items.sort(key=lambda ts: str(sort_key(ts)), reverse=is_descending)


    def closeEvent(self, event):
        # [NEW] 注销全局活动详情窗口列表
        if self in _active_racing_detail_dialogs:
            _active_racing_detail_dialogs.remove(self)
            
        if hasattr(self, 'timer') and self.timer:
            try:
                self.timer.stop()
                self.timer.deleteLater()
                self.timer = None
            except: pass
            
        # Stop favorites poll timer
        if hasattr(self, '_favorites_poll_timer') and self._favorites_poll_timer:
            self._favorites_poll_timer.stop()

        # [统一管理] 不再独立存档
        self._save_header_state()
        super().closeEvent(event)

    def _toggle_favorite_stock(self, code: str):
        """切换个股重点关注状态"""
        from ats.ui.favorite_actions import submit_favorite_action
        def _report(_owner, result, error):
            if error is not None:
                logger.warning("Favorite toggle failed for %s: %s", code, error)
                return
            action = result.get("status")
            logger.info(f"{'⭐ 设为' if action == 'added' else '❌ 取消'}重点个股: {code}")
            if hasattr(_owner, "_on_favorites_changed"):
                _owner._on_favorites_changed()
        submit_favorite_action(self, "toggle_favorite_stock_result", code, on_complete=_report)

    def _on_favorites_changed(self):
        """GlobalFavoriteManager 回调，刷新列表"""
        self._dirty = True
        QTimer.singleShot(0, self.refresh_data)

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

    def _run_dna_audit_top20(self):
        """🚀 [DNA-BATCH] 极限审计：选取最高20只 (包含选定项)，或者按多选触发"""
        row_count = self.table.rowCount()
        if row_count == 0:
            return
            
        selected_items = self.table.selectedItems()
        selected_rows = sorted(list(set([item.row() for item in selected_items])))
        
        if len(selected_rows) > 1:
            target_rows = selected_rows[:50]
        elif len(selected_rows) == 1:
            start_idx = selected_rows[0]
            target_rows = range(start_idx, min(start_idx + 20, row_count))
        else:
            target_rows = range(min(20, row_count))
            
        code_to_name = {}
        for row in target_rows:
            if row >= row_count: break
            c_item = self.table.item(row, 0)
            n_item = self.table.item(row, 1)
            if c_item:
                c = str(c_item.text()).strip()
                c = _RE_NON_DIGIT.sub('', c)
                if len(c) < 6 and c.isdigit(): c = c.zfill(6)
                
                n = str(n_item.text()).strip() if n_item else ""
                if n.startswith("🔔"): n = n.replace("🔔", "")

                if c and c != "N/A" and len(c) == 6:
                    code_to_name[c] = n
                    
        if code_to_name:
            # [🚀 方案 1] 保存 process 引用 (存入主面板)
            if self.parent() and hasattr(self.parent(), 'audit_process'):
                 self.parent().audit_process = dispatch_dna_audit(code_to_name, parent_widget=self)
            else:
                 dispatch_dna_audit(code_to_name, parent_widget=self)


class RacingTimeline(QFrame):
    """
    带刻度与状态标识的赛马时间轴
    """
    time_changed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(80)
        self.setStyleSheet("background-color: #1C1C1E; border-radius: 10px;")
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 10, 20, 10)
        
        top_layout = QHBoxLayout()
        top_layout.setContentsMargins(0, 0, 0, 0)
        
        self.label = QLabel("🚩 竞技进度: 09:25:00")
        self.label.setStyleSheet("color: #00FFCC; font-weight: bold;")
        top_layout.addWidget(self.label)
        
        top_layout.addStretch()
        
        self.stats_label = QLabel('🌡 温度: <span style="color:#FFF;">--℃</span> &nbsp;&nbsp;|&nbsp;&nbsp; 📈 涨: <span style="color:#FF4444;">--</span> 跌: <span style="color:#44CC44;">--</span> &nbsp;&nbsp;|&nbsp;&nbsp; 上证: <span style="color:#FFF;">--</span>')
        self.stats_label.setTextFormat(Qt.TextFormat.RichText)
        self.stats_label.setStyleSheet("color: #AAA; font-size: 11px;")
        top_layout.addWidget(self.stats_label)
        
        layout.addLayout(top_layout)
        
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 330)
        self.slider.setStyleSheet("""
            QSlider::groove:horizontal {
                border: 1px solid #333;
                height: 8px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #111, stop:1 #333);
                margin: 2px 0;
                border-radius: 4px;
            }
            QSlider::handle:horizontal {
                background: qradialgradient(spread:pad, cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5, stop:0 #00FFCC, stop:1 #0088AA);
                border: 2px solid #FFF;
                width: 18px;
                height: 18px;
                margin: -7px 0;
                border-radius: 9px;
            }
        """)
        self.slider.valueChanged.connect(self._on_value_changed)
        layout.addWidget(self.slider)
        
        ticks_layout = QHBoxLayout()
        for t in ["09:25", "10:30", "11:30", "13:00", "14:00", "15:00"]:
            lbl = QLabel(t)
            lbl.setStyleSheet("color: #666; font-size: 10px;")
            ticks_layout.addWidget(lbl)
            if t != "15:00": ticks_layout.addStretch()
        layout.addLayout(ticks_layout)

    def _on_value_changed(self, val):
        h = 9 + val // 60
        m = 25 + val % 60
        if m >= 60:
            h += m // 60
            m = m % 60
        time_str = f"{h:02d}:{m:02d}:00"
        self.label.setText(f"🚩 竞技进度: {time_str}")
        self.time_changed.emit(time_str)

    def set_time(self, time_str: str, prefix="🚩 竞技进度"):
        """[🚀 安全加固] 更新进度时间，增加对被销毁对象的保护"""
        try:
            # 捕获 C++ 对象已删除的情况 (在回放模式下关闭窗口时常见)
            self.label.setText(f"{prefix}: {time_str}")
            
            parts = time_str.split(':')
            h, m = int(parts[0]), int(parts[1])
            total_m = (h - 9) * 60 + (m - 25)
            self.slider.blockSignals(True)
            self.slider.setValue(max(0, total_m))
            self.slider.blockSignals(False)
        except (RuntimeError, AttributeError):
            # 忽略 "wrapped C/C++ object of type QLabel has been deleted"
            pass
        except Exception:
            pass

    def update_market_stats(self, stats: dict):
        try:
            temp = stats.get("temperature", 0.0)
            up = stats.get("up", 0)
            down = stats.get("down", 0)
            
            if temp >= 60: t_c = "#FF4444"
            elif temp <= 30: t_c = "#44CC44"
            else: t_c = "#FFD700"
                
            sh_pct = "--"
            sh_c = "#FFF"
            for idx in stats.get("indices", []):
                if idx.get("name") in ["上证", "000001", "999999"]:
                    p = idx.get("percent", 0.0)
                    sh_pct = f"{p:+.2f}%"
                    sh_c = "#FF4444" if p > 0 else ("#44CC44" if p < 0 else "#FFF")
                    break
            
            self.stats_label.setText(
                f'🌡 温度: <span style="color:{t_c}; font-weight:bold;">{temp:.1f}℃</span> &nbsp;&nbsp;|&nbsp;&nbsp; '
                f'📈 涨: <span style="color:#FF4444; font-weight:bold;">{up}</span> '
                f'跌: <span style="color:#44CC44; font-weight:bold;">{down}</span> &nbsp;&nbsp;|&nbsp;&nbsp; '
                f'上证: <span style="color:{sh_c}; font-weight:bold;">{sh_pct}</span>'
            )
        except Exception: pass


class BiddingRacingRhythmPanel(QWidget, WindowMixin):
    """
    竞价赛马节奏主面板
    """
    closed = pyqtSignal()
    data_updated = pyqtSignal() # [NEW] 数据刷新信号，驱动详情窗同步更新

    def __init__(self, detector=None, parent=None, main_app=None, on_code_callback=None, sender=None):
        super().__init__(parent)
        self.detector = detector
        self.main_app = main_app
        self.on_code_callback = on_code_callback
        self._anchor_history = [] 
        self._last_anchor_reset_data_ts = 0
        self._last_data_version = -1
        self._is_rendering = False
        self._is_loading = False 
        self._table_highlights = {} 
        self._pending_auto_restore_idx = -1
        self._auto_restore_pending = True # [🚀 修复] 开启自动恢复，确保行情到达时同步今日历史
        self._auto_capture_today_first = True # [🚀 修复] 开启自动捕捉，确保新的一天首波数据能产生起点
        self._first_boot_render = True # [NEW] 启动强制首次渲染标记
        self._startup_time = time.time()
        self._detail_dialogs = {} # [NEW] 追踪活跃的明细窗体实例
        self._current_anchor_ts = 0 # [NEW] 追踪当前正在使用的锚点时间戳
        self._ui_ready = False
        self._sector_history = []  # [🚀 板块回溯]
        self._is_updating_history = False
        self._sector_score_anchors = {} # [🚀 新增] 面板级板块评分锚点，防止被 Detector 重刷丢失
        self._global_show_reason = False # [NEW] 全局形态详情控制位
        self.audit_process = None # [🚀 方案 1] 保存 DNA 独立审计进程引用

        # [NEW] 宏观查询状态位
        self._is_macro_active = False
        self._macro_query_str = ""
        self._macro_filtered_codes = []
        self._macro_filtered_codes_set = set() # [🚀 性能优化] 预存储标准化代码集合 (O(1))


        if sender:
            self.stock_sender = sender
        elif not main_app:
            try:
                from JohnsonUtil.stock_sender import StockSender
                self.stock_sender = StockSender(tdx_var=True, ths_var=False, dfcf_var=False)
            except Exception as e:
                self.stock_sender = None
        else:
            self.stock_sender = None
            
        self._select_code = "" 
        
        self.setWindowTitle("🏁 竞价赛马与节奏监控")
        self.setMinimumSize(400, 300)
        self.setStyleSheet("background-color: #000000; color: white;")
        
        self._last_rendered_time = 0
        self._last_ui_update_ts = 0 
        self._table_highlights = {}
        
        self._apply_saved_main_sort()
        self._reset_cycle_mins = 60 
        
        self._UI_CACHE = {
            "COLOR_GOLD": QColor("#FFD700"),
            "COLOR_RED": QColor("#FF4444"),
            "COLOR_GREEN": QColor("#44CC44"),
            "COLOR_CYAN": QColor("#00FFCC"),
            "COLOR_BLUE": QColor("#00CCFF"),
            "COLOR_CORAL": QColor("#FF2D55"),
            "COLOR_TRANSPARENT": QColor(0, 0, 0, 0),
            "COLOR_FLASH_BASE": QColor(255, 215, 0),
            "FONT_FOLLOWERS": QFont("Segoe UI", 9),
            "COLOR_ALERT_BG": QColor("#4B0082"), # Indigo/Deep Purple
            "COLOR_ALERT_TEXT": QColor("#FFFFFF")
        }
        
        self._status_prefix = ""
        self._init_ui()
        QTimer.singleShot(500,self._restore_ui_state)
        
        # [⚡ 性能优化] UI 状态保存防抖定时器 (10 分钟防抖)
        # 仅在数据变更时触发计时，统一存盘。日常静默状态不会自动执行存盘。
        self._save_ui_timer = QTimer(self)
        self._save_ui_timer.setSingleShot(True)
        self._save_ui_timer.timeout.connect(lambda: self._save_ui_state(force=True))
        
        self.stock_table.setSortingEnabled(False)
        self.sector_table.setSortingEnabled(False)
        
        self.load_window_position_qt(self, "BiddingRacingRhythmPanel", default_width=1000, default_height=700)
        
        # ✅ [生命周期管理] 显式设置关闭即销毁，确保 TK 同步引用为空
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.update_visuals)
        self.refresh_timer.start(200) # [⚡ 性能均衡] 5FPS 既能满足实时感，又能大幅降低 CPU 负载
        
        QTimer.singleShot(5000, self._check_auto_anchor)
        
        # Initialize favorites version-tracking and start polling loop
        try:
            from global_favorites import GlobalFavoriteManager
            self._last_favorites_version = GlobalFavoriteManager().version
        except Exception:
            self._last_favorites_version = 0

        self._favorites_poll_timer = QTimer(self)
        self._favorites_poll_timer.setInterval(500)
        self._favorites_poll_timer.timeout.connect(self._poll_favorites_loop)
        self._favorites_poll_timer.start()

    def _apply_saved_main_sort(self):
        """加载主面板的排序设置"""
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            if os.path.exists(WINDOW_CONFIG_FILE):
                with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                persistence = config.get('ui_persistence', {}).get('bidding_racing_main_sort', {})
                if persistence:
                    self._sort_col = persistence.get('sortby_col', 2)
                    self._sort_order = Qt.SortOrder.DescendingOrder if not persistence.get('sortby_col_ascend', False) else Qt.SortOrder.AscendingOrder
                    self._sort_col_sector = persistence.get('sortby_col_sector', 1)
                    self._sort_order_sector = Qt.SortOrder.DescendingOrder if not persistence.get('sortby_col_ascend_sector', False) else Qt.SortOrder.AscendingOrder
                    return
        except Exception as e:
            logger.warning(f"加载主面板排序状态失败: {e}")
            
        # 默认值
        self._sort_col = 2
        self._sort_order = Qt.SortOrder.DescendingOrder
        self._sort_col_sector = 1
        self._sort_order_sector = Qt.SortOrder.DescendingOrder

    def _save_main_sort_states(self):
        """保存主面板的排序设置"""
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            config = {}
            if os.path.exists(WINDOW_CONFIG_FILE):
                try:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                except:
                    pass
            
            if 'ui_persistence' not in config:
                config['ui_persistence'] = {}
                
            main_sort = {
                'sortby_col': self._sort_col,
                'sortby_col_ascend': (self._sort_order == Qt.SortOrder.AscendingOrder),
                'sortby_col_sector': self._sort_col_sector,
                'sortby_col_ascend_sector': (self._sort_order_sector == Qt.SortOrder.AscendingOrder),
            }
            config['ui_persistence']['bidding_racing_main_sort'] = main_sort
            
            with open(WINDOW_CONFIG_FILE, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=4, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Error saving main racing sort states: {e}")

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(15)
        
        top_bar = QFrame()
        top_bar.setFixedHeight(90)
        top_bar.setStyleSheet("background-color: #1C1C1E; border-radius: 12px; border: 1px solid #2C2C2E;")
        top_bar_layout = QHBoxLayout(top_bar)
        top_bar_layout.setContentsMargins(15, 5, 15, 5)
        top_bar_layout.setSpacing(20)
        
        self.timeline = RacingTimeline()
        self.timeline.setStyleSheet("background: transparent; border: none;")
        top_bar_layout.addWidget(self.timeline, stretch=7)
        
        cycle_group = QFrame()
        cycle_group.setFixedWidth(240)
        cycle_group.setStyleSheet("background-color: #262629; border-radius: 8px; border: 1px solid #3A3A3C;")
        cycle_layout = QVBoxLayout(cycle_group)
        cycle_layout.setContentsMargins(8, 8, 8, 8)
        cycle_layout.setSpacing(6)
        
        # [🚀 布局优化] 第一行：减号 + 周期标签 + 加号
        header_row = QHBoxLayout()
        header_row.setSpacing(2)
        
        self.btn_minus = QPushButton("-10m")
        self.btn_minus.setFixedSize(45, 26)
        self.btn_minus.setStyleSheet("""
            QPushButton { background: #3A3A3C; color: #BBB; border-radius: 4px; font-weight: bold; font-size: 10px; }
            QPushButton:hover { background: #48484A; color: white; }
        """)
        self.btn_minus.clicked.connect(lambda: self._adjust_cycle(-10))
        header_row.addWidget(self.btn_minus)
        
        self.cycle_label = QLabel(f"📊 起点参考周期: {self._reset_cycle_mins}m")
        self.cycle_label.setStyleSheet("color: #FFD700; font-weight: bold; font-family: 'Segoe UI'; font-size: 11px;")
        self.cycle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_row.addWidget(self.cycle_label, stretch=1)
        
        self.btn_plus = QPushButton("+10m")
        self.btn_plus.setFixedSize(45, 26)
        self.btn_plus.setStyleSheet("""
            QPushButton { background: #3A3A3C; color: #BBB; border-radius: 4px; font-weight: bold; font-size: 10px; }
            QPushButton:hover { background: #48484A; color: white; }
        """)
        self.btn_plus.clicked.connect(lambda: self._adjust_cycle(10))
        header_row.addWidget(self.btn_plus)
        
        cycle_layout.addLayout(header_row)
        
        # [🚀 布局优化] 第二行：功能按键大集合
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)

        self.reset_btn = QPushButton("🔄 即时重置")
        self.reset_btn.setFixedSize(75, 26)
        self.reset_btn.setStyleSheet("""
            QPushButton { background: #FF2D55; color: white; border-radius: 4px; font-weight: bold; font-size: 10px; }
            QPushButton:hover { background: #FF375F; border: 1px solid white; }
        """)
        self.reset_btn.clicked.connect(self._manual_reset_anchors)
        btn_layout.addWidget(self.reset_btn)

        self.btn_show_alerts = QPushButton("🔔 报警关注")
        self.btn_show_alerts.setFixedSize(75, 26)
        self.btn_show_alerts.setStyleSheet("""
            QPushButton { 
                background: #4B0082; color: #FFD700; border: 1px solid #FFD700; 
                border-radius: 4px; font-weight: bold; font-size: 11px; 
            }
            QPushButton:hover { background: #8B0000; color: white; border: 1px solid white; }
        """)
        self.btn_show_alerts.clicked.connect(self._on_show_alerts_clicked)
        btn_layout.addWidget(self.btn_show_alerts)

        btn_layout.addStretch()

        self.btn_arrange = QPushButton("📏 整理")
        self.btn_arrange.setFixedSize(60, 26)
        self.btn_arrange.setStyleSheet("""
            QPushButton { background: #3A3A3C; color: #00FFCC; border: 1px solid #00FFCC; border-radius: 4px; font-weight: bold; font-size: 10px; }
            QPushButton:hover { background: #00FFCC; color: black; }
        """)
        self.btn_arrange.clicked.connect(self._arrange_detail_windows)
        btn_layout.addWidget(self.btn_arrange)
        
        cycle_layout.addLayout(btn_layout)
        top_bar_layout.addWidget(cycle_group)
        
        main_layout.addWidget(top_bar)

        # [NEW] 宏观查询栏 (Macro Query Bar)
        query_bar = QHBoxLayout()
        query_bar.setContentsMargins(15, 0, 15, 0)
        query_bar.setSpacing(10)

        # 1. 历史分组选择 (History Selector)
        self.history_selector = QComboBox()
        self.history_selector.addItems(["history1", "history2", "history3", "history4", "history5"])
        self.history_selector.setCurrentIndex(4) 
        self.history_selector.setMinimumWidth(85)
        self.history_selector.setToolTip("选择查询历史分组 (当前默认: history5)")
        self.history_selector.setStyleSheet("""
            QComboBox { background-color: #1C1C1E; color: #aad4ff; border: 1px solid #444; border-radius: 4px; padding: 2px 8px; font-size: 11px; min-height: 24px; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background-color: #2C2C2E; color: #FFF; selection-background-color: #005BB7; outline: none; }
        """)
        self.history_selector.currentIndexChanged.connect(self._on_history_group_changed)
        query_bar.addWidget(self.history_selector)
        
        # 2. 刷新按钮
        self.btn_reload_query = QPushButton("🔄")
        self.btn_reload_query.setFixedSize(28, 28)
        self.btn_reload_query.setToolTip("同步全局历史记录库 (不改变当前搜索内容)")
        self.btn_reload_query.setStyleSheet("QPushButton { color: #aad4ff; background: #2a3a4a; border: 1px solid #444; border-radius: 3px; } QPushButton:hover { background: #34495e; }")
        self.btn_reload_query.clicked.connect(self._load_current_history_to_combo_with_tip)
        query_bar.addWidget(self.btn_reload_query)

        # 3. 查询框
        self.query_input = QComboBox()
        self.query_input.setEditable(True)
        self.query_input.setDuplicatesEnabled(False)
        self.query_input.setInsertPolicy(QComboBox.InsertPolicy.InsertAtTop)
        self.query_input.setPlaceholderText("宏观过滤: 涨幅>3 and score>10")
        self.query_input.setToolTip("输入逻辑表达式进行个股/板块全链路过滤 (Enter 执行)")
        self.query_input.setMinimumWidth(300)
        self.query_input.view().setMinimumWidth(650) # [NEW] 扩展下拉列表宽度，防止长逻辑截断
        self.query_input.lineEdit().returnPressed.connect(self._on_query_triggered)
        self.query_input.activated.connect(self._on_query_triggered)

        self.query_input.setStyleSheet("""
            QComboBox { 
                background-color: #1C1C1E; color: #EEE; border: 1px solid #444; 
                border-radius: 4px; padding: 2px 8px; font-size: 11px; min-height: 24px; 
            }
            QComboBox::drop-down { 
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 25px;
                border-left-width: 1px;
                border-left-color: #444;
                border-left-style: solid;
                border-top-right-radius: 4px;
                border-bottom-right-radius: 4px;
            }
            QComboBox::down-arrow {
                image: none;
                border-left: 5px solid transparent;
                border-right: 5px solid transparent;
                border-top: 5px solid #00FFCC;
                margin-top: 1px;
            }
            QComboBox QAbstractItemView { 
                background-color: #2C2C2E; color: #FFF; selection-background-color: #005BB7; 
                selection-color: white;
                outline: none; border: 1px solid #555;
            }
            QLineEdit { background-color: transparent; color: #EEE; border: none; }
            QComboBox:hover { border: 1px solid #00FFCC; }
        """)
        self.query_input.view().setItemDelegate(HitHighlightDelegate(self.query_input))
        query_bar.addWidget(self.query_input)

        # 4. 清空按钮
        self.btn_query_clear = QPushButton("清空")
        self.btn_query_clear.setFixedWidth(50)
        self.btn_query_clear.setToolTip("清除所有过滤条件，恢复全量数据展示")
        self.btn_query_clear.setStyleSheet("""
            QPushButton { background-color: #333; color: #BBB; border: 1px solid #555; border-radius: 4px; padding: 4px 8px; font-size: 11px; }
            QPushButton:hover { background-color: #444; color: white; border: 1px solid #777; }
        """)
        self.btn_query_clear.clicked.connect(self._on_query_clear_clicked)
        query_bar.addWidget(self.btn_query_clear)

        # 5. 执行按钮
        self.btn_query_exec = QPushButton("🔍查询")
        self.btn_query_exec.setFixedWidth(70)
        self.btn_query_exec.setToolTip("立即执行当前宏观过滤逻辑")
        self.btn_query_exec.setStyleSheet("""
            QPushButton { background-color: #005BB7; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
            QPushButton:hover { background-color: #0078D4; }
        """)
        self.btn_query_exec.clicked.connect(self._on_query_triggered)
        query_bar.addWidget(self.btn_query_exec)
        
        # 6. 测试按钮
        self.btn_query_test = QPushButton("🧪测试")
        self.btn_query_test.setFixedWidth(70)
        self.btn_query_test.setToolTip("输入代码测试个股，或直接点击测试全量数据以查看命中数")
        self.btn_query_test.setStyleSheet("""
            QPushButton { background-color: #6C7A89; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
            QPushButton:hover { background-color: #8C9CAB; }
        """)
        self.btn_query_test.clicked.connect(self._on_query_test_triggered)
        query_bar.addWidget(self.btn_query_test)
        
        # 6.5 个股详检按钮
        self.btn_code_check = QPushButton("🔍详检")
        self.btn_code_check.setFixedWidth(70)
        self.btn_code_check.setToolTip("对当前选中个股或输入个股调出 check_code 详检分析报告浮窗")
        self.btn_code_check.setStyleSheet("""
            QPushButton { background-color: #388E3C; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
            QPushButton:hover { background-color: #4CAF50; }
        """)
        self.btn_code_check.clicked.connect(self._on_code_check_triggered)
        query_bar.addWidget(self.btn_code_check)
        
        # 6.5.5 统一置顶按钮
        self.btn_raise_all = QPushButton("📌统一置顶")
        self.btn_raise_all.setFixedWidth(85)
        self.btn_raise_all.setToolTip("将主窗口及所有打开的子窗口统一显示到最前方")
        self.btn_raise_all.setStyleSheet("""
            QPushButton { background-color: #6C5B7B; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
            QPushButton:hover { background-color: #7B6888; }
        """)
        self.btn_raise_all.clicked.connect(self._on_raise_all_windows_triggered)
        query_bar.addWidget(self.btn_raise_all)
        
        # [🚀 新增] 自动联动开关 (置顶右侧)，默认关闭，简写为 🔗联动
        self.check_auto_linkage = QCheckBox("🔗 联动")
        self.check_auto_linkage.setChecked(False)
        self.check_auto_linkage.setStyleSheet("""
            QCheckBox { color: #00FFCC; font-size: 11px; font-weight: bold; spacing: 5px; }
            QCheckBox::indicator { width: 14px; height: 14px; border-radius: 3px; border: 1px solid #555; background: #2C2C2E; }
            QCheckBox::indicator:checked { background: #00FFCC; border-color: #00FFCC; image: url(none); }
            QCheckBox:hover { color: white; }
        """)
        self.check_auto_linkage.stateChanged.connect(lambda state: self._on_auto_linkage_changed())
        query_bar.addWidget(self.check_auto_linkage)
        
        # 6.6 回放暂停/继续按钮 (默认隐藏)
        self.btn_pause = QPushButton("⏸ 暂停")
        self.btn_pause.setFixedWidth(70)
        self.btn_pause.setToolTip("暂停/继续录像回放")
        self.btn_pause.setStyleSheet("""
            QPushButton { background-color: #D35400; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
            QPushButton:hover { background-color: #E67E22; }
        """)
        self.btn_pause.clicked.connect(self._on_pause_triggered)
        self.btn_pause.setVisible(False)
        query_bar.addWidget(self.btn_pause)
        
        query_bar.addStretch()
        main_layout.addLayout(query_bar)
        
        center_layout = QHBoxLayout()
        center_layout.setSpacing(20)
        
        # [🚀 板块回溯] 饼图区域增加历史下拉菜单
        pie_container = QWidget()
        pie_vbox = QVBoxLayout(pie_container)
        pie_vbox.setContentsMargins(0, 0, 0, 0)
        pie_vbox.setSpacing(6)
        
        history_lay = QHBoxLayout()
        history_title = QLabel("🚀 板块回溯")
        history_title.setStyleSheet("color: #00FFCC; font-size: 11px; font-weight: bold;")
        history_lay.addWidget(history_title)
        
        self.combo_sector_history = QComboBox()
        self.combo_sector_history.setStyleSheet("""
            QComboBox { background-color: #2C2C2E; color: #FFF; border: 1px solid #444; border-radius: 4px; padding: 2px 8px; font-size: 11px; min-height: 24px; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background-color: #2C2C2E; color: #FFF; selection-background-color: #005BB7; outline: none; }
        """)
        self.combo_sector_history.currentIndexChanged.connect(self._on_history_combo_changed)
        history_lay.addWidget(self.combo_sector_history, stretch=1)
        
        self.btn_del_history = QPushButton("❌")
        self.btn_del_history.setFixedSize(24, 24)
        self.btn_del_history.setToolTip("删除选中回溯条目 (Delete History Item)")
        self.btn_del_history.setStyleSheet("background-color: #2C2C2E; color: #FF4444; border: 1px solid #444; border-radius: 4px; font-weight: bold;")
        self.btn_del_history.clicked.connect(self._on_delete_history_clicked)
        history_lay.addWidget(self.btn_del_history)

        pie_vbox.addLayout(history_lay)
        
        # [NEW] 🧬 SBC 基因报警实时统计卡片 (放在饼图上方，极其醒目)
        self.card_sbc_stats = QPushButton("🧬 实时基因报警: 0")
        self.card_sbc_stats.setFixedSize(160, 32)
        self.card_sbc_stats.setCursor(Qt.CursorShape.PointingHandCursor)
        self.card_sbc_stats.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.card_sbc_stats.setStyleSheet("""
            QPushButton { 
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4B0082, stop:1 #800080); 
                color: #00FFCC; border: 1px solid #FFD700; border-radius: 6px; 
                font-weight: bold; font-size: 11px; text-align: center;
            }
            QPushButton:hover { background: #9400D3; border: 1px solid white; color: white; }
        """)
        # 点击直接打开虚拟板块详情窗
        self.card_sbc_stats.clicked.connect(lambda: self._on_category_double_clicked("🔔 实时报警"))
        # 右键重置功能
        self.card_sbc_stats.customContextMenuRequested.connect(self._on_sbc_stats_context_menu)
        pie_vbox.addWidget(self.card_sbc_stats, alignment=Qt.AlignmentFlag.AlignCenter)
        
        self.pie_widget = RacingPieWidget()
        self.pie_widget.category_selected.connect(self._on_pie_filter)
        self.pie_widget.category_double_clicked.connect(self._on_category_double_clicked)
        pie_vbox.addWidget(self.pie_widget, stretch=1)
        
        center_layout.addWidget(pie_container, stretch=4)
        
        rank_frame = QFrame()
        rank_frame.setStyleSheet("background-color: #1C1C1E; border-radius: 12px;")
        rank_layout = QVBoxLayout(rank_frame)
        
        title_lbl = QLabel("🏆 当下领军个股 (Top 20)")
        title_lbl.setStyleSheet("font-size: 14px; font-weight: bold; color: #FFD700; padding: 10px;")
        rank_layout.addWidget(title_lbl)
        
        self.stock_table = EnhancedTableWidget(0, 9)
        self.stock_table.setHorizontalHeaderLabels(["代码", "名称", "结构分", "活跃", "涨幅", "起点", "DFF", "DFF2", "形态"])
        self.stock_table.setColumnHidden(8, True) # 默认隐藏
        if self.stock_table.horizontalHeaderItem(6):
            self.stock_table.horizontalHeaderItem(6).setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if self.stock_table.horizontalHeaderItem(7):
            self.stock_table.horizontalHeaderItem(7).setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header = self.stock_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setDefaultSectionSize(80) 
        header.setMinimumSectionSize(30)
        self.stock_table.setColumnWidth(0, 65)
        self.stock_table.setColumnWidth(1, 75)
        self.stock_table.setColumnWidth(6, 62)
        self.stock_table.setColumnWidth(7, 62)
        # self.stock_table.horizontalHeader().sectionResized.connect(self._save_ui_state) # 移动到 _init_ui 末尾，防止初始化时 AttributeError
        
        self.stock_table.setAlternatingRowColors(True)
        self.stock_table.setStyleSheet("""
            QTableWidget {
                background-color: #000000;
                alternate-background-color: #121214;
                gridline-color: #222;
                color: white;
                selection-background-color: #005BB7; 
                selection-color: white;
                outline: none;
            }
            QTableWidget::item:selected { background-color: #005BB7; }
            QHeaderView::section { padding: 4px; background-color: #2C2C2E; font-size: 11px; color: #BBB; }
        """ + GLOBAL_SCROLLBAR_STYLE)
        
        self.stock_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.stock_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.stock_table.setSortingEnabled(False)
        header.sectionClicked.connect(lambda idx: self._on_header_clicked("stock", idx))
        rank_layout.addWidget(self.stock_table)
        center_layout.addWidget(rank_frame, stretch=6)
        
        # [🚀 可调整高度] 引入垂直分栏器，让用户可以上下拖动调整板块视图高度
        self.main_splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter.setHandleWidth(4)
        self.main_splitter.setStyleSheet("QSplitter::handle { background: #333; }")
        
        center_container = QWidget()
        center_container.setLayout(center_layout)
        self.main_splitter.addWidget(center_container)
        
        bottom_frame = QFrame()
        # bottom_frame.setFixedHeight(220) # 取消定死高度
        bottom_frame.setStyleSheet("background-color: #1C1C1E; border-radius: 12px;")
        bottom_lay = QVBoxLayout(bottom_frame)
        
        sec_title_lay = QHBoxLayout()
        sec_title_lay.setContentsMargins(10, 5, 10, 5)
        
        sec_title = QLabel("🔥 最强板块赛道")
        sec_title.setStyleSheet("font-size: 14px; font-weight: bold; color: #00FFCC;")
        sec_title_lay.addWidget(sec_title)
        
        # [🚀 新增] 自动重置开关
        self.check_auto_reset = QCheckBox("重置")
        self.check_auto_reset.setChecked(True)
        self.check_auto_reset.setStyleSheet("""
            QCheckBox { color: #BBB; font-size: 11px; font-weight: bold; spacing: 5px; }
            QCheckBox::indicator { width: 14px; height: 14px; border-radius: 3px; border: 1px solid #555; background: #2C2C2E; }
            QCheckBox::indicator:checked { background: #00FFCC; border-color: #00FFCC; image: url(none); }
            QCheckBox:hover { color: white; }
        """)
        self.check_auto_reset.stateChanged.connect(lambda: self._trigger_save_ui())
        sec_title_lay.addWidget(self.check_auto_reset)
        
        sec_title_lay.addSpacing(10)

        # [🚀 新增] 龙头去重开关
        self.check_dedup_leader = QCheckBox("龙头")
        self.check_dedup_leader.setChecked(True)
        self.check_dedup_leader.setStyleSheet("""
            QCheckBox { color: #BBB; font-size: 11px; font-weight: bold; spacing: 5px; }
            QCheckBox::indicator { width: 14px; height: 14px; border-radius: 3px; border: 1px solid #555; background: #2C2C2E; }
            QCheckBox::indicator:checked { background: #00FFCC; border-color: #00FFCC; image: url(none); }
            QCheckBox:hover { color: white; }
        """)
        self.check_dedup_leader.stateChanged.connect(lambda: self._trigger_save_ui())
        sec_title_lay.addWidget(self.check_dedup_leader)
        
        sec_title_lay.addSpacing(10)
        
        # [🚀 历史起点滚动区域] 解决起点过多导致的显示问题
        self.history_scroll = QScrollArea()
        self.history_scroll.setWidgetResizable(True)
        self.history_scroll.setFixedHeight(42)
        self.history_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.history_scroll.setStyleSheet("background: transparent;")
        self.history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.history_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history_scroll.horizontalScrollBar().setStyleSheet(GLOBAL_SCROLLBAR_STYLE)
        
        history_container = QWidget()
        history_container.setStyleSheet("background: transparent;")
        self.history_layout = QHBoxLayout(history_container)
        self.history_layout.setContentsMargins(5, 2, 5, 2)
        self.history_layout.setSpacing(8)
        
        self.history_scroll.setWidget(history_container)
        sec_title_lay.addWidget(self.history_scroll, stretch=1)
        
        bottom_lay.addLayout(sec_title_lay)
        
        self.sector_table = EnhancedTableWidget(0, 9)
        self.sector_table.setHorizontalHeaderLabels(["板块名称", "强度得分", "涨跌", "领涨龙头", "龙头涨幅", "起点涨幅", "龙头DFF", "龙头DFF2", "联动详情"])
        s_header = self.sector_table.horizontalHeader()
        s_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # [🚀 实时持久化] 当列宽变动时，即时记录
        # self.sector_table.horizontalHeader().sectionResized.connect(self._save_ui_state) # 移动到 _init_ui 末尾
        
        self.sector_table.setAlternatingRowColors(True)
        self.sector_table.setStyleSheet("""
            QTableWidget {
                background-color: #000000;
                alternate-background-color: #121214;
                gridline-color: #222;
                color: white;
                selection-background-color: #005BB7; 
                selection-color: white;
                outline: none;
            }
            QTableWidget::item:selected { background-color: #005BB7; }
            QHeaderView::section { padding: 4px; background-color: #2C2C2E; font-size: 11px; color: #BBB; }
        """ + GLOBAL_SCROLLBAR_STYLE)
        
        self.sector_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.sector_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sector_table.setSortingEnabled(False)
        s_header.sectionClicked.connect(lambda idx: self._on_header_clicked("sector", idx))
        bottom_lay.addWidget(self.sector_table)
        self.main_splitter.addWidget(bottom_frame)
        
        # 设置默认比例 (7:3)
        self.main_splitter.setStretchFactor(0, 7)
        self.main_splitter.setStretchFactor(1, 3)
        
        main_layout.addWidget(self.main_splitter)

        self.stock_table.code_clicked.connect(self._on_stock_clicked)
        self.stock_table.code_double_clicked.connect(self._on_stock_double_clicked)
        
        self.stock_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        # [🚀 直出一层] 禁用基类默认菜单干扰
        self.stock_table._enable_default_menu = False
        self.stock_table.customContextMenuRequested.connect(self._on_stock_context_menu)
        
        self.stock_table.currentCellChanged.connect(self._on_stock_key_nav)

        self.sector_table.cellDoubleClicked.connect(self._on_sector_double_clicked)
        self.sector_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        
        # [🚀 直出一层] 禁用基类默认菜单干扰
        self.sector_table._enable_default_menu = False
        self.sector_table.customContextMenuRequested.connect(self._on_sector_context_menu)

        self.sector_table.currentCellChanged.connect(
            lambda r, c, pr, pc: self._on_sector_clicked(r, c)
        )
        
        # [🚀 最终关联] 确保所有组件初始化完成后才开启持久化监听
        # self._ui_ready = True # [🚀 修复] 严禁在此处设为 True，必须在 _restore_ui_state 完成后由 finally 块统一解除，防止空表覆盖配置

    # =========================================================================
    # 🔍 宏观查询 (Macro Query) 核心逻辑
    # =========================================================================

    def _on_query_triggered(self):
        """执行宏观查询 (Stage 1 Filtering)"""
        # [🚀 修复] 优先判断文本是否为空。如果输入框已清空，则必须立即解除过滤，不论 userData 中是否存在旧值
        curr_text = self.query_input.currentText().strip()
        if not curr_text:
            query = ""
        else:
            # 优先从 userData 获取原始查询语句，兼容 "备注 | 查询" 格式
            query = self.query_input.currentData()
            if query is None or not isinstance(query, str):
                query = curr_text
            
            # [🚀 修复] 无论来自 data 还是 text，都必须剥离显示用的 [Hit: N] 标签，否则引擎报错 (NameError: Hit)
            if query and ' [Hit:' in query:
                query = query.split(' [Hit:')[0].strip()
            
        # [🚀 修复] 兼容多种复合标签格式： "备注 | 逻辑" (来自 history 加载) 或 "备注 (逻辑)"
        if ' | ' in query:
            parts = query.split(' | ', 1)
            p1, p2 = parts[0].strip(), parts[1].strip()
            # 校验右侧是否为逻辑表达式：含操作符或关键词
            if any(op in p2.lower() for op in ['>', '<', '=', '&', '|', 'and', 'or', 'close', 'pct', 'score']):
                query = p2
        elif '(' in query and query.endswith(')'):
            m = _RE_QUERY_BRACKET.match(query)
            if m:
                p1, p2 = m.groups()
                # 判定为 UI 标签格式：左侧含中文/符号，右侧含逻辑符
                if _RE_CHINESE_COND.search(p1) and any(op in p2.lower() for op in ['>', '<', '=', '&', '|', 'and', 'or', 'close', 'pct', 'score']):
                    query = p2.strip()
        
        if not query:
            self._reset_macro_filter()
        else:
            # [MOD] 宏搜索采用“只读模式”，不再自动写入历史库
            self._run_macro_query_internal(query)

        # 触发全局刷新
        self._last_ui_update_ts = 0   # [FIX] 强制绕过 100ms 节流限制
        self._last_data_version = -1  # [FIX] 强制重置数据版本缓存，确保查询后立即触发重绘
        self.update_visuals()
        
        # [NEW] 立即强制刷新所有已打开的详情窗口，确保全数据过滤即时生效
        for dlg in getattr(self, '_detail_dialogs', {}).values():
            try:
                if not dlg.isHidden() and hasattr(dlg, 'refresh_data'):
                    setattr(dlg, '_dirty', True)
                    dlg.refresh_data()
            except: pass
        
        # 强制将光标移至最前
        if self.query_input.lineEdit():
            self.query_input.lineEdit().setCursorPosition(0)

    def _on_query_clear_clicked(self):
        """清空查询条件，恢复默认视图"""
        self.query_input.setCurrentIndex(-1) # [🚀 修复] 彻底清除当前选中的历史项数据引用
        self.query_input.setEditText("")
        self._reset_macro_filter()
        self._on_query_triggered()

    def _reset_macro_filter(self):
        """彻底恢复全量数据视图（唯一可信入口）"""
        # 1. 状态清空
        self._is_macro_active = False
        self._macro_query_str = ""
        self._macro_filtered_codes = []
        self._macro_filtered_codes_set = set()
        
        # 2. UI状态清空 (Pie Widget & Label)
        if hasattr(self, 'pie_widget'):
            self.pie_widget.selected_category = None
            # 如果饼图有内部缓存也一并清除
            if hasattr(self.pie_widget, 'clear_cache'):
                self.pie_widget.clear_cache()
            
        if hasattr(self, 'status_lbl'):
            self.status_lbl.setText("🔍 宏过滤已解除 (显示全量)")
            self.status_lbl.setStyleSheet("color: #888888;")

        # 3. 强制刷新版本，绕过节流限制
        self._last_data_version = -1
        self._last_ui_update_ts = 0
        
        # 4. 强制恢复基准标记
        self._force_full_view = True
        
        logger.info("🔍 [RacingPanel] 宏过滤已重置，全量数据视图强制恢复")

    def _run_macro_query_internal(self, query: str, is_auto_refresh: bool = False):
        """核心查询逻辑：根据 query 计算匹配个股代码池"""
        self._is_macro_active = True
        self._macro_query_str = query
        try:
            # 1. 寻找数据源 (df_all) 与线程锁
            df_src, df_lock = _get_df_all_and_lock_cascading(self)
            if df_src is not None:
                if df_lock is not None:
                    with df_lock:
                        df = df_src.copy()
                else:
                    df = df_src.copy()
            else:
                df = None
            
            # [🚀 核心增强] 动态行情同步逻辑
            if df is not None and not df.empty and self.detector and self.detector._tick_series:
                is_simulation = getattr(self.detector, 'simulation_mode', False)
                with self.detector._lock:
                    updates = {}
                    for c in df.index:
                        ts = self.detector._tick_series.get(c)
                        if not ts: continue
                        
                        # 核心分值 (无论实盘还是回测，df_all 都没有这些列，必须同步)
                        updates[c] = {
                            'score': ts.score,
                            'momentum': ts.momentum_score,
                            'vol_ratio': ts.vol_ratio,
                            'ratio': ts.vol_ratio,
                            'pct_diff': ts.pct_diff
                        }
                        
                        # 仿真/回测模式：df_all 是静态的，必须同步所有行情字段
                        if is_simulation:
                            updates[c].update({
                                'pct': ts.current_pct,
                                'percent': ts.current_pct,
                                'close': ts.current_price,
                                'now': ts.current_price,
                                'lastp0d': ts.current_price, # [FIX] 对齐逻辑引擎别名
                                'trade': ts.current_price,
                                'price': ts.current_price,
                                'open': ts.open_price
                            })
                            # [🚀 核心修正] 仅在 DataFrame 列缺失时才进行安全兜底填充，绝对不覆盖已有历史多日涨幅，确保过滤不丢失数据
                            for col_name in ['per1d', 'per2d', 'per3d']:
                                if col_name not in df.columns:
                                    updates[c][col_name] = ts.current_pct
                        # 实盘模式：行情字段 (pct, open, close) 由主程序 Pump 维护，此处不予覆盖以保一致性
                    
                    if updates:
                        # [🚀 性能优化] 仅在必要时转换为 DataFrame 批量更新
                        up_df = pd.DataFrame.from_dict(updates, orient='index')
                        # [🚀 核心防错与加速] 预先将 up_df 的索引对齐到 df 的索引，消除赋值时 pandas 内部隐式对齐引发的 blockmanager 错位风险
                        up_df = up_df.reindex(df.index)
                        for col in up_df.columns:
                            df[col] = up_df[col]
                        
                        if not is_auto_refresh:
                            mode_str = "Replay" if is_simulation else "Live"
                            logger.debug(f"🧬 [RacingPanel] Macro sync ({mode_str}): Updated {len(updates)} stocks.")
            
            # [🚀 核心补齐] 录像回放 (Replay) 模式适配：如果 df_all 为空，则从当前 detector._tick_series 动态构建 df
            if (df is None or df.empty) and self.detector and self.detector._tick_series:
                data_rows = []
                with self.detector._lock:
                    for ts in self.detector._tick_series.values():
                        data_rows.append({
                            'code': ts.code, 'name': ts.name, 
                            'close': ts.current_price, 'now': ts.current_price, 
                            'pct': ts.current_pct, 'nclose': ts.last_close,
                            'score': ts.score, 'momentum': ts.momentum_score,
                            'dff': ts.dff, 'pct_diff': ts.pct_diff,
                            'vol_ratio': ts.vol_ratio, 'volume': ts.total_vol,
                            'category': ts.category
                        })
                if data_rows:
                    df = pd.DataFrame(data_rows).set_index('code')

            if df is None or df.empty:
                self._macro_filtered_codes = []
                self._macro_filtered_codes_set = set()
                if not is_auto_refresh:
                    logger.warning("🔭 [RacingPanel] 等待首轮完整行情到达后即可查询...")
                return

            # 2. 执行查询引擎逻辑
            if query_engine:
                res = query_engine.execute(df, query)
            else:
                try:
                    res = df.query(query)
                except Exception as e:
                    # [🚀 鲁棒兜底] 如果逻辑查询失败 (如 NameError: name '反包' is not defined)，
                    # 则尝试作为“关键字”进行模糊匹配 (代码/名称/板块)
                    query_clean = query.strip()
                    if query_clean:
                        # 避免正则表达式特殊字符引发崩溃
                        # 构建模糊匹配逻辑：代码前缀、名称包含、板块包含 (使用 regex=False，免除特殊字符/括号过滤失败问题)
                        mask = (df.index.astype(str).str.contains(query_clean, case=False, regex=False, na=False)) | \
                               (df['name'].astype(str).str.contains(query_clean, case=False, regex=False, na=False))
                        
                        if 'category' in df.columns:
                            mask |= df['category'].astype(str).str.contains(query_clean, case=False, regex=False, na=False)
                            
                        res = df[mask]
                        if not is_auto_refresh:
                            logger.info(f"🔎 [RacingPanel] 逻辑查询失败，已切换至关键字模糊匹配: '{query_clean}'")
                    else:
                        raise e
            
            if isinstance(res, pd.DataFrame):
                self._macro_filtered_codes = res.index.tolist()
                # [🚀 性能优化] 转化为 set 供详情窗高频过滤使用 (O(1))
                self._macro_filtered_codes_set = { _RE_NON_DIGIT.sub('', str(c)).zfill(6)[-6:] for c in self._macro_filtered_codes }
            else:
                self._macro_filtered_codes = []
                self._macro_filtered_codes_set = set()
            
            if not is_auto_refresh:
                logger.info(f"🎯 [RacingPanel] 宏查询匹配到 {len(self._macro_filtered_codes)} 只个股")
                
        except Exception as e:
            logger.error(f"❌ [RacingPanel] Macro query failed: {e}")
            self._macro_filtered_codes = []

    def _on_query_test_triggered(self):
        """测试指定代码或全局数据，计算下拉菜单中各历史条件的命中数量 (🧪测试 按钮专用)"""
        # 1. 寻找数据源 (df_all) 与线程锁
        df_src, df_lock = _get_df_all_and_lock_cascading(self)
        if df_src is None or df_src.empty:
            return

        if df_lock is not None:
            with df_lock:
                df_code = df_src.copy()
        else:
            df_code = df_src.copy()
        
        # 2. 动态行情与元数据深度同步
        if self.detector and self.detector._tick_series:
            with self.detector._lock:
                updates = {}
                for c in df_code.index:
                    ts = self.detector._tick_series.get(c)
                    if not ts: continue
                    updates[c] = {
                        'score': ts.score,
                        'momentum': ts.momentum_score,
                        'vol_ratio': ts.vol_ratio,
                        'ratio': ts.vol_ratio,
                        'pct_diff': ts.pct_diff,
                        'pct': ts.current_pct,
                        'percent': ts.current_pct,
                        'close': ts.current_price,
                        'now': ts.current_price,
                        'lastp0d': ts.current_price,
                        'trade': ts.current_price,
                        'price': ts.current_price,
                        'open': ts.open_price,
                        'lastp1d': ts.last_close,
                        'pre_close': ts.last_close,
                        'nclose': ts.last_close,
                        'lasth1d': ts.last_high,
                        'lasth': ts.last_high,
                        'lastl1d': ts.last_low,
                        'lastl': ts.last_low,
                        'nlow': ts.last_low,
                        'high': ts.high_day,
                        'low': ts.low_day,
                        'ma20d': ts.ma20,
                        'ma60d': ts.ma60,
                        'category': ts.category,
                        'name': ts.name,
                        'lastdu': ts.lastdu,
                        'lastdu4': ts.lastdu4,
                        'ral': ts.ral,
                        'dff': ts.dff,
                        'vol': ts.total_vol,
                        'volume': ts.vol_ratio,
                        'lvol': ts.lvol,
                        'last6vol': ts.last6vol,
                        'top0': ts.top0,
                        'top15': ts.top15,
                        'cycle_stage': ts.cycle_stage
                    }
                    # [🚀 核心兜底] 仅在 DataFrame 列缺失时才安全补齐，严禁覆盖历史值
                    for col_name in ['per1d', 'per2d', 'per3d']:
                        if col_name not in df_code.columns:
                            updates[c][col_name] = ts.current_pct
                if updates:
                    up_df = pd.DataFrame.from_dict(updates, orient='index')
                    # [🚀 核心防错与加速] 预先将 up_df 的索引对齐到 df_code 的索引，消除赋值时 pandas 内部隐式对齐引发的 blockmanager 错位风险
                    up_df = up_df.reindex(df_code.index)
                    for col in up_df.columns:
                        df_code[col] = up_df[col]

        # 3. 确定测试目标个股
        code = self.query_input.currentText().strip()
        if ' | ' in code:
            code = code.split(' | ')[1].strip()
        elif '(' in code and code.endswith(')'):
            m = _RE_QUERY_BRACKET.match(code)
            if m: code = m.group(2).strip()

        if ' [Hit:' in code:
            code = code.split(' [Hit:')[0].strip()

        is_single_stock = False
        if code.isdigit() and len(code) == 6:
            if code in df_code.index:
                df_code = df_code.loc[[code]]
                is_single_stock = True
            else:
                try:
                    toast_message(self, f"未找到代码 {code}")
                except: pass
                return

        from query_engine_util import query_engine
        
        # 4. 遍历下拉框中的所有历史条件，更新其在全量数据中的命中数量 (保留原有的测试反馈)
        self.query_input.blockSignals(True)
        try:
            for i in range(self.query_input.count()):
                query_item = self.query_input.itemText(i)
                query_data = self.query_input.itemData(i)
                
                query = query_data if query_data else query_item
                if query and ' [Hit:' in query:
                    query = query.split(' [Hit:')[0].strip()
                
                query_display = query_item
                if ' [Hit:' in query_display:
                    query_display = query_display.split(' [Hit:')[0]
                
                real_query = query
                if ' | ' in real_query:
                    parts = real_query.split(' | ', 1)
                    if any(op in parts[1].lower() for op in ['>', '<', '=', '&', '|', 'and', 'or', 'close', 'pct', 'score']):
                        real_query = parts[1]
                
                hit_count = 0
                if real_query:
                    try:
                        res = query_engine.execute(df_code, real_query)
                        if res is not None and not res.empty:
                            hit_count = len(res)
                    except Exception:
                        pass
                
                # 更新显示文本
                hit_str = f"[{hit_count}]" if is_single_stock else str(hit_count)
                new_text = f"{query_display} [Hit: {hit_str}]"
                self.query_input.setItemText(i, new_text)
                self.query_input.setItemData(i, query_data, Qt.ItemDataRole.UserRole)
                
            try:
                if is_single_stock:
                    toast_message(self, f"✅ 已测试代码 {code}，请下拉菜单查看各条件的命中情况")
                else:
                    toast_message(self, "✅ 全量策略命中数计算完成，请下拉菜单查看")
            except: pass
            
        finally:
            self.query_input.blockSignals(False)
            
        logger.info(f"🧪 [RacingPanel] Test query completed. Single_stock={is_single_stock}")

    def _on_raise_all_windows_triggered(self):
        """[🚀 统一置顶] 一键将主窗口及所有打开的赛马子窗口带到最前方显示"""
        try:
            # 1. 激活并升起主窗口
            self.show()
            self.raise_()
            self.activateWindow()
            
            # 2. 依次激活并升起所有打开的子窗口
            raised_count = 0
            for dlg_key, dlg in list(self._detail_dialogs.items()):
                try:
                    if dlg and dlg.isVisible():
                        dlg.show()
                        dlg.raise_()
                        dlg.activateWindow()
                        raised_count += 1
                except:
                    pass
            
            # 3. 气泡提示
            if raised_count > 0:
                toast_message(self, f"📌 已统一置顶主窗口及 {raised_count} 个子窗口")
            else:
                toast_message(self, "📌 已前置主窗口 (当前无打开的子窗口)")
        except Exception as e:
            traceback.print_exc()

    def _on_code_check_triggered(self, target_code=None):
        """对选定个股或随机个股调出 check_code 详检分析报告 (🔍详检 按钮专用)"""
        # 1. 寻找数据源 (df_all) 与线程锁
        df_src, df_lock = _get_df_all_and_lock_cascading(self)
        if df_src is None or df_src.empty:
            return

        if df_lock is not None:
            with df_lock:
                df_code = df_src.copy()
        else:
            df_code = df_src.copy()
        
        # 2. 动态行情与元数据深度同步 (彻底补齐所有字段，消除 "少col" 的隐患)
        if self.detector and self.detector._tick_series:
            with self.detector._lock:
                updates = {}
                for c in df_code.index:
                    ts = self.detector._tick_series.get(c)
                    if not ts: continue
                    updates[c] = {
                        'score': ts.score,
                        'momentum': ts.momentum_score,
                        'vol_ratio': ts.vol_ratio,
                        'ratio': ts.vol_ratio,
                        'pct_diff': ts.pct_diff,
                        'pct': ts.current_pct,
                        'percent': ts.current_pct,
                        'close': ts.current_price,
                        'now': ts.current_price,
                        'lastp0d': ts.current_price,
                        'trade': ts.current_price,
                        'price': ts.current_price,
                        'open': ts.open_price,
                        'lastp1d': ts.last_close,
                        'pre_close': ts.last_close,
                        'nclose': ts.last_close,
                        'lasth1d': ts.last_high,
                        'lasth': ts.last_high,
                        'lastl1d': ts.last_low,
                        'lastl': ts.last_low,
                        'nlow': ts.last_low,
                        'high': ts.high_day,
                        'low': ts.low_day,
                        'ma20d': ts.ma20,
                        'ma60d': ts.ma60,
                        'category': ts.category,
                        'name': ts.name,
                        'lastdu': ts.lastdu,
                        'lastdu4': ts.lastdu4,
                        'ral': ts.ral,
                        'dff': ts.dff,
                        'vol': ts.total_vol,
                        'volume': ts.vol_ratio,
                        'lvol': ts.lvol,
                        'last6vol': ts.last6vol,
                        'top0': ts.top0,
                        'top15': ts.top15,
                        'cycle_stage': ts.cycle_stage
                    }
                    # [🚀 核心兜底] 仅在 DataFrame 列缺失时才安全补齐，严禁覆盖历史值
                    for col_name in ['per1d', 'per2d', 'per3d']:
                        if col_name not in df_code.columns:
                            updates[c][col_name] = ts.current_pct
                if updates:
                    up_df = pd.DataFrame.from_dict(updates, orient='index')
                    # [🚀 核心防错与加速] 预先将 up_df 的索引对齐到 df_code 的索引，消除赋值时 pandas 内部隐式对齐引发 of blockmanager 错位风险
                    up_df = up_df.reindex(df_code.index)
                    for col in up_df.columns:
                        df_code[col] = up_df[col]

        # 3. 确定查询表达式与目标个股
        input_text = self.query_input.currentText().strip()
        clean_text = input_text
        if ' | ' in clean_text:
            clean_text = clean_text.split(' | ')[1].strip()
        elif '(' in clean_text and clean_text.endswith(')'):
            m = _RE_QUERY_BRACKET.match(clean_text)
            if m: clean_text = m.group(2).strip()

        if ' [Hit:' in clean_text:
            clean_text = clean_text.split(' [Hit:')[0].strip()

        stock_code = ""
        query_expr = ""

        if target_code:
            stock_code = target_code
            query_expr = self._macro_query_str or ""
        elif clean_text.isdigit() and len(clean_text) == 6:
            # 输入的是个股代码
            stock_code = clean_text
            query_expr = self._macro_query_str or ""
        else:
            # 输入的是查询条件
            query_expr = clean_text
            selected_row = self.stock_table.currentRow()
            if selected_row >= 0:
                item = self.stock_table.item(selected_row, 0)
                if item:
                    stock_code = item.text()
            if not stock_code and hasattr(self, '_select_code') and self._select_code:
                stock_code = self._select_code

            # 若没有代码，则随机选择一个
            if not stock_code or stock_code not in df_code.index:
                import random
                valid_codes = [c for c in df_code.index if len(str(c)) == 6 and str(c).isdigit()]
                if valid_codes:
                    stock_code = random.choice(valid_codes)
                    try:
                        toast_message(self, f"🎲 未选定个股，已随机选择 {stock_code} ({df_code.at[stock_code, 'name'] if 'name' in df_code.columns else ''}) 进行详检")
                    except: pass

        # 4. 调出详检报告
        if stock_code and query_expr:
            try:
                from stock_logic_utils import check_code
                ma = getattr(self, 'main_app', None)
                if ma and hasattr(ma, 'tk_dispatch_queue'):
                    # 派发到 Tkinter 主线程队列执行，消除在 PyQt 线程直接实例化 Tk 带来的 GIL 崩溃隐患
                    ma.tk_dispatch_queue.put(
                        lambda: check_code(df_code, stock_code, [{"expr": query_expr}], parent=ma)
                    )
                else:
                    check_code(df_code, stock_code, [{"expr": query_expr}], parent=None)
                try:
                    toast_message(self, f"✅ 已成功调起 {stock_code} 的 🔍详检报告")
                except: pass
            except Exception as e:
                logger.error(f"❌ [RacingPanel] check_code 报告调起失败: {e}\n{traceback.format_exc()}")

    def _on_pause_triggered(self):
        """处理录像回放暂停/继续"""
        worker = getattr(self, 'replay_worker', None)
        if not worker:
            return
        if getattr(worker, 'is_paused', False):
            worker.is_paused = False
            self.btn_pause.setText("⏸ 暂停")
            self.btn_pause.setStyleSheet("""
                QPushButton { background-color: #D35400; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
                QPushButton:hover { background-color: #E67E22; }
            """)
        else:
            worker.is_paused = True
            self.btn_pause.setText("▶ 继续")
            self.btn_pause.setStyleSheet("""
                QPushButton { background-color: #2980B9; color: white; border-radius: 4px; padding: 4px 8px; font-weight: bold; }
                QPushButton:hover { background-color: #3498DB; }
            """)

    def _on_history_group_changed(self):
        """当历史分组切换时，加载新的查询列表并自动执行第一项"""
        # [NEW] 切换分组时开启 auto_execute，实现“切换即刷新”
        self._load_current_history_to_combo_with_tip(auto_execute=True)
        self._trigger_save_ui()

    def _load_current_history_to_combo_with_tip(self, auto_execute=False):
        """加载历史查询记录 (只读模式)
           auto_execute: 是否在加载后自动执行第一条记录 (用于切换分组场景)
        """
        if not hasattr(self, 'history_selector'): return
        group = self.history_selector.currentText()
        
        curr_text = self.query_input.currentText()
        self.query_input.blockSignals(True)
        try:
            self.query_input.clear()
            if os.path.exists(SEARCH_HISTORY_FILE):
                with open(SEARCH_HISTORY_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                group_data = data.get(group, [])
                
                # [FIX] 增加排序：确保时间戳最前的记录优先显示
                if isinstance(group_data, list):
                    # 按 ts 降序排序
                    group_data = sorted(group_data, key=lambda x: x.get('ts', 0) if isinstance(x, dict) else 0, reverse=True)
                    for item in group_data:
                        if isinstance(item, dict):
                            q = item.get("query", "")
                            note = item.get("note", "")
                            if q:
                                # [NEW] 格式调整：备注优先且更醒目
                                display_text = f"{note}  |  {q}" if note else q
                                self.query_input.addItem(display_text, q)
                        elif isinstance(item, str):
                            self.query_input.addItem(item, item)
                elif isinstance(group_data, dict):
                    items = sorted(group_data.items(), key=lambda x: x[1].get('ts', 0), reverse=True)
                    for q, info in items:
                        note = info.get('note', '')
                        display_text = f"{note} ({q})" if note else q
                        self.query_input.addItem(display_text, q)
                        
            # [MOD] 逻辑差异化处理
            if curr_text:
                # 如果用户当前有输入，优先保留输入，不自动执行
                self.query_input.setEditText(curr_text)
            elif auto_execute and self.query_input.count() > 0:
                # [NEW] 切换分组场景：自动加载第一条并触发查询
                self.query_input.setCurrentIndex(0)
                self.query_input.blockSignals(False) # 执行前提前解除阻塞
                # [🚀 修复] 切换分组时强制重置宏过滤状态位，防止旧状态干扰
                self._on_query_triggered()
                return # 已处理完
            else:
                # 刷新场景：保持空状态
                self.query_input.setCurrentIndex(-1)
                if self.query_input.lineEdit():
                    self.query_input.lineEdit().clear()
                    
        except Exception as e:
            logger.error(f"Load history failed: {e}")
        finally:
            if self.query_input.signalsBlocked():
                self.query_input.blockSignals(False)
            
            # [🚀 新增] 刷新或加载完毕后，自动执行命中测试
            if not auto_execute:
                QTimer.singleShot(50, self._on_query_test_triggered)

    # [READ-ONLY] 已移除右键菜单、删除项方法及事件过滤器


    def _on_pie_filter(self, category):
        if category == "ALL":
            self.pie_widget.selected_category = None
        else:
            self.pie_widget.selected_category = category
        self.update_visuals()

    def _on_category_double_clicked(self, category):
        # [🚀 置顶去重] 如果已打开，则置顶
        dlg_key = f"category:{category}"
        if dlg_key in self._detail_dialogs:
            dlg = self._detail_dialogs[dlg_key]
            try:
                dlg.show(); dlg.raise_(); dlg.activateWindow()
                return
            except: pass
            
        # [🚀 深度优化] parent 设为 None 避免样式干扰
        dialog = CategoryDetailDialog(category, self.detector, self._execute_linkage, parent=self)
        # [NEW] 实时同步全局形态详情开关
        if hasattr(self, '_global_show_reason') and hasattr(dialog, 'apply_show_reason_manual'):
            dialog._show_reason = self._global_show_reason # 先设置，防止 _init_ui 之后状态不统一
            dialog.apply_show_reason_manual(self._global_show_reason)

        dialog.finished.connect(lambda: self._detail_dialogs.pop(dlg_key, None))
        # [🚀 极速联动] 挂载主面板刷新信号
        self.data_updated.connect(dialog.refresh_data)
        self._detail_dialogs[dlg_key] = dialog
        dialog.show()

    def _on_stock_clicked(self, code, name):
        self._execute_linkage(code, name)

    def _on_stock_double_clicked(self, code, name):
        self._execute_linkage(code, name, source="racing_double_click")

    def _on_stock_key_nav(self, row, col, prev_row, prev_col):
        """处理个股表键盘导航联动"""
        if row < 0 or row == prev_row: return
        code_item = self.stock_table.item(row, 0)
        name_item = self.stock_table.item(row, 1)
        if code_item and name_item:
            self._on_stock_clicked(code_item.text(), name_item.text())

    @property
    def favorite_sectors(self) -> set:
        """直接从 GlobalFavoriteManager 单例读取，无需中转竞价面板。"""
        from global_favorites import GlobalFavoriteManager
        return GlobalFavoriteManager().get_favorite_sectors()

    @property
    def favorite_stocks(self) -> set:
        """直接从 GlobalFavoriteManager 单例读取，无需中转竞价面板。"""
        from global_favorites import GlobalFavoriteManager
        return GlobalFavoriteManager().get_favorite_stocks()

    def _on_favorites_changed(self):
        """GlobalFavoriteManager 回调：跨线程安全派发到 Qt 主线程刷新 UI。"""
        QTimer.singleShot(0, self.update_visuals)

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

    def _toggle_favorite_stock(self, code: str):
        """切换个股重点关注状态，通过 GlobalFavoriteManager 原子更新并广播。"""
        clean_code = code.replace("⭐ ", "").replace("⚡", "").replace("🔔", "").strip()
        from ats.ui.favorite_actions import submit_favorite_action
        def _report(_owner, result, error):
            if error is not None:
                logger.warning("Favorite toggle failed for %s: %s", clean_code, error)
                return
            action = result.get("status")
            logger.info(f"{'⭐ 设为' if action == 'added' else '❌ 取消'}重点个股: {clean_code}")
            if hasattr(_owner, "_on_favorites_changed"):
                _owner._on_favorites_changed()
        submit_favorite_action(self, "toggle_favorite_stock_result", clean_code, on_complete=_report)

    def _toggle_favorite_sector(self, sector_name: str):
        """切换板块重点关注状态，通过 GlobalFavoriteManager 原子更新并广播。"""
        clean_sector = sector_name.replace("⭐ ", "").strip()
        from ats.ui.favorite_actions import submit_favorite_action
        def _report(_owner, result, error):
            if error is not None:
                logger.warning("Favorite sector toggle failed for %s: %s", clean_sector, error)
                return
            action = result.get("status")
            logger.info(f"{'⭐ 设为' if action == 'added' else '❌ 取消'}重点板块: {clean_sector}")
            if hasattr(_owner, "_on_favorites_changed"):
                _owner._on_favorites_changed()
        submit_favorite_action(self, "toggle_favorite_sector_result", clean_sector, on_complete=_report)

    def _on_stock_context_menu(self, pos):
        """个股表右键菜单"""
        item = self.stock_table.itemAt(pos)
        if not item: return
        row = item.row()
        code = self.stock_table.item(row, 0).text()
        name = self.stock_table.item(row, 1).text()
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #005BB7; }")
        
        # [NEW] 重点关注个股切换支持
        clean_code = code.replace("⭐ ", "").replace("⚡", "").replace("🔔", "").strip()
        fav_stocks = self.favorite_stocks
        if clean_code in fav_stocks:
            act_fav = menu.addAction("❌ 取消重点个股")
        else:
            act_fav = menu.addAction("⭐ 设为重点个股")
        act_fav.triggered.connect(lambda: self._toggle_favorite_stock(clean_code))
        
        menu.addSeparator()
        
        act_viz = menu.addAction(f"📊 联动可视化 ({name})")
        act_viz.triggered.connect(lambda: self._execute_linkage(code, name, source="racing_context_viz"))

        act_check = menu.addAction(f"🔍 详检个股报告 ({name})")
        act_check.triggered.connect(lambda: self._on_code_check_triggered(target_code=code))

        act_sector = menu.addAction(f"🚀 关联最强板块详情")
        act_sector.triggered.connect(lambda: self._show_strongest_sector(code))

        menu.addSeparator()
        
        # DNA 审计支持
        selected_rows = sorted(list(set([it.row() for it in self.stock_table.selectedItems()])))
        title_dna = f"🚀 执行 DNA 审计 ({len(selected_rows)}只...)" if len(selected_rows) > 1 else f"🚀 执行 DNA 审计 ({name})"
        act_dna = menu.addAction(title_dna)
        act_dna.triggered.connect(self._run_dna_audit_batch)

        menu.addSeparator()
        
        # [🚀 全局重置] 用户明确要求：重置活跃是全局重置，不是针对单个
        act_reset = menu.addAction("🔄 重置全局活跃")
        act_reset.triggered.connect(self._reset_stock_active)
        
        menu.addSeparator()
        # 🚀 [NEW] tk_dispatch_queue 语音预警与推送逻辑 (避开 GIL)
        ma = getattr(self, 'main_app', None)
        if ma and hasattr(ma, 'tk_dispatch_queue'):
            clean_name = name.replace("🔔", "").replace("⭐ ", "").replace("⚡", "").strip()
            menu.addAction("🔔 加入语音预警", lambda c=code, n=clean_name: ma.tk_dispatch_queue.put(
                lambda: ma.add_voice_monitor_dialog(c, n) if hasattr(ma, 'add_voice_monitor_dialog') else None
            ))
            menu.addAction("🚀 发送到关联软件", lambda c=code: ma.tk_dispatch_queue.put(
                lambda: ma.original_push_logic(c) if hasattr(ma, 'original_push_logic') else None
            ))
            menu.addSeparator()
            
        act_copy = menu.addAction("📋 复制代码")
        act_copy.triggered.connect(lambda: QApplication.clipboard().setText(code))
        
        menu.exec(self.stock_table.viewport().mapToGlobal(pos))

    def _reset_stock_active(self, selected_rows: list):
        """[NEW] 手动重置选中个股的活跃计数"""
        if not hasattr(self, 'detector') or not self.detector:
            return
            
        codes = []
        for r in selected_rows:
            c_item = self.stock_table.item(r, 0)
            if c_item:
                c = str(c_item.text()).strip()
                c = _RE_NON_DIGIT.sub('', c)
                if len(c) < 6 and c.isdigit(): c = c.zfill(6)
                if c and len(c) == 6:
                    codes.append(c)
        
        if codes:
            self.detector.reset_stock_active(codes)
            logger.info(f"🔄 [RacingPanel] 用户手动重置了 {len(codes)} 只个股 of active counts")
            # 立即触发一次 UI 刷新
            self.update_visuals()

    def _on_sector_context_menu(self, pos):
        """板块表右键菜单"""
        item = self.sector_table.itemAt(pos)
        if not item: return
        row = item.row()
        
        sec_name_item = self.sector_table.item(row, 0)
        if not sec_name_item: return
        sector_name = sec_name_item.data(Qt.ItemDataRole.UserRole)
        if not sector_name:
            sector_name = sec_name_item.text().replace("⭐ ", "").strip()
        if not sector_name: return
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #005BB7; }")
        
        # [NEW] 重点关注板块切换支持
        clean_sector = sector_name.replace("⭐ ", "").strip()
        fav_sectors = self.favorite_sectors
        if clean_sector in fav_sectors:
            act_fav = menu.addAction("❌ 取消重点板块")
        else:
            act_fav = menu.addAction("⭐ 设为重点板块")
        act_fav.triggered.connect(lambda: self._toggle_favorite_sector(clean_sector))
        
        # Check if leader info is available
        leader_item = self.sector_table.item(row, 3)
        if leader_item:
            text = leader_item.text()
            match = _RE_BRACKET_CODE.search(text)
            if match:
                code = match.group(1)
                name = text.split("(")[0].strip()
                
                menu.addSeparator()
                
                act_viz = menu.addAction(f"📊 联动可视化 (龙头: {name})")
                act_viz.triggered.connect(lambda: self._execute_linkage(code, name, source="racing_sector_context_viz"))
                
                # 🚀 [NEW] tk_dispatch_queue 语音预警与推送逻辑 (避开 GIL)
                ma = getattr(self, 'main_app', None)
                if ma and hasattr(ma, 'tk_dispatch_queue'):
                    menu.addSeparator()
                    clean_name = name.replace("🔔", "").replace("⭐ ", "").replace("⚡", "").strip()
                    menu.addAction("🔔 加入语音预警", lambda c=code, n=clean_name: ma.tk_dispatch_queue.put(
                        lambda: ma.add_voice_monitor_dialog(c, n) if hasattr(ma, 'add_voice_monitor_dialog') else None
                    ))
                    menu.addAction("🚀 发送到关联软件", lambda c=code: ma.tk_dispatch_queue.put(
                        lambda: ma.original_push_logic(c) if hasattr(ma, 'original_push_logic') else None
                    ))
        
        menu.exec(self.sector_table.viewport().mapToGlobal(pos))

    def keyPressEvent(self, event):
        """支持 Enter 键快速触发联动"""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.stock_table.hasFocus():
                row = self.stock_table.currentRow()
                if row >= 0:
                    code = self.stock_table.item(row, 0).text()
                    name = self.stock_table.item(row, 1).text()
                    self._execute_linkage(code, name, source="racing_key_enter")
                    return
            elif self.sector_table.hasFocus():
                row = self.sector_table.currentRow()
                if row >= 0:
                    self._on_sector_clicked(row, 0)
                    return
        super().keyPressEvent(event)

    def _on_sector_clicked(self, row, col):
        """单击联动板块龙头"""
        item = self.sector_table.item(row, 3)
        if item:
            text = item.text()
            match = _RE_BRACKET_CODE.search(text)
            if match:
                code = match.group(1)
                name = text.split("(")[0].strip()
                self._execute_linkage(code, name, source="racing_sector_link")

    def _on_sector_double_clicked(self, row, col):
        """双击打开板块领军个股详情弹窗"""
        item = self.sector_table.item(row, 0) # 板块名称列
        if not item: return
        sec_name = item.data(Qt.ItemDataRole.UserRole) or item.text().replace("⭐ ", "").strip()
        self._open_sector_detail(sec_name)

    def _open_sector_detail(self, sec_name):
        """打开/置顶指定的板块详情弹窗"""
        if not sec_name: return
        
        # [🚀 板块回溯] 将打开的板块记入历史栈，确保回溯功能有效
        self._add_to_sector_history(sec_name)
        
        dlg_key = f"sector:{sec_name}"
        if dlg_key in self._detail_dialogs:
            dlg = self._detail_dialogs[dlg_key]
            try:
                dlg.show(); dlg.raise_(); dlg.activateWindow()
                return
            except: pass
            
        dialog = SectorDetailDialog(sec_name, self.detector, self._execute_linkage, parent=self)
        # [NEW] 实时同步全局形态详情开关
        if hasattr(self, '_global_show_reason') and hasattr(dialog, 'apply_show_reason_manual'):
            dialog.apply_show_reason_manual(self._global_show_reason)

        dialog.finished.connect(lambda: self._detail_dialogs.pop(dlg_key, None))
        # [🚀 极速联动] 挂载主面板刷新信号
        self.data_updated.connect(dialog.refresh_data)
        self._detail_dialogs[dlg_key] = dialog
        dialog.show()

    def _on_history_combo_changed(self, index):
        """[🚀 板块回溯] 下拉列表选中事件"""
        if self._is_updating_history or index < 0: return
        
        # 提取板块名 (从 "[Score] Name Date" 中剥离)
        text = self.combo_sector_history.itemText(index)
        if "]" in text:
            # 提取 ] 之后的部分，并尝试剥离末尾的日期 (如 0420)
            content = text.split("]", 1)[1].strip()
            # 如果末尾是 4 位数字日期，则截断
            parts = content.rsplit(" ", 1)
            if len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 4:
                sec_name = parts[0].strip()
            else:
                sec_name = content
        else:
            sec_name = text.strip()
            
        if sec_name in self._sector_history:
            self._open_sector_detail(sec_name)

    def _add_to_sector_history(self, sec_name):
        """[🚀 板块回溯] 维护历史栈，去重且限额 (扩展至 30 个)"""
        if not sec_name: return
        if sec_name in self._sector_history:
            self._sector_history.remove(sec_name)
        
        self._sector_history.insert(0, sec_name)
        self._sector_history = self._sector_history[:30] # [USER REQUEST] 最多保留 30 个
        
        self._refresh_history_combo()
        # [⚡ 性能优化] 自动适配存盘延迟 (回测 1s / 实盘 10m)
        self._trigger_save_ui()

    def _on_delete_history_clicked(self):
        """[🚀 板块回溯] 用户点击删除按钮，移除当前选中的历史记录项"""
        idx = self.combo_sector_history.currentIndex()
        if idx < 0: # 无选中项
            return
            
        text = self.combo_sector_history.itemText(idx)
        # --- [🚀 同步解析逻辑] 必须与跳转逻辑完全一致，支持剥离评分前缀和日期后缀 ---
        try:
            if "]" in text:
                content = text.split("]", 1)[1].strip()
                # 剥离 MMDD 格式的 4 位数字日期后缀
                parts = content.rsplit(" ", 1)
                if len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 4:
                    sec_name = parts[0].strip()
                else:
                    sec_name = content
            elif "(" in text:
                sec_name = text.split("(", 1)[0].strip()
            else:
                sec_name = text.split("@")[0].strip() if "@" in text else text.strip()
        except Exception:
            sec_name = text.strip()

        if sec_name in self._sector_history:
            self._sector_history.remove(sec_name)
            logger.info(f"🗑️ [History] 已从回溯历史中移除板块: {sec_name}")
            self._refresh_history_combo()
            self._trigger_save_ui() # 自动适配存盘

    def _refresh_history_combo(self):
        """[🚀 板块回溯] 完全重刷下拉框列表 (默认按评分大小排序显示，存储顺序不变)"""
        if not hasattr(self, 'combo_sector_history'): return
        self._is_updating_history = True
        try:
            # 记住当前选中的板块名
            current_sec = ""
            idx = self.combo_sector_history.currentIndex()
            if idx > 0:
                old_text = self.combo_sector_history.currentText()
                if "]" in old_text:
                    content = old_text.split("]", 1)[1].strip()
                    parts = content.rsplit(" ", 1)
                    current_sec = parts[0].strip() if (len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 4) else content
                else:
                    current_sec = old_text.strip()

            self.combo_sector_history.clear()
            # [USER REQUEST] 移除占位文本，默认显示最强制板块
            
            # --- [核心排序逻辑] 默认按评分大小排序显示，但底层 _sector_history 保持 MRU 顺序 ---
            temp_list = []
            for sec in self._sector_history:
                # [🚀 深度防护] 增加 detector 非空校验，防止初始化未完成时崩溃
                score = 0.0
                if self.detector and hasattr(self.detector, 'active_sectors'):
                    score = self.detector.active_sectors.get(sec, {}).get('score', 0.0)
                temp_list.append((score, sec))
            
            # 按评分降序排列
            temp_list.sort(key=lambda x: x[0], reverse=True)
            
            today_str = datetime.datetime.now().strftime("%m%d")
            for score, sec in temp_list:
                # 格式: [评分] 板块名 0420
                self.combo_sector_history.addItem(f"[{score:4.1f}] {sec} {today_str}")
            
            # 恢复之前的选中状态或默认选中第一名
            if current_sec:
                found = False
                for i in range(self.combo_sector_history.count()):
                    text = self.combo_sector_history.itemText(i)
                    if "]" in text:
                        content = text.split("]", 1)[1].strip()
                        parts = content.rsplit(" ", 1)
                        sn = parts[0].strip() if (len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 4) else content
                        if sn == current_sec:
                            self.combo_sector_history.setCurrentIndex(i)
                            found = True
                            break
                if not found and self.combo_sector_history.count() > 0:
                    self.combo_sector_history.setCurrentIndex(0)
            elif self.combo_sector_history.count() > 0:
                self.combo_sector_history.setCurrentIndex(0) # 默认最强

        finally:
            self._is_updating_history = False

    def _show_strongest_sector(self, code):
        """由个股代码查探并弹出其最强（在榜）的板块详情"""
        ts = self.detector._tick_series.get(code)
        if not ts or not ts.category: return
        
        cats = [c.strip() for c in _RE_CAT_SPLIT.split(str(ts.category)) if c.strip()]
        if not cats: return
        
        strongest_sector = None
        max_score = -999.0
        
        with self.detector._lock:
            active_sec = self.detector.active_sectors
            for cat in cats:
                if cat in active_sec:
                    score = active_sec[cat].get('score', 0.0)
                    if score > max_score:
                        max_score = score
                        strongest_sector = cat
        
        # 兜底：如果都没有上榜，取第一个
        if not strongest_sector:
            strongest_sector = cats[0]
            
        self._open_sector_detail(strongest_sector)

    def _run_dna_audit_batch(self):
        """[DNA-BATCH] 同步个股表选区送审"""
        row_count = self.stock_table.rowCount()
        if row_count == 0: return
        
        selected_items = self.stock_table.selectedItems()
        selected_rows = sorted(list(set([item.row() for item in selected_items])))
        
        if len(selected_rows) > 1:
            target_rows = selected_rows[:50]
        elif len(selected_rows) == 1:
            start_idx = selected_rows[0]
            target_rows = range(start_idx, min(start_idx + 20, row_count))
        else:
            target_rows = range(min(20, row_count))
            
        code_to_name = {}
        for row in target_rows:
            if row >= row_count: break
            c_item = self.stock_table.item(row, 0)
            n_item = self.stock_table.item(row, 1)
            if c_item:
                c = str(c_item.text()).strip()
                c = _RE_NON_DIGIT.sub('', c)
                if len(c) < 6 and c.isdigit(): c = c.zfill(6)
                
                n = str(n_item.text()).strip() if n_item else ""
                if n.startswith("🔔"): n = n.replace("🔔", "")

                if c and c != "N/A" and len(c) == 6:
                    code_to_name[c] = n
                    
        if code_to_name:
            self.audit_process = dispatch_dna_audit(code_to_name, parent_widget=self)

    def _on_show_alerts_clicked(self):
        """专用按钮打开报警个股追踪窗口"""
        sec_name = "🔔 实时报警"
        dlg_key = f"sector:{sec_name}"
        if dlg_key in self._detail_dialogs:
            dlg = self._detail_dialogs[dlg_key]
            try:
                dlg.show(); dlg.raise_(); dlg.activateWindow()
                return
            except: pass
            
        dialog = SectorDetailDialog(sec_name, self.detector, self._execute_linkage, parent=self)
        dialog.finished.connect(lambda: self._detail_dialogs.pop(dlg_key, None))
        self.data_updated.connect(dialog.refresh_data)
        self._detail_dialogs[dlg_key] = dialog
        dialog.show()

    def _on_header_clicked(self, table_type, logical_index):
        if table_type == "stock":
            if self._sort_col == logical_index:
                self._sort_order = Qt.SortOrder.AscendingOrder if self._sort_order == Qt.SortOrder.DescendingOrder else Qt.SortOrder.DescendingOrder
            else:
                self._sort_col = logical_index
                self._sort_order = Qt.SortOrder.DescendingOrder
            self.stock_table.horizontalHeader().setSortIndicator(logical_index, self._sort_order)
            self.stock_table.scrollToTop()
        else: # sector
            if self._sort_col_sector == logical_index:
                self._sort_order_sector = Qt.SortOrder.AscendingOrder if self._sort_order_sector == Qt.SortOrder.DescendingOrder else Qt.SortOrder.DescendingOrder
            else:
                self._sort_col_sector = logical_index
                self._sort_order_sector = Qt.SortOrder.DescendingOrder
            self.sector_table.horizontalHeader().setSortIndicator(logical_index, self._sort_order_sector)
            self.sector_table.scrollToTop()
        
        self._last_data_version = -1 
        self.update_visuals()
        self._save_main_sort_states()

    def _on_sbc_stats_context_menu(self, pos):
        """基因报警卡片的右键菜单 - 提供重置功能"""
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #8B0000; }")
        
        act_reset = menu.addAction("🔄 重置基因报警数据")
        act_reset.triggered.connect(self._reset_sbc_signals)
        
        menu.exec(self.card_sbc_stats.mapToGlobal(pos))

    def _reset_sbc_signals(self):
        """手动清理所有基因报警相关的实时统计与历史"""
        if self.detector:
            # 1. 清理 Tracker 内部注册表 (SBC 信号)
            if self.detector.realtime_service and hasattr(self.detector.realtime_service, 'emotion_tracker'):
                tracker = self.detector.realtime_service.emotion_tracker
                if tracker:
                    tracker.clear()
            
            # 2. 同步清理 AlertManager 全局历史 (防止侧边栏逻辑冲突)
            get_alert_manager().clear_alert_history()
            
            # 3. 强制触发 UI 刷新 (包含所有已开启的明细窗口)
            self.detector.data_version += 1
            self.data_updated.emit()
            self.update_visuals()
            logger.info("⚡ [RacingPanel] 用户手动重置了所有基因报警数据 (SBC Registry & Alert History)")

    def _on_cycle_changed(self, val):
        self._reset_cycle_mins = val
        if hasattr(self, 'cycle_label'):
            self.cycle_label.setText(f"📊 起点参考周期: {val}m")

    def _adjust_cycle(self, offset):
        new_val = max(5, min(240, self._reset_cycle_mins + offset))
        self._on_cycle_changed(new_val)

    def _manual_reset_anchors(self):
        """[IMMEDIATE] 瞬间重置活跃数、DFF 与起点涨幅 (上下同步) - 修复死锁"""
        if self.detector:
            # [🚀 深度重置] 调用 Detector 全量重置逻辑 (包含活跃数、赛马稳定性、价格锚点等)
            self.detector.reset_observation_anchors()
            
            # [🚀 深度同步] 后置同步板块级锚点状态
            with self.detector._lock:
                for sec_name, sec in self.detector.active_sectors.items():
                    sec['leader_pct_diff'] = 0.0
                    score_val = sec.get('score', 0.0)
                    sec['score_anchor'] = score_val
                    self._sector_score_anchors[sec_name] = score_val # 同步至面板级锚点库
            
            # [🚀 深度重置] 同时也清空报警历史 (USER-FIX: 即时重置也重置活跃，确保全系统清爽)
            # get_alert_manager().clear_alert_history()
            # self.data_updated.emit()

            snap = self._create_anchor_snapshot(allow_system_time=True)
            if snap: 
                self._add_to_history(snap, force=True)
                self._current_anchor_ts = snap.get("ts", 0) # [NEW] 手动重置后立即设为当前锚点
                self._refresh_history_buttons()

            curr_time = getattr(self.detector, 'last_data_ts', 0)
            if curr_time == 0: curr_time = time.time()
            
            self._last_anchor_reset_data_ts = curr_time
            # [🚀 修复] 手动重置后立即触发一次加速存盘，确保 marker 不丢失
            self._trigger_save_ui() 
            self._last_data_version = -1 
            self.update_visuals()
            logger.info("🔄 [Panel] 用户触发了全局即时重置：活跃数、均线稳定性及报警历史已清零")
            
    def _check_auto_anchor(self):
        """[🚀 启动静默模式] 仅捕捉不写盘"""
        if not self._anchor_history and self.detector:
            snap = self._create_anchor_snapshot()
            if snap and len(snap.get("c", [])) > 10:
                self._add_to_history(snap)
                self._apply_history_anchor(0)

    def _create_anchor_snapshot(self, allow_system_time=False):
        """记录当前所有个股的价格锚点快照 - [🚀 精准行情时间模式]"""
        if not self.detector: return None
        
        # 优先使用行情时间，如果尚未到开盘时间/无数据，则根据标志决定是否回退系统时间
        curr_time = getattr(self.detector, 'last_data_ts', 0)
        
        # [🚀 精准化] 如果实盘还没开始（ts=0），正常逻辑该返回 None，但手动重置需要个时间戳
        if curr_time <= 0:
            if not allow_system_time:
                return None
            curr_time = time.time()
            
        if not self.detector._lock.acquire(blocking=False):
            return None
        try:
            codes, prices = [], []
            for code, ts in self.detector._tick_series.items():
                if ts.current_price > 0:
                    codes.append(str(code))
                    prices.append(round(float(ts.current_price), 2))
            
            if not codes: return None # 无有效价格

            # [🚀 板块得分同步持久化] 记录当前所有活跃板块的即时力度得分
            sector_scores = {}
            for sec_name, sec_data in self.detector.active_sectors.items():
                sector_scores[sec_name] = round(float(sec_data.get('score', 0.0)), 1)

            return {
                "ts": float(curr_time), 
                "c": codes,   
                "p": prices,
                "ss": sector_scores # [NEW] Sector Scores Snapshot
            }
        finally:
            self.detector._lock.release()

    def _add_to_history(self, snapshot, force=False):
        if not snapshot: return
        
        # [🚀 极限排序与去重] 确保时间轴顺序且不重复
        now_ts = snapshot.get('ts', 0)
        
        # 30秒内不重复捕捉相同起点的防护 (手动重置除外)
        if self._anchor_history and not force:
            last_ts = self._anchor_history[-1].get('ts', 0)
            if abs(now_ts - last_ts) < 30:
                logger.debug("🛡️ [Panel] 忽略 30 秒内的重复起点捕捉回调。")
                return

        self._anchor_history.append(snapshot)
        # 始终按时间排序
        self._anchor_history.sort(key=lambda x: x.get('ts', 0))
        
        # 保持 100 个槽位 (最多保留 100 个)
        if len(self._anchor_history) > 100:
            self._anchor_history.pop(0)
            
        self._refresh_history_buttons()
        # [⚡ 性能优化] 自动适配存盘延迟 (回测 1s / 实盘 10m)
        self._trigger_save_ui()

    def _refresh_history_buttons(self):
        signature = (tuple((id(snap), snap.get('ts', 0))
                           for snap in self._anchor_history[-50:]),
                     len(self._anchor_history), self._current_anchor_ts)
        if signature == getattr(self, '_history_buttons_signature', None):
            return
        try:
            # 清空现有按钮
            while self.history_layout.count():
                item = self.history_layout.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            
            total_count = len(self._anchor_history)
            # [🚀 界面优化] 界面显示最近的 50 个点，配合 ScrollArea 滚动
            display_count = 50
            start_idx = max(0, total_count - display_count)
            
            # 重新生成按钮
            for i in range(start_idx, total_count):
                snap = self._anchor_history[i]
                ts_val = snap.get("ts", 0)
                dt = datetime.datetime.fromtimestamp(ts_val)
                t_str = dt.strftime("%H:%M")
                d_str = dt.strftime("%d") # 0406->06, 0420->20
                btn = QPushButton(f"📍 {d_str} {t_str}")
                btn.setFixedSize(94, 26)
                btn.setMinimumWidth(94)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                # [🚀 极简主题] 
                is_current = (abs(ts_val - self._current_anchor_ts) < 1.0)
                if is_current:
                    btn.setStyleSheet("""
                        QPushButton { 
                            background: #008B8B; color: white; border: 2px solid #00FFCC; 
                            border-radius: 4px; font-size: 11px; font-weight: bold;
                        }
                        QPushButton:hover { background: #00AAAA; color: white; border: 2px solid #55FFDD; }
                    """)
                else:
                    btn.setStyleSheet("""
                        QPushButton { 
                            background: #1C1C1E; color: #00FFCC; border: 1px solid #00FFCC; 
                            border-radius: 4px; font-size: 11px; font-weight: bold;
                        }
                        QPushButton:hover { background: #2C2C2E; color: white; border: 1px solid #55FFDD; }
                    """)
                btn.clicked.connect(lambda checked, idx=i: self._apply_history_anchor(idx))
                
                # [🚀 新增] 右键删除支持
                btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                btn.customContextMenuRequested.connect(lambda pos, idx=i: self._on_anchor_context_menu(pos, idx))
                
                self.history_layout.addWidget(btn)
                btn.show()
                
            self._history_buttons_signature = signature
            # [🚀 几何诊断] 确保布局及时刷新
            self.history_layout.update()
            
            # [🚀 自动滚动] 默认滚动到最右侧（最新起点）
            if hasattr(self, 'history_scroll'):
                QTimer.singleShot(100, lambda: self.history_scroll.horizontalScrollBar().setValue(
                    self.history_scroll.horizontalScrollBar().maximum()
                ))
        except Exception as e:
            logger.error(f"❌ [Panel] RefreshButtons Error: {e}")

    def _on_anchor_context_menu(self, pos, idx):
        """处理锚点按钮的右键删除菜单"""
        if idx >= len(self._anchor_history): return
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #2C2C2E; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #FF2D55; }")
        
        act_del = menu.addAction("🗑️ 删除此起点")
        act_del.triggered.connect(lambda: self._remove_anchor(idx))
        
        menu.addSeparator()
        act_import = menu.addAction("📂 导入/合并历史起点")
        act_import.triggered.connect(self._import_merge_anchors)

        menu.addSeparator()
        act_clear = menu.addAction("💣 清空所有起点")
        act_clear.triggered.connect(self._clear_all_anchors)
        
        target_btn = self.sender()
        if isinstance(target_btn, QPushButton):
            menu.exec(target_btn.mapToGlobal(pos))

    def _remove_anchor(self, idx):
        if 0 <= idx < len(self._anchor_history):
            snap = self._anchor_history.pop(idx)
            if abs(snap.get("ts", 0) - self._current_anchor_ts) < 1.0:
                 self._current_anchor_ts = 0
            self._refresh_history_buttons()
            self._trigger_save_ui() # 自动适配存盘
            logger.info(f"🗑️ [Panel] 已删除历史起点 {idx+1}")

    def _clear_all_anchors(self):
        self._anchor_history = []
        self._current_anchor_ts = 0
        self._refresh_history_buttons()
        self._trigger_save_ui() # 自动适配存盘
        logger.info("💣 [Panel] 已清空所有历史起点")

    def _import_merge_anchors(self):
        """[🚀 跨会话统筹] 导入并合并历史配置文件中的起点快照"""
        try:
            default_path = os.path.join(cct.get_app_root(), "snapshots")
            file_path, _ = QFileDialog.getOpenFileName(
                self, "选择历史配置文件", default_path, "Config Files (*.json.gz);;All Files (*)"
            )
            if not file_path:
                return
                
            # 1. 读取选中的历史文件 (利用鲁棒读取逻辑)
            try:
                with open(file_path, "rb") as f:
                    raw_data = f.read()
                
                if raw_data.startswith(b'\x1f\x8b'):
                    import gzip
                    data = gzip.decompress(raw_data).decode('utf-8')
                elif raw_data.startswith(b'\x78\x9c'):
                    import zlib
                    data = zlib.decompress(raw_data).decode('utf-8')
                else:
                    data = raw_data.decode('utf-8')
                    
                hist_conf = json.loads(data)
            except Exception as e:
                logger.error(f"❌ [Import] Failed to read file: {e}")
                QMessageBox.warning(self, "导入失败", f"无法解析该文件 (格式不兼容): {e}")
                return
                
            hist_anchors = hist_conf.get("history", [])
            if not hist_anchors:
                QMessageBox.information(self, "提示", "选中的文件中未包含任何起点历史数据。")
                return
                
            # 2. 合并逻辑 (基于 ts 唯一性)
            current_ts_set = set(snap.get("ts", 0) for snap in self._anchor_history)
            added_count = 0
            for snap in hist_anchors:
                ts = snap.get("ts", 0)
                if ts and ts not in current_ts_set:
                    self._anchor_history.append(snap)
                    current_ts_set.add(ts)
                    added_count += 1
            
            if added_count > 0:
                # 3. 排序并限流
                self._anchor_history.sort(key=lambda x: x.get('ts', 0))
                if len(self._anchor_history) > 50:
                    self._anchor_history = self._anchor_history[-50:]
                
                # 4. 刷新并 10 分钟防抖持久化
                self._refresh_history_buttons()
                self._trigger_save_ui()
                
                QMessageBox.information(self, "合并成功", f"成功合并 {added_count} 条历史起点数据。")
            else:
                QMessageBox.information(self, "提示", "所有历史数据均已存在，无需合并。")
                
        except Exception as e:
            logger.error(f"❌ [Import] Merge Error: {e}")
            traceback.print_exc()
    def _apply_history_anchor(self, idx):
        """恢复历史锚点 - 兼容列式压缩协议"""
        if idx >= len(self._anchor_history): return False
        snap = self._anchor_history[idx]
        self._current_anchor_ts = snap.get("ts", 0) # [NEW] 记录当前应用的锚点
        self._refresh_history_buttons() # [NEW] 触发按钮重绘高亮
        
        # [🚀 极限解压] 兼容 Columnar (c, p) 与 Dict (anchors) 两种格式
        if "c" in snap and "p" in snap:
            anchors_map = dict(zip(snap["c"], snap["p"]))
        else:
            anchors_map = snap.get("anchors", {})
        
        applied_count = 0
        if self.detector:
            if not self.detector._lock.acquire(blocking=False):
                self._pending_auto_restore_idx = idx
                return False
            try:
                # 检查 Detector 是否已经就绪
                if not self.detector._tick_series:
                    return False

                # 1. 恢复价格锚点
                for code, price in anchors_map.items():
                    if code in self.detector._tick_series:
                        ts = self.detector._tick_series[code]
                        ts.price_anchor = price
                        applied_count += 1
                        # [IMMEDIATE] 瞬间重算 pct_diff，确保 UI 瞬间看到变化
                        if ts.last_close > 0:
                            ts.pct_diff = (ts.current_price - ts.price_anchor) / ts.last_close * 100.0
                        else:
                            ts.pct_diff = 0.0
                
                # 2. 同步更新板块数据中的龙头 DFF 与评分锚点
                ss_map = snap.get("ss", {})
                self._sector_score_anchors.update(ss_map) # [🚀 核心补强] 恢复面板级评分锚点缓存
                
                for sec_name, sec_data in self.detector.active_sectors.items():
                    # A. 恢复评分锚点 (优先从面板缓存读取)
                    sec_data['score_anchor'] = self._sector_score_anchors.get(sec_name, sec_data.get('score', 0.0))
                    
                    # B. 同步龙头 DFF
                    leader_code = sec_data.get('leader') # [FIX] 统一使用 leader 键名
                    if leader_code and leader_code in self.detector._tick_series:
                        l_ts = self.detector._tick_series[leader_code]
                        sec_data['leader_pct_diff'] = l_ts.pct_diff
            
            finally:
                self.detector._lock.release()

            # 3. 重置自动刷新计时器与节流阀，确保 UI 瞬间 100% 重绘
            # [🚀 修复] 核心逻辑：设置重置时间戳为加载点的时间，而不是当前时间
            # 这样 auto-reset 逻辑才能根据加载点后的时间流逝正确触发下一个 60m 节点
            self._last_anchor_reset_data_ts = snap.get("ts", 0)
            self._last_ui_update_ts = 0      # 绕过 100ms 刷新限制
            self._last_data_version = -1     # 绕过数据版本缓存
            self._last_rendered_time = 0     # 绕过时间戳缓存
            
            # 4. [🚀 视觉增强] 为所有受影响的列预设高亮，产生即时刷新感
            now = time.time()
            for code in anchors_map.keys():
                self._table_highlights[("stock", code, 5)] = now # 起点
                self._table_highlights[("stock", code, 6)] = now # DFF
                self._table_highlights[("stock", code, 7)] = now # DFF2
            
            self.update_visuals()
            self._trigger_save_ui() # 同步保存状态
            logger.info(f"♻️ [Panel] 已恢复至历史起点 {idx+1} ({datetime.datetime.fromtimestamp(snap['ts']).strftime('%H:%M:%S')})，生效个股: {applied_count}。")
            return applied_count > 0
        return False

    def _on_auto_linkage_changed(self):
        enabled = self.check_auto_linkage.isChecked() if hasattr(self, 'check_auto_linkage') else False
        if hasattr(self, 'detector') and self.detector:
            self.detector.enable_background_linkage = enabled
            logger.info(f"📡 Racing Panel: Background Linkage toggled to {enabled} via UI.")
        self._trigger_save_ui()

    def showEvent(self, event):
        """[⭐ 监控授权] 窗口显示时，依据 UI 开关状态授权 Detector 后台自动联动"""
        super().showEvent(event)
        if hasattr(self, 'detector') and self.detector:
            enabled = self.check_auto_linkage.isChecked() if hasattr(self, 'check_auto_linkage') else False
            self.detector.enable_background_linkage = enabled
            logger.info(f"📡 Racing Panel: Background Linkage authorized as {enabled} from UI state.")

    def closeEvent(self, event):
        """[⭐ 统一管理] 退出时执行所有定时器彻底注销与原子联行保存"""
        self._is_closing = True
        # Stop favorites poll timer
        if hasattr(self, '_favorites_poll_timer') and self._favorites_poll_timer:
            self._favorites_poll_timer.stop()

        # [⭐ 新增] 退出前安全暂停后台回测工作，释放算力
        worker = getattr(self, 'replay_worker', None)
        if worker and getattr(worker, 'is_running', False) and not getattr(worker, 'is_paused', True):
            logger.info("⏸ 窗口关闭前自动暂停回测/回放工作...")
            worker.is_paused = True
            time.sleep(0.05) # 短暂休眠让底层循环停下
            
        # 彻底关闭并销毁自身及子组件的定时器，杜绝 Win32 USER 句柄残留
        if hasattr(self, 'refresh_timer') and self.refresh_timer:
            try:
                self.refresh_timer.stop()
                self.refresh_timer.deleteLater()
                self.refresh_timer = None
            except: pass
        if hasattr(self, '_save_ui_timer') and self._save_ui_timer:
            try:
                self._save_ui_timer.stop()
                self._save_ui_timer.deleteLater()
                self._save_ui_timer = None
            except: pass
        if hasattr(self, 'pie_widget') and self.pie_widget:
            if hasattr(self.pie_widget, '_timer') and self.pie_widget._timer:
                try:
                    self.pie_widget._timer.stop()
                except: pass
            
        # 1. 强制执行一次安全的原子持久化
        try:
            self._save_ui_state(force=True)
        except: pass
        
        # 2. 批量静默关闭子窗，并断开连接，清空强引用，防止悬空槽函数回调
        for k, child in list(self._detail_dialogs.items()):
            try:
                try:
                    self.data_updated.disconnect(child.refresh_data)
                except: pass
                # 设置主面板关闭标志，避免子窗 close 时重复且冗余地执行物理磁盘存盘
                child._is_main_closing = True
                if not child.isHidden():
                    child.close()
                child.deleteLater()
            except: pass
        self._detail_dialogs.clear()

        self.save_window_position_qt(self, "BiddingRacingRhythmPanel")
        
        # ✅ 外部引用注销由 Tkinter 层的 _on_racing_panel_closed() 异步 safe_clear 统一处理，杜绝提前 GC 导致 GIL 崩溃
            
        # [🚀 方案 1] 停子进程 (强制收口) - 必须在 closed.emit() 之前，防止外部 os._exit 抢跑
        try:
            if hasattr(self, 'audit_process') and self.audit_process is not None:
                if self.audit_process.is_alive():
                    logger.info("🔪 Terminating orphaned DNA Audit Process...")
                    self.audit_process.terminate()
                    self.audit_process.join(timeout=1)
        except Exception as e:
            logger.error(f"❌ Process close error: {e}")

        # [⭐ 权限回收] 彻底关闭后台自动联动，防止灵异切换
        if hasattr(self, 'detector') and self.detector:
            self.detector.enable_background_linkage = False
            logger.info("📡 Racing Panel: Background Linkage REVOKED.")
            
        super().closeEvent(event)

        # ✅ 发射关闭信号 (在 super().closeEvent 执行完毕之后，确保状态完全物理切断后再做通知)
        self.closed.emit()
        
        # ✅ 关键：允许 Qt 删除对象
        self.deleteLater()

        # [🚀 方案 3] 强制主进程退出保护 (仅针对 test_bidding_replay 这种独立工具模式)
        # 如果 parent 为 None，说明是作为独立窗口运行的
        if self.parent() is None:
            # 延迟一丁点确保资源回收后再退出
            # os._exit(0) # 暂时不加，由 test_bidding_replay 内部控制
            pass

    def _trigger_save_ui(self, force=False):
        """[🚀 性能均衡] 触发 UI 状态异步保存，支持回测模式下的加速保存"""
        if force:
            self._save_ui_state(force=True)
            return

        is_simulation = False
        if hasattr(self, 'detector') and self.detector:
            is_simulation = getattr(self.detector, 'simulation_mode', False) or getattr(self.detector, 'in_history_mode', False)
        
        # 回测模式下使用 10 分钟防抖，实盘模式使用 1 小时防抖
        delay = 600000 if is_simulation else 3600000
        self._save_ui_timer.start(delay)

    def _save_ui_state(self,force=False):
        """[🚀 物理存盘执行体] 防抖 + 去重 + 生命周期保护（增强版）"""

        # ==============================
        # 0️⃣ 初始化期禁止写入（核心防护）
        # ==============================
        if not getattr(self, "_ui_ready", False):
            return

        # ==============================
        # 1️⃣ 基础生存期保护（防 Qt 崩溃）
        # ==============================
        try:
            if (not hasattr(self, 'stock_table') or 
                not self.stock_table or 
                self.stock_table.isHidden()):
                return
        except RuntimeError:
            return

        # ==============================
        # 2️⃣ 时间防抖（硬限流，防止高频触发）
        # ==============================
        now = time.time()
        last_ts = getattr(self, "_last_save_ts", 0)

        # 300ms 内不允许重复写
        if not force and now - last_ts < 0.3:
            logger.debug(f"💾 [RacingPanel] 原子未存档 last_ts={last_ts}, now={now}, diff={now-last_ts}")
            return
        self._last_save_ts = now

        try:
            # ==============================
            # 3️⃣ 采集主表状态
            # ==============================
            state_stock = self.stock_table.horizontalHeader().saveState().toHex().data().decode()
            state_sector = self.sector_table.horizontalHeader().saveState().toHex().data().decode()

            # ==============================
            # 4️⃣ 采集详情窗口状态
            # ==============================
            open_windows = []
            sub_configs = {}
            for key, dlg in list(self._detail_dialogs.items()):
                try:
                    # [🚀 增强防丢] 严禁在此处依赖 isHidden() 判定。在退出生命周期中，Qt 极可能已经隐式地将所有子窗体隐藏，
                    # 如果在此通过 isHidden 过滤，会导致在应用程序退出的最后一刻将活跃窗体列表误判为空，进而将持久化配置文件清空覆盖。
                    # 只要 dlg 依然活跃存在于 _detail_dialogs 容器中（代表用户未主动点过 X 关闭），都理应抓取并还原其状态。
                    if hasattr(dlg, 'get_ui_state'):
                        state = dlg.get_ui_state()
                        if state:
                            # 更安全的 key 解析
                            if ":" in key:
                                type_str, name = key.split(":", 1)
                            else:
                                type_str, name = "unknown", key

                            state.update({"type": type_str, "name": name})
                            open_windows.append(state)

                    # [🚀 核心加固] 主动帮子窗口收集并写入它们各自在根节点下的全局位置与列宽键，
                    # 这样在子窗退出被抑制写盘时，它们的位置列宽最新数据依然能通过主面板的一次性原子存盘安全落盘！
                    if isinstance(dlg, SectorDetailDialog):
                        if hasattr(dlg, 'table') and dlg.table:
                            widths = [dlg.table.columnWidth(i) for i in range(dlg.table.columnCount())]
                            if sum(widths) >= 100:
                                sub_configs["detail_column_widths"] = widths
                                sub_configs["detail_geometry"] = dlg.saveGeometry().toHex().data().decode()
                    elif isinstance(dlg, CategoryDetailDialog):
                        if hasattr(dlg, 'table') and dlg.table:
                            widths = [dlg.table.columnWidth(i) for i in range(dlg.table.columnCount())]
                            if sum(widths) >= 100:
                                sub_configs[f"cat_detail_widths_{dlg.category_name}"] = widths
                                sub_configs[f"cat_detail_geometry_{dlg.category_name}"] = dlg.saveGeometry().toHex().data().decode()
                except Exception as e:
                    logger.debug(f"[UIState] detail save failed: {e}")

            # ==============================
            # 5️⃣ 构建配置
            # ==============================
            conf = {
                "header_stock": state_stock,
                "header_sector": state_sector,
                "stock_table_cols_count": self.stock_table.columnCount(),
                "sector_table_cols_count": self.sector_table.columnCount(),
                "splitter_main": self.main_splitter.saveState().toHex().data().decode(),
                "history": self._anchor_history[-100:],
                "current_anchor_ts": self._current_anchor_ts,
                "auto_reset_enabled": self.check_auto_reset.isChecked(),
                "dedup_leader_enabled": self.check_dedup_leader.isChecked(), # [NEW] 保存龙头去重开关状态
                "auto_linkage_enabled": self.check_auto_linkage.isChecked() if hasattr(self, 'check_auto_linkage') else False, # [NEW] 保存自动联动开关状态
                "reset_cycle": self._reset_cycle_mins,
                "sector_history": self._sector_history,
                "window_geometry": self.saveGeometry().toHex().data().decode(),
                "open_details_v2": open_windows,
                "global_show_reason": self._global_show_reason,
                "last_query": self.query_input.currentText() if hasattr(self, 'query_input') else "",
                "history_selector_index": self.history_selector.currentIndex() if hasattr(self, 'history_selector') else 4
            }
            conf.update(sub_configs)

            # ==============================
            # 6️⃣ hash 去重（关键优化）
            # ==============================
            conf_str = json.dumps(conf, sort_keys=True)
            new_hash = hashlib.md5(conf_str.encode()).hexdigest()

            if getattr(self, "_last_save_hash", None) == new_hash:
                return

            self._last_save_hash = new_hash

            # ==============================
            # 7️⃣ 原子写入
            # ==============================
            _save_racing_config(conf, force=force)

            logger.info(f"💾 [RacingPanel] 原子存档完成 ({len(open_windows)} 窗口)")

        except Exception as e:
            logger.debug(f"⚠️ [RacingPanel] Save Ignored: {e}")

    def _restore_ui_state(self):
        """[🚀 状态还原] 恢复全量布局与历史"""
        # [NEW] 优先加载历史查询记录
        self._load_current_history_to_combo_with_tip()

        try:
            conf = _get_racing_config()
            if not conf: return
            
            # 0. 恢复全局显示状态
            self._global_show_reason = conf.get("global_show_reason", False)

            # 1. 恢复列宽与排序状态 (Header States)
            if "header_stock" in conf:
                saved_count = conf.get("stock_table_cols_count", 0)
                if saved_count == 0 or saved_count == self.stock_table.columnCount():
                    self.stock_table.horizontalHeader().restoreState(QByteArray.fromHex(conf["header_stock"].encode()))
                else:
                    logger.info("📊 [RacingPanel] stock_table column count changed, bypassing restoreState.")
            if "header_sector" in conf:
                saved_count = conf.get("sector_table_cols_count", 0)
                if saved_count == 0 or saved_count == self.sector_table.columnCount():
                    self.sector_table.horizontalHeader().restoreState(QByteArray.fromHex(conf["header_sector"].encode()))
                else:
                    logger.info("📊 [RacingPanel] sector_table column count changed, bypassing restoreState.")
            
            # [🚀 修复] 解决旧 8 列配置加载导致第 7 列 DFF2 被错误隐藏或宽度异常的兼容性问题
            self.stock_table.setColumnHidden(7, False) # DFF2 必须始终显示
            if self.stock_table.columnWidth(7) < 10:
                self.stock_table.setColumnWidth(7, 62)
                
            self.stock_table.setColumnHidden(8, not self._global_show_reason)
            if self._global_show_reason and self.stock_table.columnWidth(8) < 10:
                self.stock_table.setColumnWidth(8, 120)

            # 板块表的兼容性处理：第 7 列是龙头DFF2，第 8 列是联动详情
            self.sector_table.setColumnHidden(7, False)
            if self.sector_table.columnWidth(7) < 10:
                self.sector_table.setColumnWidth(7, 62)
            self.sector_table.setColumnHidden(8, False)
            if self.sector_table.columnWidth(8) < 10:
                self.sector_table.setColumnWidth(8, 150)
            
            # 2. 恢复重置周期与开关
            self._reset_cycle_mins = conf.get("reset_cycle", 60)
            self.cycle_label.setText(f"📊 起点参考周期: {self._reset_cycle_mins}m")
            
            auto_reset_enabled = conf.get("auto_reset_enabled", True)
            if hasattr(self, 'check_auto_reset'):
                self.check_auto_reset.setChecked(auto_reset_enabled)
                
            dedup_leader_enabled = conf.get("dedup_leader_enabled", True)
            if hasattr(self, 'check_dedup_leader'):
                self.check_dedup_leader.setChecked(dedup_leader_enabled)

            # [NEW] 恢复自动联动开关状态，默认 False
            auto_linkage_enabled = conf.get("auto_linkage_enabled", False)
            if hasattr(self, 'check_auto_linkage'):
                self.check_auto_linkage.blockSignals(True)
                self.check_auto_linkage.setChecked(auto_linkage_enabled)
                self.check_auto_linkage.blockSignals(False)
                if hasattr(self, 'detector') and self.detector:
                    self.detector.enable_background_linkage = auto_linkage_enabled

            # [NEW] 恢复历史分组索引 (默认使用 history5)
            history_idx = conf.get("history_selector_index", 4)
            if hasattr(self, 'history_selector'):
                self.history_selector.blockSignals(True)
                self.history_selector.setCurrentIndex(history_idx)
                self.history_selector.blockSignals(False)
                # 切换索引后手动触发一次列表加载，确保历史下拉内容对齐
                self._load_current_history_to_combo_with_tip()

            # [NEW] 恢复最后一次查询条件
            last_q = conf.get("last_query", "")
            if last_q and hasattr(self, 'query_input'):
                self.query_input.setEditText(last_q)
                # 启动后延迟 1.5s 自动执行一次查询，等待数据泵首屏数据到达
                QTimer.singleShot(1500, self._on_query_triggered)
            
            # 3. 恢复历史锚点并渲染按钮
            hist = conf.get("history", [])
            self._current_anchor_ts = conf.get("current_anchor_ts", 0) # [NEW] 恢复当前选中状态
            if hist:
                self._anchor_history = hist
                # [🚀 修复] 恢复最后一次自动重置的时间戳，确保 auto-reset 逻辑的连续性
                self._last_anchor_reset_data_ts = hist[-1].get("ts", 0)
                self._refresh_history_buttons()
                logger.info(f"✅ [RacingPanel] 已恢复 {len(hist)} 个历史起点。")

            # [🚀 板块回溯] 恢复历史列表
            if "sector_history" in conf:
                self._sector_history = conf["sector_history"]
                self._refresh_history_combo()
                if self.combo_sector_history.count() > 0:
                    self.combo_sector_history.setCurrentIndex(0) # 默认显示最新的

            # 4. 恢复主窗口几何尺寸与分栏器布局
            if "window_geometry" in conf:
                self.restoreGeometry(QByteArray.fromHex(conf["window_geometry"].encode()))
            if "splitter_main" in conf:
                self.main_splitter.restoreState(QByteArray.fromHex(conf["splitter_main"].encode()))
                
            # [NEW] 同步应用排序指示器
            self.stock_table.horizontalHeader().setSortIndicator(self._sort_col, self._sort_order)
            self.sector_table.horizontalHeader().setSortIndicator(self._sort_col_sector, self._sort_order_sector)
                
            # 5. [🚀 自动恢复 V2] 批量重开所有未关闭的明细窗口并还原其内部布局
            open_list = conf.get("open_details_v2", [])
            for win_info in open_list:
                try:
                    w_type = win_info.get("type")
                    w_name = win_info.get("name")
                    if not w_type or not w_name: continue
                    
                    if w_type == "sector":
                        dlg_key = f"sector:{w_name}"
                        dialog = SectorDetailDialog(w_name, self.detector, self._execute_linkage, parent=self)
                    elif w_type == "category":
                        dlg_key = f"category:{w_name}"
                        dialog = CategoryDetailDialog(w_name, self.detector, self._execute_linkage, parent=self)
                    else:
                        continue
                        
                    dialog.finished.connect(lambda k=dlg_key: self._detail_dialogs.pop(k, None))
                    # [🚀 极速联动] 重启即挂载信号
                    self.data_updated.connect(dialog.refresh_data)
                    self._detail_dialogs[dlg_key] = dialog
                    
                    # 关键补丁：先显示窗口，再应用位置，确保 OS 接受布局变更
                    dialog.show()
                    dialog.apply_ui_state(win_info)
                    # [🚀 即时触发] 尝试首次渲染
                    dialog.refresh_data()
                except Exception as e:
                    logger.warning(f"⚠️ [RacingPanel] Restore Child Window '{w_name}' failed: {e}")
            
            if open_list:
                logger.info(f"🚀 [RacingPanel] 已通过原子协议恢复 {len(open_list)} 个详情窗口。")

            # [NEW] 恢复最后一次宏查询 (1.5s 后执行以确保行情已到位)
            if "last_query" in conf and conf["last_query"]:
                self.query_input.setEditText(conf["last_query"])
                QTimer.singleShot(1500, self._on_query_triggered)
                # [🚀 深度补丁] 增加非空与属性校验，防止启动过快导致的 NoneType 崩溃
                if self.detector and hasattr(self.detector, '_tick_series'):
                     if len(self.detector._tick_series) > 0:
                        QTimer.singleShot(800, self.data_updated.emit)
        except Exception as e:
            logger.error(f"⚠️ [RacingPanel] Restore UI State Error: {e}")
        finally:
            self._ui_ready = True

    def _arrange_detail_windows(self):
        """[🚀 垂直联排优化] 极限收缩 + 磁吸叠层 + 阶梯分栏(优先对齐主窗)"""
        # [🚀 针对主窗口] 点击整理时同步校准主表领军个股视图列宽
        if getattr(self, '_global_show_reason', False):
            if hasattr(self, 'stock_table'):
                header = self.stock_table.horizontalHeader()
                header.blockSignals(True)
                try:
                    # [🚀 极致紧凑版] 前置列尽可能压缩，为形态理由留出空间
                    self.stock_table.setColumnWidth(0, 62)   # 代码
                    self.stock_table.setColumnWidth(1, 72)   # 名称
                    self.stock_table.setColumnWidth(2, 35)   # 结构分
                    self.stock_table.setColumnWidth(3, 35)   # 活跃
                    self.stock_table.setColumnWidth(4, 62)   # 涨幅
                    self.stock_table.setColumnWidth(5, 62)   # 起点
                    self.stock_table.setColumnWidth(6, 62)   # DFF
                    self.stock_table.setColumnWidth(7, 62)   # DFF2
                    if not self.stock_table.isColumnHidden(8):
                        self.stock_table.setColumnWidth(8, 120) # 保持原样 180
                finally:
                    header.blockSignals(False)
        else:
            # [🚀 标准紧凑版] 无理由列时，适当放开其他列宽
            if hasattr(self, 'stock_table'):
                header = self.stock_table.horizontalHeader()
                header.blockSignals(True)
                try:
                    self.stock_table.setColumnWidth(0, 62)   # 代码
                    self.stock_table.setColumnWidth(1, 80)   # 名称
                    self.stock_table.setColumnWidth(2, 45)   # 结构分
                    self.stock_table.setColumnWidth(3, 35)   # 活跃
                    self.stock_table.setColumnWidth(4, 70)   # 涨幅
                    self.stock_table.setColumnWidth(5, 70)   # 起点
                    self.stock_table.setColumnWidth(6, 62)   # DFF
                    self.stock_table.setColumnWidth(7, 62)   # DFF2
                    # 隐藏理由列或保持 0
                    if not self.stock_table.isColumnHidden(8):
                        self.stock_table.setColumnWidth(8, 0)
                finally:
                    header.blockSignals(False)
        dlgs = [dlg for dlg in self._detail_dialogs.values() if not dlg.isHidden()]
        if not dlgs: 
            logger.info("ℹ️ [Panel] 当前没有打开的详情窗口。")
            return
        
        main_geo = self.frameGeometry()
        main_screen = self.screen()
        main_screen_name = main_screen.name()
        
        # [✨ 规格决策]
        # [🚀 3行精简] min_h 设为 180px，确保默认能刚好稳稳看到 3 行数据
        min_h = 180
        padding = 1 # 极微小间距，保留磁吸感同时防止压盖
        
        # 1. 预处理所有子窗并计算其 target_w (挂起更新并阻止信号)
        prepared_dlgs = []
        for dlg in dlgs:
            dlg.setUpdatesEnabled(False)
            header = dlg.table.horizontalHeader()
            header.blockSignals(True)
            header.setStretchLastSection(False)
            
            # [🚀 零测绘开销] 放弃耗时的自适应测绘，直接应用主表同款高度紧凑布局
            # 0:代码(62), 1:名称(72), 2:得分(35), 3:活跃(35), 4:涨幅(62), 5:起点(62), 6:DFF(62), 7:DFF2(62) -> 总计 452
            fixed_cols_w = [62, 72, 35, 35, 62, 62, 62, 62]
            for col, w in enumerate(fixed_cols_w):
                if col < dlg.table.columnCount():
                    header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                    dlg.table.setColumnWidth(col, w)
            
            # [🚀 理由列固定策略]
            reason_w = 0
            if getattr(self, '_global_show_reason', False) and dlg.table.columnCount() > 8:
                header.setSectionResizeMode(8, QHeaderView.ResizeMode.Interactive)
                dlg.table.setColumnWidth(8, 120)
                reason_w = 120
            else:
                if dlg.table.columnCount() > 8:
                    dlg.table.setColumnWidth(8, 0)
            
            # [🚀 结果计算] 窗口宽度 = 基础列宽(452) + 理由列(0/120) + 边距冗余(35)
            target_w = 452 + reason_w + 35
            header.blockSignals(False)
            prepared_dlgs.append((dlg, target_w))
            
        # 2. 按所属屏幕进行分组 (Group by Screen)
        screen_to_prepared = {}
        for dlg, target_w in prepared_dlgs:
            dlg_center = dlg.geometry().center()
            dlg_screen = QApplication.screenAt(dlg_center)
            if not dlg_screen:
                dlg_screen = dlg.screen() or main_screen
                
            scr_name = dlg_screen.name()
            if scr_name not in screen_to_prepared:
                screen_to_prepared[scr_name] = (dlg_screen, [])
            screen_to_prepared[scr_name][1].append((dlg, target_w))
            
        # 3. 对各个屏幕分别进行独立的分列与渲染
        for scr_name, (dlg_screen, s_dlgs) in screen_to_prepared.items():
            screen_geo = dlg_screen.availableGeometry()
            
            if scr_name == main_screen_name:
                # 赛马主窗口所在的屏幕：优先高度对齐主窗口
                num_per_main_col = max(1, main_geo.height() // min_h)
                if len(s_dlgs) > num_per_main_col * 3:
                    limit_y_bottom = screen_geo.bottom()
                    col_base_y = screen_geo.top()
                    target_h = max(min_h, screen_geo.height() // (len(s_dlgs) // 3 + 1))
                else:
                    limit_y_bottom = main_geo.bottom()
                    col_base_y = main_geo.top()
                    target_h = main_geo.height() // num_per_main_col
                
                # -6px 抵消第一列与主窗口之间的隐形边框
                col_x = main_geo.right() - 6
            else:
                # 其它屏幕：在各自屏幕范围内自适应全高排列
                limit_y_bottom = screen_geo.bottom()
                col_base_y = screen_geo.top()
                
                num_per_col = max(1, screen_geo.height() // min_h)
                if len(s_dlgs) > num_per_col * 3:
                    target_h = max(min_h, screen_geo.height() // (len(s_dlgs) // 3 + 1))
                else:
                    target_h = screen_geo.height() // num_per_col
                
                col_x = screen_geo.left() + 6
                
            # 各屏幕独立的分列逻辑
            columns = []
            current_col = []
            curr_y = col_base_y
            
            for dlg, target_w in s_dlgs:
                if curr_y + target_h > limit_y_bottom + 10 and current_col:
                    columns.append(current_col)
                    current_col = []
                    curr_y = col_base_y
                
                current_col.append((dlg, target_w))
                curr_y += target_h + padding
                
            if current_col:
                columns.append(current_col)
                
            # 各屏幕独立的渲染逻辑 (采用蛇形交替对齐)
            current_col_x = col_x
            for col_idx, col_dlgs in enumerate(columns):
                max_target_w = max(item[1] for item in col_dlgs) if col_dlgs else 390 + 35
                
                # 空间防护，限制在当前屏幕右侧内
                if current_col_x > screen_geo.right() - max_target_w:
                    current_col_x = max(screen_geo.left(), screen_geo.right() - max_target_w - 4)
                    
                if col_idx % 2 == 0:
                    # 奇数列 (0, 2, 4...) -> 从上往下排
                    curr_y = col_base_y
                    for dlg, target_w in col_dlgs:
                        dlg.resize(target_w, target_h)
                        dlg.setUpdatesEnabled(True)
                        
                        dlg_w = dlg.width()
                        dlg_h = dlg.height()
                        
                        final_x = min(current_col_x, screen_geo.right() - dlg_w)
                        final_y = min(curr_y, screen_geo.bottom() - dlg_h)
                        
                        dlg.move(final_x, final_y)
                        dlg.activateWindow()
                        curr_y += target_h + padding
                else:
                    # 偶数列 (1, 3, 5...) -> 从下往上排 (交替磁吸对齐)
                    curr_y = limit_y_bottom - target_h
                    for dlg, target_w in col_dlgs:
                        dlg.resize(target_w, target_h)
                        dlg.setUpdatesEnabled(True)
                        
                        dlg_w = dlg.width()
                        dlg_h = dlg.height()
                        
                        final_x = min(current_col_x, screen_geo.right() - dlg_w)
                        final_y = max(screen_geo.top(), min(curr_y, screen_geo.bottom() - dlg_h))
                        
                        dlg.move(final_x, final_y)
                        dlg.activateWindow()
                        curr_y -= (target_h + padding)
                        
                # 往右移一列宽度
                current_col_x += max_target_w + 2
            
        # [✨ 倒序 Z-Order 叠层] 压盖标题栏
        for dlg in reversed(dlgs):
            dlg.raise_()
        
        logger.info(f"📐 [Panel] 已完成 {len(dlgs)} 个详情窗口的阶梯式分栏(磁吸微调)联排。")

    def _set_global_show_reason(self, val):
        """全局形态详情开关同步 - 被子弹窗调用"""
        self._global_show_reason = val
        # 同步主界面个股列表
        self.stock_table.setColumnHidden(8, not val)
        if val: self.stock_table.setColumnWidth(8, 120)
        
        for dlg in self._detail_dialogs.values():
            if hasattr(dlg, 'apply_show_reason_manual'):
                dlg.apply_show_reason_manual(val)
        # 自动适配存盘
        self._trigger_save_ui()

    def _get_synthetic_score(self, ts):
        """[🚀 性能加速版] 动态合成显示分数"""
        try:
            main_score = ts.score
            
            # [NEW] 针对 V-Reversal 预处理池的高频过滤与重核
            v_pool = set()
            if self.detector and self.detector.realtime_service and hasattr(self.detector.realtime_service, 'kline_cache'):
                v_pool = self.detector.realtime_service.kline_cache.get_v_reversal_pool()
            
            if ts.code in v_pool:
                # 命中 V反池，强行赋予基础活跃分，突破静默状态
                main_score = max(main_score, 85.0)

            if main_score < 0.01:
                activity_score = (getattr(ts, 'signal_count', 0) * 1.5) + (abs(ts.current_pct) * 0.2)
                return max(activity_score, getattr(ts, 'momentum_score', 0) * 0.05)
            return main_score
        except AttributeError:
            return 0.0

    def _execute_linkage(self, code, name="", source="racing_panel"):
        if not code or self._select_code == str(code):
            return
        self._select_code = str(code)
        if self.stock_sender:
            try:
                self.stock_sender.send(str(code))
            except Exception: pass
        
        if self.on_code_callback:
            try:
                if self.main_app and hasattr(self.main_app, 'tk_dispatch_queue'):
                    if getattr(self.main_app, "_vis_enabled_cache", False):
                        if hasattr(self.main_app, 'open_visualizer'):
                            self.main_app.tk_dispatch_queue.put(lambda: self.main_app.open_visualizer(str(code)))
                    self.main_app.tk_dispatch_queue.put(lambda: self.on_code_callback(str(code)))
                else:
                    self.on_code_callback(str(code))
            except Exception: pass

    def set_status_prefix(self, prefix: str):
        """[🚀 状态锁] 允许外部(如 Replay 脚本)注入自定义状态前缀，防止 UI 渲染心跳时跳回默认值"""
        self._status_prefix = prefix

    def update_market_stats(self, stats: dict):
        """接收外部传输的系统级全盘温度及涨跌并渲染到顶部时间组件上"""
        if hasattr(self, 'timeline'):
            self.timeline.update_market_stats(stats)

    @staticmethod
    def _snapshot_racing_tick(ts):
        """Scalar GUI snapshot: no history deque, custom columns or copy protocol."""
        from types import SimpleNamespace
        fields = ('code', 'name', 'category', 'score', 'signal_count', 'pct_diff',
                  'dff', 'price_anchor', 'last_close', 'low_day', 'open_price',
                  'momentum_score', 'market_role', 'first_breakout_ts', 'pattern_hint')
        row = {key: getattr(ts, key, '' if key in
               ('code', 'name', 'category', 'market_role', 'pattern_hint') else 0.0)
               for key in fields}
        row['current_price'] = ts.current_price
        row['current_pct'] = ts.current_pct
        return SimpleNamespace(**row)

    def update_visuals(self):
        if not self.detector: return
        replay_stats = getattr(self.detector, '_replay_market_stats', None)
        if replay_stats is not None and replay_stats is not getattr(self, '_last_replay_market_stats', None):
            self.update_market_stats(replay_stats)
            self._last_replay_market_stats = replay_stats
        if self._is_rendering: return
        
        curr_time = getattr(self.detector, 'last_data_ts', 0)
        is_simulation = getattr(self.detector, 'simulation_mode', False) or getattr(self.detector, 'in_history_mode', False)
        
        # --- [⚡ 核心生命周期：心跳驱动自启动逻辑] ---
        if not self.detector._lock.acquire(blocking=False):
            return  # Leave the last frame visible while scoring publishes its result.
        try:
            has_data = len(self.detector._tick_series) > 0
        finally:
            self.detector._lock.release()
            
        if has_data:
            # A. 恢复今日已有历史 (日期敏感)
            if self._auto_restore_pending:
                self._auto_restore_pending = False
                if self._anchor_history:
                    last_snap = self._anchor_history[-1]
                    # 判断最后一点是否是今日
                    dt_last = datetime.datetime.fromtimestamp(last_snap.get('ts', 0)).date()
                    dt_now = datetime.datetime.fromtimestamp(curr_time).date()
                    
                    if dt_last == dt_now:
                        last_idx = len(self._anchor_history) - 1
                        if self._apply_history_anchor(last_idx):
                            logger.info(f"🚀 [Panel] 检测到今日历史，已自动同步至最近起点 ({last_idx+1})。")
                    else:
                        logger.debug(f"ℹ️ [Panel] 历史最后一点为 {dt_last}，非今日({dt_now})，跳过自动恢复。")
            
            # B. 启动时自动捕捉首个新起点 (如果今日历史为空)
            elif self._auto_capture_today_first:
                self._auto_capture_today_first = False 
                
                # 检查今日是否有记录
                has_today = False
                if self._anchor_history:
                    dt_last = datetime.datetime.fromtimestamp(self._anchor_history[-1].get('ts', 0)).date()
                    dt_now = datetime.datetime.fromtimestamp(curr_time).date()
                    if dt_last == dt_now: has_today = True
                
                if not has_today:
                    snap = self._create_anchor_snapshot()
                    if snap and len(snap.get("c", [])) > 10:
                        self._add_to_history(snap)
                        self._apply_history_anchor(len(self._anchor_history)-1)
                        logger.info("✨ [Panel] 启动观测到今日首波行情，已自动创建并激活今日首个起点。")
            
            # C. 处理之前的待处理强制恢复任务 (用户点击驱动)
            if self._pending_auto_restore_idx >= 0:
                idx = self._pending_auto_restore_idx
                self._pending_auto_restore_idx = -1 
                self._apply_history_anchor(idx)

        # [NEW] 自动捕捉首个起点 (仅在历史为空时执行一次，优先于版本检查)
        curr_time = getattr(self.detector, 'last_data_ts', 0)
        if curr_time > 0 and not self._anchor_history:
            snap = self._create_anchor_snapshot()
            # [🚀 极限压缩] 使用 'c' 列表长度判定
            if snap and len(snap.get("c", [])) > 0:
                self._add_to_history(snap)
                self._apply_history_anchor(0)
                logger.debug(f"🚩 [Panel] 捕获并激活全天首个起点 ({len(snap['c'])} 只个股)。")

        now = time.time()
        if now - self._last_ui_update_ts < 0.1:
            if self._table_highlights: self._refresh_fading_only() 
            return
        self._last_ui_update_ts = now
        
        # [NEW] 🧬 更新 🧬 SBC 基因报警实时统计
        if hasattr(self, 'card_sbc_stats') and self.detector and self.detector.realtime_service:
            tracker = getattr(self.detector.realtime_service, 'emotion_tracker', None)
            if tracker:
                reg = getattr(tracker, '_sbc_signals_registry', {})
                sbc_count = len(reg)
                self.card_sbc_stats.setText(f"🧬 实时基因报警: {sbc_count}")
                # 如果有报警，使用更醒目的边框亮色
                if sbc_count > 0:
                    self.card_sbc_stats.setStyleSheet("""
                        QPushButton { 
                            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #8B0000, stop:1 #FF4500); 
                            color: white; border: 2px solid #FFD700; border-radius: 6px; 
                            font-weight: bold; font-size: 11px; text-align: center;
                        }
                        QPushButton:hover { background: #FF0000; border: 2px solid white; }
                    """)
                else:
                    self.card_sbc_stats.setStyleSheet("""
                        QPushButton { 
                            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4B0082, stop:1 #800080); 
                            color: #00FFCC; border: 1px solid #444; border-radius: 6px; 
                            font-weight: bold; font-size: 11px; text-align: center;
                        }
                        QPushButton:hover { background: #9400D3; border: 1px solid white; color: white; }
                    """)

        curr_ver = getattr(self.detector, 'data_version', 0)
        
        # [NEW] 同步赛马竞技进度时间轴
        if curr_time > 0 and hasattr(self, 'timeline'):
            t_str = datetime.datetime.fromtimestamp(curr_time).strftime("%H:%M:%S")
            # [🚀 状态锁] 优先使用外部注入的 status_prefix，否则根据模式自动判定
            if self._status_prefix:
                prefix = self._status_prefix
            else:
                # [FIX] 兼容 100x 模拟回测模式的标识展示
                prefix = "🎥 录像回放" if is_simulation else "🚩 竞技进度"
            self.timeline.set_time(t_str, prefix=prefix)
            
        # [🚀 标准化时间判定] 使用标准 cct 函数判定交易日与交易时间
        time_hhmm = 0
        if curr_time > 0:
            try:
                # 转换 Unix 时间戳为 HHMM 格式以适配 cct.get_work_time
                time_hhmm = int(datetime.datetime.fromtimestamp(curr_time).strftime("%H%M"))
            except:
                pass
            
        # [NEW] 周期性自动重置基准锚点 (仅在开关开启时执行)
        if self.check_auto_reset.isChecked() and curr_time > 0 and time_hhmm > 0:
            if self._last_anchor_reset_data_ts == 0:
                self._last_anchor_reset_data_ts = curr_time
            
            interval_sec = self._reset_cycle_mins * 60
            # [🚀 修复] 遵循用户要求，回放模式下也使用数据时间戳判定，确保 100x 回放逻辑一致
            if curr_time - self._last_anchor_reset_data_ts > interval_sec:
                # [FIX] 录像回放/回测模式下，直接由数据内的时间戳判断交易时间，不受当前墙上日期限制
                if is_simulation:
                    is_trading_time = (915 <= time_hhmm <= 1130) or (1300 <= time_hhmm <= 1505)
                else:
                    is_trading_time = cct.get_work_time(time_hhmm) and cct.get_trade_date_status()
                
                if is_trading_time:
                    logger.info(f"⏰ [Panel] 到达基准重置周期 ({self._reset_cycle_mins} min), 正在自动录入起点快照并执行刷新...")
                    self._manual_reset_anchors()
                    curr_ver = -1 # 强制后续刷新
                else:
                    # 如果不在交易时间，仅平移重置参考点，避免开盘瞬发触发
                    self._last_anchor_reset_data_ts = curr_time

        # [🚀 优化与边界保护] 同步 cct 阈值修复时间判定逻辑
        is_break = (1130 <= time_hhmm < 1300)
        is_closing = (time_hhmm >= 1505 or (0 < time_hhmm < 915) or is_break)
        
        # 旁路判定：正常跳过渲染的条件
        skip_optimization = (curr_ver == self._last_data_version and curr_time == getattr(self, "_last_rendered_time", 0))
        
        # [🚀 启动保护] 如果是首次启动，无论如何都要跑一遍流程
        if self._first_boot_render:
            is_closing = True # 借用 is_closing 强制通过
            self._first_boot_render = False
            skip_optimization = False
            logger.info("🎬 [Panel] Bootstrap: Initial rendering process triggered.")

        if skip_optimization:
            # [🚀 极速联动补齐] 哪怕跳过渲染逻辑，也要检测子窗同步心跳。
            # 强行确保窗口持有正确的 detector 引用
            for dlg in self._detail_dialogs.values():
                if not dlg.isHidden():
                    if getattr(dlg, 'detector', None) != self.detector:
                        dlg.detector = self.detector

            if time.time() % 3.0 < 0.2:
                self.data_updated.emit()
            if self._table_highlights: self._refresh_fading_only()
            return
        
        self._is_rendering = True
        try:
            if not self.detector._lock.acquire(blocking=False):
                return
            try:
                raw_ts_list = [self._snapshot_racing_tick(ts)
                               for ts in self.detector._tick_series.values()]

                # [READ-ONLY] 宏观查询不再在此处拦截 raw_ts_list，确保后续聚合逻辑使用全量数据

                # [🚀 核心对齐] 获取实时数据的副本并注入面板级锚点，防止被 Detector 异步重写导致涨跌数据归零
                active_sectors = []
                for sec_name, sec_dict in self.detector.active_sectors.items():
                    sd = sec_dict.copy()
                    sd['score_anchor'] = self._sector_score_anchors.get(sec_name, sd.get('score', 0.0))
                    active_sectors.append(sd)


            finally:
                self.detector._lock.release()
            
            # --- [🚀 兜底逻辑] 如果 Detector 处于冷启动(HDF5缺失)，UI 层反向聚合板块 ---
            # 修复：即便 active_sectors 不为空，如果数据极少（例如只有不到3个板块），也尝试从现有个股中补充
            if (not active_sectors or len(active_sectors) < 3) and raw_ts_list:
                temp_sectors = {}
                # 为了加速，仅循环 raw_ts_list
                for ts in raw_ts_list:
                    # 只要有板块信息且不是空数据
                    if not ts.category or (ts.current_pct == 0 and ts.score < 0.1): continue
                    # 容错处理：多种分隔符支持
                    cats = [c.strip() for c in _RE_CAT_SPLIT.split(str(ts.category)) if c.strip()]
                    for cat in cats:
                        if cat not in temp_sectors:
                            temp_sectors[cat] = {
                                'sector': cat, 'score': 0.0, 'leader': '', 
                                'leader_name': '', 'leader_pct': -100.0, 
                                'leader_pct_diff': 0.0,  
                                'score_anchor': self._sector_score_anchors.get(cat, 0.0), # [🚀 修复] 聚合模式下的锚点对齐
                                'count': 0,
                                'followers': [] 
                            }
                        s = temp_sectors[cat]
                        s['count'] += 1
                        
                        # [🚀 分数反推] 简单启发式得分：个股数权重 + 领涨表现
                        # 使得 结构分 不再显示为 0.0
                        ts_contrib = 1.0 + (ts.current_pct / 5.0) if ts.current_pct > 0 else 0.5
                        s['score'] += ts_contrib
                        
                        # 记录所有个股用于后续挑选联动详情
                        s['followers'].append({'name': ts.name, 'pct': ts.current_pct})
                        
                        if ts.current_pct > s['leader_pct']:
                            s['leader_pct'] = ts.current_pct
                            s['leader_name'] = ts.name
                            s['leader'] = ts.code
                            s['leader_pct_diff'] = ts.pct_diff # [FIX] 同步记录龙头的 DFF
                
                # 合并现有的和推算的，并对联动详情排序
                existing_names = {s.get('sector') for s in active_sectors}
                for s_name, s_data in temp_sectors.items():
                    if s_name not in existing_names:
                         # [🚀 评分公式重构] 防止大板块直接 99.9 饱和
                         # 基础分 = log2(个股数) * 12 + 龙头系数
                         import math
                         base_score = math.log2(max(1, s_data['count'])) * 12
                         perf_score = max(0, s_data['leader_pct']) * 2.5
                         s_data['score'] = round(min(base_score + perf_score, 98.5), 1)
                         
                         # 联动详情：排除龙头本身，取前3名非龙头
                         l_code = s_data['leader']
                         f_list = [f for f in s_data['followers'] if f['name'] != s_data['leader_name']]
                         f_list.sort(key=lambda x: x['pct'], reverse=True)
                         s_data['followers'] = f_list[:3]
                         active_sectors.append(s_data)
                
            # --- [🚀 极致同步] 无论数据来源，实时校准板块龙头的最新行情 (Pct / DFF) ---
            ticks_by_code = {ts.code: ts for ts in raw_ts_list}
            for sec in active_sectors:
                leader_code = sec.get('leader')
                if leader_code and leader_code in ticks_by_code:
                    l_ts = ticks_by_code[leader_code]
                    sec['leader_pct'] = l_ts.current_pct
                    sec['leader_name'] = l_ts.name
                    # [🚀 极速重算] 确保 DFF 在应用锚点后立即刷新，不依赖后台周期
                    if l_ts.price_anchor > 0 and l_ts.last_close > 0:
                        sec['leader_pct_diff'] = ((l_ts.current_price - l_ts.price_anchor) / l_ts.last_close) * 100
                    else:
                        sec['leader_pct_diff'] = 0.0

            # # [NEW] 🧬 UI 阶段过滤：仅在显示前对板块表进行裁切
            # if self._is_macro_active:
            #     # 判定逻辑：如果该板块的龙头或其展示的跟随股中有任何一个命中过滤，则保留该板块
            #     filtered_sectors = []
            #     for sec in active_sectors:
            #         involved = [sec.get('leader')] + [f.get('code') for f in sec.get('followers', []) if isinstance(f, dict)]
            #         # 补充对 followers 是字符串列表的兼容
            #         if not any(isinstance(f, dict) for f in sec.get('followers', [])):
            #              involved += [self._name_index.get(f) for f in sec.get('followers', []) if isinstance(f, str)]
                    
            #         if any(c in self._macro_filtered_codes_set for c in involved if c):
            #             filtered_sectors.append(sec)
            #     active_sectors = filtered_sectors

            # --- 2. [WORK-ZONE] 锁外分析计算 ---
            # 宽放个股显示阈值，确保午盘休息时不仅能看到之前的龙头，也能看到活跃个股
            # [NEW] 🧬 UI 阶段过滤：先按原有流程跑完活跃筛选
            if self._is_macro_active and not getattr(self, "_force_full_view", False):
                # 宏观过滤模式下，允许穿透展示所有匹配个股 (不受 0.001/0.05 等活跃阈值限制) 或者是重点个股
                active_ts = [ts for ts in raw_ts_list if ts.code in self._macro_filtered_codes_set or ts.code in self.favorite_stocks]
            else:
                # [FIX] 当执行清空或者查询为空时，还原完整数据集，显示全部数据
                active_ts = raw_ts_list
                self._force_full_view = False # 重置标记
            dist = {"龙头": 0, "确核": 0, "跟涨": 0, "静默": 0}
            
            filtered_ts = []
            role_cache = {}
            sel_cat = self.pie_widget.selected_category
            for ts in active_ts:
                role = get_racing_role(ts)
                role_cache[ts.code] = role
                dist[role] += 1
                if not sel_cat or role == sel_cat or ts.code in self.favorite_stocks:
                    filtered_ts.append(ts)

            # [🚀 性能优化] 预计算所有过滤后个股的合成评分，避免在排序循环中重复计算
            score_cache = {ts.code: self._get_synthetic_score(ts) for ts in filtered_ts}
            
            # 智能级联寻址最精准的 df_all 缓存
            df_all = _get_df_all_cascading(self)

            def flatten_ts(ts):
                # [🚀 结构分展示优化] 统一调用合成评分公式 (命中缓存)
                display_score = score_cache.get(ts.code, 0)
                
                # [NEW] SBC 信号标记
                is_sbc_active = False
                if self.detector and self.detector.realtime_service and self.detector.realtime_service.emotion_tracker:
                    is_sbc_active = ts.code in getattr(self.detector.realtime_service.emotion_tracker, '_sbc_signals_registry', {})

                # [全局自适应] 理由采集
                reason = ""
                if self._global_show_reason:
                    if self.detector and self.detector.realtime_service and self.detector.realtime_service.emotion_tracker:
                        reg = getattr(self.detector.realtime_service.emotion_tracker, '_sbc_signals_registry', {})
                        if ts.code in reg: reason = reg[ts.code].get('desc', '')
                    if not reason: reason = getattr(ts, 'pattern_hint', "")

                # [DFF2 提取] 从全局 df_all 安全提取 dff2 列 (自适应 Fallback 自动计算)
                dff2 = _safe_extract_dff2(df_all, ts.code, self.detector)

                return (ts.code, ts.name, round(display_score, 1), ts.signal_count, ts.current_pct, ts.pct_diff, ts.dff, dff2, is_sbc_active, reason)

            self.stock_table.setUpdatesEnabled(False)
            self.sector_table.setUpdatesEnabled(False)
            try:
                if getattr(self, "_last_dist", None) != dist:
                    self.pie_widget.set_data(dist)
                    self._last_dist = dist.copy()
                
                selected_row = self.stock_table.currentRow()
                selected_item = self.stock_table.item(selected_row, 0)
                selected_code = selected_item.text() if selected_item else ""
                scroll_pos = self.stock_table.verticalScrollBar().value()
                
                sec_row = self.sector_table.currentRow()
                sec_item = self.sector_table.item(sec_row, 0)
                sec_name = sec_item.text() if sec_item else ""
                sec_scroll = self.sector_table.verticalScrollBar().value()

                # --- [🚀 优化2] 手动排序逻辑 (对齐全局与本地) ---
                sort_attr_map = {0:'code', 1:'name', 2:'score', 3:'signal_count', 4:'current_pct', 5:'start_pct', 6:'pct_diff', 7:'dff2'}
                s_attr = sort_attr_map.get(self._sort_col, 'score')
                is_rev = (self._sort_order == Qt.SortOrder.DescendingOrder)
                
                # 执行前提取 SBC 注册表用于排序判定
                tracker = None
                if self.detector and self.detector.realtime_service:
                    tracker = getattr(self.detector.realtime_service, 'emotion_tracker', None)
                sbc_registry = getattr(tracker, '_sbc_signals_registry', {}) if tracker else {}

                # 预计算所有过滤后个股的排序列值，消除排序循环中的锁竞争和复杂运算
                sort_values_cache = {}
                import numpy as np
                low_values = {}
                dff2_values = {}
                if s_attr == 'dff2' and df_all is not None:
                    unique_df = df_all if df_all.index.is_unique else df_all.loc[~df_all.index.duplicated()]
                    low_column = 'llow' if 'llow' in df_all.columns else 'low'
                    if low_column in df_all.columns:
                        low_values = unique_df[low_column].to_dict()
                    if 'dff2' in df_all.columns:
                        dff2_values = unique_df['dff2'].to_dict()
                for ts in filtered_ts:
                    if s_attr == 'score':
                        value = score_cache.get(ts.code, 0.0)
                    elif s_attr == 'start_pct':
                        value = ts.current_pct - ts.pct_diff
                    elif s_attr == 'dff2':
                        low = low_values.get(ts.code)
                        try:
                            low = float(low) if low is not None else ts.low_day
                            if not np.isfinite(low) or low <= 0.001:
                                low = ts.low_day
                            if low <= 0.001:
                                low = ts.open_price
                            if low <= 0.001:
                                low = ts.last_close
                            value = (round((ts.current_price - low) / low * 100, 1)
                                     if ts.current_price > 0.001 and low > 0.001
                                     else dff2_values.get(ts.code, 0.0))
                        except (TypeError, ValueError):
                            value = 0.0
                    else:
                        value = getattr(ts, s_attr, 0.0)
                    if s_attr in ('code', 'name'):
                        value = str(value or ts.code or '')
                    else:
                        try:
                            value = float(value)
                            if not np.isfinite(value):
                                value = 0.0
                        except (TypeError, ValueError):
                            value = 0.0
                    sort_values_cache[ts.code] = {s_attr: value}

                # 执行排行榜处理 (基于过滤后的结果，增加稳定性排序)
                def get_stock_sort_key(ts):
                    # [🚀 排序优先级增强] ⚡(2) > 🔔(1) > 普通(0)
                    has_alert = s_attr == 'name' and get_alert_manager().is_alerted(ts.code)
                    has_sbc = ts.code in sbc_registry
                    prio = 2 if has_sbc else (1 if has_alert else 0)
                    
                    val = sort_values_cache.get(ts.code, {}).get(s_attr, 0.0)
                    
                    if s_attr == 'name':
                        # 确保图标个股在默认降序(Descending)时聚类在顶部
                        return (prio, val, ts.code)
                    return (val, ts.code)
                
                # [🚀 扩展展示] 宏观查询模式下，展示更多命中个股 (100只)，普通模式仅 Top 20
                limit_stock = 100 if self._is_macro_active else 20
                sorted_raw = sorted(filtered_ts, key=get_stock_sort_key, reverse=is_rev)
                # 稳定二次排序：确保重点关注的个股以及龙头在任何情况下都在最顶层优先展示
                def get_favorite_and_role_priority(ts):
                    is_fav = 1 if ts.code in self.favorite_stocks else 0
                    is_leader = 1 if role_cache[ts.code] == "龙头" else 0
                    return (is_fav, is_leader)
                sorted_raw.sort(key=get_favorite_and_role_priority, reverse=True)
                sorted_raw = sorted_raw[:limit_stock]
                flattened_ts = [flatten_ts(ts) for ts in sorted_raw]
                
                self.stock_table.blockSignals(True)
                self.sector_table.blockSignals(True)
                self._update_table_optimized(self.stock_table, flattened_ts)
                
                sort_attr_map_sector = {0:'sector', 1:'score', 2:'avg_pct', 3:'leader_name', 4:'leader_pct', 5:'leader_start_pct', 6:'leader_pct_diff', 7:'leader_dff2'}
                s_attr_sec = sort_attr_map_sector.get(self._sort_col_sector, 'score')
                is_rev_sec = (self._sort_order_sector == Qt.SortOrder.DescendingOrder)
                
                # 预计算板块排序所需的值，彻底规避排序比较时重复提取与互斥锁竞争
                sector_values_cache = {}
                for sec in active_sectors:
                    sec_name = sec.get('sector', '')
                    l_code = sec.get('leader', '')
                    dff2_val = 0.0
                    if l_code:
                        if l_code in sort_values_cache and s_attr == 'dff2':
                            dff2_val = sort_values_cache[l_code]['dff2']
                        else:
                            dff2_val = _safe_extract_dff2(df_all, l_code, self.detector)
                    
                    val_score = sec.get('score', 0.0)
                    val_avg_pct = sec.get('avg_pct_diff', 0.0)
                    val_leader_pct = sec.get('leader_pct', 0.0)
                    val_leader_pct_diff = sec.get('leader_pct_diff', 0.0)
                    
                    sector_values_cache[sec_name] = {
                        'sector': str(sec_name or ''),
                        'score': float(val_score) if val_score is not None else 0.0,
                        'avg_pct': float(val_avg_pct) if val_avg_pct is not None else 0.0,
                        'leader_name': str(sec.get('leader_name', '') or ''),
                        'leader_pct': float(val_leader_pct) if val_leader_pct is not None else 0.0,
                        'leader_start_pct': float(val_leader_pct - val_leader_pct_diff) if (val_leader_pct is not None and val_leader_pct_diff is not None) else 0.0,
                        'leader_pct_diff': float(val_leader_pct_diff) if val_leader_pct_diff is not None else 0.0,
                        'leader_dff2': float(dff2_val)
                    }

                # 全量排序结果
                all_sorted_sectors = sorted(
                    active_sectors, 
                    key=lambda x: (sector_values_cache.get(x.get('sector', ''), {}).get(s_attr_sec, 0.0), x.get('sector', '')), 
                    reverse=is_rev_sec
                )
                # 稳定二次排序：确保重点关注的板块在任何情况下都在最顶层优先展示
                all_sorted_sectors.sort(key=lambda x: 1 if x.get('sector', '') in self.favorite_sectors else 0, reverse=True)



                # [🚀 标注建议] 根据开关执行龙头去重逻辑
                unique_leader_sectors = []
                seen_leaders = set()
                do_dedup = self.check_dedup_leader.isChecked()
                
                for sec in all_sorted_sectors:
                    l_code = sec.get('leader', '')
                    if do_dedup and l_code:
                        if l_code in seen_leaders:
                            continue
                        seen_leaders.add(l_code)
                    
                    unique_leader_sectors.append(sec)
                    # [🚀 扩展展示] 宏观查询模式下，板块也展示更多结果 (100只)
                    limit_sec = 100 if self._is_macro_active else 20
                    if len(unique_leader_sectors) >= limit_sec:
                        break

                self._update_sector_table_optimized(self.sector_table, unique_leader_sectors)
                
                if selected_code:
                    for r in range(self.stock_table.rowCount()):
                        it = self.stock_table.item(r, 0)
                        if it and it.text() == selected_code:
                            if self.stock_table.currentRow() != r: self.stock_table.setCurrentCell(r, 0)
                            break
                if sec_name:
                    for r in range(self.sector_table.rowCount()):
                        it = self.sector_table.item(r, 0)
                        if it and it.text() == sec_name:
                            if self.sector_table.currentRow() != r: self.sector_table.setCurrentCell(r, 0)
                            break
                if abs(self.stock_table.verticalScrollBar().value() - scroll_pos) > 1:
                    self.stock_table.verticalScrollBar().setValue(scroll_pos)
                if abs(self.sector_table.verticalScrollBar().value() - sec_scroll) > 1:
                    self.sector_table.verticalScrollBar().setValue(sec_scroll)
            finally:
                self.stock_table.blockSignals(False)
                self.sector_table.blockSignals(False)
                self.stock_table.setUpdatesEnabled(True)
                self.sector_table.setUpdatesEnabled(True)
            self._last_data_version = curr_ver
            self._last_rendered_time = curr_time
            # [🚀 极速联动] 主面板渲染结束，通知详情窗同步刷新
            self.data_updated.emit()
            
            # [🚀 板块回溯] 定时更新下拉列表中板块的实时得分 (非重绘，仅更新文本)
            if hasattr(self, 'combo_sector_history') and not self._is_updating_history:
                self._is_updating_history = True
                try:
                    today_str = datetime.datetime.now().strftime("%m%d")
                    for i in range(self.combo_sector_history.count()): 
                        old_text = self.combo_sector_history.itemText(i)
                        if "]" in old_text:
                            # 提取板块名 (剥离评分前缀和日期后缀)
                            content = old_text.split("]", 1)[1].strip()
                            parts = content.rsplit(" ", 1)
                            sn = parts[0].strip() if (len(parts) > 1 and parts[1].isdigit() and len(parts[1]) == 4) else content
                            
                            # 获取最新评分
                            sc = self.detector.active_sectors.get(sn, {}).get('score', 0.0)
                            nw = f"[{sc:4.1f}] {sn} {today_str}"
                            if old_text != nw:
                                self.combo_sector_history.setItemText(i, nw)
                finally:
                    self._is_updating_history = False
        except Exception as e:
            import traceback
            logger.error(f"❌ [RacingPanel] Update Error: {e}\n{traceback.format_exc()}")
        finally:
            self._is_rendering = False



    def _update_cell(self, table, row, col, val, color=None, align=None, is_numeric=True, bg_color=None, sort_prio=None, fmt=None, text_override=None):
        it = table.item(row, col)
        
        # [🚀 极限性能] 数值脏检查：跳过昂贵的 f-string 格式化与 setText
        if it and it.data(Qt.ItemDataRole.UserRole) == val:
            changed = False
            if text_override is not None and it.text() != text_override:
                it.setText(text_override)
                changed = True
            if sort_prio is not None and hasattr(it, 'sort_prio') and it.sort_prio != sort_prio:
                it.sort_prio = sort_prio
                changed = True
            if color and it.foreground().color() != color:
                it.setForeground(color)
                changed = True
            if bg_color and it.background().color() != bg_color:
                it.setBackground(bg_color)
                changed = True
            return changed

        text = text_override if text_override is not None else (fmt.format(val) if (fmt and val is not None) else str(val if val is not None else ""))
        if not it:
            if sort_prio is not None:
                it = LabeledStockItem(text, sort_prio) # 专门处理带图标排序
            else:
                it = NumericTableWidgetItem(text) if is_numeric else QTableWidgetItem(text)
            
            it.setData(Qt.ItemDataRole.UserRole, val)
            if color: it.setForeground(color)
            if bg_color: it.setBackground(bg_color)
            if align: it.setTextAlignment(align)
            table.setItem(row, col, it)
            return True
            
        changed = True
        it.setData(Qt.ItemDataRole.UserRole, val)
        it.setText(text)
        
        # [NEW] 同步更新排序优先级
        if sort_prio is not None and hasattr(it, 'sort_prio'):
            it.sort_prio = sort_prio
        if color: it.setForeground(color)
        if bg_color: it.setBackground(bg_color)
        return changed

    def _update_table_optimized(self, table, flattened_data):
        is_first_init = table.rowCount() == 0
        if table.rowCount() != len(flattened_data):
            table.setRowCount(len(flattened_data))
        for i, row_data in enumerate(flattened_data):
            code, name, score, sig, pct, diff, dff, dff2, is_sbc_active, reason = row_data
            
            # [⚡ 报警核验] 针对命中报警或有 SBC 信号 of 个股应用高对比度
            is_generic_alert = get_alert_manager().is_alerted(code)
            is_alerted = is_generic_alert or is_sbc_active
            bg_c = self._UI_CACHE["COLOR_ALERT_BG"] if is_alerted else None
            txt_c = self._UI_CACHE["COLOR_ALERT_TEXT"] if is_alerted else None
            
            # [NEW] SBC 系统标记：⚡在前, 🔔在中, 代码列保持纯净 (权重越大越靠前)
            # 排序优先级: ⚡(2) > 🔔(1) > 普通(0)
            display_code = code
            display_name = name
            sort_p = 0
            
            if is_generic_alert:
                display_name = f"🔔{display_name}"
                sort_p = 1
            if is_sbc_active:
                display_name = f"⚡{display_name}"
                sort_p = 2

            clean_code = code.replace("⭐ ", "").replace("⚡", "").replace("🔔", "").strip()
            if clean_code in self.favorite_stocks:
                display_name = f"⭐ {display_name}"

            self._update_cell(table, i, 0, display_code, color=txt_c, is_numeric=False, bg_color=bg_c)
            self._update_cell(table, i, 1, name, color=txt_c, is_numeric=False, bg_color=bg_c, sort_prio=sort_p, text_override=display_name)
            if self._update_cell(table, i, 2, score, color=self._UI_CACHE["COLOR_GOLD"], fmt="{:.1f}"):
                if not is_first_init: self._table_highlights[("stock", code, 2)] = time.time()
            self._apply_flash_effect(table.item(i, 2), ("stock", code, 2))
            if self._update_cell(table, i, 3, sig, color=self._UI_CACHE["COLOR_CYAN"], align=Qt.AlignmentFlag.AlignCenter, fmt="{}"):
                if not is_first_init: self._table_highlights[("stock", code, 3)] = time.time()
            self._apply_flash_effect(table.item(i, 3), ("stock", code, 3))
            c_pct = self._UI_CACHE["COLOR_RED"] if pct > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if pct < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 4, pct, color=c_pct, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("stock", code, 4)] = time.time()
            self._apply_flash_effect(table.item(i, 4), ("stock", code, 4))
            # 6. DFF (强制使用切片涨幅 diff, 确保锚点变动时 UI 100% 同步)
            c_dff = self._UI_CACHE["COLOR_RED"] if diff > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if diff < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 6, diff, color=c_dff, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("stock", code, 6)] = time.time()
            self._apply_flash_effect(table.item(i, 6), ("stock", code, 6))

            # 7. DFF2 (实时从 df_all 读取)
            c_dff2 = self._UI_CACHE["COLOR_RED"] if dff2 > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if dff2 < -0.001 else Qt.GlobalColor.white)
            if is_alerted: c_dff2 = txt_c
            if self._update_cell(table, i, 7, dff2, color=c_dff2, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("stock", code, 7)] = time.time()
            self._apply_flash_effect(table.item(i, 7), ("stock", code, 7))

            # [全局自适应] 第 8 列：形态理由
            if self._global_show_reason:
                c_reason = self._UI_CACHE["COLOR_CYAN"] if ("🚀" in reason or "🔥" in reason) else QColor("#AAAAAA")
                if is_alerted: c_reason = self._UI_CACHE["COLOR_ALERT_TEXT"]
                self._update_cell(table, i, 8, reason, color=c_reason, bg_color=bg_c)
            
            # 使用本次切片的 diff 来反推当时起点的涨幅
            l_start_pct = pct - diff
            c_start = self._UI_CACHE["COLOR_RED"] if l_start_pct > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if l_start_pct < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 5, l_start_pct, color=c_start, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("stock", code, 5)] = time.time()
            self._apply_flash_effect(table.item(i, 5), ("stock", code, 5))

    def _update_sector_table_optimized(self, table, sectors):
        """[PERF] 板块表极限渲染优化"""
        is_first_init = table.rowCount() == 0
        if table.rowCount() != len(sectors):
            table.setRowCount(len(sectors))
            
        df_all = _get_df_all_cascading(self)
            
        for i, sec in enumerate(sectors):
            s_name = sec.get('sector', '未知')
            display_s_name = f"⭐ {s_name}" if s_name in self.favorite_sectors else s_name
            self._update_cell(table, i, 0, s_name, is_numeric=False, text_override=display_s_name)
            
            # 1. 强度得分
            score = round(sec.get('score', 0), 1)
            if self._update_cell(table, i, 1, score, color=self._UI_CACHE["COLOR_GOLD"], fmt="{:.1f}"):
                if not is_first_init: self._table_highlights[("sector", s_name, 1)] = time.time()
            self._apply_flash_effect(table.item(i, 1), ("sector", s_name, 1))

            # 2. 涨跌 (板块内个股平均涨跌幅)
            avg_pct_diff = sec.get('avg_pct_diff', 0.0)
            c_diff = self._UI_CACHE["COLOR_RED"] if avg_pct_diff > 0.0 else (self._UI_CACHE["COLOR_GREEN"] if avg_pct_diff < 0.0 else Qt.GlobalColor.white)
            
            if self._update_cell(table, i, 2, avg_pct_diff, color=c_diff, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("sector", s_name, 2)] = time.time()
            self._apply_flash_effect(table.item(i, 2), ("sector", s_name, 2))
                
            # 3. 领涨龙头
            l_total_pct = sec.get('leader_pct', 0.0)
            l_dff = sec.get('leader_pct_diff', 0.0)
            l_start_pct = l_total_pct - l_dff
            leader_display = f"{sec.get('leader_name')} ({sec.get('leader')})"
            self._update_cell(table, i, 3, leader_display, is_numeric=False)
                
            # 4. 龙头总涨幅
            c_pct = self._UI_CACHE["COLOR_RED"] if l_total_pct > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if l_total_pct < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 4, l_total_pct, color=c_pct, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("sector", s_name, 4)] = time.time()
            self._apply_flash_effect(table.item(i, 4), ("sector", s_name, 4))
            
            # 5. 起点涨幅
            c_start = self._UI_CACHE["COLOR_RED"] if l_start_pct > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if l_start_pct < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 5, l_start_pct, color=c_start, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("sector", s_name, 5)] = time.time()
            self._apply_flash_effect(table.item(i, 5), ("sector", s_name, 5))

            # 6. 龙头DFF (纯净显示)
            c_dff = self._UI_CACHE["COLOR_RED"] if l_dff > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if l_dff < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 6, l_dff, color=c_dff, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("sector", s_name, 6)] = time.time()
            self._apply_flash_effect(table.item(i, 6), ("sector", s_name, 6))

            # 7. 龙头DFF2 (新增)
            l_code = sec.get('leader', '')
            l_dff2 = _safe_extract_dff2(df_all, l_code, self.detector) if l_code else 0.0
            c_dff2 = self._UI_CACHE["COLOR_RED"] if l_dff2 > 0.001 else (self._UI_CACHE["COLOR_GREEN"] if l_dff2 < -0.001 else Qt.GlobalColor.white)
            if self._update_cell(table, i, 7, l_dff2, color=c_dff2, fmt="{:+.2f}%"):
                if not is_first_init: self._table_highlights[("sector", s_name, 7)] = time.time()
            self._apply_flash_effect(table.item(i, 7), ("sector", s_name, 7))

            # 8. 联动详情
            followers = sec.get('followers', [])
            f_items = []
            for f in followers[:3]:
                f_name = f.get('name') or ""
                if not f_name:
                    ts_ref = self.detector._tick_series.get(f.get('code'))
                    if ts_ref: f_name = ts_ref.name
                if not f_name: f_name = f.get('code', "")
                f_items.append(f"{f_name}({f['pct']:+.1f}%)")
            
            f_txt = ",".join(f_items)
            if self._update_cell(table, i, 8, f_txt, is_numeric=False):
                if not is_first_init: self._table_highlights[("sector", s_name, 8)] = time.time()
            self._apply_flash_effect(table.item(i, 8), ("sector", s_name, 8))

    def _refresh_fading_only(self):
        if not self._table_highlights: return
        for key in list(self._table_highlights.keys()):
            table_type, group_id, col = key
            table = self.stock_table if table_type == "stock" else self.sector_table
            found_row = -1
            for r in range(table.rowCount()):
                it0 = table.item(r, 0)
                if it0 and it0.text() == group_id:
                    found_row = r
                    break
            if found_row != -1:
                item = table.item(found_row, col)
                if item: self._apply_flash_effect(item, key)
            else: self._table_highlights.pop(key, None)

    def _apply_flash_effect(self, item, key):
        if item is None: return
        now = time.time()
        last_t = self._table_highlights.get(key, 0)
        if last_t == 0:
            item.setBackground(QColor(0, 0, 0, 0))
            return
        diff = now - last_t
        if diff < 0.6: 
            alpha = int(max(0, (0.6 - diff) / 0.6) * 60)
            item.setBackground(QColor(255, 215, 0, alpha))
        else:
            item.setBackground(QColor(0, 0, 0, 0))
            self._table_highlights.pop(key, None)

if __name__ == "__main__":
    from PyQt6.QtWidgets import QApplication
    app = QApplication(sys.argv)
    window = BiddingRacingRhythmPanel()
    window.show()
    sys.exit(app.exec())

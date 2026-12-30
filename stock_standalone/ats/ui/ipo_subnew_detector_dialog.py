# -*- coding: utf-8 -*-
"""
ats/ui/ipo_subnew_detector_dialog.py
------------------------------------
新股次新股超短检测工具主窗口 (SBC 极限 10日 VWAP 预判与异动引擎)
- 独立进程原生顶级桌面窗口，不拖累 ATS 主界面；
- 默认检测全市场新股与次新股；
- 实时捕捉在 VWAP 走平 1~3 天蓄势 (预下单) 与在 VWAP 之上回踩不碰 (极限买点)；
- 结合大趋势 K 线支撑与启动标签；
- 支持手动输入代码、ATS 跨进程一键发送、双击一键调出 SBC 10d VWAP 走势。
"""

import os
import sys
import json
import re
import time
import math
import logging
import warnings
import threading
from datetime import datetime
from collections import deque
from ctypes.wintypes import MSG
from typing import List, Dict, Optional, Set, Any, Tuple
import pandas as pd

# 全局深度屏蔽高频指标计算中的 PerformanceWarning 与 SettingWithCopyWarning
try:
    pd.options.mode.chained_assignment = None
    if hasattr(pd, 'errors') and hasattr(pd.errors, 'PerformanceWarning'):
        warnings.filterwarnings('ignore', category=pd.errors.PerformanceWarning)
except Exception:
    pass
warnings.filterwarnings('ignore', message='.*DataFrame is highly fragmented.*')
warnings.filterwarnings('ignore', message='.*A value is trying to be set on a copy of a slice from a DataFrame.*')

from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QLineEdit, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QMessageBox, QFrame,
    QMenu, QApplication, QPlainTextEdit, QComboBox, QSizePolicy
)
from PyQt6.QtCore import Qt, QTimer, QThread, QEvent, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QKeySequence, QShortcut, QAction

from tk_gui_modules.qt_table_utils import NumericTableWidgetItem
from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock


class IPONumericTableWidgetItem(NumericTableWidgetItem):
    """专用数值单元格，确保点击表头按真实 float/int 排序，显示带格式化文本"""
    def __init__(self, display_text: str, raw_val: float):
        super().__init__(display_text)
        self.raw_val = raw_val

    def data(self, role: int):
        if role == Qt.ItemDataRole.EditRole:
            return self.raw_val
        return super().data(role)

from concurrent.futures import ThreadPoolExecutor, as_completed

from ats.ui.base_table import BaseATSTableWidget
from ats.strategy.ipo_vwap_detector_engine import (
    IPOVWAPDetectorEngine, VWAPDetectorSignal, resolve_fast_ipo_name
)
from ats.strategy.ipo_trading_center import IPOTradingCenter
from ats.alert_notifier import AlertNotifier
from ats.ui.styles import load_config_node, save_config_node, TOOLTIP_STYLE, apply_dark_tooltip_palette
from ats.ui.ipo_detector_ipc import (
    IPO_RESTORE_DOCK_MESSAGE,
    get_ipo_detector_layout_file,
    pop_queued_stocks,
    pop_trim_memory_request,
    report_ipo_detector_trim_result,
    update_detector_heartbeat
)
from ats.new_stock_fetcher import NewStockFetcher

logger = logging.getLogger("IPODetectorUI")


def is_stock_actually_listed(code: str, is_manual: bool = False) -> bool:
    """
    严密判定标的是否真正已在二级市场上市交易 (P0 核心拦截)
    - 操盘手手工添加标的拥有最高意志绝对信任免检权；
    - 坚决杜绝未上市股票 (待上市/待申购/发行未上市) 进入超短检测池；
    - 剔除虚拟无盘口代码 (如 920295)。
    """
    if is_manual:
        return True
    c_str = str(code).zfill(6)
    if c_str == "920295" or c_str.startswith("N"):
        return False
    try:
        fetcher = NewStockFetcher.get_instance()
        ipo_dict = getattr(fetcher, "_cached_ipo_dict", {})
        info = ipo_dict.get(c_str)
        if info:
            ld = str(info.get("listing_date") or "").strip()
            today_str = datetime.now().strftime("%Y-%m-%d")
            # 只有当上市日期明确存在且严格大于今天时，才认定为尚未上市交易
            if ld and len(ld) >= 8 and ld > today_str:
                return False
            return True
    except Exception:
        pass
    return True


def get_ipo_detector_extra_cols() -> List[str]:
    """获取 ats_col 排除基础固定列后的自定义追加列"""
    try:
        from JohnsonUtil import commonTips as cct
        cfg_cols = getattr(cct, 'ats_col', []) or getattr(cct.CFG, 'ats_col', []) or []
    except Exception:
        cfg_cols = ['win', 'dff', 'ch_bc2']
    BASE_EXCLUDE = {
        'code', 'name', 'price', 'close', 'now', 'trade', 'pct', 'percent', 'vwap', 'vwap_diff', 
        'structure', 'trend', 'signal', 'stop_loss', 'desc', 'time', 'action'
    }
    extra = []
    seen = set(BASE_EXCLUDE)
    for c in cfg_cols:
        c_str = str(c).strip()
        if c_str and c_str.lower() not in seen:
            extra.append(c_str)
            seen.add(c_str.lower())
    return extra


def get_ipo_detector_table_headers(extra_cols: Optional[List[str]] = None) -> List[str]:
    if extra_cols is None:
        extra_cols = get_ipo_detector_extra_cols()
    try:
        from JohnsonUtil import commonTips as cct
        col_map = getattr(cct, 'vis_column_map', {}) or {}
    except Exception:
        col_map = {}

    base_left = [
        "代码", "名称", "现价", "涨跌幅", "10d VWAP", "VWAP偏离",
        "VWAP结构形态", "大趋势K线状态", "信号评级", "极窄止损位"
    ]
    extra_headers = [col_map.get(c, col_map.get(c.lower(), c)) for c in extra_cols]
    velocity_headers = ["时段涨速%", "区间换手%", "区间量比", "多周期情绪", "趋势攻角"]
    base_right = [
        "操作建议 / 为什么 (预下单逻辑)", "更新时间", "快捷操作"
    ]
    return base_left + extra_headers + velocity_headers + base_right


def get_ipo_detector_default_widths(extra_cols: Optional[List[str]] = None) -> List[int]:
    """与其它主力 Tab 100% 对齐的默认极窄模式列宽 (紧凑规整，杜绝空隙与撕裂)"""
    if extra_cols is None:
        extra_cols = get_ipo_detector_extra_cols()
    # 基础 10 列 (极窄模式):
    # 代码(55), 名称(78), 现价(52), 涨跌%(50), 10d VWAP(52), VWAP偏离(52), VWAP形态(68), 大趋势(80), 信号评级(62), 止损位(52)
    base_widths = [55, 78, 52, 50, 52, 52, 68, 80, 62, 52]
    # 动态扩展列 (每个极窄 50)
    extra_widths = [50] * len(extra_cols)
    # 新股检测器10日VWAP窗口指标: 区间涨速、区间换手、区间量比、多周期情绪、趋势攻角
    velocity_widths = [58, 52, 48, 72, 62]
    # 右侧: 预下单逻辑(220), 更新时间(52), 快捷操作(88)
    right_widths = [220, 52, 88]
    return base_widths + extra_widths + velocity_widths + right_widths


class IPODetectorTableWidget(BaseATSTableWidget):
    """
    【专用超短检测高响应表格】
    - 统一继承 BaseATSTableWidget，拥有全 ATS 标准的丝滑列宽调整与一体化联动
    - 统一支持键盘方向键 (Up/Down) 极速逐行导航与智能联动；
    - 统一支持键盘翻页键 (PageUp/PageDown) 视口按页跨行极速翻页；
    - 统一支持回车 (Return/Enter) 强制刷新联动；
    - 操盘手明确指示：“不用优先显示，标记显示在name上，有颜色标记也可以，点击name排序优先即可”；
    - 点击其他列 (涨跌幅/现价等) 完全自然排序；点击名称列 (col == 1) 手工标的高权重优先排在前！
    """
    def __init__(self, parent_dialog=None):
        super().__init__(parent_dialog)
        self.dialog = parent_dialog

    def sortItems(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder):
        """操盘手专属排序：普通列完全自然排序；点击名称列 (col == 1) 优先聚集手工标的"""
        super().sortItems(column, order)
        if column == 1 and self.dialog and getattr(self.dialog, "manual_codes", None):
            self._pin_manual_to_top_for_name_column(order)

    def _pin_manual_to_top_for_name_column(self, order: Qt.SortOrder):
        """点击名称列时，手工标的高权重置顶优先排列"""
        try:
            manual_set = set(self.dialog.manual_codes)
            if not manual_set:
                return
            row_cnt = self.rowCount()
            if row_cnt <= 1:
                return

            current_row = self.currentRow()
            current_code = ""
            if current_row >= 0:
                it = self.item(current_row, 0)
                if it:
                    current_code = "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6)

            sorted_codes = []
            for r in range(row_cnt):
                it = self.item(r, 0)
                if it:
                    c = "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6)
                    sorted_codes.append(c)

            manual_sorted = [c for c in sorted_codes if c in manual_set]
            others_sorted = [c for c in sorted_codes if c not in manual_set]
            final_codes = manual_sorted + others_sorted

            if final_codes != sorted_codes:
                self.dialog.monitored_codes = final_codes
                self.dialog._rebuild_table_rows()
                if self.horizontalHeader():
                    self.horizontalHeader().setSortIndicator(1, order)
                if current_code:
                    for r in range(self.rowCount()):
                        it = self.item(r, 0)
                        if it and "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6) == current_code:
                            self.setCurrentCell(r, 0)
                            break
        except Exception as e:
            logger.debug(f"名称列排序手工标的置顶异常: {e}")

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            if self.dialog and hasattr(self.dialog, "_handle_navigation_key"):
                if self.dialog._handle_navigation_key(key):
                    event.accept()
                    return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            curr = self.currentRow()
            if curr >= 0 and self.dialog and hasattr(self.dialog, "_trigger_linkage_for_row"):
                self.dialog._trigger_linkage_for_row(curr, force=True)
                event.accept()
                return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        """表格尺寸变动事件：通知父窗口自适应重新计算列宽，消灭全屏黑边"""
        super().resizeEvent(event)
        if self.dialog and hasattr(self.dialog, "adjust_columns_to_viewport"):
            self.dialog.adjust_columns_to_viewport()


class IPOScanWorker(QThread):
    """【🚀 批量分组多进程+多线程分析 Worker】多进程批量获取日线 + 多线程并发跑策略，极限性能秒级完成"""
    stock_analyzed = pyqtSignal(object)           # 单只信号 (向下兼容)
    batch_analyzed = pyqtSignal(list)             # 整组信号批量输出 (List[VWAPDetectorSignal])
    scan_finished = pyqtSignal(int, float, object)# 总数, 耗时秒, 性能审计字典
    perf_log_emitted = pyqtSignal(str)            # 实时性能审计文本信号 (逐批次实时推送 UI)

    def __init__(self, codes: List[str], batch_size: int = 8, perf_log_enabled: bool = False,
                 segment_mode: str = "15m"):
        super().__init__()
        self.codes = list(codes)
        self.batch_size = max(1, min(batch_size, 32))
        self.perf_log_enabled = perf_log_enabled
        self.segment_mode = segment_mode
        self.is_running = True
        self.engine = IPOVWAPDetectorEngine.get_instance()

    def run(self):
        t0 = time.time()
        count = 0
        if not self.codes:
            self.scan_finished.emit(0, 0.0, {})
            return

        # 0. 在并发跑策略前预热解析所有标的名称，100% 写入内存字典，杜绝工作线程中多线程并发 I/O
        try:
            from ats.strategy.ipo_vwap_detector_engine import preload_ipo_stock_names
            preload_ipo_stock_names(self.codes)
        except Exception:
            pass

        # 1. 将全量代码切分成若干批次 (批量分组计算，杜绝单只零碎调度浪费性能)
        try:
            from ats.tdx_realtime_fetcher import TDXGlobalCachePool
            pool = TDXGlobalCachePool.get_instance(startup_codes=self.codes)
            pool._ensure_startup_codes_loaded(self.codes)
        except Exception as exc:
            logger.debug("新股批量历史缓存预载异常: %s", exc)
        batches = [self.codes[i:i + self.batch_size] for i in range(0, len(self.codes), self.batch_size)]
        tot_day_ms = 0.0
        tot_60f_ms = 0.0
        tot_bars_ms = 0.0
        tot_strat_ms = 0.0
        all_stock_costs = []
        linkage_records = []

        start_msg = f"[IPO-SCAN] 启动批量顺序扫描: 共 {len(self.codes)} 只标的 | 切分 {len(batches)} 组 (每组至多 {self.batch_size} 只)"
        if self.perf_log_enabled:
            print(f"\n[IPO-PERF] ------------------------------------------------------------", flush=True)
            print(f"[IPO-PERF] {start_msg}", flush=True)
        self.perf_log_emitted.emit(f"[IPO-PERF] {start_msg}")

        for b_idx, batch_codes in enumerate(batches):
            if not self.is_running:
                break

            t_batch_start = time.perf_counter()

            # ── 步骤 A: 批量顺序读取日线 fastohlc 原始数据 (纯内存与本地 txt，零 H5，零锁) ──
            t_day_start = time.perf_counter()
            day_df_map = {}
            try:
                from ats.strategy.ipo_vwap_detector_engine import batch_fetch_day_kline_fast
                day_df_map = batch_fetch_day_kline_fast(batch_codes, dl=60)
            except Exception as e_mp:
                logger.debug(f"批量预取批次 {b_idx} 日线异常: {e_mp}")
            t_day_ms = (time.perf_counter() - t_day_start) * 1000
            tot_day_ms += t_day_ms

            # ── 步骤 A2: 复用 TDXRealtimeFetcher 30秒缓存，顺序预取真实 60F ──
            t_60f_start = time.perf_counter()
            kline_60m_map = {}
            try:
                from ats.strategy.ipo_vwap_detector_engine import batch_fetch_60m_kline_fast
                kline_60m_map = batch_fetch_60m_kline_fast(batch_codes, count=160)
            except Exception as exc_60f:
                logger.debug(f"批量预取批次 {b_idx} 真实60F异常: {exc_60f}")
            t_60f_ms = (time.perf_counter() - t_60f_start) * 1000
            tot_60f_ms += t_60f_ms

            # ── 步骤 B: 纯单线程顺序跑策略计算 (对齐 --sbc-holdings，零线程池竞争，安全稳定) ──
            t_strat_start = time.perf_counter()
            batch_results = []
            for c in batch_codes:
                if not self.is_running:
                    break
                try:
                    sig = self._analyze_one(c, day_df_map.pop(c, None), kline_60m_map.pop(c, None))
                    if sig:
                        batch_results.append(sig)
                        count += 1
                        extra = getattr(sig, "extra_data", {}) or {}
                        linkage_records.append({
                            "symbol": getattr(sig, "code", ""),
                            "name": getattr(sig, "name", ""),
                            "signal_type": getattr(sig, "signal_type", ""),
                            "signal_tier": getattr(sig, "signal_tier", ""),
                            "horse_race_score": getattr(sig, "horse_race_score", None),
                            "horse_race_rank": getattr(sig, "horse_race_rank", None),
                            "is_ipo_first_day": getattr(sig, "is_ipo_first_day", False),
                            "source_bar_as_of": extra.get("ipo_source_bar_as_of", ""),
                        })
                        p_bars = sig.extra_data.get("_perf_bars_ms", 0.0)
                        p_strat = sig.extra_data.get("_perf_strat_ms", 0.0)
                        p_tot = sig.extra_data.get("_perf_total_ms", 0.0)
                        tot_bars_ms += p_bars
                        tot_strat_ms += p_strat
                        all_stock_costs.append((sig.code, p_tot, p_bars, p_strat))
                except Exception as e:
                    logger.debug(f"分析单股异常: {e}")

            t_batch_total_ms = (time.perf_counter() - t_batch_start) * 1000

            # 批次性能日志
            batch_stock_costs = [item for item in all_stock_costs if item[0] in batch_codes]
            batch_stock_costs.sort(key=lambda x: x[1], reverse=True)
            top3 = batch_stock_costs[:3]
            top3_str = " | ".join(f"{c}(总{t:.0f}ms/分时{b:.0f}ms)" for c, t, b, s in top3)
            codes_summary = ",".join(batch_codes)
            batch_log = f"[IPO-SCAN] 批次 {b_idx + 1}/{len(batches)} ({len(batch_codes)}只: {codes_summary}) | 日线预取: {t_day_ms:.1f}ms | 60F预取: {t_60f_ms:.1f}ms | 批次总耗时: {t_batch_total_ms:.1f}ms (均{t_batch_total_ms / max(1, len(batch_codes)):.1f}ms/只)"
            if top3:
                batch_log += f"\n   └─ 耗时 Top3: {top3_str}"

            if self.perf_log_enabled:
                print(f"[IPO-PERF] {batch_log}", flush=True)
            self.perf_log_emitted.emit(f"[IPO-PERF] {batch_log}")

            # ── 步骤 C: 整组批量交付 UI ──
            if batch_results:
                self.batch_analyzed.emit(batch_results)
            day_df_map.clear()
            kline_60m_map.clear()

        if self.is_running and not getattr(self, "force_refresh", False):
            try:
                from JohnsonUtil import commonTips as cct
                from system_linkage_context import SystemLinkageContextClient, build_ipo_linkage_evidence

                evidence = build_ipo_linkage_evidence(linkage_records, len(self.codes))
                if evidence:
                    trade_date, as_of, payload = evidence
                    publisher = SystemLinkageContextClient(cct)
                    if publisher.prepare_source_publisher():
                        publisher.publish_source_snapshot("ats.ipo", trade_date, as_of, payload)
                        threading.Thread(
                            target=publisher.flush_pending_source_evidence,
                            name="ATSIPOLinkagePublisher", daemon=True,
                        ).start()
            except Exception as exc:
                logger.debug("ATS IPO context evidence remains unavailable: %s", exc, exc_info=True)

        cost = time.time() - t0
        all_stock_costs.sort(key=lambda x: x[1], reverse=True)
        global_top3 = all_stock_costs[:3]

        perf_summary = {
            "day_ms": tot_day_ms,
            "60f_ms": tot_60f_ms,
            "bars_ms": tot_bars_ms,
            "strat_ms": tot_strat_ms,
            "batches": len(batches),
            "top3": [(c, t) for c, t, b, s in global_top3],
            "avg_ms": (cost * 1000) / max(1, count)
        }

        top3_report = " | ".join(f"{c}({t:.0f}ms)" for c, t in perf_summary["top3"])
        summary_log = f"🏁 全量扫描结束: 共 {count} 只标的 | 总耗时: {cost:.2f}s | 日线: {tot_day_ms:.0f}ms | 60F: {tot_60f_ms:.0f}ms | 分时: {tot_bars_ms:.0f}ms | 策略: {tot_strat_ms:.0f}ms | 均{perf_summary['avg_ms']:.1f}ms/只"
        if top3_report:
            summary_log += f"\n🏆 全局瓶颈 Top3: {top3_report}"

        if self.perf_log_enabled:
            print(f"[IPO-PERF] {summary_log}", flush=True)
            print(f"[IPO-PERF] ══════════════════════════════════════════════════════════════════\n", flush=True)
        self.perf_log_emitted.emit(f"[IPO-PERF] {summary_log}")

        self.scan_finished.emit(count, cost, perf_summary)

    def _analyze_one(self, code: str, day_df: Optional[pd.DataFrame] = None,
                     df_60m: Optional[pd.DataFrame] = None) -> Optional[VWAPDetectorSignal]:
        if not self.is_running:
            return None
        return self.engine.analyze_stock(
            code, day_df=day_df, df_60m=df_60m, segment_mode=self.segment_mode,
            force_refresh=getattr(self, "force_refresh", False)
        )

    def stop(self):
        self.is_running = False


class IPOSubnewDetectorDialog(QMainWindow):
    """新股次新股超短检测独立主窗口"""
    _stream_ui_update_requested = pyqtSignal(object)

    def __init__(self, initial_code: Optional[str] = None):
        super().__init__(None)

        self.setWindowTitle("新股次新股超短检测工具 (SBC 极限 10日 VWAP 预判与异动引擎)")
        # 放宽最小尺寸下限，允许窗口按需要自由拉矮（>=200px），同时保持最小宽度避免工具栏与战情面板被严重裁切
        self.setMinimumSize(900, 200)
        self.resize(1180, 680)
        self.setStyleSheet("""
            QMainWindow {
                background-color: #101018;
                color: #ffffff;
            }
            QLabel {
                color: #e2e2e5;
                font-size: 9pt;
            }
            QLineEdit {
                background-color: #1a1a24;
                border: 1px solid #3d3d4d;
                border-radius: 4px;
                color: #00ff88;
                font-weight: bold;
                font-size: 9.5pt;
                padding: 3px 8px;
            }
            QLineEdit:focus {
                border: 1px solid #00e5ff;
            }
            QPushButton {
                background-color: #212130;
                border: 1px solid #3d3d4d;
                border-radius: 4px;
                color: #ffffff;
                font-size: 9pt;
                padding: 4px 12px;
            }
            QPushButton:hover {
                background-color: #2e2e42;
                border-color: #00e5ff;
            }
            QTableWidget {
                background-color: #12121c;
                border: none;
                gridline-color: #1c1c28;
                color: #ffffff;
                font-size: 9pt;
                selection-background-color: #2b3145;
                selection-color: #ffffff;
            }
            QHeaderView {
                background-color: #1a1a26;
                border: none;
            }
            QHeaderView::section {
                background-color: #1a1a26;
                color: #9aa0a6;
                padding: 4px;
                border: 1px solid #232332;
                font-weight: bold;
                font-size: 9pt;
            }
            QTableCornerButton::section {
                background-color: #1a1a26;
                border: 1px solid #232332;
            }
            /* 垂直与水平滚动条暗黑金融质感 (彻底消除右上角与滚动条浅色白块) */
            QScrollBar:vertical {
                border: none;
                background-color: #121214;
                width: 10px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background-color: #2e2e36;
                min-height: 20px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical:hover {
                background-color: #3e3e4a;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
                background: transparent;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: none;
            }
            QScrollBar:horizontal {
                border: none;
                background-color: #121214;
                height: 10px;
                margin: 0px;
            }
            QScrollBar::handle:horizontal {
                background-color: #2e2e36;
                min-width: 20px;
                border-radius: 5px;
            }
            QScrollBar::handle:horizontal:hover {
                background-color: #3e3e4a;
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
                background: transparent;
            }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
                background: none;
            }
        """ + TOOLTIP_STYLE)
        apply_dark_tooltip_palette(self)

        self.monitored_codes: List[str] = []
        self.manual_codes: List[str] = []  # 操盘手手工添加标的池 (享有最高意志免检权，专属金色标记并置顶优先展示)
        self.signals_map: Dict[str, VWAPDetectorSignal] = {}
        self.extra_cols: List[str] = get_ipo_detector_extra_cols()
        self.ipc_df: Optional[pd.DataFrame] = None
        self._stream_ui_lock = threading.Lock()
        self._stream_ui_pending = False
        self._stream_ui_update_requested.connect(
            self._run_stream_ui_update, Qt.ConnectionType.QueuedConnection)

        # 列布局由 BaseATSTableWidget 的统一持久化器管理。
        self._header_persistence_initialized = False
        self._header_resize_callback_connected = False
        self._initial_header_layout_restored = False
        self._initial_header_layout_restore_scheduled = False

        # 扫描线程与性能日志控制
        self.worker: Optional[IPOScanWorker] = None
        self.perf_log_enabled = False
        self._is_table_updating = False
        self._pending_linkage_row = -1
        self._pending_linkage_code = ""
        self._pending_linkage_force = False
        self._last_linkage_code = ""
        self._current_sort_col = -1
        self._current_sort_order = Qt.SortOrder.DescendingOrder
        # 龙头点击联动：存储当前龙头代码，由 _update_fleet_and_arbitrations 同步刷新
        self._top_leader_code: str = ""
        # 盘后对齐：记录今日已触发盘后对齐扫描的日期，防止重复触发
        self._after_close_synced_date: str = ""


        # 待渲染平滑队列与 30ms 分帧渲染定时器 (彻底消除多线程并发冲刷 UI 导致的掉帧、全表重排与顿卡)
        self._pending_render_queue = deque()
        self._pending_render_codes = set()
        self._pending_scan_result = None
        self._pending_scan_codes = set()
        self._priority_workers = set()
        self._closing = False
        self._render_timer = QTimer(self)
        self._render_timer.timeout.connect(self._flush_pending_renders)

        # 0. 初始化新股次新专属实时行情 IPC 流式订阅管理器 (端口 26675，支持全量快照与增量广播实时推送)
        try:
            from ats.network.tk_ipc_subscriber import get_ipo_ipc_subscriber
            self.ipc_mgr = get_ipo_ipc_subscriber(data_callback=self._on_tk_stream_data, auto_start=False)
            self.ipc_mgr.callback_codes_provider = lambda: tuple(self.monitored_codes)
            if not self.ipc_mgr._listener_running:
                self.ipc_mgr.start()
        except Exception as e_ipcmgr:
            logger.debug(f"初始化专属 IPC 流式订阅管理器异常: {e_ipcmgr}")
            self.ipc_mgr = None

        # 1. 盘中快速消费 IPC；休市时只保留 5 秒进程心跳。
        self.ipc_timer = QTimer(self)
        try:
            self.ipc_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.ipc_timer.timeout.connect(self._on_ipc_poll_and_heartbeat)
        is_trading, _ = self._check_is_trading_time()
        self._last_ipc_heartbeat_at = 0.0
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            _ipc_init_ms = 500 if is_trading else (10000 if _pmb_is_low() else 2000)
        except Exception:
            _ipc_init_ms = 500 if is_trading else 5000
        self.ipc_timer.start(_ipc_init_ms)

        # 2. 定期自动刷新机制：改为单次按需调度 (智能交易时段守护，收盘自动休眠，支持可配置秒数自适应轮询)
        self.poll_interval_sec = 15  # 默认 15 秒轮询，支持下拉调节并自动持久化
        self.auto_refresh_enabled = False  # 状态由持久化配置恢复
        self.refresh_timer = QTimer(self)
        try:
            self.refresh_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        except Exception:
            pass
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(self._on_poll_timer_tick)

        # 3. 底层新股次新股全自动增量同步管道 (启动 2 秒后异步触发，之后每 15 分钟静默增量检查)
        self._auto_sync_timer = QTimer(self)
        try:
            self._auto_sync_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self._auto_sync_timer.timeout.connect(lambda: self._auto_sync_bottom_ipo_stocks(force=False))
        self._auto_sync_timer.start(15 * 60 * 1000)
        if is_trading:
            QTimer.singleShot(2000, lambda: self._auto_sync_bottom_ipo_stocks(force=False))

        # 4. 语音告警与异动通知开关 (持久化保存，默认开启)
        self.voice_alert_enabled = load_config_node("ipo_detector_voice_enabled", True)
        # 启动 1 秒后自动嗅探今日新股申购并广播提醒
        QTimer.singleShot(1000, self._check_today_ipo_subscriptions)

        self.anchor_edge = None
        self.is_hidden_state = False
        self.normal_geometry = None
        self._magnetic_dock = bind_qt_magnetic_dock(
            self, title="新股检测", min_width=self.minimumWidth(), min_height=self.minimumHeight(),
        )
        self.hover_timer = QTimer(self)
        try:
            self.hover_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._magnetic_dock.check_hover)
        self.snap_timer = QTimer(self)
        try:
            self.snap_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(260)
        self.snap_timer.timeout.connect(self._magnetic_dock.detect_and_snap)
        self._init_ui()
        self._load_persisted_state()

        # 首轮扫描自适应：
        # 1. 若当前处于盘中交易时段，200ms 后自动触发首轮扫描；
        # 2. 若当前为收盘/非交易时段：
        #    - 若已有本地持久化信号缓存 (0秒瞬间满血直出)，保持安宁，绝不向外发起无谓网络请求重复跑！
        #    - 仅在本地完全无缓存时才触发首轮初始化拉取。
        is_trading, _ = self._check_is_trading_time()
        if is_trading:
            QTimer.singleShot(200, self.trigger_scan)

    def _init_ui(self):
        central = QWidget(self)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(6, 6, 6, 6)
        root_layout.setSpacing(6)

        # ── 1. 顶部操作工具栏 ──
        tb_layout = QHBoxLayout()
        tb_layout.setSpacing(6)

        # 手动输入框
        self.txt_code = QLineEdit()
        self.txt_code.setPlaceholderText("输入6位代码按回车添加...")
        self.txt_code.setMinimumWidth(110)
        self.txt_code.setMaximumWidth(170)
        self.txt_code.returnPressed.connect(self._on_add_code_clicked)
        self.txt_code.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.txt_code.customContextMenuRequested.connect(self._show_code_context_menu)
        tb_layout.addWidget(self.txt_code)

        btn_add = QPushButton("➕ 添加")
        btn_add.clicked.connect(self._on_add_code_clicked)
        tb_layout.addWidget(btn_add)

        btn_tile_sbc = QPushButton("📈 一键平铺 SBC")
        btn_tile_sbc.setToolTip(
            "【一键平铺 SBC 走势图】\n"
            "• 支持在表格视图中直接点击单选，按住 Ctrl 单选/加选，按住 Shift 连续多选；\n"
            "• 点击将选中的所有标的在屏幕网格自动平铺盯盘 (未选择时默认平铺前 4 只)；\n"
            "• Alt+Q 重新平铺已打开的 SBC 窗口，Alt+F 联动当前标的。\n"
            "• F 整理同侧磁吸窗口，Q 展开整组 / 收回把手。"
        )
        btn_tile_sbc.setStyleSheet("background-color: #1a3328; border-color: #00ff88; color: #00ff88; font-weight: bold;")
        btn_tile_sbc.clicked.connect(self._on_tile_sbc_clicked)
        tb_layout.addWidget(btn_tile_sbc)

        btn_refresh = QPushButton("🔄 立即刷新")
        btn_refresh.clicked.connect(self._on_refresh_clicked)
        tb_layout.addWidget(btn_refresh)

        btn_auto = QPushButton("⏳ 自动轮询: 关")
        btn_auto.setToolTip("开启/关闭后台自动延时轮询 (默认关闭，避免不停重刷)")
        btn_auto.setCheckable(True)
        btn_auto.setChecked(False)
        btn_auto.clicked.connect(self._on_toggle_auto_refresh)
        self.btn_auto = btn_auto
        tb_layout.addWidget(btn_auto)

        combo_interval = QComboBox()
        combo_interval.addItems(["5秒", "10秒", "15秒", "30秒", "60秒"])
        combo_interval.setToolTip("选择后台自动轮询的间隔时间 (默认15秒，自动持久化)")
        combo_interval.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        combo_interval.setStyleSheet("""
            QComboBox {
                background-color: #1a1d2e;
                border: 1px solid #3d4466;
                border-radius: 3px;
                padding: 2px 4px 2px 6px;
                color: #e0e6ed;
                font-size: 8.5pt;
                font-weight: bold;
            }
            QComboBox::drop-down {
                border: none;
                width: 12px;
            }
            QComboBox QAbstractItemView {
                background-color: #1a1d2e;
                border: 1px solid #3d4466;
                selection-background-color: #2b3560;
                color: #e0e6ed;
            }
        """)
        combo_interval.setCurrentText("15秒")
        combo_interval.currentIndexChanged.connect(lambda idx: self._on_interval_changed(combo_interval.currentText()))
        combo_interval.currentTextChanged.connect(self._on_interval_changed)
        self.combo_interval = combo_interval
        tb_layout.addWidget(combo_interval)

        self.combo_segment_mode = QComboBox()
        self.combo_segment_mode.addItems(["⏱️ 30分", "⏱️ 60分", "⏱️ 120分", "⏱️ 240分", "📅 5日"])
        try:
            saved_seg_idx = int(load_config_node("ats_ipo_velocity_segment_mode", 1))
            if 0 <= saved_seg_idx < self.combo_segment_mode.count():
                self.combo_segment_mode.setCurrentIndex(saved_seg_idx)
        except Exception:
            pass
        self.combo_segment_mode.setToolTip("基于10日VWAP历史计算：30/60/120/240分钟滚动窗口，或最近5个交易日对比前5日；量比/换手同步按窗口统计")
        self.combo_segment_mode.setStyleSheet(
            "QComboBox { background-color: #162536; color: #66ccff; border: 1px solid #336699; "
            "border-radius: 3px; padding: 1px 2px; font-weight: bold; font-size: 8.5pt; min-width: 54px; max-width: 66px; }"
        )
        self.combo_segment_mode.currentIndexChanged.connect(self._on_segment_mode_changed)
        tb_layout.addWidget(self.combo_segment_mode)

        btn_perf = QPushButton("📊 性能日志: 关")
        btn_perf.setToolTip("开启/关闭控制台细粒度分组计算性能审计日志 (快捷键: L)")
        btn_perf.setCheckable(True)
        btn_perf.setChecked(self.perf_log_enabled)
        btn_perf.clicked.connect(self._on_toggle_perf_log)
        self.btn_perf = btn_perf
        tb_layout.addWidget(btn_perf)

        btn_clean = QPushButton("🧹 仅看预下单/启动")
        btn_clean.setCheckable(True)
        btn_clean.setChecked(False)
        btn_clean.toggled.connect(self._on_filter_toggled)
        self.btn_clean = btn_clean
        tb_layout.addWidget(btn_clean)

        btn_voice = QPushButton("🔊 语音告警: 开" if self.voice_alert_enabled else "🔈 语音告警: 关")
        btn_voice.setToolTip("开启/关闭检测中心语音异动播报与 Toast 提醒")
        btn_voice.clicked.connect(self._on_toggle_voice_alert)
        self.btn_voice = btn_voice
        tb_layout.addWidget(btn_voice)

        btn_reset_default = QPushButton("🔄 重置新股池")
        btn_reset_default.setToolTip("重新从全市场拉取最新的全部新股与次新股")
        btn_reset_default.clicked.connect(self._on_reset_default_clicked)
        tb_layout.addWidget(btn_reset_default)

        btn_cmd_room = QPushButton("🚢 集中交易指挥室")
        btn_cmd_room.setToolTip("打开集中交易总指挥室：掌握全数据赛马天梯、持仓盈亏追踪、一键批量执行与全自动跟随交易")
        btn_cmd_room.setStyleSheet("background-color: #2b1f14; border-color: #ff9900; color: #ffaa00; font-weight: bold;")
        btn_cmd_room.clicked.connect(self._on_open_command_room)
        tb_layout.addWidget(btn_cmd_room)

        tb_layout.addStretch()
        root_layout.addLayout(tb_layout)

        # ── 1.2 独立紧凑状态条 (防止窄宽窗口被按钮挤压至 0 宽，且纵向按换行高度保障不裁切) ──
        status_bar = QHBoxLayout()
        status_bar.setSpacing(6)
        self.lbl_status = QLabel("📊 监控中: 0 只 | 正在初始化全市场新股次新池...")
        self.lbl_status.setStyleSheet("font-weight: bold; color: #00e5ff;")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        status_bar.addWidget(self.lbl_status)
        root_layout.addLayout(status_bar)

        # ── 1.5 战情面板：全市场情绪风向标与集中交易调度总指挥 ──
        self.fleet_bar = QHBoxLayout()
        self.fleet_bar.setSpacing(6)

        self.lbl_market_sentiment = QLabel("🌐 大盘量能: 正在感知... | 新股梯队: 梯队升温中")
        self.lbl_market_sentiment.setStyleSheet("background-color: #161824; border: 1px solid #2f334d; border-radius: 4px; padding: 2px 8px; color: #ffcc00; font-weight: bold; font-size: 8.5pt;")
        self.lbl_market_sentiment.setWordWrap(True)
        self.lbl_market_sentiment.setMinimumWidth(80)
        self.lbl_market_sentiment.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.fleet_bar.addWidget(self.lbl_market_sentiment, 3)

        self.lbl_fleet_leader = QLabel("🥇 爆款领头羊: 计算中...")
        self.lbl_fleet_leader.setStyleSheet("background-color: #241c14; border: 1px solid #5c3a1e; border-radius: 4px; padding: 2px 8px; color: #ffaa00; font-weight: bold; font-size: 8.5pt;")
        self.lbl_fleet_leader.setWordWrap(True)
        self.lbl_fleet_leader.setMinimumWidth(80)
        self.lbl_fleet_leader.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        # 【龙头点击联动】：手型指针提示可点击，installEventFilter 零侵入拦截鼠标事件
        self.lbl_fleet_leader.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lbl_fleet_leader.setToolTip("🖱️ 单击：定位龙头股并高亮选中 | F/回车 联动通达信")
        self.lbl_fleet_leader.installEventFilter(self)
        self.fleet_bar.addWidget(self.lbl_fleet_leader, 2)

        self.lbl_fleet_action = QLabel("🚢 集中交易决议: 紧盯 9:30-10:00 早鸟拔地而起 | 买错破 VWAP 立即出局")
        self.lbl_fleet_action.setStyleSheet("background-color: #122118; border: 1px solid #1e452e; border-radius: 4px; padding: 2px 8px; color: #00ff88; font-weight: bold; font-size: 8.5pt;")
        self.lbl_fleet_action.setWordWrap(True)
        self.lbl_fleet_action.setMinimumWidth(80)
        self.lbl_fleet_action.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.fleet_bar.addWidget(self.lbl_fleet_action, 3)

        root_layout.addLayout(self.fleet_bar)

        # ── 2. 中部数据表格 (支持动态 ats_col、Ctrl/Shift 多选与上下翻页联动，与其他主力 Tab 100% 对齐) ──
        self.table = IPODetectorTableWidget(self)
        self.table.setMinimumHeight(40)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.setCornerButtonEnabled(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(True)
        self.table.setSortingEnabled(True)

        self._setup_table_headers()

        # 统一鼠标点击与键盘上下翻页联动 (彻底杜绝重复触发)
        self.table.currentCellChanged.connect(self._on_current_cell_changed)
        self.table.cellClicked.connect(lambda r, c: self._trigger_linkage_for_row(r, force=False))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.cellDoubleClicked.connect(self._on_table_double_clicked)
        root_layout.addWidget(self.table)

        # ── 2.5 底部实时性能审计控制台 (点击【📊 性能日志: 开】展开) ──
        self.txt_perf_console = QPlainTextEdit(self)
        self.txt_perf_console.setReadOnly(True)
        self.txt_perf_console.setMaximumHeight(150)
        self.txt_perf_console.setStyleSheet("""
            QPlainTextEdit {
                background-color: #0b0c10;
                color: #66fcf1;
                font-family: 'Consolas', 'Courier New', monospace;
                font-size: 8.5pt;
                border: 1px solid #1f2833;
                border-radius: 4px;
            }
        """)
        self.txt_perf_console.setVisible(self.perf_log_enabled)
        root_layout.addWidget(self.txt_perf_console)

        # 联动防抖机制 (20ms 防抖，支持鼠标单击行与键盘连续翻页)
        self._pending_linkage_row = -1
        self._pending_linkage_code = ""
        self._pending_linkage_force = False
        self._last_linkage_code = ""
        self._linkage_timer = QTimer(self)
        self._linkage_timer.setSingleShot(True)
        self._linkage_timer.timeout.connect(self._fire_linkage_debounced)


        # ── 3. 底部快捷提示栏 ──
        bottom_bar = QHBoxLayout()
        lbl_hint = QLabel(
            "💡 [操盘手法则] 只捕捉在 VWAP 上的强势走势结构 | 预下单绝不大涨后追单 | 在 VWAP 走平 1~3 天潜伏蓄势 | 回踩不碰到是黄金启动点 | 跌破 VWAP 反抽仅为止损点\n"
            "⌨️ 快捷键: [双击行 / 空格] 调出 SBC 走势 | [F / 回车] 联动通达信 | [↑/↓/PgUp/PgDn] 上下翻页切图 | [L] 性能日志 | [Q] 重排 SBC | [Del] 移除股票"
        )
        lbl_hint.setStyleSheet("color: #8f939d; font-size: 8.5pt;")
        lbl_hint.setWordWrap(True)
        lbl_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.lbl_hint = lbl_hint
        bottom_bar.addWidget(lbl_hint)
        root_layout.addLayout(bottom_bar)

        # 快捷键绑定
        QShortcut(QKeySequence("Alt+F"), self, self._on_shortcut_f_linkage)
        QShortcut(QKeySequence("L"), self, self._on_toggle_perf_log)
        QShortcut(QKeySequence("Alt+Q"), self, self._on_shortcut_q_rearrange)
        QShortcut(QKeySequence("Space"), self, self._on_shortcut_space_open_sbc)
        QShortcut(QKeySequence("Delete"), self, self._on_shortcut_delete)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        lbl_hint = getattr(self, "lbl_hint", None)
        if lbl_hint is not None:
            # 极矮条带窗口时让出底部提示行高度，保证状态条与战情栏不被纵向裁切
            should_show = event.size().height() >= 245
            if lbl_hint.isVisible() != should_show:
                lbl_hint.setVisible(should_show)

    def _load_persisted_state(self):
        """从本地磁盘恢复上次保存的监控池、手工标的池、已计算信号全景数据与窗口位置 (支持冷启动 0 秒瞬间直出与 .bak 容灾自愈)"""
        cfg_file = get_ipo_detector_layout_file()
        bak_file = cfg_file + ".bak"
        codes = []
        loaded_manual_codes = []
        data = None

        # 1. 优先从主持久化文件加载
        if os.path.exists(cfg_file):
            try:
                with open(cfg_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                logger.warning(f"主持久化配置文件解析异常，将尝试从镜像备份 .bak 自愈恢复: {e}")
                data = None

        # 2. 🛡️ 镜像备份自愈容灾：若主文件丢失/损坏或为空，自动无缝从 .bak 恢复，彻底杜绝数据丢失
        if (not data or not isinstance(data, dict)) and os.path.exists(bak_file):
            try:
                with open(bak_file, "r", encoding="utf-8") as f_bak:
                    data = json.load(f_bak)
                    logger.info("🛡️ [自愈成功] 检测工具已从 .bak 镜像备份文件完整恢复股票池与信号缓存！")
            except Exception as e_bak:
                logger.debug(f"加载 .bak 镜像备份文件异常: {e_bak}")

        if data and isinstance(data, dict):
            try:
                codes = data.get("monitored_codes", []) or []
                loaded_manual_codes = data.get("manual_codes", []) or []
                geo = data.get("geometry")
                if geo and isinstance(geo, dict):
                    self.setGeometry(
                        geo.get("x", 100),
                        geo.get("y", 100),
                        geo.get("width", 1180),
                        geo.get("height", 680)
                    )
                    self.anchor_edge = geo.get("anchor_edge")
                    if self._magnetic_dock.get_anchor_edge():
                        self.normal_geometry = self.geometry()
                        self._magnetic_dock.prepare_restored_dock(bool(geo.get("is_hidden_state", False)))
                self.perf_log_enabled = bool(data.get("perf_log_enabled", False))
                if hasattr(self, "btn_perf"):
                    self.btn_perf.setChecked(self.perf_log_enabled)
                    if self.perf_log_enabled:
                        self.btn_perf.setText("📊 性能日志: 开")
                        self.btn_perf.setStyleSheet("background-color: #3d2f00; border-color: #ffd700; color: #ffd700; font-weight: bold;")
                    else:
                        self.btn_perf.setText("📊 性能日志: 关")
                        self.btn_perf.setStyleSheet("")

                self.poll_interval_sec = int(data.get("poll_interval_sec", 15) or 15)
                if hasattr(self, "combo_interval"):
                    self.combo_interval.blockSignals(True)
                    target_txt = f"{self.poll_interval_sec}秒"
                    idx = self.combo_interval.findText(target_txt)
                    if idx >= 0:
                        self.combo_interval.setCurrentIndex(idx)
                    else:
                        self.combo_interval.setCurrentText(target_txt)
                    self.combo_interval.blockSignals(False)

                self.auto_refresh_enabled = bool(data.get("auto_refresh_enabled", False))
                if hasattr(self, "btn_auto"):
                    self.btn_auto.setChecked(self.auto_refresh_enabled)
                    if self.auto_refresh_enabled:
                        self.btn_auto.setText("⏳ 自动轮询: 开")
                        self.btn_auto.setStyleSheet("background-color: #1a3328; border-color: #00ff88; color: #00ff88; font-weight: bold;")
                    else:
                        self.btn_auto.setText("⏳ 自动轮询: 关")
                        self.btn_auto.setStyleSheet("")

                # ⚡ 冷启动核心：从持久化缓存中直接反序列化还原上次各标的的 VWAPDetectorSignal 信号全景
                raw_sigs = data.get("cached_signals", {})
                if isinstance(raw_sigs, dict):
                    for c_k, s_dict in raw_sigs.items():
                        if isinstance(s_dict, dict) and s_dict.get("code"):
                            try:
                                sig_obj = VWAPDetectorSignal(
                                    code=str(s_dict.get("code")),
                                    name=str(s_dict.get("name", "")),
                                    price=float(s_dict.get("price", 0.0)),
                                    change_pct=float(s_dict.get("change_pct", 0.0)),
                                    vwap=float(s_dict.get("vwap", 0.0)),
                                    vwap_diff_pct=float(s_dict.get("vwap_diff_pct", 0.0)),
                                    structure_tag=str(s_dict.get("structure_tag", "常规")),
                                    consolidation_days=int(s_dict.get("consolidation_days", 0)),
                                    pullback_no_touch=bool(s_dict.get("pullback_no_touch", False)),
                                    is_above_vwap=bool(s_dict.get("is_above_vwap", False)),
                                    trend_support_level=float(s_dict.get("trend_support_level", 0.0)),
                                    trend_slope_deg=float(s_dict.get("trend_slope_deg", 0.0)),
                                    has_kline_launch_sig=bool(s_dict.get("has_kline_launch_sig", False)),
                                    trend_desc=str(s_dict.get("trend_desc", "")),
                                    signal_type=str(s_dict.get("signal_type", "WATCH")),
                                    signal_level=str(s_dict.get("signal_level", "⚪")),
                                    signal_desc=str(s_dict.get("signal_desc", "")),
                                    stop_loss_price=float(s_dict.get("stop_loss_price", 0.0)),
                                    update_time=str(s_dict.get("update_time", "")),
                                    extra_data=s_dict.get("extra_data", {})
                                )
                                self.signals_map[sig_obj.code] = sig_obj
                            except Exception:
                                pass
            except Exception as e:
                logger.debug(f"加载持久化配置异常: {e}")

        # 恢复手工标的列表 (清洗格式为标准 6 位数字代码)
        self.manual_codes = list(dict.fromkeys(
            "".join(ch for ch in str(c) if ch.isdigit()).zfill(6)
            for c in loaded_manual_codes if str(c).strip()
        ))

        # 严格过滤历史持久化配置中的未上市/未发行脏数据 (剔除 920295 等)
        # 🛡️ 操盘手手工添加标的 (manual_codes) 享有最高意志免检权，严禁被误杀！
        if codes:
            codes = [c for c in codes if (c in self.manual_codes or is_stock_actually_listed(c, is_manual=False))]

        # 组合构建监控池：保证手工标的稳居最前列！
        merged_codes = list(self.manual_codes)
        for c in codes:
            if c not in merged_codes:
                merged_codes.append(c)

        # 仅当本地完全无历史配置或过滤后为空时，才加载系统出厂默认次新股池；
        # 只要持久化数据存在，100% 忠实还原用户的配置，绝不强塞默认股票篡改池子
        if not merged_codes:
            merged_codes = self._get_default_ipo_subnew_codes()

        self.monitored_codes = list(dict.fromkeys(merged_codes))
        # 瞬间重建表格并填入已有的历史信号数据 (0秒直出)
        self._rebuild_table_rows()

        # ⚡ 集中战情冷启动满血复原：从缓存信号瞬间激活集中交易调度中心，更新大盘情绪、领头羊与全表集中决议！
        self._refresh_fleet_and_arbitrations_from_cached_signals()

        # 【跨日账本检测】：若账本是昨日或更早，清除盘后对齐标记，冷启动后自动触发一次信号重算
        ledger_date = ""
        try:
            saved_at_str = data.get("saved_at", "") if (data and isinstance(data, dict)) else ""
            if saved_at_str and len(saved_at_str) >= 10:
                ledger_date = saved_at_str[:10]
        except Exception:
            pass
        today_str_check = datetime.now().strftime("%Y-%m-%d")
        if ledger_date and ledger_date < today_str_check:
            # 账本是昨日或更早 → 清除对齐标记，下次心跳 tick 将自动触发今日盘后对齐扫描
            self._after_close_synced_date = ""
            logger.info(f"📅 [跨日检测] 账本日期({ledger_date}) < 今日({today_str_check})，将自动触发信号对齐扫描")
        else:
            # 当日账本或无账本，保持默认（今日未对齐标记由 _on_poll_timer_tick 按需设置）
            self._after_close_synced_date = getattr(self, "_after_close_synced_date", "")

        # 启动后根据自动轮询状态与当前时段自适应决定是否休眠或调度
        if getattr(self, "auto_refresh_enabled", False):
            is_trading, status_text = self._check_is_trading_time()
            if is_trading:
                QTimer.singleShot(500, self.trigger_scan)
            else:
                pre_cnt = sum(1 for s in self.signals_map.values() if s.signal_type in ("PRE_ORDER", "BASE_PREORDER", "SWING_PREORDER"))
                saved_time = data.get("saved_at", "") if (data and isinstance(data, dict)) else ""
                saved_tip = f" (已加载存档: {saved_time})" if saved_time else ""
                self.lbl_status.setText(
                    f"🌙 非交易时段 ({status_text}) | 自动轮询智能休眠{saved_tip} | "
                    f"✅ 监控中: {len(self.monitored_codes)} 只 | 🎯 预下单: {pre_cnt} 只"
                )
                self.refresh_timer.start(60000)
        else:
            saved_time = data.get("saved_at", "") if (data and isinstance(data, dict)) else ""
            saved_tip = f" | 💾 存档时间: {saved_time}" if saved_time else ""
            pre_cnt = sum(1 for s in self.signals_map.values() if s.signal_type in ("PRE_ORDER", "BASE_PREORDER", "SWING_PREORDER"))
            self.lbl_status.setText(
                f"✅ 监控中: {len(self.monitored_codes)} 只 | 🎯 预下单: {pre_cnt} 只{saved_tip}"
            )

    def _get_default_ipo_subnew_codes(self) -> List[str]:
        """
        从 NewStockFetcher 中提取最新的全市场真正已上市的新股与次新股代码
        - 坚决杜绝未上市股票 (待上市/待申购/发行未上市) 进入超短检测池；
        - 按上市日期倒序排列，优先保留最新 35~40 只近期活跃次新标的。
        """
        res = []
        today_str = datetime.now().strftime("%Y-%m-%d")
        try:
            fetcher = NewStockFetcher.get_instance()
            ipo_dict = getattr(fetcher, "_cached_ipo_dict", {})
            valid_items = []
            for c, v in ipo_dict.items():
                c_str = str(c).zfill(6)
                if not is_stock_actually_listed(c_str):
                    continue
                ld = str(v.get("listing_date") or "").strip()
                if ld and ld <= today_str and len(ld) >= 8:
                    valid_items.append((c_str, ld))

            # 按上市日期从最新到较早排序
            valid_items.sort(key=lambda x: x[1], reverse=True)
            for c_str, _ in valid_items:
                if c_str not in res:
                    res.append(c_str)

            # 提取 DataFrame 兜底补充
            if hasattr(fetcher, "get_combined_new_stocks"):
                df = fetcher.get_combined_new_stocks()
            elif hasattr(fetcher, "get_new_stocks_summary"):
                df = fetcher.get_new_stocks_summary()
            else:
                df = None
            if df is not None and not df.empty and "code" in df.columns:
                for idx, row in df.iterrows():
                    c_str = str(row["code"]).zfill(6)
                    if not is_stock_actually_listed(c_str):
                        continue
                    ld = str(row.get("listing_date") or "").strip()
                    if ld and ld <= today_str and len(ld) >= 8 and c_str not in res:
                        res.append(c_str)
        except Exception as e:
            logger.debug(f"获取全市场新股列表提示: {e}")

        # 兜底注入典型活跃标的 (含天海电子、频准激光、沈鼓集团等已上市标的)
        fallback = ["001365", "688826", "301677", "688835", "688801", "601091", "688837", "920298"]
        for fb in fallback:
            if fb not in res and is_stock_actually_listed(fb):
                res.append(fb)

        # 超短线聚焦：默认取最新上市的 35 只最活跃新股/次新股，极速秒级完成全表分析
        return res[:35] if len(res) > 35 else res

    def save_persisted_state(self):
        """集中持久化保存当前窗口几何、监控池、手工代码与全量信号计算结果 (带 .bak 镜像双写容灾)"""
        if self._magnetic_dock.widget is None:
            return  # Late shutdown callbacks must not overwrite the last valid layout.
        if hasattr(self, "table") and hasattr(self.table, "save_header_state"):
            self.table.save_header_state(sync=False)
        cfg_file = get_ipo_detector_layout_file()
        bak_file = cfg_file + ".bak"
        # 序列化当前已算好的全量信号
        cached_sigs = {}
        for code, sig in self.signals_map.items():
            if sig:
                cached_sigs[code] = {
                    "code": sig.code,
                    "name": sig.name,
                    "price": sig.price,
                    "change_pct": sig.change_pct,
                    "vwap": sig.vwap,
                    "vwap_diff_pct": sig.vwap_diff_pct,
                    "structure_tag": sig.structure_tag,
                    "consolidation_days": sig.consolidation_days,
                    "pullback_no_touch": sig.pullback_no_touch,
                    "is_above_vwap": sig.is_above_vwap,
                    "trend_support_level": sig.trend_support_level,
                    "trend_slope_deg": sig.trend_slope_deg,
                    "has_kline_launch_sig": sig.has_kline_launch_sig,
                    "trend_desc": sig.trend_desc,
                    "signal_type": sig.signal_type,
                    "signal_level": sig.signal_level,
                    "signal_desc": sig.signal_desc,
                    "stop_loss_price": sig.stop_loss_price,
                    "update_time": sig.update_time,
                    "extra_data": getattr(sig, "extra_data", {}) or {}
                }

        x, y, width, height = self._magnetic_dock.get_normal_rect()
        data = {
            "monitored_codes": self.monitored_codes,
            "manual_codes": getattr(self, "manual_codes", []),
            "cached_signals": cached_sigs,
            "geometry": {
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "anchor_edge": self._magnetic_dock.get_anchor_edge(),
                "is_hidden_state": self.is_hidden_state,
            },
            "perf_log_enabled": getattr(self, "perf_log_enabled", False),
            "auto_refresh_enabled": getattr(self, "auto_refresh_enabled", False),
            "poll_interval_sec": getattr(self, "poll_interval_sec", 15),
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        tmp_file = cfg_file + f".tmp_{os.getpid()}"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            if os.path.exists(tmp_file):
                # Windows 平台带 3 次重试原子替换，防止瞬时文件锁竞争
                success = False
                for attempt in range(3):
                    try:
                        os.replace(tmp_file, cfg_file)
                        success = True
                        break
                    except Exception:
                        time.sleep(0.05)
                if not success and os.path.exists(tmp_file):
                    os.replace(tmp_file, cfg_file)

            # 🛡️ 镜像备份双写容灾：成功写入主配置后，同步更新 .bak 备份文件
            try:
                import shutil
                shutil.copy2(cfg_file, bak_file)
            except Exception:
                pass
        except Exception as e:
            logger.debug(f"保存检测工具配置异常: {e}")
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except Exception:
                pass

    def add_stock(self, code: str):
        """添加股票到监控池 (记录为手工标的，赋予最高优先级并自动置顶于首位)"""
        clean_code = "".join(c for c in str(code) if c.isdigit()).zfill(6)
        if not clean_code or len(clean_code) != 6:
            return
        if not hasattr(self, "manual_codes"):
            self.manual_codes = []
        if clean_code not in self.manual_codes:
            self.manual_codes.insert(0, clean_code)
        if clean_code in self.monitored_codes:
            self.monitored_codes.remove(clean_code)
        self.monitored_codes.insert(0, clean_code)
        self._rebuild_table_rows()
        self.save_persisted_state()
        # 立即单只优先评估
        self._eval_single_code_now(clean_code)

    def remove_stock(self, code: str):
        """从监控池与手工池中移除某只股票"""
        clean_code = "".join(c for c in str(code) if c.isdigit()).zfill(6)
        if hasattr(self, "manual_codes") and clean_code in self.manual_codes:
            self.manual_codes.remove(clean_code)
        if clean_code in self.monitored_codes:
            self.monitored_codes.remove(clean_code)
            self.signals_map.pop(clean_code, None)
            self._rebuild_table_rows()
            self.save_persisted_state()
        elif code in self.monitored_codes:
            self.monitored_codes.remove(code)
            self.signals_map.pop(code, None)
            self._rebuild_table_rows()
            self.save_persisted_state()

    def _eval_single_code_now(self, code: str):
        """单只优先评估也在后台运行，结果通过 Qt 信号交付。"""
        if self._closing or any(code in worker.codes for worker in self._priority_workers):
            return
        worker = IPOScanWorker([code], segment_mode=self._get_current_segment_mode_key())
        worker.force_refresh = True
        self._priority_workers.add(worker)
        worker.batch_analyzed.connect(self._on_batch_analyzed)
        worker.finished.connect(self._on_priority_worker_finished)
        worker.start(QThread.Priority.LowPriority)

    def _on_priority_worker_finished(self):
        worker = self.sender()
        self._priority_workers.discard(worker)
        if worker is not None:
            worker.deleteLater()

    def trigger_scan(self):
        """触发新一轮后台扫描"""
        if self._closing or self._pending_scan_result is not None or (self.worker and self.worker.isRunning()):
            return
        if not self.monitored_codes:
            self.lbl_status.setText("📊 监控池为空，请在上方输入代码添加或点击【重置新股池】")
            return

        self.lbl_status.setText(f"⏳ 正在扫描 {len(self.monitored_codes)} 只新股/次新股 VWAP 结构 (多进程批量+多线程并发)...")
        # 扫描期间全程保持表格物理行静止稳定，绝不打乱排序
        if self.table.isSortingEnabled():
            self.table.setSortingEnabled(False)
        self.worker = IPOScanWorker(
            self.monitored_codes, batch_size=8, perf_log_enabled=self.perf_log_enabled,
            segment_mode=self._get_current_segment_mode_key()
        )
        self.worker.batch_analyzed.connect(self._on_batch_analyzed)
        self.worker.stock_analyzed.connect(self._on_stock_analyzed)
        self.worker.scan_finished.connect(self._on_scan_finished)
        self.worker.perf_log_emitted.connect(self._on_perf_log_received)
        self.worker.finished.connect(self._on_scan_worker_finished)
        # 🛡️ 明确降级为 LowPriority，保障 GUI 主线程 60fps 丝滑响应，鼠标滚轮与键盘翻页零卡顿
        from PyQt6.QtCore import QThread
        self.worker.start(QThread.Priority.LowPriority)

    def _on_scan_worker_finished(self):
        worker = self.sender()
        if worker is self.worker:
            self.worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_perf_log_received(self, text: str):
        """实时将后台 Worker 发送的分组性能审计日志打印并滚入内嵌控制台 (仅在开启模式下追加)"""
        if getattr(self, "perf_log_enabled", False) and hasattr(self, "txt_perf_console"):
            self.txt_perf_console.appendPlainText(text)
            self.txt_perf_console.ensureCursorVisible()

    def _on_batch_analyzed(self, batch_signals: List[VWAPDetectorSignal]):
        """【🚀 批量分组接收】整组多只信号批量压入平滑待渲染队列，彻底消灭单只零碎调度性能损耗"""
        if getattr(self, '_closing', False):
            return
        for sig in batch_signals:
            if sig.code not in self.monitored_codes:
                continue
            self.signals_map[sig.code] = sig
            self._queue_table_render(sig)

    def _on_stock_analyzed(self, sig: VWAPDetectorSignal):
        """单只兼容接收 (如手动单只优先评估)"""
        if self._closing or sig.code not in self.monitored_codes:
            return
        self.signals_map[sig.code] = sig
        self._queue_table_render(sig)

    def _queue_table_render(self, sig: VWAPDetectorSignal):
        if self._closing:
            return
        if sig.code not in self._pending_render_codes:
            self._pending_render_codes.add(sig.code)
            self._pending_render_queue.append(sig.code)
        if not self._render_timer.isActive():
            self._render_timer.start(16)

    def _flush_pending_renders(self):
        """按代码合并更新，每帧最多 16 行/12ms，整批冻结排序。"""
        if not self._pending_render_queue:
            self._render_timer.stop()
            return

        self._is_table_updating = True
        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setUpdatesEnabled(False)
        try:
            rows = {}
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item:
                    rows["".join(ch for ch in item.text() if ch.isdigit()).zfill(6)] = row
            deadline = time.perf_counter() + 0.012
            for _ in range(min(16, len(self._pending_render_queue))):
                code = self._pending_render_queue.popleft()
                self._pending_render_codes.discard(code)
                self._pending_scan_codes.discard(code)
                sig = self.signals_map.get(code)
                if sig is not None and code in rows:
                    self._update_table_row_data(sig, target_row=rows[code], manage_sorting=False)
                if time.perf_counter() >= deadline:
                    break
        except Exception as exc:
            logger.debug("新股分帧渲染异常: %s", exc)
        finally:
            self.table.setSortingEnabled(was_sorting)
            self.table.setUpdatesEnabled(True)
            self._is_table_updating = False

        if not self._pending_render_queue:
            self._render_timer.stop()
        if self._pending_scan_result is not None and not self._pending_scan_codes:
            result = self._pending_scan_result
            self._pending_scan_result = None
            self._complete_scan_ui(*result)

    def _on_scan_finished(self, count: int, cost: float, perf_summary: Optional[Dict[str, Any]] = None):
        if self._closing:
            return
        if self._pending_render_queue:
            self._pending_scan_result = (count, cost, perf_summary)
            self._pending_scan_codes = set(self._pending_render_queue)
            if not self._render_timer.isActive():
                self._render_timer.start(16)
            return
        self._complete_scan_ui(count, cost, perf_summary)

    def _complete_scan_ui(self, count: int, cost: float, perf_summary: Optional[Dict[str, Any]] = None):
        # 沿用缓存归档节流策略，文件锁、解码及落盘均在后台执行。
        try:
            from ats.tdx_realtime_fetcher import TDXGlobalCachePool
            pool = TDXGlobalCachePool._instance
            if pool is not None:
                pool.request_flush_if_due()
        except Exception:
            pass

        # 统计高价值信号
        pre_cnt = sum(1 for s in self.signals_map.values() if s.signal_type == "PRE_ORDER")
        pull_cnt = sum(1 for s in self.signals_map.values() if s.signal_type == "PULLBACK_BUY")
        break_cnt = sum(1 for s in self.signals_map.values() if s.signal_type == "BREAKOUT")

        perf_text = ""
        if perf_summary:
            day_ms = perf_summary.get("day_ms", 0.0)
            bars_ms = perf_summary.get("bars_ms", 0.0)
            strat_ms = perf_summary.get("strat_ms", 0.0)
            batches = perf_summary.get("batches", 1)
            perf_text = f" | 批次: {batches}组 | 日线: {day_ms:.0f}ms | 分时: {bars_ms:.0f}ms"

        # 统一提交全池守护报告至集中交易调度中心，横向赛马冒泡排位，并刷新顶栏战情
        self._refresh_fleet_and_arbitrations_from_cached_signals()

        self.lbl_status.setText(
            f"✅ 监控中: {len(self.monitored_codes)} 只 | "
            f"🎯 预下单: {pre_cnt} 只 | 🚀 回踩启动: {pull_cnt} 只 | ⚡ 加速: {break_cnt} 只 | 耗时: {cost:.2f}s{perf_text}"
        )

        if self.worker and getattr(self.worker, "segment_mode", None) != self._get_current_segment_mode_key():
            QTimer.singleShot(500, self.trigger_scan)

        # 扫描结束统一按用户当前排序列整理一次，并精准记住操盘手多选列表与高亮行焦点
        selected_codes = []
        for idx in self.table.selectedIndexes():
            r = idx.row()
            it_c = self.table.item(r, 0)
            if it_c and it_c.text().strip():
                c_clean = "".join(ch for ch in it_c.text().strip() if ch.isdigit()).zfill(6)
                if c_clean and c_clean not in selected_codes:
                    selected_codes.append(c_clean)

        current_code = ""
        cur_r = self.table.currentRow()
        if cur_r >= 0:
            it_c = self.table.item(cur_r, 0)
            if it_c:
                current_code = "".join(ch for ch in it_c.text().strip() if ch.isdigit()).zfill(6)

        col = self.table.horizontalHeader().sortIndicatorSection()
        order = self.table.horizontalHeader().sortIndicatorOrder()
        self.table.setSortingEnabled(True)
        if col >= 0:
            self.table.sortItems(col, order)

        # 恢复操盘手多选选区与高亮行焦点
        if selected_codes:
            for r in range(self.table.rowCount()):
                it_c = self.table.item(r, 0)
                if it_c:
                    c_txt = "".join(ch for ch in it_c.text().strip() if ch.isdigit()).zfill(6)
                    if c_txt in selected_codes:
                        self.table.selectRow(r)
        if current_code:
            for r in range(self.table.rowCount()):
                it_c = self.table.item(r, 0)
                if it_c:
                    c_txt = "".join(ch for ch in it_c.text().strip() if ch.isdigit()).zfill(6)
                    if c_txt == current_code:
                        self.table.setCurrentCell(r, 0)
                        break

        # 🔊 高价值异动与战术分级语音播报与 Toast 告警 (带去重防抖)
        if getattr(self, "voice_alert_enabled", True):
            self._broadcast_high_value_signals()

        # 🛡️ 智能交易时段守护：只有开启【⏳ 自动轮询: 开】时，按时段自适应启动下一轮
        if getattr(self, "auto_refresh_enabled", False):
            is_trading, status_text = self._check_is_trading_time()
            if is_trading:
                intv_ms = getattr(self, "poll_interval_sec", 15) * 1000
                self.refresh_timer.start(intv_ms)
            else:
                logger.debug(f"🌙 [收盘智能休眠] 当前非交易时段 ({status_text})，自动轮询智能休眠保活，降频至 60 秒心跳自检。")
                self.lbl_status.setText(
                    f"🌙 非交易时段 ({status_text}) | 自动轮询已智能休眠 (数据已持久化封存) | "
                    f"✅ 监控中: {len(self.monitored_codes)} 只 | 🎯 预下单: {pre_cnt} 只"
                )
                self.refresh_timer.start(60000)

    def eventFilter(self, obj, event):
        """【龙头标签点击联动】拦截 lbl_fleet_leader 鼠标点击，定位龙头股并联动通达信"""
        if obj is getattr(self, "lbl_fleet_leader", None):
            if event.type() == QEvent.Type.MouseButtonPress:
                code = getattr(self, "_top_leader_code", "")
                if code and code != "--":
                    self._trigger_linkage_for_leader(code)
                return True
        return super().eventFilter(obj, event)

    def _trigger_linkage_for_leader(self, code: str):
        """点击顶部龙头标签：定位表格高亮选中该股，并联动通达信/同花顺"""
        clean_code = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
        if not clean_code:
            return
        # 1. 定位表格并滚动居中高亮
        self.locate_stock_in_table(clean_code, auto_popup=False)
        # 2. 按 ATS 多端联动开关联动外部终端 (TDX / THS / VIS)
        flags = self._broadcast_link_external(clean_code)
        from ats.ui.styles import format_ats_linkage_targets
        targets = format_ats_linkage_targets(flags)
        if targets == "未开启":
            self.lbl_status.setText(f"🔗 联动已跳过 (ATS 未勾选 TDX/THS/VIS): {clean_code}")
        else:
            self.lbl_status.setText(f"🔗 已联动 [{targets}]: {clean_code}")

    def _on_toggle_voice_alert(self):
        """开启/关闭当前检测中心语音告警提示（不覆写 AlertNotifier 全局开关）"""
        self.voice_alert_enabled = not self.voice_alert_enabled
        save_config_node("ipo_detector_voice_enabled", self.voice_alert_enabled)
        if hasattr(self, "btn_voice"):
            self.btn_voice.setText("🔊 语音告警: 开" if self.voice_alert_enabled else "🔈 语音告警: 关")


    def _check_today_ipo_subscriptions(self):
        """嗅探今日新股申购并广播语音与 Toast 提醒"""
        try:
            trading_center = IPOTradingCenter.get_instance()
            trading_center.check_today_ipo_subscriptions()
        except Exception as e:
            logger.debug(f"检查今日新股申购异常: {e}")

    def _broadcast_high_value_signals(self):
        """对全池高价值/高分级异动形态触发即时语音播报与 Toast 提醒 (自带 60 秒防抖去重)"""
        try:
            notifier = AlertNotifier.get_instance()
            for sig in list(self.signals_map.values()):
                tier = getattr(sig, "signal_tier", "WATCH")
                stype = getattr(sig, "signal_type", "")
                # 只有 SSS 绝杀级、S 级接力、或警报级才触发即时语音
                if tier in ("SSS", "S", "ALERT") or stype in ("IPO_FIRST_BUY", "CLIMAX_EXIT"):
                    # Direction is structured data.  Buy descriptions commonly
                    # contain a stop-loss price, so inferring SELL from the word
                    # "止损" reverses valid entry signals.
                    sell_types = {"WEAK_EXIT", "CLIMAX_EXIT", "STOP_LOSS", "EXIT_ALL", "SELL"}
                    buy_types = {
                        "IPO_FIRST_BUY", "PULLBACK_BUY", "BREAKOUT", "PRE_ORDER",
                        "BASE_BREAKOUT", "BASE_PREORDER", "SWING_PREORDER",
                        "SECONDARY_BUY", "SCARE_REBOUND",
                    }
                    if stype in sell_types:
                        action = "SELL"
                    elif stype in buy_types:
                        action = "BUY"
                    else:
                        action = "OBSERVE"
                    notifier.notify_trading_signal(
                        code=sig.code,
                        name=sig.name,
                        signal_type=stype or "IPO_VWAP_SIGNAL",
                        price=sig.price,
                        action=action,
                        reason=f"[{tier}级] {sig.signal_desc}",
                        target_window_title="新股次新股超短检测工具"
                    )
        except Exception as e:
            logger.debug(f"广播高价值信号异常: {e}")

    def locate_stock_in_table(self, code: str, auto_popup: bool = True, reason: str = ""):
        """
        【🎯 直达定位响应机制】：当点击通知 Toast 或外部直达请求时，唤醒置顶并滚动聚焦选中该行
        """
        if auto_popup:
            self.show()
            self.raise_()
            self.activateWindow()

        clean_code = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
        if not clean_code:
            return

        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it and it.text().strip():
                c = "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6)
                if c == clean_code:
                    self.table.setCurrentCell(r, 0)
                    self.table.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)
                    self._trigger_linkage_for_row(r, force=True)
                    return

    def _check_is_trading_time(self) -> Tuple[bool, str]:
        """智能判定当前是否处于 A 股盘中交易时段"""
        try:
            from ats.tdx_realtime_fetcher import is_trading_time
            return is_trading_time()
        except Exception:
            now = datetime.now()
            if now.weekday() >= 5:
                return False, "周末休市"
            t_str = now.strftime("%H:%M:%S")
            if ("09:15:00" <= t_str <= "11:35:00") or ("12:55:00" <= t_str <= "15:05:00"):
                return True, "盘中连续交易"
            return False, f"收盘休市 ({t_str})"

    def _on_poll_timer_tick(self):
        """【⏳ 自动轮询心跳分发】智能适配时段：盘中自动扫描，收盘后智能休眠节能，首次收盘触发一次历史数据对齐"""
        if not getattr(self, "auto_refresh_enabled", False):
            return
        is_trading, status_text = self._check_is_trading_time()
        if not is_trading:
            # 休市只更新低频状态，不在收盘/冷启动时自动重扫历史行情。
            pre_cnt = sum(1 for s in self.signals_map.values() if s.signal_type in ("PRE_ORDER", "BASE_PREORDER", "SWING_PREORDER"))
            self.lbl_status.setText(
                f"🌙 非交易时段 ({status_text}) | 自动轮询已智能休眠 (数据已持久化封存) | "
                f"✅ 监控中: {len(self.monitored_codes)} 只 | 🎯 预下单: {pre_cnt} 只"
            )
            try:
                from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                _rest_ms = int(_pmb_ms(15000, 60000, 180000))
            except Exception:
                _rest_ms = 60000
            logger.debug(f"🌙 [收盘智能休眠] 非交易时段 ({status_text})，保持静默休眠，{_rest_ms // 1000} 秒后再次心跳。")
            self.refresh_timer.start(_rest_ms)
            return
        self.trigger_scan()

    def _refresh_fleet_and_arbitrations_from_cached_signals(self):
        """【⚡ 冷启动满血复原】从已有的 signals_map 瞬间推导集中调度中心战情与全表决议，0 毫秒呈现！"""
        if not self.signals_map:
            return
        try:
            from ats.strategy.ipo_trading_center import IPOTradingCenter
            trading_center = IPOTradingCenter.get_instance()
            for s in self.signals_map.values():
                trading_center.submit_stock_perception_report(s)
            directives = trading_center.evaluate_fleet_and_generate_orders()
            fleet_summary = trading_center.get_fleet_summary()
            sentiment = trading_center.sentiment_engine.get_market_sentiment(list(self.signals_map.values()))

            if hasattr(self, "lbl_market_sentiment"):
                self.lbl_market_sentiment.setText(
                    f"🌐 大盘: {sentiment.index_phase} (量比{sentiment.sh_volume_ratio:.2f}) | "
                    f"新股梯队: {sentiment.heat_stage} (站稳率{sentiment.vwap_hold_ratio}%)"
                )
            if hasattr(self, "lbl_fleet_leader"):
                self.lbl_fleet_leader.setText(
                    f"🥇 爆款领头羊: {fleet_summary['top_leader_name']} ({fleet_summary['top_leader_score']}分)"
                )
                # 同步存储龙头代码，供点击联动使用
                self._top_leader_code = fleet_summary.get("top_leader", "")
            if hasattr(self, "lbl_fleet_action"):
                if directives:
                    top_d = directives[0]
                    self.lbl_fleet_action.setText(f"🎯 集中决议 [{top_d.action}]: {top_d.name} {top_d.reason[:32]}...")
                else:
                    self.lbl_fleet_action.setText("🚢 集中交易决议: 紧盯 9:30-10:00 早鸟拔地而起 | 买错破 VWAP 立即出局")

            # 原地更新全表各行的全局仲裁与操盘决议 (消除各管一摊、不知山外有山盲区)
            self._refresh_all_table_arbitrations()
        except Exception as e:
            logger.debug(f"满血复原集中交易战情提示: {e}")

    def _on_refresh_clicked(self):
        """【🔄 立即刷新】操盘手主动刷新：清空底层全局历史静态缓存，强制全网重新同步全量最新数据 (无论是否收盘均执行单次全量分析)"""
        try:
            from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
            TDXRealtimeFetcher.get_instance().invalidate_static_history_cache()
        except Exception:
            pass
        self.trigger_scan()

    def _on_interval_changed(self, text: str):
        """【⏳ 自动轮询间隔切换】用户在下拉框切换 5s/10s/15s/30s/60s，即时生效并持久化"""
        try:
            m = re.search(r"(\d+)", text)
            if m:
                self.poll_interval_sec = max(3, int(m.group(1)))
            if getattr(self, "auto_refresh_enabled", False):
                if hasattr(self, "refresh_timer") and self.refresh_timer.isActive():
                    is_trading, _ = self._check_is_trading_time()
                    if is_trading:
                        self.refresh_timer.setInterval(self.poll_interval_sec * 1000)
            self.save_persisted_state()
        except Exception as e:
            logger.debug(f"切换自动轮询间隔异常: {e}")

    def _on_toggle_auto_refresh(self, checked: bool):
        """【⏳ 自动轮询开关】切换是否后台延时自动轮询 (带持久化与收盘智能休眠)"""
        self.auto_refresh_enabled = checked
        if checked:
            self.btn_auto.setText("⏳ 自动轮询: 开")
            self.btn_auto.setStyleSheet("background-color: #1a3328; border-color: #00ff88; color: #00ff88; font-weight: bold;")
            is_trading, status_text = self._check_is_trading_time()
            if is_trading:
                if not (self.worker and self.worker.isRunning()):
                    QTimer.singleShot(500, self.trigger_scan)
            else:
                pre_cnt = sum(1 for s in self.signals_map.values() if s.signal_type in ("PRE_ORDER", "BASE_PREORDER", "SWING_PREORDER"))
                self.lbl_status.setText(
                    f"🌙 非交易时段 ({status_text}) | 自动轮询已智能休眠 (数据已持久化封存) | "
                    f"✅ 监控中: {len(self.monitored_codes)} 只 | 🎯 预下单: {pre_cnt} 只"
                )
                self.refresh_timer.start(60000)
        else:
            self.btn_auto.setText("⏳ 自动轮询: 关")
            self.btn_auto.setStyleSheet("")
            if hasattr(self, "refresh_timer"):
                self.refresh_timer.stop()
        self.save_persisted_state()

    def _on_toggle_perf_log(self):
        """【📊 性能模式】切换控制台细粒度批次审计与耗时分析"""
        self.perf_log_enabled = not self.perf_log_enabled
        if hasattr(self, "txt_perf_console"):
            self.txt_perf_console.setVisible(self.perf_log_enabled)
            if self.perf_log_enabled and not self.txt_perf_console.toPlainText():
                self.txt_perf_console.appendPlainText("[IPO-PERF] 📊 性能审计日志模式已开启，等待下一批次扫描日志...")
        if self.worker and hasattr(self.worker, "perf_log_enabled"):
            self.worker.perf_log_enabled = self.perf_log_enabled
        if self.perf_log_enabled:
            self.btn_perf.setText("📊 性能日志: 开")
            self.btn_perf.setStyleSheet("background-color: #3d2f00; border-color: #ffd700; color: #ffd700; font-weight: bold;")
        else:
            self.btn_perf.setText("📊 性能日志: 关")
            self.btn_perf.setStyleSheet("")
        self.save_persisted_state()

    def _setup_table_headers(self):
        """动态配置表格列头与列宽 (与其他主力 Tab 100% 对齐，默认极窄模式，原生一体化丝滑拖拽)"""
        self.extra_cols = get_ipo_detector_extra_cols()
        headers = get_ipo_detector_table_headers(self.extra_cols)
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)

        hv = self.table.horizontalHeader()
        hv.setSectionsClickable(True)
        hv.setSortIndicatorShown(True)
        try:
            hv.sectionClicked.disconnect()
        except Exception:
            pass
        hv.sectionClicked.connect(self._on_header_section_clicked)

        # ATS 与检测器子进程会并发写 window_config.json；列布局单独落盘，
        # 避免被其他 Tab 的窗口状态覆盖，并从旧配置节点兼容迁移。
        if not self._header_persistence_initialized:
            default_widths = get_ipo_detector_default_widths(self.extra_cols)
            self.table.setup_persistence(
                config_key="ats_ipo_subnew_detector_headers_v6",
                default_widths=default_widths,
                storage_path=os.path.join(
                    os.path.dirname(get_ipo_detector_layout_file()),
                    "ipo_detector_columns.json",
                ),
            )
            self._header_persistence_initialized = True
        else:
            # ats_col 热更新后按列名恢复仍然存在的列，不重复安装持久化回调。
            QTimer.singleShot(250, self.table.restore_header_state)
        hv.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        if not self._header_resize_callback_connected:
            hv.sectionResized.connect(self._on_header_section_resized)
            self._header_resize_callback_connected = True
        self._update_velocity_header()
        QTimer.singleShot(0, self.adjust_columns_to_viewport)

    def _get_current_segment_mode_key(self) -> str:
        modes = ["30m", "60m", "120m", "240m", "1d"]
        index = self.combo_segment_mode.currentIndex() if hasattr(self, "combo_segment_mode") else 1
        return modes[index] if 0 <= index < len(modes) else "60m"

    def _on_segment_mode_changed(self, index: int):
        try:
            save_config_node("ats_ipo_velocity_segment_mode", int(index))
        except Exception as exc:
            logger.debug(f"保存涨速周期配置异常: {exc}")
        self._update_velocity_header()
        self.trigger_scan()

    def _update_velocity_header(self):
        if not hasattr(self, "table") or not hasattr(self, "extra_cols"):
            return
        labels = {"30m": "30分涨速%", "60m": "60分涨速%", "120m": "120分涨速%",
                  "240m": "240分涨速%", "1d": "5日涨速%"}
        col = 10 + len(self.extra_cols)
        item = self.table.horizontalHeaderItem(col)
        if item:
            item.setText(labels.get(self._get_current_segment_mode_key(), "时段涨速%"))

    def adjust_columns_to_viewport(self):
        """
        自适应调整表格列宽，消灭全屏/大窗口下的右侧黑边：
        - 优先将视口多余空间补充给【操作建议 / 为什么 (预下单逻辑)】长文本列；
        - 若视口宽度不足以容纳所有列的最小宽度，则启用水平滚动条，不压缩关键数值列；
        - 确保右边缘永远贴合视口，彻底消灭黑边。
        """
        if not hasattr(self, "table") or self.table is None:
            return
        hv = self.table.horizontalHeader()
        if hv is None:
            return
        col_cnt = self.table.columnCount()
        if col_cnt == 0:
            return

        vp_width = self.table.viewport().width()
        if vp_width <= 0:
            return

        # 定位【操作建议 / 为什么】列
        action_col = -1
        for c in range(col_cnt):
            it = self.table.horizontalHeaderItem(c)
            if it and ("操作建议" in it.text() or "预下单" in it.text()):
                action_col = c
                break
        if action_col == -1 and col_cnt >= 3:
            action_col = col_cnt - 3

        if action_col < 0:
            return

        # 计算除了 action_col 外，其他所有可见列的宽度之和
        other_widths = 0
        for c in range(col_cnt):
            if c == action_col or self.table.isColumnHidden(c):
                continue
            other_widths += self.table.columnWidth(c)

        min_action_width = 220
        available_for_action = vp_width - other_widths
        target_width = max(min_action_width, available_for_action)

        current_action_w = self.table.columnWidth(action_col)
        if abs(current_action_w - target_width) > 1:
            self._is_adjusting_viewport = True
            try:
                hv.blockSignals(True)
                self.table.setColumnWidth(action_col, target_width)
                hv.blockSignals(False)
            finally:
                self._is_adjusting_viewport = False

    def _on_header_section_resized(self, logical_index: int, old_size: int, new_size: int):
        """用户拖拽列宽时，操作建议列随之自适应伸缩，保持右侧严密贴合视口"""
        if getattr(self, "_is_adjusting_viewport", False):
            return
        col_cnt = self.table.columnCount()
        action_col = col_cnt - 3 if col_cnt >= 3 else -1
        if logical_index != action_col:
            QTimer.singleShot(10, self.adjust_columns_to_viewport)

    def resizeEvent(self, event):
        """窗口尺寸变动事件：自适应铺满视口消灭黑边"""
        super().resizeEvent(event)
        self.adjust_columns_to_viewport()

    def changeEvent(self, event):
        """窗口状态变更事件：最大化/还原即时自适应消灭黑边"""
        super().changeEvent(event)
        from PyQt6.QtCore import QEvent
        if event.type() == QEvent.Type.WindowStateChange:
            QTimer.singleShot(0, self.adjust_columns_to_viewport)
            QTimer.singleShot(60, self.adjust_columns_to_viewport)

    def showEvent(self, event):
        """窗口初次展现：先做视口自适应，再应用用户保存的列布局。"""
        super().showEvent(event)
        if self._magnetic_dock.get_anchor_edge():
            self.hover_timer.start()
        QTimer.singleShot(0, self.adjust_columns_to_viewport)
        QTimer.singleShot(100, self.adjust_columns_to_viewport)
        if not self._initial_header_layout_restored and not self._initial_header_layout_restore_scheduled:
            self._initial_header_layout_restore_scheduled = True
            QTimer.singleShot(250, self._restore_initial_header_layout)

    def moveEvent(self, event):
        super().moveEvent(event)
        if (hasattr(self, "snap_timer") and self.isVisible() and not self.is_hidden_state
                and not getattr(self, "_in_snap_action", False)
                and not (self.isMinimized() or self.isMaximized() or self.isFullScreen())):
            self.hover_timer.stop()
            self.snap_timer.start()

    def nativeEvent(self, event_type, message):
        if (event_type == b"windows_generic_MSG"
                and MSG.from_address(int(message)).message == IPO_RESTORE_DOCK_MESSAGE):
            QTimer.singleShot(0, self._restore_docked_window)
            return True, 0
        return False, 0

    def show_normal_position(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def hide_to_edge(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.hide_to_edge()

    def _restore_docked_window(self):
        if not self._closing:
            self.show_normal_position()

    def _restore_initial_header_layout(self):
        self._initial_header_layout_restore_scheduled = False
        if self._initial_header_layout_restored:
            return
        self._initial_header_layout_restored = True
        if hasattr(self.table, "restore_header_state"):
            self.table.restore_header_state()

    def _on_header_section_clicked(self, logical_index: int):
        """【📊 表头点击排序】支持全表高精度数值与文本升降序切换"""
        total_cols = self.table.columnCount()
        # 最后一列是操作按钮，不进行排序
        if logical_index >= total_cols - 1:
            return

        if getattr(self, "_current_sort_col", -1) == logical_index:
            # 同一列切换升降序
            if self._current_sort_order == Qt.SortOrder.DescendingOrder:
                self._current_sort_order = Qt.SortOrder.AscendingOrder
            else:
                self._current_sort_order = Qt.SortOrder.DescendingOrder
        else:
            self._current_sort_col = logical_index
            # 默认降序 (看涨跌幅、偏离度、连阳等更符合看盘习惯)
            self._current_sort_order = Qt.SortOrder.DescendingOrder

        self.table.horizontalHeader().setSortIndicator(self._current_sort_col, self._current_sort_order)
        self._apply_current_sort()

    def _apply_current_sort(self):
        """应用当前记录的排序列与排序方向"""
        col = getattr(self, "_current_sort_col", -1)
        if col < 0 or col >= self.table.columnCount() - 1:
            return
        if getattr(self, "_is_table_updating", False):
            return

        try:
            self.table.setSortingEnabled(True)
            self.table.sortItems(col, self._current_sort_order)
        except Exception as e:
            logger.debug(f"表格排序异常: {e}")

    def _rebuild_table_rows(self):
        """根据当前 monitored_codes 重建表格行"""
        # 新增标的立即从完整底座补齐慢字段，不等待下一次推送。
        if getattr(self, "ipc_mgr", None):
            with self._stream_ui_lock:
                self.ipc_df = self.ipc_mgr.get_current_df(tuple(self.monitored_codes))
        self._is_table_updating = True
        self.table.setSortingEnabled(False)
        self.table.setUpdatesEnabled(False)
        try:
            n_extra = len(self.extra_cols)
            total_cols = 18 + n_extra
            if self.table.columnCount() != total_cols:
                self.table.setColumnCount(total_cols)
                headers = get_ipo_detector_table_headers(self.extra_cols)
                self.table.setHorizontalHeaderLabels(headers)
            self.table.setRowCount(len(self.monitored_codes))
            self.setWindowTitle(f"新股次新股超短检测工具 (SBC 极限 10日 VWAP 预判与异动引擎) | 新股检测 (共 {len(self.monitored_codes)} 只)")

            manual_set = set(getattr(self, "manual_codes", []))
            for row, code in enumerate(self.monitored_codes):
                name = resolve_fast_ipo_name(code)
                is_manual = (code in manual_set)

                # 代码列：绝不加 📌 前缀，保持纯 6 位数字代码清爽无截断，手工标的金色加粗
                c_item = QTableWidgetItem(code)
                if is_manual:
                    c_item.setForeground(QColor("#ffd700"))
                    f = c_item.font()
                    f.setBold(True)
                    c_item.setFont(f)
                    c_item.setToolTip(f"【📌 操盘手手工添加标的】{code} {name}")
                self.table.setItem(row, 0, c_item)

                # 名称列：操盘手明确要求标记显示在 name 上，专属 📌 徽标与金色高亮加粗
                name_disp = f"📌 {name}" if is_manual else name
                n_item = QTableWidgetItem(name_disp)
                if is_manual:
                    n_item.setForeground(QColor("#ffd700"))
                    f = n_item.font()
                    f.setBold(True)
                    n_item.setFont(f)
                    n_item.setToolTip(f"【📌 操盘手手工添加标的】{code} {name} (点击表头【名称】可优先排序)")
                self.table.setItem(row, 1, n_item)
                for c in range(2, total_cols):
                    self.table.setItem(row, c, QTableWidgetItem("--"))

                # 操作按钮 (放于最后一列: 12 + n_extra)
                btn_box = QWidget()
                btn_l = QHBoxLayout(btn_box)
                btn_l.setContentsMargins(2, 1, 2, 1)
                btn_l.setSpacing(4)
                btn_sbc = QPushButton("📈 SBC")
                btn_sbc.setFixedWidth(54)
                btn_sbc.setStyleSheet("background-color: #1a2c3a; color: #00e5ff; font-weight: bold; padding: 2px 4px;")
                btn_sbc.clicked.connect(lambda _, c=code: self._open_sbc_for_code(c))
                btn_del = QPushButton("❌")
                btn_del.setFixedWidth(28)
                btn_del.setStyleSheet("background-color: #2b1d1d; color: #ff5555; padding: 2px 4px;")
                btn_del.clicked.connect(lambda _, c=code: self.remove_stock(c))
                btn_l.addWidget(btn_sbc)
                btn_l.addWidget(btn_del)
                self.table.setCellWidget(row, 17 + n_extra, btn_box)

                # 若已有信号数据，立即填充
                if code in self.signals_map:
                    self._queue_table_render(self.signals_map[code])

            self.table.setSortingEnabled(True)
            if len(self.monitored_codes) > 0 and self.table.currentRow() < 0:
                self.table.setCurrentCell(0, 0)
        finally:
            self._is_table_updating = False
            self.table.setUpdatesEnabled(True)
            QTimer.singleShot(0, self.adjust_columns_to_viewport)

    def _update_table_row_data(self, sig: VWAPDetectorSignal, target_row: Optional[int] = None, manage_sorting: bool = True):
        """【🛡️ 整行原子原地增量更新】复用已存在的单元格对象，纯原地 setText 与调色，消除全表排版与重绘风暴"""
        prev_updating = getattr(self, "_is_table_updating", False)
        self._is_table_updating = True
        was_sorting = self.table.isSortingEnabled() if manage_sorting else False
        if was_sorting:
            self.table.setSortingEnabled(False)
        try:
            row = target_row
            if row is None:
                # 动态精确匹配目标行
                for r in range(self.table.rowCount()):
                    item = self.table.item(r, 0)
                    if item:
                        c_clean = "".join(ch for ch in item.text().strip() if ch.isdigit()).zfill(6)
                        if c_clean == sig.code:
                            row = r
                            break
            if row is None or row >= self.table.rowCount():
                return

            # 同步最新名称 (手工标的在 name 上保持 📌 标记与金色高亮)
            if sig.name:
                it_name = self.table.item(row, 1)
                is_manual = (getattr(self, "manual_codes", None) and sig.code in self.manual_codes)
                expected_name = f"📌 {sig.name}" if is_manual else sig.name
                if it_name and it_name.text() != expected_name:
                    it_name.setText(expected_name)
                if is_manual and it_name:
                    it_name.setForeground(QColor("#ffd700"))
                    f = it_name.font()
                    f.setBold(True)
                    it_name.setFont(f)

            # 检查过滤
            if getattr(self, "btn_clean", None) and self.btn_clean.isChecked():
                is_valid_signal = (sig.signal_type in ("PRE_ORDER", "PULLBACK_BUY", "BREAKOUT"))
                self.table.setRowHidden(row, not is_valid_signal)

            # 辅助函数：原地复用或创建数值单元格
            def _set_numeric_cell(col_idx, val_str, raw_val, fg=None, bg=None):
                it = self.table.item(row, col_idx)
                if isinstance(it, IPONumericTableWidgetItem):
                    if it.text() != val_str:
                        it.setText(val_str)
                    it.raw_val = float(raw_val)
                    if fg is not None:
                        it.setForeground(fg)
                    if bg is not None:
                        it.setBackground(bg)
                else:
                    it = IPONumericTableWidgetItem(val_str, raw_val=float(raw_val))
                    it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    if fg is not None:
                        it.setForeground(fg)
                    if bg is not None:
                        it.setBackground(bg)
                    self.table.setItem(row, col_idx, it)

            # 辅助函数：原地复用或创建文本单元格
            def _set_text_cell(col_idx, text_str, fg=None, bg=None, font=None, tooltip=None, align=None):
                it = self.table.item(row, col_idx)
                if it is not None:
                    if it.text() != text_str:
                        it.setText(text_str)
                    if fg is not None:
                        it.setForeground(fg)
                    if bg is not None:
                        it.setBackground(bg)
                    if font is not None:
                        it.setFont(font)
                    if tooltip is not None:
                        it.setToolTip(tooltip)
                    if align is not None:
                        it.setTextAlignment(align)
                else:
                    it = QTableWidgetItem(text_str)
                    if fg is not None:
                        it.setForeground(fg)
                    if bg is not None:
                        it.setBackground(bg)
                    if font is not None:
                        it.setFont(font)
                    if tooltip is not None:
                        it.setToolTip(tooltip)
                    if align is not None:
                        it.setTextAlignment(align)
                    self.table.setItem(row, col_idx, it)

            # 2. 现价
            p_str = f"{sig.price:.2f}" if sig.price > 0 else "--"
            _set_numeric_cell(2, p_str, float(sig.price) if sig.price > 0 else -999999.0)

            # 3. 涨跌幅
            chg_str = f"{sig.change_pct:+.2f}%" if sig.price > 0 else "--"
            chg_fg = QColor("#ff4444") if sig.change_pct > 0 else (QColor("#00ff88") if sig.change_pct < 0 else QColor("#e2e2e5"))
            _set_numeric_cell(3, chg_str, float(sig.change_pct) if sig.price > 0 else -999999.0, fg=chg_fg)

            # 4. 10d VWAP
            vw_str = f"{sig.vwap:.2f}" if sig.vwap > 0 else "--"
            _set_numeric_cell(4, vw_str, float(sig.vwap) if sig.vwap > 0 else -999999.0, fg=QColor("#ffcc00"))
            vwap_item = self.table.item(row, 4)
            if vwap_item:
                sessions = int((sig.extra_data or {}).get("ipo_vwap_sessions", 0) or 0)
                vwap_item.setToolTip(
                    f"10日VWAP分钟链路；当前有效覆盖 {sessions} 个交易日"
                    if sessions else "10日VWAP分钟数据暂不可用"
                )

            # 5. VWAP偏离
            diff_str = f"{sig.vwap_diff_pct:+.1f}%" if sig.vwap > 0 else "--"
            diff_fg = QColor("#ff8800") if sig.vwap_diff_pct > 0 else (QColor("#00bbff") if sig.vwap_diff_pct < 0 else QColor("#e2e2e5"))
            _set_numeric_cell(5, diff_str, float(sig.vwap_diff_pct) if sig.vwap > 0 else -999999.0, fg=diff_fg)

            # 6. VWAP结构形态 (融合通道形态阶段徽章、赛马动能分与启动时点)
            ch_stage_cn = getattr(sig, "channel_stage_cn", "")
            if ch_stage_cn == "👑 次级买点":
                struct_fg = QColor("#ffd700")
                struct_font = QFont("Arial", 9, QFont.Weight.Bold)
            elif ch_stage_cn in ("⏳ 缩量回踩", "🚀 首次试盘"):
                struct_fg = QColor("#00ff88")
                struct_font = QFont("Arial", 9, QFont.Weight.Bold)
            elif sig.consolidation_days >= 1:
                struct_fg = QColor("#ffd700")
                struct_font = QFont("Arial", 9, QFont.Weight.Bold)
            elif sig.pullback_no_touch:
                struct_fg = QColor("#00ff88")
                struct_font = QFont("Arial", 9, QFont.Weight.Bold)
            else:
                struct_fg = QColor("#e2e2e5")
                struct_font = None

            display_struct = sig.structure_tag
            if ch_stage_cn:
                display_struct = f"[{ch_stage_cn}] {display_struct}"
            elif getattr(sig, "horse_race_score", 0.0) > 0:
                t_str = getattr(sig, "launch_time_str", "")
                t_tag = f" {t_str}" if (t_str and t_str != "未启动") else ""
                display_struct = f"[{sig.horse_race_score:.0f}分{t_tag}] {sig.structure_tag}"
            
            struct_tt = f"【形态】{display_struct}"
            if ch_stage_cn:
                struct_tt += f"\n通道阶段: {sig.channel_stage} ({ch_stage_cn})"
            _set_text_cell(6, display_struct, fg=struct_fg, font=struct_font, tooltip=struct_tt)

            # 7. 大趋势K线状态
            trend_fg = QColor("#ff33aa") if sig.has_kline_launch_sig else QColor("#e2e2e5")
            _set_text_cell(7, sig.trend_desc or "--", fg=trend_fg)

            # 8. 信号评级 (融合生命周期S0~S5、形态质量SS/S/A与终极闭环信号)
            sig_fg = QColor("#ffd700")
            sig_bg = QColor("#2d2400")
            if sig.signal_type == "CLIMAX_EXIT" or getattr(sig, "is_climax_exit", False):
                sig_fg = QColor("#ff3333")
                sig_bg = QColor("#3d0b0b")
            elif sig.signal_type in ("SECONDARY_BUY", "IPO_FIRST_BUY"):
                sig_fg = QColor("#ffd700")
                sig_bg = QColor("#1f2c18")
            elif sig.signal_type == "PULLBACK_BUY":
                sig_fg = QColor("#00ff88")
                sig_bg = QColor("#002d18")
            elif sig.signal_type == "BREAKOUT":
                sig_fg = QColor("#ff007f")
                sig_bg = QColor("#2d0015")
            elif sig.signal_type == "WEAK_EXIT":
                sig_fg = QColor("#ff5555")
                sig_bg = QColor("#2d1111")
            elif sig.signal_type == "WATCH":
                sig_fg = QColor("#ffffff")
                sig_bg = QColor("#1f2430")

            level_str = sig.signal_level
            q_grade = getattr(sig, "quality_grade", "")
            if q_grade and q_grade not in level_str:
                level_str = f"{level_str} | {q_grade}"
            hr_tier = getattr(sig, "horse_race_tier", "")
            if hr_tier and hr_tier not in ("⚪ 观察", "--") and hr_tier not in level_str and hr_tier != ch_stage_cn:
                level_str = f"{hr_tier} {level_str}"
            _set_text_cell(8, level_str, fg=sig_fg, bg=sig_bg, font=QFont("Arial", 9, QFont.Weight.Bold))

            # 9. 极窄止损位 (支持抬高底 higher_low_stop 专属防守提示)
            sl_price = sig.stop_loss_price
            if getattr(sig, "higher_low_stop", 0.0) > 0 and getattr(sig, "channel_stage", "") == "SECONDARY_BUY":
                sl_price = sig.higher_low_stop
            sl_str = f"{sl_price:.2f}" if sl_price > 0 else "--"
            sl_tt = f"建议止损位: {sl_price:.2f}" if sl_price > 0 else ""
            if getattr(sig, "higher_low_stop", 0.0) > 0:
                sl_tt = (
                    f"【抬高底次级防守位】: {sig.higher_low_stop:.2f}元\n"
                    f"• 跌破 0.99 立即斩仓止损出局\n"
                    f"• 大底报废失效位: {getattr(sig, 'base_low_invalid', 0.0):.2f}元"
                )
            _set_numeric_cell(9, sl_str, float(sl_price) if sl_price > 0 else -999999.0, fg=QColor("#ff5555"))
            it_sl = self.table.item(row, 9)
            if it_sl and sl_tt:
                it_sl.setToolTip(sl_tt)

            # ── 动态自定义列 (ats_col, 优先从 ATS 的 IPC df 提取，tdd 兜底) ──
            ipc_row = None
            if self.ipc_df is not None and not self.ipc_df.empty:
                c_clean = sig.code
                cand_idx = [c_clean, c_clean.lstrip('0'), f"sh{c_clean}", f"sz{c_clean}", f"bj{c_clean}"]
                for c_k in cand_idx:
                    if c_k in self.ipc_df.index:
                        try:
                            ipc_row = self.ipc_df.loc[c_k]
                            break
                        except Exception:
                            pass
                if ipc_row is None and 'code' in self.ipc_df.columns:
                    try:
                        matched = self.ipc_df[self.ipc_df['code'].astype(str).str.zfill(6) == c_clean]
                        if not matched.empty:
                            ipc_row = matched.iloc[0]
                    except Exception:
                        pass

            if ipc_row is not None and hasattr(ipc_row, "iloc") and len(ipc_row.shape) > 1:
                ipc_row = ipc_row.iloc[0]

            extra_mem_row = getattr(sig, "extra_data", None) or {}

            try:
                from JohnsonUtil import commonTips as cct
                cct_co2 = [str(x).lower() for x in (getattr(cct, 'co2int', []) or [])]
                co2int = set(cct_co2).union({"ch_tc2", "ch_bc2", "ch_nod", "pdays", "pbreak", "obs_d", "win", "red"})
                col_map = getattr(cct, 'vis_column_map', {}) or {}
            except Exception:
                co2int = {"ch_tc2", "ch_bc2", "ch_nod", "pdays", "pbreak", "obs_d", "win", "red"}
                col_map = {}

            n_extra = len(self.extra_cols)
            for i, c_name in enumerate(self.extra_cols):
                col_idx = 10 + i
                mapped_name = col_map.get(c_name, col_map.get(c_name.lower(), c_name))
                cand_keys = [c_name, c_name.lower(), c_name.upper()]
                if mapped_name and mapped_name not in cand_keys:
                    cand_keys.append(mapped_name)

                raw_c_val = None
                source_row = ipc_row if ipc_row is not None else extra_mem_row
                if source_row is not None and len(source_row) > 0:
                    for k in cand_keys:
                        if k in source_row:
                            raw_c_val = source_row.get(k)
                            break

                if raw_c_val is not None and not pd.isna(raw_c_val):
                    try:
                        num_v = float(raw_c_val)
                        if not (math.isnan(num_v) or math.isinf(num_v)):
                            if c_name.lower() in co2int:
                                int_v = int(num_v)
                                disp_str = f"+{int_v}" if int_v > 0 else f"{int_v}"
                                ext_fg = QColor("#ffd700") if (c_name.lower() == "ch_bc2" and int_v > 0) else (
                                    QColor("#ff4444") if (c_name.lower() in ("win", "red") and int_v > 0) else (
                                        QColor("#00ff88") if (c_name.lower() in ("win", "red") and int_v < 0) else QColor("#e2e2e5")
                                    )
                                )
                                _set_numeric_cell(col_idx, disp_str, float(int_v), fg=ext_fg)
                            else:
                                disp_str = f"{num_v:+.2f}"
                                ext_fg = QColor("#ff4444") if num_v > 0 else (QColor("#00ff88") if num_v < 0 else QColor("#8f939d"))
                                _set_numeric_cell(col_idx, disp_str, float(num_v), fg=ext_fg)
                        else:
                            _set_numeric_cell(col_idx, "--", -999999.0)
                    except Exception:
                        _set_text_cell(col_idx, str(raw_c_val), align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                else:
                    _set_numeric_cell(col_idx, "--", -999999.0)

            # 新股检测中心专用：以上一轮10日VWAP分钟数据计算，流式价格只更新涨速和攻角。
            velocity_col = 10 + n_extra
            metrics = sig.extra_data or {}
            velocity = metrics.get("ipo_velocity_pct")
            if velocity is not None:
                try:
                    velocity = float(velocity)
                    velocity_fg = QColor("#ff4444") if velocity > 0 else (QColor("#00ff88") if velocity < 0 else QColor("#8f939d"))
                    _set_numeric_cell(velocity_col, f"{velocity:+.2f}%", velocity, fg=velocity_fg)
                    velocity_item = self.table.item(row, velocity_col)
                    if velocity_item:
                        velocity_item.setToolTip(
                            f"{metrics.get('ipo_segment_label') or '窗口'}涨速；"
                            f"基准价 {float(metrics.get('ipo_velocity_base_price') or 0):.2f}\n"
                            "来源：新股次新检测器10日VWAP分钟数据"
                        )
                except (TypeError, ValueError):
                    _set_numeric_cell(velocity_col, "--", -999999.0)
            else:
                _set_numeric_cell(velocity_col, "--", -999999.0)

            for offset, key in ((1, "ipo_turnover"), (2, "ipo_vol_ratio"), (4, "ipo_slope_angle")):
                try:
                    raw = metrics.get(key)
                    if raw is None:
                        raise ValueError("无可用值")
                    number = float(raw)
                    suffix = "%" if offset == 1 else ""
                    suffix = "°" if offset == 4 else suffix
                    _set_numeric_cell(velocity_col + offset, f"{number:.2f}{suffix}", number)
                except (TypeError, ValueError):
                    _set_numeric_cell(velocity_col + offset, "--", -999999.0)

            intent = str(metrics.get("ipo_order_intent") or "--")
            _set_text_cell(
                velocity_col + 3, intent, fg=QColor("#66ccff"),
                tooltip=f"量价结构意图: {intent}\n{metrics.get('ipo_order_intent_source', '')}"
            )

            # 为什么 / 操盘决议 (优先融合交易中心基于全数据的全局仲裁与山外有山决议)
            desc_text = getattr(sig, "global_arbitration_desc", "") or sig.signal_desc
            desc_fg = None
            role = getattr(sig, "global_fleet_role", "")
            if role == "CLIMAX_EXIT" or getattr(sig, "is_climax_exit", False):
                desc_fg = QColor("#ff4444")
            elif role == "STOP_LOSS" or sig.signal_type == "WEAK_EXIT":
                desc_fg = QColor("#ff5555")
            elif role == "SECONDARY_BUY" or sig.signal_type == "SECONDARY_BUY" or getattr(sig, "channel_stage", "") == "SECONDARY_BUY":
                desc_fg = QColor("#ffd700")
            elif role == "LEADER" or sig.signal_type == "IPO_FIRST_BUY":
                desc_fg = QColor("#00ff88")
            elif role == "VANGUARD":
                desc_fg = QColor("#00e5ff")
            elif role == "FOLLOWER":
                desc_fg = QColor("#8f93a8")
            elif role == "ICE_ABORT":
                desc_fg = QColor("#66fcf1")
            elif getattr(sig, "horse_race_rank", 999) <= 2 and sig.is_above_vwap:
                desc_fg = QColor("#00ff88")

            desc_tt = desc_text
            plan = getattr(sig, "trade_plan", None)
            if plan:
                desc_tt = (
                    f"【TradePlan 不可变交易计划】\n"
                    f"• 标的: {sig.name} ({sig.code}) | 策略: {plan.strategy_tag}\n"
                    f"• 建议动作: {plan.suggested_action} | 建议仓位: {plan.position_pct:.0f}%\n"
                    f"• 买入网格: {plan.buy_zone_lower:.2f} ~ {plan.buy_zone_upper:.2f} (触发: {plan.trigger_price:.2f})\n"
                    f"• 抬高底防守止损: {plan.higher_low_stop:.2f}元\n"
                    f"• 大底失效位: {plan.base_low_invalid:.2f}元\n"
                    f"• 目标位1(通道中轨): {plan.target_1_channel_mid:.2f}元\n"
                    f"• 目标位2(突破前高): {plan.target_2_breakout_high:.2f}元\n"
                    f"-----------------------------------------\n"
                    f"{desc_text}"
                )
            _set_text_cell(15 + n_extra, desc_text, tooltip=desc_tt, fg=desc_fg)


            # 更新时间
            _set_text_cell(16 + n_extra, sig.update_time or "--")
        finally:
            if was_sorting:
                self.table.setSortingEnabled(True)
            self._is_table_updating = prev_updating

    def _refresh_all_table_arbitrations(self):
        """仲裁结果交给有时间预算的渲染队列，避免再次整表同步刷新。"""
        for sig in self.signals_map.values():
            self._queue_table_render(sig)

    def _on_open_command_room(self):
        """【🚢 集中交易总指挥室】非模态独立展示，支持点击直接联动定位主看板与全系统联动"""
        try:
            if not hasattr(self, "_command_room_dlg") or self._command_room_dlg is None:
                from ats.ui.ipo_command_room_dialog import IPOCommandRoomDialog
                self._command_room_dlg = IPOCommandRoomDialog(parent_detector_dialog=self)
            self._command_room_dlg.show()
            self._command_room_dlg.raise_()
            self._command_room_dlg.activateWindow()
        except Exception as e:
            logger.error(f"打开集中交易指挥室异常: {e}")
            QMessageBox.warning(self, "打开失败", f"集中交易指挥室无法打开：{e}")

    def select_and_focus_code(self, code: str, trigger_linkage: bool = True) -> bool:
        """
        【从外部（如集中交易指挥室）直接联动定位到检测工具中的 code 进行直接操作】
        - 自动寻找对应的代码行（包括排序或过滤状态下）；
        - 自动解除隐藏（若在过滤模式下被隐藏）；
        - 滚动至可视区域中央并高亮选中该行；
        - 若 trigger_linkage 为 True，自动联动通达信看盘与外部行情。
        """
        clean_code = "".join(c for c in str(code) if c.isdigit()).zfill(6)
        if not clean_code or len(clean_code) != 6:
            return False

        target_row = -1
        for r in range(self.table.rowCount()):
            it_c = self.table.item(r, 0)
            if it_c and "".join(c for c in it_c.text().strip() if c.isdigit()).zfill(6) == clean_code:
                target_row = r
                break

        if target_row >= 0:
            if self.table.isRowHidden(target_row):
                self.table.setRowHidden(target_row, False)
            self.table.setCurrentCell(target_row, 0)
            self.table.selectRow(target_row)
            item = self.table.item(target_row, 0)
            if item:
                from PyQt6.QtWidgets import QAbstractItemView
                self.table.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)
            if trigger_linkage:
                self._trigger_linkage_for_row(target_row, force=True)
            return True
        return False


    def _open_sbc_for_code(self, code: str):

        """【📈 一键调出 SBC 走势】秒级打开 10d VWAP 分时图"""
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            dlg = open_sbc_chart_dialog(code=code, period_mode="10d")
            if dlg:
                dlg.show()
                dlg.raise_()
                dlg.activateWindow()
        except Exception as e:
            logger.error(f"打开 SBC 走势图异常: {e}")

    def _on_tile_sbc_clicked(self):
        """【📈 一键平铺 SBC】
        - 优先平铺操盘手在表格视图中主动选择的标的 (支持鼠标点击选择、Ctrl 单选/加选、Shift 连续范围多选)；
        - 若当前未选择任何行，自动平铺默认前 4 只标的 (信号优先，兜底前 4 只)；
        - 自动在当前屏幕进行整齐网格平铺重排对齐。
        """
        # 1. 优先获取操盘手在表格视图中主动选中的标的 (单选、Ctrl加选、Shift多选)
        selected_rows = sorted(list(set(idx.row() for idx in self.table.selectedIndexes())))
        selected_codes = []
        if selected_rows:
            for r in selected_rows:
                if not self.table.isRowHidden(r):
                    it_c = self.table.item(r, 0)
                    if it_c and it_c.text().strip():
                        c_clean = "".join(ch for ch in it_c.text().strip() if ch.isdigit()).zfill(6)
                        if c_clean and len(c_clean) == 6 and c_clean not in selected_codes:
                            selected_codes.append(c_clean)

        if selected_codes:
            candidates = selected_codes
            self.lbl_status.setText(f"📈 正在一键平铺操盘手选中的 {len(candidates)} 只标的 SBC 走势图...")
        else:
            # 2. 未选择任何行时回退默认逻辑：优先取排在前面有信号的最多 4 只标的，兜底取前 4 只
            candidates = []
            for c in self.monitored_codes:
                sig = self.signals_map.get(c)
                if sig and sig.signal_type in ("PRE_ORDER", "PULLBACK_BUY", "BREAKOUT"):
                    candidates.append(c)
            if not candidates:
                candidates = self.monitored_codes[:4]
            else:
                candidates = candidates[:4]
            self.lbl_status.setText(f"📈 正在一键平铺默认关注的 {len(candidates)} 只标的 SBC 走势图...")

        if not candidates:
            return

        from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog, rearrange_all_sbc_windows
        for c in candidates:
            dlg = open_sbc_chart_dialog(code=c, period_mode="10d")
            if dlg:
                dlg.show()

        # 短暂延时自动在屏幕网格平铺重排
        QTimer.singleShot(250, rearrange_all_sbc_windows)

    def _on_filter_toggled(self, checked: bool):
        """过滤仅看有预下单/启动信号标的"""
        for r in range(self.table.rowCount()):
            it_code = self.table.item(r, 0)
            if it_code:
                c = it_code.text()
                sig = self.signals_map.get(c)
                if checked:
                    is_valid = (sig is not None and sig.signal_type in ("PRE_ORDER", "PULLBACK_BUY", "BREAKOUT"))
                    self.table.setRowHidden(r, not is_valid)
                else:
                    self.table.setRowHidden(r, False)

    def _show_code_context_menu(self, pos):
        """【📋 代码输入框右键快捷菜单】支持右键一键粘贴并清洗股票代码、一键粘贴并添加"""
        menu = QMenu(self.txt_code)
        menu.setStyleSheet("""
            QMenu { background-color: #0f172a; color: #f8fafc; border: 1px solid #334155; padding: 4px; font-size: 9pt; }
            QMenu::item:selected { background-color: #1e293b; color: #38bdf8; }
            QMenu::separator { height: 1px; background-color: #334155; margin: 3px 0; }
        """)

        # 检查系统剪贴板内容
        clipboard = QApplication.clipboard()
        clip_text = clipboard.text().strip() if clipboard else ""

        # 智能提取股票代码 (优先提取连续数字)
        digits_only = "".join(filter(str.isdigit, clip_text))
        extracted_code = ""
        if len(digits_only) == 6:
            extracted_code = digits_only
        elif len(digits_only) > 6:
            extracted_code = digits_only[:6]

        # 1. 粘贴股票代码选项
        if extracted_code:
            act_paste_code = menu.addAction(f"📋 粘贴股票代码: {extracted_code}")
            act_paste_code.triggered.connect(lambda: self._paste_code_to_input(extracted_code))

            act_paste_and_add = menu.addAction(f"➕ 粘贴并立即添加 ({extracted_code})")
            act_paste_and_add.triggered.connect(lambda: self._paste_and_add_code(extracted_code))
            menu.addSeparator()
        elif clip_text:
            display_text = clip_text if len(clip_text) <= 10 else f"{clip_text[:10]}..."
            act_paste_text = menu.addAction(f"📋 粘贴剪贴板内容 ({display_text})")
            act_paste_text.triggered.connect(self.txt_code.paste)
            menu.addSeparator()
        else:
            act_paste_empty = menu.addAction("📋 粘贴 (剪贴板为空)")
            act_paste_empty.setEnabled(False)
            menu.addSeparator()

        # 2. 基础编辑操作 (复制/剪切/全选/清空)
        has_selection = self.txt_code.hasSelectedText()
        has_text = bool(self.txt_code.text().strip())

        act_copy = menu.addAction("📑 复制 (Copy)")
        act_copy.setEnabled(has_selection or has_text)
        act_copy.triggered.connect(lambda: self.txt_code.copy() if has_selection else (clipboard.setText(self.txt_code.text()) if clipboard else None))

        act_cut = menu.addAction("✂️ 剪切 (Cut)")
        act_cut.setEnabled(has_selection)
        act_cut.triggered.connect(self.txt_code.cut)

        act_select_all = menu.addAction("🔘 全选 (Select All)")
        act_select_all.setEnabled(has_text)
        act_select_all.triggered.connect(self.txt_code.selectAll)

        menu.addSeparator()
        act_clear = menu.addAction("🧹 清空输入框")
        act_clear.setEnabled(has_text)
        act_clear.triggered.connect(self.txt_code.clear)

        menu.exec(self.txt_code.mapToGlobal(pos))

    def _paste_code_to_input(self, code: str):
        """将提取的代码填入输入框并聚焦"""
        self.txt_code.setText(code)
        self.txt_code.setFocus()
        self.txt_code.selectAll()

    def _paste_and_add_code(self, code: str):
        """将提取的代码填入并立即添加到监控池"""
        self.txt_code.setText(code)
        self._on_add_code_clicked()

    def _on_add_code_clicked(self):
        raw = self.txt_code.text().strip()
        if raw:
            self.add_stock(raw)
            self.txt_code.clear()

    def _auto_sync_bottom_ipo_stocks(self, force: bool = False):
        """
        【🤖 底层新股次新股全自动增量同步管道】
        - 异步增量拉取东方财富最新 IPO 上市日历 (fetch_ipo_calendar)；
        - 自动提取真正已上市的最新标的，与当前监控池自动增量合并；
        - 操盘手手工添加的代码 (manual_codes) 享有最高优先级，始终置顶于首部；
        - 操盘手无需每日手动敲代码维护，系统自动追踪全市场最新上市新股并自动入池！
        """
        is_trading, _ = self._check_is_trading_time()
        if not is_trading and not force:
            return
        import threading
        def _bg_task():
            try:
                fetcher = NewStockFetcher.get_instance()
                fetcher.fetch_ipo_calendar(page_size=100, force=force)
                latest_codes = self._get_default_ipo_subnew_codes()
                if not latest_codes:
                    return

                def _main_thread_merge():
                    try:
                        existing_set = set(self.monitored_codes)
                        new_found = [c for c in latest_codes if c not in existing_set]
                        if new_found:
                            merged = list(getattr(self, "manual_codes", []))
                            for c in self.monitored_codes:
                                if c not in merged:
                                    merged.append(c)
                            for c in latest_codes:
                                if c not in merged:
                                    merged.append(c)
                            self.monitored_codes = list(dict.fromkeys(merged))
                            self._rebuild_table_rows()
                            if hasattr(self, "lbl_status"):
                                self.lbl_status.setText(f"🤖 [自动同步] 已增量拉取新上市股票: 新增 {len(new_found)} 只 (全池共 {len(self.monitored_codes)} 只)")
                    except Exception as ex_m:
                        logger.debug(f"合并底层新股至监控池异常: {ex_m}")

                QTimer.singleShot(0, _main_thread_merge)
            except Exception as ex:
                logger.debug(f"后台异步同步底层新股异常: {ex}")

        t = threading.Thread(target=_bg_task, daemon=True)
        t.start()

    def _on_reset_default_clicked(self):
        codes = self._get_default_ipo_subnew_codes()
        # 🛡️ 核心保障：重置新股池时 100% 优先保留手工添加的代码！
        merged = list(getattr(self, "manual_codes", []))
        for c in codes:
            if c not in merged:
                merged.append(c)
        self.monitored_codes = list(dict.fromkeys(merged))
        self._rebuild_table_rows()
        self.save_persisted_state()
        self.trigger_scan()

    def _open_arbitration_detail_for_row(self, row: int):
        """【🎯 操作建议与集中仲裁极速详情窗】：从单例复用池秒级调出/刷新详情窗"""
        it = self.table.item(row, 0)
        if not it:
            return
        code = "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6)
        sig = self.signals_map.get(code)
        try:
            from ats.ui.ipo_arbitration_detail_dialog import IPOArbitrationDetailDialog
            IPOArbitrationDetailDialog.show_or_update(code, signal_obj=sig, parent=self)
            self.lbl_status.setText(f"🎯 已调出操作建议与集中仲裁详情: {code}")
        except Exception as e:
            logger.error(f"调出集中仲裁透视详情窗异常: {e}")

    def _on_table_double_clicked(self, row: int, col: int):
        """
        双击单元格智能分发：
        - 若双击“操作建议 / 为什么 (预下单逻辑)”列：秒级调出/复用集中仲裁详情窗 (极速模式)；
        - 若双击其它列 (代码/名称/现价等)：秒级调出 SBC 10d VWAP 走势图。
        """
        it = self.table.item(row, 0)
        if not it:
            return
        code = "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6)
        desc_col = 15 + len(self.extra_cols)
        if col == desc_col:
            self._open_arbitration_detail_for_row(row)
        else:
            self._open_sbc_for_code(code)

    def _on_shortcut_space_open_sbc(self):
        row = self.table.currentRow()
        if row >= 0:
            it = self.table.item(row, 0)
            if it:
                self._open_sbc_for_code(it.text().strip())

    def _broadcast_link_external(self, code: str) -> dict:
        """按 ATS 全局 TDX/THS/VIS 联动选项联动外部行情终端"""
        try:
            from ats.ui.styles import dispatch_ats_external_linkage
            return dispatch_ats_external_linkage(code, widget=self)
        except Exception as e:
            logger.debug(f"[IPODetector] 外部联动异常: {e}")
            return {"tdx": False, "ths": False, "vis": False}

    def _on_shortcut_f_linkage(self):
        """按 Alt+F 联动外部行情软件 (跟随 ATS TDX/THS/VIS 选项)"""
        row = self.table.currentRow()
        if row >= 0:
            it = self.table.item(row, 0)
            if it:
                code = it.text().strip()
                flags = self._broadcast_link_external(code)
                from ats.ui.styles import format_ats_linkage_targets
                targets = format_ats_linkage_targets(flags)
                if targets == "未开启":
                    self.lbl_status.setText(f"🔗 联动已跳过 (ATS 未勾选 TDX/THS/VIS): {code}")
                else:
                    self.lbl_status.setText(f"🔗 已联动 [{targets}]: {code}")

    def _on_shortcut_q_rearrange(self):
        """按 Alt+Q 重排桌面所有 SBC 窗口"""
        try:
            from ats.ui.intraday_strategy_dialog import rearrange_all_sbc_windows
            rearrange_all_sbc_windows()
        except Exception:
            pass

    def _on_shortcut_delete(self):
        row = self.table.currentRow()
        if row >= 0:
            it = self.table.item(row, 0)
            if it:
                self.remove_stock(it.text().strip())

    def _find_next_visible_row(self, start_row: int, target_row: int, forward: bool = True) -> int:
        """寻找目标位置最近的未隐藏行 (完美兼容过滤模式)"""
        total = self.table.rowCount()
        if total <= 0:
            return -1
        if 0 <= target_row < total and not self.table.isRowHidden(target_row):
            return target_row
        step = 1 if forward else -1
        r = target_row
        while 0 <= r < total:
            if not self.table.isRowHidden(r):
                return r
            r += step
        r = target_row - step
        while 0 <= r < total:
            if not self.table.isRowHidden(r):
                return r
            r -= step
        return start_row

    def _handle_navigation_key(self, key) -> bool:
        """统一键盘上下翻页导航计算 (Up/Down/PageUp/PageDown)"""
        total_rows = self.table.rowCount()
        if total_rows <= 0:
            return False

        curr_row = self.table.currentRow()
        if curr_row < 0:
            curr_row = 0

        # 估算一页可见行数 (视口高度 / 行高，默认至少 4 行)
        row_h = self.table.rowHeight(0) if self.table.rowHeight(0) > 0 else 28
        visible_rows = max(3, self.table.viewport().height() // row_h)

        if key == Qt.Key.Key_Up:
            candidate = max(0, curr_row - 1)
            target_row = self._find_next_visible_row(curr_row, candidate, forward=False)
        elif key == Qt.Key.Key_Down:
            candidate = min(total_rows - 1, curr_row + 1)
            target_row = self._find_next_visible_row(curr_row, candidate, forward=True)
        elif key == Qt.Key.Key_PageUp:
            candidate = max(0, curr_row - visible_rows)
            target_row = self._find_next_visible_row(curr_row, candidate, forward=False)
        elif key == Qt.Key.Key_PageDown:
            candidate = min(total_rows - 1, curr_row + visible_rows)
            target_row = self._find_next_visible_row(curr_row, candidate, forward=True)
        else:
            return False

        if target_row >= 0:
            self.table.setCurrentCell(target_row, 0)
            item = self.table.item(target_row, 0)
            if item:
                self.table.scrollToItem(item)
            self._trigger_linkage_for_row(target_row, force=False)
            return True
        return False

    def keyPressEvent(self, event):
        """主窗口级别键盘导航支持：无论焦点在何处，均可按 Up/Down/PageUp/PageDown 上下翻页"""
        # 若焦点在输入框且正在打字，不拦截普通按键，仅拦截 Escape 键回切表格
        if hasattr(self, "txt_code") and self.txt_code.hasFocus():
            if event.key() == Qt.Key.Key_Escape:
                self.table.setFocus()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        key = event.key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            if self._handle_navigation_key(key):
                event.accept()
                return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            curr = self.table.currentRow()
            if curr >= 0:
                self._trigger_linkage_for_row(curr, force=True)
                event.accept()
                return
        super().keyPressEvent(event)

    def _on_current_cell_changed(self, currentRow: int, currentColumn: int, previousRow: int, previousColumn: int):
        """鼠标单击行或键盘上下翻页移动行时触发联动 (严格过滤更新中与同列内切换)"""
        if getattr(self, "_is_table_updating", False) or currentRow < 0:
            return
        if currentRow == previousRow:
            return
        self._trigger_linkage_for_row(currentRow, force=False)

    def _trigger_linkage_for_row(self, row: int, force: bool = False):
        """
        统一且防重的极速联动触发入口 (鼠标点击、键盘上下翻页、回车等全部统一由此分发)
        - 严格执行四重铁壁防重：更新期拦截、代码相同拦截、同行切列拦截、20ms 防抖合并；
        - 彻底杜绝出现重复触发联动。
        """
        if getattr(self, "_is_table_updating", False) or row < 0 or row >= self.table.rowCount():
            return
        it_code = self.table.item(row, 0)
        if not it_code:
            return
        code = it_code.text().strip()
        clean_code = "".join(c for c in code if c.isdigit()).zfill(6)
        if not clean_code or len(clean_code) != 6:
            return

        # 严密防重：若与上一次联动的标的一致且非强制，坚决阻断重复触发联动！
        if not force and clean_code == self._last_linkage_code:
            return

        self._pending_linkage_row = row
        self._pending_linkage_code = clean_code
        self._pending_linkage_force = bool(force)
        self._linkage_timer.start(20)

    def _fire_linkage_debounced(self):
        """20ms 防抖最终落地联动 (消灭连续按键/翻页过程中的重复/雪崩式触发)"""
        if getattr(self, "_is_table_updating", False):
            return
        code = getattr(self, "_pending_linkage_code", "")
        row = getattr(self, "_pending_linkage_row", -1)
        force = getattr(self, "_pending_linkage_force", False)
        self._pending_linkage_force = False
        if not code or row < 0 or row >= self.table.rowCount():
            return
        if not force and code == self._last_linkage_code:
            return

        self._last_linkage_code = code

        it_name = self.table.item(row, 1)
        name = it_name.text().strip() if it_name else ""

        # 联动外部终端 (跟随 ATS TDX/THS/VIS 选项，严格对齐 ATS: 仅切图，绝不触发异动管道或弹窗)
        flags = self._broadcast_link_external(code)
        from ats.ui.styles import format_ats_linkage_targets
        targets = format_ats_linkage_targets(flags)
        if targets == "未开启":
            self.lbl_status.setText(f"🔗 联动已跳过 (ATS 未勾选 TDX/THS/VIS): {code} ({name})")
        else:
            self.lbl_status.setText(f"🔗 已联动 [{targets}]: {code} ({name})")

    def _show_context_menu(self, pos):
        """右键弹出 ATS 核心基础功能菜单"""
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        it_code = self.table.item(row, 0)
        it_name = self.table.item(row, 1)
        if not it_code:
            return
        code = it_code.text().strip()
        name = it_name.text().strip() if it_name else ""
        code_clean = "".join(c for c in code if c.isdigit()).zfill(6)
        if not code_clean:
            return

        from global_favorites import GlobalFavoriteManager

        fav_mgr = GlobalFavoriteManager()
        is_fav = code_clean in fav_mgr.get_favorite_stocks()

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1a1a24;
                border: 1px solid #2e2e36;
                color: #e2e2e5;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #2c2c35;
                color: #00e5ff;
            }
        """)

        # 0. 🎯 查看操作建议与集中仲裁详情 (极速复用模式)
        act_detail = QAction(f"🎯 查看操作建议与集中仲裁详情 ({code_clean} {name})", self)
        act_detail.triggered.connect(lambda: self._open_arbitration_detail_for_row(row))
        menu.addAction(act_detail)
        menu.addSeparator()

        # 1. 复制股票代码
        copy_label = f"📋 复制股票代码 {code_clean}"
        if name:
            copy_label += f" ({name})"
        act_copy = QAction(copy_label, self)
        def _copy():
            cb = QApplication.clipboard()
            if cb:
                cb.setText(code_clean)
                self.lbl_status.setText(f"📋 已复制股票代码: {code_clean}")
        act_copy.triggered.connect(_copy)
        menu.addAction(act_copy)

        menu.addSeparator()

        # 2. ⚡ 发送到异动联动
        act_pipe = QAction(f"⚡ 发送到异动联动 ({code_clean})", self)
        def _trigger_pipe():
            def _async_send():
                try:
                    from ats.ui.base_table import send_to_linkage
                    send_to_linkage(code_clean, name, self)
                except Exception as e_pipe:
                    logger.debug(f"异步发送异动联动异常: {e_pipe}")
            import threading
            threading.Thread(target=_async_send, daemon=True).start()
            self.lbl_status.setText(f"⚡ 已发送异动联动: {code_clean}")
        act_pipe.triggered.connect(_trigger_pipe)
        menu.addAction(act_pipe)

        # 3. 📈 使用 SBC 打开独立分时图
        act_sbc = QAction(f"📈 调出 SBC 10d VWAP 走势 ({code_clean})", self)
        act_sbc.triggered.connect(lambda: self._open_sbc_for_code(code_clean))
        menu.addAction(act_sbc)

        # 3.1 📈 一键平铺选中的所有 SBC (当操盘手 Ctrl/Shift 多选了多只标的时直通一键平铺)
        selected_rows = sorted(list(set(idx.row() for idx in self.table.selectedIndexes())))
        sel_codes = []
        for r in selected_rows:
            if not self.table.isRowHidden(r):
                it = self.table.item(r, 0)
                if it and it.text().strip():
                    c_c = "".join(ch for ch in it.text().strip() if ch.isdigit()).zfill(6)
                    if c_c and len(c_c) == 6 and c_c not in sel_codes:
                        sel_codes.append(c_c)
        if len(sel_codes) > 1:
            act_tile_sel = QAction(f"📈 一键平铺选中的 {len(sel_codes)} 只标的 SBC 走势图", self)
            act_tile_sel.triggered.connect(self._on_tile_sbc_clicked)
            menu.addAction(act_tile_sel)

        # 4. 🎯 联动外部通达信/同花顺/可视化
        act_link = QAction(f"🎯 联动外部通达信/同花顺 ({code_clean})", self)
        def _link_external():
            flags = self._broadcast_link_external(code_clean)
            from ats.ui.styles import format_ats_linkage_targets
            targets = format_ats_linkage_targets(flags)
            if targets == "未开启":
                self.lbl_status.setText(f"🔗 联动已跳过 (ATS 未勾选 TDX/THS/VIS): {code_clean}")
            else:
                self.lbl_status.setText(f"🎯 已联动 [{targets}]: {code_clean}")
        act_link.triggered.connect(_link_external)
        menu.addAction(act_link)

        # 5. 🧬 调出 DNA 特征审计报告
        act_dna = QAction(f"🧬 调出 {name or code_clean} DNA 特征审计报告", self)
        def _open_dna():
            try:
                from ats.ui.multi_period_dialog import run_dna_audit_batch_qt
                run_dna_audit_batch_qt({code_clean: name}, parent=self.window())
            except Exception as e_dna:
                logger.error(f"DNA 审计唤起异常: {e_dna}")
        act_dna.triggered.connect(_open_dna)
        menu.addAction(act_dna)

        menu.addSeparator()

        # 6. ⭐ 设为重点关注 / 取消重点关注
        fav_label = f"❌ 取消重点关注 {code_clean}" if is_fav else f"⭐ 设为重点关注 {code_clean}"
        act_fav = QAction(fav_label, self)
        def _toggle_fav():
            if is_fav:
                fav_mgr.remove_favorite(code_clean)
                self.lbl_status.setText(f"已移出重点关注: {code_clean}")
            else:
                fav_mgr.add_favorite(code_clean)
                self.lbl_status.setText(f"⭐ 已加入重点关注: {code_clean}")
        act_fav.triggered.connect(_toggle_fav)
        menu.addAction(act_fav)

        menu.addSeparator()

        # 7. ❌ 从当前超短检测池移除
        act_remove = QAction(f"❌ 从超短检测池移除 {code_clean}", self)
        act_remove.triggered.connect(lambda: self.remove_stock(code_clean))
        menu.addAction(act_remove)

        # 8. ↔️ 一键自适应全列宽
        menu.addSeparator()
        act_fit = QAction("↔️ 一键自适应全列宽", self)
        act_fit.triggered.connect(self._auto_fit_columns)
        menu.addAction(act_fit)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _auto_fit_columns(self):
        """自适应调整表格所有列宽，确保全列保持 Interactive 自由拖拽并自动持久化"""
        self.table.resizeColumnsToContents()
        hv = self.table.horizontalHeader()
        for i in range(self.table.columnCount()):
            hv.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
        if hasattr(self.table, "save_header_state"):
            self.table.save_header_state(sync=False)

    def _on_ipc_poll_and_heartbeat(self):
        """消费来自 ATS 跨进程一键发送过来的新代码，同步 IPC 数据并更新心跳"""
        is_trading, _ = self._check_is_trading_time()
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            _low_pwr = bool(_pmb_is_low())
        except Exception:
            _low_pwr = False
        # 休市期 standby 改为 2000ms，deep_low_power 退避至 10000ms（心跳阈值 15s）
        desired_interval = 500 if is_trading else (10000 if _low_pwr else 2000)
        if self.ipc_timer.interval() != desired_interval:
            self.ipc_timer.setInterval(desired_interval)

        # Heartbeat readers allow 15 seconds of staleness; avoid rewriting the
        # IPC JSON file on every 500ms market-data poll.
        now = time.monotonic()
        hb_gap = 10.0 if _low_pwr and not is_trading else 5.0
        if now - getattr(self, "_last_ipc_heartbeat_at", 0.0) >= hb_gap:
            update_detector_heartbeat(os.getpid())
            self._last_ipc_heartbeat_at = now

        # 2. 🛡️【父进程存活心跳守护】：检测 ATS_MAIN_PID，若主进程已退出，本子进程 0.5s 安全退出
        main_pid_str = os.environ.get("ATS_MAIN_PID", "")
        if main_pid_str and main_pid_str.isdigit():
            main_pid = int(main_pid_str)
            is_parent_alive = True
            if sys.platform == "win32":
                try:
                    import ctypes
                    kernel32 = ctypes.windll.kernel32
                    kernel32.OpenProcess.restype = ctypes.c_void_p
                    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                    SYNCHRONIZE = 0x00100000
                    h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, main_pid)
                    if h_proc:
                        try:
                            is_parent_alive = kernel32.WaitForSingleObject(h_proc, 0) != 0
                        finally:
                            kernel32.CloseHandle(h_proc)
                    else:
                        is_parent_alive = False
                except Exception:
                    pass
            else:
                try:
                    os.kill(main_pid, 0)
                except OSError:
                    is_parent_alive = False

            if not is_parent_alive:
                logger.info(f"[IPODetector] 监测到 ATS 主进程 (PID={main_pid}) 已注销，子进程立即安全持久化并退出")
                self.close()
                return

        # 2.5 自适应响应 ATS 跨进程一键清理指令、08:30+ 跨交易日重置及 15:35 自身盘后定时瘦身（休市与盘中均生效）
        try:
            from datetime import datetime as _dt
            now_dt = _dt.now()
            today_str = now_dt.strftime("%Y-%m-%d")
            now_hm = now_dt.hour * 100 + now_dt.minute
            if not hasattr(self, "_process_started_monotonic"):
                self._process_started_monotonic = time.monotonic()
            if not hasattr(self, "_active_session_date"):
                # 00:00~08:29 启动仍属上一交易日会话，确保跨越 08:30 后必定触发一次跨日重置
                self._active_session_date = "" if now_hm < 830 else today_str
            if is_trading:
                self._saw_trading_session = True
            if now_hm >= 830 and getattr(self, "_active_session_date", None) != today_str:
                try:
                    from ats.tdx_realtime_fetcher import TDXGlobalCachePool
                    if TDXGlobalCachePool.is_trading_day(today_str):
                        self._perform_ipo_premarket_rollover(today_str)
                except Exception as e_ipo_roll:
                    logger.debug(f"[IPODetector] premarket rollover check error: {e_ipo_roll}")
            if not getattr(self, "_ipo_trim_in_progress", False):
                trim_req = pop_trim_memory_request()
                if trim_req is not None:
                    req_full = bool(trim_req.get("full_eod", not is_trading))
                    self._run_ipo_memory_cleanup(
                        full_eod=req_full,
                        req_id=str(trim_req.get("req_id") or ""),
                        tag="IPO-Detector-IPC",
                        mark_eod_day=today_str if (req_full and not is_trading and now_hm >= 1535) else None,
                    )
                elif not is_trading:
                    if now_hm >= 1535 and getattr(self, "_eod_memory_trimmed_date", None) != today_str:
                        from sys_utils import should_trigger_auto_eod_memory_cleanup
                        should_trim, _ = should_trigger_auto_eod_memory_cleanup(
                            started_at_monotonic=getattr(self, "_process_started_monotonic", 0.0),
                            saw_trading_session=bool(getattr(self, "_saw_trading_session", False)),
                            ws_threshold_mb=300.0,
                            priv_threshold_mb=400.0,
                            min_uptime_sec=300.0,
                        )
                        if should_trim:
                            self._run_ipo_memory_cleanup(full_eod=True, req_id="", tag="IPO-Detector-EOD", mark_eod_day=today_str)
        except Exception as e_trim_ipo:
            logger.debug(f"[IPODetector] memory trim check error: {e_trim_ipo}")

        # 休市心跳只负责证明子进程存活；行情、队列、配置与候选事件均留待交易时段。
        if not is_trading:
            return

        self._sync_next_day_watch_events()

        # 3. 消费跨进程待添加队列
        new_stocks = pop_queued_stocks()
        if new_stocks:
            for s in new_stocks:
                self.add_stock(s)
            self.lbl_status.setText(f"⚡ 收到来自 ATS 跨进程发送的标的: {', '.join(new_stocks)}")

        # 4. 检查 ats_col 动态配置是否热变动
        cur_extra = get_ipo_detector_extra_cols()
        if getattr(self, "extra_cols", None) != cur_extra:
            self._setup_table_headers()
            self._rebuild_table_rows()

        # 5. 从全局 IPC 同步管理器获取最新实时行情快照 (实时回补连阳/DFF/ch_bc2等自定义列)
        if getattr(self, "ipc_mgr", None) and (self.ipc_df is None or self.ipc_df.empty):
            try:
                df_now = self.ipc_mgr.get_current_df(tuple(self.monitored_codes))
                if df_now is not None and not df_now.empty:
                    was_empty = (self.ipc_df is None or self.ipc_df.empty)
                    self.ipc_df = df_now
                    # 若首次拿到实时行情，且表格已有行，触发快速刷新回补自定义列
                    if was_empty and self.table.rowCount() > 0 and not getattr(self, "_is_table_updating", False):
                        for r in range(self.table.rowCount()):
                            it_c = self.table.item(r, 0)
                            if it_c:
                                cd = it_c.text().strip()
                                if cd in self.signals_map:
                                    self._queue_table_render(self.signals_map[cd])
            except Exception as e_ipcdf:
                logger.debug(f"从 IPC 获取实时行情异常: {e_ipcdf}")

    def _perform_ipo_premarket_rollover(self, today_str: str, async_tdx_reset: bool = True) -> bool:
        """IPO 超短检测子进程 08:30+ 跨交易日重置：清空昨日行情快照与盘后标记，后台滚动 TDX 缓存与连接池。"""
        target_day = str(today_str)[:10]
        if getattr(self, "_active_session_date", None) == target_day:
            return False
        self.ipc_df = None
        self._eod_memory_trimmed_date = None
        self._saw_trading_session = False
        self._active_session_date = target_day

        def _bg_ipo_tdx_reset():
            try:
                tdx_mod = sys.modules.get("ats.tdx_realtime_fetcher")
                pool_cls = getattr(tdx_mod, "TDXGlobalCachePool", None) if tdx_mod is not None else None
                pool = getattr(pool_cls, "_instance", None) if pool_cls is not None else None
                if pool is not None and hasattr(pool, "premarket_rollover_for_new_day"):
                    pool.premarket_rollover_for_new_day(target_day)
                factory_cls = getattr(tdx_mod, "TDXConnectionPoolFactory", None) if tdx_mod is not None else None
                fetcher = factory_cls.get_fetcher() if factory_cls is not None and hasattr(factory_cls, "get_fetcher") else None
                if fetcher is not None and hasattr(fetcher, "reset_for_new_trading_day"):
                    fetcher.reset_for_new_trading_day(retest=True)
            except Exception as exc:
                logger.warning(f"[IPODetector-Rollover] 后台 TDX 盘前重置异常: {exc}")

        if async_tdx_reset:
            import threading as _threading
            _threading.Thread(target=_bg_ipo_tdx_reset, name="IPO_Premarket_TDX_Reset", daemon=True).start()
        else:
            _bg_ipo_tdx_reset()
        logger.warning(f"🌅 [IPODetector-Rollover] 交易日 {target_day} 盘前跨日重置完成！")
        return True

    def _run_ipo_memory_cleanup(
        self,
        *,
        full_eod: bool = True,
        req_id: str = "",
        tag: str = "IPO-Detector-Trim",
        mark_eod_day: Optional[str] = None,
        async_run: bool = True,
    ) -> Optional[dict]:
        """后台执行 IPO 超短检测子进程内存瘦身并向 ATS 回写前后统计。"""
        if getattr(self, "_ipo_trim_in_progress", False):
            return None
        self._ipo_trim_in_progress = True

        from sys_utils import (
            format_memory_cleanup_report,
            get_process_memory_mb,
            trim_process_working_set,
        )

        t0 = time.perf_counter()
        ws_before, priv_before = get_process_memory_mb()
        if full_eod:
            self.ipc_df = None

        def _bg_ipo_trim():
            report = None
            details = {}
            try:
                if full_eod:
                    try:
                        tdx_mod = sys.modules.get("ats.tdx_realtime_fetcher")
                        pool_cls = getattr(tdx_mod, "TDXGlobalCachePool", None) if tdx_mod is not None else None
                        pool = getattr(pool_cls, "_instance", None) if pool_cls is not None else None
                        if pool is not None and hasattr(pool, "trim_transient_caches"):
                            details["tdx_pool"] = int(pool.trim_transient_caches() or 0)
                    except Exception:
                        pass
                    try:
                        from sys_utils import clear_loaded_heavy_caches
                        details.update(clear_loaded_heavy_caches(
                            include_sina=True,
                            include_tdx_static=True,
                            include_codec=True,
                            include_hot_pool=True,
                        ))
                    except Exception:
                        pass

                trim_res = {}
                try:
                    trim_res = trim_process_working_set(collect_gc=True, tag=tag) or {}
                except Exception:
                    pass

                ws_after, priv_after = get_process_memory_mb()
                if ws_after <= 0.0 and trim_res.get("ws_after_mb"):
                    ws_after = float(trim_res.get("ws_after_mb", 0.0))
                if priv_after <= 0.0 and trim_res.get("priv_after_mb"):
                    priv_after = float(trim_res.get("priv_after_mb", 0.0))

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                report = format_memory_cleanup_report(
                    tag=tag,
                    ws_before_mb=ws_before,
                    ws_after_mb=ws_after,
                    priv_before_mb=priv_before,
                    priv_after_mb=priv_after,
                    collected=int(trim_res.get("collected", 0)),
                    trimmed=bool(trim_res.get("trimmed", False)),
                    elapsed_ms=elapsed_ms,
                    mode="全量瘦身" if full_eod else "盘中安全",
                    details=details,
                )
                report["ok"] = True
                report["pid"] = os.getpid()
                logger.warning(report["log_line"])
                if mark_eod_day:
                    self._eod_memory_trimmed_date = mark_eod_day
                    self._saw_trading_session = False
                if req_id:
                    report_ipo_detector_trim_result(req_id, report)
            except Exception as exc:
                logger.warning(f"[{tag}] IPO 检测子进程内存清理异常: {exc}")
                if req_id:
                    report_ipo_detector_trim_result(req_id, {"ok": False, "error": str(exc)})
            finally:
                self._ipo_trim_in_progress = False
            return report

        if async_run:
            import threading as _threading
            _threading.Thread(target=_bg_ipo_trim, name="IPO_MemTrim", daemon=True).start()
            return None
        return _bg_ipo_trim()

    def _sync_next_day_watch_events(self):
        """将 ATS 已确认的次日候选异动同步进检测中心监控表。"""
        try:
            import time
            from sys_utils import get_app_root
            from next_day_anomaly_watch import _read_json
            today = time.strftime("%Y-%m-%d")
            root = get_app_root()
            data_dir = os.path.join(root, "datacsv")
            eval_path = os.path.join(data_dir, "next_day_anomaly_eval_%s.json" % today)
            watch_path = os.path.join(data_dir, "next_day_anomaly_watch_%s.json" % today)
            mtime = os.path.getmtime(eval_path) if os.path.exists(eval_path) else 0
            if mtime <= getattr(self, "_next_day_watch_eval_mtime", 0):
                return
            evaluation = _read_json(eval_path, {})
            watch = _read_json(watch_path, {})
            if not evaluation:
                return
            self._next_day_watch_eval_mtime = mtime
            candidates = {item.get("code"): item for item in watch.get("candidates", [])}
            from ats.strategy.ipo_vwap_detector_engine import VWAPDetectorSignal
            updated = False
            for item in evaluation.get("candidates", {}).values():
                confirm = next((event for event in reversed(item.get("events", []))
                                if event.get("type") == "NEXT_DAY_WATCH_CONFIRM"), None)
                if not confirm:
                    continue
                event_id = str(confirm.get("event_id", ""))
                seen = getattr(self, "_next_day_watch_event_ids", set())
                if not event_id or event_id in seen:
                    continue
                seen.add(event_id)
                self._next_day_watch_event_ids = seen
                code = str(confirm.get("code", "")).zfill(6)
                if code not in self.monitored_codes:
                    self.monitored_codes.insert(0, code)
                    self._rebuild_table_rows()
                candidate = item.get("candidate", candidates.get(code, {}))
                price = float(confirm.get("price", 0) or 0)
                vwap = float((confirm.get("evidence") or {}).get("vwap", 0) or 0)
                sig = self.signals_map.get(code) or VWAPDetectorSignal(code=code, name=confirm.get("name", code))
                sig.name = str(confirm.get("name") or candidate.get("name") or code)
                sig.price = price
                sig.change_pct = float(confirm.get("pct", 0) or 0)
                sig.vwap = vwap
                sig.vwap_diff_pct = (price - vwap) / vwap * 100.0 if vwap > 0 else 0.0
                sig.is_above_vwap = bool(vwap > 0 and price >= vwap)
                sig.signal_desc = "次日候选池确认：%s | 策略 %s v%s" % (
                    confirm.get("reason", "企稳抬升确认"), confirm.get("strategy_id", ""), confirm.get("version", ""))
                metrics = dict(sig.extra_data or {})
                metrics["next_day_watch"] = {"event_id": event_id, "tier": candidate.get("tier"),
                    "phase": candidate.get("phase"), "strategy_id": confirm.get("strategy_id"),
                    "version": confirm.get("version"), "target_trade_date": today}
                sig.extra_data = metrics
                self.signals_map[code] = sig
                self._queue_table_render(sig)
                updated = True
            if updated and not self._render_timer.isActive():
                self._render_timer.start(16)
            if updated and hasattr(self, "_command_room_dlg") and self._command_room_dlg and self._command_room_dlg.isVisible():
                self._command_room_dlg.refresh_data()
        except Exception as exc:
            logger.debug("同步 ATS 次日候选异动到检测中心失败: %s", exc)

    def _run_stream_ui_update(self, callback):
        callback()

    def _on_tk_stream_data(self, df: pd.DataFrame):
        """
        【⚡ TK 流式数据直达回调】
        由 TKIPCSubscriber 后台线程推流触发，支持增量合并后的最新全局行情快照。
        0 阻塞网络请求，直通刷新监控池标的的实时行情。
        """
        if df is None or df.empty:
            return
        is_trading, _ = self._check_is_trading_time()
        current_ipc_df = getattr(self, "ipc_df", None)
        if not is_trading and current_ipc_df is not None and not current_ipc_df.empty:
            return
        try:
            with self._stream_ui_lock:
                self.ipc_df = df
                if self._stream_ui_pending:
                    return
                self._stream_ui_pending = True
            def _ui_update():
                if getattr(self, '_closing', False):
                    return
                with self._stream_ui_lock:
                    self._stream_ui_pending = False
                    df = self.ipc_df
                try:
                    if df is None or df.empty:
                        return
                    if getattr(self, "_is_table_updating", False):
                        return
                    for r in range(self.table.rowCount()):
                        it_c = self.table.item(r, 0)
                        if not it_c:
                            continue
                        code = "".join(ch for ch in it_c.text().strip() if ch.isdigit()).zfill(6)
                        if code in df.index:
                            row_data = df.loc[code]
                            sig = self.signals_map.get(code)
                            if sig:
                                if 'trade' in row_data and pd.notna(row_data['trade']) and float(row_data['trade']) > 0:
                                    sig.price = float(row_data['trade'])
                                if 'changepercent' in row_data and pd.notna(row_data['changepercent']):
                                    sig.change_pct = float(row_data['changepercent'])
                                if sig.vwap > 0:
                                    sig.vwap_diff_pct = (sig.price - sig.vwap) / sig.vwap * 100.0
                                    sig.is_above_vwap = sig.price >= sig.vwap
                                metrics = sig.extra_data or {}
                                base = float(metrics.get("ipo_velocity_base_price") or 0.0)
                                if base > 0 and sig.price > 0:
                                    velocity = (sig.price / base - 1.0) * 100.0
                                    metrics["ipo_velocity_pct"] = round(velocity, 2)
                                    minutes = max(1, int(metrics.get("ipo_velocity_minutes") or 1))
                                    metrics["ipo_slope_angle"] = round(math.degrees(math.atan(velocity * 60.0 / minutes)), 1)
                                    bias = metrics.get("ipo_multi_day_bias", "多周期结构分化")
                                    if velocity >= 0.3 and bias in ("多日动能增强", "多日趋势偏强") and sig.is_above_vwap:
                                        metrics["ipo_order_intent"] = "短长趋势共振"
                                    elif velocity <= -0.3 and bias in ("多日动能走弱", "多日趋势承压"):
                                        metrics["ipo_order_intent"] = "短长周期同步承压"
                                    elif velocity <= -0.3 and bias in ("多日动能增强", "多日趋势偏强"):
                                        metrics["ipo_order_intent"] = "短线回落、长周期偏强"
                                    else:
                                        metrics["ipo_order_intent"] = bias
                                    sig.extra_data = metrics
                                self._queue_table_render(sig)

                    # 🚀 [IPC LINKAGE] 若集中交易指挥室处于展示状态，同步刷新赛马排位与持仓
                    if hasattr(self, "_command_room_dlg") and self._command_room_dlg is not None:
                        try:
                            if self._command_room_dlg.isVisible():
                                self._command_room_dlg.refresh_data()
                        except Exception:
                            pass
                except Exception as e:
                    logger.debug(f"UI 刷新流式数据异常: {e}")

            self._stream_ui_update_requested.emit(_ui_update)
        except Exception as e:
            with self._stream_ui_lock:
                self._stream_ui_pending = False
            logger.debug(f"_on_tk_stream_data 异常: {e}")



    def closeEvent(self, event):
        """窗口关闭时集中保存配置并安全清理全部定时器与后台任务"""
        self._closing = True
        self._pending_render_queue.clear()
        self._pending_render_codes.clear()
        self._pending_scan_result = None
        for worker in tuple(self._priority_workers):
            worker.stop()
        for timer_name in ("_render_timer", "ipc_timer", "refresh_timer", "_auto_sync_timer", "_linkage_timer",
                           "hover_timer", "snap_timer"):
            if hasattr(self, timer_name):
                t = getattr(self, timer_name)
                if t and hasattr(t, "isActive") and t.isActive():
                    try:
                        t.stop()
                    except Exception:
                        pass
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(500)
        self.save_persisted_state()
        self._magnetic_dock.on_window_closed()

        # 关联子窗口清理
        if hasattr(self, "_command_room_dlg") and self._command_room_dlg:
            try:
                self._command_room_dlg.close()
            except Exception:
                pass

        super().closeEvent(event)

        # 🛡️ 独立运行模式安全退出保护：若主窗口关闭，停止进程事件循环安全退出
        if os.environ.get("ATS_IS_IPO_DETECTOR_PROCESS") == "1" or self.parent() is None:
            app_inst = QApplication.instance()
            if app_inst:
                app_inst.quit()

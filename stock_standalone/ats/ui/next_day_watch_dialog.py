# -*- coding: utf-8 -*-
"""Next-Day Anomaly Watch Comprehensive Center (次日异动候选池综合管理中心)

Features:
1. NextDayAnomalyWatchWidget: 可直接嵌入 ATS 主看板 Tab 的核心面板，也可在独立弹窗中运行；
2. Tab 1: Premarket Manifest (盘前候选清单: 日期检索, 分层徽章, 特征明细, 板块证据, 联动看盘与SBC分时图, 支持手动/补算生成)
3. Tab 2: Intraday Verification (盘中实时后验: TDX轮询状态, 两帧确认证据链钻取, 检查点时序微图)
4. Tab 3: Multi-day Followup & Stats (跨日顺延跟踪看板: 多版本表现对比, 顺延走强兑现明细)
5. Tab 4: Strategy & JSON Config Manager (策略与规则管理: 可视表单 + 高亮JSON双向联动, 版本克隆, 防呆校验与原子保存)
6. NextDayAnomalyWatchDialog: 独立外挂伴侣窗口
"""
from __future__ import annotations

import copy
import glob
import json
import os
import time
from typing import Any, Dict, List, Optional

import pandas as pd
from PyQt6.QtCore import QByteArray, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ats.strategy.next_day_watch_config_manager import NextDayWatchConfigManager
from ats.ui.base_table import BaseATSTableWidget, send_to_linkage
from ats.ui.styles import NumericTableWidgetItem, load_config_node, save_config_nodes, setup_header_persistence
from JohnsonUtil import LoggerFactory
from next_day_anomaly_watch import _ats_custom_column_specs, _read_json, _trend_rating, _trend_score, run_cycle
from sys_utils import get_app_root, get_conf_path

logger = LoggerFactory.getLogger()


def _is_market_session_active() -> bool:
    try:
        from ats.tdx_realtime_fetcher import is_trading_time

        return bool(is_trading_time()[0])
    except Exception:
        return False

_PHASE_DISPLAY = {
    "STABILIZING": "企稳观察",
    "PRE_ACCELERATION": "启动蓄势",
    "RISING": "趋势上行",
    "ACCELERATING": "加速上行",
}
_STATUS_DISPLAY = {
    "WATCHING": "观察中",
    "EARLY_VALID": "早期有效",
}


def _update_table_cell(table: QTableWidget, row: int, col: int, text: str,
                       alignment: Optional[Qt.AlignmentFlag] = None,
                       foreground: Optional[QColor] = None,
                       is_numeric: bool = False):
    """复用既有 QTableWidgetItem，仅在内容或样式发生变化时更新，降低 Qt 重构风暴。"""
    item = table.item(row, col)
    if item is None:
        item = NumericTableWidgetItem(text) if is_numeric else QTableWidgetItem(text)
        if alignment is not None:
            item.setTextAlignment(alignment)
        if foreground is not None:
            item.setForeground(foreground)
        table.setItem(row, col, item)
    else:
        if item.text() != text:
            item.setText(text)
        if alignment is not None and item.textAlignment() != alignment:
            item.setTextAlignment(alignment)
        if foreground is not None and item.foreground().color() != foreground:
            item.setForeground(foreground)


def _format_checkpoint_price(value: Any) -> str:
    if value is None:
        return "缺失"
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return "无效"
    return f"{price:.2f}" if price > 0 and price != float("inf") else "无效"


def _auto_size_table_once(table: QTableWidget, attr_name: str = "_has_auto_sized"):
    """边界触发按需适配列宽，常态增量更新不测宽，保留用户手动调整的列宽。"""
    if not getattr(table, attr_name, False) and table.rowCount() > 0:
        table.resizeColumnsToContents()
        setattr(table, attr_name, True)


def _prepare_eval_view(evaluation, market_frame=None):
    """Repair legacy display fields from signal evidence or current RAM quotes, without I/O."""
    from next_day_anomaly_watch import _build_market_projection, _number
    from ats.bounded_evaluation_store import compact_checkpoints
    compact_checkpoints(evaluation)
    codes = {key.split(':', 1)[0] for key in evaluation.get('candidates', {})}
    quotes = dict(evaluation.get('quotes') or {})
    if (evaluation.get('target_trade_date') == time.strftime('%Y-%m-%d')
            and market_frame is not None and not market_frame.empty):
        for code, row in _build_market_projection(market_frame, None, codes)['by_code'].items():
            if code not in quotes:
                quotes[code] = {'close': row.get('trade') or row.get('close'), 'pct': row.get('percent')}
    for key, entry in evaluation.get('candidates', {}).items():
        candidate = entry.get('candidate', {})
        points = {point.get('observed_at'): point for point in entry.get('checkpoints', [])}
        for event in entry.get('events', []):
            price = _number(event.get('price'))
            point = points.get(event.get('observed_at')) or {}
            if price is not None and price > 0:
                if _number(event.get('pct')) is None:
                    pct = _number(point.get('pct'))
                    prev_close = _number(candidate.get('feature_values', {}).get('lastp1d'))
                    if pct is None and prev_close is not None and prev_close > 0 and str(event.get('observed_at', ''))[:10] == evaluation.get('target_trade_date'):
                        pct = (price / prev_close - 1) * 100
                    event['pct'] = pct
                continue
            price = _number(point.get('close'))
            source = '事件检查点'
            pct = _number(point.get('pct'))
            if price is not None and price > 0:
                prev_close = _number(candidate.get('feature_values', {}).get('lastp1d'))
                if pct is None and prev_close is not None and prev_close > 0 and str(event.get('observed_at', ''))[:10] == evaluation.get('target_trade_date'):
                    pct = (price / prev_close - 1) * 100
            else:
                quote = quotes.get(key.split(':', 1)[0], {})
                price, pct = _number(quote.get('close')), _number(quote.get('pct'))
                source = '当前缓存行情；历史事件原价缺失'
            event['price'] = price if price is not None and price > 0 else None
            event['pct'] = pct
            event['price_source'] = source if event['price'] is not None else '未取得有效报价'
    return evaluation



class NextDayWatchDataLoaderWorker(QThread):
    """Background worker for scanning and loading candidate files without freezing UI."""

    loaded = pyqtSignal(object)

    def __init__(self, target_date: Optional[str] = None, eval_only: bool = False,
                 service=None, manifest=None, sector_snapshot=None, market_frame=None):
        super().__init__()
        self.target_date = target_date
        self.eval_only = bool(eval_only)
        self.service = service
        self.manifest = manifest
        self.sector_snapshot = sector_snapshot
        self.market_frame = market_frame
        self.app_root = get_app_root()
        self.data_dir = os.path.join(self.app_root, "datacsv")

    def run(self):
        try:
            if self.service is not None:
                result = self.service.request('snapshot', target_date=self.target_date,
                    eval_only=self.eval_only, manifest=self.manifest, sector_snapshot=self.sector_snapshot)
                if not result.get('error'):
                    _prepare_eval_view(result.setdefault('eval', {}), self.market_frame)
                self.loaded.emit(result)
                return
            if self.eval_only:
                cur_date = self.target_date or time.strftime("%Y-%m-%d")
                eval_path = os.path.join(self.data_dir, f"next_day_anomaly_eval_{cur_date}.json")
                self.loaded.emit({"target_date": cur_date,
                    "eval": _prepare_eval_view(_read_json(eval_path, {}), self.market_frame), "eval_only": True})
                return

            watch_pattern = os.path.join(self.data_dir, "next_day_anomaly_watch_*.json")
            from ats.bounded_evaluation_store import evaluation_store
            files = evaluation_store.paths(watch_pattern)
            dates = []
            for f in files:
                base = os.path.basename(f)
                d = base.replace("next_day_anomaly_watch_", "").replace(".json", "")
                if len(d) == 10 and d.count("-") == 2:
                    dates.append(d)
            dates.sort(reverse=True)
            cur_date = self.target_date or (dates[0] if dates else time.strftime("%Y-%m-%d"))

            watch_path = os.path.join(self.data_dir, f"next_day_anomaly_watch_{cur_date}.json")
            watch_data = _read_json(watch_path, {})

            eval_path = os.path.join(self.data_dir, f"next_day_anomaly_eval_{cur_date}.json")
            eval_data = _read_json(eval_path, {})
            _prepare_eval_view(eval_data, self.market_frame)
            from next_day_anomaly_watch import enrich_manifest_sector_evidence
            enrich_manifest_sector_evidence(watch_data, eval_data, self.sector_snapshot)

            stats_list, delayed_winners = [], []
            stats_pattern = os.path.join(self.data_dir, "next_day_anomaly_stats_*.json")
            for sf in sorted(evaluation_store.paths(stats_pattern), reverse=True)[:30]:
                sdata = _read_json(sf, {})
                if sdata:
                    stats_list.append(sdata)
                    tdate = sdata.get('target_trade_date', '')
                    eval_data_for_stats = _read_json(os.path.join(
                        self.data_dir, f'next_day_anomaly_eval_{tdate}.json'), {})
                    for entry in eval_data_for_stats.get('candidates', {}).values():
                        candidate = entry.get('candidate', {})
                        if candidate.get('status') == 'DELAYED' or any(
                                event.get('type') == 'DELAYED' for event in entry.get('events', [])):
                            delayed_winners.append((candidate, tdate))
            self.loaded.emit({"target_date": cur_date, "dates": dates, "manifest": watch_data,
                              "eval": eval_data, "stats": stats_list,
                              "delayed_winners": delayed_winners, "eval_only": False})
        except Exception as exc:
            logger.warning("[NextDayWatchDataLoaderWorker] Background read failed: %s", exc)
            self.loaded.emit({"target_date": self.target_date, "error": str(exc),
                              "eval_only": self.eval_only})


class NextDayWatchFreezeWorker(QThread):
    """Run candidate calculation against the ATS snapshot off the UI thread."""

    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, df, config_path: str, data_dir: str, asof_date: str,
                 target_date: str, sector_snapshot=None):
        super().__init__()
        self.df = df
        self.config_path = config_path
        self.data_dir = data_dir
        self.asof_date = asof_date
        self.target_date = target_date
        self.sector_snapshot = sector_snapshot

    def run(self):
        try:
            if self.df is None or self.df.empty:
                root = get_app_root()
                for h5_path in (
                    os.path.join(root, "archives", "data", "shared_df_all.h5"),
                    os.path.join(root, "test_data_hub", "shared_df_all.h5"),
                ):
                    if not os.path.exists(h5_path):
                        continue
                    try:
                        try:
                            from JSONData.tdx_hdf5_api import _HDF_GLOBAL_LOCK as _h5_lock
                        except Exception:
                            import threading as _th
                            _h5_lock = _th.RLock()
                        with _h5_lock:
                            self.df = pd.read_hdf(h5_path, key="df_all")
                        if self.df is not None and not self.df.empty:
                            break
                    except Exception:
                        self.df = None
            if self.df is None or self.df.empty:
                self.completed.emit({"status": "no_market_data", "universe_count": 0})
                return

            result = run_cycle(
                self.df, config_path=self.config_path, data_dir=self.data_dir,
                asof_date=self.asof_date, target_date=self.target_date,
                sector_snapshot=self.sector_snapshot, observe=False, force_freeze=True
            )
            if isinstance(result, dict):
                result.setdefault("universe_count", len(self.df))
            self.completed.emit(result)
        except Exception as exc:
            logger.exception("[NextDayWatchFreezeWorker] Candidate freeze failed")
            self.failed.emit(str(exc))


class NextDayAnomalyWatchWidget(QWidget):
    """Reusable comprehensive panel for next day anomaly watch (can be embedded in tabs or dialogs)."""

    status_message_changed = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.available_dates: List[str] = []
        self.current_date: str = time.strftime("%Y-%m-%d")
        self.manifest_data: Dict[str, Any] = {}
        self.eval_data: Dict[str, Any] = {}
        self.stats_data_list: List[Dict[str, Any]] = []
        self.current_config: Dict[str, Any] = {}
        self.active_worker: Optional[NextDayWatchDataLoaderWorker] = None
        self._active_load_request = None
        self._pending_load_request = None
        self.manual_freeze_worker: Optional[NextDayWatchFreezeWorker] = None
        self.manifest_custom_specs = _ats_custom_column_specs()
        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(450)
        self._layout_save_timer.timeout.connect(self.save_splitter_layouts)

        self.auto_refresh_timer = QTimer(self)
        try:
            self.auto_refresh_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        except Exception:
            pass
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            _nd_init_ms = 3000 if _is_market_session_active() else (180000 if _pmb_is_low() else 60000)
        except Exception:
            _nd_init_ms = 3000 if _is_market_session_active() else 60000
        self.auto_refresh_timer.setInterval(_nd_init_ms)
        self.auto_refresh_timer.timeout.connect(self._on_auto_refresh_tick)

        self._init_ui()
        self._load_config_data()
        self.reload_all_data()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)

        self.tab_widget = QTabWidget()
        layout.addWidget(self.tab_widget)

        self._build_manifest_tab()
        self._build_eval_tab()
        self._build_stats_tab()
        self._build_config_tab()
        self._restore_splitter_layouts()

    def _splitters(self):
        return (self.manifest_splitter, self.eval_splitter, self.stats_splitter)

    def _restore_splitter_layouts(self):
        defaults = {
            "next_day_watch_manifest_splitter": [3, 2],
            "next_day_watch_eval_splitter": [3, 2],
            "next_day_watch_stats_splitter": [2, 1],
        }
        for splitter in self._splitters():
            state = load_config_node(f"{splitter.objectName()}_state", "")
            restored = False
            if state:
                try:
                    restored = splitter.restoreState(QByteArray.fromHex(str(state).encode("ascii")))
                except Exception as exc:
                    logger.debug("Restore %s failed: %s", splitter.objectName(), exc)
            if not restored:
                splitter.setSizes(defaults[splitter.objectName()])
            splitter.splitterMoved.connect(lambda _pos, _index: self._schedule_layout_save())

    def _schedule_layout_save(self):
        timer = getattr(self, "_layout_save_timer", None)
        if timer is not None:
            timer.start()

    def save_splitter_layouts(self):
        values = {
            f"{splitter.objectName()}_state": splitter.saveState().toHex().data().decode("ascii")
            for splitter in self._splitters()
        }
        save_config_nodes(values)

    # =========================================================================
    # Tab 1: 盘前候选清单 (Premarket Manifest Viewer)
    # =========================================================================
    def _build_manifest_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)

        top_bar.addWidget(QLabel("📅 交易日:"))
        self.combo_manifest_date = QComboBox()
        self.combo_manifest_date.setMinimumWidth(120)
        self.combo_manifest_date.currentTextChanged.connect(self._on_manifest_date_changed)
        top_bar.addWidget(self.combo_manifest_date)

        top_bar.addWidget(QLabel("分层:"))
        self.combo_tier_filter = QComboBox()
        self.combo_tier_filter.addItems(["全部分层", "Tier A (企稳支撑)", "Tier B (高低抬升)", "Tier C (温和放量)"])
        self.combo_tier_filter.currentIndexChanged.connect(self._render_manifest_table)
        top_bar.addWidget(self.combo_tier_filter)

        top_bar.addWidget(QLabel("策略:"))
        self.combo_strat_filter = QComboBox()
        self.combo_strat_filter.addItems(["全部策略", "channel_stepup"])
        self.combo_strat_filter.currentIndexChanged.connect(self._render_manifest_table)
        top_bar.addWidget(self.combo_strat_filter)

        top_bar.addWidget(QLabel("搜索:"))
        self.edit_manifest_search = QLineEdit()
        self.edit_manifest_search.setPlaceholderText("代码 / 名称 / 板块")
        self.edit_manifest_search.setClearButtonEnabled(True)
        self.edit_manifest_search.textChanged.connect(self._render_manifest_table)
        top_bar.addWidget(self.edit_manifest_search)

        self.btn_refresh_manifest = QPushButton("🔄 刷新数据")
        self.btn_refresh_manifest.clicked.connect(self.reload_all_data)
        top_bar.addWidget(self.btn_refresh_manifest)

        # ⚡ 手动补算/生成今日候选池按钮
        self.btn_manual_freeze = QPushButton("⚡ 补算生成今日候选清单")
        self.btn_manual_freeze.setToolTip("基于当前市场全量宽表数据立即执行筛选并冻结生成今日候选清单 (盘后/非08:30时间段补算)")
        self.btn_manual_freeze.setStyleSheet("""
            QPushButton {
                background-color: #3b2d12;
                color: #fbbf24;
                font-weight: bold;
                border: 1px solid #d97706;
                border-radius: 4px;
                padding: 4px 10px;
            }
            QPushButton:hover {
                background-color: #d97706;
                color: #ffffff;
            }
        """)
        self.btn_manual_freeze.clicked.connect(self._on_manual_freeze_clicked)
        top_bar.addWidget(self.btn_manual_freeze)

        top_bar.addStretch()
        layout.addLayout(top_bar)

        self.lbl_manifest_summary = QLabel("盘前概况: 正在载入...")
        self.lbl_manifest_summary.setStyleSheet("""
            background-color: #1f242c;
            border-left: 4px solid #58a6ff;
            padding: 6px 12px;
            border-radius: 4px;
            font-weight: 500;
            color: #d1d5db;
        """)
        layout.addWidget(self.lbl_manifest_summary)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setObjectName("next_day_watch_manifest_splitter")
        self.manifest_splitter = splitter
        layout.addWidget(splitter)

        self.table_manifest = QTableWidget()
        self._manifest_base_headers = [
            "代码", "名称", "分层", "阶段", "综合分", "走势评级", "所属板块", "策略版本", "关键特征摘要", "板块共振证据", "状态"
        ]
        self.table_manifest.setColumnCount(len(self._manifest_base_headers) + len(self.manifest_custom_specs))
        self.table_manifest.setHorizontalHeaderLabels(
            self._manifest_base_headers + [label for _, label in self.manifest_custom_specs]
        )
        self._configure_stock_table(self.table_manifest)
        header = self.table_manifest.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # Keep the final ATS custom column manually resizable; stretchLastSection
        # overrides the saved interactive width and prevents dragging its edge.
        header.setStretchLastSection(False)
        for col, width in {0: 78, 1: 110, 2: 78, 3: 145, 4: 78, 5: 90, 6: 150, 7: 130, 8: 270, 9: 150, 10: 90}.items():
            self.table_manifest.setColumnWidth(col, width)
        header_widths = {0: 78, 1: 110, 2: 78, 3: 145, 4: 78, 5: 90, 6: 150, 7: 130, 8: 270, 9: 150, 10: 90}
        header_widths.update({col: 105 for col in range(len(self._manifest_base_headers), self.table_manifest.columnCount())})
        setup_header_persistence(
            self.table_manifest,
            "next_day_watch_manifest_header_v2",
            default_widths=header_widths,
            storage_path=os.path.join(get_app_root(), "config", "next_day_watch_columns.json"),
        )
        self.table_manifest.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_manifest.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table_manifest.setAlternatingRowColors(True)
        header.setSortIndicator(4, Qt.SortOrder.DescendingOrder)
        self.table_manifest.setSortingEnabled(True)
        self.table_manifest.itemSelectionChanged.connect(self._on_manifest_row_selected)
        self.table_manifest.itemDoubleClicked.connect(self._on_candidate_double_clicked)
        self.table_manifest.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table_manifest.customContextMenuRequested.connect(self._on_manifest_context_menu)
        splitter.addWidget(self.table_manifest)

        bottom_widget = QWidget()
        bottom_layout = QVBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(0, 4, 0, 0)
        self.lbl_feature_detail_title = QLabel("🔍 选中标的选入特征钻取明细 (单击表格行更新):")
        self.lbl_feature_detail_title.setStyleSheet("font-weight: bold; color: #58a6ff;")
        bottom_layout.addWidget(self.lbl_feature_detail_title)

        self.text_feature_detail = QPlainTextEdit()
        self.text_feature_detail.setReadOnly(True)
        self.text_feature_detail.setPlaceholderText("选择候选后查看特征与入池依据；此区域会随窗口高度自动伸缩。")
        bottom_layout.addWidget(self.text_feature_detail)
        splitter.addWidget(bottom_widget)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        self.tab_widget.addTab(tab, "📋 盘前候选清单 (Premarket)")

    # =========================================================================
    # Tab 2: 盘中实时后验与确认 (Intraday Verification)
    # =========================================================================
    def _build_eval_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        top_bar = QHBoxLayout()
        self.lbl_eval_status = QLabel("⚡ 盘中后验引擎: 正在监听 TDX 实时数据流...")
        self.lbl_eval_status.setStyleSheet("color: #38bdf8; font-weight: bold;")
        top_bar.addWidget(self.lbl_eval_status)
        top_bar.addStretch()

        self.chk_auto_refresh = QCheckBox("自动刷新 (3秒)")
        self.chk_auto_refresh.setChecked(True)
        self.chk_auto_refresh.toggled.connect(self._on_toggle_auto_refresh)
        top_bar.addWidget(self.chk_auto_refresh)

        btn_manual_refresh = QPushButton("立即刷新")
        btn_manual_refresh.clicked.connect(self.reload_all_data)
        top_bar.addWidget(btn_manual_refresh)

        layout.addLayout(top_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("next_day_watch_eval_splitter")
        self.eval_splitter = splitter
        layout.addWidget(splitter)

        left_box = QGroupBox("🔔 盘中确认与阶段跃迁事件流 (Events Stream)")
        left_layout = QVBoxLayout(left_box)
        left_layout.setContentsMargins(6, 12, 6, 6)

        self.table_events = QTableWidget()
        self.table_events.setColumnCount(7)
        self.table_events.setHorizontalHeaderLabels([
            "触发时间", "代码", "名称", "事件类型", "现价", "涨跌幅%", "交付状态"
        ])
        self.table_events.horizontalHeader().setStretchLastSection(True)
        self._configure_stock_table(self.table_events)
        self.table_events.setSortingEnabled(True)
        self.table_events.sortItems(0, Qt.SortOrder.DescendingOrder)
        self.table_events.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_events.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table_events.itemSelectionChanged.connect(self._on_event_row_selected)
        self.table_events.itemDoubleClicked.connect(self._on_event_double_clicked)
        self.table_events.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table_events.customContextMenuRequested.connect(lambda pos: self._show_stock_context_menu(self.table_events, pos))
        left_layout.addWidget(self.table_events)

        self.lbl_event_proof = QLabel("两帧证据链: 请在上方选择确认事件")
        self.lbl_event_proof.setStyleSheet("""
            background-color: #1a1e24;
            color: #7ee787;
            padding: 8px;
            border-radius: 4px;
            border: 1px solid #30363d;
            font-size: 9pt;
        """)
        self.lbl_event_proof.setWordWrap(True)
        left_layout.addWidget(self.lbl_event_proof)
        splitter.addWidget(left_box)

        right_box = QGroupBox("⏱️ 关键信号点与确认证据 (Checkpoints)")
        right_layout = QVBoxLayout(right_box)
        right_layout.setContentsMargins(6, 12, 6, 6)

        self.table_checkpoints = QTableWidget()
        self.table_checkpoints.setColumnCount(7)
        self.table_checkpoints.setHorizontalHeaderLabels([
            "信号时间", "信号点", "最高价", "现价", "真实VWAP", "成交量", "突破证据"
        ])
        self._configure_stock_table(self.table_checkpoints)
        self.table_checkpoints.setSortingEnabled(True)
        self.table_checkpoints.sortItems(0, Qt.SortOrder.DescendingOrder)
        self.table_checkpoints.horizontalHeader().setStretchLastSection(True)
        right_layout.addWidget(self.table_checkpoints)
        splitter.addWidget(right_box)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        self.tab_widget.addTab(tab, "⚡ 盘中实时后验 (Intraday)")

    # =========================================================================
    # Tab 3: 跨日顺延跟踪看板 (Multi-day Followup & Stats)
    # =========================================================================
    def _build_stats_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setObjectName("next_day_watch_stats_splitter")
        self.stats_splitter = splitter
        layout.addWidget(splitter)

        top_box = QGroupBox("📊 历史各交易日策略版本表现矩阵 (Strategy Performance Matrix)")
        top_layout = QVBoxLayout(top_box)
        top_layout.setContentsMargins(6, 12, 6, 6)

        self.table_stats = QTableWidget()
        self.table_stats.setColumnCount(9)
        self.table_stats.setHorizontalHeaderLabels([
            "目标交易日", "策略ID", "版本", "候选数", "即日确认 (EARLY_VALID)",
            "顺延命中 (DELAYED)", "未命中 (DAY_MISS)", "彻底失效 (MISSED)", "即日确认率"
        ])
        self._configure_stock_table(self.table_stats)
        self.table_stats.horizontalHeader().setStretchLastSection(True)
        self.table_stats.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        top_layout.addWidget(self.table_stats)
        splitter.addWidget(top_box)

        bottom_box = QGroupBox("🚀 顺延走强标的兑现明细 (Delayed Winners - T+1~T+3突破样本)")
        bottom_layout = QVBoxLayout(bottom_box)
        bottom_layout.setContentsMargins(6, 12, 6, 6)

        self.table_delayed_winners = QTableWidget()
        self.table_delayed_winners.setColumnCount(6)
        self.table_delayed_winners.setHorizontalHeaderLabels([
            "代码", "名称", "初选目标日", "顺延兑现日", "初选高点", "最新状态"
        ])
        self.table_delayed_winners.horizontalHeader().setStretchLastSection(True)
        self._configure_stock_table(self.table_delayed_winners)
        self.table_delayed_winners.itemSelectionChanged.connect(lambda: self._link_current_stock(self.table_delayed_winners, 0, 1))
        self.table_delayed_winners.itemDoubleClicked.connect(self._on_delayed_double_clicked)
        self.table_delayed_winners.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table_delayed_winners.customContextMenuRequested.connect(lambda pos: self._show_stock_context_menu(self.table_delayed_winners, pos))
        bottom_layout.addWidget(self.table_delayed_winners)
        splitter.addWidget(bottom_box)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)

        self.tab_widget.addTab(tab, "📊 跨日成效看板 (Followup & Stats)")

    # =========================================================================
    # Tab 4: 策略与规则 JSON 配置管理 (Strategy & JSON Config Manager)
    # =========================================================================
    def _build_config_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter)

        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_widget = QWidget()
        form_layout = QVBoxLayout(form_widget)
        form_layout.setContentsMargins(6, 6, 6, 6)
        form_layout.setSpacing(10)

        group_global = QGroupBox("🌐 全局运行控制 (Global Control)")
        gl_layout = QVBoxLayout(group_global)

        self.chk_global_enabled = QCheckBox("启用次日候选池引擎 (enabled)")
        self.chk_global_enabled.setStyleSheet("font-weight: bold; color: #7ee787;")
        gl_layout.addWidget(self.chk_global_enabled)

        lbl_notice = QLabel("💡 提示: 规则在每日 08:30 盘前自动冻结，修改将在下一交易日 08:30 盘前生效。")
        lbl_notice.setStyleSheet("color: #8b949e; font-size: 9pt;")
        gl_layout.addWidget(lbl_notice)

        h_vwap = QHBoxLayout()
        h_vwap.addWidget(QLabel("VWAP 字段名称:"))
        self.combo_vwap_field = QComboBox()
        self.combo_vwap_field.addItems(["vwap", "price", "None"])
        h_vwap.addWidget(self.combo_vwap_field)
        h_vwap.addStretch()
        gl_layout.addLayout(h_vwap)

        form_layout.addWidget(group_global)

        group_strat_sel = QGroupBox("🎯 策略选择与版本控制")
        strat_sel_layout = QHBoxLayout(group_strat_sel)

        strat_sel_layout.addWidget(QLabel("当前编辑策略:"))
        self.combo_strat_edit = QComboBox()
        self.combo_strat_edit.setMinimumWidth(180)
        self.combo_strat_edit.currentIndexChanged.connect(self._on_strat_edit_selection_changed)
        strat_sel_layout.addWidget(self.combo_strat_edit)

        self.btn_clone_version = QPushButton("➕ 克隆为新版本 (Auto v+1)")
        self.btn_clone_version.setToolTip("复制当前策略参数并自动增加版本号，历史版本考核保持不可篡改")
        self.btn_clone_version.setStyleSheet("background-color: #238636; color: #ffffff; font-weight: bold;")
        self.btn_clone_version.clicked.connect(self._on_clone_strategy_clicked)
        strat_sel_layout.addWidget(self.btn_clone_version)

        strat_sel_layout.addStretch()
        form_layout.addWidget(group_strat_sel)

        group_thresh = QGroupBox("⚙️ 通道与成交量门槛参数 (Thresholds)")
        thresh_layout = QVBoxLayout(group_thresh)

        h_t1 = QHBoxLayout()
        h_t1.addWidget(QLabel("通道斜率下限 (slope_min):"))
        self.spin_slope_min = QDoubleSpinBox()
        self.spin_slope_min.setRange(0.0, 90.0)
        self.spin_slope_min.setSingleStep(0.1)
        h_t1.addWidget(self.spin_slope_min)

        h_t1.addWidget(QLabel("通道位置区间 (ch_pos):"))
        self.spin_ch_pos_min = QDoubleSpinBox()
        self.spin_ch_pos_min.setRange(0.0, 100.0)
        h_t1.addWidget(self.spin_ch_pos_min)
        h_t1.addWidget(QLabel("至"))
        self.spin_ch_pos_max = QDoubleSpinBox()
        self.spin_ch_pos_max.setRange(0.0, 100.0)
        h_t1.addWidget(self.spin_ch_pos_max)
        thresh_layout.addLayout(h_t1)

        h_t2 = QHBoxLayout()
        h_t2.addWidget(QLabel("下轨支撑容差 (support_tol):"))
        self.spin_support_tol = QDoubleSpinBox()
        self.spin_support_tol.setRange(0.0, 0.5)
        self.spin_support_tol.setSingleStep(0.005)
        self.spin_support_tol.setDecimals(3)
        h_t2.addWidget(self.spin_support_tol)

        h_t2.addWidget(QLabel("TD 卖点上限 (td_sell_max):"))
        self.spin_td_sell_max = QSpinBox()
        self.spin_td_sell_max.setRange(0, 13)
        h_t2.addWidget(self.spin_td_sell_max)
        thresh_layout.addLayout(h_t2)

        h_t3 = QHBoxLayout()
        h_t3.addWidget(QLabel("温和放量比例 (vol_ratio):"))
        self.spin_vol_ratio_min = QDoubleSpinBox()
        self.spin_vol_ratio_min.setRange(0.1, 10.0)
        self.spin_vol_ratio_min.setSingleStep(0.1)
        h_t3.addWidget(self.spin_vol_ratio_min)
        h_t3.addWidget(QLabel("至"))
        self.spin_vol_ratio_max = QDoubleSpinBox()
        self.spin_vol_ratio_max.setRange(0.1, 20.0)
        self.spin_vol_ratio_max.setSingleStep(0.1)
        h_t3.addWidget(self.spin_vol_ratio_max)
        thresh_layout.addLayout(h_t3)

        form_layout.addWidget(group_thresh)

        group_followup = QGroupBox("🔍 后验观察期与确认证据 (Followup)")
        fl_layout = QVBoxLayout(group_followup)

        h_fl = QHBoxLayout()
        h_fl.addWidget(QLabel("观察交易日天数:"))
        self.spin_trading_days = QSpinBox()
        self.spin_trading_days.setRange(1, 10)
        h_fl.addWidget(self.spin_trading_days)
        h_fl.addStretch()
        fl_layout.addLayout(h_fl)

        fl_layout.addWidget(QLabel("两帧确认允许证据 (proof_any):"))
        self.chk_proof_high = QCheckBox("突破昨日最高价站稳 (daily_high_break)")
        self.chk_proof_vwap = QCheckBox("真实成交均价持续上移 (verified_vwap_rise)")
        fl_layout.addWidget(self.chk_proof_high)
        fl_layout.addWidget(self.chk_proof_vwap)

        form_layout.addWidget(group_followup)

        group_req = QGroupBox("🛡️ 必需特征字段准入门禁 (Required Fields - 缺失则拦截入池)")
        req_layout = QVBoxLayout(group_req)
        self.list_req_fields = QListWidget()
        self.list_req_fields.setMaximumHeight(160)
        for feat in NextDayWatchConfigManager.get_supported_features():
            item = QListWidgetItem(feat, self.list_req_fields)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
        req_layout.addWidget(self.list_req_fields)
        form_layout.addWidget(group_req)

        form_layout.addStretch()
        form_scroll.setWidget(form_widget)
        splitter.addWidget(form_scroll)

        code_box = QGroupBox("📝 JSON 源码双向联动编辑器 (Config Source View)")
        code_layout = QVBoxLayout(code_box)
        code_layout.setContentsMargins(6, 12, 6, 6)

        self.edit_json_code = QPlainTextEdit()
        code_layout.addWidget(self.edit_json_code)

        btn_bar = QHBoxLayout()
        self.btn_sync_from_form = QPushButton("◀ 从表单同步到 JSON")
        self.btn_sync_from_form.clicked.connect(self._sync_form_to_json)
        btn_bar.addWidget(self.btn_sync_from_form)

        self.btn_sync_to_form = QPushButton("▶ 从 JSON 解析到表单")
        self.btn_sync_to_form.clicked.connect(self._sync_json_to_form)
        btn_bar.addWidget(self.btn_sync_to_form)

        self.btn_validate_cfg = QPushButton("🔍 校验配置合法性")
        self.btn_validate_cfg.clicked.connect(self._validate_current_json)
        btn_bar.addWidget(self.btn_validate_cfg)

        self.btn_save_cfg = QPushButton("💾 保存配置到磁盘 (原子落盘)")
        self.btn_save_cfg.setStyleSheet("background-color: #1f6feb; color: #ffffff; font-weight: bold; padding: 6px 16px;")
        self.btn_save_cfg.clicked.connect(self._save_config_action)
        btn_bar.addWidget(self.btn_save_cfg)

        code_layout.addLayout(btn_bar)
        splitter.addWidget(code_box)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 3)

        self.tab_widget.addTab(tab, "🛠️ 策略与规则配置 (Config Manager)")

    # =========================================================================
    # 数据加载与手动补算
    # =========================================================================
    def reload_all_data(self):
        """Trigger asynchronous data load without blocking UI."""
        self.status_message_changed.emit("正在后台读取候选池与后验文件...")
        target = self.combo_manifest_date.currentText().strip() or None
        self._request_data_load(target, eval_only=False)

    def _request_data_load(self, target_date: Optional[str], eval_only: bool):
        request = (target_date, bool(eval_only))
        # finished may be queued even when isRunning() is already false.
        if self.active_worker is not None:
            if eval_only:
                pending = self._pending_load_request
                if pending is not None and pending[0] == target_date and not pending[1]:
                    return  # A timer refresh must not downgrade a requested full load.
                active = self._active_load_request
                if pending is None and not active[1] and active[0] in (None, target_date):
                    return
            if request == self._active_load_request:
                self._pending_load_request = None
            elif request != self._pending_load_request:
                self._pending_load_request = request
            return
        self._start_data_load(request)

    def _start_data_load(self, request):
        target_date, eval_only = request
        main = self._main_window()
        service = getattr(main, '_next_day_watch_process', None)
        manifest = getattr(main, '_next_day_watch_manifest', None)
        from ats.bounded_evaluation_store import evaluation_store
        day = target_date or time.strftime('%Y-%m-%d')
        local = evaluation_store.peek(os.path.join(get_app_root(), 'datacsv',
                                       f'next_day_anomaly_watch_{day}.json'))
        if local and str(local.get('generated_at', '')) >= str((manifest or {}).get('generated_at', '')):
            manifest = local
        worker = NextDayWatchDataLoaderWorker(target_date, eval_only=eval_only,
            service=service, manifest=manifest, sector_snapshot=getattr(main, 'current_sector_snapshot', None),
            market_frame=getattr(main, 'current_df', None))
        if not eval_only:
            self._last_manifest_refresh = time.monotonic()
        self.active_worker = worker
        self._active_load_request = request
        self._load_failed = False
        worker.loaded.connect(lambda result, current=worker: self._on_loader_result(result, current))
        worker.finished.connect(lambda current=worker: self._on_loader_finished(current))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_loader_result(self, result: Dict[str, Any], worker=None):
        from PyQt6 import sip
        if sip.isdeleted(self):
            return
        if worker is not None and worker is not self.active_worker:
            return
        if self._pending_load_request is not None:
            return  # A newer requested date supersedes both data and date-list changes.
        if not isinstance(result, dict):
            return
        if result.get("error"):
            self._load_failed = True
            logger.warning("[NextDayWatchWidget] Data load failed: %s", result["error"])
            self.status_message_changed.emit("候选池读取失败，保留上一份数据显示")
            return

        target_date = str(result.get("target_date") or "")
        if result.get("eval_only"):
            if target_date == self.combo_manifest_date.currentText().strip():
                self._on_eval_loaded(result.get("eval") or {})
            return

        self._on_dates_scanned(result.get("dates") or [])
        if target_date != self.combo_manifest_date.currentText().strip():
            return
        self._on_manifest_loaded(result.get("manifest") or {})
        self._manifest_sector_source = getattr(worker, 'sector_snapshot', None)
        self._on_eval_loaded(result.get("eval") or {})
        self._on_stats_loaded(result.get("stats") or [], result.get('delayed_winners') or [])

    def _on_loader_finished(self, worker):
        from PyQt6 import sip
        if sip.isdeleted(self):
            return
        if worker is not self.active_worker:
            return
        self.active_worker = None
        self._active_load_request = None
        pending = self._pending_load_request
        self._pending_load_request = None
        if pending is not None:
            self._start_data_load(pending)
        elif not getattr(self, '_load_failed', False):
            self.status_message_changed.emit(f"就绪 | 数据已更新: {time.strftime('%H:%M:%S')}")

    def _on_dates_scanned(self, dates: List[str]):
        self.available_dates = dates
        current = self.combo_manifest_date.currentText()
        self.combo_manifest_date.blockSignals(True)
        self.combo_manifest_date.clear()
        if dates:
            self.combo_manifest_date.addItems(dates)
            if current in dates:
                self.combo_manifest_date.setCurrentText(current)
            else:
                self.combo_manifest_date.setCurrentIndex(0)
        else:
            self.combo_manifest_date.addItem(time.strftime("%Y-%m-%d"))
        self.combo_manifest_date.blockSignals(False)

    def _on_manifest_date_changed(self, text: str):
        if text:
            self.reload_all_data()

    def _on_manifest_loaded(self, manifest: Dict[str, Any]):
        self.manifest_data = manifest
        asof = manifest.get("source_asof_trade_date", "--")
        target = manifest.get("target_trade_date", "--")
        candidates = manifest.get("candidates", [])
        total = len(candidates)
        univ = manifest.get("universe_count", "--")
        invalids = manifest.get("invalid_count", {})
        valid_codes = manifest.get("valid_code_count", "--")
        prefilter_rejected = manifest.get("prefilter_rejected", {})
        tier_rejected = manifest.get("tier_rejected", {})

        tier_counts = {}
        for c in candidates:
            t = c.get("tier", "Other")
            tier_counts[t] = tier_counts.get(t, 0) + 1
        tier_str = " | ".join(f"Tier {k}: {v}只" for k, v in sorted(tier_counts.items())) or "0只"

        invalid_str = ", ".join(f"{k}: {v}只" for k, v in invalids.items()) or "0"
        prefilter_str = ", ".join(f"{k}: {v}只" for k, v in prefilter_rejected.items()) or "0"
        tier_str_rejected = ", ".join(f"{k}: {v}只" for k, v in tier_rejected.items()) or "0"
        if not candidates and not manifest:
            summary_text = (
                "⚠️ 当前尚未生成候选池清单 (日常由 TK 在 08:30-09:15 自动冻结)。"
                "请点击右上角【⚡ 补算生成今日候选清单】立即基于全市场宽表生成！"
            )
            self.lbl_manifest_summary.setStyleSheet("""
                background-color: #3b2d12;
                border-left: 4px solid #f59e0b;
                padding: 6px 12px;
                border-radius: 4px;
                font-weight: bold;
                color: #fbbf24;
            """)
        else:
            summary_text = (
                f"📅 基准交易日(T): {asof}  ➔  目标交易日(T+1): {target}  |  "
                f"候选总数: {total}只 ({tier_str})  |  有效代码: {valid_codes}/{univ}  |  "
                f"特征缺失: {invalid_str}  |  策略预筛未通过: {prefilter_str}  |  分层条件未通过: {tier_str_rejected}"
            )
            self.lbl_manifest_summary.setStyleSheet("""
                background-color: #1f242c;
                border-left: 4px solid #58a6ff;
                padding: 6px 12px;
                border-radius: 4px;
                font-weight: 500;
                color: #d1d5db;
            """)
        self.lbl_manifest_summary.setText(summary_text)
        self._render_manifest_table()

    def _render_manifest_table(self):
        selected_item = self.table_manifest.item(self.table_manifest.currentRow(), 0)
        selected_id = selected_item.data(Qt.ItemDataRole.UserRole) if selected_item else None
        selected_col = max(0, self.table_manifest.currentColumn())
        blocked = self.table_manifest.blockSignals(True)
        self.table_manifest.setUpdatesEnabled(False)
        header = self.table_manifest.horizontalHeader()
        sort_column = header.sortIndicatorSection()
        sort_order = header.sortIndicatorOrder()
        sorting_enabled = self.table_manifest.isSortingEnabled()
        self.table_manifest.setSortingEnabled(False)
        custom_specs = _ats_custom_column_specs()
        if custom_specs != self.manifest_custom_specs:
            self.manifest_custom_specs = custom_specs
            headers = self._manifest_base_headers + [label for _, label in custom_specs]
            self.table_manifest.setColumnCount(len(headers))
            self.table_manifest.setHorizontalHeaderLabels(headers)
            header = self.table_manifest.horizontalHeader()
            for col in range(len(self._manifest_base_headers), len(headers)):
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                self.table_manifest.setColumnWidth(col, 105)
            # Reapply the saved layout after ATS custom columns have settled.
            if hasattr(self.table_manifest, "restore_header_state"):
                self.table_manifest.restore_header_state()

        candidates = self.manifest_data.get("candidates", [])
        tier_filter = self.combo_tier_filter.currentText()
        strat_filter = self.combo_strat_filter.currentText()
        search_kw = self.edit_manifest_search.text().strip().lower()

        filtered = []
        for c in candidates:
            if "Tier A" in tier_filter and c.get("tier") != "A":
                continue
            if "Tier B" in tier_filter and c.get("tier") != "B":
                continue
            if "Tier C" in tier_filter and c.get("tier") != "C":
                continue
            if strat_filter != "全部策略" and c.get("strategy_id") != strat_filter:
                continue

            code = str(c.get("code", ""))
            name = str(c.get("name", ""))
            cat = str(c.get("category", ""))
            if search_kw and (search_kw not in code.lower() and search_kw not in name.lower() and search_kw not in cat.lower()):
                continue

            filtered.append(c)

        self.table_manifest.setRowCount(len(filtered))
        for row, c in enumerate(filtered):
            code = str(c.get("code", "")).zfill(6)
            name = str(c.get("name", code))
            tier = str(c.get("tier", ""))
            phase = str(c.get("phase", ""))
            cat = str(c.get("category", ""))
            strat_ver = f"{c.get('strategy_id', '')} v{c.get('version', '')}"
            feats = c.get("feature_values", {})
            score = (_trend_score(feats) if c.get("score_model_version") != 1
                     else float(c.get("score", 0.0)))
            trend_rating = c.get("trend_rating") if c.get("score_model_version") == 1 else _trend_rating(score)
            feat_summary = f"前高:{feats.get('lasth1d', '--')} 斜率:{feats.get('ch_slope_deg', '--')}° 位置:{feats.get('ch_pos', '--')}%"
            sector_matches = c.get("sector_evidence", {}).get("matches", [])
            resonance = sector_matches[0] if sector_matches else {}
            sec_summary = resonance.get('name') or c.get('sector_evidence', {}).get('reason') or '板块快照未到达'
            if resonance:
                strength = resonance.get("score", resonance.get("momentum_score", "--"))
                sec_summary += f" (强度:{strength})"
            status = str(c.get("status", "WATCHING"))

            item_code = QTableWidgetItem(code)
            item_code.setData(Qt.ItemDataRole.UserRole, (code, str(c.get('strategy_id', ''))))
            item_code.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_name = QTableWidgetItem(name)
            item_name.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_tier = QTableWidgetItem(f"{tier}层")
            item_tier.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_tier.setToolTip(f"Tier {tier}")
            if tier == "A":
                item_tier.setForeground(QColor("#7ee787"))
            elif tier == "B":
                item_tier.setForeground(QColor("#ffa657"))
            elif tier == "C":
                item_tier.setForeground(QColor("#79c0ff"))

            item_phase = QTableWidgetItem(_PHASE_DISPLAY.get(phase, phase))
            item_phase.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_phase.setToolTip(phase)
            item_score = NumericTableWidgetItem(f"{score:.1f}")
            item_score.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_score.setToolTip("根据通道斜率、高低点结构、量能、通道位置、支撑偏离与TD卖点计算")
            item_rating = QTableWidgetItem(str(trend_rating))
            item_rating.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_rating.setToolTip(f"走势评分 {score:.1f}/100")

            item_cat = QTableWidgetItem(cat)
            item_strat = QTableWidgetItem(strat_ver)
            item_strat.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_feats = QTableWidgetItem(feat_summary)
            item_sec = QTableWidgetItem(sec_summary)
            item_sec.setToolTip(
                f"板块快照时间: {c.get('sector_evidence', {}).get('snapshot_at') or '未知'}"
                if sector_matches else str(c.get("sector_evidence", {}).get("reason") or "无有效共振")
            )
            item_status = QTableWidgetItem(_STATUS_DISPLAY.get(status, status))
            item_status.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_status.setToolTip(status)

            self.table_manifest.setItem(row, 0, item_code)
            self.table_manifest.setItem(row, 1, item_name)
            self.table_manifest.setItem(row, 2, item_tier)
            self.table_manifest.setItem(row, 3, item_phase)
            self.table_manifest.setItem(row, 4, item_score)
            self.table_manifest.setItem(row, 5, item_rating)
            self.table_manifest.setItem(row, 6, item_cat)
            self.table_manifest.setItem(row, 7, item_strat)
            self.table_manifest.setItem(row, 8, item_feats)
            self.table_manifest.setItem(row, 9, item_sec)
            self.table_manifest.setItem(row, 10, item_status)
            for offset, (field, _label) in enumerate(self.manifest_custom_specs, start=len(self._manifest_base_headers)):
                value = feats.get(field)
                text = (f"{value:g}" if isinstance(value, (int, float)) and not isinstance(value, bool)
                        else str(value) if value is not None else "--")
                item = NumericTableWidgetItem(text)
                item.setToolTip(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table_manifest.setItem(row, offset, item)

        self.table_manifest.setSortingEnabled(sorting_enabled)
        if sorting_enabled and sort_column >= 0:
            self.table_manifest.sortItems(sort_column, sort_order)
        elif sorting_enabled and self.table_manifest.rowCount():
            self.table_manifest.sortItems(4, Qt.SortOrder.DescendingOrder)
        selected_row = next((row for row in range(self.table_manifest.rowCount())
            if selected_id and self.table_manifest.item(row, 0).data(Qt.ItemDataRole.UserRole) == selected_id), None)
        if selected_row is not None:
            self.table_manifest.setCurrentCell(selected_row, selected_col)
        else:
            self.table_manifest.setCurrentCell(-1, -1)
            self.table_manifest.clearSelection()
            self.text_feature_detail.clear()
        self.table_manifest.blockSignals(blocked)
        self.table_manifest.setUpdatesEnabled(True)
        if selected_row is not None:
            self._on_manifest_row_selected(link=False)

    def _configure_stock_table(self, table: QTableWidget):
        """Keep stock-bearing tables consistent with the ATS watchlist tables."""
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setFixedWidth(0)
        table.setCornerButtonEnabled(False)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(True)
        table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    def _main_window(self):
        node = self.parentWidget()
        while node is not None:
            if hasattr(node, "link_stock") and hasattr(node, "top_tabs"):
                return node
            node = node.parentWidget() if hasattr(node, "parentWidget") else None
        return None

    def _link_current_stock(self, table: QTableWidget, code_col: int, name_col: int):
        row = table.currentRow()
        if row < 0:
            return
        code_item, name_item = table.item(row, code_col), table.item(row, name_col)
        if not code_item:
            return
        code = "".join(ch for ch in code_item.text() if ch.isdigit()).zfill(6)
        if code == "000000":
            return
        name = name_item.text().strip() if name_item else code
        if not code:
            return

        main = self._main_window()
        if main is None:
            # TK launches this companion in a separate process, so route directly through
            # the shared physical-terminal service and keep the visualizer IPC in sync.
            try:
                from linkage_service import get_link_manager
                get_link_manager().push(code, flags={"tdx": True, "ths": True, "dfcf": False}, auto=False)
            except Exception as exc:
                logger.warning("[NextDayWatchWidget] Terminal linkage failed for %s: %s", code, exc)
            send_to_linkage(code, name, self)
            return

        main.link_stock(code, name)
        # Mirror selection in the ATS focus tabs without changing the active tab.
        for attr in ("capital_dragon_panel", "favorite_panel", "swing_table", "new_stock_panel"):
            panel = getattr(main, attr, None)
            target = getattr(panel, "table", None)
            if target is None or not hasattr(target, "rowCount"):
                continue
            for target_row in range(target.rowCount()):
                item = target.item(target_row, 0)
                if item and "".join(ch for ch in item.text() if ch.isdigit()).zfill(6) == code:
                    target.setCurrentCell(target_row, 0)
                    target.scrollToItem(item)
                    break

    def _show_stock_context_menu(self, table: QTableWidget, pos):
        item = table.itemAt(pos)
        if not item:
            return
        row = item.row()
        table.setCurrentCell(row, item.column())
        if table is self.table_manifest and item.column() == 6:
            code_item = table.item(row, 0)
            code = code_item.text().strip() if code_item else ""
            candidate = next(
                (c for c in self.manifest_data.get("candidates", [])
                 if str(c.get("code", "")).zfill(6) == code),
                None,
            )
            sectors = self._candidate_sector_names(candidate, "category")
            if sectors:
                menu = QMenu(self)
                actions = [(menu.addAction(f"🔍 查看 {sector} 板块详情"), sector) for sector in sectors]
                chosen = menu.exec(table.viewport().mapToGlobal(pos))
                for action, sector in actions:
                    if chosen == action:
                        self._open_sector_detail(sector)
                        break
            return
        code_col, name_col = (1, 2) if table is self.table_events else (0, 1)
        code_item, name_item = table.item(row, code_col), table.item(row, name_col)
        if not code_item:
            return
        code = "".join(ch for ch in code_item.text() if ch.isdigit()).zfill(6)
        if code == "000000":
            return
        name = name_item.text().strip() if name_item else code
        menu = QMenu(self)
        act_copy = menu.addAction(f"📋 复制代码 {code}")
        act_sbc = menu.addAction(f"📈 打开 {name} ({code}) SBC 分时图")
        act_detail = menu.addAction("🔍 打开个股详情")
        act_link = menu.addAction("📡 联动重点关注/资金主线及外部终端")
        act_pipe = menu.addAction("⚡ 发送到异动联动")
        menu.addSeparator()
        try:
            from global_favorites import GlobalFavoriteManager
            is_favorite = code in GlobalFavoriteManager().get_favorite_stocks()
        except Exception:
            is_favorite = False
        act_favorite = menu.addAction(("❌ 取消重点关注 " if is_favorite else "⭐ 设为重点关注 ") + code)
        action = menu.exec(table.viewport().mapToGlobal(pos))
        if action == act_copy:
            QApplication.clipboard().setText(code)
        elif action == act_sbc:
            self._open_sbc_for_code(code, name)
        elif action == act_detail:
            main = self._main_window()
            if main is not None:
                main.on_stock_clicked(code, name, {})
            else:
                self._open_sbc_for_code(code, name)
        elif action == act_link:
            self._link_current_stock(table, code_col, name_col)
        elif action == act_pipe:
            send_to_linkage(code, name, self)
        elif action == act_favorite:
            try:
                from ats.ui.favorite_actions import submit_favorite_action
                submit_favorite_action(
                    self, "toggle_favorite_stock_result", code,
                    on_complete=lambda owner, result, error: owner.status_message_changed.emit(
                        f"已更新重点关注: {name} ({code})"
                    ) if error is None else None,
                )
            except Exception as exc:
                logger.warning("[NextDayWatchWidget] Favorite update failed: %s", exc)

    def _on_manifest_row_selected(self, link=True):
        row = self.table_manifest.currentRow()
        if row < 0:
            return
        code_item = self.table_manifest.item(row, 0)
        if not code_item:
            return
        code = code_item.text().strip()
        identity = code_item.data(Qt.ItemDataRole.UserRole)
        candidate = next((c for c in self.manifest_data.get("candidates", [])
            if str(c.get("code")).zfill(6) == code
            and (not identity or str(c.get('strategy_id', '')) == identity[1])), None)
        if not candidate:
            return

        if link:
            self._link_current_stock(self.table_manifest, 0, 1)

        feats = candidate.get("feature_values", {})
        detail_lines = [
            f"【标的信息】: {code} {candidate.get('name')} | 分层: {candidate.get('tier')}层 | 阶段: {_PHASE_DISPLAY.get(candidate.get('phase'), candidate.get('phase'))} | 综合得分: {candidate.get('score')}",
            f"【所属板块】: {candidate.get('category')} | 策略: {candidate.get('strategy_id')} v{candidate.get('version')}",
            f"【入池依据】: {', '.join(candidate.get('reason_codes', []))}",
            "【核心特征特征值清单】:",
        ]
        feat_pairs = [f"{k} = {v}" for k, v in sorted(feats.items())]
        for i in range(0, len(feat_pairs), 4):
            detail_lines.append("   " + "   |   ".join(feat_pairs[i:i+4]))

        self.text_feature_detail.setPlainText("\n".join(detail_lines))

    def _on_manifest_context_menu(self, pos):
        self._show_stock_context_menu(self.table_manifest, pos)

    def _on_candidate_double_clicked(self, item: QTableWidgetItem):
        row = item.row()
        if item.column() == 9:
            code_item = self.table_manifest.item(row, 0)
            code = code_item.text().strip() if code_item else ""
            identity = code_item.data(Qt.ItemDataRole.UserRole) if code_item else None
            candidate = next(
                (c for c in self.manifest_data.get("candidates", [])
                 if str(c.get("code", "")).zfill(6) == code
                 and (not identity or str(c.get('strategy_id', '')) == identity[1])),
                None,
            )
            sectors = self._candidate_sector_names(candidate, "sector_evidence")
            if len(sectors) == 1:
                self._open_sector_detail(sectors[0])
            elif sectors:
                menu = QMenu(self)
                actions = [(menu.addAction(f"🔍 查看 {sector} 板块详情"), sector) for sector in sectors]
                item_rect = self.table_manifest.visualItemRect(item)
                chosen = menu.exec(self.table_manifest.viewport().mapToGlobal(item_rect.center()))
                for action, sector in actions:
                    if chosen == action:
                        self._open_sector_detail(sector)
                        break
            return
        code = self.table_manifest.item(row, 0).text().strip()
        name = self.table_manifest.item(row, 1).text().strip()
        self._open_sbc_for_code(code, name)

    @staticmethod
    def _candidate_sector_names(candidate, source: str) -> List[str]:
        if not candidate:
            return []
        if source == "sector_evidence":
            evidence = candidate.get("sector_evidence") or {}
            matches = evidence.get("matches", []) if isinstance(evidence, dict) else []
            raw_names = [match.get("name", "") for match in matches if isinstance(match, dict)]
        else:
            categories = str(candidate.get("category", ""))
            for separator in ("；", "、", "，", ",", "|"):
                categories = categories.replace(separator, ";")
            raw_names = categories.split(";")
        result = []
        for value in raw_names:
            name = str(value).strip()
            if name and name != "--" and name not in result:
                result.append(name)
        return result

    def _open_sector_detail(self, sector_name: str):
        name = str(sector_name or "").strip()
        if not name:
            return
        main = self._main_window()
        if main is not None and hasattr(main, "on_sector_clicked"):
            main.on_sector_clicked(name)
            return
        try:
            from ats.ui.sector_detail_dialog import ATSSectorDetailDialog
            dialog = getattr(self, "_next_day_sector_detail_dialog", None)
            if dialog is not None:
                try:
                    from PyQt6.sip import isdeleted
                    if isdeleted(dialog):
                        dialog = None
                except Exception:
                    pass
            if dialog is not None:
                dialog.sector_name = name
                dialog.member_codes = []
                dialog._orig_member_codes = None
                dialog.update_data(None)
            else:
                dialog = ATSSectorDetailDialog(
                    name,
                    linkage_cb=self._link_sector_stock,
                    double_click_cb=self._open_sbc_for_code,
                    parent=self,
                )
                self._next_day_sector_detail_dialog = dialog
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
        except Exception as exc:
            logger.warning("[NextDayWatchWidget] Open sector detail failed for %s: %s", name, exc)

    def _link_sector_stock(self, code: str, name: str = ""):
        code = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
        if code == "000000":
            return
        stock_name = str(name or code)
        main = self._main_window()
        if main is not None:
            main.link_stock(code, stock_name)
            return
        try:
            from linkage_service import get_link_manager
            get_link_manager().push(code, flags={"tdx": True, "ths": True, "dfcf": False}, auto=False)
        except Exception as exc:
            logger.warning("[NextDayWatchWidget] Sector member linkage failed for %s: %s", code, exc)
        send_to_linkage(code, stock_name, self)

    def _open_sbc_for_code(self, code: str, name: str):
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(parent_win=self.window(), code=code, period_mode="10d")
        except Exception as exc:
            logger.warning("[NextDayWatchWidget] Open SBC dialog failed: %s", exc)

    def _on_manual_freeze_clicked(self):
        """Manually compute and freeze candidate list from current market data."""
        self.status_message_changed.emit("正在从市场宽表补算生成今日候选清单...")
        df = None
        # 1. 尝试从 parent 主窗口获取 current_df
        p = self.parent()
        while p is not None:
            if hasattr(p, "current_df") and p.current_df is not None and not p.current_df.empty:
                df = p.current_df
                break
            p = p.parent() if hasattr(p, "parent") else None

        today = time.strftime("%Y-%m-%d")
        root = get_app_root()
        data_dir = os.path.join(root, "datacsv")
        config_path = get_conf_path("next_day_watch_strategies.json", root)
        main = self._main_window()
        target_date = today
        is_trade_day = True
        try:
            from JohnsonUtil import commonTips as cct
            asof_date = str(cct.get_last_trade_date(today))[:10]
            is_trade_day = bool(cct.get_day_istrade_date(today))
            # On weekends/holidays, freeze for the next exchange session rather
            # than writing a manifest for a calendar date with no trading.
            if not is_trade_day:
                next_trade_date = cct.a_trade_calendar.get_next_trade_date(asof_date)
                if next_trade_date:
                    target_date = str(next_trade_date)[:10]
        except Exception:
            asof_date = today

        sector_snapshot = getattr(main, "current_sector_snapshot", None) if main is not None else None
        heatmap = getattr(main, "heatmap_widget", None) if main is not None else None
        if not sector_snapshot and heatmap is not None:
            sector_snapshot = getattr(heatmap, "_cached_raw_sector_data", None)
        if not is_trade_day and heatmap is not None:
            loaded_path = os.path.basename(str(getattr(heatmap, "_last_session_path", "")))
            loaded_date = loaded_path.removeprefix("bidding_").removesuffix(".json.gz")
            if loaded_date != asof_date.replace("-", ""):
                sector_snapshot = None

        self.btn_manual_freeze.setEnabled(False)
        self.btn_manual_freeze.setText("⏳ 后台补算中…")
        worker = NextDayWatchFreezeWorker(
            df, config_path, data_dir, asof_date, target_date, sector_snapshot
        )
        self.manual_freeze_worker = worker
        worker.completed.connect(lambda result, td=target_date: self._on_manual_freeze_completed(
            result, td, int(result.get("universe_count", 0)) if isinstance(result, dict) else 0))
        worker.failed.connect(self._on_manual_freeze_failed)
        worker.finished.connect(self._on_manual_freeze_worker_finished)
        worker.start()

    def _on_manual_freeze_worker_finished(self):
        self.btn_manual_freeze.setEnabled(True)
        self.btn_manual_freeze.setText("⚡ 补算生成今日候选清单")
        self.manual_freeze_worker = None

    def _on_manual_freeze_failed(self, error: str):
        QMessageBox.critical(self, "生成失败", f"后台补算生成候选池失败：{error}")

    def _on_manual_freeze_completed(self, result: Dict[str, Any], target_date: str, universe_count: int):

        status = result.get("status")
        if status == "no_valid_codes":
            QMessageBox.warning(
                self, "未识别到有效证券代码",
                f"ATS宽表共有 {result.get('universe_count', universe_count)} 行，但没有识别到有效 code 列/索引。\n"
                "请检查宽表证券代码字段名（code/symbol/ts_code/证券代码/股票代码）或索引。"
            )
        elif status == "no_market_data":
            QMessageBox.warning(
                self, "宽表数据未就绪",
                "未能自动获取到当前全市场日线宽表。\n请确保 ATS 已连接行情 IPC 或 TK 已启动刷新，然后再试。"
            )
        elif status in ("ok", "manifest_ready"):
            count = result.get("candidate_count", 0)
            details = (
                f"目标交易日: {result.get('target_trade_date', target_date)}\n"
                f"有效证券代码: {result.get('valid_code_count', 0)} / 宽表 {universe_count} 行\n"
                f"特征缺失: {result.get('invalid_count', {}) or 0}\n"
                f"预筛未通过: {result.get('prefilter_rejected', {}) or 0}\n"
                f"分层未通过: {result.get('tier_rejected', {}) or 0}\n"
                f"板块共振证据: {result.get('sector_evidence_count', 0)} / {result.get('candidate_count', 0)} 只\n"
                f"入选标的: {count} 只。"
            )
            if count:
                QMessageBox.information(self, "候选池补算完成", f"✅ 候选清单已冻结。\n{details}\n清单文件已写入 datacsv 目录。")
            else:
                QMessageBox.warning(self, "补算完成但无入选标的", f"清单已扫描，策略没有筛出候选。\n{details}\n请根据各阶段数量检查收盘数据特征和策略门槛。")
            self.combo_manifest_date.blockSignals(True)
            if self.combo_manifest_date.findText(target_date) < 0:
                self.combo_manifest_date.addItem(target_date)
            self.combo_manifest_date.setCurrentText(target_date)
            self.combo_manifest_date.blockSignals(False)
            self.reload_all_data()
        elif status == "disabled":
            QMessageBox.warning(
                self, "功能未启用",
                "当前次日候选池配置处于停用状态 (enabled: false)。\n请在【🛠️ 策略与规则配置】Tab 勾选启用后保存再试。"
            )
        else:
            QMessageBox.critical(
                self, "生成失败",
                f"生成候选池失败: {result.get('reason', status)}"
            )

    # =========================================================================
    # Tab 2: 盘中实时后验
    # =========================================================================
    def _on_eval_loaded(self, eval_data: Dict[str, Any]):
        previous = self.eval_data
        self.eval_data = eval_data
        candidates_eval = eval_data.get("candidates", {})
        if 'candidates' in previous and previous['candidates'] == candidates_eval:
            return  # Ordinary RAM quotes must not redraw an unchanged signal history.

        events = []
        for key, entry in candidates_eval.items():
            cand = entry.get("candidate", {})
            for ev in entry.get("events", []):
                events.append((ev.get("observed_at", ""), ev, cand, key))
        events.sort(key=lambda x: x[0], reverse=True)

        selected_item = self.table_events.item(self.table_events.currentRow(), 1)
        selected_id = selected_item.data(Qt.ItemDataRole.UserRole) if selected_item else None
        selected_col = max(0, self.table_events.currentColumn())
        sorting = self.table_events.isSortingEnabled()
        blocked = self.table_events.blockSignals(True)
        self.table_events.setUpdatesEnabled(False)
        self.table_events.setSortingEnabled(False)
        self.table_events.setRowCount(len(events))
        confirmed_count = 0
        from next_day_anomaly_watch import _number
        for r, (t_str, ev, cand, key) in enumerate(events):
            ev_type = ev.get("type", "")
            if ev_type == "NEXT_DAY_WATCH_CONFIRM":
                confirmed_count += 1
            code = str(ev.get("code") or cand.get("code", "")).zfill(6)
            name = str(ev.get("name") or cand.get("name", code))
            price_value, pct_value = _number(ev.get('price')), _number(ev.get('pct'))
            price = f'{price_value:.2f}' if price_value is not None and price_value > 0 else '--'
            pct = f'{pct_value:+.2f}%' if pct_value is not None else '--'
            delivered = ('已投递' if ev.get('delivered') else '待投递') if ev_type == 'NEXT_DAY_WATCH_CONFIRM' else '记录事件'
            t_show = t_str.split("T")[-1][:8] if "T" in t_str else t_str

            color = QColor('#c9d1d9')
            if ev_type == "NEXT_DAY_WATCH_CONFIRM":
                color = QColor("#7ee787")
            elif ev_type == "DAY_MISS":
                color = QColor("#ff7b72")
            elif ev_type == "DELAYED":
                color = QColor("#ffa657")

            pct_color = QColor('#8b949e' if pct_value is None or pct_value == 0 else '#ff7b72' if pct_value > 0 else '#7ee787')

            _update_table_cell(self.table_events, r, 0, t_show)
            _update_table_cell(self.table_events, r, 1, code, alignment=Qt.AlignmentFlag.AlignCenter)
            _update_table_cell(self.table_events, r, 2, name, alignment=Qt.AlignmentFlag.AlignCenter)
            _update_table_cell(self.table_events, r, 3, ev_type, alignment=Qt.AlignmentFlag.AlignCenter, foreground=color)
            _update_table_cell(self.table_events, r, 4, price, is_numeric=True)
            _update_table_cell(self.table_events, r, 5, pct, foreground=pct_color, is_numeric=True)
            _update_table_cell(self.table_events, r, 6, delivered, alignment=Qt.AlignmentFlag.AlignCenter)
            self.table_events.item(r, 1).setData(Qt.ItemDataRole.UserRole,
                (key, ev_type, t_str, ev.get('event_id', '')))
            for col in (4, 5):
                self.table_events.item(r, col).setToolTip(ev.get('price_source') or '事件发生时行情')

        self.table_events.setSortingEnabled(sorting)
        selected_row = next((row for row in range(self.table_events.rowCount())
            if selected_id and self.table_events.item(row, 1).data(Qt.ItemDataRole.UserRole) == selected_id), None)
        if selected_row is not None:
            self.table_events.setCurrentCell(selected_row, selected_col)
        else:
            self.table_events.setCurrentCell(-1, -1)
        if selected_row is None:
            self.table_events.clearSelection()
            self.table_checkpoints.setRowCount(0)
            self.lbl_event_proof.setText('两帧证据链: 请在上方选择确认事件')
        self.table_events.blockSignals(blocked)
        self.table_events.setUpdatesEnabled(True)
        if selected_row is not None:
            self._on_event_row_selected(link=False)

        _auto_size_table_once(self.table_events)
        self.lbl_eval_status.setText(
            f"⚡ 盘中后验引擎: 监控中候选标的 {len(candidates_eval)} 只 | 触发确认事件 {confirmed_count} 起 | 更新时间: {time.strftime('%H:%M:%S')}"
        )

    def _on_event_row_selected(self, link=True):
        row = self.table_events.currentRow()
        if row < 0:
            return
        code_item = self.table_events.item(row, 1)
        if not code_item:
            return
        code = code_item.text().strip()
        if link:
            self._link_current_stock(self.table_events, 1, 2)

        identity = code_item.data(Qt.ItemDataRole.UserRole)
        entry = (self.eval_data.get('candidates', {}).get(identity[0]) if identity else
                 next((item for k, item in self.eval_data.get("candidates", {}).items() if k.startswith(code + ":")), None))
        if not entry:
            return

        from next_day_anomaly_watch import _number
        events = entry.get("events", [])
        confirm_ev = next((e for e in reversed(events) if e.get("type") == "NEXT_DAY_WATCH_CONFIRM"), None)
        if confirm_ev:
            evidence = confirm_ev.get("evidence", {})
            first_time = str(evidence.get("first_observed_at") or "--").split("T")[-1][:8]
            confirm_time = str(confirm_ev.get("observed_at") or "--").split("T")[-1][:8]
            proof_desc = []
            if evidence.get("sustained_high"):
                proof_desc.append("突破昨日最高价并站稳")
            if evidence.get("verified_vwap_rise"):
                proof_desc.append("真实均价(VWAP)持续抬升")
            proof_str = " + ".join(proof_desc) or "两帧量价共振"
            pct = _number(confirm_ev.get('pct'))
            pct_text = f'{pct:+.2f}%' if pct is not None else '--'
            price_text = _format_checkpoint_price(confirm_ev.get('price'))
            source = confirm_ev.get('price_source') or '事件发生时行情'

            proof_text = (
                f"✅ 【两帧确认闭环证据】标的: {confirm_ev.get('code')} {confirm_ev.get('name')}\n"
                f"• 首发观测帧: {first_time}  ➔  二次确认帧: {confirm_time} (在有效时效窗内满足)\n"
                f"• 突破核心证据: {proof_str} | 价格: {price_text} (涨幅: {pct_text}；来源: {source}) | 真实VWAP: {_format_checkpoint_price(evidence.get('vwap'))}\n"
                f"• 唯一事件ID: {confirm_ev.get('event_id')} | 交付标记: {'已送达交易账本' if confirm_ev.get('delivered') else '等待投递'}"
            )
            self.lbl_event_proof.setText(proof_text)
        else:
            self.lbl_event_proof.setText("当前标的未触发 NEXT_DAY_WATCH_CONFIRM 确认事件")

        checkpoints = entry.get("checkpoints", [])
        sorting = self.table_checkpoints.isSortingEnabled()
        self.table_checkpoints.setSortingEnabled(False)
        self.table_checkpoints.setUpdatesEnabled(False)
        self.table_checkpoints.setRowCount(len(checkpoints))
        for r, cp in enumerate(reversed(checkpoints)):
            t_raw = str(cp.get("observed_at") or "")
            t_show = t_raw.replace('T', ' ')[:19]
            phase = {'INITIAL': '观察开始', 'FIRST_PROOF': '首个突破', 'PHASE_CHANGED': '阶段跃迁',
                     'CONFIRM_FIRST': '首帧证据', 'CONFIRMED': '两帧确认', 'CLOSE': '收盘结论',
                     'DELAYED': '延后兑现', 'DAY_MISS': '当日未触发', 'MISSED': '到期未兑现'}.get(
                         cp.get('kind'), '历史信号点')
            hp = _format_checkpoint_price(cp.get("high"))
            p = _format_checkpoint_price(cp.get("close"))
            vw = _format_checkpoint_price(cp.get('vwap'))
            volume = _number(cp.get('volume'))
            vol = str(int(volume)) if volume is not None and volume >= 0 else '--'
            proofs = []
            if cp.get("sustained_high"):
                proofs.append("新高")
            if cp.get("verified_vwap_rise"):
                proofs.append("VWAP↑")
            proof_label = " | ".join(proofs) or "平稳"

            _update_table_cell(self.table_checkpoints, r, 0, t_show)
            _update_table_cell(self.table_checkpoints, r, 1, phase)
            _update_table_cell(self.table_checkpoints, r, 2, hp, is_numeric=True)
            _update_table_cell(self.table_checkpoints, r, 3, p, is_numeric=True)
            _update_table_cell(self.table_checkpoints, r, 4, vw, is_numeric=True)
            _update_table_cell(self.table_checkpoints, r, 5, vol, is_numeric=True)
            _update_table_cell(self.table_checkpoints, r, 6, proof_label)

        _auto_size_table_once(self.table_checkpoints)
        self.table_checkpoints.setSortingEnabled(sorting)
        self.table_checkpoints.setUpdatesEnabled(True)

    def _on_event_double_clicked(self, item: QTableWidgetItem):
        row = item.row()
        code = self.table_events.item(row, 1).text().strip()
        name = self.table_events.item(row, 2).text().strip()
        self._open_sbc_for_code(code, name)

    def _on_toggle_auto_refresh(self, checked: bool):
        if checked:
            try:
                from power_mode_bridge import is_deep_low_power as _pmb_is_low
                _ms = 3000 if _is_market_session_active() else (180000 if _pmb_is_low() else 60000)
            except Exception:
                _ms = 3000 if _is_market_session_active() else 60000
            self.auto_refresh_timer.start(_ms)
        else:
            self.auto_refresh_timer.stop()

    def _on_auto_refresh_tick(self):
        market_active = _is_market_session_active()
        low_pwr = False
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            low_pwr = bool(_pmb_is_low())
        except Exception:
            low_pwr = False
        desired_interval = 3000 if market_active else (180000 if low_pwr else 60000)
        if self.auto_refresh_timer.interval() != desired_interval:
            self.auto_refresh_timer.setInterval(desired_interval)
        if not self.isVisible():
            return
        if low_pwr and not market_active:
            return
        if self.tab_widget.currentIndex() == 1:
            cur_date = self.combo_manifest_date.currentText().strip() or time.strftime("%Y-%m-%d")
            self._request_data_load(cur_date, eval_only=True)
        elif self.tab_widget.currentIndex() == 0:
            sectors = getattr(self._main_window(), 'current_sector_snapshot', None)
            if (sectors and sectors is not getattr(self, '_manifest_sector_source', None)
                    and time.monotonic() - getattr(self, '_last_manifest_refresh', 0) >= 30):
                self.reload_all_data()

    # =========================================================================
    # Tab 3: 跨日成效看板
    # =========================================================================
    def _on_stats_loaded(self, stats_list: List[Dict[str, Any]], delayed_winners=None):
        self.stats_data_list = stats_list

        rows = []
        for sfile in stats_list:
            tdate = sfile.get("target_trade_date", "")
            for s in sfile.get("strategies", []):
                rows.append((tdate, s))

        self.table_stats.setRowCount(len(rows))
        for r, (tdate, s) in enumerate(rows):
            strat_id = s.get("strategy_id", "")
            ver = str(s.get("version", ""))
            total = int(s.get("candidate_count", 0))
            valid = int(s.get("early_valid", 0))
            delayed = int(s.get("delayed", 0))
            day_miss = int(s.get("day_miss", 0))
            missed = int(s.get("missed", 0))
            rate = f"{(valid / total * 100):.1f}%" if total > 0 else "0.0%"

            _update_table_cell(self.table_stats, r, 0, tdate)
            _update_table_cell(self.table_stats, r, 1, strat_id)
            _update_table_cell(self.table_stats, r, 2, ver)
            _update_table_cell(self.table_stats, r, 3, str(total), is_numeric=True)
            _update_table_cell(self.table_stats, r, 4, str(valid), is_numeric=True)
            _update_table_cell(self.table_stats, r, 5, str(delayed), is_numeric=True)
            _update_table_cell(self.table_stats, r, 6, str(day_miss), is_numeric=True)
            _update_table_cell(self.table_stats, r, 7, str(missed), is_numeric=True)
            _update_table_cell(self.table_stats, r, 8, rate, foreground=QColor("#7ee787"), is_numeric=True)

        _auto_size_table_once(self.table_stats)

        delayed_winners = delayed_winners or []
        self.table_delayed_winners.setRowCount(len(delayed_winners))
        for r, (cand, initial_date) in enumerate(delayed_winners):
            code = str(cand.get("code", "")).zfill(6)
            name = str(cand.get("name", code))
            h1d = str(cand.get("feature_values", {}).get("lasth1d", "--"))
            status = str(cand.get("status", "DELAYED"))

            _update_table_cell(self.table_delayed_winners, r, 0, code)
            _update_table_cell(self.table_delayed_winners, r, 1, name)
            _update_table_cell(self.table_delayed_winners, r, 2, initial_date)
            _update_table_cell(self.table_delayed_winners, r, 3, "T+1~T+3后续交易日")
            _update_table_cell(self.table_delayed_winners, r, 4, h1d, is_numeric=True)
            _update_table_cell(self.table_delayed_winners, r, 5, status, foreground=QColor("#ffa657"))

        _auto_size_table_once(self.table_delayed_winners)

    def _on_delayed_double_clicked(self, item: QTableWidgetItem):
        row = item.row()
        code = self.table_delayed_winners.item(row, 0).text().strip()
        name = self.table_delayed_winners.item(row, 1).text().strip()
        self._open_sbc_for_code(code, name)

    # =========================================================================
    # Tab 4: 策略配置管理
    # =========================================================================
    def _load_config_data(self):
        ok, cfg, msg = NextDayWatchConfigManager.load_config()
        if not ok and not cfg:
            cfg = NextDayWatchConfigManager.get_default_config()
        self.current_config = cfg
        self._populate_form_from_config(cfg)
        self.edit_json_code.setPlainText(json.dumps(cfg, indent=2, ensure_ascii=False))

    def _populate_form_from_config(self, cfg: Dict[str, Any]):
        self.chk_global_enabled.setChecked(bool(cfg.get("enabled", True)))
        vw = str(cfg.get("vwap_field") or "None")
        idx = self.combo_vwap_field.findText(vw)
        if idx >= 0:
            self.combo_vwap_field.setCurrentIndex(idx)

        strategies = cfg.get("strategies", [])
        self.combo_strat_edit.blockSignals(True)
        self.combo_strat_edit.clear()
        for s in strategies:
            label = f"{s.get('strategy_id')} (v{s.get('version')})"
            if not s.get("enabled", True):
                label += " [已停用]"
            self.combo_strat_edit.addItem(label, s.get("strategy_id"))
        self.combo_strat_edit.blockSignals(False)

        if strategies:
            self._display_strategy_in_form(strategies[0])

    def _display_strategy_in_form(self, strat: Dict[str, Any]):
        thresh = strat.get("thresholds", {})
        self.spin_slope_min.setValue(float(thresh.get("slope_min", 1.5)))
        self.spin_ch_pos_min.setValue(float(thresh.get("ch_pos_min", 5.0)))
        self.spin_ch_pos_max.setValue(float(thresh.get("ch_pos_max", 60.0)))
        self.spin_support_tol.setValue(float(thresh.get("support_tolerance", 0.015)))
        self.spin_td_sell_max.setValue(int(thresh.get("td_sell_max", 5)))
        self.spin_vol_ratio_min.setValue(float(thresh.get("volume_ratio_min", 1.1)))
        self.spin_vol_ratio_max.setValue(float(thresh.get("volume_ratio_max", 2.5)))

        followup = strat.get("followup", {})
        self.spin_trading_days.setValue(int(followup.get("trading_days", 3)))
        proofs = followup.get("proof_any", [])
        self.chk_proof_high.setChecked("daily_high_break" in proofs)
        self.chk_proof_vwap.setChecked("verified_vwap_rise" in proofs)

        req_set = set(strat.get("required_fields", []))
        for i in range(self.list_req_fields.count()):
            item = self.list_req_fields.item(i)
            item.setCheckState(Qt.CheckState.Checked if item.text() in req_set else Qt.CheckState.Unchecked)

    def _on_strat_edit_selection_changed(self, idx: int):
        if idx < 0:
            return
        strat_id = self.combo_strat_edit.currentData()
        strategies = self.current_config.get("strategies", [])
        strat = next((s for s in strategies if s.get("strategy_id") == strat_id), None)
        if strat:
            self._display_strategy_in_form(strat)

    def _on_clone_strategy_clicked(self):
        strat_id = self.combo_strat_edit.currentData()
        if not strat_id:
            return
        ok, new_cfg, msg = NextDayWatchConfigManager.clone_strategy_new_version(self.current_config, strat_id)
        if ok:
            self.current_config = new_cfg
            self._populate_form_from_config(new_cfg)
            self.edit_json_code.setPlainText(json.dumps(new_cfg, indent=2, ensure_ascii=False))
            QMessageBox.information(self, "版本升级成功", f"{msg}\n原版本已自动停用，新版本将在保存后生效。")
        else:
            QMessageBox.warning(self, "克隆失败", msg)

    def _sync_form_to_json(self):
        strat_id = self.combo_strat_edit.currentData()
        strategies = self.current_config.get("strategies", [])
        strat = next((s for s in strategies if s.get("strategy_id") == strat_id), None)
        if not strat:
            return

        self.current_config["enabled"] = self.chk_global_enabled.isChecked()
        vw = self.combo_vwap_field.currentText()
        self.current_config["vwap_field"] = None if vw == "None" else vw

        strat.setdefault("thresholds", {})
        strat["thresholds"]["slope_min"] = round(self.spin_slope_min.value(), 2)
        strat["thresholds"]["ch_pos_min"] = round(self.spin_ch_pos_min.value(), 2)
        strat["thresholds"]["ch_pos_max"] = round(self.spin_ch_pos_max.value(), 2)
        strat["thresholds"]["support_tolerance"] = round(self.spin_support_tol.value(), 3)
        strat["thresholds"]["td_sell_max"] = int(self.spin_td_sell_max.value())
        strat["thresholds"]["volume_ratio_min"] = round(self.spin_vol_ratio_min.value(), 2)
        strat["thresholds"]["volume_ratio_max"] = round(self.spin_vol_ratio_max.value(), 2)

        strat.setdefault("followup", {})
        strat["followup"]["trading_days"] = int(self.spin_trading_days.value())
        proofs = []
        if self.chk_proof_high.isChecked():
            proofs.append("daily_high_break")
        if self.chk_proof_vwap.isChecked():
            proofs.append("verified_vwap_rise")
        strat["followup"]["proof_any"] = proofs

        checked_reqs = []
        for i in range(self.list_req_fields.count()):
            item = self.list_req_fields.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                checked_reqs.append(item.text())
        strat["required_fields"] = checked_reqs

        self.edit_json_code.setPlainText(json.dumps(self.current_config, indent=2, ensure_ascii=False))
        self.status_message_changed.emit("已从表单同步至 JSON 源码")

    def _sync_json_to_form(self):
        raw_text = self.edit_json_code.toPlainText()
        try:
            parsed = json.loads(raw_text)
            valid, msg = NextDayWatchConfigManager.validate_config(parsed)
            if not valid:
                QMessageBox.warning(self, "JSON 解析警告", f"配置结构存在问题: {msg}")
            self.current_config = parsed
            self._populate_form_from_config(parsed)
            self.status_message_changed.emit("已从 JSON 源码重新解析并填充至表单")
        except Exception as exc:
            QMessageBox.critical(self, "JSON 语法错误", f"无法解析 JSON 文本: {exc}")

    def _validate_current_json(self):
        raw_text = self.edit_json_code.toPlainText()
        try:
            parsed = json.loads(raw_text)
            valid, msg = NextDayWatchConfigManager.validate_config(parsed)
            if valid:
                QMessageBox.information(self, "配置校验通过", "✅ 当前策略配置完全符合 Schema 规范与语义约束，可安全保存！")
            else:
                QMessageBox.warning(self, "配置校验未通过", f"❌ 校验发现问题: {msg}")
        except Exception as exc:
            QMessageBox.critical(self, "语法错误", f"JSON 语法无效: {exc}")

    def _save_config_action(self):
        self._sync_form_to_json()
        raw_text = self.edit_json_code.toPlainText()
        try:
            parsed = json.loads(raw_text)
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"JSON 语法无效: {exc}")
            return

        valid, msg = NextDayWatchConfigManager.validate_config(parsed)
        if not valid:
            QMessageBox.critical(self, "拒绝保存", f"配置未通过安全门禁: {msg}")
            return

        ok, save_msg, digest = NextDayWatchConfigManager.save_config(parsed)
        if ok:
            QMessageBox.information(
                self, "策略配置保存成功",
                f"✅ 配置已原子安全写入磁盘！\n\n"
                f"• 配置指纹摘要 (SHA256): {digest[:16]}...\n"
                f"• 生效机制约定: 当前已冻结的交易日清单保持不可篡改；新策略与新参数将在下一交易日 08:30 盘前自动生效。"
            )
            self.status_message_changed.emit(f"配置保存成功 (Hash: {digest[:8]}) | {time.strftime('%H:%M:%S')}")
        else:
            QMessageBox.critical(self, "保存失败", f"写盘失败: {save_msg}")


class NextDayAnomalyWatchDialog(QMainWindow):
    """Independent companion window for NextDayAnomalyWatchWidget."""

    _instance: Optional[NextDayAnomalyWatchDialog] = None

    @classmethod
    def get_instance(cls, parent: Optional[QWidget] = None) -> NextDayAnomalyWatchDialog:
        if cls._instance is None or not cls._instance.isVisible():
            cls._instance = cls(parent)
        return cls._instance

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("📋 次日异动候选池综合管理中心 (Next-Day Watch Center)")
        self.resize(1320, 850)
        self.setMinimumSize(480, 260)
        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(500)
        self._layout_save_timer.timeout.connect(self._save_window_layout)

        # 全局深色样式
        self.setStyleSheet("""
            QMainWindow { background-color: #121417; color: #e1e7ec; }
            QWidget { font-family: 'Segoe UI', 'Microsoft YaHei', sans-serif; font-size: 10pt; }
            QTabWidget::pane { border: 1px solid #23272e; background-color: #16191d; border-radius: 4px; }
            QTabBar::tab { background: #1a1e24; color: #8b949e; padding: 8px 18px; margin-right: 2px; border-top-left-radius: 4px; border-top-right-radius: 4px; font-weight: bold; }
            QTabBar::tab:selected { background: #21262d; color: #58a6ff; border-bottom: 2px solid #58a6ff; }
            QTabBar::tab:hover { color: #f0f6fc; }
            QTableWidget { background-color: #121417; alternate-background-color: #181b20; border: 1px solid #282c34; gridline-color: #21262d; color: #d1d5db; selection-background-color: #264f78; selection-color: #ffffff; }
            QHeaderView::section { background-color: #1a1e24; color: #9ca3af; padding: 5px; border: 1px solid #282c34; font-weight: bold; }
            QTableCornerButton::section { background-color: #1a1e24; border: 1px solid #282c34; }
            QHeaderView::vertical { width: 0px; }
            QSplitter::handle { background-color: #252a33; }
            QSplitter::handle:vertical { height: 7px; }
            QSplitter::handle:horizontal { width: 7px; }
            QSplitter::handle:hover { background-color: #3b82f6; }
            QScrollBar:vertical { background: #121417; width: 8px; margin: 0; border: none; }
            QScrollBar::handle:vertical { background: #3a414d; min-height: 24px; border-radius: 4px; }
            QScrollBar::handle:vertical:hover { background: #58a6ff; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; background: none; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: #121417; }
            QScrollBar:horizontal { background: #121417; height: 8px; margin: 0; border: none; }
            QScrollBar::handle:horizontal { background: #3a414d; min-width: 24px; border-radius: 4px; }
            QScrollBar::handle:horizontal:hover { background: #58a6ff; }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; border: none; background: none; }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: #121417; }
            QPushButton { background-color: #21262d; color: #c9d1d9; border: 1px solid #30363d; border-radius: 4px; padding: 5px 12px; font-weight: 500; }
            QPushButton:hover { background-color: #30363d; color: #ffffff; border-color: #8b949e; }
            QPushButton:pressed { background-color: #161b22; }
            QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox { background-color: #161b22; color: #f0f6fc; border: 1px solid #30363d; border-radius: 4px; padding: 4px 8px; }
            QComboBox:hover, QLineEdit:hover { border-color: #58a6ff; }
            QGroupBox { border: 1px solid #30363d; border-radius: 6px; margin-top: 10px; font-weight: bold; color: #58a6ff; padding: 10px; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
            QPlainTextEdit { background-color: #0d1117; color: #7ee787; border: 1px solid #30363d; border-radius: 4px; font-family: 'Consolas', 'Courier New', monospace; font-size: 10pt; }
            QStatusBar { background-color: #16191d; color: #8b949e; border-top: 1px solid #23272e; }
        """)

        self.widget = NextDayAnomalyWatchWidget(parent=self)
        self.setCentralWidget(self.widget)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪 | 次日候选池多维监控体系已连接")
        self.widget.status_message_changed.connect(self.status_bar.showMessage)
        self._restore_window_layout()

    def _restore_window_layout(self):
        state = load_config_node("next_day_watch_window_geometry", "")
        if state:
            try:
                self.restoreGeometry(QByteArray.fromHex(str(state).encode("ascii")))
            except Exception as exc:
                logger.debug("Restore next-day watch window geometry failed: %s", exc)

    def _schedule_window_layout_save(self):
        timer = getattr(self, "_layout_save_timer", None)
        if timer is not None:
            timer.start()

    def _save_window_layout(self):
        try:
            save_config_nodes({
                "next_day_watch_window_geometry": self.saveGeometry().toHex().data().decode("ascii")
            })
        except Exception as exc:
            logger.debug("Save next-day watch window geometry failed: %s", exc)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_window_layout_save()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._schedule_window_layout_save()

    def closeEvent(self, event):
        if hasattr(self.widget, "auto_refresh_timer") and self.widget.auto_refresh_timer.isActive():
            self.widget.auto_refresh_timer.stop()
        table = getattr(self.widget, "table_manifest", None)
        if hasattr(table, "save_header_state"):
            table.save_header_state(sync=False)
        self._save_window_layout()
        self.widget.save_splitter_layouts()
        event.accept()

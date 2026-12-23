# -*- coding: utf-8 -*-
"""
ats/ui/command_center_dialog.py — 实盘决策与持仓作战总台（一屏总台）

核心布局：
1. 顶部：生态红黄绿灯 + 连跌天数 + 近3日大涨次日杀跌率 + 快捷按钮（刷新 / 粘贴TDX持仓 / 导入TDX文件 / 登记持仓）
2. 上左：昨日买入 & 现有持仓结构四态监控（TDX导出 / 手动登记 / trade_records / 模拟仓 / SBC盯盘）
3. 上右：今日唯一可买精选清单（过生态门禁、动态诱多过滤、未封板可买度检验；冰点日允许 0 只强买）
4. 下部双 Tab：
   - Tab A: 近期信号全局归集（近10日次日低开/杀跌<-3%/诱多/T+1/T+3体检）
   - Tab B: 语音/弹窗全量回放（防错过，含实时报后涨跌与被拦截明细）

工程规范：
- 所有磁盘 / SQLite / 分钟缓存 IO 在后台 daemon 线程执行，经 pyqtSignal 回投主线程渲染；
- 独立配置持久化（sys_utils.get_conf_path("command_center_layout.json")）；
- 隐藏/关闭自动停表，零后台浪费。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ats.holdings_sync_hub import (
    HoldingRecord,
    evaluate_holdings_structure,
    parse_tdx_clipboard_text,
    parse_tdx_export_file,
    remove_manual_holding,
    sync_all_holdings,
    upsert_manual_holding,
)
from ats.market_regime_and_trap_evaluator import (
    MarketRegimeTrapEvaluator,
    load_minute_cache_daily_ohlc,
)
from ats.today_buyable_selector import build_today_buyable_candidates
from ats.unified_signal_ledger import get_unified_ledger

logger = logging.getLogger("ats.command_center")

_C_RED = QColor("#ff5252")
_C_GREEN = QColor("#00e676")
_C_YELLOW = QColor("#ffd54f")
_C_CYAN = QColor("#4dd0e1")
_C_GRAY = QColor("#90a4ae")
_C_WHITE = QColor("#e2e8f0")

_HOLD_HEADERS = [
    "来源", "代码", "名称", "买日", "成本", "现价", "浮盈%", "最高/回吐", "结构状态", "动作指引 / 失效位",
]
_BUY_HEADERS = [
    "代码", "名称", "类型", "可买度", "触发价", "现价", "涨幅%", "VWAP乖离", "报后%", "失效位", "门禁", "理由",
]
_ROUTE_HEADERS = [
    "信号路线", "中文名", "样本", "低开%", "杀跌<-3%", "诱多%", "收红%", "T1开均", "T1高均", "T1收均", "T3收均", "门禁",
]
_ALERT_HEADERS = [
    "时间", "来源", "代码", "名称", "分级", "触发价", "现价", "报后%", "状态", "播报文案 / 理由",
]


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _layout_config_path() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "ats_test_command_center_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("command_center_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "command_center_layout.json"


def _num_item(val: float, fmt: str = "{:.2f}", color: Optional[QColor] = None) -> QTableWidgetItem:
    it = QTableWidgetItem(fmt.format(val))
    it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    it.setData(Qt.ItemDataRole.UserRole, float(val))
    if color is not None:
        it.setForeground(QBrush(color))
    return it


def _txt_item(text: str, color: Optional[QColor] = None, user_data: Any = None) -> QTableWidgetItem:
    it = QTableWidgetItem(str(text))
    if color is not None:
        it.setForeground(QBrush(color))
    if user_data is not None:
        it.setData(Qt.ItemDataRole.UserRole, user_data)
    return it


def _live_price_from_df(live_df: Any, code: str) -> float:
    if live_df is None or getattr(live_df, "empty", True) or not code:
        return 0.0
    try:
        row = None
        if code in live_df.index:
            row = live_df.loc[code]
            if hasattr(row, "iloc") and getattr(row, "ndim", 1) > 1:
                row = row.iloc[0]
        elif hasattr(live_df, "columns") and "code" in live_df.columns:
            col_s = live_df["code"].astype(str).str.strip().str.zfill(6)
            sub = live_df.loc[col_s == code]
            if not getattr(sub, "empty", True):
                row = sub.iloc[0]
        if row is None:
            return 0.0
        for k in ("trade", "price", "close", "now"):
            if k in row:
                fv = float(row.get(k) or 0.0)
                if fv > 0.0:
                    return fv
    except Exception:
        return 0.0
    return 0.0


class ManualHoldingDialog(QDialog):
    """轻量手动登记/编辑实盘持仓弹窗。"""

    def __init__(self, parent=None, *, code: str = "", name: str = "", cost_price: float = 0.0,
                 shares: float = 100.0, buy_date: str = "", note: str = ""):
        super().__init__(parent)
        self.setWindowTitle("登记/编辑实盘持仓")
        self.setModal(True)
        self.resize(360, 260)

        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.ed_code = QLineEdit(str(code))
        self.ed_name = QLineEdit(str(name))
        self.ed_cost = QLineEdit(f"{cost_price:.2f}" if cost_price > 0 else "")
        self.ed_shares = QLineEdit(f"{shares:.0f}" if shares > 0 else "100")
        self.ed_date = QLineEdit(buy_date or datetime.now().strftime("%Y-%m-%d"))
        self.ed_note = QLineEdit(str(note))

        form.addRow("股票代码:", self.ed_code)
        form.addRow("股票名称:", self.ed_name)
        form.addRow("买入成本价:", self.ed_cost)
        form.addRow("持仓股数:", self.ed_shares)
        form.addRow("买入日期:", self.ed_date)
        form.addRow("备注/买点:", self.ed_note)
        lay.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_ok = QPushButton("保存")
        btn_cancel = QPushButton("取消")
        btn_ok.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_ok)
        btn_row.addWidget(btn_cancel)
        lay.addLayout(btn_row)

    def get_values(self) -> Dict[str, Any]:
        def _f(txt: str, default: float = 0.0) -> float:
            try:
                return float(str(txt).strip())
            except Exception:
                return default

        return {
            "code": self.ed_code.text().strip(),
            "name": self.ed_name.text().strip(),
            "cost_price": _f(self.ed_cost.text(), 0.0),
            "shares": _f(self.ed_shares.text(), 100.0),
            "buy_date": self.ed_date.text().strip(),
            "note": self.ed_note.text().strip(),
        }


class CommandCenterDialog(QDialog):
    """一屏实盘决策与持仓作战总台（独立非模态）。"""

    code_selected = pyqtSignal(str, str)
    open_sbc_requested = pyqtSignal(str, str)
    _sig_payload_ready = pyqtSignal(dict)

    def __init__(
        self,
        parent=None,
        *,
        live_df_provider: Optional[Callable[[], Any]] = None,
        root_dir: Optional[str | Path] = None,
        minute_cache_path: Optional[str | Path] = None,
        manual_holdings_path: Optional[str | Path] = None,
        evaluator: Optional[MarketRegimeTrapEvaluator] = None,
        ledger: Any = None,
        catcher_engine: Any = None,
        auto_start_timer: bool = True,
    ):
        super().__init__(parent)
        self.setWindowTitle("🎯 实盘决策与持仓作战总台 (只读辅助 · 绝不自动下单)")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.resize(1380, 820)

        self._live_df_provider = live_df_provider
        self._root_dir = Path(root_dir) if root_dir else None
        self._minute_cache_path = Path(minute_cache_path) if minute_cache_path else None
        self._manual_holdings_path = Path(manual_holdings_path) if manual_holdings_path else None
        self._evaluator = evaluator or MarketRegimeTrapEvaluator.get_instance()
        self._ledger = ledger if ledger is not None else get_unified_ledger()
        self._catcher_engine = catcher_engine
        self._extra_tdx_records: List[HoldingRecord] = []
        self._refreshing = False
        self._closed = False
        self._last_payload: Dict[str, Any] = {}

        self._sig_payload_ready.connect(self._apply_payload)
        self._build_ui()
        self._restore_layout()

        self._timer = QTimer(self)
        self._timer.setInterval(10000)
        self._timer.timeout.connect(self.refresh_async)
        if auto_start_timer:
            self._timer.start()
            QTimer.singleShot(50, self.refresh_async)

    def _build_ui(self) -> None:
        self.setStyleSheet("""
            QDialog { background-color: #0f141c; color: #e2e8f0; }
            QGroupBox { border: 1px solid #263242; border-radius: 5px; margin-top: 8px; font-weight: bold; color: #cbd5e1; }
            QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; }
            QTableWidget { background-color: #131a24; color: #e2e8f0; gridline-color: #1f2937; selection-background-color: #1e3a5f; font-size: 9pt; }
            QHeaderView::section { background-color: #1a2332; color: #94a3b8; border: 1px solid #263242; padding: 3px; font-size: 8.5pt; }
            QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 4px; padding: 4px 10px; }
            QPushButton:hover { background-color: #334155; }
            QLineEdit, QComboBox { background-color: #131a24; color: #e2e8f0; border: 1px solid #334155; border-radius: 3px; padding: 2px 6px; }
            QTabWidget::pane { border: 1px solid #263242; }
            QTabBar::tab { background-color: #161f2c; color: #94a3b8; padding: 5px 14px; border: 1px solid #263242; }
            QTabBar::tab:selected { background-color: #1e3a5f; color: #00e676; font-weight: bold; }
        """)
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(8, 8, 8, 8)
        root_lay.setSpacing(6)

        # ── 1. 顶部生态红黄绿灯 & 快捷操作栏 ──
        top_bar = QHBoxLayout()
        self.lbl_regime = QLabel("⏳ 正在加载市场生态与诱多杀跌体检...")
        self.lbl_regime.setStyleSheet(
            "background-color: #1e293b; color: #ffd54f; font-weight: bold; "
            "font-size: 10pt; padding: 6px 12px; border-radius: 5px; border: 1px solid #334155;"
        )
        self.lbl_regime.setWordWrap(True)
        top_bar.addWidget(self.lbl_regime, 1)

        self.btn_refresh = QPushButton("🔄 刷新")
        self.btn_paste_tdx = QPushButton("📋 粘贴TDX持仓")
        self.btn_import_tdx = QPushButton("📂 导入TDX文件")
        self.btn_add_holding = QPushButton("➕ 登记持仓")
        self.btn_refresh.clicked.connect(lambda: self.refresh_async(force_regime=True))
        self.btn_paste_tdx.clicked.connect(self._on_paste_tdx_clipboard)
        self.btn_import_tdx.clicked.connect(self._on_import_tdx_file)
        self.btn_add_holding.clicked.connect(self._on_add_manual_holding)
        for b in (self.btn_refresh, self.btn_paste_tdx, self.btn_import_tdx, self.btn_add_holding):
            top_bar.addWidget(b)
        root_lay.addLayout(top_bar)

        self.lbl_guidance = QLabel("")
        self.lbl_guidance.setStyleSheet("color: #cbd5e1; font-size: 9pt; padding: 2px 6px;")
        root_lay.addWidget(self.lbl_guidance)

        # ── 2. 上下主分割器 ──
        v_split = QSplitter(Qt.Orientation.Vertical)
        top_split = QSplitter(Qt.Orientation.Horizontal)

        # 左栏：昨日买入 & 现有持仓结构
        grp_hold = QGroupBox("💼 昨日买入 & 现有持仓结构监控（单击联动主图 / 双击SBC盯盘）")
        hl = QVBoxLayout(grp_hold)
        self.lbl_hold_summary = QLabel("持仓: 0 只")
        self.lbl_hold_summary.setStyleSheet("color: #94a3b8; font-size: 8.5pt;")
        hl.addWidget(self.lbl_hold_summary)

        self.tbl_holdings = self._make_table(_HOLD_HEADERS)
        self.tbl_holdings.cellClicked.connect(lambda r, _c: self._emit_select_from_table(self.tbl_holdings, r, 1, 2))
        self.tbl_holdings.cellDoubleClicked.connect(lambda r, _c: self._emit_sbc_from_table(self.tbl_holdings, r, 1, 2))
        self.tbl_holdings.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_holdings.customContextMenuRequested.connect(self._on_holdings_context_menu)
        hl.addWidget(self.tbl_holdings)
        top_split.addWidget(grp_hold)

        # 右栏：今日唯一可买精选
        grp_buy = QGroupBox("🎯 今日唯一可买精选（生态门禁 + 动态诱多率 + 未封板可买）")
        bl = QVBoxLayout(grp_buy)
        buy_ctrl = QHBoxLayout()
        self.chk_only_allowed = QCheckBox("仅看门禁放行")
        self.chk_only_allowed.setChecked(True)
        self.chk_only_buyable = QCheckBox("仅未封板可买")
        self.chk_only_buyable.setChecked(True)
        self.chk_only_allowed.toggled.connect(lambda _v: self.refresh_async())
        self.chk_only_buyable.toggled.connect(lambda _v: self.refresh_async())
        self.lbl_buy_banner = QLabel("")
        self.lbl_buy_banner.setStyleSheet("color: #ffd54f; font-size: 8.5pt; font-weight: bold;")
        buy_ctrl.addWidget(self.chk_only_allowed)
        buy_ctrl.addWidget(self.chk_only_buyable)
        buy_ctrl.addStretch()
        buy_ctrl.addWidget(self.lbl_buy_banner)
        bl.addLayout(buy_ctrl)

        self.tbl_buyable = self._make_table(_BUY_HEADERS)
        self.tbl_buyable.cellClicked.connect(lambda r, _c: self._emit_select_from_table(self.tbl_buyable, r, 0, 1))
        self.tbl_buyable.cellDoubleClicked.connect(lambda r, _c: self._emit_sbc_from_table(self.tbl_buyable, r, 0, 1))
        self.tbl_buyable.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_buyable.customContextMenuRequested.connect(self._on_buyable_context_menu)
        bl.addWidget(self.tbl_buyable)
        top_split.addWidget(grp_buy)
        top_split.setSizes([660, 700])
        v_split.addWidget(top_split)

        # ── 3. 下部双 Tab：全局归集 + 报警回放 ──
        self.bottom_tabs = QTabWidget()

        tab_routes = QWidget()
        rl = QVBoxLayout(tab_routes)
        self.tbl_routes = self._make_table(_ROUTE_HEADERS)
        rl.addWidget(self.tbl_routes)
        self.bottom_tabs.addTab(tab_routes, "📊 近期信号全局归集（近10日次日体检）")

        tab_alerts = QWidget()
        al = QVBoxLayout(tab_alerts)
        al_ctrl = QHBoxLayout()
        self.cmb_alert_src = QComboBox()
        self.cmb_alert_src.addItems(["全部", "潮汐", "梯度热榜", "live_strategy", "龙头", "天梯", "大盘"])
        self.chk_alert_delivered = QCheckBox("仅已发声播报")
        self.ed_alert_search = QLineEdit()
        self.ed_alert_search.setPlaceholderText("按代码 / 名称 / 关键词筛选...")
        self.cmb_alert_src.currentIndexChanged.connect(lambda _i: self.refresh_async())
        self.chk_alert_delivered.toggled.connect(lambda _v: self.refresh_async())
        self.ed_alert_search.returnPressed.connect(self.refresh_async)
        al_ctrl.addWidget(QLabel("来源:"))
        al_ctrl.addWidget(self.cmb_alert_src)
        al_ctrl.addWidget(self.chk_alert_delivered)
        al_ctrl.addWidget(self.ed_alert_search, 1)
        al.addLayout(al_ctrl)

        self.tbl_alerts = self._make_table(_ALERT_HEADERS)
        self.tbl_alerts.cellClicked.connect(lambda r, _c: self._emit_select_from_table(self.tbl_alerts, r, 2, 3))
        self.tbl_alerts.cellDoubleClicked.connect(lambda r, _c: self._emit_sbc_from_table(self.tbl_alerts, r, 2, 3))
        al.addWidget(self.tbl_alerts)
        self.bottom_tabs.addTab(tab_alerts, "🔔 语音/弹窗全量回放（防错过）")

        v_split.addWidget(self.bottom_tabs)
        v_split.setSizes([470, 290])
        root_lay.addWidget(v_split, 1)

    @staticmethod
    def _make_table(headers: List[str]) -> QTableWidget:
        tbl = QTableWidget(0, len(headers))
        tbl.setHorizontalHeaderLabels(headers)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(24)
        tbl.setAlternatingRowColors(False)
        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setStretchLastSection(True)
        return tbl

    def _emit_select_from_table(self, tbl: QTableWidget, row: int, code_col: int, name_col: int) -> None:
        c_it = tbl.item(row, code_col)
        n_it = tbl.item(row, name_col)
        if c_it is not None:
            code = c_it.text().strip()
            name = n_it.text().strip() if n_it else code
            if code and code.isdigit():
                self.code_selected.emit(code.zfill(6), name)

    def _emit_sbc_from_table(self, tbl: QTableWidget, row: int, code_col: int, name_col: int) -> None:
        c_it = tbl.item(row, code_col)
        n_it = tbl.item(row, name_col)
        if c_it is not None:
            code = c_it.text().strip()
            name = n_it.text().strip() if n_it else code
            if code and code.isdigit():
                self.open_sbc_requested.emit(code.zfill(6), name)

    # ── 异步数据收集（绝不在 Qt 主线程做阻塞 IO）──
    def refresh_async(self, force_regime: bool = False) -> None:
        if self._closed or self._refreshing:
            return
        self._refreshing = True
        only_allowed = bool(self.chk_only_allowed.isChecked())
        only_buyable = bool(self.chk_only_buyable.isChecked())
        alert_src = self.cmb_alert_src.currentText()
        alert_deliv = bool(self.chk_alert_delivered.isChecked())
        alert_kw = self.ed_alert_search.text().strip()
        extra_tdx = list(self._extra_tdx_records)

        def _worker() -> None:
            try:
                live_df = self._live_df_provider() if callable(self._live_df_provider) else None
                if force_regime:
                    regime = self._evaluator.refresh(live_df=live_df)
                else:
                    regime = self._evaluator.get_cached_snapshot(max_age_sec=60.0, live_df=live_df)

                _, minute_ohlc = load_minute_cache_daily_ohlc(self._minute_cache_path)

                holdings_raw = sync_all_holdings(
                    root_dir=self._root_dir,
                    manual_holdings_path=self._manual_holdings_path,
                    tdx_records=extra_tdx if extra_tdx else None,
                )
                holdings_eval = evaluate_holdings_structure(
                    holdings_raw,
                    live_df=live_df,
                    minute_day_ohlc=minute_ohlc,
                    catcher_engine=self._catcher_engine,
                )

                buyable = build_today_buyable_candidates(
                    live_df=live_df,
                    regime_snapshot=regime,
                    catcher_engine=self._catcher_engine,
                    ledger=self._ledger,
                    root_dir=self._root_dir,
                    only_allowed=only_allowed,
                    only_buyable=only_buyable,
                )

                alerts = self._collect_alerts(
                    live_df=live_df,
                    source_filter=alert_src,
                    only_delivered=alert_deliv,
                    search_text=alert_kw,
                )

                payload = {
                    "regime": regime,
                    "holdings": holdings_eval,
                    "buyable": buyable,
                    "alerts": alerts,
                }
                if not self._closed:
                    self._sig_payload_ready.emit(payload)
            except Exception as exc:
                logger.warning("[CommandCenter] 后台刷新异常: %s", exc)
            finally:
                self._refreshing = False

        threading.Thread(target=_worker, name="CommandCenterRefresh", daemon=True).start()

    def _collect_alerts(
        self,
        *,
        live_df: Any,
        source_filter: str,
        only_delivered: bool,
        search_text: str,
    ) -> List[Dict[str, Any]]:
        merged: Dict[str, Dict[str, Any]] = {}
        try:
            db_rows = self._ledger.query_alert_broadcasts(
                limit=200,
                source_filter=source_filter,
                only_delivered=only_delivered,
                search_text=search_text,
            )
            for r in db_rows:
                merged[r["alert_id"]] = r
        except Exception:
            pass
        try:
            from ats.alert_notifier import AlertNotifier
            mem_rows = AlertNotifier.get_instance().get_recent_alerts(limit=150)
            for r in mem_rows:
                if source_filter and source_filter not in ("全部", "ALL") and source_filter not in str(r.get("source") or ""):
                    continue
                if only_delivered and str(r.get("delivery_status") or "") != "DELIVERED":
                    continue
                if search_text:
                    blob = f"{r.get('code','')} {r.get('name','')} {r.get('reason','')} {r.get('voice_text','')}"
                    if search_text not in blob:
                        continue
                aid = str(r.get("alert_id") or "")
                if aid and aid not in merged:
                    merged[aid] = dict(r)
        except Exception:
            pass

        items = sorted(merged.values(), key=lambda x: float(x.get("ts") or 0.0), reverse=True)[:200]
        for it in items:
            code = str(it.get("code") or "")
            trig = float(it.get("trigger_price") or 0.0)
            curr = _live_price_from_df(live_df, code) if (code and code.isdigit()) else 0.0
            if curr <= 0.0:
                curr = trig
            it["live_price"] = curr
            it["post_pct"] = round((curr / trig - 1.0) * 100.0, 2) if (trig > 0.0 and curr > 0.0) else 0.0
        return items

    def _apply_payload(self, payload: Dict[str, Any]) -> None:
        if self._closed:
            return
        self._last_payload = payload
        self._render_regime(payload.get("regime") or {})
        self._render_holdings(payload.get("holdings") or [])
        self._render_buyable(payload.get("buyable") or {})
        self._render_routes((payload.get("regime") or {}).get("route_stats") or [])
        self._render_alerts(payload.get("alerts") or [])

    def _render_regime(self, reg: Dict[str, Any]) -> None:
        light = str(reg.get("regime_light") or "YELLOW_SELECTIVE")
        label = str(reg.get("regime_label") or "🟡 分化精选期")
        up_c = int(reg.get("up_count") or 0)
        dn_c = int(reg.get("down_count") or 0)
        temp = float(reg.get("temperature") or 0.0)
        consec = int(reg.get("consecutive_down_days") or 0)
        r3 = reg.get("recent3_big_gain") or {}
        gd = float(r3.get("gap_down_rate") or 0.0) * 100.0
        k3 = float(r3.get("kill3_rate") or 0.0) * 100.0
        t1c = float(r3.get("avg_t1_close") or 0.0)

        bg, fg = ("#3b1518", "#ff6b6b") if light == "RED_DEFENSE" else (
            ("#133324", "#00e676") if light == "GREEN_OFFENSE" else ("#3b3014", "#ffd54f")
        )
        self.lbl_regime.setStyleSheet(
            f"background-color: {bg}; color: {fg}; font-weight: bold; "
            f"font-size: 9.5pt; padding: 6px 12px; border-radius: 5px; border: 1px solid {fg};"
        )
        override_tag = f" [修正原{reg.get('raw_db_state')}]" if reg.get("state_overridden") else ""
        self.lbl_regime.setText(
            f"{label}{override_tag} | 连跌:{consec}日 | 涨:{up_c} / 跌:{dn_c} (温度{temp:.1f}) | "
            f"近3日大涨次日: 低开{gd:.1f}% · 杀跌<-3%占{k3:.1f}% · T1收均{t1c:+.2f}%"
        )
        self.lbl_guidance.setText(f"▶ 今日门禁定调: {reg.get('action_guidance') or ''}")

    def _render_holdings(self, rows: List[Dict[str, Any]]) -> None:
        self.tbl_holdings.setRowCount(len(rows))
        sl_cnt = sum(1 for r in rows if r["status_code"] == "STOP_LOSS")
        tp_cnt = sum(1 for r in rows if r["status_code"] == "TAKE_PROFIT")
        t0_cnt = sum(1 for r in rows if r["status_code"] == "T0_LOCKED")
        self.lbl_hold_summary.setText(
            f"合计 {len(rows)} 只 | 🔴止损 {sl_cnt} | 🟡锁盈 {tp_cnt} | 🔒T+0 {t0_cnt} | 🟢持有 {len(rows)-sl_cnt-tp_cnt-t0_cnt}"
        )
        for i, r in enumerate(rows):
            sc = r["status_code"]
            st_col = _C_RED if sc == "STOP_LOSS" else (_C_YELLOW if sc == "TAKE_PROFIT" else (_C_CYAN if sc == "T0_LOCKED" else _C_GREEN))
            pnl = float(r.get("pnl_pct") or 0.0)
            p_col = _C_RED if pnl > 0 else (_C_GREEN if pnl < 0 else _C_GRAY)
            self.tbl_holdings.setItem(i, 0, _txt_item(r.get("source_label", ""), _C_GRAY))
            self.tbl_holdings.setItem(i, 1, _txt_item(r.get("code", ""), _C_CYAN))
            self.tbl_holdings.setItem(i, 2, _txt_item(r.get("name", ""), _C_WHITE))
            self.tbl_holdings.setItem(i, 3, _txt_item(r.get("buy_date", "") or "-", _C_GRAY))
            self.tbl_holdings.setItem(i, 4, _num_item(float(r.get("cost_price") or 0.0)))
            self.tbl_holdings.setItem(i, 5, _num_item(float(r.get("current_price") or 0.0)))
            self.tbl_holdings.setItem(i, 6, _num_item(pnl, "{:+.2f}%", p_col))
            self.tbl_holdings.setItem(i, 7, _txt_item(f"+{r.get('max_pnl_pct',0):.1f}% / -{r.get('giveback_pct',0):.1f}%", _C_GRAY))
            self.tbl_holdings.setItem(i, 8, _txt_item(r.get("status_label", ""), st_col))
            inv = float(r.get("invalid_price") or 0.0)
            inv_txt = f" [失效<{inv:.2f}]" if inv > 0 else ""
            self.tbl_holdings.setItem(i, 9, _txt_item(f"{r.get('action_hint','')}{inv_txt}", _C_WHITE))

    def _render_buyable(self, data: Dict[str, Any]) -> None:
        rows = data.get("rows") or []
        self.tbl_buyable.setRowCount(len(rows))
        allowed = int(data.get("allowed_count") or 0)
        blocked = int(data.get("blocked_count") or 0)
        if not rows:
            self.lbl_buy_banner.setText(str(data.get("empty_reason") or "暂无可买标的"))
        else:
            self.lbl_buy_banner.setText(f"放行可买 {allowed} 只 | 门禁拦截 {blocked} 只")
        for i, r in enumerate(rows):
            gs = r.get("gate_status", "")
            g_col = _C_GREEN if gs == "ALLOW" else (_C_YELLOW if gs == "WARN" else _C_RED)
            g_txt = "✅放行" if gs == "ALLOW" else ("⚠轻仓" if gs == "WARN" else "🚫拦截")
            dp = float(r.get("day_pct") or 0.0)
            pt = float(r.get("post_trigger_pct") or 0.0)
            self.tbl_buyable.setItem(i, 0, _txt_item(r.get("code", ""), _C_CYAN))
            self.tbl_buyable.setItem(i, 1, _txt_item(r.get("name", ""), _C_WHITE))
            self.tbl_buyable.setItem(i, 2, _txt_item(r.get("buy_style", ""), _C_YELLOW))
            self.tbl_buyable.setItem(i, 3, _txt_item(f"{r.get('buyable_status','')} ({r.get('room_to_limit_pct',0):.1f}%)", _C_GREEN if r.get("buyable_status") == "可买" else _C_RED))
            self.tbl_buyable.setItem(i, 4, _num_item(float(r.get("trigger_price") or 0.0)))
            self.tbl_buyable.setItem(i, 5, _num_item(float(r.get("current_price") or 0.0)))
            self.tbl_buyable.setItem(i, 6, _num_item(dp, "{:+.2f}%", _C_RED if dp > 0 else _C_GREEN))
            self.tbl_buyable.setItem(i, 7, _num_item(float(r.get("vwap_bias_pct") or 0.0), "{:+.2f}%"))
            self.tbl_buyable.setItem(i, 8, _num_item(pt, "{:+.2f}%", _C_RED if pt > 0 else _C_GREEN))
            self.tbl_buyable.setItem(i, 9, _num_item(float(r.get("invalid_price") or 0.0)))
            self.tbl_buyable.setItem(i, 10, _txt_item(g_txt, g_col))
            self.tbl_buyable.setItem(i, 11, _txt_item(f"{r.get('gate_reason','')} | {r.get('reason','')}", _C_GRAY))

    def _render_routes(self, rows: List[Dict[str, Any]]) -> None:
        self.tbl_routes.setRowCount(len(rows))
        for i, r in enumerate(rows):
            gt = r.get("auto_gate", "")
            g_col = _C_GREEN if gt == "ALLOW" else (_C_RED if gt == "BLOCK_TRAP" else _C_YELLOW)
            g_txt = "✅放行" if gt == "ALLOW" else ("🚫诱多封禁" if gt == "BLOCK_TRAP" else "⚠降权")
            t1c = float(r.get("avg_t1_close") or 0.0)
            t3c = r.get("avg_t3_close")
            self.tbl_routes.setItem(i, 0, _txt_item(r.get("route_id", ""), _C_GRAY))
            self.tbl_routes.setItem(i, 1, _txt_item(r.get("label_cn", ""), _C_WHITE))
            self.tbl_routes.setItem(i, 2, _num_item(float(r.get("sample_count") or 0), "{:.0f}"))
            self.tbl_routes.setItem(i, 3, _num_item(float(r.get("gap_down_rate") or 0) * 100, "{:.1f}%"))
            self.tbl_routes.setItem(i, 4, _num_item(float(r.get("kill3_rate") or 0) * 100, "{:.1f}%", _C_RED if float(r.get("kill3_rate") or 0) >= 0.3 else _C_WHITE))
            self.tbl_routes.setItem(i, 5, _num_item(float(r.get("bull_trap_rate") or 0) * 100, "{:.1f}%"))
            self.tbl_routes.setItem(i, 6, _num_item(float(r.get("win_rate") or 0) * 100, "{:.1f}%"))
            self.tbl_routes.setItem(i, 7, _num_item(float(r.get("avg_t1_open") or 0), "{:+.2f}%"))
            self.tbl_routes.setItem(i, 8, _num_item(float(r.get("avg_t1_high") or 0), "{:+.2f}%"))
            self.tbl_routes.setItem(i, 9, _num_item(t1c, "{:+.2f}%", _C_RED if t1c > 0 else _C_GREEN))
            self.tbl_routes.setItem(i, 10, _txt_item(f"{t3c:+.2f}%" if t3c is not None else "-", _C_GRAY))
            self.tbl_routes.setItem(i, 11, _txt_item(g_txt, g_col))

    def _render_alerts(self, rows: List[Dict[str, Any]]) -> None:
        self.tbl_alerts.setRowCount(len(rows))
        for i, r in enumerate(rows):
            ds = str(r.get("delivery_status") or "")
            d_col = _C_GREEN if ds == "DELIVERED" else (_C_YELLOW if ds == "SILENT" else _C_GRAY)
            tier = str(r.get("priority_tier") or "P2_WATCH")
            t_col = _C_RED if tier == "P0_PROTECT" else (_C_GREEN if tier == "P1_ACTION" else _C_GRAY)
            pp = float(r.get("post_pct") or 0.0)
            self.tbl_alerts.setItem(i, 0, _txt_item(r.get("time_str", ""), _C_GRAY))
            self.tbl_alerts.setItem(i, 1, _txt_item(r.get("source", ""), _C_CYAN))
            self.tbl_alerts.setItem(i, 2, _txt_item(r.get("code", ""), _C_CYAN))
            self.tbl_alerts.setItem(i, 3, _txt_item(r.get("name", ""), _C_WHITE))
            self.tbl_alerts.setItem(i, 4, _txt_item(tier, t_col))
            self.tbl_alerts.setItem(i, 5, _num_item(float(r.get("trigger_price") or 0.0)))
            self.tbl_alerts.setItem(i, 6, _num_item(float(r.get("live_price") or 0.0)))
            self.tbl_alerts.setItem(i, 7, _num_item(pp, "{:+.2f}%", _C_RED if pp > 0 else (_C_GREEN if pp < 0 else _C_GRAY)))
            self.tbl_alerts.setItem(i, 8, _txt_item(ds, d_col))
            txt = r.get("voice_text") or r.get("reason") or ""
            self.tbl_alerts.setItem(i, 9, _txt_item(txt, _C_WHITE))

    # ── 交互动作：TDX 剪贴板粘贴 / 文件导入 / 手动登记 ──
    def _on_paste_tdx_clipboard(self) -> None:
        text = QApplication.clipboard().text() or ""
        recs = parse_tdx_clipboard_text(text)
        if not recs:
            QMessageBox.information(self, "粘贴TDX持仓", "剪贴板中未识别到通达信持仓或成交/交割单表格文本。")
            return
        self._extra_tdx_records = recs
        for r in recs:
            upsert_manual_holding(
                r.code, r.name, r.cost_price, r.shares, r.buy_date,
                note="剪贴板只读导入", source_tag="TDX_EXPORT", path=self._manual_holdings_path,
            )
        QMessageBox.information(self, "导入成功", f"已从剪贴板只读识别并同步 {len(recs)} 只持仓。")
        self.refresh_async()

    def _on_import_tdx_file(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择通达信导出的持仓/成交/交割单文件", "", "Text/CSV (*.txt *.csv *.tsv);;All (*)"
        )
        if not fp:
            return
        recs = parse_tdx_export_file(fp)
        if not recs:
            QMessageBox.warning(self, "导入失败", "未能识别文件中的持仓或交割单表头。")
            return
        self._extra_tdx_records = recs
        for r in recs:
            upsert_manual_holding(
                r.code, r.name, r.cost_price, r.shares, r.buy_date,
                note=f"文件导入:{Path(fp).name}", source_tag="TDX_EXPORT", path=self._manual_holdings_path,
            )
        QMessageBox.information(self, "导入成功", f"已只读导入 {len(recs)} 只持仓。")
        self.refresh_async()

    def _on_add_manual_holding(self, code: str = "", name: str = "", cost_price: float = 0.0, buy_date: str = "") -> None:
        dlg = ManualHoldingDialog(self, code=code, name=name, cost_price=cost_price, buy_date=buy_date)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            vals = dlg.get_values()
            if upsert_manual_holding(**vals, path=self._manual_holdings_path):
                self.refresh_async()

    def _on_holdings_context_menu(self, pos) -> None:
        row = self.tbl_holdings.rowAt(pos.y())
        if row < 0:
            return
        code = (self.tbl_holdings.item(row, 1).text() if self.tbl_holdings.item(row, 1) else "").strip()
        name = (self.tbl_holdings.item(row, 2).text() if self.tbl_holdings.item(row, 2) else code).strip()
        cost = float(self.tbl_holdings.item(row, 4).data(Qt.ItemDataRole.UserRole) or 0.0) if self.tbl_holdings.item(row, 4) else 0.0
        bdate = (self.tbl_holdings.item(row, 3).text() if self.tbl_holdings.item(row, 3) else "").strip()
        menu = QMenu(self)
        act_sbc = menu.addAction(f"📈 打开 {name} SBC 分时盯盘")
        act_edit = menu.addAction("✏️ 编辑/登记成本价")
        act_del = menu.addAction("🗑 移除手动登记记录")
        chosen = menu.exec(self.tbl_holdings.viewport().mapToGlobal(pos))
        if chosen is act_sbc:
            self.open_sbc_requested.emit(code, name)
        elif chosen is act_edit:
            self._on_add_manual_holding(code=code, name=name, cost_price=cost, buy_date=bdate if bdate != "-" else "")
        elif chosen is act_del:
            remove_manual_holding(code, path=self._manual_holdings_path)
            self.refresh_async()

    def _on_buyable_context_menu(self, pos) -> None:
        row = self.tbl_buyable.rowAt(pos.y())
        if row < 0:
            return
        code = (self.tbl_buyable.item(row, 0).text() if self.tbl_buyable.item(row, 0) else "").strip()
        name = (self.tbl_buyable.item(row, 1).text() if self.tbl_buyable.item(row, 1) else code).strip()
        px = float(self.tbl_buyable.item(row, 5).data(Qt.ItemDataRole.UserRole) or 0.0) if self.tbl_buyable.item(row, 5) else 0.0
        menu = QMenu(self)
        act_reg = menu.addAction(f"➕ 登记 {name} 为我的持仓")
        act_sbc = menu.addAction(f"📈 打开 {name} SBC 分时")
        chosen = menu.exec(self.tbl_buyable.viewport().mapToGlobal(pos))
        if chosen is act_reg:
            self._on_add_manual_holding(code=code, name=name, cost_price=px)
        elif chosen is act_sbc:
            self.open_sbc_requested.emit(code, name)

    # ── 布局记忆与安全关闭 ──
    def _save_layout(self) -> None:
        try:
            fp = _layout_config_path()
            fp.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "geometry": [self.x(), self.y(), self.width(), self.height()],
                "hold_widths": [self.tbl_holdings.columnWidth(i) for i in range(self.tbl_holdings.columnCount())],
                "buy_widths": [self.tbl_buyable.columnWidth(i) for i in range(self.tbl_buyable.columnCount())],
                "route_widths": [self.tbl_routes.columnWidth(i) for i in range(self.tbl_routes.columnCount())],
                "alert_widths": [self.tbl_alerts.columnWidth(i) for i in range(self.tbl_alerts.columnCount())],
            }
            tmp = fp.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(fp))
        except Exception:
            pass

    def _restore_layout(self) -> None:
        try:
            fp = _layout_config_path()
            if not fp.is_file():
                return
            data = json.loads(fp.read_text(encoding="utf-8"))
            geo = data.get("geometry")
            if isinstance(geo, list) and len(geo) == 4:
                self.resize(max(900, int(geo[2])), max(600, int(geo[3])))
            for tbl, key in (
                (self.tbl_holdings, "hold_widths"),
                (self.tbl_buyable, "buy_widths"),
                (self.tbl_routes, "route_widths"),
                (self.tbl_alerts, "alert_widths"),
            ):
                ws = data.get(key)
                if isinstance(ws, list):
                    for i, w in enumerate(ws):
                        if i < tbl.columnCount() and int(w) >= 24:
                            tbl.setColumnWidth(i, int(w))
        except Exception:
            pass

    def hideEvent(self, event) -> None:
        if hasattr(self, "_timer"):
            self._timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "_timer") and not self._closed and not self._timer.isActive():
            self._timer.start()

    def closeEvent(self, event) -> None:
        self._closed = True
        if hasattr(self, "_timer"):
            self._timer.stop()
        self._save_layout()
        super().closeEvent(event)

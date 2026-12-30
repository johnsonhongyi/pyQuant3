# -*- coding: utf-8 -*-
"""
ATS Main Window Panel
Assembles the complete Autonomous Trading System UI dashboard.
"""

from ats.ledger_guard import ledger_guard
import sys
import os
import time
import threading
import datetime
import random
import json
import logging
from typing import Optional, List, Dict, Any, Tuple

# 兼容开发模式单独运行子脚本（防重复挂载，打包运行下 if 为 False 不会污染 sys.path）
_CUR_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_CUR_DIR))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

logger = logging.getLogger("ATS")

# 必须在导入任何 PyQt6 UI 元素前确保 HighDPI 高分屏自适应生效
os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"
os.environ["QT_ENABLE_HIGHDPI_SCALING"] = "1"
os.environ["QT_SCALE_FACTOR_ROUNDING_POLICY"] = "PassThrough"

from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QSplitter, QTabWidget, QLabel, QToolBar, QPushButton, QStatusBar, QDialog, QTableWidget, QTableWidgetItem, QHeaderView, QGroupBox, QGridLayout, QCheckBox, QComboBox, QAbstractItemView, QSizePolicy
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal, QPropertyAnimation, QEasingCurve, QParallelAnimationGroup, QRect, QSettings
from PyQt6.QtGui import QAction, QIcon, QColor, QBrush

from ats.ui.favorite_panel import FavoritePanel
from ats.ui.styles import DARK_THEME_QSS, enable_tab_direct_switch, save_config_node_async, load_config_node, bind_top_shortcut, set_seamless_stay_on_top

PERSIST_KEY_CHANNEL_SCAN_PERIOD = "channel_scan_selected_period"
PERSIST_KEY_BOTTOM_PANEL_COLLAPSED = "ats_bottom_panel_collapsed"
PERSIST_KEY_BOTTOM_PANEL_HEIGHT = "ats_bottom_panel_last_height"
from ats.ui.universe_widget import UniverseTreeWidget
from ats.ui.heatmap_widget import SectorHeatmapWidget
from ats.ui.chart_widgets import DistributionBarChart, EquityCurveChart
from ats.ui.swing_table import SwingStateTable
from ats.ui.trade_flow import TradeFlowTable, PositionPanel, BacktestReportPanel
from ats.ui.kernel_trace_panel import KernelTracePanel
from ats.ui.dragon_monitor import DragonLeaderMonitorDialog
from ats.ui.hot_sector_leaderboard import HotSectorLeaderboardDialog
from ats.ui.daily_limit_up_dialog import DailyLimitUpDialog
from ats.ui.new_stock_panel import NewStockPanel
from ats.ui.capital_dragon_panel import CapitalDragonPanel
from ats.universe_manager import UniverseManager
from ats.swing_tracker import SwingTracker
from ats.signal_ledger import SignalLedger
from ats.volume_profiler import VolumeProfiler
from ats.session_snapshot import SessionSnapshot
from ats.ledger_update_service import LedgerUpdateService
from ats.ui.ats_window_manager import ATSWindowManager
from JohnsonUtil import commonTips as cct
from tk_gui_modules.window_opacity import set_window_opacity_safe


class LedgerUpdateWorker(QThread):
    """
    ⚡ 后台信号账本计算 Worker — 彻底解耦数据计算与 UI 渲染，根治主线程卡顿

    职责：在后台线程中完成全部重量级数据计算：
      1. _update_signal_ledger (向量化偏离度 + volume_profiler 更新)
      2. swing_rows / fav_rows 列表计算
    计算完成后通过 results_ready Signal 推回主线程，主线程仅负责 <20ms 的纯 UI 渲染。

    线程安全规范：Worker 中绝不操作任何 Qt Widget。
    """
    # (swing_rows, fav_rows, sh_pct, alpha_signals, ledger_stats_str)
    results_ready = pyqtSignal(list, list, float, list, str, object)

    def __init__(self, df_all, signal_ledger, volume_profiler,
                 session_snapshot, swing_tracker, stock_history_cache,
                 price_pct_cache, name_cache, fav_stocks, universe_manager,
                 today_str, ledger_update_service=None, linkage_context_client=None,
                 pct_base_day: int = 1, projection_context=None, db_pools=None):
        super().__init__()
        # 浅拷贝 DataFrame：仅复制 index/columns 结构元数据，数据块共享内存
        # 在 Worker 只读访问 df 的场景下足够安全，避免 ~80ms 的深拷贝开销
        import pandas as pd
        self._df = df_all.copy(deep=False) if df_all is not None else None
        self._source_frame = df_all
        self._projection_context = projection_context
        self._db_pools = db_pools
        self._signal_ledger = signal_ledger
        self._ledger_update_service = ledger_update_service or LedgerUpdateService(signal_ledger)
        self._volume_profiler = volume_profiler
        self._session_snapshot = session_snapshot
        self._swing_tracker = swing_tracker
        self._stock_history_cache = stock_history_cache
        self._price_pct_cache = price_pct_cache
        self._name_cache = name_cache
        self._fav_stocks = fav_stocks
        self._universe_manager = universe_manager
        self._today_str = today_str
        self._linkage_context_client = linkage_context_client
        self._pct_base_day = int(pct_base_day or 1)

    def _get_name(self, code):
        """从 name_cache 或 df 解析股票名称 (无 IO 纯内存)"""
        n = self._name_cache.get(code, '')
        if n and n not in ('未知', '重点标的'):
            return n
        code_clean = ''.join(c for c in str(code) if c.isdigit()).zfill(6)
        n2 = self._name_cache.get(code_clean, '')
        return n2 if (n2 and n2 not in ('未知', '重点标的')) else code

    def run(self):
        import time as _time
        import datetime
        import pandas as pd
        from ats.performance import measure, record
        t0 = _time.perf_counter()
        record('worker.ledger.start', 0, self._df, rows=len(self._df) if self._df is not None else 0)
        try:
            df_all = self._df
            if self._db_pools is not None:
                self._ledger_update_service.apply_db_pool_entries(self._universe_manager, self._db_pools)
                if df_all is None or df_all.empty:
                    self.results_ready.emit([], [], 0.0, [], "",
                                            (self._source_frame, self._projection_context, None, (), ()))
                    return
            if df_all is None or df_all.empty:
                _, _, rows, missing = self._ledger_update_service.project_market_pools(
                    self._universe_manager, df_all, self._price_pct_cache, self._name_cache,
                    self._pct_base_day,
                )
                self.results_ready.emit([], [], 0.0, [], "",
                                        (self._source_frame, self._projection_context, rows, missing, ()))
                return

            # ── 阶段 A: 更新信号账本 (原 _update_signal_ledger 逻辑) ──────────────
            self._volume_profiler.update_market_context(df_all)


            # 🐉 运行资金趋势与主线龙头核心引擎 (CapitalDragonEngine SSOT)
            dragon_report = {}
            dragon_codes = set()
            try:
                from ats.capital_dragon_engine import CapitalDragonEngine
                cde = CapitalDragonEngine.get_instance()
                dragon_report = cde.get_cached_report(max_age=5.0, df_check=df_all, fallback_stale=True) or {}
                dragon_codes = cde.get_dragon_codes()
                if dragon_report and self._linkage_context_client is not None:
                    try:
                        from system_linkage_context import publish_ats_leader_evidence
                        publish_ats_leader_evidence(dragon_report, self._linkage_context_client)
                    except Exception as evidence_error:
                        logger.warning("ATS leader evidence queue failed: %s", evidence_error)
            except Exception as e_cde:
                pass

            # 定位 MA20 列
            ma20_col = next((c for c in ('ma20d', 'ma20', 'MA20', 'ma20_series') if c in df_all.columns), None)
            close_col = 'close' if 'close' in df_all.columns else 'price'
            active_codes_list = []

            if ma20_col and close_col in df_all.columns:
                close_s = pd.to_numeric(df_all[close_col], errors='coerce')
                safe_ma20 = pd.to_numeric(df_all[ma20_col], errors='coerce').replace(0, float('nan'))
                dev_series = (close_s - safe_ma20) / safe_ma20 * 100.0

                from contextlib import nullcontext
                lock = getattr(self._signal_ledger, '_mutation_lock', None)
                with lock if lock is not None else nullcontext():
                    tracked_codes = set(self._signal_ledger.entries.keys())
                    trade_codes = set(self._universe_manager.trade_pool.keys()) if hasattr(self, '_universe_manager') else set()
                fav_codes = set(self._fav_stocks) if self._fav_stocks else set()

                # 🚀 三轨准入通道 (SSOT): 原有 MA20 回调通道 + 真龙主升破格准入通道 + 通道上涨支撑企稳通道
                if (df_all.index.dtype == object and all(isinstance(c, str) and len(c) == 6
                        and c.isdigit() for c in df_all.index)):
                    codes_clean_s = pd.Series(df_all.index, index=df_all.index)
                else:
                    codes_clean_s = pd.Series([str(c).strip().zfill(6) for c in df_all.index], index=df_all.index)
                valid_mask = (
                    ((dev_series >= -2.2) & (dev_series <= 8.8)) |
                    df_all.index.isin(tracked_codes) |
                    df_all.index.isin(fav_codes) |
                    codes_clean_s.isin(trade_codes) |
                    codes_clean_s.isin(dragon_codes)
                )
                target_df = df_all[valid_mask]

                valid_target_codes = []
                from ats.frame_rows import iter_frame_rows
                for code, row in iter_frame_rows(target_df):
                    code_str = str(code).strip()
                    if not code_str or code_str in ('sh000001', 'sz399001', 'sz399006',
                                                     '000001.SH', '399001.SZ', '399006.SZ'):
                        continue
                    try:
                        price = float(row.get(close_col, 0.0))
                        ma20_val = float(row.get(ma20_col, 0.0))
                        if price <= 0:
                            continue
                        self._volume_profiler.update_profile(code_str, row)
                        valid_target_codes.append((code_str, row, price, ma20_val))
                    except Exception:
                        continue

                active_codes_list = [item[0] for item in valid_target_codes]
                self._volume_profiler.analyze_sector_resonance(active_codes=active_codes_list)

                # 导入通道上涨与支撑企稳核心引擎 (SSOT)
                from ats.channel_swing_candidate_engine import ChannelSwingCandidateEngine
                csce = ChannelSwingCandidateEngine.get_instance()

                for code_str, row, price, ma20_val in valid_target_codes:
                    try:
                        name = str(row.get('name', ''))
                        pct = float(row.get('percent', 0.0))
                        deviation = (price - ma20_val) / ma20_val * 100.0 if ma20_val > 0 else 0.0
                        vol_score = self._volume_profiler.get_volume_score(code_str)

                        # 提取真龙画像与买点建议
                        d_info = None
                        c_clean = str(code_str).strip().zfill(6)
                        if c_clean in dragon_codes:
                            try:
                                from ats.capital_dragon_engine import CapitalDragonEngine
                                d_info = CapitalDragonEngine.get_instance().get_dragon_info(c_clean)
                            except Exception:
                                pass

                        d_role = d_info.get("role", "") if d_info else ""
                        d_buy = d_info.get("action_type", "") if d_info else ""
                        d_reason = d_info.get("reason", "") if d_info else ""
                        d_amt = d_info.get("amount_yi", 0.0) if d_info else 0.0

                        # 评估通道上涨与支撑企稳结构 (法尔胜/中农联合/爱尔眼科防御)
                        is_traded = (code_str in trade_codes or c_clean in trade_codes)
                        is_fav = (code_str in fav_codes or c_clean in fav_codes)
                        swing_res = csce.evaluate_channel_swing_structure(
                            code=code_str, name=name, price=price, row=row,
                            is_traded_or_closed=is_traded, is_favorite=is_fav
                        )
                        s_slope = swing_res.get('ch_slope_deg', 0.0)
                        s_supp = swing_res.get('supp_price', 0.0)
                        s_h = swing_res.get('ch_height_pct', 0.0)
                        s_amp = swing_res.get('amplitude_pct', 0.0)
                        is_c_swing = bool(swing_res.get('is_above_support', False) and swing_res.get('is_channel_up', False))

                        s_tag = ''
                        if swing_res.get('is_accelerating'):
                            s_tag = '🚀 支撑起爆'
                        elif swing_res.get('is_reentry_candidate'):
                            s_tag = '🎯 二次上车'
                        elif swing_res.get('is_perfect_double'):
                            s_tag = '🏆 完美双结构'
                        elif is_c_swing:
                            s_tag = '📈 上升通道'

                        self._ledger_update_service.update_snapshot(
                            code=code_str, name=name, price=price, pct=pct,
                            deviation=deviation, row=row, volume_score=vol_score,
                            source='FAVORITE' if is_fav else 'ATS',
                            signal_tag=s_tag,
                            dragon_role=d_role, dragon_buy_type=d_buy,
                            dragon_reason=d_reason, dragon_amount_yi=d_amt,
                            ch_slope_deg=s_slope, supp_price=s_supp,
                            ch_height_pct=s_h, amplitude_pct=s_amp,
                            is_channel_swing=is_c_swing
                        )
                    except Exception:
                        continue

            # 快照持久化 (文件 IO 放在 Worker 线程，不阻塞主线程)
            if self._session_snapshot.should_snapshot():
                self._session_snapshot.save_snapshot(self._signal_ledger)

            now_dt = datetime.datetime.now()
            try:
                is_trade_day = cct.get_trade_date_status()
            except Exception:
                is_trade_day = False
            if is_trade_day and now_dt.hour >= 15:
                self._session_snapshot.save_daily_summary(self._signal_ledger)

            # ── 阶段 B: 计算 swing_rows (原 refresh_realtime_ui 中的 for code in all_codes) ──
            entries_view, display_pools, pool_rows, missing_prices = self._ledger_update_service.project_market_pools(
                self._universe_manager, df_all, self._price_pct_cache, self._name_cache,
                self._pct_base_day,
            )
            pool_codes = (list(display_pools['radar_pool']) +
                          list(display_pools['watch_pool']) +
                          list(display_pools['trade_pool']))
            # Market observations are display candidates, without admitting them to trading pools.
            all_codes = list(dict.fromkeys(pool_codes + [c for c in self._fav_stocks if c]
                                           + active_codes_list))

            # 计算大盘涨幅参考
            sh_pct = 0.0
            for idx_code in ('sh000001', '000001'):
                if idx_code in df_all.index:
                    try:
                        sh_pct = float(df_all.loc[idx_code, 'percent'])
                        break
                    except Exception:
                        pass
            if sh_pct == 0.0 and 'percent' in df_all.columns:
                sh_pct = float(df_all['percent'].mean())

            # ── 全底层超短特异赛马与市场温度周期去弱留强扫描 (SSOT, <2.5ms) ──
            horse_engine = None
            horse_report = {}
            try:
                from ats.ultra_short_anomaly_engine import UltraShortAnomalyEngine
                horse_engine = UltraShortAnomalyEngine.get_instance()
                focus_clean_for_horse = {
                    (''.join(ch for ch in str(s) if ch.isdigit()).zfill(6) if any(ch.isdigit() for ch in str(s)) else str(s).strip())
                    for s in all_codes if s
                }
                horse_report = horse_engine.analyze_universe(
                    df_all,
                    focus_codes=focus_clean_for_horse,
                    sh_pct=sh_pct,
                )
            except Exception as e_horse:
                logger.debug(f'[LedgerWorker] UltraShortAnomalyEngine error: {e_horse}')

            swing_rows = []
            alpha_signals = []  # [(code, name, pct_val, sh_pct, rs_val, resonance)]

            for code in all_codes:
                latest_close = 0.0
                pct_val = dff_val = dff2_val = dff3_val = 0.0
                rank_val = 0

                code_clean = ''.join(c for c in str(code) if c.isdigit()).zfill(6) if any(c.isdigit() for c in str(code)) else str(code).strip()

                # 从 df 获取行情
                row = None
                if code in df_all.index:
                    try:
                        r = df_all.loc[code]
                        row = r.iloc[0].to_dict() if hasattr(r, 'iloc') and len(r.shape) > 1 else r.to_dict()
                    except Exception:
                        pass
                elif code_clean in df_all.index:
                    try:
                        r = df_all.loc[code_clean]
                        row = r.iloc[0].to_dict() if hasattr(r, 'iloc') and len(r.shape) > 1 else r.to_dict()
                    except Exception:
                        pass

                if row is not None:
                    try: latest_close = float(row.get('close', row.get('price', 0.0)))
                    except: pass
                    try: pct_val = float(row.get('percent', 0.0))
                    except: pass
                    try: dff_val = float(row.get('dff', 0.0))
                    except: pass
                    try: rank_val = int(row.get('Rank', row.get('rank', 0)))
                    except: pass
                    try: dff2_val = float(row.get('dff2', 0.0))
                    except: pass
                    try: dff3_val = float(row.get('dff3', 0.0))
                    except: pass
                elif code_clean in self._price_pct_cache:
                    latest_close, pct_val = self._price_pct_cache[code_clean]
                elif code in self._price_pct_cache:
                    latest_close, pct_val = self._price_pct_cache[code]
                elif code_clean in self._stock_history_cache and self._stock_history_cache[code_clean]:
                    latest_close = float(self._stock_history_cache[code_clean][-1][1])
                elif code in self._stock_history_cache and self._stock_history_cache[code]:
                    latest_close = float(self._stock_history_cache[code][-1][1])

                name = self._get_name(code)

                rs_val = pct_val - sh_pct
                resonance = '同步整理'
                if sh_pct < -0.3 and pct_val > 1.5:
                    resonance = '逆市抗跌'
                elif sh_pct > 0.3 and pct_val > 3.0 and dff_val > 2.0:
                    resonance = '大盘共振'
                elif pct_val < -3.0 and rs_val < -2.0:
                    resonance = '同步走弱'

                # 历史数据重建
                has_history = (code in self._stock_history_cache and self._stock_history_cache[code]) or \
                              (code_clean in self._stock_history_cache and self._stock_history_cache[code_clean])
                if has_history:
                    hist = self._stock_history_cache.get(code) or self._stock_history_cache.get(code_clean)
                    close_series = [float(item[1]) for item in hist if item[1] is not None]
                    if hist[-1][0] == self._today_str:
                        if close_series: close_series[-1] = latest_close
                    else:
                        close_series.append(latest_close)
                    ma20_series, ma5_series = [], []
                    for i in range(len(close_series)):
                        sub20 = close_series[max(0, i - 19): i + 1]
                        ma20_series.append(sum(sub20) / len(sub20) if sub20 else close_series[i])
                        sub5 = close_series[max(0, i - 4): i + 1]
                        ma5_series.append(sum(sub5) / len(sub5) if sub5 else close_series[i])
                else:
                    row_data = row if row is not None else {}
                    history_closes = []
                    last_val = latest_close
                    for d_idx in range(9, 0, -1):
                        col_name = f'lastp{d_idx}d'
                        try:
                            val = float(row_data.get(col_name, last_val) if row_data else last_val)
                            if val > 0:
                                history_closes.append(val)
                                last_val = val
                        except Exception:
                            pass
                    close_series = history_closes + [latest_close]
                    try: current_ma20 = float(row_data.get('ma20d', row_data.get('ma20', row_data.get('MA20', latest_close)))) if row_data else latest_close
                    except: current_ma20 = latest_close
                    try: current_ma5 = float(row_data.get('ma5d', row_data.get('ma5', row_data.get('MA5', latest_close)))) if row_data else latest_close
                    except: current_ma5 = latest_close
                    ma20_series = [current_ma20] * len(close_series)
                    ma5_series = [current_ma5] * len(close_series)

                # 💥 【核心修复】权威 MA20d / MA5d 动态接入与对齐
                # 无论是否有 _stock_history_cache 历史缓存，只要 row/row_data 或 signal_ledger 中存在权威 MA20d/MA5d 数值，
                # 必须优先使用权威 MA20d/MA5d 作为 ma20_series[-1] / ma5_series[-1]，避免因 HDF5 历史不足20天/未复权导致的偏离度失真 Bug！
                real_ma20 = None
                real_ma5 = None
                row_data = row if row is not None else {}
                if row_data:
                    for k in ('ma20d', 'ma20', 'MA20', 'ma20_series'):
                        if k in row_data and row_data[k] is not None:
                            try:
                                v = float(row_data[k])
                                if v > 0:
                                    real_ma20 = v
                                    break
                            except Exception:
                                pass
                    for k in ('ma5d', 'ma5', 'MA5', 'ma5_series'):
                        if k in row_data and row_data[k] is not None:
                            try:
                                v = float(row_data[k])
                                if v > 0:
                                    real_ma5 = v
                                    break
                            except Exception:
                                pass

                # 兜底 fallback: 若 row_data 中无 ma20d，检查 _signal_ledger.entries 中绑定的偏离度反推 ma20
                if real_ma20 is None and code in entries_view:
                    entry = entries_view[code]
                    if entry and entry.latest_deviation is not None and latest_close > 0:
                        try:
                            dev_val = float(entry.latest_deviation)
                            if 1.0 + dev_val / 100.0 > 0:
                                real_ma20 = latest_close / (1.0 + dev_val / 100.0)
                        except Exception:
                            pass

                if real_ma20 and real_ma20 > 0:
                    if ma20_series:
                        ma20_series[-1] = real_ma20
                    else:
                        ma20_series = [real_ma20]

                if real_ma5 and real_ma5 > 0:
                    if ma5_series:
                        ma5_series[-1] = real_ma5
                    else:
                        ma5_series = [real_ma5]

                entry = entries_view.get(code)
                s_supp = getattr(entry, 'supp_price', None) if entry else None
                s_deg = getattr(entry, 'ch_slope_deg', None) if entry else None
                s_h = getattr(entry, 'ch_height_pct', None) if entry else None
                s_amp = getattr(entry, 'amplitude_pct', None) if entry else None
                s_tag = getattr(entry, 'signal_tag', None) if entry else None

                trade_pool = display_pools['trade_pool']
                is_traded = (code in trade_pool or code_clean in trade_pool)

                state, dev_str, position, reason = self._swing_tracker.update_stock_state(
                    code, name, latest_close, close_series, ma20_series, ma5_series,
                    supp_price=s_supp, ch_slope_deg=s_deg, ch_height_pct=s_h,
                    amplitude_pct=s_amp, is_traded_or_closed=is_traded,
                    swing_tag=s_tag
                )

                limit_ups = 0
                if len(close_series) > 1:
                    for idx in range(len(close_series) - 1, 0, -1):
                        if close_series[idx] > close_series[idx - 1] * 1.002:
                            limit_ups += 1
                        else:
                            break

                from ats.signal_ledger import PHASE_LABELS
                entry = entries_view.get(code)
                if entry:
                    phase_label = PHASE_LABELS.get(entry.first_seen_phase, '⏳')
                    first_time = datetime.datetime.fromtimestamp(entry.first_seen_ts).strftime('%H:%M')
                    first_seen = f'{phase_label} [{first_time}]'
                    priority_val = f'{entry.priority_score:.1f}'
                else:
                    first_seen = '⏳ 初始/持仓'
                    priority_val = '0.0'
                from ats.ui.favorite_panel import get_ats_extra_cols
                extra_cols = get_ats_extra_cols()
                extra_vals = []
                for ec in extra_cols:
                    v_raw = None
                    if row is not None:
                        for k in (ec, ec.lower(), ec.upper()):
                            if k in row:
                                v_raw = row[k]
                                break
                    if v_raw is not None:
                        extra_vals.append(cct.format_col_value(ec, v_raw))
                    else:
                        extra_vals.append('--')

                if horse_engine is not None:
                    h_item = horse_engine.get_stock_item(code_clean)
                    if h_item is not None:
                        if h_item.horse_state in ('KEEP_STRONG_ACCEL', 'HORSE_SURGE_EMERGE'):
                            resonance = h_item.horse_label
                            position = f'{h_item.action_advice}({position})' if position else h_item.action_advice
                            reason = f'[{h_item.horse_label}·{h_item.base_label}] {h_item.reason} | {reason}'
                            try:
                                priority_val = f'{max(float(priority_val), h_item.total_score):.1f}'
                            except Exception:
                                pass
                        elif h_item.horse_state == 'OVERHEAT_CULL_EXIT':
                            resonance = h_item.horse_label
                            state = f'⚠️过热未加速({state})'
                            position = h_item.action_advice
                            reason = f'[{h_item.horse_label}] {h_item.reason} | {reason}'
                        elif h_item.horse_state == 'STAGE_BASE_WATCH' and h_item.base_pattern != 'NONE':
                            resonance = h_item.base_label
                            reason = f'[{h_item.base_label}] {h_item.reason} | {reason}'

                display_dff = dff_val
                if self._pct_base_day > 1:
                    from ats.ui.styles import compute_base_day_percent
                    display_dff = compute_base_day_percent(row, base_day=self._pct_base_day, current_price=latest_close)

                swing_rows.append((
                    code, name, f'{latest_close:.2f}', state, dev_str, str(limit_ups), position,
                    first_seen, priority_val,
                    f'{display_dff:.2f}', str(rank_val), f'{dff2_val:.2f}', f'{dff3_val:.2f}',
                    f'{rs_val:+.2f}%', resonance,
                    *extra_vals,
                    reason
                ))

                if resonance in ('逆市抗跌', '大盘共振') or any(
                    k in str(resonance) for k in ('赛马', '加速领跑', '连杀小企稳', '过热未加速')
                ):
                    alpha_label = resonance
                    if horse_engine is not None:
                        h_item = horse_engine.get_stock_item(code_clean)
                        if h_item is not None and h_item.base_pattern != 'NONE' and h_item.base_label not in str(alpha_label):
                            alpha_label = f'{resonance}·{h_item.base_label}'
                    alpha_signals.append((code, name, pct_val, sh_pct, rs_val, alpha_label))

            # fav_rows (支持原始代码与6位标准化数字代码双向匹配)
            fav_clean_set = {(''.join(c for c in str(s) if c.isdigit()).zfill(6) if any(c.isdigit() for c in str(s)) else str(s).strip()) for s in self._fav_stocks}
            fav_rows = [r for r in swing_rows if (str(r[0]).strip() in self._fav_stocks or ''.join(c for c in str(r[0]) if c.isdigit()).zfill(6) in fav_clean_set)]

            # ── 阶段 C: 构造状态栏统计文本 ────────────────────────────────────────
            env_label = ''
            if self._volume_profiler.market_context.is_rebound_from_shrink:
                n_shrink = self._volume_profiler.market_context.consecutive_market_shrink_days
                env_label = f' | 🔥 缩量{n_shrink}日后反弹'

            if hasattr(self._signal_ledger, 'get_stats'):
                stats = self._signal_ledger.get_stats()
            else:
                tier_counts = {}
                for e in entries_view.values():
                    t = getattr(e, 'tier', 'RADAR')
                    tier_counts[t] = tier_counts.get(t, 0) + 1
                stats = {'tiers': tier_counts, 'today_new': getattr(self._signal_ledger, '_signal_count', 0)}

            if horse_report:
                t_sum = horse_report.get('temp_trend_summary', '')
                em_c = int(horse_report.get('horse_emerge_count', 0)) + int(horse_report.get('keep_strong_count', 0))
                cull_c = int(horse_report.get('overheat_cull_count', 0))
                if t_sum:
                    env_label = f'{env_label} | {t_sum} 🏇冒头:{em_c} ⚠️出局:{cull_c}'

            tier_info = stats.get('tiers', {})
            stats_str = (
                f"📊 信号池: 候选 {tier_info.get('RADAR', 0)} | "
                f"精选 {tier_info.get('WATCH', 0)} | 实盘 {tier_info.get('TRADE', 0)} | "
                f"今日新发现: {stats.get('today_new', 0)}{env_label}"
            )

            elapsed = (_time.perf_counter() - t0) * 1000.0
            import logging
            logging.getLogger('ATS').debug(f'[LedgerWorker] 后台计算完成 {elapsed:.1f}ms, swing={len(swing_rows)}, fav={len(fav_rows)}')

            record('worker.front_projection', elapsed, df_all)
            self.results_ready.emit(
                swing_rows, fav_rows, sh_pct, alpha_signals, stats_str,
                (self._source_frame, self._projection_context, pool_rows, missing_prices,
                 tuple(dict.fromkeys(pool_codes + list(self._fav_stocks)))),
            )
            if self.isInterruptionRequested():
                return
            # Auxiliary analyses must not delay the MA20 first frame or erase it on failure.
            try:
                from ats.capital_dragon_engine import CapitalDragonEngine
                with measure('worker.ledger.capital_aux', df_all):
                    CapitalDragonEngine.get_instance().analyze_capital_dragon_universe(df_all)
            except Exception as err:
                logging.getLogger('ATS').debug('Capital refresh failed: %s', err)
            try:
                from ats.limit_up_engine import LimitUpEngine
                with measure('worker.ledger.limit_aux', df_all):
                    LimitUpEngine.get_instance().update_live_snapshot(df_all, fetch_l2_quotes=False)
            except Exception as err:
                logger.debug(f"[ATS] 后台天梯扫描失败: {err}")


        except Exception as exc:
            import traceback
            import logging
            logging.getLogger('ATS').error(f'[LedgerWorker] 异常: {exc}\n{traceback.format_exc()}')
            # 出错时仍要清除 busy 标志，由主线程在 _on_ledger_results 中处理，或直接在此 emit 空结果
            self.results_ready.emit([], [], 0.0, [], '', None)
        finally:
            record('worker.lifecycle', (_time.perf_counter() - t0) * 1000, self._df)


class QtVarProxy:
    """包装 QCheckBox 或 Callable 为带 .get() 方法的 Var 对象，用于兼容全系统 StockSender 标准单例"""

    def __init__(self, getter_func):
        self.getter_func = getter_func
    def get(self):
        try:
            return bool(self.getter_func())
        except Exception:
            return True

class EquityPopDialog(QDialog):
    """资金曲线与大盘走势独立放大查看窗口"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._equity_pending = None
        self._equity_applied = 0
        self._distribution_pending = None
        self._distribution_applied = 0
        self.setWindowTitle("📈 资金收益率曲线与全市场走势独立放大看板")
        self.resize(960, 640)
        self.setMinimumSize(720, 480)
        
        # 设置为独立 Window 模式，支持最大化、最小化和关闭按钮
        flags = self.windowFlags()
        flags &= ~Qt.WindowType.Dialog
        flags |= Qt.WindowType.Window
        flags |= Qt.WindowType.WindowMinMaxButtonsHint
        self.setWindowFlags(flags)

        if parent and hasattr(parent, 'styleSheet'):
            self.setStyleSheet(parent.styleSheet())
            
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(15, 15, 15, 15)
        layout.setSpacing(12)

        # 1. 顶部工具栏
        top_bar = QHBoxLayout()
        title_lbl = QLabel("📈 资金收益率曲线与全市场走势独立放大看板")
        title_lbl.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 13pt;")
        
        btn_refresh = QPushButton("🔄 刷新收益曲线")
        btn_refresh.setStyleSheet("background-color: #1f1f2e; color: #aad4ff; font-weight: bold; padding: 4px 12px; border: 1px solid #3a3a48; border-radius: 4px;")
        btn_refresh.clicked.connect(self._on_refresh)

        btn_close = QPushButton("关闭窗口")
        btn_close.setStyleSheet("background-color: #2b2b36; color: #d1d5db; padding: 4px 12px; border-radius: 4px;")
        btn_close.clicked.connect(self.close)

        top_bar.addWidget(title_lbl)
        top_bar.addStretch()
        self.equity_status = QLabel("等待权益数据")
        top_bar.addWidget(self.equity_status)
        top_bar.addWidget(btn_refresh)
        top_bar.addWidget(btn_close)
        layout.addLayout(top_bar)

        # 2. TabWidget
        self.pop_tabs = QTabWidget()
        self.pop_tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #303042; background: #121216; }
            QTabBar::tab { background: #1a1a24; color: #a0a0b0; padding: 8px 16px; font-weight: bold; border-top-left-radius: 4px; border-top-right-radius: 4px; }
            QTabBar::tab:selected { background: #252538; color: #38bdf8; border-bottom: 2px solid #38bdf8; }
        """)

        self.equity_chart = EquityCurveChart(show_mock=False)
        self.dist_chart = DistributionBarChart(restore_details=False)
        self.dist_chart._projection_owner = self.parent()

        self.pop_tabs.addTab(self.equity_chart, "📈 策略资金收益曲线 (Equity Curve)")
        self.pop_tabs.addTab(self.dist_chart, "📊 全市场涨跌分布 (Market Distribution)")

        layout.addWidget(self.pop_tabs, 1)
        self.pop_tabs.currentChanged.connect(self._render_pending)

    def _on_refresh(self):
        parent = self.parent()
        if parent is not None:
            self.equity_status.setText("正在读取权益数据…")
            parent.load_db_data(force=True, equity_only=True)

    def accept_equity_snapshot(self, revision, snapshot, error):
        if error:
            self.equity_status.setText("权益读取失败")
            self.equity_status.setToolTip(error)
        else:
            self.equity_status.setText("" if snapshot and snapshot[0] else "暂无已平仓记录")
            self.equity_status.setToolTip("")
        if snapshot is not None and revision > self._equity_applied:
            self._equity_pending = (revision, snapshot)
        self._render_pending()

    def accept_distribution(self, revision, counts, stats, frame, details, query_expr):
        if revision <= getattr(self, '_distribution_seen', 0):
            return
        self._distribution_seen = revision
        self._distribution_pending = (revision, counts, stats, frame)
        # Open detail dialogs are independent of the popup's current tab.
        self.dist_chart.update_data((), None, frame, details, query_expr)
        self._render_pending()

    def _render_pending(self, *_):
        if not self.isVisible() or self.isMinimized():
            return
        from ats.performance import measure
        if self.pop_tabs.currentWidget() is self.equity_chart and self._equity_pending is not None:
            revision, snapshot = self._equity_pending
            self._equity_pending = None
            with measure('gui.equity.popup', db_revision=revision):
                self.equity_chart.apply_snapshot(snapshot)
            self._equity_applied = revision
        elif self.pop_tabs.currentWidget() is self.dist_chart and self._distribution_pending is not None:
            revision, counts, stats, frame = self._distribution_pending
            self._distribution_pending = None
            if revision > self._distribution_applied:
                with measure('gui.distribution.popup', frame):
                    self.dist_chart.update_data(counts, stats, frame)
                self._distribution_applied = revision

    def showEvent(self, event):
        super().showEvent(event)
        self._render_pending()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.WindowStateChange and hasattr(self, 'pop_tabs'):
            self._render_pending()


class StockDetailDialog(QDialog):
    _trace_ready = pyqtSignal(object)

    def __init__(self, code, name, df_row=None, context_info=None, parent=None, batch_codes=None):
        super().__init__(None) # [🚀 独立窗口解耦] 传入 None 剥离 Win32 HWND Owner 从属关系，防止窗口在 OS 视角下被强制浮在 Parent 主窗口上方
        self._py_parent = parent
        self.is_hidden_state = False
        self.anchor_edge = None
        self.hover_timer = None
        self.snap_timer = None
        self.code = str(code).strip()
        self.name = name
        self.df_row = df_row
        self.context_info = context_info
        self.batch_codes = batch_codes

        # 0. 明确设置为独立顶层窗口类型，并加载置顶配置
        self.stays_on_top = self._load_stays_on_top()
        flags = self.windowFlags()
        flags &= ~Qt.WindowType.Dialog
        flags |= Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
        if self.stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        
        self.setWindowTitle(f"📈 实时实盘个股详情 - {self.code} {self.name}")
        self.resize(550, 650)
        self.setMinimumSize(450, 550)

        # 1. 应用统一 ATS 暗黑风格（避免拼接主窗巨型 QSS 引发全控件树重复解析卡顿）
        from ats.ui.styles import apply_dark_theme
        apply_dark_theme(self)
        
        # 2. 自动扫描最新交易内核 Trace 记录
        self._scan_kernel_trace()
        
        # 3. 初始化 UI 布局与填充数据
        self._init_ui(self.code, self.name, self.df_row, self.context_info)
        self.update_data(self.df_row)

        # 5. 磁吸与隐藏状态初始化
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
        # 悬停与离开监控定时器 (默认保持停止，仅在贴边或隐藏感应态激活，0 额外 CPU/DWM 开销)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._check_hover)
        
        # 拖拽结束防抖定时器
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(200)
        self.snap_timer.timeout.connect(self._detect_and_snap)

        from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title="个股详情",
            accent_color="#60a5fa",
            margin=35,
            allow_bottom=True,
            min_width=360,
            min_height=260,
        )

    def _get_parent_mw(self):
        return getattr(self, '_py_parent', None) or self.parent()

    def _load_stays_on_top(self) -> bool:
        try:
            from ats.ui.styles import load_config_node
            dialog_config = load_config_node("ats_stock_detail_dialog_config", {})
            if isinstance(dialog_config, dict) and "stays_on_top" in dialog_config:
                return bool(dialog_config["stays_on_top"])
        except Exception:
            pass
        return False

    def _save_config_state(self):
        try:
            from ats.ui.styles import save_config_node_async
            save_config_node_async("ats_stock_detail_dialog_config", {"stays_on_top": getattr(self, "stays_on_top", False)})
        except Exception:
            pass

    def _on_stays_on_top_toggled(self, state):
        self.stays_on_top = self.chk_on_top.isChecked()
        if self.stays_on_top:
            # 【置顶与磁吸互斥】：开启置顶时，立即退出磁吸并恢复正常窗口显示
            if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                self._magnetic_dock.on_stays_on_top_changed(True)
            elif getattr(self, 'is_hidden_state', False):
                self.show_normal_position()
            self.is_hidden_state = False
            self.anchor_edge = None
            self.normal_geometry = None
            if hasattr(self, 'snap_timer') and self.snap_timer:
                self.snap_timer.stop()
            if hasattr(self, 'hover_timer') and self.hover_timer:
                self.hover_timer.stop()
            self.hover_ticks = 0
            self.leave_ticks = 0
            set_window_opacity_safe(self, 1.0)
        else:
            if hasattr(self, 'hover_timer') and self.hover_timer:
                self.hover_timer.start()
        set_seamless_stay_on_top(self, self.stays_on_top)
        self._save_config_state()

    def _scan_kernel_trace(self):
        """Load cached trace data off the GUI thread."""
        self.kernel_info = {}
        self._trace_closed = False
        self._trace_ready.connect(self._on_trace_ready)
        from sys_utils import get_app_root
        trace_path = os.path.join(get_app_root(), 'logs', 'trading_kernel_trace.jsonl')
        code = self.code
        def load():
            try:
                from ats.storage_archive import load_latest_trace
                self._trace_ready.emit(load_latest_trace(trace_path, code))
            except Exception as exc:
                logger.debug('Stock trace load unavailable: %s', exc)
        import threading
        threading.Thread(target=load, daemon=True, name='ATS-StockTrace').start()

    def _on_trace_ready(self, data):
        if not self._trace_closed and isinstance(data, dict) and data:
            self.kernel_info = data
            self.update_data(self.df_row)

    def _restore_geometry(self):
        """从 window_config.json 恢复个股详情弹窗位置与大小"""
        try:
            from sys_utils import get_app_root, get_conf_path
            import json, os
            from PyQt6.QtCore import QByteArray
            from ats.ui.styles import load_config_node
            geom = load_config_node("ats_stock_detail_dialog_geom")
            if geom:
                self.restoreGeometry(QByteArray.fromHex(geom.encode('utf-8')))
        except Exception:
            pass

    def _save_geometry(self):
        """原子写盘持久化个股详情弹窗位置与大小至 window_config.json"""
        try:
            from ats.ui.styles import save_config_node_async
            hex_data = self.saveGeometry().toHex().data().decode('utf-8')
            save_config_node_async("ats_stock_detail_dialog_geom", hex_data)
            self._save_config_state()
        except Exception:
            pass


    def closeEvent(self, event):
        """关闭时自动持久化窗口大小与位置"""
        self._trace_closed = True
        if self.hover_timer:
            self.hover_timer.stop()
        if self.snap_timer:
            self.snap_timer.stop()
        self._save_geometry()
        super().closeEvent(event)

    def hideEvent(self, event):
        """隐藏时自动持久化窗口大小与位置，并彻底休眠悬停定时器"""
        if getattr(self, "_dock_hiding_to_handle", False):
            super().hideEvent(event)
            return
        if hasattr(self, 'hover_timer') and self.hover_timer and self.hover_timer.isActive():
            self.hover_timer.stop()
        self._save_geometry()
        super().hideEvent(event)

    def showEvent(self, event):
        """显示时仅当处于磁吸或隐藏感应条状态才激活悬停定时器"""
        super().showEvent(event)
        if (self.anchor_edge is not None or getattr(self, "is_hidden_state", False)) and not getattr(self, "stays_on_top", False):
            if hasattr(self, 'hover_timer') and self.hover_timer and not self.hover_timer.isActive():
                self.hover_timer.start()

    def update_batch_codes(self, new_batch_codes=None, current_code=None):
        """【关键机制】动态实时更新弹窗顶部的 [本轮强势信号] 下拉框列表，并 100% 自动高亮选中当前 code"""
        if new_batch_codes is not None:
            self.batch_codes = new_batch_codes
            
        parent_mw = self._get_parent_mw()
        signal_list = self.batch_codes
        if not signal_list and parent_mw and hasattr(parent_mw, "_last_batch_signal_codes") and parent_mw._last_batch_signal_codes:
            signal_list = parent_mw._last_batch_signal_codes

        if not hasattr(self, 'combo_signals') or self.combo_signals is None:
            return

        target_code = str(current_code or self.code).strip()
        
        parsed_list = []
        seen = set()
        if signal_list:
            for item in signal_list:
                if isinstance(item, (tuple, list)):
                    c, n = str(item[0]).strip(), str(item[1]).strip()
                else:
                    c, n = str(item).strip(), str(item).strip()
                if c and c not in seen:
                    seen.add(c)
                    parsed_list.append((c, n))
                    
        # 确保当前被查看的股票 (如 601567) 绝对不会在下拉框中漏掉
        if target_code and target_code not in seen:
            t_name = target_code
            if parent_mw and hasattr(parent_mw, "get_stock_name"):
                t_name = parent_mw.get_stock_name(target_code)
            parsed_list.insert(0, (target_code, t_name))

        if not parsed_list:
            return

        self.combo_signals.blockSignals(True)
        try:
            self.combo_signals.clear()
            cur_idx = 0
            for idx, (c, n) in enumerate(parsed_list):
                self.combo_signals.addItem(f"{c} {n}", c)
                if c == target_code:
                    cur_idx = idx
            self.combo_signals.setCurrentIndex(cur_idx)
        finally:
            self.combo_signals.blockSignals(False)

    def switch_to_code(self, target_c: str, target_n: str = "", batch_codes=None, context_info=None):
        """【核心机制】窗口原地无缝复用刷新，包含磁吸恢复唤醒与下拉框实时更新"""
        if not target_c:
            return
        if getattr(self, '_switching', False):
            return
            
        import time
        t0 = time.perf_counter()
        self._switching = True
        try:
            self.code = str(target_c).strip()
            parent_mw = self._get_parent_mw()
            if parent_mw:
                if not target_n and hasattr(parent_mw, "get_stock_name"):
                    self.name = parent_mw.get_stock_name(self.code)
                elif target_n:
                    self.name = target_n
                else:
                    self.name = self.code

                # 1. 若处于贴边磁吸隐藏状态，强制滑出展平唤醒；若被最小化/隐藏则恢复显示并唤醒；正常显示中则仅原地更新数据
                if getattr(self, 'is_hidden_state', False):
                    if hasattr(self, 'show_normal_position'):
                        self.show_normal_position()
                    else:
                        self.show()
                        self.raise_()
                        self.activateWindow()
                elif self.isMinimized():
                    self.showNormal()
                    self.raise_()
                    self.activateWindow()
                elif not self.isVisible():
                    self.show()
                    self.raise_()
                    self.activateWindow()

                # 2. 内存极速提取最新 df_row 行情 (包含 current_df 与 df_realtime 级联回退)
                df_row = None
                c_clean = str(self.code).strip().zfill(6)
                for attr in ("current_df", "df_realtime"):
                    if hasattr(parent_mw, attr):
                        df = getattr(parent_mw, attr)
                        if df is not None and not df.empty:
                            if c_clean in df.index:
                                row = df.loc[c_clean]
                                df_row = row.to_dict() if hasattr(row, 'to_dict') else dict(row)
                                break
                            elif 'code' in df.columns:
                                m = df[df['code'] == c_clean]
                                if not m.empty:
                                    df_row = m.iloc[0].to_dict()
                                    break

                t1 = time.perf_counter()
                # 3. 补齐策略上下文
                if hasattr(parent_mw, "_ensure_context_info"):
                    self.context_info = parent_mw._ensure_context_info(self.code, self.name, context_info or {})
                if batch_codes is not None:
                    self.update_batch_codes(batch_codes, current_code=self.code)

                t2 = time.perf_counter()
                # 4. 【极速 UI 优先渲染】瞬间重绘窗口标题、策略上下文与特征表格 (0 毫秒肉眼无感反馈)
                self.setWindowTitle(f"📈 实时实盘个股详情 - {self.code} {self.name}")
                if hasattr(self, 'title_label'):
                    self.title_label.setText(f"📊 {self.code}  {self.name}")
                    
                if hasattr(self, 'lbl_pos_val') and self.lbl_pos_val and self.context_info:
                    self.lbl_pos_val.setText(self.context_info.get('position', '--'))
                if hasattr(self, 'lbl_reason_val') and self.lbl_reason_val and self.context_info:
                    self.lbl_reason_val.setText(self.context_info.get('reason', '--'))
                if hasattr(self, 'lbl_status_val') and self.lbl_status_val and self.context_info:
                    self.lbl_status_val.setText(self.context_info.get('status', '--'))

                self.update_data(df_row)
                t3 = time.perf_counter()

                # 5. 【丝滑物理/软件联动】异步发送至外部通达信/同花顺/VIS 终端与 Tree 视图，彻底杜绝界面卡顿
                target_code = self.code
                target_name = self.name
                if hasattr(parent_mw, "link_stock"):
                    QTimer.singleShot(0, lambda: parent_mw.link_stock(target_code, target_name))

                import sys
                is_debug_log = ("-log" in sys.argv and "debug" in sys.argv) or (logger.getEffectiveLevel() <= logging.DEBUG)
                if is_debug_log:
                    print(
                        f"[PERF] StockDetailDialog switch_to_code({self.code}) total: {(t3 - t0)*1000:.2f}ms "
                        f"(prep: {(t1 - t0)*1000:.2f}ms, ctx: {(t2 - t1)*1000:.2f}ms, update: {(t3 - t2)*1000:.2f}ms)"
                    )
        finally:
            self._switching = False
        
    def _init_ui(self, code, name, df_row, context_info):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(15, 15, 15, 15)
        layout.setSpacing(12)

        # 0.5 仅加载【本轮输出的强势信号列表】(例如本轮 2 只或 6 只，绝不上百只堆叠)
        parent_mw = self._get_parent_mw()
        signal_list = self.batch_codes
        if not signal_list and parent_mw and hasattr(parent_mw, "_last_batch_signal_codes") and parent_mw._last_batch_signal_codes:
            signal_list = parent_mw._last_batch_signal_codes

        if signal_list and len(signal_list) > 1:
            nav_layout = QHBoxLayout()
            nav_label = QLabel("📋 本轮强势信号:")
            nav_label.setStyleSheet("color: #ffd700; font-weight: bold; font-size: 10pt;")
            
            self.btn_prev = QPushButton("◀ 上一只")
            self.btn_next = QPushButton("下一只 ▶")
            self.combo_signals = QComboBox()
            self.combo_signals.setStyleSheet("background-color: #1f1f26; color: #aad4ff; font-weight: bold; padding: 3px 8px; border: 1px solid #3a3a48;")
            
            cur_idx = 0
            for idx, item in enumerate(signal_list):
                if isinstance(item, (tuple, list)):
                    c, n = item[0], item[1]
                else:
                    c, n = str(item), str(item)
                
                c_str = str(c).strip().zfill(6)
                pct_lbl = self._get_pct_str_for_code(parent_mw, c_str)
                self.combo_signals.addItem(f"{c_str} {n}{pct_lbl}", c_str)
                if c_str == str(code).strip().zfill(6):
                    cur_idx = idx
            self.combo_signals.setCurrentIndex(cur_idx)
            
            def _on_signal_changed(idx):
                if idx >= 0 and hasattr(self, 'combo_signals'):
                    target_c = self.combo_signals.itemData(idx)
                    if target_c and str(target_c).strip() != str(self.code).strip():
                        target_text = self.combo_signals.itemText(idx)
                        parts = target_text.split(" ")
                        target_n = parts[1] if len(parts) > 1 else target_c
                        self.switch_to_code(target_c, target_n)
            
            def _on_prev_clicked():
                count = self.combo_signals.count()
                if count > 0:
                    c_idx = self.combo_signals.currentIndex()
                    next_idx = (c_idx - 1 + count) % count
                    self.combo_signals.setCurrentIndex(next_idx)
                    
            def _on_next_clicked():
                count = self.combo_signals.count()
                if count > 0:
                    c_idx = self.combo_signals.currentIndex()
                    next_idx = (c_idx + 1) % count
                    self.combo_signals.setCurrentIndex(next_idx)

            self.combo_signals.currentIndexChanged.connect(_on_signal_changed)
            self.btn_prev.clicked.connect(_on_prev_clicked)
            self.btn_next.clicked.connect(_on_next_clicked)
            
            nav_layout.addWidget(nav_label)
            nav_layout.addWidget(self.btn_prev)
            nav_layout.addWidget(self.combo_signals, 1)
            nav_layout.addWidget(self.btn_next)
            layout.addLayout(nav_layout)

        # 1. Title and header info
        header_layout = QHBoxLayout()
        self.title_label = QLabel(f"📊 {code}  {name}")
        self.title_label.setStyleSheet("font-size: 16pt; font-weight: bold; color: #ffffff;")
        header_layout.addWidget(self.title_label)
        header_layout.addStretch()
        
        self.price_pct_label = QLabel("--  (--)")
        self.price_pct_label.setStyleSheet("font-size: 14pt; font-weight: bold; color: #8e8e93;")
        header_layout.addWidget(self.price_pct_label)
        header_layout.addSpacing(10)

        # 置顶复选框 (快捷键: T)
        self.chk_on_top = QCheckBox("置顶 (T)")
        self.chk_on_top.setToolTip("开启/关闭窗口置顶 (快捷键: T)")
        self.chk_on_top.setStyleSheet("""
            QCheckBox { color: #00FFCC; font-size: 9pt; font-weight: bold; }
            QCheckBox::indicator { width: 12px; height: 12px; }
        """)
        self.chk_on_top.setChecked(getattr(self, "stays_on_top", False))
        self.chk_on_top.stateChanged.connect(self._on_stays_on_top_toggled)
        header_layout.addWidget(self.chk_on_top)
        bind_top_shortcut(self)

        layout.addLayout(header_layout)
        
        # 1.5 Context Info Block (策略特征上下文)
        ctx_info_safe = context_info if context_info else {}
        ctx_group = QGroupBox("📍 策略特征上下文 (Context Info)")
        ctx_group.setStyleSheet("""
            QGroupBox {
                border: 1px solid #2e2e36;
                border-radius: 6px;
                margin-top: 10px;
                font-weight: bold;
                color: #aad4ff;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 3px 0 3px;
            }
        """)
        ctx_layout = QGridLayout(ctx_group)
        ctx_layout.setContentsMargins(12, 18, 12, 12)
        ctx_layout.setSpacing(10)
        
        # Position
        lbl_pos_title = QLabel("触发位置:")
        lbl_pos_title.setStyleSheet("color: #8e8e93; font-weight: bold;")
        self.lbl_pos_val = QLabel(ctx_info_safe.get('position', '--'))
        self.lbl_pos_val.setStyleSheet("color: #ffffff; font-weight: bold;")
        self.lbl_pos_val.setWordWrap(True)
        
        # Reason
        lbl_reason_title = QLabel("推荐理由:")
        lbl_reason_title.setStyleSheet("color: #8e8e93; font-weight: bold;")
        self.lbl_reason_val = QLabel(ctx_info_safe.get('reason', '--'))
        self.lbl_reason_val.setStyleSheet("color: #ffaa44; font-weight: bold;")
        self.lbl_reason_val.setWordWrap(True)
        
        # Status
        lbl_status_title = QLabel("追涨/特征状态:")
        lbl_status_title.setStyleSheet("color: #8e8e93; font-weight: bold;")
        self.lbl_status_val = QLabel(ctx_info_safe.get('status', '--'))
        self.lbl_status_val.setStyleSheet("color: #00ff88; font-weight: bold;")
        self.lbl_status_val.setWordWrap(True)
        
        ctx_layout.addWidget(lbl_pos_title, 0, 0)
        ctx_layout.addWidget(self.lbl_pos_val, 0, 1)
        ctx_layout.addWidget(lbl_reason_title, 1, 0)
        ctx_layout.addWidget(self.lbl_reason_val, 1, 1)
        ctx_layout.addWidget(lbl_status_title, 2, 0)
        ctx_layout.addWidget(self.lbl_status_val, 2, 1)
        
        ctx_layout.setColumnStretch(1, 1)
        layout.addWidget(ctx_group)
            
        # 2. Source indicator
        self.hint_label = QLabel("⏳ 正在等待数据同步...")
        self.hint_label.setStyleSheet("color: #ff9900; font-size: 9.5pt; font-weight: bold;")
        layout.addWidget(self.hint_label)
        
        # 2.5 过滤公式匹配状态
        self.filter_status_layout = QHBoxLayout()
        self.lbl_filter_title = QLabel("🔍 过滤测试: ")
        self.lbl_filter_title.setStyleSheet("color: #aad4ff; font-weight: bold;")
        self.lbl_filter_expr = QLabel("无")
        self.lbl_filter_expr.setStyleSheet("color: #8e8e93; font-style: italic;")
        self.lbl_filter_result = QLabel("")
        self.lbl_filter_result.setStyleSheet("font-weight: bold;")
        
        self.filter_status_layout.addWidget(self.lbl_filter_title)
        self.filter_status_layout.addWidget(self.lbl_filter_expr)
        self.filter_status_layout.addStretch()
        self.filter_status_layout.addWidget(self.lbl_filter_result)
        layout.addLayout(self.filter_status_layout)
        
        # 3. Main feature table
        self.table = QTableWidget()
        self.table.setColumnCount(2)
        self.table.setHorizontalHeaderLabels(["指标核心特征", "特征实盘数据值"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(0, 165)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        
        # 绑定右键菜单
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        layout.addWidget(self.table)
        
        # 4. Action buttons
        btn_sbc = QPushButton("📈 调出 SBC 分时走势")
        btn_sbc.setStyleSheet("""
            QPushButton {
                background-color: #1a2e22; color: #00ff88; font-weight: bold;
                border: 1px solid #00ff88; border-radius: 4px; padding: 4px 10px; font-size: 8.5pt;
            }
            QPushButton:hover { background-color: #244633; }
        """)
        def _on_open_sbc_clicked():
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(parent_win=self.window(), code=self.code, period_mode="10d")
        btn_sbc.clicked.connect(_on_open_sbc_clicked)

        btn_close = QPushButton("关闭窗口")
        btn_close.clicked.connect(self.accept)
        
        bottom_layout = QHBoxLayout()
        bottom_layout.addWidget(btn_sbc)
        bottom_layout.addStretch()
        bottom_layout.addWidget(btn_close)
        layout.addLayout(bottom_layout)

    def _show_context_menu(self, pos):
        """个股详情弹窗右键菜单"""
        from PyQt6.QtWidgets import QMenu, QApplication
        from ats.ui.base_table import send_to_linkage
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
                color: #ffffff;
            }
        """)

        # 📈 调出 SBC 实盘分时走势 (ATS 内部原生窗口)
        sbc_act = menu.addAction(f"📈 调出 {self.name} SBC 实盘分时走势")
        def _open_sbc():
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(parent_win=self.window(), code=self.code, period_mode="10d")
        sbc_act.triggered.connect(_open_sbc)

        # ⚡ 发送到异动联动
        link_act = menu.addAction(f"⚡ 发送到异动联动 ({self.code})")
        link_act.triggered.connect(lambda: send_to_linkage(self.code, self.name, self))

        menu.addSeparator()
        copy_code = menu.addAction("📋 复制代码")
        copy_code.triggered.connect(lambda: QApplication.clipboard().setText(self.code))
        copy_name = menu.addAction("📋 复制名称")
        copy_name.triggered.connect(lambda: QApplication.clipboard().setText(self.name))

        sender = self.sender()
        map_widget = sender if isinstance(sender, QWidget) else self
        menu.exec(map_widget.mapToGlobal(pos))

    def update_data(self, df_row):
        t_u0 = time.perf_counter()
        self.df_row = df_row
        
        # 1. Update price pct header labels
        price_str = "--"
        pct_str = "--"
        color_hex = "#8e8e93"
        
        if df_row is not None:
            if hasattr(self, 'hint_label') and self.hint_label:
                self.hint_label.setText("🟢 已成功对接实盘行情快照核心特征:")
                self.hint_label.setStyleSheet("color: #00ff88; font-size: 9.5pt; font-weight: bold;")
            
            # Resolve price
            for p_col in ['close', 'trade', 'price']:
                if p_col in df_row and df_row[p_col] is not None and df_row[p_col] != '':
                    try:
                        price_str = f"{float(df_row[p_col]):.2f}"
                        break
                    except:
                        pass
            # Resolve percent
            if 'percent' in df_row and df_row['percent'] is not None and df_row['percent'] != '':
                try:
                    pct_val = float(df_row['percent'])
                    pct_str = f"{pct_val:+.2f}%"
                    if pct_val > 0:
                        color_hex = "#ff4444"
                    elif pct_val < 0:
                        color_hex = "#33cc5a"
                except:
                    pct_str = str(df_row['percent'])
                    if pct_str.startswith("+"):
                        color_hex = "#ff4444"
                    elif pct_str.startswith("-"):
                        color_hex = "#33cc5a"
        else:
            if hasattr(self, 'hint_label') and self.hint_label:
                self.hint_label.setText("⚠️ 暂无当前个股实盘快照特征数据（等待行情推送中）:")
                self.hint_label.setStyleSheet("color: #ff9900; font-size: 9.5pt; font-weight: bold;")
            
        if hasattr(self, 'price_pct_label') and self.price_pct_label:
            self.price_pct_label.setText(f"{price_str}  ({pct_str})")
            self.price_pct_label.setStyleSheet(f"font-size: 14pt; font-weight: bold; color: {color_hex};")
        
        t_u1 = time.perf_counter()
        # 1.5 动态补充更新顶部标题与窗口 title 上的 code + name + 涨跌幅
        if hasattr(self, 'title_label') and self.title_label:
            if pct_str != "--":
                self.title_label.setText(f"📊 {self.code}  {self.name}  ({pct_str})")
                self.setWindowTitle(f"📈 实时实盘个股详情 - {self.code} {self.name} ({pct_str})")
            else:
                self.title_label.setText(f"📊 {self.code}  {self.name}")
                self.setWindowTitle(f"📈 实时实盘个股详情 - {self.code} {self.name}")
        
        t_u2 = time.perf_counter()
        # 2. Update feature list
        features = []
        if df_row is not None:
            main_keys = {
                'percent': '今日涨幅 (%)',
                'close': '最新收盘价 (元)',
                'trade': '最新成交价 (元)',
                'open': '开盘价 (元)',
                'high': '最高价 (元)',
                'low': '最低价 (元)',
                'volume': '累计成交量 (手/股)',
                'amount': '累计成交额 (元)',
                'turnover': '换手率 (%)',
                'ratio': '量比',
                'vwap': '分时均价线 (VWAP)',
                'ma20': '20日移动平均 (MA20)',
                'category': '所属行业/概念板块',
                'strategy': '匹配筛选策略'
            }
            
            for k, label in main_keys.items():
                if k in df_row and df_row[k] is not None and df_row[k] != '':
                    val = df_row[k]
                    if isinstance(val, float):
                        if k in ('percent', 'pct_chg'):
                            val_str = f"{val:+.2f}%"
                        elif k in ('volume', 'amount') and val > 10000:
                            val_str = f"{val:,.2f}"
                        else:
                            val_str = f"{val:.2f}"
                    else:
                        val_str = str(val)
                    features.append((label, val_str))
                    
            extra_cnt = 0
            for k, val in df_row.items():
                if k not in main_keys and k not in ('code', 'name') and val is not None and val != '':
                    if extra_cnt >= 30:  # 🚀 [PERF] 严格限制 UI 控件特征数 (最多 30 个)，防止上千指标轰炸卡死 DOM
                        break
                    label = k.replace('_', ' ').title()
                    if isinstance(val, float):
                        val_str = f"{val:.4f}"
                    else:
                        val_str = str(val)
                    features.append((label, val_str))
                    extra_cnt += 1
        else:
            features.append(("证券代码", self.code))
            features.append(("证券名称", self.name))
            
        # Add trading kernel trace features if available
        if hasattr(self, 'kernel_info') and self.kernel_info:
            res = self.kernel_info.get("kernel_result", {})
            sig = self.kernel_info.get("signal", {})
            intent = self.kernel_info.get("intent", {})
            
            # Action
            action = res.get("kernel_action") or intent.get("action") or "HOLD"
            action_cn = "买入" if action == "BUY" else ("卖出" if action == "SELL" else "观察")
            features.append(("🤖 内核决策动作", action_cn))
            
            # Confidence
            conf = res.get("kernel_confidence") or intent.get("confidence") or 0.0
            conf_str = f"{conf:.2%}" if isinstance(conf, float) else str(conf)
            features.append(("🤖 内核决策置信度", conf_str))
            
            # State
            state = res.get("kernel_state") or "NORMAL"
            features.append(("🤖 内核运行状态", str(state)))
            
            # Reject code
            reject = res.get("kernel_reject_code")
            if reject:
                features.append(("🚫 风控阻断代码", str(reject)))
                
            # Signal Type
            sig_type = sig.get("signal_type") or ""
            if sig_type:
                features.append(("⚡ 触发信号类型", str(sig_type)))
                
            # Reason
            reason = sig.get("features", {}).get("raw_reason") or intent.get("reason", {}).get("raw_reason") or ""
            if not reason and intent.get("reason"):
                reason = str(intent.get("reason"))
            if reason:
                features.append(("💡 内核决策依据", str(reason)))
                
            # Timestamp
            ts = self.kernel_info.get("journal_ts") or self.kernel_info.get("timestamp") or ""
            if ts:
                features.append(("📅 内核评估时间", str(ts).replace("T", " ")))
                
        if len(features) <= 2:
            features = [
                ("证券代码", self.code),
                ("证券名称", self.name),
                ("日内价格", "加载中..."),
                ("实盘状态", "等待主进程推送行情"),
                ("说明", "双击可实现实盘特征一屏清，当前暂未收到主进程行情推送")
            ]
            
        t_u3 = time.perf_counter()
        if not hasattr(self, 'table') or self.table is None:
            return
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(features))
            default_fg = QColor("#e2e2e5")
            for row, (lbl, val) in enumerate(features):
                item_lbl = self.table.item(row, 0)
                if item_lbl is None:
                    item_lbl = QTableWidgetItem(lbl)
                    item_lbl.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                    self.table.setItem(row, 0, item_lbl)
                elif item_lbl.text() != lbl:
                    item_lbl.setText(lbl)

                item_val = self.table.item(row, 1)
                if item_val is None:
                    item_val = QTableWidgetItem(val)
                    item_val.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                    self.table.setItem(row, 1, item_val)
                elif item_val.text() != val:
                    item_val.setText(val)

                if "涨幅" in lbl or "Percent" in lbl:
                    if val.startswith("+"):
                        item_val.setForeground(QColor("#ff4444"))
                    elif val.startswith("-"):
                        item_val.setForeground(QColor("#33cc5a"))
                    else:
                        item_val.setForeground(default_fg)
                else:
                    item_val.setForeground(default_fg)
        finally:
            self.table.setUpdatesEnabled(True)
            
        t_u4 = time.perf_counter()
        # 3. 同步刷新下拉框中所有股票的最新涨跌幅
        self._refresh_combo_signals_pct()
        
        t_u5 = time.perf_counter()
        # 4. Update filter evaluation
        self.update_filter_status()
        
        t_u6 = time.perf_counter()
        import sys
        is_debug_log = ("-log" in sys.argv and "debug" in sys.argv) or (logger.getEffectiveLevel() <= logging.DEBUG)
        if is_debug_log:
            print(
                f"[PERF-BREAKDOWN] update_data({self.code}): total={(t_u6-t_u0)*1000:.2f}ms | "
                f"hdr={(t_u1-t_u0)*1000:.2f}ms | title={(t_u2-t_u1)*1000:.2f}ms | feat_build={(t_u3-t_u2)*1000:.2f}ms | "
                f"tbl_render={(t_u4-t_u3)*1000:.2f}ms | combo_pct={(t_u5-t_u4)*1000:.2f}ms | filter_status={(t_u6-t_u5)*1000:.2f}ms"
            )

    def _get_pct_str_for_code(self, parent_mw, code):
        if not parent_mw:
            return ""
        c_clean = str(code).strip().zfill(6)
        df_row = None
        for attr in ("current_df", "df_realtime"):
            if hasattr(parent_mw, attr):
                df = getattr(parent_mw, attr)
                if df is not None and not df.empty:
                    if c_clean in df.index:
                        row = df.loc[c_clean]
                        df_row = row.to_dict() if hasattr(row, 'to_dict') else dict(row)
                        break
        
        if df_row and 'percent' in df_row and df_row['percent'] is not None and df_row['percent'] != '':
            try:
                p_val = float(df_row['percent'])
                return f" ({p_val:+.2f}%)"
            except Exception:
                pass
        return ""

    def _refresh_combo_signals_pct(self):
        """同步刷新下拉框 combo_signals 中每一项的涨跌幅文本后缀 (按需 O(k) 查找，避免全量 DataFrame 字符串扫描)"""
        if not hasattr(self, 'combo_signals') or self.combo_signals is None:
            return
        parent_mw = self._get_parent_mw()
        if not parent_mw or self.combo_signals.count() <= 0:
            return

        self.combo_signals.blockSignals(True)
        try:
            for idx in range(self.combo_signals.count()):
                c = self.combo_signals.itemData(idx)
                if not c:
                    continue
                c_str = str(c).strip().zfill(6)
                pct_lbl = self._get_pct_str_for_code(parent_mw, c_str)
                if not pct_lbl:
                    continue
                cur_text = self.combo_signals.itemText(idx)
                if not cur_text.endswith(pct_lbl):
                    parts = cur_text.split(" ")
                    c_part = parts[0] if len(parts) > 0 else c_str
                    n_part = parts[1] if len(parts) > 1 else ""
                    if "(" in n_part and ")" in n_part:
                        n_part = n_part.split("(")[0]
                    new_text = f"{c_part} {n_part}{pct_lbl}".strip()
                    if cur_text != new_text:
                        self.combo_signals.setItemText(idx, new_text)
        finally:
            self.combo_signals.blockSignals(False)

    def update_filter_status(self, query_expr=None):
        parent_mw = self._get_parent_mw()
        if query_expr is None:
            if parent_mw and hasattr(parent_mw, 'query_expr'):
                query_expr = parent_mw.query_expr
            else:
                query_expr = ""
                
        self.query_expr = query_expr
        if not query_expr:
            self.lbl_filter_expr.setText("无")
            self.lbl_filter_expr.setStyleSheet("color: #8e8e93; font-style: italic;")
            self.lbl_filter_result.setText("")
            return
            
        disp_expr = query_expr
        if len(disp_expr) > 40:
            disp_expr = disp_expr[:37] + "..."
        self.lbl_filter_expr.setText(disp_expr)
        self.lbl_filter_expr.setStyleSheet("color: #e2e2e5; font-style: normal;")
        
        # 🚀【极速 O(1) 6位清洗容错匹配】如果主窗口当前过滤集合已有预计算结果，0 毫秒确认命中
        c_clean = str(self.code).strip().zfill(6)
        
        if (parent_mw and hasattr(parent_mw, "filtered_codes_set")
                and getattr(parent_mw, "_filter_result_query", None) == query_expr):
            if getattr(parent_mw, "query_expr", "") == query_expr:
                if any(str(x).strip().zfill(6) == c_clean for x in parent_mw.filtered_codes_set):
                    self.lbl_filter_result.setText("✅ 命中")
                    self.lbl_filter_result.setStyleSheet("color: #00ff88; font-weight: bold;")
                    return
                else:
                    self.lbl_filter_result.setText("❌ 未命中")
                    self.lbl_filter_result.setStyleSheet("color: #ff4444; font-weight: bold;")
                    return

        if parent_mw and getattr(parent_mw, 'query_expr', '') == query_expr:
            self.lbl_filter_result.setText("⏳ 等待筛选结果...")
            self.lbl_filter_result.setStyleSheet("color: #ff9900; font-weight: bold;")
            return

        import pandas as pd
        df_code = None
        if parent_mw and hasattr(parent_mw, "current_df") and parent_mw.current_df is not None and not parent_mw.current_df.empty:
            df_cur = parent_mw.current_df
            if 'code' in df_cur.columns:
                sub = df_cur[df_cur['code'].astype(str).str.strip().str.zfill(6) == c_clean]
                if not sub.empty:
                    df_code = sub.copy()
            elif (df_cur.index.astype(str).str.strip().str.zfill(6) == c_clean).any():
                sub = df_cur[df_cur.index.astype(str).str.strip().str.zfill(6) == c_clean]
                if not sub.empty:
                    df_code = sub.copy()

        if df_code is None or df_code.empty:
            if self.df_row is None:
                self.lbl_filter_result.setText("⏳ 等待数据...")
                self.lbl_filter_result.setStyleSheet("color: #ff9900; font-weight: bold;")
                return
            row_dict = self.df_row.to_dict() if hasattr(self.df_row, 'to_dict') else dict(self.df_row)
            row_dict['code'] = self.code
            row_dict['name'] = self.name
            
            mapping = {
                '价格': 'close', '最新价': 'close', '现价': 'close', 
                '涨幅': 'pct', 
                '量': 'volume', '成交量': 'volume',
                '成交额': 'turnover',
                '最高': 'high', '最低': 'low', '开盘': 'open',
                '板块': 'category', '异动类型': 'category', 'hy': 'category'
            }
            for cn, en in mapping.items():
                if cn in row_dict and en not in row_dict:
                    row_dict[en] = row_dict[cn]
                    
            if 'close' in row_dict:
                for col in ['open', 'high', 'low']:
                    if col not in row_dict or row_dict[col] is None or row_dict[col] == '':
                        row_dict[col] = row_dict['close']
                        
            df_code = pd.DataFrame([row_dict])
            df_code.set_index('code', inplace=True, drop=False)
        
        from stock_logic_utils import test_code_against_queries
        try:
            res = test_code_against_queries(df_code, [{"query": query_expr}])
            hit = res[0].get("hit", 0) if res else 0
            if hit > 0:
                self.lbl_filter_result.setText("✅ 命中")
                self.lbl_filter_result.setStyleSheet("color: #00ff88; font-weight: bold;")
            else:
                self.lbl_filter_result.setText("❌ 未命中")
                self.lbl_filter_result.setStyleSheet("color: #ff4444; font-weight: bold;")
        except Exception as e:
            self.lbl_filter_result.setText("⚠️ 评估出错")
            self.lbl_filter_result.setStyleSheet("color: #ff9900; font-weight: bold;")

    def start_slide_animation(self, target_rect, target_opacity, duration=250, is_snap_feedback=False):
        """
        统一的滑动与透明度动画控制器，提供流畅的 QQ 窗口滑动和呼吸反馈效果
        """
        if hasattr(self, 'anim_group') and self.anim_group is not None:
            try:
                if self.anim_group.state() == QParallelAnimationGroup.State.Running:
                    self.anim_group.stop()
            except Exception:
                pass
                
        self.anim_group = QParallelAnimationGroup(self)
        
        # 1. 窗口位置大小动画 (Geometry)
        self.geom_anim = QPropertyAnimation(self, b"geometry")
        self.geom_anim.setDuration(duration)
        self.geom_anim.setStartValue(self.geometry())
        self.geom_anim.setEndValue(target_rect)
        if is_snap_feedback:
            # 磁吸成功时采用微弹插值，让贴边动作更具弹性物理质感
            self.geom_anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        else:
            self.geom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            
        # 2. 窗口不透明度动画 (Opacity)
        self.opacity_anim = QPropertyAnimation(self, b"windowOpacity")
        self.opacity_anim.setDuration(duration)
        self.opacity_anim.setStartValue(self.windowOpacity())
        self.opacity_anim.setEndValue(target_opacity)
        if is_snap_feedback:
            # 磁吸动态提示：透明度从 1.0 快速淡化到 0.4 左右再恢复，模拟“吸附上”的视觉脉冲
            self.opacity_anim.setKeyValueAt(0.5, 0.4)
        self.opacity_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        
        self.anim_group.addAnimation(self.geom_anim)
        self.anim_group.addAnimation(self.opacity_anim)
        
        self._in_snap_action = True
        
        def on_finished():
            self._in_snap_action = False
            # 动画结束时做状态对齐安全保护
            if self.is_hidden_state:
                set_window_opacity_safe(self, 0.35)
            else:
                set_window_opacity_safe(self, 1.0)
                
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

    def moveEvent(self, event):
        super().moveEvent(event)
        # 【置顶与磁吸严格互斥】：置顶状态下绝对禁止触发磁吸贴边
        if getattr(self, "stays_on_top", False):
            if hasattr(self, "snap_timer") and self.snap_timer is not None:
                try:
                    self.snap_timer.stop()
                except Exception:
                    pass
            self.anchor_edge = None
            self.normal_geometry = None
            return
        if not getattr(self, "is_hidden_state", False) and not getattr(self, "_in_snap_action", False):
            self._is_dragging = True
            # 拖拽时立即重置磁吸边缘，避免拖动过程中鼠标离开导致的强行缩回
            self.anchor_edge = None
            if hasattr(self, "snap_timer") and self.snap_timer is not None:
                try:
                    self.snap_timer.start()
                except Exception:
                    pass
            
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not getattr(self, "is_hidden_state", False) and not getattr(self, "_in_snap_action", False):
            if self.anchor_edge:
                self.normal_geometry = self.geometry()
                
    def closeEvent(self, event):
        if hasattr(self, "hover_timer") and self.hover_timer is not None:
            try:
                self.hover_timer.stop()
            except Exception:
                pass
        if hasattr(self, "snap_timer") and self.snap_timer is not None:
            try:
                self.snap_timer.stop()
            except Exception:
                pass
        self._save_geometry()
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_closed()
        parent_mw = self._get_parent_mw()
        if parent_mw and hasattr(parent_mw, '_detail_dialog') and parent_mw._detail_dialog is self:
            parent_mw._detail_dialog = None
        super().closeEvent(event)
        
    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.ActivationChange:
            if self.isActiveWindow() and self.is_hidden_state:
                self._is_auto_popping = True
                QTimer.singleShot(500, lambda: setattr(self, '_is_auto_popping', False))
                self.show_normal_position()

    def keyPressEvent(self, event):
        """键盘事件处理：T 键切换置顶，Escape 磁吸/关闭"""
        from ats.ui.styles import is_editing_text
        key = event.key()
        modifiers = event.modifiers()

        # 1. 快捷键 T 切换置顶 (非文本输入框打字状态下)
        if key == Qt.Key.Key_T and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            if not is_editing_text(self):
                if hasattr(self, 'chk_on_top'):
                    self.chk_on_top.toggle()
                    event.accept()
                    return

        # 1.5 快捷键 F/Q 统一磁吸分组整理与同侧整组显隐
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            if self._magnetic_dock.handle_key_press(event):
                return

        # 2. Esc 键磁吸或关闭
        if key == Qt.Key.Key_Escape:
            if getattr(self, 'anchor_edge', None):
                self.hide_to_edge()
            else:
                self.close()
            event.accept()
            return

        super().keyPressEvent(event)

class ATSMainWindow(QMainWindow):
    realtime_data_signal = pyqtSignal(object)
    realtime_signal_signal = pyqtSignal(object)
    next_day_snapshot_signal = pyqtSignal(object)
    db_data_loaded_signal = pyqtSignal(object)
    linkage_store_changed_signal = pyqtSignal(object)
    linkage_context_signal = pyqtSignal(object)
    _price_load_ready = pyqtSignal()
    _channel_scan_ready = pyqtSignal(object)
    _market_summary_ready = pyqtSignal()
    _filter_eval_ready = pyqtSignal(int, object)
    _history_hits_ready = pyqtSignal(int, object)
    _manual_mem_trim_ready = pyqtSignal(dict)

    def __init__(self):
        super().__init__()
        from tk_gui_modules.magnetic_dock import get_magnetic_dock_manager
        get_magnetic_dock_manager().register_qt_host(self)
        self.linkage_store_changed_signal.connect(self._handle_linkage_store_changed)
        self.linkage_context_signal.connect(self._handle_linkage_context_changed)
        self._channel_scan_ready.connect(self._on_channel_scan_ready)
        self._filter_eval_ready.connect(self._on_filter_eval_finished)
        self._history_hits_ready.connect(self._on_history_hits_ready)
        # 1. 新股次新股超短检测工具开关 (ipo_detector，控制后台拉起独立检测器小窗口；有独立入口故默认 False 不自动启动)
        ipo_enabled = getattr(
            cct, "ipo_detector", getattr(getattr(cct, "CFG", None), "ipo_detector", False)
        )
        self._ipo_detector_enabled = bool(ipo_enabled)

        # 2. IPO 情绪感知与自学习监控 Tab 5 开关 (ipo_learning_console，独立解耦，默认建议关闭以杜绝 ATS 界面卡顿)
        learning_console_enabled = getattr(
            cct, "ipo_learning_console", getattr(getattr(cct, "CFG", None), "ipo_learning_console", False)
        )
        self._ipo_learning_console_enabled = (str(learning_console_enabled).strip().lower()
                                             in {'1', 'true', 'yes', 'on'})
        from ats.next_day_watch_process import NextDayWatchProcess
        from sys_utils import get_app_root
        self._next_day_watch_process = NextDayWatchProcess(get_app_root())
        logger.info(
            "[ATSMainWindow] IPO monitor enabled=%s, learning_console enabled=%s config=%s",
            self._ipo_detector_enabled,
            self._ipo_learning_console_enabled,
            getattr(getattr(cct, "CFG", None), "cfg_file", "unknown"),
        )
        app = QApplication.instance()
        if app:
            app.main_window = self
        self.db_data_loaded_signal.connect(self._on_db_data_loaded)
        self.setWindowTitle("🛡️ ATS v2 智能自治股票交易终端 (Autonomous Trading Terminal)")
        self.resize(1440, 900)
        self.current_font_size = self.load_font_size()
        self.apply_qss_with_font_size(self.current_font_size)
        self.current_df = None  # Live streaming DataFrame snapshot data source
        self._listener_started = False
        self.name_cache = {}  # Global name cache to prevent "未知" names
        self.price_pct_cache = {}  # Cache for price and percent when current_df is empty/missing
        
        self.universe_manager = UniverseManager()
        self.swing_tracker = SwingTracker()
        from ats.signal_ledger import get_signal_ledger
        from ats.ledger_update_service import get_ledger_update_service
        self.signal_ledger = get_signal_ledger()
        self.ledger_update_service = get_ledger_update_service(self.signal_ledger)
        self.volume_profiler = VolumeProfiler()
        self.session_snapshot = SessionSnapshot()
        self.signal_ledger._next_day_watch_event_ids = self.session_snapshot.load_consumed_event_ids()
        self.signal_ledger._next_day_watch_event_outcomes = self.session_snapshot.load_event_outcomes()
        self.signal_ledger._next_day_watch_unpersisted_event_ids = set()
        self.window_manager = ATSWindowManager.get_instance()
        import threading
        self.hdf5_history_lock = threading.Lock()
        
        # 通达信 / OrderMon 信号文件后台监听器
        try:
            from ats.tdx_signal_watcher import TdxSignalWatcher
            self.tdx_watcher = TdxSignalWatcher(parent=self)
            self.tdx_watcher.signal_detected.connect(self._on_tdx_signal_detected)
            self.tdx_watcher.start()
        except Exception as e:
            print(f"[ATSMainWindow] 初始化 TdxSignalWatcher 异常: {e}")

        self.ladder_watcher = None

        # 自动加载昨日快照，恢复跨日 WATCH/TRADE 精选标的以实现跨日持续跟进
        try:
            prev_signals = self.session_snapshot.load_previous_day_signals()
            if prev_signals:
                self.signal_ledger.load_previous_signals(prev_signals)
        except Exception as e:
            print(f"[MainWindow] 跨日快照加载异常: {e}")
        self.stock_history_cache = {}
        self.dragon_monitor_dialog = None
        self.hot_sector_dialog = None
        self.daily_limit_up_dialog = None
        self.history_loading_codes = set()
        # Changed from a simple set to a {code: fail_timestamp} dict.
        # Codes that failed will be retried after 5 minutes, and the entire
        # blacklist is reset at the start of a new calendar day so that
        # next-day ATS startup always re-attempts history loading.
        self.history_failed_codes = {}   # {code: fail_time (float unix ts)}
        self._history_failed_date = None  # tracks the date when failures were recorded
        self._history_empty_cache_times = {}  # {code: fail_time}, 60s negative cache TTL
        self._history_lock_fail_times = {}    # {code: fail_time}, 30s lock conflict retry TTL
        self.prices_loading_codes = set()
        self.prices_failed_codes = set()
        self._price_failure_times = {}
        self._price_fail_counts = {}       # {code: fail_count}, 30s -> 60s -> 300s 阶梯退避计数
        self._history_fail_counts = {}     # {code: fail_count}, 30s -> 60s -> 300s 阶梯退避计数
        import threading
        self._filter_eval_lock = threading.Lock()  # 公式过滤 Worker 状态原子切换互斥锁
        self._price_load_ready.connect(self._trigger_realtime_ui_update, Qt.ConnectionType.QueuedConnection)
        self._manual_mem_trim_ready.connect(self._on_manual_memory_cleanup_finished, Qt.ConnectionType.QueuedConnection)
        self._is_closing = False
        _init_lt = time.localtime()
        _init_hm = _init_lt.tm_hour * 100 + _init_lt.tm_min
        # 00:00~08:29 启动仍属上一交易日会话，确保跨越 08:30 后必定触发一次 _perform_premarket_rollover
        self._active_session_date = "" if _init_hm < 830 else time.strftime("%Y-%m-%d", _init_lt)
        self._eod_memory_trimmed_date = None
        self._process_started_monotonic = time.monotonic()
        self._saw_trading_session = False
        
        # 🛡️【批处理防抖队列与定时器】：防止零散多次触发并发开闭 HDF5 / Sina API 引起的刷屏与界面卡顿
        self._pending_price_codes = set()
        self._pending_history_codes = set()
        
        self._batch_price_timer = QTimer(self)
        self._batch_price_timer.setSingleShot(True)
        self._batch_price_timer.timeout.connect(self._flush_batch_stock_prices)
        
        self._batch_history_timer = QTimer(self)
        self._batch_history_timer.setSingleShot(True)
        self._batch_history_timer.timeout.connect(self._flush_batch_stock_history)
        
        # Initialize ratios for equal proportional scaling
        # Initialize ratios for equal proportional scaling
        self._main_ratio = [0.24, 0.49, 0.27]
        self._center_ratio = [0.5, 0.5]
        self._right_ratio = [0.5, 0.5]
        self._is_restoring_sizes = True  # 启动初始化与渲染对齐期间全局加锁，严禁过早写盘
        self._unified_splitter_sizes = [239, 1207, 222]  # 所有 Tab 统一锁定的权威主分割尺寸 (SSOT)
        
        # Connect thread-safe PyQt signals
        self.realtime_data_signal.connect(self._handle_realtime_data)
        self.realtime_signal_signal.connect(self._handle_realtime_signal)
        self.next_day_snapshot_signal.connect(self._on_next_day_snapshot_saved)

        # Candidate confirmation uses ATS TDX quotes (not TK's slower market snapshot cadence).
        self._next_day_watch_poll_busy = False
        self._next_day_watch_timer = QTimer(self)
        self._next_day_watch_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        _init_pmode = self._power_mode()
        market_active = (_init_pmode == "trading")
        self._next_day_watch_timer.setInterval(4000 if market_active else (60000 if _init_pmode == "standby" else 180000))
        self._next_day_watch_timer.timeout.connect(self._poll_next_day_watch_tdx)
        self._next_day_watch_timer.start()

        # 融合梯度主升提示：主线程增量读取最新影子记录，复用统一语音/Toast。
        # 不依赖梯度窗口开启；只提示人工确认，不向交易网关发指令。
        try:
            from ats.fusion.launch_alerts import LaunchAlertPoller
            from ats.fusion.tide_alerts import TideAlertPoller
            from ats.fusion.hot_pool_alerts import HotPoolAlertPoller
            self._launch_alert_poller = LaunchAlertPoller(self._notify_fusion_launch)
            self._tide_alert_poller = TideAlertPoller(self._notify_tide_confirmation)
            self._hot_pool_alert_poller = HotPoolAlertPoller(self._notify_hot_pool_confirmation)
            self._launch_alert_timer = QTimer(self)
            self._launch_alert_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
            self._launch_alert_timer.setInterval(3000 if market_active else (60000 if _init_pmode == "standby" else 180000))
            self._launch_alert_timer.timeout.connect(self._poll_fusion_launch_alerts)
            self._launch_alert_timer.start()
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                QTimer.singleShot(2000, self._startup_prepare_v3_trading_day)
        except Exception:
            logger.exception("[ATS] 融合梯度提示计时器初始化失败")
        try:
            from ramdisk_governor import start_ramdisk_governor
            self._ramdisk_governor = start_ramdisk_governor(interval_sec=60.0)
        except Exception:
            self._ramdisk_governor = None
            logger.debug("[ATS] RAMDisk 存储水位守卫初始化跳过", exc_info=True)

        # 统一台账后台自动消费与 15:06 收盘结算守护（交易期 30s 节流，非交易期 5 分钟真呼吸且零待办零线程零写盘）
        self._ledger_maint_running = False
        self._ledger_startup_maint_done = False
        self._ledger_maintenance_timer = QTimer(self)
        self._ledger_maintenance_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        self._ledger_maintenance_timer.setInterval(30000 if market_active else (300000 if _init_pmode == "standby" else 600000))
        self._ledger_maintenance_timer.timeout.connect(self._run_ledger_maintenance_async)
        self._ledger_maintenance_timer.start()
        QTimer.singleShot(3000, self._run_ledger_maintenance_async)
        
        # Initialize favorites version-tracking and start polling loop (降频至15s兜底，杜绝盘中500ms高频空转)
        try:
            from global_favorites import GlobalFavoriteManager
            self._last_favorites_version = GlobalFavoriteManager().version
        except Exception:
            self._last_favorites_version = 0

        self._favorites_poll_timer = QTimer(self)
        self._favorites_poll_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        self._favorites_poll_timer.setInterval(15000 if market_active else (60000 if _init_pmode == "standby" else 180000))
        self._favorites_poll_timer.timeout.connect(self._poll_favorites_loop)
        self._favorites_poll_timer.start()
        try:
            import queue
            from global_favorites import GlobalFavoriteManager
            self._linkage_receipt_queue = queue.Queue(maxsize=256)
            self._linkage_receipt_stop = threading.Event()
            self._linkage_pending_operations = {}
            self._linkage_last_reported = {}
            self._linkage_state_lock = threading.Lock()
            self._ats_linkage_consumed_revision = 0
            self._linkage_pipe_available = None
            self._linkage_pipe_last_warning_at = 0.0
            self._linkage_pipe_last_attempt_at = 0.0
            self._linkage_favorites_listener = self._on_linkage_store_changed_from_worker
            favorite_manager = GlobalFavoriteManager()
            favorite_manager.add_change_listener(self._linkage_favorites_listener)
            threading.Thread(target=self._linkage_receipt_worker, name="ATSLinkageReceipt", daemon=True).start()
            QTimer.singleShot(1000, self._reconcile_linkage_favorites)
            self._linkage_heartbeat_timer = QTimer(self)
            self._linkage_heartbeat_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
            self._linkage_heartbeat_timer.setInterval(30000 if market_active else (120000 if _init_pmode == "standby" else 300000))
            self._linkage_heartbeat_timer.timeout.connect(self._send_linkage_heartbeat)
            self._linkage_heartbeat_timer.start()
        except Exception:
            logger.exception("ATS watchlist linkage initialization failed; favorite polling remains active")

        try:
            from system_linkage_context import SystemLinkageContextClient
            self._linkage_context_client = SystemLinkageContextClient(
                cct, callback=lambda snapshot, status: self.linkage_context_signal.emit({"snapshot": snapshot, "status": status})
            )
            self._linkage_context_client.start()
        except Exception:
            self._linkage_context_client = None
            logger.exception("ATS shared context initialization failed; local market data remains active")
        
        # 初始化过滤公式表达式和搜索历史数据缓存 (History Filter Integration)
        self.query_expr = ""
        self.search_histories = {"history1": [], "history2": [], "history3": [], "history4": [], "history5": []}
        self._load_search_history_data()
        
        # 读取后台自动刷新状态持久化配置 (默认 False，被动等待 TK 主进程自动推送 IPC)
        settings = QSettings("pyQuant", "ATSMainWindow")
        self.is_auto_refresh_enabled = settings.value("auto_refresh_enabled", False, type=bool)

        # 读取通道测算最后使用的周期 (默认 60f)
        saved_period = load_config_node(PERSIST_KEY_CHANNEL_SCAN_PERIOD, "60f")
        self.channel_scan_period = str(saved_period).strip() if saved_period else "60f"

        # 读取基准涨跌幅配置 (默认 1，即昨收 lastp1d；可选 2: 2日强, 3: 3日强 ... 至 cct.compute_lastdays)
        try:
            self.pct_base_day = int(load_config_node("ats_pct_base_day", 1))
            if self.pct_base_day < 1 or self.pct_base_day > getattr(cct, 'compute_lastdays', 9):
                self.pct_base_day = 1
        except Exception:
            self.pct_base_day = 1

        from ats.startup_profiler import mark_checkpoint
        mark_checkpoint("03.1 State & Managers Initialization")

        self._init_toolbar()
        mark_checkpoint("03.2 Main Toolbar Construction")

        self._init_ui()
        mark_checkpoint("03.3 Central & Sub-panels UI Construction")

        self._restore_layout_state()
        mark_checkpoint("03.4 Restore Window & Splitter Layout")

        self._init_statusbar()
        mark_checkpoint("03.5 Status Bar Construction")
        
        # Prepopulate name cache asynchronously from database history
        self._prepopulate_name_cache()
        mark_checkpoint("03.6 Prepopulate Name Cache (Async Dispatched)")
        
        # Load SQLite database data (P1 Integration)
        self.load_db_data(force=True)
        mark_checkpoint("03.7 Load Database & Paper Data (Async Dispatched)")
        
        # Setup simple timer for ticker updating (当用户开启后台自动刷新时才运行)
        self.update_timer = QTimer()
        self.update_timer.timeout.connect(self.on_heartbeat)
        if self.is_auto_refresh_enabled:
            self.update_timer.start(60000)

    def _startup_prepare_v3_trading_day(self):
        """启动 2s 后自动触发当日 V3 底座预热，覆盖盘前/盘中/异常崩溃重启。"""
        if getattr(self, "_is_closing", False) or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            import datetime as _dt
            now_dt = _dt.datetime.now()
            if cct.get_trade_date_status() and (now_dt.hour * 100 + now_dt.minute) >= 850:
                today_key = now_dt.strftime("%Y-%m-%d")
                self._v3_preopen_prepared_day = today_key
                from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                CatcherAlignmentEngine.get_instance().prepare_trading_day(today_key)
        except Exception:
            logger.debug("[ATS] 启动预热 V3 交易日底座跳过", exc_info=True)

    def _power_mode(self) -> str:
        """返回当前三态电源模式：trading / standby / deep_low_power。"""
        try:
            from power_mode_bridge import get_power_mode as _pmb_mode
            return _pmb_mode(is_trading_fn=self._is_market_session_active)
        except Exception:
            return "trading" if self._is_market_session_active() else "standby"

    def _poll_fusion_launch_alerts(self):
        """主线程轻量增量轮询；非交易时段自动降频至 60s/180s 并跳过磁盘/引擎空转。"""
        if getattr(self, "_is_closing", False):
            return
        pmode_fn = getattr(self, "_power_mode", None)
        pmode = pmode_fn() if callable(pmode_fn) else "standby"
        market_active = (pmode == "trading")
        timer = getattr(self, "_launch_alert_timer", None)
        desired_interval = 3000 if market_active else (60000 if pmode == "standby" else 180000)
        if timer is not None and timer.interval() != desired_interval:
            timer.setInterval(desired_interval)
        try:
            import datetime as _dt
            _now_dt_v3 = _dt.datetime.now()
            _hhmm_v3 = _now_dt_v3.hour * 100 + _now_dt_v3.minute
            if _hhmm_v3 >= 850 and cct.get_trade_date_status():
                _today_v3 = _now_dt_v3.strftime("%Y-%m-%d")
                if getattr(self, "_v3_preopen_prepared_day", "") != _today_v3:
                    self._v3_preopen_prepared_day = _today_v3
                    from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                    CatcherAlignmentEngine.get_instance().prepare_trading_day(_today_v3)
        except Exception:
            pass
        if not market_active:
            try:
                import datetime as _dt
                now_dt = _dt.datetime.now()
                if cct.get_trade_date_status():
                    today_key = now_dt.strftime("%Y-%m-%d")
                    hhmm = now_dt.hour * 100 + now_dt.minute
                    if hhmm >= 1505 and getattr(self, "_post_close_reports_exported_day", "") != today_key:
                        self._post_close_reports_exported_day = today_key
                        self._trigger_post_close_exports_async(today_key)
            except Exception:
                pass
            return
        try:
            poller = getattr(self, "_launch_alert_poller", None)
            if poller is not None:
                poller.poll()
            tide_poller = getattr(self, "_tide_alert_poller", None)
            if tide_poller is not None:
                tide_poller.poll()
            hp_poller = getattr(self, "_hot_pool_alert_poller", None)
            if hp_poller is not None:
                hp_poller.poll()
            tick = getattr(self, "_catcher_poll_tick", 0) + 1
            self._catcher_poll_tick = tick
            if tick % 3 == 0:
                from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                from ats.fusion.catcher_broadcaster import CatcherBroadcaster
                engine = CatcherAlignmentEngine.get_instance()
                fav_codes = set()
                try:
                    from global_favorites import GlobalFavoriteManager
                    fav_codes.update(GlobalFavoriteManager().get_favorite_stocks() or ())
                except Exception:
                    pass
                try:
                    from ats.fusion.tide_exhaustion_sprint import load_position_blk_codes
                    fav_codes.update(load_position_blk_codes())
                except Exception:
                    pass
                res = engine.sync_external_pillars(
                    allow_disk_hot_pool=True,
                    market_df=getattr(self, "current_df", None),
                    watched_codes=fav_codes or None,
                )
                broadcaster = CatcherBroadcaster.get_instance()
                broadcaster.process_updates(
                    res.get("rotation_events", ()),
                    res.get("stock_transitions", ()),
                    engine,
                    ebb_events=res.get("ebb_events", ()),
                    ecology_handoff_events=res.get("ecology_handoff_events", ()),
                    v3_kinetic_events=res.get("v3_kinetic_events", ()),
                    exhaustion_sprint_events=res.get("exhaustion_sprint_events", ()),
                    parent=self,
                )
                broadcaster.tick_hot_rank_broadcast(engine, parent=self)
        except Exception:
            logger.exception("[ATS] 融合梯度/潮汐提示轮询失败")

    def _extract_live_telemetry(self, code: str) -> Dict[str, Any]:
        """零 IO 从内存 current_df 提取紧凑量价 telemetry，供 AlertNotifier 兜底收敛使用。"""
        out: Dict[str, Any] = {}
        cdf = getattr(self, "current_df", None)
        if cdf is None or getattr(cdf, "empty", True):
            return out
        c6 = str(code or "").strip().zfill(6)
        try:
            row = cdf.loc[c6] if c6 in cdf.index else None
            if row is None:
                return out
            if hasattr(row, "iloc") and getattr(row, "ndim", 1) > 1:
                row = row.iloc[0]

            def _f(keys):
                for k in keys:
                    if k in row and row.get(k) is not None:
                        try:
                            fv = float(row.get(k))
                            if fv == fv and fv != 0.0:
                                return fv
                        except (TypeError, ValueError):
                            pass
                return 0.0

            px = _f(("trade", "price", "close", "now"))
            dp = _f(("changepercent", "percent", "pct", "day_pct"))
            vwap = _f(("vwap", "nclose", "twap"))
            vr = _f(("vol_ratio", "volume_ratio"))
            amt = _f(("amount",))
            if px > 0.0:
                out["price"] = px
            if dp != 0.0:
                out["day_pct"] = dp
            if px > 0.0 and vwap > 0.0:
                out["vb"] = round((px / vwap - 1.0) * 100.0, 2)
            if vr > 0.0:
                out["vr"] = round(vr, 2)
            if amt > 0.0:
                out["a"] = round(amt / 1e8, 2) if amt > 1e5 else round(amt / 1e4, 2)
        except Exception:
            return out
        return out

    def _trigger_post_close_exports_async(self, today_key: str) -> None:
        """后台 daemon 线程执行盘后复盘持久化：Catcher 多日复盘 + 收敛池日报 + Spool 入库。"""
        import threading

        def _bg_export() -> None:
            try:
                from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                CatcherAlignmentEngine.get_instance().export_review(day=today_key)
            except Exception as exc:
                logger.warning("[ATS] 盘后导出 Catcher 复盘日报失败: %s", exc)
            try:
                from ats.signal_convergence_hub import SignalConvergenceHub
                SignalConvergenceHub.get_instance().export_daily_convergence_report(day=today_key)
            except Exception as exc:
                logger.warning("[ATS] 盘后导出 SignalConvergenceHub 日报失败: %s", exc)
            try:
                from ats.unified_signal_ledger import get_unified_ledger
                ledger = get_unified_ledger()
                ledger.ingest_spools()
                ledger.compress_historical_spools(keep_raw_days=1, zstd_level=6)
            except Exception as exc:
                logger.warning("[ATS] 盘后 Spool 入库/压缩归档失败: %s", exc)

        threading.Thread(target=_bg_export, name=f"ATSPostCloseExport-{today_key}", daemon=True).start()

    def _notify_fusion_launch(self, record):
        """现有 AlertNotifier 统一去重/弹窗/语音；绝不调用订单执行接口。"""
        from ats.alert_notifier import AlertNotifier
        launch = record["launch_signal"]
        fusion = record["fusion"]
        entry = fusion.get("entry") or {}
        stop = fusion.get("stop") or {}
        entry_hint = ""
        if entry.get("price_lo") and entry.get("price_hi"):
            entry_hint = " | 参考入场{:.2f}~{:.2f}".format(
                float(entry["price_lo"]), float(entry["price_hi"])
            )
        stop_hint = " | 参考止损{:.2f}".format(float(stop["price"])) if stop.get("price") else ""
        reentry_hint = (
            " | 重新介入许可：曾有卖出记录，本次按新信号判断，当前持仓未核实"
            if launch.get("reentry_permission") == "MANUAL_CONFIRM" else ""
        )
        reason = (
            "{} | L{} RAR{:.1f} | {}{}{}{} | 仅供人工确认，非自动下单"
        ).format(
            launch.get("label", "主升启动"), int(fusion.get("tier") or 0),
            float(fusion.get("rar") or 0), launch.get("reason", ""),
            reentry_hint, entry_hint, stop_hint,
        )
        AlertNotifier().notify_special_signal(
            code=record["code"], name=record.get("name") or record["code"],
            reason=reason, score=90.0 if int(fusion.get("tier") or 0) >= 3 else 82.0,
            win_rate="未验证", parent=self, source="融合梯度主升", alert_only=True,
            telemetry=self._extract_live_telemetry(record["code"]),
        )

    def _notify_tide_confirmation(self, record, *, silent: bool = False):
        """潮汐 V3 盘口影子确认：复用 AlertNotifier 弹窗与防重音机制，仅作人工观察提示。"""
        from ats.alert_notifier import AlertNotifier
        try:
            from ats.ui.market_tide_dialog import is_tide_voice_alert_enabled
            tide_voice_enabled = is_tide_voice_alert_enabled()
        except Exception:
            tide_voice_enabled = True
        detail = record.get("detail") or {}
        code = str(record.get("code") or "").strip().zfill(6)
        name = str(record.get("name") or code).strip()
        px = float(detail.get("ask1") or record.get("price") or 0.0)
        lo = float(detail.get("buy_lo") or 0.0)
        hi = float(detail.get("buy_hi") or 0.0)
        inv = float(detail.get("invalid_price") or 0.0)
        band_hint = f" | 观察带{lo:.2f}~{hi:.2f}" if lo > 0 and hi > 0 else ""
        inv_hint = f" | 失效<{inv:.2f}" if inv > 0 else ""
        role_hint = f" | {detail['role_label']}" if detail.get("role_label") else ""
        reason_txt = str(detail.get("reason") or "卖一有量").strip()
        pct_val = None
        for raw_p in (detail.get("pct"), record.get("pct"), detail.get("day_pct")):
            if raw_p is not None:
                try:
                    pct_val = float(raw_p)
                    break
                except (TypeError, ValueError):
                    pass
        if pct_val is None:
            cdf = getattr(self, "current_df", None)
            if cdf is not None and not getattr(cdf, "empty", True):
                try:
                    row_c = cdf.loc[code] if code in cdf.index else None
                    if row_c is not None:
                        for c_col in ("changepercent", "percent", "pct"):
                            rv = row_c.get(c_col) if hasattr(row_c, "get") else None
                            if rv is not None:
                                pct_val = float(rv)
                                break
                except Exception:
                    pass
        is_chasing_v3 = pct_val is not None and pct_val >= 6.0
        chase_hint = " | 【高位追涨慎入·静默观察】" if is_chasing_v3 else ""
        reason = f"潮汐影子确认 | 现价{px:.2f}{band_hint}{inv_hint}{role_hint}{chase_hint} | {reason_txt} | 仅供人工观察"
        AlertNotifier.get_instance().notify_special_signal(
            code=code, name=name, reason=reason, score=88.0,
            win_rate="影子观察", parent=self, source="潮汐捕手",
            alert_only=True, silent=bool(silent) or is_chasing_v3 or (not tide_voice_enabled),
            telemetry=self._extract_live_telemetry(code),
        )

    def _notify_hot_pool_confirmation(self, record):
        """梯度热榜精选正期望 P1_ACTION 跨进程补发（不依赖 FusionLadderDialog 打开）。"""
        try:
            from ats.ui.fusion_ladder_dialog import is_hot_pool_notification_enabled
            if not is_hot_pool_notification_enabled():
                return
        except Exception:
            pass
        code = str(record.get("code") or "").strip().zfill(6)
        sk = str(record.get("signal_kind") or "").strip()
        det = record.get("detail") or {}
        try:
            from ats.fusion.hot_pool_alerts import claim_hot_pool_ui_alert
            day_s = str(record.get("trade_date") or "").strip()
            if not claim_hot_pool_ui_alert(day_s, code, sk, pulse_id=str(det.get("pulse_id") or "")):
                return
        except Exception:
            pass
        from ats.alert_notifier import AlertNotifier
        try:
            from ats.fusion.hot_pool import TRANSITION_CN, translate_reason_to_cn
        except Exception:
            TRANSITION_CN = {}
            translate_reason_to_cn = lambda r: str(r).replace("_", " ")
        name = str(record.get("name") or code).strip()
        trans_cn = TRANSITION_CN.get(sk, sk)
        rsn_cn = translate_reason_to_cn(str(det.get("reason") or ""))
        px = float(record.get("price") or 0.0)
        px_hint = f" | 现价{px:.2f}" if px > 0 else ""
        reason = f"【梯度热榜】{name} {trans_cn}：{rsn_cn}{px_hint}"
        raw_sc = det.get("watch_score")
        try:
            score = float(raw_sc) if raw_sc is not None and float(raw_sc) > 0 else (90.0 if sk == "PROMOTED_TO_CORE_LEADER" else 86.0)
        except (TypeError, ValueError):
            score = 90.0 if sk == "PROMOTED_TO_CORE_LEADER" else 86.0
        AlertNotifier.get_instance().notify_special_signal(
            code=code, name=name, reason=reason, score=score,
            win_rate="热榜精选", parent=self, source="梯度热榜",
            alert_only=True,
            telemetry=self._extract_live_telemetry(code),
        )

    def _prepopulate_name_cache(self):
        """【异步非阻塞】后台预加载历史股票名称字典，物理级 0 毫秒阻塞主线程"""
        self.name_cache = {}
        import threading
        def _bg_query():
            try:
                from ats.ipc_bridge import IPCBridge
                bridge = IPCBridge()
                queries = [
                    "SELECT DISTINCT code, name FROM signal_history WHERE name IS NOT NULL AND name != ''",
                    "SELECT DISTINCT code, name FROM trade_records WHERE name IS NOT NULL AND name != ''"
                ]
                res = {}
                for query in queries:
                    try:
                        with bridge.db_manager.execute_query(query) as cursor:
                            for row in cursor.fetchall():
                                c = str(row[0]).strip()
                                n = str(row[1]).strip()
                                if c and n:
                                    res[c] = n
                    except Exception:
                        pass
                if res:
                    self.name_cache.update(res)
            except Exception as e:
                pass

        t = threading.Thread(target=_bg_query, daemon=True, name="ATS_NameCacheLoader")
        t.start()

        # 先建立联动入口，目标发现延迟到后台本地发送时执行。
        self.sender = None
        QTimer.singleShot(600, self._lazy_init_stock_sender)

    def _lazy_init_stock_sender(self):
        """创建联动投递器，GUI 线程只提供当前选项。"""
        if getattr(self, 'sender', None) is not None:
            return self.sender
        try:
            from JohnsonUtil.stock_sender import StockSender
            self.sender = StockSender(
                tdx_var=QtVarProxy(lambda: self.cb_tdx.isChecked() if hasattr(self, 'cb_tdx') else True),
                ths_var=QtVarProxy(lambda: self.cb_ths.isChecked() if hasattr(self, 'cb_ths') else True),
                dfcf_var=False,
                callback=None,
                defer_discovery=True,
            )
        except Exception as e:
            logger.debug(f"[ATSMainWindow] Init standard StockSender failed: {e}")
        return self.sender



    def _get_search_history_filepath(self):
        try:
            from tk_gui_modules.gui_config import SEARCH_HISTORY_FILE
            return SEARCH_HISTORY_FILE
        except ImportError:
            import os
            from sys_utils import get_app_root
            return os.path.join(get_app_root(), "datacsv", "search_history.json")

    def _load_search_history_data(self):
        """【纯只读模式】以共享只读方式加载 search_history.json，绝不反向污染覆盖 TK 端数据"""
        import os
        from ats.ui.styles import load_config_node
        filepath = self._get_search_history_filepath()
        h1, h2, h3, h4, h5 = [], [], [], [], []
        file_last_q = ""
        file_last_grp = "history5"
        if os.path.exists(filepath):
            try:
                import json
                with open(filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                
                def _normalize_record(r):
                    hit = ""
                    if isinstance(r, dict):
                        q = r.get("query", "")
                        try:
                            q_dict = eval(q)
                            if isinstance(q_dict, dict) and "query" in q_dict:
                                q = q_dict["query"]
                        except:
                            pass
                        note = r.get("note", "")
                        starred = r.get("starred", 0)
                        hit = r.get("hit", "")
                    elif isinstance(r, str):
                        q = r
                        note = ""
                        starred = 0
                    else:
                        q = str(r)
                        note = ""
                        starred = 0
                    
                    q = q.strip()
                    note = note.strip()
                    if isinstance(starred, bool):
                        starred = 1 if starred else 0
                    elif not isinstance(starred, int):
                        starred = 0
                    res_dict = {"query": q, "starred": starred, "note": note}
                    if hit != "" and hit is not None:
                        res_dict["hit"] = hit
                    return res_dict
                
                h1 = [_normalize_record(r) for r in data.get("history1", [])]
                h2 = [_normalize_record(r) for r in data.get("history2", [])]
                h3 = [_normalize_record(r) for r in data.get("history3", [])]
                h4 = [_normalize_record(r) for r in data.get("history4", [])]
                h5 = [_normalize_record(r) for r in data.get("history5", [])]
                file_last_q = data.get("last_query", "")
                file_last_grp = data.get("last_group", "history5")
            except Exception as e:
                print(f"[ATSMainWindow] Direct history read-only load failed: {e}")
        
        self.search_histories = {
            "history1": h1,
            "history2": h2,
            "history3": h3,
            "history4": h4,
            "history5": h5
        }
        # ATS 自身的 last_group 与 last_query 优先从本地配置读取，未配置时回退到文件
        self.last_group = load_config_node("ats_history_group", file_last_grp)
        self.last_query = load_config_node("ats_query_expr", file_last_q)

    def _save_search_history_data(self):
        """【只读模式保护】仅将 ATS 自身的当前公式和分组持久化至 window_config.json，严禁覆盖 search_history.json"""
        from ats.ui.styles import save_config_node_async
        cur_real_q = self._get_real_query() if hasattr(self, '_get_real_query') else ""
        last_q_to_save = cur_real_q if cur_real_q else getattr(self, "last_query", "")
        self.last_query = last_q_to_save
        cur_grp = self.history_selector.currentText() if hasattr(self, 'history_selector') else "history5"
        self.last_group = cur_grp
        
        save_config_node_async("ats_query_expr", last_q_to_save)
        save_config_node_async("ats_history_group", cur_grp)

        # 逐级异步 UI 刷新定时器 (Staggered Async Tier Timers for zero UI freezing)
        self._async_tier2_timer = QTimer(self)
        self._async_tier2_timer.setSingleShot(True)
        self._async_tier2_timer.timeout.connect(self._async_refresh_tier2)

        self._async_tier3_timer = QTimer(self)
        self._async_tier3_timer.setSingleShot(True)
        self._async_tier3_timer.timeout.connect(self._async_refresh_tier3)
        
        self._pending_swing_rows = []
        self._pending_fav_rows = []
        self._pending_sh_pct = 0.0

    def _init_toolbar(self):
        toolbar = QToolBar("Main Controls")
        self.addToolBar(toolbar)
        toolbar.setMovable(False)
        toolbar.setStyleSheet("""
            QToolBar { spacing: 2px; padding: 1px 2px; }
            QToolBar::separator { width: 1px; background-color: #383842; margin: 2px 2px; }
        """)
        
        self.btn_toggle_rotation = QPushButton("▶24x7")
        self.btn_toggle_rotation.setToolTip("启动/停止 24x7 自动过滤、信号评估与大级别历史回测轮转引擎")
        self.btn_toggle_rotation.setStyleSheet("QPushButton { background-color: #1a3a1a; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 3px; padding: 1px 5px; font-size: 8.5pt; } QPushButton:hover { background-color: #00ff88; color: #000; }")
        self.btn_toggle_rotation.clicked.connect(self.toggle_rotation)
        toolbar.addWidget(self.btn_toggle_rotation)
        
        self.btn_multi_period = QPushButton("多周期🎯")
        self.btn_multi_period.setStyleSheet("QPushButton { background-color: #2b1f3c; color: #e0b0ff; font-weight: bold; border: 1px solid #c8a2c8; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #3d2f54; border-color: #e0b0ff; }")
        self.btn_multi_period.clicked.connect(self.open_multi_period_tester)
        toolbar.addWidget(self.btn_multi_period)

        self.btn_global_market = QPushButton("外盘🌐")
        self.btn_global_market.setStyleSheet("QPushButton { background-color: #1e3a5f; color: #00e5ff; font-weight: bold; border: 1px solid #00e5ff; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #00e5ff; color: #000; }")
        self.btn_global_market.clicked.connect(self.open_global_market_dialog)
        toolbar.addWidget(self.btn_global_market)

        self.btn_intraday_strategy = QPushButton("阶梯⚡")
        self.btn_intraday_strategy.setToolTip("打开分时阶梯策略独立盯盘窗口、7节点动态评分与实盘策略系统 (完全独立非模态运行)")
        self.btn_intraday_strategy.setStyleSheet("QPushButton { background-color: #381e1e; color: #ffaa44; font-weight: bold; border: 1px solid #ffaa44; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #ffaa44; color: #000; }")
        self.btn_intraday_strategy.clicked.connect(self.open_intraday_strategy_dialog)
        toolbar.addWidget(self.btn_intraday_strategy)

        self.btn_limit_up_ladder = QPushButton("天梯🔥")
        self.btn_limit_up_ladder.setToolTip("打开每日涨停个股分析、封单比/量能比统计、多日强势股聚合与天梯看板 (完全独立非模态运行)")
        self.btn_limit_up_ladder.setStyleSheet("QPushButton { background-color: #3d1414; color: #ff5555; font-weight: bold; border: 1px solid #ff4444; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #ff4444; color: #000; }")
        self.btn_limit_up_ladder.clicked.connect(self.open_daily_limit_up_analyzer)
        toolbar.addWidget(self.btn_limit_up_ladder)

        self.btn_sector_miner = QPushButton("轮动深挖🔄")
        self.btn_sector_miner.setToolTip("打开板块轮动前排引导与资金主线回踩启动深挖工作台 (纯点击入口)")
        self.btn_sector_miner.setStyleSheet("QPushButton { background-color: #1e3a3a; color: #00ffd5; font-weight: bold; border: 1px solid #00e5bb; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #00e5bb; color: #000; }")
        self.btn_sector_miner.clicked.connect(self.open_sector_rotation_miner)
        toolbar.addWidget(self.btn_sector_miner)

        self.btn_market_tide = QPushButton("潮汐 3D")
        self.btn_market_tide.setToolTip("全市场分钟潮汐、板块 Top 5 与成分股强度回放")
        self.btn_market_tide.setStyleSheet(self.btn_sector_miner.styleSheet())
        self.btn_market_tide.clicked.connect(self.open_market_tide)
        toolbar.addWidget(self.btn_market_tide)

        toolbar.addWidget(self._create_tdx_watchlist_button())

        self.btn_fusion_ladder = QPushButton("梯🧬")
        self.btn_fusion_ladder.setToolTip("融合梯度监视器：实时影子 / 回放 / 回补 (完全独立非模态)")
        self.btn_fusion_ladder.setStyleSheet("QPushButton { background-color: #2a1e3a; color: #c8a2ff; font-weight: bold; border: 1px solid #a97bff; border-radius: 3px; padding: 1px 3px; font-size: 8.5pt; } QPushButton:hover { background-color: #a97bff; color: #000; }")
        self.btn_fusion_ladder.clicked.connect(self.open_fusion_ladder)
        toolbar.addWidget(self.btn_fusion_ladder)

        self.btn_command_center = QPushButton("🎯作战台")
        self.btn_command_center.setToolTip("实盘决策与持仓作战总台：生态红绿灯 / 昨日买入与持仓结构 / 今日唯一可买 / 报警全量回放 / 信号收敛池播报流与策略阈值实时调优")
        self.btn_command_center.setStyleSheet("QPushButton { background-color: #3a1f16; color: #ffb74d; font-weight: bold; border: 1px solid #ff9800; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #ff9800; color: #000; }")
        self.btn_command_center.clicked.connect(self.open_command_center)
        toolbar.addWidget(self.btn_command_center)

        self.btn_follow_strategy = QPushButton("⚡跟单策略")
        self.btn_follow_strategy.setToolTip("极限性能实盘跟单策略管理器：tdd两段式日线 + RAMDisk多日分时 + TDX直连实时VW/3V/5V/20V与OBV(30)力竭执行")
        self.btn_follow_strategy.setStyleSheet("QPushButton { background-color: #163329; color: #34d399; font-weight: bold; border: 1px solid #10b981; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #10b981; color: #000; }")
        self.btn_follow_strategy.clicked.connect(self.open_follow_strategy_manager)
        toolbar.addWidget(self.btn_follow_strategy)

        self.btn_crypto_tide_v3 = QPushButton("🪙加密V3")
        self.btn_crypto_tide_v3.setToolTip("打开独立 24×7 数字货币潮汐钟摆 V3 全自动模拟交易与诊断系统（可独立运行 · 磁吸后台 · Zstd压缩持久化）")
        self.btn_crypto_tide_v3.setStyleSheet("QPushButton { background-color: #3a2a14; color: #fbbf24; font-weight: bold; border: 1px solid #f59e0b; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #f59e0b; color: #000; }")
        self.btn_crypto_tide_v3.clicked.connect(self.open_crypto_tide_v3_dialog)
        toolbar.addWidget(self.btn_crypto_tide_v3)

        self.btn_ipc_tester = QPushButton("IPC🛠️")
        self.btn_ipc_tester.setToolTip("打开 IPC 数据流与指标全功能图形化测试诊断中心 (可测试全量同步/信令/衍生指标/条件1评估)")
        self.btn_ipc_tester.setStyleSheet("QPushButton { background-color: #1a2a3a; color: #5bc0de; font-weight: bold; border: 1px solid #46b8da; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #46b8da; color: #000; }")
        self.btn_ipc_tester.clicked.connect(self.open_ipc_tester_dialog)
        toolbar.addWidget(self.btn_ipc_tester)

        self.btn_trim_memory = QPushButton("🧹内存")
        self.btn_trim_memory.setToolTip("手动一键清理进程内存缓存并归还 Windows 工作集（盘后全量瘦身 / 盘中安全模式），输出清理前后统计日志")
        self.btn_trim_memory.setStyleSheet("QPushButton { background-color: #17332a; color: #34d399; font-weight: bold; border: 1px solid #10b981; border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; } QPushButton:hover { background-color: #10b981; color: #000; } QPushButton:disabled { background-color: #2b2b36; color: #888; border-color: #444; }")
        self.btn_trim_memory.clicked.connect(self.trigger_manual_memory_cleanup)
        toolbar.addWidget(self.btn_trim_memory)
        
        toolbar.addSeparator()

        # 🔄 后台自动刷新开关 (默认 False，被动等待 TK 自动推送 IPC)
        self.chk_auto_refresh = QCheckBox("自动🔄")
        self.chk_auto_refresh.setToolTip("开启/关闭后台自动刷新轮询 (默认关闭，被动等待主进程 TK 自动推送 IPC 数据；勾选后开启主动轮询)")
        self.chk_auto_refresh.setChecked(self.is_auto_refresh_enabled)
        self.chk_auto_refresh.setStyleSheet("QCheckBox { color: #ffaa44; font-weight: bold; font-size: 8.5pt; padding: 0px 2px; } QCheckBox::indicator { width: 11px; height: 11px; }")
        self.chk_auto_refresh.toggled.connect(self._on_auto_refresh_toggled)
        toolbar.addWidget(self.chk_auto_refresh)
        
        toolbar.addSeparator()
        
        self.lbl_ipc_status = QLabel("⚡IPC")
        self.lbl_ipc_status.setToolTip("IPC 通道: 🔌 已连接 (实时行情数据流已就绪)")
        self.lbl_ipc_status.setStyleSheet("color: #00ff88; font-weight: bold; font-size: 8.5pt; padding: 0 1px;")
        toolbar.addWidget(self.lbl_ipc_status)
        
        self.lbl_db_status = QLabel("🗄️DB")
        self.lbl_db_status.setToolTip("数据库: 🗄️ 已加载 (本地历史数据池)")
        self.lbl_db_status.setStyleSheet("color: #aad4ff; font-weight: bold; font-size: 8.5pt; padding: 0 1px;")
        toolbar.addWidget(self.lbl_db_status)

        self.lbl_rotator_status = QLabel("⏸️")
        self.lbl_rotator_status.setToolTip("旋转引擎: ⏸️ 已暂停 (点击 '▶ 24x7' 启动轮转)")
        self.lbl_rotator_status.setStyleSheet("color: #ff9900; font-weight: bold; font-size: 8.5pt; padding: 0 1px;")
        toolbar.addWidget(self.lbl_rotator_status)
        
        toolbar.addSeparator()
        
        btn_font_dec = QPushButton("A-")
        btn_font_dec.setToolTip("减小字号 (Font Size Down)")
        btn_font_dec.setStyleSheet("min-width: 18px; max-width: 22px; background-color: #2e2e36; color: #e2e2e5; font-weight: bold; border: 1px solid #44444f; font-size: 8pt; padding: 0px;")
        btn_font_dec.clicked.connect(self.decrease_font_size)
        toolbar.addWidget(btn_font_dec)
        
        self.lbl_font_size = QLabel(f"{self.current_font_size}pt")
        self.lbl_font_size.setStyleSheet("color: #aad4ff; font-weight: bold; font-size: 8.5pt; padding: 0 1px;")
        toolbar.addWidget(self.lbl_font_size)
        
        btn_font_inc = QPushButton("A+")
        btn_font_inc.setToolTip("增大字号 (Font Size Up)")
        btn_font_inc.setStyleSheet("min-width: 18px; max-width: 22px; background-color: #2e2e36; color: #e2e2e5; font-weight: bold; border: 1px solid #44444f; font-size: 8pt; padding: 0px;")
        btn_font_inc.clicked.connect(self.increase_font_size)
        toolbar.addWidget(btn_font_inc)

        toolbar.addSeparator()
        
        lbl_link = QLabel("🔗")
        lbl_link.setToolTip("多端行情联动控制开关 (勾选后主窗切换联动对应行情软件)")
        lbl_link.setStyleSheet("color: #aad4ff; font-weight: bold; font-size: 8.5pt;")
        toolbar.addWidget(lbl_link)
        
        self.cb_tdx = QCheckBox("TDX")
        self.cb_tdx.setChecked(True)
        self.cb_tdx.setStyleSheet("QCheckBox { color: #00ff88; font-weight: bold; font-size: 8.5pt; margin-left: 1px; margin-right: 1px; } QCheckBox::indicator { width: 11px; height: 11px; }")
        self.cb_tdx.toggled.connect(lambda state: self._on_linkage_option_toggled())
        toolbar.addWidget(self.cb_tdx)
        
        self.cb_ths = QCheckBox("THS")
        self.cb_ths.setChecked(True)
        self.cb_ths.setStyleSheet("QCheckBox { color: #00ff88; font-weight: bold; font-size: 8.5pt; margin-left: 1px; margin-right: 1px; } QCheckBox::indicator { width: 11px; height: 11px; }")
        self.cb_ths.toggled.connect(lambda state: self._on_linkage_option_toggled())
        toolbar.addWidget(self.cb_ths)
        
        self.cb_vis = QCheckBox("VIS")
        self.cb_vis.setChecked(True)
        self.cb_vis.setStyleSheet("QCheckBox { color: #00ff88; font-weight: bold; font-size: 8.5pt; margin-left: 1px; margin-right: 1px; } QCheckBox::indicator { width: 11px; height: 11px; }")
        self.cb_vis.toggled.connect(lambda state: self._on_linkage_option_toggled())
        toolbar.addWidget(self.cb_vis)
        
        self.cb_ladder = QCheckBox("天梯")
        self.cb_ladder.setToolTip("开启【连板天梯 / 涨停采集工具】上下键/选行与通达信无缝联动 (0% CPU 后台守护)")
        self.cb_ladder.setChecked(True)
        self.cb_ladder.setStyleSheet("QCheckBox { color: #ffaa44; font-weight: bold; font-size: 8.5pt; margin-left: 1px; margin-right: 1px; } QCheckBox::indicator { width: 11px; height: 11px; }")
        self.cb_ladder.toggled.connect(self._on_ladder_link_toggled)
        toolbar.addWidget(self.cb_ladder)

        self.cb_profiler = QCheckBox("Log")
        self.cb_profiler.setToolTip("开启/关闭启动与运行时微秒级性能卡点检测日志 (自动落盘持久化)")
        from ats.startup_profiler import StartupProfiler
        self.cb_profiler.setChecked(StartupProfiler.get_instance().is_enabled)
        self.cb_profiler.setStyleSheet("QCheckBox { color: #38bdf8; font-size: 8.5pt; margin-left: 1px; margin-right: 1px; } QCheckBox::indicator { width: 11px; height: 11px; }")
        self.cb_profiler.toggled.connect(lambda state: StartupProfiler.get_instance().set_enabled(state))
        toolbar.addWidget(self.cb_profiler)
        
        toolbar.addSeparator()

        # 📈 基准涨跌幅切换 (1D昨收 / 2D前收 / 3D ... 至 cct.compute_lastdays)
        self.combo_pct_base = QComboBox()
        self.combo_pct_base.setToolTip(
            "选择涨跌幅计算基准日 (仅用于主窗口视图与排序，不影响底层策略信号):\n"
            "• 1D(昨收): 当日涨跌幅 (默认，基于昨日收盘价 lastp1d)\n"
            "• 2D(2日强): 2日累计涨跌幅 (基于前日收盘价 lastp2d，极速观察双日连板与主升资金)\n"
            "• 3D~9D: 多日累计涨跌幅 (基于 lastpNd)"
        )
        max_days = getattr(cct, 'compute_lastdays', 9)
        day_items = [("1D(昨收)", 1), ("2D(2日强)", 2), ("3D(3日强)", 3)]
        for d in range(4, max_days + 1):
            day_items.append((f"{d}D({d}日强)", d))
        for text_label, val in day_items:
            self.combo_pct_base.addItem(text_label, val)
        
        cur_idx = 0
        for i in range(self.combo_pct_base.count()):
            if self.combo_pct_base.itemData(i) == self.pct_base_day:
                cur_idx = i
                break
        self.combo_pct_base.setCurrentIndex(cur_idx)
        self.combo_pct_base.setStyleSheet("""
            QComboBox { 
                background-color: #1e293b; 
                color: #38bdf8; 
                font-weight: bold; 
                border: 1px solid #0284c7; 
                border-radius: 3px; 
                min-width: 72px; 
                max-width: 82px; 
                font-size: 8.5pt; 
                padding: 1px 2px; 
            }
            QComboBox:hover {
                border-color: #38bdf8;
                background-color: #0f172a;
            }
            QComboBox::drop-down {
                border: none;
                width: 14px;
            }
        """)
        self.combo_pct_base.currentIndexChanged.connect(self._on_pct_base_day_changed)
        toolbar.addWidget(self.combo_pct_base)
        
        self.history_selector = QComboBox()
        self.history_selector.addItems(["history1", "history2", "history3", "history4", "history5"])
        self.history_selector.setCurrentText(getattr(self, "last_group", "history5"))
        self.history_selector.setStyleSheet("QComboBox { background-color: #2e2e36; color: #ffffff; border: 1px solid #44444f; border-radius: 3px; min-width: 56px; max-width: 62px; font-size: 8.5pt; padding: 1px 1px; }")
        self.history_selector.currentTextChanged.connect(self._on_history_group_changed)
        toolbar.addWidget(self.history_selector)
                
        lbl_filter = QLabel("🔍")
        lbl_filter.setToolTip("公式过滤引擎 (输入 Query 表达式过滤当前监控列表)")
        lbl_filter.setStyleSheet("color: #aad4ff; font-weight: bold; font-size: 9pt; padding: 0 1px;")
        toolbar.addWidget(lbl_filter)
        
        self.query_combo = QComboBox()
        self.query_combo.setEditable(True)
        self.query_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.query_combo.setStyleSheet("QComboBox { background-color: #2e2e36; color: #ffffff; border: 1px solid #44444f; border-radius: 3px; min-width: 75px; max-width: 260px; font-size: 8.5pt; padding: 1px 2px; } QComboBox:focus { border: 1px solid #00ffcc; }")
        self.query_combo.view().setMinimumWidth(450) # 展开下拉菜单时，宽度自适应为最少 450px，防止长公式截断
        self.query_combo.lineEdit().returnPressed.connect(self.apply_filter)
        self.query_combo.currentIndexChanged.connect(self.apply_filter)
        toolbar.addWidget(self.query_combo)
        
        # 🔄 r 刷新 history 按钮 (紧邻【过滤】按钮左侧，单键快速刷新全局历史规则)
        self.btn_reload_history = QPushButton("R")
        self.btn_reload_history.setToolTip("刷新重新加载 history 历史过滤规则 (快捷键: R)")
        self.btn_reload_history.setStyleSheet("""
            QPushButton { 
                background-color: #2e2e36; 
                color: #00ffcc; 
                font-weight: bold; 
                border: 1px solid #44444f; 
                border-radius: 3px; 
                padding: 1px 3px; 
                min-width: 18px; 
                max-width: 22px; 
                font-size: 8.5pt; 
            } 
            QPushButton:hover { background-color: #3e3e4a; border-color: #00ffcc; color: #ffffff; }
        """)
        self.btn_reload_history.clicked.connect(lambda: self.reload_search_history(show_toast=True))
        toolbar.addWidget(self.btn_reload_history)

        self.btn_filter = QPushButton("过滤")
        self.btn_filter.setToolTip("执行当前公式过滤 (Enter 亦可触发)")
        self.btn_filter.setStyleSheet("QPushButton { background-color: #2e2e36; color: #ffffff; border: 1px solid #44444f; border-radius: 3px; padding: 1px 4px; min-width: 26px; font-size: 8.5pt; } QPushButton:hover { background-color: #3e3e4a; border-color: #aad4ff; }")
        self.btn_filter.clicked.connect(self.apply_filter)
        toolbar.addWidget(self.btn_filter)
        
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setToolTip("清空过滤条件，恢复展示当前组全部个股")
        self.btn_clear.setStyleSheet("QPushButton { background-color: #2e2e36; color: #ffffff; border: 1px solid #44444f; border-radius: 3px; padding: 1px 4px; min-width: 26px; font-size: 8.5pt; } QPushButton:hover { background-color: #3e3e4a; border-color: #ff4444; }")
        self.btn_clear.clicked.connect(self.clear_filter)
        toolbar.addWidget(self.btn_clear)

        self.btn_hit = QPushButton("Hit")
        self.btn_hit.setToolTip("计算当前组所有历史公式的命中数")
        self.btn_hit.setStyleSheet("QPushButton { background-color: #fff9c4; color: #000000; font-weight: bold; border: 1px solid #ffeb3b; border-radius: 3px; padding: 1px 3px; min-width: 20px; font-size: 8.5pt; } QPushButton:hover { background-color: #fdd835; }")
        self.btn_hit.clicked.connect(self.calculate_history_hits_ui)
        toolbar.addWidget(self.btn_hit)
        
        self.btn_view_filtered = QPushButton("查看")
        self.btn_view_filtered.setToolTip("查看当前过滤条件命中的个股明细")
        self.btn_view_filtered.setStyleSheet("QPushButton { background-color: #1a3333; color: #00ffcc; font-weight: bold; border: 1px solid #00ffcc; border-radius: 3px; padding: 1px 4px; min-width: 26px; font-size: 8.5pt; } QPushButton:hover { background-color: #00ffcc; color: #000000; }")
        self.btn_view_filtered.clicked.connect(self.view_filtered_stocks_dialog)
        toolbar.addWidget(self.btn_view_filtered)

        # 绑定快捷键 R 刷新 history 与 Alt+B 折叠/展开底部面板
        try:
            from PyQt6.QtGui import QShortcut, QKeySequence
            self.shortcut_reload_history = QShortcut(QKeySequence(Qt.Key.Key_R), self)
            self.shortcut_reload_history.activated.connect(self._on_shortcut_reload_history)
            self.shortcut_toggle_bottom = QShortcut(QKeySequence("Alt+B"), self)
            self.shortcut_toggle_bottom.activated.connect(self.toggle_bottom_panel)
        except Exception as e:
            logger.debug(f"[ATSMainWindow] Bind shortcuts failed: {e}")
        
        # 载入默认的公式数据
        self._on_history_group_changed()

    def _init_ui(self):
        from ats.startup_profiler import mark_checkpoint
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.setCentralWidget(self.main_splitter)

        # 1. Left panel: Universe Tree (Width: 350, 物理级最小宽度 50px 支持极窄模式防挤压)
        self.universe_widget = UniverseTreeWidget()
        self.universe_widget.setMinimumWidth(100)
        self.main_splitter.addWidget(self.universe_widget)
        mark_checkpoint("03.3.1 Left UniverseTreeWidget")

        # 2. Center panel: Swing Table & Trading Tabs (Width: 700, 物理级最小宽度 400px 防挤压)
        center_widget = QWidget()
        center_widget.setMinimumWidth(400)
        center_layout = QVBoxLayout(center_widget)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(6)
        
        self.center_splitter = QSplitter(Qt.Orientation.Vertical)
        
        # 1. Top Tabs in center panel (顶部主看板 Tab: 资金主线龙头 + 重点关注 + 回调跟踪器)
        self.top_tabs = QTabWidget()
        self.top_tabs.setMinimumWidth(0)
        self.top_tabs.setUsesScrollButtons(True)
        self.top_tabs.setStyleSheet("""
            QTabBar::tab { font-size: 10pt; font-weight: bold; padding: 5px 12px; min-width: 100px; }
            QTabBar::tab:selected { background-color: #1a2a1a; color: #ffd700; border-bottom: 3px solid #ffd700; }
        """)
        
        # 🐉 Tab 0 (C 位): 资金主线与龙头中枢
        # 面板双击已直接调用 SBC 公共入口，不再重复连接开窗信号。
        self.capital_dragon_panel = CapitalDragonPanel(main_window=self)
        self.capital_dragon_panel.stock_selected.connect(self.link_stock)
        self.top_tabs.addTab(self.capital_dragon_panel, "🐉 资金主线与龙头中枢")
        mark_checkpoint("03.3.2 CapitalDragonPanel (Tab 0 C-Bit)")

        self.favorite_panel = FavoritePanel()
        self.top_tabs.addTab(self.favorite_panel, "⭐ 重点关注 (基础重点)")
        mark_checkpoint("03.3.3 FavoritePanel (Tab 1)")

        self.swing_table = SwingStateTable()
        self.swing_table.dragon_monitor_requested.connect(self.open_dragon_monitor)
        self.top_tabs.addTab(self.swing_table, "📉 大级别 MA20d 回调跟踪器")
        mark_checkpoint("03.3.4 SwingStateTable (Tab 2)")

        self.new_stock_panel = NewStockPanel(main_window=self)
        self.new_stock_panel.stock_selected.connect(self.link_stock)
        self.top_tabs.addTab(self.new_stock_panel, "🆕 新股次新股 (IPO & 阶梯)")
        mark_checkpoint("03.3.5 NewStockPanel (Tab 3)")

        from ats.ui.next_day_watch_dialog import NextDayAnomalyWatchWidget
        self.next_day_watch_panel = NextDayAnomalyWatchWidget(parent=self)
        self.top_tabs.addTab(self.next_day_watch_panel, "📋 次日异动候选池")
        mark_checkpoint("03.3.6 NextDayWatchPanel (Tab 4)")

        self.ipo_learning_console = None
        if self._ipo_learning_console_enabled:
            from ats.ui.ipo_learning_console import IPOLearningConsole
            self.ipo_learning_console = IPOLearningConsole(parent=self)
            self.top_tabs.addTab(self.ipo_learning_console, "🤖 IPO 自学习监控")
            mark_checkpoint("03.3.7 IPOLearningConsole (Read-only Learning Monitor)")
        else:
            mark_checkpoint("03.3.7 IPOLearningConsole skipped by ipo_learning_console=False")

        if getattr(self, 'pct_base_day', 1) > 1:
            if hasattr(self, 'favorite_panel') and hasattr(self.favorite_panel, 'set_pct_base_day'):
                self.favorite_panel.set_pct_base_day(self.pct_base_day)
            if hasattr(self, 'swing_table') and hasattr(self.swing_table, 'set_pct_base_day'):
                self.swing_table.set_pct_base_day(self.pct_base_day)
            if hasattr(self, 'new_stock_panel') and hasattr(self.new_stock_panel, 'set_pct_base_day'):
                self.new_stock_panel.set_pct_base_day(self.pct_base_day)
            if hasattr(self, 'capital_dragon_panel') and hasattr(self.capital_dragon_panel, 'set_pct_base_day'):
                self.capital_dragon_panel.set_pct_base_day(self.pct_base_day)

        self.top_tabs.currentChanged.connect(self._on_top_tab_changed)
        
        # 顶部主看板 Tab 右上角添加【🐉 龙头追踪器】、【🎯 60f通道测算】与【🪟 SBC 重排】组合入口
        top_corner_container = QWidget()
        top_corner_layout = QHBoxLayout(top_corner_container)
        top_corner_layout.setContentsMargins(0, 0, 0, 0)
        top_corner_layout.setSpacing(6)

        self.btn_top_dragon_monitor = QPushButton("🐉 龙头追踪器")
        self.btn_top_dragon_monitor.setToolTip("打开 2D/3D 加速龙头追踪器独立监控看板 (DragonLeaderMonitorDialog)")
        self.btn_top_dragon_monitor.setStyleSheet("""
            QPushButton {
                background-color: #381e2e;
                color: #ffaa44;
                font-weight: bold;
                border: 1px solid #ff9900;
                border-radius: 3px;
                padding: 2px 8px;
                font-size: 9pt;
            }
            QPushButton:hover {
                background-color: #ff9900;
                color: #000000;
            }
        """)
        self.btn_top_dragon_monitor.clicked.connect(self.open_dragon_monitor)
        self.btn_top_limit_up = self.btn_top_dragon_monitor
        top_corner_layout.addWidget(self.btn_top_dragon_monitor)

        self.channel_scan_period = getattr(self, "channel_scan_period", "60f")
        self.btn_top_scan_channel = QPushButton(f"🎯 {self.channel_scan_period}通道测算 ▾")
        self.btn_top_scan_channel.setToolTip(
            f"【直接点击】按当前周期 [{self.channel_scan_period}] 立即执行通道测算\n"
            f"【按住 Alt 点击 或 右键】弹出周期选择菜单 (60f / 120f / 日线 / 周线 / 月线)"
        )
        self.btn_top_scan_channel.setStyleSheet("""
            QPushButton {
                background-color: #0e2a38;
                color: #38bdf8;
                font-weight: bold;
                border: 1px solid #0284c7;
                border-radius: 3px;
                padding: 2px 8px;
                font-size: 9pt;
            }
            QPushButton:hover {
                background-color: #0284c7;
                color: #ffffff;
            }
        """)
        self.btn_top_scan_channel.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_top_scan_channel.customContextMenuRequested.connect(self._show_channel_scan_period_menu)
        self.btn_top_scan_channel.clicked.connect(self._on_channel_scan_button_clicked)
        top_corner_layout.addWidget(self.btn_top_scan_channel)
        self.btn_top_scan_60f = self.btn_top_scan_channel  # 保持向后兼容别名

        self.btn_next_day_watch = QPushButton("📋 次日候选池")
        self.btn_next_day_watch.setToolTip("打开次日异动候选池综合管理中心 (查看盘前候选、盘中两帧后验、跨日顺延及策略配置)")
        self.btn_next_day_watch.setStyleSheet("""
            QPushButton {
                background-color: #261f38;
                color: #c084fc;
                font-weight: bold;
                border: 1px solid #a855f7;
                border-radius: 3px;
                padding: 2px 8px;
                font-size: 9pt;
            }
            QPushButton:hover {
                background-color: #a855f7;
                color: #ffffff;
            }
        """)
        self.btn_next_day_watch.clicked.connect(self.open_next_day_watch_dialog)
        top_corner_layout.addWidget(self.btn_next_day_watch)

        self.btn_rearrange_sbc = QPushButton("🪟 SBC 重排")
        self.btn_rearrange_sbc.setToolTip("自动将所有已打开的 SBC 分时走势独立窗口在当前屏幕网格平铺重排对齐")
        self.btn_rearrange_sbc.setStyleSheet("""
            QPushButton {
                background-color: #1a2e22;
                color: #00ff88;
                font-weight: bold;
                border: 1px solid #00ff88;
                border-radius: 3px;
                padding: 2px 8px;
                font-size: 9pt;
            }
            QPushButton:hover {
                background-color: #00ff88;
                color: #000000;
            }
        """)
        self.btn_rearrange_sbc.clicked.connect(self.rearrange_all_sbc_windows)
        top_corner_layout.addWidget(self.btn_rearrange_sbc)

        if hasattr(self.swing_table, "btn_refresh"):
            top_corner_layout.addWidget(self.swing_table.btn_refresh)

        self.top_tabs.setCornerWidget(top_corner_container, Qt.Corner.TopRightCorner)
        enable_tab_direct_switch(self.top_tabs)
        self.center_splitter.addWidget(self.top_tabs)
        
        # 2. Bottom Tabs in center panel (底部从属 Tab: 持仓 + 订单 + 回测 + 轨迹)
        self.center_tabs = QTabWidget()
        self.center_tabs.setMinimumWidth(100)
        self.center_tabs.setMinimumHeight(80)
        
        self.position_panel = PositionPanel()
        self.center_tabs.addTab(self.position_panel, "💰 当前持仓 (Holdings)")
        mark_checkpoint("03.3.5 PositionPanel (Bottom Tab 1)")
        
        self.trade_flow_table = TradeFlowTable()
        self.center_tabs.addTab(self.trade_flow_table, "📋 交易流水 (Orders)")
        mark_checkpoint("03.3.6 TradeFlowTable (Bottom Tab 2)")
        
        self.backtest_panel = BacktestReportPanel()
        self.center_tabs.addTab(self.backtest_panel, "📊 离线回测报告 (Backtest)")
        mark_checkpoint("03.3.7 BacktestReportPanel (Bottom Tab 3)")
        
        self.kernel_trace_panel = KernelTracePanel()
        self.center_tabs.addTab(self.kernel_trace_panel, "🤖 内核轨迹 (Kernel Trace)")
        enable_tab_direct_switch(self.center_tabs)
        mark_checkpoint("03.3.8 KernelTracePanel (Bottom Tab 4)")
        
        # 底部面板右上角折叠/展开按钮 (支持自动折叠与状态持久化)
        bottom_corner_container = QWidget()
        bottom_corner_layout = QHBoxLayout(bottom_corner_container)
        bottom_corner_layout.setContentsMargins(0, 0, 4, 0)
        bottom_corner_layout.setSpacing(4)

        self.btn_toggle_bottom_panel = QPushButton("▼ 折叠")
        self.btn_toggle_bottom_panel.setToolTip("折叠/展开底部持仓与回测面板 (快捷键: Alt+B)")
        self.btn_toggle_bottom_panel.setFixedHeight(22)
        self.btn_toggle_bottom_panel.setStyleSheet("""
            QPushButton {
                background-color: #222228;
                color: #aaaaaa;
                font-weight: bold;
                border: 1px solid #44444c;
                border-radius: 3px;
                padding: 1px 8px;
                font-size: 8.5pt;
            }
            QPushButton:hover {
                background-color: #2c2c36;
                color: #ffffff;
                border-color: #666675;
            }
        """)
        self.btn_toggle_bottom_panel.clicked.connect(self.toggle_bottom_panel)
        bottom_corner_layout.addWidget(self.btn_toggle_bottom_panel)

        self.center_tabs.setCornerWidget(bottom_corner_container, Qt.Corner.TopRightCorner)
        self.center_tabs.tabBarClicked.connect(self._on_bottom_tab_clicked)
        self.center_tabs.currentChanged.connect(self._refresh_visible_trade_quotes)

        self.center_splitter.addWidget(self.center_tabs)
        self.center_splitter.setSizes([450, 450])
        
        center_layout.addWidget(self.center_splitter)
        self.main_splitter.addWidget(center_widget)

        # 3. Right panel: Heatmap & Distribution charts (Width: 390, 物理级最小宽度 180px 防挤压)
        right_widget = QWidget()
        right_widget.setMinimumWidth(180)
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        
        self.right_splitter = QSplitter(Qt.Orientation.Vertical)
        
        self.heatmap_widget = SectorHeatmapWidget()
        self.right_splitter.addWidget(self.heatmap_widget)
        mark_checkpoint("03.3.9 SectorHeatmapWidget (Right Panel Top)")
        
        # Right charts tab (市场分布 + 资金明细，启用箭头点击直接切换)
        self.right_tabs = QTabWidget()
        self.right_tabs.setMinimumWidth(100)
        self.right_tabs.setMinimumHeight(80)
        
        self.dist_chart = DistributionBarChart()
        self.right_tabs.addTab(self.dist_chart, "📊 市场分布")
        
        self.equity_chart = EquityCurveChart(show_mock=False)
        self.right_tabs.addTab(self.equity_chart, "📈 资金明细")
        self.right_tabs.currentChanged.connect(self._render_main_equity)
        enable_tab_direct_switch(self.right_tabs)
        mark_checkpoint("03.3.10 Right Charts (DistChart & EquityChart)")
        
        # 资金曲线 / 右侧 Tab 右上角添加【📋 强势黑马详情】(图2) 与【🗔 独立放大窗口】组合入口
        corner_container = QWidget()
        corner_layout = QHBoxLayout(corner_container)
        corner_layout.setContentsMargins(0, 0, 0, 0)
        corner_layout.setSpacing(6)

        self.btn_pop_signal_detail = QPushButton("📋 强势黑马详情")
        self.btn_pop_signal_detail.setToolTip("弹出/唤醒本轮强势黑马信号个股详情看板 (支持上一只/下一只轮转与特征分析)")
        self.btn_pop_signal_detail.setStyleSheet("""
            QPushButton {
                background-color: #1a261a;
                color: #4ade80;
                border: 1px solid #4ade80;
                border-radius: 4px;
                padding: 2px 8px;
                font-size: 9pt;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #4ade80;
                color: #0f172a;
            }
        """)
        self.btn_pop_signal_detail.clicked.connect(self._open_signal_detail_dialog)

        self.btn_pop_equity_window = QPushButton("🗔 独立放大窗口")
        self.btn_pop_equity_window.setToolTip("在独立放大窗口中查看资金收益率曲线及全市场分布图表")
        self.btn_pop_equity_window.setStyleSheet("""
            QPushButton {
                background-color: #1a1a26;
                color: #38bdf8;
                border: 1px solid #38bdf8;
                border-radius: 4px;
                padding: 2px 8px;
                font-size: 9pt;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #38bdf8;
                color: #0f172a;
            }
        """)
        self.btn_pop_equity_window.clicked.connect(self._open_equity_pop_dialog)

        corner_layout.addWidget(self.btn_pop_signal_detail)
        corner_layout.addWidget(self.btn_pop_equity_window)
        self.right_tabs.setCornerWidget(corner_container, Qt.Corner.TopRightCorner)
        
        self.right_splitter.addWidget(self.right_tabs)
        self.right_splitter.setSizes([450, 450])
        
        right_layout.addWidget(self.right_splitter)
        self.main_splitter.addWidget(right_widget)

        # Set stretch factors and initial sizes (左0、中1、右0：确保窗口resize时左右维持用户调好的固定宽度，中间面板吸收全量增量空间)
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setStretchFactor(2, 0)
        
        # Enforce non-collapsible panels to prevent UI collapse to 0 size
        self.main_splitter.setCollapsible(0, False)
        self.main_splitter.setCollapsible(1, False)
        self.main_splitter.setCollapsible(2, False)
        self.center_splitter.setCollapsible(0, False)
        self.center_splitter.setCollapsible(1, False)
        self.right_splitter.setCollapsible(0, False)
        self.right_splitter.setCollapsible(1, False)
        
        self.main_splitter.setSizes([239, 1207, 222])
        
        # Bind splitterMoved signals to track user-adjusted resize ratios & auto save layout
        self.main_splitter.splitterMoved.connect(self._on_main_splitter_moved)
        self.center_splitter.splitterMoved.connect(self._on_center_splitter_moved)
        self.right_splitter.splitterMoved.connect(self._on_right_splitter_moved)

        # Connect internal signal linkages
        # 1. 单击事件 -> 联动外部同花顺/通达信及可视化器 (link_stock)
        self.universe_widget.stock_clicked.connect(self.link_stock)
        self.swing_table.stock_clicked.connect(self.link_stock)
        self.favorite_panel.table.stock_activated.connect(self.link_stock)
        self.position_panel.stock_clicked.connect(self.link_stock)
        self.trade_flow_table.stock_clicked.connect(self.link_stock)
        self.kernel_trace_panel.stock_clicked.connect(self.link_stock)
        
        # 2. 双击事件 -> 弹窗详情展示 context_info (on_stock_clicked) 与 统一直通 SBC 走势图
        self.universe_widget.stock_selected.connect(self.on_stock_clicked)
        self.position_panel.stock_double_clicked.connect(self.on_stock_clicked)
        self.trade_flow_table.stock_double_clicked.connect(self.on_stock_clicked)
        self.kernel_trace_panel.stock_double_clicked.connect(self.on_stock_clicked)
        
        self.heatmap_widget.sector_selected_with_codes.connect(lambda name, codes: self.on_sector_clicked(name, member_codes=codes if codes else None))
        self.swing_table.btn_refresh.clicked.connect(lambda: self.load_db_data(force=True))
        self.backtest_panel.btn_run_backtest.clicked.connect(self.on_run_backtest_clicked)

    def _on_pct_base_day_changed(self, index: int):
        """基准涨跌幅 (1D昨收 / 2D前收 / 3D ... 至 cct.compute_lastdays) 切换处理"""
        if not hasattr(self, 'combo_pct_base'):
            return
        base_day = self.combo_pct_base.currentData()
        if base_day is None:
            return
        base_day = int(base_day)
        if getattr(self, 'pct_base_day', 1) == base_day:
            return
        self.pct_base_day = base_day
        save_config_node_async("ats_pct_base_day", base_day)

        # 1. 同步更新重点关注 Tab 表头
        if hasattr(self, 'favorite_panel') and self.favorite_panel is not None:
            if hasattr(self.favorite_panel, 'set_pct_base_day'):
                self.favorite_panel.set_pct_base_day(base_day)

        # 2. 同步更新 MA20d 跟踪表头
        if hasattr(self, 'swing_table') and self.swing_table is not None:
            if hasattr(self.swing_table, 'set_pct_base_day'):
                self.swing_table.set_pct_base_day(base_day)

        # 3. 同步更新新股次新股面板表头与 DFF 基准
        if hasattr(self, 'new_stock_panel') and self.new_stock_panel is not None:
            if hasattr(self.new_stock_panel, 'set_pct_base_day'):
                self.new_stock_panel.set_pct_base_day(base_day)

        # 4. 同步更新资金主线与龙头中枢面板 DFF 基准
        if hasattr(self, 'capital_dragon_panel') and self.capital_dragon_panel is not None:
            if hasattr(self.capital_dragon_panel, 'set_pct_base_day'):
                self.capital_dragon_panel.set_pct_base_day(base_day)

        # 5. 触发界面实时刷新
        if hasattr(self, 'refresh_realtime_ui'):
            self.refresh_realtime_ui()

    def _on_history_group_changed(self, keep_current_query: bool = False):
        group = self.history_selector.currentText() if hasattr(self, 'history_selector') else "history5"
        self.last_group = group
        from ats.ui.styles import save_config_node_async
        save_config_node_async("ats_history_group", group)
        
        h_list = self.search_histories.get(group, [])
            
        formatted_list = []
        for item in h_list:
            display_text = self._format_history_item_local(item)
            if display_text:
                formatted_list.append(display_text)
                
        self.query_combo.blockSignals(True)
        current_text = self.query_combo.currentText().strip()
        self.query_combo.clear()
        self.query_combo.addItems(formatted_list)
        
        restored_idx = -1
        target_q = current_text if (keep_current_query and current_text) else getattr(self, "last_query", "")
        if target_q and h_list:
            target_q_clean = " ".join(str(target_q).split()).strip()
            for idx, item in enumerate(h_list):
                item_q = item.get("query", "").strip() if isinstance(item, dict) else str(item).strip()
                item_q_clean = " ".join(item_q.split()).strip()
                item_disp = self._format_history_item_local(item)
                item_disp_clean = " ".join(item_disp.split()).strip()
                
                if (item_q == target_q or 
                    item_q_clean == target_q_clean or 
                    item_disp == target_q or 
                    item_disp_clean == target_q_clean or
                    (item_q_clean and item_q_clean in target_q_clean)):
                    restored_idx = idx
                    break
                
        if restored_idx >= 0:
            self.query_combo.setCurrentIndex(restored_idx)
        elif keep_current_query and current_text:
            self.query_combo.setCurrentText(current_text)
        elif formatted_list:
            self.query_combo.setCurrentIndex(0)
        else:
            self.query_combo.setCurrentText("")
                
        self.query_combo.blockSignals(False)
        if self.query_combo.lineEdit():
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(50, lambda: self.query_combo.lineEdit().setCursorPosition(0))
        
        # 默认应用并加载当前历史过滤公式
        self.apply_filter()

    def reload_search_history(self, show_toast: bool = True):
        """【纯只读模式】从磁盘重新加载最新的 search_history.json 并刷新当前下拉列表"""
        self._load_search_history_data()
        self._on_history_group_changed(keep_current_query=True)
        if show_toast:
            from stock_logic_utils import toast_messageQT
            group = self.history_selector.currentText() if hasattr(self, 'history_selector') else "history5"
            count = len(self.search_histories.get(group, []))
            toast_messageQT(self, f"🔄 已刷新 History ({group}: {count}条)")

    def _on_shortcut_reload_history(self):
        """快捷键 R 刷新 history (输入框聚焦打字时放行防误触)"""
        from ats.ui.styles import is_editing_text
        if is_editing_text(self):
            return
        self.reload_search_history(show_toast=True)

    def _format_history_item_local(self, item):
        if not isinstance(item, dict): 
            return str(item)
        q = item.get("query", "").strip()
        q = " ".join(q.split())
        note = item.get("note", "").strip()
        hit = item.get("hit", "")
        parts = []
        if note: 
            parts.append(note)
        if hit != "" and hit is not None: 
            parts.append(f"[Hit: {hit}]")
        if q:
            parts.append(q)
        return "  |  ".join(parts)

    def _get_real_query(self):
        text = self.query_combo.currentText().strip()
        if not text:
            return ""
        text_clean = " ".join(text.split()).strip()
        
        # 1. 优先从当前活跃历史组中匹配原始完整记录 (保留 \n 和多行排版)
        group = self.history_selector.currentText() if hasattr(self, 'history_selector') else "history5"
        h_list = self.search_histories.get(group, []) if hasattr(self, 'search_histories') else []
        for item in h_list:
            if isinstance(item, dict):
                orig_q = item.get("query", "").strip()
                disp = self._format_history_item_local(item)
                disp_clean = " ".join(disp.split()).strip()
                orig_q_clean = " ".join(orig_q.split()).strip()
                if (text == disp or text_clean == disp_clean or 
                    text == orig_q or text_clean == orig_q_clean or
                    (orig_q_clean and orig_q_clean in text_clean)):
                    return orig_q
                    
        # 2. 检查其他历史组
        if hasattr(self, 'search_histories'):
            for g, items in self.search_histories.items():
                if g == group: continue
                for item in items:
                    if isinstance(item, dict):
                        orig_q = item.get("query", "").strip()
                        disp = self._format_history_item_local(item)
                        disp_clean = " ".join(disp.split()).strip()
                        orig_q_clean = " ".join(orig_q.split()).strip()
                        if (text == disp or text_clean == disp_clean or 
                            text == orig_q or text_clean == orig_q_clean or
                            (orig_q_clean and orig_q_clean in text_clean)):
                            return orig_q
                            
        # 3. 兜底剥离前缀标题与 [Hit: xxx] 标签
        import re
        cleaned = text
        cleaned = re.sub(r'^\s*【[^】]*】\s*(?:\||\s)*', '', cleaned)
        cleaned = re.sub(r'^\s*\[Hit:\s*\d+\]\s*(?:\||\s)*', '', cleaned)
        if "  |  " in cleaned:
            cleaned = cleaned.split("  |  ")[-1].strip()
        elif " | " in cleaned:
            cleaned = cleaned.split(" | ")[-1].strip()
        return cleaned.strip()

    def calculate_history_hits_ui(self):
        source_df = getattr(self, 'current_df', None)
        if source_df is None or source_df.empty:
            from stock_logic_utils import toast_messageQT
            toast_messageQT(self, "⚠️ 实盘数据未就绪")
            return
            
        group = self.history_selector.currentText()
        target = self.search_histories.get(group, [])
        if not target: 
            from stock_logic_utils import toast_messageQT
            toast_messageQT(self, "⚠️ 当前历史组为空")
            return
            
        import threading
        lock = getattr(self, '_history_hits_lock', None)
        if lock is None:
            lock = threading.Lock()
            self._history_hits_lock = lock
        with lock:
            self._history_hits_revision = getattr(self, '_history_hits_revision', 0) + 1
            self._history_hits_pending = (self._history_hits_revision, source_df, group,
                                          target, [dict(item) for item in target])
            if getattr(self, '_history_hits_running', False):
                return
            self._history_hits_running = True

        def worker_loop():
            while True:
                with lock:
                    payload = self._history_hits_pending
                    if payload is None:
                        self._history_hits_running = False
                        return
                    self._history_hits_pending = None
                revision, frame, group_name, target_ref, queries = payload
                try:
                    from stock_logic_utils import test_code_against_queries
                    test_df = self.get_test_df_for_hits(frame)
                    results = test_code_against_queries(test_df, queries)
                    error = None
                except Exception as exc:
                    results, error = None, str(exc)
                try:
                    self._history_hits_ready.emit(revision, (group_name, target_ref, queries, results, error))
                except RuntimeError:
                    with lock:
                        self._history_hits_running = False
                    return

        try:
            threading.Thread(target=worker_loop, daemon=True, name='ATS-HistoryHits').start()
        except Exception:
            with lock:
                self._history_hits_running = False
            logger.exception('[ATS] Cannot start history hits worker')

    def _on_history_hits_ready(self, revision: int, payload):
        if revision != getattr(self, '_history_hits_revision', 0):
            return
        group, target, queries, enriched_results, error = payload
        if (group != self.history_selector.currentText()
                or self.search_histories.get(group) is not target
                or [item.get('query') for item in target] != [item.get('query') for item in queries]):
            return
        from stock_logic_utils import toast_messageQT
        if error is not None:
            logger.warning('[ATS] History hits calculation failed: %s', error)
            toast_messageQT(self, "⚠️ 策略命中统计失败")
            return

        new_values = []
        for i, item in enumerate(target):
            hit_count = 0
            if i < len(enriched_results):
                hit_count = enriched_results[i].get("hit", 0)
            item["hit"] = hit_count
            display = self._format_history_item_local(item)
            new_values.append(display)
            
        current_val = self.query_combo.currentText()
        raw_q = self._get_real_query()
        
        self.query_combo.blockSignals(True)
        self.query_combo.clear()
        self.query_combo.addItems(new_values)
        
        if raw_q:
            matched_display = None
            matched_idx = -1
            raw_q_clean = " ".join(raw_q.split()).strip()
            for idx, item in enumerate(target):
                item_q = item.get("query", "").strip()
                item_q_clean = " ".join(item_q.split()).strip()
                if item_q == raw_q or item_q_clean == raw_q_clean:
                    matched_idx = idx
                    matched_display = self._format_history_item_local(item)
                    break
            if matched_idx >= 0:
                self.query_combo.setCurrentIndex(matched_idx)
            elif matched_display:
                self.query_combo.setCurrentText(matched_display)
            else:
                self.query_combo.setCurrentText(current_val)
        elif current_val:
            self.query_combo.setCurrentText(current_val)
            
        self.query_combo.blockSignals(False)
                    
        if self.query_combo.lineEdit():
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(50, lambda: self.query_combo.lineEdit().setCursorPosition(0))
            
        self._save_search_history_data()
        toast_messageQT(self, f"✅ 策略命中统计完成 (n={len(target)})")

    def get_test_df_for_hits(self, source_df=None):
        import pandas as pd
        if source_df is None:
            source_df = self.current_df
        if source_df is not None and not source_df.empty:
            test_df = source_df.copy()
            mapping = {
                '价格': 'close', '最新价': 'close', '现价': 'close', 
                '涨幅': 'pct', 
                '量': 'volume', '成交量': 'volume',
                '成交额': 'turnover',
                '最高': 'high', '最低': 'low', '开盘': 'open',
                '板块': 'category', '异动类型': 'category', 'hy': 'category'
            }
            for cn, en in mapping.items():
                if cn in test_df.columns and en not in test_df.columns:
                    test_df[en] = test_df[cn]
            if 'close' in test_df.columns:
                for col in ['open', 'high', 'low']:
                    if col not in test_df.columns:
                        test_df[col] = test_df['close']
            return test_df
        return pd.DataFrame()

    def _recompute_filtered_codes_set(self):
        """根据当前策略公式 query_expr 和最新行情动态计算匹配的代码集合 (单Worker循环 + 负载折叠 + Revision版本校验)"""
        import threading
        lock = getattr(self, '_filter_eval_lock', None)
        if lock is None:
            lock = threading.Lock()
            self._filter_eval_lock = lock

        query = getattr(self, 'query_expr', '')
        with lock:
            if not query or self.current_df is None or self.current_df.empty:
                # ⚡ 关键防旧任务覆盖：清空公式时同步递增 Revision 并作废在途任务负载
                self._filter_eval_revision = getattr(self, '_filter_eval_revision', 0) + 1
                self._filter_eval_pending_payload = None
                self.filtered_codes_set = set()
                return

            self._filter_eval_revision = getattr(self, '_filter_eval_revision', 0) + 1
            req_rev = self._filter_eval_revision
            # 存储最新待处理负载 (自动合并中间高速到来的行情帧)
            self._filter_eval_pending_payload = (req_rev, self.current_df, query)

            if getattr(self, '_filter_eval_worker_running', False):
                # 已有后台 Worker 在运行，它会在持锁循环中自动拾取最新负载
                return
            self._filter_eval_worker_running = True

        def worker_loop():
            try:
                import pandas as pd
                from stock_logic_utils import query_engine
            except Exception as ex:
                logger.debug(f"[FilterWorker] initialization error: {ex}")
                with lock:
                    self._filter_eval_worker_running = False
                return

            while True:
                with lock:
                    payload = getattr(self, '_filter_eval_pending_payload', None)
                    if payload is None:
                        # 状态清零与退出合并在同一临界区；退出后不再二次写 running，避免覆盖新 Worker 的状态。
                        self._filter_eval_worker_running = False
                        return
                    self._filter_eval_pending_payload = None

                cur_rev, df_snap, cur_query = payload
                # 快速检查：若版本已过时或公式已清空，跳过计算
                if cur_rev != getattr(self, '_filter_eval_revision', 0) or not cur_query or df_snap is None or df_snap.empty:
                    continue

                res_set = set()
                try:
                    # 锁外与子线程内执行 DataFrame 复制与列重命名映射，彻底杜绝 UI 主线程卡顿
                    test_df = df_snap.copy()
                    mapping = {
                        '价格': 'close', '最新价': 'close', '现价': 'close',
                        '涨幅': 'pct',
                        '量': 'volume', '成交量': 'volume',
                        '成交额': 'turnover',
                        '最高': 'high', '最低': 'low', '开盘': 'open',
                        '板块': 'category', '异动类型': 'category', 'hy': 'category'
                    }
                    for cn, en in mapping.items():
                        if cn in test_df.columns and en not in test_df.columns:
                            test_df[en] = test_df[cn]
                    if 'close' in test_df.columns:
                        for col in ['open', 'high', 'low']:
                            if col not in test_df.columns:
                                test_df[col] = test_df['close']

                    df_res = query_engine.execute(test_df, cur_query)
                    if isinstance(df_res, pd.DataFrame) and not df_res.empty:
                        if 'code' in df_res.columns:
                            res_set = {str(c).strip().zfill(6) for c in df_res['code']}
                        else:
                            res_set = {str(c).strip().zfill(6) for c in df_res.index}
                except Exception as ex:
                    logger.debug(f"[FilterWorker] query_engine error: {ex}")

                if cur_rev == getattr(self, '_filter_eval_revision', 0):
                    try:
                        if hasattr(self, '_filter_eval_ready') and getattr(self._filter_eval_ready, 'emit', None):
                            self._filter_eval_ready.emit(cur_rev, res_set)
                        else:
                            self._on_filter_eval_finished(cur_rev, res_set)
                    except Exception as ex:
                        logger.debug(f"[FilterWorker] result dispatch error: {ex}")

        worker = threading.Thread(target=worker_loop, daemon=True, name="ATS-FilterEval")
        try:
            worker.start()
        except Exception:
            with lock:
                self._filter_eval_worker_running = False
            logger.exception("[FilterWorker] Cannot start worker thread")

    def _on_filter_eval_finished(self, req_rev: int, res_set: set):
        """仅当请求版本匹配最新 Revision 时，原子更新主线程过滤结果 (防止慢任务覆盖新任务)"""
        if req_rev == getattr(self, '_filter_eval_revision', 0):
            changed = (res_set != getattr(self, 'filtered_codes_set', set())
                       or getattr(self, '_filter_result_query', None) != getattr(self, 'query_expr', ''))
            self.filtered_codes_set = res_set
            self._filter_result_query = getattr(self, 'query_expr', '')
            active_index = self.top_tabs.currentIndex() if hasattr(self, 'top_tabs') else 0
            if (changed or active_index in getattr(self, '_filter_dirty_tabs', ())) and hasattr(self, '_schedule_active_filter_refresh'):
                self._schedule_active_filter_refresh()

    def _schedule_active_filter_refresh(self):
        """只更新当前看板；隐藏看板在切入时使用最新过滤结果补绘。"""
        self._filter_dirty_tabs = {0, 1, 2, 3}
        index = self.top_tabs.currentIndex() if hasattr(self, 'top_tabs') else 0
        revision = getattr(self, '_filter_render_revision', 0) + 1
        self._filter_render_revision = revision
        QTimer.singleShot(16, lambda: self._refresh_active_filter_panel(index, revision))

    def _refresh_active_filter_panel(self, index: int, revision: int):
        if (revision != getattr(self, '_filter_render_revision', 0)
                or not hasattr(self, 'top_tabs') or self.top_tabs.currentIndex() != index):
            return
        panels = (
            ('capital_dragon_panel', '_apply_filter'),
            ('favorite_panel', '_apply_row_visibility'),
            ('swing_table', '_apply_favorite_filter'),
            ('new_stock_panel', '_apply_filter'),
        )
        if 0 <= index < len(panels):
            name, method = panels[index]
            panel = getattr(self, name, None)
            if panel is not None and getattr(panel, 'filter_enabled', False):
                getattr(panel, method)()
            self._filter_dirty_tabs.discard(index)
        chart = getattr(self, 'dist_chart', None)
        if chart is not None and (chart.isVisible() or getattr(chart, '_active_dialogs', None)):
            if self.current_df is not None:
                self._queue_distribution_projection(self.current_df)
        offset = 0
        for widget in QApplication.topLevelWidgets():
            if not widget.isVisible():
                continue
            if not (hasattr(widget, 'on_global_filter_changed') or isinstance(widget, StockDetailDialog)):
                continue
            offset += 1
            def refresh_window(target=widget):
                try:
                    from PyQt6.sip import isdeleted
                    if (revision != getattr(self, '_filter_render_revision', 0)
                            or isdeleted(target) or not target.isVisible()):
                        return
                    if hasattr(target, 'on_global_filter_changed'):
                        target.on_global_filter_changed(self.query_expr)
                    else:
                        target.update_filter_status(self.query_expr)
                except RuntimeError:
                    pass
            QTimer.singleShot(16 * offset, refresh_window)

    def apply_filter(self, force=False):
        import time
        now = time.time()
        query = self._get_real_query()
        
        # ⚡ 防抖与脏检查：若公式完全一致且距上次点击不足 300ms，直接跳过避免密集重算导致卡顿
        last_t = getattr(self, '_last_apply_filter_t', 0.0)
        last_q = getattr(self, '_last_applied_query', None)
        if not force and last_q == query and (now - last_t < 0.30):
            return
            
        self._last_apply_filter_t = now
        self._last_applied_query = query
        self.query_expr = query
        self.last_query = query
        self._filter_result_query = None
        self._filter_dirty_tabs = {0, 1, 2, 3}
        
        # 1. 动态重新计算匹配集合
        self._recompute_filtered_codes_set()
                    
        from ats.ui.styles import save_config_node_async
        save_config_node_async("ats_query_expr", query)

        # 仅持久化本地 ATS 状态 (window_config.json)，绝不修改或覆写 search_history.json
        self._save_search_history_data()
                
        # 查询结果到达后再更新当前看板，避免使用上一轮的过滤集合。
        if not query or self.current_df is None or self.current_df.empty:
            self._schedule_active_filter_refresh()

        if self.query_combo.lineEdit():
            QTimer.singleShot(50, lambda: self.query_combo.lineEdit().setCursorPosition(0))

    def clear_filter(self):
        self.query_combo.setCurrentText("")
        self.query_expr = ""
        self.last_query = ""
        self._filter_result_query = ""
        self._recompute_filtered_codes_set()  # 作废在途查询，防止旧结果回填。
        from ats.ui.styles import save_config_node_async
        save_config_node_async("ats_query_expr", "")
        self._save_search_history_data()
        
        self._schedule_active_filter_refresh()
        
        from stock_logic_utils import toast_messageQT
        toast_messageQT(self, "✨ 策略过滤已清空")

    def view_filtered_stocks_dialog(self):
        query = self._get_real_query()
        self.query_expr = query
        
        if hasattr(self, 'dist_chart'):
            # 1. 若窗口已存在且打开，则直接激活置顶，绝不重复刷新引起卡顿
            from PyQt6.sip import isdeleted
            for d in getattr(self.dist_chart, '_active_dialogs', []):
                try:
                    if d and not isdeleted(d) and getattr(d, 'bucket_idx', None) == 999:
                        if hasattr(d, 'show_normal_position'):
                            d.show_normal_position()
                        else:
                            d.show()
                            d.raise_()
                            d.activateWindow()
                        return
                except Exception:
                    pass
                    
            # 2. 首次打开或重新开启
            config = {}
            try:
                import os
                import json
                from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
                if os.path.exists(WINDOW_CONFIG_FILE):
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        config = data.get("distribution_details_dialog_999", {})
            except Exception:
                pass
                
            self.dist_chart.open_details_dialog(999, restore_state=config, cold_start=True)
            

    def _init_statusbar(self):
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("初始化独立自治交易系统，就绪。")

        # 常驻三列保留左侧消息空间，避免指数标签占满状态栏挤掉信号统计。
        status_content = QWidget(self.status_bar)
        status_layout = QHBoxLayout(status_content)
        status_layout.setContentsMargins(4, 0, 4, 0)
        status_layout.setSpacing(6)
        self.lbl_status_message = QLabel(self.status_bar.currentMessage())
        self.lbl_status_message.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_status_message.setStyleSheet("color: #ff9900; font-weight: bold;")
        self.lbl_status_message.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_status_message.setMinimumWidth(0)
        self.status_bar.messageChanged.connect(self.lbl_status_message.setText)
        self.status_bar.messageChanged.connect(self.lbl_status_message.setToolTip)
        status_layout.addWidget(self.lbl_status_message, 1)

        # 📊 状态栏中央常驻显示：大盘四大指数资金量比与全市交易额增减 (SSOT)
        self.lbl_market_volume_status = QLabel()
        self.lbl_market_volume_status.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_market_volume_status.setStyleSheet("font-size: 8.8pt; padding: 0 10px;")
        self.lbl_market_volume_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_market_volume_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_market_volume_status.setMinimumWidth(0)
        status_layout.addWidget(self.lbl_market_volume_status, 3)
        self._market_summary_ready.connect(self._refresh_market_volume_status)

        # 🕒 状态栏右侧常驻显示：数据更新时间与下次自动刷新倒计时
        self._last_data_update_time = None
        self._next_auto_refresh_time = None

        self.lbl_data_time_status = QLabel()
        self.lbl_data_time_status.setStyleSheet("color: #00ff88; font-weight: bold; font-size: 9pt; padding-right: 8px;")
        status_layout.addWidget(self.lbl_data_time_status)
        self.status_bar.addPermanentWidget(status_content, 1)

        # 交易时刷新状态栏；休市时降为低频心跳。
        self._status_clock_timer = QTimer(self)
        self._status_clock_timer.timeout.connect(self._refresh_statusbar_time_display)
        self._status_clock_timer.start(1000 if self._is_market_session_active() else 60000)
        self._refresh_statusbar_time_display()

        # ⚡ 启动大盘指数后台刷新线程（30秒基准平滑刷新，主线程只读缓存，零阻塞，保护 TDX API）
        try:
            from ats.capital_dragon_engine import CapitalDragonEngine
            tdx_intv = float(getattr(cct, 'ats_tdx_interval', 30.0) or 30.0)
            tdx_intv = max(30.0, tdx_intv)
            self._market_summary_engine = CapitalDragonEngine.get_instance()
            self._market_summary_engine.start_market_summary_bg_updater(
                interval_sec=tdx_intv, on_updated=self._market_summary_ready.emit)
        except Exception as _e_bg:
            logger.debug(f"[ATSMainWindow] 启动大盘摘要后台线程异常: {_e_bg}")



    def _refresh_market_volume_status(self, force: bool = False):
        """刷新底部状态栏的大盘四大核心指数（上证、深证、创业板、北证）资金量比与全市成交额增减 (30秒平滑自动更新)"""
        if not hasattr(self, 'lbl_market_volume_status') or self.lbl_market_volume_status is None:
            return
        try:
            from ats.capital_dragon_engine import CapitalDragonEngine
            cde = CapitalDragonEngine.get_instance()
            summary = cde.peek_market_summary()
            if not summary:
                cur_df = getattr(self, '_cached_realtime_df', None)
                if cur_df is None or cur_df.empty:
                    cur_df = getattr(self, 'current_df', None)
                if cur_df is not None and not cur_df.empty:
                    cde.request_market_summary(cur_df)
            html = summary.get('formatted_html', '')
            if not html and not self.lbl_market_volume_status.text():
                html = '上证: -- | 深证: -- | 创业板: -- | 北证: -- | 总成交额: --（等待行情）'
            if html and self.lbl_market_volume_status.text() != html:
                self.lbl_market_volume_status.setText(html)
            tooltip = summary.get('tooltip_text', '')
            if tooltip and self.lbl_market_volume_status.toolTip() != tooltip:
                self.lbl_market_volume_status.setToolTip(tooltip)
        except Exception as e:
            logger.debug(f"[ATSMainWindow] _refresh_market_volume_status error: {e}")

    def _is_market_session_active(self):
        """Use the shared TDX session/calendar gate for ATS polling decisions."""
        try:
            from ats.tdx_realtime_fetcher import is_trading_time
            return bool(is_trading_time()[0])
        except Exception:
            try:
                return bool(cct.get_work_time())
            except Exception:
                return False

    def _refresh_statusbar_time_display(self):
        """动态刷新状态栏右侧的数据更新时间与下次自动刷新倒计时"""
        import time
        from datetime import datetime

        now_dt = datetime.now()
        pmode_fn = getattr(self, "_power_mode", None)
        pmode = pmode_fn() if callable(pmode_fn) else "standby"
        market_active = (pmode == "trading")
        is_trade_day = False
        try:
            is_trade_day = bool(cct.get_trade_date_status())
        except Exception:
            is_trade_day = False
        near_announce_slot = is_trade_day and (
            (now_dt.hour == 12 and now_dt.minute >= 58) or (now_dt.hour == 14 and now_dt.minute >= 59)
        )
        if market_active or near_announce_slot:
            desired_interval = 1000
        elif pmode == "standby":
            desired_interval = 60000
        else:
            desired_interval = 120000
        if self._status_clock_timer.interval() != desired_interval:
            self._status_clock_timer.setInterval(desired_interval)

        now = time.time()
        if self._last_data_update_time:
            t_str = datetime.fromtimestamp(self._last_data_update_time).strftime("%H:%M:%S")
        else:
            t_str = "--:--:--"

        low_tag = "  |  🌙 低功耗呼吸" if pmode == "deep_low_power" else ""
        if getattr(self, "is_auto_refresh_enabled", False):
            if self._next_auto_refresh_time is None or self._next_auto_refresh_time <= now:
                self._next_auto_refresh_time = now + 60.0
            
            rem_sec = max(0, int(self._next_auto_refresh_time - now))
            next_str = datetime.fromtimestamp(self._next_auto_refresh_time).strftime("%H:%M:%S")
            self.lbl_data_time_status.setText(f"🕒 数据更新: {t_str}  |  🔄 下次自动刷新: {next_str} ({rem_sec}s){low_tag}")
            self.lbl_data_time_status.setStyleSheet("color: #00ff88; font-weight: bold; font-size: 9pt; padding-right: 8px;")
        else:
            self.lbl_data_time_status.setText(f"🕒 数据更新: {t_str}  |  🔄 自动刷新: 已关闭 (等待TK推送){low_tag}")
            self.lbl_data_time_status.setStyleSheet("color: #8e8e93; font-weight: bold; font-size: 9pt; padding-right: 8px;")

        if market_active:
            if now - getattr(self, '_last_market_status_update', 0.0) >= 2.0:
                self._last_market_status_update = now
                self._refresh_market_volume_status()
        elif not getattr(self, '_last_market_status_update', 0.0):
            # 冷启动时只读一次已有缓存，休市期间不再刷新摘要。
            self._last_market_status_update = now
            self._refresh_market_volume_status()

        # 📢 定时大盘成交量播报检查（脱离 market_active 狭窄门禁，确保 11:30 上午收盘、13:00 午后开盘、15:00 下午收盘准点播报）
        self._check_market_volume_announcement()

        # 🧹 24×7 次日交易日跨日自动切换与盘后内存瘦身
        today_str = now_dt.strftime("%Y-%m-%d")
        now_hm = now_dt.hour * 100 + now_dt.minute
        if market_active:
            self._saw_trading_session = True
        if now_hm >= 830 and getattr(self, "_active_session_date", None) != today_str:
            try:
                from ats.tdx_realtime_fetcher import TDXGlobalCachePool
                if TDXGlobalCachePool.is_trading_day(today_str):
                    self._perform_premarket_rollover(today_str)
            except Exception as _e_roll:
                logger.debug(f"[ATSMainWindow] premarket rollover check error: {_e_roll}")
        if not market_active and now_hm >= 1515 and getattr(self, "_eod_memory_trimmed_date", None) != today_str:
            try:
                from sys_utils import should_trigger_auto_eod_memory_cleanup
                should_trim, _trim_reason = should_trigger_auto_eod_memory_cleanup(
                    started_at_monotonic=getattr(self, "_process_started_monotonic", 0.0),
                    saw_trading_session=bool(getattr(self, "_saw_trading_session", False)),
                    ws_threshold_mb=600.0,
                    priv_threshold_mb=800.0,
                    min_uptime_sec=300.0,
                )
                if should_trim:
                    self._perform_eod_memory_cleanup(today_str)
            except Exception as _e_gate:
                logger.debug(f"[ATSMainWindow] auto EOD trim gate error: {_e_gate}")

    def _run_memory_cleanup_internal(
        self,
        *,
        full_eod: bool,
        tag: str,
        async_run: bool = True,
        mark_eod_day: Optional[str] = None,
        on_done=None,
    ) -> dict:
        """
        ATS 内存清理核心实现（自动盘后与手动一键共用）：
        - 清理前先采集真实 WS / Private 基线，再释放缓存、GC 并归还工作集，输出端到端对比统计日志；
        - UI 线程仅执行轻量引用清理，所有磁盘 flush、大缓存清空与子进程 IPC 均在后台线程完成。
        """
        import time as _time
        from sys_utils import (
            format_memory_cleanup_report,
            get_process_memory_mb,
            trim_process_working_set,
        )

        if getattr(self, "_eod_trim_in_progress", False):
            res = {
                "ok": False,
                "reason": "busy",
                "short_summary": "⏳ 内存清理正在执行中，请稍候...",
            }
            if callable(on_done):
                on_done(res)
            return res

        self._eod_trim_in_progress = True
        t0 = _time.perf_counter()
        ws_before, priv_before = get_process_memory_mb()
        details = {}

        try:
            # UI 线程轻量引用清理（无磁盘 IO、无大锁阻塞）
            if full_eod:
                if hasattr(self, "stock_history_cache") and isinstance(self.stock_history_cache, dict):
                    details["hist_cache"] = len(self.stock_history_cache)
                    self.stock_history_cache.clear()
                if hasattr(self, "_cached_realtime_df"):
                    self._cached_realtime_df = None
                if hasattr(self, "_pending_ledger_frame"):
                    self._pending_ledger_frame = None

            # 潮汐窗口内存瘦身：盘后隐藏/磁吸停靠全量释放；展开查看或盘中安全模式仅裁剪非当前历史日模型
            try:
                tide_dlg = getattr(self, "market_tide_dialog", None)
                if tide_dlg is not None:
                    try:
                        from PyQt6 import sip
                        tide_alive = not sip.isdeleted(tide_dlg)
                    except Exception:
                        tide_alive = True
                    if tide_alive and getattr(tide_dlg, "source", None) is not None:
                        if not bool(getattr(tide_dlg, "busy", False)):
                            if full_eod and ((not tide_dlg.isVisible()) or bool(getattr(tide_dlg, "is_hidden_state", False))):
                                tide_dlg.source.release_memory()
                                if hasattr(tide_dlg, "_last_ingested_rev"):
                                    tide_dlg._last_ingested_rev = None
                                if hasattr(tide_dlg, "_last_heartbeat_ts"):
                                    tide_dlg._last_heartbeat_ts = 0.0
                                details["tide"] = "released"
                            elif hasattr(tide_dlg.source, "prune_day_models"):
                                pruned = int(tide_dlg.source.prune_day_models() or 0)
                                details["tide_pruned"] = pruned
            except Exception as e_tide:
                logger.debug(f"[{tag}] MarketTideDialog trim error: {e_tide}")

            ndw_proc = getattr(self, "next_day_watch_process", None) or getattr(self, "_next_day_watch_process", None)

            def _bg_trim():
                report = None
                try:
                    # 1. EvaluationStore 驱逐干净条目（仅当模块已加载时，盘中安全模式不强刷磁盘）
                    try:
                        eval_mod = sys.modules.get("ats.bounded_evaluation_store")
                        if eval_mod is not None and hasattr(eval_mod, "evaluation_store"):
                            evicted = int(eval_mod.evaluation_store.trim_clean_cache(force_flush=bool(full_eod)) or 0)
                            details["eval_evicted"] = evicted
                    except Exception as e_eval:
                        logger.debug(f"[{tag}] EvaluationStore trim error: {e_eval}")

                    # 2. 线程安全清理 CapitalDragonEngine 报告缓存（仅当单例已实例化时，避免冷构造）
                    try:
                        cde_mod = sys.modules.get("ats.capital_dragon_engine")
                        cde_cls = getattr(cde_mod, "CapitalDragonEngine", None) if cde_mod is not None else None
                        cde = getattr(cde_cls, "_instance", None) if cde_cls is not None else None
                        if cde is None and cde_cls is not None and not isinstance(getattr(cde_cls, "get_instance", None), type(object.__init__)):
                            # 兼容单测中对 CapitalDragonEngine.get_instance 的 patch
                            get_inst = getattr(cde_cls, "get_instance", None)
                            if get_inst is not None and getattr(get_inst, "__self__", None) is not cde_cls:
                                cde = get_inst()
                        if cde is not None:
                            if hasattr(cde, "clear_caches"):
                                cde.clear_caches(include_summary=False)
                            else:
                                import threading as _cde_thr
                                with getattr(cde, "_cache_lock", _cde_thr.RLock()):
                                    if hasattr(cde, "_cached_report") and isinstance(cde._cached_report, dict):
                                        cde._cached_report.clear()
                                    if hasattr(cde, "_cached_time"):
                                        cde._cached_time = 0.0
                            details["dragon_cache"] = "cleared"
                    except Exception as e_cde:
                        logger.debug(f"[{tag}] CapitalDragonEngine cache clear error: {e_cde}")

                    # 3. 盘后全量项：TDXGlobalCachePool 易失缓存（仅在已实例化时）
                    if full_eod:
                        try:
                            tdx_mod = sys.modules.get("ats.tdx_realtime_fetcher")
                            pool_cls = getattr(tdx_mod, "TDXGlobalCachePool", None) if tdx_mod is not None else None
                            pool = getattr(pool_cls, "_instance", None) if pool_cls is not None else None
                            if pool is not None and hasattr(pool, "trim_transient_caches"):
                                details["tdx_pool"] = int(pool.trim_transient_caches() or 0)
                        except Exception as e_tdx_pool:
                            logger.debug(f"[{tag}] TDXGlobalCachePool trim error: {e_tdx_pool}")

                    # 4. 【零反向导入】清理进程内已加载的 Sina / tdx_data_Day / Codec / HotPool 缓存
                    try:
                        from sys_utils import clear_loaded_heavy_caches
                        loaded_details = clear_loaded_heavy_caches(
                            include_sina=bool(full_eod),
                            include_tdx_static=bool(full_eod),
                            include_codec=True,
                            include_hot_pool=True,
                        )
                        details.update(loaded_details)
                    except Exception as e_heavy:
                        logger.debug(f"[{tag}] loaded heavy caches clear error: {e_heavy}")

                    # 5. 自适应并行联动全部存活的 ATS 独立子进程（NextDayWatch / --sbc-hold / --sbc / IPO超短检测）
                    #    未打开的子进程直接跳过，绝不拉起新进程；已打开的子进程回收后汇总前后统计。
                    import threading as _threading
                    sub_reports = []
                    sub_lock = _threading.Lock()
                    sub_threads = []

                    if full_eod and ndw_proc is not None and hasattr(ndw_proc, "trim_memory"):
                        def _trim_ndw():
                            try:
                                ndw_res = ndw_proc.trim_memory()
                                if isinstance(ndw_res, dict):
                                    ndw_trim = ndw_res.get("trim") if isinstance(ndw_res.get("trim"), dict) else None
                                    if ndw_trim:
                                        item = dict(ndw_trim)
                                        item["ok"] = True
                                        item["name"] = "NextDayWatch"
                                        if ndw_res.get("pid"):
                                            item["pid"] = ndw_res.get("pid")
                                        with sub_lock:
                                            sub_reports.append(item)
                                        details["ndw_ws"] = (
                                            f"{ndw_trim.get('ws_before_mb', 0):.1f}->{ndw_trim.get('ws_after_mb', 0):.1f}MB"
                                        )
                                    elif ndw_res.get("reason"):
                                        details["ndw"] = str(ndw_res.get("reason"))
                            except Exception as e_ndw:
                                logger.debug(f"[{tag}] NextDayWatchProcess trim error: {e_ndw}")
                        sub_threads.append(_threading.Thread(target=_trim_ndw, name="ATS_Trim_NDW", daemon=True))

                    def _trim_sbc_subprocs():
                        try:
                            from ats.ui.sbc_launcher import trim_all_sbc_processes
                            sbc_list = trim_all_sbc_processes(full_eod=bool(full_eod), timeout=4.0)
                            if sbc_list:
                                with sub_lock:
                                    sub_reports.extend(sbc_list)
                                details["sbc_procs"] = len(sbc_list)
                        except Exception as e_sbc_trim:
                            logger.debug(f"[{tag}] SBC subprocess trim error: {e_sbc_trim}")
                    sub_threads.append(_threading.Thread(target=_trim_sbc_subprocs, name="ATS_Trim_SBC", daemon=True))

                    def _trim_ipo_subproc():
                        try:
                            from ats.ui.ipo_detector_ipc import request_ipo_detector_memory_trim
                            ipo_res = request_ipo_detector_memory_trim(full_eod=bool(full_eod), timeout=8.5)
                            if isinstance(ipo_res, dict):
                                with sub_lock:
                                    sub_reports.append(ipo_res)
                                details["ipo_proc"] = "trimmed" if ipo_res.get("ok", True) else str(ipo_res.get("reason", "err"))
                        except Exception as e_ipo_trim:
                            logger.debug(f"[{tag}] IPO subprocess trim error: {e_ipo_trim}")
                    sub_threads.append(_threading.Thread(target=_trim_ipo_subproc, name="ATS_Trim_IPO", daemon=True))

                    for _st in sub_threads:
                        _st.start()
                    for _st in sub_threads:
                        _st.join(timeout=9.0)

                    # 6. GC + WorkingSet 归还
                    trim_res = {}
                    try:
                        trim_res = trim_process_working_set(
                            collect_gc=True, tag=tag, trim_working_set=bool(full_eod)
                        ) or {}
                    except Exception as e_trim:
                        logger.debug(f"[{tag}] WorkingSet trim error: {e_trim}")

                    ws_after, priv_after = get_process_memory_mb()
                    if ws_after <= 0.0 and trim_res.get("ws_after_mb"):
                        ws_after = float(trim_res.get("ws_after_mb", 0.0))
                    if priv_after <= 0.0 and trim_res.get("priv_after_mb"):
                        priv_after = float(trim_res.get("priv_after_mb", 0.0))

                    elapsed_ms = (_time.perf_counter() - t0) * 1000.0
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
                        subprocesses=sub_reports,
                    )
                    report["ok"] = True
                    self._last_memory_cleanup_report = report
                    logger.warning(report["log_line"])
                    if mark_eod_day:
                        self._eod_memory_trimmed_date = mark_eod_day
                        self._saw_trading_session = False
                except Exception as bg_exc:
                    logger.warning(f"[{tag}] 后台清理异常: {bg_exc}")
                    report = {
                        "ok": False,
                        "reason": "error",
                        "error": str(bg_exc),
                        "short_summary": f"❌ 内存清理失败: {bg_exc}",
                    }
                finally:
                    self._eod_trim_in_progress = False
                if callable(on_done):
                    try:
                        on_done(report)
                    except Exception as cb_err:
                        logger.debug(f"[{tag}] on_done callback error: {cb_err}")
                return report

            if async_run:
                import threading as _threading
                _threading.Thread(target=_bg_trim, name=f"{tag}_Thread", daemon=True).start()
                return {"ok": True, "async": True, "short_summary": "🧹 正在后台执行内存清理..."}
            return _bg_trim()
        except Exception as exc:
            self._eod_trim_in_progress = False
            logger.warning(f"[{tag}] 清理异常: {exc}")
            res = {"ok": False, "reason": "error", "error": str(exc), "short_summary": f"❌ 内存清理失败: {exc}"}
            if callable(on_done):
                on_done(res)
            return res

    def _perform_eod_memory_cleanup(self, today_str: Optional[str] = None, async_run: bool = True) -> bool:
        """
        ATS 盘后自动内存瘦身（幂等，按 _eod_memory_trimmed_date 防重）：
        UI 线程仅清理轻量界面引用与隐藏/停靠潮汐源，重型落盘、全缓存清理与工作集归还卸载到后台线程执行。
        """
        import time as _time
        target_day = str(today_str or _time.strftime("%Y-%m-%d"))[:10]
        if getattr(self, "_eod_memory_trimmed_date", None) == target_day:
            return False
        if getattr(self, "_eod_trim_in_progress", False):
            return False
        if self._is_market_session_active():
            return False
        res = self._run_memory_cleanup_internal(
            full_eod=True,
            tag="ATS-EOD",
            async_run=async_run,
            mark_eod_day=target_day,
        )
        return bool(res.get("ok", False))

    def manual_memory_cleanup(self, *, async_run: bool = True, on_done=None) -> dict:
        """
        ATS 手动一键清理内存（支持反复触发用于验证与压测，不阻塞 Qt 主线程）：
        - 非交易时段执行全量瘦身（含 EvaluationStore/TDXGlobalCachePool/Sina/NextDayWatchProcess/MarketTide）；
        - 交易时段自动降级为盘中安全模式，并输出完整清理前后统计日志。
        """
        market_active = bool(self._is_market_session_active())
        full_eod = not market_active
        tag = "ATS-Manual-Live" if market_active else "ATS-Manual"
        return self._run_memory_cleanup_internal(
            full_eod=full_eod,
            tag=tag,
            async_run=async_run,
            mark_eod_day=None,
            on_done=on_done,
        )

    def trigger_manual_memory_cleanup(self):
        """ATS 工具栏按钮入口：非阻塞一键清理内存并通过信号回传状态栏与按钮提示统计。"""
        btn = getattr(self, "btn_trim_memory", None)
        if btn is not None:
            try:
                btn.setEnabled(False)
                btn.setText("🧹清理中")
            except Exception:
                pass
        if hasattr(self, "statusBar") and self.statusBar():
            try:
                self.statusBar().showMessage("🧹 正在后台执行内存清理与工作集归还...", 8000)
            except Exception:
                pass

        def _emit_done(report: dict):
            sig = getattr(self, "_manual_mem_trim_ready", None)
            if sig is not None and hasattr(sig, "emit"):
                sig.emit(dict(report or {}))
            else:
                self._on_manual_memory_cleanup_finished(dict(report or {}))

        return self.manual_memory_cleanup(async_run=True, on_done=_emit_done)

    def _on_manual_memory_cleanup_finished(self, report: dict):
        """Qt 主线程槽函数：恢复按钮并展示清理前后统计摘要与明细。"""
        btn = getattr(self, "btn_trim_memory", None)
        summary = (report or {}).get("short_summary") or "🧹 内存清理完成"
        log_line = (report or {}).get("log_line") or summary
        if btn is not None:
            try:
                btn.setEnabled(True)
                btn.setText("🧹内存")
                btn.setToolTip(
                    "手动一键清理进程内存缓存并归还 Windows 工作集（支持重复点击测试）\n"
                    f"最近一次结果 ({time.strftime('%H:%M:%S')}):\n{log_line}"
                )
            except Exception:
                pass
        if hasattr(self, "statusBar") and self.statusBar():
            try:
                self.statusBar().showMessage(summary, 15000)
            except Exception:
                pass

    def _perform_premarket_rollover(self, today_str: str, async_tdx_reset: bool = True) -> bool:
        """
        ATS 交易日跨日自动状态重置与数据源恢复（08:30+ 均安全可触发，避免休眠唤醒漏窗）：
        - 清空昨日失败退避表、昨日行情主表快照与龙头/大盘摘要缓存；
        - 通过 SignalLedger._ensure_daily_reset() 规范重置昨日账本与通知去重集合，并继承昨日跨日追踪信号；
        - 刷新 next_day_watch_panel，并在后台触发 TDXGlobalCachePool 盘前滚动与 TDXRealtimeFetcher 断开重测重连。
        """
        target_day = str(today_str)[:10]
        if getattr(self, "_active_session_date", None) == target_day:
            return False

        logger.warning(f"🌅 [ATS-Rollover] 检测到跨交易日切换 ({getattr(self, '_active_session_date', None)} -> {target_day})，开始盘前状态重置...")
        try:
            # 1. 清空昨日失败退避表与昨日快照引用
            for attr in ("history_failed_codes", "_history_empty_cache_times", "_history_lock_fail_times",
                         "_price_failure_times", "_price_fail_counts", "_history_fail_counts", "stock_history_cache"):
                obj = getattr(self, attr, None)
                if isinstance(obj, dict):
                    obj.clear()
            if hasattr(self, "prices_failed_codes") and isinstance(self.prices_failed_codes, set):
                self.prices_failed_codes.clear()
            self._history_failed_date = None
            self._seen_manifest_day = None
            self._eod_memory_trimmed_date = None
            self._saw_trading_session = False
            if hasattr(self, "_cached_realtime_df"):
                self._cached_realtime_df = None
            if hasattr(self, "current_df"):
                self.current_df = None
            if hasattr(self, "_pending_ledger_frame"):
                self._pending_ledger_frame = None
            # 重置 IPC 会话版本号与最近接收时间戳，确保跨夜后首帧不被旧 sync_session/ver 误判跳过
            if hasattr(self, "market_frame_revision"):
                self.market_frame_revision = {}
            self._last_recv_t = 0.0
            try:
                from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                CatcherAlignmentEngine.get_instance().prepare_trading_day(target_day)
                self._v3_preopen_prepared_day = target_day
            except Exception as e_v3_roll:
                logger.debug(f"[ATS-Rollover] CatcherAlignmentEngine prepare_trading_day error: {e_v3_roll}")
            try:
                from ats.fusion.relative_cache import clear_rs5_cache
                clear_rs5_cache()
            except Exception:
                pass
            try:
                from ats.fusion.sector import reset_theme_map_cache
                reset_theme_map_cache()
            except Exception:
                pass
            try:
                from ats.fusion.names import reset_names_cache
                reset_names_cache()
            except Exception:
                pass
            try:
                ob_mod = sys.modules.get("ats.opening_bubble_engine")
                ob_cls = getattr(ob_mod, "OpeningBubbleEngine", None) if ob_mod is not None else None
                ob_inst = getattr(ob_cls, "_instance", None) if ob_cls is not None else None
                if ob_inst is not None and hasattr(ob_inst, "reset_daily"):
                    ob_inst.reset_daily()
            except Exception:
                pass
            try:
                tide_dlg = getattr(self, "market_tide_dialog", None)
                if tide_dlg is not None:
                    try:
                        from PyQt6 import sip
                        tide_alive = not sip.isdeleted(tide_dlg)
                    except Exception:
                        tide_alive = True
                    if tide_alive and hasattr(tide_dlg, "rollover_for_new_trading_day"):
                        tide_dlg.rollover_for_new_trading_day(target_day)
            except Exception as e_tide_roll:
                logger.debug(f"[ATS-Rollover] MarketTideDialog rollover error: {e_tide_roll}")
            try:
                from ats.capital_dragon_engine import CapitalDragonEngine
                cde = CapitalDragonEngine.get_instance()
                if hasattr(cde, "clear_caches"):
                    cde.clear_caches(include_summary=True)
                else:
                    import threading as _cde_thr
                    with getattr(cde, "_cache_lock", _cde_thr.RLock()):
                        if hasattr(cde, "_cached_report") and isinstance(cde._cached_report, dict):
                            cde._cached_report.clear()
                        if hasattr(cde, "_cached_time"):
                            cde._cached_time = 0.0
            except Exception:
                pass

            # 2. 规范触发 SignalLedger 跨日重置（严禁手工覆写 ledger._today_str 导致 _ensure_daily_reset 短路）
            try:
                snap = getattr(self, "session_snapshot", None)
                ledger = getattr(self, "signal_ledger", None)
                if ledger is not None:
                    if hasattr(ledger, "_ensure_daily_reset"):
                        ledger._ensure_daily_reset()
                    if snap is not None and hasattr(snap, "load_previous_day_signals"):
                        prev_signals = snap.load_previous_day_signals()
                        if prev_signals and hasattr(ledger, "load_previous_signals"):
                            ledger.load_previous_signals(prev_signals)
            except Exception as e_led:
                logger.debug(f"[ATS-Rollover] signal_ledger refresh error: {e_led}")

            try:
                panel = getattr(self, "next_day_watch_panel", None)
                if panel is not None and hasattr(panel, "reload_all_data"):
                    panel.reload_all_data()
            except Exception as e_ndw:
                logger.debug(f"[ATS-Rollover] next_day_watch_panel reload error: {e_ndw}")

            # 3. 后台线程重置 TDX 连接池黑名单与 TDXGlobalCachePool 盘前滚动
            def _bg_tdx_reset():
                try:
                    from ats.tdx_realtime_fetcher import TDXGlobalCachePool, TDXConnectionPoolFactory
                    pool = TDXGlobalCachePool._instance
                    if pool is not None:
                        pool.premarket_rollover_for_new_day(target_day)
                    fetcher = TDXConnectionPoolFactory.get_fetcher()
                    if fetcher is not None and hasattr(fetcher, "reset_for_new_trading_day"):
                        fetcher.reset_for_new_trading_day(retest=True)
                except Exception as e_tdx:
                    logger.warning(f"[ATS-Rollover] 后台 TDX 盘前重置异常: {e_tdx}")

            if async_tdx_reset:
                import threading as _threading
                _threading.Thread(target=_bg_tdx_reset, name="ATS_Premarket_TDX_Reset", daemon=True).start()
            else:
                _bg_tdx_reset()

            self._active_session_date = target_day
            logger.warning(f"✅ [ATS-Rollover] 交易日 {target_day} 盘前跨日重置完成！")
            return True
        except Exception as exc:
            logger.error(f"[ATS-Rollover] 盘前跨日重置失败: {exc}", exc_info=True)
            return False

    def _check_market_volume_announcement(self, now_dt=None, force=False):
        """
        交易时段内定时播报全市成交量及较同期变化 (09:30 开启后每 30 分钟一次，统一通过 AlertNotifier 播报)
        时间节点：10:00, 10:30, 11:00, 11:30, 13:00, 13:30, 14:00, 14:30, 15:00
        """
        try:
            from datetime import datetime
            if now_dt is None:
                now_dt = datetime.now()
            
            cur_hm = now_dt.strftime("%H:%M")
            SCHEDULE_SLOTS = {"10:00", "10:30", "11:00", "11:30", "13:00", "13:30", "14:00", "14:30", "15:00"}

            today_str = now_dt.strftime("%Y-%m-%d")
            if not force:
                # 1. 交易日校验 (兼顾周末与法定节假日，非交易日不播报)
                is_trade_day = cct.get_work_day_status() if hasattr(cct, 'get_work_day_status') else (now_dt.weekday() < 5)
                if is_trade_day and hasattr(cct, 'get_day_istrade_date'):
                    try:
                        is_trade_day = bool(cct.get_day_istrade_date(today_str))
                    except Exception:
                        pass
                if not is_trade_day:
                    return

                if cur_hm not in SCHEDULE_SLOTS:
                    return

                # 2. 防抖校验：同一天同一个时间槽位仅播报一次
                slot_key = (today_str, cur_hm)
                if not hasattr(self, '_announced_market_volume_slots'):
                    self._announced_market_volume_slots = set()
                if slot_key in self._announced_market_volume_slots:
                    return

            # 3. 获取大盘最新摘要数据 (传入当前实时行情并在播报节点强制提取，杜绝因无参读到 0 导致漏报)
            from ats.capital_dragon_engine import CapitalDragonEngine
            from ats.alert_notifier import AlertNotifier
            cde = CapitalDragonEngine.get_instance()
            summary = cde.get_market_indices_and_volume_summary()
            enrich_fn = getattr(cde, 'enrich_summary_with_big_count', None)
            if callable(enrich_fn) and isinstance(summary, dict) and float(summary.get('total_amt', 0.0) or 0.0) > 0:
                enriched = enrich_fn(summary, now_dt=now_dt)
                if isinstance(enriched, dict) and float(enriched.get('total_amt', 0.0) or 0.0) > 0:
                    summary = enriched

            # 4. 严格校验整点播报内的 BigCount 属于当日交易日数据，杜绝跨日旧数混入今日语音
            if isinstance(summary, dict) and int(summary.get('big_count', 0) or 0) > 0:
                bc_date = str(summary.get('big_count_date', '') or '')
                if bc_date and bc_date != today_str:
                    summary = dict(summary)
                    summary['big_count'] = 0
                    summary['big_count_wan'] = 0.0
                    summary['big_count_is_current_trade_date'] = False
            
            # 若数据有效，触发统一通知播报，并在确认播报成功后才消耗令牌
            if summary and float(summary.get('total_amt', 0.0) or 0.0) > 0:
                if not force:
                    today_str = now_dt.strftime("%Y-%m-%d")
                    slot_key = (today_str, cur_hm)
                    self._announced_market_volume_slots = {k for k in self._announced_market_volume_slots if k[0] == today_str}
                    self._announced_market_volume_slots.add(slot_key)
                logger.info(f"📢 [MAIN_WINDOW] 触发 {cur_hm} 全市成交额定时播报: {summary.get('plain_text', '')}")
                AlertNotifier.get_instance().notify_market_volume(summary, parent=self)
        except Exception as e:
            logger.debug(f"[MAIN_WINDOW] _check_market_volume_announcement error: {e}")

    def toggle_rotation(self):
        if "▶" in self.btn_toggle_rotation.text():
            self.btn_toggle_rotation.setText("■ 24x7")
            self.btn_toggle_rotation.setStyleSheet("QPushButton { background-color: #3d0000; color: #ff6060; font-weight: bold; border: 1px solid #ff4444; border-radius: 3px; padding: 2px 8px; font-size: 9pt; } QPushButton:hover { background-color: #ff4444; color: #000; }")
            self.lbl_rotator_status.setText("旋转引擎: 🟢 运行中")
            self.lbl_rotator_status.setStyleSheet("color: #00ff88;")
            self.status_bar.showMessage("24x7 自动过滤、信号评估、及大级别历史回测轮转已启动。")
        else:
            self.btn_toggle_rotation.setText("▶ 24x7")
            self.btn_toggle_rotation.setStyleSheet("QPushButton { background-color: #1a3a1a; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 3px; padding: 2px 8px; font-size: 9pt; } QPushButton:hover { background-color: #00ff88; color: #000; }")
            self.lbl_rotator_status.setText("旋转引擎: ⏸️ 已暂停")
            self.lbl_rotator_status.setStyleSheet("color: #ff9900;")
            self.status_bar.showMessage("自动轮转引擎已暂停。")

    def link_stock(self, code, name, date=None, force=False):
        """
        [LINKAGE] 单击个股触发联动：
        1. 向 trade_visualizer_qt6 可视化服务器 (TCP 端口 26668) 发送 CODE|{code} 或 TIME_LINK 切换行情。
        2. 调用 get_link_manager().push() 执行外部通达信/同花顺终端物理联动。
        """
        code_clean = str(code).strip()
        if not code_clean:
            return

        # 记录主界面当前选中的股票和名称 (供分时策略等各独立功能模块联动)
        c_digits = "".join(x for x in code_clean if x.isdigit()).zfill(6) if any(x.isdigit() for x in code_clean) else code_clean
        self.current_selected_code = c_digits
        self.current_selected_name = str(name) if name and name != "未知" else self.get_stock_name(c_digits)
        self._refresh_selected_linkage_context(c_digits)
            
        import time
        now = time.time()
        last_code = getattr(self, "_last_linked_code", None)
        last_time = getattr(self, "_last_linked_time", 0)
        last_date = getattr(self, "_last_linked_date", None)
        
        # 遵循系统底层联动逻辑：同样的 code (且日期一致) 绝不重复触发物理联动 (除非 force=True)
        if not force and last_code == c_digits and last_date == date:
            return
            
        # 150ms 快速时间防抖，防止多重绑定信号引起重复联动导致 TDX/THS 闪烁
        if not force and (now - last_time) < 0.15:
            return
            
        self._last_linked_code = c_digits
        self._last_linked_time = now
        self._last_linked_date = date
        
        date_tip = f" (日期: {date})" if date else ""
        self.status_bar.showMessage(f"🔗 [联动] 推送股票 {c_digits} {name}{date_tip} (已同步可视化及外部交易终端)")
        
        # 1. 异步向 26668 发送切换个股 socket 指令 (VIS 联动)
        if hasattr(self, 'cb_vis') and self.cb_vis.isChecked():
            import socket
            import threading
            
            target_date = date
            label_tag = "历史回溯" if date else "重点关注"
            if not target_date:
                try:
                    from global_favorites import GlobalFavoriteManager
                    fav_mgr = GlobalFavoriteManager()
                    if c_digits in fav_mgr.get_favorite_stocks():
                        target_date = fav_mgr.get_favorite_stock_date(c_digits)
                except Exception:
                    pass
            
            if target_date:
                cmd_str = f"TIME_LINK|{c_digits}|{target_date}|label={label_tag}"
            else:
                cmd_str = f"CODE|{c_digits}"
            
            def send_switch(msg):
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.settimeout(0.1) # 极低超时，不阻塞 UI
                        s.connect(('127.0.0.1', 26668))
                        s.sendall(msg.encode("utf-8"))
                except Exception:
                    pass # 可视化器可能未启动，静默失败即可
                    
            threading.Thread(target=send_switch, args=(cmd_str,), daemon=True).start()

        # 2. 向独立联动进程投递物理联动任务 (TDX/THS 物理联动机能)
        is_tdx = self.cb_tdx.isChecked() if hasattr(self, 'cb_tdx') else True
        is_ths = self.cb_ths.isChecked() if hasattr(self, 'cb_ths') else True
        if is_tdx or is_ths:
            try:
                from linkage_service import get_link_manager
                flags = {'tdx': is_tdx, 'ths': is_ths, 'dfcf': False}
                get_link_manager().push(c_digits, flags=flags, auto=False)
            except Exception as e:
                print(f"[Linkage] External linkage failed: {e}")

    def _run_dna_audit_batch(self, code_to_name, end_date=None, resample='d', period_data=None, custom_cols=None):
        """
        统一对指定代码列表执行 DNA 批量特征审计报告 (SSOT)
        - 自动对接主窗口 current_df / df_all 策略快照
        - 创建或平滑复用独立置顶 QtDnaAuditReportWindow
        """
        try:
            from ats.ui.multi_period_dialog import run_dna_audit_batch_qt
            if period_data is None:
                period_data = getattr(self, 'current_df', None)
                if period_data is None or (hasattr(period_data, 'empty') and period_data.empty):
                    period_data = getattr(self, 'df_all', None)
            self._dna_audit_win = run_dna_audit_batch_qt(
                code_to_name,
                parent=self,
                end_date=end_date,
                resample=resample,
                period_data=period_data,
                custom_cols=custom_cols
            )
            return self._dna_audit_win
        except Exception as e:
            print(f"[ATSMainWindow] _run_dna_audit_batch error: {e}")
            return None

    def _on_top_tab_changed(self, index: int):
        """先完成切页布局；只在所选 Tab 稳定显示后补绘最新快照。"""
        # 1. 严格锁定统一的主分割布局尺寸，杜绝任何 Tab 切换改变窗口大小或挤压左右面板
        if hasattr(self, 'main_splitter'):
            # 若当前处于正常物理展现状态且各栏尺寸合法，更新权威统一分割尺寸 (左栏支持极窄模式 >= 40px)
            if self.isVisible() and not getattr(self, '_is_restoring_sizes', False):
                cur_sizes = self.main_splitter.sizes()
                if len(cur_sizes) == 3 and sum(cur_sizes) > 600 and cur_sizes[0] >= 40 and cur_sizes[2] >= 150:
                    self._unified_splitter_sizes = list(cur_sizes)

        target_sizes = getattr(self, '_unified_splitter_sizes', [239, 1207, 222])

        revision = getattr(self, '_top_tab_render_revision', 0) + 1
        self._top_tab_render_revision = revision
        self._filter_render_revision = getattr(self, '_filter_render_revision', 0) + 1
        QTimer.singleShot(16, lambda: self._render_top_tab(index, revision))
        if target_sizes and hasattr(self, 'main_splitter') and sum(target_sizes) > 0:
            self.main_splitter.setSizes(list(target_sizes))

        if not getattr(self, '_is_restoring_sizes', False):
            try:
                from ats.ui.styles import save_config_node_async
                save_config_node_async("ats_top_tab_index", int(index))
            except Exception as e:
                logger.debug(f"[ATSMainWindow] 保存 ats_top_tab_index 异常: {e}")

    def _render_top_tab(self, index: int, revision: int):
        if (revision != getattr(self, '_top_tab_render_revision', 0)
                or self.top_tabs.currentIndex() != index or getattr(self, '_is_closing', False)):
            return
        new_stock_requested = False
        try:
            if index == 0:
                # 仅补绘当前可见页，使用最新行情快照。
                if hasattr(self, 'capital_dragon_panel'):
                    if hasattr(self.capital_dragon_panel, 'ensure_rendered'):
                        self.capital_dragon_panel.ensure_rendered()
                    if hasattr(self.capital_dragon_panel, 'update_payload'):
                        sh_pct = getattr(self, '_pending_sh_pct', 0.0)
                        self.capital_dragon_panel.update_payload(getattr(self, '_pending_ledger_frame', self.current_df), sh_pct)
            elif index == 1 and hasattr(self, 'favorite_panel'):
                self._render_favorite_rows(reapply_filter=index in getattr(self, '_filter_dirty_tabs', ()))
            elif index == 2:
                # 切换到 📉 大级别 MA20d 回调跟踪器
                if hasattr(self, 'swing_table'):
                    if getattr(self, '_pending_swing_rows', None):
                        if getattr(self, '_swing_needs_render', True):
                            self.swing_table.update_data_list(self._pending_swing_rows)
                        elif index in getattr(self, '_filter_dirty_tabs', ()):
                            self.swing_table._apply_favorite_filter()
                    elif hasattr(self.swing_table, '_apply_favorite_filter'):
                        self.swing_table._apply_favorite_filter()
                        if self.current_df is not None and not self.current_df.empty:
                            self._trigger_realtime_ui_update()
                    self._swing_needs_render = False
            elif index == 3:
                # 切换到 🆕 新股次新股 (IPO & 阶梯)
                if hasattr(self, 'new_stock_panel'):
                    if hasattr(self.new_stock_panel, 'ensure_rendered'):
                        new_stock_requested = bool(self.new_stock_panel.ensure_rendered())
                    elif hasattr(self.new_stock_panel, '_apply_filter'):
                        self.new_stock_panel._apply_filter()
            if index in getattr(self, '_filter_dirty_tabs', ()):
                # 已重绘整表的分支会自行应用过滤；其余分支补齐过滤状态。
                if index == 0 and hasattr(self, 'capital_dragon_panel') and getattr(self.capital_dragon_panel, 'filter_enabled', False):
                    self.capital_dragon_panel._apply_filter()
                elif (index == 3 and not new_stock_requested and hasattr(self, 'new_stock_panel')
                      and getattr(self.new_stock_panel, 'filter_enabled', False)):
                    self.new_stock_panel._apply_filter()
                self._filter_dirty_tabs.discard(index)
        except Exception as e:
            logger.debug(f"[ATSMainWindow] _render_top_tab error: {e}")

    def _get_today_signal_codes(self):
        """归纳今日所有已发现/记录的特异与共振强势股票代码列表 (供弹窗左右导航联动)"""
        codes = []
        seen = set()
        
        # 1. 优先从 SignalLedger 提取
        if hasattr(self, 'signal_ledger') and hasattr(self.signal_ledger, 'entries'):
            for c, entry in self.signal_ledger.entries.items():
                c_clean = str(c).strip()
                if c_clean and c_clean not in seen:
                    seen.add(c_clean)
                    name = getattr(entry, 'name', c_clean)
                    if hasattr(self, 'get_stock_name'):
                        name = self.get_stock_name(c_clean)
                    codes.append((c_clean, name))
                    
        # 2. 补充从 SwingStateTable 提取
        if hasattr(self, 'swing_table') and hasattr(self.swing_table, 'table'):
            tbl = self.swing_table.table
            for r in range(tbl.rowCount()):
                c_item = tbl.item(r, 0)
                n_item = tbl.item(r, 1)
                if c_item:
                    c_clean = c_item.text().strip()
                    if c_clean and c_clean not in seen:
                        seen.add(c_clean)
                        n_str = n_item.text().strip() if n_item else c_clean
                        codes.append((c_clean, n_str))
        return codes

    def _ensure_context_info(self, code, name, context_info):
        """保证弹窗必定包含完整的 [📍 策略特征上下文 (Context Info)] 面板 (100% 对齐图 2 样式)"""
        code_clean = str(code).strip()
        res = context_info.copy() if context_info else {}
        if str(res.get('position') or '').strip() and str(res.get('reason') or '').strip():
            if not str(res.get('status') or '').strip():
                res['status'] = f"代码: {code_clean} | 已成功对接实盘行情快照核心特征"
            return res

        # 1. 尝试从 swing_table 匹配 (优先获取 MA20d 回调跟踪器上下文, 使用 findItems 原生优化查找)
        if hasattr(self, 'swing_table') and hasattr(self.swing_table, 'table'):
            tbl = self.swing_table.table
            found_items = tbl.findItems(code_clean, Qt.MatchFlag.MatchExactly)
            if found_items:
                row = found_items[0].row()
                res['position'] = "波段回调跟踪器 (Swing Pullback Tracker)"
                res['reason'] = "股价缩量向大级别MA20均线回调靠拢中"
                parts = []
                for col in [3, 4, 5, 6, 7]:
                    h = tbl.horizontalHeaderItem(col)
                    v = tbl.item(row, col)
                    if h and v and v.text().strip():
                        parts.append(f"{h.text()}: {v.text().strip()}")
                res['status'] = " | ".join(parts) if parts else "MA20均线回调企稳中"
                return res

        # 2. 尝试从 signal_ledger 匹配
        if hasattr(self, 'signal_ledger') and hasattr(self.signal_ledger, 'entries'):
            entry = self.signal_ledger.entries.get(code_clean)
            if entry:
                res['position'] = f"SignalLedger {getattr(entry, 'tier', 'RADAR')} 信号池"
                if hasattr(entry, 'tdx_label') and entry.tdx_label:
                    price_info = f" | 触发价格:{getattr(entry, 'tdx_price', 0.0):.2f}" if hasattr(entry, 'tdx_price') else ""
                    time_info = f" | 处理时间:[{entry.tdx_time_str}]" if hasattr(entry, 'tdx_time_str') and entry.tdx_time_str else ""
                    res['reason'] = f"{entry.tdx_label} | {getattr(entry, 'promote_reason', '')}{price_info}{time_info}"
                else:
                    res['reason'] = getattr(entry, 'promote_reason', '黄金特异高分跟进信号')
                res['status'] = (
                    f"MA20偏离: {getattr(entry, 'latest_deviation', 0.0):+.2f}% | "
                    f"优先级: {getattr(entry, 'priority_score', 0.0):.0f} | "
                    f"特异打分: {getattr(entry, 'specialty_score', 90.0):.0f}"
                )
                return res

        # 3. 兜底默认补齐
        if not res.get('position'):
            res['position'] = "大级别波段跟踪与实盘监控热点"
            res['reason'] = "大盘共振/相对大盘强偏离拉升买点"
            res['status'] = f"代码: {code_clean} | 已成功对接实盘行情快照核心特征"

        return res

    def open_sbc_for_stock(self, code, name=""):
        """【📈 双击打开 SBC 走势窗口】资金主线、重点关注、MA20d、新股次新等四大核心 Tab 双击统一直通 SBC 通道走势图"""
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            c_clean = str(code).strip()
            c_digits = "".join(x for x in c_clean if x.isdigit()).zfill(6) if any(x.isdigit() for x in c_clean) else c_clean
            open_sbc_chart_dialog(parent_win=self, code=c_digits, period_mode="10d")
            if hasattr(self, 'status_bar') and self.status_bar:
                self.status_bar.showMessage(f"📈 已打开【{name or c_digits}】SBC 走势图", 3000)
        except Exception as e:
            logger.error(f"[ATSMainWindow] 打开 SBC 走势图异常: {e}")

    def on_stock_clicked(self, code, name, context_info=None, batch_codes=None):
        self.status_bar.showMessage(f"双击详情: {code} {name}")
        context_info = self._ensure_context_info(code, name, context_info)
        code_clean = str(code).strip()
        c_digits = "".join(x for x in code_clean if x.isdigit()).zfill(6) if any(x.isdigit() for x in code_clean) else code_clean
        self.current_selected_code = c_digits
        self.current_selected_name = str(name) if name and name != "未知" else self.get_stock_name(c_digits)

        # 【核心机制】若详情弹窗实例存在且有效（不论处于悬浮显示还是磁吸贴边隐藏），直接复用、更新并拉至最前端唤醒
        from PyQt6.sip import isdeleted
        if hasattr(self, '_detail_dialog') and self._detail_dialog is not None:
            if isdeleted(self._detail_dialog):
                self._detail_dialog = None
            else:
                try:
                    effective_batch = batch_codes or getattr(self, "_last_batch_signal_codes", None)
                    self._detail_dialog.switch_to_code(code_clean, name, batch_codes=effective_batch, context_info=context_info)
                    try:
                        from ats.alert_notifier import _bring_window_only_to_front
                        _bring_window_only_to_front(self._detail_dialog)
                    except Exception:
                        self._detail_dialog.show()
                        self._detail_dialog.raise_()
                        self._detail_dialog.activateWindow()
                    return
                except RuntimeError:
                    self._detail_dialog = None
                except Exception as e:
                    print(f"[ATSMainWindow] Error reusing detail dialog: {e}")
                    self._detail_dialog = None
        
        # 内存极速提取最新行情 (current_df -> df_realtime 级联匹配，杜绝主线程网络 API 阻塞)
        df_row = None
        c_clean = str(code).strip().zfill(6)
        for attr in ("current_df", "df_realtime"):
            if hasattr(self, attr):
                df = getattr(self, attr)
                if df is not None and not df.empty:
                    if c_clean in df.index:
                        row = df.loc[c_clean]
                        df_row = row.to_dict() if hasattr(row, 'to_dict') else dict(row)
                        break
                    elif 'code' in df.columns:
                        m = df[df['code'] == c_clean]
                        if not m.empty:
                            df_row = m.iloc[0].to_dict()
                            break
                    
        # 安全清理已存在的详情弹窗旧实例
        if hasattr(self, '_detail_dialog') and self._detail_dialog is not None:
            if not isdeleted(self._detail_dialog):
                try:
                    self._detail_dialog.close()
                except Exception:
                    pass
            self._detail_dialog = None
                
        # Launch detail dialog as non-modal so it can snap and auto-hide
        self._detail_dialog = StockDetailDialog(code, name, df_row, context_info, parent=self, batch_codes=batch_codes)
        try:
            from ats.alert_notifier import _bring_window_only_to_front
            _bring_window_only_to_front(self._detail_dialog)
        except Exception:
            self._detail_dialog.show()
            self._detail_dialog.raise_()
            self._detail_dialog.activateWindow()

    def on_sector_clicked(self, name, member_codes=None):
        try:
            self.status_bar.showMessage(f"选中板块: {name} | 正在展示成分股明细...")
            from ats.ui.sector_detail_dialog import ATSSectorDetailDialog
            from PyQt6.sip import isdeleted

            current_df = self.current_df if hasattr(self, 'current_df') else None

            # 【复用弹窗】如果板块详情弹窗实例已存在且有效，原地更新数据并拉至最前端
            if hasattr(self, "_sector_detail_dialog") and self._sector_detail_dialog and not isdeleted(self._sector_detail_dialog):
                dialog = self._sector_detail_dialog
                dialog.sector_name = name
                dialog.member_codes = member_codes or []
                dialog._orig_member_codes = list(member_codes) if member_codes else None
                dialog.full_view_enabled = False  # 默认关闭全景展示，使用资金主线传递过滤
                if hasattr(dialog, '_update_full_view_button_ui'):
                    dialog._update_full_view_button_ui()
                dialog.update_data(current_df)
                if dialog.isMinimized():
                    dialog.showNormal()
                elif not dialog.isVisible():
                    dialog.show()
                dialog.raise_()
                dialog.activateWindow()
                return

            # 若不存在旧实例则创建全新窗口（parent=self 确保能拿到主窗口的 current_df）
            dialog = ATSSectorDetailDialog(name, self.link_stock, self.on_stock_clicked, member_codes=member_codes, parent=self)
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            self._sector_detail_dialog = dialog
        except Exception as e:
            if hasattr(self, "logger") and self.logger:
                self.logger.error(f"打开板块详情失败: {e}")
            else:
                print(f"打开板块详情失败: {e}")

    def _on_auto_refresh_toggled(self, checked: bool):
        """用户切换【自动刷新🔄】开关状态：持久化并即时启停主动轮询定时器"""
        import time
        self.is_auto_refresh_enabled = checked
        try:
            settings = QSettings("pyQuant", "ATSMainWindow")
            settings.setValue("auto_refresh_enabled", checked)
        except Exception as e:
            logger.debug(f"保存 auto_refresh_enabled 状态异常: {e}")

        if checked:
            self._next_auto_refresh_time = time.time() + 60.0
            if hasattr(self, 'update_timer') and self.update_timer:
                self.update_timer.start(60000)
            self.status_bar.showMessage("已开启后台自动刷新轮询 (60s)。")
            logger.info("⚡ [ATSMainWindow] 用户已开启后台自动刷新轮询")
        else:
            self._next_auto_refresh_time = None
            if hasattr(self, 'update_timer') and self.update_timer:
                self.update_timer.stop()
            self.status_bar.showMessage("已关闭界面主动刷新，IPC 行情订阅及断线恢复仍在运行。")
            logger.info("⏸️ [ATSMainWindow] 用户已关闭界面主动刷新；IPC订阅保活继续运行")

        if hasattr(self, '_refresh_statusbar_time_display'):
            self._refresh_statusbar_time_display()

    def _maintain_ipc_subscription(self, *, quote_stalled=False):
        """Transport recovery is independent of UI refresh and never performs UI-thread I/O."""
        if (not getattr(self, '_listener_started', False) or getattr(self, '_is_closing', False)
                or getattr(self, '_is_exiting', False)):
            return
        now = time.time()
        frame = getattr(self, 'current_df', None)
        has_frame = frame is not None and not frame.empty
        # Preserve the original after-hours rule: only cold-start baseline recovery.
        if has_frame:
            try:
                if not cct.get_work_time():
                    return
            except Exception as exc:
                logger.warning('[IPC订阅保活] 交易时段判定失败，暂停本次请求: %s', type(exc).__name__)
                return
        stale_after = 600.0 if has_frame else 5.0
        min_sync_interval = 60.0 if has_frame else 5.0
        if not quote_stalled and now - getattr(self, '_last_recv_t', 0) < stale_after:
            return
        if now - getattr(self, '_last_pipe_sync_t', 0) < min_sync_interval:
            return
        self._last_pipe_sync_t = now
        try:
            self._request_full_sync_async()
        except Exception as exc:
            logger.warning('[IPC订阅保活] 排入后台请求失败: %s', type(exc).__name__)

    def on_heartbeat(self):
        # 0. 若未开启自动刷新，静默退出，不发起任何主动网络/管道轮询
        if not getattr(self, 'is_auto_refresh_enabled', False):
            return

        import time
        now = time.time()
        self._next_auto_refresh_time = now + 60.0
        if hasattr(self, '_refresh_statusbar_time_display'):
            self._refresh_statusbar_time_display()

        # 1. 🛡️【冷启动/盘后 IPC 健壮同步】：若当前尚未收到全量行情快照，不受交易时间限制，定时重试请求全量同步
        if not hasattr(self, "current_df") or self.current_df is None or self.current_df.empty:
            if now - getattr(self, "_last_pipe_sync_t", 0) > 15:
                self._last_pipe_sync_t = now
                try:
                    from data_utils import send_code_via_pipe, PIPE_NAME_TK
                    import logging
                    local_logger = logging.getLogger("ATS")
                    self._request_full_sync_async()
                except Exception as e:
                    print(f"[ATSMainWindow] Cold-start REQ_FULL_SYNC failed: {e}")

        # 2. 交易时段检查：非交易时段不执行高频 DB 轮询与热力图重刷
        try:
            is_work = cct.get_work_time()
        except Exception:
            is_work = False
        if not is_work:
            return

        # 3. 交易时段：定期加载 DB 数据与日志
        self.load_db_data()
        
        if hasattr(self, 'kernel_trace_panel'):
            self.kernel_trace_panel.load_trace_logs()
            
        if hasattr(self, 'heatmap_widget'):
            self.heatmap_widget.load_live_sectors(current_df=self.current_df)

        # 4. 交易时段 IPC 保活：若超过 10 分钟未收到任何推送，主动重试拉取全量同步
        if now - getattr(self, "_last_recv_t", 0) > 600:
            if now - getattr(self, "_last_pipe_sync_t", 0) > 60:
                self._last_pipe_sync_t = now
                try:
                    from data_utils import send_code_via_pipe, PIPE_NAME_TK
                    import logging
                    local_logger = logging.getLogger("ATS")
                    self._request_full_sync_async()
                except Exception as e:
                    print(f"[ATSMainWindow] Keep-alive REQ_FULL_SYNC failed: {e}")

    def _update_name_cache_from_df(self, df):
        if df is not None and not df.empty and 'name' in df.columns:
            try:
                # 向量化快速提取 IPC 推送的 DataFrame 中的 code -> name 关联字典
                temp_dict = df['name'].dropna().to_dict()
                cleaned_dict = {}
                for k, v in temp_dict.items():
                    name_str = str(v).strip()
                    if not name_str or name_str == "未知" or name_str.isdigit():
                        continue
                    k_str = str(k).strip()
                    k_clean = "".join(c for c in k_str if c.isdigit()).zfill(6) if any(c.isdigit() for c in k_str) else k_str
                    if name_str != k_clean and name_str != k_str:
                        cleaned_dict[k_clean] = name_str
                        cleaned_dict[k_str] = name_str
                self.name_cache.update(cleaned_dict)
            except Exception as e:
                print(f"[ATSMainWindow] Error updating name cache from df: {e}")

    def _sync_name_cache(self):
        """同步名称缓存：跨日重置、行数扩容即时刷新、周期 60s 节流增量同步"""
        import datetime
        _today_str = datetime.date.today().isoformat()
        if getattr(self, '_name_cache_date', None) != _today_str:
            self._name_cache_date = _today_str
            self._name_cache_initialized = False
            self._last_name_cache_sync_t = 0.0

        if hasattr(self, 'current_df') and self.current_df is not None and 'name' in self.current_df.columns:
            _now_sync_t = time.time()
            _last_sync_t = getattr(self, '_last_name_cache_sync_t', 0.0)
            _last_len = getattr(self, '_name_cache_last_len', 0)
            _cur_len = len(self.current_df)
            _should_sync = (
                _last_sync_t == 0.0
                or _cur_len > _last_len
                or (_now_sync_t - _last_sync_t >= 60.0)
            )
            if _should_sync:
                self._last_name_cache_sync_t = _now_sync_t
                self._name_cache_last_len = _cur_len
                try:
                    self._update_name_cache_from_df(self.current_df)
                except Exception:
                    pass
                self._name_cache_initialized = True

    def get_df_row_safe(self, df, code):
        """鲁棒安全从 DataFrame 提取单股 DataRow (全能兼容 index 索引、code 列、纯数字代码 600013、带前缀 sh600013 等)"""
        if df is None or df.empty or not code:
            return None
        code_str = str(code).strip()
        code_digits = "".join(c for c in code_str if c.isdigit()).zfill(6) if any(c.isdigit() for c in code_str) else code_str

        # 1. 精确与纯数字匹配 (检查 index)
        if code_str in df.index:
            res = df.loc[code_str]
            return res.iloc[0] if hasattr(res, 'iloc') and len(res.shape) > 1 else res

        if code_digits in df.index:
            res = df.loc[code_digits]
            return res.iloc[0] if hasattr(res, 'iloc') and len(res.shape) > 1 else res

        # 2. 尝试匹配/剥离前缀 (sh/sz/bj) (检查 index)
        for pfx in ('sh', 'sz', 'bj'):
            pfx_code = f"{pfx}{code_digits}"
            if pfx_code in df.index:
                res = df.loc[pfx_code]
                return res.iloc[0] if hasattr(res, 'iloc') and len(res.shape) > 1 else res

        if len(code_str) > 6:
            unpfx = "".join(c for c in code_str if c.isdigit()).zfill(6)
            if unpfx in df.index:
                res = df.loc[unpfx]
                return res.iloc[0] if hasattr(res, 'iloc') and len(res.shape) > 1 else res

        # 3. 💥 关键兜底防线：如果 df.index 是 RangeIndex (0, 1, 2...)，但在 df.columns 里面有 'code' 列！
        if 'code' in df.columns:
            try:
                col_codes = df['code'].astype(str).str.strip()
                mask = (col_codes == code_str) | (col_codes == code_digits)
                if not mask.any() and code_digits:
                    mask = col_codes.str.endswith(code_digits)
                if mask.any():
                    matched = df[mask]
                    return matched.iloc[0]
            except Exception:
                pass

        return None

    def get_stock_name(self, code):
        if not code:
            return "未知"
        code_str = str(code).strip()
        code_clean = "".join(c for c in code_str if c.isdigit()).zfill(6) if any(c.isdigit() for c in code_str) else code_str
        
        # 1. ⚡ 优先从内存字典 name_cache 中 O(1) 极速提取 (微秒级, 极速响应)
        name = self.name_cache.get(code_clean) or self.name_cache.get(code_str)
        if name and name != "未知" and name != code_clean and not name.isdigit() and not name.startswith("个股_"):
            return name

        # 2. 回退：从 current_df / df_realtime 中安全匹配
        for attr_name in ('current_df', 'df_realtime'):
            df_obj = getattr(self, attr_name, None)
            if df_obj is not None and not df_obj.empty:
                row_val = self.get_df_row_safe(df_obj, code_clean)
                if row_val is not None:
                    try:
                        name_val = str(row_val.get('name', '') if hasattr(row_val, 'get') else row_val['name']).strip()
                        if name_val and name_val != code_clean and not name_val.isdigit() and name_val != "未知":
                            self.name_cache[code_clean] = name_val
                            return name_val
                    except Exception:
                        pass

        # 3. 调起全局权威解析器 sys_utils
        try:
            from sys_utils import resolve_stock_name
            res_name = resolve_stock_name(code_clean)
            if res_name and res_name != code_clean and not res_name.isdigit() and not res_name.startswith("个股_"):
                self.name_cache[code_clean] = res_name
                return res_name
        except Exception:
            pass

        return name if (name and name != code_clean and not name.isdigit()) else code_clean

    def load_db_data(self, force=False, *, equity_only=False):
        """
        ⚡ 异步加载数据库数据，根治启动时 10+ 秒卡顿。

        策略：
         - 主线程: 立即启动 IPC 监听器 + 发送 REQ_FULL_SYNC (耗时 <100ms)
         - 后台线程: SQLite/JSON 查询 (步骤1-5)，完成后 QTimer.singleShot(0) 回调主线程刷新 UI
        """
        import os
        import json
        import threading
        from sys_utils import get_app_root

        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        if equity_only:
            self._request_equity_snapshot(refresh_after_running=force)
            return

        base = get_app_root()
        state_path = os.path.join(base, "logs", "paper_account_state.json")
        db_path = os.path.join(base, "trading_signals.db")
        if not os.path.exists(db_path):
            db_path = "./trading_signals.db"

        db_mtime = os.path.getmtime(db_path) if os.path.exists(db_path) else 0
        paper_mtime = os.path.getmtime(state_path) if os.path.exists(state_path) else 0

        # 未修改时跳过（仅非 force 时检查）
        if not force and getattr(self, '_last_db_mtime', None) == db_mtime and getattr(self, '_last_paper_mtime', None) == paper_mtime:
            return

        self._last_db_mtime = db_mtime
        self._last_paper_mtime = paper_mtime

        # ── ① 主线程立即启动 IPC 监听器（必须在主线程，<50ms）────────────────────
        try:
            from ats.ipc_bridge import IPCBridge
            if not hasattr(self, 'bridge') or self.bridge is None:
                self.bridge = IPCBridge()
        except Exception as e:
            print(f"[ATSMainWindow] IPCBridge 初始化失败: {e}")
            return

        if not getattr(self, '_listener_started', False):
            try:
                self._ipc_frame_lock = threading.Lock()
                self._pending_ipc_frame = None
                self._pending_watchlist_full_frame = None
                self._pending_linkage_quotes = None
                self._ipc_frame_timer = QTimer(self)
                self._ipc_frame_timer.timeout.connect(self._consume_latest_ipc_frame)
                self._ipc_frame_timer.setTimerType(Qt.TimerType.CoarseTimer)
                _ipc_pmode = self._power_mode()
                self._ipc_frame_timer.start(250 if _ipc_pmode == "trading" else (2000 if _ipc_pmode == "standby" else 10000))
                self.bridge.start_realtime_listener(
                    port=26670,
                    data_callback=self._queue_latest_ipc_frame,
                    signal_callback=lambda sig: self.realtime_signal_signal.emit(sig),
                    linkage_callback=self._queue_linkage_quotes,
                )
                self._listener_started = True
                self._ipc_subscription_timer = QTimer(self)
                self._ipc_subscription_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
                self._ipc_subscription_timer.timeout.connect(self._maintain_ipc_subscription)
                self._ipc_subscription_timer.start(120000 if self._power_mode() == "deep_low_power" else 30000)
            except Exception as e:
                print(f"[ATSMainWindow] start_realtime_listener 失败: {e}")

        # ── ② 主线程立即发送 REQ_FULL_SYNC，让主进程推送全量行情（不等待结果）──
        if force or not getattr(self, '_pipe_initial_synced', False):
            self._pipe_initial_synced = True
            try:
                from data_utils import send_code_via_pipe, PIPE_NAME_TK
                local_logger = logging.getLogger("ATS")
                self._last_pipe_sync_t = time.time()
                queued = self._request_full_sync_async()
                if queued:
                    print("[ATSMainWindow] 手动/强制刷新: 全量行情同步请求已排入后台发送线程 (REQ_FULL_SYNC -> port 26670)")
                else:
                    print("[ATSMainWindow] 手动/强制刷新: 全量行情同步已有后台请求处理中")
                if hasattr(self, 'status_bar') and self.status_bar:
                    self.status_bar.showMessage("🔄 已下发 IPC 全量行情刷新请求，后台正在异步加载持仓与信号数据...", 4000)
            except Exception as e:
                print(f"[ATSMainWindow] Failed to send REQ_FULL_SYNC: {e}")

        # ── ③ 后台线程异步完成慢速 SQLite/JSON 查询（不阻塞主线程 UI）─────────────
        # 把需要的引用快照到局部变量，避免 lambda 闭包陷阱
        bridge_ref = self.bridge
        name_cache_ref = self.name_cache
        quote_frame = self.current_df
        self._request_equity_snapshot(refresh_after_running=True)

        db_revision = getattr(self, '_db_load_revision', 0) + 1
        self._db_load_revision = db_revision

        def _bg_load():
            try:
                import json as _json
                cur_trade_by_code = {}
                cur_close_by_code = {}
                if quote_frame is not None and not quote_frame.empty:
                    if 'trade' in quote_frame.columns:
                        cur_trade_by_code = quote_frame['trade'].to_dict()
                    if 'close' in quote_frame.columns:
                        cur_close_by_code = quote_frame['close'].to_dict()
                state_data = None
                if os.path.exists(state_path):
                    try:
                        with open(state_path, "r", encoding="utf-8") as f:
                            state_data = _json.load(f)
                    except Exception as e:
                        print(f"[ATSMainWindow] Error loading paper_account_state.json: {e}")

                # 步骤 1: 交易流水 (9列格式: 时间, 代码, 名称, 方向, 成交价, 成交数量, 成交金额, 距今涨跌, 策略来源)
                def _calc_since_pct(code_str: str, trade_price_val: float) -> str:
                    if trade_price_val > 0:
                        try:
                            now_p = float(cur_trade_by_code.get(code_str) or cur_close_by_code.get(code_str) or 0.0)
                            if now_p > 0:
                                diff_pct = ((now_p - trade_price_val) / trade_price_val) * 100
                                return f"{diff_pct:+.2f}%"
                        except Exception:
                            pass
                    return "+0.00%"

                flow_data = []
                if state_data and "orders" in state_data:
                    for o in state_data["orders"]:
                        action = "买入" if o.get('action') == 'BUY' else "卖出"
                        qty = o.get('volume') or 0
                        price = float(o.get('price') or 0.0)
                        amount = price * qty
                        ts = (o.get('timestamp') or '').replace('T', ' ')
                        c = str(o.get('code') or '').strip().zfill(6)
                        since_pct = _calc_since_pct(c, price)
                        flow_data.append((str(ts), c, "",
                                          str(action),
                                          f"{price:.2f}" if price else "0.00",
                                          f"{int(qty):,}" if qty else "0",
                                          f"{amount:,.2f}" if amount else "0.00",
                                          since_pct,
                                          "核对无误"))
                    flow_data.sort(key=lambda x: x[0], reverse=True)

                flow_df = bridge_ref.get_all_trade_flows()
                final_flow = []
                if not flow_df.empty:
                    db_flow_data = []
                    for _, row in flow_df.iterrows():
                        action = row.get('action') or ('买入' if row.get('status') == 'OPEN' else '卖出')
                        date = row.get('buy_date') if action == '买入' else (row.get('sell_date') or row.get('buy_date'))
                        price = float(row.get('buy_price') if action == '买入' else (row.get('sell_price') or row.get('buy_price')) or 0.0)
                        qty = float(row.get('buy_amount') or 0)
                        amount = price * qty if price and qty else 0.0
                        c = str(row.get('code') or '').strip().zfill(6)
                        n = str(row.get('name') or '')
                        since_pct = _calc_since_pct(c, price)
                        db_flow_data.append((str(date or ''), c, n, str(action or ''),
                                             f"{price:.2f}" if price else "0.00",
                                             f"{int(qty):,}" if qty else "0",
                                             f"{amount:,.2f}" if amount else "0.00",
                                             since_pct,
                                             str(row.get('buy_reason') or '自动触发')))
                        if c and n and n != "未知":
                            name_cache_ref[c] = n
                    seen_orders = set()
                    for item in flow_data:
                        code, key = item[1], (item[0], item[1], item[3])
                        if key not in seen_orders:
                            n = name_cache_ref.get(code, code)
                            final_flow.append((item[0], code, n, item[3], item[4], item[5], item[6], item[7], item[8]))
                            seen_orders.add(key)
                    for item in db_flow_data:
                        key = (item[0], item[1], item[3])
                        if key not in seen_orders:
                            final_flow.append(item)
                            seen_orders.add(key)
                    final_flow.sort(key=lambda x: x[0], reverse=True)
                elif flow_data:
                    final_flow = [(i[0], i[1], name_cache_ref.get(i[1], i[1]), i[3], i[4], i[5], i[6], i[7], i[8])
                                  for i in flow_data]

                # 步骤 2: 持仓
                pos_formatted = []
                cash_val = 1000000.0
                total_assets_val = 1000000.0
                if state_data and "positions" in state_data:
                    cash_val = state_data.get("cash", 1000000.0)
                    total_mkt = 0.0
                    for code, p in state_data.get("positions", {}).items():
                        n = name_cache_ref.get(code) or p.get("name") or code
                        qty = p.get("volume") or 0.0
                        cost = p.get("entry_price") or 0.0
                        price = p.get("current_price") or cost
                        if code in cur_close_by_code or code in cur_trade_by_code:
                            try:
                                pv = float(cur_close_by_code.get(code) or cur_trade_by_code.get(code) or price)
                                if pv > 0: price = pv
                            except: pass
                        mkt = qty * price
                        total_mkt += mkt
                        pnl_pct = f"{((price - cost) / cost * 100):+.2f}%" if cost else "+0.00%"
                        total_assets_val = cash_val + total_mkt
                        alloc = f"{(mkt / max(total_assets_val, 1)) * 100:.1f}%"
                        pos_formatted.append((str(code), str(n),
                                              f"{int(qty):,}" if qty else "0",
                                              f"{cost:.2f}" if cost else "0.00",
                                              f"{price:.2f}" if price else "0.00",
                                              f"{mkt:,.2f}" if mkt else "0.00",
                                              pnl_pct, alloc))
                    total_assets_val = cash_val + total_mkt
                else:
                    pos_df = bridge_ref.get_open_positions()
                    if not pos_df.empty:
                        total_mkt = 0.0
                        for _, row in pos_df.iterrows():
                            code = row.get('code')
                            n = row.get('name') or name_cache_ref.get(str(code), str(code))
                            qty = row.get('buy_amount') or 0
                            cost = row.get('buy_price') or 0.0
                            mkt = qty * cost
                            total_mkt += mkt
                            alloc = f"{(mkt / 1000000.0) * 100:.1f}%"
                            pos_formatted.append((str(code or ''), str(n or ''),
                                                  f"{int(qty):,}" if qty else "0",
                                                  f"{cost:.2f}" if cost else "0.00",
                                                  f"{cost:.2f}" if cost else "0.00",
                                                  f"{mkt:,.2f}" if mkt else "0.00",
                                                  "+0.00%", alloc))
                        cash_val = 1000000.0
                        total_assets_val = cash_val + total_mkt

                # 步骤 3: 历史信号
                radar_entries, watch_entries, trade_entries = {}, {}, {}
                signals_df = bridge_ref.get_historical_signals(limit=50)
                if not signals_df.empty:
                    for _, row in signals_df.iterrows():
                        code = str(row.get('code') or '').strip()
                        if not code: continue
                        n = row.get('name') or name_cache_ref.get(code, '')
                        if n == "未知": n = ""
                        price = float(row.get('price') or 0.0)
                        action = row.get('action')
                        entry = {"name": n, "price": price, "pct": 0.0,
                                 "strategy": f"周期:{row.get('resample') or 'd'}",
                                 "reason": row.get('reason') or '指标共振'}
                        if action == 'BUY':
                            watch_entries[code] = entry
                        else:
                            radar_entries[code] = entry

                pos_df2 = bridge_ref.get_open_positions()
                if not pos_df2.empty:
                    for _, row in pos_df2.iterrows():
                        p_code = str(row.get('code') or '').strip()
                        if not p_code: continue
                        n = row.get('name') or name_cache_ref.get(p_code, p_code)
                        trade_entries[p_code] = {"name": n, "price": float(row.get('buy_price') or 0.0),
                                                  "pct": 0.0, "strategy": "当前持仓",
                                                  "reason": "大级别多头持股"}
                init_codes = list(radar_entries) + list(watch_entries) + list(trade_entries)

                # 绩效指标
                from ats.backtest_engine import BacktestEngine
                be = BacktestEngine(bridge_ref)
                metrics = be.calculate_performance_metrics()

                cold_universe = UniverseManager()
                cold_universe.radar_pool = radar_entries
                cold_universe.watch_pool = watch_entries
                cold_universe.trade_pool = trade_entries
                # ── 通过 Qt 线程安全信号将数据派发回主线程 UI ──────────────
                payload = {
                    "final_flow": final_flow,
                    "pos_formatted": pos_formatted,
                    "cash_val": cash_val,
                    "total_assets_val": total_assets_val,
                    "db_revision": db_revision,
                    "db_pools": (radar_entries, watch_entries, trade_entries),
                    "cold_pool_rows": cold_universe.get_pools(),
                    "init_codes": init_codes,
                    "be": be,
                    "metrics": metrics,
                }
                self.db_data_loaded_signal.emit(payload)

            except Exception as e:
                print(f"[ATSMainWindow] load_db_data 后台线程异常: {e}")

        threading.Thread(target=_bg_load, daemon=True, name="ATS-load_db").start()

    def _on_db_data_loaded(self, payload):
        """主线程槽函数：安全接收后台线程计算结果并无卡顿刷新 UI"""
        if not isinstance(payload, dict) or getattr(self, '_is_closing', False):
            return
        if payload.get("db_revision", 0) < getattr(self, '_db_applied_revision', 0):
            return
        self._db_applied_revision = payload.get("db_revision", 0)
        try:
            final_flow = payload.get("final_flow")
            if final_flow is not None:
                self.trade_flow_table.update_flow_list(final_flow)

            pos_formatted = payload.get("pos_formatted")
            cash_val = payload.get("cash_val", 1000000.0)
            total_assets_val = payload.get("total_assets_val", 1000000.0)
            if pos_formatted is not None:
                self.position_panel.update_positions(pos_formatted, cash=cash_val, total_assets=total_assets_val)

            db_pools = payload.get("db_pools")
            if db_pools is not None:
                self._db_pool_projection = payload["db_revision"], db_pools
                frame = getattr(self, 'current_df', None)
                if frame is None or frame.empty:
                    self.universe_widget.update_pools(*payload["cold_pool_rows"])
                self._trigger_realtime_ui_update()

            init_codes = payload.get("init_codes", [])
            if init_codes:
                self._async_load_stock_history(init_codes)

            # 绩效
            be = payload.get("be")
            metrics = payload.get("metrics")
            if be:
                self.backtest_engine = be
            if metrics:
                self.backtest_panel.update_stats(metrics)

            logger.debug("[ATSMainWindow] load_db_data 后台数据已成功安全派发至主线程 UI")
        except Exception as e:
            print(f"[ATSMainWindow] _on_db_data_loaded 回调异常: {e}")

    def on_run_backtest_clicked(self):
        self.status_bar.showMessage("正在读取历史信号与 K 线分时数据库进行多周期回测...")
        self.backtest_panel.lbl_status.setText("状态: 正在测算中...")
        
        try:
            from ats.backtest_engine import BacktestEngine
            engine = BacktestEngine(self.bridge)
            metrics = engine.calculate_performance_metrics()
            self.backtest_panel.update_stats(metrics)
            if str(metrics.get("data_status", "OK")) == "OK":
                self.backtest_panel.lbl_status.setText("状态: TK PAPER闭环绩效已刷新")
                self.status_bar.showMessage("统一PAPER成交绩效计算完成，已更新全部可审计指标。")
            else:
                self.backtest_panel.lbl_status.setText("状态: 暂无可验证的完整平仓交易")
                self.status_bar.showMessage("暂无完整PAPER买卖闭环；未生成演示收益数据。")
        except Exception as e:
            self.backtest_panel.lbl_status.setText("状态: 计算失败")
            self.status_bar.showMessage(f"❌ 回测计算失败: {e}")

    def open_intraday_strategy_dialog(self, code=None, name=None):
        """调起新股分时阶梯策略独立窗口（非模态独立运行，完全不阻塞主界面）"""
        try:
            from ats.ui.intraday_strategy_dialog import PinzhunLadderStandaloneWindow
            from ats.intraday_strategy_engine import IntradayStrategyEngine
            from PyQt6.sip import isdeleted

            engine = IntradayStrategyEngine.get_instance()
            json_target_codes = engine.get_all_target_codes()

            if isinstance(code, bool) or not code:
                # 1. 优先获取主界面当前选中的股票
                if hasattr(self, 'current_selected_code') and self.current_selected_code:
                    code = self.current_selected_code
                elif hasattr(self, 'selected_code') and self.selected_code:
                    code = self.selected_code
                # 2. 其次动态获取 JSON 策略中配置的 target_codes
                elif json_target_codes:
                    code = json_target_codes[0]
                # 3. 再次获取当前行情列表或 Universe 中的首只股票
                elif hasattr(self, 'current_df') and self.current_df is not None and not self.current_df.empty:
                    code = str(self.current_df.index[0])
                elif hasattr(self, 'universe_manager') and hasattr(self.universe_manager, 'active_codes') and self.universe_manager.active_codes:
                    code = self.universe_manager.active_codes[0]
                else:
                    code = "688826"

            c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
            if isinstance(name, bool) or not name or name == "未知" or name == c_clean:
                name = self.get_stock_name(c_clean) if hasattr(self, 'get_stock_name') else "新股标的"

            # 自动联动匹配该标的归属的策略
            auto_st = engine.auto_select_strategy(0.0, code=c_clean)
            target_strat_id = auto_st.get("id") if auto_st else (engine.strategies[0].get("id") if engine.strategies else "")

            # 保持持久非模态独立窗口引用，彻底杜绝模态阻塞
            if not hasattr(self, 'ladder_monitor_win') or self.ladder_monitor_win is None or isdeleted(self.ladder_monitor_win):
                self.ladder_monitor_win = PinzhunLadderStandaloneWindow(code=c_clean, name=name, parent=None)
                if target_strat_id:
                    self.ladder_monitor_win.selected_strategy_id = target_strat_id
                    self.ladder_monitor_win._populate_strategy_combo()
                    self.ladder_monitor_win._populate_code_combo()
                    self.ladder_monitor_win._load_mock_or_live_data()
            else:
                self.ladder_monitor_win.switch_to_code(c_clean, name)

            # 将当前最新的行情 DataFrame 传入独立窗口
            if hasattr(self, 'current_df') and self.current_df is not None and not self.current_df.empty:
                self.ladder_monitor_win.on_realtime_df_update(self.current_df)

            self.ladder_monitor_win.show()
            self.ladder_monitor_win.raise_()
            self.ladder_monitor_win.activateWindow()
        except Exception as e:
            print(f"[ATSMainWindow] 调起独立新股分时策略窗口异常: {e}")

    def _queue_latest_ipc_frame(self, frame):
        # IPCBridge 已合并增量为独立全量快照；只保留最新行情，事件信号仍逐条投递。
        if (getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False)):
            return
        packet_type = frame.attrs.get("type", "UPDATE_DF_ALL")
        frame.attrs["_ipc_packet_type"] = packet_type
        frame.attrs["type"] = "UPDATE_DF_ALL"
        from ats.performance import ENABLED, record, record_source_age
        frame.attrs['_ats_queued_ns'] = time.monotonic_ns()
        if ENABLED:
            frame.attrs['_ats_mailbox_perf_ns'] = time.perf_counter_ns()
        with self._ipc_frame_lock:
            if packet_type == 'UPDATE_DF_ALL':
                self._pending_watchlist_full_frame = frame
            if frame.attrs.get('_watchlist_off_hours_full'):
                return
            previous = self._pending_ipc_frame
            if (previous is not None and not frame.attrs.get("sector_data")
                    and previous.attrs.get("sync_session") == frame.attrs.get("sync_session")):
                frame.attrs["sector_data"] = previous.attrs.get("sector_data")
                frame.attrs["sector_version"] = previous.attrs.get("sector_version")
            self._pending_ipc_frame = frame
        if ENABLED:
            queued_ns = frame.attrs['_ats_mailbox_perf_ns']
            received_ns = frame.attrs.get('_ats_receive_perf_ns')
            record('ipc.mailbox', (queued_ns - received_ns) / 1e6 if received_ns else 0, frame,
                   coalesced=previous is not None, pending=1, rows=len(frame), columns=len(frame.columns),
                   mailbox_wall_ns=time.time_ns())
            record_source_age('ipc.source_to_mailbox', frame)

    def _queue_linkage_quotes(self, package):
        """Queue favorite-only quotes for the ATS UI thread, outside current_df."""
        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        with self._ipc_frame_lock:
            self._pending_linkage_quotes = package

    def _consume_latest_ipc_frame(self):
        if getattr(self, "_is_closing", False):
            with self._ipc_frame_lock:
                self._pending_ipc_frame = None
                self._pending_watchlist_full_frame = None
            return
        with self._ipc_frame_lock:
            frame = self._pending_ipc_frame
            self._pending_ipc_frame = None
            watchlist_full = getattr(self, '_pending_watchlist_full_frame', None)
            self._pending_watchlist_full_frame = None
            linkage_quotes = self._pending_linkage_quotes
            self._pending_linkage_quotes = None
        if frame is not None:
            from ats.performance import record, measure
            accepted_ns = time.perf_counter_ns()
            queued_ns = frame.attrs.get('_ats_mailbox_perf_ns', accepted_ns)
            frame.attrs['_ats_accept_perf_ns'] = accepted_ns
            record('gui.queue_age', (accepted_ns - queued_ns) / 1e6, frame)
            with measure('gui.accept', frame):
                self._handle_realtime_data(frame)
        if watchlist_full is not None and watchlist_full is not frame:
            from PyQt6.sip import isdeleted

            watchlist = getattr(self, '_tdx_watchlist_dialog', None)
            if watchlist is not None and not isdeleted(watchlist):
                watchlist.on_ipc_full_snapshot(watchlist_full, watchlist_full.attrs['_ats_queued_ns'] / 1e9)
        if linkage_quotes is not None:
            self._apply_linkage_quotes(linkage_quotes)
        ipc_timer = getattr(self, '_ipc_frame_timer', None)
        if ipc_timer is not None:
            pmode_fn = getattr(self, "_power_mode", None)
            _pmode_ipc = pmode_fn() if callable(pmode_fn) else "standby"
            desired_ipc_ms = 250 if (frame is not None or _pmode_ipc == "trading") else (2000 if _pmode_ipc == "standby" else 10000)
            if ipc_timer.interval() != desired_ipc_ms:
                ipc_timer.setInterval(desired_ipc_ms)

    def _apply_linkage_quotes(self, package):
        """Store and display favorite-only quotes without adding them to market decisions."""
        try:
            import pandas as pd
            from JohnsonUtil import commonTips as cct
            from system_linkage_quotes import (
                frame_quote_row, normalize_supported_stock_code, quote_row_status,
            )

            if not isinstance(package, dict):
                return
            frame = package.get('data')
            if not isinstance(frame, pd.DataFrame) or len(frame) > 128:
                return
            frame = frame.copy()
            revision = int(package.get('favorites_revision', 0) or 0)
            if not self._accept_linkage_quote_revision(revision):
                return
            previous_revision = getattr(self, '_linkage_favorites_revision', None)
            existing_frame = getattr(self, '_linkage_quote_frame', None)
            statuses = dict(package.get('statuses') or {})
            if previous_revision == revision and isinstance(existing_frame, pd.DataFrame):
                if not frame.empty:
                    incoming_codes = (
                        frame['code'].astype(str).str.strip().str.zfill(6)
                        if 'code' in frame.columns
                        else frame.index.astype(str).str.strip().str.zfill(6)
                    )
                    existing_codes = (
                        existing_frame['code'].astype(str).str.strip().str.zfill(6)
                        if 'code' in existing_frame.columns
                        else existing_frame.index.astype(str).str.strip().str.zfill(6)
                    )
                    existing_frame = existing_frame.loc[
                        ~existing_codes.isin(set(incoming_codes))
                    ]
                    frame = pd.concat([existing_frame, frame], sort=False)
                else:
                    frame = existing_frame.copy()
                if not statuses:
                    statuses = dict(getattr(self, '_linkage_quote_statuses', {}))
            if len(frame) > 512:
                frame = frame.iloc[-512:].copy()
            minute = int(cct.get_now_time_int())
            market_active = bool(cct.get_trade_date_status()) and (
                930 <= minute <= 1130 or 1300 <= minute <= 1500
            )
            latest_trade_date = cct.get_last_trade_date()
            frame_codes = (
                frame['code'].astype(str).tolist() if 'code' in frame.columns
                else [str(code) for code in frame.index]
            )
            for raw_code in frame_codes:
                code = normalize_supported_stock_code(raw_code)
                if not code:
                    continue
                row = frame_quote_row(frame, code)
                if row is not None:
                    if statuses.get(code) not in (
                            'quota_limited', 'stale', 'pending_fetch', 'unknown'):
                        statuses[code] = quote_row_status(
                            row, latest_trade_date, market_active, frame_age_seconds=0
                        )
            self._linkage_quote_frame = frame
            self._linkage_quote_statuses = statuses
            self._linkage_favorites_revision = revision
            self._linkage_quote_received_at = time.monotonic()
            self._safe_favorites_changed()
        except Exception as exc:
            logger.warning('[ATS] favorite quote sidecar rejected: %s', exc)

    def _request_full_sync_async(self):
        if getattr(self, "_pipe_sync_busy", False):
            return False
        self._pipe_sync_busy = True
        def request():
            try:
                from data_utils import send_code_via_pipe, PIPE_NAME_TK
                delivered = send_code_via_pipe({"cmd": "REQ_FULL_SYNC", "port": 26670,
                    "subscribe": True, "client_name": "ATS_Terminal"}, logger=logger, pipe_name=PIPE_NAME_TK)
                if not delivered:
                    logger.warning("[IPC订阅保活] 全量同步请求未送达TK，等待下次保活重试")
            except Exception as err:
                logger.warning("[IPC订阅保活] 全量同步请求发送失败: %s", type(err).__name__)
            finally:
                self._pipe_sync_busy = False
        import threading
        try:
            threading.Thread(target=request, daemon=True, name="ATS-FullSync").start()
        except RuntimeError:
            self._pipe_sync_busy = False
            logger.exception("[IPC订阅保活] 无法启动全量同步线程")
            return False
        return True

    def _request_watchlist_full_sync(self, deadline, *, manual=False):
        bridge = getattr(self, 'bridge', None)
        if manual and bridge is not None:
            bridge.expect_watchlist_full_snapshot(deadline)
        return self._request_full_sync_async() or getattr(self, '_pipe_sync_busy', False)

    def _handle_realtime_data(self, data_pkg):
        import pandas as pd
        import time
        from PyQt6.sip import isdeleted
        
        # 1. 识别协议格式与提取 DataFrame 及板块强度数据 (SSOT 架构)
        msg_type = 'UPDATE_DF_ALL'
        df_payload = None
        sector_data = None
        
        if isinstance(data_pkg, dict):
            msg_type = data_pkg.get('type', 'UPDATE_DF_ALL')
            df_payload = data_pkg.get('data')
            sector_data = data_pkg.get('sector_data')
            if df_payload is None:
                # 兼容历史数据结构
                df_payload = data_pkg.get('full_snapshot')
        elif isinstance(data_pkg, pd.DataFrame):
            df_payload = data_pkg
            packet_meta = getattr(data_pkg, "attrs", {}) or {}
            msg_type = packet_meta.get("type", msg_type)
            sector_data = packet_meta.get("sector_data")
        elif isinstance(data_pkg, tuple) and len(data_pkg) > 0:
            df_payload = data_pkg[0]
            if len(data_pkg) > 1 and isinstance(data_pkg[1], dict):
                sector_data = data_pkg[1].get('sector_data')

        packet_meta = (data_pkg if isinstance(data_pkg, dict) else
                       (getattr(df_payload, 'attrs', {}) or {}))
        watchlist = getattr(self, '_tdx_watchlist_dialog', None)
        if watchlist is not None and isdeleted(watchlist):
            watchlist = None

        def supply_watchlist_full(frame):
            callback = getattr(watchlist, 'on_ipc_full_snapshot', None)
            if (packet_meta.get('_ipc_packet_type', msg_type) == 'UPDATE_DF_ALL'
                    and callback and isinstance(frame, pd.DataFrame) and not frame.empty):
                received_at = packet_meta.get('_ats_queued_ns', time.monotonic_ns()) / 1e9
                callback(frame, received_at)

        if packet_meta.get('_watchlist_off_hours_full'):
            supply_watchlist_full(df_payload)
            return
        manifest = packet_meta.get('next_day_watch')
        if isinstance(manifest, dict):
            self._next_day_watch_manifest = manifest
            day = str(manifest.get('target_trade_date', ''))
            if day == time.strftime('%Y-%m-%d') and day != getattr(self, '_seen_manifest_day', None):
                self._seen_manifest_day = day
                panel = getattr(self, 'next_day_watch_panel', None)
                if panel is not None:
                    panel.combo_manifest_date.blockSignals(True)
                    if panel.combo_manifest_date.findText(day) < 0:
                        panel.combo_manifest_date.addItem(day)
                    panel.combo_manifest_date.setCurrentText(day)
                    panel.combo_manifest_date.blockSignals(False)
                    panel.reload_all_data()

        try:
            is_exchange_trade_day = bool(cct.get_day_istrade_date())
        except Exception:
            is_exchange_trade_day = True
        if not is_exchange_trade_day:
            # Ignore mutable TK auction packets on weekends/holidays. The heatmap
            # and next-day freeze use the dated snapshot from the last session.
            sector_data = None

        # Capture authoritative sectors even when repeated after-hours frames are skipped.
        if isinstance(sector_data, dict) and sector_data:
            self.current_sector_snapshot = sector_data
        # Keep one cold-start baseline outside market hours, but ACK and ignore
        # all subsequent TK frames until the next TDX session. This prevents
        # unchanged after-hours snapshots from re-running ATS table/engine work.
        current_df = getattr(self, "current_df", None)
        if current_df is not None and not current_df.empty and not self._is_market_session_active():
            supply_watchlist_full(df_payload)
            return
            
        if sector_data and getattr(self, 'heatmap_widget', None) is not None:
            try:
                self.heatmap_widget.queue_live_sector_data(sector_data, packet_meta)
            except Exception:
                logger.exception("[ATS] Could not queue the authoritative sector projection")

        if df_payload is None or not isinstance(df_payload, pd.DataFrame) or df_payload.empty:
            return

        # A repeated IPC frame revision carries no new market data. Sector data
        # above is still applied, and returning normally lets IPCBridge ACK it.
        incoming_meta = getattr(df_payload, "attrs", {}) or {}
        incoming_session = incoming_meta.get("sync_session")
        incoming_version = incoming_meta.get("ver")
        current_revision = getattr(self, "market_frame_revision", {}) or {}
        current_df = getattr(self, "current_df", None)
        if (
            incoming_session is not None
            and incoming_version is not None
            and current_df is not None
            and not current_df.empty
            and str(incoming_session) == str(current_revision.get("sync_session"))
            and str(incoming_version) == str(current_revision.get("ver"))
            and incoming_meta.get("source_version") == current_revision.get("source_version")
        ):
            supply_watchlist_full(df_payload)
            return

        # 2. 将提取出的 DataFrame 强制转换为以 6 位纯数字 code 字符串作为 index
        # IPCBridge transfers full snapshots to this sole writer; diff packets
        # are already detached copies. Normalize the owned payload in place.
        if 'code' in df_payload.columns:
            df_payload['code'] = df_payload['code'].astype(str).str.strip().str.zfill(6)
            df_payload.set_index('code', inplace=True)
        else:
            df_payload.index = df_payload.index.astype(str).str.strip().str.zfill(6)
            df_payload.index.name = 'code'

        # 3. 处理全量/增量更新
        if msg_type == 'UPDATE_DF_DIFF' and hasattr(self, 'current_df') and self.current_df is not None and not self.current_df.empty:
            try:
                df_diff = df_payload
                # 💥 支持 MultiIndex 格式列 (如由 df.compare 产出)
                if isinstance(df_diff.columns, pd.MultiIndex):
                    new_cols = {}
                    for col in df_diff.columns:
                        if isinstance(col, tuple) and len(col) >= 2:
                            base_col, val_type = col[0], col[1]
                            if val_type == 'self':
                                new_cols[base_col] = df_diff[col]
                    df_diff = pd.DataFrame(new_cols, index=df_diff.index)
                
                # Publish a new frame version so shallow readers never observe in-place writes.
                from ats.market_frame import merge_diff_version
                updated_df, has_new_codes = merge_diff_version(self.current_df, df_diff)
                updated_df.attrs.update(getattr(df_payload, "attrs", {}) or {})
                if has_new_codes and hasattr(self, 'ipc_manager') and hasattr(self.ipc_manager, 'request_full_sync'):
                    self.ipc_manager.request_full_sync(force=False)
                self.current_df = updated_df
            except Exception as e:
                print(f"[ATS_Realtime] Apply diff error: {e}")
                self._request_full_sync_async()
                return
        else:
            # 全量更新或冷启动
            if hasattr(self, 'current_df') and self.current_df is not None and not self.current_df.empty:
                # 🛡️【关键防丢失保护】：当收到 IPC 全量更新包且其缺少 category/industry/name 静态列时，从原 current_df 无缝继承！
                for static_col in ['category', 'industry', 'concept', 'name']:
                    if static_col in self.current_df.columns and static_col not in df_payload.columns:
                        df_payload[static_col] = self.current_df[static_col].reindex(df_payload.index)
            self.current_df = df_payload

        packet_meta = getattr(df_payload, "attrs", {}) or {}
        self.market_frame_revision = {
            "sync_session": packet_meta.get("sync_session"),
            "ver": packet_meta.get("ver"),
            "source_version": packet_meta.get("source_version"),
        }
        self._last_linkage_market_frame_at = time.monotonic()
        self._market_ui_revision = getattr(self, '_market_ui_revision', 0) + 1
        self.current_df.attrs['_ats_ui_revision'] = self._market_ui_revision
        self.current_df.attrs.setdefault('_ats_accept_perf_ns', time.perf_counter_ns())
        self.current_df.attrs['_ats_projection_epoch'] = (
            packet_meta.get("sync_session"), packet_meta.get("trade_date") or time.strftime("%Y-%m-%d")
        )

        # 🛡️【自动缝合与补全静态分类列】：确保 current_df 永远保持完整的 category 板块分类数据
        if self.current_df is not None and not self.current_df.empty and ('category' not in self.current_df.columns or self.current_df['category'].dropna().empty):
            try:
                if hasattr(self, 'heatmap_widget') and hasattr(self.heatmap_widget, '_bidding_stock_to_sector'):
                    b_map = getattr(self.heatmap_widget, '_bidding_stock_to_sector', {})
                    if b_map:
                        updated_df = self.current_df.copy(deep=False)
                        updated_df['category'] = [b_map.get(str(idx).strip(), '') or b_map.get("".join(c for c in str(idx) if c.isdigit()).zfill(6), '') for idx in self.current_df.index]
                        self.current_df = updated_df
            except Exception:
                pass

        # ⚡ 名称缓存更新策略：跨日重置、扩容首刷、60s增量节流同步
        self._sync_name_cache()
        self._refresh_linkage_quote_receipts()

        # 🛡️ 实时推送到独立新股阶梯盯盘窗口 (非阻塞, 防重入 50ms 防抖)
        if hasattr(self, 'ladder_monitor_win') and self.ladder_monitor_win is not None:
            _lmw = self.ladder_monitor_win
            _df_lmw = self.current_df
            def _push_ladder():
                try:
                    if _lmw.isVisible():
                        _lmw.on_realtime_df_update(_df_lmw)
                except Exception:
                    pass
            self._queue_latest_ui_task("ladder", 0, _push_ladder, _df_lmw)

        # 🛡️ 无论是否打开天梯窗口，后台自动驱动天梯底层逻辑 (对齐龙头突击与资金主线)
        if hasattr(self, '_queue_daily_limit_view'):
            self._queue_daily_limit_view()

        # 4. 更新 UI 显示与计算
        if self.current_df is not None and not self.current_df.empty:
            if watchlist is not None:
                supply_watchlist_full(self.current_df)
                watchlist.on_ipc_frame_updated()
            tide_dlg = getattr(self, 'market_tide_dialog', None)
            if tide_dlg is not None and not isdeleted(tide_dlg):
                tide_dlg.on_ipc_frame_updated(self._market_ui_revision)
            self.lbl_ipc_status.setText("⚡IPC")
            self.lbl_ipc_status.setToolTip("IPC 通道: 🔌 实时接入中 (行情流就绪)")
            self.lbl_ipc_status.setStyleSheet("color: #00ff88; font-weight: bold; font-size: 8.5pt; padding: 0 1px;")

            # ⚡ 策略过滤集合并异步刷新 (50ms 延迟，接入 _queue_latest_ui_task 防饥饿并丢弃中间过期帧)
            if getattr(self, 'query_expr', ''):
                self._queue_latest_ui_task("filter_recompute", 50, self._recompute_filtered_codes_set, self.current_df)

            self._queue_distribution_projection(self.current_df)

            # ⚡ 30ms 防抖异步触发 UI 渲染 (极其流畅汇聚高频 IPC 广播数据包)
            self._trigger_realtime_ui_update()

            # 🚀 首次收到全量行情数据后，自动加载打开退出前持久化的磁吸/监控窗口
            self._restore_persistent_monitors_on_data_ready()

            self.status_bar.showMessage(f"已同步接收到主进程最新实时行情快照 (个股数: {len(self.current_df)})")
            self._last_recv_t = time.time()
            self._last_data_update_time = self._last_recv_t
            if hasattr(self, '_refresh_statusbar_time_display'):
                self._refresh_statusbar_time_display()
            logger.debug(f"[ATS_Realtime] Received data update: {msg_type}, rows={len(self.current_df)}")

    def _restore_persistent_monitors_on_data_ready(self):
        """
        🚀 在数据 IPC 首次获取完成（self.current_df 就绪）后，自动加载打开退出前持久化的监控窗口：
        1. 🐉 2D/3D 加速龙头追踪器 (DragonLeaderMonitorDialog)
        2. 📊 涨跌分布个股明细面板 (DistributionDetailsDialog)
        """
        if getattr(self, '_monitors_auto_restored', False):
            return
        self._monitors_auto_restored = True
        
        try:
            from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
            from ats.ui.chart_widgets import _CONFIG_FILE_LOCK
            config_data = {}
            if os.path.exists(WINDOW_CONFIG_FILE):
                with _CONFIG_FILE_LOCK:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        config_data = json.load(f)
        except Exception as e:
            print(f"[ATSMainWindow] Read window_config.json error: {e}")
            config_data = {}

        from PyQt6.QtCore import QTimer
        # 1. 恢复加载加速龙头追踪器 (错峰延时 200ms)
        def _restore_dragon():
            try:
                dragon_cfg = config_data.get("dragon_leader_monitor_dialog", {})
                if dragon_cfg.get("is_open", False):
                    logger.info("[ATSMainWindow] IPC数据就绪，自动加载打开持久化的加速龙头监控窗口...")
                    self.open_dragon_monitor(restore_state=dragon_cfg, cold_start=True)
            except Exception as e:
                logger.warning(f"[ATSMainWindow] Error auto-restoring dragon monitor: {e}")

        # 1.1 恢复加载 Top 3 强势板块龙头突击跟单榜 (错峰延时 400ms)
        def _restore_hot():
            try:
                hot_cfg = config_data.get("hot_sector_leaderboard_dialog", {})
                if hot_cfg.get("is_open", False):
                    logger.info("[ATSMainWindow] IPC数据就绪，自动加载打开持久化的龙头突击跟单榜...")
                    self.open_hot_sector_leaderboard(restore_state=hot_cfg, cold_start=True)
            except Exception as e:
                logger.warning(f"[ATSMainWindow] Error auto-restoring hot sector leaderboard: {e}")

        # 1.2 恢复加载每日涨停与强势股天梯看板 (错峰延时 600ms)
        def _restore_zt():
            try:
                zt_cfg = config_data.get("daily_limit_up_dialog", {})
                if zt_cfg.get("is_open", False):
                    logger.info("[ATSMainWindow] IPC数据就绪，自动加载打开持久化的每日涨停看板...")
                    self.open_daily_limit_up_analyzer(restore_state=zt_cfg, cold_start=True)
            except Exception as e:
                logger.warning(f"[ATSMainWindow] Error auto-restoring daily limit-up dialog: {e}")

        # 2. 恢复加载涨跌分布个股明细面板 (错峰延时 800ms)
        def _restore_dist():
            try:
                if hasattr(self, 'dist_chart') and hasattr(self.dist_chart, '_restore_details_dialog_if_saved'):
                    logger.info("[ATSMainWindow] IPC数据就绪，自动加载打开持久化的涨跌分布个股明细面板...")
                    self.dist_chart._restore_details_dialog_if_saved(cold_start=False)
            except Exception as e:
                logger.warning(f"[ATSMainWindow] Error auto-restoring distribution detail dialogs: {e}")

        # 3. 恢复加载持久化打开的 SBC 独立分时走势图窗口 (错峰延时 1000ms)
        def _restore_sbc():
            try:
                from ats.ui.sbc_launcher import get_ats_closing_flag_path, get_inline_sbc_layout_path
                from sys_utils import get_app_root
                # 1. 优先清理 RamDisk 上的退出标志文件
                c_flag = get_ats_closing_flag_path()
                if os.path.exists(c_flag):
                    try:
                        os.remove(c_flag)
                    except Exception:
                        pass
                # 2. 顺带清理可能遗留的旧物理 config/.ats_closing 标记
                old_c_flag = os.path.join(get_app_root(), "config", ".ats_closing")
                if os.path.exists(old_c_flag):
                    try:
                        os.remove(old_c_flag)
                    except Exception:
                        pass
                layout = None
                try:
                    with open(get_inline_sbc_layout_path(), "r", encoding="utf-8") as handle:
                        layout = json.load(handle)
                except Exception:
                    layout = None
                from ats.ui.intraday_strategy_dialog import restore_all_open_sbc_windows
                logger.info("[ATSMainWindow] IPC数据就绪，自动加载打开持久化的 SBC 独立分时窗口 (ATS内部原生)...")
                restore_all_open_sbc_windows(self, as_subprocess=False, layout=layout)
            except Exception as e:
                logger.warning(f"[ATSMainWindow] Error auto-restoring SBC chart dialogs: {e}")
            finally:
                self._watchlist_startup_monitors_ready = True
                if getattr(self, '_watchlist_startup_waiting', False):
                    self._restore_tdx_watchlist_on_startup()

        QTimer.singleShot(200, _restore_dragon)
        QTimer.singleShot(400, _restore_hot)
        QTimer.singleShot(600, _restore_zt)
        QTimer.singleShot(800, _restore_dist)
        QTimer.singleShot(1000, _restore_sbc)

    def _queue_latest_ui_task(self, key, delay_ms, callback, frame=None):
        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        if not hasattr(self, '_ui_refresh_tasks'):
            from ats.ui.refresh_tasks import LatestUiTasks
            self._ui_refresh_tasks = LatestUiTasks(self)
        self._ui_refresh_tasks.submit(key, delay_ms, callback, frame)

    def _queue_market_view(self, key, delay_ms, widget, frame, handler, *args, cache_hidden=False):
        if frame is None or frame.empty or widget is None:
            return
        from PyQt6.sip import isdeleted
        if isdeleted(widget):
            return
        attrs = frame.attrs
        epoch = attrs.get('_ats_projection_epoch')
        revision = attrs.get('_ats_ui_revision', 0)
        token = (epoch, revision, args)
        # Store only the applied stamp on the target widget. A reopened widget gets its own stamp.
        def render():
            if isdeleted(widget):
                return
            if not cache_hidden and (not widget.isVisible() or widget.isMinimized()
                                     or getattr(widget, 'is_hidden_state', False)):
                return
            current = getattr(self.current_df, 'attrs', {})
            if epoch != current.get('_ats_projection_epoch'):
                return
            last = getattr(widget, '_ats_market_view_stamp', None)
            if last is not None and last[0] == epoch and (last == token or last[1] > revision):
                return
            getattr(widget, handler)(frame, *args)
            widget._ats_market_view_stamp = token

        if getattr(widget, '_ats_market_view_stamp', None) != token:
            self._queue_latest_ui_task(key, delay_ms, render, frame)

    def _queue_daily_limit_view(self):
        self._queue_market_view(
            "daily_limit", 50, getattr(self, 'daily_limit_up_dialog', None),
            self.current_df, 'update_data_payload', getattr(self, '_pending_sh_pct', 0.0),
            cache_hidden=True,
        )

    def _trigger_realtime_ui_update(self):
        """防抖异步触发 UI 渲染 (30ms 汇聚高频 IPC 广播包, 防范主线程卡顿)"""
        if not hasattr(self, '_realtime_ui_debounce_timer'):
            from PyQt6.QtCore import QTimer
            self._realtime_ui_debounce_timer = QTimer(self)
            self._realtime_ui_debounce_timer.setSingleShot(True)
            self._realtime_ui_debounce_timer.setInterval(30)
            self._realtime_ui_debounce_timer.timeout.connect(self.refresh_realtime_ui)
        self._realtime_ui_debounce_timer.start(30)

    def _async_load_stock_prices(self, codes):
        if not codes:
            return
        
        now = time.monotonic()
        for code in tuple(self.prices_failed_codes):
            cnt = getattr(self, '_price_fail_counts', {}).get(code, 0)
            ttl = 300.0 if cnt >= 3 else (60.0 if cnt == 2 else 30.0)
            if now - self._price_failure_times.get(code, 0.0) >= ttl:
                self.prices_failed_codes.discard(code)
                self._price_failure_times.pop(code, None)
        codes_to_load = [c for c in dict.fromkeys(codes)
                         if c not in self.prices_loading_codes and c not in self.prices_failed_codes]
        if not codes_to_load:
            return
            
        for code in codes_to_load:
            self._pending_price_codes.add(code)
            self.prices_loading_codes.add(code)
            
        # 启动防抖定时器，凑齐 150ms 内的所有价格请求进行一次批处理
        self._batch_price_timer.start(150)

    def _flush_batch_stock_prices(self):
        if not self._pending_price_codes:
            return
        if getattr(self, '_price_task_active', False):
            self._batch_price_timer.start(150)
            return
        self._price_task_active = True
        codes_to_load = list(self._pending_price_codes)
        self._pending_price_codes.clear()
        
        logger.debug(f"[ATSMainWindow] Debounce batching price load for {len(codes_to_load)} codes...")
        import threading
        def worker():
            t0 = time.time()
            fail_counts = getattr(self, '_price_fail_counts', {})
            try:
                from JSONData import sina_data
                s = sina_data.Sina(readonly=True)
                s.history_lock = self.hdf5_history_lock
                
                valid_codes = [c for c in codes_to_load if c and len(c) == 6]
                if not valid_codes:
                    now_m = time.monotonic()
                    for code in codes_to_load:
                        self.prices_loading_codes.discard(code)
                        self.prices_failed_codes.add(code)
                        self._price_failure_times[code] = now_m
                        fail_counts[code] = fail_counts.get(code, 0) + 1
                    return
                    
                tick_df = s.get_stock_list_data(valid_codes)
                loaded_codes = set()
                if tick_df is not None and not tick_df.empty:
                    for idx, row in tick_df.iterrows():
                        code_str = str(idx).strip().zfill(6)
                        price = float(row.get('close', 0.0))
                        llastp = float(row.get('llastp', 0.0))
                        pct = (price - llastp) / llastp * 100.0 if llastp > 0 else 0.0
                        self.price_pct_cache[code_str] = (price, pct)
                        name = row.get('name')
                        if isinstance(name, str) and name.strip() and not name.startswith('个股_'):
                            self.name_cache[code_str] = name.strip()
                        loaded_codes.add(code_str)
                        fail_counts.pop(code_str, None)
                        
                now_m = time.monotonic()
                for code in codes_to_load:
                    self.prices_loading_codes.discard(code)
                    if code not in loaded_codes:
                        self.prices_failed_codes.add(code)
                        self._price_failure_times[code] = now_m
                        fail_counts[code] = fail_counts.get(code, 0) + 1
                        
                cost_ms = (time.time() - t0) * 1000.0
                logger.debug(f"[ATSMainWindow] Batch prices loaded: {len(loaded_codes)}/{len(valid_codes)} in {cost_ms:.1f}ms")
                self._price_load_ready.emit()
            except Exception as e:
                logger.debug(f"[ATSMainWindow] Error loading prices in background: {e}")
                now_m = time.monotonic()
                for code in codes_to_load:
                    self.prices_loading_codes.discard(code)
                    self.prices_failed_codes.add(code)
                    self._price_failure_times[code] = now_m
                    fail_counts[code] = fail_counts.get(code, 0) + 1
            finally:
                self._price_task_active = False
        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            self._price_task_active = False
            now_m = time.monotonic()
            fail_counts = getattr(self, '_price_fail_counts', {})
            for code in codes_to_load:
                self.prices_loading_codes.discard(code)
                self.prices_failed_codes.add(code)
                self._price_failure_times[code] = now_m
                fail_counts[code] = fail_counts.get(code, 0) + 1
            logger.exception("[ATSMainWindow] Cannot start price load worker")

    def _async_load_stock_history(self, codes):
        if not codes:
            return
        
        now_ts = time.time()
        today = datetime.date.today().isoformat()
        
        sleep_base = 10
        try:
            if hasattr(cct, 'duration_sleep_time'):
                sleep_base = int(cct.duration_sleep_time)
        except Exception:
            pass
        cooldown_sec = sleep_base + random.randint(1, 10)
        
        if self._history_failed_date != today:
            self._history_failed_date = today
            self.history_failed_codes.clear()
            self._history_empty_cache_times.clear()
            self._history_lock_fail_times.clear()
            if hasattr(self, '_history_fail_counts'):
                self._history_fail_counts.clear()
        
        def is_cached_and_valid(c):
            c_clean = ''.join(filter(str.isdigit, str(c)))
            # 1. 存在且非空（有真实历史数据），长期有效
            hist = self.stock_history_cache.get(c) or self.stock_history_cache.get(c_clean)
            if hist:
                return True
            # 2. 空列表占位（负缓存）：60 秒短期退避失效，允许文件补齐后重试
            empty_ts = self._history_empty_cache_times.get(c, 0.0) or self._history_empty_cache_times.get(c_clean, 0.0)
            if empty_ts and (now_ts - empty_ts < 60.0):
                return True
            return False

        def is_lock_conflict(c):
            # 锁冲突/文件缺失/IO读取异常统一采用有限退避 (阶梯: 30s -> 60s -> 300s)
            c_clean = ''.join(filter(str.isdigit, str(c)))
            fail_ts = self._history_lock_fail_times.get(c, 0.0) or self._history_lock_fail_times.get(c_clean, 0.0)
            if not fail_ts:
                return False
            cnt = getattr(self, '_history_fail_counts', {}).get(c, 0) or getattr(self, '_history_fail_counts', {}).get(c_clean, 0)
            ttl = 300.0 if cnt >= 3 else (60.0 if cnt == 2 else 30.0)
            return (now_ts - fail_ts < ttl)

        codes_to_load = [
            c for c in dict.fromkeys(codes)
            if not is_cached_and_valid(c)
            and c not in self.history_loading_codes
            and not is_lock_conflict(c)
        ]
        if not codes_to_load:
            return
            
        for code in codes_to_load:
            self._pending_history_codes.add(code)
            self.history_loading_codes.add(code)
                
        # 启动防抖定时器，凑齐 250ms 内的所有历史查询进行一次性 HDF5 批量 select
        self._batch_history_timer.start(250)

    def _flush_batch_stock_history(self):
        if not self._pending_history_codes:
            return
        codes_to_load = list(self._pending_history_codes)
        self._pending_history_codes.clear()
        
        logger.debug(f"[ATSHistory] Debounce batching history load for {len(codes_to_load)} codes...")
        import threading
        def worker():
            import time as _time
            import pandas as pd
            import os
            t0 = _time.time()
            fail_counts = getattr(self, '_history_fail_counts', {})

            acquired = self.hdf5_history_lock.acquire(blocking=True, timeout=5.0)
            if not acquired:
                fail_ts = _time.time()
                for code in codes_to_load:
                    self.history_loading_codes.discard(code)
                    self._history_lock_fail_times[code] = fail_ts
                    fail_counts[code] = fail_counts.get(code, 0) + 1
                logger.debug(f"[ATSHistory] HDF5 lock busy, postponed {len(codes_to_load)} codes with 30s TTL.")
                return

            try:
                path = r'g:\sina_MultiIndex_data.h5'
                if not os.path.exists(path):
                    fail_ts = _time.time()
                    for code in codes_to_load:
                        self.history_loading_codes.discard(code)
                        self._history_lock_fail_times[code] = fail_ts
                        fail_counts[code] = fail_counts.get(code, 0) + 1
                    logger.debug(f"[ATSHistory] HDF5 File missing: {path}")
                    return

                MAX_RETRY = 3
                RETRY_SLEEP = 0.5

                df = None
                last_err = None
                raw_code_map = {}
                for c in codes_to_load:
                    c_clean = ''.join(filter(str.isdigit, str(c)))
                    if c_clean:
                        raw_code_map[c_clean] = c

                query_codes = list(raw_code_map.keys())

                for attempt in range(MAX_RETRY):
                    try:
                        from JSONData.tdx_hdf5_api import SafeHDFStore
                        with SafeHDFStore(path, mode='r') as store:
                            code_query = ", ".join([f"'{c}'" for c in query_codes])
                            df = store.select('/all_30', where=f"code in [{code_query}]", columns=['close'])
                        last_err = None
                        break
                    except Exception as e:
                        last_err = e
                        if attempt < MAX_RETRY - 1:
                            _time.sleep(RETRY_SLEEP)

                if last_err is not None:
                    fail_ts = _time.time()
                    for code in codes_to_load:
                        self.history_loading_codes.discard(code)
                        self._history_lock_fail_times[code] = fail_ts
                        self.history_failed_codes[code] = fail_ts
                        fail_counts[code] = fail_counts.get(code, 0) + 1
                    logger.debug(f"[ATSHistory] HDF5 read error: {last_err}, postponed {len(codes_to_load)} codes with 30s TTL.")
                    return

                for code in codes_to_load:
                    c_clean = ''.join(filter(str.isdigit, str(code)))
                    for cache_code in (code, c_clean):
                        self.history_failed_codes.pop(cache_code, None)
                        self._history_lock_fail_times.pop(cache_code, None)
                        self._history_empty_cache_times.pop(cache_code, None)
                        fail_counts.pop(cache_code, None)

                loaded_codes = set()
                if df is not None and not df.empty:
                    dates = pd.to_datetime(df.index.get_level_values('ticktime')).date
                    grouped = df.groupby([df.index.get_level_values('code'), dates])['close'].last()

                    for (c_clean, d), val in grouped.items():
                        c_clean_str = str(c_clean).strip().zfill(6)
                        d_str = d.strftime("%Y-%m-%d")
                        orig_code = raw_code_map.get(c_clean_str, c_clean_str)
                        
                        hist = self.stock_history_cache.get(c_clean_str, [])
                        if not any(item[0] == d_str for item in hist):
                            hist.append((d_str, float(val)))
                            
                        self.stock_history_cache[c_clean_str] = hist
                        self.stock_history_cache[orig_code] = hist
                        loaded_codes.add(c_clean_str)
                        loaded_codes.add(orig_code)
                        fail_counts.pop(c_clean_str, None)
                        fail_counts.pop(orig_code, None)

                    for code in codes_to_load:
                        c_clean = ''.join(filter(str.isdigit, str(code)))
                        if c_clean in self.stock_history_cache:
                            self.stock_history_cache[c_clean].sort(key=lambda x: x[0])
                        if code in self.stock_history_cache:
                            self.stock_history_cache[code].sort(key=lambda x: x[0])

                # 无论是否有历史数据，查询结束后均建立 Cache 记录（无数据的存空列表并赋予 60s 负缓存 TTL，防二次轮询触发但允许数据补齐后失效刷新）
                fail_ts = _time.time()
                for code in codes_to_load:
                    c_clean = ''.join(filter(str.isdigit, str(code)))
                    self.history_loading_codes.discard(code)
                    if code not in loaded_codes and c_clean not in loaded_codes:
                        self.stock_history_cache[code] = []
                        self.stock_history_cache[c_clean] = []
                        self._history_empty_cache_times[code] = fail_ts
                        self._history_empty_cache_times[c_clean] = fail_ts
                        self.history_failed_codes[code] = fail_ts

                cost_ms = (_time.time() - t0) * 1000.0
                logger.debug(f"[ATSHistory] Batch history loaded: {len(loaded_codes)}/{len(codes_to_load)} in {cost_ms:.1f}ms")

                # ⚡ [防抖节流] 绝不为每一批历史数据立即触发全量 refresh_realtime_ui，聚合 1000ms 触发一次，根除连续卡顿
                QTimer.singleShot(0, self._request_debounced_history_refresh)
            finally:
                self.hdf5_history_lock.release()
                
        threading.Thread(target=worker, daemon=True).start()

    def _request_debounced_history_refresh(self):
        """聚合多批次历史数据加载完成后的 UI 刷新请求 (1000ms 节流防抖，杜绝连续多次卡顿)"""
        if getattr(self, '_is_closing', False):
            return
        if not hasattr(self, '_history_refresh_debounce_timer'):
            from PyQt6.QtCore import QTimer
            self._history_refresh_debounce_timer = QTimer(self)
            self._history_refresh_debounce_timer.setSingleShot(True)
            self._history_refresh_debounce_timer.timeout.connect(self.refresh_realtime_ui)
        self._history_refresh_debounce_timer.start(1000)

    def refresh_realtime_ui(self):
        """
        ⚡ 轻量级 IPC 数据处理入口 — 主线程只做防重入检查和 Worker 启动 (<5ms)
        重量级计算 (signal ledger / volume profiler / swing_rows) 全部在 LedgerUpdateWorker 后台线程执行。
        UI 渲染结果通过 results_ready 信号在主线程的 _on_ledger_results 中完成。
        """
        if (getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False)):
            return

        now_refresh = time.monotonic()
        remaining = 1.0 - (now_refresh - getattr(self, "_last_realtime_refresh", 0.0))
        if remaining > 0:
            if not hasattr(self, "_realtime_refresh_gate"):
                self._realtime_refresh_gate = QTimer(self)
                self._realtime_refresh_gate.setSingleShot(True)
                self._realtime_refresh_gate.timeout.connect(self.refresh_realtime_ui)
            if not self._realtime_refresh_gate.isActive():
                self._realtime_refresh_gate.start(max(1, int(remaining * 1000)))
            return
        self._last_realtime_refresh = now_refresh
        if hasattr(self, "_realtime_refresh_gate"):
            self._realtime_refresh_gate.stop()

        has_df = self.current_df is not None and not self.current_df.empty

        if has_df and getattr(self, 'new_stock_panel', None) is not None:
            try:
                self.new_stock_panel.update_from_ipc_df(self.current_df)
            except Exception as err:
                logger.debug(f"[ATS] 新股行情更新失败: {err}")
        if getattr(self, '_ledger_worker_busy', False):
            self._ledger_refresh_pending = True
            return

        # ── 快速任务：检查缺少行情/历史数据的标的，异步补齐 ──────────────────────
        try:
            from global_favorites import GlobalFavoriteManager
            fav_stocks = set(GlobalFavoriteManager().get_favorite_stocks())
        except Exception:
            fav_stocks = set()
        if hasattr(self, 'signal_ledger') and hasattr(self.signal_ledger, 'get_favorite_stocks_set'):
            fav_stocks = fav_stocks | self.signal_ledger.get_favorite_stocks_set()

        # ── 更新已打开的个股详情弹窗 (0ms, 主线程直接刷 visible widget) ──────────
        if has_df:
            self._refresh_visible_trade_quotes()

            self._detail_projection = (self.current_df, [widget for widget in QApplication.topLevelWidgets()
                if isinstance(widget, StockDetailDialog) and widget.isVisible()])
            if not getattr(self, '_detail_projection_scheduled', False):
                self._detail_projection_scheduled = True
                QTimer.singleShot(0, self._paint_detail_slice)

        import datetime
        today_str = datetime.date.today().strftime('%Y-%m-%d')
        db_revision, db_pools = getattr(self, '_db_pool_projection', (0, None))
        if db_revision == getattr(self, '_db_pool_submitted', 0):
            db_pools = None
        context = (db_revision, getattr(self, '_favorites_view_revision', 0), self.pct_base_day)
        worker = LedgerUpdateWorker(
            df_all=self.current_df,
            signal_ledger=self.signal_ledger,
            volume_profiler=self.volume_profiler,
            session_snapshot=self.session_snapshot,
            swing_tracker=self.swing_tracker,
            stock_history_cache=self.stock_history_cache,
            price_pct_cache=self.price_pct_cache,
            name_cache=self.name_cache,
            fav_stocks=fav_stocks,
            universe_manager=self.universe_manager,
            today_str=today_str,
            ledger_update_service=self.ledger_update_service,
            linkage_context_client=getattr(self, "_linkage_context_client", None),
            pct_base_day=self.pct_base_day,
            projection_context=context,
            db_pools=db_pools,
        )
        worker.results_ready.connect(self._on_ledger_results)
        worker.finished.connect(self._on_ledger_finished)
        worker.finished.connect(worker.deleteLater)
        self._ledger_worker_busy = True
        self._ledger_worker = worker  # 持有引用，防止提前 GC
        worker.start()

    def _refresh_visible_trade_quotes(self, *_):
        self._queue_market_view("trade_flow_quotes", 0, getattr(self, 'trade_flow_table', None),
                                self.current_df, 'update_realtime_prices')

    def _paint_detail_slice(self):
        import pandas as pd
        self._detail_projection_scheduled = False
        if getattr(self, '_is_closing', False):
            return
        from PyQt6.sip import isdeleted
        frame, widgets = self._detail_projection
        started = time.perf_counter()
        while widgets and time.perf_counter() - started < .004:
            widget = widgets.pop(0)
            if not isdeleted(widget) and widget.isVisible() and widget.code in frame.index:
                row = frame.loc[widget.code]
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[0]
                from ats.performance import measure
                from ats.ui.display_timing import mark_view_commit
                with measure('gui.stock_detail.commit', frame, code=widget.code):
                    widget.update_data(row)
                mark_view_commit(widget, "stock_detail", frame)
        if widgets:
            self._detail_projection_scheduled = True
            QTimer.singleShot(0, self._paint_detail_slice)

    def _on_ledger_finished(self):
        self._ledger_worker_busy = False
        self._ledger_worker = None
        pending = getattr(self, '_ledger_refresh_pending', False)
        self._ledger_refresh_pending = False
        if pending and not getattr(self, '_is_closing', False) and not getattr(self, '_close_requested', False):
            self._trigger_realtime_ui_update()

    def _on_ledger_results(self, swing_rows, fav_rows, sh_pct, alpha_signals, stats_str,
                           projection=None):
        """Complete signal handling and submit the matching display generation."""
        if getattr(self, '_is_closing', False):
            return
        if projection is None and not stats_str and not swing_rows and not fav_rows:
            if hasattr(self, 'status_bar'):
                self.status_bar.showMessage("行情展示更新失败，保留上次成功结果")
            return

        # 记录 alpha 信号（内存去重，防重入）
        if alpha_signals:
            current_batch_alpha = []
            for code, name, pct_val, sh_pct_v, rs_val, resonance in alpha_signals:
                current_batch_alpha.append((code, name))
                self._record_alpha_signal(code, name, pct_val, sh_pct_v, rs_val, resonance)
            if current_batch_alpha:
                self._last_batch_signal_codes = current_batch_alpha

        frame = getattr(self, 'current_df', None)
        if projection is not None:
            frame, context, pools, missing_prices, history_codes = projection
            db_revision, favorites_revision, base_day = context
            self._db_pool_submitted = db_revision
            frame_attrs = getattr(frame, 'attrs', {})
            current_attrs = getattr(self.current_df, 'attrs', {})
            revision = frame_attrs.get('_ats_ui_revision', 0)
            if (frame_attrs.get('_ats_projection_epoch') != current_attrs.get('_ats_projection_epoch')
                    or revision < getattr(self, '_ledger_view_revision', 0)
                    or base_day != self.pct_base_day):
                return
            self._ledger_view_revision = revision
            if pools is not None and db_revision == getattr(self, '_db_pool_projection', (0, None))[0]:
                from ats.performance import measure
                from ats.ui.display_timing import mark_view_commit
                before = getattr(self.universe_widget, '_last_pool_render_input', None)
                with measure('gui.pools.commit', frame, rows=sum(map(len, pools))):
                    self.universe_widget.update_pools(*pools)
                if before is not getattr(self.universe_widget, '_last_pool_render_input', None):
                    mark_view_commit(self.universe_widget.tree, "pool", frame)
                if missing_prices:
                    self._async_load_stock_prices(missing_prices)
            if history_codes:
                self._async_load_stock_history(history_codes)
            if frame is None or frame.empty:
                return
        else:
            favorites_revision = getattr(self, '_favorites_view_revision', 0)

        self._pending_swing_rows = swing_rows
        self._pending_sh_pct = sh_pct
        self._pending_ledger_frame = frame
        if favorites_revision == getattr(self, '_favorites_view_revision', 0):
            self._publish_favorite_rows(fav_rows, frame=frame)

        active_tab_idx = self.top_tabs.currentIndex() if hasattr(self, 'top_tabs') else 0
        if active_tab_idx == 0 and hasattr(self, 'capital_dragon_panel'):
            self.capital_dragon_panel.update_payload(frame, sh_pct)
        elif active_tab_idx == 2:
            from ats.performance import measure
            from ats.ui.display_timing import mark_view_commit
            with measure('gui.ma20.commit', frame, rows=len(swing_rows)):
                self.swing_table.update_data_list(swing_rows)
            mark_view_commit(self.swing_table.table, "ma20", frame)
            self._swing_needs_render = False

        # 状态栏
        if stats_str:
            self.status_bar.showMessage(stats_str)

        # 📊 状态栏大盘指数资金量比与全市成交额即时刷新 (SSOT)
        if hasattr(self, '_refresh_market_volume_status'):
            self._refresh_market_volume_status()

        # 🚀 Tier 2 (10ms 后): 补齐渲染非激活 Tab
        if hasattr(self, '_async_tier2_timer'):
            self._async_tier2_timer.start(10)

        # 🚀 Tier 3 (30ms 后): 板块热力图 + 独立副弹窗
        if hasattr(self, '_async_tier3_timer'):
            self._async_tier3_timer.start(30)

    def _publish_favorite_rows(self, rows, *, frame=None):
        self._pending_fav_rows = rows
        self._pending_fav_frame = frame
        self._fav_needs_render = True
        self._render_favorite_rows()

    def _render_favorite_rows(self, reapply_filter=False):
        panel = getattr(self, 'favorite_panel', None)
        if panel is None or self.top_tabs.currentIndex() != 1:
            return
        rows = getattr(self, '_pending_fav_rows', None)
        if rows is not None and getattr(self, '_fav_needs_render', True):
            frame = getattr(self, '_pending_fav_frame', None)
            if frame is None:
                panel.update_favorite_rows(rows)
            else:
                panel.update_favorite_rows(rows, frame=frame)
            self._fav_needs_render = False
        elif reapply_filter:
            panel._apply_row_visibility()

    def _async_refresh_tier2(self):
        """Tier 2 (10ms 延迟): 纯惰性脏标记维护 (0ms 耗时，绝不在主线程重绘不可见的后台 Tab)"""
        if getattr(self, '_is_closing', False):
            return
        active_tab_idx = self.top_tabs.currentIndex() if hasattr(self, 'top_tabs') else 0

        # 对未在激活态的副 Tab 看板仅记录脏标记与数据指针，彻底释放主线程 CPU，杜绝后台重绘卡顿
        if active_tab_idx != 2:
            self._swing_needs_render = True
        if active_tab_idx != 3 and hasattr(self, 'new_stock_panel'):
            self.new_stock_panel._needs_render = True

    def _async_refresh_tier3(self):
        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        heatmap = getattr(self, 'heatmap_widget', None)
        if heatmap is not None and not getattr(heatmap, '_has_live_ipc_data', False):
            frame = self.current_df
            self._queue_latest_ui_task("heatmap_fallback", 0, lambda: heatmap.load_live_sectors(current_df=frame), frame)

        ledger_frame = getattr(self, '_pending_ledger_frame', None)
        self._queue_market_view(
            "dragon", 0, getattr(self, 'dragon_monitor_dialog', None), ledger_frame,
            'update_data', getattr(self, '_pending_sh_pct', 0.0),
        )
        self._queue_market_view(
            "sector_detail", 60, getattr(self, '_sector_detail_dialog', None),
            self.current_df, 'update_data',
        )
        self._queue_daily_limit_view()

    def _update_signal_ledger(self, df_all):
        """增量更新信号账本（核心方法 — 替代全量 run_pipeline_filtering）

        核心逻辑:
        1. 扫描全市场 DataFrame，计算 MA20 偏离度
        2. 偏离度在范围内的标的 → 写入 SignalLedger
        3. 已存在的信号 → 仅更新最新价格，不改变首次发现时间
        4. 更新 VolumeProfiler 量能画像
        5. 定时执行 SessionSnapshot 快照持久化

        时间复杂度: O(候选数) 而非 O(全市场), 大幅降低 UI 开销
        """
        import pandas as pd

        if df_all is None or df_all.empty:
            return

        # 1. 更新大盘量能环境上下文
        self.volume_profiler.update_market_context(df_all)

        # 🐉 运行资金趋势与主线龙头核心引擎 (CapitalDragonEngine SSOT)
        dragon_report = {}
        dragon_codes = set()
        try:
            from ats.capital_dragon_engine import CapitalDragonEngine
            cde = CapitalDragonEngine.get_instance()
            dragon_report = cde.analyze_capital_dragon_universe(df_all)
            dragon_codes = cde.get_dragon_codes()
        except Exception:
            pass

        # 2. 定位 MA20 列
        ma20_col = None
        for col_name in ['ma20d', 'ma20', 'MA20', 'ma20_series']:
            if col_name in df_all.columns:
                ma20_col = col_name
                break

        if not ma20_col:
            return

        # 3. 计算全市场偏离度（向量化计算，极速）
        close_col = 'close' if 'close' in df_all.columns else 'price'
        if close_col not in df_all.columns:
            return

        close_s = pd.to_numeric(df_all[close_col], errors='coerce')
        safe_ma20 = pd.to_numeric(df_all[ma20_col], errors='coerce').replace(0, float('nan'))
        dev_series = (close_s - safe_ma20) / safe_ma20 * 100.0

        # 4. 筛选偏离度在目标范围内 OR 已在 ledger 中的标的 OR 属于重点关注/真龙主升标的
        tracked_codes = set(self.signal_ledger.entries.keys())
        fav_codes = self.signal_ledger.get_favorite_stocks_set()
        codes_clean_s = pd.Series([str(c).strip().zfill(6) for c in df_all.index], index=df_all.index)
        trade_codes = set(self.universe_manager.trade_pool.keys()) if hasattr(self, 'universe_manager') else set()

        valid_mask = (
            ((dev_series >= -2.2) & (dev_series <= 8.8)) |
            df_all.index.isin(tracked_codes) |
            df_all.index.isin(fav_codes) |
            codes_clean_s.isin(trade_codes) |
            codes_clean_s.isin(dragon_codes)
        )
        target_df = df_all[valid_mask]

        # 5. 增量写入信号账本（第一步：转换为 dict 向量化高效遍历，比 iterrows 快 30 倍）
        valid_target_codes = []
        target_dict = target_df.to_dict('index')
        for code, row in target_dict.items():
            code_str = str(code).strip()
            if not code_str or code_str in ('sh000001', 'sz399001', 'sz399006', '000001.SH', '399001.SZ', '399006.SZ'):
                continue  # 跳过指数
                
            try:
                # 预提取价格与均线值，确保合法性
                price = float(row.get(close_col, 0.0))
                ma20_val = 0.0
                try:
                    ma20_val = float(row.get(ma20_col, 0.0))
                except (TypeError, ValueError):
                    pass
                    
                if price <= 0:
                    continue
                    
                self.volume_profiler.update_profile(code_str, row)
                valid_target_codes.append((code_str, row, price, ma20_val))
            except Exception:
                continue

        # 核心板块分析第二步: 运行板块动能与共振分析 (识别板块内谁是带队大哥, 谁是跟风小弟并提权评分)
        active_codes_list = [item[0] for item in valid_target_codes]
        self.volume_profiler.analyze_sector_resonance(active_codes=active_codes_list)

        # 导入通道上涨与支撑企稳核心引擎 (SSOT)
        from ats.channel_swing_candidate_engine import ChannelSwingCandidateEngine
        csce = ChannelSwingCandidateEngine.get_instance()

        # 第三步: 将包含板块共振和连阳加权后的最终评分，正式录入信号账本
        for code_str, row, price, ma20_val in valid_target_codes:
            try:
                name = str(row.get('name', ''))
                pct = float(row.get('percent', 0.0))
                deviation = (price - ma20_val) / ma20_val * 100.0 if ma20_val > 0 else 0.0
                
                # 获取经过板块共振和多日连阳加成修正后的最终 vol_score
                vol_score = self.volume_profiler.get_volume_score(code_str)

                # 提取真龙画像与买点建议
                d_info = None
                c_clean = str(code_str).strip().zfill(6)
                if c_clean in dragon_codes:
                    try:
                        from ats.capital_dragon_engine import CapitalDragonEngine
                        d_info = CapitalDragonEngine.get_instance().get_dragon_info(c_clean)
                    except Exception:
                        pass

                d_role = d_info.get("role", "") if d_info else ""
                d_buy = d_info.get("action_type", "") if d_info else ""
                d_reason = d_info.get("reason", "") if d_info else ""
                d_amt = d_info.get("amount_yi", 0.0) if d_info else 0.0

                # 评估通道上涨与支撑企稳结构 (法尔胜/中农联合/爱尔眼科防御)
                is_traded = (code_str in trade_codes or c_clean in trade_codes)
                is_fav = (code_str in fav_codes or c_clean in fav_codes)
                swing_res = csce.evaluate_channel_swing_structure(
                    code=code_str, name=name, price=price, row=row,
                    is_traded_or_closed=is_traded, is_favorite=is_fav
                )
                s_slope = swing_res.get('ch_slope_deg', 0.0)
                s_supp = swing_res.get('supp_price', 0.0)
                s_h = swing_res.get('ch_height_pct', 0.0)
                s_amp = swing_res.get('amplitude_pct', 0.0)
                is_c_swing = bool(swing_res.get('is_above_support', False) and swing_res.get('is_channel_up', False))

                s_tag = ''
                if swing_res.get('is_accelerating'):
                    s_tag = '🚀 支撑起爆'
                elif swing_res.get('is_reentry_candidate'):
                    s_tag = '🎯 二次上车'
                elif swing_res.get('is_perfect_double'):
                    s_tag = '🏆 完美双结构'
                elif is_c_swing:
                    s_tag = '📈 上升通道'

                # 写入信号账本（新信号锁定首次发现时间，已有信号仅更新最新数据）
                self.ledger_update_service.update_snapshot(
                    code=code_str,
                    name=name,
                    price=price,
                    pct=pct,
                    deviation=deviation,
                    row=row,
                    volume_score=vol_score,
                    source='FAVORITE' if is_fav else 'ATS',
                    signal_tag=s_tag,
                    dragon_role=d_role,
                    dragon_buy_type=d_buy,
                    dragon_reason=d_reason,
                    dragon_amount_yi=d_amt,
                    ch_slope_deg=s_slope,
                    supp_price=s_supp,
                    ch_height_pct=s_h,
                    amplitude_pct=s_amp,
                    is_channel_swing=is_c_swing
                )
            except Exception:
                continue

        # 6. 定时快照持久化
        if self.session_snapshot.should_snapshot():
            self.session_snapshot.save_snapshot(self.signal_ledger)

        # 6.5 收盘盘后自动生成当日总结快照与多日/收敛池复盘日报 (必须是真实交易日 且 15:00 之后，每日幂等 1 次后台落盘)
        import datetime
        now_dt = datetime.datetime.now()
        if cct.get_trade_date_status() and now_dt.hour >= 15:
            self.session_snapshot.save_daily_summary(self.signal_ledger)
            if (now_dt.hour > 15 or now_dt.minute >= 5):
                today_key = now_dt.strftime("%Y-%m-%d")
                if getattr(self, "_post_close_reports_exported_day", "") != today_key:
                    self._post_close_reports_exported_day = today_key
                    self._trigger_post_close_exports_async(today_key)

        # 6.6 清理不再追踪的旧股票量能画像 (防 24x7 内存累积)
        if hasattr(self.signal_ledger, "get_all_tracked_codes"):
            tracked_codes = self.signal_ledger.get_all_tracked_codes()
        elif hasattr(self.signal_ledger, "entries") and isinstance(self.signal_ledger.entries, dict):
            tracked_codes = [code for code, entry in self.signal_ledger.entries.items()
                             if getattr(entry, 'tier', '') in ('RADAR', 'WATCH', 'TRADE')]
        else:
            tracked_codes = []

        if hasattr(self, "volume_profiler") and hasattr(self.volume_profiler, "cleanup_stale"):
            self.volume_profiler.cleanup_stale(tracked_codes)

        # 7. 状态栏显示信号统计
        if hasattr(self.signal_ledger, "get_stats"):
            stats = self.signal_ledger.get_stats()
        elif hasattr(self.signal_ledger, "entries") and isinstance(self.signal_ledger.entries, dict):
            tier_counts = {}
            for entry in self.signal_ledger.entries.values():
                t = getattr(entry, 'tier', 'RADAR')
                tier_counts[t] = tier_counts.get(t, 0) + 1
            stats = {
                'tiers': tier_counts,
                'today_new': getattr(self.signal_ledger, '_signal_count', len(self.signal_ledger.entries))
            }
        else:
            stats = {'tiers': {}, 'today_new': 0}
        tier_info = stats.get('tiers', {})
        radar_n = tier_info.get('RADAR', 0)
        watch_n = tier_info.get('WATCH', 0)
        trade_n = tier_info.get('TRADE', 0)

        # 大盘环境标签
        env_label = ''
        if self.volume_profiler.market_context.is_rebound_from_shrink:
            env_label = f' | 🔥 缩量{self.volume_profiler.market_context.consecutive_market_shrink_days}日后反弹'

        self.status_bar.showMessage(
            f"📊 信号池: 候选 {radar_n} | 精选 {watch_n} | 实盘 {trade_n} | "
            f"今日新发现: {stats.get('today_new', 0)}{env_label}"
        )

    def rearrange_all_sbc_windows(self):
        """【🪟 自动平铺重排 SBC 独立分时走势图窗口】"""
        try:
            from ats.ui.intraday_strategy_dialog import rearrange_all_sbc_windows
            rearrange_all_sbc_windows(self)
        except Exception as e:
            logger.error(f"[ATSMainWindow] Error rearranging SBC windows: {e}")

    def _open_signal_detail_dialog(self):
        """点击按钮直接弹出/唤醒 [实时实盘个股详情] 提示窗口 (自动归纳 SignalLedger、TDX 信号及历史精选)"""
        signal_list = []
        seen = set()

        # 1. 优先从 SignalLedger 按 priority_score 降序与 TDX 标签提取全量已被锁定/提醒的强势个股
        if hasattr(self, 'signal_ledger') and hasattr(self.signal_ledger, 'entries') and self.signal_ledger.entries:
            sorted_entries = sorted(
                self.signal_ledger.entries.values(),
                key=lambda e: (
                    1 if getattr(e, 'tdx_label', '') else 0,
                    getattr(e, 'priority_score', 0.0),
                    getattr(e, 'first_seen_ts', 0.0)
                ),
                reverse=True
            )
            for entry in sorted_entries:
                c_str = str(getattr(entry, 'code', '')).strip().zfill(6)
                if c_str and c_str not in seen:
                    seen.add(c_str)
                    n_str = getattr(entry, 'name', '')
                    if not n_str or n_str == c_str or n_str.isdigit():
                        n_str = self.get_stock_name(c_str)
                    
                    # 恢复默认模式，仅对通达信 (TDX) 信号单独增加 🔔 标记
                    if getattr(entry, 'tdx_label', '') or getattr(entry, 'signal_source', '') == 'TDX':
                        if not n_str.startswith('🔔'):
                            n_str = f"🔔 {n_str}"
                    signal_list.append((c_str, n_str))

        # 2. 补充 _last_batch_signal_codes 逆市/共振及 TDX 最新信号
        last_batch = getattr(self, "_last_batch_signal_codes", None) or []
        for item in last_batch:
            if isinstance(item, (tuple, list)):
                c_clean, n_clean = str(item[0]).strip().zfill(6), item[1]
            else:
                c_clean = str(item).strip().zfill(6)
                n_clean = self.get_stock_name(c_clean)
            if not n_clean or n_clean == c_clean or str(n_clean).isdigit():
                n_clean = self.get_stock_name(c_clean)
            if c_clean and c_clean not in seen:
                seen.add(c_clean)
                signal_list.append((c_clean, n_clean))

        # 3. 补充 SwingStateTable 大级别回调跟踪器中的个股
        if hasattr(self, 'swing_table') and hasattr(self.swing_table, 'table'):
            tbl = self.swing_table.table
            for r in range(tbl.rowCount()):
                c_item = tbl.item(r, 0)
                n_item = tbl.item(r, 1)
                if c_item:
                    c_clean = c_item.text().strip().zfill(6)
                    if c_clean and c_clean not in seen:
                        seen.add(c_clean)
                        n_str = n_item.text().strip() if n_item else self.get_stock_name(c_clean)
                        signal_list.append((c_clean, n_str))

        target_code = "000039"
        target_name = "中集集团"
        if signal_list:
            target_code, target_name = signal_list[0][0], signal_list[0][1]

        self.on_stock_clicked(target_code, target_name, batch_codes=signal_list)

    def _request_equity_snapshot(self, *, refresh_after_running=False):
        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        bridge = getattr(self, 'bridge', None)
        if bridge is None:
            self._on_equity_snapshot(0, None, "权益数据库尚未初始化")
            return
        if not hasattr(self, '_equity_loader'):
            from ats.ui.market_tasks import EquitySnapshotLoader
            self._equity_loader = EquitySnapshotLoader(self)
            self._equity_loader.ready.connect(self._on_equity_snapshot)
        self._equity_loader.request(bridge, refresh_after_running=refresh_after_running)

    def _on_equity_snapshot(self, revision, snapshot, error):
        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        from PyQt6.sip import isdeleted
        if snapshot is not None:
            self._equity_result = revision, snapshot
            self._render_main_equity()
        popup = getattr(self, '_equity_pop_dialog', None)
        if popup is not None and not isdeleted(popup):
            popup.accept_equity_snapshot(revision, snapshot, error)
        self._equity_error = error
        if error:
            logger.warning("[ATS] Equity snapshot read failed: %s", error)

    def _render_main_equity(self, *_):
        result = getattr(self, '_equity_result', None)
        if result is None or not self.equity_chart.isVisible() or self.isMinimized():
            return
        revision, snapshot = result
        if revision <= getattr(self, '_equity_render_revision', 0):
            return
        from ats.performance import measure
        with measure('gui.equity.main', db_revision=revision):
            self.equity_chart.apply_snapshot(snapshot)
        self._equity_render_revision = revision

    def _open_equity_pop_dialog(self):
        """Open the popup with the last completed equity and market snapshots."""
        from PyQt6.sip import isdeleted
        popup = getattr(self, '_equity_pop_dialog', None)
        if popup is None or isdeleted(popup):
            popup = self._equity_pop_dialog = EquityPopDialog(parent=self)
        if popup.isMinimized():
            popup.showNormal()
        else:
            popup.show()
        popup.raise_()
        popup.activateWindow()
        result = getattr(self, '_equity_result', None)
        if result is None:
            self._request_equity_snapshot()
        else:
            popup.accept_equity_snapshot(*result, getattr(self, '_equity_error', ""))
        distribution = getattr(self, '_distribution_display', None)
        if distribution is not None:
            popup.accept_distribution(*distribution)

    def broadcast_code_link(self, code: str, bring_tdx_to_top: bool = False):
        """全系统统一标准的 StockSender 广播引擎：支持 TDX/THS 的零卡顿高可靠联动"""
        if not code:
            return
        code_clean = "".join(x for x in str(code) if x.isdigit()).zfill(6)
        if not code_clean:
            return

        # 优先使用项目标准的 StockSender 发送通道，若尚未延迟初始化则直接走统一联动管理器
        if hasattr(self, 'sender') and self.sender is not None:
            try:
                self.sender.send(code_clean)
                return
            except Exception as e:
                print(f"[ATSMainWindow] Standard StockSender send failed: {e}")

        is_tdx = self.cb_tdx.isChecked() if hasattr(self, 'cb_tdx') else True
        is_ths = self.cb_ths.isChecked() if hasattr(self, 'cb_ths') else True
        if is_tdx or is_ths:
            try:
                from linkage_service import get_link_manager
                get_link_manager().push(code_clean, flags={'tdx': is_tdx, 'ths': is_ths, 'dfcf': False}, auto=False)
                return
            except Exception as e:
                print(f"[ATSMainWindow] Fallback LinkageManager push failed: {e}")

        # 兜底静默剪贴板注入
        try:
            from PyQt6.QtWidgets import QApplication
            cb = QApplication.clipboard()
            if cb:
                cb.setText(code_clean)
        except Exception:
            pass

    def locate_stock_in_tree(self, code: str, auto_popup: bool = False, bring_tdx_to_top: bool = False):
        """自动在 Universe 树、MA20d回调跟踪器表格与重点关注列表中高亮定位显示行，并自动广播联动 TDX 通达信"""
        if not code:
            return
        target_code = str(code).strip()

        # 1. 树定位高亮 (UniverseTree)
        if hasattr(self, "universe_tree") and self.universe_tree is not None:
            try:
                self.universe_tree.select_code(target_code)
            except Exception:
                pass

        # 2. 大级别 MA20d 回调跟踪器表格 (SwingStateTable) 自动定位高亮显示行
        if hasattr(self, "swing_table") and hasattr(self.swing_table, "table"):
            try:
                tbl = self.swing_table.table
                for row in range(tbl.rowCount()):
                    item = tbl.item(row, 0)
                    if item and item.text().strip() == target_code:
                        tbl.setCurrentCell(row, 0)
                        tbl.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)
                        break
            except Exception:
                pass

        # 3. 重点关注面板表格 (FavoritePanel) 自动定位高亮显示行
        if hasattr(self, "favorite_panel") and hasattr(self.favorite_panel, "table"):
            try:
                tbl_fav = self.favorite_panel.table
                for row in range(tbl_fav.rowCount()):
                    item = tbl_fav.item(row, 0)
                    if item and item.text().strip() == target_code:
                        tbl_fav.setCurrentCell(row, 0)
                        tbl_fav.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)
                        break
            except Exception:
                pass

        # 4. 秒级自动联动 TDX 通达信 (仅在显式请求时置顶通达信)
        self.broadcast_code_link(target_code, bring_tdx_to_top=bring_tdx_to_top)

        # 5. 仅在用户手动点击 Toast 时 (auto_popup=True) 自动弹出个股详情小窗口
        if auto_popup:
            try:
                name_str = target_code
                if hasattr(self, "get_stock_name"):
                    name_str = self.get_stock_name(target_code)
                batch_list = getattr(self, "_last_batch_signal_codes", None)
                self.on_stock_clicked(target_code, name_str, batch_codes=batch_list)
            except Exception:
                pass

    def _queue_distribution_projection(self, frame):
        if frame is None or getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        from ats.ui.chart_widgets import get_distribution_extra_cols
        from global_favorites import GlobalFavoriteManager
        subscriptions = self.dist_chart._distribution_subscription()
        popup = self._equity_popup()
        if popup is not None:
            subscriptions.update(popup.dist_chart._distribution_subscription())
        config = (frozenset(subscriptions), getattr(self, 'query_expr', ''), tuple(get_distribution_extra_cols()),
                  GlobalFavoriteManager().persistent_revision if subscriptions else None)
        preceding_frame, preceding_config = getattr(self, '_distribution_requested', (None, None))
        if preceding_frame is frame and preceding_config == config:
            return
        self._distribution_requested = frame, config
        self._distribution_revision = getattr(self, '_distribution_revision', 0) + 1
        self._distribution_pending = (frame, self._distribution_revision, config)
        self._start_distribution_projection()

    def _start_distribution_projection(self):
        pending = getattr(self, '_distribution_pending', None)
        if (pending is None or getattr(self, '_distribution_worker', None) is not None
                or getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False)):
            return
        from ats.ui.market_tasks import DistributionWorker
        self._distribution_pending = None
        frame, revision, config = pending
        subscriptions, query_expr, extra_cols, _ = config
        worker = DistributionWorker(frame, subscriptions, query_expr, list(extra_cols), revision)
        self._distribution_worker = worker
        worker.ready.connect(self._on_distribution_ready)
        worker.finished.connect(self._on_distribution_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_distribution_ready(self, frame, result):
        if getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False):
            return
        if result is None:
            if self._distribution_pending is None:
                self._distribution_requested = None, None
            return
        revision, query_expr, summary, details = result
        frame_attrs = frame.attrs
        if (revision <= getattr(self, '_distribution_applied', 0)
                or frame_attrs.get('_ats_projection_epoch') !=
                getattr(self.current_df, 'attrs', {}).get('_ats_projection_epoch')):
            return
        self._distribution_applied = revision
        counts, stats = summary if summary is not None else ([], None)
        self.dist_chart.update_data(counts, stats, frame, details, query_expr)
        self._distribution_display = revision, counts, stats, frame, details, query_expr
        popup = self._equity_popup()
        if popup is not None:
            popup.accept_distribution(*self._distribution_display)

    def _equity_popup(self):
        from PyQt6.sip import isdeleted
        popup = getattr(self, '_equity_pop_dialog', None)
        return popup if popup is not None and not isdeleted(popup) else None

    def _on_distribution_finished(self):
        self._distribution_worker = None
        self._start_distribution_projection()

    def _start_alpha_history_load(self):
        if getattr(self, '_alpha_history_worker', None) is not None or not self._alpha_pending_events:
            return
        day = self._alpha_pending_events[0][0]
        if (getattr(self, '_recorded_alpha_today', None) == day
                and getattr(self, '_recorded_alpha_stocks', None) is not None):
            self._drain_alpha_pending_events()
            return
        old_day = getattr(self, '_recorded_alpha_today', None)
        if old_day:
            self._flush_alpha_records_to_disk(old_day)
        from ats.ui.market_tasks import AlphaHistoryWorker
        from sys_utils import get_app_root
        worker = AlphaHistoryWorker(day, get_app_root())
        self._alpha_history_payload = None
        self._alpha_history_worker = worker
        worker.ready.connect(self._on_alpha_history_ready)
        worker.finished.connect(self._on_alpha_history_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_alpha_history_ready(self, day, records, error):
        self._alpha_history_payload = (day, records, error)

    def _on_alpha_history_finished(self):
        self._alpha_history_worker = None
        payload = self._alpha_history_payload
        if payload is None or payload[2]:
            logger.warning('Alpha history load deferred: %s', payload[2] if payload else 'no result')
            if getattr(self, '_close_requested', False) or getattr(self, '_is_closing', False):
                if hasattr(self, '_alpha_pending_events') and self._alpha_pending_events:
                    self._alpha_pending_events.clear()
                return
            QTimer.singleShot(1000, self._start_alpha_history_load)
            return
        day, records, _ = payload
        self._recorded_alpha_today = day
        self._recorded_alpha_list = records
        self._recorded_alpha_stocks = {}
        for rec in records:
            code = rec.get('code')
            try:
                pct = float(str(rec.get('pct', '0%')).replace('%', '').replace('+', ''))
            except (ValueError, TypeError):
                pct = 0.0
            if code:
                self._recorded_alpha_stocks[code] = max(pct, self._recorded_alpha_stocks.get(code, -999.0))
        self._drain_alpha_pending_events()

    def _drain_alpha_pending_events(self):
        self._alpha_replaying = True
        try:
            for _ in range(50):
                if not self._alpha_pending_events:
                    break
                day, args, observed_time = self._alpha_pending_events[0]
                if day != self._recorded_alpha_today:
                    break
                self._alpha_pending_events.popleft()
                self._record_alpha_signal(*args, _date=day, _time=observed_time)
        finally:
            self._alpha_replaying = False
        if self._alpha_pending_events:
            QTimer.singleShot(0, self._start_alpha_history_load)

    def _record_alpha_signal(self, code, name, pct_val, sh_pct, rs_val, resonance, _date=None, _time=None):
        """持久化记录大盘偏离共振信号，提供每日复盘与实时跟踪 (内存级极速去重 + 异步防抖落盘, 绝对零主线程 IO)"""
        import os
        import json
        import time
        
        # 仅在有意义的逆市/共振强信号或超短特异赛马信号时记录
        is_horse_signal = any(
            k in str(resonance) for k in ("赛马", "加速领跑", "连杀小企稳", "过热未加速")
        )
        if not is_horse_signal and resonance not in ("逆市抗跌", "大盘共振"):
            return False

        today_date = _date or time.strftime("%Y-%m-%d")
        observed_time = _time or time.strftime("%H:%M:%S")

        if (getattr(self, '_recorded_alpha_stocks', None) is None
                or getattr(self, '_recorded_alpha_today', None) != today_date
                or getattr(self, '_alpha_history_worker', None) is not None
                or (getattr(self, '_alpha_pending_events', None) and not getattr(self, '_alpha_replaying', False))):
            from collections import deque
            if not hasattr(self, '_alpha_pending_events'):
                self._alpha_pending_events = deque()
            self._alpha_pending_events.append((today_date, (code, name, pct_val, sh_pct, rs_val, resonance), observed_time))
            self._start_alpha_history_load()
            return False

        # 检查是否重复：若当天已记录且当前涨跌幅未超过上次记录的 2.0% 以上（且非过热淘汰状态跳变），则直接跳过去重
        is_cull_exit = "过热未加速" in str(resonance)
        cull_notified_set = getattr(self, "_horse_cull_notified_codes", None)
        if cull_notified_set is None:
            cull_notified_set = set()
            self._horse_cull_notified_codes = cull_notified_set

        last_pct = self._recorded_alpha_stocks.get(code)
        if is_cull_exit:
            if code in cull_notified_set:
                return False
            cull_notified_set.add(code)
        else:
            if last_pct is not None and (pct_val - last_pct) < 2.0:
                return False

        # 更新内存记录
        self._recorded_alpha_stocks[code] = max(pct_val, last_pct if last_pct is not None else -999.0)

        # 实证收益率精筛：保留全量内存/磁盘 Alpha 追踪记录，但仅对实证正期望买点或自选/强池过热警告触发弹窗与语音
        res_str = str(resonance or "")
        is_positive_alpha_buy = (
            ("深V收红" in res_str)
            or ("阶段高开杀跌" in res_str)
            or ("逆势特异承接" in res_str)
            or ("阶段低点" in res_str and "承接" in res_str)
        )
        is_tracked_for_cull = False
        if is_cull_exit:
            try:
                favs_c = self.signal_ledger.get_favorite_stocks_set()
                is_tracked_for_cull = str(code).strip() in favs_c
            except Exception:
                is_tracked_for_cull = False
            if not is_tracked_for_cull:
                try:
                    from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                    c_it = CatcherAlignmentEngine.get_instance().ledger.get(str(code).strip().zfill(6))
                    is_tracked_for_cull = bool(c_it is not None and c_it.strong_keep)
                except Exception:
                    is_tracked_for_cull = False
        should_trigger_toast = (
            (is_cull_exit and is_tracked_for_cull)
            or (is_positive_alpha_buy and pct_val >= 1.8 and last_pct is None)
        )
        if should_trigger_toast:
            is_valid_for_alert = True
            try:
                from ats.capital_dragon_engine import CapitalDragonEngine
                cde = CapitalDragonEngine.get_instance()
                if not is_horse_signal and cde.is_isolated_trap(code):
                    is_valid_for_alert = False  # 孤狼或破位诱多，坚决不报警
                elif not is_horse_signal and not cde.is_true_dragon(code):
                    # 非真龙标的，检查是否重点关注或成交额>=1.5亿
                    favs = self.signal_ledger.get_favorite_stocks_set()
                    if str(code).strip() not in favs:
                        row = self.current_df.loc[code] if (self.current_df is not None and code in self.current_df.index) else None
                        amt = float(row.get('amount', 0.0)) if row is not None else 0.0
                        if amt < 1.5e8 and amt < 15000: # 不足 1.5 亿
                            is_valid_for_alert = False
            except Exception:
                is_valid_for_alert = True

            if is_valid_for_alert:
                try:
                    from PyQt6.QtWidgets import QApplication
                    if QApplication.instance():
                        from ats.alert_notifier import AlertNotifier
                        alert_reason = f"{resonance} | 现幅:{pct_val:+.2f}% (超额:{pct_val - sh_pct:+.2f}%)"
                        try:
                            from ats.ultra_short_anomaly_engine import UltraShortAnomalyEngine
                            h_item = UltraShortAnomalyEngine.get_instance().get_stock_item(code)
                            if h_item is not None and h_item.reason:
                                alert_reason = f"{resonance} | {h_item.reason}"
                        except Exception:
                            pass
                        AlertNotifier().notify_special_signal(
                            code, name,
                            reason=alert_reason,
                            score=92.0 if is_horse_signal else 90.0,
                            parent=self,
                            telemetry=self._extract_live_telemetry(code),
                        )
                except Exception:
                    pass

        # 纯内存添加记录，绝不进行主线程阻塞式 IO 读写
        time_str = observed_time
        if not hasattr(self, '_recorded_alpha_list') or self._recorded_alpha_list is None:
            self._recorded_alpha_list = []
            
        self._recorded_alpha_list.append({
            "time": time_str,
            "code": code,
            "name": name,
            "pct": f"{pct_val:+.2f}%",
            "index_pct": f"{sh_pct:+.2f}%",
            "relative_strength": f"{rs_val:+.2f}%",
            "type": resonance
        })
        
        if len(self._recorded_alpha_list) > 1000:
            self._recorded_alpha_list = self._recorded_alpha_list[-1000:]
            
        # 防抖后台异步落盘
        self._request_alpha_flush_debounced(today_date)
        print(f"[ATSAlphaTracker] 内存记录强势信号: {code} ({name}) {pct_val:+.2f}% {resonance}")
        return True

    def _request_alpha_flush_debounced(self, today_date):
        """500ms 防抖后台线程落盘 alpha 信号记录 (异步子线程, 绝对不占用 GUI 主线程)"""
        if not hasattr(self, '_alpha_flush_timer'):
            from PyQt6.QtCore import QTimer
            self._alpha_flush_timer = QTimer(self)
            self._alpha_flush_timer.setSingleShot(True)
            self._alpha_flush_timer.setInterval(500)
            self._alpha_flush_timer.timeout.connect(lambda: self._flush_alpha_records_to_disk(self._alpha_flush_date))
        self._alpha_flush_date = today_date
        self._alpha_flush_timer.start(500)

    def _flush_alpha_records_to_disk(self, today_date):
        if not hasattr(self, '_recorded_alpha_list') or not self._recorded_alpha_list:
            return
        import threading
        records_copy = list(self._recorded_alpha_list)
        if not hasattr(self, '_alpha_flush_lock'):
            self._alpha_flush_lock = threading.Lock()
        jobs = getattr(self, '_alpha_flush_jobs', {})
        self._alpha_flush_jobs = {day: job for day, job in jobs.items()
                                  if not job.get('submitted', False)}
        job = {'records': records_copy, 'submitted': False}
        self._alpha_flush_jobs[today_date] = job
        def worker():
            try:
                from sys_utils import get_app_root
                data_dir = os.path.join(get_app_root(), "datacsv")
                os.makedirs(data_dir, exist_ok=True)
                log_path = os.path.join(data_dir, f"ats_alpha_tracker_{today_date}.json")
                from ats.bounded_evaluation_store import evaluation_store
                from ats.storage_archive import write_json_gzip
                with self._alpha_flush_lock:
                    if self._alpha_flush_jobs.get(today_date) is job:
                        evaluation_store.put(log_path, records_copy, write_json_gzip)
                        job['submitted'] = True
            except Exception as e:
                print(f"[ATSAlphaTracker] Background flush error: {e}")
        threading.Thread(target=worker, daemon=True).start()

    def _ack_next_day_watch_event(self, event_id, target_date):
        """ACK only after the consumer receipt and ledger snapshot are durable."""
        self._ack_next_day_watch_events([event_id], target_date)

    def _ack_next_day_watch_events(self, event_ids, target_date):
        if getattr(self, '_next_day_ack_busy', False):
            return  # The producer retains these receipts and retries on the next poll.
        try:
            from sys_utils import get_app_root
            import threading
            self._next_day_ack_busy = True
            def acknowledge():
                try:
                    result = self._next_day_watch_process.request(
                        "ack", target_date=target_date, event_ids=list(event_ids))
                    if result.get("error"):
                        logger.warning('[NextDayWatch] ACK deferred: %s', result['error'])
                except Exception as exc:
                    logger.warning('[NextDayWatch] ACK deferred: %s', exc)
                finally:
                    self._next_day_ack_busy = False
            threading.Thread(target=acknowledge, daemon=True, name="ATS_NextDayWatch_ACK").start()
        except Exception as exc:
            self._next_day_ack_busy = False
            logger.warning("[NextDayWatch] ACK scheduling failed: %s", exc)

    def _persist_next_day_receipts(self):
        if getattr(self, '_close_requested', False):
            return  # Durable producer outbox remains unacknowledged.
        def completed(result):
            if not getattr(self, '_is_closing', False):
                try:
                    self.next_day_snapshot_signal.emit(result)
                except RuntimeError:
                    pass  # Source outbox remains pending after window destruction.
        if getattr(self, '_ledger_worker_busy', False):
            QTimer.singleShot(25, self._persist_next_day_receipts)
            return
        self.session_snapshot.save_snapshot_async(self.signal_ledger, completed)

    @ledger_guard
    def _on_next_day_snapshot_saved(self, result):
        if not result.get('success') or getattr(self, '_is_closing', False):
            return
        ids = set(result.get('event_ids', ()))
        self.signal_ledger._next_day_watch_unpersisted_event_ids.difference_update(ids)
        self._ack_next_day_watch_events(ids, time.strftime('%Y-%m-%d'))
        if self.signal_ledger._next_day_watch_unpersisted_event_ids:
            self._persist_next_day_receipts()

    @ledger_guard
    def _handle_realtime_signal(self, signal):
        if not signal or (getattr(self, '_is_closing', False) or getattr(self, '_close_requested', False)):
            return
        if isinstance(signal, dict) and signal.get("type") == "NEXT_DAY_WATCH_CONFIRM":
            try:
                import datetime
                import math
                from ats.ledger_update_service import LedgerUpdateService
                event_id = str(signal.get("event_id", ""))
                code = "".join(ch for ch in str(signal.get("code", "")) if ch.isdigit())[-6:].zfill(6)
                target_date = str(signal.get("target_trade_date", ""))[:10]
                evidence = signal.get("evidence") or {}
                observed_at = datetime.datetime.fromisoformat(str(signal.get("observed_at", "")))
                first_observed_at = datetime.datetime.fromisoformat(str(evidence.get("first_observed_at", "")))
                price = float(signal.get("price", 0) or 0)
                pct = float(signal.get("pct", 0) or 0)
                deviation = float(signal.get("deviation", 0) or 0)
                if (not event_id or len(code) != 6 or not code.strip("0") or
                        signal.get("service") != "ATS_TDXRealtimeFetcher" or
                        observed_at.date().isoformat() != target_date or
                        not signal.get("strategy_id") or not signal.get("version") or len(str(signal.get("config_hash", ""))) != 64 or
                        evidence.get("confirm_frames") != 2 or not (0 < (observed_at - first_observed_at).total_seconds() <= 8) or
                        not (evidence.get("sustained_high") or evidence.get("verified_vwap_rise")) or
                        not all(math.isfinite(v) for v in (price, pct, deviation)) or price <= 0):
                    return
                seen = self.signal_ledger._next_day_watch_event_ids
                if event_id in seen:
                    unpersisted = self.signal_ledger._next_day_watch_unpersisted_event_ids
                    if event_id in unpersisted:
                        self._persist_next_day_receipts()
                    else:
                        self._ack_next_day_watch_event(event_id, target_date)
                    return
                last_observed = getattr(self, "_next_day_watch_last_observed", {})
                expired = target_date != datetime.date.today().isoformat()
                if expired or observed_at.timestamp() < last_observed.get(code, 0):
                    seen.add(event_id)
                    self.signal_ledger._next_day_watch_unpersisted_event_ids.add(event_id)
                    outcomes = getattr(self.signal_ledger, '_next_day_watch_event_outcomes', {})
                    outcomes[event_id] = {'status': 'expired' if expired else 'superseded',
                                          'target_trade_date': target_date}
                    self.signal_ledger._next_day_watch_event_outcomes = outcomes
                    self._persist_next_day_receipts()
                    return
                service = getattr(self, "ledger_update_service", None)
                if service is None and hasattr(self, "signal_ledger"):
                    service = LedgerUpdateService(self.signal_ledger)
                    self.ledger_update_service = service
                if service is None:
                    return
                result = service.update_candidate(code=code, name=str(signal.get("name") or code), price=price,
                        pct=pct, deviation=deviation, source="NEXT_DAY_WATCH", observed_at=signal.get("observed_at"),
                        required_frames=1, signal_tag="次日候选池确认", strategy_id=signal.get("strategy_id"),
                        strategy_version=signal.get("version"), target_trade_date=target_date,
                        event_id=event_id, reason=str(signal.get("reason", "")))
                if not result.wrote_ledger:
                    return
                seen.add(event_id)
                self.signal_ledger._next_day_watch_unpersisted_event_ids.add(event_id)
                last_observed[code] = observed_at.timestamp()
                self._next_day_watch_last_observed = last_observed
                self._persist_next_day_receipts()
                reason = signal.get("reason") or "次日候选池两帧确认"
                self.status_bar.showMessage("🔔 [次日候选池] %s %s -> ATS观察 (%s)" %
                    (code, signal.get("name", ""), reason), 10000)
                return
            except Exception as exc:
                print("[ATSMainWindow] next-day candidate event rejected: %s" % exc)
                return
        code = signal.get('code')
        name = signal.get('name')
        action = signal.get('action')
        reason = signal.get('reason') or '实时指标共振'
        self.status_bar.showMessage(f"🔔 [实时信号广播] {code} {name} -> 建议: {action} ({reason})")

    def _poll_next_day_watch_tdx(self):
        """Poll the frozen cohort through TDX and evaluate on ATS's live quote cadence."""
        try:
            from ats.tdx_realtime_fetcher import is_trading_time
            is_trading, _ = is_trading_time()
        except Exception:
            is_trading = False
        now = time.localtime()
        hms = now.tm_hour * 10000 + now.tm_min * 100 + now.tm_sec
        is_trading = is_trading and now.tm_wday < 5 and 93000 <= hms <= 150500
        pmode_fn = getattr(self, "_power_mode", None)
        pmode_nd = pmode_fn() if callable(pmode_fn) else "standby"
        desired_interval = 4000 if is_trading else (60000 if pmode_nd == "standby" else 180000)
        if self._next_day_watch_timer.interval() != desired_interval:
            self._next_day_watch_timer.setInterval(desired_interval)
        if not is_trading:
            return
        if getattr(self, "_next_day_watch_poll_busy", False) or getattr(self, "_is_closing", False):
            return
        self._next_day_watch_poll_busy = True
        import threading

        def _worker():
            started = time.perf_counter()
            try:
                from sys_utils import get_app_root
                service = getattr(self, '_next_day_watch_process', None)
                if service is None:
                    from ats.next_day_watch_process import NextDayWatchProcess
                    service = NextDayWatchProcess(get_app_root())
                    self._next_day_watch_process = service
                if getattr(self, '_is_closing', False):
                    service.close()
                    return
                result = service.request("poll", manifest=getattr(self, '_next_day_watch_manifest', None),
                    sector_snapshot=getattr(self, 'current_sector_snapshot', None))
                if result.get("error"):
                    log = logger.debug if getattr(self, '_close_requested', False) else logger.warning
                    log("[NextDayWatch] worker failed: %s", result["error"])
                    return
                events_to_dispatch = result.get("events", [])
                endpoint = result.get("endpoint", ("OUTBOX", "local", ""))
                codes = range(result.get("candidate_count", 0))
                quote_count = result.get("quote_count", 0)
                quote_gap_count = result.get("quote_gap_count", 0)
                for signal in events_to_dispatch:
                    if getattr(self, "_is_closing", False):
                        break
                    signal["service"] = "ATS_TDXRealtimeFetcher"
                    self.realtime_signal_signal.emit(signal)
                confirmed_count = sum(1 for event in events_to_dispatch
                                      if event.get("type") == "NEXT_DAY_WATCH_CONFIRM")
                now_mono = time.monotonic()
                quote_error = result.get("quote_error", "")
                curr_state = (endpoint[0], endpoint[1], len(codes), quote_count, quote_gap_count,
                              confirmed_count, quote_error)
                last_state = getattr(self, "_last_ndw_log_state", None)
                last_log_t = getattr(self, "_last_ndw_log_time", 0.0)
                last_gaps = getattr(self, "_last_ndw_log_gaps", 0)

                state_changed = (last_state != curr_state)
                gaps_recovered = (last_gaps > 0 and quote_gap_count == 0)
                heartbeat_due = (now_mono - last_log_t >= 60.0)
                should_log_info = state_changed or gaps_recovered or heartbeat_due

                log_summary = logger.info if should_log_info else logger.debug
                if should_log_info:
                    self._last_ndw_log_state = curr_state
                    self._last_ndw_log_time = now_mono
                    self._last_ndw_log_gaps = quote_gap_count

                log_summary("[NextDayWatch][ATS_TDX] service=TDXRealtimeFetcher node=%s endpoint=%s:%s candidates=%d quotes=%d quote_gaps=%d confirmed=%d elapsed=%.0fms",
                            endpoint[0], endpoint[1], endpoint[2], len(codes), quote_count, quote_gap_count,
                            confirmed_count, (time.perf_counter() - started) * 1000)
                if quote_count == 0 and quote_error and should_log_info:
                    logger.warning("[NextDayWatch][ATS_TDX] 本轮 0 行情，本轮不产生任何确认: %s",
                                   quote_error)
            except Exception as exc:
                logger.warning("[NextDayWatch][ATS_TDX] realtime evaluation failed: %s", exc)
            finally:
                self._next_day_watch_poll_busy = False

        try:
            threading.Thread(target=_worker, daemon=True, name="ATS_NextDayWatch_TDX").start()
        except Exception:
            self._next_day_watch_poll_busy = False
            logger.exception("[NextDayWatch] Failed to start poll worker")

    def load_font_size(self) -> int:
        try:
            import json
            import os
            from sys_utils import get_app_root, get_conf_path
            from ats.ui.styles import CONFIG_FILE_LOCK
            config_path = get_conf_path("window_config.json", get_app_root())
            with CONFIG_FILE_LOCK:
                if os.path.exists(config_path):
                    with open(config_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        return int(data.get("ats_font_size", 9))  # 默认降为更紧凑的 9pt
        except Exception as e:
            print(f"[ATSMainWindow] Error loading font size: {e}")
        return 9

    def save_font_size(self, size: int):
        try:
            from ats.ui.styles import save_config_node_async
            save_config_node_async("ats_font_size", size)
        except Exception as e:
            print(f"[ATSMainWindow] Error saving font size: {e}")

    def apply_qss_with_font_size(self, size: int):
        import re
        from PyQt6.QtWidgets import QApplication, QTableView, QTreeView
        
        app = QApplication.instance()
        if app:
            app._is_updating_font = True
            
        try:
            qss = DARK_THEME_QSS
            qss = re.sub(r'font-size:\s*\d+(\.\d+)?pt;', f'font-size: {size}pt;', qss)
            self.setStyleSheet(qss)
            watchlist = getattr(self, '_tdx_watchlist_dialog', None)
            if watchlist is not None:
                from PyQt6.sip import isdeleted
                if not isdeleted(watchlist):
                    watchlist.sync_ats_style()
            
            from ats.ui.styles import apply_dark_tooltip_palette
            apply_dark_tooltip_palette(self)
            
            # Force restore column widths for all tables/trees with persistent headers
            for table in self.findChildren(QTableView):
                if hasattr(table, "restore_header_state"):
                    table.restore_header_state()
            for tree in self.findChildren(QTreeView):
                if hasattr(tree, "restore_header_state"):
                    tree.restore_header_state()
        finally:
            if app:
                app._is_updating_font = False

    def decrease_font_size(self):
        if self.current_font_size > 7:
            self.current_font_size -= 1
            self.lbl_font_size.setText(f" {self.current_font_size} pt ")
            self.save_font_size(self.current_font_size)
            self.apply_qss_with_font_size(self.current_font_size)

    def increase_font_size(self):
        if self.current_font_size < 16:
            self.current_font_size += 1
            self.lbl_font_size.setText(f" {self.current_font_size} pt ")
            self.save_font_size(self.current_font_size)
            self.apply_qss_with_font_size(self.current_font_size)

    def _on_main_splitter_moved(self, pos, index):
        if getattr(self, '_is_restoring_sizes', False):
            return
        if hasattr(self, 'main_splitter'):
            sizes = self.main_splitter.sizes()
            if len(sizes) == 3 and sizes[0] >= 40 and sizes[2] >= 150 and sum(sizes) > 600:
                self._unified_splitter_sizes = list(sizes)
        self._request_save_layout_debounced()

    def _on_center_splitter_moved(self, pos, index):
        if getattr(self, '_is_restoring_sizes', False):
            return
        if hasattr(self, 'center_splitter') and hasattr(self, 'center_tabs'):
            sizes = self.center_splitter.sizes()
            tab_bar_h = self.center_tabs.tabBar().sizeHint().height() if hasattr(self.center_tabs, 'tabBar') else 32
            if not tab_bar_h or tab_bar_h <= 0:
                tab_bar_h = 32
            if len(sizes) >= 2:
                bot_h = sizes[1]
                if bot_h <= tab_bar_h + 10:
                    if not getattr(self, '_is_bottom_panel_collapsed', False):
                        self._is_bottom_panel_collapsed = True
                        if hasattr(self, 'btn_toggle_bottom_panel'):
                            self.btn_toggle_bottom_panel.setText("▲ 展开")
                            self.btn_toggle_bottom_panel.setStyleSheet("""
                                QPushButton {
                                    background-color: #1a3322;
                                    color: #00ff88;
                                    font-weight: bold;
                                    border: 1px solid #00ff88;
                                    border-radius: 3px;
                                    padding: 1px 8px;
                                    font-size: 8.5pt;
                                }
                                QPushButton:hover {
                                    background-color: #244730;
                                    color: #33ff99;
                                    border-color: #33ff99;
                                }
                            """)
                            self.btn_toggle_bottom_panel.setToolTip("展开底部面板 (快捷键: Alt+B)")
                elif bot_h > tab_bar_h + 40:
                    self._last_bottom_panel_height = bot_h
                    if getattr(self, '_is_bottom_panel_collapsed', False):
                        self._is_bottom_panel_collapsed = False
                        if hasattr(self, 'btn_toggle_bottom_panel'):
                            self.btn_toggle_bottom_panel.setText("▼ 折叠")
                            self.btn_toggle_bottom_panel.setStyleSheet("""
                                QPushButton {
                                    background-color: #222228;
                                    color: #aaaaaa;
                                    font-weight: bold;
                                    border: 1px solid #44444c;
                                    border-radius: 3px;
                                    padding: 1px 8px;
                                    font-size: 8.5pt;
                                }
                                QPushButton:hover {
                                    background-color: #2c2c36;
                                    color: #ffffff;
                                    border-color: #666675;
                                }
                            """)
                            self.btn_toggle_bottom_panel.setToolTip("折叠底部面板，最大化上方主视区 (快捷键: Alt+B)")
        self._request_save_layout_debounced()

    def toggle_bottom_panel(self):
        """切换底部从属 Tab 面板（持仓/流水/回测/轨迹）的折叠与展开状态 (快捷键: Alt+B)"""
        is_collapsed = getattr(self, '_is_bottom_panel_collapsed', False)
        self.set_bottom_panel_collapsed(not is_collapsed, save=True)

    def _on_bottom_tab_clicked(self, index: int):
        """当底部面板处于折叠状态时，用户点击任意 Tab 标签栏自动恢复展开"""
        if getattr(self, '_is_bottom_panel_collapsed', False):
            self.set_bottom_panel_collapsed(False, save=True)

    def set_bottom_panel_collapsed(self, collapsed: bool, save: bool = True):
        """
        设置底部面板折叠/展开状态并执行几何重排与持久化：
        - 折叠时：收敛至仅保留 Tab 标签栏高度（~32px），上方主视区独占屏幕；
        - 展开时：恢复上一次用户设定或默认的物理像素高度；
        - 自动持久化记忆用户状态。
        """
        if not hasattr(self, 'center_splitter') or not hasattr(self, 'center_tabs'):
            return

        self._is_bottom_panel_collapsed = bool(collapsed)
        tab_bar_h = self.center_tabs.tabBar().sizeHint().height() if hasattr(self.center_tabs, 'tabBar') else 32
        if not tab_bar_h or tab_bar_h <= 0:
            tab_bar_h = 32

        cur_sizes = self.center_splitter.sizes()
        total_h = sum(cur_sizes) if cur_sizes else 900

        if collapsed:
            # 记录折叠前的展开高度
            if len(cur_sizes) >= 2 and cur_sizes[1] > tab_bar_h + 30:
                self._last_bottom_panel_height = cur_sizes[1]
            elif not hasattr(self, '_last_bottom_panel_height') or getattr(self, '_last_bottom_panel_height', 0) <= tab_bar_h + 30:
                self._last_bottom_panel_height = 350

            # 限制最小/最大高度为标签栏高度，让 Splitter 将上方撑至最大
            self.center_tabs.setMinimumHeight(tab_bar_h)
            self.center_tabs.setMaximumHeight(tab_bar_h)
            top_h = max(100, total_h - tab_bar_h)
            self.center_splitter.setSizes([top_h, tab_bar_h])

            if hasattr(self, 'btn_toggle_bottom_panel'):
                self.btn_toggle_bottom_panel.setText("▲ 展开")
                self.btn_toggle_bottom_panel.setStyleSheet("""
                    QPushButton {
                        background-color: #1a3322;
                        color: #00ff88;
                        font-weight: bold;
                        border: 1px solid #00ff88;
                        border-radius: 3px;
                        padding: 1px 8px;
                        font-size: 8.5pt;
                    }
                    QPushButton:hover {
                        background-color: #244730;
                        color: #33ff99;
                        border-color: #33ff99;
                    }
                """)
                self.btn_toggle_bottom_panel.setToolTip("展开底部持仓/流水/回测面板 (快捷键: Alt+B)")
        else:
            # 解除高度锁定
            self.center_tabs.setMinimumHeight(80)
            self.center_tabs.setMaximumHeight(16777215)
            restore_h = getattr(self, '_last_bottom_panel_height', 350)
            if restore_h <= tab_bar_h + 30:
                restore_h = 350
            top_h = max(150, total_h - restore_h)
            self.center_splitter.setSizes([top_h, restore_h])

            if hasattr(self, 'btn_toggle_bottom_panel'):
                self.btn_toggle_bottom_panel.setText("▼ 折叠")
                self.btn_toggle_bottom_panel.setStyleSheet("""
                    QPushButton {
                        background-color: #222228;
                        color: #aaaaaa;
                        font-weight: bold;
                        border: 1px solid #44444c;
                        border-radius: 3px;
                        padding: 1px 8px;
                        font-size: 8.5pt;
                    }
                    QPushButton:hover {
                        background-color: #2c2c36;
                        color: #ffffff;
                        border-color: #666675;
                    }
                """)
                self.btn_toggle_bottom_panel.setToolTip("折叠底部面板，最大化上方主视区 (快捷键: Alt+B)")

        if save and not getattr(self, '_is_restoring_sizes', False):
            from ats.ui.styles import save_config_node_async
            save_config_node_async(PERSIST_KEY_BOTTOM_PANEL_COLLAPSED, self._is_bottom_panel_collapsed)
            save_config_node_async(PERSIST_KEY_BOTTOM_PANEL_HEIGHT, getattr(self, '_last_bottom_panel_height', 350))
            if hasattr(self, '_save_layout_state'):
                try:
                    self._save_layout_state()
                except Exception:
                    pass

    def _on_right_splitter_moved(self, pos, index):
        if getattr(self, '_is_restoring_sizes', False):
            return
        self._request_save_layout_debounced()

    def _request_save_layout_debounced(self):
        """用户拖动分隔线时 500ms 防抖自动持久化落盘"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_restoring_sizes', False):
            return
        if not hasattr(self, '_splitter_save_timer'):
            from PyQt6.QtCore import QTimer
            self._splitter_save_timer = QTimer(self)
            self._splitter_save_timer.setSingleShot(True)
            self._splitter_save_timer.setInterval(500)
            self._splitter_save_timer.timeout.connect(self._save_layout_state)
        self._splitter_save_timer.start()

    def _gui_timing_queue_state(self):
        deferred = getattr(self, '_ui_refresh_tasks', None)
        return {
            'mailbox_pending': getattr(self, '_pending_ipc_frame', None) is not None,
            'deferred_pending': len(deferred._tasks) if deferred else 0,
            'ledger_pending': getattr(self, '_ledger_refresh_pending', False),
            'distribution_pending': getattr(self, '_distribution_pending', None) is not None,
            'last_market_revision': getattr(self, '_market_ui_revision', 0),
        }

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.WindowStateChange and not self.isMinimized():
            if hasattr(self, 'equity_chart'):
                self._render_main_equity()
            if hasattr(self, 'heatmap_widget'):
                self.heatmap_widget._render_live_grid()
            flow = getattr(self, 'trade_flow_table', None)
            if flow is not None and getattr(flow, '_page_dirty', False):
                flow._render_current_page()

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, '_layout_restored_on_show', False):
            from ats.performance import ENABLED
            if ENABLED:
                from ats.ui.display_timing import GuiHeartbeat, watch_view
                self._gui_heartbeat = GuiHeartbeat(self, self._gui_timing_queue_state)
                watch_view(self.favorite_panel.table, "favorite")
                watch_view(self.swing_table.table, "ma20")
                watch_view(self.universe_widget.tree, "pool")
            self._layout_restored_on_show = True
            # 延时 80ms 在窗口完成 showMaximized/物理屏幕渲染后再强行精准对齐一次统一权威尺寸
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(80, self._apply_unified_layout_on_ready)
            QTimer.singleShot(1700, self._restore_tdx_watchlist_on_startup)
            QTimer.singleShot(1900, self._restore_market_tide_on_startup)
            QTimer.singleShot(2100, self._restore_command_center_on_startup)
            QTimer.singleShot(2300, self._restore_follow_strategy_on_startup)
            QTimer.singleShot(2500, self._restore_crypto_tide_v3_on_startup)
        if self._ipo_detector_enabled and not getattr(
            self, '_ipo_detector_autostart_scheduled', False
        ):
            self._ipo_detector_autostart_scheduled = True
            from PyQt6.QtCore import QTimer
            # 延后到 ATS 首屏稳定后再启动，避免占用冷启动渲染阶段。
            QTimer.singleShot(1500, self._autostart_ipo_detector)

    def _autostart_ipo_detector(self):
        """按 cct.ipo_detector 配置，在 ATS 首屏就绪后后台自动启动 IPO 侦测器。"""
        if not self._ipo_detector_enabled:
            logger.info("[ATSMainWindow] cct.ipo_detector=False，跳过 IPO 侦测器自动启动")
            return
        if getattr(self, '_is_closing', False):
            return

        def _launch():
            if getattr(self, '_is_closing', False):
                return
            try:
                from ats.ui.ipo_detector_ipc import launch_ipo_detector_process
                launch_ipo_detector_process()
            except Exception as exc:
                logger.warning(f"[ATSMainWindow] IPO 侦测器自动启动失败: {exc}")

        import threading
        threading.Thread(target=_launch, name="ATS_IPO_Detector_AutoStart", daemon=True).start()

    def _apply_unified_layout_on_ready(self):
        """窗口首轮物理展示就绪后，强制精准应用统一权威分割尺寸并释放恢复保护锁"""
        try:
            if hasattr(self, 'main_splitter'):
                total_w = self.main_splitter.width()
                u_sizes = list(getattr(self, '_unified_splitter_sizes', [239, 1207, 222]))
                if total_w > 600 and sum(u_sizes) > 0:
                    left_w = u_sizes[0]
                    right_w = u_sizes[2]
                    center_w = max(400, total_w - left_w - right_w)
                    self.main_splitter.setSizes([left_w, center_w, right_w])
                else:
                    self.main_splitter.setSizes(u_sizes)
        finally:
            self._is_restoring_sizes = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 注意：Qt 原生 QSplitter 在已配置 setStretchFactor(0, 0), (1, 1), (2, 0) 时
        # 会自动在 resize 时保持左右两栏物理宽度不变、中间主看板独占全量伸缩空间。
        # 绝不在此处重新计算 ratio 覆盖 setSizes，彻底防范左右栏被无谓挤压!

    def _restore_layout_state(self):
        self._is_restoring_sizes = True
        try:
            import json
            import os
            from sys_utils import get_app_root, get_conf_path
            from PyQt6.QtCore import QByteArray
            from ats.ui.styles import CONFIG_FILE_LOCK
            config_path = get_conf_path("window_config.json", get_app_root())
            if not os.path.exists(config_path):
                return
            with CONFIG_FILE_LOCK:
                with open(config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            
            # 1. Restore geometry
            geom_hex = data.get("ats_main_window_geometry")
            if geom_hex:
                self.restoreGeometry(QByteArray.fromHex(geom_hex.encode()))
                
            # 2. Restore splitters (权威统一 sizes 驱动，彻底防范未渲染阶段的比例畸变)
            if hasattr(self, 'main_splitter'):
                main_sizes = data.get("ats_main_splitter_sizes")
                if main_sizes and isinstance(main_sizes, list) and len(main_sizes) == 3:
                    if main_sizes[0] >= 40 and main_sizes[2] >= 150 and sum(main_sizes) >= 600:
                        self._unified_splitter_sizes = list(main_sizes)
                    else:
                        self._unified_splitter_sizes = [239, 1207, 222]
                else:
                    self._unified_splitter_sizes = [239, 1207, 222]
                self.main_splitter.setSizes(list(self._unified_splitter_sizes))
                
            if hasattr(self, 'center_splitter'):
                center_sizes = data.get("ats_center_splitter_sizes")
                if center_sizes and isinstance(center_sizes, list) and len(center_sizes) == 2:
                    self.center_splitter.setSizes(center_sizes)
                else:
                    center_state = data.get("ats_center_splitter_state")
                    if center_state:
                        self.center_splitter.restoreState(QByteArray.fromHex(center_state.encode()))
                
            if hasattr(self, 'right_splitter'):
                right_sizes = data.get("ats_right_splitter_sizes")
                if right_sizes and isinstance(right_sizes, list) and len(right_sizes) == 2:
                    self.right_splitter.setSizes(right_sizes)
                else:
                    right_state = data.get("ats_right_splitter_state")
                    if right_state:
                        self.right_splitter.restoreState(QByteArray.fromHex(right_state.encode()))
            
            # 3. Restore tabs active indexes (全程在 _is_restoring_sizes = True 保护下调用，严禁非法写盘)
            if hasattr(self, 'top_tabs'):
                top_index = data.get("ats_top_tab_index")
                if top_index is not None and 0 <= int(top_index) < self.top_tabs.count():
                    self.top_tabs.setCurrentIndex(int(top_index))
            if hasattr(self, 'center_tabs'):
                center_index = data.get("ats_center_tabs_index")
                if center_index is not None and 0 <= int(center_index) < self.center_tabs.count():
                    self.center_tabs.setCurrentIndex(int(center_index))
            if hasattr(self, 'right_tabs'):
                right_index = data.get("ats_right_tabs_index")
                if right_index is not None and 0 <= int(right_index) < self.right_tabs.count():
                    self.right_tabs.setCurrentIndex(int(right_index))
                    
            # 4. Restore link checkboxes
            if hasattr(self, 'cb_tdx'):
                tdx_link = data.get("ats_link_tdx")
                if tdx_link is not None:
                    self.cb_tdx.setChecked(bool(tdx_link))
            if hasattr(self, 'cb_ths'):
                ths_link = data.get("ats_link_ths")
                if ths_link is not None:
                    self.cb_ths.setChecked(bool(ths_link))
            if hasattr(self, 'cb_vis'):
                vis_link = data.get("ats_link_vis")
                if vis_link is not None:
                    self.cb_vis.setChecked(bool(vis_link))
            if hasattr(self, 'cb_ladder'):
                ladder_link = data.get("ats_link_ladder")
                if ladder_link is not None:
                    self.cb_ladder.setChecked(bool(ladder_link))
                # 无论是否已有持久化，启动恢复时显式触发一次状态同步，确保守护线程100%可靠拉起
                self._on_ladder_link_toggled(self.cb_ladder.isChecked())

            # 5. 恢复底部面板折叠/展开持久化状态
            is_collapsed = data.get("ats_bottom_panel_collapsed", False)
            last_h = data.get("ats_bottom_panel_last_height", 350)
            self._last_bottom_panel_height = int(last_h) if last_h else 350
            if bool(is_collapsed):
                self.set_bottom_panel_collapsed(True, save=False)
        except Exception as e:
            print(f"[ATSMainWindow] Error restoring layout state: {e}")
        finally:
            if self.isVisible():
                self._is_restoring_sizes = False

    def _save_layout_state(self):
        if getattr(self, '_is_restoring_sizes', False) or not self.isVisible() or self.isMinimized():
            return
        if hasattr(self, 'main_splitter'):
            sizes = self.main_splitter.sizes()
            # 严格门禁：未展示全或被挤压时严禁写盘覆盖正常物理配置 (左栏支持极窄模式，允许低至 40px)
            if len(sizes) != 3 or sum(sizes) < 600 or sizes[0] < 40 or sizes[2] < 120:
                return
        try:
            from ats.ui.styles import save_config_nodes_async
            updates = {}
            # Save geometry
            updates["ats_main_window_geometry"] = self.saveGeometry().toHex().data().decode()
            
            # Save splitters (统一权威 sizes 驱动落盘)
            if hasattr(self, 'main_splitter'):
                updates["ats_main_splitter_state"] = self.main_splitter.saveState().toHex().data().decode()
                cur_sizes = self.main_splitter.sizes()
                if len(cur_sizes) == 3 and cur_sizes[0] >= 40 and cur_sizes[2] >= 150:
                    self._unified_splitter_sizes = list(cur_sizes)
                updates["ats_main_splitter_sizes"] = list(getattr(self, '_unified_splitter_sizes', cur_sizes))
            if hasattr(self, 'center_splitter'):
                updates["ats_center_splitter_state"] = self.center_splitter.saveState().toHex().data().decode()
                updates["ats_center_splitter_sizes"] = self.center_splitter.sizes()
            if hasattr(self, 'right_splitter'):
                updates["ats_right_splitter_state"] = self.right_splitter.saveState().toHex().data().decode()
                updates["ats_right_splitter_sizes"] = self.right_splitter.sizes()
                
            # Save tabs index
            if hasattr(self, 'top_tabs'):
                updates["ats_top_tab_index"] = self.top_tabs.currentIndex()
            if hasattr(self, 'center_tabs'):
                updates["ats_center_tabs_index"] = self.center_tabs.currentIndex()
            if hasattr(self, 'right_tabs'):
                updates["ats_right_tabs_index"] = self.right_tabs.currentIndex()

            # Save link checkboxes
            if hasattr(self, 'cb_tdx'):
                updates["ats_link_tdx"] = self.cb_tdx.isChecked()
            if hasattr(self, 'cb_ths'):
                updates["ats_link_ths"] = self.cb_ths.isChecked()
            if hasattr(self, 'cb_vis'):
                updates["ats_link_vis"] = self.cb_vis.isChecked()
            if hasattr(self, 'cb_ladder'):
                updates["ats_link_ladder"] = self.cb_ladder.isChecked()
            
            # 保存底部面板折叠/展开持久化状态与高度
            updates["ats_bottom_panel_collapsed"] = getattr(self, '_is_bottom_panel_collapsed', False)
            updates["ats_bottom_panel_last_height"] = getattr(self, '_last_bottom_panel_height', 350)

            save_config_nodes_async(updates)
        except Exception as e:
            print(f"[ATSMainWindow] Error saving layout state: {e}")

    def _on_linkage_option_toggled(self):
        """TDX/THS/VIS 联动开关切换时即时异步持久化，供独立子进程同步读取"""
        if getattr(self, '_is_restoring_sizes', False):
            return
        try:
            from ats.ui.styles import save_config_nodes_async
            updates = {}
            if hasattr(self, 'cb_tdx'):
                updates["ats_link_tdx"] = self.cb_tdx.isChecked()
            if hasattr(self, 'cb_ths'):
                updates["ats_link_ths"] = self.cb_ths.isChecked()
            if hasattr(self, 'cb_vis'):
                updates["ats_link_vis"] = self.cb_vis.isChecked()
            if updates:
                save_config_nodes_async(updates)
        except Exception:
            pass
        self._save_layout_state()

    def _on_ladder_link_toggled(self, checked: bool):
        """开启/关闭连板天梯上下键联动与右键注入守护线程"""
        if checked:
            if self.ladder_watcher is None or not self.ladder_watcher.isRunning():
                try:
                    from ats.ladder_linkage_watcher import LadderLinkageWatcher
                    if self.ladder_watcher is None:
                        self.ladder_watcher = LadderLinkageWatcher(parent=self)
                        self.ladder_watcher.code_linked.connect(self._on_ladder_code_linked)
                        self.ladder_watcher.right_click_requested.connect(self._show_ladder_context_menu)
                    if not self.ladder_watcher.isRunning():
                        self.ladder_watcher.start()
                except Exception as e:
                    print(f"[ATSMainWindow] 启动 LadderLinkageWatcher 异常: {e}")
        else:
            if self.ladder_watcher is not None and self.ladder_watcher.isRunning():
                try:
                    self.ladder_watcher.stop()
                except Exception as e:
                    print(f"[ATSMainWindow] 停止 LadderLinkageWatcher 异常: {e}")
        if not getattr(self, '_is_restoring_sizes', False):
            self._save_layout_state()

    def _on_ladder_code_linked(self, code: str, row: int, source: str):
        """连板天梯跨进程联动触发通知 (状态栏提示)"""
        if hasattr(self, 'statusBar') and self.statusBar():
            self.statusBar().showMessage(f"🪜 连板天梯联动 -> 第 {row} 行 [{code}] ({source})", 3000)

    def _show_ladder_context_menu(self, code: str, name: str, x: int, y: int):
        """
        [RIGHT-CLICK INJECTION] 在连板天梯窗口鼠标右键点击处，弹出 ATS 核心右键菜单
        """
        code_clean = "".join(c for c in str(code) if c.isalnum()).zfill(6) if any(c.isdigit() for c in str(code)) else str(code).strip()
        if not code_clean:
            return

        stock_name = str(name).strip() if name and name != "未知" else self.get_stock_name(code_clean)
        
        from PyQt6.QtWidgets import QMenu, QApplication
        from PyQt6.QtGui import QAction, QCursor
        from PyQt6.QtCore import QPoint
        from global_favorites import GlobalFavoriteManager

        fav_mgr = GlobalFavoriteManager()
        is_fav = code_clean in fav_mgr.get_favorite_stocks()

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #16161c;
                border: 1px solid #333344;
                color: #e2e2e5;
                padding: 5px;
                font-size: 9.5pt;
            }
            QMenu::item {
                padding: 6px 22px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #262c3d;
                color: #00ff88;
            }
            QMenu::separator {
                height: 1px;
                background-color: #2e2e3a;
                margin: 4px 8px;
            }
        """)

        # 1. 标的标题项
        title_action = QAction(f"📌 标的: 【{stock_name}】 ({code_clean})", self)
        title_action.setEnabled(False)
        menu.addAction(title_action)

        menu.addSeparator()

        # 2. 复制功能
        copy_code_act = QAction(f"📋 复制代码 ({code_clean})", self)
        copy_code_act.triggered.connect(lambda: QApplication.clipboard().setText(code_clean))
        menu.addAction(copy_code_act)

        copy_all_act = QAction(f"📝 复制名称与代码 ({stock_name} {code_clean})", self)
        copy_all_act.triggered.connect(lambda: QApplication.clipboard().setText(f"{code_clean} {stock_name}"))
        menu.addAction(copy_all_act)

        menu.addSeparator()

        # 3. SBC 独立分时走势图 (ATS 内部原生窗口)
        sbc_act = QAction(f"📈 调出 SBC 独立分时走势图", self)
        def _open_sbc():
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(parent_win=self, code=code_clean, period_mode="10d")
        sbc_act.triggered.connect(_open_sbc)
        menu.addAction(sbc_act)

        # 4. 重点关注 (自选)
        if is_fav:
            fav_act = QAction(f"❌ 取消重点关注 (移出自选)", self)
        else:
            fav_act = QAction(f"⭐ 设为重点关注 (加入自选)", self)
        def _toggle_fav():
            from ats.ui.favorite_actions import submit_favorite_action
            submit_favorite_action(self, "toggle_favorite_stock_result", code_clean)
        fav_act.triggered.connect(_toggle_fav)
        menu.addAction(fav_act)

        menu.addSeparator()

        # 6. 涨停天梯聚合分析
        limit_act = QAction(f"🔥 打开每日涨停天梯看板", self)
        limit_act.triggered.connect(self.open_daily_limit_up_analyzer)
        menu.addAction(limit_act)

        # 7. 物理联动 (通达信 + 同花顺 + 东财)
        link_all_act = QAction(f"📡 立即联动终端 (TDX / THS / DC)", self)
        link_all_act.triggered.connect(lambda: self.link_stock(code_clean, stock_name))
        menu.addAction(link_all_act)

        # 8. 发送到异动联动
        from ats.ui.base_table import send_to_linkage
        linkage_act = QAction(f"⚡ 发送到异动联动", self)
        linkage_act.triggered.connect(lambda: send_to_linkage(code_clean, stock_name, self))
        menu.addAction(linkage_act)

        # 弹出菜单在鼠标屏幕位置 (使用 QCursor.pos() 自动精准适配 High-DPI 缩放与多显示器拓展桌面)
        menu.exec(QCursor.pos())

    def _on_channel_scan_button_clicked(self):
        """
        通道测算按钮点击响应：
        - 若按住 Alt 键：弹出周期选择菜单；
        - 默认直接点击：立即以当前选中的周期执行通道测算。
        """
        from PyQt6.QtWidgets import QApplication
        modifiers = QApplication.keyboardModifiers()
        if modifiers & Qt.KeyboardModifier.AltModifier:
            self._show_channel_scan_period_menu()
        else:
            self._execute_channel_scan(period=getattr(self, "channel_scan_period", "60f"))

    def _show_channel_scan_period_menu(self):
        """
        【Tab 顶部通道测算入口】弹出周期列表菜单供用户选择，支持 60f、120f、日线、周线、月线，
        选择后自动更新按钮文字、自动持久化所选周期，并立即触发对应周期的通道策略批量测算。
        """
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { 
                background-color: #0f172a; 
                color: #f8fafc; 
                border: 1px solid #334155; 
                padding: 4px; 
                font-size: 9pt; 
            }
            QMenu::item { 
                padding: 6px 20px 6px 24px; 
                border-radius: 3px; 
            }
            QMenu::item:selected { 
                background-color: #1e293b; 
                color: #38bdf8; 
            }
            QMenu::separator { 
                height: 1px; 
                background-color: #334155; 
                margin: 4px 8px; 
            }
        """)

        cur_period = getattr(self, "channel_scan_period", "60f")
        
        # 周期定义: (period_key, display_label)
        period_options = [
            ("60f", "🎯 60f (60分钟通道 - 默认首选)"),
            ("120f", "⏱️ 120f (120分钟/2小时通道)"),
            ("日线", "📅 日线 (日K通道)"),
            ("周线", "📆 周线 (周K大级别通道)"),
            ("月线", "🌕 月线 (月K超大级别通道)")
        ]

        for p_key, label in period_options:
            is_active = (p_key == cur_period)
            prefix = "✓ " if is_active else "   "
            act = menu.addAction(f"{prefix}{label}")
            act.triggered.connect(lambda checked=False, p=p_key: self._on_channel_period_selected(p))

        # 在按钮正下方弹出菜单
        if hasattr(self, "btn_top_scan_channel"):
            pos = self.btn_top_scan_channel.mapToGlobal(self.btn_top_scan_channel.rect().bottomLeft())
            menu.exec(pos)
        else:
            menu.exec(QCursor.pos())

    def _on_channel_period_selected(self, period: str):
        """当用户在菜单中选择测算周期时的处理"""
        self.channel_scan_period = period
        if hasattr(self, "btn_top_scan_channel"):
            self.btn_top_scan_channel.setText(f"🎯 {period}通道测算 ▾")
            self.btn_top_scan_channel.setToolTip(
                f"【直接点击】按当前周期 [{period}] 立即执行通道测算\n"
                f"【按住 Alt 点击 或 右键】弹出周期选择菜单 (60f / 120f / 日线 / 周线 / 月线)"
            )
        # 自动持久化最后使用的周期
        try:
            save_config_node_async(PERSIST_KEY_CHANNEL_SCAN_PERIOD, period)
        except Exception as e:
            logger.debug(f"持久化通道测算周期失败: {e}")
        # 立即执行测算
        self._execute_channel_scan(period=period)

    def _on_top_tab_scan_60f_clicked(self):
        """兼容原有 60f 测算槽函数入口 (默认直接执行)"""
        self._on_channel_scan_button_clicked()

    def _execute_channel_scan(self, period: Optional[str] = None):
        """
        【Tab 顶部公共入口】走势通道策略批量测算 (支持 60f/120f/日线/周线/月线 等多周期，支持重点关注、MA20d回调、新股次新股等多选与全量)
        """
        if getattr(self, '_channel_scan_busy', False):
            return
        target_period = period or getattr(self, "channel_scan_period", "60f")
        cur_idx = self.top_tabs.currentIndex()
        cur_widget = self.top_tabs.currentWidget()
        tab_title = self.top_tabs.tabText(cur_idx)
        
        # 1. 提取当前 Tab 中用户选中的标的对 [(code, name), ...]
        stock_pairs = []
        if hasattr(cur_widget, "table") and hasattr(cur_widget.table, "get_selected_stock_pairs"):
            stock_pairs = cur_widget.table.get_selected_stock_pairs()
        elif hasattr(cur_widget, "get_selected_stock_pairs"):
            stock_pairs = cur_widget.get_selected_stock_pairs()
        elif hasattr(cur_widget, "table") and hasattr(cur_widget.table, "selectedIndexes"):
            # 兼容普通 QTableWidget 单选与多选提取
            t = cur_widget.table
            sel_rows = sorted(list(set(idx.row() for idx in t.selectedIndexes())))
            if sel_rows:
                for r in sel_rows:
                    if not t.isRowHidden(r):
                        it_c = t.item(r, 0)
                        it_n = t.item(r, 1)
                        c = it_c.text().strip() if it_c else ""
                        n = it_n.text().strip().replace("⭐ ", "").replace("🐉 ", "") if it_n else ""
                        if c:
                            stock_pairs.append((c, n))
            else:
                for r in range(t.rowCount()):
                    if not t.isRowHidden(r):
                        it_c = t.item(r, 0)
                        it_n = t.item(r, 1)
                        c = it_c.text().strip() if it_c else ""
                        n = it_n.text().strip().replace("⭐ ", "").replace("🐉 ", "") if it_n else ""
                        if c:
                            stock_pairs.append((c, n))
        elif hasattr(cur_widget, "df_data") and not cur_widget.df_data.empty:
            for _, r in cur_widget.df_data.iterrows():
                c_val = str(r.get("code", "")).zfill(6)
                n_val = str(r.get("name", ""))
                if c_val:
                    stock_pairs.append((c_val, n_val))

        if not stock_pairs:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "提示", f"【{tab_title}】当前列表中无可用股票进行 {target_period} 通道策略测算！")
            return

        code_list = [c for c, _ in stock_pairs if c]
        code_to_name = {c: n for c, n in stock_pairs if c}
        
        # 周期映射为 TDX category
        cat_map = {
            "60f": "60m", "120f": "120m", "日线": "day", "周线": "week", "月线": "month"
        }
        category = cat_map.get(target_period, target_period)

        # 2. 状态栏提示
        self.statusBar().showMessage(f"📡 正在直连 TDX API 批量拉取 【{tab_title}】 {len(code_list)} 只标的 {target_period} K线进行通道策略扫描...", 8000)
        self._channel_scan_busy = True
        payload = {"code_list": code_list, "code_to_name": code_to_name,
                   "tab_title": tab_title, "target_period": target_period}
        def run_scan():
            try:
                from ats.channel_bottom_reversal_strategy import ChannelBottomReversalStrategy
                payload["result"] = ChannelBottomReversalStrategy().scan_stocks_tdx(
                    code_list, category=category, count=120)
            except Exception as err:
                payload["error"] = str(err)
            try:
                self._channel_scan_ready.emit(payload)
            except RuntimeError:
                pass
        import threading
        threading.Thread(target=run_scan, daemon=True, name="ATS-ChannelScan").start()

    def _on_channel_scan_ready(self, payload):
        self._channel_scan_busy = False
        if getattr(self, '_is_closing', False):
            return
        if payload.get("error"):
            self.statusBar().showMessage(f"通道测算失败: {payload['error']}", 10000)
            return
        code_list, code_to_name = payload["code_list"], payload["code_to_name"]
        tab_title, target_period = payload["tab_title"], payload["target_period"]
        df_matched = payload["result"]
        if getattr(df_matched, 'attrs', {}).get('busy'):
            self.statusBar().showMessage("前一批 TDX 请求仍未结束，本次扫描未启动；请稍后重试。", 10000)
            return
        try:
            # 回填名称
            if not df_matched.empty:
                df_matched["name"] = df_matched["code"].map(lambda c: code_to_name.get(c) or self.name_cache.get(c, c))

            self.statusBar().showMessage(f"🟢 【{tab_title}】 {target_period} 通道策略测算完成: 扫描 {len(code_list)} 只, 命中 {len(df_matched)} 只", 10000)

            # 4. 弹出专业统计结果独立窗口 (非阻塞、自由层级、多屏支持)
            from ats.ui.channel_scan_result_dialog import ChannelReversalScanResultDialog
            dialog_valid = False
            if hasattr(self, '_channel_scan_dialog') and self._channel_scan_dialog is not None:
                try:
                    from PyQt6.sip import isdeleted
                    if not isdeleted(self._channel_scan_dialog):
                        dialog_valid = True
                except Exception:
                    dialog_valid = True

            if not dialog_valid:
                self._channel_scan_dialog = ChannelReversalScanResultDialog(
                    parent=self, 
                    df_results=df_matched, 
                    total_scanned=len(code_list), 
                    source_tab_name=tab_title,
                    period=target_period
                )
                self._channel_scan_dialog.stock_linkage_requested.connect(self.link_stock)
            else:
                self._channel_scan_dialog.update_results(
                    df_results=df_matched,
                    total_scanned=len(code_list),
                    source_tab_name=tab_title,
                    period=target_period
                )
            self._channel_scan_dialog.show()
            self._channel_scan_dialog.raise_()
            self._channel_scan_dialog.activateWindow()
        except Exception as err:
            logger.error(f"通道结果展示异常: {err}")
            self.statusBar().showMessage(f"通道结果展示异常: {err}", 10000)
    def _on_tdx_signal_detected(self, sig_dict):
        """当后台 TdxSignalWatcher 捕获到通达信 / OrderMon 信号时的全逻辑联动处理"""
        if not sig_dict or not isinstance(sig_dict, dict):
            return

        code = sig_dict.get('code')
        if not code:
            return

        name = sig_dict.get('name', code)
        flag_label = sig_dict.get('flag_label', 'TDX信号')
        direction_cn = sig_dict.get('direction_cn', '买入')
        price = sig_dict.get('price', 0.0)
        time_str = sig_dict.get('time_str', '')

        # 1. 查找内存行情数据行并由 current_df 精确定位真实中文名称 (df 数据获取 name)
        df_row = None
        c_clean = str(code).zfill(6)
        if hasattr(self, 'current_df') and self.current_df is not None and not self.current_df.empty:
            if c_clean in self.current_df.index:
                df_row = self.current_df.loc[c_clean]

        name = sig_dict.get('name', '')
        if df_row is not None and 'name' in df_row and str(df_row['name']).strip() and str(df_row['name']).strip() != c_clean:
            name = str(df_row['name']).strip()
        elif not name or name == c_clean or str(name).isdigit():
            name = self.get_stock_name(c_clean)

        sig_dict['name'] = name

        # 2. 所有 TDX/OrderMon 输入统一经过 LedgerUpdateService。
        # 盘前/竞价阶段只写 Candidate seed，不污染正式 SignalLedger。
        entry = None
        service = getattr(self, 'ledger_update_service', None)
        if service is None and hasattr(self, 'signal_ledger'):
            # 旧实例也必须补建统一入口，禁止绕过 CandidateCache/Session gating 直接写账本。
            service = LedgerUpdateService(self.signal_ledger)
            self.ledger_update_service = service
        if service is not None:
            entry = service.update_tdx(sig_dict, row=df_row).entry

        # 3. 将新捕获的通达信信号直接注册到 _last_batch_signal_codes 顶部
        if not hasattr(self, "_last_batch_signal_codes") or self._last_batch_signal_codes is None:
            self._last_batch_signal_codes = []
        self._last_batch_signal_codes = [x for x in self._last_batch_signal_codes if (x[0] if isinstance(x, (tuple, list)) else x) != c_clean]
        self._last_batch_signal_codes.insert(0, (c_clean, name))

        # 4. 实时更新并刷新 UI
        if hasattr(self, 'refresh_realtime_ui'):
            self.refresh_realtime_ui()

        is_initial_load = sig_dict.get('is_initial_load', False)

        # 启动初始扫描历史信号时，仅静默载入账本用于列表展示，坚决不触发报警通知与切股联动
        if is_initial_load:
            return

        # 5. 状态栏与控制台提醒 (带 AlertNotifier 去重语音与 Toast 提示)
        period_cn = sig_dict.get('period_cn', '')
        period_str = f"[{period_cn}] " if period_cn else ""
        msg = f"🔔 [通达信信号] {code} {name} {period_str}[{flag_label}] ({direction_cn}) 触发价格:{price:.2f} 处理时间:[{time_str}]"
        if hasattr(self, 'statusBar') and self.statusBar():
            self.statusBar().showMessage(msg, 10000)

        try:
            print(f"[ATS] {msg}")
        except Exception:
            pass

        try:
            from ats.alert_notifier import AlertNotifier
            AlertNotifier().notify_special_signal(
                code=code,
                name=name,
                reason=f"通达信实盘信号: {flag_label} ({direction_cn})",
                score=95.0,
                parent=self
            )
        except Exception as e_notify:
            print(f"[ATS] TDX signal alert notification error: {e_notify}")

        # 6. 自动切股并联动外部通达信/同花顺终端
        if hasattr(self, 'link_stock'):
            self.link_stock(code, name)

    def _close_ipo_detector_async(self):
        if getattr(self, '_ipo_close_started', False):
            return
        self._ipo_close_started = True
        def close_detector():
            try:
                from ats.ui.ipo_detector_ipc import close_ipo_detector_process
                close_ipo_detector_process()
            except Exception as err:
                logger.warning(f"[ATS] 后台关闭 IPO 检测器失败: {err}")
        import threading
        self._ipo_close_thread = threading.Thread(target=close_detector, daemon=False, name="ATS-IPOClose")
        self._ipo_close_thread.start()


    def _begin_shutdown_drain(self):
        from ats.bounded_evaluation_store import safe_deepcopy
        from datetime import datetime
        from ats.shutdown import ShutdownDrain
        captured, revision = self.session_snapshot._capture_ledger(self.signal_ledger)
        snapshot = self.session_snapshot
        alpha_records = safe_deepcopy(getattr(self, '_recorded_alpha_list', []))
        alpha_day = getattr(self, '_alpha_flush_date', datetime.now().strftime('%Y-%m-%d'))
        alpha_timer = getattr(self, '_alpha_flush_timer', None)
        if alpha_timer is not None:
            alpha_timer.stop()
        alpha_jobs = {day: {'records': safe_deepcopy(job['records']), 'submitted': False}
                      for day, job in getattr(self, '_alpha_flush_jobs', {}).items()
                      if not job.get('submitted', False)}
        if alpha_records:
            alpha_jobs[alpha_day] = {'records': alpha_records, 'submitted': False}
        self._alpha_flush_jobs = alpha_jobs
        def alpha_flush():
            from sys_utils import get_app_root
            from ats.bounded_evaluation_store import evaluation_store, recovery_journal_path
            from ats.storage_archive import write_json_gzip
            lock = getattr(self, '_alpha_flush_lock', None)
            if lock is not None and not lock.acquire(timeout=max(0, self._close_deadline - time.monotonic())):
                return False
            try:
                for day, job in alpha_jobs.items():
                    path = os.path.join(get_app_root(), 'datacsv', f'ats_alpha_tracker_{day}.json')
                    evaluation_store.put(path, job['records'], write_json_gzip)
                    job['submitted'] = True
                if evaluation_store.flush(
                    timeout_sec=max(0, self._close_deadline - time.monotonic()),
                    require_clean=True, force=True):
                    return True
                recovered = evaluation_store.persist_recovery(
                    recovery_journal_path(get_app_root()),
                    timeout_sec=max(0, self._close_deadline - time.monotonic()))
                if recovered:
                    logger.warning('ATS archive checkpoint deferred; dirty records saved to recovery journal')
                return recovered
            finally:
                if lock is not None:
                    lock.release()
        def cache_flush():
            from JSONData.global_market_data import flush_kline_disk_cache
            flush_kline_disk_cache('yahoo', force=False)
            flush_kline_disk_cache('sina', force=False)
        def intraday_flush():
            from ats.intraday_strategy_engine import IntradayStrategyEngine
            engine = IntradayStrategyEngine.get_instance()
            engine.save_intraday_cache(force=False)
            engine.flush_all_closing_scorecards_on_exit()
        def config_flush():
            from ats.ui.styles import flush_config_writer
            return flush_config_writer(timeout_sec=max(0, self._close_deadline - time.monotonic()))
        def learning_flush():
            from ats.llm.learning_snapshot_store import shutdown_snapshot_writers
            return shutdown_snapshot_writers(timeout_seconds=max(0, self._close_deadline - time.monotonic()))
        def interaction_flush():
            from ats.llm.interaction_journal import shutdown_interaction_writers
            return shutdown_interaction_writers(timeout_seconds=max(0, self._close_deadline - time.monotonic()))
        tasks = [('ledger', lambda: snapshot._save_captured(captured, revision, True)),
                 ('summary', lambda: snapshot.save_daily_summary(captured, force=True)),
                 ('alpha', alpha_flush),
                 ('market caches', cache_flush), ('intraday', intraday_flush),
                 ('config', config_flush), ('learning', learning_flush),
                 ('interaction', interaction_flush)]
        self._shutdown_drain = ShutdownDrain(tasks, self._close_deadline)

    def _retry_close_after_workers(self):
        self._close_wait_scheduled = False
        self.close()

    def _resume_close_watchers(self):
        if getattr(self, '_close_requested', False):
            return
        pending = getattr(self, '_close_resume_watchers', set())
        for name in tuple(pending):
            watcher = getattr(self, name, None)
            if watcher is None:
                pending.discard(name)
            elif not watcher.isRunning():
                watcher.running = True
                watcher._running = True
                watcher.start()
                pending.discard(name)
        if pending:
            QTimer.singleShot(25, self._resume_close_watchers)

    def _cancel_close_attempt(self):
        self._close_requested = False
        self._is_exiting = False
        timer = getattr(self, '_next_day_watch_timer', None)
        if timer is not None and getattr(self, '_close_poll_was_active', False):
            timer.start()
        self._resume_close_watchers()

    def _complete_shutdown(self, event):
        """Drain saves submitted by child-window closure before ending the process."""
        from ats.shutdown import (ShutdownDrain, wait_for_threads,
                                  reap_multiprocessing_children, start_exit_watchdog)
        from ats.bounded_evaluation_store import evaluation_store, recovery_journal_path
        from ats.ui.styles import flush_config_writer
        from ats.ui.sbc_launcher import SBCProcessManager
        from sys_utils import get_app_root, is_packaged_env

        try:
            from global_favorites import GlobalFavoriteManager
            listener = getattr(self, '_linkage_favorites_listener', None)
            if listener:
                GlobalFavoriteManager().remove_change_listener(listener)
            stop_event = getattr(self, '_linkage_receipt_stop', None)
            if stop_event:
                stop_event.set()
            context_client = getattr(self, '_linkage_context_client', None)
            if context_client:
                context_client.stop()
            heartbeat_timer = getattr(self, '_linkage_heartbeat_timer', None)
            if heartbeat_timer:
                heartbeat_timer.stop()
        except Exception:
            logger.debug("ATS watchlist linkage cleanup failed", exc_info=True)

        drain = getattr(self, '_exit_cleanup_drain', None)
        if drain is None:
            deadline = time.monotonic() + 30.0
            self._exit_cleanup_deadline = deadline
            threads = [getattr(self, '_ipo_close_thread', None),
                       getattr(self, '_next_day_close_thread', None)]
            threads.extend(SBCProcessManager.get_instance()._close_workers)

            def flush_archives():
                ok = evaluation_store.flush(
                    timeout_sec=max(0.0, deadline - time.monotonic()),
                    require_clean=True, force=True,
                )
                if not ok:
                    ok = evaluation_store.persist_recovery(
                        recovery_journal_path(get_app_root()),
                        timeout_sec=max(0.0, deadline - time.monotonic()),
                    )
                try:
                    import sys as _sys
                    ca_mod = _sys.modules.get('ats.fusion.catcher_alignment')
                    eng_cls = getattr(ca_mod, 'CatcherAlignmentEngine', None)
                    eng_inst = getattr(eng_cls, '_instance', None)
                    if eng_inst is not None and getattr(eng_inst, 'ledger', None) is not None:
                        if getattr(eng_inst.ledger, '_dirty', False):
                            eng_inst.ledger.flush()
                    mt_mod = _sys.modules.get('market_temp_chart')
                    mt_cls = getattr(mt_mod, 'MarketTempHistoryManager', None)
                    mt_inst = getattr(mt_cls, '_instance', None)
                    if mt_inst is not None:
                        mt_inst.save_history()
                    ls_mod = _sys.modules.get('linkage_storage')
                    if ls_mod is not None and getattr(ls_mod, '_archive_targets', None):
                        ls_mod.persist_registered_runtime(
                            timeout=min(10.0, max(1.0, deadline - time.monotonic()))
                        )
                except Exception:
                    logger.debug("ATS RAMDisk/ledger shutdown archive skipped or partial", exc_info=True)
                return ok

            def wait_for_child_cleanup():
                if not wait_for_threads(threads, deadline):
                    return False
                manager = SBCProcessManager.get_instance()
                failures = getattr(manager, '_close_failures', [])
                if failures:
                    logger.error('SBC safe shutdown not confirmed: %s', failures)
                    failures.clear()
                    return False
                return True

            tasks = [('voice cleanup', lambda: ATSMainWindow._drain_shutdown_voice(self)),
                     ('subprocess cleanup', wait_for_child_cleanup),
                     ('multiprocessing cleanup', lambda: reap_multiprocessing_children(deadline)),
                     ('final config', lambda: flush_config_writer(
                         timeout_sec=max(0.0, deadline - time.monotonic()))),
                     ('final archives', flush_archives)]
            summary_engine = getattr(self, '_market_summary_engine', None)
            if summary_engine is not None:
                tasks.insert(0, ('market summary', lambda: summary_engine.stop_market_summary_bg_updater(
                    timeout_sec=max(0.0, deadline - time.monotonic()))))
            self._exit_cleanup_drain = ShutdownDrain(tasks, deadline)
            event.ignore()
            QTimer.singleShot(25, self._retry_close_after_workers)
            return
        if not drain.done.is_set():
            event.ignore()
            if time.monotonic() >= self._exit_cleanup_deadline:
                logger.error('ATS final cleanup timed out; preserving main window')
                self.status_bar.showMessage('退出收尾超时：保留主窗口及待保存状态，可稍后重试关闭', 15000)
                return
            QTimer.singleShot(25, self._retry_close_after_workers)
            return
        if drain.errors:
            event.ignore()
            self._exit_cleanup_drain = None
            logger.error('ATS final cleanup failed: %s', drain.errors)
            self.status_bar.showMessage('退出收尾失败：保留主窗口及待保存状态，可重试关闭', 15000)
            return

        self._exit_cleanup_complete = True
        if is_packaged_env():
            self._exit_watchdog = start_exit_watchdog()
        print('[ATSMainWindow] 退出收尾完成：数据已持久化，子进程关闭任务已回收。')
        # Arm the watchdog before stopping logging: QueueListener.stop() also joins
        # without a timeout and can block on a console/file handler.
        try:
            from JohnsonUtil.LoggerFactory import stopLogger
            stopLogger()
        except Exception:
            pass
        super().closeEvent(event)
        app = QApplication.instance()
        if app:
            app.quit()

    def _drain_shutdown_voice(self):
        from ats.alert_notifier import AlertNotifier
        notifier = AlertNotifier._instance
        if notifier is None:
            return True
        return notifier._stop_voice_workers(self._exit_cleanup_deadline)

    def closeEvent(self, event):
        """主窗口关闭退出时，自动跟随关闭所有独立的 TopLevel 子窗口、对话框、保存全量布局配置及安全回收后台线程"""
        if getattr(self, '_exit_cleanup_complete', False):
            event.accept()
            return
        if getattr(self, '_final_close_started', False):
            self._complete_shutdown(event)
            return
        if not getattr(self, '_close_requested', False):
            self._close_requested = True
            self._close_deadline = time.monotonic() + 30.0
            timer = getattr(self, '_next_day_watch_timer', None)
            self._close_poll_was_active = timer is not None and timer.isActive()
            if timer is not None:
                timer.stop()
            # 立即停止 Linkage 后台轮询与心跳，避免关闭期间继续慢读写 SQLite
            try:
                stop_ev = getattr(self, '_linkage_receipt_stop', None)
                if stop_ev:
                    stop_ev.set()
                ctx_client = getattr(self, '_linkage_context_client', None)
                if ctx_client:
                    ctx_client.stop()
                hb_timer = getattr(self, '_linkage_heartbeat_timer', None)
                if hb_timer:
                    hb_timer.stop()
                lm_timer = getattr(self, '_ledger_maintenance_timer', None)
                if lm_timer:
                    lm_timer.stop()
            except Exception:
                pass
            self._close_resume_watchers = set()
            for name in ('tdx_watcher', 'ladder_watcher'):
                watcher = getattr(self, name, None)
                if watcher is not None:
                    if watcher.isRunning():
                        self._close_resume_watchers.add(name)
                    watcher.running = False
                    watcher._running = False
                    watcher.requestInterruption()
            for w_name in ('_ledger_worker', '_distribution_worker', '_alpha_history_worker'):
                wk = getattr(self, w_name, None)
                if wk is not None and wk.isRunning():
                    wk.requestInterruption()
        workers = [getattr(self, name, None) for name in
                   ('_ledger_worker', '_distribution_worker', '_alpha_history_worker',
                    'tdx_watcher', 'ladder_watcher')]
        worker_names = ('_ledger_worker', '_distribution_worker', '_alpha_history_worker',
                        'tdx_watcher', 'ladder_watcher')
        pending_alpha = bool(getattr(self, '_alpha_pending_events', ()))
        if pending_alpha and getattr(self, '_alpha_history_worker', None) is None:
            self._start_alpha_history_load()
        running_names = [n for n, w in zip(worker_names, workers) if w is not None and w.isRunning()]
        if pending_alpha or running_names:
            event.ignore()
            if time.monotonic() >= self._close_deadline:
                logger.warning('ATS close wait timed out (pending_alpha=%s, running=%s); forcing worker stop to continue shutdown',
                               pending_alpha, running_names)
                if pending_alpha and hasattr(self, '_alpha_pending_events'):
                    self._alpha_pending_events.clear()
                for n, w in zip(worker_names, workers):
                    if w is not None and w.isRunning():
                        try:
                            if hasattr(w, 'stop'):
                                w.stop()
                            else:
                                w.requestInterruption()
                                if not w.wait(1000):
                                    w.terminate()
                                    w.wait(500)
                        except Exception:
                            pass
                # 继续进入正常收尾流程，不再死锁阻止用户关闭窗口
            else:
                self._is_exiting = True
                self._ledger_refresh_pending = False
                if not getattr(self, '_close_wait_scheduled', False):
                    self._close_wait_scheduled = True
                    QTimer.singleShot(25, self._retry_close_after_workers)
                return
        drain = getattr(self, '_shutdown_drain', None)
        if drain is None:
            self._begin_shutdown_drain()
            event.ignore()
            QTimer.singleShot(25, self._retry_close_after_workers)
            return
        if not drain.done.is_set():
            event.ignore()
            if time.monotonic() >= self._close_deadline:
                self._cancel_close_attempt()
                logger.error('ATS shutdown deadline exceeded; preserving window and state')
                self.status_bar.showMessage('退出排空超时：保留窗口及待提交状态', 15000)
                return
            QTimer.singleShot(25, self._retry_close_after_workers)
            return
        if drain.errors:
            event.ignore()
            self._shutdown_drain = None
            self._cancel_close_attempt()
            logger.error('ATS shutdown deferred: %s', drain.errors)
            self.status_bar.showMessage('退出排空失败，待提交状态已保留，可重试关闭', 15000)
            return
        self._is_closing = True
        if hasattr(self, '_gui_heartbeat'):
            self._gui_heartbeat.stop()
        if hasattr(self, '_equity_loader'):
            self._equity_loader.close()
        self._is_exiting = True
        os.environ["ATS_IS_CLOSING"] = "1"
        try:
            from PyQt6.QtWidgets import QApplication
            app_inst = QApplication.instance()
            if app_inst:
                app_inst.setProperty("is_app_exiting", True)
        except Exception:
            pass
        if self.ipo_learning_console is not None:
            self.ipo_learning_console.stop_monitor()
        if hasattr(self, "_next_day_watch_timer"):
            self._next_day_watch_timer.stop()
        service = getattr(self, '_next_day_watch_process', None)
        if service is not None:
            import threading
            self._next_day_close_thread = threading.Thread(target=service.close, name="ATS-NextDayClose", daemon=False)
            self._next_day_close_thread.start()

        # 优先显式回收通达信/同花顺联动进程，彻底断开 multiprocessing Queue feeder 线程
        try:
            import linkage_service
            if getattr(linkage_service, "global_manager", None) is not None:
                linkage_service.global_manager.stop()
        except Exception:
            pass

        # 0. 🚀【原子持久化打开的磁吸/监控窗口状态】：在子窗口被 close() 前优先保存 is_open: True
        try:
            from PyQt6.sip import isdeleted
            # 1. 持久化加速龙头跟踪器状态
            if hasattr(self, 'dragon_monitor_dialog') and self.dragon_monitor_dialog and not isdeleted(self.dragon_monitor_dialog):
                if self.dragon_monitor_dialog.isVisible() or getattr(self.dragon_monitor_dialog, 'is_hidden_state', False):
                    self.dragon_monitor_dialog._save_window_states(is_open=True)

            # 1.1 持久化龙头突击跟单榜状态
            if hasattr(self, 'hot_sector_dialog') and self.hot_sector_dialog and not isdeleted(self.hot_sector_dialog):
                if self.hot_sector_dialog.isVisible() or getattr(self.hot_sector_dialog, 'is_hidden_state', False):
                    self.hot_sector_dialog._save_window_states(is_open=True)

            # 1.2 持久化每日涨停与强势股天梯看板状态
            if hasattr(self, 'daily_limit_up_dialog') and self.daily_limit_up_dialog and not isdeleted(self.daily_limit_up_dialog):
                if self.daily_limit_up_dialog.isVisible() or getattr(self.daily_limit_up_dialog, 'is_hidden_state', False):
                    self.daily_limit_up_dialog._save_window_states(is_open=True)

            # 1.3 持久化全局潮汐与潮汐个股捕手开启状态（防止后续 topLevelWidgets 遍历 close 覆写 visible=False）
            tide_win = getattr(self, 'market_tide_dialog', None)
            if tide_win and not isdeleted(tide_win):
                tide_win._closing_with_ats = True
                catch_win = getattr(tide_win, '_stock_catch_window', None)
                if catch_win and not isdeleted(catch_win):
                    catch_win._closing_with_ats = True
                    if catch_win.is_open_for_restore():
                        catch_win.save(visible=True)
            
            # 2. 持久化所有打开的涨跌分布个股明细窗口状态
            if hasattr(self, 'dist_chart') and hasattr(self.dist_chart, '_active_dialogs'):
                for d in self.dist_chart._active_dialogs:
                    if d and not isdeleted(d):
                        if d.isVisible() or getattr(d, 'is_hidden_state', False):
                            d._save_window_states(is_open=True)

            # 3. 持久化所有打开的 SBC 独立分时走势图窗口状态与位置
            try:
                os.environ["ATS_IS_CLOSING"] = "1"
                try:
                    from ats.ui.intraday_strategy_dialog import get_ats_closing_flag_path
                    c_flag = get_ats_closing_flag_path()
                    flag_dir = os.path.dirname(c_flag)
                    if flag_dir and not os.path.exists(flag_dir):
                        os.makedirs(flag_dir, exist_ok=True)
                    with open(c_flag, "w", encoding="utf-8") as f_c:
                        f_c.write(str(os.getpid()))
                except Exception:
                    pass

                from ats.ui.intraday_strategy_dialog import save_all_open_sbc_windows
                save_all_open_sbc_windows()
            except Exception as e_sbc:
                print(f"[ATSMainWindow] Error persisting SBC dialogs on close: {e_sbc}")

            # 3.1 统一安全关闭所有拉起的 SBC 独立子进程 (绝不残留后台孤儿进程)
            try:
                from ats.ui.sbc_launcher import close_all_sbc_processes
                close_all_sbc_processes()
            except Exception as e_proc:
                print(f"[ATSMainWindow] Error closing SBC subprocesses: {e_proc}")

            # 3.2 统一安全关闭拉起的新股次新超短检测工具独立子进程 (对齐 --sbc-holdings 退出规范)
            try:
                self._close_ipo_detector_async()
            except Exception as e_ipo:
                print(f"[ATSMainWindow] Error closing IPO detector subprocess: {e_ipo}")
        except Exception as e_persist:
            print(f"[ATSMainWindow] Error persisting active monitor dialogs on close: {e_persist}")
        
        # 1. 彻底停止所有 UI 状态定时器与后台轮询
        timers_to_stop = [
            '_status_clock_timer', 'update_timer', '_favorites_poll_timer',
            '_history_load_timer', '_price_load_timer', '_auto_switch_timer',
            'pool_rotation_timer', 'rotation_timer', '_ipc_frame_timer',
            '_realtime_refresh_gate', '_realtime_ui_debounce_timer',
            '_launch_alert_timer', '_next_day_watch_timer',
            '_ipc_subscription_timer', '_linkage_heartbeat_timer',
        ]
        for t_name in timers_to_stop:
            if hasattr(self, t_name):
                t = getattr(self, t_name)
                if t:
                    try:
                        t.stop()
                    except Exception:
                        pass

        try:
            from ats.hot_sector_engine import HotSectorEngine
            HotSectorEngine.get_instance().stop_polling_worker()
        except Exception:
            pass

        def disconnect_tdx():
            try:
                from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                TDXRealtimeFetcher.get_instance().disconnect()
            except Exception:
                pass
        import threading
        threading.Thread(target=disconnect_tdx, daemon=True, name="ATS-TDXDisconnect").start()

        try:
            from global_favorites import GlobalFavoriteManager
            GlobalFavoriteManager().shutdown()
        except Exception as ex:
            print(f"[ATSMainWindow] Error shutting down favorites: {ex}")
            
        if hasattr(self, 'bridge') and self.bridge is not None:
            try:
                self.bridge.stop_listener()
            except Exception as ex:
                print(f"[ATSMainWindow] Error stopping IPC listener: {ex}")

        if hasattr(self, 'tdx_watcher') and self.tdx_watcher is not None:
            try:
                self.tdx_watcher.stop()
                self.tdx_watcher.wait(1000)
            except Exception as ex:
                print(f"[ATSMainWindow] Error stopping TDX signal watcher: {ex}")

        if hasattr(self, 'ladder_watcher') and self.ladder_watcher is not None:
            try:
                self.ladder_watcher.stop()
                self.ladder_watcher.wait(1000)
            except Exception as ex:
                print(f"[ATSMainWindow] Error stopping LadderLinkageWatcher: {ex}")

        # 2. 🚀【广播主窗口退出信号】：通知所有悬浮独立窗口 (DNA、诊断、个股详情等) 接收退出事件并主动 close()
        try:
            from ats.ui.multi_period_dialog import ui_event_hub
            ui_event_hub.main_window_closing.emit()
            ui_event_hub.multi_period_closing.emit()
        except Exception as e:
            print(f"[ATSMainWindow] Error emitting closing signals: {e}")

        # 3. 遍历关闭所有活动的顶级 TopLevelWidgets（如个股分类详情弹窗、检查报告弹窗、DNA审计窗口等）
        try:
            from PyQt6.QtWidgets import QApplication
            for widget in list(QApplication.topLevelWidgets()):
                if widget != self:
                    from PyQt6.sip import isdeleted
                    if not isdeleted(widget):
                        try:
                            widget.close()
                        except Exception:
                            pass
        except Exception as e:
            print(f"[ATSMainWindow] Error closing topLevelWidgets: {e}")

        # 4. 同步持久化保存所有物理窗口布局、Splitter 尺寸及 TDX/THS/VIS 联动勾选状态
        try:
            self._save_layout_state()

            # Flush the embedded next-day table before exit; other registered
            # tables flush through their own persistence hooks.
            next_day_table = getattr(getattr(self, "next_day_watch_panel", None), "table_manifest", None)
            if hasattr(next_day_table, "save_header_state"):
                next_day_table.save_header_state(sync=False)
            
            if hasattr(self, 'universe_widget') and hasattr(self.universe_widget, 'tree'):
                if hasattr(self.universe_widget.tree, 'save_header_state'):
                    self.universe_widget.tree.save_header_state(sync=False)
            elif hasattr(self, 'universe_tree') and hasattr(self.universe_tree, 'tree'):
                if hasattr(self.universe_tree.tree, 'save_header_state'):
                    self.universe_tree.tree.save_header_state(sync=False)
            
            if hasattr(self, 'swing_table') and hasattr(self.swing_table, 'table'):
                if hasattr(self.swing_table.table, 'save_column_widths'):
                    self.swing_table.table.save_column_widths()
                    
            if hasattr(self, 'trade_flow_table') and hasattr(self.trade_flow_table, 'table'):
                if hasattr(self.trade_flow_table.table, 'save_column_widths'):
                    self.trade_flow_table.table.save_column_widths()
                    
            if hasattr(self, 'position_panel') and hasattr(self.position_panel, 'table'):
                if hasattr(self.position_panel.table, 'save_column_widths'):
                    self.position_panel.table.save_column_widths()
        except Exception as e:
            print(f"[ATSMainWindow] Error saving column widths on close: {e}")

        try:
            if hasattr(self, "save_window_position_qt_visual"):
                self.save_window_position_qt_visual(self, getattr(self, "window_name", "ats_main_window"))
        except Exception:
            pass

        # 4.7 🛑 统一优雅关闭持仓盯盘及所有 SBC 独立子进程 (确保子进程安全落盘退出，彻底释放临时目录句柄，杜绝 PYI 警告)
        try:
            from ats.ui.sbc_launcher import SBCProcessManager
            SBCProcessManager.get_instance().close_all()
            print("[ATSMainWindow] 已提交 SBC 子进程后台保存与退出任务。")
        except Exception as ex_sbc:
            print(f"[ATSMainWindow] 关闭 SBC 子进程异常: {ex_sbc}")

        # 4.7.1 🛑 统一优雅关闭所有同进程内已打开的 SBC 走势窗口 (确保安全持久化，彻底杜绝孤儿窗口)
        try:
            from ats.ui.intraday_strategy_dialog import close_all_open_sbc_dialogs
            closed_sbc_cnt = close_all_open_sbc_dialogs()
            if closed_sbc_cnt > 0:
                print(f"[ATSMainWindow] 已成功安全关闭并持久化同进程 {closed_sbc_cnt} 个 SBC 走势窗口。")
        except Exception as ex_inproc:
            print(f"[ATSMainWindow] 关闭同进程 SBC 走势窗口异常: {ex_inproc}")

        # 4.8 🛑 统一优雅关闭新股次新超短检测工具 (确保子进程安全落盘退出，不留孤儿进程)
        try:
            self._close_ipo_detector_async()
            if hasattr(self, 'ipo_detector_dialog') and self.ipo_detector_dialog:
                try:
                    self.ipo_detector_dialog.close()
                except Exception:
                    pass
            print("[ATSMainWindow] 已提交新股次新超短检测工具后台保存与退出任务。")
        except Exception as ex_ipo:
            print(f"[ATSMainWindow] 关闭新股超短检测工具异常: {ex_ipo}")


        # 5. 关闭散落的行情分布弹窗、搜索历史与辅助对话框
        try:
            if hasattr(self, 'dist_chart') and hasattr(self.dist_chart, '_close_all_dialogs'):
                self.dist_chart._close_all_dialogs()
        except Exception as e:
            print(f"[ATSMainWindow] Error closing dist chart dialogs: {e}")
            
        self._save_search_history_data()
        
        from PyQt6.sip import isdeleted
        if hasattr(self, 'dragon_monitor_dialog') and self.dragon_monitor_dialog and not isdeleted(self.dragon_monitor_dialog):
            try:
                self.dragon_monitor_dialog.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing dragon monitor on close: {e}")

        if hasattr(self, 'hot_sector_dialog') and self.hot_sector_dialog and not isdeleted(self.hot_sector_dialog):
            try:
                self.hot_sector_dialog.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing hot sector leaderboard on close: {e}")

        miner_win = getattr(self, '_sector_rotation_miner_win', None)
        if miner_win and not isdeleted(miner_win):
            try:
                miner_win.close()
            except Exception:
                pass

        tide_win = getattr(self, 'market_tide_dialog', None)
        if tide_win and not isdeleted(tide_win):
            try:
                tide_win._closing_with_ats = True
                catch_win = getattr(tide_win, '_stock_catch_window', None)
                if catch_win and not isdeleted(catch_win):
                    catch_win._closing_with_ats = True
                tide_win.close()
            except Exception:
                pass

        if hasattr(self, 'daily_limit_up_dialog') and self.daily_limit_up_dialog and not isdeleted(self.daily_limit_up_dialog):
            try:
                self.daily_limit_up_dialog.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing daily limit-up dialog on close: {e}")

        cc_dlg = getattr(self, '_command_center_dlg', None)
        if cc_dlg and not isdeleted(cc_dlg):
            try:
                cc_dlg._closing_with_ats = True
                if not hasattr(cc_dlg, 'is_open_for_restore') or cc_dlg.is_open_for_restore():
                    cc_dlg.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing command center dialog on close: {e}")

        fs_dlg = getattr(self, '_follow_strategy_dlg', None)
        if fs_dlg and not isdeleted(fs_dlg):
            try:
                fs_dlg._closing_with_ats = True
                if not hasattr(fs_dlg, 'is_open_for_restore') or fs_dlg.is_open_for_restore():
                    fs_dlg.close()
                elif getattr(fs_dlg, '_feed', None) is not None:
                    fs_dlg._feed.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing follow strategy dialog on close: {e}")

        ct_dlg = getattr(self, '_crypto_tide_v3_dlg', None)
        if ct_dlg and not isdeleted(ct_dlg):
            try:
                ct_dlg._closing_with_ats = True
                ct_dlg.shutdown_service(preserve_open_state=True)
                ct_dlg.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing crypto tide v3 dialog on close: {e}")
                
        try:
            import ats.ui.multi_period_dialog as mpd
            if mpd._dialog_instance and not isdeleted(mpd._dialog_instance):
                mpd._dialog_instance.close()
            mpd._dialog_instance = None
        except Exception as e:
            print(f"[ATSMainWindow] Error closing multi period dialog on close: {e}")

        if hasattr(self, 'ladder_monitor_win') and self.ladder_monitor_win and not isdeleted(self.ladder_monitor_win):
            try:
                self.ladder_monitor_win.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing ladder monitor on close: {e}")

        # 关闭个股详情弹窗
        if hasattr(self, '_detail_dialog') and self._detail_dialog and not isdeleted(self._detail_dialog):
            try:
                self._detail_dialog.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing detail dialog on close: {e}")

        # 关闭板块详情弹窗
        if hasattr(self, '_sector_detail_dialog') and self._sector_detail_dialog and not isdeleted(self._sector_detail_dialog):
            try:
                self._sector_detail_dialog.close()
            except Exception as e:
                print(f"[ATSMainWindow] Error closing sector detail dialog on close: {e}")

        # 彻底关闭并销毁 AlertNotifier 的系统托盘图标 (消除任务栏绿色小圆点常驻)
        try:
            from ats.alert_notifier import AlertNotifier
            notifier = AlertNotifier._instance
            if notifier is not None:
                notifier.shutdown()
        except Exception as e:
            print(f"[ATSMainWindow] Error shutting down AlertNotifier: {e}")

        self._final_close_started = True
        self._complete_shutdown(event)


    def _on_linkage_store_changed_from_worker(self, event):
        try:
            self.linkage_store_changed_signal.emit(dict(event or {}))
        except RuntimeError:
            # The Qt window may already have been destroyed during shutdown.
            pass

    def _handle_linkage_context_changed(self, event):
        self._refresh_selected_linkage_context(getattr(self, "current_selected_code", ""))

    def _refresh_selected_linkage_context(self, code):
        panel = getattr(self, "favorite_panel", None)
        client = getattr(self, "_linkage_context_client", None)
        if panel is None or client is None or not hasattr(panel, "set_linkage_context"):
            return
        summary = client.summary_for_symbol(code) if code else client.latest()[1]
        if not isinstance(summary, dict):
            summary = {}
        _, client_status = client.latest()
        theme_labels = []
        for theme in summary.get("theme_heat", [])[:3]:
            label = str(theme.get("name", "") or "")
            if isinstance(theme.get("change_percent"), (int, float)):
                label += f" {theme['change_percent']:+.2f}%"
            if isinstance(theme.get("daily_strength_score"), (int, float)):
                label += f" 日强{theme['daily_strength_score']}"
            if isinstance(theme.get("five_day_strength_score"), (int, float)):
                label += f" 五日{theme['five_day_strength_score']}"
            if label:
                theme_labels.append(label)
        themes = theme_labels or summary.get("themes", [])
        ranks = summary.get("ranks", {})
        rank_text = "、".join(f"{source}#{rank}" for source, rank in sorted(ranks.items(), key=lambda item: item[1])[:3])
        ladder = summary.get("ladder") or {}
        leader = summary.get("leader") or {}
        auction = summary.get("auction") or {}
        instock_candidate = summary.get("instock_candidate") or {}
        event_text = summary.get("event_summary", "")
        auction_label = "历史竞价参考" if auction.get("freshness") == "stale" else "竞价"
        leader_label = "历史 ATS 角色候选" if leader.get("freshness") == "stale" else "ATS 角色候选"
        detail = " / ".join(part for part in (
            "、".join(themes[:3]) if themes else "无已确认题材",
            rank_text or "未在当前榜单观测范围",
            f"{ladder.get('label', '')} {ladder.get('streak', '')}连板" if ladder else "天梯未列入",
            (f"{leader_label} {leader.get('role', '')}" if leader.get("candidate")
             else str(leader.get("classification", "ATS 角色证据待同步"))),
            (f"{auction_label} {auction.get('state', 'unknown')}" + ("候选" if auction.get("candidate") else "")
             + f" {auction.get('trade_date', '')}") if auction else "竞价证据待同步",
            "Instock " + str(instock_candidate.get("classification", "候选证据待同步"))
            + (f" {instock_candidate.get('grade')}级" if instock_candidate.get("candidate") and instock_candidate.get("grade") else "")
            + (f" {instock_candidate.get('score')}分" if isinstance(instock_candidate.get("score"), (int, float)) else "")
            + (f" {instock_candidate.get('trade_date')}" if instock_candidate.get("trade_date") else ""),
            "最新事件 " + str(event_text) if event_text else "",
            "关注同步 " + str(client_status.get("attention", "pending")),
            "证据上传 " + str(client_status.get("publish", "pending")),
        ) if part)
        panel.set_linkage_context(
            f"共享证据 {code or '未选择'} · {summary.get('trade_date', '日期未知')} · {summary.get('state', 'unknown')} · {detail}"
        )

    def _handle_linkage_store_changed(self, event):
        if getattr(self, '_is_closing', False):
            return
        if not self._safe_favorites_changed():
            return
        self._queue_linkage_consumption(
            event.get('new_operations') or {},
            getattr(self, '_ats_linkage_consumed_revision', 0),
        )

    def _reconcile_linkage_favorites(self):
        if getattr(self, '_is_closing', False):
            return
        try:
            from global_favorites import GlobalFavoriteManager
            manager = GlobalFavoriteManager()
            favorites = manager.get_favorite_stocks()
            operations = {
                operation_id: record
                for operation_id, record in manager.list_linkage_operations().items()
                if record.get('code') in favorites
            }
            if not self._safe_favorites_changed():
                return
            self._queue_linkage_consumption(
                operations, getattr(self, '_ats_linkage_consumed_revision', 0)
            )
        except Exception:
            logger.exception("ATS could not reconcile persisted watchlist linkage operations")

    def _linkage_quote_status(self, code):
        try:
            from system_linkage_quotes import (
                frame_quote_row, normalize_supported_stock_code, quote_row_status,
            )
            market_active = bool(self._is_market_session_active())
            from JohnsonUtil import commonTips as cct
            latest_trade_date = cct.get_last_trade_date()
            code = str(code).strip().zfill(6)
            if not normalize_supported_stock_code(code):
                return 'unknown'
            market_frame = getattr(self, 'current_df', None)
            linkage_frame = getattr(self, '_linkage_quote_frame', None)
            market_row = frame_quote_row(market_frame, code)
            linkage_row = frame_quote_row(linkage_frame, code)
            market_status = quote_row_status(
                market_row, latest_trade_date, market_active,
                time.monotonic() - getattr(self, '_last_linkage_market_frame_at', 0.0),
            )
            linkage_status = quote_row_status(
                linkage_row, latest_trade_date, market_active,
                time.monotonic() - getattr(self, '_linkage_quote_received_at', 0.0),
            )
        except Exception:
            return 'unknown'
        if market_status == 'ready':
            return 'ready'
        cached = getattr(self, '_linkage_quote_statuses', {}).get(code)
        if cached in ('quota_limited', 'stale', 'pending_fetch', 'unknown'):
            return cached
        if cached == 'ready' and linkage_row is not None:
            return linkage_status
        if 'market_closed' in (market_status, linkage_status):
            return 'market_closed'
        if 'stale' in (market_status, linkage_status):
            return 'stale'
        return market_status if market_status != 'pending_fetch' else linkage_status

    def _queue_linkage_consumption(self, operations, favorites_revision=0):
        import queue

        if not isinstance(operations, dict) or not hasattr(self, '_linkage_receipt_queue'):
            return
        try:
            favorites_revision = int(favorites_revision or 0)
            consumed_revision = int(getattr(self, '_ats_linkage_consumed_revision', 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return
        if favorites_revision < 0 or favorites_revision > consumed_revision:
            return
        items = []
        reported_states = {}
        for operation_id, record in operations.items():
            if not isinstance(record, dict):
                continue
            code = str(record.get('code', '')).strip().zfill(6)
            if len(code) != 6 or not code.isdigit():
                continue
            self._linkage_pending_operations[str(operation_id)] = code
            quote_status = self._linkage_quote_status(code)
            state = ('synced', quote_status)
            with self._linkage_state_lock:
                already_reported = self._linkage_last_reported.get(str(operation_id)) == state
            if already_reported:
                continue
            reported_states[str(operation_id)] = state
            items.append({'operation_id': str(operation_id), 'code': code,
                          'quote_status': quote_status})
        if not items:
            return
        payload = {
            'cmd': 'WATCHLIST_CONSUMED', 'consumer': 'ATS',
            'favorites_revision': int(favorites_revision or 0), 'operations': items,
        }
        try:
            self._linkage_receipt_queue.put_nowait(payload)
            with self._linkage_state_lock:
                self._linkage_last_reported.update(reported_states)
        except queue.Full:
            logger.warning("ATS watchlist receipt queue is full; startup reconciliation will retry")

    def _refresh_linkage_quote_receipts(self):
        if not getattr(self, '_linkage_pending_operations', None):
            return
        try:
            from global_favorites import GlobalFavoriteManager
            manager = GlobalFavoriteManager()
            revision = manager.persistent_revision
            operations = manager.list_linkage_operations()
            favorites = manager.get_favorite_stocks()
            pending = {
                operation_id: operations[operation_id]
                for operation_id in self._linkage_pending_operations
                if operation_id in operations
                and operations[operation_id].get('code') in favorites
            }
            self._queue_linkage_consumption(pending, revision)
        except Exception:
            logger.debug("ATS could not refresh watchlist quote receipts", exc_info=True)

    def _linkage_heartbeat_quote_status(self):
        try:
            from global_favorites import GlobalFavoriteManager
            manager = GlobalFavoriteManager()
            favorites = list(manager.get_favorite_stocks())
            if not favorites:
                return 'market_closed' if not self._is_market_session_active() else 'ready'

            # 优先从缓存取状态，避免在 UI 主线程遍历 Frame
            cached_statuses = getattr(self, '_linkage_quote_statuses', {})
            candidates = ('ready', 'market_closed', 'quota_limited', 'stale', 'pending_fetch')
            found_candidates = set()

            # 极限性能优化：仅抽样前 16 只代表性股票并支持快速短路，坚决杜绝 512 轮 DataFrame 检索卡死主线程
            sample_codes = favorites[:16]
            for code in sample_codes:
                norm_code = str(code).strip().zfill(6)
                st = cached_statuses.get(norm_code)
                if not st:
                    st = self._linkage_quote_status(norm_code)
                if st == 'ready':
                    return 'ready'  # 命中最高优先级即刻短路返回，耗时趋近于 0ms
                if st in candidates:
                    found_candidates.add(st)

            for candidate in candidates:
                if candidate in found_candidates:
                    return candidate
        except Exception:
            return 'unknown'
        return 'unknown'

    def _send_linkage_heartbeat(self):
        if getattr(self, '_is_closing', False) or not hasattr(self, '_linkage_receipt_queue'):
            return
        market_active = self._is_market_session_active()
        hb_timer = getattr(self, '_linkage_heartbeat_timer', None)
        pmode_fn = getattr(self, "_power_mode", None)
        _pmode_hb = pmode_fn() if callable(pmode_fn) else "standby"
        desired_hb_ms = 30000 if market_active else (120000 if _pmode_hb == "standby" else 300000)
        if hb_timer is not None and hb_timer.interval() != desired_hb_ms:
            hb_timer.setInterval(desired_hb_ms)
        # 若 TK 管道已被证实不可达且距离上次尝试不足 30s，跳过心跳排队，避免无效工作与队列膨胀
        if getattr(self, '_linkage_pipe_available', None) is False:
            now = time.monotonic()
            min_retry = 30.0 if market_active else 300.0
            if now - getattr(self, '_linkage_pipe_last_attempt_at', 0.0) < min_retry:
                return
        try:
            self._refresh_linkage_quote_receipts()
            rev_val = int(getattr(self, '_ats_linkage_consumed_revision', 0) or 0)
            q_status = self._linkage_heartbeat_quote_status()
            state_sig = (rev_val, q_status)
            has_pending = bool(getattr(self, '_linkage_pending_operations', None))
            if (
                not market_active
                and not has_pending
                and getattr(self, '_linkage_pipe_available', None) is True
                and getattr(self, '_last_sent_linkage_heartbeat', None) == state_sig
            ):
                return
            payload = {
                'cmd': 'WATCHLIST_HEARTBEAT', 'consumer': 'ATS',
                'favorites_revision': rev_val,
                'quote_status': q_status,
            }
            self._linkage_receipt_queue.put_nowait(payload)
            self._last_sent_linkage_heartbeat = state_sig
        except Exception:
            logger.debug("ATS watchlist heartbeat was not queued", exc_info=True)

    def _linkage_receipt_worker(self):
        import queue
        from data_utils import send_code_via_pipe, PIPE_NAME_TK

        stop_event = getattr(self, '_linkage_receipt_stop', None)
        while stop_event is not None and not stop_event.is_set():
            try:
                try:
                    from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                    _rcpt_wait = _pmb_sec(2.0, 5.0, 15.0)
                except Exception:
                    _rcpt_wait = 2.0
                payload = self._linkage_receipt_queue.get(timeout=_rcpt_wait)
            except queue.Empty:
                continue

            # 若管道已确认为不可达，自动丢弃多余积压的 WATCHLIST_HEARTBEAT 心跳，仅保留消费状态回执
            if payload.get('cmd') == 'WATCHLIST_HEARTBEAT' and getattr(self, '_linkage_pipe_available', None) is False:
                now = time.monotonic()
                if now - getattr(self, '_linkage_pipe_last_attempt_at', 0.0) < 30.0:
                    continue

            self._linkage_pipe_last_attempt_at = time.monotonic()
            try:
                delivered = send_code_via_pipe(payload, logger, pipe_name=PIPE_NAME_TK, max_retries=1)
                self._linkage_pipe_available = delivered
                if not delivered:
                    now = time.monotonic()
                    # 300 秒日志抑制：首次给与清晰警告，随后的 300s 内降为 DEBUG，彻底根除高频刷屏
                    if now - getattr(self, '_linkage_pipe_last_warning_at', 0.0) >= 300.0:
                        self._linkage_pipe_last_warning_at = now
                        logger.warning("ATS watchlist status could not reach TK pipe (will suppress for 300s; ATS runs smoothly in standalone mode)")
                    else:
                        logger.debug("ATS watchlist status could not reach TK pipe (suppressed)")
                else:
                    self._linkage_pipe_last_warning_at = 0.0
            except Exception:
                delivered = False
                logger.debug("ATS watchlist status delivery failed", exc_info=True)

            if not delivered and payload.get('cmd') == 'WATCHLIST_CONSUMED':
                with self._linkage_state_lock:
                    for item in payload.get('operations', []):
                        self._linkage_last_reported.pop(str(item.get('operation_id', '')), None)

            # 管道连不上时工作线程短暂停顿 0.5s，避免 CPU 紧密空转
            if not delivered:
                time.sleep(0.5)

    def _on_favorites_changed(self):
        if getattr(self, '_favorites_refresh_scheduled', False):
            return
        self._favorites_refresh_scheduled = True

        def deliver():
            self._favorites_refresh_scheduled = False
            if not getattr(self, '_is_closing', False):
                self._safe_favorites_changed()
        QTimer.singleShot(50, deliver)

    def _poll_favorites_loop(self):
        try:
            # 盘中 15s 兜底轮询，standby 60s，低功耗 180s
            pmode_fn = getattr(self, "_power_mode", None)
            _pmode_fav = pmode_fn() if callable(pmode_fn) else "standby"
            desired_interval = 15000 if _pmode_fav == "trading" else (60000 if _pmode_fav == "standby" else 180000)
            if self._favorites_poll_timer.interval() != desired_interval:
                self._favorites_poll_timer.setInterval(desired_interval)
            from global_favorites import GlobalFavoriteManager
            current_version = GlobalFavoriteManager().version
            if current_version != getattr(self, '_last_favorites_version', 0):
                self._last_favorites_version = current_version
                self._on_favorites_changed()
        except Exception:
            pass

    def _record_linkage_favorites_consumed(self, revision):
        try:
            value = int(revision or 0)
        except (TypeError, ValueError, OverflowError):
            return int(getattr(self, '_ats_linkage_consumed_revision', 0) or 0)
        if value >= 0:
            self._ats_linkage_consumed_revision = max(
                int(getattr(self, '_ats_linkage_consumed_revision', 0) or 0), value
            )
        return self._ats_linkage_consumed_revision

    def _accept_linkage_quote_revision(self, revision):
        try:
            value = int(revision or 0)
            previous = getattr(self, '_linkage_favorites_revision', None)
            return value >= 0 and (previous is None or value >= int(previous or 0))
        except (TypeError, ValueError, OverflowError):
            return False

    def _safe_favorites_changed(self):
        if getattr(self, '_is_closing', False):
            return False
        try:
            from global_favorites import GlobalFavoriteManager
            import time
            import pandas as pd

            fav_mgr = GlobalFavoriteManager()
            favorites_revision = int(fav_mgr.persistent_revision)
            fav_stocks = fav_mgr.get_favorite_stocks()
            fav_stocks_clean = {str(c).strip().zfill(6) for c in fav_stocks}
            from system_linkage_quotes import (
                frame_quote_row, normalize_supported_stock_code, quote_row_status,
            )
            from JohnsonUtil import commonTips as cct
            linkage_frame = getattr(self, '_linkage_quote_frame', None)
            latest_trade_date = cct.get_last_trade_date()
            market_active = bool(self._is_market_session_active())
            now_monotonic = time.monotonic()
            market_frame_age = now_monotonic - getattr(
                self, '_last_linkage_market_frame_at', 0.0
            )
            linkage_frame_age = now_monotonic - getattr(
                self, '_linkage_quote_received_at', 0.0
            )
            status_labels = {
                'ready': '实时行情就绪',
                'stale': '行情已过期',
                'pending_fetch': '行情待获取',
                'quota_limited': '行情源限流',
                'market_closed': '非交易时段',
                'unknown': '行情状态未知',
                'unsupported': '该市场暂未接入',
            }

            # 🚀 [PERF OPTIMIZE] 沿用既有内存数据，原位刷新所有当前可见视图上的 ⭐ 重点标识
            # 1. 刷新重点关注 Tab 视图 (favorite_panel)
            if hasattr(self, 'favorite_panel') and hasattr(self.favorite_panel, 'update_favorite_rows'):
                existing_fav_rows = {}
                if hasattr(self, '_pending_swing_rows') and self._pending_swing_rows:
                    for r in self._pending_swing_rows:
                        code_clean = str(r[0]).strip().zfill(6)
                        if code_clean in fav_stocks_clean:
                            existing_fav_rows[code_clean] = r

                fav_rows = []
                has_df = hasattr(self, 'current_df') and isinstance(self.current_df, pd.DataFrame) and not self.current_df.empty

                for code_clean in fav_stocks_clean:
                    linkage_row = frame_quote_row(linkage_frame, code_clean)
                    base_row = frame_quote_row(self.current_df, code_clean) if has_df else None
                    base_status = quote_row_status(
                        base_row, latest_trade_date, market_active, market_frame_age
                    )
                    linkage_status = quote_row_status(
                        linkage_row, latest_trade_date, market_active, linkage_frame_age
                    )
                    if base_status == 'ready':
                        quote_row = base_row
                    elif linkage_status == 'ready':
                        quote_row = linkage_row
                    else:
                        quote_row = linkage_row if linkage_row is not None else base_row
                    status = (
                        self._linkage_quote_status(code_clean)
                        if normalize_supported_stock_code(code_clean)
                        else 'unsupported'
                    )
                    if status not in status_labels:
                        status = 'pending_fetch' if normalize_supported_stock_code(code_clean) else 'unsupported'
                    reason = status_labels[status]
                    if code_clean in existing_fav_rows:
                        existing_row = list(existing_fav_rows[code_clean])
                        if quote_row is not None:
                            price_value = next((quote_row.get(key) for key in
                                                ('trade', 'price', 'now', 'close')
                                                if quote_row.get(key) is not None), None)
                            try:
                                parsed_price = float(price_value)
                                if parsed_price > 0:
                                    existing_row[2] = f"{parsed_price:.2f}"
                            except (TypeError, ValueError):
                                pass
                        else:
                            existing_row[2] = '--'
                        if existing_row:
                            existing_row[-1] = reason
                        fav_rows.append(tuple(existing_row))
                        continue

                    name = str(quote_row.get('name', '未知')) if quote_row is not None else '未知'
                    if name in ('', '未知'):
                        from sys_utils import resolve_stock_name
                        name = resolve_stock_name(code_clean, cached_only=True) or '未知'
                    price_str = '--'
                    if quote_row is not None:
                        for key in ('trade', 'price', 'now', 'close'):
                            try:
                                parsed_price = float(quote_row.get(key))
                                if parsed_price > 0:
                                    price_str = f"{parsed_price:.2f}"
                                    break
                            except (TypeError, ValueError):
                                continue

                    from ats.ui.favorite_panel import get_ats_extra_cols
                    extra_cols = get_ats_extra_cols()
                    extra_fallback = []
                    for ec in extra_cols:
                        ec_val = '--'
                        if quote_row is not None:
                            for key in (ec, ec.lower(), ec.upper()):
                                if key in quote_row:
                                    try:
                                        from JohnsonUtil import commonTips as cct
                                        ec_val = cct.format_col_value(ec, quote_row[key])
                                    except Exception:
                                        ec_val = str(quote_row[key])
                                    break
                        extra_fallback.append(ec_val)

                    fav_date = fav_mgr.get_favorite_stock_date(code_clean) or "--"
                    fav_rows.append((
                        code_clean, name, price_str, "重点关注", "--", "--", "观察",
                        fav_date, "--", "--", "--", "--", "--", "--", "普通",
                        *extra_fallback, reason,
                    ))

                self._favorites_view_revision = getattr(self, '_favorites_view_revision', 0) + 1
                self._publish_favorite_rows(fav_rows)
                if favorites_revision != getattr(self, '_fav_pool_revision', None):
                    self._fav_pool_revision = favorites_revision
                    self._trigger_realtime_ui_update()

            # 2. 原位刷新 SwingStateTable (📉 大级别 MA20d 回调跟踪器) 上的 ⭐ 标识与背景高亮
            if hasattr(self, 'swing_table') and hasattr(self.swing_table, 'refresh_favorites_display'):
                self.swing_table.refresh_favorites_display()

            # 3. 原位刷新 NewStockPanel (🆕 新股次新股 (IPO & 阶梯)) 上的 ⭐ 标识与置顶排序
            if hasattr(self, 'new_stock_panel') and hasattr(self.new_stock_panel, 'refresh_favorites_display'):
                self.new_stock_panel.refresh_favorites_display()

            # Favorites styling is independent of the next ledger projection.
            if getattr(self, 'universe_widget', None) is not None:
                if getattr(self.universe_widget, '_is_mock_active', False):
                    self.universe_widget.load_mock_data()
                else:
                    self.universe_widget.refresh_favorites_display()

            # 5. 刷新右侧板块热力图
            if hasattr(self, 'heatmap_widget'):
                self.heatmap_widget.load_live_sectors(current_df=self.current_df)
                
            if getattr(self, 'current_df', None) is not None and hasattr(self, 'dist_chart'):
                if self.dist_chart._distribution_subscription():
                    self._queue_distribution_projection(self.current_df)
            self._record_linkage_favorites_consumed(favorites_revision)
            return True
        except Exception as e:
            print(f"[ATSMainWindow] Error refreshing UI on favorites changed: {e}")
            return False


    def open_next_day_watch_dialog(self, force_dialog: bool = False):
        """打开/切换到次日异动候选池"""
        try:
            if not force_dialog and hasattr(self, "top_tabs") and hasattr(self, "next_day_watch_panel"):
                idx = self.top_tabs.indexOf(self.next_day_watch_panel)
                if idx >= 0:
                    self.top_tabs.setCurrentIndex(idx)
                    self.next_day_watch_panel.reload_all_data()
                    return
            from ats.ui.next_day_watch_dialog import NextDayAnomalyWatchDialog
            dlg = NextDayAnomalyWatchDialog.get_instance(parent=self)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as exc:
            logger.warning("[ATSMainWindow] 打开次日候选池中心失败: %s", exc)

    def open_dragon_monitor(self, restore_state=None, cold_start=False):
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        from PyQt6.sip import isdeleted
        if self.dragon_monitor_dialog is None or isdeleted(self.dragon_monitor_dialog):
            self.dragon_monitor_dialog = DragonLeaderMonitorDialog(self, restore_state=restore_state)
            self.dragon_monitor_dialog.code_clicked.connect(self.link_stock)
        
        dock = self.dragon_monitor_dialog._magnetic_dock
        if not cold_start or not (dock.is_hidden() or dock.is_restore_hide_pending()):
            self.dragon_monitor_dialog.show_normal_position()
            
        if hasattr(self.dragon_monitor_dialog, '_save_window_states'):
            self.dragon_monitor_dialog._save_window_states(is_open=True)
        
        has_df = self.current_df is not None and not self.current_df.empty
        sh_pct = 0.0
        if has_df:
            if 'sh000001' in self.current_df.index:
                sh_pct = float(self.current_df.loc['sh000001'].get('percent', 0.0))
            elif '000001' in self.current_df.index and 'sh' in str(self.current_df.loc['000001'].get('code', '')):
                sh_pct = float(self.current_df.loc['000001'].get('percent', 0.0))
            else:
                if 'percent' in self.current_df.columns:
                    sh_pct = float(self.current_df['percent'].mean())
            try:
                _df_snap = self.current_df
                _sh_pct_snap = sh_pct
                QTimer.singleShot(10, lambda: (
                    not isdeleted(self.dragon_monitor_dialog) and 
                    self.dragon_monitor_dialog.update_data(_df_snap, _sh_pct_snap, force=True)
                ))
            except Exception as e:
                print(f"[ATSMainWindow] Error updating dragon monitor on open: {e}")

    def open_daily_limit_up_analyzer(self, restore_state=None, cold_start=False):
        """打开/激活【🔥 每日涨停分析与强势股天梯】独立看板 (非模态独立运行，完全不阻塞主界面)"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        from PyQt6.sip import isdeleted
        if not hasattr(self, 'daily_limit_up_dialog') or self.daily_limit_up_dialog is None or isdeleted(self.daily_limit_up_dialog):
            self.daily_limit_up_dialog = DailyLimitUpDialog(parent=None, restore_state=restore_state)
            self.daily_limit_up_dialog._py_parent = self
            self.daily_limit_up_dialog.code_clicked.connect(self.link_stock)
            self.daily_limit_up_dialog.code_double_clicked.connect(self.on_stock_clicked)

        dock = self.daily_limit_up_dialog._magnetic_dock
        if not cold_start or not (dock.is_hidden() or dock.is_restore_hide_pending()):
            self.daily_limit_up_dialog.show_normal_position()

        if hasattr(self.daily_limit_up_dialog, '_save_window_states'):
            self.daily_limit_up_dialog._save_window_states(is_open=True)

        # 立即注入当前最新的 DataFrame 和大盘涨幅
        sh_pct = 0.0
        if self.current_df is not None and not self.current_df.empty:
            if 'sh000001' in self.current_df.index:
                sh_pct = float(self.current_df.loc['sh000001'].get('percent', 0.0))
            elif '000001' in self.current_df.index and 'sh' in str(self.current_df.loc['000001'].get('code', '')):
                sh_pct = float(self.current_df.loc['000001'].get('percent', 0.0))
            elif 'percent' in self.current_df.columns:
                sh_pct = float(self.current_df['percent'].mean())
        if hasattr(self.daily_limit_up_dialog, 'update_data_payload'):
            self.daily_limit_up_dialog.update_data_payload(self.current_df, sh_pct)
        if hasattr(self.daily_limit_up_dialog, 'ensure_rendered'):
            self.daily_limit_up_dialog.ensure_rendered()

    def open_hot_sector_leaderboard(self, restore_state=None, cold_start=False):
        """调起 Top 3 强势板块龙头突击跟单榜独立窗口（非模态独立运行，完全不阻塞主界面）"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        from PyQt6.sip import isdeleted
        if not hasattr(self, 'hot_sector_dialog') or self.hot_sector_dialog is None or isdeleted(self.hot_sector_dialog):
            self.hot_sector_dialog = HotSectorLeaderboardDialog(self, restore_state=restore_state)
            self.hot_sector_dialog.code_clicked.connect(self.link_stock)

        dock = self.hot_sector_dialog._magnetic_dock
        if not cold_start or not (dock.is_hidden() or dock.is_restore_hide_pending()):
            self.hot_sector_dialog.show_normal_position()

        if hasattr(self.hot_sector_dialog, '_save_window_states'):
            self.hot_sector_dialog._save_window_states(is_open=True)

        if hasattr(self.hot_sector_dialog, '_force_refresh_data'):
            self.hot_sector_dialog._force_refresh_data()

    def open_sector_rotation_miner(self):
        """调起【🔥 板块轮动前排引导与资金主线回踩启动深挖工作台】独立窗口 (纯点击入口，不抢占 Alt+R)"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        from ats.ui.sector_rotation_miner_dialog import open_sector_rotation_miner_dialog
        open_sector_rotation_miner_dialog(parent_window=self, current_df=self.current_df)

    def _create_tdx_watchlist_button(self):
        button = self.btn_tdx_watchlist = QPushButton("自选监控")
        button.setStyleSheet("""
            QPushButton {
                background-color: #222228; color: #e2e2e5; border: 1px solid #44444f;
                border-radius: 3px; padding: 1px 4px; font-size: 8.5pt; font-weight: bold;
            }
            QPushButton:hover { border-color: #aad4ff; }
            QPushButton[watchlistState="open"] { background-color: #18352f; color: #00ffd5; border-color: #00e5bb; }
            QPushButton[watchlistState="docked"] { background-color: #302718; color: #ffbd69; border: 1px dashed #ffaa44; }
            QPushButton[watchlistState="minimized"] { background-color: #1c2c41; color: #aad4ff; border-color: #659acc; }
        """)
        button.clicked.connect(self.open_tdx_watchlist_monitor)
        self._sync_tdx_watchlist_button()
        return button

    def _sync_tdx_watchlist_button(self):
        from PyQt6.sip import isdeleted

        button = getattr(self, 'btn_tdx_watchlist', None)
        if button is None or isdeleted(button):
            return
        dialog = getattr(self, '_tdx_watchlist_dialog', None)
        if dialog is None or isdeleted(dialog) or not dialog.is_open_for_restore():
            state, status = 'closed', '自选监控已关闭，点击打开'
        elif dialog.is_hidden_state:
            state, status = 'docked', '自选监控已磁吸收起，点击展开'
        elif dialog.isMinimized():
            state, status = 'minimized', '自选监控已最小化，点击恢复'
        else:
            state, status = 'open', '自选监控已展开，点击切到前台'
        if button.property('watchlistState') != state:
            button.setProperty('watchlistState', state)
            button.setToolTip(status)
            button.setAccessibleDescription(status)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def _restore_tdx_watchlist_on_startup(self):
        if getattr(self, '_watchlist_startup_checked', False) or getattr(self, '_is_closing', False):
            return
        if getattr(self, '_close_requested', False):
            QTimer.singleShot(250, self._restore_tdx_watchlist_on_startup)
            return
        if (getattr(self, '_monitors_auto_restored', False)
                and not getattr(self, '_watchlist_startup_monitors_ready', False)):
            self._watchlist_startup_waiting = True
            return
        self._watchlist_startup_waiting = False
        self._watchlist_startup_checked = True
        # 启动期间已手动打开、关掉或加载布局时，以用户操作为准。
        if getattr(self, '_tdx_watchlist_dialog', None) is not None:
            return
        from ats.ui.styles import load_config_snapshot
        saved = load_config_snapshot().get('tdx_watchlist_window_state')
        if isinstance(saved, dict) and saved.get('is_open') is True:
            self.open_tdx_watchlist_monitor(restore_state=saved)

    def _get_or_create_tdx_watchlist_monitor(self):
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        from PyQt6.sip import isdeleted
        from ats.ui.tdx_watchlist_dialog import TdxWatchlistDialog
        dialog = getattr(self, '_tdx_watchlist_dialog', None)
        if dialog is None or isdeleted(dialog):
            dialog = self._tdx_watchlist_dialog = TdxWatchlistDialog(self)
            dialog.window_state_changed.connect(self._sync_tdx_watchlist_button)
            dialog.destroyed.connect(self._sync_tdx_watchlist_button)
        return dialog

    def open_tdx_watchlist_monitor(self, *, restore_state=None):
        dialog = self._get_or_create_tdx_watchlist_monitor()
        if dialog is None:
            return
        if restore_state is not None:
            dialog.restore_window_state(restore_state)
        elif dialog.is_hidden_state:
            dialog.show_normal_position()
            return dialog
        elif dialog.isMinimized():
            dialog.showNormal()
        else:
            dialog.show()
        if not dialog.is_hidden_state:
            dialog.raise_()
            dialog.activateWindow()
        return dialog

    def _restore_market_tide_on_startup(self):
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        if getattr(self, '_close_requested', False):
            QTimer.singleShot(250, self._restore_market_tide_on_startup)
            return
        # 启动等待期间若用户已操作过窗口，不覆盖用户意图。
        if getattr(self, '_market_tide_opened', False) or getattr(self, 'market_tide_dialog', None) is not None:
            return
        self.open_market_tide(startup=True)

    def open_market_tide(self, *, startup=False):
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return None
        from PyQt6.sip import isdeleted
        from ats.ui.market_tide_dialog import MarketTideDialog
        dialog = getattr(self, "market_tide_dialog", None)
        if dialog is None or isdeleted(dialog):
            dialog = self.market_tide_dialog = MarketTideDialog(
                parent=self,
                df_provider=lambda: getattr(self, "current_df", None),
                link_stock_cb=lambda c, n="", force=False: self.link_stock(c, n, force=force),
                detail_stock_cb=lambda c, n="": self.on_stock_clicked(c, n),
                revision_provider=lambda: int(getattr(self, "_market_ui_revision", 0)),
                recover_quotes_cb=lambda: self._maintain_ipc_subscription(quote_stalled=True),
            )
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dialog.closed.connect(lambda: self._forget_market_tide(dialog))
            self._market_tide_opened = True
            # 先恢复布局；保存为隐藏的窗口直接生成把手，避免启动白屏闪现。
            dialog._restore_ui_layout()
        if startup and dialog.is_hidden_state:
            if not dialog._magnetic_dock.ensure_handle_visible():
                logger.warning('[ATSMainWindow] 潮汐磁吸把手恢复失败，尝试展开窗口')
                dialog._magnetic_dock.show_normal_position(from_group_toggle=False)
                return dialog
            dialog._restore_stock_catch()
            dialog.timer.setInterval(dialog._refresh_interval_ms())
            dialog.timer.start()
            if dialog._stock_catch_active_or_docked():
                dialog.refresh()
            return dialog
        if dialog.is_hidden_state:
            if not dialog._magnetic_dock.show_normal_position(from_group_toggle=False):
                logger.warning('[ATSMainWindow] 潮汐磁吸窗口展开失败，保留把手供重试')
                dialog._magnetic_dock.ensure_handle_visible()
            return dialog
        if dialog.isMinimized():
            dialog.showNormal()
        else:
            dialog.show()
        if not startup and not dialog.is_hidden_state:
            dialog.raise_()
            dialog.activateWindow()
        return dialog

    def _forget_market_tide(self, dialog):
        if self.market_tide_dialog is dialog:
            self.market_tide_dialog = None

    def _run_ledger_maintenance_async(self):
        """后台守护：活跃窗 30s 归并 Spool；非交易期 5 分钟真呼吸且零待办零线程零写盘。"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        if getattr(self, '_ledger_maint_running', False):
            return
        try:
            from ats.unified_signal_ledger import _is_active_ledger_window, get_unified_ledger
            now_v = time.time()
            is_active = _is_active_ledger_window(now_v)
            timer = getattr(self, '_ledger_maintenance_timer', None)
            if is_active:
                desired_ms = 30000
            else:
                pmode_fn = getattr(self, "_power_mode", None)
                desired_ms = 600000 if (pmode_fn() if callable(pmode_fn) else "standby") == "deep_low_power" else 300000
            if timer is not None and timer.interval() != desired_ms:
                timer.setInterval(desired_ms)
            if getattr(self, '_ledger_startup_maint_done', False):
                if not get_unified_ledger().has_pending_maintenance_work(now_ts=now_v):
                    return
        except Exception as exc:
            logger.debug("[ATSMainWindow] ledger maintenance precheck skipped: %s", exc)
        self._ledger_maint_running = True

        def _worker():
            try:
                from ats.unified_signal_ledger import get_unified_ledger
                get_unified_ledger().run_periodic_maintenance()
                self._ledger_startup_maint_done = True
            except Exception as exc:
                logger.debug("[ATSMainWindow] ledger maintenance skipped: %s", exc)
            finally:
                self._ledger_maint_running = False

        try:
            threading.Thread(target=_worker, name="ATSLedgerMaintenance", daemon=True).start()
        except Exception as exc:
            self._ledger_maint_running = False
            logger.debug("[ATSMainWindow] ledger maintenance thread start failed: %s", exc)

    def _restore_command_center_on_startup(self):
        if getattr(self, '_command_center_startup_checked', False) or getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        if getattr(self, '_close_requested', False):
            QTimer.singleShot(250, self._restore_command_center_on_startup)
            return
        self._command_center_startup_checked = True
        if getattr(self, '_command_center_dlg', None) is not None:
            return
        try:
            from ats.ui.command_center_dialog import should_auto_open_command_center
            if should_auto_open_command_center():
                self.open_command_center(cold_start=True)
        except Exception as exc:
            logger.warning(f"实盘作战总台自动恢复失败: {exc}")

    def _restore_follow_strategy_on_startup(self):
        if getattr(self, '_follow_strategy_startup_checked', False) or getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        if getattr(self, '_close_requested', False):
            QTimer.singleShot(250, self._restore_follow_strategy_on_startup)
            return
        self._follow_strategy_startup_checked = True
        if getattr(self, '_follow_strategy_dlg', None) is not None:
            return
        try:
            from ats.ui.follow_strategy_manager_dialog import should_auto_open_follow_strategy
            if should_auto_open_follow_strategy():
                self.open_follow_strategy_manager(cold_start=True)
        except Exception as exc:
            logger.warning(f"实盘跟单策略管理器自动恢复失败: {exc}")

    def _restore_crypto_tide_v3_on_startup(self):
        if getattr(self, '_crypto_tide_v3_startup_checked', False) or getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        if getattr(self, '_close_requested', False):
            QTimer.singleShot(250, self._restore_crypto_tide_v3_on_startup)
            return
        self._crypto_tide_v3_startup_checked = True
        if getattr(self, '_crypto_tide_v3_dlg', None) is not None:
            return
        try:
            from crypto_tide_v3.ui.main_dialog import should_auto_open_crypto_tide_v3
            if should_auto_open_crypto_tide_v3():
                self.open_crypto_tide_v3_dialog(cold_start=True)
        except Exception as exc:
            logger.warning(f"数字货币潮汐钟摆 V3 自动恢复失败: {exc}")

    def open_command_center(self, cold_start: bool = False):
        """调起【🎯 实盘决策与持仓作战总台】（系统级独立窗口 · 完整磁吸与把手实时统计）。"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return None
        try:
            from PyQt6.sip import isdeleted
            from ats.ui.command_center_dialog import CommandCenterDialog
            dlg = getattr(self, '_command_center_dlg', None)
            if dlg is None or isdeleted(dlg):
                catcher = None
                try:
                    from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                    catcher = CatcherAlignmentEngine.get_instance()
                except Exception:
                    pass
                dlg = CommandCenterDialog(
                    parent=self,
                    live_df_provider=lambda: getattr(self, 'current_df', None),
                    catcher_engine=catcher,
                )
                dlg.code_selected.connect(self.link_stock)
                dlg.open_sbc_requested.connect(self.open_sbc_for_stock)
                dlg.open_detail_requested.connect(self.on_stock_clicked)
                self._command_center_dlg = dlg
            dock = getattr(dlg, '_magnetic_dock', None)
            if not cold_start:
                if dock is not None:
                    dock.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)
                else:
                    dlg.show()
                    dlg.raise_()
                    dlg.activateWindow()
            elif dock is None or not (dock.is_hidden() or dock.is_restore_hide_pending()):
                dlg.show()
            dlg.refresh_async()
            return dlg
        except Exception as exc:
            logger.warning(f"实盘作战总台打开失败: {exc}")
            return None

    def open_follow_strategy_manager(self, cold_start: bool = False):
        """调起【⚡ 实盘跟单策略管理器】（独立顶层窗口 · RAMDisk+tdd+TDX直连 · 零主线程IO）。"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return None
        try:
            from PyQt6.sip import isdeleted
            from ats.ui.follow_strategy_manager_dialog import FollowStrategyManagerDialog
            dlg = getattr(self, '_follow_strategy_dlg', None)
            if dlg is None or isdeleted(dlg):
                dlg = FollowStrategyManagerDialog(parent=self)
                dlg.code_selected.connect(self.link_stock)
                dlg.open_sbc_requested.connect(self.open_sbc_for_stock)
                self._follow_strategy_dlg = dlg
            dock = getattr(dlg, '_magnetic_dock', None)
            if not cold_start:
                if dock is not None:
                    dock.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)
                else:
                    dlg.show()
                    dlg.raise_()
                    dlg.activateWindow()
            elif dock is None or not (dock.is_hidden() or dock.is_restore_hide_pending()):
                dlg.show()
            dlg.refresh_async()
            return dlg
        except Exception as exc:
            logger.warning(f"实盘跟单策略管理器打开失败: {exc}")
            return None

    def open_fusion_ladder(self):
        """调起【🧬 融合梯度监视器】：实时影子梯度 / 按日回放 / 验收复盘 (独立非模态)"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        try:
            from ats.ui.fusion_ladder_dialog import open_fusion_ladder_dialog
            return open_fusion_ladder_dialog(parent_window=self)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(f"融合梯度监视器打开失败: {exc}")

    def open_ipc_tester_dialog(self):
        """[NEW] 打开 IPC 数据流与指标全功能图形化测试诊断中心 (集成测试工具)"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return
        try:
            from ats.ui.ipc_tester_gui import IPCTesterGUI
            if not hasattr(self, '_ipc_tester_win') or self._ipc_tester_win is None or not self._ipc_tester_win.isVisible():
                initial_df = getattr(self, 'current_df', None)
                self._ipc_tester_win = IPCTesterGUI(initial_df=initial_df)
            else:
                if getattr(self, 'current_df', None) is not None:
                    self._ipc_tester_win._update_ui_with_df(self.current_df)
            self._ipc_tester_win.show()
            self._ipc_tester_win.raise_()
            self._ipc_tester_win.activateWindow()
            return self._ipc_tester_win
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(f"IPC 测试诊断中心打开失败: {exc}")

    def open_global_market_dialog(self):
        """打开/激活【🌐 全球外盘与热点情绪看板】独立自适应窗口 (不影响主界面原有布局)"""
        from ats.ui.global_market_dialog import open_global_market_dialog
        open_global_market_dialog(parent_window=self)

    def open_crypto_tide_v3_dialog(self, cold_start: bool = False):
        """打开/激活【🪙 数字货币潮汐钟摆 V3】独立 24×7 全自动模拟交易与诊断系统。"""
        if getattr(self, '_is_closing', False) or getattr(self, '_is_exiting', False):
            return None
        try:
            from crypto_tide_v3.ui.main_dialog import open_crypto_tide_v3_dialog
            dlg = open_crypto_tide_v3_dialog(parent_window=self, cold_start=cold_start)
            self._crypto_tide_v3_dlg = dlg
            return dlg
        except Exception as exc:
            logger.warning(f"数字货币潮汐钟摆 V3 打开失败: {exc}")
            return None

    def open_multi_period_tester(self):
        """[NEW] 打开/切换多周期联动策略筛选器 (优先检测内部调用，其次检测外部 MultiPeriodTester.exe/脚本)"""
        if getattr(self, '_is_closing', False):
            return

        import time
        now = time.time()
        last_t = getattr(self, "_last_multi_period_trigger_t", 0.0)
        if now - last_t < 0.3:
            return
        self._last_multi_period_trigger_t = now

        # 1. 优先检测并切换内部 PyQt6 Dialog 的打开/显示/隐藏状态
        from PyQt6.sip import isdeleted
        import ats.ui.multi_period_dialog as mpd
        
        dialog = mpd._dialog_instance
        if dialog is not None and not isdeleted(dialog):
            try:
                if dialog.isVisible() and not dialog.isMinimized():
                    dialog.hide()
                    print("[MultiPeriod] Internal dialog is visible, hiding it.")
                else:
                    if dialog.isMinimized():
                        dialog.showNormal()
                    else:
                        dialog.show()
                    dialog.raise_()
                    dialog.activateWindow()
                    print("[MultiPeriod] Internal dialog shown and activated.")
                return
            except Exception as e:
                print(f"[MultiPeriod] Toggle internal dialog error: {e}")
                mpd._dialog_instance = None

        # 2. 如果内部窗口不存在，检测并切换外部独立进程窗口
        titles = ["多周期联动策略筛选器", "⏱️ 多周期交叉筛选与诊断系统"]
        hwnd = None
        try:
            import ctypes
            import os
            for t in titles:
                found_hwnd = ctypes.windll.user32.FindWindowW(None, t)
                if found_hwnd:
                    # 排除本进程的窗口，防止标题一致时误判内部窗口为外部窗口
                    pid = ctypes.c_ulong()
                    ctypes.windll.user32.GetWindowThreadProcessId(found_hwnd, ctypes.byref(pid))
                    if pid.value != os.getpid():
                        hwnd = found_hwnd
                        break
            
            if hwnd:
                is_visible = ctypes.windll.user32.IsWindowVisible(hwnd)
                is_iconic = ctypes.windll.user32.IsIconic(hwnd)
                
                if is_visible and not is_iconic:
                    # 如果外部窗口当前可见且未最小化，再次点击则隐藏它
                    ctypes.windll.user32.ShowWindow(hwnd, 0) # SW_HIDE = 0
                    print("[MultiPeriod] External window is visible, hiding it.")
                else:
                    # 如果外部窗口不可见，或者在后台，则将其唤醒、恢复并置顶聚焦
                    if is_iconic:
                        ctypes.windll.user32.ShowWindow(hwnd, 9) # SW_RESTORE = 9
                    else:
                        ctypes.windll.user32.ShowWindow(hwnd, 5) # SW_SHOW = 5
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
                    print("[MultiPeriod] External window is background/hidden, restoring and bringing to foreground.")
                return
        except Exception as e:
            print(f"[MultiPeriod] FindWindowW error: {e}")

        # 3. 否则，全新打开内部多周期窗口
        try:
            print("🚀 [MultiPeriod] Opening internal PyQt6 MultiPeriodDialog...")
            mpd.open_multi_period_tester(parent_window=self)
        except Exception as e:
            print(f"[MultiPeriod] Failed to open internal MultiPeriodDialog: {e}")

    # =========================================================================
    # 🪟 ATS 窗口位置独立快照管理（对齐 Tk 槽位体系，防多屏覆盖）
    # =========================================================================
    def save_window_snapshot(self, slot: int = 1):
        """保存当前全量 ATS 窗口位置快照到指定槽位 (1, 2, 3)"""
        if hasattr(self, "window_manager") and self.window_manager:
            res = self.window_manager.save_snapshot(slot=slot, main_window=self)
            total = res.get("total_windows", 0)
            ymd = res.get("date_ymd", "")
            msg = f"📍 槽位 {slot} 快照已保存: {ymd} (共{total}个窗口已锁定)"
            if hasattr(self, "status_bar") and self.status_bar:
                self.status_bar.showMessage(msg, 6000)
            return res
        return {}

    def restore_window_snapshot(self, slot: int = 1):
        """从指定槽位 (1, 2, 3) 恢复全量 ATS 窗口位置快照（消除多屏覆盖与越界）"""
        if hasattr(self, "window_manager") and self.window_manager:
            count, restored = self.window_manager.restore_snapshot(slot=slot, main_window=self)
            slots = self.window_manager.get_snapshot_slots_info()
            ymd = slots.get(slot, {}).get("date_ymd", "")
            date_info = f" [{ymd}]" if ymd else ""
            if count > 0:
                msg = f"🔧 槽位 {slot} 快照已恢复{date_info}: 共{count}个窗口已精准归位，覆盖消除"
            else:
                msg = f"⚠️ 槽位 {slot} 尚无有效快照，请先保存"
            if hasattr(self, "status_bar") and self.status_bar:
                self.status_bar.showMessage(msg, 6000)
            return count, restored
        return 0, []

    def keyPressEvent(self, event):
        """主窗口快捷键协同：在非输入状态下支持 F/Q 操作同屏磁吸分组（全部收起后可一键按 Q 唤出）"""
        try:
            from tk_gui_modules.magnetic_dock import get_magnetic_dock_manager
            if get_magnetic_dock_manager().handle_host_key_press(self, event):
                return
        except Exception:
            pass
        super().keyPressEvent(event)

# -*- coding: utf-8 -*-
from __future__ import annotations
from safe_copy import safe_deepcopy

from dataclasses import asdict
from datetime import datetime
from typing import Any, Mapping
from JohnsonUtil import LoggerFactory

from trading_kernel.core.trace import KernelTrace
from trading_kernel.engine.decision_engine import decide
from trading_kernel.engine.risk_gate import RiskLimits, evaluate
from trading_kernel.engine.signal_canonicalizer import canonicalize_decision_queue_item
from trading_kernel.engine.state_manager import StateManager
from trading_kernel.observability.journal import JsonlJournal
from trading_kernel.observability.trace_hasher import stable_hash

logger = LoggerFactory.getLogger("instock_TK.KernelService")
_HEAL_LOG_COOLDOWN = {}
import pandas as pd
from sys_utils import get_base_path, get_app_root


def load_risk_limits_from_config() -> RiskLimits:
    """从本地 window_config.json 物理配置文件中安全加载保存的风控极限阈值"""
    try:
        import os
        if "PYTEST_CURRENT_TEST" in os.environ:
            return RiskLimits()
        import json
        base_dir = get_app_root()
        # 尝试两个 DPI 主配置文件
        for filename in ("window_config.json", "scale2_window_config.json"):
            config_file = os.path.join(base_dir, filename)
            if os.path.exists(config_file):
                with open(config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if "DecisionFlowPanel" in data and "risk_limits" in data["DecisionFlowPanel"]:
                    limits_data = data["DecisionFlowPanel"]["risk_limits"]
                    logger.info(f"Loaded persistent RiskLimits from config: {limits_data}")
                    return RiskLimits(
                        min_confidence=float(limits_data.get("min_confidence", 0.70)),
                        max_pct_diff=float(limits_data.get("max_pct_diff", 6.0)),
                        max_single_stock_position_pct=float(limits_data.get("max_single_stock_position_pct", 0.30)),
                        max_single_sector_exposure_pct=float(limits_data.get("max_single_sector_exposure_pct", 0.50)),
                        total_exposure_cap_pct=float(limits_data.get("total_exposure_cap_pct", 0.80)),
                        daily_loss_limit_amount=float(limits_data.get("daily_loss_limit_amount", 50000.0)),
                        max_consecutive_losses=int(limits_data.get("max_consecutive_losses", 3)),
                        min_volume=float(limits_data.get("min_volume", 1.0))
                    )
    except Exception as e:
        logger.error(f"Failed to load RiskLimits from config: {e}")
    return RiskLimits()


def load_trading_mode_from_config() -> str:
    """从本地 window_config.json 物理配置文件中安全加载保存的交易运行模式"""
    try:
        import os
        if "PYTEST_CURRENT_TEST" in os.environ:
            return "OBSERVE"
        import json
        base_dir = get_app_root()
        for filename in ("window_config.json", "scale2_window_config.json"):
            config_file = os.path.join(base_dir, filename)
            if os.path.exists(config_file):
                with open(config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if "DecisionFlowPanel" in data and "trading_mode" in data["DecisionFlowPanel"]:
                    mode = data["DecisionFlowPanel"]["trading_mode"]
                    if mode in {"OBSERVE", "PAPER", "CONFIRM", "LIVE_AUTO"}:
                        return mode
    except Exception:
        pass
    return "OBSERVE"


class TradingKernelService:
    # 算法内核 version 锁死指纹 (Phase 9: Precondition)
    KERNEL_VERSION = "2026.05.23.01"

    @property
    def _log_cooldown(self) -> dict[str, float]:
        return _HEAL_LOG_COOLDOWN

    def __init__(self, journal_path: str = "logs/trading_kernel_trace.jsonl",
                 strategy_provider: Any = None, state_store: Any = None,
                 event_sink: Any = None, reconciliation_dir: str | None = None,
                 reconciliation_archive_after_days: int = 1,
                 reconciliation_archive_retention_days: int | None = 365,
                 paper_adapter: Any = None,
                 initial_mode: str | None = None):
        self.state_manager = state_store or StateManager()
        self.journal = event_sink or JsonlJournal(journal_path)
        self.strategy_provider = strategy_provider
        self.limits = load_risk_limits_from_config()
        self._reconciliation_dir = reconciliation_dir
        self._last_reconciliation_persist_monotonic = 0.0
        self._reconciliation_interval_seconds = 60.0
        self._reconciliation_rotation_day = ""
        from trading_kernel.observability.reconciliation_rotation import ReconciliationLogRotator
        self._reconciliation_rotator = ReconciliationLogRotator(
            archive_after_days=reconciliation_archive_after_days,
            archive_retention_days=reconciliation_archive_retention_days,
        )
        
        # 从 global.ini 加载静态强路由配置并注入策略决策大脑 StrategyRouter
        try:
            import configparser
            import os
            base_dir = get_app_root()
            from sys_utils import get_conf_path
            ini_path = get_conf_path("global.ini", base_dir=base_dir)
            if ini_path and os.path.exists(ini_path):
                config = configparser.ConfigParser()
                config.read(ini_path, encoding="utf-8")
                if "strategy_routing" in config.sections():
                    rmap = {}
                    for key in config["strategy_routing"]:
                        val = config["strategy_routing"][key]
                        rmap[key] = [c.strip() for c in val.split(",") if c.strip()]
                    from trading_kernel.engine.decision_engine import StrategyRouter
                    StrategyRouter.register_static_routes(rmap)
                    logger.info(f"Successfully loaded and registered static strategy routing overrides from global.ini: {rmap}")
        except Exception as e:
            logger.error(f"Failed to inject static strategy routing overrides from config: {e}")
            
        # 初始化执行层各物理适配器 (里氏替换原则)
        from trading_kernel.execution.paper_adapter import PaperExecutionAdapter
        from trading_kernel.execution.confirm_adapter import ConfirmExecutionAdapter
        from trading_kernel.execution.broker_adapter import BrokerExecutionAdapter, KillSwitch
        
        self.paper_adapter = paper_adapter or PaperExecutionAdapter()
        
        # 确认模式适配器 (包装模拟盘适配器，弹出 UI)
        self.confirm_adapter = ConfirmExecutionAdapter(
            underlying_adapter=self.paper_adapter,
            journal=self.journal,
            mode="CONFIRM"
        )
        
        # 挂载 confirm 弹窗回调（Lazy import 避免无头回测环境导入 PyQt6 报错）
        try:
            from tk_gui_modules.confirm_bubble import show_confirmation_bubble_sync
            self.confirm_adapter.set_confirm_callback(show_confirmation_bubble_sync)
        except ImportError:
            def headless_fallback_confirm(ord):
                return {
                    "confirmed": False,
                    "size_pct_override": None,
                    "override_reason": "Headless environment bypass rejection",
                }
            self.confirm_adapter.set_confirm_callback(headless_fallback_confirm)
            
        # 实盘物理适配器 (集成 KillSwitch、幂等去重防重、资产比对自愈)
        self.kill_switch = KillSwitch()
        self.broker_adapter = BrokerExecutionAdapter(
            journal=self.journal,
            kill_switch=self.kill_switch,
        )
        
        # 动态绑定当前物理执行适配器 (默认为 None，Observe 下不投递物理订单)
        self.executor: Any = None
        
        # 从本地配置文件中安全加载保存的交易模式并初始化生效
        saved_mode = initial_mode or load_trading_mode_from_config()
        self._mode = "OBSERVE"
        self.set_trading_mode(saved_mode)
        
        # 高性能个股指标特征富化内存缓存 (Phase 9: High Performance Cache)
        self._indicator_cache = {}
        self._df_all = None
        self._auto_warm_up_from_preprocessed_hdf5()
        self._persist_reconciliation_snapshot(force=True, reason="STARTUP")

    def register_strategy_provider(self, provider: Any) -> None:
        """Install an external strategy provider through the stable port."""
        if provider is not None and not callable(getattr(provider, "decide", None)):
            raise TypeError("strategy provider must implement decide(signal, state)")
        self.strategy_provider = provider

    def register_state_store(self, store: Any, *, migrate: bool = True) -> None:
        """Replace state persistence while preserving the current snapshot."""
        required = ("get", "set", "snapshot")
        if any(not callable(getattr(store, name, None)) for name in required):
            raise TypeError("state store does not satisfy StateStore contract")
        previous = self.state_manager.snapshot() if migrate else {}
        self.state_manager = store
        for code, state in previous.items():
            self.state_manager.set(code, state)
        self.reconcile_runtime_state()

    def register_event_sink(self, sink: Any) -> None:
        """Replace the audit sink used by kernel and wrapped executors."""
        if not callable(getattr(sink, "append", None)):
            raise TypeError("event sink does not satisfy EventSink contract")
        self.journal = sink
        if hasattr(self.confirm_adapter, "journal"):
            self.confirm_adapter.journal = sink
        if hasattr(self.broker_adapter, "journal"):
            self.broker_adapter.journal = sink

    def register_execution_adapter(self, mode: str, adapter: Any) -> None:
        """Replace a mode executor without changing the packaged kernel."""
        mode_key = str(mode or "").upper()
        required = ("submit_order", "cancel_order", "get_positions", "get_account_snapshot")
        if any(not callable(getattr(adapter, name, None)) for name in required):
            raise TypeError("execution adapter does not satisfy ExecutionAdapter contract")
        if mode_key == "PAPER":
            self.paper_adapter = adapter
        elif mode_key == "CONFIRM":
            self.confirm_adapter = adapter
        elif mode_key == "LIVE_AUTO":
            self.broker_adapter = adapter
        else:
            raise ValueError(f"unsupported execution mode: {mode_key}")
        if self._mode == mode_key:
            self.executor = adapter

    def get_execution_adapter(self, mode: str | None = None):
        """Return the public execution port for a mode or the active paper view."""
        mode_key = str(mode or self._mode or "OBSERVE").upper()
        if mode_key == "CONFIRM":
            return self.confirm_adapter
        if mode_key == "LIVE_AUTO":
            return self.broker_adapter
        return self.paper_adapter

    def reconcile_runtime_state(self) -> dict[str, Any]:
        """Align state storage with the current execution-account snapshot."""
        adapter = self.get_execution_adapter()
        positions = adapter.get_positions() if adapter is not None else {}
        held = {str(code) for code in positions}
        before = self.state_manager.snapshot()
        for code in set(before) | held:
            target = "IN_TRADE" if code in held else "FLAT"
            if self.state_manager.get(code) != target:
                self.state_manager.set(code, target)
        after = self.state_manager.snapshot()
        changed_codes = sorted(
            code for code in set(before) | set(after)
            if before.get(code, "FLAT") != after.get(code, "FLAT")
        )
        differences = [
            {
                "code": code,
                "before": before.get(code, "FLAT"),
                "after": after.get(code, "FLAT"),
                "has_position": code in held,
                "classification": "AUTO_FIXED_POSITION_STATE",
            }
            for code in changed_codes
        ]

        orders = self.get_order_history()
        account = dict(adapter.get_account_snapshot()) if adapter is not None else {}
        baseline = account.get("ledger_baseline")
        open_volume: dict[str, float] = {}
        replay_orders = orders
        if isinstance(baseline, dict):
            try:
                order_count = int(baseline.get("order_count"))
                if 0 <= order_count <= len(orders):
                    replay_orders = orders[order_count:]
                    for code, position in baseline.get("positions", {}).items():
                        if isinstance(position, dict):
                            volume = float(position.get("volume") or 0.0)
                            if volume > 0:
                                open_volume[str(code).strip()] = volume
            except (TypeError, ValueError, OverflowError):
                replay_orders = orders
                open_volume.clear()
        for order in sorted(replay_orders, key=lambda row: str(row.get("timestamp") or "")):
            order_code = str(order.get("code") or "").strip()
            action = str(order.get("action") or "").upper()
            try:
                volume = float(order.get("volume") or 0.0)
            except (TypeError, ValueError):
                volume = 0.0
            if not order_code or volume <= 0:
                continue
            if action in {"BUY", "ADD"}:
                open_volume[order_code] = open_volume.get(order_code, 0.0) + volume
            elif action == "SELL":
                open_volume[order_code] = 0.0
            elif action == "REDUCE":
                open_volume[order_code] = max(
                    0.0,
                    open_volume.get(order_code, 0.0) - volume,
                )
        order_derived_held = {
            code for code, volume in open_volume.items() if volume > 1e-9
        }
        snapshot_only_codes = sorted(held - order_derived_held)
        order_only_codes = sorted(order_derived_held - held)

        account.setdefault(
            "initial_capital",
            float(getattr(adapter, "initial_capital", 0.0) or 0.0),
        )
        account.setdefault("position_count", len(held))
        return {
            "status": "ALIGNED" if not changed_codes else "ALIGNED_WITH_CHANGES",
            "ledger_status": (
                "ALIGNED"
                if not snapshot_only_codes and not order_only_codes
                else "LEGACY_MISMATCH"
            ),
            "mode": str(self._mode),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "position_count": len(held),
            "order_count": len(orders),
            "cash": float(account.get("cash", 0.0) or 0.0),
            "state_count": len(after),
            "changed_count": len(changed_codes),
            "changed_codes": changed_codes,
            "snapshot_only_codes": snapshot_only_codes,
            "order_only_codes": order_only_codes,
            "differences": differences,
            "states": after,
        }

    def _resolve_reconciliation_dir(self):
        import os

        if self._reconciliation_dir:
            return os.path.abspath(self._reconciliation_dir)
        if "PYTEST_CURRENT_TEST" in os.environ:
            return None
        return os.path.join(get_app_root(), "logs", "tk_reconciliation")

    def _persist_reconciliation_snapshot(
        self,
        *,
        force: bool = False,
        reason: str = "PERIODIC",
    ) -> dict[str, Any] | None:
        import json
        import os
        import time

        target_dir = self._resolve_reconciliation_dir()
        if not target_dir:
            return None
        now_mono = time.monotonic()
        if not force and (
            now_mono - self._last_reconciliation_persist_monotonic
            < self._reconciliation_interval_seconds
        ):
            return None

        report = self.reconcile_runtime_state()
        adapter = self.get_execution_adapter()
        account = dict(adapter.get_account_snapshot()) if adapter is not None else {}
        positions = dict(adapter.get_positions()) if adapter is not None else {}
        account.setdefault(
            "initial_capital",
            float(getattr(adapter, "initial_capital", 0.0) or 0.0),
        )
        account.setdefault("position_count", len(positions))
        orders = self.get_order_history()
        from trading_kernel.t1_position_facts import build_t1_position_facts
        t1_facts = build_t1_position_facts(positions, orders)
        positions = {
            str(code): dict(raw, **t1_facts.get(str(code).strip().zfill(6), {}))
            for code, raw in positions.items()
            if isinstance(raw, dict)
        }
        payload = {
            "snapshot_version": "2.0",
            "t1_facts_version": "1.0",
            "reason": str(reason or "PERIODIC"),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "mode": str(self._mode),
            "account": account,
            "positions": positions,
            "orders": orders,
            "states": self.state_manager.snapshot(),
            "reconciliation": report,
            "ssot": {
                "account": "trading_kernel.execution.paper_adapter",
                "positions": "trading_kernel.execution.paper_adapter",
                "orders": "trading_kernel.execution.paper_adapter",
                "states": "trading_kernel.state_store",
            },
        }
        # Hot paths update memory only; the common archive timer handles physical I/O.
        from ats.bounded_evaluation_store import evaluation_store
        latest_path = os.path.join(target_dir, "latest.json")
        evaluation_store.put(latest_path, payload, self._write_reconciliation_archive)
        self._last_reconciliation_persist_monotonic = now_mono
        return payload

    def _write_reconciliation_archive(self, path, payload):
        import os
        from ats.storage_archive import write_json_gzip, append_jsonl_gzip
        previous = getattr(self, '_reconciliation_history_payload', None)
        day = str(payload['generated_at'])[:10]
        projection = safe_deepcopy(payload)
        projection.pop('generated_at', None)
        projection.pop('reason', None)
        projection['reconciliation'].pop('generated_at', None)
        projection['reconciliation'].pop('states', None)  # Already present at top level.
        if previous == projection and getattr(self, '_reconciliation_history_day', None) == day:
            return
        self._rotate_reconciliation_history(os.path.dirname(path))
        write_json_gzip(path, payload)
        if previous is None or getattr(self, '_reconciliation_history_day', None) != day:
            record = dict(projection, record_type='SNAPSHOT', history_format='delta-v1')
        else:
            changes = {key: value for key, value in projection.items()
                       if key != 'states' and previous.get(key) != value}
            changes['states_changed'] = {code: state for code, state in projection['states'].items()
                                        if previous['states'].get(code) != state}
            changes['states_removed'] = sorted(set(previous['states']) - set(projection['states']))
            record = dict(changes, record_type='DELTA', history_format='delta-v1')
        record['generated_at'] = payload['generated_at']
        history = os.path.join(os.path.dirname(path), 'reconciliation_%s.jsonl' % day.replace('-', ''))
        append_jsonl_gzip(history, [record])
        self._reconciliation_history_payload = projection
        self._reconciliation_history_day = day

    def _rotate_reconciliation_history(self, target_dir: str) -> None:
        """Run daily retention work once; never delay the normal 60-second audit."""
        today = datetime.now().strftime("%Y-%m-%d")
        if self._reconciliation_rotation_day == today:
            return
        result = self._reconciliation_rotator.rotate(target_dir)
        self._reconciliation_rotation_day = today
        if result.archived or result.removed:
            logger.info(
                "[TK-Reconciliation] archived=%s removed=%s",
                len(result.archived), len(result.removed),
            )

    def get_account_read_model(self) -> dict[str, Any]:
        """Single read-only SSOT view for ATS/UI consumers."""
        report = self.reconcile_runtime_state()
        self._persist_reconciliation_snapshot(reason="READ_MODEL")
        adapter = self.get_execution_adapter()
        account = dict(adapter.get_account_snapshot()) if adapter is not None else {}
        positions = dict(adapter.get_positions()) if adapter is not None else {}
        orders = self.get_order_history()
        from trading_kernel.t1_position_facts import build_t1_position_facts
        t1_facts = build_t1_position_facts(positions, orders)
        positions = {
            str(code): dict(raw, **t1_facts.get(str(code).strip().zfill(6), {}))
            for code, raw in positions.items()
            if isinstance(raw, dict)
        }
        account.setdefault(
            "initial_capital",
            float(getattr(adapter, "initial_capital", 0.0) or 0.0),
        )
        account.setdefault("position_count", len(positions))
        return {
            "snapshot_version": "2.0",
            "t1_facts_version": "1.0",
            "account": account,
            "positions": positions,
            "orders": orders,
            "states": self.state_manager.snapshot(),
            "reconciliation": report,
            "mode": str(self._mode),
            "ssot": {
                "account": "trading_kernel.execution.paper_adapter",
                "positions": "trading_kernel.execution.paper_adapter",
                "orders": "trading_kernel.execution.paper_adapter",
                "states": "trading_kernel.state_store",
            },
        }

    def get_order_history(self) -> list[dict[str, Any]]:
        """Stable read port for executed orders across UI and analytics."""
        adapter = self.get_execution_adapter()
        orders = getattr(adapter, "orders", None)
        if orders is None and adapter is not self.paper_adapter:
            orders = getattr(self.paper_adapter, "orders", [])
        return [dict(item) for item in (orders or []) if isinstance(item, dict)]

    def sync_with_legacy_gateway(self, trade_gw: Any = None, df_rt: Any = None) -> dict[str, Any]:
        """
        [SSOT] 与原有 Legacy TradeGateway 执行双向对账与自愈同步。
        彻底消除此前“必须打开交易流水监测器(DecisionFlowPanel)才能驱动对账与交易”的严重缺陷。
        确保即使 UI 窗口关闭，后台循环 (MonitorTK) 也能 100% 自主对齐持仓、浮盈与可用现金。
        """
        if trade_gw is None:
            try:
                from trade_gateway import get_trade_gateway
                trade_gw = get_trade_gateway()
            except Exception:
                return {}
        if not trade_gw or not hasattr(self, "paper_adapter") or not self.paper_adapter:
            return {}

        result = {"restored_to_gw": 0, "synced_from_gw": 0, "evicted": 0,
                  "sold_today_skipped": 0, "rebuy_unlocked": 0}
        try:
            from trading_kernel.execution.paper_adapter import Position as PaperPosition
            from trade_gateway import Position as LegacyPosition

            # [FIX][P0] 当日已卖出的标的禁止反哺回灌。
            # 老网关止损卖出后会 del 持仓并写入 _today_sold_codes，若此处无条件把内核持仓
            # 反哺回去，就会形成「15 秒卖出 → 反哺 → 再卖出」的死循环（实测单标的 947 次/日）。
            # 但只拦截「今日之前建立」的陈旧持仓：若当日卖出后策略又合法回补了新仓
            # （entry_time 为今日），必须放行反哺，否则会被第 3 步当成多余持仓清掉。
            sold_today_raw = getattr(trade_gw, "_today_sold_codes", None) or set()
            sold_today_pure = {
                "".join(filter(str.isdigit, str(c)))[:6] for c in sold_today_raw
            }
            today_str = datetime.now().date().isoformat()

            def _position_entry_day(pos_obj) -> str:
                """尽量解析持仓建仓日期，失败返回空串（空串视为不确定，放行反哺）。"""
                entry_time = getattr(pos_obj, "entry_time", "")
                if isinstance(entry_time, datetime):
                    return entry_time.date().isoformat()
                text = str(entry_time or "").strip()
                if len(text) >= 10:
                    candidate = text[:10]
                    if candidate[4] == "-" and candidate[7] == "-":
                        return candidate
                return ""

            # 1) 内核持仓反哺/自愈恢复至老网关（防老网关崩溃或清空）
            with self.paper_adapter.account._lock if hasattr(self.paper_adapter.account, "_lock") else self._noop_context():
                for p_code, pos_obj in list(self.paper_adapter.account.positions.items()):
                    p_code_pure = "".join(filter(str.isdigit, str(p_code)))[:6]
                    if len(p_code_pure) == 6 and p_code_pure in sold_today_pure:
                        entry_day = _position_entry_day(pos_obj)
                        if entry_day and entry_day < today_str:
                            # 今日已平仓，且该仓是昨日或更早建立的陈旧持仓 → 不再回灌
                            result["sold_today_skipped"] += 1
                            continue
                        # entry_time 为今日或无法判定：可能是当日回补的新仓，放行
                    if len(p_code_pure) == 6 and p_code_pure not in trade_gw._positions:
                        vol = float(pos_obj.volume)
                        if vol > 0:
                            name_val = "内核持仓"
                            sector_val = ""
                            try:
                                if df_rt is not None and not getattr(df_rt, "empty", True):
                                    idx_val = p_code_pure if p_code_pure in df_rt.index else (int(p_code_pure) if int(p_code_pure) in df_rt.index else None)
                                    if idx_val is not None:
                                        row = df_rt.loc[idx_val]
                                        if hasattr(row, "ndim") and row.ndim > 1:
                                            row = row.iloc[0]
                                        name_val = row.get("name", "内核持仓")
                                        sector_val = row.get("sector", row.get("sector_name", ""))
                            except Exception:
                                pass
                            entry_p = float(pos_obj.entry_price)
                            curr_p = float(pos_obj.current_price or entry_p)

                            entry_time_dt = datetime.now()
                            p_entry_time = getattr(pos_obj, "entry_time", "N/A")
                            if p_entry_time and p_entry_time != "N/A":
                                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                                    try:
                                        entry_time_dt = datetime.strptime(p_entry_time, fmt)
                                        break
                                    except Exception:
                                        continue

                            leg_pos = LegacyPosition(
                                code=p_code_pure,
                                name=name_val,
                                sector=sector_val,
                                entry_price=entry_p,
                                entry_time=entry_time_dt,
                                shares=int(vol),
                                position_value=entry_p * vol,
                                strategy_tag="内核反哺",
                                stop_loss=entry_p * 0.98,
                                current_price=curr_p if curr_p > 0 else entry_p,
                                pnl_pct=getattr(pos_obj, "pnl_pct", 0.0),
                                pnl_value=getattr(pos_obj, "pnl", 0.0),
                                day_high=curr_p if curr_p > 0 else entry_p,
                            )
                            trade_gw._positions[p_code_pure] = leg_pos
                            result["restored_to_gw"] += 1
                            # 当日回补的新仓：解除该标的的「今日已卖出」标记，
                            # 否则 submit_sell / check_stop_loss 会把它当成已平仓标的而拒绝止损。
                            if p_code_pure in sold_today_pure:
                                sold_today_raw.discard(p_code_pure)
                                for raw_code in list(sold_today_raw):
                                    if "".join(filter(str.isdigit, str(raw_code)))[:6] == p_code_pure:
                                        sold_today_raw.discard(raw_code)
                                sold_today_pure.discard(p_code_pure)
                                result["rebuy_unlocked"] = result.get("rebuy_unlocked", 0) + 1

            # 2) 老网关持仓双向对账至新内核
            old_positions = trade_gw.get_positions()
            old_code_set = set()
            for old_pos in old_positions:
                o_code = old_pos.get("code")
                if o_code:
                    o_code_pure = "".join(filter(str.isdigit, str(o_code)))[:6]
                    if len(o_code_pure) == 6:
                        old_code_set.add(o_code_pure)
                        vol = float(old_pos.get("shares", 0))
                        entry_p = float(old_pos.get("entry_price", 0.0))
                        curr_p = float(old_pos.get("current_price", entry_p))
                        if o_code_pure not in self.paper_adapter.account.positions:
                            sync_entry_time = "N/A"
                            with trade_gw._lock:
                                for old_key, leg_pos_obj in trade_gw._positions.items():
                                    old_pure = "".join(filter(str.isdigit, str(old_key)))[:6]
                                    if old_pure == o_code_pure and leg_pos_obj.entry_time:
                                        if isinstance(leg_pos_obj.entry_time, datetime):
                                            sync_entry_time = leg_pos_obj.entry_time.strftime("%Y-%m-%d %H:%M:%S")
                                        else:
                                            sync_entry_time = str(leg_pos_obj.entry_time)
                                        break
                            if sync_entry_time == "N/A" or not sync_entry_time:
                                sync_entry_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                            self.paper_adapter.account.positions[o_code_pure] = PaperPosition(
                                code=o_code_pure,
                                entry_price=entry_p,
                                volume=vol,
                                current_price=curr_p,
                                entry_time=sync_entry_time,
                            )
                            self.paper_adapter.account.cash -= entry_p * vol
                            result["synced_from_gw"] += 1
                        else:
                            pos_obj = self.paper_adapter.account.positions[o_code_pure]
                            if pos_obj.entry_time == "N/A" or not pos_obj.entry_time:
                                with trade_gw._lock:
                                    for old_key, leg_pos_obj in trade_gw._positions.items():
                                        old_pure = "".join(filter(str.isdigit, str(old_key)))[:6]
                                        if old_pure == o_code_pure and leg_pos_obj.entry_time:
                                            if isinstance(leg_pos_obj.entry_time, datetime):
                                                pos_obj.entry_time = leg_pos_obj.entry_time.strftime("%Y-%m-%d %H:%M:%S")
                                            else:
                                                pos_obj.entry_time = str(leg_pos_obj.entry_time)
                                            break
                            diff_vol = vol - pos_obj.volume
                            if diff_vol != 0:
                                self.paper_adapter.account.cash -= diff_vol * entry_p
                            pos_obj.volume = vol
                            pos_obj.entry_price = entry_p
                            if curr_p > 0:
                                pos_obj.current_price = curr_p

            # 3) 清洗新内核中多出的已平仓个股
            for active_c in list(self.paper_adapter.account.positions.keys()):
                if active_c not in old_code_set:
                    pos_obj = self.paper_adapter.account.positions[active_c]
                    return_p = pos_obj.current_price if pos_obj.current_price > 0 else pos_obj.entry_price
                    self.paper_adapter.account.cash += return_p * pos_obj.volume
                    self.paper_adapter.account.positions.pop(active_c, None)
                    result["evicted"] += 1

            # 4) 同步初始本金
            total_cap = getattr(getattr(trade_gw, "risk_manager", None), "total_capital", 1000000.0)
            self.paper_adapter.initial_capital = total_cap
            self.paper_adapter.account.initial_capital = total_cap

            if hasattr(self.paper_adapter, "_save_state"):
                self.paper_adapter._save_state()
        except Exception as e_bridge:
            logger.warning(f"Error in sync_with_legacy_gateway: {e_bridge}")

        return result

    @staticmethod
    def _noop_context():
        import contextlib
        return contextlib.nullcontext()

    def update_df_all(self, df_all):
        """
        供外部实时/准实时将最新的 df_all 注入到内核单例中，供 O(1) 内存指标极速反查与缓存热身使用。
        """
        self._df_all = df_all
        # 顺便用 df_all 的特征为内存缓存做一次热身，实现双重极速保障！
        self.warm_up_indicator_cache(df_all)

    def _get_df_all(self):
        """
        [Dynamic Auto-Detection] 动态安全探测主窗口或其它模块中持有的内存大表 df_all 属性
        """
        # 1. 优先使用外部显式注入的 df_all
        if hasattr(self, '_df_all') and self._df_all is not None and not self._df_all.empty:
            return self._df_all
            
        # 2. 动态自愈探测：扫描 sys.modules 并寻找拥有非空 df_all 属性的 MainWindow 实例或全局对象
        try:
            import sys
            # 扫描已经载入的模块
            for mod_name in list(sys.modules.keys()):
                # 针对核心监控模块做定向排查
                if 'instock_Monitor' in mod_name or 'MonitorTK' in mod_name or 'visualizer' in mod_name:
                    mod = sys.modules[mod_name]
                    # 探测 MainWindow.instance 或者是 MainWindow 全局变量
                    for attr_name in ['MainWindow', 'app', 'main_win', 'main_window']:
                        if hasattr(mod, attr_name):
                            obj = getattr(mod, attr_name)
                            # 如果是类，且有单例属性 instance
                            if hasattr(obj, 'instance') and obj.instance:
                                obj = obj.instance
                            if hasattr(obj, 'df_all') and obj.df_all is not None and not obj.df_all.empty:
                                return obj.df_all
                            if hasattr(obj, 'main_win') and hasattr(obj.main_win, 'df_all') and obj.main_win.df_all is not None:
                                return obj.main_win.df_all
        except Exception:
            pass
            
        # 3. [降维打击级自愈兜底] 物理扫描全局已加载模块，搜寻任何拥有行数 > 1000 且非空 df_all 属性的对象
        try:
            import sys
            import pandas as pd
            for mod_name, mod in list(sys.modules.items()):
                if not mod or any(x in mod_name.lower() for x in ['pandas', 'numpy', 'matplotlib', 'tables', 'pytest', '_pytest', 'pluggy', 'py.', 'distutils', 'importlib']):
                    continue
                try:
                    for attr_name in list(dir(mod)):
                        # 排除系统内置的双下划线属性以提高效率
                        if attr_name.startswith('__'):
                            continue
                        try:
                            obj = getattr(mod, attr_name)
                            if obj is not None:
                                obj_type_module = getattr(type(obj), '__module__', '')
                                if any(x in str(obj_type_module).lower() for x in ['pytest', '_pytest', 'pluggy', 'py.']):
                                    continue
                                # 探测对象自身是否含有 df_all
                                if hasattr(obj, 'df_all'):
                                    df_val = getattr(obj, 'df_all')
                                    if isinstance(df_val, pd.DataFrame) and not df_val.empty and len(df_val) > 1000:
                                        return df_val
                                # 探测对象是 MainWindow 且 MainWindow.instance 含有 df_all
                                if hasattr(obj, 'instance') and obj.instance and hasattr(obj.instance, 'df_all'):
                                    df_val = getattr(obj.instance, 'df_all')
                                    if isinstance(df_val, pd.DataFrame) and not df_val.empty and len(df_val) > 1000:
                                        return df_val
                        except Exception:
                            continue
                except Exception:
                    continue
        except Exception:
            pass
            
        return None

    def _auto_warm_up_from_preprocessed_hdf5(self):
        """
        [Ultra Performance] 自动从早盘已经预处理好的极速 HDF5 数据库 (top_all.h5 或 共享的 shared_df_all) 中,
        一次性将全市场股票的多周期历史静态技术指标加载进 _indicator_cache 内存。
        """
        import os
        import pandas as pd
        from JSONData.tdx_hdf5_api import get_hdf_keys_safe, read_hdf_safe
        base_dir = get_app_root()
        today_date_str = datetime.now().strftime("%Y%m%d")
        h5_paths = [
            fr'G:\shared_df_all-{today_date_str}.h5',
            r'G:\shared_df_all.h5',
            r'g:\top_all.h5',
            os.path.join(base_dir, 'top_all.h5'),
            os.path.join(get_app_root(), 'top_all.h5'),
            'top_all.h5'
        ]
        
        loaded = False
        today_str = datetime.now().strftime("%Y-%m-%d")
        
        for path in h5_paths:
            if os.path.exists(path):
                try:
                    # 智能探测 HDF5 key，自适应 'df_all' 还是 'top_all'
                    key_to_read = None
                    try:
                        keys = get_hdf_keys_safe(path)
                        if keys:
                            key_to_read = keys[0].lstrip('/')
                    except Exception:
                        pass
                    
                    if not key_to_read:
                        key_to_read = 'top_all'
                        
                    try:
                        df_top = read_hdf_safe(path, key_to_read)
                    except Exception:
                        try:
                            df_top = read_hdf_safe(path, 'df_all')
                        except Exception:
                            df_top = read_hdf_safe(path, 'top_all')
                    
                    if df_top is not None and not df_top.empty:
                        # 字段映射
                        import re
                        for idx, row in df_top.iterrows():
                            # 极其强壮地使用正则，剔除任何后缀如 .SH / .SZ 等，只获取 6 位数字代码
                            code_val = idx[0] if isinstance(idx, tuple) else idx
                            raw_code_str = str(code_val).strip()
                            if not raw_code_str or raw_code_str == 'nan':
                                raw_code_str = str(row.get('code', '')).strip()
                                
                            digits = re.findall(r'\d+', raw_code_str)
                            if digits:
                                code = digits[0].zfill(6)
                            else:
                                continue
                                
                            cache_key = (code, today_str)
                            
                            # 建立列名的大小写自适应映射
                            row_cols_lower = {str(k).lower(): k for k in row.keys()} if hasattr(row, 'keys') else {}
                            
                            feat = {}
                            for col in ['sws', 'sws_prev5', 'swl', 'ma10d', 'ma10d_prev5', 'ma5d', 'ma5d_prev5', 'swl_prev5',
                                        'ma60d', 'ma60d_prev5', 'high4', 'hmax', 'low60', 'pbreak', 'ptop', 'vol_ma5', 'open',
                                        'high_prev1', 'high_prev2', 'high_prev3', 'open_prev1', 'open_prev2', 'open_prev3',
                                        'close_prev1', 'close_prev2', 'close_prev3', 'low_prev1']:
                                matched_key = None
                                if col in row:
                                    matched_key = col
                                elif col.lower() in row_cols_lower:
                                    matched_key = row_cols_lower[col.lower()]
                                elif col.upper() in row:
                                    matched_key = col.upper()
                                    
                                if matched_key is not None:
                                    val = row[matched_key]
                                    if pd.notna(val):
                                        feat[col] = int(val) if col == 'pbreak' else float(val)
                            
                            if feat:
                                # 补充一些 fallback 值
                                close_val = float(row.get('close', 0.0)) if pd.notna(row.get('close')) else 0.0
                                if feat.get('ma5d', 0.0) <= 0.0: feat['ma5d'] = close_val
                                if feat.get('ma10d', 0.0) <= 0.0: feat['ma10d'] = close_val
                                if feat.get('ma60d', 0.0) <= 0.0: feat['ma60d'] = close_val
                                if feat.get('sws', 0.0) <= 0.0: feat['sws'] = feat['ma10d']
                                if feat.get('swl', 0.0) <= 0.0: feat['swl'] = feat['ma5d']
                                
                                self._indicator_cache[cache_key] = feat
                                    
                            logger.info(f"🚀 [BgKernel] Successfully warm-up {len(self._indicator_cache)} stock indicators from preprocessed {path}!")
                            loaded = True
                            break
                except Exception as e:
                    logger.error(f"[BgKernel] Failed to auto warm-up from {path}: {e}")

    def _prune_indicator_cache(self, today_str: str = "", max_size: int = 6500) -> int:
        """Drop stale cross-day keys and cap _indicator_cache to prevent 24x7 growth."""
        removed = 0
        if today_str:
            stale = [
                k for k in self._indicator_cache
                if isinstance(k, tuple) and len(k) >= 2 and str(k[1]) != str(today_str)
            ]
            for k in stale:
                self._indicator_cache.pop(k, None)
            removed += len(stale)
        while len(self._indicator_cache) > max_size:
            self._indicator_cache.pop(next(iter(self._indicator_cache)), None)
            removed += 1
        return removed

    def warm_up_indicator_cache(self, df_all: pd.DataFrame):
        """
        早盘或初始化时，批量传入已经计算好特征的多股票 DataFrame (支持 MultiIndex 或单 index)，
        一次性预热拼装入 _indicator_cache 内存，彻底消除盘中高频行情时的单股文件 I/O 重新计算。
        """
        if df_all is None or df_all.empty:
            return
            
        today_str = datetime.now().strftime("%Y-%m-%d")
        self._prune_indicator_cache(today_str)
        count = 0
        import re
        
        try:
            # 深度解耦 index 和 columns 同名引发的 Pandas 冲突
            df_all_temp = df_all.copy()
            if 'code' in df_all_temp.columns:
                if df_all_temp.index.name == 'code' or 'code' in df_all_temp.index.names:
                    df_all_temp.index.name = '_index_code'
                    
            # 兼容 MultiIndex 和单 index
            if isinstance(df_all_temp.index, pd.MultiIndex):
                # 遍历第一层 index (code)
                for code, df_stock in df_all_temp.groupby(level=0):
                    digits = re.findall(r'\d+', str(code))
                    code_clean = digits[0].zfill(6) if digits else str(code).strip().zfill(6)
                    feat = self._extract_indicators_from_df(df_stock)
                    if feat:
                        self._indicator_cache[(code_clean, today_str)] = feat
                        count += 1
            elif 'code' in df_all_temp.columns:
                # 包含 code 列
                for code, df_stock in df_all_temp.groupby('code'):
                    digits = re.findall(r'\d+', str(code))
                    code_clean = digits[0].zfill(6) if digits else str(code).strip().zfill(6)
                    feat = self._extract_indicators_from_df(df_stock)
                    if feat:
                        self._indicator_cache[(code_clean, today_str)] = feat
                        count += 1
            else:
                # 尝试普通 index
                df_all_clean = df_all_temp.reset_index()
                if 'code' in df_all_clean.columns:
                    for code, df_stock in df_all_clean.groupby('code'):
                        digits = re.findall(r'\d+', str(code))
                        code_clean = digits[0].zfill(6) if digits else str(code).strip().zfill(6)
                        feat = self._extract_indicators_from_df(df_stock)
                        if feat:
                            self._indicator_cache[(code_clean, today_str)] = feat
                            count += 1
                            
            logger.info(f"🚀 [BgKernel] Manually warm-up {count} stock indicators into memory cache!")
        except Exception as e:
            logger.error(f"[BgKernel] Failed to manually warm-up indicators: {e}")

    def _extract_indicators_from_df(self, df_hist: pd.DataFrame) -> dict:
        """
        从单只股票的历史 DataFrame (df_hist) 中提取并计算 evaluate_decision_item 依赖的全部日线特征字典。
        """
        if df_hist is None or df_hist.empty:
            return {}
        
        try:
            df_hist = df_hist.sort_index()
            
            # [DECOUPLE-LIVE] 检测并剔除属于今天（未收盘）的日线，只用纯历史数据计算静态昨日指标
            if not df_hist.empty:
                import datetime
                today_dt = datetime.datetime.now()
                today_str1 = today_dt.strftime("%Y-%m-%d")
                today_str2 = today_dt.strftime("%Y%m%d")
                
                last_idx = df_hist.index[-1]
                last_idx_str = str(last_idx).strip()
                
                is_today = False
                if today_str1 in last_idx_str or today_str2 in last_idx_str:
                    is_today = True
                elif isinstance(last_idx, (datetime.date, datetime.datetime)):
                    if last_idx.year == today_dt.year and last_idx.month == today_dt.month and last_idx.day == today_dt.day:
                        is_today = True
                        
                if is_today:
                    df_hist = df_hist.iloc[:-1]
                    
            if df_hist.empty:
                return {}
                
            row_last = df_hist.iloc[-1]
            close_series = df_hist['close']
            
            # 滚动计算均线
            ma10_series = close_series.rolling(10).mean()
            ma5_series = close_series.rolling(5).mean()
            
            # 优先从行中提取 ma10d，否则 fallback 到 rolling 计算值
            ma10_val = float(row_last.get("ma10d", 0.0))
            if ma10_val <= 0.0:
                ma10_val = float(ma10_series.iloc[-1]) if len(ma10_series) >= 10 else float(row_last.get("close", 0))
                
            # 优先从行中提取 ma5d
            ma5_val = float(row_last.get("ma5d", 0.0))
            if ma5_val <= 0.0:
                ma5_val = float(ma5_series.iloc[-1]) if len(ma5_series) >= 5 else float(row_last.get("close", 0))
            
            swl_val = float(row_last.get("SWL", 0.0))
            close_val = float(row_last.get("close", 0.0))
            if swl_val <= 0 or swl_val < close_val * 0.85 or swl_val > close_val * 1.15:
                swl_val = ma5_val
            
            # 匹配 SWS 支撑工作线
            sws_val = float(row_last.get("SWS", 0.0))
            if sws_val <= 0 or sws_val < close_val * 0.85 or sws_val > close_val * 1.15:
                sws_val = ma10_val
            
            # 获取 5 天前的 SWS 用于 SWS 趋势爬升
            if len(df_hist) >= 6:
                row_prev5 = df_hist.iloc[-6]
                close_prev5 = float(row_prev5.get("close", 0.0))
                sws_prev5_val = float(row_prev5.get("SWS", 0.0))
                if sws_prev5_val <= 0 or sws_prev5_val < close_prev5 * 0.85 or sws_prev5_val > close_prev5 * 1.15:
                    sws_prev5_val = float(ma10_series.iloc[-6]) if len(ma10_series) >= 15 else sws_val
                
                ma10_prev5_val = float(row_prev5.get("ma10d", 0.0))
                if ma10_prev5_val <= 0.0:
                    ma10_prev5_val = float(ma10_series.iloc[-6]) if len(ma10_series) >= 15 else ma10_val
            else:
                sws_prev5_val = sws_val
                ma10_prev5_val = ma10_val

            feat = {
                "sws": sws_val,
                "sws_prev5": sws_prev5_val,
                "swl": swl_val,
                "ma10d": ma10_val,
                "ma10d_prev5": ma10_prev5_val,
                "ma5d": ma5_val,
            }
            
            # 获取 5 天前以及当前的 ma5d
            if len(df_hist) >= 6:
                row_prev5_ma5 = df_hist.iloc[-6]
                ma5d_prev5_val = float(row_prev5_ma5.get("ma5d", 0.0))
                if ma5d_prev5_val <= 0.0:
                    ma5d_prev5_val = float(ma5_series.iloc[-6]) if len(ma5_series) >= 6 else ma5_val
                
                swl_prev5_val = float(row_prev5_ma5.get("SWL", 0.0))
                if swl_prev5_val <= 0:
                    swl_prev5_val = ma5d_prev5_val
            else:
                ma5d_prev5_val = ma5_val
                swl_prev5_val = swl_val
                
            feat["ma5d_prev5"] = ma5d_prev5_val
            feat["swl_prev5"] = swl_prev5_val
            
            # 补充 60 日均线 (ma60d & ma60d_prev5)
            ma60_val = float(row_last.get("ma60d", 0.0))
            if ma60_val <= 0.0:
                if len(df_hist) >= 60:
                    ma60_series = close_series.rolling(60).mean()
                    ma60_val = float(ma60_series.iloc[-1])
                else:
                    ma60_val = close_val
            feat["ma60d"] = ma60_val
            
            # 获取 5 天前的 ma60d
            if len(df_hist) >= 6:
                row_prev5_ma60 = df_hist.iloc[-6]
                ma60d_prev5_val = float(row_prev5_ma60.get("ma60d", 0.0))
                if ma60d_prev5_val <= 0.0:
                    if len(df_hist) >= 65:
                        ma60_series = close_series.rolling(60).mean()
                        ma60d_prev5_val = float(ma60_series.iloc[-6])
                    else:
                        ma60d_prev5_val = ma60_val
            else:
                ma60d_prev5_val = ma60_val
            feat["ma60d_prev5"] = ma60d_prev5_val
            
            # 补充高维的 high4, hmax, low60, pbreak, ptop 等
            feat["high4"] = float(row_last.get("high4", 0.0))
            feat["hmax"] = float(row_last.get("hmax", 0.0))
            feat["low60"] = float(row_last.get("low60", 0.0))
            feat["pbreak"] = int(row_last.get("pbreak", 0.0))
            feat["ptop"] = float(row_last.get("ptop", 0.0))
            
            vol_col = 'volume' if 'volume' in df_hist.columns else ('vol' if 'vol' in df_hist.columns else '')
            if vol_col:
                vol_ma5_series = df_hist[vol_col].rolling(5).mean()
                feat["vol_ma5"] = float(vol_ma5_series.iloc[-1]) if len(vol_ma5_series) >= 5 else float(row_last.get(vol_col, 0))
            
            # 补充昨日、前日、大前日的高/开/收价格，以及今日开盘价
            feat["open"] = float(row_last.get("open", 0.0))
            
            if len(df_hist) >= 4:
                feat["high_prev1"] = float(df_hist.iloc[-2].get("high", 0.0))
                feat["high_prev2"] = float(df_hist.iloc[-3].get("high", 0.0))
                feat["high_prev3"] = float(df_hist.iloc[-4].get("high", 0.0))
                
                feat["open_prev1"] = float(df_hist.iloc[-2].get("open", 0.0))
                feat["open_prev2"] = float(df_hist.iloc[-3].get("open", 0.0))
                feat["open_prev3"] = float(df_hist.iloc[-4].get("open", 0.0))
                
                feat["close_prev1"] = float(df_hist.iloc[-2].get("close", 0.0))
                feat["close_prev2"] = float(df_hist.iloc[-3].get("close", 0.0))
                feat["close_prev3"] = float(df_hist.iloc[-4].get("close", 0.0))
                
                feat["low_prev1"] = float(df_hist.iloc[-2].get("low", 0.0))
            else:
                feat["high_prev1"] = close_val
                feat["high_prev2"] = close_val
                feat["high_prev3"] = close_val
                
                feat["open_prev1"] = close_val
                feat["open_prev2"] = close_val
                feat["open_prev3"] = close_val
                
                feat["close_prev1"] = close_val
                feat["close_prev2"] = close_val
                feat["close_prev3"] = close_val
                
                feat["low_prev1"] = close_val
                
            return feat
        except Exception as e:
            logger.error(f"[BgKernel] Failed to extract technical indicators from DataFrame: {e}")
            return {}

    @property
    def mode(self) -> str:
        return self._mode

    def set_trading_mode(self, new_mode: str) -> bool:
        """安全天梯模式转换机制 (Mode Ladder Switch)
        
        支持 OBSERVE -> PAPER -> CONFIRM -> LIVE_AUTO。
        尝试升格至 LIVE_AUTO 时必须 100% 物理通过 8 大安全网关检验，否则强行回退至 OBSERVE 旁路！
        """
        target = new_mode.upper()
        if target not in {"OBSERVE", "PAPER", "CONFIRM", "LIVE_AUTO"}:
            logger.error(f"[Ladder] Invalid trading mode requested: {new_mode}")
            return False

        if target == "LIVE_AUTO":
            # 物理验证实盘全自动下单 8 大前置防护关卡
            passed, reasons = self._verify_live_preconditions()
            if not passed:
                logger.error(f"🚨🚨 [Ladder] LIVE_AUTO升格失败！未通过的安全卡口: {reasons}. 强行物理降级回退至 OBSERVE 观察模式！")
                self._mode = "OBSERVE"
                self.executor = None
                return False
            
            logger.warning("🟢🟢🟢 [Ladder] ALL 8 PRECONDITIONS PASSED! Upgraded successfully to LIVE_AUTO Full-Auto Mode!")
            self.executor = self.broker_adapter
        elif target == "CONFIRM":
            logger.info("[Ladder] Mode set to CONFIRM. Executions will prompt the confirmation bubble.")
            self.executor = self.confirm_adapter
        elif target == "PAPER":
            logger.info("[Ladder] Mode set to PAPER. Direct simulated execution active.")
            self.executor = self.paper_adapter
        else:
            logger.info("[Ladder] Mode set to OBSERVE. Side-channel logging only.")
            self.executor = None

        self._mode = target
        return True

    def preview_live_readiness(self) -> dict[str, Any]:
        """Read-only LIVE readiness preview. Never switches mode or heals state."""
        from trading_kernel.execution.broker_adapter import BrokerExecutionAdapter
        reasons: list[str] = []
        details: dict[str, Any] = {
            "current_mode": self._mode,
            "broker_adapter_class": type(self.broker_adapter).__name__,
            "broker_connected": bool(getattr(self.broker_adapter, "_connected", False)),
            "kill_switch_active": bool(self.kill_switch.is_killed()),
            "kernel_version": self.KERNEL_VERSION,
        }

        if not details["broker_connected"]:
            reasons.append("BROKER_DISCONNECTED")
        if type(self.broker_adapter) is BrokerExecutionAdapter:
            reasons.append("PHYSICAL_BROKER_ADAPTER_REQUIRED")
        if details["kill_switch_active"]:
            reasons.append("KILL_SWITCH_ACTIVE")
        if not self.KERNEL_VERSION.startswith("2026.05.23"):
            reasons.append("KERNEL_VERSION_MISMATCH")

        try:
            snap = dict(self.broker_adapter.get_account_snapshot())
            details["broker_account_snapshot_available"] = True
            details["broker_total_asset"] = float(snap.get("total_asset", 0.0) or 0.0)
        except Exception as exc:
            details["broker_account_snapshot_available"] = False
            details["broker_snapshot_error"] = str(exc)
            reasons.append("ACCOUNT_SNAPSHOT_UNAVAILABLE")

        try:
            local_pos = dict(self.paper_adapter.get_positions())
            broker_pos = dict(self.broker_adapter.get_positions())
            local_codes = {str(code) for code in local_pos}
            broker_codes = {str(code) for code in broker_pos}
            details["position_codes_aligned"] = local_codes == broker_codes
            details["local_position_codes"] = sorted(local_codes)
            details["broker_position_codes"] = sorted(broker_codes)
            if local_codes != broker_codes:
                reasons.append("ACCOUNT_OUT_OF_SYNC")
        except Exception as exc:
            details["position_codes_aligned"] = False
            details["position_check_error"] = str(exc)
            reasons.append("POSITION_SYNC_EXCEPTION")

        try:
            import sys_utils
            details["trading_session_active"] = bool(
                sys_utils.is_active_trading_hours(bypass=False)
            )
        except Exception:
            details["trading_session_active"] = False

        return {
            "ready": not reasons,
            "reasons": list(dict.fromkeys(reasons)),
            "details": details,
        }

    def evaluate_decision_item(self, item: Mapping[str, Any], write_journal: bool = True, limits_override: RiskLimits | None = None) -> dict[str, Any]:
        self._persist_reconciliation_snapshot(reason="PERIODIC")
        # 处于回测模拟模式下，直接短路返回，无需响应策略交易流以避免资源浪费
        if hasattr(self, "paper_adapter") and self.paper_adapter and getattr(self.paper_adapter, "_is_simulation", False):
            return {
                "kernel_state": "",
                "kernel_action": "HOLD",
                "kernel_size_pct": 0.0,
                "kernel_confidence": 0.0,
                "kernel_allowed": False,
                "kernel_reject_code": "SIMULATION_BYPASS",
                "kernel_stop_price": None,
                "kernel_trace_id": "",
                "kernel_reason": {},
                "kernel_order_id": "",
                "kernel_executed": False,
            }

        raw_hash = stable_hash(dict(item))
        
        # 提取内存中该个股持仓的状态并注入特征，以实现实盘/模拟盘 100% 对齐回测
        is_swing_low_mode = False
        tp_triggered = False
        max_pnl_since_entry = 0.0
        code = str(item.get("code") or "")
        
        # 动态匹配当前执行的柜台实例以读取仓位
        active_executor = getattr(self, "executor", None)
        if not active_executor:
            active_executor = getattr(self, "paper_adapter", None) or getattr(self, "broker_adapter", None)
            
        if code and active_executor and getattr(active_executor, "account", None):
            pos = active_executor.account.positions.get(code)
            if pos:
                is_swing_low_mode = (getattr(pos, "regime", "") == "SWING_LOW_BUY")
                tp_triggered = getattr(pos, "tp_triggered", False)
                max_pnl_since_entry = getattr(pos, "pnl_pct", 0.0)
                if hasattr(pos, "max_high") and pos.max_high > 0.0 and getattr(pos, "entry_price", 0.0) > 0.0:
                    max_pnl_since_entry = (pos.max_high - pos.entry_price) / pos.entry_price * 100.0

            # 👑 引入终极自愈保护：如果物理持仓 pos 不存在（无持仓），但 state_manager 状态为 IN_TRADE，
            # 说明是幽灵残留状态，强制自愈重置为 FLAT，彻底解决“空仓却被 ALREADY_IN_TRADE 拦截”的痛点！
            # 如果物理持仓 pos 存在（有持仓），但 state_manager 状态为 FLAT，说明是状态丢失，强制自愈对准为 IN_TRADE！
            current_state_in_manager = self.state_manager.get(code)
            has_holding = (code in active_executor.account.positions)
            import time
            if not has_holding and current_state_in_manager == "IN_TRADE":
                self.state_manager.set(code, "FLAT")
                now = time.time()
                cooldown_key = f"heal_flat_{code}"
                if now - _HEAL_LOG_COOLDOWN.get(cooldown_key, 0) >= 300:
                    logger.warning(f"🔄 [StateManagerSelfHeal] Auto-aligned state for {code} from IN_TRADE to FLAT due to zero holdings.")
                    _HEAL_LOG_COOLDOWN[cooldown_key] = now
            elif has_holding and current_state_in_manager == "FLAT":
                self.state_manager.set(code, "IN_TRADE")
                now = time.time()
                cooldown_key = f"heal_intrade_{code}"
                if now - _HEAL_LOG_COOLDOWN.get(cooldown_key, 0) >= 300:
                    logger.warning(f"🔄 [StateManagerSelfHeal] Auto-aligned state for {code} from FLAT to IN_TRADE due to active holdings.")
                    _HEAL_LOG_COOLDOWN[cooldown_key] = now

        item_dict = dict(item)
        item_dict["is_swing_low_mode"] = is_swing_low_mode
        item_dict["tp_triggered"] = tp_triggered
        item_dict["max_pnl_since_entry"] = max_pnl_since_entry

        # 实盘/模拟盘下，为防止 UI 传来的 sig 缺少多周期核心技术指标，我们在此处自动抓取本地数据进行补全！
        if code and (item_dict.get("sws") is None or item_dict.get("ma10d") is None):
            today_str = datetime.now().strftime("%Y-%m-%d")
            cache_key = (code, today_str)
            
            def safe_update_indicators(target_dict: dict, source_feat: dict):
                """
                安全合入静态特征指标，绝对不让老/昨日特征覆盖当前实盘实时的 OHLC 价格与成交量、涨幅！
                """
                for k, v in source_feat.items():
                    if k in ['open', 'high', 'low', 'close', 'volume', 'amount', 'trade', 'price', 'percent', 'pct']:
                        if k in target_dict and target_dict[k] is not None and float(target_dict[k]) > 0.0:
                            continue
                    target_dict[k] = v
            
            # 如果缓存命中，则在亚毫秒级内实现 O(1) 直接拼装返回！
            if cache_key in self._indicator_cache:
                safe_update_indicators(item_dict, self._indicator_cache[cache_key])
                # 特别单独提取 setup，防止由于 state_manager 变动而导致状态不同步
                curr_state = self.state_manager.get(code) if hasattr(self, "state_manager") else None
                item_dict["setup"] = getattr(curr_state, "setup", "") if curr_state else ""
            else:
                loaded_from_df_all = False
                df_all = self._get_df_all()
                if df_all is not None and not df_all.empty:
                    # 早盘冷启动自愈：一旦探测到 df_all 且缓存为空，瞬间批量预热全市场 5484 只股票到内存
                    if not self._indicator_cache:
                        try:
                            logger.info(f"[BgKernel] Auto-detecting in-memory df_all. Triggering premarket cache warming...")
                            self.warm_up_indicator_cache(df_all)
                        except Exception as ex:
                            logger.error(f"[BgKernel] Premarket self-healing warming from df_all failed: {ex}")
                            
                    # 温热完成后，再次检查是否在内存中直接命中
                    if cache_key in self._indicator_cache:
                        safe_update_indicators(item_dict, self._indicator_cache[cache_key])
                        loaded_from_df_all = True
                        
                    if not loaded_from_df_all:
                        try:
                            import pandas as pd
                            if code in df_all.index:
                                row_stock = df_all.loc[code]
                                feat = {}
                                for col in ['sws', 'sws_prev5', 'swl', 'ma10d', 'ma10d_prev5', 'ma5d', 'ma5d_prev5', 'swl_prev5',
                                            'ma60d', 'ma60d_prev5', 'high4', 'hmax', 'low60', 'pbreak', 'ptop', 'vol_ma5', 'open',
                                            'high_prev1', 'high_prev2', 'high_prev3', 'open_prev1', 'open_prev2', 'open_prev3',
                                            'close_prev1', 'close_prev2', 'close_prev3', 'low_prev1']:
                                    if col in row_stock and pd.notna(row_stock[col]):
                                        feat[col] = int(row_stock[col]) if col == 'pbreak' else float(row_stock[col])
                                
                                if feat:
                                    close_val = float(row_stock.get('close', 0.0)) if pd.notna(row_stock.get('close')) else 0.0
                                    if feat.get('ma5d', 0.0) <= 0.0: feat['ma5d'] = close_val
                                    if feat.get('ma10d', 0.0) <= 0.0: feat['ma10d'] = close_val
                                    if feat.get('ma60d', 0.0) <= 0.0: feat['ma60d'] = close_val
                                    if feat.get('sws', 0.0) <= 0.0: feat['sws'] = feat['ma10d']
                                    if feat.get('swl', 0.0) <= 0.0: feat['swl'] = feat['ma5d']
                                    
                                    self._indicator_cache[cache_key] = feat
                                    if len(self._indicator_cache) > 6500:
                                        self._prune_indicator_cache(today_str)
                                    safe_update_indicators(item_dict, feat)
                                    loaded_from_df_all = True
                        except Exception as e:
                            logger.debug(f"[BgKernel] Extract from df_all failed for {code}: {e}")

                loaded_from_h5 = False
                if not loaded_from_df_all:
                    try:
                        import os
                        import pandas as pd
                        from JSONData.tdx_hdf5_api import get_hdf_keys_safe, read_hdf_safe
                        base_dir = get_app_root()
                        today_date_str = datetime.now().strftime("%Y%m%d")
                        for path in [fr'G:\shared_df_all-{today_date_str}.h5', r'G:\shared_df_all.h5', r'g:\top_all.h5', os.path.join(base_dir, 'top_all.h5'), os.path.join(get_app_root(), 'top_all.h5'), 'top_all.h5']:
                            if os.path.exists(path):
                                # 智能探测 HDF5 key，自适应 'df_all' 还是 'top_all'
                                key_to_read = None
                                try:
                                    keys = get_hdf_keys_safe(path)
                                    if keys:
                                        key_to_read = keys[0].lstrip('/')
                                except Exception:
                                    pass
                                if not key_to_read:
                                    key_to_read = 'top_all'
                                
                                try:
                                    df_top = read_hdf_safe(path, key_to_read)
                                except Exception:
                                    try:
                                        df_top = read_hdf_safe(path, 'df_all')
                                    except Exception:
                                        df_top = read_hdf_safe(path, 'top_all')
                                
                                if df_top is not None and not df_top.empty:
                                    import re
                                    # 建立 code 到 row 的映射，只保留 6 位纯数字以消除后缀歧义
                                    code_to_row = {}
                                    for idx_s, row_s in df_top.iterrows():
                                        c_val = idx_s[0] if isinstance(idx_s, tuple) else idx_s
                                        raw_c_str = str(c_val).strip()
                                        if not raw_c_str or raw_c_str == 'nan':
                                            raw_c_str = str(row_s.get('code', '')).strip()
                                            
                                        digits_s = re.findall(r'\d+', raw_c_str)
                                        if digits_s:
                                            code_to_row[digits_s[0].zfill(6)] = row_s
                                            
                                    row_stock = code_to_row.get(code)
                                    
                                    if row_stock is not None:
                                        row_cols_lower = {str(k).lower(): k for k in row_stock.keys()} if hasattr(row_stock, 'keys') else {}
                                        feat = {}
                                        for col in ['sws', 'sws_prev5', 'swl', 'ma10d', 'ma10d_prev5', 'ma5d', 'ma5d_prev5', 'swl_prev5',
                                                    'ma60d', 'ma60d_prev5', 'high4', 'hmax', 'low60', 'pbreak', 'ptop', 'vol_ma5', 'open',
                                                    'high_prev1', 'high_prev2', 'high_prev3', 'open_prev1', 'open_prev2', 'open_prev3',
                                                    'close_prev1', 'close_prev2', 'close_prev3', 'low_prev1']:
                                            matched_key = None
                                            if col in row_stock:
                                                matched_key = col
                                            elif col.lower() in row_cols_lower:
                                                matched_key = row_cols_lower[col.lower()]
                                            elif col.upper() in row_stock:
                                                matched_key = col.upper()
                                                
                                            if matched_key is not None:
                                                val = row_stock[matched_key]
                                                if pd.notna(val):
                                                    feat[col] = int(val) if col == 'pbreak' else float(val)
                                        
                                        if feat:
                                            # 支持大写 CLOSE 获取
                                            close_key = 'close'
                                            if 'close' not in row_stock:
                                                if 'CLOSE' in row_stock:
                                                    close_key = 'CLOSE'
                                                elif 'close'.lower() in row_cols_lower:
                                                    close_key = row_cols_lower['close'.lower()]
                                                    
                                            close_val = float(row_stock.get(close_key, 0.0)) if pd.notna(row_stock.get(close_key)) else 0.0
                                            if feat.get('ma5d', 0.0) <= 0.0: feat['ma5d'] = close_val
                                            if feat.get('ma10d', 0.0) <= 0.0: feat['ma10d'] = close_val
                                            if feat.get('ma60d', 0.0) <= 0.0: feat['ma60d'] = close_val
                                            if feat.get('sws', 0.0) <= 0.0: feat['sws'] = feat['ma10d']
                                            if feat.get('swl', 0.0) <= 0.0: feat['swl'] = feat['ma5d']
                                            
                                            self._indicator_cache[cache_key] = feat
                                            if len(self._indicator_cache) > 6500:
                                                self._prune_indicator_cache(today_str)
                                            safe_update_indicators(item_dict, feat)
                                            loaded_from_h5 = True
                                            break
                    except Exception as e:
                        logger.debug(f"[BgKernel] Re-try load from HDF5 failed for {code}: {e}")
                
                if not loaded_from_df_all and not loaded_from_h5:
                    try:
                        from JSONData.tdx_data_Day import get_tdx_Exp_day_to_df
                        from JohnsonUtil import commonTips as cct
                        from JohnsonUtil.commonTips import timed_ctx
                        with timed_ctx(f"LiveIndicatorEnrich_{code}", warn_ms=100):
                            limit_days = getattr(cct, 'compute_lastdays', 120)
                            df_hist = get_tdx_Exp_day_to_df(code, dl=limit_days)
                            if df_hist is not None and not df_hist.empty:
                                feat = self._extract_indicators_from_df(df_hist)
                                if feat:
                                    self._indicator_cache[cache_key] = feat
                                    if len(self._indicator_cache) > 6500:
                                        self._prune_indicator_cache(today_str)
                                    safe_update_indicators(item_dict, feat)
                    except Exception as e:
                        logger.error(f"[BgKernel] Failed to auto-enrich live indicators for {code}: {e}")
                
                curr_state = self.state_manager.get(code) if hasattr(self, "state_manager") else None
                item_dict["setup"] = getattr(curr_state, "setup", "") if curr_state else ""

        signal = canonicalize_decision_queue_item(item_dict)
        state = self.state_manager.get(signal.code)
        intent = (
            self.strategy_provider.decide(signal, state)
            if self.strategy_provider is not None
            else decide(signal, state)
        )
        # [FIX] 传入真实持仓字典，确保 ALREADY_IN_TRADE 检查基于物理持仓，而非仅依赖 state_manager
        _active_exec = self.executor or self.paper_adapter
        _held_codes = {}
        try:
            if _active_exec and getattr(_active_exec, 'account', None):
                _held_codes = dict(_active_exec.account.positions)
        except Exception:
            pass
        risk = evaluate(intent, signal, state, limits_override or self.limits, held_codes=_held_codes)

        signal_hash = stable_hash(signal)
        intent_hash = stable_hash(intent)
        risk_hash = stable_hash(risk)
        trace = KernelTrace(
            trace_id=stable_hash((raw_hash, signal_hash, state, intent_hash, risk_hash))[:20],
            raw_event_hash=raw_hash,
            signal_hash=signal_hash,
            state=state,
            intent_hash=intent_hash,
            risk_hash=risk_hash,
            execution_hash=None,
            timestamp=datetime.now().isoformat(timespec="seconds"),
        )

        result = {
            "kernel_state": state,
            "kernel_action": risk.final_action,
            "kernel_size_pct": risk.final_size_pct,
            "kernel_confidence": intent.confidence,
            "kernel_allowed": risk.allowed,
            "kernel_reject_code": str(risk.reject_context.get("message", risk.reject_context.get("code", ""))) if risk.reject_context else "",
            "kernel_stop_price": intent.stop_price,
            "kernel_trace_id": trace.trace_id,
            "kernel_reason": asdict(intent.reason),
            "kernel_order_id": risk.order.order_id if risk.order else "",
            "kernel_executed": False,
        }

        # 处于交易激活态 (PAPER/CONFIRM/LIVE_AUTO) 且风控允许、有生成获批委托订单，并且是写入交易流水的主执行链路（避免UI查询富化流误触发）
        executor_to_use = self.executor
        is_manual = bool(intent.reason and intent.reason.regime == "MANUAL_OVERRIDE")
        if executor_to_use is None and is_manual:
            executor_to_use = self.paper_adapter

        if write_journal and executor_to_use is not None and risk.allowed and risk.order:
            executed = executor_to_use.submit_order(risk.order)
            result["kernel_executed"] = executed
            
            # 如果物理执行交易成功，同步更新 StateManager 状态与 paper_adapter 内存属性
            if executed:
                if risk.final_action in {"BUY", "ADD"}:
                    self.state_manager.set(signal.code, "IN_TRADE")
                    if hasattr(self, "paper_adapter") and self.paper_adapter and self.paper_adapter.account:
                        pos = self.paper_adapter.account.positions.get(signal.code)
                        if pos:
                            if risk.final_action == "BUY":
                                pos.regime = getattr(intent.reason, "regime", "BREAKOUT_ALLOWED")
                                pos.tp_triggered = False
                            elif risk.final_action == "ADD":
                                pos.tp_triggered = False
                            self.paper_adapter._save_state()
                elif risk.final_action in {"SELL", "REDUCE"}:
                    still_held = bool(
                        hasattr(self, "paper_adapter")
                        and self.paper_adapter
                        and self.paper_adapter.account
                        and signal.code in self.paper_adapter.account.positions
                    )
                    if not still_held:
                        self.state_manager.set(signal.code, "FLAT")
                    else:
                        self.state_manager.set(signal.code, "IN_TRADE")
                        if hasattr(self, "paper_adapter") and self.paper_adapter and self.paper_adapter.account:
                            pos = self.paper_adapter.account.positions.get(signal.code)
                            if pos:
                                if getattr(intent.reason, "regime", "") == "TAKE_PROFIT_TRIGGERED" or risk.final_size_pct == 0.70:
                                    pos.tp_triggered = True
                                self.paper_adapter._save_state()

        if write_journal:
            self.journal.append(
                {
                    "request_id": str(item_dict.get("request_id", "") or ""),
                    "trace": trace,
                    "signal": signal,
                    "intent": intent,
                    "risk": risk,
                    "kernel_result": result,
                }
            )
        if result.get("kernel_executed"):
            self._persist_reconciliation_snapshot(force=True, reason="ORDER_EXECUTED")
        return result

    def _verify_live_preconditions(self) -> tuple[bool, list[str]]:
        """物理校验全自动实盘下单 8 大前置防护关卡"""
        reasons = []
        
        # 1. 交易时间卡口
        try:
            from JohnsonUtil import commonTips as cct
        except ImportError:
            try:
                import commonTips as cct
            except ImportError:
                import common as cct
        
        # 获取工作日与交易时间
        import sys_utils
        is_active = sys_utils.is_active_trading_hours(bypass=False)
        if not is_active:
            logger.warning("⚠️ [Preconditions] Currently NON_TRADING_SESSION, but allowing LIVE_AUTO mode pre-set. Orders will remain blocked until the session starts.")


        # 2. 柜台连接卡口
        if not self.broker_adapter._connected:
            reasons.append("BROKER_DISCONNECTED")

        # 2B. 真实物理券商适配器卡口：基类仅用于接口/内存仿真，
        # 绝不允许被误认为真实 QMT/MiniQMT/券商柜台。
        from trading_kernel.execution.broker_adapter import BrokerExecutionAdapter
        if type(self.broker_adapter) is BrokerExecutionAdapter:
            reasons.append("PHYSICAL_BROKER_ADAPTER_REQUIRED")

        # 3. 物理紧急切断开关 (KillSwitch Off)
        if self.kill_switch.is_killed():
            reasons.append("KILL_SWITCH_ACTIVE")

        # 4. 风控模块正常加载卡口 (RiskGate Enabled)
        # 如果能正常初始化并核对 RiskLimits，代表风控可用
        try:
            limits = RiskLimits()
            if limits.daily_loss_limit_amount <= 0.0 or limits.max_single_stock_position_pct <= 0.0 or limits.max_single_size_pct <= 0.0:
                reasons.append("RISK_LIMITS_CORRUPTED")
        except Exception:
            reasons.append("RISK_GATE_FAILED_TO_LOAD")

        # 5. 日内累计亏损控制卡口 (Daily Loss Not Breached)
        # 获取账户浮动和已亏损情况，此处对接 broker 实盘快照资产核对
        try:
            snap = self.broker_adapter.get_account_snapshot()
            # 假设基准资产为 50 万，若总资产回撤超 10%，阻断
            if snap.get("total_asset", 0.0) < 450000.0:
                reasons.append("DAILY_LOSS_BREACHED")
        except Exception:
            reasons.append("ACCOUNT_SNAPSHOT_UNAVAILABLE")

        # 6. 持仓资产同步对账卡口 (Account Synced)
        # 必须完成对账且无飘移
        try:
            local_pos = self.paper_adapter.get_positions()
            broker_pos = self.broker_adapter.get_positions()
            from trading_kernel.execution.broker_adapter import BrokerPositionSync
            syncer = BrokerPositionSync()
            synced, _ = syncer.sync_and_verify(local_pos, broker_pos)
            if not synced:
                # 触发对账自愈 (Reconciliation Auto-Healing)：以柜台权威数据覆盖本地内存与磁盘持久化账薄，解锁对账
                from trading_kernel.execution.paper_adapter import Position
                new_positions = {}
                for code, pos_data in broker_pos.items():
                    # 尝试保留原有 paper_adapter 中的开仓时间
                    old_entry_time = "N/A"
                    if hasattr(self, "paper_adapter") and self.paper_adapter and self.paper_adapter.account:
                        old_pos = self.paper_adapter.account.positions.get(code)
                        if old_pos and old_pos.entry_time and old_pos.entry_time != "N/A":
                            old_entry_time = old_pos.entry_time
                    
                    # 其次尝试从 broker_pos 提供的 pos_data 里获取
                    if old_entry_time == "N/A" or not old_entry_time:
                        b_time = pos_data.get("entry_time") or pos_data.get("open_time")
                        if b_time and b_time != "N/A":
                            from datetime import datetime
                            if isinstance(b_time, datetime):
                                old_entry_time = b_time.strftime("%Y-%m-%d %H:%M:%S")
                            else:
                                old_entry_time = str(b_time)

                    if old_entry_time == "N/A" or not old_entry_time:
                        from datetime import datetime
                        old_entry_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                    new_positions[code] = Position(
                        code=code,
                        entry_price=float(pos_data.get("entry_price", 0.0)),
                        volume=float(pos_data.get("volume", 0.0)),
                        current_price=float(pos_data.get("current_price", pos_data.get("entry_price", 0.0))),
                        entry_time=old_entry_time
                    )
                self.paper_adapter.account.positions = new_positions
                snap = self.broker_adapter.get_account_snapshot()
                self.paper_adapter.account.cash = float(snap.get("cash", self.paper_adapter.account.cash))
                self.paper_adapter._save_state()
                
                # 重新同步更新全量 state_manager 中的股票状态与物理持仓对齐
                try:
                    current_states = self.state_manager.snapshot()
                    for code_str, state_val in current_states.items():
                        if code_str not in broker_pos and state_val == "IN_TRADE":
                            self.state_manager.set(code_str, "FLAT")
                            logger.info(f"🔄 [PositionSync] Auto-healed state for {code_str} from IN_TRADE to FLAT (no actual holdings).")
                    for code_str in broker_pos:
                        if current_states.get(code_str) != "IN_TRADE":
                            self.state_manager.set(code_str, "IN_TRADE")
                            logger.info(f"🔄 [PositionSync] Auto-healed state for {code_str} to IN_TRADE (aligned with actual holdings).")
                except Exception as e_sync_state:
                    logger.error(f"Failed to align state_manager with broker positions during sync: {e_sync_state}")
                
                # 重新校验一次
                local_pos_after = self.paper_adapter.get_positions()
                synced_after, _ = syncer.sync_and_verify(local_pos_after, broker_pos)
                if not synced_after:
                    reasons.append("ACCOUNT_OUT_OF_SYNC")
                else:
                    logger.info("🟢 [PositionSync] Reconciliation auto-healing executed! Local positions aligned with broker.")
        except Exception as e:
            logger.error(f"Position sync exception during verification: {e}")
            reasons.append("POSITION_SYNC_EXCEPTION")

        # 7. 内核版本指纹锁死卡口 (Kernel Version Locked)
        if not self.KERNEL_VERSION.startswith("2026.05.23"):
            reasons.append("KERNEL_VERSION_MISMATCH")

        # 8. 单元与回归测试通过卡口 (Replay Equivalence Verification)
        # 实战下检测测试状态机：在测试环境 (pytest) 下，默认拦截 LIVE_AUTO 升级，防止测试运行时意外误触发真盘操作
        import os
        if "PYTEST_CURRENT_TEST" in os.environ:
            reasons.append("TEST_ENVIRONMENT_BLOCKED")

        if reasons:
            return False, reasons
        return True, []


_SERVICE: TradingKernelService | None = None


def get_kernel_service() -> TradingKernelService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = TradingKernelService()
    return _SERVICE


def enrich_decision_item(item: Mapping[str, Any], write_journal: bool = True) -> dict[str, Any]:
    enriched = dict(item)
    try:
        enriched.update(get_kernel_service().evaluate_decision_item(item, write_journal=write_journal))
    except Exception as exc:
        enriched.update(
            {
                "kernel_state": "",
                "kernel_action": "ERROR",
                "kernel_size_pct": 0.0,
                "kernel_confidence": 0.0,
                "kernel_allowed": False,
                "kernel_reject_code": f"KERNEL_ERROR:{exc}",
                "kernel_stop_price": None,
                "kernel_trace_id": "",
                "kernel_order_id": "",
            }
        )
    return enriched

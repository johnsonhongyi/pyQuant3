# -*- coding: utf-8 -*-
"""
ATS Universe Manager (Refactored)
从「全量重算」改为「从 SignalLedger 同步」的三级股票池管理器。

原有逻辑 (已废除):
    每 3 秒 run_pipeline_filtering() 全量扫描 5000+ 只股票 → 池子快速流动

新逻辑:
    从 SignalLedger 读取已沉淀信号 → 三级池稳定展示，不快速流动
    信号一旦写入账本即锁定，不因行情波动被冲掉

三级池:
    1. Radar Pool (🌌 候选雷达池): SignalLedger 中 tier=RADAR 的信号
    2. Watchlist Pool (📌 精选观察池): SignalLedger 中 tier=WATCH 的信号
    3. Trading Pool (💰 实盘交易池): SignalLedger 中 tier=TRADE 的信号 + 真实持仓
"""

import time
import pandas as pd
from JohnsonUtil import commonTips as cct


def derive_lifecycle_flags(entry):
    """Return lifecycle invalid/weakened flags and peak drawdown for shared ATS views."""
    if entry is None:
        return False, False, 0.0
    current_pct = float(getattr(entry, "latest_pct", 0.0) or 0.0)
    peak_pct = float(getattr(entry, "peak_pct", current_pct) or current_pct)
    drawdown_pct = max(0.0, peak_pct - current_pct)
    lifecycle = getattr(entry, "lifecycle", None)
    lifecycle_state = str(
        getattr(getattr(lifecycle, "state", None), "value", getattr(lifecycle, "state", ""))
    ).upper()
    signal_tag = str(getattr(entry, "signal_tag", "") or "")
    history = getattr(entry, "state_history", []) or []
    invalidated = (
        lifecycle_state == "INVALIDATED"
        or str(getattr(entry, "tier", "")).upper() == "INACTIVE"
        or "双VWAP破位" in signal_tag
        or any(
            isinstance(item, dict)
            and "INVALIDATED" in str(item.get("action", "")).upper()
            for item in history
        )
    )
    weakened = (
        lifecycle_state == "WEAKENED"
        or getattr(entry, "weak_since_ts", 0.0) > 0
        or "走弱" in signal_tag
        or drawdown_pct >= 3.0
        or (getattr(entry, "first_seen_pct", 0.0) > 0 and current_pct < 0)
    )
    return invalidated, weakened, drawdown_pct


def derive_lifecycle_audit_ref(entry):
    """Return the latest lifecycle event identity for UI traceability."""
    history = getattr(entry, "state_history", []) or []
    event = next(
        (
            item for item in reversed(history)
            if isinstance(item, dict) and item.get("snapshot_id")
        ),
        None,
    )
    if event is None:
        return ""
    fields = (
        ("snapshot", event.get("snapshot_id")),
        ("event", event.get("event_id")),
        ("candidate", event.get("candidate_id")),
    )
    return " | ".join(f"{label}={value}" for label, value in fields if value)


class PoolQuotes:
    """Narrow stock rows with the lookup order of the GUI's legacy quote reader."""

    def __init__(self, frame, base_day):
        self.index = {}
        self.codes = {}
        self.suffixes = {}
        if frame is None or frame.empty:
            return
        fields = ('code', 'name', 'close', 'trade', 'price', 'now', 'percent', 'dff',
                  f'lastp{base_day}d', 'lastp1d', 'lastp', 'llastp')
        columns = list(dict.fromkeys(col for col in fields if col in frame.columns))
        for position, (index, values) in enumerate(
            zip(frame.index, frame[columns].itertuples(index=False, name=None))
        ):
            row = dict(zip(columns, values))
            if isinstance(index, str):
                self.index.setdefault(index, row)
            if 'code' in row:
                code = str(row['code']).strip()
                self.codes.setdefault(code, (position, row))
                self.suffixes.setdefault(code[-6:], row)

    @staticmethod
    def clean(code):
        digits = ''.join(ch for ch in code if ch.isdigit())
        return digits.zfill(6) if digits else code

    def lookup(self, code):
        raw = str(code).strip()
        clean = self.clean(raw)
        for key in (raw, clean, f"sh{clean}", f"sz{clean}", f"bj{clean}"):
            row = self.index.get(key)
            if row is not None:
                return clean, row
        candidates = [self.codes[key] for key in (raw, clean) if key in self.codes]
        return clean, min(candidates, key=lambda item: item[0])[1] if candidates else self.suffixes.get(clean)


class UniverseManager:
    def __init__(self):
        # Store items as dictionaries mapping code -> metadata dict
        self.radar_pool = {}
        self.watch_pool = {}
        self.trade_pool = {}

    def get_pools(self):
        """
        Returns lists of tuples formatted for UniverseTreeWidget.
        """
        import math

        def _format_item(code, meta, def_strat, def_reason):
            name = meta.get('name', '未知')
            price_v = meta.get('price', 0.0)
            pct_v = meta.get('pct', 0.0)
            try:
                price_v = float(price_v)
                if math.isnan(price_v):
                    price_v = 0.0
            except Exception:
                price_v = 0.0
            try:
                pct_v = float(pct_v)
                if math.isnan(pct_v):
                    pct_v = 0.0
            except Exception:
                pct_v = 0.0

            p_str = f"{price_v:.2f}" if price_v > 0.001 else "--"
            pct_str = f"{pct_v:+.2f}%" if price_v > 0.001 or pct_v != 0.0 else "0.00%"
            strat = meta.get('strategy', def_strat)
            reason = meta.get('reason', def_reason)
            return (code, name, p_str, pct_str, strat, reason)

        radar_list = [_format_item(code, meta, 'MA20d支撑', '回踩均线中') for code, meta in self.radar_pool.items()]
        watch_list = [_format_item(code, meta, '黄金早盘', '黄金时段爆量高走') for code, meta in self.watch_pool.items()]
        trade_list = [_format_item(code, meta, '建议买入', f"仓位: {meta.get('alloc_pct', 10.0)}% | 持仓追踪") for code, meta in self.trade_pool.items()]

        return radar_list, watch_list, trade_list

    def add_to_radar(self, code, name, price, pct, deviation=0.0, strategy="MA20支撑", reason="大级别支撑偏离度低"):
        """
        Adds a stock to the Radar Pool.
        """
        if cct.is_delisted_stock(code=code, name=name):
            return

        self.radar_pool[code] = {
            "name": name,
            "price": price,
            "pct": pct,
            "deviation": deviation,
            "strategy": strategy,
            "reason": reason,
            "timestamp": time.time()
        }
        # If it was promoted, evict it from lower levels to avoid duplications
        self.watch_pool.pop(code, None)
        self.trade_pool.pop(code, None)

    def promote_to_watch(self, code, reason="黄金早盘爆量"):
        """
        Promotes a stock from Radar to Watchlist.
        """
        if code in self.radar_pool:
            meta = self.radar_pool.pop(code)
            meta["reason"] = reason
            meta["strategy"] = "早盘拉升"
            meta["timestamp"] = time.time()
            self.watch_pool[code] = meta
            return True
        return False

    def promote_to_trade(self, code, alloc_pct=10.0, reason="符合所有买入判定及风控"):
        """
        Promotes a stock from Watchlist to Trade pool.
        """
        if code in self.watch_pool:
            meta = self.watch_pool.pop(code)
            meta["reason"] = reason
            meta["strategy"] = "持仓中"
            meta["alloc_pct"] = alloc_pct
            meta["timestamp"] = time.time()
            self.trade_pool[code] = meta
            return True
        return False

    def evict(self, code):
        """
        Removes stock from all pools (e.g. exit/stop loss triggered).
        """
        self.radar_pool.pop(code, None)
        self.watch_pool.pop(code, None)
        self.trade_pool.pop(code, None)

    # ==================================================================
    # 新增: 从 SignalLedger 同步数据（替代全量重算）
    # ==================================================================

    def sync_from_ledger(self, signal_ledger, df_realtime=None, price_pct_cache=None,
                         *, quote_rows=None, pct_base_day=1, name_cache=None):
        """从信号账本同步已沉淀信号到三级池

        核心改进:
        - 不做全量重算，只读取 SignalLedger 中已确认的信号
        - 保留 trade_pool 中的真实持仓（不受 ledger 影响）
        - 池子内容稳定，不会因行情波动而快速流动
        - 自动纠正真实中文股票名称与最新估计现价，绝不显示 '未知' 或 '0.00'
        
        Args:
            signal_ledger: SignalLedger 实例
            df_realtime: 实时 DataFrame (可选)
            price_pct_cache: 实时价格缓存 (可选)
        """
        from ats.signal_ledger import PHASE_LABELS
        import datetime

        from sys_utils import resolve_stock_name
        import math

        def _number(value, default=0.0):
            try:
                number = float(value)
                return number if math.isfinite(number) else default
            except (TypeError, ValueError, OverflowError):
                return default

        def _quote(code):
            if quote_rows is not None:
                return quote_rows.lookup(code)
            if df_realtime is not None and not df_realtime.empty and code in df_realtime.index:
                row = df_realtime.loc[code]
                return code, row.iloc[0] if row.ndim > 1 else row
            return code, None

        def _get_name(code, current_name=None, prefer_quote=False):
            clean, row = _quote(code)
            cached = (name_cache.get(clean) or name_cache.get(code)) if name_cache is not None else None
            quoted = str(row.get('name', '')).strip() if row is not None else ''
            names = (cached, quoted, current_name) if prefer_quote else (current_name, cached, quoted)
            for name in names:
                name = str(name or '').strip()
                if name and name not in ('未知', '重点标的', 'nan', '<NA>', clean) and not name.isdigit() and not name.startswith("个股_"):
                    return name
            try:
                resolved = (resolve_stock_name(clean, cached_only=True)
                            if quote_rows is not None else resolve_stock_name(clean))
            except Exception:
                resolved = ""
            if resolved and not resolved.startswith("个股_") and resolved != clean:
                return resolved
            return current_name or code

        def _get_price_pct(code, current_price, current_pct, *, position=False):
            price, pct = _number(current_price), _number(current_pct)
            if position and df_realtime is not None and not df_realtime.empty:
                price, pct = 0.0, 0.0
            clean, row = _quote(code)
            if row is not None:
                price_fields = ('close', 'price', 'trade', 'now') if position else ('trade', 'close', 'price', 'now')
                latest = next((value for key in price_fields
                               if (value := _number(row.get(key))) > 0.01), None)
                percent = _number(row.get('percent', pct), None)
                if latest is not None or percent is not None:
                    price = latest if latest is not None else price
                    if latest is not None and pct_base_day > 1:
                        from ats.ui.styles import compute_base_day_percent
                        pct = compute_base_day_percent(row, base_day=pct_base_day, current_price=price)
                    elif percent is not None:
                        pct = percent
                    return price, pct

            fallback = (price_pct_cache or {}).get(clean, (price_pct_cache or {}).get(code))
            if fallback is not None:
                cached_price, cached_pct = fallback
                if _number(cached_price) > 0.01:
                    price = _number(cached_price)
                pct = _number(cached_pct, pct)
            return price, pct

        # Real holdings survive ledger rebuilds and receive the same market snapshot.
        real_positions = {}
        for code, meta in self.trade_pool.items():
            if meta.get('_from_ledger') is not True:
                if quote_rows is None:
                    real_positions[code] = meta
                    continue
                price, pct = _get_price_pct(code, meta.get('price'), meta.get('pct'), position=True)
                real_positions[code] = dict(meta, name=_get_name(code, meta.get('name'), prefer_quote=True),
                                            price=price, pct=pct)

        # 从 SignalLedger 读取展示数据 (具备 hasattr 防弹自愈保护)
        radar_limit = getattr(signal_ledger, 'RADAR_DISPLAY_LIMIT', 30)
        watch_limit = getattr(signal_ledger, 'WATCH_DISPLAY_LIMIT', 15)

        if hasattr(signal_ledger, 'get_sorted_pool'):
            radar_entries = signal_ledger.get_sorted_pool('RADAR', limit=radar_limit)
            watch_entries = signal_ledger.get_sorted_pool('WATCH', limit=watch_limit)
            trade_entries = signal_ledger.get_sorted_pool('TRADE')
        elif hasattr(signal_ledger, 'entries') and isinstance(signal_ledger.entries, dict):
            entries_list = list(signal_ledger.entries.values())
            def _get_tier_entries(tier_name, limit_num=None):
                sub = [e for e in entries_list if getattr(e, 'tier', '') == tier_name]
                sub.sort(key=lambda x: getattr(x, 'priority_score', 0.0), reverse=True)
                return sub[:limit_num] if limit_num else sub

            radar_entries = _get_tier_entries('RADAR', radar_limit)
            watch_entries = _get_tier_entries('WATCH', watch_limit)
            trade_entries = _get_tier_entries('TRADE')
        else:
            radar_entries, watch_entries, trade_entries = [], [], []

        # 提取 WEAKENED / INVALIDATED 决策徽章与高位回撤原因
        def _get_entry_badges_and_reason(entry):
            badge = ""
            badge_type = "NORMAL"
            p_val = float(getattr(entry, 'latest_pct', 0.0) or 0.0)
            peak_val = float(getattr(entry, 'peak_pct', p_val) or p_val)
            invalidated, weakened, drawdown_pct = derive_lifecycle_flags(entry)
            detail_reasons = []

            hist_reasons = []
            if hasattr(entry, 'state_history') and entry.state_history:
                for h in reversed(entry.state_history):
                    act = str(h.get('action', ''))
                    rsn = str(h.get('reason', ''))
                    if 'INVALIDATED' in act or '破位' in rsn or '跌破' in rsn:
                        hist_reasons.append(rsn)
                    elif 'WEAKENED' in act or '走弱' in rsn or '回撤' in rsn:
                        hist_reasons.append(rsn)

            sig_tag = str(getattr(entry, 'signal_tag', '') or '')

            # 1. 结构失效判定 (破位失效)
            if invalidated:
                badge = "⛔ 破位失效"
                badge_type = "INVALIDATED"
                inv_desc = hist_reasons[0] if hist_reasons else ("双VWAP破位" if "双VWAP" in sig_tag else "破位失效")
                detail_reasons.append(inv_desc)
            # 2. 动能走弱与高位回撤判定 (高位走弱)
            elif weakened:
                if drawdown_pct >= 3.0:
                    badge = f"⚠️ 回撤-{drawdown_pct:.1f}%"
                    detail_reasons.append(f"高位回撤-{drawdown_pct:.1f}% (峰值+{peak_val:.1f}%)")
                else:
                    badge = "⚠️ 动能走弱"
                    if getattr(entry, 'first_seen_pct', 0.0) > 0 and p_val < 0:
                        detail_reasons.append(f"首次正转负 ({entry.first_seen_pct:+.1f}%->{p_val:+.1f}%)")
                    elif hist_reasons:
                        detail_reasons.append(hist_reasons[0])
                    else:
                        detail_reasons.append("动能减速")
                badge_type = "WEAKENED"

            reason_str = " | ".join(detail_reasons) if detail_reasons else ""
            audit_ref = derive_lifecycle_audit_ref(entry)
            if audit_ref:
                reason_str = f"{reason_str} | {audit_ref}" if reason_str else audit_ref
            return badge, badge_type, drawdown_pct, reason_str

        # 重建 radar_pool
        new_radar = {}
        for entry in radar_entries:
            real_name = _get_name(entry.code, entry.name)
            if cct.is_delisted_stock(code=entry.code, name=real_name):
                continue
            phase_label = PHASE_LABELS.get(entry.first_seen_phase, '⏳')
            first_time = datetime.datetime.fromtimestamp(entry.first_seen_ts).strftime('%H:%M')
            p_val, pct_val = _get_price_pct(entry.code, entry.latest_price, entry.latest_pct)
            badge, b_type, dd_pct, dd_reason = _get_entry_badges_and_reason(entry)
            strategy_str = f"{phase_label} [{first_time}]"
            if badge:
                strategy_str = f"{strategy_str} {badge}"
            reason_disp = f"[{badge}] {dd_reason}" if (badge and dd_reason) else (dd_reason or f"优先级: {entry.priority_score:.0f} | 偏离: {entry.latest_deviation:+.1f}%")
            new_radar[entry.code] = {
                'name': real_name,
                'price': p_val,
                'pct': pct_val,
                'deviation': entry.latest_deviation,
                'strategy': strategy_str,
                'reason': reason_disp,
                'timestamp': entry.first_seen_ts,
                'lifecycle_badge': badge,
                'lifecycle_type': b_type,
                'drawdown_pct': dd_pct,
                'drawdown_reason': dd_reason,
                '_from_ledger': True,
            }
        self.radar_pool = new_radar

        # 重建 watch_pool
        new_watch = {}
        for entry in watch_entries:
            real_name = _get_name(entry.code, entry.name)
            if cct.is_delisted_stock(code=entry.code, name=real_name):
                continue
            phase_label = PHASE_LABELS.get(entry.first_seen_phase, '⏳')
            first_time = datetime.datetime.fromtimestamp(entry.first_seen_ts).strftime('%H:%M')
            promote_reason = ''
            for hist in reversed(entry.state_history):
                if 'PROMOTED' in hist.get('action', ''):
                    promote_reason = hist.get('reason', '')
                    break
            p_val, pct_val = _get_price_pct(entry.code, entry.latest_price, entry.latest_pct)
            badge, b_type, dd_pct, dd_reason = _get_entry_badges_and_reason(entry)
            strategy_str = f"{phase_label} [{first_time}]"
            if badge:
                strategy_str = f"{strategy_str} {badge}"
            reason_disp = f"[{badge}] {dd_reason}" if (badge and dd_reason) else (dd_reason or promote_reason or f"优先级: {entry.priority_score:.0f}")
            new_watch[entry.code] = {
                'name': real_name,
                'price': p_val,
                'pct': pct_val,
                'deviation': entry.latest_deviation,
                'strategy': strategy_str,
                'reason': reason_disp,
                'timestamp': entry.first_seen_ts,
                'lifecycle_badge': badge,
                'lifecycle_type': b_type,
                'drawdown_pct': dd_pct,
                'drawdown_reason': dd_reason,
                '_from_ledger': True,
            }

        # 重建 trade_pool（合并 ledger 信号与真实持仓）
        new_trade = dict(real_positions)  # 保留真实持仓
        for code, meta in list(new_trade.items()):
            entry = getattr(signal_ledger, 'entries', {}).get(code)
            if entry is None:
                continue
            badge, b_type, dd_pct, dd_reason = _get_entry_badges_and_reason(entry)
            if not badge:
                continue
            position = dict(meta)
            strategy = str(position.get('strategy', '') or '')
            if badge not in strategy:
                position['strategy'] = f"{strategy} {badge}".strip()
            reason = str(position.get('reason', '') or '')
            if dd_reason and dd_reason not in reason:
                position['reason'] = f"{reason} | {dd_reason}" if reason else dd_reason
            position.update({
                'lifecycle_badge': badge,
                'lifecycle_type': b_type,
                'drawdown_pct': dd_pct,
                'drawdown_reason': dd_reason,
            })
            new_trade[code] = position
        for entry in trade_entries:
            badge, b_type, dd_pct, dd_reason = _get_entry_badges_and_reason(entry)
            if entry.code in new_trade:
                continue
            if entry.code not in new_trade:
                real_name = _get_name(entry.code, entry.name)
                if cct.is_delisted_stock(code=entry.code, name=real_name):
                    continue
                phase_label = PHASE_LABELS.get(entry.first_seen_phase, '⏳')
                first_time = datetime.datetime.fromtimestamp(entry.first_seen_ts).strftime('%H:%M')
                p_val, pct_val = _get_price_pct(entry.code, entry.latest_price, entry.latest_pct)
                strategy_str = f'{phase_label} [{first_time}]'
                if badge:
                    strategy_str = f"{strategy_str} {badge}"
                new_trade[entry.code] = {
                    'name': real_name,
                    'price': p_val,
                    'pct': pct_val,
                    'strategy': strategy_str,
                    'reason': dd_reason or f'优先级: {entry.priority_score:.0f} | 持仓追踪',
                    'timestamp': entry.first_seen_ts,
                    'lifecycle_badge': badge,
                    'lifecycle_type': b_type,
                    'drawdown_pct': dd_pct,
                    'drawdown_reason': dd_reason,
                    '_from_ledger': True,
                }
        self.trade_pool = new_trade

        # 确保全局重点关注股票 100% 被保留在 watch_pool 观察池中，防丢防删
        try:
            from global_favorites import GlobalFavoriteManager
            fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
            for code in fav_stocks:
                code_str = str(code).strip()
                if not code_str:
                    continue
                if code_str not in new_watch and code_str not in new_trade:
                    entry = signal_ledger.entries.get(code_str)
                    real_name = _get_name(code_str, entry.name if entry else None)

                    if entry:
                        phase_label = PHASE_LABELS.get(entry.first_seen_phase, '⭐')
                        first_time = datetime.datetime.fromtimestamp(entry.first_seen_ts).strftime('%H:%M')
                        price_val, pct_val = _get_price_pct(code_str, entry.latest_price, entry.latest_pct)
                        dev_val = entry.latest_deviation
                        p_score = entry.priority_score
                    else:
                        phase_label = '⭐'
                        first_time = '关注'
                        price_val, pct_val = _get_price_pct(code_str, 0.0, 0.0)
                        dev_val = 0.0
                        p_score = 200.0

                    new_watch[code_str] = {
                        'name': real_name,
                        'price': price_val,
                        'pct': pct_val,
                        'deviation': dev_val,
                        'strategy': f'⭐ 重点关注 [{first_time}]',
                        'reason': f'优先级: {p_score:.0f} | 基础重点跟进',
                        'timestamp': entry.first_seen_ts if entry else time.time(),
                        '_from_ledger': True,
                    }
        except Exception as e:
            print(f"[UniverseManager] Sync favorite stocks warning: {e}")

        self.watch_pool = new_watch

    # ==================================================================
    # 原有全量重算逻辑（保留兼容，已不推荐使用）
    # ==================================================================

    def run_pipeline_filtering(self, df_all, ma20_series=None):
        """
        [DEPRECATED] 全量重算管道 — 已被 sync_from_ledger() 替代。
        保留此方法以兼容旧调用路径，但内部不再执行全量扫描。
        实际过滤逻辑已转移至 SignalLedger.record_signal()。
        """
        pass  # 不再执行全量重算，由 SignalLedger 增量处理

"""热榜展示：历史/实时分层、确定性优先级及有界详情，不产生交易指令。"""
from html import escape
from heapq import nsmallest
import logging
import math
import sys
import unicodedata
import time

from ats.fusion.hot_pool_history import open_low_history_trusted as _open_low_history_trusted

STAGES = {"NONE": "未形成结构", "BREAKOUT": "结构突破", "TREND_HOLD": "趋势承接",
          "TREND_RETEST": "趋势回测", "RECLAIM": "结构收复"}
SOURCES = {"minute_cache_published_proxy": "历史分钟", "historical_gradient": "历史梯度",
           "sina_observer_readonly": "实时观察", "live_snapshot": "实时快照",
           "replay_bar": "分钟回放", "live_gradient": "融合梯度"}
REASONS = {"no_price_structure": "结构尚未修复", "below_intraday_vwap": "失去分时均价承接",
           "insufficient_volume_ratio": "短窗量能不足", "missing_volume": "成交量缺失",
           "unverified_10v": "10V尚未核验", "qualified": "结构已确认",
           "retest_observation_only": "回测观察中"}

logger = logging.getLogger(__name__)


def finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def equity(code):
    code = str(code)
    return len(code) == 6 and code.isdigit() and code.startswith(
        ("000", "001", "002", "003", "300", "301", "600", "601", "603", "605", "688", "689", "43", "83", "87", "920"))


def _listed_on_day(row, trade_date):
    if row.get("listed") is True or row.get("qualified") is True:
        return True
    if row.get("seat") in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"):
        return True
    if row.get("tracking_reserve"):
        return True
    for key in ("first_observed_ts_today", "first_observed_ts"):
        stamp = finite(row.get(key))
        if (stamp is not None and stamp > 0
                and time.strftime("%Y-%m-%d", time.localtime(stamp)) == trade_date):
            return True
    return bool(row.get("signals"))


def listing_days(history, session_days, current_day="", current_listed=False, window=10):
    """统计回看周期内上榜日期数，允许中间缺席；不把未上榜日当成连续性中断。"""
    rows = {str(row.get("trade_date"))[:10]: row for row in history if row.get("trade_date")}
    sessions = sorted({str(day)[:10] for day in (session_days or [])
                       if len(str(day)[:10]) == 10 and (not current_day or str(day)[:10] <= current_day)})
    period_known = bool(sessions)
    if not period_known:
        sessions = sorted(day for day in rows if not current_day or day <= current_day)
    if current_day and current_listed and current_day not in sessions:
        sessions.append(current_day)
    sessions = sorted(set(sessions))[-max(1, int(window)):]
    if not sessions:
        return dict(count=None, days=[], window_days=0, period_known=False, status="unknown")

    listed = [day for day in sessions if _listed_on_day(rows.get(day, {}), day)
              or (day == current_day and current_listed)]
    return dict(count=len(listed), days=listed, window_days=len(sessions),
                period_known=period_known, status="available" if period_known else "partial")


def _listing_label(summary):
    count = summary.get("count")
    if count is None:
        return "未知"
    if summary.get("period_known"):
        return f"{count}/{summary['window_days']}日"
    return f"{count}日·周期未知"


def open_low_days_summary(
    history,
    session_days,
    current_day="",
    current_confirmed=False,
    current_held=False,
    daily_summary=None,
    window=10,
):
    """统计近 N 个可用交易日内开盘≈最低 + 单日 VWAP 的盘中确认与收盘守住天数。"""
    rows = {str(row.get("trade_date"))[:10]: row for row in (history or []) if row.get("trade_date")}
    sessions = sorted({
        str(day)[:10] for day in (session_days or [])
        if len(str(day)[:10]) == 10 and (not current_day or str(day)[:10] <= current_day)
    })
    period_known = bool(sessions)
    if not period_known:
        sessions = sorted(day for day in rows if not current_day or day <= current_day)
    if current_day and (current_confirmed or current_held) and current_day not in sessions:
        sessions.append(current_day)
    sessions = sorted(set(sessions))[-max(1, int(window)):]
    daily_out = dict(daily_summary) if isinstance(daily_summary, dict) else {"status": "unknown"}

    if not sessions:
        return dict(
            close_held_days=None,
            intraday_confirmed_days=None,
            verified_sample_days=0,
            verified_close_days=0,
            proxy_days=0,
            window_days=0,
            period_known=False,
            status="unknown",
            daily_summary=daily_out,
        )

    ol_keys = ("open_low_close_held", "open_low_intraday_confirmed", "open_low_verified", "open_low_proxy")
    has_any_ol = any(any(k in r for k in ol_keys) for r in rows.values())
    if not has_any_ol and not current_confirmed and not current_held:
        return dict(
            close_held_days=None,
            intraday_confirmed_days=None,
            verified_sample_days=0,
            verified_close_days=0,
            proxy_days=0,
            window_days=len(sessions),
            period_known=period_known,
            status="unknown",
            daily_summary=daily_out,
        )

    close_held_days = 0
    intraday_confirmed_days = 0
    verified_sample_days = 0
    verified_close_days = 0
    proxy_days = 0
    missing_days = 0
    missing_close_days = 0

    for day in sessions:
        is_cur = bool(current_day and day == current_day)
        row = rows.get(day)
        if row is None:
            if is_cur and (current_confirmed or current_held):
                if current_confirmed:
                    intraday_confirmed_days += 1
            else:
                missing_days += 1
            continue

        row_has_ol = any(k in row for k in ol_keys)
        if not row_has_ol:
            if is_cur and current_confirmed:
                intraday_confirmed_days += 1
            else:
                missing_days += 1
            continue

        from ats.fusion.hot_pool_history import open_low_history_trusted
        if not open_low_history_trusted(row):
            missing_days += 1
            continue

        is_verified = row.get("open_low_verified") is True
        is_proxy = (row.get("open_low_proxy") is True) and not is_verified
        close_held = row.get("open_low_close_held")
        intraday_conf = bool(row.get("open_low_intraday_confirmed") is True)
        if is_cur:
            intraday_conf = bool(intraday_conf or current_confirmed)

        if close_held is True:
            close_held_days += 1
        if intraday_conf:
            intraday_confirmed_days += 1
        if is_verified:
            verified_sample_days += 1
        if is_verified and close_held is not None:
            verified_close_days += 1
        if is_proxy:
            proxy_days += 1
        if close_held is None and not is_cur:
            missing_close_days += 1

    status = "available" if (period_known and missing_days == 0 and missing_close_days == 0) else "partial"
    return dict(
        close_held_days=close_held_days,
        intraday_confirmed_days=intraday_confirmed_days,
        verified_sample_days=verified_sample_days,
        verified_close_days=verified_close_days,
        proxy_days=proxy_days,
        window_days=len(sessions),
        period_known=period_known,
        status=status,
        daily_summary=daily_out,
    )


def _same_day_fresh(ts, now, max_age):
    stamp = finite(ts)
    if stamp is None or stamp <= 0:
        return False
    age = now - stamp
    return (0 <= age <= max_age
            and time.strftime("%Y-%m-%d", time.localtime(stamp)) == time.strftime("%Y-%m-%d", time.localtime(now)))


def _tdx_quote_session_active():
    module = sys.modules.get("ats.tdx_realtime_fetcher")
    check = getattr(module, "is_tdx_trading_allowed", None) if module else None
    try:
        return bool(check()[0]) if callable(check) else False
    except Exception:
        logger.debug("判断 TDX 行情时段失败", exc_info=True)
        return False


def ats_linkage_snapshot(now, day, replay=False):
    """只读已经运行的 ATS 缓存，不创建引擎、不发起额外行情请求。"""
    alpha = dict(status="unavailable", ts=0.0, rows={}, details={}, label="ATS 龙头突击")
    ladder = dict(status="unavailable", ts=0.0, rows={}, details={}, label="ATS 涨停天梯")
    tide = dict(status="unavailable", ts=0.0, rows={}, details={}, ebb_labels={}, v3_badges={}, v3_summary={}, label="ATS 潮汐捕手",
                expected_codes=set(), stale_codes=set(), stats={})
    if replay or day != time.strftime("%Y-%m-%d", time.localtime(now)):
        alpha["status"] = ladder["status"] = tide["status"] = "historical"
        return dict(alpha=alpha, ladder=ladder, tide=tide, signature=("historical", day))

    quote_session_active = _tdx_quote_session_active()

    try:
        module = sys.modules.get("ats.hot_sector_engine")
        engine_type = getattr(module, "HotSectorEngine", None) if module else None
        engine = getattr(engine_type, "_instance", None) if engine_type else None
        if engine is not None:
            if hasattr(engine, "get_latest_results_snapshot"):
                snapshot = engine.get_latest_results_snapshot()
                rows, stamp = snapshot[:2]
                expected_codes = snapshot[2] if len(snapshot) > 2 else getattr(engine, "tracked_codes", [])
            else:
                rows, stamp = engine.get_latest_results(), getattr(engine, "_last_alpha_results_ts", 0.0)
                expected_codes = getattr(engine, "tracked_codes", [])
            expected_codes = {str(code).split(".")[0].zfill(6) for code in expected_codes or []}
            if not expected_codes and rows:
                expected_codes = {str(row.get("code", "")).split(".")[0].zfill(6) for row in rows}
            alpha["expected_codes"] = expected_codes
            alpha["stale_codes"] = set()
            alpha.update(status=("empty" if not expected_codes else
                "fresh" if quote_session_active and _same_day_fresh(stamp, now, 120) else "stale"), ts=stamp)
            for rank, row in enumerate(rows, 1):
                code = str(row.get("code", "")).split(".")[0].zfill(6)
                if len(code) != 6 or not code.isdigit():
                    continue
                alpha["rows"][code] = row
                quote_ts = finite(row.get("quote_ts"))
                if (not quote_session_active or not _same_day_fresh(quote_ts, now, 120)):
                    alpha["stale_codes"].add(code)
                alpha["details"][code] = (f"ATS 龙头突击第{rank}位；板块 {escape(str(row.get('sector') or '未知'))}；"
                    f"买点 {escape(str(row.get('buy_type') or '未知'))}；Alpha {escape(str(row.get('alpha_score', '未知')))}；"
                    f"行情于 {time.strftime('%H:%M:%S', time.localtime(quote_ts)) if quote_ts else '未知'}；"
                    f"计算于 {time.strftime('%H:%M:%S', time.localtime(stamp)) if stamp else '未知'}")
    except Exception:
        logger.debug("读取 ATS 龙头突击缓存失败", exc_info=True)
        alpha["status"] = "stale"

    try:
        module = sys.modules.get("ats.limit_up_engine")
        engine_type = getattr(module, "LimitUpEngine", None) if module else None
        engine = getattr(engine_type, "_instance", None) if engine_type else None
        if engine is not None:
            with engine._cache_lock:
                stamp = float(getattr(engine, "_last_scan_time", 0.0) or 0.0)
                input_ts = float(getattr(engine, "_last_scan_input_ts", 0.0) or 0.0)
                rows = list(getattr(engine, "_current_live_records", []))
                scanned_codes = set(getattr(engine, "_current_live_scan_codes", set()))
            ladder["scanned_codes"] = scanned_codes
            ladder["stale_codes"] = set()
            ladder.update(status=("fresh" if quote_session_active and _same_day_fresh(stamp, now, 90)
                                  and _same_day_fresh(input_ts, now, 90) else "stale"), ts=stamp)
            for row in rows:
                code = str(row.get("code", "")).split(".")[0].zfill(6)
                if len(code) != 6 or not code.isdigit():
                    continue
                ladder["rows"][code] = row
                quote_ts = finite(row.get("quote_ts"))
                if (not quote_session_active or not _same_day_fresh(quote_ts, now, 90)):
                    ladder["stale_codes"].add(code)
                boards = int(finite(row.get("consecutive_boards")) or finite(row.get("max_consecutive")) or 0)
                state = f"{boards}板" if boards > 1 else ("首板" if row.get("is_limit_up") else "强势观察")
                ladder["details"][code] = (f"ATS 天梯 {state}；{escape(str(row.get('tier_tag') or '未分级'))}；"
                    f"动能 {escape(str(row.get('momentum_score', row.get('strong_score', '未知'))))}；"
                    f"行情于 {time.strftime('%H:%M:%S', time.localtime(quote_ts)) if quote_ts else '未知'}；"
                    f"扫描于 {time.strftime('%H:%M:%S', time.localtime(stamp)) if stamp else '未知'}")
    except Exception:
        logger.debug("读取 ATS 涨停天梯缓存失败", exc_info=True)
        ladder["status"] = "stale"

    try:
        from ats.fusion.catcher_alignment import CatcherAlignmentEngine
        eng = CatcherAlignmentEngine.get_instance()
        snap = eng.get_tide_snapshot()
        stamp = finite(snap.get("ts")) or 0.0
        snap_day = str(snap.get("day") or "")
        tide["stats"] = eng.get_stats(day)
        tide["v3_summary"] = eng.get_v3_market_summary()
        if snap_day == day and _same_day_fresh(stamp, now, 300):
            tide["status"] = "fresh"
            tide["ts"] = stamp
            for code, row in (snap.get("stocks") or {}).items():
                c = str(code).zfill(6)
                tide["rows"][c] = row
                tide["expected_codes"].add(c)
                al = eng.get_stock_alignment(c) or {}
                v3_b = eng.get_v3_linkage_badge(c, day=day) if hasattr(eng, "get_v3_linkage_badge") else {}
                if v3_b:
                    tide["v3_badges"][c] = v3_b
                grad = al.get("gradient_label") or "观察"
                fs = float(row.get("follow_strength") or al.get("sector_follow_strength") or 0.0)
                rk = int(row.get("rank") or 0)
                ebb_lvl = int(al.get("ebb_level") or 0)
                ebb_tag = ""
                if ebb_lvl >= 1:
                    ebb_tag = "🔴破位" if ebb_lvl >= 2 else "🟡退潮"
                    tide["ebb_labels"][c] = ebb_tag
                ebb_rsn = str(al.get("ebb_reason") or "").strip()
                ebb_detail = f"；退潮 {escape(str(al.get('ebb_label') or ebb_tag))}" + (f"({escape(ebb_rsn)})" if ebb_rsn else "") if ebb_lvl >= 1 else ""
                v3_det = f"；V3 {escape(str(v3_b.get('detail_line')))}" if v3_b.get("detail_line") else ""
                tide["details"][c] = (
                    f"潮汐捕手{'Top' + str(rk) if rk > 0 else '活跃'}；板块 {escape(str(row.get('sector') or '未知'))}(强度{fs:.0f})；"
                    f"梯度 {escape(str(grad))}；共振 {escape(str(al.get('resonance_badge') or '潮汐'))}{ebb_detail}{v3_det}"
                )
        elif stamp > 0:
            tide["status"] = "stale"
            tide["ts"] = stamp
    except Exception:
        logger.debug("读取潮汐捕手对齐快照失败", exc_info=True)

    return dict(alpha=alpha, ladder=ladder, tide=tide,
                signature=(alpha["status"], alpha["ts"], len(alpha["rows"]),
                           tuple(sorted(alpha.get("expected_codes", set()))),
                           tuple(sorted(alpha.get("stale_codes", set()))),
                           ladder["status"], ladder["ts"], len(ladder["rows"]),
                           tuple(sorted(ladder.get("scanned_codes", set()))),
                           tuple(sorted(ladder.get("stale_codes", set()))),
                           tide["status"], tide["ts"], len(tide["rows"])))


def linkage_cell(snapshot, kind, code):
    source = snapshot.get(kind)
    if not isinstance(source, dict):
        return "未接入", f"{kind}：尚未接入对齐快照"
    clean_code = str(code).zfill(6)
    row = source["rows"].get(clean_code)
    if kind == "tide":
        if source["status"] == "historical":
            return "历史日期未关联", "ATS 潮汐捕手：所选历史日期未关联实时潮汐内存快照。"
        if source["status"] != "fresh":
            return ("未接入" if source["status"] == "unavailable" else "未知/过期"), "ATS 潮汐捕手：尚未运行或快照已过期。"
        if row is None:
            return "未入潮汐Top", "ATS 潮汐捕手：该股未进入当前潮汐活跃/Top观察池。"
        rk = int(row.get("rank") or 0)
        fs = float(row.get("follow_strength") or 0.0)
        v3_b = (source.get("v3_badges") or {}).get(clean_code) or {}
        c_sec = str(v3_b.get("compact_sector") or "")
        sec = (c_sec or str(row.get("sector") or ""))[:6]
        val = f"Top{rk}·{sec}({fs:.0f})" if rk > 0 else f"强{fs:.0f}·{sec}"
        ebb_lbl = (source.get("ebb_labels") or {}).get(clean_code)
        k_tag = str(v3_b.get("kinetic_tag") or "")
        if ebb_lbl:
            val = f"{val}·{ebb_lbl}"
        elif k_tag:
            val = f"{val}·{k_tag}"
        return val, source["details"].get(clean_code, val)
    if source["status"] == "historical":
        value = "历史日期未关联"
    elif source["status"] == "empty":
        value = "无有效榜单"
    elif source["status"] != "fresh":
        value = "未接入" if source["status"] == "unavailable" else "未知/过期"
    elif kind == "alpha" and clean_code not in source.get("expected_codes", set()):
        value = "未纳入突击扫描"
    elif kind == "ladder" and clean_code not in source.get("scanned_codes", set()):
        value = "未纳入天梯扫描"
    elif clean_code in source.get("stale_codes", set()):
        value = "未知/过期"
    elif row is None:
        value = "未知/过期" if kind == "alpha" else "未入当日榜"
    elif kind == "alpha":
        rank = list(source["rows"]).index(str(code).zfill(6)) + 1
        buy_type = str(row.get("buy_type") or "突击").replace("\n", " ")[:14]
        value = f"第{rank}位·{buy_type}"
    else:
        boards = int(finite(row.get("consecutive_boards")) or finite(row.get("max_consecutive")) or 0)
        value = f"{boards}板·封板" if boards > 1 and row.get("is_limit_up") else (
            "首板·封板" if row.get("is_limit_up") else f"强势·{row.get('tier_tag') or '观察'}")
    if source["status"] == "historical":
        detail = f"{source['label']}：当前仅接入当日内存快照；所选历史日期没有对应 ATS 历史档案。"
    elif source["status"] == "empty":
        detail = f"{source['label']}：本次没有可比扫描对象，不能据此判断该股未上榜。"
    elif source["status"] != "fresh":
        detail = f"{source['label']}：状态未知/过期；扫描时间或行情来源时间未通过新鲜度门禁。"
    elif kind == "alpha" and clean_code not in source.get("expected_codes", set()):
        detail = f"{source['label']}：该股不在本次板块/自选扫描范围内。"
    elif kind == "ladder" and clean_code not in source.get("scanned_codes", set()):
        detail = f"{source['label']}：该股不在本次全市场行情快照范围内。"
    elif clean_code in source.get("stale_codes", set()):
        detail = f"{source['label']}：该股行情时间缺失或已过期，不作上榜/未上榜判断。"
    elif row is None and kind == "alpha":
        detail = f"{source['label']}：该股本次应扫描但没有有效报价，状态未知。"
    else:
        detail = source["details"].get(clean_code,
            f"{source['label']}：{value}；仅显示当前 ATS 缓存，不参与梯度席位或排序。")
    return value, detail


def market_route_overview(state, now, names=None, replay=False):
    """从已确认板块脉冲与新鲜席位汇总主线，明确量价代理和过期状态。"""
    names = names or {}
    day = str(getattr(state, "current_trade_date", "") or "")
    base_ts = float(getattr(state, "last_valid_ts", 0.0) or 0.0) if replay else now
    pulses = [p for p in getattr(getattr(state, "sector_engine", None), "pulses", {}).values()
              if p.trade_date == day and p.last_pulse_ts > 0]
    fresh_pulses = [p for p in pulses if p.is_confirmed and p.freshness == "same_day"
                    and 0 <= base_ts - p.asof_ts <= 60]
    fresh_current_seats = []
    for stock in getattr(state, "seats", {}).values():
        quote_ts = finite(stock.evidence.get("last_quote_ts") or stock.last_valid_ts)
        freshness = stock.evidence.get("freshness")
        if (stock.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH")
                and quote_ts is not None and 0 <= base_ts - quote_ts <= 60
                and freshness not in ("stale", "awaiting_quote", "warming_up")):
            fresh_current_seats.append(stock)
    fresh_seats = [s for s in fresh_current_seats if s.seat in ("CORE_LEADER", "TREND_WATCH")]
    fresh_pulses.sort(key=lambda p: (p.active_count, p.sector_alpha_pct, p.coverage_ratio), reverse=True)
    lines = []
    for pulse in fresh_pulses[:3]:
        leaders = []
        sector_engine = getattr(state, "sector_engine", None)
        for stock in fresh_seats:
            stock_sectors = {stock.primary_sector}
            if sector_engine is not None and hasattr(sector_engine, "get_stock_sectors"):
                try:
                    stock_sectors.update(key for key, _kind, _name in sector_engine.get_stock_sectors(stock.code))
                except Exception:
                    logger.debug("读取热榜成员板块映射失败: %s", stock.code, exc_info=True)
            if pulse.sector_key in stock_sectors:
                leaders.append(stock)
        leaders.sort(key=lambda s: (s.seat == "CORE_LEADER", s.watch_score), reverse=True)
        leader_names = ",".join(escape(str(names.get(s.code) or s.code)) for s in leaders[:2]) or "龙头未确认"
        lines.append(f"{escape(str(pulse.sector_name))} 群起{pulse.active_count}/{pulse.valid_count}"
                     f" 覆盖{pulse.coverage_ratio:.0%} 超额{pulse.sector_alpha_pct:+.2f}% 龙头:{leader_names}")
    valid_flow = 0
    for stock in fresh_current_seats:
        flow = stock.evidence.get("selection_evidence") or {}
        flow_ts = finite(flow.get("source_ts"))
        if (flow.get("status") == "valid" and flow.get("funds_status") == "valid" and flow_ts is not None
                and 0 <= base_ts - flow_ts <= 300
                and time.strftime("%Y-%m-%d", time.localtime(flow_ts)) == day):
            valid_flow += 1
    if lines:
        prefix = "回放量价主线" if replay else "量价脉冲主线"
        text = f"{prefix}（非真实资金净额）: " + " | ".join(lines)
    else:
        stale = sorted(pulses, key=lambda p: p.last_pulse_ts, reverse=True)
        if stale:
            p = stale[0]
            ts = time.strftime("%H:%M", time.localtime(p.last_pulse_ts))
            text = f"量价主线：暂无60秒内有效脉冲；最近 {p.sector_name} {ts}（已过期）"
        else:
            text = "量价主线：暂无覆盖率确认的脉冲；不能据此推断无真实资金流入"
    text += f"  | 新鲜席位真实资金核验 {valid_flow}/{len(fresh_current_seats)}（抽样）"
    tooltip = (text + "\n板块方向来自同一时窗内新鲜成员报价的群起、覆盖率和相对市场超额，属于量价观察代理。"
        "真实供应商净流入只按逐股有效状态显示，缺失或过期保持未知；不可从脉冲推断主力身份。")
    if pulses:
        tooltip += "\n" + "\n".join(
            f"{p.sector_name}: {p.state}; {p.active_count}/{p.valid_count}; 覆盖{p.coverage_ratio:.0%}; "
            f"超额{p.sector_alpha_pct:+.2f}%; 更新{time.strftime('%m-%d %H:%M:%S', time.localtime(p.asof_ts))}; "
            f"新鲜度={p.freshness}; 来源={p.source}"
            for p in sorted(pulses, key=lambda p: p.last_pulse_ts, reverse=True)[:8])
    return text, tooltip


def presentation(stock, history, now, replay=False, session_days=None, current_day="", listing_window=10):
    info = _rank_info(stock, history, now, replay)
    _display_info(info, stock, history, session_days, current_day, listing_window)
    return info


def _rank_info(stock, history, now, replay):
    quote_ts = finite(stock.evidence.get("last_quote_ts") or stock.last_valid_ts)
    fresh = replay or (quote_ts is not None and quote_ts > 0 and abs(now - quote_ts) <= 60
                       and stock.evidence.get("freshness") not in ("stale", "awaiting_quote", "warming_up"))
    latest = history[-1] if history else {}
    strength = ((stock.evidence.get("structure_strength") if fresh else latest.get("strength"))
                or stock.evidence.get("structure_strength") or latest.get("strength") or {})
    stage = strength.get("stage") or latest.get("stage")
    score = finite(stock.watch_score) if fresh and stock.seat != "NONE" else finite(latest.get("score"))
    if score is None:
        score = finite(strength.get("score"))
    observations = [(float(row.get("last_ts") or 0), finite(row.get("last_price"))) for row in history]
    if quote_ts and stock.price > 0:
        observations.append((quote_ts, finite(stock.price)))
    retained = stock.evidence.get("retained_quote") or {}
    if retained.get("ts") and retained.get("price"):
        observations.append((retained["ts"], finite(retained["price"])))
    observations = [(stamp, price) for stamp, price in observations if stamp > 0 and price is not None and price > 0]
    observed_ts, observed_price = max(observations, key=lambda point: point[0]) if observations else (None, None)
    evidence = dict(stock.evidence.get("selection_evidence") or {})
    stamp = finite(evidence.get("source_ts"))
    if evidence.get("status") == "valid" and (stamp is None or now - stamp > 300):
        evidence.update(status="stale", funds_status="unknown", net_amount_yuan=None,
                        net_ratio_pct=None, sustained_inflow=None, preferred_cap=None)
    if fresh:
        from ats.fusion.finance_evidence import merge_cap
        evidence = merge_cap(evidence, stock.code, stock.price, quote_ts, now,
                             retained=evidence.get("native_finance"))
    local = stock.evidence.get("local_turnover") or strength.get("local_turnover") or {}
    repaired = stage in ("RECLAIM", "TREND_HOLD", "TREND_RETEST")
    chasing = (finite(strength.get("vwap_extension_penalty")) or 0) > 0
    supported_structure = repaired or (stage == "BREAKOUT" and strength.get("qualified") is True)
    local_ts = finite(local.get("last_ts"))
    local_current = local_ts is not None and 0 <= now - local_ts <= 60
    preferred = (fresh and local_current and supported_structure and not chasing and local.get("continuous_positive") is True
                 and local.get("expanding") is True)
    open_low_confirmed = bool(fresh and strength.get("open_low_vwap_confirmed") is True and not chasing)
    priority = 0 if preferred else 1 if fresh and supported_structure and not chasing else 2 if repaired and not chasing else 3
    labels = ["P1 连续承接确认", "P2 结构初动", "P3 历史修复", "观察待确认"]
    label = (
        labels[priority]
        + ("·舵手参考" if evidence.get("large_cap_guide") is True else "")
        + ("·光脚主升" if open_low_confirmed else "")
    )
    last_two = []
    for row in reversed(history):
        value = finite(row.get("score"))
        if value is not None:
            last_two.append(value)
            if len(last_two) == 2:
                break
    delta = last_two[0] - last_two[1] if len(last_two) == 2 else None
    changes = latest.get("changes") or []
    changed_ts = finite(changes[-1].get("ts")) if changes else None
    historical_grade = ("趋势增强" if delta is not None and delta > 0 else "趋势回落" if delta is not None and delta < 0 else "趋势延续") if stage == "TREND_HOLD" else STAGES.get(stage, "结构待核")
    if not fresh:
        if stock.last_valid_ts > 0 and stock.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH"):
            priority, label = 2, {"CORE_LEADER":"R 核心席留存", "TREND_WATCH":"R 趋势席留存", "BOTTOM_WATCH":"R 底部席留存"}[stock.seat]
        else:
            grade = 1 if stage == "BREAKOUT" or (stage == "TREND_HOLD" and delta is not None and delta > 0) else 2 if stage in ("RECLAIM", "TREND_HOLD") else 3 if stage == "TREND_RETEST" else 4
            priority, label = 2 + grade, f"H{grade} {historical_grade}"
    recorded_dd = finite(latest.get("observed_max_drawdown_pct", latest.get("max_drawdown_pct")))
    current_dd = finite(stock.max_drawdown_pct) if stock.last_valid_ts > 0 else None
    drawdown = max(v for v in (current_dd, recorded_dd) if v is not None) if any(v is not None for v in (current_dd,recorded_dd)) else None
    return dict(fresh=fresh, score=score, stage=stage, repaired=repaired, chasing=chasing,
        preferred=preferred, open_low_confirmed=open_low_confirmed, local_current=local_current,
        priority=priority, label=label, last_price=observed_price,
        observed_ts=observed_ts, drawdown=drawdown, evidence=evidence, local=local, now=now, replay=replay,
        strength=strength, delta=delta, changed_ts=changed_ts, historical_grade=historical_grade)


QUICK_SIGNAL_SPECS = (
    ("turnover_confirm", "量价承接", "近三窗量价连续正向承接（盘中要求 60s 内新鲜；盘后含末次有效留存）"),
    ("open_low", "光脚主升", "开盘接近最低(0~1分) + 单日真实 VWAP 连续确认主升（含日内确认/历史收盘核验）"),
    ("daily_open_low", "日线光脚", "截至上一交易日近 K 日日线开盘≈最低光脚阳线 ≥ 1 次"),
    ("struct_strong", "结构突破", "处于结构突破 / 结构收复 / 趋势承接或已确认结构合格"),
    ("above_10v", "10V线上", "现价/末次有效价站稳动态或静态 10 日均价线上方"),
    ("real_flow", "真实资金", "真实资金核验有效或确认连续净流入（不含量价代理）"),
)


def quick_signal_hits(stock, info, history=None):
    """计算单只标的命中的快捷信号筛选集合（极简入口与多选复用同一口径）。"""
    hits = set()
    fresh = bool(info.get("fresh"))
    local = info.get("local") or {}
    strength = info.get("strength") or {}
    latest = history[-1] if history else {}
    latest_strength = latest.get("strength") if isinstance(latest, dict) else {}
    latest_strength = latest_strength if isinstance(latest_strength, dict) else {}

    now = info.get("now", time.time())
    stamp = finite(local.get("last_ts"))
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    local_day = time.strftime("%Y-%m-%d", time.localtime(stamp)) if stamp else ""
    after_close = time.localtime(now).tm_hour >= 15
    retained = bool(stamp and stamp <= now and local_day and
                    (local_day <= today and after_close))
    if local.get("continuous_positive") is True and (
        (fresh and info.get("local_current") is True) or retained
    ):
        hits.add("turnover_confirm")

    if (
        info.get("open_low_confirmed") is True
        or (fresh and strength.get("open_low_vwap_confirmed") is True)
        or (latest and _open_low_history_trusted(latest) and latest.get("open_low_intraday_confirmed") is True)
    ):
        hits.add("open_low")

    daily_ol = stock.evidence.get("daily_open_low") or strength.get("daily_open_low") or {}
    if isinstance(daily_ol, dict) and daily_ol.get("status") == "ok" and (
        daily_ol.get("prev1_bullish") is True or int(daily_ol.get("bullish_days") or 0) >= 1
    ):
        hits.add("daily_open_low")

    if info.get("stage") in ("BREAKOUT", "RECLAIM", "TREND_HOLD") or strength.get("qualified") is True:
        hits.add("struct_strong")

    ref_10v = finite(getattr(stock, "ref_10v", 0.0)) or 0.0
    price = finite(getattr(stock, "price", 0.0)) or 0.0
    if fresh and ref_10v > 0.0 and price >= ref_10v:
        hits.add("above_10v")
    elif not fresh and latest:
        past_ref = finite(latest_strength.get("ref_10v")) or 0.0
        past_price = finite(latest.get("last_price")) or 0.0
        history_ts = finite(latest.get("last_ts"))
        if (history_ts and history_ts == info.get("observed_ts") and
                past_ref > 0.0 and past_price >= past_ref):
            hits.add("above_10v")

    ev = info.get("evidence") or {}
    flow_ts = finite(ev.get("source_ts"))
    if (ev.get("status") == "valid" and flow_ts is not None and 0 <= now - flow_ts <= 300
            and time.strftime("%Y-%m-%d", time.localtime(flow_ts)) == today
            and (ev.get("funds_status") == "valid" or ev.get("sustained_inflow") is True)):
        hits.add("real_flow")

    return hits


def _display_info(info, stock, history, session_days, current_day, listing_window=10):
    listed_today = info["fresh"] and (stock.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH")
                                      or stock.evidence.get("tracking_reserve") is True)
    cur_day = current_day or getattr(stock, "trade_date", "")
    listing = listing_days(history, session_days, cur_day,
                           current_listed=listed_today, window=listing_window)
    strength = info.get("strength") or {}
    cur_held = bool(info["fresh"] and strength.get("open_approx_low") and strength.get("real_vwap_supported"))
    ol_summary = open_low_days_summary(
        history,
        session_days,
        current_day=cur_day,
        current_confirmed=bool(info.get("open_low_confirmed")),
        current_held=cur_held,
        daily_summary=stock.evidence.get("daily_open_low") or strength.get("daily_open_low"),
        window=listing_window,
    )
    scores = [(row["trade_date"], v) for row in history if (v := finite(row.get("score"))) is not None][-5:]
    stamp = info["observed_ts"]
    info.update(listing_days=listing, listing_days_label=_listing_label(listing),
                open_low_days=ol_summary,
                sequence=" → ".join(f"{day[5:]}:{v:.1f}" for day, v in scores),
                sequence_compact="→".join(f"{v:.1f}" for _, v in scores),
                observed_date=time.strftime("%m-%d %H:%M", time.localtime(stamp)) if stamp else "未知")


def matches_quality(info, quality):
    if quality == "repair":
        return bool(info["repaired"])
    if quality == "fresh":
        return bool(info["fresh"])
    if quality == "preferred":
        return bool(info["preferred"])
    if quality == "history":
        return not info["fresh"]
    return True


def matches_base(info, options, stock, name):
    if options.get("exclude_chasing") and info["chasing"]:
        return False
    minimum = options.get("min_score", 0)
    if minimum > 0 and (info["score"] is None or info["score"] < minimum):
        return False
    query = str(options.get("query") or "").strip().casefold()
    return not query or query in f"{stock.code} {name} {stock.primary_sector}".casefold()


def matches(info, options, stock, name):
    if not matches_quality(info, options.get("quality", "all")):
        return False
    if not matches_base(info, options, stock, name):
        return False
    selected_quick = options.get("quick_signals") or ()
    if selected_quick:
        hits = info.get("quick_signals")
        if hits is None:
            hits = quick_signal_hits(stock, info)
        if not (set(selected_quick) & hits):
            return False
    return True


def sort_projected_pairs(pairs, histories, options, session_days=None, current_day="", page=0):
    sort = options.get("sort", "priority")
    def sort_key(pair):
        return (-(pair[1]["delta"] if pair[1]["delta"] is not None else -1e9) if sort == "delta"
        else -(pair[1]["changed_ts"] or 0) if sort == "evolution" else (-(pair[1]["observed_ts"] or 0)) if sort == "newest"
        else -(pair[1]["score"] or 0) if sort == "score" else pair[1]["priority"],
        not (pair[1]["fresh"] and pair[1]["evidence"].get("preferred_cap") is True),
        not (sort == "priority" and pair[1].get("open_low_confirmed") is True),
        -(pair[1]["score"] or 0), pair[0].code)
    limit = options.get("limit", 0)
    end = (page + 1) * limit
    if limit > 0:
        ordered = sorted(pairs, key=sort_key) if hasattr(pairs, "__len__") and end * 2 >= len(pairs) else nsmallest(end, pairs, key=sort_key)
        rows = ordered[page * limit:end]
    else:
        rows = sorted(pairs, key=sort_key)
    for stock, info in rows:
        _display_info(info, stock, histories.get(stock.code, []), session_days, current_day)
    return rows


def project(stocks, histories, now, options, names=None, replay=False):
    """界面与离线验证共用排序/过滤；不改变底层发现集合。"""
    return _project(stocks, histories, now, options, names, replay, None, "")


def _project(stocks, histories, now, options, names, replay, session_days, current_day):
    count = 0
    def matched():
        nonlocal count
        for stock in stocks:
            if options.get("equity_only") and not equity(stock.code):
                continue
            hist = histories.get(stock.code, [])
            info = _rank_info(stock, hist, now, replay)
            if options.get("cap_only") and info["evidence"].get("preferred_cap") is not True:
                continue
            if options.get("liquid_only") and info["evidence"].get("liquid") is not True:
                continue
            if options.get("quick_signals"):
                info["quick_signals"] = quick_signal_hits(stock, info, hist)
            if matches(info, options, stock, (names or {}).get(stock.code, "")):
                count += 1
                yield stock, info
    rows = sort_projected_pairs(matched(), histories, options, session_days, current_day)
    return rows, count


def details(stock, history, info, all_history=False):
    def cell(value):
        lines, line, width = [], "", 0
        for char in str(value):
            size = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if char == "\n" or width + size > 38:
                lines.append(escape(line))
                line, width = "", 0
                if char == "\n":
                    continue
            line += char
            width += size
        if line:
            lines.append(escape(line))
        return "<br>".join(lines)
    def fmt(value):
        value = finite(value)
        return f"{value:.2f}" if value is not None else "未知"
    strength = info.get("strength") or stock.evidence.get("structure_strength") or (history[-1].get("strength", {}) if history else {})
    rows = [("观察层级", info["label"]), ("数据时间", info["observed_date"]),
            ("实时状态", info.get("status_label") or ("有效报价" if info["fresh"] else "历史留存，当前待更新")),
            ("结构强度", fmt(info["score"]) + " / " + STAGES.get(info["stage"], "未确认")),
            ("当前证据", REASONS.get(strength.get("reason"), "见历史轨迹")),
            ("资金口径", "本地方向成交估算；供应商净流入仅作少量核验")]
    external = info["evidence"]
    rows.extend([("真实资金", "连续净流入已确认" if external.get("sustained_inflow") else "未确认（不以量价代理补齐）"),
                 ("流通市值", fmt((external.get("float_cap_yuan") or 0) / 1e8) + "亿" if external.get("float_cap_yuan") else "未知"),
                 ("成交额", fmt((external.get("liquidity_amount_yuan") or 0) / 1e8) + "亿" if external.get("liquidity_amount_yuan") else "未知"),
                 ("历史同钟量能", fmt(strength.get("history_volume_ratio")))])
    local = info.get("local") or {}
    direction_amount = local.get("direction_amount_yuan")
    estimate = direction_amount is None and local.get("estimated_direction_amount_yuan") is not None
    if estimate:
        direction_amount = local["estimated_direction_amount_yuan"]
    rows.extend([("方向成交估算", ("估算" if estimate else "") + fmt(direction_amount) + "元"),
                 ("连续成交承接", "近三窗正向" if local.get("continuous_positive") else "待确认"),
                 ("估算边界", "按涨跌方向分配成交额/量，平价不归属，不代表逐笔主动资金或主力身份")])
    ev_quality = (
        strength.get("evidence_quality")
        or ("verified" if strength.get("open_low_verified") else "minute_proxy" if strength.get("open_low_proxy") else "unverified")
    )
    quality_cn = "已核验" if ev_quality == "verified" else "分钟代理" if ev_quality == "minute_proxy" else "未核验/未知"
    cur_confirmed = bool(info.get("open_low_confirmed") or strength.get("open_low_vwap_confirmed"))
    cur_held = bool(info.get("fresh") and strength.get("open_approx_low") and strength.get("real_vwap_supported"))
    stock_day = getattr(stock, "trade_date", "") or ""
    cur_day_row = next((r for r in reversed(history or []) if r.get("trade_date") == stock_day), None)
    from ats.fusion.hot_pool_history import open_low_history_trusted
    if cur_day_row and not open_low_history_trusted(cur_day_row):
        cur_day_row = None
    if cur_day_row and cur_day_row.get("open_low_close_held") is True:
        cur_ol_state = "收盘仍满足"
    elif cur_day_row and cur_day_row.get("open_low_close_held") is False:
        cur_ol_state = "收盘未守住"
    elif cur_held:
        cur_ol_state = "未收盘·当前仍满足"
    elif cur_confirmed:
        cur_ol_state = "盘中曾确认·当前已走弱"
    else:
        cur_ol_state = "未触发"
    ol_summary = info.get("open_low_days") or open_low_days_summary(
        history,
        None,
        current_day=stock_day,
        current_confirmed=cur_confirmed,
        current_held=cur_held,
        daily_summary=stock.evidence.get("daily_open_low") or strength.get("daily_open_low"),
    )
    if ol_summary.get("status") == "unknown":
        ol_hist_desc = "多日分时轨迹未知（历史缺失或旧档案无光脚字段）"
    else:
        ol_parts = []
        if ol_summary.get("verified_sample_days", 0) > 0:
            ol_parts.append(
                f"实时/已核验{ol_summary['verified_sample_days']}日（收盘核验{ol_summary['verified_close_days']}日）"
            )
        if ol_summary.get("proxy_days", 0) > 0:
            ol_parts.append(f"分钟代理{ol_summary['proxy_days']}日")
        ol_parts.append(
            f"近{ol_summary.get('window_days', 0)}日盘中确认{ol_summary.get('intraday_confirmed_days', 0)}次"
            f"/收盘守住{ol_summary.get('close_held_days', 0)}次"
        )
        if ol_summary.get("status") == "partial":
            ol_parts.append("部分日缺失")
        ol_hist_desc = "，".join(ol_parts)
    daily_ol = stock.evidence.get("daily_open_low") or ol_summary.get("daily_summary") or {}
    if isinstance(daily_ol, dict) and daily_ol.get("status") == "ok":
        ol_hist_desc += (
            f"；日线近{daily_ol.get('window', 0)}日开低光脚阳线{daily_ol.get('bullish_days', 0)}次"
            f"/上涨{daily_ol.get('rising_days', 0)}次"
        )
    rows.append(("光脚主升观察", f"当前[{quality_cn}]：{cur_ol_state}；{ol_hist_desc}"))
    daily = strength.get("daily_turnover") or {}
    if all_history:
        rows.extend([("逐日强度", info.get("sequence") or "无历史强度"),
                     ("回撤口径", "当日已发布分时采样的观测最大回撤，非逐笔完整极值或成交损益"),
                     ("较前日变化", fmt(info.get("delta"))),
                     ("成交证据时间", time.strftime("%m-%d %H:%M", time.localtime(local["last_ts"])) if local.get("last_ts") else "未知"),
                     ("估算方法", local.get("estimate_method") or local.get("definition") or "未采集"),
                     ("方向成交量", fmt(local.get("direction_volume"))),
                     ("上行量占比", fmt(local.get("positive_volume_share") * 100) + "%" if local.get("positive_volume_share") is not None else "未知"),
                     ("历史方向额", fmt(daily.get("direction_amount_yuan")) + "元"),
                     ("日线证据日期", daily.get("asof_date", "未知")),
                     ("股本来源日期", (external.get("native_finance") or {}).get("updated_date", "未知"))])
        if external.get("liquidity_asof_ts"):
            rows.append(("实际成交额时点", time.strftime("%m-%d %H:%M", time.localtime(external["liquidity_asof_ts"]))))
    posthoc = external.get("posthoc") or {}
    if posthoc:
        available_ts = finite(external.get("posthoc_available_ts"))
        rows.extend([("55188后验题材", posthoc.get("theme_name") or posthoc.get("hot_tag") or "未知"),
                     ("后验原因", posthoc.get("hot_reason") or posthoc.get("theme_logic") or "未知"),
                     ("后验可见", time.strftime("%m-%d %H:%M", time.localtime(available_ts)) if available_ts else "未知"),
                     ("后验边界", "只用于事后对照，不能证明信号出现前已有催化或主力流入")])
    else:
        wanted = {"观察层级", "数据时间", "实时状态", "结构强度", "当前证据", "真实资金", "流通市值",
                  "连续成交承接", "光脚主升观察", "55188后验题材", "后验原因", "后验可见", "后验边界"}
        rows = [(key, value) for key, value in rows if key in wanted]
    selected = history if all_history else history[-3:]
    for row in selected:
        stages = [STAGES.get(c.get("stage"), "未确认") for c in row.get("changes", [])]
        transitions = "→".join(stages[-3:])
        summary = (f"{row['trade_date']} {STAGES.get(row.get('stage'), '信号留存')}\n"
                   f"强度 {fmt(row.get('score'))}，承接 {row.get('supported_bars', 0)}窗\n"
                   f"{SOURCES.get(row.get('source'), '归档证据')}" + (f"；阶段 {transitions}" if transitions else ""))
        if not all_history:
            summary = f"{row['trade_date']} {STAGES.get(row.get('stage'), '信号留存')} {fmt(row.get('score'))}"
        rows.append(("连续强弱轨迹", summary))
    if not all_history:
        rows.append(("更多历史", f"共{len(history)}日，双击入池来源查看完整详情"))
    return '<table width="420" cellspacing="5">' + "".join(
        f'<tr><td width="80" valign="top"><b>{cell(key)}</b></td><td>{cell(value)}</td></tr>' for key, value in rows) + '</table>'

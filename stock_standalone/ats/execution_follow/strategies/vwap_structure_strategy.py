# -*- coding: utf-8 -*-
"""
ats/execution_follow/strategies/vwap_structure_strategy.py
----------------------------------------------------------
核心策略 v1：VWAPMultiDayStructureStrategy
融合：
- tdd 日线宏观定位（九转 td_sell/td_buy、通道位置/斜率、支撑阻力反转位、连阳天数）
- 多日 VWAP 排列与粘合度（VW / 3V / 5V / 10V / 20V）
- 严格因果分时结构（反抽 VWAP 受阻黄圈计数、波峰递降通道、均价斜率）
- 成交量 / 归一化虚拟换手比 / 连续 OBV(30) 背离与下穿力竭识别
"""

from __future__ import annotations

from typing import Any, Dict, List

from ats.execution_follow.contracts import (
    ACT_BUY_SETUP,
    ACT_BUY_TRIGGER,
    ACT_EXIT_ALL,
    ACT_HOLD,
    ACT_REDUCE_33,
    ACT_REDUCE_50,
    ACT_WATCH,
    DAILY_ZONE_BEAR_PRESSURE,
    DAILY_ZONE_HIGH_EXHAUSTION,
    PHASE_EXIT_URGENT,
    PHASE_EXIT_URGENT_RESIDUAL,
    PHASE_REDUCED_1,
    URG_P0,
    URG_P1,
    URG_P2,
    URG_P3,
    FollowPositionState,
    MultiDayVWAPFeatures,
    StrategySignal,
    is_wide_limit_board,
    round_sell_shares,
)
from ats.execution_follow.pendulum_escape import (
    detect_pendulum_escape_bar,
    is_strong_uptrend_pullback_shield,
)
from ats.execution_follow.strategy_base import BaseFollowStrategy


class VWAPMultiDayStructureStrategy(BaseFollowStrategy):
    """多日+分时 VWAP 结构与量/换手/OBV 力竭跟单策略。"""

    strategy_id = "vwap_multiday_structure"
    display_name = "多日VWAP结构·量价OBV力竭"
    version = "1.0.0"
    description = (
        "基于 tdd 日线定位 + RAMDisk 多日 VWAP (VW/3V/5V/10V/20V) + "
        "反抽受阻黄圈 + 归一化换手与 OBV(30) 背离力竭的机械跟单策略。"
    )

    def default_params(self) -> Dict[str, Any]:
        return {
            "entry_mode": "tail_priority",          # tail_priority (14:25~14:57) | all_day
            "tail_start_hhmm": 1425,
            "tail_end_hhmm": 1457,
            "band_spread_max_pct": 2.5,             # 买点多日 VWAP 粘合度上限 (%)
            "buy_vwap_bias_max_pct": 1.5,           # 买点距当日 VWAP 最大乖离 (%)
            "buy_anti_chase_vwap_pct": 2.2,         # 追高拦截 VWAP 乖离 (%)
            "buy_anti_chase_v5_pct": 4.5,           # 追高拦截 5V 乖离 (%)
            "buy_max_consec_up_days": 5,            # 连阳拦截天数
            "buy_max_td_sell": 7,                   # 九转卖拦截阈值
            "buy_min_virt_turnover": 1.15,          # 买点最小虚拟换手比
            "buy_max_virt_turnover": 3.2,           # 买点最大虚拟换手比
            "open_guard_hhmm": 942,                 # 开盘波动保护结束时间
            "hard_stop_10cm_pct": -3.5,             # 10cm 硬止损 (%)
            "hard_stop_20cm_pct": -5.0,             # 20cm/30cm 硬止损 (%)
            "tp_peak_pnl_trigger_pct": 3.0,         # 冲高止盈启动浮盈阈值 (%)
            "tp_below_vw_mins": 3,                  # 冲高破 VWAP 确认分钟数
            "stall_virt_turnover": 2.2,             # 高换手滞涨阈值
            "stall_drawdown_pct": 2.0,              # 冲高回落派发阈值 (%)
            "reject_reduce_count": 2,               # 反抽 VWAP 受阻减半次数
            "break_vw_slope_15m": -0.06,            # 双线破位清仓 VWAP 15m 斜率上限 (%)
            "break_below_vw_mins": 5,               # 双线破位持续分钟确认
            "reduced_exit_below_vw_mins": 15,       # 已减仓后续弱清仓分钟数
            "repeat_alert_interval_sec": 90,        # P0 未执行复鸣间隔 (秒)
            "observer_lot_max_shares": 100,         # 小仓观察组股数上限
        }

    def param_metadata(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "entry_mode", "label": "买入时段模式", "type": "choice",
                "choices": ["tail_priority", "all_day"],
                "help": "tail_priority: 14:25~14:57 尾盘强触发, 盘中仅弱提醒; all_day: 全天触发",
            },
            {
                "key": "band_spread_max_pct", "label": "多日均价带粘合上限(%)", "type": "float",
                "min": 0.5, "max": 8.0, "step": 0.1,
                "help": "3V/5V/10V/20V 最大带宽占比，越小越收敛",
            },
            {
                "key": "buy_anti_chase_v5_pct", "label": "防追高 5V 偏离上限(%)", "type": "float",
                "min": 1.5, "max": 12.0, "step": 0.5,
                "help": "股价高于 5V 超过该比例时拦截买入",
            },
            {
                "key": "buy_max_td_sell", "label": "日线九转高点拦截(>=)", "type": "int",
                "min": 5, "max": 13, "step": 1,
                "help": "td_sell 达到该值视为末端力竭禁止追高",
            },
            {
                "key": "hard_stop_10cm_pct", "label": "10cm 硬止损(%)", "type": "float",
                "min": -10.0, "max": -1.0, "step": 0.5,
                "help": "全时段（含开盘）无条件清仓阈值",
            },
            {
                "key": "hard_stop_20cm_pct", "label": "20cm/30cm 硬止损(%)", "type": "float",
                "min": -12.0, "max": -1.5, "step": 0.5,
                "help": "双创/北交所全时段无条件清仓阈值",
            },
            {
                "key": "tp_peak_pnl_trigger_pct", "label": "冲高锁盈启动浮盈(%)", "type": "float",
                "min": 1.0, "max": 15.0, "step": 0.5,
                "help": "曾浮盈达到该比例且破当日 VWAP 触发减 1/3",
            },
            {
                "key": "stall_virt_turnover", "label": "高换手滞涨阈值(x)", "type": "float",
                "min": 1.2, "max": 6.0, "step": 0.1,
                "help": "时间归一化虚拟换手比超过该值且冲高回落破 VWAP 触发减半",
            },
            {
                "key": "reject_reduce_count", "label": "反抽VWAP受阻减半次数", "type": "int",
                "min": 1, "max": 5, "step": 1,
                "help": "图2黄圈反抽受阻累计次数阈值",
            },
            {
                "key": "break_vw_slope_15m", "label": "破位清仓VW斜率上限(%)", "type": "float",
                "min": -0.5, "max": 0.0, "step": 0.01,
                "help": "15分钟 VWAP 斜率低于该负值确认下倾压制",
            },
            {
                "key": "repeat_alert_interval_sec", "label": "P0未执行复鸣间隔(秒)", "type": "int",
                "min": 30, "max": 600, "step": 15,
                "help": "清仓信号未确认执行时语音/弹窗复鸣周期",
            },
        ]

    # ── 买点评估 ──────────────────────────────────────────────────────────────
    def evaluate_entry(
        self, feat: MultiDayVWAPFeatures, now_ts: float
    ) -> StrategySignal:
        p = self.params
        if not feat.is_valid or feat.price <= 0.0 or feat.vw_today <= 0.0:
            return StrategySignal(
                code=feat.code, strategy_id=self.strategy_id,
                action=ACT_WATCH, urgency=URG_P3,
                rule_id="NO_VALID_QUOTE", rule_tag="数据待就绪",
                reason_cn=feat.data_note or "缺少有效实时报价或当日 VWAP",
                timestamp=now_ts,
            )

        daily = feat.daily
        zone = daily.daily_zone if daily else "UNKNOWN"
        td_sell = int(daily.td_sell) if daily else 0
        consec_up = int(daily.consecutive_up_days) if daily else 0

        # 1. B0_BEAR_STACK_VETO: 空头排列禁止接飞刀（防 002307）
        if feat.is_bear_stack or (
            zone == DAILY_ZONE_BEAR_PRESSURE and feat.v5 > 0.0 and feat.price < feat.v5
        ):
            return StrategySignal(
                code=feat.code, strategy_id=self.strategy_id,
                action=ACT_WATCH, urgency=URG_P3,
                trigger_price=feat.price,
                rule_id="B0_BEAR_STACK_VETO", rule_tag="禁止接飞刀",
                reason_cn=(
                    f"空头压制排列(VW {feat.vw_today:.2f}/3V {feat.v3:.2f}/5V {feat.v5:.2f}"
                    f"{' · 日线下降通道' if zone == DAILY_ZONE_BEAR_PRESSURE else ''})，一票否决买入"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 早盘 09:30~09:45 脉冲触压禁止追高
        if 930 <= feat.hhmm_int <= 945 and feat.v3 > 0.0 and feat.price < feat.v3 * 1.002:
            return StrategySignal(
                code=feat.code, strategy_id=self.strategy_id,
                action=ACT_WATCH, urgency=URG_P3,
                trigger_price=feat.price,
                rule_id="B0_OPEN_PULSE_VETO", rule_tag="早盘观察",
                reason_cn="早盘剧烈波动窗且未站稳 3V，禁止脉冲接刀",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 2. B0_ANTI_CHASE_VETO: 末端追高一票否决（防 002129 12-21）
        chase_reasons: List[str] = []
        if td_sell >= int(p["buy_max_td_sell"]):
            chase_reasons.append(f"九转高点 td_sell={td_sell}")
        if consec_up >= int(p["buy_max_consec_up_days"]):
            chase_reasons.append(f"连阳{consec_up}天")
        if feat.v5 > 0.0 and feat.v5_bias_pct > float(p["buy_anti_chase_v5_pct"]):
            chase_reasons.append(f"偏离5V +{feat.v5_bias_pct:.2f}%")
        if feat.vwap_bias_pct > float(p["buy_anti_chase_vwap_pct"]):
            chase_reasons.append(f"偏离VW +{feat.vwap_bias_pct:.2f}%")
        if zone == DAILY_ZONE_HIGH_EXHAUSTION and not chase_reasons:
            chase_reasons.append("日线高位力竭区")
        if chase_reasons:
            return StrategySignal(
                code=feat.code, strategy_id=self.strategy_id,
                action=ACT_WATCH, urgency=URG_P3,
                trigger_price=feat.price,
                rule_id="B0_ANTI_CHASE_VETO", rule_tag="防追高拦截",
                reason_cn=f"末端追高一票否决: {' / '.join(chase_reasons)}",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 3. B1_CONVERGENCE_LAUNCH: 多日 VWAP 粘合突破 + 换手/OBV 确认（002384 12-15 模板）
        key_band_top = max(v for v in (feat.vw_today, feat.v3, feat.v5) if v > 0.0)
        spread_ok = (feat.band_spread_pct <= 0.0) or (feat.band_spread_pct <= float(p["band_spread_max_pct"]))
        above_band = feat.price >= key_band_top * 0.998
        bias_ok = 0.0 <= feat.vwap_bias_pct <= float(p["buy_vwap_bias_max_pct"])
        slope_ok = feat.vw_slope_15m >= -0.01
        vt = feat.virtual_turnover_ratio
        turnover_ok = (
            float(p["buy_min_virt_turnover"]) <= vt <= float(p["buy_max_virt_turnover"])
            if vt > 0.0
            else True
        )
        obv_ok = (not feat.obv_below_maobv) and (feat.obv_slope_5m >= 0.0)

        if spread_ok and above_band and bias_ok and slope_ok and turnover_ok and obv_ok:
            in_tail = int(p["tail_start_hhmm"]) <= feat.hhmm_int <= int(p["tail_end_hhmm"])
            is_all_day = str(p["entry_mode"]) == "all_day"
            if is_all_day or in_tail:
                act = ACT_BUY_TRIGGER
                urg = URG_P1
                tag = "🟢尾盘出手" if in_tail else "🟢粘合启动"
            else:
                act = ACT_BUY_SETUP
                urg = URG_P2
                tag = "👀买点预备"
            inval = round(min(v for v in (feat.vw_today, feat.v3 or feat.vw_today) if v > 0.0) * 0.992, 2)
            return StrategySignal(
                code=feat.code, strategy_id=self.strategy_id,
                action=act, urgency=urg,
                trigger_price=feat.price,
                invalidation_price=inval,
                rule_id="B1_CONVERGENCE_LAUNCH", rule_tag=tag,
                reason_cn=(
                    f"多日VWAP粘合({feat.band_spread_pct:.2f}%)站稳均价带({key_band_top:.2f}), "
                    f"VW乖离+{feat.vwap_bias_pct:.2f}%, 虚拟换手{vt:.2f}x, OBV站上MAOBV向上; "
                    f"初始防守线 {inval:.2f}"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 3.5 B_ESC_*: 钟摆逃逸异动捕捉（黄金坑逃逸 / 粘合突破 / 低位反包）
        d_info = (daily.daily_positioning_by_date.get(feat.trade_date) if (daily and daily.daily_positioning_by_date) else None)
        hhmm_s = f"{feat.hhmm_int // 100:02d}:{feat.hhmm_int % 100:02d}" if feat.hhmm_int > 0 else "14:30"
        esc = detect_pendulum_escape_bar(
            price=feat.price,
            day_high=feat.high or feat.price,
            day_low=feat.low or feat.price,
            vw=feat.vw_today,
            v3=feat.v3,
            v5=feat.v5,
            v20=feat.v20,
            vw_slope_pct=feat.vw_slope_15m,
            obv=feat.obv_val,
            maobv=feat.maobv_val,
            hhmm=hhmm_s,
            vol_ratio=feat.virtual_turnover_ratio,
            d_info=d_info,
            allow_intraday_strong=True,
        )
        if esc is not None:
            in_tail = int(p["tail_start_hhmm"]) <= feat.hhmm_int <= int(p["tail_end_hhmm"])
            is_all_day = str(p["entry_mode"]) == "all_day"
            act = ACT_BUY_TRIGGER if (in_tail or is_all_day or esc["score"] >= 82) else ACT_BUY_SETUP
            urg = URG_P1 if act == ACT_BUY_TRIGGER else URG_P2
            return StrategySignal(
                code=feat.code, strategy_id=self.strategy_id,
                action=act, urgency=urg,
                trigger_price=feat.price,
                invalidation_price=float(esc["invalidation_price"] or 0.0),
                rule_id=f"B_ESC_{esc['escape_type']}",
                rule_tag=f"{esc['label']}({esc['score']})",
                reason_cn=f"{esc['title']}({esc['score']}分): {esc['reason_cn']}",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 未满足启动但也不触发否决
        missing = []
        if not above_band:
            missing.append(f"未站上均价带{key_band_top:.2f}")
        if not spread_ok:
            missing.append(f"带宽{feat.band_spread_pct:.2f}%偏散")
        if not bias_ok:
            missing.append(f"VW乖离{feat.vwap_bias_pct:+.2f}%")
        if not slope_ok:
            missing.append(f"VW下倾{feat.vw_slope_15m:+.2f}%")
        if not turnover_ok:
            missing.append(f"虚拟换手{vt:.2f}x")
        if not obv_ok:
            missing.append("OBV未站稳MAOBV")
        return StrategySignal(
            code=feat.code, strategy_id=self.strategy_id,
            action=ACT_WATCH, urgency=URG_P3,
            trigger_price=feat.price,
            rule_id="WATCH_NEUTRAL", rule_tag="观察等待",
            reason_cn=f"等待共振: {' / '.join(missing[:3])}",
            evidence=feat.to_summary_dict(),
            timestamp=now_ts,
        )

    # ── 持仓卖出/风控评估（严格遵守 T+1）────────────────────────────────────────
    def evaluate_position(
        self, pos: FollowPositionState, feat: MultiDayVWAPFeatures, now_ts: float
    ) -> StrategySignal:
        p = self.params
        avail = max(0, int(pos.sellable_shares))
        if pos.current_shares <= 0:
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_HOLD, urgency=URG_P3,
                rule_id="POSITION_EMPTY", rule_tag="已清仓",
                reason_cn="当前无持仓",
                timestamp=now_ts,
            )

        # 当日买入 T+0 严格锁定：绝不输出任何卖出指令
        if pos.days_held <= 0 or avail <= 0:
            inval = round(min(v for v in (feat.vw_today, feat.v3 or feat.vw_today) if v > 0.0) * 0.992, 2) if feat.vw_today > 0 else 0.0
            plan_note = "明日若低开破VWAP或反抽受阻立即减仓" if (feat.vw_today > 0 and feat.price < feat.vw_today) else "明日守稳VW与3V继续持有"
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_HOLD, urgency=URG_P2,
                trigger_price=feat.price,
                invalidation_price=inval,
                rule_id="T0_LOCKED_HOLD", rule_tag="🔒T+0锁定",
                reason_cn=f"今日建仓/无可用股数，T+1 锁定不触发卖单；{plan_note}",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        if not feat.is_valid or feat.price <= 0.0:
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_HOLD, urgency=URG_P2,
                rule_id="NO_VALID_QUOTE", rule_tag="报价待更新",
                reason_cn=feat.data_note or "暂无有效实时报价，等待下一帧",
                timestamp=now_ts,
            )

        cost = float(pos.cost_price or 0.0)
        pnl_pct = ((feat.price / cost - 1.0) * 100.0) if cost > 0.0 else 0.0
        peak_pnl_pct = max(
            float(pos.peak_pnl_pct or 0.0),
            ((max(pos.highest_price_since_entry, feat.high, feat.price) / cost - 1.0) * 100.0) if cost > 0.0 else 0.0,
        )
        daily = feat.daily
        supp = float(daily.support_today) if daily else 0.0
        rev_line = float(daily.reversal_line) if daily else 0.0
        resist = float(daily.resist_today) if daily else 0.0
        ch_up = float(daily.ch_upper) if daily else 0.0
        td_sell = int(daily.td_sell) if daily else 0
        prev_low = float(daily.prev_low) if daily else 0.0

        hard_stop = float(p["hard_stop_20cm_pct"] if is_wide_limit_board(pos.code) else p["hard_stop_10cm_pct"])
        inval_candidates = []
        if cost > 0.0:
            inval_candidates.append(round(cost * (1.0 + hard_stop / 100.0), 2))
        if feat.vw_today > 0.0:
            inval_candidates.append(round(feat.vw_today * 0.995, 2))
        if feat.v3 > 0.0:
            inval_candidates.append(round(feat.v3 * 0.995, 2))
        if supp > 0.0 and supp < feat.price * 1.02:
            inval_candidates.append(round(supp, 2))
        inval_px = max(inval_candidates) if inval_candidates else 0.0

        # 0. 若已处于残余未清状态（例如 002129 只卖 75% 留 6200 股），必须持续强清！
        if pos.phase == PHASE_EXIT_URGENT_RESIDUAL:
            qty = round_sell_shares(pos.code, avail, 1.0)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_EXIT_ALL, urgency=URG_P0,
                suggested_sell_ratio=1.0, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S2_RESIDUAL_MUST_CLEAR", rule_tag="🔴尾仓必清",
                reason_cn=f"清仓指令未完成！残余 {avail} 股严禁侥幸死扛，立即 100% 补清",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 1. S3_HARD_STOP：全时段（含 09:30~09:42）硬止损兜底
        if cost > 0.0 and pnl_pct <= hard_stop:
            qty = round_sell_shares(pos.code, avail, 1.0)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_EXIT_ALL, urgency=URG_P0,
                suggested_sell_ratio=1.0, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S3_HARD_STOP", rule_tag="🔴硬止损清仓",
                reason_cn=f"浮亏 {pnl_pct:+.2f}% 触及板块硬止损线 {hard_stop:.1f}%，立即 100% 清仓({qty}股)",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 开盘剧烈波动保护窗（09:25~09:42）
        if 925 <= feat.hhmm_int < int(p["open_guard_hhmm"]):
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_HOLD, urgency=URG_P2,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="OPEN_GUARD", rule_tag="⏳开盘保护",
                reason_cn="09:25~09:42 开盘波动保护窗（仅硬止损生效），等待 VWAP 稳定确认",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        below_vw = feat.vw_today > 0.0 and feat.price < feat.vw_today * 0.9985
        below_v3 = feat.v3 > 0.0 and feat.price < feat.v3 * 0.9985
        below_daily_supp = (
            (supp > 0.0 and feat.price < supp * 0.997)
            or (rev_line > 0.0 and feat.price < rev_line * 0.997)
        )
        vw_down = feat.vw_slope_15m <= float(p["break_vw_slope_15m"])

        # 2. S2_REDUCED_FOLLOW_EXIT：已减仓后继续压在 VW 下或破 3V/昨日低点 -> 100% 清零（002384 12-18）
        if pos.phase == PHASE_REDUCED_1 and (
            (below_vw and feat.minutes_below_vw >= int(p["reduced_exit_below_vw_mins"]))
            or (below_vw and below_v3)
            or (prev_low > 0.0 and feat.price < prev_low * 0.997 and below_vw)
        ):
            qty = round_sell_shares(pos.code, avail, 1.0)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_EXIT_ALL, urgency=URG_P0,
                suggested_sell_ratio=1.0, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S2_REDUCED_FOLLOW_EXIT", rule_tag="🔴减后续弱清仓",
                reason_cn=(
                    f"减仓后续弱: 仍压在 VW({feat.vw_today:.2f}) 下方"
                    f"{'且破 3V(' + f'{feat.v3:.2f}' + ')' if below_v3 else ''}"
                    f"{'且破昨低(' + f'{prev_low:.2f}' + ')' if (prev_low > 0 and feat.price < prev_low) else ''}"
                    f"，立即 100% 清零({qty}股)"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 3. S2_VWAP_OBV_BREAK：多日 VWAP + OBV 同步破位清仓（002129 12-23 / 002281 12-15）
        if below_vw and (below_v3 or below_daily_supp) and (
            (vw_down and feat.minutes_below_vw >= int(p["break_below_vw_mins"]))
            or (vw_down and feat.obv_below_maobv)
            or (below_v3 and feat.vwap_reject_count >= 1)
            or pos.phase == PHASE_EXIT_URGENT
        ):
            qty = round_sell_shares(pos.code, avail, 1.0)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_EXIT_ALL, urgency=URG_P0,
                suggested_sell_ratio=1.0, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S2_VWAP_OBV_BREAK", rule_tag="🔴破位清仓",
                reason_cn=(
                    f"跌破 VW({feat.vw_today:.2f})"
                    f"{' + 3V(' + f'{feat.v3:.2f}' + ')' if below_v3 else ''}"
                    f"{' + 日线支撑(' + f'{supp:.2f}' + ')' if below_daily_supp else ''}"
                    f", VW15m斜率{feat.vw_slope_15m:+.2f}%"
                    f"{', OBV<MAOBV' if feat.obv_below_maobv else ''}"
                    f"，机械清仓 100%({qty}股)"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 4. S1_VWAP_REJECT_EXHAUST：缩量反抽 VWAP 受阻力竭减半（强势突破洗盘盾 / V3 赛马领跑护盾保护上升洗盘）
        strong_shield = is_strong_uptrend_pullback_shield(
            price=feat.price, vw=feat.vw_today, v3=feat.v3,
            prev_close=feat.prev_close, vw_slope_pct=feat.vw_slope_15m,
            obv=feat.obv_val, maobv=feat.maobv_val,
        )
        race_shield = False
        race_shield_note = ""
        if below_vw and not strong_shield and pos.days_held >= 1:
            rdp_v = getattr(feat, "v3_rank_dp_pct", None)
            cfs_v = 0.0
            if rdp_v is None:
                import sys as _sys
                _ca_mod = _sys.modules.get("ats.fusion.catcher_alignment")
                _ca_cls = getattr(_ca_mod, "CatcherAlignmentEngine", None) if _ca_mod is not None else None
                _eng_inst = getattr(_ca_cls, "_instance", None) if _ca_cls is not None else None
                if _eng_inst is not None and _eng_inst.tide_day == str(getattr(feat, "trade_date", "") or "")[:10]:
                    _v3_i = _eng_inst.get_stock_v3_info(pos.code, day=_eng_inst.tide_day)
                    if _v3_i:
                        rdp_v = float(_v3_i.get("rank_dp_pct") or 0.0)
                        cfs_v = float(_v3_i.get("compact_fs") or 0.0)
            if rdp_v is not None and (float(rdp_v) >= 95.0 or (float(rdp_v) >= 90.0 and cfs_v >= 60.0)):
                race_shield = True
                race_shield_note = f" · 🛡️赛马领跑护盾(涨排{float(rdp_v):.0f}%防洗出)"
        shielded = bool(strong_shield or race_shield)
        if below_vw and not shielded and (
            feat.vwap_reject_count >= int(p["reject_reduce_count"])
            or (feat.vwap_reject_count >= 1 and feat.lower_high_count >= 2 and feat.obv_below_maobv)
            or (feat.vwap_reject_count >= 1 and feat.rebound_vol_ratio < 0.75 and feat.vw_slope_15m <= -0.04)
        ):
            qty = round_sell_shares(pos.code, avail, 0.5)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_REDUCE_50, urgency=URG_P1,
                suggested_sell_ratio=0.5, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S1_VWAP_REJECT_EXHAUST", rule_tag="🟡反抽受阻减半",
                reason_cn=(
                    f"反抽 VW({feat.vw_today:.2f}) 受阻 {feat.vwap_reject_count} 次"
                    f"(末次 {feat.last_reject_hhmm} @ {feat.last_reject_price:.2f}), "
                    f"高点下移{feat.lower_high_count}次"
                    f"{', OBV<MAOBV' if feat.obv_below_maobv else ''}"
                    f"，不等深跌立即减半({qty}股)"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 5. S1_TURNOVER_STALL：高换手滞涨派发减半
        if (
            not shielded
            and below_vw
            and feat.minutes_below_vw >= int(p["tp_below_vw_mins"])
            and feat.virtual_turnover_ratio >= float(p["stall_virt_turnover"])
            and feat.drawdown_from_day_high_pct >= float(p["stall_drawdown_pct"])
        ):
            qty = round_sell_shares(pos.code, avail, 0.5)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_REDUCE_50, urgency=URG_P1,
                suggested_sell_ratio=0.5, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S1_TURNOVER_STALL", rule_tag="🟡高换手派发",
                reason_cn=(
                    f"虚拟换手 {feat.virtual_turnover_ratio:.2f}x 放量滞涨, "
                    f"自日高回落 {feat.drawdown_from_day_high_pct:.2f}% 且破 VW {feat.minutes_below_vw}m"
                    f"，主动减半({qty}股)"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 6. S1_OBV_EXHAUSTION：浮盈/阻力位 + OBV 顶背离冲高破 VW 减 1/3（002384 12-17 锁盈）
        near_resist = (
            (resist > 0.0 and feat.high >= resist * 0.992)
            or (ch_up > 0.0 and feat.high >= ch_up * 0.992)
            or td_sell >= int(p["buy_max_td_sell"])
        )
        if below_vw and feat.minutes_below_vw >= int(p["tp_below_vw_mins"]) and (
            (peak_pnl_pct >= float(p["tp_peak_pnl_trigger_pct"]) and (feat.obv_top_divergence or feat.obv_below_maobv))
            or (peak_pnl_pct >= float(p["tp_peak_pnl_trigger_pct"]) + 1.5)
            or (near_resist and feat.obv_top_divergence)
        ):
            qty = round_sell_shares(pos.code, avail, 1.0 / 3.0)
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_REDUCE_33, urgency=URG_P1,
                suggested_sell_ratio=0.333, suggested_shares=qty,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="S1_OBV_EXHAUSTION", rule_tag="🟡力竭锁盈1/3",
                reason_cn=(
                    f"曾浮盈 +{peak_pnl_pct:.2f}% "
                    f"{'· 触阻力/九转高点 ' if near_resist else ''}"
                    f"{'· OBV顶背离 ' if feat.obv_top_divergence else ''}"
                    f"后破 VW({feat.vw_today:.2f}) 满 {feat.minutes_below_vw}m，锁盈减 1/3({qty}股)"
                ),
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        # 7. 强结构防卖飞保护（吸取 002281 11-27 教训）
        if (
            not below_vw
            and (feat.v3 <= 0.0 or feat.price >= feat.v3 * 0.998)
            and feat.vw_slope_15m >= -0.01
            and not feat.obv_below_maobv
        ):
            return StrategySignal(
                code=pos.code, strategy_id=self.strategy_id,
                action=ACT_HOLD, urgency=URG_P3,
                trigger_price=feat.price, invalidation_price=inval_px,
                rule_id="HOLD_STRONG_PROTECT", rule_tag="🟢结构完好",
                reason_cn=f"站稳 VW({feat.vw_today:.2f}) 与 3V({feat.v3:.2f}) 且 OBV 强势，防卖飞持有；红线 {inval_px:.2f}",
                evidence=feat.to_summary_dict(),
                timestamp=now_ts,
            )

        return StrategySignal(
            code=pos.code, strategy_id=self.strategy_id,
            action=ACT_HOLD, urgency=URG_P2,
            trigger_price=feat.price, invalidation_price=inval_px,
            rule_id="HOLD_WATCH", rule_tag="👀观察防守",
            reason_cn=(
                (f"低于 VW({feat.vw_today:.2f}) 但未达减仓确认"
                 if below_vw
                 else f"结构震荡，紧盯红线 {inval_px:.2f}")
                + race_shield_note
            ),
            evidence=feat.to_summary_dict(),
            timestamp=now_ts,
        )

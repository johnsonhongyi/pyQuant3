# -*- coding: utf-8 -*-
"""
ats/execution_follow — 实盘跟单多日 VWAP 分时策略框架与反情绪执行纪律引擎

核心特性：
- 纯只读行情 + 机械化信号 + 仓位迭代状态机 + 人工一键确认核销（绝不自动下单）
- L0: tdd.get_tdx_Exp_day_to_df(dl=60, fastohlc=True/False) 两段式日线定位与精确 PV/Vol 基线
- L1: RAMDisk minute_kline_cache.pkl (Zstd 流式) + sina_MultiIndex_data.h5 (/all_30 索引备源)
- L2/L3: TDXConnectionPoolFactory 当日 1m 分时 + 1~3s 批量 Quotes 直连迭代
- 可插拔策略注册表 (StrategyRegistry) + 版本化 JSON 配置热加载 + 离线因果回放评分卡
"""

from ats.execution_follow.contracts import (
    DailyContext,
    FollowPositionState,
    IntradayBar,
    MultiDayVWAPFeatures,
    StrategySignal,
    norm_code6,
    round_sell_shares,
)
from ats.execution_follow.strategy_base import (
    BaseFollowStrategy,
    StrategyRegistry,
    get_strategy_registry,
)

__all__ = [
    "DailyContext",
    "FollowPositionState",
    "IntradayBar",
    "MultiDayVWAPFeatures",
    "StrategySignal",
    "BaseFollowStrategy",
    "StrategyRegistry",
    "get_strategy_registry",
    "norm_code6",
    "round_sell_shares",
]

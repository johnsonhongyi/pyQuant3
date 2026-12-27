# -*- coding: utf-8 -*-
"""
crypto_tide_v3
--------------
独立 24×7 数字货币潮汐钟摆 V3 全自动模拟交易与诊断验证系统。

设计原则：
1. 零污染 A 股现有结构与实盘逻辑，仅以只读方式复用 `ats.fusion.*`、
   `ats.execution_follow.pendulum_escape`、`ats.fusion.shadow_compression`、
   `JSONData.global_market_data.get_proxy_config` 与 `tk_gui_modules.magnetic_dock`；
2. 纯模拟账户撮合，严禁接入真实交易所下单 API；
3. 支持磁吸停靠后台 24×7 运行、定时极限 Zstd 列式压缩持久化与自动缺口回补；
4. 所有路径统一通过 `sys_utils.get_app_root()` / `sys_utils.safe_resolve_path()` 解析。
"""

__version__ = "1.0.0"

__all__ = ["__version__"]

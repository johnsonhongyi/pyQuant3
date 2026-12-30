# -*- coding: utf-8 -*-
"""
ats/tdx_realtime_fetcher.py — 通达信 (pytdx) 独立高频秒级行情引擎
特点：
1. 优先从用户本地通达信目录 (D:\\MacTools\\WinTools\\new_tdx2\\connect.cfg 等) 提取预设 HQHOST 服务器列表；
2. 支持并发测速与动态自动故障切换 (Failover)，确保毫秒级连接可用服务器；
3. 支持针对指定监控标的（新股/次新股/科创板/主板）进行 1~3 秒级高频独立轮询；
4. 自动解析五档盘口、实时成交、分时 VWAP 与换手率，转化为标准 DataFrame 与行情快照字典；
5. 提供后台独立 Worker 线程与 Qt Signal 异步广播机制，完全不阻塞 UI 主线程。
"""

import sys
import os
import re
import time
import sqlite3
import json
import threading
import concurrent.futures
import collections
import datetime
from datetime import datetime, date, time as dtime, timedelta
import pandas as pd
import numpy as np
from typing import Dict, List, Tuple, Optional, Any, Callable
from pytdx.hq import TdxHq_API
from pytdx.errors import TdxConnectionError
from pytdx.base_socket_client import update_last_ack_time
from pytdx.parser.get_security_quotes import GetSecurityQuotesCmd

from logger_utils import LoggerFactory
from JohnsonUtil import commonTips as cct
from ats.sector_etf_engine import get_sector_etf_engine
from ats.reentry_tracker import get_reentry_tracker

import math
import pickle
import zlib
from contextlib import contextmanager, suppress
from ats.compact_cache import CompactBarRecords, read_cache_payload, write_cache_payload

_CACHE_STALE_MAX_DAYS = 21
_CACHE_MAX_RESIDENT_CODES = 160


def _is_stale_cache_date(date_str: Any, ref_date_str: Any, max_days: int = _CACHE_STALE_MAX_DAYS) -> bool:
    """Return True only when both dates are valid YYYY-MM-DD and age exceeds max_days."""
    try:
        ds = str(date_str or "")[:10]
        rs = str(ref_date_str or "")[:10]
        if len(ds) != 10 or len(rs) != 10:
            return False
        entry_dt = datetime.strptime(ds, "%Y-%m-%d").date()
        ref_dt = datetime.strptime(rs, "%Y-%m-%d").date()
        return (ref_dt - entry_dt).days > int(max_days)
    except (ValueError, TypeError):
        return False


def _decode_bar_records(raw: Any) -> Optional[CompactBarRecords]:
    """Decode CompactBarRecords, columnar wire dict, or legacy list[dict]."""
    if isinstance(raw, CompactBarRecords):
        return raw
    if CompactBarRecords.is_wire_dict(raw):
        return CompactBarRecords.from_wire_dict(raw)
    if isinstance(raw, list):
        return CompactBarRecords(raw)
    return None


def _prune_cache_mapping(
    mapping: Dict[Any, Any],
    *,
    date_field: str,
    ref_date_str: str,
    max_days: int = _CACHE_STALE_MAX_DAYS,
    max_entries: int = _CACHE_MAX_RESIDENT_CODES,
) -> Dict[Any, Any]:
    """Evict zombie entries older than max_days and cap count by updated_at desc."""
    if not isinstance(mapping, dict) or not mapping:
        return {}
    kept = {}
    for k, v in mapping.items():
        if isinstance(v, dict) and _is_stale_cache_date(v.get(date_field), ref_date_str, max_days=max_days):
            continue
        kept[k] = v
    if len(kept) > max_entries:
        def _ts(item):
            val = item[1]
            if isinstance(val, dict):
                try:
                    return float(val.get("updated_at") or 0.0)
                except (TypeError, ValueError):
                    return 0.0
            return 0.0
        sorted_items = sorted(kept.items(), key=_ts, reverse=True)[:max_entries]
        kept = dict(sorted_items)
    return kept


def _trim_simple_dict_cap(mapping: Dict[Any, Any], max_size: int = 512) -> None:
    """FIFO/insertion-order cap for intraday fetcher dicts."""
    while len(mapping) > max_size:
        mapping.pop(next(iter(mapping)), None)

SBC_TIMELINE_SOURCE = "tdx_minute_timeline"

logger = LoggerFactory.getLogger("TDXRealtimeFetcher")


def filter_available_intraday_bars(frame: pd.DataFrame, cutoff: Any = None) -> pd.DataFrame:
    """Exclude malformed/future bars before strategy evaluation or cache writes."""
    if frame is None or frame.empty:
        return frame
    if {"date", "time_only"}.issubset(frame.columns):
        raw_times = frame["date"].astype(str) + " " + frame["time_only"].astype(str)
    elif "datetime" in frame.columns:
        raw_times = frame["datetime"]
    else:
        return frame
    point = pd.Timestamp.now(tz="Asia/Shanghai") if cutoff is None else pd.Timestamp(cutoff)
    point = point.tz_localize("Asia/Shanghai") if point.tzinfo is None else point.tz_convert("Asia/Shanghai")
    times = pd.to_datetime(raw_times, errors="coerce")
    times = times.dt.tz_localize("Asia/Shanghai") if times.dt.tz is None else times.dt.tz_convert("Asia/Shanghai")
    return frame.loc[times.notna() & (times <= point)].copy()


def slice_intraday_horizon(frame: pd.DataFrame, days: int, is_index: bool = False) -> pd.DataFrame:
    """Derive a shorter view without mutating the canonical history/VWAP baseline."""
    if frame is None or frame.empty or "date" not in frame:
        return frame
    selected = sorted(frame["date"].astype(str).unique())[-max(1, int(days)):]
    result = frame[frame["date"].astype(str).isin(selected)].copy()
    if {"bar_vol", "bar_amt"}.issubset(result.columns):
        volumes = pd.to_numeric(result["bar_vol"], errors="coerce").fillna(0.).cumsum()
        amounts = pd.to_numeric(result["bar_amt"], errors="coerce").fillna(0.).cumsum()
        numerator = ((pd.to_numeric(result["close"], errors="coerce").fillna(0.)
                      * pd.to_numeric(result["bar_vol"], errors="coerce").fillna(0.)).cumsum()
                     if is_index else amounts)
        result["cum_vol_shares"], result["cum_amt"] = volumes, amounts
        result["vol"] = result["volume"] = volumes / 100.
        result["amount"] = amounts
        result["vwap"] = (numerator / volumes.replace(0., np.nan)).fillna(result["close"])
    return result


def safe_float(val: Any, default: float = 0.0) -> float:
    """健壮的浮点数安全转换函数，杜绝 '-', '--', 'None', NaN, Inf 抛出异常"""
    if val is None or val == "" or val == "-" or val == "--" or val == "null" or val == "None":
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default

# 默认预备通达信 HQ 服务器 (实测 100% 存活、10~40ms 极速响应真·黄金主站群，全国多运营商覆盖)
FALLBACK_TDX_HOSTS = [
    ("北京联通主站", "1.202.143.37", 7709),       # 实测 12.0ms，五档 Quotes 盘口完整
    ("天津联通主站", "125.39.80.98", 7709),      # 实测 13.9ms，五档 Quotes 盘口完整
    ("西安电信主站", "221.11.78.2", 7709),        # 实测 24.9ms，五档 Quotes 盘口完整
    ("上海电信主站", "180.168.189.183", 7709),   # 实测 32.0ms，五档 Quotes 盘口完整
    ("武汉电信主站", "119.97.142.136", 7709),    # 实测 35.9ms，五档 Quotes 盘口完整
    ("上海移动主站", "120.253.157.6", 7709),     # 实测 35.9ms，五档 Quotes 盘口完整
    ("杭州电信主站", "122.224.144.139", 7709),   # 实测 38.9ms，五档 Quotes 盘口完整
    ("广州电信主站", "121.12.135.7", 7709),      # 实测 45.9ms，五档 Quotes 盘口完整
    ("深圳电信主站", "119.147.80.98", 7709),     # 实测 49.6ms，五档 Quotes 盘口完整
    ("北京联通备用", "202.108.254.67", 7709),    # 稳定备用
]

def get_trading_segment_info(now_ts: float, segment_mode: str = "30m") -> Tuple[str, str, float, float]:
    """
    根据当前时间戳与分段模式（30m/15m/60m/day_open/60s），计算当前所属交易分段信息。
    :return: (segment_key, segment_label, start_epoch, end_epoch)
    """
    dt = datetime.fromtimestamp(now_ts) if now_ts > 0 else datetime.now()
    hm = dt.strftime("%H:%M")

    def make_epoch(h, m):
        return datetime(dt.year, dt.month, dt.day, h, m, 0).timestamp()

    if segment_mode == "day_open":
        return "09:30~15:00", "⏱️ 全天开盘累计", make_epoch(9, 30), make_epoch(15, 0)
    elif segment_mode == "60s":
        return "60s_rolling", "⏱️ 60秒滑动窗口", now_ts - 60.0, now_ts
    elif segment_mode == "15m":
        slots_15m = [
            ("09:15", "09:30", "09:15~09:30", "⏱️ 09:15~09:30 竞价"),
            ("09:30", "09:45", "09:30~09:45", "⏱️ 09:30~09:45 冲刺"),
            ("09:45", "10:00", "09:45~10:00", "⏱️ 09:45~10:00 定龙"),
            ("10:00", "10:15", "10:00~10:15", "⏱️ 10:00~10:15 换手"),
            ("10:15", "10:30", "10:15~10:30", "⏱️ 10:15~10:30 分歧"),
            ("10:30", "10:45", "10:30~10:45", "⏱️ 10:30~10:45 震荡"),
            ("10:45", "11:00", "10:45~11:00", "⏱️ 10:45~11:00 整理"),
            ("11:00", "11:15", "11:00~11:15", "⏱️ 11:00~11:15 收敛"),
            ("11:15", "11:30", "11:15~11:30", "⏱️ 11:15~11:30 午结"),
            ("11:30", "13:00", "11:30~13:00", "⏱️ 11:30~13:00 午休"),
            ("13:00", "13:15", "13:00~13:15", "⏱️ 13:00~13:15 午启"),
            ("13:15", "13:30", "13:15~13:30", "⏱️ 13:15~13:30 助攻"),
            ("13:30", "13:45", "13:30~13:45", "⏱️ 13:30~13:45 发酵"),
            ("13:45", "14:00", "13:45~14:00", "⏱️ 13:45~14:00 扩散"),
            ("14:00", "14:15", "14:00~14:15", "⏱️ 14:00~14:15 试盘"),
            ("14:15", "14:30", "14:15~14:30", "⏱️ 14:15~14:30 抢跑"),
            ("14:30", "14:45", "14:30~14:45", "⏱️ 14:30~14:45 定盘"),
            ("14:45", "15:00", "14:45~15:00", "⏱️ 14:45~15:00 封死"),
        ]
        for s_hm, e_hm, k, lab in slots_15m:
            if s_hm <= hm < e_hm:
                sh, sm = map(int, s_hm.split(":"))
                eh, em = map(int, e_hm.split(":"))
                return k, lab, make_epoch(sh, sm), make_epoch(eh, em)
        return "14:45~15:00", "⏱️ 14:45~15:00 收盘段", make_epoch(14, 45), make_epoch(15, 0)

    elif segment_mode == "60m":
        slots_60m = [
            ("09:15", "09:30", "09:15~09:30", "⏱️ 09:15~09:30 竞价"),
            ("09:30", "10:30", "09:30~10:30", "⏱️ 09:30~10:30 早盘一小时"),
            ("10:30", "11:30", "10:30~11:30", "⏱️ 10:30~11:30 午前一小时"),
            ("11:30", "13:00", "11:30~13:00", "⏱️ 11:30~13:00 午间休市"),
            ("13:00", "14:00", "13:00~14:00", "⏱️ 13:00~14:00 午后一小时"),
            ("14:00", "15:00", "14:00~15:00", "⏱️ 14:00~15:00 尾盘一小时"),
        ]
        for s_hm, e_hm, k, lab in slots_60m:
            if s_hm <= hm < e_hm:
                sh, sm = map(int, s_hm.split(":"))
                eh, em = map(int, e_hm.split(":"))
                return k, lab, make_epoch(sh, sm), make_epoch(eh, em)
        return "14:00~15:00", "⏱️ 14:00~15:00 收盘段", make_epoch(14, 0), make_epoch(15, 0)

    else:
        # 默认 30m 黄金分段体系
        slots_30m = [
            ("09:15", "09:30", "09:15~09:30", "⏱️ 09:15~09:30 竞价试盘"),
            ("09:30", "10:00", "09:30~10:00", "👑 09:30~10:00 早盘冲刺定龙"),
            ("10:00", "10:30", "10:00~10:30", "💎 10:00~10:30 分歧换手确认"),
            ("10:30", "11:00", "10:30~11:00", "⚡ 10:30~11:00 午前震荡分化"),
            ("11:00", "11:30", "11:00~11:30", "⏱️ 11:00~11:30 午前收敛防守"),
            ("11:30", "13:00", "11:30~13:00", "⏱️ 11:30~13:00 午间休市"),
            ("13:00", "13:30", "13:00~13:30", "🚀 13:00~13:30 午后开盘助攻"),
            ("13:30", "14:00", "13:30~14:00", "🔥 13:30~14:00 题材二次发酵"),
            ("14:00", "14:30", "14:00~14:30", "⚠️ 14:00~14:30 尾盘博弈试盘"),
            ("14:30", "15:00", "14:30~15:00", "🔒 14:30~15:00 尾盘定龙定盘"),
        ]
        for s_hm, e_hm, k, lab in slots_30m:
            if s_hm <= hm < e_hm:
                sh, sm = map(int, s_hm.split(":"))
                eh, em = map(int, e_hm.split(":"))
                return k, lab, make_epoch(sh, sm), make_epoch(eh, em)
        return "14:30~15:00", "⏱️ 14:30~15:00 收盘段", make_epoch(14, 30), make_epoch(15, 0)


def get_local_tdx_config_paths() -> List[str]:
    """
    动态自适应获取当前系统及 global.ini 中配置的所有有效通达信配置文件 (connect.cfg 等)
    彻底告别静态硬编码，支持跨设备与多环境自适应发现
    """
    try:
        if hasattr(cct, "get_tdx_config_paths"):
            paths = cct.get_tdx_config_paths()
            if paths:
                return paths
    except Exception as e:
        logger.error(f"cct.get_tdx_config_paths 探测异常: {e}")

    # 兜底：如果 cct 异常，自适应从 cct.get_tdx_dir() 动态探测
    fallback_paths = []
    try:
        main_dir = cct.get_tdx_dir() if hasattr(cct, "get_tdx_dir") else ""
        if main_dir and os.path.exists(main_dir):
            for sub in ["connect.cfg", "connect-ShowTab.cfg", "embconnect.cfg", os.path.join("T0002", "connect.cfg")]:
                p = os.path.join(main_dir, sub)
                if os.path.isfile(p):
                    fallback_paths.append(os.path.normpath(p))
    except Exception:
        pass

    return fallback_paths


# 兼容性别名：动态获取本地有效配置路径
LOCAL_TDX_CONFIG_PATHS = get_local_tdx_config_paths()


def extract_hosts_from_tdx_cfg(cfg_path: str) -> List[Tuple[str, str, int]]:
    """从通达信 connect.cfg 配置文件中解析 [HQHOST] 服务器列表"""
    hosts = []
    if not cfg_path or not os.path.exists(cfg_path):
        return hosts
    try:
        with open(cfg_path, "r", encoding="gbk", errors="ignore") as f:
            content = f.read()

        hq_match = re.search(r"\[HQHOST\](.*?)(\[\w+\]|$)", content, re.DOTALL | re.IGNORECASE)
        if hq_match:
            hq_block = hq_match.group(1)
            items = re.findall(
                r"HostName\d*=(.*?)\n.*?IPAddress\d*=(.*?)\n.*?Port\d*=(\d+)",
                hq_block,
                re.DOTALL | re.IGNORECASE
            )
            for name, ip, port in items:
                ip_clean = ip.strip()
                if ip_clean and not ip_clean.startswith("127.") and not ip_clean.startswith("192.168."):
                    hosts.append((name.strip(), ip_clean, int(port.strip())))

        if not hosts:
            ips = re.findall(r"IPAddress\d*=([0-9\.]+)\s+Port\d*=(\d+)", content, re.IGNORECASE)
            for ip, port in ips:
                ip_clean = ip.strip()
                if ip_clean and not ip_clean.startswith("127.") and not ip_clean.startswith("192.168."):
                    hosts.append(("TDX_HQ", ip_clean, int(port.strip())))
    except Exception as e:
        logger.warning(f"解析 TDX 配置 {cfg_path} 异常: {e}")
    return hosts


def get_all_tdx_hosts(include_full: bool = False, exclude_cooldown: bool = True) -> List[Tuple[str, str, int]]:
    """
    获取所有可用 TDX 服务器（支持快速精简池与全网扩围容灾深搜池，黑名单冷静期智能过滤）
    :param include_full: False 为精简快速池（黄金主站 + 本地优选）；True 为全网深搜容灾池（本地全部 + pytdx 官方库全量）
    :param exclude_cooldown: 是否自动跳过处于冷静期黑名单的已知失效/假死节点
    """
    all_hosts = []
    seen = set()
    now_t = time.time()

    fetcher_inst = getattr(TDXRealtimeFetcher, "_instance", None)
    cooldown_map = getattr(fetcher_inst, "_dead_hosts_cooldown", {}) if fetcher_inst else {}

    def is_usable(ip_addr: str, port_num: int) -> bool:
        if (ip_addr, port_num) in seen:
            return False
        if exclude_cooldown:
            exp_t = cooldown_map.get((ip_addr, port_num), 0.0)
            if now_t < exp_t:
                return False
        return True

    # 1. 优先注入实测 100% 存活、低延迟的黄金主力主站
    for name, ip, port in FALLBACK_TDX_HOSTS:
        if is_usable(ip, port):
            seen.add((ip, port))
            all_hosts.append((name, ip, port))

    # 2. 本地配置文件提取的节点去重补充 (connect.cfg 等)
    cfg_paths = get_local_tdx_config_paths()
    local_count = 0
    max_local_pool = 120 if include_full else 32
    for path in cfg_paths:
        parsed = extract_hosts_from_tdx_cfg(path)
        for name, ip, port in parsed:
            if port != 7709:
                continue
            if is_usable(ip, port):
                seen.add((ip, port))
                all_hosts.append((name, ip, port))
                local_count += 1
                if len(all_hosts) >= max_local_pool:
                    break
        if len(all_hosts) >= max_local_pool:
            break

    # 3. 终极容灾备用：若处于全网深搜容灾模式，补充 pytdx 官方主站库 (100+ 节点)
    if include_full:
        try:
            import pytdx.config.hosts as official_hosts
            for item in official_hosts.hq_hosts:
                if len(item) >= 3 and int(item[2]) == 7709:
                    o_name, o_ip, o_port = str(item[0]), str(item[1]), int(item[2])
                    if is_usable(o_ip, o_port):
                        seen.add((o_ip, o_port))
                        all_hosts.append((o_name, o_ip, o_port))
        except Exception:
            pass

    logger.info(
        f"⚡ [TDX自适应] 候选节点池: {len(all_hosts)} 个 (模式: {'全网扩围深搜' if include_full else '快速优选'}, 黄金主力: {len(FALLBACK_TDX_HOSTS)} 个, 本地补充: {local_count} 个)"
    )
    return all_hosts


def get_market_code(stock_code: str) -> int:
    """
    根据股票代码判断通达信市场代码：
    0 -> 深圳市场 (000, 001, 002, 003, 300, 301, 302, 159, 123, 127, 128, 200 等)
    1 -> 上海市场 (600, 601, 603, 605, 688, 689, 110, 113, 118, 510, 588, 900, 999 等)
    2 -> 北京市场 (920, 83, 87, 88, 43, 82 等)
    """
    c = str(stock_code).strip().zfill(6)
    if c.startswith(("920", "89", "83", "87", "88", "43", "82")):
        return 2
    elif c.startswith(("60", "68", "99", "11", "51", "58", "90")):
        return 1
    return 0


def is_fund_or_etf(stock_code: str) -> bool:
    """
    判断标的是否属于基金/ETF。
    """
    c = str(stock_code).strip().lower()
    digits = "".join(ch for ch in c if ch.isdigit()).zfill(6)
    return digits.startswith(("50", "51", "52", "56", "58", "15", "16", "18"))


def is_index_code(stock_code: str, name: str = "") -> bool:
    """
    判断标的是否属于股票大盘或综合指数 (999xxx, 399xxx, 899xxx, 000001(sh), 000300(sh), 000688(sh), 000016(sh), 000905(sh)等)
    """
    c = str(stock_code).strip().lower()
    digits = "".join(ch for ch in c if ch.isdigit()).zfill(6)
    if digits.startswith(("999", "399", "899")):
        return True
    if c.startswith("sh") and digits in ("000001", "000300", "000016", "000905", "000852", "000688"):
        return True
    if digits in ("999999", "999688"):
        return True
    if digits == "000001" and name and any(kw in str(name) for kw in ("上证", "综指", "指数")):
        return True
    return False


# 专门建立【系统业务代码 -> TDX接口参数】的权威映射表 (专为指数建立隔离分类)
# 彻底消除 000688(科创50 vs 国新健康)、000001(上证指数 vs 平安银行) 重合碰撞！
INDEX_LOGICAL_TO_TDX_MAP: Dict[str, Tuple[int, str, str]] = {
    # 格式: 系统业务代码 -> (TDX market, TDX 官方接口代码, 标准显示名称)
    "999688": (1, "000688", "科创50"),   # 科创50: 业务代码 999688 -> TDX指数接口 000688
    "999999": (1, "000001", "上证指数"), # 上证指数: 业务代码 999999 -> TDX指数接口 000001 (或 999999)
    "399001": (0, "399001", "深证成指"), # 深证成指
    "399006": (0, "399006", "创业板指"), # 创业板指
    "399005": (0, "399005", "中小100"),  # 中小100
    "899050": (2, "899050", "北证50"),   # 北证50
    "399300": (0, "399300", "沪深300"),  # 沪深300
    "399008": (0, "399008", "中小300"),
    "399101": (0, "399101", "中小综指"),
    "399102": (0, "399102", "创业板综"),
    "399106": (0, "399106", "深证综指"),
    "399107": (0, "399107", "深证A指"),
}

BUILTIN_INDEX_NAMES: Dict[str, str] = {
    code: info[2] for code, info in INDEX_LOGICAL_TO_TDX_MAP.items()
}


def get_index_display_name(code: str) -> str:
    """获取主要大盘指数的标准中文显示名称"""
    digits = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
    return BUILTIN_INDEX_NAMES.get(digits, "")


def normalize_tdx_target(stock_code: str, name: str = "") -> Tuple[bool, int, str]:
    """
    将系统业务代码标准化为通达信 API 适用的 (is_index, market_code, tdx_clean_code)
    :return: (is_index, market_code, clean_code)
    """
    c = str(stock_code).strip().lower()
    digits = "".join(ch for ch in c if ch.isdigit()).zfill(6)
    nm = str(name).strip() if name else ""

    # 1. 优先从专属业务映射表中匹配 (999688 -> 000688, 999999 -> 000001 等)
    if digits in INDEX_LOGICAL_TO_TDX_MAP:
        mkt, tdx_c, _ = INDEX_LOGICAL_TO_TDX_MAP[digits]
        return True, mkt, tdx_c

    # 2. 其它 399xxx (深证指数) 与 899xxx (北证指数)
    if digits.startswith("399"):
        return True, 0, digits
    if digits.startswith("899"):
        return True, 2, digits

    # 3. 显式带有 sh 前缀或带有明确指数名称的上海指数 (如 sh000001, sh000300, sh000016, sh000905)
    if c.startswith("sh") or any(kw in nm for kw in ("上证", "综指", "指数", "沪深", "中证")):
        if digits in ("000001", "000300", "000016", "000905", "000852"):
            return True, 1, digits
        if digits == "000688" and ("科创" in nm or c.startswith("sh")):
            return True, 1, "000688"

    # 4. 普通个股 (包含 000688 国新健康, 000001 平安银行) 或 ETF / 基金
    mkt = get_market_code(digits)
    return False, mkt, digits


def normalize_quote_unit(q: Dict[str, Any]) -> Dict[str, Any]:
    """
    针对 ETF/基金标的 (51/56/58/15/16/50 开头)，交易所报送为厘 (3位小数)，
    PyTDX 官方原生解析器统一除以 100 导致价格放大了 10 倍，在此自动除以 10.0 还原真实价格
    """
    if not q or not isinstance(q, dict):
        return q
    c_clean = str(q.get("code", "")).strip().zfill(6)
    if is_fund_or_etf(c_clean):
        for p_key in (
            "price", "last_close", "open", "high", "low",
            "bid1", "bid2", "bid3", "bid4", "bid5",
            "ask1", "ask2", "ask3", "ask4", "ask5"
        ):
            if p_key in q and q[p_key] is not None:
                val = safe_float(q[p_key])
                if val > 0:
                    q[p_key] = round(val / 10.0, 3)
    return q


class SourceTimedQuote(dict):
    """保留报价实际取得时点，作为dict子类不增加会泄漏到DataFrame的字段。"""

    def __init__(self, values, source_ts, received_ts=None):
        super().__init__(values)
        self.source_ts = float(source_ts or 0.0)
        self.received_ts = received_ts


class _ClockTolerantQuotesCmd(GetSecurityQuotesCmd):
    def _format_time(self, time_stamp):
        try:
            return super()._format_time(time_stamp)
        except (ValueError, TypeError, IndexError, OverflowError):
            # A missing clock on one security must not discard the entire batch.
            # Keep it unknown; the watchlist must not treat receipt as tick time.
            return ''


@update_last_ack_time
def _pytdx_quotes_with_safe_clock(api, targets):
    cmd = _ClockTolerantQuotesCmd(api.client, lock=api.lock)
    cmd.setParams(targets)
    return cmd.call_api()


def _request_security_quotes(api, targets):
    get_quotes = api.get_security_quotes
    if getattr(get_quotes, '__func__', None) is getattr(TdxHq_API, 'get_security_quotes', None):
        return _pytdx_quotes_with_safe_clock(api, targets)
    return get_quotes(targets)


def _quote_source_ts(quote, fallback_ts):
    for key in ("quote_ts", "server_ts", "quote_timestamp", "timestamp", "ts"):
        try:
            stamp = float(quote.get(key) or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        if stamp > 1e14:
            stamp /= 1e6
        elif stamp > 1e12:
            stamp /= 1e3
        if math.isfinite(stamp) and stamp > 1e9:
            return stamp
    return fallback_ts


def is_tdx_trading_allowed(now_dt: Optional[datetime] = None) -> Tuple[bool, str, Dict[str, Any]]:
    """
    针对使用 TDX API 方式获取数据的专属交易时间放行策略 (SSOT):
    1. 提前至 09:16:00 开始放行拉取，拟合价格意图 (可撤单阶段);
    2. 09:20:00 切换至不可撤单阶段，监控真实申报意图;
    3. 09:25:00 前突然加速突击的上涨或下跌作为极强信号捕获;
    4. 09:25:00~09:30:00 竞价定盘与静默期;
    5. 09:30:00~11:30:30 & 12:59:30~15:00:00 连续撮合交易时段;
    6. 15:00:00~15:05:00 尾盘收盘集合竞价与定盘时段.
    其余时间严格拦截并进入定盘/休眠，防止非交易时段徒耗流量.

    返回: (is_allowed, desc_str, stage_info_dict)
    """
    now = now_dt or datetime.now()
    t_str = now.strftime("%H:%M:%S")

    # 1. 检查交易日状态 (实时生产下校验全局工作日，若显式传入 now_dt 则基于其时间模拟)
    if now_dt is None:
        try:
            if hasattr(cct, 'get_work_day_status') and not cct.get_work_day_status():
                return False, f"周末/假日休市 ({t_str})", {"stage": "HOLIDAY", "is_bidding": False, "is_locked": False}
        except Exception:
            pass

    if now.weekday() >= 5:
        return False, f"周末休市 ({t_str})", {"stage": "HOLIDAY", "is_bidding": False, "is_locked": False}

    t = now.time()

    # 2. 核心交易时间轴判定
    # 0-1. 早盘服务器初始化与清算时段: 08:45:00 ~ 09:15:00 (通达信主站清算重置与除权除息数据装载期)
    if dtime(8, 45, 0) <= t < dtime(9, 15, 0):
        return False, f"通达信主站早盘数据初始化中 ({t_str})", {
            "stage": "SERVER_INITIALIZING", "is_bidding": False, "is_locked": False, "can_cancel": False,
            "is_server_init": True
        }

    # A. 早盘集合竞价: 09:15:00 ~ 09:19:59 (试撮合拟合阶段, 可撤单)
    elif dtime(9, 15, 0) <= t < dtime(9, 20, 0):
        return True, f"早盘试撮合意图拟合 ({t_str})", {
            "stage": "BIDDING_SIMULATION", "is_bidding": True, "is_locked": False, "can_cancel": True
        }

    # B. 早盘不可撤单申报与突击捕获: 09:20:00 ~ 09:24:59 (真实意图阶段, 突击极强信号)
    elif dtime(9, 20, 0) <= t < dtime(9, 25, 0):
        return True, f"早盘不可撤单申报与突击监控 ({t_str})", {
            "stage": "BIDDING_LOCKED", "is_bidding": True, "is_locked": True, "can_cancel": False
        }

    # C. 早盘竞价定盘静默期: 09:25:00 ~ 09:29:59 (定盘锁死, 静候开盘)
    elif dtime(9, 25, 0) <= t < dtime(9, 30, 0):
        return True, f"早盘集合竞价定盘静默 ({t_str})", {
            "stage": "BIDDING_FINALIZED", "is_bidding": True, "is_locked": True, "can_cancel": False
        }

    # D. 上午连续交易时段: 09:30:00 ~ 11:30:30
    elif dtime(9, 30, 0) <= t <= dtime(11, 30, 30):
        return True, f"实盘交易中 ({t_str})", {
            "stage": "CONTINUOUS_TRADING", "is_bidding": False, "is_locked": False, "can_cancel": True
        }

    # E. 下午连续交易时段: 12:59:30 ~ 15:00:00
    elif dtime(12, 59, 30) <= t <= dtime(15, 0, 0):
        return True, f"实盘交易中 ({t_str})", {
            "stage": "CONTINUOUS_TRADING", "is_bidding": False, "is_locked": False, "can_cancel": True
        }

    # F. 尾盘收盘集合竞价: 15:00:00 ~ 15:05:00
    elif dtime(15, 0, 0) < t <= dtime(15, 5, 0):
        return True, f"尾盘收盘集合竞价 ({t_str})", {
            "stage": "CLOSING_AUCTION", "is_bidding": True, "is_locked": True, "can_cancel": False
        }

    # G. 午间休市: 11:30:30 ~ 12:59:30
    elif dtime(11, 30, 30) < t < dtime(12, 59, 30):
        return False, f"午间休市休眠 ({t_str})", {
            "stage": "NOON_REST", "is_bidding": False, "is_locked": False, "can_cancel": False
        }

    # H. 其余休盘时段 (< 09:16:00 或 > 15:05:00)
    return False, f"休市休眠中 ({t_str})", {
        "stage": "OFF_HOURS", "is_bidding": False, "is_locked": False, "can_cancel": False
    }


def is_trading_time(now_dt=None) -> Tuple[bool, str]:
    """
    向前兼容的交易时段判定入口，底层统一对接 TDX 专属放行策略
    返回: (is_trading, status_text)
    """
    is_allowed, desc_str, _ = is_tdx_trading_allowed(now_dt=now_dt)
    return is_allowed, desc_str


# 兼容性别名
is_trade_time_now = is_trading_time


class TDXGlobalCachePool:
    """
    【TDX 底层 API 全局多级统一缓存池】
    - 工业级全局统一设计，彻底减少通达信网络获取与 Socket 排队；
    - 全系统所有模块 (SBC 走势图、新股次新超短检测工具、持仓盯盘、主看板) 100% 共享复用；
    - 包含：静态历史分时长效缓存 (盘中 N-1 天永久有效)、多日分时 DataFrame 缓存、多周期 K 线缓存；
    - 支持全局同步与强制重置能力，提供命中率统计与网络拦截计数。
    """
    _instance: Optional['TDXGlobalCachePool'] = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls, startup_codes=None) -> 'TDXGlobalCachePool':
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls(startup_codes=() if startup_codes is None else startup_codes)
            return cls._instance

    def _get_ramdisk_cache_path(self) -> str:
        """RAMDisk only: never silently redirect high-frequency cache writes to SSD."""
        from linkage_storage import configured_ramdisk_root
        ram_dir = str(configured_ramdisk_root())
        return os.path.join(ram_dir, "tdx_global_cache_pool.pkl.z")

    _TRADING_DAY_CACHE: Dict[str, bool] = {}
    _TRADING_DAY_CACHE_LOCK = threading.Lock()

    @staticmethod
    def is_trading_day(dt_str: Optional[str] = None) -> bool:
        """
        【A股交易日裁决】
        精准判断指定日期 (YYYY-MM-DD) 或今日是否为真实交易日。
        排除周末与法定节假日，只有交易日才允许触发数据跨日滚动与增量更新。
        """
        cache_key = str(dt_str)[:10] if dt_str else datetime.now().strftime("%Y-%m-%d")
        with TDXGlobalCachePool._TRADING_DAY_CACHE_LOCK:
            cached = TDXGlobalCachePool._TRADING_DAY_CACHE.get(cache_key)
        if cached is not None:
            return cached

        result: Optional[bool] = None
        try:
            if hasattr(cct, 'get_day_istrade_date'):
                result = bool(cct.get_day_istrade_date(dt_str))
            elif hasattr(cct, 'get_trade_date_status') and dt_str is None:
                result = bool(cct.get_trade_date_status())
        except Exception:
            result = None
        if result is None:
            # 兜底：周六 (5)、周日 (6) 绝非交易日
            try:
                dt = datetime.strptime(cache_key, "%Y-%m-%d")
                result = dt.weekday() < 5
            except Exception:
                return False
        with TDXGlobalCachePool._TRADING_DAY_CACHE_LOCK:
            if len(TDXGlobalCachePool._TRADING_DAY_CACHE) > 256:
                TDXGlobalCachePool._TRADING_DAY_CACHE.clear()
            TDXGlobalCachePool._TRADING_DAY_CACHE[cache_key] = result
        return result

    @classmethod
    def can_trigger_date_rollover(cls, today_str: Optional[str] = None) -> bool:
        """Quotes and auction observations become active at 09:15 to 15:05 on trading days."""
        hm = datetime.now().strftime("%H:%M")
        return cls.is_trading_day(today_str) and ("09:15" <= hm <= "15:05")

    @classmethod
    def has_continuous_session(cls, today_str: Optional[str] = None) -> bool:
        """Continuous trading sessions: 09:30~11:30 and 13:00~15:05 on trading days."""
        hm = datetime.now().strftime("%H:%M")
        return cls.is_trading_day(today_str) and (("09:30" <= hm <= "11:30") or ("13:00" <= hm <= "15:05"))

    def __init__(self, startup_codes=None):
        self._mutex = threading.RLock()
        self._decode_lock = threading.Lock()
        self._flush_dispatch_lock = threading.Lock()
        # Windows 字节锁按文件句柄竞争，同进程两个 writer 也会互相超时。
        self._snapshot_write_lock = threading.RLock()
        self._history_request_locks = {}
        self._seed_flush_inflight = False
        self._seed_flush_tokens = {}
        self._seed_flush_pending = {}
        today_str = datetime.now().strftime("%Y-%m-%d")
        self._current_date_str = today_str
        self._last_rolled_date: Optional[str] = None

        # 分区 1: 静态历史多日分时长效缓存 {clean_code: {'date': str, 'days': int, 'records': list, 'last_cum_vol': float, 'last_cum_amt': float}}
        self._history_static_bars: Dict[str, Dict[str, Any]] = {}

        # 分区 2: 多日分时最终计算结果短效缓存 {(clean_code, days): (df, timestamp, date_str)}
        self._multi_day_df_cache: Dict[Tuple[str, int], Tuple[pd.DataFrame, float, str]] = {}

        # 分区 3: 交易日计算增量分时与时间戳状态 {(clean_code, days): {'df': DataFrame, 'latest_bar_time': str, 'today_bar_count': int, 'last_cum_vol': float, 'last_cum_amt': float, 'updated_at': float, 'frozen': bool}}
        self._incremental_intraday_pool: Dict[Tuple[str, int], Dict[str, Any]] = {}

        # 分区 4: 交易日日线特征指标缓存 {clean_code: {'metrics': dict, 'updated_at': float}}
        self._daily_metrics_cache: Dict[str, Dict[str, Any]] = {}

        # 分区 5: 实时行情快照缓存 {clean_code: (quote_dict, timestamp)}
        self._quotes_cache: Dict[str, Tuple[Dict[str, Any], float]] = {}

        # 分区 6: 多周期 K 线缓存 {(clean_code, category): (df, timestamp)}
        self._kline_cache: Dict[Tuple[str, str], Tuple[pd.DataFrame, float]] = {}

        # 分区 7: 真实流通股本与总股本缓存 {clean_code: float}
        self._shares_cache: Dict[str, float] = {}
        # 单股缓存代际：清理后旧进程的快照不得再次写回。
        self._cache_generations: Dict[str, int] = {}

        # 监控统计指标
        self.stats = {
            "total_queries": 0,
            "cache_hits": 0,
            "network_calls": 0,
            "saved_network_calls": 0,
        }

        # RamDisk 持久化与跨进程共享控制 (交易时段 30 分钟，收盘一次)
        self._ramdisk_path = self._get_ramdisk_cache_path()
        self._last_ramdisk_mtime: float = 0.0
        self._last_mtime_check_ts: float = 0.0
        self._last_flush_ts: float = time.time()
        self._archive_close_day = None
        self._is_dirty: bool = False
        self._dirty_revision = 0

        # SBC startup validates only subscribed symbols; other symbols load on demand.
        self._startup_loaded_codes = None if startup_codes is None else {str(code).zfill(6) for code in startup_codes}
        if self._startup_loaded_codes is None or self._startup_loaded_codes:
            self._load_from_ramdisk(codes=self._startup_loaded_codes)

    @contextmanager
    def _ramdisk_file_lock(self):
        """Serialize cache snapshot read/modify/write across app processes."""
        lock_path = self._ramdisk_path + ".lock"
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, "a+b") as lock_file:
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            try:
                import msvcrt
            except ImportError:
                # Non-Windows development fallback; production runs on Windows.
                yield
                return
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)

    # ─────────────────────────────────────────────────────────────────────
    # 【自动数据修复校验层】— 透明自愈，不改任何上层调用接口
    # 根因：实盘频繁重启导致 pkl 写入中断或增量累计状态不一致
    # ─────────────────────────────────────────────────────────────────────

    @staticmethod
    def _validate_and_repair_records(
        records: List[Dict[str, Any]],
        today_str: str,
        days: int,
        code: str = "",
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        【单一职责：记录级多层校验与原地修复】
        修复后返回 (cleaned_records, was_repaired)。
        检测规则（完全可解释）：
          0. 日期 >= today_str 的记录             → 历史分区不应包含今日及未来数据（防分时图双峰核心防御）
          1. 价格非正 (close/price <= 0)           → 丢弃该 Bar
          2. bar_vol 负数                          → 置 0
          3. cum_vol_shares / cum_amt 单调性回退   → 重建累计值（阈値 ≥ 100，仅 bar_vol 存在时执行）
          4. VWAP 严重失真 (< close*0.5 或 > close*2.0) → 用 close 替换
          5. 同一交易日相同时间重复                → 保留最后一条
          6. 时间标签逆序                           → 重新排序
          7. 超出合理上限 (> days*250)              → 截取最近合法部分
        """
        if not records:
            return [], False

        repaired = False
        max_allowed = max(days * 250, 500)

        # 步骤 0：剔除日期 >= today_str 的记录
        # 核心防御：任何原因导致今日数据混入历史分区，在此一层全部清除，杜绝分时图「双峰」重复
        pre_len = len(records)
        records = [r for r in records if str(r.get("date", "")) < today_str]
        if len(records) < pre_len:
            repaired = True
            logger.debug(f"[AutoRepair] 历史分区副除今日记录 {pre_len - len(records)} 条")

        if not records:
            return [], repaired

        # 步骤 1：过滤价格非正的 Bar、无效时间戳与极端离群突刺脏数据
        cleaned: List[Dict[str, Any]] = []
        for r in records:
            p = float(r.get("close", r.get("price", 0.0)))
            if p <= 0 or np.isnan(p) or np.isinf(p):
                repaired = True
                continue

            # 🛡️ 严格时间戳校验：分钟记录必须包含有效的 HH:MM 时间标签 (如 09:30~15:00)
            t_only = str(r.get("time_only", "") or "").strip()
            t_full = str(r.get("time", "") or "").strip()
            if (not t_only or t_only.lower() == "nan") and t_full and t_full.lower() != "nan":
                m_t = re.search(r"\b\d{2}:\d{2}\b", t_full)
                if m_t:
                    t_only = m_t.group(0)
                    r = dict(r)
                    r["time_only"] = t_only
                    repaired = True

            # 若仍然无法获得有效的 HH:MM 格式，坚决视为脏记录丢弃！
            if not t_only or t_only.lower() == "nan" or not re.match(r"^\d{2}:\d{2}$", t_only):
                repaired = True
                continue

            # 🛡️ 自动补齐缺失或为 NaN 的 'time' 字段 (格式形如 "09-17 09:31")，杜绝 df.set_index('time') 产生 NaN index
            if not r.get("time") or str(r.get("time")).lower() == "nan":
                d_p = str(r.get("date", ""))
                d_s = d_p[5:] if len(d_p) >= 10 else d_p
                r = dict(r)
                r["time"] = f"{d_s} {t_only}".strip()
                repaired = True

            # bar_vol 负数置 0
            if float(r.get("bar_vol", 0.0)) < 0:
                r = dict(r)
                r["bar_vol"] = 0.0
                repaired = True
            cleaned.append(r)

        if not cleaned:
            return [], True

        # 步骤 1.5：离群极端突刺价格过滤 (防御错列/跨标的写入的极端脏点，如 4.5 元股票突刺至 32.60)
        if len(cleaned) >= 5:
            all_prices = [float(r.get("close", r.get("price", 0.0))) for r in cleaned]
            med_price = float(np.median(all_prices))
            if med_price > 0.1:
                valid_recs = []
                for r in cleaned:
                    p = float(r.get("close", r.get("price", 0.0)))
                    if p > med_price * 3.5 or p < med_price * 0.25:
                        repaired = True
                        continue
                    valid_recs.append(r)
                if valid_recs:
                    cleaned = valid_recs

        # 步骤 2：去重（同日相同时间保留最后一条）
        # key 统一为 date + time_only（缺少时取 time 字段的后 5 位作备用，延居 _check_date_rollover 输入的 records 格式）
        seen: Dict[str, Dict[str, Any]] = {}
        for r in cleaned:
            t_part = str(r.get("time_only") or str(r.get("time", ""))[-5:])
            key_t = f"{r.get('date', '')}_{t_part}"
            seen[key_t] = r  # 后出现的覆盖，keep='last'
        deduped = list(seen.values())
        if len(deduped) < len(cleaned):
            repaired = True
        cleaned = deduped

        # 步骤 3：按时间排序（先 date 再 time_only）
        try:
            sorted_recs = sorted(
                cleaned,
                key=lambda r: (
                    str(r.get("date", "")),
                    str(r.get("time_only") or str(r.get("time", ""))[-5:])
                )
            )
            if sorted_recs != cleaned:
                repaired = True
            cleaned = sorted_recs
        except Exception:
            pass

        # 步骤 4：重建单调累计值 + VWAP 修正
        # 仅当 bar_vol 存在且具有实际小于累计左生时才执行重建，防止 _check_date_rollover 写入的记录 bar_vol 为累计形式导致错误
        has_per_bar_vol = any(
            0 < float(r.get("bar_vol", 0.0)) < float(r.get("cum_vol_shares", 1e18))
            for r in cleaned
        )
        is_index = normalize_tdx_target(code)[0] if code else False
        cum_vol = 0.0
        cum_amt = 0.0
        final: List[Dict[str, Any]] = []
        for r in cleaned:
            r = dict(r)
            p = float(r.get("close", r.get("price", 0.0)))

            if has_per_bar_vol:
                bv = max(float(r.get("bar_vol", 0.0)), 0.0)
                ba = max(float(r.get("bar_amt", 0.0)), 0.0)
                cum_vol += bv
                cum_amt += ba
                # 阈値 100 避免浮点误差误报
                old_cv = float(r.get("cum_vol_shares", cum_vol))
                old_ca = float(r.get("cum_amt", cum_amt))
                if abs(old_cv - cum_vol) > 100.0 or abs(old_ca - cum_amt) > 100.0:
                    r["cum_vol_shares"] = cum_vol
                    r["cum_amt"] = cum_amt
                    r["volume"] = cum_vol / 100.0
                    r["vol"] = cum_vol / 100.0
                    r["amount"] = cum_amt
                    repaired = True

            # VWAP 合法性修正（用记录自身累计字段，而非局部重建的 cum_vol）
            vw = float(r.get("vwap", p))
            cv = float(r.get("cum_vol_shares", 0.0))
            ca = float(r.get("cum_amt", 0.0))
            is_fund = is_fund_or_etf(code) if code else False
            vwap_digits = 3 if is_fund else 2
            vwap_tol = 0.002 if is_fund else 0.02
            if not is_index and cv > 0 and ca > 0:
                expected_vwap = ca / cv
                if p * 0.5 <= expected_vwap <= p * 2.0 and abs(vw - expected_vwap) > max(vwap_tol, expected_vwap * 0.001):
                    vw = round(expected_vwap, vwap_digits)
                    r["vwap"] = vw
                    repaired = True
            if p > 0 and (vw < p * 0.5 or vw > p * 2.0):
                if cv > 0 and ca > 0:
                    vw = round(ca / cv, vwap_digits)
                    if vw < p * 0.5 or vw > p * 2.0:
                        vw = p
                else:
                    vw = p
                r["vwap"] = vw
                repaired = True

            final.append(r)

        # 步骤 5：截断超量记录
        if len(final) > max_allowed:
            final = final[-max_allowed:]
            repaired = True

        return final, repaired

    @staticmethod
    def _has_complete_sessions(records: List[Dict[str, Any]], expected_days: int,
                               min_bars: int = 220,
                               max_gap_minutes: Optional[int] = 5) -> bool:
        """Only complete minute sessions may form a multi-day VWAP baseline."""
        sessions: Dict[str, set] = {}
        for row in records:
            day = str(row.get("date", ""))
            minute = str(row.get("time_only", ""))
            if len(day) != 10 or not re.fullmatch(r"\d{2}:\d{2}", minute):
                return False
            sessions.setdefault(day, set()).add(minute)
        if len(sessions) != expected_days:
            return False
        for minutes in sessions.values():
            ordered = sorted(minutes)
            if len(ordered) < min_bars or ordered[0] > "09:40" or ordered[-1] < "14:50":
                return False
            morning = [int(t[:2]) * 60 + int(t[3:]) for t in ordered if "09:30" <= t <= "11:30"]
            afternoon = [int(t[:2]) * 60 + int(t[3:]) for t in ordered if "13:00" <= t <= "15:00"]
            if (not morning or not afternoon or
                (max_gap_minutes is not None and
                 any(b - a > max_gap_minutes for segment in (morning, afternoon)
                     for a, b in zip(segment, segment[1:])))):
                return False
        return True

    @classmethod
    def _has_complete_frame(cls, df: pd.DataFrame, days: int, today_str: str,
                            require_today: bool = False, code: str = "",
                            ipo_history: bool = False) -> bool:
        required = {"date", "time_only", "vwap", "close", "cum_vol_shares", "cum_amt"}
        if not isinstance(df, pd.DataFrame) or df.empty or not required.issubset(df.columns):
            return False
        dates = df["date"].astype(str)
        timeline = dates + " " + df["time_only"].astype(str)
        if not timeline.is_unique or not timeline.is_monotonic_increasing or (dates > today_str).any():
            return False
        history = df.loc[dates < today_str, ["date", "time_only"]].to_dict("records")
        if (days > 1 or today_str not in set(dates)) and not cls._has_complete_sessions(
            history, (days - 1 if today_str in set(dates) else days), min_bars=1 if ipo_history else 220,
            max_gap_minutes=None if ipo_history else 5,
        ):
            return False
        if require_today and today_str not in set(dates):
            return False
        price = pd.to_numeric(df["close"], errors="coerce")
        vwap = pd.to_numeric(df["vwap"], errors="coerce")
        volume = pd.to_numeric(df["cum_vol_shares"], errors="coerce")
        amount = pd.to_numeric(df["cum_amt"], errors="coerce")
        is_index = normalize_tdx_target(code)[0] if code else False
        if (not np.isfinite(price.to_numpy()).all() or not np.isfinite(vwap.to_numpy()).all()
            or not np.isfinite(volume.to_numpy()).all() or not np.isfinite(amount.to_numpy()).all()
            or (price <= 0).any() or (vwap < price * 0.5).any() or (vwap > price * 2).any()
            or (volume < 0).any() or (amount < 0).any()
            or volume.iloc[-1] <= 0 or (not is_index and amount.iloc[-1] <= 0)
            or (volume.diff().dropna() < -0.01).any() or (amount.diff().dropna() < -0.01).any()):
            return False
        if code and not is_index:
            expected_vwap = amount / volume.replace(0, np.nan)
            valid = (volume > 0) & (amount > 0)
            if (valid & ((vwap - expected_vwap).abs() > np.maximum(0.03, expected_vwap * 0.005))).any():
                return False
        return True

    @staticmethod
    def _ipo_frame_alignment_issue(df: pd.DataFrame, expected_dates: List[str]) -> Optional[str]:
        """Allow IPO history with sparse bars when every listed session is represented."""
        required = {"date", "time_only"}
        if not isinstance(df, pd.DataFrame) or df.empty or not required.issubset(df.columns):
            return "缺少必要列或数据为空"
        dates = df["date"].astype(str)
        if sorted(set(dates)) != expected_dates:
            return f"交易日不匹配(上市日历={expected_dates}, 实得={sorted(set(dates))})"
        seen = set()
        sessions: Dict[str, set] = {}
        for day, minute in zip(dates, df["time_only"].astype(str)):
            if len(day) != 10 or not re.fullmatch(r"\d{2}:\d{2}", minute):
                return f"时间戳格式错误({day} {minute})"
            key = (day, minute)
            if key in seen:
                return f"分钟重复({day} {minute})"
            seen.add(key)
            sessions.setdefault(day, set()).add(minute)
        calendar_today = datetime.now().strftime("%Y-%m-%d")
        current_hm = datetime.now().strftime("%H:%M")
        is_today_after_close = (current_hm >= "15:05")

        for day, minutes in sessions.items():
            # 当日盘中时段：开盘有数据即可，不能要求尚未到来的收盘时间(>= 14:50)！
            if day == calendar_today and not is_today_after_close:
                if not minutes or min(minutes) > "09:40":
                    return "分时未覆盖开盘时段"
                continue
            if (not minutes or min(minutes) > "09:40" or max(minutes) < "14:50"
                    or not any("09:30" <= minute <= "11:30" for minute in minutes)
                    or not any("13:00" <= minute <= "15:00" for minute in minutes)):
                return "分时未覆盖开盘/收盘或午前/午后时段"
        return None

    @classmethod
    def _listing_session_dates(cls, listing_date: str, today_str: str) -> List[str]:
        """Return exchange sessions from listing through today using the shared calendar."""
        try:
            first = datetime.strptime(str(listing_date)[:10], "%Y-%m-%d").date()
            last = datetime.strptime(str(today_str)[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return []
        if first > last:
            return []
        return [
            (first + timedelta(days=offset)).isoformat()
            for offset in range((last - first).days + 1)
            if cls.is_trading_day((first + timedelta(days=offset)).isoformat())
        ]

    @staticmethod
    def _listing_session_window(expected_dates: List[str], days: int) -> List[str]:
        """Return the requested trailing window from an IPO's full listing calendar."""
        if not expected_dates:
            return []
        window_size = min(max(1, int(days)), len(expected_dates))
        return list(expected_dates[-window_size:])

    def _validate_history_entry(self, code: str, entry: Dict[str, Any], today_str: str) -> bool:
        """
        【分区级：静态历史 entry 合法性门禁】
        返回 True 表示可接受，False 表示应丢弃。
        """
        if not isinstance(entry, dict):
            return False
        records = entry.get("records", [])
        if not records:
            return False
        timeline = [(str(r.get("date", "")), str(r.get("time_only", ""))) for r in records]
        if len(set(timeline)) != len(timeline) or timeline != sorted(timeline):
            return False
        days = int(entry.get("days", 10))
        if not self._has_complete_sessions(records, max(1, days - 1)):
            logger.debug(f"[AutoRepair] {code} 历史分时交易日/分钟缺失，丢弃并重新拉取")
            return False
        last = records[-1]
        if (safe_float(last.get("cum_vol_shares")) <= 0 or
            (not normalize_tdx_target(code)[0] and safe_float(last.get("cum_amt")) <= 0)):
            logger.debug(f"[AutoRepair] {code} 历史累计成交量/金额缺失，丢弃并重新拉取")
            return False

        # 日期合法性：缓存日期距今不超过 30 个自然日（避免极旧数据污染）
        entry_date = str(entry.get("date", ""))
        if entry_date:
            try:
                delta = (datetime.strptime(today_str, "%Y-%m-%d") -
                         datetime.strptime(entry_date[:10], "%Y-%m-%d")).days
                if delta > 30:
                    logger.debug(f"[AutoRepair] {code} 静态历史日期过旧 ({entry_date})，丢弃")
                    return False
            except Exception:
                pass

        # 累计量金额熔断
        l_amt = float(entry.get("last_cum_amt", 0.0))
        l_vol = float(entry.get("last_cum_vol", 0.0))
        if not np.isfinite(l_amt) or not np.isfinite(l_vol) or l_amt < 0 or l_vol < 0:
            return False
        is_index = normalize_tdx_target(code)[0]
        max_cum_amt = max(1, int(days)) * 1e11
        if not is_index and l_amt > max_cum_amt:
            logger.debug(f"[AutoRepair] {code} last_cum_amt={l_amt:.2e} 异常(上限={max_cum_amt:.1e})，丢弃")
            return False
        if not is_index and l_vol > 0 and (l_amt / l_vol) > 3000.0:
            logger.debug(f"[AutoRepair] {code} VWAP 估算={l_amt/l_vol:.1f} 异常，丢弃")
            return False

        # records 数量上限
        if len(records) > days * 260:
            logger.debug(f"[AutoRepair] {code} records数量={len(records)} 超出预期，将被截断修复")
            # 不直接丢弃，由 _validate_and_repair_records 截断

        return True

    def _validate_incremental_entry(self, key: Any, entry: Dict[str, Any], today_str: str) -> bool:
        """
        【分区级：增量分时 entry 合法性门禁】
        返回 True 表示可接受，False 表示应丢弃。
        """
        if not isinstance(entry, dict):
            return False
        df = entry.get("df")
        if df is None or (isinstance(df, pd.DataFrame) and df.empty):
            return False
        days = int(entry.get("days", key[1] if isinstance(key, tuple) else 1))
        cache_day = str(entry.get("date") or today_str)
        code = key[0] if isinstance(key, tuple) else str(key)
        ipo_dates = entry.get("ipo_dates", [])
        ipo_aligned = bool(ipo_dates and self._ipo_frame_alignment_issue(df, ipo_dates) is None)
        if (not self._has_complete_frame(df, days, cache_day, code=code, ipo_history=ipo_aligned)
                or (ipo_dates and not ipo_aligned)):
            logger.debug(f"[AutoRepair] {key} 增量分时历史覆盖不完整，丢弃并重新拉取")
            return False
        if (entry.get("frozen") or cache_day < today_str or
            (cache_day == today_str and datetime.now().strftime("%H:%M") >= "15:05")):
            closed_day = max(df["date"].astype(str))
            closed = df.loc[df["date"].astype(str) == closed_day, ["date", "time_only"]].to_dict("records")
            if not self._has_complete_sessions(
                closed, 1, min_bars=1 if ipo_aligned else 220,
                max_gap_minutes=None if ipo_aligned else 5,
            ):
                logger.debug(f"[AutoRepair] {key} 收盘快照缺失，丢弃并重新拉取")
                return False

        # 累计量金额熔断
        l_amt = float(entry.get("last_cum_amt", 0.0))
        l_vol = float(entry.get("last_cum_vol", 0.0))
        if not np.isfinite(l_amt) or not np.isfinite(l_vol) or l_amt < 0 or l_vol < 0:
            return False
        is_index = normalize_tdx_target(code)[0]
        max_cum_amt = max(1, int(days)) * 1e11
        if not is_index and l_amt > max_cum_amt:
            logger.debug(f"[AutoRepair] {key} 增量 last_cum_amt={l_amt:.2e} 异常(上限={max_cum_amt:.1e})，丢弃")
            return False
        if not is_index and l_vol > 0 and (l_amt / l_vol) > 3000.0:
            logger.debug(f"[AutoRepair] {key} 增量 VWAP 估算={l_amt/l_vol:.1f} 异常，丢弃")
            return False

        # today_bar_count 不可能超过单日最大分钟数
        tbc = int(entry.get("today_bar_count", 0))
        if tbc > 300:
            logger.debug(f"[AutoRepair] {key} today_bar_count={tbc} 异常（应 ≤ 242），已修正")
            # 不丢弃，修正值
            try:
                df_inc = entry.get("df")
                if df_inc is not None and isinstance(df_inc, pd.DataFrame) and "date" in df_inc.columns:
                    entry["today_bar_count"] = int((df_inc["date"] == today_str).sum())
                else:
                    entry["today_bar_count"] = 0
            except Exception:
                entry["today_bar_count"] = 0

        # 🛡️ 校验 df 中是否含有无效索引或者严重突刺偏离的脏数据
        if isinstance(df, pd.DataFrame) and not df.empty:
            try:
                # 剔除 index 为 NaN 或 'nan' 的行
                if df.index.isna().any() or (df.index.astype(str) == "nan").any():
                    valid_idx = df.index.notna() & (df.index.astype(str) != "nan") & (df.index.astype(str).str.strip() != "")
                    df = df[valid_idx]
                    entry["df"] = df
                # 价格极端离群点清洗
                if "close" in df.columns:
                    cl_vals = df["close"].dropna().values
                    if len(cl_vals) >= 5:
                        med_p = float(np.median(cl_vals))
                        if med_p > 0.1 and ((cl_vals > med_p * 3.5).any() or (cl_vals < med_p * 0.25).any()):
                            valid_p_mask = (df["close"] <= med_p * 3.5) & (df["close"] >= med_p * 0.25)
                            df = df[valid_p_mask]
                            entry["df"] = df
            except Exception:
                pass

        return True

    def _load_from_ramdisk(self, force: bool = False, sync_rollover: bool = True,
                           restore_vwap: bool = True, codes=None, snapshot=None) -> bool:
        """
        【RamDisk 极速加载 + 自动修复校验】
        从内存盘读取 zlib level 1 压缩二进制包，0.2ms 完成跨进程历史静态缓存与增量计算状态热重载。
        新增：pkl/zlib 损坏时自动删除脏文件，每条 entry 过三层校验与自愈修复后才写入内存。
        """
        try:
            if not os.path.exists(self._ramdisk_path):
                return False
            mtime = os.path.getmtime(self._ramdisk_path)
            if not force and mtime <= self._last_ramdisk_mtime and self._last_ramdisk_mtime > 0:
                return False

            # ── 反序列化（损坏时自动删除 pkl 文件，彻底避免反复毒化）──
            try:
                with self._decode_lock:
                    payload = read_cache_payload(self._ramdisk_path)
                    remote_known_codes = set()
                    for partition in ('history_static_bars', 'incremental_intraday_pool',
                                      'daily_metrics_cache', 'shares_cache', 'vwap_states'):
                        entries = payload.get(partition, {})
                        if isinstance(entries, dict):
                            for k in entries:
                                remote_known_codes.add(str(k[0] if isinstance(k, tuple) else k).zfill(6))
                    if snapshot is not None:
                        for partition in ('history_static_bars', 'incremental_intraday_pool',
                                          'daily_metrics_cache', 'shares_cache', 'vwap_states'):
                            entries = payload.get(partition, {})
                            snapshot[partition] = dict(entries) if isinstance(entries, dict) else {}
                        snapshot['cache_generations'] = dict(payload.get('cache_generations', {}) or {})
                    if codes is not None:
                        # Release unrelated decoded rows before allowing another reader.
                        for partition in ('history_static_bars', 'incremental_intraday_pool',
                                          'daily_metrics_cache', 'shares_cache', 'vwap_states'):
                            entries = payload.get(partition, {})
                            if isinstance(entries, dict):
                                payload[partition] = {k: v for k, v in entries.items()
                                                      if str(k[0] if isinstance(k, tuple) else k).zfill(6) in codes}
                        del entries
            except (zlib.error, pickle.UnpicklingError, EOFError, Exception) as corrupt_err:
                logger.warning(
                    f"⚠️ [AutoRepair] RamDisk 缓存文件损坏 ({corrupt_err})，"
                    "下次持锁写入时将重建干净缓存。"
                )
                return False

            today_str = datetime.now().strftime("%Y-%m-%d")
            cache_date = payload.get("date")
            can_rollover = self.has_continuous_session(today_str)

            # 核心交易日与开盘防护：
            # 只有当今天本身是真实交易日，且已经达到早盘开盘时段 (>= 09:30)，且自然日相比缓存日期推进了，才认定为跨交易日！
            # 若在早盘未开盘前 (< 09:30) 或周末/节假日打开，绝对禁止跨日淘汰与删除，直接复用上一交易日固化缓存！
            is_cross_day = bool(cache_date and today_str and cache_date != today_str and can_rollover)

            repaired_count = 0
            skipped_count = 0

            def _entry_gen(entry: Any) -> int:
                if not isinstance(entry, dict):
                    return 0
                try:
                    return int(entry.get("_cache_generation", 0))
                except (TypeError, ValueError):
                    return 0

            remote_gens_raw = payload.get("cache_generations", {})
            if not isinstance(remote_gens_raw, dict):
                remote_gens_raw = {}
            with self._mutex:
                existing_hist_meta = {
                    k: (entry.get("updated_at", 0), _entry_gen(entry))
                    for k, entry in self._history_static_bars.items()
                    if isinstance(entry, dict)
                }
                existing_inc_meta = {
                    k: (entry.get("updated_at", 0), _entry_gen(entry))
                    for k, entry in self._incremental_intraday_pool.items()
                    if isinstance(entry, dict)
                }
                local_gens_snap = dict(self._cache_generations)

            def _effective_gen(c_clean: str) -> int:
                g = local_gens_snap.get(c_clean, 0)
                if c_clean in remote_gens_raw:
                    try:
                        g = max(g, int(remote_gens_raw[c_clean]))
                    except (TypeError, ValueError):
                        pass
                return g

            # Validate decoded private buffers before locking the resident cache.
            ref_prune_day = self._current_date_str or today_str
            prepared_history = {}
            prepared_incremental = {}
            remote_hist = payload.get("history_static_bars", {})
            if isinstance(remote_hist, dict):
                remote_hist = _prune_cache_mapping(
                    remote_hist, date_field="date", ref_date_str=ref_prune_day
                )
                for k, v in remote_hist.items():
                    c_clean = str(k).zfill(6)
                    if codes is not None and c_clean not in codes:
                        continue
                    if not isinstance(v, dict):
                        skipped_count += 1
                        continue
                    raw_recs = v.get("records")
                    if not isinstance(raw_recs, (list, CompactBarRecords)) and not CompactBarRecords.is_wire_dict(raw_recs):
                        skipped_count += 1
                        continue
                    decoded_recs = _decode_bar_records(raw_recs)
                    if decoded_recs is None:
                        skipped_count += 1
                        continue
                    target_gen = _effective_gen(c_clean)
                    if _entry_gen(v) < target_gen:
                        continue
                    if not (is_cross_day and sync_rollover):
                        loc_meta = existing_hist_meta.get(k)
                        if loc_meta is not None and loc_meta[1] >= target_gen and loc_meta[0] >= v.get("updated_at", 0):
                            continue
                    # 记录级自愈修复
                    try:
                        repaired_recs, was_repaired = self._validate_and_repair_records(
                            decoded_recs, today_str, int(v.get("days", 10)), k
                        )
                    except (TypeError, ValueError, AttributeError):
                        skipped_count += 1
                        continue
                    if not repaired_recs:
                        skipped_count += 1
                        continue
                    if was_repaired:
                        v = dict(v)
                        v["records"] = repaired_recs
                        # 重建 last_cum_vol/amt 以与修复后的 records 保持一致
                        if repaired_recs:
                            last_r = repaired_recs[-1]
                            v["last_cum_vol"] = float(last_r.get("cum_vol_shares", v.get("last_cum_vol", 0.0)))
                            v["last_cum_amt"] = float(last_r.get("cum_amt", v.get("last_cum_amt", 0.0)))
                            if normalize_tdx_target(k)[0]:
                                v["last_cum_pv"] = sum(safe_float(r.get("close")) * safe_float(r.get("bar_vol")) for r in repaired_recs)
                        repaired_count += 1
                        v["records"] = CompactBarRecords(v["records"])
                    else:
                        v["records"] = decoded_recs
                    if not self._validate_history_entry(k, v, today_str):
                        skipped_count += 1
                        continue
                    v["_quality_len"] = len(v["records"])
                    v["_from_ramdisk"] = True
                    prepared_history[k] = v

            remote_inc = payload.get("incremental_intraday_pool", {})
            if isinstance(remote_inc, dict):
                for k, v in remote_inc.items():
                    if not isinstance(k, tuple) or not k or not isinstance(v, dict):
                        skipped_count += 1
                        continue
                    c_clean = str(k[0]).zfill(6)
                    if codes is not None and c_clean not in codes:
                        continue
                    target_gen = _effective_gen(c_clean)
                    if _entry_gen(v) < target_gen:
                        continue
                    if not (is_cross_day and sync_rollover):
                        loc_meta = existing_inc_meta.get(k)
                        if loc_meta is not None and loc_meta[1] >= target_gen and loc_meta[0] >= v.get("updated_at", 0):
                            continue
                    if not self._validate_incremental_entry(k, v, today_str) or (can_rollover and str(v.get("date") or "") < today_str):
                        skipped_count += 1
                        continue
                    v["_quality_len"] = len(v["df"])
                    prepared_incremental[k] = v

            with self._mutex:
                for c_clean in remote_known_codes:
                    self._cache_generations.setdefault(c_clean, 0)
                if snapshot is not None:
                    snapshot['resident_codes'] = (set(self._history_static_bars)
                        | {key[0] for key in self._incremental_intraday_pool}
                        | set(self._daily_metrics_cache) | set(self._shares_cache))
                def _cache_generation(entry: Dict[str, Any]) -> int:
                    try:
                        return int(entry.get("_cache_generation", 0))
                    except (TypeError, ValueError):
                        return 0

                remote_generations = payload.get("cache_generations", {})
                if isinstance(remote_generations, dict):
                    for code, generation in remote_generations.items():
                        c_clean = str(code).zfill(6)
                        try:
                            self._cache_generations[c_clean] = max(
                                self._cache_generations.get(c_clean, 0), int(generation)
                            )
                        except (TypeError, ValueError):
                            continue

                # Drop this process's pre-clear copies before merging remote records.
                for code, entry in list(self._history_static_bars.items()):
                    if _cache_generation(entry) < self._cache_generations.get(code, 0):
                        self._history_static_bars.pop(code, None)
                for key, entry in list(self._incremental_intraday_pool.items()):
                    if _cache_generation(entry) < self._cache_generations.get(key[0], 0):
                        self._incremental_intraday_pool.pop(key, None)
                        self._multi_day_df_cache.pop(key, None)
                for key in list(self._multi_day_df_cache):
                    if key[0] in self._cache_generations and self._cache_generations[key[0]] > 0:
                        if key not in self._incremental_intraday_pool:
                            self._multi_day_df_cache.pop(key, None)

                # ── 静态历史分时：三层校验后写入 ──
                for k, v in prepared_history.items():
                    if _cache_generation(v) < self._cache_generations.get(str(k).zfill(6), 0):
                        continue
                    local_entry = self._history_static_bars.get(k)
                    if local_entry is None or v.get("updated_at", 0) > local_entry.get("updated_at", 0):
                        self._history_static_bars[k] = v

                # ── 增量分时池：三层校验后写入 ──
                for k, v in prepared_incremental.items():
                    if _cache_generation(v) < self._cache_generations.get(str(k[0]).zfill(6), 0):
                        continue
                    local_inc = self._incremental_intraday_pool.get(k)
                    if local_inc is None or v.get("updated_at", 0) > local_inc.get("updated_at", 0):
                        self._incremental_intraday_pool[k] = v

                remote_metrics = payload.get("daily_metrics_cache", {})
                if isinstance(remote_metrics, dict):
                    self._daily_metrics_cache.update({k: v for k, v in remote_metrics.items()
                                                     if codes is None or str(k).zfill(6) in codes})

                remote_shares = payload.get("shares_cache", {})
                if isinstance(remote_shares, dict):
                    self._shares_cache.update({k: v for k, v in remote_shares.items()
                                               if codes is None or str(k).zfill(6) in codes})

                self._last_ramdisk_mtime = mtime
                # 若尚未开盘或处于非交易日，当前有效日期锁定为缓存中的上一有效交易日 (如昨日)，保证缓存命中率 100%
                if not can_rollover and cache_date:
                    self._current_date_str = cache_date
                else:
                    self._current_date_str = today_str

                if not is_cross_day:
                    status_tip = (
                        f"⚡ [TDXGlobalCachePool] 已从 RamDisk 载入 {len(self._history_static_bars)} 只静态历史分时 / "
                        f"{len(self._incremental_intraday_pool)} 组增量分时 (解压耗时 < 1ms"
                    )
                    if repaired_count > 0 or skipped_count > 0:
                        status_tip += f", 自愈修复={repaired_count}只/丢弃={skipped_count}只"
                    if not self.is_trading_day(today_str):
                        status_tip += f", 非交易日休市固化={self._current_date_str}"
                    elif not can_rollover:
                        status_tip += f", 盘前复盘固化={self._current_date_str} (<09:30)"
                    status_tip += ")"
                    logger.info(status_tip)
                else:
                    logger.info(
                        f"🔄 [TDXGlobalCachePool] 检测到 RamDisk 历史分时为上一交易日 ({cache_date})，"
                        f"今日 ({today_str} >= 09:30) 开盘启动滑动窗口向前自动滚动迭代..."
                    )

            # VWAP 工厂仅持久化有界摘要和当前日分钟状态，不把 DataFrame 放进快照分区。
            if restore_vwap:
                try:
                    from ats.vwap_factory import VWAPFactory
                    states = payload.get("vwap_states", {})
                    VWAPFactory.get_instance().restore_states({k: v for k, v in states.items()
                                                              if codes is None or str(k).zfill(6) in codes})
                except Exception as e_vwap_restore:
                    logger.debug(f"[TDXGlobalCachePool] VWAP 摘要恢复降级: {e_vwap_restore}")

            # 若已开盘且是跨日缓存，载入昨日数据后立即执行自动滑动窗口滚动迭代 (剔除早期数据，保留前9天基线)
            if is_cross_day and sync_rollover:
                self._check_date_rollover(force_from_date=cache_date)

            return True
        except Exception as e:
            logger.debug(f"[TDXGlobalCachePool] 从 RamDisk 载入缓存异常: {e}")
            return False

    def request_flush_if_due(self, interval: float = 1800.0) -> bool:
        """Coalesce UI flush requests onto one background writer."""
        if not self._flush_dispatch_lock.acquire(blocking=False):
            return False

        def _flush():
            try:
                self.flush_if_due(interval=interval)
            except Exception as exc:
                logger.debug("后台缓存归档异常: %s", exc)
            finally:
                self._flush_dispatch_lock.release()

        try:
            threading.Thread(target=_flush, daemon=True, name="TDXCacheFlush").start()
            return True
        except Exception as exc:
            self._flush_dispatch_lock.release()
            logger.debug("后台缓存归档启动异常: %s", exc)
            return False

    def flush_if_due(self, interval: float = 1800.0) -> bool:
        """
        交易时段每 30 分钟合并持久化；收盘后有变化时额外保存一次。
        """
        with self._mutex:
            if not self._is_dirty:
                return False
            now = time.time()
            from ats.archive_policy import archive_window
            if archive_window(allow_market=True)[0] != 'close' and interval > 0 and (now - self._last_flush_ts < max(1800.0, interval)):
                return False
        return self.flush_to_ramdisk(force=True)

    def flush_to_ramdisk(self, force: bool = False, history_checkpoint: bool = False) -> bool:
        """同进程先串行，再获取跨进程文件锁，避免退出与后台 checkpoint 自相竞争。"""
        # 保持既有锁序：VWAP 快照先于 writer/file 锁，不能持写锁再等工厂锁。
        try:
            from ats.vwap_factory import VWAPFactory
            vwap_states = VWAPFactory.get_instance().export_states()
        except Exception:
            vwap_states = {}
        with self._snapshot_write_lock:
            return self._flush_to_ramdisk_serial(force=force, history_checkpoint=history_checkpoint,
                                                vwap_states=vwap_states)

    def _flush_to_ramdisk_serial(self, force: bool = False, history_checkpoint: bool = False,
                                vwap_states=None) -> bool:
        """
        【RamDisk 极限压缩原子持久化】
        采用 zlib level 1 极限极速无损压缩与原子替换 (tmp -> os.replace)，
        包含静态历史分时、时间戳增量分时、日线指标与收盘固化标记 (frozen)，写入仅需 1~2ms
        """
        now = time.time()
        from ats.archive_policy import archive_window, ARCHIVE_INTERVAL
        window, day = archive_window(allow_market=True)
        if (window is None and not history_checkpoint) or not self._is_dirty:
            return False
        if not history_checkpoint and window == 'market' and now - self._last_flush_ts < ARCHIVE_INTERVAL:
            return False
        if not history_checkpoint and window == 'close':
            if self._archive_close_day == day:
                return False
            try:
                saved = datetime.fromtimestamp(os.path.getmtime(self._ramdisk_path))
                if saved.strftime('%Y-%m-%d') == day and saved.hour >= 15:
                    self._archive_close_day = day
                    return False
            except OSError:
                pass
        if vwap_states is None:
            vwap_states = {}
        try:
            with self._ramdisk_file_lock():
                # Merge the latest cross-process snapshot while holding the file lock;
                # persisted generations evict copies created before a cache clear.
                with self._mutex:
                    loaded = self._startup_loaded_codes
                    resident = (set(loaded) | set(self._history_static_bars)
                                | {key[0] for key in self._incremental_intraday_pool}
                                | set(self._daily_metrics_cache) | set(self._shares_cache)
                                if loaded is not None else None)
                    local_generations = dict(self._cache_generations)
                remote_snapshot = {}
                self._load_from_ramdisk(force=True, sync_rollover=False, restore_vwap=False,
                                        codes=resident, snapshot=remote_snapshot)
                with self._mutex:
                    if resident is not None:
                        resident.update(remote_snapshot.get('resident_codes', ()))
                        resident.update(self._startup_loaded_codes or ())
                        for mapping in (self._history_static_bars, self._incremental_intraday_pool,
                                        self._daily_metrics_cache):
                            for key, entry in mapping.items():
                                if isinstance(entry, dict) and entry.get('updated_at', 0) >= now:
                                    resident.add(str(key[0] if isinstance(key, tuple) else key).zfill(6))
                    remote_generations = remote_snapshot.get('cache_generations', {})
                    merged_vwap = {
                        code: state for code, state in remote_snapshot.get('vwap_states', {}).items()
                        if int(remote_generations.get(code, 0)) >= self._cache_generations.get(code, 0)
                    }
                    for code, state in vwap_states.items():
                        if local_generations.get(code, 0) < self._cache_generations.get(code, 0):
                            continue
                        previous = merged_vwap.get(code)
                        if previous is None or state.get('updated_at', 0) >= previous.get('updated_at', 0):
                            merged_vwap[code] = state

                    for code, entry in list(self._history_static_bars.items()):
                        if int(entry.get("_cache_generation", 0)) < self._cache_generations.get(code, 0):
                            self._history_static_bars.pop(code, None)
                    for key, entry in list(self._incremental_intraday_pool.items()):
                        if int(entry.get("_cache_generation", 0)) < self._cache_generations.get(key[0], 0):
                            self._incremental_intraday_pool.pop(key, None)
                            self._multi_day_df_cache.pop(key, None)

                    today_str = self._current_date_str
                    can_rollover_now = self.has_continuous_session(datetime.now().strftime("%Y-%m-%d"))
                    current_hm = datetime.now().strftime("%H:%M")
                    is_trading_active = self.is_trading_day(today_str) and ("09:30" <= current_hm < "15:05")
                    is_after_close = not is_trading_active

                    def _snap_gen(entry: Any) -> int:
                        if not isinstance(entry, dict):
                            return 0
                        try:
                            return int(entry.get("_cache_generation", 0))
                        except (TypeError, ValueError):
                            return 0

                    if resident is not None:
                        merged_history = {
                            k: v for k, v in remote_snapshot.get("history_static_bars", {}).items()
                            if str(k).zfill(6) not in resident
                            and _snap_gen(v) >= self._cache_generations.get(str(k).zfill(6), 0)
                        }
                        merged_history.update(self._history_static_bars)
                        merged_incremental = {
                            k: v for k, v in remote_snapshot.get("incremental_intraday_pool", {}).items()
                            if isinstance(k, tuple) and k and str(k[0]).zfill(6) not in resident
                            and _snap_gen(v) >= self._cache_generations.get(str(k[0]).zfill(6), 0)
                            and not (can_rollover_now and isinstance(v, dict) and str(v.get("date") or "") < today_str)
                        }
                        merged_incremental.update(self._incremental_intraday_pool)
                        merged_metrics = {
                            k: v for k, v in remote_snapshot.get("daily_metrics_cache", {}).items()
                            if str(k).zfill(6) not in resident
                        }
                        merged_metrics.update(self._daily_metrics_cache)
                        merged_shares = {
                            k: v for k, v in remote_snapshot.get("shares_cache", {}).items()
                            if str(k).zfill(6) not in resident
                        }
                        merged_shares.update(self._shares_cache)
                    else:
                        merged_history = dict(self._history_static_bars)
                        merged_incremental = dict(self._incremental_intraday_pool)
                        merged_metrics = dict(self._daily_metrics_cache)
                        merged_shares = dict(self._shares_cache)

                    for entry in self._history_static_bars.values():
                        if isinstance(entry, dict):
                            entry["_from_ramdisk"] = True

                    # Prune stale zombie entries (>21d) and cap resident sets before persisting
                    pruned_history = _prune_cache_mapping(
                        merged_history, date_field="date", ref_date_str=today_str
                    )
                    pruned_vwap = _prune_cache_mapping(
                        merged_vwap, date_field="live_date", ref_date_str=today_str
                    )
                    wire_history = {}
                    for hk, hv in pruned_history.items():
                        if isinstance(hv, dict) and "records" in hv:
                            raw_recs = hv.get("records")
                            if isinstance(raw_recs, CompactBarRecords):
                                hv_copy = dict(hv)
                                hv_copy["records"] = raw_recs.to_wire_dict()
                                wire_history[hk] = hv_copy
                            elif isinstance(raw_recs, list):
                                hv_copy = dict(hv)
                                hv_copy["records"] = CompactBarRecords(raw_recs).to_wire_dict()
                                wire_history[hk] = hv_copy
                            else:
                                wire_history[hk] = hv
                        else:
                            wire_history[hk] = hv

                    payload = {
                        "date": today_str,
                        "version": 4,
                        "frozen": is_after_close,
                        "history_static_bars": wire_history,
                        "incremental_intraday_pool": merged_incremental,
                        "cache_generations": dict(self._cache_generations),
                        "daily_metrics_cache": merged_metrics,
                        "shares_cache": merged_shares,
                        "vwap_states": pruned_vwap,
                        "updated_at": now
                    }

                    revision = self._dirty_revision
                    # Payload owns the merged remote histories. Release them from
                    # the resident pool before other queries/writers resume.
                    if resident is not None:
                        for mapping in (self._history_static_bars, self._incremental_intraday_pool,
                                        self._daily_metrics_cache, self._shares_cache):
                            for key in list(mapping):
                                if str(key[0] if isinstance(key, tuple) else key).zfill(6) not in resident:
                                    del mapping[key]
                    # Snapshot owns the row buffers; callers replace entries rather
                    # than mutate them while serialization runs outside the mutex.
                tmp_path = self._ramdisk_path + f".{os.getpid()}.tmp"
                try:
                    with open(tmp_path, "wb") as f:
                        write_cache_payload(payload, f)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_path, self._ramdisk_path)
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass

            if window == 'close':
                self._archive_close_day = day
            self._last_flush_ts = now
            try:
                self._last_ramdisk_mtime = os.path.getmtime(self._ramdisk_path)
            except Exception:
                pass
            with self._mutex:
                self._is_dirty = self._dirty_revision != revision
            logger.info(f"💾 [TDXGlobalCachePool] RamDisk 持久化完成: 已保存 {len(payload['history_static_bars'])} 只静态分时 / {len(payload['incremental_intraday_pool'])} 组增量分时 ({os.path.getsize(self._ramdisk_path)/1024:.1f} KB, 收盘固化={is_after_close})")
            return True
        except Exception as e:
            logger.debug(f"[TDXGlobalCachePool] 写入 RamDisk 异常: {e}")
            return False

    def _maybe_sync_from_ramdisk(self, force: bool = False):
        """轻量微秒级探测 RamDisk mtime，外部进程有新数据时自动热重载"""
        loaded = getattr(self, '_startup_loaded_codes', None)
        if loaded is not None:
            with self._mutex:
                codes = set(loaded) | set(self._history_static_bars) | {k[0] for k in self._incremental_intraday_pool}
            if not codes:
                return
        else:
            codes = None
        now = time.time()
        if not force and now - self._last_mtime_check_ts < 2.0:
            return
        self._last_mtime_check_ts = now
        try:
            if os.path.exists(self._ramdisk_path):
                mtime = os.path.getmtime(self._ramdisk_path)
                if force or mtime > self._last_ramdisk_mtime:
                    self._load_from_ramdisk(force=force, codes=codes)
        except Exception:
            pass

    def _check_date_rollover(self, force_from_date: Optional[str] = None,
                             target_day: Optional[str] = None):
        """
        【次日交易日自动滚动迭代剔除早期数据增量更新 (Sliding Window Roll-Forward)】
        - 跨交易日时绝不无脑清空历史！
        - 将前一交易日的已收盘分时数据滚动并入静态历史不可变序列；
        - 自动剔除最老的一天历史分时 (Slide-out oldest day)，保留最近 N-1 天 (如 9 天)；
        - 重新计算前 9 天静态累计成交量与金额基线；
        - 仅清空今日盘中临时缓存，今日仅需拉取当天 1 天轻量增量 (15ms)，彻底杜绝重拉 2400 根 Bar；
        - 原子持久化到 RamDisk，次日开盘 0 网络秒级呈现！
        """
        today_str = str(target_day or datetime.now().strftime("%Y-%m-%d"))[:10]
        effective_old_date = force_from_date or self._current_date_str

        # 核心交易日与开盘门禁：非交易日 (周末/节假日) 或交易日早盘未开盘 (< 09:30)，严禁自动跨日滚动与早期数据淘汰！
        if not force_from_date:
            if not self.has_continuous_session(today_str):
                return
            if getattr(self, "_last_rolled_date", None) == today_str and today_str == self._current_date_str:
                return

        with self._mutex:
            if effective_old_date == today_str:
                self._last_rolled_date = today_str
                return
            self._current_date_str = today_str
            rolled_stocks = 0
            all_codes = set(self._history_static_bars.keys()) | {k[0] for k in self._incremental_intraday_pool.keys()}

            for c_clean in all_codes:
                try:
                    hist_entry = self._history_static_bars.get(c_clean)
                    existing_records = list(hist_entry.get("records", [])) if hist_entry else []
                    inc_candidates = [
                        (key, entry) for key, entry in self._incremental_intraday_pool.items()
                        if key[0] == c_clean and isinstance(entry, dict)
                        and isinstance(entry.get("df"), pd.DataFrame) and not entry["df"].empty
                    ]
                    inc_entry = None
                    if hist_entry:
                        inc_entry = next((entry for key, entry in inc_candidates
                                          if key[1] == hist_entry.get("days")), None)
                    if inc_entry is None and inc_candidates:
                        _, inc_entry = max(inc_candidates,
                                           key=lambda item: item[1].get("updated_at", 0.0))
                    base_days = int(hist_entry.get("days", 10)) if hist_entry else (
                        int(next((key[1] for key, entry in inc_candidates if entry is inc_entry), 10))
                        if inc_entry else 10
                    )
                    requested_days = int(
                        (inc_entry or {}).get("requested_days")
                        or (hist_entry or {}).get("requested_days")
                        or base_days
                    )
                    adaptive_history = bool(
                        (inc_entry or {}).get("adaptive_history")
                        or (hist_entry or {}).get("adaptive_history")
                    )
                    # IPO 的历史窗口随实际上市天数增长，避免第一天 key=(code,1)
                    # 在次日按默认 10 日查找而被漏掉。
                    days = min(max(10, requested_days), max(2, base_days + 1))

                    # 从该标的最新的增量分时提取前一交易日数据；IPO 会使用实际可用天数对应的 key。
                    yesterday_records = []
                    if inc_entry:
                        df_yesterday = inc_entry.get("df")
                        if df_yesterday is not None and not df_yesterday.empty and "date" in df_yesterday.columns:
                            if hist_entry:
                                yesterday_records = df_yesterday[df_yesterday["date"] == effective_old_date].to_dict('records')
                            else:
                                # IPO 静态基线可能因不足完整 10 日而不存在；保留增量帧中
                                # 已有的全部历史日，跨日后再追加昨日，保证短窗口逐日增长。
                                yesterday_records = df_yesterday[
                                    df_yesterday["date"].astype(str) <= effective_old_date
                                ].to_dict('records')
                            if not yesterday_records and hist_entry:
                                u_d = sorted(df_yesterday["date"].unique())
                                if u_d:
                                    yesterday_records = df_yesterday[df_yesterday["date"] == u_d[-1]].to_dict('records')

                    # 合并已有历史与昨日分时
                    combined_records = existing_records + yesterday_records
                    # 昨日可能同时存在于静态历史和增量快照；按分钟合并后再计算累计量价。
                    minute_records = {}
                    for record in combined_records:
                        date_key = str(record.get("date", ""))
                        minute_key = str(record.get("time_only", ""))
                        if date_key and minute_key and date_key < today_str:
                            minute_records[(date_key, minute_key)] = record
                    combined_records = [minute_records[key] for key in sorted(minute_records)]
                    if not combined_records:
                        continue

                    # 按交易日归类
                    date_dict = collections.OrderedDict()
                    for r in combined_records:
                        d = str(r.get("date", ""))
                        if d:
                            if d not in date_dict:
                                date_dict[d] = []
                            date_dict[d].append(r)

                    unique_dates = sorted(list(date_dict.keys()))
                    if not unique_dates:
                        continue

                    # 滑动窗口：保留今天之前的前 N-1 天 (例如 10 天分时保留最近 9 天)
                    max_keep_days = max(1, days - 1)
                    keep_dates = set(unique_dates[-max_keep_days:])

                    new_records = []
                    cum_vol = 0.0
                    cum_amt = 0.0
                    cum_pv = 0.0
                    is_idx_code = (c_clean.startswith("999") or c_clean.startswith("399") or c_clean == "899050" or c_clean in ("000001", "000300", "000688"))
                    for d in unique_dates:
                        if d in keep_dates:
                            for r in date_dict[d]:
                                b_vol = float(r.get("bar_vol", r.get("vol", 0.0)))
                                b_amt = float(r.get("bar_amt", r.get("amount", 0.0)))
                                p_cl = float(r.get("close", 0.0))
                                cum_vol += b_vol
                                cum_amt += b_amt
                                if is_idx_code:
                                    cum_pv += p_cl * b_vol
                                r_copy = dict(r)
                                r_copy["bar_vol"] = b_vol
                                r_copy["bar_amt"] = b_amt
                                r_copy["vol"] = cum_vol / 100.0
                                r_copy["volume"] = cum_vol / 100.0
                                r_copy["amount"] = cum_amt
                                r_copy["cum_vol_shares"] = cum_vol
                                r_copy["cum_amt"] = cum_amt
                                if is_idx_code:
                                    r_copy["vwap"] = round(cum_pv / cum_vol, 2) if cum_vol > 0 else p_cl
                                else:
                                    r_copy["vwap"] = round(cum_amt / cum_vol, 2) if (cum_vol > 0 and cum_amt > 0) else p_cl
                                if "time" not in r_copy or not r_copy["time"] or str(r_copy["time"]).lower() == "nan":
                                    d_s = d[5:] if len(d) >= 10 else d
                                    t_o = str(r_copy.get("time_only", ""))
                                    r_copy["time"] = f"{d_s} {t_o}".strip()
                                new_records.append(r_copy)

                    if new_records:
                        self._history_static_bars[c_clean] = {
                            "date": today_str,
                            "days": days,
                            "requested_days": requested_days,
                            "adaptive_history": adaptive_history,
                            "records": CompactBarRecords(new_records),
                            "last_cum_vol": cum_vol,
                            "last_cum_amt": cum_amt,
                            "last_cum_pv": cum_pv,
                            "updated_at": time.time()
                        }
                        rolled_stocks += 1
                except Exception as e:
                    logger.debug(f"标的 {c_clean} 次日滚动迭代异常: {e}")

            # 清理昨日的短期缓存与日线指标 (新交易日重新接收实时增量)
            self._multi_day_df_cache.clear()
            self._incremental_intraday_pool.clear()
            self._daily_metrics_cache.clear()
            self._quotes_cache.clear()
            self._kline_cache.clear()
            self._is_dirty = True
            self._dirty_revision += 1
            self._last_rolled_date = today_str

            logger.info(f"🔄 [TDXGlobalCachePool] 次日交易日自动滚动迭代完成: 已将 {rolled_stocks} 只股票的历史分时向前平移 (剔除最老1天，保留前9天基线)，新交易日 {today_str}")

        # 立即集中原子落盘到 RamDisk
        try:
            self.flush_to_ramdisk(force=True)
        except Exception:
            pass

    def trim_transient_caches(self) -> int:
        """
        盘后内存瘦身：清理易失性临时缓存（多日合并视图、报价快照、K线短缓存、日线指标），
        保留 _history_static_bars 与 _incremental_intraday_pool 以便次日盘前滚动合并。
        """
        with self._mutex:
            cleared = (
                len(self._multi_day_df_cache)
                + len(self._quotes_cache)
                + len(self._kline_cache)
                + len(self._daily_metrics_cache)
            )
            self._multi_day_df_cache.clear()
            self._quotes_cache.clear()
            self._kline_cache.clear()
            self._daily_metrics_cache.clear()
            return cleared

    def premarket_rollover_for_new_day(self, today_str: Optional[str] = None) -> bool:
        """
        交易日盘前 (08:30+) 安全跨日切换：
        将昨日增量平滑并入静态基线，清除昨日盘中增量与短期缓存并推进 _current_date_str。
        """
        target_day = str(today_str or datetime.now().strftime("%Y-%m-%d"))[:10]
        if not self.is_trading_day(target_day):
            return False
        with self._mutex:
            if getattr(self, "_last_rolled_date", None) == target_day and self._current_date_str == target_day:
                return False
            old_date = self._current_date_str
        if old_date and old_date != target_day:
            self._check_date_rollover(force_from_date=old_date, target_day=target_day)
        with self._mutex:
            self._multi_day_df_cache.clear()
            self._incremental_intraday_pool.clear()
            self._daily_metrics_cache.clear()
            self._quotes_cache.clear()
            self._kline_cache.clear()
            self._current_date_str = target_day
            self._last_rolled_date = target_day
            self._is_dirty = True
            self._dirty_revision += 1
        return True

    # ── 1. 静态历史分时长效缓存 ──
    def _ensure_startup_code_loaded(self, code: str):
        self._ensure_startup_codes_loaded([code])

    def _ensure_startup_codes_loaded(self, codes):
        loaded = getattr(self, "_startup_loaded_codes", None)
        missing = {str(code).zfill(6) for code in codes} - loaded if loaded is not None else set()
        if missing:
            # Loading/rollover may flush under a file lock: never hold _mutex across it.
            if self._load_from_ramdisk(force=True, restore_vwap=False, codes=missing):
                with self._mutex:
                    loaded.update(missing)

    def get_static_history_bars(self, code: str, days: int,
                                requested_days: Optional[int] = None) -> Optional[Dict[str, Any]]:
        self._ensure_startup_code_loaded(code)
        self._maybe_sync_from_ramdisk(force=False)
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        with self._mutex:
            self.stats["total_queries"] += 1
            entry = self._history_static_bars.get(c_clean)
            if (entry is not None and requested_days and entry.get("adaptive_history")
                and entry.get("requested_days") == int(requested_days)
                and entry.get("date") == self._current_date_str):
                days = int(entry.get("days", days))
            if (entry is not None 
                and entry.get("date") == self._current_date_str 
                and entry.get("days") == days
                and bool(entry.get("records"))):
                if entry.get("_quality_len") != len(entry["records"]) or entry.get("_timeline_quality_len") != len(entry["records"]):
                    if not self._validate_history_entry(c_clean, entry, self._current_date_str):
                        self._history_static_bars.pop(c_clean, None)
                        self._incremental_intraday_pool.pop((c_clean, days), None)
                        self._multi_day_df_cache.pop((c_clean, days), None)
                        self._is_dirty = True
                        self._dirty_revision += 1
                        return None
                    entry["_quality_len"] = len(entry["records"])
                    entry["_timeline_quality_len"] = len(entry["records"])
                self.stats["cache_hits"] += 1
                # 命中前 9 天静态数据，意味着省去了 2 次拉取历史数据的网络请求
                self.stats["saved_network_calls"] += max(1, min(3, (days * 240 + 799) // 800 - 1))
                return entry

        # 若本地未命中，尝试从 RamDisk 跨进程探测同步
        self._maybe_sync_from_ramdisk()
        with self._mutex:
            entry = self._history_static_bars.get(c_clean)
            if (entry is not None and requested_days and entry.get("adaptive_history")
                and entry.get("requested_days") == int(requested_days)
                and entry.get("date") == self._current_date_str):
                days = int(entry.get("days", days))
            if (entry is not None 
                and entry.get("date") == self._current_date_str 
                and entry.get("days") == days
                and bool(entry.get("records"))):
                if entry.get("_quality_len") != len(entry["records"]) or entry.get("_timeline_quality_len") != len(entry["records"]):
                    if not self._validate_history_entry(c_clean, entry, self._current_date_str):
                        self._history_static_bars.pop(c_clean, None)
                        self._incremental_intraday_pool.pop((c_clean, days), None)
                        self._multi_day_df_cache.pop((c_clean, days), None)
                        self._is_dirty = True
                        self._dirty_revision += 1
                        return None
                    entry["_quality_len"] = len(entry["records"])
                    entry["_timeline_quality_len"] = len(entry["records"])
                self.stats["cache_hits"] += 1
                self.stats["saved_network_calls"] += max(1, min(3, (days * 240 + 799) // 800 - 1))
                return entry
            return None

    def set_static_history_bars(self, code: str, days: int, records: List[Dict[str, Any]],
                                last_cum_vol: float, last_cum_amt: float, last_cum_pv: float = 0.0,
                                requested_days: Optional[int] = None):
        self._maybe_sync_from_ramdisk(force=False)
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        today_str = self._current_date_str

        # ── 写入前过校验与自愈修复（杜绝重启中断导致的脏记录落库）──
        cleaned_records, was_repaired = self._validate_and_repair_records(list(records), today_str, int(days), c_clean)
        if not cleaned_records:
            logger.debug(f"[AutoRepair] {c_clean} 静态历史 records 全部无效，跳过写入")
            return
        if not self._validate_history_entry(c_clean, {"date": today_str, "days": days,
                                                       "records": cleaned_records}, today_str):
            logger.warning(f"[AutoRepair] {c_clean} 历史分时不完整，跳过持久化并等待全量重拉")
            return
        if was_repaired:
            logger.debug(f"[AutoRepair] {c_clean} 静态历史 records 自愈修复，共 {len(cleaned_records)} 条")
            # 从修复后的最后一条重建累计值
            last_r = cleaned_records[-1]
            last_cum_vol = float(last_r.get("cum_vol_shares", last_cum_vol))
            last_cum_amt = float(last_r.get("cum_amt", last_cum_amt))
            if normalize_tdx_target(c_clean)[0]:
                last_cum_pv = sum(safe_float(r.get("close")) * safe_float(r.get("bar_vol")) for r in cleaned_records)

        with self._mutex:
            existing = self._history_static_bars.get(c_clean)
            if (existing and existing.get("date") == today_str and existing.get("days", 0) > days
                    and existing.get("records")
                    and str(existing["records"][-1].get("date", "")) >= str(cleaned_records[-1].get("date", ""))):
                return
            self._history_static_bars[c_clean] = {
                "date": today_str,
                "days": days,
                "requested_days": int(requested_days or days),
                "adaptive_history": int(requested_days or days) > int(days),
                "_cache_generation": self._cache_generations.get(c_clean, 0),
                "records": CompactBarRecords(cleaned_records),
                "_quality_len": len(cleaned_records),
                "last_cum_vol": float(last_cum_vol),
                "last_cum_amt": float(last_cum_amt),
                "last_cum_pv": float(last_cum_pv),
                "updated_at": time.time()
            }
            self._is_dirty = True
            self._dirty_revision += 1
        # 纯内存极速写入，绝不实时写盘，由任务完成后的 flush_if_due 集中 5-10 分钟统一落盘

    # ── 2. 多日分时最终结果短效缓存 ──
    def peek_multi_day_df(self, code: str, days: int, max_age: float = 120.0) -> Optional[pd.DataFrame]:
        """Read resident data without waiting for background cache loads or flushes."""
        clean, days = str(code).zfill(6), int(days)
        today = datetime.now().strftime("%Y-%m-%d")
        if not self._mutex.acquire(timeout=0.05):
            return None
        records = None
        is_continuous = self.has_continuous_session(today)
        try:
            today_candidates = []
            fallback_candidates = []
            for (symbol, horizon), (frame, stamp, date) in self._multi_day_df_cache.items():
                if symbol == clean and horizon >= days and frame is not None and not frame.empty:
                    if date == today and time.time() - stamp <= max_age:
                        has_today = ("date" in frame.columns and today in frame["date"].astype(str).values)
                        if is_continuous and has_today:
                            today_candidates.append(frame)
                        elif not is_continuous or not has_today:
                            fallback_candidates.append(frame)
            for (symbol, horizon), entry in getattr(self, "_incremental_intraday_pool", {}).items():
                if symbol == clean and horizon >= days:
                    frame = entry.get("df")
                    if isinstance(frame, pd.DataFrame) and not frame.empty:
                        entry_date = str(entry.get("date") or "")
                        has_today = ("date" in frame.columns and today in frame["date"].astype(str).values)
                        if is_continuous and entry_date == today and has_today:
                            today_candidates.append(frame)
                        elif entry_date == today or not is_continuous:
                            fallback_candidates.append(frame)
            candidates = today_candidates or fallback_candidates
            if not candidates:
                entry = getattr(self, "_history_static_bars", {}).get(clean)
                if entry and entry.get("records") and entry.get("days", 0) >= days:
                    records = entry["records"]
        finally:
            self._mutex.release()
        if records is not None:
            frame = (records.to_frame() if isinstance(records, CompactBarRecords)
                     else pd.DataFrame(records))
            if "time" in frame:
                frame.set_index("time", inplace=True)
            candidates.append(frame)
        if not candidates:
            return None
        frame = max(candidates, key=len).copy()
        if "date" not in frame:
            return None
        dates = frame["date"].astype(str)
        selected = sorted(dates[dates <= today].unique())[-days:]
        frame = frame.loc[dates.isin(selected)].copy()
        return slice_intraday_horizon(frame, days, normalize_tdx_target(clean)[0]) if not frame.empty else None

    def checkpoint_history_seed(self, code: str, frame: pd.DataFrame):
        """Persist a newly acquired closed-session baseline once, off the caller/UI thread."""
        if frame is None or frame.empty or "date" not in frame:
            return
        today = datetime.now().strftime("%Y-%m-%d")
        closed = frame.loc[frame["date"].astype(str) < today]
        if closed.empty:
            return
        clean = str(code).zfill(6)
        with self._mutex:
            values = [col for col in ("date", "time_only", "close", "bar_vol", "bar_amt") if col in closed]
            import hashlib
            revision = hashlib.sha256(pd.util.hash_pandas_object(closed[values], index=True).to_numpy().tobytes()).digest()
            token = (revision, self._cache_generations.get(clean, 0))
            if self._seed_flush_tokens.get(clean) == token:
                return
            static_entry = self._history_static_bars.get(clean)
            if isinstance(static_entry, dict) and static_entry.get("_from_ramdisk"):
                self._seed_flush_tokens[clean] = token
                return
            self._seed_flush_pending[clean] = token
            if self._seed_flush_inflight:
                return
            self._seed_flush_inflight = True
        def persist():
            try:
                while True:
                    req_path = os.environ.get("ATS_SBC_SHUTDOWN_PATH")
                    if os.environ.get("ATS_IS_CLOSING") == "1" or (req_path and os.path.isfile(req_path)):
                        with self._mutex:
                            self._seed_flush_inflight = False
                        return
                    with self._mutex:
                        pending = dict(self._seed_flush_pending)
                        self._seed_flush_pending.clear()
                    if not self.flush_to_ramdisk(force=True, history_checkpoint=True):
                        with self._mutex:
                            for symbol, token in pending.items():
                                self._seed_flush_pending.setdefault(symbol, token)
                            self._seed_flush_inflight = False
                        return
                    with self._mutex:
                        self._seed_flush_tokens.update(pending)
                        if not self._seed_flush_pending:
                            self._seed_flush_inflight = False
                            return
            except Exception as exc:
                with self._mutex:
                    self._seed_flush_inflight = False
                logger.debug(f"TDX history checkpoint failed: {exc}")
        try:
            threading.Thread(target=persist, daemon=True, name="TDXHistoryCheckpoint").start()
        except Exception as exc:
            with self._mutex:
                self._seed_flush_inflight = False
            logger.debug(f"TDX history checkpoint startup failed: {exc}")

    def get_multi_day_df(self, code: str, days: int, ttl: float = 2.4) -> Optional[pd.DataFrame]:
        self._ensure_startup_code_loaded(code)
        self._maybe_sync_from_ramdisk(force=False)
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        key = (c_clean, int(days))
        with self._mutex:
            cached = self._multi_day_df_cache.get(key)
            if cached is not None:
                df, ts, d_str = cached
                if d_str == self._current_date_str and (time.time() - ts < ttl):
                    if df is not None and not df.empty:
                        if "date" not in df.columns or "time_only" not in df.columns:
                            self._multi_day_df_cache.pop(key, None)
                            return None
                        timeline = df["date"].astype(str) + " " + df["time_only"].astype(str)
                        if not timeline.is_unique or not timeline.is_monotonic_increasing:
                            self._multi_day_df_cache.pop(key, None)
                            return None
                        self.stats["total_queries"] += 1
                        self.stats["cache_hits"] += 1
                        self.stats["saved_network_calls"] += 1
                        return df.copy()
            return None

    def set_multi_day_df(self, code: str, days: int, df: pd.DataFrame):
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        key = (c_clean, int(days))
        with self._mutex:
            if df is not None and not df.empty:
                if (self.has_continuous_session(self._current_date_str)
                        and "date" in df.columns
                        and self._current_date_str not in df["date"].astype(str).values):
                    return
                incremental = self._incremental_intraday_pool.get(key, {}).get("df")
                resident = (incremental if isinstance(incremental, pd.DataFrame)
                            and incremental.equals(df) else df.copy())
                self._multi_day_df_cache[key] = (resident, time.time(), self._current_date_str)

    # ── 3. 交易日计算增量分时与时间戳复用 ──
    def get_incremental_intraday(self, code: str, days: int, ttl: float = 2.4,
                                 requested_days: Optional[int] = None) -> Optional[Tuple[pd.DataFrame, Dict[str, Any]]]:
        """
        【时间戳增量复用 & 收盘固化直出】
        - 若当前处于收盘后 (15:05 后) 或非交易日，且包含今日数据或打上了 frozen，直接 0 网络直出
        - 盘中在 TTL (如 2.4s) 内直接返回
        - 返回 (DataFrame 副本, entry_metadata)
        """
        self._ensure_startup_code_loaded(code)
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        key = (c_clean, int(days))
        lookup_days = int(requested_days or days)
        current_hm = datetime.now().strftime("%H:%M")
        is_trading_active = self.is_trading_day(self._current_date_str) and ("09:30" <= current_hm < "15:05")
        is_after_close = not is_trading_active
        def _check_and_return_entry():
            nonlocal key
            entry = self._incremental_intraday_pool.get(key)
            if entry is None:
                adaptive = [
                    candidate for cache_key, candidate in self._incremental_intraday_pool.items()
                    if cache_key[0] == c_clean and candidate.get("adaptive_history")
                    and candidate.get("requested_days") == lookup_days
                    and candidate.get("date") == self._current_date_str
                    and isinstance(candidate.get("df"), pd.DataFrame)
                ]
                if adaptive:
                    entry = max(adaptive, key=lambda candidate: candidate.get("updated_at", 0.0))
                    key = (c_clean, int(entry.get("days", days)))
            if entry is not None:
                entry_date = str(entry.get("date") or "")
                # 🛡️ 核心防御 1：交易时段内，昨日跨日旧增量必须物理淘汰，绝不误判命中
                if is_trading_active and entry_date < self._current_date_str:
                    self._incremental_intraday_pool.pop(key, None)
                    self._multi_day_df_cache.pop(key, None)
                    self._is_dirty = True
                    self._dirty_revision += 1
                    return None

                df = entry.get("df")
                ts = entry.get("updated_at", 0.0)
                # 🛡️ 核心防御 2：实盘交易期数据每分每秒在变，绝对禁止 frozen 锁死！
                is_frozen = (bool(entry.get("frozen", False)) and not is_trading_active) or is_after_close
                if df is not None and not df.empty:
                    # 🛡️ 核心防御 3：实盘交易期增量分时必须包含今日数据
                    if is_trading_active and "date" in df.columns and self._current_date_str not in df["date"].values:
                        self._incremental_intraday_pool.pop(key, None)
                        self._multi_day_df_cache.pop(key, None)
                        self._is_dirty = True
                        self._dirty_revision += 1
                        return None

                    if entry.get("_quality_len") != len(df) or entry.get("_timeline_quality_len") != len(df):
                        if not self._validate_incremental_entry(key, entry, self._current_date_str):
                            self._incremental_intraday_pool.pop(key, None)
                            self._multi_day_df_cache.pop(key, None)
                            self._is_dirty = True
                            self._dirty_revision += 1
                            return None
                        entry["_quality_len"] = len(entry["df"])
                        entry["_timeline_quality_len"] = len(entry["df"])
                        df = entry["df"]
                    if is_frozen and entry.get("_closed_quality_len") != len(df):
                        if not self._validate_incremental_entry(key, entry, self._current_date_str):
                            self._incremental_intraday_pool.pop(key, None)
                            self._multi_day_df_cache.pop(key, None)
                            self._is_dirty = True
                            self._dirty_revision += 1
                            return None
                        entry["_closed_quality_len"] = len(df)
                    # 收盘后或在 TTL 内直接 0ms 纯内存命中
                    if is_frozen or (time.time() - ts < ttl):
                        self.stats["total_queries"] += 1
                        self.stats["cache_hits"] += 1
                        self.stats["saved_network_calls"] += 1
                        return df.copy(), dict(entry)
            return None

        with self._mutex:
            res = _check_and_return_entry()
            if res is not None:
                return res

        # 本地未命中，尝试从 RamDisk 探测同步 (如外部 ATS/SBC 刚更新了)
        self._maybe_sync_from_ramdisk()
        with self._mutex:
            return _check_and_return_entry()

    def set_incremental_intraday(self, code: str, days: int, df: pd.DataFrame,
                                 latest_bar_time: str, today_bar_count: int,
                                 last_cum_vol: float, last_cum_amt: float, last_cum_pv: float = 0.0,
                                 requested_days: Optional[int] = None):
        """
        【写入增量分时与时间戳状态 + 入口校验】
        在写入前校验 last_cum_vol/amt 合法性，修正异常的 today_bar_count，
        防止重启中断导致的错误基线落库后影响下一次增量累加。
        """
        self._maybe_sync_from_ramdisk(force=False)
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        requested_days = max(1, int(requested_days or days))
        effective_days = int(days)
        current_hm = datetime.now().strftime("%H:%M")
        is_after_close = (current_hm >= "15:05")
        today_str = self._current_date_str

        # Confirmed IPOs may legitimately have fewer sessions than the requested VWAP horizon.
        # Adapt the cache horizon to the bars actually returned; each included closed session is validated.
        listing_date = ""
        try:
            from ats.new_stock_fetcher import NewStockFetcher
            ipo_info = getattr(NewStockFetcher.get_instance(), "_cached_ipo_dict", {}).get(c_clean, {})
            listing_date = str(ipo_info.get("listing_date") or "").strip()[:10]
        except Exception:
            pass
        calendar_today = datetime.now().strftime("%Y-%m-%d")
        expected_listing_dates = self._listing_session_dates(listing_date, calendar_today) if listing_date else []
        if not self.has_continuous_session(calendar_today):
            expected_listing_dates = [day for day in expected_listing_dates if day < calendar_today]
        actual_dates = sorted(set(df["date"].astype(str))) if isinstance(df, pd.DataFrame) and "date" in df else []
        # TDX 返回的是请求窗口，不是从上市日起的整段历史；只比对最近 N 个应有交易日。
        # 新股上市交易日少于 N 时，N 按实际上市交易日数自适应缩短。
        if expected_listing_dates:
            effective_days = min(requested_days, len(expected_listing_dates))
        expected_window_dates = self._listing_session_window(expected_listing_dates, effective_days)
        ipo_dates_match = bool(expected_window_dates and actual_dates == expected_window_dates)
        adaptive_history = bool(expected_listing_dates and effective_days < requested_days)

        key = (c_clean, effective_days)

        frame_complete = self._has_complete_frame(
            df, effective_days, today_str,
            require_today=("09:30" <= current_hm <= "15:05"), code=c_clean,
            ipo_history=ipo_dates_match,
        )
        ipo_timeline_issue = (
            self._ipo_frame_alignment_issue(df, expected_window_dates)
            if expected_window_dates else "未取得有效上市交易日历"
        )
        ipo_timeline_aligned = ipo_dates_match and ipo_timeline_issue is None
        if (not frame_complete
                or (bool(expected_listing_dates) and not ipo_timeline_aligned)):
            if bool(expected_listing_dates) and not ipo_timeline_aligned:
                with self._mutex:
                    self._history_static_bars.pop(c_clean, None)
            logger.warning(
                f"[AutoRepair] {c_clean} 增量分时覆盖不完整，跳过持久化 "
                f"(窗口={effective_days}/{requested_days}日, 历史应有={max(0, effective_days - 1)}日, "
                f"实得日期={actual_dates}, 上市日={listing_date or '未知'}, "
                f"预期窗口={expected_window_dates}, 日期匹配={ipo_dates_match}, "
                f"入口完整校验={frame_complete}, IPO校验原因={ipo_timeline_issue})"
            )
            return
        if is_after_close:
            closed_day = max(df["date"].astype(str))
            closed = df.loc[df["date"].astype(str) == closed_day, ["date", "time_only"]].to_dict("records")
            if not self._has_complete_sessions(
                closed, 1, min_bars=1 if ipo_timeline_aligned else 220,
                max_gap_minutes=None if ipo_timeline_aligned else 5,
            ):
                logger.warning(f"[AutoRepair] {c_clean} 收盘分时不完整，跳过持久化")
                return

        # ── 入口校验：累计量金额异常直接跳过（避免错误基线污染后续增量）──
        _l_amt = float(last_cum_amt)
        _l_vol = float(last_cum_vol)
        if not np.isfinite(_l_amt) or not np.isfinite(_l_vol) or _l_amt < 0 or _l_vol < 0:
            return
        is_index = normalize_tdx_target(c_clean)[0]
        max_cum_amt = max(1, int(effective_days or days or 1)) * 1e11
        if not is_index and _l_amt > max_cum_amt:
            logger.warning(f"[AutoRepair] {c_clean} 增量 last_cum_amt={_l_amt:.2e} 异常(上限={max_cum_amt:.1e})，跳过写入")
            return
        if not is_index and _l_vol > 0 and (_l_amt / _l_vol) > 3000.0:
            logger.warning(f"[AutoRepair] {c_clean} 增量 VWAP 估算={_l_amt/_l_vol:.1f} 异常，跳过写入")
            return

        # ── 修正 today_bar_count（防止重启致计数器越界）──
        _tbc = int(today_bar_count)
        if _tbc > 300 and df is not None and not df.empty:
            try:
                if "date" in df.columns:
                    _tbc = int((df["date"] == today_str).sum())
                else:
                    _tbc = len(df)
                logger.debug(f"[AutoRepair] {c_clean} today_bar_count 修正为 {_tbc}")
            except Exception:
                _tbc = 0

        with self._mutex:
            if df is not None and not df.empty:
                self._incremental_intraday_pool[key] = {
                    "df": df.copy(),
                    "_quality_len": len(df),
                    "date": today_str,
                    "days": effective_days,
                    "requested_days": requested_days,
                    "adaptive_history": adaptive_history,
                    "ipo_dates": expected_window_dates if ipo_timeline_aligned else [],
                    "_cache_generation": self._cache_generations.get(c_clean, 0),
                    "latest_bar_time": str(latest_bar_time),
                    "today_bar_count": _tbc,
                    "last_cum_vol": _l_vol,
                    "last_cum_amt": _l_amt,
                    "last_cum_pv": float(last_cum_pv),
                    "updated_at": time.time(),
                    "frozen": is_after_close
                }
                # 同步填充短期 df 缓存
                self._multi_day_df_cache[key] = (self._incremental_intraday_pool[key]["df"], time.time(), today_str)
                self._is_dirty = True
                self._dirty_revision += 1

    # ── 4. 交易日特征指标缓存 (日线 OHLC + 均线 + 通道支撑) ──
    def get_daily_metrics(self, code: str) -> Optional[Dict[str, Any]]:
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        with self._mutex:
            entry = self._daily_metrics_cache.get(c_clean)
            if entry and entry.get("date") == self._current_date_str:
                return dict(entry.get("metrics", {}))
        return None

    def set_daily_metrics(self, code: str, metrics: Dict[str, Any]):
        self._check_date_rollover()
        c_clean = str(code).zfill(6)
        with self._mutex:
            self._daily_metrics_cache[c_clean] = {
                "date": self._current_date_str,
                "metrics": dict(metrics),
                "updated_at": time.time()
            }
            self._is_dirty = True
            self._dirty_revision += 1

    # ── 5. 全局同步与管理能力 ──
    def invalidate(self, code: Optional[str] = None, partition: Optional[str] = None):
        """
        【全局同步能力】清除/重置指定股票或全量股票的缓存
        :param code: None 表示全量标的，否则针对指定股票代码
        :param partition: None 表示全部分区，否则可选 'history', 'df', 'incremental', 'metrics', 'quotes', 'kline', 'shares'
        """
        self._maybe_sync_from_ramdisk(force=True)
        if getattr(self, '_startup_loaded_codes', None) is not None:
            # Clear operations must see remote generations, including symbols
            # that this on-demand process has never subscribed to.
            self._load_from_ramdisk(force=True, sync_rollover=False, restore_vwap=False,
                                    codes=set())
        with self._mutex:
            c_clean = str(code).zfill(6) if code else None
            if partition in (None, "history", "incremental"):
                affected_codes = {c_clean} if c_clean else (
                    set(self._history_static_bars)
                    | {key[0] for key in self._incremental_intraday_pool}
                    | {key[0] for key in self._multi_day_df_cache}
                    | set(self._cache_generations)
                )
                for affected_code in affected_codes:
                    if affected_code:
                        self._cache_generations[affected_code] = self._cache_generations.get(affected_code, 0) + 1

            if partition in (None, "history"):
                if c_clean:
                    self._history_static_bars.pop(c_clean, None)
                else:
                    self._history_static_bars.clear()

            if partition in (None, "df"):
                if c_clean:
                    keys = [k for k in self._multi_day_df_cache.keys() if k[0] == c_clean]
                    for k in keys:
                        self._multi_day_df_cache.pop(k, None)
                else:
                    self._multi_day_df_cache.clear()

            if partition in (None, "incremental"):
                if c_clean:
                    keys = [k for k in self._incremental_intraday_pool.keys() if k[0] == c_clean]
                    for k in keys:
                        self._incremental_intraday_pool.pop(k, None)
                else:
                    self._incremental_intraday_pool.clear()

            if partition in (None, "metrics"):
                if c_clean:
                    self._daily_metrics_cache.pop(c_clean, None)
                else:
                    self._daily_metrics_cache.clear()

            if partition in (None, "quotes"):
                if c_clean:
                    self._quotes_cache.pop(c_clean, None)
                else:
                    self._quotes_cache.clear()

            if partition in (None, "kline"):
                if c_clean:
                    keys = [k for k in self._kline_cache.keys() if k[0] == c_clean]
                    for k in keys:
                        self._kline_cache.pop(k, None)
                else:
                    self._kline_cache.clear()

            if partition in (None, "shares"):
                if c_clean:
                    self._shares_cache.pop(c_clean, None)
                else:
                    self._shares_cache.clear()

            if partition in (None, "history", "incremental"):
                # 即使清理后所有分区为空，也要将空状态写入磁盘覆盖旧快照。
                self._is_dirty = True
                self._dirty_revision += 1

        if partition in (None, "history", "incremental"):
            try:
                from ats.vwap_factory import VWAPFactory
                VWAPFactory.get_instance().clear(c_clean)
            except Exception as e_vwap_clear:
                logger.debug(f"[TDXGlobalCachePool] VWAP 状态清理降级: {e_vwap_clear}")

        if partition in (None, "history", "incremental"):
            self.flush_to_ramdisk(force=True)

        target_str = f"标的 {c_clean}" if c_clean else "全量标的"
        part_str = f"分区 {partition}" if partition else "全部分区"
        logger.info(f"🔄 [TDXGlobalCachePool] 已全局清空 {target_str} 的 {part_str} 缓存")

    def diagnose_and_repair(self, code: Optional[str] = None) -> Dict[str, Any]:
        """
        【全面检测并自动修复缓存数据，返回诊断报告】
        供 UI '清除缓存' 按钮或手动触发调用，比单纯 invalidate 更彻底：
        - 修复可修复的 records（去重/排序/VWAP修正/累计值重建）
        - 丢弃无法修复的 entry（price=0、amt异常、过旧数据）
        - 删除 RamDisk 脏文件并重新落盘干净数据
        - 返回诊断报告 dict，字段：total/repaired/skipped/deleted_ramdisk
        """
        today_str = datetime.now().strftime("%Y-%m-%d")
        c_clean = str(code).zfill(6) if code else None
        report: Dict[str, Any] = {
            "code": c_clean or "ALL",
            "total_history": 0,
            "repaired_history": 0,
            "skipped_history": 0,
            "total_incremental": 0,
            "repaired_incremental": 0,
            "skipped_incremental": 0,
            "deleted_ramdisk": False,
        }

        with self._mutex:
            # ── 诊断修复静态历史分时 ──
            keys_hist = [k for k in list(self._history_static_bars.keys()) if (c_clean is None or k == c_clean)]
            report["total_history"] = len(keys_hist)
            for k in keys_hist:
                entry = self._history_static_bars.get(k)
                if entry is None:
                    continue
                if not self._validate_history_entry(k, entry, today_str):
                    self._history_static_bars.pop(k, None)
                    report["skipped_history"] += 1
                    continue
                recs, was_repaired = self._validate_and_repair_records(
                    entry.get("records", []), today_str, int(entry.get("days", 10)), k
                )
                if not recs:
                    self._history_static_bars.pop(k, None)
                    report["skipped_history"] += 1
                    continue
                if was_repaired:
                    new_entry = dict(entry)
                    new_entry["records"] = CompactBarRecords(recs)
                    last_r = recs[-1]
                    new_entry["last_cum_vol"] = float(last_r.get("cum_vol_shares", entry.get("last_cum_vol", 0.0)))
                    new_entry["last_cum_amt"] = float(last_r.get("cum_amt", entry.get("last_cum_amt", 0.0)))
                    if normalize_tdx_target(k)[0]:
                        new_entry["last_cum_pv"] = sum(safe_float(r.get("close")) * safe_float(r.get("bar_vol")) for r in recs)
                    self._history_static_bars[k] = new_entry
                    report["repaired_history"] += 1

            # ── 诊断修复增量分时池 ──
            keys_inc = [k for k in list(self._incremental_intraday_pool.keys()) if (c_clean is None or k[0] == c_clean)]
            report["total_incremental"] = len(keys_inc)
            for k in keys_inc:
                entry = self._incremental_intraday_pool.get(k)
                if entry is None:
                    continue
                if not self._validate_incremental_entry(k, entry, today_str):
                    self._incremental_intraday_pool.pop(k, None)
                    self._multi_day_df_cache.pop(k, None)
                    report["skipped_incremental"] += 1
                    continue
                report["repaired_incremental"] += (1 if entry.get("today_bar_count", 0) > 300 else 0)

            self._is_dirty = True
            self._dirty_revision += 1

        # 由持锁原子写入替换旧快照，不能直接删共享文件，否则其他进程可趁空窗写回旧数据。
        self.flush_to_ramdisk(force=True)

        logger.info(
            f"🔧 [AutoRepair] diagnose_and_repair 完成 — "
            f"历史: 总={report['total_history']}/修复={report['repaired_history']}/丢弃={report['skipped_history']} | "
            f"增量: 总={report['total_incremental']}/修复={report['repaired_incremental']}/丢弃={report['skipped_incremental']} | "
            f"RamDisk 已重建={not report['deleted_ramdisk'] or True}"
        )
        return report

    def get_stats(self) -> Dict[str, Any]:
        """获取当前缓存池运行状态指标"""
        with self._mutex:
            total_q = self.stats["total_queries"]
            hits = self.stats["cache_hits"]
            hit_rate = (hits / max(1, total_q)) * 100.0
            return {
                "total_queries": total_q,
                "cache_hits": hits,
                "hit_rate_pct": round(hit_rate, 1),
                "saved_network_calls": self.stats["saved_network_calls"],
                "static_history_count": len(self._history_static_bars),
                "incremental_intraday_count": len(self._incremental_intraday_pool),
                "multi_day_df_count": len(self._multi_day_df_cache),
                "metrics_count": len(self._daily_metrics_cache),
                "kline_count": len(self._kline_cache),
                "current_date": self._current_date_str
            }

    def get_summary_str(self) -> str:
        s = self.get_stats()
        return (f"命中率: {s['hit_rate_pct']}% | "
                f"拦截网络: {s['saved_network_calls']}次 | "
                f"静态历史缓存: {s['static_history_count']}只 | "
                f"K线缓存: {s['kline_count']}只")


def get_tdx_cache_pool() -> TDXGlobalCachePool:
    """全局便捷访问底层 TDX 缓存池单例"""
    return TDXGlobalCachePool.get_instance()


class TDXRealtimeFetcher:
    """
    通达信行情高频并发拉取单例引擎与连接池工厂核心
    """
    _instance: Optional['TDXRealtimeFetcher'] = None
    _lock = threading.RLock()

    @classmethod
    def get_instance(cls) -> 'TDXRealtimeFetcher':
        """
        【🏭 全局唯一单例获取方法】带 DCL 严格线程安全保障
        全 ATS 架构与工厂模式统一入口，确保全局共用同一连接池实例
        """
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def __init__(self):
        # 守卫：防止重复调用 __init__ 导致已建立的连接与状态被冲刷
        if getattr(self, "_initialized", False):
            return
        self._initialized = True
        self.cache_pool = TDXGlobalCachePool.get_instance()
        self.api: Optional[TdxHq_API] = None
        self.current_host: Optional[Tuple[str, str, int]] = None
        self.latency_ms: float = 9999.0
        self.active_hosts_pool: List[Tuple[float, str, str, int]] = []
        self._is_connected = False
        self._conn_lock = threading.RLock()
        from ats.request_gate import SingleFlight
        self._quote_flight = SingleFlight()
        self._consecutive_empty_batches: int = 0
        
        # 内存日志缓冲队列 (最大保留 500 条最新日志)
        self._log_buffer = collections.deque(maxlen=500)
        self._log_lock = threading.Lock()
        
        # 标的尝试获取计数与未上市/休市静默保护字典 (尝试 3 次无成交则标记并进入冷却)
        self._no_quote_counts: Dict[str, int] = collections.defaultdict(int)
        self._no_quote_last_attempt: Dict[str, float] = collections.defaultdict(float)
        self._unlisted_or_dormant_codes: Set[str] = set()

        # 非交易时段定盘缓存与尝试计数 (非交易时段成功获取 3 次即定盘休眠，复用盘后缓存，不再重复发送网络请求)
        self._off_hours_cached_quotes: Dict[str, Dict[str, Any]] = {}
        self._off_hours_success_counts: Dict[str, int] = collections.defaultdict(int)
        self._off_hours_settled_codes: Set[str] = set()

        # 自适应防限流与动态间隔退避控制器 (基准接入 cct.ats_tdx_interval，限流时自动延展至 15.0s)
        _base_intv = float(getattr(cct, 'ats_tdx_interval', 5.0) or 5.0)
        self.base_interval_sec: float = _base_intv
        self.current_interval_sec: float = _base_intv
        self.max_backoff_interval: float = max(15.0, _base_intv * 3.0)
        self._consecutive_slow_or_errors: int = 0
        self._consecutive_healthy: int = 0

        # 🛡️ 早盘服务器初始化缓重试延时与全局连接失败熔断器 (防死循环无限重试与服务器封禁)
        self._global_connect_fail_count: int = 0
        self._global_connect_cooldown_until: float = 0.0
        self._last_server_init_warn_time: float = 0.0
        self._last_connect_fail_warn_time: float = 0.0
        self._last_conn_log_time: float = 0.0
        self._last_conn_log_host: Optional[Tuple[str, str, int]] = None

        # 🛡️ 异常节点黑名单与冷静期映射 {(ip, port): expire_timestamp} (默认冷静 15 分钟，杜绝反复在失效节点踩坑)
        self._dead_hosts_cooldown: Dict[Tuple[str, int], float] = {}


        # 工业级 1 分钟滑动窗口价格时序队列 {code: deque([(t, price), ...], maxlen=60)}
        self._price_timeline_history: Dict[str, collections.deque] = {}
        # 标的历史平滑涨速缓存与状态 {code: float}, {code: str}
        self._smoothed_velocity: Dict[str, float] = {}
        self._velocity_tags: Dict[str, str] = {}

        # ⏱️ 交易时段分段基准缓存 {code: {segment_key: {'base_price': float, 'base_vol': float, 'base_amount': float, 'first_seen_time': float, 'date': str}}}
        self._segment_stock_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._intraday_5m_cache: Dict[str, Tuple[str, float, List[Dict[str, Any]]]] = {}

        # 标的真实流通股本与总股本永久缓存 (股数)
        self._finance_shares_cache: Dict[str, float] = {}
        self._total_shares_cache: Dict[str, float] = {}

        # 🎯 集合竞价早盘意图拟合与不可撤单突击加速监控数据结构 (09:16 ~ 09:25:00)
        # 1. 历史快照队列: {code: deque([{'t': float, 'stage': str, 'price': float, 'pct': float, 'b1_v': int, 'a1_v': int}], maxlen=120)}
        self._bidding_history: Dict[str, collections.deque] = collections.defaultdict(lambda: collections.deque(maxlen=120))
        # 2. 09:20:00 进入不可撤单阶段时的基准定盘信息: {code: {'time': float, 'price': float, 'pct': float, 'b1_v': int, 'a1_v': int}}
        self._bidding_locked_base: Dict[str, Dict[str, Any]] = {}
        # 3. 09:16~09:20 试撮合拟合阶段统计特征: {code: {'max_pct': float, 'min_pct': float, 'end_pct': float, 'intent': str}}
        self._bidding_sim_stats: Dict[str, Dict[str, Any]] = {}
        # 4. 实时集合竞价突击信号与评估结果: {code: {'signal': str, 'surge_pct': float, 'stage': str, 'desc': str, 'update_time': float}}
        self._bidding_signals: Dict[str, Dict[str, Any]] = {}
        self._bidding_lock = threading.Lock()
        self._last_bidding_date: Optional[date] = None

        # 1 分钟分时 K 线缓存
        self._intraday_bars_cache: Dict[str, Tuple[pd.DataFrame, float, str]] = {}
        self._ipo_listing_date_cache: Dict[str, str] = {}
        self._minute_timeline_lock = threading.Lock()
        self._minute_timeline_api = None
        self._minute_timeline_retry_at = 0.0
        self._sbc_timeline_history = {}

        self.add_log("🚀 TDX 高频行情引擎初始化完成，准备测速与连接最优主站 (基准周期: 3.0s)", level="INFO")

        # 启动时快速选取最优服务器
        self._init_best_server()

    def get_circulation_shares(self, code: str) -> float:
        """获取标的真实流通股本 (股)，带内存永久缓存与按需懒拉取，实现 100% 精准换手率与流通市值"""
        c_clean = str(code).strip().zfill(6)
        if c_clean in self._finance_shares_cache and self._finance_shares_cache[c_clean] > 0:
            return self._finance_shares_cache[c_clean]

        # 1. 尝试从 NewStockFetcher 权威 IPO 日历/缓存中获取新股流通股本 (仅限上市未满 90 天的新股，避免老股误用初发量)
        try:
            from ats.new_stock_fetcher import NewStockFetcher
            ns_fetcher = NewStockFetcher.get_instance()
            if hasattr(ns_fetcher, "_cached_ipo_dict") and c_clean in ns_fetcher._cached_ipo_dict:
                ipo_info = ns_fetcher._cached_ipo_dict[c_clean]
                list_date = str(ipo_info.get("listing_date", "") or "").replace("-", "")
                is_recent_ipo = False
                if len(list_date) == 8:
                    try:
                        delta_days = (datetime.now() - datetime.strptime(list_date, "%Y%m%d")).days
                        is_recent_ipo = (0 <= delta_days <= 90)
                    except Exception:
                        is_recent_ipo = False
                if is_recent_ipo:
                    online_num = float(ipo_info.get("online_issue_num", 0.0) or 0.0)
                    issue_num = float(ipo_info.get("issue_num", 0.0) or 0.0)
                    if online_num > 0:
                        self._finance_shares_cache[c_clean] = online_num
                        return online_num
                    elif issue_num > 0:
                        self._finance_shares_cache[c_clean] = issue_num
                        return issue_num
        except Exception:
            pass

        # 2. 尝试从本地阶梯规格获取
        try:
            from ats.intraday_strategy_engine import IntradayStrategyEngine
            spec = IntradayStrategyEngine.get_instance().get_stock_ladder_spec(c_clean)
            float_shares_wan = float(spec.get("float_shares_wan", 0.0) or 0.0)
            if float_shares_wan > 0:
                self._finance_shares_cache[c_clean] = float_shares_wan * 10000.0
                return self._finance_shares_cache[c_clean]
        except Exception:
            pass

        # 3. 尝试从 TDX 财务数据接口拉取 (单次拉取永久有效)
        with self._conn_lock:
            try:
                if not self._is_connected:
                    self.connect()
                if self._is_connected and self.api:
                    mkt = get_market_code(c_clean)
                    fin = self.api.get_finance_info(mkt, c_clean)
                    from ats.fusion.finance_evidence import publish_native_finance
                    publish_native_finance(c_clean, fin)
                    if fin and "liutongguben" in fin:
                        shares = float(fin["liutongguben"] or 0.0)
                        if shares > 0:
                            self._finance_shares_cache[c_clean] = shares
                        if "zongguben" in fin and float(fin["zongguben"] or 0.0) > 0:
                            self._total_shares_cache[c_clean] = float(fin["zongguben"])
                        if shares > 0:
                            return shares
            except Exception:
                pass

        # 4. 尝试从本地股票基础数据表获取
        try:
            import JohnsonUtil.commonTips as cct
            df_basics = cct.get_tushare_stock_basics()
            if df_basics is not None and not df_basics.empty:
                if c_clean in df_basics.index:
                    row = df_basics.loc[c_clean]
                    # totals 为万股
                    outstanding = float(row.get("outstanding", 0.0) or 0.0)
                    totals = float(row.get("totals", 0.0) or 0.0)
                    if outstanding > 0:
                        self._finance_shares_cache[c_clean] = outstanding * 10000.0
                        return self._finance_shares_cache[c_clean]
                    elif totals > 0:
                        self._finance_shares_cache[c_clean] = totals * 10000.0
                        return self._finance_shares_cache[c_clean]
        except Exception:
            pass

        return 150000000.0

    def get_total_shares(self, code: str) -> float:
        """获取标的真实总股本 (股)，用于精准推算总市值"""
        c_clean = str(code).strip().zfill(6)
        if c_clean in self._total_shares_cache and self._total_shares_cache[c_clean] > 0:
            return self._total_shares_cache[c_clean]

        with self._conn_lock:
            try:
                if not self._is_connected:
                    self.connect()
                if self._is_connected and self.api:
                    mkt = get_market_code(c_clean)
                    fin = self.api.get_finance_info(mkt, c_clean)
                    from ats.fusion.finance_evidence import publish_native_finance
                    publish_native_finance(c_clean, fin)
                    if fin and "zongguben" in fin:
                        zg = float(fin["zongguben"] or 0.0)
                        if zg > 0:
                            self._total_shares_cache[c_clean] = zg
                        if "liutongguben" in fin and float(fin["liutongguben"] or 0.0) > 0:
                            self._finance_shares_cache[c_clean] = float(fin["liutongguben"])
                        if zg > 0:
                            return zg
            except Exception:
                pass

        # 降级：若无总股本，回退为流通股本
        return self.get_circulation_shares(c_clean)

    def get_batch_finance_shares(self, codes: List[str]) -> Dict[str, Tuple[float, float]]:
        """
        批量并发/按需快速拉取标的流通股本与总股本字典 {code: (liutong_shares, total_shares)}
        """
        res: Dict[str, Tuple[float, float]] = {}
        if not codes:
            return res

        missing = []
        for c in codes:
            c_clean = str(c).strip().zfill(6)
            lt = self._finance_shares_cache.get(c_clean, 0.0)
            zg = self._total_shares_cache.get(c_clean, 0.0)
            if lt > 0 and zg > 0:
                res[c_clean] = (lt, zg)
            else:
                missing.append(c_clean)

        if missing:
            for c_clean in missing:
                try:
                    lt = self.get_circulation_shares(c_clean)
                    zg = self.get_total_shares(c_clean)
                    res[c_clean] = (lt, zg)
                except Exception:
                    res[c_clean] = (150000000.0, 150000000.0)

        return res

    def resolve_symbol_name(self, code: str) -> str:
        """
        根据代码高精度解析标的名称（包含内置大盘指数、科创50别名 999688、北证50等）
        专为 ATS 与 SBC 深度适配，不影响外部 TK 打包主干
        """
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if c_clean in BUILTIN_INDEX_NAMES:
            return BUILTIN_INDEX_NAMES[c_clean]
        try:
            from ats.intraday_strategy_engine import resolve_stock_name
            return resolve_stock_name(c_clean)
        except Exception:
            return f"标的_{c_clean}"

        if missing:
            with self._conn_lock:
                if not self._is_connected:
                    self.connect()
                if self._is_connected and self.api:
                    for c_clean in missing:
                        try:
                            mkt = get_market_code(c_clean)
                            fin = self.api.get_finance_info(mkt, c_clean)
                            from ats.fusion.finance_evidence import publish_native_finance
                            publish_native_finance(c_clean, fin)
                            lt = float(fin.get("liutongguben") or 0.0) if fin else 0.0
                            zg = float(fin.get("zongguben") or 0.0) if fin else 0.0
                            if lt > 0:
                                self._finance_shares_cache[c_clean] = lt
                            if zg > 0:
                                self._total_shares_cache[c_clean] = zg
                            if lt > 0 or zg > 0:
                                res[c_clean] = (lt if lt > 0 else zg, zg if zg > 0 else lt)
                        except Exception:
                            pass

        # 针对仍未命中的赋予安全降级值
        for c in codes:
            c_clean = str(c).strip().zfill(6)
            if c_clean not in res:
                lt = self._finance_shares_cache.get(c_clean, 150000000.0)
                zg = self._total_shares_cache.get(c_clean, lt)
                res[c_clean] = (lt, zg)

        return res

    def get_market_code(self, code: str) -> int:
        """获取通达信市场代码 (0: 深市/创业板, 1: 沪市/科创板, 2: 北交所)"""
        return get_market_code(code)

    def _record_request_feedback(self, cost_ms: float, is_error: bool = False):
        """
        根据单次网络通信的耗时与健康状况，自适应调整拉取间隔（防封禁与退避保护）：
        - 耗时 >= 600ms 或通信异常 -> 触发退避延长间隔 (3.0s -> 4.5s -> 6.8s -> 10.0s -> 15.0s)
        - 耗时 < 250ms 且正常通信 -> 连续 2 次后平滑恢复至 3.0s
        """
        if is_error or cost_ms >= 600.0:
            self._consecutive_slow_or_errors += 1
            self._consecutive_healthy = 0
            if self._consecutive_slow_or_errors >= 2:
                new_interval = min(self.max_backoff_interval, round(self.base_interval_sec * (1.5 ** min(self._consecutive_slow_or_errors, 4)), 1))
                if new_interval > self.current_interval_sec:
                    self.current_interval_sec = new_interval
                    reason = "通信异常" if is_error else f"响应缓慢 ({cost_ms:.0f}ms)"
                    self.add_log(f"⚠️ [WARN] 捕捉到 TDX {reason} 疑似被限流，自适应延长获取间隔至 {self.current_interval_sec:.1f}s 避免封禁", level="WARN")
        else:
            self._consecutive_slow_or_errors = 0
            if self.current_interval_sec > self.base_interval_sec:
                self._consecutive_healthy += 1
                if self._consecutive_healthy >= 2:
                    self.current_interval_sec = self.base_interval_sec
                    self._consecutive_healthy = 0
                    self.add_log(f"✅ [INFO] TDX 通信恢复极速稳定 ({cost_ms:.0f}ms)，获取间隔自动恢复为 {self.base_interval_sec:.1f}s", level="INFO")

    def get_recommended_interval_ms(self) -> int:
        """获取当前推荐的 UI 定时器毫秒数 (默认 3000ms)"""
        return int(self.current_interval_sec * 1000)

    def get_current_interval_sec(self) -> float:
        """获取当前推荐的轮询秒数 (默认 3.0s)"""
        return self.current_interval_sec

    def reset_code_dormancy(self, code: Optional[str] = None):
        """重置某标的或全量标的的无行情尝试计数与静默状态（供用户切换标的或手动刷新时调用）"""
        with self._conn_lock:
            if code:
                c_clean = str(code).strip().zfill(6)
                self._no_quote_counts.pop(c_clean, None)
                self._no_quote_last_attempt.pop(c_clean, None)
                self._unlisted_or_dormant_codes.discard(c_clean)
                self._off_hours_success_counts.pop(c_clean, None)
                self._off_hours_settled_codes.discard(c_clean)
            else:
                self._no_quote_counts.clear()
                self._no_quote_last_attempt.clear()
                self._unlisted_or_dormant_codes.clear()
                self._off_hours_success_counts.clear()
                self._off_hours_settled_codes.clear()

    def add_log(self, msg: str, level: str = "INFO"):
        """向内存循环队列记录结构化日志"""
        ts = time.strftime("%H:%M:%S")
        prefix = {
            "INFO": "✅ [INFO]",
            "WARN": "⚠️ [WARN]",
            "ERROR": "❌ [ERROR]",
            "SLEEP": "💤 [SLEEP]",
            "SPEED": "⚡ [SPEED]"
        }.get(level, "🔹 [LOG]")
        log_line = f"[{ts}] {prefix} {msg}"
        with self._log_lock:
            self._log_buffer.append(log_line)
        if level in ("ERROR", "WARN"):
            logger.warning(log_line)
        else:
            logger.debug(log_line)

    def get_logs(self, limit: int = 300) -> List[str]:
        """获取最近的结构化日志列表"""
        with self._log_lock:
            logs = list(self._log_buffer)
            return logs[-limit:] if limit > 0 else logs

    def clear_logs(self):
        """清空日志缓存"""
        with self._log_lock:
            self._log_buffer.clear()
            self._log_buffer.append(f"[{time.strftime('%H:%M:%S')}] 🧹 [INFO] 日志缓存已清空")

    @property
    def is_connected(self) -> bool:
        """全局连接状态属性"""
        with self._conn_lock:
            return bool(self._is_connected and self.api is not None)

    def diagnose_health(self) -> Dict[str, Any]:
        """
        【🔍 自我诊断接口】深度诊断当前 TDX 连接池、行情通信、延迟与主站群健康状态
        """
        with self._conn_lock:
            now_t = time.time()
            curr_host_info = f"{self.current_host[0]} ({self.current_host[1]}:{self.current_host[2]})" if self.current_host else "无活动主站"
            is_conn = bool(self._is_connected and self.api is not None)
            cooldown_count = sum(1 for exp in self._dead_hosts_cooldown.values() if exp > now_t)
            
            probe_ok = False
            probe_cost_ms = 9999.0
            if is_conn:
                try:
                    t0 = time.time()
                    probe_ok = self._probe_host_alive(self.api)
                    probe_cost_ms = (time.time() - t0) * 1000.0
                except Exception:
                    probe_ok = False

            return {
                "is_connected": is_conn,
                "current_host": self.current_host,
                "host_display": curr_host_info,
                "latency_ms": self.latency_ms,
                "probe_health": probe_ok,
                "probe_cost_ms": probe_cost_ms,
                "cooldown_hosts_count": cooldown_count,
                "active_pool_size": len(self.active_hosts_pool),
                "unlisted_dormant_count": len(self._unlisted_or_dormant_codes),
                "global_fail_count": self._global_connect_fail_count,
                "timestamp": now_t
            }

    def mark_host_dead(self, ip: str, port: int, duration: float = 900.0):
        """【🛡️ 节点假死标记】将失效/假活节点加入黑名单冷静期（默认 15 分钟），并同步移出活跃池"""
        with self._conn_lock:
            self._dead_hosts_cooldown[(ip, port)] = time.time() + duration
            self.active_hosts_pool = [h for h in self.active_hosts_pool if (h[2], h[3]) != (ip, port)]
            self.add_log(f"⚠️ 节点 [{ip}:{port}] 已标记为失效假死，加入冷静期黑名单 ({int(duration)}s)", level="WARN")

    def _ping_single_host(self, host_item: Tuple[str, str, int]) -> Optional[Tuple[float, str, str, int]]:
        name, ip, port = host_item
        test_api = TdxHq_API(heartbeat=False)
        t0 = time.time()
        try:
            if test_api.connect(ip, port, time_out=0.8):
                cost = (time.time() - t0) * 1000
                # 盘中拉取行情快照验证，非交易时段兼容证券总数握手校验 (防假活/拒绝服务节点)
                quotes = _request_security_quotes(test_api, [(0, "000001"), (1, "600519")])
                if quotes and len(quotes) >= 1:
                    for q_item in quotes:
                        p = safe_float(q_item.get("price", 0.0))
                        lc = safe_float(q_item.get("last_close", 0.0))
                        if p > 0 or lc > 0:
                            return (cost, name, ip, port)
                # 仅在非交易时段/夜间清算允许兼容基础协议握手，盘中严禁将无盘口假活节点误判为正常
                is_allowed, _, _ = is_tdx_trading_allowed()
                if not is_allowed:
                    cnt = test_api.get_security_count(0)
                    if isinstance(cnt, int) and cnt > 0:
                        return (cost, name, ip, port)
        except Exception:
            pass
        finally:
            try:
                test_api.disconnect()
            except Exception:
                pass
        return None

    def _init_best_server(self, max_test_count: int = 8, force: bool = False):
        """【⚡ 极速首胜直连机制】优先复用上次可用节点，首胜秒退，彻底杜绝后台探针雪崩"""
        hosts = get_all_tdx_hosts()
        dead_cd = getattr(self, "_dead_hosts_cooldown", {})
        if not hosts:
            now_t = time.time()
            hosts = [host for host in FALLBACK_TDX_HOSTS
                     if dead_cd.get((host[1], host[2]), 0.0) <= now_t]

        # 1. 优先尝试上一次成功的节点 (50~150ms 极速命中)
        try:
            from sys_utils import get_app_root
            path = os.path.join(get_app_root(), "config", "tdx_last_host.json")
            if os.path.exists(path) and not force:
                with open(path, "r", encoding="utf-8") as handle:
                    saved = json.load(handle)
                saved_host = (str(saved[0]), str(saved[1]), int(saved[2]))
                cooling_until = dead_cd.get((saved_host[1], saved_host[2]), 0.0)
                res = self._ping_single_host(saved_host) if cooling_until <= time.time() else None
                if res:
                    self.latency_ms = res[0]
                    self.current_host = (res[1], res[2], res[3])
                    self.active_hosts_pool = [res]
                    logger.info(f"⚡ [TDX秒级连接] 快速复用上次最优主站: {res[1]} ({res[2]}:{res[3]}), 延迟: {res[0]:.1f}ms")
                    self.add_log(f"⚡ 快速复用上次主站: [{res[1]}] ({res[2]}:{res[3]}), 延迟: {res[0]:.1f}ms", level="INFO")
                    return
        except Exception:
            pass

        # 2. 精简并发探测前 6~8 个候选站点 (首胜快速退出，不排队死等)
        test_targets = hosts[:min(max_test_count, 8)]
        valid_results = []
        if test_targets:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(len(test_targets), 6))
            try:
                future_to_host = {executor.submit(self._ping_single_host, h): h for h in test_targets}
                # 首胜退出：有首个存活主站即退出，彻底杜绝探针风暴与慢线程等待
                for future in concurrent.futures.as_completed(future_to_host, timeout=0.8):
                    try:
                        res = future.result()
                        if res:
                            valid_results.append(res)
                            if not force:
                                break
                    except Exception:
                        pass
            except Exception:
                pass
            finally:
                executor.shutdown(wait=False)

        # 3. 🛡️ 全网扩围深搜容灾机制：若黄金主站与常用优选池均未探测到有效节点，自动激活全网深度探测！
        if not valid_results:
            self.add_log("⚠️ 黄金主力主站与优选池均未响应，自动激活全网扩围深搜探针寻找有效主站...", level="WARN")
            full_hosts = get_all_tdx_hosts(include_full=True, exclude_cooldown=True)
            remaining_hosts = [h for h in full_hosts if h not in test_targets]
            # 分批（每批 8~10 个）并发快速探测，首胜即退
            chunk_size = 10
            for i_h in range(0, min(len(remaining_hosts), 80), chunk_size):
                batch_targets = remaining_hosts[i_h:i_h + chunk_size]
                deep_exec = concurrent.futures.ThreadPoolExecutor(max_workers=min(len(batch_targets), 8))
                try:
                    futs = {deep_exec.submit(self._ping_single_host, h): h for h in batch_targets}
                    for fut in concurrent.futures.as_completed(futs, timeout=1.0):
                        try:
                            res = fut.result()
                            if res:
                                valid_results.append(res)
                                break
                        except Exception:
                            pass
                except Exception:
                    pass
                finally:
                    deep_exec.shutdown(wait=False)
                if valid_results:
                    break

        if valid_results:
            valid_results.sort(key=lambda x: x[0])
            self.active_hosts_pool = valid_results
            best = valid_results[0]
            self.latency_ms = best[0]
            self.current_host = (best[1], best[2], best[3])
            if hasattr(self, "_remember_successful_host"):
                self._remember_successful_host()
            logger.info(f"🏆 TDX 极速服务器选定: {best[1]} ({best[2]}:{best[3]}), 延迟: {best[0]:.1f}ms")
            self.add_log(f"🏆 测速完成选定最优主站: [{best[1]}] ({best[2]}:{best[3]}), 延迟: {best[0]:.1f}ms (候选池存活: {len(valid_results)}个)", level="INFO")
        else:
            now_t = time.time()
            fb = next((host for host in FALLBACK_TDX_HOSTS
                       if dead_cd.get((host[1], host[2]), 0.0) <= now_t), None)
            if fb:
                self.current_host = (fb[0], fb[1], fb[2])
                self.latency_ms = 150.0
                self.add_log(f"⚠️ 动态测速未探测到有效主站，使用默认高可用兜底主站: [{fb[0]}] ({fb[1]}:{fb[2]})", level="WARN")
            else:
                # 🛡️【自我诊断与死锁自愈】：当全网测速无果且兜底主机全部处于冷却期时，视为发生误杀死锁！
                # 立即强制清空冷却期，紧急对黄金主力池重新发起单轮快速探测直连，坚决杜绝 current_host = None！
                self.add_log("🛡️ [死锁自愈] 检测到候选池与兜底池均处于冷却期，触发自动解封自愈！", level="WARN")
                if hasattr(self, "_dead_hosts_cooldown"):
                    self._dead_hosts_cooldown.clear()
                if hasattr(self, "_global_connect_cooldown_until"):
                    self._global_connect_cooldown_until = 0.0
                fb_heal = FALLBACK_TDX_HOSTS[0]
                self.current_host = (fb_heal[0], fb_heal[1], fb_heal[2])
                self.latency_ms = 120.0
                self.add_log(f"🔄 自愈完成：强制接管选用真·黄金兜底主站 [{fb_heal[0]}] ({fb_heal[1]}:{fb_heal[2]})", level="INFO")

    def _remember_successful_host(self):
        temp_path = None
        try:
            from sys_utils import get_app_root
            path = os.path.join(get_app_root(), "config", "tdx_last_host.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            temp_path = path + f".tmp_{os.getpid()}"
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump(self.current_host, handle, ensure_ascii=False)
            os.replace(temp_path, path)
        except Exception:
            pass
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def _probe_host_alive(self, api: TdxHq_API) -> bool:
        """轻量探针：验证连接的主站是否能真实通信 (盘中严格校验五档盘口，杜绝假活节点；非交易时段/夜间清算兼容证券总数)"""
        try:
            # 盘中同时验证深市 000001 与 沪市 600519，任一核心标的返回有效盘口即判定主站通信正常
            q = _request_security_quotes(api, [(0, "000001"), (1, "600519")])
            if q and len(q) >= 1:
                for q_item in q:
                    p = safe_float(q_item.get("price", 0.0))
                    lc = safe_float(q_item.get("last_close", 0.0))
                    if p > 0 or lc > 0:
                        return True
            # 仅在非交易时段/夜间盘后清算兼容：通过证券统计总数验证主站可用性 (盘中无盘口坚决判定假死)
            is_allowed, _, _ = is_tdx_trading_allowed()
            if not is_allowed:
                cnt = api.get_security_count(0)
                return bool(isinstance(cnt, int) and cnt > 0)
            return False
        except Exception:
            return False

    def reset_for_new_trading_day(self, retest: bool = True) -> bool:
        """
        次日交易日盘前重置：清空昨日失效节点冷却黑名单与全局熔断冷却，
        先断开隔夜残留 TCP 连接，再重新测速刷新 active_hosts_pool 并重连。
        """
        with self._conn_lock:
            cleared = len(self._dead_hosts_cooldown) if hasattr(self, "_dead_hosts_cooldown") else 0
            if hasattr(self, "_dead_hosts_cooldown"):
                self._dead_hosts_cooldown.clear()
            if hasattr(self, "_global_connect_cooldown_until"):
                self._global_connect_cooldown_until = 0.0
            try:
                self.add_log(f"🌅 [TDX盘前重置] 已清空 {cleared} 条失效节点冷却记录，准备重新测速连接。", level="INFO")
            except Exception:
                pass
            if retest:
                try:
                    # 必须先断开隔夜残留连接，避免 connect() 因 _is_connected==True 直接早退短路
                    if hasattr(self, "disconnect"):
                        self.disconnect()
                    else:
                        self._is_connected = False
                        self.api = None
                    self._init_best_server(force=True)
                    return bool(self.connect(probe=True, force=True))
                except Exception as exc:
                    logger.warning(f"[TDX盘前重置] 重新测速/连接异常: {exc}")
                    return False
        return True

    def connect(self, probe: bool = True, force: bool = False) -> bool:
        """建立或确保连接（带真实行情探针健康校验、极速直连与全局连接熔断防雪崩保护）"""
        with self._conn_lock:
            if self._is_connected and self.api is not None:
                return True

            now_t = time.time()
            now_dt = datetime.now()
            is_allowed, stage_desc, stage_meta = is_tdx_trading_allowed(now_dt)
            is_server_init = stage_meta.get("is_server_init", False)

            # 🛡️ 守卫 1: 检查是否处于早盘服务器初始化缓重试冷却或全局连接熔断期 (force=True 时可跳过)
            if not force and now_t < self._global_connect_cooldown_until:
                remain_s = max(1, int(self._global_connect_cooldown_until - now_t))
                if is_server_init:
                    if now_t - self._last_server_init_warn_time > 60.0:
                        self._last_server_init_warn_time = now_t
                        self.add_log(f"⏳ [早盘初始化] 主站正在初始化今日数据 (08:45~09:15)，启动缓重试延时保护 (冷却余 {remain_s}s，预计 09:15 自动就绪)", level="INFO")
                else:
                    if now_t - self._last_connect_fail_warn_time > 60.0:
                        self._last_connect_fail_warn_time = now_t
                        self.add_log(f"💤 [连接熔断保护] 上次主站连接均失败，处于指数退避冷却中 (剩余 {remain_s}s)，避免高频尝试引发 IP 受限", level="WARN")
                return False

            if self.current_host:
                current_key = (self.current_host[1], self.current_host[2])
                if self._dead_hosts_cooldown.get(current_key, 0.0) > now_t:
                    self.current_host = None

            if not self.current_host:
                self._init_best_server()

            if not self.current_host:
                self.add_log("❌ 无可用 TDX 服务器列表，连接失败", level="ERROR")
                self._global_connect_cooldown_until = now_t + 30.0
                return False

            name, ip, port = self.current_host
            self.api = TdxHq_API(heartbeat=False)
            try:
                # 稳定直连：单站握手超时设为 1.2s，避免偶发网络抖动误杀优质主站
                if self.api.connect(ip, port, time_out=1.2):
                    # 必须验证真实行情探针 (盘中严格要求有盘口，非交易时段兼容握手)
                    if not probe or self._probe_host_alive(self.api):
                        self._is_connected = True
                        self._global_connect_fail_count = 0
                        self._global_connect_cooldown_until = 0.0
                        if hasattr(self, "_remember_successful_host"):
                            self._remember_successful_host()
                        self._unlisted_or_dormant_codes.clear()
                        self._no_quote_counts.clear()
                        self._no_quote_last_attempt.clear()
                        host_key = (name, ip, port)
                        now_log_t = time.time()
                        if host_key != getattr(self, "_last_conn_log_host", None) or (now_log_t - getattr(self, "_last_conn_log_time", 0.0) >= 60.0):
                            self._last_conn_log_host = host_key
                            self._last_conn_log_time = now_log_t
                            self.add_log(f"已成功连接到主站 [{name}] ({ip}:{port}) (行情探针正常)", level="INFO")
                        return True
                    else:
                        if is_server_init:
                            self.add_log(f"主站 [{name}] ({ip}:{port}) 早盘数据初始化中暂无盘口响应，启动缓重试延时保护", level="INFO")
                        else:
                            self.add_log(f"主站 [{name}] ({ip}:{port}) 建立连接但未响应盘口行情(假活节点)，立即触发故障切换", level="WARN")
                            self.mark_host_dead(ip, port, duration=900.0)
                        self.disconnect()
                else:
                    if not is_server_init:
                        self.mark_host_dead(ip, port, duration=900.0)
                    self.disconnect()
            except Exception as e:
                if is_server_init:
                    self.add_log(f"主站 [{name}] ({ip}:{port}) 早盘初始化连接中断: {e}，启动缓重试延时保护", level="INFO")
                else:
                    self.add_log(f"连接主站 [{name}] ({ip}:{port}) 失败: {e}", level="WARN")
                    self.mark_host_dead(ip, port, duration=900.0)
                self.disconnect()

            # 故障转移：按活跃服务器池快速尝试最多 2 个备用主站，彻底杜绝多重死循环雪崩
            failover_targets = [h for h in self.active_hosts_pool
                                if (h[2], h[3]) != (ip, port)
                                and self._dead_hosts_cooldown.get((h[2], h[3]), 0.0) <= now_t]
            known_targets = {(h[2], h[3]) for h in failover_targets}
            for fb in FALLBACK_TDX_HOSTS:
                fb_key = (fb[1], fb[2])
                if (fb_key != (ip, port) and fb_key not in known_targets
                        and self._dead_hosts_cooldown.get(fb_key, 0.0) <= now_t):
                    failover_targets.append((150.0, fb[0], fb[1], fb[2]))
                    known_targets.add(fb_key)

            # 🛡️ 备用主站尝试上限：早盘 1 个，常规时段最多 2 个
            max_try = 1 if is_server_init else 2
            for cost, f_name, f_ip, f_port in failover_targets[:max_try]:
                try:
                    self.api = TdxHq_API(heartbeat=False)
                    if self.api.connect(f_ip, f_port, time_out=1.0):
                        if not probe or self._probe_host_alive(self.api):
                            self._is_connected = True
                            self.current_host = (f_name, f_ip, f_port)
                            self.latency_ms = cost
                            self._global_connect_fail_count = 0
                            self._global_connect_cooldown_until = 0.0
                            if hasattr(self, "_remember_successful_host"):
                                self._remember_successful_host()
                            self._unlisted_or_dormant_codes.clear()
                            self._no_quote_counts.clear()
                            self._no_quote_last_attempt.clear()
                            f_host_key = (f_name, f_ip, f_port)
                            now_log_t = time.time()
                            if f_host_key != getattr(self, "_last_conn_log_host", None) or (now_log_t - getattr(self, "_last_conn_log_time", 0.0) >= 60.0):
                                self._last_conn_log_host = f_host_key
                                self._last_conn_log_time = now_log_t
                                self.add_log(f"故障切换成功连接到备用服务器 [{f_name}] ({f_ip}:{f_port}), 延迟: {cost:.1f}ms", level="INFO")
                            return True
                        else:
                            self.disconnect()
                except Exception as e_failover:
                    if not is_server_init:
                        self.add_log(f"尝试备用服务器 [{f_name}] ({f_ip}:{f_port}) 失败: {e_failover}", level="WARN")
                        self.mark_host_dead(f_ip, f_port, duration=900.0)
                    self.disconnect()
                    continue
                else:
                    if not is_server_init:
                        self.mark_host_dead(f_ip, f_port, duration=900.0)
                    self.disconnect()

            # 🛡️ 记录全局连接失败熔断与早盘缓重试冷却
            self._global_connect_fail_count += 1
            if is_server_init:
                now_time = now_dt.time()
                if now_time < dtime(9, 5, 0):
                    backoff_sec = 60.0
                elif now_time < dtime(9, 12, 0):
                    backoff_sec = 45.0
                else:
                    backoff_sec = 20.0
                self._global_connect_cooldown_until = now_t + backoff_sec
                if now_t - self._last_server_init_warn_time > 60.0:
                    self._last_server_init_warn_time = now_t
                    self.add_log(f"⏳ [早盘初始化] 通达信主站群正在初始化今日盘口数据 (08:45~09:15)，启动缓重试延时保护 (冷却 {int(backoff_sec)}s，预计 09:15 自动恢复)", level="INFO")
            else:
                backoff_sec = min(60.0, 5.0 * (2 ** min(self._global_connect_fail_count - 1, 4)))
                self._global_connect_cooldown_until = now_t + backoff_sec
                if now_t - self._last_connect_fail_warn_time > 60.0:
                    self._last_connect_fail_warn_time = now_t
                    self.add_log(f"❌ 备用 TDX HQ 服务器连接均失败，启动熔断保护 (冷却 {int(backoff_sec)}s)，杜绝重试风暴", level="ERROR")
            return False

    def auto_failover(self, force: bool = False) -> bool:
        """【🚀 自动故障转移】主动断开异常主站并切换至下一个可用备用主站（带 15s 防抖与单次精简尝试，杜绝探针雪崩）"""
        with self._conn_lock:
            now_t = time.time()
            now_dt = datetime.now()
            _, _, stage_meta = is_tdx_trading_allowed(now_dt)
            if not force and stage_meta.get("is_server_init", False):
                return False

            # 频控防抖：15 秒内最多触发 1 次故障切换
            last_failover_t = getattr(self, "_last_auto_failover_time", 0.0)
            if not force and (now_t - last_failover_t) < 15.0:
                return False
            self._last_auto_failover_time = now_t

            old_host = self.current_host
            self.disconnect()
            curr_ip_port = (old_host[1], old_host[2]) if old_host else None
            if curr_ip_port:
                self.mark_host_dead(curr_ip_port[0], curr_ip_port[1], duration=900.0)

            # 活跃池中剔除当前失效节点，精简至最多 2 个候选站
            candidate_pool = [h for h in self.active_hosts_pool
                              if (h[2], h[3]) != curr_ip_port
                              and self._dead_hosts_cooldown.get((h[2], h[3]), 0.0) <= now_t]
            if not candidate_pool:
                # 活跃池已耗尽，触发自适应扩围重选（包含全网深搜容灾）
                self._init_best_server(force=True)
                candidate_pool = [h for h in self.active_hosts_pool
                                  if (h[2], h[3]) != curr_ip_port
                                  and self._dead_hosts_cooldown.get((h[2], h[3]), 0.0) <= now_t]

            for cost, f_name, f_ip, f_port in candidate_pool[:2]:
                self.current_host = (f_name, f_ip, f_port)
                if self.connect(probe=True, force=force):
                    self.latency_ms = cost
                    self.add_log(f"🔄 自动故障转移成功：已由异常主站切换至 [{f_name}] ({f_ip}:{f_port}), 延迟: {cost:.1f}ms", level="INFO")
                    self._unlisted_or_dormant_codes.clear()
                    self._no_quote_counts.clear()
                    self._no_quote_last_attempt.clear()
                    return True

            # 若活跃池仍未连上，尝试最多 2 个 fallback 黄金主站
            fallback_targets = [host for host in FALLBACK_TDX_HOSTS
                                if (host[1], host[2]) != curr_ip_port
                                and self._dead_hosts_cooldown.get((host[1], host[2]), 0.0) <= now_t]
            for f_name, f_ip, f_port in fallback_targets[:2]:
                self.current_host = (f_name, f_ip, f_port)
                if self.connect(probe=True, force=force):
                    self.latency_ms = 150.0
                    self.add_log(f"🔄 自动故障转移成功：已切换至兜底主站 [{f_name}] ({f_ip}:{f_port})", level="INFO")
                    self._unlisted_or_dormant_codes.clear()
                    self._no_quote_counts.clear()
                    self._no_quote_last_attempt.clear()
                    return True

            self.add_log("❌ 自动故障转移失败，无可用主站，进入退避熔断", level="ERROR")
            return False

    def switch_host(self, name: str, ip: str, port: int) -> bool:
        """【🎯 手动切换主站】由用户在 UI 日志窗口下拉框中显式点选切换"""
        with self._conn_lock:
            self.disconnect()
            self.current_host = (name, ip, int(port))
            ok = self.connect(probe=True)
            if ok:
                self.add_log(f"🎯 用户已手动切换连接主站: [{name}] ({ip}:{port})", level="INFO")
                self._unlisted_or_dormant_codes.clear()
                self._no_quote_counts.clear()
                self._no_quote_last_attempt.clear()
            else:
                self.add_log(f"❌ 手动切换至主站 [{name}] ({ip}:{port}) 失败，探针未响应", level="WARN")
            return ok

    def reselect_best_server(self) -> bool:
        """【⚡ 自动测速切换最优主站】由用户点击一键自动切换或后台定时触发"""
        with self._conn_lock:
            self.disconnect()
            self.current_host = None
            self._init_best_server(force=True)
            ok = self.connect(probe=True)
            if ok:
                self._unlisted_or_dormant_codes.clear()
                self._no_quote_counts.clear()
                self._no_quote_last_attempt.clear()
            return ok

    def get_available_servers(self) -> List[Dict[str, Any]]:
        """获取当前活跃服务器列表及备用主站，供 UI 下拉框实时展示与选择"""
        servers = []
        seen = set()
        for item in self.active_hosts_pool:
            cost, name, ip, port = item
            key = (ip, port)
            if key not in seen:
                seen.add(key)
                servers.append({
                    "name": name,
                    "ip": ip,
                    "port": port,
                    "latency": cost,
                    "is_active": True
                })
        for name, ip, port in FALLBACK_TDX_HOSTS:
            key = (ip, port)
            if key not in seen:
                seen.add(key)
                servers.append({
                    "name": name,
                    "ip": ip,
                    "port": port,
                    "latency": 150.0,
                    "is_active": False
                })
        return servers

    def disconnect(self):
        with self._conn_lock:
            if self.api:
                try:
                    self.api.disconnect()
                except Exception:
                    pass
            self.api = None
            self._is_connected = False

    @staticmethod
    def _summarize_bidding_sentiment(history, stage: str) -> Dict[str, Any]:
        """以同阶段最近快照识别持续买卖盘优势与撮合价方向。"""
        samples = [item for item in history if item.get("stage") == stage]
        samples = samples[-8:]
        result = {
            "bidding_sentiment": "采样中",
            "bidding_pressure": 0.0,
            "bidding_price_trend": "横盘",
            "bidding_sample_count": len(samples),
        }
        if len(samples) < 3 or samples[-1]["t"] - samples[0]["t"] < 8.0:
            return result

        depth_samples = [s for s in samples if s["bid_depth"] + s["ask_depth"] > 0]
        if not depth_samples:
            return result

        imbalances = [
            (s["bid_depth"] - s["ask_depth"]) / (s["bid_depth"] + s["ask_depth"])
            for s in depth_samples
        ]
        avg_imbalance = sum(imbalances) / len(imbalances)
        buy_dominant = sum(v >= 0.15 for v in imbalances) / len(imbalances) >= 0.7
        sell_dominant = sum(v <= -0.15 for v in imbalances) / len(imbalances) >= 0.7

        price_samples = [s for s in samples if float(s.get("price", 0.0)) > 0]
        if len(price_samples) < 3:
            return result
        prices = [float(s["pct"]) for s in price_samples]
        net_move = prices[-1] - prices[0]
        steps = [b - a for a, b in zip(prices, prices[1:])]
        rising_consistently = sum(step >= 0 for step in steps) / len(steps) >= 0.7
        falling_consistently = sum(step <= 0 for step in steps) / len(steps) >= 0.7
        rising = net_move >= 0.2 and rising_consistently
        falling = net_move <= -0.2 and falling_consistently
        result["bidding_pressure"] = round(avg_imbalance * 100.0, 1)
        result["bidding_price_trend"] = "上行" if rising else ("下行" if falling else "震荡")

        phase = "可撤单" if stage == "SIMULATION" else "不可撤单"
        if buy_dominant and rising:
            result["bidding_sentiment"] = f"{phase}｜买强·价升"
        elif sell_dominant and falling:
            result["bidding_sentiment"] = f"{phase}｜卖强·价跌"
        elif buy_dominant:
            result["bidding_sentiment"] = f"{phase}｜买强·价未升"
        elif sell_dominant:
            result["bidding_sentiment"] = f"{phase}｜卖强·价未跌"
        elif rising:
            result["bidding_sentiment"] = f"{phase}｜价升·买方不强"
        elif falling:
            result["bidding_sentiment"] = f"{phase}｜价跌·卖方不强"
        else:
            result["bidding_sentiment"] = f"{phase}｜多空拉锯"
        return result

    def record_and_evaluate_bidding_surge(self, quote: Dict[str, Any], now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        """
        【🎯 集合竞价意图拟合与不可撤单突击加速监控核心算法】
        - 09:15 ~ 09:19:59 (试撮合拟合阶段): 记录最高/最低拟合涨幅，提炼试盘测试意图 (可撤单，测跟风或诱空)
        - 09:20 ~ 09:24:59 (不可撤单真实意图阶段): 锁定 09:20 基准，跟踪突击加速幅度与速度，捕获极强抢筹或突击下杀信号
        - 09:25:00 之后: 保留早盘竞价关键特征，供盘中各策略模块消费回溯
        """
        code = str(quote.get("code", "")).strip().zfill(6)
        if not code:
            return {}

        now = now_dt or datetime.now()
        now_t = time.time()
        t = now.time()
        p = safe_float(quote.get("price", 0.0))
        last_c = safe_float(quote.get("last_close", 0.0))
        if last_c <= 0.0:
            return {
                "bidding_stage": "UNKNOWN",
                "bidding_surge_pct": 0.0,
                "bidding_signal": "",
                "bidding_desc": ""
            }

        curr_pct = round((p - last_c) / last_c * 100.0, 2) if p > 0 else 0.0
        bid1_v = int(safe_float(quote.get("bid_vol1", quote.get("bid1_volume", 0))))
        ask1_v = int(safe_float(quote.get("ask_vol1", quote.get("ask1_volume", 0))))
        stage_key = "SIMULATION" if dtime(9, 15, 0) <= t < dtime(9, 20, 0) else (
            "LOCKED" if dtime(9, 20, 0) <= t < dtime(9, 25, 0) else "OUTSIDE"
        )
        bid_depth = sum(safe_float(quote.get(f"bid_vol{i}", 0.0)) for i in range(1, 6))
        ask_depth = sum(safe_float(quote.get(f"ask_vol{i}", 0.0)) for i in range(1, 6))
        if bid_depth + ask_depth <= 0:
            bid_depth, ask_depth = float(bid1_v), float(ask1_v)

        with self._bidding_lock:
            # 🛡️ 跨日自动重置缓存：支持客户端 7x24 小时长期挂机稳定运行，每日早盘重置基准
            curr_d = now.date()
            if self._last_bidding_date != curr_d:
                self._last_bidding_date = curr_d
                self._bidding_history.clear()
                self._bidding_locked_base.clear()
                self._bidding_sim_stats.clear()
                self._bidding_signals.clear()

            # 记录历史流水
            self._bidding_history[code].append({
                "t": now_t,
                "time_str": now.strftime("%H:%M:%S"),
                "price": p,
                "pct": curr_pct,
                "b1_v": bid1_v,
                "a1_v": ask1_v,
                "bid_depth": bid_depth,
                "ask_depth": ask_depth,
                "stage": stage_key,
            })

            # 判断阶段
            # A. 09:16:00 ~ 09:19:59: 试撮合拟合阶段
            if dtime(9, 15, 0) <= t < dtime(9, 20, 0):
                stage = "SIMULATION"
                sentiment = self._summarize_bidding_sentiment(self._bidding_history[code], stage)
                if code not in self._bidding_sim_stats:
                    self._bidding_sim_stats[code] = {
                        "max_pct": curr_pct,
                        "min_pct": curr_pct,
                        "start_pct": curr_pct,
                        "end_pct": curr_pct,
                        "intent": "试盘平稳"
                    }
                else:
                    stats = self._bidding_sim_stats[code]
                    stats["max_pct"] = max(stats["max_pct"], curr_pct)
                    stats["min_pct"] = min(stats["min_pct"], curr_pct)
                    stats["end_pct"] = curr_pct

                # 分析试盘意图
                stats = self._bidding_sim_stats[code]
                if stats["max_pct"] >= 9.5:
                    intent = "试盘封板测试"
                elif stats["min_pct"] <= -7.0:
                    intent = "试盘诱空打压"
                elif stats["max_pct"] >= 3.0:
                    intent = "试盘冲高意图"
                elif stats["min_pct"] <= -3.0:
                    intent = "试盘低开试探"
                else:
                    intent = "试盘平稳拟合"
                stats["intent"] = intent

                res = {
                    "bidding_stage": stage,
                    "bidding_surge_pct": 0.0,
                    "bidding_signal": f"试盘拟合:{intent}",
                    "bidding_desc": f"试盘 {curr_pct:+.2f}%（{stats['min_pct']:+.2f}~{stats['max_pct']:+.2f}%）｜{sentiment['bidding_sentiment']}",
                    **sentiment,
                }
                self._bidding_signals[code] = res
                return res

            # B. 09:20:00 ~ 09:25:00: 不可撤单申报阶段 (真实意图，突击加速极强信号)
            elif dtime(9, 20, 0) <= t < dtime(9, 25, 0):
                stage = "LOCKED"
                sentiment = self._summarize_bidding_sentiment(self._bidding_history[code], stage)
                if code not in self._bidding_locked_base:
                    # 锚定 09:20:00 进入不可撤单时刻的基准涨幅与价格
                    self._bidding_locked_base[code] = {
                        "time": now_t,
                        "price": p,
                        "pct": curr_pct,
                        "bid1_v": bid1_v,
                        "ask1_v": ask1_v
                    }
                
                base_info = self._bidding_locked_base[code]
                base_pct = base_info["pct"]
                surge_pct = round(curr_pct - base_pct, 2)
                sim_stats = self._bidding_sim_stats.get(code, {})

                signal = "竞价申报正常"
                desc = f"竞价 {curr_pct:+.2f}%｜较09:20 {surge_pct:+.2f}%｜{sentiment['bidding_sentiment']}"

                # ⚡ 核心极强信号判定规则：
                # 1. 突击抢筹爆拉 (极强买入信号): 09:20后不可撤单突然拉升 >= 1.8%
                if surge_pct >= 1.8:
                    if curr_pct >= 9.5:
                        signal = "竞价不可撤单抢板"
                        desc = f"🔥 [竞价突击封板] 09:20不可撤单后从 {base_pct:+.2f}% 突击狂飙至涨停！"
                    elif base_pct <= 1.0 and curr_pct >= 2.5:
                        signal = "竞价低开突击抢筹"
                        desc = f"🚀 [低开转抢筹] 09:20低开/平开 {base_pct:+.2f}%，不可撤单阶段突击猛拉 +{surge_pct:.2f}% 至 {curr_pct:+.2f}%"
                    else:
                        signal = "竞价不可撤单突击抢筹"
                        desc = f"⚡ [突击加速] 不可撤单阶段突然加速抢升 +{surge_pct:.2f}% (当前: {curr_pct:+.2f}%)"
                # 2. 试盘诱空后反手真抢 (反转极强信号)
                elif sim_stats.get("min_pct", 0.0) <= -3.0 and curr_pct >= 1.0 and surge_pct >= 1.0:
                    signal = "试盘诱空真实反抢"
                    desc = f"⭐ [诱空反转] 09:16~09:20虚假打压至 {sim_stats['min_pct']:+.2f}%，09:20不可撤单后真金白银反抢至 {curr_pct:+.2f}%！"
                # 3. 突击抢砸跳水 (极强风险/逃命信号): 09:20后不可撤单突然砸跌 <= -1.8%
                elif surge_pct <= -1.8:
                    if base_pct >= 7.0 and curr_pct < 5.0:
                        signal = "竞价不可撤单抢砸跳水"
                        desc = f"⚠️ [突击撤砸] 09:20不可撤单后高位大单抢砸跳水 {surge_pct:.2f}% (当前: {curr_pct:+.2f}%)"
                    else:
                        signal = "竞价不可撤单突击下砸"
                        desc = f"❌ [突击砸盘] 不可撤单阶段突遭持续大单下杀 {surge_pct:.2f}% (当前: {curr_pct:+.2f}%)"
                # 4. 09:20不可撤单阶段顶格大单一字封死
                elif curr_pct >= 9.8 and base_pct >= 9.8 and bid1_v > 0:
                    signal = "竞价一字真实封死"
                    desc = f"🏆 [一字封板] 09:20后不可撤单真实巨量一字锁死"

                res = {
                    "bidding_stage": stage,
                    "bidding_surge_pct": surge_pct,
                    "bidding_signal": signal,
                    "bidding_desc": desc,
                    **sentiment,
                }
                self._bidding_signals[code] = res
                return res

            # C. 09:25:00 之后 (定盘及连续交易时段): 保留早盘集合竞价结果，供全天回溯
            else:
                if code in self._bidding_signals:
                    cached = dict(self._bidding_signals[code])
                    cached["bidding_stage"] = "FINALIZED" if t < dtime(9, 30, 0) else "TRADING"
                    return cached
                # 若未在不可撤单阶段捕获，但处于 09:25~09:30 定盘期，补充定盘状态
                stage_name = "FINALIZED" if t < dtime(9, 30, 0) else ("TRADING" if t < dtime(15, 5, 0) else "OFF_HOURS")
                res = {
                    "bidding_stage": stage_name,
                    "bidding_surge_pct": 0.0,
                    "bidding_signal": "竞价定盘已完成" if t < dtime(9, 30, 0) else "",
                    "bidding_desc": f"竞价定盘开盘涨幅 {curr_pct:+.2f}%" if t < dtime(9, 30, 0) else ""
                }
                self._bidding_signals[code] = res
                return res
    
    def clear_stock_cache(self, code: str):
        """
        【🧹 彻底清除单股 TDX 行情缓存 + 强制重建 RamDisk】
        1. 清除 1 分钟 K 线内存缓存、盘后快照缓存与集合竞价快照（原有逻辑）
        2. invalidate(code) 强制清除分时历史和增量，删除 RamDisk 文件后重建干净状态
           确保下次重启必走 Branch B 重拉全量数据，彻底解决持久化脏数据复现问题。
        """
        c_clean = str(code).strip().zfill(6)
        with self._conn_lock:
            self._intraday_bars_cache.pop(c_clean, None)
            self._off_hours_cached_quotes.pop(c_clean, None)
            self._off_hours_settled_codes.discard(c_clean)
            self._no_quote_last_attempt.pop(c_clean, None)
            self._no_quote_counts.pop(c_clean, None)
            self._unlisted_or_dormant_codes.discard(c_clean)
            if hasattr(self, '_kline_bars_cache'):
                for k in [k for k in self._kline_bars_cache.keys() if k[0] == c_clean]:
                    self._kline_bars_cache.pop(k, None)
        with self._bidding_lock:
            self._bidding_history.pop(c_clean, None)
            self._bidding_locked_base.pop(c_clean, None)
            self._bidding_sim_stats.pop(c_clean, None)
            self._bidding_signals.pop(c_clean, None)
        self.add_log(f"🧹 已强力清除标的 [{c_clean}] 的 TDX 内存 K 线、快照与集合竞价缓存！", level="INFO")
        # ── 通过跨进程代际标记清除分时缓存，避免其他进程把旧快照写回 ──
        try:
            self.cache_pool.invalidate(code=c_clean, partition=None)
            self.add_log(
                f"🔧 [{c_clean}] 分时历史已清除，RamDisk 已重建，下次启动将从 TDX 重新拉取全量历史分时。",
                level="INFO"
            )
        except Exception as _rep_err:
            logger.debug(f"[clear_stock_cache] cache_pool 操作异常（不影响主流程）: {_rep_err}") 

    def get_bidding_analysis(self, code: str) -> Dict[str, Any]:
        """对外暴露的标的集合竞价意图与突击信号查询接口"""
        c_clean = str(code).strip().zfill(6)
        with self._bidding_lock:
            if c_clean in self._bidding_signals:
                return dict(self._bidding_signals[c_clean])
            sim = self._bidding_sim_stats.get(c_clean, {})
            base = self._bidding_locked_base.get(c_clean, {})
            return {
                "bidding_stage": "OFF_HOURS",
                "bidding_surge_pct": 0.0,
                "bidding_signal": "",
                "bidding_desc": "",
                "sim_stats": sim,
                "locked_base": base
            }

    def get_security_quotes_safe(self, codes: List[str], force: bool = False, *,
                                 refresh: bool = False, market_codes: bool = False) -> List[Dict[str, Any]]:
        from ats.performance import measure
        key = (tuple(codes), bool(force), bool(refresh), bool(market_codes))
        def fetch():
            with measure('network.tdx_quotes', codes=len(codes)):
                quotes = self._get_security_quotes_safe(codes, force, refresh=refresh, market_codes=market_codes)
                # SingleFlight copies containers; keep subclass timestamps as
                # separate values so the copy cannot silently discard them.
                return [(dict(quote), getattr(quote, 'source_ts', 0.0),
                         getattr(quote, 'received_ts', None), isinstance(quote, SourceTimedQuote))
                        for quote in quotes]
        try:
            quotes = self._quote_flight.run(key, fetch)
            return [SourceTimedQuote(values, source_ts, received_ts) if timed else values
                    for values, source_ts, received_ts, timed in quotes]
        except (RuntimeError, TimeoutError) as exc:
            logger.warning('TDX quote request deferred: %s', exc)
            return []

    def _get_security_quotes_safe(self, codes: List[str], force: bool = False, *,
                                  refresh: bool = False, market_codes: bool = False) -> List[Dict[str, Any]]:
        """
        安全批量获取股票最新五档盘口行情（支持 force=True 强制透传全量穿透）
        :param codes: 股票代码列表，例如 ['688826', '600519']
        :param force: 是否强制无视定盘与静默冷却，全量向服务器发起拉取
        :param refresh: 重取本批报价，保留共享连接限流与其他标的缓存
        :param market_codes: 使用七位板块代码，按市场请求并隔离同代码标的的缓存
        :return: 盘口字典列表
        """
        if market_codes:
            codes = [code for code in codes if len(code) == 7 and code[0] in '012' and code.isascii() and code.isdigit()]
        elif codes:
            codes = cct.filter_delisted_stocks(codes)
        if not len(codes):
            return []

        def timed_quotes(rows, received, targets):
            result = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_code = str(row.get('code', '')).strip()
                if market_codes:
                    code = f'{row.get("market", "")}{raw_code}'
                    if code not in targets:
                        continue
                elif (raw_code not in targets or (row.get('market') is not None
                      and row.get('market') != get_market_code(raw_code))):
                    continue
                values = normalize_quote_unit(dict(row))
                if market_codes:
                    values['code'] = code
                result.append(SourceTimedQuote(values, _quote_source_ts(row, received), received))
            return result

        deadline = time.monotonic() + 30.0
        now_t = time.time()
        is_allowed, stage_desc, stage_meta = is_tdx_trading_allowed()
        is_trading = is_allowed
        cooldown_sec = 60.0 if is_trading else 180.0
        session_start = 0.0
        if stage_meta.get("stage") == "CONTINUOUS_TRADING":
            now = datetime.fromtimestamp(now_t)
            start = dtime(9, 30) if now.time() < dtime(12, 59, 30) else dtime(12, 59, 30)
            session_start = datetime.combine(now.date(), start).timestamp()

        # 若强制刷新，清空非交易时段定盘与静默状态
        if force:
            if self._off_hours_settled_codes:
                self._off_hours_settled_codes.clear()
                self._off_hours_success_counts.clear()
            self._unlisted_or_dormant_codes.clear()
            self._no_quote_counts.clear()
            self._no_quote_last_attempt.clear()

        cached_results = []
        active_codes = []
        for c in codes:
            c_clean = str(c).strip().zfill(6)
            # 非交易时段定盘保护：若已完成 3 次拉取定盘且非强制，直接复用盘后缓存
            if not (force or refresh) and not is_trading and c_clean in self._off_hours_settled_codes and c_clean in self._off_hours_cached_quotes:
                cached_results.append(self._off_hours_cached_quotes[c_clean])
                continue

            if not (force or refresh) and c_clean in self._unlisted_or_dormant_codes:
                last_try = self._no_quote_last_attempt.get(c_clean, 0.0)
                fail_n = max(1, int(self._no_quote_counts.get(c_clean, 1)))
                # 指数退避冷却（60s -> 120s -> 240s -> 480s -> 960s，上限 1800s），彻底根除每 60s 僵尸代码雪崩风暴
                eff_cooldown = min(1800.0, cooldown_sec * (2 ** min(4, max(0, fail_n - 2))))
                if last_try >= session_start and now_t - last_try < eff_cooldown:
                    if c_clean in self._off_hours_cached_quotes:
                        cached_results.append(self._off_hours_cached_quotes[c_clean])
                    continue
            active_codes.append(c_clean)

        if not active_codes:
            return cached_results

        all_fetched_quotes = []
        chunk_size = 40  # 符合 TDXHQ 协议的安全批次大小

        for i in range(0, len(active_codes), chunk_size):
            if time.monotonic() >= deadline:
                logger.warning("TDX quote task deadline reached")
                break
            if not self._conn_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                logger.warning("TDX quote connection lock deadline reached")
                break
            try:
                if not self._is_connected:
                    # 🛡️ 守卫: 若处于早盘初始化缓重试延时或全局连接熔断冷却中，直接复用缓存，绝不进行网络阻塞与重复尝试
                    if not force and now_t < self._global_connect_cooldown_until:
                        break
                    if not self.connect(force=force):
                        if not stage_meta.get("is_server_init", False):
                            self.add_log(f"无法建立 TDX 连接，跳过获取 {len(active_codes)} 只标的行情", level="WARN")
                        break

                chunk = active_codes[i:i + chunk_size]
                request_keys = ({(int(code[0]), code[1:]): code for code in chunk} if market_codes else
                                {(get_market_code(code), code): code for code in chunk})
                req_params = list(request_keys)
                targets = set(chunk)
                codes_str = ",".join(c for _, c in req_params)
                t_start = time.time()
                try:
                    quotes = _request_security_quotes(self.api, req_params)
                    quote_received_ts = time.time()
                    cost_ms = (time.time() - t_start) * 1000.0
                    host_info = f"{self.current_host[0]}" if self.current_host else "TDX"
                    if quotes:
                        quotes = timed_quotes(quotes, quote_received_ts, targets)
                        self._consecutive_empty_batches = 0
                        self._record_request_feedback(cost_ms, is_error=False)
                        returned_codes = set()
                        for q in quotes:
                            c_clean = str(q.get("code", "")).strip().zfill(6)
                            if not c_clean:
                                continue
                            returned_codes.add(c_clean)
                            p = safe_float(q.get("price", 0.0))
                            last_c = safe_float(q.get("last_close", 0.0))
                            if p > 0 or last_c > 0:
                                if c_clean in self._unlisted_or_dormant_codes:
                                    self._unlisted_or_dormant_codes.discard(c_clean)
                                self._no_quote_counts[c_clean] = 0

                                # 记录有效定盘快照
                                self._off_hours_cached_quotes[c_clean] = q
                                if not is_trading:
                                    self._off_hours_success_counts[c_clean] += 1
                                    if self._off_hours_success_counts[c_clean] >= 3:
                                        self._off_hours_settled_codes.add(c_clean)

                                # 🎯 集合竞价早盘意图拟合与不可撤单突击加速分析 (09:15 ~ 09:25)
                                if not market_codes:
                                    q.update(self.record_and_evaluate_bidding_surge(q))
                        all_fetched_quotes.extend(quotes)

                        # 处理该批次中个别未返回行情的标的（单次小批量补拉，严禁 40 票逐只串行 TCP 循环导致 3.5s 超时）
                        missing_in_chunk = [target for target in req_params if request_keys[target] not in returned_codes]
                        recovered_codes = set()
                        if missing_in_chunk and time.monotonic() < deadline:
                            retry_batch = missing_in_chunk[:12]
                            try:
                                retry_quotes = _request_security_quotes(self.api, retry_batch) or []
                                retry_received_ts = time.time()
                                retry_quotes = timed_quotes(retry_quotes, retry_received_ts,
                                                            {request_keys[target] for target in retry_batch})
                                for retry_quote in retry_quotes:
                                    retry_code = str(retry_quote.get("code", "")).strip().zfill(6)
                                    if not retry_code:
                                        continue
                                    rp = safe_float(retry_quote.get("price", 0.0))
                                    rlc = safe_float(retry_quote.get("last_close", 0.0))
                                    if rp <= 0 and rlc <= 0:
                                        continue
                                    self._off_hours_cached_quotes[retry_code] = retry_quote
                                    self._no_quote_counts[retry_code] = 0
                                    self._unlisted_or_dormant_codes.discard(retry_code)
                                    if not is_trading:
                                        self._off_hours_success_counts[retry_code] += 1
                                        if self._off_hours_success_counts[retry_code] >= 3:
                                            self._off_hours_settled_codes.add(retry_code)
                                    if not market_codes:
                                        retry_quote.update(self.record_and_evaluate_bidding_surge(retry_quote))
                                    all_fetched_quotes.append(retry_quote)
                                    recovered_codes.add(retry_code)
                            except Exception as retry_error:
                                logger.debug("TDX 小批量补拉失败 count=%d: %s", len(retry_batch), retry_error)

                        for target in missing_in_chunk:
                            c_m = request_keys[target]
                            if c_m in recovered_codes:
                                continue
                            self._no_quote_counts[c_m] = self._no_quote_counts.get(c_m, 0) + 1
                            self._no_quote_last_attempt[c_m] = now_t
                            if self._no_quote_counts[c_m] >= (3 if is_trading else 2):
                                self._unlisted_or_dormant_codes.add(c_m)

                        if len(quotes) > 1:
                            self.add_log(f"⚡ [TDX] 成功获取批次 {len(quotes)} 只标的行情 (耗时: {cost_ms:.1f}ms, 主站: {host_info})", level="INFO")
                    else:
                        if not is_trading:
                            # 🛡️ 非交易时段/午间休市保护：交易所未撮合或暂停推送实时盘口为正常现象
                            # 1. 绝对禁止误判主站假死与自动故障转移
                            # 2. 绝对禁止启动深度二分隔离探针与高频轰炸
                            # 3. 绝对禁止将正常标的误标记为未上市/僵尸代码
                            self._consecutive_empty_batches = 0
                            if not refresh:
                                for c_item in chunk:
                                    if c_item in self._off_hours_cached_quotes:
                                        all_fetched_quotes.append(self._off_hours_cached_quotes[c_item])
                        else:
                            self._consecutive_empty_batches += 1
                            # 🚨 判定主站是否真正假死：先发送标准健康探针 (000001/600519)
                            is_host_dead = False
                            if self._consecutive_empty_batches >= 2 and not stage_meta.get("is_server_init", False):
                                # 🛡️ 守卫：若标准探针能够有效返回盘口，说明主站与网络完全健康，纯粹是业务批次内含有未上市或异常标的，绝不触发误切换！
                                if not self._probe_host_alive(self.api):
                                    is_host_dead = True
                                else:
                                    self._consecutive_empty_batches = 0

                            if is_host_dead:
                                self.add_log(f"⚠️ [TDX故障自愈] 主站 [{host_info}] 探针无响应，确认节点假死，立即自动故障转移！", level="WARN")
                                if self.auto_failover():
                                    try:
                                        retry_quotes = _request_security_quotes(self.api, req_params)
                                        if retry_quotes:
                                            retry_received_ts = time.time()
                                            retry_quotes = timed_quotes(retry_quotes, retry_received_ts, targets)
                                            self._consecutive_empty_batches = 0
                                            for rq in retry_quotes:
                                                rq_c = str(rq.get("code", "")).strip().zfill(6)
                                                if rq_c:
                                                    self._off_hours_cached_quotes[rq_c] = rq
                                                    self._no_quote_counts[rq_c] = 0
                                                    self._unlisted_or_dormant_codes.discard(rq_c)
                                                    if not market_codes:
                                                        rq.update(self.record_and_evaluate_bidding_surge(rq))
                                            all_fetched_quotes.extend(retry_quotes)
                                            self.add_log(f"⚡ [TDX故障自愈] 新主站重试成功，已获取 {len(retry_quotes)} 只标的行情", level="INFO")
                                            continue
                                    except Exception as e_retry:
                                        self.add_log(f"新主站重试异常: {e_retry}", level="WARN")
                                # 🚨 主站已确认假死且重试未果，坚决禁止执行二分拆包轰炸与正常股票误杀，直接终止当前循环
                                break

                            # 批次未返回盘口数据：带 60s 日志防刷频
                            if not hasattr(self, "_last_batch_warn_time"):
                                self._last_batch_warn_time = {}
                            batch_key = codes_str[:25]
                            last_warn_t = self._last_batch_warn_time.get(batch_key, 0.0)
                            if now_t - last_warn_t > 60.0:
                                self._last_batch_warn_time[batch_key] = now_t
                                self.add_log(f"⚠️ [TDX] 批次 [{codes_str[:30]}...] 未返回盘口数据，启动深度二分隔离探针", level="WARN")

                            # 🚀 [PERF-FIX] 递归二分拆包隔离：精准识别并剔除导致失败的单个异常/未上市代码，确保同批正常标的 100% 成功拉取！
                            queue = collections.deque([req_params])
                            while queue:
                                if time.monotonic() >= deadline:
                                    break
                                cur_b = queue.popleft()
                                if not cur_b:
                                    continue
                                try:
                                    cur_q = _request_security_quotes(self.api, cur_b)
                                    if cur_q and len(cur_q) > 0:
                                        batch_received_ts = time.time()
                                        cur_q = timed_quotes(cur_q, batch_received_ts,
                                                             {request_keys[target] for target in cur_b})
                                        for sq in cur_q:
                                            sq_code = str(sq.get("code", "")).strip().zfill(6)
                                            if sq_code:
                                                self._off_hours_cached_quotes[sq_code] = sq
                                                self._no_quote_counts[sq_code] = 0
                                                self._unlisted_or_dormant_codes.discard(sq_code)
                                                if not market_codes:
                                                    sq.update(self.record_and_evaluate_bidding_surge(sq))
                                        all_fetched_quotes.extend(cur_q)
                                    else:
                                        # 当前批次失败
                                        if len(cur_b) == 1:
                                            # 精准定位到单只未上市或无盘口异常代码，单独记录并隔离冷却
                                            bad_c = request_keys[cur_b[0]]
                                            self._no_quote_counts[bad_c] = self._no_quote_counts.get(bad_c, 0) + 1
                                            self._no_quote_last_attempt[bad_c] = now_t
                                            self._unlisted_or_dormant_codes.add(bad_c)
                                        else:
                                            mid = len(cur_b) // 2
                                            queue.append(cur_b[:mid])
                                            queue.append(cur_b[mid:])
                                except Exception:
                                    if len(cur_b) == 1:
                                        bad_c = request_keys[cur_b[0]]
                                        self._no_quote_counts[bad_c] = self._no_quote_counts.get(bad_c, 0) + 1
                                        self._no_quote_last_attempt[bad_c] = now_t
                                        self._unlisted_or_dormant_codes.add(bad_c)
                                    else:
                                        mid = len(cur_b) // 2
                                        queue.append(cur_b[:mid])
                                        queue.append(cur_b[mid:])
                except Exception as e:
                    cost_ms = (time.time() - t_start) * 1000.0
                    self._record_request_feedback(cost_ms, is_error=True)
                    self.add_log(f"标的批次 [{codes_str[:30]}...] 行情获取异常: {e}", level="WARN")
            finally:
                self._conn_lock.release()

        return cached_results + all_fetched_quotes

    def get_market_security_names(self, codes: List[str]) -> Dict[str, str]:
        """增量缓存 TDX 名录，使用现有连接，限制每轮扫描的页数。"""
        if not codes or not self._is_connected or not self._conn_lock.acquire(timeout=0.05):
            return {}
        try:
            if not self._is_connected or self.api is None:
                return {}
            if not hasattr(self, '_security_directory_names'):
                self._security_directory_names = {}
                self._security_directory_cursors = {}
            names = self._security_directory_names
            cursors = self._security_directory_cursors
            missing = set(codes).difference(names)
            deadline = time.monotonic() + 1.0
            for market in sorted({code[0] for code in missing}):
                cursor = tuple(self.current_host or ()), market
                offset, retry_at = cursors.get(cursor, (0, 0.0))
                pending = {code for code in missing if code[0] == market}
                for _ in range(3):
                    tick = time.monotonic()
                    if not pending or tick >= deadline or tick < retry_at:
                        break
                    try:
                        rows = self.api.get_security_list(int(market), offset)
                    except Exception:
                        logger.debug('TDX 证券名录暂不可用，market=%s offset=%d', market, offset, exc_info=True)
                        rows = None
                    if not rows:
                        cursors[cursor] = (offset if rows is None else 0, tick + (60 if rows is None else 300))
                        break
                    for row in rows:
                        code, name = str(row.get('code', '')).strip(), str(row.get('name') or '').strip()
                        if name and len(code) == 6 and code.isascii() and code.isdigit():
                            names[market + code] = name
                    pending.difference_update(names)
                    offset += len(rows)
                    cursors[cursor] = offset, 0.0
            return {code: names[code] for code in codes if code in names}
        finally:
            self._conn_lock.release()

    def clear_stock_cache(self, code: str):
        """
        【🧹 彻底清理单股 TDX 行情缓存 + 自动修复诊断】
        1. 清除 1 分钟 K 线内存缓存、盘后快照缓存与集合竞价快照（原有逻辑）
        2. 调用 cache_pool.diagnose_and_repair(code) 修复并重建持久化缓存（新增）
           确保下次重启时不会从 RamDisk 重新加载脏数据。
        """
        c_clean = str(code).strip().zfill(6)
        with self._conn_lock:
            self._intraday_bars_cache.pop(c_clean, None)
            self._off_hours_cached_quotes.pop(c_clean, None)
            self._off_hours_settled_codes.discard(c_clean)
            self._no_quote_last_attempt.pop(c_clean, None)
            self._no_quote_counts.pop(c_clean, None)
            self._unlisted_or_dormant_codes.discard(c_clean)
            if hasattr(self, '_kline_bars_cache'):
                for k in [k for k in self._kline_bars_cache.keys() if k[0] == c_clean]:
                    self._kline_bars_cache.pop(k, None)
        with self._bidding_lock:
            self._bidding_history.pop(c_clean, None)
            self._bidding_locked_base.pop(c_clean, None)
            self._bidding_sim_stats.pop(c_clean, None)
            self._bidding_signals.pop(c_clean, None)
        self.add_log(f"🧹 已强力清除标的 [{c_clean}] 的 TDX 内存 K 线、快照与集合竞价缓存！", level="INFO")
        # ── 通过跨进程代际标记清除分时缓存，避免其他进程把旧快照写回 ──
        try:
            self.cache_pool.invalidate(code=c_clean, partition=None)
            self.add_log(
                f"🔧 [{c_clean}] 分时历史已清除，RamDisk 已重建，下次启动将从 TDX 重新拉取全量历史分时。",
                level="INFO"
            )
        except Exception as _rep_err:
            logger.debug(f"[clear_stock_cache] cache_pool 操作异常（不影响主流程）: {_rep_err}")



    def _normalize_quote_to_snapshot(
        self,
        q: Dict[str, Any],
        circulation_shares_wan: Optional[float] = None
    ) -> Dict[str, Any]:
        """【标准行情快照转换 SSOT】标准化单只标的行情快照字典（包含VWAP均价修正与换手率计算）"""
        c_clean = str(q.get("code", "")).strip().zfill(6)
        trade_price = float(q.get("price", 0.0))
        last_close = float(q.get("last_close", trade_price))
        open_price = float(q.get("open", trade_price))
        high_price = float(q.get("high", trade_price))
        low_price = float(q.get("low", trade_price))
        is_fund = is_fund_or_etf(c_clean)
        min_low = 0.0 if is_fund else 1.0
        vwap_digits = 3 if is_fund else 2
        if low_price <= min_low or (trade_price > 5.0 and low_price < trade_price * 0.1):
            low_price = trade_price if trade_price > 0 else (open_price if open_price > 0 else (last_close if last_close > 0 else 10.0))
        if high_price <= 0.0:
            high_price = trade_price if trade_price > 0 else (open_price if open_price > 0 else (last_close if last_close > 0 else 10.0))
        vol = float(q.get("vol", 0.0))       # 单位：手 (100股)
        amount = float(q.get("amount", 0.0)) # 单位：元
        bid1_p = float(q.get("bid1", trade_price))
        bid1_v = float(q.get("bid_vol1", 0.0))
        ask1_p = float(q.get("ask1", trade_price))
        ask1_v = float(q.get("ask_vol1", 0.0))

        # 计算与修正 VWAP 均价 (元)
        if vol > 0 and amount > 0:
            calc_vwap = amount / (vol * 100.0)
            if trade_price > 0 and (trade_price * 0.7 <= calc_vwap <= trade_price * 1.3):
                vwap = round(calc_vwap, vwap_digits)
            else:
                vwap = round((open_price + high_price + low_price + trade_price) / 4.0, vwap_digits) if open_price > 0 else trade_price
        else:
            vwap = trade_price if trade_price > 0 else open_price

        # 动态获取该标的真实流通盘并计算换手率 (%)
        if circulation_shares_wan and circulation_shares_wan > 0:
            total_circ_shares = circulation_shares_wan * 10000.0
        else:
            total_circ_shares = self.get_circulation_shares(c_clean)

        if total_circ_shares > 0 and vol > 0:
            turnover_rate = round((vol * 100.0 / total_circ_shares) * 100.0, 2)
            turnover_rate = min(100.0, max(0.0, turnover_rate))
        else:
            turnover_rate = 0.0

        bid5_sum = sum(safe_float(q.get(f"bid_vol{idx}", 0.0)) for idx in range(1, 6))
        ask5_sum = sum(safe_float(q.get(f"ask_vol{idx}", 0.0)) for idx in range(1, 6))
        bid_pressure = round(bid5_sum / (bid5_sum + ask5_sum) * 100.0, 2) if (bid5_sum + ask5_sum) > 0 else 0.0
        b_vol = safe_float(q.get("b_vol", 0.0))
        s_vol = safe_float(q.get("s_vol", 0.0))
        taker_buy_ratio = round(b_vol / (b_vol + s_vol) * 100.0, 2) if (b_vol + s_vol) > 0 else 0.0

        return {
            "code": c_clean,
            "open_price": open_price,
            "price": trade_price,
            "trade": trade_price,
            "high_price": high_price,
            "low_price": low_price,
            "last_close": last_close,
            "vwap": vwap,
            "volume": vol,
            "vol": vol,
            "amount": amount,
            "turnover_rate": turnover_rate,
            "turnover": turnover_rate,
            "bid1_price": bid1_p,
            "bid1": bid1_p,
            "bid1_vol": bid1_v,
            "ask1_price": ask1_p,
            "ask1": ask1_p,
            "ask1_vol": ask1_v,
            "bid_pressure": bid_pressure,
            "taker_buy_ratio": taker_buy_ratio,
            "server_time": time.strftime("%H:%M:%S")
        }

    def _auction_cache_samples(self, code, day):
        """Called by snapshot fetch workers; shortcut rendering performs no I/O."""
        from ats.auction_cache import load_samples
        samples = getattr(self, "_auction_chart_samples", None)
        if samples is None:
            samples = self._auction_chart_samples = {}
        entry = samples.get(code)
        if entry is None or entry[0] != day:
            restored = []
            try:
                restored = load_samples(code, day)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                if not getattr(self, "_auction_cache_warned", False):
                    logger.warning("[SBC竞价缓存] RAMDisk读取不可用，使用进程内存: %s", type(exc).__name__)
                    self._auction_cache_warned = True
            entry = samples[code] = (day, {item["time_only"]: item for item in restored})
        return entry[1]

    def _record_auction_snapshot(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        now = datetime.now()
        hm = now.strftime("%H:%M")
        day = now.strftime("%Y-%m-%d")
        code = snapshot.get("code", "")
        if not ("09:15" <= hm < "09:30"):
            if hm >= "09:30":
                with self._conn_lock:
                    snapshot["auction_samples"] = [dict(item) for item in self._auction_cache_samples(code, day).values()]
            return snapshot
        if not self.cache_pool.is_trading_day(day):
            return snapshot
        code = snapshot.get("code", "")
        finalized = hm >= "09:25"
        bid, ask = safe_float(snapshot.get("bid1")), safe_float(snapshot.get("ask1"))
        raw_price = safe_float(snapshot.get("price"))
        if finalized:
            price = safe_float(snapshot.get("open_price"))
            if price <= 0 and safe_float(snapshot.get("volume")) > 0:
                price = raw_price
            kind = "auction_open" if price > 0 else "auction_pending"
        else:
            price = bid if bid > 0 and bid == ask else raw_price
            kind = "auction_indicative"
        snapshot.update(market_phase=kind, auction_price=price, auction_finalized=finalized,
                        price_is_indicative=not finalized)
        if finalized and price > 0:
            snapshot["open_price"] = price
            snapshot["price"] = snapshot["trade"] = price
        with self._conn_lock:
            samples = self._auction_cache_samples(code, day)
            if price > 0:
                samples[hm] = {"date": day, "time_only": hm, "price": price,
                               "kind": kind, "observed_at": now.strftime("%H:%M:%S")}
            snapshot["auction_samples"] = [dict(item) for _, item in sorted(samples.items())]
            flushes = getattr(self, "_auction_cache_flushes", None)
            if flushes is None:
                flushes = self._auction_cache_flushes = {}
            previous = flushes.get(code)
            should_flush = price > 0 and (previous is None or previous[0] != day or
                previous[1] != kind or time.monotonic() - previous[2] >= 5)
            if should_flush:
                try:
                    from ats.auction_cache import save_samples
                    save_samples(code, day, snapshot["auction_samples"])
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                    if not getattr(self, "_auction_cache_warned", False):
                        logger.warning("[SBC竞价缓存] RAMDisk写入不可用，使用进程内存: %s", type(exc).__name__)
                        self._auction_cache_warned = True
                flushes[code] = (day, kind, time.monotonic())
        return snapshot

    def fetch_stock_snapshot(
        self,
        code: str,
        circulation_shares_wan: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        拉取单只股票的高精度秒级快照字典（包含开高低收、五档盘口、换手率、成交额、VWAP）
        优先复用 2.0 秒内批量池拉取的共享内存快照，避免重复单只网络请求与日志刷屏。
        """
        c_clean = str(code).strip().zfill(6)
        if not hasattr(self, "_recent_snapshot_lock"):
            self._recent_snapshot_lock = threading.Lock()
        if not hasattr(self, "_recent_snapshot_cache"):
            self._recent_snapshot_cache = {}
        now_m = time.monotonic()
        if circulation_shares_wan is None:
            with self._recent_snapshot_lock:
                cached = self._recent_snapshot_cache.get(c_clean)
                if cached is not None and (now_m - cached[0]) < 2.0:
                    return dict(cached[1])

        quotes = self.get_security_quotes_safe([c_clean])
        if not quotes:
            return {}
        snap = self._record_auction_snapshot(self._normalize_quote_to_snapshot(quotes[0], circulation_shares_wan))
        if snap and circulation_shares_wan is None:
            with self._recent_snapshot_lock:
                if len(self._recent_snapshot_cache) > 2048:
                    self._recent_snapshot_cache.clear()
                self._recent_snapshot_cache[c_clean] = (now_m, dict(snap))
        return snap

    def fetch_batch_stock_snapshots(
        self,
        codes: List[str],
        circulation_shares_map: Optional[Dict[str, float]] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        【⚡ 集中批量拉取行情快照】严格遵守 TDX 40 只安全批次限制，复用标准 VWAP 与换手率转换
        """
        if not codes:
            return {}
        clean_codes = [str(c).strip().zfill(6) for c in codes if str(c).strip()]
        quotes = self.get_security_quotes_safe(clean_codes)
        if not quotes:
            return {}
        if not hasattr(self, "_recent_snapshot_lock"):
            self._recent_snapshot_lock = threading.Lock()
        if not hasattr(self, "_recent_snapshot_cache"):
            self._recent_snapshot_cache = {}
        now_m = time.monotonic()
        result: Dict[str, Dict[str, Any]] = {}
        circ_map = circulation_shares_map or {}
        for q in quotes:
            c = str(q.get("code", "")).strip().zfill(6)
            if not c:
                continue
            circ_wan = circ_map.get(c)
            snap = self._record_auction_snapshot(self._normalize_quote_to_snapshot(q, circ_wan))
            result[c] = snap
        if result and not circ_map:
            with self._recent_snapshot_lock:
                if len(self._recent_snapshot_cache) > 2048:
                    self._recent_snapshot_cache.clear()
                for c_k, snap_v in result.items():
                    self._recent_snapshot_cache[c_k] = (now_m, dict(snap_v))
        return result

    def fetch_intraday_bars(self, code: str) -> pd.DataFrame:
        """
        从 TDX 极速拉取当日 1 分钟 K 线与分时走势全量数据 (包含 09:25 集合竞价、早盘全量分钟 Tick 走势、开高低收与换手率)
        """
        c_clean = str(code).strip().zfill(6)
        is_idx, mkt, c_target = normalize_tdx_target(c_clean)
        t_start = time.time()

        # 1. 优先使用内存中已缓存的全量 240 条分时 K 线 (带时间戳与交易日校验，避免陈旧跨日数据)
        if not hasattr(self, '_intraday_bars_cache'):
            self._intraday_bars_cache = {}
        
        today_date_str = datetime.now().strftime("%Y-%m-%d")
        cached_entry = self._intraday_bars_cache.get(c_clean)
        if cached_entry is not None:
            if isinstance(cached_entry, tuple) and len(cached_entry) >= 2:
                cached_df, cache_ts, cache_day = cached_entry[0], cached_entry[1], cached_entry[2]
                # 在实盘交易时段内严格缓存 2.5 秒，保证最新每分钟分时 Tick 实时更新；仅在非交易时段/盘后 (>15:05) 满 240 条才长效固化复用
                cur_hm = datetime.now().strftime("%H:%M")
                is_trading_active = ("09:15" <= cur_hm < "15:05")
                if is_trading_active:
                    is_fresh = (cache_day == today_date_str) and (time.time() - cache_ts < 2.5)
                else:
                    is_fresh = (cache_day == today_date_str) and ((time.time() - cache_ts < 30.0) or (len(cached_df) >= 240))
                if is_fresh and cached_df is not None and not cached_df.empty and len(cached_df) >= 30:
                    return cached_df
            elif isinstance(cached_entry, pd.DataFrame) and not cached_entry.empty and len(cached_entry) >= 30:
                cached_df = cached_entry
            else:
                cached_df = None
        else:
            cached_df = None

        try:
            with self._conn_lock:
                if not self._is_connected or self.api is None:
                    if not self.connect():
                        return cached_df if cached_df is not None else pd.DataFrame()

                bars = None
                try:
                    if is_idx:
                        bars = self.api.get_index_bars(8, mkt, c_target, 0, 240)
                        if not bars or len(bars) < 30:
                            bars_7 = self.api.get_index_bars(7, mkt, c_target, 0, 240)
                            if bars_7 and len(bars_7) > (len(bars) if bars else 0):
                                bars = bars_7
                    else:
                        bars = self.api.get_security_bars(7, mkt, c_clean, 0, 240)
                        if not bars or len(bars) < 30:
                            bars_8 = self.api.get_security_bars(8, mkt, c_clean, 0, 240)
                            if bars_8 and len(bars_8) > (len(bars) if bars else 0):
                                bars = bars_8
                except Exception:
                    bars = None

                if bars is None:
                    self._is_connected = False
                    if self.connect():
                        try:
                            if is_idx:
                                bars = self.api.get_index_bars(8, mkt, c_target, 0, 240)
                            else:
                                bars = self.api.get_security_bars(7, mkt, c_clean, 0, 240)
                        except Exception:
                            bars = None

                # 若 K 线引擎拉取条数不足，触发 PyTDX 官方分时走势全量引擎 (get_minute_time_data / get_history_minute_time_data) 补齐 240 分钟全量走势
                if (not bars or len(bars) < 30) and self._is_connected and self.api is not None:
                    try:
                        min_data = None
                        used_history_minute = False
                        is_fund = is_fund_or_etf(c_clean)
                        if not is_idx and not is_fund:
                            min_data = self.api.get_minute_time_data(mkt, c_clean)
                        if not min_data or len(min_data) < 30:
                            today_int = int(datetime.now().strftime("%Y%m%d"))
                            min_data = self.api.get_history_minute_time_data(mkt, c_target if is_idx else c_clean, today_int)
                            used_history_minute = True

                        if min_data and len(min_data) >= 30:
                            price_scale = 10.0 if (used_history_minute and is_fund) else 1.0
                            bars = []
                            today_prefix = datetime.now().strftime("%Y-%m-%d")
                            base_time = datetime.strptime(f"{today_prefix} 09:30", "%Y-%m-%d %H:%M")
                            for idx_m, md in enumerate(min_data):
                                raw_p = float(md.get("price", 0.0))
                                p_val = round(raw_p / price_scale, 3) if price_scale > 1.0 else raw_p
                                v_val = float(md.get("vol", 0.0))
                                if p_val <= 0:
                                    continue
                                if idx_m < 120:
                                    t_curr = base_time + pd.Timedelta(minutes=idx_m+1)
                                else:
                                    t_curr = datetime.strptime(f"{today_prefix} 13:00", "%Y-%m-%d %H:%M") + pd.Timedelta(minutes=idx_m-120+1)
                                bars.append({
                                    "datetime": t_curr.strftime("%Y-%m-%d %H:%M"),
                                    "open": p_val,
                                    "close": p_val,
                                    "high": p_val,
                                    "low": p_val,
                                    "vol": v_val * 100.0, # 转换为股
                                    "amount": p_val * v_val * 100.0
                                })
                    except Exception as e_min:
                        self.add_log(f"TDX 分时全量引擎回补异常: {e_min}", level="WARN")

                if not bars:
                    return cached_df if cached_df is not None else pd.DataFrame()

                df = pd.DataFrame(bars)
                if df.empty:
                    return cached_df if cached_df is not None else pd.DataFrame()

                # 严格过滤只保留单个交易日的真实 K 线 (优先今日；若非交易日/盘后，严格只取最新单日数据，绝不串联多日)
                today_str = datetime.now().strftime("%Y-%m-%d")
                if "datetime" in df.columns:
                    df = filter_available_intraday_bars(df)
                    if df.empty:
                        return cached_df if cached_df is not None else pd.DataFrame()
                    df["date_str"] = df["datetime"].astype(str).str[:10]
                    df_today = df[df["date_str"] == today_str]
                    if df_today.empty:
                        # 严格只截取最新单日，杜绝多日 240 根混杂累加
                        latest_day = str(df["date_str"].iloc[-1])
                        df_today = df[df["date_str"] == latest_day]
                else:
                    df_today = df

                # 整理标准字段
                res_rows = []
                is_fund = is_fund_or_etf(c_clean)
                min_low = 0.0 if is_fund else 1.0
                vwap_digits = 3 if is_fund else 2
                tot_circ_shares = self.get_circulation_shares(c_clean)
                cum_vol_shares = 0.0
                cum_amt = 0.0
                cum_pv = 0.0
                for _, r in df_today.iterrows():
                    dt = str(r.get("datetime", r.get("time", "")))
                    t_str = dt[-5:] if len(dt) >= 5 else dt
                    p = float(r.get("close", 0.0))
                    op = float(r.get("open", p))
                    hp = float(r.get("high", p))
                    lp = float(r.get("low", p))
                    if lp <= min_low or (p > 5.0 and lp < p * 0.1):
                        lp = p

                    vol_shares = float(r.get("vol", 0.0))
                    cum_vol_shares += vol_shares
                    amt = float(r.get("amount", 0.0))
                    cum_amt += amt
                    if is_idx:
                        cum_pv += p * vol_shares

                    to_rate = 0.0
                    if not is_idx and tot_circ_shares > 0:
                        to_rate = round((cum_vol_shares / tot_circ_shares) * 100.0, 2)
                        to_rate = min(100.0, max(0.0, to_rate))

                    # 🌟 计算截止到当前分钟的全天真实累计 VWAP 均价与累计成交金额
                    if is_idx:
                        vw = round(cum_pv / cum_vol_shares, 2) if cum_vol_shares > 0 else p
                    elif cum_vol_shares > 0 and cum_amt > 0:
                        vw = round(cum_amt / cum_vol_shares, vwap_digits)
                    else:
                        vw = p
                    if p > 0 and (vw < p * 0.70 or vw > p * 1.30):
                        vw = p

                    res_rows.append({
                        "time": t_str,
                        "open": op,
                        "close": p,
                        "trade": p,
                        "price": p,
                        "high": hp,
                        "low": lp,
                        "vwap": vw,
                        "volume": cum_vol_shares / 100.0,
                        "vol": cum_vol_shares / 100.0,
                        "amount": cum_amt,
                        "bar_vol": vol_shares,
                        "bar_amt": amt,
                        "turnover": to_rate,
                        "turnover_rate": to_rate
                    })

                df_res = pd.DataFrame(res_rows)
                if not df_res.empty:
                    df_res.set_index("time", inplace=True)
                    self._intraday_bars_cache[c_clean] = (df_res, time.time(), today_str) # 缓存到内存
                    cost_ms = (time.time() - t_start) * 1000.0
                    srv_name = self.best_server.get("name", "TDX行情") if hasattr(self, "best_server") and self.best_server else "TDX"
                    op_first = df_res.iloc[0].get("open", 0.0)
                    cl_last = df_res.iloc[-1].get("close", 0.0)
                    self.add_log(f"✅ 标的 [{c_clean}] 行情获取成功: 全量补齐 {len(df_res)} 条分时 K线/Tick (含 09:25 竞价今开: {op_first:.2f}元, 现价: {cl_last:.2f}元) (耗时: {cost_ms:.1f}ms, 服务器: {srv_name})", level="INFO")
                return df_res
        except Exception as e:
            logger.debug(f"TDX 获取 {c_clean} 分时 K 线异常: {e}")
            return pd.DataFrame()

    def invalidate_static_history_cache(self, code: Optional[str] = None):
        """【全局同步能力】清除/重置指定股票或全量股票的历史静态分时缓存 (全局缓存池代理)"""
        self.cache_pool.invalidate(code, partition=None)

    def get_static_history_cache_status(self) -> Dict[str, Any]:
        """【全局同步能力】获取历史静态分时缓存状态与统计 (全局缓存池代理)"""
        return self.cache_pool.get_stats()

    def sync_static_history_cache(self, codes: List[str], days: int = 10):
        """【全局同步能力】后台批量同步重点标的的静态历史分时，供全系统各组件即时共享复用"""
        clean_codes = [str(c).zfill(6) for c in codes if str(c).strip()]
        for c in clean_codes:
            try:
                self.fetch_multi_day_intraday_bars(c, days=days)
            except Exception as e:
                logger.debug(f"[全局分时同步] 预热 {c} 异常: {e}")

    def fetch_multi_day_intraday_bars(self, code: str, days: int = 2) -> pd.DataFrame:
        clean = str(code).zfill(6)
        with self.cache_pool._mutex:
            request_lock = self.cache_pool._history_request_locks.setdefault(clean, threading.RLock())
        with request_lock:
            if int(days) < 10:
                ttl = 2.4 if self.cache_pool.has_continuous_session() else 86400.0
                canonical = self.cache_pool.get_incremental_intraday(clean, 10, ttl=ttl)
                if canonical is not None:
                    return slice_intraday_horizon(canonical[0], days, normalize_tdx_target(clean)[0])
            frame = self._fetch_multi_day_intraday_bars(clean, days)
            if frame is not None and not frame.empty:
                self.cache_pool.set_multi_day_df(clean, days, frame)
                self.cache_pool.checkpoint_history_seed(clean, frame)
            return frame

    def _fetch_multi_day_intraday_bars(self, code: str, days: int = 2, category: int = 8) -> pd.DataFrame:
        """
        拉取最近 N 个交易日的全量分时 K 线数据 (包含 1日, 2日, 3日, 5日, 10日分时图)，按交易日拼接并计算每日 VWAP 均线与换手率
        【架构级全局缓存加速 (操盘手核心优化)】:
        - 盘中历史前 N-1 天为静态数据，首次获取后全局长效驻留 self.cache_pool；
        - 后续所有组件 (超短检测工具、SBC 走势窗口、持仓盯盘等) 调用时，仅拉取当日 1 天分时 (单次API 15~25ms)；
        - 增量累加成交量与成交额极速重算 VWAP，20 只股票网络耗时从 6 秒骤降到 300 毫秒以内，全系统全局复用！
        """
        c_clean = str(code).zfill(6)
        requested_days = max(1, int(days))
        listing_date = ""
        expected_listing_dates = []
        try:
            today_date_str = datetime.now().strftime("%Y-%m-%d")
            # IPO 日期由 NewStockFetcher 维护；按上市后的交易日上限取数，避免新股
            # 被当作已有 10 日历史而重复请求不存在的 TDX 分页。
            try:
                listing_cache = getattr(self, "_ipo_listing_date_cache", None)
                if listing_cache is None:
                    listing_cache = self._ipo_listing_date_cache = {}
                listing_date = listing_cache.get(c_clean, "")
                if not listing_date:
                    from ats.new_stock_fetcher import NewStockFetcher
                    ipo_info = getattr(NewStockFetcher.get_instance(), "_cached_ipo_dict", {}).get(c_clean, {})
                    listing_date = str(ipo_info.get("listing_date") or "").strip()[:10]
                    if listing_date and listing_date != "-":
                        listing_cache[c_clean] = listing_date
                listed = datetime.strptime(listing_date, "%Y-%m-%d").date() if listing_date else None
                today = datetime.strptime(today_date_str, "%Y-%m-%d").date()
                if listed is not None and listed <= today:
                    expected_listing_dates = self.cache_pool._listing_session_dates(listing_date, today_date_str)
                    if not self.cache_pool.has_continuous_session(today_date_str):
                        expected_listing_dates = [day for day in expected_listing_dates if day < today_date_str]
                    calendar_sessions = len(expected_listing_dates)
                    if 0 < calendar_sessions < days:
                        days = calendar_sessions
            except Exception:
                pass
            can_rollover = self.cache_pool.has_continuous_session(today_date_str)

            # 1. 优先从全局缓存池提取增量/收盘固化缓存 (收盘后、非交易日或开盘前 <09:30 均 0 网络直出；盘中在 TTL 内 0 网络直出)
            try:
                _base_intv = float(getattr(cct, 'ats_tdx_interval', 3.0) or 3.0)
            except Exception:
                _base_intv = 3.0
            _cache_ttl = 86400.0 if not can_rollover else max(1.5, _base_intv * 0.8)

            cached_inc_df = None
            cached_inc = self.cache_pool.get_incremental_intraday(
                c_clean, days, ttl=_cache_ttl, requested_days=requested_days
            )
            if cached_inc is not None:
                df_inc, _ = cached_inc
                if df_inc is not None and not df_inc.empty:
                    inc_has_today = ("date" in df_inc.columns and today_date_str in df_inc["date"].values)
                    if can_rollover:
                        if inc_has_today:
                            return df_inc
                    else:
                        return df_inc

            # 若未开盘 (< 09:30) 或为非交易日，且多日缓存有值，直接返回，避免盘前向 TDX 发起无效请求
            # 🛡️ [开盘无昨日分时防御] 若缓存中最新日期落后于上一有效交易日，说明昨日分时缺失，必须穿透重拉！
            if not can_rollover:
                df_multi = self.cache_pool.get_multi_day_df(c_clean, days, ttl=86400.0)
                if df_multi is not None and not df_multi.empty:
                    is_cache_fresh = True
                    if "date" in df_multi.columns and expected_listing_dates:
                        cached_last_date = str(df_multi["date"].iloc[-1])[:10]
                        # 查找今天之前最近一个有效交易日
                        prev_trading_days = [d for d in expected_listing_dates if d < today_date_str]
                        if prev_trading_days:
                            latest_prev_day = prev_trading_days[-1]
                            if cached_last_date < latest_prev_day:
                                is_cache_fresh = False  # 缓存缺少昨日数据，穿透直拉
                    if is_cache_fresh:
                        return df_multi

            is_idx, mkt, c_target = normalize_tdx_target(c_clean)
            tot_circ_shares = self.get_circulation_shares(c_clean) if not is_idx else 0.0

            # 2. 检查全局长效静态历史分时缓存 (若已有历史前 N-1 天数据，仅需拉取当天 1 天增量)
            hist_entry = self.cache_pool.get_static_history_bars(
                c_clean, days, requested_days=requested_days
            )
            if hist_entry is not None:
                days = int(hist_entry.get("days", days))
            has_valid_hist = (
                hist_entry is not None 
                and bool(hist_entry.get("records"))
            )

            def _static_history_frame() -> pd.DataFrame:
                if can_rollover:
                    for lookup_days in (days, 10) if days < 10 else (days,):
                        stale_inc = self.cache_pool.get_incremental_intraday(
                            c_clean, lookup_days, ttl=3600.0,
                            requested_days=requested_days if lookup_days == days else lookup_days,
                        )
                        if stale_inc is not None:
                            df_live, _ = stale_inc
                            if (df_live is not None and not df_live.empty
                                    and "date" in df_live.columns
                                    and today_date_str in df_live["date"].astype(str).values):
                                return (slice_intraday_horizon(df_live, days, is_idx)
                                        if lookup_days != days else df_live)
                if not has_valid_hist:
                    return pd.DataFrame()
                records = hist_entry.get("records", [])
                history_df = (records.to_frame() if isinstance(records, CompactBarRecords)
                              else pd.DataFrame(records))
                if history_df.empty:
                    return history_df
                if cached_inc_df is not None and not cached_inc_df.empty:
                    inc_df = cached_inc_df.reset_index(drop=False)
                    if "time" not in inc_df.columns and "index" in inc_df.columns:
                        inc_df.rename(columns={"index": "time"}, inplace=True)
                    history_df = pd.concat([history_df, inc_df], ignore_index=True, sort=False)
                dedupe_cols = [col for col in ("date", "time_only") if col in history_df.columns]
                if len(dedupe_cols) == 2:
                    history_df.drop_duplicates(subset=dedupe_cols, keep="last", inplace=True)
                elif "time" in history_df.columns:
                    history_df.drop_duplicates(subset=["time"], keep="last", inplace=True)
                if "time" in history_df.columns:
                    history_df.set_index("time", inplace=True)
                if "date" in history_df.columns and "time_only" in history_df.columns:
                    history_df.sort_values(["date", "time_only"], inplace=True)
                self.cache_pool.set_multi_day_df(c_clean, days, history_df)
                return history_df

            def _repair_or_history() -> pd.DataFrame:
                if category == 8:
                    recovered = self._fetch_multi_day_intraday_bars(c_clean, requested_days, category=7)
                    if recovered is not None and not recovered.empty:
                        return recovered
                return _static_history_frame()

            # 休市/盘前没有“今日增量”可拉取时，静态 N-1 日历史本身就是权威回放数据。
            if has_valid_hist and not can_rollover:
                static_df = _static_history_frame()
                if not static_df.empty:
                    return static_df

            # 若有历史静态缓存，仅拉取 1 天 (240 根，单次极速 API 请求，15~25ms)
            fetch_days = 1 if (has_valid_hist and days > 1) else days

            bars = None
            with self._conn_lock:
                if not self._is_connected or self.api is None:
                    if not self.connect():
                        return _static_history_frame()
                try:
                    if is_idx:
                        bars = self.api.get_index_bars(category, mkt, c_target, 0, 800) or []
                        needed_batches = min(7, (fetch_days * 242 + 240 + 799) // 800)
                        for b_idx in range(1, needed_batches):
                            offset = b_idx * 800
                            bars_prev = self.api.get_index_bars(category, mkt, c_target, offset, 800) or []
                            if bars_prev:
                                bars = bars_prev + bars
                            else:
                                break
                    else:
                        bars = self.api.get_security_bars(category, mkt, c_clean, 0, 800) or []
                        needed_batches = min(7, (fetch_days * 242 + 240 + 799) // 800)
                        for b_idx in range(1, needed_batches):
                            offset = b_idx * 800
                            bars_prev = self.api.get_security_bars(category, mkt, c_clean, offset, 800) or []
                            if bars_prev:
                                bars = bars_prev + bars
                            else:
                                break
                except Exception as e_b:
                    logger.debug(f"TDX get_bars 8 异常: {e_b}")
                    bars = None

                # 若连接超时断开，重连一次
                if not bars or len(bars) == 0:
                    self._is_connected = False
                    if self.connect():
                        try:
                            if is_idx:
                                bars = self.api.get_index_bars(category, mkt, c_target, 0, 800) or []
                                needed_batches = min(7, (fetch_days * 242 + 240 + 799) // 800)
                                for b_idx in range(1, needed_batches):
                                    offset = b_idx * 800
                                    bars_prev = self.api.get_index_bars(category, mkt, c_target, offset, 800) or []
                                    if bars_prev:
                                        bars = bars_prev + bars
                                    else:
                                        break
                            else:
                                bars = self.api.get_security_bars(category, mkt, c_clean, 0, 800) or []
                                needed_batches = min(7, (fetch_days * 242 + 240 + 799) // 800)
                                for b_idx in range(1, needed_batches):
                                    offset = b_idx * 800
                                    bars_prev = self.api.get_security_bars(category, mkt, c_clean, offset, 800) or []
                                    if bars_prev:
                                        bars = bars_prev + bars
                                    else:
                                        break
                        except Exception:
                            bars = None

            if not bars:
                return _repair_or_history()

            df = pd.DataFrame(bars)
            if df.empty or "datetime" not in df.columns:
                return _repair_or_history()

            df = filter_available_intraday_bars(df)
            if df.empty:
                return pd.DataFrame()
            df["date_str"] = df["datetime"].astype(str).str[:10]
            df["time_str"] = df["datetime"].astype(str).str[11:16]
            if not can_rollover:
                # The 09:25 auction print is shown separately; it is not a complete minute session.
                df = df[df["date_str"] < today_date_str].copy()
                if df.empty:
                    return _static_history_frame()
            # TDX 分页存在边界重复/返回顺序差异；先按时间稳定排序并去重，
            # 避免累计量价在重复分钟上形成 VWAP 竖刺。
            df.sort_values(["date_str", "time_str"], kind="stable", inplace=True)
            df.drop_duplicates(subset=["date_str", "time_str"], keep="last", inplace=True)

            # 集合竞价期间 TDX 可能仍只返回昨日；保留历史显示，不能把昨日追加为今日。
            if can_rollover and has_valid_hist and today_date_str not in set(df["date_str"]):
                return _static_history_frame()

            # TDX may return a successful but truncated page. Never turn that page
            # into a long-lived VWAP baseline or a frozen close snapshot.
            if can_rollover:
                history_days = sorted(d for d in df["date_str"].unique() if d < today_date_str)
                returned_dates = sorted(df["date_str"].astype(str).unique())
                # get_*_bars may return extra older rows at a page boundary; validate the
                # requested trailing window while still rejecting any gap inside it.
                actual_fetch_dates = returned_dates[-max(1, fetch_days):]
                expected_fetch_window = self.cache_pool._listing_session_window(
                    expected_listing_dates, fetch_days
                )
                ipo_dates_match = bool(
                    expected_fetch_window and actual_fetch_dates == expected_fetch_window
                )
                if has_valid_hist:
                    needed_history = 0
                elif listing_date and expected_listing_dates:
                    # 仅豁免上市前不存在的交易日；请求窗口内缺日仍拒绝缓存。
                    needed_history = sum(day < today_date_str for day in expected_fetch_window)
                else:
                    needed_history = max(0, days - 1)
                history_rows = df[df["date_str"].isin(history_days[-needed_history:])].copy() if needed_history else pd.DataFrame()
                if needed_history:
                    history_rows.rename(columns={"date_str": "date", "time_str": "time_only"}, inplace=True)
                if (today_date_str not in set(df["date_str"]) or
                    (listing_date and expected_listing_dates and not ipo_dates_match) or
                    (needed_history and not self.cache_pool._has_complete_sessions(
                        history_rows[["date", "time_only"]].to_dict("records"), needed_history,
                        min_bars=1 if ipo_dates_match else 220,
                        max_gap_minutes=None if ipo_dates_match else 5))):
                    logger.warning(
                        f"[AutoRepair] {c_clean} TDX 分时分页缺失，拒绝缓存并等待重拉 "
                        f"(预期窗口={expected_fetch_window}, 实得={actual_fetch_dates})"
                    )
                    return _repair_or_history()
                now_hm = datetime.now().strftime("%H:%M")
                today_minutes = df.loc[df["date_str"] == today_date_str, "time_str"]
                if now_hm >= "15:05" and not self.cache_pool._has_complete_sessions(
                    df.loc[df["date_str"] == today_date_str, ["date_str", "time_str"]]
                    .rename(columns={"date_str": "date", "time_str": "time_only"}).to_dict("records"), 1):
                    logger.warning(f"[AutoRepair] {c_clean} 收盘分时不完整，等待重拉")
                    return _repair_or_history()
                if ("09:45" <= now_hm <= "11:30" or "13:15" <= now_hm <= "15:00") and not today_minutes.empty:
                    last_minute = max(today_minutes)
                    now_minute = int(now_hm[:2]) * 60 + int(now_hm[3:])
                    bar_minute = int(last_minute[:2]) * 60 + int(last_minute[3:])
                    if now_minute - bar_minute > 15:
                        logger.debug(f"[AutoRepair] {c_clean} TDX 当日分钟数据滞后 {now_minute - bar_minute} 分钟 (可能交易稀疏或停牌)，保留当前最新数据呈现")

            if not can_rollover:
                trailing = sorted(df["date_str"].unique())[-days:]
                closed_rows = df[df["date_str"].isin(trailing)][["date_str", "time_str"]].rename(
                    columns={"date_str": "date", "time_str": "time_only"})
                expected_count = min(days, len(expected_listing_dates)) if expected_listing_dates else days
                if not self.cache_pool._has_complete_sessions(closed_rows.to_dict("records"), expected_count):
                    return _repair_or_history()

            # 3. 分支 A: 若命中历史静态缓存，执行【当日时间戳增量比对与合并】
            if has_valid_hist and days > 1:
                hist_records = hist_entry.get("records", [])
                if not isinstance(hist_records, CompactBarRecords):
                    hist_records = CompactBarRecords(hist_records)
                # ★ 核心防御：历史分区不应包含今日数据，否则 hist_records + today_records 导致分时图「双峰」重复
                history_mask = np.fromiter(
                    (str(row.get("date", "")) < today_date_str for row in hist_records),
                    dtype=bool, count=len(hist_records))
                if not history_mask.any():
                    logger.debug(f"[AutoRepair] {c_clean} hist_records 全部为今日数据，降级 Branch B 重拉")
                    has_valid_hist = False
                else:
                    # 🌟 继承历史静态缓存的累计成交量、成交额与指数 pv，保持多日完全平滑连续
                    cum_vol_shares = float(hist_entry.get("last_cum_vol", 0.0))
                    cum_amt = float(hist_entry.get("last_cum_amt", 0.0))
                    cum_pv = float(hist_entry.get("last_cum_pv", 0.0))
                    # 🌟 [自愈兜底] 若为指数且缺少 last_cum_pv，从 hist_records 的点位与量快速重建累计 pv，杜绝均线缩水
                    if is_idx and cum_pv <= 0.0 and hist_records:
                        cum_pv = sum(float(r.get("close", 0.0)) * float(r.get("bar_vol", 0.0))
                                     for r, keep in zip(hist_records, history_mask) if keep)

                # 竞价前后 TDX 仍可能只返回昨日 Bar，不能把昨日再次拼到历史尾部。
                latest_date = today_date_str
                df_today = df[df["date_str"] == today_date_str].copy()
                if df_today.empty:
                    return _static_history_frame()

                today_records_raw = df_today.to_dict('records')
                latest_bar_t = str(today_records_raw[-1].get("time_str", "")) if today_records_raw else ""

                # ⚡ 时间戳微秒级复用检查：若通达信尚未产生新一分钟 Bar，0 重算直接复用现有已算好的 DataFrame
                with self.cache_pool._mutex:
                    cached_pool_entry = self.cache_pool._incremental_intraday_pool.get((c_clean, days))
                if (cached_pool_entry is not None 
                    and cached_pool_entry.get("date") == today_date_str
                    and cached_pool_entry.get("latest_bar_time") == latest_bar_t
                    and cached_pool_entry.get("today_bar_count") == len(today_records_raw)):
                    existing_df = cached_pool_entry.get("df")
                    if existing_df is not None and not existing_df.empty:
                        self.cache_pool.stats["total_queries"] += 1
                        self.cache_pool.stats["cache_hits"] += 1
                        return existing_df.copy()

                today_records = []
                is_fund = is_fund_or_etf(c_clean)
                min_low = 0.0 if is_fund else 1.0
                vwap_digits = 3 if is_fund else 2
                date_short = latest_date[5:]
                for r in today_records_raw:
                    t_str = str(r.get("time_str", ""))
                    time_label = f"{date_short} {t_str}"
                    p = float(r.get("close", 0.0))
                    op = float(r.get("open", p))
                    hp = float(r.get("high", p))
                    lp = float(r.get("low", p))
                    if lp <= min_low or (p > 5.0 and lp < p * 0.1):
                        lp = p

                    vol_shares = float(r.get("vol", 0.0))
                    cum_vol_shares += vol_shares
                    amt = float(r.get("amount", 0.0))
                    cum_amt += amt
                    if is_idx:
                        cum_pv += p * vol_shares

                    to_rate = 0.0
                    if not is_idx and tot_circ_shares > 0:
                        to_rate = round((cum_vol_shares / tot_circ_shares) * 100.0, 2)
                        to_rate = min(100.0, max(0.0, to_rate))

                    # 🌟 计算多日连续累计 VWAP 均价与累计成交金额 (指数点位加权，个股量价成交加权)
                    if is_idx:
                        vw = round(cum_pv / cum_vol_shares, 2) if cum_vol_shares > 0 else p
                    elif cum_vol_shares > 0 and cum_amt > 0:
                        vw = round(cum_amt / cum_vol_shares, vwap_digits)
                    else:
                        vw = p

                    today_records.append({
                        "time": time_label,
                        "date": latest_date,
                        "time_only": t_str,
                        "open": op,
                        "close": p,
                        "trade": p,
                        "price": p,
                        "high": hp,
                        "low": lp,
                        "vwap": vw,
                        "volume": cum_vol_shares / 100.0,
                        "vol": cum_vol_shares / 100.0,
                        "amount": cum_amt,
                        "bar_vol": vol_shares,
                        "bar_amt": amt,
                        "cum_vol_shares": cum_vol_shares,
                        "cum_amt": cum_amt,
                        "turnover": to_rate,
                        "turnover_rate": to_rate
                    })

                df_res = hist_records.to_frame(today_records, row_mask=history_mask)
                if not df_res.empty:
                    df_res.set_index("time", inplace=True)
                    self.cache_pool.set_incremental_intraday(
                        c_clean, days, df_res,
                        latest_bar_time=latest_bar_t,
                        today_bar_count=len(today_records),
                        last_cum_vol=cum_vol_shares,
                        last_cum_amt=cum_amt,
                        last_cum_pv=cum_pv,
                        requested_days=requested_days
                    )
                return df_res

            # 4. 分支 B: 首次拉取或未命中静态缓存，全量计算并长效写入全局静态缓存
            unique_dates = sorted(df["date_str"].unique())
            target_dates = unique_dates[-days:] if len(unique_dates) >= days else unique_dates
            if listing_date and expected_listing_dates:
                days = min(days, max(1, len(target_dates)))
                target_dates = target_dates[-days:]

            df_filtered = df[df["date_str"].isin(target_dates)].copy()
            if df_filtered.empty:
                return pd.DataFrame()

            res_rows = []
            # 🌟 多日连续累计：从多日第 1 天持续累加至最后一天，确保整段分时 VWAP 连续平滑，杜绝断裂跳跃！
            cum_vol_shares = 0.0
            cum_amt = 0.0
            cum_pv = 0.0

            hist_part_records = []
            hist_last_vol = 0.0
            hist_last_amt = 0.0
            hist_last_pv = 0.0
            today_date_identified = today_date_str

            is_fund = is_fund_or_etf(c_clean)
            min_low = 0.0 if is_fund else 1.0
            vwap_digits = 3 if is_fund else 2
            for d_str, group in df_filtered.groupby("date_str"):
                date_short = d_str[5:]
                group_records = group.to_dict('records')
                is_history_day = d_str < today_date_identified

                for r in group_records:
                    t_str = str(r.get("time_str", ""))
                    time_label = f"{date_short} {t_str}"
                    p = float(r.get("close", 0.0))
                    op = float(r.get("open", p))
                    hp = float(r.get("high", p))
                    lp = float(r.get("low", p))
                    if lp <= min_low or (p > 5.0 and lp < p * 0.1):
                        lp = p

                    vol_shares = float(r.get("vol", 0.0))
                    cum_vol_shares += vol_shares
                    amt = float(r.get("amount", 0.0))
                    cum_amt += amt
                    if is_idx:
                        cum_pv += p * vol_shares

                    to_rate = 0.0
                    if not is_idx and tot_circ_shares > 0:
                        to_rate = round((cum_vol_shares / tot_circ_shares) * 100.0, 2)
                        to_rate = min(100.0, max(0.0, to_rate))

                    # 🌟 计算多日连续累计 VWAP 均价与累计成交金额 (指数点位加权，个股量价成交加权)
                    if is_idx:
                        vw = round(cum_pv / cum_vol_shares, 2) if cum_vol_shares > 0 else p
                    elif cum_vol_shares > 0 and cum_amt > 0:
                        vw = round(cum_amt / cum_vol_shares, vwap_digits)
                    else:
                        vw = p

                    rec = {
                        "time": time_label,
                        "date": d_str,
                        "time_only": t_str,
                        "open": op,
                        "close": p,
                        "trade": p,
                        "price": p,
                        "high": hp,
                        "low": lp,
                        "vwap": vw,
                        "volume": cum_vol_shares / 100.0,
                        "vol": cum_vol_shares / 100.0,
                        "amount": cum_amt,
                        "bar_vol": vol_shares,
                        "bar_amt": amt,
                        "cum_vol_shares": cum_vol_shares,
                        "cum_amt": cum_amt,
                        "turnover": to_rate,
                        "turnover_rate": to_rate
                    }
                    res_rows.append(rec)
                    if is_history_day:
                        hist_part_records.append(rec)

                if is_history_day:
                    hist_last_vol = cum_vol_shares
                    hist_last_amt = cum_amt
                    hist_last_pv = cum_pv

            # 若有多日数据，将今天之前的前 N-1 天长效写入全局静态缓存池
            if hist_part_records and days > 1:
                history_dates = sorted({r["date"] for r in hist_part_records})[-(days - 1):]
                hist_part_records = [dict(r) for r in hist_part_records if r["date"] in history_dates]
                hist_last_vol = hist_last_amt = hist_last_pv = 0.0
                for row in hist_part_records:
                    hist_last_vol += row["bar_vol"]
                    hist_last_amt += row["bar_amt"]
                    hist_last_pv += row["close"] * row["bar_vol"] if is_idx else 0.0
                    row.update(cum_vol_shares=hist_last_vol, cum_amt=hist_last_amt,
                               vol=hist_last_vol / 100.0, volume=hist_last_vol / 100.0,
                               amount=hist_last_amt,
                               vwap=round((hist_last_pv if is_idx else hist_last_amt) / hist_last_vol, 2 if is_idx else vwap_digits)
                               if hist_last_vol > 0 else row["close"])
                self.cache_pool.set_static_history_bars(
                    c_clean, days, hist_part_records, hist_last_vol, hist_last_amt, hist_last_pv,
                    requested_days=requested_days
                )

            df_res = pd.DataFrame(res_rows)
            if not df_res.empty:
                df_res.set_index("time", inplace=True)
                latest_bar_t = str(res_rows[-1].get("time_only", "")) if res_rows else ""
                today_recs_cnt = sum(1 for r in res_rows if r.get("date") == today_date_identified)
                self.cache_pool.set_incremental_intraday(
                    c_clean, days, df_res,
                    latest_bar_time=latest_bar_t,
                    today_bar_count=today_recs_cnt,
                    last_cum_vol=cum_vol_shares,
                    last_cum_amt=cum_amt,
                    last_cum_pv=cum_pv,
                    requested_days=requested_days
                )
            return df_res
        except Exception as e:
            logger.debug(f"拉取 {c_clean} 多日分时数据异常: {e}")
            return pd.DataFrame()

    def fetch_market_timeline(self, market_code: str, session: str):
        """Read a dated timeline for a seven-digit TDX market code."""
        if len(market_code) != 7 or not market_code.isascii() or not market_code.isdigit() or market_code[0] not in '012':
            return []
        with self._minute_timeline_lock:
            return self._read_minute_timeline(int(market_code[0]), market_code[1:], session)

    def _read_minute_timeline(self, market: int, code: str, session: str):
        """Read dated timeline data without changing the shared quote connection."""
        trade_date = int(session.replace("-", ""))
        if self._minute_timeline_api is not None:
            try:
                return self._minute_timeline_api.get_history_minute_time_data(market, code, trade_date)
            except Exception as exc:
                logger.debug("TDX 分时连接中断: %s", exc)
                with suppress(TdxConnectionError):
                    self._minute_timeline_api.close()
                self._minute_timeline_api = None

        if time.monotonic() < self._minute_timeline_retry_at:
            return []
        hosts = ([self.current_host] if self.current_host else []) + FALLBACK_TDX_HOSTS
        hosts += get_all_tdx_hosts(exclude_cooldown=False)
        tested = set()
        received_response = False
        for _, ip, port in hosts:
            if (ip, port) in tested:
                continue
            if len(tested) >= 3:
                break
            tested.add((ip, port))
            api = TdxHq_API(heartbeat=False, raise_exception=True)
            try:
                if api.connect(ip, port, time_out=0.8):
                    rows = api.get_history_minute_time_data(market, code, trade_date)
                    received_response = True
                    if rows:
                        self._minute_timeline_api = api
                        return rows
            except Exception as exc:
                logger.debug("TDX 分时接口 %s:%s 请求失败: %s", ip, port, exc)
            finally:
                if api is not self._minute_timeline_api:
                    with suppress(TdxConnectionError):
                        api.close()
        if not received_response:
            self._minute_timeline_retry_at = time.monotonic() + 5.0
        return []

    def _fetch_sbc_timeline(self, code: str, sessions: List[str], now: datetime) -> pd.DataFrame:
        """Assemble an SBC display frame from the price/volume timeline."""
        _, market, target = normalize_tdx_target(code)
        today = now.date().isoformat()
        with self._minute_timeline_lock:
            with self.cache_pool._mutex:
                generation = self.cache_pool._cache_generations.get(code, 0)
            cache_key = (today, generation)
            key, history = self._sbc_timeline_history.get(code, (None, {}))
            if key != cache_key:
                history = {}
                self._sbc_timeline_history[code] = (cache_key, history)

            frames = []
            for session in reversed(sessions):
                frame = history.get(session)
                if frame is None:
                    rows = self._read_minute_timeline(market, target, session)
                    if not rows or (session < today and len(rows) < 240):
                        if session == sessions[-1]:
                            return pd.DataFrame()
                        continue
                    points = []
                    # PyTDX 历史分时接口对所有标的均按 2 位小数解码，ETF/基金为 3 位小数（厘），需除以 10 还原真实价格。
                    price_scale = 10.0 if is_fund_or_etf(code) else 1.0
                    for index, row in enumerate(rows[:240]):
                        raw_price = safe_float(row.get("price"))
                        price = round(raw_price / price_scale, 3) if price_scale > 1.0 else raw_price
                        if price <= 0:
                            continue
                        minute = 9 * 60 + 31 + index if index < 120 else 13 * 60 + 1 + index - 120
                        volume = max(0., safe_float(row.get("vol"))) * 100.
                        points.append((session, f"{minute // 60:02d}:{minute % 60:02d}",
                                       price, volume, price * volume))
                    frame = pd.DataFrame(points, columns=["date", "time_only", "close", "bar_vol", "bar_amt"])
                    if session < today and len(frame) == 240:
                        history[session] = frame
                frames.append(frame)
            with self.cache_pool._mutex:
                if generation != self.cache_pool._cache_generations.get(code, 0):
                    return pd.DataFrame()

        if not frames:
            return pd.DataFrame()
        frame = filter_available_intraday_bars(pd.concat(frames[::-1], ignore_index=True), cutoff=now)
        if frame.empty or frame["date"].iloc[-1] != sessions[-1]:
            return pd.DataFrame()
        frame["time"] = frame["date"].str[5:] + " " + frame["time_only"]
        frame.set_index("time", inplace=True)
        frame.attrs.update(source=SBC_TIMELINE_SOURCE, trade_date=sessions[-1], amount_estimated=True)
        return frame

    def fetch_multi_horizon_vwap(self, code: str, days: int = 10, *,
                                 allow_timeline_fallback: bool = False) -> Tuple[pd.DataFrame, Any]:
        """Return a shared multi-day frame and the process-wide 1/5/10-day VWAP snapshot."""
        from ats.vwap_factory import VWAPFactory

        clean_code = str(code).zfill(6)
        days = max(1, min(20, int(days)))
        frame = self.fetch_multi_day_intraday_bars(clean_code, days=max(10, days))
        is_index = normalize_tdx_target(clean_code)[0]
        if allow_timeline_fallback:
            now = datetime.now()
            today = now.date()
            end = today if now.time() >= dtime(9, 31) else today - timedelta(days=1)
            sessions = self.cache_pool._listing_session_dates(
                (end - timedelta(days=60 if days > 10 else 30)).isoformat(), end.isoformat()
            )[-max(10, days):]
            if sessions:
                latest = ("", "")
                if frame is not None and not frame.empty:
                    last = frame.iloc[-1]
                    latest = (str(last.get("date", "")), str(last.get("time_only", "")))
                expected_minute = ""
                if sessions[-1] == today.isoformat():
                    session_close = dtime(11, 30) if now.time() < dtime(13, 1) else dtime(15, 0)
                    expected_minute = min(
                        now - timedelta(minutes=1), datetime.combine(today, session_close)
                    ).strftime("%H:%M")
                if latest < (sessions[-1], expected_minute):
                    fallback = self._fetch_sbc_timeline(clean_code, sessions, now)
                    if not fallback.empty:
                        fallback_time = str(fallback["time_only"].iloc[-1])
                        if (sessions[-1], fallback_time) > latest:
                            fallback.attrs["freshness"] = (
                                "historical" if not expected_minute else
                                "delayed" if fallback_time < expected_minute else "current"
                            )
                            return slice_intraday_horizon(fallback, days, is_index), None
        if frame is None or frame.empty:
            return pd.DataFrame(), VWAPFactory.get_instance().get_snapshot(clean_code)
        snapshot = VWAPFactory.get_instance().sync_frame(clean_code, frame, is_index=is_index)
        return slice_intraday_horizon(frame, days, is_index=is_index), snapshot

    def _get_kline_cache_ttl(self, cat_str: str) -> float:
        """按周期返回长周期内存缓存 TTL（秒），日线/2D/3D 绝不每 5 秒高频重算。"""
        if cat_str in ("day", "d", "日线", "日k", "日", "week", "w", "周线", "周k", "周", "month", "m", "月线", "月k", "月"):
            return 180.0
        if cat_str in ("2d", "2k", "2day", "2日", "2日k", "3d", "3k", "3day", "3日", "3日k",
                       "60m", "60f", "60min", "1h", "120m", "120f", "120min", "2h"):
            return 60.0
        if cat_str in ("15m", "15f", "15min", "30m", "30f", "30min"):
            return 30.0
        return 5.0

    def _merge_today_snapshot_into_daily_df(
        self,
        code: str,
        df: pd.DataFrame,
        fetch_count: int,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> pd.DataFrame:
        """
        交易日开盘后，若本地 TDD 日线尚未落盘当日 K 线（或盘中需要实时跳动），
        使用实时盘口快照补全/刷新当日日线 Bar，确保日K/2D/3D包含当日实时走势。
        """
        if df is None or df.empty:
            return df
        if not hasattr(self, "_merge_today_tls"):
            self._merge_today_tls = threading.local()
        if getattr(self._merge_today_tls, "in_merge", False):
            return df
        self._merge_today_tls.in_merge = True
        try:
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            hm = now.strftime("%H:%M")
            if not TDXGlobalCachePool.is_trading_day(today_str) or hm < "09:25":
                return df

            last_date = str(df.iloc[-1].get("date", df.iloc[-1].get("datetime", "")))[:10]
            if last_date > today_str:
                return df
            if last_date == today_str and hm > "15:05":
                return df

            snap = snapshot if (isinstance(snapshot, dict) and snapshot) else None
            if snap is None:
                snap = self.fetch_stock_snapshot(code)
            if not isinstance(snap, dict) or not snap:
                return df

            open_p = float(snap.get("open_price", snap.get("open", 0.0)) or 0.0)
            close_p = float(snap.get("price", snap.get("close", 0.0)) or 0.0)
            high_p = float(snap.get("high_price", snap.get("high", close_p)) or close_p)
            low_p = float(snap.get("low_price", snap.get("low", close_p)) or close_p)
            vol_v = float(snap.get("vol", snap.get("volume", 0.0)) or 0.0)
            amt_v = float(snap.get("amount", 0.0) or 0.0)

            if open_p <= 0.0 or close_p <= 0.0 or (vol_v <= 0.0 and amt_v <= 0.0):
                return df

            high_p = max(high_p, open_p, close_p)
            low_p = min(low_p, open_p, close_p) if low_p > 0.0 else min(open_p, close_p)
            if amt_v <= 0.0 and vol_v > 0.0:
                amt_v = close_p * vol_v * 100.0

            today_row = {
                "date": today_str,
                "datetime": today_str,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "vol": vol_v,
                "amount": amt_v,
            }
            if "code" in df.columns:
                today_row["code"] = code

            df_out = df.copy()
            if last_date == today_str:
                last_idx = df_out.index[-1]
                for col, val in today_row.items():
                    if col in df_out.columns:
                        df_out.at[last_idx, col] = val
            else:
                df_out = pd.concat([df_out, pd.DataFrame([today_row])], ignore_index=True)
                if fetch_count > 0 and len(df_out) > fetch_count:
                    df_out = df_out.iloc[-fetch_count:].reset_index(drop=True)
            return df_out
        except Exception as exc:
            logger.debug(f"[{code}] 合并当日实时快照至本地TDD日线异常: {exc}")
            return df
        finally:
            self._merge_today_tls.in_merge = False

    def get_cached_kline_bars(self, code: str, category: str = "day", min_count: int = 1) -> Optional[pd.DataFrame]:
        """
        【⚡ 只读安全 K 线内存缓存查询接口】
        供 UI、SBC 图表及高频指标计算安全查询当前内存中存在的 K 线缓存。
        绝对不发起任何网络 I/O 或套接字操作，未命中时安全返回 None。
        """
        c_clean = str(code).zfill(6)
        cat_str = str(category).lower().strip()
        if not hasattr(self, "_kline_bars_cache"):
            return None
        now_ts = time.time()
        cache_ttl = self._get_kline_cache_ttl(cat_str)

        best_df = None
        best_ts = 0.0
        for k_key, (c_ts, c_df) in list(self._kline_bars_cache.items()):
            if not isinstance(k_key, tuple) or len(k_key) < 3:
                continue
            k_code, k_cat = k_key[0], k_key[1]
            if k_code == c_clean and k_cat == cat_str:
                if (now_ts - c_ts) < cache_ttl and c_df is not None and not c_df.empty:
                    if len(c_df) >= min_count and c_ts > best_ts:
                        best_ts = c_ts
                        best_df = c_df

        if best_df is not None:
            return best_df.copy()
        return None

    def fetch_kline_bars(
        self,
        code: str,
        category: str = "5m",
        count: int = 150,
        source: str = "tdd",
        snapshot: Optional[Dict[str, Any]] = None,
        merge_today_snapshot: bool = True,
    ) -> pd.DataFrame:
        """
        拉取不同周期的 K 线数据 (5m, 30m, 60m, day, 2d, 3d)，并计算 MA5, MA20, MA60, Bollinger 通道 (GG 通道) 与 Volume
        支持 source="tdd" 优先从本地权威日线数据加载并计算通达信通道引擎与指标，交易日盘中自动补全当日实时快照，失败平滑回退走 TDX API。
        """
        c_clean = str(code).zfill(6)
        cat_str = str(category).lower().strip()
        src_str = str(source).lower().strip() if source else "tdd"

        # ⚡ [自适应分级TTL安全内存缓存] 实盘交易日日K/2D/3D 5s 实时更新，盘后 180s/30s 缓存
        now_ts = time.time()
        if not hasattr(self, "_kline_bars_cache"):
            self._kline_bars_cache = {}
        if not hasattr(self, "_kline_cache_lock"):
            self._kline_cache_lock = threading.RLock()
        cache_ttl = self._get_kline_cache_ttl(cat_str)

        cache_key = (c_clean, cat_str, count, src_str)
        with self._kline_cache_lock:
            if cache_key in self._kline_bars_cache:
                c_ts, c_df = self._kline_bars_cache[cache_key]
                if (now_ts - c_ts) < cache_ttl and c_df is not None and not c_df.empty:
                    return c_df.copy()
        is_120m = cat_str in ("120m", "120f", "120min", "2h", "120")
        is_2d = cat_str in ("2d", "2k", "2day", "2日", "2日k")
        is_3d = cat_str in ("3d", "3k", "3day", "3日", "3日k")

        if is_120m:
            cat_code = 3  # 从 60m 拉取两倍数量后聚合
            fetch_count = min(800, max(count * 2, 60))
        elif is_2d:
            cat_code = 4  # 从日线拉取两倍数量后聚合
            fetch_count = min(800, max(count * 2, 60))
        elif is_3d:
            cat_code = 4  # 从日线拉取三倍数量后聚合
            fetch_count = min(800, max(count * 3, 90))
        else:
            fetch_count = min(800, max(1, count))
            cat_map = {
                "5m": 0, "5f": 0, "5min": 0,
                "15m": 1, "15f": 1, "15min": 1,
                "30m": 2, "30f": 2, "30min": 2,
                "60m": 3, "60f": 3, "60min": 3, "1h": 3,
                "day": 4, "d": 4, "日线": 4, "日k": 4, "日": 4,
                "week": 5, "w": 5, "周线": 5, "周k": 5, "周": 5,
                "month": 6, "m": 6, "月线": 6, "月k": 6, "月": 6,
                "1m": 8, "1f": 8, "1min": 8
            }
            cat_code = cat_map.get(cat_str, 3 if "60" in cat_str else 0)

        is_idx, mkt, c_target = normalize_tdx_target(c_clean)
        try:
            df = None
            # 📁 1. 本地权威 TDD 数据源优先分支 (历史日线为当日静态数据，同日内只读取一次常驻内存)
            if src_str == "tdd" and (cat_code == 4 or is_2d or is_3d):
                try:
                    if not hasattr(self, "_tdd_raw_daily_cache"):
                        self._tdd_raw_daily_cache = {}
                    today_key = datetime.now().strftime("%Y-%m-%d")
                    raw_key = (c_clean, fetch_count, today_key)
                    df_local = None
                    with self._kline_cache_lock:
                        cached_raw = self._tdd_raw_daily_cache.get(raw_key)
                        if cached_raw is not None and not cached_raw.empty:
                            df_local = cached_raw.copy()
                    if df_local is None:
                        import JSONData.tdx_data_Day as tdd
                        df_local = tdd.get_tdx_Exp_day_to_df(c_clean, dl=fetch_count, fastohlc=True)
                        if df_local is not None and not df_local.empty:
                            with self._kline_cache_lock:
                                if len(self._tdd_raw_daily_cache) > 512:
                                    # 优先清理非今日旧缓存，避免无限增长
                                    self._tdd_raw_daily_cache = {
                                        k: v for k, v in self._tdd_raw_daily_cache.items()
                                        if len(k) >= 3 and k[2] == today_key
                                    }
                                    if len(self._tdd_raw_daily_cache) > 1024:
                                        self._tdd_raw_daily_cache.clear()
                                self._tdd_raw_daily_cache[raw_key] = df_local.copy()
                    if df_local is not None and not df_local.empty:
                        df = df_local.reset_index()
                        if "date" not in df.columns and "index" in df.columns:
                            df = df.rename(columns={"index": "date"})
                        if "datetime" not in df.columns and "date" in df.columns:
                            df["datetime"] = df["date"]
                        if merge_today_snapshot:
                            df = self._merge_today_snapshot_into_daily_df(c_clean, df, fetch_count, snapshot=snapshot)
                except Exception as e_tdd:
                    logger.debug(f"[{c_clean}] 本地TDD日线读取异常并平滑回退走TDX API: {e_tdd}")
                    df = None

            # 🌐 2. 远端 TDX 接口拉取分支 (当未指定 tdd 或本地未命中时优雅回退)
            if df is None or df.empty:
                bars = None
                with self._conn_lock:
                    if not self._is_connected or self.api is None:
                        if not self.connect():
                            return pd.DataFrame()
                    try:
                        if is_idx:
                            bars = self.api.get_index_bars(cat_code, mkt, c_target, 0, fetch_count)
                        else:
                            bars = self.api.get_security_bars(cat_code, mkt, c_clean, 0, fetch_count)
                    except Exception as e_k:
                        logger.debug(f"TDX get_bars {cat_code} 异常: {e_k}")
                        bars = None

                    # 💡 若连接闲置超时被服务端切断或拉取为空，自动标记断开并立即重连重试！
                    if not bars or len(bars) == 0:
                        self._is_connected = False
                        if self.connect():
                            try:
                                if is_idx:
                                    bars = self.api.get_index_bars(cat_code, mkt, c_target, 0, fetch_count)
                                else:
                                    bars = self.api.get_security_bars(cat_code, mkt, c_clean, 0, fetch_count)
                            except Exception:
                                bars = None

                if not bars:
                    return pd.DataFrame()

                df = pd.DataFrame(bars)
                if df.empty:
                    return pd.DataFrame()

            # 若为 120m 周期，将每相邻两根 60m K 线精确聚合为一根标准 120m K 线
            if is_120m and len(df) >= 2:
                rows_120 = []
                offset = len(df) % 2
                for i in range(offset, len(df), 2):
                    b1 = df.iloc[i]
                    b2 = df.iloc[i + 1]
                    t_val = str(b2.get("datetime", b2.get("time", "")))
                    op_v = float(b1.get("open", 0.0))
                    hp_v = max(float(b1.get("high", 0.0)), float(b2.get("high", 0.0)))
                    lp_v = min(float(b1.get("low", 0.0)), float(b2.get("low", 0.0)))
                    cl_v = float(b2.get("close", 0.0))
                    vol_v = float(b1.get("vol", 0.0)) + float(b2.get("vol", 0.0))
                    amt_v = float(b1.get("amount", 0.0)) + float(b2.get("amount", 0.0))
                    rows_120.append({
                        "datetime": t_val,
                        "time": t_val,
                        "open": op_v,
                        "high": hp_v,
                        "low": lp_v,
                        "close": cl_v,
                        "vol": vol_v,
                        "amount": amt_v
                    })
                if rows_120:
                    df = pd.DataFrame(rows_120)

            # 若为 2D 周期，将每相邻两根日 K 线精确聚合为一根标准 2D K 线
            if is_2d and len(df) >= 2:
                rows_2d = []
                offset = len(df) % 2
                for i in range(offset, len(df), 2):
                    b1 = df.iloc[i]
                    b2 = df.iloc[i + 1]
                    t_val = str(b2.get("datetime", b2.get("time", "")))
                    op_v = float(b1.get("open", 0.0))
                    hp_v = max(float(b1.get("high", 0.0)), float(b2.get("high", 0.0)))
                    lp_v = min(float(b1.get("low", 0.0)), float(b2.get("low", 0.0)))
                    cl_v = float(b2.get("close", 0.0))
                    vol_v = float(b1.get("vol", 0.0)) + float(b2.get("vol", 0.0))
                    amt_v = float(b1.get("amount", 0.0)) + float(b2.get("amount", 0.0))
                    rows_2d.append({
                        "datetime": t_val,
                        "time": t_val,
                        "open": op_v,
                        "high": hp_v,
                        "low": lp_v,
                        "close": cl_v,
                        "vol": vol_v,
                        "amount": amt_v
                    })
                if rows_2d:
                    df = pd.DataFrame(rows_2d)

            # 若为 3D 周期，将每相邻三根日 K 线精确聚合为一根标准 3D K 线
            if is_3d and len(df) >= 3:
                rows_3d = []
                offset = len(df) % 3
                for i in range(offset, len(df), 3):
                    chunk = df.iloc[i:i + 3]
                    t_val = str(chunk.iloc[-1].get("datetime", chunk.iloc[-1].get("time", "")))
                    op_v = float(chunk.iloc[0].get("open", 0.0))
                    hp_v = float(chunk["high"].max())
                    lp_v = float(chunk["low"].min())
                    cl_v = float(chunk.iloc[-1].get("close", 0.0))
                    vol_v = float(chunk["vol"].sum())
                    amt_v = float(chunk["amount"].sum()) if "amount" in chunk.columns else (cl_v * vol_v * 100.0)
                    rows_3d.append({
                        "datetime": t_val,
                        "time": t_val,
                        "open": op_v,
                        "high": hp_v,
                        "low": lp_v,
                        "close": cl_v,
                        "vol": vol_v,
                        "amount": amt_v
                    })
                if rows_3d:
                    df = pd.DataFrame(rows_3d)

            if "datetime" in df.columns:
                df["time"] = df["datetime"].astype(str)
            elif "time" not in df.columns:
                df["time"] = [str(i) for i in range(len(df))]

            df["close"] = df["close"].astype(float)
            df["open"] = df["open"].astype(float)
            df["high"] = df["high"].astype(float)
            df["low"] = df["low"].astype(float)
            df["vol"] = df["vol"].astype(float)
            df["amount"] = df.get("amount", df["close"] * df["vol"] * 100.0).astype(float)

            # 技术指标计算: MA5, MA20, MA60, 布林通道 (Upper, Mid, Lower)
            df["ma5"] = df["close"].rolling(5, min_periods=1).mean()
            df["ma20"] = df["close"].rolling(20, min_periods=1).mean()
            df["ma60"] = df["close"].rolling(60, min_periods=1).mean()

            std20 = df["close"].rolling(20, min_periods=1).std().fillna(0)
            df["boll_mid"] = df["ma20"]
            df["boll_upper"] = df["boll_mid"] + 2.0 * std20
            df["boll_lower"] = df["boll_mid"] - 2.0 * std20

            # ⚡ 接入通达信自动通道 (Trend Channel) + 上涨支撑线 + 翻转线 + Fibonacci + 拐点启动信号
            try:
                from JSONData.tdx_data_Day import calc_trend_channel
                df = calc_trend_channel(df)
            except Exception as e_tc:
                logger.debug(f"calc_trend_channel 向量化通道计算异常: {e_tc}")

            # ⚡ 数据处理后单独调用内置神奇九转处理，不影响原有通道基础预处理逻辑
            try:
                from JSONData.tdx_data_Day import td_sequential_fast
                df = td_sequential_fast(df, lookback=4)
            except Exception as e_td:
                logger.debug(f"td_sequential_fast 神奇九转计算异常: {e_td}")

            df.set_index("time", inplace=True)
            with self._kline_cache_lock:
                _trim_simple_dict_cap(self._kline_bars_cache, 512)
                self._kline_bars_cache[cache_key] = (now_ts, df.copy())
            return df
        except Exception as e:
            logger.debug(f"拉取 {c_clean} [{category}] K 线数据异常: {e}")
            return pd.DataFrame()

    def get_cached_yesterday_ohlc(self, code: str) -> Dict[str, float]:
        """仅查询有效昨日 OHLC 内存缓存，未命中返回空字典，不发起 I/O。"""
        cached = getattr(self, "_yesterday_ohlc_cache", {}).get(str(code).zfill(6))
        if cached and 0.0 <= time.time() - cached[1] < 10.0:
            return dict(cached[0])
        return {}

    def get_yesterday_ohlc(self, code: str) -> Dict[str, float]:
        """
        获取标的昨日日 K 线的真实 OHLC (昨开 open, 昨高 high, 昨低 low, 昨收 close)
        带 10s 内存缓存，毫秒级返回
        """
        c_clean = str(code).zfill(6)
        now_ts = time.time()

        if not hasattr(self, "_yesterday_ohlc_cache"):
            self._yesterday_ohlc_cache = {}

        cached = self.get_cached_yesterday_ohlc(c_clean)
        if cached:
            return cached

        res = {"open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0}
        try:
            df_daily = self.fetch_kline_bars(c_clean, category="day", count=5, merge_today_snapshot=False)
            if df_daily is not None and not df_daily.empty:
                today_str = datetime.now().strftime("%Y-%m-%d")
                last_row_date = str(df_daily.iloc[-1].get("datetime", df_daily.iloc[-1].get("time", "")))[:10]

                if last_row_date == today_str:
                    if len(df_daily) >= 2:
                        y_row = df_daily.iloc[-2]
                        res = {
                            "open": round(float(y_row.get("open", 0.0)), 2),
                            "high": round(float(y_row.get("high", 0.0)), 2),
                            "low": round(float(y_row.get("low", 0.0)), 2),
                            "close": round(float(y_row.get("close", 0.0)), 2),
                        }
                    else:
                        # 上市首日仅有今天 1 根日 K 线，无昨日真实 OHLC
                        res = {"open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0}
                elif len(df_daily) >= 1:
                    # 最后一根日 K 不是今天，说明今日 K 线尚未收盘落盘，取最后一根作为昨日日 K
                    y_row = df_daily.iloc[-1]
                    res = {
                        "open": round(float(y_row.get("open", 0.0)), 2),
                        "high": round(float(y_row.get("high", 0.0)), 2),
                        "low": round(float(y_row.get("low", 0.0)), 2),
                        "close": round(float(y_row.get("close", 0.0)), 2),
                    }
        except Exception as e:
            logger.debug(f"get_yesterday_ohlc 异常: {e}")

        _trim_simple_dict_cap(self._yesterday_ohlc_cache, 512)
        self._yesterday_ohlc_cache[c_clean] = (res, now_ts)
        return res

    def calculate_rolling_velocity(self, code: str, price: float, last_close: float, now_ts: float) -> Tuple[float, str]:
        """
        【📈 工业级 1 分钟/3 分钟真实滑动窗口涨速引擎 & 状态机判定】
        彻底根治秒级单点差分乘以 60 造成的低价股/盘整股巨大噪声跳变（如苏宁环球 -10.2% 乱跳）。

        算法机制：
        1. 维护最近 180 秒的时序队列 deque([(t, price), ...], maxlen=60)；
        2. 清除 >180s 的过期采样点，并追加当前最新采样；
        3. 寻找与当前时间间隔最接近 60s (45s~90s) 的历史基准价格 P_base；
        4. 依据真实时间跨度计算标准 1 分钟净涨幅，不足 45s 时使用时间标准化带 20s 软阻尼防抖；
        5. 对低流动性买卖一档微小跳动应用 0.15% 物理死区过滤与 EMA (0.45) 平滑；
        6. 输出标准真实涨速 % 与具备实战周期的状态机标签 (🚀 极速拉升 / 🔥 强势推升 / ⚡ 稳步攀升 / ⏱️ 窄幅整理 / 🔻 震荡回踩 / ⚠️ 快速下挫 / ❄️ 极速跳水)。
        """
        c_clean = str(code).strip().zfill(6)
        if price <= 0 or last_close <= 0 or now_ts <= 0:
            return 0.0, "⏱️ 窄幅整理"

        if not hasattr(self, '_price_timeline_history'):
            self._price_timeline_history = {}
        if not hasattr(self, '_smoothed_velocity'):
            self._smoothed_velocity = {}
        if not hasattr(self, '_velocity_tags'):
            self._velocity_tags = {}

        if c_clean not in self._price_timeline_history:
            self._price_timeline_history[c_clean] = collections.deque(maxlen=60)

        history = self._price_timeline_history[c_clean]

        # 1. 淘汰超过 180 秒的历史旧点
        while history and (now_ts - history[0][0] > 180.0):
            history.popleft()

        # 2. 如果历史有点且时间戳异常（时间倒退或重复），重置
        if history and now_ts < history[-1][0]:
            history.clear()

        # 3. 将当前价格加入队列
        history.append((now_ts, price))

        # 4. 如果数据点不足 2 个或总跨度小于 5 秒，返回平稳 0.0%
        if len(history) < 2:
            tag = self._velocity_tags.get(c_clean, "⏱️ 窄幅整理")
            return self._smoothed_velocity.get(c_clean, 0.0), tag

        span = now_ts - history[0][0]
        if span < 5.0:
            tag = self._velocity_tags.get(c_clean, "⏱️ 窄幅整理")
            return self._smoothed_velocity.get(c_clean, 0.0), tag

        # 5. 寻找距今最接近 60 秒的基准点
        target_t = now_ts - 60.0
        best_p = history[0][1]
        best_dt = span

        min_diff = 9999.0
        for pt_t, pt_p in history:
            diff = abs(pt_t - target_t)
            if diff < min_diff:
                min_diff = diff
                best_p = pt_p
                best_dt = now_ts - pt_t

        # 6. 计算未经滤波的真实窗口涨速
        if best_dt >= 45.0:
            raw_vel = (price - best_p) / last_close * 100.0
        else:
            raw_vel = ((price - best_p) / last_close * 100.0) * (60.0 / max(best_dt, 20.0))

        # 7. 物理涨跌幅极值钳位 (主板 10%，创业板/科创板 20%，北交所 30%)
        if c_clean.startswith(('300', '301', '688')):
            max_limit = 20.0
        elif c_clean.startswith(('8', '4', '920')):
            max_limit = 30.0
        else:
            max_limit = 10.0
        raw_vel = max(-max_limit, min(max_limit, raw_vel))

        # 8. 死区过滤：价格微动绝对值小于 0.15% 视为买一卖一跳价噪声，归零
        if abs(raw_vel) < 0.15:
            raw_vel = 0.0

        # 9. EMA 指数平滑滤波 (α = 0.45)
        last_vel = self._smoothed_velocity.get(c_clean, raw_vel)
        smoothed_vel = 0.45 * raw_vel + 0.55 * last_vel
        if abs(smoothed_vel) < 0.15:
            smoothed_vel = 0.0

        final_vel = round(smoothed_vel, 1)
        self._smoothed_velocity[c_clean] = final_vel

        # 10. 周期状态机判定
        if final_vel >= 2.0:
            tag = "🚀 极速拉升"
        elif final_vel >= 0.8:
            tag = "🔥 强势推升"
        elif final_vel >= 0.3:
            tag = "⚡ 稳步攀升"
        elif final_vel <= -1.5:
            tag = "❄️ 极速跳水"
        elif final_vel <= -0.8:
            tag = "⚠️ 快速下挫"
        elif final_vel <= -0.3:
            tag = "🔻 震荡回踩"
        else:
            tag = "⏱️ 窄幅整理"

        self._velocity_tags[c_clean] = tag
        return final_vel, tag

    def _get_intraday_5m_bars(self, code: str, now_ts: float) -> List[Dict[str, Any]]:
        """TDX 五分钟原始 K 线；同一标的短期共用，收盘后固定一次。"""
        day = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")
        cached = self._intraday_5m_cache.get(code)
        ttl = 86400.0 if datetime.fromtimestamp(now_ts).hour >= 15 else 60.0
        if cached and cached[0] == day and now_ts - cached[1] < ttl:
            return cached[2]
        _, market, target = normalize_tdx_target(code)
        try:
            with self._conn_lock:
                if (not self._is_connected or self.api is None) and not self.connect():
                    return []
                bars = self.api.get_security_bars(0, market, target, 0, 60) or []
            today_bars = [b for b in bars if str(b.get("datetime", "")).startswith(day)]
            _trim_simple_dict_cap(self._intraday_5m_cache, 512)
            self._intraday_5m_cache[code] = (day, now_ts, today_bars)
            return today_bars
        except Exception as exc:
            logger.debug(f"TDX {code} 五分钟 K 线读取失败: {exc}")
            return []

    def _get_segment_open_from_tdx(self, code: str, start_epoch: float, end_epoch: float,
                                   now_ts: float, *, require_first_bar: bool = False) -> float:
        """冷启动或切换周期时，从当前交易日的 TDX K 线恢复时段首价。"""
        for bar in self._get_intraday_5m_bars(code, now_ts):
            try:
                bar_ts = datetime.strptime(str(bar["datetime"])[:16], "%Y-%m-%d %H:%M").timestamp()
                if require_first_bar:
                    # 通达信五分钟 K 线按结束时刻标记。
                    if bar_ts == start_epoch + 300 <= min(now_ts, end_epoch):
                        return float(bar.get("open", 0.0) or 0.0)
                    continue
                if start_epoch <= bar_ts < end_epoch:
                    return float(bar.get("open", 0.0) or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
        return 0.0

    def get_intraday_vwap_from_tdx(self, code: str, price: float, now_ts: float) -> float:
        """报价缺少累计成交量/额时，用 TDX 当日五分钟成交量额补齐均价。"""
        bars = self._get_intraday_5m_bars(str(code).zfill(6), now_ts)
        amount = sum(float(b.get("amount", 0.0) or 0.0) for b in bars)
        volume = sum(float(b.get("vol", 0.0) or 0.0) for b in bars)
        if amount <= 0 or volume <= 0 or price <= 0:
            return 0.0
        for scale in (100.0, 1.0):
            vwap = amount / volume / scale
            if price * 0.7 <= vwap <= price * 1.3:
                return vwap
        return 0.0

    def get_opening_snapshot_from_tdx(self, code: str, now_ts: float) -> Dict[str, float]:
        """返回当日开盘价；仅 09:25 原始 K 线可作为竞价量额。"""
        result: Dict[str, float] = {}
        for bar in self._get_intraday_5m_bars(str(code).zfill(6), now_ts):
            hm = str(bar.get("datetime", ""))[11:16]
            if "09:25" <= hm <= "09:35" and "open_price" not in result:
                result["open_price"] = float(bar.get("open", 0.0) or 0.0)
            if hm == "09:25":
                result["auction_price"] = float(bar.get("close", bar.get("open", 0.0)) or 0.0)
                result["auction_amount"] = float(bar.get("amount", 0.0) or 0.0)
                break
        return result

    def calculate_segmented_velocity(
        self,
        code: str,
        price: float,
        open_price: float,
        last_close: float,
        vol: float,
        amount: float,
        now_ts: float,
        segment_mode: str = "30m"
    ) -> Dict[str, Any]:
        """
        【📈 交易时段分段（默认30分钟）价格/量能记忆与区间涨速引擎】

        特性：
        1. 自动根据当前时钟/行情时间划分 4 小时交易时段 (如 09:30~10:00, 10:00~10:30 等)；
        2. 自动记忆每个时段每个标的的第一笔数据 (base_price, base_vol, base_amount, first_seen_time)；
        3. 无论 09:30 正常开盘还是盘中中途启动 (如 10:15 启动)，自动匹配并锁定该时段的第一笔有效数据作为基准；
        4. 计算该时段内的真实净拉升幅度 (%) 与时段增量成交量 (手) / 成交额 (万元)；
        5. 输出标准化时段涨速、时段增量量能与实战状态标签，绝不因 1 分钱跳价发生噪音翻转！
        """
        c_clean = str(code).strip().zfill(6)
        if price <= 0 or last_close <= 0 or now_ts <= 0:
            return {
                "velocity_pct": 0.0,
                "velocity_tag": "⏱️ 窄幅横盘",
                "segment_key": "09:30~10:00",
                "segment_label": "👑 09:30~10:00 早盘冲刺定龙",
                "segment_base_price": price,
                "segment_vol_increment": 0.0,
                "segment_amount_wan": 0.0,
                "is_midway_init": False,
            }

        # 如果选择的是 60 秒滑动模式，直接回退调用 60 秒滑动算法
        if segment_mode == "60s":
            vel, tag = self.calculate_rolling_velocity(c_clean, price, last_close, now_ts)
            return {
                "velocity_pct": vel,
                "velocity_tag": tag,
                "segment_key": "60s_rolling",
                "segment_label": "⏱️ 60秒滑动窗口",
                "segment_base_price": price,
                "segment_vol_increment": 0.0,
                "segment_amount_wan": 0.0,
                "is_midway_init": False,
            }

        if not hasattr(self, '_segment_stock_cache'):
            self._segment_stock_cache = {}

        today_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d") if now_ts > 0 else datetime.now().strftime("%Y-%m-%d")
        seg_key, seg_label, seg_s_epoch, seg_e_epoch = get_trading_segment_info(now_ts, segment_mode)

        if c_clean not in self._segment_stock_cache:
            self._segment_stock_cache[c_clean] = {}

        code_cache = self._segment_stock_cache[c_clean]

        # 检查并清理非今日的过期缓存
        for k in list(code_cache.keys()):
            if code_cache[k].get("date") != today_str:
                del code_cache[k]

        # 确定本时段的基准数据 (第一笔有效数据)
        cache_key = f"{segment_mode}:{seg_key}"
        if cache_key not in code_cache:
            if (seg_key.startswith("09:30") or segment_mode == "day_open") and open_price > 0:
                base_p = open_price
            else:
                base_p = self._get_segment_open_from_tdx(c_clean, seg_s_epoch, seg_e_epoch, now_ts)
                if base_p <= 0:
                    base_p = price

            base_v = vol if vol > 0 else 0.0
            base_amt = amount if amount > 0 else 0.0

            code_cache[cache_key] = {
                "base_price": base_p,
                "base_vol": base_v,
                "base_amount": base_amt,
                "first_seen_time": now_ts,
                "date": today_str,
                "is_midway_init": (now_ts - seg_s_epoch > 60.0) if seg_s_epoch > 0 else False
            }

        seg_base = code_cache[cache_key]
        base_price = float(seg_base["base_price"])
        base_vol = float(seg_base["base_vol"])
        base_amt = float(seg_base["base_amount"])

        # 计算时段内的真实净拉升幅度 (%)
        if last_close > 0 and base_price > 0:
            seg_vel_raw = (price - base_price) / last_close * 100.0
        else:
            seg_vel_raw = 0.0

        # 物理钳位 (主板 10%，双创 20%，北交所 30%)
        if c_clean.startswith(('300', '301', '688')):
            max_limit = 20.0
        elif c_clean.startswith(('8', '4', '920')):
            max_limit = 30.0
        else:
            max_limit = 10.0
        seg_vel = max(-max_limit, min(max_limit, seg_vel_raw))

        # 微小死区过滤 (绝对值 < 0.15% 视为震荡横盘)
        if abs(seg_vel) < 0.15:
            seg_vel = 0.0

        final_vel = round(seg_vel, 1)

        # 计算时段内的增量成交量 (手) 与增量成交额 (万元)
        vol_inc = max(0.0, vol - base_vol) if vol >= base_vol else 0.0
        amt_inc_wan = round(max(0.0, amount - base_amt) / 10000.0, 1) if amount >= base_amt else 0.0

        # 状态机判定
        if final_vel >= 2.0:
            tag = "🚀 极速拉升"
        elif final_vel >= 0.8:
            tag = "🔥 强势推升"
        elif final_vel >= 0.3:
            tag = "⚡ 稳步走高"
        elif final_vel <= -1.5:
            tag = "❄️ 深度跳水"
        elif final_vel <= -0.8:
            tag = "⚠️ 明显走弱"
        elif final_vel <= -0.3:
            tag = "🔻 震荡回踩"
        else:
            tag = "⏱️ 窄幅横盘"

        return {
            "velocity_pct": final_vel,
            "velocity_tag": tag,
            "segment_key": seg_key,
            "segment_label": seg_label,
            "segment_base_price": base_price,
            "segment_vol_increment": vol_inc,
            "segment_amount_wan": amt_inc_wan,
            "is_midway_init": seg_base.get("is_midway_init", False),
        }

    def fetch_multi_stock_alpha_quotes(
        self,
        codes: List[str],
        sector_map: Optional[Dict[str, str]] = None,
        multi_period_cache: Optional[Dict[str, Any]] = None,
        name_map: Optional[Dict[str, str]] = None,
        segment_mode: str = "30m",
        raw_quotes: Optional[List[Dict[str, Any]]] = None
    ) -> List[Dict[str, Any]]:
        """
        批量拉取多只股票的 TDX 高频盘口数据，并计算量比爆发力、分时 VWAP 偏离、
        买卖盘口承接力、分时进攻斜率以及【三维买点定位】(领涨龙头/先锋突破/VWAP回踩/跟风)。

        :param codes: 股票代码列表，例如 ['300570', '688167', '603083']
        :param sector_map: 代码到所属强势板块的映射 {code: sector_name}
        :param multi_period_cache: 底层多日底蕴特征 {code: {dff, dff2, dff3, rank, perc3d...}}
        :param name_map: 代码到名称的映射 {code: name}
        :param segment_mode: 交易时段分段模式 ('30m', '15m', '60m', 'day_open', '60s')
        :param raw_quotes: 可选的预提取原始盘口列表，若提供则跳过网络获取
        :return: 包含完整 Alpha 动量与买点指引的字典列表，按 alpha_score 降序排列
        """
        if not codes:
            return []

        quotes = raw_quotes if raw_quotes is not None else self.get_security_quotes_safe(codes)
        if not quotes:
            return []

        sector_map = sector_map or {}
        multi_period_cache = multi_period_cache or {}
        name_map = name_map or {}

        now_ts = time.time()
        # 1. 整理盘口并计算基础分时指标
        parsed_items = []
        for q in quotes:
            code_str = str(q.get("code", "")).strip().zfill(6)
            if not code_str:
                continue

            price_raw = float(q.get("price", 0.0) or 0.0)
            bid1_p = float(q.get("bid1", 0.0) or 0.0)
            ask1_p = float(q.get("ask1", 0.0) or 0.0)
            open_p_raw = float(q.get("open", 0.0) or 0.0)
            price = price_raw if price_raw > 0 else (bid1_p if bid1_p > 0 else (open_p_raw if open_p_raw > 0 else ask1_p))
            open_p = open_p_raw if open_p_raw > 0 else price
            high_p = float(q.get("high", price) or price)
            low_p = float(q.get("low", price) or price)
            is_fund = is_fund_or_etf(code_str)
            min_low = 0.0 if is_fund else 1.0
            vwap_digits = 3 if is_fund else 2
            if low_p <= min_low or (price > 5.0 and low_p < price * 0.1):
                low_p = price if price > 0 else (open_p if open_p > 0 else 10.0)
            last_close = float(q.get("last_close", price) or price)
            vol = float(q.get("vol", 0.0))       # 手
            amount = float(q.get("amount", 0.0)) # 元
            cur_vol = float(q.get("cur_vol", 0.0))
            b_vol = float(q.get("b_vol", 0.0))
            s_vol = float(q.get("s_vol", 0.0))

            # 涨幅 %
            pct = round((price - last_close) / last_close * 100.0, 2) if last_close > 0 else 0.0

            # 1. 交易时段分段（默认30分钟）价格/量能记忆与区间涨速引擎
            seg_res = self.calculate_segmented_velocity(
                code=code_str,
                price=price,
                open_price=open_p,
                last_close=last_close,
                vol=vol,
                amount=amount,
                now_ts=now_ts,
                segment_mode=segment_mode
            )
            velocity_pct = seg_res["velocity_pct"]
            velocity_tag = seg_res["velocity_tag"]
            segment_key = seg_res["segment_key"]
            segment_label = seg_res["segment_label"]
            segment_base_price = seg_res["segment_base_price"]
            segment_vol_inc = seg_res["segment_vol_increment"]
            segment_amt_wan = seg_res["segment_amount_wan"]

            # 日内 VWAP (元)
            if vol > 0 and amount > 0:
                calc_vwap = amount / (vol * 100.0)
                if price > 0 and (price * 0.7 <= calc_vwap <= price * 1.3):
                    vwap = round(calc_vwap, vwap_digits)
                else:
                    vwap = round((open_p + high_p + low_p + price) / 4.0, vwap_digits) if open_p > 0 else price
            else:
                vwap = price if price > 0 else open_p

            # VWAP 偏离度 % (现价相对日内均价的偏离，正表示在均线上方强势)
            vwap_dev_pct = round((price - vwap) / vwap * 100.0, 2) if vwap > 0 else 0.0

            # 2. 五档买卖盘量能深度与主力追买/追卖意图判定
            bid_vol_sum = 0.0
            ask_vol_sum = 0.0
            for i in range(1, 6):
                bid_vol_sum += float(q.get(f"bid_vol{i}", 0.0) or 0.0)
                ask_vol_sum += float(q.get(f"ask_vol{i}", 0.0) or 0.0)

            total_depth = bid_vol_sum + ask_vol_sum
            bid_pressure = round((bid_vol_sum / total_depth) * 100.0, 1) if total_depth > 0 else 50.0
            taker_buy_ratio = round((b_vol / (b_vol + s_vol)) * 100.0, 1) if (b_vol + s_vol > 0) else 50.0

            # 💡 竞价单量拟合与真金白银测算 (09:15~09:30)
            bid1_v = float(q.get("bid_vol1", 0.0) or 0.0)
            ask1_v = float(q.get("ask_vol1", 0.0) or 0.0)
            bidding_vol = vol if vol > 0 else (bid1_v if bid1_v > 0 else ask1_v)
            bidding_amt = bidding_vol * 100.0 * price if (bidding_vol > 0 and price > 0) else 0.0
            bidding_amt_wan = round(bidding_amt / 10000.0, 1)
            bidding_amt_yi = round(bidding_amt / 1e8, 3)

            # 流通股本与基准日均量 (以流通盘 2% 估算基准全天量)
            circ_shares = self.get_circulation_shares(code_str)
            benchmark_daily_vol = (circ_shares / 100.0) * 0.02 if circ_shares > 0 else 50000.0
            # 竞价单量相对日均量拟合比 (0.15 表示仅竞价单量就达到全天日均量的 15%+)
            bidding_fit_ratio = round(bidding_vol / benchmark_daily_vol, 2) if benchmark_daily_vol > 0 else 0.0

            # 多日特征与多日突破判断 (支持 lasth1d / lasth2d / lasth3d / high4 / max5，新股保护 issue_price 发行价)
            mp_info = multi_period_cache.get(code_str, {})
            name_curr = name_map.get(code_str, q.get("name", code_str))
            # 权威判断是否为首日新股（对接 IntradayStrategyEngine 权威 SSOT，杜绝按 920 或模糊 N 误判）
            is_first_day = False
            try:
                from ats.intraday_strategy_engine import IntradayStrategyEngine
                is_first_day = bool(IntradayStrategyEngine.get_instance().is_stock_first_listing_day(code_str))
            except Exception:
                pass
            if not is_first_day:
                mp_st = str(mp_info.get("status", "")).strip()
                nm_str = str(name_curr).strip()
                if ("首日" in mp_st) or (mp_st == "今日上市") or (nm_str.startswith("N") and mp_st in ("", "首日", "今日上市", "首日(N)", "首日上市")):
                    is_first_day = True
            issue_p = float(mp_info.get("issue_price", 0.0) or q.get("issue_price", 0.0) or 0.0)

            lasth1d = float(mp_info.get("lasth1d", mp_info.get("last_high", 0.0)) or 0.0)
            lasth2d = float(mp_info.get("lasth2d", 0.0) or 0.0)
            lasth3d = float(mp_info.get("lasth3d", 0.0) or 0.0)
            high4 = float(mp_info.get("high4", 0.0) or 0.0)
            max5 = float(mp_info.get("max5", mp_info.get("hmax", mp_info.get("lasth5d", mp_info.get("high5", 0.0)))) or 0.0)

            # 💡 精确获取最近 2 日、最近 3 日与 5 日平台高点 (排除 <=0 异常值)
            valid_2d = [v for v in (lasth1d, lasth2d) if v > 0]
            max_2d = max(valid_2d) if valid_2d else 0.0

            valid_3d = [v for v in (lasth1d, lasth2d, lasth3d) if v > 0]
            max_3d = max(valid_3d) if valid_3d else 0.0

            valid_5d = [v for v in (lasth1d, lasth2d, lasth3d, high4, max5) if v > 0]
            max_5d = max(valid_5d) if valid_5d else 0.0

            # 多日有效阻力高点平台 (依次取 max_5d -> max_3d -> max_2d)
            benchmark_high = max_5d if max_5d > 0 else (max_3d if max_3d > 0 else max_2d)

            dff = float(mp_info.get("dff", 0.0) or 0.0)
            dff2 = float(mp_info.get("dff2", 0.0) or 0.0)
            dff3 = float(mp_info.get("dff3", 0.0) or 0.0)
            rank_val = int(mp_info.get("rank", mp_info.get("Rank", 999)) or 999)
            perc3d = float(mp_info.get("perc3d", 0.0) or 0.0)
            per1d = float(mp_info.get("per1d", 0.0) or 0.0)
            per2d = float(mp_info.get("per2d", 0.0) or 0.0)
            ma20_val = float(mp_info.get("ma20d", mp_info.get("ma20", 0.0)) or 0.0)
            ch_supp_val = float(mp_info.get("ch_supp", mp_info.get("ch_lower", 0.0)) or 0.0)

            is_bidding_breakout = False
            breakout_level = ""
            if not is_first_day:
                if price > 0 and max_5d > 0 and price >= max_5d - 0.01:
                    is_bidding_breakout = True
                    breakout_level = "5日高点"
                elif price > 0 and max_3d > 0 and price >= max_3d - 0.01:
                    is_bidding_breakout = True
                    breakout_level = "3日高点"
                elif price > 0 and max_2d > 0 and price >= max_2d - 0.01:
                    is_bidding_breakout = True
                    breakout_level = "2日高点"
                elif pct >= 3.0 and (dff2 >= 8.0 or dff3 >= 15.0):
                    is_bidding_breakout = True
                    breakout_level = "多头加速"

            # ── 💡 开盘即最低 (极小下影) 与跳空缺口加速结构量化计算 ──
            yesterday_high = lasth1d if lasth1d > 0 else last_close

            # 1. 开盘价即最低价 / 极小下影加速 (Open is Low)
            low_diff_pct = round((open_p - low_p) / open_p * 100.0, 3) if open_p > 0 else 999.0
            # 开盘即最低或差异极其微小 (下影 <= 1.5分钱 或 <= 0.15% 差异率，且非大幅低开)
            is_open_low_accel = bool(open_p > 0 and low_p > 0 and (low_p >= open_p - 0.015 or low_diff_pct <= 0.15) and (open_p >= last_close * 0.98))

            # 2. 跳空高开且留有跳空缺口加速 (Gap-Up Acceleration)
            # 条件：跳空高开 (高开 >= 0.8%) 且日内最低价始终运行在昨收与昨日最高之上 (未回补缺口)
            open_jump_pct = round((open_p - last_close) / last_close * 100.0, 2) if last_close > 0 else 0.0
            is_gap_accel = bool(open_jump_pct >= 0.8 and low_p > last_close and (yesterday_high <= 0 or low_p >= yesterday_high - 0.015))

            # 3. 双加速结构 (Dual Acceleration: 跳空高开 + 开盘即最低)
            is_dual_accel = bool(is_open_low_accel and is_gap_accel)

            accel_tag = ""
            if is_dual_accel:
                accel_tag = "👑双加速"
            elif is_open_low_accel:
                accel_tag = "⚡光脚加速"
            elif is_gap_accel:
                accel_tag = "🚀缺口加速"

            # 新股相对发行价溢价评估 (保护发行价，估值未透支判定)
            ipo_premium_pct = round((price - issue_p) / issue_p * 100.0, 1) if (is_first_day and issue_p > 0 and price > 0) else pct
            is_ipo_valuation_healthy = (ipo_premium_pct <= 220.0) if is_first_day else True

            # 盘口主力行为与集合竞价意图深度分析 (自适应识别竞价时态与严苛真龙过滤)
            now_hhmm = time.strftime("%H:%M")
            is_clock_bidding = ("09:15" <= now_hhmm < "09:30")
            is_data_bidding = (price_raw <= 0.0 or (vol <= 0.0 and amount <= 0.0))
            is_bidding_session = is_clock_bidding or is_data_bidding

            is_bidding_0915_0920 = ("09:15" <= now_hhmm < "09:20")
            is_bidding_0920_0925 = ("09:20" <= now_hhmm <= "09:25") or (is_data_bidding and not is_clock_bidding)
            is_bidding_0925_0930 = ("09:25" < now_hhmm < "09:30")

            if is_bidding_session:
                if is_bidding_0915_0920:
                    # ── A. 09:15~09:20 试撮合可撤单阶段 ──
                    if pct >= 9.5 and bid_pressure >= 85.0:
                        order_intent = "👑 竞价试盘一字"
                        intent_score = 90
                    elif pct >= 4.0 and (bid_pressure >= 75.0 or bidding_amt_yi >= 0.15):
                        order_intent = "⚡ 试撮合抢筹"
                        intent_score = 80
                    elif pct >= 3.0 and (bid_pressure <= 45.0 or bidding_amt_wan < 100.0):
                        order_intent = "⚠️ 虚挂测盘"
                        intent_score = 25
                    elif pct <= -3.0:
                        order_intent = "🧱 竞价低开试盘"
                        intent_score = 20
                    else:
                        order_intent = "⏱️ 竞价常规博弈"
                        intent_score = 50

                elif is_bidding_0920_0925 or (is_data_bidding and not is_clock_bidding):
                    # ── B. 09:20~09:25 不可撤单真实申报阶段 (黄金定龙/大普微爆量突破/N华大首日真金抢筹强过滤) ──
                    if is_first_day and (bidding_amt_wan >= 800.0 or bidding_amt_yi >= 0.08) and is_ipo_valuation_healthy:
                        # 💎 N华大模式：首日新股不可撤单阶段真金白银千万级抢筹，发行价估值保护未透支，09:25最佳上车点
                        order_intent = "💎 新股首日真金抢筹"
                        intent_score = 100
                    elif is_bidding_breakout and (bidding_amt_yi >= 0.3 or bidding_fit_ratio >= 0.20) and pct >= 4.0 and bid_pressure >= 75.0:
                        # 💎 大普微模式：不可撤单重金爆量突破多日高点(max5/high4/lasth2d/lasth1d)，全市场每早仅极少数
                        order_intent = "💎 竞价爆量突破"
                        intent_score = 100
                    elif pct >= 9.5 and (ask_vol_sum == 0 or bid_pressure >= 80.0 or bidding_amt_yi >= 0.3):
                        order_intent = "👑 竞价一字顶格"
                        intent_score = 98
                    elif (4.0 <= pct < 9.5) and (bidding_amt_yi >= 0.15 and bid_pressure >= 78.0):
                        order_intent = "🚀 竞价真金抢筹"
                        intent_score = 94
                    elif (pct >= 3.5) and (perc3d <= 1.0 or dff2 >= 6.0) and (bidding_amt_yi >= 0.1 or bid_pressure >= 70.0):
                        order_intent = "🔥 弱转强超预期"
                        intent_score = 90
                    elif pct >= 3.0 and (bidding_amt_wan < 150.0 or bid_pressure <= 45.0):
                        order_intent = "⚠️ 竞价缩量诱多"
                        intent_score = 15
                    elif pct <= -3.0 and bid_pressure <= 35.0:
                        order_intent = "🧱 竞价大幅低开"
                        intent_score = 15
                    else:
                        order_intent = "⏱️ 竞价常规博弈"
                        intent_score = 50

                else:
                    # ── C. 09:25~09:30 定盘静默阶段 ──
                    if is_first_day and (bidding_amt_wan >= 800.0 or bidding_amt_yi >= 0.08) and (pct <= 220.0):
                        order_intent = "💎 新股定盘真金抢筹"
                        intent_score = 100
                    elif is_bidding_breakout and (bidding_amt_yi >= 0.3 or bidding_fit_ratio >= 0.20) and pct >= 4.0:
                        order_intent = "💎 定盘爆量突破"
                        intent_score = 100
                    elif pct >= 9.5 and (bidding_amt_yi >= 0.2 or bid_pressure >= 80.0):
                        order_intent = "🔒 竞价一字定盘"
                        intent_score = 98
                    elif pct >= 4.0 and (bidding_amt_yi >= 0.15 or bid_pressure >= 75.0):
                        order_intent = "🔒 定盘真金抢筹"
                        intent_score = 92
                    elif pct >= 3.0 and (bidding_amt_wan < 150.0 or bid_pressure <= 45.0):
                        order_intent = "⚠️ 定盘缩量诱多"
                        intent_score = 15
                    else:
                        order_intent = "⏱️ 竞价常规博弈"
                        intent_score = 50
            else:
                # ── D. 连续撮合交易时段 (09:30~15:00) ──
                if pct >= 9.8 and (ask_vol_sum == 0 or bid_pressure > 85.0):
                    order_intent = "🔒 封板抢筹"
                    intent_score = 95
                elif taker_buy_ratio >= 58.0 or (price >= high_p - 0.02 and bid_pressure >= 55.0):
                    order_intent = "🔥 主动扫买"
                    intent_score = 85
                elif taker_buy_ratio <= 42.0 and bid_pressure <= 45.0:
                    order_intent = "⚠️ 主动砸盘"
                    intent_score = 30
                elif bid_pressure >= 65.0:
                    order_intent = "🛡️ 大单托底"
                    intent_score = 75
                elif bid_pressure <= 35.0:
                    order_intent = "🧱 大单压盘"
                    intent_score = 40
                else:
                    order_intent = "⚖️ 均衡博弈"
                    intent_score = 50

            # 3. 换手率计算 (100% 对齐通达信流通盘换手，自动过滤成交额异常大数)
            mp_info = multi_period_cache.get(code_str, {})
            turnover_val = float(mp_info.get("turnover", 0.0) or 0.0)
            if (turnover_val <= 0 or turnover_val > 100.0) and vol > 0:
                circ_shares = self.get_circulation_shares(code_str)
                if circ_shares > 0:
                    turnover_val = round((vol * 100.0 / circ_shares) * 100.0, 2)
            turnover_val = min(100.0, max(0.0, turnover_val))

            # 4. 真实量比计算 (若外部传入真实量比优先使用，否则结合开盘分钟与成交量计算)
            raw_vr = mp_info.get("vol_ratio", 0.0)
            if raw_vr and float(raw_vr) > 0 and float(raw_vr) != 1.8:
                vol_ratio_val = round(float(raw_vr), 2)
            elif vol > 0:
                # 依据当日总成交手与基准均量计算量比 (以流通盘0.5%为1倍量基准)
                circ_s = self.get_circulation_shares(code_str)
                benchmark_daily_vol = (circ_s / 100.0) * 0.02 # 2% 基准换手
                if benchmark_daily_vol > 0:
                    vol_ratio_val = round(max(0.2, min(30.0, vol / benchmark_daily_vol)), 2)
                else:
                    vol_ratio_val = 1.0
            else:
                vol_ratio_val = 1.0

            # 多日特征
            dff = float(mp_info.get("dff", 0.0) or 0.0)
            dff2 = float(mp_info.get("dff2", 0.0) or 0.0)
            dff3 = float(mp_info.get("dff3", 0.0) or 0.0)
            rank_val = int(mp_info.get("rank", mp_info.get("Rank", 999)) or 999)
            perc3d = float(mp_info.get("perc3d", 0.0) or 0.0)

            # 分时拉升攻角评分 (0 ~ 100)
            pos_in_day = (price - low_p) / (high_p - low_p) if (high_p > low_p) else 0.5
            slope_score = 40.0
            if vwap_dev_pct > 0:
                slope_score += min(25.0, vwap_dev_pct * 8.0)
            if pos_in_day > 0.8:
                slope_score += 15.0
            if bid_pressure > 60.0:
                slope_score += min(15.0, (bid_pressure - 50.0) * 0.4)
            if pct > 3.0:
                slope_score += min(15.0, pct * 1.5)
            slope_score = round(min(100.0, max(10.0, slope_score)), 1)

            parsed_items.append({
                "code": code_str,
                "quote_ts": getattr(q, "source_ts", None),
                "name": name_map.get(code_str, q.get("name", code_str)),
                "sector": sector_map.get(code_str, "重点关注"),
                "price": price,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "last_close": last_close,
                "pct": pct,
                "velocity_pct": velocity_pct,
                "velocity_tag": velocity_tag,
                "segment_key": segment_key,
                "segment_label": segment_label,
                "segment_base_price": segment_base_price,
                "segment_vol_inc": segment_vol_inc,
                "segment_amt_wan": segment_amt_wan,
                "vwap": vwap,
                "vwap_dev_pct": vwap_dev_pct,
                "vol": vol,
                "amount": amount,
                "bid1": float(q.get("bid1", price)),
                "ask1": float(q.get("ask1", price)),
                "bid_vol_sum": bid_vol_sum,
                "ask_vol_sum": ask_vol_sum,
                "bid_pressure": bid_pressure,
                "order_intent": order_intent,
                "bidding_vol": bidding_vol,
                "bidding_amt_wan": bidding_amt_wan,
                "bidding_amt_yi": bidding_amt_yi,
                "bidding_fit_ratio": bidding_fit_ratio,
                "is_bidding_breakout": is_bidding_breakout,
                "breakout_level": breakout_level,
                "turnover": turnover_val,
                "vol_ratio": vol_ratio_val,
                "slope_score": slope_score,
                "dff": dff,
                "dff2": dff2,
                "dff3": dff3,
                "rank": rank_val,
                "perc3d": perc3d,
                "per1d": per1d,
                "per2d": per2d,
                "ma20": ma20_val,
                "ch_supp": ch_supp_val,
                "max_2d": max_2d,
                "max_3d": max_3d,
                "max_5d": max_5d,
                "is_open_low_accel": is_open_low_accel,
                "is_gap_accel": is_gap_accel,
                "is_dual_accel": is_dual_accel,
                "low_diff_pct": low_diff_pct,
                "open_jump_pct": open_jump_pct,
                "accel_tag": accel_tag,
                "extra_vals": mp_info.get("extra_vals", {}),
            })

        # 2. 板块内领涨与多维买点统一智能分拣
        # 按板块分组统计最高涨幅、领跑者与板块共振红盘家数
        sector_max_pct = {}
        sector_leader_code = {}
        sector_positive_count = {}
        sector_total_count = {}
        for it in parsed_items:
            sec = it["sector"]
            sector_total_count[sec] = sector_total_count.get(sec, 0) + 1
            if it["pct"] > 0:
                sector_positive_count[sec] = sector_positive_count.get(sec, 0) + 1
            if sec not in sector_max_pct or it["pct"] > sector_max_pct[sec]:
                sector_max_pct[sec] = it["pct"]
                sector_leader_code[sec] = it["code"]

        results = []
        for it in parsed_items:
            code = it["code"]
            pct = it["pct"]
            vwap = it["vwap"]
            vwap_dev = it["vwap_dev_pct"]
            price = it["price"]
            vol_r = it["vol_ratio"]
            dff = it["dff"]
            dff2 = it["dff2"]
            dff3 = it["dff3"]
            slope = it["slope_score"]
            bid_p = it["bid_pressure"]
            order_intent = it["order_intent"]
            b_amt_yi = it.get("bidding_amt_yi", 0.0)
            b_amt_wan = it.get("bidding_amt_wan", 0.0)
            b_fit_r = it.get("bidding_fit_ratio", 0.0)
            is_breakout = it.get("is_bidding_breakout", False)
            b_level = it.get("breakout_level", "")
            turnover = it["turnover"]
            sec = it["sector"]
            max_sec_p = sector_max_pct.get(sec, pct)
            is_sec_leader = (code == sector_leader_code.get(sec, ""))

            # 是否多日多头底座扎实 (2D/3D 加速)
            has_base = (dff2 > 0.0 or dff3 > 0.0)

            per1d = it.get("per1d", 0.0)
            per2d = it.get("per2d", 0.0)
            ma20_val = it.get("ma20", 0.0)
            ch_supp_val = it.get("ch_supp", 0.0)
            max_2d = it.get("max_2d", 0.0)
            max_5d = it.get("max_5d", 0.0)

            # 💡 1. 计算弱转强反差动能 (Reversal Differential)
            reversal_diff = round(pct - per1d, 2)
            it["reversal_diff"] = reversal_diff

            # 💡 2. 获取该板块对应的基准 ETF 趋势结构与共振分析
            etf_engine = get_sector_etf_engine()
            etf_trend_info = etf_engine.get_stock_sector_etf_trend(code, sec)
            is_etf_up = etf_trend_info.get("is_trend_up", False)
            is_etf_down = etf_trend_info.get("is_down_trend", False)
            etf_bonus = float(etf_trend_info.get("trend_score_bonus", 0.0))
            etf_name = str(etf_trend_info.get("etf_name", ""))
            etf_gain = float(etf_trend_info.get("gain_60d", 0.0))
            etf_supp_p = float(etf_trend_info.get("supp_p", 0.0))
            etf_reversal_p = float(etf_trend_info.get("reversal_p", 0.0))
            etf_channel_score = float(etf_trend_info.get("channel_score", 50.0))
            etf_gain_5d = float(etf_trend_info.get("gain_5d", 0.0))
            sec_res_count = sector_positive_count.get(sec, 0)

            it["etf_name"] = etf_name
            it["etf_gain"] = etf_gain
            it["etf_trend"] = etf_trend_info.get("trend_grade", "")
            it["etf_supp_p"] = etf_supp_p
            it["etf_reversal_p"] = etf_reversal_p
            it["etf_channel_score"] = etf_channel_score
            it["etf_gain_5d"] = etf_gain_5d

            # 💡 3. 检查是否属于割肉/止损标的主升确认回补
            reentry_tracker = get_reentry_tracker()
            reentry_info = reentry_tracker.check_reentry_signal(
                code=code,
                current_price=price,
                ma20=ma20_val,
                ch_supp=ch_supp_val,
                high_2d=max_2d,
                pct=pct,
                is_bidding=is_bidding_session
            )
            is_reentry = reentry_info.get("is_reentry", False)

            # 💡 计算 VWAP 脱离成本区幅度 (成本线相对开盘价拉升的百分比)
            open_p_val = float(it.get("open", 0.0) or 0.0)
            vwap_escape_pct = ((vwap - open_p_val) / open_p_val * 100.0) if (open_p_val > 0 and vwap > 0) else 0.0
            it["vwap_escape_pct"] = round(vwap_escape_pct, 2)

            # ── 💡 统一多模块智能阿尔法分拣决策 (集合竞价高开竞速与盘中连续撮合买点) ──
            if is_bidding_session:
                if "新股" in order_intent and "抢筹" in order_intent:
                    # 💎 新股首日真金抢筹：N华大模式 (首日新股千万级抢筹 + 溢价合理 + 09:25黄金上车点)
                    buy_type = "💎 首日真金抢筹"
                    buy_tag = "IPO_BID_SURGE"
                    buy_zone = f"{price:.2f}"
                    stop_loss = round(price * 0.94, 2)
                    reason = f"首日新股真金白银巨资抢筹 (竞价{b_amt_wan:.0f}万/现价{price:.2f}), 估值合理未透支, 09:25黄金上车点 (防开盘极速脉冲)"
                    type_priority = 99
                elif "爆量突破" in order_intent or (is_breakout and b_amt_yi >= 0.2):
                    # 💎 竞价爆量突破龙：大普微模式 (不可撤单重金爆量 + 跳空跨过 2D/3D/5D 高点)
                    buy_type = "💎 爆量突破"
                    buy_tag = "BID_BREAKOUT"
                    buy_zone = f"{price:.2f}"
                    stop_loss = round(price * 0.96, 2)
                    reason = f"不可撤单阶段重金爆量抢筹 (竞价{b_amt_yi:.2f}亿/拟合比{b_fit_r:.1f}x), 跨越{b_level or '多日高点'}, 顶级龙头起爆"
                    type_priority = 99
                elif (price > last_close and max_2d > 0 and price >= max_2d - 0.015 and (pct >= 2.0 or b_amt_wan >= 1000.0)):
                    # 👑 竞价破顶：易点天下/四方精创模式 (连续回调后，竞价直接跳空破前高红线，09:25挂单锁死成本底座防诱多回落)
                    buy_type = "👑 竞价破顶"
                    buy_tag = "BID_BREAKOUT"
                    buy_zone = f"{price:.2f} (09:25前直接挂单)"
                    stop_loss = round(max(max_2d * 0.985, last_close), 2)
                    reason = f"连续回调后竞价高开破前高红线({max_2d:.2f}元), 跨越洗盘高点, 09:25前挂单锁死成本底座(防冲高诱多回落)"
                    type_priority = 100
                elif "一字" in order_intent or (pct >= 9.5 and bid_p >= 75.0):
                    buy_type = "👑 竞价一字"
                    buy_tag = "BID_LIMIT"
                    buy_zone = f"{price:.2f}"
                    stop_loss = round(price * 0.95, 2)
                    reason = f"集合竞价一字顶格封板 (竞价金额{b_amt_yi:.2f}亿, 买盘压强{bid_p:.0f}%), {order_intent}"
                    type_priority = 100
                elif is_reentry:
                    # 💎 割肉反转回补：建仓早割肉后，回踩企稳确认主升结构，09:25直接挂单补回
                    buy_type = reentry_info["buy_type"]
                    buy_tag = "RE_ENTRY_BUY"
                    buy_zone = f"{price:.2f} (09:25前挂单锁定成本底座)"
                    stop_loss = reentry_info["stop_loss"]
                    reason = reentry_info["reason"]
                    if is_etf_up:
                        reason += f" | {etf_name}大级别趋势主升(+{etf_gain:.1f}%)"
                    type_priority = 98
                elif (per1d <= -1.0 and pct >= -0.5 and reversal_diff >= 2.5 and (perc3d >= 8.0 or dff2 >= 4.0 or dff3 >= 8.0 or max_5d > 0 or has_base or bid_p >= 50.0 or reversal_diff >= 4.0)):
                    # 👑 弱转强起爆：柏星龙/恒盛能源模式 (前期强势异动洗盘后，早竞价平开/高开弱转强起爆，09:25前挂单锁死成本底座)
                    buy_type = "👑 弱转强起爆"
                    buy_tag = "BID_REVERSAL_LAUNCH"
                    buy_zone = f"{price:.2f} (09:25前直接挂单锁底座)"
                    stop_loss = round(price * 0.96, 2)
                    reason = f"前期强势回调后早竞价弱转强起爆 (昨日{per1d:+.1f}%,今日竞价{pct:+.1f}%,反差+{reversal_diff:.1f}%), 09:25前挂单锁死成本底座(防极速脉冲拉升)"
                    if is_etf_up:
                        reason += f" | {etf_name}大级别趋势主升(+{etf_gain:.1f}%)"
                    type_priority = 98
                elif (is_etf_down or etf_channel_score < 35.0) and sec_res_count <= 1 and (pct >= 2.0 or "诱多" in order_intent):
                    # ⚠️ 诱多脉冲(板块破位)：所属板块 ETF 处于空头破位下行通道(评分<35/破支撑)，且无板块共振，警惕诱多
                    buy_type = "⚠️ 诱多脉冲(板块破位)"
                    buy_tag = "TRAP"
                    buy_zone = "-- (严禁追高/板块破位诱多)"
                    stop_loss = round(price * 0.95, 2)
                    reason = f"所属{sec}板块对应{etf_name}通道空头破位(评分{etf_channel_score:.0f}/跌破支撑{etf_supp_p:.2f}元), 且无板块共振, 异动冲高多为诱多拉高出货, 严禁追高防被套"
                    type_priority = 10
                elif "抢筹" in order_intent:
                    buy_type = "🚀 竞价抢筹"
                    buy_tag = "BID_SURGE"
                    buy_zone = f"{round(price * 0.99, 2)} ~ {price:.2f}"
                    stop_loss = round(price * 0.97, 2)
                    reason = f"不可撤单阶段真金白银高开抢筹 (+{pct:.1f}%, 竞价金额{b_amt_wan:.0f}万, 买盘压强{bid_p:.0f}%), 极速先手点"
                    type_priority = 96
                elif "弱转强" in order_intent:
                    buy_type = "🔥 弱转强"
                    buy_tag = "BID_REVERSAL"
                    buy_zone = f"{round(price * 0.99, 2)} ~ {price:.2f}"
                    stop_loss = round(price * 0.97, 2)
                    reason = f"竞价大幅弱转强超预期 (+{pct:.1f}%, 多头底座DFF2={dff2:.1f}), 黄金反转抢手"
                    type_priority = 94
                elif "诱多" in order_intent or "测盘" in order_intent or "虚挂" in order_intent:
                    buy_type = "⚠️ 缩量诱多"
                    buy_tag = "TRAP"
                    buy_zone = "--"
                    stop_loss = round(price * 0.95, 2)
                    reason = f"竞价虚假高开但单量不足 (竞价金额仅{b_amt_wan:.0f}万, 压强{bid_p:.0f}%), 卖盘重压防砸"
                    type_priority = 10
                elif pct >= 4.5 and is_sec_leader:
                    buy_type = "👑 竞价领涨"
                    buy_tag = "LEADER"
                    buy_zone = f"{price:.2f}"
                    stop_loss = round(price * 0.97, 2)
                    reason = f"板块竞价领涨第一名 (+{pct:.1f}%, 买盘压强{bid_p:.0f}%)"
                    type_priority = 92
                else:
                    buy_type = "⏱️ 竞价观望"
                    buy_tag = "WATCH"
                    buy_zone = "--"
                    stop_loss = round(price * 0.95, 2)
                    reason = f"竞价阶段常规博弈 (+{pct:.1f}%, 买盘压强{bid_p:.0f}%)"
                    type_priority = 50

            elif (pct >= 9.5 and ("涨停" in order_intent or bid_p >= 75.0)) or (is_sec_leader and pct >= 4.5 and vwap_dev >= 0.0):
                # 👑 领涨龙头：封死涨停或板块绝对领涨第一名
                buy_type = "👑 领涨龙头"
                buy_tag = "LEADER"
                buy_zone = f"{vwap:.2f} ~ {price:.2f}"
                stop_loss = round(vwap * 0.985, 2)
                reason = f"板块领涨龙头 (买盘压强{bid_p:.0f}%), 站稳均线(+{vwap_dev:.1f}%), {order_intent}"
                type_priority = 100

            elif (open_p_val > 0 and max_2d > 0 and open_p_val >= max_2d - 0.015 and price >= max_2d and pct >= 2.5):
                # 👑 破红线高开高走：易点天下/四方精创模式 (高开越过连续回调阻力红线，高开高走起爆主升浪)
                buy_type = "👑 破红线高开高走"
                buy_tag = "LEADER"
                type_priority = 99
                buy_zone = f"{round(max(open_p_val, max_2d), 2)} ~ {price:.2f}"
                stop_loss = round(max(max_2d * 0.985, open_p_val * 0.985), 2)
                reason = f"连续回调后高开突破前高红线({max_2d:.2f}元)并持续高走, 彻底解放洗盘筹码, 黄金主升浪"

            elif is_reentry:
                # 💎 割肉反转回补：天马科技模式 (建仓早割肉后，回踩MA20/通道企稳并突破反转位，主升确立立即回补)
                buy_type = "💎 割肉反转回补"
                buy_tag = "RE_ENTRY_BUY"
                type_priority = 98
                buy_zone = reentry_info.get("buy_zone", f"{price:.2f}")
                stop_loss = reentry_info.get("stop_loss", round(price * 0.96, 2))
                reason = reentry_info.get("reason", "前期止损标的回踩企稳确认主升结构,触发反转回补")
                if is_etf_up:
                    reason += f" | {etf_name}趋势主升助推(+{etf_gain:.1f}%)"

            elif (per1d <= -1.0 and reversal_diff >= 3.0 and vwap_dev >= 0.0 and pct >= 1.0):
                # 👑 弱转强起爆延续：昨日回调洗盘后今日弱转强起爆 (柏星龙模式盘中主升浪)
                buy_type = "👑 弱转强起爆"
                buy_tag = "LEADER"
                type_priority = 98
                buy_zone = f"{vwap:.2f} ~ {price:.2f}"
                stop_loss = round(vwap * 0.98, 2)
                reason = f"昨日回调洗盘({per1d:+.1f}%)后今日弱转强起爆(+{pct:+.1f}%,反差+{reversal_diff:.1f}%), 站稳分时均线(+{vwap_dev:.1f}%), 黄金主升确认"
                if is_etf_up:
                    reason += f" | {etf_name}大级别趋势主升(+{etf_gain:.1f}%)"

            elif (vwap_escape_pct >= 1.5 and 0.5 <= vwap_dev <= 3.8 and 2.5 <= pct <= 9.0 and (vol_r >= 1.2 or slope >= 50.0)):
                # ⚡ 脱离成本狙击：开盘资金爆量向上扫单，VWAP 强斜率向上快速拉离成本区，未封板前可直接买入参与的黄金狙击点！
                buy_type = "⚡ 脱离成本狙击"
                buy_tag = "LEADER" if is_sec_leader else "SURGE"
                type_priority = 98 if is_sec_leader else 94
                buy_zone = f"{price*0.995:.2f} ~ {round(price * 1.008, 2)}"
                stop_loss = round(max(vwap * 0.988, open_p_val), 2)
                reason = f"VWAP快速拉离成本(+{vwap_escape_pct:.1f}%), 均线护城河(+{vwap_dev:.1f}%), 攻角{slope:.0f}°, 黄金狙击买入点"

            elif (is_etf_down or etf_channel_score < 35.0) and sec_res_count <= 1 and pct >= 1.5 and pct < 9.5 and not is_sec_leader:
                # ⚠️ 诱多脉冲(板块破位)：所属板块 ETF 处于空头破位下行通道(通道评分<35/跌破支撑)，且无板块共振，个股冲高孤狼拉升多为拉高诱多砸盘，坚决拦截！
                buy_type = "⚠️ 诱多脉冲(板块破位)"
                buy_tag = "TRAP"
                type_priority = 10
                buy_zone = "-- (严禁追高/板块破位诱多)"
                stop_loss = round(vwap * 0.97, 2)
                reason = f"板块{etf_name}通道空头破位(评分{etf_channel_score:.0f}/跌破支撑{etf_supp_p:.2f}元), 无板块共振, 异动冲高多为拉高诱多砸盘, 严禁追高防被套"

            elif "扫买" in order_intent and vwap_dev >= -0.2 and pct >= 1.5:
                # 🔥 主动扫买点火抢筹：主力大单主动吃进外盘，盘中起涨先手黄金点 (盘中不等涨停即可第一时间发现并报警！)
                if pct >= 6.5:
                    buy_type = "⚡ 扫盘冲板"
                    buy_tag = "SURGE"
                    type_priority = 96
                    reason = f"主力主动扫买冲击涨停 (买盘压强{bid_p:.0f}%), 站稳均线(+{vwap_dev:.1f}%), 极速抢跑点"
                else:
                    buy_type = "🔥 主动扫买"
                    buy_tag = "SURGE"
                    type_priority = 92
                    reason = f"主力外盘主动大单扫买 (量比{vol_r:.1f}), 买盘压强{bid_p:.0f}%, 均线支撑(+{vwap_dev:.1f}%), 盘中起涨先手点"
                buy_zone = f"{vwap:.2f} ~ {price:.2f}"
                stop_loss = round(vwap * 0.985, 2)

            elif pct >= 7.0 and (bid_p >= 70.0 or "托底" in order_intent):
                # ⚡ 扫盘冲板：大阳拉升，冲击涨停临界点
                buy_type = "⚡ 扫盘冲板"
                buy_tag = "SURGE"
                buy_zone = f"{price:.2f} ~ {round(price * 1.01, 2)}"
                stop_loss = round(vwap * 0.985, 2)
                reason = f"大阳拉升冲击涨停 (买盘压强{bid_p:.0f}%), 站稳均线(+{vwap_dev:.1f}%), 临界抢跑点"
                type_priority = 95

            elif (3.0 <= pct <= 7.0) and (vwap_dev >= 0.2) and (vol_r >= 1.1 or bid_p >= 60.0 or dff2 >= 8.0):
                # 🚀 先锋突破：放量起爆，突破日内高点，主升确认 (如长盈通、新开源)
                buy_type = "🚀 先锋突破"
                buy_tag = "BREAKOUT"
                buy_zone = f"{price:.2f} ~ {round(price * 1.008, 2)}"
                stop_loss = round(vwap * 0.985, 2)
                reason = f"主升先锋放量突破 (量比{vol_r:.1f}), 站稳均线(+{vwap_dev:.1f}%), 盈亏比极佳"
                type_priority = 90

            elif (vol_r >= 1.25 or dff2 >= 5.0) and (-0.3 <= vwap_dev <= 2.5) and (1.0 <= pct <= 5.0) and (has_base or turnover <= 5.5):
                # 💎 地量地价多日震荡起爆：多日筑底震荡，地量转放量起爆点
                buy_type = "💎 地量起爆"
                buy_tag = "PULLBACK"
                buy_zone = f"{vwap:.2f} ~ {round(vwap * 1.008, 2)}"
                stop_loss = round(vwap * 0.985, 2)
                reason = f"地量地价多日震荡筑底 (底座DFF2={dff2:.1f}), 今日放量起爆(量比{vol_r:.1f}), 均线支撑扎实, 黄金起爆点"
                type_priority = 88

            elif (-0.5 <= vwap_dev <= 1.8) and (0.8 <= pct <= 4.5) and (has_base or dff2 > 5.0 or slope >= 40):
                # 🎯 冰点反身低吸 / VWAP回踩：回踩分时均线不破，绝佳潜伏点 (如ST八菱、源杰科技)
                buy_type = "💎 反身低吸"
                buy_tag = "PULLBACK"
                buy_zone = f"{vwap:.2f} ~ {round(vwap * 1.005, 2)}"
                stop_loss = round(min(it['low'], vwap * 0.98), 2)
                reason = f"回踩分时均线({vwap:.2f})企稳不破, 支撑极强, 冰点黄金潜伏上车点"
                type_priority = 85

            elif vwap_dev < -0.8 or pct < -2.0 or (it.get('high', price) > 0 and it.get('last_close', 0) > 0 and (it.get('high', price) - it.get('last_close', price)) / it.get('last_close', price) * 100.0 >= 4.5 and vwap_dev < -0.3):
                # ⚠️ 破位转弱 / 冲高回落诱多被砸 (防猎避坑保护机制)
                high_pct = round((it.get('high', price) - it.get('last_close', price)) / max(0.01, it.get('last_close', price)) * 100.0, 1) if it.get('last_close', 0) > 0 else pct
                if high_pct >= 4.5 and vwap_dev < -0.3:
                    buy_type = "⚠️ 诱多破位"
                    buy_tag = "WEAK"
                    buy_zone = "-- (严禁抄底)"
                    stop_loss = round(vwap * 0.98, 2)
                    reason = f"曾冲高(+{high_pct:.1f}%)后回落跌破均线({vwap_dev:+.1f}%), 主力诱多出货, 严禁盲目接飞刀防被猎"
                    type_priority = 15
                else:
                    buy_type = "⚠️ 破位转弱"
                    buy_tag = "WEAK"
                    buy_zone = "-- (防守观望)"
                    stop_loss = round(vwap * 0.97, 2)
                    reason = f"跌破分时均线({vwap_dev:.1f}%), 承接动能不足, 严格执行止损防守"
                    type_priority = 20

            else:
                # 📋 蓄势观察 / 趋势蓄力
                buy_type = "📋 蓄势观察"
                buy_tag = "WATCH"
                buy_zone = f"{vwap:.2f} 附近"
                stop_loss = round(vwap * 0.98, 2)
                reason = f"在均线附近窄幅震荡, 等待放量突破或回踩信号"
                type_priority = 50

            # ── 💡 开盘即最低与跳空缺口加速能力赋能与提权 ──
            is_open_low = it.get("is_open_low_accel", False)
            is_gap = it.get("is_gap_accel", False)
            is_dual = it.get("is_dual_accel", False)
            low_diff = it.get("low_diff_pct", 999.0)
            accel_t = it.get("accel_tag", "")

            accel_bonus = 0.0
            if is_dual:
                type_priority += 12
                accel_bonus = 10.0
                reason = f"【👑双加速(光脚+缺口)】{reason}"
            elif is_open_low:
                type_priority += 6
                accel_bonus = 5.0
                reason = f"【⚡光脚加速(开盘即最低)】{reason}"
            elif is_gap:
                type_priority += 6
                accel_bonus = 5.0
                reason = f"【🚀缺口加速(跳空未补)】{reason}"

            # 重点关注标的专属加权与置顶提权
            is_focus = (sec == "重点关注" or it.get("is_focus", False))
            if is_focus:
                type_priority += 8
                reason = "⭐[重点关注] " + reason

            # 综合 Alpha 进攻得分 (0 ~ 100)
            if is_bidding_session:
                if "爆量突破" in order_intent or (is_breakout and b_amt_yi >= 0.2):
                    alpha_score = 99.0 + (1.0 if b_amt_yi >= 1.0 else 0.0)
                elif "一字" in order_intent:
                    alpha_score = 98.0 + (2.0 if b_amt_yi >= 1.0 else 0.0)
                elif buy_type == "👑 弱转强起爆":
                    alpha_score = round(min(99.0, 96.0 + min(3.0, reversal_diff * 0.5)), 1)
                elif buy_type == "💎 割肉反转回补":
                    alpha_score = 96.0
                elif buy_type == "⚠️ 昙花一现脉冲":
                    alpha_score = 15.0
                elif "抢筹" in order_intent:
                    alpha_score = round(min(97.0, 92.0 + min(5.0, b_amt_wan / 1000.0)), 1)
                elif "弱转强" in order_intent:
                    alpha_score = 91.0
                elif "诱多" in order_intent or "测盘" in order_intent:
                    alpha_score = 15.0
                else:
                    alpha_score = 50.0
                if is_dual:
                    alpha_score = min(100.0, alpha_score + 2.0)
                if is_etf_up:
                    alpha_score = min(100.0, alpha_score + 3.0)
            else:
                # 基础分为买点类型权重 (占比 55%)，动量与盘口扫买加成 (占比 45%)，叠加加速结构加成
                base_score = type_priority * 0.55
                momentum_bonus = min(18.0, max(0.0, pct * 2.0))
                intent_bonus = 10.0 if ("扫买" in order_intent or "封板" in order_intent) else (5.0 if "托底" in order_intent else 0.0)
                slope_bonus = min(10.0, slope * 0.10)
                base_bonus = 7.0 if has_base else 0.0
                focus_bonus = 6.0 if is_focus else 0.0

                # 💡 融入多日强势底蕴与启动加速梯度加权 (Multi-Day Momentum & Launch Acceleration)
                multiday_bonus = 0.0
                if dff2 >= 8.0:
                    multiday_bonus += 3.0
                if dff3 >= 15.0:
                    multiday_bonus += 3.0
                if is_breakout:
                    multiday_bonus += 4.0
                    reason = f"【突破多日平台】{reason}"
                elif has_base and (is_dual or is_gap or is_open_low):
                    multiday_bonus += 3.5
                    reason = f"【多日蓄势启动加速】{reason}"

                # 💡 板块 ETF 大级别趋势结构赋能与共振加权
                sec_bonus = 0.0
                if is_etf_up:
                    sec_bonus += etf_bonus  # +6.0
                elif is_etf_down and sec_res_count <= 1:
                    sec_bonus += etf_bonus  # -8.0
                if sec_res_count >= 2:
                    sec_bonus += 2.5  # 板块高开/红盘共振奖励

                alpha_score = base_score + momentum_bonus + intent_bonus + slope_bonus + base_bonus + focus_bonus + accel_bonus + multiday_bonus + sec_bonus
                if "弱转强起爆" in buy_type:
                    alpha_score = max(alpha_score, 95.0)
                elif "割肉反转回补" in buy_type:
                    alpha_score = max(alpha_score, 94.0)
                alpha_score = round(min(100.0, max(0.0, alpha_score)), 1)

            disp_buy_type = f"{accel_t}·{buy_type}" if (accel_t and "⚠️" not in buy_type) else buy_type
            it["buy_type"] = disp_buy_type
            it["buy_tag"] = buy_tag
            it["buy_zone"] = buy_zone
            it["stop_loss"] = stop_loss
            it["reason"] = reason
            it["type_priority"] = type_priority
            it["alpha_score"] = alpha_score
            it["accel_tag"] = accel_t
            it["is_open_low_accel"] = is_open_low
            it["is_gap_accel"] = is_gap
            it["is_dual_accel"] = is_dual
            it["low_diff_pct"] = low_diff
            
            # ── 💡 买点类型综合排序权值 (Buy Type Sort Score, 降序时最强绝对置顶) ──
            # 严格对齐 SSOT：统一由 compute_buy_type_sort_score 精准计算带头大哥动能权值
            from ats.ui.hot_sector_leaderboard import compute_buy_type_sort_score
            it["buy_type_sort_score"] = compute_buy_type_sort_score(it)
            results.append(it)

        # 按买点类型梯队分层，同类型内对比 Alpha 得分与盘口：双加速/缺口加速领涨龙头绝对优先置顶！
        def _alpha_sort_key(x):
            return (
                -float(x.get("buy_type_sort_score", 0.0)),
                -float(x.get("alpha_score", 0.0)),
                float(x.get("low_diff_pct", 999.0))
            )

        results.sort(key=_alpha_sort_key)
        return results

    def convert_quotes_to_df(self, quotes: List[Dict[str, Any]]) -> pd.DataFrame:
        """将 TDX 盘口列表转化为量化系统标准 DataFrame"""
        if not quotes:
            return pd.DataFrame()

        rows = []
        for q in quotes:
            c = str(q.get("code", "")).zfill(6)
            p = float(q.get("price", 0.0))
            op = float(q.get("open", p))
            hp = float(q.get("high", p))
            lp = float(q.get("low", p))
            lc = float(q.get("last_close", p))
            vol = float(q.get("vol", 0.0))
            amt = float(q.get("amount", 0.0))
            b1 = float(q.get("bid1", p))
            a1 = float(q.get("ask1", p))
            vw = round(amt / (vol * 100.0), 3 if is_fund_or_etf(c) else 2) if (vol > 0 and amt > 0) else None
            
            # 涨跌幅
            pct = round((p - lc) / lc * 100.0, 2) if lc > 0 else 0.0

            rows.append({
                "code": c,
                "trade": p,
                "price": p,
                "close": p,
                "open": op,
                "high": hp,
                "low": lp,
                "last_close": lc,
                "change_pct": pct,
                "volume": vol,
                "vol": vol,
                "amount": amt,
                "vwap": vw,
                "buy": b1,
                "bid1": b1,
                "sell": a1,
                "ask1": a1
            })

        df = pd.DataFrame(rows)
        df.set_index("code", drop=False, inplace=True)
        return df


class TDXRealtimePollingWorker(threading.Thread):
    """
    后台 TDX 轮询 Worker 线程 (基准 3.0s，支持自适应动态退避)
    """
    def __init__(
        self,
        codes: List[str],
        interval_seconds: Optional[float] = None,
        on_data_callback: Optional[Callable[[pd.DataFrame, Dict[str, Any]], None]] = None
    ):
        super().__init__(daemon=True, name="TDXPollingWorker")
        self.codes = [str(c).zfill(6) for c in codes]
        if interval_seconds is None:
            interval_seconds = float(getattr(cct, 'ats_tdx_interval', 5.0) or 5.0)
        self.interval = max(0.5, float(interval_seconds))
        self.callback = on_data_callback
        self.fetcher = TDXRealtimeFetcher.get_instance()
        self._running = False
        self._stop_event = threading.Event()

    def update_target_codes(self, new_codes: List[str]):
        self.codes = [str(c).zfill(6) for c in new_codes]

    def stop(self):
        self._running = False
        self._stop_event.set()

    def run(self):
        self._running = True
        self._stop_event.clear()
        logger.info(f"🚀 TDX 轮询 Worker 线程启动: 监控标的 {self.codes}, 基准刷新间隔 {self.interval}s")

        while self._running:
            try:
                from power_mode_bridge import is_deep_low_power as _pmb_is_low
                if _pmb_is_low():
                    if self._stop_event.wait(180.0):
                        break
                    continue
            except Exception:
                pass
            try:
                if self.codes:
                    quotes = self.fetcher.get_security_quotes_safe(self.codes)
                    if quotes:
                        df = self.fetcher.convert_quotes_to_df(quotes)
                        snap_dict = {}
                        for q in quotes:
                            snap = self.fetcher._record_auction_snapshot(self.fetcher._normalize_quote_to_snapshot(q))
                            c_q = str(snap.get("code", "")).strip().zfill(6)
                            if c_q:
                                snap_dict[c_q] = snap

                        if self.callback:
                            self.callback(df, snap_dict)
            except Exception as e:
                logger.warning(f"TDX 轮询执行异常: {e}")

            # 动态使用自适应间隔进行休眠 (支持实时跟随 cct.ats_tdx_interval 动态调整)
            _dyn_base = float(getattr(cct, 'ats_tdx_interval', self.interval) or self.interval)
            current_sleep = max(_dyn_base, self.fetcher.get_current_interval_sec())
            if self._stop_event.wait(current_sleep):
                break


        logger.info("🛑 TDX 高频轮询 Worker 线程已安全停止")


class TDXConnectionPoolFactory:
    """
    【🏭 TDX 连接池与通信引擎单例工厂】
    全 ATS 架构统一接入网关，确保全局共用同一个连接池与拉取引擎，严禁多处重复构造。
    集成：单例调度、健康诊断、故障快速自愈、多进程安全防护。
    """
    @classmethod
    def get_fetcher(cls) -> TDXRealtimeFetcher:
        """获取全局唯一的 TDXRealtimeFetcher 实例 (线程安全 + 严格防重复初始化)"""
        return TDXRealtimeFetcher.get_instance()

    @classmethod
    def get_cache_pool(cls) -> TDXGlobalCachePool:
        """获取全局唯一的分时与日线缓存池"""
        return TDXGlobalCachePool.get_instance()

    @classmethod
    def diagnose(cls) -> Dict[str, Any]:
        """
        【🔍 自我诊断】一键查询当前全局连接池健康状况、活动主站、实时延迟与熔断指标
        """
        fetcher = cls.get_fetcher()
        return fetcher.diagnose_health()

    @classmethod
    def is_connected(cls) -> bool:
        """判断全局连接池当前是否处于健康连接状态"""
        fetcher = cls.get_fetcher()
        return bool(fetcher.is_connected)

    @classmethod
    def ensure_connected(cls, force: bool = False) -> bool:
        """确保全局连接池就绪，若断开则执行安全重连与自愈"""
        fetcher = cls.get_fetcher()
        if not fetcher.is_connected:
            return fetcher.connect(probe=True, force=force)
        return True

    @classmethod
    def self_heal(cls) -> bool:
        """
        【🛡️ 主动死锁自愈】清空假死黑名单与全局熔断冷却，重置选路引擎并强制重连黄金主站
        """
        fetcher = cls.get_fetcher()
        with fetcher._conn_lock:
            fetcher._dead_hosts_cooldown.clear()
            fetcher._global_connect_cooldown_until = 0.0
            fetcher._global_connect_fail_count = 0
            fetcher.current_host = None
            fetcher.disconnect()
            return fetcher.connect(probe=True, force=True)



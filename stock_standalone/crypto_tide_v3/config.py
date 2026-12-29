# -*- coding: utf-8 -*-
"""
crypto_tide_v3/config.py
------------------------
全局配置、默认 26 币种紧凑生态映射、动态价格格式化与路径自适应解析。
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# 默认 26 只高流动性主流数字货币及其紧凑生态板块映射（适配 V3 紧凑题材纯度归因）
DEFAULT_CRYPTO_UNIVERSE: List[Dict[str, Any]] = [
    # 主流权重 (6)
    {"symbol": "BTCUSDT", "name": "比特币", "sectors": ["主流权重"]},
    {"symbol": "ETHUSDT", "name": "以太坊", "sectors": ["主流权重", "L1公链"]},
    {"symbol": "BNBUSDT", "name": "币安币", "sectors": ["主流权重"]},
    {"symbol": "XRPUSDT", "name": "瑞波币", "sectors": ["主流权重"]},
    {"symbol": "LTCUSDT", "name": "莱特币", "sectors": ["主流权重"]},
    {"symbol": "BCHUSDT", "name": "比特币现金", "sectors": ["主流权重"]},
    # L1公链 (9)
    {"symbol": "SOLUSDT", "name": "索拉纳", "sectors": ["L1公链"]},
    {"symbol": "ADAUSDT", "name": "艾达币", "sectors": ["L1公链"]},
    {"symbol": "AVAXUSDT", "name": "雪崩", "sectors": ["L1公链"]},
    {"symbol": "SUIUSDT", "name": "Sui", "sectors": ["L1公链"]},
    {"symbol": "NEARUSDT", "name": "Near", "sectors": ["L1公链", "AI算力"]},
    {"symbol": "APTUSDT", "name": "Aptos", "sectors": ["L1公链"]},
    {"symbol": "DOTUSDT", "name": "波卡", "sectors": ["L1公链"]},
    {"symbol": "TONUSDT", "name": "Toncoin", "sectors": ["L1公链"]},
    {"symbol": "TRXUSDT", "name": "波场", "sectors": ["L1公链"]},
    # DeFi (3)
    {"symbol": "LINKUSDT", "name": "Chainlink", "sectors": ["DeFi"]},
    {"symbol": "UNIUSDT", "name": "Uniswap", "sectors": ["DeFi"]},
    {"symbol": "AAVEUSDT", "name": "Aave", "sectors": ["DeFi"]},
    # Layer2 (2)
    {"symbol": "OPUSDT", "name": "Optimism", "sectors": ["Layer2"]},
    {"symbol": "ARBUSDT", "name": "Arbitrum", "sectors": ["Layer2"]},
    # AI算力 (3)
    {"symbol": "RENDERUSDT", "name": "Render", "sectors": ["AI算力"]},
    {"symbol": "FETUSDT", "name": "FetchAI", "sectors": ["AI算力"]},
    {"symbol": "TAOUSDT", "name": "Bittensor", "sectors": ["AI算力"]},
    # Meme情绪 (3)
    {"symbol": "DOGEUSDT", "name": "狗狗币", "sectors": ["Meme情绪"]},
    {"symbol": "PEPEUSDT", "name": "Pepe", "sectors": ["Meme情绪"]},
    {"symbol": "WIFUSDT", "name": "WIF", "sectors": ["Meme情绪"]},
]

DEFAULT_SYMBOLS: List[str] = [item["symbol"] for item in DEFAULT_CRYPTO_UNIVERSE]
DEFAULT_PINNED_SYMBOLS: List[str] = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
CRYPTO_NAME_MAP: Dict[str, str] = {item["symbol"]: item["name"] for item in DEFAULT_CRYPTO_UNIVERSE}
CRYPTO_SECTORS_MAP: Dict[str, List[str]] = {
    item["symbol"]: list(item["sectors"]) for item in DEFAULT_CRYPTO_UNIVERSE
}

ALL_CRYPTO_SECTORS: List[str] = [
    "主流权重",
    "L1公链",
    "DeFi",
    "Layer2",
    "AI算力",
    "Meme情绪",
]

STRATEGY_VARIANTS: Tuple[str, ...] = (
    "HYBRID_ALL",
    "V7_RACE_KINETIC",
    "V8_WATER_COUNTER_EBB",
    "V9_ECOLOGY_HANDOFF",
    "V10_PREPLACED_TRUE_BREAK",
    "ESCAPE_E1_E2_E3",
)

STRATEGY_VARIANT_LABELS: Dict[str, str] = {
    "HYBRID_ALL": "🔥V3严闸融合(V7~V10+逃逸)",
    "V7_RACE_KINETIC": "V7·赛马动能(K2/K3/K4)",
    "V8_WATER_COUNTER_EBB": "V8·水量逆势抗退潮",
    "V9_ECOLOGY_HANDOFF": "V9·生态接替全闭环",
    "V10_PREPLACED_TRUE_BREAK": "V10·三段蓄势真突破",
    "ESCAPE_E1_E2_E3": "逃逸·E1/E2/E3原型",
}

NETWORK_MODES: Tuple[str, ...] = ("auto", "proxy", "direct")
NETWORK_MODE_LABELS: Dict[str, str] = {
    "auto": "智能(代理→直连)",
    "proxy": "仅代理",
    "direct": "仅直连",
}


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _safe_resolve(raw_path: str | Path) -> Path:
    s = str(raw_path or "").strip()
    if not s:
        return Path(tempfile.gettempdir())
    try:
        from sys_utils import safe_resolve_path
        resolved = safe_resolve_path(s)
        if resolved:
            return Path(resolved)
    except Exception:
        pass
    return Path(os.path.abspath(s))


def get_crypto_data_dir(explicit_dir: Optional[str | Path] = None) -> Path:
    """获取独立加密潮汐 V3 数据根目录（pytest 自动隔离至临时目录）。"""
    if explicit_dir is not None and str(explicit_dir).strip():
        target = _safe_resolve(explicit_dir)
    elif _is_pytest():
        target = Path(tempfile.gettempdir()) / "pytest_crypto_tide_v3_default"
    else:
        try:
            from sys_utils import get_app_root
            app_root = _safe_resolve(get_app_root())
        except Exception:
            if getattr(sys, "frozen", False):
                app_root = _safe_resolve(os.path.dirname(os.path.abspath(sys.executable)))
            else:
                app_root = _safe_resolve(os.getcwd())
        target = app_root / "data" / "crypto_tide_v3"
    target.mkdir(parents=True, exist_ok=True)
    return target


def get_crypto_config_path(data_dir: Optional[str | Path] = None) -> Path:
    base = get_crypto_data_dir(data_dir)
    return base / "crypto_tide_v3_config.json"


def get_local_tz_label() -> str:
    """获取当前系统本地时区的紧凑标签（如 UTC+8 / UTC-5）。"""
    try:
        offset = datetime.datetime.now().astimezone().utcoffset()
        if offset is None:
            return "本地"
        total_min = int(round(offset.total_seconds() / 60.0))
        sign = "+" if total_min >= 0 else "-"
        hh, mm = divmod(abs(total_min), 60)
        return f"UTC{sign}{hh}" if mm == 0 else f"UTC{sign}{hh}:{mm:02d}"
    except Exception:
        return "本地"


def format_local_dt(ts_sec: int, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """将 Unix UTC 秒戳格式化为当前系统本地时区字符串。"""
    return datetime.datetime.fromtimestamp(int(ts_sec)).astimezone().strftime(fmt)


def format_local_hhmm(ts_sec: int) -> str:
    return format_local_dt(ts_sec, "%H:%M")


def format_local_date(ts_sec: int) -> str:
    return format_local_dt(ts_sec, "%Y-%m-%d")


def format_crypto_price(price: float) -> str:
    """自适应动态精度格式化数字货币价格。"""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return "0.00"
    if not (p == p) or p == 0.0:
        return "0.00"
    ap = abs(p)
    if ap >= 1000.0:
        return f"{p:.2f}"
    if ap >= 10.0:
        return f"{p:.3f}"
    if ap >= 1.0:
        return f"{p:.4f}"
    if ap >= 0.01:
        return f"{p:.5f}"
    s = f"{p:.8f}".rstrip("0").rstrip(".")
    return s if s else "0"


def get_crypto_name(symbol: str) -> str:
    sym = str(symbol or "").strip().upper()
    return CRYPTO_NAME_MAP.get(sym, sym.replace("USDT", ""))


def get_crypto_sectors(symbol: str) -> List[str]:
    sym = str(symbol or "").strip().upper()
    secs = CRYPTO_SECTORS_MAP.get(sym)
    return list(secs) if secs else ["主流权重"]


def build_symbol_sector_matrix(symbols: List[str]) -> Tuple[List[str], Dict[str, List[int]]]:
    """构建 (sector_names, symbol -> sector_indices) 紧凑映射结构。"""
    sector_set: List[str] = list(ALL_CRYPTO_SECTORS)
    sector_idx_map = {name: i for i, name in enumerate(sector_set)}
    sym_to_secs: Dict[str, List[int]] = {}
    for sym in symbols:
        idxs: List[int] = []
        for s_name in get_crypto_sectors(sym):
            if s_name not in sector_idx_map:
                sector_idx_map[s_name] = len(sector_set)
                sector_set.append(s_name)
            idxs.append(sector_idx_map[s_name])
        sym_to_secs[sym] = idxs
    return sector_set, sym_to_secs


@dataclass
class CryptoEngineConfig:
    """独立 24×7 数字货币潮汐钟摆 V3 引擎配置。"""

    symbols: List[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    pinned_symbols: List[str] = field(default_factory=lambda: list(DEFAULT_PINNED_SYMBOLS))
    poll_interval_sec: int = 10
    compress_interval_sec: int = 300
    hot_1m_days: int = 5
    zstd_level: int = 12
    retention_days: int = 30
    backfill_1m_days: int = 3
    backfill_1d_days: int = 90
    network_mode: str = "auto"
    strategy_variant: str = "HYBRID_ALL"
    initial_capital: float = 100000.0
    position_size_pct: float = 0.15
    max_positions: int = 6
    fee_rate: float = 0.001
    slippage_rate: float = 0.0003
    hard_stop_pct: float = -3.5
    tp1_pct: float = 4.5
    min_hold_minutes: int = 15
    cooldown_minutes: int = 30
    time_stop_hours: float = 24.0
    enable_race_shield: bool = True
    auto_trade_enabled: bool = True
    keep_running_in_background: bool = True
    follow_power_plan: bool = True
    daily_trade_cap: int = 4
    strategy_version: str = "V3.2-ATS-STRICT"
    enable_near_miss_audit: bool = True

    def normalized(self) -> "CryptoEngineConfig":
        syms = [str(s).strip().upper() for s in (self.symbols or []) if str(s).strip()]
        if not syms:
            syms = list(DEFAULT_SYMBOLS)
        # 去重保序
        seen = set()
        dedup_syms: List[str] = []
        for s in syms:
            if s not in seen:
                seen.add(s)
                dedup_syms.append(s)

        nm = str(self.network_mode or "auto").strip().lower()
        if nm not in NETWORK_MODES:
            nm = "auto"
        sv = str(self.strategy_variant or "HYBRID_ALL").strip().upper()
        if sv not in STRATEGY_VARIANTS:
            sv = "HYBRID_ALL"

        # 去重保序（允许用户主动清空优先关注列表为 []）
        seen_pin = set()
        dedup_pins: List[str] = []
        for s in (self.pinned_symbols if self.pinned_symbols is not None else DEFAULT_PINNED_SYMBOLS):
            su = str(s).strip().upper()
            if su and su not in seen_pin:
                seen_pin.add(su)
                dedup_pins.append(su)

        return CryptoEngineConfig(
            symbols=dedup_syms,
            pinned_symbols=dedup_pins,
            poll_interval_sec=max(2, min(300, int(self.poll_interval_sec))),
            compress_interval_sec=max(30, min(3600, int(self.compress_interval_sec))),
            hot_1m_days=max(2, min(30, int(self.hot_1m_days))),
            zstd_level=max(3, min(19, int(self.zstd_level))),
            retention_days=max(1, min(365, int(self.retention_days))),
            backfill_1m_days=max(1, min(14, int(self.backfill_1m_days))),
            backfill_1d_days=max(30, min(365, int(self.backfill_1d_days))),
            network_mode=nm,
            strategy_variant=sv,
            initial_capital=max(1000.0, float(self.initial_capital)),
            position_size_pct=max(0.02, min(0.50, float(self.position_size_pct))),
            max_positions=max(1, min(20, int(self.max_positions))),
            fee_rate=max(0.0, min(0.01, float(self.fee_rate))),
            slippage_rate=max(0.0, min(0.01, float(self.slippage_rate))),
            hard_stop_pct=min(-0.5, max(-25.0, float(self.hard_stop_pct))),
            tp1_pct=max(0.5, min(50.0, float(self.tp1_pct))),
            min_hold_minutes=max(1, min(240, int(self.min_hold_minutes))),
            cooldown_minutes=max(0, min(1440, int(self.cooldown_minutes))),
            time_stop_hours=max(1.0, min(720.0, float(self.time_stop_hours))),
            enable_race_shield=bool(self.enable_race_shield),
            auto_trade_enabled=bool(self.auto_trade_enabled),
            keep_running_in_background=bool(self.keep_running_in_background),
            follow_power_plan=bool(self.follow_power_plan),
            daily_trade_cap=max(1, min(30, int(self.daily_trade_cap))),
            strategy_version=str(self.strategy_version or "V3.2-ATS-STRICT").strip() or "V3.2-ATS-STRICT",
            enable_near_miss_audit=bool(self.enable_near_miss_audit),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self.normalized())

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "CryptoEngineConfig":
        if not isinstance(raw, dict):
            return cls()
        known = {}
        for k in cls.__dataclass_fields__.keys():
            if k in raw:
                known[k] = raw[k]
        try:
            return cls(**known).normalized()
        except Exception:
            return cls()


def load_crypto_config(data_dir: Optional[str | Path] = None) -> CryptoEngineConfig:
    path = get_crypto_config_path(data_dir)
    if not path.is_file():
        return CryptoEngineConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return CryptoEngineConfig.from_dict(raw)
    except Exception:
        return CryptoEngineConfig()


def save_crypto_config(cfg: CryptoEngineConfig, data_dir: Optional[str | Path] = None) -> Path:
    path = get_crypto_config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.normalized().to_dict(), ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix=".cfg-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        from ats.persistence_lock import replace_with_retry
        replace_with_retry(tmp, str(path))
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return path

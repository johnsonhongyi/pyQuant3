# -*- coding: utf-8 -*-
"""
ats/fusion/daily_position_matrix.py
-----------------------------------
全市场静态日线前置定位矩阵（严格因果 · 零盘中 IO · 可任意历史截止日切片）。

支持：
1. 从 RAMDisk `tdx_all_df_300.h5`（备源 `tdx_all_df_900.h5` / `tdx_last_df.h5`）秒级构建
   `(T_days, N_codes)` 全市场日线立方体 `DailyHistoryCube`（~1.2s）；
2. 本地 TDX `vipdoc/{sh,sz,bj}/lday/*.day` 尾部 32 字节二进制兜底读取；
3. 从 `minute_kline_cache.pkl` 自动聚合合成缺失的最近交易日日线，
   无需等到下一个交易日即可进行梯度多日逐日因果回测；
4. `slice_for_day(codes, asof_date)` 严格只使用 `date < asof_date` 的已完成日线，
   向量化计算 MA5/10/20、粘合度、斜率、乖离率、九转计数 (TD buy/sell)、
   前 k-1 日累计额/量（3V/5V/20V），并支持 RAMDisk `.npz` 原子缓存。
"""

from __future__ import annotations

import datetime
import glob
import logging
import os
import tempfile
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

# 全局 HDF5 线程安全锁：保护 PyTables/hdf5.dll C 层读写，避免 Windows 下多线程 Access Violation
try:
    from JSONData.tdx_hdf5_api import _HDF_GLOBAL_LOCK as _H5_LOCK
except Exception:
    _H5_LOCK = threading.RLock()


def _norm_code6(code: Any) -> str:
    s = str(code or "").strip()
    if "." in s:
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits.zfill(6) if digits else s.zfill(6)


def _resolve_ramdisk_file(filename: str) -> Optional[Path]:
    raw = ""
    try:
        from JohnsonUtil import commonTips as cct
        raw = str(cct.get_ramdisk_path(filename) or "")
    except Exception:
        raw = ""
    if not raw:
        return None
    try:
        from sys_utils import safe_resolve_path
        return Path(safe_resolve_path(raw))
    except Exception:
        return Path(raw)


def _compute_td_counts_vec(closes: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """
    向量化计算严格因果的 DeMark 九转计数 (td_buy, td_sell)。
    closes: (T, N) float64，已完成前向填充的交易日收盘价矩阵（仅包含 < asof_date）。
    """
    t_len, n_stk = closes.shape
    td_buy = np.zeros(n_stk, dtype=np.uint8)
    td_sell = np.zeros(n_stk, dtype=np.uint8)
    if t_len < 5 or n_stk == 0:
        return td_buy, td_sell

    start = max(4, t_len - 20)
    for k in range(start, t_len):
        c_now = closes[k]
        c_4 = closes[k - 4]
        valid = np.isfinite(c_now) & np.isfinite(c_4) & (c_now > 0.0) & (c_4 > 0.0)
        buy_hit = valid & (c_now < c_4)
        sell_hit = valid & (c_now > c_4)
        td_buy = np.where(buy_hit, np.minimum(td_buy + 1, 13), 0).astype(np.uint8)
        td_sell = np.where(sell_hit, np.minimum(td_sell + 1, 13), 0).astype(np.uint8)
    return td_buy, td_sell


@dataclass
class DailyPositionMatrix:
    """对齐到指定 `codes` 顺序的单个交易日严格因果日线定位矩阵（< asof_date）。"""

    asof_date: str
    source_last_date: str
    codes: Tuple[str, ...]
    valid_mask: np.ndarray
    ma5_prev: np.ndarray
    ma10_prev: np.ndarray
    ma20_prev: np.ndarray
    ma_spread_pct: np.ndarray
    ma20_slope_5d_pct: np.ndarray
    bias20_prev_pct: np.ndarray
    prev_close: np.ndarray
    prev_high: np.ndarray
    prev_low: np.ndarray
    prev_high_5d: np.ndarray
    prev_low_5d: np.ndarray
    avg_vol_5d: np.ndarray
    td_buy: np.ndarray
    td_sell: np.ndarray
    hist_pv_2: np.ndarray
    hist_vol_2: np.ndarray
    hist_pv_4: np.ndarray
    hist_vol_4: np.ndarray
    hist_pv_19: np.ndarray
    hist_vol_19: np.ndarray
    entry_gate_ok: np.ndarray
    is_low_reversal: np.ndarray
    # V3 三段式日线蓄势底座（红圈+黄圈+OBV）与预埋结构价位契约（全部可选，兼容旧构造）
    imp_amp_pct: Optional[np.ndarray] = None
    plat_hi: Optional[np.ndarray] = None
    plat_lo: Optional[np.ndarray] = None
    plat_amp_pct: Optional[np.ndarray] = None
    plat_avg_vol: Optional[np.ndarray] = None
    vol_shrink_ratio: Optional[np.ndarray] = None
    higher_low_ok: Optional[np.ndarray] = None
    obv_above_maobv_prev: Optional[np.ndarray] = None
    red_circle_ok: Optional[np.ndarray] = None
    yellow_wake_flag: Optional[np.ndarray] = None
    trigger_break_px: Optional[np.ndarray] = None
    stop_px: Optional[np.ndarray] = None
    tp1_px: Optional[np.ndarray] = None

    def __post_init__(self) -> None:
        n = len(self.codes)
        for attr in ("imp_amp_pct", "plat_hi", "plat_lo", "plat_amp_pct", "plat_avg_vol", "vol_shrink_ratio", "trigger_break_px", "stop_px", "tp1_px"):
            if getattr(self, attr) is None:
                setattr(self, attr, np.zeros(n, dtype=np.float32))
        for attr in ("higher_low_ok", "obv_above_maobv_prev", "red_circle_ok", "yellow_wake_flag"):
            if getattr(self, attr) is None:
                setattr(self, attr, np.zeros(n, dtype=bool))

    def save_npz(self, path: Optional[str | Path] = None) -> Path:
        if path is None:
            resolved = _resolve_ramdisk_file(f"daily_pos_matrix_{self.asof_date}.npz")
            if resolved is None:
                resolved = Path(tempfile.gettempdir()) / f"daily_pos_matrix_{self.asof_date}.npz"
            out_path = resolved
        else:
            out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".npz.tmp")
        with open(tmp, "wb") as fh:
            np.savez_compressed(
                fh,
                asof_date=np.array([self.asof_date]),
                source_last_date=np.array([self.source_last_date]),
                codes=np.array(self.codes, dtype=str),
                valid_mask=self.valid_mask,
                ma5_prev=self.ma5_prev,
                ma10_prev=self.ma10_prev,
                ma20_prev=self.ma20_prev,
                ma_spread_pct=self.ma_spread_pct,
                ma20_slope_5d_pct=self.ma20_slope_5d_pct,
                bias20_prev_pct=self.bias20_prev_pct,
                prev_close=self.prev_close,
                prev_high=self.prev_high,
                prev_low=self.prev_low,
                prev_high_5d=self.prev_high_5d,
                prev_low_5d=self.prev_low_5d,
                avg_vol_5d=self.avg_vol_5d,
                td_buy=self.td_buy,
                td_sell=self.td_sell,
                hist_pv_2=self.hist_pv_2,
                hist_vol_2=self.hist_vol_2,
                hist_pv_4=self.hist_pv_4,
                hist_vol_4=self.hist_vol_4,
                hist_pv_19=self.hist_pv_19,
                hist_vol_19=self.hist_vol_19,
                entry_gate_ok=self.entry_gate_ok,
                is_low_reversal=self.is_low_reversal,
                imp_amp_pct=self.imp_amp_pct,
                plat_hi=self.plat_hi,
                plat_lo=self.plat_lo,
                plat_amp_pct=self.plat_amp_pct,
                plat_avg_vol=self.plat_avg_vol,
                vol_shrink_ratio=self.vol_shrink_ratio,
                higher_low_ok=self.higher_low_ok,
                obv_above_maobv_prev=self.obv_above_maobv_prev,
                red_circle_ok=self.red_circle_ok,
                yellow_wake_flag=self.yellow_wake_flag,
                trigger_break_px=self.trigger_break_px,
                stop_px=self.stop_px,
                tp1_px=self.tp1_px,
            )
        os.replace(str(tmp), str(out_path))
        return out_path

    @classmethod
    def load_npz(cls, path: str | Path) -> "DailyPositionMatrix":
        with np.load(str(path), allow_pickle=False) as d:
            return cls(
                asof_date=str(d["asof_date"][0]),
                source_last_date=str(d["source_last_date"][0]),
                codes=tuple(str(c) for c in d["codes"].tolist()),
                valid_mask=np.asarray(d["valid_mask"], dtype=bool),
                ma5_prev=np.asarray(d["ma5_prev"], dtype=np.float32),
                ma10_prev=np.asarray(d["ma10_prev"], dtype=np.float32),
                ma20_prev=np.asarray(d["ma20_prev"], dtype=np.float32),
                ma_spread_pct=np.asarray(d["ma_spread_pct"], dtype=np.float32),
                ma20_slope_5d_pct=np.asarray(d["ma20_slope_5d_pct"], dtype=np.float32),
                bias20_prev_pct=np.asarray(d["bias20_prev_pct"], dtype=np.float32),
                prev_close=np.asarray(d["prev_close"], dtype=np.float32),
                prev_high=np.asarray(d["prev_high"], dtype=np.float32),
                prev_low=np.asarray(d["prev_low"], dtype=np.float32),
                prev_high_5d=np.asarray(d["prev_high_5d"], dtype=np.float32),
                prev_low_5d=np.asarray(d["prev_low_5d"], dtype=np.float32),
                avg_vol_5d=np.asarray(d["avg_vol_5d"], dtype=np.float32),
                td_buy=np.asarray(d["td_buy"], dtype=np.uint8),
                td_sell=np.asarray(d["td_sell"], dtype=np.uint8),
                hist_pv_2=np.asarray(d["hist_pv_2"], dtype=np.float64),
                hist_vol_2=np.asarray(d["hist_vol_2"], dtype=np.float64),
                hist_pv_4=np.asarray(d["hist_pv_4"], dtype=np.float64),
                hist_vol_4=np.asarray(d["hist_vol_4"], dtype=np.float64),
                hist_pv_19=np.asarray(d["hist_pv_19"], dtype=np.float64),
                hist_vol_19=np.asarray(d["hist_vol_19"], dtype=np.float64),
                entry_gate_ok=np.asarray(d["entry_gate_ok"], dtype=bool),
                is_low_reversal=np.asarray(d["is_low_reversal"], dtype=bool),
                imp_amp_pct=np.asarray(d["imp_amp_pct"], dtype=np.float32) if "imp_amp_pct" in d.files else None,
                plat_hi=np.asarray(d["plat_hi"], dtype=np.float32) if "plat_hi" in d.files else None,
                plat_lo=np.asarray(d["plat_lo"], dtype=np.float32) if "plat_lo" in d.files else None,
                plat_amp_pct=np.asarray(d["plat_amp_pct"], dtype=np.float32) if "plat_amp_pct" in d.files else None,
                plat_avg_vol=np.asarray(d["plat_avg_vol"], dtype=np.float32) if "plat_avg_vol" in d.files else None,
                vol_shrink_ratio=np.asarray(d["vol_shrink_ratio"], dtype=np.float32) if "vol_shrink_ratio" in d.files else None,
                higher_low_ok=np.asarray(d["higher_low_ok"], dtype=bool) if "higher_low_ok" in d.files else None,
                obv_above_maobv_prev=np.asarray(d["obv_above_maobv_prev"], dtype=bool) if "obv_above_maobv_prev" in d.files else None,
                red_circle_ok=np.asarray(d["red_circle_ok"], dtype=bool) if "red_circle_ok" in d.files else None,
                yellow_wake_flag=np.asarray(d["yellow_wake_flag"], dtype=bool) if "yellow_wake_flag" in d.files else None,
                trigger_break_px=np.asarray(d["trigger_break_px"], dtype=np.float32) if "trigger_break_px" in d.files else None,
                stop_px=np.asarray(d["stop_px"], dtype=np.float32) if "stop_px" in d.files else None,
                tp1_px=np.asarray(d["tp1_px"], dtype=np.float32) if "tp1_px" in d.files else None,
            )


class DailyHistoryCube:
    """
    全市场日线 OHLCVA 立方体 `(T_days, N_codes)`，支持：
    - 秒级加载 `G:\\tdx_all_df_300.h5`；
    - 从 `minute_kline_cache.pkl` 合成补齐缺失的最近交易日；
    - 任意历史截止日 `asof_date` 的严格因果切片 `slice_for_day()`。
    """

    def __init__(
        self,
        dates: List[str],
        codes: Tuple[str, ...],
        open_m: np.ndarray,
        high_m: np.ndarray,
        low_m: np.ndarray,
        close_m: np.ndarray,
        vol_m: np.ndarray,
        amount_m: np.ndarray,
        source: str = "hdf5",
    ):
        self.dates: List[str] = list(dates)
        self.codes: Tuple[str, ...] = tuple(codes)
        self.code_to_idx: Dict[str, int] = {c: i for i, c in enumerate(self.codes)}
        self.open: np.ndarray = np.asarray(open_m, dtype=np.float32)
        self.high: np.ndarray = np.asarray(high_m, dtype=np.float32)
        self.low: np.ndarray = np.asarray(low_m, dtype=np.float32)
        self.close: np.ndarray = np.asarray(close_m, dtype=np.float32)
        self.vol: np.ndarray = np.asarray(vol_m, dtype=np.float64)
        self.amount: np.ndarray = np.asarray(amount_m, dtype=np.float64)
        self.source: str = source

    @classmethod
    def from_hdf5(
        cls,
        path: Optional[str | Path] = None,
        *,
        max_days: int = 80,
    ) -> "DailyHistoryCube":
        """从 RAMDisk `tdx_all_df_300.h5`（或指定 H5）秒级构建全市场日线立方体。"""
        candidates: List[Path] = []
        if path is not None:
            candidates.append(Path(path))
        else:
            for fn in ("tdx_all_df_300.h5", "tdx_all_df_900.h5", "tdx_last_df.h5"):
                p = _resolve_ramdisk_file(fn)
                if p is not None:
                    candidates.append(p)
        target: Optional[Path] = next((p for p in candidates if p.is_file()), None)
        if target is None:
            raise FileNotFoundError(f"未找到可用日线 HDF5 缓存: {candidates}")

        # 优先使用 SafeHDFStore 获取跨进程文件锁 + 全局 _HDF_GLOBAL_LOCK 保护，杜绝 Windows 下 hdf5.dll 并发 segfault
        SafeHDFStore = None
        try:
            from JSONData.tdx_hdf5_api import SafeHDFStore as _SafeHDFStore
            SafeHDFStore = _SafeHDFStore
        except Exception:
            SafeHDFStore = None

        if SafeHDFStore is not None:
            with SafeHDFStore(str(target), mode="r", lock_timeout=10.0) as st:
                keys = st.keys()
                if not keys:
                    raise ValueError(f"HDF5 无数据表: {target}")
                df = st[keys[0]]
        else:
            with _H5_LOCK:
                with pd.HDFStore(str(target), mode="r") as st:
                    keys = st.keys()
                    if not keys:
                        raise ValueError(f"HDF5 无数据表: {target}")
                    df = st[keys[0]]

        if df is None or df.empty:
            raise ValueError(f"HDF5 数据表为空: {target}")

        # 归一化 (code, date) 索引
        if isinstance(df.index, pd.MultiIndex) and {"code", "date"}.issubset(set(df.index.names)):
            raw_codes = df.index.get_level_values("code").astype(str).map(_norm_code6)
            raw_dates = pd.to_datetime(df.index.get_level_values("date")).strftime("%Y-%m-%d")
        elif "code" in df.columns and "date" in df.columns:
            raw_codes = df["code"].astype(str).map(_norm_code6)
            raw_dates = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        else:
            raise ValueError(f"无法识别 HDF5 索引/列结构: index={df.index.names}, cols={list(df.columns)[:10]}")

        work = pd.DataFrame({
            "code": raw_codes.to_numpy() if hasattr(raw_codes, "to_numpy") else np.asarray(raw_codes),
            "date": raw_dates.to_numpy() if hasattr(raw_dates, "to_numpy") else np.asarray(raw_dates),
            "open": pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype=np.float32),
            "high": pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=np.float32),
            "low": pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=np.float32),
            "close": pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=np.float32),
            "vol": pd.to_numeric(df["vol"] if "vol" in df.columns else df.get("volume", 0.0), errors="coerce").to_numpy(dtype=np.float64),
            "amount": pd.to_numeric(df["amount"], errors="coerce").to_numpy(dtype=np.float64) if "amount" in df.columns else np.nan,
        })
        work = work.dropna(subset=["close"])
        work = work[work["close"] > 0.0]
        work = work.drop_duplicates(subset=["code", "date"], keep="last")

        all_dates = sorted(work["date"].unique().tolist())
        if max_days > 0 and len(all_dates) > max_days:
            all_dates = all_dates[-max_days:]
            work = work[work["date"].isin(set(all_dates))]

        all_codes = tuple(sorted(work["code"].unique().tolist()))
        date_to_r = {d: i for i, d in enumerate(all_dates)}
        code_to_c = {c: i for i, c in enumerate(all_codes)}
        t_len, n_stk = len(all_dates), len(all_codes)

        rr = work["date"].map(date_to_r).to_numpy(dtype=np.int32)
        cc = work["code"].map(code_to_c).to_numpy(dtype=np.int32)

        open_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        high_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        low_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        close_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        vol_m = np.zeros((t_len, n_stk), dtype=np.float64)
        amt_m = np.zeros((t_len, n_stk), dtype=np.float64)

        open_m[rr, cc] = work["open"].to_numpy(dtype=np.float32)
        high_m[rr, cc] = work["high"].to_numpy(dtype=np.float32)
        low_m[rr, cc] = work["low"].to_numpy(dtype=np.float32)
        close_m[rr, cc] = work["close"].to_numpy(dtype=np.float32)
        v_arr = np.nan_to_num(work["vol"].to_numpy(dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        a_arr = work["amount"].to_numpy(dtype=np.float64)
        c_arr = work["close"].to_numpy(dtype=np.float64)
        # 缺失 amount 用 close * vol 估算，避免 0 污染均价
        a_arr = np.where(np.isfinite(a_arr) & (a_arr > 0.0), a_arr, c_arr * np.maximum(v_arr, 0.0))

        # 自动单位校验（确保元/股）
        sample_mask = (v_arr > 0.0) & (a_arr > 0.0) & (c_arr > 0.0)
        if np.any(sample_mask):
            ratios = a_arr[sample_mask] / v_arr[sample_mask] / c_arr[sample_mask]
            med_r = float(np.median(ratios))
            if med_r > 20.0:
                a_arr = a_arr / 100.0
            elif med_r < 0.05:
                a_arr = a_arr * 100.0

        vol_m[rr, cc] = np.maximum(v_arr, 0.0)
        amt_m[rr, cc] = np.maximum(a_arr, 0.0)
        return cls(
            dates=all_dates, codes=all_codes,
            open_m=open_m, high_m=high_m, low_m=low_m, close_m=close_m,
            vol_m=vol_m, amount_m=amt_m, source=str(target),
        )

    @classmethod
    def from_tdx_lday(
        cls,
        codes: Optional[Sequence[str]] = None,
        *,
        max_days: int = 80,
        tdx_dir: Optional[str] = None,
        max_workers: int = 8,
    ) -> "DailyHistoryCube":
        """兜底：从本地 TDX vipdoc/{sh,sz,bj}/lday/*.day 尾部二进制读取近 N 日日线。"""
        if not tdx_dir:
            from JohnsonUtil import commonTips as cct
            tdx_dir = cct.get_tdx_dir()
        vip = os.path.join(tdx_dir, "vipdoc")
        want_set = {_norm_code6(c) for c in codes} if codes else None
        files: List[Tuple[str, str]] = []
        for mkt in ("sh", "sz", "bj"):
            d = os.path.join(vip, mkt, "lday")
            if not os.path.isdir(d):
                continue
            for fp in glob.glob(os.path.join(d, "*.day")):
                bn = os.path.basename(fp)
                c6 = _norm_code6(bn[2:-4] if len(bn) > 6 else bn[:-4])
                if want_set is not None and c6 not in want_set:
                    continue
                files.append((c6, fp))

        dt = np.dtype([
            ("date", "<i4"), ("open", "<i4"), ("high", "<i4"), ("low", "<i4"),
            ("close", "<i4"), ("amount", "<f4"), ("vol", "<i4"), ("res", "<i4"),
        ])

        def _read_one(item: Tuple[str, str]):
            c6, fp = item
            try:
                sz = os.path.getsize(fp)
                if sz < 32:
                    return None
                take = min(sz // 32, max_days)
                with open(fp, "rb") as fh:
                    fh.seek(sz - take * 32)
                    arr = np.frombuffer(fh.read(take * 32), dtype=dt)
                if len(arr) == 0:
                    return None
                return c6, arr
            except OSError:
                return None

        parsed: List[Tuple[str, np.ndarray]] = []
        with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as ex:
            for res in ex.map(_read_one, files):
                if res is not None:
                    parsed.append(res)

        all_dates_int = sorted({int(d) for _, arr in parsed for d in arr["date"].tolist()})[-max_days:]
        all_dates = [f"{d // 10000:04d}-{(d // 100) % 100:02d}-{d % 100:02d}" for d in all_dates_int]
        date_to_r = {d: i for i, d in enumerate(all_dates_int)}
        all_codes = tuple(sorted({c for c, _ in parsed}))
        code_to_c = {c: i for i, c in enumerate(all_codes)}
        t_len, n_stk = len(all_dates), len(all_codes)

        open_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        high_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        low_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        close_m = np.full((t_len, n_stk), np.nan, dtype=np.float32)
        vol_m = np.zeros((t_len, n_stk), dtype=np.float64)
        amt_m = np.zeros((t_len, n_stk), dtype=np.float64)

        for c6, arr in parsed:
            ci = code_to_c[c6]
            for row in arr:
                ri = date_to_r.get(int(row["date"]))
                if ri is None:
                    continue
                open_m[ri, ci] = float(row["open"]) / 100.0
                high_m[ri, ci] = float(row["high"]) / 100.0
                low_m[ri, ci] = float(row["low"]) / 100.0
                close_m[ri, ci] = float(row["close"]) / 100.0
                vol_m[ri, ci] = max(0.0, float(row["vol"]))
                amt_m[ri, ci] = max(0.0, float(row["amount"]))

        return cls(
            dates=all_dates, codes=all_codes,
            open_m=open_m, high_m=high_m, low_m=low_m, close_m=close_m,
            vol_m=vol_m, amount_m=amt_m, source=f"tdx_lday:{vip}",
        )

    def append_or_synthesize_from_minute_cache(
        self,
        minute_cache: Dict[str, Any],
        *,
        target_days: Optional[Sequence[str]] = None,
    ) -> List[str]:
        """
        从 minute_kline_cache.pkl 聚合 (O,H,L,C,sum(V),sum(A)) 补齐缺失交易日，
        支持盘后/次日无需等 tdd 刷新即可将最新交易日纳入日线立方体。
        """
        if not isinstance(minute_cache, dict) or not minute_cache:
            return []
        store = minute_cache.get("data") if isinstance(minute_cache.get("data"), dict) else minute_cache
        existing_set = set(self.dates)
        want_set = set(target_days) if target_days else None

        # 按 day -> code 汇总
        agg: Dict[str, Dict[str, Tuple[float, float, float, float, float, float]]] = {}
        for raw_c, arr in store.items():
            if arr is None or len(arr) == 0:
                continue
            names = getattr(getattr(arr, "dtype", None), "names", None) or ()
            if "time" not in names or "close" not in names:
                continue
            c6 = _norm_code6(raw_c)
            has_amt = "amount" in names
            ts_arr = arr["time"].astype(np.int64)
            valid_t = ts_arr > 0
            if not np.any(valid_t):
                continue
            sub = arr[valid_t]
            t_sec = np.where(sub["time"] > 5e11, sub["time"] / 1000.0, sub["time"].astype(np.float64))
            # 快速按 UTC+8 交易日分组
            day_ints = ((t_sec + 8 * 3600.0) // 86400.0).astype(np.int64)
            for di in np.unique(day_ints):
                dt_obj = datetime.date(1970, 1, 1) + datetime.timedelta(days=int(di))
                ds = dt_obj.strftime("%Y-%m-%d")
                if want_set is not None and ds not in want_set:
                    continue
                if want_set is None and ds in existing_set:
                    continue
                m = day_ints == di
                rows_d = sub[m]
                cls_d = np.asarray(rows_d["close"], dtype=np.float64)
                fin = np.isfinite(cls_d) & (cls_d > 0.0)
                if not np.any(fin):
                    continue
                rows_d = rows_d[fin]
                cls_d = cls_d[fin]
                op_d = float(rows_d["open"][0]) if "open" in names and float(rows_d["open"][0]) > 0 else float(cls_d[0])
                hi_d = float(np.nanmax(rows_d["high"])) if "high" in names else float(np.nanmax(cls_d))
                lo_d = float(np.nanmin(rows_d["low"])) if "low" in names else float(np.nanmin(cls_d))
                cl_d = float(cls_d[-1])
                vl_d = float(np.nansum(rows_d["volume"])) if "volume" in names else 0.0
                am_d = float(np.nansum(rows_d["amount"])) if has_amt else float(np.nansum(cls_d * rows_d["volume"])) if "volume" in names else 0.0
                agg.setdefault(ds, {})[c6] = (op_d, hi_d, lo_d, cl_d, max(0.0, vl_d), max(0.0, am_d))

        if not agg:
            return []

        synth_days = sorted(agg.keys())
        # 扩展 codes 若有新股
        new_codes = sorted({c for d_map in agg.values() for c in d_map.keys() if c not in self.code_to_idx})
        if new_codes:
            t_old, n_old = self.close.shape
            n_add = len(new_codes)
            self.codes = self.codes + tuple(new_codes)
            for idx_add, c in enumerate(new_codes):
                self.code_to_idx[c] = n_old + idx_add
            self.open = np.hstack([self.open, np.full((t_old, n_add), np.nan, dtype=np.float32)])
            self.high = np.hstack([self.high, np.full((t_old, n_add), np.nan, dtype=np.float32)])
            self.low = np.hstack([self.low, np.full((t_old, n_add), np.nan, dtype=np.float32)])
            self.close = np.hstack([self.close, np.full((t_old, n_add), np.nan, dtype=np.float32)])
            self.vol = np.hstack([self.vol, np.zeros((t_old, n_add), dtype=np.float64)])
            self.amount = np.hstack([self.amount, np.zeros((t_old, n_add), dtype=np.float64)])

        n_stk = len(self.codes)
        date_to_r = {d: i for i, d in enumerate(self.dates)}
        added_rows = []
        for ds in synth_days:
            d_map = agg[ds]
            if ds in date_to_r:
                ri = date_to_r[ds]
                for c6, (o, h, l, c, v, a) in d_map.items():
                    ci = self.code_to_idx[c6]
                    self.open[ri, ci] = o
                    self.high[ri, ci] = h
                    self.low[ri, ci] = l
                    self.close[ri, ci] = c
                    self.vol[ri, ci] = v
                    self.amount[ri, ci] = a
            else:
                r_o = np.full(n_stk, np.nan, dtype=np.float32)
                r_h = np.full(n_stk, np.nan, dtype=np.float32)
                r_l = np.full(n_stk, np.nan, dtype=np.float32)
                r_c = np.full(n_stk, np.nan, dtype=np.float32)
                r_v = np.zeros(n_stk, dtype=np.float64)
                r_a = np.zeros(n_stk, dtype=np.float64)
                for c6, (o, h, l, c, v, a) in d_map.items():
                    ci = self.code_to_idx[c6]
                    r_o[ci], r_h[ci], r_l[ci], r_c[ci], r_v[ci], r_a[ci] = o, h, l, c, v, a
                added_rows.append((ds, r_o, r_h, r_l, r_c, r_v, r_a))

        if added_rows:
            for ds, r_o, r_h, r_l, r_c, r_v, r_a in added_rows:
                self.dates.append(ds)
                self.open = np.vstack([self.open, r_o])
                self.high = np.vstack([self.high, r_h])
                self.low = np.vstack([self.low, r_l])
                self.close = np.vstack([self.close, r_c])
                self.vol = np.vstack([self.vol, r_v])
                self.amount = np.vstack([self.amount, r_a])
            order = np.argsort(np.array(self.dates, dtype=str))
            self.dates = [self.dates[i] for i in order]
            self.open = self.open[order]
            self.high = self.high[order]
            self.low = self.low[order]
            self.close = self.close[order]
            self.vol = self.vol[order]
            self.amount = self.amount[order]

        return synth_days

    def slice_for_day(self, codes: Sequence[str], asof_date: str) -> DailyPositionMatrix:
        """
        严格因果切片：仅使用 `date < asof_date` 的已完成日线，计算对齐到 `codes` 的 DailyPositionMatrix。
        """
        norm_codes = tuple(_norm_code6(c) for c in codes)
        n_out = len(norm_codes)
        day_indices = [i for i, d in enumerate(self.dates) if d < asof_date]

        zeros_f32 = lambda: np.zeros(n_out, dtype=np.float32)
        zeros_f64 = lambda: np.zeros(n_out, dtype=np.float64)
        if not day_indices or n_out == 0:
            return DailyPositionMatrix(
                asof_date=asof_date, source_last_date="", codes=norm_codes,
                valid_mask=np.zeros(n_out, dtype=bool),
                ma5_prev=zeros_f32(), ma10_prev=zeros_f32(), ma20_prev=zeros_f32(),
                ma_spread_pct=zeros_f32(), ma20_slope_5d_pct=zeros_f32(), bias20_prev_pct=zeros_f32(),
                prev_close=zeros_f32(), prev_high=zeros_f32(), prev_low=zeros_f32(),
                prev_high_5d=zeros_f32(), prev_low_5d=zeros_f32(), avg_vol_5d=zeros_f32(),
                td_buy=np.zeros(n_out, dtype=np.uint8), td_sell=np.zeros(n_out, dtype=np.uint8),
                hist_pv_2=zeros_f64(), hist_vol_2=zeros_f64(),
                hist_pv_4=zeros_f64(), hist_vol_4=zeros_f64(),
                hist_pv_19=zeros_f64(), hist_vol_19=zeros_f64(),
                entry_gate_ok=np.zeros(n_out, dtype=bool),
                is_low_reversal=np.zeros(n_out, dtype=bool),
            )

        r_idx = np.asarray(day_indices, dtype=np.int32)
        src_last = self.dates[day_indices[-1]]
        col_idx = np.array([self.code_to_idx.get(c, -1) for c in norm_codes], dtype=np.int32)
        present = col_idx >= 0
        safe_cols = np.where(present, col_idx, 0)

        t_sub = len(r_idx)
        c_sub = self.close[r_idx][:, safe_cols].astype(np.float64)
        h_sub = self.high[r_idx][:, safe_cols].astype(np.float64)
        l_sub = self.low[r_idx][:, safe_cols].astype(np.float64)
        v_sub = self.vol[r_idx][:, safe_cols].astype(np.float64)
        a_sub = self.amount[r_idx][:, safe_cols].astype(np.float64)
        if not np.all(present):
            c_sub[:, ~present] = np.nan
            h_sub[:, ~present] = np.nan
            l_sub[:, ~present] = np.nan
            v_sub[:, ~present] = 0.0
            a_sub[:, ~present] = 0.0

        # 对停牌缺口做前向填充以便计算连续 MA 与 TD 九转
        c_ff = pd.DataFrame(c_sub).ffill().to_numpy(dtype=np.float64)
        h_ff = pd.DataFrame(h_sub).ffill().to_numpy(dtype=np.float64)
        l_ff = pd.DataFrame(l_sub).ffill().to_numpy(dtype=np.float64)

        prev_c = np.nan_to_num(c_ff[-1], nan=0.0)
        prev_h = np.nan_to_num(h_ff[-1], nan=0.0)
        prev_l = np.nan_to_num(l_ff[-1], nan=0.0)
        valid_mask = present & np.isfinite(c_ff[-1]) & (prev_c > 0.0)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            ma5 = np.nan_to_num(np.nanmean(c_ff[-min(5, t_sub):], axis=0), nan=0.0)
            ma10 = np.nan_to_num(np.nanmean(c_ff[-min(10, t_sub):], axis=0), nan=0.0)
            ma20 = np.nan_to_num(np.nanmean(c_ff[-min(20, t_sub):], axis=0), nan=0.0)

            # 5 日前 MA20 计算斜率
            if t_sub >= 6:
                end_6 = t_sub - 5
                start_6 = max(0, end_6 - 20)
                ma20_6 = np.nan_to_num(np.nanmean(c_ff[start_6:end_6], axis=0), nan=0.0)
            else:
                ma20_6 = ma20

            mx_ma = np.maximum(np.maximum(ma5, ma10), ma20)
            mn_ma = np.minimum(np.minimum(ma5, ma10), ma20)
            safe_m20 = np.where(ma20 > 0.0, ma20, 1.0)
            safe_m20_6 = np.where(ma20_6 > 0.0, ma20_6, safe_m20)

            ma_spread_pct = np.where(valid_mask & (ma20 > 0.0), (mx_ma - mn_ma) / safe_m20 * 100.0, 99.0)
            ma20_slope_5d_pct = np.where(valid_mask & (ma20_6 > 0.0), (ma20 / safe_m20_6 - 1.0) * 100.0, 0.0)
            bias20_prev_pct = np.where(valid_mask & (ma20 > 0.0), (prev_c / safe_m20 - 1.0) * 100.0, 0.0)

            h5_slice = h_ff[-min(5, t_sub):]
            l5_slice = l_ff[-min(5, t_sub):]
            prev_h5 = np.nan_to_num(np.nanmax(h5_slice, axis=0), nan=0.0)
            prev_l5 = np.nan_to_num(np.nanmin(l5_slice, axis=0), nan=0.0)

            v5_slice = v_sub[-min(5, t_sub):]
            v5_pos = np.where(v5_slice > 0.0, v5_slice, np.nan)
            with np.errstate(all="ignore"):
                avg_vol_5d = np.nan_to_num(np.nanmean(v5_pos, axis=0), nan=0.0)

        td_buy, td_sell = _compute_td_counts_vec(c_ff)

        hist_pv_2 = np.nansum(a_sub[-min(2, t_sub):], axis=0)
        hist_vol_2 = np.nansum(v_sub[-min(2, t_sub):], axis=0)
        hist_pv_4 = np.nansum(a_sub[-min(4, t_sub):], axis=0)
        hist_vol_4 = np.nansum(v_sub[-min(4, t_sub):], axis=0)
        hist_pv_19 = np.nansum(a_sub[-min(19, t_sub):], axis=0)
        hist_vol_19 = np.nansum(v_sub[-min(19, t_sub):], axis=0)

        entry_gate_ok = valid_mask & (td_sell < 7) & (bias20_prev_pct <= 7.5)
        is_low_reversal = valid_mask & ((td_buy >= 5) | (bias20_prev_pct <= -3.5))

        # V3 三段式日线蓄势底座（红圈+黄圈+OBV）与预埋结构价位契约（严格仅用 < asof_date）
        imp_amp_pct = np.zeros(n_out, dtype=np.float64)
        plat_hi = np.zeros(n_out, dtype=np.float64)
        plat_lo = np.zeros(n_out, dtype=np.float64)
        plat_amp_pct = np.zeros(n_out, dtype=np.float64)
        plat_avg_vol = np.zeros(n_out, dtype=np.float64)
        vol_shrink_ratio = np.zeros(n_out, dtype=np.float64)
        higher_low_ok = np.zeros(n_out, dtype=bool)
        obv_above_maobv_prev = np.zeros(n_out, dtype=bool)
        red_circle_ok = np.zeros(n_out, dtype=bool)
        yellow_wake_flag = np.zeros(n_out, dtype=bool)
        trigger_break_px = np.zeros(n_out, dtype=np.float64)
        stop_px = np.zeros(n_out, dtype=np.float64)
        tp1_px = np.zeros(n_out, dtype=np.float64)

        if t_sub >= 15:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                with np.errstate(all="ignore"):
                    v_pos_all = np.where(v_sub > 0.0, v_sub, np.nan)
                    iw_end = max(5, t_sub - 5)
                    iw_start = max(0, t_sub - 30)
                    imp_hi = np.nan_to_num(np.nanmax(h_ff[iw_start:iw_end], axis=0), nan=0.0)
                    imp_lo = np.nan_to_num(np.nanmin(l_ff[iw_start:iw_end], axis=0), nan=0.0)
                    imp_vp = np.nan_to_num(np.nanmax(v_pos_all[iw_start:iw_end], axis=0), nan=0.0)

                    pw_start = max(0, t_sub - 9)
                    plat_hi = np.nan_to_num(np.nanmax(c_ff[pw_start:t_sub], axis=0), nan=0.0)
                    plat_lo = np.nan_to_num(np.nanmin(c_ff[pw_start:t_sub], axis=0), nan=0.0)
                    plat_avg_vol = np.nan_to_num(np.nanmean(v_pos_all[pw_start:t_sub], axis=0), nan=0.0)

                    imp_amp_pct = np.where(imp_lo > 0.0, (imp_hi / imp_lo - 1.0) * 100.0, 0.0)
                    plat_amp_pct = np.where(plat_lo > 0.0, (plat_hi / plat_lo - 1.0) * 100.0, 0.0)
                    vol_shrink_ratio = np.where(imp_vp > 0.0, plat_avg_vol / imp_vp, 0.0)
                    higher_low_ok = (imp_lo > 0.0) & (plat_lo >= imp_lo * 1.015)

                    # 严格因果日线 OBV / MAOBV(30)
                    sign_c = np.zeros_like(c_ff)
                    sign_c[1:] = np.where(
                        np.isfinite(c_ff[1:]) & np.isfinite(c_ff[:-1]) & (c_ff[1:] > c_ff[:-1]),
                        1.0,
                        np.where(np.isfinite(c_ff[1:]) & np.isfinite(c_ff[:-1]) & (c_ff[1:] < c_ff[:-1]), -1.0, 0.0),
                    )
                    v_clean = np.where(np.isfinite(v_sub) & (v_sub > 0.0), v_sub, 0.0)
                    obv_mat = np.cumsum(sign_c * v_clean, axis=0)
                    obv_last = obv_mat[-1]
                    obv_prev2 = obv_mat[-2] if t_sub >= 2 else obv_last
                    maobv_last = np.nan_to_num(np.nanmean(obv_mat[-min(30, t_sub):], axis=0), nan=0.0)
                    obv_above_maobv_prev = valid_mask & (obv_last >= maobv_last)

                    red_circle_ok = (
                        valid_mask
                        & entry_gate_ok
                        & (imp_amp_pct >= 10.0)
                        & (plat_amp_pct <= 10.0)
                        & (vol_shrink_ratio <= 0.65)
                        & higher_low_ok
                        & (bias20_prev_pct >= -4.5)
                        & (bias20_prev_pct <= 5.5)
                    )

                    v_last3_max = np.nan_to_num(np.nanmax(v_sub[-min(3, t_sub):], axis=0), nan=0.0)
                    c_last3_min = np.nan_to_num(np.nanmin(c_ff[-min(3, t_sub):], axis=0), nan=0.0)
                    wake_vol = (plat_avg_vol > 0.0) & (v_last3_max >= plat_avg_vol * 1.25) & (c_last3_min >= plat_lo * 0.985)
                    wake_obv = (obv_last >= maobv_last * 0.96) & (obv_last >= obv_prev2)
                    yellow_wake_flag = red_circle_ok & (wake_vol | wake_obv)

                    trigger_break_px = np.where(valid_mask & (plat_hi > 0.0), plat_hi * 1.005, 0.0)
                    stop_px = np.where(
                        valid_mask & (plat_lo > 0.0),
                        np.minimum(trigger_break_px * 0.965, plat_lo * 0.975),
                        0.0,
                    )
                    tp1_px = np.where(trigger_break_px > 0.0, trigger_break_px * 1.045, 0.0)

        return DailyPositionMatrix(
            asof_date=asof_date,
            source_last_date=src_last,
            codes=norm_codes,
            valid_mask=valid_mask,
            ma5_prev=ma5.astype(np.float32),
            ma10_prev=ma10.astype(np.float32),
            ma20_prev=ma20.astype(np.float32),
            ma_spread_pct=ma_spread_pct.astype(np.float32),
            ma20_slope_5d_pct=ma20_slope_5d_pct.astype(np.float32),
            bias20_prev_pct=bias20_prev_pct.astype(np.float32),
            prev_close=prev_c.astype(np.float32),
            prev_high=prev_h.astype(np.float32),
            prev_low=prev_l.astype(np.float32),
            prev_high_5d=prev_h5.astype(np.float32),
            prev_low_5d=prev_l5.astype(np.float32),
            avg_vol_5d=avg_vol_5d.astype(np.float32),
            td_buy=td_buy,
            td_sell=td_sell,
            hist_pv_2=hist_pv_2,
            hist_vol_2=hist_vol_2,
            hist_pv_4=hist_pv_4,
            hist_vol_4=hist_vol_4,
            hist_pv_19=hist_pv_19,
            hist_vol_19=hist_vol_19,
            entry_gate_ok=entry_gate_ok,
            is_low_reversal=is_low_reversal,
            imp_amp_pct=imp_amp_pct.astype(np.float32),
            plat_hi=plat_hi.astype(np.float32),
            plat_lo=plat_lo.astype(np.float32),
            plat_amp_pct=plat_amp_pct.astype(np.float32),
            plat_avg_vol=plat_avg_vol.astype(np.float32),
            vol_shrink_ratio=vol_shrink_ratio.astype(np.float32),
            higher_low_ok=higher_low_ok,
            obv_above_maobv_prev=obv_above_maobv_prev,
            red_circle_ok=red_circle_ok,
            yellow_wake_flag=yellow_wake_flag,
            trigger_break_px=trigger_break_px.astype(np.float32),
            stop_px=stop_px.astype(np.float32),
            tp1_px=tp1_px.astype(np.float32),
        )

# -*- coding: utf-8 -*-
"""
ats/fusion/tide_main_uptrend.py
-------------------------------
与超短「🐎 V3钟摆」「⚡ 超跌反攻」严格区隔的独立长周期趋势引擎：
「📈 主升结构（日线筑底拐头启动 → 多头回踩低吸 → 上升通道延续 → 高位乖离警示）」。

核心原则：
1. 严格因果：盘前日线档案仅读取 `< target_day` 的已完成日线；盘中槽位 `eff_slot` 仅读取 `<= eff_slot` 数据。
2. 纯 NumPy 矢量化：5,234 股 × 80 日建档耗时 < 50ms，支持 `.npz` 原子缓存与零 IO `aligned_to()`。
3. 零裸路径推导：统一使用 `sys_utils.get_app_root()` 与 `sys_utils.safe_resolve_path()`。
4. 明确区分阶段：
   - 🚀底转主升：底部均线粘合拐头、低点抬高、放量突破 20 日线/平台（如 000158 11-18、600410 11-13）
   - 🎯主升回踩：多头趋势确立后回踩 MA5/MA10/MA20 低乖离缩量企稳（止损清晰、最不易被洗出）
   - 📈通道主升：沿 MA5>MA10>MA20 稳步上行、高 R² 线性度、未过热
   - ⚠️高位乖离：短期乖离过大或距底涨幅过高，提示防追高（勾选「仅可买」自动过滤）
   - 🔒主升封板：已封死涨停（勾选「仅可买」自动过滤）
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

# 六态阶段常量
STAGE_NONE = 0
STAGE_BASE_BREAKOUT = 1
STAGE_TREND_PULLBACK = 2
STAGE_CHANNEL_UPTREND = 3
STAGE_OVEREXTENDED = 4
STAGE_SEALED = 5

STAGE_LABELS: Dict[int, str] = {
    STAGE_NONE: "",
    STAGE_BASE_BREAKOUT: "🚀底转主升",
    STAGE_TREND_PULLBACK: "🎯主升回踩",
    STAGE_CHANNEL_UPTREND: "📈通道主升",
    STAGE_OVEREXTENDED: "⚠️高位乖离",
    STAGE_SEALED: "🔒主升封板",
}

STAGE_PRIORITY: Dict[int, int] = {
    STAGE_TREND_PULLBACK: 1,
    STAGE_BASE_BREAKOUT: 2,
    STAGE_CHANNEL_UPTREND: 3,
    STAGE_SEALED: 4,
    STAGE_OVEREXTENDED: 5,
    STAGE_NONE: 9,
}

_EXTRA_BROAD_CONCEPTS: Tuple[str, ...] = (
    "机器人概念", "芯片概念", "华为概念", "新能源汽车", "人工智能",
    "新能源车", "国产芯片", "西部大开发", "专精特新", "创投",
    "数字经济", "物联网", "工业互联网", "消费电子概念", "锂电池概念",
    "军民融合", "无人机", "车联网", "智能家居", "大数据",
)


def _get_broad_keywords() -> Tuple[str, ...]:
    try:
        from ats.fusion.tide_water_and_race import BROAD_UMBRELLA_KEYWORDS
        return tuple(dict.fromkeys((*BROAD_UMBRELLA_KEYWORDS, *_EXTRA_BROAD_CONCEPTS)))
    except Exception:
        return _EXTRA_BROAD_CONCEPTS


def _limit_pct_for_code(code: str, name: str = "") -> float:
    nm = str(name or "").upper()
    if "ST" in nm:
        return 4.8
    c = str(code or "").strip().split(".")[0].zfill(6)
    if c.startswith(("920", "8", "4")):
        return 29.5
    if c.startswith(("300", "301", "688", "689")):
        return 19.7
    return 9.7


def main_uptrend_npz_path(day: str) -> Path:
    """获取指定交易日的主升结构档案 NPZ 缓存路径（优先 RAMDisk，兜底 app_root/logs/signal_tracking）。"""
    d_str = str(day or "")[:10]
    fname = f"main_uptrend_matrix_{d_str}.npz"
    try:
        from JohnsonUtil import commonTips as cct
        from sys_utils import safe_resolve_path
        raw = str(cct.get_ramdisk_path(fname) or "").strip()
        if raw:
            return Path(safe_resolve_path(raw))
    except Exception:
        pass
    from sys_utils import get_app_root
    return Path(get_app_root()) / "logs" / "signal_tracking" / fname


def _ffill_2d(arr: np.ndarray) -> np.ndarray:
    out = np.asarray(arr, dtype=np.float64)
    if out.ndim != 2 or out.shape[0] == 0 or out.shape[1] == 0:
        return out
    mask = np.isfinite(out)
    idx = np.where(mask, np.arange(out.shape[0])[:, None], 0)
    np.maximum.accumulate(idx, axis=0, out=idx)
    filled = out[idx, np.arange(out.shape[1])[None, :]]
    # 若某只股票开头全是 NaN，保持 NaN
    has_seen = np.maximum.accumulate(mask.astype(np.uint8), axis=0) > 0
    return np.where(has_seen, filled, np.nan)


def _rolling_mean_2d(arr: np.ndarray, win: int) -> np.ndarray:
    t_len, n_stk = arr.shape
    if t_len < win or win <= 0:
        return np.full((t_len, n_stk), np.nan, dtype=np.float64)
    fin = np.isfinite(arr)
    vals = np.where(fin, arr, 0.0)
    cs = np.vstack([np.zeros((1, n_stk), dtype=np.float64), np.cumsum(vals, axis=0)])
    cnt = np.vstack([np.zeros((1, n_stk), dtype=np.float64), np.cumsum(fin.astype(np.float64), axis=0)])
    s = cs[win:] - cs[:-win]
    k = cnt[win:] - cnt[:-win]
    min_k = max(1, int(win * 0.75))
    out = np.full((t_len, n_stk), np.nan, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        out[win - 1:] = np.where(k >= min_k, s / np.maximum(k, 1.0), np.nan)
    return out


def _nanmin_axis0(arr: np.ndarray) -> np.ndarray:
    if arr.shape[0] == 0:
        return np.full(arr.shape[1], np.nan, dtype=np.float64)
    safe = np.where(np.isfinite(arr), arr, np.inf)
    res = np.min(safe, axis=0)
    return np.where(np.isfinite(res), res, np.nan)


def _nanmax_axis0(arr: np.ndarray) -> np.ndarray:
    if arr.shape[0] == 0:
        return np.full(arr.shape[1], np.nan, dtype=np.float64)
    safe = np.where(np.isfinite(arr), arr, -np.inf)
    res = np.max(safe, axis=0)
    return np.where(np.isfinite(res), res, np.nan)


@dataclass
class MainUptrendMatrix:
    """盘前日线主升结构静态矩阵（严格只读 `< target_day` 已完成日线，支持 `.npz` 原子缓存）。"""
    day: str
    codes: Tuple[str, ...]
    prev_close: np.ndarray
    prev_high: np.ndarray
    prev_low: np.ndarray
    ma5: np.ndarray
    ma10: np.ndarray
    ma20: np.ndarray
    ma60: np.ndarray
    ma20_slope5: np.ndarray
    ma20_slope10: np.ndarray
    ma_spread_pct: np.ndarray
    above_ma20_10d: np.ndarray
    low60: np.ndarray
    low20: np.ndarray
    low10: np.ndarray
    high20_prev: np.ndarray
    high60: np.ndarray
    days_from_low60: np.ndarray
    ret_from_low60: np.ndarray
    ret20: np.ndarray
    trend_r2_20: np.ndarray
    vol_expand_ratio: np.ndarray
    higher_low_ok: np.ndarray
    daily_stage: np.ndarray
    daily_score: np.ndarray
    source_last_date: str = ""
    is_full: bool = False
    _slot_cache: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    _sec_plan_cache: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def save_npz(self, path: str | Path) -> Path:
        dst = Path(path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
        try:
            with tmp.open("wb") as fp:
                np.savez(
                    fp,
                    day=np.array([str(self.day)[:10]], dtype=str),
                    source_last_date=np.array([str(self.source_last_date)[:10]], dtype=str),
                    is_full=np.array([bool(self.is_full)], dtype=bool),
                    codes=np.array(self.codes, dtype=str),
                    prev_close=self.prev_close.astype(np.float32, copy=False),
                    prev_high=self.prev_high.astype(np.float32, copy=False),
                    prev_low=self.prev_low.astype(np.float32, copy=False),
                    ma5=self.ma5.astype(np.float32, copy=False),
                    ma10=self.ma10.astype(np.float32, copy=False),
                    ma20=self.ma20.astype(np.float32, copy=False),
                    ma60=self.ma60.astype(np.float32, copy=False),
                    ma20_slope5=self.ma20_slope5.astype(np.float32, copy=False),
                    ma20_slope10=self.ma20_slope10.astype(np.float32, copy=False),
                    ma_spread_pct=self.ma_spread_pct.astype(np.float32, copy=False),
                    above_ma20_10d=self.above_ma20_10d.astype(np.uint8, copy=False),
                    low60=self.low60.astype(np.float32, copy=False),
                    low20=self.low20.astype(np.float32, copy=False),
                    low10=self.low10.astype(np.float32, copy=False),
                    high20_prev=self.high20_prev.astype(np.float32, copy=False),
                    high60=self.high60.astype(np.float32, copy=False),
                    days_from_low60=self.days_from_low60.astype(np.int16, copy=False),
                    ret_from_low60=self.ret_from_low60.astype(np.float32, copy=False),
                    ret20=self.ret20.astype(np.float32, copy=False),
                    trend_r2_20=self.trend_r2_20.astype(np.float32, copy=False),
                    vol_expand_ratio=self.vol_expand_ratio.astype(np.float32, copy=False),
                    higher_low_ok=self.higher_low_ok.astype(bool, copy=False),
                    daily_stage=self.daily_stage.astype(np.uint8, copy=False),
                    daily_score=self.daily_score.astype(np.float32, copy=False),
                )
            os.replace(tmp, dst)
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise
        return dst

    @classmethod
    def load_npz(cls, path: str | Path) -> "MainUptrendMatrix":
        src = Path(path)
        with np.load(src, allow_pickle=False) as d:
            return cls(
                day=str(d["day"][0]),
                source_last_date=str(d["source_last_date"][0]) if "source_last_date" in d else "",
                is_full=bool(d["is_full"][0]) if "is_full" in d else True,
                codes=tuple(str(c) for c in d["codes"].tolist()),
                prev_close=np.asarray(d["prev_close"], dtype=np.float32),
                prev_high=np.asarray(d["prev_high"], dtype=np.float32),
                prev_low=np.asarray(d["prev_low"], dtype=np.float32),
                ma5=np.asarray(d["ma5"], dtype=np.float32),
                ma10=np.asarray(d["ma10"], dtype=np.float32),
                ma20=np.asarray(d["ma20"], dtype=np.float32),
                ma60=np.asarray(d["ma60"], dtype=np.float32),
                ma20_slope5=np.asarray(d["ma20_slope5"], dtype=np.float32),
                ma20_slope10=np.asarray(d["ma20_slope10"], dtype=np.float32),
                ma_spread_pct=np.asarray(d["ma_spread_pct"], dtype=np.float32),
                above_ma20_10d=np.asarray(d["above_ma20_10d"], dtype=np.uint8),
                low60=np.asarray(d["low60"], dtype=np.float32),
                low20=np.asarray(d["low20"], dtype=np.float32),
                low10=np.asarray(d["low10"], dtype=np.float32),
                high20_prev=np.asarray(d["high20_prev"], dtype=np.float32),
                high60=np.asarray(d["high60"], dtype=np.float32),
                days_from_low60=np.asarray(d["days_from_low60"], dtype=np.int16),
                ret_from_low60=np.asarray(d["ret_from_low60"], dtype=np.float32),
                ret20=np.asarray(d["ret20"], dtype=np.float32),
                trend_r2_20=np.asarray(d["trend_r2_20"], dtype=np.float32),
                vol_expand_ratio=np.asarray(d["vol_expand_ratio"], dtype=np.float32),
                higher_low_ok=np.asarray(d["higher_low_ok"], dtype=bool),
                daily_stage=np.asarray(d["daily_stage"], dtype=np.uint8),
                daily_score=np.asarray(d["daily_score"], dtype=np.float32),
            )

    def aligned_to(self, target_codes: Sequence[str]) -> "MainUptrendMatrix":
        """零磁盘 IO 将已加载的全市场 MainUptrendMatrix 重索引对齐至目标 codes 顺序。"""
        norm = tuple(str(c).strip().split(".")[0].zfill(6) for c in target_codes)
        if norm == self.codes:
            return self
        cache_key = ("aligned", len(norm), norm[0] if norm else "", norm[-1] if norm else "")
        cached = self._slot_cache.get(cache_key)
        if cached is not None and cached.codes == norm:
            return cached
        idx_map = {c: i for i, c in enumerate(self.codes)}
        pos = np.array([idx_map.get(c, -1) for c in norm], dtype=np.int32)
        valid = pos >= 0
        pos_safe = np.where(valid, pos, 0)

        def _take_f(arr: np.ndarray, fill: float = np.nan) -> np.ndarray:
            return np.where(valid, arr[pos_safe], fill).astype(np.float32)

        def _take_i(arr: np.ndarray, dtype, fill: int = 0) -> np.ndarray:
            return np.where(valid, arr[pos_safe], fill).astype(dtype)

        aligned = MainUptrendMatrix(
            day=self.day,
            codes=norm,
            prev_close=_take_f(self.prev_close),
            prev_high=_take_f(self.prev_high),
            prev_low=_take_f(self.prev_low),
            ma5=_take_f(self.ma5),
            ma10=_take_f(self.ma10),
            ma20=_take_f(self.ma20),
            ma60=_take_f(self.ma60),
            ma20_slope5=_take_f(self.ma20_slope5, 0.0),
            ma20_slope10=_take_f(self.ma20_slope10, 0.0),
            ma_spread_pct=_take_f(self.ma_spread_pct, 99.0),
            above_ma20_10d=_take_i(self.above_ma20_10d, np.uint8, 0),
            low60=_take_f(self.low60),
            low20=_take_f(self.low20),
            low10=_take_f(self.low10),
            high20_prev=_take_f(self.high20_prev),
            high60=_take_f(self.high60),
            days_from_low60=_take_i(self.days_from_low60, np.int16, 0),
            ret_from_low60=_take_f(self.ret_from_low60, 0.0),
            ret20=_take_f(self.ret20, 0.0),
            trend_r2_20=_take_f(self.trend_r2_20, 0.0),
            vol_expand_ratio=_take_f(self.vol_expand_ratio, 1.0),
            higher_low_ok=np.where(valid, self.higher_low_ok[pos_safe], False).astype(bool),
            daily_stage=_take_i(self.daily_stage, np.uint8, STAGE_NONE),
            daily_score=_take_f(self.daily_score, 0.0),
            source_last_date=self.source_last_date,
            is_full=self.is_full,
        )
        aligned_keys = [k for k in self._slot_cache if isinstance(k, tuple) and k and k[0] == "aligned"]
        while len(aligned_keys) >= 2:
            self._slot_cache.pop(aligned_keys.pop(0), None)
        self._slot_cache[cache_key] = aligned
        return aligned


def build_main_uptrend_matrix_from_cube(
    cube: Any,
    day: str,
    codes: Optional[Sequence[str]] = None,
    *,
    names: Sequence[str] = (),
) -> MainUptrendMatrix:
    """纯 NumPy 矢量化复用 DailyHistoryCube 构建日线主升结构矩阵（严格 `< day`）。"""
    day_s = str(day or "")[:10]
    cube_dates = [str(d)[:10] for d in (getattr(cube, "dates", ()) or ())]
    valid_rows = [i for i, d in enumerate(cube_dates) if d < day_s]
    src_last = cube_dates[valid_rows[-1]] if valid_rows else ""
    sel_rows = valid_rows[-90:]

    cube_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (getattr(cube, "codes", ()) or ()))
    norm_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in codes) if codes else cube_codes
    n = len(norm_codes)

    def _nan_f32(val: float = np.nan) -> np.ndarray:
        return np.full(n, val, dtype=np.float32)

    if not sel_rows or n == 0 or len(cube_codes) == 0:
        return MainUptrendMatrix(
            day=day_s, codes=norm_codes,
            prev_close=_nan_f32(), prev_high=_nan_f32(), prev_low=_nan_f32(),
            ma5=_nan_f32(), ma10=_nan_f32(), ma20=_nan_f32(), ma60=_nan_f32(),
            ma20_slope5=_nan_f32(0.0), ma20_slope10=_nan_f32(0.0), ma_spread_pct=_nan_f32(99.0),
            above_ma20_10d=np.zeros(n, dtype=np.uint8),
            low60=_nan_f32(), low20=_nan_f32(), low10=_nan_f32(),
            high20_prev=_nan_f32(), high60=_nan_f32(),
            days_from_low60=np.zeros(n, dtype=np.int16),
            ret_from_low60=_nan_f32(0.0), ret20=_nan_f32(0.0),
            trend_r2_20=_nan_f32(0.0), vol_expand_ratio=_nan_f32(1.0),
            higher_low_ok=np.zeros(n, dtype=bool),
            daily_stage=np.zeros(n, dtype=np.uint8),
            daily_score=_nan_f32(0.0),
            source_last_date=src_last, is_full=False,
        )

    c_idx_map = {c: i for i, c in enumerate(cube_codes)}
    pos = np.array([c_idx_map.get(c, -1) for c in norm_codes], dtype=np.int32)
    in_cube = pos >= 0
    pos_safe = np.where(in_cube, pos, 0)

    c = _ffill_2d(cube.close[sel_rows][:, pos_safe])
    h = _ffill_2d(cube.high[sel_rows][:, pos_safe])
    l = _ffill_2d(cube.low[sel_rows][:, pos_safe])
    v = np.nan_to_num(np.asarray(cube.vol[sel_rows][:, pos_safe], dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    if not np.all(in_cube):
        c[:, ~in_cube] = np.nan
        h[:, ~in_cube] = np.nan
        l[:, ~in_cube] = np.nan
        v[:, ~in_cube] = 0.0

    t_len = c.shape[0]
    lc = c[-1]
    lh = h[-1]
    ll = l[-1]
    valid = in_cube & np.isfinite(lc) & (lc > 0.0)

    is_st = np.zeros(n, dtype=bool)
    if names and len(names) == n:
        is_st = np.array([("ST" in str(nm).upper() or "退" in str(nm)) for nm in names], dtype=bool)
    valid = valid & (~is_st)

    ma5_m = _rolling_mean_2d(c, min(5, t_len))
    ma10_m = _rolling_mean_2d(c, min(10, t_len))
    ma20_m = _rolling_mean_2d(c, min(20, t_len))
    ma60_m = _rolling_mean_2d(c, min(60, t_len)) if t_len >= 40 else np.full((t_len, n), np.nan, dtype=np.float64)

    ma5 = ma5_m[-1]
    ma10 = ma10_m[-1]
    ma20 = ma20_m[-1]
    ma60 = ma60_m[-1]

    ma20_5 = ma20_m[-6] if t_len >= 6 else ma20
    ma20_10 = ma20_m[-11] if t_len >= 11 else ma20

    with np.errstate(divide="ignore", invalid="ignore"):
        slp5 = np.where(np.isfinite(ma20_5) & (ma20_5 > 0.0) & np.isfinite(ma20), (ma20 / ma20_5 - 1.0) * 100.0, 0.0)
        slp10 = np.where(np.isfinite(ma20_10) & (ma20_10 > 0.0) & np.isfinite(ma20), (ma20 / ma20_10 - 1.0) * 100.0, 0.0)
        w10 = min(10, t_len)
        abv20_10 = np.sum(
            np.isfinite(c[-w10:]) & np.isfinite(ma20_m[-w10:]) & (c[-w10:] >= ma20_m[-w10:] * 0.995),
            axis=0,
        ).astype(np.uint8)

        w60 = min(60, t_len)
        l60_slice = l[-w60:]
        low60 = _nanmin_axis0(l60_slice)
        safe_l60 = np.where(np.isfinite(l60_slice), l60_slice, np.inf)
        argmin60 = np.argmin(safe_l60, axis=0)
        days_from_low60 = np.where(np.isfinite(low60), (w60 - 1) - argmin60, 0).astype(np.int16)

        w20 = min(20, t_len)
        low20 = _nanmin_axis0(l[-w20:])
        low10 = _nanmin_axis0(l[-w10:])
        low5 = _nanmin_axis0(l[-min(5, t_len):])
        low_prior15 = _nanmin_axis0(l[-min(25, t_len):-w10]) if t_len > w10 else low10
        higher_low_ok = (
            (np.isfinite(low_prior15) & (low_prior15 > 0.0) & np.isfinite(low10) & (low10 >= low_prior15 * 1.005))
            | (np.isfinite(low20) & (low20 > 0.0) & np.isfinite(low5) & (low5 >= low20 * 1.015))
        )

        high20_prev = _nanmax_axis0(h[-min(21, t_len):-1]) if t_len >= 2 else _nanmax_axis0(h)
        high60 = _nanmax_axis0(h[-w60:])

        c_20 = c[-min(21, t_len)]
        ret20 = np.where(np.isfinite(c_20) & (c_20 > 0.0) & np.isfinite(lc), (lc / c_20 - 1.0) * 100.0, 0.0)
        ret_low60 = np.where(np.isfinite(low60) & (low60 > 0.0) & np.isfinite(lc), (lc / low60 - 1.0) * 100.0, 0.0)

        b20 = np.where(np.isfinite(ma20) & (ma20 > 0.0) & np.isfinite(lc), (lc / ma20 - 1.0) * 100.0, 0.0)
        b10 = np.where(np.isfinite(ma10) & (ma10 > 0.0) & np.isfinite(lc), (lc / ma10 - 1.0) * 100.0, 0.0)
        b5 = np.where(np.isfinite(ma5) & (ma5 > 0.0) & np.isfinite(lc), (lc / ma5 - 1.0) * 100.0, 0.0)

        mx_ma = np.maximum(np.maximum(ma5, ma10), ma20)
        mn_ma = np.minimum(np.minimum(ma5, ma10), ma20)
        spr = np.where(np.isfinite(ma20) & (ma20 > 0.0) & np.isfinite(mx_ma) & np.isfinite(mn_ma), (mx_ma - mn_ma) / ma20 * 100.0, 99.0)

        # 20 日收盘线性度 R^2（仅正斜率有效）
        if t_len >= 12:
            rw = min(20, t_len)
            y = np.where(np.isfinite(c[-rw:]), c[-rw:], 0.0)
            x = np.arange(rw, dtype=np.float64)[:, None]
            xm = x - x.mean()
            ym = y - np.mean(y, axis=0, keepdims=True)
            cov = np.sum(xm * ym, axis=0)
            var_x = float(np.sum(xm * xm))
            var_y = np.sum(ym * ym, axis=0)
            r2 = np.where((var_y > 1e-12) & (cov > 0.0), (cov * cov) / (var_x * var_y), 0.0)
            r2 = np.where(np.all(np.isfinite(c[-rw:]), axis=0), r2, 0.0)
        else:
            r2 = np.zeros(n, dtype=np.float64)

        v3 = np.mean(v[-min(3, t_len):], axis=0)
        v15 = np.mean(v[-min(18, t_len):-3], axis=0) if t_len >= 6 else np.mean(v, axis=0)
        vol_exp = np.where(v15 > 0.0, v3 / v15, 1.0)

    # 严格因果静态阶段预判（供盘前观察与盘中联合分类）
    ma_ok = valid & np.isfinite(ma5) & np.isfinite(ma10) & np.isfinite(ma20) & (ma20 > 0.0)
    abv60 = (~np.isfinite(ma60)) | (lc >= ma60 * 0.97)
    bull = ma_ok & (ma5 > ma10) & (ma10 >= ma20 * 0.995) & (lc >= ma20 * 0.995)

    overext = bull & ((ret_low60 > 110.0) | ((b20 > 34.0) & (abv20_10 >= 8)) | ((b5 > 12.0) & (ret20 > 40.0)))
    base_brk = (
        ma_ok & (~overext)
        & (days_from_low60 >= 5) & (days_from_low60 <= 50)
        & (ret_low60 >= 6.0) & (ret_low60 <= 55.0)
        & (lc >= ma20 * 1.002) & (ma5 >= ma10 * 0.99)
        & (spr <= 9.5) & (slp5 >= -3.0)
        & higher_low_ok
        & ((np.isfinite(high20_prev) & (lc >= high20_prev * 0.985)) | (vol_exp >= 1.45))
    )
    pullback = (
        ma_ok & (~overext) & abv60
        & (ma10 > ma20) & (slp5 >= 0.8) & (abv20_10 >= 6)
        & (lc >= ma20 * 0.995) & (b20 <= 28.0)
        & (b5 <= 3.5) & (b10 >= -2.5) & (b10 <= 12.0)
        & (ret20 >= 8.0) & (r2 >= 0.35) & (ret_low60 <= 95.0)
    )
    channel = (
        bull & (~overext) & abv60
        & (slp5 >= 1.0) & (slp10 >= 1.5)
        & ((abv20_10 >= 8) | ((abv20_10 >= 5) & (vol_exp >= 1.5)))
        & (r2 >= 0.45) & (ret20 >= 10.0) & (b20 <= 34.0) & (b5 <= 9.0) & (ret_low60 <= 110.0)
    )

    daily_stage = np.zeros(n, dtype=np.uint8)
    daily_stage = np.where(channel, STAGE_CHANNEL_UPTREND, daily_stage)
    daily_stage = np.where(pullback, STAGE_TREND_PULLBACK, daily_stage)
    daily_stage = np.where(base_brk, STAGE_BASE_BREAKOUT, daily_stage)
    daily_stage = np.where(overext, STAGE_OVEREXTENDED, daily_stage).astype(np.uint8)

    # 静态趋势质量基础分 (0~65)
    trend_pts = np.clip(slp5 / 6.0, 0.0, 1.0) * 15.0 + np.clip(r2, 0.0, 1.0) * 20.0
    pos_pts = np.where(
        daily_stage == STAGE_TREND_PULLBACK,
        30.0 - np.clip(np.abs(b10) / 10.0, 0.0, 1.0) * 10.0,
        np.where(
            daily_stage == STAGE_BASE_BREAKOUT,
            26.0 - np.clip(spr / 12.0, 0.0, 1.0) * 8.0 + np.clip((vol_exp - 1.0) * 5.0, 0.0, 6.0),
            np.where(
                daily_stage == STAGE_CHANNEL_UPTREND,
                22.0 - np.clip(np.maximum(0.0, b20 - 10.0) / 25.0, 0.0, 1.0) * 8.0,
                0.0,
            ),
        ),
    )
    daily_score = np.where(
        (daily_stage == STAGE_BASE_BREAKOUT) | (daily_stage == STAGE_TREND_PULLBACK) | (daily_stage == STAGE_CHANNEL_UPTREND),
        np.clip(trend_pts + pos_pts, 0.0, 65.0),
        np.where(daily_stage == STAGE_OVEREXTENDED, 35.0, 0.0),
    ).astype(np.float32)

    return MainUptrendMatrix(
        day=day_s,
        codes=norm_codes,
        prev_close=lc.astype(np.float32),
        prev_high=lh.astype(np.float32),
        prev_low=ll.astype(np.float32),
        ma5=ma5.astype(np.float32),
        ma10=ma10.astype(np.float32),
        ma20=ma20.astype(np.float32),
        ma60=ma60.astype(np.float32),
        ma20_slope5=slp5.astype(np.float32),
        ma20_slope10=slp10.astype(np.float32),
        ma_spread_pct=spr.astype(np.float32),
        above_ma20_10d=abv20_10,
        low60=low60.astype(np.float32),
        low20=low20.astype(np.float32),
        low10=low10.astype(np.float32),
        high20_prev=high20_prev.astype(np.float32),
        high60=high60.astype(np.float32),
        days_from_low60=days_from_low60,
        ret_from_low60=ret_low60.astype(np.float32),
        ret20=ret20.astype(np.float32),
        trend_r2_20=r2.astype(np.float32),
        vol_expand_ratio=vol_exp.astype(np.float32),
        higher_low_ok=higher_low_ok.astype(bool),
        daily_stage=daily_stage,
        daily_score=daily_score,
        source_last_date=src_last,
        is_full=True,
    )


def _get_sec_plan(ctx: MainUptrendMatrix, frame: Dict[str, Any], f_secs: Sequence[str]):
    stock_ids = frame.get("stock_ids")
    sector_ids = frame.get("sector_ids")
    n_sec = len(f_secs)
    if n_sec == 0 or stock_ids is None or sector_ids is None or len(stock_ids) == 0:
        return None
    key = (id(stock_ids), len(stock_ids), n_sec)
    cached = ctx._sec_plan_cache.get("plan")
    if cached is not None and cached[0] == key:
        return cached[1]
    s_ids = np.asarray(stock_ids, dtype=np.int32)
    sec_ids = np.asarray(sector_ids, dtype=np.int32)
    order = np.argsort(s_ids, kind="mergesort")
    sorted_stk = s_ids[order]
    sorted_sec = sec_ids[order]
    starts = np.empty(len(sorted_stk), dtype=bool)
    starts[0] = True
    starts[1:] = sorted_stk[1:] != sorted_stk[:-1]
    start_idx = np.flatnonzero(starts)
    uniq_stk = sorted_stk[start_idx]
    cnts = np.diff(np.append(start_idx, len(sorted_stk)))
    sizes = frame.get("sizes")
    sz_arr = np.asarray(sizes, dtype=np.float32) if (sizes is not None and len(sizes) == n_sec) else np.zeros(n_sec, dtype=np.float32)
    broad_kws = _get_broad_keywords()
    compact_mask = np.zeros(n_sec, dtype=bool)
    for si, sname in enumerate(f_secs):
        sn = str(sname or "")
        if sn.startswith("[行业]"):
            compact_mask[si] = True
        elif any(kw in sn for kw in broad_kws):
            compact_mask[si] = False
        elif sizes is None or sz_arr[si] <= 120.0:
            compact_mask[si] = True
    plan = (s_ids, sec_ids, start_idx, uniq_stk, cnts, sorted_sec, sz_arr, compact_mask)
    ctx._sec_plan_cache["plan"] = (key, plan)
    return plan


def _get_day_high_so_far(ctx: MainUptrendMatrix, prices_m: np.ndarray, eff_slot: int) -> np.ndarray:
    n_stk = prices_m.shape[1]
    cache_key = (id(prices_m), prices_m.shape)
    st = ctx._slot_cache.get("day_high")
    if st is not None and st[0] == cache_key and st[1] <= eff_slot:
        last_slot = st[1]
        dh = st[2]
        if eff_slot == last_slot:
            return dh
        dh = dh.copy()
        for s in range(last_slot + 1, eff_slot + 1):
            ps = prices_m[s]
            fin = np.isfinite(ps) & (ps > 0.0)
            dh = np.maximum(dh, np.where(fin, ps, -np.inf))
        ctx._slot_cache["day_high"] = (cache_key, eff_slot, dh)
        return dh
    sub = prices_m[:eff_slot + 1]
    dh = np.max(np.where(np.isfinite(sub) & (sub > 0.0), sub, -np.inf), axis=0).astype(np.float32)
    ctx._slot_cache["day_high"] = (cache_key, eff_slot, dh)
    return dh


def compute_main_uptrend_slot(
    frame: Dict[str, Any],
    eff_slot: int,
    ctx: MainUptrendMatrix,
    *,
    limit: int = 60,
    only_actionable: bool = False,
) -> Dict[str, Any]:
    """严格因果 <= eff_slot 计算日线「📈 主升结构」实时候选与摘要。"""
    f_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (frame.get("codes") or ()))
    f_names = frame.get("names") or ()
    f_secs = frame.get("sectors") or ()
    n_stk = len(f_codes)
    target_day = str(frame.get("day") or ctx.day)[:10]
    mins_arr = frame.get("minutes")
    if mins_arr is not None and 0 <= eff_slot < len(mins_arr):
        m_val = int(mins_arr[eff_slot])
        clock = f"{m_val // 60:02d}:{m_val % 60:02d}"
    else:
        clock = "—"

    if n_stk == 0 or ctx is None or not ctx.is_full:
        return {"day": target_day, "clock": clock, "summary": {}, "rows": [], "stage_map": {}}

    aligned = ctx.aligned_to(f_codes)
    prices_m = frame.get("prices")
    pct_m = frame.get("day_pct_stock")
    vb_m = frame.get("vwap_bias_stock")
    mom_m = frame.get("strength")
    anom_m = frame.get("stock_anomaly")
    vr_m = frame.get("stock_vol_ratio")
    if prices_m is None or eff_slot < 0 or eff_slot >= len(prices_m):
        return {"day": target_day, "clock": clock, "summary": {}, "rows": [], "stage_map": {}}

    px_r = np.asarray(prices_m[eff_slot], dtype=np.float32)
    dp_r = np.asarray(pct_m[eff_slot], dtype=np.float32) if (pct_m is not None and eff_slot < len(pct_m)) else np.zeros(n_stk, dtype=np.float32)
    vb_r = np.asarray(vb_m[eff_slot], dtype=np.float32) if (vb_m is not None and eff_slot < len(vb_m)) else np.zeros(n_stk, dtype=np.float32)
    vr_r = np.asarray(vr_m[eff_slot], dtype=np.float32) if (vr_m is not None and eff_slot < len(vr_m)) else np.ones(n_stk, dtype=np.float32)
    mom_r = np.asarray(mom_m[eff_slot], dtype=np.float32) if (mom_m is not None and eff_slot < len(mom_m)) else np.zeros(n_stk, dtype=np.float32)
    anom_r = np.asarray(anom_m[eff_slot], dtype=np.float32) if (anom_m is not None and eff_slot < len(anom_m)) else np.zeros(n_stk, dtype=np.float32)
    dh_r = _get_day_high_so_far(aligned, prices_m, eff_slot)

    fin_px = np.isfinite(px_r) & (px_r > 0.0) & np.isfinite(aligned.ma20) & (aligned.ma20 > 0.0)
    is_st = np.array([("ST" in str(nm).upper() or "退" in str(nm)) for nm in f_names], dtype=bool) if len(f_names) == n_stk else np.zeros(n_stk, dtype=bool)
    lim_arr = np.array([_limit_pct_for_code(f_codes[i], f_names[i] if i < len(f_names) else "") for i in range(n_stk)], dtype=np.float32)
    sealed = fin_px & (dp_r >= (lim_arr - 0.15))

    with np.errstate(divide="ignore", invalid="ignore"):
        live_b5 = np.where(np.isfinite(aligned.ma5) & (aligned.ma5 > 0.0), (px_r / aligned.ma5 - 1.0) * 100.0, 0.0)
        live_b10 = np.where(np.isfinite(aligned.ma10) & (aligned.ma10 > 0.0), (px_r / aligned.ma10 - 1.0) * 100.0, 0.0)
        live_b20 = np.where(np.isfinite(aligned.ma20) & (aligned.ma20 > 0.0), (px_r / aligned.ma20 - 1.0) * 100.0, 0.0)
        live_ret_l60 = np.where(np.isfinite(aligned.low60) & (aligned.low60 > 0.0), (px_r / aligned.low60 - 1.0) * 100.0, 0.0)
        day_dd = np.where(np.isfinite(dh_r) & (dh_r > 0.0), (1.0 - px_r / dh_r) * 100.0, 0.0)

    abv60 = (~np.isfinite(aligned.ma60)) | (px_r >= aligned.ma60 * 0.97)
    bull_live = fin_px & (~is_st) & (aligned.ma5 > aligned.ma10) & (aligned.ma10 >= aligned.ma20 * 0.995) & (px_r >= aligned.ma20 * 0.995)

    # 盘中实时分类（严格拒绝破位 MA20 与深度回落）
    overext_live = bull_live & (
        (live_ret_l60 > 110.0)
        | ((live_b20 > 34.0) & (aligned.above_ma20_10d >= 8))
        | ((live_b5 > 12.0) & (aligned.ret20 > 40.0))
    )
    intraday_ok = fin_px & (~is_st) & (np.nan_to_num(vb_r, nan=0.0) >= -0.3) & (day_dd <= 3.5)

    base_live = (
        intraday_ok & (~overext_live)
        & (aligned.days_from_low60 >= 5) & (aligned.days_from_low60 <= 50)
        & (live_ret_l60 >= 6.0) & (live_ret_l60 <= 58.0)
        & (px_r >= aligned.ma20 * 1.002) & (aligned.ma5 >= aligned.ma10 * 0.99)
        & (aligned.ma_spread_pct <= 9.5) & (aligned.ma20_slope5 >= -3.0)
        & aligned.higher_low_ok
        & (
            (np.isfinite(aligned.high20_prev) & (px_r >= aligned.high20_prev * 0.985))
            | (aligned.vol_expand_ratio >= 1.45)
            | ((aligned.daily_stage == STAGE_BASE_BREAKOUT) & (dp_r >= -1.0))
        )
    )
    pullback_live = (
        intraday_ok & (~overext_live) & abv60
        & (aligned.ma10 > aligned.ma20) & (aligned.ma20_slope5 >= 0.8) & (aligned.above_ma20_10d >= 6)
        & (px_r >= aligned.ma20 * 0.995) & (live_b20 <= 28.0)
        & (live_b5 <= 4.0) & (live_b10 >= -2.5) & (live_b10 <= 12.0)
        & (aligned.ret20 >= 8.0) & (aligned.trend_r2_20 >= 0.35) & (live_ret_l60 <= 95.0)
        & (dp_r >= -2.5)
    )
    channel_live = (
        bull_live & intraday_ok & (~overext_live) & abv60
        & (aligned.ma20_slope5 >= 1.0) & (aligned.ma20_slope10 >= 1.5)
        & ((aligned.above_ma20_10d >= 8) | ((aligned.above_ma20_10d >= 5) & (aligned.vol_expand_ratio >= 1.5)))
        & (aligned.trend_r2_20 >= 0.45) & (aligned.ret20 >= 10.0) & (live_b20 <= 34.0) & (live_b5 <= 9.5)
        & (live_ret_l60 <= 110.0)
    )

    stage = np.zeros(n_stk, dtype=np.uint8)
    stage = np.where(channel_live, STAGE_CHANNEL_UPTREND, stage)
    stage = np.where(pullback_live, STAGE_TREND_PULLBACK, stage)
    stage = np.where(base_live, STAGE_BASE_BREAKOUT, stage)
    stage = np.where(overext_live, STAGE_OVEREXTENDED, stage)
    is_core_stage = (stage == STAGE_BASE_BREAKOUT) | (stage == STAGE_TREND_PULLBACK) | (stage == STAGE_CHANNEL_UPTREND)
    was_daily_core = (
        (aligned.daily_stage == STAGE_BASE_BREAKOUT)
        | (aligned.daily_stage == STAGE_TREND_PULLBACK)
        | (aligned.daily_stage == STAGE_CHANNEL_UPTREND)
    )
    stage = np.where(sealed & (is_core_stage | was_daily_core) & (~overext_live), STAGE_SEALED, stage).astype(np.uint8)

    # 紧凑主线行业聚集度（过滤宽基概念）
    n_sec = len(f_secs)
    sec_cnt = np.zeros(n_sec, dtype=np.int32)
    best_sid = np.full(n_stk, -1, dtype=np.int32)
    best_cnt = np.zeros(n_stk, dtype=np.int32)
    compact_mask = np.zeros(n_sec, dtype=bool)
    plan = _get_sec_plan(aligned, frame, f_secs)
    if plan is not None:
        s_ids, sec_ids, start_idx, uniq_stk, cnts, sorted_sec, sz_arr, compact_mask = plan
        active_w = is_core_stage[s_ids].astype(np.int32)
        np.add.at(sec_cnt, sec_ids, active_w)
        base_sc = np.where(
            sec_cnt >= 2,
            sec_cnt.astype(np.float32) * 100.0 + np.clip(120.0 - sz_arr, 0.0, 100.0),
            sec_cnt.astype(np.float32),
        )
        sec_score = np.where(compact_mask, base_sc, base_sc * 0.05).astype(np.float32)
        vals = sec_score[sorted_sec]
        mx = np.maximum.reduceat(vals, start_idx)
        hit = np.where(vals == np.repeat(mx, cnts), sorted_sec, -1)
        chosen = np.maximum.reduceat(hit, start_idx)
        best_sid[uniq_stk] = chosen
        vs = best_sid >= 0
        best_cnt[vs] = sec_cnt[best_sid[vs]]

    # 综合主升分 (0~100): 趋势质量35 + 位置安全30 + 盘中承接20 + 板块聚集15
    vr_safe = np.nan_to_num(vr_r, nan=1.0, posinf=3.0, neginf=0.0)
    vb_safe = np.nan_to_num(vb_r, nan=0.0, posinf=5.0, neginf=-5.0)
    intra_pts = (
        np.clip((vb_safe + 0.3) / 2.3, 0.0, 1.0) * 10.0
        + np.clip((vr_safe - 0.8) / 1.7, 0.0, 1.0) * 6.0
        + np.clip((3.5 - day_dd) / 3.5, 0.0, 1.0) * 4.0
    )
    sec_pts = np.clip((best_cnt.astype(np.float32) - 1.0) * 4.0, 0.0, 15.0)
    trend_score = np.where(
        is_core_stage,
        np.clip(aligned.daily_score + intra_pts + sec_pts, 0.0, 100.0),
        np.where(stage == STAGE_OVEREXTENDED, 42.0, np.where(stage == STAGE_SEALED, 85.0, 0.0)),
    ).astype(np.float32)

    # 统计汇总
    base_cnt = int(np.sum(stage == STAGE_BASE_BREAKOUT))
    pull_cnt = int(np.sum(stage == STAGE_TREND_PULLBACK))
    chan_cnt = int(np.sum(stage == STAGE_CHANNEL_UPTREND))
    over_cnt = int(np.sum(stage == STAGE_OVEREXTENDED))
    seal_cnt = int(np.sum(stage == STAGE_SEALED))

    top_sectors: List[str] = []
    if n_sec > 0 and np.any(sec_cnt >= 2):
        s_ord = np.argsort(-np.where(compact_mask, sec_cnt, 0), kind="stable")
        for si in s_ord[:3].tolist():
            if compact_mask[si] and sec_cnt[si] >= 2:
                top_sectors.append(f"{str(f_secs[si])}({int(sec_cnt[si])})")

    if only_actionable:
        cand_idx = np.flatnonzero((stage == STAGE_BASE_BREAKOUT) | (stage == STAGE_TREND_PULLBACK) | (stage == STAGE_CHANNEL_UPTREND))
    else:
        cand_idx = np.flatnonzero(stage > STAGE_NONE)

    prio_arr = np.array([STAGE_PRIORITY.get(int(st), 9) for st in stage], dtype=np.int32)
    order_local = sorted(
        cand_idx.tolist(),
        key=lambda i: (int(prio_arr[i]), -float(trend_score[i]), -int(best_cnt[i]), float(abs(live_b10[i]))),
    )

    rows: List[Dict[str, Any]] = []
    stage_map: Dict[str, Dict[str, Any]] = {}
    top_limit = max(1, int(limit))
    for i in order_local[:top_limit]:
        st_i = int(stage[i])
        c6 = f_codes[i]
        nm = str(f_names[i]) if i < len(f_names) and f_names[i] else c6
        px = float(px_r[i])
        dp = float(dp_r[i])
        vb = float(vb_safe[i])
        vr = float(vr_safe[i])
        ma5_v = float(aligned.ma5[i]) if np.isfinite(aligned.ma5[i]) else px
        ma10_v = float(aligned.ma10[i]) if np.isfinite(aligned.ma10[i]) else px
        ma20_v = float(aligned.ma20[i]) if np.isfinite(aligned.ma20[i]) else px
        hi20_v = float(aligned.high20_prev[i]) if np.isfinite(aligned.high20_prev[i]) else px
        lo10_v = float(aligned.low10[i]) if np.isfinite(aligned.low10[i]) else px
        sid_b = int(best_sid[i])
        sec_nm = str(f_secs[sid_b]) if 0 <= sid_b < n_sec else ""
        sec_c = int(best_cnt[i])
        slp5_v = float(aligned.ma20_slope5[i])
        r2_v = float(aligned.trend_r2_20[i])
        rl60_v = float(live_ret_l60[i])
        b10_v = float(live_b10[i])
        b20_v = float(live_b20[i])
        sc_v = round(float(trend_score[i]), 1)
        hr = max(0.0, round(float(lim_arr[i]) - dp, 2))
        buyable = st_i in (STAGE_BASE_BREAKOUT, STAGE_TREND_PULLBACK, STAGE_CHANNEL_UPTREND)

        # 日线结构止损位 / 触发位 / 目标位
        if st_i == STAGE_BASE_BREAKOUT:
            stop_px = round(max(ma20_v * 0.985, lo10_v * 0.99), 2)
            trig_px = round(max(px, hi20_v), 2)
            tp1_px = round(trig_px * 1.12, 2)
            hint = f"底转拐头·距底+{rl60_v:.0f}%·守{stop_px:.2f}"
        elif st_i == STAGE_TREND_PULLBACK:
            stop_px = round(ma20_v * 0.985, 2)
            trig_px = round(max(ma5_v, px * 1.01), 2)
            tp1_px = round(max(hi20_v, px * 1.10), 2)
            hint = f"回踩低吸·MA10乖{b10_v:+.1f}%·守{stop_px:.2f}"
        elif st_i == STAGE_CHANNEL_UPTREND:
            stop_px = round(ma10_v * 0.985, 2)
            trig_px = round(max(hi20_v, px), 2)
            tp1_px = round(px * 1.12, 2)
            hint = f"斜率{slp5_v:+.1f}%·R²={r2_v:.2f}·守{stop_px:.2f}"
        elif st_i == STAGE_OVEREXTENDED:
            stop_px = round(ma5_v * 0.985, 2)
            trig_px = round(px, 2)
            tp1_px = round(px, 2)
            hint = f"乖离过大(MA20{b20_v:+.1f}%)·禁追"
        else:
            stop_px = round(ma10_v * 0.985, 2)
            trig_px = round(px, 2)
            tp1_px = round(px * 1.10, 2)
            hint = f"封板观察·斜率{slp5_v:+.1f}%"

        tag = STAGE_LABELS.get(st_i, "")
        rec = {
            "code": c6,
            "name": nm,
            "catch_time": clock,
            "price": round(px, 2),
            "day_pct": round(dp, 2),
            "vwap_bias": round(vb, 2),
            "headroom_pct": hr,
            "support_price": stop_px,
            "momentum_5m": round(float(mom_r[i]), 2) if np.isfinite(mom_r[i]) else 0.0,
            "anomaly": round(float(anom_r[i]), 0) if np.isfinite(anom_r[i]) else 0.0,
            "vol_ratio": round(vr, 2),
            "action_tag": tag,
            "action_priority": STAGE_PRIORITY.get(st_i, 9),
            "buyable": buyable,
            "action_hint": hint,
            "action_reason": (
                f"MA20斜率{slp5_v:+.1f}% / R²={r2_v:.2f} / MA10乖{b10_v:+.1f}% / "
                f"MA20乖{b20_v:+.1f}% / 距60日底+{rl60_v:.0f}% / 板块共振{sec_c}只"
            ),
            "gradient": 4 if (st_i == STAGE_TREND_PULLBACK and sc_v >= 78) else (3 if buyable else 2),
            "gradient_label": f"趋势{sc_v:.0f}分",
            "strong_keep": buyable,
            "sector": sec_nm,
            "sector_follow_strength": float(sec_c * 10.0),
            "resonance_count": sec_c,
            "resonance_badge": "日线主升",
            "days_tracked": int(max(1, aligned.days_from_low60[i])),
            "strong_days": int(aligned.above_ma20_10d[i]),
            "cum_return_pct": round(rl60_v, 2),
            "mfe_pct": round(float(aligned.ret20[i]), 2),
            "drawdown_from_peak_pct": round(float(day_dd[i]), 2),
            "profit_state": tag,
            "compact_sector": sec_nm,
            "compact_fs": float(sec_c * 10.0),
            "base_stage": tag,
            "trigger_break_px": trig_px,
            "stop_px": stop_px,
            "tp1_px": tp1_px,
            "main_uptrend_stage": st_i,
            "trend_score": sc_v,
            "ma20_slope5": round(slp5_v, 2),
            "trend_r2": round(r2_v, 2),
            "ret_from_low60": round(rl60_v, 2),
            "bias10": round(b10_v, 2),
            "bias20": round(b20_v, 2),
            "sector_cluster_cnt": sec_c,
        }
        rows.append(rec)
        stage_map[c6] = {
            "stage": st_i,
            "name": nm,
            "sector": sec_nm,
            "sector_cluster_cnt": sec_c,
            "trend_score": sc_v,
            "ma20_slope5": round(slp5_v, 2),
            "trend_r2": round(r2_v, 2),
            "ret_from_low60": round(rl60_v, 2),
            "vwap_bias": round(vb, 2),
            "vol_ratio": round(vr, 2),
            "price": round(px, 2),
            "day_pct": round(dp, 2),
            "stop_px": stop_px,
            "tp1_px": tp1_px,
        }

    return {
        "day": target_day,
        "clock": clock,
        "summary": {
            "base_cnt": base_cnt,
            "pullback_cnt": pull_cnt,
            "channel_cnt": chan_cnt,
            "overext_cnt": over_cnt,
            "sealed_cnt": seal_cnt,
            "top_sectors": top_sectors,
            "source_last_date": aligned.source_last_date,
        },
        "rows": rows,
        "stage_map": stage_map,
    }

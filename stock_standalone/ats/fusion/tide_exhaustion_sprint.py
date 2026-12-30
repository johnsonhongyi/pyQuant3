# -*- coding: utf-8 -*-
"""
ats/fusion/tide_exhaustion_sprint.py
------------------------------------
与「🐎 V3钟摆（多轮震荡逃逸）」严格区隔的独立策略引擎：
「⚡ 超跌反攻（下跌动能衰竭 + 开盘赛马五重锚点穿透 + 3V/5V/10V 压力门禁 + 次日不及预期 P0 出局）」。

核心原则：
1. 严格因果：任意槽位 `eff_slot` 仅读取 `<= eff_slot` 的盘中数据与 `< target_day` 的盘前日线档案。
2. 24×7 盘前预处理：支持 `DailyHistoryCube` 全矢量化毫秒级建档 + `.npz` 原子缓存持久化，零盘中阻塞 IO。
3. 3V（3日 VWAP）作为超跌反攻第一道生死压力关口；尾盘（>=14:30）在 3V 下方禁止触发起跑开仓。
4. 次日不及预期双级极速出局（09:32 起即刻生效，不受 09:35 静音阻挡），自动守护 `099.blk` 持仓板块。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from struct import Struct
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

# 六态阶段常量
STAGE_NONE = 0
STAGE_WATCH = 1
STAGE_LAUNCH = 2
STAGE_3V_BREAK_ACCEL = 3
STAGE_3V_RESIST = 4
STAGE_PRESSURE_RESIST = 5
STAGE_SEALED = 6

STAGE_LABELS: Dict[int, str] = {
    STAGE_NONE: "",
    STAGE_WATCH: "👀衰竭潜伏",
    STAGE_LAUNCH: "⚡超跌起跑",
    STAGE_3V_BREAK_ACCEL: "🔥放量破3V",
    STAGE_3V_RESIST: "⚠️3V遇阻·禁追",
    STAGE_PRESSURE_RESIST: "⚠️遇阻压力",
    STAGE_SEALED: "🔒超跌封板",
}

# 五重防线位掩码
BIT_VWAP = 1 << 0        # B1: 站上当日 VWAP
BIT_PREV_CLOSE = 1 << 1  # B2: 突破昨收 C
BIT_OPEN_HIGH = 1 << 2   # B3: 突破开盘初期高点 OH (发令枪)
BIT_PREV_HIGH = 1 << 3   # B4: 突破昨高 H
BIT_VWAP_3D = 1 << 4     # B5: 实体突破 3V (3日 VWAP)

_ANCHOR_NAMES = (
    (BIT_VWAP, "日V"),
    (BIT_PREV_CLOSE, "昨收"),
    (BIT_OPEN_HIGH, "开高"),
    (BIT_PREV_HIGH, "昨高"),
    (BIT_VWAP_3D, "3V"),
)

_EXTRA_BROAD_CONCEPTS: Tuple[str, ...] = (
    "机器人概念", "芯片概念", "华为概念", "新能源汽车", "人工智能",
    "新能源车", "国产芯片", "西部大开发", "专精特新", "创投",
    "数字经济", "物联网", "工业互联网", "消费电子概念", "锂电池概念",
    "军民融合", "无人机", "车联网", "智能家居", "大数据",
)

_TDX_DAY_ROW = Struct("<5IfII")

_POS_BLK_CACHE: Dict[str, Any] = {"cfg_sig": None, "blk_sigs": {}, "codes": frozenset()}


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


def _is_20cm_or_bse(code: str) -> bool:
    c = str(code or "").strip().split(".")[0].zfill(6)
    return c.startswith(("300", "301", "688", "689", "920", "8", "4"))


def format_broken_anchors(mask: int) -> str:
    if mask <= 0:
        return "无"
    return "·".join(lbl for bit, lbl in _ANCHOR_NAMES if mask & bit)


def exhaustion_npz_path(day: str) -> Path:
    """获取指定交易日的超跌衰竭档案 NPZ 缓存路径（优先 RAMDisk，兜底 app_root/logs/signal_tracking）。"""
    d_str = str(day or "")[:10]
    fname = f"exhaustion_matrix_{d_str}.npz"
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


def invalidate_position_blk_cache() -> None:
    """清零自选板块/播报开关缓存，供 UI 切换开关或增删板块后即时生效。"""
    _POS_BLK_CACHE["cfg_sig"] = None
    _POS_BLK_CACHE["blk_sigs"] = {}
    _POS_BLK_CACHE["pos_paths"] = ()
    _POS_BLK_CACHE["codes"] = frozenset()
    _POS_BLK_CACHE.pop("voice_enabled", None)


def is_watchlist_exit_voice_enabled() -> bool:
    """读取 TDX 自选股出局/突破语音播报开关（默认 True，随 WINDOW_CONFIG_FILE 热重载）。"""
    try:
        from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
        cfg_path = Path(WINDOW_CONFIG_FILE)
        if not cfg_path.is_file():
            return True
        cfg_st = cfg_path.stat()
        cfg_sig = (str(cfg_path), cfg_st.st_mtime_ns, cfg_st.st_size)
        if _POS_BLK_CACHE.get("cfg_sig") == cfg_sig and "voice_enabled" in _POS_BLK_CACHE:
            return bool(_POS_BLK_CACHE["voice_enabled"])
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        enabled = data.get("tdx_watchlist_exit_voice_enabled", True) is not False
        _POS_BLK_CACHE["voice_enabled"] = enabled
        return enabled
    except Exception:
        return True


def load_position_blk_codes(*, include_all_selected: bool = True) -> Set[str]:
    """只读加载 TDX 自选设置中的已勾选自选板块代码集合（默认含 099/090 等全部已勾选 .blk，受播报开关控制，带 mtime/size 缓存）。"""
    try:
        from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
        cfg_path = Path(WINDOW_CONFIG_FILE)
        if not cfg_path.is_file():
            return set()
        cfg_st = cfg_path.stat()
        cfg_sig = (str(cfg_path), cfg_st.st_mtime_ns, cfg_st.st_size, bool(include_all_selected))
        if _POS_BLK_CACHE.get("cfg_sig") != cfg_sig:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            voice_enabled = data.get("tdx_watchlist_exit_voice_enabled", True) is not False
            _POS_BLK_CACHE["voice_enabled"] = voice_enabled
            selected_raw = data.get("tdx_watchlist_selected_paths")
            all_raw = data.get("tdx_watchlist_paths")
            paths: List[str] = []
            source_list = selected_raw if (isinstance(selected_raw, list) and selected_raw) else all_raw
            if isinstance(source_list, list):
                for p in source_list:
                    if isinstance(p, str) and p and p not in paths:
                        paths.append(p)
            if include_all_selected:
                pos_paths = list(paths)
            else:
                pos_paths = [
                    p for p in paths
                    if ("099" in os.path.basename(p)) or ("持仓" in os.path.basename(p))
                ]
            _POS_BLK_CACHE["cfg_sig"] = cfg_sig
            _POS_BLK_CACHE["pos_paths"] = tuple(pos_paths)
            _POS_BLK_CACHE["blk_sigs"] = {}
        if not _POS_BLK_CACHE.get("voice_enabled", True):
            return set()
        pos_paths = _POS_BLK_CACHE.get("pos_paths") or ()
        if not pos_paths:
            return set()
        cur_sigs = {}
        for p in pos_paths:
            pp = Path(p)
            if pp.is_file():
                st = pp.stat()
                cur_sigs[p] = (st.st_mtime_ns, st.st_size)
        if cur_sigs == _POS_BLK_CACHE.get("blk_sigs"):
            return set(_POS_BLK_CACHE.get("codes") or ())
        from ats.tdx_watchlist_monitor import read_watchlist
        codes: Set[str] = set()
        for p in cur_sigs:
            try:
                for c in read_watchlist(p):
                    c6 = str(c).strip().split(".")[0].zfill(6)
                    if len(c6) == 6 and c6.isdigit():
                        codes.add(c6)
            except Exception:
                continue
        _POS_BLK_CACHE["blk_sigs"] = cur_sigs
        _POS_BLK_CACHE["codes"] = frozenset(codes)
        return set(codes)
    except Exception:
        return set()


def _read_tdx_day_tail(code: str, target_day_int: int, max_bars: int = 25, base_dir: Optional[str] = None):
    """快速二进制读取 `< target_day_int` 的本地通达信 `.day` 尾部记录（最多 max_bars 根）。"""
    c = str(code or "").strip().split(".")[0].zfill(6)
    if len(c) != 6 or not c.isdigit():
        return None
    market = "sh" if c.startswith(("6", "5", "9")) else ("bj" if c.startswith(("4", "8", "920")) else "sz")
    if c.startswith("920"):
        market = "bj"
    roots: List[str] = []
    if base_dir:
        roots.append(base_dir)
    else:
        try:
            from JSONData import tdx_data_Day as tdd
            if getattr(tdd, "basedir", None):
                roots.append(str(tdd.basedir))
        except Exception:
            pass
    for root in roots:
        path = Path(root) / "Vipdoc" / market / "lday" / f"{market}{c}.day"
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
            rec_sz = _TDX_DAY_ROW.size
            if size < rec_sz or size % rec_sz != 0:
                continue
            read_n = min(size // rec_sz, max_bars + 10)
            with path.open("rb") as fp:
                fp.seek(size - read_n * rec_sz)
                raw = fp.read(read_n * rec_sz)
            rows = [r for r in _TDX_DAY_ROW.iter_unpack(raw) if r[0] < target_day_int]
            if not rows:
                return None
            return rows[-max_bars:]
        except OSError:
            continue
    return None


@dataclass
class ExhaustionMatrix:
    """盘前下跌动能衰竭静态矩阵（严格只读 < target_day 数据，支持 .npz 原子缓存）。"""
    day: str
    codes: Tuple[str, ...]
    prev_close: np.ndarray
    prev_high: np.ndarray
    prev_low: np.ndarray
    vwap_3d: np.ndarray
    vwap_5d: np.ndarray
    vwap_10d: np.ndarray
    vwap_20d: np.ndarray
    ret5d: np.ndarray
    vol_shrink: np.ndarray
    body_shrink: np.ndarray
    exhaustion_score: np.ndarray
    exhaustion_ok: np.ndarray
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
                    vwap_3d=self.vwap_3d.astype(np.float32, copy=False),
                    vwap_5d=self.vwap_5d.astype(np.float32, copy=False),
                    vwap_10d=self.vwap_10d.astype(np.float32, copy=False),
                    vwap_20d=self.vwap_20d.astype(np.float32, copy=False),
                    ret5d=self.ret5d.astype(np.float32, copy=False),
                    vol_shrink=self.vol_shrink.astype(np.float32, copy=False),
                    body_shrink=self.body_shrink.astype(np.float32, copy=False),
                    exhaustion_score=self.exhaustion_score.astype(np.float32, copy=False),
                    exhaustion_ok=self.exhaustion_ok.astype(bool, copy=False),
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
    def load_npz(cls, path: str | Path) -> "ExhaustionMatrix":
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
                vwap_3d=np.asarray(d["vwap_3d"], dtype=np.float32),
                vwap_5d=np.asarray(d["vwap_5d"], dtype=np.float32),
                vwap_10d=np.asarray(d["vwap_10d"], dtype=np.float32),
                vwap_20d=np.asarray(d["vwap_20d"], dtype=np.float32),
                ret5d=np.asarray(d["ret5d"], dtype=np.float32),
                vol_shrink=np.asarray(d["vol_shrink"], dtype=np.float32),
                body_shrink=np.asarray(d["body_shrink"], dtype=np.float32),
                exhaustion_score=np.asarray(d["exhaustion_score"], dtype=np.float32),
                exhaustion_ok=np.asarray(d["exhaustion_ok"], dtype=bool),
            )

    def aligned_to(self, target_codes: Sequence[str], *, frame: Optional[Dict[str, Any]] = None) -> "ExhaustionMatrix":
        """零磁盘 IO 将已加载的全市场 ExhaustionMatrix 重索引对齐至目标 codes 顺序。"""
        norm = tuple(str(c).strip().split(".")[0].zfill(6) for c in target_codes)
        if norm == self.codes:
            return self
        cache_key = ("aligned", len(norm), norm[0] if norm else "", norm[-1] if norm else "")
        cached = self._slot_cache.get(cache_key)
        if cached is not None and cached.codes == norm:
            return cached
        idx_map = {c: i for i, c in enumerate(self.codes)}
        n = len(norm)
        pos = np.array([idx_map.get(c, -1) for c in norm], dtype=np.int32)
        valid = pos >= 0
        pos_safe = np.where(valid, pos, 0)

        def _take_f(arr: np.ndarray, fb_key: str = "") -> np.ndarray:
            out = np.where(valid, arr[pos_safe], np.nan).astype(np.float32)
            if fb_key and frame is not None and frame.get(fb_key) is not None and len(frame[fb_key]) == n:
                fb = np.asarray(frame[fb_key], dtype=np.float32)
                out = np.where(np.isfinite(out) & (out > 0), out, fb)
            return out

        out_ok = np.where(valid, self.exhaustion_ok[pos_safe], False)
        out_sc = np.where(valid, self.exhaustion_score[pos_safe], 0.0).astype(np.float32)
        aligned = ExhaustionMatrix(
            day=self.day,
            codes=norm,
            prev_close=_take_f(self.prev_close, "prev_close"),
            prev_high=_take_f(self.prev_high, "prev_high"),
            prev_low=_take_f(self.prev_low, "prev_low"),
            vwap_3d=_take_f(self.vwap_3d, "vwap_3d"),
            vwap_5d=_take_f(self.vwap_5d, "vwap_5d"),
            vwap_10d=_take_f(self.vwap_10d),
            vwap_20d=_take_f(self.vwap_20d),
            ret5d=_take_f(self.ret5d),
            vol_shrink=_take_f(self.vol_shrink),
            body_shrink=_take_f(self.body_shrink),
            exhaustion_score=out_sc,
            exhaustion_ok=out_ok,
            source_last_date=self.source_last_date,
            is_full=self.is_full,
        )
        aligned_keys = [k for k in self._slot_cache if isinstance(k, tuple) and k and k[0] == "aligned"]
        while len(aligned_keys) >= 2:
            self._slot_cache.pop(aligned_keys.pop(0), None)
        self._slot_cache[cache_key] = aligned
        return aligned


def _finalize_exhaustion_scores(
    n: int,
    prev_close: np.ndarray,
    vwap_3d: np.ndarray,
    vwap_5d: np.ndarray,
    vwap_10d: np.ndarray,
    ret5d: np.ndarray,
    vol_shrink: np.ndarray,
    body_shrink: np.ndarray,
    prev_tail_vr: np.ndarray,
    names: Sequence[str] = (),
) -> Tuple[np.ndarray, np.ndarray]:
    pc_ok = np.isfinite(prev_close) & (prev_close > 0)
    v3_ok = np.isfinite(vwap_3d) & (vwap_3d > 0)
    v5_ok = np.isfinite(vwap_5d) & (vwap_5d > 0)
    v10_ok = np.isfinite(vwap_10d) & (vwap_10d > 0)

    is_st = np.zeros(n, dtype=bool)
    if names and len(names) == n:
        is_st = np.array([("ST" in str(nm).upper() or "退" in str(nm)) for nm in names], dtype=bool)

    below_5v = pc_ok & v5_ok & (prev_close < vwap_5d * 0.985)
    below_3v = pc_ok & v3_ok & (prev_close < vwap_3d * 0.985)
    below_10v = pc_ok & v10_ok & (prev_close < vwap_10d * 0.96)
    drop_5d = np.isfinite(ret5d) & (ret5d <= -3.0)

    exhaustion_ok = pc_ok & (~is_st) & (drop_5d | below_5v | below_3v | below_10v)

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_5v = np.where(pc_ok & v5_ok, (vwap_5d / prev_close - 1.0) * 100.0, 0.0)
        drop_pts = np.where(
            np.isfinite(ret5d),
            np.clip((-ret5d) / 12.0, 0.0, 1.0) * 45.0,
            np.clip(gap_5v / 10.0, 0.0, 1.0) * 40.0,
        )
    vs_ok = np.isfinite(vol_shrink)
    tv_ok = np.isfinite(prev_tail_vr)
    shrink_vol_pts = np.where(
        vs_ok,
        np.clip((1.15 - vol_shrink) / 0.55, 0.0, 1.0) * 20.0,
        8.0,
    ) + np.where(
        tv_ok & (prev_tail_vr <= 0.85),
        10.0,
        np.where(tv_ok & (prev_tail_vr <= 1.0), 4.0, 0.0),
    )
    bs_ok = np.isfinite(body_shrink)
    body_pts = np.where(
        bs_ok,
        np.clip((1.15 - body_shrink) / 0.60, 0.0, 1.0) * 25.0,
        10.0,
    )
    exhaustion_score = np.where(
        exhaustion_ok,
        np.clip(drop_pts + shrink_vol_pts + body_pts, 0.0, 100.0),
        0.0,
    ).astype(np.float32)
    return exhaustion_score, exhaustion_ok


def build_exhaustion_matrix_from_cube(
    cube: Any,
    day: str,
    codes: Optional[Sequence[str]] = None,
    *,
    frame: Optional[Dict[str, Any]] = None,
    names: Sequence[str] = (),
) -> ExhaustionMatrix:
    """纯 NumPy 矢量化复用 DailyHistoryCube 构建全市场超跌衰竭档案（毫秒级，零 .day 扫描）。"""
    day_s = str(day or "")[:10]
    cube_dates = [str(d)[:10] for d in (getattr(cube, "dates", ()) or ())]
    valid_rows = [i for i, d in enumerate(cube_dates) if d < day_s]
    src_last = cube_dates[valid_rows[-1]] if valid_rows else ""
    sel_rows = valid_rows[-22:]

    cube_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (getattr(cube, "codes", ()) or ()))
    norm_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in codes) if codes else cube_codes
    n = len(norm_codes)

    def _frame_arr(key: str) -> np.ndarray:
        if frame is not None and frame.get(key) is not None and len(frame[key]) == n:
            return np.asarray(frame[key], dtype=np.float32).copy()
        return np.full(n, np.nan, dtype=np.float32)

    prev_close = _frame_arr("prev_close")
    prev_high = _frame_arr("prev_high")
    prev_low = _frame_arr("prev_low")
    vwap_3d = _frame_arr("vwap_3d")
    vwap_5d = _frame_arr("vwap_5d")
    vwap_10d = np.full(n, np.nan, dtype=np.float32)
    vwap_20d = np.full(n, np.nan, dtype=np.float32)
    ret5d = np.full(n, np.nan, dtype=np.float32)
    vol_shrink = np.full(n, np.nan, dtype=np.float32)
    body_shrink = np.full(n, np.nan, dtype=np.float32)
    prev_tail_vr = _frame_arr("prev_tail_vr")

    if sel_rows and n > 0 and len(cube_codes) > 0:
        c_idx_map = {c: i for i, c in enumerate(cube_codes)}
        pos = np.array([c_idx_map.get(c, -1) for c in norm_codes], dtype=np.int32)
        in_cube = pos >= 0
        pos_safe = np.where(in_cube, pos, 0)

        close_sub = np.asarray(cube.close[sel_rows][:, pos_safe], dtype=np.float64)
        high_sub = np.asarray(cube.high[sel_rows][:, pos_safe], dtype=np.float64)
        low_sub = np.asarray(cube.low[sel_rows][:, pos_safe], dtype=np.float64)
        vol_sub = np.asarray(cube.vol[sel_rows][:, pos_safe], dtype=np.float64)
        amt_sub = np.asarray(cube.amount[sel_rows][:, pos_safe], dtype=np.float64)

        lc = np.where(in_cube, close_sub[-1], np.nan)
        lh = np.where(in_cube, high_sub[-1], np.nan)
        ll = np.where(in_cube, low_sub[-1], np.nan)

        prev_close = np.where(np.isfinite(lc) & (lc > 0), lc, prev_close).astype(np.float32)
        prev_high = np.where(np.isfinite(lh) & (lh > 0), lh, prev_high).astype(np.float32)
        prev_low = np.where(np.isfinite(ll) & (ll > 0), ll, prev_low).astype(np.float32)

        t_len = len(sel_rows)
        for k, target in ((3, vwap_3d), (5, vwap_5d), (10, vwap_10d), (20, vwap_20d)):
            sl = slice(max(0, t_len - k), t_len)
            v_k = np.where(np.isfinite(vol_sub[sl]) & (vol_sub[sl] > 0), vol_sub[sl], 0.0)
            a_k = np.where(np.isfinite(amt_sub[sl]) & (amt_sub[sl] > 0), amt_sub[sl], 0.0)
            c_k = close_sub[sl]
            sv = np.sum(v_k, axis=0)
            sa = np.sum(a_k, axis=0)
            with np.errstate(divide="ignore", invalid="ignore"):
                ratio = np.where(sv > 0, sa / sv, np.nan)
                valid_1x = in_cube & np.isfinite(ratio) & (lc > 0) & (ratio >= lc * 0.25) & (ratio <= lc * 4.0)
                valid_100x = in_cube & np.isfinite(ratio) & (lc > 0) & ((ratio / 100.0) >= lc * 0.25) & ((ratio / 100.0) <= lc * 4.0)
                c_mean = np.nanmean(np.where(np.isfinite(c_k) & (c_k > 0), c_k, np.nan), axis=0)
                calc = np.where(valid_1x, ratio, np.where(valid_100x, ratio / 100.0, np.where(in_cube, c_mean, np.nan)))
            need = (~np.isfinite(target)) | (target <= 0)
            target[:] = np.where(need & np.isfinite(calc) & (calc > 0), calc, target).astype(np.float32)

        if t_len >= 6:
            c_m6 = close_sub[-6]
            with np.errstate(divide="ignore", invalid="ignore"):
                r5 = np.where(in_cube & np.isfinite(c_m6) & (c_m6 > 0) & np.isfinite(lc) & (lc > 0), (lc / c_m6 - 1.0) * 100.0, np.nan)
            ret5d[:] = r5.astype(np.float32)
        elif t_len >= 2:
            c_0 = close_sub[0]
            with np.errstate(divide="ignore", invalid="ignore"):
                r5 = np.where(in_cube & np.isfinite(c_0) & (c_0 > 0) & np.isfinite(lc) & (lc > 0), (lc / c_0 - 1.0) * 100.0, np.nan)
            ret5d[:] = r5.astype(np.float32)

        if t_len >= 4:
            v_prev3 = np.nanmean(np.where(vol_sub[-4:-1] > 0, vol_sub[-4:-1], np.nan), axis=0)
            with np.errstate(divide="ignore", invalid="ignore"):
                vs = np.where(in_cube & (v_prev3 > 0) & (vol_sub[-1] > 0), vol_sub[-1] / v_prev3, np.nan)
            vol_shrink[:] = vs.astype(np.float32)

            rngs = high_sub - low_sub
            b_prev3 = np.nanmean(np.where(np.isfinite(rngs[-4:-1]) & (rngs[-4:-1] >= 0), rngs[-4:-1], np.nan), axis=0)
            with np.errstate(divide="ignore", invalid="ignore"):
                bs = np.where(in_cube & (b_prev3 > 0) & np.isfinite(rngs[-1]), rngs[-1] / b_prev3, np.nan)
            body_shrink[:] = bs.astype(np.float32)

    ex_score, ex_ok = _finalize_exhaustion_scores(
        n, prev_close, vwap_3d, vwap_5d, vwap_10d, ret5d, vol_shrink, body_shrink, prev_tail_vr, names
    )
    return ExhaustionMatrix(
        day=day_s,
        codes=norm_codes,
        prev_close=prev_close,
        prev_high=prev_high,
        prev_low=prev_low,
        vwap_3d=vwap_3d,
        vwap_5d=vwap_5d,
        vwap_10d=vwap_10d,
        vwap_20d=vwap_20d,
        ret5d=ret5d,
        vol_shrink=vol_shrink,
        body_shrink=body_shrink,
        exhaustion_score=ex_score,
        exhaustion_ok=ex_ok,
        source_last_date=src_last,
        is_full=bool(sel_rows),
    )


def build_exhaustion_matrix(
    day: str,
    codes: Sequence[str],
    *,
    frame: Optional[Dict[str, Any]] = None,
    names: Sequence[str] = (),
    base_dir: Optional[str] = None,
    load_local_day: bool = True,
) -> ExhaustionMatrix:
    """构建严格因果的盘前下跌动能衰竭档案（优先复用 frame 已有数组，按需补充本地 .day）。"""
    day_s = str(day or "")[:10]
    try:
        target_day_int = int(day_s.replace("-", "")) if len(day_s) == 10 else 99999999
    except ValueError:
        target_day_int = 99999999

    norm_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in codes)
    n = len(norm_codes)

    def _arr(key: str) -> np.ndarray:
        if frame is not None and frame.get(key) is not None and len(frame[key]) == n:
            return np.asarray(frame[key], dtype=np.float32).copy()
        return np.full(n, np.nan, dtype=np.float32)

    prev_close = _arr("prev_close")
    prev_high = _arr("prev_high")
    prev_low = _arr("prev_low")
    vwap_3d = _arr("vwap_3d")
    vwap_5d = _arr("vwap_5d")
    vwap_10d = np.full(n, np.nan, dtype=np.float32)
    vwap_20d = np.full(n, np.nan, dtype=np.float32)
    ret5d = np.full(n, np.nan, dtype=np.float32)
    vol_shrink = np.full(n, np.nan, dtype=np.float32)
    body_shrink = np.full(n, np.nan, dtype=np.float32)
    prev_tail_vr = _arr("prev_tail_vr")
    src_last = ""

    if load_local_day and n > 0:
        tdx_base = base_dir
        if not tdx_base:
            try:
                from JSONData import tdx_data_Day as tdd
                tdx_base = str(getattr(tdd, "basedir", "") or "")
            except Exception:
                tdx_base = ""
        if tdx_base:
            for i, code in enumerate(norm_codes):
                rows = _read_tdx_day_tail(code, target_day_int, max_bars=22, base_dir=tdx_base)
                if not rows:
                    continue
                d_int = str(rows[-1][0])
                if len(d_int) == 8:
                    d_fmt = f"{d_int[:4]}-{d_int[4:6]}-{d_int[6:8]}"
                    if d_fmt > src_last:
                        src_last = d_fmt
                closes = np.array([r[4] / 100.0 for r in rows], dtype=np.float64)
                highs = np.array([r[2] / 100.0 for r in rows], dtype=np.float64)
                lows = np.array([r[3] / 100.0 for r in rows], dtype=np.float64)
                amts = np.array([float(r[5]) for r in rows], dtype=np.float64)
                vols = np.array([float(r[6]) for r in rows], dtype=np.float64)

                lc = float(closes[-1])
                if lc <= 0:
                    continue
                if not np.isfinite(prev_close[i]) or prev_close[i] <= 0:
                    prev_close[i] = lc
                if not np.isfinite(prev_high[i]) or prev_high[i] <= 0:
                    prev_high[i] = float(highs[-1])
                if not np.isfinite(prev_low[i]) or prev_low[i] <= 0:
                    prev_low[i] = float(lows[-1])

                for k, target in ((3, vwap_3d), (5, vwap_5d), (10, vwap_10d), (20, vwap_20d)):
                    if k in (3, 5) and np.isfinite(target[i]) and target[i] > 0:
                        continue
                    sub_a = amts[-k:]
                    sub_v = vols[-k:]
                    sub_c = closes[-k:]
                    sv = float(np.sum(np.where(np.isfinite(sub_v) & (sub_v > 0), sub_v, 0.0)))
                    sa = float(np.sum(np.where(np.isfinite(sub_a) & (sub_a > 0), sub_a, 0.0)))
                    if sv > 0 and sa > 0:
                        ratio = sa / sv
                        if lc * 0.25 <= ratio <= lc * 4.0:
                            target[i] = ratio
                        elif lc * 0.25 <= (ratio / 100.0) <= lc * 4.0:
                            target[i] = ratio / 100.0
                    if (not np.isfinite(target[i]) or target[i] <= 0) and len(sub_c) > 0:
                        target[i] = float(np.mean(sub_c))

                if len(closes) >= 6 and closes[-6] > 0:
                    ret5d[i] = (lc / float(closes[-6]) - 1.0) * 100.0
                elif len(closes) >= 2 and closes[0] > 0:
                    ret5d[i] = (lc / float(closes[0]) - 1.0) * 100.0

                if len(vols) >= 4:
                    v_prev3 = float(np.mean(vols[-4:-1]))
                    if v_prev3 > 0 and vols[-1] > 0:
                        vol_shrink[i] = float(vols[-1] / v_prev3)

                if len(highs) >= 4:
                    rngs = highs - lows
                    b_prev3 = float(np.mean(rngs[-4:-1]))
                    if b_prev3 > 0:
                        body_shrink[i] = float(rngs[-1] / b_prev3)

    exhaustion_score, exhaustion_ok = _finalize_exhaustion_scores(
        n, prev_close, vwap_3d, vwap_5d, vwap_10d, ret5d, vol_shrink, body_shrink, prev_tail_vr, names
    )
    return ExhaustionMatrix(
        day=day_s,
        codes=norm_codes,
        prev_close=prev_close,
        prev_high=prev_high,
        prev_low=prev_low,
        vwap_3d=vwap_3d,
        vwap_5d=vwap_5d,
        vwap_10d=vwap_10d,
        vwap_20d=vwap_20d,
        ret5d=ret5d,
        vol_shrink=vol_shrink,
        body_shrink=body_shrink,
        exhaustion_score=exhaustion_score,
        exhaustion_ok=exhaustion_ok,
        source_last_date=src_last,
        is_full=bool(load_local_day),
    )


def _get_sec_plan(ctx: ExhaustionMatrix, frame: Dict[str, Any], f_secs: Sequence[str]):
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


def _compute_best_sprint_sector(
    ctx: ExhaustionMatrix,
    frame: Dict[str, Any],
    f_secs: Sequence[str],
    n_stk: int,
    sprint_active: np.ndarray,
    vel_5m: np.ndarray,
    vb_s: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """1+2 板块赛马点火（过滤宽基概念，优先 [行业] 与 size<=120 的紧凑主线题材）。"""
    n_sec = len(f_secs)
    best_cnt = np.zeros(n_stk, dtype=np.int32)
    best_sid = np.full(n_stk, -1, dtype=np.int32)
    sec_sprint_cnt = np.zeros(n_sec, dtype=np.int32)
    compact_mask = np.zeros(n_sec, dtype=bool)
    plan = _get_sec_plan(ctx, frame, f_secs)
    if plan is None:
        return best_cnt, best_sid, sec_sprint_cnt, compact_mask

    s_ids, sec_ids, start_idx, uniq_stk, cnts, sorted_sec, sz_arr, compact_mask = plan
    runner = sprint_active & (vb_s > 0.0) & (vel_5m > 0.35)
    weights = runner[s_ids].astype(np.int32)
    np.add.at(sec_sprint_cnt, sec_ids, weights)

    # 紧凑板块正常打分，宽基概念大幅降权至 0.05 倍，避免淹没主线
    base_score = np.where(
        sec_sprint_cnt >= 2,
        sec_sprint_cnt.astype(np.float32) * 100.0 + np.clip(120.0 - sz_arr, 0.0, 100.0),
        sec_sprint_cnt.astype(np.float32),
    )
    sec_score = np.where(compact_mask, base_score, base_score * 0.05).astype(np.float32)

    vals = sec_score[sorted_sec]
    mx = np.maximum.reduceat(vals, start_idx)
    hit = np.where(vals == np.repeat(mx, cnts), sorted_sec, -1)
    chosen_sid = np.maximum.reduceat(hit, start_idx)

    best_sid[uniq_stk] = chosen_sid
    valid_sid = best_sid >= 0
    best_cnt[valid_sid] = sec_sprint_cnt[best_sid[valid_sid]]
    return best_cnt, best_sid, sec_sprint_cnt, compact_mask


def _get_incremental_slot_arrays(
    ctx: ExhaustionMatrix,
    prices_m: np.ndarray,
    vb_m: np.ndarray,
    day_open_arr: Optional[np.ndarray],
    eff_slot: int,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """增量缓存 open_high / day_high_so_far / first_sprint_slot，将单帧耗时压至 <15ms。"""
    n_stk = prices_m.shape[1]
    cache_key = (id(prices_m), prices_m.shape)
    st = ctx._slot_cache.get("running")
    pc = ctx.prev_close
    pc_thr = np.where(np.isfinite(pc) & (pc > 0), pc, np.inf)

    if st is not None and st[0] == cache_key and st[1] <= eff_slot:
        last_slot = st[1]
        open_high = st[2]
        day_high = st[3]
        first_sprint = st[4]
        if eff_slot == last_slot:
            return open_high, day_high, first_sprint
        # 仅对新增区间 last_slot+1..eff_slot 做增量更新
        for s in range(last_slot + 1, eff_slot + 1):
            ps = prices_m[s]
            fin = np.isfinite(ps) & (ps > 0.0)
            p_safe = np.where(fin, ps, -np.inf)
            day_high = np.maximum(day_high, p_safe)
            if s <= 5:
                open_high = np.maximum(open_high, p_safe)
            if s >= 3:
                vbs = vb_m[s]
                hit = (
                    (first_sprint < 0) & fin & np.isfinite(vbs) & (vbs >= 0.05)
                    & (ps > pc_thr) & (ps > np.where(np.isfinite(open_high) & (open_high > 0), open_high, np.inf))
                )
                first_sprint = np.where(hit, s, first_sprint)
        ctx._slot_cache["running"] = (cache_key, eff_slot, open_high, day_high, first_sprint)
        return open_high, day_high, first_sprint

    # 首次或回放向后跳转：严格因果从 0..eff_slot 计算
    oh_end = min(eff_slot + 1, 6)
    oh_slice = prices_m[:oh_end]
    with np.errstate(invalid="ignore"):
        open_high = np.nanmax(np.where(np.isfinite(oh_slice) & (oh_slice > 0), oh_slice, np.nan), axis=0)
    if day_open_arr is not None and len(day_open_arr) == n_stk:
        d_op = np.asarray(day_open_arr, dtype=np.float32)
        open_high = np.where(np.isfinite(open_high) & (open_high > 0), open_high, d_op)
    open_high = np.where(np.isfinite(open_high) & (open_high > 0), open_high, -np.inf).astype(np.float32)

    so_far = prices_m[:eff_slot + 1]
    with np.errstate(invalid="ignore"):
        day_high = np.nanmax(np.where(np.isfinite(so_far) & (so_far > 0), so_far, np.nan), axis=0)
    day_high = np.where(np.isfinite(day_high) & (day_high > 0), day_high, -np.inf).astype(np.float32)

    first_sprint = np.full(n_stk, -1, dtype=np.int32)
    if eff_slot >= 3:
        oh_thr = np.where(np.isfinite(open_high) & (open_high > 0), open_high, np.inf)
        sub_p = prices_m[3:eff_slot + 1]
        sub_vb = vb_m[3:eff_slot + 1]
        ok_b = (
            np.isfinite(sub_p) & np.isfinite(sub_vb) & (sub_vb >= 0.05)
            & (sub_p > pc_thr) & (sub_p > oh_thr)
        )
        any_hit = np.any(ok_b, axis=0)
        first_sprint[any_hit] = 3 + np.argmax(ok_b[:, any_hit], axis=0)

    ctx._slot_cache["running"] = (cache_key, eff_slot, open_high, day_high, first_sprint)
    return open_high, day_high, first_sprint


def evaluate_next_day_exit_signals(
    frame: Dict[str, Any],
    eff_slot: int,
    ctx: Optional[ExhaustionMatrix],
    watched_codes: Iterable[str],
) -> List[Dict[str, Any]]:
    """
    次日不及预期双级极速出局判定（09:32 / eff_slot>=2 起即刻生效，不受 09:35 静音阻挡）。
    - NEXT_DAY_BREAK_EXIT（P0 坚决止损）：击穿昨低且破均 / 破开+破均双杀 / 冲高转弱双破；
    - NEXT_DAY_WEAK_OPEN（一级反抽减仓）：09:33+ 低开且始终无力收复昨收且走弱。
    """
    watch_set = {str(c).strip().split(".")[0].zfill(6) for c in (watched_codes or ()) if c}
    if not watch_set or eff_slot < 2 or not frame or not frame.get("codes"):
        return []
    f_codes = frame.get("codes") or ()
    f_names = frame.get("names") or ()
    n_stk = len(f_codes)
    day_s = str(frame.get("day") or "")[:10]
    mins_arr = frame.get("minutes")
    if mins_arr is not None and 0 <= eff_slot < len(mins_arr):
        m_val = int(mins_arr[eff_slot])
        clock = f"{m_val // 60:02d}:{m_val % 60:02d}"
    else:
        clock = "—"

    prices_m = frame.get("prices")
    pct_m = frame.get("day_pct_stock")
    vb_m = frame.get("vwap_bias_stock")
    if prices_m is None or pct_m is None or vb_m is None or eff_slot >= len(prices_m):
        return []

    day_open_arr = frame.get("day_open")
    prev_close_arr = ctx.prev_close if (ctx is not None and len(ctx.prev_close) == n_stk) else frame.get("prev_close")
    prev_low_arr = ctx.prev_low if (ctx is not None and len(ctx.prev_low) == n_stk) else frame.get("prev_low")
    v3_arr = ctx.vwap_3d if (ctx is not None and len(ctx.vwap_3d) == n_stk) else frame.get("vwap_3d")

    code_idx = {str(c).strip().split(".")[0].zfill(6): i for i, c in enumerate(f_codes)}
    events: List[Dict[str, Any]] = []
    for c6 in sorted(watch_set):
        i = code_idx.get(c6, -1)
        if i < 0:
            continue
        px = float(prices_m[eff_slot, i])
        dp = float(pct_m[eff_slot, i])
        vb = float(vb_m[eff_slot, i])
        if not (np.isfinite(px) and px > 0 and np.isfinite(dp) and np.isfinite(vb)):
            continue
        vwap_i = px / (1.0 + vb / 100.0) if vb > -90.0 else px
        op_i = float(day_open_arr[i]) if (day_open_arr is not None and i < len(day_open_arr) and np.isfinite(day_open_arr[i])) else float(prices_m[0, i])
        if not (np.isfinite(op_i) and op_i > 0):
            op_i = px
        pc_i = float(prev_close_arr[i]) if (prev_close_arr is not None and i < len(prev_close_arr) and np.isfinite(prev_close_arr[i])) else 0.0
        pl_i = float(prev_low_arr[i]) if (prev_low_arr is not None and i < len(prev_low_arr) and np.isfinite(prev_low_arr[i])) else 0.0
        v3_i = float(v3_arr[i]) if (v3_arr is not None and i < len(v3_arr) and np.isfinite(v3_arr[i])) else 0.0

        col_p = prices_m[:eff_slot + 1, i]
        fin_p = col_p[np.isfinite(col_p) & (col_p > 0)]
        dh_i = float(np.max(fin_p)) if len(fin_p) else px
        nm = str(f_names[i]) if i < len(f_names) else c6

        break_reason = ""
        if pl_i > 0 and px < pl_i * 0.998 and vb < -0.20:
            break_reason = f"跌破昨低{pl_i:.2f}且失守均价{vwap_i:.2f}"
        elif op_i > 0 and px < op_i * 0.990 and vb <= -0.50 and dp <= -1.2:
            break_reason = f"破开盘{op_i:.2f}与均价{vwap_i:.2f}双杀"
        elif pc_i > 0 and dh_i >= pc_i and px < op_i * 0.993 and vb <= -0.40 and dp <= -0.8:
            break_reason = f"冲高回落双破开盘{op_i:.2f}与均价{vwap_i:.2f}"

        if break_reason:
            events.append({
                "kind": "NEXT_DAY_BREAK_EXIT",
                "code": c6,
                "name": nm,
                "day": day_s,
                "clock": clock,
                "price": round(px, 2),
                "day_pct": round(dp, 2),
                "vwap_bias": round(vb, 2),
                "vwap": round(vwap_i, 2),
                "day_open": round(op_i, 2),
                "prev_close": round(pc_i, 2),
                "prev_low": round(pl_i, 2),
                "vwap_3d": round(v3_i, 2),
                "exit_reason": break_reason,
            })
        elif (
            eff_slot >= 3 and pc_i > 0 and op_i > 0
            and op_i < pc_i * 0.996 and dh_i < pc_i
            and (px <= op_i * 1.001 or vb < -0.15)
        ):
            events.append({
                "kind": "NEXT_DAY_WEAK_OPEN",
                "code": c6,
                "name": nm,
                "day": day_s,
                "clock": clock,
                "price": round(px, 2),
                "day_pct": round(dp, 2),
                "vwap_bias": round(vb, 2),
                "vwap": round(vwap_i, 2),
                "day_open": round(op_i, 2),
                "prev_close": round(pc_i, 2),
                "prev_low": round(pl_i, 2),
                "vwap_3d": round(v3_i, 2),
                "exit_reason": f"低开{op_i:.2f}未收复昨收{pc_i:.2f}",
            })
    return events


def compute_exhaustion_sprint_slot(
    frame: Dict[str, Any],
    eff_slot: int,
    ctx: Optional[ExhaustionMatrix] = None,
    *,
    limit: int = 60,
    only_actionable: bool = False,
    extra_codes: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """
    严格因果 `<= eff_slot` 计算全市场超跌反攻赛马视图与 3V/5V/10V 压力门禁状态。
    返回: {day, clock, summary, rows, stage_map}
    """
    f_codes = tuple(str(c).strip().split(".")[0].zfill(6) for c in (frame.get("codes") or ()))
    f_names = tuple(str(nm) for nm in (frame.get("names") or ()))
    f_secs = tuple(str(s) for s in (frame.get("sectors") or ()))
    n_stk = len(f_codes)
    day_s = str(frame.get("day") or "")[:10]
    mins_arr = frame.get("minutes")
    if mins_arr is not None and 0 <= eff_slot < len(mins_arr):
        m_val = int(mins_arr[eff_slot])
        clock = f"{m_val // 60:02d}:{m_val % 60:02d}"
        hhmm = (m_val // 60) * 100 + (m_val % 60)
    else:
        clock = "—"
        hhmm = 0

    if n_stk == 0 or eff_slot < 0:
        return {"day": day_s, "clock": clock, "summary": {}, "rows": [], "stage_map": {}}

    if ctx is None or ctx.codes != f_codes or ctx.day != day_s:
        ctx = build_exhaustion_matrix(day_s, f_codes, frame=frame, names=f_names, load_local_day=False)

    prices_m = np.asarray(frame.get("prices"), dtype=np.float32)
    pct_m = np.asarray(frame.get("day_pct_stock"), dtype=np.float32)
    vb_m = np.asarray(frame.get("vwap_bias_stock"), dtype=np.float32)
    vr_m = frame.get("stock_vol_ratio")
    anom_m = frame.get("stock_anomaly")

    px_s = prices_m[eff_slot]
    dp_s = pct_m[eff_slot]
    vb_s = vb_m[eff_slot]
    vr_s = np.asarray(vr_m[eff_slot], dtype=np.float32) if (vr_m is not None and eff_slot < len(vr_m)) else np.ones(n_stk, dtype=np.float32)
    vr_s = np.where(np.isfinite(vr_s) & (vr_s > 0), vr_s, 1.0)
    anom_s = np.asarray(anom_m[eff_slot], dtype=np.float32) if (anom_m is not None and eff_slot < len(anom_m)) else np.zeros(n_stk, dtype=np.float32)

    valid_m = np.isfinite(px_s) & (px_s > 0.0) & np.isfinite(dp_s) & np.isfinite(vb_s)

    with np.errstate(divide="ignore", invalid="ignore"):
        vwap_s = np.where(valid_m & (vb_s > -90.0), px_s / (1.0 + vb_s / 100.0), px_s)

    # 增量缓存运行高点/开盘高点/首次起跑槽
    open_high, day_high_so_far, first_sprint_slot = _get_incremental_slot_arrays(
        ctx, prices_m, vb_m, frame.get("day_open"), eff_slot
    )
    day_high_safe = np.where(np.isfinite(day_high_so_far) & (day_high_so_far > 0), day_high_so_far, px_s)

    s3 = max(0, eff_slot - 3)
    s5 = max(0, eff_slot - 5)
    vel_3m = np.where(np.isfinite(pct_m[s3]) & np.isfinite(dp_s), dp_s - pct_m[s3], 0.0)
    vel_5m = np.where(np.isfinite(pct_m[s5]) & np.isfinite(dp_s), dp_s - pct_m[s5], 0.0)

    pc = ctx.prev_close
    ph = ctx.prev_high
    pl = ctx.prev_low
    v3 = ctx.vwap_3d
    v5 = ctx.vwap_5d
    v10 = ctx.vwap_10d
    v20 = ctx.vwap_20d

    b1_vw = valid_m & (px_s > vwap_s) & (vb_s >= 0.05)
    b2_c = valid_m & np.isfinite(pc) & (pc > 0) & (px_s > pc)
    b3_oh = valid_m & (eff_slot >= 3) & np.isfinite(open_high) & (open_high > 0) & (px_s > open_high)
    b4_h = valid_m & np.isfinite(ph) & (ph > 0) & (px_s > ph)
    b5_3v = valid_m & np.isfinite(v3) & (v3 > 0) & (px_s >= v3 * 1.003)

    break_mask = (
        (b1_vw.astype(np.int32) * BIT_VWAP)
        | (b2_c.astype(np.int32) * BIT_PREV_CLOSE)
        | (b3_oh.astype(np.int32) * BIT_OPEN_HIGH)
        | (b4_h.astype(np.int32) * BIT_PREV_HIGH)
        | (b5_3v.astype(np.int32) * BIT_VWAP_3D)
    )
    break_cnt = (
        b1_vw.astype(np.int32)
        + b2_c.astype(np.int32)
        + b3_oh.astype(np.int32)
        + b4_h.astype(np.int32)
        + b5_3v.astype(np.int32)
    )

    sprint_active = ctx.exhaustion_ok & valid_m & (break_cnt >= 2)
    sec_cnt, sec_sid, sec_sprint_cnt, compact_mask = _compute_best_sprint_sector(
        ctx, frame, f_secs, n_stk, sprint_active, vel_5m, vb_s
    )

    with np.errstate(divide="ignore", invalid="ignore"):
        day_dd_pct = np.where(day_high_safe > 0, (1.0 - px_s / day_high_safe) * 100.0, 0.0)
        dist_3v = np.where(np.isfinite(v3) & (v3 > 0) & valid_m, (v3 / px_s - 1.0) * 100.0, np.nan)
        dist_5v = np.where(np.isfinite(v5) & (v5 > 0) & valid_m, (v5 / px_s - 1.0) * 100.0, np.nan)
        dist_10v = np.where(np.isfinite(v10) & (v10 > 0) & valid_m, (v10 / px_s - 1.0) * 100.0, np.nan)

    # 缓存每股涨停幅度与双创标记（避免每帧重新字符串解析 5,552 次）
    lim_cached = ctx._slot_cache.get("limits")
    if lim_cached is not None and lim_cached[0] == n_stk:
        limits, is_20 = lim_cached[1], lim_cached[2]
    else:
        limits = np.array([_limit_pct_for_code(c, f_names[i] if i < len(f_names) else "") for i, c in enumerate(f_codes)], dtype=np.float32)
        is_20 = np.array([_is_20cm_or_bse(c) for c in f_codes], dtype=bool)
        ctx._slot_cache["limits"] = (n_stk, limits, is_20)
    min_3v_gap = np.where(is_20, 3.5, 2.5)

    stage = np.full(n_stk, STAGE_NONE, dtype=np.int32)
    ex_ok = ctx.exhaustion_ok & valid_m
    is_sealed = ex_ok & (dp_s >= (limits - 0.25))

    has_v3 = np.isfinite(v3) & (v3 > 0)
    has_v5 = np.isfinite(v5) & (v5 > 0)
    has_v10 = np.isfinite(v10) & (v10 > 0)

    # 核心防套牢门禁：3V 遇阻·禁追
    hit_3v_pullback = ex_ok & has_v3 & (day_high_safe >= v3 * 0.992) & (px_s < v3 * 1.002)
    near_3v_weak = (
        ex_ok & has_v3 & (dist_3v >= 0.0) & (dist_3v <= 1.8)
        & ((vr_s < 2.2) | (day_dd_pct >= 0.8) | (vel_5m <= 0.3))
    )
    is_3v_resist = (hit_3v_pullback | near_3v_weak) & (~is_sealed)

    # 上方 5V / 10V 遇阻回落
    hit_5v_resist = ex_ok & has_v5 & (day_high_safe >= v5 * 0.992) & (px_s < v5 * 1.003) & (day_dd_pct >= 1.2)
    hit_10v_resist = ex_ok & has_v10 & (day_high_safe >= v10 * 0.992) & (day_dd_pct >= 1.0)
    near_5v_fade = ex_ok & has_v5 & (dist_5v >= -0.3) & (dist_5v < 1.5) & (day_dd_pct >= 0.8)
    near_10v_fade = ex_ok & has_v10 & (dist_10v >= -0.3) & (dist_10v < 1.5) & (day_dd_pct >= 0.8)
    is_p_resist = (hit_5v_resist | hit_10v_resist | near_5v_fade | near_10v_fade) & (~is_sealed) & (~is_3v_resist)

    # 第二买点：放量实体站稳 3V 上方且距下一重压力仍有空间
    next_gap_after_3v = np.where(
        has_v5 & (v5 > px_s),
        dist_5v,
        np.where(has_v10 & (v10 > px_s), dist_10v, 10.0),
    )
    is_3v_break = (
        ex_ok & has_v3 & (~is_sealed) & (~is_3v_resist) & (~is_p_resist)
        & (px_s >= v3 * 1.005) & (day_dd_pct <= 1.0) & (vr_s >= 2.2)
        & (px_s > vwap_s) & (vb_s > 0.0) & (next_gap_after_3v >= 2.5)
    )

    # 第一买点：低位安全起跑窗；尾盘 (>=14:30) 仍在 3V 下方严禁触发起跑开仓！
    safe_headroom_to_3v = np.where(
        has_v3,
        dist_3v >= min_3v_gap,
        np.where(has_v5, dist_5v >= 3.5, True),
    )
    late_below_3v = (hhmm >= 1430) & has_v3 & (px_s < v3 * 1.003)
    is_launch = (
        ex_ok & (~is_sealed) & (~is_3v_resist) & (~is_p_resist) & (~is_3v_break)
        & (~late_below_3v)
        & (break_cnt >= 3) & b1_vw & b2_c & b3_oh
        & ((vel_5m >= 0.6) | (dp_s >= 1.0)) & (day_dd_pct <= 1.2)
        & safe_headroom_to_3v
    )

    is_watch = (
        ex_ok & (~is_sealed) & (~is_3v_resist) & (~is_p_resist) & (~is_3v_break) & (~is_launch)
        & (break_cnt >= 2) & (vb_s >= 0.0)
    )

    stage[is_watch] = STAGE_WATCH
    stage[is_launch] = STAGE_LAUNCH
    stage[is_3v_break] = STAGE_3V_BREAK_ACCEL
    stage[is_p_resist] = STAGE_PRESSURE_RESIST
    stage[is_3v_resist] = STAGE_3V_RESIST
    stage[is_sealed] = STAGE_SEALED

    early_bonus = np.where(
        first_sprint_slot >= 0,
        np.clip((45.0 - first_sprint_slot) / 40.0, 0.0, 1.0) * 14.0,
        0.0,
    )
    sec_bonus = np.where(sec_cnt >= 2, np.clip(sec_cnt * 3.0, 6.0, 14.0), 0.0)
    sprint_score = (
        ctx.exhaustion_score * 0.24
        + break_cnt.astype(np.float32) * 9.0
        + np.clip(np.maximum(vel_5m, vel_3m) * 6.0, 0.0, 22.0)
        + np.clip((vr_s - 0.8) * 6.0, 0.0, 16.0)
        + early_bonus
        + sec_bonus
    )
    sprint_score = np.where(ex_ok, np.clip(sprint_score, 0.0, 100.0), 0.0)

    stage_priority = np.zeros(n_stk, dtype=np.int32)
    stage_priority[is_launch] = 1
    stage_priority[is_3v_break] = 1
    stage_priority[is_watch] = 2
    stage_priority[is_3v_resist] = 3
    stage_priority[is_p_resist] = 3
    stage_priority[is_sealed] = 4

    cand_mask = stage > STAGE_NONE
    if only_actionable:
        cand_mask &= (stage == STAGE_LAUNCH) | (stage == STAGE_3V_BREAK_ACCEL)

    cand_indices = np.flatnonzero(cand_mask)
    if len(cand_indices) > 0:
        sort_keys = stage_priority[cand_indices].astype(np.float64) * 1000.0 - sprint_score[cand_indices].astype(np.float64)
        sorted_cands = cand_indices[np.argsort(sort_keys, kind="mergesort")]
        order = sorted_cands[:max(1, int(limit))]
    else:
        sorted_cands = np.empty(0, dtype=np.int32)
        order = np.empty(0, dtype=np.int32)

    # 仅针对 order + 前 120 高分候选 + extra_codes 构造 stage_map，消除无意义 Python dict 分配
    map_idx_set: Set[int] = {int(x) for x in order.tolist()}
    map_idx_set.update(int(x) for x in sorted_cands[:120].tolist())
    if extra_codes:
        extra_set = {str(c).strip().split(".")[0].zfill(6) for c in extra_codes if c}
        for i, c in enumerate(f_codes):
            if c in extra_set and int(stage[i]) > STAGE_NONE:
                map_idx_set.add(i)

    def _pick_pressure(i: int, st: int) -> Tuple[str, float, float]:
        px_i = float(px_s[i])
        if st == STAGE_3V_RESIST and has_v3[i]:
            return "3V", float(v3[i]), (float(v3[i]) / px_i - 1.0) * 100.0
        if st == STAGE_PRESSURE_RESIST:
            if hit_5v_resist[i] or near_5v_fade[i]:
                return "5V", float(v5[i]), (float(v5[i]) / px_i - 1.0) * 100.0
            if hit_10v_resist[i] or near_10v_fade[i]:
                return "10V", float(v10[i]), (float(v10[i]) / px_i - 1.0) * 100.0
        for lbl, arr in (("3V", v3), ("5V", v5), ("10V", v10), ("20V", v20)):
            val = float(arr[i])
            if np.isfinite(val) and val > px_i * 1.001:
                return lbl, val, (val / px_i - 1.0) * 100.0
        return "", 0.0, 0.0

    stage_map: Dict[str, Dict[str, Any]] = {}
    for i in map_idx_set:
        st = int(stage[i])
        c6 = f_codes[i]
        p_lbl, p_px, p_gap = _pick_pressure(i, st)
        px_i = float(px_s[i])
        vw_i = float(vwap_s[i])
        oh_i = float(open_high[i]) if (np.isfinite(open_high[i]) and open_high[i] > 0) else vw_i
        pl_i = float(pl[i]) if np.isfinite(pl[i]) else 0.0
        stop_base = min(vw_i, oh_i) * 0.992
        stop_px = max(pl_i, stop_base) if (pl_i > 0 and pl_i < px_i) else stop_base
        if st == STAGE_3V_BREAK_ACCEL and has_v3[i]:
            stop_px = max(vw_i, float(v3[i]) * 0.992)
        if stop_px >= px_i:
            stop_px = vw_i * 0.992

        sid_i = int(sec_sid[i])
        sec_name = f_secs[sid_i] if 0 <= sid_i < len(f_secs) else ""
        stage_map[c6] = {
            "code": c6,
            "name": f_names[i] if i < len(f_names) else c6,
            "stage": st,
            "stage_label": STAGE_LABELS[st],
            "buyable": st in (STAGE_LAUNCH, STAGE_3V_BREAK_ACCEL),
            "price": round(px_i, 2),
            "day_pct": round(float(dp_s[i]), 2),
            "vwap_bias": round(float(vb_s[i]), 2),
            "vwap": round(vw_i, 2),
            "vwap_3d": round(float(v3[i]), 2) if has_v3[i] else 0.0,
            "vwap_5d": round(float(v5[i]), 2) if has_v5[i] else 0.0,
            "vol_ratio": round(float(vr_s[i]), 2),
            "sprint_score": round(float(sprint_score[i]), 1),
            "exhaustion_score": round(float(ctx.exhaustion_score[i]), 1),
            "break_cnt": int(break_cnt[i]),
            "break_mask": int(break_mask[i]),
            "broken_cn": format_broken_anchors(int(break_mask[i])),
            "pressure_label": p_lbl,
            "pressure_px": round(p_px, 2),
            "pressure_gap_pct": round(p_gap, 2),
            "stop_px": round(stop_px, 2),
            "sector": sec_name,
            "sector_sprint_cnt": int(sec_cnt[i]),
            "first_sprint_slot": int(first_sprint_slot[i]),
        }

    rows: List[Dict[str, Any]] = []
    for i in order.tolist():
        c6 = f_codes[i]
        info = stage_map[c6]
        st = info["stage"]
        lim = float(limits[i])
        hr = max(0.0, round(lim - info["day_pct"], 2))
        f_slot = info["first_sprint_slot"]
        f_clk = (
            f"{int(mins_arr[f_slot]) // 60:02d}:{int(mins_arr[f_slot]) % 60:02d}"
            if (mins_arr is not None and 0 <= f_slot < len(mins_arr))
            else clock
        )
        p_lbl, p_px, p_gap = info["pressure_label"], info["pressure_px"], info["pressure_gap_pct"]
        tag = info["stage_label"]
        if st == STAGE_PRESSURE_RESIST and p_lbl:
            tag = f"⚠️遇阻{p_lbl}"

        if st == STAGE_3V_RESIST:
            hint = f"3V({p_px:.2f})遇阻回落 · 守VW{info['stop_px']:.2f}"
        elif st == STAGE_PRESSURE_RESIST:
            hint = f"触{p_lbl}({p_px:.2f})回落 · 守{info['stop_px']:.2f}"
        elif st == STAGE_3V_BREAK_ACCEL:
            p_txt = f"距{p_lbl}+{p_gap:.1f}%" if p_lbl else "上方无近压"
            hint = f"站稳3V({info['vwap_3d']:.2f}) · {p_txt}"
        elif st == STAGE_LAUNCH:
            p_txt = f"距{p_lbl}+{p_gap:.1f}%" if p_lbl else "突破蓄势"
            hint = f"破{info['break_cnt']}/5({info['broken_cn']}) · {p_txt}"
        elif st == STAGE_SEALED:
            hint = "已封板 · 关注同板块龙二"
        elif late_below_3v[i]:
            hint = "⚠️尾盘3V下·慎开仓"
        else:
            hint = f"衰竭分{info['exhaustion_score']:.0f} · 待破开高"

        sec_txt = f"{info['sector']}({info['sector_sprint_cnt']}只)" if info["sector"] else "独立"
        reason = (
            f"{tag} | 起跑{f_clk} | 穿透{info['break_cnt']}/5({info['broken_cn']}) | "
            f"衰竭{info['exhaustion_score']:.0f} | 量比{info['vol_ratio']:.1f}x | "
            f"压力{p_lbl}:{p_px:.2f}({p_gap:+.1f}%) | 防守{info['stop_px']:.2f} | {sec_txt}"
        )
        rows.append({
            "code": c6,
            "name": info["name"],
            "catch_time": f_clk,
            "price": info["price"],
            "day_pct": info["day_pct"],
            "vwap_bias": info["vwap_bias"],
            "headroom_pct": hr,
            "support_price": info["stop_px"],
            "momentum_5m": round(float(vel_5m[i]), 2),
            "anomaly": round(float(anom_s[i]) if np.isfinite(anom_s[i]) else 0.0, 0),
            "vol_ratio": info["vol_ratio"],
            "action_tag": tag,
            "action_priority": 1 if st in (STAGE_LAUNCH, STAGE_3V_BREAK_ACCEL) else (2 if st == STAGE_WATCH else 3),
            "buyable": info["buyable"],
            "action_hint": hint,
            "action_reason": reason,
            "gradient": 3 if st in (STAGE_LAUNCH, STAGE_3V_BREAK_ACCEL) else (2 if st == STAGE_WATCH else 1),
            "gradient_label": "超跌可买" if info["buyable"] else ("压力禁追" if st in (STAGE_3V_RESIST, STAGE_PRESSURE_RESIST) else "观察"),
            "strong_keep": info["buyable"],
            "sector": info["sector"],
            "sector_follow_strength": float(min(100, info["sector_sprint_cnt"] * 20)),
            "resonance_count": info["sector_sprint_cnt"],
            "resonance_badge": "超跌+板块" if info["sector_sprint_cnt"] >= 2 else "超跌反攻",
            "days_tracked": 1,
            "strong_days": 1 if info["buyable"] else 0,
            "cum_return_pct": 0.0,
            "mfe_pct": 0.0,
            "drawdown_from_peak_pct": round(float(day_dd_pct[i]), 2),
            "profit_state": f"止损{info['stop_px']:.2f}",
            "compact_sector": info["sector"],
            "compact_fs": float(min(100, info["sector_sprint_cnt"] * 20)),
            "pressure_label": p_lbl,
            "pressure_px": p_px,
            "pressure_gap_pct": p_gap,
            "sprint_score": info["sprint_score"],
            "exhaustion_score": info["exhaustion_score"],
            "break_cnt": info["break_cnt"],
            "broken_cn": info["broken_cn"],
            "first_sprint_clock": f_clk,
            "vwap_3d": info["vwap_3d"],
            "vwap_5d": info["vwap_5d"],
            "stage": st,
            "horse_race_score": info["sprint_score"],
        })

    # top_sectors 仅从紧凑板块（行业或非宽基 size<=120）选取
    top_sec_idx = np.flatnonzero(compact_mask & (sec_sprint_cnt >= 2))
    top_secs = []
    if len(top_sec_idx) > 0:
        sec_ord = top_sec_idx[np.argsort(-sec_sprint_cnt[top_sec_idx], kind="mergesort")[:3]]
        top_secs = [f"{f_secs[int(si)]}({int(sec_sprint_cnt[int(si)])})" for si in sec_ord if 0 <= int(si) < len(f_secs)]

    return {
        "day": day_s,
        "clock": clock,
        "summary": {
            "launch_cnt": int(np.sum(is_launch)),
            "break3v_cnt": int(np.sum(is_3v_break)),
            "resist3v_cnt": int(np.sum(is_3v_resist)),
            "resist_p_cnt": int(np.sum(is_p_resist)),
            "sealed_cnt": int(np.sum(is_sealed)),
            "top_sectors": top_secs,
        },
        "rows": rows,
        "stage_map": stage_map,
    }

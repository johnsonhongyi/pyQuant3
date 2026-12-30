# -*- coding: utf-8 -*-
"""ats/fusion/sector.py — 赛道（板块）层。

用户的原话：**"个股分类是蓄势，板块才是赛道。赛马了半天忘记赛道了。"**

所以这里把"赛道"做成一等公民：
    - 行业取自盘前宽表 `hangye`（三级行业名，取二级作为赛道，避免过碎）；
    - 每根 bar 用全池数据算每个赛道的**实时强度**（成员平均涨幅、上涨占比）；
    - 再把赛道强度映射回个股：`sector_pct / sector_rank / sector_breadth / sector_resonance`。

只读，纯计算，不依赖外部接口。
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    from JSONData.tdx_hdf5_api import _HDF_GLOBAL_LOCK
    _H5_LOCK = _HDF_GLOBAL_LOCK
except Exception:
    _H5_LOCK = threading.RLock()

_CANDIDATES = (
    r"G:/tdx_last_df.h5",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "JSONData", "tdx_last_df.h5"),
)


def resolve_h5_path(name: str, fallback_candidates: tuple = ()) -> Optional[str]:
    """统一自适应查找 H5 数据文件：优先 app_root/JSONData，其次 RAMDisk，再其次 tdx_all_df_path，最后兜底候选。"""
    fname = name if name.endswith(".h5") else f"{name}.h5"
    stem = name[:-3] if name.endswith(".h5") else name
    try:
        from sys_utils import get_app_root
        cand = os.path.join(get_app_root(), "JSONData", fname)
        if os.path.exists(cand):
            return cand
    except Exception:
        pass
    try:
        from JohnsonUtil import commonTips as cct  # type: ignore
        for resolver in (
            lambda: cct.get_ramdisk_path(fname),
            lambda: cct.get_run_path_tdx_Path(stem),
            lambda: cct.get_run_path_tdx(stem),
        ):
            try:
                p = resolver()
                if p and os.path.exists(p):
                    return p
            except Exception:
                continue
    except Exception:
        pass
    return next((p for p in fallback_candidates if p and os.path.exists(p)), None)


def _find_last_df_path() -> Optional[str]:
    return resolve_h5_path("tdx_last_df", _CANDIDATES)


_DEFAULT_RESAMPLE_LABELS = ("d", "2d", "3d", "5d", "45d", "w", "m", "3M")
_DEFAULT_RESAMPLE_DAYS = {
    "d": 120,
    "2d": 200,
    "3d": 200,
    "5d": 300,
    "45d": 3000,
    "w": 300,
    "m": 550,
    "3M": 4000,
}


def _get_resample_config() -> Tuple[Tuple[str, ...], Dict[str, int]]:
    """从 JohnsonUtil.johnson_cons 动态读取 Resample_LABELS 与 Resample_LABELS_Days。"""
    try:
        from JohnsonUtil import johnson_cons as ct  # type: ignore

        labels = tuple(getattr(ct, "Resample_LABELS", _DEFAULT_RESAMPLE_LABELS))
        days_map = dict(getattr(ct, "Resample_LABELS_Days", _DEFAULT_RESAMPLE_DAYS))
        if labels and days_map:
            return labels, days_map
    except Exception:
        pass
    return _DEFAULT_RESAMPLE_LABELS, dict(_DEFAULT_RESAMPLE_DAYS)


def build_last_df_key(
    resample: str = "d",
    *,
    ptype: str = "low",
    filter_flag: str = "y",
    dl: Optional[int] = None,
) -> str:
    """按 tdx_data_Day.py 命名规范与 johnson_cons.Resample_LABELS_Days 动态构造表名。"""
    r = str(resample or "d").strip()
    if dl is None:
        _, days_map = _get_resample_config()
        dl = days_map.get(r)
    if dl is None:
        return ""
    return f"/{ptype}_{r}_{int(dl)}_{filter_flag}_all"


def read_last_df_table(
    path: Optional[str],
    columns: Optional[List[str]] = None,
    *,
    resample: str = "d",
    ptype: str = "low",
    filter_flag: str = "y",
    dl: Optional[int] = None,
    preferred_key: Optional[str] = None,
    strict_resample: bool = True,
) -> Optional[Any]:
    """动态自适应读取 tdx_last_df.h5 多周期宽表（兼容 fixed/table 格式与跨线程锁保护）。

    表名严格由 JohnsonUtil.johnson_cons 的 Resample_LABELS / Resample_LABELS_Days 与
    tdx_data_Day.py 命名规范 /{ptype}_{resample}_{dl}_{filter}_all 动态生成与精确匹配：
    - 默认按 resample="d" 读取日线表（/low_d_120_y_all）；
    - 支持按需传 resample="2d"/"3d"/"5d"/"45d"/"w"/"m"/"3M" 读取对应周期表；
    - strict_resample=True 时仅精确命中目标周期表，缺失返回 None，绝不跨周期混用或误读废弃天数表；
    - strict_resample=False 仅用于与周期无关的静态元数据（hangye/category/name），按 Resample_LABELS 顺序回退。
    """
    if not path or not os.path.isfile(path):
        return None
    import pandas as pd

    def _pick_and_read(store) -> Optional[Any]:
        keys = list(store.keys())
        if not keys:
            return None
        r = str(resample or "d").strip()
        if preferred_key:
            pk = preferred_key if preferred_key.startswith("/") else f"/{preferred_key}"
            target_key = pk
        else:
            target_key = build_last_df_key(
                resample=r, ptype=ptype, filter_flag=filter_flag, dl=dl
            )

        use_key: Optional[str] = target_key if (target_key and target_key in keys) else None

        if use_key is None:
            if strict_resample:
                return None
            labels, _ = _get_resample_config()
            for lbl in labels:
                if lbl == r:
                    continue
                cand = build_last_df_key(
                    resample=lbl, ptype=ptype, filter_flag=filter_flag
                )
                if cand and cand in keys:
                    use_key = cand
                    break
            if use_key is None:
                use_key = next((k for k in keys if "all" in k.lower()), keys[0])

        df = store[use_key]
        if df is None or df.empty:
            return None
        if columns:
            keep = [c for c in columns if c in df.columns]
            if not keep:
                return None
            return df[keep]
        return df

    try:
        from JSONData.tdx_hdf5_api import SafeHDFStore
        with SafeHDFStore(path, mode="r", lock_timeout=10.0) as st:
            return _pick_and_read(st)
    except Exception:
        with _H5_LOCK:
            with pd.HDFStore(path, mode="r") as st:
                return _pick_and_read(st)


def _level2(name: str) -> str:
    """'计算机-IT服务-IT服务Ⅲ' -> '计算机-IT服务'；异常值归到 '未分类'。"""
    s = str(name or "").strip()
    if not s or s in ("0", "--", "nan", "None"):
        return "未分类"
    parts = s.split("-")
    if len(parts) >= 2:
        return parts[0] + "-" + parts[1]
    return s


class SectorMap:
    """code -> 赛道，以及赛道成员索引。"""

    def __init__(self, path: Optional[str] = None):
        self.path = path or _find_last_df_path()
        self.code2sector: Dict[str, str] = {}
        self.ok = False
        self._load()

    def _load(self) -> None:
        if self.path:
            try:
                df = read_last_df_table(self.path, columns=["hangye"], resample="d", strict_resample=False)
                if df is not None and not df.empty:
                    for code, row in df.iterrows():
                        self.code2sector[str(code).zfill(6)] = _level2(row.get("hangye"))
                    self.ok = bool(self.code2sector)
            except Exception:
                self.ok = False
        try:
            from ats.fusion.tdx_sector_roster import load_local_tdx_industry_map
            local_hy = load_local_tdx_industry_map()
            if local_hy:
                for code, ind_name in local_hy.items():
                    c = str(code).zfill(6)
                    cur = self.code2sector.get(c, "")
                    if not cur or cur == "未分类":
                        self.code2sector[c] = str(ind_name).strip()
                if self.code2sector:
                    self.ok = True
        except Exception:
            pass

    def get(self, code: str) -> str:
        return self.code2sector.get(str(code).zfill(6), "未分类")

    def build_index(self, codes: List[str]) -> Dict[str, np.ndarray]:
        """返回 {赛道: 成员在 codes 中的下标数组}。"""
        buckets: Dict[str, List[int]] = {}
        for i, c in enumerate(codes):
            buckets.setdefault(self.get(c), []).append(i)
        return {k: np.asarray(v, dtype="int64") for k, v in buckets.items()}


def sector_strength(
    pct: np.ndarray,
    valid: np.ndarray,
    index: Dict[str, np.ndarray],
) -> Dict[str, float]:
    """单个时点的赛道强度：成员平均涨幅。"""
    out: Dict[str, float] = {}
    for name, idx in index.items():
        m = valid[idx]
        if m.sum() < 3:
            continue
        out[name] = float(np.nanmean(pct[idx][m]))
    return out


class ThemeMap:
    """code -> 概念标签（本地 category 字段，388 个标签，含机器人概念/人形机器人等）。

    本地概念是"第一手"的：盘中就能算强度，不必等外部热榜更新；
    外部热榜（同花顺/东财/淘股吧）作为"马已经跑起来"的确认，见 load_external_heat。
    """

    # 过于宽泛的标签不参与"赛道"判断（几乎全市场都有）
    BROAD = {"深股通", "沪股通", "国企改革", "融资融券", "转融券标的", "MSCI概念", "标普道琼斯A股"}

    def __init__(self, path: Optional[str] = None):
        self.path = path or _find_last_df_path()
        self.code2tags: Dict[str, List[str]] = {}
        self.ok = False
        if self.path:
            self._load()

    def _load(self) -> None:
        try:
            df = read_last_df_table(self.path, columns=["category"], resample="d", strict_resample=False)
            if df is not None and not df.empty:
                for code, row in df.iterrows():
                    raw = str(row.get("category") or "")
                    tags = [
                        t.strip() for t in raw.split(";")
                        if t.strip() and t.strip() not in self.BROAD and t.strip() not in ("0", "--", "nan", "None")
                    ]
                    if tags:
                        self.code2tags[str(code).zfill(6)] = tags
                self.ok = bool(self.code2tags)
        except Exception:
            self.ok = False

    def get(self, code: str) -> List[str]:
        return self.code2tags.get(str(code).zfill(6), [])

    def build_index(self, codes: List[str], min_members: int = 10) -> Dict[str, np.ndarray]:
        buckets: Dict[str, List[int]] = {}
        for i, c in enumerate(codes):
            for t in self.get(c):
                buckets.setdefault(t, []).append(i)
        return {k: np.asarray(v, dtype="int64") for k, v in buckets.items() if len(v) >= min_members}


_TMAP: Optional[ThemeMap] = None
_TMAP_SIG: Optional[Tuple[str, int, int]] = None
_TMAP_LAST_CHECK: float = 0.0
_TMAP_LOCK = threading.RLock()


def reset_theme_map_cache() -> None:
    """显式清空概念标签缓存，供盘前跨交易日重置调用。"""
    global _TMAP, _TMAP_SIG, _TMAP_LAST_CHECK
    with _TMAP_LOCK:
        _TMAP = None
        _TMAP_SIG = None
        _TMAP_LAST_CHECK = 0.0


def get_theme_map() -> ThemeMap:
    import time as _time
    global _TMAP, _TMAP_SIG, _TMAP_LAST_CHECK
    now_m = _time.monotonic()
    with _TMAP_LOCK:
        if _TMAP is not None and (now_m - _TMAP_LAST_CHECK) < 60.0:
            return _TMAP
        _TMAP_LAST_CHECK = now_m
        cur_path = _find_last_df_path()
        cur_sig: Optional[Tuple[str, int, int]] = None
        if cur_path:
            try:
                st = os.stat(cur_path)
                cur_sig = (cur_path, int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                cur_sig = None
        if _TMAP is None or (cur_sig is not None and cur_sig != _TMAP_SIG):
            _TMAP = ThemeMap(cur_path)
            _TMAP_SIG = cur_sig
        return _TMAP


def load_external_heat(day: str, root: Optional[str] = None) -> Dict[str, int]:
    """读取外部热榜（同花顺/东财/淘股吧）当日报表，格式：
        {"themes": [{"name": "机器人", "rank": 1, "pct": 5.2}, ...]}
    文件不存在则返回空——不联网、不阻塞。
    """
    import json

    if not root:
        try:
            from sys_utils import get_app_root
            root = get_app_root()
        except Exception:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    base = os.path.join(root, "logs", "heat_boards")
    path = os.path.join(base, "{}.json".format(day))
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = {}
        for item in (data.get("themes") or []):
            name = str(item.get("name") or "").strip()
            if name:
                out[name] = int(item.get("rank") or 99)
        return out
    except Exception:
        return {}


def verify_heat(
    local_theme_rank: Dict[str, float],
    external_heat: Dict[str, int],
    top_n: int = 20,
) -> Dict[str, Any]:
    """热榜对答案：本地概念强度排名 vs 外部热榜排名。

    热榜不参与打分——它是"收盘后核对答案"用的：
        hit     我们本地排前 N、热榜也排前 N  -> 本地挖掘有效
        missed  热榜前 N，我们没进前 N        -> 本地漏了（板块不够细/启动更早）
        noise   我们前 N，热榜没有            -> 本地多报（可能是伪热点）
    """
    if not local_theme_rank or not external_heat:
        return {"ok": False, "reason": "缺少本地或外部热榜数据"}

    local_sorted = [k for k, _ in sorted(local_theme_rank.items(), key=lambda x: -x[1])][:top_n]
    heat_sorted = [k for k, _ in sorted(external_heat.items(), key=lambda x: x[1])][:top_n]
    lset, hset = set(local_sorted), set(heat_sorted)
    return {
        "ok": True,
        "hit": sorted(lset & hset),
        "missed": sorted(hset - lset),
        "noise": sorted(lset - hset),
        "recall": round(len(lset & hset) / max(1, len(hset)), 3),
    }


_SMAP: Optional[SectorMap] = None


def get_sector_map() -> SectorMap:
    global _SMAP
    if _SMAP is None:
        _SMAP = SectorMap()
    return _SMAP

# -*- coding: utf-8 -*-
"""分钟级全局潮汐与多维资金地形底座，行情读取及计算均由单个后台任务持有。"""
from __future__ import annotations

import gzip
import json
import os
import re
import tempfile
import threading
import time
import warnings
import weakref
import zlib
from collections import deque
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd

from ats.fusion.replay import MINUTE_PUBLICATION_LAG, day_bounds, default_cache_path, load_minute_cache
from ats.fusion.tide_discovery import TideSignalSource, TideStructure
from sys_utils import get_app_root


MINUTES = np.r_[570:691, 780:901]
AUCTION_FINAL_START = (9 * 60 + 25) * 60
CONTINUOUS_OPEN = int(MINUTES[0]) * 60
_MINUTE_TO_SLOT = np.full(1440, -1, dtype=np.int16)
_MINUTE_TO_SLOT[MINUTES] = np.arange(len(MINUTES), dtype=np.int16)
SPLIT = 121
WINDOW = 5
HOLD_AGE = 540  # 适配生产 3 分钟采样间隔(中位180s/p90=240s) + 发布滞后，同时满足10分钟过期边界
MAX_AGE = HOLD_AGE  # 向后兼容别名
EQUITY = re.compile(r'(?:00[0-3]|30[01]|60[0135]|68[89]|920)\d{3}$')


@dataclass
class _LiveQuoteBatch:
    """轻量 1D NumPy 实时行情快照容器，免除主线程 DataFrame 拷贝开销。"""
    codes: np.ndarray
    ticktime: Any
    price: np.ndarray
    trade_date: Union[str, np.ndarray] = ''
    open: Optional[np.ndarray] = None
    low: Optional[np.ndarray] = None
    volume: Optional[np.ndarray] = None
    amount: Optional[np.ndarray] = None
    last_close: Optional[np.ndarray] = None

    @property
    def empty(self) -> bool:
        return len(self.codes) == 0


class _SnapshotLease:
    """弱引用租约：只要调用方仍持有快照字典，底层乒乓槽位就不会被原地覆写。"""


def _select_live_vol_and_amt(
    columns_or_frame: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """统一挑选实盘原始成交量列与真实成交额列，过滤 calc_indicators 虚拟量比与合成额。"""
    has_vol = 'vol' in columns_or_frame
    has_volume = 'volume' in columns_or_frame
    has_vol_ratio = 'vol_ratio' in columns_or_frame
    has_amount_yuan = 'amount_yuan' in columns_or_frame
    has_amount = 'amount' in columns_or_frame

    vol_col = 'vol' if has_vol else ('volume' if has_volume else None)
    # data_utils.calc_indicators 会将原始量存于 vol、volume 改为量比、amount 改为 vol*close 合成额
    if has_amount_yuan:
        amt_col = 'amount_yuan'
    elif has_amount and not (has_vol_ratio or (has_vol and has_volume)):
        amt_col = 'amount'
    else:
        amt_col = None
    return vol_col, amt_col


def _cache_growth_sig(cache: Dict[str, Any]) -> Tuple[int, int, int]:
    """轻量计算分钟缓存签名（键数 + 各股 bar 总数 + 末根时间戳和），O(N_stocks) 无拷贝。"""
    if not cache:
        return (0, 0, 0)
    total_bars = 0
    tail_ts_sum = 0
    for arr in cache.values():
        if arr is not None:
            try:
                n = len(arr)
                total_bars += n
                if n > 0:
                    tail_ts_sum += int(arr['time'][-1])
            except (TypeError, KeyError, IndexError):
                pass
    return (len(cache), total_bars, tail_ts_sum)


_BIDDING_CACHE_LOCK = threading.Lock()
_BIDDING_CACHE: Dict[Tuple[str, str, str, int, int], Tuple[Dict[str, Tuple[str, str]], str, Dict[str, Dict[str, float]]]] = {}


def _slots_from_minutes(minutes: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """O(1) 将当日分钟整数数组映射为 MINUTES 槽位索引，返回 (slots, valid_mask)。"""
    in_range = (minutes >= 0) & (minutes < 1440)
    slots = np.full(len(minutes), -1, dtype=np.int16)
    if in_range.any():
        slots[in_range] = _MINUTE_TO_SLOT[minutes[in_range]]
    return slots.astype(np.int64, copy=False), slots >= 0

try:
    from ats.fusion.sector import ThemeMap as _ThemeMap
    _SECTOR_BROAD = set(getattr(_ThemeMap, 'BROAD', ()))
except Exception:
    _SECTOR_BROAD = set()

BROAD_CONCEPTS = frozenset(
    _SECTOR_BROAD
    | {
        '深股通',
        '沪股通',
        '国企改革',
        '央企国企改革',
        '地方国企改革',
        '融资融券',
        '转融券标的',
        'MSCI概念',
        '标普道琼斯A股',
        '富时罗素概念',
        '富时罗素概念股',
        '昨日涨停',
        '昨日连板',
        '昨日触板',
        '新股与次新股',
        '百元股',
        '高股息精选',
        '证金持股',
        '汇金持股',
    }
)


def minute_label(index: int) -> str:
    minute = int(MINUTES[int(index)])
    return f'{minute // 60:02d}:{minute % 60:02d}'


def _load_bidding_payload_with_stat(root, day):
    files = sorted((Path(root) / 'snapshots').glob('bidding_[0-9]' + '[0-9]' * 7 + '.json.gz'))
    target = day.replace('-', '')
    for path in reversed(files):
        stamp = path.name[8:16]
        if stamp >= target:
            continue
        st = path.stat()
        raw = path.read_bytes()
        data = json.loads(gzip.decompress(raw) if raw.startswith(b'\x1f\x8b') else zlib.decompress(raw))
        actual = str(data.get('data_date', '')).replace('-', '')
        if actual != stamp:
            continue
        return data, f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}', (str(path), int(st.st_size), int(st.st_mtime_ns))
    return None, '', None


def _load_bidding_payload(root, day):
    data, roster, _meta = _load_bidding_payload_with_stat(root, day)
    return data, roster


def _load_auto_roster_cache(root, day: str):
    cache_path = Path(root) / 'snapshots' / 'auto_roster_cache.json.gz'
    if not cache_path.is_file():
        return None
    try:
        raw = gzip.decompress(cache_path.read_bytes())
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict) or data.get('day') != day:
            return None
        rows_raw = data.get('rows') or {}
        if not rows_raw:
            return None
        rows: Dict[str, Tuple[str, str]] = {}
        for code, pair in rows_raw.items():
            c = str(code).zfill(6)
            if EQUITY.fullmatch(c) and isinstance(pair, (list, tuple)) and len(pair) >= 2:
                rows[c] = (str(pair[0] or c), str(pair[1] or ''))
        if not rows:
            return None
        return rows, str(data.get('roster') or f'auto_rebuilt:{day}'), {}
    except Exception:
        return None


def _save_auto_roster_cache(root, day: str, roster_label: str, rows: Dict[str, Tuple[str, str]]) -> None:
    snap_dir = Path(root) / 'snapshots'
    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
        target = snap_dir / 'auto_roster_cache.json.gz'
        payload = json.dumps(
            {'day': day, 'roster': roster_label, 'rows': {k: [v[0], v[1]] for k, v in rows.items()}},
            ensure_ascii=False,
            separators=(',', ':'),
        ).encode('utf-8')
        compressed = gzip.compress(payload)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=snap_dir, prefix='.roster-', suffix='.tmp', delete=False) as handle:
                tmp_path = handle.name
                handle.write(compressed)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
    except Exception:
        pass


def _rebuild_roster_and_anchors(
    root, day: str, *, allow_network: bool = True
) -> Optional[Tuple[Dict[str, Tuple[str, str]], str, Dict[str, Dict[str, float]]]]:
    """当历史 bidding_*.json.gz 缺失（如程序迁移新环境）时，自适应多源自动重建板块名册并缓存。"""
    cached = _load_auto_roster_cache(root, day)
    if cached is not None:
        return cached

    name_map: Dict[str, str] = {}
    try:
        from ats.fusion.names import load_names
        name_map = dict(load_names() or {})
    except Exception:
        pass

    code_names: Dict[str, str] = {}
    code_tags: Dict[str, List[str]] = {}
    sources: List[str] = []

    # 1. 盘前宽表 tdx_last_df.h5（按 Resample_LABELS_Days 优先日线表，静态元数据允许跨周期回退）
    try:
        from ats.fusion.sector import _find_last_df_path, read_last_df_table
        h5_path = _find_last_df_path()
        if h5_path and os.path.isfile(h5_path):
            df_h5 = read_last_df_table(h5_path, columns=['name', 'category'], resample='d', strict_resample=False)
            if df_h5 is not None and not df_h5.empty:
                has_name = 'name' in df_h5.columns
                has_cat = 'category' in df_h5.columns
                if has_cat or has_name:
                    for raw_code, row in df_h5.iterrows():
                        code = str(raw_code).strip().split('.')[0].zfill(6)
                        if not EQUITY.fullmatch(code):
                            continue
                        if has_name:
                            nm = str(row.get('name') or '').strip()
                            if nm and nm not in ('nan', 'None'):
                                code_names.setdefault(code, nm)
                        if has_cat:
                            raw_cat = str(row.get('category') or '')
                            tags = [
                                t.strip() for t in re.split('[;；]', raw_cat)
                                if t.strip() and t.strip().lower() not in ('nan', 'none') and t.strip() != '0'
                            ]
                            if tags:
                                code_tags.setdefault(code, []).extend(tags)
                    if code_tags or code_names:
                        sources.append('tdx_last_df')
    except Exception:
        pass

    # 2. 通达信板块名册（已有 tdx_concept_*.json -> 本地 TDX 目录自适应 -> 可选在线拉取）
    try:
        from ats.fusion.tdx_sector_roster import ensure_prior_roster
        tdx_roster = ensure_prior_roster(root, day, allow_network=allow_network)
        if tdx_roster and isinstance(tdx_roster.get('groups'), dict) and tdx_roster['groups']:
            for sec_name, codes in tdx_roster['groups'].items():
                if not sec_name or sec_name in BROAD_CONCEPTS:
                    continue
                for raw_code in codes:
                    code = str(raw_code).zfill(6)
                    if EQUITY.fullmatch(code):
                        code_tags.setdefault(code, []).append(sec_name)
            sources.append('tdx_local' if '本地通达信' in str(tdx_roster.get('name_source', '')) else 'tdx_roster')
    except Exception:
        pass

    # 3. 行业映射兜底（tdx_last_df.h5 或本地通达信 tdxhy.cfg）
    ind_map = read_industry_map()
    if ind_map:
        for code in ind_map:
            c = str(code).zfill(6)
            if EQUITY.fullmatch(c):
                code_tags.setdefault(c, [])
        if 'tdx_industry' not in sources and not code_tags:
            sources.append('tdx_industry')
        elif not any(s.startswith('tdx_') for s in sources):
            sources.append('tdx_industry')

    if not code_tags:
        return None

    has_sector = any(bool(v) for v in code_tags.values()) or bool(ind_map)
    if not has_sector:
        return None

    rows: Dict[str, Tuple[str, str]] = {}
    for code, tags in code_tags.items():
        nm = code_names.get(code) or name_map.get(code) or code
        uniq_tags = list(dict.fromkeys(t for t in tags if t and t not in BROAD_CONCEPTS))
        if not uniq_tags and tags:
            uniq_tags = list(dict.fromkeys(tags))
        rows[code] = (nm, ';'.join(uniq_tags))

    if not rows:
        return None

    roster_label = f"rebuilt:{'+'.join(sources) or 'auto'}({day})"
    _save_auto_roster_cache(root, day, roster_label, rows)
    return rows, roster_label, {}


def read_roster_and_anchors(
    root, day, *, allow_rebuild: bool = True
) -> Tuple[Dict[str, Tuple[str, str]], str, Dict[str, Dict[str, float]]]:
    """读取目标交易日前的板块名册；旧快照的昨收属于快照日期，不能当作目标日锚点。"""
    files = sorted((Path(root) / 'snapshots').glob('bidding_[0-9]' + '[0-9]' * 7 + '.json.gz'))
    target = day.replace('-', '')
    root_key = str(Path(root))
    for path in reversed(files):
        stamp = path.name[8:16]
        if stamp >= target:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        ckey = (root_key, day, str(path), int(st.st_size), int(st.st_mtime_ns))
        with _BIDDING_CACHE_LOCK:
            cached = _BIDDING_CACHE.get(ckey)
        if cached is not None:
            return cached
        try:
            raw = path.read_bytes()
            data = json.loads(gzip.decompress(raw) if raw.startswith(b'\x1f\x8b') else zlib.decompress(raw))
        except Exception:
            continue
        actual = str(data.get('data_date', '')).replace('-', '')
        if actual != stamp:
            continue
        roster = f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}'
        meta = data.get('meta_cols') or {}
        codes = meta.get('code') or ()
        names = meta.get('n') or ()
        cats = meta.get('c') or ()
        rows: Dict[str, Tuple[str, str]] = {}
        anchors: Dict[str, Dict[str, float]] = {}
        for idx, raw_code in enumerate(codes):
            code = str(raw_code).zfill(6)
            if not EQUITY.fullmatch(code):
                continue
            nm = names[idx] if idx < len(names) else code
            ct = cats[idx] if idx < len(cats) else ''
            rows[code] = (str(nm or code), str(ct or ''))
        if rows:
            res = (rows, roster, anchors)
            with _BIDDING_CACHE_LOCK:
                if len(_BIDDING_CACHE) >= 8:
                    _BIDDING_CACHE.pop(next(iter(_BIDDING_CACHE)))
                _BIDDING_CACHE[ckey] = res
            return res
    if allow_rebuild:
        rebuilt = _rebuild_roster_and_anchors(root, day)
        if rebuilt is not None:
            return rebuilt
    raise ValueError(f'{day} 缺少此前交易日的板块名册')


def read_members(root, day):
    # 只使用已经结束的交易日发布的成员名册。
    rows, roster, _anchors = read_roster_and_anchors(root, day)
    return rows, roster


def read_prev_anchors(root, day) -> Dict[str, Dict[str, float]]:
    """兼容旧接口；历史名册不能证明目标交易日的前日行情。"""
    try:
        _rows, _roster, anchors = read_roster_and_anchors(root, day)
        return dict(anchors)
    except Exception:
        return {}


def read_industry_map() -> Dict[str, str]:
    """按交易日创建模型时重新读取宽表行业，避免沿用进程级旧单例。"""
    try:
        from ats.fusion.sector import SectorMap

        smap = SectorMap()
        if smap is not None and getattr(smap, 'ok', False):
            return dict(getattr(smap, 'code2sector', {}) or {})
    except Exception:
        pass
    return {}


class TideDay:
    def __init__(
        self,
        day,
        members,
        roster,
        industry_map: Optional[Dict[str, str]] = None,
        prev_anchors: Optional[Dict[str, Dict[str, float]]] = None,
        tdx_roster: Optional[Dict[str, Any]] = None,
    ):
        self.day, self.roster = day, roster
        self._cache_signature = None
        self.start = day_bounds(day)[0]
        self.codes = tuple(sorted(members))
        self.index = pd.Index(self.codes)
        self.names = tuple(members[c][0] for c in self.codes)

        concept_groups: Dict[str, List[int]] = {}
        raw_concept_groups: Dict[str, List[int]] = {}
        industry_groups: Dict[str, List[int]] = {}
        ind_lookup = industry_map or {}

        for i, code in enumerate(self.codes):
            for tag in set(re.split('[;；]', members[code][1])):
                tag = tag.strip()
                if not tag or tag.lower() in ('nan', 'none') or tag == '0':
                    continue
                raw_concept_groups.setdefault(tag, []).append(i)
                if tag not in BROAD_CONCEPTS:
                    concept_groups.setdefault(tag, []).append(i)
            ind = str(ind_lookup.get(code) or '').strip()
            if ind and ind not in ('未分类', '0', '--', 'nan', 'None'):
                ind_name = ind if ind.startswith('[行业]') else f'[行业]{ind}'
                industry_groups.setdefault(ind_name, []).append(i)

        if not concept_groups and raw_concept_groups:
            concept_groups = raw_concept_groups

        tdx_names = set()
        if tdx_roster:
            code_to_index = {code: i for i, code in enumerate(self.codes)}
            for name, codes in tdx_roster.get('groups', {}).items():
                if name in BROAD_CONCEPTS:
                    continue
                indices = sorted({code_to_index[code] for code in codes if code in code_to_index})
                if indices:
                    concept_groups[name] = indices
                    tdx_names.add(name)

        sector_entries: List[Tuple[str, str, List[int]]] = []
        for name in sorted(industry_groups):
            sector_entries.append((name, 'industry', industry_groups[name]))
        for name in sorted(concept_groups):
            sector_entries.append((name, 'concept', concept_groups[name]))

        if not sector_entries:
            raise ValueError(f'{day} 名册没有可用板块')

        self.sectors = tuple(name for name, _kind, _ix in sector_entries)
        self.sector_kinds = tuple(kind for _name, kind, _ix in sector_entries)
        self.sector_sources = tuple(
            '当前宽表行业（历史版本未确认）' if kind == 'industry' else
            (f"通达信概念 · {tdx_roster['captured_at']}采集（服务端生效日期未确认） · "
             f"{tdx_roster.get('name_source', '名称来源未确认')}" if name in tdx_names else f'竞价快照概念 · {roster}')
            for name, kind, _ix in sector_entries
        )
        self.tdx_captured_at = str(tdx_roster.get('captured_at', '')) if tdx_roster else ''
        self.tdx_capped = tuple(tdx_roster.get('capped', ())) if tdx_roster else ()
        self.groups = tuple(np.array(ix, dtype=np.int32) for _name, _kind, ix in sector_entries)
        self.sizes = np.array([len(ix) for ix in self.groups])
        self.stock_ids = np.concatenate(self.groups)
        self.sector_ids = np.repeat(np.arange(len(self.groups)), self.sizes)
        self._stk_sec_cnt = np.maximum(np.bincount(self.stock_ids, minlength=len(self.codes)), 1).astype(np.float64)
        self._non_empty_sec = np.flatnonzero(self.sizes > 0)
        self._sec_offsets = np.r_[0, np.cumsum(self.sizes[:-1])][self._non_empty_sec] if len(self._non_empty_sec) else np.array([], dtype=np.int64)

        shape = (len(MINUTES), len(self.codes))
        n_stk = len(self.codes)
        n_sec = len(self.groups)
        self._M32 = np.zeros((n_sec, n_stk), dtype=np.float32)
        self._M32[self.sector_ids, self.stock_ids] = 1.0
        self._M32.setflags(write=False)
        self._M32_T = self._M32.T
        self._agg_buf = np.empty((n_stk, 14), dtype=np.float32)
        self._agg_buf2 = np.empty((n_stk, 2), dtype=np.float32)
        self._sec_agg_buf = np.empty((n_sec, 2), dtype=np.float32)
        self.raw = np.full(shape, np.nan, dtype=np.float32)
        self.raw_low = np.full(shape, np.nan, dtype=np.float32)
        self.raw_vol = np.full(shape, np.nan, dtype=np.float32)
        self.raw_amt = np.full(shape, np.nan, dtype=np.float32)
        self.stamps = np.full(shape, -1, dtype=np.int32)
        self.completed_cache_stamps = np.full(shape, -1, dtype=np.int32)
        self.prev_close = np.full(n_stk, np.nan, dtype=np.float32)
        self.prev_high = np.full(n_stk, np.nan, dtype=np.float32)
        self.prev_low = np.full(n_stk, np.nan, dtype=np.float32)
        self.vwap_3d = np.full(n_stk, np.nan, dtype=np.float32)
        self.vwap_5d = np.full(n_stk, np.nan, dtype=np.float32)
        self.first_price = np.full(n_stk, np.nan, dtype=np.float32)
        self.day_open = np.full(n_stk, np.nan, dtype=np.float32)
        self._first_bar_low = np.full(n_stk, np.nan, dtype=np.float32)
        self.prev_tail_vr = np.full(n_stk, np.nan, dtype=np.float32)
        self.prev_avg_bar_vol = np.full(n_stk, np.nan, dtype=np.float32)
        self.prev_tail_shrink_ratio = np.full(len(self.groups), np.nan, dtype=np.float32)
        self._live_cum_vol = np.full(n_stk, np.nan, dtype=np.float64)
        self._live_cum_amt = np.full(n_stk, np.nan, dtype=np.float64)
        self._live_vol_slot = np.full(n_stk, -1, dtype=np.int16)
        self._live_amt_slot = np.full(n_stk, -1, dtype=np.int16)
        self._live_last_sec = np.full(n_stk, -1, dtype=np.int64)

        # 真 O(1) 增量滚动状态（避免每帧分配 13 张 float64 全天矩阵）
        self._cum_v = np.zeros(shape, dtype=np.float32)
        self._cum_v_bars = np.zeros(shape, dtype=np.uint16)
        self._run_low_ohlc = np.full(shape, np.inf, dtype=np.float32)
        self._acc_v = np.zeros(n_stk, dtype=np.float64)
        self._acc_v_bars = np.zeros(n_stk, dtype=np.float64)
        self._acc_a = np.zeros(n_stk, dtype=np.float64)
        self._acc_p = np.zeros(n_stk, dtype=np.float64)
        self._acc_c = np.zeros(n_stk, dtype=np.float64)
        self._acc_run_low = np.full(n_stk, np.inf, dtype=np.float64)
        self._acc_run_high = np.full(n_stk, -np.inf, dtype=np.float64)
        self._acc_run_low_ohlc = np.full(n_stk, np.inf, dtype=np.float64)
        self._acc_obv = np.zeros(n_stk, dtype=np.float64)
        self._acc_obv_ema = np.zeros(n_stk, dtype=np.float64)
        self._acc_prev_px = np.full(n_stk, np.nan, dtype=np.float64)
        self._prev_acc_slot = -1
        self._prev_acc_state: Optional[Tuple[np.ndarray, ...]] = None
        self._cum_valid_through = -1
        self._prev_tail_shrink_ready = False
        self._mv_only_anchor: Optional[np.ndarray] = None
        self._imported_arr_sig: Dict[int, Tuple[int, int, float]] = {}
        self._anchors_loaded = np.zeros(n_stk, dtype=bool)
        self._last_calc_min_slot: int = 0
        self._version_dirty_history: deque = deque(maxlen=64)
        if prev_anchors:
            for i, code in enumerate(self.codes):
                anc = prev_anchors.get(code)
                if anc:
                    pc = float(anc.get('prev_close') or 0.0)
                    ph = float(anc.get('prev_high') or 0.0)
                    pl = float(anc.get('prev_low') or 0.0)
                    if pc > 0.0:
                        self.prev_close[i] = pc
                    if ph > 0.0:
                        self.prev_high[i] = ph
                    if pl > 0.0:
                        self.prev_low[i] = pl

        self.latest = -1
        self._calculated_through = -1
        self.last_quote = self.last_live_quote = -1
        self.auction_quote = (-1, 0)
        self._auction_px = np.full(n_stk, np.nan, dtype=np.float32)
        self._auction_obs = np.full(n_stk, -1, dtype=np.int64)
        self._auction_seeded = False
        self.live_count = 0
        self.dirty = set()
        self.version = 0
        self.day_peak = 0.8
        self.cum_peak = 0.8
        self.flow_peak = 1.0
        self.vwap_peak = 1.5
        self.tide_peak = 2.0
        self.lift_peak = 1.5
        self.heat_smooth_peak = 0.8
        self._cached_snap_version = -1
        self._cached_heavy_mats: Optional[Dict[str, np.ndarray]] = None

        self.strength = np.full(shape, np.nan, dtype=np.float32)
        self.cum_strength = np.full(shape, np.nan, dtype=np.float32)
        self.day_pct_stock = np.full(shape, np.nan, dtype=np.float32)
        self.vwap_today = np.full(shape, np.nan, dtype=np.float32)
        self.vwap_bias_stock = np.full(shape, np.nan, dtype=np.float32)
        self.open_low_stock = np.zeros(shape, dtype=np.uint8)
        self.stock_vol_ratio = np.full(shape, np.nan, dtype=np.float32)
        self.stock_anomaly = np.full(shape, np.nan, dtype=np.float32)
        self.stock_anomaly_flags = np.zeros(shape, dtype=np.uint8)
        self.stock_obv_strong = np.zeros(shape, dtype=np.uint8)
        self.stock_close_pos = np.full(shape, np.nan, dtype=np.float32)
        self.prices = self.raw.copy()
        self.volumes = np.full(shape, np.nan, dtype=np.float32)
        self.amounts = np.full(shape, np.nan, dtype=np.float32)

        small = (len(MINUTES), len(self.groups))
        self.heat = np.full(small, np.nan, dtype=np.float32)
        self.heat_smooth = np.full(small, np.nan, dtype=np.float32)
        self.cum_heat = np.full(small, np.nan, dtype=np.float32)
        self.day_pct = np.full(small, np.nan, dtype=np.float32)
        self.tide_level = np.full(small, np.nan, dtype=np.float32)
        self.vwap_bias = np.full(small, np.nan, dtype=np.float32)
        self.above_vwap_ratio = np.full(small, np.nan, dtype=np.float32)
        self.above_multi_vwap = np.full(small, np.nan, dtype=np.float32)
        self.open_low_ratio = np.full(small, np.nan, dtype=np.float32)
        self.sector_anomaly = np.full(small, np.nan, dtype=np.float32)
        self.lift = np.full(small, np.nan, dtype=np.float32)
        self.vol_ratio = np.full(small, np.nan, dtype=np.float32)
        self._sec_turn = np.full(small, np.nan, dtype=np.float32)
        self.breadth = np.full(small, np.nan, dtype=np.float32)
        self.accel = np.full(small, np.nan, dtype=np.float32)
        self.flow = np.full(small, np.nan, dtype=np.float32)
        self.sustain = np.zeros(small, dtype=np.int16)
        self.count = np.zeros(small, dtype=np.int32)
        self.market_valid = np.zeros(len(MINUTES), dtype=np.int32)
        self.market_up_ratio = np.full(len(MINUTES), np.nan, dtype=np.float32)
        self.market_avg_pct = np.full(len(MINUTES), np.nan, dtype=np.float32)
        self.market_cum_vol = np.full(len(MINUTES), np.nan, dtype=np.float64)
        self.market_water_vr = np.full(len(MINUTES), np.nan, dtype=np.float32)
        self.market_water_norm_vr = np.full(len(MINUTES), np.nan, dtype=np.float32)
        self.market_water_accel = np.full(len(MINUTES), np.nan, dtype=np.float32)
        self.market_wave_phase = np.zeros(len(MINUTES), dtype=np.uint8)
        self._prev_mkt_full_vol_cache: float = float('nan')
        self._prev_mkt_full_vol_ver: int = -1
        self._run_min_day_pct = np.full(small, np.nan, dtype=np.float32)
        self._sec_turn_sum = np.zeros(small, dtype=np.float64)
        self._sec_turn_cnt = np.zeros(small, dtype=np.int16)
        self._sec_turn_med_cache: Optional[np.ndarray] = None
        self._sec_turn_med_slot = -1
        self._peak_calc_slot = -1
        self._pp_bufs: List[Tuple[Optional[Dict[str, np.ndarray]], Optional[weakref.ref]]] = [(None, None), (None, None)]
        self._pp_idx = 0
        self._pp_dirty: List[set] = [set(), set()]
        self._last_calc_slots: Tuple[int, ...] = ()
        self.structure = TideStructure(shape, small, self.codes)

    def _invalidate_cum_from(self, min_slot: int) -> None:
        if min_slot <= self._cum_valid_through:
            if min_slot == self._cum_valid_through and self._prev_acc_slot == min_slot - 1 and self._prev_acc_state is not None:
                self._cum_valid_through = min_slot - 1
            else:
                self._cum_valid_through = -1
                self._prev_acc_slot = -1
                self._prev_acc_state = None
        if min_slot <= self._sec_turn_med_slot:
            self._sec_turn_med_cache = None
            self._sec_turn_med_slot = -1

    def insert(self, stock, seconds, prices, observed=None, volumes=None, amounts=None, lows=None, opens=None, *, allow_auction_slot0: bool = False):
        # seconds 是可见时刻。严格拒收未来观察(seconds < observed)、超期报价(>HOLD_AGE)与跨午休拼窗。
        observed = seconds if observed is None else observed
        stock = np.asarray(stock, dtype=np.int64)
        seconds = np.asarray(seconds, dtype=np.int64)
        prices = np.asarray(prices, dtype=np.float64)
        observed = np.asarray(observed, dtype=np.int64)

        minutes = seconds // 60
        slots, slot_ok = _slots_from_minutes(minutes)
        if allow_auction_slot0:
            auc_mask = (seconds >= AUCTION_FINAL_START) & (seconds < CONTINUOUS_OPEN)
            if auc_mask.any():
                slots = slots.copy()
                slot_ok = slot_ok.copy()
                slots[auc_mask] = 0
                slot_ok[auc_mask] = True
        valid = (
            (stock >= 0)
            & slot_ok
            & np.isfinite(prices)
            & (prices > 0)
            & (seconds >= observed)
            & (seconds - observed <= HOLD_AGE)
            & ((minutes < 720) == (observed // 60 < 720))
        )
        slots, stock = slots[valid], stock[valid]
        obs, px = observed[valid], prices[valid]
        vol_arr = np.asarray(volumes, dtype=np.float64)[valid] if volumes is not None else None
        amt_arr = np.asarray(amounts, dtype=np.float64)[valid] if amounts is not None else None
        low_arr = np.asarray(lows, dtype=np.float64)[valid] if lows is not None else None
        open_arr = np.asarray(opens, dtype=np.float64)[valid] if opens is not None else None

        changed = obs > self.stamps[slots, stock]
        slots, stock, obs, px = slots[changed], stock[changed], obs[changed], px[changed]
        if not len(slots):
            return 0
        self.raw[slots, stock], self.stamps[slots, stock] = px, obs

        # 矢量化记录个股当日首笔有效价格作为缺昨收时的日内开盘基准兜底
        need_first = ~np.isfinite(self.first_price[stock])
        if need_first.any():
            fs_stk = stock[need_first]
            fs_px = px[need_first]
            uniq_s, first_pos = np.unique(fs_stk, return_index=True)
            self.first_price[uniq_s] = fs_px[first_pos].astype(np.float32)

        if low_arr is not None:
            l_chg = low_arr[changed]
            l_ok = np.isfinite(l_chg) & (l_chg > 0.0)
            if l_ok.any():
                self.raw_low[slots[l_ok], stock[l_ok]] = l_chg[l_ok]

        if open_arr is not None:
            o_chg = open_arr[changed]
            o_ok = np.isfinite(o_chg) & (o_chg > 0.0) & (~np.isfinite(self.day_open[stock]))
            if o_ok.any():
                os_stk = stock[o_ok]
                os_val = o_chg[o_ok]
                uniq_o, first_o = np.unique(os_stk, return_index=True)
                self.day_open[uniq_o] = os_val[first_o].astype(np.float32)

        v_written = None
        if vol_arr is not None:
            v_chg = vol_arr[changed]
            v_ok = np.isfinite(v_chg) & (v_chg >= 0.0)
            if v_ok.any():
                self.raw_vol[slots[v_ok], stock[v_ok]] = v_chg[v_ok]
            v_written = np.where(v_ok, v_chg, np.nan)
        if amt_arr is not None:
            a_chg = amt_arr[changed]
            a_ok = np.isfinite(a_chg) & (a_chg >= 0.0)
            # 单价物理量纲守门员：防止手/股/金额单位错位（如688科创板实盘amount错位）直接污染VWAP
            if v_written is not None:
                both_pos = a_ok & np.isfinite(v_written) & (v_written > 0.0)
                if both_pos.any():
                    unit_px = np.divide(a_chg, np.maximum(v_written, 1e-9))
                    bad_unit = both_pos & ((unit_px < px * 0.70) | (unit_px > px * 1.30))
                    a_ok &= ~bad_unit
            if a_ok.any():
                self.raw_amt[slots[a_ok], stock[a_ok]] = a_chg[a_ok]

        min_slot = int(slots.min())
        self._invalidate_cum_from(min_slot)
        self.latest = max(self.latest, int(slots.max()))
        self.last_quote = max(self.last_quote, int(obs.max()))
        self.dirty.update(np.unique(slots).tolist())
        return len(slots)

    def import_cache(self, cache, *, gap_fill_only: bool = False):
        if not cache:
            return 0
        min_mod_slot = len(MINUTES)
        dirty_mask = np.zeros(len(MINUTES), dtype=bool)
        max_slot = self.latest
        max_obs = self.last_quote
        total_added = 0
        anchors_updated = False

        for i, code in enumerate(self.codes):
            arr = cache.get(code)
            if arr is None or len(arr) == 0:
                continue
            times = arr['time']
            n_arr = len(times)
            _c_ref = float(arr['close'][-2]) if n_arr >= 2 else float(arr['close'][-1])
            arr_sig = (
                n_arr,
                int(times[-1]),
                _c_ref if np.isfinite(_c_ref) else -1.0,
            )
            if gap_fill_only and self._imported_arr_sig.get(i) == arr_sig:
                continue
            a, b = np.searchsorted(times, (self.start, self.start + 86400))
            if a > 0 and (not gap_fill_only or not self._anchors_loaded[i]):
                # 只要分钟缓存有严格早于当日 00:00 的记录，即以昨日最后一根有效收盘覆盖旧名册基准，避免跨多日失真
                if not gap_fill_only or not np.isfinite(self.prev_close[i]):
                    pc = float(arr['close'][a - 1])
                    if np.isfinite(pc) and pc > 0.0:
                        self.prev_close[i] = pc
                tail_a = max(0, a - 1200)
                day_ids = (times[tail_a:a].astype(np.int64) + 28800) // 86400
                n_tail = len(day_ids)
                if n_tail:
                    sub_names = arr.dtype.names or ()
                    # times 有序，直接用差分切点定位近 1 / 3 / 5 日起始位置，避免 np.r_ / np.unique / np.isin
                    chg = np.flatnonzero(day_ids[1:] != day_ids[:-1]) + 1
                    n_chg = len(chg)
                    s1 = int(chg[-1]) if n_chg else 0
                    d_last = int(day_ids[s1])
                    if 'high' in sub_names and (not gap_fill_only or not np.isfinite(self.prev_high[i])):
                        h_sub = arr['high'][tail_a + s1:a]
                        hv = float(h_sub.max())
                        if not np.isfinite(hv):
                            h_fin = h_sub[np.isfinite(h_sub)]
                            hv = float(h_fin.max()) if len(h_fin) else float('nan')
                        if np.isfinite(hv) and hv > 0.0:
                            self.prev_high[i] = hv
                    if 'low' in sub_names and (not gap_fill_only or not np.isfinite(self.prev_low[i])):
                        l_sub = arr['low'][tail_a + s1:a]
                        lv = float(l_sub.min())
                        if not np.isfinite(lv):
                            l_fin = l_sub[np.isfinite(l_sub)]
                            lv = float(l_fin.min()) if len(l_fin) else float('nan')
                        if np.isfinite(lv) and lv > 0.0:
                            self.prev_low[i] = lv
                    if 'volume' in sub_names and (
                        not gap_fill_only
                        or not np.isfinite(self.prev_avg_bar_vol[i])
                        or not np.isfinite(self.prev_tail_vr[i])
                    ):
                        p_day_start = d_last * 86400 - 28800
                        p_secs = times[tail_a + s1:a].astype(np.int64) - p_day_start
                        v_p1 = arr['volume'][tail_a + s1:a].astype(np.float64)
                        pos_v = v_p1[np.isfinite(v_p1) & (v_p1 > 0.0)]
                        n_pv = len(pos_v)
                        if n_pv:
                            mid = n_pv // 2
                            if n_pv & 1:
                                pv_m = float(np.partition(pos_v, mid)[mid])
                            else:
                                part = np.partition(pos_v, (mid - 1, mid))
                                pv_m = 0.5 * (float(part[mid - 1]) + float(part[mid]))
                            pa_m = float(pos_v.sum()) / n_pv
                            if np.isfinite(pa_m) and pa_m > 0.0 and (not gap_fill_only or not np.isfinite(self.prev_avg_bar_vol[i])):
                                self.prev_avg_bar_vol[i] = pa_m
                            if np.isfinite(pv_m) and pv_m > 0.0 and (not gap_fill_only or not np.isfinite(self.prev_tail_vr[i])):
                                tail_v = v_p1[p_secs >= 14 * 3600 + 30 * 60]
                                tail_fin = tail_v[np.isfinite(tail_v)] if len(tail_v) else tail_v
                                if len(tail_fin):
                                    tv_m = float(tail_fin.sum()) / len(tail_fin)
                                    if np.isfinite(tv_m):
                                        self.prev_tail_vr[i] = min(5.0, max(0.0, tv_m / pv_m))
                                        anchors_updated = True
                    c_tail = arr['close'][tail_a:a].astype(np.float64)
                    if 'volume' in sub_names:
                        v_raw = arr['volume'][tail_a:a].astype(np.float64)
                        v_tail = np.where(np.isfinite(v_raw) & (v_raw > 0.0), v_raw, 0.0)
                    else:
                        v_tail = None
                    n_days = n_chg + 1
                    for k_days, target_arr in ((3, self.vwap_3d), (5, self.vwap_5d)):
                        if gap_fill_only and np.isfinite(target_arr[i]):
                            continue
                        day_idx = max(0, n_days - k_days)
                        sk = 0 if day_idx == 0 else int(chg[day_idx - 1])
                        if v_tail is not None:
                            v_sub = v_tail[sk:]
                            sv = float(v_sub.sum())
                            if sv > 0.0:
                                target_arr[i] = float((c_tail[sk:] * v_sub).sum() / sv)
                                anchors_updated = True
                                continue
                        c_sub = c_tail[sk:]
                        c_fin = c_sub[np.isfinite(c_sub)]
                        if len(c_fin):
                            target_arr[i] = float(c_fin.sum()) / len(c_fin)
                            anchors_updated = True
                self._anchors_loaded[i] = True
            self._imported_arr_sig[i] = arr_sig
            if b - a < 2:
                continue
            secs = times[a:b].astype(np.int64) - self.start
            names = arr.dtype.names or ()
            if secs[0] <= 9 * 3600 + 40 * 60:
                if not np.isfinite(self.day_open[i]):
                    o0 = float(arr['open'][a]) if 'open' in names else float(arr['close'][a])
                    if np.isfinite(o0) and o0 > 0.0:
                        self.day_open[i] = o0
                if secs[0] <= 9 * 3600 + 31 * 60 and not np.isfinite(self._first_bar_low[i]):
                    l0 = float(arr['low'][a]) if 'low' in names else float(arr['close'][a])
                    if np.isfinite(l0) and l0 > 0.0:
                        self._first_bar_low[i] = l0
            # 午间跨段时，上午最后一根已完成的 bar 在午休起点确认，
            # 不能等到下午下一根才确认，否则会丢失上午尾段。
            available = secs[1:] + MINUTE_PUBLICATION_LAG
            observed = secs[:-1] + 59
            lunch_tail = (secs[:-1] <= 690 * 60) & (secs[1:] >= 780 * 60)
            available = np.where(lunch_tail, np.maximum(observed, 690 * 60), available)
            # 收盘封口：当已存在 >=15:00:00 的确认帧且前一根 bar 处于尾盘时，将其可见时刻封口至 15:00 (slot 241)
            close_tail = (
                (secs[:-1] <= 900 * 60)
                & (secs[1:] >= 900 * 60)
                & (available > 900 * 60)
                & (observed <= 900 * 60 + 59)
            )
            available = np.where(close_tail, np.maximum(observed, 900 * 60), available)
            minutes = available // 60
            px_all = arr['close'][a:b - 1].astype(np.float64)
            slots_all, slot_ok = _slots_from_minutes(minutes)
            valid = (
                slot_ok
                & np.isfinite(px_all)
                & (px_all > 0.0)
                & (available >= observed)
                & (available - observed <= HOLD_AGE)
                & ((minutes < 720) == (observed // 60 < 720))
            )
            if not valid.any():
                continue

            v_slots = slots_all[valid]
            v_obs = observed[valid]
            v_px = px_all[valid]
            has_low = 'low' in names
            v_lows = arr['low'][a:b - 1].astype(np.float64)[valid] if has_low else None
            v_vols = arr['volume'][a:b - 1].astype(np.float64)[valid] if 'volume' in names else None
            v_amts = None
            amt_field = 'amount_yuan' if 'amount_yuan' in names else ('amount' if 'amount' in names else None)
            if amt_field:
                raw_amts = arr[amt_field][a:b - 1].astype(np.float64)[valid]
                valid_amt = np.isfinite(raw_amts) & (raw_amts >= 0.0)
                if amt_field == 'amount' and v_vols is not None and has_low and 'high' in names:
                    lows_chk = v_lows
                    highs = arr['high'][a:b - 1].astype(np.float64)[valid]
                    unit_px = np.divide(raw_amts, np.maximum(v_vols, 1e-9))
                    valid_amt &= ((v_vols == 0.0) & (raw_amts == 0.0)) | (
                        (v_vols > 0.0) & (unit_px >= lows_chk * 0.95) & (unit_px <= highs * 1.05)
                    )
                v_amts = np.where(valid_amt, raw_amts, np.nan)

            cur_stamps = self.stamps[v_slots, i]
            if gap_fill_only:
                # 盘中增量补洞：填补空洞槽，并允许未封口实时槽升级至完整 :59 bar（同时绝不覆盖已有实时 raw_amt/raw_vol）
                chg_mask = (cur_stamps < 0) | (
                    (cur_stamps >= 0) & (v_obs > cur_stamps) & (self.completed_cache_stamps[v_slots, i] < 0)
                )
                comp_mask = (cur_stamps >= 0) & (cur_stamps >= v_obs) & (self.completed_cache_stamps[v_slots, i] < 0)
                if comp_mask.any():
                    c_slots = v_slots[comp_mask]
                    self.completed_cache_stamps[c_slots, i] = v_obs[comp_mask]
                    if has_low:
                        c_lows = v_lows[comp_mask]
                        need_l = np.isfinite(c_lows) & (c_lows > 0.0) & (~np.isfinite(self.raw_low[c_slots, i]))
                        if need_l.any():
                            upd_slots = c_slots[need_l]
                            self.raw_low[upd_slots, i] = c_lows[need_l]
                            dirty_mask[upd_slots] = True
                            s_min_l = int(upd_slots.min())
                            if s_min_l < min_mod_slot:
                                min_mod_slot = s_min_l
                            total_added += len(upd_slots)
            else:
                chg_mask = v_obs > cur_stamps

            if not chg_mask.any():
                continue

            c_slots = v_slots[chg_mask]
            c_obs = v_obs[chg_mask]
            c_px = v_px[chg_mask]
            # 同一槽位若存在多条 bar，保持最后一个较大观测胜出
            if len(c_slots) > 1 and not np.all(c_slots[1:] > c_slots[:-1]):
                uniq_sl, rev_idx = np.unique(c_slots[::-1], return_index=True)
                keep = len(c_slots) - 1 - rev_idx
                keep.sort()
                c_slots = c_slots[keep]
                c_obs = c_obs[keep]
                c_px = c_px[keep]
                c_lows = v_lows[chg_mask][keep] if v_lows is not None else None
                c_vols = v_vols[chg_mask][keep] if v_vols is not None else None
                c_amts = v_amts[chg_mask][keep] if v_amts is not None else None
            else:
                c_lows = v_lows[chg_mask] if v_lows is not None else None
                c_vols = v_vols[chg_mask] if v_vols is not None else None
                c_amts = v_amts[chg_mask] if v_amts is not None else None

            had_live = self.stamps[c_slots, i] >= 0
            self.raw[c_slots, i] = c_px
            self.stamps[c_slots, i] = c_obs
            if not np.isfinite(self.first_price[i]):
                self.first_price[i] = float(c_px[0])
            if c_lows is not None:
                l_ok = np.isfinite(c_lows) & (c_lows > 0.0)
                if l_ok.any():
                    self.raw_low[c_slots[l_ok], i] = c_lows[l_ok]
                self.completed_cache_stamps[c_slots, i] = c_obs
            c_v_written = None
            if c_vols is not None:
                v_ok = np.isfinite(c_vols) & (c_vols >= 0.0)
                if gap_fill_only:
                    v_ok &= (~had_live) | (~np.isfinite(self.raw_vol[c_slots, i]))
                if v_ok.any():
                    self.raw_vol[c_slots[v_ok], i] = c_vols[v_ok]
                c_v_written = np.where(v_ok, c_vols, np.nan)
            if c_amts is not None:
                a_ok = np.isfinite(c_amts) & (c_amts >= 0.0)
                if gap_fill_only:
                    a_ok &= (~had_live) | (~np.isfinite(self.raw_amt[c_slots, i]))
                if c_v_written is not None:
                    both_pos = a_ok & np.isfinite(c_v_written) & (c_v_written > 0.0)
                    if both_pos.any():
                        unit_px = np.divide(c_amts, np.maximum(c_v_written, 1e-9))
                        a_ok &= ~(both_pos & ((unit_px < c_px * 0.70) | (unit_px > c_px * 1.30)))
                if a_ok.any():
                    self.raw_amt[c_slots[a_ok], i] = c_amts[a_ok]

            s_min = int(c_slots[0])
            s_max = int(c_slots[-1])
            if s_min < min_mod_slot:
                min_mod_slot = s_min
            if s_max > max_slot:
                max_slot = s_max
            o_max = int(c_obs.max())
            if o_max > max_obs:
                max_obs = o_max
            dirty_mask[c_slots] = True
            total_added += len(c_slots)

        if total_added:
            self._invalidate_cum_from(min_mod_slot)
            self.latest = max_slot
            self.last_quote = max_obs
            self.dirty.update(np.flatnonzero(dirty_mask).tolist())
        if not gap_fill_only or anchors_updated:
            self._prev_tail_shrink_ready = False
            self._mv_only_anchor = None
        return total_added

    @staticmethod
    def _parse_tick_seconds(ticks, day_str: str, start_ts: int, trade_dates=None) -> np.ndarray:
        if pd.api.types.is_datetime64_any_dtype(ticks):
            parsed = pd.DatetimeIndex(ticks)
            if parsed.tz is not None:
                parsed = parsed.tz_convert('Asia/Shanghai').tz_localize(None)
            secs = (parsed - pd.Timestamp(day_str)).total_seconds().to_numpy()
            return np.where(np.isfinite(secs), np.floor(secs), -1.0).astype(np.int64)
        if isinstance(ticks, np.ndarray) and np.issubdtype(ticks.dtype, np.number):
            nums = ticks.astype(np.float64, copy=False)
            secs = np.where(nums < 1e12, nums, nums / 1000.0) - start_ts
            return np.where(np.isfinite(secs), secs, -1.0).astype(np.int64)
        if isinstance(ticks, pd.Series) and pd.api.types.is_numeric_dtype(ticks):
            nums = pd.to_numeric(ticks, errors='coerce').to_numpy(dtype=np.float64)
            secs = np.where(nums < 1e12, nums, nums / 1000.0) - start_ts
            return np.where(np.isfinite(secs), secs, -1.0).astype(np.int64)

        arr_str = np.asarray(ticks, dtype=object)
        n = len(arr_str)
        if n == 0:
            return np.empty(0, dtype=np.int64)
        # 批内大量股票共享相同 ticktime 字符串，按 unique 映射可将 5560 次解析降至 1~5 次
        texts = [str(v).strip() if v is not None else '' for v in arr_str.tolist()]
        # 无日期的时钟（包括带小数秒）不能交给 pandas 用系统日期补齐。
        if isinstance(trade_dates, (pd.Series, np.ndarray, list, tuple)):
            date_hints = [str(v)[:10] if v is not None else '' for v in trade_dates]
            texts = [(f'{d} {t}' if d else '') if t.find(':', 0, 3) >= 0 else t
                     for t, d in zip(texts, date_hints)]
        else:
            d = str(trade_dates or '')[:10]
            texts = [(f'{d} {t}' if d else '') if t.find(':', 0, 3) >= 0 else t for t in texts]
        uniq_texts = list(dict.fromkeys(texts))
        day_base = pd.Timestamp(day_str)
        parsed = pd.to_datetime(uniq_texts, errors='coerce')
        if not isinstance(parsed, pd.DatetimeIndex):
            parsed = pd.DatetimeIndex(
                pd.Timestamp(v).tz_convert('Asia/Shanghai').tz_localize(None) if getattr(v, 'tzinfo', None) else v
                for v in parsed
            )
        elif parsed.tz is not None:
            parsed = parsed.tz_convert('Asia/Shanghai').tz_localize(None)
        sec_vals = (parsed - day_base).total_seconds().to_numpy(dtype=np.float64)
        lut = {
            ut: (int(sv) if np.isfinite(sv) else -1)
            for ut, sv in zip(uniq_texts, sec_vals)
        }
        return np.fromiter((lut[t] for t in texts), dtype=np.int64, count=n)

    def import_frame(self, frame, now):
        if frame is None or getattr(frame, 'empty', True):
            return 0
        is_batch = isinstance(frame, _LiveQuoteBatch)
        if is_batch:
            ticks = frame.ticktime
            px = np.asarray(frame.price, dtype=np.float64)
            trade_dates = frame.trade_date
            raw_codes = frame.codes
            lc_arr = frame.last_close
            open_arr = frame.open
            low_arr = frame.low
            vol_arr = frame.volume
            amt_arr = frame.amount
        else:
            if 'ticktime' not in frame:
                return 0
            px = _extract_live_prices(frame)
            if px is None:
                return 0
            ticks = frame['ticktime']
            trade_dates = _frame_trade_dates(frame)
            raw_codes = frame.index.astype(str)
            lc_col = next((c for c in ('last_close', 'lastp1d', 'llastp', 'pre_close') if c in frame), None)
            lc_arr = pd.to_numeric(frame[lc_col], errors='coerce').to_numpy(dtype=np.float64) if lc_col else None
            open_arr = pd.to_numeric(frame['open'], errors='coerce').to_numpy(dtype=np.float64) if 'open' in frame else None
            low_arr = pd.to_numeric(frame['low'], errors='coerce').to_numpy(dtype=np.float64) if 'low' in frame else None
            vol_col, amt_col = _select_live_vol_and_amt(frame)
            vol_arr = pd.to_numeric(frame[vol_col], errors='coerce').to_numpy(dtype=np.float64) if vol_col else None
            amt_arr = pd.to_numeric(frame[amt_col], errors='coerce').to_numpy(dtype=np.float64) if amt_col else None

        secs = self._parse_tick_seconds(ticks, self.day, self.start, trade_dates=trade_dates)
        good = (secs >= 0) & (secs < 86400) & (secs + self.start <= now) & np.isfinite(px) & (px > 0.0)
        if not good.any():
            return 0
        indices = self.index.get_indexer(raw_codes)
        good &= indices >= 0
        if not good.any():
            return 0

        good_pos = np.flatnonzero(good)
        good_idx = indices[good_pos]
        good_secs = secs[good_pos]
        good_px = px[good_pos]
        auction = (good_secs >= AUCTION_FINAL_START) & (good_secs < CONTINUOUS_OPEN)
        if auction.any():
            stamp = int(good_secs[auction].max())
            if stamp >= self.auction_quote[0]:
                self.auction_quote = (stamp, int(auction.sum()))
            auc_idx = good_idx[auction]
            auc_secs = good_secs[auction]
            auc_px = good_px[auction]
            newer_auc = auc_secs >= self._auction_obs[auc_idx]
            if newer_auc.any():
                ui = auc_idx[newer_auc]
                self._auction_obs[ui] = auc_secs[newer_auc]
                self._auction_px[ui] = auc_px[newer_auc].astype(np.float32)
                self._auction_seeded = False
        good_slots, slot_ok = _slots_from_minutes(good_secs // 60)
        if auction.any():
            good_slots = good_slots.copy()
            slot_ok = slot_ok.copy()
            good_slots[auction] = 0
            slot_ok[auction] = True
        if slot_ok.any():
            # 先记实时报价时钟，分钟缓存内已有较新 bar 也不会掩盖实盘连接状态。
            self.last_live_quote = max(self.last_live_quote, int(good_secs[slot_ok].max()))

        # 严格单调门禁：在更新任何基线（prev_close / day_open / _live_cum_vol / _live_cum_amt）之前拦截乱序或重复帧
        fresh = good_secs > self._live_last_sec[good_idx]
        if slot_ok.any():
            slot_fresh = np.ones(len(good_idx), dtype=bool)
            slot_fresh[slot_ok] = good_secs[slot_ok] > self.stamps[good_slots[slot_ok], good_idx[slot_ok]]
            fresh &= slot_fresh
        if not fresh.any():
            return self._seed_slot0_from_auction(now)

        good_pos = good_pos[fresh]
        good_idx = good_idx[fresh]
        good_secs = good_secs[fresh]
        good_px = good_px[fresh]
        good_slots = good_slots[fresh]
        slot_ok = slot_ok[fresh]
        self._live_last_sec[good_idx] = np.maximum(self._live_last_sec[good_idx], good_secs)

        # 仅补齐缺失的昨收；不将较晚收到的行情覆盖历史回放基准。
        if lc_arr is not None:
            valid_lc = lc_arr[good_pos]
            ok_lc = np.isfinite(valid_lc) & (valid_lc > 0.0) & (~np.isfinite(self.prev_close[good_idx]))
            if ok_lc.any():
                self.prev_close[good_idx[ok_lc]] = valid_lc[ok_lc].astype(np.float32)

        if open_arr is not None:
            valid_op = open_arr[good_pos]
            ok_o = np.isfinite(valid_op) & (valid_op > 0.0) & (~np.isfinite(self.day_open[good_idx]))
            if ok_o.any():
                self.day_open[good_idx[ok_o]] = valid_op[ok_o].astype(np.float32)

        good_lows = low_arr[good_pos] if low_arr is not None else None

        d_vols = None
        if vol_arr is not None:
            raw_v = vol_arr[good_pos]
            d_vols = np.full(len(good_idx), np.nan, dtype=np.float64)
            v_valid = slot_ok & np.isfinite(raw_v) & (raw_v >= 0.0)
            if v_valid.any():
                vi = good_idx[v_valid]
                vs = good_slots[v_valid]
                vv = raw_v[v_valid]
                prev_v = self._live_cum_vol[vi]
                is_reset = (~np.isfinite(prev_v)) | (vv < prev_v)
                is_inc = (~is_reset) & (vv > prev_v)
                if is_reset.any():
                    self._live_cum_vol[vi[is_reset]] = vv[is_reset]
                if is_inc.any():
                    inc_pos = np.flatnonzero(v_valid)[is_inc]
                    inc_i = vi[is_inc]
                    inc_s = vs[is_inc]
                    delta_v = vv[is_inc] - prev_v[is_inc]
                    self._live_cum_vol[inc_i] = vv[is_inc]
                    cur_rv = self.raw_vol[inc_s, inc_i]
                    same_live = self._live_vol_slot[inc_i] == inc_s
                    no_cache_vol = ~(np.isfinite(cur_rv) & (cur_rv > 0.0))
                    # 同分钟多次实时快照到达时累加增量，绝不丢弃第 2 次以后的差分
                    can_write = same_live | no_cache_vol
                    if can_write.any():
                        w_pos = inc_pos[can_write]
                        w_i = inc_i[can_write]
                        w_s = inc_s[can_write]
                        base_rv = np.where(same_live[can_write] & np.isfinite(cur_rv[can_write]), cur_rv[can_write], 0.0)
                        d_vols[w_pos] = base_rv + delta_v[can_write]
                        self._live_vol_slot[w_i] = w_s.astype(np.int16)

        d_amts = None
        if amt_arr is not None:
            raw_a = amt_arr[good_pos]
            d_amts = np.full(len(good_idx), np.nan, dtype=np.float64)
            a_valid = slot_ok & np.isfinite(raw_a) & (raw_a >= 0.0)
            if a_valid.any():
                ai = good_idx[a_valid]
                as_ = good_slots[a_valid]
                aa = raw_a[a_valid]
                prev_a = self._live_cum_amt[ai]
                is_reset = (~np.isfinite(prev_a)) | (aa < prev_a)
                is_inc = (~is_reset) & (aa > prev_a)
                if is_reset.any():
                    self._live_cum_amt[ai[is_reset]] = aa[is_reset]
                if is_inc.any():
                    inc_pos = np.flatnonzero(a_valid)[is_inc]
                    inc_i = ai[is_inc]
                    inc_s = as_[is_inc]
                    delta_a = aa[is_inc] - prev_a[is_inc]
                    self._live_cum_amt[inc_i] = aa[is_inc]
                    cur_ra = self.raw_amt[inc_s, inc_i]
                    same_live = self._live_amt_slot[inc_i] == inc_s
                    no_cache_amt = ~(np.isfinite(cur_ra) & (cur_ra > 0.0))
                    can_write = same_live | no_cache_amt
                    if can_write.any():
                        w_pos = inc_pos[can_write]
                        w_i = inc_i[can_write]
                        w_s = inc_s[can_write]
                        base_ra = np.where(same_live[can_write] & np.isfinite(cur_ra[can_write]), cur_ra[can_write], 0.0)
                        d_amts[w_pos] = base_ra + delta_a[can_write]
                        self._live_amt_slot[w_i] = w_s.astype(np.int16)

        added = self.insert(
            good_idx, good_secs, good_px,
            volumes=d_vols, amounts=d_amts, lows=good_lows,
            allow_auction_slot0=True,
        )
        seeded = self._seed_slot0_from_auction(now)
        self.live_count += added
        return added + seeded

    def _seed_slot0_from_auction(self, now: float) -> int:
        """进入连续竞价后，将 09:25 集合竞价最终价作为 slot 0 开盘兜底（仅填补尚无连续竞价成交的股票）。"""
        if self._auction_seeded or (now - self.start) < CONTINUOUS_OPEN:
            return 0
        need = (
            (self._auction_obs >= AUCTION_FINAL_START)
            & np.isfinite(self._auction_px)
            & (self._auction_px > 0.0)
            & (self.stamps[0] < 0)
        )
        if not need.any():
            if np.any(self._auction_obs >= AUCTION_FINAL_START):
                self._auction_seeded = True
            return 0
        idx = np.flatnonzero(need)
        sec0 = np.full(len(idx), CONTINUOUS_OPEN, dtype=np.int64)
        seeded = self.insert(idx, sec0, self._auction_px[idx].astype(np.float64), observed=sec0)
        self._auction_seeded = True
        return seeded

    def _asof(self, slot: int, max_age_sec: int = HOLD_AGE) -> Tuple[np.ndarray, np.ndarray]:
        begin = max(0 if slot < SPLIT else SPLIT, slot - max_age_sec // 60)
        stamps = self.stamps[begin:slot + 1]
        indices = stamps.argmax(axis=0)
        cols = np.arange(len(self.codes))
        seen = stamps[indices, cols]
        prices = self.raw[begin + indices, cols]
        ok = (MINUTES[slot] * 60 + 59 - seen <= max_age_sec) & (seen >= 0)
        # 午后开盘初段：若尚无午后新报价，在 3m 采样首波到达前的过渡窗内无缝承接上午收盘价
        if slot >= SPLIT and (~ok).any():
            am_rem = min(max_age_sec, max_age_sec + 180 - (slot - SPLIT) * 60)
            if am_rem >= 0:
                am_beg = max(0, SPLIT - 1 - am_rem // 60)
                st_am = self.stamps[am_beg:SPLIT]
                if len(st_am):
                    idx_am = st_am.argmax(axis=0)
                    seen_am = st_am[idx_am, cols]
                    ok_am = (seen_am >= 0) & (MINUTES[SPLIT - 1] * 60 + 59 - seen_am <= am_rem)
                    use_am = (~ok) & ok_am
                    if use_am.any():
                        prices = np.where(use_am, self.raw[am_beg + idx_am, cols], prices)
                        seen = np.where(use_am, seen_am, seen)
                        ok = ok | use_am
        return np.where(ok, prices, np.nan), seen

    def _asof_with_vol_amt(self, slot: int, max_age_sec: int = HOLD_AGE) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        begin = max(0 if slot < SPLIT else SPLIT, slot - max_age_sec // 60)
        stamps = self.stamps[begin:slot + 1]
        indices = stamps.argmax(axis=0)
        cols = np.arange(len(self.codes))
        seen = stamps[indices, cols]
        rows_idx = begin + indices
        prices = self.raw[rows_idx, cols]
        vols = self.raw_vol[rows_idx, cols]
        amts = self.raw_amt[rows_idx, cols]
        ok = (MINUTES[slot] * 60 + 59 - seen <= max_age_sec) & (seen >= 0)
        if slot >= SPLIT and (~ok).any():
            am_rem = min(max_age_sec, max_age_sec + 180 - (slot - SPLIT) * 60)
            if am_rem >= 0:
                am_beg = max(0, SPLIT - 1 - am_rem // 60)
                st_am = self.stamps[am_beg:SPLIT]
                if len(st_am):
                    idx_am = st_am.argmax(axis=0)
                    seen_am = st_am[idx_am, cols]
                    rows_am = am_beg + idx_am
                    ok_am = (seen_am >= 0) & (MINUTES[SPLIT - 1] * 60 + 59 - seen_am <= am_rem)
                    use_am = (~ok) & ok_am
                    if use_am.any():
                        prices = np.where(use_am, self.raw[rows_am, cols], prices)
                        vols = np.where(use_am, self.raw_vol[rows_am, cols], vols)
                        amts = np.where(use_am, self.raw_amt[rows_am, cols], amts)
                        seen = np.where(use_am, seen_am, seen)
                        ok = ok | use_am
        return (
            np.where(ok, prices, np.nan),
            seen,
            np.where(ok, vols, np.nan),
            np.where(ok, amts, np.nan),
        )

    def sector_max(self, stock_mapped_values: np.ndarray, default: float = -np.inf) -> np.ndarray:
        """按预分组连续切片执行 C 级 reduceat 最大值归约，替代高开销的 np.maximum.at。"""
        out = np.full(len(self.groups), default, dtype=np.float32)
        if len(self._non_empty_sec):
            out[self._non_empty_sec] = np.maximum.reduceat(stock_mapped_values, self._sec_offsets)
        return out

    def sector_sum(self, stock_mapped_values: np.ndarray) -> np.ndarray:
        """按预分组连续切片执行 C 级 add.reduceat 求和归约，替代 12 万长度 np.bincount。"""
        out = np.zeros(len(self.groups), dtype=np.float64)
        if len(self._non_empty_sec):
            out[self._non_empty_sec] = np.add.reduceat(stock_mapped_values, self._sec_offsets)
        return out

    def sector_sum_batch(self, X_f32: np.ndarray) -> np.ndarray:
        """纯 NumPy BLAS SGEMM 一次完成多列板块求和，比逐列 reduceat 快 ~4x。"""
        return self._M32 @ X_f32

    def stock_from_sector_batch(self, S_f32: np.ndarray) -> np.ndarray:
        """纯 NumPy BLAS SGEMM 一次完成多列板块->个股汇总映射。"""
        return self._M32_T @ S_f32

    def _min_market_coverage(self) -> int:
        n_total = len(self.codes)
        if n_total < 30:
            return max(3, int(np.ceil(n_total * 0.5)))
        return max(30, int(n_total * 0.15))

    def _clear_slot_outputs(self, slot: int, valid_cnt: int = 0) -> None:
        self.strength[slot] = np.nan
        self.cum_strength[slot] = np.nan
        self.day_pct_stock[slot] = np.nan
        self.vwap_bias_stock[slot] = np.nan
        self.open_low_stock[slot] = 0
        self.stock_vol_ratio[slot] = np.nan
        self.stock_anomaly[slot] = np.nan
        self.stock_anomaly_flags[slot] = 0
        self.stock_obv_strong[slot] = 0
        self.stock_close_pos[slot] = np.nan
        self.volumes[slot] = np.nan
        self.amounts[slot] = np.nan
        self.heat[slot] = np.nan
        self.heat_smooth[slot] = np.nan
        self.cum_heat[slot] = np.nan
        self.day_pct[slot] = np.nan
        self.tide_level[slot] = np.nan
        self.vwap_bias[slot] = np.nan
        self.above_vwap_ratio[slot] = np.nan
        self.above_multi_vwap[slot] = np.nan
        self.open_low_ratio[slot] = np.nan
        self.sector_anomaly[slot] = np.nan
        self.lift[slot] = np.nan
        self.vol_ratio[slot] = np.nan
        self._sec_turn[slot] = np.nan
        self.breadth[slot] = np.nan
        self.accel[slot] = np.nan
        self.flow[slot] = np.nan
        self.sustain[slot] = 0
        self.count[slot] = 0
        self.market_valid[slot] = int(valid_cnt)
        self.market_up_ratio[slot] = np.nan
        self.market_avg_pct[slot] = np.nan
        self.market_cum_vol[slot] = np.nan
        self.market_water_vr[slot] = np.nan
        self.market_water_norm_vr[slot] = np.nan
        self.market_water_accel[slot] = np.nan
        self.market_wave_phase[slot] = 0
        if slot > 0:
            self._run_min_day_pct[slot] = self._run_min_day_pct[slot - 1]
            self._sec_turn_sum[slot] = self._sec_turn_sum[slot - 1]
            self._sec_turn_cnt[slot] = self._sec_turn_cnt[slot - 1]
        else:
            self._run_min_day_pct[slot] = np.nan
            self._sec_turn_sum[slot] = 0.0
            self._sec_turn_cnt[slot] = 0

    def _copy_slot_outputs(self, slot: int, src: int) -> None:
        """无新报价分钟沿用上一有效槽位输出，保证交易期数据流连续不断档。"""
        for arr in (
            self.strength, self.cum_strength, self.day_pct_stock, self.vwap_bias_stock,
            self.open_low_stock, self.stock_vol_ratio, self.stock_anomaly, self.stock_anomaly_flags,
            self.stock_obv_strong, self.stock_close_pos,
            self.volumes, self.amounts, self.heat, self.heat_smooth, self.cum_heat,
            self.day_pct, self.tide_level, self.vwap_bias, self.above_vwap_ratio,
            self.above_multi_vwap, self.open_low_ratio, self.sector_anomaly, self.lift,
            self.vol_ratio, self._sec_turn, self.breadth, self.accel, self.flow,
        ):
            arr[slot] = arr[src]
        self.count[slot] = self.count[src]
        self.market_valid[slot] = self.market_valid[src]
        self.market_up_ratio[slot] = self.market_up_ratio[src]
        self.market_avg_pct[slot] = self.market_avg_pct[src]
        self.market_cum_vol[slot] = self.market_cum_vol[src]
        self.market_water_vr[slot] = self.market_water_vr[src]
        self.market_water_norm_vr[slot] = self.market_water_norm_vr[src]
        self.market_water_accel[slot] = self.market_water_accel[src]
        self.market_wave_phase[slot] = self.market_wave_phase[src]

    def _copy_structure_slot(self, slot: int, src: int) -> None:
        """当前时间片结构/梯队数据为空或严重不足时，沿用上一有效时间片，杜绝断档。"""
        n_slots = len(MINUTES)
        for value in vars(self.structure).values():
            if isinstance(value, np.ndarray) and value.ndim >= 1 and value.shape[0] == n_slots:
                value[slot] = value[src]

    def _ensure_structure_continuity(self, t: int) -> None:
        if t <= 0:
            return
        cur_sec = int(np.isfinite(self.structure.sector_score[t]).sum())
        prev_sec = int(np.isfinite(self.structure.sector_score[t - 1]).sum())
        if prev_sec > 0 and (cur_sec == 0 or (prev_sec >= 4 and cur_sec < max(3, prev_sec // 4))):
            self._copy_structure_slot(t, t - 1)

    def _advance_cum_state(self, s_end: int) -> None:
        """O(1) 逐槽推进因果累计 VWAP 与日内运行最低价，消除 133MB float64 全天临时矩阵。"""
        if s_end <= 0 or self._cum_valid_through >= s_end - 1:
            return
        if self._cum_valid_through < 0:
            self._acc_v.fill(0.0)
            self._acc_v_bars.fill(0.0)
            self._acc_a.fill(0.0)
            self._acc_p.fill(0.0)
            self._acc_c.fill(0.0)
            self._acc_run_low.fill(np.inf)
            self._acc_run_high.fill(-np.inf)
            self._acc_obv.fill(0.0)
            self._acc_obv_ema.fill(0.0)
            self._acc_prev_px.fill(np.nan)
            if np.isfinite(self._first_bar_low).any():
                self._acc_run_low_ohlc = np.where(
                    np.isfinite(self._first_bar_low) & (self._first_bar_low > 0.0),
                    self._first_bar_low.astype(np.float64),
                    np.inf,
                )
            else:
                self._acc_run_low_ohlc.fill(np.inf)
            start_k = 0
        elif (
            self._cum_valid_through == self._prev_acc_slot
            and self._prev_acc_state is not None
        ):
            (
                acc_v, acc_vb, acc_a, acc_p, acc_c, acc_rl, acc_rh, acc_rlo,
                acc_obv, acc_obv_ema, acc_prev_px,
            ) = self._prev_acc_state
            self._acc_v[:] = acc_v
            self._acc_v_bars[:] = acc_vb
            self._acc_a[:] = acc_a
            self._acc_p[:] = acc_p
            self._acc_c[:] = acc_c
            self._acc_run_low[:] = acc_rl
            self._acc_run_high[:] = acc_rh
            self._acc_run_low_ohlc[:] = acc_rlo
            self._acc_obv[:] = acc_obv
            self._acc_obv_ema[:] = acc_obv_ema
            self._acc_prev_px[:] = acc_prev_px
            start_k = self._cum_valid_through + 1
        else:
            start_k = self._cum_valid_through + 1

        with np.errstate(divide='ignore', invalid='ignore'):
            for k in range(start_k, s_end):
                if k == s_end - 1:
                    # 保存 s_end - 2 末态快照，供同分钟后续高频快照 O(1) 恢复重算最新 1 槽
                    self._prev_acc_state = (
                        self._acc_v.copy(),
                        self._acc_v_bars.copy(),
                        self._acc_a.copy(),
                        self._acc_p.copy(),
                        self._acc_c.copy(),
                        self._acc_run_low.copy(),
                        self._acc_run_high.copy(),
                        self._acc_run_low_ohlc.copy(),
                        self._acc_obv.copy(),
                        self._acc_obv_ema.copy(),
                        self._acc_prev_px.copy(),
                    )
                    self._prev_acc_slot = k - 1
                rp = self.raw[k].astype(np.float64)
                rv = self.raw_vol[k].astype(np.float64)
                ra = self.raw_amt[k].astype(np.float64)
                rl = self.raw_low[k].astype(np.float64)

                p_ok = np.isfinite(rp) & (rp > 0.0)
                v_ok = p_ok & np.isfinite(rv) & (rv > 0.0)
                a_ok = p_ok & np.isfinite(ra) & (ra > 0.0)

                if v_ok.any():
                    self._acc_v[v_ok] += rv[v_ok]
                    self._acc_v_bars[v_ok] += 1.0
                if a_ok.any():
                    self._acc_a[a_ok] += ra[a_ok]
                va_fb = (~a_ok) & v_ok
                if va_fb.any():
                    self._acc_a[va_fb] += rv[va_fb] * rp[va_fb]
                if p_ok.any():
                    self._acc_p[p_ok] += rp[p_ok]
                    self._acc_c[p_ok] += 1.0
                    self._acc_run_low = np.minimum(self._acc_run_low, np.where(p_ok, rp, np.inf))
                    self._acc_run_high = np.maximum(self._acc_run_high, np.where(p_ok, rp, -np.inf))

                eff_l = np.where(np.isfinite(rl) & (rl > 0.0), rl, np.where(p_ok, rp, np.inf))
                self._acc_run_low_ohlc = np.minimum(self._acc_run_low_ohlc, eff_l)

                self._cum_v[k] = self._acc_v.astype(np.float32)
                self._cum_v_bars[k] = np.minimum(self._acc_v_bars, 65535.0).astype(np.uint16)
                self._run_low_ohlc[k] = self._acc_run_low_ohlc.astype(np.float32)

                # 严格因果 O(1) 增量 OBV / EMA30(OBV) 与日内振幅位置 close_pos
                has_prev = p_ok & np.isfinite(self._acc_prev_px)
                sgn = np.where(has_prev & v_ok, np.sign(rp - self._acc_prev_px), 0.0)
                self._acc_obv += sgn * np.where(v_ok, rv, 0.0)
                _alpha_obv = 2.0 / 31.0
                if k == 0:
                    self._acc_obv_ema[:] = self._acc_obv
                else:
                    self._acc_obv_ema += _alpha_obv * (self._acc_obv - self._acc_obv_ema)
                self._acc_prev_px = np.where(p_ok, rp, self._acc_prev_px)
                self.stock_obv_strong[k] = (p_ok & (self._acc_obv >= self._acc_obv_ema)).astype(np.uint8)
                rng_k = np.maximum(self._acc_run_high - self._acc_run_low, 1e-6)
                cp_k = np.where(
                    p_ok & np.isfinite(self._acc_run_low) & np.isfinite(self._acc_run_high),
                    np.clip((rp - self._acc_run_low) / rng_k, 0.0, 1.0),
                    np.nan,
                )
                self.stock_close_pos[k] = cp_k.astype(np.float32)

                twap_k = np.where(self._acc_c > 0.0, self._acc_p / np.maximum(self._acc_c, 1.0), np.nan)
                vwap_k = np.where(self._acc_v > 0.0, self._acc_a / np.maximum(self._acc_v, 1e-9), twap_k)
                has_bounds = np.isfinite(self._acc_run_low) & np.isfinite(self._acc_run_high) & (self._acc_run_low > 0.0)
                bad_vwap = has_bounds & np.isfinite(vwap_k) & (
                    (vwap_k < self._acc_run_low * 0.99) | (vwap_k > self._acc_run_high * 1.01)
                )
                self.vwap_today[k] = np.where(bad_vwap, twap_k, vwap_k).astype(np.float32)
        self._cum_valid_through = s_end - 1

    def calculate(self):
        if not self.dirty:
            return False
        # 扩散刷新区间覆盖前向持有期与趋势持续滚动传播
        max_expand = WINDOW + HOLD_AGE // 60 + 2
        slots_set = {
            t
            for s in self.dirty
            for t in range(s, min(self.latest + 1, s + max_expand))
        }
        # 新报价跳过若干分钟时也补齐中间 as-of 槽，时间结构从上次状态连续推进。
        slots_set.update(range(self._calculated_through + 1, self.latest + 1))
        # 若持续天数/增速需向下游传递，则从最小脏槽延伸到对应半日末尾
        if slots_set:
            min_s = min(slots_set)
            if min_s < SPLIT and self.latest >= 0:
                slots_set.update(range(min_s, min(SPLIT, self.latest + 1)))
            if self.latest >= SPLIT:
                slots_set.update(range(max(SPLIT, min_s), self.latest + 1))
        slots = sorted(slots_set)

        min_market = self._min_market_coverage()
        ref_base = np.where(
            np.isfinite(self.prev_close) & (self.prev_close > 0.0),
            self.prev_close,
            np.nan,
        )
        # 多日水平尺锚：严格分离纯 3V/5V 锚点（缺失为 0.0）与带 ref_base 兜底的展示对比锚
        if self._mv_only_anchor is None:
            v3_safe = np.where(np.isfinite(self.vwap_3d) & (self.vwap_3d > 0.0), self.vwap_3d, 0.0)
            v5_safe = np.where(np.isfinite(self.vwap_5d) & (self.vwap_5d > 0.0), self.vwap_5d, 0.0)
            self._mv_only_anchor = np.maximum(v3_safe, v5_safe)
        mv_only = self._mv_only_anchor
        multi_anchor = np.where(mv_only > 0.0, mv_only, ref_base)

        n_sec = len(self.groups)
        n_stk = len(self.codes)
        if self.latest >= 0:
            s_end = self.latest + 1
            self._advance_cum_state(s_end)
            if not self._prev_tail_shrink_ready:
                pt_vals = self.prev_tail_vr[self.stock_ids]
                pt_m = np.isfinite(pt_vals) & (pt_vals >= 0.0)
                if pt_m.any():
                    pt_ids = self.sector_ids[pt_m]
                    pt_n = np.bincount(pt_ids, minlength=n_sec)
                    pt_shr = np.bincount(pt_ids, weights=(pt_vals[pt_m] <= 0.85), minlength=n_sec)
                    self.prev_tail_shrink_ratio = np.where(
                        pt_n >= 4, 100.0 * pt_shr / np.maximum(pt_n, 1), np.nan
                    ).astype(np.float32)
                self._prev_tail_shrink_ready = True

        for t in slots:
            p, seen, v_asof, a_asof = self._asof_with_vol_amt(t, max_age_sec=14400)
            self.prices[t] = p
            self.volumes[t] = v_asof
            self.amounts[t] = a_asof
            if t == 0:
                change = np.full(n_stk, np.nan, dtype=np.float64)
            else:
                base_t = max(0, t - WINDOW)
                base, prev = self._asof(base_t, max_age_sec=14400)
                # 对 3~10 分钟采样间隙(seen == prev)允许向前再找基准，适配 cct.duration_sleep_time 调大为 5m/10m 的场景
                same_mask = (seen <= prev) & np.isfinite(p) & (base_t - 3 >= 0)
                if same_mask.any():
                    base_fb, prev_fb = self._asof(max(0, base_t - 3), max_age_sec=14400)
                    use_fb = same_mask & (seen > prev_fb) & np.isfinite(base_fb) & (base_fb > 0)
                    base = np.where(use_fb, base_fb, base)
                    prev = np.where(use_fb, prev_fb, prev)
                still_same = (seen <= prev) & np.isfinite(p) & (base_t - 10 >= 0)
                if still_same.any():
                    base_fb2, prev_fb2 = self._asof(max(0, base_t - 10), max_age_sec=14400)
                    use_fb2 = still_same & (seen > prev_fb2) & np.isfinite(base_fb2) & (base_fb2 > 0)
                    base = np.where(use_fb2, base_fb2, base)
                    prev = np.where(use_fb2, prev_fb2, prev)

                change = np.where(
                    (seen > prev) & np.isfinite(p) & np.isfinite(base) & (base > 0)
                    & ((t < SPLIT) | ((seen >= MINUTES[SPLIT] * 60) & (prev >= MINUTES[SPLIT] * 60))),
                    (p / base - 1.0) * 100.0,
                    np.nan,
                )
            valid = np.isfinite(change)
            valid_cnt = int(valid.sum())

            # 当日累计相对强度与个股当日涨幅（完全不依赖 5m 窗口采样对齐）
            day_chg = np.where(
                np.isfinite(p) & np.isfinite(ref_base) & (ref_base > 0.0),
                (p / ref_base - 1.0) * 100.0,
                np.nan,
            )
            day_valid = np.isfinite(day_chg)
            day_valid_cnt = int(day_valid.sum())

            if day_valid_cnt < min_market and valid_cnt < min_market:
                if t > 0 and self.market_valid[t - 1] >= min_market:
                    self._copy_slot_outputs(t, t - 1)
                else:
                    self._clear_slot_outputs(t, max(valid_cnt, day_valid_cnt))
                self.structure.update(self, t, SPLIT if t >= SPLIT else 0, seen, MINUTES[t] * 60 + 59)
                self._ensure_structure_continuity(t)
                continue

            # 若短窗 5m 样本达标则计算 5m 相对超额；否则使用有效集合
            if valid_cnt >= min_market:
                relative = change - change[valid].mean(dtype=np.float64)
            else:
                relative = np.full(n_stk, np.nan, dtype=np.float64)
            self.strength[t] = relative

            if day_valid_cnt >= min_market:
                day_valid_vals = day_chg[day_valid]
                day_mean = float(day_valid_vals.mean(dtype=np.float64))
                cum_rel = day_chg - day_mean
                self.day_pct_stock[t] = day_chg
                self.cum_strength[t] = cum_rel
                self.market_up_ratio[t] = float((day_valid_vals > 0.0).mean() * 100.0)
                self.market_avg_pct[t] = day_mean
            else:
                cum_rel = np.full(n_stk, np.nan, dtype=np.float64)
                self.day_pct_stock[t] = np.nan
                self.cum_strength[t] = np.nan
                self.market_up_ratio[t] = np.nan
                self.market_avg_pct[t] = np.nan

            self.market_valid[t] = max(valid_cnt, day_valid_cnt)
            self._update_market_water_slot(t, day_chg, day_valid)

            # 个股 VWAP 水平尺偏离% 与站上多日水平尺判定
            vwap_t = self.vwap_today[t]
            vb_stock = np.where(
                np.isfinite(p) & np.isfinite(vwap_t) & (vwap_t > 0.0),
                (p / vwap_t - 1.0) * 100.0,
                np.nan,
            )
            self.vwap_bias_stock[t] = vb_stock
            above_multi_stk = np.where(
                np.isfinite(p) & np.isfinite(multi_anchor) & (multi_anchor > 0.0),
                (p >= multi_anchor).astype(np.float64),
                np.nan,
            )

            # 板块级聚合：单次 BLAS SGEMM 批量算出 14 项板块求和（相比 15 次 reduceat 提速 ~4x）
            use_chg = day_chg if day_valid_cnt >= min_market else cum_rel
            use_rel = cum_rel

            d_open = np.where(np.isfinite(self.day_open) & (self.day_open > 0.0), self.day_open, self.first_price)
            rl_t = self._run_low_ohlc[t] if self.latest >= 0 else p
            tol = np.maximum(0.015, d_open * 0.0018)
            is_ol = (
                np.isfinite(p)
                & np.isfinite(d_open) & (d_open > 0.0)
                & np.isfinite(rl_t) & np.isfinite(ref_base) & (ref_base > 0.0)
                & ((d_open - rl_t) <= tol)
                & (p >= d_open * 0.999)
                & (p > ref_base)
            )
            is_gap_run = (
                np.isfinite(p)
                & np.isfinite(d_open) & np.isfinite(ref_base) & (ref_base > 0.0)
                & (d_open >= ref_base * 1.004)
                & (p >= d_open * 1.008)
                & np.isfinite(rl_t) & (rl_t >= ref_base * 0.998)
            )
            self.open_low_stock[t] = (is_ol.astype(np.uint8) | (is_gap_run.astype(np.uint8) << 1))

            raw_p_t = self.raw[t]
            raw_v_t = self.raw_vol[t]
            raw_a_t = self.raw_amt[t]
            bar_turn = np.where(
                np.isfinite(raw_a_t) & (raw_a_t > 0.0),
                raw_a_t,
                np.where(np.isfinite(raw_v_t) & (raw_v_t > 0.0) & np.isfinite(raw_p_t), raw_v_t * raw_p_t, np.nan),
            )
            bt_ok_stk = np.isfinite(bar_turn) & (bar_turn > 0.0)
            has_bt = bool(bt_ok_stk.any())

            ok_c_stk = np.isfinite(use_rel)
            ok_5m_stk = np.isfinite(relative)
            vb_ok_stk = np.isfinite(vb_stock)
            am_ok_stk = np.isfinite(above_multi_stk)

            buf = self._agg_buf
            buf[:, 0] = ok_c_stk
            buf[:, 1] = np.where(ok_c_stk, use_rel, 0.0)
            buf[:, 2] = np.where(ok_c_stk, use_chg, 0.0)
            buf[:, 3] = ok_c_stk & (use_chg > 0.0)
            buf[:, 4] = ok_5m_stk
            buf[:, 5] = np.where(ok_5m_stk, relative, 0.0)
            buf[:, 6] = vb_ok_stk
            buf[:, 7] = np.where(vb_ok_stk, vb_stock, 0.0)
            buf[:, 8] = vb_ok_stk & (vb_stock > 0.0)
            buf[:, 9] = am_ok_stk
            buf[:, 10] = np.where(am_ok_stk, above_multi_stk, 0.0)
            buf[:, 11] = ok_c_stk & is_ol
            if has_bt:
                buf[:, 12] = bt_ok_stk
                buf[:, 13] = np.where(bt_ok_stk, bar_turn * 1e-4, 0.0)  # 万元缩放防 float32 累加截断
            else:
                buf[:, 12] = 0.0
                buf[:, 13] = 0.0

            sec_sums = self.sector_sum_batch(buf)
            n = sec_sums[:, 0]
            sums_cum = sec_sums[:, 1]
            sums_day = sec_sums[:, 2]
            up_cnt = sec_sums[:, 3]
            n_5m = sec_sums[:, 4]
            sums_5m = sec_sums[:, 5]
            vb_n = sec_sums[:, 6]
            vb_sum = sec_sums[:, 7]
            vb_abv = sec_sums[:, 8]
            am_n = sec_sums[:, 9]
            am_sum = sec_sums[:, 10]
            ol_cnt = sec_sums[:, 11]
            bt_n = sec_sums[:, 12]
            bt_sum = sec_sums[:, 13].astype(np.float64) * 1e4

            eligible = (n >= 8) & (n >= self.sizes * 0.7)

            # 1) heat 保持策略口径；无新报价分钟沿用上一有效值，保证数据流连续不出现 NaN 断层与午后初段跳档。
            elig_5m = (n_5m >= 8) & (n_5m >= self.sizes * 0.7)
            heat_now = np.where(elig_5m, sums_5m / np.maximum(n_5m, 1), np.nan)
            if t > 0:
                prev_heat = self.heat[t - 1]
                self.heat[t] = np.where(np.isfinite(heat_now), heat_now, prev_heat)
            else:
                self.heat[t] = heat_now
            display_heat = heat_now
            if t > 0:
                prev_hs = self.heat_smooth[t - 1]
                self.heat_smooth[t] = np.where(
                    np.isfinite(display_heat) & np.isfinite(prev_hs),
                    0.45 * display_heat + 0.55 * prev_hs,
                    np.where(np.isfinite(display_heat), display_heat, prev_hs),
                )
            else:
                self.heat_smooth[t] = display_heat

            # 2) 当日累计超额 (cum_heat)、当日平均涨幅 (day_pct)、海平面连续潮汐 (tide_level) 与上涨家数比
            self.cum_heat[t] = np.where(eligible, sums_cum / np.maximum(n, 1), np.nan)
            day_now = np.where(eligible, sums_day / np.maximum(n, 1), np.nan)
            self.day_pct[t] = day_now
            self.breadth[t] = np.where(eligible, 100.0 * up_cnt / np.maximum(n, 1), np.nan)
            self.count[t] = n

            if t > 0:
                prev_tl = self.tide_level[t - 1]
                self.tide_level[t] = np.where(
                    eligible & np.isfinite(day_now) & np.isfinite(prev_tl),
                    0.28 * day_now + 0.72 * prev_tl,
                    day_now,
                )
            else:
                self.tide_level[t] = day_now

            # 2.1) VWAP 水平尺偏离、水尺上方占比、多日水平尺突破占比
            # 无 prev_close 首日场景下允许不依赖昨收的 vwap_bias/above_vwap_ratio 独立出图（绝不伪造昨收）
            elig_vb = (vb_n >= 8) & (vb_n >= self.sizes * 0.7)
            self.vwap_bias[t] = np.where((eligible | elig_vb) & (vb_n >= 4), vb_sum / np.maximum(vb_n, 1), np.nan)
            self.above_vwap_ratio[t] = np.where((eligible | elig_vb) & (vb_n >= 4), 100.0 * vb_abv / np.maximum(vb_n, 1), np.nan)
            self.above_multi_vwap[t] = np.where(eligible & (am_n >= 4), 100.0 * am_sum / np.maximum(am_n, 1), np.nan)

            # 2.1b) 板块光脚守低占比
            self.open_low_ratio[t] = np.where(eligible, 100.0 * ol_cnt / np.maximum(n, 1), np.nan)

            # 2.2) 谷底弹升跨度 lift (O(1) 严格因果递推最小值)
            if t > 0:
                rmin = np.fmin(self._run_min_day_pct[t - 1], day_now)
            else:
                rmin = day_now
            self._run_min_day_pct[t] = rmin
            self.lift[t] = np.where(
                eligible & np.isfinite(day_now) & np.isfinite(rmin),
                np.maximum(0.0, day_now - rmin),
                np.nan,
            )

            # 3) 真实分钟成交额与缩量/放量比 vol_ratio（按当槽实际采样到 bar 的活跃成员均额，消除 3 分钟错峰采样毛刺）
            if has_bt:
                turn_now = np.where(eligible & (bt_n >= 3), bt_sum / np.maximum(bt_n, 1), np.nan)
                if t > 0:
                    if t <= 20 or self._sec_turn_med_cache is None or (t - self._sec_turn_med_slot) >= 4:
                        with warnings.catch_warnings():
                            warnings.simplefilter('ignore', RuntimeWarning)
                            prev_med = np.nanmedian(self._sec_turn[:t], axis=0)
                        self._sec_turn_med_cache = prev_med
                        self._sec_turn_med_slot = t
                    else:
                        prev_med = self._sec_turn_med_cache
                        cand_out = np.flatnonzero(
                            np.isfinite(turn_now) & np.isfinite(prev_med) & (prev_med > 0.0) & (turn_now > prev_med * 8.0)
                        )
                        if len(cand_out):
                            prev_med = prev_med.copy()
                            with warnings.catch_warnings():
                                warnings.simplefilter('ignore', RuntimeWarning)
                                prev_med[cand_out] = np.nanmedian(self._sec_turn[:t, cand_out], axis=0)
                    outlier = np.isfinite(turn_now) & np.isfinite(prev_med) & (prev_med > 0.0) & (turn_now > prev_med * 12.0)
                    turn_now = np.where(outlier, np.nan, turn_now)
                self._sec_turn[t] = turn_now
            else:
                turn_now = np.full(n_sec, np.nan, dtype=np.float32)
                self._sec_turn[t] = np.nan

            prev_tsum = self._sec_turn_sum[t - 1] if t > 0 else 0.0
            prev_tcnt = self._sec_turn_cnt[t - 1] if t > 0 else 0
            t_ok = np.isfinite(turn_now)
            turn_sum = np.where(t_ok, prev_tsum + np.where(t_ok, turn_now, 0.0), prev_tsum)
            turn_cnt = np.where(t_ok, prev_tcnt + 1, prev_tcnt).astype(np.int16)
            self._sec_turn_sum[t] = turn_sum
            self._sec_turn_cnt[t] = turn_cnt
            with np.errstate(divide='ignore', invalid='ignore'):
                day_avg_turn = np.where(turn_cnt > 0, turn_sum / np.maximum(turn_cnt, 1), np.nan)
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore', RuntimeWarning)
                    rec_turn = np.nanmean(self._sec_turn[max(0, t - 5):t + 1], axis=0)
            self.vol_ratio[t] = np.where(
                eligible & (turn_cnt >= 3) & np.isfinite(rec_turn) & np.isfinite(day_avg_turn) & (day_avg_turn > 0.0),
                np.minimum(np.maximum(rec_turn / np.maximum(day_avg_turn, 1e-9), 0.05), 6.0),
                np.nan,
            )

            # 4) 资金流向强度 flow（优先使用真实保鲜量额，无量时用 VWAP/广度代理）
            turn_est = np.where(
                np.isfinite(a_asof) & (a_asof > 0.0),
                a_asof,
                np.where(np.isfinite(v_asof) & (v_asof > 0.0) & np.isfinite(p), v_asof * p, np.nan),
            )
            has_turn = np.isfinite(turn_est) & (turn_est > 0.0) & np.isfinite(change)
            if int(has_turn.sum()) >= min_market:
                signed_flow_z = np.where(
                    has_turn,
                    np.sign(change) * np.log1p(np.maximum(turn_est, 0.0) / 1e5) * np.minimum(np.abs(change) + 0.3, 4.0),
                    0.0,
                )
                self._agg_buf2[:, 0] = has_turn
                self._agg_buf2[:, 1] = signed_flow_z
                f_res = self.sector_sum_batch(self._agg_buf2)
                f_n = f_res[:, 0]
                f_sum = f_res[:, 1]
                self.flow[t] = np.where(eligible & (f_n >= 4), f_sum / np.maximum(f_n, 1), np.nan)
            else:
                br_bias = (self.breadth[t] - 50.0) / 25.0
                heat_z = np.where(np.isfinite(self.heat[t]), self.heat[t], 0.0)
                self.flow[t] = np.where(eligible, heat_z * 0.8 + br_bias * 0.5, np.nan)

            # 5) 迭代增速 accel (5 分钟 tide_level 或 cum_heat 差值，午后顺延早盘)
            prev_t = max(0, t - WINDOW)
            if prev_t < t:
                self.accel[t] = self.cum_heat[t] - self.cum_heat[prev_t]
            else:
                self.accel[t] = np.where(eligible, 0.0, np.nan)

            # 6) 持续能力 sustain（基于 VWAP 水平尺偏离>0.15% 且站上水尺占比>=55%，跨午休连续累计）
            if t > 0:
                prev_sust = self.sustain[t - 1]
            else:
                prev_sust = np.zeros(n_sec, dtype=np.int16)
            pos_now = (
                eligible
                & np.isfinite(self.vwap_bias[t])
                & (self.vwap_bias[t] > 0.15)
                & np.isfinite(self.above_vwap_ratio[t])
                & (self.above_vwap_ratio[t] >= 55.0)
            )
            self.sustain[t] = np.where(pos_now, np.minimum(prev_sust + 1, 300), 0).astype(np.int16)
            self.structure.update(self, t, SPLIT if t >= SPLIT else 0, seen, MINUTES[t] * 60 + 59)
            self._ensure_structure_continuity(t)
            self._update_anomaly_signals(
                t, p, d_open, day_chg, cum_rel, vb_stock, is_ol, is_gap_run,
                day_now, eligible, self._cum_v, self._cum_v_bars, v_asof, a_asof,
            )

        def _robust_peak(mat: np.ndarray, floor: float) -> float:
            sub = mat[:max(1, self.latest + 1)]
            fin = np.abs(sub[np.isfinite(sub)])
            if not fin.size:
                return floor
            q995 = float(np.percentile(fin, 99.5))
            hmax = float(fin.max())
            return max(floor, min(hmax, max(q995 * 1.05, floor)))

        need_full_peak = (
            self.version == 0
            or len(slots) > 5
            or self._peak_calc_slot < 0
            or (self.latest - self._peak_calc_slot) >= 5
        )
        if not need_full_peak and slots:
            ls = slots[-1]
            for mat, cur_pk in (
                (self.heat, self.day_peak),
                (self.heat_smooth, self.heat_smooth_peak),
                (self.cum_heat, self.cum_peak),
                (self.flow, self.flow_peak),
                (self.vwap_bias, self.vwap_peak),
                (self.tide_level, self.tide_peak),
                (self.lift, self.lift_peak),
            ):
                row = mat[ls]
                fin_r = np.abs(row[np.isfinite(row)])
                if fin_r.size and float(fin_r.max()) > cur_pk * 1.05:
                    need_full_peak = True
                    break

        if need_full_peak:
            self.day_peak = _robust_peak(self.heat, 0.8)
            self.heat_smooth_peak = _robust_peak(self.heat_smooth, 0.8)
            self.cum_peak = _robust_peak(self.cum_heat, 0.8)
            self.flow_peak = _robust_peak(self.flow, 1.0)
            self.vwap_peak = _robust_peak(self.vwap_bias, 1.5)
            self.tide_peak = _robust_peak(self.tide_level, 2.0)
            self.lift_peak = _robust_peak(self.lift, 1.5)
            self._peak_calc_slot = self.latest

        self._last_calc_slots = tuple(slots)
        self._last_calc_min_slot = int(slots[0]) if slots else (self.latest + 1)
        self._pp_dirty[0].update(slots)
        self._pp_dirty[1].update(slots)
        self._calculated_through = self.latest
        self.dirty.clear()
        self.version += 1
        self._version_dirty_history.append((self.version, self._last_calc_min_slot))
        return True

    def _update_anomaly_signals(
        self, t, p, d_open, day_chg, cum_rel, vb_stock, is_ol, is_gap_run,
        day_now, eligible, cum_v, cum_v_bars, v_asof, a_asof,
    ) -> None:
        """在数据层因果定位四维异动特征：时间(光脚先手)+力度(超额锁仓)+量能(放量/前缩今放)+情绪(领航共振)。"""
        n_stk = len(self.codes)
        n_sec = len(self.groups)
        valid_stk = np.isfinite(p) & (p > 0.0) & np.isfinite(day_chg)

        # 1. 量能维：严格因果计算个股量比 stock_vol_ratio
        with np.errstate(divide='ignore', invalid='ignore'):
            bars_t = cum_v_bars[t]
            avg_v_today = np.where(bars_t > 0.0, cum_v[t] / np.maximum(bars_t, 1.0), np.nan)
            w0 = max(0, t - 6)
            if w0 > 0:
                rec_bars = bars_t - cum_v_bars[w0]
                rec_v = np.where(rec_bars > 0.0, (cum_v[t] - cum_v[w0]) / np.maximum(rec_bars, 1.0), np.nan)
            else:
                rec_v = avg_v_today
            prev_base = np.where(np.isfinite(self.prev_avg_bar_vol) & (self.prev_avg_bar_vol > 0.0), self.prev_avg_bar_vol, np.nan)
            if w0 >= 3:
                prior_bars = cum_v_bars[w0]
                prior_avg = np.where(prior_bars >= 2.0, cum_v[w0] / np.maximum(prior_bars, 1.0), np.nan)
                base_v = np.where(np.isfinite(prev_base), prev_base, prior_avg)
            else:
                base_v = prev_base
            svr_prev = np.where(
                np.isfinite(base_v) & (base_v > 0.0) & np.isfinite(avg_v_today),
                np.maximum(avg_v_today, np.where(np.isfinite(rec_v), rec_v, 0.0)) / np.maximum(base_v, 1e-9),
                np.nan,
            )
            # 无昨日基准且早盘刚起步时，兜底用同槽相对量/额横截面中位数比
            turn_est = np.where(
                np.isfinite(v_asof) & (v_asof > 0.0),
                v_asof,
                np.where(np.isfinite(a_asof) & (a_asof > 0.0) & np.isfinite(p), a_asof / np.maximum(p, 1e-6), np.nan),
            )
            pos_turn = turn_est[np.isfinite(turn_est) & (turn_est > 0.0)]
            med_turn = float(np.median(pos_turn)) if len(pos_turn) >= 8 else float('nan')
            svr_cross = np.where(
                np.isfinite(turn_est) & np.isfinite(med_turn) & (med_turn > 0.0),
                turn_est / med_turn,
                np.nan,
            )
            svr = np.where(np.isfinite(svr_prev), svr_prev, svr_cross)
            svr = np.where(np.isfinite(svr), np.minimum(np.maximum(svr, 0.1), 15.0), np.nan)
        self.stock_vol_ratio[t] = svr.astype(np.float32)

        # 2. 时间维（max 30）：光脚守低(Open≈Low) + 高开不回踩 + 板块内先发启动
        sf = self.structure.stock_first[t]
        broken_t = self.structure._broken[t]
        tier_t = self.structure.stock_tier[t]
        is_early = valid_stk & (sf >= 0) & (~broken_t) & ((sf <= 18) | (tier_t == 1))
        time_pts = (
            np.where(is_ol, 18.0, 0.0)
            + np.where(is_gap_run, 6.0, 0.0)
            + np.where(is_early, 6.0, 0.0)
        )

        # 3. 力度维（max 30）：相对市场超额 + 实体推升 + 站稳VWAP + 强势锁仓零回撤
        cum_alpha_safe = np.maximum(0.0, np.where(np.isfinite(cum_rel), cum_rel, 0.0))
        with np.errstate(divide='ignore', invalid='ignore'):
            intraday_body = np.where(np.isfinite(d_open) & (d_open > 0.0), (p / d_open - 1.0) * 100.0, 0.0)
        vb_safe = np.where(np.isfinite(vb_stock), vb_stock, 0.0)
        dd_raw = self.structure.stock_drawdown[t]
        dd_t = np.where(np.isfinite(dd_raw), dd_raw, 5.0)
        is_lock = valid_stk & (day_chg >= 6.5) & (dd_t <= 0.9) & (vb_safe > 0.0)
        lock_pts = np.where(is_lock, 6.0, np.where(valid_stk & (day_chg >= 2.0) & (dd_t <= 0.6) & (vb_safe >= 0.0), 3.5, 0.0))
        force_pts = (
            np.minimum(np.maximum(cum_alpha_safe / 4.5, 0.0), 1.0) * 10.0
            + np.minimum(np.maximum(intraday_body / 4.0, 0.0), 1.0) * 8.0
            + np.minimum(np.maximum((vb_safe + 0.1) / 1.5, 0.0), 1.0) * 6.0
            + lock_pts
        )

        # 4. 量能维得分（max 22）：放量异动 + 前尾盘缩量次日放量突破
        svr_safe = np.where(np.isfinite(svr), svr, 1.0)
        is_vol_surge = valid_stk & np.isfinite(svr) & (svr >= 1.5)
        is_tail_shrink_break = (
            valid_stk
            & np.isfinite(self.prev_tail_vr) & (self.prev_tail_vr <= 0.85)
            & np.isfinite(svr) & (svr >= 1.3) & (day_chg > 0.3)
        )
        vol_pts = (
            np.where(np.isfinite(svr), np.minimum(np.maximum((svr_safe - 1.0) / 2.2, 0.0), 1.0) * 14.0, 0.0)
            + np.where(is_tail_shrink_break, 8.0, 0.0)
        )

        # 5. 情绪维（max 18）+ 跨日多日水尺/破前高共振（max 8，与全系统融合/热点池口径贯通）
        stk_sec_cnt = self._stk_sec_cnt
        olr_t = self.open_low_ratio[t]
        self._sec_agg_buf[:, 0] = np.where(np.isfinite(day_now), day_now, 0.0)
        self._sec_agg_buf[:, 1] = np.where(np.isfinite(olr_t), olr_t, 0.0)
        stk_sec_sums = self.stock_from_sector_batch(self._sec_agg_buf)
        stk_sec_dp = stk_sec_sums[:, 0] / stk_sec_cnt
        stk_sec_olr = stk_sec_sums[:, 1] / stk_sec_cnt
        rel_sec = np.where(valid_stk, day_chg - stk_sec_dp, 0.0)
        mkt_up = float(self.market_up_ratio[t]) if np.isfinite(self.market_up_ratio[t]) else 50.0
        is_sent_lead = valid_stk & (
            ((mkt_up < 55.0) & is_ol & (day_chg >= 1.0) & (vb_safe > 0.0))
            | ((rel_sec >= 2.0) & (is_ol | is_lock) & (stk_sec_olr >= 8.0))
        )
        sent_pts = (
            np.minimum(np.maximum(rel_sec / 4.0, 0.0), 1.0) * 8.0
            + np.minimum(np.maximum(stk_sec_olr / 25.0, 0.0), 1.0) * 5.0
            + np.where(is_sent_lead, 5.0, 0.0)
        )
        mv_anchor = self._mv_only_anchor
        if mv_anchor is None:
            v3_safe = np.where(np.isfinite(self.vwap_3d) & (self.vwap_3d > 0.0), self.vwap_3d, 0.0)
            v5_safe = np.where(np.isfinite(self.vwap_5d) & (self.vwap_5d > 0.0), self.vwap_5d, 0.0)
            mv_anchor = np.maximum(v3_safe, v5_safe)
        above_mv = valid_stk & (mv_anchor > 0.0) & (p >= mv_anchor)
        break_ph = valid_stk & np.isfinite(self.prev_high) & (self.prev_high > 0.0) & (p >= self.prev_high)
        struct_cross_pts = np.where(above_mv, 4.0, 0.0) + np.where(break_ph, 4.0, 0.0)

        raw_anom = time_pts + force_pts + vol_pts + sent_pts + struct_cross_pts
        weak_break = broken_t | (tier_t == 5) | (np.isfinite(d_open) & (d_open > 0.0) & (p < d_open * 0.992) & (vb_safe < -0.5))
        raw_anom = np.where(weak_break, raw_anom * 0.25, raw_anom)
        self.stock_anomaly[t] = np.where(valid_stk, np.minimum(np.maximum(raw_anom, 0.0), 100.0), np.nan).astype(np.float32)

        flags = (
            is_ol.astype(np.uint8)
            | (is_vol_surge.astype(np.uint8) << 1)
            | (is_tail_shrink_break.astype(np.uint8) << 2)
            | (is_early.astype(np.uint8) << 3)
            | (is_lock.astype(np.uint8) << 4)
            | (is_sent_lead.astype(np.uint8) << 5)
            | ((above_mv | break_ph).astype(np.uint8) << 6)
        )
        self.stock_anomaly_flags[t] = np.where(valid_stk, flags, 0).astype(np.uint8)

        # 6. 板块四维异动聚集分 sector_anomaly (光脚共振 + 板块放量 + 前尾盘缩量 + 站稳水尺 + 龙头异动强度)
        anom_vals = np.where(valid_stk, self.stock_anomaly[t], np.float32(-np.inf))
        max_anom = self.sector_max(anom_vals[self.stock_ids], default=-np.inf)
        max_anom = np.where(np.isfinite(max_anom), max_anom, 0.0)
        vr_t = self.vol_ratio[t]
        abv_t = self.above_vwap_ratio[t]
        pt_t = self.prev_tail_shrink_ratio
        acc_t = self.accel[t]
        vr_s = np.where(np.isfinite(vr_t), vr_t, 1.0)
        abv_s = np.where(np.isfinite(abv_t), abv_t, 50.0)
        pt_s = np.where(np.isfinite(pt_t), pt_t, 0.0)
        acc_s = np.where(np.isfinite(acc_t), acc_t, 0.0)
        sec_anom = (
            0.38 * max_anom
            + 20.0 * np.minimum(np.maximum(self._sec_agg_buf[:, 1] / 28.0, 0.0), 1.0)
            + 16.0 * np.minimum(np.maximum((vr_s - 0.9) / 1.8, 0.0), 1.0)
            + 10.0 * np.minimum(np.maximum(pt_s / 55.0, 0.0), 1.0)
            + 8.0 * np.minimum(np.maximum((abv_s - 45.0) / 45.0, 0.0), 1.0)
            + 8.0 * np.minimum(np.maximum(acc_s / 1.2, 0.0), 1.0)
        )
        self.sector_anomaly[t] = np.where(eligible, np.minimum(np.maximum(sec_anom, 0.0), 100.0), np.nan).astype(np.float32)

    def _prev_market_full_vol(self) -> float:
        if self._prev_mkt_full_vol_ver == self.version and np.isfinite(self._prev_mkt_full_vol_cache):
            return self._prev_mkt_full_vol_cache
        prev_v = self.prev_avg_bar_vol
        ok = np.isfinite(prev_v) & (prev_v > 0.0)
        full_vol = float(prev_v[ok].sum(dtype=np.float64)) * 241.0 if ok.any() else 0.0
        # 兜底：盘中冷启缺乏昨日分钟缓存时，只读借用内存 DailyPositionMatrix.avg_vol_5d 作为基线
        if full_vol <= 0.0:
            try:
                mod = sys.modules.get('ats.fusion.catcher_alignment')
                eng_cls = getattr(mod, 'CatcherAlignmentEngine', None) if mod else None
                eng = getattr(eng_cls, '_instance', None) if eng_cls else None
                if eng is not None and getattr(eng, '_v3_dpm_day', '') == self.day:
                    dpm = getattr(eng, '_v3_dpm', None)
                    av5 = getattr(dpm, 'avg_vol_5d', None) if dpm is not None else None
                    if av5 is not None and len(av5):
                        av5_f = np.asarray(av5, dtype=np.float64)
                        av5_ok = np.isfinite(av5_f) & (av5_f > 0.0)
                        if av5_ok.any():
                            full_vol = float(av5_f[av5_ok].sum(dtype=np.float64))
            except Exception:
                pass
        if full_vol > 0.0:
            self._prev_mkt_full_vol_cache = full_vol
            self._prev_mkt_full_vol_ver = self.version
        return full_vol

    def _update_market_water_slot(self, t: int, day_chg: np.ndarray, day_valid: np.ndarray) -> None:
        """严格因果更新槽位 t 的全市场水量与 5 态潮汐波次（<0.2ms/slot）。"""
        from ats.fusion.tide_water_and_race import (
            TIDE_WAVE_CHOP,
            TIDE_WAVE_DRY_EBB_TAIL,
            TIDE_WAVE_DRY_FLOOD,
            TIDE_WAVE_FLOOD_STRONG,
            TIDE_WAVE_PANIC_EBB,
            WAVE_PHASE_TO_INT,
            intraday_cum_vol_fraction,
        )
        cum_row = self._cum_v[t]
        cv_ok = np.isfinite(cum_row) & (cum_row > 0.0)
        cum_v_t = float(cum_row[cv_ok].sum(dtype=np.float64)) if cv_ok.any() else 0.0
        self.market_cum_vol[t] = cum_v_t if cum_v_t > 0.0 else np.nan

        w0 = max(0, t - 14)
        rv_cur = self.raw_vol[w0:t + 1]
        rv_cur_ok = np.isfinite(rv_cur) & (rv_cur > 0.0)
        rec15 = float(rv_cur[rv_cur_ok].sum(dtype=np.float64)) if rv_cur_ok.any() else 0.0
        p1 = w0
        p0 = max(0, p1 - 15)
        if p1 > p0:
            rv_prev = self.raw_vol[p0:p1]
            rv_prev_ok = np.isfinite(rv_prev) & (rv_prev > 0.0)
            prev15 = float(rv_prev[rv_prev_ok].sum(dtype=np.float64)) if rv_prev_ok.any() else 0.0
        else:
            prev15 = 0.0

        accel = float(np.clip(rec15 / prev15 - 1.0, -1.0, 3.0)) if prev15 > 0.0 else 0.0
        self.market_water_accel[t] = accel

        m_val = int(MINUTES[t]) if 0 <= t < len(MINUTES) else 570
        hhmm_int = (m_val // 60) * 100 + (m_val % 60)
        u_frac = max(0.04, intraday_cum_vol_fraction(hhmm_int))
        lin_frac = max(0.04, min(1.0, float(t + 1) / float(max(1, len(MINUTES)))))
        prev_full_vol = self._prev_market_full_vol()
        if prev_full_vol > 0.0 and cum_v_t > 0.0:
            vr = (cum_v_t / lin_frac) / prev_full_vol
            nvr = (cum_v_t / u_frac) / prev_full_vol
            self.market_water_vr[t] = float(vr)
            self.market_water_norm_vr[t] = float(nvr)
        else:
            nvr = float('nan')
            self.market_water_vr[t] = np.nan
            self.market_water_norm_vr[t] = np.nan

        up_r = float(self.market_up_ratio[t]) if np.isfinite(self.market_up_ratio[t]) else float('nan')
        if not np.isfinite(up_r) and day_valid.any():
            up_r = float((day_chg[day_valid] > 0.0).mean() * 100.0)
        eff_nvr = nvr if np.isfinite(nvr) else 1.0
        if not np.isfinite(up_r):
            phase = TIDE_WAVE_CHOP
        elif up_r >= 55.0 and eff_nvr >= 1.0:
            phase = TIDE_WAVE_FLOOD_STRONG
        elif up_r >= 55.0 and eff_nvr < 1.0:
            phase = TIDE_WAVE_DRY_FLOOD
        elif up_r < 35.0 and eff_nvr >= 1.0:
            phase = TIDE_WAVE_PANIC_EBB
        elif up_r < 42.0 and (eff_nvr < 1.0 or accel < -0.05):
            phase = TIDE_WAVE_DRY_EBB_TAIL
        else:
            phase = TIDE_WAVE_CHOP
        self.market_wave_phase[t] = np.uint8(WAVE_PHASE_TO_INT.get(phase, 0))

    def _market_water_summary(self, slot: int) -> Dict[str, Any]:
        if slot < 0 or slot >= len(MINUTES):
            return {}
        from ats.fusion.tide_water_and_race import (
            INT_TO_WAVE_PHASE,
            TIDE_WAVE_LABELS,
            WAVE_SHORT_LABELS,
        )
        wp = int(self.market_wave_phase[slot])
        phase_key = INT_TO_WAVE_PHASE.get(wp, 'CHOP_ROTATION')
        cv = float(self.market_cum_vol[slot])
        vr = float(self.market_water_vr[slot])
        nvr = float(self.market_water_norm_vr[slot])
        acc = float(self.market_water_accel[slot])
        up_r = float(self.market_up_ratio[slot])
        avg_p = float(self.market_avg_pct[slot])
        return {
            'slot': int(slot),
            'wave_phase': phase_key,
            'wave_code': wp,
            'wave_label': TIDE_WAVE_LABELS.get(phase_key, '〰️震荡轮动'),
            'wave_short': WAVE_SHORT_LABELS.get(wp, '震荡轮动'),
            'mkt_cum_vol': cv if np.isfinite(cv) else 0.0,
            'mkt_water_vr': round(vr, 3) if np.isfinite(vr) else None,
            'mkt_water_norm_vr': round(nvr, 3) if np.isfinite(nvr) else None,
            'mkt_water_accel': round(acc, 3) if np.isfinite(acc) else 0.0,
            'mkt_up_ratio': round(up_r, 2) if np.isfinite(up_r) else None,
            'mkt_avg_pct': round(avg_p, 3) if np.isfinite(avg_p) else None,
        }

    def _heavy_source_map(self) -> Dict[str, np.ndarray]:
        mats: Dict[str, np.ndarray] = {
            'strength': self.strength,
            'cum_strength': self.cum_strength,
            'day_pct_stock': self.day_pct_stock,
            'vwap_bias_stock': self.vwap_bias_stock,
            'open_low_stock': self.open_low_stock,
            'stock_vol_ratio': self.stock_vol_ratio,
            'stock_anomaly': self.stock_anomaly,
            'stock_anomaly_flags': self.stock_anomaly_flags,
            'stock_obv_strong': self.stock_obv_strong,
            'stock_close_pos': self.stock_close_pos,
            'prices': self.prices,
            'volumes': self.volumes,
            'amounts': self.amounts,
        }
        for key, value in vars(self.structure).items():
            if not key.startswith('_'):
                mats[key] = value
        return mats

    def snapshot(self, include_heavy: bool = True, *, reuse_buffers: bool = False):
        # 轻量矩阵每次安全拷贝；只读大矩阵按 version 复用只读副本。
        # reuse_buffers=True（实盘单消费者 UI 专用）：结合 _SnapshotLease 弱引用租约使用 2 槽乒乓缓冲；
        # 若两槽均仍被外部旧快照引用，自动降级新建独立只读副本，绝不原地覆写仍在读取中的旧快照。
        lease: Optional[_SnapshotLease] = None
        if include_heavy and reuse_buffers:
            src_map = self._heavy_source_map()
            chosen: Optional[int] = None
            for cand in (self._pp_idx ^ 1, self._pp_idx):
                _, lease_ref = self._pp_bufs[cand]
                if lease_ref is None or lease_ref() is None:
                    chosen = cand
                    break
            if chosen is not None:
                buf, _ = self._pp_bufs[chosen]
                if buf is None:
                    buf = {k: v.copy() for k, v in src_map.items()}
                    for arr in buf.values():
                        arr.setflags(write=False)
                    self._pp_dirty[chosen].clear()
                else:
                    dirty_rows = sorted(self._pp_dirty[chosen])
                    if dirty_rows:
                        rows_arr = np.asarray(dirty_rows, dtype=np.int64)
                        for k, src in src_map.items():
                            dst = buf[k]
                            dst.setflags(write=True)
                            dst[rows_arr] = src[rows_arr]
                            dst.setflags(write=False)
                        self._pp_dirty[chosen].clear()
                lease = _SnapshotLease()
                self._pp_bufs[chosen] = (buf, weakref.ref(lease))
                self._pp_idx = chosen
                heavy = buf
            else:
                heavy = {k: v.copy() for k, v in src_map.items()}
                for arr in heavy.values():
                    arr.setflags(write=False)
        elif include_heavy:
            if self._cached_heavy_mats is None or self._cached_snap_version != self.version:
                mats = {
                    **self.structure.snapshot(),
                    'strength': self.strength.copy(),
                    'cum_strength': self.cum_strength.copy(),
                    'day_pct_stock': self.day_pct_stock.copy(),
                    'vwap_bias_stock': self.vwap_bias_stock.copy(),
                    'open_low_stock': self.open_low_stock.copy(),
                    'stock_vol_ratio': self.stock_vol_ratio.copy(),
                    'stock_anomaly': self.stock_anomaly.copy(),
                    'stock_anomaly_flags': self.stock_anomaly_flags.copy(),
                    'stock_obv_strong': self.stock_obv_strong.copy(),
                    'stock_close_pos': self.stock_close_pos.copy(),
                    'prices': self.prices.copy(),
                    'volumes': self.volumes.copy(),
                    'amounts': self.amounts.copy(),
                }
                for arr in mats.values():
                    arr.setflags(write=False)
                self._cached_heavy_mats = mats
                self._cached_snap_version = self.version
            heavy = self._cached_heavy_mats
        else:
            heavy = {}
        return dict(
            day=self.day,
            roster=self.roster,
            sector_source=(f'通达信概念 {self.tdx_captured_at} 采集（服务端生效日期未确认）；'
                           f'超限板块不采用截断名单，其他参考源为竞价快照 {self.roster}'
                           if self.tdx_captured_at else f'竞价快照概念名册 {self.roster}'),
            industry_source='当前宽表行业（历史版本未确认）' if 'industry' in self.sector_kinds else '行业分类不可用',
            sector_change_basis='有效成分股等权平均',
            sector_sources=self.sector_sources,
            tdx_captured_at=self.tdx_captured_at,
            tdx_capped=self.tdx_capped,
            tdx_enabled=getattr(self, 'tdx_enabled', False),
            sectors=self.sectors,
            sector_kinds=self.sector_kinds,
            groups=self.groups,
            stock_ids=self.stock_ids,
            sector_ids=self.sector_ids,
            codes=self.codes,
            names=self.names,
            sizes=self.sizes,
            latest=self.latest,
            last_quote=self.last_quote,
            last_live_quote=self.last_live_quote,
            last_calc_min_slot=self._last_calc_min_slot,
            dirty_history=tuple(self._version_dirty_history),
            auction_quote=self.auction_quote,
            live=self.live_count,
            start=self.start,
            version=self.version,
            day_peak=self.day_peak,
            heat_smooth_peak=self.heat_smooth_peak,
            cum_peak=self.cum_peak,
            flow_peak=self.flow_peak,
            vwap_peak=self.vwap_peak,
            tide_peak=self.tide_peak,
            lift_peak=self.lift_peak,
            prev_high=self.prev_high.copy(),
            vwap_3d=self.vwap_3d.copy(),
            vwap_5d=self.vwap_5d.copy(),
            day_open=self.day_open.copy(),
            prev_tail_vr=self.prev_tail_vr.copy(),
            prev_tail_shrink_ratio=self.prev_tail_shrink_ratio.copy(),
            market_valid=self.market_valid.copy(),
            market_up_ratio=self.market_up_ratio.copy(),
            market_avg_pct=self.market_avg_pct.copy(),
            market_cum_vol=self.market_cum_vol.copy(),
            market_water_vr=self.market_water_vr.copy(),
            market_water_norm_vr=self.market_water_norm_vr.copy(),
            market_water_accel=self.market_water_accel.copy(),
            market_wave_phase=self.market_wave_phase.copy(),
            market_water_summary=self._market_water_summary(self.latest),
            heat=self.heat.copy(),
            heat_smooth=self.heat_smooth.copy(),
            cum_heat=self.cum_heat.copy(),
            day_pct=self.day_pct.copy(),
            tide_level=self.tide_level.copy(),
            vwap_bias=self.vwap_bias.copy(),
            above_vwap_ratio=self.above_vwap_ratio.copy(),
            above_multi_vwap=self.above_multi_vwap.copy(),
            open_low_ratio=self.open_low_ratio.copy(),
            sector_anomaly=self.sector_anomaly.copy(),
            lift=self.lift.copy(),
            vol_ratio=self.vol_ratio.copy(),
            breadth=self.breadth.copy(),
            accel=self.accel.copy(),
            flow=self.flow.copy(),
            sustain=self.sustain.copy(),
            count=self.count.copy(),
            _lease=lease,
            strength=heavy.get('strength'),
            cum_strength=heavy.get('cum_strength'),
            day_pct_stock=heavy.get('day_pct_stock'),
            vwap_bias_stock=heavy.get('vwap_bias_stock'),
            open_low_stock=heavy.get('open_low_stock'),
            stock_vol_ratio=heavy.get('stock_vol_ratio'),
            stock_anomaly=heavy.get('stock_anomaly'),
            stock_anomaly_flags=heavy.get('stock_anomaly_flags'),
            stock_obv_strong=heavy.get('stock_obv_strong'),
            stock_close_pos=heavy.get('stock_close_pos'),
            prices=heavy.get('prices'),
            volumes=heavy.get('volumes'),
            amounts=heavy.get('amounts'),
            minutes=MINUTES,
            **{key: heavy.get(key) for key in (
                'stock_score', 'stock_first', 'stock_phase', 'stock_support', 'stock_trigger',
                'stock_drawdown', 'stock_setup_vwap', 'stock_wave',
                'sector_score', 'sector_first', 'sector_phase', 'sector_peers',
                'stock_structure', 'stock_timing', 'stock_tier',
                'sector_structure', 'sector_timing', 'sector_tier',
                'sector_lead', 'sector_follow',
            )},
        )


def _extract_live_prices(frame: Any) -> Optional[np.ndarray]:
    """逐行提取有效当日实时价：优先 ('trade', 'now', 'close', 'price')，缺失/为0时回退 ('buy', 'b1', 'b1_p', 'open')。

    严禁回退到昨收列（llastp / last_close / lastp1d / pre_close），防止把昨收伪装为今日实时价。
    """
    candidates = ('trade', 'now', 'close', 'price', 'buy', 'b1', 'b1_p', 'open')
    present = [c for c in candidates if c in frame]
    if not present:
        return None
    n = len(frame)
    out = np.full(n, np.nan, dtype=np.float64)
    for col in present:
        arr = pd.to_numeric(frame[col], errors='coerce').to_numpy(dtype=np.float64)
        missing = ~(np.isfinite(out) & (out > 0.0))
        fill = missing & np.isfinite(arr) & (arr > 0.0)
        if fill.any():
            out[fill] = arr[fill]
        if np.all(np.isfinite(out) & (out > 0.0)):
            break
    return out


def _frame_trade_dates(frame):
    """纯时分秒只采用逐股日期或来源声明的日期。

    契约：若 attrs 显式包含 '_ipc_quote_trade_date' 且为 None，说明 IPC 包未声明真实行情日期
    （attrs['trade_date'] 仅是接收日期），此时严禁回退到 attrs['trade_date'] 以防昨日纯时钟被误标今日。
    """
    attrs = frame.attrs
    if '_ipc_quote_trade_date' in attrs:
        raw_pkt = str(attrs.get('_ipc_quote_trade_date') or '').strip()[:10]
    else:
        raw_pkt = str(attrs.get('trade_date') or '').strip()[:10]
    packet_date = raw_pkt if re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_pkt) else ''
    dates = None
    for col in ('trade_date', 'dt'):
        if col in frame:
            values = frame[col].astype(str).str.strip().str[:10]
            values = values.where(values.str.fullmatch(r'\d{4}-\d{2}-\d{2}'))
            dates = values if dates is None else dates.fillna(values)
            if not dates.hasnans:
                return dates
    return packet_date if dates is None else dates.fillna(packet_date)


def _extract_frame_subset(frame: Any) -> Any:
    if frame is None or getattr(frame, 'empty', True):
        return None
    if isinstance(frame, _LiveQuoteBatch):
        return frame
    cols = [
        c
        for c in (
            'ticktime', 'trade', 'now', 'close', 'price', 'buy', 'b1', 'b1_p',
            'open', 'low', 'high',
            'volume', 'vol', 'vol_ratio', 'amount', 'amount_yuan', 'trade_date', 'dt',
            'last_close', 'lastp1d', 'llastp', 'pre_close',
        )
        if c in frame.columns
    ]
    if 'ticktime' not in cols:
        return None
    sub = frame[cols].copy()
    sub.attrs = dict(getattr(frame, 'attrs', {}) or {})
    return sub


def _extract_cache_days(cache: Dict[str, np.ndarray]) -> Tuple[str, ...]:
    """均匀跨步抽样最多 128 只非空股提取交易日集合，避免前 32 股停牌漏判最新交易日。"""
    if not cache:
        return ()
    values = [arr for arr in cache.values() if arr is not None and len(arr) > 0]
    if not values:
        return ()
    n = len(values)
    max_sample = 128
    if n <= max_sample:
        sampled = values
    else:
        step = max(1, n // max_sample)
        picked_idx = list(range(0, n, step))[:max_sample]
        if (n - 1) not in picked_idx:
            picked_idx.append(n - 1)
        sampled = [values[i] for i in picked_idx]
    dates: set = set()
    seen_tails: set = set()
    for arr in sampled:
        if len(arr) <= 1:
            continue
        tail_day = (int(arr['time'][-1]) + 28800) // 86400
        dates.add(tail_day)
        if tail_day not in seen_tails or len(dates) < 2:
            seen_tails.add(tail_day)
            dates.update(np.unique((arr['time'].astype(np.int64) + 28800) // 86400).tolist())
    if not dates:
        for arr in values:
            dates.update(np.unique((arr['time'].astype(np.int64) + 28800) // 86400).tolist())
    return tuple((date(1970, 1, 1) + timedelta(days=d)).isoformat() for d in sorted(dates, reverse=True))


def _frame_has_today(frame: Any, today: str, now: float) -> bool:
    # 与入槽共用解析规则：完整 ticktime 自带日期，纯时分秒才需要逐股/整包日期。
    if frame is None or getattr(frame, 'empty', True):
        return False
    if isinstance(frame, _LiveQuoteBatch):
        ticks, dates, price = frame.ticktime, frame.trade_date, frame.price
    else:
        if 'ticktime' not in frame:
            return False
        ticks = frame['ticktime']
        dates = _frame_trade_dates(frame)
        price = _extract_live_prices(frame)
        if price is None:
            return False
    start = day_bounds(today)[0]
    secs = TideDay._parse_tick_seconds(ticks, today, start, trade_dates=dates)
    _, trading_slot = _slots_from_minutes(secs // 60)
    auction = (secs >= AUCTION_FINAL_START) & (secs < CONTINUOUS_OPEN)
    return bool(np.any((trading_slot | auction) & (secs + start <= now) & np.isfinite(price) & (price > 0)))


class TideSource:
    """一个窗口一个工作者。文件版本与行情版本各自去重，支持内存缓存直连与盘中免重建。"""

    def __init__(
        self,
        root=None,
        cache_path=None,
        include_industry: bool = True,
        include_signals: bool = True,
        memory_cache_provider: Optional[Callable[[], Dict[str, np.ndarray]]] = None,
        reuse_snapshot_buffers: bool = False,
        enable_tdx: bool = False,
        max_cached_days: int = 2,
    ):
        self.root = root
        self.path = cache_path
        self.include_industry = bool(include_industry)
        self.include_signals = bool(include_signals)
        self.memory_cache_provider = memory_cache_provider
        self.reuse_snapshot_buffers = bool(reuse_snapshot_buffers)
        self.enable_tdx = bool(enable_tdx)
        self.max_cached_days = max(1, int(max_cached_days))
        self.signature = self.model = self.last_frame = None
        self.cache = {}
        self.days = ()
        self.cache_error = ''
        self._mem_cache_sig: Optional[Tuple[int, int]] = None
        self._industry_map: Optional[Dict[str, str]] = None
        self._industry_day: Optional[str] = None
        self._signals = TideSignalSource()
        self._live_frames_by_day: Dict[str, List[Tuple[Any, float]]] = {}
        self._day_models: Dict[str, TideDay] = {}

    def release_memory(self) -> None:
        """关闭窗口时释放大矩阵与缓存引用，下次打开自动重新加载。"""
        self.cache = {}
        self.cache_error = ''
        self.signature = None
        self._mem_cache_sig = None
        self._industry_map = None
        self._industry_day = None
        self.model = None
        self.last_frame = None
        self._signals = TideSignalSource()
        self._live_frames_by_day.clear()
        self._day_models.clear()

    def prune_day_models(self, keep_day: Optional[str] = None) -> int:
        """裁剪历史日 TideDay 模型，仅保留当前活跃日以释放多日回放占用的内存。"""
        target = keep_day or (self.model.day if self.model is not None else None)
        if not self._day_models:
            return 0
        removed = 0
        for d in list(self._day_models.keys()):
            if target is not None and d == target:
                continue
            self._day_models.pop(d, None)
            removed += 1
        return removed

    def _get_industry_map(self, day: Optional[str] = None) -> Dict[str, str]:
        if not self.include_industry:
            return {}
        if self._industry_map is None or (day is not None and day != self._industry_day):
            self._industry_map = read_industry_map()
            self._industry_day = day
        return self._industry_map

    def _remember_live_frame(self, day: str, frame: Any, now: float) -> None:
        sub = _extract_frame_subset(frame)
        if sub is None:
            return
        buf = self._live_frames_by_day.setdefault(day, [])
        buf.append((sub, float(now)))
        if len(buf) > 4:
            del buf[:-4]
        keep_days = max(int(getattr(self, 'max_cached_days', 2)), 2)
        if len(self._live_frames_by_day) > keep_days:
            for old_day in sorted(self._live_frames_by_day.keys())[:-keep_days]:
                self._live_frames_by_day.pop(old_day, None)

    def refresh(self, requested, frame=None, force_snapshot: bool = False, *, now_ts=None, publish=True):
        now = time.time() if now_ts is None else float(now_ts)
        today = time.strftime('%Y-%m-%d', time.localtime(now))
        try:
            from JohnsonUtil import commonTips as cct

            today_is_trade_day = bool(cct.get_day_istrade_date(today))
            latest_trade_day = today if today_is_trade_day else cct.get_last_trade_date(today)
            if hasattr(latest_trade_day, 'strftime'):
                latest_trade_day = latest_trade_day.strftime('%Y-%m-%d')
            latest_trade_day = str(latest_trade_day).strip()[:10]
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', latest_trade_day) or not cct.get_day_istrade_date(latest_trade_day):
                raise ValueError(f'无效的系统最近交易日: {latest_trade_day!r}')
        except Exception as exc:
            raise RuntimeError(f'系统交易日历判定失败: {exc}') from exc

        previous_cache_error = self.cache_error
        using_mem = False
        if self.memory_cache_provider is not None:
            # TK 同进程内存直连：持续检测轻量增长签名；缓存增长时触发增量补洞，绝不重建已有日模型
            mem_cache = self.memory_cache_provider() or {}
            mem_sig = _cache_growth_sig(mem_cache)
            if mem_cache and (
                self.model is None
                or not self.cache
                or mem_sig != self._mem_cache_sig
                or (requested and self.model.day != requested)
                or (not requested and self.model.day != latest_trade_day and today not in self._live_frames_by_day)
            ):
                self.cache = mem_cache
                self.days = _extract_cache_days(mem_cache)
                self._mem_cache_sig = mem_sig
                self.signature = ('memory', mem_sig)
                using_mem = True
        if not using_mem and self.memory_cache_provider is None:
            path = self.path or default_cache_path()
            self.cache_error = ''
            try:
                if path:
                    stat = Path(path).stat()
                    signature = (path, stat.st_size, stat.st_mtime_ns, stat.st_ino)
                    if signature != self.signature:
                        cache = load_minute_cache(path)
                        if cache and all(arr.ndim == 1 and {'time', 'close'}.issubset(arr.dtype.names or ())
                                         for arr in cache.values()):
                            days = _extract_cache_days(cache)
                            self.cache = cache
                            self.days = days
                            self.signature = signature
                        else:
                            self.cache_error = '分钟缓存暂不可读'
                elif self.signature is not None:
                    self.cache_error = '分钟缓存暂不可用'
            except FileNotFoundError:
                if self.signature is not None:
                    self.cache_error = '分钟缓存暂不可用'
            except (OSError, TypeError, ValueError, OverflowError):
                self.cache_error = '分钟缓存暂不可读'

        dates = tuple(
            day for day in self.days
            if day <= latest_trade_day and cct.get_day_istrade_date(day)
        )
        has_live_frame = frame is not None and not getattr(frame, 'empty', True) and (isinstance(frame, _LiveQuoteBatch) or 'ticktime' in frame)
        has_today_quote = today_is_trade_day and has_live_frame and _frame_has_today(frame, today, now)
        keep_today = (
            today_is_trade_day
            and today not in dates
            and (
                has_today_quote
                or (self.model is not None and self.model.day == today)
                or (today in self._live_frames_by_day)
            )
        )
        if keep_today:
            dates = (today, *dates)
        if has_today_quote:
            self._remember_live_frame(today, frame, now)

        day = requested if requested in dates else (dates[0] if dates else latest_trade_day)
        app_root = self.root or get_app_root()
        if self.enable_tdx:
            from ats.fusion.tdx_sector_roster import schedule_refresh
            schedule_refresh(app_root)
        # 实盘/历史免重建保护：同日缓存更新时保留当前 TideDay 内存态与精准 raw_amt，仅增量补洞或补齐 :59 完整 bar
        switched_cached = False
        if self.model is not None and day == self.model.day:
            new = False
        elif day in self._day_models:
            self.model = self._day_models.pop(day)
            self._day_models[day] = self.model
            self.last_frame = None
            new = False
            switched_cached = True
        else:
            new = True

        if new:
            members, roster, prev_anchors = read_roster_and_anchors(app_root, day)
            tdx_roster = None
            if self.enable_tdx:
                from ats.fusion.tdx_sector_roster import load_prior_roster
                tdx_roster = load_prior_roster(app_root, day)
                if tdx_roster:
                    members = dict(members)
                    for group in tdx_roster['groups'].values():
                        for code in group:
                            if code not in members:
                                members[code] = (code, '')
            self.model = TideDay(
                day,
                members,
                roster,
                industry_map=self._get_industry_map(day),
                prev_anchors=prev_anchors,
                tdx_roster=tdx_roster,
            )
            self.model.tdx_enabled = self.enable_tdx
            self.last_frame = None
        model = self.model
        self._day_models[day] = model
        while len(self._day_models) > self.max_cached_days:
            oldest_day = next(iter(self._day_models))
            if oldest_day == day:
                break
            self._day_models.pop(oldest_day, None)
        if self.cache and model._cache_signature != self.signature:
            model.import_cache(self.cache, gap_fill_only=not new)
            model._cache_signature = self.signature
        last_live_quote = model.last_live_quote
        auction_quote = model.auction_quote
        if new or switched_cached:
            for hist_frame, hist_now in self._live_frames_by_day.get(day, ()):
                model.import_frame(hist_frame, hist_now)
        if day == today:
            if frame is not None:
                model.import_frame(frame, now)
                self.last_frame = frame
            else:
                model._seed_slot0_from_auction(now)
        changed = model.calculate()
        if not publish:
            return dates, None
        prior_signals = self._signals.events
        try:
            signals = (self._signals.read(self.root or get_app_root(), day, model.start + 86400)
                       if self.include_signals else {})
        except OSError as exc:
            warnings.warn(f'潮汐信号分片暂不可读 {day}: {exc}', RuntimeWarning)
            signals = prior_signals if self._signals.day == day else {}
        if (new or switched_cached or changed or force_snapshot or signals is not prior_signals
                or last_live_quote != model.last_live_quote or auction_quote != model.auction_quote
                or previous_cache_error != self.cache_error):
            snapshot = model.snapshot(reuse_buffers=self.reuse_snapshot_buffers)
            snapshot['signals'] = signals
            snapshot['cache_error'] = self.cache_error
            observed = model.stamps[:max(0, model.latest + 1)] >= 0
            snapshot['sample_minutes'] = int(np.count_nonzero(observed.any(axis=1)))
            snapshot['sample_stocks'] = int(np.count_nonzero(observed.any(axis=0)))
            snapshot['sample_total'] = len(model.codes)
            return dates, snapshot
        return dates, None

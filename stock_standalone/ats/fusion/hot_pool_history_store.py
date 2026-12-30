# -*- coding: utf-8 -*-
"""Cold/hot tiered columnar NumPy store for HotPoolState.observation_history.

Closed historical days (`trade_date < current_trade_date`) live in compact
contiguous NumPy arrays + deduplicated string vocabularies + zlib-compressed
sparse residual chunks (`changes`, `signals`, rare extra keys). Today's active
rows and any code mutated via `setdefault`/`__setitem__` live in `_hot`.

Read-only lookups (`get`, `__getitem__`) materialize a stock's list on demand
WITHOUT promoting it to `_hot`, keeping 90%+ of the market resident in ~10-20 MB.
"""
from __future__ import annotations

import hashlib
import json
import marshal
import math
import pickle
import threading
import zlib
from collections import OrderedDict
from collections.abc import Mapping, MutableMapping
from typing import Any, Dict, Iterator, List, Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Column schema definitions
# ---------------------------------------------------------------------------
_F64_KEYS = ("first_ts", "last_ts", "first_qualified_ts", "open_low_close_ts")
_F32_KEYS = (
    "peak_score",
    "last_price",
    "score",
    "observed_peak_price",
    "observed_max_drawdown_pct",
)
_STR_KEYS = ("trade_date", "stage", "source", "seat")
_BOOL_KEYS = (
    "qualified",
    "listed",
    "tracking_reserve",
    "open_low_intraday_confirmed",
    "open_low_latest_held",
    "open_low_verified",
    "open_low_proxy",
)
# open_low_close_held is tri-state: None / False / True
_TRI_KEY = "open_low_close_held"

# Flattened scalar keys from nested `strength` dict
_S_F32_KEYS = (
    "score",
    "hold_days",
    "cost_lift_pct",
    "historical_strength_pct",
    "vwap_bias_pct",
    "vwap_extension_penalty",
    "breakout_level",
    "ref_10v",
)
_S_STR_KEYS = ("stage", "reason")
_S_BOOL_KEYS = (
    "qualified",
    "cost_aligned",
    "vwap_supported",
    "open_approx_low",
    "real_vwap_supported",
    "open_low_vwap_confirmed",
    "open_low_verified",
    "open_low_proxy",
)

_ALL_TOP_HANDLED = (
    set(_F64_KEYS)
    | set(_F32_KEYS)
    | set(_STR_KEYS)
    | set(_BOOL_KEYS)
    | {_TRI_KEY, "supported_bars", "sources", "open_low_by_quality", "strength"}
)
_ALL_STRENGTH_HANDLED = set(_S_F32_KEYS) | set(_S_STR_KEYS) | set(_S_BOOL_KEYS)

# Bit masks inside `present_mask` (uint32) and `flags` (uint32)
# bools: 0..6 top-level bools, 7..14 strength bools, 15..16 tri-state present/value, 17 strength dict present
_TRI_PRESENT_BIT = 1 << 15
_TRI_TRUE_BIT = 1 << 16
_STRENGTH_PRESENT_BIT = 1 << 17
_CHUNK_SIZE = 128
_CHUNK_CACHE_MAX = 4
_FROZEN_CACHE_MAX = 6144


class _StrVocab:
    """Append-only deduplicated string table; index 0 is reserved for ABSENT."""

    __slots__ = ("_items", "_lookup")

    def __init__(self):
        self._items: List[str] = [""]
        self._lookup: Dict[str, int] = {}

    def intern(self, val: Optional[str]) -> int:
        if val is None:
            return 0
        s = val if isinstance(val, str) else str(val)
        idx = self._lookup.get(s)
        if idx is None:
            idx = len(self._items)
            self._items.append(s)
            self._lookup[s] = idx
        return idx

    def freeze(self) -> Tuple[str, ...]:
        return tuple(self._items)


def _safe_float(v: Any) -> float:
    try:
        fv = float(v)
        return fv
    except (TypeError, ValueError):
        return float("nan")


def _encode_chunks(residuals_by_code: List[List[Optional[dict]]]) -> Tuple[bytes, ...]:
    chunks = []
    n = len(residuals_by_code)
    for start in range(0, n, _CHUNK_SIZE):
        part = residuals_by_code[start : start + _CHUNK_SIZE]
        if any(any(x is not None for x in rows) for rows in part):
            chunks.append(zlib.compress(pickle.dumps(part, protocol=4), level=1))
        else:
            chunks.append(b"")
    return tuple(chunks)


def _marshal_rows_safe(rows: List[dict]) -> Optional[Tuple[bytes, bytes]]:
    try:
        data = marshal.dumps(rows, 4)
        digest = hashlib.blake2b(data, digest_size=16).digest()
        return data, digest
    except (ValueError, TypeError):
        return None


class CompactObservationHistory(MutableMapping):
    """Memory-efficient cold/hot MutableMapping compatible with dict[str, list[dict]]."""

    def __init__(self):
        self._lock = threading.RLock()
        self._cold_day = ""
        self._codes: Tuple[str, ...] = ()
        self._code_to_idx: Dict[str, int] = {}
        self._offsets: np.ndarray = np.zeros(1, dtype=np.int32)
        self._n_rows: int = 0

        # Cold columnar arrays
        self._f64: Dict[str, np.ndarray] = {}
        self._f32: Dict[str, np.ndarray] = {}
        self._s_f32: Dict[str, np.ndarray] = {}
        self._supported_bars: np.ndarray = np.empty(0, dtype=np.int16)
        self._flags: np.ndarray = np.empty(0, dtype=np.uint32)
        self._present: np.ndarray = np.empty(0, dtype=np.uint32)
        self._str_idx: Dict[str, np.ndarray] = {}
        self._str_vocab: Dict[str, Tuple[str, ...]] = {}
        self._s_str_idx: Dict[str, np.ndarray] = {}
        self._s_str_vocab: Dict[str, Tuple[str, ...]] = {}
        self._sources_idx: np.ndarray = np.empty(0, dtype=np.uint32)
        self._sources_vocab: Tuple[str, ...] = ("",)
        self._ol_idx: np.ndarray = np.empty(0, dtype=np.uint32)
        self._ol_vocab: Tuple[str, ...] = ("",)
        self._chunks: Tuple[bytes, ...] = ()
        self._chunk_cache: OrderedDict[int, List[List[Optional[dict]]]] = OrderedDict()

        # Hot mutable tier & tombstones
        self._hot: Dict[str, List[dict]] = {}
        self._deleted: set[str] = set()

        # Cached marshal bytes for untouched cold stocks (used by _FrozenSnapshot)
        self._frozen_cache: OrderedDict[str, Tuple[bytes, bytes]] = OrderedDict()

    @classmethod
    def from_dict(
        cls,
        raw_oh: Mapping[str, List[dict]],
        current_trade_date: str = "",
    ) -> "CompactObservationHistory":
        """Build a cold/hot CompactObservationHistory from a plain mapping.

        Codes whose rows are ALL strictly older than `current_trade_date` stay
        entirely in the compact cold columnar tier. Codes with any active/today
        row (`trade_date >= current_trade_date`) stay in `_hot` so intraday
        mutations avoid promoting the cold market.
        """
        inst = cls()
        cur_day = str(current_trade_date or "")[:10]
        inst._cold_day = cur_day
        if not raw_oh:
            return inst

        cold_items: List[Tuple[str, List[dict]]] = []
        hot_map: Dict[str, List[dict]] = {}

        for code, rows in raw_oh.items():
            if not rows:
                continue
            c_str = str(code)
            has_hot = (not cur_day) or any(
                not isinstance(r, dict) or str(r.get("trade_date") or "")[:10] >= cur_day
                for r in rows
            )
            if has_hot:
                hot_map[c_str] = list(rows)
            else:
                cold_items.append((c_str, list(rows)))

        inst._hot = hot_map
        if not cold_items:
            return inst

        cold_items.sort(key=lambda item: item[0])
        codes = tuple(c for c, _ in cold_items)
        inst._codes = codes
        inst._code_to_idx = {c: i for i, c in enumerate(codes)}

        offsets = np.zeros(len(cold_items) + 1, dtype=np.int32)
        total = 0
        for i, (_, rows) in enumerate(cold_items):
            total += len(rows)
            offsets[i + 1] = total
        inst._offsets = offsets
        inst._n_rows = total

        f64_cols = {k: np.full(total, np.nan, dtype=np.float64) for k in _F64_KEYS}
        f32_cols = {k: np.full(total, np.nan, dtype=np.float32) for k in _F32_KEYS}
        s_f32_cols = {k: np.full(total, np.nan, dtype=np.float32) for k in _S_F32_KEYS}
        supported_bars = np.full(total, -1, dtype=np.int16)
        flags = np.zeros(total, dtype=np.uint32)
        present = np.zeros(total, dtype=np.uint32)

        str_vocabs = {k: _StrVocab() for k in _STR_KEYS}
        str_raw = {k: np.zeros(total, dtype=np.uint32) for k in _STR_KEYS}
        s_str_vocabs = {k: _StrVocab() for k in _S_STR_KEYS}
        s_str_raw = {k: np.zeros(total, dtype=np.uint32) for k in _S_STR_KEYS}
        sources_vocab = _StrVocab()
        sources_idx = np.zeros(total, dtype=np.uint32)
        ol_vocab = _StrVocab()
        ol_idx = np.zeros(total, dtype=np.uint32)

        residuals_by_code: List[List[Optional[dict]]] = []
        r_idx = 0
        for _, rows in cold_items:
            code_res: List[Optional[dict]] = []
            for row in rows:
                extra: Optional[dict] = None
                for k in _F64_KEYS:
                    if k in row:
                        v = row[k]
                        if v is not None:
                            f64_cols[k][r_idx] = _safe_float(v)
                for k in _F32_KEYS:
                    if k in row:
                        v = row[k]
                        if v is not None:
                            f32_cols[k][r_idx] = _safe_float(v)
                for k in _STR_KEYS:
                    if k in row and row[k] is not None:
                        str_raw[k][r_idx] = str_vocabs[k].intern(row[k])
                if "supported_bars" in row and row["supported_bars"] is not None:
                    try:
                        sb = int(row["supported_bars"])
                        supported_bars[r_idx] = max(0, min(32767, sb))
                    except (TypeError, ValueError):
                        pass

                p_mask = 0
                f_mask = 0
                for b_i, k in enumerate(_BOOL_KEYS):
                    if k in row:
                        bit = 1 << b_i
                        p_mask |= bit
                        if row[k]:
                            f_mask |= bit
                if _TRI_KEY in row:
                    p_mask |= _TRI_PRESENT_BIT
                    tri_v = row[_TRI_KEY]
                    if tri_v is None:
                        pass  # present=1, val=0, distinguished via bit 18
                    elif tri_v is True:
                        f_mask |= _TRI_TRUE_BIT
                        f_mask |= _TRI_PRESENT_BIT
                    else:
                        f_mask |= _TRI_PRESENT_BIT

                if "sources" in row and row["sources"] is not None:
                    sources_idx[r_idx] = sources_vocab.intern(
                        json.dumps(row["sources"], ensure_ascii=False, separators=(",", ":"))
                    )
                if "open_low_by_quality" in row and row["open_low_by_quality"] is not None:
                    ol_idx[r_idx] = ol_vocab.intern(
                        json.dumps(row["open_low_by_quality"], ensure_ascii=False, separators=(",", ":"))
                    )

                strength = row.get("strength")
                if isinstance(strength, dict):
                    p_mask |= _STRENGTH_PRESENT_BIT
                    for k in _S_F32_KEYS:
                        if k in strength and strength[k] is not None:
                            s_f32_cols[k][r_idx] = _safe_float(strength[k])
                    for k in _S_STR_KEYS:
                        if k in strength and strength[k] is not None:
                            s_str_raw[k][r_idx] = s_str_vocabs[k].intern(strength[k])
                    for b_i, k in enumerate(_S_BOOL_KEYS):
                        if k in strength:
                            bit = 1 << (7 + b_i)
                            p_mask |= bit
                            if strength[k]:
                                f_mask |= bit
                    s_extra = {sk: sv for sk, sv in strength.items() if sk not in _ALL_STRENGTH_HANDLED}
                    if s_extra:
                        extra = extra or {}
                        extra["__s_extra__"] = s_extra

                for k, v in row.items():
                    if k not in _ALL_TOP_HANDLED:
                        extra = extra or {}
                        extra[k] = v

                present[r_idx] = p_mask
                flags[r_idx] = f_mask
                code_res.append(extra)
                r_idx += 1
            residuals_by_code.append(code_res)

        inst._f64 = f64_cols
        inst._f32 = f32_cols
        inst._s_f32 = s_f32_cols
        inst._supported_bars = supported_bars
        inst._flags = flags
        inst._present = present

        for k in _STR_KEYS:
            vocab = str_vocabs[k].freeze()
            dtype = np.uint8 if len(vocab) <= 255 else (np.uint16 if len(vocab) <= 65535 else np.uint32)
            inst._str_idx[k] = str_raw[k].astype(dtype, copy=False)
            inst._str_vocab[k] = vocab
        for k in _S_STR_KEYS:
            vocab = s_str_vocabs[k].freeze()
            dtype = np.uint8 if len(vocab) <= 255 else (np.uint16 if len(vocab) <= 65535 else np.uint32)
            inst._s_str_idx[k] = s_str_raw[k].astype(dtype, copy=False)
            inst._s_str_vocab[k] = vocab

        sv = sources_vocab.freeze()
        inst._sources_idx = sources_idx.astype(np.uint16 if len(sv) <= 65535 else np.uint32, copy=False)
        inst._sources_vocab = sv
        ov = ol_vocab.freeze()
        inst._ol_idx = ol_idx.astype(np.uint16 if len(ov) <= 65535 else np.uint32, copy=False)
        inst._ol_vocab = ov
        inst._chunks = _encode_chunks(residuals_by_code)
        return inst

    def _get_chunk(self, chunk_id: int) -> Optional[List[List[Optional[dict]]]]:
        if chunk_id < 0 or chunk_id >= len(self._chunks):
            return None
        blob = self._chunks[chunk_id]
        if not blob:
            return None
        cached = self._chunk_cache.get(chunk_id)
        if cached is not None:
            self._chunk_cache.move_to_end(chunk_id)
            return cached
        part = pickle.loads(zlib.decompress(blob))
        self._chunk_cache[chunk_id] = part
        while len(self._chunk_cache) > _CHUNK_CACHE_MAX:
            self._chunk_cache.popitem(last=False)
        return part

    def _materialize_cold(self, code: str) -> List[dict]:
        c_idx = self._code_to_idx[code]
        s_off = int(self._offsets[c_idx])
        e_off = int(self._offsets[c_idx + 1])
        chunk_id = c_idx // _CHUNK_SIZE
        in_chunk = c_idx % _CHUNK_SIZE
        chunk = self._get_chunk(chunk_id)
        code_res = chunk[in_chunk] if (chunk is not None and in_chunk < len(chunk)) else None

        rows: List[dict] = []
        for pos, r_idx in enumerate(range(s_off, e_off)):
            row: dict = {}
            for k in _STR_KEYS:
                vi = int(self._str_idx[k][r_idx])
                if vi > 0:
                    row[k] = self._str_vocab[k][vi]
            for k in _F64_KEYS:
                fv = float(self._f64[k][r_idx])
                if not math.isnan(fv):
                    row[k] = fv
            for k in _F32_KEYS:
                fv = float(self._f32[k][r_idx])
                if not math.isnan(fv):
                    row[k] = fv
            sb = int(self._supported_bars[r_idx])
            if sb >= 0:
                row["supported_bars"] = sb

            p_mask = int(self._present[r_idx])
            f_mask = int(self._flags[r_idx])
            for b_i, k in enumerate(_BOOL_KEYS):
                bit = 1 << b_i
                if p_mask & bit:
                    row[k] = bool(f_mask & bit)
            if p_mask & _TRI_PRESENT_BIT:
                if not (f_mask & _TRI_PRESENT_BIT):
                    row[_TRI_KEY] = None
                else:
                    row[_TRI_KEY] = bool(f_mask & _TRI_TRUE_BIT)

            si = int(self._sources_idx[r_idx])
            if si > 0:
                row["sources"] = json.loads(self._sources_vocab[si])
            oi = int(self._ol_idx[r_idx])
            if oi > 0:
                row["open_low_by_quality"] = json.loads(self._ol_vocab[oi])

            extra = code_res[pos] if (code_res is not None and pos < len(code_res)) else None
            if p_mask & _STRENGTH_PRESENT_BIT:
                s_dict: dict = {}
                for k in _S_STR_KEYS:
                    vi = int(self._s_str_idx[k][r_idx])
                    if vi > 0:
                        s_dict[k] = self._s_str_vocab[k][vi]
                for k in _S_F32_KEYS:
                    fv = float(self._s_f32[k][r_idx])
                    if not math.isnan(fv):
                        s_dict[k] = fv
                for b_i, k in enumerate(_S_BOOL_KEYS):
                    bit = 1 << (7 + b_i)
                    if p_mask & bit:
                        s_dict[k] = bool(f_mask & bit)
                if extra and "__s_extra__" in extra:
                    s_dict.update(extra["__s_extra__"])
                row["strength"] = s_dict

            if extra:
                for ek, ev in extra.items():
                    if ek != "__s_extra__":
                        row[ek] = ev
            rows.append(row)
        return rows

    # ------------------------------------------------------------------
    # MutableMapping interface
    # ------------------------------------------------------------------
    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        if key in self._hot:
            return True
        if key in self._deleted:
            return False
        return key in self._code_to_idx

    def __len__(self) -> int:
        with self._lock:
            cold_only = len(self._code_to_idx) - len(self._deleted)
            extra_hot = sum(1 for k in self._hot if k not in self._code_to_idx or k in self._deleted)
            return cold_only + extra_hot

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            keys = [c for c in self._codes if c not in self._deleted and c not in self._hot]
            keys.extend(self._hot.keys())
        return iter(keys)

    def __getitem__(self, key: str) -> List[dict]:
        with self._lock:
            if key in self._hot:
                return self._hot[key]
            if key in self._deleted or key not in self._code_to_idx:
                raise KeyError(key)
            return self._materialize_cold(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def setdefault(self, key: str, default: Any = None) -> List[dict]:
        with self._lock:
            if key in self._hot:
                return self._hot[key]
            if key not in self._deleted and key in self._code_to_idx:
                rows = self._materialize_cold(key)
            else:
                rows = [] if default is None else default
                self._deleted.discard(key)
            self._hot[key] = rows
            self._frozen_cache.pop(key, None)
            return rows

    def __setitem__(self, key: str, value: List[dict]) -> None:
        with self._lock:
            self._deleted.discard(key)
            self._hot[key] = value
            self._frozen_cache.pop(key, None)

    def __delitem__(self, key: str) -> None:
        with self._lock:
            in_hot = key in self._hot
            in_cold = key in self._code_to_idx and key not in self._deleted
            if not in_hot and not in_cold:
                raise KeyError(key)
            if in_hot:
                del self._hot[key]
            if key in self._code_to_idx:
                self._deleted.add(key)
            self._frozen_cache.pop(key, None)

    def to_plain_dict(self) -> Dict[str, List[dict]]:
        with self._lock:
            out: Dict[str, List[dict]] = {}
            for code in self._codes:
                if code in self._deleted or code in self._hot:
                    continue
                out[code] = self._materialize_cold(code)
            for code, rows in self._hot.items():
                out[code] = list(rows)
            return out

    def frozen_row_bytes(self, code: str) -> Optional[Tuple[bytes, bytes]]:
        """Return cached (marshal_bytes, blake2b_digest) for untouched cold codes."""
        with self._lock:
            if code in self._hot or code in self._deleted or code not in self._code_to_idx:
                return None
            hit = self._frozen_cache.get(code)
            if hit is not None:
                self._frozen_cache.move_to_end(code)
                return hit
            rows = self._materialize_cold(code)
            packed = _marshal_rows_safe(rows)
            if packed is None:
                return None
            self._frozen_cache[code] = packed
            while len(self._frozen_cache) > _FROZEN_CACHE_MAX:
                self._frozen_cache.popitem(last=False)
            return packed

    def __deepcopy__(self, memo):
        plain = self.to_plain_dict()
        import copy
        return copy.deepcopy(plain, memo)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CompactObservationHistory):
            return self.to_plain_dict() == other.to_plain_dict()
        if isinstance(other, Mapping):
            return self.to_plain_dict() == dict(other)
        return False

    @property
    def cold_code_count(self) -> int:
        with self._lock:
            return sum(1 for c in self._codes if c not in self._deleted and c not in self._hot)

    @property
    def hot_code_count(self) -> int:
        with self._lock:
            return len(self._hot)

    @property
    def buffer_nbytes(self) -> int:
        total = self._offsets.nbytes + self._supported_bars.nbytes + self._flags.nbytes + self._present.nbytes
        total += self._sources_idx.nbytes + self._ol_idx.nbytes
        for d in (self._f64, self._f32, self._s_f32, self._str_idx, self._s_str_idx):
            for arr in d.values():
                total += arr.nbytes
        total += sum(len(b) for b in self._chunks)
        return total

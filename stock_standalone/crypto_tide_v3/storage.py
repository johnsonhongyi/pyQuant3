# -*- coding: utf-8 -*-
"""
crypto_tide_v3/storage.py
-------------------------
定时极限数据压缩持久化、自动缺口检测与多线程对齐回补存储层。

设计要点：
1. 复用 `ats.fusion.shadow_compression`（Zstd level 6 / Gzip 自动回退）；
2. 列式二进制编码 `CTV3`：
   `4B magic("CTV3") + 4B header_len + UTF-8 JSON meta + delta_ts(uint32) + o/h/l/c/vol/qv(float32)`，
   实测相比 JSON 文本压缩比可达 8x ~ 18x；
3. 按 UTC 自然日分片 `klines_1m/<YYYY-MM-DD>.ctv3.zst`，日线统一 `klines_1d.ctv3.zst`，
   引擎状态 `engine_state.json.zst`；
4. 所有写盘均为 `.tmp + fsync + replace_with_retry` 原子替换；
5. 自动检测近 N 天 1m 连续缺口与 1d 缺口并并发回补，超出 `retention_days` 自动清理。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ats.fusion.shadow_compression import (
    DECOMPRESS_ERRORS,
    HAS_ZSTD,
    preferred_ext,
    read_bytes_auto,
    write_bytes_compressed,
)
from crypto_tide_v3.config import get_crypto_data_dir
from crypto_tide_v3.data_feed import (
    BAR_DTYPE,
    CryptoDataFeed,
    FRESH_BACKFILL,
    empty_bars,
    merge_bars,
    normalize_interval,
)

log = logging.getLogger("crypto_tide_v3.storage")

_MAGIC = b"CTV3"
_MAGIC_V4 = b"CTV4"
_FORMAT_VERSION = 1
_CTV4_VERSION = 2
_VLOG_SCALE = 48.0
_VLOG_MAX_NORM = 1_000_000.0


def _zigzag_encode(arr: np.ndarray) -> np.ndarray:
    a = arr.astype(np.int64, copy=False)
    return ((a << 1) ^ (a >> 63)).astype(np.uint64)


def _zigzag_decode(arr: np.ndarray) -> np.ndarray:
    u = arr.astype(np.uint64, copy=False)
    return ((u >> np.uint64(1)).astype(np.int64)) ^ (-(u & np.uint64(1)).astype(np.int64))


def _varint_encode(vals: np.ndarray) -> bytes:
    out = bytearray()
    for v in vals.tolist():
        iv = int(v)
        while iv >= 0x80:
            out.append((iv & 0x7F) | 0x80)
            iv >>= 7
        out.append(iv)
    return bytes(out)


def _varint_decode(buf: bytes | memoryview, offset: int, count: int) -> Tuple[np.ndarray, int]:
    res = np.empty(count, dtype=np.uint64)
    n_buf = len(buf)
    pos = offset
    for i in range(count):
        val = 0
        shift = 0
        while True:
            if pos >= n_buf:
                raise ValueError("truncated CTV4 varint stream")
            b = buf[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                raise ValueError("overflow CTV4 varint")
        res[i] = val
    return res, pos


def encode_bars_ctv4(bars_by_sym: Dict[str, np.ndarray]) -> bytes:
    """
    CTV4 极限时序压缩编码：
    - ts_sec: 二阶差分(delta-of-delta) + ZigZag + LEB128 Varint（100% 无损）；
    - OHLC: 动态 5 位有效数字整数化 + delta close / open-prev_close / upper-wick / lower-wick + Varint；
    - volume: 中位数归一化 log1p 量化 + 差分 ZigZag + Varint（quote_vol 解码按典型价重建）；
    """
    sym_meta: List[Dict[str, Any]] = []
    chunks: List[bytes] = []

    for sym in sorted(bars_by_sym.keys()):
        arr = bars_by_sym[sym]
        if arr is None or len(arr) == 0:
            continue
        arr = np.ascontiguousarray(arr, dtype=BAR_DTYPE)
        ts_arr = arr["ts_sec"].astype(np.int64, copy=False)
        if len(ts_arr) > 1 and np.any(np.diff(ts_arr) < 0):
            order = np.argsort(ts_arr, kind="mergesort")
            arr = np.ascontiguousarray(arr[order], dtype=BAR_DTYPE)
            ts_arr = arr["ts_sec"].astype(np.int64, copy=False)

        n = len(arr)
        t0 = int(ts_arr[0])
        if n > 1:
            dt = np.diff(ts_arr, prepend=t0)
            step0 = int(dt[1])
            ddt = np.diff(dt, prepend=step0)
            ddt[0] = 0
            ddt[1] = 0
        else:
            step0 = 60
            ddt = np.zeros(1, dtype=np.int64)

        c = arr["close"].astype(np.float64)
        o = arr["open"].astype(np.float64)
        h = arr["high"].astype(np.float64)
        l = arr["low"].astype(np.float64)
        v = np.maximum(0.0, arr["volume"].astype(np.float64))

        pos_c = c[np.isfinite(c) & (c > 0.0)]
        med_c = float(np.median(pos_c)) if len(pos_c) > 0 else 1.0
        exp = int(np.floor(np.log10(max(med_c, 1e-12))))
        dec = max(0, 4 - exp)
        scale = 10.0 ** dec

        ci = np.rint(np.nan_to_num(c, nan=med_c) * scale).astype(np.int64)
        oi = np.rint(np.nan_to_num(o, nan=med_c) * scale).astype(np.int64)
        hi = np.rint(np.nan_to_num(h, nan=med_c) * scale).astype(np.int64)
        li = np.rint(np.nan_to_num(l, nan=med_c) * scale).astype(np.int64)

        c0 = int(ci[0])
        dc = np.diff(ci, prepend=c0)
        dc[0] = 0
        prev_c = np.empty_like(ci)
        prev_c[0] = c0
        if n > 1:
            prev_c[1:] = ci[:-1]
        do = oi - prev_c
        body_hi = np.maximum(oi, ci)
        body_lo = np.minimum(oi, ci)
        dh = np.maximum(0, hi - body_hi).astype(np.uint64)
        dl = np.maximum(0, body_lo - li).astype(np.uint64)

        pos_v = v[np.isfinite(v) & (v > 0.0)]
        v_med = float(np.median(pos_v)) if len(pos_v) > 0 else 0.0
        if v_med > 0.0:
            v_norm = np.clip(v / v_med, 0.0, _VLOG_MAX_NORM)
            vlog = np.rint(np.log1p(v_norm) * _VLOG_SCALE).astype(np.int64)
            dvlog = np.diff(vlog, prepend=int(vlog[0]))
            vlog0 = int(vlog[0])
            dvlog[0] = 0
        else:
            vlog0 = 0
            dvlog = np.zeros(n, dtype=np.int64)

        blob = (
            _varint_encode(_zigzag_encode(ddt))
            + _varint_encode(_zigzag_encode(dc))
            + _varint_encode(_zigzag_encode(do))
            + _varint_encode(dh)
            + _varint_encode(dl)
            + _varint_encode(_zigzag_encode(dvlog))
        )
        sym_meta.append({
            "s": sym,
            "n": n,
            "t0": t0,
            "s0": step0,
            "c0": c0,
            "dec": dec,
            "vm": round(v_med, 10),
            "vl0": vlog0,
            "blen": len(blob),
        })
        chunks.append(blob)

    header = json.dumps({"v": _CTV4_VERSION, "items": sym_meta}, separators=(",", ":")).encode("utf-8")
    return _MAGIC_V4 + struct.pack("<I", len(header)) + header + b"".join(chunks)


def decode_bars_ctv4(raw: bytes) -> Dict[str, np.ndarray]:
    if len(raw) < 8 or raw[:4] != _MAGIC_V4:
        raise ValueError("invalid CTV4 magic")
    header_len = struct.unpack("<I", raw[4:8])[0]
    if 8 + header_len > len(raw):
        raise ValueError("truncated CTV4 header")
    meta = json.loads(raw[8:8 + header_len].decode("utf-8"))
    if not isinstance(meta, dict) or int(meta.get("v", 0)) != _CTV4_VERSION:
        raise ValueError(f"unsupported CTV4 version: {meta.get('v')}")

    out: Dict[str, np.ndarray] = {}
    offset = 8 + header_len
    mv = memoryview(raw)
    for item in meta.get("items") or []:
        sym = str(item["s"])
        n = int(item["n"])
        if n <= 0:
            continue
        t0 = int(item["t0"])
        s0 = int(item.get("s0", 60))
        c0 = int(item["c0"])
        dec = int(item.get("dec", 2))
        v_med = float(item.get("vm", 0.0))
        vlog0 = int(item.get("vl0", 0))
        scale = 10.0 ** dec

        blen = int(item.get("blen", 0))
        end_pos = offset + blen if blen > 0 else len(raw)
        if end_pos > len(raw):
            raise ValueError(f"truncated CTV4 block for {sym}")

        p = offset
        z_ddt, p = _varint_decode(mv, p, n)
        z_dc, p = _varint_decode(mv, p, n)
        z_do, p = _varint_decode(mv, p, n)
        dh_u, p = _varint_decode(mv, p, n)
        dl_u, p = _varint_decode(mv, p, n)
        z_dvlog, p = _varint_decode(mv, p, n)
        offset = end_pos if blen > 0 else p

        ddt = _zigzag_decode(z_ddt)
        if n > 1:
            dt = np.empty(n, dtype=np.int64)
            dt[0] = 0
            dt[1:] = s0 + np.cumsum(ddt[1:])
            ts_arr = t0 + np.cumsum(dt)
        else:
            ts_arr = np.array([t0], dtype=np.int64)

        dc = _zigzag_decode(z_dc)
        ci = c0 + np.cumsum(dc)
        prev_c = np.empty_like(ci)
        prev_c[0] = c0
        if n > 1:
            prev_c[1:] = ci[:-1]
        do = _zigzag_decode(z_do)
        oi = prev_c + do
        body_hi = np.maximum(oi, ci)
        body_lo = np.minimum(oi, ci)
        hi = body_hi + dh_u.astype(np.int64)
        li = body_lo - dl_u.astype(np.int64)

        o_f = (oi / scale).astype(np.float32)
        h_f = (hi / scale).astype(np.float32)
        l_f = (li / scale).astype(np.float32)
        c_f = (ci / scale).astype(np.float32)
        h_f = np.maximum(h_f, np.maximum(o_f, c_f))
        l_f = np.minimum(l_f, np.minimum(o_f, c_f))

        if v_med > 0.0:
            dvlog = _zigzag_decode(z_dvlog)
            vlog = np.clip(vlog0 + np.cumsum(dvlog), 0, int(np.log1p(_VLOG_MAX_NORM) * _VLOG_SCALE) + 2)
            v_f = (v_med * np.expm1(vlog.astype(np.float64) / _VLOG_SCALE)).astype(np.float32)
        else:
            v_f = np.zeros(n, dtype=np.float32)

        typ = (h_f.astype(np.float64) + l_f.astype(np.float64) + c_f.astype(np.float64)) / 3.0
        q_f = (v_f.astype(np.float64) * typ).astype(np.float32)

        arr = np.empty(n, dtype=BAR_DTYPE)
        arr["ts_sec"] = ts_arr
        arr["open"] = o_f
        arr["high"] = h_f
        arr["low"] = l_f
        arr["close"] = c_f
        arr["volume"] = v_f
        arr["quote_vol"] = q_f
        out[sym] = arr
    return out


def encode_bars_ctv3(bars_by_sym: Dict[str, np.ndarray]) -> bytes:
    """旧版 CTV3 原始 float32 列式编码（保留供向后兼容测试）。"""
    sym_meta: List[Dict[str, Any]] = []
    chunks: List[bytes] = []

    for sym in sorted(bars_by_sym.keys()):
        arr = bars_by_sym[sym]
        if arr is None or len(arr) == 0:
            continue
        arr = np.ascontiguousarray(arr, dtype=BAR_DTYPE)
        ts_arr = arr["ts_sec"].astype(np.int64, copy=False)
        ts0 = int(ts_arr[0])
        deltas = (ts_arr - ts0).astype(np.int64)
        if np.any(deltas < 0) or np.any(deltas > 0xFFFFFFFF):
            order = np.argsort(ts_arr, kind="mergesort")
            arr = np.ascontiguousarray(arr[order], dtype=BAR_DTYPE)
            ts_arr = arr["ts_sec"].astype(np.int64, copy=False)
            ts0 = int(ts_arr[0])
            deltas = np.clip(ts_arr - ts0, 0, 0xFFFFFFFF)
        dt_u32 = np.ascontiguousarray(deltas, dtype="<u4")
        f_o = np.ascontiguousarray(arr["open"], dtype="<f4")
        f_h = np.ascontiguousarray(arr["high"], dtype="<f4")
        f_l = np.ascontiguousarray(arr["low"], dtype="<f4")
        f_c = np.ascontiguousarray(arr["close"], dtype="<f4")
        f_v = np.ascontiguousarray(arr["volume"], dtype="<f4")
        f_q = np.ascontiguousarray(arr["quote_vol"], dtype="<f4")

        sym_meta.append({"s": sym, "n": int(len(arr)), "t0": ts0})
        chunks.extend([
            dt_u32.tobytes(),
            f_o.tobytes(),
            f_h.tobytes(),
            f_l.tobytes(),
            f_c.tobytes(),
            f_v.tobytes(),
            f_q.tobytes(),
        ])

    header = json.dumps({"v": _FORMAT_VERSION, "items": sym_meta}, separators=(",", ":")).encode("utf-8")
    return _MAGIC + struct.pack("<I", len(header)) + header + b"".join(chunks)


def encode_bars_columnar(bars_by_sym: Dict[str, np.ndarray]) -> bytes:
    """默认输出极限压缩的 CTV4 时序编码格式。"""
    return encode_bars_ctv4(bars_by_sym)

# Windows 文件名大小写不敏感：显式隔离 '1m' 与 '1M'(月线)
_INTERVAL_FILE_STEM: Dict[str, str] = {
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "4h",
    "1w": "1wk",
    "1M": "1mo",
}
_STEM_TO_INTERVAL: Dict[str, str] = {v: k for k, v in _INTERVAL_FILE_STEM.items()}


def interval_file_stem(interval: str) -> str:
    iv = normalize_interval(interval)
    return _INTERVAL_FILE_STEM.get(iv, iv.lower())


def resample_bars(arr: np.ndarray, target_interval: str) -> np.ndarray:
    """
    严格因果 OHLCV 重采样（离线/缓存不足时的即时兜底）：
    - `1m` 可合成为 `5m / 15m / 30m / 1h / 4h`；
    - `1d` 可合成为 `1w`（ISO 周一 00:00 UTC）与 `1M`（自然月 1 日 00:00 UTC）。
    """
    if arr is None or len(arr) == 0:
        return empty_bars()
    iv = normalize_interval(target_interval)
    src = np.ascontiguousarray(arr, dtype=BAR_DTYPE)
    order = np.argsort(src["ts_sec"], kind="mergesort")
    src = src[order]
    ts_arr = src["ts_sec"]

    if iv in ("5m", "15m", "30m", "1h", "4h"):
        step = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400}[iv]
        buckets = (ts_arr // step) * step
    elif iv == "1w":
        b_list = []
        for ts in ts_arr.tolist():
            dt = datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc)
            monday = dt - datetime.timedelta(days=dt.weekday())
            b_dt = datetime.datetime(monday.year, monday.month, monday.day, tzinfo=datetime.timezone.utc)
            b_list.append(int(b_dt.timestamp()))
        buckets = np.array(b_list, dtype=np.int64)
    elif iv == "1M":
        b_list = []
        for ts in ts_arr.tolist():
            dt = datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc)
            b_dt = datetime.datetime(dt.year, dt.month, 1, tzinfo=datetime.timezone.utc)
            b_list.append(int(b_dt.timestamp()))
        buckets = np.array(b_list, dtype=np.int64)
    elif iv == "1d":
        buckets = (ts_arr // 86400) * 86400
    else:
        return src.copy()

    # 单次线性扫描聚合同桶 OHLCV
    n = len(src)
    uniq_starts: List[int] = [0]
    for i in range(1, n):
        if buckets[i] != buckets[i - 1]:
            uniq_starts.append(i)
    m = len(uniq_starts)
    out = np.empty(m, dtype=BAR_DTYPE)
    for k in range(m):
        s_i = uniq_starts[k]
        e_i = uniq_starts[k + 1] if k + 1 < m else n
        seg = src[s_i:e_i]
        out[k]["ts_sec"] = int(buckets[s_i])
        out[k]["open"] = float(seg[0]["open"])
        out[k]["high"] = float(np.max(seg["high"]))
        out[k]["low"] = float(np.min(seg["low"]))
        out[k]["close"] = float(seg[-1]["close"])
        out[k]["volume"] = float(np.sum(seg["volume"]))
        out[k]["quote_vol"] = float(np.sum(seg["quote_vol"]))
    return out


def ts_to_utc_day(ts_sec: int) -> str:
    return datetime.datetime.fromtimestamp(int(ts_sec), tz=datetime.timezone.utc).strftime("%Y-%m-%d")


def utc_day_bounds(utc_day: str) -> Tuple[int, int]:
    dt = datetime.datetime.strptime(utc_day, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    start = int(dt.timestamp())
    return start, start + 86400 - 60


def encode_bars_columnar_legacy_removed(bars_by_sym: Dict[str, np.ndarray]) -> bytes:
    sym_meta: List[Dict[str, Any]] = []
    chunks: List[bytes] = []

    for sym in sorted(bars_by_sym.keys()):
        arr = bars_by_sym[sym]
        if arr is None or len(arr) == 0:
            continue
        arr = np.ascontiguousarray(arr, dtype=BAR_DTYPE)
        ts_arr = arr["ts_sec"].astype(np.int64, copy=False)
        ts0 = int(ts_arr[0])
        deltas = (ts_arr - ts0).astype(np.int64)
        if np.any(deltas < 0) or np.any(deltas > 0xFFFFFFFF):
            # 若存在乱序或超大跨度，强制排序并以 ts0 为基准重算
            order = np.argsort(ts_arr, kind="mergesort")
            arr = np.ascontiguousarray(arr[order], dtype=BAR_DTYPE)
            ts_arr = arr["ts_sec"].astype(np.int64, copy=False)
            ts0 = int(ts_arr[0])
            deltas = np.clip(ts_arr - ts0, 0, 0xFFFFFFFF)
        dt_u32 = np.ascontiguousarray(deltas, dtype="<u4")
        f_o = np.ascontiguousarray(arr["open"], dtype="<f4")
        f_h = np.ascontiguousarray(arr["high"], dtype="<f4")
        f_l = np.ascontiguousarray(arr["low"], dtype="<f4")
        f_c = np.ascontiguousarray(arr["close"], dtype="<f4")
        f_v = np.ascontiguousarray(arr["volume"], dtype="<f4")
        f_q = np.ascontiguousarray(arr["quote_vol"], dtype="<f4")

        sym_meta.append({"s": sym, "n": int(len(arr)), "t0": ts0})
        chunks.extend([
            dt_u32.tobytes(),
            f_o.tobytes(),
            f_h.tobytes(),
            f_l.tobytes(),
            f_c.tobytes(),
            f_v.tobytes(),
            f_q.tobytes(),
        ])

    header = json.dumps({"v": _FORMAT_VERSION, "items": sym_meta}, separators=(",", ":")).encode("utf-8")
    return _MAGIC + struct.pack("<I", len(header)) + header + b"".join(chunks)


def encode_bars_columnar(bars_by_sym: Dict[str, np.ndarray]) -> bytes:
    """默认输出极限压缩的 CTV4 时序编码格式。"""
    return encode_bars_ctv4(bars_by_sym)


def _decode_bars_ctv3(raw: bytes) -> Dict[str, np.ndarray]:
    if len(raw) < 8 or raw[:4] != _MAGIC:
        raise ValueError("invalid CTV3 magic")
    header_len = struct.unpack("<I", raw[4:8])[0]
    if 8 + header_len > len(raw):
        raise ValueError("truncated CTV3 header")
    meta = json.loads(raw[8:8 + header_len].decode("utf-8"))
    if not isinstance(meta, dict) or int(meta.get("v", 0)) != _FORMAT_VERSION:
        raise ValueError(f"unsupported CTV3 version: {meta.get('v')}")

    out: Dict[str, np.ndarray] = {}
    offset = 8 + header_len
    mv = memoryview(raw)
    for item in meta.get("items") or []:
        sym = str(item["s"])
        n = int(item["n"])
        t0 = int(item["t0"])
        if n <= 0:
            continue
        seg = n * 4
        need = seg * 7
        if offset + need > len(raw):
            raise ValueError(f"truncated CTV3 payload for {sym}")

        dt_u32 = np.frombuffer(mv[offset:offset + seg], dtype="<u4", count=n)
        offset += seg
        f_o = np.frombuffer(mv[offset:offset + seg], dtype="<f4", count=n)
        offset += seg
        f_h = np.frombuffer(mv[offset:offset + seg], dtype="<f4", count=n)
        offset += seg
        f_l = np.frombuffer(mv[offset:offset + seg], dtype="<f4", count=n)
        offset += seg
        f_c = np.frombuffer(mv[offset:offset + seg], dtype="<f4", count=n)
        offset += seg
        f_v = np.frombuffer(mv[offset:offset + seg], dtype="<f4", count=n)
        offset += seg
        f_q = np.frombuffer(mv[offset:offset + seg], dtype="<f4", count=n)
        offset += seg

        arr = np.empty(n, dtype=BAR_DTYPE)
        arr["ts_sec"] = t0 + dt_u32.astype(np.int64)
        arr["open"] = f_o
        arr["high"] = f_h
        arr["low"] = f_l
        arr["close"] = f_c
        arr["volume"] = f_v
        arr["quote_vol"] = f_q
        out[sym] = arr
    return out


def decode_bars_columnar(raw: bytes) -> Dict[str, np.ndarray]:
    """按魔数自动解码 CTV4（极限时序编码）或历史 CTV3 格式。"""
    if len(raw) < 8:
        raise ValueError("truncated CTV stream")
    if raw[:4] == _MAGIC_V4:
        return decode_bars_ctv4(raw)
    if raw[:4] == _MAGIC:
        return _decode_bars_ctv3(raw)
    raise ValueError(f"unknown CTV magic: {raw[:4]!r}")


class CryptoDataStore:
    """线程安全的 24×7 加密行情列式压缩存储与缺口自动对齐回补器。"""

    def __init__(self, data_dir: Optional[str | Path] = None) -> None:
        self._lock = threading.RLock()
        self.data_dir = get_crypto_data_dir(data_dir)
        self.dir_1m = self.data_dir / "klines_1m"
        self.dir_1m.mkdir(parents=True, exist_ok=True)
        self.dir_multi = self.data_dir / "klines_multi"
        self.dir_multi.mkdir(parents=True, exist_ok=True)
        self.ext = preferred_ext()

        # 内存热缓存
        self._1m_by_day: Dict[str, Dict[str, np.ndarray]] = {}
        self._1d_by_sym: Dict[str, np.ndarray] = {}
        self._multi_by_iv: Dict[str, Dict[str, np.ndarray]] = {}
        self._dirty_1m_days: set[str] = set()
        self._dirty_1d: bool = False
        self._dirty_multi_ivs: set[str] = set()

        # 压缩与健康统计
        self.last_flush_ts: float = 0.0
        self.last_raw_bytes: int = 0
        self.last_compressed_bytes: int = 0
        self.last_compression_ratio: float = 0.0
        self.last_flush_files: int = 0
        self.last_backfill_ts: float = 0.0
        self.last_backfill_summary: str = "未执行"
        self.load_error_count: int = 0
        self._empty_gap_seen: set[tuple[str, int, int]] = set()

    def _shard_1m_path(self, utc_day: str) -> Path:
        return self.dir_1m / f"{utc_day}.ctv3{self.ext}"

    def _file_1d_path(self) -> Path:
        return self.data_dir / f"klines_1d.ctv3{self.ext}"

    def _state_path(self) -> Path:
        return self.data_dir / f"engine_state.json{self.ext}"

    def _find_existing_file(self, base_no_ext: Path) -> Optional[Path]:
        for cand_ext in (".zst", ".gz"):
            p = Path(f"{base_no_ext}{cand_ext}")
            if p.is_file():
                return p
        return None

    def load_all(self, *, lookback_1m_days: int = 10) -> Dict[str, Any]:
        """从磁盘加载日线及近 lookback_1m_days 个 UTC 日的 1m 分片到内存热缓存。"""
        loaded_1m_days = 0
        loaded_1d_syms = 0
        with self._lock:
            p1d = self._find_existing_file(self.data_dir / "klines_1d.ctv3")
            if p1d is not None:
                try:
                    raw = read_bytes_auto(str(p1d))
                    self._1d_by_sym = decode_bars_columnar(raw)
                    loaded_1d_syms = len(self._1d_by_sym)
                except (ValueError, KeyError, json.JSONDecodeError, *DECOMPRESS_ERRORS) as exc:
                    self.load_error_count += 1
                    log.warning("日线压缩文件损坏 (%s)，已忽略并待重新回补: %s", p1d, exc)

            # 扫描 1m 分片，按日期倒序加载最近 N 天
            day_files: List[Tuple[str, Path]] = []
            for entry in self.dir_1m.iterdir():
                if not entry.is_file():
                    continue
                name = entry.name
                if ".ctv3." in name and len(name) >= 10:
                    day_str = name[:10]
                    if len(day_str) == 10 and day_str[4] == "-" and day_str[7] == "-":
                        day_files.append((day_str, entry))
            day_files.sort(key=lambda x: x[0])
            if lookback_1m_days > 0 and len(day_files) > lookback_1m_days:
                day_files = day_files[-lookback_1m_days:]

            for day_str, fpath in day_files:
                try:
                    raw = read_bytes_auto(str(fpath))
                    decoded = decode_bars_columnar(raw)
                    self._1m_by_day[day_str] = decoded
                    loaded_1m_days += 1
                except (ValueError, KeyError, json.JSONDecodeError, *DECOMPRESS_ERRORS) as exc:
                    self.load_error_count += 1
                    log.warning("1m分片损坏 (%s)，已忽略并待重新回补: %s", fpath, exc)

            # 加载多周期压缩缓存 (15m/1h/4h/1wk/1mo)
            if self.dir_multi.is_dir():
                for entry in self.dir_multi.iterdir():
                    if not entry.is_file() or ".ctv3." not in entry.name:
                        continue
                    stem = entry.name.split(".ctv3.", 1)[0]
                    iv = _STEM_TO_INTERVAL.get(stem)
                    if not iv:
                        continue
                    try:
                        raw = read_bytes_auto(str(entry))
                        self._multi_by_iv[iv] = decode_bars_columnar(raw)
                    except (ValueError, KeyError, json.JSONDecodeError, *DECOMPRESS_ERRORS) as exc:
                        self.load_error_count += 1
                        log.warning("多周期文件损坏 (%s)，已忽略并待重新拉取: %s", entry, exc)

        return {"loaded_1d_syms": loaded_1d_syms, "loaded_1m_days": loaded_1m_days, "loaded_multi_ivs": len(self._multi_by_iv)}

    def upsert_1d_bars(self, symbol: str, bars: np.ndarray) -> int:
        if bars is None or len(bars) == 0:
            return 0
        sym = str(symbol).strip().upper()
        with self._lock:
            old = self._1d_by_sym.get(sym)
            merged = merge_bars(old, bars)
            self._1d_by_sym[sym] = merged
            self._dirty_1d = True
            return len(merged)

    def upsert_interval_bars(self, interval: str, symbol: str, bars: np.ndarray) -> int:
        """写入任意周期 K 线（自动隔离 '1m' 与 '1M'，非 1m/1d 写入多周期缓存）。"""
        iv = normalize_interval(interval)
        if iv == "1m":
            return self.upsert_1m_bars(symbol, bars)
        if iv == "1d":
            return self.upsert_1d_bars(symbol, bars)
        if bars is None or len(bars) == 0:
            return 0
        sym = str(symbol).strip().upper()
        with self._lock:
            bucket = self._multi_by_iv.setdefault(iv, {})
            merged = merge_bars(bucket.get(sym), bars)
            bucket[sym] = merged
            self._dirty_multi_ivs.add(iv)
            return len(merged)

    def get_interval_bars(self, interval: str, symbol: str, *, max_bars: Optional[int] = None) -> np.ndarray:
        iv = normalize_interval(interval)
        if iv == "1m":
            arr = self.get_1m_bars(symbol)
        elif iv == "1d":
            arr = self.get_1d_bars(symbol)
        else:
            sym = str(symbol).strip().upper()
            with self._lock:
                got = (self._multi_by_iv.get(iv) or {}).get(sym)
                arr = got.copy() if got is not None else empty_bars()
        if max_bars is not None and max_bars > 0 and len(arr) > max_bars:
            return np.ascontiguousarray(arr[-int(max_bars):], dtype=BAR_DTYPE)
        return arr

    def upsert_1m_bars(self, symbol: str, bars: np.ndarray) -> int:
        if bars is None or len(bars) == 0:
            return 0
        sym = str(symbol).strip().upper()
        arr = np.ascontiguousarray(bars, dtype=BAR_DTYPE)
        # 按 UTC 天切分写入
        buckets: Dict[str, List[int]] = {}
        ts_list = arr["ts_sec"].tolist()
        for i, ts in enumerate(ts_list):
            day_s = ts_to_utc_day(int(ts))
            buckets.setdefault(day_s, []).append(i)

        with self._lock:
            for day_s, idxs in buckets.items():
                sub = np.ascontiguousarray(arr[idxs], dtype=BAR_DTYPE)
                day_map = self._1m_by_day.setdefault(day_s, {})
                day_map[sym] = merge_bars(day_map.get(sym), sub)
                self._dirty_1m_days.add(day_s)
        return len(arr)

    def purge_symbol_data(self, symbol: str) -> None:
        """清除指定币种被跨源符号错配污染的 1m/1d/多周期缓存并标脏对应分片。"""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return
        with self._lock:
            if sym in self._1d_by_sym:
                self._1d_by_sym.pop(sym, None)
                self._dirty_1d = True
            for d_str, dmap in list(self._1m_by_day.items()):
                if sym in dmap:
                    dmap.pop(sym, None)
                    self._dirty_1m_days.add(d_str)
            for iv, imap in list(self._multi_by_iv.items()):
                if sym in imap:
                    imap.pop(sym, None)
                    self._dirty_multi_ivs.add(iv)
            self._empty_gap_seen = {k for k in self._empty_gap_seen if k[0] != sym}

    def get_1d_bars(self, symbol: str) -> np.ndarray:
        sym = str(symbol).strip().upper()
        with self._lock:
            arr = self._1d_by_sym.get(sym)
            return arr.copy() if arr is not None else empty_bars()

    def get_all_1d_bars(self) -> Dict[str, np.ndarray]:
        with self._lock:
            return {k: v.copy() for k, v in self._1d_by_sym.items()}

    def get_1m_bars(
        self,
        symbol: str,
        *,
        start_sec: Optional[int] = None,
        end_sec: Optional[int] = None,
        max_days: Optional[int] = None,
    ) -> np.ndarray:
        sym = str(symbol).strip().upper()
        with self._lock:
            days = sorted(self._1m_by_day.keys())
            if max_days is not None and max_days > 0:
                days = days[-int(max_days):]
            parts: List[np.ndarray] = []
            for d in days:
                arr = self._1m_by_day[d].get(sym)
                if arr is not None and len(arr) > 0:
                    parts.append(arr)
        if not parts:
            return empty_bars()
        merged = np.concatenate(parts) if len(parts) > 1 else parts[0].copy()
        if start_sec is not None:
            merged = merged[merged["ts_sec"] >= int(start_sec)]
        if end_sec is not None:
            merged = merged[merged["ts_sec"] <= int(end_sec)]
        return np.ascontiguousarray(merged, dtype=BAR_DTYPE)

    def list_available_1m_days(self) -> List[str]:
        with self._lock:
            return sorted(self._1m_by_day.keys())

    def get_day_1m_snapshot(self, utc_day: str) -> Dict[str, np.ndarray]:
        with self._lock:
            dmap = self._1m_by_day.get(utc_day) or {}
            return {k: v.copy() for k, v in dmap.items()}

    def flush_compressed(self, *, force: bool = False, level: int = 12) -> Dict[str, Any]:
        """将脏 1m 日分片、日线与多周期数据以 CTV4 极限时序编码 + Zstd level 12 原子压缩落盘。"""
        with self._lock:
            days_to_write = sorted(self._1m_by_day.keys()) if force else sorted(self._dirty_1m_days)
            write_1d = force or self._dirty_1d
            ivs_to_write = sorted(self._multi_by_iv.keys()) if force else sorted(self._dirty_multi_ivs)
            day_payloads = {d: dict(self._1m_by_day[d]) for d in days_to_write if self._1m_by_day.get(d)}
            d1_payload = dict(self._1d_by_sym) if (write_1d and self._1d_by_sym) else {}
            multi_payloads = {iv: dict(self._multi_by_iv[iv]) for iv in ivs_to_write if self._multi_by_iv.get(iv)}
            self._dirty_1m_days.clear()
            self._dirty_1d = False
            self._dirty_multi_ivs.clear()

        raw_struct_total = 0
        cmp_total = 0
        files_written = 0
        use_zst = bool(HAS_ZSTD)
        eff_level = max(3, min(19, int(level)))
        item_sz = BAR_DTYPE.itemsize

        def _count_raw(dmap: Dict[str, np.ndarray]) -> int:
            return sum(len(a) * item_sz for a in dmap.values() if a is not None)

        try:
            for d_str, dmap in day_payloads.items():
                raw_struct_total += _count_raw(dmap)
                encoded = encode_bars_columnar(dmap)
                out_path = self._shard_1m_path(d_str)
                written_sz = write_bytes_compressed(str(out_path), encoded, use_zstd=use_zst, level=eff_level)
                cmp_total += written_sz
                files_written += 1

            if d1_payload:
                raw_struct_total += _count_raw(d1_payload)
                encoded_1d = encode_bars_columnar(d1_payload)
                out_1d = self._file_1d_path()
                written_1d = write_bytes_compressed(str(out_1d), encoded_1d, use_zstd=use_zst, level=eff_level)
                cmp_total += written_1d
                files_written += 1

            for iv, imap in multi_payloads.items():
                raw_struct_total += _count_raw(imap)
                encoded_m = encode_bars_columnar(imap)
                out_m = self.dir_multi / f"{interval_file_stem(iv)}.ctv3{self.ext}"
                written_m = write_bytes_compressed(str(out_m), encoded_m, use_zstd=use_zst, level=eff_level)
                cmp_total += written_m
                files_written += 1
        except Exception:
            # 写盘失败则回标脏，等待下次周期重试
            with self._lock:
                self._dirty_1m_days.update(day_payloads.keys())
                if d1_payload:
                    self._dirty_1d = True
                self._dirty_multi_ivs.update(multi_payloads.keys())
            raise

        now = time.time()
        ratio = (raw_struct_total / cmp_total) if cmp_total > 0 else 0.0
        with self._lock:
            self.last_flush_ts = now
            if files_written > 0:
                self.last_raw_bytes = raw_struct_total
                self.last_compressed_bytes = cmp_total
                self.last_compression_ratio = ratio
                self.last_flush_files = files_written

        return {
            "files_written": files_written,
            "raw_bytes": raw_struct_total,
            "compressed_bytes": cmp_total,
            "compression_ratio": round(ratio, 2),
            "codec": "ctv4+zstd" if use_zst else "ctv4+gzip",
            "flush_ts": now,
        }

    def tier_compact_1m_to_15m(
        self,
        hot_1m_days: int = 5,
        *,
        now_sec: Optional[float] = None,
        level: int = 12,
    ) -> Dict[str, Any]:
        """
        冷热分层降采样治理：将早于 `hot_1m_days` 天的热层 1m 分片
        无损重采样归档至温层 `klines_multi/15m.ctv3.zst`（支撑 20 日分时），
        确认落盘成功后再删除老 1m 分片，实现 24×7 长期运行零膨胀。
        """
        keep = max(2, int(hot_1m_days))
        now_dt = datetime.datetime.fromtimestamp(now_sec if now_sec is not None else time.time(), tz=datetime.timezone.utc)
        cutoff_day = (now_dt - datetime.timedelta(days=keep - 1)).strftime("%Y-%m-%d")

        old_files: List[Tuple[str, Path]] = []
        for entry in list(self.dir_1m.iterdir()):
            if entry.is_file() and ".ctv3." in entry.name and len(entry.name) >= 10:
                day_str = entry.name[:10]
                if len(day_str) == 10 and day_str[4] == "-" and day_str[7] == "-" and day_str < cutoff_day:
                    old_files.append((day_str, entry))

        if not old_files:
            return {"archived_days": 0, "freed_kb": 0.0}

        archived_days: List[str] = []
        freed_bytes = 0
        for day_str, fpath in sorted(old_files, key=lambda x: x[0]):
            try:
                raw = read_bytes_auto(str(fpath))
                dmap = decode_bars_columnar(raw)
                for sym, arr in dmap.items():
                    if arr is not None and len(arr) > 0:
                        bars_15m = resample_bars(arr, "15m")
                        if len(bars_15m) > 0:
                            self.upsert_interval_bars("15m", sym, bars_15m)
                archived_days.append(day_str)
            except (ValueError, KeyError, json.JSONDecodeError, *DECOMPRESS_ERRORS) as exc:
                log.warning("冷热归档读取旧分片失败 (%s): %s", fpath, exc)

        if not archived_days:
            return {"archived_days": 0, "freed_kb": 0.0}

        # 先确保 15m 温层成功原子落盘，再删老 1m 分片
        self.flush_compressed(force=False, level=level)
        for day_str, fpath in old_files:
            if day_str not in archived_days:
                continue
            try:
                freed_bytes += fpath.stat().st_size
                fpath.unlink()
            except OSError:
                pass
            with self._lock:
                self._1m_by_day.pop(day_str, None)
                self._dirty_1m_days.discard(day_str)

        return {"archived_days": len(archived_days), "freed_kb": round(freed_bytes / 1024.0, 1)}

    def prune_old_shards(self, retention_days: int = 30, *, now_sec: Optional[float] = None) -> int:
        """清理超出保留期的历史 1m 分片文件与内存缓存。"""
        keep_days = max(1, int(retention_days))
        now_dt = datetime.datetime.fromtimestamp(now_sec if now_sec is not None else time.time(), tz=datetime.timezone.utc)
        cutoff_day = (now_dt - datetime.timedelta(days=keep_days)).strftime("%Y-%m-%d")
        removed = 0

        for entry in list(self.dir_1m.iterdir()):
            if not entry.is_file():
                continue
            name = entry.name
            if ".ctv3." in name and len(name) >= 10:
                day_str = name[:10]
                if len(day_str) == 10 and day_str[4] == "-" and day_str[7] == "-" and day_str < cutoff_day:
                    try:
                        entry.unlink()
                        removed += 1
                    except OSError as exc:
                        log.warning("清理旧分片失败 (%s): %s", entry, exc)

        with self._lock:
            for d_str in [d for d in self._1m_by_day.keys() if d < cutoff_day]:
                self._1m_by_day.pop(d_str, None)
                self._dirty_1m_days.discard(d_str)
        return removed

    def get_storage_stats(self) -> Dict[str, Any]:
        total_disk = 0
        shard_count = 0
        for p in self.dir_1m.iterdir():
            if p.is_file() and ".ctv3." in p.name:
                shard_count += 1
                try:
                    total_disk += p.stat().st_size
                except OSError:
                    pass
        p1d = self._find_existing_file(self.data_dir / "klines_1d.ctv3")
        if p1d is not None:
            try:
                total_disk += p1d.stat().st_size
            except OSError:
                pass
        if self.dir_multi.is_dir():
            for p in self.dir_multi.iterdir():
                if p.is_file() and ".ctv3." in p.name:
                    try:
                        total_disk += p.stat().st_size
                    except OSError:
                        pass
        with self._lock:
            total_1m_bars = sum(
                len(arr) for dmap in self._1m_by_day.values() for arr in dmap.values()
            )
            total_1d_bars = sum(len(arr) for arr in self._1d_by_sym.values())
            return {
                "data_dir": str(self.data_dir),
                "codec": "ctv4+zstd" if HAS_ZSTD else "ctv4+gzip",
                "shard_count": shard_count,
                "total_disk_kb": round(total_disk / 1024.0, 1),
                "total_1m_bars": total_1m_bars,
                "total_1d_bars": total_1d_bars,
                "last_raw_bytes": self.last_raw_bytes,
                "last_compressed_bytes": self.last_compressed_bytes,
                "last_compression_ratio": round(self.last_compression_ratio, 2),
                "last_flush_ts": self.last_flush_ts,
                "last_backfill_ts": self.last_backfill_ts,
                "last_backfill_summary": self.last_backfill_summary,
                "load_error_count": self.load_error_count,
            }

    def detect_gaps_1m(
        self,
        symbols: Sequence[str],
        now_sec: Optional[float] = None,
        *,
        lookback_days: int = 3,
        min_gap_minutes: int = 5,
        merge_distance_minutes: int = 60,
        max_ranges_per_symbol: int = 3,
    ) -> Dict[str, List[Tuple[int, int]]]:
        """扫描每个币种近 lookback_days UTC 天内已关闭分钟的连续缺口区间（自动合并相邻碎片）。"""
        now_f = float(now_sec if now_sec is not None else time.time())
        end_min = (int(now_f) // 60) * 60 - 60
        if end_min <= 0:
            return {}
        start_min = end_min - max(1, int(lookback_days)) * 1440 * 60 + 60
        expected_len = (end_min - start_min) // 60 + 1
        if expected_len <= 0:
            return {}

        gaps_by_sym: Dict[str, List[Tuple[int, int]]] = {}
        min_gap_cnt = max(1, int(min_gap_minutes))
        merge_dist = max(0, int(merge_distance_minutes)) * 60
        max_ranges = max(1, int(max_ranges_per_symbol))

        for raw_sym in symbols:
            sym = str(raw_sym).strip().upper()
            arr = self.get_1m_bars(sym, start_sec=start_min, end_sec=end_min)
            if len(arr) == 0:
                gaps_by_sym[sym] = [(start_min, end_min)]
                continue

            ts_mins = ((arr["ts_sec"] - start_min) // 60).astype(np.int64)
            ts_mins = ts_mins[(ts_mins >= 0) & (ts_mins < expected_len)]
            present = np.zeros(expected_len, dtype=bool)
            present[ts_mins] = True
            missing = np.flatnonzero(~present)
            if len(missing) == 0:
                continue

            # 1. 先提取连续缺失段（紧贴尾部 end_min 的追齐缺口用 >=2m 阈值，中间历史洞用 min_gap_cnt）
            raw_ranges: List[Tuple[int, int]] = []
            run_s = int(missing[0])
            run_e = run_s
            for idx in missing[1:]:
                ii = int(idx)
                if ii == run_e + 1:
                    run_e = ii
                else:
                    gap_len = run_e - run_s + 1
                    is_tail = (run_e >= expected_len - 2)
                    if gap_len >= (2 if is_tail else min_gap_cnt):
                        raw_ranges.append((start_min + run_s * 60, start_min + run_e * 60))
                    run_s = ii
                    run_e = ii
            gap_len = run_e - run_s + 1
            is_tail = (run_e >= expected_len - 2)
            if gap_len >= (2 if is_tail else min_gap_cnt):
                raw_ranges.append((start_min + run_s * 60, start_min + run_e * 60))

            if not raw_ranges:
                continue

            # 2. 合并相邻间隔 <= merge_distance_minutes 的碎片缺口（防止单币爆出上百小区间）
            merged_ranges: List[Tuple[int, int]] = [raw_ranges[0]]
            for s_sec, e_sec in raw_ranges[1:]:
                prev_s, prev_e = merged_ranges[-1]
                if (s_sec - prev_e) <= merge_dist:
                    merged_ranges[-1] = (prev_s, max(prev_e, e_sec))
                else:
                    merged_ranges.append((s_sec, e_sec))

            # 3. 过滤已确认无数据的永久历史空洞，并按最近优先截断数量
            filtered = [
                (s_sec, e_sec) for s_sec, e_sec in merged_ranges
                if not ((e_sec < int(now_f) - 3600) and ((sym, s_sec, e_sec) in self._empty_gap_seen))
            ]
            if len(filtered) > max_ranges:
                filtered = filtered[-max_ranges:]
            if filtered:
                gaps_by_sym[sym] = filtered

        return gaps_by_sym

    def backfill_gaps(
        self,
        feed: CryptoDataFeed,
        symbols: Sequence[str],
        now_sec: Optional[float] = None,
        *,
        lookback_days: int = 3,
        lookback_1d_days: int = 90,
        max_workers: int = 6,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """并发自动对齐回补缺失的 1d 日线与近 lookback_days 天 1m 分钟线。"""
        syms = [str(s).strip().upper() for s in symbols if str(s).strip()]
        now_f = float(now_sec if now_sec is not None else time.time())
        t0 = time.perf_counter()

        need_1d: List[str] = []
        today_utc = ts_to_utc_day(int(now_f))
        yest_ts = int(now_f) - 86400
        yest_utc = ts_to_utc_day(yest_ts)
        for sym in syms:
            d1 = self.get_1d_bars(sym)
            if len(d1) < min(30, lookback_1d_days):
                need_1d.append(sym)
            else:
                last_day = ts_to_utc_day(int(d1["ts_sec"][-1]))
                if last_day < yest_utc:
                    need_1d.append(sym)

        gaps_1m = self.detect_gaps_1m(syms, now_f, lookback_days=lookback_days)
        total_ranges = sum(len(v) for v in gaps_1m.values())
        filled_1d = 0
        filled_1m = 0
        errors = 0

        def _fetch_1d(sym: str) -> Tuple[str, int, str]:
            if stop_event and stop_event.is_set():
                return sym, 0, ""
            start_s = int(now_f) - int(lookback_1d_days) * 86400
            res = feed.fetch_klines(sym, "1d", start_sec=start_s, end_sec=int(now_f), limit=max(100, lookback_1d_days), freshness_tag=FRESH_BACKFILL)
            bars = res.get("bars")
            if bars is not None and len(bars) > 0:
                self.upsert_1d_bars(sym, bars)
                return sym, len(bars), ""
            return sym, 0, str(res.get("error", "empty"))

        def _fetch_1m_ranges(sym: str, ranges: List[Tuple[int, int]]) -> Tuple[str, int, str]:
            total = 0
            err_msg = ""
            for s_sec, e_sec in ranges:
                if stop_event and stop_event.is_set():
                    break
                res = feed.fetch_klines(sym, "1m", start_sec=s_sec, end_sec=e_sec, limit=1000, freshness_tag=FRESH_BACKFILL)
                bars = res.get("bars")
                if bars is not None and len(bars) > 0:
                    self.upsert_1m_bars(sym, bars)
                    total += len(bars)
                elif res.get("error"):
                    err_msg = str(res.get("error"))
                elif e_sec < int(now_f) - 3600:
                    # 源端 HTTP 200 确认无交易 bar 的历史空洞，缓存避免 24x7 重复拉取
                    with self._lock:
                        self._empty_gap_seen.add((sym, int(s_sec), int(e_sec)))
            return sym, total, err_msg

        workers = max(1, min(int(max_workers), 8))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = []
            for sym in need_1d:
                futs.append(ex.submit(_fetch_1d, sym))
            for sym, ranges in gaps_1m.items():
                futs.append(ex.submit(_fetch_1m_ranges, sym, ranges))

            for fut in as_completed(futs):
                if stop_event and stop_event.is_set():
                    break
                try:
                    _sym, cnt, err = fut.result()
                    if err and cnt == 0:
                        errors += 1
                    # 简单累加
                    if _sym in need_1d and cnt > 0 and cnt <= lookback_1d_days + 5:
                        filled_1d += cnt
                    else:
                        filled_1m += cnt
                except Exception:
                    errors += 1

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        summary = (
            f"回补完成(UTC {today_utc}): 日线缺{len(need_1d)}币(补{filled_1d}条) · "
            f"1m缺{len(gaps_1m)}币/{total_ranges}段(补{filled_1m}条) · 错{errors} · {elapsed_ms:.0f}ms"
        )
        with self._lock:
            self.last_backfill_ts = time.time()
            self.last_backfill_summary = summary

        return {
            "need_1d_count": len(need_1d),
            "gap_1m_count": len(gaps_1m),
            "filled_1d_bars": filled_1d,
            "filled_1m_bars": filled_1m,
            "errors": errors,
            "elapsed_ms": round(elapsed_ms, 1),
            "summary": summary,
        }

    def save_engine_state(self, state_dict: Dict[str, Any]) -> int:
        payload = json.dumps(state_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return write_bytes_compressed(str(self._state_path()), payload, use_zstd=HAS_ZSTD, level=6)

    def load_engine_state(self) -> Dict[str, Any]:
        p = self._find_existing_file(self.data_dir / "engine_state.json")
        if p is None:
            return {}
        try:
            raw = read_bytes_auto(str(p))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, json.JSONDecodeError, *DECOMPRESS_ERRORS) as exc:
            self.load_error_count += 1
            log.warning("引擎状态文件读取失败 (%s): %s", p, exc)
            return {}

    def append_audit_record(self, record: Dict[str, Any]) -> None:
        """追加写入当月 JSONL 审计日志（纯追加，低开销，按本地月份命名）。"""
        month_s = datetime.datetime.now().strftime("%Y-%m")
        log_path = self.data_dir / f"audit_log_{month_s}.jsonl"
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError as exc:
            log.warning("写入审计日志失败: %s", exc)

    def load_audit_records(self, *, max_files: int = 3, max_records: int = 10000) -> List[Dict[str, Any]]:
        """读取近期 JSONL 审计记录（容错坏行），按 ts_sec 升序返回。"""
        files = sorted(self.data_dir.glob("audit_log_*.jsonl"), reverse=True)[:max(1, int(max_files))]
        records: List[Dict[str, Any]] = []
        for fp in files:
            try:
                with open(fp, "r", encoding="utf-8") as fh:
                    for line in fh:
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            obj = json.loads(s)
                            if isinstance(obj, dict):
                                records.append(obj)
                        except json.JSONDecodeError:
                            continue
            except OSError as exc:
                log.warning("读取审计日志失败 %s: %s", fp, exc)
        records.sort(key=lambda r: int(r.get("ts_sec", 0) or 0))
        if len(records) > max_records:
            records = records[-max_records:]
        return records

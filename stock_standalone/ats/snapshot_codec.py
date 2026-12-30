"""Versioned snapshots: short owner locks, isolated encoding, atomic recovery manifests."""
import atexit
import contextlib
import gzip
import hashlib
import json
import marshal
import math
import os
import pickle
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from itertools import islice


class SnapshotBusy(RuntimeError):
    pass


class SnapshotLock:
    """RLock-compatible epoch detects every cooperating mutation, including direct edits."""
    def __init__(self):
        self._lock = threading.RLock()
        self.epoch = 0

    def acquire(self, *args, **kwargs):
        acquired = self._lock.acquire(*args, **kwargs)
        if acquired:
            self.epoch += 1
        return acquired

    def release(self):
        self.epoch += 1
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()

    @contextlib.contextmanager
    def read_lock(self):
        self._lock.acquire()
        try:
            yield self
        finally:
            self._lock.release()


def freeze_state(state):
    """Freeze outside the lock; discard any copy spanning a state transaction."""
    for attempt in range(3):
        with state._state_lock:
            started = time.perf_counter()
            expected = getattr(state._state_lock, "epoch", 0) + 1
            # Compatibility for explicitly supplied legacy locks.
            if not hasattr(state._state_lock, "epoch"):
                frozen = pickle.dumps(state._snapshot_dict(), protocol=5)
                return frozen, "pickle", dict(lock_ms=(time.perf_counter()-started)*1000, retries=attempt)
            lock_ms = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        try:
            borrowed = state._snapshot_dict()
            oh = borrowed.get("observation_history")
            if hasattr(oh, "to_plain_dict"):
                borrowed = dict(borrowed)
                borrowed["observation_history"] = oh.to_plain_dict()
            try:
                frozen, codec = marshal.dumps(borrowed, 4), "marshal"
            except ValueError:
                frozen, codec = pickle.dumps(borrowed, protocol=5), "pickle"
        except RuntimeError:
            if state._state_lock.epoch != expected:
                continue
            raise
        if state._state_lock.epoch == expected:
            return frozen, codec, dict(lock_ms=lock_ms, freeze_ms=(time.perf_counter()-started)*1000,
                                       retries=attempt)
    raise SnapshotBusy("state changed during snapshot freeze; latest state remains pending")


def thaw(frozen, codec):
    if isinstance(frozen, _FrozenSnapshot):
        data = marshal.loads(frozen.base)
        data["observation_history"] = {code: marshal.loads(row.data) for code, row in frozen.history.items()}
        return data
    return marshal.loads(frozen) if codec == "marshal" else pickle.loads(frozen)


_CHUNK_CODEC = "marshal-history-v1"
_HISTORY_CACHE_BYTES = 64 * 1024 * 1024
_COLD_HISTORY_CACHE = OrderedDict()
_COLD_HISTORY_CACHE_LOCK = threading.Lock()


class _FrozenRows:
    __slots__ = ("data", "digest")

    def __init__(self, data):
        self.data = data
        self.digest = hashlib.blake2b(data, digest_size=16).digest()


def _parts_digest(base, items):
    digest = hashlib.blake2b(b"hot-pool-history-v1", digest_size=16)
    digest.update(struct.pack("!Q", len(base)))
    digest.update(base)
    for code, row_digest in items:
        key = code.encode("utf-8")
        digest.update(struct.pack("!I", len(key)))
        digest.update(key)
        digest.update(row_digest)
    return digest.hexdigest()


class _FrozenSnapshot:
    """Detached row blocks; the pipe may omit only acknowledged exact matches."""
    def __init__(self, data):
        from collections.abc import Mapping as _Mapping
        base = dict(data)
        history = base.pop("observation_history")
        if not isinstance(history, _Mapping) or any(not isinstance(code, str) for code in history):
            raise ValueError("history requires the legacy codec")
        self.base = marshal.dumps(base, 4)
        frozen_getter = getattr(history, "frozen_row_bytes", None)
        built_history = {}
        if callable(frozen_getter):
            for code in history:
                cached_pair = frozen_getter(code)
                if cached_pair is not None:
                    fr = _FrozenRows.__new__(_FrozenRows)
                    fr.data, fr.digest = cached_pair
                    built_history[code] = fr
                else:
                    built_history[code] = _FrozenRows(marshal.dumps(history[code], 4))
        else:
            for code, rows in history.items():
                built_history[code] = _FrozenRows(marshal.dumps(rows, 4))
        self.history = built_history
        self.content_digest = _parts_digest(self.base, ((code, row.digest) for code, row in self.history.items()))

    def __len__(self):
        return len(self.base) + sum(len(row.data) for row in self.history.values())

    def transport(self, known):
        changed = [(code, row) for code, row in self.history.items() if known.get(code) != row.digest]
        changed_codes = {code for code, _ in changed}
        metadata = marshal.dumps((self.base, [
            (code, row.digest, len(row.data) if code in changed_codes else 0)
            for code, row in self.history.items()
        ]), 4)
        blocks = [struct.pack("!I", len(metadata)), metadata]
        blocks.extend(row.data for _, row in changed)
        return blocks, len(changed)


def freeze_state_parts(state):
    """Keep the public full-frame freezer; optimize only the worker transport."""
    if not hasattr(state._state_lock, "epoch"):
        return freeze_state(state)
    for attempt in range(3):
        with state._state_lock:
            started = time.perf_counter()
            expected = state._state_lock.epoch + 1
            lock_ms = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        try:
            borrowed = state._snapshot_dict()
            try:
                frozen = _FrozenSnapshot(borrowed)
            except (ValueError, TypeError, KeyError):
                return freeze_state(state)
        except RuntimeError:
            if state._state_lock.epoch != expected:
                continue
            raise
        if state._state_lock.epoch == expected:
            return frozen, _CHUNK_CODEC, dict(lock_ms=lock_ms, freeze_ms=(time.perf_counter()-started)*1000,
                                              retries=attempt, frozen_bytes=len(frozen))
    raise SnapshotBusy("state changed during snapshot freeze; latest state remains pending")


def _decode_history_frame(frozen, cache):
    if len(frozen) < 4:
        raise ValueError("invalid history frame")
    size = struct.unpack("!I", frozen[:4])[0]
    if size > len(frozen) - 4:
        raise ValueError("invalid history metadata")
    base, items = marshal.loads(memoryview(frozen)[4:4+size])
    data = marshal.loads(base)
    offset = 4 + size
    history, missing = {}, False
    for code, digest, length in items:
        if not isinstance(code, str) or not isinstance(digest, bytes) or len(digest) != 16 or code in history:
            raise ValueError("invalid history block identity")
        if not isinstance(length, int) or length < 0 or offset + length > len(frozen):
            raise ValueError("invalid history block size")
        if length:
            row = _FrozenRows(bytes(memoryview(frozen)[offset:offset+length]))
            offset += length
            if row.digest != digest:
                raise ValueError("history block digest mismatch")
            cache[code] = row
        else:
            row = cache.get(code)
        if row is None or row.digest != digest:
            missing = True
        else:
            cache.move_to_end(code)
        history[code] = row
    if offset != len(frozen):
        raise ValueError("unexpected history frame bytes")
    # Retain immutable bytes, never the expanded market tree, and only one
    # current code universe. Eviction is acknowledged so the next frame resends.
    for code in tuple(cache):
        if code not in history:
            del cache[code]
    total = sum(len(row.data) for row in cache.values())
    while cache and (total > _HISTORY_CACHE_BYTES or len(cache) > 8192):
        _, evicted = cache.popitem(last=False)
        total -= len(evicted.data)
    data["observation_history"] = history
    return (None if missing else data), _parts_digest(base, ((code, digest) for code, digest, _ in items))


def ui_projection(data):
    """All display dates/signals survive; full cold evidence stays in the checkpoint."""
    view = dict(data)
    for key in ("price_windows", "quote_volume_windows", "quote_volume_references", "local_turnover_state"):
        view[key] = {}
    view["observation_history"] = {
        code: [{key: value for key, value in row.items()
                if key != "supported_buckets" and (key != "strength" or index == len(rows)-1)}
               for index, row in enumerate(rows)]
        for code, rows in data.get("observation_history", {}).items()}
    view["frame_diagnostics"] = dict(data.get("frame_diagnostics") or {}, history_projection="display_summary")
    return view


_NONFINITE_KEY = "_snapshot_nonfinite_values"
_OBS_BLOCK_CACHE_MAX = 8192
_OBS_BLOCK_CACHE_MAX_BYTES = 16 * 1024 * 1024


class _ObservationBlockCache(OrderedDict):
    """Retain a bounded working set across sequential whole-market scans."""

    def __init__(self):
        super().__init__()
        self.bytes_used = 0

    def __setitem__(self, key, value):
        previous = self.get(key)
        if previous is None and (
            len(self) >= _OBS_BLOCK_CACHE_MAX
            or self.bytes_used + len(value[1]) > _OBS_BLOCK_CACHE_MAX_BYTES
        ):
            # A scan larger than the budget must not evict every warm block.
            return
        if previous is not None:
            self.bytes_used -= len(previous[1])
        super().__setitem__(key, value)
        self.bytes_used += len(value[1])
        self.move_to_end(key)
        while len(self) > _OBS_BLOCK_CACHE_MAX or self.bytes_used > _OBS_BLOCK_CACHE_MAX_BYTES:
            self.popitem(last=True)

    def popitem(self, last=True):
        if not self:
            raise KeyError("dictionary is empty")
        key = next(reversed(self)) if last else next(iter(self))
        value = self[key]
        del self[key]
        return key, value

    def __delitem__(self, key):
        value = self[key]
        super().__delitem__(key)
        self.bytes_used -= len(value[1])

    def clear(self):
        super().clear()
        self.bytes_used = 0


_OBS_JSON_BLOCK_CACHE = _ObservationBlockCache()
_UI_OBS_JSON_BLOCK_CACHE = _ObservationBlockCache()
_OBS_CACHE_LOCK = threading.Lock()


def clear_module_caches() -> int:
    """盘后清空进程内冷历史与观察块编码缓存，释放常驻内存。"""
    cleared = 0
    with _COLD_HISTORY_CACHE_LOCK:
        cleared += len(_COLD_HISTORY_CACHE)
        _COLD_HISTORY_CACHE.clear()
    with _OBS_CACHE_LOCK:
        cleared += len(_OBS_JSON_BLOCK_CACHE) + len(_UI_OBS_JSON_BLOCK_CACHE)
        _OBS_JSON_BLOCK_CACHE.clear()
        _UI_OBS_JSON_BLOCK_CACHE.clear()
    return cleared


def _obs_row_sig(rows):
    if not isinstance(rows, list):
        return None
    try:
        # Nested signals/strength and same-length edits are persisted content too.
        return hashlib.blake2b(marshal.dumps(rows, 4), digest_size=16).digest()
    except (TypeError, ValueError):
        return None


def _sanitize_nonfinite_node(value, path, paths):
    if isinstance(value, float):
        if not math.isfinite(value):
            paths.append([path, "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")])
            return None
        return value
    if isinstance(value, dict):
        return {
            key: _sanitize_nonfinite_node(
                item,
                path + [key if isinstance(key, str) else json.dumps(key, allow_nan=False)],
                paths,
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_nonfinite_node(item, path + [index], paths) for index, item in enumerate(value)]
    return value


def _encode_nonfinite(data):
    """Represent invalid floats as null with paths for lossless recovery."""
    paths = []

    def visit(value, path):
        if isinstance(value, float) and not math.isfinite(value):
            paths.append([path, "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")])
            return None
        if isinstance(value, dict):
            return {key: visit(item, path + [key if isinstance(key, str) else
                                            json.dumps(key, allow_nan=False)])
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [visit(item, path + [index]) for index, item in enumerate(value)]
        return value

    if _NONFINITE_KEY in data:
        raise ValueError("reserved snapshot field already present")
    result = visit(data, [])
    if not paths:
        raise ValueError("JSON encoding failed without a nonfinite value")
    result[_NONFINITE_KEY] = paths
    return result, paths


def restore_nonfinite(data):
    """Restore the original invalid values without turning them into valid prices."""
    paths = data.pop(_NONFINITE_KEY, [])
    for path, kind in paths:
        if not path or kind not in ("nan", "inf", "-inf"):
            raise ValueError("invalid nonfinite snapshot metadata")
        target = data
        for part in path[:-1]:
            target = target[part]
        if target[path[-1]] is not None:
            raise ValueError("invalid nonfinite snapshot value")
        target[path[-1]] = float(kind)
    return data


def _json_blocks(data, nonfinite_paths=None, ui_obs_projection=False):
    """Keep the fast C encoder, but never materialize both text and UTF-8 for a whole market."""
    if _NONFINITE_KEY in data:
        raise ValueError("reserved snapshot field already present")
    if nonfinite_paths is None:
        nonfinite_paths = []
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode
    yield b"{"
    for index, (key, value) in enumerate(data.items()):
        key_str = key if isinstance(key, str) else json.dumps(key, allow_nan=False)
        yield (("," if index else "") + encode(key) + ":").encode("utf-8")
        if key == "observation_history" and isinstance(value, dict):
            cache = _UI_OBS_JSON_BLOCK_CACHE if ui_obs_projection else _OBS_JSON_BLOCK_CACHE
            with _OBS_CACHE_LOCK:
                for expired_code in cache.keys() - value.keys():
                    del cache[expired_code]
            if not value:
                yield b"{}"
                continue
            yield b"{"
            entries = iter(value.items())
            first_chunk = True
            while chunk := list(islice(entries, 64)):
                encoded_items = []
                for code, rows in chunk:
                    sig = rows.digest if isinstance(rows, _FrozenRows) else (_obs_row_sig(rows) if isinstance(code, str) else None)
                    if sig is not None:
                        with _OBS_CACHE_LOCK:
                            cached = cache.get(code)
                            if cached is not None and cached[0] == sig:
                                cache.move_to_end(code)
                                encoded_items.append(cached[1])
                                continue
                    if isinstance(rows, _FrozenRows):
                        rows = marshal.loads(rows.data)
                    if ui_obs_projection and isinstance(rows, list):
                        row_count = len(rows)
                        target_rows = [
                            {
                                rk: rv
                                for rk, rv in row.items()
                                if rk != "supported_buckets" and (rk != "strength" or r_idx == row_count - 1)
                            }
                            if isinstance(row, dict)
                            else row
                            for r_idx, row in enumerate(rows)
                        ]
                    else:
                        target_rows = rows
                    try:
                        entry_bytes = (encode(code) + ":" + encode(target_rows)).encode("utf-8")
                        if sig is not None:
                            with _OBS_CACHE_LOCK:
                                cache[code] = (sig, entry_bytes)
                    except ValueError as exc:
                        if str(exc) != "Out of range float values are not JSON compliant":
                            raise
                        code_str = code if isinstance(code, str) else json.dumps(code, allow_nan=False)
                        cleaned_rows = _sanitize_nonfinite_node(
                            target_rows, [key_str, code_str], nonfinite_paths
                        )
                        entry_bytes = (encode(code) + ":" + encode(cleaned_rows)).encode("utf-8")
                    encoded_items.append(entry_bytes)
                if not first_chunk:
                    yield b","
                yield b",".join(encoded_items)
                first_chunk = False
            yield b"}"
        elif isinstance(value, dict) and len(value) > 64:
            yield b"{"
            entries = iter(value.items())
            first = True
            while batch := dict(islice(entries, 64)):
                if not first:
                    yield b","
                try:
                    yield encode(batch)[1:-1].encode("utf-8")
                except ValueError as exc:
                    if str(exc) != "Out of range float values are not JSON compliant":
                        raise
                    cleaned_batch = _sanitize_nonfinite_node(batch, [key_str], nonfinite_paths)
                    yield encode(cleaned_batch)[1:-1].encode("utf-8")
                first = False
            yield b"}"
        else:
            try:
                yield encode(value).encode("utf-8")
            except ValueError as exc:
                if str(exc) != "Out of range float values are not JSON compliant":
                    raise
                cleaned_value = _sanitize_nonfinite_node(value, [key_str], nonfinite_paths)
                yield encode(cleaned_value).encode("utf-8")
    if nonfinite_paths:
        yield (("," if len(data) else "") + encode(_NONFINITE_KEY) + ":" + encode(nonfinite_paths)).encode("utf-8")
    yield b"}"


def _split_cold_hot_observation_history(raw_oh, day):
    """按当日 trade_date 拆分不可变冷历史（前 N 日）与当日热态（1 日）。"""
    cold_obs = {}
    hot_obs = {}
    if not isinstance(raw_oh, dict):
        return cold_obs, hot_obs
    for code, rows in raw_oh.items():
        if isinstance(rows, _FrozenRows):
            try:
                rows_list = marshal.loads(rows.data)
            except Exception:
                rows_list = rows
        else:
            rows_list = rows
        if not isinstance(rows_list, list):
            hot_obs[code] = rows_list
            continue
        cold_rows = []
        hot_rows = []
        for r in rows_list:
            if isinstance(r, dict) and r.get("trade_date") != day:
                cold_rows.append(r)
            else:
                hot_rows.append(r)
        if cold_rows:
            cold_obs[code] = cold_rows
        if hot_rows:
            hot_obs[code] = hot_rows
    return cold_obs, hot_obs


def _cold_obs_digest(cold_obs):
    hasher = hashlib.blake2b(b"hot-pool-cold-v1", digest_size=16)
    for code in sorted(cold_obs, key=str):
        c_bytes = str(code).encode("utf-8", "surrogatepass")
        hasher.update(struct.pack("!I", len(c_bytes)))
        hasher.update(c_bytes)
        try:
            b = marshal.dumps(cold_obs[code], 4)
        except (TypeError, ValueError):
            b = json.dumps(cold_obs[code], ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        hasher.update(struct.pack("!I", len(b)))
        hasher.update(b)
    return hasher.hexdigest()


def _compress_cold_temp(cold_obs, directory, *, use_zstd=True):
    from ats.fusion.shadow_compression import HAS_ZSTD, zstd as _zstd

    payload = {"observation_history": cold_obs}
    try:
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except ValueError as exc:
        if str(exc) != "Out of range float values are not JSON compliant":
            raise
        sanitized, cold_nonfinite = _encode_nonfinite(payload)
        raw_bytes = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")

    fd, path = tempfile.mkstemp(prefix=".hot-pool-cold-", suffix=".tmp", dir=directory)
    try:
        file_hasher = hashlib.blake2b(digest_size=16)
        want_zst = bool(use_zstd and HAS_ZSTD)
        with os.fdopen(fd, "wb") as raw:
            with _HashingWriter(raw, file_hasher) as hashed_raw:
                if want_zst:
                    cctx = _zstd.ZstdCompressor(level=5)
                    with cctx.stream_writer(hashed_raw, closefd=False) as writer:
                        writer.write(raw_bytes)
                else:
                    with gzip.GzipFile(fileobj=hashed_raw, mode="wb", compresslevel=5, mtime=0) as writer:
                        writer.write(raw_bytes)
            raw.flush()
            os.fsync(raw.fileno())
        return path, os.path.getsize(path), file_hasher.hexdigest()
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        if os.path.exists(path):
            os.unlink(path)
        raise


def _load_cold_history_cached(cold_path, ui_only):
    st = os.stat(cold_path)
    key = (os.path.abspath(cold_path), st.st_mtime_ns, st.st_size, bool(ui_only))
    with _COLD_HISTORY_CACHE_LOCK:
        hit = _COLD_HISTORY_CACHE.get(key)
        if hit is not None:
            _COLD_HISTORY_CACHE.move_to_end(key)
            return hit
    from ats.fusion.shadow_compression import read_bytes_auto
    raw = read_bytes_auto(cold_path)
    payload = restore_nonfinite(json.loads(raw))
    cold_obs = payload.get("observation_history") or {}
    if not isinstance(cold_obs, dict):
        cold_obs = {}
    with _COLD_HISTORY_CACHE_LOCK:
        if len(_COLD_HISTORY_CACHE) >= 2 and key not in _COLD_HISTORY_CACHE:
            _COLD_HISTORY_CACHE.popitem(last=False)
        _COLD_HISTORY_CACHE[key] = cold_obs
    return cold_obs


def _merge_cold_and_hot_history(cold_obs, hot_obs, *, ui_only=False):
    merged = {}
    all_codes = set(cold_obs.keys()) | set(hot_obs.keys())
    for code in all_codes:
        c_rows = cold_obs.get(code) or ()
        h_rows = hot_obs.get(code) or ()
        if not c_rows:
            combined = list(h_rows)
        elif not h_rows:
            combined = list(c_rows)
        else:
            by_day = {}
            for r in c_rows:
                d = r.get("trade_date") if isinstance(r, dict) else None
                if d:
                    by_day[d] = r
            for r in h_rows:
                d = r.get("trade_date") if isinstance(r, dict) else None
                if d:
                    by_day[d] = r
            combined = sorted(by_day.values(), key=lambda x: str(x.get("trade_date", "")))
        if ui_only and combined:
            n = len(combined)
            combined = [
                {
                    rk: rv
                    for rk, rv in row.items()
                    if rk != "supported_buckets" and (rk != "strength" or idx == n - 1)
                }
                if isinstance(row, dict)
                else row
                for idx, row in enumerate(combined)
            ]
        merged[code] = combined
    return merged


def _gzip_temp(data, directory, nonfinite_paths=None, ui_obs_projection=False):
    fd, path = tempfile.mkstemp(prefix=".hot-pool-", suffix=".tmp", dir=directory)
    try:
        size = 0
        file_hasher = hashlib.blake2b(digest_size=16)
        with os.fdopen(fd, "wb") as raw:
            with _HashingWriter(raw, file_hasher) as hashed_raw:
                with gzip.GzipFile(fileobj=hashed_raw, mode="wb", compresslevel=3, mtime=0) as stream:
                    for block in _json_blocks(
                        data,
                        nonfinite_paths=nonfinite_paths,
                        ui_obs_projection=ui_obs_projection,
                    ):
                        size += stream.write(block)
            raw.flush()
            os.fsync(raw.fileno())
        return path, size, file_hasher.hexdigest()
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        if os.path.exists(path):
            os.unlink(path)
        raise


class _HashingWriter:
    def __init__(self, raw, hasher):
        self.raw = raw
        self.hasher = hasher

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def write(self, data):
        self.hasher.update(data)
        return self.raw.write(data)

    def flush(self):
        return self.raw.flush()


def _slot_files_intact(directory, previous):
    # Legacy slots need a one-time rewrite to bind their bytes to this manifest.
    if not previous.get("checkpoint_digest") or not previous.get("ui_digest"):
        return False
    checks = [
        ("checkpoint", "checkpoint_digest", "checkpoint_bytes"),
        ("ui", "ui_digest", "ui_bytes"),
    ]
    if previous.get("cold_history"):
        checks.append(("cold_history", "cold_history_file_digest", "cold_history_bytes"))
    for key, dig_key, size_key in checks:
        fname = previous.get(key, "")
        if not isinstance(fname, str) or not fname or os.path.basename(fname) != fname:
            return False
        fpath = os.path.join(directory, fname)
        if not os.path.isfile(fpath):
            return False
        try:
            with open(fpath, "rb") as f:
                raw_bytes = f.read()
            exp_size = previous.get(size_key)
            if exp_size is not None and len(raw_bytes) != int(exp_size):
                return False
            if dig_key in previous and hashlib.blake2b(raw_bytes, digest_size=16).hexdigest() != previous[dig_key]:
                return False
        except Exception:
            return False
    return True


def snapshot_order(metadata):
    """Compare quote time first, then capture order for changes within a quote."""
    quote_time = float(metadata.get("last_valid_ts") or 0)
    return (quote_time if math.isfinite(quote_time) else 0.0,
            int(metadata.get("snapshot_captured_ns") or 0))


def commit_snapshot(data, directory, is_test, content_digest=None, force_rewrite=False, *, captured_ns=None):
    from ats.persistence_lock import directory_write_lock, replace_with_retry
    day = data.get("current_trade_date")
    if not day or len(day) != 10 or any(c not in "0123456789-" for c in day):
        raise ValueError("invalid checkpoint date")
    if not isinstance(data.get("last_valid_ts"), (int, float)) or not math.isfinite(data["last_valid_ts"]):
        raise ValueError("invalid checkpoint last_valid_ts")
    os.makedirs(directory, exist_ok=True)
    revision = uuid.uuid4().hex
    captured_ns = captured_ns if captured_ns is not None else time.time_ns()
    data = dict(data, environment="test" if is_test else "production", schema_version=3,
                snapshot_revision=revision)
    manifest_path = os.path.join(directory, "hot_pool_" + day + ".json")
    if content_digest and not force_rewrite and os.path.exists(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as stream:
                previous = json.load(stream)
        except Exception:
            previous = {}
        if (isinstance(previous, dict)
                and previous.get("content_digest") == content_digest
                and previous.get("environment") == data["environment"]
                and _slot_files_intact(directory, previous)):
            return dict(
                success=True,
                unchanged=True,
                revision=previous.get("snapshot_revision") or revision,
                error_category="none",
                pipe_synced=True,
            )
    checkpoint_temp = ui_temp = manifest_temp = cold_temp = None
    try:
        from ats.fusion.shadow_compression import preferred_ext

        raw_oh = data.get("observation_history") or {}
        cold_obs, hot_obs = _split_cold_hot_observation_history(raw_oh, day)
        hot_data = dict(data)
        hot_data["observation_history"] = hot_obs if cold_obs else raw_oh

        cold_name = None
        cold_digest = None
        cold_file_digest = None
        cold_size = 0
        if cold_obs:
            cold_digest = _cold_obs_digest(cold_obs)
            cold_ext = preferred_ext()
            cold_name = f"hot_pool_{day}.history{cold_ext}"
            cold_path = os.path.join(directory, cold_name)
            prev_mf = {}
            if os.path.exists(manifest_path):
                try:
                    with open(manifest_path, "r", encoding="utf-8") as stream:
                        prev_mf = json.load(stream)
                except Exception:
                    prev_mf = {}
            reuse_cold = (
                isinstance(prev_mf, dict)
                and prev_mf.get("cold_history") == cold_name
                and prev_mf.get("cold_history_digest") == cold_digest
                and os.path.isfile(cold_path)
                and int(prev_mf.get("cold_history_bytes") or -1) == os.path.getsize(cold_path)
            )
            if reuse_cold:
                cold_size = int(prev_mf.get("cold_history_bytes") or os.path.getsize(cold_path))
                cold_file_digest = prev_mf.get("cold_history_file_digest")
            else:
                cold_temp, cold_size, cold_file_digest = _compress_cold_temp(cold_obs, directory, use_zstd=True)

        nonfinite_paths = []
        ui_nonfinite_paths = []
        checkpoint_temp, full_bytes, cp_digest = _gzip_temp(
            hot_data, directory, nonfinite_paths=nonfinite_paths
        )
        nonfinite_count = len(nonfinite_paths)
        ui_data = dict(hot_data)
        for key in ("price_windows", "quote_volume_windows", "quote_volume_references", "local_turnover_state"):
            ui_data[key] = {}
        ui_data["frame_diagnostics"] = dict(
            data.get("frame_diagnostics") or {},
            history_projection="display_summary",
        )
        ui_temp, ui_bytes, ui_digest = _gzip_temp(
            ui_data, directory, nonfinite_paths=ui_nonfinite_paths, ui_obs_projection=True
        )
        # Encoding/fsync of large objects happens before cross-process exclusion.
        with directory_write_lock(directory):
            previous = {}
            if os.path.exists(manifest_path):
                with open(manifest_path, "r", encoding="utf-8") as stream:
                    previous = json.load(stream)
                if snapshot_order(previous) > (float(data["last_valid_ts"]), captured_ns):
                    return dict(
                        success=False,
                        error="newer checkpoint already committed",
                        error_category="business_reject",
                        revision=previous.get("snapshot_revision") or revision,
                        pipe_synced=True,
                    )
            if cold_temp is not None and cold_name:
                replace_with_retry(cold_temp, os.path.join(directory, cold_name))
                cold_temp = None
            slot = 1 - int(previous.get("slot", 1))
            base = "hot_pool_" + day
            checkpoint = base + ".checkpoint." + str(slot) + ".json.gz"
            projection = base + ".ui." + str(slot) + ".json.gz"
            cp_final = os.path.join(directory, checkpoint)
            ui_final = os.path.join(directory, projection)
            replace_with_retry(checkpoint_temp, cp_final)
            checkpoint_temp = None
            replace_with_retry(ui_temp, ui_final)
            ui_temp = None
            cp_size = os.path.getsize(cp_final)
            ui_size = os.path.getsize(ui_final)
            manifest = {key: data[key] for key in ("current_trade_date", "last_valid_ts", "environment", "schema_version", "snapshot_revision")}
            manifest.update(
                snapshot_captured_ns=captured_ns,
                slot=slot,
                checkpoint=checkpoint,
                ui=projection,
                content_digest=content_digest,
                checkpoint_bytes=cp_size,
                ui_bytes=ui_size,
                checkpoint_digest=cp_digest,
                ui_digest=ui_digest,
            )
            if cold_name:
                manifest.update(
                    cold_history=cold_name,
                    cold_history_digest=cold_digest,
                    cold_history_file_digest=cold_file_digest,
                    cold_history_bytes=cold_size,
                )
            fd, manifest_temp = tempfile.mkstemp(prefix=".hot-pool-manifest-", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(manifest, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            replace_with_retry(manifest_temp, manifest_path)
            manifest_temp = None
        return dict(success=True, nonfinite_count=nonfinite_count,
                    nonfinite_paths=[path for path, _ in nonfinite_paths[:3]],
                    full_json_bytes=full_bytes, ui_json_bytes=ui_bytes,
                    checkpoint_bytes=cp_size,
                    ui_bytes=ui_size,
                    cold_history_bytes=cold_size,
                    revision=revision,
                    error_category="none", pipe_synced=True)
    finally:
        for temporary in (checkpoint_temp, ui_temp, manifest_temp, cold_temp):
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)


def read_snapshot(raw_manifest, directory, ui_only, return_data=False):
    manifest = json.loads(raw_manifest)
    if manifest.get("schema_version") != 3 or "checkpoint" not in manifest:
        return (raw_manifest, manifest) if return_data else raw_manifest
    filename = manifest.get("ui" if ui_only else "checkpoint")
    prefix = "hot_pool_" + str(manifest.get("current_trade_date")) + "."
    if not isinstance(filename, str) or os.path.basename(filename) != filename or not filename.startswith(prefix):
        raise ValueError("invalid checkpoint reference")
    from ats.fusion.shadow_compression import read_bytes_auto
    raw = read_bytes_auto(os.path.join(directory, filename))
    data = json.loads(raw)
    if any(data.get(key) != manifest.get(key) for key in ("snapshot_revision", "current_trade_date", "last_valid_ts", "environment")):
        raise SnapshotBusy("checkpoint generation changed during read")
    data = restore_nonfinite(data)
    cold_name = manifest.get("cold_history")
    if cold_name:
        if not isinstance(cold_name, str) or os.path.basename(cold_name) != cold_name or not cold_name.startswith(prefix):
            raise ValueError("invalid cold_history reference")
        cold_path = os.path.join(directory, cold_name)
        cold_obs = _load_cold_history_cached(cold_path, ui_only)
        hot_obs = data.get("observation_history") or {}
        data["observation_history"] = _merge_cold_and_hot_history(cold_obs, hot_obs, ui_only=ui_only)
        if not return_data:
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    return (raw, data) if return_data else raw


def _read_exact(stream, count):
    first = stream.read(count)
    if len(first) == count:
        return first
    if not first:
        raise EOFError("snapshot worker pipe closed")
    chunks = bytearray(first)
    while len(chunks) < count:
        part = stream.read(count-len(chunks))
        if not part:
            raise EOFError("snapshot worker pipe closed")
        chunks.extend(part)
    return bytes(chunks)


def worker_main():
    incoming, outgoing = sys.stdin.buffer, sys.stdout.buffer
    history_cache = OrderedDict()
    while True:
        try:
            size = struct.unpack("!I", _read_exact(incoming, 4))[0]
            if not size:
                return 0
            if size > 65536:
                raise ValueError("invalid worker header")
            header = json.loads(_read_exact(incoming, size))
            length = int(header["length"])
            if not 0 < length <= 512 * 1024 * 1024:
                raise ValueError("invalid snapshot size")
            frozen = _read_exact(incoming, length)
        except EOFError:
            return 0
        try:
            thaw_start = time.perf_counter()
            if header["codec"] == _CHUNK_CODEC:
                thawed, digest = _decode_history_frame(frozen, history_cache)
            else:
                history_cache.clear()
                digest = hashlib.blake2b(frozen, digest_size=16).hexdigest()
                thawed = thaw(frozen, header["codec"])
            thaw_ms = (time.perf_counter() - thaw_start) * 1000.0
            encode_start = time.perf_counter()
            try:
                if thawed is None:
                    result = dict(success=False, error="history baseline unavailable",
                                  error_category="history_cache_miss", pipe_synced=True)
                else:
                    result = commit_snapshot(
                        thawed, header["directory"], header["is_test"], digest,
                        force_rewrite=bool(header.get("force_rewrite")),
                        captured_ns=header.get("captured_ns"),
                    )
            finally:
                thawed = None
                del thawed
            encode_fsync_ms = (time.perf_counter() - encode_start) * 1000.0
            result.setdefault("pipe_synced", True)
            result.setdefault("worker_pid", os.getpid())
            result.setdefault("thaw_ms", round(thaw_ms, 3))
            result.setdefault("encode_fsync_ms", round(encode_fsync_ms, 3))
            if header["codec"] == _CHUNK_CODEC:
                result["_history_blocks"] = {code: row.digest.hex() for code, row in history_cache.items()}
        except Exception as exc:
            err_cat = "validation_error" if isinstance(exc, ValueError) else "encode_error"
            result = dict(
                success=False,
                error=type(exc).__name__ + ": " + str(exc),
                error_category=err_cat,
                pipe_synced=True,
                worker_pid=os.getpid(),
            )
        finally:
            del frozen  # Do not retain the previous market frame while waiting for the next one.
        encoded = json.dumps(result).encode("utf-8")
        outgoing.write(struct.pack("!I", len(encoded)) + encoded)
        outgoing.flush()


class CodecClient:
    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self._known_history = {}

    def request(self, frozen, codec, directory, is_test, timeout=30, force_rewrite=False, *, captured_ns=None):
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self._known_history = {}
                frozen_runtime = bool(getattr(sys, "frozen", False) or "__compiled__" in globals())
                command = [sys.executable, "--snapshot-worker"] if frozen_runtime else [sys.executable, "-m", "ats.snapshot_codec", "--worker"]
                env = dict(os.environ)
                env["PYTHONPATH"] = os.pathsep.join(os.path.abspath(p) for p in sys.path if p and os.path.isdir(p))
                self.process = subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            process = self.process
            owner_pid = os.getpid()
            worker_pid = process.pid
            pipe_start = time.perf_counter()
            wire_bytes = sent_rows = 0
            for attempt in range(2):
                if isinstance(frozen, _FrozenSnapshot):
                    blocks, changed = frozen.transport(self._known_history)
                    sent_rows += changed
                else:
                    blocks = [frozen]
                length = sum(len(block) for block in blocks)
                wire_bytes += length
                done, response = threading.Event(), {}

                def exchange():
                    try:
                        header_dict = dict(length=length, codec=codec, directory=directory, is_test=is_test,
                                           captured_ns=captured_ns)
                        if force_rewrite:
                            header_dict["force_rewrite"] = True
                        header = json.dumps(header_dict).encode("utf-8")
                        process.stdin.write(struct.pack("!I", len(header)) + header)
                        for block in blocks:
                            process.stdin.write(block)
                        process.stdin.flush()
                        size = struct.unpack("!I", _read_exact(process.stdout, 4))[0]
                        response.update(json.loads(_read_exact(process.stdout, size)))
                    except Exception as exc:
                        response.update(success=False, error=str(exc))
                    finally:
                        done.set()
                threading.Thread(target=exchange, name="HotPoolCodecPipe", daemon=True).start()
                if not done.wait(timeout):
                    process.kill()
                    done.wait(2)
                    response.update(success=False, error="snapshot codec timed out",
                                    error_category="timeout", pipe_synced=False)
                if response.get("error_category") == "history_cache_miss" and attempt == 0:
                    # Retry the same detached frame, never a mix with newer state.
                    self._known_history = {}
                    continue
                break
            known = response.pop("_history_blocks", {})
            self._known_history = ({code: bytes.fromhex(digest) for code, digest in known.items()}
                                   if response.get("success") and isinstance(frozen, _FrozenSnapshot) else {})
            response["wire_bytes"] = wire_bytes
            if isinstance(frozen, _FrozenSnapshot):
                response["history_blocks_sent"] = sent_rows
                response["history_blocks_total"] = len(frozen.history)
            response.setdefault("owner_pid", owner_pid)
            response.setdefault("worker_pid", worker_pid)
            response.setdefault("pipe_ms", round((time.perf_counter() - pipe_start) * 1000.0, 3))
            exit_code = process.poll()
            response["exit_code"] = exit_code
            if not response.get("success"):
                if exit_code is not None and response.get("error_category") != "timeout":
                    response.setdefault("error_category", "worker_crash")
                elif not response.get("pipe_synced", False) and "revision" not in response:
                    response.setdefault("error_category", "pipe_desync")
            if (not done.is_set()
                    or exit_code is not None
                    or (not response.get("pipe_synced", False) and "revision" not in response)):
                # A partial pipe frame must never be consumed by the next request.
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=3)
            return response

    def close(self, timeout: float = 0.1, force: bool = True) -> bool:
        if self.lock.acquire(timeout=max(0.0, float(timeout))):
            try:
                process = self.process
                if process is not None and process.poll() is None:
                    try:
                        process.stdin.write(struct.pack("!I", 0))
                        process.stdin.flush()
                        process.wait(timeout=3)
                    except (OSError, subprocess.TimeoutExpired):
                        process.kill()
                        try:
                            process.wait(timeout=2)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                self._known_history.clear()
                self.process = None
                return True
            finally:
                self.lock.release()
        if not force:
            return False
        # 强制退出路径（如 atexit）：仅终止进程以解除在途管道阻塞，随后再加锁清理共享状态，避免无锁并发修改 _known_history
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        if self.lock.acquire(timeout=1.0):
            try:
                self._known_history.clear()
                self.process = None
            finally:
                self.lock.release()
        return True


client = CodecClient()
atexit.register(client.close)


if __name__ == "__main__" and "--worker" in sys.argv:
    sys.exit(worker_main())

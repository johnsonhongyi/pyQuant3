"""Bound diagnostic checkpoints and coalesce noncritical evaluation writes."""
import gzip
import json
import logging
import os
import tempfile
import threading
import time
from collections import OrderedDict
from ats.archive_policy import ARCHIVE_INTERVAL, archive_window
from ats.persistence_lock import DirectoryBusy, directory_write_lock
from safe_copy import safe_deepcopy

CHECKPOINT_LIMIT = 64
WRITE_INTERVAL = ARCHIVE_INTERVAL
RECOVERY_JOURNAL_NAME = '.ats_archive_recovery.json.gz'
_archive_logger = logging.getLogger('ATS.ArchiveCache')


def recovery_journal_path(root):
    from linkage_storage import runtime_file
    return runtime_file(os.path.join(os.path.abspath(root), 'datacsv', RECOVERY_JOURNAL_NAME),
                        max_bytes=16 * 1024 * 1024, archive=False)


def compact_checkpoints(evaluation):
    removed = 0
    for item in evaluation.get("candidates", {}).values():
        points = item.get("checkpoints", [])
        if not points:
            continue
        evidence_times = set()
        for event in item.get('events', []):
            evidence_times.add(event.get('observed_at'))
            evidence_times.add((event.get('evidence') or {}).get('first_observed_at'))
        anchors, critical, daily_last, seen = set(), set(), {}, set()
        for index, point in enumerate(points):
            stamp = str(point.get('observed_at', ''))
            day = stamp[:10]
            if day not in daily_last:
                anchors.add(index)
            daily_last[day] = index
            if stamp in evidence_times or point.get('kind'):
                critical.add(index)
            for proof in ('sustained_high', 'verified_vwap_rise'):
                if point.get(proof) and (day, proof) not in seen:
                    anchors.add(index)
                    seen.add((day, proof))
        anchors.update(daily_last.values())
        # Evidence referenced by an event must survive; never fill the remainder with ticks.
        anchors = critical | set(sorted(anchors - critical)[-max(0, CHECKPOINT_LIMIT - len(critical)):]
                                 if len(critical) < CHECKPOINT_LIMIT else [])
        kept = [points[index] for index in sorted(anchors)]
        if len(kept) == len(points):
            continue
        summary = item.setdefault("checkpoint_summary", {})
        summary["compacted_count"] = int(summary.get("compacted_count", 0)) + len(points) - len(kept)
        summary["first_observed_at"] = summary.get("first_observed_at") or points[0].get("observed_at")
        summary["last_observed_at"] = points[-1].get("observed_at")
        summary["has_vwap_observation"] = (bool(summary.get("has_vwap_observation"))
                                           or any(p.get("vwap") is not None for p in points))
        highs = [float(p["high"]) for p in points if isinstance(p.get("high"), (int, float))]
        if highs:
            previous_high = summary.get('max_high')
            summary["max_high"] = max(highs + ([float(previous_high)] if isinstance(previous_high, (int, float)) else []))
        item["checkpoints"] = kept
        removed += len(points) - len(kept)
    return removed


def _actual_archive_path(path):
    gz_path = path + '.gz'
    if os.path.exists(gz_path):
        return gz_path
    if os.path.exists(path):
        return path
    return None


def _merge_dict_from_disk(path, value):
    if not isinstance(value, dict):
        return None
    actual = _actual_archive_path(path)
    if not actual:
        return None
    try:
        opener = gzip.open if actual.endswith('.gz') else open
        with opener(actual, 'rt', encoding='utf-8') as sf:
            disk_val = json.load(sf)
        if isinstance(disk_val, dict):
            merged = dict(disk_val)
            merged.update(value)
            return merged
    except Exception:
        pass
    return None


def _version(path):
    try:
        actual = _actual_archive_path(path) or path
        stat = os.stat(actual)
        return actual, stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def merge_evaluations(previous, value):
    """Merge concurrent archive batches without losing events or delivery receipts."""
    if not isinstance(previous, dict) or previous.get('config_hash') != value.get('config_hash'):
        return value
    for code, older in previous.get('candidates', {}).items():
        if code not in value.setdefault('candidates', {}):
            value['candidates'][code] = safe_deepcopy(older)
            continue
        current = value['candidates'][code]
        old_points, new_points = older.get('checkpoints', []), current.get('checkpoints', [])
        if old_points and (not new_points or str(old_points[-1].get('observed_at')) > str(new_points[-1].get('observed_at'))):
            current['candidate'] = safe_deepcopy(older.get('candidate', {}))
        points = {str(p.get('observed_at', '')): p for p in old_points + new_points}
        current['checkpoints'] = [points[key] for key in sorted(points)]
        events = {}
        for event in older.get('events', []) + current.get('events', []):
            key = event.get('event_id') or json.dumps({k: v for k, v in event.items() if k != 'delivered'}, sort_keys=True)
            prior = events.get(key, {})
            events[key] = dict(event, delivered=True) if prior.get('delivered') or event.get('delivered') else event
        current['events'] = list(events.values())
        old_summary = older.get('checkpoint_summary', {})
        summary = current.setdefault('checkpoint_summary', {})
        summary['has_vwap_observation'] = bool(summary.get('has_vwap_observation') or old_summary.get('has_vwap_observation'))
        summary['compacted_count'] = max(summary.get('compacted_count', 0), old_summary.get('compacted_count', 0))
        if old_summary.get('max_high') is not None:
            summary['max_high'] = max(summary.get('max_high') or old_summary['max_high'], old_summary['max_high'])
    compact_checkpoints(value)
    return value


class EvaluationStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._cache = OrderedDict()
        self._started = False
        self._flush_lock = threading.Lock()
        self._recovery_lock = threading.Lock()
        self._recovery_path = None
        self._recovery_active = False
        self._recovery_unresolved = []
        self._recovery_load_error = False
        self._last_busy_warning = {}

    @staticmethod
    def _latest_write_ts(path):
        try:
            actual = _version(path)
            stamp = actual[1] / 1e9 if actual else 0
            if os.path.isdir(path + '.parts'):
                with os.scandir(path + '.parts') as files:
                    latest = max((item.path for item in files if item.name.endswith('.jsonl.gz')), default=None)
                if latest:
                    stamp = max(stamp, os.stat(latest).st_mtime)
            return stamp
        except OSError:
            return 0

    @classmethod
    def _saved_close_day(cls, path):
        from datetime import datetime, timedelta, timezone
        try:
            stamp = cls._latest_write_ts(path)
            if not stamp:
                return None
            saved = datetime.fromtimestamp(stamp, timezone(timedelta(hours=8)))
            return saved.strftime('%Y-%m-%d') if saved.hour >= 15 else None
        except OSError:
            return None

    def _remember(self, path, entry):
        if path not in self._cache and len(self._cache) >= 128:
            clean = next((key for key, value in self._cache.items() if not value.get('dirty')), None)
            if clean is None:
                return self._capacity_rejected('128 dirty paths')
            if clean is not None:
                del self._cache[clean]
        self._cache[path] = entry
        self._cache.move_to_end(path)
        return True

    def _capacity_rejected(self, reason):
        now = time.monotonic()
        if now - getattr(self, '_last_capacity_warning', float('-inf')) >= 300:
            self._last_capacity_warning = now
            import logging
            logging.getLogger('ATS.ArchiveCache').error(
                'Archive update rejected; existing pending data retained: %s', reason)
        return False

    def read(self, path, default):
        return self._read_internal(path, default, extractor=None)

    def inspect(self, path, default, extractor):
        """Project a published snapshot without mutating it or returning mutable aliases."""
        return self._read_internal(path, default, extractor=extractor)

    def _read_internal(self, path, default, extractor=None):
        path = os.path.abspath(path)
        version = _version(path)
        val_to_copy = None
        need_disk_read = False
        with self._lock:
            entry = self._cache.get(path)
            if entry and (entry.get('dirty') or time.monotonic() < entry.get('next_check', 0)):
                self._cache.move_to_end(path)
                val_to_copy = default if entry.get('missing') else entry['value']
            elif entry and entry["version"] == version:
                entry['next_check'] = time.monotonic() + WRITE_INTERVAL
                val_to_copy = default if entry.get('missing') else entry['value']
            else:
                need_disk_read = True

        # Writers replace the published value. Neither copying nor scanning needs the store lock.
        if not need_disk_read:
            return extractor(val_to_copy) if extractor is not None else safe_deepcopy(val_to_copy)

        # 锁外加载磁盘与解压解析，彻底避免长持锁阻塞其他读写者
        try:
            actual = version[0] if version else path
            opener = gzip.open if actual.endswith('.gz') else open
            with opener(actual, "rt", encoding="utf-8") as stream:
                value = json.load(stream)
            is_eval = os.path.basename(path).startswith('next_day_anomaly_eval_')
            compacted = compact_checkpoints(value) if is_eval else 0
            missing = False
        except (OSError, ValueError, TypeError):
            value = None
            compacted = 0
            missing = True

        disk_close_day = self._saved_close_day(path) if not missing else None
        with self._lock:
            current_entry = self._cache.get(path)
            if current_entry and current_entry.get('dirty'):
                val_to_return = current_entry['value']
            elif missing:
                self._remember(path, dict(version=version, value=None, missing=True,
                    last_write=time.monotonic(), dirty=False, close_date=None,
                    next_check=time.monotonic() + WRITE_INTERVAL))
                val_to_return = default
            else:
                entry = dict(version=version, value=value,
                    last_write=time.monotonic(), dirty=bool(compacted), close_date=disk_close_day,
                    next_check=time.monotonic() + WRITE_INTERVAL)
                if compacted:
                    from next_day_anomaly_watch import _persist_archive
                    entry['writer'] = _persist_archive
                self._remember(path, entry)
                if compacted and not self._started:
                    self._started = True
                    threading.Thread(target=self._flush_loop, daemon=True, name='ATS-ArchiveCache').start()
                val_to_return = value
        return extractor(val_to_return) if extractor is not None else safe_deepcopy(val_to_return)

    def peek(self, path, default=None):
        """Read only this process's memory; safe for GUI callers."""
        with self._lock:
            entry = self._cache.get(os.path.abspath(path))
            val = default if not entry or entry.get('missing') else entry['value']
        return safe_deepcopy(val)

    def put(self, path, value, writer, on_commit=None):
        path = os.path.abspath(path)
        # 🛡️ 剪枝前置：若为评估文件，在深拷贝前先执行 compact_checkpoints 裁剪历史 checkpoints，消除成千上万无用节点
        if os.path.basename(path).startswith('next_day_anomaly_eval_') and isinstance(value, dict):
            compact_checkpoints(value)
        val_prepared = safe_deepcopy(value)
        if os.path.basename(path).startswith('next_day_anomaly_eval_'):
            compact_checkpoints(val_prepared)

        # 锁外预查文件版本与收盘日，消除锁内 stat 调用
        pre_version = _version(path)
        pre_close_day = self._saved_close_day(path)

        with self._lock:
            entry = self._cache.get(path)
            if entry is None:
                entry = dict(version=pre_version, last_write=time.monotonic(), close_date=pre_close_day)
            if entry.pop('missing', False) or entry.get('value') != val_prepared:
                entry.update(value=val_prepared, dirty=True)
            entry['writer'] = writer
            if on_commit is not None:
                entry['on_commit'] = on_commit
            if not self._remember(path, entry):
                return False
            if not self._started:
                self._started = True
                threading.Thread(target=self._flush_loop, daemon=True, name='ATS-ArchiveCache').start()
            already_saved = (on_commit is not None and not entry.get('dirty')
                             and entry.get('version') is not None)
        if already_saved:
            on_commit(safe_deepcopy(val_prepared))

    def append(self, path, value, writer, coalesce_key=None):
        path = os.path.abspath(path)
        val_copy = safe_deepcopy(value)
        # 锁外预查文件版本与收盘日，消除锁内 stat 调用
        pre_version = _version(path)
        pre_close_day = self._saved_close_day(path)

        with self._lock:
            entry = self._cache.get(path)
            if entry is None:
                entry = dict(version=pre_version, value=[], last_write=time.monotonic(), close_date=pre_close_day)
            records = list(entry.setdefault('value', []))
            indices = dict(entry.setdefault('coalesced', {}))
            if coalesce_key is not None and coalesce_key in indices:
                records[indices[coalesce_key]] = val_copy
            else:
                if coalesce_key is not None:
                    indices[coalesce_key] = len(records)
                if len(records) >= 4096:
                    return self._capacity_rejected('4096 pending records')
                records.append(val_copy)
            entry['value'] = records
            entry['coalesced'] = indices
            entry.update(dirty=True, writer=writer, kind='append')
            if not self._remember(path, entry):
                return False
            if not self._started:
                self._started = True
                threading.Thread(target=self._flush_loop, daemon=True, name='ATS-ArchiveCache').start()

    def buffered_records(self, path):
        with self._lock:
            val = self._cache.get(os.path.abspath(path), {}).get('value', [])
        return safe_deepcopy(val)

    def _flush_loop(self):
        while True:
            time.sleep(30)
            self.flush()

    def flush(self, timeout_sec=0.0, require_clean=False, force=False):
        """Flush closing checkpoints; force allows shutdown checkpoint flush."""
        if not force and archive_window()[0] != 'close':
            return False
        if not self._flush_lock.acquire(timeout=max(0.0, float(timeout_sec))):
            return False
        try:
            flushed = self._flush_pending(force=force)
            if not flushed:
                return False
            if require_clean:
                with self._lock:
                    return not any(entry.get('dirty') for entry in self._cache.values())
            return True
        finally:
            self._flush_lock.release()

    def trim_clean_cache(self, force_flush: bool = True) -> int:
        """
        盘后内存瘦身：先将脏条目 flush 落盘，再驱逐所有干净 (dirty == False) 缓存条目。
        """
        try:
            self.flush(timeout_sec=2.0, require_clean=False, force=force_flush)
        except Exception:
            pass
        evicted = 0
        with self._lock:
            clean_keys = [k for k, v in self._cache.items() if not v.get('dirty')]
            for k in clean_keys:
                self._cache.pop(k, None)
                evicted += 1
        return evicted

    def persist_recovery(self, recovery_path=None, timeout_sec=5.0):
        """Durably spool dirty JSON archives without bypassing the archive checkpoint gate."""
        recovery_path = recovery_path or self._recovery_path
        if not recovery_path:
            return False
        recovery_path = os.path.abspath(recovery_path)
        self._recovery_path = recovery_path
        if not self._recovery_lock.acquire(timeout=max(0.0, float(timeout_sec))):
            return False
        temporary = None
        try:
            with self._lock:
                dirty = [(path, safe_deepcopy(entry['value']), entry.get('kind'),
                          list(entry.get('coalesced', {}).items()), entry.get('version'))
                         for path, entry in self._cache.items() if entry.get('dirty')]
                unresolved = safe_deepcopy(self._recovery_unresolved)
                load_error = self._recovery_load_error
            if load_error:
                return False
            if not dirty and not unresolved:
                try:
                    os.remove(recovery_path)
                except FileNotFoundError:
                    pass
                self._recovery_active = False
                return True

            entries = unresolved
            for path, value, kind, coalesced, version in dirty:
                entries.append({
                    'path': path,
                    'value': value,
                    'base_version': list(version) if version else None,
                    'kind': kind,
                    'coalesced': coalesced,
                })
            directory = os.path.dirname(recovery_path)
            os.makedirs(directory, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix='.ats_archive_recovery_', dir=directory)
            with os.fdopen(fd, 'wb') as raw:
                with gzip.GzipFile(fileobj=raw, mode='wb', compresslevel=3) as packed:
                    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'), allow_nan=False)
                    for chunk in encoder.iterencode({'format_version': 1, 'entries': entries}):
                        packed.write(chunk.encode('utf-8'))
                raw.flush()
                os.fsync(raw.fileno())
            from ats.persistence_lock import replace_with_retry
            replace_with_retry(temporary, recovery_path)
            temporary = None
            self._recovery_active = True
            return True
        except Exception:
            import logging
            logging.getLogger('ATS.ArchiveCache').exception(
                'Could not persist dirty archive recovery journal: %s', recovery_path)
            return False
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass
            self._recovery_lock.release()

    def restore_recovery(self, recovery_path):
        """Restore a prior shutdown journal into the cache for the next permitted checkpoint."""
        recovery_path = os.path.abspath(recovery_path)
        self._recovery_path = recovery_path
        if not os.path.isfile(recovery_path):
            return 0
        try:
            with gzip.open(recovery_path, 'rt', encoding='utf-8') as source:
                payload = json.load(source)
            if payload.get('format_version') != 1 or not isinstance(payload.get('entries'), list):
                raise ValueError('unsupported archive recovery journal')
            from ats.storage_archive import write_json_gzip, append_jsonl_gzip
        except Exception:
            import logging
            logging.getLogger('ATS.ArchiveCache').exception(
                'Could not load dirty archive recovery journal: %s', recovery_path)
            with self._lock:
                self._recovery_load_error = True
                self._recovery_active = True
            return 0

        restored = 0
        stale_entry = False
        invalid_entry = False
        unresolved = []
        for item in payload['entries']:
            try:
                raw_path = item['path']
                if not os.path.isabs(raw_path) or 'value' not in item:
                    raise ValueError('invalid recovery entry')
                path = os.path.abspath(raw_path)
                value = item['value']
                expected = item.get('base_version')
                current = _version(path)
                expected = tuple(expected) if expected is not None else None
                if current != expected:
                    merged = _merge_dict_from_disk(path, value)
                    if merged is not None:
                        value = merged
                        expected = current
                    else:
                        stale_entry = True
                        unresolved.append(item)
                        continue
                with self._lock:
                    existing = self._cache.get(path)
                    if existing and existing.get('dirty'):
                        stale_entry = True
                        unresolved.append(item)
                        continue
                    kind = item.get('kind')
                    if 'kind' not in item and path.lower().endswith('.jsonl') and isinstance(value, list):
                        kind = 'append'
                    if kind not in (None, 'append'):
                        raise ValueError('unsupported recovery entry kind')
                    coalesced = {}
                    if kind == 'append':
                        if not isinstance(value, list):
                            raise ValueError('invalid append recovery value')
                        for key, index in item.get('coalesced', []):
                            if isinstance(key, list):
                                key = tuple(key)
                            if not isinstance(index, int) or not 0 <= index < len(value):
                                raise ValueError('invalid recovery coalesce index')
                            coalesced[key] = index
                    if kind == 'append':
                        writer = append_jsonl_gzip
                    elif os.path.basename(path).startswith('next_day_anomaly_'):
                        from next_day_anomaly_watch import _persist_archive
                        writer = _persist_archive
                    else:
                        writer = write_json_gzip
                    remembered = self._remember(path, dict(
                        version=current,
                        value=value,
                        writer=writer,
                        kind=kind,
                        coalesced=coalesced,
                        last_write=time.monotonic() - WRITE_INTERVAL,
                        close_date=self._saved_close_day(path),
                        dirty=True,
                    ))
                    if not remembered:
                        raise ValueError('recovery cache capacity exceeded')
                    if not self._started:
                        self._started = True
                        threading.Thread(target=self._flush_loop, daemon=True,
                                         name='ATS-ArchiveCache').start()
                restored += 1
            except Exception:
                invalid_entry = True
                unresolved.append(item)

        with self._lock:
            self._recovery_unresolved = unresolved
            self._recovery_load_error = False
            self._recovery_active = bool(restored or unresolved)
        if unresolved:
            import logging
            logging.getLogger('ATS.ArchiveCache').error(
                'Recovery retained %d conflicting or invalid entries in %s',
                len(unresolved), recovery_path)
        return restored

    def _flush_pending(self, force=False):
        success = True
        if archive_window()[0] != 'close':
            return False
        busy_checkpoints = set()
        for path, value in self.pending(force=force):
            if not force and archive_window()[0] is None:
                break
            checkpoint_dir = os.path.join(os.path.dirname(path), '.archive-checkpoint')
            checkpoint_key = os.path.normcase(checkpoint_dir)
            if checkpoint_key in busy_checkpoints:
                continue
            if not force:
                stamp = self._latest_write_ts(path)
                if stamp and time.time() - stamp < WRITE_INTERVAL:
                    continue
            with self._lock:
                entry = self._cache.get(path, {})
                writer = entry.get('writer')
                on_commit = entry.get('on_commit')
                expected_version = entry.get('version')
                entry_kind = entry.get('kind')
            if writer is None:
                success = False
                continue
            checkpoint_acquired = False
            try:
                with directory_write_lock(checkpoint_dir):
                    checkpoint_acquired = True
                    window, day = archive_window()
                    if window != 'close':
                        success = False
                        break
                    if not force:
                        stamp = self._latest_write_ts(path)
                        if stamp and time.time() - stamp < WRITE_INTERVAL:
                            continue
                    current_ver = _version(path)
                    resolved_from = None
                    if (entry_kind != 'append'
                            and not os.path.basename(path).startswith('next_day_anomaly_eval_')
                            and current_ver != expected_version):
                        merged = _merge_dict_from_disk(path, value)
                        if merged is not None:
                            resolved_from = value
                            value = merged
                        else:
                            now_mono = time.monotonic()
                            should_warn = False
                            with self._lock:
                                cached_entry = self._cache.get(path)
                                if cached_entry is not None:
                                    last_warn = cached_entry.get('_last_conflict_warn', 0)
                                    if now_mono - last_warn >= 300:
                                        cached_entry['_last_conflict_warn'] = now_mono
                                        should_warn = True
                                else:
                                    should_warn = True
                            if should_warn:
                                _archive_logger.error(
                                    'Archive conflict retained for recovery: %s', path)
                            success = False
                            continue
                    original = safe_deepcopy(value) if os.path.basename(path).startswith('next_day_anomaly_eval_') else None
                    written = writer(path, value)
                    if written is False:
                        success = False
                        continue  # Keep dirty data and receipts available for retry.
                    self.committed(path, value, written is not False, original=original, resolved_from=resolved_from)
                if on_commit is not None and written is not False:
                    on_commit(value)
            except DirectoryBusy:
                success = False
                busy_dir = os.path.dirname(path) if checkpoint_acquired else checkpoint_dir
                if not checkpoint_acquired:
                    busy_checkpoints.add(checkpoint_key)
                busy_key = os.path.normcase(busy_dir)
                now = time.monotonic()
                if now - self._last_busy_warning.get(busy_key, float('-inf')) >= 300:
                    self._last_busy_warning[busy_key] = now
                    _archive_logger.warning('Archive deferred (write lock busy): directory=%s path=%s', busy_dir, path)
            except Exception:
                success = False
                _archive_logger.exception('Archive deferred: %s', path)
        return success

    def committed(self, path, value, written=True, original=None, resolved_from=None):
        path = os.path.abspath(path)
        new_version = _version(path)
        while True:
            with self._lock:
                entry = self._cache.get(path)
                if entry is None:
                    return
                current_value = entry['value']
                kind = entry.get('kind')
                coalesced = entry.get('coalesced', {})

            # Cache values are immutable after publication. Build the replacement snapshot outside
            # the global lock, then publish only if no concurrent writer replaced this value.
            if kind == 'append':
                records = current_value
                kept = [index for index, record in enumerate(records)
                        if index >= len(value) or record != value[index]]
                remap = {old: new for new, old in enumerate(kept)}
                new_coalesced = {key: remap[index] for key, index in coalesced.items()
                                 if index in remap}
                new_value = [records[index] for index in kept]
                compare_value = []
            elif original is not None:
                if current_value == original:
                    new_value = safe_deepcopy(value)
                else:
                    new_value = safe_deepcopy(current_value)
                    merge_evaluations(value, new_value)
                compare_value = value
            elif resolved_from is not None:
                if current_value == resolved_from:
                    new_value = safe_deepcopy(value)
                else:
                    new_value = current_value
                compare_value = value
            else:
                new_value = current_value
                compare_value = value

            dirty = new_value != compare_value
            window, day = archive_window()
            with self._lock:
                current_entry = self._cache.get(path)
                if current_entry is not entry:
                    if current_entry is None:
                        return
                    continue
                if current_entry['value'] is not current_value:
                    continue
                if kind == 'append':
                    current_entry['coalesced'] = new_coalesced
                current_entry.update(value=new_value, version=new_version,
                    last_write=time.monotonic(), next_check=time.monotonic() + WRITE_INTERVAL,
                    dirty=dirty)
                if window == 'close' and written:
                    current_entry['close_date'] = day
                break
        if self._recovery_active:
            self.persist_recovery(timeout_sec=5.0)

    def pending(self, force=False):
        with self._lock:
            raw_items = []
            window, day = archive_window()
            if window is None and not force:
                return raw_items
            for path, entry in self._cache.items():
                due = (window == 'close' and (entry.get('close_date') != day
                       or time.monotonic() - entry.get('last_write', 0) >= WRITE_INTERVAL))
                if entry.get("dirty") and due:
                    raw_items.append((path, entry["value"]))
        # ⚡ 锁外执行 deepcopy，消除大归档复制期间持有缓存全局锁阻塞其他操作；COW保证锁外深拷贝无并发修改撕裂
        return [(p, safe_deepcopy(v)) for p, v in raw_items]

    def paths(self, pattern):
        import fnmatch
        import glob
        paths = {os.path.abspath(p[:-3] if p.endswith('.gz') else p)
                 for p in glob.glob(pattern) + glob.glob(pattern + '.gz')}
        with self._lock:
            paths.update(p for p in self._cache if fnmatch.fnmatch(p, os.path.abspath(pattern)))
        return sorted(paths)


evaluation_store = EvaluationStore()

import atexit
atexit.register(evaluation_store.persist_recovery)
atexit.register(evaluation_store.flush)

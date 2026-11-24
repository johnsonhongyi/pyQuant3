"""Opt-in bounded stage timings; no disk I/O on the measured threads."""
import math
import os
import threading
import time
from collections import deque
from contextlib import contextmanager

ENABLED = os.environ.get("ATS_PERF", "0") == "1"
_samples = deque(maxlen=10000)
_lock = threading.Lock()
_active_stages = {}

_FRAME_FIELDS = (
    "sync_session", "source_version", "ver", "trade_date", "sector_version",
    "_ipc_packet_type", "_ats_receive_seq", "_ats_ui_revision",
    "_ats_received_ns", "_ats_queued_ns", "_ats_accepted_ns",
    "_ats_receive_perf_ns", "_ats_mailbox_perf_ns", "_ats_accept_perf_ns",
    "source_wall_ns", "source_clock_host", "_ats_shared_wall_clock", "sector_revision",
)


def frame_metadata(frame):
    attrs = frame if isinstance(frame, dict) else getattr(frame, "attrs", {})
    metadata = {key: attrs[key] for key in _FRAME_FIELDS if attrs.get(key) is not None}
    if "_ipc_packet_type" not in metadata and attrs.get("type"):
        metadata["_ipc_packet_type"] = attrs["type"]
    return metadata


def active_stage(thread_id):
    return _active_stages.get(thread_id)


def record_source_age(stage, frame, **values):
    """Record TK package age only when both endpoints share a verified host clock."""
    if not ENABLED:
        return
    meta = frame_metadata(frame)
    source = meta.get("source_wall_ns")
    if meta.get("_ats_shared_wall_clock") and isinstance(source, int):
        age = (time.time_ns() - source) / 1e6
        if age >= 0:
            record(stage, age, meta, **values)
        else:
            record('ipc.source_clock_discontinuity', 0, meta, delta_ms=age, **values)


def record(stage, elapsed_ms, frame=None, **values):
    if not ENABLED:
        return
    attrs = frame_metadata(frame)
    sample = dict(stage=stage, elapsed_ms=elapsed_ms, mono_ns=time.monotonic_ns(),
                  session=attrs.get("sync_session"), version=attrs.get("source_version"))
    sample.update(attrs)
    sample.update(values)
    with _lock:
        _samples.append(sample)


@contextmanager
def measure(stage, frame=None, **values):
    if not ENABLED:
        yield
        return
    started = time.perf_counter()
    ident = threading.get_ident()
    previous = _active_stages.get(ident)
    _active_stages[ident] = stage
    try:
        yield
    finally:
        try:
            record(stage, (time.perf_counter() - started) * 1000, frame, **values)
        finally:
            if previous is None:
                _active_stages.pop(ident, None)
            else:
                _active_stages[ident] = previous


def snapshot():
    with _lock:
        samples = list(_samples)
    grouped = {}
    for sample in samples:
        grouped.setdefault(sample["stage"], []).append(sample["elapsed_ms"])
    summary = {}
    for stage, values in grouped.items():
        values.sort()
        summary[stage] = dict(count=len(values), max_ms=values[-1], **{
            f"p{p}_ms": values[math.ceil(len(values) * p / 100) - 1] for p in (50, 95, 99)})
    return {"enabled": ENABLED, "capacity": _samples.maxlen, "summary": summary, "samples": samples}

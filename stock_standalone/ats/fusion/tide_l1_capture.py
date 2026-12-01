"""Read-only Tide quote capture shared by the live worker and offline replay."""
import gzip
import json
import logging
import os
from pathlib import Path
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

from ats.fusion.market_tide import TideDay, _frame_trade_dates
from ats.resonance_funnel import _extract_regime_stage

log = logging.getLogger(__name__)
DEPTH_FIELDS = (
    ('ask1', 's1_p', 'a1_p', 'a1', 'sell'), ('ask1_vol', 'ask_vol1', 'ask1_volume', 's1_v', 'a1_v'),
    ('bid1', 'b1_p', 'b1', 'buy'), ('bid1_vol', 'bid_vol1', 'bid1_volume', 'b1_v'),
)
CAPTURE_COLUMNS = (
    'ticktime', 'trade_date', 'dt', 'trade', 'close', 'price', 'open', 'low', 'high', 'volume', 'vol',
    'vol_ratio', 'amount', 'amount_yuan', 'last_close', 'lastp1d', 'llastp', 'pre_close',
    *(key for keys in DEPTH_FIELDS for key in keys),
)


def extract_book(frame, now, day, start):
    ticks = frame['ticktime']
    if pd.api.types.is_numeric_dtype(ticks):
        stamps = ticks.where(ticks < 1e12, ticks / 1000).to_numpy(dtype=float)
    else:
        stamps = start + TideDay._parse_tick_seconds(ticks, day, start, trade_dates=_frame_trade_dates(frame))
    book = {}
    valid = np.flatnonzero(np.isfinite(stamps) & (stamps <= now) & (now - stamps <= 25))
    if len(valid) == 0:
        return book
    for keys in DEPTH_FIELDS:
        column = next((key for key in keys if key in frame), None)
        values = pd.to_numeric(frame[column].iloc[valid], errors='coerce').to_numpy(dtype=float) if column else np.zeros(len(valid))
        for index, value in zip(valid, values):
            code = str(frame.index[index])
            fields = book.setdefault(code, {'ts': float(stamps[index])})
            fields[keys[0]] = float(value) if np.isfinite(value) and value > 0 else 0.0
    return book


class TideL1Recorder:
    """Keep capture off the strategy and bus threads with one write in flight."""

    def __init__(self, root=None, *, enabled=None):
        self.root = root
        if enabled is None:
            env_flag = os.environ.get('PYQUANT_TIDE_L1_CAPTURE', '').strip().lower()
            self.enabled = (root is not None) or (env_flag in ('1', 'true', 'yes', 'on'))
        else:
            self.enabled = bool(enabled)
        self.executor = None
        self.pending = None
        self.last_sample = float('-inf')
        self.last_warning = float('-inf')
        self.day = None
        self.is_trading_day = False
        self.last_written_day = None

    def offer(self, frame, now=None):
        now = time.time() if now is None else now
        local = time.localtime(now)
        minute = local.tm_hour * 60 + local.tm_min
        if not (570 <= minute <= 690 or 780 <= minute <= 900):
            return
        if now - self.last_sample < 12:
            return
        day = time.strftime('%Y-%m-%d', local)
        if day != self.day:
            from JohnsonUtil import commonTips as cct

            self.is_trading_day = bool(cct.get_day_istrade_date(day))
            self.day = day
        if not self.is_trading_day:
            return
        if not self.enabled:
            self.last_sample = now
            return
        if 'ticktime' not in frame or (self.pending is not None and not self.pending.done()):
            if now - self.last_warning >= 60:
                log.warning('潮汐 L1 采样缺口 day=%s ticktime=%s writer_busy=%s',
                            day, 'ticktime' in frame, bool(self.pending and not self.pending.done()))
                self.last_warning = now
            return
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='TideL1Recorder')
        snapshot = frame.loc[:, [col for col in CAPTURE_COLUMNS if col in frame]].copy()
        self.pending = self.executor.submit(self._write, snapshot, now, day)
        self.last_sample = now

    def _write(self, frame, now, day):
        try:
            if self.root is None:
                from sys_utils import get_app_root

                self.root = Path(get_app_root()) / 'logs' / 'signal_tracking' / 'v3-shadow' / 'l1'
            start = time.mktime(time.strptime(day, '%Y-%m-%d'))
            book = extract_book(frame, now, day, start)
            path = write_batch(self.root, frame, now, day, book, None, None, None, f'tk-bus-{os.getpid()}')
            if self.last_written_day != day:
                log.info('潮汐 L1 首批已录制 rows=%d fresh=%d path=%s', len(frame), len(book), path)
                self.last_written_day = day
        except Exception:
            log.exception('潮汐 L1 写入失败 day=%s', day)

    def close(self):
        if self.executor is not None:
            self.executor.shutdown(wait=False)


def write_batch(root, frame, now, day, book, roles, regime, veto, source):
    from ats.fusion.iteration import _atomic_json

    directory = Path(root) / day
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        'schema': 1, 'day': day, 'received_at': now, 'source': source,
        'frame': json.loads(frame.to_json(orient='split', date_format='iso', date_unit='ms',
                                         double_precision=15)),
        'frame_dates': {key: str(frame.attrs[key])[:10] for key in ('trade_date', '_ipc_quote_trade_date')
                        if frame.attrs.get(key)},
        'book': book,
        'capacity_core': [code for code, role in (roles or {}).items() if role.get('is_capacity_core')],
        'regime': _extract_regime_stage(regime),
        'veto': {code: (float(ts), str(reason)) for code, (ts, reason) in (veto or {}).items()},
    }
    path = directory / f'{round(now * 1_000_000):016d}-{source}.json.gz'
    _atomic_json(str(path), payload, compressed=True)
    return path


def read_batch(path):
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        payload = json.load(stream)
    if payload['schema'] != 1:
        raise ValueError(f"Unsupported Tide capture schema {payload['schema']}")
    payload['frame'] = pd.DataFrame(**payload['frame'])
    payload['frame'].attrs.update(payload.get('frame_dates', {}))
    return payload

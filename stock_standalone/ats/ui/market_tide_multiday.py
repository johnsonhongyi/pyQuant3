# -*- coding: utf-8 -*-
"""只读多日潮汐回放；逐日模型和信号始终保持隔离。"""
from __future__ import annotations

import datetime
import logging
import threading
from collections import Counter
from dataclasses import dataclass

import numpy as np
from PyQt6.QtCore import QObject, QPointF, QRectF, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
                             QSlider, QVBoxLayout, QWidget)

from ats.fusion.market_tide import MINUTES, SPLIT, TideDay, minute_label, read_industry_map, read_roster_and_anchors
from ats.fusion.replay import default_cache_path, load_minute_cache
from sys_utils import get_app_root

try:
    from ats.ui.styles import load_config_node as _load_cfg_node
    from ats.ui.styles import save_config_nodes as _save_cfg_nodes
except Exception:
    _load_cfg_node = _save_cfg_nodes = None

log = logging.getLogger(__name__)

MARKET_SECTOR_KEY = '__MARKET__'
MARKET_SECTOR_LABEL = '全市场整体'
_MULTIDAY_CFG_NODE = 'market_tide_multiday_ui_v1'

METRICS = (
    ('VWAP水平尺', 'vwap_bias'),
    ('当日潮汐%', 'tide_level'),
    ('低洼弹升%', 'lift'),
    ('5m动能', 'heat_smooth'),
    ('量价代理', 'flow'),
    ('当日涨幅', 'day_pct'),
)
_ARRAY_KEYS = tuple(dict.fromkeys([key for _, key in METRICS] + ['day_pct', 'tide_level']))
_CHAIN_METRICS = {'vwap_bias', 'tide_level', 'day_pct'}
STOCK_TRACK_KEYS = ('day_pct_stock', 'vwap_bias_stock', 'strength', 'cum_strength')
REPLAY_OPENING_MINUTES = 15
LIVE_WATER_METRICS = ('vwap_bias', 'tide_level')
LIVE_WATER_DEFAULT_DAYS = 4
LIVE_WATER_MAX_DAYS = 10


def opening_bridges(ticks, values, cursor):
    """仅生成跨日绘图虚线，开盘缺样期间沿用相邻交易日尾部的观测值。"""
    n = len(MINUTES)
    observed = np.isfinite(values) & (ticks <= cursor)
    slots, levels = ticks[observed], values[observed]
    if not len(slots):
        return
    days, minutes = np.divmod(slots, n)
    boundary = (np.diff(days) == 1) & (minutes[:-1] >= n - REPLAY_OPENING_MINUTES)
    boundary &= minutes[1:] < REPLAY_OPENING_MINUTES
    for i in np.flatnonzero(boundary):
        yield slots[i], levels[i], slots[i + 1], levels[i + 1]
    day, minute = divmod(int(cursor), n)
    if (day == days[-1] + 1 and minute < REPLAY_OPENING_MINUTES
            and minutes[-1] >= n - REPLAY_OPENING_MINUTES):
        yield slots[-1], levels[-1], cursor, levels[-1]


def trading_days(start, end, is_trade_day):
    first = datetime.date.fromisoformat(start)
    last = datetime.date.fromisoformat(end)
    if first > last:
        return ()
    days = []
    while first <= last:
        day = first.isoformat()
        if is_trade_day(day):
            days.append(day)
        first += datetime.timedelta(days=1)
    return tuple(days)


def sample_quality(model):
    """按真实入库报价统计；采样分钟不等于应有逐分钟行情。"""
    last = max(-1, int(model.latest))
    observed = model.stamps[:last + 1] >= 0
    return (int(np.count_nonzero(observed.any(axis=1))),
            int(np.count_nonzero(observed.any(axis=0))), len(model.codes))


def _market_mean_series(matrix):
    """按分钟计算全市场有效板块均值，忽略全 NaN 行以避免告警。"""
    arr = np.asarray(matrix, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[1] == 0:
        return np.full(len(MINUTES), np.nan, dtype=np.float64)
    valid = np.isfinite(arr)
    counts = valid.sum(axis=1)
    sums = np.where(valid, arr, 0.0).sum(axis=1)
    out = np.full(arr.shape[0], np.nan, dtype=np.float64)
    mask = counts > 0
    out[mask] = sums[mask] / counts[mask]
    return out


def load_days(days, cache, root, include_industry=True, enable_tdx=False, cancelled=None, progress=None):
    """逐日独立计算，保留板块和个股展示所需的矩阵。"""
    result = []
    industry = read_industry_map() if include_industry else {}
    for index, day in enumerate(days):
        if cancelled is not None and cancelled.is_set():
            break
        if progress is not None:
            progress(index, len(days), day)
        try:
            members, roster, anchors = read_roster_and_anchors(root, day)
            tdx = None
            if enable_tdx:
                from ats.fusion.tdx_sector_roster import load_prior_roster
                tdx = load_prior_roster(root, day)
                if tdx:
                    members = dict(members)
                    for group in tdx['groups'].values():
                        for code in group:
                            members.setdefault(code, (code, ''))
            if not members:
                raise ValueError('缺少可用历史名册')
            model = TideDay(day, members, roster, industry_map=industry, prev_anchors=anchors, tdx_roster=tdx)
            model.import_cache(cache)
            model.calculate()
            sample_slots, stocks, total = sample_quality(model)
            min_coverage = int(model._min_market_coverage())
            arrays = {key: getattr(model, key).copy() for key in _ARRAY_KEYS if hasattr(model, key)}
            market = {key: _market_mean_series(mat) for key, mat in arrays.items()}
            valid_metric_slots = max((int(np.isfinite(series).sum()) for series in market.values()), default=0)
            low_coverage = bool(model.latest >= 0 and valid_metric_slots == 0 and stocks < min_coverage)
            stock_arrays = {key: getattr(model, key)[:model.latest + 1].copy() for key in STOCK_TRACK_KEYS} if model.latest >= 0 else {}
            for mat in stock_arrays.values():
                mat.setflags(write=False)
            result.append(dict(day=day, sectors=tuple(model.sectors), sector_kinds=model.sector_kinds,
                               arrays=arrays, market=market,
                               stock_history=(model.codes, stock_arrays, None),
                               latest=int(model.latest), samples=sample_slots, stocks=stocks, total=total,
                               min_coverage=min_coverage, low_coverage=low_coverage,
                               roster=roster, error='' if model.latest >= 0 else '无分钟采样'))
            del model
        except Exception as exc:
            log.warning('多日潮汐 %s 读取失败: %s', day, exc)
            result.append(dict(day=day, sectors=(), arrays={}, market={}, latest=-1, samples=0,
                               stocks=0, total=0, min_coverage=0, low_coverage=False, roster='', error=str(exc)))
    return result


class _Result(QObject):
    ready = pyqtSignal(object)
    progress = pyqtSignal(int, int, str)


class _Loader(QRunnable):
    def __init__(self, days, root, path, industry, tdx, result, cancelled, memory_cache_provider=None):
        super().__init__()
        self.days, self.root, self.path = days, root, path
        self.industry, self.tdx, self.result, self.cancelled = industry, tdx, result, cancelled
        self.memory_cache_provider = memory_cache_provider

    def run(self):
        try:
            cache = {}
            if self.memory_cache_provider is not None:
                try:
                    cache = self.memory_cache_provider() or {}
                except Exception:
                    cache = {}
            if not cache:
                cache = load_minute_cache(self.path or default_cache_path())
            if not cache:
                raise ValueError('分钟缓存为空或不可读取')
            rows = load_days(self.days, cache, self.root, self.industry, self.tdx, self.cancelled,
                             lambda i, n, d: self.result.progress.emit(i, n, d))
            payload = (rows, '')
        except Exception as exc:
            log.exception('多日潮汐回放加载失败')
            payload = ([], str(exc))
        try:
            self.result.ready.emit(payload)
        except RuntimeError:
            pass


def _extract_row_series(row, sector, metric):
    """提取单日序列；优先支持全市场整体，其次具体板块。"""
    if sector == MARKET_SECTOR_KEY:
        market = row.get('market') or {}
        if metric in market:
            return np.asarray(market[metric], dtype=np.float64)
        arr = row.get('arrays', {}).get(metric)
        if arr is not None:
            return _market_mean_series(arr)
        return np.full(len(MINUTES), np.nan, dtype=np.float64)
    try:
        sid = row['sectors'].index(sector)
        return np.asarray(row['arrays'][metric][:, sid], dtype=np.float64)
    except (ValueError, KeyError, IndexError):
        return np.full(len(MINUTES), np.nan, dtype=np.float64)


def _fill_intraday_gaps(values, limit):
    """对有效观测区间内的采样间隙做线性插值并轻度平滑，消除 3m 采样台阶与断线。"""
    out = np.asarray(values, dtype=np.float64).copy()
    n = min(limit, len(out))
    if n <= 0:
        return out[:0]
    out = out[:n]
    valid = np.isfinite(out)
    idx = np.flatnonzero(valid)
    if len(idx) == 0:
        return out
    first, last = int(idx[0]), int(idx[-1])
    if len(idx) >= 2:
        interp_x = np.arange(first, last + 1)
        out[first:last + 1] = np.interp(interp_x, idx, out[idx])
    # 轻度 5 点三角平滑（仅在有效区间内，保持起点与终点趋势连续）
    if last - first >= 4:
        seg = out[first:last + 1]
        padded = np.pad(seg, (2, 2), mode='edge')
        kernel = np.array([0.1, 0.2, 0.4, 0.2, 0.1], dtype=np.float64)
        out[first:last + 1] = np.convolve(padded, kernel, mode='valid')
        out[first], out[last] = values[first], values[last]
    return out


def _chain_values(values, base, metric):
    if metric == 'vwap_bias':
        return base + values
    return base + (1.0 + base / 100.0) * values


def _closing_base(values, base):
    """用每列最后一个有效样本接续水位，缺样板块沿用已有基准。"""
    if not len(values):
        return base
    matrix = np.asarray(values)
    finite = np.isfinite(matrix)
    last = len(matrix) - 1 - np.argmax(finite[::-1], axis=0)
    close = np.take_along_axis(matrix, np.expand_dims(last, 0), axis=0)[0]
    return np.where(finite.any(axis=0), _chain_values(close, base, 'tide_level'), base)


@dataclass(frozen=True, eq=False)
class ReplayTerrain:
    days: tuple
    timeline: tuple
    values: np.ndarray
    stock_rows: tuple = ()
    live_overlay: bool = False
    basis_ticks: np.ndarray = None
    reference_ticks: np.ndarray = None
    sources: tuple = ()

    @property
    def start(self):
        return (len(self.days) - 1) * len(MINUTES)

    def stock_columns(self, code, current, slot):
        """按股票代码对齐不同日的列，只拼接游标之前的指标。"""
        n = len(MINUTES)
        end = self.start + slot + 1
        columns = {}
        for i, history in enumerate(self.stock_rows):
            if history is None:
                continue
            codes, matrices, _lease = history
            try:
                index = codes.index(code)
            except ValueError:
                continue
            for key, matrix in matrices.items():
                if key not in columns:
                    columns[key] = np.full(end, np.nan, dtype=np.float32)
                columns[key][i * n:i * n + len(matrix)] = matrix[:, index]
        for key, values in current.items():
            if key not in columns:
                columns[key] = np.full(end, np.nan, dtype=np.float32)
            columns[key][self.start:self.start + len(values)] = values
        return columns

    def water_at(self, slot, sector):
        value = float(self.values[self.start + slot, sector])
        if np.isfinite(value):
            return value, False
        tick = int(self.reference_ticks[sector])
        return (float(self.values[tick, sector]), True) if tick >= 0 else (float('nan'), False)

    def water_source(self, tick):
        if tick < 0:
            return '前序分钟缓存缺样'
        day, slot = divmod(int(tick), len(MINUTES))
        return f'{self.sources[day]} · {self.days[day]} {minute_label(slot)}'


def chain_stock_series(values, day_pct, metric):
    """个股与板块共用前日累计基准，缺失日期沿用已有基准。"""
    if values is None:
        return None
    result = values.copy()
    base = 0.0
    n = len(MINUTES)
    for start in range(0, len(result), n):
        sl = slice(start, start + n)
        result[sl] = _chain_values(values[sl], base, metric)
        if day_pct is not None:
            base = float(_closing_base(day_pct[sl], base))
    return result


def _build_terrain(rows, timeline, frame, metric, *, live_overlay=False):
    """对齐主视图当日板块，构造独立的多日展示矩阵。"""
    names = tuple(frame['sectors'])
    kinds = tuple(frame.get('sector_kinds', ()))
    n = len(MINUTES)
    terrain = np.full((len(rows) * n, len(names)), np.nan, dtype=np.float32)
    base = np.zeros(len(names), dtype=np.float64)
    basis_ticks = np.full(len(names), -1, dtype=int)
    reference_ticks = np.full(len(names), -1, dtype=int)
    for i, row in enumerate(rows[:-1]):
        count = min(n, int(row['latest']) + 1)
        if count <= 0 or row['error']:
            continue
        row_names = row['sectors']
        row_kinds = row.get('sector_kinds', ())
        if kinds and row_kinds:
            lookup = {key: sid for sid, key in enumerate(zip(row_names, row_kinds))}
            pairs = [(dst, lookup[key]) for dst, key in enumerate(zip(names, kinds)) if key in lookup]
        else:
            source_counts, target_counts = Counter(row_names), Counter(names)
            lookup = {name: sid for sid, name in enumerate(row_names) if source_counts[name] == 1}
            pairs = [(dst, lookup[name]) for dst, name in enumerate(names)
                     if name in lookup and target_counts[name] == 1]
        if not pairs:
            continue
        dst, src = np.asarray(pairs).T
        arrays = row['arrays']
        raw = arrays.get(metric)
        if raw is not None:
            values = raw[:count, src]
            terrain[i * n:i * n + len(values), dst] = (
                _chain_values(values, base[dst], metric) if metric in _CHAIN_METRICS else values
            )
            if live_overlay and len(values):
                observed = np.isfinite(values)
                seen = observed.any(axis=0)
                reference_ticks[dst[seen]] = i * n + len(values) - 1 - np.argmax(observed[::-1, seen], axis=0)
        if metric in _CHAIN_METRICS:
            closes = arrays.get('tide_level', arrays.get('day_pct')) if metric == 'vwap_bias' else raw
            if closes is not None:
                closes = closes[:count, src]
                base[dst] = _closing_base(closes, base[dst])
                if live_overlay and len(closes):
                    observed = np.isfinite(closes)
                    seen = observed.any(axis=0)
                    basis_ticks[dst[seen]] = i * n + len(closes) - 1 - np.argmax(observed[::-1, seen], axis=0)
    current = frame.get(metric)
    if current is not None:
        count = min(n, len(current), int(frame['latest']) + 1)
        if count > 0:
            values = current[:count]
            plotted = _chain_values(values, base, metric) if metric in _CHAIN_METRICS else values
            if live_overlay:
                plotted = np.where(basis_ticks >= 0, plotted, np.nan)
            terrain[(len(rows) - 1) * n: (len(rows) - 1) * n + count] = plotted
    terrain.setflags(write=False)
    stock_rows = tuple(row.get('stock_history') for row in rows[:-1])
    sources = tuple(row.get('source', '历史分钟缓存') for row in rows)
    return ReplayTerrain(tuple(row['day'] for row in rows), timeline, terrain, stock_rows, live_overlay,
                         basis_ticks, reference_ticks, sources)


def _stock_frame_history(frame):
    """复制只读切片并释放租约，避免钉死历史 TideDay 与 _pp_bufs 双缓冲。"""
    end = int(frame.get('latest', -1)) + 1
    arrays = {}
    if end > 0:
        for key in STOCK_TRACK_KEYS:
            src = frame.get(key)
            if src is not None:
                arr = src[:end].copy()
                arr.setflags(write=False)
                arrays[key] = arr
    return tuple(frame.get('codes') or ()), arrays, None


class LiveWaterHistory(QObject):
    """为主视图按交易日后台准备水位，跨日复用已读缓存和上一日快照。"""

    changed = pyqtSignal()

    def __init__(self, source, parent=None):
        super().__init__(parent)
        self.source = source
        self._result = _Result(self)
        self._result.ready.connect(self._loaded)
        self._cancel = threading.Event()
        self._job = None
        self._requested = ()
        self._dates = ()
        self._rows = {}
        self._frame = None
        self._history_days = LIVE_WATER_DEFAULT_DAYS
        self._discard_result = False
        self._cache = {}
        self.error = ''

    def clear(self):
        self._cancel.set()
        self._discard_result = True
        self._dates = ()
        self._rows.clear()
        self._frame = None
        self._cache.clear()
        self.error = ''

    def _dates_before(self, day, history_days):
        from JohnsonUtil import commonTips as cct
        dates = []
        for _ in range(history_days):
            previous = str(cct.get_last_trade_date(day))[:10]
            if previous >= day or not previous:
                break
            dates.append(previous)
            day = previous
        return tuple(reversed(dates))

    def _start_missing(self):
        days = [day for day in self._dates if day not in self._rows]
        if self._job is not None or not days or self.error:
            return
        src = self.source
        self._cancel.clear()
        self._discard_result = False
        self._requested = tuple(days)
        self._job = _Loader(days, src.root or get_app_root(), src.path, src.include_industry, src.enable_tdx,
                            self._result, self._cancel, getattr(src, 'memory_cache_provider', None))
        QThreadPool.globalInstance().start(self._job)

    def _loaded(self, payload):
        self._job = None
        rows, error = payload
        if not self._discard_result:
            for row in rows:
                if row['day'] in self._dates:
                    self._rows.setdefault(row['day'], row)
            if error and not self._cancel.is_set() and any(
                day in self._dates and day not in self._rows for day in self._requested
            ):
                self.error = error
            self._cache.clear()
        self._start_missing()
        self.changed.emit()

    def terrain(self, frame, metric, history_days=LIVE_WATER_DEFAULT_DAYS):
        previous = self._frame
        self._frame = frame
        day = frame['day']
        if previous is None or previous['day'] != day or history_days != self._history_days:
            self._history_days = history_days
            self.error = ''
            self._cache.clear()
            try:
                self._dates = self._dates_before(day, history_days)
            except (RuntimeError, ValueError) as exc:
                self._dates = ()
                self.error = f'交易日历不可用 · {exc}'
            self._rows = {key: row for key, row in self._rows.items() if key in self._dates}
            if self._job is not None and any(key not in self._dates for key in self._requested):
                self._cancel.set()
            if previous is not None and previous['day'] in self._dates and previous['latest'] >= 0:
                source = '前日主视图（分钟缓存与 ATS 行情）' if previous.get('live') else '前日主视图（分钟缓存）'
                self._rows[previous['day']] = dict(
                    day=previous['day'], latest=previous['latest'], error='', source=source,
                    sectors=previous['sectors'], sector_kinds=previous.get('sector_kinds', ()),
                    arrays={key: previous[key] for key in LIVE_WATER_METRICS if previous.get(key) is not None},
                    stock_history=_stock_frame_history(previous),
                )
        self._start_missing()
        if not any(not row['error'] for row in self._rows.values()):
            return None
        cached = self._cache.get(metric)
        if cached is None or cached[0] is not frame:
            rows = [self._rows.get(key, dict(day=key, latest=-1, error='未载入')) for key in self._dates]
            rows.append(dict(day=day, source='当日潮汐截面（分钟缓存与 ATS 行情）' if frame.get('live') else '当日分钟缓存'))
            cached = (frame, _build_terrain(rows, (*self._dates, day), frame, metric, live_overlay=True))
            self._cache[metric] = cached
        return cached[1]

    def status(self, terrain):
        if not self._dates:
            return self.error or '历史水位 · 等待当前交易日'
        period = f'历史水位 · {self._dates[0]} 至 {self._dates[-1]}'
        missing = [day for day, row in self._rows.items() if row['error']]
        if missing:
            period += ' · 缺样 ' + '、'.join(sorted(missing))
        if self.error:
            return f'{period} · {self.error}'
        if self._job is not None and any(day not in self._rows for day in self._dates):
            return f'{period} · 补读分钟缓存…'
        if terrain is None or not np.any(terrain.basis_ticks >= 0):
            return f'{period} · 无可用前序水位'
        return period


def build_continuous_series(rows, sector, metric, cursor, continuous=True, causal_mask=False):
    """
    构建多日连续走势序列。
    - causal_mask=False（默认）：绘制全部已加载多日连贯曲线，黄色竖线作为回放光标定位。
    - causal_mask=True：严格仅读取 0..cursor 区间（用于严格因果回放校验）。
    当 continuous=True 且指标属于收益率/水位类时，跨日采用链式累计以展现多日潮汐梯度。
    """
    day_series = []
    cum_base = 0.0
    max_pos = int(cursor) if causal_mask else (len(rows) * len(MINUTES) - 1)
    for i, row in enumerate(rows):
        offset = i * len(MINUTES)
        count = max(0, min(len(MINUTES), max_pos - offset + 1))
        if count <= 0:
            day_series.append((0, np.empty(0, dtype=np.float64), np.empty(0, dtype=bool)))
            continue
        raw = _extract_row_series(row, sector, metric)[:count]
        raw_missing = ~np.isfinite(raw)
        filled = _fill_intraday_gaps(raw, count)
        if continuous and metric in _CHAIN_METRICS:
            vals = _chain_values(filled, cum_base, metric)
            closes = raw
            if metric == 'vwap_bias':
                tide_key = 'tide_level' if 'tide_level' in row.get('arrays', {}) or 'tide_level' in row.get('market', {}) else 'day_pct'
                closes = _extract_row_series(row, sector, tide_key)[:count]
            cum_base = float(_closing_base(closes, cum_base))
        else:
            vals = filled
        day_series.append((count, vals, raw_missing))
    return day_series


class MultiDayPlot(QWidget):
    selected = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows, self.sector, self.metric, self.cursor = [], MARKET_SECTOR_KEY, 'vwap_bias', 0
        self.continuous = True
        self.causal_mask = False
        self.setMinimumSize(500, 240)

    def set_view(self, rows, sector, metric, cursor, continuous=True):
        self.rows = rows
        self.sector = sector
        self.metric = metric
        self.cursor = cursor
        self.continuous = bool(continuous)
        self.update()

    def _draw_series_path(self, p, series_list, point, color, width, alpha=255):
        """将多日有效点串成一条全程连贯、无缝衔接的平滑路径。"""
        pts = []
        for i, (count, values, _raw_missing) in enumerate(series_list):
            if count <= 0:
                continue
            offset = i * len(MINUTES)
            for t in range(count):
                v = values[t]
                if np.isfinite(v):
                    pts.append((offset + t, point(offset + t, v), float(v)))
        if not pts:
            return None
        path, cross_day = QPainterPath(), QPainterPath()
        path.moveTo(pts[0][1])
        for previous, current in zip(pts, pts[1:]):
            days_apart = current[0] // len(MINUTES) - previous[0] // len(MINUTES)
            if days_apart:
                if days_apart == 1:
                    cross_day.moveTo(previous[1])
                    cross_day.lineTo(current[1])
                path.moveTo(current[1])
            else:
                path.lineTo(current[1])
        pen = QPen(QColor(color), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        c = pen.color()
        c.setAlpha(alpha)
        pen.setColor(c)
        p.setPen(pen)
        p.drawPath(path)
        pen.setStyle(Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.drawPath(cross_day)
        return pts

    def _value_at_cursor(self, pts):
        if not pts:
            return None
        target = int(self.cursor)
        best = None
        for item in pts:
            if item[0] <= target:
                best = item
            else:
                break
        return best

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#08141e'))
        if not self.rows:
            p.setPen(QColor('#9cbccd'))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '选择起始日期后点击「加载」')
            return
        area = QRectF(56, 28, max(1, self.width() - 74), max(1, self.height() - 78))

        primary_series = build_continuous_series(
            self.rows, self.sector, self.metric, self.cursor,
            continuous=self.continuous, causal_mask=self.causal_mask,
        )
        show_market_ref = self.sector != MARKET_SECTOR_KEY
        market_series = (
            build_continuous_series(
                self.rows, MARKET_SECTOR_KEY, self.metric, self.cursor,
                continuous=self.continuous, causal_mask=self.causal_mask,
            )
            if show_market_ref else None
        )

        visible = []
        for _cnt, vals, _miss in primary_series:
            if len(vals):
                finite = vals[np.isfinite(vals)]
                if len(finite):
                    visible.extend(finite.tolist())
        if market_series is not None:
            for _cnt, vals, _miss in market_series:
                if len(vals):
                    finite = vals[np.isfinite(vals)]
                    if len(finite):
                        visible.extend(finite.tolist())

        lo = min(0.0, min(visible)) if visible else -1.0
        hi = max(0.0, max(visible)) if visible else 1.0
        span = max(0.2, hi - lo)
        lo, hi = lo - span * 0.08, hi + span * 0.08
        total = max(1, len(self.rows) * len(MINUTES) - 1)

        def point(pos, value):
            return QPointF(area.left() + area.width() * pos / total,
                           area.bottom() - area.height() * (float(value) - lo) / (hi - lo))

        # 缺样背景带（浅红）与日界分割线
        for i, (count, _vals, raw_missing) in enumerate(primary_series):
            offset = i * len(MINUTES)
            if i > 0:
                dx = point(offset, lo).x()
                p.setPen(QPen(QColor('#1e3a4c'), 1, Qt.PenStyle.DotLine))
                p.drawLine(QPointF(dx, area.top()), QPointF(dx, area.bottom()))
            if count > 0 and len(raw_missing) > 0:
                edges = np.diff(np.r_[False, raw_missing, False].astype(np.int8))
                for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
                    if end - start >= 6:
                        x0 = point(offset + int(start), lo).x()
                        x1 = point(offset + int(end), lo).x()
                        p.fillRect(QRectF(x0, area.top(), max(1.0, x1 - x0), area.height()), QColor(155, 75, 65, 30))

        # 游标左侧极淡进度高亮区
        cx = point(min(self.cursor, total), lo).x()
        if cx > area.left():
            p.fillRect(QRectF(area.left(), area.top(), cx - area.left(), area.height()), QColor(56, 189, 248, 12))

        # 水平网格线与 0 轴基准线
        for value in np.linspace(lo, hi, 5):
            y = point(0, value).y()
            p.setPen(QPen(QColor('#29485a'), 1))
            p.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            p.setPen(QColor('#8bb4cc'))
            p.drawText(QRectF(0, y - 10, 50, 20), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f'{value:+.2f}')
        if lo < 0.0 < hi:
            y0 = point(0, 0.0).y()
            p.setPen(QPen(QColor('#466d85'), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(area.left(), y0), QPointF(area.right(), y0))

        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        market_pts = self._draw_series_path(p, market_series, point, '#f59e0b', 1.5, alpha=165) if market_series is not None else None
        primary_pts = self._draw_series_path(p, primary_series, point, '#38bdf8', 2.2, alpha=255)

        # 底部日期标签
        for i, row in enumerate(self.rows):
            offset = i * len(MINUTES)
            x = point(offset, lo).x()
            missing_sec = self.sector != MARKET_SECTOR_KEY and self.sector not in row['sectors']
            low_cov = bool(row.get('low_coverage'))
            p.setPen(QColor('#f19a83' if row['error'] or missing_sec or low_cov else '#8bb4cc'))
            suffix = (
                ' 缺' if row['error'] else
                f" 覆盖不足({row['stocks']})" if low_cov else
                ' 无板块' if missing_sec else
                f" {row['samples']}分"
            )
            p.drawText(QRectF(x + 2, area.bottom() + 6, max(65, area.width() / max(1, len(self.rows))), 22),
                       row['day'][5:] + suffix)

        # 游标黄线与当前值高亮圆点
        p.setPen(QPen(QColor('#f7b731'), 1.2, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(cx, area.top()), QPointF(cx, area.bottom()))
        cur_item = self._value_at_cursor(primary_pts)
        if cur_item is not None:
            p.setPen(QPen(QColor('#ffffff'), 1.5))
            p.setBrush(QColor('#38bdf8'))
            p.drawEllipse(cur_item[1], 4.0, 4.0)

        # 左上角图例与当前游标读数
        cur_val = cur_item[2] if cur_item is not None else np.nan
        label_name = MARKET_SECTOR_LABEL if self.sector == MARKET_SECTOR_KEY else self.sector
        mode_tag = '连续梯度' if self.continuous else '单日归零'
        val_txt = f'{cur_val:+.2f}%' if np.isfinite(cur_val) else '--'
        legend = f'{label_name}: {val_txt} ({mode_tag})'
        if cur_item is not None and cur_item[0] // len(MINUTES) != self.cursor // len(MINUTES):
            day, slot = divmod(cur_item[0], len(MINUTES))
            legend += f" · 参考 {self.rows[day]['day'][5:]} {minute_label(slot)}"
        if market_pts is not None:
            mkt_item = self._value_at_cursor(market_pts)
            mkt_val = mkt_item[2] if mkt_item is not None else np.nan
            mkt_txt = f'{mkt_val:+.2f}%' if np.isfinite(mkt_val) else '--'
            legend += f'   |   {MARKET_SECTOR_LABEL}(橙): {mkt_txt}'
        p.setPen(QColor('#cde3f2'))
        p.drawText(QRectF(area.left() + 6, 4, area.width() - 12, 20),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, legend)
        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rows:
            width = max(1, self.width() - 74)
            index = int(round(max(0.0, min(1.0, (event.position().x() - 56) / width)) * (len(self.rows) * len(MINUTES) - 1)))
            self.selected.emit(index)


class MultiDayDialog(QDialog):
    position_selected = pyqtSignal(str, int, str)
    metric_changed = pyqtSignal(str)
    play_toggled = pyqtSignal(bool)
    test_alert_toggled = pyqtSignal(bool)

    def __init__(self, days, source, selected_sector='', metric='vwap_bias', parent=None,
                 config_storage_path=None):
        super().__init__(parent)
        self.setWindowTitle('多日潮汐回放 · 只读')
        self.resize(1100, 600)
        self.setStyleSheet('QDialog,QWidget{background:#081119;color:#d9e6f0} '
                           'QComboBox,QPushButton{background:#102535;color:#d9e6f0;padding:5px;border:1px solid #233f56;border-radius:4px;} '
                           'QPushButton:checked{background:#194466;border-color:#38bdf8;color:#ffffff;}')
        self.days = tuple(sorted(set(days)))
        self.source_config = (source.root or get_app_root(), source.path, source.include_industry, source.enable_tdx)
        self._memory_cache_provider = getattr(source, 'memory_cache_provider', None)
        self._config_storage_path = config_storage_path or getattr(parent, '_config_storage_path', None)
        self._cancel = threading.Event()
        self._loading = False
        self._pending_days = None
        self._syncing_metric = False
        self._layout_restored = False
        self.rows = []
        self._terrain_cache = {}
        self._initial_sector = selected_sector or MARKET_SECTOR_KEY
        self.result = _Result(self)
        self.result.ready.connect(self._loaded)
        self.result.progress.connect(self._load_progress)

        self.start_day = QComboBox()
        # 倒序排列：最新日期在最上方
        for d in reversed(self.days):
            self.start_day.addItem(d, d)
        if len(self.days) > 1:
            default_start = self.days[-min(5, len(self.days))]
            s_idx = self.start_day.findData(default_start)
            if s_idx >= 0:
                self.start_day.setCurrentIndex(s_idx)

        self.metric = QComboBox()
        for label, key in METRICS:
            self.metric.addItem(label, key)
        m_idx = self.metric.findData(metric)
        self.metric.setCurrentIndex(max(0, m_idx))

        self.sector = QComboBox()
        self.sector.addItem(MARKET_SECTOR_LABEL, MARKET_SECTOR_KEY)
        self.continuous_btn = QPushButton('连续梯度')
        self.continuous_btn.setCheckable(True)
        self.continuous_btn.setChecked(True)
        self.continuous_btn.setToolTip('开启：跨日链式累计潮汐梯度；关闭：每日独立从零计算')
        self.load_btn = QPushButton('加载')
        self.play = QPushButton('播放')
        self.play.setCheckable(True)
        self.test_alert_btn = QPushButton('测试报警')
        self.test_alert_btn.setCheckable(True)
        self.test_alert_btn.setChecked(False)
        self.test_alert_btn.setToolTip('开启后，在多日回放播放过程中自动触发潮汐 3D 语音报警弹窗测试（受主窗“语音报警”开关控制）')
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.clock = QLabel('—')
        self.status = QLabel('等待加载')
        self.plot = MultiDayPlot()

        bar = QHBoxLayout()
        for w in (QLabel('起始'), self.start_day, self.load_btn, self.metric, self.sector, self.continuous_btn, self.play, self.test_alert_btn):
            bar.addWidget(w)
        slider_bar = QHBoxLayout()
        slider_bar.addWidget(self.slider, 1)
        slider_bar.addWidget(self.clock)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(self.plot, 1)
        layout.addLayout(slider_bar)
        layout.addWidget(self.status)

        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self._step)
        self.load_btn.clicked.connect(self.load)
        self.start_day.currentIndexChanged.connect(self._start_day_changed)
        self.slider.valueChanged.connect(self._update_view)
        self.plot.selected.connect(self.slider.setValue)
        self.sector.currentIndexChanged.connect(self._update_view)
        self.metric.currentIndexChanged.connect(self._on_metric_changed)
        self.continuous_btn.toggled.connect(self._update_view)
        self.play.toggled.connect(self._play)
        self.test_alert_btn.toggled.connect(self._on_test_alert_toggled)

        self._link_timer = QTimer(self)
        self._link_timer.setSingleShot(True)
        self._link_timer.setInterval(50)
        self._link_timer.timeout.connect(self._emit_position)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(300)
        self._save_timer.timeout.connect(self._save_ui_layout)

        self._restore_ui_layout()

    def set_metric(self, metric_key):
        """外部（主视图）同步切换指标，不反向发射信号。"""
        idx = self.metric.findData(metric_key)
        if idx < 0 or idx == self.metric.currentIndex():
            return
        self._syncing_metric = True
        try:
            self.metric.setCurrentIndex(idx)
        finally:
            self._syncing_metric = False

    def _on_metric_changed(self, *_args):
        self._update_view()
        if not self._syncing_metric:
            key = self.metric.currentData()
            if key:
                self.metric_changed.emit(str(key))

    def _current_sector_key(self):
        data = self.sector.currentData()
        return str(data) if data else MARKET_SECTOR_KEY

    def _restore_ui_layout(self):
        if self._layout_restored:
            return
        self._layout_restored = True
        if _load_cfg_node is None:
            return
        try:
            cfg = _load_cfg_node(_MULTIDAY_CFG_NODE, {}, config_path=self._config_storage_path)
            if not isinstance(cfg, dict):
                return
            w_sz = cfg.get('win_size')
            if isinstance(w_sz, (list, tuple)) and len(w_sz) == 2:
                rw = max(560, min(2400, int(w_sz[0])))
                rh = max(360, min(1500, int(w_sz[1])))
                self.resize(rw, rh)
            w_pos = cfg.get('win_pos')
            if isinstance(w_pos, (list, tuple)) and len(w_pos) == 2:
                px, py = int(w_pos[0]), int(w_pos[1])
                screens = QApplication.screens()
                if screens:
                    if any(scr.availableGeometry().adjusted(-80, -40, 80, 40).contains(px, py) for scr in screens):
                        self.move(px, py)
                else:
                    self.move(px, py)
            if 'continuous' in cfg:
                self.continuous_btn.setChecked(bool(cfg['continuous']))
            if 'test_alert' in cfg:
                prev_blk = self.test_alert_btn.blockSignals(True)
                try:
                    self.test_alert_btn.setChecked(bool(cfg['test_alert']))
                finally:
                    self.test_alert_btn.blockSignals(prev_blk)
        except Exception as exc:
            log.debug('恢复多日潮汐窗口布局失败: %s', exc)

    def _on_test_alert_toggled(self, checked: bool):
        if self._layout_restored:
            self._save_timer.start()
        self.test_alert_toggled.emit(bool(checked))

    def _save_ui_layout(self):
        if _save_cfg_nodes is None:
            return
        try:
            rect = self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()
            payload = {
                'win_size': [int(rect.width()), int(rect.height())],
                'win_pos': [int(rect.x()), int(rect.y())],
                'continuous': bool(self.continuous_btn.isChecked()),
                'test_alert': bool(self.test_alert_btn.isChecked()),
            }
            _save_cfg_nodes({_MULTIDAY_CFG_NODE: payload}, config_path=self._config_storage_path)
        except Exception as exc:
            log.debug('保存多日潮汐窗口布局失败: %s', exc)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._layout_restored and self.isVisible():
            self._save_timer.start()

    def moveEvent(self, event):
        super().moveEvent(event)
        if self._layout_restored and self.isVisible():
            self._save_timer.start()

    def load(self):
        start = self.start_day.currentData()
        if not start or not self.days:
            return
        from JohnsonUtil import commonTips as cct
        days = trading_days(start, self.days[-1], cct.get_day_istrade_date)
        if self._loading:
            if self._cancel.is_set():
                self._pending_days = days
                self.load_btn.setEnabled(False)
                self.status.setText(f'等待上一任务结束 · 0/{len(days)} · {start}')
            return
        self._start_load(days)

    def _start_day_changed(self):
        self._pending_days = None
        if self._loading:
            self._cancel.set()
        self._clear_replay()
        self.load_btn.setEnabled(self.start_day.currentData() is not None)
        self.status.setText('等待加载')

    def _clear_replay(self):
        self.play.setChecked(False)
        self._link_timer.stop()
        self.rows = []
        self._terrain_cache.clear()
        self.slider.setRange(0, 0)
        self.clock.setText('—')
        self.status.setToolTip('')
        self.plot.set_view([], self._current_sector_key(), self.metric.currentData(), 0,
                           continuous=self.continuous_btn.isChecked())

    def _start_load(self, days):
        self._cancel.clear()
        self._clear_replay()
        if not days:
            self.status.setText('所选区间没有交易日')
            self.load_btn.setEnabled(True)
            return
        self._loading = True
        self.load_btn.setEnabled(False)
        self.status.setText(f'读取分钟缓存 · 0/{len(days)} · {days[0]}')
        self._job = _Loader(days, *self.source_config, self.result, self._cancel,
                            memory_cache_provider=self._memory_cache_provider)
        QThreadPool.globalInstance().start(self._job)

    def _load_progress(self, index, total, day):
        if self._loading and not self._cancel.is_set():
            self.status.setText(f'加载 {index + 1}/{total} · {day}')

    def _loaded(self, payload):
        self._loading = False
        self._job = None
        pending_days = self._pending_days
        self._pending_days = None
        if pending_days is not None:
            self._start_load(pending_days)
            return
        self.load_btn.setEnabled(True)
        if self._cancel.is_set():
            return
        rows, error = payload
        if error:
            self.status.setText('加载失败 · ' + error)
            return
        self.rows = rows
        self._terrain_cache.clear()
        sectors = sorted({name for row in rows for name in row['sectors'] if name and name != '--'})
        self.sector.blockSignals(True)
        self.sector.clear()
        self.sector.addItem(MARKET_SECTOR_LABEL, MARKET_SECTOR_KEY)
        for name in sectors:
            self.sector.addItem(name, name)
        target = self._initial_sector if self._initial_sector else MARKET_SECTOR_KEY
        idx = self.sector.findData(target)
        if idx < 0:
            idx = self.sector.findText(target)
        self.sector.setCurrentIndex(max(0, idx))
        self.sector.blockSignals(False)

        total_slots = max(0, len(rows) * len(MINUTES) - 1)
        self.slider.setRange(0, total_slots)
        # 默认定位到最新有效采样点，打开即可看到完整多日潮汐走势
        default_cursor = total_slots
        for i in range(len(rows) - 1, -1, -1):
            if rows[i]['latest'] >= 0:
                default_cursor = i * len(MINUTES) + int(rows[i]['latest'])
                break
        self.slider.blockSignals(True)
        self.slider.setValue(min(max(0, default_cursor), total_slots))
        self.slider.blockSignals(False)
        self._update_view()

    def ingest_live_frame(self, frame):
        """
        接收主视图实盘/最新帧增量更新：
        - 若对应交易日已在 rows 中，O(1) 刷新该日矩阵与有效分钟数；
        - 若是新开盘日（如 09:25/09:30 首帧到达），自动追加到多日序列末尾；
        - 若用户当前停在最新末尾（跟随实盘态），游标自动推进，且不反向触发 _link_timer 避免打断主视图 follow。
        """
        if not frame or self._loading:
            return
        day = str(frame.get('day') or '').strip()
        if not day:
            return
        if not self.rows:
            if not self.days or day > self.days[-1]:
                self._add_start_day(day)
            return
        sectors = tuple(frame.get('sectors') or ())
        arrays = {key: frame[key].copy() for key in _ARRAY_KEYS if key in frame and frame[key] is not None}
        if not arrays:
            return
        market = {key: _market_mean_series(mat) for key, mat in arrays.items()}
        latest = int(frame.get('latest', -1))
        stock_history = _stock_frame_history(frame)
        new_row = dict(
            day=day,
            sectors=sectors,
            sector_kinds=tuple(frame.get('sector_kinds', ())),
            arrays=arrays,
            market=market,
            stock_history=stock_history,
            latest=latest,
            samples=int(frame.get('sample_minutes', max(0, latest + 1) if latest >= 0 else 0)),
            stocks=int(frame.get('sample_stocks', 0)),
            total=int(frame.get('sample_total', len(frame.get('codes') or ()))),
            roster=str(frame.get('roster', '')),
            error='' if latest >= 0 else '等待分钟采样',
        )

        # 记录更新前是否处于“跟随最新有效点”状态
        old_total = max(0, len(self.rows) * len(MINUTES) - 1)
        old_tail = old_total
        for i in range(len(self.rows) - 1, -1, -1):
            if self.rows[i]['latest'] >= 0:
                old_tail = i * len(MINUTES) + int(self.rows[i]['latest'])
                break
        at_live_tail = (not self.play.isChecked()) and (self.slider.value() >= old_tail)

        replaced = False
        for i, row in enumerate(self.rows):
            if row['day'] == day:
                if not stock_history[1] or latest < 0:
                    new_row['stock_history'] = row.get('stock_history')
                self.rows[i] = new_row
                replaced = True
                break
        if not replaced:
            if day > self.rows[-1]['day']:
                self.rows.append(new_row)
                self._add_start_day(day)
            else:
                # 非末尾历史日仅在已存在时更新，避免打乱既有排序
                return

        total_slots = max(0, len(self.rows) * len(MINUTES) - 1)
        self.slider.blockSignals(True)
        self.slider.setRange(0, total_slots)
        if at_live_tail and latest >= 0 and day == self.rows[-1]['day']:
            new_tail = (len(self.rows) - 1) * len(MINUTES) + latest
            self.slider.setValue(min(max(0, new_tail), total_slots))
        self.slider.blockSignals(False)
        self._update_view(emit_link=False)

    def _add_start_day(self, day):
        if day in self.days:
            return
        self.days = tuple(sorted((*self.days, day)))
        index = len(self.days) - 1 - self.days.index(day)
        blocked = self.start_day.blockSignals(True)
        self.start_day.insertItem(index, day, day)
        self.start_day.blockSignals(blocked)

    def terrain(self, frame, metric):
        if not self.continuous_btn.isChecked():
            return None
        day = frame['day']
        index = next((i for i, row in enumerate(self.rows) if row['day'] == day), -1)
        if index < 0:
            return None
        rows = self.rows[:index + 1]
        timeline = tuple(row['day'] for row in self.rows)
        key = (id(frame), frame.get('version'), tuple(map(id, rows[:-1])), timeline)
        cached = self._terrain_cache.get(metric)
        if cached is None or cached[0] != key:
            # 持有源对象，避免行/帧替换后对象 ID 被复用。
            cached = key, frame, rows, _build_terrain(rows, timeline, frame, metric)
            self._terrain_cache[metric] = cached
        return cached[3]

    def _update_view(self, *_args, emit_link=True):
        if not self.rows:
            return
        index = self.slider.value()
        row = self.rows[min(index // len(MINUTES), len(self.rows) - 1)]
        slot = index % len(MINUTES)
        self.clock.setText(f"{row['day'][5:]} {minute_label(slot)}")
        sec_key = self._current_sector_key()
        unavailable = bool(row['error']) or slot > row['latest']
        no_sector = sec_key != MARKET_SECTOR_KEY and sec_key not in row['sectors']
        metric = self.metric.currentData()
        metric_missing = not unavailable and not no_sector and not np.isfinite(_extract_row_series(row, sec_key, metric)[slot])
        missing = (f" · 缺失 {row['error']} · 单日明细未联动" if row['error'] else
                   f" · 覆盖不足({row['stocks']}/{row['total']} < 门槛{row.get('min_coverage', 0)}) · 指标已清空" if row.get('low_coverage') else
                   ' · 当前时刻缺样 · 单日明细未联动' if unavailable else
                   ' · 当日无此板块 · 单日明细未联动' if no_sector else
                   ' · 当前指标缺样 · 虚线衔接' if metric_missing else ' · 浅红缺样 · 虚线衔接')
        self.status.setText(f"{row['day']} · 当日缓存采样 {row['samples']}/{len(MINUTES)}分 · 股票 {row['stocks']}/{row['total']}"
                            + missing)
        self.status.setToolTip(f"名册 {row['roster'] or '缺失'}；统计实际有报价的分钟及股票，采样分钟不足不等于缺少同等数量的逐笔数据；"
                               '仅用历史缓存，不含实时盘口；开启「连续梯度」时跨日链式累计展现多日潮汐梯度。')
        self.plot.set_view(self.rows, sec_key, metric, index,
                           continuous=self.continuous_btn.isChecked())
        if emit_link:
            self._link_timer.start()

    def _emit_position(self):
        if self.rows:
            index = self.slider.value()
            row = self.rows[min(index // len(MINUTES), len(self.rows) - 1)]
            slot = index % len(MINUTES)
            sec_key = self._current_sector_key()
            if row['latest'] >= slot and not row['error'] and (sec_key == MARKET_SECTOR_KEY or sec_key in row['sectors']):
                self.position_selected.emit(row['day'], slot, '' if sec_key == MARKET_SECTOR_KEY else sec_key)

    def _play(self, checked):
        self.play.setText('暂停' if checked else '播放')
        if checked:
            if self.slider.value() >= self.slider.maximum():
                self.slider.setValue(0)
            self.timer.start()
        else:
            self.timer.stop()
        self.play_toggled.emit(bool(checked))

    def _step(self):
        parent = self.parent()
        if (parent is not None and getattr(parent, 'busy', False)
                and (not getattr(parent, '_multiday_prefetching', False)
                     or getattr(parent, '_multiday_pending', None))):
            # 等待主视图完成当前跨日加载，确保左右双窗严格帧同步，不黑屏跑飞
            return
        cur = self.slider.value()
        mx = self.slider.maximum()
        if cur >= mx:
            self.play.setChecked(False)
            return
        nxt = cur + 1
        if self.rows:
            day_idx = nxt // len(MINUTES)
            slot = nxt % len(MINUTES)
            if 0 <= day_idx < len(self.rows):
                row = self.rows[day_idx]
                if row['latest'] >= 0 and slot > row['latest'] and day_idx + 1 < len(self.rows):
                    # 当日有效采样结束，直接无缝跳转到下一交易日开盘
                    nxt = (day_idx + 1) * len(MINUTES)
        self.slider.setValue(min(mx, nxt))
        self._link_timer.stop()
        self._emit_position()

    def closeEvent(self, event):
        self._pending_days = None
        self._cancel.set()
        self.timer.stop()
        self._link_timer.stop()
        self._save_timer.stop()
        self._save_ui_layout()
        super().closeEvent(event)

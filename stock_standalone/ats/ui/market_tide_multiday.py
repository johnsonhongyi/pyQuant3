# -*- coding: utf-8 -*-
"""只读多日潮汐回放；逐日模型和信号始终保持隔离。"""
from __future__ import annotations

import datetime
import logging
import threading

import numpy as np
from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, QPointF, QRectF, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget

from ats.fusion.market_tide import MINUTES, SPLIT, TideDay, minute_label, read_industry_map, read_roster_and_anchors
from ats.fusion.replay import default_cache_path, load_minute_cache
from sys_utils import get_app_root

log = logging.getLogger(__name__)
METRICS = (('水尺', 'vwap_bias'), ('当日涨幅', 'day_pct'), ('5m动能', 'heat_smooth'),
           ('低洼弹升', 'lift'), ('量价代理', 'flow'))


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


def load_days(days, cache, root, include_industry=True, enable_tdx=False, cancelled=None, progress=None):
    """逐日独立计算，仅返回板块矩阵；不写策略状态或信号。"""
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
            arrays = {key: getattr(model, key).copy() for _, key in METRICS}
            result.append(dict(day=day, sectors=tuple(model.sectors), arrays=arrays, latest=int(model.latest),
                               samples=sample_slots, stocks=stocks, total=total, roster=roster,
                               error='' if model.latest >= 0 else '无分钟采样'))
            del model
        except Exception as exc:
            log.warning('多日潮汐 %s 读取失败: %s', day, exc)
            result.append(dict(day=day, sectors=(), arrays={}, latest=-1, samples=0, stocks=0,
                               total=0, roster='', error=str(exc)))
    return result


class _Result(QObject):
    ready = pyqtSignal(object)
    progress = pyqtSignal(int, int, str)


class _Loader(QRunnable):
    def __init__(self, days, root, path, industry, tdx, result, cancelled):
        super().__init__()
        self.days, self.root, self.path = days, root, path
        self.industry, self.tdx, self.result, self.cancelled = industry, tdx, result, cancelled

    def run(self):
        try:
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


class MultiDayPlot(QWidget):
    selected = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows, self.sector, self.metric, self.cursor = [], '', 'vwap_bias', 0
        self.setMinimumSize(500, 240)

    def set_view(self, rows, sector, metric, cursor):
        self.rows, self.sector, self.metric, self.cursor = rows, sector, metric, cursor
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#08141e'))
        if not self.rows:
            p.setPen(QColor('#9cbccd'))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '选择起始日期后加载')
            return
        area = QRectF(52, 25, max(1, self.width() - 70), max(1, self.height() - 75))
        data = []
        for row in self.rows:
            try:
                sid = row['sectors'].index(self.sector)
                data.append(row['arrays'][self.metric][:, sid])
            except (ValueError, KeyError, IndexError):
                data.append(np.full(len(MINUTES), np.nan))
        visible = []
        for i, values in enumerate(data):
            count = max(0, min(len(MINUTES), self.cursor - i * len(MINUTES) + 1))
            visible.extend(values[:count][np.isfinite(values[:count])].tolist())
        lo = min(0.0, min(visible)) if visible else -1.0
        hi = max(0.0, max(visible)) if visible else 1.0
        span = max(0.2, hi - lo)
        lo, hi = lo - span * .08, hi + span * .08
        total = max(1, len(self.rows) * len(MINUTES) - 1)
        def point(pos, value):
            return QPointF(area.left() + area.width() * pos / total,
                           area.bottom() - area.height() * (float(value) - lo) / (hi - lo))
        for i, values in enumerate(data):
            offset = i * len(MINUTES)
            count = max(0, min(len(MINUTES), self.cursor - offset + 1))
            missing = ~np.isfinite(values[:count])
            edges = np.diff(np.r_[False, missing, False].astype(np.int8))
            for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
                x0 = point(offset + int(start), lo).x()
                x1 = point(offset + int(end), lo).x()
                p.fillRect(QRectF(x0, area.top(), max(1.0, x1 - x0), area.height()), QColor(155, 75, 65, 45))
        p.setPen(QPen(QColor('#29485a'), 1))
        for value in np.linspace(lo, hi, 5):
            y = point(0, value).y()
            p.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            p.drawText(QRectF(0, y - 10, 48, 20), Qt.AlignmentFlag.AlignRight, f'{value:+.1f}')
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        previous = None
        for i, (row, values) in enumerate(zip(self.rows, data)):
            offset = i * len(MINUTES)
            count = max(0, min(len(MINUTES), self.cursor - offset + 1))
            path, active, first, last = QPainterPath(), False, None, None
            lunch_bridge = None
            for t in range(count):
                if not np.isfinite(values[t]):
                    active = False
                    continue
                pt = point(offset + t, values[t])
                if not active:
                    path.moveTo(pt)
                    if last and SPLIT - 5 <= last[0] < SPLIT <= t <= SPLIT + 10:
                        lunch_bridge = (last[1], pt)
                    active = True
                else:
                    path.lineTo(pt)
                first = first or (t, pt)
                last = (t, pt)
            p.setPen(QPen(QColor('#38bdf8'), 1.8))
            p.drawPath(path)
            if lunch_bridge:
                p.setPen(QPen(QColor('#95aab9'), 1, Qt.PenStyle.DashLine))
                p.drawLine(*lunch_bridge)
            # 仅连接相邻交易日的收盘与开盘有效端点；虚线不代表真实跨日行情。
            if previous is not None and first is not None and previous[0] == i - 1:
                if previous[1] >= len(MINUTES) - 10 and first[0] <= 10:
                    p.setPen(QPen(QColor('#95aab9'), 1, Qt.PenStyle.DashLine))
                    p.drawLine(previous[2], first[1])
            previous = (i, last[0], last[1]) if last is not None else None
            x = point(offset, lo).x()
            p.setPen(QColor('#f19a83' if row['error'] or self.sector not in row['sectors'] else '#8bb4cc'))
            suffix = ' 缺' if row['error'] else (' 无板块' if self.sector not in row['sectors'] else f" {row['samples']}分")
            p.drawText(QRectF(x, area.bottom() + 5, max(65, area.width() / len(self.rows)), 22), row['day'][5:] + suffix)
        x = point(min(self.cursor, total), lo).x()
        p.setPen(QPen(QColor('#f7b731'), 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rows:
            width = max(1, self.width() - 70)
            index = int(round(max(0.0, min(1.0, (event.position().x() - 52) / width)) * (len(self.rows) * len(MINUTES) - 1)))
            self.selected.emit(index)


class MultiDayDialog(QDialog):
    position_selected = pyqtSignal(str, int, str)

    def __init__(self, days, source, selected_sector='', metric='vwap_bias', parent=None):
        super().__init__(parent)
        self.setWindowTitle('多日潮汐回放 · 只读')
        self.resize(1100, 600)
        self.setStyleSheet('QDialog,QWidget{background:#081119;color:#d9e6f0} QComboBox,QPushButton{background:#102535;color:#d9e6f0;padding:5px}')
        self.days = tuple(sorted(set(days)))
        self.source_config = (source.root or get_app_root(), source.path, source.include_industry, source.enable_tdx)
        self._cancel = threading.Event()
        self._loading = False
        self.rows = []
        self._initial_sector = selected_sector
        self.result = _Result(self)
        self.result.ready.connect(self._loaded)
        self.result.progress.connect(lambda i, n, day: self.status.setText(f'加载 {i + 1}/{n} · {day}'))
        self.start_day = QComboBox()
        self.start_day.addItems(self.days)
        self.metric = QComboBox()
        for label, key in METRICS:
            self.metric.addItem(label, key)
        self.metric.setCurrentIndex(max(0, self.metric.findData(metric)))
        self.sector = QComboBox()
        self.load_btn = QPushButton('加载')
        self.play = QPushButton('播放')
        self.play.setCheckable(True)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.clock = QLabel('—')
        self.status = QLabel('采样分钟≠完整逐分钟；虚线为跨日连接')
        self.plot = MultiDayPlot()
        bar = QHBoxLayout()
        for w in (QLabel('起始'), self.start_day, self.load_btn, self.metric, self.sector, self.play):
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
        self.slider.valueChanged.connect(self._update_view)
        self.plot.selected.connect(self.slider.setValue)
        self.sector.currentIndexChanged.connect(self._update_view)
        self.metric.currentIndexChanged.connect(self._update_view)
        self.play.toggled.connect(self._play)
        self._link_timer = QTimer(self)
        self._link_timer.setSingleShot(True)
        self._link_timer.setInterval(150)
        self._link_timer.timeout.connect(self._emit_position)

    def load(self):
        if self._loading or not self.days:
            return
        from JohnsonUtil import commonTips as cct
        days = trading_days(self.start_day.currentText(), self.days[-1], cct.get_day_istrade_date)
        self._cancel.clear()
        self._loading = True
        self.load_btn.setEnabled(False)
        self.play.setChecked(False)
        self._link_timer.stop()
        self.rows = []
        self.plot.set_view([], '', self.metric.currentData(), 0)
        self.status.setText('正在读取多日分钟缓存…')
        self._job = _Loader(days, *self.source_config, self.result, self._cancel)
        QThreadPool.globalInstance().start(self._job)

    def _loaded(self, payload):
        self._loading = False
        self._job = None
        self.load_btn.setEnabled(True)
        if self._cancel.is_set():
            return
        rows, error = payload
        if error:
            self.status.setText('加载失败 · ' + error)
            return
        self.rows = rows
        sectors = sorted({name for row in rows for name in row['sectors']})
        self.sector.blockSignals(True)
        self.sector.clear()
        self.sector.addItems(sectors)
        self.sector.setCurrentIndex(max(0, self.sector.findText(self._initial_sector)))
        self.sector.blockSignals(False)
        self.slider.setRange(0, max(0, len(rows) * len(MINUTES) - 1))
        self.slider.setValue(0)
        self._update_view()

    def _update_view(self, *_args):
        if not self.rows:
            return
        index = self.slider.value()
        row = self.rows[min(index // len(MINUTES), len(self.rows) - 1)]
        slot = index % len(MINUTES)
        self.clock.setText(f"{row['day'][5:]} {minute_label(slot)}")
        unavailable = bool(row['error']) or slot > row['latest']
        no_sector = self.sector.currentText() not in row['sectors']
        missing = (f" · 缺失 {row['error']} · 单日明细未联动" if row['error'] else
                   ' · 当前时刻缺样 · 单日明细未联动' if unavailable else
                   ' · 当日无此板块 · 单日明细未联动' if no_sector else ' · 浅红缺样 · 虚线衔接')
        self.status.setText(f"{row['day']} · 当日缓存采样 {row['samples']}/{len(MINUTES)}分 · 股票 {row['stocks']}/{row['total']}"
                            + missing)
        self.status.setToolTip(f"名册 {row['roster'] or '缺失'}；统计实际有报价的分钟及股票，采样分钟不足不等于缺少同等数量的逐笔数据；"
                               '仅用历史缓存，不含实时盘口；每日指标独立计算，跨日虚线不代表连续收益。行业归属采用当前可用映射，可能与历史不一致。')
        self.plot.set_view(self.rows, self.sector.currentText(), self.metric.currentData(), index)
        self._link_timer.start()

    def _emit_position(self):
        if self.rows:
            index = self.slider.value()
            row = self.rows[min(index // len(MINUTES), len(self.rows) - 1)]
            slot = index % len(MINUTES)
            if row['latest'] >= slot and not row['error'] and self.sector.currentText() in row['sectors']:
                self.position_selected.emit(row['day'], slot, self.sector.currentText())

    def _play(self, checked):
        self.play.setText('暂停' if checked else '播放')
        if checked:
            if self.slider.value() >= self.slider.maximum():
                self.slider.setValue(0)
            self.timer.start()
        else:
            self.timer.stop()

    def _step(self):
        if self.slider.value() >= self.slider.maximum():
            self.play.setChecked(False)
        else:
            self.slider.setValue(self.slider.value() + 1)

    def closeEvent(self, event):
        self._cancel.set()
        self.timer.stop()
        self._link_timer.stop()
        super().closeEvent(event)

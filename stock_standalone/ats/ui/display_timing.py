"""Opt-in Qt delivery, input-to-paint and event-loop measurements."""
import sys
import threading
import time
import traceback

from PyQt6.QtCore import QEvent, QObject, QTimer, Qt
from PyQt6.QtWidgets import QAbstractItemView

from ats import performance


class _ViewportTiming(QObject):
    def __init__(self, view, name):
        super().__init__(view)
        self.view = view
        self.labels = {"view": name, "view_instance": id(view)}
        self.frame = None
        self.commit = None
        self.last_painted = None
        self.input = None
        self.viewport = view.viewport() if hasattr(view, 'viewport') else view
        self.viewport.installEventFilter(self)
        if self.viewport is not view:
            view.installEventFilter(self)

    def _position(self):
        index = self.view.currentIndex()
        return (index.row(), index.column(), self.view.verticalScrollBar().value(),
                self.view.horizontalScrollBar().value())

    def eventFilter(self, target, event):
        kind = event.type()
        if isinstance(self.view, QAbstractItemView) and kind in (
            QEvent.Type.KeyPress, QEvent.Type.Wheel, QEvent.Type.MouseButtonPress,
        ):
            self.input = time.perf_counter_ns(), kind.name, self._position()
        if target is self.viewport and kind == QEvent.Type.Paint:
            now = time.perf_counter_ns()
            if self.commit is not None:
                started, self.commit = self.commit, None
                performance.record('gui.model_to_paint', (now - started) / 1e6, self.frame, **self.labels)
                identity = tuple(self.frame.get(key) for key in (
                    'sync_session', 'trade_date', 'source_version', '_ats_receive_seq',
                    '_ats_ui_revision', 'sector_revision',
                ))
                if any(value is not None for value in identity) and identity != self.last_painted:
                    self.last_painted = identity
                    performance.record('gui.first_paint', (now - started) / 1e6, self.frame, **self.labels)
                    performance.record_source_age('gui.source_to_paint', self.frame, **self.labels)
                    for key, stage in (
                        ('_ats_mailbox_perf_ns', 'gui.mailbox_to_paint'),
                        ('_ats_accept_perf_ns', 'gui.accept_to_paint'),
                        ('_ats_receive_perf_ns', 'ipc.receive_to_paint'),
                    ):
                        origin = self.frame.get(key)
                        if origin is not None:
                            performance.record(stage, (now - origin) / 1e6, self.frame, **self.labels)
            if self.input is not None:
                started, kind, previous = self.input
                if self._position() != previous:
                    performance.record('gui.input_to_paint', (now - started) / 1e6,
                                       self.frame, input=kind, **self.labels)
                self.input = None
        return False


def watch_view(view, name):
    if not performance.ENABLED:
        return None
    observer = getattr(view, '_ats_view_timing', None)
    if observer is None:
        observer = view._ats_view_timing = _ViewportTiming(view, name)
    return observer


def mark_view_commit(view, name, frame=None):
    observer = watch_view(view, name)
    if observer is not None:
        metadata = performance.frame_metadata(frame)
        if observer.commit is None or observer.frame != metadata:
            observer.commit = time.perf_counter_ns()
        observer.frame = metadata


class GuiHeartbeat(QObject):
    def __init__(self, parent, queue_state):
        super().__init__(parent)
        self._queue_state = queue_state
        self._queues = {}
        self._last = time.perf_counter_ns()
        self._stop = threading.Event()
        self._gui_thread = threading.get_ident()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(20)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.destroyed.connect(self._stop.set)
        threading.Thread(target=self._watch, name='ATS-GuiLatency', daemon=True).start()

    def _tick(self):
        now = time.perf_counter_ns()
        elapsed = (now - self._last) / 1e6
        self._last = now
        self._queues = self._queue_state()
        performance.record('gui.heartbeat', max(0, elapsed - 20), **self._queues)

    def _watch(self):
        reported = 0
        while not self._stop.wait(.025):
            last = self._last
            overdue = (time.perf_counter_ns() - last) / 1e6 - 20
            if overdue >= 100 and last != reported:
                reported = last
                frame = sys._current_frames().get(self._gui_thread)
                stack = traceback.extract_stack(frame, limit=12) if frame is not None else ()
                performance.record('gui.stall', overdue, active_task=performance.active_stage(self._gui_thread),
                                   stack=[f'{entry.filename}:{entry.lineno}:{entry.name}' for entry in stack],
                                   **self._queues)

    def stop(self):
        self._stop.set()
        self._timer.stop()

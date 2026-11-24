"""Budgeted delivery of the latest pending display-only tasks."""
import logging
import math
import time

from PyQt6.QtCore import QObject, QTimer, Qt

from ats.performance import measure, record


class LatestUiTasks(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self._tasks = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._drain)

    def submit(self, key, delay_ms, callback, frame=None):
        previous = self._tasks.get(key)
        due = previous[0] if previous else time.perf_counter() + delay_ms / 1000
        self._tasks[key] = due, callback, frame
        record('gui.fanout.queued', 0, frame, task=key, pending=len(self._tasks), coalesced=bool(previous))
        self._arm()

    def _arm(self):
        if not self._tasks:
            return
        due = min(task[0] for task in self._tasks.values())
        delay = max(0, math.ceil((due - time.perf_counter()) * 1000))
        if not self._timer.isActive() or self._timer.remainingTime() > delay:
            self._timer.start(delay)

    def _drain(self):
        parent = self.parent()
        if getattr(parent, '_is_closing', False) or getattr(parent, '_close_requested', False):
            self._tasks.clear()
            return
        deadline = time.perf_counter() + .005
        ran = 0
        with measure('gui.fanout.slice', pending=len(self._tasks)):
            while self._tasks and (not ran or time.perf_counter() < deadline):
                key = min(self._tasks, key=lambda name: self._tasks[name][0])
                due, callback, frame = self._tasks[key]
                if time.perf_counter() < due:
                    break
                del self._tasks[key]
                ran += 1
                try:
                    with measure('gui.fanout.task', frame, task=key):
                        callback()
                except Exception:
                    logging.getLogger(__name__).exception("Deferred UI task failed: %s", key)
        self._arm()

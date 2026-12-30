# -*- coding: utf-8 -*-
"""Zero-dependency multiprocessing initializer helpers.

Kept separate from instock_MonitorTK.py so lightweight spawned workers
(e.g., SyncManager) never trigger heavy GUI/pandas/numpy/PyQt imports.
"""
import signal
import sys


def init_manager_process():
    """Ignore console interrupt signals inside SyncManager worker processes."""
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, signal.SIG_IGN)
        if sys.platform.startswith("win"):
            import ctypes
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, True)
    except Exception:
        pass

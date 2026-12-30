# -*- coding: utf-8 -*-
"""Zero-dependency multiprocessing initializer helpers.

Kept separate from instock_MonitorTK.py so lightweight spawned workers
(e.g., SyncManager) never trigger heavy GUI/pandas/numpy/PyQt imports.
"""
import os
import signal
import subprocess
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


def build_hotkey_rotator_cmd(level_val: str = "WARN") -> list:
    """Build lightweight early-routed command for --hotkey-rotator subprocess."""
    lvl = str(level_val or "WARN")
    exe_name = os.path.basename(sys.executable or "").lower()
    is_frozen = bool(getattr(sys, "frozen", False)) or ("instock_monitortk" in exe_name)
    if is_frozen:
        return [sys.executable, "--hotkey-rotator", lvl]
    entry = ""
    if sys.argv and sys.argv[0]:
        cand = os.path.abspath(sys.argv[0])
        if cand.lower().endswith("instock_monitortk.py") and os.path.isfile(cand):
            entry = cand
    if not entry:
        from sys_utils import get_app_root
        entry = os.path.join(get_app_root(), "instock_MonitorTK.py")
    return [sys.executable, entry, "--hotkey-rotator", lvl]


class HotkeySubprocessProcess:
    """Drop-in subprocess wrapper exposing mp.Process-compatible lifecycle API.

    Bypasses multiprocessing.spawn / __mp_main__ so the hotkey rotator child
    routes straight into hotkey_rotator.main() before heavy imports execute.
    """

    def __init__(self, level_val: str = "WARN", name: str = "HotkeyRotatorProcess"):
        self.level_val = str(level_val or "WARN")
        self.name = name
        self._proc = None

    @property
    def pid(self):
        return self._proc.pid if self._proc is not None else None

    @property
    def exitcode(self):
        return self._proc.poll() if self._proc is not None else None

    def start(self) -> None:
        if self._proc is not None:
            return
        cmd = build_hotkey_rotator_cmd(self.level_val)
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        self._proc = subprocess.Popen(
            cmd,
            creationflags=creationflags,
            close_fds=True,
        )

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def terminate(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()

    def kill(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()

    def join(self, timeout=None) -> None:
        if self._proc is None:
            return
        try:
            self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


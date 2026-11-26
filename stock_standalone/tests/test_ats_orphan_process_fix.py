# -*- coding: utf-8 -*-
"""tests/test_ats_orphan_process_fix.py — ATS 退出防线与多进程孤儿残留修复验证"""

from __future__ import annotations

import os
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_linkage_service_exits_automatically_when_parent_dies(monkeypatch):
    import linkage_service

    class _DeadParent:
        def is_alive(self):
            return False

    monkeypatch.setattr(linkage_service.multiprocessing, "parent_process", lambda: _DeadParent())

    class _EmptyQ:
        def get(self, timeout=1.0):
            raise queue.Empty()

        def get_nowait(self):
            raise queue.Empty()

    svc = linkage_service.LinkageService(_EmptyQ())
    t0 = time.monotonic()
    svc.run()
    elapsed = time.monotonic() - t0
    assert svc._running is False
    assert elapsed < 1.0


def test_sbc_bootloader_children_matches_nuitka_onefile_temp_exe_and_mp_fork(monkeypatch):
    import psutil
    from ats.ui import sbc_launcher

    monkeypatch.setattr(sbc_launcher, "is_packaged_env", lambda: True)
    if sys.platform != "win32":
        monkeypatch.setattr(sbc_launcher.sys, "platform", "win32")

    class _FakeProc:
        pid = 1000
        args = [r"D:\JohnsonProgram\instockMonitorTK\ATS_Terminal_Nuitka.exe", "--sbc-hold"]

    class _FakeChild:
        def __init__(self, pid, exe_path, cmdline):
            self.pid = pid
            self._exe = exe_path
            self._cmd = cmdline

        def exe(self):
            return self._exe

        def cmdline(self):
            return self._cmd

    fake_children = [
        # Nuitka Onefile 内层解压进程：目录不同但 exe 基名相同
        _FakeChild(1001, r"G:\Temp\ATS_Nuitka\ATS_Terminal_Nuitka.exe", [r"G:\Temp\ATS_Nuitka\ATS_Terminal_Nuitka.exe", "--sbc-hold"]),
        # 衍生 multiprocessing 孤儿孙子进程：带 --multiprocessing-fork
        _FakeChild(1002, r"G:\Temp\ATS_Nuitka\ATS_Terminal_Nuitka.exe", [r"G:\Temp\ATS_Nuitka\ATS_Terminal_Nuitka.exe", "--multiprocessing-fork", "parent_pid=1001"]),
        # 无关系统进程：不应误匹配
        _FakeChild(1003, r"C:\Windows\System32\conhost.exe", ["conhost.exe"]),
    ]

    class _FakePsutilParent:
        def __init__(self, pid):
            assert pid == 1000

        def children(self, recursive=True):
            assert recursive is True
            return fake_children

    monkeypatch.setattr(psutil, "Process", _FakePsutilParent)
    matched = sbc_launcher.SBCProcessManager._sbc_bootloader_children(_FakeProc())
    assert [c.pid for c in matched] == [1001, 1002]


def test_reap_multiprocessing_children_collects_orphan_mp_fork_descendants(monkeypatch):
    import psutil
    from ats import shutdown

    monkeypatch.setattr(shutdown.multiprocessing, "active_children", lambda: [])
    killed = []

    class _FakeOrphan:
        def __init__(self, pid, cmdline):
            self.pid = pid
            self._cmd = cmdline

        def cmdline(self):
            return self._cmd

        def terminate(self):
            killed.append(("term", self.pid))

        def wait(self, timeout=None):
            return 0

        def kill(self):
            killed.append(("kill", self.pid))

    class _FakeSelfProc:
        def __init__(self, pid):
            assert pid == os.getpid()

        def children(self, recursive=True):
            return [
                _FakeOrphan(2001, ["ATS_Terminal_Nuitka.exe", "--multiprocessing-fork", "parent_pid=1"]),
                _FakeOrphan(2002, ["conhost.exe"]),
            ]

    monkeypatch.setattr(psutil, "Process", _FakeSelfProc)
    ok = shutdown.reap_multiprocessing_children(time.monotonic() + 2.0)
    assert ok is True
    assert ("term", 2001) in killed
    assert all(pid != 2002 for _, pid in killed)

"""每进程影子分片：RAMDisk 追加、原子检查点、滚动 Zstd 压缩转储及运行中降级。"""
from __future__ import annotations

import atexit
from typing import Any, Dict, Optional
import logging
import os
import shutil
import threading
import time
import weakref

from ats.fusion.shadow_io import ram_directory
from ats.fusion.shadow_compression import compress_file_verified, preferred_ext

logger = logging.getLogger(__name__)
_writers = set()
_registry_lock = threading.RLock()
_by_path = weakref.WeakValueDictionary()
_started = False
_ramdisk_bypass = False
MAX_PENDING_BYTES = 64 * 1024 * 1024


def set_ramdisk_bypass(enabled: bool) -> None:
    """设置是否全局旁路 RAMDisk（高水位/熔断时由存储守卫切换为直写 SSD）。"""
    global _ramdisk_bypass
    _ramdisk_bypass = bool(enabled)


def is_ramdisk_bypassed() -> bool:
    return bool(_ramdisk_bypass)


def rotate_all_writers(*, force: bool = False) -> Dict[str, Any]:
    """对所有活跃 ShadowWriter 执行滚动压缩转储，释放 RAMDisk 热段空间。"""
    with _registry_lock:
        writers = list(_writers)
    offloaded = []
    errors = []
    for writer in writers:
        try:
            target = writer.rotate_and_offload(force=force)
            if target:
                offloaded.append(target)
        except Exception as exc:
            errors.append(str(exc))
            logger.warning("滚动压缩转储影子分片失败: %s", exc)
    return {"offloaded": offloaded, "errors": errors}


def _checkpoint_all(close=False):
    with _registry_lock:
        writers = list(_writers)
    for writer in writers:
        try:
            writer.close(force=True) if close else writer.checkpoint()
        except (OSError, RuntimeError):
            logger.exception("影子检查点失败，未落盘记录保留于内存/RAMDisk")


def _register(writer):
    global _started
    with _registry_lock:
        _writers.add(writer)
        if _started:
            return
        _started = True
    def run():
        from ats.archive_policy import archive_window
        wait_sec = 30.0
        while True:
            threading.Event().wait(wait_sec)
            try:
                window, _ = archive_window()
                if window == "close":
                    _checkpoint_all()
                with _registry_lock:
                    has_pending = any(w._checkpoint_pending() for w in _writers)
                wait_sec = 30.0 if has_pending else 180.0
            except Exception:
                wait_sec = 120.0
                logger.exception("影子收盘检查点调度失败")
    threading.Thread(target=run, name="FusionShadowCheckpoint", daemon=True).start()
    atexit.register(_checkpoint_all, True)


def open_writer(directory, day):
    key = (os.path.normcase(os.path.abspath(directory)), day, os.getpid())
    with _registry_lock:
        writer = _by_path.get(key)
        if writer is not None:
            with writer._lock:
                if not writer._closed:
                    writer._users += 1
                    return writer
        writer = ShadowWriter(directory, day)
        _by_path[key] = writer
        return writer


class ShadowWriter:
    # 盘中已直写 RAMDisk：仅在 30 分钟定时窗口或内存水位触顶(16MB/20000条)时向本地 SSD 同步并 fsync，
    # 正常退出与收盘窗口会执行统一持久化落盘。
    CHECKPOINT_INTERVAL_SECONDS = 30 * 60.0
    CHECKPOINT_BATCH_BYTES = 16 * 1024 * 1024
    CHECKPOINT_MAX_RECORDS = 20000
    ROTATE_SEGMENT_BYTES = 16 * 1024 * 1024

    def __init__(self, directory, day, *, rotate_bytes=None):
        self._lock = threading.RLock()
        self._directory = directory
        self._day = day
        self._rotate_bytes = int(rotate_bytes) if rotate_bytes is not None else self.ROTATE_SEGMENT_BYTES
        self._seg_index = 0
        self._pending = []
        self._pending_bytes = 0
        self._last_checkpoint_ts = time.monotonic()
        self._closed = False
        self._users = 1
        self._local_committed_size = None
        self._fh = None
        os.makedirs(directory, exist_ok=True)
        name = "{}_{}.jsonl".format(day, os.getpid())
        self.local = os.path.join(directory, name)
        self.path = self.local
        self.on_ramdisk = False
        ram = None if is_ramdisk_bypassed() else ram_directory(directory)
        self._ram_dir = ram
        if ram:
            try:
                os.makedirs(ram, exist_ok=True)
                self.path = os.path.join(ram, name)
                self._restore()
                self._fh = open(self.path, "ab", buffering=65536)
                self.on_ramdisk = True
            except (OSError, RuntimeError):
                logger.warning("影子 RAMDisk 初始化失败，降级本地", exc_info=True)
                self.path = self.local
        if self._fh is None:
            self._fh = open(self.local, "ab", buffering=65536)
        _register(self)

    def _restore(self):
        """同 PID 重启时恢复未落盘后缀；不得以较旧 RAM 副本覆盖本地。"""
        local_size = os.path.getsize(self.local) if os.path.exists(self.local) else 0
        ram_size = os.path.getsize(self.path) if os.path.exists(self.path) else 0
        if ram_size > local_size:
            with open(self.path, "rb") as source:
                if local_size:
                    with open(self.local, "rb") as local:
                        for chunk in iter(lambda: local.read(1024 * 1024), b""):
                            if source.read(len(chunk)) != chunk:
                                raise RuntimeError("RAMDisk 与本地影子前缀不一致，拒绝覆盖")
                self._pending = [source.read()]
                self._pending_bytes = len(self._pending[0])
            self._checkpoint_pending()
        elif local_size:
            shutil.copyfile(self.local, self.path)

    def _checkpoint_pending(self):
        if not self._pending:
            return
        os.makedirs(os.path.dirname(self.local), exist_ok=True)
        # Single PID writer: append only the uncommitted suffix. Failed writes
        # roll back to the confirmed prefix; RAM/pending remain available.
        with open(self.local, "ab", buffering=0) as target:
            actual = target.tell()
            start = self._local_committed_size
            if start is None:
                start = self._local_committed_size = actual
            if actual < start:
                raise RuntimeError("影子持久化前缀被截断，拒绝静默追加")
            if actual > start:
                target.truncate(start)  # retry a previously failed rollback
            try:
                for data in self._pending:
                    if target.write(data) != len(data):
                        raise OSError("影子检查点写入不完整")
                target.flush()
                os.fsync(target.fileno())
                self._local_committed_size = target.tell()
            except (OSError, RuntimeError):
                target.truncate(start)
                target.flush()
                raise
            self._pending.clear()
            self._pending_bytes = 0
            self._last_checkpoint_ts = time.monotonic()

    def _fallback(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self._checkpoint_pending()
        self.path = self.local
        self.on_ramdisk = False
        self._fh = open(self.local, "ab", buffering=65536)
        logger.warning("影子 RAMDisk 运行中不可用，已降级本地: %s", self.local)

    def _next_segment_archive_path(self) -> str:
        ext = preferred_ext()
        pid = os.getpid()
        while True:
            cand = os.path.join(self._directory, f"{self._day}_{pid}_s{self._seg_index:03d}.jsonl{ext}")
            if not os.path.exists(cand):
                return cand
            self._seg_index += 1

    def rotate_and_offload(self, *, force: bool = False):
        """将当前 RAMDisk 热分片流式 Zstd/Gzip 压缩转储至 SSD，校验无误后立即删除 RAM 副本。"""
        with self._lock:
            if self._closed or not self.on_ramdisk:
                return None
            if self._fh is not None:
                self._fh.flush()
            ram_size = os.path.getsize(self.path) if os.path.isfile(self.path) else 0
            if not force and ram_size < self._rotate_bytes:
                return None
            if ram_size <= 0:
                if is_ramdisk_bypassed():
                    if self._fh is not None:
                        self._fh.close()
                    self.path = self.local
                    self.on_ramdisk = False
                    self._fh = open(self.local, "ab", buffering=65536)
                return None

            old_ram_path = self.path
            old_local_path = self.local
            if self._fh is not None:
                self._fh.close()
                self._fh = None
            archive_target = self._next_segment_archive_path()
            try:
                compress_file_verified(old_ram_path, archive_target, use_zstd=True, level=3)
            except Exception:
                # 压缩转储失败：安全回退，保证原分片完整不丢数
                self._fh = open(old_ram_path, "ab", buffering=65536)
                raise

            # 校验落盘成功后删除 RAMDisk 热分片及对应未压缩 SSD 预写副本
            try:
                if os.path.isfile(old_ram_path):
                    os.unlink(old_ram_path)
            except OSError:
                pass
            if old_local_path and os.path.abspath(old_local_path) != os.path.abspath(old_ram_path):
                if os.path.isfile(old_local_path):
                    try:
                        os.unlink(old_local_path)
                    except OSError:
                        pass

            self._pending.clear()
            self._pending_bytes = 0
            self._local_committed_size = 0
            self._last_checkpoint_ts = time.monotonic()
            self._seg_index += 1

            next_name = f"{self._day}_{os.getpid()}_s{self._seg_index:03d}.jsonl"
            self.local = os.path.join(self._directory, next_name)
            if is_ramdisk_bypassed() or not self._ram_dir:
                self.path = self.local
                self.on_ramdisk = False
                self._fh = open(self.local, "ab", buffering=65536)
            else:
                os.makedirs(self._ram_dir, exist_ok=True)
                self.path = os.path.join(self._ram_dir, next_name)
                self._fh = open(self.path, "ab", buffering=65536)
                self.on_ramdisk = True
            return archive_target

    def write(self, text):
        data = text.encode("utf-8")
        with self._lock:
            if self._closed:
                raise ValueError("shadow writer is closed")
            if self.on_ramdisk:
                if is_ramdisk_bypassed():
                    try:
                        self.rotate_and_offload(force=True)
                    except OSError:
                        self._fallback()
                    if not self.on_ramdisk:
                        start = self._fh.tell()
                        try:
                            if self._fh.write(data) != len(data):
                                raise OSError("影子写入不完整")
                        except OSError:
                            self._fh.truncate(start)
                            raise
                        return
                self._pending.append(data)
                self._pending_bytes += len(data)
                try:
                    if self._pending_bytes >= MAX_PENDING_BYTES:
                        raise OSError("影子待落盘缓冲达到容量上限")
                    if not os.path.isfile(self.path):
                        raise OSError("RAMDisk 分片已消失")
                    if self._fh.write(data) != len(data):
                        raise OSError("RAMDisk 写入不完整")
                    if self._fh.tell() >= self._rotate_bytes:
                        self.rotate_and_offload(force=True)
                    else:
                        # 保护 SSD：盘中写入 RAMDisk，仅达到 30 分钟同步窗口或内存安全上限(16MB/20000条)时才向本地盘 checkpoint + fsync
                        now_mono = time.monotonic()
                        if (
                            self._pending_bytes >= self.CHECKPOINT_BATCH_BYTES
                            or len(self._pending) >= self.CHECKPOINT_MAX_RECORDS
                            or (now_mono - getattr(self, "_last_checkpoint_ts", 0.0)) >= self.CHECKPOINT_INTERVAL_SECONDS
                        ):
                            self._checkpoint_pending()
                except OSError:
                    self._fallback()
            else:
                # 本地失败时回滚残行，避免下一次追加到半条 JSON 后面。
                start = self._fh.tell()
                try:
                    if self._fh.write(data) != len(data):
                        raise OSError("影子写入不完整")
                except OSError:
                    self._fh.truncate(start)
                    raise

    def flush(self):
        with self._lock:
            if self._fh is not None:
                self._fh.flush()

    def checkpoint(self):
        with self._lock:
            if self._closed:
                return
            if self._fh is not None:
                self._fh.flush()
            if self.on_ramdisk:
                self._checkpoint_pending()
            elif self._fh is not None:
                os.fsync(self._fh.fileno())

    def close(self, force=False):
        with self._lock:
            if self._closed:
                return
            self.checkpoint()
            if not force and self._users > 1:
                self._users -= 1
                return
            if self._fh is not None:
                self._fh.close()
                self._fh = None
            self._closed = True
        with _registry_lock:
            _writers.discard(self)

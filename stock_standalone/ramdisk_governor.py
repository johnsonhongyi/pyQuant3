# -*- coding: utf-8 -*-
"""RAMDisk 全局存储水位守卫与 24x7 自动清理/裁切/转储治理模块。

职责：
1. 按 4 级水位 + 迟滞回差监测 RAMDisk（默认 G:\\）容量：
   - L0 NORMAL：正常使用 RAMDisk（used < 60%）
   - L1 WARN：进入 >= 60%，回落 < 52% 解除；清理过期 Temp 与前日 shadow 文件
   - L2 HIGH：进入 >= 75% 或 free < 600MB，回落 < 60% 且 free >= 700MB 解除；强制分段转储 SSD 与清理孤儿目录
   - L3 CRITICAL：进入 >= 85% 或 free < 300MB，回落 < 65% 且 free >= 600MB 解除；开启绕过直写 SSD 降级并全量告警
2. 联动 JSONData/tdx_hdf5_api.py 动态下调 HDF5 裁切阈值 prune_ratio，抑制盘中 H5 膨胀。
3. 严禁裸路径推导，统一通过 sys_utils.get_app_root() + sys_utils.safe_resolve_path() 解析物理路径。
"""
from __future__ import annotations

import datetime
import logging
import os
import re
import shutil
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

LEVEL_NORMAL = 0
LEVEL_WARN = 1
LEVEL_HIGH = 2
LEVEL_CRITICAL = 3

LEVEL_NAMES: Dict[int, str] = {
    LEVEL_NORMAL: "NORMAL",
    LEVEL_WARN: "WARN",
    LEVEL_HIGH: "HIGH",
    LEVEL_CRITICAL: "CRITICAL",
}

_HASH_DIR_RE = re.compile(r"^[0-9a-f]{16}$", re.IGNORECASE)
_DAY_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:_|\.)")
_HOT_POOL_DAY_RE = re.compile(r"^hot_pool_(\d{4}-\d{2}-\d{2})\.")
_DPM_NPZ_DAY_RE = re.compile(
    r"^(?:daily_pos_matrix|exhaustion_matrix|main_uptrend_matrix)_(\d{4}-\d{2}-\d{2})\.npz(?:\.tmp)?$"
)
_MB = 1024.0 * 1024.0


def _in_pytest() -> bool:
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _safe_path(path: Any) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        import sys_utils

        resolved = sys_utils.safe_resolve_path(raw)
        if resolved:
            return str(resolved)
    except Exception:
        pass
    return os.path.abspath(raw)


def _resolve_app_root(explicit_root: Optional[str] = None) -> str:
    if explicit_root:
        return _safe_path(explicit_root)
    try:
        import sys_utils

        root = sys_utils.get_app_root()
        if root:
            return _safe_path(root)
    except Exception:
        pass
    if getattr(sys, "frozen", False):
        return _safe_path(os.path.dirname(os.path.abspath(sys.executable)))
    return _safe_path(os.getcwd())


def _resolve_ramdisk_root(explicit_root: Optional[str] = None) -> str:
    if explicit_root is not None:
        return _safe_path(explicit_root) if str(explicit_root).strip() else ""
    if _in_pytest():
        return ""
    try:
        from JohnsonUtil import commonTips as cct

        ram_dir = cct.get_ramdisk_dir()
        if ram_dir and os.path.isdir(ram_dir):
            return _safe_path(ram_dir)
    except Exception:
        pass
    if os.name == "nt" and os.path.isdir("G:\\"):
        return "G:\\"
    return ""


def _dir_newest_mtime(path: str) -> float:
    newest = 0.0
    try:
        newest = max(newest, os.path.getmtime(path))
    except OSError:
        return 0.0
    try:
        for root, dirs, files in os.walk(path):
            for name in files:
                try:
                    st = os.stat(os.path.join(root, name))
                    if st.st_mtime > newest:
                        newest = st.st_mtime
                except OSError:
                    continue
            for name in dirs:
                try:
                    st = os.stat(os.path.join(root, name))
                    if st.st_mtime > newest:
                        newest = st.st_mtime
                except OSError:
                    continue
    except OSError:
        pass
    return newest


def _dir_in_use(path: str) -> bool:
    """判断解包目录是否被存活进程占用（同机 TK/ATS 双 EXE 并存时的安全闸）。

    Windows 下已映射的 .dll/.pyd/.exe 拒绝写打开；任一原生模块被锁即视为存活进程仍在使用，
    整个目录不得清理（即使其文件 mtime 很老）。
    """
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                if not name.lower().endswith((".dll", ".pyd", ".exe")):
                    continue
                try:
                    with open(os.path.join(root, name), "r+b"):
                        pass
                except PermissionError:
                    return True
                except OSError:
                    continue
    except OSError:
        return True
    return False


def _dir_total_bytes(path: str) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _remove_tree_best_effort(path: str) -> Tuple[int, int]:
    """尽力清理目录内未加锁文件并返回 (deleted_files, freed_bytes)。"""
    deleted = 0
    freed = 0
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files:
            fpath = os.path.join(root, name)
            try:
                sz = os.path.getsize(fpath)
            except OSError:
                sz = 0
            try:
                os.unlink(fpath)
                deleted += 1
                freed += sz
            except OSError:
                continue
        for name in dirs:
            dpath = os.path.join(root, name)
            try:
                os.rmdir(dpath)
            except OSError:
                continue
    try:
        os.rmdir(path)
    except OSError:
        pass
    return deleted, freed


def _next_level_with_hysteresis(current_level: int, used_pct: float, free_mb: float) -> int:
    """带迟滞回差的 4 级水位状态机。"""
    if used_pct >= 85.0 or free_mb < 300.0:
        trigger = LEVEL_CRITICAL
    elif used_pct >= 75.0 or free_mb < 600.0:
        trigger = LEVEL_HIGH
    elif used_pct >= 60.0:
        trigger = LEVEL_WARN
    else:
        trigger = LEVEL_NORMAL

    if trigger >= current_level:
        return trigger

    # 降级需严格跨过各级别回落门槛
    lvl = current_level
    if lvl >= LEVEL_CRITICAL:
        if not (used_pct < 65.0 and free_mb >= 600.0):
            return LEVEL_CRITICAL
        lvl = max(trigger, LEVEL_HIGH)
    if lvl >= LEVEL_HIGH:
        if not (used_pct < 60.0 and free_mb >= 700.0):
            return max(trigger, LEVEL_HIGH)
        lvl = max(trigger, LEVEL_WARN)
    if lvl >= LEVEL_WARN:
        if not (used_pct < 52.0):
            return max(trigger, LEVEL_WARN)
        lvl = LEVEL_NORMAL
    return max(trigger, lvl)


class RamDiskStorageGovernor:
    """24x7 RAMDisk 全局容量守卫：水位分级 + 延迟回差 + 自动清理/转储/降级。"""

    def __init__(
        self,
        ramdisk_root: Optional[str] = None,
        app_root: Optional[str] = None,
        *,
        disk_usage_fn: Optional[Callable[[str], Any]] = None,
        notifier: Optional[Callable[[int, str, Dict[str, Any]], None]] = None,
        sync_global_bypass: bool = True,
        alert_cooldown_sec: float = 300.0,
    ) -> None:
        self._lock = threading.RLock()
        self._ramdisk_root = _resolve_ramdisk_root(ramdisk_root)
        self._app_root = _resolve_app_root(app_root)
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._notifier = notifier
        self._sync_global_bypass = bool(sync_global_bypass)
        self._alert_cooldown_sec = float(alert_cooldown_sec)

        self._level: int = LEVEL_NORMAL
        self._degraded: bool = False
        self._last_step_ts: float = 0.0
        self._last_alert_ts: float = 0.0
        self._last_usage: Dict[str, float] = {
            "total_mb": 0.0,
            "used_mb": 0.0,
            "free_mb": 0.0,
            "used_pct": 0.0,
        }
        self._totals: Dict[str, int] = {
            "steps": 0,
            "freed_bytes": 0,
            "cleaned_shadow_files": 0,
            "cleaned_orphan_dirs": 0,
            "cleaned_temp_entries": 0,
            "cleaned_hot_pool_files": 0,
            "cleaned_v3_npz_files": 0,
            "rotated_segments": 0,
            "alerts_emitted": 0,
        }
        self._last_npz_cleanup_day: str = ""
        self._last_actions: Dict[str, Any] = {}
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def ramdisk_root(self) -> str:
        return self._ramdisk_root

    @property
    def app_root(self) -> str:
        return self._app_root

    @property
    def level(self) -> int:
        with self._lock:
            return self._level

    def is_degraded(self) -> bool:
        with self._lock:
            return self._degraded

    def get_hdf5_prune_ratio(self, is_work_time: bool) -> float:
        with self._lock:
            lvl = self._level
        if lvl >= LEVEL_CRITICAL:
            return 1.02 if is_work_time else 1.0
        if lvl == LEVEL_HIGH:
            return 1.15 if is_work_time else 1.02
        if lvl == LEVEL_WARN:
            return 1.40 if is_work_time else 1.05
        return 1.80 if is_work_time else 1.10

    def _active_persist_dir(self) -> str:
        return os.path.join(self._app_root, "logs", "signal_tracking", "fusion_shadow")

    def _active_hot_pool_persist_dir(self) -> str:
        return os.path.join(self._app_root, "logs", "hot_pool")

    def _active_shadow_ram_dir(self) -> str:
        if not self._ramdisk_root:
            return ""
        try:
            from ats.fusion.shadow_io import ram_directory

            cand = _safe_path(ram_directory(self._active_persist_dir()))
            shadow_parent = os.path.normcase(os.path.join(self._ramdisk_root, "fusion_shadow"))
            if cand and os.path.normcase(os.path.dirname(cand)) == shadow_parent:
                return cand
        except Exception:
            pass
        # 回退一致性哈希路径，便于测试注入独立 ramdisk_root 时仍能精准识别当前活跃 hash 目录
        import hashlib

        norm = os.path.normcase(os.path.abspath(self._active_persist_dir()))
        digest = hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:16]
        return _safe_path(os.path.join(self._ramdisk_root, "fusion_shadow", digest))

    def _probe_usage(self) -> Dict[str, float]:
        if not self._ramdisk_root or not os.path.exists(self._ramdisk_root):
            return {"total_mb": 0.0, "used_mb": 0.0, "free_mb": 0.0, "used_pct": 0.0}
        usage = self._disk_usage_fn(self._ramdisk_root)
        if isinstance(usage, dict):
            total = float(usage.get("total", 0.0))
            used = float(usage.get("used", 0.0))
            free = float(usage.get("free", max(0.0, total - used)))
        else:
            total = float(usage[0])
            used = float(usage[1])
            free = float(usage[2])
        total_mb = total / _MB if total > 0 else 0.0
        used_mb = used / _MB if total > 0 else 0.0
        free_mb = free / _MB if total > 0 else 0.0
        used_pct = (used / total * 100.0) if total > 0 else 0.0
        return {
            "total_mb": round(total_mb, 2),
            "used_mb": round(used_mb, 2),
            "free_mb": round(free_mb, 2),
            "used_pct": round(used_pct, 2),
        }

    def cleanup_fusion_shadow_ramdisk(
        self,
        today: str,
        *,
        now: Optional[float] = None,
        aggressive: bool = False,
        settle_seconds: float = 60.0,
        orphan_max_age_sec: float = 12 * 3600.0,
    ) -> Dict[str, Any]:
        """清理 fusion_shadow RAMDisk 前日残留文件、孤儿 hash 子目录及过期热榜缓存。"""
        now_ts = float(time.time() if now is None else now)
        stats: Dict[str, Any] = {
            "removed_files": 0,
            "archived_files": 0,
            "removed_orphan_dirs": 0,
            "removed_hot_pool_files": 0,
            "freed_bytes": 0,
            "errors": 0,
        }
        if not self._ramdisk_root or not os.path.isdir(self._ramdisk_root):
            return stats

        persist_dir = self._active_persist_dir()
        os.makedirs(persist_dir, exist_ok=True)
        shadow_root = os.path.join(self._ramdisk_root, "fusion_shadow")
        active_ram_dir = self._active_shadow_ram_dir()
        active_norm = os.path.normcase(os.path.abspath(active_ram_dir)) if active_ram_dir else ""

        if os.path.isdir(shadow_root):
            try:
                from ats.fusion.shadow_archive import cleanup_ramdisk_prior_days
            except Exception:
                cleanup_ramdisk_prior_days = None

            if active_ram_dir and os.path.isdir(active_ram_dir) and cleanup_ramdisk_prior_days is not None:
                try:
                    res = cleanup_ramdisk_prior_days(
                        active_ram_dir,
                        persist_dir,
                        today,
                        own_pid=os.getpid(),
                        settle_seconds=settle_seconds,
                        now=now_ts,
                    )
                    stats["removed_files"] += int(res.get("removed", 0))
                    stats["archived_files"] += int(res.get("archived", 0))
                    stats["freed_bytes"] += int(res.get("freed_bytes", 0))
                    stats["errors"] += int(res.get("errors", 0))
                except Exception:
                    stats["errors"] += 1

            age_cutoff = 300.0 if aggressive else float(orphan_max_age_sec)
            try:
                entries = list(os.scandir(shadow_root))
            except OSError:
                entries = []

            for entry in entries:
                if not entry.is_dir():
                    continue
                entry_norm = os.path.normcase(os.path.abspath(entry.path))
                if active_norm and entry_norm == active_norm:
                    continue
                # 仅清理 hash 形态子目录或明确非当前映射目录
                if not _HASH_DIR_RE.match(entry.name):
                    continue
                try:
                    files = [f for f in os.scandir(entry.path) if f.is_file()]
                except OSError:
                    stats["errors"] += 1
                    continue

                if not files:
                    try:
                        os.rmdir(entry.path)
                        stats["removed_orphan_dirs"] += 1
                    except OSError:
                        pass
                    continue

                # 若包含今日文件且最新修改时间较新，保护同机多测试/双实例场景不被误删
                has_today = any(
                    (_DAY_PREFIX_RE.match(f.name) and _DAY_PREFIX_RE.match(f.name).group(1) == today)
                    for f in files
                )
                newest = _dir_newest_mtime(entry.path)
                age = max(0.0, now_ts - newest) if newest > 0 else age_cutoff + 1.0
                if has_today and age < max(age_cutoff, 1800.0):
                    continue
                if age < age_cutoff:
                    continue

                # 在删除孤儿目录前先尝试对前日有效日志做转储保护（若存在 cleanup_ramdisk_prior_days）
                if cleanup_ramdisk_prior_days is not None:
                    try:
                        res = cleanup_ramdisk_prior_days(
                            entry.path,
                            persist_dir,
                            today,
                            own_pid=os.getpid(),
                            settle_seconds=settle_seconds,
                            now=now_ts,
                        )
                        stats["removed_files"] += int(res.get("removed", 0))
                        stats["archived_files"] += int(res.get("archived", 0))
                        stats["freed_bytes"] += int(res.get("freed_bytes", 0))
                    except Exception:
                        stats["errors"] += 1

                # 清理其余残留文件（例如旧 pid.jsonl 或过期 lock）
                del_cnt, freed = _remove_tree_best_effort(entry.path)
                stats["removed_files"] += del_cnt
                stats["freed_bytes"] += freed
                if not os.path.exists(entry.path):
                    stats["removed_orphan_dirs"] += 1

        # 清理 RAMDisk 上的前日 hot_pool 文件（若 SSD 已有镜像或转储至 SSD 后移除 RAMDisk 旧文件）
        hot_pool_local_dir = self._active_hot_pool_persist_dir()
        for candidate_dir in (
            self._ramdisk_root,
            os.path.join(self._ramdisk_root, "hot_pool"),
        ):
            if not os.path.isdir(candidate_dir):
                continue
            try:
                items = list(os.scandir(candidate_dir))
            except OSError:
                continue
            for item in items:
                if not item.is_file():
                    continue
                m = _HOT_POOL_DAY_RE.match(item.name)
                if not m:
                    continue
                file_day = m.group(1)
                if file_day >= today:
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                if max(0.0, now_ts - st.st_mtime) < settle_seconds:
                    continue
                try:
                    os.makedirs(hot_pool_local_dir, exist_ok=True)
                    dst = os.path.join(hot_pool_local_dir, item.name)
                    if not os.path.exists(dst):
                        tmp_dst = f"{dst}.tmp.{os.getpid()}"
                        shutil.copy2(item.path, tmp_dst)
                        os.replace(tmp_dst, dst)
                    sz = st.st_size
                    os.unlink(item.path)
                    stats["removed_hot_pool_files"] += 1
                    stats["freed_bytes"] += sz
                except OSError:
                    stats["errors"] += 1

        return stats

    def cleanup_stale_v3_npz(
        self,
        today: str,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """清理 RAMDisk 根目录中过期的前日 V3 底座（daily_pos_matrix / exhaustion_matrix / main_uptrend_matrix）及残留 .npz.tmp 文件。"""
        now_ts = float(time.time() if now is None else now)
        stats: Dict[str, Any] = {"removed_files": 0, "freed_bytes": 0}
        if not self._ramdisk_root or not os.path.isdir(self._ramdisk_root):
            return stats
        try:
            with os.scandir(self._ramdisk_root) as it:
                for entry in it:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        m = _DPM_NPZ_DAY_RE.match(entry.name)
                        if not m:
                            continue
                        file_day = m.group(1)
                        is_tmp = entry.name.endswith(".tmp")
                        st = entry.stat(follow_symlinks=False)
                        age = max(0.0, now_ts - float(st.st_mtime))
                        should_rm = (file_day < today) or (is_tmp and age >= 600.0)
                        if not should_rm:
                            continue
                        os.remove(entry.path)
                        stats["removed_files"] += 1
                        stats["freed_bytes"] += int(st.st_size)
                    except OSError:
                        continue
        except OSError:
            pass
        return stats

    def cleanup_stale_temp(
        self,
        temp_dir: Optional[str] = None,
        *,
        now: Optional[float] = None,
        min_age_sec: float = 600.0,
    ) -> Dict[str, Any]:
        """清理 RAMDisk Temp 目录中的僵尸 _MEI*、过期 .tmp 与废弃解包目录，跳过当前进程及锁占用项。"""
        now_ts = float(time.time() if now is None else now)
        stats: Dict[str, Any] = {"removed_entries": 0, "freed_bytes": 0, "skipped": 0}
        target_dir = _safe_path(temp_dir) if temp_dir else (
            os.path.join(self._ramdisk_root, "Temp") if self._ramdisk_root else ""
        )
        if not target_dir or not os.path.isdir(target_dir):
            return stats

        protected: List[str] = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            protected.append(os.path.normcase(os.path.abspath(str(meipass))))
        if getattr(sys, "frozen", False):
            protected.append(os.path.normcase(os.path.abspath(os.path.dirname(sys.executable))))
        if sys.prefix:
            protected.append(os.path.normcase(os.path.abspath(sys.prefix)))

        try:
            entries = list(os.scandir(target_dir))
        except OSError:
            return stats

        for entry in entries:
            entry_norm = os.path.normcase(os.path.abspath(entry.path))
            if any(entry_norm == p or entry_norm.startswith(p + os.sep) for p in protected if p):
                stats["skipped"] += 1
                continue

            name_lower = entry.name.lower()
            is_target = (
                (entry.is_dir() and (
                    name_lower.startswith("_mei")
                    or name_lower in ("instock_nuitka", "ats_nuitka", "stockalerts_nuitka")
                    or name_lower.endswith("_nuitka")
                ))
                or (entry.is_file() and name_lower.endswith(".tmp"))
            )
            if not is_target:
                continue

            if entry.is_dir() and _dir_in_use(entry.path):
                stats["skipped"] += 1
                continue
            newest = _dir_newest_mtime(entry.path) if entry.is_dir() else 0.0
            if newest <= 0.0:
                try:
                    newest = entry.stat().st_mtime
                except OSError:
                    continue
            if max(0.0, now_ts - newest) < float(min_age_sec):
                stats["skipped"] += 1
                continue

            if entry.is_file():
                try:
                    sz = entry.stat().st_size
                    os.unlink(entry.path)
                    stats["removed_entries"] += 1
                    stats["freed_bytes"] += sz
                except OSError:
                    stats["skipped"] += 1
            else:
                del_cnt, freed = _remove_tree_best_effort(entry.path)
                if del_cnt > 0 or not os.path.exists(entry.path):
                    stats["removed_entries"] += 1
                    stats["freed_bytes"] += freed
                else:
                    stats["skipped"] += 1
        return stats

    def step(
        self,
        *,
        now: Optional[float] = None,
        today: Optional[str] = None,
    ) -> Dict[str, Any]:
        """执行一次水位检测、状态跃迁及分级清理/转储闭环。"""
        now_ts = float(time.time() if now is None else now)
        today_str = today or datetime.date.fromtimestamp(now_ts).strftime("%Y-%m-%d")

        with self._lock:
            usage = self._probe_usage()
            prev_level = self._level
            new_level = _next_level_with_hysteresis(
                prev_level,
                usage["used_pct"],
                usage["free_mb"],
            )
            self._level = new_level
            self._degraded = (new_level >= LEVEL_CRITICAL)
            self._last_usage = usage
            self._last_step_ts = now_ts
            self._totals["steps"] += 1
            degraded_now = self._degraded

        if self._sync_global_bypass:
            try:
                from ats.fusion.shadow_writer import set_ramdisk_bypass

                set_ramdisk_bypass(degraded_now)
            except Exception:
                pass

        actions: Dict[str, Any] = {
            "rotated": 0,
            "shadow": {},
            "temp": {},
            "v3_npz": {},
        }

        if self._last_npz_cleanup_day != today_str or new_level >= LEVEL_WARN:
            npz_res = self.cleanup_stale_v3_npz(today_str, now=now_ts)
            self._last_npz_cleanup_day = today_str
            actions["v3_npz"] = npz_res
            npz_freed = int(npz_res.get("freed_bytes", 0))
            with self._lock:
                self._totals["freed_bytes"] += npz_freed
                self._totals["cleaned_v3_npz_files"] += int(npz_res.get("removed_files", 0))

        if new_level >= LEVEL_HIGH and self._sync_global_bypass:
            try:
                from ats.fusion.shadow_writer import rotate_all_writers

                rot = rotate_all_writers(force=(new_level >= LEVEL_CRITICAL))
                rotated_n = int(rot.get("rotated", 0)) if isinstance(rot, dict) else 0
                actions["rotated"] = rotated_n
                with self._lock:
                    self._totals["rotated_segments"] += rotated_n
            except Exception:
                pass

        if new_level >= LEVEL_WARN:
            shadow_res = self.cleanup_fusion_shadow_ramdisk(
                today_str,
                now=now_ts,
                aggressive=(new_level >= LEVEL_HIGH),
                settle_seconds=30.0 if new_level >= LEVEL_HIGH else 60.0,
            )
            temp_min_age = 300.0 if new_level >= LEVEL_CRITICAL else (600.0 if new_level >= LEVEL_HIGH else 1800.0)
            temp_res = self.cleanup_stale_temp(now=now_ts, min_age_sec=temp_min_age)
            actions["shadow"] = shadow_res
            actions["temp"] = temp_res

            freed_here = int(shadow_res.get("freed_bytes", 0)) + int(temp_res.get("freed_bytes", 0))
            with self._lock:
                self._totals["freed_bytes"] += freed_here
                self._totals["cleaned_shadow_files"] += int(shadow_res.get("removed_files", 0))
                self._totals["cleaned_orphan_dirs"] += int(shadow_res.get("removed_orphan_dirs", 0))
                self._totals["cleaned_hot_pool_files"] += int(shadow_res.get("removed_hot_pool_files", 0))
                self._totals["cleaned_temp_entries"] += int(temp_res.get("removed_entries", 0))
                # 清理之后重新采样一次真实水位，避免遥测陈旧
                if freed_here > 0 and self._disk_usage_fn is shutil.disk_usage:
                    usage = self._probe_usage()
                    self._last_usage = usage

        # 告警通知（升级至 HIGH/CRITICAL 或在 CRITICAL 持续超冷却间隔）
        should_notify = False
        if new_level >= LEVEL_HIGH and (
            new_level > prev_level
            or (new_level >= LEVEL_CRITICAL and (now_ts - self._last_alert_ts) >= self._alert_cooldown_sec)
        ):
            should_notify = True

        if should_notify:
            with self._lock:
                self._last_alert_ts = now_ts
                self._totals["alerts_emitted"] += 1
            msg = (
                f"[RAMDisk水位-{LEVEL_NAMES[new_level]}] "
                f"路径={self._ramdisk_root} 已用={usage['used_pct']:.1f}% "
                f"剩余={usage['free_mb']:.0f}MB degraded={degraded_now}"
            )
            if new_level >= LEVEL_CRITICAL:
                logger.error(msg)
            else:
                logger.warning(msg)
            if self._notifier is not None:
                try:
                    self._notifier(new_level, msg, dict(usage))
                except Exception:
                    pass

        with self._lock:
            self._last_actions = actions
            return {
                "level": self._level,
                "level_name": LEVEL_NAMES[self._level],
                "degraded": self._degraded,
                "usage": dict(self._last_usage),
                "actions": dict(actions),
            }

    def start_background(self, interval_sec: float = 60.0) -> bool:
        """启动后台守卫线程（pytest 环境中自动跳过）。"""
        if _in_pytest():
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            interval = max(5.0, float(interval_sec))

            def _loop() -> None:
                while not self._stop_event.is_set():
                    try:
                        self.step()
                    except Exception:
                        logger.debug("[RamDiskGovernor] 后台巡检异常", exc_info=True)
                    wait_sec = interval
                    if self._level == LEVEL_NORMAL:
                        try:
                            from power_mode_bridge import is_deep_low_power as _pmb_is_low
                            if _pmb_is_low():
                                wait_sec = max(interval, 600.0)
                            else:
                                from JohnsonUtil import commonTips as cct
                                if not cct.get_work_time():
                                    wait_sec = max(interval, 300.0)
                        except Exception:
                            pass
                    if self._stop_event.wait(wait_sec):
                        break

            t = threading.Thread(
                target=_loop,
                name="RamDiskStorageGovernor",
                daemon=True,
            )
            self._thread = t
            t.start()
            return True

    def stop(self, timeout: float = 1.0) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._thread = None

    def get_telemetry(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ramdisk_root": self._ramdisk_root,
                "app_root": self._app_root,
                "level": self._level,
                "level_name": LEVEL_NAMES.get(self._level, "UNKNOWN"),
                "degraded": self._degraded,
                "hdf5_prune_ratio_work": self.get_hdf5_prune_ratio(True),
                "hdf5_prune_ratio_idle": self.get_hdf5_prune_ratio(False),
                "last_step_ts": self._last_step_ts,
                "usage": dict(self._last_usage),
                "totals": dict(self._totals),
                "last_actions": dict(self._last_actions),
            }


_GOVERNOR_LOCK = threading.Lock()
_GOVERNOR_INSTANCE: Optional[RamDiskStorageGovernor] = None


def get_ramdisk_governor() -> RamDiskStorageGovernor:
    global _GOVERNOR_INSTANCE
    with _GOVERNOR_LOCK:
        if _GOVERNOR_INSTANCE is None:
            _GOVERNOR_INSTANCE = RamDiskStorageGovernor()
        return _GOVERNOR_INSTANCE


def start_ramdisk_governor(interval_sec: float = 60.0) -> Optional[RamDiskStorageGovernor]:
    if _in_pytest():
        return None
    gov = get_ramdisk_governor()
    gov.start_background(interval_sec=interval_sec)
    return gov


def is_ramdisk_degraded() -> bool:
    if _GOVERNOR_INSTANCE is None:
        return False
    return _GOVERNOR_INSTANCE.is_degraded()


def get_hdf5_prune_ratio(is_work_time: bool) -> float:
    if _GOVERNOR_INSTANCE is None:
        return 1.8 if is_work_time else 1.1
    return _GOVERNOR_INSTANCE.get_hdf5_prune_ratio(is_work_time)


def get_ramdisk_telemetry() -> Dict[str, Any]:
    return get_ramdisk_governor().get_telemetry()

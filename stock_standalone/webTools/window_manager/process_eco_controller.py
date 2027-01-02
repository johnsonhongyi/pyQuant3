# -*- coding: utf-8 -*-
"""
全局进程 EcoQoS 效率模式控制器

功能架构：
- 进入节能待机时，自动将打开的非系统用户程序（含 TdxW.exe、同花顺 hexin.exe、东方财富、浏览器、
  聊天工具及各类常驻应用）降为 IDLE_PRIORITY_CLASS 并启用 Win11 原生 EcoQoS：
  PROCESS_POWER_THROTTLING_EXECUTION_SPEED | PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION
  （同步打破 1.000ms 系统时钟锁，让多核 CPU 真正进入深度 C-State 休眠）。
- 切回性能模式、关闭开关、管理器退出或崩溃重启后，按 PID + create_time 精确校验（防 PID 复用）
  并自动恢复原进程优先级与默认 QoS 策略。
- 全程免管理员权限（打开失败/无权限静默跳过），状态原子持久化于 <app_root>/data/process_eco_state.json。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import socket
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

# ==============================================================================
# Win32 常量与结构体
# ==============================================================================
PROCESS_SET_INFORMATION = 0x0200
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

IDLE_PRIORITY_CLASS = 0x00000040
NORMAL_PRIORITY_CLASS = 0x00000020

ProcessPowerThrottling = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION = 0x4
_ECO_MASK = PROCESS_POWER_THROTTLING_EXECUTION_SPEED | PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION

# 安全保护白名单：绝不节流系统、音频、输入法、远程桌面、安全与管理器自身
PROTECTED_PROCESS_NAMES: frozenset[str] = frozenset({
    "manage_window_layout.exe",
    "explorer.exe",
    "dwm.exe",
    "audiodg.exe",
    "rdpclip.exe",
    "mstsc.exe",
    "taskmgr.exe",
    "conhost.exe",
    "openconsole.exe",
    "processgovernor.exe",
    "nvdisplay.container.exe",
    "atieclxx.exe",
    "amdrsserv.exe",
    "ctfmon.exe",
    "textinputhost.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "shellhost.exe",
    "sihost.exe",
    "runtimebroker.exe",
    "applicationframehost.exe",
    "systemsettings.exe",
    "lockapp.exe",
    "widgetservice.exe",
    "widgets.exe",
    "windowsterminal.exe",
    "wt.exe",
    # WebView2（支撑 Windows 搜索、开始菜单、小组件及部分 WinUI 界面）
    "msedgewebview2.exe",
    # 输入法与热键工具（防 EcoQoS 导致打字/指针消息卡顿）
    "sgtool.exe",
    "sogouimebroker.exe",
    "sogoucloud.exe",
    "sgsmartassistant.exe",
    "chsime.exe",
    "tabtip.exe",
    "keymanager.exe",
    "claunch.exe",
    "autohotkeyu64.exe",
    "autohotkey.exe",
    "ditto.exe",
    "msmpeng.exe",
    "securityhealthservice.exe",
    "rustdesk.exe",
    "todesk.exe",
    "sunloginclient.exe",
    "anydesk.exe",
    "teamviewer.exe",
    # 编译器/打包工具：绝不降优先级或切入 EcoQoS
    "clang.exe",
    "clang-cl.exe",
    "cl.exe",
    "link.exe",
    "lld-link.exe",
    "llvm-lib.exe",
    "lib.exe",
    "nmake.exe",
    "ninja.exe",
    "sccache.exe",
    "clcache.exe",
    "upx.exe",
    "pyinstaller.exe",
})

BUILD_GUARD_EXE_NAMES: frozenset[str] = frozenset({
    "clang.exe",
    "clang-cl.exe",
    "cl.exe",
    "link.exe",
    "lld-link.exe",
    "lld.exe",
    "llvm-lib.exe",
    "nmake.exe",
    "ninja.exe",
    "scons.exe",
    "clcache.exe",
    "sccache.exe",
    "ccache.exe",
    "zstd.exe",
    "pyinstaller.exe",
    "upx.exe",
})

# 可选低功耗挂起默认白名单（仅闭源外部行情软件，用户可在 UI 自由增删；默认开关关闭）
DEFAULT_SUSPEND_WHITELIST: str = (
    "mainfree.exe, TdxW.exe, hexin.exe, hxperformance.exe, HxExternal.exe"
)

# 绝对禁挂起黑名单：即使误写入白名单也绝不挂起（系统、远程、编译器、交易下单与本地量化端）
_EXTRA_SYSTEM_NEVER_SUSPEND: frozenset[str] = frozenset({
    "system",
    "registry",
    "memory compression",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "lsm.exe",
    "svchost.exe",
    "winlogon.exe",
    "fontdrvhost.exe",
    "sihost.exe",
    "taskhostw.exe",
    "runtimebroker.exe",
    "dllhost.exe",
    "wudfhost.exe",
    "spoolsv.exe",
    "wlanext.exe",
    "dashost.exe",
    "unsecapp.exe",
    "wmiprvse.exe",
    "sgrmbroker.exe",
    "aggregatorhost.exe",
    "smartscreen.exe",
    "shellexperiencehost.exe",
    "applicationframehost.exe",
    "systemsettings.exe",
})

SUSPEND_NEVER_NAMES: frozenset[str] = _EXTRA_SYSTEM_NEVER_SUSPEND | frozenset({
    "manage_window_layout.exe",
    "explorer.exe",
    "dwm.exe",
    "xiadan.exe",
    "instock_monitortk_nuita.exe",
    "ats_terminal_nuitka.exe",
    "人气共振2.22.exe",
    "异动联动.exe",
    "python.exe",
    "pythonw.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "windowsterminal.exe",
    "antigravity.exe",
    "weixin.exe",
    "wechatappex.exe",
})


class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.DWORD),
        ("ControlMask", wintypes.DWORD),
        ("StateMask", wintypes.DWORD),
    ]


def _resolve_app_root() -> str:
    """遵循打包路径自适应规范：优先 sys_utils.get_app_root() / core.get_app_root()，禁用裸 __file__ 推导。"""
    try:
        from sys_utils import get_app_root as _sys_get_app_root
        root = _sys_get_app_root()
        if root:
            return root
    except Exception:
        pass
    try:
        from .core import get_app_root as _core_get_app_root
        root = _core_get_app_root()
        if root:
            return root
    except Exception:
        pass
    env_root = os.environ.get("INSTOCK_APP_ROOT")
    if env_root and os.path.exists(env_root):
        return env_root
    return os.path.dirname(os.path.abspath(sys.executable))


def parse_exclude_names(raw: Any) -> Set[str]:
    """将逗号/分号/换行分隔的排除进程名解析为小写集合。"""
    if raw is None:
        return set()
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(x).strip().lower() for x in raw if str(x).strip()}
    text = str(raw).replace(";", ",").replace("\n", ",")
    return {seg.strip().lower() for seg in text.split(",") if seg.strip()}


# ==============================================================================
# 状态持久化（按主机名隔离，原子写盘）
# ==============================================================================
class ProcessEcoStateStore:
    """记录被切入 EcoQoS 的进程快照（PID + create_time + 原优先级），用于退出或崩溃后恢复。"""

    @classmethod
    def state_path(cls) -> Path:
        root = _resolve_app_root()
        d = Path(root) / "data"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            d = Path.home() / ".power_plan_manager"
            d.mkdir(parents=True, exist_ok=True)
        return d / "process_eco_state.json"

    @classmethod
    def load(cls, path: Optional[Path] = None, host: Optional[str] = None) -> Dict[str, Any]:
        p = Path(path) if path is not None else cls.state_path()
        h = host or socket.gethostname()
        try:
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                hosts = raw.get("machines", {}) if isinstance(raw, dict) else {}
                data = hosts.get(h, {}) if isinstance(hosts, dict) else {}
                if isinstance(data, dict):
                    tracked = data.get("tracked")
                    return {
                        "active": bool(data.get("active", False)),
                        "updated_at": float(data.get("updated_at", 0.0) or 0.0),
                        "tracked": list(tracked) if isinstance(tracked, list) else [],
                    }
        except Exception as exc:
            logger.debug(f"[ProcessEco] 读取状态失败: {exc}")
        return {"active": False, "updated_at": 0.0, "tracked": []}

    @classmethod
    def save(cls, state: Dict[str, Any], path: Optional[Path] = None, host: Optional[str] = None) -> bool:
        p = Path(path) if path is not None else cls.state_path()
        h = host or socket.gethostname()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            full: Dict[str, Any] = {"machines": {}}
            if p.exists():
                try:
                    loaded = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("machines"), dict):
                        full = loaded
                except Exception:
                    pass
            full["machines"][h] = {
                "active": bool(state.get("active", False)),
                "updated_at": float(state.get("updated_at", time.time())),
                "tracked": list(state.get("tracked") or []),
            }
            tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
            return True
        except Exception as exc:
            logger.warning(f"[ProcessEco] 保存状态失败: {exc}")
            return False

    @classmethod
    def clear(cls, path: Optional[Path] = None, host: Optional[str] = None) -> bool:
        return cls.save({"active": False, "updated_at": time.time(), "tracked": []}, path=path, host=host)


# ==============================================================================
# 默认 Win32 执行与进程枚举函数
# ==============================================================================
def _get_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    k32.GetPriorityClass.restype = wintypes.DWORD
    k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.SetPriorityClass.restype = wintypes.BOOL
    k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.SetProcessInformation.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _default_apply_eco(pid: int) -> Optional[int]:
    """应用 EcoQoS + 忽略时钟分辨率请求 + IDLE 优先级；返回原优先级（失败返回 None）。"""
    if os.name != "nt":
        return None
    h = None
    try:
        k32 = _get_kernel32()
        h = k32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return None
        orig_prio = int(k32.GetPriorityClass(h) or 0)
        if orig_prio == 0:
            return None

        st_eco = _PROCESS_POWER_THROTTLING_STATE(
            PROCESS_POWER_THROTTLING_CURRENT_VERSION, _ECO_MASK, _ECO_MASK
        )
        ok_qos = bool(k32.SetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(st_eco), ctypes.sizeof(st_eco)))
        ok_prio = bool(k32.SetPriorityClass(h, IDLE_PRIORITY_CLASS))
        if ok_qos or ok_prio:
            return orig_prio
        return None
    except Exception:
        return None
    finally:
        if h:
            try:
                _get_kernel32().CloseHandle(h)
            except Exception:
                pass


def _default_restore_eco(pid: int, orig_priority: int) -> bool:
    """恢复系统默认 QoS/时钟策略与原进程优先级。"""
    if os.name != "nt":
        return False
    h = None
    try:
        k32 = _get_kernel32()
        h = k32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        # 必须先以 ControlMask=_ECO_MASK, StateMask=0 显式关闭 EcoQoS 与忽略时钟锁，
        # 再以 (0, 0) 交回操作系统默认自动 QoS 策略，否则 Win11 上 EcoQoS 可能残留不解除。
        st_disable = _PROCESS_POWER_THROTTLING_STATE(
            PROCESS_POWER_THROTTLING_CURRENT_VERSION, _ECO_MASK, 0
        )
        ok_disable = bool(
            k32.SetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(st_disable), ctypes.sizeof(st_disable))
        )
        st_reset = _PROCESS_POWER_THROTTLING_STATE(PROCESS_POWER_THROTTLING_CURRENT_VERSION, 0, 0)
        ok_reset = bool(
            k32.SetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(st_reset), ctypes.sizeof(st_reset))
        )
        target_prio = int(orig_priority or NORMAL_PRIORITY_CLASS)
        ok_prio = bool(k32.SetPriorityClass(h, target_prio))
        return bool(ok_disable or ok_reset or ok_prio)
    except Exception:
        return False
    finally:
        if h:
            try:
                _get_kernel32().CloseHandle(h)
            except Exception:
                pass


def _is_build_python_cmdline(cmdline: Any) -> Optional[str]:
    """若 python 进程命令行正在执行 Nuitka / PyInstaller / SCons 打包（且非 pytest），返回标签。"""
    if not cmdline:
        return None
    if isinstance(cmdline, (list, tuple)):
        text = " ".join(str(x) for x in cmdline).lower()
    else:
        text = str(cmdline).lower()
    if not text or "pytest" in text:
        return None
    if "nuitka" in text or "onefile-build" in text or "onefile_bootstrap" in text:
        return "nuitka(python.exe)"
    if "scons" in text:
        return "scons(python.exe)"
    if "clcache" in text:
        return "clcache(python.exe)"
    if "pyinstaller" in text:
        return "pyinstaller(python.exe)"
    return None


def detect_active_build_process(
    iter_procs_fn: Optional[Callable[[], Iterable[Dict[str, Any]]]] = None,
) -> Optional[str]:
    """检测系统当前是否存在活跃的编译/打包进程，供电源计划防降频守卫使用。"""
    rows = iter_procs_fn() if iter_procs_fn is not None else _default_iter_procs()
    for info in rows:
        try:
            name = str(info.get("name") or "").strip().lower()
            if not name:
                continue
            if name in BUILD_GUARD_EXE_NAMES:
                return str(info.get("name") or name)
            if name in ("python.exe", "pythonw.exe"):
                tag = _is_build_python_cmdline(info.get("cmdline"))
                if tag:
                    return tag
        except Exception:
            continue
    return None


def _default_iter_procs() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "name", "exe", "create_time"]):
            try:
                info = proc.info
                nm = str(info.get("name") or "")
                cmdline: Any = None
                if nm.lower() in ("python.exe", "pythonw.exe"):
                    try:
                        cmdline = proc.cmdline()
                    except Exception:
                        cmdline = None
                rows.append({
                    "pid": int(info.get("pid") or 0),
                    "name": nm,
                    "exe": str(info.get("exe") or ""),
                    "create_time": float(info.get("create_time") or 0.0),
                    "cmdline": cmdline,
                })
            except Exception:
                continue
    except Exception:
        pass
    return rows


def _default_get_proc_create_time(pid: int) -> Optional[float]:
    try:
        import psutil
        return float(psutil.Process(int(pid)).create_time())
    except Exception:
        return None


# ==============================================================================
# 总控控制器
# ==============================================================================
class ProcessEcoController:
    """全局进程 EcoQoS 效率模式编排器（支持全量依赖注入以便离线单测）。"""

    _PRIORITY_PREVIEW_ORDER = (
        "tdxw.exe",
        "hexin.exe",
        "mainfree.exe",
        "eastmoney.exe",
        "instock_monitortk_nuita.exe",
        "ats_terminal_nuitka.exe",
        "antigravity.exe",
        "weixin.exe",
    )

    def __init__(
        self,
        *,
        state_path: Optional[Path] = None,
        iter_procs_fn: Optional[Callable[[], Iterable[Dict[str, Any]]]] = None,
        apply_eco_fn: Optional[Callable[[int], Optional[int]]] = None,
        restore_eco_fn: Optional[Callable[[int, int], bool]] = None,
        get_proc_create_time_fn: Optional[Callable[[int], Optional[float]]] = None,
        self_pids: Optional[Set[int]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self._state_path = state_path
        self._iter_procs = iter_procs_fn or _default_iter_procs
        self._apply_eco = apply_eco_fn or _default_apply_eco
        self._restore_eco = restore_eco_fn or _default_restore_eco
        self._get_create_time = get_proc_create_time_fn or _default_get_proc_create_time
        if self_pids is not None:
            self._self_pids = {int(p) for p in self_pids}
        else:
            self._self_pids = {os.getpid(), os.getppid()}
        self._on_log = on_log
        self._lock = threading.Lock()
        self._active = False
        self._tracked: Dict[int, Dict[str, Any]] = {}

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._active)

    def tracked_count(self) -> int:
        with self._lock:
            return len(self._tracked)

    def _is_eligible(
        self,
        info: Dict[str, Any],
        extra_excludes: Set[str],
        use_builtin_excludes: bool = True,
    ) -> bool:
        pid = int(info.get("pid") or 0)
        if pid <= 4 or pid in self._self_pids:
            return False
        name = str(info.get("name") or "").strip().lower()
        if not name:
            return False
        if use_builtin_excludes and name in PROTECTED_PROCESS_NAMES:
            return False
        if name in extra_excludes:
            return False
        if name in ("python.exe", "pythonw.exe") and _is_build_python_cmdline(info.get("cmdline")):
            return False
        exe = str(info.get("exe") or "").strip().lower().replace("/", "\\")
        if exe.startswith("c:\\windows\\"):
            return False
        return True

    def _format_sample_names(self, entries: List[Dict[str, Any]]) -> str:
        seen = set()
        ordered: List[str] = []
        by_lower: Dict[str, str] = {}
        for e in entries:
            nm = str(e.get("name") or "").strip()
            if nm:
                by_lower.setdefault(nm.lower(), nm)
        for target in self._PRIORITY_PREVIEW_ORDER:
            if target in by_lower and target not in seen:
                seen.add(target)
                ordered.append(by_lower[target])
        for nl, orig in sorted(by_lower.items()):
            if nl not in seen:
                seen.add(nl)
                ordered.append(orig)
        if not ordered:
            return ""
        shown = ", ".join(ordered[:5])
        if len(ordered) > 5:
            shown += f" 等"
        return f"（含 {shown}）"

    def _persist_locked(self) -> None:
        ProcessEcoStateStore.save(
            {
                "active": self._active,
                "updated_at": time.time(),
                "tracked": list(self._tracked.values()),
            },
            path=self._state_path,
        )

    def _apply_to_untracked(
        self,
        extra_excludes: Set[str],
        use_builtin_excludes: bool = True,
    ) -> List[Dict[str, Any]]:
        newly_added: List[Dict[str, Any]] = []
        for info in self._iter_procs():
            try:
                pid = int(info.get("pid") or 0)
                if pid in self._tracked:
                    continue
                if not self._is_eligible(info, extra_excludes, use_builtin_excludes=use_builtin_excludes):
                    continue
                orig_prio = self._apply_eco(pid)
                if orig_prio is None:
                    continue
                entry = {
                    "pid": pid,
                    "create_time": float(info.get("create_time") or 0.0),
                    "name": str(info.get("name") or ""),
                    "orig_priority": int(orig_prio),
                }
                self._tracked[pid] = entry
                newly_added.append(entry)
            except Exception:
                continue
        return newly_added

    def enter_eco_mode(
        self,
        exclude_names: Any = None,
        use_builtin_excludes: bool = True,
    ) -> Dict[str, Any]:
        excludes = parse_exclude_names(exclude_names)
        with self._lock:
            newly_added = self._apply_to_untracked(excludes, use_builtin_excludes=use_builtin_excludes)
            self._active = True
            self._persist_locked()
            total = len(self._tracked)
            sample = self._format_sample_names(list(self._tracked.values()))
        self._log(f"🌿 [进程Eco] 已将 {total} 个打开的程序切入 EcoQoS 效率模式{sample}，唤醒将自动还原")
        return {"active": True, "added": len(newly_added), "total": total}

    def sweep_new_processes(
        self,
        exclude_names: Any = None,
        use_builtin_excludes: bool = True,
    ) -> Dict[str, Any]:
        excludes = parse_exclude_names(exclude_names)
        with self._lock:
            if not self._active:
                return {"active": False, "added": 0, "total": len(self._tracked)}
            newly_added = self._apply_to_untracked(excludes, use_builtin_excludes=use_builtin_excludes)
            if newly_added:
                self._persist_locked()
                sample = self._format_sample_names(newly_added)
                total = len(self._tracked)
            else:
                sample = ""
                total = len(self._tracked)
        if newly_added:
            self._log(f"🌿 [进程Eco] 已增量将 {len(newly_added)} 个新启动程序切入 EcoQoS 效率模式{sample}")
        return {"active": True, "added": len(newly_added), "total": total}

    _MAX_RESTORE_ATTEMPTS = 3

    def _restore_entries(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        restored = 0
        skipped_recycled = 0
        gone = 0
        failed = 0
        dropped = 0
        failed_entries: List[Dict[str, Any]] = []
        for entry in entries:
            try:
                pid = int(entry.get("pid") or 0)
                if pid <= 4:
                    continue
                saved_ct = float(entry.get("create_time") or 0.0)
                cur_ct = self._get_create_time(pid)
                if cur_ct is None:
                    gone += 1
                    continue
                if saved_ct > 0.0 and abs(float(cur_ct) - saved_ct) >= 2.0:
                    skipped_recycled += 1
                    continue
                orig_prio = int(entry.get("orig_priority") or NORMAL_PRIORITY_CLASS)
                if self._restore_eco(pid, orig_prio):
                    restored += 1
                else:
                    attempts = int(entry.get("restore_attempts") or 0) + 1
                    if attempts >= self._MAX_RESTORE_ATTEMPTS:
                        dropped += 1
                        logger.warning(
                            "[ProcessEco] 恢复进程失败已达上限(%d次)，放弃重试: pid=%s name=%s",
                            attempts, pid, entry.get("name", ""),
                        )
                    else:
                        failed += 1
                        nxt = dict(entry)
                        nxt["restore_attempts"] = attempts
                        failed_entries.append(nxt)
            except Exception:
                attempts = int(entry.get("restore_attempts") or 0) + 1
                if attempts >= self._MAX_RESTORE_ATTEMPTS:
                    dropped += 1
                    logger.warning(
                        "[ProcessEco] 恢复进程异常已达上限(%d次)，放弃重试: pid=%s name=%s",
                        attempts, entry.get("pid"), entry.get("name", ""),
                    )
                else:
                    failed += 1
                    nxt = dict(entry)
                    nxt["restore_attempts"] = attempts
                    failed_entries.append(nxt)
                continue
        return {
            "restored": restored,
            "skipped_recycled": skipped_recycled,
            "gone": gone,
            "failed": failed,
            "dropped": dropped,
            "failed_entries": failed_entries,
        }

    def restore_all(self, *, reason: str = "wake") -> Dict[str, Any]:
        with self._lock:
            entries = list(self._tracked.values())
            was_active = self._active or bool(entries)
            self._active = False
            self._tracked.clear()
        stats = self._restore_entries(entries)
        failed_entries = stats.pop("failed_entries", [])
        with self._lock:
            if failed_entries:
                for fe in failed_entries:
                    fpid = int(fe.get("pid") or 0)
                    if fpid > 4 and fpid not in self._tracked:
                        self._tracked[fpid] = fe
                self._persist_locked()
            elif not self._tracked:
                ProcessEcoStateStore.clear(path=self._state_path)
        if was_active and entries:
            extra_parts = []
            if stats["gone"]:
                extra_parts.append(f"跳过已退出 {stats['gone']} 个")
            if stats["skipped_recycled"]:
                extra_parts.append(f"跳过复用PID {stats['skipped_recycled']} 个")
            if stats["failed"]:
                extra_parts.append(f"失败保留待重试 {stats['failed']} 个")
            if stats["dropped"]:
                extra_parts.append(f"超重试上限放弃 {stats['dropped']} 个")
            extra_txt = f"（{'，'.join(extra_parts)}）" if extra_parts else ""
            self._log(f"⚡ [进程Eco] 已恢复 {stats['restored']} 个程序的默认性能与优先级{extra_txt}")
        return stats

    def recover_stale_throttled(self) -> int:
        """启动时检查并恢复上次未正常退出残留的 EcoQoS 进程。"""
        saved = ProcessEcoStateStore.load(path=self._state_path)
        entries = saved.get("tracked") or []
        if not entries:
            return 0
        stats = self._restore_entries(entries)
        failed_entries = stats.pop("failed_entries", [])
        if failed_entries:
            ProcessEcoStateStore.save(
                {"active": False, "updated_at": time.time(), "tracked": failed_entries},
                path=self._state_path,
            )
        else:
            ProcessEcoStateStore.clear(path=self._state_path)
        if stats["restored"] > 0 or stats["failed"] > 0:
            self._log(
                f"♻️ [进程Eco] 启动自愈：已恢复上次残留的 {stats['restored']} 个进程默认性能"
                + (f"（失败保留 {stats['failed']} 个）" if stats["failed"] else "")
            )
        return stats["restored"]


# ==============================================================================
# 可选低功耗进程挂起 / 唤醒毫秒级恢复（Win32 NtSuspendProcess / NtResumeProcess）
# ==============================================================================
_NTDLL_CACHE: Any = None


def _get_ntdll() -> Any:
    global _NTDLL_CACHE
    if _NTDLL_CACHE is None:
        nt = ctypes.WinDLL("ntdll", use_last_error=True)
        nt.NtSuspendProcess.argtypes = [wintypes.HANDLE]
        nt.NtSuspendProcess.restype = ctypes.c_long
        nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
        nt.NtResumeProcess.restype = ctypes.c_long
        _NTDLL_CACHE = nt
    return _NTDLL_CACHE


def _default_suspend_process(pid: int) -> bool:
    if os.name != "nt":
        return False
    h = None
    try:
        k32 = _get_kernel32()
        h = k32.OpenProcess(PROCESS_SUSPEND_RESUME | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        return int(_get_ntdll().NtSuspendProcess(h)) == 0
    except Exception:
        return False
    finally:
        if h:
            try:
                _get_kernel32().CloseHandle(h)
            except Exception:
                pass


def _default_resume_process(pid: int) -> bool:
    if os.name != "nt":
        return False
    h = None
    try:
        k32 = _get_kernel32()
        h = k32.OpenProcess(PROCESS_SUSPEND_RESUME | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        return int(_get_ntdll().NtResumeProcess(h)) == 0
    except Exception:
        return False
    finally:
        if h:
            try:
                _get_kernel32().CloseHandle(h)
            except Exception:
                pass


class ProcessSuspendStateStore:
    """持久化被挂起的进程快照（PID + create_time + name），确保崩溃重启后可安全自愈解冻。"""

    @classmethod
    def state_path(cls) -> Path:
        root = _resolve_app_root()
        d = Path(root) / "data"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            d = Path.home() / ".power_plan_manager"
            d.mkdir(parents=True, exist_ok=True)
        return d / "process_suspend_state.json"

    @classmethod
    def load(cls, path: Optional[Path] = None, host: Optional[str] = None) -> Dict[str, Any]:
        p = Path(path) if path is not None else cls.state_path()
        h = host or socket.gethostname()
        try:
            if not p.exists():
                return {}
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return {}
            machines = raw.get("machines")
            if isinstance(machines, dict):
                node = machines.get(h)
                return dict(node) if isinstance(node, dict) else {}
            return {}
        except Exception:
            return {}

    @classmethod
    def save(cls, data: Dict[str, Any], path: Optional[Path] = None, host: Optional[str] = None) -> bool:
        p = Path(path) if path is not None else cls.state_path()
        h = host or socket.gethostname()
        try:
            raw: Dict[str, Any] = {"machines": {}}
            if p.exists():
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict) and isinstance(loaded.get("machines"), dict):
                        raw = loaded
                except Exception:
                    raw = {"machines": {}}
            raw.setdefault("machines", {})[h] = dict(data)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
            return True
        except Exception:
            return False

    @classmethod
    def clear(cls, path: Optional[Path] = None, host: Optional[str] = None) -> None:
        cls.save({"active": False, "updated_at": time.time(), "tracked": []}, path=path, host=host)


class ProcessSuspendController:
    """低功耗白名单闭源行情软件挂起/唤醒毫秒级恢复控制器（严禁挂起下单及系统关键进程）。"""

    def __init__(
        self,
        *,
        state_path: Optional[Path] = None,
        iter_procs_fn: Optional[Callable[[], Iterable[Dict[str, Any]]]] = None,
        suspend_fn: Optional[Callable[[int], bool]] = None,
        resume_fn: Optional[Callable[[int], bool]] = None,
        get_proc_create_time_fn: Optional[Callable[[int], Optional[float]]] = None,
        self_pids: Optional[Set[int]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self._state_path = state_path
        self._iter_procs = iter_procs_fn or _default_iter_procs
        self._suspend = suspend_fn or _default_suspend_process
        self._resume = resume_fn or _default_resume_process
        self._get_create_time = get_proc_create_time_fn or _default_get_proc_create_time
        self._self_pids = {int(p) for p in self_pids} if self_pids is not None else {os.getpid(), os.getppid()}
        self._on_log = on_log
        self._lock = threading.Lock()
        self._active = False
        self._tracked: Dict[int, Dict[str, Any]] = {}

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._active)

    def tracked_count(self) -> int:
        with self._lock:
            return len(self._tracked)

    def _is_eligible(self, info: Dict[str, Any], whitelist: Set[str]) -> bool:
        if not whitelist:
            return False
        pid = int(info.get("pid") or 0)
        if pid <= 4 or pid in self._self_pids:
            return False
        name = str(info.get("name") or "").strip().lower()
        if not name or name not in whitelist or name in SUSPEND_NEVER_NAMES:
            return False
        exe = str(info.get("exe") or "").strip().lower().replace("/", "\\")
        if exe.startswith("c:\\windows\\"):
            return False
        return True

    def _persist_locked(self) -> None:
        ProcessSuspendStateStore.save(
            {
                "active": self._active,
                "updated_at": time.time(),
                "tracked": list(self._tracked.values()),
            },
            path=self._state_path,
        )

    def _format_names(self, entries: List[Dict[str, Any]]) -> str:
        names = sorted({str(e.get("name") or "").strip() for e in entries if e.get("name")})
        if not names:
            return ""
        shown = ", ".join(names[:6])
        if len(names) > 6:
            shown += " 等"
        return f"（{shown}）"

    def _suspend_untracked(self, whitelist: Set[str]) -> List[Dict[str, Any]]:
        added: List[Dict[str, Any]] = []
        for info in self._iter_procs():
            try:
                pid = int(info.get("pid") or 0)
                if pid in self._tracked:
                    continue
                if not self._is_eligible(info, whitelist):
                    continue
                if not self._suspend(pid):
                    continue
                entry = {
                    "pid": pid,
                    "create_time": float(info.get("create_time") or 0.0),
                    "name": str(info.get("name") or ""),
                }
                self._tracked[pid] = entry
                added.append(entry)
            except Exception:
                continue
        return added

    def _resume_entries(self, entries: List[Dict[str, Any]]) -> Dict[str, int]:
        resumed = 0
        skipped_recycled = 0
        gone = 0
        for entry in entries:
            try:
                pid = int(entry.get("pid") or 0)
                if pid <= 4:
                    continue
                saved_ct = float(entry.get("create_time") or 0.0)
                cur_ct = self._get_create_time(pid)
                if cur_ct is None:
                    gone += 1
                    continue
                if saved_ct > 0.0 and abs(float(cur_ct) - saved_ct) >= 2.0:
                    skipped_recycled += 1
                    continue
                if self._resume(pid):
                    resumed += 1
            except Exception:
                continue
        return {"resumed": resumed, "skipped_recycled": skipped_recycled, "gone": gone}

    def enter_suspend_mode(self, whitelist_names: Any) -> Dict[str, Any]:
        whitelist = parse_exclude_names(whitelist_names)
        with self._lock:
            added = self._suspend_untracked(whitelist)
            self._active = True
            self._persist_locked()
            total = len(self._tracked)
            sample = self._format_names(list(self._tracked.values()))
        if added:
            self._log(f"⏸️ [进程挂起] 已挂起 {total} 个白名单闭源行情进程{sample}，唤醒/退出将毫秒级恢复")
        return {"active": True, "added": len(added), "total": total}

    def sweep_and_sync(self, whitelist_names: Any) -> Dict[str, Any]:
        whitelist = parse_exclude_names(whitelist_names)
        removed_entries: List[Dict[str, Any]] = []
        with self._lock:
            if not self._active:
                return {"active": False, "added": 0, "removed": 0, "total": len(self._tracked)}
            # 1. 若用户从白名单移除了某个仍在挂起的进程，立即解冻
            for pid in list(self._tracked.keys()):
                nm = str(self._tracked[pid].get("name") or "").strip().lower()
                if nm not in whitelist or nm in SUSPEND_NEVER_NAMES:
                    removed_entries.append(self._tracked.pop(pid))
            # 2. 增量挂起新启动的白名单进程
            added = self._suspend_untracked(whitelist)
            if added or removed_entries:
                self._persist_locked()
            total = len(self._tracked)
            sample_added = self._format_names(added)
            sample_removed = self._format_names(removed_entries)
        if removed_entries:
            self._resume_entries(removed_entries)
            self._log(f"▶️ [进程挂起] 白名单已移除，已恢复 {len(removed_entries)} 个进程{sample_removed}")
        if added:
            self._log(f"⏸️ [进程挂起] 已增量挂起 {len(added)} 个新启动白名单进程{sample_added}")
        return {"active": True, "added": len(added), "removed": len(removed_entries), "total": total}

    def resume_all(self, *, reason: str = "wake") -> Dict[str, Any]:
        with self._lock:
            entries = list(self._tracked.values())
            was_active = self._active or bool(entries)
            self._active = False
            self._tracked.clear()
            ProcessSuspendStateStore.clear(path=self._state_path)
        stats = self._resume_entries(entries)
        if was_active and entries:
            self._log(
                f"▶️ [进程挂起] 已毫秒级恢复 {stats['resumed']} 个挂起进程"
                + (f"（跳过已退出 {stats['gone']} 个）" if stats["gone"] else "")
            )
        return stats

    def recover_stale_suspended(self) -> int:
        saved = ProcessSuspendStateStore.load(path=self._state_path)
        entries = saved.get("tracked") or []
        if not entries:
            return 0
        stats = self._resume_entries(entries)
        ProcessSuspendStateStore.clear(path=self._state_path)
        if stats["resumed"] > 0:
            self._log(f"♻️ [进程挂起] 启动自愈：已恢复上次残留挂起的 {stats['resumed']} 个进程")
        return stats["resumed"]


# ==============================================================================
# 运行中进程 CPU / 内存聚合检测（供可视化白名单选择弹窗使用）
# ==============================================================================
_TRADE_PROTECTED_NAMES: frozenset[str] = frozenset({
    "xiadan.exe",
    "instock_monitortk_nuita.exe",
    "ats_terminal_nuitka.exe",
    "人气共振2.22.exe",
    "异动联动.exe",
    "python.exe",
    "pythonw.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "windowsterminal.exe",
    "antigravity.exe",
    "weixin.exe",
    "wechatappex.exe",
})


def format_suspend_names_list(names: Iterable[str]) -> str:
    """去重（不区分大小写，保留首次出现的大小写与顺序）并拼接为逗号分隔字符串。"""
    seen: Set[str] = set()
    ordered: List[str] = []
    for raw in names:
        text = str(raw or "").strip()
        if not text:
            continue
        nl = text.lower()
        if nl in seen:
            continue
        seen.add(nl)
        ordered.append(text)
    return ", ".join(ordered)


def get_suspend_protect_reason(name: str, exe: str = "") -> str:
    """返回不可挂起的保护原因；若允许挂起则返回空字符串。"""
    nl = str(name or "").strip().lower()
    if not nl:
        return "无效进程名"
    if nl in _TRADE_PROTECTED_NAMES:
        return "交易/量化/工具核心保护"
    if nl in SUSPEND_NEVER_NAMES:
        return "系统/远程/编译安全保护"
    exe_norm = str(exe or "").strip().lower().replace("/", "\\")
    if exe_norm.startswith("c:\\windows\\"):
        return "Windows 系统目录保护"
    return ""


def _default_collect_proc_stats_psutil() -> List[Dict[str, Any]]:
    """通过 psutil 采集单帧进程快照（PID、名称、路径、create_time、累计CPU秒、RSS MB）。"""
    rows: List[Dict[str, Any]] = []
    try:
        import psutil
    except Exception:
        return rows
    try:
        for proc in psutil.process_iter(["pid", "name", "exe", "create_time", "cpu_times", "memory_info"]):
            try:
                info = proc.info
                pid = int(info.get("pid") or 0)
                if pid <= 4:
                    continue
                nm = str(info.get("name") or "").strip()
                if not nm:
                    continue
                ct = float(info.get("create_time") or 0.0)
                cpu_t = info.get("cpu_times")
                total_s = (
                    float(getattr(cpu_t, "user", 0.0) or 0.0)
                    + float(getattr(cpu_t, "system", 0.0) or 0.0)
                ) if cpu_t is not None else 0.0
                mem = info.get("memory_info")
                rss_mb = (
                    float(getattr(mem, "rss", 0.0) or 0.0) / (1024.0 * 1024.0)
                ) if mem is not None else 0.0
                rows.append({
                    "pid": pid,
                    "create_time": ct,
                    "name": nm,
                    "exe": str(info.get("exe") or ""),
                    "cpu_total_s": total_s,
                    "rss_mb": rss_mb,
                })
            except Exception:
                continue
    except Exception:
        pass
    return rows


def aggregate_processes_for_suspend(
    snap_t0: Iterable[Dict[str, Any]],
    snap_t1: Iterable[Dict[str, Any]],
    elapsed_sec: float,
    *,
    whitelist_names: Any = "",
    self_pids: Optional[Set[int]] = None,
) -> List[Dict[str, Any]]:
    """根据两帧进程快照按进程名聚合 CPU%(单核口径)、RSS 内存与实例数，并标记保护/白名单/推荐状态。"""
    wl_set = parse_exclude_names(whitelist_names)
    wl_display: Dict[str, str] = {}
    for seg in str(whitelist_names or "").replace(";", ",").replace("\n", ",").split(","):
        cleaned = seg.strip()
        if cleaned:
            wl_display.setdefault(cleaned.lower(), cleaned)

    default_set = parse_exclude_names(DEFAULT_SUSPEND_WHITELIST)
    own_pids = {int(p) for p in self_pids} if self_pids is not None else {os.getpid(), os.getppid()}

    t0_map: Dict[tuple[int, float], float] = {}
    for r in snap_t0:
        try:
            pid = int(r.get("pid") or 0)
            if pid <= 4:
                continue
            ct = float(r.get("create_time") or 0.0)
            t0_map[(pid, ct)] = float(r.get("cpu_total_s") or 0.0)
        except Exception:
            continue

    dt = max(float(elapsed_sec or 0.0), 1e-3)
    grouped: Dict[str, Dict[str, Any]] = {}

    for r in snap_t1:
        try:
            pid = int(r.get("pid") or 0)
            if pid <= 4:
                continue
            name = str(r.get("name") or "").strip()
            if not name:
                continue
            nl = name.lower()
            ct = float(r.get("create_time") or 0.0)
            exe = str(r.get("exe") or "")
            total_s = float(r.get("cpu_total_s") or 0.0)
            rss_mb = float(r.get("rss_mb") or 0.0)

            prev_s = t0_map.get((pid, ct))
            if prev_s is not None and total_s >= prev_s:
                cpu_pct = ((total_s - prev_s) / dt) * 100.0
            else:
                cpu_pct = 0.0

            reason = get_suspend_protect_reason(name, exe)
            if not reason and pid in own_pids:
                reason = "当前管理器进程保护"

            bucket = grouped.get(nl)
            if bucket is None:
                bucket = {
                    "name": name,
                    "name_lower": nl,
                    "cpu_pct": 0.0,
                    "rss_mb": 0.0,
                    "pid_count": 0,
                    "running": True,
                    "whitelisted": nl in wl_set,
                    "is_default": nl in default_set,
                    "protected": bool(reason),
                    "protect_reason": reason,
                    "exe": exe,
                }
                grouped[nl] = bucket
            bucket["cpu_pct"] += max(0.0, cpu_pct)
            bucket["rss_mb"] += max(0.0, rss_mb)
            bucket["pid_count"] += 1
            if reason and not bucket["protected"]:
                bucket["protected"] = True
                bucket["protect_reason"] = reason
            if exe and not bucket["exe"]:
                bucket["exe"] = exe
        except Exception:
            continue

    # 补充白名单中当前未运行的进程，避免打开弹窗应用时误丢已配置项
    for nl, disp in wl_display.items():
        if nl not in grouped:
            reason = get_suspend_protect_reason(disp, "")
            grouped[nl] = {
                "name": disp,
                "name_lower": nl,
                "cpu_pct": 0.0,
                "rss_mb": 0.0,
                "pid_count": 0,
                "running": False,
                "whitelisted": True,
                "is_default": nl in default_set,
                "protected": bool(reason),
                "protect_reason": reason,
                "exe": "",
            }

    out = list(grouped.values())
    for item in out:
        item["cpu_pct"] = round(float(item["cpu_pct"]), 2)
        item["rss_mb"] = round(float(item["rss_mb"]), 1)

    out.sort(
        key=lambda x: (
            0 if x["running"] else 1,
            0 if not x["protected"] else 1,
            -float(x["cpu_pct"]),
            -float(x["rss_mb"]),
            x["name_lower"],
        )
    )
    return out


def sample_running_processes_for_suspend(
    sample_sec: float = 0.8,
    *,
    whitelist_names: Any = "",
    collect_fn: Optional[Callable[[], Iterable[Dict[str, Any]]]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    clock_fn: Optional[Callable[[], float]] = None,
    self_pids: Optional[Set[int]] = None,
) -> List[Dict[str, Any]]:
    """采样两次计算进程 CPU%(单核口径) 与内存占用，返回可供挂起白名单 UI 勾选的聚合列表。"""
    collector = collect_fn or _default_collect_proc_stats_psutil
    sleeper = sleep_fn or time.sleep
    clocker = clock_fn or time.monotonic

    t0 = clocker()
    snap_t0 = list(collector())
    wait_s = max(0.05, float(sample_sec))
    sleeper(wait_s)
    t1 = clocker()
    snap_t1 = list(collector())
    elapsed = max(t1 - t0, 1e-3)
    return aggregate_processes_for_suspend(
        snap_t0,
        snap_t1,
        elapsed,
        whitelist_names=whitelist_names,
        self_pids=self_pids,
    )

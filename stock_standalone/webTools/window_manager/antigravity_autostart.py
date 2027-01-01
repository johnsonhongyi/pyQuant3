# -*- coding: utf-8 -*-
"""
Antigravity 桌面端自适应自启动与托盘隐藏托管控制器

设计要点：
1. 路径自适应：优先自定义路径 -> 运行中进程路径 -> %LOCALAPPDATA%\\Programs\\antigravity\\Antigravity.exe
   -> Program Files -> PATH 查找；未安装时优雅跳过不报错。
2. 按主机名隔离配置（<app_root>/data/antigravity_autostart_config.json），原子写盘（.tmp + os.replace），
   遵循打包路径自适应规范（零裸 __file__ 推导）。
3. 默认关闭（strict opt-in）；开启后随管理器启动在后台线程拉起（SW_SHOWMINNOACTIVE 避免闪大窗），
   并轮询其主窗口后调用 Win32 ShowWindow(SW_HIDE) 隐入右下角管理器托盘（无任务栏占用，保持后台运行）。
4. 支持在托盘右键菜单随时切换自启开关、隐藏/恢复窗口、或一键立即启动并隐入托盘。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger("window_manager.antigravity_autostart")

SW_HIDE = 0
SW_SHOW = 5
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9
STARTF_USESHOWWINDOW = 0x00000001
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "hide_to_tray": True,
    "defer_until_low_power": True,
    "startup_delay_sec": 5,
    "custom_exe_path": "",
}


def _resolve_app_root() -> str:
    """统一通过 sys_utils / core.get_app_root() 获取物理根目录，禁用裸 __file__ 推导。"""
    try:
        from sys_utils import get_app_root as _sys_root
        r = _sys_root()
        if r:
            return r
    except Exception:
        pass
    try:
        from .core import get_app_root as _core_root
        r = _core_root()
        if r:
            return r
    except Exception:
        pass
    env_root = os.environ.get("INSTOCK_APP_ROOT")
    if env_root and os.path.exists(env_root):
        return env_root
    return os.path.dirname(os.path.abspath(sys.executable))


def _default_exists(path: str) -> bool:
    return bool(path) and os.path.isfile(path)


def _get_running_antigravity_pids_and_exe() -> Tuple[Set[int], str]:
    """返回运行中的 Antigravity.exe PID 集合与首个有效可执行路径。"""
    pids: Set[int] = set()
    exe_found = ""
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "name", "exe"]):
            try:
                nm = str(proc.info.get("name") or "").strip().lower()
                if nm != "antigravity.exe":
                    continue
                pid = int(proc.info.get("pid") or 0)
                if pid > 4:
                    pids.add(pid)
                exe = str(proc.info.get("exe") or "").strip()
                if exe and not exe_found:
                    exe_found = exe
            except Exception:
                continue
    except Exception:
        pass
    return pids, exe_found


def find_antigravity_exe(
    custom_path: str = "",
    *,
    exists_fn: Optional[Callable[[str], bool]] = None,
    running_exe_fn: Optional[Callable[[], str]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> str:
    """自适应探测本机 Antigravity.exe 安装路径；找不到返回空字符串。"""
    exists = exists_fn or _default_exists
    get_running_exe = running_exe_fn or (lambda: _get_running_antigravity_pids_and_exe()[1])
    which = which_fn or shutil.which

    candidates: List[str] = []
    if custom_path and str(custom_path).strip():
        candidates.append(str(custom_path).strip())

    try:
        run_exe = get_running_exe()
        if run_exe:
            candidates.append(run_exe)
    except Exception:
        pass

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(os.path.join(local_app, "Programs", "antigravity", "Antigravity.exe"))
        candidates.append(os.path.join(local_app, "Programs", "Antigravity", "Antigravity.exe"))

    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_key, "")
        if base:
            candidates.append(os.path.join(base, "Antigravity", "Antigravity.exe"))

    for name in ("Antigravity.exe", "antigravity.exe"):
        try:
            w = which(name)
            if w:
                candidates.append(w)
        except Exception:
            pass

    seen: Set[str] = set()
    for p in candidates:
        norm = os.path.normcase(os.path.normpath(p))
        if norm in seen:
            continue
        seen.add(norm)
        if exists(p):
            return p
    return ""


class AntigravityAutoStartStore:
    """按主机名隔离持久化 Antigravity 自启动与托盘隐藏开关配置。"""

    @classmethod
    def config_path(cls) -> Path:
        root = _resolve_app_root()
        d = Path(root) / "data"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            d = Path.home() / ".power_plan_manager"
            d.mkdir(parents=True, exist_ok=True)
        return d / "antigravity_autostart_config.json"

    @classmethod
    def load(cls, path: Optional[Path] = None, host: Optional[str] = None) -> Dict[str, Any]:
        p = Path(path) if path is not None else cls.config_path()
        h = host or socket.gethostname()
        cfg = dict(DEFAULT_CONFIG)
        try:
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                node = raw.get("machines", {}).get(h, {}) if isinstance(raw, dict) else {}
                if isinstance(node, dict):
                    cfg["enabled"] = bool(node.get("enabled", False))
                    cfg["hide_to_tray"] = bool(node.get("hide_to_tray", True))
                    cfg["defer_until_low_power"] = bool(node.get("defer_until_low_power", True))
                    delay = int(node.get("startup_delay_sec", 5))
                    cfg["startup_delay_sec"] = max(0, min(120, delay))
                    cfg["custom_exe_path"] = str(node.get("custom_exe_path") or "").strip()
        except Exception as exc:
            logger.debug(f"[AG-AutoStart] 读取配置失败: {exc}")
        return cfg

    @classmethod
    def save(cls, cfg: Dict[str, Any], path: Optional[Path] = None, host: Optional[str] = None) -> bool:
        p = Path(path) if path is not None else cls.config_path()
        h = host or socket.gethostname()
        clean = {
            "enabled": bool(cfg.get("enabled", False)),
            "hide_to_tray": bool(cfg.get("hide_to_tray", True)),
            "defer_until_low_power": bool(cfg.get("defer_until_low_power", True)),
            "startup_delay_sec": max(0, min(120, int(cfg.get("startup_delay_sec", 5)))),
            "custom_exe_path": str(cfg.get("custom_exe_path") or "").strip(),
        }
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
            full.setdefault("machines", {})[h] = clean
            tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
            return True
        except Exception as exc:
            logger.warning(f"[AG-AutoStart] 保存配置失败: {exc}")
            return False


def _default_enum_antigravity_windows(pids: Optional[Set[int]] = None, include_hidden: bool = True) -> List[int]:
    """枚举 Antigravity.exe 的顶层主窗口句柄（过滤工具窗口与无标题辅助窗口）。"""
    if os.name != "nt":
        return []
    target_pids = pids if pids is not None else _get_running_antigravity_pids_and_exe()[0]
    if not target_pids:
        return []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long

    found: List[int] = []

    def _cb(hwnd, _lp):
        try:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) not in target_pids:
                return True
            if not include_hidden and not user32.IsWindowVisible(hwnd):
                return True
            ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
            if ex_style & WS_EX_TOOLWINDOW:
                return True
            title_len = int(user32.GetWindowTextLengthW(hwnd))
            if title_len <= 0:
                return True
            found.append(int(hwnd))
        except Exception:
            pass
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return found


def _default_show_window(hwnd: int, cmd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.ShowWindow(int(hwnd), int(cmd))
        if cmd in (SW_SHOW, SW_RESTORE):
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow(int(hwnd))
        return True
    except Exception:
        return False


def _has_agy_powertools_installed() -> bool:
    """探测本机是否安装了 Agy Powertools 插件（需要 --remote-debugging-port=0 才能随客户端加载）。"""
    try:
        plugin_dir = Path.home() / ".gemini" / "config" / "plugins" / "agy-powertools"
        return plugin_dir.is_dir()
    except Exception:
        return False


def resolve_antigravity_launch_args(
    exe_path: str = "",
    *,
    extra_args: Optional[Iterable[str]] = None,
    has_powertools_fn: Optional[Callable[[], bool]] = None,
) -> List[str]:
    """自适应构建 Antigravity 启动参数：
    - 保留显式传入的 extra_args；
    - 检测到本机安装了 Agy Powertools 且未指定 --remote-debugging-port 时，
      自动补齐 --remote-debugging-port=0，避免启动后弹窗提示重启。
    """
    args: List[str] = []
    if extra_args:
        for item in extra_args:
            s = str(item or "").strip()
            if s:
                args.append(s)

    has_debug_port = any(
        a == "--remote-debugging-port" or a.startswith("--remote-debugging-port=")
        for a in args
    )
    check_pt = has_powertools_fn or _has_agy_powertools_installed
    if not has_debug_port and check_pt():
        args.append("--remote-debugging-port=0")
    return args


def _default_launch_minimized(exe_path: str, extra_args: Optional[Iterable[str]] = None) -> bool:
    """使用 SW_SHOWMINNOACTIVE 后台拉起 Antigravity.exe，并自适应补齐必要启动参数（如 --remote-debugging-port=0）。"""
    if os.name != "nt" or not exe_path:
        return False
    try:
        launch_args = resolve_antigravity_launch_args(exe_path, extra_args=extra_args)
        cmd = [exe_path, *launch_args]
        si = subprocess.STARTUPINFO()
        si.dwFlags |= STARTF_USESHOWWINDOW
        si.wShowWindow = SW_SHOWMINNOACTIVE
        subprocess.Popen(
            cmd,
            cwd=os.path.dirname(exe_path) or None,
            startupinfo=si,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
        logger.info(f"[AG-AutoStart] 启动命令: {cmd}")
        return True
    except Exception as exc:
        logger.warning(f"[AG-AutoStart] 启动 Antigravity 失败: {exc}")
        return False


class AntigravityAutoStartController:
    """Antigravity 桌面端自启动与隐入管理器托盘编排器（全依赖注入，便于离线单测）。"""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        find_exe_fn: Optional[Callable[[str], str]] = None,
        running_pids_fn: Optional[Callable[[], Set[int]]] = None,
        enum_windows_fn: Optional[Callable[[Optional[Set[int]], bool], List[int]]] = None,
        show_window_fn: Optional[Callable[[int, int], bool]] = None,
        launch_fn: Optional[Callable[[str], bool]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self._config_path = config_path
        self._find_exe = find_exe_fn or find_antigravity_exe
        self._running_pids = running_pids_fn or (lambda: _get_running_antigravity_pids_and_exe()[0])
        self._enum_windows = enum_windows_fn or _default_enum_antigravity_windows
        self._show_window = show_window_fn or _default_show_window
        self._launch = launch_fn or _default_launch_minimized
        self._sleep = sleep_fn or time.sleep
        self._on_log = on_log
        self._lock = threading.Lock()
        self._hidden_hwnds: List[int] = []
        self._busy = False
        self._waiting_for_low_power = False
        self._boot_launch_done = False

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def load_config(self) -> Dict[str, Any]:
        return AntigravityAutoStartStore.load(path=self._config_path)

    def save_config(self, cfg: Dict[str, Any]) -> bool:
        return AntigravityAutoStartStore.save(cfg, path=self._config_path)

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        cfg = self.load_config()
        cfg["enabled"] = bool(enabled)
        self.save_config(cfg)
        return cfg

    def set_hide_to_tray(self, hide: bool) -> Dict[str, Any]:
        cfg = self.load_config()
        cfg["hide_to_tray"] = bool(hide)
        self.save_config(cfg)
        return cfg

    def set_defer_until_low_power(self, defer: bool) -> Dict[str, Any]:
        cfg = self.load_config()
        cfg["defer_until_low_power"] = bool(defer)
        self.save_config(cfg)
        return cfg

    def is_waiting_for_low_power(self) -> bool:
        with self._lock:
            return bool(self._waiting_for_low_power)

    def is_running(self) -> bool:
        try:
            return bool(self._running_pids())
        except Exception:
            return False

    def has_hidden_windows(self) -> bool:
        with self._lock:
            return bool(self._hidden_hwnds)

    def hide_windows(self) -> int:
        pids = self._running_pids()
        hwnds = self._enum_windows(pids, False)
        hidden: List[int] = []
        for hw in hwnds:
            if self._show_window(hw, SW_HIDE):
                hidden.append(hw)
        if hidden:
            with self._lock:
                existing = set(self._hidden_hwnds)
                for hw in hidden:
                    if hw not in existing:
                        self._hidden_hwnds.append(hw)
                        existing.add(hw)
            self._log(f"📥 [Antigravity] 已将 {len(hidden)} 个主窗口隐藏至右下角管理器托盘（后台继续运行）")
        return len(hidden)

    def show_windows(self) -> int:
        with self._lock:
            targets = list(self._hidden_hwnds)
            self._hidden_hwnds.clear()
        if not targets:
            pids = self._running_pids()
            targets = self._enum_windows(pids, True)
        shown = 0
        for hw in targets:
            if self._show_window(hw, SW_RESTORE):
                shown += 1
        if shown:
            self._log(f"🪟 [Antigravity] 已恢复显示 {shown} 个窗口")
        return shown

    def ensure_started_and_hidden(
        self,
        *,
        hide_to_tray: Optional[bool] = None,
        wait_timeout_sec: float = 20.0,
        poll_interval_sec: float = 0.5,
    ) -> Tuple[bool, str]:
        with self._lock:
            if self._busy:
                return False, "正在执行 Antigravity 启动/隐藏任务"
            self._busy = True
        try:
            cfg = self.load_config()
            want_hide = bool(cfg.get("hide_to_tray", True)) if hide_to_tray is None else bool(hide_to_tray)
            launched = False
            if not self.is_running():
                exe = self._find_exe(cfg.get("custom_exe_path", ""))
                if not exe:
                    msg = "⚠️ [Antigravity] 未在本机自动检测到 Antigravity.exe，已跳过自启动"
                    self._log(msg)
                    return False, msg
                if not self._launch(exe):
                    msg = f"❌ [Antigravity] 启动失败: {exe}"
                    self._log(msg)
                    return False, msg
                launched = True
                self._log(f"🚀 [Antigravity] 已后台拉起客户端: {exe}")

            hidden_cnt = 0
            if want_hide:
                deadline = max(0.0, float(wait_timeout_sec))
                elapsed = 0.0
                while True:
                    hidden_cnt = self.hide_windows()
                    if hidden_cnt > 0 or elapsed >= deadline:
                        break
                    self._sleep(poll_interval_sec)
                    elapsed += poll_interval_sec

            if launched and want_hide and hidden_cnt > 0:
                return True, f"已启动并隐藏 {hidden_cnt} 个窗口至右下角托盘"
            if launched:
                return True, "已启动 Antigravity"
            if want_hide and hidden_cnt > 0:
                return True, f"已在运行，已隐藏 {hidden_cnt} 个窗口至右下角托盘"
            return True, "Antigravity 已在运行"
        finally:
            with self._lock:
                self._busy = False

    def schedule_on_manager_boot(
        self,
        *,
        is_perf_schedule: bool,
        async_run: bool = True,
    ) -> str:
        """按电源计划时段智能调度 Antigravity 自启动：
        - 未启用：跳过
        - 未勾选「低功耗完成再启动」：延迟 startup_delay_sec (默认 5s) 直接启动
        - 勾选「低功耗完成再启动」：
          * 当前命中性能模式时段：延迟 5s 启动
          * 非性能模式时段：挂起等待低功耗+独显释放逻辑完成后由 notify_low_power_ready() 触发启动
        """
        cfg = self.load_config()
        if not bool(cfg.get("enabled", False)):
            return "disabled"
        defer = bool(cfg.get("defer_until_low_power", True))
        delay_sec = max(0, min(120, int(cfg.get("startup_delay_sec", 5))))

        if defer and not is_perf_schedule:
            with self._lock:
                if self._boot_launch_done:
                    return "already_done"
                self._waiting_for_low_power = True
            self._log(
                "⏳ [Antigravity] 当前处于非性能模式时段，已开启「低功耗完成再启动」，"
                "等待进入低功耗及独显释放逻辑完成后自动拉起..."
            )
            return "waiting_low_power"

        # 性能时段或关闭了低功耗延迟选项：按性能模式延迟 5s 启动
        with self._lock:
            self._waiting_for_low_power = False
            self._boot_launch_done = True
        reason = "性能模式时段" if is_perf_schedule else "未开启低功耗延迟"
        self._log(f"🚀 [Antigravity] {reason}，将在 {delay_sec}s 后自动后台启动...")

        def _worker():
            if delay_sec > 0:
                self._sleep(delay_sec)
            self.ensure_started_and_hidden()

        if async_run:
            t = threading.Thread(target=_worker, name="AG-AutoStart-Perf", daemon=True)
            t.start()
        else:
            _worker()
        return f"scheduled_{delay_sec}s"

    def notify_low_power_ready(self, *, async_run: bool = True) -> bool:
        """电源计划进入低功耗并完成独显释放/DWM 刷新逻辑后回调：唤醒挂起的自启动。"""
        with self._lock:
            if not self._waiting_for_low_power or self._boot_launch_done:
                return False
            self._waiting_for_low_power = False
            self._boot_launch_done = True
        self._log("🚀 [Antigravity] 低功耗与独显释放逻辑已完成，正在纯内屏低功耗态自动拉起并隐入托盘...")

        def _worker():
            self.ensure_started_and_hidden()

        if async_run:
            t = threading.Thread(target=_worker, name="AG-AutoStart-LowReady", daemon=True)
            t.start()
        else:
            _worker()
        return True

    def maybe_start_on_manager_boot_async(self) -> Optional[threading.Thread]:
        cfg = self.load_config()
        if not bool(cfg.get("enabled", False)):
            return None
        delay_sec = max(0, min(120, int(cfg.get("startup_delay_sec", 5))))

        def _worker():
            if delay_sec > 0:
                self._sleep(delay_sec)
            self.ensure_started_and_hidden()

        t = threading.Thread(target=_worker, name="AG-AutoStart-Tray", daemon=True)
        t.start()
        return t


_GLOBAL_CONTROLLER: Optional[AntigravityAutoStartController] = None


def get_global_controller(on_log: Optional[Callable[[str], None]] = None) -> AntigravityAutoStartController:
    global _GLOBAL_CONTROLLER
    if _GLOBAL_CONTROLLER is None:
        _GLOBAL_CONTROLLER = AntigravityAutoStartController(on_log=on_log)
    elif on_log is not None and _GLOBAL_CONTROLLER._on_log is None:
        _GLOBAL_CONTROLLER._on_log = on_log
    return _GLOBAL_CONTROLLER

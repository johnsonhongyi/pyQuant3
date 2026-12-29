# -*- coding: utf-8 -*-
"""
Lenovo Legion Fn+Q 硬件热模式全自动控制器（方案 A：原生 WMI + 一次性 UAC 无窗计划任务）。

经 JohnsonR9000P (Legion Pro 5 16ARX8, Gen8) 实机验证：
- root\\WMI::LENOVO_GAMEZONE_DATA.IsSupportSmartFan() == 6
- SetSmartFanMode(1/2) 真实切换 GetSmartFanMode / GetThermalMode、EC 风扇策略表与硬件 PPT/TGP 墙
  (安静: CPU 65/55/75/35W, GPU 55/20W；均衡: CPU 85/70/102/55W, GPU 80/55W)
- 切换不会覆写 Windows 当前活动电源方案
- 非管理员运行通过一次性 UAC 注册的 `conhost.exe --headless powershell.exe -EncodedCommand ...`
  计划任务触发，零常驻进程、零黑框闪烁、零重复弹窗。
"""
import base64
import ctypes
from ctypes import wintypes
import logging
import os
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

LEGION_MODE_QUIET = 1
LEGION_MODE_BALANCED = 2
LEGION_MODE_PERFORMANCE = 3

LEGION_MODE_NAMES: Dict[int, str] = {
    LEGION_MODE_QUIET: "安静模式(蓝灯)",
    LEGION_MODE_BALANCED: "均衡模式(白灯)",
    LEGION_MODE_PERFORMANCE: "野兽模式(红灯)",
}

LEGION_TASK_QUIET = "WindowManager_LegionMode_Quiet"
LEGION_TASK_BALANCED = "WindowManager_LegionMode_Balanced"
LEGION_TASK_PERFORMANCE = "WindowManager_LegionMode_Performance"

_MODE_TASK_NAMES: Dict[int, str] = {
    LEGION_MODE_QUIET: LEGION_TASK_QUIET,
    LEGION_MODE_BALANCED: LEGION_TASK_BALANCED,
    LEGION_MODE_PERFORMANCE: LEGION_TASK_PERFORMANCE,
}

_SUPPORT_CACHE: Optional[bool] = None


def _clean_env() -> Dict[str, str]:
    try:
        from .display_eco_controller import _clean_env_for_external_launch
        return _clean_env_for_external_launch()
    except Exception:
        return dict(os.environ)


def _default_is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _decode(data: Any) -> str:
    if isinstance(data, str):
        return data
    if not data:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")


def build_set_mode_ps_script(mode: int) -> str:
    m = int(mode)
    if m not in _MODE_TASK_NAMES:
        raise ValueError(f"不支持的拯救者 Fn+Q 模式值: {mode}")
    return (
        "$g=Get-CimInstance -Namespace root/WMI -ClassName LENOVO_GAMEZONE_DATA -ErrorAction Stop;"
        f"if($g){{Invoke-CimMethod -InputObject $g -MethodName SetSmartFanMode -Arguments @{{Data=[uint32]{m}}} | Out-Null}}"
    )


def encode_ps_command(script: str) -> str:
    return base64.b64encode(str(script).encode("utf-16le")).decode("ascii")


def build_headless_task_arguments(mode: int) -> str:
    b64 = encode_ps_command(build_set_mode_ps_script(mode))
    return (
        f"--headless powershell.exe -NoProfile -NonInteractive "
        f"-WindowStyle Hidden -EncodedCommand {b64}"
    )


def build_headless_task_command(mode: int) -> str:
    return f"conhost.exe {build_headless_task_arguments(mode)}"


def build_register_tasks_ps_script() -> str:
    arg_quiet = build_headless_task_arguments(LEGION_MODE_QUIET)
    arg_balanced = build_headless_task_arguments(LEGION_MODE_BALANCED)
    return (
        "$ErrorActionPreference='Stop';"
        "$u=if($env:USERDOMAIN){\"$env:USERDOMAIN\\$env:USERNAME\"}else{$env:USERNAME};"
        "$p=New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Highest;"
        "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew;"
        f"$a1=New-ScheduledTaskAction -Execute 'conhost.exe' -Argument '{arg_quiet}';"
        f"Register-ScheduledTask -TaskName '{LEGION_TASK_QUIET}' -Action $a1 -Principal $p -Settings $s -Force | Out-Null;"
        f"$a2=New-ScheduledTaskAction -Execute 'conhost.exe' -Argument '{arg_balanced}';"
        f"Register-ScheduledTask -TaskName '{LEGION_TASK_BALANCED}' -Action $a2 -Principal $p -Settings $s -Force | Out-Null;"
    )


def is_legion_smart_fan_supported(
    *,
    runner: Optional[Callable[..., Any]] = None,
    use_cache: bool = True,
) -> bool:
    """免管理员探测本机是否暴露 LENOVO_GAMEZONE_DATA.SetSmartFanMode。"""
    global _SUPPORT_CACHE
    if os.name != "nt" and runner is None:
        return False
    if use_cache and runner is None and _SUPPORT_CACHE is not None:
        return bool(_SUPPORT_CACHE)

    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "(Get-CimClass -Namespace root/WMI -ClassName LENOVO_GAMEZONE_DATA -ErrorAction Stop)"
        ".CimClassMethods.Name -contains 'SetSmartFanMode'",
    ]
    kw: Dict[str, Any] = {"capture_output": True, "timeout": 6, "creationflags": flags}
    if runner is None:
        kw["env"] = _clean_env()
    supported = False
    try:
        p = run_fn(cmd, **kw)
        if p.returncode == 0 and _decode(p.stdout).strip().lower() == "true":
            supported = True
    except Exception:
        supported = False

    if use_cache and runner is None:
        _SUPPORT_CACHE = supported
    return supported


def _query_task_exists(task_name: str, *, runner: Optional[Callable[..., Any]] = None) -> bool:
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    kw: Dict[str, Any] = {"capture_output": True, "timeout": 5, "creationflags": flags}
    if runner is None:
        kw["env"] = _clean_env()
    try:
        p = run_fn(["schtasks", "/Query", "/TN", task_name], **kw)
        return p.returncode == 0
    except Exception:
        return False


def are_legion_mode_tasks_registered(*, runner: Optional[Callable[..., Any]] = None) -> bool:
    """检测安静(Quiet)与均衡(Balanced)两条免弹窗计划任务是否均已注册。"""
    if os.name != "nt" and runner is None:
        return False
    return (
        _query_task_exists(LEGION_TASK_QUIET, runner=runner)
        and _query_task_exists(LEGION_TASK_BALANCED, runner=runner)
    )


def register_legion_mode_tasks(
    *,
    hwnd: Optional[int] = None,
    elevate_fn: Optional[Callable[[str, str], int]] = None,
) -> Tuple[bool, str]:
    """仅弹一次 UAC，通过 Register-ScheduledTask 批量注册无窗免弹窗 Fn+Q 切换任务（规避 schtasks /TR 261 字符上限）。"""
    reg_b64 = encode_ps_command(build_register_tasks_ps_script())
    params = f"-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand {reg_b64}"
    try:
        if elevate_fn is not None:
            rc = int(elevate_fn("powershell.exe", params))
        else:
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.argtypes = [
                wintypes.HWND,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                ctypes.c_int,
            ]
            shell32.ShellExecuteW.restype = wintypes.HINSTANCE
            ret = shell32.ShellExecuteW(
                wintypes.HWND(int(hwnd or 0)),
                "runas",
                "powershell.exe",
                params,
                None,
                0,
            )
            rc = int(ret or 0)
        if rc > 32:
            return True, (
                f"已请求 UAC 注册拯救者 Fn+Q 无窗任务「{LEGION_TASK_QUIET}」与「{LEGION_TASK_BALANCED}」"
                "（Register-ScheduledTask + conhost --headless），请确认弹窗并稍后查看状态。"
            )
        return False, f"UAC 注册取消或失败 (返回码 {rc})"
    except Exception as exc:
        return False, f"注册 Fn+Q 计划任务异常: {exc}"


def apply_legion_thermal_mode(
    mode: int,
    *,
    is_admin_fn: Optional[Callable[[], bool]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, str]:
    """静默切换拯救者 Fn+Q 模式（管理员直调 WMI，非管理员走预注册无窗任务）。"""
    m = int(mode)
    task_name = _MODE_TASK_NAMES.get(m)
    if not task_name:
        return False, f"不支持的拯救者 Fn+Q 模式值: {mode}"

    check_admin = is_admin_fn or _default_is_admin
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    label = LEGION_MODE_NAMES.get(m, str(m))
    try:
        if check_admin():
            b64 = encode_ps_command(build_set_mode_ps_script(m))
            kw: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
            if runner is None:
                kw["env"] = _clean_env()
            p = run_fn(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-EncodedCommand",
                    b64,
                ],
                **kw,
            )
            if p.returncode == 0:
                return True, f"已直接通过 WMI 切换至{label}"
            err = _decode((p.stdout or b"") + (p.stderr or b"")).strip()
            return False, f"WMI 切换{label}失败 (返回码 {p.returncode}): {err}"

        kw2: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
        if runner is None:
            kw2["env"] = _clean_env()
        p = run_fn(["schtasks.exe", "/Run", "/TN", task_name], **kw2)
        if p.returncode == 0:
            return True, f"已静默触发计划任务 {task_name}（{label}）"
        err = _decode((p.stdout or b"") + (p.stderr or b"")).strip()
        return False, f"触发任务 {task_name} 失败 (返回码 {p.returncode}): {err}"
    except Exception as exc:
        return False, f"切换{label}异常: {exc}"


class LegionThermalController:
    """拯救者 Fn+Q 自动联动编排器（去重、冷却、单飞异步执行、依赖注入可单测）。"""

    SWITCH_COOLDOWN_SEC = 3.0

    def __init__(
        self,
        *,
        is_supported_fn: Optional[Callable[[], bool]] = None,
        is_registered_fn: Optional[Callable[[], bool]] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
        apply_mode_fn: Optional[Callable[[int], Tuple[bool, str]]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        monotonic_fn: Optional[Callable[[], float]] = None,
        async_exec: bool = True,
    ):
        self._is_supported = is_supported_fn or is_legion_smart_fan_supported
        self._is_registered = is_registered_fn or are_legion_mode_tasks_registered
        self._is_admin = is_admin_fn or _default_is_admin
        self._apply_mode = apply_mode_fn or (lambda m: apply_legion_thermal_mode(m, is_admin_fn=self._is_admin))
        self._on_log = on_log
        self._monotonic = monotonic_fn or time.monotonic
        self._async_exec = bool(async_exec)
        self._op_lock = threading.Lock()
        self._last_mode: Optional[int] = None
        self._last_switch_mono: float = -1e9
        self._unregistered_warned: bool = False

    @property
    def last_mode(self) -> Optional[int]:
        return self._last_mode

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def _do_switch(self, mode: int, reason: str, force: bool) -> bool:
        try:
            now_mono = self._monotonic()
            if not force and self._last_mode == mode:
                return False
            if not force and (now_mono - self._last_switch_mono) < self.SWITCH_COOLDOWN_SEC:
                return False
            if not self._is_supported():
                return False
            if not (self._is_admin() or self._is_registered()):
                if not self._unregistered_warned:
                    self._unregistered_warned = True
                    self._log("ℹ️ [拯救者Fn+Q] 尚未注册免弹窗切换任务，请在电源计划面板点击「🔑 注册Fn+Q任务」")
                return False
            self._unregistered_warned = False
            ok, msg = self._apply_mode(mode)
            label = LEGION_MODE_NAMES.get(mode, str(mode))
            suffix = f"（{reason}）" if reason else ""
            if ok:
                self._last_mode = mode
                self._last_switch_mono = self._monotonic()
                self._log(f"🌀 [拯救者Fn+Q] 已自动切换至 {label}{suffix}")
                return True
            self._log(f"⚠️ [拯救者Fn+Q] 切换至 {label} 失败: {msg}")
            return False
        finally:
            self._op_lock.release()

    def request_mode(
        self,
        mode: int,
        *,
        reason: str = "",
        force: bool = False,
        sync: bool = False,
    ) -> bool:
        m = int(mode)
        if m not in _MODE_TASK_NAMES:
            return False
        if not force and self._last_mode == m:
            return False
        if not force and (self._monotonic() - self._last_switch_mono) < self.SWITCH_COOLDOWN_SEC:
            return False
        if not self._op_lock.acquire(blocking=False):
            return False
        if sync or not self._async_exec:
            return self._do_switch(m, reason, force)
        th = threading.Thread(
            target=self._do_switch,
            args=(m, reason, force),
            name=f"LegionFnQ_{m}",
            daemon=True,
        )
        th.start()
        return True

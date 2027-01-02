# -*- coding: utf-8 -*-
"""
电源计划管理器（备份/还原 + 按时段/闲置自动切换低功耗计划）

设计要点：
1. 备份/还原：powercfg /export、/import，备份文件与元数据落盘到 data/power_plan_backups。
2. 自适应：自动识别 CPU 厂商(Intel/AMD)，基于“当前激活计划”复制生成低功耗计划；
   每个设置项先用 powercfg /q 探测是否存在，不存在则跳过，因此在不同机器、不同平台上都能安全使用。
3. 自动切换：后台线程每隔数秒检测——
   * 处于“高性能时段”(默认交易日 09:00-15:30)：使用常规计划
   * 其他时段且用户闲置 >= N 分钟：切到低功耗计划
   * 一旦有键盘/鼠标输入，立刻切回常规计划
   后台轮询只调用 Win32 API(GetLastInputInfo / PowerGetActiveScheme)，不拉起任何外部进程。
4. 配置按计算机名分别持久化(data/power_plan_config.json)，多台电脑共用同一数据目录也互不覆盖。
"""
import os
import re
import sys
import json
import time
import uuid
import socket
import ctypes
import platform
import subprocess
import datetime
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTime
    from PyQt6.QtWidgets import (
        QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox, QLabel, QPushButton,
        QCheckBox, QComboBox, QSpinBox, QTimeEdit, QListWidget, QMessageBox, QInputDialog,
        QPlainTextEdit, QMenu, QTableWidget, QTableWidgetItem, QHeaderView, QLineEdit,
        QAbstractItemView, QWidget, QFileDialog, QApplication, QTabWidget, QSplitter, QSizePolicy,
        QScrollArea, QFrame,
    )
    _HAS_QT = True
except Exception:  # 允许在无 Qt 环境下导入以便单元测试
    _HAS_QT = False
    QThread = object  # type: ignore

    def pyqtSignal(*a, **k):  # type: ignore
        return None

try:
    import power_mode_bridge as _pmb
except Exception:
    _root_cand = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _root_cand not in sys.path:
        sys.path.insert(0, _root_cand)
    import power_mode_bridge as _pmb

LOW_PLAN_NAME = "管理器-低功耗闲置"
BALANCED_GUID = "381b4222-f694-41f0-9685-ff5bb260df2e"
GUID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")
PLAN_LINE_RE = re.compile(r"([0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12})\s*\((.+)\)\s*(\*)?\s*$")
_ALLOWED_ELEVATED_SUBCOMMANDS = frozenset({
    "/export", "/import", "/setacvalueindex", "/setdcvalueindex",
    "/duplicatescheme", "/changename", "/s", "/setactive",
})


# ==============================================================================
# powercfg / Win32 封装
# ==============================================================================
def _decode(b: bytes) -> str:
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", errors="replace")


def run_powercfg(args: List[str], timeout: int = 20) -> Tuple[int, str]:
    """执行 powercfg（无窗口），返回 (returncode, 输出文本)"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(["powercfg"] + list(args), capture_output=True, timeout=timeout, creationflags=flags)
        return p.returncode, _decode(p.stdout or b"") + _decode(p.stderr or b"")
    except Exception as e:
        return 1, str(e)


def _parse_nvidia_smi_output(summary_out: str, full_out: str) -> Dict[str, Any]:
    """解析 nvidia-smi 摘要与标准进程表（覆盖 C+G 图形进程）。"""
    gpu_summary = (summary_out or "").strip().splitlines()
    summary_text = gpu_summary[0].strip() if gpu_summary else "未获取到显卡状态"
    processes: List[str] = []
    seen = set()
    in_procs = False
    for line in (full_out or "").splitlines():
        s = line.strip()
        if "Processes:" in s:
            in_procs = True
            continue
        if in_procs and s.startswith("|"):
            parts = s.strip("|").split()
            if len(parts) >= 5 and any(tok in ("C+G", "G", "C") for tok in parts):
                try:
                    t_idx = next(i for i, x in enumerate(parts) if x in ("C+G", "G", "C"))
                    pid_s = parts[t_idx - 1] if t_idx >= 1 and parts[t_idx - 1].isdigit() else ""
                    proc_token = parts[t_idx + 1] if t_idx + 1 < len(parts) else parts[-1]
                except StopIteration:
                    pid_s = next((x for x in parts[1:] if x.isdigit()), "")
                    proc_token = next((x for x in parts if ".exe" in x.lower() or "\\" in x), parts[-1])
                proc_name = proc_token.replace("/", "\\").split("\\")[-1]
                label = f"{proc_name}({pid_s})" if pid_s else proc_name
                if label not in seen:
                    seen.add(label)
                    processes.append(label)
        elif in_procs and s.startswith("|") and not s.startswith("|==") and "No running processes" in s:
            break
    if processes:
        advice = ("切回仅内屏后需关闭上述占用独显的进程并重启 explorer.exe "
                  "（或按 Win+Ctrl+Shift+B 重置显示驱动 / 拔除外接显示器线缆），RTX 独显才能进入 D3Cold 0W。")
    else:
        advice = "未发现进程持有独显上下文；若仍高于待机功耗，请检查外接显示器线缆及内屏刷新率（如 240Hz → 60Hz）。"
    return {
        "available": True,
        "gpu_summary": summary_text,
        "processes": processes,
        "advice": advice,
    }


def inspect_dgpu_usage(timeout: int = 5, runner: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """按需检测 NVIDIA 独显供电与 C+G 占用进程（零常驻开销，仅在用户主动触发时执行）。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    run_fn = runner or subprocess.run
    try:
        p_sum = run_fn(
            ["nvidia-smi", "--query-gpu=name,pstate,power.draw,memory.used,display_active", "--format=csv,noheader"],
            capture_output=True, timeout=timeout, creationflags=flags,
        )
        if p_sum.returncode != 0:
            return {"available": False, "gpu_summary": "", "processes": [],
                    "advice": "nvidia-smi 执行失败，可能未安装 NVIDIA 驱动或当前为纯核显环境。"}
        p_full = run_fn(["nvidia-smi"], capture_output=True, timeout=timeout, creationflags=flags)
        sum_txt = _decode(p_sum.stdout or b"")
        full_txt = _decode(p_full.stdout or b"") if p_full.returncode == 0 else ""
        return _parse_nvidia_smi_output(sum_txt, full_txt)
    except FileNotFoundError:
        return {"available": False, "gpu_summary": "", "processes": [],
                "advice": "未找到 nvidia-smi，当前可能为纯核显或未安装 NVIDIA 驱动。"}
    except Exception as e:
        return {"available": False, "gpu_summary": "", "processes": [],
                "advice": f"独显诊断异常: {e}"}


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


def _to_guid_struct(s: str) -> "_GUID":
    u = uuid.UUID(s)
    g = _GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


def get_active_scheme_guid() -> Optional[str]:
    """通过 PowerGetActiveScheme 获取当前计划 GUID（不拉起进程）"""
    try:
        powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
        powrprof.PowerGetActiveScheme.argtypes = [wintypes.HKEY, ctypes.POINTER(ctypes.POINTER(_GUID))]
        powrprof.PowerGetActiveScheme.restype = wintypes.DWORD
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        ptr = ctypes.POINTER(_GUID)()
        if powrprof.PowerGetActiveScheme(None, ctypes.byref(ptr)) != 0 or not ptr:
            return None
        try:
            return str(uuid.UUID(bytes_le=ctypes.string_at(ptr, 16))).lower()
        finally:
            kernel32.LocalFree(ptr)
    except Exception:
        return None


def set_active_scheme_guid(guid: str) -> bool:
    try:
        powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
        powrprof.PowerSetActiveScheme.argtypes = [wintypes.HKEY, ctypes.POINTER(_GUID)]
        powrprof.PowerSetActiveScheme.restype = wintypes.DWORD
        g = _to_guid_struct(guid)
        return powrprof.PowerSetActiveScheme(None, ctypes.byref(g)) == 0
    except Exception:
        return False


def get_idle_seconds() -> float:
    """距离最近一次键盘/鼠标输入的秒数"""
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = wintypes.BOOL
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetTickCount.argtypes = []
        kernel32.GetTickCount.restype = wintypes.DWORD
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = int(kernel32.GetTickCount()) & 0xFFFFFFFF
        diff_ms = (tick - int(info.dwTime)) & 0xFFFFFFFF
        # 极端情况下 dwTime 比 tick 领先几毫秒时无符号减法会接近 0xFFFFFFFF，视为刚刚有输入
        if diff_ms > 0xF0000000:
            return 0.0
        return max(0.0, diff_ms / 1000.0)
    except Exception:
        return 0.0


def list_plans() -> List[Dict[str, Any]]:
    """列出系统电源计划 [{guid,name,active}]"""
    rc, out = run_powercfg(["/l"])
    plans = []
    for line in out.splitlines():
        m = PLAN_LINE_RE.search(line)
        if m:
            plans.append({"guid": m.group(1).lower(), "name": m.group(2).strip(), "active": bool(m.group(3))})
    return plans


def detect_cpu_vendor() -> str:
    ident = (os.environ.get("PROCESSOR_IDENTIFIER", "") + " " + platform.processor()).lower()
    if "amd" in ident or "authenticamd" in ident:
        return "amd"
    if "intel" in ident or "genuineintel" in ident:
        return "intel"
    return "other"


# ==============================================================================
# 自适应低功耗设置
# ==============================================================================
def build_lowpower_settings(
    vendor: str,
    max_cpu_pct: int = 50,
    *,
    wifi_power_save: bool = True,
) -> List[Tuple[str, str, int, int]]:
    """返回 [(子组别名, 设置别名, AC值, DC值)]，每项应用前会探测是否存在"""
    max_cpu_pct = max(5, min(100, int(max_cpu_pct)))
    common = [
        ("SUB_PROCESSOR", "PROCTHROTTLEMAX", max_cpu_pct, max_cpu_pct),   # 最大处理器状态
        ("SUB_PROCESSOR", "PROCTHROTTLEMIN", 5, 5),                        # 最小处理器状态
        ("SUB_PROCESSOR", "PERFBOOSTMODE", 0, 0),                          # 关闭睿频/加速
        ("SUB_PROCESSOR", "PERFEPP", 100, 100),                            # 能效偏好：节能
        ("501a4d13-42af-4429-9fd1-a8218c268e20", "ee12f906-d277-404b-b6da-e5fa1a576df5", 2, 2),   # PCIe ASPM 最大节能
        ("2a737441-1930-4402-8d77-b2bebba308a3", "48e6b7a6-50f5-4782-a5d4-53bb8f07e226", 1, 1),   # USB 选择性挂起
    ]
    if wifi_power_save:
        # 仅对独立低功耗方案设置 Wi-Fi「中等节能」(2，与 Intel AX210 电池默认一致，防断网)；
        # 切回常规方案（平衡/高性能，默认 AC=0 最高性能）时自动恢复。
        common.append(
            ("19cbb8fa-5279-450e-9fac-8a3d5fedd0c1", "12bbebe6-58d6-4636-95bb-3217ef867c1a", 2, 2)
        )
    if vendor == "intel":
        # Intel 混合架构：能效核策略与核心停放
        common += [
            ("SUB_PROCESSOR", "PERFEPP1", 100, 100),
            ("SUB_PROCESSOR", "CPMINCORES", 5, 5),
            ("SUB_PROCESSOR", "CPMINCORES1", 5, 5),
        ]
    elif vendor == "amd":
        # AMD：核心停放放开，让多核 CPU 空闲时尽量停放
        common += [
            ("SUB_PROCESSOR", "CPMINCORES", 5, 5),
        ]
    return common


def _setting_exists(guid: str, sub: str, setting: str) -> bool:
    return get_setting_values(guid, sub, setting) is not None


def get_setting_values(guid: str, sub: str, setting: str) -> Optional[List[int]]:
    """读取单个设置 [AC, DC]；设置在本机不存在时返回 None（支持别名与 GUID）"""
    rc, out = run_powercfg(["/q", guid, sub, setting])
    if rc != 0:
        return None
    for items in parse_powercfg_q(out).values():
        for v in items.values():
            return v
    return None


def apply_settings_to_plan(guid: str, settings: List[Tuple[str, str, int, int]]) -> Dict[str, List[str]]:
    applied, skipped = [], []
    for sub, setting, ac, dc in settings:
        name = f"{sub}/{setting}"
        if not _setting_exists(guid, sub, setting):
            skipped.append(name)
            continue
        r1, _ = run_powercfg(["/setacvalueindex", guid, sub, setting, str(ac)])
        r2, _ = run_powercfg(["/setdcvalueindex", guid, sub, setting, str(dc)])
        (applied if r1 == 0 and r2 == 0 else skipped).append(name)
    return {"applied": applied, "skipped": skipped}


def create_or_update_lowpower_plan(base_guid: Optional[str] = None, max_cpu_pct: int = 50) -> Tuple[Optional[str], Dict[str, List[str]]]:
    """基于 base_guid(默认当前计划)复制出低功耗计划；已存在同名计划则复用并重新应用设置"""
    plans = list_plans()
    base = base_guid or get_active_scheme_guid() or BALANCED_GUID
    low = next((p for p in plans if p["name"] == LOW_PLAN_NAME), None)
    if low:
        low_guid = low["guid"]
    else:
        rc, out = run_powercfg(["/duplicatescheme", base])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            return None, {"applied": [], "skipped": [f"复制失败: {out.strip()}"]}
        low_guid = m.group(1).lower()
        run_powercfg(["/changename", low_guid, LOW_PLAN_NAME, "由桌面管理器创建的低功耗闲置计划"])
    settings = build_lowpower_settings(detect_cpu_vendor(), max_cpu_pct)
    # 同步基础方案（如「平衡」）的空闲熄屏时间(VIDEOIDLE)，避免控制面板改了 3 分钟后低功耗计划仍停在 10 分钟
    if base and base.lower() != low_guid.lower():
        base_video = get_setting_values(base, G_VIDEO, "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e")
        if base_video and len(base_video) >= 2:
            settings.append((G_VIDEO, "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e", int(base_video[0]), int(base_video[1])))
    result = apply_settings_to_plan(low_guid, settings)
    return low_guid, result


# ==============================================================================
# 备份 / 还原
# ==============================================================================
class PowerPlanStore:
    """配置与备份的持久化（按计算机名隔离）"""
    DEFAULT_MACHINE_CONFIG = {
        "enabled": False,
        "normal_guid": "",
        "low_guid": "",
        "high_perf_start": "09:00",
        "high_perf_end": "15:30",
        "high_perf_days": [0, 1, 2, 3, 4],
        "use_trade_calendar": False,
        "idle_minutes": 10,
        "low_max_cpu_pct": 50,
        "check_interval_sec": 5,
        "restore_normal_on_exit": True,
        "ignore_external_plan_switch": True,
        "use_uac_for_pow": False,
        "schedules": None,
        "display_eco_enabled": False,
        "display_eco_auto_restore": True,
        "display_eco_delay_minutes": 2,
        "display_eco_drop_refresh_60hz": True,
        "display_eco_release_shell": True,
        "display_eco_restart_explorer": False,
        "display_eco_allow_gpu_reset": False,
        "display_eco_return_console": False,
        "display_eco_turn_off_screen": True,
        "process_eco_enabled": True,
        "process_eco_exclude_names": "",
        "process_eco_use_builtin_excludes": True,
        "process_suspend_enabled": False,
        "process_suspend_names": "mainfree.exe, TdxW.exe, hexin.exe, hxperformance.exe, HxExternal.exe",
        "process_suspend_delay_sec": 60,
        "legion_fnq_enabled": False,
        "interrupt_alert_enabled": True,
        "interrupt_alert_threshold": 5000,
        "cpu_alert_pct": 80.0,
        "interrupt_alert_consecutive": 3,
        "interrupt_alert_stable_checks": 3,
        "interrupt_alert_max_checks": 5,
        "interrupt_alert_backoff_sec": 900.0,
        "interrupt_alert_backoff_max_sec": 1800.0,
        "interrupt_alert_max_backoff_rounds": 3,
        "interrupt_alert_cooldown_sec": 3600.0,
        "interrupt_alert_autoclose_sec": 15,
        "dwm_auto_restart_enabled": True,
        "dwm_auto_restart_cpu_pct": 20.0,
        "dwm_auto_restart_verify_delay_sec": 45.0,
    }

    @staticmethod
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

    @classmethod
    def data_dir(cls) -> Path:
        root = cls._resolve_app_root()
        d = Path(root) / "data"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            d = Path.home() / ".power_plan_manager"
            d.mkdir(parents=True, exist_ok=True)
        return d

    @classmethod
    def config_path(cls) -> Path:
        return cls.data_dir() / "power_plan_config.json"

    @classmethod
    def backup_dir(cls) -> Path:
        d = cls.data_dir() / "power_plan_backups" / socket.gethostname()
        d.mkdir(parents=True, exist_ok=True)
        return d

    @classmethod
    def load(cls, path: Optional[Path] = None, host: Optional[str] = None) -> Dict[str, Any]:
        path = path or cls.config_path()
        host = host or socket.gethostname()
        cfg = dict(cls.DEFAULT_MACHINE_CONFIG)
        try:
            if Path(path).exists():
                with open(path, "r", encoding="utf-8") as f:
                    allc = json.load(f)
                cfg.update((allc.get("machines", {}) or {}).get(host, {}))
        except Exception as e:
            print(f"[PowerPlanStore] load error: {e}")
        return cfg

    @classmethod
    def save(cls, cfg: Dict[str, Any], path: Optional[Path] = None, host: Optional[str] = None) -> bool:
        path = Path(path or cls.config_path())
        host = host or socket.gethostname()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            allc: Dict[str, Any] = {"machines": {}}
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        allc = json.load(f)
                except Exception:
                    allc = {"machines": {}}
            if not isinstance(allc, dict):
                allc = {"machines": {}}
            allc.setdefault("machines", {})[host] = cfg
            tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(allc, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            return True
        except Exception as e:
            print(f"[PowerPlanStore] save error: {e}")
            return False


def is_admin() -> bool:
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]


def _file_sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _unique_backup_stem(d: Path, ts: str, guid: str) -> str:
    base = f"{ts}_{guid[:8]}"
    stem = base
    seq = 1
    while (d / f"{stem}.pow").exists() or (d / f"{stem}.snap.json").exists() or (d / f"{stem}.json").exists():
        stem = f"{base}_{seq:02d}"
        seq += 1
    return stem


def run_powercfg_elevated(args: List[str], timeout: int = 60) -> int:
    """仅为需管理员权限的单条 powercfg(如 /export /import)弹出 UAC 提权执行并等待完成。
    直接拉起 powercfg.exe（不经由 cmd.exe 杜绝元字符注入）；
    返回进程退出码；用户取消 UAC 返回 1223；超时或其他失败返回 -1。"""
    try:
        if not args or str(args[0]).lower() not in _ALLOWED_ELEVATED_SUBCOMMANDS:
            return -1
        if is_admin():
            return run_powercfg(args, timeout)[0]
        params = subprocess.list2cmdline([str(a) for a in args])
        info = _SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        info.lpVerb = "runas"
        info.lpFile = "powercfg.exe"
        info.lpParameters = params
        info.nShow = 0
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            return 1223 if ctypes.get_last_error() == 1223 else -1
        if not info.hProcess:
            return -1
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        try:
            wait_rc = k32.WaitForSingleObject(info.hProcess, int(max(1, timeout) * 1000))
            if wait_rc != 0:  # WAIT_OBJECT_0 == 0; WAIT_TIMEOUT == 0x102
                return -1
            code = wintypes.DWORD(1)
            if not k32.GetExitCodeProcess(info.hProcess, ctypes.byref(code)):
                return -1
            return int(code.value)
        finally:
            k32.CloseHandle(info.hProcess)
    except Exception:
        return -1


def backup_plan(guid: str, plan_name: str = "", note: str = "", allow_uac: bool = False,
                dedup_if_same: bool = False) -> Optional[Path]:
    """备份计划：优先 powercfg /export(.pow)。无管理员权限时：
    allow_uac=True → 弹 UAC 仅对这一条命令提权；False → 自动降级为设置快照(.snap.json，普通权限可用)。
    dedup_if_same=True 时（用于自动备份），仅当已存在同 GUID 且设置快照完全一致的备份时才跳过，绝不漏备改动。"""
    d = PowerPlanStore.backup_dir()
    snap = dump_plan_settings(guid)
    if dedup_if_same:
        existing = list_backups()
        if snap:
            for b in existing:
                if (b.get("guid") or "").lower() == guid.lower() and b.get("settings") == snap:
                    return Path(b["path"])
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = _unique_backup_stem(d, ts, guid)
    pow_file = d / f"{stem}.pow"
    rc, out = run_powercfg(["/export", str(pow_file), guid])
    if (rc != 0 or not pow_file.exists()) and allow_uac:
        uac_rc = run_powercfg_elevated(["/export", str(pow_file), guid])
        rc = 0 if (uac_rc == 0 and pow_file.exists()) else (1223 if uac_rc == 1223 else 1)
    if rc == 0 and pow_file.exists():
        sha = ""
        try:
            sha = _file_sha256(pow_file)
        except Exception:
            pass
        meta = {
            "guid": guid, "name": plan_name, "time": ts, "note": note,
            "vendor": detect_cpu_vendor(), "host": socket.gethostname(),
            "file": pow_file.name, "type": "pow", "sha256": sha,
        }
        if snap:
            meta["settings"] = snap
        try:
            (d / f"{stem}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return pow_file
    if not snap:
        return None
    snap_file = d / f"{stem}.snap.json"
    meta = {"guid": guid, "name": plan_name, "time": ts, "note": note, "vendor": detect_cpu_vendor(),
            "host": socket.gethostname(), "file": snap_file.name, "type": "snapshot", "settings": snap}
    try:
        snap_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except Exception:
        return None
    return snap_file


def dump_plan_settings(guid: str) -> Dict[str, Dict[str, List[int]]]:
    """解析 powercfg /q，返回 {子组GUID: {设置GUID: [AC,DC]}}（与系统语言无关：按缩进与最后两个0x值判定）"""
    rc, out = run_powercfg(["/q", guid], timeout=40)
    return parse_powercfg_q(out) if rc == 0 else {}


def parse_powercfg_q(text: str) -> Dict[str, Dict[str, List[int]]]:
    res: Dict[str, Dict[str, List[int]]] = {}
    sub = setting = None
    hexes_cur: List[int] = []
    hexes_all: List[int] = []

    def flush():
        if sub and setting:
            vals = hexes_cur if len(hexes_cur) >= 2 else hexes_all
            if len(vals) >= 2:
                res.setdefault(sub, {})[setting] = [vals[-2], vals[-1]]

    for line in text.splitlines():
        m = GUID_RE.search(line)
        indent = len(line) - len(line.lstrip(" "))
        if m and "(" in line:
            if indent == 2:      # 子组行
                flush()
                setting, hexes_cur, hexes_all = None, [], []
                sub = m.group(1).lower()
                continue
            if indent == 4:      # 设置项行
                flush()
                hexes_cur, hexes_all = [], []
                setting = m.group(1).lower()
                continue
        hm = re.search(r"[:：]\s*(0x[0-9a-fA-F]+)\s*$", line)
        if hm and setting:
            val = int(hm.group(1), 16)
            hexes_all.append(val)
            # powercfg /q 中 4 空格缩进为当前 AC/DC 索引，6 空格缩进为最小/最大/增量范围元数据
            if indent <= 4:
                hexes_cur.append(val)
    flush()
    return res


def list_backups() -> List[Dict[str, Any]]:
    d = PowerPlanStore.backup_dir()
    items = []
    for jf in sorted(d.glob("*.json"), reverse=True):
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
            meta["path"] = str(d / meta.get("file", jf.stem + ".pow"))
            meta["meta_path"] = str(jf)
            if os.path.exists(meta["path"]):
                items.append(meta)
        except Exception:
            continue
    return items


def delete_backup(path: str) -> bool:
    """删除单个备份文件及其关联元数据 json"""
    ok = False
    try:
        p = Path(path)
        if p.exists():
            p.unlink()
            ok = True
        if p.suffix.lower() == ".pow":
            mp = p.with_suffix(".json")
            if mp.exists():
                mp.unlink()
    except Exception:
        pass
    return ok


def cleanup_duplicate_backups() -> int:
    """清理重复备份（严格按同 GUID + 相同设置快照或相同文件 SHA-256 去重，仅保留最新 1 条，绝不误删配置不同的历史备份），返回删除条数"""
    seen_sigs: List[Tuple[str, str, Any]] = []
    removed = 0
    for b in list_backups():  # 已按时间倒序
        guid = (b.get("guid") or "").lower()
        is_snap = b.get("type") == "snapshot" or str(b.get("path", "")).lower().endswith(".snap.json")
        if is_snap or b.get("settings"):
            sig = ("settings", guid, b.get("settings"))
        else:
            sha = b.get("sha256") or ""
            if not sha:
                try:
                    sha = _file_sha256(Path(b["path"]))
                except Exception:
                    sha = ""
            if not sha:
                # 无法核对内容一致性的 .pow 一律保守保留，绝不按备注误删
                continue
            sig = ("sha256", guid, sha)
        if sig in seen_sigs:
            if delete_backup(b["path"]):
                removed += 1
        else:
            seen_sigs.append(sig)
    return removed


def restore_backup(path: str, activate: bool = True, allow_uac: bool = False) -> Optional[str]:
    """还原备份为新的电源计划(不破坏现有计划，可回退)，返回新计划 GUID。
    .pow 走 powercfg /import；.snap.json 走「复制当前计划 + 只写差异项」，均不需要管理员(import 除外)"""
    if path.lower().endswith(".snap.json"):
        try:
            meta = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return None
        snap = meta.get("settings") or {}
        if not isinstance(snap, dict) or not snap:
            return None
        base = get_active_scheme_guid() or BALANCED_GUID
        rc, out = run_powercfg(["/duplicatescheme", base])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            return None
        new_guid = m.group(1).lower()
        cur = dump_plan_settings(new_guid)
        attempted = 0
        succeeded = 0
        for sub, items in snap.items():
            if not isinstance(items, dict):
                continue
            for setting, vals in items.items():
                if not isinstance(vals, (list, tuple)) or len(vals) < 2:
                    continue
                ac, dc = vals[0], vals[1]
                have = cur.get(sub, {}).get(setting)
                if have is None:
                    continue
                if have[0] != ac:
                    attempted += 1
                    r1, _ = run_powercfg(["/setacvalueindex", new_guid, sub, setting, str(ac)])
                    if r1 == 0:
                        succeeded += 1
                if have[1] != dc:
                    attempted += 1
                    r2, _ = run_powercfg(["/setdcvalueindex", new_guid, sub, setting, str(dc)])
                    if r2 == 0:
                        succeeded += 1
        if attempted > 0 and succeeded == 0:
            run_powercfg(["/delete", new_guid])
            return None
        run_powercfg(["/changename", new_guid, f"还原-{meta.get('name','')}-{meta.get('time','')}"])
    else:
        rc, out = run_powercfg(["/import", path])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            if not allow_uac:
                return None
            before = {p["guid"] for p in list_plans()}
            uac_rc = run_powercfg_elevated(["/import", path])
            if uac_rc != 0:
                return None
            new = [p["guid"] for p in list_plans() if p["guid"] not in before]
            if not new:
                return None
            new_guid = new[0]
        else:
            new_guid = m.group(1).lower()
    if activate:
        set_active_scheme_guid(new_guid)
    return new_guid


# ==============================================================================
# 平台识别与自适应优化配置（节能 / 高性能 两套方案，按平台取值，而非一味拉满或压到底）
# ==============================================================================
G_PROC = "54533251-82be-4824-96c1-47b60b740d00"
G_PCIE = "501a4d13-42af-4429-9fd1-a8218c268e20"
G_USB = "2a737441-1930-4402-8d77-b2bebba308a3"
G_DISK = "0012ee47-9041-4b5d-9b77-535fba8b1442"
G_WIFI = "19cbb8fa-5279-450e-9fac-8a3d5fedd0c1"
G_VIDEO = "7516b95f-f776-4464-8c53-06167f40cc99"

BOOST_LABELS = {0: "禁用", 1: "启用", 2: "积极", 3: "高效启用", 4: "高效积极", 5: "积极(保障)", 6: "高效积极(保障)"}
ASPM_LABELS = {0: "关闭", 1: "适度节电", 2: "最大节电"}
USB_LABELS = {0: "禁用", 1: "启用"}
COOL_LABELS = {0: "被动", 1: "主动"}
WIFI_LABELS = {0: "最大性能", 1: "低节电", 2: "中等节电", 3: "最大节电"}


def _read_reg(path: str, name: str) -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            return str(winreg.QueryValueEx(k, name)[0]).strip()
    except Exception:
        return ""


_VIRTUAL_GPU_KEYWORDS = (
    "microsoft remote display", "microsoft basic display", "virtual display",
    "parsec virtual", "idd sample", "oray", "sunlogin", "todesk", "vmware", "citrix",
)


def _detect_gpus() -> List[str]:
    names = []
    try:
        import winreg
        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if not sub.isdigit():
                    continue
                n = _read_reg(base + "\\" + sub, "DriverDesc")
                nl = n.lower()
                if n and not any(vk in nl for vk in _VIRTUAL_GPU_KEYWORDS) and n not in names:
                    names.append(n)
    except Exception:
        pass
    return names


def _has_battery() -> bool:
    try:
        class SPS(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                        ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SPS)]
        k32.GetSystemPowerStatus.restype = wintypes.BOOL
        s = SPS()
        if not k32.GetSystemPowerStatus(ctypes.byref(s)):
            return False
        # BatteryFlag 位掩码 0x80 (128) 表示无系统电池，0xFF (255) 表示未知状态
        return (s.BatteryFlag & 0x80) == 0 and s.BatteryFlag != 0xFF
    except Exception:
        return False


# ==============================================================================
# 电池养护模式（自适应检测：联想 EnergyDrv 直控，非联想/台式机自动标记不支持并置灰）
# ==============================================================================
_ENERGY_DRV_PATH = r"\\.\EnergyDrv"
_IOCTL_ENERGY_BATTERY = 0x831020F8
_CONSERVATION_BIT = 1 << 5


def _energy_drv_ioctl(in_val: int) -> Optional[int]:
    """向 \\.\\EnergyDrv 发送电池模式 IOCTL(0x831020F8)，不支持或失败时返回 None（严格 64 位 ctypes 签名）"""
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.DeviceIoControl.argtypes = [
            wintypes.HANDLE, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        h = k32.CreateFileW(_ENERGY_DRV_PATH, 0xC0000000, 3, None, 3, 0, None)
        invalid = ctypes.c_void_p(-1).value
        if h is None or h == 0 or h == invalid or h == -1:
            return None
        try:
            in_b = wintypes.DWORD(int(in_val))
            out_b = wintypes.DWORD(0)
            ret = wintypes.DWORD(0)
            ok = k32.DeviceIoControl(
                h, _IOCTL_ENERGY_BATTERY,
                ctypes.byref(in_b), 4, ctypes.byref(out_b), 4, ctypes.byref(ret), None
            )
            if not ok:
                return None
            if int(in_val) == 0xFF and ret.value < 4:
                return None
            return int(out_b.value)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def get_conservation_mode(has_battery_fn: Callable[[], bool] = _has_battery,
                          ioctl_fn: Callable[[int], Optional[int]] = _energy_drv_ioctl) -> Dict[str, Any]:
    """自适应检测当前主机是否支持电池养护模式及其开关状态"""
    if not has_battery_fn():
        return {"supported": False, "enabled": False, "reason": "当前主机无电池(台式机)，不支持"}
    raw = ioctl_fn(0xFF)
    if raw is None:
        return {"supported": False, "enabled": False, "reason": "未检测到联想 EnergyDrv 驱动(非联想机型或未装驱动)"}
    return {"supported": True, "enabled": bool(raw & _CONSERVATION_BIT), "raw": raw, "reason": ""}


def set_conservation_mode(enable: bool,
                          has_battery_fn: Callable[[], bool] = _has_battery,
                          ioctl_fn: Callable[[int], Optional[int]] = _energy_drv_ioctl) -> Tuple[bool, str]:
    """设置电池养护模式（0x03 开启 / 0x05 关闭）并回读校验"""
    st = get_conservation_mode(has_battery_fn=has_battery_fn, ioctl_fn=ioctl_fn)
    if not st["supported"]:
        return False, st["reason"]
    if ioctl_fn(0x03 if enable else 0x05) is None:
        return False, "写入 EnergyDrv 失败"
    after = get_conservation_mode(has_battery_fn=has_battery_fn, ioctl_fn=ioctl_fn)
    if after["supported"] and after["enabled"] == bool(enable):
        return True, f"电池养护模式已{'开启' if enable else '关闭'}"
    return False, f"指令已发送，但状态未按预期变更(当前={after.get('enabled')})"


def detect_platform() -> Dict[str, Any]:
    """识别平台特征，用于自适应推荐"""
    vendor = detect_cpu_vendor()
    cpu_name = _read_reg(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString") or platform.processor()
    threads = os.cpu_count() or 1
    gpus = _detect_gpus()
    dgpu = [
        g for g in gpus
        if any(x in g.lower() for x in ("nvidia", "geforce", "rtx", "gtx", "radeon rx"))
        or bool(re.search(r"\barc(?:\(tm\))?\s+[ab]\d{3}\b", g.lower()))
    ]
    n = cpu_name.lower()
    hybrid = False
    if vendor == "intel":
        # 12 代及以后(含 Core Ultra / Core 3/5/7 100U/200H 等)为 P+E 混合架构
        hybrid = bool(re.search(r"1[2-9]th gen|core\(tm\)\s+ultra|core\(tm\)\s+[357]\s+[12]\d{2}[uhp]|i[3579]-1[2-9]\d{3}", n))
    high_power_cpu = bool(re.search(r"\d{4}hx|\d{4}hk|\d{5}h[xk]|\bhx\b|\d{4}x3d|-1[2-9]\d{3}h[kx]", n)) or threads >= 24
    return {
        "vendor": vendor, "cpu": cpu_name, "threads": threads, "laptop": _has_battery(),
        "gpus": gpus, "dgpu": dgpu, "hybrid": hybrid, "high_power_cpu": high_power_cpu,
    }


def build_tweak_catalog(pf: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按平台生成优化项目录。每项给出 eco(节能)/perf(高性能) 两套 (AC, DC) 推荐值与理由。
    设计原则：节能不压到底、高性能不拉满，都保留响应性与散热余量。"""
    big = pf.get("high_power_cpu") or pf.get("threads", 8) >= 16
    laptop = pf.get("laptop", False)
    hybrid = pf.get("hybrid", False)
    vendor = pf.get("vendor", "other")
    eco_max = (70, 60) if big else (85, 75)
    cat = [
        dict(key="cpu_max", sub=G_PROC, setting="bc5038f7-23e0-4960-96da-33abaf5935ec", title="最大处理器状态", unit="%",
             eco=eco_max, perf=(100, 100),
             why=("多核/高功耗处理器在轻负载下限制上限几乎感知不到卡顿，却能明显降低峰值功耗和发热" if big
                  else "适度限制上限可降低热量，不建议低于 80%")),
        dict(key="cpu_min", sub=G_PROC, setting="893dee8e-2bef-41e0-89c6-b55d0929964c", title="最小处理器状态", unit="%",
             eco=(5, 5), perf=(10 if vendor == "amd" else 20, 5),
             why="节能让空闲时降到最低频；高性能适度抬高最低频减少唤醒延迟，不设 100% 避免空闲也高频耗电"),
        dict(key="epp", sub=G_PROC, setting="36687f9e-e3a5-4dbf-b1dc-15eb381c6863", title="处理器能效偏好(EPP)", unit="",
             eco=(75, 85), perf=(25, 40),
             why="数值越大越偏向节能。节能取 75~85、高性能取 25~40，不走极端 0/100，兼顾响应与功耗"),
    ]
    if vendor == "intel" and hybrid:
        cat.append(dict(key="epp1", sub=G_PROC, setting="36687f9e-e3a5-4dbf-b1dc-15eb381c6864", title="能效核(E-Core)能效偏好", unit="",
                        eco=(80, 90), perf=(40, 50), why="Intel 混合架构：让后台任务更多落在能效核上"))
    cat += [
        dict(key="cpmin", sub=G_PROC, setting="0cc5b647-c1df-4637-891a-dec35c318583", title="最小已停放核心数", unit="%",
             eco=(5, 5), perf=(25 if big else 50, 25 if big else 50),
             why="节能允许大部分核心停放；高性能保留一部分核心在线，减少突发负载时的唤醒延迟"),
        dict(key="cool", sub=G_PROC, setting="94d3a615-a899-4ac5-ae2b-e4d8f634367f", title="系统散热方式", labels=COOL_LABELS,
             eco=(0, 0), perf=(1, 1), why="节能优先降频再转风扇(更安静)；高性能优先风扇散热避免降频"),
        dict(key="aspm", sub=G_PCIE, setting="ee12f906-d277-404b-b6da-e5fa1a576df5", title="PCIe 链路状态电源管理", labels=ASPM_LABELS,
             eco=(2, 2), perf=(1, 2), why="节能用最大节电；高性能(插电)用适度节电，在延迟与功耗间折中"),
        dict(key="usb", sub=G_USB, setting="48e6b7a6-50f5-4782-a5d4-53bb8f07e226", title="USB 选择性挂起", labels=USB_LABELS,
             eco=(1, 1), perf=(0, 1), why="高性能插电时关闭挂起，避免键鼠/采集设备偶发断连与唤醒延迟"),
        dict(key="disk", sub=G_DISK, setting="6738e2c4-e8a5-4a42-b16a-e040e769756e", title="关闭硬盘等待(秒,0=从不)", unit="秒",
             eco=(0, 600), perf=(0, 1200), why="NVMe SSD 空闲自身功耗极低，7x24 插电设 0(从不关闭)避免读写唤醒卡顿；电池模式 10 分钟"),
        dict(key="video", sub=G_VIDEO, setting="3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e", title="关闭显示器(秒)", unit="秒",
             eco=(600, 300), perf=(1800, 600), why="黑屏省电；节能 10 分钟关屏，高性能 30 分钟，可按习惯调整"),
    ]
    return cat


def platform_advice(pf: Dict[str, Any]) -> List[str]:
    """基于平台特征给出文字建议(含电源计划之外的硬件/系统层面)"""
    tips = []
    v = pf.get("vendor")
    if pf.get("high_power_cpu"):
        tips.append("高功耗多核 CPU：空闲底噪本身偏高，节能方案会适度限制最大处理器状态，轻负载基本无感。")
    if v == "amd":
        tips.append("AMD 平台：确认已安装最新芯片组驱动(含 AMD Power Plan/PPM 驱动)，否则 EPP 与睿频策略可能不生效。")
    elif v == "intel":
        tips.append("Intel 平台：确认已安装 Intel DPTF/芯片组驱动；" + ("混合架构已额外提供能效核偏好设置。" if pf.get("hybrid") else ""))
    if pf.get("dgpu"):
        tips.append("检测到独立显卡(" + "、".join(pf["dgpu"]) + ")：若外接显示器直连独显，独显无法断电；否则建议在厂商软件/BIOS 中选「混合/集显」模式。")
    if pf.get("laptop"):
        cm = get_conservation_mode()
        if cm["supported"]:
            tips.append("笔记本 7x24 插电运行：本机支持直接控制电池养护模式（当前："
                        + ("已开启" if cm["enabled"] else "未开启") + "），可在电源计划面板直接一键开关。")
        else:
            tips.append("笔记本 7x24 插电运行：当前机型不支持联想 EnergyDrv 直控接口（如需限充请使用对应品牌官方工具，部分旧机型不支持此硬件功能）。")
    else:
        tips.append("台式机：DC(电池)侧设置不起作用，仅 AC 值会生效。")
    tips.append("7x24 服务型机器：已从自适应优化（含电池模式）中移除「无线网卡省电」与「睿频模式」修改，避免总线响应压缩及触发 AMD 核显驱动超时死锁(Display 4101)，也不建议开启睡眠/混合睡眠。")
    return tips


def fmt_value(tw: Dict[str, Any], v: Optional[int]) -> str:
    if v is None:
        return "-"
    lab = tw.get("labels")
    if lab:
        return f"{lab.get(v, v)}"
    return f"{v}{tw.get('unit', '')}"


def read_current_values(guid: str, catalog: List[Dict[str, Any]]) -> Dict[str, Optional[List[int]]]:
    """一次 powercfg /q 全量读取并映射，避免打开优化窗时同步拉起 11+ 次子进程阻塞主线程"""
    dumped = dump_plan_settings(guid) if guid else {}
    if dumped:
        return {
            tw["key"]: dumped.get(tw["sub"].lower(), {}).get(tw["setting"].lower())
            for tw in catalog
        }
    return {tw["key"]: get_setting_values(guid, tw["sub"], tw["setting"]) for tw in catalog}


def apply_tweaks_to_new_plan(base_guid: str, plan_name: str, items: List[Tuple[str, str, int, int]]) -> Tuple[Optional[str], List[str], List[str]]:
    """基于 base_guid 复制出(或复用同名)新计划并应用勾选项，不改动原计划。返回 (新 GUID, 已应用, 已跳过)"""
    ex = next((p for p in list_plans() if p["name"] == plan_name), None)
    if ex:
        new = ex["guid"]
    else:
        rc, out = run_powercfg(["/duplicatescheme", base_guid])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            return None, [], [f"复制失败: {out.strip()}"]
        new = m.group(1).lower()
        run_powercfg(["/changename", new, plan_name, "由桌面管理器按平台自适应生成"])
    applied, skipped = [], []
    for sub, setting, ac, dc in items:
        r1, _ = run_powercfg(["/setacvalueindex", new, sub, setting, str(ac)])
        r2, _ = run_powercfg(["/setdcvalueindex", new, sub, setting, str(dc)])
        (applied if r1 == 0 and r2 == 0 else skipped).append(setting)
    return new, applied, skipped


# ==============================================================================
# 调度决策（纯函数，便于测试）
# ==============================================================================
def _parse_hhmm(s: str, default: Tuple[int, int]) -> Tuple[int, int]:
    return _pmb.parse_hhmm(s, default)


def _default_is_trade_day(d: datetime.date) -> Optional[bool]:
    """尝试查询项目交易日历判断工作日是否为 A 股交易日；日历不可用时返回 None（回退按星期判断）。"""
    return _pmb.default_is_trade_day(d)


def in_high_perf_window(
    now: datetime.datetime,
    cfg: Dict[str, Any],
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
) -> bool:
    dec = _pmb.evaluate_schedule(now, cfg, is_trade_day_fn=is_trade_day_fn)
    return dec.mode == _pmb.SCHEDULE_MODE_NORMAL


def decide_target(now: datetime.datetime, cfg: Dict[str, Any], idle_sec: float,
                  is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None) -> str:
    """返回 'normal' 或 'low'"""
    mode, _, _ = _pmb.decide_power_plan_target(now, cfg, idle_sec, is_trade_day_fn=is_trade_day_fn)
    return mode


def _managed_plan_guids(cfg: Dict[str, Any]) -> set:
    guids = set()
    for k in ("normal_guid", "low_guid"):
        g = str(cfg.get(k) or "").strip().lower()
        if g:
            guids.add(g)
    for r in _pmb.normalize_schedules(cfg):
        g = str(r.get("plan_guid") or "").strip().lower()
        if g:
            guids.add(g)
    return guids


def _format_days_cn(days: List[int]) -> str:
    if not days:
        return "无"
    ds = sorted(set(int(d) for d in days if 0 <= int(d) <= 6))
    if ds == [0, 1, 2, 3, 4, 5, 6]:
        return "每天"
    if ds == [0, 1, 2, 3, 4]:
        return "一~五"
    if ds == [5, 6]:
        return "六、日"
    names = "一二三四五六日"
    return "".join(names[d] for d in ds)


def _format_rule_time_cn(rule: Dict[str, Any]) -> str:
    s = str(rule.get("start") or "00:00")
    e = str(rule.get("end") or "00:00")
    if s == e or (s == "00:00" and e == "24:00"):
        return "全天"
    return f"{s}-{e}"


def _format_rule_cond_cn(rule: Dict[str, Any]) -> str:
    parts = []
    if rule.get("skip_holidays"):
        parts.append("跳节假日")
    if rule.get("mode") == _pmb.SCHEDULE_MODE_LOW:
        idle = int(rule.get("idle_minutes", -1))
        if idle == 0:
            parts.append("停手15秒切" if rule.get("respect_input", True) else "立即切换")
        elif idle > 0:
            parts.append(f"闲置{idle}分")
        else:
            parts.append("沿用默认闲置")
        parts.append("键鼠唤醒" if rule.get("respect_input", True) else "强制低功耗")
    if rule.get("plan_guid"):
        parts.append("指定计划")
    return " / ".join(parts) if parts else "默认"


INTERRUPT_ALERT_TAG = "🚨 [低功耗异常告警]"


class _PDHFmtCounterValue(ctypes.Structure):
    class _VAL(ctypes.Union):
        _fields_ = [
            ("longValue", ctypes.c_long),
            ("doubleValue", ctypes.c_double),
            ("largeValue", ctypes.c_longlong),
        ]

    _anonymous_ = ("u",)
    _fields_ = [("CStatus", wintypes.DWORD), ("u", _VAL)]


class _InterruptRateMonitor:
    """零子进程/零额外开销 Win32 PDH 硬件中断率采样器（仅在低功耗模式启用）。"""

    _COUNTER_PATH = r"\Processor Information(_Total)\Interrupts/sec"
    _PDH_FMT_DOUBLE = 0x00000200

    def __init__(self):
        self._pdh = None
        self._query = None
        self._counter = None
        self._primed = False
        self._failed = False

    def _ensure_open(self) -> bool:
        if os.name != "nt" or self._failed:
            return False
        if self._query is not None and self._counter is not None:
            return True
        try:
            pdh = ctypes.WinDLL("pdh")
            query = wintypes.HANDLE()
            counter = wintypes.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                self._failed = True
                return False
            if pdh.PdhAddEnglishCounterW(query, self._COUNTER_PATH, 0, ctypes.byref(counter)) != 0:
                pdh.PdhCloseQuery(query)
                self._failed = True
                return False
            self._pdh = pdh
            self._query = query
            self._counter = counter
            self._primed = False
            return True
        except Exception:
            self._failed = True
            return False

    def sample(self) -> Optional[float]:
        """首次调用仅建立基线返回 None；后续调用返回自上次采样以来的平均 Interrupts/sec。"""
        if not self._ensure_open():
            return None
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return None
            if not self._primed:
                self._primed = True
                return None
            val = _PDHFmtCounterValue()
            rc = self._pdh.PdhGetFormattedCounterValue(
                self._counter, self._PDH_FMT_DOUBLE, None, ctypes.byref(val)
            )
            if rc != 0 or val.CStatus not in (0, 1):
                return None
            rate = float(val.doubleValue)
            return rate if rate >= 0.0 else None
        except Exception:
            return None

    def reset(self) -> None:
        self._primed = False

    def close(self) -> None:
        if self._pdh is not None and self._query is not None:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
        self._query = None
        self._counter = None
        self._primed = False


class _NTUnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


class _NTSystemProcessInfo(ctypes.Structure):
    _fields_ = [
        ("NextEntryOffset", wintypes.ULONG),
        ("NumberOfThreads", wintypes.ULONG),
        ("WorkingSetPrivateSize", ctypes.c_longlong),
        ("HardFaultCount", wintypes.ULONG),
        ("NumberOfThreadsHighWatermark", wintypes.ULONG),
        ("CycleTime", ctypes.c_ulonglong),
        ("CreateTime", ctypes.c_longlong),
        ("UserTime", ctypes.c_longlong),
        ("KernelTime", ctypes.c_longlong),
        ("ImageName", _NTUnicodeString),
        ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_void_p),
        ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ("HandleCount", wintypes.ULONG),
        ("SessionId", wintypes.ULONG),
        ("UniqueProcessKey", ctypes.c_void_p),
        ("PeakVirtualSize", ctypes.c_size_t),
        ("VirtualSize", ctypes.c_size_t),
        ("PageFaultCount", wintypes.ULONG),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivatePageCount", ctypes.c_size_t),
    ]


class _ProcessCpuSnapshotMonitor:
    """极低开销后台进程 CPU 差分采样器：Windows 优先单次 NtQuerySystemInformation(5)（~2.3ms CPU，零 OpenProcess）。"""

    _STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
    _SYS_PROCESS_INFO = 5

    def __init__(self, *, top_n: int = 5):
        self._top_n = max(1, int(top_n))
        self._prev_ts: Optional[float] = None
        self._prev_times: Dict[Tuple[int, float], float] = {}
        self._ntdll = None
        self._nt_buf = None
        self._nt_buf_size = 512 * 1024
        self._nt_failed = False

    def _collect_nt(self) -> Optional[List[Tuple[int, float, str, float, float]]]:
        if os.name != "nt" or self._nt_failed:
            return None
        try:
            if self._ntdll is None:
                ntdll = ctypes.WinDLL("ntdll")
                ntdll.NtQuerySystemInformation.argtypes = [
                    wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)
                ]
                ntdll.NtQuerySystemInformation.restype = ctypes.c_ulong
                self._ntdll = ntdll
            ret_len = wintypes.ULONG(0)
            for _ in range(5):
                if self._nt_buf is None or len(self._nt_buf) < self._nt_buf_size:
                    self._nt_buf = ctypes.create_string_buffer(self._nt_buf_size)
                st = self._ntdll.NtQuerySystemInformation(
                    self._SYS_PROCESS_INFO, self._nt_buf, self._nt_buf_size, ctypes.byref(ret_len)
                )
                if st == 0:
                    break
                if st == self._STATUS_INFO_LENGTH_MISMATCH:
                    self._nt_buf_size = max(self._nt_buf_size * 2, int(ret_len.value) + 65536)
                    continue
                self._nt_failed = True
                return None
            else:
                return None

            base = ctypes.addressof(self._nt_buf)
            offset = 0
            out: List[Tuple[int, float, str, float, float]] = []
            while True:
                spi = _NTSystemProcessInfo.from_address(base + offset)
                pid = int(spi.UniqueProcessId or 0)
                if pid != 0:
                    if spi.ImageName.Buffer and spi.ImageName.Length > 0:
                        nm = ctypes.wstring_at(spi.ImageName.Buffer, spi.ImageName.Length // 2)
                    else:
                        nm = f"pid_{pid}"
                    total_s = (int(spi.UserTime) + int(spi.KernelTime)) * 1e-7
                    rss_mb = float(spi.WorkingSetSize) / (1024.0 * 1024.0)
                    out.append((pid, float(spi.CreateTime), nm, total_s, rss_mb))
                if spi.NextEntryOffset == 0:
                    break
                offset += spi.NextEntryOffset
            return out
        except Exception:
            self._nt_failed = True
            return None

    def _collect_psutil(self) -> Optional[List[Tuple[int, float, str, float, float]]]:
        try:
            import psutil
        except Exception:
            return None
        out: List[Tuple[int, float, str, float, float]] = []
        try:
            for p in psutil.process_iter(["pid", "name", "create_time", "cpu_times", "memory_info"]):
                try:
                    info = p.info
                    pid = int(info.get("pid") or 0)
                    if pid == 0:
                        continue
                    ct = float(info.get("create_time") or 0.0)
                    cpu_t = info.get("cpu_times")
                    if cpu_t is None:
                        continue
                    total_s = float(getattr(cpu_t, "user", 0.0) or 0.0) + float(getattr(cpu_t, "system", 0.0) or 0.0)
                    mem = info.get("memory_info")
                    rss_mb = (float(getattr(mem, "rss", 0.0) or 0.0) / (1024.0 * 1024.0)) if mem is not None else 0.0
                    nm = str(info.get("name") or f"pid_{pid}")
                    out.append((pid, ct, nm, total_s, rss_mb))
                except Exception:
                    continue
            return out
        except Exception:
            return None

    def sample(self, now_mono: Optional[float] = None) -> Optional[Tuple[float, List[Tuple[str, int, float, float]]]]:
        """首次调用建立基线返回 None；后续返回 (总非空载CPU%_单核, [(name, pid, cpu_pct_1core, rss_mb), ...])。"""
        entries = self._collect_nt()
        if entries is None:
            entries = self._collect_psutil()
        if not entries:
            return None

        ts = time.monotonic() if now_mono is None else float(now_mono)
        cur_times: Dict[Tuple[int, float], float] = {}
        cur_meta: Dict[Tuple[int, float], Tuple[str, int, float]] = {}
        for pid, ct, nm, total_s, rss_mb in entries:
            key = (pid, ct)
            cur_times[key] = total_s
            cur_meta[key] = (nm, pid, rss_mb)

        prev_ts = self._prev_ts
        prev_times = self._prev_times
        self._prev_ts = ts
        self._prev_times = cur_times
        if prev_ts is None or not prev_times:
            return None
        elapsed = ts - prev_ts
        if elapsed < 1.0:
            return None

        rows: List[Tuple[str, int, float, float]] = []
        total_pct = 0.0
        for key, cur_s in cur_times.items():
            prev_s = prev_times.get(key)
            if prev_s is None:
                continue
            delta_s = cur_s - prev_s
            if delta_s <= 0.0:
                continue
            pct = (delta_s / elapsed) * 100.0
            total_pct += pct
            nm, pid, rss_mb = cur_meta[key]
            rows.append((nm, pid, pct, rss_mb))
        rows.sort(key=lambda r: r[2], reverse=True)
        return total_pct, rows[: self._top_n]

    def reset(self) -> None:
        self._prev_ts = None
        self._prev_times = {}
        self._nt_buf = None


class PowerPlanWorker(QThread):
    """后台自动切换线程"""
    status_msg = pyqtSignal(str)
    display_restored = pyqtSignal(str)
    interrupt_alert = pyqtSignal(str, str, int)

    def __init__(self, parent=None, get_idle: Callable[[], float] = get_idle_seconds,
                 get_active: Callable[[], Optional[str]] = get_active_scheme_guid,
                 set_active: Callable[[str], bool] = set_active_scheme_guid,
                 write_state: Optional[Callable[..., bool]] = None,
                 display_eco: Optional[Any] = None,
                 process_eco: Optional[Any] = None,
                 process_suspend: Optional[Any] = None,
                 detect_build_proc: Optional[Callable[[], Optional[str]]] = None,
                 get_active_layout_name: Optional[Callable[[], str]] = None,
                 interrupt_reader: Optional[Callable[[], Optional[float]]] = None,
                 proc_cpu_sampler: Optional[Callable[[], Optional[Tuple[float, List[Tuple[str, int, float, float]]]]]] = None,
                 legion_thermal: Optional[Any] = None,
                 dwm_restart_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
                 dwm_task_available_fn: Optional[Callable[[], bool]] = None):
        super().__init__(parent)
        self.cfg = PowerPlanStore.load()
        self._running = True
        self._stop_event = threading.Event()
        self._get_idle, self._get_active, self._set_active = get_idle, get_active, set_active
        self._write_state = write_state if write_state is not None else _pmb.write_runtime_state
        self._last_runtime_sig: Optional[Tuple[str, str, str]] = None
        self._last_runtime_write_mono: float = 0.0
        self._last_rule_name: str = ""
        self._low_since_mono: Optional[float] = None
        self._eco_attempted_in_low: bool = False
        self._build_guard_active: bool = False
        self._build_guard_last_seen_mono: Optional[float] = None
        self._build_guard_last_proc: str = ""
        self._build_guard_cooldown_sec: float = 60.0
        self._last_proc_eco_sweep_mono: float = 0.0
        self._last_proc_suspend_sweep_mono: float = 0.0
        self._intr_monitor: Optional[_InterruptRateMonitor] = None
        self._proc_cpu_monitor: Optional[_ProcessCpuSnapshotMonitor] = None
        if interrupt_reader is not None:
            self._interrupt_reader = interrupt_reader
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            self._intr_monitor = _InterruptRateMonitor()
            self._interrupt_reader = self._intr_monitor.sample
        else:
            self._interrupt_reader = lambda: None
        if proc_cpu_sampler is not None:
            self._proc_cpu_sampler = proc_cpu_sampler
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            self._proc_cpu_monitor = _ProcessCpuSnapshotMonitor(top_n=5)
            self._proc_cpu_sampler = self._proc_cpu_monitor.sample
        else:
            self._proc_cpu_sampler = lambda: None
        self._last_anomaly_sample_mono: float = 0.0
        self._next_anomaly_sample_mono: float = 0.0
        self._anomaly_state: str = "active"  # active | verifying_dwm | backoff | stopped
        self._dwm_restart_grace_until_mono: float = 0.0
        self._dwm_virtual_started_mono: Optional[float] = None
        self._dwm_virtual_baseline_idle: float = 0.0
        self._dwm_virtual_last_os_idle: Optional[float] = None
        self._last_raw_idle_sec: float = 0.0
        self._anomaly_active_checks: int = 0
        self._anomaly_healthy_streak: int = 0
        self._anomaly_streak: int = 0
        self._anomaly_backoff_rounds: int = 0
        self._dwm_auto_restart_done_in_low: bool = False
        self._last_anomaly_alert_mono: float = -1e9
        if dwm_restart_fn is not None:
            self._dwm_restart_fn = dwm_restart_fn
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            def _default_dwm_restart() -> Tuple[bool, str]:
                from .display_eco_controller import run_restart_dwm_task
                return run_restart_dwm_task()
            self._dwm_restart_fn = _default_dwm_restart
        else:
            self._dwm_restart_fn = lambda: (False, "pytest disabled")
        if dwm_task_available_fn is not None:
            self._dwm_task_available = dwm_task_available_fn
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            def _default_dwm_avail() -> bool:
                from .display_eco_controller import _default_is_admin, is_restart_dwm_task_registered
                return _default_is_admin() or is_restart_dwm_task_registered()
            self._dwm_task_available = _default_dwm_avail
        else:
            self._dwm_task_available = lambda: False
        if detect_build_proc is not None:
            self._detect_build_proc = detect_build_proc
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from .process_eco_controller import detect_active_build_process
                self._detect_build_proc = detect_active_build_process
            except Exception:
                self._detect_build_proc = lambda: None
        else:
            self._detect_build_proc = lambda: None
        self._display_eco_thread: Optional[threading.Thread] = None
        if display_eco is not None:
            self._display_eco = display_eco
        else:
            from .display_eco_controller import DisplayEcoController
            self._display_eco = DisplayEcoController(
                get_active_layout_name_fn=get_active_layout_name,
                on_log=self._emit_status_safe,
                on_display_restored=self._emit_display_restored_safe,
                on_dwm_restarted=self._on_display_eco_dwm_restarted,
            )
        if process_eco is not None:
            self._process_eco = process_eco
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from .process_eco_controller import ProcessEcoController
                self._process_eco = ProcessEcoController(on_log=self._emit_status_safe)
                self._process_eco.recover_stale_throttled()
            except Exception:
                self._process_eco = None
        else:
            self._process_eco = None
        if process_suspend is not None:
            self._process_suspend = process_suspend
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from .process_eco_controller import ProcessSuspendController
                self._process_suspend = ProcessSuspendController(on_log=self._emit_status_safe)
                self._process_suspend.recover_stale_suspended()
            except Exception:
                self._process_suspend = None
        else:
            self._process_suspend = None
        if legion_thermal is not None:
            self._legion_thermal = legion_thermal
        elif "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from .legion_thermal_controller import LegionThermalController
                self._legion_thermal = LegionThermalController(on_log=self._emit_status_safe)
            except Exception:
                self._legion_thermal = None
        else:
            self._legion_thermal = None

    def _emit_status_safe(self, msg: str):
        sig = getattr(self, "status_msg", None)
        if sig is not None and hasattr(sig, "emit"):
            try:
                sig.emit(str(msg))
            except Exception:
                pass

    def _emit_display_restored_safe(self, layout_name: str = ""):
        sig = getattr(self, "display_restored", None)
        if sig is not None and hasattr(sig, "emit"):
            try:
                sig.emit(str(layout_name or ""))
            except Exception:
                pass

    def _start_display_eco_async(self, fn: Callable[[], Any], name: str) -> bool:
        t = self._display_eco_thread
        if t is not None and t.is_alive():
            return False

        def _runner():
            try:
                fn()
            except Exception as exc:
                self._emit_status_safe(f"⚠️ [双屏节能] 后台任务异常: {exc}")

        th = threading.Thread(target=_runner, name=name, daemon=True)
        self._display_eco_thread = th
        th.start()
        return True

    def trigger_enter_internal_eco(self) -> bool:
        cfg_snap = dict(self.cfg)
        return self._start_display_eco_async(
            lambda: self._display_eco.enter_internal_eco(cfg_snap, manual=True),
            "DisplayEcoEnter",
        )

    def trigger_restore_dual_screen(self, *, force: bool = False) -> bool:
        return self._start_display_eco_async(
            lambda: self._display_eco.restore_dual_screen(force=force),
            "DisplayEcoRestore",
        )

    def _emit_runtime_state(self, mode: str, active_guid: str, reason: str, rule_name: str = ""):
        sig = (str(mode or ""), str(active_guid or "").lower(), str(rule_name or ""))
        now_mono = time.monotonic()
        if (sig == self._last_runtime_sig
                and reason != "switch"
                and (now_mono - self._last_runtime_write_mono) < 240.0):
            return
        try:
            self._write_state(mode=sig[0], active_guid=sig[1], reason=reason, rule_name=sig[2])
            self._last_runtime_sig = sig
            self._last_runtime_write_mono = now_mono
        except Exception:
            pass

    def update_config(self, cfg: Dict[str, Any]):
        self.cfg = dict(cfg)
        self._last_runtime_sig = None
        self._last_runtime_write_mono = 0.0
        _pmb.invalidate_power_mode_cache()

    def _reset_low_power_anomaly_monitor(self) -> None:
        self._anomaly_state = "active"
        self._anomaly_active_checks = 0
        self._anomaly_healthy_streak = 0
        self._anomaly_streak = 0
        self._anomaly_backoff_rounds = 0
        self._dwm_auto_restart_done_in_low = False
        self._last_anomaly_sample_mono = 0.0
        self._next_anomaly_sample_mono = 0.0
        if self._intr_monitor is not None:
            self._intr_monitor.reset()
        if self._proc_cpu_monitor is not None:
            self._proc_cpu_monitor.reset()

    def _emit_low_power_anomaly_alert(
        self,
        now_mono: float,
        *,
        reason_label: str,
        intr_rate: Optional[float],
        intr_threshold: float,
        high_intr: bool,
        total_cpu_pct: Optional[float],
        cpu_threshold: float,
        high_cpu: bool,
        top_procs: List[Tuple[str, int, float, float]],
        cooldown_sec: float,
        auto_close_sec: int,
    ) -> None:
        reasons: List[str] = []
        if intr_rate is not None:
            tag = "偏高" if high_intr else "正常"
            reasons.append(f"硬件中断 {intr_rate:,.0f}/s（阈值 {intr_threshold:,.0f}/s，{tag}）")
        if total_cpu_pct is not None:
            tag = "偏高" if high_cpu else "正常"
            reasons.append(f"后台CPU合计 {total_cpu_pct:.1f}%单核（阈值 {cpu_threshold:.0f}%，{tag}）")

        holders_text = ""
        if top_procs:
            holders_text = "、".join(
                f"{nm}({pid}) {pct:.1f}%/{rss:.0f}MB"
                for nm, pid, pct, rss in top_procs
            )

        log_msg = (
            f"{INTERRUPT_ALERT_TAG} {reason_label}："
            + "；".join(reasons)
            + (f" | 高占用进程: {holders_text}" if holders_text else "")
            + "。若非正常后台扫描，建议择机重启系统清理驱动/内核残留。"
        )
        self._emit_status_safe(log_msg)

        if (now_mono - self._last_anomaly_alert_mono) < cooldown_sec:
            return
        self._last_anomaly_alert_mono = now_mono

        popup_lines = [
            f"{reason_label}：",
            "• " + "\n• ".join(reasons),
        ]
        if top_procs:
            popup_lines.append("高占用进程（Top 5）：")
            for nm, pid, pct, rss in top_procs:
                popup_lines.append(f"  - {nm} (PID {pid})：{pct:.1f}% 单核 / {rss:.0f} MB")
        popup_lines.append("\n建议：先排查以上高占用进程；若持续偏高，可择机重启系统清理内核/驱动残留。")
        sig = getattr(self, "interrupt_alert", None)
        if sig is not None and hasattr(sig, "emit"):
            try:
                sig.emit("低功耗异常告警（高后台占用/高中断）", "\n".join(popup_lines), auto_close_sec)
            except Exception:
                pass

    def _enter_anomaly_backoff(self, now_mono: float, cfg: Dict[str, Any]) -> None:
        max_rounds = max(0, int(cfg.get("interrupt_alert_max_backoff_rounds", 3)))
        if self._anomaly_backoff_rounds >= max_rounds:
            self._anomaly_state = "stopped"
            self._next_anomaly_sample_mono = 0.0
            return
        base_sec = max(60.0, float(cfg.get("interrupt_alert_backoff_sec", 900.0)))
        max_sec = max(base_sec, float(cfg.get("interrupt_alert_backoff_max_sec", 1800.0)))
        delay = min(max_sec, base_sec * (2 ** self._anomaly_backoff_rounds))
        self._anomaly_backoff_rounds += 1
        self._anomaly_state = "backoff"
        self._next_anomaly_sample_mono = now_mono + delay

    @staticmethod
    def _find_dwm_cpu_pct(top_procs: List[Tuple[str, int, float, float]]) -> Optional[float]:
        for nm, _pid, pct, _rss in top_procs:
            if str(nm or "").lower() == "dwm.exe":
                return float(pct)
        return None

    def _try_auto_restart_dwm(
        self,
        now_mono: float,
        cfg: Dict[str, Any],
        *,
        consecutive_need: int,
        top_procs: List[Tuple[str, int, float, float]],
    ) -> bool:
        """若 dwm.exe 自身异常空转且满足安全条件，触发一次自动重启并转入 verifying_dwm 复检。"""
        if not bool(cfg.get("dwm_auto_restart_enabled", True)):
            return False
        if self._dwm_auto_restart_done_in_low:
            return False
        # 绝不在活跃 RDP 会话下强杀 dwm.exe 闪屏
        if (
            self._display_eco is not None
            and hasattr(self._display_eco, "is_in_remote_session")
            and self._display_eco.is_in_remote_session()
        ):
            return False
        dwm_threshold = max(5.0, float(cfg.get("dwm_auto_restart_cpu_pct", 20.0)))
        dwm_pct = self._find_dwm_cpu_pct(top_procs)
        if dwm_pct is None or dwm_pct < dwm_threshold:
            return False
        try:
            avail = bool(self._dwm_task_available())
        except Exception:
            avail = False
        if not avail:
            return False

        self._dwm_auto_restart_done_in_low = True
        verify_delay = max(15.0, float(cfg.get("dwm_auto_restart_verify_delay_sec", 45.0)))
        self._begin_dwm_virtual_idle(now_mono, float(getattr(self, "_last_raw_idle_sec", 0.0)))
        try:
            ok, msg = self._dwm_restart_fn()
        except Exception as exc:
            ok, msg = False, str(exc)
        if not ok:
            self._clear_dwm_virtual_idle()
            self._emit_status_safe(f"⚠️ [低功耗自愈] 尝试自动重启 dwm.exe 失败: {msg}")
            return False

        self._anomaly_streak = 0
        self._anomaly_state = "verifying_dwm"
        self._next_anomaly_sample_mono = now_mono + verify_delay
        self._emit_status_safe(
            f"🛠️ [低功耗自愈] 检测到 dwm.exe 连续 {consecutive_need} 次异常高占（{dwm_pct:.1f}% 单核），"
            f"已自动重启 dwm.exe，将在 {int(verify_delay)}s 后复检是否恢复..."
        )
        return True

    def _notify_antigravity_low_power_ready(self, *, async_run: bool = True) -> bool:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return False
        try:
            from . import antigravity_autostart
            ctrl = antigravity_autostart.get_global_controller(on_log=self._emit_status_safe)
            return bool(ctrl.notify_low_power_ready(async_run=async_run))
        except Exception:
            return False

    def _begin_dwm_virtual_idle(self, now_mono: float, current_idle_sec: float) -> None:
        """启动 DWM 重启后的自适应单调闲置跟踪：吸收 OS idle 归零，真实键鼠移动仍瞬间唤醒。"""
        self._dwm_virtual_started_mono = float(now_mono)
        self._dwm_virtual_baseline_idle = max(float(current_idle_sec or 0.0), 60.0)
        self._dwm_virtual_last_os_idle = None
        self._dwm_restart_grace_until_mono = float(now_mono) + 20.0

    def _clear_dwm_virtual_idle(self) -> None:
        self._dwm_virtual_started_mono = None
        self._dwm_virtual_baseline_idle = 0.0
        self._dwm_virtual_last_os_idle = None
        self._dwm_restart_grace_until_mono = 0.0

    def _on_display_eco_dwm_restarted(self, now_mono: float) -> None:
        """ResetDGPU 完成后自动静默刷新 dwm.exe 的联动回调：开启单调闲置跟踪并避免 4 分钟后重复重启。"""
        self._dwm_auto_restart_done_in_low = True
        self._begin_dwm_virtual_idle(now_mono, float(getattr(self, "_last_raw_idle_sec", 0.0)))

    def _resolve_effective_idle(self, now_mono: float, raw_idle_sec: float, cfg: Dict[str, Any]) -> float:
        """结合切屏保护与 DWM 单调闲置跟踪计算有效闲置秒数（适配任意 idle_minutes 设置）。"""
        idle_sec = float(raw_idle_sec)
        self._last_raw_idle_sec = idle_sec
        if self._display_eco is not None and self._display_eco.is_in_switch_grace(now_mono):
            return max(idle_sec, 9999.0)
        started = self._dwm_virtual_started_mono
        if started is None:
            return idle_sec
        elapsed = now_mono - started
        if elapsed < 0.0:
            self._clear_dwm_virtual_idle()
            return idle_sec
        # 前 20s 吸收 DWM 自身重建桌面/光标导致的 OS idle 归零（实测曾出现在 +16s）
        if elapsed <= 20.0:
            return max(idle_sec, self._dwm_virtual_baseline_idle + elapsed)
        # 超过 20s 后：若 OS idle 已经自然跨过配置阈值，自动退役虚拟跟踪
        idle_min = max(0, int(cfg.get("idle_minutes", 10)))
        req_idle = 15.0 if idle_min == 0 else float(idle_min * 60)
        if idle_sec >= req_idle:
            self._clear_dwm_virtual_idle()
            return idle_sec
        last_os = self._dwm_virtual_last_os_idle
        if last_os is None:
            self._dwm_virtual_last_os_idle = idle_sec
            return max(idle_sec, self._dwm_virtual_baseline_idle + elapsed)
        # 若 OS idle 相比上一拍明显回落（用户真实动了键鼠），立即解除锁定返回真实 idle_sec 实现秒唤醒
        if idle_sec + 2.0 < last_os or idle_sec < 2.0:
            self._clear_dwm_virtual_idle()
            return idle_sec
        self._dwm_virtual_last_os_idle = idle_sec
        return max(idle_sec, self._dwm_virtual_baseline_idle + elapsed)

    def _check_low_power_anomaly(self, now_mono: float, cfg: Dict[str, Any]) -> None:
        """低功耗有限额监测状态机（active → verifying_dwm / 稳定即 stopped / 异常或超限 → 指数退避 backoff 复检 → stopped）。"""
        if not bool(cfg.get("interrupt_alert_enabled", True)):
            self._reset_low_power_anomaly_monitor()
            return
        if self._anomaly_state == "stopped":
            return
        if self._low_since_mono is None or (now_mono - self._low_since_mono) < 60.0:
            return
        if self._anomaly_state in ("backoff", "verifying_dwm"):
            if now_mono < self._next_anomaly_sample_mono:
                return
        elif self._last_anomaly_sample_mono > 0.0 and (now_mono - self._last_anomaly_sample_mono) < 60.0:
            return
        self._last_anomaly_sample_mono = now_mono

        try:
            intr_rate = self._interrupt_reader()
        except Exception:
            intr_rate = None
        try:
            proc_snap = self._proc_cpu_sampler()
        except Exception:
            proc_snap = None

        if intr_rate is None and proc_snap is None:
            return

        intr_threshold = max(1000.0, float(cfg.get("interrupt_alert_threshold", 5000)))
        cpu_threshold = max(10.0, float(cfg.get("cpu_alert_pct", 80.0)))
        consecutive_need = max(1, int(cfg.get("interrupt_alert_consecutive", 3)))
        stable_need = max(1, int(cfg.get("interrupt_alert_stable_checks", 3)))
        max_active_checks = max(consecutive_need, int(cfg.get("interrupt_alert_max_checks", 5)))
        cooldown_sec = max(60.0, float(cfg.get("interrupt_alert_cooldown_sec", 3600.0)))
        auto_close_sec = max(5, int(cfg.get("interrupt_alert_autoclose_sec", 15)))
        dwm_threshold = max(5.0, float(cfg.get("dwm_auto_restart_cpu_pct", 20.0)))

        total_cpu_pct = proc_snap[0] if proc_snap is not None else None
        top_procs = proc_snap[1] if proc_snap is not None else []
        high_intr = (intr_rate is not None and intr_rate > intr_threshold)
        high_cpu = (total_cpu_pct is not None and total_cpu_pct > cpu_threshold)
        is_anomaly = high_intr or high_cpu

        if self._anomaly_state == "verifying_dwm":
            dwm_pct = self._find_dwm_cpu_pct(top_procs)
            dwm_ok = (dwm_pct is None or dwm_pct < dwm_threshold)
            if not is_anomaly and dwm_ok:
                parts = [f"dwm {dwm_pct:.1f}% 单核" if dwm_pct is not None else "dwm 已退出Top5"]
                if intr_rate is not None:
                    parts.append(f"中断 {intr_rate:,.0f}/s")
                if total_cpu_pct is not None:
                    parts.append(f"后台CPU {total_cpu_pct:.1f}% 单核")
                self._emit_status_safe(
                    f"✅ [低功耗自愈] dwm.exe 重启后已恢复正常（{' / '.join(parts)}），不再告警并停止本轮监测"
                )
                self._anomaly_state = "stopped"
                self._anomaly_streak = 0
                self._anomaly_healthy_streak += 1
                self._next_anomaly_sample_mono = 0.0
                return
            self._emit_low_power_anomaly_alert(
                now_mono,
                reason_label="dwm.exe 自动重启复检后仍检测到异常",
                intr_rate=intr_rate,
                intr_threshold=intr_threshold,
                high_intr=high_intr,
                total_cpu_pct=total_cpu_pct,
                cpu_threshold=cpu_threshold,
                high_cpu=high_cpu,
                top_procs=top_procs,
                cooldown_sec=cooldown_sec,
                auto_close_sec=auto_close_sec,
            )
            self._enter_anomaly_backoff(now_mono, cfg)
            return

        if self._anomaly_state == "backoff":
            if not is_anomaly:
                # 延迟复检已恢复稳定，直接停止本轮低功耗监测（零后续开销）
                self._anomaly_state = "stopped"
                self._anomaly_streak = 0
                self._anomaly_healthy_streak += 1
                self._next_anomaly_sample_mono = 0.0
                return
            self._emit_low_power_anomaly_alert(
                now_mono,
                reason_label=f"低功耗延迟复检（第 {self._anomaly_backoff_rounds} 次）仍检测到异常",
                intr_rate=intr_rate,
                intr_threshold=intr_threshold,
                high_intr=high_intr,
                total_cpu_pct=total_cpu_pct,
                cpu_threshold=cpu_threshold,
                high_cpu=high_cpu,
                top_procs=top_procs,
                cooldown_sec=cooldown_sec,
                auto_close_sec=auto_close_sec,
            )
            self._enter_anomaly_backoff(now_mono, cfg)
            return

        # active 阶段：有限额采样，稳定立即停测，异常或达到限额转入长延迟复检
        self._anomaly_active_checks += 1
        if is_anomaly:
            self._anomaly_streak += 1
            self._anomaly_healthy_streak = 0
            if self._anomaly_streak >= consecutive_need:
                if self._try_auto_restart_dwm(
                    now_mono,
                    cfg,
                    consecutive_need=consecutive_need,
                    top_procs=top_procs,
                ):
                    return
                self._anomaly_streak = 0
                self._emit_low_power_anomaly_alert(
                    now_mono,
                    reason_label=f"低功耗模式下已连续 {consecutive_need} 次检测异常",
                    intr_rate=intr_rate,
                    intr_threshold=intr_threshold,
                    high_intr=high_intr,
                    total_cpu_pct=total_cpu_pct,
                    cpu_threshold=cpu_threshold,
                    high_cpu=high_cpu,
                    top_procs=top_procs,
                    cooldown_sec=cooldown_sec,
                    auto_close_sec=auto_close_sec,
                )
                self._enter_anomaly_backoff(now_mono, cfg)
                return
        else:
            self._anomaly_streak = 0
            self._anomaly_healthy_streak += 1
            if self._anomaly_healthy_streak >= stable_need:
                self._anomaly_state = "stopped"
                self._next_anomaly_sample_mono = 0.0
                return

        if self._anomaly_active_checks >= max_active_checks:
            self._enter_anomaly_backoff(now_mono, cfg)

    def stop(self):
        self._running = False
        self._stop_event.set()
        try:
            self.requestInterruption()
            self.wait(1500)
        except Exception:
            pass
        if self._intr_monitor is not None:
            self._intr_monitor.close()
        # 必须等待后台线程彻底退出后再还原常规计划，杜绝与 tick() 竞态导致退出后停留在低功耗计划
        if self.cfg.get("enabled") and self.cfg.get("restore_normal_on_exit", True):
            self._restore_normal()
        if (self.cfg.get("restore_normal_on_exit", True)
                and self.cfg.get("display_eco_auto_restore", True)
                and self._display_eco is not None
                and self._display_eco.is_auto_switched_to_internal()):
            try:
                self._display_eco.restore_dual_screen()
            except Exception:
                pass
        if self._process_eco is not None and self._process_eco.is_active():
            try:
                self._process_eco.restore_all(reason="exit")
            except Exception:
                pass
        if self._process_suspend is not None and self._process_suspend.is_active():
            try:
                self._process_suspend.resume_all(reason="exit")
            except Exception:
                pass
        if (self._legion_thermal is not None
                and self.cfg.get("legion_fnq_enabled", False)
                and self.cfg.get("restore_normal_on_exit", True)
                and self._legion_thermal.last_mode == 1):
            try:
                self._legion_thermal.request_mode(2, reason="退出管理器还原", force=True, sync=True)
            except Exception:
                pass

    def _restore_normal(self):
        n = (self.cfg.get("normal_guid") or "").lower()
        cur = (self._get_active() or "").lower()
        managed = _managed_plan_guids(self.cfg)
        if n and cur and cur != n and cur in managed:
            if self._set_active(n):
                self._emit_runtime_state("normal", n, "restore_on_exit", "")

    def tick(self, now: Optional[datetime.datetime] = None) -> Optional[str]:
        """单次检测，返回执行的切换('normal'/'low')或 None，便于测试"""
        cfg = self.cfg
        if not cfg.get("enabled"):
            return None
        normal = (cfg.get("normal_guid") or "").lower()
        low = (cfg.get("low_guid") or "").lower()
        if not normal or not low:
            return None
        cur = (self._get_active() or "").lower()
        managed = _managed_plan_guids(cfg)
        ignore_ext = bool(cfg.get("ignore_external_plan_switch", True))
        if not ignore_ext and cur not in managed:  # 用户显式关闭强制接管且手动选了其他计划，不干预
            return None
        cur_dt = now or datetime.datetime.now()
        now_mono = time.monotonic()
        idle_sec = self._resolve_effective_idle(now_mono, float(self._get_idle()), cfg)
        target, want, rule_name = _pmb.decide_power_plan_target(cur_dt, cfg, idle_sec)
        want = (want or (normal if target == "normal" else low)).lower()
        if target == "low":
            build_proc = None
            try:
                build_proc = self._detect_build_proc()
            except Exception:
                build_proc = None
            if build_proc:
                target = "normal"
                want = normal
                rule_name = f"编译打包防降频:{build_proc}"
                self._build_guard_last_seen_mono = now_mono
                self._build_guard_last_proc = str(build_proc)
                if not self._build_guard_active:
                    self._build_guard_active = True
                    self._emit_status_safe(
                        f"🛠️ [编译守卫] 检测到活跃的打包/编译进程 ({build_proc})，保持高性能模式直至构建完成"
                    )
            elif (
                self._build_guard_active
                and self._build_guard_last_seen_mono is not None
                and (now_mono - self._build_guard_last_seen_mono) < self._build_guard_cooldown_sec
            ):
                remain = max(1, int(round(self._build_guard_cooldown_sec - (now_mono - self._build_guard_last_seen_mono))))
                target = "normal"
                want = normal
                rule_name = f"编译打包防降频冷却:{remain}s"
            elif self._build_guard_active:
                self._build_guard_active = False
                self._build_guard_last_seen_mono = None
                self._build_guard_last_proc = ""
                self._emit_status_safe("✅ [编译守卫] 打包/编译进程已结束（冷却确认完成），恢复自动节能策略")
        elif self._build_guard_active:
            self._build_guard_active = False
            self._build_guard_last_seen_mono = None
            self._build_guard_last_proc = ""
            self._emit_status_safe("✅ [编译守卫] 打包/编译进程已结束，恢复自动节能策略")
        self._last_rule_name = rule_name or ""

        switched = None
        if cur != want and self._set_active(want):
            self._emit_runtime_state(target, want, "switch", self._last_rule_name)
            switched = target
            # 拯救者等机型在编译守卫切换 Fn+Q/电源计划时可能触发硬件 OSD 误亮屏；
            # 若键鼠确实空闲（>= 30s），延迟 1.5s 自动复关显示器背光。
            if self._build_guard_active and target == "normal":
                def _re_blank_if_idle():
                    try:
                        time.sleep(1.5)
                        if os.name != "nt":
                            return
                        import ctypes

                        class _LASTINPUTINFO(ctypes.Structure):
                            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

                        lii = _LASTINPUTINFO()
                        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
                        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
                            tick = ctypes.windll.kernel32.GetTickCount()
                            idle_sec = ((tick - lii.dwTime) & 0xFFFFFFFF) / 1000.0
                            if idle_sec >= 30.0:
                                from .display_eco_controller import turn_off_monitor
                                if turn_off_monitor():
                                    self._emit_status_safe(
                                        f"🌑 [编译守卫] 检测到键鼠空闲 ({int(idle_sec)}s)，已自动复关屏幕背光防 Fn+Q 误亮屏"
                                    )
                    except Exception:
                        pass

                threading.Thread(
                    target=_re_blank_if_idle,
                    name="BuildGuardReBlankScreen",
                    daemon=True,
                ).start()
        else:
            self._emit_runtime_state(target, cur, "steady", self._last_rule_name)

        # 双屏节能与独显释放联动（全异步，绝不阻塞 tick 主循环）
        if self._display_eco is not None:
            if target == "low":
                if self._low_since_mono is None:
                    self._low_since_mono = now_mono
                if bool(cfg.get("display_eco_enabled", False)):
                    delay_sec = max(0, int(cfg.get("display_eco_delay_minutes", 2))) * 60.0
                    in_rdp_active = (
                        hasattr(self._display_eco, "is_in_remote_session")
                        and self._display_eco.is_in_remote_session()
                    )
                    is_local = (
                        self._display_eco.is_local_active_session()
                        if hasattr(self._display_eco, "is_local_active_session")
                        else not in_rdp_active
                    )
                    already_switched = self._display_eco.is_auto_switched_to_internal()
                    # 仅内屏态与双屏态共用同一套检测释放流程：不再因 auto_switched_to_internal 标记
                    # （可能残留自上次会话/升级重启前）而整体跳过；每个低功耗周期仅尝试一次由 _eco_attempted_in_low 保证。
                    should_enter = (
                        (not in_rdp_active)
                        and (not self._eco_attempted_in_low)
                    )
                    if ((now_mono - self._low_since_mono) >= delay_sec
                            and should_enter
                            and self._display_eco.can_auto_switch(now_mono)):
                        self._eco_attempted_in_low = True
                        cfg_snap = dict(cfg)

                        def _enter_and_notify(_cfg=cfg_snap):
                            try:
                                self._display_eco.enter_internal_eco(_cfg, manual=False)
                            finally:
                                ag_triggered = self._notify_antigravity_low_power_ready(async_run=False)
                                if (
                                    ag_triggered
                                    and self._display_eco.is_auto_switched_to_internal()
                                    and not self._display_eco._cancel_eco_event.is_set()
                                ):
                                    self._display_eco._maybe_turn_off_monitor(_cfg, manual=False)

                        self._start_display_eco_async(
                            _enter_and_notify,
                            "DisplayEcoAutoEnter",
                        )
                    elif (
                        (self._display_eco_thread is None or not self._display_eco_thread.is_alive())
                        and ((is_local and already_switched) or (in_rdp_active and self._eco_attempted_in_low))
                    ):
                        self._notify_antigravity_low_power_ready()
                else:
                    self._notify_antigravity_low_power_ready()
            else:
                self._low_since_mono = None
                self._eco_attempted_in_low = False
                if (
                    not self._build_guard_active
                    and not str(self._last_rule_name or "").startswith("编译打包防降频")
                    and bool(cfg.get("display_eco_auto_restore", True))
                    and self._display_eco.is_auto_switched_to_internal()
                    and not self._display_eco.is_in_switch_grace(now_mono)
                ):
                    is_local = (
                        self._display_eco.is_local_active_session()
                        if hasattr(self._display_eco, "is_local_active_session")
                        else not (
                            hasattr(self._display_eco, "is_in_remote_session")
                            and self._display_eco.is_in_remote_session()
                        )
                    )
                    is_locked = (
                        hasattr(self._display_eco, "is_workstation_locked")
                        and self._display_eco.is_workstation_locked()
                    )
                    if is_local and not is_locked:
                        # 真实本地唤醒：立即置位取消事件，打断正在进行的 ResetDGPU / DWM / Explorer 节能等待
                        cancel_ev = getattr(self._display_eco, "_cancel_eco_event", None)
                        if cancel_ev is not None:
                            cancel_ev.set()
                        self._start_display_eco_async(
                            lambda: self._display_eco.restore_dual_screen(force=False),
                            "DisplayEcoAutoRestore",
                        )
                    elif not getattr(self._display_eco, "_rdp_restore_deferred_logged", False):
                        self._start_display_eco_async(
                            lambda: self._display_eco.restore_dual_screen(force=False),
                            "DisplayEcoAutoRestore",
                        )

        # 全局进程 EcoQoS 联动（进入节能降优先级+打破1ms时钟锁，唤醒/关闭自动还原）
        if self._process_eco is not None:
            proc_eco_on = bool(cfg.get("process_eco_enabled", True))
            excludes = cfg.get("process_eco_exclude_names", "")
            use_builtin_excludes = bool(cfg.get("process_eco_use_builtin_excludes", True))
            if target == "low" and proc_eco_on:
                if not self._process_eco.is_active():
                    self._process_eco.enter_eco_mode(
                        exclude_names=excludes,
                        use_builtin_excludes=use_builtin_excludes,
                    )
                    self._last_proc_eco_sweep_mono = now_mono
                elif (now_mono - self._last_proc_eco_sweep_mono) >= 60.0:
                    self._process_eco.sweep_new_processes(
                        exclude_names=excludes,
                        use_builtin_excludes=use_builtin_excludes,
                    )
                    self._last_proc_eco_sweep_mono = now_mono
            elif self._process_eco.is_active() or (
                hasattr(self._process_eco, "tracked_count") and self._process_eco.tracked_count() > 0
            ):
                self._process_eco.restore_all(reason="wake")

        # 可选闭源行情软件低功耗挂起 / 唤醒毫秒级恢复（严格白名单，默认关闭，严禁挂起下单进程）
        if self._process_suspend is not None:
            susp_on = bool(cfg.get("process_suspend_enabled", False))
            susp_names = cfg.get("process_suspend_names", "")
            susp_delay = max(15.0, float(cfg.get("process_suspend_delay_sec", 60.0)))
            if (
                target == "low"
                and susp_on
                and self._low_since_mono is not None
                and (now_mono - self._low_since_mono) >= susp_delay
            ):
                if not self._process_suspend.is_active():
                    self._process_suspend.enter_suspend_mode(susp_names)
                    self._last_proc_suspend_sweep_mono = now_mono
                elif (now_mono - self._last_proc_suspend_sweep_mono) >= 60.0:
                    self._process_suspend.sweep_and_sync(susp_names)
                    self._last_proc_suspend_sweep_mono = now_mono
            elif self._process_suspend.is_active():
                self._process_suspend.resume_all(reason="wake")

        # 拯救者 Fn+Q 硬件热模式联动（低功耗->安静蓝灯1，常规->均衡白灯2，单飞异步绝不阻塞 tick）
        if self._legion_thermal is not None and bool(cfg.get("legion_fnq_enabled", False)):
            want_fnq = 1 if target == "low" else 2
            fnq_reason = self._last_rule_name or ("低功耗闲置" if target == "low" else "常规操盘")
            self._legion_thermal.request_mode(want_fnq, reason=fnq_reason)

        # 低功耗下轻量中断率与高占用后台进程监测（仅告警不强清驱动）
        if target == "low":
            self._check_low_power_anomaly(now_mono, cfg)
        else:
            self._reset_low_power_anomaly_monitor()

        return switched

    def run(self):
        last_err_msg = ""
        last_err_ts = 0.0
        while self._running and not self.isInterruptionRequested():
            try:
                r = self.tick()
                if r:
                    rn = f"（{self._last_rule_name}）" if self._last_rule_name else ""
                    self.status_msg.emit("⚡ 已切换到" + ("常规计划" if r == "normal" else "低功耗闲置计划") + rn)
            except Exception as e:
                err_msg = f"电源计划自动切换异常: {e}"
                now_mono = time.monotonic()
                if err_msg != last_err_msg or (now_mono - last_err_ts) >= 60.0:
                    last_err_msg = err_msg
                    last_err_ts = now_mono
                    self.status_msg.emit(err_msg)
            interval = max(2, int(self.cfg.get("check_interval_sec", 5)))
            if self._stop_event.wait(interval):
                break


# ==============================================================================
# UI
# ==============================================================================
if _HAS_QT:
    from PyQt6.QtCore import QEvent, QObject, QRect, QTimer

    def _dialog_geometry_path() -> Path:
        return PowerPlanStore.data_dir() / "power_plan_dialog_geometry.json"

    def _clamp_rect_to_screens(x: int, y: int, w: int, h: int) -> Tuple[int, int, int, int]:
        app = QApplication.instance()
        if app is None:
            return x, y, w, h
        screens = app.screens()
        if not screens:
            return x, y, w, h
        target = QRect(int(x), int(y), max(200, int(w)), max(150, int(h)))
        for s in screens:
            avail = s.availableGeometry()
            if avail.intersects(target):
                nw = min(target.width(), max(200, avail.width()))
                nh = min(target.height(), max(150, avail.height()))
                nx = max(avail.left(), min(target.left(), avail.right() - nw + 1))
                ny = max(avail.top(), min(target.top(), avail.bottom() - nh + 1))
                return nx, ny, nw, nh
        avail = app.primaryScreen().availableGeometry() if app.primaryScreen() else screens[0].availableGeometry()
        nw = min(target.width(), max(200, avail.width() - 40))
        nh = min(target.height(), max(150, avail.height() - 60))
        nx = avail.left() + max(0, (avail.width() - nw) // 2)
        ny = avail.top() + max(0, (avail.height() - nh) // 2)
        return nx, ny, nw, nh

    class _StandaloneDialogGeometryPersistence(QObject):
        """独立 JSON 兜底的对话框几何持久化（按主机名隔离，防抖 400ms + 退出即时落盘）。"""

        def __init__(self, dialog, window_name: str, path: Optional[Path] = None):
            super().__init__(dialog)
            self._dialog = dialog
            self._window_name = window_name
            self._path = Path(path) if path is not None else _dialog_geometry_path()
            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.setInterval(400)
            self._timer.timeout.connect(self.save)
            dialog.installEventFilter(self)
            dialog.finished.connect(lambda _r: self.save())

        def eventFilter(self, watched, event):
            if watched is self._dialog and event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
                self._timer.start()
            return False

        def save(self):
            self._timer.stop()
            try:
                if self._dialog.isMinimized() or self._dialog.isMaximized():
                    return
                geo = self._dialog.geometry()
                if geo.width() < 200 or geo.height() < 150:
                    return
                host = socket.gethostname()
                full: Dict[str, Any] = {"machines": {}}
                if self._path.exists():
                    try:
                        loaded = json.loads(self._path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("machines"), dict):
                            full = loaded
                    except Exception:
                        pass
                full["machines"].setdefault(host, {})[self._window_name] = {
                    "x": int(geo.x()),
                    "y": int(geo.y()),
                    "w": int(geo.width()),
                    "h": int(geo.height()),
                }
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(self._path.suffix + f".tmp.{os.getpid()}")
                tmp.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, self._path)
            except Exception:
                pass

    def _attach_dialog_geometry(dialog, window_name: str, default_w: int, default_h: int):
        """统一接入对话框大小/位置持久化：优先复用宿主 bridge_dialog_geometry，否则走独立 JSON 兜底。"""
        app = QApplication.instance()
        w, h = int(default_w), int(default_h)
        if app is not None and app.primaryScreen() is not None:
            avail = app.primaryScreen().availableGeometry()
            w = min(w, max(400, avail.width() - 40))
            h = min(h, max(300, avail.height() - 60))

        parent = dialog.parentWidget()
        if (parent is not None
                and callable(getattr(parent, "load_window_position_qt", None))
                and callable(getattr(parent, "save_window_position_qt_visual", None))):
            try:
                from .bridge_dialog_geometry import configure_bridge_dialog_geometry
                configure_bridge_dialog_geometry(dialog, window_name, w, h)
                geo = dialog.geometry()
                nx, ny, nw, nh = _clamp_rect_to_screens(geo.x(), geo.y(), geo.width(), geo.height())
                if (nx, ny, nw, nh) != (geo.x(), geo.y(), geo.width(), geo.height()):
                    dialog.setGeometry(nx, ny, nw, nh)
                dialog._ppm_geom_saver = dialog._bridge_geometry_persistence
                return
            except Exception:
                pass

        dialog.resize(w, h)
        gp = _dialog_geometry_path()
        try:
            if gp.exists():
                raw = json.loads(gp.read_text(encoding="utf-8"))
                saved = raw.get("machines", {}).get(socket.gethostname(), {}).get(window_name)
                if isinstance(saved, dict) and int(saved.get("w", 0)) >= 200 and int(saved.get("h", 0)) >= 150:
                    nx, ny, nw, nh = _clamp_rect_to_screens(
                        int(saved.get("x", 0)), int(saved.get("y", 0)),
                        int(saved["w"]), int(saved["h"]),
                    )
                    dialog.setGeometry(nx, ny, nw, nh)
        except Exception:
            pass
        dialog._ppm_geom_saver = _StandaloneDialogGeometryPersistence(dialog, window_name, gp)

    class _PowerTaskWorker(QThread):
        """将耗时 powercfg/UAC 备份与还原卸载到后台线程，避免阻塞 Qt 主线程"""
        finished_result = pyqtSignal(object)

        def __init__(self, fn: Callable[[], Any], parent=None):
            super().__init__(parent)
            self._fn = fn

        def run(self):
            try:
                res = self._fn()
            except Exception as exc:
                res = ("error", str(exc))
            self.finished_result.emit(res)

    class _ScheduleRuleDialog(QDialog):
        """单条电源计划时段策略编辑弹窗"""

        def __init__(self, rule: Dict[str, Any], plans: List[Dict[str, Any]], parent=None):
            super().__init__(parent)
            self._rule = _pmb.normalize_rule(rule)
            self._plans = list(plans or [])
            self.setWindowTitle("编辑时段策略")
            self.setMinimumWidth(460)
            self.setStyleSheet(
                "QDialog{background:#0f172a;color:#e2e8f0;}QLabel,QCheckBox{color:#e2e8f0;}"
                "QPushButton{background:#1e40af;color:white;padding:5px 12px;border-radius:4px;}"
                "QLineEdit,QComboBox,QSpinBox,QTimeEdit{background:#1e293b;color:#e2e8f0;border:1px solid #334155;padding:3px;}"
            )
            self._build()
            self._load()

        def _build(self):
            lay = QVBoxLayout(self)
            gl = QGridLayout()

            gl.addWidget(QLabel("策略名称"), 0, 0)
            self.edt_name = QLineEdit()
            gl.addWidget(self.edt_name, 0, 1, 1, 3)

            gl.addWidget(QLabel("目标模式"), 1, 0)
            self.cbo_mode = QComboBox()
            self.cbo_mode.addItem("🚀 常规 / 高性能", _pmb.SCHEDULE_MODE_NORMAL)
            self.cbo_mode.addItem("🌿 低功耗 / 节能", _pmb.SCHEDULE_MODE_LOW)
            self.cbo_mode.currentIndexChanged.connect(self._update_mode_fields)
            gl.addWidget(self.cbo_mode, 1, 1, 1, 3)

            self.chk_all_day = QCheckBox("全天生效 (00:00 - 24:00)")
            self.chk_all_day.toggled.connect(self._update_time_fields)
            gl.addWidget(self.chk_all_day, 2, 1, 1, 3)

            gl.addWidget(QLabel("时间范围"), 3, 0)
            self.t_start = QTimeEdit()
            self.t_start.setDisplayFormat("HH:mm")
            self.t_end = QTimeEdit()
            self.t_end.setDisplayFormat("HH:mm")
            gl.addWidget(self.t_start, 3, 1)
            gl.addWidget(QLabel("至"), 3, 2, Qt.AlignmentFlag.AlignCenter)
            gl.addWidget(self.t_end, 3, 3)

            gl.addWidget(QLabel("生效星期"), 4, 0)
            dh = QHBoxLayout()
            self.chk_days = []
            for n in "一二三四五六日":
                c = QCheckBox(n)
                self.chk_days.append(c)
                dh.addWidget(c)
            gl.addLayout(dh, 4, 1, 1, 3)

            self.chk_skip_holidays = QCheckBox("跳过法定节假日(按 A 股交易日历，仅工作日生效)")
            gl.addWidget(self.chk_skip_holidays, 5, 0, 1, 4)

            self.lbl_idle = QLabel("闲置分钟(-1=沿用默认,0=停手15秒)")
            self.spn_idle = QSpinBox()
            self.spn_idle.setRange(-1, 600)
            gl.addWidget(self.lbl_idle, 6, 0, 1, 2)
            gl.addWidget(self.spn_idle, 6, 2, 1, 2)

            self.chk_respect_input = QCheckBox("有键鼠操作时切回常规计划（取消勾选则本时段强制低功耗）")
            gl.addWidget(self.chk_respect_input, 7, 0, 1, 4)

            gl.addWidget(QLabel("专用计划(可选)"), 8, 0)
            self.cbo_plan = QComboBox()
            self.cbo_plan.addItem("（使用主面板常规/低功耗计划）", "")
            for p in self._plans:
                self.cbo_plan.addItem(p["name"], p["guid"])
            gl.addWidget(self.cbo_plan, 8, 1, 1, 3)

            lay.addLayout(gl)

            hb = QHBoxLayout()
            hb.addStretch(1)
            b_ok = QPushButton("确定")
            b_ok.setStyleSheet("background:#16a34a;")
            b_ok.clicked.connect(self._accept)
            b_cancel = QPushButton("取消")
            b_cancel.clicked.connect(self.reject)
            hb.addWidget(b_ok)
            hb.addWidget(b_cancel)
            lay.addLayout(hb)

        def _load(self):
            r = self._rule
            self.edt_name.setText(r.get("name", ""))
            idx = self.cbo_mode.findData(r.get("mode", _pmb.SCHEDULE_MODE_NORMAL))
            self.cbo_mode.setCurrentIndex(max(0, idx))
            s = r.get("start", "08:00")
            e = r.get("end", "15:30")
            is_all_day = (s == e) or (s == "00:00" and e == "24:00")
            self.chk_all_day.setChecked(is_all_day)
            sh, sm = _parse_hhmm(s, (8, 0))
            eh, em = _parse_hhmm(e, (15, 30))
            self.t_start.setTime(QTime(0 if sh == 24 else sh, sm))
            self.t_end.setTime(QTime(0 if eh == 24 else eh, em))
            days = set(r.get("days", [0, 1, 2, 3, 4]))
            for i, c in enumerate(self.chk_days):
                c.setChecked(i in days)
            self.chk_skip_holidays.setChecked(bool(r.get("skip_holidays", False)))
            self.spn_idle.setValue(int(r.get("idle_minutes", -1)))
            self.chk_respect_input.setChecked(bool(r.get("respect_input", True)))
            pg = str(r.get("plan_guid") or "").lower()
            pidx = self.cbo_plan.findData(pg)
            self.cbo_plan.setCurrentIndex(pidx if pidx >= 0 else 0)
            self._update_time_fields()
            self._update_mode_fields()

        def _update_time_fields(self):
            en = not self.chk_all_day.isChecked()
            self.t_start.setEnabled(en)
            self.t_end.setEnabled(en)

        def _update_mode_fields(self):
            is_low = self.cbo_mode.currentData() == _pmb.SCHEDULE_MODE_LOW
            self.lbl_idle.setEnabled(is_low)
            self.spn_idle.setEnabled(is_low)
            self.chk_respect_input.setEnabled(is_low)

        def _accept(self):
            days = [i for i, c in enumerate(self.chk_days) if c.isChecked()]
            if not days:
                QMessageBox.warning(self, "时段策略", "请至少选择一天生效星期")
                return
            self.accept()

        def get_rule(self) -> Dict[str, Any]:
            if self.chk_all_day.isChecked():
                s, e = "00:00", "00:00"
            else:
                s = self.t_start.time().toString("HH:mm")
                e = self.t_end.time().toString("HH:mm")
            return _pmb.normalize_rule({
                "id": self._rule.get("id", ""),
                "name": self.edt_name.text().strip() or "自定义策略",
                "enabled": self._rule.get("enabled", True),
                "mode": self.cbo_mode.currentData(),
                "start": s,
                "end": e,
                "days": [i for i, c in enumerate(self.chk_days) if c.isChecked()],
                "skip_holidays": self.chk_skip_holidays.isChecked(),
                "idle_minutes": self.spn_idle.value(),
                "respect_input": self.chk_respect_input.isChecked(),
                "plan_guid": str(self.cbo_plan.currentData() or "").lower(),
            })

    class _TableHeightDragHandle(QFrame):
        """策略表底部可拖拽高度调节条（支持上下拖动缩放并自动持久化，双击自动贴合内容）。"""

        height_changed = pyqtSignal(int)
        drag_finished = pyqtSignal(int)
        double_clicked = pyqtSignal()

        def __init__(self, target: QWidget, *, min_h: int = 80, max_h: int = 560, parent=None):
            super().__init__(parent)
            self._target = target
            self._min_h = int(min_h)
            self._max_h = int(max_h)
            self._dragging = False
            self._start_y = 0.0
            self._start_h = 0
            self.setFixedHeight(8)
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            self.setToolTip("上下拖拽调整策略表高度（松开自动保存；双击贴合当前行数）")
            self.setStyleSheet(
                "QFrame{background:#1e293b;border:1px solid #334155;border-radius:3px;}"
                "QFrame:hover{background:#3b82f6;border-color:#60a5fa;}"
            )

        def mousePressEvent(self, event):
            if event.button() == Qt.MouseButton.LeftButton:
                self._dragging = True
                self._start_y = float(event.globalPosition().y())
                self._start_h = int(self._target.height())
                event.accept()
                return
            super().mousePressEvent(event)

        def mouseMoveEvent(self, event):
            if self._dragging:
                dy = float(event.globalPosition().y()) - self._start_y
                new_h = max(self._min_h, min(self._max_h, int(round(self._start_h + dy))))
                if new_h != self._target.height():
                    self._target.setFixedHeight(new_h)
                    self.height_changed.emit(new_h)
                event.accept()
                return
            super().mouseMoveEvent(event)

        def mouseReleaseEvent(self, event):
            if self._dragging and event.button() == Qt.MouseButton.LeftButton:
                self._dragging = False
                self.drag_finished.emit(int(self._target.height()))
                event.accept()
                return
            super().mouseReleaseEvent(event)

        def mouseDoubleClickEvent(self, event):
            if event.button() == Qt.MouseButton.LeftButton:
                self.double_clicked.emit()
                event.accept()
                return
            super().mouseDoubleClickEvent(event)

    class PowerPlanDialog(QDialog):
        _instance = None

        @classmethod
        def get_instance(cls, worker, parent=None):
            inst = cls._instance
            try:
                if inst is not None:
                    inst.isVisible()
            except RuntimeError:
                inst = None
            if inst is None:
                inst = cls(worker, parent)
                cls._instance = inst
            else:
                inst.worker = worker
                inst.cfg = PowerPlanStore.load()
                inst._refresh_all()
            return inst

        def __init__(self, worker: PowerPlanWorker, parent=None):
            super().__init__(parent)
            self.worker = worker
            self.cfg = PowerPlanStore.load()
            self._bg_task: Optional[_PowerTaskWorker] = None
            self.setWindowTitle("⚡ 电源计划备份与自动切换")
            self.setMinimumSize(680, 420)
            self.resize(840, 680)
            self._schedules: List[Dict[str, Any]] = []
            self._plans_cache: List[Dict[str, Any]] = []
            self._updating_schedule_tbl = False
            self._schedule_tbl_height = 122
            self.setStyleSheet(
                "QDialog{background:#0f172a;color:#e2e8f0;}QLabel,QCheckBox{color:#e2e8f0;}"
                "QGroupBox{color:#93c5fd;border:1px solid #334155;margin-top:8px;padding-top:10px;}"
                "QPushButton{background:#1e40af;color:white;padding:5px 10px;border-radius:4px;}"
                "QLineEdit{background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:3px;padding:3px 6px;}"
                "QListWidget,QPlainTextEdit,QComboBox,QSpinBox,QTimeEdit,QTableWidget{background:#1e293b;color:#e2e8f0;gridline-color:#334155;}"
                "QHeaderView::section{background:#334155;color:#e2e8f0;padding:3px;border:none;}"
                "QScrollArea{background:#0f172a;border:none;}"
                "QScrollBar:vertical{background:#0f172a;width:10px;margin:0;}"
                "QScrollBar::handle:vertical{background:#334155;border-radius:4px;min-height:24px;}"
                "QScrollBar::handle:vertical:hover{background:#60a5fa;}"
                "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
                "QScrollBar:horizontal{background:#0f172a;height:10px;margin:0;}"
                "QScrollBar::handle:horizontal{background:#334155;border-radius:4px;min-width:24px;}"
                "QScrollBar::handle:horizontal:hover{background:#60a5fa;}"
                "QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal{width:0;}"
            )
            self._build()
            self._refresh_all()
            _attach_dialog_geometry(self, "PowerPlanDialog", 840, 680)
            self._load_splitter_sizes()

        def _load_splitter_sizes(self):
            try:
                gp = _dialog_geometry_path()
                if not gp.exists():
                    return
                raw = json.loads(gp.read_text(encoding="utf-8"))
                node = raw.get("machines", {}).get(socket.gethostname(), {})
                sizes = node.get("PowerPlanDialog_splitter")
                if (isinstance(sizes, list) and len(sizes) == 2
                        and all(isinstance(v, (int, float)) and v >= 60 for v in sizes)):
                    self.splitter.setSizes([int(sizes[0]), int(sizes[1])])
                tbl_h = node.get("PowerPlanDialog_schedule_table_height")
                if isinstance(tbl_h, (int, float)) and 80 <= int(tbl_h) <= 560:
                    self._apply_schedule_table_height(int(tbl_h), persist=False)
            except Exception:
                pass

        def _apply_schedule_table_height(self, height: int, *, persist: bool = False):
            h = max(80, min(560, int(height)))
            self._schedule_tbl_height = h
            self.tbl_schedules.setFixedHeight(h)
            if persist:
                self._save_splitter_sizes()

        def _autofit_schedule_table_height(self):
            hdr_h = max(26, int(self.tbl_schedules.horizontalHeader().height() or 28))
            row_h = max(24, int(self.tbl_schedules.verticalHeader().defaultSectionSize() or 28))
            rows = max(1, int(self.tbl_schedules.rowCount()))
            target_h = max(80, min(560, hdr_h + rows * row_h + 8))
            self._apply_schedule_table_height(target_h, persist=True)

        def _save_splitter_sizes(self):
            t = getattr(self, "_splitter_save_timer", None)
            if t is not None:
                t.stop()
            try:
                gp = _dialog_geometry_path()
                host = socket.gethostname()
                full: Dict[str, Any] = {"machines": {}}
                if gp.exists():
                    try:
                        loaded = json.loads(gp.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("machines"), dict):
                            full = loaded
                    except Exception:
                        pass
                node = full["machines"].setdefault(host, {})
                sizes = [int(v) for v in self.splitter.sizes()]
                if len(sizes) == 2 and all(v >= 60 for v in sizes):
                    node["PowerPlanDialog_splitter"] = sizes
                tbl_h = int(getattr(self, "_schedule_tbl_height", 0) or 0)
                if 80 <= tbl_h <= 560:
                    node["PowerPlanDialog_schedule_table_height"] = tbl_h
                gp.parent.mkdir(parents=True, exist_ok=True)
                tmp = gp.with_suffix(gp.suffix + f".tmp.{os.getpid()}")
                tmp.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, gp)
            except Exception:
                pass

        def closeEvent(self, event):
            self._save_splitter_sizes()
            saver = getattr(self, "_ppm_geom_saver", None)
            if saver is not None:
                try:
                    saver.save()
                except Exception:
                    pass
            super().closeEvent(event)

        def _build(self):
            outer = QVBoxLayout(self)
            outer.setContentsMargins(12, 10, 12, 10)
            outer.setSpacing(8)

            info = QLabel()
            self.lbl_info = info
            outer.addWidget(info)

            self.tabs = QTabWidget(self)
            self.tabs.setStyleSheet(
                "QTabWidget::pane{border:1px solid #334155;background:#0f172a;}"
                "QTabBar::tab{background:#1e293b;color:#cbd5e1;padding:5px 14px;border-top-left-radius:4px;border-top-right-radius:4px;}"
                "QTabBar::tab:selected{background:#1e40af;color:white;font-weight:bold;}"
            )
            self.splitter = QSplitter(Qt.Orientation.Vertical, self)
            self.splitter.setChildrenCollapsible(False)
            self.splitter.setHandleWidth(6)
            self.splitter.setStyleSheet(
                "QSplitter::handle{background:#334155;border-radius:2px;margin:1px 0;}"
                "QSplitter::handle:hover{background:#60a5fa;}"
            )
            self._splitter_save_timer = QTimer(self)
            self._splitter_save_timer.setSingleShot(True)
            self._splitter_save_timer.setInterval(400)
            self._splitter_save_timer.timeout.connect(self._save_splitter_sizes)
            self.splitter.splitterMoved.connect(lambda _pos, _idx: self._splitter_save_timer.start())
            self.tabs.setMinimumHeight(180)
            self.splitter.addWidget(self.tabs)
            outer.addWidget(self.splitter, 1)

            # Tab 1: 高频日常设置（小屏/矮窗口自适应滚动条，绝不挤压裁剪）
            self.scroll_main = QScrollArea()
            self.scroll_main.setWidgetResizable(True)
            self.scroll_main.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll_main.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.scroll_main.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            tab_main = QWidget()
            tab_main.setStyleSheet("QWidget#PowerTabMain{background:#0f172a;}")
            tab_main.setObjectName("PowerTabMain")
            lay_main = QVBoxLayout(tab_main)
            lay_main.setContentsMargins(10, 10, 10, 10)
            lay_main.setSpacing(10)

            g3 = QGroupBox("③ 自动切换（多策略时段，自上而下优先匹配）")
            gl = QGridLayout(g3)
            gl.setContentsMargins(10, 10, 10, 10)
            gl.setVerticalSpacing(8)
            gl.setHorizontalSpacing(10)
            self.chk_enabled = QCheckBox("启用后台自动切换")
            self.chk_enabled.toggled.connect(self._sync_auto_toggle_btn)
            gl.addWidget(self.chk_enabled, 0, 0, 1, 2)
            self.lbl_sched_preview = QLabel("")
            self.lbl_sched_preview.setStyleSheet("color:#4ade80;font-weight:bold;")
            gl.addWidget(self.lbl_sched_preview, 0, 2, 1, 2, Qt.AlignmentFlag.AlignRight)

            gl.addWidget(QLabel("常规计划"), 1, 0)
            self.cbo_normal = QComboBox()
            gl.addWidget(self.cbo_normal, 1, 1)
            gl.addWidget(QLabel("低功耗计划"), 1, 2)
            self.cbo_low = QComboBox()
            gl.addWidget(self.cbo_low, 1, 3)

            # 多策略表格（默认紧凑贴合 3 行；底部可拖拽调节条手动缩放并自动持久化）
            self.tbl_schedules = QTableWidget(0, 6)
            self.tbl_schedules.setHorizontalHeaderLabels(["启用", "策略名称", "模式", "时段", "星期", "条件"])
            self.tbl_schedules.verticalHeader().setVisible(False)
            self.tbl_schedules.verticalHeader().setDefaultSectionSize(28)
            self.tbl_schedules.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            self.tbl_schedules.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self.tbl_schedules.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            self.tbl_schedules.setMinimumHeight(80)
            self.tbl_schedules.setFixedHeight(self._schedule_tbl_height)
            self.tbl_schedules.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            shdr = self.tbl_schedules.horizontalHeader()
            shdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
            shdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            shdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            shdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            shdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            shdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
            self.tbl_schedules.setColumnWidth(0, 42)
            self.tbl_schedules.itemChanged.connect(self._on_schedule_item_changed)
            self.tbl_schedules.cellDoubleClicked.connect(lambda r, c: self._edit_schedule(r))
            gl.addWidget(self.tbl_schedules, 2, 0, 1, 4)

            self.tbl_schedules_handle = _TableHeightDragHandle(
                self.tbl_schedules, min_h=80, max_h=560, parent=g3
            )
            self.tbl_schedules_handle.height_changed.connect(
                lambda h: setattr(self, "_schedule_tbl_height", int(h))
            )
            self.tbl_schedules_handle.drag_finished.connect(
                lambda h: self._apply_schedule_table_height(h, persist=True)
            )
            self.tbl_schedules_handle.double_clicked.connect(self._autofit_schedule_table_height)
            gl.addWidget(self.tbl_schedules_handle, 3, 0, 1, 4)

            sb = QHBoxLayout()
            sb.setSpacing(6)
            self.btn_sched_add = QPushButton("➕ 新增")
            self.btn_sched_add.clicked.connect(self._add_schedule)
            self.btn_sched_lunch = QPushButton("🍱 午休节能")
            self.btn_sched_lunch.setStyleSheet("background:#0f766e;")
            self.btn_sched_lunch.clicked.connect(lambda: self._add_preset_schedule("lunch_eco"))
            self.btn_sched_weekend = QPushButton("🌙 周末节能")
            self.btn_sched_weekend.setStyleSheet("background:#0f766e;")
            self.btn_sched_weekend.clicked.connect(lambda: self._add_preset_schedule("weekend_eco"))
            self.btn_sched_edit = QPushButton("✏️ 编辑")
            self.btn_sched_edit.clicked.connect(self._edit_selected_schedule)
            self.btn_sched_del = QPushButton("🗑 删除")
            self.btn_sched_del.clicked.connect(self._delete_selected_schedule)
            self.btn_sched_up = QPushButton("▲")
            self.btn_sched_up.setFixedWidth(32)
            self.btn_sched_up.clicked.connect(lambda: self._move_selected_schedule(-1))
            self.btn_sched_down = QPushButton("▼")
            self.btn_sched_down.setFixedWidth(32)
            self.btn_sched_down.clicked.connect(lambda: self._move_selected_schedule(1))
            for b in (self.btn_sched_add, self.btn_sched_lunch, self.btn_sched_weekend,
                      self.btn_sched_edit, self.btn_sched_del, self.btn_sched_up, self.btn_sched_down):
                sb.addWidget(b)
            sb.addStretch(1)
            gl.addLayout(sb, 4, 0, 1, 4)

            opt_row = QHBoxLayout()
            opt_row.setSpacing(10)
            opt_row.addWidget(QLabel("时段外闲置(分,0=停手15s):"))
            self.spn_idle = QSpinBox()
            self.spn_idle.setRange(0, 600)
            self.spn_idle.setFixedWidth(64)
            opt_row.addWidget(self.spn_idle)
            self.chk_restore = QCheckBox("退出还原常规")
            opt_row.addWidget(self.chk_restore)
            self.chk_ignore_external = QCheckBox("忽略外部切方案（防 ProcessLasso/Fn+Q 停摆）")
            self.chk_ignore_external.setToolTip("默认勾选：外部切换电源方案后自动拉回当前策略目标；取消勾选后手动切其他方案将暂停自动切换。")
            opt_row.addWidget(self.chk_ignore_external)
            opt_row.addStretch(1)
            gl.addLayout(opt_row, 5, 0, 1, 4)

            tip = QLabel("规则：自上而下匹配首条启用项（午休节能置顶可覆盖交易日高性能）；动键鼠立即切回常规操盘模式，停手达闲置时间再进低功耗。")
            tip.setWordWrap(True)
            tip.setStyleSheet("color:#94a3b8;")
            gl.addWidget(tip, 6, 0, 1, 4)
            lay_main.addWidget(g3, 0)

            g4 = QGroupBox("④ 双屏节能、独显释放与进程 EcoQoS（方案 B）")
            v4 = QVBoxLayout(g4)
            v4.setContentsMargins(10, 10, 10, 10)
            v4.setSpacing(8)
            hd1 = QHBoxLayout()
            self.chk_display_eco = QCheckBox("低功耗持续后自动切仅内屏并释放独显")
            hd1.addWidget(self.chk_display_eco)
            self.chk_auto_restore_dual = QCheckBox("唤醒自动恢复多屏")
            self.chk_auto_restore_dual.setToolTip(
                "勾选后：动键鼠切回常规模式时自动恢复多屏与操盘布局；\n"
                "取消勾选：临时使用电脑时保持单内屏不频繁切换，需要时可通过托盘右键「🖥️ 恢复多屏扩展显示」或下方按钮手动还原。"
            )
            hd1.addWidget(self.chk_auto_restore_dual)
            hd1.addStretch(1)
            hd1.addWidget(QLabel("延迟(分)"))
            self.spn_display_eco_delay = QSpinBox()
            self.spn_display_eco_delay.setRange(0, 60)
            self.spn_display_eco_delay.setFixedWidth(56)
            hd1.addWidget(self.spn_display_eco_delay)
            v4.addLayout(hd1)

            hd2 = QHBoxLayout()
            self.chk_drop_60hz = QCheckBox("内屏降至 60Hz（恢复还原）")
            self.chk_release_shell = QCheckBox("释放无状态系统宿主")
            self.chk_release_shell.setToolTip("仅结束 SearchHost / StartMenuExperienceHost / TextInputHost / ShellExperienceHost，绝不强杀用户业务软件")
            self.chk_restart_explorer = QCheckBox("允许温和重启 explorer.exe")
            self.chk_turn_off_screen = QCheckBox("完成后自动熄屏")
            self.chk_turn_off_screen.setToolTip("自动切仅内屏并完成独显释放后立即关闭屏幕背光（仅自动闲置触发，手动测试不黑屏；动键鼠瞬间点亮恢复）")
            hd2.addWidget(self.chk_drop_60hz)
            hd2.addWidget(self.chk_release_shell)
            hd2.addWidget(self.chk_restart_explorer)
            hd2.addWidget(self.chk_turn_off_screen)
            hd2.addStretch(1)
            v4.addLayout(hd2)

            hd3 = QHBoxLayout()
            self.chk_allow_gpu_reset = QCheckBox("【进阶】仍停 D0 时执行 pnputil 软复位独显（默认关闭，需先注册任务）")
            hd3.addWidget(self.chk_allow_gpu_reset, 1)
            self.lbl_reset_task = QLabel("⚪ 未注册")
            self.lbl_reset_task.setStyleSheet("color:#94a3b8;")
            hd3.addWidget(self.lbl_reset_task)
            v4.addLayout(hd3)

            self.chk_process_eco = QCheckBox(
                "节能时自动将打开的程序切入 EcoQoS 效率模式（含通达信/同花顺/东方财富等，唤醒还原）"
            )
            self.chk_process_eco.setToolTip(
                "进入低功耗待机后，对所有打开的非系统用户程序下发 Win11 原生 EcoQoS + 忽略 1ms 时钟请求 + IDLE 优先级；"
                "动键鼠切回常规模式、关闭此项或退出管理器时自动恢复原优先级与默认性能。"
            )
            v4.addWidget(self.chk_process_eco)

            hd_eco_wl = QHBoxLayout()
            hd_eco_wl.setSpacing(6)
            lbl_eco_wl = QLabel("Eco白名单(不节流):")
            hd_eco_wl.addWidget(lbl_eco_wl)
            self.edt_process_eco_excludes = QLineEdit()
            self.edt_process_eco_excludes.setPlaceholderText("逗号分隔的进程名，如 msedgewebview2.exe, ditto.exe（留空且关闭内置=全部进Eco）")
            hd_eco_wl.addWidget(self.edt_process_eco_excludes, 1)
            self.chk_process_eco_builtin = QCheckBox("含内置保护")
            self.chk_process_eco_builtin.setToolTip("勾选时自动保护内置的系统/输入法/WebView2等进程；取消后仅按左侧白名单排除")
            hd_eco_wl.addWidget(self.chk_process_eco_builtin)
            self.btn_edit_eco_excludes = QPushButton("✏️ 编辑白名单")
            self.btn_edit_eco_excludes.setToolTip("打开可视化白名单编辑器，支持新增、修改、删除或恢复默认保护项")
            self.btn_edit_eco_excludes.clicked.connect(self._open_eco_whitelist_dialog)
            hd_eco_wl.addWidget(self.btn_edit_eco_excludes)
            v4.addLayout(hd_eco_wl)

            hd_fnq = QHBoxLayout()
            hd_fnq.setSpacing(6)
            self.chk_legion_fnq = QCheckBox("联动拯救者 Fn+Q（低功耗→安静蓝灯 / 常规→均衡白灯，需先注册任务）")
            self.chk_legion_fnq.setToolTip(
                "通过一次性 UAC 注册的无窗计划任务调用 LENOVO_GAMEZONE_DATA.SetSmartFanMode，"
                "自动切换安静(蓝灯 65/55/75W) 与 均衡(白灯 85/70/102W) EC 热策略表，零常驻进程。"
            )
            hd_fnq.addWidget(self.chk_legion_fnq, 1)
            self.btn_reg_legion_fnq = QPushButton("🔑 注册Fn+Q任务")
            self.btn_reg_legion_fnq.setToolTip("弹一次 UAC 注册安静/均衡两条无窗免弹窗 Fn+Q 切换任务")
            self.btn_reg_legion_fnq.clicked.connect(self._do_register_legion_fnq_tasks)
            hd_fnq.addWidget(self.btn_reg_legion_fnq)
            self.lbl_legion_fnq_status = QLabel("⚪ 未注册")
            self.lbl_legion_fnq_status.setStyleSheet("color:#94a3b8;")
            hd_fnq.addWidget(self.lbl_legion_fnq_status)
            v4.addLayout(hd_fnq)

            hd_rc = QHBoxLayout()
            hd_rc.setSpacing(6)
            self.chk_return_console = QCheckBox(
                "RDP断开后自动切回物理控制台并锁屏（让独显恢复 D3 0W，需先注册任务）"
            )
            self.chk_return_console.setToolTip(
                "仅当无任何 Active（本地/远程）活跃会话时，通过一次性 UAC 注册的 SYSTEM 无窗计划任务\n"
                "执行 tscon <sid> /dest:console 并立即调用 LockWorkStation 锁屏，\n"
                "使 DXGI 首选显卡从 RTX 独显切回 AMD 核显，复用本地控制台的完美 D3 休眠与熄屏路径。"
            )
            hd_rc.addWidget(self.chk_return_console, 1)
            self.btn_reg_return_console = QPushButton("🔑 注册归位任务")
            self.btn_reg_return_console.setToolTip(
                "弹一次 UAC 注册无窗 SYSTEM 归位任务 WindowManager_ReturnConsole（自动授予当前用户执行权）"
            )
            self.btn_reg_return_console.clicked.connect(self._do_register_return_console_task)
            hd_rc.addWidget(self.btn_reg_return_console)
            self.lbl_return_console_status = QLabel("⚪ 未注册")
            self.lbl_return_console_status.setStyleSheet("color:#94a3b8;")
            hd_rc.addWidget(self.lbl_return_console_status)
            v4.addLayout(hd_rc)

            hd_dwm = QHBoxLayout()
            hd_dwm.setSpacing(6)
            self.chk_dwm_auto_restart = QCheckBox(
                "连续 3 次检测到 dwm.exe 异常空转时自动重启并复检（恢复后不再告警）"
            )
            self.chk_dwm_auto_restart.setToolTip(
                "低功耗模式下仅当 dwm.exe 自身持续高占(≥20%单核)且非活跃 RDP 会话时，"
                "自动执行一次无窗 taskkill /F /IM dwm.exe（单次节能周期最多1次），45s 后复检；恢复则直接停测不再告警。"
            )
            hd_dwm.addWidget(self.chk_dwm_auto_restart, 1)
            self.btn_reg_dwm_task = QPushButton("🔑 注册DWM自愈")
            self.btn_reg_dwm_task.setToolTip(
                "弹一次 UAC 注册无窗 SYSTEM 自愈任务 WindowManager_RestartDWM（授予当前用户执行权）"
            )
            self.btn_reg_dwm_task.clicked.connect(self._do_register_dwm_task)
            hd_dwm.addWidget(self.btn_reg_dwm_task)
            self.lbl_dwm_task_status = QLabel("⚪ 未注册")
            self.lbl_dwm_task_status.setStyleSheet("color:#94a3b8;")
            hd_dwm.addWidget(self.lbl_dwm_task_status)
            v4.addLayout(hd_dwm)

            hd_susp = QHBoxLayout()
            hd_susp.setSpacing(6)
            self.chk_process_suspend = QCheckBox("低功耗挂起白名单闭源行情软件（唤醒秒恢复）")
            self.chk_process_suspend.setToolTip(
                "进入低功耗持续 60s 后，对白名单内的闭源外部行情进程执行 NtSuspendProcess 挂起（CPU 与中断归 0）；\n"
                "动键鼠唤醒、到点开盘、取消勾选或退出管理器时立即 NtResumeProcess 毫秒级恢复。\n"
                "安全硬拦截：xiadan.exe、TK、ATS、人气共振、异动联动、系统/远程/终端进程即使填入白名单也绝不挂起。"
            )
            hd_susp.addWidget(self.chk_process_suspend, 1)
            self.btn_pick_suspend_procs = QPushButton("📋 选择/检测进程...")
            self.btn_pick_suspend_procs.setStyleSheet("background:#0f766e;")
            self.btn_pick_suspend_procs.setToolTip(
                "打开可视化进程选择与高 CPU 占用检测窗口：实时采样 CPU/内存排序，勾选添加或移除挂起白名单"
            )
            self.btn_pick_suspend_procs.clicked.connect(self._open_suspend_whitelist_dialog)
            hd_susp.addWidget(self.btn_pick_suspend_procs)
            self.btn_reset_suspend_names = QPushButton("↺ 默认")
            self.btn_reset_suspend_names.setFixedWidth(64)
            self.btn_reset_suspend_names.setToolTip("恢复默认闭源行情软件白名单")
            self.btn_reset_suspend_names.clicked.connect(
                lambda: self.edt_process_suspend_names.setText(
                    "mainfree.exe, TdxW.exe, hexin.exe, hxperformance.exe, HxExternal.exe"
                )
            )
            hd_susp.addWidget(self.btn_reset_suspend_names)
            v4.addLayout(hd_susp)

            hd_susp_list = QHBoxLayout()
            hd_susp_list.setSpacing(6)
            lbl_susp_wl = QLabel("挂起白名单:")
            lbl_susp_wl.setStyleSheet("color:#94a3b8;")
            hd_susp_list.addWidget(lbl_susp_wl)
            self.edt_process_suspend_names = QLineEdit()
            self.edt_process_suspend_names.setMinimumWidth(0)
            self.edt_process_suspend_names.setPlaceholderText("逗号分隔，如: mainfree.exe, TdxW.exe, hexin.exe（或点右侧「选择/检测进程」）")
            self.edt_process_suspend_names.setToolTip("允许挂起的进程名白名单（逗号/分号分隔，不区分大小写）")
            self.edt_process_suspend_names.textChanged.connect(
                lambda txt: self.edt_process_suspend_names.setToolTip(
                    f"允许挂起的进程名白名单（不区分大小写）：\n{txt or '（空）'}"
                )
            )
            hd_susp_list.addWidget(self.edt_process_suspend_names, 1)
            v4.addLayout(hd_susp_list)

            hd4 = QHBoxLayout()
            hd4.setSpacing(6)
            self.btn_pin_igpu = QPushButton("📌 一键锁核显")
            self.btn_pin_igpu.setToolTip("一键将常用常驻软件与当前占独显进程锁定到节能核显(iGPU)")
            self.btn_pin_igpu.clicked.connect(self._do_pin_igpu)
            self.btn_manage_gpu_prefs = QPushButton("⚙️ 核显偏好管理...")
            self.btn_manage_gpu_prefs.setToolTip("打开软件核显/独显偏好管理窗口，支持查看、修改、添加、删除与清理无效路径")
            self.btn_manage_gpu_prefs.clicked.connect(self._open_gpu_pref_manager)
            self.btn_reg_reset_task = QPushButton("🔑 注册复位任务")
            self.btn_reg_reset_task.setToolTip("弹一次 UAC 注册免弹窗 RTX 独显软复位计划任务 (pnputil /restart-device)")
            self.btn_reg_reset_task.clicked.connect(self._do_register_reset_task)
            self.btn_enter_internal = QPushButton("🖥️ 立即切内屏")
            self.btn_enter_internal.setToolTip("立即无拔线切换至仅内屏并执行独显释放流程")
            self.btn_enter_internal.clicked.connect(self._do_enter_internal_eco)
            self.btn_restore_dual = QPushButton("🖥️ 恢复多屏")
            self.btn_restore_dual.setToolTip("立即恢复扩展多屏显示与操盘窗口布局")
            self.btn_restore_dual.clicked.connect(self._do_restore_dual_screen)
            for b in (self.btn_pin_igpu, self.btn_manage_gpu_prefs, self.btn_reg_reset_task,
                      self.btn_enter_internal, self.btn_restore_dual):
                hd4.addWidget(b)
            hd4.addStretch(1)
            v4.addLayout(hd4)
            self.lbl_eco_status = QLabel("当前显示: 检测中... | 独显状态: 检测中...")
            self.lbl_eco_status.setStyleSheet("color:#94a3b8;padding-top:2px;")
            v4.addWidget(self.lbl_eco_status)
            lay_main.addWidget(g4, 0)
            lay_main.addStretch(1)

            self.scroll_main.setWidget(tab_main)
            self.tabs.addTab(self.scroll_main, "⚡ 自动切换与双屏节能")

            # Tab 2: 低频维护（备份/还原 + 自适应低功耗计划，同样支持小屏滚动）
            self.scroll_maint = QScrollArea()
            self.scroll_maint.setWidgetResizable(True)
            self.scroll_maint.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll_maint.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.scroll_maint.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            tab_maint = QWidget()
            tab_maint.setObjectName("PowerTabMaint")
            tab_maint.setStyleSheet("QWidget#PowerTabMaint{background:#0f172a;}")
            lay_maint = QVBoxLayout(tab_maint)
            lay_maint.setContentsMargins(10, 10, 10, 10)
            lay_maint.setSpacing(10)

            g1 = QGroupBox("① 备份 / 还原")
            v1 = QVBoxLayout(g1)
            v1.setContentsMargins(10, 10, 10, 10)
            v1.setSpacing(8)
            self.lst_backups = QListWidget()
            self.lst_backups.setMinimumHeight(130)
            self.lst_backups.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.lst_backups.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
            self.lst_backups.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.lst_backups.customContextMenuRequested.connect(self._on_backup_context_menu)
            self.lst_backups.setToolTip("右键可删除所选备份、清理重复备份或清空全部备份（支持 Ctrl/Shift 多选）")
            v1.addWidget(self.lst_backups)
            h = QHBoxLayout()
            self.btn_backup = QPushButton("💾 备份当前计划")
            self.btn_backup.clicked.connect(self._do_backup)
            self.btn_restore = QPushButton("♻ 还原所选备份")
            self.btn_restore.clicked.connect(self._do_restore)
            h.addWidget(self.btn_backup)
            h.addWidget(self.btn_restore)
            h.addStretch(1)
            v1.addLayout(h)
            self.chk_uac = QCheckBox("备份/还原时请求管理员权限以使用完整 .pow (会弹 UAC；不勾选则用无需管理员的设置快照)")
            v1.addWidget(self.chk_uac)
            lay_maint.addWidget(g1, 1)

            g2 = QGroupBox("② 自适应低功耗计划")
            v2 = QVBoxLayout(g2)
            v2.setContentsMargins(10, 10, 10, 10)
            v2.setSpacing(8)
            self.lbl_vendor = QLabel()
            v2.addWidget(self.lbl_vendor)
            h2 = QHBoxLayout()
            h2.addWidget(QLabel("低功耗时最大处理器状态(%)"))
            self.spn_maxcpu = QSpinBox()
            self.spn_maxcpu.setRange(5, 100)
            self.spn_maxcpu.setToolTip("建议：多核 AMD 笔记本可设为 25%~35% 以压低非交易时段待机功耗")
            h2.addWidget(self.spn_maxcpu)
            b_create = QPushButton("🛠 创建/更新低功耗计划")
            b_create.clicked.connect(self._do_create_low)
            h2.addWidget(b_create)
            b_opt = QPushButton("🎯 平台自适应优化...")
            b_opt.clicked.connect(self._open_optimizer)
            h2.addWidget(b_opt)
            h2.addStretch(1)
            v2.addLayout(h2)
            hb_bat = QHBoxLayout()
            self.chk_conservation = QCheckBox("🔋 开启电池养护模式(限充保护电池，7x24 插电推荐)")
            self.chk_conservation.clicked.connect(self._on_toggle_conservation)
            self.lbl_conservation = QLabel()
            self.lbl_conservation.setStyleSheet("color:#94a3b8;")
            hb_bat.addWidget(self.chk_conservation)
            hb_bat.addWidget(self.lbl_conservation, 1)
            v2.addLayout(hb_bat)
            lay_maint.addWidget(g2, 0)

            self.scroll_maint.setWidget(tab_maint)
            self.tabs.addTab(self.scroll_maint, "💾 备份还原与低功耗计划")

            self.log_box = QPlainTextEdit()
            self.log_box.setReadOnly(True)
            self.log_box.setMinimumHeight(72)
            self.splitter.addWidget(self.log_box)
            self.splitter.setStretchFactor(0, 4)
            self.splitter.setStretchFactor(1, 1)
            self.splitter.setSizes([500, 120])

            h3 = QHBoxLayout()
            self.btn_dgpu_diag = QPushButton("🔍 检测独显占用(dGPU)")
            self.btn_dgpu_diag.clicked.connect(self._do_dgpu_diag)
            h3.addWidget(self.btn_dgpu_diag)
            h3.addStretch(1)
            self.btn_toggle_auto = QPushButton("⏸ 停用自动切换")
            self.btn_toggle_auto.setToolTip("一键开启或停用后台自动切换，点击后立即自动持久化并生效")
            self.btn_toggle_auto.clicked.connect(self._toggle_auto_switch_and_save)
            h3.addWidget(self.btn_toggle_auto)
            b_save = QPushButton("💾 保存并应用")
            b_save.setStyleSheet("background:#16a34a;")
            b_save.clicked.connect(self._save)
            h3.addWidget(b_save)
            outer.addLayout(h3)

        def _log(self, msg: str):
            self.log_box.appendPlainText(f"[{datetime.datetime.now():%H:%M:%S}] {msg}")

        def _refresh_plans_and_backups(self, keep_selection: bool = False):
            """刷新系统计划下拉框与备份列表；keep_selection=True 时保留用户当前未保存的下拉选择与其他控件状态"""
            prev_normal = str(self.cbo_normal.currentData() or "").lower() if keep_selection else ""
            prev_low = str(self.cbo_low.currentData() or "").lower() if keep_selection else ""
            plans = list_plans()
            self._plans_cache = list(plans)
            active = get_active_scheme_guid()
            act = next((p["name"] for p in plans if p["guid"] == active), active or "未知")
            self.lbl_info.setText(f"计算机: {socket.gethostname()}    当前计划: {act}")
            self.lbl_vendor.setText(f"检测到 CPU 平台: {detect_cpu_vendor().upper()} （将自动选用对应的省电设置，不支持的项自动跳过）")
            for cbo in (self.cbo_normal, self.cbo_low):
                cbo.clear()
                for p in plans:
                    cbo.addItem(p["name"], p["guid"])
            def sel(cbo, g, fallback):
                g = (g or fallback or "").lower()
                for i in range(cbo.count()):
                    if str(cbo.itemData(i)).lower() == g:
                        cbo.setCurrentIndex(i)
                        return
            sel(self.cbo_normal, prev_normal or self.cfg.get("normal_guid"), active)
            low = next((p["guid"] for p in plans if p["name"] == LOW_PLAN_NAME), "")
            sel(self.cbo_low, prev_low or self.cfg.get("low_guid"), low)
            self.lst_backups.clear()
            for b in list_backups():
                self.lst_backups.addItem(f"{b.get('time','')}  {b.get('name','')}  [{b.get('vendor','')}]  {b.get('note','')}")
                self.lst_backups.item(self.lst_backups.count() - 1).setData(Qt.ItemDataRole.UserRole, b.get("path"))

        def _refresh_all(self):
            self._refresh_plans_and_backups(keep_selection=False)
            self.chk_enabled.setChecked(bool(self.cfg.get("enabled")))
            self._sync_auto_toggle_btn(self.chk_enabled.isChecked())
            self._schedules = _pmb.normalize_schedules(self.cfg)
            self._render_schedules_table()
            self.spn_idle.setValue(int(self.cfg.get("idle_minutes", 10)))
            self.spn_maxcpu.setValue(int(self.cfg.get("low_max_cpu_pct", 50)))
            self.chk_restore.setChecked(bool(self.cfg.get("restore_normal_on_exit", True)))
            self.chk_ignore_external.setChecked(bool(self.cfg.get("ignore_external_plan_switch", True)))
            self.chk_uac.setChecked(bool(self.cfg.get("use_uac_for_pow", False)))
            self.chk_display_eco.setChecked(bool(self.cfg.get("display_eco_enabled", False)))
            self.chk_auto_restore_dual.setChecked(bool(self.cfg.get("display_eco_auto_restore", True)))
            self.spn_display_eco_delay.setValue(int(self.cfg.get("display_eco_delay_minutes", 2)))
            self.chk_drop_60hz.setChecked(bool(self.cfg.get("display_eco_drop_refresh_60hz", True)))
            self.chk_release_shell.setChecked(bool(self.cfg.get("display_eco_release_shell", True)))
            self.chk_restart_explorer.setChecked(bool(self.cfg.get("display_eco_restart_explorer", False)))
            self.chk_turn_off_screen.setChecked(bool(self.cfg.get("display_eco_turn_off_screen", True)))
            self.chk_allow_gpu_reset.setChecked(bool(self.cfg.get("display_eco_allow_gpu_reset", False)))
            self.chk_return_console.setChecked(bool(self.cfg.get("display_eco_return_console", False)))
            self.chk_dwm_auto_restart.setChecked(bool(self.cfg.get("dwm_auto_restart_enabled", True)))
            self.chk_process_eco.setChecked(bool(self.cfg.get("process_eco_enabled", True)))
            self.edt_process_eco_excludes.setText(str(self.cfg.get("process_eco_exclude_names", "")))
            self.chk_process_eco_builtin.setChecked(bool(self.cfg.get("process_eco_use_builtin_excludes", True)))
            self.chk_process_suspend.setChecked(bool(self.cfg.get("process_suspend_enabled", False)))
            self.edt_process_suspend_names.setText(
                str(self.cfg.get("process_suspend_names", "mainfree.exe, TdxW.exe, hexin.exe, hxperformance.exe, HxExternal.exe"))
            )
            self.chk_legion_fnq.setChecked(bool(self.cfg.get("legion_fnq_enabled", False)))
            self._refresh_reset_task_ui()
            self._refresh_return_console_ui()
            self._refresh_dwm_task_ui()
            self._refresh_legion_fnq_ui()
            self._refresh_eco_status_ui()
            self._refresh_conservation_ui()

        def _render_schedules_table(self, select_row: int = -1):
            self._updating_schedule_tbl = True
            try:
                self.tbl_schedules.setRowCount(0)
                for i, r in enumerate(self._schedules):
                    self.tbl_schedules.insertRow(i)
                    chk = QTableWidgetItem()
                    chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    chk.setCheckState(Qt.CheckState.Checked if r.get("enabled", True) else Qt.CheckState.Unchecked)
                    self.tbl_schedules.setItem(i, 0, chk)
                    mode_txt = "🚀 常规高性能" if r.get("mode") == _pmb.SCHEDULE_MODE_NORMAL else "🌿 低功耗节能"
                    vals = [
                        str(r.get("name", "")),
                        mode_txt,
                        _format_rule_time_cn(r),
                        _format_days_cn(r.get("days", [])),
                        _format_rule_cond_cn(r),
                    ]
                    for col, txt in enumerate(vals, start=1):
                        it = QTableWidgetItem(txt)
                        it.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                        self.tbl_schedules.setItem(i, col, it)
                if 0 <= select_row < len(self._schedules):
                    self.tbl_schedules.selectRow(select_row)
            finally:
                self._updating_schedule_tbl = False
            self._update_schedule_preview()

        def _update_schedule_preview(self):
            tmp_cfg = dict(self.cfg, schedules=self._schedules, idle_minutes=self.spn_idle.value())
            dec = _pmb.evaluate_schedule(datetime.datetime.now(), tmp_cfg)
            if dec.mode == _pmb.SCHEDULE_MODE_NORMAL:
                txt = f"当前命中: {dec.rule_name} → 常规高性能"
                color = "#60a5fa"
            elif dec.mode == _pmb.SCHEDULE_MODE_LOW:
                txt = f"当前命中: {dec.rule_name} → 低功耗节能"
                color = "#4ade80"
            else:
                txt = f"当前时段外 → 闲置 {dec.effective_idle_minutes} 分切低功耗"
                color = "#fbbf24"
            self.lbl_sched_preview.setText(txt)
            self.lbl_sched_preview.setStyleSheet(f"color:{color};font-weight:bold;")

        def _on_schedule_item_changed(self, item):
            if self._updating_schedule_tbl or item.column() != 0:
                return
            r = item.row()
            if 0 <= r < len(self._schedules):
                self._schedules[r]["enabled"] = (item.checkState() == Qt.CheckState.Checked)
                self._update_schedule_preview()

        def _add_schedule(self):
            rule = _pmb.make_preset_rule("weekend_review")
            rule["name"] = "新时段策略"
            rule["mode"] = _pmb.SCHEDULE_MODE_LOW
            rule["idle_minutes"] = -1
            dlg = _ScheduleRuleDialog(rule, self._plans_cache, self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._schedules.append(dlg.get_rule())
                self._render_schedules_table(len(self._schedules) - 1)
                self._log(f"➕ 已添加策略「{self._schedules[-1]['name']}」，点击「保存并应用」生效")

        def _add_preset_schedule(self, kind: str):
            preset = _pmb.make_preset_rule(kind)
            for idx, ex in enumerate(self._schedules):
                if ex.get("name") == preset["name"]:
                    self.tbl_schedules.selectRow(idx)
                    self._log(f"ℹ️ 已存在策略「{preset['name']}」，已为您选中")
                    return
            # 预设节能策略插到顶部以优先覆盖宽范围常规策略（如午休覆盖 08:00-15:30）
            self._schedules.insert(0, preset)
            self._render_schedules_table(0)
            self._log(f"✅ 已添加预设「{preset['name']}」（置于顶部优先匹配），点击「保存并应用」生效")

        def _edit_schedule(self, row: int):
            if not (0 <= row < len(self._schedules)):
                return
            dlg = _ScheduleRuleDialog(self._schedules[row], self._plans_cache, self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._schedules[row] = dlg.get_rule()
                self._render_schedules_table(row)

        def _edit_selected_schedule(self):
            row = self.tbl_schedules.currentRow()
            if row < 0:
                QMessageBox.information(self, "时段策略", "请先选中一条策略")
                return
            self._edit_schedule(row)

        def _delete_selected_schedule(self):
            row = self.tbl_schedules.currentRow()
            if not (0 <= row < len(self._schedules)):
                return
            name = self._schedules[row].get("name", "")
            self._schedules.pop(row)
            self._render_schedules_table(min(row, len(self._schedules) - 1))
            self._log(f"🗑 已移除策略「{name}」，点击「保存并应用」生效")

        def _move_selected_schedule(self, delta: int):
            row = self.tbl_schedules.currentRow()
            new_row = row + delta
            if not (0 <= row < len(self._schedules)) or not (0 <= new_row < len(self._schedules)):
                return
            self._schedules[row], self._schedules[new_row] = self._schedules[new_row], self._schedules[row]
            self._render_schedules_table(new_row)

        def _refresh_conservation_ui(self):
            cm = get_conservation_mode()
            self.chk_conservation.blockSignals(True)
            if cm["supported"]:
                self.chk_conservation.setEnabled(True)
                self.chk_conservation.setStyleSheet("color:#e2e8f0;")
                self.chk_conservation.setChecked(bool(cm["enabled"]))
                self.lbl_conservation.setText("状态：已开启（限充保护中）" if cm["enabled"] else "状态：未开启（可充至 100%）")
                self.lbl_conservation.setStyleSheet("color:#4ade80;" if cm["enabled"] else "color:#fbbf24;")
            else:
                self.chk_conservation.setEnabled(False)
                self.chk_conservation.setChecked(False)
                self.chk_conservation.setStyleSheet("color:#64748b;")
                self.lbl_conservation.setText(f"不支持（{cm['reason']}）")
                self.lbl_conservation.setStyleSheet("color:#64748b;")
            self.chk_conservation.blockSignals(False)

        def _on_toggle_conservation(self, checked: bool):
            ok, msg = set_conservation_mode(bool(checked))
            self._log(("✅ " if ok else "❌ ") + msg)
            self._refresh_conservation_ui()

        def _open_optimizer(self):
            def created(prof, guid):
                self._refresh_plans_and_backups(keep_selection=True)
                cbo = self.cbo_low if prof == "eco" else self.cbo_normal
                for i in range(cbo.count()):
                    if str(cbo.itemData(i)).lower() == str(guid or "").lower():
                        cbo.setCurrentIndex(i)
                self._log(f"✅ 已生成{'节能' if prof == 'eco' else '高性能'}优化计划，已选为{'低功耗' if prof == 'eco' else '常规'}计划，点「保存并应用」生效")
            self._opt_dlg = PowerOptimizeDialog(
                self.cbo_normal.currentData(),
                created,
                self,
                base_name=self.cbo_normal.currentText(),
            )
            self._opt_dlg.exec()

        def _on_backup_context_menu(self, pos):
            menu = QMenu(self)
            # 必须在进入嵌套事件循环(menu.exec / QMessageBox)前提取纯字符串路径，避免重入刷新销毁 QListWidgetItem 触发 RuntimeError
            sel_paths = [str(it.data(Qt.ItemDataRole.UserRole)) for it in self.lst_backups.selectedItems() if it.data(Qt.ItemDataRole.UserRole)]
            act_del = menu.addAction(f"🗑 删除所选备份 ({len(sel_paths)} 项)" if sel_paths else "🗑 删除所选备份")
            act_del.setEnabled(bool(sel_paths))
            act_dedup = menu.addAction("🧹 清理重复备份 (同计划同内容仅留最新)")
            act_dedup.setEnabled(self.lst_backups.count() > 1)
            menu.addSeparator()
            act_clear = menu.addAction("🔥 清空全部备份")
            act_clear.setEnabled(self.lst_backups.count() > 0)
            chosen = menu.exec(self.lst_backups.mapToGlobal(pos))
            if chosen == act_del and sel_paths:
                if QMessageBox.question(self, "删除备份", f"确定删除选中的 {len(sel_paths)} 个备份吗？") == QMessageBox.StandardButton.Yes:
                    cnt = sum(1 for p in sel_paths if delete_backup(p))
                    self._log(f"🗑 已删除 {cnt} 个备份")
                    self._refresh_plans_and_backups(keep_selection=True)
            elif chosen == act_dedup:
                cnt = cleanup_duplicate_backups()
                self._log(f"🧹 已清理 {cnt} 个重复备份" if cnt else "ℹ️ 没有发现重复备份")
                self._refresh_plans_and_backups(keep_selection=True)
            elif chosen == act_clear:
                if QMessageBox.question(self, "清空备份", "确定清空所有备份记录吗？此操作不可恢复。") == QMessageBox.StandardButton.Yes:
                    cnt = sum(1 for b in list_backups() if delete_backup(b["path"]))
                    self._log(f"🔥 已清空全部 {cnt} 个备份")
                    self._refresh_plans_and_backups(keep_selection=True)

        def _run_bg_action(self, busy_tip: str, fn: Callable[[], Any], on_done: Callable[[Any], None]):
            if self._bg_task is not None and self._bg_task.isRunning():
                self._log("⏳ 已有备份/还原任务正在执行，请稍候...")
                return
            self.btn_backup.setEnabled(False)
            self.btn_restore.setEnabled(False)
            self._log(busy_tip)
            worker = _PowerTaskWorker(fn, self)
            def _handle(res):
                self.btn_backup.setEnabled(True)
                self.btn_restore.setEnabled(True)
                self._bg_task = None
                on_done(res)
            worker.finished_result.connect(_handle)
            self._bg_task = worker
            worker.start()

        def _do_backup(self):
            guid = get_active_scheme_guid()
            if not guid:
                QMessageBox.warning(self, "备份", "无法读取当前电源计划")
                return
            allow_uac = self.chk_uac.isChecked()
            name = next((p["name"] for p in list_plans() if p["guid"] == guid), "")
            def _work():
                return backup_plan(guid, name, "手动备份", allow_uac=allow_uac)
            def _done(f):
                self._log(f"✅ 已备份: {f}" if f and not (isinstance(f, tuple) and f[0] == "error") else "❌ 备份失败")
                self._refresh_plans_and_backups(keep_selection=True)
            self._run_bg_action("⏳ 正在备份当前电源计划...", _work, _done)

        def _do_restore(self):
            sel = self.lst_backups.selectedItems()
            target_item = sel[0] if sel else self.lst_backups.currentItem()
            backup_path = str(target_item.data(Qt.ItemDataRole.UserRole)) if target_item and target_item.data(Qt.ItemDataRole.UserRole) else ""
            if not backup_path:
                QMessageBox.information(self, "还原", "请先选择一个备份")
                return
            if QMessageBox.question(self, "还原", "将导入该备份为新的电源计划并激活，现有计划不会被删除。继续？") \
                    != QMessageBox.StandardButton.Yes:
                return
            allow_uac = self.chk_uac.isChecked()
            def _work():
                return restore_backup(backup_path, allow_uac=allow_uac)
            def _done(g):
                self._log(f"✅ 已还原并激活，新计划 GUID: {g}" if g and not (isinstance(g, tuple) and g[0] == "error") else "❌ 还原失败")
                self._refresh_plans_and_backups(keep_selection=True)
            self._run_bg_action("⏳ 正在还原所选电源计划...", _work, _done)

        def _do_create_low(self):
            base = self.cbo_normal.currentData() or get_active_scheme_guid()
            # 先自动备份基础计划（若已存在相同设置的备份则自动去重，不重复生成）
            if base:
                backup_plan(base, self.cbo_normal.currentText(), "创建低功耗计划前自动备份", dedup_if_same=True)
            guid, res = create_or_update_lowpower_plan(base, self.spn_maxcpu.value())
            if not guid:
                self._log("❌ 创建失败: " + "; ".join(res.get("skipped", [])))
                return
            self._log(f"✅ 低功耗计划 {guid}\n   已应用: {', '.join(res['applied'])}\n   已跳过(本机不支持): {', '.join(res['skipped']) or '无'}")
            self._refresh_plans_and_backups(keep_selection=True)
            for i in range(self.cbo_low.count()):
                if str(self.cbo_low.itemData(i)).lower() == guid:
                    self.cbo_low.setCurrentIndex(i)

        def _refresh_eco_status_ui(self):
            """零唤醒(<1ms)读取当前显示拓扑与独显 D0/D3 状态，绝不调用 nvidia-smi。"""
            try:
                from .display_eco_controller import (
                    DisplayEcoStateStore, get_dgpu_power_state, query_display_topology,
                )
                topo = query_display_topology()
                cnt = int(topo.get("active_count", 1) or 1)
                ext = bool(topo.get("has_external_connected", False))
                disp_txt = f"双屏({cnt}屏)" if cnt >= 2 else ("仅内屏(外屏已接)" if ext else "单内屏")
                ps = get_dgpu_power_state()
                gpu_txt = ps.get("state", "unknown") if ps.get("available") else "不可用"
                st = DisplayEcoStateStore.load()
                act = st.get("last_action") or "无"
                act_map = {"switched_internal": "已自动切内屏", "restored_extend": "已恢复多屏"}
                act_cn = act_map.get(act, act)
                peco_txt = "常规"
                peco = getattr(self.worker, "_process_eco", None) if self.worker is not None else None
                if peco is not None and peco.is_active():
                    peco_txt = f"节能中({peco.tracked_count()}个)"
                psusp = getattr(self.worker, "_process_suspend", None) if self.worker is not None else None
                susp_txt = f"  |  挂起: {psusp.tracked_count()}个" if (psusp is not None and psusp.is_active() and psusp.tracked_count() > 0) else ""
                self.lbl_eco_status.setText(
                    f"当前显示: {disp_txt}  |  独显状态: {gpu_txt}  |  上次动作: {act_cn}  |  进程Eco: {peco_txt}{susp_txt}"
                )
                if gpu_txt == "D3":
                    self.lbl_eco_status.setStyleSheet("color:#4ade80;padding-top:2px;")
                elif gpu_txt == "D0":
                    self.lbl_eco_status.setStyleSheet("color:#fbbf24;padding-top:2px;")
                else:
                    self.lbl_eco_status.setStyleSheet("color:#94a3b8;padding-top:2px;")
            except Exception:
                self.lbl_eco_status.setText("当前显示: -  |  独显状态: -")

        def _refresh_reset_task_ui(self):
            try:
                from .display_eco_controller import is_reset_dgpu_task_registered
                reg = is_reset_dgpu_task_registered()
            except Exception:
                reg = False
            if reg:
                self.lbl_reset_task.setText("✅ 已注册")
                self.lbl_reset_task.setStyleSheet("color:#4ade80;font-weight:bold;")
            else:
                self.lbl_reset_task.setText("⚪ 未注册")
                self.lbl_reset_task.setStyleSheet("color:#94a3b8;")

        def _refresh_return_console_ui(self):
            try:
                from .display_eco_controller import is_return_console_task_registered
                reg = is_return_console_task_registered()
            except Exception:
                reg = False
            if reg:
                self.lbl_return_console_status.setText("✅ 已注册")
                self.lbl_return_console_status.setStyleSheet("color:#4ade80;font-weight:bold;")
            else:
                self.lbl_return_console_status.setText("⚪ 未注册")
                self.lbl_return_console_status.setStyleSheet("color:#94a3b8;")

        def _do_register_return_console_task(self):
            from .display_eco_controller import register_return_console_task
            try:
                hwnd = int(self.winId())
            except Exception:
                hwnd = 0
            ok, msg = register_return_console_task(hwnd=hwnd)
            self._log(("✅ " if ok else "❌ ") + str(msg))
            if ok:
                QTimer.singleShot(2500, self._refresh_return_console_ui)
                QTimer.singleShot(5500, self._refresh_return_console_ui)
            else:
                self._refresh_return_console_ui()

        def _refresh_dwm_task_ui(self):
            try:
                from .display_eco_controller import is_restart_dwm_task_registered
                reg = is_restart_dwm_task_registered()
            except Exception:
                reg = False
            if reg:
                self.lbl_dwm_task_status.setText("✅ 已注册")
                self.lbl_dwm_task_status.setStyleSheet("color:#4ade80;font-weight:bold;")
            else:
                self.lbl_dwm_task_status.setText("⚪ 未注册")
                self.lbl_dwm_task_status.setStyleSheet("color:#94a3b8;")

        def _do_register_dwm_task(self):
            from .display_eco_controller import register_restart_dwm_task
            try:
                hwnd = int(self.winId())
            except Exception:
                hwnd = 0
            ok, msg = register_restart_dwm_task(hwnd=hwnd)
            self._log(("✅ " if ok else "❌ ") + str(msg))
            if ok:
                QTimer.singleShot(2500, self._refresh_dwm_task_ui)
                QTimer.singleShot(5500, self._refresh_dwm_task_ui)
            else:
                self._refresh_dwm_task_ui()

        def _refresh_legion_fnq_ui(self):
            try:
                from .legion_thermal_controller import (
                    are_legion_mode_tasks_registered,
                    is_legion_smart_fan_supported,
                )
                supported = is_legion_smart_fan_supported()
                reg = are_legion_mode_tasks_registered() if supported else False
            except Exception:
                supported, reg = False, False
            if not supported:
                self.chk_legion_fnq.setEnabled(False)
                self.btn_reg_legion_fnq.setEnabled(False)
                self.lbl_legion_fnq_status.setText("— 本机不支持")
                self.lbl_legion_fnq_status.setStyleSheet("color:#64748b;")
                return
            self.chk_legion_fnq.setEnabled(True)
            self.btn_reg_legion_fnq.setEnabled(True)
            if reg:
                self.lbl_legion_fnq_status.setText("✅ 已注册")
                self.lbl_legion_fnq_status.setStyleSheet("color:#4ade80;font-weight:bold;")
            else:
                self.lbl_legion_fnq_status.setText("⚪ 未注册")
                self.lbl_legion_fnq_status.setStyleSheet("color:#94a3b8;")

        def _do_register_legion_fnq_tasks(self):
            from .legion_thermal_controller import register_legion_mode_tasks
            try:
                hwnd = int(self.winId())
            except Exception:
                hwnd = 0
            ok, msg = register_legion_mode_tasks(hwnd=hwnd)
            self._log(("✅ " if ok else "❌ ") + str(msg))
            if ok:
                QTimer.singleShot(2500, self._refresh_legion_fnq_ui)
                QTimer.singleShot(5500, self._refresh_legion_fnq_ui)
            else:
                self._refresh_legion_fnq_ui()

        def _do_pin_igpu(self):
            if self._bg_task is not None and self._bg_task.isRunning():
                self._log("⏳ 已有后台任务正在执行，请稍候...")
                return
            self.btn_pin_igpu.setEnabled(False)
            self._log("⏳ 正在将常用常驻软件与当前独显占用软件锁定到节能核显(AMD/Intel)...")
            from .display_eco_controller import pin_apps_to_igpu
            worker = _PowerTaskWorker(lambda: pin_apps_to_igpu(inspect_dgpu_fn=inspect_dgpu_usage), self)

            def _handle(res):
                self.btn_pin_igpu.setEnabled(True)
                self._bg_task = None
                if not isinstance(res, dict):
                    self._log("❌ 锁定核显失败")
                    return
                p_list = [os.path.basename(x) for x in res.get("pinned", [])]
                a_list = [os.path.basename(x) for x in res.get("already_pinned", [])]
                s_list = [os.path.basename(x) for x in res.get("skipped_high_perf", [])]
                self._log(
                    f"📌 核显锁定完成：新锁定 {len(p_list)} 项 {p_list}；已锁定 {len(a_list)} 项"
                    + (f"；保留用户高性能设定 {len(s_list)} 项 {s_list}" if s_list else "")
                    + "（相关软件下次重启后生效）"
                )
                if res.get("errors"):
                    self._log(f"⚠️ 部分写入失败: {', '.join(res['errors'][:5])}")

            worker.finished_result.connect(_handle)
            self._bg_task = worker
            worker.start()

        def _open_gpu_pref_manager(self):
            dlg = GpuPreferenceManagerDialog(self, on_log=self._log)
            dlg.exec()

        def _do_register_reset_task(self):
            from .display_eco_controller import register_reset_dgpu_task
            ok, msg = register_reset_dgpu_task()
            self._log(("✅ " if ok else "❌ ") + msg)
            self._refresh_reset_task_ui()

        def _do_enter_internal_eco(self):
            if self.worker is not None and hasattr(self.worker, "trigger_enter_internal_eco"):
                self.worker.update_config(self._collect_cfg_from_ui())
                if self.worker.trigger_enter_internal_eco():
                    self._log("⏳ 已提交切仅内屏并执行独显释放任务...")
                else:
                    self._log("ℹ️ 已有双屏节能任务正在执行，请稍候")
            else:
                from .display_eco_controller import DisplayEcoController
                ctrl = DisplayEcoController(on_log=self._log)
                ctrl.enter_internal_eco(self._collect_cfg_from_ui(), manual=True)

        def _do_restore_dual_screen(self):
            if self.worker is not None and hasattr(self.worker, "trigger_restore_dual_screen"):
                if self.worker.trigger_restore_dual_screen(force=True):
                    self._log("⏳ 已提交恢复扩展多屏任务...")
                else:
                    self._log("ℹ️ 已有双屏节能任务正在执行，请稍候")
            else:
                from .display_eco_controller import DisplayEcoController
                ctrl = DisplayEcoController(on_log=self._log)
                ctrl.restore_dual_screen(force=True)

        def _do_dgpu_diag(self):
            if self._bg_task is not None and self._bg_task.isRunning():
                self._log("⏳ 已有后台任务正在执行，请稍候...")
                return
            self.btn_dgpu_diag.setEnabled(False)
            self._log("⏳ 正在零唤醒读取独显电源状态(D0/D3)...")

            def _probe():
                from .display_eco_controller import get_dgpu_power_state
                ps = get_dgpu_power_state()
                if ps.get("state") == "D3":
                    return {"power_state": ps, "detail": None}
                return {"power_state": ps, "detail": inspect_dgpu_usage()}

            worker = _PowerTaskWorker(_probe, self)

            def _handle(res):
                self.btn_dgpu_diag.setEnabled(True)
                self._bg_task = None
                ps = res.get("power_state") if isinstance(res, dict) else {}
                if ps and ps.get("available"):
                    self._log(f"🔋 零唤醒电源状态: {ps.get('state')} ({ps.get('instance_id')})")
                    if ps.get("state") == "D3":
                        self._log("✅ 独显已处于 D3 深度断电休眠（未调用 nvidia-smi 避免唤醒）")
                        return
                det = res.get("detail") if isinstance(res, dict) else res
                if not isinstance(det, dict) or not det.get("available"):
                    msg = det.get("advice", "未检测到可用的 nvidia-smi 或独立显卡") if isinstance(det, dict) else "检测失败"
                    self._log(f"ℹ️ {msg}")
                    return
                self._log(f"🖥️ 独显状态: {det.get('gpu_summary', '未知')}")
                procs = det.get("processes") or []
                if procs:
                    self._log(f"⚠️ 占用进程 ({len(procs)} 个): {', '.join(procs[:12])}" + (" ..." if len(procs) > 12 else ""))
                else:
                    self._log("✅ 当前无进程占用 NVIDIA 独显")
                if det.get("advice"):
                    self._log(f"💡 建议: {det['advice']}")

            worker.finished_result.connect(_handle)
            self._bg_task = worker
            worker.start()

        def _collect_cfg_from_ui(self) -> Dict[str, Any]:
            first_normal = next(
                (r for r in self._schedules if r.get("enabled", True) and r.get("mode") == _pmb.SCHEDULE_MODE_NORMAL),
                None,
            )
            new_cfg = dict(self.cfg)
            new_cfg.update({
                "enabled": self.chk_enabled.isChecked(),
                "normal_guid": str(self.cbo_normal.currentData() or "").lower(),
                "low_guid": str(self.cbo_low.currentData() or "").lower(),
                "idle_minutes": self.spn_idle.value(),
                "low_max_cpu_pct": self.spn_maxcpu.value(),
                "restore_normal_on_exit": self.chk_restore.isChecked(),
                "ignore_external_plan_switch": self.chk_ignore_external.isChecked(),
                "use_uac_for_pow": self.chk_uac.isChecked(),
                "display_eco_enabled": self.chk_display_eco.isChecked(),
                "display_eco_auto_restore": self.chk_auto_restore_dual.isChecked(),
                "display_eco_delay_minutes": self.spn_display_eco_delay.value(),
                "display_eco_drop_refresh_60hz": self.chk_drop_60hz.isChecked(),
                "display_eco_release_shell": self.chk_release_shell.isChecked(),
                "display_eco_restart_explorer": self.chk_restart_explorer.isChecked(),
                "display_eco_turn_off_screen": self.chk_turn_off_screen.isChecked(),
                "display_eco_allow_gpu_reset": self.chk_allow_gpu_reset.isChecked(),
                "display_eco_return_console": self.chk_return_console.isChecked(),
                "dwm_auto_restart_enabled": self.chk_dwm_auto_restart.isChecked(),
                "process_eco_enabled": self.chk_process_eco.isChecked(),
                "process_eco_exclude_names": self.edt_process_eco_excludes.text().strip(),
                "process_eco_use_builtin_excludes": self.chk_process_eco_builtin.isChecked(),
                "process_suspend_enabled": self.chk_process_suspend.isChecked(),
                "process_suspend_names": self.edt_process_suspend_names.text().strip(),
                "legion_fnq_enabled": self.chk_legion_fnq.isChecked(),
                "schedules": [_pmb.normalize_rule(r, idx=i) for i, r in enumerate(self._schedules)],
            })
            if first_normal is not None:
                new_cfg["high_perf_start"] = first_normal["start"]
                new_cfg["high_perf_end"] = first_normal["end"]
                new_cfg["high_perf_days"] = list(first_normal["days"])
                new_cfg["use_trade_calendar"] = bool(first_normal.get("skip_holidays", False))
            return new_cfg

        def _open_eco_whitelist_dialog(self):
            try:
                from .process_eco_controller import PROTECTED_PROCESS_NAMES, parse_exclude_names
            except Exception:
                from process_eco_controller import PROTECTED_PROCESS_NAMES, parse_exclude_names

            dlg = QDialog(self)
            dlg.setWindowTitle("编辑 EcoQoS 排除白名单（不节流进程）")
            dlg.resize(520, 420)
            lay = QVBoxLayout(dlg)
            tip = QLabel("列表中的进程在低功耗闲置时【不会】进入 EcoQoS；可自由添加、编辑、删除或恢复默认。")
            tip.setWordWrap(True)
            lay.addWidget(tip)

            lst = QListWidget()
            if self.chk_process_eco_builtin.isChecked():
                seed = sorted(PROTECTED_PROCESS_NAMES | parse_exclude_names(self.edt_process_eco_excludes.text()))
            else:
                seed = sorted(parse_exclude_names(self.edt_process_eco_excludes.text()))
            for nm in seed:
                lst.addItem(nm)
            lay.addWidget(lst, 1)

            row_add = QHBoxLayout()
            edt_item = QLineEdit()
            edt_item.setPlaceholderText("输入进程名，如 msedgewebview2.exe")
            row_add.addWidget(edt_item, 1)
            btn_add = QPushButton("➕ 添加")
            btn_upd = QPushButton("✏️ 修改选中")
            btn_del = QPushButton("🗑️ 删除选中")
            btn_rst = QPushButton("↩ 恢复默认")
            row_add.addWidget(btn_add)
            row_add.addWidget(btn_upd)
            row_add.addWidget(btn_del)
            row_add.addWidget(btn_rst)
            lay.addLayout(row_add)

            def _add():
                val = edt_item.text().strip().lower()
                if not val:
                    return
                for i in range(lst.count()):
                    if lst.item(i).text().strip().lower() == val:
                        lst.setCurrentRow(i)
                        return
                lst.addItem(val)
                edt_item.clear()

            def _upd():
                row = lst.currentRow()
                val = edt_item.text().strip().lower()
                if row >= 0 and val:
                    lst.item(row).setText(val)

            def _del():
                for item in lst.selectedItems():
                    lst.takeItem(lst.row(item))

            def _rst():
                lst.clear()
                for nm in sorted(PROTECTED_PROCESS_NAMES):
                    lst.addItem(nm)

            def _sync_input():
                it = lst.currentItem()
                if it is not None:
                    edt_item.setText(it.text())

            lst.currentItemChanged.connect(lambda cur, _prev: _sync_input())
            btn_add.clicked.connect(_add)
            btn_upd.clicked.connect(_upd)
            btn_del.clicked.connect(_del)
            btn_rst.clicked.connect(_rst)

            btns = QHBoxLayout()
            btns.addStretch(1)
            btn_ok = QPushButton("确定")
            btn_cancel = QPushButton("取消")
            btn_ok.clicked.connect(dlg.accept)
            btn_cancel.clicked.connect(dlg.reject)
            btns.addWidget(btn_ok)
            btns.addWidget(btn_cancel)
            lay.addLayout(btns)

            if dlg.exec() == QDialog.DialogCode.Accepted:
                names = [lst.item(i).text().strip().lower() for i in range(lst.count()) if lst.item(i).text().strip()]
                new_text = ", ".join(dict.fromkeys(names))
                self.edt_process_eco_excludes.setText(new_text)
                self.chk_process_eco_builtin.setChecked(False)
                self._log(f"📋 已更新 EcoQoS 白名单（{len(names)} 项，已关闭内置固定名单）；请点击「💾 保存并应用」生效")

        def _open_suspend_whitelist_dialog(self):
            dlg = SuspendWhitelistDialog(
                current_names=self.edt_process_suspend_names.text().strip(),
                parent=self,
            )
            if dlg.exec() == QDialog.DialogCode.Accepted:
                new_text = dlg.selected_names_text()
                self.edt_process_suspend_names.setText(new_text)
                self._log(
                    f"📋 已更新挂起白名单（{len(dlg.selected_names())} 项）：{new_text or '（空）'}；请点击「💾 保存并应用」生效"
                )

        def _sync_auto_toggle_btn(self, enabled: Optional[bool] = None):
            btn = getattr(self, "btn_toggle_auto", None)
            if btn is None:
                return
            on = bool(self.chk_enabled.isChecked() if enabled is None else enabled)
            if on:
                btn.setText("⏸ 停用自动切换")
                btn.setStyleSheet("background:#d97706;")
            else:
                btn.setText("▶ 开启自动切换")
                btn.setStyleSheet("background:#2563eb;")

        def _toggle_auto_switch_and_save(self):
            new_enabled = not bool(self.chk_enabled.isChecked())
            updated = dict(self.cfg)
            updated["enabled"] = new_enabled
            if new_enabled and (
                updated.get("normal_guid") == updated.get("low_guid") or not updated.get("low_guid")
            ):
                QMessageBox.warning(self, "设置", "请先创建低功耗计划，并让常规计划与低功耗计划不同")
                return
            if PowerPlanStore.save(updated):
                self.cfg = updated
                self.chk_enabled.blockSignals(True)
                self.chk_enabled.setChecked(new_enabled)
                self.chk_enabled.blockSignals(False)
                self._sync_auto_toggle_btn(new_enabled)
                _pmb.invalidate_power_mode_cache()
                if self.worker:
                    self.worker.update_config(self.cfg)
                self._update_schedule_preview()
                if new_enabled:
                    self._log("✅ 已开启后台自动切换（已自动持久化保存）")
                else:
                    self._log("⏸ 已停用后台自动切换（已自动持久化保存）")
            else:
                self._log("❌ 自动切换开关持久化失败")

        def _save(self):
            new_cfg = self._collect_cfg_from_ui()
            if new_cfg["enabled"] and (new_cfg["normal_guid"] == new_cfg["low_guid"] or not new_cfg["low_guid"]):
                QMessageBox.warning(self, "设置", "请先创建低功耗计划，并让常规计划与低功耗计划不同")
                return
            if PowerPlanStore.save(new_cfg):
                self.cfg = new_cfg
                _pmb.invalidate_power_mode_cache()
                if self.worker:
                    self.worker.update_config(self.cfg)
                    if not self.cfg.get("process_eco_enabled", True):
                        peco = getattr(self.worker, "_process_eco", None)
                        if peco is not None and peco.is_active():
                            peco.restore_all(reason="disabled")
                    psusp = getattr(self.worker, "_process_suspend", None)
                    if psusp is not None and psusp.is_active():
                        if not self.cfg.get("process_suspend_enabled", False):
                            psusp.resume_all(reason="disabled")
                        else:
                            psusp.sweep_and_sync(self.cfg.get("process_suspend_names", ""))
                self._refresh_eco_status_ui()
                self._update_schedule_preview()
                self._log("✅ 已保存并应用（TK / ATS 将自动同步最新策略）")
            else:
                self._log("❌ 保存失败")


    class SuspendWhitelistDialog(QDialog):
        """可视化挂起白名单选择器：实时采样运行中进程 CPU%(单核) 与内存占用，按高占用排序勾选。"""

        def __init__(
            self,
            current_names: str = "",
            parent=None,
            *,
            sample_fn: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
            auto_scan: bool = True,
        ):
            super().__init__(parent)
            from .process_eco_controller import (
                DEFAULT_SUSPEND_WHITELIST,
                format_suspend_names_list,
                get_suspend_protect_reason,
                parse_exclude_names,
            )
            self._fmt_names = format_suspend_names_list
            self._protect_reason = get_suspend_protect_reason
            self._parse_names = parse_exclude_names
            self._default_wl = DEFAULT_SUSPEND_WHITELIST
            self._sample_fn = sample_fn
            self._rows: List[Dict[str, Any]] = []
            self._checked_map: Dict[str, str] = {}
            for seg in str(current_names or "").replace(";", ",").replace("\n", ",").split(","):
                nm = seg.strip()
                if nm and not self._protect_reason(nm, ""):
                    self._checked_map.setdefault(nm.lower(), nm)
            self._updating_tbl = False
            self._scan_worker: Optional[_PowerTaskWorker] = None

            self.setWindowTitle("📋 选择挂起白名单进程（实时高占用检测）")
            self.setMinimumSize(700, 420)
            self.resize(840, 540)
            self.setStyleSheet(
                "QDialog{background:#0f172a;color:#e2e8f0;}QLabel,QCheckBox{color:#e2e8f0;}"
                "QPushButton{background:#1e40af;color:white;padding:5px 10px;border-radius:4px;}"
                "QLineEdit{background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:3px;padding:4px 8px;}"
                "QTableWidget{background:#1e293b;color:#e2e8f0;gridline-color:#334155;}"
                "QHeaderView::section{background:#334155;color:#e2e8f0;padding:4px;border:none;}"
            )
            self._build()
            _attach_dialog_geometry(self, "SuspendWhitelistDialog", 840, 540)
            if auto_scan:
                self.start_scan()

        def closeEvent(self, event):
            saver = getattr(self, "_ppm_geom_saver", None)
            if saver is not None:
                try:
                    saver.save()
                except Exception:
                    pass
            w = self._scan_worker
            if w is not None and w.isRunning():
                try:
                    w.finished_result.disconnect()
                except Exception:
                    pass
            super().closeEvent(event)

        def _build(self):
            lay = QVBoxLayout(self)
            lay.setContentsMargins(10, 10, 10, 10)
            lay.setSpacing(8)

            top1 = QHBoxLayout()
            top1.setSpacing(6)
            self.edt_search = QLineEdit()
            self.edt_search.setPlaceholderText("🔍 搜索进程名（如 TdxW / hexin / mainfree / chrome / xiadan）...")
            self.edt_search.textChanged.connect(self._render_table)
            top1.addWidget(self.edt_search, 1)
            self.btn_detect = QPushButton("🔍 实时检测高占用")
            self.btn_detect.setStyleSheet("background:#0f766e;")
            self.btn_detect.setToolTip("后台采样 0.8s 计算每个运行进程的 CPU%(单核) 与内存占用，按高占用从高到低排序")
            self.btn_detect.clicked.connect(self.start_scan)
            top1.addWidget(self.btn_detect)
            self.btn_add_manual = QPushButton("➕ 手动添加...")
            self.btn_add_manual.clicked.connect(self._on_add_manual)
            top1.addWidget(self.btn_add_manual)
            self.btn_reset_def = QPushButton("↺ 恢复默认")
            self.btn_reset_def.clicked.connect(self._on_reset_default)
            top1.addWidget(self.btn_reset_def)
            lay.addLayout(top1)

            top2 = QHBoxLayout()
            top2.setSpacing(12)
            self.chk_only_high_or_sel = QCheckBox("仅显示已选 / 高占用(CPU≥0.5% 或 推荐)")
            self.chk_only_high_or_sel.stateChanged.connect(self._render_table)
            top2.addWidget(self.chk_only_high_or_sel)
            self.chk_show_protected = QCheckBox("显示系统/下单受保护进程")
            self.chk_show_protected.setToolTip("搜索框有关键词时会自动匹配受保护进程，方便核验安全拦截原因")
            self.chk_show_protected.stateChanged.connect(self._render_table)
            top2.addWidget(self.chk_show_protected)
            top2.addStretch(1)
            lay.addLayout(top2)

            self.tbl_procs = QTableWidget(0, 6)
            self.tbl_procs.setHorizontalHeaderLabels(["勾选", "进程名", "CPU(%单核)", "内存(MB)", "实例", "状态 / 说明"])
            self.tbl_procs.verticalHeader().setVisible(False)
            self.tbl_procs.verticalHeader().setDefaultSectionSize(28)
            self.tbl_procs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            self.tbl_procs.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self.tbl_procs.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            hdr = self.tbl_procs.horizontalHeader()
            hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
            hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
            hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
            self.tbl_procs.setColumnWidth(0, 46)
            self.tbl_procs.setColumnWidth(1, 210)
            self.tbl_procs.itemChanged.connect(self._on_item_changed)
            lay.addWidget(self.tbl_procs, 1)

            self.lbl_status = QLabel("提示：点击「实时检测高占用」采样进程 CPU/内存；受保护进程（下单/系统/TK/ATS/异动联动）即使勾选也绝不挂起。")
            self.lbl_status.setStyleSheet("color:#94a3b8;")
            self.lbl_status.setWordWrap(True)
            lay.addWidget(self.lbl_status)

            bot = QHBoxLayout()
            self.btn_clear = QPushButton("清空勾选")
            self.btn_clear.setStyleSheet("background:#475569;")
            self.btn_clear.clicked.connect(self._on_clear_all)
            bot.addWidget(self.btn_clear)
            bot.addStretch(1)
            self.btn_cancel = QPushButton("取消")
            self.btn_cancel.setStyleSheet("background:#475569;")
            self.btn_cancel.clicked.connect(self.reject)
            bot.addWidget(self.btn_cancel)
            self.btn_ok = QPushButton("✅ 确定应用")
            self.btn_ok.setStyleSheet("background:#16a34a;")
            self.btn_ok.clicked.connect(self.accept)
            bot.addWidget(self.btn_ok)
            lay.addLayout(bot)

        def selected_names(self) -> List[str]:
            return [v for _k, v in sorted(self._checked_map.items(), key=lambda kv: kv[0])]

        def selected_names_text(self) -> str:
            return self._fmt_names(self._checked_map.values())

        def set_rows(self, rows: List[Dict[str, Any]]):
            self._rows = list(rows or [])
            self._render_table()
            self._update_status_summary()

        def start_scan(self):
            if self._scan_worker is not None and self._scan_worker.isRunning():
                return
            self.btn_detect.setEnabled(False)
            self.lbl_status.setText("⏳ 正在后台采样 0.8s 实时检测高 CPU / 内存占用进程（不阻塞界面）...")
            cur_wl = self.selected_names_text()

            def _work():
                if self._sample_fn is not None:
                    return self._sample_fn(cur_wl)
                from .process_eco_controller import (
                    aggregate_processes_for_suspend,
                    get_suspend_protect_reason,
                    sample_running_processes_for_suspend,
                )
                mon = _ProcessCpuSnapshotMonitor(top_n=1)
                entries_t0 = mon._collect_nt()
                if entries_t0 is not None:
                    t0 = time.monotonic()
                    time.sleep(0.8)
                    entries_t1 = mon._collect_nt()
                    t1 = time.monotonic()
                    if entries_t1:
                        # 仅按唯一进程名做一次轻量化路径探测（避开 psutil 双帧全遍历 9s+ 延迟）
                        exe_by_name: Dict[str, str] = {}
                        if os.name == "nt":
                            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                            k32.OpenProcess.restype = wintypes.HANDLE
                            k32.QueryFullProcessImageNameW.argtypes = [
                                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
                            ]
                            k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
                            k32.CloseHandle.argtypes = [wintypes.HANDLE]
                            k32.CloseHandle.restype = wintypes.BOOL
                            buf = ctypes.create_unicode_buffer(520)
                            for pid, _ct, nm, _cpu, _rss in entries_t1:
                                nl = nm.lower()
                                if pid <= 4 or nl in exe_by_name or get_suspend_protect_reason(nm, ""):
                                    continue
                                h = k32.OpenProcess(0x1000, False, int(pid))
                                if h:
                                    try:
                                        sz = wintypes.DWORD(len(buf))
                                        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                                            exe_by_name[nl] = buf.value
                                    finally:
                                        k32.CloseHandle(h)
                                else:
                                    exe_by_name[nl] = ""
                        snap0 = [
                            {"pid": p, "create_time": ct, "name": nm, "exe": exe_by_name.get(nm.lower(), ""), "cpu_total_s": cpu_s, "rss_mb": rss}
                            for p, ct, nm, cpu_s, rss in entries_t0
                        ]
                        snap1 = [
                            {"pid": p, "create_time": ct, "name": nm, "exe": exe_by_name.get(nm.lower(), ""), "cpu_total_s": cpu_s, "rss_mb": rss}
                            for p, ct, nm, cpu_s, rss in entries_t1
                        ]
                        return aggregate_processes_for_suspend(
                            snap0, snap1, max(t1 - t0, 1e-3), whitelist_names=cur_wl
                        )
                return sample_running_processes_for_suspend(sample_sec=0.8, whitelist_names=cur_wl)

            worker = _PowerTaskWorker(_work, self)

            def _done(res):
                self._scan_worker = None
                self.btn_detect.setEnabled(True)
                if isinstance(res, tuple) and len(res) == 2 and res[0] == "error":
                    self.lbl_status.setText(f"❌ 检测失败：{res[1]}")
                    return
                if isinstance(res, list):
                    self.set_rows(res)
                else:
                    self.lbl_status.setText("⚠️ 未获取到进程列表")

            worker.finished_result.connect(_done)
            self._scan_worker = worker
            worker.start()

        def _update_status_summary(self):
            running_cnt = sum(1 for r in self._rows if r.get("running"))
            high_cnt = sum(1 for r in self._rows if r.get("running") and not r.get("protected") and float(r.get("cpu_pct", 0.0)) >= 2.0)
            sel_cnt = len(self._checked_map)
            self.lbl_status.setText(
                f"✅ 检测完成：运行中 {running_cnt} 类进程（其中可挂起高占用 ≥2% 共 {high_cnt} 类） | 当前已勾选 {sel_cnt} 项"
            )

        def _render_table(self):
            from PyQt6.QtGui import QColor
            kw = self.edt_search.text().strip().lower()
            only_hi = self.chk_only_high_or_sel.isChecked()
            show_prot = self.chk_show_protected.isChecked() or bool(kw)

            visible: List[Dict[str, Any]] = []
            seen_keys = set()
            for r in self._rows:
                nl = str(r.get("name_lower") or str(r.get("name") or "").lower())
                if not nl:
                    continue
                seen_keys.add(nl)
                prot = bool(r.get("protected"))
                is_sel = (nl in self._checked_map) and not prot
                if kw and kw not in nl and kw not in str(r.get("exe") or "").lower():
                    continue
                if prot and not show_prot:
                    continue
                if only_hi and not (is_sel or (not prot and (float(r.get("cpu_pct", 0.0)) >= 0.5 or r.get("is_default")))):
                    continue
                visible.append(r)

            # 补充手动添加或当前已勾选但不在采样列表中的条目
            for nl, disp in self._checked_map.items():
                if nl in seen_keys:
                    continue
                if kw and kw not in nl:
                    continue
                reason = self._protect_reason(disp, "")
                visible.append({
                    "name": disp,
                    "name_lower": nl,
                    "cpu_pct": 0.0,
                    "rss_mb": 0.0,
                    "pid_count": 0,
                    "running": False,
                    "whitelisted": True,
                    "is_default": nl in self._parse_names(self._default_wl),
                    "protected": bool(reason),
                    "protect_reason": reason,
                    "exe": "",
                })

            self._updating_tbl = True
            try:
                self.tbl_procs.setRowCount(0)
                c_gray = QColor("#64748b")
                c_amber = QColor("#fbbf24")
                c_red = QColor("#f87171")
                c_green = QColor("#4ade80")
                for r in visible:
                    row = self.tbl_procs.rowCount()
                    self.tbl_procs.insertRow(row)
                    nm = str(r.get("name") or "")
                    nl = str(r.get("name_lower") or nm.lower())
                    prot = bool(r.get("protected"))
                    running = bool(r.get("running"))
                    cpu = float(r.get("cpu_pct") or 0.0)
                    rss = float(r.get("rss_mb") or 0.0)
                    cnt = int(r.get("pid_count") or 0)

                    chk = QTableWidgetItem("")
                    chk.setData(Qt.ItemDataRole.UserRole, nm)
                    if prot:
                        chk.setFlags(Qt.ItemFlag.ItemIsSelectable)
                        chk.setCheckState(Qt.CheckState.Unchecked)
                    else:
                        chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                        chk.setCheckState(Qt.CheckState.Checked if nl in self._checked_map else Qt.CheckState.Unchecked)
                    self.tbl_procs.setItem(row, 0, chk)

                    it_nm = QTableWidgetItem(nm)
                    if r.get("exe"):
                        it_nm.setToolTip(str(r["exe"]))
                    it_cpu = QTableWidgetItem(f"{cpu:.1f}" if running else "-")
                    it_cpu.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    it_rss = QTableWidgetItem(f"{rss:.0f}" if running else "-")
                    it_rss.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    it_cnt = QTableWidgetItem(str(cnt) if running else "-")
                    it_cnt.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                    tags: List[str] = []
                    if prot:
                        tags.append(f"🛡️ {r.get('protect_reason') or '受保护（禁挂起）'}")
                    else:
                        if r.get("is_default"):
                            tags.append("⭐ 推荐")
                        if not running:
                            tags.append("⚪ 未运行（已加入白名单）")
                        elif cpu >= 10.0:
                            tags.append("🔥 高占用")
                        elif cpu >= 2.0:
                            tags.append("⚠️ 较高占用")
                        else:
                            tags.append("可挂起")
                    it_st = QTableWidgetItem(" · ".join(tags))

                    for cell in (it_nm, it_cpu, it_rss, it_cnt, it_st):
                        cell.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                        if prot:
                            cell.setForeground(c_gray)

                    if not prot and running:
                        if cpu >= 10.0:
                            it_cpu.setForeground(c_red)
                        elif cpu >= 2.0:
                            it_cpu.setForeground(c_amber)
                        elif nl in self._checked_map:
                            it_st.setForeground(c_green)

                    self.tbl_procs.setItem(row, 1, it_nm)
                    self.tbl_procs.setItem(row, 2, it_cpu)
                    self.tbl_procs.setItem(row, 3, it_rss)
                    self.tbl_procs.setItem(row, 4, it_cnt)
                    self.tbl_procs.setItem(row, 5, it_st)
            finally:
                self._updating_tbl = False

        def _on_item_changed(self, item: QTableWidgetItem):
            if self._updating_tbl or item.column() != 0:
                return
            nm = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
            if not nm:
                return
            nl = nm.lower()
            if self._protect_reason(nm, ""):
                self._checked_map.pop(nl, None)
                return
            if item.checkState() == Qt.CheckState.Checked:
                self._checked_map[nl] = nm
            else:
                self._checked_map.pop(nl, None)
            self._update_status_summary()

        def _on_add_manual(self):
            txt, ok = QInputDialog.getText(self, "手动添加进程名", "输入进程名（多个可用逗号分隔，如 foo.exe）：")
            if not ok or not txt.strip():
                return
            blocked: List[str] = []
            added = 0
            for seg in txt.replace(";", ",").split(","):
                nm = seg.strip()
                if not nm:
                    continue
                if self._protect_reason(nm, ""):
                    blocked.append(nm)
                    continue
                self._checked_map[nm.lower()] = nm
                added += 1
            self._render_table()
            msg = f"➕ 已勾选 {added} 项"
            if blocked:
                msg += f"；已拦截受保护进程：{', '.join(blocked)}"
            self.lbl_status.setText(msg)

        def _on_reset_default(self):
            self._checked_map.clear()
            for seg in self._default_wl.split(","):
                nm = seg.strip()
                if nm:
                    self._checked_map[nm.lower()] = nm
            self._render_table()
            self._update_status_summary()

        def _on_clear_all(self):
            self._checked_map.clear()
            self._render_table()
            self._update_status_summary()

    class GpuPreferenceManagerDialog(QDialog):
        """第 0 层：软件核显/独显偏好可视化管理弹窗（直读/直写 HKCU UserGpuPreferences，免 UAC）。"""

        def __init__(
            self,
            parent=None,
            *,
            reg_ops: Optional[Any] = None,
            exists_fn: Optional[Callable[[str], bool]] = None,
            inspect_dgpu_fn: Optional[Callable[[], Dict[str, Any]]] = None,
            on_log: Optional[Callable[[str], None]] = None,
        ):
            super().__init__(parent)
            self._reg_ops = reg_ops
            self._exists_fn = exists_fn
            self._inspect_dgpu_fn = inspect_dgpu_fn or inspect_dgpu_usage
            self._on_log = on_log
            self._items: List[Dict[str, Any]] = []
            self._loading = False
            self.setWindowTitle("⚙️ 软件核显/独显偏好管理（UserGpuPreferences）")
            self.setMinimumSize(860, 460)
            self.setStyleSheet(
                "QDialog{background:#0f172a;color:#e2e8f0;}QLabel{color:#e2e8f0;}"
                "QPushButton{background:#1e40af;color:white;padding:5px 10px;border-radius:4px;}"
                "QTableWidget,QComboBox{background:#1e293b;color:#e2e8f0;gridline-color:#334155;}"
                "QComboBox{padding:2px 8px;min-height:24px;}"
                "QHeaderView::section{background:#334155;color:#e2e8f0;padding:4px;border:none;}"
            )
            self._combo_col_width = 205
            self._row_height = 36
            self._build()
            self.reload_items()
            _attach_dialog_geometry(self, "GpuPreferenceManagerDialog", 960, 520)

        def closeEvent(self, event):
            saver = getattr(self, "_ppm_geom_saver", None)
            if saver is not None:
                try:
                    saver.save()
                except Exception:
                    pass
            super().closeEvent(event)

        def _emit_tip(self, msg: str):
            self.lbl_status.setText(msg)
            if self._on_log is not None:
                try:
                    self._on_log(msg)
                except Exception:
                    pass

        def _build(self):
            lay = QVBoxLayout(self)
            top = QHBoxLayout()
            self.btn_pin_rec = QPushButton("⚡ 一键锁推荐常用软件走核显")
            self.btn_pin_rec.setStyleSheet("background:#0f766e;")
            self.btn_pin_rec.clicked.connect(self._on_pin_recommended)
            self.btn_add_exe = QPushButton("➕ 浏览添加 EXE...")
            self.btn_add_exe.clicked.connect(self._on_browse_add)
            self.btn_add_running = QPushButton("📋 从运行/占独显进程添加...")
            self.btn_add_running.clicked.connect(self._on_add_from_running)
            self.btn_refresh = QPushButton("🔄 刷新")
            self.btn_refresh.clicked.connect(self.reload_items)
            for b in (self.btn_pin_rec, self.btn_add_exe, self.btn_add_running, self.btn_refresh):
                top.addWidget(b)
            top.addStretch(1)
            lay.addLayout(top)

            self.tbl_prefs = QTableWidget(0, 4)
            self.tbl_prefs.setHorizontalHeaderLabels(["程序名", "GPU 偏好", "路径状态", "完整路径"])
            self.tbl_prefs.verticalHeader().setVisible(False)
            self.tbl_prefs.setWordWrap(False)
            self.tbl_prefs.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            self.tbl_prefs.setAlternatingRowColors(False)
            self.tbl_prefs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            self.tbl_prefs.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self.tbl_prefs.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

            probe = QComboBox()
            probe.setFont(self.font())
            probe.setStyleSheet("QComboBox{padding:2px 8px;min-height:24px;}")
            probe.addItem("🌿 节能核显 (iGPU)", 1)
            probe.addItem("🚀 高性能独显 (dGPU)", 2)
            probe.addItem("⚙️ 系统默认 (移除)", 0)
            probe_sz = probe.sizeHint()
            probe.deleteLater()
            self._combo_col_width = max(205, int(probe_sz.width()) + 26)
            self._row_height = max(36, int(probe_sz.height()) + 10)

            vhdr = self.tbl_prefs.verticalHeader()
            vhdr.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
            vhdr.setDefaultSectionSize(self._row_height)

            hdr = self.tbl_prefs.horizontalHeader()
            hdr.setMinimumSectionSize(76)
            hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
            hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
            hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
            self.tbl_prefs.setColumnWidth(0, 180)
            self.tbl_prefs.setColumnWidth(1, self._combo_col_width)
            lay.addWidget(self.tbl_prefs, 1)

            self.lbl_status = QLabel("提示：修改 HKCU UserGpuPreferences 免管理员权限，相关软件下次重启后生效。")
            self.lbl_status.setStyleSheet("color:#94a3b8;")
            self.lbl_status.setWordWrap(True)
            lay.addWidget(self.lbl_status)

            bot = QHBoxLayout()
            self.btn_remove = QPushButton("🗑 移除选中项")
            self.btn_remove.clicked.connect(self._on_remove_selected)
            self.btn_cleanup = QPushButton("🧹 清理无效路径")
            self.btn_cleanup.clicked.connect(self._on_cleanup_missing)
            self.btn_close = QPushButton("关闭")
            self.btn_close.clicked.connect(self.accept)
            bot.addWidget(self.btn_remove)
            bot.addWidget(self.btn_cleanup)
            bot.addStretch(1)
            bot.addWidget(self.btn_close)
            lay.addLayout(bot)

        def reload_items(self):
            from .display_eco_controller import list_user_gpu_preferences
            self._loading = True
            try:
                self._items = list_user_gpu_preferences(reg_ops=self._reg_ops, exists_fn=self._exists_fn)
                self.tbl_prefs.setRowCount(0)
                for row, it in enumerate(self._items):
                    self.tbl_prefs.insertRow(row)
                    nm_item = QTableWidgetItem(it["name"])
                    nm_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                    self.tbl_prefs.setItem(row, 0, nm_item)

                    cbo = QComboBox()
                    cbo.setMinimumWidth(0)
                    cbo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                    cbo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                    cbo.addItem("🌿 节能核显 (iGPU)", 1)
                    cbo.addItem("🚀 高性能独显 (dGPU)", 2)
                    cbo.addItem("⚙️ 系统默认 (移除)", 0)
                    idx = cbo.findData(it["preference"])
                    cbo.setCurrentIndex(idx if idx >= 0 else 2)
                    exe_path = it["exe_path"]
                    cbo.currentIndexChanged.connect(
                        lambda _i, p=exe_path, box=cbo: self._on_pref_changed(p, int(box.currentData()))
                    )
                    self.tbl_prefs.setCellWidget(row, 1, cbo)
                    self.tbl_prefs.setRowHeight(row, self._row_height)

                    st_txt = "✅ 有效" if it["exists"] else "⚠️ 不存在"
                    st_item = QTableWidgetItem(st_txt)
                    st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    st_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                    self.tbl_prefs.setItem(row, 2, st_item)

                    p_item = QTableWidgetItem(it["exe_path"])
                    p_item.setToolTip(it["exe_path"])
                    p_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                    self.tbl_prefs.setItem(row, 3, p_item)

                self.tbl_prefs.resizeColumnToContents(0)
                w0 = max(150, min(260, self.tbl_prefs.columnWidth(0) + 12))
                self.tbl_prefs.setColumnWidth(0, w0)
                if self.tbl_prefs.columnWidth(1) < self._combo_col_width:
                    self.tbl_prefs.setColumnWidth(1, self._combo_col_width)
                self.tbl_prefs.resizeColumnToContents(2)
                if self.tbl_prefs.columnWidth(2) < 84:
                    self.tbl_prefs.setColumnWidth(2, 84)
            finally:
                self._loading = False

        def _on_pref_changed(self, exe_path: str, pref: int):
            if self._loading:
                return
            from .display_eco_controller import set_user_gpu_preference
            ok, msg = set_user_gpu_preference(
                exe_path, pref, reg_ops=self._reg_ops, exists_fn=self._exists_fn
            )
            self._emit_tip(("✅ " if ok else "❌ ") + msg)
            if pref == 0 and ok:
                self.reload_items()

        def _on_pin_recommended(self):
            from .display_eco_controller import pin_apps_to_igpu
            res = pin_apps_to_igpu(
                reg_ops=self._reg_ops,
                inspect_dgpu_fn=self._inspect_dgpu_fn,
                exists_fn=self._exists_fn,
            )
            self._emit_tip(
                f"📌 已新锁定 {len(res.get('pinned', []))} 项、已存在 {len(res.get('already_pinned', []))} 项"
                "（相关软件下次重启后生效）"
            )
            self.reload_items()

        def _on_browse_add(self):
            exe_path, _ = QFileDialog.getOpenFileName(
                self, "选择要锁定核显的程序", "", "可执行文件 (*.exe)"
            )
            if not exe_path:
                return
            from .display_eco_controller import set_user_gpu_preference
            ok, msg = set_user_gpu_preference(
                exe_path, 1, reg_ops=self._reg_ops, exists_fn=self._exists_fn
            )
            self._emit_tip(("✅ " if ok else "❌ ") + msg)
            self.reload_items()

        def _on_add_from_running(self):
            from .display_eco_controller import list_candidate_gpu_apps, set_user_gpu_preference
            cands = list_candidate_gpu_apps(inspect_dgpu_fn=self._inspect_dgpu_fn)
            if not cands:
                self._emit_tip("ℹ️ 未发现可添加的非系统运行进程")
                return
            pick = QDialog(self)
            pick.setWindowTitle("选择运行中/占独显进程锁定到核显")
            pick.setMinimumSize(640, 380)
            pl = QVBoxLayout(pick)
            lst = QListWidget()
            for c in cands:
                tag = " [占独显]" if c["on_dgpu"] else (" [推荐]" if c["recommended"] else "")
                lst.addItem(f"{c['name']}{tag} — {c['exe_path']}")
                item = lst.item(lst.count() - 1)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if (c["on_dgpu"] or c["recommended"]) else Qt.CheckState.Unchecked)
                item.setData(Qt.ItemDataRole.UserRole, c["exe_path"])
            pl.addWidget(lst, 1)
            hb = QHBoxLayout()
            hb.addStretch(1)
            b_ok = QPushButton("📌 锁定所选为核显")
            b_ok.clicked.connect(pick.accept)
            b_cancel = QPushButton("取消")
            b_cancel.clicked.connect(pick.reject)
            hb.addWidget(b_ok)
            hb.addWidget(b_cancel)
            pl.addLayout(hb)
            if pick.exec() == QDialog.DialogCode.Accepted:
                cnt = 0
                for i in range(lst.count()):
                    it = lst.item(i)
                    if it.checkState() == Qt.CheckState.Checked:
                        exe = str(it.data(Qt.ItemDataRole.UserRole) or "")
                        ok, _ = set_user_gpu_preference(exe, 1, reg_ops=self._reg_ops, exists_fn=self._exists_fn)
                        if ok:
                            cnt += 1
                self._emit_tip(f"✅ 已将 {cnt} 个所选进程设为节能核显(iGPU)（下次重启后生效）")
                self.reload_items()

        def _on_remove_selected(self):
            row = self.tbl_prefs.currentRow()
            if not (0 <= row < len(self._items)):
                return
            exe = self._items[row]["exe_path"]
            from .display_eco_controller import delete_user_gpu_preference
            ok, msg = delete_user_gpu_preference(exe, reg_ops=self._reg_ops)
            self._emit_tip(("🗑 " if ok else "ℹ️ ") + msg)
            self.reload_items()

        def _on_cleanup_missing(self):
            from .display_eco_controller import cleanup_missing_gpu_preferences
            cnt = cleanup_missing_gpu_preferences(reg_ops=self._reg_ops, exists_fn=self._exists_fn)
            self._emit_tip(f"🧹 已清理 {cnt} 条无效路径记录" if cnt else "ℹ️ 没有发现无效路径记录")
            self.reload_items()

    class PowerOptimizeDialog(QDialog):
        """平台自适应优化：节能 / 高性能 两套推荐，可勾选后一键生成新计划(不改动原计划)"""

        def __init__(self, base_guid: Optional[str], on_created=None, parent=None, base_name: str = ""):
            super().__init__(parent)
            from PyQt6.QtWidgets import QTableWidget, QTableWidgetItem, QHeaderView
            from PyQt6.QtGui import QColor
            self._QTableWidgetItem = QTableWidgetItem
            self._QColor = QColor
            self.on_created = on_created
            self.base_guid = base_guid or get_active_scheme_guid()
            self.base_name = base_name or next((p["name"] for p in list_plans() if p["guid"] == self.base_guid), "当前计划")
            self.pf = detect_platform()
            self.catalog = build_tweak_catalog(self.pf)
            self.current: Dict[str, Optional[List[int]]] = {}
            self.setWindowTitle("🎯 平台自适应电源优化")
            self.resize(900, 560)
            self.setStyleSheet("QDialog{background:#0f172a;color:#e2e8f0;}QLabel,QCheckBox{color:#e2e8f0;}"
                               "QPushButton{background:#1e40af;color:white;padding:5px 12px;border-radius:4px;}"
                               "QTableWidget{background:#1e293b;color:#e2e8f0;gridline-color:#334155;}"
                               "QHeaderView::section{background:#334155;color:#e2e8f0;}"
                               "QComboBox,QPlainTextEdit{background:#1e293b;color:#e2e8f0;}")
            lay = QVBoxLayout(self)
            pf = self.pf
            lay.addWidget(QLabel(
                f"平台: {pf['cpu']}  |  {pf['vendor'].upper()}  |  {pf['threads']} 线程  |  "
                f"{'笔记本' if pf['laptop'] else '台式机'}  |  显卡: {'、'.join(pf['gpus']) or '未知'}"))
            adv = QPlainTextEdit()
            adv.setReadOnly(True)
            adv.setMaximumHeight(110)
            adv.setPlainText("\n".join("• " + t for t in platform_advice(pf)))
            lay.addWidget(adv)

            h = QHBoxLayout()
            h.addWidget(QLabel("优化目标:"))
            self.cbo_profile = QComboBox()
            self.cbo_profile.addItem("🌿 节能优化(闲置/7x24 低功耗，保留响应)", "eco")
            self.cbo_profile.addItem("🚀 高性能优化(交易/高负载，不拉满、保留能效)", "perf")
            self.cbo_profile.currentIndexChanged.connect(self._fill)
            h.addWidget(self.cbo_profile, 1)
            lay.addLayout(h)

            self.tbl = QTableWidget(0, 5)
            self.tbl.setHorizontalHeaderLabels(["应用", "项目", "当前值 (AC / DC)", "推荐值 (AC / DC)", "说明"])
            hh = self.tbl.horizontalHeader()
            hh.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
            self.tbl.setColumnWidth(0, 50)
            self.tbl.setColumnWidth(1, 200)
            self.tbl.setColumnWidth(2, 140)
            self.tbl.setColumnWidth(3, 140)
            self.tbl.verticalHeader().setVisible(False)
            lay.addWidget(self.tbl, 1)

            self.lbl_status = QLabel("")
            lay.addWidget(self.lbl_status)
            hb = QHBoxLayout()
            self.chk_activate = QCheckBox("生成后立即激活")
            hb.addWidget(self.chk_activate)
            hb.addStretch(1)
            b = QPushButton("✨ 生成优化计划(基于当前常规计划，不改动原计划)")
            b.setStyleSheet("background:#16a34a;")
            b.clicked.connect(self._apply)
            hb.addWidget(b)
            lay.addLayout(hb)

            self.current = read_current_values(self.base_guid, self.catalog) if self.base_guid else {}
            self._fill()
            _attach_dialog_geometry(self, "PowerOptimizeDialog", 760, 560)

        def closeEvent(self, event):
            saver = getattr(self, "_ppm_geom_saver", None)
            if saver is not None:
                try:
                    saver.save()
                except Exception:
                    pass
            super().closeEvent(event)

        def _fill(self):
            Item = self._QTableWidgetItem
            gray = self._QColor("#64748b")
            prof = self.cbo_profile.currentData()
            self.tbl.setRowCount(0)
            for tw in self.catalog:
                cur = self.current.get(tw["key"])
                r = self.tbl.rowCount()
                self.tbl.insertRow(r)
                rec = tw[prof]
                chk = Item()
                supported = cur is not None
                chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled if supported else Qt.ItemFlag.NoItemFlags)
                chk.setCheckState(Qt.CheckState.Checked if supported and cur != list(rec) else Qt.CheckState.Unchecked)
                self.tbl.setItem(r, 0, chk)
                cur_s = f"{fmt_value(tw, cur[0])} / {fmt_value(tw, cur[1])}" if cur else "本机不支持"
                row_texts = [tw["title"], cur_s, f"{fmt_value(tw, rec[0])} / {fmt_value(tw, rec[1])}", tw["why"]]
                for col, txt in enumerate(row_texts, start=1):
                    cell = Item(txt)
                    cell.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled if supported else Qt.ItemFlag.NoItemFlags)
                    if not supported:
                        cell.setForeground(gray)
                    self.tbl.setItem(r, col, cell)
                self.tbl.item(r, 1).setData(Qt.ItemDataRole.UserRole, tw["key"])
            self.lbl_status.setText("已勾选与当前值不同的项目；本机不支持的项目整行自动置灰。")

        def _apply(self):
            prof = self.cbo_profile.currentData()
            by_key = {tw["key"]: tw for tw in self.catalog}
            items = []
            for r in range(self.tbl.rowCount()):
                if self.tbl.item(r, 0).checkState() == Qt.CheckState.Checked:
                    tw = by_key[self.tbl.item(r, 1).data(Qt.ItemDataRole.UserRole)]
                    ac, dc = tw[prof]
                    items.append((tw["sub"], tw["setting"], int(ac), int(dc)))
            if not items:
                QMessageBox.information(self, "优化", "没有勾选任何项目")
                return
            name = "管理器-节能优化" if prof == "eco" else "管理器-高性能优化"
            if self.base_guid:
                backup_plan(self.base_guid, self.base_name, f"生成 {name} 前自动备份", dedup_if_same=True)
            new, ok, bad = apply_tweaks_to_new_plan(self.base_guid or BALANCED_GUID, name, items)
            if not new:
                self.lbl_status.setText("❌ 生成失败: " + "; ".join(bad))
                return
            act_note = ""
            if self.chk_activate.isChecked():
                act_ok = set_active_scheme_guid(new)
                act_note = "（已激活）" if act_ok else "（激活失败，请手动切换）"
            self.lbl_status.setText(f"✅ 已生成计划「{name}」{act_note}: 成功 {len(ok)} 项，跳过 {len(bad)} 项")
            if self.on_created:
                self.on_created(prof, new)

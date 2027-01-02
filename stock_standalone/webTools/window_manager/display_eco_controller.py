# -*- coding: utf-8 -*-
"""
双屏节能与独显(dGPU)四层递进自动释放控制器（方案 B）

功能架构：
- 第 0 层（源头根治，免 UAC）：HKCU UserGpuPreferences 写入 GpuPreference=1; 将常驻应用锁至核显(AMD 610M)。
- 第 1 层（无拔线切仅内屏，免 UAC）：SetDisplayConfig(SDC_TOPOLOGY_INTERNAL) + 可选内屏降 60Hz + 切屏前快照。
- 第 2 层（零唤醒 D0/D3 检测 + 温和释放，免 UAC）：cfgmgr32.dll 读取 DEVPKEY_Device_PowerData，
  仅当仍停留在 D0 时才按需调用 nvidia-smi，并仅结束无状态系统 UWP 宿主（可选温和重启 explorer.exe）。
- 第 3 层（可选进阶，一次性 UAC 注册计划任务）：通过 pnputil /restart-device 触发 WDDM DEVICE_REMOVED 软复位，
  将顽固停留在 D0 的 RTX 独显强制送入 D3Cold 0W。
- 恢复闭环：物理外接屏在位预检 → SetDisplayConfig(SDC_TOPOLOGY_EXTEND) → 还原刷新率 → 联动拓扑与窗口布局归位。
- 防震荡：切屏后 10s 伪输入屏蔽（防光标跳变误触发唤醒回弹）+ 60s 冷却 + 线程互斥锁。
"""
from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ==============================================================================
# 常量与安全校验
# ==============================================================================
RESET_DGPU_TASK_NAME = "WindowManager_ResetDGPU"
RETURN_CONSOLE_TASK_NAME = "WindowManager_ReturnConsole"
RESTART_DWM_TASK_NAME = "WindowManager_RestartDWM"
DEFAULT_INTERNAL_DEVICE = r"\\.\DISPLAY1"

STATELESS_SHELL_EXES = frozenset({
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "textinputhost.exe",
    "shellexperiencehost.exe",
})

DEFAULT_IGPU_PIN_NAMES = (
    "Weixin.exe",
    "WeChatAppEx.exe",
    "Antigravity.exe",
    "hexin.exe",
    "HxExternal.exe",
    "WindowsTerminal.exe",
    "instock_MonitorTK_Nuita.exe",
    "ATS_Terminal_Nuitka.exe",
    "manage_window_layout.exe",
    "TdxW.exe",
    "chrome.exe",
    "msedge.exe",
)

_NVIDIA_INSTANCE_RE = re.compile(r"^PCI\\VEN_10DE&[A-Za-z0-9_&\\\-]+$", re.IGNORECASE)
_DISPLAY_CLASS_GUID = "{4d36e968-e325-11ce-bfc1-08002be10318}"
_USER_GPU_PREFS_SUBKEY = r"Software\Microsoft\DirectX\UserGpuPreferences"

# Win32 DisplayConfig 常量
_QDC_ALL_PATHS = 0x00000001
_QDC_ONLY_ACTIVE_PATHS = 0x00000002
_SDC_TOPOLOGY_INTERNAL = 0x00000001
_SDC_TOPOLOGY_CLONE = 0x00000002
_SDC_TOPOLOGY_EXTEND = 0x00000004
_SDC_TOPOLOGY_EXTERNAL = 0x00000008
_SDC_APPLY = 0x00000080
_DISPLAYCONFIG_OUTPUT_TECH_INTERNAL = 0x80000000
_DISPLAYCONFIG_OUTPUT_TECH_DISPLAYPORT_EMBEDDED = 11
_DISPLAYCONFIG_OUTPUT_TECH_UDI_EMBEDDED = 13
_INTERNAL_TECHS = {
    _DISPLAYCONFIG_OUTPUT_TECH_INTERNAL,
    _DISPLAYCONFIG_OUTPUT_TECH_DISPLAYPORT_EMBEDDED,
    _DISPLAYCONFIG_OUTPUT_TECH_UDI_EMBEDDED,
}

# Win32 CfgMgr32 常量
_CR_SUCCESS = 0
_CM_LOCATE_DEVNODE_NORMAL = 0
_CM_GETIDLIST_FILTER_PRESENT = 0x00000100
_DEVPROP_TYPE_BINARY = 0x00001003

_CACHED_DGPU_INSTANCE_ID: Optional[str] = None
_DGPU_CACHE_CHECKED = False


def _decode(b: bytes) -> str:
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", errors="replace")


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


def validate_nvidia_instance_id(instance_id: str) -> bool:
    """严格校验 NVIDIA PCI 实例 ID，拒绝任何命令注入字符。"""
    s = str(instance_id or "").strip()
    if not s or len(s) > 200:
        return False
    return bool(_NVIDIA_INSTANCE_RE.match(s))


def parse_cm_power_data(raw: bytes) -> str:
    """解析 Win32 CM_POWER_DATA 字节流，返回 D0/D1/D2/D3/unknown。"""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 8:
        return "unknown"
    try:
        _size, power_state = struct.unpack_from("<II", raw, 0)
        return {
            1: "D0",
            2: "D1",
            3: "D2",
            4: "D3",
        }.get(int(power_state), "unknown")
    except Exception:
        return "unknown"


def parse_process_entries(entries: List[str]) -> List[Tuple[str, Optional[int]]]:
    """将 ['explorer.exe(10704)', 'SearchHost.exe(11372)'] 解析为 [(lower_name, pid), ...]。"""
    parsed: List[Tuple[str, Optional[int]]] = []
    for item in entries or []:
        s = str(item or "").strip()
        if not s:
            continue
        m = re.match(r"^(.+?)\((\d+)\)$", s)
        if m:
            parsed.append((m.group(1).strip().lower(), int(m.group(2))))
        else:
            parsed.append((s.lower(), None))
    return parsed


# ==============================================================================
# 状态持久化
# ==============================================================================
class DisplayEcoStateStore:
    """双屏节能切换状态原子持久化（按主机名隔离）。"""

    DEFAULT_STATE: Dict[str, Any] = {
        "auto_switched_to_internal": False,
        "switched_at": 0.0,
        "saved_topology_file": "",
        "saved_layout_scheme": "",
        "saved_internal_device": DEFAULT_INTERNAL_DEVICE,
        "saved_internal_hz": 0,
        "last_action": "",
        "last_dgpu_state": "unknown",
        "last_dgpu_checked_at": 0.0,
        "last_dgpu_holders": [],
    }

    @classmethod
    def state_path(cls) -> Path:
        root = _resolve_app_root()
        d = Path(root) / "data"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            d = Path.home() / ".power_plan_manager"
            d.mkdir(parents=True, exist_ok=True)
        return d / "display_eco_state.json"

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
                    return dict(cls.DEFAULT_STATE, **data)
        except Exception as exc:
            logger.debug(f"[DisplayEco] 读取状态失败: {exc}")
        return dict(cls.DEFAULT_STATE)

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
            merged = dict(cls.DEFAULT_STATE, **(state or {}))
            full["machines"][h] = merged
            tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
            return True
        except Exception as exc:
            logger.warning(f"[DisplayEco] 保存状态失败: {exc}")
            return False

    @classmethod
    def clear_switched_flag(cls, path: Optional[Path] = None, host: Optional[str] = None) -> bool:
        cur = cls.load(path=path, host=host)
        cur["auto_switched_to_internal"] = False
        cur["saved_internal_hz"] = 0
        return cls.save(cur, path=path, host=host)


# ==============================================================================
# 第 2 层底层：cfgmgr32 零唤醒独显电源状态读取
# ==============================================================================
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", _GUID),
        ("pid", wintypes.ULONG),
    ]


def _make_devpropkey(guid_str: str, pid: int) -> _DEVPROPKEY:
    import uuid as _uuid
    u = _uuid.UUID(guid_str)
    g = _GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    k = _DEVPROPKEY()
    k.fmtid = g
    k.pid = pid
    return k


_DEVPKEY_DEVICE_POWER_DATA = _make_devpropkey("a45c254e-df1c-4efd-8020-67d146a850e0", 32)
_DEVPKEY_DEVICE_CLASS_GUID = _make_devpropkey("a45c254e-df1c-4efd-8020-67d146a850e0", 10)


def _get_devnode_property(dev_inst: int, prop_key: _DEVPROPKEY) -> Optional[Tuple[int, bytes]]:
    try:
        cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)
        cfgmgr32.CM_Get_DevNode_PropertyW.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(_DEVPROPKEY),
            ctypes.POINTER(wintypes.ULONG),
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.POINTER(wintypes.ULONG),
            wintypes.ULONG,
        ]
        cfgmgr32.CM_Get_DevNode_PropertyW.restype = wintypes.DWORD
        prop_type = wintypes.ULONG(0)
        buf_size = wintypes.ULONG(0)
        cfgmgr32.CM_Get_DevNode_PropertyW(
            dev_inst, ctypes.byref(prop_key), ctypes.byref(prop_type), None, ctypes.byref(buf_size), 0
        )
        if buf_size.value == 0:
            return None
        buf = (ctypes.c_ubyte * buf_size.value)()
        cr = cfgmgr32.CM_Get_DevNode_PropertyW(
            dev_inst, ctypes.byref(prop_key), ctypes.byref(prop_type), buf, ctypes.byref(buf_size), 0
        )
        if cr != _CR_SUCCESS:
            return None
        return int(prop_type.value), bytes(buf[: buf_size.value])
    except Exception:
        return None


def find_nvidia_dgpu_instance_id(*, force_refresh: bool = False, runner: Optional[Callable[..., Any]] = None) -> Optional[str]:
    """零唤醒查找 NVIDIA 独立显卡 PnP InstanceId（内存缓存）。"""
    global _CACHED_DGPU_INSTANCE_ID, _DGPU_CACHE_CHECKED
    if _DGPU_CACHE_CHECKED and not force_refresh and runner is None:
        return _CACHED_DGPU_INSTANCE_ID

    found: Optional[str] = None
    if os.name == "nt" and runner is None:
        try:
            cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)
            cfgmgr32.CM_Get_Device_ID_List_SizeW.argtypes = [
                ctypes.POINTER(wintypes.ULONG), wintypes.LPCWSTR, wintypes.ULONG
            ]
            cfgmgr32.CM_Get_Device_ID_List_SizeW.restype = wintypes.DWORD
            cfgmgr32.CM_Get_Device_ID_ListW.argtypes = [
                wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG
            ]
            cfgmgr32.CM_Get_Device_ID_ListW.restype = wintypes.DWORD
            cfgmgr32.CM_Locate_DevNodeW.argtypes = [
                ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.ULONG
            ]
            cfgmgr32.CM_Locate_DevNodeW.restype = wintypes.DWORD

            buf_len = wintypes.ULONG(0)
            if cfgmgr32.CM_Get_Device_ID_List_SizeW(ctypes.byref(buf_len), None, _CM_GETIDLIST_FILTER_PRESENT) == _CR_SUCCESS and buf_len.value > 0:
                buf = ctypes.create_unicode_buffer(buf_len.value)
                if cfgmgr32.CM_Get_Device_ID_ListW(None, buf, buf_len.value, _CM_GETIDLIST_FILTER_PRESENT) == _CR_SUCCESS:
                    raw_ids = ctypes.wstring_at(buf, buf_len.value).split("\x00")
                    for dev_id in raw_ids:
                        if not dev_id.upper().startswith("PCI\\VEN_10DE&"):
                            continue
                        dev_inst = wintypes.DWORD(0)
                        if cfgmgr32.CM_Locate_DevNodeW(ctypes.byref(dev_inst), dev_id, _CM_LOCATE_DEVNODE_NORMAL) != _CR_SUCCESS:
                            continue
                        prop = _get_devnode_property(dev_inst.value, _DEVPKEY_DEVICE_CLASS_GUID)
                        if prop is not None:
                            _pt, val = prop
                            # DEVPKEY_Device_ClassGuid is a 16-byte GUID
                            if len(val) == 16:
                                import uuid as _uuid
                                guid_str = "{" + str(_uuid.UUID(bytes_le=val)) + "}"
                                if guid_str.lower() == _DISPLAY_CLASS_GUID:
                                    found = dev_id
                                    break
        except Exception as exc:
            logger.debug(f"[DisplayEco] CfgMgr32 查找独显失败，尝试 pnputil 兜底: {exc}")

    if found is None:
        try:
            run_fn = runner or subprocess.run
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            p = run_fn(
                ["pnputil", "/enum-devices", "/class", "Display", "/connected"],
                capture_output=True, timeout=5, creationflags=flags,
            )
            if p.returncode == 0:
                txt = _decode(p.stdout or b"")
                for line in txt.splitlines():
                    m = re.search(r"(PCI\\VEN_10DE&[^\s]+)", line, re.IGNORECASE)
                    if m and validate_nvidia_instance_id(m.group(1)):
                        found = m.group(1).strip()
                        break
        except Exception as exc:
            logger.debug(f"[DisplayEco] pnputil 查找独显失败: {exc}")

    if runner is None:
        _CACHED_DGPU_INSTANCE_ID = found
        _DGPU_CACHE_CHECKED = True
    return found


def get_dgpu_power_state(instance_id: Optional[str] = None) -> Dict[str, Any]:
    """零唤醒读取 NVIDIA 独显电源状态（D0/D3/unknown），耗时 <1ms，无需管理员权限。"""
    inst_id = instance_id or find_nvidia_dgpu_instance_id()
    if not inst_id:
        return {"available": False, "instance_id": "", "state": "unknown", "sleeping": False}
    if os.name != "nt":
        return {"available": False, "instance_id": inst_id, "state": "unknown", "sleeping": False}
    try:
        cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)
        cfgmgr32.CM_Locate_DevNodeW.argtypes = [
            ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.ULONG
        ]
        cfgmgr32.CM_Locate_DevNodeW.restype = wintypes.DWORD
        dev_inst = wintypes.DWORD(0)
        if cfgmgr32.CM_Locate_DevNodeW(ctypes.byref(dev_inst), inst_id, _CM_LOCATE_DEVNODE_NORMAL) != _CR_SUCCESS:
            return {"available": False, "instance_id": inst_id, "state": "unknown", "sleeping": False}
        prop = _get_devnode_property(dev_inst.value, _DEVPKEY_DEVICE_POWER_DATA)
        if prop is None:
            return {"available": False, "instance_id": inst_id, "state": "unknown", "sleeping": False}
        _ptype, raw = prop
        st = parse_cm_power_data(raw)
        return {
            "available": True,
            "instance_id": inst_id,
            "state": st,
            "sleeping": (st == "D3"),
        }
    except Exception as exc:
        logger.debug(f"[DisplayEco] 读取独显电源状态异常: {exc}")
        return {"available": False, "instance_id": inst_id, "state": "unknown", "sleeping": False}


# ==============================================================================
# 第 0 层：源头核显锁定（HKCU UserGpuPreferences）
# ==============================================================================
class _WinRegOps:
    @staticmethod
    def read_value(subkey: str, name: str) -> Optional[str]:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, name)
                return str(val)
        except FileNotFoundError:
            return None
        except Exception:
            return None

    @staticmethod
    def write_value(subkey: str, name: str, value: str) -> bool:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(value))
        return True

    @staticmethod
    def delete_value(subkey: str, name: str) -> bool:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, name)
            return True
        except FileNotFoundError:
            return False

    @staticmethod
    def enum_values(subkey: str) -> List[Tuple[str, str]]:
        import winreg
        out: List[Tuple[str, str]] = []
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as k:
                count = winreg.QueryInfoKey(k)[1]
                for i in range(count):
                    name, val, _ = winreg.EnumValue(k, i)
                    out.append((str(name), str(val)))
        except FileNotFoundError:
            return []
        except Exception:
            return out
        return out


def parse_gpu_preference_value(raw: str) -> int:
    """解析 UserGpuPreferences 值：1=核显(节能), 2=独显(高性能), 0=系统默认。"""
    s = str(raw or "").lower()
    if "gpupreference=1" in s:
        return 1
    if "gpupreference=2" in s:
        return 2
    return 0


def list_user_gpu_preferences(
    *,
    reg_ops: Optional[Any] = None,
    exists_fn: Optional[Callable[[str], bool]] = None,
) -> List[Dict[str, Any]]:
    """枚举当前用户 HKCU UserGpuPreferences 中的所有软件 GPU 偏好条目。"""
    ops = reg_ops or _WinRegOps
    check_exists = exists_fn or os.path.exists
    items: List[Dict[str, Any]] = []
    for exe_path, raw_val in ops.enum_values(_USER_GPU_PREFS_SUBKEY):
        p = str(exe_path or "").strip()
        if not p:
            continue
        items.append({
            "exe_path": p,
            "name": os.path.basename(p) or p,
            "preference": parse_gpu_preference_value(raw_val),
            "raw": str(raw_val or ""),
            "exists": bool(check_exists(p)),
        })
    items.sort(key=lambda x: x["name"].lower())
    return items


def set_user_gpu_preference(
    exe_path: str,
    pref: int,
    *,
    reg_ops: Optional[Any] = None,
    exists_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[bool, str]:
    """设置单个程序的 GPU 偏好：1=核显, 2=独显, 0=移除（恢复系统默认）。"""
    ops = reg_ops or _WinRegOps
    check_exists = exists_fn or os.path.exists
    p = str(exe_path or "").strip()
    if not p:
        return False, "可执行文件路径为空"
    if p.lower().startswith("c:\\windows\\"):
        return False, "安全保护：不允许修改 C:\\Windows\\ 系统目录程序"
    p_int = int(pref)
    if p_int == 0:
        deleted = bool(ops.delete_value(_USER_GPU_PREFS_SUBKEY, p))
        return True, (f"已移除 {os.path.basename(p)}（恢复系统默认）" if deleted else f"{os.path.basename(p)} 原先未配置")
    if p_int not in (1, 2):
        return False, f"不支持的 GPU 偏好值: {pref}"
    if not check_exists(p):
        return False, f"文件不存在: {p}"
    try:
        ops.write_value(_USER_GPU_PREFS_SUBKEY, p, f"GpuPreference={p_int};")
        label = "节能核显(iGPU)" if p_int == 1 else "高性能独显(dGPU)"
        return True, f"已将 {os.path.basename(p)} 设为 {label}（下次重启该软件生效）"
    except Exception as exc:
        return False, f"写入注册表失败: {exc}"


def delete_user_gpu_preference(
    exe_path: str,
    *,
    reg_ops: Optional[Any] = None,
) -> Tuple[bool, str]:
    ops = reg_ops or _WinRegOps
    p = str(exe_path or "").strip()
    if not p:
        return False, "路径为空"
    try:
        ok = bool(ops.delete_value(_USER_GPU_PREFS_SUBKEY, p))
        return ok, (f"已移除 {os.path.basename(p)}" if ok else "未找到该条目")
    except Exception as exc:
        return False, f"移除失败: {exc}"


def cleanup_missing_gpu_preferences(
    *,
    reg_ops: Optional[Any] = None,
    exists_fn: Optional[Callable[[str], bool]] = None,
) -> int:
    ops = reg_ops or _WinRegOps
    removed = 0
    for item in list_user_gpu_preferences(reg_ops=ops, exists_fn=exists_fn):
        if not item["exists"]:
            if ops.delete_value(_USER_GPU_PREFS_SUBKEY, item["exe_path"]):
                removed += 1
    return removed


def _canonicalize_exe_path(path_str: str) -> str:
    """将 Windows 8.3 短路径（如 ATS_NU~1）规范化为完整长路径，避免同一 EXE 重复写入。"""
    p = str(path_str or "").strip()
    if not p:
        return ""
    if "~" in p and os.name == "nt":
        try:
            buf_len = 520
            buf = ctypes.create_unicode_buffer(buf_len)
            ret = ctypes.windll.kernel32.GetLongPathNameW(p, buf, buf_len)
            if ret > buf_len:
                buf = ctypes.create_unicode_buffer(ret + 1)
                ret = ctypes.windll.kernel32.GetLongPathNameW(p, buf, ret + 1)
            if ret > 0 and buf.value:
                p = buf.value
        except Exception:
            pass
    try:
        return os.path.normpath(p)
    except Exception:
        return p


def _is_ephemeral_unpack_exe(path_str: str) -> bool:
    """判断路径是否位于 TEMP/TMP 下的一次性随机解压目录（保留 ATS_Nuitka 等固定缓存目录）。"""
    pl = _norm_lower_path(path_str)
    if not pl:
        return False
    temp_roots = _collect_temp_roots(dict(os.environ))
    for tr in temp_roots:
        if _is_under_dir(pl, tr) and pl != tr:
            rel = pl[len(tr):].lstrip("\\/")
            for part in rel.split("\\"):
                if not part:
                    continue
                if _RE_TEMP_MEI_DIR.match(part) or _RE_TEMP_ONEFILE_DIR.match(part):
                    return True
    return False


def list_candidate_gpu_apps(
    *,
    inspect_dgpu_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """汇总当前运行中的非系统软件（优先标出正在占用独显与常用推荐软件）。"""
    dgpu_names = set()
    dgpu_pids = set()
    if inspect_dgpu_fn is not None:
        try:
            diag = inspect_dgpu_fn()
            if isinstance(diag, dict) and diag.get("processes"):
                for nm, pid in parse_process_entries(diag["processes"]):
                    dgpu_names.add(nm)
                    if pid is not None:
                        dgpu_pids.add(pid)
        except Exception:
            pass
    default_lower = {n.lower() for n in DEFAULT_IGPU_PIN_NAMES}
    found: Dict[str, Dict[str, Any]] = {}
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "name", "exe"]):
            try:
                pid = proc.info.get("pid")
                nm = str(proc.info.get("name") or "")
                exe = _canonicalize_exe_path(str(proc.info.get("exe") or ""))
                if not exe or exe.lower().startswith("c:\\windows\\") or _is_ephemeral_unpack_exe(exe):
                    continue
                key = exe.lower()
                on_dgpu = (pid in dgpu_pids) or (nm.lower() in dgpu_names)
                rec = nm.lower() in default_lower
                if key not in found:
                    found[key] = {
                        "exe_path": exe,
                        "name": nm or os.path.basename(exe),
                        "on_dgpu": bool(on_dgpu),
                        "recommended": bool(rec),
                    }
                elif on_dgpu:
                    found[key]["on_dgpu"] = True
            except Exception:
                continue
    except Exception:
        pass
    items = list(found.values())
    items.sort(key=lambda x: (not x["on_dgpu"], not x["recommended"], x["name"].lower()))
    return items


def _collect_running_target_exes(names: Tuple[str, ...]) -> List[str]:
    lower_set = {n.lower() for n in names}
    found: List[str] = []
    seen = set()
    try:
        import psutil
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                nm = str(proc.info.get("name") or "").lower()
                exe = _canonicalize_exe_path(str(proc.info.get("exe") or ""))
                if nm in lower_set and exe and not _is_ephemeral_unpack_exe(exe) and exe.lower() not in seen:
                    seen.add(exe.lower())
                    found.append(exe)
            except Exception:
                continue
    except Exception:
        pass
    return found


def pin_apps_to_igpu(
    exe_paths: Optional[List[str]] = None,
    *,
    include_running_defaults: bool = True,
    include_dgpu_processes: bool = True,
    force: bool = False,
    reg_ops: Optional[Any] = None,
    inspect_dgpu_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    exists_fn: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """将目标/常驻/占用独显的非系统软件写入 HKCU UserGpuPreferences = GpuPreference=1;（节能核显）。"""
    ops = reg_ops or _WinRegOps
    check_exists = exists_fn or os.path.exists
    candidates: List[str] = []
    seen_lower = set()

    def _add(p: str) -> None:
        ps = _canonicalize_exe_path(p)
        if not ps:
            return
        pl = ps.lower()
        if pl in seen_lower:
            return
        if pl.startswith("c:\\windows\\"):
            return
        if _is_ephemeral_unpack_exe(ps):
            return
        if not check_exists(ps):
            return
        seen_lower.add(pl)
        candidates.append(ps)

    for p in exe_paths or []:
        _add(p)

    if include_running_defaults:
        for p in _collect_running_target_exes(DEFAULT_IGPU_PIN_NAMES):
            _add(p)

    if include_dgpu_processes and inspect_dgpu_fn is not None:
        try:
            diag = inspect_dgpu_fn()
            if isinstance(diag, dict) and diag.get("processes"):
                parsed = parse_process_entries(diag["processes"])
                pids = [pid for nm, pid in parsed if pid and nm not in STATELESS_SHELL_EXES and nm != "explorer.exe"]
                if pids:
                    import psutil
                    for pid in pids:
                        try:
                            _add(psutil.Process(pid).exe())
                        except Exception:
                            continue
        except Exception:
            pass

    pinned: List[str] = []
    already_pinned: List[str] = []
    skipped_high_perf: List[str] = []
    errors: List[str] = []

    for exe in candidates:
        try:
            cur = ops.read_value(_USER_GPU_PREFS_SUBKEY, exe)
            if cur is not None:
                if "gpupreference=1" in cur.lower():
                    already_pinned.append(exe)
                    continue
                if "gpupreference=2" in cur.lower() and not force:
                    skipped_high_perf.append(exe)
                    continue
            ops.write_value(_USER_GPU_PREFS_SUBKEY, exe, "GpuPreference=1;")
            pinned.append(exe)
        except Exception as exc:
            errors.append(f"{os.path.basename(exe)}: {exc}")

    return {
        "pinned": pinned,
        "already_pinned": already_pinned,
        "skipped_high_perf": skipped_high_perf,
        "errors": errors,
    }


# ==============================================================================
# 第 1 层：无拔线切屏、外接屏物理在位检测与内屏刷新率调节
# ==============================================================================
class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", ctypes.c_long)]


class _DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
    _fields_ = [
        ("adapterId", _LUID),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("statusFlags", wintypes.UINT),
    ]


class _DISPLAYCONFIG_RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", wintypes.UINT), ("Denominator", wintypes.UINT)]


class _DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
    _fields_ = [
        ("adapterId", _LUID),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("rotation", wintypes.UINT),
        ("scaling", wintypes.UINT),
        ("refreshRate", _DISPLAYCONFIG_RATIONAL),
        ("scanLineOrdering", wintypes.UINT),
        ("targetAvailable", wintypes.BOOL),
        ("statusFlags", wintypes.UINT),
    ]


class _DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", _DISPLAYCONFIG_PATH_SOURCE_INFO),
        ("targetInfo", _DISPLAYCONFIG_PATH_TARGET_INFO),
        ("flags", wintypes.UINT),
    ]


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmPositionX", ctypes.c_long),
        ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


def _query_display_paths(flags: int) -> List[_DISPLAYCONFIG_PATH_INFO]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetDisplayConfigBufferSizes.argtypes = [
        wintypes.UINT, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)
    ]
    user32.GetDisplayConfigBufferSizes.restype = ctypes.c_long
    user32.QueryDisplayConfig.argtypes = [
        wintypes.UINT,
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(_DISPLAYCONFIG_PATH_INFO),
        ctypes.POINTER(wintypes.UINT),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    user32.QueryDisplayConfig.restype = ctypes.c_long

    num_paths = wintypes.UINT(0)
    num_modes = wintypes.UINT(0)
    if user32.GetDisplayConfigBufferSizes(flags, ctypes.byref(num_paths), ctypes.byref(num_modes)) != 0:
        return []
    if num_paths.value == 0:
        return []
    paths = (_DISPLAYCONFIG_PATH_INFO * num_paths.value)()
    # DISPLAYCONFIG_MODE_INFO size is 64 bytes on Windows
    modes_buf = ctypes.create_string_buffer(max(1, num_modes.value) * 64)
    rc = user32.QueryDisplayConfig(
        flags, ctypes.byref(num_paths), paths, ctypes.byref(num_modes), modes_buf, None
    )
    if rc != 0:
        return []
    return list(paths[: num_paths.value])


def turn_off_monitor() -> bool:
    """非阻塞关闭显示器背光（SC_MONITORPOWER = 2），动键鼠即可瞬间点亮。"""
    if os.name != "nt":
        return False
    try:
        # HWND_BROADCAST=0xFFFF, WM_SYSCOMMAND=0x0112, SC_MONITORPOWER=0xF170, POWER_OFF=2
        return bool(ctypes.windll.user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2))
    except Exception:
        return False


def is_workstation_locked() -> bool:
    """零唤醒精准检测当前会话是否处于锁屏态（WTSINFOEXW.SessionFlags: 0=锁定, 1=解锁）。"""
    if os.name != "nt":
        return False
    try:
        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wts.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        buf_ptr = ctypes.c_void_p()
        bytes_ret = wintypes.DWORD(0)
        # WTS_CURRENT_SERVER_HANDLE=0, WTS_CURRENT_SESSION=0xFFFFFFFF, WTSSessionInfoEx=25
        ok = wts.WTSQuerySessionInformationW(
            0, 0xFFFFFFFF, 25, ctypes.byref(buf_ptr), ctypes.byref(bytes_ret)
        )
        if not ok or not buf_ptr.value:
            return False
        try:
            if bytes_ret.value < 20:
                return False
            raw = (ctypes.c_ubyte * 20).from_address(buf_ptr.value)
            level = ctypes.c_uint32.from_buffer(raw, 0).value
            session_flags = ctypes.c_int32.from_buffer(raw, 16).value
            return level == 1 and session_flags == 0
        finally:
            wts.WTSFreeMemory(buf_ptr)
    except Exception:
        return False


def get_session_state() -> str:
    """精准检测当前 Windows 会话三态：'local_active' | 'rdp_active' | 'disconnected'。"""
    if os.name != "nt":
        return "local_active"
    try:
        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wts.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wts.WTSFreeMemory.restype = None

        buf = ctypes.c_void_p()
        sz = wintypes.DWORD(0)
        # WTS_CURRENT_SERVER_HANDLE=0, WTS_CURRENT_SESSION=0xFFFFFFFF, WTSConnectState=8
        ok = bool(wts.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 8, ctypes.byref(buf), ctypes.byref(sz)))
        conn_state = -1
        if ok and buf.value:
            try:
                conn_state = int(ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value)
            finally:
                wts.WTSFreeMemory(buf)
        # WTSDisconnected = 4（RDP 已断开或会话切换过渡态）
        if conn_state == 4:
            return "disconnected"
        if bool(ctypes.windll.user32.GetSystemMetrics(0x1000)):
            return "rdp_active"
        return "local_active"
    except Exception:
        return "local_active"


def is_remote_session() -> bool:
    """检测当前是否处于活跃的 Windows 远程桌面（RDP）会话。"""
    return get_session_state() == "rdp_active"


def query_display_topology() -> Dict[str, Any]:
    """检测当前活跃屏幕数、内外屏活动状态与外接显示器物理在位状态。"""
    if os.name != "nt":
        return {
            "active_count": 1,
            "has_external_connected": False,
            "internal_active": True,
            "external_active": False,
        }
    try:
        active_paths = _query_display_paths(_QDC_ONLY_ACTIVE_PATHS)
        all_paths = _query_display_paths(_QDC_ALL_PATHS)
        active_count = len(active_paths)
        internal_active = False
        external_active = False
        for p in active_paths:
            tech = int(p.targetInfo.outputTechnology) & 0xFFFFFFFF
            if tech in _INTERNAL_TECHS:
                internal_active = True
            else:
                external_active = True
        has_ext = external_active
        if not has_ext:
            for p in all_paths:
                if not p.targetInfo.targetAvailable:
                    continue
                tech = int(p.targetInfo.outputTechnology) & 0xFFFFFFFF
                if tech not in _INTERNAL_TECHS:
                    has_ext = True
                    break
        if active_count <= 0:
            active_count = 1
        if not internal_active and not external_active:
            internal_active = True
        return {
            "active_count": active_count,
            "has_external_connected": has_ext,
            "internal_active": internal_active,
            "external_active": external_active,
        }
    except Exception as exc:
        logger.debug(f"[DisplayEco] QueryDisplayConfig 异常，回退 EnumDisplayMonitors: {exc}")
        try:
            cnt = int(ctypes.windll.user32.GetSystemMetrics(80))  # SM_CMONITORS
            return {
                "active_count": max(1, cnt),
                "has_external_connected": cnt >= 2,
                "internal_active": True,
                "external_active": cnt >= 2,
            }
        except Exception:
            return {
                "active_count": 1,
                "has_external_connected": False,
                "internal_active": True,
                "external_active": False,
            }


def switch_display_topology(mode: str, *, runner: Optional[Callable[..., Any]] = None) -> Tuple[bool, str]:
    """切换显示拓扑：mode='internal'（仅内屏）、'extend'（扩展多屏）、'external'（仅外屏）或 'clone'（复制）。"""
    m = str(mode or "").strip().lower()
    if m == "internal":
        sdc_flag = _SDC_APPLY | _SDC_TOPOLOGY_INTERNAL
        ds_arg = "/internal"
    elif m == "extend":
        sdc_flag = _SDC_APPLY | _SDC_TOPOLOGY_EXTEND
        ds_arg = "/extend"
    elif m == "external":
        sdc_flag = _SDC_APPLY | _SDC_TOPOLOGY_EXTERNAL
        ds_arg = "/external"
    elif m == "clone":
        sdc_flag = _SDC_APPLY | _SDC_TOPOLOGY_CLONE
        ds_arg = "/clone"
    else:
        return False, f"不支持的显示模式: {mode}"

    if os.name == "nt" and runner is None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetDisplayConfig.argtypes = [
                wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.UINT
            ]
            user32.SetDisplayConfig.restype = ctypes.c_long
            rc = user32.SetDisplayConfig(0, None, 0, None, sdc_flag)
            if rc == 0:
                return True, f"SetDisplayConfig({m}) 成功"
        except Exception as exc:
            logger.debug(f"[DisplayEco] SetDisplayConfig 异常，回退 DisplaySwitch: {exc}")

    try:
        run_fn = runner or subprocess.run
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kw: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
        if runner is None:
            kw["env"] = _clean_env_for_external_launch()
        p = run_fn(["DisplaySwitch.exe", ds_arg], **kw)
        if p.returncode == 0:
            return True, f"DisplaySwitch.exe {ds_arg} 成功"
        return False, f"DisplaySwitch.exe {ds_arg} 返回码 {p.returncode}"
    except Exception as exc:
        return False, f"切换显示模式失败: {exc}"


def get_display_refresh_rate(device_name: str = DEFAULT_INTERNAL_DEVICE) -> Optional[int]:
    if os.name != "nt":
        return None
    try:
        dm = _DEVMODEW()
        dm.dmSize = ctypes.sizeof(_DEVMODEW)
        if ctypes.WinDLL("user32").EnumDisplaySettingsW(device_name, -1, ctypes.byref(dm)):
            hz = int(dm.dmDisplayFrequency)
            return hz if hz > 0 else None
    except Exception:
        pass
    return None


def set_display_refresh_rate(device_name: str, target_hz: int) -> bool:
    if os.name != "nt" or not device_name or target_hz <= 0:
        return False
    try:
        user32 = ctypes.WinDLL("user32")
        dm = _DEVMODEW()
        dm.dmSize = ctypes.sizeof(_DEVMODEW)
        if not user32.EnumDisplaySettingsW(device_name, -1, ctypes.byref(dm)):
            return False
        cur_w, cur_h, cur_hz = int(dm.dmPelsWidth), int(dm.dmPelsHeight), int(dm.dmDisplayFrequency)
        if cur_hz == int(target_hz):
            return True
        supported = set()
        idx = 0
        while user32.EnumDisplaySettingsW(device_name, idx, ctypes.byref(dm)):
            if int(dm.dmPelsWidth) == cur_w and int(dm.dmPelsHeight) == cur_h:
                supported.add(int(dm.dmDisplayFrequency))
            idx += 1
        if int(target_hz) not in supported:
            return False
        user32.EnumDisplaySettingsW(device_name, -1, ctypes.byref(dm))
        dm.dmDisplayFrequency = int(target_hz)
        dm.dmFields = 0x00400000  # DM_DISPLAYFREQUENCY
        rc = user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(dm), None, 0, None)
        return rc == 0
    except Exception:
        return False


# ==============================================================================
# 第 2 层：温和释放系统无状态外壳残留
# ==============================================================================
def _default_kill_pid(pid: int) -> bool:
    try:
        import psutil
        psutil.Process(int(pid)).terminate()
        return True
    except Exception:
        return False


_CONDITIONAL_FROZEN_ENV_KEYS = frozenset({
    "pythonhome",
    "pythonpath",
    "qt_plugin_path",
    "qml2_import_path",
    "tcl_library",
    "tk_library",
})

_RE_TEMP_MEI_DIR = re.compile(r"^_mei\d+$")
_RE_TEMP_ONEFILE_DIR = re.compile(r"^onefile_\d+")


def _norm_lower_path(raw: str) -> str:
    text = str(raw or "").strip().strip('"')
    if not text:
        return ""
    try:
        norm = os.path.normpath(text.replace("/", "\\"))
    except Exception:
        norm = text.replace("/", "\\")
    return norm.lower().rstrip("\\/")


def _is_under_dir(path_low: str, dir_low: str) -> bool:
    if not path_low or not dir_low:
        return False
    return path_low == dir_low or path_low.startswith(dir_low + "\\")


def _collect_temp_roots(env: Dict[str, str]) -> List[str]:
    roots: List[str] = []
    for k, v in env.items():
        if str(k).lower() in ("temp", "tmp"):
            norm = _norm_lower_path(v)
            if norm and norm not in roots:
                roots.append(norm)
    return roots


def _detect_frozen_unpack_dirs(
    env: Dict[str, str],
    temp_roots: Optional[List[str]] = None,
) -> List[str]:
    """自动识别 PyInstaller 与 Nuitka 打包运行时的临时解压目录。"""
    dirs: List[str] = []

    def _add(p: str) -> None:
        norm = _norm_lower_path(p)
        if norm and norm not in dirs:
            dirs.append(norm)

    _add(getattr(sys, "_MEIPASS", "") or "")
    has_nuitka_env = False
    for k, v in env.items():
        kl = str(k).lower()
        if kl in ("_meipass", "_meipass2", "_pyi_application_home_dir"):
            _add(v)
        elif kl.startswith("nuitka_"):
            has_nuitka_env = True

    is_frozen_or_nuitka = (
        globals().get("__compiled__") is not None
        or bool(getattr(sys, "frozen", False))
        or has_nuitka_env
    )
    if is_frozen_or_nuitka:
        roots = _collect_temp_roots(env) if temp_roots is None else temp_roots
        if roots:
            try:
                import sys_utils
                base_path = _norm_lower_path(str(sys_utils.get_base_path() or ""))
                if base_path and any(_is_under_dir(base_path, r) for r in roots):
                    _add(base_path)
            except Exception:
                pass

    return dirs


def _is_frozen_temp_path(
    path_str: str,
    unpack_dirs: List[str],
    temp_roots: List[str],
) -> bool:
    """判断路径是否属于打包器临时解压目录（避免误删用户全局环境变量与普通 PATH）。"""
    pl = _norm_lower_path(path_str)
    if not pl:
        return False
    for ud in unpack_dirs:
        if _is_under_dir(pl, ud):
            return True
    for tr in temp_roots:
        if _is_under_dir(pl, tr) and pl != tr:
            rel = pl[len(tr):].lstrip("\\/")
            for part in rel.split("\\"):
                if not part:
                    continue
                if (
                    _RE_TEMP_MEI_DIR.match(part)
                    or _RE_TEMP_ONEFILE_DIR.match(part)
                    or "nuitka" in part
                ):
                    return True
    return False


def _clean_env_for_external_launch(
    base_env: Optional[Dict[str, str]] = None,
    *,
    unpack_dirs: Optional[List[str]] = None,
) -> Dict[str, str]:
    """剔除 PyInstaller / Nuitka 注入的临时解压环境变量，防止污染 explorer.exe 等外部系统进程。

    仅返回净化后的环境副本，绝不修改当前进程 ``os.environ``。
    """
    src = dict(os.environ if base_env is None else base_env)
    temp_roots = _collect_temp_roots(src)
    detected_unpack = _detect_frozen_unpack_dirs(src, temp_roots=temp_roots)
    if unpack_dirs:
        for ud in unpack_dirs:
            norm = _norm_lower_path(ud)
            if norm and norm not in detected_unpack:
                detected_unpack.append(norm)

    cleaned: Dict[str, str] = {}
    for k, v in src.items():
        kl = str(k).lower()
        if kl in ("_meipass", "_meipass2") or kl.startswith("_pyi_") or kl.startswith("nuitka_"):
            continue
        if kl in _CONDITIONAL_FROZEN_ENV_KEYS:
            kept = [
                seg for seg in str(v or "").split(os.pathsep)
                if seg.strip() and not _is_frozen_temp_path(seg, detected_unpack, temp_roots)
            ]
            if kept:
                cleaned[k] = os.pathsep.join(kept)
            continue
        if kl == "path":
            parts = [
                seg for seg in str(v or "").split(os.pathsep)
                if seg.strip() and not _is_frozen_temp_path(seg, detected_unpack, temp_roots)
            ]
            cleaned[k] = os.pathsep.join(parts)
        else:
            cleaned[k] = v
    return cleaned


def _is_explorer_running() -> bool:
    try:
        import psutil
        for proc in psutil.process_iter(["name"]):
            try:
                if str(proc.info.get("name") or "").lower() == "explorer.exe":
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def _default_restart_explorer() -> bool:
    try:
        clean_env = _clean_env_for_external_launch()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/F", "/IM", "explorer.exe"],
            capture_output=True, timeout=5, creationflags=flags, env=clean_env,
        )
        # 优先等待 Windows AutoRestartShell 自动拉起干净的 explorer.exe（父进程为 winlogon，零污染）
        for _ in range(3):
            time.sleep(0.5)
            if _is_explorer_running():
                return True
        # 若系统未自动拉起，使用净化后的环境与绝对路径独立启动 explorer.exe
        explorer_exe = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "explorer.exe")
        detach_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [explorer_exe],
            env=clean_env,
            close_fds=True,
            creationflags=detach_flags,
        )
        return True
    except Exception:
        return False


def release_dgpu_shell_holders(
    processes: List[str],
    *,
    allow_restart_explorer: bool = False,
    kill_pid_fn: Optional[Callable[[int], bool]] = None,
    restart_explorer_fn: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """仅释放无状态 Windows 系统 UWP 宿主（可选温和重启 explorer.exe），绝不强杀用户业务软件。"""
    kill_fn = kill_pid_fn or _default_kill_pid
    restart_fn = restart_explorer_fn or _default_restart_explorer
    killed: List[str] = []
    skipped_user_apps: List[str] = []
    explorer_found = False
    explorer_restarted = False

    for name_lower, pid in parse_process_entries(processes):
        if name_lower in STATELESS_SHELL_EXES and pid is not None:
            if kill_fn(pid):
                killed.append(f"{name_lower}({pid})")
        elif name_lower == "explorer.exe":
            explorer_found = True
        else:
            skipped_user_apps.append(f"{name_lower}({pid})" if pid is not None else name_lower)

    if explorer_found and allow_restart_explorer:
        explorer_restarted = bool(restart_fn())

    return {
        "killed": killed,
        "explorer_found": explorer_found,
        "explorer_restarted": explorer_restarted,
        "skipped_user_apps": skipped_user_apps,
    }


# ==============================================================================
# 第 3 层（方案 B 进阶）：一次性免弹窗提权计划任务 pnputil /restart-device
# ==============================================================================
def is_reset_dgpu_task_registered(runner: Optional[Callable[..., Any]] = None) -> bool:
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        kw: Dict[str, Any] = {"capture_output": True, "timeout": 5, "creationflags": flags}
        if runner is None:
            kw["env"] = _clean_env_for_external_launch()
        p = run_fn(["schtasks", "/Query", "/TN", RESET_DGPU_TASK_NAME], **kw)
        return p.returncode == 0
    except Exception:
        return False


def _default_is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def register_reset_dgpu_task(
    instance_id: Optional[str] = None,
    *,
    elevate_fn: Optional[Callable[[str, str], int]] = None,
) -> Tuple[bool, str]:
    """弹一次 UAC 注册仅限指定 RTX 独显 /restart-device 的免弹窗计划任务。"""
    inst_id = instance_id or find_nvidia_dgpu_instance_id()
    if not inst_id or not validate_nvidia_instance_id(inst_id):
        return False, f"未检测到合法的 NVIDIA 独显实例 ID: {inst_id or '空'}"
    # 使用 Windows 11 原生 conhost.exe --headless 无窗宿主运行 pnputil，保留当前用户权限免管理员 /Run 同时 0 黑框
    tr_cmd = f'conhost.exe --headless pnputil.exe /restart-device "{inst_id}"'
    params = (
        f'/Create /TN "{RESET_DGPU_TASK_NAME}" '
        f'/TR "{tr_cmd.replace(chr(34), chr(92) + chr(34))}" '
        f'/SC ONCE /ST 00:00 /RL HIGHEST /F'
    )
    try:
        if elevate_fn is not None:
            rc = int(elevate_fn("schtasks.exe", params))
        else:
            rc = int(ctypes.windll.shell32.ShellExecuteW(None, "runas", "schtasks.exe", params, None, 0))
        if rc > 32:
            return True, (
                f"已请求 UAC 注册无窗免弹窗任务「{RESET_DGPU_TASK_NAME}」（conhost --headless，目标: {inst_id}），"
                "请确认弹窗并稍后查看状态。"
            )
        return False, f"UAC 注册取消或失败 (返回码 {rc})"
    except Exception as exc:
        return False, f"注册计划任务异常: {exc}"


def run_reset_dgpu_task(
    instance_id: Optional[str] = None,
    *,
    is_admin_fn: Optional[Callable[[], bool]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, str]:
    """静默触发 WDDM 独显软复位（管理员直调 pnputil，非管理员走预注册任务零弹窗）。"""
    check_admin = is_admin_fn or _default_is_admin
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if check_admin():
            inst_id = instance_id or find_nvidia_dgpu_instance_id()
            if not inst_id or not validate_nvidia_instance_id(inst_id):
                return False, f"独显实例 ID 校验失败: {inst_id or '空'}"
            kw: Dict[str, Any] = {"capture_output": True, "timeout": 20, "creationflags": flags}
            if runner is None:
                kw["env"] = _clean_env_for_external_launch()
            p = run_fn(["pnputil.exe", "/restart-device", inst_id], **kw)
            if p.returncode == 0:
                return True, f"已执行 pnputil /restart-device {inst_id}"
            return False, f"pnputil 返回码 {p.returncode}: {_decode((p.stdout or b'') + (p.stderr or b'')).strip()}"
        kw2: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
        if runner is None:
            kw2["env"] = _clean_env_for_external_launch()
        p = run_fn(["schtasks.exe", "/Run", "/TN", RESET_DGPU_TASK_NAME], **kw2)
        if p.returncode == 0:
            return True, f"已静默触发计划任务 {RESET_DGPU_TASK_NAME}"
        return False, f"触发任务 {RESET_DGPU_TASK_NAME} 失败 (返回码 {p.returncode})"
    except Exception as exc:
        return False, f"独显软复位异常: {exc}"


# ==============================================================================
# 第 3.5 层（方案 A）：RDP 断开态自动切回物理控制台并锁屏（SYSTEM 无窗计划任务）
# ==============================================================================
def _encode_ps_b64(script: str) -> str:
    return base64.b64encode(str(script).encode("utf-16le")).decode("ascii")


def build_return_console_inner_ps_script() -> str:
    """仅当不存在任何 Active（运行中/活动）会话时，将 Disc（断开/已断开）会话切回 console。"""
    # 兼容英文与中文 Windows 的 quser 输出（如 'Disc' vs '断开'，'Active' vs '运行中'）
    return (
        "$ErrorActionPreference='SilentlyContinue';"
        "$lines=& \"$env:SystemRoot\\System32\\quser.exe\" 2>$null;"
        "if(-not $lines){exit 0};"
        "foreach($ln in $lines){if($ln -match '\\s(Active|运行中|活动)(\\s|$)'){exit 0}};"
        "$sid=$null;"
        "foreach($ln in $lines){if($ln -match '\\s(\\d+)\\s+(Disc|断开|已断开)(\\s|$)'){$sid=$Matches[1];break}};"
        "if($sid){& \"$env:SystemRoot\\System32\\tscon.exe\" $sid /dest:console | Out-Null}"
    )


def build_return_console_task_arguments() -> str:
    b64 = _encode_ps_b64(build_return_console_inner_ps_script())
    return (
        f"--headless powershell.exe -NoProfile -NonInteractive "
        f"-WindowStyle Hidden -EncodedCommand {b64}"
    )


def build_register_return_console_ps_script(user_sid: Optional[str] = None) -> str:
    """注册 SYSTEM 无窗任务，并给当前用户授予 GRGX（免管理员 /Query 与 /Run）。"""
    arg = build_return_console_task_arguments()
    sid_expr = (
        f"$userSid='{user_sid}';"
        if user_sid
        else "$userSid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
    )
    return (
        "$ErrorActionPreference='Stop';"
        f"{sid_expr}"
        "$p=New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest;"
        "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew;"
        f"$a=New-ScheduledTaskAction -Execute 'conhost.exe' -Argument '{arg}';"
        f"Register-ScheduledTask -TaskName '{RETURN_CONSOLE_TASK_NAME}' -Action $a -Principal $p -Settings $s -Force | Out-Null;"
        "$svc=New-Object -ComObject Schedule.Service;$svc.Connect();"
        f"$t=$svc.GetFolder('\\').GetTask('{RETURN_CONSOLE_TASK_NAME}');"
        "$sddl=$t.GetSecurityDescriptor(4);"
        "if($sddl -and ($sddl -notlike \"*$userSid*\")){"
        "$sddl=$sddl+\"(A;;GRGX;;;$userSid)\";"
        "$t.SetSecurityDescriptor($sddl,0)}"
    )


def lock_workstation() -> bool:
    """锁定当前用户会话屏幕（必须在用户交互会话内调用，防 tscon 后桌面暴露）。"""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.user32.LockWorkStation())
    except Exception:
        return False


def is_return_console_task_registered(runner: Optional[Callable[..., Any]] = None) -> bool:
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        kw: Dict[str, Any] = {"capture_output": True, "timeout": 5, "creationflags": flags}
        if runner is None:
            kw["env"] = _clean_env_for_external_launch()
        p = run_fn(["schtasks", "/Query", "/TN", RETURN_CONSOLE_TASK_NAME], **kw)
        return p.returncode == 0
    except Exception:
        return False


def register_return_console_task(
    *,
    hwnd: Optional[int] = None,
    elevate_fn: Optional[Callable[[str, str], int]] = None,
) -> Tuple[bool, str]:
    """弹一次 UAC 注册无窗 SYSTEM 归位任务 WindowManager_ReturnConsole（自动授予当前用户执行权）。"""
    reg_b64 = _encode_ps_b64(build_register_return_console_ps_script())
    params = f"-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand {reg_b64}"
    try:
        if elevate_fn is not None:
            rc = int(elevate_fn("powershell.exe", params))
        else:
            parent_hwnd = int(hwnd) if hwnd else None
            rc = int(ctypes.windll.shell32.ShellExecuteW(parent_hwnd, "runas", "powershell.exe", params, None, 0))
        if rc > 32:
            return True, (
                f"已请求 UAC 注册无窗 RDP 归位任务「{RETURN_CONSOLE_TASK_NAME}」（conhost --headless / SYSTEM + 锁屏保护），"
                "请确认弹窗并稍后查看状态。"
            )
        return False, f"UAC 注册取消或失败 (返回码 {rc})"
    except Exception as exc:
        return False, f"注册归位任务异常: {exc}"


def run_return_console_task(runner: Optional[Callable[..., Any]] = None) -> Tuple[bool, str]:
    """静默触发 WindowManager_ReturnConsole，将无操作 Disc 会话切回物理控制台。"""
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        kw: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
        if runner is None:
            kw["env"] = _clean_env_for_external_launch()
        p = run_fn(["schtasks.exe", "/Run", "/TN", RETURN_CONSOLE_TASK_NAME], **kw)
        if p.returncode == 0:
            return True, f"已静默触发计划任务 {RETURN_CONSOLE_TASK_NAME}"
        return False, f"触发任务 {RETURN_CONSOLE_TASK_NAME} 失败 (返回码 {p.returncode})"
    except Exception as exc:
        return False, f"触发归位任务异常: {exc}"


# ==============================================================================
# 低功耗自愈：dwm.exe 异常空转自动重启计划任务（SYSTEM 无窗 + 用户 GRGX 执行权）
# ==============================================================================
def build_register_restart_dwm_ps_script(user_sid: Optional[str] = None) -> str:
    """注册仅执行 taskkill.exe /F /IM dwm.exe 的无窗 SYSTEM 任务，并授予当前用户 GRGX。"""
    sid_expr = (
        f"$userSid='{user_sid}';"
        if user_sid
        else "$userSid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
    )
    return (
        "$ErrorActionPreference='Stop';"
        f"{sid_expr}"
        "$p=New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest;"
        "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew;"
        "$a=New-ScheduledTaskAction -Execute 'conhost.exe' -Argument '--headless taskkill.exe /F /IM dwm.exe';"
        f"Register-ScheduledTask -TaskName '{RESTART_DWM_TASK_NAME}' -Action $a -Principal $p -Settings $s -Force | Out-Null;"
        "$svc=New-Object -ComObject Schedule.Service;$svc.Connect();"
        f"$t=$svc.GetFolder('\\').GetTask('{RESTART_DWM_TASK_NAME}');"
        "$sddl=$t.GetSecurityDescriptor(4);"
        "if($sddl -and ($sddl -notlike \"*$userSid*\")){"
        "$sddl=$sddl+\"(A;;GRGX;;;$userSid)\";"
        "$t.SetSecurityDescriptor($sddl,0)}"
    )


def is_restart_dwm_task_registered(runner: Optional[Callable[..., Any]] = None) -> bool:
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        kw: Dict[str, Any] = {"capture_output": True, "timeout": 5, "creationflags": flags}
        if runner is None:
            kw["env"] = _clean_env_for_external_launch()
        p = run_fn(["schtasks", "/Query", "/TN", RESTART_DWM_TASK_NAME], **kw)
        return p.returncode == 0
    except Exception:
        return False


def register_restart_dwm_task(
    *,
    hwnd: Optional[int] = None,
    elevate_fn: Optional[Callable[[str, str], int]] = None,
) -> Tuple[bool, str]:
    """弹一次 UAC 注册无窗 SYSTEM DWM 自愈任务 WindowManager_RestartDWM（授予当前用户执行权）。"""
    reg_b64 = _encode_ps_b64(build_register_restart_dwm_ps_script())
    params = f"-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand {reg_b64}"
    try:
        if elevate_fn is not None:
            rc = int(elevate_fn("powershell.exe", params))
        else:
            parent_hwnd = int(hwnd) if hwnd else None
            rc = int(ctypes.windll.shell32.ShellExecuteW(parent_hwnd, "runas", "powershell.exe", params, None, 0))
        if rc > 32:
            return True, (
                f"已请求 UAC 注册无窗 DWM 自愈任务「{RESTART_DWM_TASK_NAME}」（conhost --headless / SYSTEM），"
                "请确认弹窗并稍后查看状态。"
            )
        return False, f"UAC 注册取消或失败 (返回码 {rc})"
    except Exception as exc:
        return False, f"注册 DWM 自愈任务异常: {exc}"


def run_restart_dwm_task(
    *,
    is_admin_fn: Optional[Callable[[], bool]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, str]:
    """静默重启异常空转的 dwm.exe（管理员直调 taskkill，非管理员走预注册任务零弹窗）。"""
    check_admin = is_admin_fn or _default_is_admin
    run_fn = runner or subprocess.run
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if check_admin():
            kw: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
            if runner is None:
                kw["env"] = _clean_env_for_external_launch()
            p = run_fn(["taskkill.exe", "/F", "/IM", "dwm.exe"], **kw)
            if p.returncode == 0:
                return True, "已执行 taskkill /F /IM dwm.exe"
            return False, f"taskkill 返回码 {p.returncode}: {_decode((p.stdout or b'') + (p.stderr or b'')).strip()}"
        kw2: Dict[str, Any] = {"capture_output": True, "timeout": 10, "creationflags": flags}
        if runner is None:
            kw2["env"] = _clean_env_for_external_launch()
        p = run_fn(["schtasks.exe", "/Run", "/TN", RESTART_DWM_TASK_NAME], **kw2)
        if p.returncode == 0:
            return True, f"已静默触发计划任务 {RESTART_DWM_TASK_NAME}"
        return False, f"触发任务 {RESTART_DWM_TASK_NAME} 失败 (返回码 {p.returncode})"
    except Exception as exc:
        return False, f"重启 dwm.exe 异常: {exc}"


# ==============================================================================
# 总控编排器
# ==============================================================================
def _default_save_topology() -> Tuple[bool, str]:
    try:
        from .core import save_display_configuration
        return save_display_configuration()
    except Exception as exc:
        return False, str(exc)


def _default_restore_topology(filepath: str) -> Tuple[bool, str]:
    try:
        from .core import restore_display_configuration
        return restore_display_configuration(filepath)
    except Exception as exc:
        return False, str(exc)


class DisplayEcoController:
    """四层递进双屏节能与独显自动释放编排器（支持全量依赖注入以便离线单测）。"""

    SWITCH_GRACE_SEC = 10.0
    SWITCH_COOLDOWN_SEC = 60.0

    def __init__(
        self,
        *,
        state_path: Optional[Path] = None,
        query_topology_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        switch_topology_fn: Optional[Callable[[str], Tuple[bool, str]]] = None,
        get_dgpu_state_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        inspect_dgpu_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        release_shell_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        is_task_registered_fn: Optional[Callable[[], bool]] = None,
        run_reset_task_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
        is_return_console_registered_fn: Optional[Callable[[], bool]] = None,
        run_return_console_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
        lock_workstation_fn: Optional[Callable[[], bool]] = None,
        is_workstation_locked_fn: Optional[Callable[[], bool]] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
        save_topology_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
        restore_topology_fn: Optional[Callable[[str], Tuple[bool, str]]] = None,
        get_refresh_fn: Optional[Callable[[str], Optional[int]]] = None,
        set_refresh_fn: Optional[Callable[[str, int], bool]] = None,
        get_active_layout_name_fn: Optional[Callable[[], str]] = None,
        get_session_state_fn: Optional[Callable[[], str]] = None,
        is_remote_session_fn: Optional[Callable[[], bool]] = None,
        turn_off_monitor_fn: Optional[Callable[[], bool]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        monotonic_fn: Optional[Callable[[], float]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_display_restored: Optional[Callable[..., None]] = None,
        post_reset_dwm_refresh_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
        on_dwm_restarted: Optional[Callable[[float], None]] = None,
    ):
        self._state_path = state_path
        self._query_topology = query_topology_fn or query_display_topology
        self._switch_topology = switch_topology_fn or switch_display_topology
        self._get_dgpu_state = get_dgpu_state_fn or get_dgpu_power_state
        self._inspect_dgpu = inspect_dgpu_fn
        self._release_shell = release_shell_fn or release_dgpu_shell_holders
        self._is_task_registered = is_task_registered_fn or is_reset_dgpu_task_registered
        self._run_reset_task = run_reset_task_fn or run_reset_dgpu_task
        self._is_return_console_registered = is_return_console_registered_fn or is_return_console_task_registered
        self._run_return_console = run_return_console_fn or run_return_console_task
        self._lock_workstation = lock_workstation_fn or lock_workstation
        self._is_workstation_locked = is_workstation_locked_fn or is_workstation_locked
        self._is_admin = is_admin_fn or _default_is_admin
        self._save_topology = save_topology_fn or _default_save_topology
        self._restore_topology = restore_topology_fn or _default_restore_topology
        self._get_refresh = get_refresh_fn or get_display_refresh_rate
        self._set_refresh = set_refresh_fn or set_display_refresh_rate
        self._get_active_layout_name = get_active_layout_name_fn
        if get_session_state_fn is not None:
            self._get_session_state = get_session_state_fn
        elif is_remote_session_fn is not None:
            self._get_session_state = lambda: "rdp_active" if is_remote_session_fn() else "local_active"
        else:
            self._get_session_state = get_session_state
        self._turn_off_monitor = turn_off_monitor_fn or turn_off_monitor
        self._custom_sleep_fn = sleep_fn
        self._sleep = sleep_fn or time.sleep
        self._monotonic = monotonic_fn or time.monotonic
        self._on_log = on_log
        self._on_display_restored = on_display_restored
        self._post_reset_dwm_refresh = post_reset_dwm_refresh_fn
        self._on_dwm_restarted = on_dwm_restarted
        self._op_lock = threading.Lock()
        self._cancel_eco_event = threading.Event()
        self._synthetic_input_until_mono: float = 0.0
        self._last_switch_mono: float = -1e9
        self._rdp_restore_deferred_logged: bool = False

    def get_session_state(self) -> str:
        try:
            st = str(self._get_session_state() or "local_active").strip().lower()
            return st if st in ("local_active", "rdp_active", "disconnected") else "local_active"
        except Exception:
            return "local_active"

    def is_in_remote_session(self) -> bool:
        return self.get_session_state() == "rdp_active"

    def is_local_active_session(self) -> bool:
        return self.get_session_state() == "local_active"

    def is_workstation_locked(self) -> bool:
        try:
            return bool(self._is_workstation_locked())
        except Exception:
            return False

    def _maybe_turn_off_monitor(self, cfg: Dict[str, Any], *, manual: bool, stage: str = "") -> bool:
        """在自动闲置节能（非手动测试、非 RDP、未被唤醒中断）各步骤及收尾时关闭屏幕背光。"""
        if manual:
            return False
        if not bool(cfg.get("display_eco_turn_off_screen", True)):
            return False
        if self.is_in_remote_session():
            return False
        if self._cancel_eco_event.is_set():
            return False
        self._synthetic_input_until_mono = max(
            self._synthetic_input_until_mono, self._monotonic() + 3.0
        )
        ok = False
        try:
            ok = bool(self._turn_off_monitor())
        except Exception:
            ok = False
        if ok:
            if stage:
                self._log(f"🌑 [双屏节能] {stage}后已检测并保持关屏")
            else:
                self._log("🌑 [双屏节能] 已自动关闭显示器背光（动键鼠立即点亮并恢复多屏）")
        return ok

    def _wait_interruptible(self, seconds: float) -> bool:
        """可被 restore_dual_screen() 立即中断的等待；返回 True 表示被唤醒中断。"""
        if self._custom_sleep_fn is not None:
            self._custom_sleep_fn(seconds)
            return self._cancel_eco_event.is_set()
        return self._cancel_eco_event.wait(max(0.0, float(seconds)))

    def _maybe_refresh_dwm_after_reset(
        self,
        cfg: Dict[str, Any],
        *,
        manual: bool,
        prefix_label: str,
    ) -> bool:
        """ResetDGPU 进入 D3 后延迟 5s 静默刷新一次 dwm.exe，消除 WDDM 软复位诱发的合成空转。"""
        if manual or not bool(cfg.get("dwm_auto_restart_enabled", True)):
            return False
        if self.get_session_state() == "disconnected":
            return False
        refresh_fn = self._post_reset_dwm_refresh
        if refresh_fn is None:
            if "PYTEST_CURRENT_TEST" in os.environ:
                return False
            if not is_restart_dwm_task_registered():
                return False
            refresh_fn = run_restart_dwm_task
        if self._wait_interruptible(5.0):
            self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，取消复位后 dwm.exe 静默刷新")
            return False
        self._synthetic_input_until_mono = max(
            self._synthetic_input_until_mono, self._monotonic() + 20.0
        )
        if self._on_dwm_restarted is not None:
            try:
                self._on_dwm_restarted(self._monotonic())
            except Exception:
                pass
        try:
            ok, msg = refresh_fn()
        except Exception as exc:
            ok, msg = False, str(exc)
        if ok:
            self._log(f"🧹 [{prefix_label}] ResetDGPU 进入 D3 后已延迟 5s 静默刷新 dwm.exe，消除合成空转")
            self._maybe_turn_off_monitor(cfg, manual=manual, stage="DWM刷新")
            if bool(cfg.get("display_eco_restart_explorer", False)):
                if self._wait_interruptible(1.5):
                    self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，取消 DWM 刷新后温和重启 explorer.exe")
                else:
                    try:
                        rel_exp = self._release_shell(["explorer.exe(0)"], allow_restart_explorer=True)
                        if rel_exp.get("explorer_restarted"):
                            self._synthetic_input_until_mono = max(
                                self._synthetic_input_until_mono, self._monotonic() + 6.0
                            )
                            self._log(f"🧹 [{prefix_label}] DWM 刷新后已温和重启 explorer.exe，重建 XAML/WinUI3 输入通道")
                            # 等待 explorer / WebView2 冷启动收尾（可被按键唤醒中断），避免刚关屏即被重新点亮
                            if self._wait_interruptible(5.0):
                                self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，中止 explorer 重启后关屏收尾")
                                return True
                            self._maybe_turn_off_monitor(cfg, manual=manual, stage="explorer重启")
                        else:
                            self._log(f"⚠️ [{prefix_label}] DWM 刷新后温和重启 explorer.exe 未成功")
                    except Exception as exc_exp:
                        self._log(f"⚠️ [{prefix_label}] DWM 刷新后温和重启 explorer.exe 异常: {exc_exp}")
            return True
        self._log(f"⚠️ [{prefix_label}] 复位后静默刷新 dwm.exe 失败: {msg}")
        return False

    def _poll_dgpu_for_d3(
        self,
        *,
        first_wait_sec: float = 6.0,
        total_wait_sec: float = 16.0,
        interval_sec: float = 2.0,
    ) -> Tuple[Optional[str], float]:
        """分段零唤醒轮询独显 D0/D3 状态；被唤醒中断时返回 (None, waited)。"""
        waited = 0.0
        cur_wait = max(0.0, float(first_wait_sec))
        total = max(cur_wait, float(total_wait_sec))
        step = max(0.5, float(interval_sec))
        last_state = "unknown"

        while True:
            if self._wait_interruptible(cur_wait):
                return None, waited + cur_wait
            waited += cur_wait
            try:
                dgpu = self._get_dgpu_state()
            except StopIteration:
                return last_state, waited
            last_state = str(dgpu.get("state", "unknown")) if isinstance(dgpu, dict) else "unknown"
            if last_state == "D3":
                return "D3", waited
            if waited >= total:
                return last_state, waited
            cur_wait = min(step, total - waited)

    def _notify_display_restored(self, saved_layout_scheme: str) -> None:
        cb = self._on_display_restored
        if cb is None:
            return
        try:
            cb(saved_layout_scheme)
        except TypeError:
            try:
                cb()
            except Exception:
                pass
        except Exception:
            pass

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def _get_inspect_dgpu(self) -> Dict[str, Any]:
        if self._inspect_dgpu is not None:
            return self._inspect_dgpu()
        try:
            from .power_plan_manager import inspect_dgpu_usage
            return inspect_dgpu_usage()
        except Exception as exc:
            return {"available": False, "gpu_summary": "", "processes": [], "advice": str(exc)}

    def is_in_switch_grace(self, now_mono: Optional[float] = None) -> bool:
        t = self._monotonic() if now_mono is None else float(now_mono)
        return t < self._synthetic_input_until_mono

    def can_auto_switch(self, now_mono: Optional[float] = None) -> bool:
        t = self._monotonic() if now_mono is None else float(now_mono)
        return (t - self._last_switch_mono) >= self.SWITCH_COOLDOWN_SEC

    def is_auto_switched_to_internal(self) -> bool:
        return bool(DisplayEcoStateStore.load(path=self._state_path).get("auto_switched_to_internal", False))

    def _has_only_releasable_holders(
        self,
        processes: List[str],
        *,
        allow_restart_explorer: bool,
    ) -> bool:
        parsed = parse_process_entries(processes)
        if not parsed:
            return False
        for name_lower, _pid in parsed:
            if name_lower in STATELESS_SHELL_EXES:
                continue
            if name_lower == "explorer.exe" and allow_restart_explorer:
                continue
            return False
        return True

    def _escalate_dgpu_release(
        self,
        cfg: Dict[str, Any],
        state: Dict[str, Any],
        *,
        manual: bool,
        prefix_label: str = "双屏节能",
        action_verb: str = "已切仅内屏",
    ) -> Tuple[bool, str]:
        """第 2 层（释放系统宿主）→ 第 3 层（可选 WDDM 软复位）→ 6s~16s 分段零唤醒轮询。"""
        dgpu_state = str(state.get("last_dgpu_state") or "unknown")
        layer2_diag: Optional[Dict[str, Any]] = None
        layer2_checked_dgpu = False

        # 仍停在 D0 → 第 2 层温和释放无状态系统宿主
        if bool(cfg.get("display_eco_release_shell", True)):
            diag = self._get_inspect_dgpu()
            layer2_diag = diag if isinstance(diag, dict) else {}
            procs = layer2_diag.get("processes") or []
            if procs:
                rel = self._release_shell(
                    procs,
                    allow_restart_explorer=bool(cfg.get("display_eco_restart_explorer", False)),
                )
                if rel.get("explorer_restarted"):
                    self._synthetic_input_until_mono = max(
                        self._synthetic_input_until_mono, self._monotonic() + 6.0
                    )
                if rel.get("killed") or rel.get("explorer_restarted"):
                    self._log(
                        f"🧹 [{prefix_label}] 已温和释放外壳进程: killed={rel.get('killed')}, "
                        f"explorer_restarted={rel.get('explorer_restarted')}"
                    )
                    self._maybe_turn_off_monitor(cfg, manual=manual, stage="外壳释放")
                if self._wait_interruptible(4.0):
                    self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，中止后续独显释放步骤")
                    return False, "已被唤醒中断"
                dgpu = self._get_dgpu_state()
                layer2_checked_dgpu = True
                dgpu_state = str(dgpu.get("state", "unknown"))
                state["last_dgpu_state"] = dgpu_state
                if dgpu_state == "D3":
                    state["last_dgpu_checked_at"] = time.time()
                    state["last_dgpu_holders"] = []
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    self._log(f"✅ [{prefix_label}] 释放系统外壳后，RTX 独显已进入 D3 休眠")
                    self._maybe_turn_off_monitor(cfg, manual=manual)
                    return True, "释放外壳后独显进入 D3 休眠"

        # 仍停在 D0 → 第 3 层可选 WDDM 软复位（复位前强制复查 D0/D3 与活跃独显占用）
        layer3_note = "未启用第3层软复位"
        if bool(cfg.get("display_eco_allow_gpu_reset", False)):
            if self._is_admin() or self._is_task_registered():
                # 若第 2 层未执行零唤醒查状态，则此处补查一次；已进 D3 绝不复位
                if not layer2_checked_dgpu:
                    pre_dgpu = self._get_dgpu_state()
                    pre_state = str(pre_dgpu.get("state") or dgpu_state or "unknown")
                else:
                    pre_state = dgpu_state
                if pre_state == "D3":
                    state["last_dgpu_state"] = "D3"
                    state["last_dgpu_checked_at"] = time.time()
                    state["last_dgpu_holders"] = []
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    self._log(f"✅ [{prefix_label}] 第3层复位前复查：RTX 独显已进入 D3（0W 休眠），跳过 ResetDGPU")
                    self._maybe_turn_off_monitor(cfg, manual=manual)
                    return True, "复位前复查独显已进入 D3 休眠"

                # 日常场景下先温和等待独显自然回落 D3：每 6s 零唤醒轮询一次，最多等待 30s；
                # 仅在 30s 后仍停留在 D0 时才执行 ResetDGPU，避免不必要的内核软复位。
                self._log(f"⏳ [{prefix_label}] 独显仍停 {pre_state}，先每 6s 观察一次（最长 30s）是否自然进入 D3...")
                natural_state, natural_waited = self._poll_dgpu_for_d3(
                    first_wait_sec=6.0, total_wait_sec=30.0, interval_sec=6.0
                )
                if natural_state is None:
                    self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，跳过后续自然等待与 ResetDGPU")
                    return False, "已被唤醒中断"
                if natural_state == "D3":
                    state["last_dgpu_state"] = "D3"
                    state["last_dgpu_checked_at"] = time.time()
                    state["last_dgpu_holders"] = []
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    self._log(
                        f"✅ [{prefix_label}] 等待 {natural_waited:.0f}s 后 RTX 独显自然进入 D3（0W 休眠），跳过 ResetDGPU"
                    )
                    self._maybe_turn_off_monitor(cfg, manual=manual)
                    return True, "自然等待后独显进入 D3 休眠"
                pre_state = natural_state

                # 无论是否开启「温和释放外壳进程」，复位前记录独显占用供日志排查（复用第 2 层结果避免多调 nvidia-smi）：
                # 若仍停 D0 则继续执行 ResetDGPU（配合进 D3 后延迟 5s 静默刷新 dwm.exe），不再因轻常驻软件沾卡而被长期拦在 D0
                diag_pre = layer2_diag if layer2_diag is not None else self._get_inspect_dgpu()
                procs_pre = diag_pre.get("processes") or [] if isinstance(diag_pre, dict) else []
                if procs_pre:
                    sample = ", ".join(str(p) for p in procs_pre[:6])
                    state["last_dgpu_holders"] = list(procs_pre[:12])
                    self._log(
                        f"🔎 [{prefix_label}] 第3层复查仍停 {pre_state}（占用: {sample}"
                        + (" ..." if len(procs_pre) > 6 else "")
                        + "），继续执行 ResetDGPU"
                    )

                self._synthetic_input_until_mono = max(
                    self._synthetic_input_until_mono, self._monotonic() + 6.0
                )
                ok_rst, rst_msg = self._run_reset_task()
                self._log(("🔄 " if ok_rst else "⚠️ ") + f"[{prefix_label}] 第3层独显软复位: {rst_msg}")
                if ok_rst:
                    self._maybe_turn_off_monitor(cfg, manual=manual, stage="触发ResetDGPU")
                    polled_state, waited = self._poll_dgpu_for_d3(
                        first_wait_sec=6.0, total_wait_sec=60.0, interval_sec=2.0
                    )
                    if polled_state is None:
                        self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，跳过后续状态轮询")
                        return False, "已被唤醒中断"
                    dgpu_state = polled_state
                    state["last_dgpu_state"] = dgpu_state
                    state["last_dgpu_checked_at"] = time.time()
                    if dgpu_state == "D3":
                        state["last_dgpu_holders"] = []
                        DisplayEcoStateStore.save(state, path=self._state_path)
                        self._log(
                            f"✅ [{prefix_label}] WDDM 软复位完成（等待 {waited:.0f}s），RTX 独显已进入 D3（0W 休眠）"
                        )
                        self._maybe_refresh_dwm_after_reset(cfg, manual=manual, prefix_label=prefix_label)
                        self._maybe_turn_off_monitor(cfg, manual=manual)
                        return True, "软复位后独显进入 D3 休眠"

                    diag_after = self._get_inspect_dgpu()
                    procs_after = diag_after.get("processes") or [] if isinstance(diag_after, dict) else []
                    summary_after = str(diag_after.get("gpu_summary") or "").strip() if isinstance(diag_after, dict) else ""

                    # 软复位后常见竞态（仅限 local_active 本地控制台态，此时 DXGI[0] 为核显）：
                    # TextInputHost/ShellExperienceHost/explorer 在驱动重枚举瞬间重新抓回独显；
                    # 若无任何用户业务软件占用，补执行一次二次外壳释放再复检 D3。
                    # 注意：RDP 断开态(disconnected)下物理内屏分离，Windows 会把独显升为 DXGI[0]，
                    # 重启 explorer 反而会导致 5 个外壳宿主全部重占独显并推高 NVDisplay.Container 与中断率。
                    allow_exp = bool(cfg.get("display_eco_restart_explorer", False))
                    if (
                        self.get_session_state() != "disconnected"
                        and bool(cfg.get("display_eco_release_shell", True))
                        and self._has_only_releasable_holders(procs_after, allow_restart_explorer=allow_exp)
                    ):
                        rel2 = self._release_shell(procs_after, allow_restart_explorer=allow_exp)
                        if rel2.get("explorer_restarted"):
                            self._synthetic_input_until_mono = max(
                                self._synthetic_input_until_mono, self._monotonic() + 6.0
                            )
                        if rel2.get("killed") or rel2.get("explorer_restarted"):
                            self._log(
                                f"🧹 [{prefix_label}] 软复位后外壳进程重占独显，已二次释放: "
                                f"killed={rel2.get('killed')}, explorer_restarted={rel2.get('explorer_restarted')}"
                            )
                            self._maybe_turn_off_monitor(cfg, manual=manual, stage="二次外壳释放")
                            polled2, waited2 = self._poll_dgpu_for_d3(
                                first_wait_sec=4.0, total_wait_sec=20.0, interval_sec=2.0
                            )
                            if polled2 is None:
                                self._log(f"⚡ [{prefix_label}] 检测到唤醒恢复，跳过二次释放后轮询")
                                return False, "已被唤醒中断"
                            dgpu_state = polled2
                            state["last_dgpu_state"] = dgpu_state
                            state["last_dgpu_checked_at"] = time.time()
                            if dgpu_state == "D3":
                                state["last_dgpu_holders"] = []
                                DisplayEcoStateStore.save(state, path=self._state_path)
                                self._log(
                                    f"✅ [{prefix_label}] 二次释放外壳后（等待 {waited2:.0f}s），RTX 独显已进入 D3（0W 休眠）"
                                )
                                self._maybe_turn_off_monitor(cfg, manual=manual)
                                return True, "二次释放外壳后独显进入 D3 休眠"
                            diag_after = self._get_inspect_dgpu()
                            procs_after = diag_after.get("processes") or [] if isinstance(diag_after, dict) else []
                            summary_after = str(diag_after.get("gpu_summary") or "").strip() if isinstance(diag_after, dict) else ""

                    state["last_dgpu_holders"] = list(procs_after[:12])
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    summary_part = f"（{summary_after}）" if summary_after else ""
                    if procs_after:
                        shown = ", ".join(str(p) for p in procs_after[:8])
                        if len(procs_after) > 8:
                            shown += " ..."
                        holder_part = f"残留占用({len(procs_after)}): {shown}"
                    else:
                        holder_part = "无活跃进程，可能由驱动/外接链路保持"
                    self._log(
                        f"⚠️ [{prefix_label}] WDDM 软复位后等待 {waited:.0f}s 独显仍停留在 {dgpu_state}{summary_part}；{holder_part}"
                    )
                    self._maybe_turn_off_monitor(cfg, manual=manual)
                    return True, f"{action_verb}并执行软复位，当前独显状态: {dgpu_state}"
                layer3_note = f"第3层软复位失败: {rst_msg}"
            else:
                layer3_note = f"未注册第3层软复位任务「{RESET_DGPU_TASK_NAME}」"
                self._log(f"ℹ️ [{prefix_label}] 尚未注册免弹窗复位任务「{RESET_DGPU_TASK_NAME}」，请在电源计划面板一键注册")

        state["last_dgpu_checked_at"] = time.time()
        DisplayEcoStateStore.save(state, path=self._state_path)
        if dgpu_state != "D3":
            self._log(f"⚠️ [{prefix_label}] {action_verb}，但独显仍停留在 {dgpu_state}（{layer3_note}）")
        self._maybe_turn_off_monitor(cfg, manual=manual)
        return True, f"{action_verb}，当前独显状态: {dgpu_state}"

    def enter_internal_eco(self, cfg: Dict[str, Any], *, manual: bool = False) -> Tuple[bool, str]:
        if not self._op_lock.acquire(blocking=False):
            return False, "已有切屏/独显释放任务正在执行"
        try:
            self._cancel_eco_event.clear()
            self._rdp_restore_deferred_logged = False
            now_mono = self._monotonic()
            sess = self.get_session_state()
            if not manual and sess == "rdp_active":
                return False, "当前处于远程桌面(RDP)活跃会话，跳过物理屏切换"
            if not manual and not self.can_auto_switch(now_mono):
                return False, "切屏冷却中，暂缓执行"

            # RDP 已断开无人操作：物理内屏已与会话分离，Windows 会把独显升为 DXGI[0]。
            # - 若启用方案 A 且已注册 WindowManager_ReturnConsole：先锁屏再 tscon 归位到物理控制台，
            #   再立即锁屏，使 DXGI[0] 切回 AMD 核显后复用本地控制台的完美 D3 释放路径；
            # - 否则绝不在断开态重启 explorer.exe 或触发软复位（避免 94 MiB 重占与中断飙高）。
            returned_from_rdp = False
            if not manual and sess == "disconnected":
                self._last_switch_mono = now_mono
                dgpu = self._get_dgpu_state()
                dgpu_state = str(dgpu.get("state", "unknown"))
                state = DisplayEcoStateStore.load(path=self._state_path)
                state["last_dgpu_state"] = dgpu_state
                state["last_dgpu_checked_at"] = time.time()
                if dgpu_state == "D3":
                    state["last_dgpu_holders"] = []
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    self._log("✅ [双屏节能/RDP断开态] RTX 独显已处于 D3（0W 休眠）")
                    self._maybe_turn_off_monitor(cfg, manual=False)
                    return True, "RDP 断开态下独显已处于 D3 休眠"

                if bool(cfg.get("display_eco_return_console", False)) and self._is_return_console_registered():
                    self._synthetic_input_until_mono = max(
                        self._synthetic_input_until_mono, self._monotonic() + 15.0
                    )
                    try:
                        self._lock_workstation()
                    except Exception:
                        pass
                    self._log(
                        f"🔁 [双屏节能/RDP归位] 检测到独显停留在 {dgpu_state}，"
                        f"触发 {RETURN_CONSOLE_TASK_NAME} 将会话安全切回物理控制台并锁屏..."
                    )
                    ok_rc, rc_msg = self._run_return_console()
                    if ok_rc:
                        waited_rc = 0.0
                        while waited_rc < 8.0:
                            if self._wait_interruptible(1.0):
                                self._log("⚡ [双屏节能/RDP归位] 检测到唤醒恢复，中止归位流程")
                                return False, "已被唤醒中断"
                            waited_rc += 1.0
                            if self.get_session_state() == "local_active":
                                try:
                                    self._lock_workstation()
                                except Exception:
                                    pass
                                returned_from_rdp = True
                                self._log(
                                    f"🔒 [双屏节能/RDP归位] 已归位至物理控制台并锁屏（耗时 {waited_rc:.0f}s），"
                                    "等待 DXGI 首选切回核显后释放独显..."
                                )
                                if self._wait_interruptible(1.5):
                                    return False, "已被唤醒中断"
                                sess = "local_active"
                                break
                        if not returned_from_rdp:
                            self._log(
                                "⚠️ [双屏节能/RDP归位] 触发归位后等待 8s 仍处于 disconnected 态，已安全跳过无效复位"
                            )
                    else:
                        self._log(f"⚠️ [双屏节能/RDP归位] 触发归位任务失败: {rc_msg}")

                if not returned_from_rdp:
                    state["last_action"] = "skipped_dgpu_reset_disconnected"
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    self._log(
                        f"ℹ️ [双屏节能/RDP断开态] 独显当前为 {dgpu_state}；因 RDP 断开态下 DXGI 默认首选独显，"
                        "已跳过重启 explorer.exe 与软复位以避免 NVDisplay.Container 与中断飙高"
                        "（如需自动进 D3 0W，请勾选并注册 RDP 归位任务）"
                    )
                    self._maybe_turn_off_monitor(cfg, manual=False)
                    return True, f"RDP 断开态已跳过无效独显复位（当前: {dgpu_state}）"

            topo = self._query_topology()
            active_cnt = int(topo.get("active_count", 1) or 1)
            external_active = bool(topo.get("external_active", active_cnt >= 2))
            internal_active = bool(topo.get("internal_active", True))
            if not manual and active_cnt < 2 and not external_active:
                if returned_from_rdp:
                    state = DisplayEcoStateStore.load(path=self._state_path)
                    state["last_action"] = "returned_console_and_released"
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    return self._escalate_dgpu_release(
                        cfg,
                        state,
                        manual=False,
                        prefix_label="双屏节能/RDP归位",
                        action_verb="已切回控制台并执行释放",
                    )
                # 已是仅内屏（无需切换拓扑）：与双屏切内屏后的流程一致，直接检测独显状态并按需释放
                self._last_switch_mono = now_mono
                state = DisplayEcoStateStore.load(path=self._state_path)
                dgpu = self._get_dgpu_state()
                dgpu_state = str(dgpu.get("state", "unknown"))
                state["last_dgpu_state"] = dgpu_state
                state["last_dgpu_checked_at"] = time.time()
                if dgpu_state == "D3":
                    state["last_dgpu_holders"] = []
                    DisplayEcoStateStore.save(state, path=self._state_path)
                    self._log("✅ [双屏节能/仅内屏] RTX 独显已处于 D3（0W 休眠）")
                    self._maybe_turn_off_monitor(cfg, manual=False)
                    return True, "仅内屏态独显已处于 D3 休眠"
                state["last_action"] = "internal_only_release"
                self._log(f"🔎 [双屏节能/仅内屏] 当前已为单屏，独显处于 {dgpu_state}，进入检测释放流程")
                return self._escalate_dgpu_release(
                    cfg,
                    state,
                    manual=False,
                    prefix_label="双屏节能/仅内屏",
                    action_verb="已处于仅内屏",
                )

            needs_restore = (active_cnt >= 2) or external_active
            restore_mode = "external" if (external_active and not internal_active) else "extend"
            saved_file = ""
            saved_layout_scheme = ""
            if needs_restore:
                ok_save, save_res = self._save_topology()
                if ok_save and save_res:
                    saved_file = str(save_res)
                if self._get_active_layout_name is not None:
                    try:
                        saved_layout_scheme = str(self._get_active_layout_name() or "").strip()
                    except Exception:
                        saved_layout_scheme = ""

            cur_hz = self._get_refresh(DEFAULT_INTERNAL_DEVICE) or 0
            state = DisplayEcoStateStore.load(path=self._state_path)
            if needs_restore or manual:
                state["auto_switched_to_internal"] = True
                state["switched_at"] = time.time()
                state["saved_restore_mode"] = restore_mode
                state["saved_active_count"] = active_cnt
                if saved_file:
                    state["saved_topology_file"] = saved_file
                if saved_layout_scheme:
                    state["saved_layout_scheme"] = saved_layout_scheme
                state["saved_internal_device"] = DEFAULT_INTERNAL_DEVICE
                state["saved_internal_hz"] = int(cur_hz) if cur_hz > 60 else 0

            # 切屏前先进入 10s 伪输入屏蔽窗口，避免重排光标导致 PowerPlanWorker 误判人工唤醒回弹
            self._synthetic_input_until_mono = now_mono + self.SWITCH_GRACE_SEC
            self._last_switch_mono = now_mono

            ok_sw, sw_msg = self._switch_topology("internal")
            if not ok_sw:
                self._log(f"❌ [双屏节能] 切换仅内屏失败: {sw_msg}")
                return False, sw_msg

            # 切换仅内屏完成瞬间立即下发关屏，抢在写盘/日志/降频之前压暗内屏
            self._maybe_turn_off_monitor(cfg, manual=manual, stage="切回仅内屏")

            state["last_action"] = "switched_internal"
            DisplayEcoStateStore.save(state, path=self._state_path)
            self._log(
                "🌙 [双屏节能] 已无拔线切换至仅内屏"
                + (f"（已记录操盘布局「{saved_layout_scheme}」）" if saved_layout_scheme else "")
            )

            if bool(cfg.get("display_eco_drop_refresh_60hz", True)) and cur_hz > 60:
                if self._set_refresh(DEFAULT_INTERNAL_DEVICE, 60):
                    self._log(f"🖥️ [双屏节能] 内屏刷新率已从 {cur_hz}Hz 降至 60Hz")
                    # 降频会触发显示模式重设，补一次关屏保持
                    self._maybe_turn_off_monitor(cfg, manual=manual, stage="降频60Hz")

            # 第 2 层：等待 4s 后零唤醒读取 D0/D3（可被唤醒操作立即中断）
            if self._wait_interruptible(4.0):
                self._log("⚡ [双屏节能] 检测到唤醒恢复，中止后续独显释放步骤")
                return False, "已被唤醒中断"
            dgpu = self._get_dgpu_state()
            dgpu_state = str(dgpu.get("state", "unknown"))
            state["last_dgpu_state"] = dgpu_state
            if dgpu_state == "D3":
                state["last_dgpu_checked_at"] = time.time()
                state["last_dgpu_holders"] = []
                DisplayEcoStateStore.save(state, path=self._state_path)
                self._log("✅ [双屏节能] RTX 独显已自动进入 D3（0W 休眠）")
                self._maybe_turn_off_monitor(cfg, manual=manual)
                return True, "已切仅内屏且独显进入 D3 休眠"

            return self._escalate_dgpu_release(
                cfg,
                state,
                manual=manual,
                prefix_label="双屏节能",
                action_verb="已切仅内屏",
            )
        finally:
            self._op_lock.release()

    def restore_dual_screen(self, *, force: bool = False) -> Tuple[bool, str]:
        # 无论当前是否正在执行 enter_internal_eco 的等待，立即发出中断信号实现秒级唤醒恢复
        self._cancel_eco_event.set()
        if not self._op_lock.acquire(timeout=2.5):
            return False, "已有切屏/独显释放任务正在执行"
        try:
            state = DisplayEcoStateStore.load(path=self._state_path)
            if not force and not state.get("auto_switched_to_internal", False):
                return False, "非管理器自动切换的仅内屏状态，无需自动恢复"

            sess = self.get_session_state()
            if not force and sess != "local_active":
                if not self._rdp_restore_deferred_logged:
                    self._rdp_restore_deferred_logged = True
                    self._log(
                        f"ℹ️ [双屏节能] 当前处于非本地控制台态({sess})，暂缓恢复物理多屏（本地登录后自动恢复）"
                    )
                return False, f"当前处于非本地控制台态({sess})，暂缓恢复多屏"
            if not force and self.is_workstation_locked():
                if not self._rdp_restore_deferred_logged:
                    self._rdp_restore_deferred_logged = True
                    self._log(
                        "ℹ️ [双屏节能] 当前处于锁屏态，暂缓恢复物理多屏（本机解锁操作后自动恢复）"
                    )
                return False, "当前处于锁屏态，暂缓恢复多屏"
            self._rdp_restore_deferred_logged = False

            topo = self._query_topology()
            last_dgpu = str(state.get("last_dgpu_state") or "").upper()
            if not force and not topo.get("has_external_connected", False) and last_dgpu != "D3":
                DisplayEcoStateStore.clear_switched_flag(path=self._state_path)
                self._log("ℹ️ [双屏节能] 外接显示器已断开，保持仅内屏")
                return False, "外接显示器已断开，保持仅内屏"

            restore_mode = str(state.get("saved_restore_mode") or "extend").strip().lower()
            if restore_mode not in ("extend", "external", "clone"):
                restore_mode = "extend"
            saved_active_count = int(state.get("saved_active_count") or (1 if restore_mode == "external" else 2))
            mode_label = "仅外屏显示" if restore_mode == "external" else ("复制显示" if restore_mode == "clone" else "扩展多屏显示")

            def _is_post_restored(pt: Dict[str, Any]) -> bool:
                ac = int(pt.get("active_count", 1) or 1)
                if restore_mode == "external":
                    ext_ok = bool(pt.get("external_active", ac >= 1 and pt.get("has_external_connected", False)))
                    return ext_ok and ac >= (2 if saved_active_count >= 2 else 1)
                return ac >= 2

            ok_sw, sw_msg = self._switch_topology(restore_mode)
            if not ok_sw:
                self._log(f"❌ [双屏节能] 恢复{mode_label}失败: {sw_msg}")
                return False, sw_msg

            # 强制复检后置会话与拓扑，杜绝 D3 唤醒延迟或 RDP 接入竞态误清 auto_switched_to_internal
            self._sleep(1.8)
            if not force and not self.is_local_active_session():
                self._rdp_restore_deferred_logged = True
                self._log("ℹ️ [双屏节能] 恢复期间会话切离本地控制台，已保留待恢复标记")
                return False, "恢复期间会话切离本地控制台，已保留待恢复标记"

            post_topo = self._query_topology()
            if not force and not _is_post_restored(post_topo):
                # 独显刚从 D3Cold 唤醒时首帧可能尚未点亮外屏，重试一次
                self._sleep(1.2)
                if not self.is_local_active_session():
                    self._rdp_restore_deferred_logged = True
                    self._log("ℹ️ [双屏节能] 恢复重试前会话切离本地控制台，已保留待恢复标记")
                    return False, "恢复期间会话切离本地控制台，已保留待恢复标记"
                self._switch_topology(restore_mode)
                self._sleep(1.0)
                post_topo = self._query_topology()

            if not force and not _is_post_restored(post_topo):
                if not post_topo.get("has_external_connected", False):
                    DisplayEcoStateStore.clear_switched_flag(path=self._state_path)
                    self._log("ℹ️ [双屏节能] 确认外接显示器已断开，保持仅内屏")
                    return False, "外接显示器已断开，保持仅内屏"
                self._log(f"⚠️ [双屏节能] 外接屏在位但暂未点亮{mode_label}，保留恢复标记待下次重试")
                return False, f"外接屏在位但暂未点亮{mode_label}，已保留待恢复标记"

            saved_hz = int(state.get("saved_internal_hz", 0) or 0)
            saved_dev = str(state.get("saved_internal_device") or DEFAULT_INTERNAL_DEVICE)
            saved_topo_file = str(state.get("saved_topology_file") or "")
            saved_layout_scheme = str(state.get("saved_layout_scheme") or "")

            state["auto_switched_to_internal"] = False
            state["saved_internal_hz"] = 0
            state["saved_layout_scheme"] = ""
            state["saved_restore_mode"] = ""
            state["saved_active_count"] = 0
            state["last_action"] = f"restored_{restore_mode}"
            DisplayEcoStateStore.save(state, path=self._state_path)
            self._log(f"☀️ [双屏节能] 已自动恢复{mode_label}")

            if restore_mode != "external" and saved_hz > 60:
                if self._set_refresh(saved_dev, saved_hz):
                    self._log(f"🖥️ [双屏节能] 内屏刷新率已还原至 {saved_hz}Hz")

            if saved_topo_file:
                try:
                    self._restore_topology(saved_topo_file)
                except Exception as exc:
                    logger.debug(f"[DisplayEco] 拓扑校准提示: {exc}")

            self._notify_display_restored(saved_layout_scheme)
            return True, f"已恢复{mode_label}并通知布局归位"
        finally:
            self._op_lock.release()

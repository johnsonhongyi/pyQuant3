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
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from PyQt6.QtCore import Qt, QThread, pyqtSignal
    from PyQt6.QtWidgets import (
        QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox, QLabel, QPushButton,
        QCheckBox, QComboBox, QSpinBox, QTimeEdit, QListWidget, QMessageBox, QInputDialog,
        QPlainTextEdit,
    )
    from PyQt6.QtCore import QTime
    _HAS_QT = True
except Exception:  # 允许在无 Qt 环境下导入以便单元测试
    _HAS_QT = False
    QThread = object  # type: ignore

    def pyqtSignal(*a, **k):  # type: ignore
        return None

LOW_PLAN_NAME = "管理器-低功耗闲置"
BALANCED_GUID = "381b4222-f694-41f0-9685-ff5bb260df2e"
GUID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")
PLAN_LINE_RE = re.compile(r"GUID:\s*([0-9a-fA-F-]{36})\s*\((.*?)\)\s*(\*)?")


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
        powrprof = ctypes.WinDLL("powrprof")
        kernel32 = ctypes.WinDLL("kernel32")
        ptr = ctypes.POINTER(_GUID)()
        if powrprof.PowerGetActiveScheme(None, ctypes.byref(ptr)) != 0:
            return None
        res = str(uuid.UUID(bytes_le=ctypes.string_at(ptr, 16)))
        kernel32.LocalFree(ptr)
        return res
    except Exception:
        return None


def set_active_scheme_guid(guid: str) -> bool:
    try:
        powrprof = ctypes.WinDLL("powrprof")
        g = _to_guid_struct(guid)
        return powrprof.PowerSetActiveScheme(None, ctypes.byref(g)) == 0
    except Exception:
        return False


def get_idle_seconds() -> float:
    """距离最近一次键盘/鼠标输入的秒数"""
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return max(0.0, ((tick - info.dwTime) & 0xFFFFFFFF) / 1000.0)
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
def build_lowpower_settings(vendor: str, max_cpu_pct: int = 50) -> List[Tuple[str, str, int, int]]:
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
    rc, out = run_powercfg(["/q", guid, sub, setting])
    return rc == 0 and bool(out.strip()) and ("GUID" in out)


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
    low = next((p for p in plans if p["name"] == LOW_PLAN_NAME), None)
    if low:
        low_guid = low["guid"]
    else:
        base = base_guid or get_active_scheme_guid() or BALANCED_GUID
        rc, out = run_powercfg(["/duplicatescheme", base])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            return None, {"applied": [], "skipped": [f"复制失败: {out.strip()}"]}
        low_guid = m.group(1).lower()
        run_powercfg(["/changename", low_guid, LOW_PLAN_NAME, "由桌面管理器创建的低功耗闲置计划"])
    result = apply_settings_to_plan(low_guid, build_lowpower_settings(detect_cpu_vendor(), max_cpu_pct))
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
        "idle_minutes": 10,
        "low_max_cpu_pct": 50,
        "check_interval_sec": 5,
        "restore_normal_on_exit": True,
        "use_uac_for_pow": False,
    }

    @staticmethod
    def data_dir() -> Path:
        if getattr(sys, "frozen", False):
            root = os.path.dirname(os.path.abspath(sys.executable))
        else:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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
            allc: Dict[str, Any] = {"machines": {}}
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        allc = json.load(f)
                except Exception:
                    allc = {"machines": {}}
            allc.setdefault("machines", {})[host] = cfg
            with open(path, "w", encoding="utf-8") as f:
                json.dump(allc, f, ensure_ascii=False, indent=2)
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


def run_powercfg_elevated(args: List[str], timeout: int = 60) -> int:
    """仅为需管理员权限的单条 powercfg(如 /export /import)弹出 UAC 提权执行并等待完成。
    返回进程退出码；用户取消 UAC 返回 1223；其他失败返回 -1。不会使整个管理器永久提权。"""
    try:
        if is_admin():
            return run_powercfg(args, timeout)[0]
        params = "/c powercfg " + " ".join('"%s"' % a if (" " in a) else a for a in args)
        info = _SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        info.lpVerb = "runas"
        info.lpFile = "cmd.exe"
        info.lpParameters = params
        info.nShow = 0
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
            return 1223 if ctypes.GetLastError() == 1223 else -1
        k32 = ctypes.windll.kernel32
        k32.WaitForSingleObject(info.hProcess, int(timeout * 1000))
        code = wintypes.DWORD(1)
        k32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        k32.CloseHandle(info.hProcess)
        return int(code.value)
    except Exception:
        return -1


def backup_plan(guid: str, plan_name: str = "", note: str = "", allow_uac: bool = False) -> Optional[Path]:
    """备份计划：优先 powercfg /export(.pow)。无管理员权限时：
    allow_uac=True → 弹 UAC 仅对这一条命令提权；False → 自动降级为设置快照(.snap.json，普通权限可用)"""
    d = PowerPlanStore.backup_dir()
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    pow_file = d / f"{ts}_{guid[:8]}.pow"
    rc, out = run_powercfg(["/export", str(pow_file), guid])
    if (rc != 0 or not pow_file.exists()) and allow_uac:
        run_powercfg_elevated(["/export", str(pow_file), guid])
        rc = 0 if pow_file.exists() else 1
    if rc == 0 and pow_file.exists():
        meta = {"guid": guid, "name": plan_name, "time": ts, "note": note, "vendor": detect_cpu_vendor(),
                "host": socket.gethostname(), "file": pow_file.name, "type": "pow"}
        try:
            (d / f"{ts}_{guid[:8]}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return pow_file
    snap = dump_plan_settings(guid)
    if not snap:
        return None
    snap_file = d / f"{ts}_{guid[:8]}.snap.json"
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
    hexes: List[int] = []

    def flush():
        if sub and setting and len(hexes) >= 2:
            res.setdefault(sub, {})[setting] = [hexes[-2], hexes[-1]]

    for line in text.splitlines():
        m = GUID_RE.search(line)
        indent = len(line) - len(line.lstrip(" "))
        if m and "(" in line:
            if indent == 2:      # 子组行
                flush()
                setting, hexes = None, []
                sub = m.group(1).lower()
                continue
            if indent == 4:      # 设置项行
                flush()
                hexes = []
                setting = m.group(1).lower()
                continue
        hm = re.search(r":\s*(0x[0-9a-fA-F]+)\s*$", line)
        if hm and setting:
            hexes.append(int(hm.group(1), 16))
    flush()
    return res


def list_backups() -> List[Dict[str, Any]]:
    d = PowerPlanStore.backup_dir()
    items = []
    for jf in sorted(d.glob("*.json"), reverse=True):
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
            meta["path"] = str(d / meta.get("file", jf.stem + ".pow"))
            if os.path.exists(meta["path"]):
                items.append(meta)
        except Exception:
            continue
    return items


def restore_backup(path: str, activate: bool = True, allow_uac: bool = False) -> Optional[str]:
    """还原备份为新的电源计划(不破坏现有计划，可回退)，返回新计划 GUID。
    .pow 走 powercfg /import；.snap.json 走「复制当前计划 + 只写差异项」，均不需要管理员(import 除外)"""
    if path.lower().endswith(".snap.json"):
        try:
            meta = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            return None
        snap = meta.get("settings") or {}
        base = get_active_scheme_guid() or BALANCED_GUID
        rc, out = run_powercfg(["/duplicatescheme", base])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            return None
        new_guid = m.group(1).lower()
        cur = dump_plan_settings(new_guid)
        for sub, items in snap.items():
            for setting, (ac, dc) in items.items():
                have = cur.get(sub, {}).get(setting)
                if have is None:
                    continue
                if have[0] != ac:
                    run_powercfg(["/setacvalueindex", new_guid, sub, setting, str(ac)])
                if have[1] != dc:
                    run_powercfg(["/setdcvalueindex", new_guid, sub, setting, str(dc)])
        run_powercfg(["/changename", new_guid, f"还原-{meta.get('name','')}-{meta.get('time','')}"])
    else:
        rc, out = run_powercfg(["/import", path])
        m = GUID_RE.search(out)
        if rc != 0 or not m:
            if not allow_uac:
                return None
            before = {p["guid"] for p in list_plans()}
            run_powercfg_elevated(["/import", path])
            new = [p["guid"] for p in list_plans() if p["guid"] not in before]
            if not new:
                return None
            m = None
            new_guid = new[0]
        else:
            new_guid = m.group(1).lower()
    if activate:
        set_active_scheme_guid(new_guid)
    return new_guid


# ==============================================================================
# 调度决策（纯函数，便于测试）
# ==============================================================================
def _parse_hhmm(s: str, default: Tuple[int, int]) -> Tuple[int, int]:
    try:
        h, m = str(s).split(":")
        return int(h), int(m)
    except Exception:
        return default


def in_high_perf_window(now: datetime.datetime, cfg: Dict[str, Any]) -> bool:
    if now.weekday() not in set(cfg.get("high_perf_days", [0, 1, 2, 3, 4])):
        return False
    sh, sm = _parse_hhmm(cfg.get("high_perf_start", "09:00"), (9, 0))
    eh, em = _parse_hhmm(cfg.get("high_perf_end", "15:30"), (15, 30))
    cur = now.hour * 60 + now.minute
    s, e = sh * 60 + sm, eh * 60 + em
    if s <= e:
        return s <= cur < e
    return cur >= s or cur < e  # 跨零点


def decide_target(now: datetime.datetime, cfg: Dict[str, Any], idle_sec: float) -> str:
    """返回 'normal' 或 'low'"""
    if in_high_perf_window(now, cfg):
        return "normal"
    need = float(cfg.get("idle_minutes", 10)) * 60
    if need <= 0 or idle_sec >= need:
        return "low"
    return "normal"


class PowerPlanWorker(QThread):
    """后台自动切换线程"""
    status_msg = pyqtSignal(str)

    def __init__(self, parent=None, get_idle: Callable[[], float] = get_idle_seconds,
                 get_active: Callable[[], Optional[str]] = get_active_scheme_guid,
                 set_active: Callable[[str], bool] = set_active_scheme_guid):
        super().__init__(parent)
        self.cfg = PowerPlanStore.load()
        self._running = True
        self._get_idle, self._get_active, self._set_active = get_idle, get_active, set_active

    def update_config(self, cfg: Dict[str, Any]):
        self.cfg = dict(cfg)

    def stop(self):
        self._running = False
        if self.cfg.get("enabled") and self.cfg.get("restore_normal_on_exit", True):
            self._restore_normal()
        try:
            self.requestInterruption()
            self.wait(1500)
        except Exception:
            pass

    def _restore_normal(self):
        n = (self.cfg.get("normal_guid") or "").lower()
        cur = self._get_active()
        if n and cur and cur != n and cur == (self.cfg.get("low_guid") or "").lower():
            self._set_active(n)

    def tick(self, now: Optional[datetime.datetime] = None) -> Optional[str]:
        """单次检测，返回执行的切换('normal'/'low')或 None，便于测试"""
        cfg = self.cfg
        if not cfg.get("enabled"):
            return None
        normal = (cfg.get("normal_guid") or "").lower()
        low = (cfg.get("low_guid") or "").lower()
        if not normal or not low:
            return None
        cur = self._get_active()
        if cur not in (normal, low):  # 用户手动选了其他计划，不干预
            return None
        target = decide_target(now or datetime.datetime.now(), cfg, self._get_idle())
        want = normal if target == "normal" else low
        if cur != want and self._set_active(want):
            return target
        return None

    def run(self):
        while self._running and not self.isInterruptionRequested():
            try:
                r = self.tick()
                if r:
                    self.status_msg.emit("⚡ 已切换到" + ("常规计划" if r == "normal" else "低功耗闲置计划"))
            except Exception as e:
                self.status_msg.emit(f"电源计划自动切换异常: {e}")
            interval = max(2, int(self.cfg.get("check_interval_sec", 5)))
            for _ in range(interval * 5):
                if not self._running or self.isInterruptionRequested():
                    break
                self.msleep(200)


# ==============================================================================
# UI
# ==============================================================================
if _HAS_QT:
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
                inst._refresh_all()
            return inst

        def __init__(self, worker: PowerPlanWorker, parent=None):
            super().__init__(parent)
            self.worker = worker
            self.cfg = PowerPlanStore.load()
            self.setWindowTitle("⚡ 电源计划备份与自动切换")
            self.setMinimumWidth(620)
            self.setStyleSheet("QDialog{background:#0f172a;color:#e2e8f0;}QLabel,QCheckBox{color:#e2e8f0;}"
                               "QGroupBox{color:#93c5fd;border:1px solid #334155;margin-top:8px;padding-top:10px;}"
                               "QPushButton{background:#1e40af;color:white;padding:5px 12px;border-radius:4px;}"
                               "QListWidget,QPlainTextEdit,QComboBox,QSpinBox,QTimeEdit{background:#1e293b;color:#e2e8f0;}")
            self._build()
            self._refresh_all()

        def _build(self):
            lay = QVBoxLayout(self)
            info = QLabel()
            self.lbl_info = info
            lay.addWidget(info)

            g1 = QGroupBox("① 备份 / 还原")
            v1 = QVBoxLayout(g1)
            self.lst_backups = QListWidget()
            self.lst_backups.setMinimumHeight(90)
            v1.addWidget(self.lst_backups)
            h = QHBoxLayout()
            b_bak = QPushButton("💾 备份当前计划")
            b_bak.clicked.connect(self._do_backup)
            b_rst = QPushButton("♻ 还原所选备份")
            b_rst.clicked.connect(self._do_restore)
            h.addWidget(b_bak)
            h.addWidget(b_rst)
            h.addStretch(1)
            v1.addLayout(h)
            lay.addWidget(g1)

            g2 = QGroupBox("② 自适应低功耗计划")
            v2 = QVBoxLayout(g2)
            self.lbl_vendor = QLabel()
            v2.addWidget(self.lbl_vendor)
            h2 = QHBoxLayout()
            h2.addWidget(QLabel("低功耗时最大处理器状态(%)"))
            self.spn_maxcpu = QSpinBox()
            self.spn_maxcpu.setRange(5, 100)
            h2.addWidget(self.spn_maxcpu)
            b_create = QPushButton("🛠 创建/更新低功耗计划")
            b_create.clicked.connect(self._do_create_low)
            h2.addWidget(b_create)
            h2.addStretch(1)
            v2.addLayout(h2)
            lay.addWidget(g2)

            g3 = QGroupBox("③ 自动切换")
            gl = QGridLayout(g3)
            self.chk_enabled = QCheckBox("启用后台自动切换")
            gl.addWidget(self.chk_enabled, 0, 0, 1, 4)
            gl.addWidget(QLabel("常规计划"), 1, 0)
            self.cbo_normal = QComboBox()
            gl.addWidget(self.cbo_normal, 1, 1)
            gl.addWidget(QLabel("低功耗计划"), 1, 2)
            self.cbo_low = QComboBox()
            gl.addWidget(self.cbo_low, 1, 3)
            gl.addWidget(QLabel("高性能时段"), 2, 0)
            self.t_start = QTimeEdit()
            self.t_start.setDisplayFormat("HH:mm")
            self.t_end = QTimeEdit()
            self.t_end.setDisplayFormat("HH:mm")
            gl.addWidget(self.t_start, 2, 1)
            gl.addWidget(self.t_end, 2, 3)
            gl.addWidget(QLabel("生效星期"), 3, 0)
            dh = QHBoxLayout()
            self.chk_days = []
            for i, n in enumerate("一二三四五六日"):
                c = QCheckBox(n)
                self.chk_days.append(c)
                dh.addWidget(c)
            gl.addLayout(dh, 3, 1, 1, 3)
            gl.addWidget(QLabel("时段外闲置多久切低功耗(分钟,0=立即)"), 4, 0, 1, 2)
            self.spn_idle = QSpinBox()
            self.spn_idle.setRange(0, 600)
            gl.addWidget(self.spn_idle, 4, 2)
            self.chk_restore = QCheckBox("退出管理器时还原到常规计划")
            gl.addWidget(self.chk_restore, 5, 0, 1, 4)
            self.chk_uac = QCheckBox("备份/还原时请求管理员权限以使用完整 .pow (会弹 UAC；不勾选则用无需管理员的设置快照)")
            gl.addWidget(self.chk_uac, 7, 0, 1, 4)
            tip = QLabel("规则：高性能时段内始终使用常规计划；时段外只要闲置达到设定分钟数就切低功耗，"
                         "按任意键盘/鼠标立即切回常规。手动选择其他计划时自动切换暂停。")
            tip.setWordWrap(True)
            tip.setStyleSheet("color:#94a3b8;")
            gl.addWidget(tip, 6, 0, 1, 4)
            lay.addWidget(g3)

            self.log_box = QPlainTextEdit()
            self.log_box.setReadOnly(True)
            self.log_box.setMaximumHeight(80)
            lay.addWidget(self.log_box)

            h3 = QHBoxLayout()
            b_save = QPushButton("💾 保存并应用")
            b_save.setStyleSheet("background:#16a34a;")
            b_save.clicked.connect(self._save)
            h3.addStretch(1)
            h3.addWidget(b_save)
            lay.addLayout(h3)

        def _log(self, msg: str):
            self.log_box.appendPlainText(f"[{datetime.datetime.now():%H:%M:%S}] {msg}")

        def _refresh_all(self):
            plans = list_plans()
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
            sel(self.cbo_normal, self.cfg.get("normal_guid"), active)
            low = next((p["guid"] for p in plans if p["name"] == LOW_PLAN_NAME), "")
            sel(self.cbo_low, self.cfg.get("low_guid"), low)
            self.chk_enabled.setChecked(bool(self.cfg.get("enabled")))
            sh, sm = _parse_hhmm(self.cfg.get("high_perf_start"), (9, 0))
            eh, em = _parse_hhmm(self.cfg.get("high_perf_end"), (15, 30))
            self.t_start.setTime(QTime(sh, sm))
            self.t_end.setTime(QTime(eh, em))
            days = set(self.cfg.get("high_perf_days", [0, 1, 2, 3, 4]))
            for i, c in enumerate(self.chk_days):
                c.setChecked(i in days)
            self.spn_idle.setValue(int(self.cfg.get("idle_minutes", 10)))
            self.spn_maxcpu.setValue(int(self.cfg.get("low_max_cpu_pct", 50)))
            self.chk_restore.setChecked(bool(self.cfg.get("restore_normal_on_exit", True)))
            self.chk_uac.setChecked(bool(self.cfg.get("use_uac_for_pow", False)))
            self.lst_backups.clear()
            for b in list_backups():
                self.lst_backups.addItem(f"{b.get('time','')}  {b.get('name','')}  [{b.get('vendor','')}]  {b.get('note','')}")
                self.lst_backups.item(self.lst_backups.count() - 1).setData(Qt.ItemDataRole.UserRole, b.get("path"))

        def _do_backup(self):
            guid = get_active_scheme_guid()
            if not guid:
                QMessageBox.warning(self, "备份", "无法读取当前电源计划")
                return
            name = next((p["name"] for p in list_plans() if p["guid"] == guid), "")
            f = backup_plan(guid, name, "手动备份", allow_uac=self.chk_uac.isChecked())
            self._log(f"✅ 已备份: {f}" if f else "❌ 备份失败")
            self._refresh_all()

        def _do_restore(self):
            it = self.lst_backups.currentItem()
            if not it:
                QMessageBox.information(self, "还原", "请先选择一个备份")
                return
            if QMessageBox.question(self, "还原", "将导入该备份为新的电源计划并激活，现有计划不会被删除。继续？") \
                    != QMessageBox.StandardButton.Yes:
                return
            g = restore_backup(it.data(Qt.ItemDataRole.UserRole), allow_uac=self.chk_uac.isChecked())
            self._log(f"✅ 已还原并激活，新计划 GUID: {g}" if g else "❌ 还原失败")
            self._refresh_all()

        def _do_create_low(self):
            base = self.cbo_normal.currentData() or get_active_scheme_guid()
            # 先自动备份基础计划，保证随时可回退
            if base:
                backup_plan(base, self.cbo_normal.currentText(), "创建低功耗计划前自动备份")
            guid, res = create_or_update_lowpower_plan(base, self.spn_maxcpu.value())
            if not guid:
                self._log("❌ 创建失败: " + "; ".join(res.get("skipped", [])))
                return
            self._log(f"✅ 低功耗计划 {guid}\n   已应用: {', '.join(res['applied'])}\n   已跳过(本机不支持): {', '.join(res['skipped']) or '无'}")
            self._refresh_all()
            for i in range(self.cbo_low.count()):
                if str(self.cbo_low.itemData(i)).lower() == guid:
                    self.cbo_low.setCurrentIndex(i)

        def _save(self):
            self.cfg.update({
                "enabled": self.chk_enabled.isChecked(),
                "normal_guid": str(self.cbo_normal.currentData() or "").lower(),
                "low_guid": str(self.cbo_low.currentData() or "").lower(),
                "high_perf_start": self.t_start.time().toString("HH:mm"),
                "high_perf_end": self.t_end.time().toString("HH:mm"),
                "high_perf_days": [i for i, c in enumerate(self.chk_days) if c.isChecked()],
                "idle_minutes": self.spn_idle.value(),
                "low_max_cpu_pct": self.spn_maxcpu.value(),
                "restore_normal_on_exit": self.chk_restore.isChecked(),
                "use_uac_for_pow": self.chk_uac.isChecked(),
            })
            if self.cfg["enabled"] and (self.cfg["normal_guid"] == self.cfg["low_guid"] or not self.cfg["low_guid"]):
                QMessageBox.warning(self, "设置", "请先创建低功耗计划，并让常规计划与低功耗计划不同")
                return
            if PowerPlanStore.save(self.cfg):
                if self.worker:
                    self.worker.update_config(self.cfg)
                self._log("✅ 已保存并应用")
            else:
                self._log("❌ 保存失败")

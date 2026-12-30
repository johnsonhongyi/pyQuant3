# -*- coding: utf-8 -*-
"""
跨项目轻量电源模式只读客户端（供 异动联动 等独立项目零侵入适配低功耗）。

特点：
1. 零第三方依赖、零 Qt/Tk 依赖、零子进程调用。
2. 状态文件探测优先级：
   - 环境变量 POWER_PLAN_STATE_PATH（可覆写）
   - 用户级公共镜像 ~/.power_plan_manager/power_plan_runtime_state.json
   - 管理器默认部署目录 D:\\JohnsonProgram\\instockMonitorTK\\data\\power_plan_runtime_state.json
3. 5s os.stat() 节流 + (mtime_ns, size) 缓存；校验 host 与 600s 新鲜度。
4. 管理器未启动或状态过期时，兜底按「非交易时段 + 键鼠闲置 >= 60s」判定 low。
"""
import datetime
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MODE_NORMAL = "normal"
MODE_LOW = "low"

DEFAULT_MANAGER_STATE_PATH = Path(r"D:\JohnsonProgram\instockMonitorTK\data\power_plan_runtime_state.json")
STATE_MAX_AGE_SEC = 600.0
STAT_THROTTLE_SEC = 5.0
FALLBACK_IDLE_SEC = 60.0

_LOCK = threading.RLock()
_CACHE: Dict[str, Any] = {
    "last_stat_mono": 0.0,
    "path": "",
    "sig": None,
    "info": None,
}


def invalidate_cache() -> None:
    with _LOCK:
        _CACHE["last_stat_mono"] = 0.0
        _CACHE["path"] = ""
        _CACHE["sig"] = None
        _CACHE["info"] = None


def resolve_state_candidates() -> List[Path]:
    cands: List[Path] = []
    env_p = os.environ.get("POWER_PLAN_STATE_PATH", "").strip()
    if env_p:
        cands.append(Path(env_p))
    cands.append(Path.home() / ".power_plan_manager" / "power_plan_runtime_state.json")
    cands.append(DEFAULT_MANAGER_STATE_PATH)
    return cands


def get_idle_seconds() -> float:
    """距离最近一次键盘/鼠标输入的秒数（Win32 GetLastInputInfo，零依赖）。"""
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = wintypes.BOOL
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetTickCount.argtypes = []
        kernel32.GetTickCount.restype = wintypes.DWORD

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = int(kernel32.GetTickCount()) & 0xFFFFFFFF
        diff_ms = (tick - int(info.dwTime)) & 0xFFFFFFFF
        if diff_ms > 0xF0000000:
            return 0.0
        return max(0.0, diff_ms / 1000.0)
    except Exception:
        return 0.0


def _is_non_trading_window(now: datetime.datetime) -> bool:
    if now.weekday() >= 5:
        return True
    hhmm = now.hour * 100 + now.minute
    return hhmm < 915 or (1131 <= hhmm < 1255) or hhmm >= 1505


def _read_fresh_state(
    candidates: List[Path],
    *,
    now_ts: float,
    host: str,
    max_age_sec: float,
) -> Optional[Dict[str, Any]]:
    for p in candidates:
        try:
            st = p.stat()
        except OSError:
            continue
        sig = (st.st_mtime_ns, st.st_size)
        with _LOCK:
            if _CACHE["path"] == str(p) and _CACHE["sig"] == sig and isinstance(_CACHE["info"], dict):
                raw = _CACHE["info"].get("raw")
            else:
                raw = None
        if raw is None:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    continue
                raw = loaded
            except Exception:
                continue
        raw_host = str(raw.get("host") or "").strip()
        if raw_host and raw_host != host:
            continue
        try:
            updated_at = float(raw.get("updated_at") or 0.0)
        except Exception:
            continue
        age = now_ts - updated_at
        if age < -60.0 or age > max_age_sec:
            continue
        mode_val = str(raw.get("mode") or MODE_NORMAL).strip().lower()
        mode = MODE_LOW if mode_val == MODE_LOW else MODE_NORMAL
        info = {
            "mode": mode,
            "is_low_power": mode == MODE_LOW,
            "source": "manager_state",
            "path": str(p),
            "rule_name": str(raw.get("rule_name") or ""),
            "age_sec": round(max(0.0, age), 1),
            "raw": raw,
        }
        with _LOCK:
            _CACHE["path"] = str(p)
            _CACHE["sig"] = sig
            _CACHE["info"] = info
        return info
    return None


def get_power_mode_info(
    *,
    force: bool = False,
    candidates: Optional[List[Path]] = None,
    now_ts: Optional[float] = None,
    now_dt: Optional[datetime.datetime] = None,
    host: Optional[str] = None,
    idle_fn: Optional[Callable[[], float]] = None,
    max_age_sec: float = STATE_MAX_AGE_SEC,
) -> Dict[str, Any]:
    """返回当前电源模式详情 dict（永不抛异常，默认 5s stat 节流缓存）。"""
    use_cache = (candidates is None and now_ts is None and now_dt is None and host is None and idle_fn is None)
    now_mono = time.monotonic()
    if use_cache and not force:
        with _LOCK:
            cached = _CACHE.get("info")
            if cached is not None and (now_mono - float(_CACHE["last_stat_mono"])) < STAT_THROTTLE_SEC:
                return dict(cached)

    ts = time.time() if now_ts is None else float(now_ts)
    target_host = host or socket.gethostname()
    cands = candidates if candidates is not None else resolve_state_candidates()
    info = _read_fresh_state(cands, now_ts=ts, host=target_host, max_age_sec=max_age_sec)

    if info is None:
        dt_val = now_dt or datetime.datetime.now()
        idle_sec = float((idle_fn or get_idle_seconds)())
        non_trading = _is_non_trading_window(dt_val)
        is_low = non_trading and idle_sec >= FALLBACK_IDLE_SEC
        info = {
            "mode": MODE_LOW if is_low else MODE_NORMAL,
            "is_low_power": is_low,
            "source": "fallback_schedule_idle",
            "path": "",
            "rule_name": "兜底非交易闲置" if is_low else "",
            "age_sec": -1.0,
            "raw": None,
        }
        with _LOCK:
            _CACHE["path"] = ""
            _CACHE["sig"] = None
            _CACHE["info"] = info

    if use_cache:
        with _LOCK:
            _CACHE["last_stat_mono"] = now_mono
    return dict(info)


def is_low_power_mode() -> bool:
    """便捷判断当前是否处于低功耗模式（午休/夜间/周末/停手闲置）。"""
    try:
        return bool(get_power_mode_info().get("is_low_power", False))
    except Exception:
        return False


def adaptive_interval_ms(normal_ms: int, low_power_ms: int) -> int:
    return int(low_power_ms) if is_low_power_mode() else int(normal_ms)


def adaptive_sleep_sec(normal_sec: float, low_power_sec: float) -> float:
    return float(low_power_sec) if is_low_power_mode() else float(normal_sec)

# -*- coding: utf-8 -*-
"""
共享电源策略与低功耗感知桥接模块（Manager / TK / ATS 唯一真相源 SSOT）。

设计原则：
1. 零 Qt 依赖、零子进程调用、零裸 __file__ 路径推导。
2. 统一多策略时段裁决（支持常规高性能、低功耗节能、午休节能、周末全天节能、跨零点、节假日跳过、策略级闲置与键鼠响应开关）。
3. 向后兼容旧版 power_plan_config.json（无 schedules 字段时自动由 high_perf_* 合成单条常规策略）。
4. 对 TK / ATS / 各子进程提供极低开销的三态感知（trading / standby / deep_low_power），
   配置文件与运行时状态文件按 mtime/size 缓存且 stat() 节流，杜绝高频磁盘 I/O。
"""
import datetime
import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MODE_TRADING = "trading"
MODE_STANDBY = "standby"
MODE_DEEP_LOW_POWER = "deep_low_power"

SCHEDULE_MODE_NORMAL = "normal"
SCHEDULE_MODE_LOW = "low"

_CONFIG_STAT_THROTTLE_SEC = 15.0
_STATE_CACHE_TTL_SEC = 5.0
_RUNTIME_STATE_MAX_AGE_SEC = 600.0
ACTIVE_INPUT_WAKE_SEC = 15.0

_LOCK = threading.RLock()
_CFG_CACHE: Dict[str, Any] = {
    "path": "",
    "last_stat_mono": 0.0,
    "sig": None,
    "cfg": None,
    "exists": False,
}
_RUNTIME_CACHE: Dict[str, Any] = {
    "path": "",
    "last_stat_mono": 0.0,
    "sig": None,
    "state": None,
}
_POWER_STATE_CACHE: Dict[str, Any] = {
    "ts_mono": 0.0,
    "state": None,
}
_TRADE_DAY_CACHE: Dict[str, Any] = {
    "date": None,
    "result": None,
}


# ==============================================================================
# 路径解析（严格遵循 sys_utils.get_app_root() 规范，禁用裸 __file__ 推导）
# ==============================================================================
def _resolve_app_root() -> str:
    try:
        from sys_utils import get_app_root as _sys_get_app_root
        root = _sys_get_app_root()
        if root:
            return str(root)
    except Exception:
        pass
    env_root = os.environ.get("INSTOCK_APP_ROOT")
    if env_root and os.path.exists(env_root):
        return env_root
    return os.path.dirname(os.path.abspath(sys.executable))


def _resolve_data_dir() -> Path:
    root = _resolve_app_root()
    d = Path(root) / "data"
    try:
        if d.exists() or os.access(root, os.W_OK):
            return d
    except Exception:
        pass
    return Path.home() / ".power_plan_manager"


def resolve_power_config_path() -> Path:
    """返回电源计划配置文件物理路径：<app_root>/data/power_plan_config.json。"""
    return _resolve_data_dir() / "power_plan_config.json"


def resolve_power_runtime_state_path() -> Path:
    """返回管理器运行时状态文件物理路径：<app_root>/data/power_plan_runtime_state.json。"""
    return _resolve_data_dir() / "power_plan_runtime_state.json"


def resolve_shared_runtime_state_path() -> Path:
    """返回跨项目通用用户级运行时状态镜像路径：~/.power_plan_manager/power_plan_runtime_state.json。"""
    return Path.home() / ".power_plan_manager" / "power_plan_runtime_state.json"


# ==============================================================================
# 时间与交易日历辅助
# ==============================================================================
def parse_hhmm(s: Any, default: Tuple[int, int] = (9, 0)) -> Tuple[int, int]:
    """解析 HH:MM（支持 24:00 返回 (24, 0)），非法值返回 default。"""
    try:
        parts = str(s).strip().split(":")
        if len(parts) != 2:
            return default
        h, m = int(parts[0]), int(parts[1])
        if h == 24 and m == 0:
            return (24, 0)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return (h, m)
    except Exception:
        pass
    return default


def _format_hhmm(h: int, m: int) -> str:
    if h == 24 and m == 0:
        return "24:00"
    return f"{max(0, min(23, int(h))):02d}:{max(0, min(59, int(m))):02d}"


_TRADE_CSV_CACHE: Dict[str, Any] = {"days": None, "path": ""}


def _trade_calendar_csv_candidates() -> List[Path]:
    cands: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands.append(Path(meipass) / "a_trade_calendar" / "a_trade_calendar.csv")
    try:
        cands.append(Path(sys.executable).resolve().parent / "a_trade_calendar" / "a_trade_calendar.csv")
    except Exception:
        pass
    try:
        import importlib.util as _ilu
        spec = _ilu.find_spec("a_trade_calendar")
        for loc in (getattr(spec, "submodule_search_locations", None) or []):
            cands.append(Path(loc) / "a_trade_calendar.csv")
    except Exception:
        pass
    return cands


def _trade_day_from_csv(iso: str) -> Optional[bool]:
    """不依赖 pandas：读取 a_trade_calendar.csv（列 dt）判断是否交易日；读取失败返回 None。"""
    log = logging.getLogger(__name__)
    with _LOCK:
        days = _TRADE_CSV_CACHE["days"]
    if days is None:
        for p in _trade_calendar_csv_candidates():
            try:
                if not p.is_file():
                    continue
                with open(p, "r", encoding="utf-8-sig") as fh:
                    loaded = {ln.strip() for ln in fh.read().splitlines()[1:] if ln.strip()}
                if loaded:
                    days = loaded
                    with _LOCK:
                        _TRADE_CSV_CACHE["days"] = loaded
                        _TRADE_CSV_CACHE["path"] = str(p)
                    log.warning("[trade_day] 已从 CSV 载入交易日历 %d 天 (%s ~ %s): %s",
                                len(loaded), min(loaded), max(loaded), p)
                    break
            except Exception as exc:
                log.warning("[trade_day] 读取 %s 失败: %r", p, exc)
        if days is None:
            return None
    return iso in days


def default_is_trade_day(d: datetime.date) -> Optional[bool]:
    """查询项目 A 股交易日历（按日缓存 1 条结果）；不可用时返回 None。"""
    iso = d.isoformat()
    with _LOCK:
        if _TRADE_DAY_CACHE["date"] == iso:
            return _TRADE_DAY_CACHE["result"]
    res: Optional[bool] = None
    _log = logging.getLogger(__name__)
    try:
        from JohnsonUtil import commonTips as cct
        fn = getattr(cct, "get_day_istrade_date", None)
        if callable(fn):
            res = bool(fn(iso))
    except Exception as exc:
        _log.warning("[trade_day] cct.get_day_istrade_date(%s) failed: %r", iso, exc)
        res = None
    if res is None:
        # 轻量打包（manage_window_layout 剔除了 pandas）时 a_trade_calendar 包本身无法导入，
        # 直接用标准库读取随包携带的 a_trade_calendar.csv（覆盖至 2099 年），不依赖 pandas。
        res = _trade_day_from_csv(iso)
    _log.warning("[trade_day] resolved %s -> %r", iso, res)
    with _LOCK:
        _TRADE_DAY_CACHE["date"] = iso
        _TRADE_DAY_CACHE["result"] = res
    return res


def _default_is_trading_active() -> bool:
    """默认真实交易活跃时段判定（午休 11:31~12:59、盘前 <09:15、盘后 >15:05、周末/节假日均为 False）。"""
    try:
        from JohnsonUtil import commonTips as cct
        return bool(cct.get_trade_date_status() and cct.get_work_time())
    except Exception:
        return False


def is_trading_active(now: Optional[datetime.datetime] = None) -> bool:
    """供外部模块复用的真实交易活跃时段判断（排除午休）。"""
    if now is None:
        return _default_is_trading_active()
    wd = now.weekday()
    if wd >= 5:
        return False
    td = default_is_trade_day(now.date())
    if td is False:
        return False
    hhmm = now.hour * 100 + now.minute
    return (915 <= hhmm <= 1130) or (1300 <= hhmm <= 1505)


# ==============================================================================
# 多策略数据结构与预设
# ==============================================================================
@dataclass(frozen=True)
class ScheduleDecision:
    mode: str                     # "normal" | "low" | "default_low"
    rule_id: str = ""
    rule_name: str = ""
    effective_idle_minutes: int = 10
    respect_input: bool = True
    plan_guid: str = ""


@dataclass(frozen=True)
class PowerModeState:
    mode: str                     # "trading" | "standby" | "deep_low_power"
    is_trading: bool
    is_low_power: bool
    in_high_perf_window: bool
    manager_enabled: bool
    matched_rule: str
    reason: str


def _normalize_days(days: Any, default: Optional[List[int]] = None) -> List[int]:
    if not isinstance(days, (list, tuple, set)):
        return list(default if default is not None else [0, 1, 2, 3, 4])
    cleaned = sorted({int(d) for d in days if isinstance(d, (int, float, str)) and str(d).strip().isdigit() and 0 <= int(d) <= 6})
    return cleaned


def normalize_rule(raw: Dict[str, Any], idx: int = 0) -> Dict[str, Any]:
    """规范化单条时段策略。"""
    mode = str(raw.get("mode", SCHEDULE_MODE_NORMAL)).strip().lower()
    if mode not in (SCHEDULE_MODE_NORMAL, SCHEDULE_MODE_LOW):
        mode = SCHEDULE_MODE_NORMAL
    sh, sm = parse_hhmm(raw.get("start", "08:00"), (8, 0))
    eh, em = parse_hhmm(raw.get("end", "15:30"), (15, 30))
    if sh == 24:
        sh, sm = 0, 0
    try:
        idle_val = int(raw.get("idle_minutes", -1 if mode == SCHEDULE_MODE_LOW else 0))
    except Exception:
        idle_val = -1 if mode == SCHEDULE_MODE_LOW else 0
    idle_val = max(-1, min(600, idle_val))
    rule_id = str(raw.get("id") or f"rule_{idx}_{uuid.uuid4().hex[:6]}").strip()
    name = str(raw.get("name") or ("常规高性能时段" if mode == SCHEDULE_MODE_NORMAL else "低功耗节能时段")).strip()
    return {
        "id": rule_id,
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "mode": mode,
        "start": _format_hhmm(sh, sm),
        "end": _format_hhmm(eh, em),
        "days": _normalize_days(raw.get("days"), [0, 1, 2, 3, 4]),
        "skip_holidays": bool(raw.get("skip_holidays", False)),
        "idle_minutes": idle_val,
        "respect_input": bool(raw.get("respect_input", True)),
        "plan_guid": str(raw.get("plan_guid") or "").strip().lower(),
    }


def make_preset_rule(kind: str) -> Dict[str, Any]:
    """生成常用预设策略。"""
    if kind == "lunch_eco":
        return normalize_rule({
            "id": f"lunch_eco_{uuid.uuid4().hex[:6]}",
            "name": "午休节能",
            "enabled": True,
            "mode": SCHEDULE_MODE_LOW,
            "start": "11:30",
            "end": "12:55",
            "days": [0, 1, 2, 3, 4],
            "skip_holidays": True,
            "idle_minutes": -1,
            "respect_input": True,
            "plan_guid": "",
        })
    if kind == "weekend_eco":
        return normalize_rule({
            "id": f"weekend_eco_{uuid.uuid4().hex[:6]}",
            "name": "周末节能",
            "enabled": True,
            "mode": SCHEDULE_MODE_LOW,
            "start": "00:00",
            "end": "00:00",
            "days": [5, 6],
            "skip_holidays": False,
            "idle_minutes": -1,
            "respect_input": True,
            "plan_guid": "",
        })
    if kind == "weekend_review":
        return normalize_rule({
            "id": f"weekend_review_{uuid.uuid4().hex[:6]}",
            "name": "周末复盘常规",
            "enabled": True,
            "mode": SCHEDULE_MODE_NORMAL,
            "start": "09:00",
            "end": "12:00",
            "days": [5, 6],
            "skip_holidays": False,
            "idle_minutes": -1,
            "respect_input": True,
            "plan_guid": "",
        })
    # default: trading_day
    return normalize_rule({
        "id": f"trading_day_{uuid.uuid4().hex[:6]}",
        "name": "交易日高性能",
        "enabled": True,
        "mode": SCHEDULE_MODE_NORMAL,
        "start": "08:00",
        "end": "15:30",
        "days": [0, 1, 2, 3, 4],
        "skip_holidays": True,
        "idle_minutes": -1,
        "respect_input": True,
        "plan_guid": "",
    })


def make_default_schedules(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """根据现有配置（或旧字段）生成默认策略列表。"""
    c = cfg or {}
    return [
        normalize_rule({
            "id": "legacy_high_perf",
            "name": "交易日高性能" if c.get("use_trade_calendar", False) else "常规高性能时段",
            "enabled": True,
            "mode": SCHEDULE_MODE_NORMAL,
            "start": c.get("high_perf_start", "09:00"),
            "end": c.get("high_perf_end", "15:30"),
            "days": c.get("high_perf_days", [0, 1, 2, 3, 4]),
            "skip_holidays": bool(c.get("use_trade_calendar", False)),
            "idle_minutes": -1,
            "respect_input": True,
            "plan_guid": "",
        }, idx=0)
    ]


def normalize_schedules(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    向后兼容规范化：
    - 当 cfg 不含 "schedules" 或其值为 None 时，由旧字段 high_perf_* 合成 1 条 normal 规则；
    - 当 cfg["schedules"] 显式为 list（含空列表 []）时，严格按该列表生效。
    """
    raw_list = cfg.get("schedules", None)
    if raw_list is None:
        return make_default_schedules(cfg)
    if not isinstance(raw_list, list):
        return make_default_schedules(cfg)
    return [normalize_rule(item, idx=i) for i, item in enumerate(raw_list) if isinstance(item, dict)]


# ==============================================================================
# 统一纯函数裁决引擎
# ==============================================================================
def rule_matches_time(
    now: datetime.datetime,
    rule: Dict[str, Any],
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
) -> bool:
    """判断给定时刻是否命中单条策略（支持全天、常规区间、跨零点与节假日跳过）。"""
    if not rule.get("enabled", True):
        return False
    days = set(_normalize_days(rule.get("days"), []))
    if not days:
        return False

    sh, sm = parse_hhmm(rule.get("start", "09:00"), (9, 0))
    eh, em = parse_hhmm(rule.get("end", "15:30"), (15, 30))
    cur = now.hour * 60 + now.minute
    s = sh * 60 + sm
    e = eh * 60 + em

    if s == e or (s == 0 and e == 1440):
        # 全天生效
        effective_date = now.date()
    elif s < e:
        if not (s <= cur < e):
            return False
        effective_date = now.date()
    else:
        # 跨零点：cur >= s 归属当日，cur < e 归属前一日开启的窗口
        if cur >= s:
            effective_date = now.date()
        elif cur < e:
            effective_date = (now - datetime.timedelta(days=1)).date()
        else:
            return False

    effective_wd = effective_date.weekday()
    if effective_wd not in days:
        return False

    if rule.get("skip_holidays", False) and effective_wd < 5:
        check_fn = is_trade_day_fn or default_is_trade_day
        res = check_fn(effective_date)
        if res is False:
            return False
    return True


def evaluate_schedule(
    now: datetime.datetime,
    cfg: Dict[str, Any],
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
) -> ScheduleDecision:
    """按优先级（列表自上而下）返回首条命中策略的裁决结果；未命中时返回 default_low。"""
    try:
        default_idle = max(0, int(cfg.get("idle_minutes", 10)))
    except Exception:
        default_idle = 10

    for rule in normalize_schedules(cfg):
        if not rule_matches_time(now, rule, is_trade_day_fn=is_trade_day_fn):
            continue
        mode = rule.get("mode", SCHEDULE_MODE_NORMAL)
        if mode == SCHEDULE_MODE_LOW:
            raw_idle = int(rule.get("idle_minutes", -1))
            eff_idle = default_idle if raw_idle < 0 else max(0, raw_idle)
            respect_input = bool(rule.get("respect_input", True))
        else:
            eff_idle = 0
            respect_input = True
        return ScheduleDecision(
            mode=mode,
            rule_id=rule.get("id", ""),
            rule_name=rule.get("name", ""),
            effective_idle_minutes=eff_idle,
            respect_input=respect_input,
            plan_guid=str(rule.get("plan_guid") or "").strip().lower(),
        )

    return ScheduleDecision(
        mode="default_low",
        rule_id="",
        rule_name="时段外默认",
        effective_idle_minutes=default_idle,
        respect_input=True,
        plan_guid="",
    )


def decide_power_plan_target(
    now: datetime.datetime,
    cfg: Dict[str, Any],
    idle_sec: float,
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
) -> Tuple[str, str, Optional[str]]:
    """
    返回 (target_mode: 'normal'|'low', target_guid: str, matched_rule_name: Optional[str])。
    """
    normal_guid = str(cfg.get("normal_guid") or "").strip().lower()
    low_guid = str(cfg.get("low_guid") or "").strip().lower()
    dec = evaluate_schedule(now, cfg, is_trade_day_fn=is_trade_day_fn)

    if dec.mode == SCHEDULE_MODE_NORMAL:
        return "normal", (dec.plan_guid or normal_guid), (dec.rule_name or None)

    if not dec.respect_input:
        return "low", (dec.plan_guid or low_guid), (dec.rule_name or None)
    need_sec = float(dec.effective_idle_minutes) * 60.0
    eff_need_sec = need_sec if need_sec > 0 else ACTIVE_INPUT_WAKE_SEC
    if idle_sec >= eff_need_sec:
        return "low", (dec.plan_guid or low_guid), (dec.rule_name or None)
    return "normal", normal_guid, (dec.rule_name or None)


# ==============================================================================
# 配置与运行时状态缓存读取 / 原子写入
# ==============================================================================
def invalidate_power_mode_cache() -> None:
    """强制清空内存缓存（保存配置或单元测试切换后调用）。"""
    with _LOCK:
        _CFG_CACHE["last_stat_mono"] = 0.0
        _CFG_CACHE["sig"] = None
        _CFG_CACHE["cfg"] = None
        _CFG_CACHE["exists"] = False
        _RUNTIME_CACHE["last_stat_mono"] = 0.0
        _RUNTIME_CACHE["sig"] = None
        _RUNTIME_CACHE["state"] = None
        _POWER_STATE_CACHE["ts_mono"] = 0.0
        _POWER_STATE_CACHE["state"] = None


def _read_json_cached(
    cache: Dict[str, Any],
    path: Path,
    *,
    force: bool = False,
    throttle_sec: float = _CONFIG_STAT_THROTTLE_SEC,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    p_str = str(path)
    now_mono = time.monotonic()
    with _LOCK:
        if (
            not force
            and cache["path"] == p_str
            and cache["last_stat_mono"] > 0.0
            and (now_mono - cache["last_stat_mono"]) < throttle_sec
        ):
            return bool(cache.get("exists", False)), cache.get("data")

    exists = False
    sig = None
    data: Optional[Dict[str, Any]] = None
    try:
        st = os.stat(p_str)
        exists = True
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        exists = False
        sig = None

    with _LOCK:
        if exists and cache["path"] == p_str and cache.get("sig") == sig:
            cache["last_stat_mono"] = now_mono
            return True, cache.get("data")

    if exists:
        try:
            with open(p_str, "r", encoding="utf-8") as f:
                parsed = json.load(f)
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = None

    with _LOCK:
        cache["path"] = p_str
        cache["last_stat_mono"] = now_mono
        cache["sig"] = sig
        cache["exists"] = exists
        cache["data"] = data
    return exists, data


def load_machine_power_config(*, force: bool = False, host: Optional[str] = None) -> Tuple[bool, Dict[str, Any]]:
    """读取当前主机 power_plan_config.json（带 mtime/size 缓存与 15s stat 节流）。"""
    path = resolve_power_config_path()
    exists, raw = _read_json_cached(_CFG_CACHE, path, force=force)
    if not exists or not isinstance(raw, dict):
        return False, {}
    target_host = host or socket.gethostname()
    machines = raw.get("machines", {}) or {}
    cfg = machines.get(target_host) if isinstance(machines, dict) else None
    if not isinstance(cfg, dict):
        return False, {}
    return True, cfg


def load_runtime_state(*, force: bool = False, host: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """读取管理器运行时状态文件（带 mtime/size 缓存与 15s stat 节流）。"""
    path = resolve_power_runtime_state_path()
    exists, raw = _read_json_cached(_RUNTIME_CACHE, path, force=force)
    if not exists or not isinstance(raw, dict):
        return None
    target_host = host or socket.gethostname()
    if raw.get("host") and str(raw.get("host")) != target_host:
        return None
    return raw


def _atomic_write_json(target_path: Path, payload: Dict[str, Any]) -> bool:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
        return True
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def write_runtime_state(
    mode: str,
    active_guid: str = "",
    reason: str = "",
    rule_name: str = "",
    *,
    path: Optional[Path] = None,
    host: Optional[str] = None,
    mirror_path: Optional[Path] = None,
) -> bool:
    """原子写入管理器运行时状态（仅在状态变化时由 PowerPlanWorker 调用，禁止轮询写入）。"""
    target_path = Path(path or resolve_power_runtime_state_path())
    payload = {
        "host": host or socket.gethostname(),
        "mode": str(mode or "normal"),
        "active_guid": str(active_guid or "").lower(),
        "rule_name": str(rule_name or ""),
        "reason": str(reason or ""),
        "updated_at": time.time(),
    }
    try:
        _atomic_write_json(target_path, payload)
        # 生产写入同步原子镜像至 ~/.power_plan_manager/，供异动联动等独立项目免硬编码读取（pytest 默认跳过防污染）
        mp = (
            mirror_path
            if mirror_path is not None
            else (
                resolve_shared_runtime_state_path()
                if (path is None and "PYTEST_CURRENT_TEST" not in os.environ)
                else None
            )
        )
        if mp is not None:
            try:
                mp_path = Path(mp)
                if mp_path.resolve(strict=False) != target_path.resolve(strict=False):
                    _atomic_write_json(mp_path, payload)
            except Exception:
                pass
        invalidate_power_mode_cache()
        return True
    except Exception:
        return False


# ==============================================================================
# 应用级三态低功耗感知接口
# ==============================================================================
def _is_key_session_window(now: datetime.datetime, is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]]) -> bool:
    """交易日盘前（08:25-09:15）与收盘结算窗（15:00-15:20），确保 24x7 自动化任务准时触发。"""
    if now.weekday() >= 5:
        return False
    check_fn = is_trade_day_fn or default_is_trade_day
    if check_fn(now.date()) is not True:
        return False
    hhmm = now.hour * 100 + now.minute
    return (825 <= hhmm < 915) or (1500 <= hhmm <= 1520)


def get_power_state(
    now: Optional[datetime.datetime] = None,
    *,
    force: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
    is_trading_fn: Optional[Callable[[], bool]] = None,
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
    runtime_state: Optional[Dict[str, Any]] = None,
) -> PowerModeState:
    """
    计算当前进程应遵循的三态运行模式：
    - trading: 交易活跃时段，全速实时响应
    - standby: 盘前/收盘关键窗口，或管理器显式配置的常规高性能/复盘时段
    - deep_low_power: 非交易且无高性能窗口（含午休节能、夜间、周末、法定节假日），全链路真呼吸
    """
    use_cache = (now is None and cfg is None and is_trading_fn is None and is_trade_day_fn is None and runtime_state is None)
    if use_cache and not force:
        now_mono = time.monotonic()
        with _LOCK:
            cached = _POWER_STATE_CACHE.get("state")
            if cached is not None and (now_mono - _POWER_STATE_CACHE.get("ts_mono", 0.0)) < _STATE_CACHE_TTL_SEC:
                return cached

    cur_dt = now or datetime.datetime.now()
    if is_trading_fn is not None:
        trading = bool(is_trading_fn())
    elif now is None:
        trading = _default_is_trading_active()
    else:
        trading = is_trading_active(cur_dt)

    if cfg is not None:
        cfg_exists = True
        eff_cfg = cfg
    else:
        cfg_exists, eff_cfg = load_machine_power_config(force=force)

    mgr_enabled = bool(cfg_exists and eff_cfg.get("enabled", False))
    dec = evaluate_schedule(cur_dt, eff_cfg, is_trade_day_fn=is_trade_day_fn) if mgr_enabled else None

    if trading:
        if mgr_enabled and dec is not None and dec.mode == SCHEDULE_MODE_LOW and not dec.respect_input:
            state = PowerModeState(
                mode=MODE_DEEP_LOW_POWER,
                is_trading=True,
                is_low_power=True,
                in_high_perf_window=False,
                manager_enabled=True,
                matched_rule=dec.rule_name,
                reason=f"forced_low_rule:{dec.rule_name}",
            )
        else:
            state = PowerModeState(
                mode=MODE_TRADING,
                is_trading=True,
                is_low_power=False,
                in_high_perf_window=True,
                manager_enabled=mgr_enabled,
                matched_rule=(dec.rule_name if dec else ""),
                reason="trading_session",
            )
    else:
        key_window = _is_key_session_window(cur_dt, is_trade_day_fn=is_trade_day_fn)
        rt = runtime_state if runtime_state is not None else (load_runtime_state(force=force) if (now is None and (use_cache or mgr_enabled)) else None)
        rt_low = False
        rt_normal = False
        if isinstance(rt, dict):
            rt_mode = str(rt.get("mode", "")).lower()
            try:
                age = time.time() - float(rt.get("updated_at", 0.0) or 0.0)
                rt_fresh = (0.0 <= age <= _RUNTIME_STATE_MAX_AGE_SEC) or (now is not None and runtime_state is not None)
                if rt_fresh:
                    rt_low = (rt_mode == "low")
                    rt_normal = (rt_mode == "normal")
            except Exception:
                rt_low = False
                rt_normal = False

        if mgr_enabled and dec is not None:
            if dec.mode == SCHEDULE_MODE_LOW:
                if dec.respect_input and rt_normal:
                    state = PowerModeState(
                        mode=MODE_STANDBY,
                        is_trading=False,
                        is_low_power=False,
                        in_high_perf_window=False,
                        manager_enabled=True,
                        matched_rule=dec.rule_name,
                        reason=f"input_active:{dec.rule_name}",
                    )
                else:
                    state = PowerModeState(
                        mode=MODE_DEEP_LOW_POWER,
                        is_trading=False,
                        is_low_power=True,
                        in_high_perf_window=False,
                        manager_enabled=True,
                        matched_rule=dec.rule_name,
                        reason=f"low_rule:{dec.rule_name}",
                    )
            elif dec.mode == SCHEDULE_MODE_NORMAL:
                state = PowerModeState(
                    mode=MODE_STANDBY,
                    is_trading=False,
                    is_low_power=False,
                    in_high_perf_window=True,
                    manager_enabled=True,
                    matched_rule=dec.rule_name,
                    reason=f"normal_rule:{dec.rule_name}",
                )
            elif rt_low and not key_window:
                state = PowerModeState(
                    mode=MODE_DEEP_LOW_POWER,
                    is_trading=False,
                    is_low_power=True,
                    in_high_perf_window=False,
                    manager_enabled=True,
                    matched_rule=str(rt.get("rule_name") or dec.rule_name),
                    reason="manager_runtime_low",
                )
            elif key_window:
                state = PowerModeState(
                    mode=MODE_STANDBY,
                    is_trading=False,
                    is_low_power=False,
                    in_high_perf_window=False,
                    manager_enabled=True,
                    matched_rule="",
                    reason="key_session_window",
                )
            elif rt_normal:
                state = PowerModeState(
                    mode=MODE_STANDBY,
                    is_trading=False,
                    is_low_power=False,
                    in_high_perf_window=False,
                    manager_enabled=True,
                    matched_rule=str(rt.get("rule_name") or dec.rule_name),
                    reason="input_active_outside_window",
                )
            else:
                state = PowerModeState(
                    mode=MODE_DEEP_LOW_POWER,
                    is_trading=False,
                    is_low_power=True,
                    in_high_perf_window=False,
                    manager_enabled=True,
                    matched_rule=dec.rule_name,
                    reason="outside_high_perf_window",
                )
        else:
            if key_window:
                state = PowerModeState(
                    mode=MODE_STANDBY,
                    is_trading=False,
                    is_low_power=False,
                    in_high_perf_window=False,
                    manager_enabled=False,
                    matched_rule="",
                    reason="key_session_window",
                )
            else:
                state = PowerModeState(
                    mode=MODE_DEEP_LOW_POWER,
                    is_trading=False,
                    is_low_power=True,
                    in_high_perf_window=False,
                    manager_enabled=False,
                    matched_rule="",
                    reason="offhours_default_low",
                )

    if use_cache:
        with _LOCK:
            _POWER_STATE_CACHE["ts_mono"] = time.monotonic()
            _POWER_STATE_CACHE["state"] = state
    return state


def get_power_mode(
    now: Optional[datetime.datetime] = None,
    *,
    force: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
    is_trading_fn: Optional[Callable[[], bool]] = None,
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
) -> str:
    return get_power_state(
        now,
        force=force,
        cfg=cfg,
        is_trading_fn=is_trading_fn,
        is_trade_day_fn=is_trade_day_fn,
    ).mode


def is_deep_low_power(
    now: Optional[datetime.datetime] = None,
    *,
    force: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
    is_trading_fn: Optional[Callable[[], bool]] = None,
    is_trade_day_fn: Optional[Callable[[datetime.date], Optional[bool]]] = None,
) -> bool:
    return get_power_state(
        now,
        force=force,
        cfg=cfg,
        is_trading_fn=is_trading_fn,
        is_trade_day_fn=is_trade_day_fn,
    ).is_low_power


def adaptive_interval_ms(trading_ms: int, standby_ms: int, low_power_ms: int) -> int:
    """按当前三态返回毫秒级间隔。"""
    mode = get_power_mode()
    if mode == MODE_TRADING:
        return int(trading_ms)
    if mode == MODE_STANDBY:
        return int(standby_ms)
    return int(low_power_ms)


def adaptive_interval_sec(trading_sec: float, standby_sec: float, low_power_sec: float) -> float:
    """按当前三态返回秒级间隔。"""
    mode = get_power_mode()
    if mode == MODE_TRADING:
        return float(trading_sec)
    if mode == MODE_STANDBY:
        return float(standby_sec)
    return float(low_power_sec)


def get_idle_seconds() -> float:
    """距离最近一次键盘/鼠标输入的秒数（零依赖 Win32 API，非 Windows 或异常返回 0.0）。"""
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


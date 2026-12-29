# -*- coding: utf-8 -*-
"""
ATS Alert Notifier
特异黄金信号弹窗与语音反馈通知组件 — 专为高胜率、买卖逻辑特异个股实施弹屏与语音播报
"""

import sys
import os
import time
import json
import threading
import logging
import re
from typing import Optional, Tuple, Dict, List, Any


def _mute_audio_for_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


logger = logging.getLogger("ats.alert_notifier")

try:
    from PyQt6.QtWidgets import QSystemTrayIcon, QMenu, QFrame, QLabel, QVBoxLayout, QHBoxLayout, QPushButton, QApplication
    from PyQt6.QtGui import QIcon, QCursor
    from PyQt6.QtCore import QObject, pyqtSignal, Qt, QTimer, QPoint
    HAS_PYQT = True
except ImportError:
    HAS_PYQT = False


class AlertAckManager:
    """线程安全、按日自动清零的人工确认状态机（「✓ 知晓·今日不报」 / 「👀 继续观察」）。"""

    _instance: Optional["AlertAckManager"] = None
    _instance_lock = threading.Lock()
    _SEVERITY_RANK: Dict[str, int] = {
        "EXHAUSTION_LAUNCH": 1,
        "EXHAUSTION_3V_BREAK": 2,
        "MAIN_UPTREND_CHANNEL": 1,
        "MAIN_UPTREND_PULLBACK": 2,
        "MAIN_UPTREND_BASE_BREAK": 2,
        "EXHAUSTION_PRESSURE_WARN": 2,
        "EBB_EARLY_WARN": 2,
        "NEXT_DAY_WEAK_OPEN": 3,
        "EBB_BREAK_WARN": 4,
        "NEXT_DAY_BREAK_EXIT": 5,
    }

    @classmethod
    def get_instance(cls) -> "AlertAckManager":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_for_test(cls) -> "AlertAckManager":
        with cls._instance_lock:
            cls._instance = cls()
            return cls._instance

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._day: str = time.strftime("%Y-%m-%d")
        self._states: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._listeners: List[Any] = []

    @staticmethod
    def _norm_code(code: str) -> str:
        s = str(code or "").strip().split(".")[0]
        return s.zfill(6) if s.isdigit() else s

    def roll_day(self, now_ts: Optional[float] = None) -> bool:
        """显式跨日滚动清理昨日所有静音/继续观察标记，供 24x7 常驻定时器或跨日刷新调用。"""
        ts = float(now_ts if now_ts is not None else time.time())
        target_day = time.strftime("%Y-%m-%d", time.localtime(ts))
        cleared = 0
        rolled = False
        with self._lock:
            if target_day != self._day:
                cleared = sum(1 for k in self._states if k[0] != target_day)
                self._day = target_day
                self._states = {k: v for k, v in self._states.items() if k[0] == target_day}
                rolled = True
        if rolled:
            logger.info("🌅 [ALERT_ACK] 跨日自动清零旧标记: day=%s cleared=%d", target_day, cleared)
            self._notify_listeners("day_rolled", {"day": target_day, "cleared": cleared})
        return rolled

    def _roll_day_locked(self, now_ts: float) -> str:
        day = time.strftime("%Y-%m-%d", time.localtime(now_ts))
        if day != self._day:
            self._day = day
            self._states = {k: v for k, v in self._states.items() if k[0] == day}
        return day

    def add_listener(self, cb: Any) -> None:
        if not callable(cb):
            return
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: Any) -> None:
        with self._lock:
            try:
                self._listeners.remove(cb)
            except ValueError:
                pass

    def _notify_listeners(self, event: str, record: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event, dict(record))
            except Exception:
                logger.debug("[AlertAckManager] listener error", exc_info=True)

    def ack_mute_today(
        self,
        code: str,
        *,
        name: str = "",
        kind: str = "",
        source: str = "",
        reason: str = "",
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        c6 = self._norm_code(code)
        if not c6:
            return {}
        with self._lock:
            day = self._roll_day_locked(ts)
            rec = {
                "day": day,
                "code": c6,
                "name": str(name or c6),
                "mode": "muted",
                "kind": str(kind or ""),
                "source": str(source or ""),
                "reason": str(reason or ""),
                "ts": ts,
                "until_ts": 0.0,
                "base_price": 0.0,
                "base_pct": 0.0,
                "is_risk": False,
            }
            self._states[(day, c6)] = rec
        logger.info("🔕 [ALERT_ACK] 已确认知晓·今日不再播报: %s (%s) [%s]", rec["name"], c6, rec["kind"] or rec["source"])
        self._notify_listeners("muted", rec)
        return dict(rec)

    def set_continue_observe(
        self,
        code: str,
        *,
        name: str = "",
        kind: str = "",
        source: str = "",
        price: float = 0.0,
        day_pct: float = 0.0,
        snooze_sec: float = 600.0,
        is_risk: Optional[bool] = None,
        auto_default: bool = False,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        c6 = self._norm_code(code)
        if not c6:
            return {}
        kind_s = str(kind or "")
        risk_flag = bool(
            is_risk
            if is_risk is not None
            else (
                kind_s in ("NEXT_DAY_BREAK_EXIT", "NEXT_DAY_WEAK_OPEN", "EXHAUSTION_PRESSURE_WARN", "EBB_BREAK_WARN", "EBB_EARLY_WARN")
                or str(source or "") in ("潮汐退潮预警", "跟单清仓预警")
            )
        )
        with self._lock:
            day = self._roll_day_locked(ts)
            if auto_default:
                existing = self._states.get((day, c6))
                if existing is not None and existing.get("mode") == "muted":
                    return dict(existing)
            rec = {
                "day": day,
                "code": c6,
                "name": str(name or c6),
                "mode": "observing",
                "kind": kind_s,
                "source": str(source or ""),
                "ts": ts,
                "until_ts": ts + max(30.0, float(snooze_sec)),
                "base_price": float(price or 0.0),
                "base_pct": float(day_pct or 0.0),
                "is_risk": risk_flag,
                "auto_default": bool(auto_default),
            }
            self._states[(day, c6)] = rec
        if auto_default:
            logger.info("👀 [ALERT_ACK] 无点击默认进入继续观察(%.0fs): %s (%s) base_px=%.2f base_pct=%+.2f%%", snooze_sec, rec["name"], c6, rec["base_price"], rec["base_pct"])
        else:
            logger.info("👀 [ALERT_ACK] 已设为继续观察(%.0fs): %s (%s) base_px=%.2f base_pct=%+.2f%%", snooze_sec, rec["name"], c6, rec["base_price"], rec["base_pct"])
        self._notify_listeners("observing", rec)
        return dict(rec)

    def unmute_today(
        self,
        code: str,
        *,
        name: str = "",
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        c6 = self._norm_code(code)
        if not c6:
            return {}
        with self._lock:
            day = self._roll_day_locked(ts)
            old = self._states.pop((day, c6), None)
        rec = {"day": day, "code": c6, "name": str(name or (old or {}).get("name") or c6), "mode": "", "ts": ts}
        if old is not None:
            logger.info("🔊 [ALERT_ACK] 已恢复今日语音播报: %s (%s)", rec["name"], c6)
            self._notify_listeners("unmuted", rec)
        return rec

    def should_suppress(
        self,
        code: str,
        *,
        kind: str = "",
        price: float = 0.0,
        day_pct: float = 0.0,
        is_risk: bool = False,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, str, str]:
        ts = float(now_ts if now_ts is not None else time.time())
        c6 = self._norm_code(code)
        if not c6:
            return False, "", ""
        with self._lock:
            day = self._roll_day_locked(ts)
            rec = self._states.get((day, c6))
            if rec is None:
                return False, "", ""
            mode = str(rec.get("mode") or "")
            if mode == "muted":
                return True, "USER_ACK_MUTED", ""
            if mode == "observing":
                base_kind = str(rec.get("kind") or "")
                new_kind = str(kind or "")
                base_rank = int(self._SEVERITY_RANK.get(base_kind, 0))
                new_rank = int(self._SEVERITY_RANK.get(new_kind, 0))
                base_px = float(rec.get("base_price") or 0.0)
                base_pct = float(rec.get("base_pct") or 0.0)
                cur_px = float(price or 0.0)
                cur_pct = float(day_pct or 0.0)
                risk_mode = bool(is_risk or rec.get("is_risk", False))
                sev_up = (new_rank > base_rank and base_rank > 0) or (
                    base_kind == "NEXT_DAY_WEAK_OPEN" and new_kind == "NEXT_DAY_BREAK_EXIT"
                ) or (
                    base_kind == "EXHAUSTION_LAUNCH" and new_kind == "EXHAUSTION_3V_BREAK"
                )
                drop_worse = False
                if risk_mode:
                    if (cur_pct != 0.0 or base_pct != 0.0) and cur_pct <= (base_pct - 1.5):
                        drop_worse = True
                    elif cur_px > 0.0 and base_px > 0.0 and cur_px <= base_px * 0.985:
                        drop_worse = True
                break_stronger = False
                if not risk_mode and (cur_pct != 0.0 or base_pct != 0.0) and cur_pct >= (base_pct + 2.0):
                    break_stronger = True
                if sev_up or drop_worse or break_stronger:
                    self._states.pop((day, c6), None)
                    return False, "OBSERVE_ESCALATED", "【继续观察·异动升级】"
                until_ts = float(rec.get("until_ts") or 0.0)
                if ts < until_ts:
                    return True, "USER_OBSERVE_SNOOZE", ""
                self._states.pop((day, c6), None)
                return False, "OBSERVE_EXPIRED", "【继续观察·复查提醒】"
        return False, "", ""

    def get_status(self, code: str, *, now_ts: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        c6 = self._norm_code(code)
        with self._lock:
            day = self._roll_day_locked(ts)
            rec = self._states.get((day, c6))
            if rec is None:
                return {"mode": "", "label": "", "remain_sec": 0.0, "name": "", "kind": ""}
            mode = str(rec.get("mode") or "")
            if mode == "muted":
                return {
                    "mode": "muted",
                    "label": "🔕已确认",
                    "remain_sec": 0.0,
                    "name": str(rec.get("name") or c6),
                    "kind": str(rec.get("kind") or ""),
                }
            remain = max(0.0, float(rec.get("until_ts") or 0.0) - ts)
            if remain <= 0.0:
                self._states.pop((day, c6), None)
                return {"mode": "", "label": "", "remain_sec": 0.0, "name": "", "kind": ""}
            return {
                "mode": "observing",
                "label": f"👀观察{int(remain // 60) + 1}m",
                "remain_sec": remain,
                "name": str(rec.get("name") or c6),
                "kind": str(rec.get("kind") or ""),
            }

    def get_summary_counts(self, *, now_ts: Optional[float] = None) -> Dict[str, int]:
        ts = float(now_ts if now_ts is not None else time.time())
        muted = 0
        observing = 0
        with self._lock:
            day = self._roll_day_locked(ts)
            stale = []
            for k, rec in self._states.items():
                if k[0] != day:
                    continue
                if rec.get("mode") == "muted":
                    muted += 1
                elif rec.get("mode") == "observing":
                    if ts < float(rec.get("until_ts") or 0.0):
                        observing += 1
                    else:
                        stale.append(k)
            for k in stale:
                self._states.pop(k, None)
        return {"muted": muted, "observing": observing}


_active_toasts = set()
try:
    from sys_utils import get_conf_path, get_app_root, get_base_path
    ALERT_CONFIG_FILE = get_conf_path("alert_notifier_layout.json")
except Exception:
    ALERT_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "alert_notifier_layout.json")
_ALERT_CONFIG_LOCK = threading.Lock()
_has_loaded_screen_config = False

# 全局内存开关缓存
_GLOBAL_VOICE_ENABLED = True
_GLOBAL_TOAST_ENABLED = True

def get_screen_dpi_scale(screen: Optional[Any] = None) -> float:
    """获取指定显示器的真实 DPI 缩放比例 (以标准 96 DPI 为基准 1.0)"""
    if not HAS_PYQT:
        return 1.0
    if not screen:
        screen = QApplication.primaryScreen()
    if not screen:
        return 1.0
    try:
        dpi = screen.logicalDotsPerInch()
        scale = max(0.8, min(3.0, dpi / 96.0))
        return scale
    except Exception:
        return 1.0


def load_toast_screen_config():
    """从本地配置文件安全加载 Toast 显示器、坐标配置与语音/弹窗全局开关，并执行多屏幕物理级自修复与自愈校验"""
    global _has_loaded_screen_config, _GLOBAL_VOICE_ENABLED, _GLOBAL_TOAST_ENABLED
    _has_loaded_screen_config = True
    if not HAS_PYQT:
        return
    custom_pos = None
    target_screen_index = None
    try:
        if os.path.exists(ALERT_CONFIG_FILE):
            with _ALERT_CONFIG_LOCK:
                with open(ALERT_CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    target_screen_index = data.get("target_screen_index", None)
                    pos_data = data.get("custom_pos", None)
                    if isinstance(pos_data, (list, tuple)) and len(pos_data) == 2:
                        custom_pos = (int(pos_data[0]), int(pos_data[1]))
                    _GLOBAL_VOICE_ENABLED = bool(data.get("voice_enabled", True))
                    _GLOBAL_TOAST_ENABLED = bool(data.get("toast_enabled", True))
    except Exception as e:
        logger.debug(f"Load toast config exception: {e}")

    # ── 物理级多屏幕自修复 (Self-Healing Fallback) ──
    try:
        screens = QApplication.screens() if HAS_PYQT and QApplication.instance() else []
        if screens:
            # 1. 屏幕索引失效自修复 (如拔掉副屏后)
            if target_screen_index is not None:
                if not (0 <= target_screen_index < len(screens)):
                    logger.warning(f"⚠️ [ALERT_SCREEN_HEAL] 检测到保存的显示器索引 [{target_screen_index}] 已失效(当前仅有 {len(screens)} 块物理屏幕)，自动自愈复位至主屏幕!")
                    target_screen_index = None
                    save_toast_screen_config(target_screen_index=None, custom_pos=None)

            # 2. 坐标越界与盲区自修复 (如副屏断开或分辨率缩小变异)
            if custom_pos is not None:
                pt = QPoint(custom_pos[0], custom_pos[1])
                is_valid_point = False
                for scr in screens:
                    # 检查点是否在任何一个物理屏幕的可视几何区域内 (给予 30px 外围容错)
                    if scr.geometry().adjusted(-30, -30, 30, 30).contains(pt):
                        is_valid_point = True
                        break
                if not is_valid_point:
                    logger.warning(f"⚠️ [ALERT_SCREEN_HEAL] 检测到持久化坐标 {custom_pos} 落在无效/已断开的屏幕盲区中，自动自愈复位到当前屏幕可视区域!")
                    custom_pos = None
                    save_toast_screen_config(target_screen_index=target_screen_index, custom_pos=None)
    except Exception as e_heal:
        logger.debug(f"Toast screen self-healing check error: {e_heal}")

    InAppToastWidget._target_screen_index = target_screen_index
    InAppToastWidget._custom_pos = custom_pos


_UNSET_VAL = object()

def save_toast_screen_config(target_screen_index: Any = _UNSET_VAL, custom_pos: Any = _UNSET_VAL,
                            voice_enabled: Optional[bool] = None, toast_enabled: Optional[bool] = None):
    """原子写盘持久化保存 Toast 显示器偏好、自定义拖拽坐标与全局语音/弹窗开关到 JSON 文件"""
    global _GLOBAL_VOICE_ENABLED, _GLOBAL_TOAST_ENABLED
    try:
        os.makedirs(os.path.dirname(ALERT_CONFIG_FILE), exist_ok=True)
        # 先读取已有配置保持合并
        existing = {}
        if os.path.exists(ALERT_CONFIG_FILE):
            try:
                with _ALERT_CONFIG_LOCK:
                    with open(ALERT_CONFIG_FILE, "r", encoding="utf-8") as f:
                        existing = json.load(f)
            except Exception:
                existing = {}

        if target_screen_index is not _UNSET_VAL:
            existing["target_screen_index"] = target_screen_index
        elif "target_screen_index" not in existing:
            existing["target_screen_index"] = None

        if custom_pos is not _UNSET_VAL:
            existing["custom_pos"] = list(custom_pos) if custom_pos else None
        elif "custom_pos" not in existing:
            existing["custom_pos"] = None

        if voice_enabled is not None:
            existing["voice_enabled"] = bool(voice_enabled)
            _GLOBAL_VOICE_ENABLED = bool(voice_enabled)
        elif "voice_enabled" not in existing:
            existing["voice_enabled"] = _GLOBAL_VOICE_ENABLED

        if toast_enabled is not None:
            existing["toast_enabled"] = bool(toast_enabled)
            _GLOBAL_TOAST_ENABLED = bool(toast_enabled)
        elif "toast_enabled" not in existing:
            existing["toast_enabled"] = _GLOBAL_TOAST_ENABLED

        existing["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        with _ALERT_CONFIG_LOCK:
            with open(ALERT_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2, ensure_ascii=False)
        logger.info(f"💾 [TOAST_CONFIG] 通知屏幕与开关配置已原子持久化落盘: 显示器索引={existing.get('target_screen_index')}, 语音={existing.get('voice_enabled')}, 弹窗={existing.get('toast_enabled')}")
    except Exception as e:
        logger.warning(f"Save toast config failed: {e}")


def _find_or_open_dialog(app, cls_name: str, opener_method: str = "", attr_name: str = ""):
    """只读查找已打开的独立详情窗口；必要时通过 ATSMainWindow 打开且绝不拉起主窗口。"""
    if not app:
        return None
    try:
        from PyQt6.sip import isdeleted
    except Exception:
        isdeleted = lambda _w: False

    for w in app.topLevelWidgets():
        try:
            if not isdeleted(w) and getattr(getattr(w, "__class__", None), "__name__", "") == cls_name:
                return w
        except Exception:
            continue

    if not opener_method:
        return None

    for w in app.topLevelWidgets():
        try:
            if not isdeleted(w) and getattr(getattr(w, "__class__", None), "__name__", "") == "ATSMainWindow":
                opener = getattr(w, opener_method, None)
                if callable(opener):
                    ret = opener()
                    if ret is not None and not isdeleted(ret):
                        return ret
                    if attr_name:
                        cand = getattr(w, attr_name, None)
                        if cand is not None and not isdeleted(cand):
                            return cand
                break
        except Exception:
            continue

    for w in app.topLevelWidgets():
        try:
            if not isdeleted(w) and getattr(getattr(w, "__class__", None), "__name__", "") == cls_name:
                return w
        except Exception:
            continue
    return None


def _bring_window_only_to_front(target_p: Any) -> None:
    """仅唤醒并置前目标详情/看板窗口本身，绝不附带拉起主窗口。"""
    if target_p is None:
        return
    try:
        # 最小化还原
        if hasattr(target_p, 'isMinimized') and target_p.isMinimized():
            target_p.showNormal()

        # 隐藏恢复
        if hasattr(target_p, 'isHidden') and target_p.isHidden():
            target_p.show()
        elif hasattr(target_p, 'isVisible') and not target_p.isVisible():
            target_p.show()

        # 边缘磁吸收起 (Magnetic Snap Auto Hide) 展开
        if getattr(target_p, 'is_hidden_state', False):
            if hasattr(target_p, 'show_normal_position'):
                target_p.show_normal_position()
            elif hasattr(target_p, '_expand_window'):
                target_p._expand_window()
            elif hasattr(target_p, '_expand_from_snap'):
                target_p._expand_from_snap()
            else:
                target_p.showNormal()

        target_p.show()
        target_p.raise_()
        target_p.activateWindow()
        if sys.platform == "win32":
            try:
                import ctypes
                hwnd = int(target_p.winId())
                user32 = ctypes.windll.user32
                fore_hwnd = user32.GetForegroundWindow()
                fore_thread = user32.GetWindowThreadProcessId(fore_hwnd, None)
                curr_thread = ctypes.windll.kernel32.GetCurrentThreadId()
                if fore_thread and fore_thread != curr_thread:
                    user32.AttachThreadInput(curr_thread, fore_thread, True)
                    try:
                        user32.BringWindowToTop(hwnd)
                        user32.SetForegroundWindow(hwnd)
                        user32.SetFocus(hwnd)
                    finally:
                        user32.AttachThreadInput(curr_thread, fore_thread, False)
                else:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
    except Exception as e_w:
        logger.debug(f"Activate target window error: {e_w}")


def activate_and_locate_target_window(parent: Optional[Any], code: str = "", reason: str = "", source: str = ""):
    """精确唤醒目标详情/看板窗口并在其中高亮定位股票，绝不把 ATS 主窗口拉起或提到最前。"""
    if not HAS_PYQT:
        return

    app = QApplication.instance()
    src_s = str(source or "").strip()
    rsn_s = str(reason or "").strip()
    target_p = parent

    if target_p is not None:
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(target_p):
                target_p = None
        except Exception:
            pass

    def _cls_name(w: Any) -> str:
        return getattr(getattr(w, "__class__", None), "__name__", "") if w is not None else ""

    is_hot_pool = (src_s == "梯度热榜") or ("梯度热榜" in rsn_s)
    is_fusion_launch = (src_s == "融合梯度主升")
    is_ladder = (src_s == "每日天梯") or ("每日天梯" in rsn_s)
    is_hot_sector = (src_s in ("龙头突击", "赛道热榜")) or ("龙头突击" in rsn_s)
    is_tide_catch = (
        (src_s in ("潮汐捕手", "潮汐板块轮转", "多日捕手", "潮汐退潮预警", "潮汐生态接替", "潮汐钟摆V3", "潮汐超跌反攻", "潮汐主升结构"))
        or ("潮汐影子确认" in rsn_s)
        or ("板块轮转" in rsn_s)
        or ("新主线起势" in rsn_s)
        or ("新生态接替" in rsn_s)
        or ("钟摆率先冒头" in rsn_s)
        or ("钟摆引领冲关" in rsn_s)
        or ("钟摆突发异动" in rsn_s)
        or ("底转主升" in rsn_s)
        or ("主升回踩" in rsn_s)
        or ("通道主升" in rsn_s)
        or ("多日主升" in rsn_s)
        or ("退潮警报" in rsn_s)
        or ("退潮预警" in rsn_s)
        or ("破位退潮" in rsn_s)
    )
    is_tdx_watchlist = (src_s == "TDX自选监控")
    is_follow_strategy = src_s in ("跟单策略执行", "跟单清仓预警")

    if is_tdx_watchlist and _cls_name(target_p) != "TdxWatchlistDialog":
        target_p = _find_or_open_dialog(
            app, "TdxWatchlistDialog", "open_tdx_watchlist_monitor", attr_name="_tdx_watchlist_dialog"
        )
    elif is_follow_strategy and _cls_name(target_p) != "FollowStrategyManagerDialog":
        target_p = _find_or_open_dialog(
            app, "FollowStrategyManagerDialog", "open_follow_strategy_manager", attr_name="_follow_strategy_dlg"
        )
    elif is_hot_pool and _cls_name(target_p) != "FusionLadderDialog":
        target_p = _find_or_open_dialog(app, "FusionLadderDialog", "open_fusion_ladder")
    elif is_fusion_launch and _cls_name(target_p) != "FusionLadderDialog":
        existing_fusion = _find_or_open_dialog(app, "FusionLadderDialog")
        if existing_fusion is not None:
            target_p = existing_fusion
    elif is_tide_catch and _cls_name(target_p) != "MarketTideDialog":
        target_p = _find_or_open_dialog(
            app, "MarketTideDialog", "open_market_tide", attr_name="market_tide_dialog"
        )
    elif is_ladder and _cls_name(target_p) != "DailyLimitUpDialog":
        target_p = _find_or_open_dialog(
            app, "DailyLimitUpDialog", "open_daily_limit_up_analyzer", attr_name="daily_limit_up_dialog"
        )
    elif is_hot_sector and _cls_name(target_p) != "HotSectorLeaderboardDialog":
        target_p = _find_or_open_dialog(
            app, "HotSectorLeaderboardDialog", "open_hot_sector_leaderboard", attr_name="hot_sector_dialog"
        )

    # 1. 若仍无目标窗口，优先在已打开的非主控详情看板中寻找，绝不主动用 ATSMainWindow 顶替详情窗抢占前台
    if target_p is None and app:
        active_w = app.activeWindow()
        active_cls = _cls_name(active_w)
        if active_w and active_cls not in ("InAppToastWidget", "ATSMainWindow"):
            target_p = active_w
        else:
            for w in app.topLevelWidgets():
                if w.isVisible() and _cls_name(w) in (
                    "DailyLimitUpDialog", "HotSectorLeaderboardDialog", "MultiPeriodDialog",
                    "IPOSubnewDetectorDialog", "IPOCommandRoomDialog", "FusionLadderDialog",
                    "DragonLeaderMonitorDialog",
                ):
                    target_p = w
                    break
            if target_p is None:
                target_p = _find_or_open_dialog(app, "ATSMainWindow")

    # 2. 物理级唤醒与置顶展示：仅唤醒独立详情/看板窗口；若目标为 ATSMainWindow，禁止拉起或置前主窗口！
    is_main_window = (_cls_name(target_p) == "ATSMainWindow")
    if target_p is not None and not is_main_window:
        _bring_window_only_to_front(target_p)

    # 3. 股票联动与定位
    if code:
        code_str = str(code).strip().zfill(6)
        p_name = _cls_name(target_p) or "None"
        logger.info(f"🎯 [TOAST_LINK] 直达唤醒来源窗口 [{p_name}] 并高亮定位标的: {code_str}")

        if target_p is not None:
            # 若目标为天梯热榜对话框且无 locate_stock_in_table 时兜底切换 Tab 1
            if p_name == "FusionLadderDialog" and not hasattr(target_p, 'locate_stock_in_table'):
                if hasattr(target_p, "tabs") and hasattr(target_p.tabs, "setCurrentIndex"):
                    target_p.tabs.setCurrentIndex(1)
            # 优先 locate_stock_in_table (DailyLimitUpDialog, HotSectorLeaderboardDialog, MultiPeriodDialog, FusionLadderDialog, TdxWatchlistDialog)
            if hasattr(target_p, 'locate_stock_in_table'):
                loc_ret = None
                try:
                    loc_ret = target_p.locate_stock_in_table(code_str, auto_popup=True, reason=reason)
                except TypeError:
                    try:
                        loc_ret = target_p.locate_stock_in_table(code_str, auto_popup=True)
                    except Exception as e_loc:
                        logger.warning(f"locate_stock_in_table error: {e_loc}")
                except Exception as e_loc:
                    logger.warning(f"locate_stock_in_table error: {e_loc}")

                # 仅当明确返回 False 时兜底到 ATS 联动与默认个股详情页（绝不拉起 ATSMainWindow 本身）
                if loc_ret is False:
                    mw = getattr(target_p, 'main_window', None)
                    if mw is None or _cls_name(mw) != "ATSMainWindow":
                        mw = _find_or_open_dialog(app, "ATSMainWindow")
                    if mw is not None:
                        name_str = code_str
                        get_nm = getattr(mw, 'get_stock_name', None)
                        if callable(get_nm):
                            try:
                                nm_cand = get_nm(code_str)
                                if nm_cand:
                                    name_str = str(nm_cand)
                            except Exception:
                                pass
                        link_fn = getattr(mw, 'link_stock', None)
                        if callable(link_fn):
                            try:
                                link_fn(code_str, name_str, force=True)
                            except TypeError:
                                try:
                                    link_fn(code_str, name_str)
                                except Exception as e_lnk:
                                    logger.warning(f"fallback link_stock error: {e_lnk}")
                            except Exception as e_lnk:
                                logger.warning(f"fallback link_stock error: {e_lnk}")
                        click_fn = getattr(mw, 'on_stock_clicked', None)
                        if callable(click_fn):
                            rsn_clean = str(reason or "").strip()
                            if "【逻辑】:" in rsn_clean:
                                rsn_clean = rsn_clean.split("【逻辑】:", 1)[1].strip()
                            elif "【逻辑】：" in rsn_clean:
                                rsn_clean = rsn_clean.split("【逻辑】：", 1)[1].strip()
                            ctx = {
                                "position": f"{src_s or '预警弹窗'} (未在当前列表命中)",
                                "reason": rsn_clean or "预警弹窗跳转联动",
                                "status": f"代码: {code_str} | 已按ATS联动设置同步",
                            }
                            try:
                                click_fn(code_str, name_str, context_info=ctx)
                            except TypeError:
                                try:
                                    click_fn(code_str, name_str)
                                except Exception as e_clk:
                                    logger.warning(f"fallback on_stock_clicked error: {e_clk}")
                            except Exception as e_clk:
                                logger.warning(f"fallback on_stock_clicked error: {e_clk}")

            # ATS 主窗口：仅静默定位并弹出独立 StockDetailDialog 详情小窗，绝不拉起 ATSMainWindow 本身
            elif hasattr(target_p, 'locate_stock_in_tree'):
                try:
                    target_p.locate_stock_in_tree(code_str, auto_popup=True)
                except Exception as e_loc:
                    logger.warning(f"locate_stock_in_tree error: {e_loc}")

            # 兜底广播联动
            elif hasattr(target_p, 'link_stock'):
                try:
                    target_p.link_stock(code_str)
                except Exception:
                    pass


class InAppToastWidget(QFrame if HAS_PYQT else object):
    """应用内半透明高分屏自适应 Toast 卡片 (支持不同 DPI/分辨率自适应、自由跨屏拖拽与点击联动)"""
    _custom_pos: Optional[Tuple[int, int]] = None  # 跨屏幕自定义持久化坐标 (全局记忆)
    _target_screen_index: Optional[int] = None

    def __init__(
        self,
        title,
        message,
        code="",
        parent=None,
        source: str = "",
        *,
        show_ack_actions: bool = False,
        alert_kind: str = "",
        price: float = 0.0,
        day_pct: float = 0.0,
        stock_name: str = "",
    ):
        if not HAS_PYQT:
            return
        super().__init__(None) # 使用独立 Tool 浮窗，全屏幕弹出，支持自由跨屏拖动
        
        # 确保首次弹窗时已加载持久化配置与完成自愈检查
        global _has_loaded_screen_config
        if not _has_loaded_screen_config:
            load_toast_screen_config()
        self.code = str(code).strip()
        self.target_parent = parent
        self.title_text = title
        self.message_text = message
        self.source_text = str(source or "").strip()
        self.alert_kind = str(alert_kind or "").strip()
        self.alert_price = float(price or 0.0)
        self.alert_day_pct = float(day_pct or 0.0)
        self.stock_name = str(stock_name or self.code).strip()
        self.show_ack_actions = bool(show_ack_actions and len(self.code) == 6 and self.code.isdigit())
        self._user_ack_handled = False
        self.btn_ack_mute = None
        self.btn_observe = None
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        
        # 拖拽状态与当前屏幕
        self._drag_pos = None
        self._press_pos = None
        self._is_dragging = False
        self._current_screen = None

        tip_str = "💡 点击即可在列表中高亮定位并联动分析\n🖱️ 按住鼠标左键可自由拖动至副屏/任意屏幕记忆通知位置"
        if self.code:
            tip_str = f"💡 点击即可在列表中自动高亮定位 [{self.code}] 并联动分析\n🖱️ 按住鼠标左键可自由拖动至副屏/任意屏幕记忆通知位置"
        self.setToolTip(tip_str)
        
        # 强引用注册，防止 Python 垃圾回收器 (GC) 提前销毁弹窗
        _active_toasts.add(self)

        # ── 1. 确定目标显示器 ──
        target_screen = None
        # 1.1 检查用户是否自定义了拖拽坐标所在屏幕
        if InAppToastWidget._custom_pos is not None:
            cx, cy = InAppToastWidget._custom_pos
            from PyQt6.QtCore import QPoint
            scr = QApplication.screenAt(QPoint(cx, cy))
            if scr:
                target_screen = scr

        # 1.2 检查托盘右键菜单指定的显示器
        if not target_screen and getattr(InAppToastWidget, '_target_screen_index', None) is not None:
            screens = QApplication.screens()
            tgt_idx = InAppToastWidget._target_screen_index
            if 0 <= tgt_idx < len(screens):
                target_screen = screens[tgt_idx]

        # 1.3 检查父窗口所在屏幕
        if not target_screen:
            if parent and hasattr(parent, 'screen') and parent.screen():
                target_screen = parent.screen()
            elif parent and hasattr(parent, 'window') and parent.window() and parent.window().screen():
                target_screen = parent.window().screen()

        if not target_screen and HAS_PYQT:
            try:
                from PyQt6.QtGui import QCursor
                target_screen = QApplication.screenAt(QCursor.pos())
            except Exception:
                pass

        if not target_screen:
            target_screen = QApplication.primaryScreen()

        self._current_screen = target_screen

        # ── 2. 根据目标显示器的 DPI 与分辨率动态自适应尺寸与字号 ──
        # Qt widget geometry and CSS pixels are already device-independent.
        scale = 1.0
        self._current_scale = scale

        line_count = str(message).count('\n') + 1
        base_w = max(260, 275) if line_count > 2 else 260
        base_h = max(94, 26 + line_count * 18) if line_count > 2 else 94
        if self.show_ack_actions:
            base_w = max(296, base_w)
            base_h += 32
        self.card_w = int(base_w * scale)
        self.card_h = int(base_h * scale)
        title_f_size = max(11, int(12 * scale))
        msg_f_size = max(9, int(10 * scale))
        pad_lr = max(8, int(11 * scale))
        pad_tb = max(6, int(9 * scale))

        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(pad_lr, pad_tb, pad_lr, pad_tb)
        self.layout.setSpacing(max(3, int(4 * scale)))
        
        self.lbl_t = QLabel(title, self)
        self.lbl_t.setStyleSheet(f"color: #ffca28; font-weight: bold; font-size: {title_f_size}px; background: transparent;")
        self.lbl_m = QLabel(message, self)
        self.lbl_m.setWordWrap(True)
        self.lbl_m.setStyleSheet(f"color: #e2e8f0; font-size: {msg_f_size}px; background: transparent; line-height: 1.35;")
        
        self.layout.addWidget(self.lbl_t)
        self.layout.addWidget(self.lbl_m)
        if self.show_ack_actions:
            btn_row = QHBoxLayout()
            btn_row.setContentsMargins(0, 2, 0, 0)
            btn_row.setSpacing(6)
            self.btn_ack_mute = QPushButton("✓ 知晓·今日不报", self)
            self.btn_ack_mute.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.btn_ack_mute.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_ack_mute.setStyleSheet(
                "QPushButton { background: #132a2e; color: #5eead4; border: 1px solid #0d9488; "
                "border-radius: 3px; padding: 3px 8px; font-size: 10px; font-weight: bold; } "
                "QPushButton:hover { background: #0f766e; color: #ffffff; }"
            )
            self.btn_ack_mute.clicked.connect(self._on_ack_mute_clicked)
            self.btn_observe = QPushButton("👀 继续观察", self)
            self.btn_observe.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.btn_observe.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_observe.setStyleSheet(
                "QPushButton { background: #2c2112; color: #fcd34d; border: 1px solid #d97706; "
                "border-radius: 3px; padding: 3px 8px; font-size: 10px; font-weight: bold; } "
                "QPushButton:hover { background: #b45309; color: #ffffff; }"
            )
            self.btn_observe.clicked.connect(self._on_continue_observe_clicked)
            btn_row.addWidget(self.btn_ack_mute)
            btn_row.addWidget(self.btn_observe)
            btn_row.addStretch(1)
            self.layout.addLayout(btn_row)
        
        # 100% 纯不透明实色背景 + 1px 霓虹蓝精致高对比边框
        self.setStyleSheet(f"""
            InAppToastWidget {{
                background-color: #0f172a;
                border: 1px solid #00b0ff;
                border-radius: 6px;
            }}
            InAppToastWidget:hover {{
                border-color: #00e676;
                background-color: #1e293b;
            }}
        """)
        
        self.resize(self.card_w, self.card_h)
        
        # ── 3. 初始位置计算 ──
        if InAppToastWidget._custom_pos is not None:
            cx, cy = InAppToastWidget._custom_pos
            self.move(cx, cy)
        else:
            if target_screen:
                try:
                    s_geom = target_screen.availableGeometry()
                    pos_x = s_geom.right() - self.card_w - int(15 * scale)
                    pos_y = s_geom.bottom() - self.card_h - int(15 * scale)
                    self.move(max(s_geom.left() + 10, pos_x), max(s_geom.top() + 10, pos_y))
                except Exception:
                    self.move(100, 100)
            else:
                self.move(100, 100)

        self.show()
        self.raise_()

    def _adapt_to_screen_dpi(self, new_screen):
        """跨屏幕拖拽时动态根据新屏幕 DPI 自适应调整尺寸与字号"""
        if not new_screen or new_screen == self._current_screen:
            return
        self._current_screen = new_screen
        scale = 1.0
        if abs(scale - self._current_scale) < 0.05:
            return
        
        self._current_scale = scale
        line_count = str(getattr(self, 'message_text', '')).count('\n') + 1
        base_w = max(260, 275) if line_count > 2 else 260
        base_h = max(94, 26 + line_count * 18) if line_count > 2 else 94
        self.card_w = int(base_w * scale)
        self.card_h = int(base_h * scale)
        title_f_size = max(11, int(12 * scale))
        msg_f_size = max(9, int(10 * scale))
        pad_lr = max(8, int(11 * scale))
        pad_tb = max(6, int(9 * scale))

        self.layout.setContentsMargins(pad_lr, pad_tb, pad_lr, pad_tb)
        self.layout.setSpacing(max(3, int(4 * scale)))
        self.lbl_t.setStyleSheet(f"color: #ffca28; font-weight: bold; font-size: {title_f_size}px; background: transparent;")
        self.lbl_m.setStyleSheet(f"color: #e2e8f0; font-size: {msg_f_size}px; background: transparent; line-height: 1.35;")
        self.resize(self.card_w, self.card_h)

    def apply_default_continue_observe_if_unhandled(self) -> bool:
        """无点击操作关闭/超时/切换时，默认进入继续观察（绝不覆盖已手动确认知晓的静音状态）。"""
        if not self.show_ack_actions or self._user_ack_handled:
            return False
        self._user_ack_handled = True
        notifier = AlertNotifier.get_instance() if hasattr(AlertNotifier, 'get_instance') else None
        if notifier is not None and getattr(notifier, '_shutting_down', False):
            return False
        AlertAckManager.get_instance().set_continue_observe(
            self.code,
            name=self.stock_name,
            kind=self.alert_kind,
            source=self.source_text,
            price=self.alert_price,
            day_pct=self.alert_day_pct,
            auto_default=True,
        )
        return True

    def closeEvent(self, event):
        """关闭时未手动点击确认则默认进入继续观察，并主动从强引用池解绑。"""
        self.apply_default_continue_observe_if_unhandled()
        _active_toasts.discard(self)
        super().closeEvent(event)

    def _is_ack_button_hit(self, event) -> bool:
        try:
            child = self.childAt(event.position().toPoint())
            return child is not None and child in (self.btn_ack_mute, self.btn_observe)
        except Exception:
            return False

    def _dismiss_toast_and_advance_queue(self, *, stop_speech: bool = True) -> None:
        try:
            self.hide()
            self.close()
        except Exception:
            pass
        notifier = AlertNotifier.get_instance() if hasattr(AlertNotifier, 'get_instance') else None
        if notifier is not None and getattr(notifier, '_current_toast', None) is self:
            cur_it = getattr(notifier, '_current_item', None)
            notifier._current_toast = None
            notifier._is_busy = False
            notifier._current_item = None
            notifier._active_item_token = None
            notifier._active_voice_token = None
            notifier._active_market_volume_token = None
            if stop_speech and isinstance(cur_it, dict) and cur_it.get('type') != 'market_volume':
                notifier._stop_active_item_speech(cur_it.get('code'))
            if getattr(notifier, '_notify_queue', None):
                AlertNotifier._schedule_queue_processing(notifier, 150)

    def _on_ack_mute_clicked(self) -> None:
        self._user_ack_handled = True
        AlertAckManager.get_instance().ack_mute_today(
            self.code,
            name=self.stock_name,
            kind=self.alert_kind,
            source=self.source_text,
            reason=self.message_text,
        )
        self._dismiss_toast_and_advance_queue(stop_speech=True)

    def _on_continue_observe_clicked(self) -> None:
        self._user_ack_handled = True
        AlertAckManager.get_instance().set_continue_observe(
            self.code,
            name=self.stock_name,
            kind=self.alert_kind,
            source=self.source_text,
            price=self.alert_price,
            day_pct=self.alert_day_pct,
            auto_default=False,
        )
        self._dismiss_toast_and_advance_queue(stop_speech=True)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._is_ack_button_hit(event):
                event.accept()
                return
            self._press_pos = event.globalPosition().toPoint()
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._is_dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and self._drag_pos:
            curr_pos = event.globalPosition().toPoint()
            if self._press_pos and (curr_pos - self._press_pos).manhattanLength() > 4:
                self._is_dragging = True
                self.move(curr_pos - self._drag_pos)
                
                # 动态检测跨屏 DPI 适配
                try:
                    scr = QApplication.screenAt(curr_pos)
                    if scr:
                        self._adapt_to_screen_dpi(scr)
                except Exception:
                    pass
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._is_ack_button_hit(event):
                event.accept()
                return
            if self._is_dragging:
                # 用户完成了跨屏幕拖拽：记录自定义坐标并原子落盘持久化，后续所有通知均在此时拖动的新屏幕位置弹出！
                InAppToastWidget._custom_pos = (self.x(), self.y())
                save_toast_screen_config(InAppToastWidget._target_screen_index, InAppToastWidget._custom_pos)
                logger.info(f"📍 [TOAST_DRAG] 用户已将通知窗口拖动至新屏幕坐标: {InAppToastWidget._custom_pos} (已持久化)，后续通知将在此屏幕展示")
                self._is_dragging = False
                self._drag_pos = None
                self._press_pos = None
                return
            
            # 纯单击触发直达唤醒并定位来源窗口与股票
            self._is_dragging = False
            self._drag_pos = None
            self._press_pos = None

            parent = getattr(self, 'target_parent', None) or self.parent()
            code = self.code
            reason = getattr(self, 'message_text', '')
            source = getattr(self, 'source_text', '')

            # 纯单击卡片主体跳转定位：若用户未点「知晓·今日不报」，先默认进入继续观察
            self.apply_default_continue_observe_if_unhandled()
            try:
                self.hide()
                self.close()
            except Exception:
                pass

            # 释放通知器繁忙状态、作废当前条目 token 并按需停止非受保护语音，允许后续信号顺畅接续
            notifier = AlertNotifier.get_instance() if hasattr(AlertNotifier, 'get_instance') else None
            if notifier is not None and getattr(notifier, '_current_toast', None) is self:
                cur_it = getattr(notifier, '_current_item', None)
                notifier._current_toast = None
                notifier._is_busy = False
                notifier._current_item = None
                notifier._active_item_token = None
                notifier._active_voice_token = None
                notifier._active_market_volume_token = None
                if isinstance(cur_it, dict) and cur_it.get('type') != 'market_volume':
                    notifier._stop_active_item_speech(cur_it.get('code'))
                if getattr(notifier, '_notify_queue', None):
                    AlertNotifier._schedule_queue_processing(notifier, 150)

            # 异步调度 20ms：激活目标详情窗口并定位联动
            if HAS_PYQT:
                QTimer.singleShot(20, lambda: activate_and_locate_target_window(parent, code, reason, source=source))
            else:
                activate_and_locate_target_window(parent, code, reason, source=source)
        super().mouseReleaseEvent(event)


def _format_tide_voice_text(name: str, reason: str) -> str:
    """精简播报潮汐核心执行信息（标识、标的、现价、止损），最大化缩短 TTS 耗时。"""
    reason_s = str(reason or "").strip()
    is_replay_test = "回放测试" in reason_s
    parts = ["回放" if is_replay_test else "潮汐", str(name or "").strip()]

    m_px = re.search(r"现价\s*(\d+(?:\.\d+)?)", reason_s)
    m_inv = re.search(r"失效<\s*(\d+(?:\.\d+)?)", reason_s)

    if m_px:
        parts.append(f"现价{m_px.group(1)}")
    if m_inv:
        parts.append(f"止损{m_inv.group(1)}")

    if not (m_px or m_inv):
        parts.append("卖一有量")
    return "，".join(p for p in parts if p)


class AlertNotifier(QObject if HAS_PYQT else object):
    """黄金特异信号桌面弹窗与语音通知器 (支持跨线程安全投递、串行轮播队列与全局开关)"""
    
    _instance = None
    if HAS_PYQT:
        sig_notify_request = pyqtSignal(dict)
        sig_voice_item_done = pyqtSignal(int)
    
    @classmethod
    def get_instance(cls) -> 'AlertNotifier':
        if cls._instance is not None and HAS_PYQT:
            try:
                from PyQt6.sip import isdeleted
                if isdeleted(cls._instance):
                    cls._instance = None
            except Exception:
                pass
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __new__(cls, *args, **kwargs):
        if cls._instance is not None and HAS_PYQT:
            try:
                from PyQt6.sip import isdeleted
                if isdeleted(cls._instance):
                    cls._instance = None
            except Exception:
                pass
        if cls._instance is None:
            if HAS_PYQT:
                cls._instance = super().__new__(cls)
                QObject.__init__(cls._instance)
            else:
                cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
        
    def __init__(self, *args, **kwargs):
        if getattr(self, '_initialized', False):
            return
        self._initialized = True
        self._shutting_down = False
        self._voice_stop_event = threading.Event()
        self._voice_lock = threading.Lock()
        self._queue_lock = threading.RLock()
        self._voice_threads = []
        self.tray_icon = None
        self._state_day = time.strftime("%Y-%m-%d")
        self._stock_alert_state: Dict[str, dict] = {}  # 单股详细历史报警状态 (包含 ts, score, reason, source)
        self._observer_alert_state: Dict[str, dict] = {}  # 观察层冷却状态 (不污染业务账本/SignalLedger)
        self._last_alert_ts = {}  # 单股冷却时间戳
        self._last_global_ts = 0.0 # 全局冷却
        self._last_notified_code = None
        self._last_parent = None
        self._last_source = ""
        self._last_reject_reason: Optional[str] = None
        self._MAX_NOTIFY_QUEUE_SIZE = 8
        self._MAX_INFO_QUEUE_SIZE = 4
        self._dropped_overflow_count = 0
        self._telemetry_lock = threading.Lock()
        self._accepted_by_source: Dict[str, int] = {}
        self._rejected_by_reason: Dict[str, int] = {}
        self._silent_subchannel_warned_mono: float = 0.0
        
        # 串行轮播通知队列与全量环形历史留痕
        import collections
        self._notify_queue = collections.deque()
        self._alert_history = collections.deque(maxlen=300)
        self._history_lock = threading.Lock()
        self._force_record_spool = False
        self._is_busy = False
        self._current_toast = None
        self._current_item = None
        self._market_volume_token = 0
        self._active_market_volume_token = None
        self._voice_seq_token = 0
        self._active_voice_token = None
        self._active_item_token = None
        self._active_item_shown_mono = 0.0
        self._active_item_min_dwell = 0.0
        load_toast_screen_config()
        
        # 跨线程安全投递绑定与主线程依附保障
        if HAS_PYQT:
            try:
                app = QApplication.instance()
                if app:
                    app_thread = app.thread()
                    if self.thread() != app_thread:
                        self.moveToThread(app_thread)
                from PyQt6.QtCore import Qt
                self.sig_notify_request.connect(self._enqueue_notification_item, Qt.ConnectionType.QueuedConnection)
                self.sig_voice_item_done.connect(self._on_voice_item_done, Qt.ConnectionType.QueuedConnection)
            except Exception as e_sig:
                logger.debug(f"Signal connect error: {e_sig}")

        self._init_tray()

    def is_voice_enabled(self) -> bool:
        """获取当前全局语音播报开关状态"""
        if getattr(self, '_shutting_down', False):
            return False
        global _GLOBAL_VOICE_ENABLED
        return _GLOBAL_VOICE_ENABLED

    def set_voice_enabled(self, enabled: bool):
        """设置并原子持久化全局语音播报开关"""
        global _GLOBAL_VOICE_ENABLED
        _GLOBAL_VOICE_ENABLED = bool(enabled)
        save_toast_screen_config(voice_enabled=bool(enabled))
        logger.info(f"🔊 [ALERT_NOTIFIER] 全局语音播报已{'开启' if enabled else '关闭并静音'}")

    def is_toast_enabled(self) -> bool:
        """获取当前全局桌面弹窗开关状态"""
        global _GLOBAL_TOAST_ENABLED
        return _GLOBAL_TOAST_ENABLED

    def set_toast_enabled(self, enabled: bool):
        """设置并原子持久化全局桌面弹窗开关"""
        global _GLOBAL_TOAST_ENABLED
        _GLOBAL_TOAST_ENABLED = bool(enabled)
        save_toast_screen_config(toast_enabled=bool(enabled))
        logger.info(f"💬 [ALERT_NOTIFIER] 全局桌面弹窗通知已{'开启' if enabled else '关闭'}")

    def _reset_daily_state_if_needed(self, now_ts: Optional[float] = None) -> None:
        """跨交易日/自然日自动清空观察层、单股冷却字典与人工确认状态，避免陈旧状态跨日残留。"""
        ts = float(now_ts if now_ts is not None else time.time())
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        with self._queue_lock:
            if getattr(self, "_state_day", None) != day:
                self._state_day = day
                self._observer_alert_state.clear()
                self._stock_alert_state.clear()
                self._last_alert_ts.clear()
        AlertAckManager.get_instance().roll_day(ts)

    def _stop_active_item_speech(self, key: Optional[str] = None) -> None:
        """尝试中断当前非受保护条目的朗读（绝不强建未初始化的 AlertManager 单例）。"""
        try:
            am_mod = sys.modules.get("alert_manager")
            am_cls = getattr(am_mod, "AlertManager", None) if am_mod is not None else None
            mgr = getattr(am_cls, "_instance", None) if am_cls is not None else None
            if mgr is not None and hasattr(mgr, "stop_current_speech"):
                mgr.stop_current_speech(key=str(key) if key else None)
        except Exception:
            pass

    @staticmethod
    def _observer_channel_group(item: dict) -> str:
        """观察层按信号类别分组冷却，避免同股的买点与退潮风险/背景轮播互相拦截。"""
        source_str = str(item.get('source') or '').strip()
        reason_str = str(item.get('reason') or '')
        if source_str in ('潮汐退潮预警', '跟单清仓预警') or any(
            kw in reason_str for kw in ('退潮警报', '退潮预警', '退潮破位', '去弱淘汰', '破位退潮', '尾仓必清', '硬止损清仓', '次日不及预期', '破位止损', '遇阻警示')
        ):
            return 'EBB_RISK'
        if any(kw in reason_str for kw in ('强度热榜持续播报', '每日强度跟踪')):
            return 'ROTATION_INFO'
        return 'ACTION_SIGNAL'

    def _bump_accept_telemetry(self, source: str) -> None:
        key = str(source or 'DEFAULT').strip() or 'DEFAULT'
        lock = getattr(self, '_telemetry_lock', None)
        if lock is not None:
            with lock:
                self._accepted_by_source[key] = self._accepted_by_source.get(key, 0) + 1
        else:
            self._accepted_by_source[key] = self._accepted_by_source.get(key, 0) + 1

    def _bump_reject_telemetry(self, reason: str) -> None:
        key = str(reason or 'unknown').strip() or 'unknown'
        self._last_reject_reason = key
        lock = getattr(self, '_telemetry_lock', None)
        if lock is not None:
            with lock:
                self._rejected_by_reason[key] = self._rejected_by_reason.get(key, 0) + 1
        else:
            self._rejected_by_reason[key] = self._rejected_by_reason.get(key, 0) + 1

    @staticmethod
    def _safe_is_tide_voice_enabled() -> bool:
        try:
            from ats.ui.market_tide_dialog import is_tide_voice_alert_enabled
            return bool(is_tide_voice_alert_enabled())
        except Exception:
            return True

    @staticmethod
    def _safe_set_tide_voice_enabled(enabled: bool) -> None:
        try:
            from ats.ui.market_tide_dialog import set_tide_voice_alert_enabled
            set_tide_voice_alert_enabled(bool(enabled))
        except Exception:
            pass

    @staticmethod
    def _safe_is_hot_pool_enabled() -> bool:
        try:
            from ats.ui.fusion_ladder_dialog import is_hot_pool_notification_enabled
            return bool(is_hot_pool_notification_enabled())
        except Exception:
            return True

    @staticmethod
    def _safe_set_hot_pool_enabled(enabled: bool) -> None:
        try:
            from ats.ui.fusion_ladder_dialog import set_hot_pool_notification_enabled
            set_hot_pool_notification_enabled(bool(enabled))
        except Exception:
            pass

    def get_telemetry(self) -> Dict[str, Any]:
        """返回全局开关、子通道开关、队列深度及接受/拒收统计，便于排查静默漏报。"""
        q_lock = getattr(self, '_queue_lock', None)
        if q_lock is not None:
            with q_lock:
                q_len = len(self._notify_queue)
        else:
            q_len = len(getattr(self, '_notify_queue', ()) or ())
        t_lock = getattr(self, '_telemetry_lock', None)
        if t_lock is not None:
            with t_lock:
                acc = dict(self._accepted_by_source)
                rej = dict(self._rejected_by_reason)
        else:
            acc = dict(getattr(self, '_accepted_by_source', {}))
            rej = dict(getattr(self, '_rejected_by_reason', {}))
        return {
            'voice_enabled': self.is_voice_enabled(),
            'toast_enabled': self.is_toast_enabled(),
            'tide_voice_enabled': self._safe_is_tide_voice_enabled(),
            'hot_pool_notify_enabled': self._safe_is_hot_pool_enabled(),
            'queue_len': int(q_len),
            'is_busy': bool(getattr(self, '_is_busy', False)),
            'dropped_overflow_count': int(getattr(self, '_dropped_overflow_count', 0)),
            'accepted_by_source': acc,
            'rejected_by_reason': rej,
        }

    @staticmethod
    def _dedup_key_for_item(item: dict) -> str:
        """区分单股信号与板块/群体级 P0 警报的冷却/去重键，避免同领涨股或 000001 兜底代码互相拦截。"""
        source_str = str(item.get('source') or '').strip()
        reason_str = str(item.get('reason') or '')
        name_str = str(item.get('name') or '').strip()
        code_str = str(item.get('code') or '').zfill(6)
        is_group_or_sector = (
            source_str == '潮汐板块轮转'
            or any(kw in reason_str for kw in ('主线退潮', '群体退潮', '板块轮转', '新主线起势'))
        )
        if is_group_or_sector:
            label = name_str or reason_str[:24] or code_str
            return f"GROUP:{source_str}:{label}"
        return code_str

    def clear_queue(self):
        """立即一键静音并清空所有排队积压的通知与当前弹窗"""
        with self._queue_lock:
            self._notify_queue.clear()
        self._active_item_token = None
        self._active_voice_token = None
        self._active_market_volume_token = None
        if self._current_toast:
            try:
                fn_def = getattr(self._current_toast, 'apply_default_continue_observe_if_unhandled', None)
                if callable(fn_def):
                    fn_def()
                self._current_toast.close()
            except Exception:
                pass
            self._current_toast = None
        self._is_busy = False
        self._current_item = None
        logger.info("🛑 [ALERT_NOTIFIER] 已一键清空全部待播报通知队列与当前弹窗")

    def purge_hot_pool_alerts(self):
        """清空队列中待展示的梯度热榜通知，并立即关闭当前正在展示的梯度热榜弹窗。"""
        from collections import deque
        with self._queue_lock:
            remaining = deque()
            purged = 0
            for it in self._notify_queue:
                src = str(it.get("source", ""))
                rsn = str(it.get("reason", ""))
                if src == "梯度热榜" or "梯度热榜" in rsn:
                    purged += 1
                else:
                    remaining.append(it)
            self._notify_queue = remaining
            has_more = bool(self._notify_queue)
        if purged > 0:
            logger.info(f"🧹 [AlertNotifier] 已清除队列中 {purged} 条待播报的梯度热榜通知")

        cur = getattr(self, "_current_item", None)
        if cur and (cur.get("source") == "梯度热榜" or "梯度热榜" in str(cur.get("reason", ""))):
            self._active_item_token = None
            self._active_voice_token = None
            self._active_market_volume_token = None
            self._stop_active_item_speech(cur.get("code"))
            if getattr(self, "_current_toast", None) is not None:
                try:
                    self._current_toast.close()
                except Exception:
                    pass
                self._current_toast = None
            self._is_busy = False
            self._current_item = None
            if has_more:
                if HAS_PYQT and QApplication.instance():
                    QTimer.singleShot(50, self._process_queue)
                else:
                    self._process_queue()


    def _stop_voice_workers(self, deadline):
        """Background shutdown drain; never create a voice singleton to stop it."""
        join_until = min(deadline, time.monotonic() + 0.8)
        with self._voice_lock:
            workers = list(self._voice_threads)
        for worker in workers:
            try:
                worker.join(timeout=max(0.0, join_until - time.monotonic()))
            except Exception:
                pass
        with self._voice_lock:
            self._voice_threads = [worker for worker in self._voice_threads if worker.is_alive()]
        import sys
        module = sys.modules.get('alert_manager')
        manager_class = getattr(module, 'AlertManager', None)
        manager = getattr(manager_class, '_instance', None)
        if manager is not None:
            try:
                manager.stop()
                workers.extend([manager.process, getattr(manager, '_feedback_thread', None)])
            except Exception:
                pass
        lingering = [w.name for w in workers if w is not None and w.is_alive()]
        if lingering:
            logger.warning("[AlertNotifier] 退出时部分语音守护线程未在时限内退出 (将随进程退出自动释放): %s", lingering)
        return True
        
    def _init_tray(self):
        if not HAS_PYQT:
            return
        if not QApplication.instance():
            return
        try:
            try:
                from PyQt6.sip import isdeleted
                parent_obj = self if not isdeleted(self) else None
            except Exception:
                parent_obj = self

            if getattr(self, 'tray_icon', None):
                try:
                    from PyQt6.sip import isdeleted
                    if not isdeleted(self.tray_icon):
                        self._init_tray_context_menu()
                        return
                except Exception:
                    pass

            self.tray_icon = QSystemTrayIcon(parent_obj)
            try:
                from sys_utils import get_base_path, get_app_root
                icon_path = os.path.join(get_base_path(), "MonitorTK32.ico")
                if not os.path.exists(icon_path):
                    icon_path = os.path.join(get_app_root(), "MonitorTK32.ico")
            except Exception:
                icon_path = os.path.join(os.path.dirname(__file__), "..", "MonitorTK32.ico")
            if os.path.exists(icon_path):
                self.tray_icon.setIcon(QIcon(icon_path))
            else:
                try:
                    app = QApplication.instance()
                    if app and hasattr(QStyle, "StandardPixmap"):
                        self.tray_icon.setIcon(app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxInformation))
                except Exception:
                    pass

            if self.tray_icon.icon().isNull():
                try:
                    from PyQt6.QtGui import QPixmap, QPainter, QColor, QBrush
                    from PyQt6.QtCore import Qt
                    pixmap = QPixmap(32, 32)
                    pixmap.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(pixmap)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    painter.setBrush(QBrush(QColor("#00ff88")))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawEllipse(2, 2, 28, 28)
                    painter.end()
                    self.tray_icon.setIcon(QIcon(pixmap))
                except Exception:
                    pass

            # [🖥️ 任务栏右键菜单] 构建高颜值暗黑风格托盘上下文菜单
            self._init_tray_context_menu()

            # [KEY FIX] 绑定 Windows 系统托盘 Toast 点击事件
            self.tray_icon.messageClicked.connect(self._on_tray_message_clicked)
            self.tray_icon.show()
        except Exception as e:
            logger.warning(f"Failed to initialize QSystemTrayIcon: {e}")

    def get_recent_alerts(self, limit: int = 200) -> List[Dict[str, Any]]:
        """只读返回内存环形报警历史（最新在前）。"""
        lock = getattr(self, '_history_lock', None)
        if lock is not None:
            with lock:
                items = list(self._alert_history)
        else:
            items = list(getattr(self, '_alert_history', ()) or ())
        items.reverse()
        return items[:max(1, int(limit))] if limit > 0 else items

    def _record_alert_event(
        self,
        item: Dict[str, Any],
        delivery_status: str,
        *,
        voice_text: str = "",
        title: str = "",
    ) -> None:
        """零阻塞记录报警/拦截明细到内存环形历史及 UnifiedSignalLedger 报警 Spool。"""
        try:
            enqueued_ts = float(item.get('ts') or time.time())
            now_ts = time.time() if str(delivery_status or '').upper() in ('DELIVERED', 'SILENT') else enqueued_ts
            code_str = str(item.get('code') or '').strip()
            if code_str and code_str.isdigit():
                code_str = code_str.zfill(6)
            score_v = float(item.get('score') or 0.0)
            prio_rank = int(item.get('_prio_rank', AlertNotifier._compute_priority_rank(item)))
            prio_tier = "P0_PROTECT" if prio_rank <= 1 else ("P1_ACTION" if prio_rank == 2 else "P2_WATCH")
            rec = {
                "alert_id": f"al:ats:{time.strftime('%Y-%m-%d', time.localtime(now_ts))}:{code_str or 'SYS'}:{int(now_ts * 1000)}:{hash((delivery_status, str(item.get('reason') or item.get('message') or ''))) & 0xffff:04x}",
                "trade_date": time.strftime("%Y-%m-%d", time.localtime(now_ts)),
                "ts": now_ts,
                "enqueued_ts": enqueued_ts,
                "time_str": time.strftime("%H:%M:%S", time.localtime(now_ts)),
                "owner": "ats",
                "source": str(item.get('source') or item.get('type') or 'ATS'),
                "code": code_str,
                "name": str(item.get('name') or code_str),
                "priority_tier": prio_tier,
                "priority_rank": prio_rank,
                "score": score_v,
                "trigger_price": float(item.get('price') or item.get('trigger_price') or 0.0),
                "trigger_pct": float(item.get('day_pct') or item.get('trigger_pct') or 0.0),
                "buyable_status": str(item.get('buyable_status') or ''),
                "market_regime": str(item.get('market_regime') or ''),
                "delivery_status": str(delivery_status or 'DELIVERED').upper(),
                "title": str(title or item.get('title') or ''),
                "reason": str(item.get('reason') or item.get('message') or ''),
                "voice_text": str(voice_text or item.get('voice_text') or ''),
            }
            if isinstance(item.get('detail'), dict) and item['detail']:
                rec["detail"] = item['detail']
            lock = getattr(self, '_history_lock', None)
            if lock is not None:
                with lock:
                    self._alert_history.append(rec)
            else:
                if not hasattr(self, '_alert_history'):
                    import collections
                    self._alert_history = collections.deque(maxlen=300)
                self._alert_history.append(rec)

            in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
            if (not in_pytest) or getattr(self, '_force_record_spool', False):
                from ats.unified_signal_ledger import get_unified_ledger
                get_unified_ledger().append_alert_spool("ats", rec)
        except Exception as exc:
            logger.debug("[AlertNotifier] _record_alert_event skipped: %s", exc)

    def _open_command_center_from_tray(self) -> None:
        """从托盘菜单一键唤起实盘作战总台 / 报警回放。"""
        try:
            app = QApplication.instance() if HAS_PYQT else None
            if not app:
                return
            for w in app.topLevelWidgets():
                if getattr(getattr(w, "__class__", None), "__name__", "") == "ATSMainWindow":
                    fn = getattr(w, "open_command_center", None)
                    if callable(fn):
                        fn()
                        return
        except Exception as exc:
            logger.debug("[AlertNotifier] 打开作战台失败: %s", exc)

    def _init_tray_context_menu(self):
        """构建托盘图标右键菜单 (支持语音开关、弹窗开关、一键静音、多显示器切换、位置复位、测试通知等)"""
        if not HAS_PYQT or not getattr(self, 'tray_icon', None):
            return
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(self.tray_icon):
                return
        except Exception:
            pass
        
        self.tray_menu = QMenu()
        self.tray_menu.setStyleSheet("""
            QMenu {
                background-color: #13161c;
                color: #e2e8f0;
                border: 1px solid #2d3748;
                border-radius: 6px;
                padding: 5px;
                font-family: 'Microsoft YaHei', sans-serif;
                font-size: 9.5pt;
            }
            QMenu::item {
                padding: 6px 22px 6px 14px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #1e3a8a;
                color: #00ffaa;
            }
            QMenu::item:checked {
                color: #00ffaa;
                font-weight: bold;
            }
            QMenu::separator {
                height: 1px;
                background-color: #2d3748;
                margin: 4px 6px;
            }
        """)

        # 0. 一键打开实盘作战总台 / 报警回放
        act_open_cc = self.tray_menu.addAction("🎯 打开实盘作战总台 / 报警回放")
        act_open_cc.triggered.connect(self._open_command_center_from_tray)
        self.tray_menu.addSeparator()

        # 1. 语音播报总开关 (勾选状态与持久化同步)
        self.act_voice_toggle = self.tray_menu.addAction("🔊 开启语音播报")
        self.act_voice_toggle.setCheckable(True)
        self.act_voice_toggle.setChecked(self.is_voice_enabled())
        self.act_voice_toggle.triggered.connect(lambda checked: self.set_voice_enabled(checked))

        # 2. 桌面弹窗总开关 (勾选状态与持久化同步)
        self.act_toast_toggle = self.tray_menu.addAction("💬 开启桌面弹窗通知")
        self.act_toast_toggle.setCheckable(True)
        self.act_toast_toggle.setChecked(self.is_toast_enabled())
        self.act_toast_toggle.triggered.connect(lambda checked: self.set_toast_enabled(checked))

        # 2.1 子通道开关：潮汐捕手语音 & 梯度热榜通知（避免隐藏子窗静音无人察觉）
        self.act_tide_voice_toggle = self.tray_menu.addAction("🌊 开启潮汐捕手语音")
        self.act_tide_voice_toggle.setCheckable(True)
        self.act_tide_voice_toggle.setChecked(self._safe_is_tide_voice_enabled())
        self.act_tide_voice_toggle.triggered.connect(lambda checked: self._safe_set_tide_voice_enabled(checked))

        self.act_hot_pool_toggle = self.tray_menu.addAction("🔥 开启梯度热榜通知")
        self.act_hot_pool_toggle.setCheckable(True)
        self.act_hot_pool_toggle.setChecked(self._safe_is_hot_pool_enabled())
        self.act_hot_pool_toggle.triggered.connect(lambda checked: self._safe_set_hot_pool_enabled(checked))

        # 3. 立即静音并清空队列
        act_clear_queue = self.tray_menu.addAction("🛑 立即静音并清空播报队列")
        act_clear_queue.triggered.connect(self.clear_queue)

        self.tray_menu.addSeparator()

        # 4. 显示器设置子菜单
        self.menu_displays = self.tray_menu.addMenu("🖥️ 预警通知显示器设置")
        self.tray_menu.aboutToShow.connect(self._refresh_tray_menu_state)

        # 5. 重置弹窗位置
        act_reset_pos = self.tray_menu.addAction("🎯 重置通知位置 (默认右下角)")
        act_reset_pos.triggered.connect(self._reset_toast_position)

        self.tray_menu.addSeparator()

        # 6. 发送测试预警通知
        act_test_notify = self.tray_menu.addAction("📢 发送测试特异预警通知")
        act_test_notify.triggered.connect(self._send_test_notification)

        self.tray_menu.addSeparator()

        # 7. 退出程序
        act_quit = self.tray_menu.addAction("🚪 退出系统")
        act_quit.triggered.connect(self._on_tray_quit_clicked)

        self.tray_icon.setContextMenu(self.tray_menu)

    def _refresh_tray_menu_state(self):
        """托盘菜单即将弹出时，动态刷新勾选状态与显示器列表"""
        if hasattr(self, 'act_voice_toggle'):
            self.act_voice_toggle.setChecked(self.is_voice_enabled())
        if hasattr(self, 'act_toast_toggle'):
            self.act_toast_toggle.setChecked(self.is_toast_enabled())
        if hasattr(self, 'act_tide_voice_toggle'):
            self.act_tide_voice_toggle.setChecked(self._safe_is_tide_voice_enabled())
        if hasattr(self, 'act_hot_pool_toggle'):
            self.act_hot_pool_toggle.setChecked(self._safe_is_hot_pool_enabled())
        self._refresh_displays_menu()

    def _refresh_displays_menu(self):
        """动态枚举当前所有屏幕并更新勾选状态"""
        if not HAS_PYQT or not hasattr(self, 'menu_displays'):
            return
        self.menu_displays.clear()
        screens = QApplication.screens()
        target_idx = getattr(InAppToastWidget, '_target_screen_index', None)

        for idx, scr in enumerate(screens):
            geom = scr.geometry()
            is_primary = (scr == QApplication.primaryScreen())
            tag = " (主屏幕)" if is_primary else f" (副屏 {idx})"
            title = f"显示器 {idx + 1}{tag} [{geom.width()}x{geom.height()}]"
            
            act = self.menu_displays.addAction(title)
            act.setCheckable(True)
            
            is_checked = (target_idx == idx) if target_idx is not None else is_primary
            act.setChecked(is_checked)
            act.triggered.connect(lambda checked, i=idx: self._select_target_screen(i))

    def _select_target_screen(self, screen_index: int):
        """用户通过托盘右键菜单选择目标显示器"""
        screens = QApplication.screens()
        if 0 <= screen_index < len(screens):
            InAppToastWidget._target_screen_index = screen_index
            InAppToastWidget._custom_pos = None # 清除手动坐标，复位到所选屏幕默认右下角
            save_toast_screen_config(screen_index, None)
            scr = screens[screen_index]
            geom = scr.geometry()
            logger.info(f"🖥️ [TRAY_MENU] 用户已通过任务栏右键菜单切换预警通知显示器为: 显示器 {screen_index + 1} ({geom.width()}x{geom.height()}) [已持久化]")
            
            # 立即弹出一个轻量 Toast 确认切换
            try:
                InAppToastWidget(
                    "🖥️ 显示器设置已生效", 
                    f"预警通知与特异买点将固定在【显示器 {screen_index + 1}】({geom.width()}x{geom.height()}) 弹出展示",
                    code="",
                    parent=None
                )
            except Exception as e:
                logger.debug(f"Confirm toast failed: {e}")

    def _reset_toast_position(self):
        """重置弹窗坐标到当前屏幕默认右下角"""
        InAppToastWidget._custom_pos = None
        save_toast_screen_config(InAppToastWidget._target_screen_index, None)
        logger.info("🎯 [TRAY_MENU] 已重置通知弹窗位置为默认右下角 [已持久化]")
        try:
            InAppToastWidget(
                "🎯 通知位置已复位", 
                "已重置为默认右下角位置。\n(后续可随时按住鼠标左键拖拽至任意屏幕)",
                code="",
                parent=None
            )
        except Exception:
            pass

    def _send_test_notification(self):
        """发送测试特异预警通知"""
        self.notify_special_signal(
            code="688356", 
            name="键凯科技", 
            reason="【实盘演示】空间高度龙，站稳VWAP均线，买盘压强88%，黄金定龙点火", 
            score=94.0,
            is_force=True
        )

    def _on_tray_quit_clicked(self):
        """托盘菜单退出"""
        app = QApplication.instance()
        if app:
            app.quit()

    def _on_tray_message_clicked(self):
        """点击 Windows 系统托盘 Toast 消息弹窗，自动直达唤醒来源窗口并高亮联动标的"""
        if not self._last_notified_code:
            return
        code = self._last_notified_code
        logger.info(f"🎯 [TRAY_CLICK] 用户点击 Windows 托盘 Toast 弹窗，直达唤醒并定位股票: {code}")
        activate_and_locate_target_window(
            self._last_parent,
            code,
            "",
            source=getattr(self, "_last_source", ""),
        )

    def notify_market_volume(self, summary: Dict[str, Any], parent=None):
        """统一推送大盘全市成交量与较同期变化定时播报 (右下角 Toast 弹窗与语音播报)
        每 30 分钟在交易时段统一触发 (10:00, 10:30, 11:00, 11:30, 13:00, 13:30, 14:00, 14:30, 15:00)
        """
        if not summary or float(summary.get('total_amt', 0.0) or 0.0) <= 0.0:
            return

        total_amt = float(summary.get('total_amt', 0.0) or 0.0)
        diff_amt = float(summary.get('diff_amt', 0.0) or 0.0)
        diff_str = str(summary.get('diff_str', ''))
        diff_label = str(summary.get('diff_label', '较同期'))
        proj_total_str = str(summary.get('proj_total_str', ''))
        is_intraday = bool(summary.get('is_intraday', False))
        sh_vr = float(summary.get('sh_vr', 1.0) or 1.0)
        sz_vr = float(summary.get('sz_vr', 1.0) or 1.0)
        cy_vr = float(summary.get('cy_vr', 1.0) or 1.0)
        bj_vr = float(summary.get('bj_vr', 1.0) or 1.0)
        big_count = int(summary.get('big_count', 0) or 0)
        big_count_wan = float(summary.get('big_count_wan', 0.0) or 0.0)
        if big_count > 0 and big_count_wan <= 0.0:
            big_count_wan = round(big_count / 10000.0, 2)
        big_count_ratio = float(summary.get('big_count_ratio', 1.0) or 1.0)
        big_count_v_wan = float(summary.get('big_count_v_wan', 0.0) or 0.0)
        big_count_date = str(summary.get('big_count_date', '') or '')
        big_is_current_td = bool(summary.get('big_count_is_current_trade_date', True))

        # 1. 语音与展示文案格式化
        if total_amt >= 10000.0:
            amt_voice = f"{total_amt / 10000.0:.2f}万亿元"
            amt_display = f"{total_amt:.1f}亿 ({total_amt / 10000.0:.2f}万亿)"
        else:
            amt_voice = f"{total_amt:.1f}亿元"
            amt_display = f"{total_amt:.1f}亿"

        diff_action = "放量" if diff_amt >= 0 else "缩量"
        abs_diff_val = abs(diff_amt)
        abs_diff_voice = f"{abs_diff_val:.1f}亿元"

        has_big = bool(big_is_current_td and big_count > 0 and big_count_wan > 0)
        if is_intraday:
            if proj_total_str:
                base_voice = f"全市成交额{amt_voice}，{diff_label}{diff_action}{abs_diff_voice}，全天预估{proj_total_str}"
            else:
                base_voice = f"全市成交额{amt_voice}，{diff_label}{diff_action}{abs_diff_voice}"
            if has_big:
                big_proj_voice = (
                    f"，预估全天{big_count_v_wan:.1f}万"
                    if big_count_v_wan > 0
                    else ""
                )
                voice_text = f"{base_voice}，大单{big_count_wan:.1f}万，量比{big_count_ratio:.2f}倍{big_proj_voice}。"
                big_proj_msg = f" | 预估全天: {big_count_v_wan:.1f}万" if big_count_v_wan > 0 else ""
                big_line = f"\n• 大单监控: {big_count_wan:.1f}万 ({big_count_ratio:.2f}x){big_proj_msg}"
            else:
                voice_text = f"{base_voice}。"
                big_line = ""
            title = "📊 全市成交额播报 [盘中定时]"
            proj_line = f"• 全天预估: {proj_total_str}\n" if proj_total_str else ""
            message = (
                f"• 当前成交: {amt_display}\n"
                f"• {diff_label}: {diff_str} ({diff_action})\n"
                f"{proj_line}"
                f"• 指数量比: 沪{sh_vr:.2f}x | 深{sz_vr:.2f}x | 创{cy_vr:.2f}x | 北{bj_vr:.2f}x"
                f"{big_line}"
            )
        else:
            base_voice = f"全市收盘总成交额{amt_voice}，全天较昨{diff_action}{abs_diff_voice}"
            if has_big:
                voice_text = f"{base_voice}，大单{big_count_wan:.1f}万，量比{big_count_ratio:.2f}倍。"
                date_tag = f" [{big_count_date}]" if big_count_date else ""
                big_line = f"\n• 大单监控: {big_count_wan:.1f}万 ({big_count_ratio:.2f}x){date_tag}"
            else:
                voice_text = f"{base_voice}。"
                big_line = ""
            title = "📊 全市成交额播报 [收盘播报]"
            message = (
                f"• 全天收盘: {amt_display}\n"
                f"• 全天较昨: {diff_str} ({diff_action})\n"
                f"• 指数量比: 沪{sh_vr:.2f}x | 深{sz_vr:.2f}x | 创{cy_vr:.2f}x | 北{bj_vr:.2f}x"
                f"{big_line}"
            )

        item = {
            'type': 'market_volume',
            'code': 'MARKET',
            'name': '全市大盘',
            'title': title,
            'message': message,
            'voice_text': voice_text,
            'parent': parent,
            'ts': time.time()
        }

        # 跨线程安全检测：如果在 Qt 子工作线程中，安全投递至主事件循环处理
        if HAS_PYQT and QApplication.instance():
            app = QApplication.instance()
            from PyQt6.QtCore import QThread
            if QThread.currentThread() != app.thread():
                self.sig_notify_request.emit(item)
                return

        self._enqueue_notification_item(item)

    def notify(self, title, message, code="", score=90.0, level="GOLD", parent=None, source=""):
        """通用通知方法别名，无缝兼容多周期等系统调用"""
        name = str(title).strip()
        reason = str(message).strip()
        return self.notify_special_signal(code=code, name=name, reason=reason, score=score, parent=parent, source=source)

    def notify_info(self, title, message, parent=None, duration_ms=6000):
        """显示普通信息 Toast，不记为交易信号，也不触发语音或交易中心。"""
        if getattr(self, '_shutting_down', False):
            return
        try:
            duration_ms = max(1500, min(15000, int(duration_ms)))
        except (TypeError, ValueError, OverflowError):
            duration_ms = 6000
        item = {
            'type': 'info',
            'title': str(title).strip(),
            'message': str(message).strip(),
            'parent': parent,
            'duration_ms': duration_ms,
        }

        if HAS_PYQT and QApplication.instance():
            app = QApplication.instance()
            from PyQt6.QtCore import QThread
            if QThread.currentThread() != app.thread():
                self.sig_notify_request.emit(item)
                return
        self._enqueue_notification_item(item)

    def notify_trading_signal(
        self,
        code: str,
        name: str,
        signal_type: str = "",
        price: float = 0.0,
        action: str = "BUY",
        reason: str = "",
        score: float = 90.0,
        parent=None,
        target_window_title: str = "",
        is_force: bool = False,
        source: str = "",
    ):
        """
        集中交易调度室与超短检测中心专属信号播报入口
        无缝连接语音播报、Toast 桌面弹窗与点击直达唤醒定位
        """
        display_reason = reason
        if price > 0:
            display_reason = f"[{action} ¥{price:.2f}] {reason}"
        resolved_source = str(source or "").strip() or (
            "集中交易指挥室" if "集中" in target_window_title else "新股次新超短检测"
        )
        return self.notify_special_signal(
            code=code,
            name=name,
            reason=display_reason,
            score=score,
            parent=parent,
            is_force=is_force,
            source=resolved_source,
        )

    @staticmethod
    def _build_compact_alert_detail(telemetry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """构建紧凑量价短键字典（仅保留非零/有效值，供 spool 极限压缩回放）。"""
        if not isinstance(telemetry, dict) or not telemetry:
            return {}
        out: Dict[str, Any] = {}
        for sk, src_keys, ndigits in (
            ("vb", ("vb", "vwap_bias_pct", "vwap_bias"), 2),
            ("vr", ("vr", "vol_ratio"), 2),
            ("a", ("a", "amount_yi"), 2),
        ):
            for k in src_keys:
                if k in telemetry and telemetry[k] is not None:
                    try:
                        fv = round(float(telemetry[k]), ndigits)
                        if fv != 0.0:
                            out[sk] = fv
                    except (TypeError, ValueError):
                        pass
                    break
        g_raw = telemetry.get("g", telemetry.get("gradient"))
        if g_raw:
            try:
                gv = int(g_raw)
                if gv > 0:
                    out["g"] = gv
            except (TypeError, ValueError):
                pass
        if telemetry.get("ol") or telemetry.get("is_open_low"):
            out["ol"] = 1
        sec = str(telemetry.get("sec") or telemetry.get("sector") or "").strip()
        if sec:
            out["sec"] = sec[:18]
        return out

    @staticmethod
    def _claim_cross_process_voice_dir(code_str: str, source: str, reason_str: str, silent: bool, is_force: bool) -> None:
        """在 UnifiedSignalLedger 中原子登记跨进程同股同方向 dir:BUY/RISK 语音占坑。"""
        if silent or is_force or not code_str or not code_str.isdigit():
            return
        if any(kw in reason_str for kw in ("主线退潮", "主线批量退潮", "群体退潮", "板块轮转", "新主线起势")):
            return
        try:
            is_risk_dir = source in ("潮汐退潮预警", "跟单清仓预警") or any(
                kw in reason_str for kw in ("止损", "破位", "退潮", "高潮平仓", "出局", "顶部风险", "尾仓必清")
            )
            claim_dir = "RISK" if is_risk_dir else "BUY"
            from ats.unified_signal_ledger import get_unified_ledger
            get_unified_ledger().claim_alert(
                code_str,
                f"dir:{claim_dir}",
                channel="voice",
                owner="ATS",
                priority_tier="P0_PROTECT" if is_risk_dir else "P1_ACTION",
                ttl_sec=180.0 if is_risk_dir else 600.0,
            )
        except Exception:
            pass

    def notify_special_signal(self, code, name, reason, score=90.0, win_rate="85.0%", parent=None, is_force=False, source: str = "", alert_only: bool = False, silent: bool = False, telemetry: Optional[Dict[str, Any]] = None, pre_converged: bool = False):
        """推送信信号弹窗与语音 (具备跨线程投递、全自动限频与去重保护、单股冷却与异动突变即时放行)
        
        
        Args:
            code: 股票代码
            name: 股票名称
            reason: 买卖逻辑理由 (如: 自动通道Fib50企稳|2D/3D阶梯抬升|板块大哥带队)
            score: 特异打分
            win_rate: 历史有效胜率
            parent: 主界面句柄 (传入后开启应用内高亮 Toast 提示并支持点击直达唤醒)
            is_force: 是否强制弹窗/测试 (跳过限频和去重)
            source: 报警来源模块标记 (如: "龙头突击", "每日天梯", "赛道热榜", "通达信实盘" 等)
        """
        if getattr(self, '_is_shutdown', False):
            return False

        code_str = str(code).strip().zfill(6)
        reason_str = str(reason).strip()

        # 🔔 梯度热榜通知开关门禁：若用户在梯度热榜关闭了信号通知，直接静音不弹窗
        if source == "梯度热榜" or "梯度热榜" in reason_str:
            try:
                from ats.ui.fusion_ladder_dialog import is_hot_pool_notification_enabled
                if not is_hot_pool_notification_enabled():
                    self._bump_reject_telemetry("disabled")
                    self._record_alert_event({'code': code_str, 'name': name, 'reason': reason_str, 'score': score, 'source': source, 'ts': time.time()}, "DISABLED")
                    return False
            except Exception:
                pass

        if bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules) and not is_force and not getattr(self, "_enable_convergence_gate_in_test", False):
            self._bump_reject_telemetry("pytest")
            return False
        now = time.time()
        self._last_reject_reason = None
        if hasattr(self, '_reset_daily_state_if_needed'):
            self._reset_daily_state_if_needed(now)

        compact_detail = self._build_compact_alert_detail(telemetry)
        tel_price = float((telemetry or {}).get("price") or 0.0) if isinstance(telemetry, dict) else 0.0
        tel_pct = float((telemetry or {}).get("day_pct") or 0.0) if isinstance(telemetry, dict) else 0.0
        tel_kind = str((telemetry or {}).get("alert_kind") or (telemetry or {}).get("kind") or "").strip()
        tel_observe = str((telemetry or {}).get("observe_followup") or "").strip()

        # 人工确认门禁：「✓ 知晓·今日不报」 / 「👀 继续观察」（群体/板块大类与强制测试不拦截）
        is_group_msg = any(kw in reason_str for kw in ("主线退潮", "主线批量退潮", "群体退潮", "板块轮转", "新主线起势"))
        is_risk_hint = source in ("潮汐退潮预警", "跟单清仓预警") or any(
            kw in reason_str for kw in ("退潮破位", "高位退潮", "破位止损", "买错立斩", "高潮平仓", "顶部风险", "尾仓必清", "次日不及预期", "遇阻警示", "反抽减仓")
        )
        if not is_force and not is_group_msg and len(code_str) == 6 and code_str.isdigit():
            ack_sup, ack_code, ack_prefix = AlertAckManager.get_instance().should_suppress(
                code_str,
                kind=tel_kind or source,
                price=tel_price,
                day_pct=tel_pct,
                is_risk=is_risk_hint,
                now_ts=now,
            )
            if ack_sup:
                self._bump_reject_telemetry(ack_code.lower())
                self._record_alert_event(
                    {
                        'code': code_str, 'name': name, 'reason': reason_str,
                        'score': score, 'source': source, 'ts': now,
                        'price': tel_price, 'day_pct': tel_pct,
                    },
                    ack_code,
                )
                return False
            if ack_prefix and ack_prefix not in reason_str:
                reason_str = f"{ack_prefix}{reason_str}"

        # 兜底总闸口：所有未经上游 SignalConvergenceHub 评估的直连个股信号统一经中枢收敛（pre_converged=True 防双重扣减）
        in_pytest_flag = bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
        run_fallback_hub = (
            not is_force
            and not pre_converged
            and (not in_pytest_flag or bool(getattr(self, "_enable_convergence_gate_in_test", False)))
            and not is_group_msg
        )
        if run_fallback_hub:
            try:
                from ats.signal_convergence_hub import (
                    SignalConvergenceHub,
                    extract_metrics_from_text,
                    SignalCandidate,
                )
                fb_m = extract_metrics_from_text(reason_str)
                is_risk_sig = source in ("潮汐退潮预警", "跟单清仓预警") or any(
                    kw in reason_str for kw in ("退潮破位", "高位退潮", "破位止损", "买错立斩", "高潮平仓", "顶部风险", "尾仓必清")
                )
                dp_v = tel_pct if tel_pct != 0.0 else float(fb_m.get("day_pct") or 0.0)
                vb_v = float(compact_detail.get("vb") if "vb" in compact_detail else (fb_m.get("vwap_bias_pct") or 0.0))
                vr_v = float(compact_detail.get("vr") if "vr" in compact_detail else (fb_m.get("vol_ratio") or 0.0))
                g_v = int(compact_detail.get("g") if "g" in compact_detail else (fb_m.get("gradient") or 0))
                ol_v = bool(compact_detail.get("ol") or fb_m.get("is_open_low", False))
                amt_v = float(compact_detail.get("a") or 0.0) * 1e8
                res_srcs = tuple(fb_m.get("resonance_sources") or ())
                fb_is_holding = source in ("跟单策略执行", "跟单清仓预警")
                fb_signal_kind = str(source or "ATS")
                fb_route_id = ""
                if source == "梯度热榜":
                    if "光脚均线主升确认" in reason_str or "开盘即最低" in reason_str or "open low" in reason_str.lower():
                        fb_signal_kind = "OPEN_LOW_VWAP_CONFIRMED"
                        fb_route_id = "hot_pool:OPEN_LOW_VWAP_CONFIRMED"
                    elif "晋级核心领涨" in reason_str:
                        fb_signal_kind = "PROMOTED_TO_CORE_LEADER"
                        fb_route_id = "hot_pool:PROMOTED_TO_CORE_LEADER"
                    elif "低位首发" in reason_str or "底部观察" in reason_str or "底部潜伏" in reason_str or "筑底基座" in reason_str:
                        fb_signal_kind = "FIRST_OBSERVED_BOTTOM"
                        fb_route_id = "hot_pool:FIRST_OBSERVED_BOTTOM"
                    elif "站上趋势" in reason_str:
                        fb_signal_kind = "FIRST_OBSERVED_TREND"
                        fb_route_id = "hot_pool:FIRST_OBSERVED_TREND"
                elif "潮汐影子确认" in reason_str:
                    fb_signal_kind = "V3_SHADOW_SHADOW_ENTRY"
                    fb_route_id = "V3_SHADOW_SHADOW_ENTRY"
                dec = SignalConvergenceHub.get_instance().evaluate_and_admit(
                    SignalCandidate(
                        code=code_str,
                        name=str(name or code_str),
                        source=str(source or "ATS"),
                        direction="RISK" if is_risk_sig else "BUY",
                        signal_kind=fb_signal_kind,
                        reason=reason_str,
                        raw_score=float(score or 0.0),
                        price=tel_price,
                        day_pct=dp_v,
                        vwap_bias_pct=vb_v,
                        vol_ratio=vr_v,
                        amount_yuan=amt_v,
                        is_open_low=ol_v,
                        gradient=g_v,
                        resonance_sources=res_srcs,
                        sector=str(compact_detail.get("sec") or ""),
                        is_holding=fb_is_holding,
                        route_id=fb_route_id,
                        ts=now,
                        owner="ats",
                        risk_level=2 if is_risk_sig else 0,
                    )
                )
                if not dec.admit:
                    self._bump_reject_telemetry(dec.decision_code.lower())
                    self._record_alert_event(
                        {
                            'code': code_str, 'name': name, 'reason': reason_str,
                            'score': score, 'source': source, 'ts': now,
                            'price': tel_price, 'day_pct': dp_v,
                            **({'detail': compact_detail} if compact_detail else {}),
                        },
                        dec.decision_code,
                    )
                    return False
                if dec.merged_reason:
                    reason_str = dec.merged_reason
            except Exception as _ex_hub:
                logger.debug("[AlertNotifier] fallback convergence gate skipped: %s", _ex_hub)

        # 可观测性警告：全局语音开启但潮汐子开关关闭导致静默播报时，每 600s 记一条 WARNING
        if silent and self.is_voice_enabled() and source in ("潮汐捕手", "潮汐板块轮转", "多日捕手", "潮汐退潮预警", "潮汐生态接替", "潮汐钟摆V3", "潮汐超跌反攻"):
            if not self._safe_is_tide_voice_enabled():
                now_mono = time.monotonic()
                if (now_mono - getattr(self, '_silent_subchannel_warned_mono', 0.0)) >= 600.0:
                    self._silent_subchannel_warned_mono = now_mono
                    logger.warning(
                        "⚠️ [ALERT_NOTIFY] 全局语音已开启，但潮汐 3D 子开关 voice_alert_enabled=False，"
                        "当前 [%s] 信号仅静默弹窗不发声（可在托盘菜单勾选「🌊 开启潮汐捕手语音」恢复）。",
                        source,
                    )

        # 观察层通知不得触碰业务信号的冷却、账本或交易入口。
        if alert_only:
            item = dict(code=code_str, name=name, reason=reason_str, score=score,
                        win_rate=win_rate, parent=parent, source=source, ts=now,
                        alert_only=True, silent=bool(silent), is_force=bool(is_force))
            if tel_price > 0.0:
                item['price'] = tel_price
            if tel_pct != 0.0:
                item['day_pct'] = tel_pct
            if compact_detail:
                item['detail'] = compact_detail
            if tel_kind:
                item['alert_kind'] = tel_kind
            prio_rank = AlertNotifier._compute_priority_rank(item)
            item['_prio_rank'] = prio_rank
            obs_key = AlertNotifier._dedup_key_for_item(item)
            obs_group = AlertNotifier._observer_channel_group(item)
            obs_state_key = f"{obs_key}|{obs_group}"
            item['_dedup_key'] = obs_key
            q_lock = getattr(self, '_queue_lock', None)
            obs_state = getattr(self, '_observer_alert_state', None)
            if obs_state is None:
                obs_state = {}
                self._observer_alert_state = obs_state
            if not is_force:
                if q_lock is not None:
                    with q_lock:
                        q_len = len(self._notify_queue)
                        obs_st = obs_state.get(obs_state_key)
                else:
                    q_len = len(self._notify_queue)
                    obs_st = obs_state.get(obs_state_key)
                if q_len >= 4 and prio_rank >= 4:
                    self._bump_reject_telemetry("throttled")
                    self._record_alert_event(item, "THROTTLED")
                    logger.debug(f"🔇 [ALERT_NOTIFY] 队列已积压且为低优观察信号，静默跳过: [{code_str} | {name}]")
                    return False
                if obs_st is not None and tel_observe not in ("OBSERVE_ESCALATED", "OBSERVE_EXPIRED"):
                    obs_cd = 180.0 if prio_rank <= 2 else 300.0
                    last_obs_ts = float(obs_st.get('ts', 0.0))
                    last_obs_rank = int(obs_st.get('prio_rank', 4))
                    last_obs_score = float(obs_st.get('score', 0.0))
                    if (now - last_obs_ts) < obs_cd and prio_rank >= last_obs_rank and (float(score) - last_obs_score) < 5.0:
                        self._bump_reject_telemetry("cooldown")
                        self._record_alert_event(item, "COOLDOWN")
                        logger.debug(f"🔇 [ALERT_NOTIFY] 观察层冷却拦截: [{obs_state_key} | {name}]")
                        return False
            if HAS_PYQT and QApplication.instance():
                from PyQt6.QtCore import QThread
                if QThread.currentThread() != QApplication.instance().thread():
                    if not is_force:
                        if q_lock is not None:
                            with q_lock:
                                obs_state[obs_state_key] = {
                                    'ts': now, 'score': float(score), 'prio_rank': prio_rank, 'source': source,
                                }
                        else:
                            obs_state[obs_state_key] = {
                                'ts': now, 'score': float(score), 'prio_rank': prio_rank, 'source': source,
                            }
                    self._bump_accept_telemetry(source)
                    self._claim_cross_process_voice_dir(code_str, source, reason_str, bool(silent), bool(is_force))
                    self.sig_notify_request.emit(item)
                    return True
            enqueued = self._enqueue_notification_item(item)
            if enqueued:
                self._bump_accept_telemetry(source)
                self._claim_cross_process_voice_dir(code_str, source, reason_str, bool(silent), bool(is_force))
                if not is_force:
                    if q_lock is not None:
                        with q_lock:
                            obs_state[obs_state_key] = {
                                'ts': now, 'score': float(score), 'prio_rank': prio_rank, 'source': source,
                            }
                    else:
                        obs_state[obs_state_key] = {
                            'ts': now, 'score': float(score), 'prio_rank': prio_rank, 'source': source,
                        }
            elif self._last_reject_reason:
                self._bump_reject_telemetry(self._last_reject_reason)
            return bool(enqueued)
        # 真正的高优先级信号豁免 (👑双加速顶级信号/🔥主动扫买先手信号/通达信实盘信号/实盘演示/强制测试/评分>=95.0)
        # 修补漏洞：09:16 竞价观望或 score < 72 的非风控信号严禁凭“双加速”字样免检低分门禁！
        is_risk_urgent = any(kw in reason_str for kw in ("破位止损", "买错立斩", "高潮平仓", "集中平仓", "集中买入"))
        is_low_auction_watch = ("竞价观望" in reason_str) or (score < 72.0 and not is_force and not is_risk_urgent)
        is_priority_signal = is_force or (
            not is_low_auction_watch
            and (
                ("双加速" in reason_str)
                or ("主动扫买" in reason_str)
                or ("通达信" in reason_str)
                or ("实盘演示" in reason_str)
                or (score >= 95.0)
            )
        )

        # 0. 特异打分门槛过滤：小于 78.0 分且非强制/优先级信号的微弱异动静默过滤
        if score < 78.0 and not is_priority_signal:
            self._bump_reject_telemetry("low_score")
            self._record_alert_event({'code': code_str, 'name': name, 'reason': reason_str, 'score': score, 'source': source, 'ts': now}, "LOW_SCORE")
            return False

        # 提取用于去重和异动识别的核心形态特征 (剥离高频波动的秒级分时压强/均线偏离/涨幅微小变动)
        norm_reason = re.sub(r'\(买盘压强\s*\d+%\)', '', reason_str)
        norm_reason = re.sub(r'站稳均线\([^)]+\)', '', norm_reason)
        norm_reason = re.sub(r'均线护城河\([^)]+\)', '', norm_reason)
        norm_reason = re.sub(r'拉离成本\([^)]+\)', '', norm_reason)
        norm_reason = re.sub(r'攻角\s*\d+°', '', norm_reason)
        norm_reason = re.sub(r'量比\s*[\d.]+', '', norm_reason)
        norm_reason = re.sub(r'现幅[:：]?[+-]?[\d.]+%', '', norm_reason)
        norm_reason = re.sub(r'超额[:：]?[+-]?[\d.]+%', '', norm_reason)
        norm_reason = re.sub(r'涨幅[+-]?\d+\.?\d*%', '', norm_reason)
        norm_reason = re.sub(r'\|\s*多维:.*$', '', norm_reason)
        norm_reason = re.sub(r'\|\s*警示:.*$', '', norm_reason)
        norm_reason = re.sub(r'\s+', ' ', norm_reason).strip()

        # 0.1 单股冷却与新异动突变放行校验 (强制模式 is_force 跳过)
        has_new_mutation = False
        score_boost = False
        q_lock = getattr(self, '_queue_lock', None)
        if not is_force:
            if q_lock is not None:
                with q_lock:
                    last_state = self._stock_alert_state.get(code_str)
                    q_snapshot = list(self._notify_queue)
            else:
                last_state = self._stock_alert_state.get(code_str)
                q_snapshot = list(self._notify_queue)
            if last_state:
                last_ts = float(last_state.get('ts', 0.0))
                last_score = float(last_state.get('score', 0.0))
                last_reason = str(last_state.get('reason', ''))

                # 冷却时长：高优先级信号 (双加速/极高分) 180秒(3分钟)，普通信号 600秒(10分钟)
                stock_cooldown = 180.0 if is_priority_signal else 600.0

                if (now - last_ts) < stock_cooldown:
                    # 冷却期内检查是否满足放行豁免：
                    # 条件 1: 打分显著提升 (>= 5.0 分)
                    score_boost = (score - last_score) >= 5.0

                    # 条件 2: 出现新形态异动突变 (如炸板回封、阳包阴、双加速、反转突破等)
                    MUTATION_KEYWORDS = ["炸板回封", "阳包阴", "双加速", "反转突破", "地天板", "首板突破", "光脚加速", "缺口加速", "主动扫买"]
                    has_new_mutation = any(kw in reason_str and kw not in last_reason for kw in MUTATION_KEYWORDS)

                    if not score_boost and not has_new_mutation:
                        # 在单股冷却期内且无重大突变，静默拦截，杜绝同一只股票疯狂刷屏
                        self._bump_reject_telemetry("cooldown")
                        self._record_alert_event({'code': code_str, 'name': name, 'reason': reason_str, 'score': score, 'source': source, 'ts': now}, "COOLDOWN")
                        logger.debug(f"🔇 [ALERT_NOTIFY] 单股冷却拦截: [{code_str} | {name}] 在冷却期内 ({now - last_ts:.1f}s < {stock_cooldown}s) 且无新异动")
                        return False

            # 1. 队列积压保护：如果当前串行轮播队列已积压超过 6 条，低优先级普通信号静默跳过，避免堆积
            if sum(not q.get('alert_only', False) for q in q_snapshot) >= 6 and not is_priority_signal and not has_new_mutation and not score_boost:
                self._bump_reject_telemetry("throttled")
                self._record_alert_event({'code': code_str, 'name': name, 'reason': reason_str, 'score': score, 'source': source, 'ts': now}, "THROTTLED")
                logger.debug(f"🔇 [ALERT_NOTIFY] 通知队列已积压 ({len(q_snapshot)} 条)，低优先级信号跳过排队")
                return False

            # 2. 通过共享 SignalLedger 校验是否今天已提示过相同的核心信号 (防止 ATS 与多周期重复播报)
            try:
                from ats.signal_ledger import get_signal_ledger
                ledger = get_signal_ledger()
                # 若跨越早盘与午后(相隔超过45分钟)或有新突变/提分，允许作为新阶段信号提示
                if q_lock is not None:
                    with q_lock:
                        last_st = self._stock_alert_state.get(code_str)
                else:
                    last_st = self._stock_alert_state.get(code_str)
                time_span_ok = bool(last_st and (now - float(last_st.get('ts', 0.0))) >= 2700.0)
                if not has_new_mutation and not score_boost and not time_span_ok and ledger.is_notified_today(code_str, norm_reason):
                    self._bump_reject_telemetry("duplicate")
                    self._record_alert_event({'code': code_str, 'name': name, 'reason': reason_str, 'score': score, 'source': source, 'ts': now}, "DUPLICATE")
                    logger.info(f"🔇 [ALERT_NOTIFY] 该核心信号 [{code_str} | {norm_reason}] 今日已播报提醒，自动去重跳过重复提示")
                    return False
            except Exception as e_check:
                logger.warning(f"[AlertNotifier] Deduplication check failed: {e_check}")

        def _commit_accepted() -> None:
            # 记录单股与全局通知状态
            if q_lock is not None:
                with q_lock:
                    self._stock_alert_state[code_str] = {
                        'ts': now,
                        'score': score,
                        'reason': reason_str,
                        'norm_reason': norm_reason,
                        'source': source
                    }
                    self._last_alert_ts[code_str] = now
                    self._last_global_ts = now
            else:
                self._stock_alert_state[code_str] = {
                    'ts': now,
                    'score': score,
                    'reason': reason_str,
                    'norm_reason': norm_reason,
                    'source': source
                }
                self._last_alert_ts[code_str] = now
                self._last_global_ts = now

            # 标记为今日已播报提醒 (去重写入 SignalLedger) + 跨进程同股同方向 dir:BUY/RISK 占坑
            try:
                from ats.signal_ledger import get_signal_ledger
                get_signal_ledger().mark_notified_today(code_str, norm_reason or reason_str)
            except Exception:
                pass
            self._claim_cross_process_voice_dir(code_str, source, reason_str, bool(silent), bool(is_force))

            # 🔗 集中交易调度中枢即时感知与质量策略评估 (天梯/龙头突击等全信号统一理解价值 & 优质标的自动入池)
            try:
                from ats.strategy.ipo_trading_center import IPOTradingCenter
                trading_center = IPOTradingCenter.get_instance()
                if trading_center:
                    trading_center.ingest_external_alarm_signal(
                        source=source or "ATS特异信号",
                        code=code_str,
                        name=name,
                        reason=reason_str,
                        score=score,
                        extra={
                            'win_rate': win_rate,
                            'norm_reason': norm_reason,
                            'source': source,
                            'ts': now
                        }
                    )
            except Exception as ex_tc:
                logger.debug(f"向集中交易指挥室推送外部警报信号异常: {ex_tc}")
            self._bump_accept_telemetry(source)

        item = {
            'code': code_str,
            'name': name,
            'reason': reason_str,
            'score': score,
            'win_rate': win_rate,
            'parent': parent,
            'source': source,
            'ts': now,
            'silent': bool(silent),
        }
        if tel_price > 0.0:
            item['price'] = tel_price
        if tel_pct != 0.0:
            item['day_pct'] = tel_pct
        if compact_detail:
            item['detail'] = compact_detail

        # 跨线程安全检测：如果在 Qt 子工作线程中，安全投递至主事件循环处理
        if HAS_PYQT and QApplication.instance():
            app = QApplication.instance()
            from PyQt6.QtCore import QThread
            if QThread.currentThread() != app.thread():
                _commit_accepted()
                self.sig_notify_request.emit(item)
                return True

        enqueued = self._enqueue_notification_item(item)
        if enqueued:
            _commit_accepted()
        elif self._last_reject_reason:
            self._bump_reject_telemetry(self._last_reject_reason)
        return bool(enqueued)

    def _schedule_queue_processing(self, delay_ms=0):
        """退出当前输入回调后再处理队列，合并重复调度。"""
        if not (HAS_PYQT and QApplication.instance()):
            self._process_queue()
            return
        if getattr(self, '_queue_callback_scheduled', False):
            return
        self._queue_callback_scheduled = True

        def resume():
            self._queue_callback_scheduled = False
            if not getattr(self, '_shutting_down', False):
                self._process_queue()

        QTimer.singleShot(delay_ms, resume)

    @staticmethod
    def _compute_priority_rank(item: dict) -> int:
        """计算统一通知优先级（数值越小越优先：0=大盘整点, 1=紧急风控/交易/主线, 2=高梯度强信号, 3=普通信号, 4=低优观察/轮播）。"""
        itype = item.get('type')
        if itype == 'market_volume':
            return 0
        if itype == 'info':
            return 3
        reason_str = str(item.get('reason') or '')
        source_str = str(item.get('source') or '')
        score = float(item.get('score') or 0.0)
        alert_only = bool(item.get('alert_only', False))

        # 1. 最高紧急度：交易风控/止损/集中交易指令/主线群体退潮/破位/双加速/主动扫买
        # 禁止低分竞价观望凭“双加速”误升格为 rank=1
        is_low_watch = ("竞价观望" in reason_str) or (
            score < 72.0
            and not bool(item.get('is_force', False))
            and not any(kw in reason_str for kw in ('破位止损', '买错立斩', '高潮平仓', '集中平仓', '集中买入'))
        )
        if any(kw in reason_str for kw in (
            '破位止损', '买错立斩', '高潮平仓', '过热未加速',
            '集中买入指令', '集中平仓警报', '集中调仓',
            '主线退潮', '主线批量退潮', '群体退潮', '退潮破位', '全仓轮动', '领头羊', '换马',
        )):
            return 1
        if not is_low_watch and any(kw in reason_str for kw in ('双加速', '主动扫买', '通达信')):
            return 1
        if source_str == '潮汐退潮预警' and score >= 93.0:
            return 1

        # 2. 低优观察/背景轮播/轻量预警先于 G4/高分规则判定，避免 G4 热榜轮播或去弱淘汰错升为 P2
        if alert_only and any(kw in reason_str for kw in (
            '强度热榜持续播报', '每日强度跟踪', '高位退潮预警', '去弱淘汰预警',
        )):
            return 4

        # 3. 高梯度 / 高分强信号（板块轮转、G3/G4、>=90分）
        if source_str == '潮汐板块轮转' or any(kw in reason_str for kw in ('板块轮转', '新主线起势', 'G4 主升', 'G4')):
            return 2
        if score >= 90.0 or (source_str in ('每日天梯', '龙头突击', '潮汐捕手', '多日捕手') and score >= 85.0):
            return 2

        # 4. 其余低优观察
        if alert_only and (
            score < 85.0
            or 'G2 ' in reason_str
            or 'G1 ' in reason_str
        ):
            return 4
        return 3

    @staticmethod
    def _channel_bucket_for_item(item: dict) -> str:
        """划分 8 槽队列隔离桶：板块退潮 <= 2 槽，个股退潮 <= 2 槽，其余硬性留给个股买点 (>= 4 槽)。"""
        source_str = str(item.get('source') or '').strip()
        reason_str = str(item.get('reason') or '')
        name_str = str(item.get('name') or '')
        if any(kw in reason_str or kw in name_str for kw in ('主线批量退潮', '主线退潮', '群体退潮')):
            return 'MACRO_EBB'
        if source_str in ('潮汐退潮预警', 'TDX自选监控') or any(kw in reason_str for kw in ('退潮破位', '高位退潮', '破位止损', '买错立斩', '高潮平仓', '遇阻警示', '严禁追高', '止盈防守', '次日不及预期', '反抽减仓', '坚决止损')):
            if source_str == 'TDX自选监控' and not any(kw in reason_str for kw in ('破位', '止损', '出局', '不及预期', '遇阻', '严禁追高', '反抽减仓')):
                return 'STOCK_BUY'
            return 'STOCK_RISK'
        return 'STOCK_BUY'

    _CHANNEL_MAX_SLOTS: Dict[str, int] = {
        'MACRO_EBB': 2,
        'STOCK_RISK': 2,
    }

    @staticmethod
    def _speech_priority_for_rank(prio_rank: int) -> int:
        """映射内部优先级至 AlertManager 语音队列优先级（0=最高，3=低优观察），控制语音队列 TTL 与满队淘汰顺序。"""
        if prio_rank <= 0:
            return 0
        if prio_rank == 1:
            return 1
        if prio_rank == 2:
            return 2
        return 3

    def _next_voice_token(self) -> int:
        self._voice_seq_token = getattr(self, '_voice_seq_token', 0) + 1
        return self._voice_seq_token

    def _enqueue_notification_item(self, item: dict):
        """线程安全压入通知队列并启动串行轮播处理 (按优先级排序 + 容量淘汰 + 区分单股/群体与观察/业务去重)"""
        if getattr(self, '_shutting_down', False):
            self._last_reject_reason = "shutting_down"
            return False
        prio_rank = int(item.get('_prio_rank', AlertNotifier._compute_priority_rank(item)))
        item['_prio_rank'] = prio_rank

        q_lock = getattr(self, '_queue_lock', None)
        if q_lock is None:
            q_lock = threading.RLock()
            try:
                self._queue_lock = q_lock
            except Exception:
                pass

        with q_lock:
            if item.get('type') == 'market_volume':
                # 大盘整点播报最高优先级：置顶排在其他普通信号之前，确保准点优先完整播报
                self._notify_queue.appendleft(item)
                AlertNotifier._schedule_queue_processing(self)
                return True
            if item.get('type') == 'info':
                max_info = int(getattr(self, '_MAX_INFO_QUEUE_SIZE', 4))
                info_count = sum(1 for q in self._notify_queue if q.get('type') == 'info')
                if info_count >= max_info:
                    self._last_reject_reason = "overflow"
                    return False
                self._notify_queue.append(item)
                AlertNotifier._schedule_queue_processing(self)
                return True

            code_to_add = str(item.get('code', '')).zfill(6)
            dedup_key = item.get('_dedup_key') or AlertNotifier._dedup_key_for_item(item)
            item['_dedup_key'] = dedup_key
            new_score = float(item.get('score') or 0.0)
            new_alert_only = bool(item.get('alert_only', False))
            new_reason = str(item.get('reason') or '')
            new_prefix = re.split(r'[，,:：]', new_reason, maxsplit=1)[0].strip()

            # 队列去重：业务信号与观察层互不误杀；观察层保留不同阶段事件，同股同通道/同前缀重复则按优先级升级或跳过
            q_list = list(self._notify_queue)
            for idx, q in enumerate(q_list):
                if q.get('type') in ('market_volume', 'info'):
                    continue
                if bool(q.get('alert_only', False)) != new_alert_only:
                    continue
                q_key = q.get('_dedup_key') or AlertNotifier._dedup_key_for_item(q)
                if q_key != dedup_key:
                    continue
                if new_alert_only:
                    q_reason = str(q.get('reason') or '')
                    q_prefix = re.split(r'[，,:：]', q_reason, maxsplit=1)[0].strip()
                    same_event = (
                        q_reason == new_reason
                        or (bool(item.get('source')) and q.get('source') == item.get('source') and q_prefix == new_prefix)
                    )
                    if not same_event:
                        continue
                old_rank = int(q.get('_prio_rank', AlertNotifier._compute_priority_rank(q)))
                old_score = float(q.get('score') or 0.0)
                if prio_rank < old_rank or (prio_rank == old_rank and new_score > old_score + 3.0):
                    q_list[idx] = item
                    q_list.sort(key=lambda x: (
                        int(x.get('_prio_rank', AlertNotifier._compute_priority_rank(x))),
                        -float(x.get('score') or 0.0),
                        float(x.get('ts') or 0.0),
                    ))
                    self._notify_queue.clear()
                    self._notify_queue.extend(q_list)
                    AlertNotifier._schedule_queue_processing(self)
                    return True
                self._last_reject_reason = "duplicate"
                logger.debug(f"🔇 [ALERT_QUEUE] 标的/群体 [{dedup_key}] 已在通知队列中等待，跳过重复排队")
                return False

            # 通道槽位配额隔离：板块/群体退潮最多占 2 槽，个股风控最多占 2 槽，绝不驱逐个股买点槽位
            new_bucket = AlertNotifier._channel_bucket_for_item(item)
            bucket_cap = AlertNotifier._CHANNEL_MAX_SLOTS.get(new_bucket)
            if bucket_cap is not None:
                bucket_indices = [
                    i for i, q in enumerate(q_list)
                    if q.get('type') not in ('market_volume', 'info')
                    and AlertNotifier._channel_bucket_for_item(q) == new_bucket
                ]
                if len(bucket_indices) >= bucket_cap:
                    worst_bi = max(
                        bucket_indices,
                        key=lambda i: (
                            int(q_list[i].get('_prio_rank', AlertNotifier._compute_priority_rank(q_list[i]))),
                            -float(q_list[i].get('score') or 0.0),
                            -float(q_list[i].get('ts') or 0.0),
                        ),
                    )
                    wb = q_list[worst_bi]
                    wb_rank = int(wb.get('_prio_rank', AlertNotifier._compute_priority_rank(wb)))
                    wb_score = float(wb.get('score') or 0.0)
                    if (prio_rank, -new_score) < (wb_rank, -wb_score):
                        q_list.pop(worst_bi)
                        self._dropped_overflow_count = getattr(self, '_dropped_overflow_count', 0) + 1
                    else:
                        self._dropped_overflow_count = getattr(self, '_dropped_overflow_count', 0) + 1
                        self._last_reject_reason = "overflow"
                        self._record_alert_event(item, "OVERFLOW")
                        logger.debug(f"🔇 [ALERT_QUEUE] 通道桶[{new_bucket}]已满({bucket_cap})，跳过: {code_to_add}")
                        return False

            # 队列容量上限保护：仅统计信号条目（不让 info 挤占信号名额），满时优先淘汰超配额桶或最低优先级项
            max_q = int(getattr(self, '_MAX_NOTIFY_QUEUE_SIZE', 8))
            sig_indices = [i for i, q in enumerate(q_list) if q.get('type') not in ('market_volume', 'info')]
            if len(sig_indices) >= max_q:
                # 保护个股买点槽位：若新来的是个股买点，优先在退潮桶中寻找最差项腾槽
                evict_pool = sig_indices
                if new_bucket == 'STOCK_BUY':
                    non_buy_indices = [i for i in sig_indices if AlertNotifier._channel_bucket_for_item(q_list[i]) != 'STOCK_BUY']
                    if non_buy_indices:
                        evict_pool = non_buy_indices
                worst_idx = max(
                    evict_pool,
                    key=lambda i: (
                        int(q_list[i].get('_prio_rank', AlertNotifier._compute_priority_rank(q_list[i]))),
                        -float(q_list[i].get('score') or 0.0),
                        -float(q_list[i].get('ts') or 0.0),
                    ),
                )
                worst = q_list[worst_idx]
                worst_rank = int(worst.get('_prio_rank', AlertNotifier._compute_priority_rank(worst)))
                worst_score = float(worst.get('score') or 0.0)
                can_evict_for_buy = (
                    new_bucket == 'STOCK_BUY'
                    and AlertNotifier._channel_bucket_for_item(worst) != 'STOCK_BUY'
                    and sum(1 for i in sig_indices if AlertNotifier._channel_bucket_for_item(q_list[i]) == 'STOCK_BUY') < 4
                )
                if can_evict_for_buy or (prio_rank, -new_score) < (worst_rank, -worst_score):
                    q_list.pop(worst_idx)
                    self._dropped_overflow_count = getattr(self, '_dropped_overflow_count', 0) + 1
                else:
                    self._dropped_overflow_count = getattr(self, '_dropped_overflow_count', 0) + 1
                    self._last_reject_reason = "overflow"
                    self._record_alert_event(item, "OVERFLOW")
                    logger.debug(f"🔇 [ALERT_QUEUE] 队列已满({max_q})且新信号优先级较低，丢弃: {code_to_add}")
                    return False

            q_list.append(item)
            q_list.sort(key=lambda x: (
                int(x.get('_prio_rank', AlertNotifier._compute_priority_rank(x))),
                -float(x.get('score') or 0.0),
                float(x.get('ts') or 0.0),
            ))
            self._notify_queue.clear()
            self._notify_queue.extend(q_list)
        AlertNotifier._schedule_queue_processing(self)
        return True

    @staticmethod
    def _invoke_item_finished(target: Any, token: Optional[int] = None) -> None:
        """向后兼容调用 _on_current_item_finished，兼容无参 duck-typed mock。"""
        fn = getattr(target, '_on_current_item_finished', None)
        if not callable(fn):
            return
        try:
            fn(token)
        except TypeError:
            fn()

    def _process_queue(self):
        """串行轮播队列处理：前一个信号弹窗+语音播报完毕后再弹出下一个"""
        if getattr(self, '_shutting_down', False):
            return
        if HAS_PYQT and QApplication.instance() and QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            AlertNotifier._schedule_queue_processing(self, 100)
            return

        # 🛡️ 队列卡死自愈看门狗：若 _is_busy 持续超时未被重置，强制复位以防卡死（大盘整点播报放宽至 25s 覆盖完整语音）
        now_mono = time.monotonic()
        if self._is_busy:
            busy_dur = now_mono - getattr(self, '_busy_start_mono', now_mono)
            cur_it = getattr(self, '_current_item', None)
            is_voiced_cur = bool(
                (getattr(self, '_active_voice_token', None) is not None or getattr(self, '_active_market_volume_token', None) is not None)
                and isinstance(cur_it, dict)
                and (cur_it.get('type') == 'market_volume' or (not cur_it.get('silent') and self.is_voice_enabled()))
            )
            watchdog_limit = 25.0 if is_voiced_cur else 12.0
            if busy_dur > watchdog_limit:
                logger.warning(f"[AlertNotifier] 队列繁忙超时 ({busy_dur:.1f}s)，看门狗自动强制复位!")
                self._is_busy = False
                self._active_item_token = None
                self._active_voice_token = None
                self._active_market_volume_token = None
                if self._current_toast:
                    try:
                        self._current_toast.close()
                    except Exception:
                        pass
                    self._current_toast = None
            else:
                return

        q_lock = getattr(self, '_queue_lock', None)
        if q_lock is not None:
            with q_lock:
                if not self._notify_queue:
                    self._is_busy = False
                    return
                item = self._notify_queue.popleft()
        else:
            if not self._notify_queue:
                self._is_busy = False
                return
            item = self._notify_queue.popleft()

        self._is_busy = True
        self._busy_start_mono = now_mono
        self._current_item = item
        item_token = AlertNotifier._next_voice_token(self)
        self._active_item_token = item_token
        self._active_item_shown_mono = now_mono
        self._active_item_min_dwell = 0.0

        try:
            AlertNotifier._dispatch_current_item(self, item, item_token)
        except Exception as exc_proc:
            logger.warning(f"[AlertNotifier] _process_queue 异常，自动复位并继续: {exc_proc}")
            AlertNotifier._invoke_item_finished(self, item_token)

    def _dispatch_current_item(self, item: dict, item_token: int):
        if item.get('type') == 'info':
            title = item.get('title', '')
            message = item.get('message', '')
            parent = item.get('parent')
            shown = False

            if self.is_toast_enabled() and HAS_PYQT and QApplication.instance():
                try:
                    self._current_toast = InAppToastWidget(title, message, code='', parent=parent)
                    shown = True
                except Exception as exc:
                    logger.warning(f"InAppToastWidget info failed: {exc}")

            if self.is_toast_enabled() and not shown and self.tray_icon and HAS_PYQT:
                try:
                    if not self.tray_icon.isVisible():
                        self.tray_icon.show()
                    self.tray_icon.showMessage(
                        title, message, QSystemTrayIcon.MessageIcon.Information,
                        int(item.get('duration_ms', 6000))
                    )
                    shown = True
                except Exception as exc:
                    logger.warning(f"ShowMessage info failed: {exc}")

            if shown and HAS_PYQT and QApplication.instance():
                QTimer.singleShot(int(item.get('duration_ms', 6000)), lambda tok=item_token: AlertNotifier._invoke_item_finished(self, tok))
            elif shown:
                import threading
                threading.Timer(
                    int(item.get('duration_ms', 6000)) / 1000.0,
                    AlertNotifier._invoke_item_finished,
                    args=(self, item_token),
                ).start()
            else:
                AlertNotifier._invoke_item_finished(self, item_token)
            return

        # ── 市场成交额定时播报专属分支 ──
        if item.get('type') == 'market_volume':
            title = item.get('title', '📊 全市成交额播报')
            message = item.get('message', '')
            voice_text = item.get('voice_text', '')
            parent = item.get('parent')

            logger.info(f"📢 [ALERT_NOTIFY] 串行轮播弹出大盘成交额: {voice_text}")
            self._record_alert_event(
                {**item, 'source': '大盘整点播报', 'name': '全市成交额', 'reason': message},
                "DELIVERED" if self.is_voice_enabled() else "SILENT",
                voice_text=voice_text,
                title=title,
            )

            toast_success = False
            if self.is_toast_enabled() and HAS_PYQT and QApplication.instance():
                try:
                    self._current_toast = InAppToastWidget(title, message, code="", parent=parent)
                    toast_success = True
                except Exception as e_toast:
                    logger.warning(f"InAppToastWidget market volume failed: {e_toast}")

            if self.is_toast_enabled() and not toast_success and self.tray_icon and HAS_PYQT:
                try:
                    if not self.tray_icon.isVisible():
                        self.tray_icon.show()
                    self.tray_icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 6000)
                except Exception as e:
                    logger.warning(f"ShowMessage failed: {e}")

            mv_token = item_token
            self._market_volume_token = mv_token
            self._active_market_volume_token = mv_token
            self._active_voice_token = mv_token
            self._active_item_min_dwell = 4.0 if toast_success else 0.0

            display_sec = max(8.0, min(22.0, len(voice_text) * 0.42 + 3.0))
            display_ms = int(display_sec * 1000)

            def _notify_mv_done():
                if HAS_PYQT and QApplication.instance():
                    self.sig_voice_item_done.emit(mv_token)
                else:
                    self._on_voice_item_done(mv_token)

            if self.is_voice_enabled():
                self._call_speak_text(
                    voice_text,
                    key="MARKET_VOLUME",
                    priority=0,
                    deadline=time.time() + max(6.0, display_sec - 1.0),
                    on_finished=_notify_mv_done,
                )
            else:
                logger.debug(f"🔇 [ALERT_NOTIFY] 全局语音已关闭，跳过发声: {voice_text}")

            # 最长兜底定时器：若语音超时/未回调，保证在 display_ms 后释放队列不卡死
            if HAS_PYQT and QApplication.instance():
                QTimer.singleShot(display_ms, lambda tok=mv_token: self._on_voice_item_done(tok))
            else:
                import threading
                threading.Timer(display_sec, self._on_voice_item_done, args=(mv_token,)).start()
            return

        # 🔔 梯度热榜最后一米门禁：从队列取出准备弹窗前，最后核验开关状态
        source = item.get('source', '')
        reason = item.get('reason', '')
        if source == "梯度热榜" or "梯度热榜" in str(reason):
            try:
                from ats.ui.fusion_ladder_dialog import is_hot_pool_notification_enabled
                if not is_hot_pool_notification_enabled():
                    logger.info(f"🔇 [ALERT_NOTIFY] 弹出前核验到梯度热榜通知已关闭，静默丢弃: {item.get('name')}")
                    self._is_busy = False
                    self._current_item = None
                    self._active_item_token = None
                    self._process_queue()
                    return
            except Exception:
                pass

        code_str = str(item.get('code') or '').zfill(6)
        name = str(item.get('name') or code_str)
        reason = str(item.get('reason') or '')
        score = float(item.get('score') or 0.0)
        win_rate = item.get('win_rate', '')
        parent = item.get('parent')
        source = item.get('source', '')

        self._last_notified_code = code_str
        self._last_parent = parent
        self._last_source = str(source or "").strip()

        source_label = f" [{source}]" if source else ""
        title = f"⭐ 黄金特异信号{source_label}: {name} ({code_str})"
        message = f"【打分】: {score:.1f}分 | 【胜率】: {win_rate}\n【逻辑】: {reason}"

        logger.info(f"📢 [ALERT_NOTIFY] 串行轮播弹出信号 [{name} | {code_str} ]{source_label}: {reason}")

        # 1. 弹出右下角 Toast 卡片 (受 is_toast_enabled 控制)
        toast_success = False
        _is_group_toast = any(kw in reason for kw in ("主线退潮", "主线批量退潮", "群体退潮", "板块轮转", "新主线起势"))
        _show_ack = bool(
            (not _is_group_toast)
            and len(code_str) == 6
            and code_str.isdigit()
            and (
                source in ("TDX自选监控", "潮汐超跌反攻", "潮汐主升结构", "潮汐退潮预警", "潮汐捕手", "多日捕手", "潮汐钟摆V3")
                or bool(item.get("alert_only", False))
            )
        )
        if self.is_toast_enabled() and HAS_PYQT and QApplication.instance():
            try:
                self._current_toast = InAppToastWidget(
                    title,
                    message,
                    code=code_str,
                    parent=parent,
                    source=source,
                    show_ack_actions=_show_ack,
                    alert_kind=str(item.get('alert_kind') or source or ''),
                    price=float(item.get('price') or 0.0),
                    day_pct=float(item.get('day_pct') or 0.0),
                    stock_name=name,
                )
                toast_success = True
            except TypeError:
                try:
                    self._current_toast = InAppToastWidget(
                        title, message, code=code_str, parent=parent, source=source
                    )
                    toast_success = True
                except Exception as e_toast:
                    logger.warning(f"InAppToastWidget failed: {e_toast}")
            except Exception as e_toast:
                logger.warning(f"InAppToastWidget failed: {e_toast}")

        # 2. 仅在无 GUI 界面极特殊环境下 Fallback 到系统托盘消息
        if self.is_toast_enabled() and not toast_success and self.tray_icon and HAS_PYQT:
            try:
                if not self.tray_icon.isVisible():
                    self.tray_icon.show()

                self.tray_icon.showMessage(
                    title,
                    message,
                    QSystemTrayIcon.MessageIcon.Information,
                    6000
                )
            except Exception as e:
                logger.warning(f"ShowMessage failed: {e}")

        # 3. 触发语音播报 (受 is_voice_enabled 控制)
        if "过热未加速" in reason or ("出局" in reason and source not in ("TDX自选监控", "潮汐超跌反攻", "潮汐主升结构")):
            voice_text = f"过热未加速出局警报，{name}，防退潮补跌主动出局"
        elif "连杀小企稳" in reason or "高开加速" in reason:
            voice_text = f"连杀企稳高开加速买点，{name}，反转起爆"
        elif "阶段高开杀跌" in reason or "深V收红" in reason or "深V" in reason:
            voice_text = f"阶段深V特异承接买点，{name}，洗盘完毕反弹"
        elif "冲高回落" in reason or "放量试盘" in reason:
            voice_text = f"冲高回落放量试盘，{name}，主力温和吸筹"
        elif "全仓轮动" in reason:
            voice_text = f"全仓轮动换马指令，{name}，100%全仓接力超级领头羊"
        elif "首发吸筹" in reason or "首发上市" in reason:
            voice_text = f"首日上市绝杀买点，{name}，均线惜售全天黄金吸筹点"
        elif "恐吓反包" in reason:
            voice_text = f"首日恐吓反包买点，{name}，早盘恐吓洗盘完毕放量反包"
        elif "临停" in reason:
            voice_text = f"首日临停高潮警报，{name}，提前算法挂单分批止盈逃顶"
        elif "新股申购" in reason:
            voice_text = f"今日新股申购提醒，{name}，请及时打新"
        elif "筑底预埋" in reason:
            voice_text = f"新股筑底预埋机会，{name}，缩量平底企稳拐点"
        elif "筑底共振" in reason or "共振加速" in reason or "共振突破" in reason:
            voice_text = f"新股放量共振突破，{name}，底部启动加速"
        elif "领头羊" in reason:
            voice_text = f"集中买入指令，{name}，全池爆款领头羊"
        elif "换马" in reason or "换强" in reason:
            voice_text = f"调仓换马指令，卖出{name}，切换领头羊"
        elif "通道突破" in reason:
            voice_text = f"新股通道突破买点，{name}，尾盘放量收最高"
        elif "回踩启动" in reason or "回踩VWAP" in reason:
            voice_text = f"新股回踩启动买点，{name}，均线支撑不破"
        elif "高潮平仓" in reason:
            voice_text = f"极端高潮平仓警报，{name}，天量滞涨冲顶锁定胜果"
        elif ("破位止损" in reason or "买错立斩" in reason) and source not in ("TDX自选监控", "潮汐超跌反攻", "潮汐主升结构"):
            voice_text = f"破位止损警报，{name}，跌破生命线买错立斩"
        elif "双加速" in reason:
            voice_text = f"双加速买点，{name}，跳空光脚加速"
        elif "光脚加速" in reason:
            voice_text = f"光脚加速买点，{name}，开盘即最低"
        elif "缺口加速" in reason:
            voice_text = f"缺口加速买点，{name}，跳空高开未补缺"
        elif (
            "潮汐影子确认" in reason
            or (source == "潮汐捕手" and ("观察带" in reason or "失效<" in reason or "回放测试" in reason))
        ):
            voice_text = _format_tide_voice_text(name, reason)
        elif source in ("潮汐板块轮转", "多日捕手", "潮汐捕手", "潮汐退潮预警", "潮汐生态接替", "潮汐钟摆V3", "潮汐超跌反攻", "潮汐主升结构", "TDX自选监控"):
            # 捕手多日跟踪、强度热榜轮播、板块轮转与后半场退潮预警：全中文自然语言播报，彻底清洗 G0~G4 / 下划线 / 英文字符
            txt = str(reason or "")
            for k_g, v_g in (
                ("G4 主升领涨", "四级主升领涨"),
                ("G3 共振确认", "三级共振确认"),
                ("G2 板块跟强", "二级板块跟强"),
                ("G1 首现观察", "一级观察"),
                ("G0 走弱淘汰", "走弱淘汰"),
                ("G4", "四级主升"),
                ("G3", "三级共振"),
                ("G2", "二级跟强"),
                ("G1", "一级观察"),
                ("G0", "走弱淘汰"),
            ):
                txt = txt.replace(k_g, v_g)
            txt = txt.replace("仅供人工观察", "").replace("|", "，")
            txt = re.sub(r'[（(]\s*\d{6}\s*[）)]', '', txt)
            txt = re.sub(r'[【】]', ' ', txt)
            txt = re.sub(r'[a-zA-Z]+', '', txt).replace("_", " ")
            txt = re.sub(r'[^\w\s\u4e00-\u9fa5，。！、：:.%+-]', ' ', txt)
            txt = re.sub(r'[:：]\s*(?=[，,\s]|$)', ' ', txt)
            txt = ' '.join(txt.split()).strip(" ，：:")[:65]
            _KNOWN_HEADS = (
                "板块轮转", "新主线起势", "新生态接替", "钟摆率先冒头", "钟摆引领冲关", "钟摆突发异动",
                "多日主升", "去弱淘汰预警",
                "第一时间挖掘", "多维共振升级", "每日强度跟踪", "强度热榜持续播报",
                "主线退潮警报", "主线批量退潮警报", "主线群体退潮警报", "高位退潮预警", "退潮破位警报",
                "次日不及预期破位止损", "次日不及预期预警", "超跌反攻起跑", "超跌放量破3V加速", "超跌反攻遇阻警示",
                "底转主升", "主升回踩", "通道主升", "自选", "继续观察",
            )
            if any(txt.startswith(h) for h in _KNOWN_HEADS):
                voice_text = txt
            else:
                voice_text = f"{source}，{name}，{txt}" if txt else f"{source}，{name}"
        elif "梯度热榜" in reason or source == "梯度热榜":
            # 专有梯度热榜自然语音播报：彻底消除下划线与英文，实现 100% 自然纯中文播报
  
            try:
                from ats.fusion.hot_pool import translate_reason_to_cn, TRANSITION_CN
            except Exception:
                translate_reason_to_cn = lambda r: str(r).replace("_", " ")
                TRANSITION_CN = {}

            clean_r = str(reason).replace("【梯度热榜】", "").strip()
            # 若含有下划线或英文字符，执行专业中文转译
            if "_" in clean_r or any(c.isascii() and c.isalpha() for c in clean_r):
                if ":" in clean_r:
                    trans_part, r_part = clean_r.split(":", 1)
                    trans_cn = TRANSITION_CN.get(trans_part.strip(), trans_part.strip())
                    clean_r = f"{trans_cn}：{translate_reason_to_cn(r_part.strip())}"
                elif "：" in clean_r:
                    trans_part, r_part = clean_r.split("：", 1)
                    clean_r = f"{trans_part.strip()}：{translate_reason_to_cn(r_part.strip())}"
                else:
                    clean_r = translate_reason_to_cn(clean_r)
            # 消除任何残余的纯英文 ASCII 单词与下划线，杜绝 TTS 读出英文
            clean_r = re.sub(r'[a-zA-Z]+', '', clean_r).replace("_", " ")
            clean_r = re.sub(r'[^\w\s\u4e00-\u9fa5，。！、：:]', ' ', clean_r)
            clean_r = ' '.join(clean_r.split())[:35]
            voice_text = f"梯度热榜，{name}，{clean_r}"
        else:
            
            clean_reason = str(reason).replace("_", " ")
            clean_reason = re.sub(r'[^\w\s\u4e00-\u9fa5，。！、]', ' ', clean_reason)
            clean_reason = ' '.join(clean_reason.split())[:20]
            voice_text = f"特异信号，{name}，{clean_reason}"
        
        # 🛡️ 股票代码转逐字朗读防数值化：如 "600137" 转换为 "六零零一三七"，绝不被 Windows SAPI 朗读为 "六十万零一百三十七"
        _DIGIT_MAP = {'0': '零', '1': '一', '2': '二', '3': '三', '4': '四', '5': '五', '6': '六', '7': '七', '8': '八', '9': '九'}
        # 1. 替换连续 6 位阿拉伯数字为单个汉字逐字发音
        voice_text = re.sub(r'(?<!\d)\d{6}(?!\d)', lambda m: ''.join(_DIGIT_MAP.get(c, c) for c in m.group(0)), voice_text)
        # 2. 如果已经有真实的中文股票名称，播报文本中若出现“标的六零零一三七”，直接简化为中文股票名
        if name and not any(ch.isdigit() for ch in str(name)) and "标的" not in str(name):
            voice_text = re.sub(r'标的[零一二三四五六七八九]{6}', str(name), voice_text)
        # 3. 全局硬防护：彻底杜绝任何下划线被 TTS 朗读
        voice_text = voice_text.replace("_", " ")
        # 3. 声画同步：有声信号必须等待语音播报完成回执后再关闭弹窗切下一条；静默信号按自适应时长展示
        display_sec = max(4.5, min(8.5, len(voice_text) * 0.32 + 1.2))
        display_ms = int(display_sec * 1000)
        _deliv_st = "SILENT" if (item.get('silent') or not self.is_voice_enabled()) else "DELIVERED"
        self._record_alert_event(item, _deliv_st, voice_text=voice_text, title=title)

        if item.get('silent'):
            logger.debug(f"🔇 [ALERT_NOTIFY] 静默弹窗模式(已由上游播报)，跳过重复发声: {voice_text}")
            if HAS_PYQT and QApplication.instance():
                QTimer.singleShot(display_ms, lambda tok=item_token: self._on_current_item_finished(tok))
            else:
                import threading
                threading.Timer(display_sec, self._on_current_item_finished, args=(item_token,)).start()
        elif self.is_voice_enabled():
            v_token = item_token
            self._active_voice_token = v_token
            self._active_item_min_dwell = min(3.5, max(2.5, display_sec * 0.5)) if toast_success else 0.0
            prio_rank = int(item.get('_prio_rank', self._compute_priority_rank(item)))
            speech_prio = self._speech_priority_for_rank(prio_rank)
            fallback_sec = max(18.0, display_sec + 8.0)
            fallback_ms = int(fallback_sec * 1000)

            def _notify_item_voice_done():
                if HAS_PYQT and QApplication.instance():
                    self.sig_voice_item_done.emit(v_token)
                else:
                    self._on_voice_item_done(v_token)

            self._call_speak_text(
                voice_text,
                key=code_str or "SIGNAL",
                priority=speech_prio,
                # deadline 严格不长于兜底切弹窗时间，杜绝切窗后旧语音滞后读出造成声画错位
                deadline=time.time() + max(5.0, fallback_sec - 1.0),
                on_finished=_notify_item_voice_done,
            )
            # 兜底防卡死定时器：正常情况由语音播报完成回执提前结束并同步切下一条
            if HAS_PYQT and QApplication.instance():
                QTimer.singleShot(fallback_ms, lambda tok=v_token: self._on_voice_item_done(tok))
            else:
                import threading
                threading.Timer(fallback_sec, self._on_voice_item_done, args=(v_token,)).start()
        else:
            logger.debug(f"🔇 [ALERT_NOTIFY] 全局语音已关闭，跳过发声: {voice_text}")
            if HAS_PYQT and QApplication.instance():
                QTimer.singleShot(display_ms, lambda tok=item_token: self._on_current_item_finished(tok))
            else:
                import threading
                threading.Timer(display_sec, self._on_current_item_finished, args=(item_token,)).start()

    def _on_voice_item_done(self, token: int):
        """当前语音条目播报完成后（或兜底超时后），同步关闭弹窗并切换下一条信号（带最小可读驻留保护）。"""
        if getattr(self, '_shutting_down', False):
            return
        active_tok = getattr(self, '_active_voice_token', None)
        if active_tok is None:
            active_tok = getattr(self, '_active_market_volume_token', None)
        if active_tok != token:
            return
        self._active_voice_token = None
        self._active_market_volume_token = None

        # 最小可读驻留时长保护：若底层 AlertManager 静音/模拟模式/音频异常导致毫秒级回调，确保 Toast 至少可见数秒
        min_dwell = float(getattr(self, '_active_item_min_dwell', 0.0) or 0.0)
        if min_dwell > 0.0 and self._current_toast is not None:
            elapsed = time.monotonic() - float(getattr(self, '_active_item_shown_mono', 0.0) or 0.0)
            remain = min_dwell - elapsed
            if remain > 0.05:
                if HAS_PYQT and QApplication.instance():
                    QTimer.singleShot(int(remain * 1000), lambda tok=token: self._on_current_item_finished(tok))
                else:
                    import threading
                    threading.Timer(remain, self._on_current_item_finished, args=(token,)).start()
                return
        self._on_current_item_finished(token)

    def _on_market_volume_voice_done(self, token: int):
        """大盘整点播报语音完全结束后（或兜底超时后），才允许切换下一条通知/语音。"""
        self._on_voice_item_done(token)

    def _on_current_item_finished(self, token: Optional[int] = None):
        """当前信号展示与播报完成，校验代际 token 后关闭当前 Toast，并秒级切入下一个信号"""
        if getattr(self, '_shutting_down', False):
            return
        if token is not None and getattr(self, '_active_item_token', None) != token:
            return
        self._active_item_token = None
        self._active_voice_token = None
        self._active_market_volume_token = None
        if self._current_toast:
            try:
                fn_def = getattr(self._current_toast, 'apply_default_continue_observe_if_unhandled', None)
                if callable(fn_def):
                    fn_def()
                self._current_toast.close()
            except Exception:
                pass
            self._current_toast = None

        self._is_busy = False
        self._current_item = None

        # 延迟 300ms 顺畅弹出下一个轮播信号
        if HAS_PYQT and QApplication.instance():
            QTimer.singleShot(300, self._process_queue)
        else:
            self._process_queue()

    def _call_speak_text(self, text: str, *, key: Optional[str] = None, on_finished=None, priority: int = 0, deadline: Optional[float] = None):
        """向后兼容包装：依次兼容新签名、旧 (text, key, on_finished) 与单参 mock_speak(text)。"""
        try:
            self._speak_text(text, key=key, priority=priority, deadline=deadline, on_finished=on_finished)
        except TypeError:
            try:
                self._speak_text(text, key=key, on_finished=on_finished)
            except TypeError:
                self._speak_text(text)

    def _speak_text(self, text: str, key: Optional[str] = None, on_finished=None, priority: int = 0, deadline: Optional[float] = None):
        """标准 safe 子线程语音播报：基于 AlertManager / SAPI.SpVoice，绝对不与 Tk/Qt/Vis 冲突"""
        if not text or not self.is_voice_enabled() or getattr(self, '_is_shutdown', False):
            if on_finished is not None:
                try:
                    on_finished()
                except Exception:
                    pass
            return
        # 🛡️ 单测沙箱模式严禁向真实声卡输出物理语音
        if _mute_audio_for_pytest():
            if on_finished is not None:
                try:
                    on_finished()
                except Exception:
                    pass
            return

        def _finish_once():
            if on_finished is not None:
                try:
                    on_finished()
                except Exception:
                    pass

        def _worker():
            if not self.is_voice_enabled() or getattr(self, '_is_shutdown', False):
                _finish_once()
                return
            # 1. 优先使用项目标准的 alert_manager (无缝集成队列与全系统配置)
            try:
                from alert_manager import get_alert_manager
                mgr = get_alert_manager()
                if self._voice_stop_event.is_set() or getattr(self, '_is_shutdown', False):
                    _finish_once()
                    return
                # 🛡️ 尊重底层 AlertManager 开关状态，若底层已停止或被外部禁用，绝不流氓强开
                if hasattr(mgr, 'enabled') and not mgr.enabled:
                    _finish_once()
                    return
                if hasattr(mgr, 'voice_enabled') and not mgr.voice_enabled:
                    _finish_once()
                    return
                if hasattr(mgr, 'speak'):
                    if on_finished is not None:
                        def _receipt(status, _now, _deadline, _reason):
                            if status in ('SUCCESS', 'FAILED', 'TIMEOUT', 'CANCELLED'):
                                _finish_once()
                        eff_deadline = float(deadline) if deadline is not None else (time.time() + 30.0)
                        mgr.speak(text, priority=int(priority), key=key, deadline=eff_deadline, receipt=_receipt)
                    else:
                        mgr.speak(text, priority=int(priority))
                    return
            except Exception:
                pass

            # 2. Fallback: 独立 CoInitialize() 的 Win32 SAPI.SpVoice 线程直连 (绝不上锁、不冲突 pyttsx3)
            com_initialized = False
            speaker = None
            try:
                import pythoncom
                import win32com.client
                pythoncom.CoInitialize()
                com_initialized = True
                speaker = win32com.client.Dispatch("SAPI.SpVoice")
                speaker.Rate = 1
                speaker.Volume = 100
                if self._voice_stop_event.is_set():
                    return
                speaker.Speak(str(text), 1)
                while not speaker.WaitUntilDone(50):
                    if self._voice_stop_event.is_set():
                        speaker.Speak('', 3)
                        speaker.WaitUntilDone(200)
                        break
            except Exception as e:
                logger.warning(f"Fallback SAPI.SpVoice speak error: {e}")
            finally:
                speaker = None
                if com_initialized:
                    pythoncom.CoUninitialize()
                _finish_once()

        import threading
        with self._voice_lock:
            if self._voice_stop_event.is_set():
                return
            self._voice_threads = [worker for worker in self._voice_threads if worker.is_alive()]
            t = threading.Thread(target=_worker, name="ATSSafeVoiceThread", daemon=True)
            t.start()
            self._voice_threads.append(t)


    def shutdown(self):
        """在 UI 线程关闭通知界面并通知语音线程停止。"""
        if getattr(self, '_is_shutdown', False):
            return
        self._is_shutdown = True
        self._shutting_down = True
        self._voice_stop_event.set()
        import sys
        module = sys.modules.get('alert_manager')
        manager = getattr(getattr(module, 'AlertManager', None), '_instance', None)
        if manager is not None:
            try:
                manager.stop_event.set()
                manager.interrupt_event.set()
            except Exception:
                pass
        try:
            if getattr(self, 'tray_icon', None):
                self.tray_icon.hide()
                self.tray_icon.deleteLater()
                self.tray_icon = None
        except Exception as e:
            logger.debug(f"Error hiding tray_icon: {e}")
        with self._voice_lock:
            self._notify_queue.clear()
        if hasattr(self, '_current_toast') and self._current_toast is not None:
            try:
                self._current_toast.close()
            except Exception:
                pass
            self._current_toast = None
        logger.info("AlertNotifier 已关闭通知界面并请求停止语音")

    @classmethod
    def reset_instance_for_testing(cls):
        """重置单例状态供单测沙箱隔离"""
        with cls._lock:
            if cls._instance is not None:
                try:
                    cls._instance.shutdown()
                except Exception:
                    pass
                cls._instance = None


def get_alert_notifier() -> AlertNotifier:
    """获取全局单例 AlertNotifier 实例 (SSOT)"""
    return AlertNotifier.get_instance()


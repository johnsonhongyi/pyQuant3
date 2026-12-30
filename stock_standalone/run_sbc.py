# -*- coding: utf-8 -*-
"""
run_sbc.py
----------
SBC 分时图独立启动器 (专门用来盯持仓的盘)
- 独立持久化：使用 config/sbc_launcher_holdings_layout.json，与 ATS 主系统原有 SBC 窗口持久化彻底隔离；
- 持仓自动盯盘：启动时优先恢复上次退出的盯盘窗口；若无历史记录，自动读取当前所有有效持仓代码并平铺启动；
- 统一退出保存：退出时自动持久化保存所有已打开的盯盘窗口尺寸、位置与设置。
"""

import sys
import os
for _blas_var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_blas_var, "1")
import time
import json
import signal
import atexit
import multiprocessing
import threading
try:
    threading.stack_size(8 * 1024 * 1024)  # 8MB 安全栈深度，根除 Windows/Nuitka Clang 下子线程 Stack Overflow
except Exception:
    pass
from datetime import datetime
from typing import List, Optional, Tuple, Dict, Any

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from ats.subprocess_stdio import ensure_sbc_stdio
    ensure_sbc_stdio()

# 确保工作区根目录在 Python 路径中
try:
    from sys_utils import get_app_root, setup_qt_clean_environment
    current_dir = get_app_root()
    setup_qt_clean_environment()
except Exception:
    current_dir = os.path.dirname(os.path.abspath(__file__))

if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QRect, QTimer
from ats.ui.intraday_strategy_dialog import (
    SBCIntradayChartDialog,
    open_sbc_chart_dialog,
    rearrange_all_sbc_windows,
    _begin_sbc_startup_batch,
    _end_sbc_startup_batch,
)
from sys_utils import ensure_backend_tk_running
from ats.ui.sbc_preferences import get_sbc_default_code


def _get_launcher_layout_cfg_path() -> str:
    """【💾 独立持久化】SBC Launcher 专用持仓盯盘配置文件路径"""
    custom = os.environ.get("SBC_LAYOUT_CONFIG_PATH")
    if custom:
        return custom
    try:
        from sys_utils import get_app_root
        cfg_dir = os.path.join(get_app_root(), "config")
    except Exception:
        cfg_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
    os.makedirs(cfg_dir, exist_ok=True)
    return os.path.join(cfg_dir, "sbc_launcher_holdings_layout.json")


def _get_current_holding_codes() -> List[str]:
    """【💰 自动读取当前持仓代码】从 IPCBridge 或交易核心中读取当前持仓标的"""
    try:
        from ats.ipc_bridge import IPCBridge
        bridge = IPCBridge()
        pos_df = bridge.get_open_positions()
        if pos_df is not None and not pos_df.empty and 'code' in pos_df.columns:
            codes = []
            for c in pos_df['code']:
                c_str = str(c).strip()
                digits = "".join(filter(str.isdigit, c_str)).zfill(6)
                if len(digits) == 6 and digits != "000000" and digits not in codes:
                    codes.append(digits)
            if codes:
                print(f"[SBC Launcher] 成功读取到当前有效持仓标的: {codes}")
                return codes
    except Exception as e:
        print(f"[SBC Launcher] 读取持仓标的提示: {e}")
    return []


def _sort_holding_items_by_spatial_order(items: List[dict]) -> List[dict]:
    """
    【🪟 按物理屏幕原有显示顺序排序】
    先自上而下逐行分组，同一行内自左向右（X递增），超出屏幕宽度则换行。
    确保保存进配置与快照中的窗口顺序与操盘手排布好的视觉顺序 100% 严格一致。
    """
    if len(items) <= 1:
        return items
    s_items = sorted(items, key=lambda it: (it.get("y", 0), it.get("x", 0)))
    rows = []
    for it in s_items:
        cy = it.get("y", 0) + it.get("height", 420) / 2.0
        placed = False
        for r in rows:
            avg_cy = sum(x.get("y", 0) + x.get("height", 420) / 2.0 for x in r) / len(r)
            avg_h = sum(x.get("height", 420) for x in r) / len(r)
            if abs(cy - avg_cy) < max(100, avg_h * 0.45):
                r.append(it)
                placed = True
                break
        if not placed:
            rows.append([it])
    result = []
    for r in rows:
        r.sort(key=lambda it: it.get("x", 0))
        result.extend(r)
    return result


def _calculate_safe_geometry_with_wrap(item: dict, sg, prev_bottom: int) -> Tuple[int, int, int, int, int]:
    """
    【🪟 原位恢复排布算法】
    原来在什么位置排布就在什么位置排布，严格保留持久化的物理尺寸与所在物理屏幕，绝不强行将副屏窗口拽回主屏。
    返回 (target_x, target_y, w, h, new_bottom)
    """
    w = max(320, item.get("width", 680))
    h = max(180, item.get("height", 420))
    orig_x = item.get("x", sg.left() + 12)
    orig_y = item.get("y", sg.top() + 12)

    from gui_utils import clamp_window_to_screens
    target_x, target_y = clamp_window_to_screens(orig_x, orig_y, w, h)

    new_bottom = max(prev_bottom, target_y + h)
    return target_x, target_y, w, h, new_bottom


_last_save_holdings_time = 0.0
_last_saved_content_fingerprint = ""
_is_restoring_holdings = False


def is_launcher_running() -> bool:
    """判断当前进程是否作为 SBC 盯盘启动器运行"""
    return os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1"


def save_all_open_sbc_windows():
    """【💾 代理调用全局 SBC 窗口保存】"""
    try:
        from ats.ui.intraday_strategy_dialog import save_all_open_sbc_windows as _save_all
        return _save_all()
    except Exception as e:
        print(f"[SBC Launcher] save_all_open_sbc_windows 异常: {e}")


def collect_active_sbc_window_states() -> List[Dict[str, Any]]:
    """【🔍 扫描并收集当前活跃 SBC 窗口的完整状态 (坐标/周期/策略/数据源/HUD/日志)】"""
    from PyQt6.QtWidgets import QApplication
    from PyQt6.sip import isdeleted
    from ats.ui.intraday_strategy_dialog import SBCIntradayChartDialog
    active_list = []
    app_inst = QApplication.instance()
    is_exiting = bool(app_inst and app_inst.property("is_app_exiting"))

    for w in QApplication.topLevelWidgets():
        if isinstance(w, SBCIntradayChartDialog) and not isdeleted(w):
            if getattr(w, '_is_closing', False):
                continue
            if not w.isVisible() and not getattr(w, 'is_hidden_state', False) and not is_exiting:
                continue
            normal_geo = getattr(w, 'normal_geometry', None)
            geo = normal_geo if (getattr(w, 'is_hidden_state', False) and normal_geo) else (normal_geo or w.geometry())
            c = getattr(w, 'code', None)
            cur_period = getattr(w, '_current_period_mode', '10d')
            if c:
                c_clean = str(c).zfill(6)
                if not any(item["code"] == c_clean for item in active_list):
                    is_auto_strat = bool(getattr(w, 'btn_auto_strategy', None).isChecked() if hasattr(w, 'btn_auto_strategy') else True)
                    is_log_vis = bool(getattr(w, 'log_box', None).isVisible() if hasattr(w, 'log_box') else False)
                    is_eval_r = bool(getattr(w, 'auto_eval_enabled', True))
                    eval_btn = getattr(w, 'btn_eval_r', None)
                    if eval_btn and ("关" in eval_btn.text()):
                        is_eval_r = False
                    kline_src = str(getattr(w, "kline_source", "tdd"))
                    show_hud = bool(getattr(w, "show_info_hud", True))
                    active_list.append({
                        "code": c_clean,
                        "x": geo.x(),
                        "y": geo.y(),
                        "width": geo.width(),
                        "height": geo.height(),
                        "period_mode": cur_period,
                        "auto_strategy": is_auto_strat,
                        "eval_r": is_eval_r,
                        "kline_source": kline_src,
                        "show_info_hud": show_hud,
                        "log_visible": is_log_vis,
                    })
    return active_list


def save_launcher_holdings_windows(force: bool = False, allow_empty: bool = False, create_snapshot: bool = True):
    """【💾 集中持久化保存持仓盯盘窗口】独立保存至 sbc_launcher_holdings_layout.json，支持维护最近 3 组历史快照与防清零保护"""
    global _last_save_holdings_time, _last_saved_content_fingerprint
    if _is_restoring_holdings and not force:
        return
    now = time.time()
    # 💡 [长阈值节流] 默认在窗口关闭退出时集中统一持久化；若非强制退出，至少 15 分钟 (900s) 且指纹变更才写盘一次
    if not force and (now - _last_save_holdings_time < 900.0):
        return
    _last_save_holdings_time = now
    try:
        from PyQt6.sip import isdeleted
        from datetime import datetime
        app_inst = QApplication.instance()
        is_exiting = bool(app_inst and app_inst.property("is_app_exiting"))

        # 1. 优先调用 collect_active_sbc_window_states 收集完整窗口状态
        active_list = collect_active_sbc_window_states()

        # 2. 若 topLevelWidgets 为空，回退从内存注册中心 SBCWindowMemoryManager 提取
        if not active_list:
            try:
                from ats.ui.intraday_strategy_dialog import SBCWindowMemoryManager
                mem_wins = SBCWindowMemoryManager.get_instance().get_all_windows()
                if mem_wins:
                    active_list = [dict(item) for item in mem_wins if isinstance(item, dict) and item.get("code")]
            except Exception:
                pass

        # 3. 若依然为空且处于 Windows 环境，通过 Win32 API 跨进程扫描存活且可见的 SBC 盯盘窗口 (支持 ATS 主进程跨进程抓取)
        if not active_list and sys.platform == "win32":
            try:
                import win32gui
                import re
                def _scan_sbc_cb(hwnd, _):
                    try:
                        if win32gui.IsWindowVisible(hwnd):
                            t = win32gui.GetWindowText(hwnd)
                            m = re.search(r"[【\[(]?(\d{6})[】\])]?", t)
                            if m and any(kw in t for kw in ["分时", "走势", "SBC", "通道", "盯盘"]):
                                c = m.group(1)
                                if not any(item["code"] == c for item in active_list):
                                    l, top, r, b = win32gui.GetWindowRect(hwnd)
                                    w = max(640, r - l)
                                    h = max(420, b - top)
                                    active_list.append({
                                        "code": c,
                                        "x": l,
                                        "y": top,
                                        "width": w,
                                        "height": h,
                                        "period_mode": "10d",
                                    })
                    except Exception:
                        pass
                    return True
                win32gui.EnumWindows(_scan_sbc_cb, None)
            except Exception:
                pass

        # 💡 按屏幕物理空间显示顺序稳定排序 (先自上而下，同一行自左向右，除非换行)
        active_list = _sort_holding_items_by_spatial_order(active_list)

        cfg_path = _get_launcher_layout_cfg_path()
        old_data = {}
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    old_data = json.load(f)
            except Exception:
                old_data = {}

        # 💡 铁壁防冲洗守卫 (P0)：若 active_list 为空，但历史已有有效记录，且未显式允许清空，严禁覆盖写入 0 个！
        if len(active_list) == 0:
            request_path = os.environ.get('ATS_SBC_SHUTDOWN_PATH')
            if old_data.get("sbc_holdings_windows") or old_data.get("recent_history_snapshots"):
                print(f"[SBC Launcher] 🛡 保护机制触发: 探测到窗口数为 0，保留现有有效配置，严禁覆盖写 0！")
                return True
            if request_path and os.path.isfile(request_path):
                print('[SBC Launcher] ATS 集中退出时窗口列表为空且无历史配置，确认安全退出。')
                return True
            if not allow_empty:
                return True

        # 💡 内容指纹比对：若待保存内容与上次一致且文件已存在，且非强制退出流程，跳过无意义的重复落盘与控制台打印
        current_fingerprint = json.dumps(active_list, sort_keys=True)
        if not is_exiting and os.path.exists(cfg_path) and current_fingerprint == _last_saved_content_fingerprint:
            return

        # 💡 【核心：维护最近 3 组历史快照 recent_history_snapshots】
        recent_snapshots = old_data.get("recent_history_snapshots", [])
        if not isinstance(recent_snapshots, list):
            recent_snapshots = []

        # 🛡️ 铁壁快照门禁：若明确指定 create_snapshot=False，或当前正处于恢复窗口过程中，绝不生成新快照！
        if create_snapshot and not _is_restoring_holdings and len(active_list) > 0:
            current_codes = sorted([item["code"] for item in active_list])
            current_fp = json.dumps(active_list, sort_keys=True)
            should_add_snapshot = True
            if recent_snapshots and isinstance(recent_snapshots[0], dict):
                last_codes = sorted(recent_snapshots[0].get("codes", []))
                last_fp = json.dumps(recent_snapshots[0].get("windows", []), sort_keys=True)
                # 代码完全相同且窗口坐标指纹一致，绝不重复生成快照覆盖历史
                if last_codes == current_codes or last_fp == current_fp:
                    should_add_snapshot = False

            if should_add_snapshot:
                new_snap = {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "codes": [item["code"] for item in active_list],
                    "windows": active_list
                }
                recent_snapshots.insert(0, new_snap)
                recent_snapshots = recent_snapshots[:3]

        # 💡 完整继承 old_data (绝不冲洗丢弃 screen_group_3/2/1 等屏幕组持久化数据)
        data = dict(old_data)
        data["sbc_holdings_windows"] = active_list
        data["sbc_open_windows"] = active_list
        data["initialized"] = True
        data["recent_history_snapshots"] = recent_snapshots

        tmp_path = cfg_path + f".tmp_{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            if os.path.exists(cfg_path):
                os.replace(tmp_path, cfg_path)
            else:
                os.rename(tmp_path, cfg_path)
        except Exception:
            import shutil
            shutil.move(tmp_path, cfg_path)
        _last_saved_content_fingerprint = current_fingerprint
        print(f"[SBC Launcher] 成功集中持久化保存 {len(active_list)} 个持仓盯盘窗口 (保留最近 {len(recent_snapshots)} 组历史快照) 至 {cfg_path}")
    except Exception as err:
        print(f"[SBC Launcher] 保存持仓盯盘窗口异常: {err}")
        return False
    return True


def get_sbc_screen_count() -> int:
    """获取当前盯盘环境物理屏幕数量"""
    screens = QApplication.screens()
    return max(1, len(screens)) if screens else 1


def get_launcher_snapshots_info(screen_count: Optional[int] = None) -> Dict[int, dict]:
    """
    获取指定屏幕组 (默认当前物理屏幕数) 下的 3 个手动快照槽位信息。
    返回: {1: {...}, 2: {...}, 3: {...}}
    """
    sc = screen_count if (screen_count is not None and screen_count > 0) else get_sbc_screen_count()
    cfg_path = _get_launcher_layout_cfg_path()
    data = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            pass

    group_data = data.get(f"screen_group_{sc}", {})
    slots_info = {}
    hist_snaps = data.get("recent_history_snapshots", [])
    for slot in (1, 2, 3):
        snap = group_data.get(f"snapshot_{slot}")
        if not snap:
            # 💡 【核心修复】：若当前屏幕组未显式独立保存过该槽位，平滑继承 recent_history_snapshots 对应历史快照
            # 无论当前屏幕组是否保存过其他槽位，绝不将既有历史快照置空，彻底根除“保存槽位1导致槽位2/3被清空”的假象！
            if isinstance(hist_snaps, list) and slot <= len(hist_snaps):
                cand = hist_snaps[slot - 1]
                if isinstance(cand, dict) and (cand.get("windows") or cand.get("codes")):
                    snap = cand

        if isinstance(snap, dict) and (snap.get("windows") or snap.get("codes")):
            t = snap.get("time", "")
            ymd = snap.get("date_ymd", t[:10] if len(t) >= 10 else "")
            w_cnt = len(snap.get("windows", [])) or len(snap.get("codes", []))
            c_list = snap.get("codes", [])
            slots_info[slot] = {
                "slot": slot,
                "screen_count": snap.get("screen_count", sc),
                "exists": True,
                "time": t,
                "date_ymd": ymd,
                "window_count": w_cnt,
                "codes": c_list,
                "label": f"槽位 {slot}: {t} ({w_cnt}只标的)" if t else f"槽位 {slot}: ({w_cnt}只标的)",
                "snapshot": snap
            }
        else:
            slots_info[slot] = {
                "slot": slot,
                "screen_count": sc,
                "exists": False,
                "time": "",
                "date_ymd": "",
                "window_count": 0,
                "codes": [],
                "label": f"槽位 {slot}: [空 / 未保存]",
                "snapshot": None
            }
    return slots_info


def save_launcher_holdings_snapshot(slot: int = 1, screen_count: Optional[int] = None) -> dict:
    """
    【📍 手动保存盯盘快照】
    全面持久化当前所有打开的盯盘窗口，支持按不同屏幕数量进行多组持久化 (每组 3 个槽位)。
    严格防重复：单次保存仅生成单份快照记录，杜绝双重写入覆盖历史数据。
    """
    slot = max(1, min(3, int(slot)))
    sc = screen_count if (screen_count is not None and screen_count > 0) else get_sbc_screen_count()

    # 1. 抓取并持久化当前窗口坐标 (明确指定 create_snapshot=False，严禁在内部提前插入重复快照！)
    save_launcher_holdings_windows(force=True, create_snapshot=False)

    cfg_path = _get_launcher_layout_cfg_path()
    data = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}

    active_list = data.get("sbc_holdings_windows", [])
    t_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    date_ymd = datetime.now().strftime("%Y-%m-%d")
    new_snap = {
        "slot": slot,
        "screen_count": sc,
        "time": t_now,
        "date_ymd": date_ymd,
        "codes": [item["code"] for item in active_list if isinstance(item, dict) and item.get("code")],
        "windows": active_list,
        "total_windows": len(active_list)
    }

    # 2. 精准写入指定屏幕组的指定槽位 (例如 screen_group_3 -> snapshot_1)
    group_key = f"screen_group_{sc}"
    group_dict = data.setdefault(group_key, {})
    group_dict["screen_count"] = sc
    group_dict["updated_time"] = t_now
    group_dict[f"snapshot_{slot}"] = new_snap

    # 💡 平滑保护：若该屏幕组其他槽位尚为空，但历史队列 recent_history_snapshots 存有历史快照，
    # 自动平滑继承填充，杜绝槽位割裂与假性清空
    raw_recent = data.get("recent_history_snapshots", [])
    if isinstance(raw_recent, list):
        for other_slot in (1, 2, 3):
            if other_slot != slot and f"snapshot_{other_slot}" not in group_dict:
                if other_slot <= len(raw_recent) and isinstance(raw_recent[other_slot - 1], dict):
                    group_dict[f"snapshot_{other_slot}"] = raw_recent[other_slot - 1]

    # 3. 维护通用最近历史快照 recent_history_snapshots (带严密指纹去重，绝不重复生成孪生快照)
    recent = data.setdefault("recent_history_snapshots", [])
    if not isinstance(recent, list):
        recent = []
        data["recent_history_snapshots"] = recent

    cur_snap_fp = json.dumps(active_list, sort_keys=True)
    if recent and isinstance(recent[0], dict):
        last_fp = json.dumps(recent[0].get("windows", []), sort_keys=True)
        if last_fp == cur_snap_fp:
            # 针对相同窗口内容仅原地刷新时间戳与槽位，绝不向列表重复插入产生孪生快照！
            recent[0]["time"] = t_now
            recent[0]["date_ymd"] = date_ymd
            recent[0]["slot"] = slot
            recent[0]["screen_count"] = sc
        else:
            recent.insert(0, new_snap)
            data["recent_history_snapshots"] = recent[:3]
    else:
        recent.insert(0, new_snap)
        data["recent_history_snapshots"] = recent[:3]

    tmp_path = cfg_path + f".tmp_{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    try:
        if os.path.exists(cfg_path):
            os.replace(tmp_path, cfg_path)
        else:
            os.rename(tmp_path, cfg_path)
    except Exception:
        import shutil
        shutil.move(tmp_path, cfg_path)
    print(f"[SBC Launcher] ✅ 成功手动保存盯盘快照 ({sc}屏-槽位{slot}): {t_now} ({len(active_list)}个窗口)")
    return new_snap


_sbc_shutdown_stage = 'running'


def _trace_sbc_shutdown(stage):
    global _sbc_shutdown_stage
    _sbc_shutdown_stage = stage
    print(f'[SBC Shutdown] stage={stage}', flush=True)


def _start_sbc_shutdown_probe():
    """退出请求探针不依赖 GUI；阻塞时记录真实线程栈，不操作 UI。"""
    request = os.environ.get('ATS_SBC_SHUTDOWN_PATH')
    if not request:
        return
    def probe():
        observed = None
        last_dump = 0.
        while _sbc_shutdown_stage != 'done':
            now = time.monotonic()
            if os.path.isfile(request):
                if observed is None:
                    observed = now
                    print('[SBC Shutdown] parent request observed by background probe', flush=True)
                if now - observed >= 8. and now - last_dump >= 8.:
                    print(f'[SBC Shutdown] pending stage={_sbc_shutdown_stage}; dumping threads', flush=True)
                    try:
                        import faulthandler
                        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                    except (OSError, ValueError, RuntimeError):
                        pass
                    last_dump = now
            threading.Event().wait(.2)
    threading.Thread(target=probe, name='SBC-ShutdownProbe', daemon=True).start()


def persist_sbc_runtime_caches():
    """Use existing services only; persist the latest minute/VWAP state on every group exit."""
    success = True
    try:
        from ats.tdx_realtime_fetcher import TDXGlobalCachePool
        pool = TDXGlobalCachePool._instance
        if pool is not None:
            _trace_sbc_shutdown('market-cache')
            result = pool.flush_to_ramdisk(force=True, history_checkpoint=True)
            if result is False and getattr(pool, '_is_dirty', False):
                print('[SBC Launcher] 行情缓存仍为 dirty，退出保存未确认。')
                success = False
    except Exception as exc:
        print(f"[SBC Launcher] 行情缓存保存失败: {exc}")
        success = False
    try:
        from ats.intraday_strategy_engine import IntradayStrategyEngine
        engine = IntradayStrategyEngine._instance
        if engine is not None:
            _trace_sbc_shutdown('strategy-cache')
            if engine.save_intraday_cache(force=True) is False:
                print('[SBC Launcher] 策略缓存返回保存失败。')
                success = False
    except Exception as exc:
        print(f"[SBC Launcher] 策略缓存保存失败: {exc}")
        success = False
    return success


_sbc_maint_state = {
    "active_session_date": time.strftime("%Y-%m-%d"),
    "eod_trimmed_date": None,
    "eod_trim_in_progress": False,
    "started_monotonic": time.monotonic(),
    "saw_trading_session": False,
}


def run_sbc_memory_cleanup(full_eod: bool = True, tag: str = "SBC-Hold-EOD") -> dict:
    """
    执行 SBC 独立子进程内存瘦身与工作集归还，并返回端到端清理前后统计报告（严格零反向导入）。
    - full_eod=True ：落盘运行缓存 + 清理已加载的 TDXGlobalCachePool / Sina / tdx_data_Day / Codec / HotPool + WorkingSet 归还。
    - full_eod=False：盘中安全模式，仅清理已加载的易失模块缓存并执行 GC + WorkingSet 归还。
    """
    from sys_utils import (
        clear_loaded_heavy_caches,
        format_memory_cleanup_report,
        get_process_memory_mb,
        trim_process_working_set,
    )

    t0 = time.perf_counter()
    ws_before, priv_before = get_process_memory_mb()
    details = {}

    if full_eod:
        try:
            persisted = persist_sbc_runtime_caches()
            details["persisted"] = bool(persisted)
        except Exception:
            pass
        try:
            tdx_mod = sys.modules.get("ats.tdx_realtime_fetcher")
            pool_cls = getattr(tdx_mod, "TDXGlobalCachePool", None) if tdx_mod is not None else None
            pool = getattr(pool_cls, "_instance", None) if pool_cls is not None else None
            if pool is not None:
                if hasattr(pool, "trim_transient_caches"):
                    details["tdx_pool"] = int(pool.trim_transient_caches() or 0)
                else:
                    with pool._mutex:
                        pool._multi_day_df_cache.clear()
                        pool._quotes_cache.clear()
                        pool._kline_cache.clear()
        except Exception:
            pass

    try:
        loaded_details = clear_loaded_heavy_caches(
            include_sina=bool(full_eod),
            include_tdx_static=bool(full_eod),
            include_codec=True,
            include_hot_pool=True,
        )
        details.update(loaded_details)
    except Exception:
        pass

    trim_res = {}
    try:
        trim_res = trim_process_working_set(collect_gc=True, tag=tag) or {}
    except Exception:
        pass

    ws_after, priv_after = get_process_memory_mb()
    if ws_after <= 0.0 and trim_res.get("ws_after_mb"):
        ws_after = float(trim_res.get("ws_after_mb", 0.0))
    if priv_after <= 0.0 and trim_res.get("priv_after_mb"):
        priv_after = float(trim_res.get("priv_after_mb", 0.0))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    report = format_memory_cleanup_report(
        tag=tag,
        ws_before_mb=ws_before,
        ws_after_mb=ws_after,
        priv_before_mb=priv_before,
        priv_after_mb=priv_after,
        collected=int(trim_res.get("collected", 0)),
        trimmed=bool(trim_res.get("trimmed", False)),
        elapsed_ms=elapsed_ms,
        mode="全量瘦身" if full_eod else "盘中安全",
        details=details,
    )
    report["ok"] = True
    report["pid"] = os.getpid()
    try:
        print(report["log_line"], flush=True)
    except Exception:
        pass
    return report


def _poll_sbc_trim_request(req_path: Optional[str] = None, async_run: bool = True) -> bool:
    """消费 ATS 父进程下发的跨进程内存清理请求文件并回写统计结果 JSON。"""
    target_req = req_path or os.environ.get("ATS_SBC_TRIM_PATH")
    if not target_req or not os.path.isfile(target_req):
        return False
    if _sbc_maint_state.get("eod_trim_in_progress", False):
        return False
    try:
        with open(target_req, "r", encoding="utf-8") as fh:
            req = json.load(fh)
    except Exception:
        req = {}
    try:
        os.remove(target_req)
    except OSError:
        pass
    if not isinstance(req, dict):
        return False

    req_id = str(req.get("req_id") or "")
    full_eod = bool(req.get("full_eod", True))
    res_path = target_req + ".result.json"
    _sbc_maint_state["eod_trim_in_progress"] = True

    def _run_and_reply():
        try:
            tag = "SBC-Subproc-Trim" if full_eod else "SBC-Subproc-Live"
            report = run_sbc_memory_cleanup(full_eod=full_eod, tag=tag)
            if full_eod:
                from datetime import datetime as _dt
                _now_dt = _dt.now()
                if (_now_dt.hour * 100 + _now_dt.minute) >= 1535:
                    _sbc_maint_state["eod_trimmed_date"] = _now_dt.strftime("%Y-%m-%d")
                    _sbc_maint_state["saw_trading_session"] = False
            report["req_id"] = req_id
            tmp_res = res_path + ".tmp"
            with open(tmp_res, "w", encoding="utf-8") as out_fh:
                json.dump(report, out_fh, ensure_ascii=False)
            os.replace(tmp_res, res_path)
        except Exception as exc:
            print(f"[SBC Launcher] 响应跨进程内存清理异常: {exc}", flush=True)
        finally:
            _sbc_maint_state["eod_trim_in_progress"] = False

    if async_run:
        import threading as _threading
        _threading.Thread(target=_run_and_reply, name="SBC_IPC_MemTrim", daemon=True).start()
    else:
        _run_and_reply()
    return True


def _notify_open_sbc_windows_new_day() -> int:
    """在 Qt 主线程错峰通知所有已打开的 SBC 窗口刷新新交易日分时视图（避免跨夜残留昨日图表）。"""
    refreshed = 0
    try:
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QTimer
        from PyQt6.sip import isdeleted
        app_inst = QApplication.instance()
        if app_inst is None:
            return 0
        for idx, w in enumerate(list(QApplication.topLevelWidgets())):
            if isdeleted(w) or getattr(w, "_is_closing", False):
                continue
            if hasattr(w, "reload_chart") and callable(w.reload_chart):
                if hasattr(w, "_last_rendered_hash"):
                    w._last_rendered_hash = None
                if w.isVisible():
                    QTimer.singleShot(idx * 250, lambda win=w: (not isdeleted(win) and win.reload_chart(is_timer_tick=True)))
                    refreshed += 1
    except Exception:
        pass
    return refreshed


def sbc_24x7_maintenance_tick(state: Optional[dict] = None, now_dt=None, async_tdx_reset: bool = True) -> str:
    """
    --sbc-hold 24x7 盘后内存瘦身与次日交易日跨日维护：
    - 08:30+（交易日跨日）：触发 TDXGlobalCachePool 盘前滚动与 TDXRealtimeFetcher 断开重测，保留已打开窗口。
    - 15:35 后（非交易时段）：后台落盘缓存 + 清理临时大缓存 + gc.collect() + trim_process_working_set()，不阻塞 Qt 主线程。
    """
    from datetime import datetime as _dt
    dt_now = now_dt or _dt.now()
    today_str = dt_now.strftime("%Y-%m-%d")
    now_hm = dt_now.hour * 100 + dt_now.minute
    st = _sbc_maint_state if state is None else state

    try:
        from ats.tdx_realtime_fetcher import is_trading_time, TDXGlobalCachePool
        try:
            is_trading = bool(is_trading_time(dt_now)[0])
        except TypeError:
            is_trading = bool(is_trading_time()[0])
        is_trade_day = bool(TDXGlobalCachePool.is_trading_day(today_str))
    except Exception:
        is_trading = False
        is_trade_day = False

    if is_trading:
        st["saw_trading_session"] = True

    if now_hm >= 830 and is_trade_day and st.get("active_session_date") != today_str:
        def _do_premarket_reset():
            try:
                from ats.tdx_realtime_fetcher import TDXGlobalCachePool, TDXConnectionPoolFactory
                pool = TDXGlobalCachePool._instance
                if pool is not None:
                    pool.premarket_rollover_for_new_day(today_str)
                fetcher = TDXConnectionPoolFactory.get_fetcher()
                if fetcher is not None and hasattr(fetcher, "reset_for_new_trading_day"):
                    fetcher.reset_for_new_trading_day(retest=True)
            except Exception as exc:
                print(f"[SBC Launcher] 盘前 TDX 重置异常: {exc}")

        if async_tdx_reset:
            import threading as _threading
            _threading.Thread(target=_do_premarket_reset, name="SBC_Premarket_TDX_Reset", daemon=True).start()
        else:
            _do_premarket_reset()
        st["active_session_date"] = today_str
        st["eod_trimmed_date"] = None
        st["saw_trading_session"] = False
        _notify_open_sbc_windows_new_day()
        return "premarket_rollover"

    if (
        not is_trading
        and now_hm >= 1515
        and st.get("eod_trimmed_date") != today_str
        and not st.get("eod_trim_in_progress", False)
    ):
        from sys_utils import should_trigger_auto_eod_memory_cleanup
        should_trim, _ = should_trigger_auto_eod_memory_cleanup(
            started_at_monotonic=float(st.get("started_monotonic", 0.0)),
            saw_trading_session=bool(st.get("saw_trading_session", False)),
            ws_threshold_mb=350.0,
            priv_threshold_mb=450.0,
            min_uptime_sec=300.0,
        )
        if not should_trim:
            return "noop"
        st["eod_trim_in_progress"] = True

        def _do_eod_trim():
            try:
                run_sbc_memory_cleanup(full_eod=True, tag="SBC-Hold-EOD")
                st["eod_trimmed_date"] = today_str
                st["saw_trading_session"] = False
            finally:
                st["eod_trim_in_progress"] = False

        if async_tdx_reset:
            import threading as _threading
            _threading.Thread(target=_do_eod_trim, name="SBC_EOD_MemTrim", daemon=True).start()
        else:
            _do_eod_trim()
        return "eod_trimmed"

    return "noop"


def _request_app_quit_once(app):
    """确保 QApplication.quit() 在单次进程生命周期内至多触发一次，杜绝 aboutToQuit 递归栈溢出。"""
    if not app or app.property("_quit_called"):
        return
    app.setProperty("_quit_called", True)
    try:
        app.quit()
    except Exception:
        pass


def quit_and_save_all_sbc_windows(from_about_to_quit: bool = False):
    """【🛑 统一一键退出并持久化保存全部 SBC 窗口】
    支持：
    1. 操盘手按住 Alt 点击窗口右上角关闭 [X] 键；
    2. 点击窗口顶部工具栏 [🚪 退出保存] 按钮；
    3. 快捷键 Ctrl+Shift+Q 或 Alt+Escape；
    4. 终端收到 Ctrl+C (KeyboardInterrupt/SIGINT) 信号或 Windows 控制台关闭事件；
    自动判断当前是否处于持仓盯盘模式，执行精准的原子落盘并安全退出 Qt。
    """
    app = QApplication.instance()
    if app:
        app.setProperty("is_app_exiting", True)
        if from_about_to_quit:
            app.setProperty("_quit_called", True)
        if app.property("_has_saved_on_quit"):
            # 严禁在已保存或 aboutToQuit 回调内再次调用 app.quit()，
            # 否则 PyQt6 会同步重入 aboutToQuit 导致 Windows 1MB 主线程栈溢出 (0xC0000005)。
            return
        app.setProperty("_has_saved_on_quit", True)
        try:
            app.setQuitOnLastWindowClosed(False)
        except Exception:
            pass

    is_holdings_mode = (os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1")
    saved = True
    try:
        _trace_sbc_shutdown('layout-save')
        if is_holdings_mode:
            saved = save_launcher_holdings_windows(force=True, create_snapshot=False) is not False
        else:
            from ats.ui.intraday_strategy_dialog import save_all_open_sbc_windows
            save_all_open_sbc_windows()
    except Exception as e:
        print(f"[SBC Launcher] 退出持久化异常: {e}")
        saved = False

    if app:
        try:
            _trace_sbc_shutdown('windows-close')
            # app.quit() 只结束事件循环，不保证派发每个窗口的 closeEvent；
            # 逐个关闭，确保后台轮询器和窗口资源都完成清理。
            for window in list(app.topLevelWidgets()):
                if not isinstance(window, SBCIntradayChartDialog):
                    continue
                if getattr(window, "_sbc_alt_close_in_progress", False):
                    continue
                try:
                    window.close()
                except Exception as close_exc:
                    print(f"[SBC Launcher] 关闭窗口 {getattr(window, 'code', '--')} 异常: {close_exc}")
                    saved = False
            # 先停止窗口轮询与全局调度器，再保存缓存，避免保存期间后台线程继续拉取或写入行情任务。
            try:
                from ats.ui.intraday_strategy_dialog import SBCGlobalDispatcher
                if getattr(SBCGlobalDispatcher, "_instance", None) is not None:
                    SBCGlobalDispatcher._instance.stop()
            except Exception:
                pass
            saved = persist_sbc_runtime_caches() is not False and saved
            app.setProperty('_sbc_save_complete', saved)
            if not from_about_to_quit:
                _request_app_quit_once(app)
        except Exception:
            app.setProperty('_sbc_save_complete', False)
    else:
        persist_sbc_runtime_caches()


_win_console_ctrl_handler_ref = None


def _sbc_archive_recovery_path(code=None):
    """与 ATS 主进程分离；持仓组/单股各自恢复，避免共享 journal 互相覆盖。"""
    return os.environ.get('ATS_SBC_RECOVERY_PATH') or os.path.join(
        current_dir, 'datacsv', f'.sbc_{code or "holdings"}_archive_recovery.json.gz')


def _finish_sbc_packaged_shutdown(app, exit_code):
    """确认落盘后才允许打包解释器退出兜底，避免 executor atexit 长期阻塞。"""
    if not app.property('_sbc_save_complete'):
        print('[SBC Launcher] 退出保存未确认，不写入安全退出回执。', flush=True)
        return False
    try:
        from ats.ui.styles import flush_config_writer
        from ats.bounded_evaluation_store import evaluation_store
        _trace_sbc_shutdown('config-drain')
        if not flush_config_writer(timeout_sec=5.0):
            return False
        _trace_sbc_shutdown('archive-drain')
        if not evaluation_store.flush(timeout_sec=5.0, require_clean=True, force=True):
            _trace_sbc_shutdown('archive-recovery')
            if not evaluation_store.persist_recovery(_sbc_archive_recovery_path(), timeout_sec=5.0):
                print('[SBC Shutdown] 归档及恢复日志均未保存成功，不确认安全退出。', flush=True)
                return False
            print('[SBC Shutdown] 盘中归档延后，待归档记录已安全保存至 SBC 恢复日志。', flush=True)
        _trace_sbc_shutdown('multiprocessing-drain')
        try:
            import linkage_service
            if getattr(linkage_service, "global_manager", None) is not None:
                linkage_service.global_manager.stop()
        except Exception:
            pass
        from ats.shutdown import reap_multiprocessing_children
        if not reap_multiprocessing_children(time.monotonic() + 5.0):
            return False
        receipt = os.environ.get('ATS_SBC_SAVED_PATH')
        if receipt:
            with open(receipt, 'w', encoding='utf-8') as handle:
                handle.write('saved')
                handle.flush()
                os.fsync(handle.fileno())
        print('[SBC Launcher] 集中保存及配置归档已确认，准备退出。', flush=True)
        _trace_sbc_shutdown('done')
        from sys_utils import is_packaged_env
        if is_packaged_env() or os.environ.get('ATS_SBC_SUBPROCESS') == '1':
            from ats.shutdown import start_exit_watchdog
            start_exit_watchdog(timeout_seconds=1.5, exit_code=exit_code)
        return True
    except Exception as exc:
        print(f'[SBC Launcher] 退出收尾失败: {exc}', flush=True)
        return False

def _setup_signal_handlers():
    """💡 信号与异常处理器：双重捕获控制台 Ctrl+C (SIGINT)、SIGTERM、sys.excepthook 与 Windows 原生控制台事件，确保 100% 自动保存"""
    def _sig_handler(sig, frame):
        print("\n[SBC Launcher] 收到退出信号 (Ctrl+C)，正在自动保存持仓盯盘窗口...")
        try:
            quit_and_save_all_sbc_windows()
        except Exception as err:
            print(f"[SBC Launcher] 信号退出保存异常: {err}")
        app = QApplication.instance()
        if app:
            _request_app_quit_once(app)
        else:
            sys.exit(0)

    try:
        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _sig_handler)
    except Exception:
        pass

    # 💡 核心保护：自定义 sys.excepthook 拦截 Qt 槽函数（如 _check_hover、QTimer 等）中抛出的 KeyboardInterrupt
    # 严格禁止在 sys.excepthook 中抛出异常或调用 sys.exit()，否则 Python 会打印 "Error in sys.excepthook"！
    def _sbc_excepthook(exc_type, exc_val, exc_tb):
        try:
            if isinstance(exc_type, type) and issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
                print("\n[SBC Launcher] 捕获键盘中断/退出信号 (Ctrl+C)，已自动持久化保存持仓盯盘窗口。")
                try:
                    quit_and_save_all_sbc_windows()
                except Exception as err:
                    print(f"[SBC Launcher] 异常钩子持久化保存异常: {err}")
                app = QApplication.instance()
                if app:
                    _request_app_quit_once(app)
                return  # 直接返回，绝不 raise / sys.exit()，彻底杜绝 "Error in sys.excepthook"
            else:
                if sys.__excepthook__:
                    sys.__excepthook__(exc_type, exc_val, exc_tb)
                if sys.stderr is not None:
                    sys.stderr.flush()
                # Qt 回调异常只记录，不把单窗口故障升级为全部盯盘退出。
                if not issubclass(exc_type, Exception):
                    quit_and_save_all_sbc_windows()
        except Exception:
            pass

    sys.excepthook = _sbc_excepthook

    # 💡 Windows 原生控制台事件处理器：
    # 当操盘手按 Ctrl+C (CTRL_C_EVENT=0) 或 Ctrl+Break (CTRL_BREAK_EVENT=1) 时，返回 True，
    # 明确告知 Windows 系统此事件已由程序接管处理，让 Python 主线程通过 SIGINT 信号和 excepthook 正常保存退出，不要提前强杀！
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _console_ctrl_handler(ctrl_type):
                # 0=CTRL_C_EVENT, 1=CTRL_BREAK_EVENT, 2=CTRL_CLOSE_EVENT
                if ctrl_type in (0, 1):
                    # 返回 True：通知 Windows 不要强杀进程，由 Python 主线程正常落盘退出
                    return True
                elif ctrl_type == 2:
                    # 操盘手直接点 [X] 强行关闭控制台窗口，由 atexit 紧急兜底
                    try:
                        quit_and_save_all_sbc_windows()
                    except Exception:
                        pass
                    return True
                return False

            global _win_console_ctrl_handler_ref
            _win_console_ctrl_handler_ref = PHANDLER_ROUTINE(_console_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_console_ctrl_handler_ref, True)
        except Exception as e:
            print(f"[SBC Launcher] 注册 Windows 控制台处理器异常: {e}")


def get_launcher_history_snapshots() -> List[dict]:
    """【📂 获取最近保存的历史快照列表】最多 3 组"""
    cfg_path = _get_launcher_layout_cfg_path()
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            snapshots = data.get("recent_history_snapshots", [])
            if isinstance(snapshots, list):
                return snapshots
        except Exception:
            pass
    return []


def _snapshot_window_items(snapshot, period_modes=None):
    """Restore the full symbol list even when saved window metadata is partial."""
    unique = {}
    for item in snapshot.get("windows", []) or []:
        if not isinstance(item, dict):
            continue
        code = "".join(filter(str.isdigit, str(item.get("code", "")))).zfill(6)
        if len(code) == 6 and code != "000000":
            unique.setdefault(code, dict(item, code=code))
    for value in snapshot.get("codes", []) or []:
        code = "".join(filter(str.isdigit, str(value))).zfill(6)
        if len(code) == 6 and code != "000000" and code not in unique:
            unique[code] = dict(code=code, period_mode=(period_modes or {}).get(code, "10d"))
    return list(unique.values())


def _consume_restore_snapshot(snapshot_path=None):
    raw = os.environ.pop("SBC_RESTORE_SNAPSHOT", "null")
    if snapshot_path:
        try:
            with open(snapshot_path, "r", encoding="utf-8-sig") as handle:
                snapshot = json.load(handle)
            if isinstance(snapshot, dict):
                return snapshot
        except (OSError, ValueError) as exc:
            print(f"[SBC Launcher] 快照文件交接读取失败: {exc}")
    try:
        snapshot = json.loads(raw)
        return snapshot if isinstance(snapshot, dict) else None
    except (TypeError, ValueError):
        return None


def switch_to_history_snapshot(snapshot_idx: int) -> List[SBCIntradayChartDialog]:
    """【📂 运行时一键切换至指定的历史快照组】
    snapshot_idx: 1 (最新第 1 组), 2 (上一组), 3 (更早一组)
    1. 关闭不在该快照中的当前窗口；
    2. 打开/定位该快照中的所有窗口；
    3. 自动触发平铺重排与前台激活。
    """
    snapshots = get_launcher_history_snapshots()
    if not snapshots or snapshot_idx < 1 or snapshot_idx > len(snapshots):
        print(f"[SBC Launcher] ⚠ 历史快照 {snapshot_idx} 不存在 (当前共有 {len(snapshots)} 组)")
        return []

    target_snap = snapshots[snapshot_idx - 1]
    snap_time = target_snap.get("time", "未知时间")
    win_list = _snapshot_window_items(target_snap)
    if not win_list:
        return []

    target_codes = {str(item.get("code")).zfill(6) for item in win_list if item.get("code")}
    print(f"[SBC Launcher] 🚀 正在一键切换至快照 {snapshot_idx} (时间: {snap_time}): {list(target_codes)}...")

    # 1. 关闭不在目标快照中的窗口
    try:
        from PyQt6.sip import isdeleted
        for w in list(QApplication.topLevelWidgets()):
            if isinstance(w, SBCIntradayChartDialog) and not isdeleted(w):
                c = getattr(w, "code", None)
                if c:
                    c_clean = str(c).zfill(6)
                    if c_clean not in target_codes:
                        w.close()
    except Exception as e_close:
        print(f"[SBC Launcher] 关闭非快照窗口提示: {e_close}")

    # 2. 打开或激活目标快照窗口 (原来在什么位置排布就在什么位置排布，除非换行)
    opened = []
    screen_obj = QApplication.primaryScreen()
    sg = screen_obj.availableGeometry() if screen_obj else QRect(0, 0, 1920, 1080)
    prev_bottom = sg.top() + 12

    for item in win_list:
        c = item.get("code")
        if not c:
            continue
        p = item.get("period_mode", "10d")
        dlg = open_sbc_chart_dialog(None, code=c, period_mode=p)
        if dlg:
            dlg.show()
            gx, gy, gw, gh, prev_bottom = _calculate_safe_geometry_with_wrap(item, sg, prev_bottom)
            dlg.setGeometry(gx, gy, gw, gh)
            opened.append(dlg)

    # 3. 自动触发平铺重排 (保持原有显示位置顺序)
    if opened:
        rearrange_all_sbc_windows()
        print(f"[SBC Launcher] ✅ 成功切换至快照 {snapshot_idx}，已恢复并平铺 {len(opened)} 个盯盘窗口！")

    return opened


def restore_launcher_holdings_windows(snapshot_index: Optional[int] = None, snapshot_data: Optional[dict] = None, screen_count: Optional[int] = None) -> List[SBCIntradayChartDialog]:
    """【🚀 恢复持仓盯盘窗口】
    若指定 snapshot_index (1, 2, 3)，精准加载该组历史快照；
    未指定时优先从独立配置恢复未关闭标的，为空时自动从快照 1 灾备恢复。
    恢复位置遵循“原来在什么位置排布就在什么位置排布，除非换行”。
    """
    global _is_restoring_holdings
    if _is_restoring_holdings:
        return []
    _is_restoring_holdings = True
    app_inst = QApplication.instance()
    if app_inst:
        app_inst.setProperty("is_app_exiting", False)
        app_inst.setProperty("_has_saved_on_quit", False)
    restored = []
    cfg_path = _get_launcher_layout_cfg_path()
    has_initialized_config = False
    batch_pending = False

    def restore_in_batches(items, layout_data, auto_layout=False):
        nonlocal batch_pending
        unique = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            code = "".join(filter(str.isdigit, str(item.get("code", "")))).zfill(6)
            if len(code) == 6 and code != "000000":
                unique.setdefault(code, dict(item, code=code))
        items = list(unique.values())
        if not items:
            return
        _begin_sbc_startup_batch(cfg_path, layout_data)
        screen_obj = QApplication.primaryScreen()
        sg = screen_obj.availableGeometry() if screen_obj else QRect(0, 0, 1920, 1080)
        cursor = 0
        prev_bottom = sg.top() + 12
        finished = False
        app_inst = QApplication.instance()

        def finish():
            nonlocal finished, batch_pending
            global _is_restoring_holdings
            if finished:
                return
            finished = True
            batch_pending = False
            _end_sbc_startup_batch()
            if app_inst:
                try:
                    app_inst.aboutToQuit.disconnect(finish)
                except (TypeError, RuntimeError):
                    pass
            if auto_layout and restored:
                rearrange_all_sbc_windows(balance_across_screens=False)
                # 🛡️ 恢复完成仅持久化当前窗口坐标，明确禁止生成新历史快照！
                save_launcher_holdings_windows(force=True, create_snapshot=False)
            _is_restoring_holdings = False
            print(f"[SBC Launcher] 已完成恢复 {len(restored)} 个盯盘窗口")

        def restore_next():
            nonlocal cursor, prev_bottom, batch_pending
            if finished:
                return
            if app_inst and app_inst.property("is_app_exiting"):
                finish()
                return
            try:
                for _ in range(2):
                    if cursor >= len(items):
                        break
                    item = items[cursor]
                    cursor += 1
                    try:
                        dlg = open_sbc_chart_dialog(None, code=item["code"],
                                                    period_mode=item.get("period_mode", "10d"), record_open=False)
                        if dlg:
                            dlg.show()
                            gx, gy, gw, gh, prev_bottom = _calculate_safe_geometry_with_wrap(item, sg, prev_bottom)
                            dlg.setGeometry(gx, gy, gw, gh)
                            if "auto_strategy" in item:
                                target_auto = bool(item.get("auto_strategy"))
                                if hasattr(dlg, 'btn_auto_strategy') and dlg.btn_auto_strategy.isChecked() != target_auto:
                                    dlg.btn_auto_strategy.setChecked(target_auto)
                                    if hasattr(dlg, '_toggle_auto_strategy'):
                                        dlg._toggle_auto_strategy()
                            if "eval_r" in item:
                                target_eval = bool(item.get("eval_r"))
                                eval_btn = getattr(dlg, 'btn_eval_r', None)
                                if eval_btn and (("开" in eval_btn.text()) != target_eval):
                                    if hasattr(dlg, '_on_eval_r_clicked'):
                                        dlg._on_eval_r_clicked(toggle=True)
                            if "kline_source" in item:
                                target_src = str(item.get("kline_source", "tdd"))
                                if hasattr(dlg, 'set_kline_source'):
                                    dlg.set_kline_source(target_src, reload=False, save=False)
                            if "show_info_hud" in item:
                                target_hud = bool(item.get("show_info_hud", True))
                                if hasattr(dlg, 'set_show_info_hud'):
                                    dlg.set_show_info_hud(target_hud, save=False)
                            if "log_visible" in item:
                                target_log = bool(item.get("log_visible"))
                                if hasattr(dlg, 'log_box'):
                                    dlg.log_box.setVisible(target_log)
                            restored.append(dlg)
                    except Exception as exc:
                        print(f"[SBC Launcher] 恢复窗口失败 {item['code']}: {exc}")
                if cursor < len(items):
                    batch_pending = True
                    QTimer.singleShot(0, restore_next)
                else:
                    finish()
            except Exception as exc:
                finish()
                print(f"[SBC Launcher] 分批恢复中止: {exc}")

        if app_inst:
            app_inst.aboutToQuit.connect(finish)
        restore_next()
    try:
        if os.path.exists(cfg_path) or snapshot_data is not None:
            try:
                data = {}
                if os.path.exists(cfg_path):
                    try:
                        with open(cfg_path, "r", encoding="utf-8-sig") as f:
                            data = json.load(f)
                        if not isinstance(data, dict):
                            data = {}
                    except (OSError, ValueError) as exc:
                        print(f"[SBC Launcher] 配置读取失败，继续使用已选快照: {cfg_path}: {exc}")
                has_initialized_config = bool(snapshot_data is not None or data.get("initialized", False) or "sbc_holdings_windows" in data or "sbc_open_windows" in data)
                snapshots = data.get("recent_history_snapshots", [])

                win_list = []
                if snapshot_data is not None:
                    snap = snapshot_data
                    win_list = _snapshot_window_items(snap, data.get("sbc_period_modes", {}))
                    snap_time = snap.get("time", "指定快照")
                    print(f"[SBC Launcher] 操盘手指定加载快照 ({snap_time})，共 {len(win_list)} 个窗口...")
                elif snapshot_index is not None:
                    cur_sc = screen_count or get_sbc_screen_count()
                    group_data = data.get(f"screen_group_{cur_sc}", {})
                    snap = group_data.get(f"snapshot_{snapshot_index}")
                    if not snap and isinstance(snapshots, list) and 1 <= snapshot_index <= len(snapshots):
                        snap = snapshots[snapshot_index - 1]
                    if not snap:
                        # 扫描其他屏幕组
                        for sc_i in (3, 2, 1):
                            cand_g = data.get(f"screen_group_{sc_i}", {})
                            if f"snapshot_{snapshot_index}" in cand_g:
                                snap = cand_g[f"snapshot_{snapshot_index}"]
                                break
                    if snap:
                        win_list = _snapshot_window_items(snap, data.get("sbc_period_modes", {}))
                        snap_time = snap.get("time", "历史快照")
                        print(f"[SBC Launcher] 操盘手指定加载第 {snapshot_index} 组历史快照 ({snap_time})，共 {len(win_list)} 个窗口...")
                else:
                    win_list = data.get("sbc_holdings_windows") or data.get("sbc_open_windows") or []
                    # 💡 灾备兜底：若当前 win_list 为空，优先从 recent_history_snapshots[0] 历史快照提取
                    if not win_list:
                        if snapshots and isinstance(snapshots, list) and isinstance(snapshots[0], dict):
                            snap_win_list = _snapshot_window_items(snapshots[0], data.get("sbc_period_modes", {}))
                            if snap_win_list:
                                win_list = snap_win_list
                                snap_time = snapshots[0].get("time", "历史快照")
                                print(f"[SBC Launcher] 当前盯盘配置为空，已自动从最近历史快照 ({snap_time}) 灾备回退恢复 {len(win_list)} 个窗口！")

                needs_layout = any(isinstance(item, dict) and
                                   ("x" not in item or "y" not in item) for item in win_list)
                restore_in_batches(win_list, data, auto_layout=needs_layout)
            except Exception as e:
                print(f"[SBC Launcher] 读取历史盯盘配置异常: {e}")

        # 💡 只有在配置文件彻底不存在且未曾初始化过时，才自动从当前真实持仓标的启动盯盘
        # 一旦操盘手曾启动并手动增减过标的，严禁在恢复时擅自把用户关闭的股票重新拉出来！
        if not restored and not batch_pending and not has_initialized_config:
            holdings = _get_current_holding_codes()
            if holdings:
                print(f"[SBC Launcher] 初次启动无历史配置，自动为当前 {len(holdings)} 只持仓股启动独立盯盘窗口...")
                restore_in_batches([{"code": code, "period_mode": "10d"} for code in holdings], {}, auto_layout=True)
    finally:
        if not batch_pending:
            _is_restoring_holdings = False

    return restored


def main():
    _start_sbc_shutdown_probe()
    import signal
    import argparse
    parser = argparse.ArgumentParser(
        description="SBC 实盘分时看盘工具（独立窗口模式）",
        epilog=(
            "示例: python run_sbc.py --sbc 600000 10d\n"
            "      python run_ats.py --hold\n"
            "      python run_ats.py --sbc 600000 1d"
        ),
    )
    parser.add_argument("--sbc", action="store_true", help="单独启动 SBC 指定股票窗口")
    parser.add_argument(
        "--sbc-hold", "--hold-sbc", "--hold",
        dest="holdings", action="store_true", help="单独启动 SBC 持仓窗口组",
    )
    parser.add_argument("--snapshot", "-s", type=int, help="持仓模式下加载指定历史快照组")
    parser.add_argument("--snapshot-file", help="父进程传入的冻结快照文件")
    parser.add_argument("--code", "-c", dest="code", help="指定 6 位股票代码")
    parser.add_argument("stock_code", nargs="?", help="指定 6 位股票代码（兼容位置参数）")
    parser.add_argument("period", nargs="?", default="10d", help="初始周期，例如 1d、5d、10d（默认 10d）")
    args = parser.parse_args(sys.argv[1:])

    cli_code = args.code or args.stock_code
    period = args.period
    is_holdings_mode = args.holdings
    snapshot_idx = args.snapshot

    if not cli_code:
        is_holdings_mode = True

    if is_holdings_mode:
        # 💡 核心持久化隔离：明确重定向持久化路径到持仓专用配置文件，并标记为持仓盯盘启动器
        os.environ["SBC_LAYOUT_CONFIG_PATH"] = _get_launcher_layout_cfg_path()
        os.environ["SBC_IS_HOLDINGS_LAUNCHER"] = "1"

    os.environ['ATS_SBC_RECOVERY_PATH'] = _sbc_archive_recovery_path(cli_code if not is_holdings_mode else None)
    from ats.bounded_evaluation_store import evaluation_store
    restored_archives = evaluation_store.restore_recovery(os.environ['ATS_SBC_RECOVERY_PATH'])
    if restored_archives:
        print(f'[SBC Shutdown] 已恢复 {restored_archives} 项上次待归档记录。', flush=True)

    # 行情服务检测可能涉及进程探测和启动；与首帧绘制并行进行。
    def _ensure_backend():
        try:
            ensure_backend_tk_running()
        except Exception as e:
            print(f"[SBC Launcher] 检查行情服务警告: {e}")

    threading.Thread(target=_ensure_backend, name="sbc-backend-start", daemon=True).start()

    # --sbc 等 ATS 专用启动参数已解析，Qt 仅接收程序名，避免把它们误作 Qt 选项。
    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(True)

    def _notify_launcher_closed():
        # 打包进程可能仍在清理线程/bootloader；窗口状态不应等待进程句柄退出。
        closed_path = os.environ.get("ATS_SBC_CLOSED_PATH")
        if closed_path:
            try:
                with open(closed_path, "w", encoding="utf-8") as status_file:
                    status_file.write("closed")
            except OSError as err:
                print(f"[SBC Launcher] 退出状态通知失败: {err}")

    app.lastWindowClosed.connect(_notify_launcher_closed)
    app.aboutToQuit.connect(_notify_launcher_closed)

    # 💡 设置全局暗黑调色板与 QToolTip 样式，确保独立进程中所有 ToolTip 呈现高质感暗黑金融配色
    try:
        from ats.ui.styles import apply_dark_tooltip_palette
        apply_dark_tooltip_palette(app)
        app.setStyleSheet((app.styleSheet() or "") + """
            QToolTip {
                background-color: #14141f;
                color: #f1f5f9;
                border: 1px solid #38bdf8;
                border-radius: 4px;
                padding: 6px 10px;
                font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
                font-size: 9pt;
                font-weight: normal;
            }
        """)
    except Exception:
        pass

    # 💡 注册 atexit 底层兜底：无论 Python 进程以何种方式终止，退出时均尝试落盘
    import atexit
    atexit.register(quit_and_save_all_sbc_windows)

    # 💡 核心特性：退出时自动独立持久化保存所有盯盘窗口 (双重保险: aboutToQuit + atexit)
    def _on_app_about_to_quit():
        try:
            quit_and_save_all_sbc_windows(from_about_to_quit=True)
        except Exception as err:
            print(f"[SBC Launcher] 退出持久化警告: {err}")

    app.aboutToQuit.connect(_on_app_about_to_quit)
    _setup_signal_handlers()

    # 💡 心跳定时器与孤儿进程自动守护 (P0)：
    # 1. 在 Windows 下定期让 Python 解释器获得 GIL 响应 SIGINT/Ctrl+C；
    # 2. 定期检测父进程 (ATS_MAIN_PID) 存活性，若父进程已退出，自动持久化保存并安全退出，绝不残留后台孤儿进程！
    parent_pid_str = os.environ.get("ATS_MAIN_PID")
    _parent_pid = int(parent_pid_str) if (parent_pid_str and parent_pid_str.isdigit()) else None

    def _on_keep_alive_and_orphan_check():
        request_path = os.environ.get('ATS_SBC_SHUTDOWN_PATH')
        if request_path and os.path.isfile(request_path):
            for _t in (_keep_alive_timer, _sbc_maint_timer):
                try:
                    _t.stop()
                except Exception:
                    pass
            quit_and_save_all_sbc_windows()
            return
        _poll_sbc_trim_request()
        if _parent_pid:
            try:
                if sys.platform == "win32":
                    import ctypes
                    kernel32 = ctypes.windll.kernel32
                    kernel32.OpenProcess.restype = ctypes.c_void_p
                    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                    SYNCHRONIZE = 0x00100000
                    h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, _parent_pid)
                    parent_exited = not h_proc
                    if h_proc:
                        try:
                            parent_exited = kernel32.WaitForSingleObject(h_proc, 0) == 0
                        finally:
                            kernel32.CloseHandle(h_proc)
                    if parent_exited:
                        print(f"\n[SBC Launcher] 探针检测到父进程 (PID={_parent_pid}) 已关闭，自动保存持仓盯盘并退出...")
                        quit_and_save_all_sbc_windows()
                        _request_app_quit_once(QApplication.instance())
                else:
                    os.kill(_parent_pid, 0)
            except Exception:
                print(f"\n[SBC Launcher] 父进程已终止，自动安全保存并退出...")
                quit_and_save_all_sbc_windows()
                _request_app_quit_once(QApplication.instance())

    def _sbc_adaptive_ms(t_ms: int, s_ms: int, l_ms: int) -> int:
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            return int(_pmb_ms(t_ms, s_ms, l_ms))
        except Exception:
            return t_ms

    _keep_alive_timer = QTimer()
    try:
        from PyQt6.QtCore import Qt as _Qt
        _keep_alive_timer.setTimerType(_Qt.TimerType.CoarseTimer)
    except Exception:
        pass

    def _keep_alive_tick():
        _on_keep_alive_and_orphan_check()
        _target_ms = _sbc_adaptive_ms(500, 2000, 10000)
        if _keep_alive_timer.interval() != _target_ms:
            _keep_alive_timer.setInterval(_target_ms)

    _keep_alive_timer.timeout.connect(_keep_alive_tick)
    _keep_alive_timer.start(_sbc_adaptive_ms(500, 2000, 10000))

    _sbc_maint_timer = QTimer()
    try:
        from PyQt6.QtCore import Qt as _Qt
        _sbc_maint_timer.setTimerType(_Qt.TimerType.VeryCoarseTimer)
    except Exception:
        pass

    def _sbc_maint_tick():
        sbc_24x7_maintenance_tick()
        _target_ms = _sbc_adaptive_ms(60000, 120000, 300000)
        if _sbc_maint_timer.interval() != _target_ms:
            _sbc_maint_timer.setInterval(_target_ms)

    _sbc_maint_timer.timeout.connect(_sbc_maint_tick)
    _sbc_maint_timer.start(_sbc_adaptive_ms(60000, 120000, 300000))

    if cli_code:
        print(f"[SBC Launcher] 启动指定 SBC 实盘分时窗口: 标的代码={cli_code}, 初始周期={period}")
        window = open_sbc_chart_dialog(code=cli_code, period_mode=period)
        if window:
            window.show()
    else:
        # 💡 无参启动：专门用来盯持仓的盘 (支持通过 --snapshot N 指定加载哪一组历史快照)
        selected_snapshot = _consume_restore_snapshot(args.snapshot_file)
        print(f"[SBC Launcher] 恢复入口: snapshot={snapshot_idx}, "
              f"payload_codes={len(selected_snapshot.get('codes', [])) if selected_snapshot else 0}, "
              f"config={_get_launcher_layout_cfg_path()}")
        restored = restore_launcher_holdings_windows(snapshot_index=snapshot_idx, snapshot_data=selected_snapshot)
        if not restored and not _is_restoring_holdings:
            if snapshot_idx is not None or args.snapshot_file or selected_snapshot is not None:
                from PyQt6.QtWidgets import QMessageBox
                QMessageBox.warning(None, "盯盘快照恢复失败",
                                    "未能创建所选快照的窗口。请检查 SBC 子进程日志中的具体异常。")
                sys.exit(1)
            # 无持仓和可恢复快照时使用用户持久化的默认股票代码。
            code = get_sbc_default_code()
            period = "10d"
            print(f"[SBC Launcher] 无持仓与历史记录，启动默认 SBC 窗口: 标的代码={code}, 周期={period}")
            window = open_sbc_chart_dialog(code=code, period_mode=period)
            if window:
                window.show()
        else:
            codes_str = ", ".join(getattr(d, 'code', '') for d in restored)
            print(f"[SBC Launcher] 已启动分批恢复，当前显示 {len(restored)} 个持仓盯盘窗口: [{codes_str}]")

    exit_code = 0
    try:
        exit_code = app.exec()
    except KeyboardInterrupt:
        print("\n[SBC Launcher] 捕获键盘中断 (Ctrl+C)，已自动持久化保存盯盘窗口。")
        quit_and_save_all_sbc_windows()
        exit_code = 0
    except (SystemExit, BaseException) as e:
        quit_and_save_all_sbc_windows()
        if isinstance(e, SystemExit):
            exit_code = e.code if isinstance(e.code, int) else 0
        else:
            exit_code = 0
    finally:
        try:
            quit_and_save_all_sbc_windows()
        except Exception:
            pass

    if not _finish_sbc_packaged_shutdown(app, exit_code):
        exit_code = 1
    elif os.name == "nt":
        # The isolated SBC process has saved its state. Avoid native Qt teardown
        # crashing before the exit watchdog can run, as in the ATS entry point.
        import logging
        logging.shutdown()
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                try:
                    stream.flush()
                except (OSError, ValueError):
                    pass
        os._exit(exit_code)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

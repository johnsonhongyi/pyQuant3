# -*- coding: utf-8 -*-
"""
ATS Window Manager (多窗口独立快照管理与多显示器防覆盖引擎)
对齐 Tkinter 3 槽位快照体系，全面支持：
1. 3 个独立槽位 (slot 1, 2, 3) 覆盖保存与元信息追踪 (年月日、时间戳、窗口数量)
2. 全量 ATS 窗口状态物理持久化至 window_config.json
3. 多显示器切换边界智能校准 (Screen Clamping)，彻底消除拔插副屏/换屏导致的窗口被覆盖和越界消失
4. 恢复时级联错峰展开 (Cascade Anti-Overlap) 与前台置顶唤醒 (showNormal, raise_, activateWindow)
"""

import os
import json
import time
from typing import Any, Optional, Tuple, Dict, List

from PyQt6.QtWidgets import QApplication, QWidget, QDialog, QMainWindow, QMenu
from PyQt6.QtCore import Qt, QPoint, QRect, QTimer
from PyQt6.QtGui import QAction

from sys_utils import get_app_root, get_conf_path
from logger_utils import LoggerFactory
from tk_gui_modules.magnetic_dock import QtMagneticDockAdapter

logger = LoggerFactory.getLogger("ATS.WindowManager")


def _safe_isdeleted(obj: Any) -> bool:
    """安全检查 Qt C++ 底层对象是否已被销毁 (防御普通对象与 Mock 场景)"""
    if obj is None:
        return True
    try:
        from PyQt6.sip import isdeleted, simplewrapper
        if isinstance(obj, simplewrapper):
            return isdeleted(obj)
    except Exception:
        pass
    return False


def get_ordered_screens() -> List[Any]:
    """
    获取当前系统全部物理屏幕列表并按拓扑结构统一规范化排序。
    主显示器 (Primary Screen) 始终位于首位 (Index 0)，其余副屏按物理空间位置 (先 X 从左到右，再 Y 从上到下) 稳定排序。
    """
    screens = QApplication.screens()
    if not screens:
        return []
    primary = QApplication.primaryScreen()
    ordered = []
    if primary and primary in screens:
        ordered.append(primary)
    others = [s for s in screens if s != primary]
    try:
        others.sort(key=lambda s: (s.geometry().x(), s.geometry().y()))
    except Exception:
        pass
    ordered.extend(others)
    return ordered


class ATSWindowManager:
    """ATS 多窗口独立快照管理器 (单例)"""
    _instance: Optional["ATSWindowManager"] = None

    @classmethod
    def get_instance(cls) -> "ATSWindowManager":
        if cls._instance is None:
            cls._instance = ATSWindowManager()
        return cls._instance

    def __init__(self):
        self._config_file = self._resolve_config_file()

    def _resolve_config_file(self) -> str:
        """获取 window_config.json 物理路径"""
        base_dir = get_app_root()
        path = get_conf_path("window_config.json", base_dir)
        if not path:
            path = os.path.join(base_dir, "window_config.json")
        return str(path)

    def _get_dpi_scale_config_files(self) -> List[str]:
        """获取当前以及高分屏 DPI 缩放下的对应配置文件列表"""
        files = [self._config_file]
        base, filename = os.path.split(self._config_file)
        scale2_path = os.path.join(base, "scale2_window_config.json")
        if scale2_path not in files:
            files.append(scale2_path)
        return files

    def get_current_screen_count(self) -> int:
        """获取当前系统检测到的物理屏幕总数 (最少识别为 1 屏)"""
        screens = QApplication.screens()
        return max(1, len(screens)) if screens else 1

    def get_screen_topology_summary(self) -> str:
        """获取当前多屏幕环境友好概括文本 (如 '3 屏环境 (3个屏幕)')"""
        cnt = self.get_current_screen_count()
        return f"{cnt} 屏环境 (检测到 {cnt} 个物理屏幕)"

    def get_snapshot_slots_info(self, screen_count: Optional[int] = None) -> Dict[int, Dict[str, Any]]:
        """
        获取指定屏幕组 (默认当前物理屏幕数) 下的 3 个手动快照槽位标记信息。
        返回: {1: {...}, 2: {...}, 3: {...}}
        """
        sc = screen_count if (screen_count is not None and screen_count > 0) else self.get_current_screen_count()
        data = {}
        if os.path.exists(self._config_file):
            try:
                with open(self._config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                logger.warning(f"[get_snapshot_slots_info] 读取失败: {e}")

        # 优先从该屏幕隔离组中提取 (例如 ats_screen_group_3)
        group_key = f"ats_screen_group_{sc}"
        group_data = data.get(group_key, {}) if isinstance(data.get(group_key), dict) else {}

        slots_info: Dict[int, Dict[str, Any]] = {}
        for slot in (1, 2, 3):
            # 1. 优先读取当前屏幕组专属槽位
            snapshot = group_data.get(f"snapshot_{slot}")
            
            # 2. 兼容回退：若该屏幕组为空且当前屏幕数等于系统快照记录的屏幕数，或未分组的旧快照
            if not snapshot:
                key = f"ats_manual_snapshot_{slot}"
                old_snap = data.get(key)
                if isinstance(old_snap, dict) and "windows" in old_snap:
                    # 检查旧快照记录的屏幕数是否匹配当前 sc (或当 sc==1 时兼容)
                    snap_sc = old_snap.get("screen_count", len(old_snap.get("screens", [])))
                    if snap_sc == sc or (snap_sc == 0 and sc == 1) or (not group_data and slot == 1):
                        snapshot = old_snap
            if not snapshot and not group_data:
                tk_key = f"manual_snapshot_{slot}"
                snapshot = data.get(tk_key)
            if not snapshot and slot == 1 and not group_data and "manual_snapshot" in data:
                compat_snap = data["manual_snapshot"]
                if isinstance(compat_snap, dict) and "windows" in compat_snap:
                    snapshot = compat_snap

            if isinstance(snapshot, dict) and "windows" in snapshot:
                date_ymd = snapshot.get("date_ymd", "")
                if not date_ymd:
                    time_str = str(snapshot.get("time_str", ""))
                    date_ymd = time_str[:10] if len(time_str) >= 10 else ""
                win_count = len(snapshot.get("windows", {}))
                recorded_sc = snapshot.get("screen_count", sc)
                slots_info[slot] = {
                    "slot": slot,
                    "screen_count": recorded_sc,
                    "exists": True,
                    "date_ymd": date_ymd,
                    "window_count": win_count,
                    "summary": f"{recorded_sc}屏 {date_ymd} ({win_count}个窗口)" if date_ymd else f"({win_count}个窗口)",
                    "label": f"槽位 {slot}: {date_ymd} ({win_count}个窗口)" if date_ymd else f"槽位 {slot}: ({win_count}个窗口)",
                    "snapshot": snapshot
                }
            else:
                slots_info[slot] = {
                    "slot": slot,
                    "screen_count": sc,
                    "exists": False,
                    "date_ymd": "",
                    "window_count": 0,
                    "summary": "空 / 未保存",
                    "label": f"槽位 {slot}: [空 / 未保存]",
                    "snapshot": None
                }

        return slots_info

    def get_all_screen_groups_summary(self) -> Dict[int, Dict[int, Dict[str, Any]]]:
        """扫描所有已保存的不同屏幕组 (如 3 屏、2 屏、1 屏等)，返回 {screen_count: {slot: info}}"""
        data = {}
        if os.path.exists(self._config_file):
            try:
                with open(self._config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                pass
        groups = {}
        # 扫描 1 到 5 屏
        for sc in range(1, 6):
            slots = self.get_snapshot_slots_info(screen_count=sc)
            if any(info.get("exists") for info in slots.values()):
                groups[sc] = slots
        # 保证当前屏幕组始终在结果中，即使暂未保存
        cur_sc = self.get_current_screen_count()
        if cur_sc not in groups:
            groups[cur_sc] = self.get_snapshot_slots_info(screen_count=cur_sc)
        return groups

    def get_snapshot_tooltip_text(self, action_prefix: str = "📍 手动保存全量快照") -> str:
        """生成鼠标悬停 ToolTip 提示文本 (展示当前识别出的多屏幕及对应的 3 槽位)"""
        try:
            sc = self.get_current_screen_count()
            slots = self.get_snapshot_slots_info(screen_count=sc)
            lines = [f"{action_prefix}（当前 {sc} 屏环境，提供3个独立槽位）："]
            for s in (1, 2, 3):
                info = slots.get(s, {})
                if info.get("exists"):
                    lines.append(f"  • {sc}屏-槽位 {s}: {info.get('date_ymd', '')} ({info.get('window_count', 0)}个窗口)")
                else:
                    lines.append(f"  • {sc}屏-槽位 {s}: [空 / 未保存]")
            lines.append(f"（点击弹出菜单，可多组持久化保存与跨屏幕恢复）")
            return "\n".join(lines)
        except Exception:
            return f"{action_prefix}（多屏幕识别，提供每组3个槽位）"

    def collect_all_ats_windows(self, main_window: Optional[Any] = None) -> Dict[str, Any]:
        """
        全量收集当前所有打开且有效的 ATS 顶级窗口、监控看板与详情弹窗。
        返回: {window_key: window_instance}
        """
        windows: Dict[str, Any] = {}

        # 1. 主窗口
        if main_window is not None and not _safe_isdeleted(main_window):
            windows["ats_main_window"] = main_window
        else:
            app = QApplication.instance()
            if app and hasattr(app, "main_window") and app.main_window and not _safe_isdeleted(app.main_window):
                windows["ats_main_window"] = app.main_window

        mw = windows.get("ats_main_window")

        # 2. 收集主窗口引用的各个独立子看板
        if mw:
            # 2.1 龙头中枢监控
            dmd = getattr(mw, "dragon_monitor_dialog", None)
            if dmd and not _safe_isdeleted(dmd) and (dmd.isVisible() or getattr(dmd, "is_hidden_state", False)):
                windows["dragon_leader_monitor_dialog"] = dmd

            # 2.2 每日涨停与天梯看板
            zt = getattr(mw, "daily_limit_up_dialog", None)
            if zt and not _safe_isdeleted(zt) and (zt.isVisible() or getattr(zt, "is_hidden_state", False)):
                windows["daily_limit_up_dialog"] = zt

            # 2.3 Top 3 强势板块跟单榜
            hot = getattr(mw, "hot_sector_dialog", None)
            if hot and not _safe_isdeleted(hot) and (hot.isVisible() or getattr(hot, "is_hidden_state", False)):
                windows["hot_sector_leaderboard_dialog"] = hot

            # 2.4 个股多维全景详情弹窗
            detail = getattr(mw, "_detail_dialog", None)
            if detail and not _safe_isdeleted(detail) and (detail.isVisible() or getattr(detail, "is_hidden_state", False)):
                windows["stock_detail_dialog"] = detail

            # 2.5 板块成分股明细弹窗
            sdetail = getattr(mw, "_sector_detail_dialog", None)
            if sdetail and not _safe_isdeleted(sdetail) and sdetail.isVisible():
                windows["sector_detail_dialog"] = sdetail

            # 2.6 板块轮动深挖工作台
            miner = getattr(mw, "_sector_rotation_miner_win", None)
            if miner and not _safe_isdeleted(miner) and (miner.isVisible() or getattr(miner, "is_hidden_state", False)):
                windows["sector_rotation_miner_dialog"] = miner

            watchlist = getattr(mw, "_tdx_watchlist_dialog", None)
            if watchlist and not _safe_isdeleted(watchlist) and watchlist.is_open_for_restore():
                windows["tdx_watchlist_dialog"] = watchlist

            # 2.7 涨跌分布个股明细窗口列表
            dist_chart = getattr(mw, "dist_chart", None)
            if dist_chart and hasattr(dist_chart, "_active_dialogs"):
                for idx, d in enumerate(dist_chart._active_dialogs):
                    if d and not _safe_isdeleted(d) and (d.isVisible() or getattr(d, "is_hidden_state", False)):
                        windows[f"distribution_detail_dialog_{idx}"] = d

            # 2.8 分时阶梯策略独立盯盘窗口
            ladder_win = getattr(mw, "ladder_monitor_win", None)
            if ladder_win and not _safe_isdeleted(ladder_win) and ladder_win.isVisible():
                windows["ladder_monitor_win"] = ladder_win

            # 2.9 IPC 诊断中心
            ipc_win = getattr(mw, "_ipc_tester_win", None)
            if ipc_win and not _safe_isdeleted(ipc_win) and ipc_win.isVisible():
                windows["ipc_tester_dialog"] = ipc_win

            # 2.10 收益曲线独立弹窗
            eq_win = getattr(mw, "_equity_pop_dialog", None)
            if eq_win and not _safe_isdeleted(eq_win) and eq_win.isVisible():
                windows["equity_pop_dialog"] = eq_win

            # 2.11 实盘决策与持仓作战总台（独立窗口 + 磁吸隐藏态）
            cc_dlg = getattr(mw, "_command_center_dlg", None)
            if cc_dlg and not _safe_isdeleted(cc_dlg) and (cc_dlg.isVisible() or getattr(cc_dlg, "is_hidden_state", False)):
                windows["command_center_dialog"] = cc_dlg

        # 3. 模块级单例独立窗口
        # 3.1 全球外盘看板
        try:
            from ats.ui import global_market_dialog as gmd
            if hasattr(gmd, "_dialog_instance") and gmd._dialog_instance and not _safe_isdeleted(gmd._dialog_instance):
                if gmd._dialog_instance.isVisible():
                    windows["global_market_dialog"] = gmd._dialog_instance
        except Exception:
            pass

        # 3.2 多周期联动策略筛选器
        try:
            from ats.ui import multi_period_dialog as mpd
            if hasattr(mpd, "_dialog_instance") and mpd._dialog_instance and not _safe_isdeleted(mpd._dialog_instance):
                if mpd._dialog_instance.isVisible():
                    windows["multi_period_dialog"] = mpd._dialog_instance
        except Exception:
            pass

        # 3.3 SBC 独立分时走势图窗口列表
        try:
            from ats.ui import intraday_strategy_dialog as isd
            if hasattr(isd, "_active_sbc_windows") and isinstance(isd._active_sbc_windows, dict):
                for code, win in isd._active_sbc_windows.items():
                    if win and not _safe_isdeleted(win) and (win.isVisible() or getattr(win, "is_hidden_state", False)):
                        windows[f"sbc_dialog_{code}"] = win
        except Exception:
            pass

        # 3.4 全市场融合梯度监视器
        try:
            from ats.ui import fusion_ladder_dialog as fld
            if hasattr(fld, "_INSTANCE") and fld._INSTANCE and not _safe_isdeleted(fld._INSTANCE):
                if fld._INSTANCE.isVisible() or getattr(fld._INSTANCE, "is_hidden_state", False):
                    windows["fusion_ladder_dialog"] = fld._INSTANCE
        except Exception:
            pass

        # 3.5 次日异动候选池独立窗口
        try:
            from ats.ui import next_day_watch_dialog as ndwd
            nd_inst = getattr(ndwd.NextDayAnomalyWatchDialog, "_instance", None) if hasattr(ndwd, "NextDayAnomalyWatchDialog") else None
            if nd_inst and not _safe_isdeleted(nd_inst) and nd_inst.isVisible():
                windows["next_day_watch_dialog"] = nd_inst
        except Exception:
            pass

        # 4. 全局扫描 topLevelWidgets，查漏补缺任意其他未注册的可见顶层独立窗口
        try:
            for w in QApplication.topLevelWidgets():
                if not w or _safe_isdeleted(w) or not w.isWindow() or not w.isVisible():
                    continue
                if getattr(w, "_is_magnetic_dock_handle", False) is True:
                    continue
                # 排除系统菜单、悬浮提示框等无标题栏弹层
                w_type = w.windowType()
                if w_type in (Qt.WindowType.ToolTip, Qt.WindowType.Popup):
                    continue
                if w in windows.values():
                    continue

                obj_name = w.objectName()
                cls_name = w.__class__.__name__
                # 排除瞬态气泡通知窗口，避免污染持久化快照
                if cls_name in ("InAppToastWidget",):
                    continue
                if not obj_name:
                    obj_name = cls_name
                key = f"qt_win_{obj_name}_{id(w)}"
                windows[key] = w
        except Exception as e:
            logger.warning(f"[collect_all_ats_windows] 扫描 topLevelWidgets 异常: {e}")

        return windows

    def save_snapshot(self, slot: int = 1, main_window: Optional[Any] = None, target_screen_count: Optional[int] = None) -> Dict[str, Any]:
        """
        手动保存快照：全面持久化当前所有打开并关联的 ATS 窗口位置、几何与多显示器分布状态。
        支持按不同屏幕数量进行多组持久化 (每组 3 个槽位)，同时向后兼容通用槽位，原子写盘。
        """
        slot = max(1, min(3, int(slot)))
        ordered_screens = get_ordered_screens()
        cur_sc = len(ordered_screens) if ordered_screens else 1
        target_sc = int(target_screen_count) if (target_screen_count is not None and target_screen_count > 0) else cur_sc

        snapshot_key = f"ats_manual_snapshot_{slot}"
        group_key = f"ats_screen_group_{target_sc}"

        windows = self.collect_all_ats_windows(main_window)
        windows_pos: Dict[str, Any] = {}

        # 记录屏幕拓扑结构快照
        screens_info = []
        try:
            for idx, s in enumerate(ordered_screens):
                g = s.geometry()
                ag = s.availableGeometry()
                screens_info.append({
                    "index": idx,
                    "name": s.name(),
                    "x": g.x(), "y": g.y(), "width": g.width(), "height": g.height(),
                    "avail_x": ag.x(), "avail_y": ag.y(), "avail_w": ag.width(), "avail_h": ag.height(),
                    "dpr": s.devicePixelRatio()
                })
        except Exception:
            pass

        for win_name, win in windows.items():
            try:
                dock = getattr(win, "_magnetic_dock", None)
                geom = win.geometry()
                if win_name == "tdx_watchlist_dialog":
                    geom = win.window_restore_geometry()
                elif isinstance(dock, QtMagneticDockAdapter) and dock.get_anchor_edge():
                    geom = QRect(*dock.get_normal_rect())
                gx, gy, gw, gh = int(geom.x()), int(geom.y()), int(geom.width()), int(geom.height())
                
                # 识别窗口落在哪个排序屏幕上
                scr_idx = 0
                scr_name = "Primary"
                rel_x, rel_y, rel_w, rel_h = 0.05, 0.05, 0.5, 0.5
                if ordered_screens:
                    cx = gx + gw // 2
                    cy = gy + gh // 2
                    matched_s = None
                    for s_i, s in enumerate(ordered_screens):
                        if s.geometry().contains(QPoint(cx, cy)):
                            matched_s = s
                            scr_idx = s_i
                            break
                    if matched_s is None:
                        # 找交集面积最大的屏幕
                        best_area = -1
                        win_rect = QRect(gx, gy, gw, gh)
                        for s_i, s in enumerate(ordered_screens):
                            inter = s.geometry().intersected(win_rect)
                            area = inter.width() * inter.height()
                            if area > best_area:
                                best_area = area
                                matched_s = s
                                scr_idx = s_i
                    if matched_s:
                        scr_name = matched_s.name()
                        ag = matched_s.availableGeometry()
                        if ag.width() > 0 and ag.height() > 0:
                            rel_x = round((gx - ag.left()) / float(ag.width()), 4)
                            rel_y = round((gy - ag.top()) / float(ag.height()), 4)
                            rel_w = round(gw / float(ag.width()), 4)
                            rel_h = round(gh / float(ag.height()), 4)

                pos_item = {
                    "x": gx,
                    "y": gy,
                    "width": gw,
                    "height": gh,
                    "is_maximized": bool(win.isMaximized()) if hasattr(win, "isMaximized") and callable(win.isMaximized) else False,
                    "is_open": True,
                    "class_name": win.__class__.__name__,
                    "screen_idx": scr_idx,
                    "screen_name": scr_name,
                    "rel_x": rel_x,
                    "rel_y": rel_y,
                    "rel_w": rel_w,
                    "rel_h": rel_h,
                }
                if win_name == "tdx_watchlist_dialog":
                    pos_item["compact_geometry"] = True
                # 记录折叠与置顶附加状态 (防御普通对象与 Mock)
                hidden_st = getattr(win, "is_hidden_state", None)
                if isinstance(hidden_st, bool):
                    pos_item["is_hidden_state"] = hidden_st
                if isinstance(dock, QtMagneticDockAdapter):
                    pos_item["anchor_edge"] = dock.get_anchor_edge()
                ontop_st = getattr(win, "stays_on_top", None)
                if isinstance(ontop_st, bool):
                    pos_item["stays_on_top"] = ontop_st

                # 记录个股或板块特征标识
                sel_code = getattr(win, "selected_code", None)
                if isinstance(sel_code, (str, int)):
                    pos_item["code"] = str(sel_code)
                else:
                    c = getattr(win, "code", None)
                    if isinstance(c, (str, int)):
                        pos_item["code"] = str(c)

                sec_name = getattr(win, "sector_name", None)
                if isinstance(sec_name, str):
                    pos_item["sector_name"] = sec_name

                b_idx = getattr(win, "bucket_idx", None)
                if isinstance(b_idx, int):
                    pos_item["bucket_idx"] = b_idx

                windows_pos[win_name] = pos_item
            except Exception as ex:
                logger.warning(f"[save_snapshot] 提取窗口 {win_name} 位置异常: {ex}")

        now_time = time.time()
        date_ymd = time.strftime("%Y-%m-%d", time.localtime(now_time))
        total_wins = len(windows_pos)
        tag_label = f"{target_sc}屏 {date_ymd} ({total_wins}个窗口)"

        snapshot_payload = {
            "slot": slot,
            "screen_count": target_sc,
            "timestamp": now_time,
            "date_ymd": date_ymd,
            "tag_label": tag_label,
            "total_windows": total_wins,
            "screens": screens_info,
            "windows": windows_pos
        }

        # 原子写入所有配置文件（同时同步 scale2 保持高分屏互通）
        target_files = self._get_dpi_scale_config_files()
        write_success = False

        for cfg_file in target_files:
            try:
                from ats.ui.styles import CONFIG_FILE_LOCK, _config_process_lock
                with CONFIG_FILE_LOCK, _config_process_lock(cfg_file):
                    data = {}
                    if os.path.exists(cfg_file):
                        try:
                            with open(cfg_file, "r", encoding="utf-8") as f:
                                data = json.load(f)
                        except Exception as e:
                            logger.error(f"[save_snapshot] 读取原配置失败: {e}")
                            continue

                    # 1. 写入对应屏幕隔离组 (例如 ats_screen_group_3)
                    group_dict = data.setdefault(group_key, {})
                    group_dict["screen_count"] = target_sc
                    group_dict["updated_time"] = now_time
                    group_dict[f"snapshot_{slot}"] = snapshot_payload

                    # 2. 同步写入传统向后兼容键
                    data[snapshot_key] = snapshot_payload
                    data["ats_last_snapshot_slot"] = slot
                    data["ats_last_snapshot_screen_count"] = target_sc

                    # 同步更新主窗口与各个子窗口的常规记忆键
                    for wname, pinfo in windows_pos.items():
                        data[f"{wname}_manual_{slot}"] = {
                            k: v for k, v in pinfo.items() if k in ("x", "y", "width", "height", "is_open")
                        }
                        data[wname] = {
                            k: v for k, v in pinfo.items() if k in ("x", "y", "width", "height", "is_open")
                        }

                    tmp_file = cfg_file + ".tmp"
                    with open(tmp_file, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=4)
                    os.replace(tmp_file, cfg_file)
                write_success = True
                logger.info(f"✅ [save_snapshot] 成功保存全量快照(组:{target_sc}屏, 槽位:{slot})到 {cfg_file}: {tag_label}")
            except Exception as e:
                logger.error(f"❌ [save_snapshot] 写盘失败 ({cfg_file}): {e}")

        return {
            "success": write_success,
            "slot": slot,
            "screen_count": target_sc,
            "date_ymd": date_ymd,
            "tag_label": tag_label,
            "total_windows": total_wins,
            "window_names": list(windows_pos.keys()),
            "snapshot_data": snapshot_payload
        }


    def clamp_to_screens_qt(self, x: int, y: int, w: int, h: int, cascade_idx: int = 0,
                            target_screen_idx: Optional[int] = None) -> Tuple[int, int, int, int]:
        """
        在 Qt 逻辑坐标系下校验多显示器边界，杜绝跨屏切换、拔插副屏或高分屏缩放导致的窗口越界、消失或被死死覆盖。
        1. 若指定 target_screen_idx 且该屏幕在当前系统中有效，优先在该屏幕 availableGeometry 内校验；
        2. 若窗口中心落在某个已连接屏幕内，则安全在当前屏幕内归位；
        3. 若窗口原属屏幕已断开 (如从 3 屏切到 2 屏/1 屏)，智能回退至现有有效屏幕 (副屏或主屏) 并执行错峰展开 (Cascade Anti-Overlap)！
        """
        ordered_screens = get_ordered_screens()
        if not ordered_screens:
            return x, y, max(300, w), max(200, h)

        target_scr = None
        # 1. 优先使用指定的 target_screen_idx
        if target_screen_idx is not None and 0 <= target_screen_idx < len(ordered_screens):
            target_scr = ordered_screens[target_screen_idx]

        # 2. 如果未指定或无效，检查窗口中心是否落在某个屏幕内
        if target_scr is None:
            cx = x + w // 2
            cy = y + h // 2
            for scr in ordered_screens:
                if scr.geometry().contains(QPoint(cx, cy)):
                    target_scr = scr
                    break

        # 3. 尝试重叠面积最大的屏幕
        if target_scr is None:
            win_rect = QRect(x, y, w, h)
            best_overlap = 0
            for scr in ordered_screens:
                overlap_rect = scr.geometry().intersected(win_rect)
                area = overlap_rect.width() * overlap_rect.height()
                if area > best_overlap:
                    best_overlap = area
                    target_scr = scr

        if target_scr is not None:
            # 屏幕存在：在目标屏幕可用区域内严格校准 (规避任务栏)
            avail = target_scr.availableGeometry()
            rw = max(300, min(w, avail.width()))
            rh = max(200, min(h, avail.height()))
            rx = max(avail.left(), min(x, avail.right() - rw))
            ry = max(avail.top(), min(y, avail.bottom() - rh))
            return rx, ry, rw, rh
        else:
            # 屏幕已断开 (例如从 3 屏切换为 2 屏，原第 3 屏窗口)：
            # 智能映射至最后一个有效屏幕或主屏，并应用错峰展开 (Cascade Anti-Overlap)
            prim_scr = ordered_screens[-1] if len(ordered_screens) > 1 else ordered_screens[0]
            avail = prim_scr.availableGeometry()
            rw = max(300, min(w, avail.width()))
            rh = max(200, min(h, avail.height()))

            max_offset_x = max(30, avail.width() - rw)
            max_offset_y = max(30, avail.height() - rh)
            offset_x = (cascade_idx * 28) % max_offset_x
            offset_y = (cascade_idx * 28) % max_offset_y

            base_x = avail.left() + 30 + offset_x
            base_y = avail.top() + 30 + offset_y
            rx = max(avail.left(), min(base_x, avail.right() - rw))
            ry = max(avail.top(), min(base_y, avail.bottom() - rh))
            return rx, ry, rw, rh

    def restore_snapshot(self, slot: int = 1, main_window: Optional[Any] = None,
                         source_screen_count: Optional[int] = None) -> Tuple[int, List[str]]:
        """
        恢复手动快照：恢复指定屏幕组 (默认优先匹配当前物理屏幕数) 持久化的所有打开窗口位置。
        彻底解决多屏幕 (3 屏、2 屏、1 屏) 切换时的乱位与覆盖问题，智能多屏映射消除重叠并置顶唤醒。
        返回: (成功恢复窗口数, 成功恢复窗口名称列表)
        """
    def _extract_snapshot_from_data(self, data: Dict[str, Any], slot: int,
                                    req_sc: int, cur_sc: int) -> Tuple[Optional[Dict[str, Any]], int]:
        """按屏幕组优先级提取快照（支持跨组与历史旧键回退）"""
        if not isinstance(data, dict):
            return None, req_sc
        snapshot = None
        group_key = f"ats_screen_group_{req_sc}"
        if group_key in data and isinstance(data[group_key], dict):
            snapshot = data[group_key].get(f"snapshot_{slot}")

        if not snapshot and req_sc != cur_sc:
            cur_group = data.get(f"ats_screen_group_{cur_sc}", {})
            if isinstance(cur_group, dict):
                snapshot = cur_group.get(f"snapshot_{slot}")

        if not snapshot:
            snapshot = data.get(f"ats_manual_snapshot_{slot}")
        if not snapshot:
            snapshot = data.get(f"manual_snapshot_{slot}")

        if not snapshot:
            for sc_cand in (3, 2, 1, 4):
                cand_group = data.get(f"ats_screen_group_{sc_cand}", {})
                if isinstance(cand_group, dict) and f"snapshot_{slot}" in cand_group:
                    snapshot = cand_group[f"snapshot_{slot}"]
                    req_sc = sc_cand
                    break
        return snapshot, req_sc

    @staticmethod
    def _match_existing_qt_win(win_name: str, pos: Dict[str, Any],
                               current_windows: Dict[str, Any]) -> Optional[Any]:
        """兼容历史 qt_win_<ClassName>_<id> 动态键，尝试匹配当前已打开的同类窗口"""
        cls_name = pos.get("class_name", "")
        if not cls_name and win_name.startswith("qt_win_"):
            parts = win_name[len("qt_win_"):].rsplit("_", 1)
            if len(parts) == 2 and parts[1].isdigit():
                cls_name = parts[0]
        if not cls_name:
            return None
        for cur_k, cur_w in current_windows.items():
            if cur_k.startswith(f"qt_win_{cls_name}_") or cur_w.__class__.__name__ == cls_name:
                return cur_w
        return None

    @staticmethod
    def _resolve_dist_bucket_idx(pos: Dict[str, Any], dist_chart: Any,
                                 config_data: Optional[Dict[str, Any]] = None,
                                 assigned_buckets: Optional[set] = None) -> int:
        """为涨跌分布个股明细窗口解析唯一不冲突的 bucket_idx（兼容未存储 bucket_idx 的历史快照）"""
        explicit_idx = pos.get("bucket_idx")
        if isinstance(explicit_idx, int):
            return explicit_idx

        used_idxs = set(assigned_buckets) if assigned_buckets is not None else set()
        if assigned_buckets is None:
            for d in getattr(dist_chart, "_active_dialogs", []) or []:
                if d is not None and not _safe_isdeleted(d):
                    b = getattr(d, "bucket_idx", None)
                    if isinstance(b, int):
                        used_idxs.add(b)

        candidates = [999, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0]
        if isinstance(config_data, dict):
            px = int(pos.get("x", 0))
            py = int(pos.get("y", 0))
            pw = int(pos.get("width", 0))
            ph = int(pos.get("height", 0))
            best_idx = None
            best_score = None
            for idx in candidates:
                if idx in used_idxs:
                    continue
                cfg = config_data.get(f"distribution_details_dialog_{idx}")
                if not isinstance(cfg, dict):
                    continue
                cw = int(cfg.get("width", 0))
                ch = int(cfg.get("height", 0))
                cx = int(cfg.get("x", 0))
                cy = int(cfg.get("y", 0))
                # 宽高与 Y 坐标在跨分辨率/主屏宽度变化下最稳定，给予更高匹配权重
                score = abs(cw - pw) * 10 + abs(ch - ph) * 10 + abs(cy - py) * 4 + abs(cx - px)
                if best_score is None or score < best_score:
                    best_score = score
                    best_idx = idx
            if best_idx is not None and best_score is not None and best_score <= 3000:
                return best_idx

        for idx in candidates:
            if idx not in used_idxs:
                return idx
        return 999

    def _open_missing_window(self, win_name: str, pos: Dict[str, Any], mw: Any,
                             config_data: Optional[Dict[str, Any]] = None,
                             assigned_buckets: Optional[set] = None) -> Optional[Any]:
        """当快照中保存的监控/看板/详情窗口当前未打开时，自动唤醒并返回其窗口实例"""
        if mw is None:
            return None

        cls_name = str(pos.get("class_name", "") or "")
        if not cls_name and win_name.startswith("qt_win_"):
            parts = win_name[len("qt_win_"):].rsplit("_", 1)
            if len(parts) == 2 and parts[1].isdigit():
                cls_name = parts[0]

        cold_start_flag = bool(pos.get("is_hidden_state", False))

        try:
            # 1. 龙头中枢监控
            if win_name == "dragon_leader_monitor_dialog" or cls_name == "DragonLeaderMonitorDialog":
                if hasattr(mw, "open_dragon_monitor"):
                    mw.open_dragon_monitor(cold_start=cold_start_flag)
                    return getattr(mw, "dragon_monitor_dialog", None)

            # 2. 每日涨停与天梯看板
            elif win_name == "daily_limit_up_dialog" or cls_name == "DailyLimitUpDialog":
                if hasattr(mw, "open_daily_limit_up_analyzer"):
                    mw.open_daily_limit_up_analyzer(cold_start=cold_start_flag)
                    return getattr(mw, "daily_limit_up_dialog", None)

            # 3. Top 3 强势板块龙头突击跟单榜
            elif win_name == "hot_sector_leaderboard_dialog" or cls_name == "HotSectorLeaderboardDialog":
                if hasattr(mw, "open_hot_sector_leaderboard"):
                    mw.open_hot_sector_leaderboard(cold_start=cold_start_flag)
                    return getattr(mw, "hot_sector_dialog", None)

            # 4. 板块轮动深挖工作台
            elif win_name == "sector_rotation_miner_dialog" or cls_name == "SectorRotationMinerDialog":
                if hasattr(mw, "open_sector_rotation_miner"):
                    mw.open_sector_rotation_miner()
                    return getattr(mw, "_sector_rotation_miner_win", None)
            elif win_name == "tdx_watchlist_dialog" or cls_name == "TdxWatchlistDialog":
                if hasattr(mw, "_get_or_create_tdx_watchlist_monitor"):
                    return mw._get_or_create_tdx_watchlist_monitor()
                if hasattr(mw, "open_tdx_watchlist_monitor"):
                    mw.open_tdx_watchlist_monitor()
                    return getattr(mw, "_tdx_watchlist_dialog", None)

            # 5. 全球外盘看板
            elif win_name == "global_market_dialog" or cls_name == "GlobalMarketDialog":
                if hasattr(mw, "open_global_market_dialog"):
                    mw.open_global_market_dialog()
                    from ats.ui import global_market_dialog as gmd
                    return getattr(gmd, "_dialog_instance", None)

            # 6. 多周期联动策略筛选器
            elif win_name == "multi_period_dialog" or cls_name == "MultiPeriodDialog":
                from ats.ui import multi_period_dialog as mpd
                if hasattr(mw, "open_multi_period_tester"):
                    # 先重置防抖，避免短时间连开多个窗口或刚点过导致跳过
                    if hasattr(mw, "_last_multi_period_trigger_t"):
                        mw._last_multi_period_trigger_t = 0.0
                    mw.open_multi_period_tester()
                target = getattr(mpd, "_dialog_instance", None)
                if target is None or _safe_isdeleted(target):
                    target = mpd.open_multi_period_tester(parent_window=mw)
                return target

            # 7. 全市场融合梯度监视器
            elif win_name == "fusion_ladder_dialog" or cls_name == "FusionLadderDialog":
                if hasattr(mw, "open_fusion_ladder"):
                    target = mw.open_fusion_ladder()
                    if target is not None:
                        return target
                from ats.ui import fusion_ladder_dialog as fld
                return getattr(fld, "_INSTANCE", None)

            # 7.1 实盘决策与持仓作战总台
            elif win_name == "command_center_dialog" or cls_name == "CommandCenterDialog":
                if hasattr(mw, "open_command_center"):
                    return mw.open_command_center(cold_start=cold_start_flag)

            # 8. 分时阶梯策略独立盯盘窗口
            elif win_name == "ladder_monitor_win" or cls_name == "PinzhunLadderStandaloneWindow":
                if hasattr(mw, "open_intraday_strategy_dialog"):
                    mw.open_intraday_strategy_dialog(code=pos.get("code"))
                    return getattr(mw, "ladder_monitor_win", None)

            # 9. 次日异动候选池独立窗口
            elif win_name == "next_day_watch_dialog" or cls_name == "NextDayAnomalyWatchDialog":
                if hasattr(mw, "open_next_day_watch_dialog"):
                    mw.open_next_day_watch_dialog(force_dialog=True)
                    from ats.ui import next_day_watch_dialog as ndwd
                    return getattr(ndwd.NextDayAnomalyWatchDialog, "_instance", None)

            # 10. IPC 诊断中心
            elif win_name == "ipc_tester_dialog" or cls_name == "IPCTesterGUI":
                if hasattr(mw, "open_ipc_tester_dialog"):
                    return mw.open_ipc_tester_dialog()

            # 11. 收益曲线独立弹窗
            elif win_name == "equity_pop_dialog" or cls_name == "EquityPopDialog":
                if hasattr(mw, "_open_equity_pop_dialog"):
                    mw._open_equity_pop_dialog()
                    return getattr(mw, "_equity_pop_dialog", None)

            # 12. SBC 独立分时走势图窗口 (支持多只个股同时唤醒)
            elif win_name.startswith("sbc_dialog_") or cls_name == "SBCIntradayChartDialog":
                code = str(pos.get("code") or "").strip()
                if not code and win_name.startswith("sbc_dialog_"):
                    code = win_name[len("sbc_dialog_"):].strip()
                if code:
                    from ats.ui import intraday_strategy_dialog as isd
                    c_digits = "".join(x for x in code if x.isdigit()).zfill(6) if any(x.isdigit() for x in code) else code
                    if hasattr(isd, "open_sbc_chart_dialog"):
                        win_inst = isd.open_sbc_chart_dialog(parent_win=mw, code=c_digits, period_mode="10d")
                        if win_inst is not None:
                            return win_inst
                    if hasattr(mw, "open_sbc_for_stock"):
                        mw.open_sbc_for_stock(c_digits)
                    active_map = getattr(isd, "_active_sbc_windows", None)
                    if isinstance(active_map, dict):
                        return active_map.get(c_digits) or active_map.get(code)
                    for w in QApplication.topLevelWidgets():
                        if not _safe_isdeleted(w) and w.__class__.__name__ == "SBCIntradayChartDialog":
                            w_code = str(getattr(w, "code", "") or "").strip()
                            if w_code == c_digits or w_code == code:
                                return w

            # 13. 个股多维全景详情弹窗
            elif win_name == "stock_detail_dialog" or cls_name == "StockDetailDialog":
                code = str(pos.get("code") or "").strip()
                if code and hasattr(mw, "on_stock_clicked"):
                    mw.on_stock_clicked(code, "")
                    return getattr(mw, "_detail_dialog", None)

            # 14. 板块成分股明细弹窗
            elif win_name == "sector_detail_dialog" or cls_name == "ATSSectorDetailDialog":
                sec_name = str(pos.get("sector_name") or "").strip()
                if sec_name and hasattr(mw, "on_sector_clicked"):
                    mw.on_sector_clicked(sec_name)
                    return getattr(mw, "_sector_detail_dialog", None)

            # 15. 涨跌分布个股明细弹窗
            elif win_name.startswith("distribution_detail_dialog_") or cls_name == "DistributionDetailsDialog":
                dist_chart = getattr(mw, "dist_chart", None)
                if dist_chart and hasattr(dist_chart, "open_details_dialog"):
                    bucket_idx = self._resolve_dist_bucket_idx(
                        pos, dist_chart, config_data=config_data, assigned_buckets=assigned_buckets
                    )
                    if assigned_buckets is not None:
                        assigned_buckets.add(bucket_idx)
                    before_len = len(getattr(dist_chart, "_active_dialogs", []))
                    dist_chart.open_details_dialog(bucket_idx, restore_state=pos, cold_start=True)
                    active_list = getattr(dist_chart, "_active_dialogs", [])
                    for d in reversed(active_list):
                        if d is not None and not _safe_isdeleted(d) and getattr(d, "bucket_idx", None) == bucket_idx:
                            return d
                    if len(active_list) > before_len:
                        return active_list[-1]
        except Exception as ex_open:
            logger.warning(f"[restore_snapshot] 自动唤醒窗口 {win_name} 失败: {ex_open}")
        return None

    def restore_snapshot(self, slot: int = 1, main_window: Optional[Any] = None,
                         source_screen_count: Optional[int] = None) -> Tuple[int, List[str]]:
        """
        恢复手动快照：恢复指定屏幕组 (默认优先匹配当前物理屏幕数) 持久化的所有打开窗口位置。
        自动唤醒快照中记录但当前尚未打开的所有监控/看板/详情窗口，并按当前屏幕拓扑精准归位。
        返回: (成功恢复窗口数, 成功恢复窗口名称列表)
        """
        slot = max(1, min(3, int(slot)))
        cur_sc = self.get_current_screen_count()
        req_sc = source_screen_count if (source_screen_count is not None and source_screen_count > 0) else cur_sc

        snapshot = None
        loaded_config_data: Dict[str, Any] = {}
        for cfg_path in self._get_dpi_scale_config_files():
            if not os.path.exists(cfg_path):
                continue
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                cand_snap, resolved_sc = self._extract_snapshot_from_data(data, slot, req_sc, cur_sc)
                if isinstance(cand_snap, dict) and "windows" in cand_snap:
                    snapshot = cand_snap
                    loaded_config_data = data
                    req_sc = resolved_sc
                    break
            except Exception as e:
                logger.error(f"[restore_snapshot] 读取配置文件失败 ({cfg_path}): {e}")

        if not isinstance(snapshot, dict) or "windows" not in snapshot:
            logger.warning(f"[restore_snapshot] 槽位 {slot} (屏幕组:{req_sc}) 尚无有效快照数据")
            return 0, []

        saved_windows_pos: Dict[str, Any] = snapshot["windows"]
        if not saved_windows_pos:
            return 0, []

        current_windows = self.collect_all_ats_windows(main_window)
        restored_names: List[str] = []
        mw = current_windows.get("ats_main_window")

        # 1. 优先恢复主窗口 (优先处理主窗口，作为底层基准)
        if "ats_main_window" in current_windows and "ats_main_window" in saved_windows_pos:
            try:
                pos = saved_windows_pos["ats_main_window"]
                main_win = current_windows["ats_main_window"]
                x = pos.get("x", 50)
                y = pos.get("y", 50)
                w = pos.get("width", 1440)
                h = pos.get("height", 900)
                target_scr_idx = pos.get("screen_idx", 0)
                rx, ry, rw, rh = self.clamp_to_screens_qt(x, y, w, h, cascade_idx=0,
                                                          target_screen_idx=target_scr_idx)
                if pos.get("is_maximized", False):
                    main_win.showMaximized()
                else:
                    main_win.showNormal()
                    main_win.setGeometry(rx, ry, rw, rh)
                restored_names.append("ats_main_window")
                logger.debug(f"[restore_snapshot] 主窗口已精准归位: {rw}x{rh}+{rx}+{ry}")
            except Exception as e:
                logger.warning(f"[restore_snapshot] 恢复主窗口异常: {e}")

        # 2. 遍历恢复其余子窗口 (未打开的自动唤醒，按序号应用错峰展开，彻底消除覆盖)
        cascade_counter = 1
        assigned_dist_buckets: set = set()
        for win_name, pos in saved_windows_pos.items():
            if win_name == "ats_main_window":
                continue

            if win_name.startswith("distribution_detail_dialog_") and mw is not None:
                target_win = None
                dist_chart = getattr(mw, "dist_chart", None)
                if dist_chart is not None:
                    bucket_idx = self._resolve_dist_bucket_idx(
                        pos, dist_chart, config_data=loaded_config_data, assigned_buckets=assigned_dist_buckets
                    )
                    for d in getattr(dist_chart, "_active_dialogs", []) or []:
                        if d is not None and not _safe_isdeleted(d) and getattr(d, "bucket_idx", None) == bucket_idx:
                            target_win = d
                            assigned_dist_buckets.add(bucket_idx)
                            break
            else:
                target_win = current_windows.get(win_name)
                if target_win is None:
                    target_win = self._match_existing_qt_win(win_name, pos, current_windows)

            # 如果当前未打开该窗口，且快照中未明确标记关闭，尝试通过主窗口自动唤起
            if target_win is None and mw and pos.get("is_open", True):
                target_win = self._open_missing_window(
                    win_name, pos, mw, config_data=loaded_config_data, assigned_buckets=assigned_dist_buckets
                )

            if target_win is not None and not _safe_isdeleted(target_win):
                try:
                    x = pos.get("x", 100)
                    y = pos.get("y", 100)
                    w = pos.get("width", 800)
                    h = pos.get("height", 600)
                    target_scr_idx = pos.get("screen_idx")
                    rx, ry, rw, rh = self.clamp_to_screens_qt(x, y, w, h, cascade_idx=cascade_counter,
                                                              target_screen_idx=target_scr_idx)
                    cascade_counter += 1

                    dock = getattr(target_win, "_magnetic_dock", None)
                    has_magnetic_dock = isinstance(dock, QtMagneticDockAdapter)
                    if win_name == "tdx_watchlist_dialog" or pos.get("class_name") == "TdxWatchlistDialog":
                        target_win.restore_window_state(pos, QRect(rx, ry, rw, rh))
                    elif has_magnetic_dock:
                        target_win.stays_on_top = bool(pos.get("stays_on_top", dock.is_stays_on_top()))
                        dock.restore_snapshot_geometry(
                            (rx, ry, rw, rh),
                            edge=pos.get("anchor_edge", dock.get_anchor_edge()),
                            hidden=bool(pos.get("is_hidden_state", False)),
                            maximized=bool(pos.get("is_maximized", False)),
                            infer_edge="anchor_edge" not in pos,
                        )
                    elif hasattr(target_win, "isMaximized") and pos.get("is_maximized", False):
                        target_win.showMaximized()
                    else:
                        if hasattr(target_win, "show_normal_position") and not pos.get("is_hidden_state", False):
                            if getattr(target_win, "is_hidden_state", False):
                                target_win.show_normal_position()
                        if hasattr(target_win, "showNormal"):
                            target_win.showNormal()
                        elif hasattr(target_win, "show"):
                            target_win.show()
                        target_win.setGeometry(rx, ry, rw, rh)

                    # 若该窗口具备折叠/吸附状态属性，同步恢复
                    if not has_magnetic_dock:
                        if hasattr(target_win, "normal_geometry"):
                            setattr(target_win, "normal_geometry", QRect(rx, ry, rw, rh))
                        if hasattr(target_win, "stays_on_top") and "stays_on_top" in pos:
                            setattr(target_win, "stays_on_top", pos["stays_on_top"])

                    # 前台置顶唤醒，清除被覆盖状态
                    if not (has_magnetic_dock and dock.is_hidden()):
                        if hasattr(target_win, "raise_"):
                            target_win.raise_()
                        if hasattr(target_win, "activateWindow"):
                            target_win.activateWindow()

                    restored_names.append(win_name)
                    logger.debug(f"[restore_snapshot] 窗口 {win_name} 已归位: {rw}x{rh}+{rx}+{ry}")
                except Exception as e:
                    logger.warning(f"[restore_snapshot] 恢复窗口 {win_name} 异常: {e}")

        slot_label = f" ({req_sc}屏-槽位{slot})"
        logger.info(f"✅ [restore_snapshot] 快照恢复完成{slot_label}: 共 {len(restored_names)} 个窗口已归位，覆盖消除")
        return len(restored_names), restored_names

    def build_save_menu(self, parent_widget: QWidget, on_slot_selected_cb) -> QMenu:
        """构建保存快照弹出菜单 (明确展示当前屏幕拓扑与多组持久化)"""
        cur_sc = self.get_current_screen_count()
        slots_info = self.get_snapshot_slots_info(screen_count=cur_sc)
        menu = QMenu(parent_widget)
        self._apply_menu_style(menu)

        # 1. 顶部标题项：明确写出当前检测到的屏幕数量
        header_act = menu.addAction(f"🖥️ 当前系统: {cur_sc} 屏环境 (检测到 {cur_sc} 个屏幕)")
        header_act.setEnabled(False)
        sub_hdr = menu.addAction(f"📍 选择要保存的槽位 (持久化到 {cur_sc} 屏配置组):")
        sub_hdr.setEnabled(False)
        menu.addSeparator()

        # 2. 当前屏幕组的 3 个槽位
        for s in (1, 2, 3):
            info = slots_info.get(s, {})
            if info.get("exists"):
                label = f"📌 {cur_sc}屏-槽位 {s}: {info.get('date_ymd', '')} ({info.get('window_count', 0)}个窗口)"
            else:
                label = f"⚪ {cur_sc}屏-槽位 {s}: [空 / 点击保存]"
            act = menu.addAction(label)
            act.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: on_slot_selected_cb(slot, sc))

        # 3. 提供二级菜单：保存到其他屏幕配置组 (支持 3屏/2屏/1屏 提前规划)
        menu.addSeparator()
        other_menu = menu.addMenu("🗂️ 保存至其他屏幕组配置...")
        self._apply_menu_style(other_menu)
        for other_sc in (3, 2, 1):
            if other_sc == cur_sc:
                continue
            sc_sub = other_menu.addMenu(f"🖥️ {other_sc} 屏配置组")
            self._apply_menu_style(sc_sub)
            other_slots = self.get_snapshot_slots_info(screen_count=other_sc)
            for s in (1, 2, 3):
                info = other_slots.get(s, {})
                s_lbl = f"📌 槽位 {s}: {info.get('date_ymd', '')} ({info.get('window_count', 0)}个窗口)" if info.get("exists") else f"⚪ 槽位 {s}: [空 / 保存]"
                sub_act = sc_sub.addAction(s_lbl)
                sub_act.triggered.connect(lambda checked=False, slot=s, sc=other_sc: on_slot_selected_cb(slot, sc))

        return menu

    def build_restore_menu(self, parent_widget: QWidget, on_slot_selected_cb) -> QMenu:
        """构建恢复快照弹出菜单 (明确展示当前屏幕拓扑与多组持久化)"""
        cur_sc = self.get_current_screen_count()
        slots_info = self.get_snapshot_slots_info(screen_count=cur_sc)
        menu = QMenu(parent_widget)
        self._apply_menu_style(menu)

        # 1. 顶部标题项：明确写出当前检测到的屏幕数量
        header_act = menu.addAction(f"🖥️ 当前系统: {cur_sc} 屏环境 (检测到 {cur_sc} 个屏幕)")
        header_act.setEnabled(False)
        sub_hdr = menu.addAction(f"🔧 选择要恢复的快照位置 ({cur_sc} 屏配置组):")
        sub_hdr.setEnabled(False)
        menu.addSeparator()

        # 2. 当前屏幕组的 3 个槽位
        for s in (1, 2, 3):
            info = slots_info.get(s, {})
            if info.get("exists"):
                label = f"🟢 {cur_sc}屏-槽位 {s}: {info.get('date_ymd', '')} ({info.get('window_count', 0)}个窗口)"
                act = menu.addAction(label)
                act.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: on_slot_selected_cb(slot, sc))
            else:
                label = f"⚪ {cur_sc}屏-槽位 {s}: [空 / 未保存]"
                act = menu.addAction(label)
                act.setEnabled(False)

        # 3. 提供二级菜单：恢复其他屏幕组快照 (如 3屏切2屏，或2屏切3屏时跨屏加载)
        menu.addSeparator()
        other_menu = menu.addMenu("🗂️ 恢复其他屏幕组快照 (3屏/2屏/1屏跨组)...")
        self._apply_menu_style(other_menu)
        for other_sc in (3, 2, 1):
            if other_sc == cur_sc:
                continue
            other_slots = self.get_snapshot_slots_info(screen_count=other_sc)
            sc_sub = other_menu.addMenu(f"🖥️ {other_sc} 屏历史快照")
            self._apply_menu_style(sc_sub)
            for s in (1, 2, 3):
                info = other_slots.get(s, {})
                if info.get("exists"):
                    s_lbl = f"🟢 槽位 {s}: {info.get('date_ymd', '')} ({info.get('window_count', 0)}个窗口)"
                    sub_act = sc_sub.addAction(s_lbl)
                    sub_act.triggered.connect(lambda checked=False, slot=s, sc=other_sc: on_slot_selected_cb(slot, sc))
                else:
                    s_lbl = f"⚪ 槽位 {s}: [空 / 未保存]"
                    sub_act = sc_sub.addAction(s_lbl)
                    sub_act.setEnabled(False)

        return menu

        return menu

    def _apply_menu_style(self, menu: QMenu):
        """应用与 ATS 现代暗黑科技风统一的菜单样式"""
        menu.setStyleSheet("""
            QMenu {
                background-color: #1a1a24;
                color: #dcdce6;
                border: 1px solid #3d3d52;
                border-radius: 6px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 18px 6px 12px;
                border-radius: 4px;
                font-size: 9.5pt;
            }
            QMenu::item:selected {
                background-color: #2b354d;
                color: #70b8ff;
            }
            QMenu::item:disabled {
                color: #636378;
                font-size: 9pt;
            }
            QMenu::separator {
                height: 1px;
                background: #2f2f40;
                margin: 4px 6px;
            }
        """)

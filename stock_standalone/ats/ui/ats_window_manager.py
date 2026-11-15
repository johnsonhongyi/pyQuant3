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
            if detail and not _safe_isdeleted(detail) and detail.isVisible():
                windows["stock_detail_dialog"] = detail

            # 2.5 板块成分股明细弹窗
            sdetail = getattr(mw, "_sector_detail_dialog", None)
            if sdetail and not _safe_isdeleted(sdetail) and sdetail.isVisible():
                windows["sector_detail_dialog"] = sdetail

            # 2.6 板块轮动深挖工作台
            miner = getattr(mw, "_sector_rotation_miner_win", None)
            if miner and not _safe_isdeleted(miner) and miner.isVisible():
                windows["sector_rotation_miner_dialog"] = miner

            # 2.7 涨跌分布个股明细窗口列表
            dist_chart = getattr(mw, "dist_chart", None)
            if dist_chart and hasattr(dist_chart, "_active_dialogs"):
                for idx, d in enumerate(dist_chart._active_dialogs):
                    if d and not _safe_isdeleted(d) and (d.isVisible() or getattr(d, "is_hidden_state", False)):
                        windows[f"distribution_detail_dialog_{idx}"] = d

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
                    if win and not _safe_isdeleted(win) and win.isVisible():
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

        # 4. 全局扫描 topLevelWidgets，查漏补缺任意其他未注册的可见顶层独立窗口
        try:
            for w in QApplication.topLevelWidgets():
                if not w or _safe_isdeleted(w) or not w.isWindow() or not w.isVisible():
                    continue
                # 排除系统菜单、悬浮提示框等无标题栏弹层
                w_type = w.windowType()
                if w_type in (Qt.WindowType.ToolTip, Qt.WindowType.Popup):
                    continue
                if w in windows.values():
                    continue

                obj_name = w.objectName()
                cls_name = w.__class__.__name__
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
                geom = win.geometry()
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
                    "screen_idx": scr_idx,
                    "screen_name": scr_name,
                    "rel_x": rel_x,
                    "rel_y": rel_y,
                    "rel_w": rel_w,
                    "rel_h": rel_h,
                }
                # 记录折叠与置顶附加状态 (防御普通对象与 Mock)
                hidden_st = getattr(win, "is_hidden_state", None)
                if isinstance(hidden_st, bool):
                    pos_item["is_hidden_state"] = hidden_st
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
        slot = max(1, min(3, int(slot)))
        cur_sc = self.get_current_screen_count()
        req_sc = source_screen_count if (source_screen_count is not None and source_screen_count > 0) else cur_sc

        data = {}
        if os.path.exists(self._config_file):
            try:
                with open(self._config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                logger.error(f"[restore_snapshot] 读取配置文件失败: {e}")
                return 0, []

        snapshot = None
        # 1. 优先从目标屏幕组提取 (例如 ats_screen_group_3)
        group_key = f"ats_screen_group_{req_sc}"
        if group_key in data and isinstance(data[group_key], dict):
            snapshot = data[group_key].get(f"snapshot_{slot}")

        # 2. 如果未指定组或该组该槽位为空，尝试从当前物理屏幕组提取
        if not snapshot and req_sc != cur_sc:
            cur_group = data.get(f"ats_screen_group_{cur_sc}", {})
            if isinstance(cur_group, dict):
                snapshot = cur_group.get(f"snapshot_{slot}")

        # 3. 兼容回退：通用旧槽位键
        if not snapshot:
            snapshot = data.get(f"ats_manual_snapshot_{slot}")
        if not snapshot:
            snapshot = data.get(f"manual_snapshot_{slot}")

        # 4. 终极兼容：若还是未找到且未限制组，扫描任意已存该槽位的屏幕组
        if not snapshot:
            for sc_cand in (3, 2, 1, 4):
                cand_group = data.get(f"ats_screen_group_{sc_cand}", {})
                if isinstance(cand_group, dict) and f"snapshot_{slot}" in cand_group:
                    snapshot = cand_group[f"snapshot_{slot}"]
                    req_sc = sc_cand
                    break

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

        # 2. 遍历恢复其余子窗口 (按序号应用错峰展开，彻底消除覆盖)
        cascade_counter = 1
        for win_name, pos in saved_windows_pos.items():
            if win_name == "ats_main_window":
                continue

            target_win = current_windows.get(win_name)

            # 如果当前未打开该窗口，但快照中记录了它为打开状态，尝试通过主窗口方法唤起
            if target_win is None and mw and pos.get("is_open", False):
                try:
                    if win_name == "dragon_leader_monitor_dialog" and hasattr(mw, "open_dragon_monitor"):
                        mw.open_dragon_monitor(cold_start=True)
                        target_win = getattr(mw, "dragon_monitor_dialog", None)
                    elif win_name == "daily_limit_up_dialog" and hasattr(mw, "open_daily_limit_up_analyzer"):
                        mw.open_daily_limit_up_analyzer(cold_start=True)
                        target_win = getattr(mw, "daily_limit_up_dialog", None)
                    elif win_name == "hot_sector_leaderboard_dialog" and hasattr(mw, "open_hot_sector_leaderboard"):
                        mw.open_hot_sector_leaderboard(cold_start=True)
                        target_win = getattr(mw, "hot_sector_dialog", None)
                    elif win_name == "sector_rotation_miner_dialog" and hasattr(mw, "open_sector_rotation_miner"):
                        mw.open_sector_rotation_miner()
                        target_win = getattr(mw, "_sector_rotation_miner_win", None)
                    elif win_name == "global_market_dialog" and hasattr(mw, "open_global_market_dialog"):
                        mw.open_global_market_dialog()
                        from ats.ui import global_market_dialog as gmd
                        target_win = getattr(gmd, "_dialog_instance", None)
                    elif win_name == "multi_period_dialog" and hasattr(mw, "open_multi_period_tester"):
                        mw.open_multi_period_tester()
                        from ats.ui import multi_period_dialog as mpd
                        target_win = getattr(mpd, "_dialog_instance", None)
                except Exception as ex_open:
                    logger.warning(f"[restore_snapshot] 自动唤醒窗口 {win_name} 失败: {ex_open}")

            if target_win is not None:
                try:
                    x = pos.get("x", 100)
                    y = pos.get("y", 100)
                    w = pos.get("width", 800)
                    h = pos.get("height", 600)
                    target_scr_idx = pos.get("screen_idx")
                    rx, ry, rw, rh = self.clamp_to_screens_qt(x, y, w, h, cascade_idx=cascade_counter,
                                                              target_screen_idx=target_scr_idx)
                    cascade_counter += 1

                    if hasattr(target_win, "isMaximized") and pos.get("is_maximized", False):
                        target_win.showMaximized()
                    else:
                        if hasattr(target_win, "showNormal"):
                            target_win.showNormal()
                        elif hasattr(target_win, "show"):
                            target_win.show()
                        target_win.setGeometry(rx, ry, rw, rh)

                    # 若该窗口具备折叠/吸附状态属性，同步恢复
                    if hasattr(target_win, "normal_geometry"):
                        setattr(target_win, "normal_geometry", QRect(rx, ry, rw, rh))
                    if hasattr(target_win, "stays_on_top") and "stays_on_top" in pos:
                        setattr(target_win, "stays_on_top", pos["stays_on_top"])

                    # 前台置顶唤醒，清除被覆盖状态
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

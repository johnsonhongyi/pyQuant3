# -*- coding: utf-8 -*-
"""
统一磁吸窗口与自适应把手分组协调引擎 (TK 信号面板 + ATS 全量磁吸窗口 SSOT)

核心能力:
1. 自动识别多显示器可用工作区与 Windows 任务栏位置 (支持固定与自动隐藏任务栏自动避让)。
2. 解决顶部(以及双屏左右/底边)磁吸隐藏后不可见/穿屏/重叠的根因:
   - 隐藏态不再把大窗口强行推到屏幕外负坐标，而是在对应屏幕安全边缘内侧显示独立、置顶、高可见的「自适应磁吸把手条」。
   - 仅以把手条作为隐藏态磁吸触发区，告别全窗宽/高误触与叠罗汉。
3. 按 (显示器, 边框: left/right/top/bottom) 自动分组，同侧多个窗口的把手长度、位置与触发区自动均分防重叠。
4. 统一快捷键操作:
   - F 键: 自动按所在屏幕边框分组、吸附归边、自适应整理同侧窗口位置分布与把手排布。
   - Q 键: 展开并置前同侧整组窗口；再次按 Q 将整组收回各自把手。
5. 跨框架(PyQt6 + Tkinter)与跨进程(TK 主控 + ATS 终端)轻量级槽位避让与组命令协同。
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import weakref
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from tk_gui_modules.window_opacity import set_window_opacity_safe

logger = logging.getLogger(__name__)

VALID_EDGES = ("left", "right", "top", "bottom")
EDGE_LABELS = {
    "left": "左侧",
    "right": "右侧",
    "top": "顶部",
    "bottom": "底部",
}

RectTuple = Tuple[int, int, int, int]  # (x, y, width, height)

# ==============================================================================
# 统一边缘调整保护与延迟磁吸参数 (PyQt6 + Tkinter 共享 SSOT)
# ==============================================================================
DOCK_EDGE_RESIZE_OUTER_MARGIN = 16       # 窗口外围边缘调整保护带 (px)，覆盖 Win10/11 透明 DWM 边框与瞄准缓冲
DOCK_EDGE_RESIZE_INNER_MARGIN = 14       # 窗口内侧靠近边框带 (px)，用于识别用户正移动向边框
DOCK_RESIZE_CURSOR_ZONE_MARGIN = 22      # 缩放光标有效判定外扩半径 (px)
DOCK_POST_SHOW_GRACE_SEC = 1.6           # 磁吸弹出后的初始防误收宽限期 (秒)
DOCK_POST_RESIZE_GRACE_SEC = 1.8         # 窗口缩放/非客户区操作松手后的宽限期 (秒)
DOCK_NORMAL_LEAVE_DELAY_SEC = 0.65       # 鼠标明确远离窗口 (>16px) 时的常规延迟磁吸 (秒)
DOCK_EDGE_SLIP_LEAVE_DELAY_SEC = 1.2     # 刚在边缘带徘徊后轻微滑出 (>16px) 的防滑脱缓冲 (秒)
DOCK_EDGE_ZONE_LEAVE_DELAY_SEC = 2.0     # 鼠标停留在外围 16px 边缘调整带内且静止时的延迟磁吸 (秒)
DOCK_EDGE_ZONE_MAX_HOLD_SEC = 5.0        # 边缘调整带内未出现缩放光标且未按键时的最长持续顺延上限 (秒)
DOCK_EDGE_INTENT_TTL_SEC = 0.9           # 边缘靠近意图有效期 (秒)
DOCK_NC_ACTIVITY_GRACE_SEC = 1.2         # 非客户区（标题栏/系统边框）悬停活动宽限期 (秒)


@dataclass(frozen=True)
class ScreenWorkArea:
    """单个显示器的全屏/可用工作区与任务栏安全边界描述。"""

    screen_id: str
    monitor_index: int
    monitor_rect: RectTuple
    work_rect: RectTuple
    safe_rect: RectTuple
    taskbar_edges: Tuple[str, ...] = ()
    taskbar_autohide: bool = False
    dpr: float = 1.0


@dataclass(frozen=True)
class HandleSlotRequest:
    """单个磁吸窗口在同侧分组中的把手槽位申请。"""

    entry_id: str
    preferred_center_ratio: float  # [0.0, 1.0] 沿该边的期望中心比例
    title: str = ""
    order_hint: int = 0


@dataclass(frozen=True)
class WindowArrangeSpec:
    """按 F 键自动整理展开态窗口分布时的输入规格。"""

    entry_id: str
    rect: RectTuple
    min_width: int = 320
    min_height: int = 220
    title: str = ""


# ==============================================================================
# 1. Windows 任务栏检测与多屏安全工作区计算 (纯函数 / Win32 安全降级)
# ==============================================================================

_TASKBAR_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}


def get_win32_taskbar_info(cache_ttl: float = 2.0) -> Dict[str, Any]:
    """
    识别 Windows 主任务栏的位置、矩形与自动隐藏状态。
    使用 SHAppBarMessage(ABM_GETTASKBARPOS / ABM_GETSTATE)，失败时安全降级，永不抛异常。
    """
    now = time.monotonic()
    if _TASKBAR_CACHE["data"] is not None and (now - _TASKBAR_CACHE["ts"]) < cache_ttl:
        return dict(_TASKBAR_CACHE["data"])

    result: Dict[str, Any] = {
        "edge": None,
        "rect": None,
        "autohide": False,
    }
    if sys.platform != "win32":
        _TASKBAR_CACHE["ts"] = now
        _TASKBAR_CACHE["data"] = result
        return dict(result)

    try:
        from ctypes import wintypes

        ABM_GETSTATE = 0x00000004
        ABM_GETTASKBARPOS = 0x00000005
        ABS_AUTOHIDE = 0x00000001
        EDGE_MAP = {0: "left", 1: "top", 2: "right", 3: "bottom"}

        class APPBARDATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uCallbackMessage", wintypes.UINT),
                ("uEdge", wintypes.UINT),
                ("rc", wintypes.RECT),
                ("lParam", wintypes.LPARAM),
            ]

        shell32 = ctypes.windll.shell32
        user32 = ctypes.windll.user32
        shell32.SHAppBarMessage.argtypes = [wintypes.DWORD, ctypes.POINTER(APPBARDATA)]
        shell32.SHAppBarMessage.restype = ctypes.c_size_t
        tray_hwnd = user32.FindWindowW("Shell_TrayWnd", None)

        abd = APPBARDATA()
        abd.cbSize = ctypes.sizeof(APPBARDATA)
        abd.hWnd = tray_hwnd

        state = shell32.SHAppBarMessage(ABM_GETSTATE, ctypes.byref(abd))
        result["autohide"] = bool(state & ABS_AUTOHIDE)

        abd_pos = APPBARDATA()
        abd_pos.cbSize = ctypes.sizeof(APPBARDATA)
        abd_pos.hWnd = tray_hwnd
        if shell32.SHAppBarMessage(ABM_GETTASKBARPOS, ctypes.byref(abd_pos)):
            result["edge"] = EDGE_MAP.get(int(abd_pos.uEdge))
            rc = abd_pos.rc
            w = max(0, int(rc.right - rc.left))
            h = max(0, int(rc.bottom - rc.top))
            result["rect"] = (int(rc.left), int(rc.top), w, h)
        elif tray_hwnd:
            rc = wintypes.RECT()
            if user32.GetWindowRect(tray_hwnd, ctypes.byref(rc)):
                w = max(0, int(rc.right - rc.left))
                h = max(0, int(rc.bottom - rc.top))
                result["rect"] = (int(rc.left), int(rc.top), w, h)
                # 兜底推算主任务栏方位
                if w > h:
                    result["edge"] = "top" if rc.top <= 4 else "bottom"
                else:
                    result["edge"] = "left" if rc.left <= 4 else "right"
    except Exception as exc:
        logger.debug("[MagneticDock] get_win32_taskbar_info fallback: %s", exc)

    _TASKBAR_CACHE["ts"] = now
    _TASKBAR_CACHE["data"] = result
    return dict(result)


def _rect_intersects(a: RectTuple, b: RectTuple) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


def build_screen_work_area(
    monitor_rect: RectTuple,
    work_rect: RectTuple,
    monitor_index: int = 0,
    taskbar_info: Optional[Dict[str, Any]] = None,
    dpr: float = 1.0,
    autohide_pad: int = 6,
) -> ScreenWorkArea:
    """
    根据显示器的物理/逻辑全屏矩形与工作区矩形，识别任务栏所在边并计算最终磁吸安全区。
    - 固定任务栏：work_rect 本身已扣除任务栏区域，直接沿 work_rect 边缘避让。
    - 自动隐藏任务栏：若该屏包含自动隐藏任务栏，则在任务栏侧额外留出 autohide_pad 像素安全间距。
    """
    mx, my, mw, mh = (int(monitor_rect[0]), int(monitor_rect[1]), max(1, int(monitor_rect[2])), max(1, int(monitor_rect[3])))
    wx, wy, ww, wh = (int(work_rect[0]), int(work_rect[1]), max(1, int(work_rect[2])), max(1, int(work_rect[3])))

    edges: List[str] = []
    if wx > mx:
        edges.append("left")
    if wy > my:
        edges.append("top")
    if (wx + ww) < (mx + mw):
        edges.append("right")
    if (wy + wh) < (my + mh):
        edges.append("bottom")

    sx, sy, sw, sh = wx, wy, ww, wh
    tb_autohide = False
    if taskbar_info:
        tb_edge = taskbar_info.get("edge")
        tb_rect = taskbar_info.get("rect")
        tb_autohide = bool(taskbar_info.get("autohide", False))
        # 判断主任务栏是否落在本显示器（考虑 DPR 换算）
        on_this_monitor = False
        if tb_rect and tb_edge in VALID_EDGES:
            scale = max(0.5, float(dpr or 1.0))
            scaled_tb = (
                int(round(tb_rect[0] / scale)),
                int(round(tb_rect[1] / scale)),
                max(1, int(round(tb_rect[2] / scale))),
                max(1, int(round(tb_rect[3] / scale))),
            )
            if _rect_intersects(monitor_rect, tb_rect) or _rect_intersects(monitor_rect, scaled_tb):
                on_this_monitor = True
        elif tb_edge in VALID_EDGES and monitor_index == 0:
            on_this_monitor = True

        if on_this_monitor and tb_edge in VALID_EDGES:
            if tb_edge not in edges:
                edges.append(tb_edge)
            if tb_autohide and autohide_pad > 0:
                if tb_edge == "left" and sx == mx:
                    sx += autohide_pad
                    sw = max(100, sw - autohide_pad)
                elif tb_edge == "right" and (sx + sw) == (mx + mw):
                    sw = max(100, sw - autohide_pad)
                elif tb_edge == "top" and sy == my:
                    sy += autohide_pad
                    sh = max(100, sh - autohide_pad)
                elif tb_edge == "bottom" and (sy + sh) == (my + mh):
                    sh = max(100, sh - autohide_pad)

    screen_id = f"mon:{int(monitor_index)}"
    return ScreenWorkArea(
        screen_id=screen_id,
        monitor_index=int(monitor_index),
        monitor_rect=(mx, my, mw, mh),
        work_rect=(wx, wy, ww, wh),
        safe_rect=(sx, sy, sw, sh),
        taskbar_edges=tuple(edges),
        taskbar_autohide=tb_autohide,
        dpr=float(dpr or 1.0),
    )


def get_win32_monitor_areas_for_tk(hwnd: Optional[int] = None) -> Tuple[List[ScreenWorkArea], Optional[ScreenWorkArea]]:
    """供 Tkinter 窗口查询所有显示器的工作区及当前窗口所在显示器。"""
    tb = get_win32_taskbar_info()
    if sys.platform != "win32":
        fallback = build_screen_work_area((0, 0, 1920, 1080), (0, 0, 1920, 1040), 0, tb)
        return [fallback], fallback

    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        monitors: List[Tuple[int, RectTuple, RectTuple]] = []

        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon, _hdc, _lprect, _lparam):
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                m = info.rcMonitor
                w = info.rcWork
                monitors.append((
                    int(hmon),
                    (int(m.left), int(m.top), int(m.right - m.left), int(m.bottom - m.top)),
                    (int(w.left), int(w.top), int(w.right - w.left), int(w.bottom - w.top)),
                ))
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
        if not monitors:
            raise RuntimeError("EnumDisplayMonitors returned empty")

        # 按 (left, top) 确定性排序，与 Qt 多屏排序一致
        monitors.sort(key=lambda item: (item[1][0], item[1][1]))
        target_hmon = int(user32.MonitorFromWindow(int(hwnd), 2)) if hwnd else monitors[0][0]

        areas: List[ScreenWorkArea] = []
        current_area: Optional[ScreenWorkArea] = None
        for idx, (hmon, m_rect, w_rect) in enumerate(monitors):
            area = build_screen_work_area(m_rect, w_rect, monitor_index=idx, taskbar_info=tb, dpr=1.0)
            areas.append(area)
            if hmon == target_hmon:
                current_area = area
        return areas, (current_area or areas[0])
    except Exception as exc:
        logger.debug("[MagneticDock] get_win32_monitor_areas_for_tk fallback: %s", exc)
        fallback = build_screen_work_area((0, 0, 1920, 1080), (0, 0, 1920, 1040), 0, tb)
        return [fallback], fallback


def is_win32_hwnd_alive(hwnd: int, pid: int = 0) -> bool:
    """检查指定 Win32 HWND 是否仍存在。"""
    if not hwnd or sys.platform != "win32":
        return False
    try:
        owner_pid = ctypes.c_ulong()
        thread_id = ctypes.windll.user32.GetWindowThreadProcessId(
            ctypes.c_void_p(hwnd), ctypes.byref(owner_pid)
        )
        return bool(thread_id and (not pid or owner_pid.value == pid))
    except Exception:
        return False


def ensure_win32_topmost_noactivate(hwnd: int) -> None:
    """无侵入将指定窗口维持在 HWND_TOPMOST 层级且不抢占焦点。"""
    if not hwnd or sys.platform != "win32":
        return
    try:
        HWND_TOPMOST = -1
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOACTIVATE = 0x0010
        ctypes.windll.user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            ctypes.c_void_p(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )
    except Exception:
        pass


@lru_cache(maxsize=1)
def _win32_front_api():
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    is_64bit = sys.maxsize > 2**32

    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.IsWindow.argtypes = (wintypes.HWND,)
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = (wintypes.HWND,)
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = (
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    )
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = (wintypes.HWND,)
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = ()
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
    user32.AttachThreadInput.restype = wintypes.BOOL

    if is_64bit:
        get_long = user32.GetWindowLongPtrW
        set_long = user32.SetWindowLongPtrW
        get_long.argtypes = (wintypes.HWND, ctypes.c_int)
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
        set_long.restype = ctypes.c_ssize_t
    else:
        get_long = user32.GetWindowLongW
        set_long = user32.SetWindowLongW
        get_long.argtypes = (wintypes.HWND, ctypes.c_int)
        get_long.restype = wintypes.LONG
        set_long.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.LONG)
        set_long.restype = wintypes.LONG

    kernel32.GetCurrentThreadId.argtypes = ()
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    return user32, kernel32, wintypes, get_long, set_long


def bring_win32_window_to_front(
    hwnd: int,
    *,
    keep_topmost: bool = False,
    activate: bool = True,
    force_foreground: bool = False,
) -> bool:
    """
    将窗口在触发弹出后自动显示到最前面（非置顶态，除非 keep_topmost=True）。
    - 通过 HWND_TOPMOST -> HWND_NOTOPMOST -> HWND_TOP 无闪烁 Z-Order 脉冲，
      解决悬停/无焦点把手点击/跨进程 Q 唤出时被前景窗口遮挡的问题；
    - keep_topmost=False 时显式确保清除 WS_EX_TOPMOST，避免弹出后变成永久置顶。
    """
    if not hwnd or sys.platform != "win32":
        return False
    try:
        user32, kernel32, wintypes, get_long, set_long = _win32_front_api()
        raw_hwnd = wintypes.HWND(int(hwnd))
        root = user32.GetAncestor(raw_hwnd, 2) or raw_hwnd  # GA_ROOT = 2 (含 Tk 外壳)
        if not user32.IsWindow(root):
            return False

        SW_SHOWNOACTIVATE = 4
        SW_RESTORE = 9
        if user32.IsIconic(root):
            user32.ShowWindow(root, SW_RESTORE if activate else SW_SHOWNOACTIVATE)
        elif not user32.IsWindowVisible(root):
            user32.ShowWindow(root, SW_SHOWNOACTIVATE)

        HWND_TOP = wintypes.HWND(0)
        HWND_TOPMOST = wintypes.HWND(-1)
        HWND_NOTOPMOST = wintypes.HWND(-2)
        GWL_EXSTYLE = -20
        WS_EX_TOPMOST = 0x00000008
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_NOACTIVATE = 0x0010
        SWP_FRAMECHANGED = 0x0020
        SWP_SHOWWINDOW = 0x0040
        base_flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW

        if keep_topmost:
            ex_style = get_long(root, GWL_EXSTYLE)
            if not (ex_style & WS_EX_TOPMOST):
                set_long(root, GWL_EXSTYLE, ex_style | WS_EX_TOPMOST)
            user32.SetWindowPos(root, HWND_TOPMOST, 0, 0, 0, 0, base_flags)
        else:
            # Z-Order 最前显示脉冲：先提至桌面最前，再立即恢复为非置顶最前（绝不常驻置顶）
            user32.SetWindowPos(root, HWND_TOPMOST, 0, 0, 0, 0, base_flags)
            user32.SetWindowPos(root, HWND_NOTOPMOST, 0, 0, 0, 0, base_flags)
            ex_style = get_long(root, GWL_EXSTYLE)
            if ex_style & WS_EX_TOPMOST:
                set_long(root, GWL_EXSTYLE, ex_style & ~WS_EX_TOPMOST)
                user32.SetWindowPos(root, HWND_NOTOPMOST, 0, 0, 0, 0, base_flags | SWP_FRAMECHANGED)
            user32.SetWindowPos(root, HWND_TOP, 0, 0, 0, 0, base_flags)

        if activate:
            user32.BringWindowToTop(root)
            user32.SetForegroundWindow(root)
            if force_foreground and user32.GetForegroundWindow() != root:
                fore_hwnd = user32.GetForegroundWindow()
                fore_tid = user32.GetWindowThreadProcessId(fore_hwnd, None) if fore_hwnd else 0
                curr_tid = kernel32.GetCurrentThreadId()
                if fore_tid and curr_tid and fore_tid != curr_tid:
                    attached = bool(user32.AttachThreadInput(curr_tid, fore_tid, True))
                    try:
                        user32.BringWindowToTop(root)
                        user32.SetForegroundWindow(root)
                    finally:
                        if attached:
                            user32.AttachThreadInput(curr_tid, fore_tid, False)
        return True
    except Exception as exc:
        logger.debug("[MagneticDock] bring_win32_window_to_front fallback: %s", exc)
        return False


def _bring_qt_window_to_front(
    widget: Any,
    *,
    keep_topmost: bool = False,
    activate: bool = True,
    force_foreground: bool = False,
) -> bool:
    """触发弹出后将 Qt 窗口提到普通窗口最前（非置顶），Windows 下同步修正 Z-Order。"""
    if widget is None or _is_qt_deleted(widget):
        return False
    widget.raise_()
    if activate:
        widget.activateWindow()
    if sys.platform == "win32":
        from PyQt6.QtWidgets import QApplication

        if QApplication.platformName() == "windows":
            if not force_foreground and _is_win32_left_mouse_down():
                return False
            return bring_win32_window_to_front(
                int(widget.winId()),
                keep_topmost=keep_topmost,
                activate=activate,
                force_foreground=force_foreground,
            )
    return True


def _flush_qt_window_paint(widget: Any) -> None:
    """磁吸弹出后激活布局并异步调度重绘，避免同步 repaint() 在 UI 主线程阻塞重型画布。"""
    if widget is None or _is_qt_deleted(widget):
        return
    try:
        from PyQt6.QtCore import QCoreApplication, QEvent
        from PyQt6.QtWidgets import QApplication

        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen" or QApplication.platformName() == "offscreen":
            return
        lay = widget.layout()
        if lay is not None:
            lay.activate()
        QCoreApplication.sendPostedEvents(widget, QEvent.Type.LayoutRequest)
        widget.update()
    except Exception:
        pass


@lru_cache(maxsize=1)
def _win32_handle_queries():
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user32.WindowFromPoint.argtypes = (wintypes.POINT,)
    user32.WindowFromPoint.restype = wintypes.HWND
    return user32, wintypes.RECT, wintypes.POINT


def _win32_handle_is_frontmost(hwnd: int) -> bool:
    if not hwnd or sys.platform != "win32":
        return False
    user32, rect_type, point_type = _win32_handle_queries()
    root = user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT includes the Tk wrapper.
    if not user32.IsWindowVisible(root) or not (user32.GetWindowLongW(root, -20) & 8):
        return False
    rect = rect_type()
    if not user32.GetWindowRect(root, ctypes.byref(rect)):
        return False
    hit = user32.WindowFromPoint(point_type((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2))
    return bool(hit and user32.GetAncestor(hit, 2) == root)


@lru_cache(maxsize=1)
def _win32_resize_cursor_handles() -> Tuple[int, ...]:
    """加载 Windows 四个方向窗口缩放光标句柄 (IDC_SIZENWSE/NESW/WE/NS)。"""
    if sys.platform != "win32":
        return ()
    try:
        user32 = ctypes.WinDLL("user32")
        user32.LoadCursorW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        user32.LoadCursorW.restype = ctypes.c_void_p
        handles: List[int] = []
        for idc in (32642, 32643, 32644, 32645):
            h = user32.LoadCursorW(None, ctypes.c_void_p(idc))
            if h:
                handles.append(int(h))
        return tuple(handles)
    except Exception:
        return ()


def _win32_probe_allowed(*, allow_tk: bool = False) -> bool:
    if sys.platform != "win32":
        return False
    if not allow_tk:
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen" or "PYTEST_CURRENT_TEST" in os.environ:
            return False
        try:
            from PyQt6.QtWidgets import QApplication

            if QApplication.platformName() != "windows":
                return False
        except Exception:
            return False
    return True


def _is_win32_resize_cursor_active(*, allow_tk: bool = False) -> bool:
    """探测当前系统光标是否为调整窗口大小的双向缩放光标。"""
    if not _win32_probe_allowed(allow_tk=allow_tk):
        return False
    handles = _win32_resize_cursor_handles()
    if not handles:
        return False
    try:
        from ctypes import wintypes

        class CURSORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE),
                ("ptScreenPos", wintypes.POINT),
            ]

        ci = CURSORINFO()
        ci.cbSize = ctypes.sizeof(CURSORINFO)
        if not ctypes.windll.user32.GetCursorInfo(ctypes.byref(ci)):
            return False
        return bool((ci.flags & 1) and int(ci.hCursor or 0) in handles)
    except Exception:
        return False


def _is_win32_left_mouse_down(*, allow_tk: bool = False) -> bool:
    """探测物理鼠标左键是否按下（兼容 Win32 非客户区模态拖拽/缩放循环）。"""
    if not _win32_probe_allowed(allow_tk=allow_tk):
        return False
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
    except Exception:
        return False


# ==============================================================================
# 2. 纯几何算法：四边吸附检测、自适应把手防重叠排布、F 键同侧窗口分布整理
# ==============================================================================


def _clamp(val: int, low: int, high: int) -> int:
    if high < low:
        return low
    return max(low, min(high, val))


def detect_edge_for_rect(
    frame_rect: RectTuple,
    client_rect: RectTuple,
    safe_rect: RectTuple,
    margin: int = 35,
    allow_bottom: bool = True,
    force_nearest: bool = False,
    outer_edges: Sequence[str] = (),
) -> Tuple[Optional[str], RectTuple]:
    """
    检测窗口贴靠的最近安全边框 (top/bottom/left/right)，返回 (edge, target_client_rect)。
    - 同时考量 frame_rect 与 client_rect，解决带标题栏窗口贴顶/贴底偏移导致的吸附不准问题。
    - 贴齐后的坐标严格保证在 safe_rect 内（自动避让 Windows 任务栏）。
    - 当某边属于 outer_edges（无相邻物理显示器）且窗口触及或越过该外边界时，将该边距离记为 0。
    - 当 force_nearest=True（如用户按 F/Q 键手动触发分组归边）时，无视 margin 强制吸附到最近边。
    """
    fx, fy, fw, fh = frame_rect
    cx, cy, cw, ch = client_rect
    sx, sy, sw, sh = safe_rect

    # 窗口边框与客户区差值：
    # - Windows 10/11 下左右下 ~7px 属于透明 DWM 阴影（offscreen 下为 2px 虚拟边），贴边不应向内留缝；
    # - 仅当存在真实实心标题栏 (top_pad >= 16) 时补偿顶部标题栏高度，防止贴顶切掉标题栏。
    raw_top_pad = max(0, cy - fy)
    top_pad = raw_top_pad if raw_top_pad >= 16 else 0

    s_right = sx + sw
    s_bottom = sy + sh
    outer = set(outer_edges or ())

    d_top = 0 if ("top" in outer and (fy <= sy or cy <= sy)) else min(abs(fy - sy), abs(cy - sy))
    d_left = 0 if ("left" in outer and (fx <= sx or cx <= sx)) else min(abs(fx - sx), abs(cx - sx))
    d_right = (
        0
        if ("right" in outer and ((fx + fw) >= s_right or (cx + cw) >= s_right))
        else min(abs((fx + fw) - s_right), abs((cx + cw) - s_right))
    )
    candidates: List[Tuple[int, str]] = [
        (d_top, "top"),
        (d_left, "left"),
        (d_right, "right"),
    ]
    if allow_bottom:
        d_bottom = (
            0
            if ("bottom" in outer and ((fy + fh) >= s_bottom or (cy + ch) >= s_bottom))
            else min(abs((fy + fh) - s_bottom), abs((cy + ch) - s_bottom))
        )
        candidates.append((d_bottom, "bottom"))

    min_dist, best_edge = min(candidates, key=lambda item: item[0])
    if not force_nearest and min_dist >= margin:
        return None, client_rect

    # 计算贴齐后的 client 目标位置，同时钳制在 safe_rect 内部，避免穿屏/被任务栏遮挡
    min_cx = sx
    max_cx = max(min_cx, s_right - cw)
    min_cy = sy + top_pad
    max_cy = max(min_cy, s_bottom - ch)

    target_x = _clamp(cx, min_cx, max_cx)
    target_y = _clamp(cy, min_cy, max_cy)

    if best_edge == "top":
        target_y = min_cy
    elif best_edge == "bottom":
        target_y = max_cy
    elif best_edge == "left":
        target_x = min_cx
    elif best_edge == "right":
        target_x = max_cx

    return best_edge, (int(target_x), int(target_y), int(cw), int(ch))


def compute_axis_ratio(edge: str, rect: RectTuple, safe_rect: RectTuple) -> float:
    """计算窗口中心在所属边框轴线上的归一化比例 [0.0, 1.0]。"""
    rx, ry, rw, rh = rect
    sx, sy, sw, sh = safe_rect
    if edge in ("top", "bottom"):
        center = rx + rw * 0.5
        span = max(1.0, float(sw))
        return max(0.0, min(1.0, (center - sx) / span))
    center = ry + rh * 0.5
    span = max(1.0, float(sh))
    return max(0.0, min(1.0, (center - sy) / span))


def compute_adaptive_handles(
    edge: str,
    safe_rect: RectTuple,
    items: Sequence[HandleSlotRequest],
    *,
    horizontal_thickness: int = 18,
    vertical_thickness: int = 20,
    preferred_horizontal_len: int = 196,
    preferred_vertical_len: int = 196,
    min_handle_len: int = 56,
    gap: int = 8,
    corner_pad: int = 28,
    distribute_evenly: bool = False,
) -> Dict[str, RectTuple]:
    """
    为同屏幕同边框的所有磁吸窗口计算自适应、严格不重叠且完全位于 safe_rect 内的把手矩形。

    不变量保证:
    1. 所有把手完全落在 safe_rect 内部（顶部把手位于 y=safe.top，绝无负坐标不可见问题）。
    2. 任意两个同侧把手严格不重叠。
    3. 窗口增多时自动缩减单条把手长度，释放空间避免拥挤。
    """
    if not items or edge not in VALID_EDGES:
        return {}

    sx, sy, sw, sh = safe_rect
    is_horizontal = edge in ("top", "bottom")
    axis_origin = sx if is_horizontal else sy
    axis_total = sw if is_horizontal else sh
    pref_len = preferred_horizontal_len if is_horizontal else preferred_vertical_len
    thickness = horizontal_thickness if is_horizontal else vertical_thickness

    pad = min(corner_pad, max(4, axis_total // 12))
    avail_start = axis_origin + pad
    avail_end = axis_origin + axis_total - pad
    avail_span = max(40, avail_end - avail_start)

    ordered = sorted(
        items,
        key=lambda it: (round(float(it.preferred_center_ratio), 4), int(it.order_hint), str(it.entry_id)),
    )
    count = len(ordered)

    # 自适应计算单条把手长度与间距
    eff_gap = min(gap, max(0, (avail_span - count) // max(1, count - 1)))
    total_gap = eff_gap * max(0, count - 1)
    max_per_item = max(1, (avail_span - total_gap) // count)
    handle_len = min(max(pref_len, min_handle_len), max_per_item)

    if distribute_evenly or (count * handle_len + total_gap >= avail_span - 8):
        # Spread across the edge with equal free space before, between and after handles.
        free = max(0, avail_span - count * handle_len - total_gap)
        positions = [
            avail_start + i * (handle_len + eff_gap) + round(free * (i + 1) / (count + 1))
            for i in range(count)
        ]
    else:
        # 尽量贴近原窗口沿边位置，同时前向+后向双遍推挤消除任何重叠
        positions = []
        for it in ordered:
            ratio = max(0.0, min(1.0, float(it.preferred_center_ratio)))
            desired_center = avail_start + ratio * avail_span
            pos = int(round(desired_center - handle_len * 0.5))
            pos = _clamp(pos, avail_start, avail_end - handle_len)
            positions.append(pos)

        # 前向推挤
        for i in range(1, count):
            min_allowed = positions[i - 1] + handle_len + eff_gap
            if positions[i] < min_allowed:
                positions[i] = min_allowed

        # 后向回拉（若末尾超出 avail_end）
        overflow = (positions[-1] + handle_len) - avail_end
        if overflow > 0:
            positions[-1] -= overflow
            for i in range(count - 2, -1, -1):
                max_allowed = positions[i + 1] - handle_len - eff_gap
                if positions[i] > max_allowed:
                    positions[i] = max_allowed

        # 最终安全钳制
        if positions[0] < avail_start:
            shift = avail_start - positions[0]
            positions = [p + shift for p in positions]

    result: Dict[str, RectTuple] = {}
    for it, pos in zip(ordered, positions):
        pos = _clamp(int(pos), avail_start, max(avail_start, avail_end - handle_len))
        if edge == "top":
            rect = (pos, sy, handle_len, min(thickness, sh))
        elif edge == "bottom":
            rect = (pos, sy + sh - min(thickness, sh), handle_len, min(thickness, sh))
        elif edge == "left":
            rect = (sx, pos, min(thickness, sw), handle_len)
        else:  # right
            rect = (sx + sw - min(thickness, sw), pos, min(thickness, sw), handle_len)
        result[it.entry_id] = rect

    return result


def compute_arranged_window_geometries(
    edge: str,
    safe_rect: RectTuple,
    specs: Sequence[WindowArrangeSpec],
    gap: int = 6,
) -> Dict[str, RectTuple]:
    """Tile windows along one edge, staggering readable windows when they cannot be tiled."""
    if not specs or edge not in VALID_EDGES:
        return {}

    sx, sy, sw, sh = safe_rect
    horizontal = edge in ("top", "bottom")
    available = sw if horizontal else sh
    depth = sh if horizontal else sw
    axis, across = (2, 3) if horizontal else (3, 2)
    ordered = sorted(specs, key=lambda sp: (compute_axis_ratio(edge, sp.rect, safe_rect), sp.entry_id))
    count = len(ordered)
    gap = min(max(0, gap), max(0, (available - count) // max(1, count - 1)))
    usable = max(1, available - gap * (count - 1))

    def minimum(sp):
        return (sp.min_width, sp.min_height) if horizontal else (sp.min_height, sp.min_width)

    lengths = [_clamp(sp.rect[axis], min(available, minimum(sp)[0]), available) for sp in ordered]
    min_lengths = [min(available, minimum(sp)[0]) for sp in ordered]
    total = sum(lengths)
    if count == 1:
        offsets = [_clamp(ordered[0].rect[axis - 2] - (sx if horizontal else sy), 0, available - lengths[0])]
    elif sum(min_lengths) <= usable:
        if total > usable:
            extra = usable - sum(min_lengths)
            flex = total - sum(min_lengths)
            lengths = [low + extra * (length - low) // flex for low, length in zip(min_lengths, lengths)]
        free = available - sum(lengths) - gap * (count - 1)
        offsets = []
        cursor = 0
        for i, length in enumerate(lengths):
            offsets.append(cursor + round(free * i / (count - 1)))
            cursor += length + gap
    else:
        # The largest minimum sizes have the least room to move, so place them first.
        lengths = [max(low, min(length, available * 55 // 100)) for length, low in zip(lengths, min_lengths)]
        packed = sorted(zip(ordered, lengths), key=lambda item: -item[1])
        ordered, lengths = zip(*packed)
        offsets = [round((available - length) * i / (count - 1)) for i, length in enumerate(lengths)]

    result: Dict[str, RectTuple] = {}
    for sp, offset, length in zip(ordered, offsets, lengths):
        extent = _clamp(sp.rect[across], min(depth, minimum(sp)[1]), depth)
        if horizontal:
            result[sp.entry_id] = (sx + offset, sy if edge == "top" else sy + sh - extent, length, extent)
        else:
            result[sp.entry_id] = (sx if edge == "left" else sx + sw - extent, sy + offset, extent, length)
    return result


def _relative_rect(rect: RectTuple, safe_rect: RectTuple) -> Tuple[float, float, float, float]:
    x, y, w, h = rect
    sx, sy, sw, sh = safe_rect
    return ((x - sx) / sw, (y - sy) / sh, w / sw, h / sh)


def _screen_rect(relative: Sequence[float], safe_rect: RectTuple) -> RectTuple:
    x, y, w, h = relative
    sx, sy, sw, sh = safe_rect
    return (sx + round(x * sw), sy + round(y * sh), max(1, round(w * sw)), max(1, round(h * sh)))


# ==============================================================================
# 3. 跨进程轻量级协同注册表 (TK 进程 <-> ATS 进程 同侧把手避让与 F/Q 同步)
# ==============================================================================


def _default_registry_path() -> Optional[str]:
    custom = os.environ.get("PYQUANT_DOCK_REGISTRY_PATH", "").strip()
    if custom:
        return custom
    # offscreen 测试或 pytest 运行时默认不共享全局临时文件，避免测试互相干扰
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen" or "PYTEST_CURRENT_TEST" in os.environ:
        return None
    try:
        return os.path.join(tempfile.gettempdir(), "pyquant_magnetic_dock_registry_v1.json")
    except Exception:
        return None


class CrossProcessDockRegistry:
    """
    极轻量级本地文件协同层：
    - 仅在吸附/隐藏/展开/整理/关闭时增量原子写入；
    - 读路径带 400ms mtime 缓存，近零开销；
    - 通过 HWND 存活检测 + 45s TTL 自动剔除已退出进程的陈旧记录。
    """

    STALE_TTL_SEC = 45.0
    COMMAND_TTL_SEC = 5.0

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path if path is not None else _default_registry_path()
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._last_read_ts = 0.0
        self._last_mtime = -1.0
        self._cached_data: Dict[str, Any] = {"entries": {}, "commands": {}}
        self._seen_cmd_seq: Dict[str, int] = {}
        self._pending_commands: Dict[str, Tuple[int, Dict[str, Any]]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._path)

    def _read_raw(self, force: bool = False) -> Dict[str, Any]:
        if not self._path:
            return {"entries": {}, "commands": {}}
        with self._lock:
            try:
                if not os.path.exists(self._path):
                    self._cached_data = {"entries": {}, "commands": {}}
                    self._last_mtime = -1.0
                    return self._cached_data
                st = os.stat(self._path)
                sig = (st.st_ino, st.st_mtime_ns, st.st_size)
                if not force and sig == self._last_mtime:
                    return self._cached_data
                with open(self._path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("entries", {})
                    data.setdefault("commands", {})
                    self._cached_data = data
                    self._last_mtime = sig
            except Exception:
                pass
            return self._cached_data

    def _write_raw(self, data: Dict[str, Any]) -> bool:
        if not self._path:
            return False
        from ats.persistence_lock import replace_with_retry

        with self._lock:
            tmp_path = f"{self._path}.{self._pid}.{time.monotonic_ns()}.tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                replace_with_retry(tmp_path, self._path)
                self._cached_data = data
                try:
                    st = os.stat(self._path)
                    self._last_mtime = (st.st_ino, st.st_mtime_ns, st.st_size)
                except Exception:
                    pass
                return True
            except OSError:
                logger.debug("磁吸注册表写入失败", exc_info=True)
                return False
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        logger.debug("磁吸注册表临时文件清理失败", exc_info=True)

    def _update_raw(self, update: Callable[[Dict[str, Any]], None]) -> bool:
        if not self._path:
            return False
        from ats.persistence_lock import directory_write_lock

        with self._lock:
            try:
                directory = os.path.dirname(os.path.abspath(self._path))
                with directory_write_lock(directory, timeout=0.05):
                    data = dict(self._read_raw(force=True))
                    update(data)
                    return self._write_raw(data)
            except OSError:
                logger.debug("磁吸注册表更新失败", exc_info=True)
                return False

    def _prune_stale(self, entries: Dict[str, Any], now_wall: float) -> Dict[str, Any]:
        alive: Dict[str, Any] = {}
        for eid, info in entries.items():
            if not isinstance(info, dict):
                continue
            pid = int(info.get("pid", 0) or 0)
            updated = float(info.get("updated_ts", 0.0) or 0.0)
            if pid == self._pid:
                alive[eid] = info
                continue
            hwnd = int(info.get("hwnd", 0) or 0)
            if hwnd and sys.platform == "win32":
                if not is_win32_hwnd_alive(hwnd, pid):
                    continue
            elif (now_wall - updated) > self.STALE_TTL_SEC:
                continue
            alive[eid] = info
        return alive

    def sync_local_entries(self, local_records: Dict[str, Dict[str, Any]]) -> bool:
        def update(data):
            now_wall = time.time()
            entries = self._prune_stale(dict(data.get("entries", {})), now_wall)
            entries = {k: v for k, v in entries.items() if int(v.get("pid", 0) or 0) != self._pid}
            entries.update({eid: dict(rec, pid=self._pid, updated_ts=now_wall)
                            for eid, rec in local_records.items()})
            data["entries"] = entries

        return self._update_raw(update)

    def get_remote_entries_for_group(self, screen_id: str, edge: str) -> List[Dict[str, Any]]:
        if not self._path:
            return []
        now_wall = time.time()
        data = self._read_raw(force=False)
        entries = self._prune_stale(dict(data.get("entries", {})), now_wall)
        out: List[Dict[str, Any]] = []
        for eid, info in entries.items():
            if int(info.get("pid", 0) or 0) == self._pid:
                continue
            if info.get("screen_id") == screen_id and info.get("edge") == edge:
                item = dict(info)
                item["entry_id"] = eid
                out.append(item)
        return out

    def publish_group_command(self, screen_id: str, edge: str, action: str, *, layout=None) -> None:
        if not self.enabled:
            return
        with self._lock:
            # Keep the last F layout independently of subsequent Q visibility commands.
            key = f"{screen_id}|{edge}|arrange" if layout is not None else f"{screen_id}|{edge}"
            command = dict(action=action, sender_pid=self._pid, ts=time.time())
            if layout is not None:
                command["layout"] = layout
            cmds = self._read_raw(force=True).get("commands")
            prev = cmds.get(key) if isinstance(cmds, dict) else None
            observed_seq = int(prev.get("seq", 0) or 0) if isinstance(prev, dict) else 0
            self._pending_commands[key] = (observed_seq, command)
            self._flush_pending_commands()

    def _flush_pending_commands(self) -> None:
        with self._lock:
            if not self._pending_commands:
                return
            cutoff = time.time() - self.COMMAND_TTL_SEC
            for key, (_, command) in list(self._pending_commands.items()):
                if command["ts"] < cutoff:
                    del self._pending_commands[key]
                    logger.warning("磁吸分组命令未能在时限内发布: %s %s", key, command["action"])
            if not self._pending_commands:
                return

            def update(data):
                cmds = dict(data.get("commands", {}))
                for key, (observed_seq, command) in self._pending_commands.items():
                    prev = cmds.get(key) if isinstance(cmds.get(key), dict) else {}
                    prev_seq = int(prev.get("seq", 0) or 0)
                    # The Windows wall clock can assign the same time to two different actions.
                    if prev_seq == observed_seq or float(prev.get("ts", 0) or 0) < command["ts"]:
                        cmds[key] = dict(command, seq=prev_seq + 1)
                data["commands"] = cmds

            if self._update_raw(update):
                self._pending_commands.clear()

    def poll_remote_commands(self, *, include_layout: bool = False) -> list:
        """返回其他进程最近 5 秒内下发的同侧组命令列表: [(screen_id, edge, action), ...]。"""
        if not self._path:
            return []
        with self._lock:
            self._flush_pending_commands()
            data = self._read_raw(force=False)
            cmds = data.get("commands", {})
            if not isinstance(cmds, dict):
                return []
            now_wall = time.time()
            triggered = []
            for key, cmd in cmds.items():
                if not isinstance(cmd, dict):
                    continue
                if int(cmd.get("sender_pid", 0) or 0) == self._pid:
                    continue
                ts = float(cmd.get("ts", 0.0) or 0.0)
                if (now_wall - ts) > self.COMMAND_TTL_SEC:
                    continue
                seq = int(cmd.get("seq", 0) or 0)
                if seq <= self._seen_cmd_seq.get(key, 0):
                    continue
                self._seen_cmd_seq[key] = seq
                fields = key.split("|")
                if len(fields) in (2, 3):
                    screen_id, edge = fields[:2]
                    action = str(cmd.get("action", ""))
                    if edge in VALID_EDGES and action in ("arrange", "show", "hide"):
                        command = (screen_id, edge, action)
                        layout = cmd.get("layout")
                        triggered.append((*command, layout if isinstance(layout, dict) else None)
                                         if include_layout else command)
            return triggered


# ==============================================================================
# 4. PyQt6 屏幕辅助 & 自适应磁吸把手胶囊条
# ==============================================================================


def _get_qt_screen_areas(widget: Any = None, *, reference_rect: Any = None) -> Tuple[List[ScreenWorkArea], ScreenWorkArea]:
    """
    获取当前所有 QScreen 的 ScreenWorkArea 及目标 widget 所在屏幕。
    屏幕按 (x, y) 确定性排序，与 Win32 EnumDisplayMonitors 保持完全一致的 monitor_index。
    """
    from PyQt6.QtWidgets import QApplication

    tb = get_win32_taskbar_info()
    app = QApplication.instance()
    screens = list(app.screens()) if app is not None else []
    if not screens:
        fallback = build_screen_work_area((0, 0, 1920, 1080), (0, 0, 1920, 1040), 0, tb)
        return [fallback], fallback

    screens.sort(key=lambda s: (s.geometry().x(), s.geometry().y()))

    target_screen = None
    if widget is not None:
        try:
            ref_rect = reference_rect
            if ref_rect is None and getattr(widget, "is_hidden_state", False):
                ref_rect = getattr(widget, "normal_geometry", None)
            if ref_rect is None and hasattr(widget, "geometry"):
                ref_rect = widget.geometry()
            if ref_rect is not None and app is not None:
                target_screen = app.screenAt(ref_rect.center())
        except Exception:
            pass
        if target_screen is None:
            try:
                target_screen = widget.screen()
            except Exception:
                pass
    if target_screen is None and app is not None:
        target_screen = app.primaryScreen()
    if target_screen is None:
        target_screen = screens[0]

    areas: List[ScreenWorkArea] = []
    current_area: Optional[ScreenWorkArea] = None
    for idx, scr in enumerate(screens):
        mg = scr.geometry()
        wg = scr.availableGeometry()
        dpr = 1.0
        try:
            dpr = float(scr.devicePixelRatio() or 1.0)
        except Exception:
            dpr = 1.0
        area = build_screen_work_area(
            (mg.x(), mg.y(), mg.width(), mg.height()),
            (wg.x(), wg.y(), wg.width(), wg.height()),
            monitor_index=idx,
            taskbar_info=tb,
            dpr=dpr,
        )
        areas.append(area)
        if scr is target_screen or scr.geometry() == target_screen.geometry():
            current_area = area

    return areas, (current_area or areas[0])


def _is_editable_text_widget(widget: Any) -> bool:
    """判定控件是否为文本编辑控件（仅可编辑态才应拦截 Q/F 快捷键）。"""
    from PyQt6.QtWidgets import QAbstractSpinBox, QLineEdit, QPlainTextEdit, QTextEdit

    if isinstance(widget, QAbstractSpinBox):
        return not widget.isReadOnly()
    if isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit)):
        return not widget.isReadOnly()
    return False


def _compute_outer_edges(area: ScreenWorkArea, all_areas: Sequence[ScreenWorkArea], tol: int = 8) -> Tuple[str, ...]:
    """返回当前显示器在多屏拓扑中没有相邻显示器的外边界列表。"""
    mx, my, mw, mh = area.monitor_rect
    m_right = mx + mw
    m_bottom = my + mh
    has_left = has_right = has_top = has_bottom = False
    for other in all_areas:
        if other.screen_id == area.screen_id:
            continue
        ox, oy, ow, oh = other.monitor_rect
        o_right = ox + ow
        o_bottom = oy + oh
        vert_overlap = oy < m_bottom and o_bottom > my
        horiz_overlap = ox < m_right and o_right > mx
        if vert_overlap and abs(o_right - mx) <= tol:
            has_left = True
        if vert_overlap and abs(ox - m_right) <= tol:
            has_right = True
        if horiz_overlap and abs(o_bottom - my) <= tol:
            has_top = True
        if horiz_overlap and abs(oy - m_bottom) <= tol:
            has_bottom = True
    outer: List[str] = []
    if not has_left:
        outer.append("left")
    if not has_right:
        outer.append("right")
    if not has_top:
        outer.append("top")
    if not has_bottom:
        outer.append("bottom")
    return tuple(outer)


def _is_qt_deleted(obj: Any) -> bool:
    if obj is None:
        return True
    try:
        from PyQt6 import sip

        return bool(sip.isdeleted(obj))
    except Exception:
        return False


def _ensure_qt_window_visible(widget: Any) -> bool:
    if not widget.isVisible():
        return False
    if sys.platform == "win32":
        from PyQt6.QtWidgets import QApplication

        if QApplication.platformName() == "windows":
            # Native window management can hide the HWND without updating QWidget.
            hwnd = ctypes.c_void_p(int(widget.winId()))
            user32 = ctypes.windll.user32
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
                return bool(user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd))
    return True


def _short_handle_title(raw_title: str, max_chars: int = 8) -> str:
    txt = str(raw_title or "").strip()
    if not txt:
        return "磁吸窗口"
    # 去掉常见前缀 emoji 与括号尾巴，保留高辨识度核心中文名
    for sep in ("|", "｜", " - ", "—", "（", "("):
        if sep in txt:
            left = txt.split(sep, 1)[0].strip()
            if len(left) >= 2:
                txt = left
    cleaned = "".join(ch for ch in txt if ch.isalnum() or "\u4e00" <= ch <= "\u9fff" or ch in "/+-~%.")
    cleaned = cleaned.strip() or txt
    return cleaned[:max_chars]


_HANDLE_COUNT = re.compile(r"[（(]\s*(?:过滤后\s*(\d+)\s*只\s*[/／]\s*)?共\s*(\d+)\s*只\s*[）)]")
_HANDLE_TITLE_SEPARATOR = re.compile(r"\s*[|｜]\s*|\s+[-—]\s+")
_HANDLE_BUCKET = re.compile(r"^([涨跌]幅)\s*(?:超\s*(\d+(?:\.\d+)?)%|(\d+(?:\.\d+)?)%\s*至\s*(\d+(?:\.\d+)?)%)")


def _handle_caption(title: str, full_title: str) -> Tuple[str, str]:
    """Prefer the distinguishing title suffix and keep counts as a separate field."""
    count = _HANDLE_COUNT.search(full_title)
    stats = ""
    if count is not None:
        filtered, total = count.groups()
        stats = f"{filtered}/{total}" if filtered is not None else f"{total}只"
        full_title = full_title[:count.start()].rstrip()
    parts = _HANDLE_TITLE_SEPARATOR.split(full_title, maxsplit=1)
    detail = parts[1].strip() if len(parts) == 2 else ""
    bucket = _HANDLE_BUCKET.match(detail)
    if bucket is not None:
        direction, threshold, low, high = bucket.groups()
        detail = f"{direction}>{threshold}%" if threshold else f"{direction}{low}–{high}%"
    return detail or _short_handle_title(title), stats


def _fit_handle_caption(title: str, stats: str, pixels: int, measure: Callable[[str], int]) -> str:
    suffix = f" · {stats}" if stats else ""
    if measure(title + suffix) <= pixels:
        return title + suffix
    if stats and measure("…" + suffix) > pixels:
        return stats if measure(stats) <= pixels else "…"
    while title and measure(title + "…" + suffix) > pixels:
        title = title[:-1]
    return title + "…" + suffix


class _QtMagneticDockHandleBase:
    """延迟定义 PyQt6 Handle，避免在纯非 Qt 环境中导入失败。"""


def _create_qt_dock_handle_class():
    from PyQt6.QtCore import Qt, QRect, QTimer, QPoint
    from PyQt6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
    from PyQt6.QtWidgets import QMenu, QWidget

    class QtMagneticDockHandle(QWidget):
        """
        独立、无边框、始终置顶的磁吸把手胶囊条。
        - 仅占据自适应把手大小作为磁吸触发热区；
        - 悬停 140ms 或左键单击立刻展开目标窗口；
        - 右键菜单 / 键盘 F 整理同侧分组 / Q 展开整组或收回把手。
        """

        _is_magnetic_dock_handle = True

        def __init__(self, adapter: "QtMagneticDockAdapter") -> None:
            super().__init__(None)
            self._adapter_ref = weakref.ref(adapter)
            self._edge: str = "right"
            self._title: str = adapter.get_handle_title()
            self._full_title = self._title
            self._stats = ""
            self._presentation = None
            self._accent = QColor(adapter.accent_color)
            self._hovered: bool = False
            self._group_count: int = 1

            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setMouseTracking(True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)

            self._hover_expand_timer = QTimer(self)
            self._hover_expand_timer.setSingleShot(True)
            self._hover_expand_timer.setInterval(140)
            self._hover_expand_timer.timeout.connect(self._on_hover_expand_timeout)

            try:
                from ats.ui.styles import TOOLTIP_STYLE, apply_dark_tooltip_palette
                self.setStyleSheet(
                    "QMenu { background-color: #182235; color: #e2e8f0; border: 1px solid #334155; padding: 4px; }"
                    "QMenu::item:selected { background-color: #1e3a5f; color: #00e676; }"
                    + TOOLTIP_STYLE
                )
                apply_dark_tooltip_palette(self)
            except Exception:
                pass

        def update_presentation(
            self, edge: str, rect: RectTuple, title: str, group_count: int = 1, *, full_title: str = ""
        ) -> None:
            target = QRect(int(rect[0]), int(rect[1]), max(12, int(rect[2])), max(12, int(rect[3])))
            presentation = (edge, title, full_title, group_count)
            if self._presentation == presentation and self.geometry() == target:
                return
            self._presentation = presentation
            self._edge = edge
            self._full_title = full_title or title
            self._title, self._stats = _handle_caption(title, self._full_title)
            self._group_count = max(1, int(group_count))
            edge_cn = EDGE_LABELS.get(edge, edge)
            self.setToolTip(
                f"🧲 {self._full_title}（{edge_cn}分组 · {self._group_count}窗）\n"
                f"悬停/单击：展开窗口\n"
                f"F：自适应整理同侧分组 | Q：展开整组 / 收回把手 | 右键：更多"
            )
            if self.geometry() != target:
                self.setGeometry(target)
            self.update()

        def show_handle(self) -> None:
            if self.isVisible() and _win32_handle_is_frontmost(int(self.winId())):
                return
            if not self.isVisible():
                set_window_opacity_safe(self, 0.96 if self._hovered else 0.86)
                self.show()
            if not _ensure_qt_window_visible(self):
                return
            adapter = self._adapter_ref()
            if adapter is not None and adapter._is_left_mouse_down():
                return
            self.raise_()
            try:
                ensure_win32_topmost_noactivate(int(self.winId()))
            except Exception:
                pass

        def hide_handle(self) -> None:
            self._hovered = False
            self._hover_expand_timer.stop()
            if self.isVisible():
                self.hide()

        def _on_hover_expand_timeout(self) -> None:
            adapter = self._adapter_ref()
            if adapter is not None and self._hovered and not adapter._is_left_mouse_down():
                adapter.show_normal_position(from_group_toggle=False, activate=True, force_foreground=False)

        def enterEvent(self, event) -> None:  # noqa: N802
            self._hovered = True
            set_window_opacity_safe(self, 0.98)
            self.update()
            adapter = self._adapter_ref()
            if adapter is None or not adapter._is_left_mouse_down():
                self._hover_expand_timer.start()
            super().enterEvent(event)

        def leaveEvent(self, event) -> None:  # noqa: N802
            self._hovered = False
            self._hover_expand_timer.stop()
            set_window_opacity_safe(self, 0.86)
            self.update()
            super().leaveEvent(event)

        def mousePressEvent(self, event) -> None:  # noqa: N802
            adapter = self._adapter_ref()
            if event.button() == Qt.MouseButton.MiddleButton or (
                event.button() == Qt.MouseButton.LeftButton
                and bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            ):
                self._hover_expand_timer.stop()
                if adapter is not None:
                    def _deferred_toggle(ad=adapter):
                        ad.manager.toggle_group_for_adapter(ad)
                    QTimer.singleShot(0, _deferred_toggle)
                event.accept()
                return
            if event.button() == Qt.MouseButton.LeftButton:
                self._hover_expand_timer.stop()
                if adapter is not None:
                    def _deferred_show(ad=adapter):
                        ad.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)
                    QTimer.singleShot(0, _deferred_show)
                event.accept()
                return
            if event.button() == Qt.MouseButton.RightButton:
                self._hover_expand_timer.stop()
                self._show_context_menu(event.globalPosition().toPoint())
                event.accept()
                return
            super().mousePressEvent(event)

        def keyPressEvent(self, event) -> None:  # noqa: N802
            adapter = self._adapter_ref()
            if adapter is not None:
                if adapter.handle_key_press(event, force_allow=True):
                    return
            super().keyPressEvent(event)

        def _show_context_menu(self, global_pos: QPoint) -> None:
            adapter = self._adapter_ref()
            if adapter is None:
                return
            menu = QMenu(self)
            edge_cn = EDGE_LABELS.get(self._edge, self._edge)
            act_open = menu.addAction(f"🔓 展开「{self._full_title}」")
            act_group_q = menu.addAction(f"⚡ {edge_cn}整组展开 / 收回把手 (Q) [{self._group_count}窗]")
            act_group_f = menu.addAction(f"📐 自适应整理{edge_cn}窗口与把手 (F)")
            menu.addSeparator()
            act_undock = menu.addAction("📌 取消贴边磁吸（恢复自由窗口）")

            chosen = menu.exec(global_pos)
            if chosen == act_open:
                adapter.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)
            elif chosen == act_group_q:
                adapter.manager.toggle_group_for_adapter(adapter)
            elif chosen == act_group_f:
                adapter.manager.arrange_group_for_adapter(adapter)
            elif chosen == act_undock:
                adapter.undock_to_free_window()

        def paintEvent(self, _event) -> None:  # noqa: N802
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = self.rect().adjusted(1, 1, -1, -1)

            bg = QColor("#182235") if not self._hovered else QColor("#223452")
            bg.setAlpha(235 if not self._hovered else 250)
            border = QColor(self._accent)
            border.setAlpha(220 if not self._hovered else 255)

            path = QPainterPath()
            radius = 5.0
            path.addRoundedRect(float(rect.x()), float(rect.y()), float(rect.width()), float(rect.height()), radius, radius)
            painter.fillPath(path, bg)

            pen = QPen(border, 1.3 if not self._hovered else 1.8)
            painter.setPen(pen)
            painter.drawPath(path)

            # 贴边高亮指示条（一眼明确磁吸方向）
            bar_color = QColor(self._accent)
            bar_color.setAlpha(255)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bar_color)
            if self._edge == "top":
                painter.drawRoundedRect(rect.x() + 6, rect.y() + 1, max(8, rect.width() - 12), 3, 1.5, 1.5)
            elif self._edge == "bottom":
                painter.drawRoundedRect(rect.x() + 6, rect.bottom() - 3, max(8, rect.width() - 12), 3, 1.5, 1.5)
            elif self._edge == "left":
                painter.drawRoundedRect(rect.x() + 1, rect.y() + 6, 3, max(8, rect.height() - 12), 1.5, 1.5)
            else:
                painter.drawRoundedRect(rect.right() - 3, rect.y() + 6, 3, max(8, rect.height() - 12), 1.5, 1.5)

            # 清晰可读文字标签
            painter.setPen(QColor("#f8fafc") if self._hovered else QColor("#e2e8f0"))
            font = QFont("Microsoft YaHei", 8)
            font.setBold(True)
            painter.setFont(font)

            if self._edge in ("top", "bottom"):
                text_rect = rect.adjusted(6, 2, -6, -1)
            else:
                painter.translate(rect.center())
                painter.rotate(-90 if self._edge == "left" else 90)
                text_rect = QRect(-rect.height() // 2 + 6, -rect.width() // 2,
                                  max(0, rect.height() - 12), rect.width())

            label = _fit_handle_caption(self._title, self._stats, text_rect.width(),
                                        painter.fontMetrics().horizontalAdvance)
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, label)
            painter.end()

    return QtMagneticDockHandle


_QT_HANDLE_CLS = None


def _get_qt_handle_cls():
    global _QT_HANDLE_CLS
    if _QT_HANDLE_CLS is None:
        _QT_HANDLE_CLS = _create_qt_dock_handle_class()
    return _QT_HANDLE_CLS


# ==============================================================================
# 5. PyQt6 磁吸适配器 (挂载到全部 PyQt6 磁吸窗口)
# ==============================================================================


class QtMagneticDockAdapter:
    """
    单个 PyQt6 磁吸窗口的统一适配器。
    完全保留窗口原有公开属性 (anchor_edge, normal_geometry, is_hidden_state, stays_on_top)，
    并接管贴边吸附、隐藏为自适应把手、悬停展开、移出自动折叠、F 分组整理、Q 同侧组显隐。
    """

    def __init__(
        self,
        widget: Any,
        manager: "MagneticDockManager",
        *,
        title: str = "",
        accent_color: str = "#38bdf8",
        margin: int = 35,
        allow_bottom: bool = True,
        min_width: int = 320,
        min_height: int = 220,
        only_fq_when_anchored: bool = False,
        on_state_saved: Optional[Callable[[], None]] = None,
        on_status_message: Optional[Callable[[str], None]] = None,
        on_after_show: Optional[Callable[[bool], None]] = None,
        fallback_workbench_snap: Optional[Callable[[Any, int], Optional[Tuple[int, int]]]] = None,
    ) -> None:
        self._widget_ref = weakref.ref(widget)
        self.manager = manager
        self.default_title = title
        self.accent_color = accent_color
        self.margin = int(margin)
        self.allow_bottom = bool(allow_bottom)
        self.min_width = int(min_width)
        self.min_height = int(min_height)
        self.only_fq_when_anchored = bool(only_fq_when_anchored)
        self.on_state_saved = on_state_saved
        self.on_status_message = on_status_message
        self.on_after_show = on_after_show
        self.fallback_workbench_snap = fallback_workbench_snap

        cls_name = widget.__class__.__name__
        raw_id = f"qt:{os.getpid()}:{cls_name}:{id(widget)}"
        self.entry_id = hashlib.md5(raw_id.encode("utf-8")).hexdigest()[:12]
        self.screen_id: str = "mon:0"
        self.handle: Any = None
        self.group_pinned_open: bool = False
        self._hiding_to_handle: bool = False
        self._last_screen_area: Optional[ScreenWorkArea] = None
        self._screen_area_ts: float = 0.0
        self._move_guard_timer: Any = None
        self._restore_hide_timer: Any = None
        self._move_guard_until: float = 0.0
        self._expected_rect: Optional[RectTuple] = None
        self._move_filter: Any = None
        self._closed = False
        self._last_resize_mono: float = 0.0
        self._resize_grace_until: float = 0.0
        self._last_edge_intent_mono: float = 0.0
        self._last_nc_activity_mono: float = 0.0
        self._nc_button_down: bool = False
        self._was_left_down: bool = False
        self._leave_started_mono: Optional[float] = None
        self._edge_zone_entered_mono: Optional[float] = None
        self._edge_zone_still_mono: Optional[float] = None
        self._last_edge_cursor_pos: Optional[Tuple[int, int]] = None

        self._install_move_guard_filter(widget)
        try:
            widget.destroyed.connect(self._on_widget_destroyed)
        except Exception:
            pass
        try:
            if hasattr(widget, "windowTitleChanged"):
                widget.windowTitleChanged.connect(self._on_window_title_changed)
        except Exception:
            pass

    def _is_left_mouse_down(self) -> bool:
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication

        return bool(QApplication.mouseButtons() & Qt.MouseButton.LeftButton) or _is_win32_left_mouse_down()

    def _reset_leave_tracking(self) -> None:
        self._leave_started_mono = None
        self._edge_zone_entered_mono = None
        self._edge_zone_still_mono = None
        self._last_edge_cursor_pos = None
        w = self.widget
        if w is not None:
            w.leave_ticks = 0

    def _install_move_guard_filter(self, widget: Any) -> None:
        """保护贴边位置及已收回的窗口，避免系统事件改变磁吸状态，并跟踪边缘缩放/非客户区活动。"""
        try:
            from PyQt6.QtCore import QEvent, QObject

            adapter_ref = weakref.ref(self)

            class _DockMoveGuardFilter(QObject):
                def eventFilter(self, obj, event):  # noqa: N802
                    et = event.type()
                    if et == QEvent.Type.ActivationChange:
                        ad = adapter_ref()
                        # Legacy changeEvent handlers reopen docked windows on activation.
                        # Only the handle, the explicit launcher or the group command can reopen.
                        return ad is not None and ad.is_hidden()
                    if et == QEvent.Type.MouseButtonPress:
                        ad = adapter_ref()
                        if ad is not None and not ad.is_hidden() and obj.isVisible():
                            edge = ad.get_anchor_edge()
                            if edge in VALID_EDGES:
                                ad.manager._last_active_group = (ad.get_screen_area().screen_id, edge)
                        return False
                    if et == QEvent.Type.Show:
                        ad = adapter_ref()
                        if ad is not None:
                            ad._closed = False
                    elif et == QEvent.Type.Resize:
                        ad = adapter_ref()
                        if (
                            ad is not None
                            and not ad.is_hidden()
                            and obj.isVisible()
                            and not getattr(obj, "_in_snap_action", False)
                            and not (obj.isMaximized() or obj.isFullScreen())
                        ):
                            try:
                                size_changed = event.oldSize() != event.size()
                            except Exception:
                                size_changed = True
                            if size_changed:
                                now_mono = time.monotonic()
                                ad._last_resize_mono = now_mono
                                ad._last_edge_intent_mono = now_mono
                                ad._resize_grace_until = max(
                                    ad._resize_grace_until, now_mono + DOCK_POST_RESIZE_GRACE_SEC
                                )
                                ad._reset_leave_tracking()
                                if ad.get_anchor_edge() in VALID_EDGES:
                                    obj.normal_geometry = obj.geometry()
                    elif et == QEvent.Type.NonClientAreaMouseMove:
                        ad = adapter_ref()
                        if ad is not None and not ad.is_hidden():
                            now_mono = time.monotonic()
                            ad._last_nc_activity_mono = now_mono
                            ad._last_edge_intent_mono = now_mono
                            obj._has_hovered_since_show = True
                            ad._reset_leave_tracking()
                    elif et == QEvent.Type.NonClientAreaMouseButtonPress:
                        ad = adapter_ref()
                        if ad is not None and not ad.is_hidden():
                            now_mono = time.monotonic()
                            ad._nc_button_down = True
                            ad._last_nc_activity_mono = now_mono
                            ad._last_edge_intent_mono = now_mono
                            ad._resize_grace_until = max(
                                ad._resize_grace_until, now_mono + DOCK_POST_RESIZE_GRACE_SEC
                            )
                            ad._reset_leave_tracking()
                    elif et == QEvent.Type.NonClientAreaMouseButtonRelease:
                        ad = adapter_ref()
                        if ad is not None:
                            now_mono = time.monotonic()
                            ad._nc_button_down = False
                            ad._last_nc_activity_mono = now_mono
                            ad._resize_grace_until = max(
                                ad._resize_grace_until, now_mono + DOCK_POST_RESIZE_GRACE_SEC
                            )
                            ad._reset_leave_tracking()
                    elif et == QEvent.Type.Move:
                        ad = adapter_ref()
                        if ad is not None and ad.get_anchor_edge() in VALID_EDGES:
                            left_down = ad._is_left_mouse_down()
                            if not left_down:
                                in_guard = time.monotonic() < ad._move_guard_until
                                same_pos = False
                                if ad._expected_rect is not None:
                                    try:
                                        g = obj.geometry()
                                        same_pos = (abs(g.x() - ad._expected_rect[0]) <= 2 and abs(g.y() - ad._expected_rect[1]) <= 2)
                                    except Exception:
                                        pass
                                if in_guard or same_pos:
                                    # 保护期内非拖拽系统 Move 事件：放行给 Qt 内部但屏蔽业务 moveEvent 清空 anchor_edge
                                    return True
                    return False

            self._move_filter = _DockMoveGuardFilter(widget)
            widget.installEventFilter(self._move_filter)
        except Exception:
            pass

    def _arm_move_guard(self, duration_ms: int = 500, expected_rect: Optional[RectTuple] = None) -> None:
        """
        在程序性 show()/setGeometry() 后的短暂时间窗内保持 _in_snap_action=True，
        防止 Qt/Windows 异步投递的 QMoveEvent 误触发 moveEvent 清空 anchor_edge。
        """
        from PyQt6.QtCore import QTimer

        w = self.widget
        if w is None:
            return
        w._in_snap_action = True
        self._move_guard_until = time.monotonic() + (duration_ms / 1000.0)
        if expected_rect is not None:
            self._expected_rect = expected_rect
        snap_timer = getattr(w, "snap_timer", None)
        if snap_timer is not None:
            try:
                snap_timer.stop()
            except Exception:
                pass

        if self._move_guard_timer is None or _is_qt_deleted(self._move_guard_timer):
            self._move_guard_timer = QTimer(w)
            self._move_guard_timer.setSingleShot(True)

            def _release_guard():
                ww = self.widget
                if ww is not None:
                    ww._in_snap_action = False

            self._move_guard_timer.timeout.connect(_release_guard)
        self._move_guard_timer.start(int(duration_ms))

    @property
    def widget(self) -> Any:
        w = self._widget_ref()
        if w is None or _is_qt_deleted(w):
            return None
        return w

    def is_alive(self) -> bool:
        return self.widget is not None

    def get_handle_title(self) -> str:
        w = self.widget
        if self.default_title:
            # 对于动态标题窗口（个股详情、涨跌分布、分时图），优先抽取更具体的 windowTitle
            if w is not None and self.default_title in ("个股详情", "涨跌分布", "分时"):
                try:
                    wt = str(w.windowTitle() or "").strip()
                    if wt:
                        return _short_handle_title(wt, max_chars=9)
                except Exception:
                    pass
            return self.default_title
        if w is not None:
            try:
                wt = str(w.windowTitle() or "").strip()
                if wt:
                    return _short_handle_title(wt, max_chars=9)
            except Exception:
                pass
        return "磁吸窗口"

    def get_anchor_edge(self) -> Optional[str]:
        w = self.widget
        if w is None:
            return None
        edge = getattr(w, "anchor_edge", None)
        return edge if edge in VALID_EDGES else None

    def is_hidden(self) -> bool:
        w = self.widget
        return bool(w is not None and getattr(w, "is_hidden_state", False))

    def is_stays_on_top(self) -> bool:
        w = self.widget
        return bool(w is not None and getattr(w, "stays_on_top", False))

    def can_dock(self) -> bool:
        w = self.widget
        if w is None or self._closed or self.is_stays_on_top():
            return False
        if w.isMaximized() or w.isFullScreen():
            return False
        return self.is_hidden() or w.isVisible()

    def is_eligible_for_group(self) -> bool:
        return self.can_dock() and self.get_anchor_edge() is not None

    def get_screen_area(self, *, force: bool = False) -> ScreenWorkArea:
        now_mono = time.monotonic()
        if not force and self._last_screen_area is not None and (now_mono - self._screen_area_ts) < 1.0:
            return self._last_screen_area
        w = self.widget
        _, area = _get_qt_screen_areas(w)
        self.screen_id = area.screen_id
        self._last_screen_area = area
        self._screen_area_ts = now_mono
        return area

    def get_normal_rect(self) -> RectTuple:
        w = self.widget
        if w is None:
            return (100, 100, 600, 400)
        ng = getattr(w, "normal_geometry", None) if self.get_anchor_edge() else None
        if ng is not None:
            try:
                return (int(ng.x()), int(ng.y()), max(100, int(ng.width())), max(100, int(ng.height())))
            except Exception:
                pass
        g = w.geometry()
        return (int(g.x()), int(g.y()), max(100, int(g.width())), max(100, int(g.height())))

    def _frame_margins(self) -> Tuple[int, int, int, int]:
        w = self.widget
        native = w.windowHandle() if w is not None else None
        if native is None:
            return (0, 0, 0, 0)
        margins = native.frameMargins()
        return margins.left(), margins.top(), margins.right(), margins.bottom()

    def get_arrange_spec(self) -> WindowArrangeSpec:
        w = self.widget
        x, y, width, height = self.get_normal_rect()
        left, top, right, bottom = self._frame_margins()
        return WindowArrangeSpec(
            self.entry_id, (x - left, y - top, width + left + right, height + top + bottom),
            max(self.min_width, w.minimumWidth()) + left + right,
            max(self.min_height, w.minimumHeight()) + top + bottom,
            self.get_handle_title(),
        )

    def apply_arranged_frame(self, edge: str, rect: RectTuple) -> None:
        x, y, width, height = rect
        left, top, right, bottom = self._frame_margins()
        self.apply_arranged_geometry(edge, (x + left, y + top, max(1, width - left - right),
                                           max(1, height - top - bottom)))

    def get_hwnd(self) -> int:
        w = self.widget
        if w is None:
            return 0
        try:
            return int(w.winId())
        except Exception:
            return 0

    def _ensure_handle(self):
        if self.handle is None or _is_qt_deleted(self.handle):
            handle_cls = _get_qt_handle_cls()
            self.handle = handle_cls(self)
        return self.handle

    def _destroy_handle(self) -> None:
        if self.handle is not None and not _is_qt_deleted(self.handle):
            try:
                self.handle.hide_handle()
                self.handle.close()
                self.handle.deleteLater()
            except Exception:
                pass
        self.handle = None

    def _on_widget_destroyed(self, *_args) -> None:
        self._destroy_handle()
        self.manager.unregister_adapter(self)

    def _emit_status(self, msg: str) -> None:
        if self.on_status_message:
            try:
                self.on_status_message(msg)
                return
            except Exception:
                pass
        w = self.widget
        if w is None:
            return
        for attr in ("status_bar", "status_label", "lbl_status"):
            lbl = getattr(w, attr, None)
            if lbl is not None and hasattr(lbl, "setText"):
                try:
                    lbl.setText(msg)
                    return
                except Exception:
                    pass
        if hasattr(w, "_set_status"):
            try:
                w._set_status(msg)
            except Exception:
                pass

    def _trigger_save_state(self) -> None:
        if self.on_state_saved:
            try:
                self.on_state_saved()
                return
            except Exception:
                pass
        w = self.widget
        if w is None:
            return
        if hasattr(w, "_save_window_states"):
            try:
                w._save_window_states(is_open=True)
            except TypeError:
                try:
                    w._save_window_states()
                except Exception:
                    pass
            except Exception:
                pass
        elif hasattr(w, "_save_sbc_geometry"):
            try:
                w._save_sbc_geometry()
            except Exception:
                pass
        elif hasattr(w, "_save_current_filter_and_view_state"):
            try:
                w._save_current_filter_and_view_state()
            except Exception:
                pass

    def _stop_window_anim(self, w: Any) -> None:
        anim = getattr(w, "anim_group", None)
        if anim is not None:
            try:
                anim.stop()
            except Exception:
                pass

    def _flush_programmatic_move_events(self, w: Any) -> None:
        """同步消化本次程序性 show/setGeometry 投递的 Move/Resize 事件，防止后续异步 moveEvent 误清 anchor_edge。"""
        try:
            from PyQt6.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(w, QEvent.Type.Move)
            QCoreApplication.sendPostedEvents(w, QEvent.Type.Resize)
        except Exception:
            pass

    def _apply_geometry(self, rect: RectTuple, *, animate: bool = True, duration: int = 180, snap_feedback: bool = False) -> None:
        from PyQt6.QtCore import QRect

        w = self.widget
        if w is None:
            return
        qrect = QRect(int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if animate and hasattr(w, "start_slide_animation") and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            try:
                w.start_slide_animation(qrect, 1.0, duration=duration, is_snap_feedback=snap_feedback)
                return
            except Exception:
                pass
        self._stop_window_anim(w)
        self._arm_move_guard(500, expected_rect=rect)
        if w.geometry() != qrect:
            w.setGeometry(qrect)
            self._flush_programmatic_move_events(w)
        if w.windowOpacity() != 1.0:
            set_window_opacity_safe(w, 1.0)

    def detect_and_snap(self, force_nearest: bool = False, check_user_drag_flag: bool = False) -> Optional[str]:
        """检测窗口是否靠近当前屏幕四个安全边框之一并自动贴边入组。"""
        from PyQt6.QtCore import QRect, Qt
        from PyQt6.QtWidgets import QApplication

        w = self.widget
        if w is None:
            return None
        if getattr(w, "_dock_suppressed", False):
            snap_timer = getattr(w, "snap_timer", None)
            if snap_timer is not None:
                snap_timer.stop()
            return None
        if getattr(w, "is_hidden_state", False):
            return self.get_anchor_edge()
        try:
            if w.isMaximized() or w.isFullScreen() or w.isMinimized():
                return None
        except Exception:
            pass
        if getattr(w, "_is_programmatic_move", False) and not force_nearest:
            return None

        if not force_nearest and self._is_left_mouse_down():
            snap_timer = getattr(w, "snap_timer", None)
            if snap_timer is not None:
                snap_timer.start(260)
            return None

        if check_user_drag_flag and not force_nearest:
            if not getattr(w, "_is_user_dragging", False):
                return None
            w._is_user_dragging = False

        w._is_dragging = False

        if getattr(w, "stays_on_top", False):
            w.anchor_edge = None
            w.normal_geometry = None
            self.hide_handle_only()
            self.manager.refresh_all_groups()
            return None

        all_areas, area = _get_qt_screen_areas(w)
        self.screen_id = area.screen_id
        self._last_screen_area = area
        self._screen_area_ts = time.monotonic()
        outer_edges = _compute_outer_edges(area, all_areas)
        cg = w.geometry()
        fg = w.frameGeometry()
        client_rect = (cg.x(), cg.y(), cg.width(), cg.height())
        frame_rect = (fg.x(), fg.y(), fg.width(), fg.height())

        old_group = (self.screen_id, self.get_anchor_edge())
        edge, target_rect = detect_edge_for_rect(
            frame_rect,
            client_rect,
            area.safe_rect,
            margin=self.margin,
            allow_bottom=self.allow_bottom,
            force_nearest=force_nearest,
            outer_edges=outer_edges,
        )

        if edge is not None:
            w.anchor_edge = edge
            w.normal_geometry = QRect(*target_rect)
            self.group_pinned_open = False
            w._has_hovered_since_show = True
            w._last_show_time = time.time()
            if target_rect == client_rect:
                if w.windowOpacity() != 1.0:
                    set_window_opacity_safe(w, 1.0)
            else:
                self._apply_geometry(target_rect, animate=not force_nearest, duration=180, snap_feedback=True)
            hover_timer = getattr(w, "hover_timer", None)
            self._start_hover_timer(hover_timer, only_if_inactive=True)
            edge_cn = EDGE_LABELS.get(edge, edge)
            self._emit_status(f"🧲 已磁吸至{edge_cn}分组（F 整理同侧，Q 展开整组 / 收回把手）")
            self.manager.refresh_group(area.screen_id, edge)
            if old_group[1] and old_group != (area.screen_id, edge):
                self.manager.refresh_group(*old_group)
            self._trigger_save_state()
            return edge

        # 若未靠屏幕边缘且提供了主工作台吸附回调（如 SBC 分时图）
        if self.fallback_workbench_snap is not None:
            try:
                wb_pos = self.fallback_workbench_snap(w, self.margin)
                if wb_pos is not None:
                    wx, wy = wb_pos
                    w.anchor_edge = None
                    w.normal_geometry = QRect(wx, wy, cg.width(), cg.height())
                    self._apply_geometry((wx, wy, cg.width(), cg.height()), animate=True, duration=200, snap_feedback=True)
                    self.hide_handle_only()
                    if old_group[1]:
                        self.manager.refresh_group(*old_group)
                    return None
            except Exception:
                pass

        # 脱离边缘，恢复自由窗口
        w.anchor_edge = None
        w.normal_geometry = None
        self.group_pinned_open = False
        self.hide_handle_only()
        hover_timer = getattr(w, "hover_timer", None)
        if hover_timer is not None and hover_timer.isActive():
            hover_timer.stop()
        if old_group[1]:
            self.manager.refresh_group(*old_group)
        self._trigger_save_state()
        return None

    def hide_to_edge(self, *, from_group_toggle: bool = False) -> bool:
        """
        核心优化：隐藏主窗口并在安全屏幕边缘内侧展示独立、置顶、自适应大小的磁吸把手条。
        - 彻底修复顶部隐藏不可见 Bug（绝不把主窗推向屏幕外负坐标）；
        - 彻底修复双屏穿屏问题；
        - 仅以把手作为磁吸触发区，同侧多窗自动防重叠排布。
        """
        from PyQt6.QtCore import QRect

        w = self.widget
        if w is None or getattr(w, "stays_on_top", False):
            return False
        try:
            if w.isMaximized() or w.isFullScreen():
                return False
        except Exception:
            pass

        edge = self.get_anchor_edge()
        if edge not in VALID_EDGES:
            return False

        if self._restore_hide_timer is not None:
            self._restore_hide_timer.stop()
        self._reset_leave_tracking()
        self._nc_button_down = False
        if getattr(w, "normal_geometry", None) is None:
            g = w.geometry()
            w.normal_geometry = QRect(g.x(), g.y(), g.width(), g.height())

        # 若已处于隐藏态，只需确保把手刷新可见
        self._stop_window_anim(w)
        snap_timer = getattr(w, "snap_timer", None)
        if snap_timer is not None:
            try:
                snap_timer.stop()
            except Exception:
                pass
        if not self.is_hidden():
            self._hide_generation = getattr(self, "_hide_generation", 0) + 1
        w.is_hidden_state = True
        area = self.get_screen_area(force=True)
        try:
            self.manager.refresh_group(area.screen_id, edge, sync_remote=not from_group_toggle)
            if not self.ensure_handle_visible():
                raise RuntimeError("dock handle was not shown")
        except Exception:
            logger.exception("磁吸把手创建失败，恢复窗口 %s", self.get_handle_title())
            self.show_normal_position()
            return False
        self.group_pinned_open = False

        # 停止原窗口 hover_timer（隐藏态改由把手事件驱动，零轮询开销）
        hover_timer = getattr(w, "hover_timer", None)
        if hover_timer is not None and hover_timer.isActive():
            hover_timer.stop()

        # 隐藏主窗口本体（设置标志保护 hideEvent 不误清状态）
        self._hiding_to_handle = True
        w._dock_hiding_to_handle = True
        try:
            if w.isVisible():
                w.hide()
        finally:
            self._hiding_to_handle = False
            w._dock_hiding_to_handle = False

        self._trigger_save_state()
        return True

    def show_normal_position(
        self,
        *,
        from_group_toggle: bool = False,
        activate: bool = True,
        force_foreground: Optional[bool] = None,
    ) -> bool:
        """从磁吸把手平滑恢复展开至原位置并自动在最前显示（非置顶）；支持组内批量展开。"""
        from PyQt6.QtCore import QRect, QTimer

        w = self.widget
        if w is None:
            return False
        if force_foreground is None:
            force_foreground = bool(activate)

        if self._restore_hide_timer is not None:
            self._restore_hide_timer.stop()
        self._reset_leave_tracking()
        self._nc_button_down = False
        was_hidden = bool(getattr(w, "is_hidden_state", False))
        edge = self.get_anchor_edge()
        area = self.get_screen_area(force=True)

        if was_hidden:
            w.is_hidden_state = False
            w._is_auto_popping = True
            QTimer.singleShot(500, lambda: setattr(w, "_is_auto_popping", False) if not _is_qt_deleted(w) else None)
            w._last_show_time = time.time()
            w._has_hovered_since_show = False

        if from_group_toggle:
            self.group_pinned_open = True
            w._last_show_time = time.time()
            w._has_hovered_since_show = False
            w.leave_ticks = 0
        else:
            self.group_pinned_open = False

        # 自愈校验 normal_geometry，保证展开坐标完全落在当前屏幕 safe_rect 内（绝不越界/不压任务栏）
        sx, sy, sw, sh = area.safe_rect
        if w.windowHandle() is None:
            w.winId()
        left, top, right, bottom = self._frame_margins()
        sx, sy = sx + left, sy + top
        sw, sh = max(1, sw - left - right), max(1, sh - top - bottom)
        ng = getattr(w, "normal_geometry", None) if edge else None
        if ng is None:
            g = w.geometry()
            ng = QRect(g.x(), g.y(), max(self.min_width, g.width()), max(self.min_height, g.height()))

        nw = min(max(self.min_width, w.minimumWidth(), ng.width()), sw)
        nh = min(max(self.min_height, w.minimumHeight(), ng.height()), sh)
        nx = _clamp(ng.x(), sx, max(sx, sx + sw - nw))
        ny = _clamp(ng.y(), sy, max(sy, sy + sh - nh))

        if edge == "left":
            nx = sx
        elif edge == "right":
            nx = sx + sw - nw
        elif edge == "top":
            ny = sy
        elif edge == "bottom":
            ny = sy + sh - nh

        fixed_rect = (int(nx), int(ny), int(nw), int(nh))
        if edge in VALID_EDGES:
            w.normal_geometry = QRect(*fixed_rect)

        self._stop_window_anim(w)
        self._arm_move_guard(500, expected_rect=fixed_rect)
        w._dock_restoring_from_handle = bool(was_hidden)
        target_qrect = QRect(*fixed_rect)
        geometry_changed = False
        try:
            if w.isMinimized():
                w.showNormal()
                geometry_changed = True
            else:
                if was_hidden and w.geometry() != target_qrect:
                    w.setGeometry(target_qrect)
                    geometry_changed = True
                w.show()
        finally:
            w._dock_restoring_from_handle = False
        if w.geometry() != target_qrect:
            w.setGeometry(target_qrect)
            geometry_changed = True
        if was_hidden or geometry_changed:
            self._flush_programmatic_move_events(w)
        if w.windowOpacity() != 1.0:
            set_window_opacity_safe(w, 1.0)
        if not _ensure_qt_window_visible(w):
            w.is_hidden_state = was_hidden
            self.group_pinned_open = False
            return False
        self.hide_handle_only()

        _bring_qt_window_to_front(
            w,
            keep_topmost=self.is_stays_on_top(),
            activate=activate,
            force_foreground=bool(force_foreground),
        )
        _flush_qt_window_paint(w)

        hover_timer = getattr(w, "hover_timer", None)
        if hover_timer is not None:
            if from_group_toggle:
                hover_timer.stop()
            elif edge in VALID_EDGES and not self.is_stays_on_top() and not hover_timer.isActive():
                self._start_hover_timer(hover_timer, only_if_inactive=True)

        if edge in VALID_EDGES and not from_group_toggle:
            self.manager.refresh_group(area.screen_id, edge)

        if self.on_after_show is not None:
            try:
                self.on_after_show(was_hidden)
            except Exception:
                pass
        self._trigger_save_state()
        return True

    def _start_hover_timer(self, hover_timer: Any, *, only_if_inactive: bool = True) -> None:
        if hover_timer is None:
            return
        if only_if_inactive:
            try:
                if hover_timer.isActive():
                    return
            except Exception:
                pass
        try:
            from PyQt6.QtCore import Qt as _Qt
            hover_timer.setTimerType(_Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        try:
            if hover_timer.interval() != 100:
                hover_timer.setInterval(100)
        except Exception:
            pass
        hover_timer.start()

    def check_hover(self) -> None:
        """
        展开态离开自动折叠检测：
        - 隐藏态完全由把手条事件驱动，此处直接休眠（0 开销）；
        - 按 Q 键展开整组期间 (group_pinned_open=True) 保持常开直到再次按 Q 或用户手动操作后离开；
        - 弹出下拉框/菜单期间绝不误折叠；
        - 针对边缘调整大小增加 16px 保护带、Win32 缩放光标识别、Resize/非客户区活动宽限期与时间驱动延迟，
          彻底避免鼠标在窗口边缘尚未出现拖动把手就提前磁吸收起。
        """
        from PyQt6.QtGui import QCursor
        from PyQt6.QtWidgets import QApplication

        w = self.widget
        if w is None:
            return

        if getattr(w, "_dock_suppressed", False) or self.group_pinned_open or self.is_stays_on_top() or self.is_hidden():
            hover_timer = getattr(w, "hover_timer", None)
            if hover_timer is not None and hover_timer.isActive():
                hover_timer.stop()
            return

        try:
            if not w.isVisible() or w.isMaximized() or w.isFullScreen():
                hover_timer = getattr(w, "hover_timer", None)
                if hover_timer is not None and hover_timer.isActive():
                    hover_timer.stop()
                return
        except Exception:
            return

        edge = self.get_anchor_edge()
        if edge not in VALID_EDGES:
            hover_timer = getattr(w, "hover_timer", None)
            if hover_timer is not None and hover_timer.isActive():
                hover_timer.stop()
            return

        # 低功耗/待机且键鼠空闲时降低 hover_timer 轮询频率，移动鼠标或交易时段瞬时恢复 100ms
        try:
            hover_timer = getattr(w, "hover_timer", None)
            if hover_timer is not None and hover_timer.isActive():
                from power_mode_bridge import get_power_mode as _pmb_mode, get_idle_seconds as _pmb_idle
                _pmode = _pmb_mode()
                _idle_s = _pmb_idle()
                if _pmode == "deep_low_power" and _idle_s >= 3.0:
                    _desired_hover_ms = 2000
                elif _pmode == "standby" and _idle_s >= 3.0:
                    _desired_hover_ms = 500
                else:
                    _desired_hover_ms = 100
                if hover_timer.interval() != _desired_hover_ms:
                    hover_timer.setInterval(_desired_hover_ms)
        except Exception:
            pass

        if getattr(w, "_in_snap_action", False):
            return

        now_mono = time.monotonic()
        now_wall = time.time()

        left_down = self._is_left_mouse_down()
        if left_down:
            self._was_left_down = True
            w.hover_ticks = 0
            self._reset_leave_tracking()
            return
        self._nc_button_down = False
        if self._was_left_down:
            self._was_left_down = False
            if (now_mono - max(self._last_resize_mono, self._last_edge_intent_mono, self._last_nc_activity_mono)) < 3.0:
                self._resize_grace_until = max(self._resize_grace_until, now_mono + DOCK_POST_RESIZE_GRACE_SEC)

        # 存在弹出菜单/ComboBox下拉列表/模态对话框时不自动收起
        if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
            self._reset_leave_tracking()
            return

        frame_rect = w.frameGeometry()
        outer_resize_rect = frame_rect.adjusted(
            -DOCK_EDGE_RESIZE_OUTER_MARGIN,
            -DOCK_EDGE_RESIZE_OUTER_MARGIN,
            DOCK_EDGE_RESIZE_OUTER_MARGIN,
            DOCK_EDGE_RESIZE_OUTER_MARGIN,
        )
        cursor_zone_rect = frame_rect.adjusted(
            -DOCK_RESIZE_CURSOR_ZONE_MARGIN,
            -DOCK_RESIZE_CURSOR_ZONE_MARGIN,
            DOCK_RESIZE_CURSOR_ZONE_MARGIN,
            DOCK_RESIZE_CURSOR_ZONE_MARGIN,
        )
        mouse_pos = QCursor.pos()

        # A. 鼠标在窗口本体内
        if frame_rect.contains(mouse_pos):
            w._has_hovered_since_show = True
            self._reset_leave_tracking()
            dist_to_inner_edge = min(
                mouse_pos.x() - frame_rect.left(),
                frame_rect.right() - mouse_pos.x(),
                mouse_pos.y() - frame_rect.top(),
                frame_rect.bottom() - mouse_pos.y(),
            )
            if dist_to_inner_edge <= DOCK_EDGE_RESIZE_INNER_MARGIN:
                self._last_edge_intent_mono = now_mono
            return

        # B. 尚未在本次弹出后进入过窗口
        if not getattr(w, "_has_hovered_since_show", False):
            self._reset_leave_tracking()
            return

        # C. 系统光标已切换为调整大小双向光标且在窗口周边 22px 内
        if cursor_zone_rect.contains(mouse_pos) and _is_win32_resize_cursor_active():
            self._last_edge_intent_mono = now_mono
            self._reset_leave_tracking()
            return

        # D. 弹出后初始宽限期 & 缩放/松手/非客户区宽限期
        if (now_wall - float(getattr(w, "_last_show_time", 0.0) or 0.0)) < DOCK_POST_SHOW_GRACE_SEC:
            self._reset_leave_tracking()
            return
        if now_mono < self._resize_grace_until or (now_mono - self._last_nc_activity_mono) < DOCK_NC_ACTIVITY_GRACE_SEC:
            self._reset_leave_tracking()
            return

        # E. 鼠标位于外围 16px 边缘调整保护带
        if outer_resize_rect.contains(mouse_pos):
            self._last_edge_intent_mono = now_mono
            self._leave_started_mono = None
            cur_xy = (mouse_pos.x(), mouse_pos.y())
            if self._edge_zone_entered_mono is None:
                self._edge_zone_entered_mono = now_mono
                self._edge_zone_still_mono = now_mono
                self._last_edge_cursor_pos = cur_xy
                w.leave_ticks = 1
                return
            if (
                self._last_edge_cursor_pos is None
                or (abs(cur_xy[0] - self._last_edge_cursor_pos[0]) + abs(cur_xy[1] - self._last_edge_cursor_pos[1])) >= 2
            ):
                self._last_edge_cursor_pos = cur_xy
                self._edge_zone_still_mono = now_mono
            still_elapsed = now_mono - (self._edge_zone_still_mono or now_mono)
            total_elapsed = now_mono - self._edge_zone_entered_mono
            w.leave_ticks = int(getattr(w, "leave_ticks", 0)) + 1
            if still_elapsed >= DOCK_EDGE_ZONE_LEAVE_DELAY_SEC or total_elapsed >= DOCK_EDGE_ZONE_MAX_HOLD_SEC:
                self._reset_leave_tracking()
                self.hide_to_edge()
            return

        # F. 鼠标明确远离窗口（超出 outer_resize_rect）
        self._edge_zone_entered_mono = None
        self._edge_zone_still_mono = None
        self._last_edge_cursor_pos = None
        if self._leave_started_mono is None:
            self._leave_started_mono = now_mono
        w.leave_ticks = int(getattr(w, "leave_ticks", 0)) + 1
        required_delay = (
            DOCK_EDGE_SLIP_LEAVE_DELAY_SEC
            if (now_mono - self._last_edge_intent_mono) < DOCK_EDGE_INTENT_TTL_SEC
            else DOCK_NORMAL_LEAVE_DELAY_SEC
        )
        if (now_mono - self._leave_started_mono) >= required_delay:
            self._reset_leave_tracking()
            self.hide_to_edge()

    def handle_key_press(self, event, *, force_allow: bool = False) -> bool:
        """
        统一处理 F（同侧磁吸分组与自适应整理）与 Q（同侧分组最前显示/隐藏）。
        返回 True 表示已消费该按键事件。
        """
        from PyQt6.QtCore import Qt

        w = self.widget
        if w is None:
            return False

        key = event.key()
        if key not in (Qt.Key.Key_F, Qt.Key.Key_Q):
            return False

        modifiers = event.modifiers()
        if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
            return False

        if not force_allow:
            # 文本输入状态下绝不拦截 F / Q（只读文本框不拦截）
            try:
                from PyQt6.QtWidgets import QApplication
                from ats.ui.styles import is_editing_text

                focus_w = QApplication.focusWidget()
                if focus_w is not None and _is_editable_text_widget(focus_w):
                    return False
                if focus_w is None and is_editing_text(w):
                    return False
            except Exception:
                pass
            if self.only_fq_when_anchored and self.get_anchor_edge() is None:
                return False

        if event.isAutoRepeat():
            event.accept()
            return True

        if key == Qt.Key.Key_F:
            self.manager.arrange_group_for_adapter(self)
            event.accept()
            return True

        if key == Qt.Key.Key_Q:
            self.manager.toggle_group_for_adapter(self)
            event.accept()
            return True

        return False

    def apply_arranged_geometry(self, edge: str, rect: RectTuple) -> None:
        """响应 F 键整理，更新本窗口的目标展开几何并按当前显隐态平滑到位。"""
        from PyQt6.QtCore import QRect

        w = self.widget
        if w is None or getattr(w, "stays_on_top", False):
            return
        w.anchor_edge = edge
        w.normal_geometry = QRect(*rect)
        if not getattr(w, "is_hidden_state", False) and w.isVisible() and not w.isMinimized():
            w._has_hovered_since_show = True
            w._last_show_time = time.time()
            self._apply_geometry(rect, animate=False)
            hover_timer = getattr(w, "hover_timer", None)
            if hover_timer is not None and not self.group_pinned_open and not hover_timer.isActive():
                self._start_hover_timer(hover_timer, only_if_inactive=True)
        self._trigger_save_state()

    def update_handle_geometry(self, edge: str, rect: RectTuple, group_count: int, should_show: bool) -> None:
        if not should_show:
            self.hide_handle_only()
            return
        h = self._ensure_handle()
        w = self.widget
        h.update_presentation(edge, rect, self.get_handle_title(), group_count=group_count,
                              full_title=w.windowTitle() if w is not None else "")
        h.show_handle()

    def hide_handle_only(self) -> None:
        if self.handle is not None and not _is_qt_deleted(self.handle):
            self.handle.hide_handle()

    def _on_window_title_changed(self, new_title: str = "") -> None:
        if not self.is_hidden() or self.handle is None or _is_qt_deleted(self.handle):
            return
        try:
            if not self.handle.isVisible():
                return
            w = self.widget
            edge = self.get_anchor_edge() or "top"
            geo = self.handle.geometry()
            rect = (geo.x(), geo.y(), geo.width(), geo.height())
            group_count = getattr(self.handle, "_group_count", 1)
            full_title = str(new_title or (w.windowTitle() if w is not None else ""))
            self.handle.update_presentation(
                edge, rect, self.get_handle_title(), group_count=group_count, full_title=full_title
            )
        except Exception:
            pass

    def ensure_handle_visible(self) -> bool:
        handle = self.handle
        return handle is not None and not _is_qt_deleted(handle) and _ensure_qt_window_visible(handle)

    def undock_to_free_window(self) -> None:
        """从磁吸贴边恢复为普通自由窗口。"""
        w = self.widget
        if w is None:
            return
        old_group = (self.screen_id, self.get_anchor_edge())
        if getattr(w, "is_hidden_state", False):
            self.show_normal_position(from_group_toggle=False)
        w.anchor_edge = None
        w.normal_geometry = None
        self.group_pinned_open = False
        self.hide_handle_only()
        hover_timer = getattr(w, "hover_timer", None)
        if hover_timer is not None and hover_timer.isActive():
            hover_timer.stop()
        if old_group[1]:
            self.manager.refresh_group(*old_group)
        self._emit_status("📌 已取消磁吸贴边，恢复自由悬浮窗口")
        self._trigger_save_state()

    def on_stays_on_top_changed(self, on_top: bool) -> None:
        """置顶与磁吸严格互斥：置顶开启时立即清除把手与贴边锚定。"""
        if on_top:
            old_group = (self.screen_id, self.get_anchor_edge())
            self.group_pinned_open = False
            self.hide_handle_only()
            w = self.widget
            if w is not None:
                if getattr(w, "is_hidden_state", False):
                    w.is_hidden_state = False
                    if getattr(w, "normal_geometry", None) is not None:
                        w.setGeometry(w.normal_geometry)
                    w.show()
                w.anchor_edge = None
                w.normal_geometry = None
                set_window_opacity_safe(w, 1.0)
            if old_group[1]:
                self.manager.refresh_group(*old_group)

    def on_window_closed(self) -> None:
        old_group = (self.screen_id, self.get_anchor_edge())
        self._closed = True
        if self._restore_hide_timer is not None:
            self._restore_hide_timer.stop()
        self.group_pinned_open = False
        self._destroy_handle()
        if old_group[1]:
            self.manager.refresh_group(*old_group)

    def on_window_reopened(self) -> None:
        """同一窗口对象关闭后再次打开时恢复磁吸管理。"""
        if not self._closed:
            return
        self._closed = False
        self.manager.register_adapter(self)

    def prepare_restored_dock(self, hidden: bool, delay_ms: int = 80) -> None:
        """保护初次显示时投递的 Move，并允许显式唤醒取消延迟收起。"""
        from PyQt6.QtCore import QTimer

        w = self.widget
        if w is None or self.get_anchor_edge() is None:
            return
        self._arm_move_guard(delay_ms + 500, expected_rect=self.get_normal_rect())
        if hidden:
            if self._restore_hide_timer is None:
                self._restore_hide_timer = QTimer(w)
                self._restore_hide_timer.setSingleShot(True)
                self._restore_hide_timer.timeout.connect(self.hide_to_edge)
            self._restore_hide_timer.start(delay_ms)

    def is_restore_hide_pending(self) -> bool:
        return self._restore_hide_timer is not None and self._restore_hide_timer.isActive()

    def restore_snapshot_geometry(
        self, rect: RectTuple, *, edge: Optional[str], hidden: bool, maximized: bool = False,
        infer_edge: bool = False,
    ) -> None:
        from PyQt6.QtCore import QRect

        w = self.widget
        if w is None:
            return
        old_group = (self.screen_id, self.get_anchor_edge())
        if self._restore_hide_timer is not None:
            self._restore_hide_timer.stop()
        self._stop_window_anim(w)
        self.group_pinned_open = False
        self.hide_handle_only()
        if infer_edge and hidden and edge not in VALID_EDGES:
            _, area = _get_qt_screen_areas(w, reference_rect=QRect(*rect))
            edge, _ = detect_edge_for_rect(
                rect, rect, area.safe_rect, allow_bottom=self.allow_bottom, force_nearest=True
            )
        self._closed = False
        w.anchor_edge = edge if edge in VALID_EDGES and not (self.is_stays_on_top() or maximized) else None
        w.normal_geometry = QRect(*rect) if w.anchor_edge else None
        w.is_hidden_state = False
        w._is_dragging = False
        w._has_hovered_since_show = False
        w.leave_ticks = 0
        self._arm_move_guard(expected_rect=rect)
        set_window_opacity_safe(w, 1.0)
        if maximized:
            w.showMaximized()
        elif hidden and w.anchor_edge:
            w.setGeometry(*rect)
            if w.isMaximized() or w.isFullScreen() or w.isMinimized():
                w.showNormal()
                w.setGeometry(*rect)
            self.hide_to_edge()
        else:
            w.showNormal()
            w._in_snap_action = True
            w.setGeometry(*rect)
            hover_timer = getattr(w, "hover_timer", None)
            if w.anchor_edge and hover_timer is not None:
                self._start_hover_timer(hover_timer, only_if_inactive=False)
        self._flush_programmatic_move_events(w)
        if old_group[1]:
            self.manager._shown_remote_hidden.pop(old_group, None)
        self.on_snapshot_restored()

    def on_snapshot_restored(self) -> None:
        self.group_pinned_open = False
        self.hide_handle_only()
        edge = self.get_anchor_edge()
        if edge is not None:
            self.manager._shown_remote_hidden.pop((self.get_screen_area().screen_id, edge), None)
        self.manager.refresh_all_groups()


# ==============================================================================
# 6. Tkinter 专属磁吸把手与适配器 (TkDragonLeaderMonitor 及通用 Tk 磁吸窗)
# ==============================================================================


class TkMagneticDockHandle:
    """Tkinter 独立无边框置顶自适应磁吸把手条。"""

    def __init__(self, adapter: "TkMagneticDockAdapter") -> None:
        import tkinter as tk

        self._adapter_ref = weakref.ref(adapter)
        self._tk = tk
        self._top: Optional[tk.Toplevel] = None
        self._canvas: Optional[tk.Canvas] = None
        self._edge: str = "right"
        self._title: str = adapter.get_handle_title()
        self._full_title = self._title
        self._stats = ""
        self._presentation = None
        self._accent: str = adapter.accent_color
        self._hovered: bool = False
        self._hover_after_id: Optional[str] = None
        self._group_count: int = 1
        self._rect: RectTuple = (0, 0, 20, 120)

    def _ensure_widget(self) -> bool:
        adapter = self._adapter_ref()
        if adapter is None or not adapter.is_alive():
            return False
        if self._top is not None:
            try:
                if self._top.winfo_exists():
                    return True
            except Exception:
                pass
        tk = self._tk
        master = getattr(adapter.widget, "master", None)
        top = tk.Toplevel(master) if master is not None else tk.Toplevel()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        try:
            top.attributes("-alpha", 0.88)
        except Exception:
            pass
        top.configure(bg="#182235")

        canvas = tk.Canvas(top, bg="#182235", highlightthickness=1, highlightbackground=self._accent, cursor="hand2")
        canvas.pack(fill="both", expand=True)

        canvas.bind("<Enter>", self._on_enter)
        canvas.bind("<Leave>", self._on_leave)
        canvas.bind("<Button-1>", self._on_left_click)
        canvas.bind("<Button-3>", self._on_right_click)
        top.bind("<KeyPress-f>", self._on_key_f)
        top.bind("<KeyPress-F>", self._on_key_f)
        top.bind("<KeyPress-q>", self._on_key_q)
        top.bind("<KeyPress-Q>", self._on_key_q)

        self._top = top
        self._canvas = canvas
        return True

    def _redraw(self) -> None:
        if self._canvas is None:
            return
        c = self._canvas
        try:
            if not c.winfo_exists():
                return
            c.delete("all")
            _, _, w, h = self._rect
            bg = "#223452" if self._hovered else "#182235"
            c.configure(bg=bg, highlightbackground=self._accent)
            # 贴边高亮色条
            if self._edge == "top":
                c.create_rectangle(6, 1, max(10, w - 6), 4, fill=self._accent, outline="")
            elif self._edge == "bottom":
                c.create_rectangle(6, max(2, h - 4), max(10, w - 6), h - 1, fill=self._accent, outline="")
            elif self._edge == "left":
                c.create_rectangle(1, 6, 4, max(10, h - 6), fill=self._accent, outline="")
            else:
                c.create_rectangle(max(2, w - 4), 6, w - 1, max(10, h - 6), fill=self._accent, outline="")

            vertical = self._edge in ("left", "right")
            font = ("Microsoft YaHei", 8, "bold")
            label = _fit_handle_caption(self._title, self._stats, (h if vertical else w) - 12,
                                        lambda text: int(c.tk.call("font", "measure", font, text)))
            c.create_text(
                w // 2,
                h // 2,
                text=label,
                fill="#f8fafc" if self._hovered else "#e2e8f0",
                font=font,
                angle=90 if self._edge == "left" else -90 if self._edge == "right" else 0,
                justify="center",
            )
        except Exception:
            pass

    def update_presentation(
        self, edge: str, rect: RectTuple, title: str, group_count: int = 1, *, full_title: str = ""
    ) -> None:
        old_top = self._top
        if not self._ensure_widget() or self._top is None:
            return
        target = (int(rect[0]), int(rect[1]), max(14, int(rect[2])), max(14, int(rect[3])))
        x, y, w, h = target
        geometry = f"{w}x{h}+{x}+{y}"
        presentation = (edge, target, title, full_title, group_count)
        if self._top.geometry() != geometry:
            self._top.geometry(geometry)
        if old_top is self._top and self._presentation == presentation:
            return
        self._presentation = presentation
        self._edge = edge
        self._rect = target
        self._full_title = full_title or title
        self._title, self._stats = _handle_caption(title, self._full_title)
        self._group_count = max(1, int(group_count))
        self._redraw()

    def show_handle(self) -> None:
        if not self._ensure_widget() or self._top is None:
            return
        try:
            if _win32_handle_is_frontmost(int(self._top.winfo_id())):
                return
            self._top.deiconify()
            self._top.attributes("-topmost", True)
            self._top.lift()
            self._top.attributes("-alpha", 0.98 if self._hovered else 0.88)
            ensure_win32_topmost_noactivate(int(self._top.winfo_id()))
        except Exception:
            pass

    def hide_handle(self) -> None:
        self._hovered = False
        self._cancel_hover_timer()
        if self._top is not None:
            try:
                if self._top.winfo_exists():
                    self._top.withdraw()
            except Exception:
                pass

    def destroy(self) -> None:
        self._cancel_hover_timer()
        if self._top is not None:
            try:
                if self._top.winfo_exists():
                    self._top.destroy()
            except Exception:
                pass
        self._top = None
        self._canvas = None

    def _cancel_hover_timer(self) -> None:
        if self._hover_after_id and self._top is not None:
            try:
                self._top.after_cancel(self._hover_after_id)
            except Exception:
                pass
        self._hover_after_id = None

    def _on_enter(self, _event) -> None:
        self._hovered = True
        if self._top is not None:
            try:
                self._top.attributes("-alpha", 0.98)
            except Exception:
                pass
            self._redraw()
            self._cancel_hover_timer()
            self._hover_after_id = self._top.after(140, self._on_hover_expand)

    def _on_leave(self, _event) -> None:
        self._hovered = False
        self._cancel_hover_timer()
        if self._top is not None:
            try:
                self._top.attributes("-alpha", 0.88)
            except Exception:
                pass
            self._redraw()

    def _on_hover_expand(self) -> None:
        self._hover_after_id = None
        adapter = self._adapter_ref()
        if adapter is not None and self._hovered:
            adapter.show_normal_position(from_group_toggle=False, activate=True, force_foreground=False)

    def _on_left_click(self, _event) -> None:
        self._cancel_hover_timer()
        adapter = self._adapter_ref()
        if adapter is not None:
            adapter.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True)

    def _on_right_click(self, event) -> None:
        self._cancel_hover_timer()
        adapter = self._adapter_ref()
        if adapter is None or self._top is None:
            return
        tk = self._tk
        edge_cn = EDGE_LABELS.get(self._edge, self._edge)
        menu = tk.Menu(self._top, tearoff=0)
        menu.add_command(
            label=f"🔓 展开「{self._full_title}」",
            command=lambda: adapter.show_normal_position(from_group_toggle=False, activate=True, force_foreground=True),
        )
        menu.add_command(
            label=f"⚡ {edge_cn}整组展开 / 收回把手 (Q) [{self._group_count}窗]",
            command=lambda: adapter.manager.toggle_group_for_adapter(adapter),
        )
        menu.add_command(
            label=f"📐 自适应整理{edge_cn}窗口与把手 (F)",
            command=lambda: adapter.manager.arrange_group_for_adapter(adapter),
        )
        menu.add_separator()
        menu.add_command(label="📌 取消贴边磁吸", command=adapter.undock_to_free_window)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _on_key_f(self, _event) -> str:
        adapter = self._adapter_ref()
        if adapter is not None:
            adapter.manager.arrange_group_for_adapter(adapter)
        return "break"

    def _on_key_q(self, _event) -> str:
        adapter = self._adapter_ref()
        if adapter is not None:
            adapter.manager.toggle_group_for_adapter(adapter)
        return "break"


class TkMagneticDockAdapter:
    """Tkinter 磁吸窗口统一适配器（与 QtMagneticDockAdapter 共用同一个 MagneticDockManager）。"""

    def __init__(
        self,
        widget: Any,
        manager: "MagneticDockManager",
        *,
        title: str = "2D/3D龙头",
        accent_color: str = "#f59e0b",
        margin: int = 40,
        allow_bottom: bool = True,
        min_width: int = 400,
        min_height: int = 180,
    ) -> None:
        self._widget_ref = weakref.ref(widget)
        self.manager = manager
        self.default_title = title
        self.accent_color = accent_color
        self.margin = int(margin)
        self.allow_bottom = bool(allow_bottom)
        self.min_width = int(min_width)
        self.min_height = int(min_height)

        raw_id = f"tk:{os.getpid()}:{widget.__class__.__name__}:{id(widget)}"
        self.entry_id = hashlib.md5(raw_id.encode("utf-8")).hexdigest()[:12]
        self.screen_id: str = "mon:0"
        self.handle: Optional[TkMagneticDockHandle] = None
        self.group_pinned_open: bool = False

    @property
    def widget(self) -> Any:
        w = self._widget_ref()
        if w is None:
            return None
        try:
            if not w.winfo_exists():
                return None
        except Exception:
            return None
        return w

    def is_alive(self) -> bool:
        return self.widget is not None

    def get_handle_title(self) -> str:
        return self.default_title or "龙头追踪"

    def get_anchor_edge(self) -> Optional[str]:
        w = self.widget
        if w is None:
            return None
        edge = getattr(w, "anchor_edge", None)
        return edge if edge in VALID_EDGES else None

    def is_hidden(self) -> bool:
        w = self.widget
        return bool(w is not None and (getattr(w, "collapsed", False) or getattr(w, "is_hidden_state", False)))

    def is_stays_on_top(self) -> bool:
        # TkDragonLeaderMonitor 允许置顶态仍保持磁吸，但若有显式 disable_magnetic 则尊重
        w = self.widget
        if w is None:
            return False
        return bool(getattr(w, "_magnetic_disabled_by_topmost", False))

    def is_eligible_for_group(self) -> bool:
        return self.can_dock() and self.get_anchor_edge() is not None

    def can_dock(self) -> bool:
        w = self.widget
        if w is None or self.is_stays_on_top():
            return False
        return self.is_hidden() or w.state() == "normal"

    def get_arrange_spec(self) -> WindowArrangeSpec:
        min_width, min_height = self.widget.minsize()
        return WindowArrangeSpec(self.entry_id, self.get_normal_rect(), max(self.min_width, min_width),
                                 max(self.min_height, min_height), self.get_handle_title())

    def apply_arranged_frame(self, edge: str, rect: RectTuple) -> None:
        self.apply_arranged_geometry(edge, rect)

    def get_screen_area(self, *, force: bool = False) -> ScreenWorkArea:
        w = self.widget
        hwnd = self.get_hwnd()
        _, area = get_win32_monitor_areas_for_tk(hwnd)
        # 兼容非 DPI-aware Tk 进程：如果主屏逻辑宽与 Win32 物理宽不同，按比例归一
        if w is not None:
            try:
                tk_sw = int(w.winfo_screenwidth())
                m_w = area.monitor_rect[2]
                if tk_sw > 0 and m_w > 0 and abs(tk_sw - m_w) > 40:
                    ratio = tk_sw / float(m_w)
                    def _scale_rect(r: RectTuple) -> RectTuple:
                        return (int(round(r[0] * ratio)), int(round(r[1] * ratio)),
                                max(100, int(round(r[2] * ratio))), max(100, int(round(r[3] * ratio))))
                    area = ScreenWorkArea(
                        screen_id=area.screen_id,
                        monitor_index=area.monitor_index,
                        monitor_rect=_scale_rect(area.monitor_rect),
                        work_rect=_scale_rect(area.work_rect),
                        safe_rect=_scale_rect(area.safe_rect),
                        taskbar_edges=area.taskbar_edges,
                        taskbar_autohide=area.taskbar_autohide,
                        dpr=1.0 / ratio if ratio > 0 else 1.0,
                    )
            except Exception:
                pass
        self.screen_id = area.screen_id
        return area

    def get_normal_rect(self) -> RectTuple:
        w = self.widget
        if w is None:
            return (100, 100, 500, 300)
        ng = getattr(w, "normal_geom", None)
        if ng and len(ng) == 4:
            return (int(ng[0]), int(ng[1]), max(100, int(ng[2])), max(100, int(ng[3])))
        return (int(w.winfo_x()), int(w.winfo_y()), max(100, int(w.winfo_width())), max(100, int(w.winfo_height())))

    def get_hwnd(self) -> int:
        w = self.widget
        if w is None:
            return 0
        try:
            return int(w.winfo_id())
        except Exception:
            return 0

    def detect_and_snap(self, force_nearest: bool = False) -> Optional[str]:
        w = self.widget
        if w is None or getattr(w, "collapsed", False):
            return self.get_anchor_edge()
        area = self.get_screen_area(force=True)
        cur_rect = (int(w.winfo_x()), int(w.winfo_y()), max(self.min_width, int(w.winfo_width())), max(self.min_height, int(w.winfo_height())))
        old_group = (self.screen_id, self.get_anchor_edge())
        edge, target_rect = detect_edge_for_rect(
            cur_rect,
            cur_rect,
            area.safe_rect,
            margin=self.margin,
            allow_bottom=self.allow_bottom,
            force_nearest=force_nearest,
        )
        if edge is not None:
            w.anchor_edge = edge
            w.normal_geom = target_rect
            tx, ty, tw, th = target_rect
            w.geometry(f"{tw}x{th}+{tx}+{ty}")
            self.manager.refresh_group(area.screen_id, edge)
            if old_group[1] and old_group != (area.screen_id, edge):
                self.manager.refresh_group(*old_group)
            return edge

        w.anchor_edge = None
        w.normal_geom = cur_rect
        self.hide_handle_only()
        if old_group[1]:
            self.manager.refresh_group(*old_group)
        return None

    def hide_to_edge(self, *, from_group_toggle: bool = False) -> bool:
        w = self.widget
        if w is None:
            return False
        edge = self.get_anchor_edge()
        if edge not in VALID_EDGES:
            return False
        area = self.get_screen_area(force=True)
        if not getattr(w, "normal_geom", None):
            w.normal_geom = self.get_normal_rect()
        if not self.is_hidden():
            self._hide_generation = getattr(self, "_hide_generation", 0) + 1
        w.collapsed = True
        w.is_hidden_state = True
        w._is_animating = False
        w._hover_enter_time = None
        w._hover_leave_time = None
        self.group_pinned_open = False
        try:
            w.withdraw()
        except Exception:
            pass
        self.manager.refresh_group(area.screen_id, edge, sync_remote=not from_group_toggle)
        return True

    def show_normal_position(
        self,
        *,
        from_group_toggle: bool = False,
        activate: bool = True,
        force_foreground: Optional[bool] = None,
    ) -> bool:
        w = self.widget
        if w is None:
            return False
        if force_foreground is None:
            force_foreground = bool(activate)
        edge = self.get_anchor_edge()
        area = self.get_screen_area(force=True)
        sx, sy, sw, sh = area.safe_rect
        nx, ny, nw, nh = self.get_normal_rect()
        nw = min(max(self.min_width, nw), sw)
        nh = min(max(self.min_height, nh), sh)
        nx = _clamp(nx, sx, max(sx, sx + sw - nw))
        ny = _clamp(ny, sy, max(sy, sy + sh - nh))
        if edge == "left":
            nx = sx
        elif edge == "right":
            nx = sx + sw - nw
        elif edge == "top":
            ny = sy
        elif edge == "bottom":
            ny = sy + sh - nh
        w.normal_geom = (nx, ny, nw, nh)

        self.hide_handle_only()
        w.collapsed = False
        w.is_hidden_state = False
        w._is_animating = False
        w._last_show_time = time.time()
        w._has_hovered_since_show = False
        self.group_pinned_open = bool(from_group_toggle)
        keep_topmost = bool(w.on_top_var.get()) if hasattr(w, "on_top_var") else bool(getattr(w, "stays_on_top", False))
        try:
            w.deiconify()
            w.geometry(f"{nw}x{nh}+{nx}+{ny}")
            w.attributes("-alpha", 1.0)
            if hasattr(w, "on_top_var"):
                w.attributes("-topmost", keep_topmost)
            w.update_idletasks()
            w.lift()
            if activate:
                w.focus_force()
            bring_win32_window_to_front(
                self.get_hwnd(),
                keep_topmost=keep_topmost,
                activate=activate,
                force_foreground=bool(force_foreground),
            )
        except Exception:
            pass
        if edge in VALID_EDGES and not from_group_toggle:
            self.manager.refresh_group(area.screen_id, edge)
        return True

    def apply_arranged_geometry(self, edge: str, rect: RectTuple) -> None:
        w = self.widget
        if w is None:
            return
        w.anchor_edge = edge
        w.normal_geom = rect
        if not getattr(w, "collapsed", False):
            tx, ty, tw, th = rect
            try:
                w.geometry(f"{tw}x{th}+{tx}+{ty}")
            except Exception:
                pass

    def update_handle_geometry(self, edge: str, rect: RectTuple, group_count: int, should_show: bool) -> None:
        if not should_show:
            self.hide_handle_only()
            return
        if self.handle is None:
            self.handle = TkMagneticDockHandle(self)
        w = self.widget
        self.handle.update_presentation(edge, rect, self.get_handle_title(), group_count=group_count,
                                        full_title=w.title() if w is not None else "")
        self.handle.show_handle()

    def hide_handle_only(self) -> None:
        if self.handle is not None:
            self.handle.hide_handle()

    def undock_to_free_window(self) -> None:
        w = self.widget
        if w is None:
            return
        old_group = (self.screen_id, self.get_anchor_edge())
        if getattr(w, "collapsed", False):
            self.show_normal_position(from_group_toggle=False)
        w.anchor_edge = None
        self.group_pinned_open = False
        self.hide_handle_only()
        if old_group[1]:
            self.manager.refresh_group(*old_group)

    def on_window_closed(self) -> None:
        old_group = (self.screen_id, self.get_anchor_edge())
        self.group_pinned_open = False
        if self.handle is not None:
            self.handle.destroy()
            self.handle = None
        self.manager.unregister_adapter(self)
        if old_group[1]:
            self.manager.refresh_group(*old_group)


# ==============================================================================
# 7. 全局磁吸分组管理器 (进程内全量协调 + 跨进程轻量协同)
# ==============================================================================


class MagneticDockManager:
    """
    管理本进程内所有 PyQt6 & Tkinter 磁吸窗口，并自动按 (screen_id, edge) 分组协调。
    """

    _SYNC_INTERVAL_MS = 450

    @classmethod
    def _dock_sync_interval_ms(cls) -> int:
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            return int(_pmb_ms(cls._SYNC_INTERVAL_MS, 2000, 10000))
        except Exception:
            return cls._SYNC_INTERVAL_MS

    def __init__(self, registry: Optional[CrossProcessDockRegistry] = None) -> None:
        self._adapters: Dict[str, Any] = {}
        self._shown_remote_hidden: Dict[Tuple[str, str], set[Tuple[str, int]]] = {}
        self._arranged_groups: set[Tuple[str, str]] = set()
        self._last_active_group: Optional[Tuple[str, str]] = None
        self._registry = registry if registry is not None else CrossProcessDockRegistry()
        self._qt_sync_timer: Any = None
        self._tk_sync_root = None
        self._tk_sync_after_id = None
        self._qt_key_filter: Any = None
        self._qt_hosts = weakref.WeakSet()
        self._last_sync_sig: str = ""
        self._registry_dirty = False
        self._sync_lock = threading.Lock()
        self._pending_sync: Optional[Tuple[str, Dict[str, Dict[str, Any]]]] = None
        self._sync_worker_active = False
        self._sync_idle_event = threading.Event()
        self._sync_idle_event.set()

    @staticmethod
    def _adapter_screen_area(adapter: Any, *, force: bool = False) -> ScreenWorkArea:
        if force:
            try:
                return adapter.get_screen_area(force=True)
            except TypeError:
                pass
        return adapter.get_screen_area()

    def flush_registry_sync(self, timeout: float = 0.5) -> bool:
        """等待后台注册表同步线程排空当前待写快照。"""
        return self._sync_idle_event.wait(max(0.0, float(timeout)))

    def _prune_dead_adapters(self) -> None:
        dead = [eid for eid, ad in list(self._adapters.items()) if not ad.is_alive()]
        for eid in dead:
            ad = self._adapters.pop(eid, None)
            if ad is not None:
                try:
                    ad.hide_handle_only()
                except Exception:
                    pass

    def register_adapter(self, adapter: Any) -> None:
        self._prune_dead_adapters()
        self._adapters[adapter.entry_id] = adapter
        if isinstance(adapter, QtMagneticDockAdapter):
            self._ensure_qt_key_filter()
        self._ensure_qt_sync_timer()
        if isinstance(adapter, TkMagneticDockAdapter) and self._qt_sync_timer is None:
            self._ensure_tk_sync_timer(adapter.widget)

    def register_qt_host(self, widget: Any) -> None:
        self._qt_hosts.add(widget)
        self._ensure_qt_key_filter()

    def _ensure_qt_key_filter(self) -> None:
        from PyQt6.QtCore import QEvent, QObject, Qt
        from PyQt6.QtWidgets import QApplication, QAbstractSpinBox, QLineEdit, QPlainTextEdit, QTextEdit, QWidget

        if self._qt_key_filter is not None and not _is_qt_deleted(self._qt_key_filter):
            return
        app = QApplication.instance()
        if app is None:
            return
        manager_ref = weakref.ref(self)

        class _DockKeyFilter(QObject):
            def eventFilter(self, obj, event):  # noqa: N802
                if event.type() != QEvent.Type.KeyPress or not isinstance(obj, QWidget):
                    return False
                if event.key() not in (Qt.Key.Key_F, Qt.Key.Key_Q):
                    return False
                if _is_editable_text_widget(obj):
                    return False
                manager = manager_ref()
                if manager is None or QApplication.activePopupWidget() is not None:
                    return False
                window = obj.window()
                adapter = getattr(window, "_magnetic_dock", None)
                if isinstance(adapter, QtMagneticDockAdapter) and adapter.manager is manager:
                    return adapter.handle_key_press(event)
                if window in manager._qt_hosts:
                    return manager.handle_host_key_press(window, event)
                return False

        self._qt_key_filter = _DockKeyFilter(app)
        app.installEventFilter(self._qt_key_filter)

    def unregister_adapter(self, adapter: Any) -> None:
        self._adapters.pop(adapter.entry_id, None)
        self._sync_registry()
        if not self._adapters:
            self._stop_tk_sync_timer()

    def _ensure_qt_sync_timer(self) -> None:
        if not self._registry.enabled:
            return
        if self._qt_sync_timer is not None and not _is_qt_deleted(self._qt_sync_timer):
            return
        self._qt_sync_timer = None
        try:
            from PyQt6.QtCore import QTimer, Qt
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance()
            if app is None:
                return
            timer = QTimer(app)
            try:
                timer.setTimerType(Qt.TimerType.CoarseTimer)
            except Exception:
                pass
            timer.setInterval(self._dock_sync_interval_ms())
            timer.timeout.connect(self._on_cross_process_poll)
            timer.start()
            self._qt_sync_timer = timer
            self._stop_tk_sync_timer()
        except Exception:
            pass

    def _ensure_tk_sync_timer(self, widget: Any) -> None:
        if self._registry.enabled and widget is not None and self._tk_sync_after_id is None:
            root = widget._root()
            self._tk_sync_root = weakref.ref(root)
            self._tk_sync_after_id = root.after(self._dock_sync_interval_ms(), self._poll_from_tk)

    def _poll_from_tk(self) -> None:
        self._tk_sync_after_id = None
        root = self._tk_sync_root() if self._tk_sync_root is not None else None
        if root is None or not self._adapters or self._qt_sync_timer is not None:
            return
        try:
            self._on_cross_process_poll()
        except Exception:
            logger.exception("Tk 磁吸跨进程同步失败")
        if self._adapters:
            self._ensure_tk_sync_timer(root)

    def _stop_tk_sync_timer(self) -> None:
        if self._tk_sync_after_id is not None:
            root = self._tk_sync_root()
            if root is not None:
                try:
                    root.after_cancel(self._tk_sync_after_id)
                except Exception:
                    logger.debug("Tk 磁吸轮询已停止", exc_info=True)
        self._tk_sync_after_id = None
        self._tk_sync_root = None

    def _on_cross_process_poll(self) -> None:
        """极轻量跨进程同步：检测远端 F/Q 组命令，以及同侧隐藏把手的槽位变化。"""
        if self._qt_sync_timer is not None and not _is_qt_deleted(self._qt_sync_timer):
            try:
                _target_ms = self._dock_sync_interval_ms()
                if self._qt_sync_timer.interval() != _target_ms:
                    self._qt_sync_timer.setInterval(_target_ms)
            except Exception:
                pass
        self._prune_dead_adapters()
        with self._sync_lock:
            dirty = self._registry_dirty
        if dirty:
            self._sync_registry()
        if not self._adapters:
            return

        # 1. 响应其他进程下发的同侧组命令 (F / Q)
        for screen_id, edge, action, layout in self._registry.poll_remote_commands(include_layout=True):
            members = self.get_group_members(screen_id, edge)
            if not members:
                continue
            if action == "arrange":
                self._arrange_group_members(screen_id, edge, members, broadcast=False, layout=layout)
            elif action == "show":
                self._show_group_members(screen_id, edge, members, broadcast=False)
            elif action == "hide":
                self._hide_group_members(screen_id, edge, members, broadcast=False)

        # 2. 如果本进程存在隐藏把手，检测跨进程同侧把手集合是否有增减并自愈置顶
        eligible = [ad for ad in self._adapters.values() if ad.is_eligible_for_group()]
        docked = [ad for ad in eligible if ad.is_hidden()]
        if not docked:
            return
        groups = {}
        for ad in eligible:
            area = ad.get_screen_area()
            key = (area.screen_id, ad.get_anchor_edge())
            groups.setdefault(key, (area, []))[1].append(ad)
        for (screen_id, edge), (area, members) in groups.items():
            if not any(ad.is_hidden() for ad in members):
                continue
            try:
                self._refresh_group_members(screen_id, edge, area, members, sync_remote=False)
            except (RuntimeError, OSError):
                logger.exception("磁吸把手刷新失败: %s %s", screen_id, edge)
        for ad in docked:
            if isinstance(ad, QtMagneticDockAdapter) and ad.is_hidden() and not ad.ensure_handle_visible():
                logger.warning("磁吸把手不可用，恢复窗口: %s", ad.get_handle_title())
                ad.show_normal_position(activate=False, force_foreground=False)

    def get_group_members(self, screen_id: str, edge: str) -> List[Any]:
        self._prune_dead_adapters()
        members: List[Any] = []
        for ad in self._adapters.values():
            if not ad.is_eligible_for_group():
                continue
            area = ad.get_screen_area()
            if area.screen_id == screen_id and ad.get_anchor_edge() == edge:
                members.append(ad)
        return members

    def _sync_registry(self) -> None:
        if not self._registry.enabled:
            return
        records: Dict[str, Dict[str, Any]] = {}
        for eid, ad in self._adapters.items():
            if not ad.is_eligible_for_group():
                continue
            edge = ad.get_anchor_edge()
            if edge not in VALID_EDGES:
                continue
            area = ad.get_screen_area()
            rect = ad.get_normal_rect()
            spec = ad.get_arrange_spec()
            records[eid] = {
                "screen_id": area.screen_id,
                "edge": edge,
                "title": ad.get_handle_title(),
                "ratio": round(compute_axis_ratio(edge, rect, area.safe_rect), 4),
                "is_hidden": bool(ad.is_hidden()),
                "hide_generation": getattr(ad, "_hide_generation", 0),
                "arranged": (area.screen_id, edge) in self._arranged_groups,
                "frame": _relative_rect(spec.rect, area.safe_rect),
                "minimum": (spec.min_width / area.safe_rect[2], spec.min_height / area.safe_rect[3]),
                "hwnd": ad.get_hwnd(),
            }
        sig = json.dumps(records, sort_keys=True, ensure_ascii=False)
        with self._sync_lock:
            if sig == self._last_sync_sig:
                self._registry_dirty = False
                return
            if os.environ.get("PYTEST_CURRENT_TEST"):
                ok = self._registry.sync_local_entries(records)
                self._registry_dirty = not ok
                if ok:
                    self._last_sync_sig = sig
                return
            self._last_sync_sig = sig
            self._registry_dirty = False
            self._pending_sync = (sig, records)
            if self._sync_worker_active:
                return
            self._sync_worker_active = True
            self._sync_idle_event.clear()
        t = threading.Thread(target=self._drain_registry_sync, name="MagneticDockRegistrySync", daemon=True)
        t.start()

    def _drain_registry_sync(self) -> None:
        try:
            while True:
                with self._sync_lock:
                    item = self._pending_sync
                    self._pending_sync = None
                    if item is None:
                        self._sync_worker_active = False
                        self._sync_idle_event.set()
                        return
                sig, records = item
                ok = False
                try:
                    ok = self._registry.sync_local_entries(records)
                except Exception:
                    logger.debug("异步同步磁吸注册表失败", exc_info=True)
                if not ok:
                    with self._sync_lock:
                        if self._pending_sync is None:
                            self._registry_dirty = True
                            if self._last_sync_sig == sig:
                                self._last_sync_sig = ""
        except BaseException:
            with self._sync_lock:
                self._sync_worker_active = False
                self._sync_idle_event.set()
            raise

    def refresh_group(
        self,
        screen_id: str,
        edge: Optional[str],
        *,
        show_handles: bool = True,
        distribute_evenly: bool = False,
        sync_remote: bool = True,
    ) -> Dict[str, RectTuple]:
        """重算同屏同侧所有隐藏把手的自适应大小与位置，严格防重叠。"""
        if edge not in VALID_EDGES:
            return {}

        members = self.get_group_members(screen_id, edge)
        if not members:
            self._arranged_groups.discard((screen_id, edge))
            if sync_remote:
                self._sync_registry()
            return {}

        return self._refresh_group_members(
            screen_id, edge, members[0].get_screen_area(), members, show_handles=show_handles,
            distribute_evenly=distribute_evenly, sync_remote=sync_remote,
        )

    def _refresh_group_members(
        self,
        screen_id: str,
        edge: str,
        area: ScreenWorkArea,
        members: List[Any],
        *,
        show_handles: bool = True,
        distribute_evenly: bool = False,
        sync_remote: bool = True,
    ) -> Dict[str, RectTuple]:
        remote_entries = self._registry.get_remote_entries_for_group(screen_id, edge)
        even = distribute_evenly or (screen_id, edge) in self._arranged_groups or any(
            rec.get("arranged") for rec in remote_entries
        )

        # 收集同侧所有需要占位的把手（本进程隐藏窗 + 远端进程隐藏窗）
        slot_requests: List[HandleSlotRequest] = []
        for m in members:
            if not even and not m.is_hidden():
                continue
            ratio = round(compute_axis_ratio(edge, m.get_normal_rect(), area.safe_rect), 4)
            slot_requests.append(
                HandleSlotRequest(
                    entry_id=m.entry_id,
                    preferred_center_ratio=ratio,
                    title=m.get_handle_title(),
                )
            )

        remote_total = len(remote_entries)
        for rec in remote_entries:
            if even or rec.get("is_hidden"):
                slot_requests.append(
                    HandleSlotRequest(
                        entry_id=str(rec["entry_id"]),
                        preferred_center_ratio=float(rec.get("ratio", 0.5)),
                        title=str(rec.get("title", "")),
                    )
                )

        handle_rects = compute_adaptive_handles(
            edge,
            area.safe_rect,
            slot_requests,
            distribute_evenly=even,
        )
        group_total = len(members) + remote_total

        for m in members:
            if m.is_hidden() and m.entry_id in handle_rects:
                m.update_handle_geometry(edge, handle_rects[m.entry_id], group_total, should_show=show_handles)
            else:
                m.hide_handle_only()

        if sync_remote:
            self._sync_registry()
        return handle_rects

    def refresh_all_groups(self) -> None:
        self._prune_dead_adapters()
        groups = set()
        for ad in self._adapters.values():
            if ad.is_eligible_for_group():
                area = ad.get_screen_area()
                groups.add((area.screen_id, ad.get_anchor_edge()))
        for sid, edge in groups:
            self.refresh_group(sid, edge, show_handles=True, sync_remote=False)
        self._sync_registry()

    def _arrange_group_members(
        self,
        screen_id: str,
        edge: str,
        members: List[Any],
        *,
        broadcast: bool = True,
        layout=None,
    ) -> Dict[str, RectTuple]:
        if not members or edge not in VALID_EDGES:
            return {}
        area = members[0].get_screen_area()
        if layout is None:
            specs = [m.get_arrange_spec() for m in members]
            if broadcast:
                _, _, sw, sh = area.safe_rect
                for rec in self._registry.get_remote_entries_for_group(screen_id, edge):
                    try:
                        min_w, min_h = rec["minimum"]
                        specs.append(WindowArrangeSpec(
                            rec["entry_id"], _screen_rect(rec["frame"], area.safe_rect),
                            max(1, round(min_w * sw)), max(1, round(min_h * sh)), rec.get("title", ""),
                        ))
                    except (KeyError, TypeError, ValueError, OverflowError):
                        continue
            arranged = compute_arranged_window_geometries(edge, area.safe_rect, specs)
        else:
            arranged = {}
            for m in members:
                if m.entry_id in layout:
                    try:
                        arranged[m.entry_id] = _screen_rect(layout[m.entry_id], area.safe_rect)
                    except (ValueError, TypeError, OverflowError):
                        continue
        self._arranged_groups.add((screen_id, edge))
        for m in members:
            if m.entry_id in arranged:
                m.apply_arranged_frame(edge, arranged[m.entry_id])

        # 同步以均分模式重排同侧自适应把手
        self.refresh_group(screen_id, edge, show_handles=True, distribute_evenly=True, sync_remote=True)
        if broadcast:
            self._last_active_group = (screen_id, edge)
            relative = {eid: _relative_rect(rect, area.safe_rect) for eid, rect in arranged.items()}
            self._registry.publish_group_command(screen_id, edge, "arrange", layout=relative)
        return arranged

    def arrange_group_for_adapter(self, adapter: Any) -> Dict[str, RectTuple]:
        """
        F 键主入口：
        1. 若当前窗口尚未磁吸贴边（且非置顶），自动归属并吸附到所在屏幕最近的边框 (left/right/top/bottom)；
        2. 自动收集该屏幕该边框上的全部同侧磁吸窗口；
        3. 自适应整理展开态位置分布 + 自适应均分把手触发区域。
        """
        if adapter is None or not adapter.is_alive():
            return {}
        if adapter.is_stays_on_top():
            if hasattr(adapter, "_emit_status"):
                adapter._emit_status("📌 当前窗口处于置顶模式（与磁吸互斥），请先按 T 取消置顶再按 F 磁吸分组")
            return {}

        if not adapter.can_dock():
            return {}
        area = self._adapter_screen_area(adapter, force=True)
        edge = adapter.get_anchor_edge() or self._nearest_edge(adapter, area)
        if edge not in VALID_EDGES:
            return {}

        members = [adapter]
        for other in list(self._adapters.values()):
            if other is adapter or not other.can_dock():
                continue
            other_area = self._adapter_screen_area(other, force=True)
            if other_area.screen_id != area.screen_id:
                continue
            cand_edge = other.get_anchor_edge()
            if cand_edge is None and not getattr(other, "only_fq_when_anchored", False):
                cand_edge = self._nearest_edge(other, other_area)
            if cand_edge == edge:
                members.append(other)

        arranged = self._arrange_group_members(area.screen_id, edge, members, broadcast=True)
        edge_cn = EDGE_LABELS.get(edge, edge)
        if hasattr(adapter, "_emit_status"):
            adapter._emit_status(
                f"📐 [{edge_cn}分组] 已自适应整理 {len(members)} 个磁吸窗口与把手（Q 展开整组 / 收回把手）"
            )
        return arranged

    @staticmethod
    def _nearest_edge(adapter: Any, area: ScreenWorkArea) -> Optional[str]:
        frame = adapter.get_arrange_spec().rect
        edge, _ = detect_edge_for_rect(frame, frame, area.safe_rect,
                                       allow_bottom=adapter.allow_bottom, force_nearest=True)
        return edge

    def _show_group_members(
        self,
        screen_id: str,
        edge: str,
        members: List[Any],
        *,
        focus_adapter: Any = None,
        broadcast: bool = True,
    ) -> None:
        if not members:
            return
        group = (screen_id, edge)
        self._shown_remote_hidden[group] = self._remote_hidden_members(*group)
        ordered = [m for m in members if m is not focus_adapter]
        if focus_adapter in members:
            ordered.append(focus_adapter)
        for idx, m in enumerate(ordered):
            is_last = idx == len(ordered) - 1
            m.show_normal_position(
                from_group_toggle=True,
                activate=is_last and broadcast,
                force_foreground=is_last and broadcast,
            )
        self._last_active_group = group
        self.refresh_group(screen_id, edge, show_handles=True, sync_remote=True)
        if broadcast:
            self._registry.publish_group_command(screen_id, edge, "show")

    def _hide_group_members(
        self,
        screen_id: str,
        edge: str,
        members: List[Any],
        *,
        broadcast: bool = True,
    ) -> None:
        if not members:
            return
        for m in members:
            m.hide_to_edge(from_group_toggle=True)
        self._shown_remote_hidden.pop((screen_id, edge), None)
        self._last_active_group = (screen_id, edge)
        self.refresh_group(screen_id, edge, show_handles=True, sync_remote=True)
        if broadcast:
            self._registry.publish_group_command(screen_id, edge, "hide")

    def _pick_target_group_for_host(self, host_widget: Any = None) -> Optional[Tuple[str, str]]:
        """供主窗口按 F/Q 快捷键时选择目标磁吸分组：优先悬停把手所在组 -> 最近操作组 -> 当前屏最多窗口组。"""
        self._prune_dead_adapters()
        # 1. 优先鼠标当前悬停的把手所属组
        for ad in self._adapters.values():
            h = getattr(ad, "handle", None)
            if h is not None and getattr(h, "_hovered", False) and ad.is_eligible_for_group():
                return (ad.get_screen_area().screen_id, ad.get_anchor_edge())

        # 2. 其次最近一次操作且仍然有成员的分组
        if self._last_active_group is not None:
            sid, edge = self._last_active_group
            if edge in VALID_EDGES and self.get_group_members(sid, edge):
                return self._last_active_group

        # 3. 再次选择 host_widget 所在屏幕（或全部屏幕）中成员最多的分组
        host_sid = None
        if host_widget is not None:
            try:
                _, area = _get_qt_screen_areas(host_widget)
                host_sid = area.screen_id
            except Exception:
                pass
        counts: Dict[Tuple[str, str], int] = {}
        for ad in self._adapters.values():
            if not ad.is_eligible_for_group():
                continue
            sid = ad.get_screen_area().screen_id
            edge = ad.get_anchor_edge()
            if edge in VALID_EDGES:
                key = (sid, edge)
                counts[key] = counts.get(key, 0) + 1
        if not counts:
            return None
        if host_sid:
            same_screen = {k: v for k, v in counts.items() if k[0] == host_sid}
            if same_screen:
                return max(same_screen.items(), key=lambda kv: (kv[1], kv[0][1]))[0]
        return max(counts.items(), key=lambda kv: (kv[1], kv[0][1]))[0]

    def handle_host_key_press(self, host_widget: Any, event: Any) -> bool:
        """供 ATS 主窗口等宿主在无文本输入时接管 F/Q，实现同侧全部缩成把手后依然可一键按 Q 唤出。"""
        from PyQt6.QtCore import Qt

        key = event.key()
        if key not in (Qt.Key.Key_F, Qt.Key.Key_Q):
            return False
        modifiers = event.modifiers()
        if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
            return False
        try:
            from ats.ui.styles import is_editing_text

            if is_editing_text(host_widget):
                return False
        except Exception:
            pass

        target_group = self._pick_target_group_for_host(host_widget)
        if target_group is None:
            _, area = _get_qt_screen_areas(host_widget)
            adapter = next((ad for ad in self._adapters.values()
                            if ad.can_dock() and not getattr(ad, "only_fq_when_anchored", False)
                            and ad.get_screen_area().screen_id == area.screen_id), None)
        else:
            adapter = next(iter(self.get_group_members(*target_group)), None)
        if adapter is None:
            return False

        if event.isAutoRepeat():
            event.accept()
            return True

        if key == Qt.Key.Key_F:
            self.arrange_group_for_adapter(adapter)
            event.accept()
            return True
        if key == Qt.Key.Key_Q:
            self.toggle_group_for_adapter(adapter)
            event.accept()
            return True
        return False

    def _remote_hidden_members(self, screen_id: str, edge: str) -> set[Tuple[str, int]]:
        return {
            (item["entry_id"], item.get("hide_generation", 0))
            for item in self._registry.get_remote_entries_for_group(screen_id, edge)
            if item.get("is_hidden")
        }

    def toggle_group_for_adapter(self, adapter: Any) -> str:
        """
        Q 键主入口：
        - 首次按 Q：将同屏幕同侧分组的全部磁吸窗口展开并置前显示（锁定不误收起）；
        - 再次按 Q：将同屏幕同侧分组的全部磁吸窗口收回各自把手。
        返回实际执行的动作: "show" | "hide" | "noop"。
        """
        if adapter is None or not adapter.is_alive():
            return "noop"

        area = self._adapter_screen_area(adapter, force=True)
        edge = adapter.get_anchor_edge()
        target_screen_id = area.screen_id
        was_unanchored = edge not in VALID_EDGES

        # 若触发窗口本身尚未贴边：严禁劫持其他无关分组，改为先将当前窗口自身吸附至最近边并加入该边分组
        if was_unanchored:
            if adapter.is_stays_on_top():
                if hasattr(adapter, "_emit_status"):
                    adapter._emit_status("📌 当前窗口处于置顶模式（与磁吸互斥），请先按 T 取消置顶再按 Q 磁吸")
                return "noop"
            if not adapter.can_dock():
                return "noop"
            if hasattr(adapter, "detect_and_snap"):
                adapter.detect_and_snap(force_nearest=True)
            else:
                self.arrange_group_for_adapter(adapter)
            area = self._adapter_screen_area(adapter, force=True)
            target_screen_id = area.screen_id
            edge = adapter.get_anchor_edge()
            if edge not in VALID_EDGES:
                return "noop"

        members = self.get_group_members(target_screen_id, edge)
        if not members:
            return "noop"

        group_key = (target_screen_id, edge)
        # Remote members can still advertise the same hidden state until they receive Show.
        # A new hide or history restore must make the next Q show the entire group again.
        last_show = self._shown_remote_hidden.get(group_key)
        remote_hidden = self._remote_hidden_members(*group_key)
        any_hidden = any(m.is_hidden() for m in members) or bool(remote_hidden - (last_show or set()))
        edge_cn = EDGE_LABELS.get(edge, edge)

        # 未贴边的单窗首次按 Q：立即贴边并收起为把手（再按 Q 弹出）
        if was_unanchored and not any_hidden and len(members) == 1:
            self._hide_group_members(target_screen_id, edge, members, broadcast=True)
            if hasattr(adapter, "_emit_status"):
                adapter._emit_status(f"🧲 [{edge_cn}分组] 已磁吸并收起当前窗口（再按 Q 展开）")
            return "hide"

        # 状态机：
        # 1) 只要组内有隐藏窗口，按 Q 一键全部展开至最前；
        # 2) 全部本地成员仍处于 Q 置前状态，再按 Q 才收起。
        # 3) 从工具栏或把手单独打开会解除置前状态，下一次 Q 重新置前。
        if any_hidden:
            self._show_group_members(target_screen_id, edge, members, focus_adapter=adapter, broadcast=True)
            if hasattr(adapter, "_emit_status"):
                adapter._emit_status(f"⚡ [{edge_cn}分组] 已最前显示 {len(members)} 个磁吸窗口（再按 Q 收回把手）")
            return "show"

        if not all(getattr(m, "group_pinned_open", False) for m in members):
            # 第一次按 Q 将整组置前，第二次收回把手。
            self._show_group_members(target_screen_id, edge, members, focus_adapter=adapter, broadcast=True)
            if hasattr(adapter, "_emit_status"):
                adapter._emit_status(f"⚡ [{edge_cn}分组] 已将 {len(members)} 个磁吸窗口提到最前（再按 Q 收回把手）")
            return "show"

        self._hide_group_members(target_screen_id, edge, members, broadcast=True)
        return "hide"


_GLOBAL_MANAGER: Optional[MagneticDockManager] = None


def get_magnetic_dock_manager() -> MagneticDockManager:
    global _GLOBAL_MANAGER
    if _GLOBAL_MANAGER is None:
        _GLOBAL_MANAGER = MagneticDockManager()
    return _GLOBAL_MANAGER


def bind_qt_magnetic_dock(
    widget: Any,
    *,
    title: str = "",
    accent_color: str = "#38bdf8",
    margin: int = 35,
    allow_bottom: bool = True,
    min_width: int = 320,
    min_height: int = 220,
    only_fq_when_anchored: bool = False,
    on_state_saved: Optional[Callable[[], None]] = None,
    on_status_message: Optional[Callable[[str], None]] = None,
    on_after_show: Optional[Callable[[bool], None]] = None,
    fallback_workbench_snap: Optional[Callable[[Any, int], Optional[Tuple[int, int]]]] = None,
) -> QtMagneticDockAdapter:
    """将 PyQt6 磁吸窗口注册至全局 MagneticDockManager 并返回适配器实例。"""
    existing = getattr(widget, "_magnetic_dock", None)
    if isinstance(existing, QtMagneticDockAdapter):
        return existing
    mgr = get_magnetic_dock_manager()
    adapter = QtMagneticDockAdapter(
        widget,
        mgr,
        title=title,
        accent_color=accent_color,
        margin=margin,
        allow_bottom=allow_bottom,
        min_width=min_width,
        min_height=min_height,
        only_fq_when_anchored=only_fq_when_anchored,
        on_state_saved=on_state_saved,
        on_status_message=on_status_message,
        on_after_show=on_after_show,
        fallback_workbench_snap=fallback_workbench_snap,
    )
    widget._magnetic_dock = adapter
    mgr.register_adapter(adapter)
    return adapter


def bind_tk_magnetic_dock(
    widget: Any,
    *,
    title: str = "2D/3D龙头",
    accent_color: str = "#f59e0b",
    margin: int = 40,
    allow_bottom: bool = True,
    min_width: int = 400,
    min_height: int = 180,
) -> TkMagneticDockAdapter:
    """将 Tkinter 磁吸窗口注册至全局 MagneticDockManager 并返回适配器实例。"""
    existing = getattr(widget, "_magnetic_dock", None)
    if isinstance(existing, TkMagneticDockAdapter):
        return existing
    mgr = get_magnetic_dock_manager()
    adapter = TkMagneticDockAdapter(
        widget,
        mgr,
        title=title,
        accent_color=accent_color,
        margin=margin,
        allow_bottom=allow_bottom,
        min_width=min_width,
        min_height=min_height,
    )
    widget._magnetic_dock = adapter
    mgr.register_adapter(adapter)
    return adapter

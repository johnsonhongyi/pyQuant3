# -*- coding:utf-8 -*-
import sys
import os
import ctypes
import platform
import time
import tkinter as tk
from tkinter import ttk
import tkinter.font as tkfont

try:
    import win32api
except ImportError:
    win32api = None

from JohnsonUtil import LoggerFactory
import json
from typing import Any, Optional, Union, List, Tuple
from sys_utils import get_app_root
from dpi_utils import get_windows_dpi_scale_factor, get_primary_monitor_dpi_scale, is_rdp_session
import tempfile

# 获取或创建日志记录器
logger = LoggerFactory.getLogger("instock_TK.GUI")

# 全局缓存显示器信息
MONITORS: List[Tuple[int, int, int, int]] = []

def configure_treeview_rendering(tree: ttk.Treeview) -> bool:
    """Remove the redundant cell layout wrapper on the standard Windows theme."""
    if platform.system() != "Windows":
        return False
    style = ttk.Style(tree)
    base = tree.cget("style") or "Treeview"
    try:
        cell = style.layout(base + ".Cell")
    except tk.TclError:
        return False
    if (len(cell) != 1 or cell[0][0] != "Treedata.padding" or
            len(cell[0][1].get("children", ())) != 1 or
            cell[0][1]["children"][0][0] != "Treeitem.text"):
        return False
    fast = "Fast." + base
    style.layout(fast + ".Cell", cell[0][1]["children"])
    tree.configure(style=fast)
    return True

def bind_mouse_scroll(widget: Any, speed: int = 3) -> None:
    """支持 Alt/Shift + 滚轮及直接水平滚动的通用鼠标滚轮绑定"""
    system = platform.system()
    remainder = {"x": 0.0, "y": 0.0}

    def scroll(delta, axis, multiplier=speed):
        widget._last_scroll_time = time.monotonic()
        remainder[axis] += delta * multiplier
        units = int(remainder[axis])
        if units:
            remainder[axis] -= units
            view_scroll = widget.yview_scroll if axis == "y" else widget.xview_scroll
            view_scroll(-units, "units")
        # Stop the Treeview class binding from handling the same event again.
        return "break"

    def on_vertical_scroll(event):
        return scroll(event.delta / 120, "y")

    def on_horizontal_scroll(event):
        return scroll(event.delta / 120, "x")

    if system == "Windows":
        widget.bind("<MouseWheel>", on_vertical_scroll)
        widget.bind("<Shift-MouseWheel>", on_horizontal_scroll)
        widget.bind("<Alt-MouseWheel>", on_horizontal_scroll)
    elif system == "Darwin":  # macOS
        widget.bind("<MouseWheel>", lambda e: scroll(e.delta, "y", 1))
        widget.bind("<Shift-MouseWheel>", lambda e: scroll(e.delta, "x", 1))
        widget.bind("<Alt-MouseWheel>", lambda e: scroll(e.delta, "x", 1))
    else:  # Linux
        widget.bind("<Button-4>", lambda e: scroll(1, "y", 1))
        widget.bind("<Button-5>", lambda e: scroll(-1, "y", 1))
        widget.bind("<Shift-Button-4>", lambda e: scroll(1, "x", 1))
        widget.bind("<Shift-Button-5>", lambda e: scroll(-1, "x", 1))

def enable_native_horizontal_scroll(tree: ttk.Treeview, speed: int = 5) -> None:
    """为 Treeview 添加跨平台水平滚动支持"""
    def on_shift_wheel(event):
        delta = -1 if event.delta > 0 else 1
        tree.xview_scroll(delta * speed, "units")
        return "break"

    tree.bind("<Shift-MouseWheel>", on_shift_wheel)
    if platform.system() != "Windows":
        def on_button_scroll(event):
            if event.num == 6:
                tree.xview_scroll(-speed, "units")
            elif event.num == 7:
                tree.xview_scroll(speed, "units")
            return "break"
        tree.bind("<Button-6>", on_button_scroll)
        tree.bind("<Button-7>", on_button_scroll)

def get_monitor_index_for_window(window: Any) -> int:
    """根据窗口位置找到所属显示器索引"""
    global MONITORS
    if not MONITORS:
        _ = init_monitors()
    try:
        x = window.winfo_rootx()
        y = window.winfo_rooty()
        for i, (left, top, right, bottom) in enumerate(MONITORS):
            if left <= x < right and top <= y < bottom:
                return i
    except:
        pass
    return 0

class RECT(ctypes.Structure):
    _fields_: list[tuple[str, type[ctypes.c_long]]] = [
        ("left", ctypes.c_long), ("top", ctypes.c_long), 
        ("right", ctypes.c_long), ("bottom", ctypes.c_long)
    ]

class MONITORINFO(ctypes.Structure):
    _fields_: list[tuple[str, type[ctypes.c_long]]] = [
        ("cbSize", ctypes.c_long), ("rcMonitor", RECT), 
        ("rcWork", RECT), ("dwFlags", ctypes.c_long)
    ]

def get_monitor_by_point(x: int, y: int) -> dict[str, int]:
    """返回包含坐标(x,y)的屏幕信息字典 (Windows 专用)"""
    if platform.system() != "Windows":
        return {"left": 0, "top": 0, "width": 1920, "height": 1080}
    
    monitors: list[dict[str, int]] = []

    def monitor_enum_proc(hMonitor: int, hdcMonitor: int, lprcMonitor: ctypes.POINTER(RECT), dwData: float) -> int:
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(hMonitor, ctypes.byref(info))
        rc = info.rcMonitor
        monitors.append({
            "left": rc.left, "top": rc.top, "right": rc.right, "bottom": rc.bottom,
            "width": rc.right - rc.left, "height": rc.bottom - rc.top
        })
        return 1

    MonitorEnumProc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.POINTER(RECT), ctypes.c_double)
    ctypes.windll.user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(monitor_enum_proc), 0)

    for m in monitors:
        if m['left'] <= x < m['right'] and m['top'] <= y < m['bottom']:
            return m
    return monitors[0] if monitors else {"left": 0, "top": 0, "width": 1920, "height": 1080}

def get_all_monitors() -> List[Tuple[int, int, int, int]]:
    """返回所有显示器的边界列表 [(left, top, right, bottom), ...]，主显示器始终排在首位"""
    if not win32api:
        return []
    primary = None
    others = []
    for handle_tuple in win32api.EnumDisplayMonitors():
        try:
            info = win32api.GetMonitorInfo(handle_tuple[0])
            mon_rect = info["Monitor"]
            if info.get("Flags", 0) & 1:
                primary = mon_rect
            else:
                others.append(mon_rect)
        except Exception:
            pass
    monitors = []
    if primary:
        monitors.append(primary)
    monitors.extend(others)
    return monitors

def init_monitors() -> List[Tuple[int, int, int, int]]:
    """扫描所有显示器并缓存信息"""
    global MONITORS
    MONITORS = get_all_monitors()
    if not MONITORS and win32api:
        screen_width = win32api.GetSystemMetrics(0)
        screen_height = win32api.GetSystemMetrics(1)
        MONITORS = [(0, 0, screen_width, screen_height)]
    return MONITORS

def tk_geometry_to_rect(tk_win: Any) -> Tuple[int, int, int, int]:
    """把 Tk geometry 字符串转换为 QRect 或简单坐标"""
    geom = tk_win.geometry()
    try:
        size_pos = geom.split("+")
        w_h = size_pos[0].split("x")
        return int(size_pos[1]), int(size_pos[2]), int(w_h[0]), int(w_h[1])
    except:
        return 0, 0, 0, 0

def is_window_covered_pg(win_pg: Any, win_main: Any, cover_ratio: float = 0.4) -> bool:
    """判断窗口是否被另一个窗口覆盖超过一定比例"""
    try:
        x1, y1, w1, h1 = tk_geometry_to_rect(win_pg)
        x2, y2, w2, h2 = tk_geometry_to_rect(win_main)
        
        inter_left = max(x1, x2)
        inter_top = max(y1, y2)
        inter_right = min(x1 + w1, x2 + w2)
        inter_bottom = min(y1 + h1, y2 + h2)
        
        if inter_right > inter_left and inter_bottom > inter_top:
            inter_area = (inter_right - inter_left) * (inter_bottom - inter_top)
            pg_area = w1 * h1
            return (inter_area / pg_area) > cover_ratio
    except:
        pass
    return False

def clamp_window_to_screens(x: int, y: int, w: int, h: int) -> Tuple[int, int]:
    """保证窗口落在可见显示器范围内，避免越界或消失；彻底防御 Windows 最小化 (-16000) 导致的负坐标死锁"""
    global MONITORS
    if not MONITORS:
        init_monitors()
    monitors = MONITORS or [(0, 0, 1920, 1080)]

    # 🛡️ 防御 Windows 最小化系统保留负坐标 (-16000, -16000)
    if x <= -10000 or y <= -10000 or x >= 50000 or y >= 50000:
        main_mon = monitors[0]
        x = main_mon[0] + (main_mon[2] - main_mon[0] - w) // 2
        y = main_mon[1] + (main_mon[3] - main_mon[1] - h) // 2
        return max(main_mon[0], x), max(main_mon[1], y)
    
    # 1. 寻找与窗口重叠面积最大的屏幕
    best_monitor = None
    max_overlap = -1
    for left, top, right, bottom in monitors:
        overlap_left = max(x, left)
        overlap_right = min(x + w, right)
        overlap_top = max(y, top)
        overlap_bottom = min(y + h, bottom)
        
        if overlap_right > overlap_left and overlap_bottom > overlap_top:
            overlap_area = (overlap_right - overlap_left) * (overlap_bottom - overlap_top)
            if overlap_area > max_overlap:
                max_overlap = overlap_area
                best_monitor = (left, top, right, bottom)
                
    if best_monitor:
        left, top, right, bottom = best_monitor
        x = max(left, min(x, right - w))
        # 允许窗口标题栏稍微往上拖动（最多高出屏幕 30px），保证标题栏不完全出界
        y = max(top - 30, min(y, bottom - h))
        return x, y

    # 2. 如果没有任何重叠，寻找离窗口中心最近的屏幕
    win_cx = x + w // 2
    win_cy = y + h // 2
    min_dist = float('inf')
    closest_monitor = monitors[0]
    
    for left, top, right, bottom in monitors:
        scr_cx = (left + right) // 2
        scr_cy = (top + bottom) // 2
        dist = (win_cx - scr_cx) ** 2 + (win_cy - scr_cy) ** 2
        if dist < min_dist:
            min_dist = dist
            closest_monitor = (left, top, right, bottom)
            
    left, top, right, bottom = closest_monitor
    x = left + (right - left - w) // 2
    y = top + (bottom - top - h) // 2
    x = max(left, min(x, right - w))
    y = max(top, min(y, bottom - h))
    return x, y

def ensure_window_restored_and_visible(win: Any, w: Optional[int] = None, h: Optional[int] = None, x: Optional[int] = None, y: Optional[int] = None) -> None:
    """
    🛡️ 强力破除 Windows 最小化死锁、负坐标 (-16000) 与 DWM Ghost 假死窗口。
    1. 解除 Tk 的 'iconic' / 'withdrawn' 状态；
    2. 穿透 Win32 原生 API：检测 IsIconic(hwnd)，直接发送 SW_RESTORE (9) 唤醒物理窗口并促使 DWM 销毁 Ghost 假死窗口；
    3. 若提供了坐标 (w, h, x, y)，通过 clamp_window_to_screens 防负坐标越界后调用 win.geometry(...)。
    """
    if not win:
        return
    try:
        if hasattr(win, "winfo_exists") and not win.winfo_exists():
            return
    except Exception:
        return

    # 1. Tkinter 层解除最小化
    try:
        if hasattr(win, "state"):
            st = win.state()
            if st in ("iconic", "withdrawn"):
                win.deiconify()
    except Exception:
        pass

    # 2. Windows 原生 Win32 API 强力唤醒与 Ghost 窗口粉碎
    if os.name == "nt" and hasattr(win, "winfo_id"):
        try:
            hwnd = win.winfo_id()
            if hwnd:
                import ctypes
                user32 = ctypes.windll.user32
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 9)  # 9 == SW_RESTORE
                else:
                    user32.ShowWindow(hwnd, 5)  # 5 == SW_SHOW
        except Exception:
            pass

    # 3. 几何设置（若提供）
    if w is not None and h is not None and x is not None and y is not None:
        try:
            cx, cy = clamp_window_to_screens(int(x), int(y), int(w), int(h))
            if hasattr(win, "geometry"):
                win.geometry(f"{int(w)}x{int(h)}+{cx}+{cy}")
            elif hasattr(win, "setGeometry"):
                win.setGeometry(cx, cy, int(w), int(h))
            if hasattr(win, "update_idletasks"):
                win.update_idletasks()
        except Exception:
            pass

def get_centered_window_position_mainWin(parent: Any, win_width: int, win_height: int, x_root: Optional[int] = None, y_root: Optional[int] = None, parent_win: Optional[Any] = None) -> Tuple[int, int]:
    """计算相对于父窗口居中的位置"""
    if x_root is None:
        if parent_win:
            x_root, y_root = parent_win.winfo_rootx(), parent_win.winfo_rooty()
            pw, ph = parent_win.winfo_width(), parent_win.winfo_height()
        else:
            x_root, y_root = parent.winfo_rootx(), parent.winfo_rooty()
            pw, ph = parent.winfo_width(), parent.winfo_height()
        
        x = x_root + (pw - win_width) // 2
        y = y_root + (ph - win_height) // 2
    else:
        x, y = x_root, y_root
        
    return clamp_window_to_screens(x, y, win_width, win_height)

# def askstring_at_parent_single(parent: Union[tk.Tk, tk.Toplevel], title: str, prompt: str, initialvalue: str = "") -> Optional[str]:
#     """在父窗口位置弹出的自定义输入框"""
#     result = {"value": None}
#     dlg = tk.Toplevel(parent)
#     dlg.title(title)
    
#     lbl = tk.Label(dlg, text=prompt)
#     lbl.pack(pady=5, padx=10)
    
#     entry = tk.Entry(dlg, width=40)
#     entry.pack(pady=5, padx=10)
#     entry.insert(0, initialvalue)
#     entry.select_range(0, tk.END)
#     entry.focus_set()

#     def on_ok(event=None):
#         result["value"] = entry.get()
#         dlg.destroy()

#     def on_cancel(event=None):
#         dlg.destroy()

#     btn_frame = tk.Frame(dlg)
#     btn_frame.pack(pady=10)
#     tk.Button(btn_frame, text="确定", command=on_ok, width=10).pack(side="left", padx=5)
#     tk.Button(btn_frame, text="取消", command=on_cancel, width=10).pack(side="left", padx=5)
    
#     dlg.bind("<Return>", on_ok)
#     dlg.bind("<Escape>", on_cancel)
    
#     # 居中
#     dlg.update_idletasks()
#     w, h = dlg.winfo_width(), dlg.winfo_height()
#     x, y = get_centered_window_position_mainWin(parent, w, h)
#     dlg.geometry(f"+{x}+{y}")
    
#     dlg.grab_set()
#     parent.wait_window(dlg)
#     return result["value"]

def get_centered_window_position_single(parent, win_width, win_height, margin=10):
    # 获取鼠标位置
    mx = parent.winfo_pointerx()
    my = parent.winfo_pointery()

    # 屏幕尺寸
    screen_width = parent.winfo_screenwidth()
    screen_height = parent.winfo_screenheight()

    # 默认右边放置
    x = mx + margin
    y = my - win_height // 2  # 垂直居中鼠标位置

    # 如果右边放不下，改到左边
    if x + win_width > screen_width:
        x = mx - win_width - margin

    # 防止y超出屏幕
    if y + win_height > screen_height:
        y = screen_height - win_height - margin
    if y < 0:
        y = margin
    x,y = clamp_window_to_screens(x, y, win_width, win_height)
    return x, y

def load_window_position_simple(window_name: str, default_width: int, default_height: int) -> tuple[int, int, Optional[int], Optional[int]]:
    """从统一配置文件加载窗口位置（简化版，支持 DPI 缩放）"""
    try:
        scale = get_windows_dpi_scale_factor()
        
        base_dir = get_app_root()
        from sys_utils import get_conf_path
        use_scale2 = is_rdp_session() or get_primary_monitor_dpi_scale(fallback=scale) > 1.5
        filename = "scale2_window_config.json" if use_scale2 else "window_config.json"
        config_file = get_conf_path(filename, base_dir)
        fallback_filename = "window_config.json" if filename == "scale2_window_config.json" else "scale2_window_config.json"
        fallback_file = get_conf_path(fallback_filename, base_dir)

        data = None
        if os.path.exists(config_file):
            if os.path.getsize(config_file) == 0:
                logger.warning(f"检测到 {os.path.basename(config_file)} 为 0 字节，可能正在被写入或已损坏。")
                import time
                for _ in range(3): # 尝试重试 3 次
                    time.sleep(0.1)
                    if os.path.getsize(config_file) > 0: break
            
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
            except Exception as jse:
                logger.error(f"JSON 解析失败 {config_file}: {jse}")
                return default_width, default_height, None, None

        if (not isinstance(data, dict) or window_name not in data) and fallback_file and os.path.exists(fallback_file):
            try:
                with open(fallback_file, "r", encoding="utf-8") as f:
                    fb_data = json.load(f)
                if isinstance(fb_data, dict) and window_name in fb_data:
                    data = fb_data
            except Exception as fb_err:
                logger.debug(f"[load_window_position_simple] 备用配置读取失败: {fb_err}")

        if isinstance(data, dict) and window_name in data:
            pos = data[window_name]
            width = int(pos.get("width", default_width) * scale)
            height = int(pos.get("height", default_height) * scale)
            x = int(pos.get("x", 0) * scale)
            y = int(pos.get("y", 0) * scale)
            return width, height, x, y
    except Exception as e:
        logger.error(f"[load_window_position_simple] 失败: {e}")
            
    return default_width, default_height, None, None

def save_window_position_simple(win: Any, window_name: str):
    """保存窗口位置到统一配置文件（简化版，支持 DPI 缩放）"""
    try:
        scale = get_windows_dpi_scale_factor()

        base_dir = get_app_root()
        from sys_utils import get_conf_path
        use_scale2 = is_rdp_session() or get_primary_monitor_dpi_scale(fallback=scale) > 1.5
        filename = "scale2_window_config.json" if use_scale2 else "window_config.json"
        config_file = get_conf_path(filename, base_dir)
        
        # 💡 [防脏数据机制] 优先读取窗口绑定的有效几何缓存，避免在销毁时刻 win.geometry() 返回 1x1 脏数据
        if hasattr(win, "_last_valid_geo") and getattr(win, "_last_valid_geo") is not None:
            w_curr, h_curr, x_curr, y_curr = getattr(win, "_last_valid_geo")
            width = int(w_curr / scale)
            height = int(h_curr / scale)
            x = int(x_curr / scale)
            y = int(y_curr / scale)
        else:
            win.update_idletasks()
            geom = win.geometry().split('+')
            if len(geom) < 3: return
            size = geom[0].split('x')
            if len(size) < 2: return
            
            width = int(int(size[0]) / scale)
            height = int(int(size[1]) / scale)
            x = int(int(geom[1]) / scale)
            y = int(int(geom[2]) / scale)
        
        pos = {"x": x, "y": y, "width": width, "height": height}
        
        data = {}
        if os.path.exists(config_file):
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except:
                pass
        
        data[window_name] = pos
        
        # 🚀 [原子化写入] 使用临时文件 + os.replace 确保写入完整，防止 Windows 下并发导致的 0 字节
        fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(config_file), text=True)
        try:
            with os.fdopen(fd, 'w', encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            # 必须关闭后才能进行 replace
            if os.path.exists(config_file):
                try: os.chmod(config_file, 0o666) # 尝试修复权限
                except: pass
            os.replace(temp_path, config_file)
        except Exception as e:
            if os.path.exists(temp_path):
                try: os.remove(temp_path)
                except: pass
            raise e
    except Exception as e:
        logger.error(f"[save_window_position_simple] 失败: {e}")

# def askstring_at_parent_single(parent, title, prompt, initialvalue=""):
def askstring_at_parent_single(parent: Any, title: str, prompt: str, initialvalue: str = "", window_name: Optional[str] = None) -> Optional[str]:
    dlg = tk.Toplevel(parent)
    dlg.transient(parent)
    dlg.title(title)
    dlg.resizable(True, True)

    # 屏幕宽度限制（你原本的逻辑）
    screen = get_monitor_by_point(0, 0)
    screen_width_limit = int(screen['width'] * 0.5)

    base_width, base_height = 600, 300
    char_width = 8
    text_len = max(len(prompt), len(initialvalue))
    win_width = min(max(base_width, text_len * char_width // 2), screen_width_limit)
    win_height = base_height + (prompt.count("\n") * 20)

    if window_name:
        saved_w, saved_h, saved_x, saved_y = load_window_position_simple(window_name, win_width, win_height)
        if saved_x is not None and saved_y is not None:
            win_width, win_height, x, y = saved_w, saved_h, saved_x, saved_y
        else:
            x, y = get_centered_window_position_single(parent, win_width, win_height)
    else:
        x, y = get_centered_window_position_single(parent, win_width, win_height)
    
    dlg.geometry(f"{int(win_width)}x{int(win_height)}+{int(x)}{int(y):+d}")

    result = {"value": None}

    lbl = tk.Label(dlg, text=prompt, anchor="w", justify="left", wraplength=win_width - 40)
    lbl.pack(pady=5, padx=5, fill="x")

    # ✅ 获取系统默认字体，统一字号
    default_font = tkfont.nametofont("TkDefaultFont")
    text_font = default_font.copy()
    text_font.configure(size=default_font.cget("size"))  # 可加粗或放大
    # text_font.configure(size=default_font.cget("size") + 1)

    # ✅ 多行输入框 + 自动换行 + 指定字体，支持撤销重做
    text = tk.Text(dlg, wrap="word", height=6, font=text_font, undo=True, maxundo=-1, autoseparators=True)
    text.pack(pady=5, padx=5, fill="both", expand=True)
    if initialvalue:
        text.insert("1.0", initialvalue)
        text.edit_reset()  # 重置撤销栈
    text.focus_set()

    # 右键菜单与快捷键
    def do_undo(*args):
        try: text.event_generate("<<Undo>>")
        except tk.TclError: pass
    def do_redo(*args):
        try: text.event_generate("<<Redo>>")
        except tk.TclError: pass
    def do_select_all(*args):
        text.tag_add("sel", "1.0", "end")
        return "break"

    def show_context_menu(event):
        menu = tk.Menu(dlg, tearoff=0)
        menu.add_command(label="撤销 (Ctrl+Z)", command=do_undo)
        menu.add_command(label="重做 (Ctrl+Y)", command=do_redo)
        menu.add_separator()
        menu.add_command(label="剪切 (Ctrl+X)", command=lambda: text.event_generate("<<Cut>>"))
        menu.add_command(label="复制 (Ctrl+C)", command=lambda: text.event_generate("<<Copy>>"))
        menu.add_command(label="黏贴 (Ctrl+V)", command=lambda: text.event_generate("<<Paste>>"))
        menu.add_separator()
        menu.add_command(label="全选 (Ctrl+A)", command=do_select_all)
        menu.tk_popup(event.x_root, event.y_root)

    if platform.system() == "Darwin":
        text.bind("<Button-2>", show_context_menu)
    else:
        text.bind("<Button-3>", show_context_menu)

    text.bind("<Control-a>", do_select_all)
    text.bind("<Control-A>", do_select_all)
    text.bind("<Control-z>", lambda e: do_undo() or "break")
    text.bind("<Control-Z>", lambda e: do_undo() or "break")
    text.bind("<Control-y>", lambda e: do_redo() or "break")
    text.bind("<Control-Y>", lambda e: do_redo() or "break")

    def on_ok():
        if window_name:
            save_window_position_simple(dlg, window_name)
        # 🌟 [保留样式] 完整保留用户编辑的多行换行与结构排版，不强行压缩成单行
        result["value"] = text.get("1.0", "end-1c")
        dlg.destroy()

    def on_cancel():
        if window_name:
            save_window_position_simple(dlg, window_name)
        dlg.destroy()

    frame_btn = tk.Frame(dlg)
    frame_btn.pack(pady=5)
    tk.Button(frame_btn, text="确定 (Ctrl+Enter)", width=16, command=on_ok).pack(side="left", padx=5)
    tk.Button(frame_btn, text="取消 (Esc)", width=10, command=on_cancel).pack(side="left", padx=5)

    dlg.protocol("WM_DELETE_WINDOW", on_cancel)

    dlg.bind("<Escape>", lambda e: on_cancel())
    dlg.bind("<Control-Return>", lambda e: on_ok())      # Ctrl+回车确认
    dlg.bind("<Control-s>", lambda e: on_ok())           # Ctrl+S 保存确认
    text.bind("<Control-Return>", lambda e: on_ok())     # Ctrl+回车确认
    text.bind("<Control-s>", lambda e: on_ok())          # Ctrl+S 保存确认

    dlg.grab_set()
    parent.wait_window(dlg)
    return result["value"]

def rearrange_monitors_per_screen(align: str = "left", sort_by: str = "id", layout: str = "horizontal", monitor_list: Optional[dict] = None, win_var: Any = None) -> None:
    """
    多屏幕窗口重排（自动换列/换行 + 左右对齐 + 屏幕内排序）
    
    align: "left" 或 "right" 控制对齐方向
    sort_by: "id" 或 "title" 窗口排序依据
    layout: "vertical" -> 竖排 (上下叠加，满高换列)
            "horizontal" -> 横排 (左右并排，满宽换行)
    """
    global MONITORS
    if not MONITORS:
        init_monitors()

    if monitor_list is None:
        return

    # 取监控窗口列表
    windows = [info for info in monitor_list.values() if "win" in info]

    # 按屏幕分组
    screen_groups = {i: [] for i in range(len(MONITORS))}
    for win_info in windows:
        win = win_info["win"]
        try:
            x, y = win.winfo_x(), win.winfo_y()
            for idx, (l, t, r, b) in enumerate(MONITORS):
                if l <= x < r and t <= y < b:
                    screen_groups[idx].append(win_info)
                    break
        except Exception as e:
            logger.info(f"⚠ 获取窗口位置失败: {e}")

    # 每个屏幕内排序并排列
    for idx, group in screen_groups.items():
        if not group:
            continue

        # 排序
        if sort_by == "id":
            group.sort(key=lambda info: info['stock_info'][0]) 
        elif sort_by == "title":
            group.sort(key=lambda info: info['stock_info'][1]) 

        l, t, r, b = MONITORS[idx]
        screen_width = r - l
        screen_height = b - t

        margin_x = 10   
        margin_y = 5    

        if align == "left":
            current_x = l + margin_x
        elif align == "right":
            current_x = r - margin_x
        else:
            raise ValueError("align 参数必须是 'left' 或 'right'")

        current_y = t + margin_y

        max_col_width = 0
        max_row_height = 0

        for win_info in group:
            win = win_info["win"]
            try:
                w = win.winfo_width()
                h = win.winfo_height()
                win_state = win_var.get() if win_var else False
                if layout == "vertical" or win_state:
                    # -------- 竖排逻辑 --------
                    if align == "right" and max_col_width == 0:
                        current_x -= w

                    if current_y + h + margin_y > b:
                        # 换列
                        if align == "left":
                            current_x += max_col_width + margin_x
                        else:
                            current_x -= max_col_width + margin_x

                        current_y = t + margin_y
                        max_col_width = 0

                        if align == "right":
                            current_x -= w

                    win.geometry(f"{w}x{h}+{current_x}+{current_y}")
                    current_y += h + margin_y
                    max_col_width = max(max_col_width, w)

                else:
                    # -------- 横排逻辑 --------
                    if align == "right" and max_row_height == 0:
                        current_x -= w

                    if current_x + w + margin_x > r:
                        # 换行
                        current_y += max_row_height + margin_y

                        if align == "left":
                            current_x = l + margin_x
                        else:
                            current_x = r - margin_x - w
                        
                        max_row_height = h
                    else:
                        max_row_height = max(max_row_height, h)

                    win.geometry(f"{w}x{h}+{current_x}+{current_y}")
                    if align == "left":
                        current_x += w + margin_x
                    else:
                        current_x -= (w + margin_x)
            except Exception as e:
                logger.error(f"Rearrange error: {e}")


import math

def rearrange_top10_windows_grid(
    monitor_list: Optional[dict] = None,
    trigger_win: Any = None,
    stay_on_top: Optional[bool] = None,
    parent_app: Any = None
) -> List[Any]:
    """
    概念前10小窗口自适应网格平铺与置顶（对齐 SBC 设计规范）
    1. 自动提取所有存活的概念前10小窗口对象；
    2. 多显示器识别并归类到各物理屏幕；
    3. 按物理屏幕原有视觉空间坐标排序（从上到下、同一行从左到右），杜绝重排位置乱跳；
    4. 优雅网格计算（1~2窗并排，4窗田字格2x2，6窗3x2，8窗4x2），紧凑铺满；
    5. 全部平铺窗口自动执行前置置顶唤醒（Raise 和 TopMost View），不被主窗口遮挡；
    6. 激活当前触发窗口，并持久化窗口位置。
    """
    global MONITORS
    if not MONITORS:
        init_monitors()

    active_wins = []
    seen_hwnds = set()
    if monitor_list:
        for info in monitor_list.values():
            w = info.get("win") or info.get("toplevel")
            if w and hasattr(w, "winfo_exists") and w.winfo_exists():
                h_id = id(w)
                if h_id not in seen_hwnds:
                    seen_hwnds.add(h_id)
                    active_wins.append(w)

    if trigger_win and hasattr(trigger_win, "winfo_exists") and trigger_win.winfo_exists():
        if id(trigger_win) not in seen_hwnds:
            seen_hwnds.add(id(trigger_win))
            active_wins.append(trigger_win)

    if not active_wins:
        return []

    for w in active_wins:
        ensure_window_restored_and_visible(w)

    monitors = MONITORS or [(0, 0, 1920, 1080)]
    screen_map: Dict[int, List[Any]] = {i: [] for i in range(len(monitors))}

    for w in active_wins:
        try:
            wx, wy = w.winfo_x(), w.winfo_y()
            ww, wh = w.winfo_width(), w.winfo_height()
            cx, cy = wx + ww / 2.0, wy + wh / 2.0
            placed = False
            for s_idx, (l, t, r, b) in enumerate(monitors):
                if l <= cx < r and t <= cy < b:
                    screen_map[s_idx].append(w)
                    placed = True
                    break
            if not placed:
                screen_map[0].append(w)
        except Exception:
            screen_map[0].append(w)

    for s_idx, wins_on_screen in screen_map.items():
        if not wins_on_screen:
            continue

        l, t, r, b = monitors[s_idx]
        count = len(wins_on_screen)

        def _sort_by_spatial_order(wins):
            if len(wins) <= 1:
                return list(wins)
            meta = []
            for item in wins:
                try:
                    meta.append({
                        "win": item,
                        "x": item.winfo_x(),
                        "y": item.winfo_y(),
                        "w": item.winfo_width(),
                        "h": item.winfo_height(),
                        "cy": item.winfo_y() + item.winfo_height() / 2.0,
                    })
                except Exception:
                    meta.append({"win": item, "x": 0, "y": 0, "w": 460, "h": 260, "cy": 130})
            meta.sort(key=lambda m: (m["y"], m["x"]))
            rows_clustered = []
            for m in meta:
                placed = False
                for row in rows_clustered:
                    avg_cy = sum(it["cy"] for it in row) / float(len(row))
                    avg_h = sum(it["h"] for it in row) / float(len(row))
                    if abs(m["cy"] - avg_cy) < max(80, avg_h * 0.45):
                        row.append(m)
                        placed = True
                        break
                if not placed:
                    rows_clustered.append([m])
            sorted_wins = []
            for row in rows_clustered:
                row.sort(key=lambda it: it["x"])
                for it in row:
                    sorted_wins.append(it["win"])
            return sorted_wins

        ordered_wins = _sort_by_spatial_order(wins_on_screen)

        if count == 1:
            cols = 1
        elif count == 2:
            cols = 2
        elif count == 3:
            cols = 3 if (r - l) >= 1400 else 2
        elif count == 4:
            cols = 2
        elif count in (5, 6):
            cols = 3
        elif count in (7, 8):
            cols = 4
        else:
            cols = max(2, math.ceil(math.sqrt(count)))

        rows = math.ceil(count / cols)

        margin_x = 8
        margin_y = 6
        pad_left = 10
        pad_top = 8
        pad_right = 10
        pad_bottom = 32

        screen_w = r - l
        screen_h = b - t
        avail_w = max(420, screen_w - pad_left - pad_right)
        avail_h = max(240, screen_h - pad_top - pad_bottom)

        calc_w = int((avail_w - (cols - 1) * margin_x) / cols)
        calc_h = int((avail_h - (rows - 1) * margin_y) / rows)

        if count == 1:
            target_w = min(480, avail_w)
            target_h = min(280, avail_h)
        else:
            target_w = max(380, min(calc_w, 600))
            target_h = max(220, min(calc_h, 420))

        for idx, w in enumerate(ordered_wins):
            row_idx = idx // cols
            col_idx = idx % cols
            pos_x = l + pad_left + col_idx * (target_w + margin_x)
            pos_y = t + pad_top + row_idx * (target_h + margin_y)
            try:
                w.geometry(f"{target_w}x{target_h}+{pos_x}+{pos_y}")
            except Exception as e:
                logger.debug(f"[重排几何应用失败] {e}")

    for w in active_wins:
        try:
            w.deiconify()
            w.lift()
            if stay_on_top is True:
                w.attributes("-topmost", True)
                w._is_stay_on_top = True
                if hasattr(w, "_btn_topmost") and w._btn_topmost.winfo_exists():
                    w._btn_topmost.config(text="📌置顶:开", fg="#00c853")
            elif stay_on_top is False:
                w.attributes("-topmost", False)
                w._is_stay_on_top = False
                if hasattr(w, "_btn_topmost") and w._btn_topmost.winfo_exists():
                    w._btn_topmost.config(text="📌置顶:关", fg="#555555")
            else:
                # stay_on_top is None: 仅全部最前显示(lift/raise)，不强制改变置顶状态
                pass
        except Exception:
            pass

    if trigger_win and hasattr(trigger_win, "winfo_exists") and trigger_win.winfo_exists():
        try:
            trigger_win.lift()
            trigger_win.focus_force()
        except Exception:
            pass

    if parent_app and hasattr(parent_app, "save_window_position"):
        for w in active_wins:
            try:
                uniq = getattr(w, "_unique_code", None)
                if uniq:
                    parent_app.save_window_position(w, f"concept_top10_window-{uniq}")
            except Exception:
                pass

    logger.info(f"🪟 [SBC设计一致] 共 {len(active_wins)} 个概念前10小窗口已在多屏网格平铺完成并置顶")
    return active_wins


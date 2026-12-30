# -*- coding: utf-8 -*-
"""Safe top-level window opacity helper to avoid pinning WS_EX_LAYERED bitmaps in DWM."""
import sys

_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000


def _clear_ws_ex_layered_if_opaque(widget) -> None:
    if sys.platform != "win32":
        return
    try:
        from PyQt6.QtCore import Qt
        if widget.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground):
            return
        if not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            return
        hwnd = int(widget.winId())
        if not hwnd:
            return
        import ctypes
        user32 = ctypes.windll.user32
        if hasattr(user32, "GetWindowLongPtrW") and hasattr(user32, "SetWindowLongPtrW"):
            user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
            user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
            get_long = user32.GetWindowLongPtrW
            set_long = user32.SetWindowLongPtrW
        else:
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
            user32.SetWindowLongW.restype = ctypes.c_long
            get_long = user32.GetWindowLongW
            set_long = user32.SetWindowLongW
        ex_style = get_long(ctypes.c_void_p(hwnd), _GWL_EXSTYLE)
        if ex_style & _WS_EX_LAYERED:
            set_long(ctypes.c_void_p(hwnd), _GWL_EXSTYLE, ex_style & ~_WS_EX_LAYERED)
    except Exception:
        pass


def set_window_opacity_safe(widget, opacity: float) -> bool:
    """Set window opacity without leaving opaque top-level HWNDs layered in DWM.

    - Skips redundant setWindowOpacity(1.0) calls when already opaque.
    - When becoming opaque (>= 0.999) on Windows, clears WS_EX_LAYERED unless
      WA_TranslucentBackground is enabled, releasing DWM's layered backing store.
    - When translucent (< 0.999), only calls setWindowOpacity when delta > 1e-3.
    """
    if widget is None or not hasattr(widget, "setWindowOpacity"):
        return False
    try:
        val = max(0.0, min(1.0, float(opacity)))
        cur = float(widget.windowOpacity()) if hasattr(widget, "windowOpacity") else -1.0
        if val >= 0.999:
            if cur < 0.0 or cur < 0.999:
                widget.setWindowOpacity(1.0)
            _clear_ws_ex_layered_if_opaque(widget)
            return True
        if cur < 0.0 or abs(cur - val) > 1e-3:
            widget.setWindowOpacity(val)
        return True
    except Exception:
        return False

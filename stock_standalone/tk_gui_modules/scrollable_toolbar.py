# -*- coding: utf-8 -*-
"""
tk_gui_modules/scrollable_toolbar.py — 可复用 Tkinter 横向滚轮滚动工具栏

设计目标：
1. 解决顶部功能按钮过多导致右侧按钮被裁剪无法点击的问题；
2. 支持鼠标滚轮横向滚动（向上向左滚、向下向右滚），不抢焦点、不与下方 Treeview 滚轮冲突；
3. 提供 ◀ / ▶ 左右箭头按钮，自动根据内容与视口宽度高亮或弱化；
4. 支持动态 pack/pack_forget 子组件后调用 refresh_scrollregion() 实时重算高度与滚动范围。
"""

from __future__ import annotations

import tkinter as tk
from typing import Any, Dict, Optional, Set, Tuple


class HorizontalScrollToolbar(tk.Frame):
    """支持鼠标滚轮与左右箭头按钮的横向滚动工具栏容器。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        bg: Optional[str] = None,
        xscrollincrement: int = 24,
        wheel_step_units: int = 3,
        min_height: int = 26,
        **kwargs: Any,
    ):
        if bg is None:
            try:
                bg = master.cget("bg")
            except Exception:
                bg = "#f0f0f0"
        super().__init__(master, bg=bg, **kwargs)

        self._bg = bg
        self._wheel_step_units = max(1, int(wheel_step_units))
        self._min_height = max(20, int(min_height))
        self._last_event_serial: Optional[int] = None
        self._bound_children: Set[str] = set()
        self._intercept_tag = f"HScrollToolbar_{id(self)}"
        self._installed_widgets: Set[str] = set()
        self._refresh_pending = False

        # 左侧箭头按钮
        self.btn_left = tk.Button(
            self,
            text="◀",
            width=2,
            relief="flat",
            bd=0,
            padx=1,
            pady=0,
            bg=bg,
            activebackground="#dce6f2",
            command=self.scroll_left,
            cursor="hand2",
            takefocus=0,
        )
        self.btn_left.pack(side="left", fill="y", padx=(0, 1))

        # 中间 Canvas + 内嵌 Frame
        self.canvas = tk.Canvas(
            self,
            bg=bg,
            highlightthickness=0,
            bd=0,
            xscrollincrement=max(1, int(xscrollincrement)),
            height=self._min_height,
            takefocus=0,
        )
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner_frame = tk.Frame(self.canvas, bg=bg)
        self._window_id = self.canvas.create_window(
            (0, 0),
            window=self.inner_frame,
            anchor="nw",
        )

        # 右侧箭头按钮
        self.btn_right = tk.Button(
            self,
            text="▶",
            width=2,
            relief="flat",
            bd=0,
            padx=1,
            pady=0,
            bg=bg,
            activebackground="#dce6f2",
            command=self.scroll_right,
            cursor="hand2",
            takefocus=0,
        )
        self.btn_right.pack(side="right", fill="y", padx=(1, 0))

        self.inner_frame.bind("<Configure>", self._schedule_refresh, add="+")
        self.canvas.bind("<Configure>", self._schedule_refresh, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")

        # 绑定独立滚轮拦截标签
        self.bind_class(self._intercept_tag, "<MouseWheel>", self._on_intercept_wheel)
        self.bind_class(self._intercept_tag, "<Shift-MouseWheel>", self._on_intercept_wheel)
        self.bind_class(self._intercept_tag, "<Alt-MouseWheel>", self._on_intercept_wheel)

        # 自身与内部容器直接挂载滚轮
        self.bind_scroll_to_children()
        self._update_arrow_states()

    # ------------------------------------------------------------------
    # 滚动控制与状态查询
    # ------------------------------------------------------------------
    def _get_dimensions(self) -> Tuple[int, int, int]:
        """返回 (content_w, viewport_w, content_h)。"""
        try:
            content_w = int(self.inner_frame.winfo_reqwidth())
            content_h = int(self.inner_frame.winfo_reqheight())
            viewport_w = int(self.canvas.winfo_width())
            return max(0, content_w), max(0, viewport_w), max(self._min_height, content_h)
        except Exception:
            return 0, 0, self._min_height

    def can_scroll_left(self) -> bool:
        try:
            first, last = self.canvas.xview()
            return (last - first) < 0.999 and first > 0.001
        except Exception:
            return False

    def can_scroll_right(self) -> bool:
        try:
            first, last = self.canvas.xview()
            return (last - first) < 0.999 and last < 0.999
        except Exception:
            return False

    def get_scroll_state(self) -> Dict[str, Any]:
        content_w, viewport_w, content_h = self._get_dimensions()
        try:
            x0, x1 = self.canvas.xview()
        except Exception:
            x0, x1 = 0.0, 1.0
        return {
            "content_width": content_w,
            "viewport_width": viewport_w,
            "content_height": content_h,
            "xview": (float(x0), float(x1)),
            "can_left": self.can_scroll_left(),
            "can_right": self.can_scroll_right(),
        }

    def scroll_left(self, units: Optional[int] = None) -> bool:
        step = max(1, int(units if units is not None else self._wheel_step_units))
        if not self.can_scroll_left():
            return False
        self.canvas.xview_scroll(-step, "units")
        self._update_arrow_states()
        return True

    def scroll_right(self, units: Optional[int] = None) -> bool:
        step = max(1, int(units if units is not None else self._wheel_step_units))
        if not self.can_scroll_right():
            return False
        self.canvas.xview_scroll(step, "units")
        self._update_arrow_states()
        return True

    def scroll_by_delta(self, delta: int, step_units: Optional[int] = None) -> bool:
        """按滚轮 delta 横向滚动：delta > 0 向左，delta < 0 向右。"""
        if not delta:
            return False
        step = max(1, int(step_units if step_units is not None else self._wheel_step_units))
        notches = max(1, int(round(abs(delta) / 120.0)))
        total = step * notches
        if delta > 0:
            self.canvas.xview_scroll(-total, "units")
        else:
            self.canvas.xview_scroll(total, "units")
        self._update_arrow_states()
        return True

    def _update_arrow_states(self) -> None:
        try:
            if not self.winfo_exists():
                return
            can_l = self.can_scroll_left()
            can_r = self.can_scroll_right()
            self.btn_left.configure(
                state="normal" if can_l else "disabled",
                fg="#0b5ed7" if can_l else "#b8b8b8",
                bg="#e8f1fb" if can_l else self._bg,
            )
            self.btn_right.configure(
                state="normal" if can_r else "disabled",
                fg="#0b5ed7" if can_r else "#b8b8b8",
                bg="#e8f1fb" if can_r else self._bg,
            )
        except Exception:
            pass

    def _schedule_refresh(self, _event: Any = None) -> None:
        if self._refresh_pending:
            return
        self._refresh_pending = True
        try:
            self.after_idle(self._flush_refresh)
        except Exception:
            self._refresh_pending = False

    def _flush_refresh(self) -> None:
        self._refresh_pending = False
        self.refresh_scrollregion()

    def refresh_scrollregion(self) -> None:
        """重算工具栏高度、scrollregion、箭头状态与子控件滚轮绑定。"""
        try:
            if not self.winfo_exists():
                return
            content_w, viewport_w, content_h = self._get_dimensions()
            if int(self.canvas.winfo_reqheight()) != content_h:
                self.canvas.configure(height=content_h)
            target_w = max(content_w, viewport_w)
            self.canvas.configure(scrollregion=(0, 0, target_w, content_h))
            if viewport_w > 0 and content_w <= viewport_w:
                self.canvas.xview_moveto(0.0)
            self.bind_scroll_to_children()
            self._update_arrow_states()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 鼠标滚轮拦截（不抢焦点、不滚动下方 Treeview）
    # ------------------------------------------------------------------
    def is_pointer_inside(self, x_root: int, y_root: int) -> bool:
        try:
            if not self.winfo_exists() or not self.winfo_viewable():
                return False
            x0 = int(self.winfo_rootx())
            y0 = int(self.winfo_rooty())
            x1 = x0 + int(self.winfo_width())
            y1 = y0 + int(self.winfo_height())
            return x0 <= int(x_root) <= x1 and y0 <= int(y_root) <= y1
        except Exception:
            return False

    def _handle_wheel_event(self, event: Any, *, require_pointer_inside: bool) -> Optional[str]:
        if require_pointer_inside:
            x_root = getattr(event, "x_root", None)
            y_root = getattr(event, "y_root", None)
            if x_root is None or y_root is None:
                return None
            if not self.is_pointer_inside(int(x_root), int(y_root)):
                return None

        serial = getattr(event, "serial", None)
        if serial is not None and serial == self._last_event_serial:
            return "break"
        self._last_event_serial = serial

        delta = int(getattr(event, "delta", 0) or 0)
        if delta != 0:
            self.scroll_by_delta(delta)
            return "break"
        return None

    def _on_intercept_wheel(self, event: Any) -> Optional[str]:
        return self._handle_wheel_event(event, require_pointer_inside=True)

    def _on_local_wheel(self, event: Any) -> Optional[str]:
        return self._handle_wheel_event(event, require_pointer_inside=False)

    def _prepend_intercept_tag(self, widget: tk.Misc) -> None:
        try:
            if widget is None or not widget.winfo_exists():
                return
            w_key = str(widget)
            tags = list(widget.bindtags())
            if self._intercept_tag not in tags:
                widget.bindtags((self._intercept_tag, *tags))
            self._installed_widgets.add(w_key)
        except Exception:
            pass

    def install_wheel_intercept(self, *widgets: Any) -> None:
        """在指定控件（如顶层窗口、Treeview、搜索框）的 bindtags 首位挂载滚轮拦截器。"""
        for w in widgets:
            if w is not None:
                self._prepend_intercept_tag(w)

    def bind_scroll_to_children(self) -> None:
        """递归为工具栏自身与所有子孙控件绑定横向滚轮处理。"""
        stack: list[tk.Misc] = [self, self.canvas, self.inner_frame, self.btn_left, self.btn_right]
        while stack:
            w = stack.pop()
            try:
                if not w.winfo_exists():
                    continue
                w_key = str(w)
                if w_key not in self._bound_children:
                    self._bound_children.add(w_key)
                    w.bind("<MouseWheel>", self._on_local_wheel, add="+")
                    w.bind("<Shift-MouseWheel>", self._on_local_wheel, add="+")
                    w.bind("<Alt-MouseWheel>", self._on_local_wheel, add="+")
                for child in w.winfo_children():
                    stack.append(child)
            except Exception:
                continue

    def _on_destroy(self, event: Any = None) -> None:
        if event is not None and event.widget is not self:
            return
        try:
            self.unbind_class(self._intercept_tag, "<MouseWheel>")
            self.unbind_class(self._intercept_tag, "<Shift-MouseWheel>")
            self.unbind_class(self._intercept_tag, "<Alt-MouseWheel>")
        except Exception:
            pass

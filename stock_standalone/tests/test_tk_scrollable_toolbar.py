# -*- coding: utf-8 -*-
"""
tests/test_tk_scrollable_toolbar.py — TK 顶部横向滚轮工具栏单元测试
"""

from __future__ import annotations

import pathlib
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace

from tk_gui_modules.scrollable_toolbar import HorizontalScrollToolbar


def _build_narrow_toolbar():
    root = tk.Tk()
    root.geometry("260x180+0+0")
    bar = HorizontalScrollToolbar(root, bg="#f0f0f0", xscrollincrement=24, wheel_step_units=3)
    bar.pack(side="top", fill="x")

    buttons = []
    for i in range(15):
        b = tk.Button(bar.inner_frame, text=f"功能{i:02d}")
        b.pack(side="left", padx=2)
        buttons.append(b)

    right_fr = tk.Frame(bar.inner_frame)
    right_fr.pack(side="left", padx=4)
    for lbl in ("Win", "TDX", "DC", "Vis", "Vo", "Pop"):
        ttk.Checkbutton(right_fr, text=lbl).pack(side="left", padx=1)

    tree = ttk.Treeview(root, columns=("c1",), show="headings")
    tree.pack(side="top", fill="both", expand=True)
    bar.install_wheel_intercept(root, tree)

    root.update_idletasks()
    root.update()
    bar.refresh_scrollregion()
    root.update_idletasks()
    root.update()
    return root, bar, buttons, right_fr, tree


def test_scrollable_toolbar_overflow_and_wheel_scroll():
    root, bar, _buttons, _right_fr, _tree = _build_narrow_toolbar()
    try:
        st0 = bar.get_scroll_state()
        assert st0["content_width"] > st0["viewport_width"]
        assert st0["can_right"] is True
        assert st0["can_left"] is False

        # 向下滚轮 -> 向右滚动
        ev_dn = SimpleNamespace(delta=-120, serial=101)
        assert bar._handle_wheel_event(ev_dn, require_pointer_inside=False) == "break"
        st1 = bar.get_scroll_state()
        assert st1["xview"][0] > st0["xview"][0]
        assert st1["can_left"] is True

        # 同一 serial 不重复滚动
        x_before = st1["xview"][0]
        assert bar._handle_wheel_event(ev_dn, require_pointer_inside=False) == "break"
        assert bar.get_scroll_state()["xview"][0] == x_before

        # 向上滚轮 -> 向左滚动
        ev_up = SimpleNamespace(delta=120, serial=102)
        assert bar._handle_wheel_event(ev_up, require_pointer_inside=False) == "break"
        assert bar.get_scroll_state()["xview"][0] < x_before
    finally:
        root.destroy()


def test_scrollable_toolbar_pointer_intercept_and_shrink_reset():
    root, bar, buttons, right_fr, tree = _build_narrow_toolbar()
    try:
        bx = bar.winfo_rootx() + 10
        by = bar.winfo_rooty() + 10
        assert bar.is_pointer_inside(bx, by) is True
        assert bar.is_pointer_inside(bx, bar.winfo_rooty() + bar.winfo_height() + 40) is False

        # 鼠标在工具栏内时拦截滚轮并返回 "break"
        ev_in = SimpleNamespace(delta=-120, serial=201, x_root=bx, y_root=by)
        assert bar._on_intercept_wheel(ev_in) == "break"

        # 鼠标在工具栏外时不拦截（透传给下方 tree）
        ev_out = SimpleNamespace(delta=-120, serial=202, x_root=bx, y_root=by + bar.winfo_height() + 40)
        assert bar._on_intercept_wheel(ev_out) is None

        # 隐藏大部分按钮后自动收缩并复位滚动条
        for b in buttons[2:]:
            b.pack_forget()
        right_fr.pack_forget()
        root.update_idletasks()
        bar.refresh_scrollregion()
        root.update_idletasks()
        st = bar.get_scroll_state()
        assert st["xview"][0] == 0.0
        assert st["can_right"] is False
    finally:
        root.destroy()


def test_instock_monitor_tk_integration_markers():
    src = pathlib.Path("instock_MonitorTK.py").read_text(encoding="utf-8")
    assert "from tk_gui_modules.scrollable_toolbar import HorizontalScrollToolbar" in src
    assert "self.top_action_toolbar = HorizontalScrollToolbar(" in src
    assert "self.top_action_toolbar.install_wheel_intercept(" in src
    assert '"内存清理": {' in src
    assert "toolbar.refresh_scrollregion()" in src

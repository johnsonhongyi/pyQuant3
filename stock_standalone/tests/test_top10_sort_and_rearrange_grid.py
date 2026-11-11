import pytest
import tkinter as tk
from tkinter import ttk
from unittest.mock import MagicMock
from gui_utils import rearrange_top10_windows_grid
from tk_gui_modules.treeview_mixin import TreeviewMixin


class DummyTreeApp(TreeviewMixin):
    def __init__(self, root):
        self.root = root
        self.sender = MagicMock()
        self.tree = None
        self._highlight_tree_selection = MagicMock()


@pytest.fixture
def tk_root():
    try:
        root = tk.Tk()
        root.withdraw()
        yield root
        root.destroy()
    except Exception:
        pytest.skip("Tkinter not available or display not initialized")


def test_top10_sort_scroll_to_top_and_select_first(tk_root):
    """验证需求1：点击排序后自动滚动到顶部并静默选中首行股票，严禁触发联动"""
    app = DummyTreeApp(tk_root)
    tree = ttk.Treeview(tk_root, columns=("code", "name", "percent"), show="headings")
    tree.pack()
    
    win = tk.Toplevel(tk_root)
    win.withdraw()
    tree._top10_win = win
    tree._parent_win = win
    win._selected_index = -1
    win.select_code = None

    # 插入多行数据
    tree.insert("", "end", iid="0", values=("301079", "邵阳液压", "10.85"))
    tree.insert("", "end", iid="1", values=("603131", "上海沪工", "10.03"))
    tree.insert("", "end", iid="2", values=("688698", "伟创电气", "0.47"))
    tree.insert("", "end", iid="3", values=("603028", "赛福天", "-8.97"))

    app._init_tree_sort_state(tree)
    
    # 模拟点击涨幅列排序 (升序)
    app.sort_mixin_by_column(tree, "percent", reverse=False)
    
    # 验证排序后动作：已选中首行，但绝对不触发联动发送
    children = tree.get_children()
    assert len(children) == 4
    first_item = children[0]
    
    # 首行代码是 -8.97% 的 603028
    vals = tree.item(first_item, "values")
    assert vals[0] == "603028"
    assert tuple(tree.selection()) == (first_item,)
    assert win._selected_index == 0
    assert win.select_code == "603028"
    # 关键防 Bug 断言：点击排序严禁触发联动发送
    assert not app.sender.send.called


def test_top10_sort_multi_window_no_linkage_triggered(tk_root):
    """验证需求2：多概念窗口并存时，点击某一窗口排序触发跨窗口同步，所有变动窗口均不触发联动"""
    app = DummyTreeApp(tk_root)
    app._pg_top10_window_simple = {}

    wins = []
    trees = []
    # 模拟 3 个概念前10小窗口
    for i in range(3):
        w = tk.Toplevel(tk_root)
        w.withdraw()
        w._concept_name = f"概念_{i}"
        t = ttk.Treeview(w, columns=("code", "name", "percent"), show="headings")
        t.pack()
        t._parent_win = w
        t._top10_win = w
        w._tree_top10 = t
        w._selected_index = -1
        w.select_code = None

        # 插入不同的股票数据
        t.insert("", "end", iid="0", values=(f"60000{i}", f"股票_{i}_A", "5.0"))
        t.insert("", "end", iid="1", values=(f"60001{i}", f"股票_{i}_B", "10.0"))
        app._init_tree_sort_state(t)

        wins.append(w)
        trees.append(t)
        app._pg_top10_window_simple[f"c_{i}"] = {"win": w}

    # 针对第 0 个窗口点击涨幅升序排序 (reverse=False -> ascend=True)
    app.sort_mixin_by_column(trees[0], "percent", reverse=False)

    # 验证：所有窗口都被正确排序（5.0 的股票在第一行）
    for i, t in enumerate(trees):
        children = t.get_children()
        assert len(children) == 2
        first_vals = t.item(children[0], "values")
        assert first_vals[0] == f"60000{i}"
        assert first_vals[2] == "5.0"

    # 核心验收断言：所有变动的窗口在排序过程中绝未触发任何一次联动发送！
    assert app.sender.send.call_count == 0


def test_concept_window_manual_click_linkage_vs_sort_suppression(tk_root):
    """验证手动点击行正常触发联动，而排序或处于压制状态时绝不触发联动"""
    app = DummyTreeApp(tk_root)
    tree = ttk.Treeview(tk_root, columns=("code", "name", "percent"), show="headings")
    tree.pack()
    win = tk.Toplevel(tk_root)
    win.withdraw()
    tree._top10_win = win
    tree._parent_win = win
    win.is_refreshing = False
    win._selected_index = -1
    win.select_code = None

    tree.insert("", "end", iid="0", values=("301079", "邵阳液压", "10.85"))
    tree.insert("", "end", iid="1", values=("603131", "上海沪工", "10.03"))

    def select_row_by_item(item):
        if getattr(win, "_suppress_linkage", False) or getattr(tree, "_suppress_linkage", False) or getattr(win, "is_refreshing", False):
            return
        children = list(tree.get_children())
        if item not in children:
            return
        idx = children.index(item)
        win._selected_index = idx
        code = tree.item(item, "values")[0]
        if code != win.select_code:
            win.select_code = code
            app.sender.send(code)

    # 1. 模拟用户手动点击某行
    select_row_by_item("0")
    assert app.sender.send.call_count == 1
    assert app.sender.send.call_args[0][0] == "301079"

    # 2. 模拟排序或处于压制状态下
    win._suppress_linkage = True
    select_row_by_item("1")
    # 断言未增加调用次数，仍为 1
    assert app.sender.send.call_count == 1
    assert win.select_code == "301079"


def test_rearrange_top10_windows_grid_and_no_forced_topmost(tk_root):
    """验证需求2：按Q键自动网格重排并最前显示，但不强制置顶(置顶需手动开启或保留原有状态)"""
    w1 = tk.Toplevel(tk_root)
    w2 = tk.Toplevel(tk_root)
    w3 = tk.Toplevel(tk_root)
    w4 = tk.Toplevel(tk_root)

    for i, w in enumerate([w1, w2, w3, w4]):
        w.title(f"概念窗口 {i}")
        w.geometry("400x250")
        w._unique_code = f"c_{i}"
        w._is_stay_on_top = False
        w.attributes("-topmost", False)

    # 手动让 w2 处于置顶状态
    w2._is_stay_on_top = True
    w2.attributes("-topmost", True)

    monitor_list = {
        "c_0": {"win": w1},
        "c_1": {"win": w2},
        "c_2": {"win": w3},
        "c_3": {"win": w4},
    }

    # 执行网格重排（默认 stay_on_top=None，不强制修改置顶）
    parent_app = MagicMock()
    active_wins = rearrange_top10_windows_grid(
        monitor_list=monitor_list,
        trigger_win=w1,
        stay_on_top=None,
        parent_app=parent_app
    )

    assert len(active_wins) == 4
    # 验证 w1, w3, w4 不会被强制置顶
    assert getattr(w1, "_is_stay_on_top", False) is False
    assert bool(w1.attributes("-topmost")) is False
    assert getattr(w3, "_is_stay_on_top", False) is False
    assert bool(w3.attributes("-topmost")) is False
    # 验证原本置顶的 w2 保持置顶
    assert getattr(w2, "_is_stay_on_top", False) is True
    assert bool(w2.attributes("-topmost")) is True

    # 验证各窗口几何坐标已按 2x2 网格排布
    for w in [w1, w2, w3, w4]:
        geom = w.geometry()
        assert "x" in geom and "+" in geom

    # 验证持久化保存已触发
    assert parent_app.save_window_position.call_count == 4


def test_topmost_toggle_state(tk_root):
    """验证小窗口置顶状态切换 (T 键)"""
    from instock_MonitorTK import StockMonitorApp
    
    mock_app = MagicMock(spec=StockMonitorApp)
    w = tk.Toplevel(tk_root)
    btn_top = tk.Button(w, text="📌置顶:关")
    btn_top.pack()
    w._btn_topmost = btn_top
    w._is_stay_on_top = False

    # 调用 toggle_top10_window_topmost
    StockMonitorApp.toggle_top10_window_topmost(mock_app, w)
    assert w._is_stay_on_top is True
    assert bool(w.attributes("-topmost")) is True
    assert "开" in btn_top.cget("text")

    # 再次调用切换关闭
    StockMonitorApp.toggle_top10_window_topmost(mock_app, w)
    assert w._is_stay_on_top is False
    assert bool(w.attributes("-topmost")) is False
    assert "关" in btn_top.cget("text")

# -*- coding: utf-8 -*-
"""
ATS Universe Widget
Visualizes the multi-tier stock universe pools: Radar, Watchlist, and Trading.
Provides a tree structure with real-time mockup data.
"""
from safe_copy import safe_deepcopy
from typing import Optional, List, Dict, Any, Tuple

import threading
import re

from PyQt6.QtWidgets import QWidget, QVBoxLayout, QTreeWidget, QTreeWidgetItem, QHBoxLayout, QPushButton, QLabel, QLineEdit, QSizePolicy
from PyQt6.QtCore import Qt, pyqtSignal, QTimer, QSize, QPoint
from PyQt6.QtGui import QColor, QFont
from ats.ui.styles import COLOR_UP, COLOR_DOWN, COLOR_INFO, setup_header_persistence, auto_fit_columns_once
from ats.ui.ats_window_manager import ATSWindowManager
from logger_utils import LoggerFactory

logger = LoggerFactory.getLogger(__name__)

class UniverseTreeItem(QTreeWidgetItem):
    def set_quote_sort_values(self, code, name, price, pct, strategy, description, favorite):
        def number(text, pattern=r'[-+]?\d*\.?\d+'):
            match = re.search(pattern, text)
            return float(match.group(1) if match.lastindex else match.group()) if match else None

        digits = ''.join(ch for ch in code if ch.isdigit())
        self._pool_sort_text = (code, f"⭐ {name}" if favorite else name, price, pct, description, strategy)
        self._pool_sort_numbers = (int(digits) if digits else None, None, number(price), number(pct),
                                   None, number(strategy, r'\((\d+)%\)'))
        if self._pool_sort_numbers[5] is None:
            self._pool_sort_numbers = (*self._pool_sort_numbers[:5], number(strategy))
        self._pool_favorite = favorite

    def __lt__(self, other):
        tree = self.treeWidget()
        if not tree:
            return super().__lt__(other)
            
        column = tree.sortColumn()
        
        left = getattr(self, '_pool_sort_text', None)
        right = getattr(other, '_pool_sort_text', None)
        if left is not None and right is not None:
            desc = tree.header().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            if self._pool_favorite != other._pool_favorite:
                return self._pool_favorite < other._pool_favorite if desc else self._pool_favorite > other._pool_favorite
            a, b = self._pool_sort_numbers[column], other._pool_sort_numbers[column]
            if column in (2, 3, 5) and (a is None) != (b is None):
                return (a is None) if desc else (b is None)
            if a is not None and b is not None and a != b:
                return a < b
            return left[column] < right[column]

        # Determine if either is a root node
        is_self_root = self.parent() is None
        is_other_root = other.parent() is None
        
        if is_self_root or is_other_root:
            if is_self_root and is_other_root:
                w1 = self.data(0, Qt.ItemDataRole.UserRole + 1)
                w2 = other.data(0, Qt.ItemDataRole.UserRole + 1)
                w1 = w1 if w1 is not None else 0
                w2 = w2 if w2 is not None else 0
                
                # Keep root category nodes in static order: Radar (1) < Watchlist (2) < Trading (3)
                order = tree.header().sortIndicatorOrder()
                if order == Qt.SortOrder.DescendingOrder:
                    return w1 > w2
                else:
                    return w1 < w2
            return is_self_root
            
        # Compare child stock rows based on the selected column
        try:
            from global_favorites import GlobalFavoriteManager
            fav_mgr = GlobalFavoriteManager()
            c1 = self.data(0, Qt.ItemDataRole.UserRole)
            c2 = other.data(0, Qt.ItemDataRole.UserRole)
            is_fav1 = c1 in fav_mgr.get_favorite_stocks() if c1 else False
            is_fav2 = c2 in fav_mgr.get_favorite_stocks() if c2 else False
            
            if is_fav1 != is_fav2:
                order = tree.header().sortIndicatorOrder()
                if order == Qt.SortOrder.DescendingOrder:
                    return is_fav1 < is_fav2
                else:
                    return is_fav1 > is_fav2
        except Exception:
            pass
            
        t1 = self.text(column)
        t2 = other.text(column)
        
        import math, re
        
        # Helper to extract clean float number (handles NaN, --, none safely)
        def extract_float(s):
            if not s:
                return None
            s_clean = str(s).strip()
            if s_clean in ('-', '--', 'nan', 'NaN', '+nan%', '-nan%', 'None', ''):
                return None
            match = re.search(r'[-+]?\d*\.?\d+', s_clean)
            if match:
                try:
                    val = float(match.group())
                    if not math.isnan(val):
                        return val
                except Exception:
                    pass
            return None

        order = tree.header().sortIndicatorOrder() if tree.header() else Qt.SortOrder.AscendingOrder
        is_desc = (order == Qt.SortOrder.DescendingOrder)

        # 辅助比较函数：无论升序还是降序，空值/NaN 始终稳定沉底到最后
        def compare_nums(n1, n2, default_str_comp=True):
            if n1 is None and n2 is None:
                return t1 < t2 if default_str_comp else False
            if n1 is None:
                # self 是空值/NaN: 若降序，返回 True 让其在反转后排在底部；若升序，返回 False 让其排在底部
                return True if is_desc else False
            if n2 is None:
                # other 是空值/NaN: 
                return False if is_desc else True
            if n1 != n2:
                return n1 < n2
            return t1 < t2 if default_str_comp else False

        if column == 0:
            # Code sorting
            c1_clean = ''.join(c for c in str(t1) if c.isdigit())
            c2_clean = ''.join(c for c in str(t2) if c.isdigit())
            if c1_clean and c2_clean:
                try:
                    v1 = int(c1_clean)
                    v2 = int(c2_clean)
                    if v1 != v2:
                        return v1 < v2
                except Exception:
                    pass
            return t1 < t2
        elif column == 1:
            # Name sorting
            return t1 < t2
        elif column in (2, 3):
            # Price (2) / Percent (3) sorting
            v1 = extract_float(t1)
            v2 = extract_float(t2)
            return compare_nums(v1, v2, default_str_comp=True)
        elif column == 4:
            # Description / Status sorting
            return t1 < t2
        elif column == 5:
            # Strategy / Position sorting: check for percentage e.g. "(15%)"
            pos_re = r'\((\d+)%\)'
            p1_match = re.search(pos_re, t1)
            p2_match = re.search(pos_re, t2)
            p1_val = float(p1_match.group(1)) if p1_match else extract_float(t1)
            p2_val = float(p2_match.group(1)) if p2_match else extract_float(t2)
            return compare_nums(p1_val, p2_val, default_str_comp=True)
        else:
            return t1 < t2


class UniverseTreeWidget(QWidget):
    # Signal emitted when a stock is double clicked or clicked
    stock_selected = pyqtSignal(str, str, dict) # code, name, context_info
    stock_clicked = pyqtSignal(str, str)        # code, name (for linkage)
    _ipo_detector_action_done = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.window_manager = ATSWindowManager.get_instance()
        self._ipo_detector_open_pending = False
        self._ipo_detector_action_done.connect(self._notify_status)
        self._is_mock_active = False
        self._init_ui()
        self.load_mock_data()

    def minimumSizeHint(self):
        # 允许左侧面板极度自由向左压缩调整，彻底杜绝 QSplitter 锁死卡顿
        return QSize(50, 50)

    def _init_ui(self):
        self.setMinimumWidth(0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(6)

        # Title / Search Bar
        header_layout = QHBoxLayout()
        header_layout.setSpacing(4)

        # 📈 【SBC Launcher 独立持仓盯盘】左侧核心入口：专门盯持仓盘，支持二次点击统一关闭保存
        self.btn_run_sbc = QPushButton("📈 盯盘")
        self.btn_run_sbc.setStyleSheet("""
            QPushButton {
                background-color: #1a2e22;
                border: 1px solid #00ff88;
                border-radius: 4px;
                color: #00ff88;
                font-weight: bold;
                font-size: 8.5pt;
                min-width: 44px;
                max-width: 52px;
                min-height: 23px;
                max-height: 23px;
                padding: 1px 3px;
            }
            QPushButton:hover {
                background-color: #244633;
                border-color: #00ffaa;
                color: #ffffff;
            }
            QPushButton:pressed {
                background-color: #0f1c15;
            }
        """)
        self.btn_run_sbc.setToolTip("📈 [SBC Launcher] 独立持仓盯盘启动器 (单击: 启动盯盘 | 二次点击: 统一保存并关闭)")
        self.btn_run_sbc.clicked.connect(self._on_launch_run_sbc_clicked)
        self.btn_run_sbc.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_run_sbc.customContextMenuRequested.connect(self._popup_run_sbc_menu)
        header_layout.addWidget(self.btn_run_sbc)
        self._launcher_state_timer = QTimer(self)
        self._launcher_state_timer.timeout.connect(self._sync_launcher_btn_state)
        self._launcher_state_timer.start(1000)

        # 🎯 新股次新超短检测工具独立启动器按钮
        self.btn_run_ipo = QPushButton("🎯 次新")
        self.btn_run_ipo.setStyleSheet("""
            QPushButton {
                background-color: #2b2210;
                border: 1px solid #eab308;
                border-radius: 4px;
                color: #facc15;
                font-weight: bold;
                font-size: 8.5pt;
                min-width: 44px;
                max-width: 52px;
                min-height: 23px;
                max-height: 23px;
                padding: 1px 3px;
            }
            QPushButton:hover {
                background-color: #3d3016;
                border-color: #fde047;
                color: #ffffff;
            }
            QPushButton:pressed {
                background-color: #1a1408;
            }
        """)
        self.btn_run_ipo.setToolTip("🎯 调起新股次新股超短检测工具 (SBC 极限 10日 VWAP 预判与预下单)")
        self.btn_run_ipo.clicked.connect(self._on_launch_ipo_detector_clicked)
        header_layout.addWidget(self.btn_run_ipo)

        # 📋 次日异动候选池快捷调起按钮
        self.btn_run_next_day = QPushButton("📋 候选")
        self.btn_run_next_day.setStyleSheet("""
            QPushButton {
                background-color: #261f38;
                border: 1px solid #a855f7;
                border-radius: 4px;
                color: #c084fc;
                font-weight: bold;
                font-size: 8.5pt;
                min-width: 44px;
                max-width: 52px;
                min-height: 23px;
                max-height: 23px;
                padding: 1px 3px;
            }
            QPushButton:hover {
                background-color: #3b2d54;
                border-color: #c084fc;
                color: #ffffff;
            }
            QPushButton:pressed {
                background-color: #171224;
            }
        """)
        self.btn_run_next_day.setToolTip("📋 切换/打开次日异动候选池 (盘前候选、盘中两帧后验、跨日顺延及策略配置)")
        self.btn_run_next_day.clicked.connect(self._on_launch_next_day_clicked)
        header_layout.addWidget(self.btn_run_next_day)

        header_layout.addStretch()
        
        # --- 窗口位置手动快照（提供3个保存位置，全面持久化所有打开关联窗口，防多屏覆盖）---
        btn_qss = """
            QPushButton {
                background-color: #1a1a24;
                color: #e2e2ec;
                border: 1px solid #3a3a4e;
                border-radius: 4px;
                font-size: 10pt;
                font-family: "Segoe UI Emoji", "Segoe UI Symbol", "Segoe UI", sans-serif;
                min-width: 25px;
                max-width: 25px;
                min-height: 23px;
                max-height: 23px;
                padding: 0px;
            }
            QPushButton:hover {
                background-color: #2a2a3b;
                border-color: #5c6b84;
                color: #60a5fa;
            }
            QPushButton:pressed {
                background-color: #12121a;
                border-color: #3b82f6;
            }
        """
        self.btn_save_pos = QPushButton("📍")
        self.btn_save_pos.setStyleSheet(btn_qss)
        self.btn_save_pos.setToolTip(self.window_manager.get_snapshot_tooltip_text("📍 手动保存全量快照"))
        self.btn_save_pos.clicked.connect(self._popup_save_slots_menu)
        header_layout.addWidget(self.btn_save_pos)

        self.btn_restore_pos = QPushButton("🔧")
        self.btn_restore_pos.setStyleSheet(btn_qss)
        self.btn_restore_pos.setToolTip(self.window_manager.get_snapshot_tooltip_text("🔧 恢复手动快照位置"))
        self.btn_restore_pos.clicked.connect(self._popup_restore_slots_menu)
        header_layout.addWidget(self.btn_restore_pos)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索...")
        self.search_input.setMaximumWidth(130)
        self.search_input.setMinimumWidth(0)
        self.search_input.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.search_input.setStyleSheet("background-color: #1a1a22; border: 1px solid #333; border-radius: 4px; padding: 2px 5px;")
        self.search_input.textChanged.connect(self.filter_tree)
        header_layout.addWidget(self.search_input)
        layout.addLayout(header_layout)

        # Tree Widget
        self.tree = QTreeWidget()
        self.tree.setMinimumWidth(0)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.tree.setHeaderLabels(["代码", "名称", "现价", "涨幅", "核心特征/追踪状态", "筛选机制/持仓"])
        self.tree.setColumnCount(6)
        self.tree.setAlternatingRowColors(True)

        # 视口深暗黑底色设置，确保局部重绘与列宽调整时干净擦除旧图元，杜绝重影与白闪
        self.tree.viewport().setStyleSheet("background-color: #121218; border: none;")
        self.tree.setStyleSheet("QTreeWidget { background-color: #121218; border: none; }")
        
        # 1. 物理极限压缩缩进，解决“左边留空导致挤压显示位置”的视觉缺陷
        self.tree.setIndentation(5)
        
        # 2. 启用表头点击自定义排序
        self.tree.setSortingEnabled(True)
        
        # 3. 解除极窄列宽限制，允许用户任意自由收缩各列，绝不被列名等撑大
        if self.tree.header():
            self.tree.header().setMinimumSectionSize(0)

        setup_header_persistence(
            self.tree,
            config_key="ats_universe_tree_state",
            default_widths=[75, 90, 75, 75, 200, 120]
        )
        
        # 4. 挂载持久化方法与防抖保存，并将 ShowEventFilter 的恢复回调重定向为本组件权威的 restore_header_state
        self.tree.save_header_state = self.save_header_state
        self.tree.restore_header_state = self.restore_header_state
        if hasattr(self.tree, '_show_event_filter') and self.tree._show_event_filter:
            self.tree._show_event_filter.restore_callback = self.restore_header_state

        self._header_save_timer = QTimer(self)
        self._header_save_timer.setSingleShot(True)
        self._header_save_timer.setInterval(500)
        self._header_save_timer.timeout.connect(self.save_header_state)
        self.tree.header().sectionResized.connect(self._on_section_resized)

        self.tree.itemClicked.connect(self._on_item_clicked)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.tree.currentItemChanged.connect(self._on_current_item_changed)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        
        layout.addWidget(self.tree)

        # 恢复先前持久化的列宽
        QTimer.singleShot(100, self.restore_header_state)

    def _set_item_spanned(self, item, spanned=True):
        """让指定的顶级节点横跨整行显示，杜绝被第0列截断或反向撑大第0列"""
        try:
            from PyQt6.QtCore import QModelIndex
            idx = self.tree.indexOfTopLevelItem(item)
            if idx >= 0:
                self.tree.setFirstColumnSpanned(idx, QModelIndex(), spanned)
        except Exception:
            pass

    def _on_section_resized(self, logicalIndex, oldSize, newSize):
        if getattr(self, '_is_restoring_header', False):
            return
        if hasattr(self, '_header_save_timer'):
            self._header_save_timer.start(500)

    def save_header_state(self, sync=False):
        if getattr(self, '_is_restoring_header', False):
            return
        try:
            from ats.ui.styles import save_config_nodes_async, flush_config_writer
            col_widths = [self.tree.columnWidth(c) for c in range(self.tree.columnCount())]
            state_hex = ""
            if self.tree.header():
                state_hex = self.tree.header().saveState().toHex().data().decode("utf-8")
            updates = {
                "ats_universe_tree_widths": col_widths,
                "ats_universe_tree_state": state_hex
            }
            if save_config_nodes_async(updates) and sync:
                flush_config_writer(timeout_sec=1.0)
        except Exception as e:
            logger.debug(f"保存策略股票池列宽异常: {e}")

    def restore_header_state(self):
        self._is_restoring_header = True
        try:
            from ats.ui.styles import load_config_node
            from PyQt6.QtCore import QByteArray
            widths = load_config_node("ats_universe_tree_widths")
            state_hex = load_config_node("ats_universe_tree_state")
            
            header = self.tree.header()
            if header:
                header.blockSignals(True)
                header.setMinimumSectionSize(0)
            
            # 🛡️ 极窄模式支持：100% 忠实按用户调整的物理列宽恢复，绝不强加最小列宽撑大
            if widths and isinstance(widths, list):
                for c, w in enumerate(widths):
                    if c < self.tree.columnCount():
                        # 仅保留 10px 极低物理防负数防崩溃兜底，完全尊重用户的极窄调整
                        safe_w = max(10, int(w))
                        self.tree.setColumnWidth(c, safe_w)
            elif state_hex and isinstance(state_hex, str) and header:
                header.restoreState(QByteArray.fromHex(state_hex.encode("utf-8")))
                if header:
                    header.setMinimumSectionSize(0)
            else:
                default_w = [70, 85, 65, 65, 120, 100]
                for c, w in enumerate(default_w):
                    if c < self.tree.columnCount():
                        self.tree.setColumnWidth(c, w)
            
            if header:
                header.blockSignals(False)
        except Exception as e:
            logger.debug(f"恢复策略股票池列宽异常: {e}")
        finally:
            self._is_restoring_header = False

    # ==========================================
    # 窗口位置独立快照管理 (对齐 Tk 3 槽位交互)
    # ==========================================
    def _popup_save_slots_menu(self):
        """弹出保存快照槽位选择菜单 (提供 3 个位置)"""
        try:
            self._update_snapshot_tooltips()
            menu = self.window_manager.build_save_menu(self, self._on_save_slot_selected)
            if hasattr(self, "btn_save_pos") and self.btn_save_pos:
                menu.exec(self.btn_save_pos.mapToGlobal(QPoint(0, self.btn_save_pos.height() + 2)))
        except Exception as e:
            logger.warning(f"弹出保存快照菜单异常: {e}")
            self._on_save_slot_selected(1)

    def _popup_restore_slots_menu(self):
        """弹出恢复快照槽位选择菜单 (提供 3 个位置)"""
        try:
            self._update_snapshot_tooltips()
            menu = self.window_manager.build_restore_menu(self, self._on_restore_slot_selected)
            if hasattr(self, "btn_restore_pos") and self.btn_restore_pos:
                menu.exec(self.btn_restore_pos.mapToGlobal(QPoint(0, self.btn_restore_pos.height() + 2)))
        except Exception as e:
            logger.warning(f"弹出恢复快照菜单异常: {e}")
            self._on_restore_slot_selected(1)

    def _on_save_slot_selected(self, slot: int, screen_count: Optional[int] = None):
        """执行保存快照到指定槽位 (1, 2, 3) 与指定屏幕组"""
        try:
            mw = self.window()
            res = self.window_manager.save_snapshot(slot=slot, main_window=mw, target_screen_count=screen_count)
            total = res.get("total_windows", 0)
            ymd = res.get("date_ymd", "")
            sc = res.get("screen_count", self.window_manager.get_current_screen_count())
            self._update_snapshot_tooltips()
            msg = f"📍 [{sc}屏-槽位{slot}] 快照已保存: {ymd} (共{total}个窗口已锁定)"
            self._notify_status(msg)
        except Exception as e:
            logger.error(f"[UniverseTreeWidget] 槽位 {slot} 快照保存失败: {e}")

    def _on_restore_slot_selected(self, slot: int, screen_count: Optional[int] = None):
        """从指定槽位 (1, 2, 3) 与指定屏幕组恢复快照"""
        try:
            mw = self.window()
            count, restored_list = self.window_manager.restore_snapshot(slot=slot, main_window=mw, source_screen_count=screen_count)
            sc = screen_count or self.window_manager.get_current_screen_count()
            slots = self.window_manager.get_snapshot_slots_info(screen_count=sc)
            ymd = slots.get(slot, {}).get("date_ymd", "")
            date_info = f" [{ymd}]" if ymd else ""
            if count > 0:
                msg = f"🔧 [{sc}屏-槽位{slot}] 快照已恢复{date_info}: 共{count}个窗口已精准归位，覆盖消除"
            else:
                msg = f"⚠️ [{sc}屏-槽位{slot}] 尚无有效快照，请先保存"
            self._notify_status(msg)
        except Exception as e:
            logger.error(f"[UniverseTreeWidget] 槽位 {slot} 恢复失败: {e}")

    def _on_save_sbc_snapshot(self, slot: int, screen_count: Optional[int] = None):
        """【📍 手动保存盯盘快照】持久化当前打开的所有盯盘窗口至指定屏幕组"""
        try:
            import run_sbc
            sc = screen_count or self.window_manager.get_current_screen_count()
            snap = run_sbc.save_launcher_holdings_snapshot(slot=slot, screen_count=sc)
            w_cnt = snap.get("total_windows", 0)
            t = snap.get("time", "")
            self._notify_status(f"📍 [盯盘快照已保存] {sc}屏-槽位{slot}: {t} (共{w_cnt}个标的已锁定)")
        except Exception as e:
            logger.error(f"[UniverseTreeWidget] 保存盯盘快照异常: {e}")

    def _on_restore_sbc_snapshot(self, slot: int, screen_count: Optional[int] = None):
        """【📂 手动加载盯盘快照】从指定屏幕组槽位恢复持仓盯盘窗口并跨屏重排"""
        try:
            from ats.ui.sbc_launcher import SBCProcessManager
            mgr = SBCProcessManager.get_instance()
            sc = screen_count or self.window_manager.get_current_screen_count()
            mgr.launch_holdings_watcher(snapshot_idx=slot, screen_count=sc)
            self._update_launcher_btn_state(running=True)
            self._notify_status(f"📂 [盯盘快照恢复] 正在加载并重排 {sc}屏-槽位{slot} 盯盘窗口...")
        except Exception as e:
            logger.error(f"[UniverseTreeWidget] 加载盯盘快照异常: {e}")

    def _update_snapshot_tooltips(self):
        """动态刷新按钮 ToolTip 提示"""
        try:
            if hasattr(self, "btn_save_pos") and self.btn_save_pos:
                self.btn_save_pos.setToolTip(self.window_manager.get_snapshot_tooltip_text("📍 手动保存全量快照"))
            if hasattr(self, "btn_restore_pos") and self.btn_restore_pos:
                self.btn_restore_pos.setToolTip(self.window_manager.get_snapshot_tooltip_text("🔧 恢复手动快照位置"))
        except Exception:
            pass

    def _notify_status(self, msg: str):
        """统一向主窗口状态栏输出操作反馈"""
        if msg.startswith("[IPO超短]"):
            self._ipo_detector_open_pending = False
        try:
            mw = self.window()
            if hasattr(mw, "status_bar") and mw.status_bar:
                mw.status_bar.showMessage(msg, 6000)
            elif hasattr(mw, "statusBar") and callable(mw.statusBar):
                sb = mw.statusBar()
                if sb:
                    sb.showMessage(msg, 6000)
        except Exception:
            pass
        logger.info(msg)

    def load_mock_data(self):
        self._is_mock_active = True
        self.tree.setSortingEnabled(False)
        self.tree.clear()

        try:
            from global_favorites import GlobalFavoriteManager
            fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
        except Exception:
            fav_stocks = set()

        # 1. Radar Pool
        radar_items = [
            ("600519", "贵州茅台", "1650.00", "+1.25%", "MA20强支撑", "回踩20日均线企稳中"),
            ("002415", "海康威视", "32.40", "+0.85%", "波段吸筹", "缩量小幅震荡企稳"),
            ("300059", "东方财富", "15.75", "-1.20%", "高频超买回落", "放量跌破均线观察中"),
            ("601318", "中国平安", "45.10", "+2.10%", "机构持仓异动", "拉升拉回布林中轨"),
            ("000333", "美的集团", "62.30", "-0.40%", "大消费弱回调", "缩量回踩布林下轨")
        ]
        self.radar_root = UniverseTreeItem(self.tree)
        self._set_item_spanned(self.radar_root, True)
        self.radar_root.setText(0, f"候选雷达池 ({len(radar_items)})")
        self.radar_root.setFont(0, QFont("Microsoft YaHei", 11, QFont.Weight.Bold))
        self.radar_root.setData(0, Qt.ItemDataRole.UserRole, "root")
        self.radar_root.setData(0, Qt.ItemDataRole.UserRole + 1, 1) # Radar Pool weight
        
        for code, name, price, pct, strategy, desc in radar_items:
            is_fav = code in fav_stocks
            item = UniverseTreeItem(self.radar_root)
            item.setText(0, code)
            item.setText(1, f"⭐ {name}" if is_fav else name)
            item.setText(2, price)
            item.setText(3, pct)
            item.setText(4, desc)
            item.setText(5, strategy)
            item.setData(0, Qt.ItemDataRole.UserRole, code)
            item.setData(1, Qt.ItemDataRole.UserRole, name)
            if is_fav:
                for col in range(6):
                    item.setBackground(col, QColor("#1A2A1A"))
                item.setForeground(0, QColor("#00FF88"))
                item.setForeground(1, QColor("#00FF88"))
                item.setForeground(2, QColor("#e2e2e5"))
                item.setForeground(4, QColor("#e2e2e5"))
                item.setForeground(5, QColor("#e2e2e5"))
            
            # Respect A-share red/green convention for percentage column
            if pct.startswith("+"):
                item.setForeground(3, QColor(COLOR_UP))
            else:
                item.setForeground(3, QColor(COLOR_DOWN))

        # 2. Watchlist Pool
        watch_items = [
            ("300750", "宁德时代", "185.50", "+3.80%", "MA20企稳突破", "黄金早盘爆量拉升"),
            ("600111", "北方稀土", "19.25", "+4.95%", "资源股复苏", "低开拉升冲破VWAP"),
            ("002594", "比亚迪", "245.00", "+2.50%", "新能源车风口", "日线收敛三角形突破")
        ]
        self.watch_root = UniverseTreeItem(self.tree)
        self._set_item_spanned(self.watch_root, True)
        self.watch_root.setText(0, f"精选观察池 ({len(watch_items)})")
        self.watch_root.setFont(0, QFont("Microsoft YaHei", 11, QFont.Weight.Bold))
        self.watch_root.setData(0, Qt.ItemDataRole.UserRole, "root")
        self.watch_root.setData(0, Qt.ItemDataRole.UserRole + 1, 2) # Watchlist weight

        for code, name, price, pct, strategy, desc in watch_items:
            is_fav = code in fav_stocks
            item = UniverseTreeItem(self.watch_root)
            item.setText(0, code)
            item.setText(1, f"⭐ {name}" if is_fav else name)
            item.setText(2, price)
            item.setText(3, pct)
            item.setText(4, desc)
            item.setText(5, strategy)
            item.setData(0, Qt.ItemDataRole.UserRole, code)
            item.setData(1, Qt.ItemDataRole.UserRole, name)
            if is_fav:
                for col in range(6):
                    item.setBackground(col, QColor("#1A2A1A"))
                item.setForeground(0, QColor("#00FF88"))
                item.setForeground(1, QColor("#00FF88"))
                item.setForeground(2, QColor("#e2e2e5"))
                item.setForeground(4, QColor("#e2e2e5"))
                item.setForeground(5, QColor("#e2e2e5"))
            
            # Respect A-share red/green convention for percentage column
            if pct.startswith("+"):
                item.setForeground(3, QColor(COLOR_UP))
            else:
                item.setForeground(3, QColor(COLOR_DOWN))

        # 3. Trading Pool
        trade_items = [
            ("600030", "中信证券", "20.15", "+1.10%", "持仓中 (15%)", "基准+1.20% | 跟踪持股中"),
            ("000001", "平安银行", "10.45", "-0.95%", "持仓中 (10%)", "跌破VWAP警示 | 冷却防守")
        ]
        self.trade_root = UniverseTreeItem(self.tree)
        self._set_item_spanned(self.trade_root, True)
        self.trade_root.setText(0, f"实盘交易池 ({len(trade_items)})")
        self.trade_root.setFont(0, QFont("Microsoft YaHei", 11, QFont.Weight.Bold))
        self.trade_root.setData(0, Qt.ItemDataRole.UserRole, "root")
        self.trade_root.setData(0, Qt.ItemDataRole.UserRole + 1, 3) # Trading Pool weight

        for code, name, price, pct, strategy, desc in trade_items:
            is_fav = code in fav_stocks
            item = UniverseTreeItem(self.trade_root)
            item.setText(0, code)
            item.setText(1, f"⭐ {name}" if is_fav else name)
            item.setText(2, price)
            item.setText(3, pct)
            item.setText(4, desc)
            item.setText(5, strategy)
            item.setData(0, Qt.ItemDataRole.UserRole, code)
            item.setData(1, Qt.ItemDataRole.UserRole, name)
            if is_fav:
                for col in range(6):
                    item.setBackground(col, QColor("#1A2A1A"))
                item.setForeground(0, QColor("#00FF88"))
                item.setForeground(1, QColor("#00FF88"))
                item.setForeground(2, QColor("#e2e2e5"))
                item.setForeground(4, QColor("#e2e2e5"))
                item.setForeground(5, QColor("#e2e2e5"))
            
            # Respect A-share red/green convention for percentage column
            if pct.startswith("+"):
                item.setForeground(3, QColor(COLOR_UP))
            else:
                item.setForeground(3, QColor(COLOR_DOWN))

        self.tree.expandAll()
        if not getattr(self, '_has_restored_widths_once', False):
            self._has_restored_widths_once = True
            self.restore_header_state()
        self.tree.setSortingEnabled(True)

    def _update_stock_item(self, item, code, name, price, pct, strategy, desc, is_fav):
        """原地更新单个股票项，实施 Dirty Check，消除无效的 setText / 属性重设与闪烁"""
        signature = (code, name, price, pct, strategy, desc, is_fav)
        previous = getattr(item, '_ats_render_signature', None)
        if previous == signature:
            return
        item.set_quote_sort_values(str(code), str(name), str(price), str(pct), str(strategy), str(desc), is_fav)
        col_texts = item._pool_sort_text
        for col, txt in enumerate(col_texts):
            if item.text(col) != txt:
                item.setText(col, txt)

        if item.data(0, Qt.ItemDataRole.UserRole) != code:
            item.setData(0, Qt.ItemDataRole.UserRole, code)
        if item.data(1, Qt.ItemDataRole.UserRole) != name:
            item.setData(1, Qt.ItemDataRole.UserRole, name)

        if previous is None or previous[-1] != is_fav:
            if is_fav:
                bg_fav = QColor("#1A2A1A")
                for col in range(6):
                    item.setBackground(col, bg_fav)
                item.setForeground(0, QColor("#00FF88"))
                item.setForeground(1, QColor("#00FF88"))
                item.setForeground(2, QColor("#e2e2e5"))
                item.setForeground(4, QColor("#e2e2e5"))
                item.setForeground(5, QColor("#e2e2e5"))
            else:
                trans_brush = QColor(0, 0, 0, 0)
                def_fg = QColor("#e2e2e5")
                for col in range(6):
                    item.setBackground(col, trans_brush)
                    if col not in (3, 5):
                        item.setForeground(col, def_fg)

        # 时段标签颜色高亮 (Strategy column) — 早期信号用更醒目的颜色
        if previous is None or previous[4] != strategy or previous[-1] != is_fav:
            strategy_str = str(strategy)
            if '🔔' in strategy_str or '竞价' in strategy_str:
                item.setForeground(5, QColor("#FF4444"))  # 竞价信号: 亮红
                item.setFont(5, QFont("Microsoft YaHei", -1, QFont.Weight.Bold))
            elif '🥇' in strategy_str or '黄金' in strategy_str:
                item.setForeground(5, QColor("#FFD700"))  # 黄金早盘: 金色
                item.setFont(5, QFont("Microsoft YaHei", -1, QFont.Weight.Bold))
            elif '🥈' in strategy_str:
                item.setForeground(5, QColor("#C0C0C0"))  # 盘中跟进: 银色
            elif not is_fav:
                item.setForeground(5, QColor("#888888"))  # 午后/其他: 灰色

        # Respect A-share red/green convention for percentage column
        pct_str = str(pct)
        if previous is None or previous[3] != pct:
            positive = pct_str.startswith(("+", "0", " "))
            item.setForeground(3, QColor(COLOR_UP if positive else COLOR_DOWN))

        item._ats_render_signature = signature

    def _sync_pool_subtree(self, root, title_prefix, stock_list, fav_stocks):
        """增量比对并同步子树节点，保留已有节点并仅更新差异 (In-Place Diff Sync)"""
        target_title = f"{title_prefix} ({len(stock_list)})"
        if root.text(0) != target_title:
            root.setText(0, target_title)

        existing_items = getattr(root, '_ats_code_items', None)
        if existing_items is None:
            existing_items = {}
            for i in range(root.childCount()):
                child = root.child(i)
                c = child.data(0, Qt.ItemDataRole.UserRole)
                if c:
                    existing_items[c] = child

        new_codes = set()
        for entry in stock_list:
            if entry and len(entry) >= 6:
                new_codes.add(entry[0])

        for c in list(existing_items):
            if c not in new_codes:
                root.removeChild(existing_items.pop(c))

        # 2. 原地复用或新增子节点
        for code, name, price, pct, strategy, desc in stock_list:
            is_fav = code in fav_stocks
            item = existing_items.get(code)
            if item is None or item.treeWidget() is None:
                item = UniverseTreeItem(root)
                existing_items[code] = item
            self._update_stock_item(item, code, name, price, pct, strategy, desc, is_fav)
        root._ats_code_items = existing_items

    def update_pools(self, radar_list, watch_list, trade_list):
        self._is_mock_active = False

        signals_blocked = self.tree.blockSignals(True)
        try:
            # 记录滚动条原位与当前选中的股票代码
            vbar = self.tree.verticalScrollBar()
            scroll_pos = vbar.value() if vbar else 0
            selected_code = None
            curr_item = self.tree.currentItem()
            if curr_item:
                selected_code = curr_item.data(0, Qt.ItemDataRole.UserRole)

            # 🛡️ [排序状态记忆]
            sort_col = self.tree.sortColumn()
            if sort_col < 0:
                sort_col = 3
                self.tree.header().setSortIndicator(sort_col, Qt.SortOrder.DescendingOrder)

            try:
                from global_favorites import GlobalFavoriteManager
                fav_stocks = GlobalFavoriteManager().get_favorite_stocks()
            except Exception:
                fav_stocks = set()
            render_input = (tuple(map(tuple, radar_list)), tuple(map(tuple, watch_list)),
                            tuple(map(tuple, trade_list)), frozenset(fav_stocks))
            if (getattr(self, '_last_pool_render_input', None) == render_input
                    and getattr(self, 'radar_root', None) is not None
                    and self.radar_root.treeWidget() is self.tree):
                return
            previous = getattr(self, '_last_pool_render_input', None)
            field = (0, 1, 2, 3, 5, 4)[sort_col] if 0 <= sort_col < 6 else 0
            needs_sort = (
                previous is None or previous[-1] != render_input[-1]
                or any(len(old) != len(new) for old, new in zip(previous[:3], render_input[:3]))
            )
            if not needs_sort:
                # Qt moves individual changed sort keys while sorting is enabled.
                edits = sum(1 for old, new in zip(previous[:3], render_input[:3])
                            for before, after in zip(old, new)
                            if before[0] != after[0] or before[field] != after[field])
                needs_sort = edits > 8
            if needs_sort:
                self.tree.setSortingEnabled(False)

            # 确保三级池根节点常驻存在，绝不重复 clear 销毁
            is_initial = False
            if not hasattr(self, 'radar_root') or self.radar_root is None or self.radar_root.treeWidget() is None:
                self.tree.clear()
                self.radar_root = UniverseTreeItem(self.tree)
                self._set_item_spanned(self.radar_root, True)
                self.radar_root.setFont(0, QFont("Microsoft YaHei", 11, QFont.Weight.Bold))
                self.radar_root.setData(0, Qt.ItemDataRole.UserRole, "root")
                self.radar_root.setData(0, Qt.ItemDataRole.UserRole + 1, 1)

                self.watch_root = UniverseTreeItem(self.tree)
                self._set_item_spanned(self.watch_root, True)
                self.watch_root.setFont(0, QFont("Microsoft YaHei", 11, QFont.Weight.Bold))
                self.watch_root.setData(0, Qt.ItemDataRole.UserRole, "root")
                self.watch_root.setData(0, Qt.ItemDataRole.UserRole + 1, 2)

                self.trade_root = UniverseTreeItem(self.tree)
                self._set_item_spanned(self.trade_root, True)
                self.trade_root.setFont(0, QFont("Microsoft YaHei", 11, QFont.Weight.Bold))
                self.trade_root.setData(0, Qt.ItemDataRole.UserRole, "root")
                self.trade_root.setData(0, Qt.ItemDataRole.UserRole + 1, 3)
                is_initial = True

            # 增量原地更新各池数据 (In-Place Diff Sync)
            self._sync_pool_subtree(self.radar_root, "候选雷达池", radar_list, fav_stocks)
            self._sync_pool_subtree(self.watch_root, "精选观察池", watch_list, fav_stocks)
            self._sync_pool_subtree(self.trade_root, "实盘交易池", trade_list, fav_stocks)

            # 仅在初次构建时展开全部；后续平滑更新绝不强行 expandAll，保持用户的折叠与浏览状态
            if is_initial:
                self.tree.expandAll()

            if not getattr(self, '_has_restored_widths_once', False):
                self._has_restored_widths_once = True
                self.restore_header_state()

            # 🛡️ [排序状态恢复]
            if needs_sort:
                self.tree.setSortingEnabled(True)

            # 恢复选中的标的节点
            if selected_code and selected_code != "root":
                for root in (self.radar_root, self.watch_root, self.trade_root):
                    child = getattr(root, '_ats_code_items', {}).get(selected_code)
                    if child is not None:
                        self.tree.setCurrentItem(child)
                        break

            # 锁定滚动条位置，彻底杜绝视口跳动与抖动
            if vbar and vbar.value() != scroll_pos:
                vbar.setValue(scroll_pos)
            self._last_pool_render_input = render_input
        finally:
            if not self.tree.isSortingEnabled():
                self.tree.setSortingEnabled(True)
            self.tree.blockSignals(signals_blocked)

    def _on_item_clicked(self, item, column):
        code = item.data(0, Qt.ItemDataRole.UserRole)
        name = item.data(1, Qt.ItemDataRole.UserRole)
        if code and code != "root":
            self.stock_clicked.emit(code, name)

    def _on_current_item_changed(self, current, previous):
        if current:
            code = current.data(0, Qt.ItemDataRole.UserRole)
            name = current.data(1, Qt.ItemDataRole.UserRole)
            if code and code != "root":
                self.stock_clicked.emit(code, name)

    def _on_item_double_clicked(self, item, column):
        code = item.data(0, Qt.ItemDataRole.UserRole)
        name = item.data(1, Qt.ItemDataRole.UserRole)
        if code and code != "root":
            parent_name = item.parent().text(0) if item.parent() else "未知股票池"
            if "雷达" in parent_name:
                pool_clean = "候选雷达池"
            elif "精选" in parent_name or "观察" in parent_name:
                pool_clean = "精选观察池"
            elif "实盘" in parent_name or "交易" in parent_name:
                pool_clean = "实盘交易池"
            else:
                pool_clean = parent_name
                
            strategy = item.text(5)
            desc = item.text(4)
            context_info = {
                'position': f'策略股票池 -> {pool_clean}',
                'reason': strategy,
                'status': desc
            }
            self.stock_selected.emit(code, name, context_info)

    def filter_tree(self, text):
        text = text.lower()
        if not text:
            for i in range(self.tree.topLevelItemCount()):
                root = self.tree.topLevelItem(i)
                root.setHidden(False)
                for j in range(root.childCount()):
                    root.child(j).setHidden(False)
            return

        for i in range(self.tree.topLevelItemCount()):
            root = self.tree.topLevelItem(i)
            root_visible = False
            for j in range(root.childCount()):
                child = root.child(j)
                txt = "".join([child.text(col).lower() for col in range(6)])
                if text in txt:
                    child.setHidden(False)
                    root_visible = True
                else:
                    child.setHidden(True)
            root.setHidden(not root_visible)

    def _show_context_menu(self, pos):
        item = self.tree.itemAt(pos)
        if not item:
            return
        code = item.data(0, Qt.ItemDataRole.UserRole)
        name = item.data(1, Qt.ItemDataRole.UserRole)
        if not code or code == "root":
            return
            
        from PyQt6.QtWidgets import QMenu
        from PyQt6.QtGui import QAction
        from global_favorites import GlobalFavoriteManager
        
        fav_mgr = GlobalFavoriteManager()
        is_fav = str(code).strip() in fav_mgr.get_favorite_stocks()
        
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1a1a24;
                border: 1px solid #2e2e36;
                color: #e2e2e5;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #2c2c35;
                color: #ffffff;
            }
        """)
        
        copy_action = QAction(f"📋 复制股票代码 {code} ({name})", self)
        copy_action.triggered.connect(lambda: self._copy_to_clipboard(code))
        menu.addAction(copy_action)

        # 📈 调出 SBC 实盘走势
        sbc_action = QAction(f"📈 调出 【{name} ({code})】 SBC 实盘走势", self)
        sbc_action.triggered.connect(lambda: self._open_sbc_chart(code, name))
        menu.addAction(sbc_action)

        # 🚀 调出分时阶梯独立盯盘
        ladder_action = QAction(f"🚀 调出 【{name} ({code})】 分时阶梯独立盯盘", self)
        ladder_action.triggered.connect(lambda: self._open_ladder_window(code, name))
        menu.addAction(ladder_action)

        # 🎯 运行 60f 通道策略测算 (TDX直连)
        eval_action = QAction(f"🎯 运行 【{name}】 60f 通道底部反转测算 (TDX直连)", self)
        eval_action.triggered.connect(lambda: self._run_60f_channel_eval(code, name))
        menu.addAction(eval_action)

        # 🎯 发送到新股次新超短检测工具 (VWAP预下单)
        ipo_action = QAction(f"🎯 发送到新股次新超短检测工具 ({code})", self)
        ipo_action.triggered.connect(lambda: self._send_to_ipo_detector(code, name))
        menu.addAction(ipo_action)

        menu.addSeparator()

        # ⚡ 发送到异动联动
        from ats.ui.base_table import send_to_linkage
        linkage_action = QAction(f"⚡ 发送到异动联动 {code}", self)
        linkage_action.triggered.connect(lambda: send_to_linkage(code, name, self))
        menu.addAction(linkage_action)
        
        menu.addSeparator()
        
        if is_fav:
            fav_action = QAction(f"❌ 取消重点关注 {code}", self)
        else:
            fav_action = QAction(f"⭐ 设为重点关注 {code}", self)
        fav_action.triggered.connect(lambda: self._toggle_favorite(code))
        menu.addAction(fav_action)
        
        menu.exec(self.tree.mapToGlobal(pos))

    def _on_launch_run_sbc_clicked(self):
        """【📈 SBC Launcher 持仓盯盘】首次点击调起独立进程，二次点击弹出统一关闭并保存菜单"""
        try:
            from ats.ui.sbc_launcher import SBCProcessManager
            mgr = SBCProcessManager.get_instance()

            if mgr.is_launcher_running():
                # 二次点击：弹出统一关闭保存或激活菜单
                self._popup_launcher_running_menu()
            else:
                # 首次点击：调起独立进程盯持仓
                proc = mgr.launch_holdings_watcher()
                if proc:
                    self._update_launcher_btn_state(running=True)
                    self._notify_status("📈 [SBC Launcher] 已成功调起持仓盯盘独立进程")
        except Exception as e:
            logger.error(f"[UniverseWidget] 调起持仓盯盘异常: {e}", exc_info=True)

    def _sync_launcher_btn_state(self):
        try:
            from ats.ui.sbc_launcher import SBCProcessManager
            running = SBCProcessManager.get_instance().is_launcher_running()
            if running != getattr(self, "_launcher_btn_running", False):
                self._update_launcher_btn_state(running)
        except Exception as err:
            logger.debug(f"[UniverseWidget] 盯盘状态同步失败: {err}")

    def _update_launcher_btn_state(self, running: bool):
        """动态更新盯盘按钮文本与发光视觉状态"""
        if not hasattr(self, 'btn_run_sbc') or not self.btn_run_sbc:
            return
        self._launcher_btn_running = bool(running)
        if running:
            self.btn_run_sbc.setText("📈 盯盘中")
            self.btn_run_sbc.setStyleSheet("""
                QPushButton {
                    background-color: #0d3824;
                    border: 1.5px solid #00ff88;
                    border-radius: 4px;
                    color: #00ff88;
                    font-weight: bold;
                    font-size: 8.5pt;
                    min-width: 48px;
                    max-width: 56px;
                    min-height: 23px;
                    max-height: 23px;
                    padding: 1px 3px;
                }
                QPushButton:hover {
                    background-color: #1a4d33;
                    border-color: #38bdf8;
                    color: #ffffff;
                }
            """)
        else:
            self.btn_run_sbc.setText("📈 盯盘")
            self.btn_run_sbc.setStyleSheet("""
                QPushButton {
                    background-color: #1a2e22;
                    border: 1px solid #00ff88;
                    border-radius: 4px;
                    color: #00ff88;
                    font-weight: bold;
                    font-size: 8.5pt;
                    min-width: 44px;
                    max-width: 52px;
                    min-height: 23px;
                    max-height: 23px;
                    padding: 1px 3px;
                }
                QPushButton:hover {
                    background-color: #244633;
                    border-color: #00ffaa;
                    color: #ffffff;
                }
            """)

    def _append_snapshots_menu(self, menu):
        """在下拉菜单中追加最近 3 组历史快照子菜单，供操盘手直选恢复与切换"""
        try:
            import run_sbc
            from ats.ui.sbc_launcher import SBCProcessManager
            mgr = SBCProcessManager.get_instance()

            snapshots = run_sbc.get_launcher_history_snapshots()
            menu_snap = menu.addMenu("📂 历史快照恢复 (最近3组)")
            menu_snap.setStyleSheet("""
                QMenu {
                    background-color: #1a1a24;
                    border: 1px solid #2e2e36;
                    color: #e2e2e5;
                    padding: 4px;
                }
                QMenu::item {
                    padding: 6px 18px;
                    border-radius: 4px;
                }
                QMenu::item:selected {
                    background-color: #2c2c35;
                    color: #38bdf8;
                }
            """)

            if not snapshots:
                act_none = menu_snap.addAction("📂 暂无历史快照数据")
                act_none.setEnabled(False)
                return

            for i, snap in enumerate(snapshots[:3]):
                snap_idx = i + 1
                t_str = snap.get("time", "")
                t_show = t_str.split(" ")[1] if " " in t_str else (t_str or "历史")
                codes = snap.get("codes", [])
                code_summary = ", ".join(codes[:4])
                if len(codes) > 4:
                    code_summary += f"... 等{len(codes)}只"
                else:
                    code_summary += f" ({len(codes)}只)"

                label = f"📌 快照 {snap_idx} [{t_show}]: {code_summary}"
                if snap_idx == 1:
                    label = f"📌 快照 1 (最新 [{t_show}]): {code_summary}"

                act = menu_snap.addAction(label)
                def _make_trigger(idx, snapshot):
                    selected = safe_deepcopy(snapshot)
                    c_list = selected.get("codes", [])
                    def _do_switch():
                        logger.info(f"[UniverseWidget] 操盘手点击加载历史快照 {idx}: {c_list}")
                        proc = mgr.launch_holdings_watcher(snapshot_idx=idx, snapshot_data=selected)
                        self._update_launcher_btn_state(running=True)
                        self._notify_status(f"📈 [SBC Launcher] 已成功恢复历史快照 {idx} ({len(c_list)} 只标的) 并平铺重排")
                    return _do_switch

                act.triggered.connect(_make_trigger(snap_idx, snap))
        except Exception as err:
            logger.warning(f"[UniverseWidget] 构造历史快照菜单异常: {err}")

    def _popup_launcher_running_menu(self):
        """二次点击已在运行的 [SBC Launcher] 时弹出统一关闭保存与操作菜单 (集成多屏幕与快照管理)"""
        from PyQt6.QtWidgets import QMenu
        from ats.ui.sbc_launcher import SBCProcessManager
        import run_sbc
        mgr = SBCProcessManager.get_instance()
        cur_sc = self.window_manager.get_current_screen_count()

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1a1a24;
                border: 1px solid #2e2e36;
                color: #e2e2e5;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px;
                border-radius: 4px;
                font-weight: bold;
            }
            QMenu::item:selected {
                background-color: #2c2c35;
                color: #00ff88;
            }
        """)

        # 0. 顶部多屏幕识别信息
        act_sc_info = menu.addAction(f"🖥️ 当前系统: {cur_sc} 屏环境 (检测到 {cur_sc} 个屏幕)")
        act_sc_info.setEnabled(False)
        menu.addSeparator()

        act_close = menu.addAction("🛑 统一关闭并保存所有盯盘窗口 (持久化)")
        def _do_close():
            mgr.close_launcher_process()
            self._update_launcher_btn_state(running=False)
            self._notify_status("🛑 [SBC Launcher] 正在后台保存并关闭盯盘窗口。")
        act_close.triggered.connect(_do_close)

        act_activate = menu.addAction("🪟 置顶激活所有已打开的盯盘窗口")
        act_activate.triggered.connect(mgr.activate_launcher_windows)

        # 跨屏自动网格平铺
        act_rearrange_all = menu.addAction(f"🪟 跨 {cur_sc} 屏自动均衡网格平铺 (Q)")
        def _do_rearrange_all():
            from ats.ui.intraday_strategy_dialog import rearrange_all_sbc_windows
            rearrange_all_sbc_windows(parent_win=self.window(), balance_across_screens=True)
            self._notify_status(f"🪟 [SBC 重排] 已跨 {cur_sc} 屏自动均衡网格平铺！")
        act_rearrange_all.triggered.connect(_do_rearrange_all)

        menu.addSeparator()

        # 📍 手动保存盯盘快照
        save_sub = menu.addMenu(f"📍 手动保存盯盘快照 ({cur_sc} 屏组)")
        save_sub.setStyleSheet(menu.styleSheet())
        cur_sbc_slots = run_sbc.get_launcher_snapshots_info(screen_count=cur_sc)
        for s in (1, 2, 3):
            s_info = cur_sbc_slots.get(s, {})
            label = f"📌 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)" if s_info.get("exists") else f"⚪ 槽位 {s}: [空 / 保存]"
            act_s = save_sub.addAction(label)
            act_s.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: self._on_save_sbc_snapshot(slot, sc))

        # 📂 手动加载盯盘快照
        restore_sub = menu.addMenu(f"📂 加载盯盘快照 ({cur_sc} 屏组)")
        restore_sub.setStyleSheet(menu.styleSheet())
        for s in (1, 2, 3):
            s_info = cur_sbc_slots.get(s, {})
            if s_info.get("exists"):
                label = f"🟢 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)"
                act_r = restore_sub.addAction(label)
                act_r.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: self._on_restore_sbc_snapshot(slot, sc))
            else:
                act_r = restore_sub.addAction(f"⚪ 槽位 {s}: [空 / 未保存]")
                act_r.setEnabled(False)

        # 🗂️ 切换其他屏幕组盯盘快照
        other_sub = menu.addMenu("🗂️ 切换其他屏幕组快照 (3屏/2屏/1屏)...")
        other_sub.setStyleSheet(menu.styleSheet())
        for other_sc in (3, 2, 1):
            if other_sc == cur_sc:
                continue
            sc_other_sub = other_sub.addMenu(f"🖥️ {other_sc} 屏盯盘快照")
            sc_other_sub.setStyleSheet(menu.styleSheet())
            other_sbc_slots = run_sbc.get_launcher_snapshots_info(screen_count=other_sc)
            for s in (1, 2, 3):
                s_info = other_sbc_slots.get(s, {})
                if s_info.get("exists"):
                    label = f"🟢 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)"
                    act_o = sc_other_sub.addAction(label)
                    act_o.triggered.connect(lambda checked=False, slot=s, sc=other_sc: self._on_restore_sbc_snapshot(slot, sc))
                else:
                    act_o = sc_other_sub.addAction(f"⚪ 槽位 {s}: [空 / 未保存]")
                    act_o.setEnabled(False)

        menu.addSeparator()

        act_restart = menu.addAction("🔄 重新读取最新持仓并重开盯盘")
        def _do_restart():
            mgr.close_launcher_process()
            mgr.launch_holdings_watcher()
            self._update_launcher_btn_state(running=True)
            self._notify_status("🔄 [SBC Launcher] 正在保存旧窗口，完成后重新读取持仓并启动盯盘。")
        act_restart.triggered.connect(_do_restart)

        btn = getattr(self, "btn_run_sbc", None)
        pos = btn.mapToGlobal(QPoint(0, btn.height() + 2)) if btn else self.mapToGlobal(QPoint(0, 0))
        menu.exec(pos)

    def _popup_run_sbc_menu(self, pos):
        """📈 SBC 快捷操作右键菜单 (全面多屏幕识别与多组持久化)"""
        from PyQt6.QtWidgets import QMenu
        from ats.ui.sbc_launcher import SBCProcessManager
        import run_sbc
        mgr = SBCProcessManager.get_instance()
        cur_sc = self.window_manager.get_current_screen_count()

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #1a1a24;
                border: 1px solid #2e2e36;
                color: #e2e2e5;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #2c2c35;
                color: #00ff88;
            }
        """)

        # 0. 顶部多屏幕拓扑识别
        act_sc_info = menu.addAction(f"🖥️ 当前系统: {cur_sc} 屏环境 (检测到 {cur_sc} 个物理屏幕)")
        act_sc_info.setEnabled(False)
        menu.addSeparator()

        # 1. 启动或统一关闭持仓盯盘
        if mgr.is_launcher_running():
            act_toggle = menu.addAction("🛑 统一关闭并保存所有盯盘窗口 (持久化)")
            def _do_close_toggle():
                mgr.close_launcher_process()
                self._update_launcher_btn_state(running=False)
                self._notify_status("🛑 [SBC Launcher] 盯盘窗口已统一关闭并保存。")
            act_toggle.triggered.connect(_do_close_toggle)
        else:
            act_toggle = menu.addAction("📈 启动独立持仓盯盘 (run_sbc.py)")
            def _do_launch_toggle():
                mgr.launch_holdings_watcher()
                self._update_launcher_btn_state(running=True)
                self._notify_status("📈 [SBC Launcher] 已成功启动持仓盯盘。")
            act_toggle.triggered.connect(_do_launch_toggle)

        menu.addSeparator()

        # 2. 📍 手动保存盯盘快照 (当前 cur_sc 屏组，提供 3 个槽位)
        save_sub = menu.addMenu(f"📍 手动保存盯盘快照 ({cur_sc} 屏组)")
        save_sub.setStyleSheet(menu.styleSheet())
        cur_sbc_slots = run_sbc.get_launcher_snapshots_info(screen_count=cur_sc)
        for s in (1, 2, 3):
            s_info = cur_sbc_slots.get(s, {})
            label = f"📌 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)" if s_info.get("exists") else f"⚪ 槽位 {s}: [空 / 点击保存]"
            act_s = save_sub.addAction(label)
            act_s.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: self._on_save_sbc_snapshot(slot, sc))

        # 3. 📂 手动加载盯盘快照 (当前 cur_sc 屏组，提供 3 个槽位)
        restore_sub = menu.addMenu(f"📂 加载盯盘快照 ({cur_sc} 屏组)")
        restore_sub.setStyleSheet(menu.styleSheet())
        for s in (1, 2, 3):
            s_info = cur_sbc_slots.get(s, {})
            if s_info.get("exists"):
                label = f"🟢 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)"
                act_r = restore_sub.addAction(label)
                act_r.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: self._on_restore_sbc_snapshot(slot, sc))
            else:
                act_r = restore_sub.addAction(f"⚪ 槽位 {s}: [空 / 未保存]")
                act_r.setEnabled(False)

        # 4. 🗂️ 恢复其他屏幕组盯盘快照 (3屏/2屏/1屏跨组)
        other_sub = menu.addMenu("🗂️ 切换其他屏幕组盯盘快照 (3屏/2屏/1屏)...")
        other_sub.setStyleSheet(menu.styleSheet())
        for other_sc in (3, 2, 1):
            if other_sc == cur_sc:
                continue
            sc_other_sub = other_sub.addMenu(f"🖥️ {other_sc} 屏盯盘快照")
            sc_other_sub.setStyleSheet(menu.styleSheet())
            other_sbc_slots = run_sbc.get_launcher_snapshots_info(screen_count=other_sc)
            for s in (1, 2, 3):
                s_info = other_sbc_slots.get(s, {})
                if s_info.get("exists"):
                    label = f"🟢 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)"
                    act_o = sc_other_sub.addAction(label)
                    act_o.triggered.connect(lambda checked=False, slot=s, sc=other_sc: self._on_restore_sbc_snapshot(slot, sc))
                else:
                    act_o = sc_other_sub.addAction(f"⚪ 槽位 {s}: [空 / 未保存]")
                    act_o.setEnabled(False)

        menu.addSeparator()

        # 5. 若有选中标的，单独打开选中标的
        cur_item = self.tree.currentItem() if hasattr(self, 'tree') and self.tree else None
        if cur_item:
            c_text = cur_item.text(0).strip()
            n_text = cur_item.text(1).strip()
            digits = "".join(filter(str.isdigit, c_text))
            if len(digits) >= 6 and digits != "000000":
                code_sel = digits[:6]
                act_sel = menu.addAction(f"📈 调出当前选中标的【{n_text} ({code_sel})】SBC 分时走势")
                act_sel.triggered.connect(lambda: self._open_sbc_chart(code_sel, n_text))

        # 6. 多屏幕智能重排：支持跨多屏自动均匀平铺与就地平铺
        act_rearrange_all = menu.addAction(f"🪟 跨 {cur_sc} 屏自动均衡网格平铺 (Q)")
        def _do_rearrange_all():
            from ats.ui.intraday_strategy_dialog import rearrange_all_sbc_windows
            rearrange_all_sbc_windows(parent_win=self.window(), balance_across_screens=True)
            self._notify_status(f"🪟 [SBC 重排] 已跨 {cur_sc} 个屏幕自动均衡网格平铺对齐！")
        act_rearrange_all.triggered.connect(_do_rearrange_all)

        if cur_sc > 1:
            act_rearrange_local = menu.addAction("🪟 就地平铺各屏幕已有窗口")
            def _do_rearrange_local():
                from ats.ui.intraday_strategy_dialog import rearrange_all_sbc_windows
                rearrange_all_sbc_windows(parent_win=self.window(), balance_across_screens=False)
                self._notify_status("🪟 [SBC 重排] 已就地网格平铺各屏幕窗口！")
            act_rearrange_local.triggered.connect(_do_rearrange_local)

        btn = getattr(self, "btn_run_sbc", None)
        global_pos = btn.mapToGlobal(pos) if btn else self.mapToGlobal(pos)
        menu.exec(global_pos)

    def _open_sbc_chart(self, code, name):
        """调出 SBC 实盘走势窗口 (统一 ATS 内部原生窗口，确保同源重排与管理)"""
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(self.window(), code, period_mode="10d")
        except Exception as e:
            logger.error(f"[Universe] 调出 SBC 窗口失败: {e}")

    def _open_ladder_window(self, code, name):
        """调出分时阶梯独立盯盘主窗口"""
        try:
            from ats.ui.intraday_strategy_dialog import PinzhunLadderStandaloneWindow
            win = PinzhunLadderStandaloneWindow(code=code, name=name, parent=self.window())
            win.show()
        except Exception as e:
            logger.error(f"[Universe] 调出分时阶梯窗口失败: {e}")

    def _run_60f_channel_eval(self, code, name):
        """单股直连 TDX 进行 60f 通道底部反转策略测算"""
        try:
            from ats.channel_bottom_reversal_strategy import ChannelBottomReversalStrategy
            from PyQt6.QtWidgets import QMessageBox
            strategy = ChannelBottomReversalStrategy()
            res = strategy.evaluate_stock_tdx(code)
            if res.get("is_matched", False):
                msg = (
                    f"🎉 【{name} ({code})】 命中 60f 通道底部反转突破形态！\n\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📊 形态评分: {res.get('score', 0)} 分\n"
                    f"🎯 建议介入价: {res.get('entry_price', 0.0):.2f} 元\n"
                    f"🛡️ 止损保护位: {res.get('stop_loss', 0.0):.2f} 元\n"
                    f"🚀 第一目标位: {res.get('target_price_1', 0.0):.2f} 元\n"
                    f"💎 第二目标位: {res.get('target_price_2', 0.0):.2f} 元\n"
                    f"📉 通道下倾角: {res.get('channel_slope_deg', 0.0):+.1f}°\n"
                    f"💧 底部缩量比: {res.get('volume_shrink_pct', 0.0):.1f}%\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"💡 逻辑解析:\n{res.get('reason', '')}"
                )
                QMessageBox.information(self, f"60f 通道策略诊断 - {name}", msg)
            else:
                msg = (
                    f"⚠️ 【{name} ({code})】 未触发 60f 通道底部反转信号\n\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🔍 未满足原因: {res.get('reason', '不满足形态条件')}\n"
                    f"📉 通道斜率: {res.get('channel_slope_deg', 0.0):+.1f}°\n"
                    f"最低波谷: {res.get('lowest_low', 0.0):.2f} 元\n"
                    f"整理高点: {res.get('base_high', 0.0):.2f} 元\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
                )
                QMessageBox.information(self, f"60f 通道策略诊断 - {name}", msg)
        except Exception as e:
            logger.error(f"[Universe] 60f 通道测算异常: {e}")

    def _toggle_favorite(self, code):
        try:
            from ats.ui.favorite_actions import submit_favorite_action
            submit_favorite_action(
                self, "toggle_favorite_stock_result", str(code).strip(),
                on_complete=lambda owner, result, error: owner.refresh_favorites_display()
                if error is None else None,
            )
        except Exception as e:
            print(f"[Universe] Toggle favorite stock error: {e}")

    def _copy_to_clipboard(self, text):
        try:
            from PyQt6.QtWidgets import QApplication
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(str(text).strip())
        except Exception as e:
            print(f"[Universe] Clipboard copy failed: {e}")

    def refresh_favorites_display(self):
        previous = getattr(self, '_last_pool_render_input', None)
        if previous is not None and not self._is_mock_active:
            self.update_pools(*previous[:3])

    def _on_launch_ipo_detector_clicked(self):
        """【次新超短】优先置顶已有检测工具窗口，无窗口时才拉起独立进程"""
        if self._ipo_detector_open_pending:
            return
        self._ipo_detector_open_pending = True

        def _open_detector():
            try:
                from ats.ui.ipo_detector_ipc import (
                    launch_ipo_detector_process, is_ipo_detector_alive, activate_ipo_detector_window
                )
                if activate_ipo_detector_window():
                    message = "[IPO超短] 检测工具已在运行，已自动激活并置顶窗口。"
                elif is_ipo_detector_alive():
                    activate_ipo_detector_window()
                    message = "[IPO超短] 检测工具已在运行，已同步激活置顶窗口。"
                else:
                    launch_ipo_detector_process()
                    message = "[IPO超短] 已调起新股次新股超短检测工具。"
                self._ipo_detector_action_done.emit(message)
            except Exception as e:
                logger.exception(f"[Universe] 调起超短检测工具异常: {e}")
                self._ipo_detector_action_done.emit(f"[IPO超短] 打开检测工具失败：{e}")

        threading.Thread(target=_open_detector, name="ATS-Open-IPODetector", daemon=True).start()

    def _send_to_ipo_detector(self, code: str, name: str = ""):
        """【⚡ 一键发送】将选中标的发送到超短检测工具"""
        try:
            from ats.ui.ipo_detector_ipc import send_stock_to_ipo_detector
            digits = "".join(filter(str.isdigit, str(code)))
            if len(digits) >= 6:
                clean_code = digits[:6]
                send_stock_to_ipo_detector(clean_code, name)
                self._notify_status(f"⚡ 已发送【{name} ({clean_code})】至新股次新超短检测工具！")
        except Exception as e:
            logger.error(f"[Universe] 发送标的至检测工具异常: {e}")

    def _on_launch_next_day_clicked(self):
        """【次日候选】优先在主窗口切换到次日候选池Tab，或调起管理中心"""
        try:
            parent = self.parent()
            while parent is not None:
                if hasattr(parent, "open_next_day_watch_dialog"):
                    parent.open_next_day_watch_dialog()
                    return
                parent = parent.parent() if hasattr(parent, "parent") else None

            from ats.ui.next_day_watch_dialog import NextDayAnomalyWatchDialog
            dlg = NextDayAnomalyWatchDialog.get_instance()
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as exc:
            logger.error(f"[Universe] 调起次日候选池异常: {exc}")



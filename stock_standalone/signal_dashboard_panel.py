# -*- coding: utf-8 -*-
"""
SignalDashboardPanel - 策略信号分类仪表盘
聚合实时信号，提供市场温度计、板块热力统计及分类过滤功能。
支持个股信号聚合、样式持久化与时间排序。
"""
from logger_utils import LoggerFactory

logger = LoggerFactory.getLogger(__name__)
from sys_utils import get_app_root
import sys
import re
import pandas as pd
from datetime import datetime
from typing import Dict, List, Any, Set
from collections import OrderedDict
import time

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTableWidget, 
    QTableWidgetItem, QHeaderView, QAbstractItemView, QTabWidget,
    QFrame, QPushButton, QApplication, QDialog, QTextEdit, QLineEdit,
    QProgressBar, QGridLayout, QComboBox, QMenu, QCheckBox
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer, QPoint, QByteArray, QModelIndex, QPropertyAnimation, QEasingCurve, QParallelAnimationGroup, QRect
import threading
import time
from PyQt6.QtGui import QColor, QFont, QBrush
from JohnsonUtil import commonTips as cct
try:
    from sector_focus_engine import get_focus_controller
except ImportError:
    get_focus_controller = lambda: None

from tk_gui_modules.window_mixin import WindowMixin
from tk_gui_modules.window_opacity import set_window_opacity_safe
from signal_bus import get_signal_bus, SignalBus, BusEvent
import os
import json
from bidding_racing_panel import SectorDetailDialog
from alert_manager import get_alert_manager
from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE

SETTINGS_SECTION = "signal_dashboard_persistence"

# [NEW] 模块级锁，防止 Panel 和 Dialog 同时写入同一个配置文件导致状态丢失
_CONFIG_FILE_LOCK = threading.RLock()
# ✅ 盘中交易引擎
def get_engine_controller():
    """获取全局引擎控制器单例 (已优化为顶层导入)"""
    return get_focus_controller()

class MarketAlertDetailDialog(QDialog, WindowMixin):
    """市场预警个股异动详情弹窗"""
    code_clicked = pyqtSignal(str, str) # 信号联动 (代码, 名称)
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📡 预警个股异动明细")
        self.setMinimumWidth(480)
        self._is_updating = False
        
        # ⭐ [FIX] 先设置 WindowFlags（防范句柄重建导致 load_window_position_qt 被重置破坏）
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.Tool)
        
        # 加载窗口位置与大小
        self.load_window_position_qt(self, "market_alert_detail_dialog", default_width=550, default_height=500)
        self.setStyleSheet("QDialog { background-color: #1a1e2b; color: #ffffff; }")
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)
        
        # [NEW] 顶部统计信息与标题
        top_layout = QHBoxLayout()
        header = QLabel("📡 异动详情 | 单击联动")
        header.setStyleSheet("color: #00FFCC; font-size: 13px; font-weight: bold;")
        top_layout.addWidget(header)
        
        self.stats_label = QLabel()
        self.stats_label.setStyleSheet("color: #ffffff; font-size: 12px; font-weight: bold;")
        top_layout.addStretch()
        top_layout.addWidget(self.stats_label)
        layout.addLayout(top_layout)
        
        # [MOD] 扩展列: 代码, 名称, 涨幅, 量比, DFF, DFF2, 理由
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["代码", "名称", "涨幅%", "量比", "DFF", "DFF2", "详情/理由"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setStyleSheet("""
            QTableWidget {
                background-color: #0d121f;
                color: #ffffff;
                gridline-color: #2a2d42;
                border: none;
            }
            QScrollBar:vertical {
                width: 6px;
                background: transparent;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(180, 180, 180, 100);
                min-height: 30px;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(220, 220, 220, 150);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
            QScrollBar:horizontal {
                height: 6px;
                background: transparent;
                margin: 0px;
            }
            QScrollBar::handle:horizontal {
                background: rgba(180, 180, 180, 100);
                min-width: 30px;
                border-radius: 3px;
            }
            QScrollBar::handle:horizontal:hover {
                background: rgba(220, 220, 220, 150);
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
                background: transparent;
            }
        """)
        
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        
        self._is_updating = True # 🛡️ [FIX] 启动初始保护，防止默认设置触发保存
        # [MOD] 极致精简布局：设置核心列宽 (极致紧凑版)
        self.table.setColumnWidth(0, 55)  # 代码
        self.table.setColumnWidth(1, 65)  # 名称
        self.table.setColumnWidth(2, 55)  # 涨幅
        self.table.setColumnWidth(3, 45)  # 量比
        self.table.setColumnWidth(4, 40)  # DFF
        self.table.setColumnWidth(5, 40)  # DFF2
        
        h.setStretchLastSection(True)
        # [NEW] 启用排序
        h.setSectionsClickable(True)
        self.table.setSortingEnabled(True)

        # [NEW] 持久化支持
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save_column_widths)
        h.sectionResized.connect(self._on_section_resized)
        
        self.table.itemClicked.connect(self._on_item_clicked)
        self.table.itemSelectionChanged.connect(self._on_selection_changed) # [NEW] 增加键盘上下键联动支持
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        layout.addWidget(self.table)
        self.setLayout(layout) # ⭐ [FIX] 显式绑定激活布局，确保 resize 事件在句柄销毁后依然物理传导
        
        # [NEW] 结束初始化保护延迟一点，确保 restoreState 完成后再放开 sectionResized 的保存
        QTimer.singleShot(500, lambda: setattr(self, '_is_updating', False))
        
    def _on_item_clicked(self, item):
        if item and not self._is_updating:
            row = item.row()
            self.code_clicked.emit(self.table.item(row, 0).text(), self.table.item(row, 1).text())

    def _on_selection_changed(self):
        """[GUI] 监听选择变动（支持键盘上下键联动）"""
        if self._is_updating: return
        items = self.table.selectedItems()
        if not items: return
        
        # [PERF] 仅在键盘或鼠标切换行时触发联动
        row = items[0].row()
        code_it = self.table.item(row, 0)
        name_it = self.table.item(row, 1)
        if code_it and name_it:
            code, name = code_it.text(), name_it.text()
            if code and code != "N/A":
                self.code_clicked.emit(code, name)

    def _show_context_menu(self, pos):
        """[GUI] 右键菜单：支持代码复制"""
        item = self.table.itemAt(pos)
        if not item: return
        row = item.row()
        code_item = self.table.item(row, 0)
        if not code_item: return
        code = code_item.text()
        
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #1a1c2c; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #2a2d42; }")
        
        copy_action = menu.addAction(f"📋 复制代码: {code}")
        copy_action.triggered.connect(lambda: QApplication.clipboard().setText(code))
        
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _on_section_resized(self, index, old_size, new_size):
        """[GUI] 监听列宽变动，触发延迟保存"""
        if not getattr(self, '_is_updating', False):
            self._save_timer.start(2000)

    def _save_column_widths(self):
        """[DATA] 聚合保存列宽状态 (使用 Hex 协议)"""
        try:
            # 1. 采集状态
            state = self.table.horizontalHeader().saveState().toHex().data().decode()
            
            config_file = WINDOW_CONFIG_FILE
            
            with _CONFIG_FILE_LOCK:
                data = {}
                if os.path.exists(config_file):
                    try:
                        with open(config_file, "r", encoding="utf-8") as f:
                            data = json.load(f)
                    except: pass
                
                # 写入状态
                data["market_alert_detail_header_v2"] = state
                
                # 原子写盘
                tmp = config_file + f".tmp_{id(self)}"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                
                os.replace(tmp, config_file)
                
            logger.debug(f"✅ [Dashboard] Market alert details columns saved.")
        except Exception as e:
            logger.error(f"❌ [Dashboard] Failed to save alert detail columns: {e}")

    def _restore_column_widths(self):
        """[DATA] 从磁盘恢复列宽状态"""
        try:
            config_file = WINDOW_CONFIG_FILE
            if not os.path.exists(config_file): return
            
            with _CONFIG_FILE_LOCK:
                with open(config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            
            # 优先尝试 v2 (Hex)
            state_hex = data.get("market_alert_detail_header_v2")
            if state_hex:
                ok = self.table.horizontalHeader().restoreState(QByteArray.fromHex(state_hex.encode()))
                logger.debug(f"📊 [Dashboard] Market alert details columns restored: {ok}")
                return

            # 兼容旧版 (widths dict)
            widths = data.get("market_alert_detail_cols", {})
            if widths:
                for col_idx_str, w in widths.items():
                    try:
                        idx = int(col_idx_str)
                        if idx < self.table.columnCount():
                            self.table.setColumnWidth(idx, w)
                    except: pass
        except Exception as e:
            logger.debug(f"⚠️ [Dashboard] Failed to restore alert detail columns: {e}")

    def keyPressEvent(self, event):
        """[GUI] 按下 ESC 键自动关闭窗口"""
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def update_data(self, codes, df_snapshot=None, details=None):
        """[GUI] 使用快照数据或预定义的 details 填充表格"""
        self._is_updating = True # 🔐 [LOCK] 开启更新锁，防止填表期间触发多余联动
        self.table.setSortingEnabled(False) # [PERF] 更新时关闭排序
        self.table.setRowCount(0)
        
        try:
            if not codes: 
                self.stats_label.setText("总计: 0 | 平均涨幅: 0.00%")
                return
            
            # 将 details 转为 dict 方便查找
            detail_map = {d['code']: d for d in (details or [])}
            
            self.table.setRowCount(len(codes))
            
            # 统计变量
            total_pct = 0.0
            valid_count = 0
            sector_counts = {} # {sector: count}
            
            for i, code in enumerate(codes):
                d_item = detail_map.get(code, {})
                name = d_item.get('name', '-')
                detail = str(d_item.get('sig_type', ''))
                pct = 0.0
                vol_ratio = 1.0
                dff = 0.0
                dff2 = 0.0
                
                # [MOD] 注入实时行情快照数据 (包含 DFF/DFF2)
                if df_snapshot is not None and code in df_snapshot.index:
                    row = df_snapshot.loc[code]
                    if name == "-": name = str(row.get('name', '-'))
                    pct = row.get('percent', 0.0)
                    vol_ratio = row.get('volume_ratio', 1.0)
                    dff = row.get('dff', 0.0)
                    dff2 = row.get('dff2', 0.0)
                    
                    # [NEW] 板块分布统计
                    raw_cats = str(row.get('category', ''))
                    if raw_cats:
                        cats = [c.strip() for c in raw_cats.replace("；", ";").replace("+", ";").split(";") if c.strip()]
                        for ca in cats:
                            if not self._is_generic_concept(ca):
                                sector_counts[ca] = sector_counts.get(ca, 0) + 1
                    
                    total_pct += pct
                    valid_count += 1
                    
                    if not detail: detail = str(row.get('signal', ''))
                    
                self._fast_set_item(i, 0, code)
                self._fast_set_item(i, 1, name)
                # 数值列使用 NumericTableWidgetItem 以支持排序
                self._fast_set_item(i, 2, f"{pct:+.2f}%", color="#ff4444" if pct > 0 else "#44ff44", is_numeric=True)
                self._fast_set_item(i, 3, f"{vol_ratio:.2f}", is_numeric=True)
                self._fast_set_item(i, 4, f"{dff:+.2f}", is_numeric=True)
                self._fast_set_item(i, 5, f"{dff2:+.2f}", is_numeric=True)
                self._fast_set_item(i, 6, detail)

            # [MOD] 使用极高饱和度颜色 (Neon Style) 提高清晰度
            avg_pct = total_pct / valid_count if valid_count > 0 else 0.0
            avg_color = "#00FF00" if avg_pct >= 0 else "#FF3333" 
            
            # 统计文本构建 (使用高对比度 HTML)
            stats_html = (
                f"<font color='#FFFFFF'>总计:</font> <font color='#FFFF00'>{len(codes)}</font> "
                f"<font color='#666666'>|</font> "
                f"<font color='#FFFFFF'>平均涨幅:</font> <font color='{avg_color}'>{avg_pct:+.2f}%</font>"
            )
            
            # 提取并排序板块分布
            sorted_sectors = sorted(sector_counts.items(), key=lambda x: x[1], reverse=True)
            
            if sorted_sectors:
                # 领头板块使用青色高亮，计数用黄色
                top_3 = [f"<font color='#00FFFF'>{s}</font>(<font color='#FFFF00'>{c}</font>)" for s, c in sorted_sectors[:3]]
                stats_html += f" <font color='#666666'>|</font> <font color='#FFFFFF'>核心板块:</font> " + " ".join(top_3)
                
            self.stats_label.setText(stats_html)
        except Exception as e:
            logger.error(f"❌ [Dashboard] MarketAlertDetailDialog update failed: {e}")
        finally:
            self.table.setSortingEnabled(True) # [PERF] 恢复排序
            self._is_updating = False # 🔓 [UNLOCK] 数据填充完毕，解锁联动

    def _is_generic_concept(self, name):
        """[UTIL] 过滤泛概念 (接入系统统一板块黑名单库)"""
        try:
            from stock_logic_utils import is_generic_concept
            return is_generic_concept(name)
        except ImportError:
            generics = [
                "其它", "融资融券", "深股通", "沪股通", "预盈预增", "昨日涨停", 
                "昨日大涨", "昨日首板", "破净股", "转融券标的", "富时罗素概念股",
                "标普道琼斯纳指", "MSCI中国", "央企改革", "地方国企改革", "低价股"
            ]
            return any(g in str(name) for g in generics)

    def _fast_set_item(self, r, c, text, color=None, is_numeric=False):
        if is_numeric:
            it = NumericTableWidgetItem(text)
        else:
            it = QTableWidgetItem(text)
            
        if color: it.setForeground(QBrush(QColor(color)))
        it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(r, c, it)

    def closeEvent(self, event):
        """[GUI] 关闭时持久化所有状态"""
        # 保存窗口位置与大小
        self.save_window_position_qt_visual(self, "market_alert_detail_dialog")
        # 强制保存当前列宽
        self._save_column_widths()
        event.accept()

    def hideEvent(self, event):
        """[GUI] 隐藏时也保存位置 (应对 Tool 模式)"""
        self.save_window_position_qt_visual(self, "market_alert_detail_dialog")
        super().hideEvent(event)

    def showEvent(self, event):
        """[GUI] 展现时安全恢复列宽与大小，防范 C++ 构造期 access violation"""
        super().showEvent(event)
        if self.layout():
            self.layout().activate() # ⭐ [FIX] 强制触发布局重算，确保加载完位置后视图尺寸同步填充
        if not getattr(self, '_columns_restored', False):
            self._restore_column_widths()
            self._columns_restored = True

    def resizeEvent(self, event):
        """[GUI] 强力重写 resizeEvent，保证窗口放大缩小时，内部布局和表格大小 100% 物理同步，不留多余空白底框"""
        super().resizeEvent(event)
        if self.layout():
            self.layout().setGeometry(self.rect())


class VolumeDetailsDialog(QDialog, WindowMixin):
    """持久化的放量详情弹窗"""
    code_clicked = pyqtSignal(str, str) # 信号联动 (代码, 名称)
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True) # ⭐ [NEW] 关闭即物理销毁，不残留后台
        self.setWindowTitle("🔥 今日异动放量个股 (Top 200)")
        self.setMinimumWidth(380)
        self._is_updating = False # 更新标志
        
        # 1. 加载持久化置顶参数
        self.stays_on_top = self._load_stays_on_top()
        
        # ⭐ [FIX] 先设置 WindowFlags（防范句柄重建导致 load_window_position_qt 被重置破坏）
        flags = self.windowFlags() | Qt.WindowType.Tool
        if self.stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        
        # 加载窗口位置与大小
        self.load_window_position_qt(self, "volume_details_dialog", default_width=450, default_height=600)
        self._is_updating = True # 开启初始化保护
        self.setStyleSheet("QDialog { background-color: #1a1e2b; color: #ffffff; }")
        
        # 窗口内置布局 (超窄边框配置)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)
        
        # 头部说明 (精简版)
        header_frame = QFrame()
        header_lay = QHBoxLayout(header_frame)
        header_lay.setContentsMargins(0, 0, 0, 0)
        
        header = QLabel("🔥 异动放量 | 双击行联动")
        header.setStyleSheet("color: #ffa500; font-size: 12px; padding-left: 5px; font-weight: bold;")
        header_lay.addWidget(header)
        
        header_lay.addStretch()
        
        # 置顶选择
        self.chk_on_top = QCheckBox("置顶")
        self.chk_on_top.setStyleSheet("""
            QCheckBox { color: #ffa500; font-size: 9pt; font-weight: bold; }
            QCheckBox::indicator { width: 12px; height: 12px; }
        """)
        self.chk_on_top.setChecked(self.stays_on_top)
        self.chk_on_top.stateChanged.connect(self._on_stays_on_top_toggled)
        header_lay.addWidget(self.chk_on_top)
        header_lay.addSpacing(10)
        
        self.btn_dna_audit_vol = QPushButton("🧬 DNA审计")
        self.btn_dna_audit_vol.setFixedWidth(85)
        self.btn_dna_audit_vol.setStyleSheet("""
            QPushButton { background: #333; color: #fff; border: 1px solid #555; border-radius: 3px; font-size: 8pt; font-weight: bold; height: 20px; }
            QPushButton:hover { background: #444; border-color: #00ff88; }
        """)
        self.btn_dna_audit_vol.clicked.connect(self._run_dna_audit_selected)
        header_lay.addWidget(self.btn_dna_audit_vol)
        
        layout.addWidget(header_frame)
        
        # 表格展示
        import JohnsonUtil.commonTips as cct
        cols = cct.vol_up_details_col
        self.table = QTableWidget(0, len(cols))
        self.table.setHorizontalHeaderLabels(cols)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(26) # 行高微调 (适应 13px 文字)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicatorShown(True)
        
        h_header = self.table.horizontalHeader()
        h_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch) # ⭐ [MOD] 设为 Stretch 模式，让四列随窗口拉伸一体化自动等宽放大缩小，保持完美视觉一致性
        h_header.setFixedHeight(28) # 表头高度微调
        h_header.sortIndicatorChanged.connect(lambda: self.table.scrollToTop())
        self.table.setStyleSheet("""
            QTableWidget {
                background-color: #0d121f;
                color: #ffffff;
                gridline-color: #2a2d42;
                border: none;
            }
            QHeaderView {
                background-color: #1a1c2c;
                border: none;
            }
            QHeaderView::section {
                background-color: #1a1c2c;
                color: #888;
                padding: 4px;
                border: 0.5px solid #2a2d42;
                font-weight: bold;
            }
            QTableWidget::item:selected {
                background-color: #2a2d42;
                color: #00ff88;
            }
            QScrollBar:vertical {
                width: 6px;
                background: transparent;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(180, 180, 180, 100);
                min-height: 30px;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(220, 220, 220, 150);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
            QScrollBar:horizontal {
                height: 6px;
                background: transparent;
                margin: 0px;
            }
            QScrollBar::handle:horizontal {
                background: rgba(180, 180, 180, 100);
                min-width: 30px;
                border-radius: 3px;
            }
            QScrollBar::handle:horizontal:hover {
                background: rgba(220, 220, 220, 150);
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
                background: transparent;
            }
        """)
        
        self.table.itemClicked.connect(self._on_item_clicked)
        self.table.itemDoubleClicked.connect(self._on_item_clicked)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.table)
        self.setLayout(layout) # ⭐ [FIX] 显式绑定激活布局，确保 resize 事件在句柄销毁后依然物理传导
        
        # 结束初始化保护
        QTimer.singleShot(200, lambda: setattr(self, '_is_updating', False))

    def _on_section_resized(self, index, old_size, new_size):
        """[GUI] 监听列宽变动，触发延迟保存"""
        if not getattr(self, '_is_updating', False):
            self._save_timer.start(2000)

    def _save_column_widths(self):
        """[DATA] 聚合保存列宽状态"""
        try:
            state = self.table.horizontalHeader().saveState().toHex().data().decode()
            config_file = WINDOW_CONFIG_FILE
            
            with _CONFIG_FILE_LOCK:
                data = {}
                if os.path.exists(config_file):
                    try:
                        with open(config_file, "r", encoding="utf-8") as f:
                            data = json.load(f)
                    except: pass
                
                data["volume_details_header_v1"] = state
                
                tmp = config_file + f".tmp_vol_{id(self)}"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, config_file)
            logger.debug(f"✅ [Dashboard] Volume details columns saved.")
        except Exception as e:
            logger.error(f"❌ [Dashboard] Failed to save volume detail columns: {e}")

    def _restore_column_widths(self):
        """[DATA] 从磁盘恢复列宽状态"""
        try:
            config_file = WINDOW_CONFIG_FILE
            if not os.path.exists(config_file): return
            
            with _CONFIG_FILE_LOCK:
                with open(config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            
            state_hex = data.get("volume_details_header_v1")
            if state_hex:
                self.table.horizontalHeader().restoreState(QByteArray.fromHex(state_hex.encode()))
        except Exception as e:
            logger.debug(f"⚠️ [Dashboard] Failed to restore volume detail columns: {e}")
        
    def _on_item_clicked(self, item):
        if item:
            row = item.row()
            code = self.table.item(row, 0).text()
            name = self.table.item(row, 1).text()
            self.code_clicked.emit(code, name)
            
    def _on_selection_changed(self):
        """处理键盘上下键选择变化"""
        if self._is_updating: return
        items = self.table.selectedItems()
        if items:
            # 取得选中行的 Item
            row = items[0].row()
            code_item = self.table.item(row, 0)
            name_item = self.table.item(row, 1)
            if code_item and name_item:
                self.code_clicked.emit(code_item.text(), name_item.text())
            
    def update_data(self, details_list: List[dict]):
        """刷新数据内容"""
        self._is_updating = True
        self.table.setSortingEnabled(False) # 写入数据时关闭排序避免错位
        self.table.setRowCount(0)
        
        try:
            if not details_list: 
                return
            
            import JohnsonUtil.commonTips as cct
            cols = cct.vol_up_details_col
            self.table.setColumnCount(len(cols))
            self.table.setHorizontalHeaderLabels(cols)
            
            self.table.setRowCount(len(details_list))
            for i, item in enumerate(details_list):
                for col_idx, col_name in enumerate(cols):
                    # 根据列名匹配 item 中的键名
                    val_key = col_name
                    if col_name == "代码": val_key = "code"
                    elif col_name == "名称": val_key = "name"
                    elif col_name == "涨幅%": val_key = "change"
                    elif col_name == "量比": val_key = "ratio"
                    else: val_key = col_name.lower()
                    
                    val = item.get(val_key, "")
                    
                    if val_key == "code":
                        code_str = str(val)
                        c_item = QTableWidgetItem(code_str)
                        c_item.setForeground(QBrush(QColor("#00ff00" if code_str.startswith(('60', '00')) else "#00bfff")))
                        c_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        self.table.setItem(i, col_idx, c_item)
                    elif val_key == "name":
                        n_item = QTableWidgetItem(str(val))
                        n_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        self.table.setItem(i, col_idx, n_item)
                    elif val_key == "change":
                        change_val = float(val) if val is not None else 0.0
                        ch_item = NumericTableWidgetItem(change_val)
                        ch_item.setText(f"{change_val:+.2f}%")
                        ch_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        if change_val > 0: ch_item.setForeground(QBrush(QColor("#ff4444")))
                        elif change_val < 0: ch_item.setForeground(QBrush(QColor("#44ff44")))
                        self.table.setItem(i, col_idx, ch_item)
                    elif val_key == "ratio":
                        ratio_val = float(val) if val is not None else 0.0
                        r_item = NumericTableWidgetItem(ratio_val)
                        r_item.setText(f"{ratio_val:.2f}")
                        r_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        r_item.setForeground(QBrush(QColor("#ffff00")))
                        self.table.setItem(i, col_idx, r_item)
                    elif val_key == "流速状态":
                        status_str = str(val)
                        cell_item = QTableWidgetItem(status_str)
                        cell_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        # 为流速状态应用定制化的颜色与加粗字体，突出实时盘中资金流速
                        if "突发" in status_str:
                            cell_item.setForeground(QBrush(QColor("#ff4444")))  # 亮红色
                            cell_item.setFont(QFont("Arial", 9, QFont.Weight.Bold))
                        elif "优先" in status_str:
                            cell_item.setForeground(QBrush(QColor("#00ffff")))  # 亮青色
                            cell_item.setFont(QFont("Arial", 9, QFont.Weight.Bold))
                        elif "持续" in status_str:
                            cell_item.setForeground(QBrush(QColor("#ffff00")))  # 明黄色
                            cell_item.setFont(QFont("Arial", 9, QFont.Weight.Bold))
                        self.table.setItem(i, col_idx, cell_item)
                    else:
                        # 其它定制数值列 (如 dff, dff2, dff3)
                        try:
                            num_val = float(val) if val is not None else 0.0
                            cell_item = NumericTableWidgetItem(num_val)
                            cell_item.setText(f"{num_val:+.2f}")
                            cell_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                            if num_val > 0: cell_item.setForeground(QBrush(QColor("#ff4444")))
                            elif num_val < 0: cell_item.setForeground(QBrush(QColor("#44ff44")))
                        except Exception:
                            cell_item = QTableWidgetItem(str(val))
                            cell_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        self.table.setItem(i, col_idx, cell_item)
        finally:
            self.table.setSortingEnabled(True)
            self.table.horizontalHeader().setSortIndicatorShown(True) # 恢复自适应排序
            self._is_updating = False

    def _run_dna_audit_selected(self):
        """🚀 [DNA-BATCH] 极限审计：针对异动放量列表"""
        items = []
        for r in range(self.table.rowCount()):
            c_it = self.table.item(r, 0)
            n_it = self.table.item(r, 1)
            if c_it and n_it:
                items.append((c_it.text(), n_it.text()))
        
        if not items: return
        
        # 确定候选名单
        sel_rows = sorted(list(set(i.row() for i in self.table.selectedItems())))
        target_items = []
        
        if len(sel_rows) > 1:
            # 锁定多选
            for r in sel_rows[:50]:
                target_items.append((self.table.item(r, 0).text(), self.table.item(r, 1).text()))
        elif len(sel_rows) == 1:
            # 向下 20
            start = sel_rows[0]
            for r in range(start, min(start + 20, self.table.rowCount())):
                target_items.append((self.table.item(r, 0).text(), self.table.item(r, 1).text()))
        else:
            # 默认前 20
            for r in range(min(20, self.table.rowCount())):
                target_items.append((self.table.item(r, 0).text(), self.table.item(r, 1).text()))
        
        code_to_name = {c: n for c, n in target_items if c and c != "N/A"}
        if code_to_name:
            main_app = getattr(self.parent(), 'parent_app', None)
            if not main_app: main_app = getattr(self.window(), 'parent_app', None)
            
            if main_app and hasattr(main_app, '_run_dna_audit_batch'):
                if hasattr(main_app, 'tk_dispatch_queue'):
                    # 🚀 [THREAD-SAFE] 通过 Tk 调度队列执行
                    _cn = dict(code_to_name)
                    main_app.tk_dispatch_queue.put(lambda: main_app._run_dna_audit_batch(_cn))
                else:
                    main_app._run_dna_audit_batch(code_to_name)
            else:
                logger.info("📍 [VolumeDetailsDialog] Main monitor app DNA audit not available. Falling back to local Qt DNA Audit...")
                try:
                    from PyQt6.QtWidgets import QMessageBox
                    from PyQt6.QtCore import Qt
                    from backtest_feature_auditor import audit_multiple_codes
                    from ats.ui.multi_period_dialog import QtDnaAuditReportWindow
                    
                    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                    QApplication.processEvents()
                    
                    _period_data = None
                    try:
                        p = self.parent() or self.window()
                        while p:
                            for attr in ('_last_flat_df', 'last_result_df', 'flat_df', 'result_df', 'df_all', 'current_df', 'top_now'):
                                df_cand = getattr(p, attr, None)
                                if df_cand is not None and not df_cand.empty:
                                    _period_data = df_cand
                                    break
                            if _period_data is not None:
                                break
                            p = p.parent() if hasattr(p, 'parent') and callable(p.parent) else None
                    except Exception:
                        pass

                    summaries = audit_multiple_codes(
                        list(code_to_name.keys()),
                        end_date=None,
                        code_to_name=code_to_name,
                        progress_callback=None,
                        resample='d',
                        period_data=_period_data
                    )
                    
                    if summaries:
                        # 挂载到 self 实例上，防止被 GC 释放窗口
                        self._dna_audit_win = QtDnaAuditReportWindow(summaries, parent=self, end_date=None, resample='d')
                        self._dna_audit_win.show()
                    else:
                        QMessageBox.warning(self, "DNA 审计", "没有找到符合审计要求的个股数据。")
                except Exception as ex:
                    logger.error(f"Failed to run local DNA audit from VolumeDetailsDialog: {ex}", exc_info=True)
                    QMessageBox.critical(self, "错误", f"调起 DNA 报告窗口失败: {ex}")
                finally:
                    QApplication.restoreOverrideCursor()

    def link_stock(self, code, name=None):
        """DNA 审计列表点击个股时，回传以触发联动"""
        self.code_clicked.emit(code, name or "")

    def _load_stays_on_top(self) -> bool:
        """从 window_config.json 加载置顶状态 (优先从 volume_details_dialog 中提取)"""
        try:
            if os.path.exists(WINDOW_CONFIG_FILE):
                with _CONFIG_FILE_LOCK:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        dialog_config = data.get("volume_details_dialog", {})
                        if "stays_on_top" in dialog_config:
                            return dialog_config["stays_on_top"]
                        return data.get("volume_details_stays_on_top", False) # 兼容历史扁平配置
        except Exception as e:
            logger.error(f"Failed to load volume_details stays_on_top config: {e}")
        return False

    def _save_window_states(self) -> None:
        """合并保存窗口位置、大小以及置顶状态至 window_config.json (无防抖，确保关闭时完整落盘)"""
        try:
            scale = self._get_dpi_scale_factor()
            geom = self.geometry()
            width = int(geom.width() / scale)
            height = int(geom.height() / scale)
            
            pos = {
                "x": int(geom.x() / scale),
                "y": int(geom.y() / scale),
                "width": width,
                "height": height,
                "stays_on_top": self.stays_on_top
            }
            
            with _CONFIG_FILE_LOCK:
                data = {}
                if os.path.exists(WINDOW_CONFIG_FILE):
                    try:
                        with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                            data = json.load(f)
                    except:
                        pass
                
                data["volume_details_dialog"] = pos
                
                # 兼容 header 列宽保存
                if hasattr(self, 'table'):
                    header_state = self.table.horizontalHeader().saveState().toHex().data().decode()
                    data["volume_details_header_v1"] = header_state
                
                # 清除可能残留的历史扁平键名，统一收紧至字典中
                data.pop("volume_details_stays_on_top", None)
                
                tmp = WINDOW_CONFIG_FILE + f".tmp_vol_states_{id(self)}"
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                os.replace(tmp, WINDOW_CONFIG_FILE)
            logger.info("📌 [VolumeDetailsDialog] Window position, size, and stays_on_top saved together successfully.")
        except Exception as e:
            logger.error(f"Failed to save volume_details window states: {e}")

    def _on_stays_on_top_toggled(self, state):
        self.stays_on_top = self.chk_on_top.isChecked()
        
        # 动态无缝切换置顶标志（0 闪屏 0 重建句柄）
        try:
            from ats.ui.styles import set_seamless_stay_on_top
            set_seamless_stay_on_top(self, self.stays_on_top)
        except Exception:
            flags = self.windowFlags()
            if self.stays_on_top:
                flags |= Qt.WindowType.WindowStaysOnTopHint
            else:
                flags &= ~Qt.WindowType.WindowStaysOnTopHint
            self.setWindowFlags(flags)
            self.show()
        logger.info(f"📌 [VolumeDetailsDialog stays-on-top] Changed to: {self.stays_on_top}")


    def closeEvent(self, event):
        """关闭事件时保存位置与置顶状态"""
        self._save_window_states()
        event.accept()

    def hideEvent(self, event):
        """隐藏事件时保存位置与置顶状态"""
        self._save_window_states()
        super().hideEvent(event)

    def showEvent(self, event):
        """[GUI] 展现时安全恢复大小，防范 C++ 构造期 access violation"""
        super().showEvent(event)
        if self.layout():
            self.layout().activate() # ⭐ [FIX] 强制触发布局重算，确保加载完位置后视图尺寸同步填充

    def resizeEvent(self, event):
        """[GUI] 强力重写 resizeEvent，保证窗口放大缩小时，内部布局和表格大小 100% 物理同步，不留多余空白底框"""
        super().resizeEvent(event)
        if self.layout():
            self.layout().setGeometry(self.rect())



# 定义信号分类
CATEGORY_MAP = {
    "跟单信号": ["跟单", "FOLLOW", "enter_queue", "WATCHING", "VALIDATED", "就绪", "入场", "BREAKOUT_STAR", "起跳新星", "low_open_pinbar", "rising_structure", "Pinbar", "结构改善", "赛马", "重点", "终极确认", "优胜", "候选者", "BUY2", "黄金坑"],
    "突破加速": ["BREAKOUT_STAR", "Fast-Track", "momentum", "breakout", "strong_auction_open", "master_momentum", "high_sideways_break", "突破", "SBC-Breakout", "🚀强势结构", "🔥趋势加速", "跟单"],
    "买入机会": ["BREAKOUT_STAR", "ma60反转启动", "BUY", "bottom_signal", "instant_pullback", "open_is_low", "low_open_high_walk", "open_is_low_volume", "nlow_is_low_volume", "low_open_breakout", "bear_trap_reversal", "early_momentum_buy", "BUY2", "黄金坑"],
    "卖点预警": ["SELL", "EXIT", "top_signal", "high_drop", "bull_trap_exit", "momentum_failure", "风险", "警告", "卖出", "止损", "平仓"],
    "结构破位": ["SBC-Breakdown", "Breakdown", "断头铡刀", "严重破位", "跌破MA10", "跌破MA5", "结构派发", "破位", "momentum_failure", "⚠️结构破位"],
    "V型反转": ["v_shape", "v_shape_signal", "V_SHAPE", "V反", "V型反转", "V-Shape", "BUY2", "黄金坑"],
    "其它信号": []
}

# 信号类型中文化与聚合映射
SIGNAL_TYPE_MAP = {
    "ALL": "全部信号",
    "Fast-Track": "极速跟单",
    "MOMENTUM": "强势动能",
    "SBC-Breakout": "结构突破",
    "SBC-Breakdown": "结构破位",
    "BREAKOUT_STAR": "起跳新星",
    "PATTERN": "形态异动",
    "ALERT": "预警信号",
    "v_reversal": "V型反转"
}

SIGNAL_TYPE_KEYWORDS = {
    "Fast-Track": ["Fast-Track", "跟单", "Pinbar", "结构改善", "起跳新星", "赛马", "终极确认", "优胜"],
    "MOMENTUM": ["MOMENTUM", "超级动能", "动能", "加速"],
    "SBC-Breakout": ["SBC-Breakout", "突破", "强势结构", "趋势加速", "突破"],
    "SBC-Breakdown": ["SBC-Breakdown", "破位", "结构破位", "跌破", "风险", "破位"],
    "BREAKOUT_STAR": ["BREAKOUT_STAR", "起跳新星"],
    "PATTERN": ["PATTERN", "形态", "信号"],
    "v_reversal": ["v_shape", "v_shape_signal", "V_SHAPE", "V反", "V型反转", "V-Shape"],
}

class NumericTableWidgetItem(QTableWidgetItem):
    """支持数值排序的表格项 [FIXED] 支持 setText 实时同步数值"""
    def __init__(self, value):
        super().__init__(str(value))
        self.update_value(value)

    def update_value(self, value):
        """解析并更新用于排序的内部数值"""
        if isinstance(value, (int, float)):
            self._value = float(value)
        else:
            # 🚀 [UPGRADE] 智能数值提取：剥离百分比、正负号以支持整体排序
            try:
                clean_val = str(value).replace('%', '').replace('+', '').strip()
                if not clean_val or clean_val == '-':
                    self._value = -999999.0
                else:
                    self._value = float(clean_val)
            except (ValueError, TypeError):
                self._value = value

    def setText(self, text):
        """同步更新内部数值，解决复用 Item 时的排序滞后问题"""
        super().setText(text)
        self.update_value(text)

    def __lt__(self, other):
        if isinstance(other, NumericTableWidgetItem):
            try:
                return self._value < other._value
            except (TypeError, ValueError):
                return super().__lt__(other)
        return super().__lt__(other)

class SignalDetailDialog(QDialog):
    """信号详情弹出框"""
    def __init__(self, code, name, pattern, detail, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"信号详情 - {code} {name}")
        self.setMinimumSize(500, 300)
        layout = QVBoxLayout(self)
        
        info_label = QLabel(f"<b>股票:</b> {code} {name} | <b>信号:</b> {pattern}")
        info_label.setStyleSheet("font-size: 11pt;")
        layout.addWidget(info_label)
        
        detail_edit = QTextEdit()
        detail_edit.setPlainText(detail)
        detail_edit.setReadOnly(True)
        detail_edit.setStyleSheet("background-color: #1a1c2c; color: #ffffff; font-family: 'Consolas'; font-size: 11pt;")
        layout.addWidget(detail_edit)
        
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        close_btn.setFixedHeight(35)
        layout.addWidget(close_btn)

class SignalDashboardPanel(QWidget, WindowMixin):
    """
    策略信号分类仪表盘
    """
    code_clicked = pyqtSignal(str, str)
    sig_bus_event = pyqtSignal(object)
    sig_heartbeat = pyqtSignal(object) # [NEW] 专门用于心跳与统计更新的信号
    sig_show_banner = pyqtSignal(str)  # [NEW] 专门用于置顶滚动预警的信号
    sig_manual_run_done = pyqtSignal(bool, str) # [NEW] 用于后台重算完成后的主线程回调
    sig_engine_data_fetched = pyqtSignal(str, list) # [NEW] 用于异步拉取引擎数据成功的主线程回调信号
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📊 策略信号仪表盘")
        self._last_window_title = "📊 策略信号仪表盘"
        self.setMinimumSize(400, 300)
        
        # 数据缓存
        # --- 1. 数据结构初始化 ---
        self._all_events: List[BusEvent] = []
        self._hub_alerts = [] # [NEW] 聚合预警池
        self._history_write_lock = threading.Lock() # 🛡️ [LOCK] 预警历史专属文件写盘锁，防 Windows 并发重入
        self._last_saved_hash = None # [NEW] 记录上一次成功写盘的内容哈希，用于物理拦截无变动的无效写盘
        self._alert_save_timer = QTimer(self) # [NEW] 预警历史专属防抖节流定时器
        self._alert_save_timer.setSingleShot(True)
        self._alert_save_timer.timeout.connect(self._save_alert_history)
        self.parent_app = None # [NEW] 用于跨框架(Tk/Qt)引用数据 (如 self.parent_app.df_all)
        self._alert_detail_dialog = None # [NEW] 详情对话框
        self._banner_timer = QTimer(self)
        self._banner_timer.setSingleShot(True)
        self._banner_timer.timeout.connect(lambda: self.alert_banner.setVisible(False))
        
        # [THREAD-SAFETY] 显式指定 QueuedConnection 确保滚动横幅及语音提示必定在 GUI 线程内消费
        self.sig_show_banner.connect(self._show_alert_banner, Qt.ConnectionType.QueuedConnection)
        
        self._stock_stats: Dict[str, Dict] = {} 
        self._sector_heat: Dict[str, int] = {}  
        self._market_stats = {"up": 0, "down": 0, "flat": 0, "vol_up": 0, "vol_down": 0, "vol_details": []}
        self._signal_type_counts = {k: 0 for k in SIGNAL_TYPE_MAP.keys()}
        self._signal_type_counts["ALL"] = 0
        self._stats_counters = {"follow": 0, "breakout": 0, "risk": 0, "breakdown": 0, "bull": 0, "bear": 0, "other": 0}
        self._is_updating_ui = False
        self._table_update_buffer: List[BusEvent] = [] # [NEW] UI 更新缓冲
        self._pending_row_flashes = {}
        self._row_flash_timer = QTimer(self)
        self._row_flash_timer.setSingleShot(True)
        self._row_flash_timer.timeout.connect(self._reset_row_flashes)
        self._data_lock = threading.Lock() # ⭐ [NEW] 线程锁保护共享数据
        self._state_lock = threading.Lock()
        self._event_state: Dict[tuple, BusEvent] = {}
        self._accept_events = True
        self._dirty_keys: Set[tuple] = set()
        self._state_timestamps: Dict[tuple, float] = OrderedDict()
        self._state_ttl_seconds = 600
        self._max_render_per_frame = 32
        self._pending_visible_sort = None
        self._visible_sort_timer = QTimer(self)
        self._visible_sort_timer.setSingleShot(True)
        self._visible_sort_timer.timeout.connect(self._flush_visible_sort)
        self._type_filter_timer = QTimer(self)
        self._type_filter_timer.setSingleShot(True)
        self._type_filter_timer.timeout.connect(self._refresh_type_filter_items)
        self._last_type_filter_counts = None
        
        # [NEW] 集中化事件消费定时器：交易期 100ms 批量拉取消费；非交易/低功耗/隐藏态自动降频
        self._event_consume_timer = QTimer(self)
        self._event_consume_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._event_consume_timer.setInterval(100)
        self._event_consume_timer.timeout.connect(self._consume_incoming_events)
        self._event_consume_timer.start()

        self._dashboard_refresh_running = False
        self._dashboard_refresh_pending = False
        self._dashboard_refresh_state = None
        self._dashboard_refresh_timer = QTimer(self)
        self._dashboard_refresh_timer.setSingleShot(True)
        self._dashboard_refresh_timer.timeout.connect(self._process_all_tables_refresh_chunk)
        self._ui_state_restore_jobs = []
        self._ui_state_restore_index = 0
        self._ui_state_restore_count = 0
        self._ui_state_restore_payload = None
        self._ui_state_restore_timer = QTimer(self)
        self._ui_state_restore_timer.setSingleShot(True)
        self._ui_state_restore_timer.timeout.connect(self._restore_ui_state_chunk)

        self._row_cache = {} # {table_obj: {code: table_item_at_col2}} 用于 O(1) 查找现有行
        
        # [NEW] 极速渲染所需常量与预分配对象
        self._ROLE_TEXT    = Qt.ItemDataRole.UserRole + 100
        self._ROLE_COLOR   = Qt.ItemDataRole.UserRole + 101
        self._ROLE_BOLD    = Qt.ItemDataRole.UserRole + 102
        self._ROLE_DATA    = Qt.ItemDataRole.UserRole + 103
        self._ROLE_BG      = Qt.ItemDataRole.UserRole + 104
        self._ROLE_NUMERIC = Qt.ItemDataRole.UserRole + 105
        self._ROLE_SEARCH_BLOB = Qt.ItemDataRole.UserRole + 106
        
        self._font_normal = QFont()
        self._font_normal.setBold(False)
        self._font_bold = QFont()
        self._font_bold.setBold(True)
        
        _ALL_COLOR_KEYS = [
            "#ff4444", "#44ff44", "#ffffff", "#FFD700", "#00ffff",
            "#ffff00", "#ff4500", "#FF4500", "#00ff88", "#00ff00",
            "#00bfff", "#888888", "#ffaa00", "#ff0000", "#4B0082", "#ff00ff"
        ]
        self._BRUSH_PRESET = {k: QBrush(QColor(k)) for k in _ALL_COLOR_KEYS}
        self._BRUSH_PRESET["transparent"] = QBrush(QColor(0, 0, 0, 0))
        self._BRUSH_PRESET["gold_bg"] = QBrush(QColor(100, 80, 0, 100))
        self._BRUSH_PRESET["alert_bg"] = QBrush(QColor("#4B0082"))
        self._BRUSH_PRESET["highlight_bg"] = QBrush(QColor(255, 127, 80, 50))
        
        # [NEW] 排序防抖定时器
        self._sort_timer = QTimer(self)
        self._sort_timer.setSingleShot(True)
        self._sort_timer.setInterval(100)
        self._sort_timer.timeout.connect(self._trigger_sorted_refresh)
        
        # [NEW] 决策引擎相关
        self._decision_queue_data: List[dict] = []
        self._sector_focus_data: List[dict] = []
        self._engine_ctrl = None
        
        # Initialize favorites version-tracking and start polling loop
        try:
            from global_favorites import GlobalFavoriteManager
            self._last_favorites_version = GlobalFavoriteManager().version
        except Exception:
            self._last_favorites_version = 0

        self._favorites_poll_timer = QTimer(self)
        self._favorites_poll_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        self._favorites_poll_timer.setInterval(15000)
        self._favorites_poll_timer.timeout.connect(self._poll_favorites_loop)
        self._favorites_poll_timer.start()
        
        # --- 2. 组件与窗口初始化 ---
        self._vol_dialog = VolumeDetailsDialog(None)
        # [MOD] 不与信号面板绑定生命周期 (parent为None)，但保持代码点击联动
        self._vol_dialog.code_clicked.connect(self._on_vol_code_clicked)
        self.stays_on_top = self._load_stays_on_top()
        flags = Qt.WindowType.Window
        if self.stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        
        # [PERF] 列宽持久化防抖 Timer：避免 sectionResized 每次触发磁盘 IO
        self._save_ui_timer = QTimer(self)
        self._save_ui_timer.setSingleShot(True)
        self._save_ui_timer.setInterval(800)  # 800ms 防抖，拖拽完成后安全写盘
        self._save_ui_timer.timeout.connect(self._save_ui_state)
        # ⭐ [KEY FIX] 初始化期间屏蔽所有 sectionResized 触发的保存，防止默认列宽覆写持久化配置
        self._is_initializing = True
        # ⭐ [KEY FIX] 标记列宽是否已完成首次恢复，防止 showEvent 二次恢复
        self._columns_restored = False

        # --- 3. UI 渲染 (依赖上述数据结构) ---
        self._init_ui()
        self.load_window_position_qt(self, "signal_dashboard_panel", default_width=1100, default_height=750)
        
        # [NEW] 恢复历史预警信息
        self._load_alert_history()
        
        # ⭐ [KEY FIX] 不在 __init__ 中恢复列宽！
        # restoreState 在窗口 show() 之前调用时，Qt 窗口尺寸为 0，导致恢复失败
        # 改为在 showEvent 中延迟恢复（见 showEvent 方法）
        
        # --- 4. 总线连接 ---
        self._setup_bus_connection()
        # ⭐ [FIX] 显式指定 QueuedConnection，确保跨线程信号在 GUI 线程处理
        self.sig_bus_event.connect(self._safe_process_event, Qt.ConnectionType.QueuedConnection)
        self.sig_heartbeat.connect(self._on_heartbeat_received_gui, Qt.ConnectionType.QueuedConnection)
        self.sig_manual_run_done.connect(self._on_manual_run_done, Qt.ConnectionType.QueuedConnection)
        self.sig_engine_data_fetched.connect(self._on_engine_data_fetched, Qt.ConnectionType.QueuedConnection)
        
        # [NEW] 核心渲染调度器：彻底解决心跳堆积引发的“无限刷新”与卡死（交易时段 500ms，standby 5s，低功耗 60s）
        self._render_scheduler = QTimer(self)
        self._render_scheduler.setTimerType(Qt.TimerType.VeryCoarseTimer)
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            _init_rs_ms = int(_pmb_ms(500, 5000, 60000))
        except Exception:
            _init_rs_ms = 500 if (cct.get_trade_date_status() and cct.get_work_time()) else 5000
        self._render_scheduler.setInterval(_init_rs_ms)
        self._render_scheduler.timeout.connect(self._on_render_timer_timeout)
        self._render_scheduler.start()
        self._engine_dirty = False
        self._stats_dirty = False

        # [FIX] 移除冗余的 2000ms _stats_timer：统计栏已完全由 _on_heartbeat_received_gui (_stats_dirty) 与 tabs.currentChanged 事件驱动
        
        self._batch_timer = QTimer(self)
        self._batch_timer.setSingleShot(True)
        self._batch_timer.timeout.connect(self._process_batch_signals)

        # [FIX] 废弃原有的定时器机制，改为监听 MonitorTK 发出的心跳信号触发 _update_engine_views
        # 这确保了 UI 刷新能够 100% 对齐数据聚合周期，避免无数据更新时的空转或脏检查开销
        logger.info(f"🚀 SignalDashboard 决策引擎同步已启动，变更为心跳驱动模式")
        
        # [MOD] 状态栏 UI 布局优化：废除轮播模式，改为固定/滚动综合展示
        self._carousel_idx = 0
        self._carousel_messages = []
        
        # 监听 Tab 切换，实现“tab当前点击查看的视图的统计信息”实时更新
        self.tabs.currentChanged.connect(self._update_stats_display)

        # ⭐ [NEW] 统一将主仪表盘内部的所有水平和垂直滚动条调整为极窄样式，消除厚重感
        self.setStyleSheet("""
            SignalDashboardPanel {
                background-color: #0d121f;
                color: #e2e8f0;
            }
            QScrollBar:vertical {
                width: 6px;
                background: transparent;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(180, 180, 180, 100);
                min-height: 30px;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(220, 220, 220, 150);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
            QScrollBar:horizontal {
                height: 6px;
                background: transparent;
                margin: 0px;
            }
            QScrollBar::handle:horizontal {
                background: rgba(180, 180, 180, 100);
                min-width: 30px;
                border-radius: 3px;
            }
            QScrollBar::handle:horizontal:hover {
                background: rgba(220, 220, 220, 150);
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
                background: transparent;
            }
        """)

        # ⭐ [NEW] 在 setStyleSheet 之后设置深色 QPalette 与 autoFillBackground，杜绝磁吸弹出或系统繁忙时先闪白屏
        pal = self.palette()
        pal.setColor(pal.ColorRole.Window, QColor("#0d121f"))
        pal.setColor(pal.ColorRole.Base, QColor("#0d121f"))
        pal.setColor(pal.ColorRole.WindowText, QColor("#e2e8f0"))
        pal.setColor(pal.ColorRole.Text, QColor("#e2e8f0"))
        self.setPalette(pal)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAutoFillBackground(True)

        # 3. 磁吸与隐藏状态初始化
        self.anchor_edge = None
        self.is_hidden_state = False
        self.normal_geometry = None
        self.hover_ticks = 0
        self.leave_ticks = 0
        self._in_snap_action = False
        self.anim_group = None
        self._is_dragging = False
        self._last_show_time = 0.0
        self._has_hovered_since_show = False
        
        # 悬停与离开监控定时器（仅在贴边、非隐藏且非置顶时由 showEvent / magnetic_dock 启动，避免 __init__ 空转 10Hz）
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._check_hover)
        
        # 拖拽结束防抖定时器
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(350)
        self.snap_timer.timeout.connect(self._detect_and_snap)

        # 统一磁吸把手与分组协调器（按显示器边框自动分组，支持 F 整理 / Q 整组显隐）
        from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title="信号面板",
            accent_color="#38bdf8",
            margin=35,
            allow_bottom=True,
            min_width=420,
            min_height=260,
            on_after_show=lambda was_hidden: (
                QTimer.singleShot(0, self._on_render_timer_timeout) if was_hidden else None
            ),
        )
        from ats.ui.styles import load_config_node

        pos = load_config_node("signal_dashboard_panel", {}, config_path=WINDOW_CONFIG_FILE)
        if isinstance(pos, dict) and not self.stays_on_top:
            self.anchor_edge = pos.get("anchor_edge")
            if self._magnetic_dock.get_anchor_edge() is not None:
                self.normal_geometry = self.geometry()
                self._magnetic_dock.prepare_restored_dock(bool(pos.get("is_hidden_state", False)))

    def stop(self):
        """停止所有计时器 and 订阅，释放资源"""
        with self._state_lock:
            self._accept_events = False
        if hasattr(self, '_dashboard_refresh_timer') and self._dashboard_refresh_timer:
            self._dashboard_refresh_timer.stop()
        if hasattr(self, '_ui_state_restore_timer') and self._ui_state_restore_timer:
            self._ui_state_restore_timer.stop()
        self._dashboard_refresh_pending = False
        if self._dashboard_refresh_running:
            state = self._dashboard_refresh_state or {}
            for name, table in self.tables.items():
                try:
                    table.blockSignals(False)
                    table.setUpdatesEnabled(True)
                    if state.get('active_sortings', {}).get(name, False):
                        table.setSortingEnabled(True)
                except RuntimeError:
                    pass
            self._dashboard_refresh_state = None
            self._dashboard_refresh_running = False
        self._visible_sort_timer.stop()
        self._type_filter_timer.stop()
        self._pending_visible_sort = None
        if hasattr(self, '_favorites_poll_timer') and self._favorites_poll_timer:
            self._favorites_poll_timer.stop()

        try:
            if hasattr(self, '_alert_save_timer') and self._alert_save_timer:
                self._alert_save_timer.stop()
            # [RAM-PERSIST] 退出阶段，强制立即同步将内存预警落盘到 SSD 物理固态硬盘，保障持久化数据安全
            logger.info("💾 [Dashboard] Exit detected, flushing alert history to SSD...")
            self._save_alert_history(force_ssd=True)
        except Exception as stop_save_err:
            logger.error(f"❌ [Dashboard] Failed to save alert history during stop: {stop_save_err}")

        try:
            if hasattr(self, '_stats_timer') and self._stats_timer: 
                self._stats_timer.stop()
        except Exception: pass
        
        try:
            if hasattr(self, '_batch_timer') and self._batch_timer: 
                self._batch_timer.stop()
        except Exception: pass

        try:
            if hasattr(self, '_search_timer') and self._search_timer: 
                self._search_timer.stop()
        except Exception: pass

        try:
            if hasattr(self, '_event_consume_timer') and self._event_consume_timer:
                self._event_consume_timer.stop()
        except Exception: pass

        try:
            if hasattr(self, '_render_scheduler') and self._render_scheduler:
                self._render_scheduler.stop()
        except Exception: pass
        
        try:
            bus = get_signal_bus()
            if bus:
                bus.unsubscribe(SignalBus.EVENT_PATTERN, self._on_signal_received)
                bus.unsubscribe(SignalBus.EVENT_ALERT, self._on_signal_received)
                bus.unsubscribe(SignalBus.EVENT_RISK, self._on_signal_received)
                bus.unsubscribe(SignalBus.EVENT_HEARTBEAT, self._on_heartbeat_received)
                bus.unsubscribe(SignalBus.EVENT_STRATEGIC_TREND, self._on_signal_received)
                bus.unsubscribe(SignalBus.EVENT_MARKET_ALERT, self._on_signal_received)
        except Exception: pass
        
        if hasattr(self, '_table_update_buffer'):
            self._table_update_buffer.clear()
        with self._state_lock:
            self._event_state.clear()
            self._state_timestamps.clear()
            self._dirty_keys.clear()
        self._row_flash_timer.stop()
        self._pending_row_flashes.clear()
        
    def showEvent(self, event):
        """⭐ [KEY FIX] 窗口显示回调：同步磁吸状态 + 首次显示后延迟恢复表格列宽与布局"""
        super().showEvent(event)
        import time
        self._last_show_time = time.time()
        self._has_hovered_since_show = False
        self.leave_ticks = 0
        self.hover_ticks = 0
        dock = getattr(self, '_magnetic_dock', None)
        in_move_guard = (
            getattr(self, '_dock_restoring_from_handle', False)
            or (dock is not None and time.monotonic() < float(getattr(dock, '_move_guard_until', 0.0) or 0.0))
        )
        if not in_move_guard:
            self._in_snap_action = False

        if hasattr(self, 'hover_timer') and self.hover_timer:
            group_pinned = bool(dock is not None and getattr(dock, 'group_pinned_open', False))
            if getattr(self, 'stays_on_top', False) or group_pinned:
                if self.hover_timer.isActive():
                    self.hover_timer.stop()
            elif getattr(self, 'anchor_edge', None) and not self.hover_timer.isActive():
                self.hover_timer.start(100)

        if getattr(self, 'stays_on_top', False) or bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint):
            self._apply_stay_on_top(bool(getattr(self, 'stays_on_top', False)))

        if not getattr(self, '_columns_restored', False):
            self._columns_restored = True
            # 延迟一个事件循环，确保 Qt 窗口与表格完成布局尺寸计算后恢复列宽
            QTimer.singleShot(50, self._restore_ui_state)

    def closeEvent(self, event):
        if hasattr(self, '_save_ui_timer') and self._save_ui_timer:
            self._save_ui_timer.stop()
        self._is_closing = True
        
        self.hover_timer.stop()
        self.snap_timer.stop()
        if hasattr(self, '_magnetic_dock') and self._magnetic_dock:
            self._magnetic_dock.on_window_closed()
        
        if hasattr(self, 'unified_ledger_tab') and self.unified_ledger_tab is not None:
            try:
                self.unified_ledger_tab.save_layout_state(sync=False)
            except Exception:
                pass
        self._save_window_states(is_open=False)
        self._save_ui_state()
        self.stop()
        event.accept()

    def hideEvent(self, event):
        if hasattr(self, 'unified_ledger_tab') and self.unified_ledger_tab is not None:
            try:
                self.unified_ledger_tab.save_layout_state(sync=False)
            except Exception:
                pass
        if getattr(self, "_dock_hiding_to_handle", False):
            super().hideEvent(event)
            return
        if hasattr(self, "hover_timer") and self.hover_timer is not None and self.hover_timer.isActive():
            self.hover_timer.stop()
        if hasattr(self, "snap_timer") and self.snap_timer is not None and self.snap_timer.isActive():
            self.snap_timer.stop()
        self._save_window_states(is_open=False)
        self._save_ui_state()
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.WindowStateChange and (self.isMaximized() or self.isFullScreen()):
            if hasattr(self, "snap_timer") and self.snap_timer is not None:
                self.snap_timer.stop()
            if hasattr(self, "hover_timer") and self.hover_timer is not None:
                self.hover_timer.stop()
        if event.type() == event.Type.ActivationChange:
            if self.isActiveWindow() and self.is_hidden_state:
                self.show_normal_position()

    def moveEvent(self, event):
        super().moveEvent(event)
        if getattr(self, "stays_on_top", False):
            if hasattr(self, "snap_timer") and self.snap_timer is not None:
                try:
                    self.snap_timer.stop()
                except Exception:
                    pass
            self.anchor_edge = None
            self.normal_geometry = None
            return
        if not hasattr(self, "snap_timer") or self.snap_timer is None:
            return
        if (
            self.is_hidden_state
            or self.isMaximized()
            or self.isFullScreen()
            or getattr(self, "_in_snap_action", False)
        ):
            self.snap_timer.stop()
            return
        if self.isVisible():
            self._is_dragging = True
            self.snap_timer.start(350)

    def _load_stays_on_top(self) -> bool:
        """从 window_config.json 加载信号面板置顶状态"""
        try:
            if os.path.exists(WINDOW_CONFIG_FILE):
                with _CONFIG_FILE_LOCK:
                    with open(WINDOW_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                panel_cfg = data.get("signal_dashboard_panel", {})
                if isinstance(panel_cfg, dict) and "stays_on_top" in panel_cfg:
                    return bool(panel_cfg["stays_on_top"])
        except Exception as e:
            logger.error(f"[SignalDashboardPanel] Failed to load stays_on_top config: {e}")
        return False

    def _sync_on_top_checkbox_style(self):
        if not hasattr(self, "chk_on_top") or self.chk_on_top is None:
            return
        if getattr(self, "stays_on_top", False):
            self.chk_on_top.setStyleSheet(
                "QCheckBox { color: #ffd700; font-weight: bold; font-size: 8.5pt; } "
                "QCheckBox:hover { color: #fff; }"
            )
        else:
            self.chk_on_top.setStyleSheet(
                "QCheckBox { color: #aaa; font-weight: bold; font-size: 8.5pt; } "
                "QCheckBox:hover { color: #fff; }"
            )

    def _apply_stay_on_top(self, on_top: bool):
        is_top = bool(on_top)
        setattr(self, "stays_on_top", is_top)
        setattr(self, "_is_stay_on_top", is_top)
        if self.isVisible():
            try:
                from ats.ui.styles import set_seamless_stay_on_top
                if set_seamless_stay_on_top(self, is_top):
                    return
            except Exception:
                pass
        flags = self.windowFlags()
        if is_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        was_visible = self.isVisible()
        self.setWindowFlags(flags)
        if was_visible:
            self.show()

    def _toggle_stay_on_top(self):
        """切换信号面板置顶状态（支持快捷键 T 与复选框同步）"""
        if hasattr(self, "chk_on_top") and self.chk_on_top is not None:
            self.chk_on_top.toggle()
        else:
            self._on_stays_on_top_toggled(not getattr(self, "stays_on_top", False))

    def _on_stays_on_top_toggled(self, checked: bool = False):
        self.stays_on_top = (
            self.chk_on_top.isChecked()
            if hasattr(self, "chk_on_top") and self.chk_on_top is not None
            else bool(checked)
        )
        if self.stays_on_top:
            if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                self._magnetic_dock.on_stays_on_top_changed(True)
            elif getattr(self, "is_hidden_state", False):
                self.show_normal_position()
            self.is_hidden_state = False
            self.anchor_edge = None
            self.normal_geometry = None
            if hasattr(self, "snap_timer") and self.snap_timer is not None:
                self.snap_timer.stop()
            if hasattr(self, "hover_timer") and self.hover_timer is not None:
                self.hover_timer.stop()
            self.hover_ticks = 0
            self.leave_ticks = 0
            set_window_opacity_safe(self, 1.0)
        else:
            if hasattr(self, "hover_timer") and self.hover_timer is not None and not self.hover_timer.isActive():
                self.hover_timer.start(100)

        self._sync_on_top_checkbox_style()
        self._apply_stay_on_top(self.stays_on_top)
        self._save_window_states()
        if hasattr(self, "status_label") and self.status_label is not None:
            self.status_label.setText(
                "📌 信号面板已置顶 (按 T 取消)" if self.stays_on_top else "📌 信号面板已取消置顶 (按 T 置顶 | F 磁吸分组整理 | Q 整组展开 / 收回把手)"
            )
        logger.info(f"📌 [SignalDashboardPanel stays-on-top] Changed to: {self.stays_on_top}")

    def keyPressEvent(self, event):
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_T and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            try:
                from ats.ui.styles import is_editing_text
                editing = is_editing_text(self)
            except Exception:
                editing = bool(hasattr(self, "search_input") and self.search_input.hasFocus())
            if not editing:
                self._toggle_stay_on_top()
                event.accept()
                return
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            if self._magnetic_dock.handle_key_press(event):
                return
        if key == Qt.Key.Key_Escape and getattr(self, "anchor_edge", None) and not getattr(self, "stays_on_top", False):
            self.hide_to_edge()
            event.accept()
            return
        super().keyPressEvent(event)

    def _save_window_states(self, is_open=None) -> None:
        try:
            scale = self._get_dpi_scale_factor()
            # 如果处于隐藏状态，我们保存 normal_geometry，否则保存当前 geometry
            geom = self.normal_geometry if (self.is_hidden_state and self.normal_geometry) else self.geometry()
            width = max(130, int(geom.width() / scale))
            height = max(150, int(geom.height() / scale))
            x = int(geom.x() / scale)
            y = int(geom.y() / scale)
            
            if is_open is None:
                is_open = bool(self.isVisible() or getattr(self, "is_hidden_state", False))
                
            config_file = WINDOW_CONFIG_FILE
            with _CONFIG_FILE_LOCK:
                data = {}
                if os.path.exists(config_file):
                    try:
                        with open(config_file, "r", encoding="utf-8") as f:
                            data = json.load(f)
                    except:
                        pass
                
                key = "signal_dashboard_panel"
                data[key] = {
                    "x": x,
                    "y": y,
                    "width": width,
                    "height": height,
                    "anchor_edge": self.anchor_edge,
                    "is_hidden_state": self.is_hidden_state,
                    "is_open": is_open,
                    "stays_on_top": bool(getattr(self, "stays_on_top", False)),
                }
                
                tmp = config_file + f".tmp_sig_states_{id(self)}"
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                os.replace(tmp, config_file)
        except Exception as e:
            logger.error(f"[SignalDashboardPanel] Error saving window states: {e}")

    def start_slide_animation(self, target_rect, target_opacity, duration=250, is_snap_feedback=False):
        """
        统一的滑动与透明度动画控制器，提供流畅的 QQ 窗口滑动和呼吸反馈效果
        """
        if hasattr(self, 'anim_group') and self.anim_group is not None:
            try:
                if self.anim_group.state() == QParallelAnimationGroup.State.Running:
                    self.anim_group.stop()
            except Exception:
                pass
                
        self.anim_group = QParallelAnimationGroup(self)
        
        # 1. 窗口位置大小动画 (Geometry)
        self.geom_anim = QPropertyAnimation(self, b"geometry")
        self.geom_anim.setDuration(duration)
        self.geom_anim.setStartValue(self.geometry())
        self.geom_anim.setEndValue(target_rect)
        if is_snap_feedback:
            self.geom_anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        else:
            self.geom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            
        # 2. 窗口不透明度动画 (Opacity)
        self.opacity_anim = QPropertyAnimation(self, b"windowOpacity")
        self.opacity_anim.setDuration(duration)
        self.opacity_anim.setStartValue(self.windowOpacity())
        self.opacity_anim.setEndValue(target_opacity)
        if is_snap_feedback:
            self.opacity_anim.setKeyValueAt(0.5, 0.4)
        self.opacity_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        
        self.anim_group.addAnimation(self.geom_anim)
        self.anim_group.addAnimation(self.opacity_anim)
        
        self._in_snap_action = True
        
        def on_finished():
            self._in_snap_action = False
            if self.is_hidden_state:
                set_window_opacity_safe(self, 0.35)
            else:
                set_window_opacity_safe(self, 1.0)
            self._save_window_states(is_open=True)
                
        self.anim_group.finished.connect(on_finished)
        self.anim_group.start()

    def _detect_and_snap(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.detect_and_snap()

    def hide_to_edge(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.hide_to_edge()

    def show_normal_position(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.show_normal_position(from_group_toggle=False)
        else:
            self.show()
            self.raise_()
            self.activateWindow()

    def _check_hover(self):
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.check_hover()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.layout():
            self.layout().setGeometry(self.rect())
        if (
            self.anchor_edge
            and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen() or getattr(self, "_in_snap_action", False))
        ):
            self.normal_geometry = self.geometry()

    def _on_favorites_changed(self):
        """[GlobalFavorites] 全局重点关注状态变更回调：线程安全地派发到 Qt 主线程执行 UI 刷新"""
        QTimer.singleShot(0, self._refresh_ui_for_favorites)

    def _poll_favorites_loop(self):
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms, is_deep_low_power as _pmb_is_low
            desired_fav = int(_pmb_ms(2000, 15000, 120000))
            if self._favorites_poll_timer.interval() != desired_fav:
                self._favorites_poll_timer.setInterval(desired_fav)
            if _pmb_is_low() and not self.isVisible():
                return
        except Exception:
            pass
        try:
            from global_favorites import GlobalFavoriteManager
            current_version = GlobalFavoriteManager().version
            if current_version != getattr(self, '_last_favorites_version', 0):
                self._last_favorites_version = current_version
                self._on_favorites_changed()
        except Exception:
            pass

    def _refresh_ui_for_favorites(self):
        """[GlobalFavorites] 全局收藏变更时，强制重绘当前视图和全表以更新 ⭐ 指示器和排序"""
        try:
            # 1. 刷新标准信号表
            self._refresh_all_tables()
            
            # 2. 如果当前在引擎 Tab（如板块热力、龙头追踪、决策队列等），触发重新渲染以立刻生效
            current_tab_text = self.tabs.tabText(self.tabs.currentIndex())
            if current_tab_text == "📋 每日操作指南":
                try:
                    import os
                    filepath = os.path.join(get_app_root(), "logs", "premarket_diagnose.json")
                    if os.path.exists(filepath):
                        with open(filepath, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        self._refresh_guidance_table(data)
                except Exception:
                    pass
            elif current_tab_text == "🌟 决策队列":
                if hasattr(self, '_last_decisions') and self._last_decisions:
                    self._refresh_decision_table(self._last_decisions, force=True)
            elif current_tab_text == "🐉 龙头追踪":
                if hasattr(self, '_last_dragons') and self._last_dragons:
                    self._refresh_dragon_table(self._last_dragons, force=True)
            elif current_tab_text == "🔥 板块热力":
                if hasattr(self, '_last_sectors') and self._last_sectors:
                    self._refresh_sector_table(self._last_sectors, force=True)
            elif current_tab_text == "🌐 战略趋势":
                if hasattr(self, '_last_trends') and self._last_trends:
                    self._refresh_strategic_table(self._last_trends, force=True)
        except Exception as e:
            logger.warning(f"[SignalDashboardPanel] Error refreshing UI for favorites: {e}")

    @staticmethod
    def _clean_tab_name(name: str) -> str:
        """⭐ [KEY FIX] 使用 MD5 生成 100% 绝对安全的纯 ASCII 标识符，封死 Emoji 乱码与 14 个 Tab 键名失配漏洞"""
        import hashlib
        return hashlib.md5(str(name).encode('utf-8')).hexdigest()[:12]

    def _collect_ui_state(self) -> dict:
        """收集当前 UI 布局状态（纯内存，无副作用）"""
        if not hasattr(self, 'tables') or not self.tables:
            return {}

        data = {}

    def _collect_ui_state(self):
        """收集面板所有表格的列宽、顺序及 Tab 选择状态（导出 HeaderHex + 物理像素 Widths 双保险）"""
        data = {}
        if hasattr(self, 'tabs') and self.tabs:
            data['active_tab_index'] = self.tabs.currentIndex()
            data['active_tab_name'] = self._clean_tab_name(self.tabs.tabText(self.tabs.currentIndex()))

        for name, table in self.tables.items():
            try:
                clean_name = self._clean_tab_name(name)
                # 1. 导出二进制 Header State
                data[f'table_state_{clean_name}'] = (
                    table.horizontalHeader()
                        .saveState()
                        .toHex()
                        .data()
                        .decode()
                )
                # 2. 导出物理像素列宽数组 (双保险)
                ncols = table.columnCount()
                widths = [table.columnWidth(col) for col in range(ncols)]
                data[f'col_widths_{clean_name}'] = widths
            except Exception:
                continue

        if hasattr(self, 'fold_check'):
            data['fold_duplicates'] = self.fold_check.isChecked()

        return data

    def _save_ui_state(self):
        """高性能保存表格布局状态（Dirty Check + 统一原子增量落盘引擎）"""
        if not hasattr(self, 'tables') or not self.tables:
            return

        try:
            new_state = self._collect_ui_state()

            if not new_state:
                return

            # Dirty Check：无变化直接跳过，零物理 IO 开销
            if new_state == getattr(self, '_last_saved_ui_state', None):
                return

            self._last_saved_ui_state = dict(new_state)

            from ats.ui.styles import save_config_nodes
            save_config_nodes({SETTINGS_SECTION: new_state})
            logger.debug("UI state saved via save_config_nodes.")

        except Exception as e:
            logger.error(f"Failed to save UI state: {e}")

    def _restore_ui_state(self):
        """⭐ [KEY FIX] 恢复表格布局设置 — 必须在 showEvent 后调用，确保 Qt 窗口有实际尺寸"""
        try:
            from ats.ui.styles import load_config_node
            ui_state = load_config_node(SETTINGS_SECTION, {})

            if not ui_state:
                self._is_initializing = False
                return

            # [NEW] 恢复折叠重复个股状态
            if 'fold_duplicates' in ui_state and hasattr(self, 'fold_check'):
                self.fold_check.blockSignals(True)
                self.fold_check.setChecked(bool(ui_state['fold_duplicates']))
                self.fold_check.blockSignals(False)

            # 列宽恢复会触发布局计算；每轮仅处理一张表，让 Tk/Qt 事件循环继续响应。
            self._ui_state_restore_payload = ui_state
            self._ui_state_restore_jobs = list(self.tables.items())
            self._ui_state_restore_index = 0
            self._ui_state_restore_count = 0
            self._ui_state_restore_timer.start(0)
        except Exception as e:
            logger.error(f"Failed to restore UI state: {e}")
            self._is_initializing = False

    def _restore_ui_state_chunk(self):
        ui_state = self._ui_state_restore_payload
        if not ui_state:
            return
        if self._ui_state_restore_index >= len(self._ui_state_restore_jobs):
            self._finish_ui_state_restore()
            return

        name, table = self._ui_state_restore_jobs[self._ui_state_restore_index]
        clean_name = self._clean_tab_name(name)
        state_key = f'table_state_{clean_name}'
        widths_key = f'col_widths_{clean_name}'
        try:
            # 优先恢复 restoreState
            if state_key in ui_state and ui_state[state_key]:
                state_hex = ui_state[state_key]
                ok = table.horizontalHeader().restoreState(QByteArray.fromHex(state_hex.encode()))
                if ok:
                    self._ui_state_restore_count += 1

            # 显式列宽用于覆盖 restoreState 的拉伸结果。
            widths = ui_state.get(widths_key)
            if isinstance(widths, list):
                for col_idx, width in enumerate(widths):
                    if col_idx < table.columnCount() and int(width) > 0:
                        table.setColumnWidth(col_idx, int(width))

            self._reapply_table_stretch_mode(name, table)
            if table.horizontalHeaderItem(0) and table.horizontalHeaderItem(0).text() == '日期时间':
                table.setColumnWidth(0, max(170, table.columnWidth(0)))
        except Exception:
            logger.exception("[Dashboard] Failed to restore table layout: %s", name)

        self._ui_state_restore_index += 1
        if self._ui_state_restore_index < len(self._ui_state_restore_jobs):
            self._ui_state_restore_timer.start(0)
        else:
            self._finish_ui_state_restore()

    def _finish_ui_state_restore(self):
        ui_state = self._ui_state_restore_payload
        if not ui_state:
            return
        restored_count = self._ui_state_restore_count
        self._ui_state_restore_payload = None
        self._ui_state_restore_jobs = []

        # 恢复上次选中的 Tab 页签
        if hasattr(self, 'tabs') and self.tabs and self.tabs.count() > 0:
            target_idx = ui_state.get('active_tab_index', 0)
            target_name = ui_state.get('active_tab_name', '')
            if target_name:
                for i in range(self.tabs.count()):
                    if self._clean_tab_name(self.tabs.tabText(i)) == target_name:
                        target_idx = i
                        break
            if 0 <= target_idx < self.tabs.count():
                self.tabs.blockSignals(True)
                self.tabs.setCurrentIndex(target_idx)
            self.tabs.blockSignals(False)

        logger.debug(f"✅ [Dashboard] UI state restored for {restored_count} tables.")

        # 恢复配置后触发一次全表刷新
        self._refresh_all_tables()

        # 恢复完成后，采集当前快照作为 dirty-check 基准
        QTimer.singleShot(200, self._finalize_restore)

    def _reapply_table_stretch_mode(self, tab_name: str, table: QTableWidget):
        """
        统一设置所有表格的所有列为 Interactive 模式，允许手动调整，
        同时设置 setStretchLastSection(True) 让最后一列自适应拉伸，填满右侧空白。
        """
        header = table.horizontalHeader()
        ncols = table.columnCount()
        if ncols == 0:
            return
        for j in range(ncols):
            header.setSectionResizeMode(j, QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)

    def _finalize_restore(self):
        """恢复完成后的收尾：采集快照 + 解除初始化锁"""
        try:
            self._last_saved_ui_state = self._collect_ui_state()
        except Exception:
            pass
        # ⭐ 解除初始化保护，之后 sectionResized 才能触发持久化
        self._is_initializing = False

    def _compute_data_signature(self, data_list) -> str:
        """[PERF] 极速数据指纹：微秒级提取长度与核心内容特征，阻断一切冗余表格重绘与假死"""
        if not data_list:
            return "empty"
        try:
            parts = [str(len(data_list))]
            for d in data_list[:100]:
                if isinstance(d, dict):
                    code = d.get('code', '')
                    status = d.get('status', '')
                    ts = d.get('created_at', d.get('time', ''))
                    val = d.get('percent', d.get('pct_diff', d.get('score', '')))
                    parts.append(f"{code}_{status}_{ts}_{val}")
                elif isinstance(d, (list, tuple)):
                    parts.append(str(d))
                else:
                    parts.append(repr(d))
            return "|".join(parts)
        except Exception:
            return str(len(data_list))

    def _limit_table_column_widths(self, table: QTableWidget):
        """
        [已简化] 不再自动调整列宽。
        列宽由 _restore_ui_state (showEvent 后) 负责恢复，此处保留空壳避免调用方报错。
        """
        pass  # ⭐ 已由 showEvent → _restore_ui_state 统一接管

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        
        # [NEW] 顶部全宽预警跑马灯 (最显眼位置，置于主布局最上方)
        self.alert_banner = QLabel("")
        self.alert_banner.setFixedHeight(30)
        self.alert_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.alert_banner.setStyleSheet("""
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #800000, stop:0.5 #ff0000, stop:1 #800000);
            color: #ffff00; font-weight: bold; font-size: 11pt;
            border-bottom: 2px solid #ff4444; 
        """)
        self.alert_banner.setVisible(False)
        layout.addWidget(self.alert_banner)
        
        self.header = QFrame()
        self.header.setMinimumHeight(60)
        self.header.setStyleSheet("QFrame { background-color: #1a1c2c; border: 1px solid #333; border-radius: 6px; } QLabel { color: #ddd; }")
        header_layout = QHBoxLayout(self.header)
        
        temp_frame = QFrame()
        temp_frame.setStyleSheet("background: transparent; border: none;")
        temp_lay = QVBoxLayout(temp_frame)
        self.temp_label = QLabel("市场温度: --")
        self.temp_label.setFont(QFont("Microsoft YaHei", 12, QFont.Weight.Bold))
        self.market_breadth_label = QLabel("📊 上涨:-- 下跌:--")
        self.vol_stat_label = QLabel("🚀 放量:--")
        self.vol_stat_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.vol_stat_label.mousePressEvent = self._on_market_breadth_clicked 
        self.ls_ratio_label = QLabel("多空比: --")
        
        temp_lay.addWidget(self.temp_label)
        
        # [NEW] 市场温度进度条
        self.temp_bar = QProgressBar()
        self.temp_bar.setRange(0, 100)
        self.temp_bar.setValue(50)
        self.temp_bar.setTextVisible(False)
        self.temp_bar.setFixedHeight(8)
        self.temp_bar.setMinimumWidth(120)
        self.temp_bar.setStyleSheet("""
            QProgressBar {
                background-color: #333;
                border: none;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #5bc0de, stop:0.5 #f0ad4e, stop:1 #d9534f);
                border-radius: 4px;
            }
        """)
        temp_lay.addWidget(self.temp_bar)
        
        # ⭐ [🚀 极致性能] 预缓存笔刷与颜色对象，消除亚毫秒级渲染热点内的动态分配
        self._brushes = {
            "bull": QBrush(QColor("#ff4444")),
            "bear": QBrush(QColor("#44ff44")),
            "dragon": QBrush(QColor("#FFD700")),
            "warn": QBrush(QColor("#FF4500")),
            "gold_bg": QBrush(QColor(100, 80, 0, 100)),
            "transparent": QBrush(QColor(0, 0, 0, 0)),
            "alert_bg": QBrush(QColor("#4B0082")),
            "highlight_bg": QBrush(QColor(255, 127, 80, 50)),
            "flash": QBrush(QColor(255, 255, 0, 60)),
            "#ff0000": QBrush(QColor("#ff0000")),
            "#ffaa00": QBrush(QColor("#ffaa00")),
            "#00ff88": QBrush(QColor("#00ff88")),
            "#ffff00": QBrush(QColor("#ffff00")),
            "#00ffff": QBrush(QColor("#00ffff")),
            "#888888": QBrush(QColor("#888888")),
            "#FFD700": QBrush(QColor("#FFD700")),
            "#ff4444": QBrush(QColor("#ff4444")),
            "#44ff44": QBrush(QColor("#44ff44")),
            "#ff4500": QBrush(QColor("#ff4500")),
            "#ff00ff": QBrush(QColor("#ff00ff")),
        }
        # [PERF] 预缓存所有高频颜色对象，消除每次心跳 ~240 次 QColor(str) C++ 解析开销
        self._colors = {
            "#ff4444": QColor("#ff4444"),
            "#44ff44": QColor("#44ff44"),
            "#FFD700": QColor("#FFD700"),
            "#00ffff": QColor("#00ffff"),
            "#ffff00": QColor("#ffff00"),
            "#ffffff": QColor("#ffffff"),
            "#ff4500": QColor("#ff4500"),
            "#FF4500": QColor("#FF4500"),
            "#00ff88": QColor("#00ff88"),
            "#00ff00": QColor("#00ff00"),
            "#00bfff": QColor("#00bfff"),
            "#888888": QColor("#888888"),
            "#ffaa00": QColor("#ffaa00"),
            "#ff0000": QColor("#ff0000"),
            "#ff00ff": QColor("#ff00ff"),
        }

        temp_lay.addWidget(self.market_breadth_label)
        temp_lay.addWidget(self.vol_stat_label)
        temp_lay.addWidget(self.ls_ratio_label)
        header_layout.addWidget(temp_frame)
        
        # [NEW] 增加点击联动详情
        temp_frame.setCursor(Qt.CursorShape.PointingHandCursor)
        temp_frame.mousePressEvent = self._on_market_temp_clicked

        header_layout.addSpacing(20)

        # [NEW] 指数网格显示
        self.index_frame = QFrame()
        self.index_frame.setMinimumWidth(150)
        self.index_frame.setStyleSheet("background: #111; border: 0.5px solid #444; border-radius: 5px; padding: 2px;")
        idx_grid = QGridLayout(self.index_frame)
        idx_grid.setContentsMargins(5, 5, 5, 5)
        idx_grid.setSpacing(5)

        self.idx_labels = {}
        indices_list = [("sh000001", "上证"), ("sz399001", "深证"), ("sz399006", "创业"), ("sh000688", "科创")]
        for i, (code, name) in enumerate(indices_list):
            nl = QLabel(f"{name}")
            nl.setStyleSheet("color: #aaa; font-size: 9pt;")
            vl = QLabel("--%")
            vl.setStyleSheet("color: #ddd; font-family: 'Consolas'; font-size: 10pt; font-weight: bold;")
            idx_grid.addWidget(nl, i, 0)
            idx_grid.addWidget(vl, i, 1)
            self.idx_labels[name] = vl

        header_layout.addWidget(self.index_frame)

        header_layout.addSpacing(30)
        self.cards = {}
        # [MOD] 增加 "alert_hub" 预警卡片，放在第一位
        card_configs = [
            ("alert_hub", "📡 预警", "#FF4444"),
            ("dragon", "🐉 龙头池", "#FFD700"),
            ("follow", "跟单信号", "#FFD700"),
            ("breakout", "突破加速", "#FF4500"),
            ("v_reversal", "V型反转", "#1E90FF"),
            ("risk", "风险卖出", "#00FA9A"),
            ("breakdown", "结构破位", "#87CEFA"),
            ("other", "其它信号", "#A9A9A9"),
        ]
        for key, name, color in card_configs:
            card = QFrame()
            card.setMinimumWidth(60)
            card.setMaximumWidth(200)
            card.setStyleSheet(f"QFrame {{ border: 1px solid {color}44; border-radius: 8px; background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {color}11, stop:1 {color}22); }}")
            c_lay = QVBoxLayout(card)
            n_lbl = QLabel(name)
            n_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            n_lbl.setStyleSheet(f"color: {color}; font-size: 9pt; font-weight: bold; border: none; background: transparent;")
            v_lbl = QLabel("0")
            v_lbl.setFont(QFont("Consolas", 18, QFont.Weight.Bold))
            v_lbl.setStyleSheet(f"color: #ffffff; border: none; background: transparent;")
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            c_lay.addWidget(n_lbl)
            c_lay.addWidget(v_lbl)
            header_layout.addWidget(card)
            self.cards[key] = v_lbl
            card.setCursor(Qt.CursorShape.PointingHandCursor)
            card.mousePressEvent = lambda e, k=key: self._on_card_clicked(k)
            
        header_layout.addStretch()
        sector_frame = QFrame()
        sector_frame.setMinimumWidth(100)
        sector_frame.setMaximumWidth(350)
        sector_frame.setStyleSheet("background: transparent; border: none;")
        sector_lay = QVBoxLayout(sector_frame)
        h_lbl = QLabel("🔥 热门板块")
        h_lbl.setStyleSheet("color: #FFA500; font-weight: bold; font-size: 10pt;")
        sector_lay.addWidget(h_lbl)
        self.hot_sectors_label = QLabel("等待数据...")
        self.hot_sectors_label.setWordWrap(True)
        self.hot_sectors_label.setStyleSheet("color: #00FFCC; font-family: 'Consolas'; font-size: 10pt; background: transparent;")
        self.hot_sectors_label.setOpenExternalLinks(False)
        self.hot_sectors_label.linkActivated.connect(self._filter_by_sector)
        sector_lay.addWidget(self.hot_sectors_label)
        header_layout.addWidget(sector_frame)
        layout.addWidget(self.header)
        
        self.tabs = QTabWidget()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("🔍 搜索代码/名称/形态...")
        self.search_input.setFixedWidth(240)
        self.search_input.setClearButtonEnabled(True) # 内置原生清空按钮
        self.search_input.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.search_input.customContextMenuRequested.connect(self._on_search_context_menu)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        
        # [NEW] 信号类型下拉过滤
        self.type_filter = QComboBox()
        self.type_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents) # 自适应宽度
        self.type_filter.setStyleSheet("QComboBox { background: #1a1c2c; color: #fff; border: 1px solid #333; padding: 2px 10px 2px 5px; } QComboBox QAbstractItemView { background: #1a1c2c; color: #fff; selection-background-color: #2a2d42; }")
        self._refresh_type_filter_items()
        self.type_filter.currentTextChanged.connect(lambda: self._on_search_text_changed(self.search_input.text()))
        
        # 搜索与过滤容器
        self.date_filter = QComboBox()
        self.date_filter.addItem("今日", "TODAY")
        self.date_filter.addItem("全部日期", "ALL")
        self.date_filter.setToolTip("按信号发生日期查询；仅影响信号列表，不改变累计计数。")
        self.date_filter.currentIndexChanged.connect(self._refresh_signal_query)
        self.all_details_btn = QPushButton("全部明细")
        self.all_details_btn.setToolTip("查看全部日期的所有保留信号，取消搜索、类型过滤与折叠。")
        self.all_details_btn.clicked.connect(self._show_all_signal_details)
        search_lay = QHBoxLayout()
        search_lay.setContentsMargins(5, 5, 5, 5)
        search_lay.addWidget(self.type_filter)
        search_lay.addWidget(self.search_input)
        
        # [MOD] 原清空按钮重构为：[🛠️ 引擎执行] (全链路逻辑触发)
        self.manual_run_btn = QPushButton("🛠️ 引擎执行")
        self.manual_run_btn.setFixedWidth(80)
        self.manual_run_btn.setStyleSheet("""
            QPushButton { 
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ff8c00, stop:1 #ff4500); 
                color: #fff; 
                border: 1px solid #ff4500; 
                border-radius: 4px; 
                padding: 3px; 
                font-size: 8.5pt; 
                font-weight: bold; 
            } 
            QPushButton:hover { background: #ff4500; border-color: #ff0000; }
            QPushButton:pressed { background: #cc3700; }
        """)
        self.manual_run_btn.clicked.connect(self._on_engine_manual_run)

        # [NEW] DNA审计按钮
        self.btn_dna_audit_signal = QPushButton("🧬 DNA审计")
        self.btn_dna_audit_signal.setFixedWidth(85)
        self.btn_dna_audit_signal.setStyleSheet("""
            QPushButton { 
                background: #2C2C2E; 
                color: #ffffff; 
                border: 1px solid #555; 
                border-radius: 4px; 
                padding: 3px; 
                font-size: 8.5pt; 
                font-weight: bold; 
            } 
            QPushButton:hover { background: #3A3A3C; border-color: #00ff88; }
        """)
        self.btn_dna_audit_signal.clicked.connect(self._run_dna_audit_selected)
        search_lay.addWidget(self.btn_dna_audit_signal)

        search_lay.addStretch()
        
        # [RESTORED] 右侧统计标签 (联动全部信号)
        self.total_stat_label = QLabel("全部: 0")
        self.total_stat_label.setStyleSheet("color: #00ffff; font-family: 'Consolas'; font-size: 14pt; font-weight: bold;")
        self.total_stat_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.total_stat_label.mousePressEvent = lambda e: self._on_card_clicked("ALL")
        search_lay.addWidget(self.total_stat_label)

        # [NEW] 重置按钮
        self.reset_btn = QPushButton("♻️ 重置")
        self.reset_btn.setFixedWidth(70)
        self.reset_btn.setStyleSheet("QPushButton { background: #333; color: #aaa; border: 1px solid #444; border-radius: 4px; padding: 3px; font-weight: bold; } QPushButton:hover { background: #444; color: #fff; border-color: #666; }")
        self.reset_btn.clicked.connect(self._reset_signals)
        search_lay.addWidget(self.reset_btn)
        
        # 组装右上角控制区域 (类型过滤 + 搜索 + 清空 + 重置)
        corner_widget = QWidget()
        corner_lay = QHBoxLayout(corner_widget)
        corner_lay.setContentsMargins(0, 0, 10, 0)
        corner_lay.setSpacing(5)
        
        # [NEW] 折叠重复个股复选框
        self.fold_check = QCheckBox("折叠重复")
        self.fold_check.setStyleSheet("QCheckBox { color: #aaa; font-weight: bold; font-size: 8.5pt; } QCheckBox:hover { color: #fff; }")
        self.fold_check.setChecked(True) # 默认开启折叠
        self.fold_check.setText("按日同股汇总")
        self.fold_check.setToolTip("列表和信号分类卡片按日期＋个股去重；取消勾选显示全部触发记录。跨日同股按股次统计，次数仍为原累计值。")
        self.fold_check.stateChanged.connect(self._on_fold_check_changed)
        
        # [NEW] 置顶开关复选框 (快捷键: T)
        self.chk_on_top = QCheckBox("置顶(T)")
        self.chk_on_top.setToolTip("开启/关闭窗口置顶 (快捷键: T)")
        self.chk_on_top.setChecked(bool(getattr(self, "stays_on_top", False)))
        self._sync_on_top_checkbox_style()
        self.chk_on_top.toggled.connect(self._on_stays_on_top_toggled)

        corner_lay.addWidget(self.date_filter)
        corner_lay.addWidget(self.all_details_btn)
        corner_lay.addWidget(self.type_filter)
        corner_lay.addWidget(self.search_input)
        corner_lay.addWidget(self.btn_dna_audit_signal)
        corner_lay.addWidget(self.fold_check)
        corner_lay.addWidget(self.chk_on_top)
        corner_lay.addWidget(self.manual_run_btn)
        corner_lay.addWidget(self.reset_btn)
        try:
            from ats.ui.styles import bind_top_shortcut
            bind_top_shortcut(self)
        except Exception:
            pass
        self.tabs.setCornerWidget(corner_widget, Qt.Corner.TopRightCorner)
        self.tables: Dict[str, QTableWidget] = {}

        # [MOD] 恢复页签：保留基础页签，并将预警中枢置后以供查看效果
        all_tabs = ["📋 每日操作指南", "🌟 决策队列", "🐉 龙头追踪", "🌐 战略趋势", "🔥 板块热力", "全部信号", "跟单信号", "突破加速", "V型反转", "卖点预警", "结构破位", "买入机会", "其它信号", "📡 市场预警"]
        for tab_name in all_tabs:
            if tab_name == "📡 市场预警":
                table = self._create_alert_hub_table()
            elif tab_name == "📋 每日操作指南":
                table = self._create_guidance_table()
            elif tab_name == "🌟 决策队列":
                table = self._create_decision_table()
            elif tab_name == "🐉 龙头追踪":
                table = self._create_dragon_table()
            elif tab_name == "🌐 战略趋势":
                table = self._create_strategic_table()
            elif tab_name == "🔥 板块热力":
                table = self._create_sector_table()
            else:
                table = self._create_signal_table()
            
            self.tables[tab_name] = table
            # [INTERACTIVE-FIX] 为引擎表注入初始排序锚点，消除“冷启动点击无反应”的痛点
            if tab_name in ["📋 每日操作指南", "🌟 决策队列", "🐉 龙头追踪", "🌐 战略趋势", "🔥 板块热力", "📡 市场预警"]:
                table._sort_col = 0
                table._sort_order = Qt.SortOrder.AscendingOrder if tab_name == "📋 每日操作指南" else Qt.SortOrder.DescendingOrder
                table.horizontalHeader().setSortIndicator(0, table._sort_order)
            # ⭐ [KEY FIX] 首次启动时确保所有 tab 列铺满整个表格宽度
            self._reapply_table_stretch_mode(tab_name, table)
            self.tabs.addTab(table, tab_name)

        # [UnifiedLedger V2] 末尾只读挂载「一票一主卡 + 红黑榜」（不放入 self.tables 避免干扰既有 QTableWidget 遍历）
        self.unified_ledger_tab = None
        try:
            from ats.ui.unified_ledger_tab import UnifiedLedgerTabWidget
            self.unified_ledger_tab = UnifiedLedgerTabWidget(
                self,
                persist_prefix="tk_unified_ledger",
                df_provider=self._get_unified_ledger_live_df,
            )
            self.unified_ledger_tab.code_clicked.connect(self.code_clicked.emit)
            self.unified_ledger_tab.code_double_clicked.connect(lambda c, _n: self._show_stock_signal_details(c))
            # 复用信号面板标准右键菜单（查看信号明细 / 复制代码 / 设重点关注 / DNA 审计 / 战略关注）
            self.unified_ledger_tab.install_cards_context_menu(
                lambda pos: self._show_context_menu_for_table(self.unified_ledger_tab.tbl_cards, pos)
                if hasattr(self, "_show_context_menu_for_table")
                else None
            )
            self.tabs.addTab(self.unified_ledger_tab, "🎯 统一主卡/红黑榜")
        except Exception as _ul_tab_e:
            logger.debug(f"[SignalDashboardPanel] UnifiedLedgerTabWidget mount skipped: {_ul_tab_e}")

        # Apply the tab style once after adding pages; doing it first repeatedly
        # repolishes the growing widget tree on each addTab during startup.
        self.tabs.setStyleSheet("QTabWidget::pane { border: 1px solid #333; background: #0d121f; } QTabBar::tab { background: #1a1c2c; color: #888; padding: 4px 12px; font-size: 9pt; border: 1px solid #333; } QTabBar::tab:selected { background: #2a2d42; color: #fff; border-bottom-color: #00ff88; font-weight: bold; }")
        
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs)
        
        # --- 底部状态栏布局优化 ---
        self.status_container = QFrame()
        self.status_container.setStyleSheet("QFrame { background-color: #1a1c2c; border-top: 1px solid #333; } QLabel { color: #888; font-size: 9pt; }")
        status_layout = QHBoxLayout(self.status_container)
        status_layout.setContentsMargins(10, 2, 10, 2)
        status_layout.setSpacing(15)

        self.status_label = QLabel("就绪")
        # [NEW] 实时更新时间标签，修复 AttributeError
        self.last_update_label = QLabel("--:--:--")
        self.last_update_label.setStyleSheet("color: #666; font-family: 'Consolas';")
        
        self.stats_info_label = QLabel("跟单: 0 | 突破: 0 | 尾盘: 0 | 全部: 0")
        self.stats_info_label.setStyleSheet("color: #00ff88; font-family: 'Microsoft YaHei'; font-weight: bold;")

        status_layout.addWidget(self.status_label)
        status_layout.addStretch()
        status_layout.addWidget(self.last_update_label) # 放置在中间或右侧
        status_layout.addWidget(self.stats_info_label)

        layout.addWidget(self.status_container)
        
    def _refresh_type_filter_items(self):
        """刷新下拉框项目（带计数）"""
        self._type_filter_timer.stop()
        if not self._accept_events:
            return
        current_text = self.type_filter.currentText()
        # 提取分类名称 (不含括号)
        current_cat = current_text.split(' (')[0] if ' (' in current_text else current_text
        
        # 统计来自原始计数器，日期/搜索/折叠不能反向改变信号总量。
        counts = dict(self._signal_type_counts)

        if counts == self._last_type_filter_counts:
            return
        self._last_type_filter_counts = counts
        self.type_filter.blockSignals(True)
        self.type_filter.clear()
        for eng_key, ch_name in SIGNAL_TYPE_MAP.items():
            count = counts.get(eng_key, 0)
            item_text = f"{ch_name} ({count})" if eng_key != "ALL" else f"{ch_name} ({counts['ALL']})"
            self.type_filter.addItem(item_text, eng_key)
            if ch_name == current_cat:
                self.type_filter.setCurrentText(item_text)
        self.type_filter.blockSignals(False)

    def _create_alert_hub_table(self) -> QTableWidget:
        table = QTableWidget()
        # 基础样式配置
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        table.setSortingEnabled(False)
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; alternate-background-color: #161b29; }")
        
        cols = ["时间", "级别", "类型", "板块/内容", "活跃度", "详情"]
        table.setColumnCount(len(cols))
        table.setHorizontalHeaderLabels(cols)
        self._align_table_headers_left(table)
        
        h = table.horizontalHeader()
        # ⭐ 统一采用 Interactive 模式 + setStretchLastSection(True) 自适应拉伸
        h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        h.setStretchLastSection(True)
        # 预设列宽
        table.setColumnWidth(0, 80)
        table.setColumnWidth(1, 60)
        table.setColumnWidth(2, 100)
        table.setColumnWidth(3, 150)
        table.setColumnWidth(4, 100)
        
        h.setSectionsClickable(True)
        # [NEW] 绑定表头点击，实现手动排序联动
        h.sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        
        # [NEW] 绑定双击详情查看 (使用 cellDoubleClicked 传递 row, col)
        table.cellDoubleClicked.connect(self._on_alert_double_clicked)
        # [NEW] 绑定单击与选择变化，实现单击任意列/键盘上下键切换时，自动联动第一个股票
        table.cellClicked.connect(self._on_alert_cell_clicked)
        table.itemSelectionChanged.connect(self._on_alert_selection_changed)
        
        # [NEW] 绑定回车键快捷键，按下回车键时双击打开详情页
        from PyQt6.QtGui import QShortcut, QKeySequence
        shortcut = QShortcut(QKeySequence(Qt.Key.Key_Return), table)
        shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        shortcut.activated.connect(self._on_alert_enter_pressed)
        
        shortcut_enter = QShortcut(QKeySequence(Qt.Key.Key_Enter), table)
        shortcut_enter.setContext(Qt.ShortcutContext.WidgetShortcut)
        shortcut_enter.activated.connect(self._on_alert_enter_pressed)
        
        return table

    def _create_signal_table(self) -> QTableWidget:
        table = QTableWidget(0, 8)
        table.setHorizontalHeaderLabels(["日期时间", "评级", "代码", "名称", "形态/信号", "详情", "次数", "得分"])
        table.setColumnWidth(0, 170)
        self._align_table_headers_left(table)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        
        # [MOD] 设置默认按时间(第0列)倒序排列
        table.setSortingEnabled(False)
        table.horizontalHeader().setSectionsClickable(True)  # Qt 内部会关闭，必须显式恢复
        table.horizontalHeader().setSortIndicatorShown(True)
        table.horizontalHeader().setSortIndicator(0, Qt.SortOrder.DescendingOrder)
        table.horizontalHeader().sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; alternate-background-color: #161b29; }")
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        # ⭐ 统一采用 Interactive 模式 + setStretchLastSection(True) 自适应拉伸
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        
        table.cellClicked.connect(self._on_cell_clicked)
        table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        table.itemSelectionChanged.connect(self._on_selection_changed)

        # ⭐ [KEY FIX] 防抖持久化 — 加初始化保护
        table.horizontalHeader().sectionResized.connect(
            lambda: None if getattr(self, '_is_initializing', True) else self._save_ui_timer.start()
        )
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_context_menu)
        
        # [NEW] A3: 列映射缓存
        table._col_map = {table.horizontalHeaderItem(i).text(): i for i in range(table.columnCount())}
        return table

    def _create_decision_table(self) -> QTableWidget:
        """创建决策队列表"""
        columns = ["时间", "优先级", "Kernel", "仓位", "置信", "风控", "状态", "代码", "名称", "形态类别", "所属板块", "现价", "建议价", "周期涨变", "DFF动量", "捕捉理由"]
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        self._align_table_headers_left(table)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setSortingEnabled(False)
        table.horizontalHeader().setSectionsClickable(True)  # Qt 内部会关闭，必须显式恢复
        table.horizontalHeader().setSortIndicatorShown(True)
        table.horizontalHeader().setSortIndicator(0, Qt.SortOrder.DescendingOrder) # 默认按时间倒序
        table.horizontalHeader().sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; }")
        
        header = table.horizontalHeader()
        # ⭐ 统一采用 Interactive 模式 + setStretchLastSection(True) 自适应拉伸
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        
        # [MOD] 统一单击与双击联动处理器
        table.cellClicked.connect(self._on_cell_clicked)
        table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        table.itemSelectionChanged.connect(self._on_selection_changed)

        # ⭐ [KEY FIX] 防抖持久化 — 加初始化保护
        table.horizontalHeader().sectionResized.connect(
            lambda: None if getattr(self, '_is_initializing', True) else self._save_ui_timer.start()
        )
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_context_menu)
        
        # [NEW] A3: 列映射缓存
        table._col_map = {table.horizontalHeaderItem(i).text(): i for i in range(table.columnCount())}
        return table

    def _align_table_headers_left(self, table: QTableWidget):
        """双重强力保障表头 100% 绝对靠左对齐，强制禁用 Windows Native 引擎，使用扁平暗黑风格自绘"""
        if not table:
            return
        header = table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        # 物理阻断 Windows Native 渲染引擎，强制以扁平暗黑网格样式自绘，实现 100% 表头文字靠左贴齐
        header.setStyleSheet("""
            QHeaderView::section {
                background-color: #0d121f;
                color: #ffffff;
                border: none;
                border-bottom: 1px solid #1a2233;
                border-right: 1px solid #1a2233;
                padding-left: 4px;
                text-align: left;
                font-weight: bold;
                height: 25px;
            }
        """)
        for i in range(table.columnCount()):
            item = table.horizontalHeaderItem(i)
            if item:
                item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            else:
                col_text = table.model().headerData(i, Qt.Orientation.Horizontal) or ""
                new_item = QTableWidgetItem(str(col_text))
                new_item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                table.setHorizontalHeaderItem(i, new_item)

    def _create_guidance_table(self) -> QTableWidget:
        """创建每日操作指南表"""
        columns = [
            "代码", "名称", "时间", "成本", "数量", "昨收", 
            "涨幅", "DFF", 
            "5日线", "上轨", "SWS线", "防守价", 
            "分支", "建议", "仓位", "理由"
        ]
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        self._align_table_headers_left(table)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setSortingEnabled(False)  # 默认关闭 Qt 排序，由 Python 侧排序接管
        table.horizontalHeader().setSectionsClickable(True)
        table.horizontalHeader().sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; }")
        
        # ⭐ [KEY FIX] 必须设置 Interactive 模式，防止数据刷新时 Qt 自动 ResizeToContents 覆盖持久化列宽
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # 最后一列「理由」允许手动调整列宽并自动拉伸填充剩余空间
        header.setSectionResizeMode(len(columns) - 1, QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        
        # ⭐ [KEY FIX] 预设紧凑默认列宽（仅在无持久化配置时生效，有配置时由 showEvent 覆盖）
        default_widths = {
            "代码": 55, "名称": 65, "时间": 75, "成本": 50, "数量": 50, "昨收": 50,
            "涨幅": 55, "DFF": 50,
            "5日线": 55, "上轨": 50, "SWS线": 55, "防守价": 55,
            "分支": 75, "建议": 50, "仓位": 50, "理由": 200
        }
        for i, col_name in enumerate(columns):
            if col_name != "理由":  # 理由列已设为 Stretch，跳过手动设宽
                w = default_widths.get(col_name, 60)
                table.setColumnWidth(i, w)
        
        # 统一单击与双击联动处理器
        table.cellClicked.connect(self._on_cell_clicked)
        table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        table.itemSelectionChanged.connect(self._on_selection_changed)

        # ⭐ [KEY FIX] 防抖持久化列宽 — 加初始化保护，防止启动期间触发覆写
        table.horizontalHeader().sectionResized.connect(
            lambda: None if getattr(self, '_is_initializing', True) else self._save_ui_timer.start()
        )
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_context_menu)
        
        table._col_map = {table.horizontalHeaderItem(i).text(): i for i in range(table.columnCount())}
        return table

    def _create_sector_table(self) -> QTableWidget:
        """创建板块热力表"""
        columns = ["板块名称", "热度", "竞分", "类型", "龙头", "龙头名称", "龙头涨幅", "跟涨%", "跟风明细", "更新时间"]
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        self._align_table_headers_left(table)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setSortingEnabled(False)  # [PERF] 永远关闭 Qt 排序，Python 侧排序
        table.horizontalHeader().setSectionsClickable(True)  # Qt 内部会关闭，必须显式恢复
        table.horizontalHeader().sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; }")
        
        header = table.horizontalHeader()
        # ⭐ 统一采用 Interactive 模式 + setStretchLastSection(True) 自适应拉伸
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        
        # [MOD] 统一单击与双击联动处理器
        table.cellClicked.connect(self._on_sector_table_clicked)
        table.cellDoubleClicked.connect(self._on_sector_table_double_clicked)
        table.itemSelectionChanged.connect(self._on_selection_changed)

        # ⭐ [KEY FIX] 防抖持久化 — 加初始化保护
        table.horizontalHeader().sectionResized.connect(
            lambda: None if getattr(self, '_is_initializing', True) else self._save_ui_timer.start()
        )
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_context_menu)
        
        # [NEW] A3: 列映射缓存
        table._col_map = {table.horizontalHeaderItem(i).text(): i for i in range(table.columnCount())}
        return table

    def _create_dragon_table(self) -> QTableWidget:
        """创建龙头追踪列表"""
        columns = ["状态", "代码", "名称", "所属板块", "现点%", "累计涨%", "追踪天", "新高天", "DFF动量", "VWAP", "更新时间", "标签"]
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        self._align_table_headers_left(table)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setSortingEnabled(False)  # [PERF] 永远关闭 Qt 排序，Python 侧排序
        table.horizontalHeader().setSectionsClickable(True)  # Qt 内部会关闭，必须显式恢复
        table.horizontalHeader().setSortIndicatorShown(True)
        table.horizontalHeader().setSortIndicator(5, Qt.SortOrder.DescendingOrder) # 默认按累跌倒序
        table.horizontalHeader().sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; }")
        
        header = table.horizontalHeader()
        # ⭐ 统一采用 Interactive 模式 + setStretchLastSection(True) 自适应拉伸
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        
        table.cellClicked.connect(self._on_cell_clicked)
        table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        table.itemSelectionChanged.connect(self._on_selection_changed)

        # ⭐ [KEY FIX] 防抖持久化 — 加初始化保护
        table.horizontalHeader().sectionResized.connect(
            lambda: None if getattr(self, '_is_initializing', True) else self._save_ui_timer.start()
        )
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_context_menu)
        
        # [NEW] A3: 列映射缓存
        table._col_map = {table.horizontalHeaderItem(i).text(): i for i in range(table.columnCount())}
        return table

    def _create_strategic_table(self) -> QTableWidget:
        """创建战略大格局趋势表"""
        columns = ["趋势类型", "代码", "名称", "阶段", "所属板块", "战略分", "结构分", "共振分", "更新时间", "核心理由"]
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        self._align_table_headers_left(table)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setSortingEnabled(False)  # [PERF] 永远关闭 Qt 排序，Python 侧排序
        table.horizontalHeader().setSectionsClickable(True)  # Qt 内部会关闭，必须显式恢复
        table.horizontalHeader().setSortIndicatorShown(True)
        table.horizontalHeader().setSortIndicator(5, Qt.SortOrder.DescendingOrder) # 默认按战略分倒序
        table.horizontalHeader().sectionClicked.connect(lambda idx: self._on_engine_header_clicked(table, idx))
        table.setStyleSheet("QTableWidget { background-color: #0d121f; color: #ffffff; }")
        
        header = table.horizontalHeader()
        # ⭐ 统一采用 Interactive 模式 + setStretchLastSection(True) 自适应拉伸
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        
        table.cellClicked.connect(self._on_cell_clicked)
        table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        table.itemSelectionChanged.connect(self._on_selection_changed)

        # ⭐ [KEY FIX] 防抖持久化 — 加初始化保护
        table.horizontalHeader().sectionResized.connect(
            lambda: None if getattr(self, '_is_initializing', True) else self._save_ui_timer.start()
        )
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_context_menu)
        return table

    def _on_sector_table_clicked(self, row, col):
        """板块表单击联动：同步龙头 K 线"""
        table = self.sender()
        if not isinstance(table, QTableWidget): return
        
        code_col, name_col = -1, -1
        for i in range(table.columnCount()):
            header = table.horizontalHeaderItem(i)
            if header:
                t = header.text()
                if t == "龙头": code_col = i
                elif t == "龙头名称": name_col = i
        
        if code_col >= 0:
            c_it = table.item(row, code_col)
            n_it = table.item(row, name_col) if name_col >= 0 else None
            if c_it and c_it.text():
                self.code_clicked.emit(c_it.text(), n_it.text() if n_it else "")

    def _on_sector_table_double_clicked(self, row, col):
        """板块表双击：若双击跟风明细列则展示详情弹窗，否则寻找该行龙头并复制到剪贴板，随后发送联动"""
        table = self.tables.get("🔥 板块热力")
        if not table: return
        
        header = table.horizontalHeaderItem(col).text() if table.horizontalHeaderItem(col) else ""
        if header == "跟风明细":
            # 1. 从单元格中获取绑定的板块字典数据
            it = table.item(row, col)
            if not it: return
            s = it.data(self._ROLE_DATA)
            if not s or not isinstance(s, dict): return
            
            sector_name = s.get('name', '')
            codes = s.get('follower_codes', [])
            if not codes:
                # 尝试从 follower_detail 字符串中提取 6 位代码作为兜底
                detail_str = s.get('follower_detail', '')
                codes = re.findall(r'\d{6}', detail_str)
                
            if not codes:
                self.status_label.setText(f"⚠️ 板块 {sector_name} 暂无跟风明细个股")
                return
                
            # 2. 实例化/获取详情弹窗并绑定联动
            if not self._alert_detail_dialog:
                self._alert_detail_dialog = MarketAlertDetailDialog(self)
                self._alert_detail_dialog.code_clicked.connect(self.code_clicked)
                
            # 3. 设置窗口标题为当前板块跟风明细
            self._alert_detail_dialog.setWindowTitle(f"🔥 {sector_name} - 跟风个股明细")
            
            # 4. 获取最新行情快照并刷新弹窗
            df_all = self._get_snapshot_df()
            self._alert_detail_dialog.update_data(codes, df_snapshot=df_all, details=None)
            self._alert_detail_dialog.show()
            self._alert_detail_dialog.raise_()
            self._alert_detail_dialog.activateWindow()
            
            # 🎯 自动选择第一行并获取焦点，支持键盘上下键联动
            if self._alert_detail_dialog.table.rowCount() > 0:
                self._alert_detail_dialog.table.clearSelection()
                self._alert_detail_dialog.table.selectRow(0)
            self._alert_detail_dialog.table.setFocus()
        else:
            item = table.item(row, 4)
            name_item = table.item(row, 5)
            if item and item.text():
                code = item.text()
                name = name_item.text() if name_item else ""
                
                # [NEW] 双击复制功能
                if header in ["龙头", "龙头名称"]:
                    clipboard = QApplication.clipboard()
                    clipboard.setText(code)
                    self.status_label.setText(f"📋 龙头代码 {code} ({name}) 已复制")
                    
                self.code_clicked.emit(code, name)

    def _setup_bus_connection(self):
        with self._state_lock:
            self._accept_events = True
        bus = get_signal_bus()
        bus.subscribe(SignalBus.EVENT_PATTERN, self._on_signal_received)
        bus.subscribe(SignalBus.EVENT_ALERT, self._on_signal_received)
        bus.subscribe(SignalBus.EVENT_RISK, self._on_signal_received)
        bus.subscribe(SignalBus.EVENT_STRATEGIC_TREND, self._on_signal_received)
        bus.subscribe(SignalBus.EVENT_HEARTBEAT, self._on_heartbeat_received)
        bus.subscribe(SignalBus.EVENT_MARKET_ALERT, self._on_signal_received)
        history = bus.get_history(limit=500) # [UPGRADE] 增加初始化回溯深度至 500 条
        for event in history: self._process_event(event, update_ui=False)
        self._refresh_all_tables()

    def _on_heartbeat_received(self, event: BusEvent):
        """[BACKGROUND THREAD] 仅发射信号，不触碰任何 Qt 对象"""
        self.sig_heartbeat.emit(event)

    def _on_heartbeat_received_gui(self, event: BusEvent):
        """[GUI THREAD] 接收心跳，仅设置脏位与轻量数据更新，不直接触发耗时渲染"""
        try:
            # 1. 更新最后同步时间
            self._update_last_sync_time()

            # 2. 更新市场统计数据
            if event.source == "market_stats" and isinstance(event.payload, dict):
                self._market_stats = event.payload
                # 统计数据脏位（状态栏更新）
                self._stats_dirty = True
                # 仅在真实收到行情心跳且处于交易时段时记录市场温度历史，避免 UI 刷新误触发
                prof_temp = self._market_stats.get('temperature')
                if prof_temp is not None and cct.get_trade_date_status() and cct.get_work_time():
                    try:
                        from market_temp_chart import MarketTempHistoryManager
                        MarketTempHistoryManager().add_record(
                            prof_temp,
                            self._market_stats.get('up', 0),
                            self._market_stats.get('down', 0),
                            self._market_stats.get('vol_up', 0),
                        )
                    except Exception as rec_err:
                        logger.warning(f"Failed to record market temp history: {rec_err}")
            
            # 3. 设置引擎视图脏位
            self._engine_dirty = True

        except Exception as e:
            logger.exception(f"❌ [DASHBOARD] Heartbeat GUI process failed: {e}")

    def _on_render_timer_timeout(self):
        """[GUI THREAD] 渲染调度器：以固定频率消费脏位，确保在大规模数据或心跳洪水时 UI 依然流畅"""
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            target_interval = int(_pmb_ms(500, 5000, 60000))
        except Exception:
            target_interval = 500 if (cct.get_trade_date_status() and cct.get_work_time()) else 5000
        if self._render_scheduler.interval() != target_interval:
            self._render_scheduler.setInterval(target_interval)
        today = datetime.now().date().isoformat()
        if getattr(self, '_query_today', today) != today:
            self._refresh_signal_query()
        self._query_today = today
        # 1. 处理引擎视图刷新（隐藏态不丢弃脏位，待恢复显示时立即补刷）
        if self._engine_dirty and self.isVisible():
            self._engine_dirty = False
            self._update_engine_views()

        # 2. 处理统计状态栏刷新 (如果需要)
        if getattr(self, "_stats_dirty", False):
            self._stats_dirty = False
            self._update_stats_display()

    def _update_last_sync_time(self):
        self.last_update_label.setText(f"{datetime.now().strftime('%H:%M:%S')} (实时)")


    # --- [NEW] 决策引擎同步渲染逻辑 ---
    def _on_engine_header_clicked(self, table, col_idx):
        """表头点击：使用完全由我们托管的 _sort_col 与 _sort_order 状态机，不受 Qt 内部重置的影响"""
        cur_col = getattr(table, "_sort_col", -1)
        cur_order = getattr(table, "_sort_order", Qt.SortOrder.DescendingOrder)

        if col_idx == cur_col:
            # 点击同一列，强制交替翻转
            new_order = (Qt.SortOrder.AscendingOrder 
                         if cur_order == Qt.SortOrder.DescendingOrder 
                         else Qt.SortOrder.DescendingOrder)
        else:
            # 点击新列，代码/名称/时间默认升序，其它列默认降序比较符合数据看盘习惯
            new_order = Qt.SortOrder.AscendingOrder if col_idx in [0, 1, 2] else Qt.SortOrder.DescendingOrder

        table._sort_col = col_idx
        table._sort_order = new_order

        # 立即同步视觉指示器并触发排序任务
        table.horizontalHeader().setSortIndicator(col_idx, new_order)
        self._sort_timer.start()

    def _queue_visible_sort(self, table):
        self._pending_visible_sort = table
        if not self._visible_sort_timer.isActive():
            self._visible_sort_timer.start(50)

    def _flush_visible_sort(self):
        if getattr(self, '_dashboard_refresh_running', False):
            self._visible_sort_timer.start(50)
            return
        table = self._pending_visible_sort
        self._pending_visible_sort = None
        if table is None or table is not self.tables.get(self.tabs.tabText(self.tabs.currentIndex())):
            return
        col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
        order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())
        self._sort_table_python(table, col, order)
        table._needs_sort = False

    def _sort_table_python(self, table, col_idx, sort_order):
        """Sort a temporary numeric rank column in Qt without moving every cell."""
        if getattr(table, '_is_sorting_locked', False) or table.rowCount() <= 1:
            return
        if col_idx < 0 or col_idx >= table.columnCount():
            return
        from global_favorites import GlobalFavoriteManager
        manager = GlobalFavoriteManager()
        favorites, sectors = set(manager.favorite_stocks), set(manager.favorite_sectors)
        headers = [table.horizontalHeaderItem(c).text().strip()
                   if table.horizontalHeaderItem(c) else '' for c in range(table.columnCount())]
        favorite_columns = [(c, label) for c, label in enumerate(headers)
                            if label in ('代码', '龙头', '名称', '龙头名称', '板块名称', '所属板块', '板块/内容')]

        def safe_key(value):
            if isinstance(value, (int, float)):
                return (0, float(value))
            try:
                return (0, float(str(value).replace('%', '').replace(',', '').strip()))
            except (ValueError, TypeError):
                return (1, str(value) if value is not None else '')

        records = []
        for row in range(table.rowCount()):
            item = table.item(row, col_idx)
            value = item.data(self._ROLE_NUMERIC) if item else None
            if value is None and item:
                value = item.text()
            favorite = False
            for col, label in favorite_columns:
                cell = table.item(row, col)
                if cell is None:
                    continue
                name = cell.text().strip()
                for icon in ('⭐', '🔔', '[★重点]', '★重点'):
                    name = name.replace(icon, '').strip()
                if name in (sectors if label in ('板块名称', '所属板块', '板块/内容') else favorites):
                    favorite = True
                    break
            tie_item = table.item(row, 0)
            records.append((row, item, safe_key(value), tie_item.text() if tie_item else '', favorite))
        records.sort(key=lambda record: (record[2], record[3]),
                     reverse=sort_order == Qt.SortOrder.DescendingOrder)
        records.sort(key=lambda record: record[4], reverse=True)
        # Already ordered tables need no Qt writes at all.
        if all(record[0] == rank for rank, record in enumerate(records)):
            table.horizontalHeader().setSortIndicator(col_idx, sort_order)
            return
        table._is_sorting_locked = True
        previous_signals = table.blockSignals(True)
        previous_updates = table.updatesEnabled()
        previous_sorting = table.isSortingEnabled()
        saved = []
        try:
            table.setUpdatesEnabled(False)
            table.setSortingEnabled(False)
            for rank, (row, item, _, _, _) in enumerate(records):
                created = item is None
                if created:
                    item = QTableWidgetItem()
                    table.setItem(row, col_idx, item)
                original = item.data(Qt.ItemDataRole.DisplayRole)
                old_value = getattr(item, '_value', None)
                saved.append((item, original, old_value, created, table.isRowHidden(row)))
                item.setData(Qt.ItemDataRole.DisplayRole, rank)
                if hasattr(item, '_value'):
                    item._value = rank
            table.sortItems(col_idx, Qt.SortOrder.AscendingOrder)
        finally:
            for item, original, old_value, created, hidden in saved:
                row = table.row(item)
                table.setRowHidden(row, hidden)
                if created:
                    table.takeItem(row, col_idx)
                else:
                    item.setData(Qt.ItemDataRole.DisplayRole, original)
                    if hasattr(item, '_value'):
                        item._value = old_value
            table.horizontalHeader().setSortIndicator(col_idx, sort_order)
            table.setSortingEnabled(previous_sorting)
            table.blockSignals(previous_signals)
            table.setUpdatesEnabled(previous_updates)
            table._is_sorting_locked = False

    def _trigger_sorted_refresh(self):
        """[ASYNC] 排序意图落地：决策引擎表直接物理排序；信号表延迟异步排序"""
        _ENGINE_TABS = {"📋 每日操作指南", "🌟 决策队列", "🐉 龙头追踪", "🔥 板块热力", "🌐 战略趋势", "📡 市场预警"}
        current_tab_text = self.tabs.tabText(self.tabs.currentIndex())
        table = self.tables.get(current_tab_text)
        if not table: return

        if current_tab_text in _ENGINE_TABS:
            # 🚀 [PERF-FIX] 核心改进：点击排序时，仅对当前表中的 Item 进行物理位置迁移
            # 严禁将 table._render_version 设为 -1，严禁触发 _update_engine_views()
            sort_col = getattr(table, "_sort_col", table.horizontalHeader().sortIndicatorSection())
            sort_order = getattr(table, "_sort_order", table.horizontalHeader().sortIndicatorOrder())
            self._sort_table_python(table, sort_col, sort_order)
        else:
            # [DEBOUNCE] 如果当前已经有一个单次定时器在排队，不再重复添加，实现“只做最后一次”
            if not getattr(self, "_deferred_sort_pending", False):
                self._deferred_sort_pending = True
                from PyQt6.QtCore import QTimer
                QTimer.singleShot(15, self._do_deferred_sort)

    def _do_deferred_sort(self):
        # \"\"\"执行实际的延迟排序操作\"\"\"
        self._deferred_sort_pending = False # 释放挂起标志
        current_tab_text = self.tabs.tabText(self.tabs.currentIndex())
        table = self.tables.get(current_tab_text)
        if not table: return

        # 提取已保存的排序状态
        sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
        sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())

        # 执行高效排序
        self._sort_table_python(table, sort_col, sort_order)
        table.horizontalHeader().setSectionsClickable(True)

    def _fast_update_cell(self, table, r_idx, c_idx, text, color_key=None, bold=False, bg_key=None, numeric_val=None, data=None):
        """[PERF] 极速单元格更新逻辑：
        1. 仅在内容真实变化时调用 Qt C++ 接口
        2. 缓存 Font/Brush 对象，避免高频创建
        3. 严格脏检查，减少渲染树扰动
        """
        it = table.item(r_idx, c_idx)
        if not it:
            # [PERF] 新建 item 路径
            it = QTableWidgetItem()
            text_str = str(text) if text is not None else ""
            it.setText(text_str)
            it.setData(self._ROLE_TEXT, text_str)
            if numeric_val is not None:
                it.setData(self._ROLE_NUMERIC, numeric_val)
            if data is not None:
                it.setData(self._ROLE_DATA, data)
            
            # 只有在非默认值时才调用 expensive 的 Qt 方法
            if color_key and color_key != "#ffffff":
                it.setForeground(self._BRUSH_PRESET.get(color_key, self._BRUSH_PRESET["#ffffff"]))
                it.setData(self._ROLE_COLOR, color_key)
            if bg_key:
                it.setBackground(self._BRUSH_PRESET.get(bg_key, self._BRUSH_PRESET["transparent"]))
                it.setData(self._ROLE_BG, bg_key)
            if bold:
                it.setFont(self._font_bold)
                it.setData(self._ROLE_BOLD, True)
            
            table.setItem(r_idx, c_idx, it)
            
            # [NEW] 初始路径即建立搜索索引
            if c_idx in [0, 1, 2, 4]: # 关键搜索列 (代码/名称/板块)
                it.setData(self._ROLE_SEARCH_BLOB, str(text).lower())
            return

        # ---- 已有 item：全路径脏检查 ----
        text_str = str(text) if text is not None else ""
        # [PERF] 优先使用 text() 快速比对
        if it.text() != text_str:
            it.setText(text_str)
            it.setData(self._ROLE_TEXT, text_str)
            # [NEW] 更新搜索索引
            if c_idx in [0, 1, 2, 4]:
                it.setData(self._ROLE_SEARCH_BLOB, text_str.lower())

        if data is not None and it.data(self._ROLE_DATA) != data:
            it.setData(self._ROLE_DATA, data)

        if numeric_val is not None:
            # [PERF] 浮点数防抖脏检查
            old_num = it.data(self._ROLE_NUMERIC)
            try:
                if old_num is None or abs(float(old_num) - float(numeric_val)) > 0.00001:
                    it.setData(self._ROLE_NUMERIC, numeric_val)
            except (ValueError, TypeError):
                if old_num != numeric_val:
                    it.setData(self._ROLE_NUMERIC, numeric_val)

        # [PERF] 颜色/字体脏检查优化：不再对 None 或 默认值 重复设置
        # Foreground
        current_color = it.data(self._ROLE_COLOR)
        target_color = color_key if color_key else "#ffffff"
        if current_color != target_color:
            it.setForeground(self._BRUSH_PRESET.get(target_color, self._BRUSH_PRESET["#ffffff"]))
            it.setData(self._ROLE_COLOR, target_color)

        # Background
        current_bg = it.data(self._ROLE_BG)
        target_bg = bg_key # 可以为 None (transparent)
        if current_bg != target_bg:
            it.setBackground(self._BRUSH_PRESET.get(target_bg, self._BRUSH_PRESET["transparent"]))
            it.setData(self._ROLE_BG, target_bg)

        # Font Bold
        if it.data(self._ROLE_BOLD) != bold:
            it.setFont(self._font_bold if bold else self._font_normal)
            it.setData(self._ROLE_BOLD, bold)
    def _update_engine_views(self, force: bool = False):
        """[PERF] 分类异步刷新引擎视图，实现 0 毫秒主线程卡顿与极速响应"""
        if not force and not self.isVisible():
            return
        now = time.time()
        if not force and now - getattr(self, '_last_view_update', 0) < 0.2: # 200ms 节流
            return
        self._last_view_update = now

        if self._engine_ctrl is None:
            self._engine_ctrl = get_engine_controller()
            if self._engine_ctrl:
                logger.info("✅ [DASHBOARD] SectorFocusController connected.")
        
        if self._engine_ctrl is None:
            self.status_label.setText("未连接决策引擎")
            return

        current_tab_text = self.tabs.tabText(self.tabs.currentIndex())

        if current_tab_text == "📡 市场预警":
            self._refresh_alert_hub_table()
            return

        # -------------------------------------------------------------
        # [🚀 ASYNC DATALOADER GATE] 百分之百后台异步线程拉取 + pyqtSignal 多线程安全投递，极致流畅秒速显示
        # -------------------------------------------------------------
        import threading
        if current_tab_text not in {"📋 每日操作指南", "🌟 决策队列", "🐉 龙头追踪", "🌐 战略趋势", "🔥 板块热力"}:
            return
        gates = self.__dict__.setdefault('_engine_fetch_gates', {})
        gate = gates.setdefault(current_tab_text, threading.Lock())
        if not gate.acquire(blocking=False):
            return
        
        def async_fetch_task(tab_name):
            try:
                # 在后台线程内部独立获取连接代理，彻底规避跨线程并发冲突
                thread_engine = get_engine_controller()
                if thread_engine is None:
                    return
                    
                if tab_name == "📋 每日操作指南":
                    data = []
                    try:
                        try:
                            base_dir = get_app_root()
                        except Exception:
                            base_dir = os.path.dirname(os.path.abspath(__file__))
                        diagnose_file = os.path.join(base_dir, "logs", "premarket_diagnose.json")
                        if os.path.exists(diagnose_file):
                            with open(diagnose_file, "r", encoding="utf-8") as f:
                                data = json.load(f)
                            
                            from datetime import datetime
                            try:
                                mtime = os.path.getmtime(diagnose_file)
                                file_modified_time = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
                            except Exception:
                                file_modified_time = datetime.now().strftime("%Y-%m-%d")

                            for d in data:
                                # 自动在内存中修复/格式化时间戳为 YYYY-MM-DD 格式，不进行落盘
                                ts = d.get('timestamp')
                                if not ts:
                                    d['timestamp'] = file_modified_time
                                elif len(ts) > 10:  # 自动裁切为 YYYY-MM-DD
                                    d['timestamp'] = ts[:10]
                    except Exception as json_err:
                        logger.error(f"Failed to load pre-market diagnose file: {json_err}")
                    self.sig_engine_data_fetched.emit(tab_name, data)

                elif tab_name == "🌟 决策队列":
                    data = thread_engine.get_decision_queue()
                    self.sig_engine_data_fetched.emit(tab_name, data)
                    
                elif tab_name == "🐉 龙头追踪":
                    data = thread_engine.get_dragon_leaders()
                    self.sig_engine_data_fetched.emit(tab_name, data)
                    
                elif tab_name == "🌐 战略趋势":
                    data = getattr(self, '_cached_strategic_trends', None)
                    if data is None:
                        data = thread_engine.get_strategic_trends()
                    self.sig_engine_data_fetched.emit(tab_name, data)
                    
                elif tab_name == "🔥 板块热力":
                    data = thread_engine.get_hot_sectors(top_n=20)
                    self.sig_engine_data_fetched.emit(tab_name, data)
            except Exception as ex:
                logger.warning(f"⚠️ [DASHBOARD_ASYNC] Failed to fetch data for {tab_name}: {ex}")
                
            finally:
                gate.release()

        # 抛给后台常驻守护线程执行
        t = threading.Thread(
            target=async_fetch_task,
            args=(current_tab_text,),
            name=f"DashboardLoader_{current_tab_text[:4]}",
            daemon=True
        )
        try:
            t.start()
        except Exception:
            gate.release()
            logger.exception("[DASHBOARD_ASYNC] 无法启动刷新线程")

    def _refresh_alert_hub_table(self):
        table = self.tables.get("📡 市场预警")
        if not table: return
        
        alerts = self._hub_alerts[:] # 复制副本防止干扰
        
        # [NEW] 增加手动排序支持
        sort_col = getattr(table, '_sort_col', 0)
        sort_order = getattr(table, '_sort_order', Qt.SortOrder.DescendingOrder)
        
        def _get_sort_key(a):
            if sort_col == 0: return a.get('ts', a.get('timestamp', ''))
            if sort_col == 1: return a.get('grade', 'B')
            if sort_col == 2: return a.get('type', '')
            if sort_col == 3: return a.get('content', '')
            if sort_col == 4: 
                v = a.get('metadata', {}).get('count', a.get('count', 0))
                try: return int(v) if str(v).isdigit() else 0
                except: return 0
            if sort_col == 5: return str(a.get('metadata', {}).get('codes', []))
            return 0
            
        alerts.sort(key=_get_sort_key, reverse=(sort_order == Qt.SortOrder.DescendingOrder))
        
        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False) # 🛡️ [FIX] 刷新期间强制关闭排序，确保 i 对齐 visual row
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        
        try:
            df_all = self._get_snapshot_df()
            table.setRowCount(len(alerts))
            for i, alert in enumerate(alerts):
                grade = alert.get('grade', 'B')
                ts = alert.get('ts', alert.get('timestamp', ''))
                type_str = alert.get('type', '')
                content = alert.get('content', '')
                
                metadata = alert.get('metadata', {})
                count = metadata.get('count', alert.get('count', '-'))
                codes = metadata.get('codes', alert.get('codes', []))
                
                # [MOD] 详情列展示优化：尝试将代码转为名称，并增强板块信息
                detail = ""
                if type_str == "MARKET_ALERT" and not codes:
                    top_sectors = metadata.get('top_sectors', [])
                    if top_sectors:
                        detail = "影响板块: " + ", ".join(top_sectors)
                        density = "Temp"
                    else:
                        density = str(count)
                        detail = ""
                else:
                    density = str(count)
                    # 尝试转换代码为 "名称(代码)" 格式
                    display_list = []
                    for c in codes[:8]: # 限制展示数量，避免撑爆单元格
                        if df_all is not None and c in df_all.index:
                            display_list.append(f"{df_all.loc[c, 'name']}({c})")
                        else:
                            display_list.append(c)
                    if len(codes) > 8: display_list.append("...")
                    detail = ",".join(display_list)
                    
                    # 修正 "其它" 板块显示
                    if "其它" in content and len(codes) > 0:
                        # 如果是其它板块，但在详情里有明确个股，这里可以保持 detail 为个股列表
                        pass
                
                self._fast_update_cell(table, i, 0, ts, data=alert) 
                self._fast_update_cell(table, i, 1, grade, data=alert)
                self._fast_update_cell(table, i, 2, type_str, data=alert)
                self._fast_update_cell(table, i, 3, content, data=alert)
                self._fast_update_cell(table, i, 4, density, data=alert)
                self._fast_update_cell(table, i, 5, detail, data=alert)
                
                # 视觉分级
                row_color = None
                if grade == 'S':
                    row_color = QColor("#4B0000") # 深红色背景
                elif grade == 'A':
                    row_color = QColor("#332200") # 深褐色
                
                if row_color:
                    for j in range(table.columnCount()):
                        item = table.item(i, j)
                        if item: item.setBackground(row_color)
                        
        finally:
            table.setSortingEnabled(was_sorting)
            table.blockSignals(False)
            table.setUpdatesEnabled(True)

    def _on_alert_cell_clicked(self, row, column):
        """[GUI] 单击预警行单元格事件，实现单击任意列瞬间联动第一个股票，不弹出详情弹窗"""
        table = self.tables.get("📡 市场预警")
        if not table: return
        
        # 保护：如果是表格后台刷新/更新期间，直接忽略
        if table.signalsBlocked(): return
        
        it = table.item(row, column)
        if not it: it = table.item(row, 0)
        if not it: return
        
        alert = it.data(self._ROLE_DATA)
        if not alert or not isinstance(alert, dict):
            # 尝试遍历当前行寻找有数据的 item
            for c in range(table.columnCount()):
                tmp_it = table.item(row, c)
                if tmp_it:
                    alert = tmp_it.data(self._ROLE_DATA)
                    if isinstance(alert, dict): break
            
            if not isinstance(alert, dict):
                if row < 0 or row >= len(self._hub_alerts): return
                alert = self._hub_alerts[row]
                
        if not isinstance(alert, dict): return
        
        metadata = alert.get('metadata', {})
        codes = metadata.get('codes', [])
        details = metadata.get('details', [])
        
        if not codes:
            codes = re.findall(r'\d{6}', alert.get('content', ''))
            
        if not codes: return
        
        first_code = codes[0]
        first_name = "-"
        df_all = self._get_snapshot_df()
        if df_all is not None and first_code in df_all.index:
            first_name = str(df_all.loc[first_code, 'name'])
        else:
            for d in details:
                if d.get('code') == first_code:
                    first_name = d.get('name', '-')
                    break
                    
        # 直接触发联动！
        self.code_clicked.emit(first_code, first_name)

    def _on_alert_selection_changed(self):
        """[GUI] 监听市场预警表格的选择变化（支持键盘上下翻页时自动联动第一个代码）"""
        table = self.tables.get("📡 市场预警")
        if not table or table.signalsBlocked(): return
        
        items = table.selectedItems()
        if not items: return
        
        # 获取当前选中的首个行
        row = items[0].row()
        if row >= 0:
            self._on_alert_cell_clicked(row, 0)

    def _on_alert_enter_pressed(self):
        """[GUI] 按下回车键时，模拟双击打开详情页"""
        table = self.tables.get("📡 市场预警")
        if not table: return
        
        row = table.currentRow()
        col = table.currentColumn()
        if row >= 0:
            if col < 0: col = 0
            self._on_alert_double_clicked(row, col)

    def _on_alert_double_clicked(self, row, column):
        """[GUI] 双击预警行，查看个股异动明细（如果是板块/内容列双击，则展示文本详情弹窗）"""
        table = self.tables.get("📡 市场预警")
        if not table: return
        
        # 1. 拦截“板块/内容”列双击，显示文本详情弹窗
        header = table.horizontalHeaderItem(column).text() if table.horizontalHeaderItem(column) else ""
        if header == "板块/内容":
            detail_item = table.item(row, column)
            detail = detail_item.text().strip() if detail_item else ""
            
            # 从单元格 data 或该行其他列的单元格中尝试提取代码与名称
            code, name = "-", "-"
            it = table.item(row, column)
            if not it: it = table.item(row, 0)
            if it:
                alert = it.data(self._ROLE_DATA)
                if not alert or not isinstance(alert, dict):
                    for c in range(table.columnCount()):
                        tmp_it = table.item(row, c)
                        if tmp_it:
                            alert = tmp_it.data(self._ROLE_DATA)
                            if isinstance(alert, dict): break
                
                if isinstance(alert, dict):
                    metadata = alert.get('metadata', {})
                    codes = metadata.get('codes', [])
                    if not codes:
                        codes = re.findall(r'\d{6}', alert.get('content', ''))
                    if codes:
                        code = codes[0]
                        df_all = self._get_snapshot_df()
                        if df_all is not None and code in df_all.index:
                            name = str(df_all.loc[code, 'name'])
            
            try:
                from signal_dashboard_panel import SignalDetailDialog
                dialog = SignalDetailDialog(code, name, "板块/内容", detail, self)
                dialog.exec()
            except Exception as e:
                logger.error(f"Failed to open SignalDetailDialog from alert: {e}")
            return
            
        # ⭐ [FIX] 从单元格 UserRole 中直接获取原始 alert 数据，解决排序/过滤导致的索引错位问题
        it = table.item(row, column) # 优先取当前点击列
        if not it: it = table.item(row, 0) # 兜底取首列
        if not it: return
        
        alert = it.data(self._ROLE_DATA)
        if not alert or not isinstance(alert, dict): 
            # 尝试遍历当前行寻找有数据的 item (部分列可能由于复用没来得及写 data)
            for c in range(table.columnCount()):
                tmp_it = table.item(row, c)
                if tmp_it:
                    alert = tmp_it.data(self._ROLE_DATA)
                    if isinstance(alert, dict): break
            
            if not isinstance(alert, dict):
                # 最后的兜底：如果 Role 数据缺失，尝试使用 legacy 索引（可能错位但能跑）
                if row < 0 or row >= len(self._hub_alerts): return
                alert = self._hub_alerts[row]
        metadata = alert.get('metadata', {})
        codes = metadata.get('codes', [])
        details = metadata.get('details', [])
        
        if not codes: 
            # 如果没有 codes，尝试从 content 中提取
            codes = re.findall(r'\d{6}', alert.get('content', ''))
            
        if not codes: return
        
        if not self._alert_detail_dialog:
            self._alert_detail_dialog = MarketAlertDetailDialog(self)
            self._alert_detail_dialog.code_clicked.connect(self.code_clicked)
            
        # [MOD] 注入当前行情快照（从多渠道尝试获取）
        df_all = self._get_snapshot_df()
            
        self._alert_detail_dialog.update_data(codes, df_snapshot=df_all, details=details)
        self._alert_detail_dialog.show()
        self._alert_detail_dialog.raise_()
        self._alert_detail_dialog.activateWindow()
        
        # 🎯 [NEW] 双击打开详情后自动选择第一行并切入焦点，可以直接键盘上下键查看联动
        if self._alert_detail_dialog.table.rowCount() > 0:
            self._alert_detail_dialog.table.clearSelection()
            self._alert_detail_dialog.table.selectRow(0)
        self._alert_detail_dialog.table.setFocus()

    def _refresh_decision_table(self, decisions: List[dict], force=False):
        table = self.tables.get("🌟 决策队列")
        if not table: return
        self._last_decisions = decisions
        
        # [🚀 ZERO-CPU DATA-SIGNATURE GATE] 极速指纹脏检查，数据不变瞬间秒退，彻底切断一切 Tab 切换卡顿与假死
        sig = self._compute_data_signature(decisions)
        if not force and getattr(table, '_last_sig', None) == sig:
            return
        table._last_sig = sig
        
        # [PERF] 阶段2：版本号脏检查
        if getattr(self, '_engine_ctrl', None):
            table._render_version = getattr(self._engine_ctrl, '_decision_render_version', 0)

        current_selection = None
        sel_items = table.selectedItems()
        if sel_items: 
            it = table.item(sel_items[0].row(), 7)
            if it: current_selection = it.data(self._ROLE_TEXT)

        sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
        sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())
        
        def _get_sort_key(d):
            if sort_col == 0: return d.get('created_at', '')
            if sort_col == 1: return d.get('priority', 0)
            if sort_col == 2: return d.get('kernel_action', '')
            if sort_col == 3: return d.get('kernel_size_pct', 0.0)
            if sort_col == 4: return d.get('kernel_confidence', 0.0)
            if sort_col == 5: return d.get('kernel_reject_code', '')
            if sort_col == 6: return d.get('status', '')
            if sort_col == 7: return d.get('code', '')
            if sort_col == 8: return d.get('name', '')
            if sort_col == 9: return d.get('signal_type', '')
            if sort_col == 10: return d.get('sector', '')
            if sort_col == 11: return d.get('current_price', 0.0)
            if sort_col == 12: return d.get('suggest_price', 0.0)
            if sort_col == 13: return d.get('pct_diff', 0.0)
            if sort_col == 14: return d.get('dff', 0.0)
            if sort_col == 15: return d.get('reason', '')
        decisions = sorted(decisions, key=_get_sort_key, reverse=(sort_order == Qt.SortOrder.DescendingOrder))
        
        # 稳定二次排序：确保重点关注的个股在任何情况下都在最顶层优先展示
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()
        is_fav = lambda x: 1 if x.get('code', '') in fav_mgr.favorite_stocks else 0
        decisions.sort(key=is_fav, reverse=True)

        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.setUpdatesEnabled(False)
        table.viewport().setUpdatesEnabled(False)  # [FIX] viewport 也在 setRowCount 前冻结
        table.setProperty("uniformItemSizes", True)
        table.setProperty("layoutAboutToBeChanged", True)
        table.blockSignals(True)

        if table.rowCount() != len(decisions):
            table.setRowCount(len(decisions))
            
        # [🚀 FAST SYNC UPDATE] 全量同步脏检查渲染：消除混合事件循环下 QTimer 堆积带来的假死
        try:
            for i in range(len(decisions)):
                d = decisions[i]
                self._fast_update_cell(table, i, 0, d.get('created_at', ''))
                
                prio = d.get('priority', 0)
                p_color = "#ff0000" if prio >= 75 else ("#ffaa00" if prio >= 60 else "#ffffff")
                self._fast_update_cell(table, i, 1, prio, color_key=p_color, numeric_val=prio)
                kernel_action = d.get('kernel_action', '')
                k_color = "#00ff88" if d.get('kernel_allowed') else "#ff8844"
                self._fast_update_cell(table, i, 2, kernel_action, color_key=k_color, bold=True)
                self._fast_update_cell(table, i, 3, f"{float(d.get('kernel_size_pct', 0) or 0):.0%}", numeric_val=d.get('kernel_size_pct', 0.0))
                self._fast_update_cell(table, i, 4, f"{float(d.get('kernel_confidence', 0) or 0):.2f}", numeric_val=d.get('kernel_confidence', 0.0))
                reject_code = d.get('kernel_reject_code', '')
                if not d.get('kernel_allowed'):
                    if not reject_code:
                        reject_code = "BLOCK"
                    # 双重保险：对于残留的英文代码进行本地中文简短转换
                    RISK_CN_SHORT = {
                        "CONSECUTIVE_LOSS_COOLDOWN": "连续亏损冷静期拦截",
                        "DAILY_LOSS_LIMIT_EXCEEDED": "每日亏损超限拦截",
                        "HIGH_EXTENSION_NO_CHASE": "超强拉升防追高拦截",
                        "NON_TRADING_SESSION": "非交易时间段拦截",
                        "BLACKLISTED_SYMBOL": "黑名单股票拦截",
                        "SIGNAL_EXPIRED": "信号过期失效",
                        "LOW_VOLUME_BLOCKED": "极度缩量拦截",
                        "BUY_DISABLED": "买入被全局禁用",
                        "LOW_CONFIDENCE": "置信度不足拦截",
                        "ALREADY_IN_TRADE": "已有持仓限制重复开仓",
                        "ADD_REQUIRES_POSITION": "加仓无底仓拦截",
                        "SINGLE_STOCK_EXPOSURE_EXCEEDED": "单股持仓限额超限",
                        "SECTOR_EXPOSURE_EXCEEDED": "单板块暴露限额超限",
                        "TOTAL_EXPOSURE_EXCEEDED": "总仓位暴露限额超限",
                        "RISK_REJECT": "风控拒绝",
                        "SIMULATION_BYPASS": "模拟测试绕过",
                        "BLOCK": "风控拦截",
                    }
                    if reject_code in RISK_CN_SHORT:
                        reject_code = RISK_CN_SHORT[reject_code]
                else:
                    reject_code = "OK"
                self._fast_update_cell(table, i, 5, reject_code, color_key=k_color)
                
                st_text = d.get('status', '待处理')
                st_color = "#00ff88" if '成交' in st_text else "#ffffff"
                self._fast_update_cell(table, i, 6, st_text, color_key=st_color)
                
                code = d.get('code', '')
                c_color = "#ffff00" if code.startswith('30') else "#00ffff"
                self._fast_update_cell(table, i, 7, code, color_key=c_color, bold=True)
                
                stock_name = d.get('name', '')
                is_fav_stock = code in fav_mgr.favorite_stocks
                display_name = f"⭐ {stock_name}" if is_fav_stock else stock_name
                self._fast_update_cell(table, i, 8, display_name, bold=is_fav_stock)
                
                self._fast_update_cell(table, i, 9, d.get('signal_type', ''))
                
                sec_name = d.get('sector', '')
                is_fav_sec = sec_name in fav_mgr.favorite_sectors
                display_sec = f"⭐ {sec_name}" if is_fav_sec else sec_name
                self._fast_update_cell(table, i, 10, display_sec, bold=is_fav_sec)
                self._fast_update_cell(table, i, 11, d.get('current_price', 0.0), numeric_val=d.get('current_price', 0.0))
                self._fast_update_cell(table, i, 12, d.get('suggest_price', 0.0), numeric_val=d.get('suggest_price', 0.0))
                
                pd_val = d.get('pct_diff', 0.0)
                pd_color = "#ff4444" if pd_val > 0 else ("#44ff44" if pd_val < 0 else "#ffffff")
                self._fast_update_cell(table, i, 13, f"{pd_val:+.2f}%", color_key=pd_color, numeric_val=pd_val)
                self._fast_update_cell(table, i, 14, d.get('dff', 0.0), numeric_val=d.get('dff', 0.0))
                self._fast_update_cell(table, i, 15, d.get('reason', ''))

                if '🐉' in d.get('reason', ''):
                    for col in range(table.columnCount()):
                        it_col = table.item(i, col)
                        if it_col is None:
                            continue
                        self._fast_update_cell(
                            table, i, col,
                            it_col.data(self._ROLE_TEXT) or '',
                            bg_key="gold_bg",
                            numeric_val=it_col.data(self._ROLE_NUMERIC)
                        )
        except Exception as e:
            logger.warning(f"[DECISION_REFRESH] render error: {e}")
        finally:
            table.viewport().setUpdatesEnabled(True)
            table.setUpdatesEnabled(True)
            if current_selection:
                for r in range(table.rowCount()):
                    it = table.item(r, 7)
                    if it and it.data(self._ROLE_TEXT) == current_selection:
                        table.selectRow(r)
                        break
            table.setSortingEnabled(was_sorting)
            table.blockSignals(False)
            table.setProperty("layoutAboutToBeChanged", False)
            table.viewport().update()

    def _refresh_dragon_table(self, dragons: List[dict], force=False):
        table = self.tables.get("🐉 龙头追踪")
        if not table: return
        self._last_dragons = dragons
        
        # [🚀 ZERO-CPU DATA-SIGNATURE GATE] 极速指纹脏检查，数据不变瞬间秒退，彻底切断一切 Tab 切换卡顿与假死
        sig = self._compute_data_signature(dragons)
        if not force and getattr(table, '_last_sig', None) == sig:
            return
        table._last_sig = sig
        
        # [PERF] 强制显示上限
        dragons = dragons[:200]

        if getattr(self, '_engine_ctrl', None):
            table._render_version = getattr(self._engine_ctrl, '_dragon_render_version', 0)

        current_selection = None
        sel_items = table.selectedItems()
        if sel_items:
            it = table.item(sel_items[0].row(), 1) # code col
            if it: current_selection = it.data(self._ROLE_TEXT)

        sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
        sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())

        def _get_sort_key(d):
            if sort_col == 0: return d.get('status_label', '')
            if sort_col == 1: return d.get('code', '')
            if sort_col == 2: return d.get('name', '')
            if sort_col == 3: return d.get('sector', '')
            if sort_col == 4: return d.get('current_pct', 0.0)
            if sort_col == 5: return d.get('cum_pct', 0.0)
            if sort_col == 6: return d.get('tracked_days', 0)
            if sort_col == 7: return d.get('consecutive_new_highs', 0)
            if sort_col == 8: return d.get('dff', 0.0)
            if sort_col == 9: return d.get('vwap', 0.0)
            if sort_col == 10: return d.get('last_update', '')
            if sort_col == 11: return d.get('tags', '')
        dragons = sorted(dragons, key=_get_sort_key, reverse=(sort_order == Qt.SortOrder.DescendingOrder))

        # 稳定二次排序：确保重点关注的个股在任何情况下都在最顶层优先展示
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()
        is_fav = lambda x: 1 if x.get('code', '') in fav_mgr.favorite_stocks else 0
        dragons.sort(key=is_fav, reverse=True)

        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.setUpdatesEnabled(False)
        table.viewport().setUpdatesEnabled(False)
        table.blockSignals(True)

        if table.rowCount() != len(dragons):
            table.setRowCount(len(dragons))
            
        code_to_row = {}

        # [🚀 FAST SYNC UPDATE] 全量同步脏检查渲染：消除混合事件循环下 QTimer 堆积带来的假死
        try:
            for i in range(len(dragons)):
                d = dragons[i]
                st_lbl = d.get('status_label', '')
                st_color = "#FFD700" if '龙' in st_lbl else ("#00ff00" if '候' in st_lbl else "#ffffff")
                self._fast_update_cell(table, i, 0, st_lbl, color_key=st_color)

                code = d.get('code', '')
                code_to_row[code] = i

                c_color = "#ffff00" if code.startswith('30') else "#00ffff"
                self._fast_update_cell(table, i, 1, code, color_key=c_color, bold=True)

                stock_name = d.get('name', '')
                is_fav_stock = code in fav_mgr.favorite_stocks
                display_name = f"⭐ {stock_name}" if is_fav_stock else stock_name
                self._fast_update_cell(table, i, 2, display_name, bold=('龙' in st_lbl) or is_fav_stock)

                sec_name = d.get('sector', '')
                is_fav_sec = sec_name in fav_mgr.favorite_sectors
                display_sec = f"⭐ {sec_name}" if is_fav_sec else sec_name
                self._fast_update_cell(table, i, 3, display_sec, bold=is_fav_sec)

                c_pct = d.get('current_pct', 0.0)
                cp_color = "#ff4444" if c_pct > 0 else ("#44ff44" if c_pct < 0 else "#ffffff")
                self._fast_update_cell(table, i, 4, f"{c_pct:+.2f}%", color_key=cp_color, numeric_val=c_pct)

                cum_pct = d.get('cum_pct', 0.0)
                cum_color = "#FFD700" if cum_pct > 5 else ("#ff4444" if cum_pct > 0 else "#ffffff")
                self._fast_update_cell(table, i, 5, f"{cum_pct:+.2f}%", color_key=cum_color, numeric_val=cum_pct)

                self._fast_update_cell(table, i, 6, d.get('tracked_days', 0), numeric_val=d.get('tracked_days', 0))

                nh_days = d.get('consecutive_new_highs', 0)
                nh_color = "#ff4500" if nh_days >= 3 else "#ffffff"
                self._fast_update_cell(table, i, 7, nh_days, color_key=nh_color, numeric_val=nh_days)

                dff = d.get('dff', 0.0)
                dff_color = "#00ff88" if dff > 0 else "#ffffff"
                self._fast_update_cell(table, i, 8, dff, color_key=dff_color, numeric_val=dff)
                self._fast_update_cell(table, i, 9, d.get('vwap', 0.0), numeric_val=d.get('vwap', 0.0))

                up_time = d.get('last_update', '')
                if len(up_time) > 19: up_time = up_time[11:19]
                self._fast_update_cell(table, i, 10, up_time)
                self._fast_update_cell(table, i, 11, d.get('tags', ''))

        except Exception as e:
            logger.warning(f"[DRAGON_REFRESH] render error: {e}")
        finally:
            table.viewport().setUpdatesEnabled(True)
            table.setUpdatesEnabled(True)
            if current_selection and current_selection in code_to_row:
                target_row = code_to_row[current_selection]
                table.selectRow(target_row)
            table.setSortingEnabled(was_sorting)
            table.blockSignals(False)
            table.viewport().update()

    def _refresh_sector_table(self, sectors: List[dict], force=False):
        table = self.tables.get("🔥 板块热力")
        if not table: return
        self._last_sectors = sectors
        
        # [🚀 ZERO-CPU DATA-SIGNATURE GATE] 极速指纹脏检查，数据不变瞬间秒退，彻底切断一切 Tab 切换卡顿与假死
        sig = self._compute_data_signature(sectors)
        if not force and getattr(table, '_last_sig', None) == sig:
            return
        table._last_sig = sig
        
        # [PERF] 强制显示上限
        sectors = sectors[:100]
        
        if getattr(self, '_engine_ctrl', None):
            table._render_version = getattr(self._engine_ctrl, '_sector_render_version', 0)

        current_selection = None
        sel_items = table.selectedItems()
        if sel_items: 
            it = table.item(sel_items[0].row(), 0)
            if it: current_selection = it.data(self._ROLE_TEXT)

        sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
        sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())
        
        def _get_sort_key(s):
            if sort_col == 0: return s.get('name', '')
            if sort_col == 1: return s.get('heat_score', 0.0)
            if sort_col == 2: return s.get('bidding_score', 0.0)
            if sort_col == 3: return s.get('sector_type', '')
            if sort_col == 4: return s.get('leader_code', '')
            if sort_col == 5: return s.get('leader_name', '')
            if sort_col == 6: return s.get('leader_change_pct', 0.0)
            if sort_col == 7: return s.get('follow_ratio', 0.0)
            if sort_col == 8: return s.get('follower_detail', '')
            if sort_col == 9: return s.get('updated_at', '')
        sectors = sorted(sectors, key=_get_sort_key, reverse=(sort_order == Qt.SortOrder.DescendingOrder))
        
        # 稳定二次排序：确保重点关注的板块在任何情况下都在最顶层优先展示
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()
        is_fav = lambda x: 1 if x.get('name', '') in fav_mgr.favorite_sectors else 0
        sectors.sort(key=is_fav, reverse=True)

        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.setUpdatesEnabled(False)
        table.setProperty("uniformItemSizes", True)
        table.setProperty("layoutAboutToBeChanged", True)
        table.blockSignals(True)
        table.verticalHeader().setUpdatesEnabled(False)
        table.horizontalHeader().setUpdatesEnabled(False)
        vp = table.viewport()
        vp.setUpdatesEnabled(False)

        try:
            if table.rowCount() != len(sectors):
                table.setRowCount(len(sectors))

            for i, s in enumerate(sectors):
                sec_name = s.get('name', '')
                is_fav_sec = sec_name in fav_mgr.favorite_sectors
                display_name = f"⭐ {sec_name}" if is_fav_sec else sec_name
                self._fast_update_cell(table, i, 0, display_name, bold=True)
                
                heat = s.get('heat_score', 0.0)
                h_color = "#ff0000" if heat >= 40 else "#ffffff"
                self._fast_update_cell(table, i, 1, heat, color_key=h_color, numeric_val=heat)
                self._fast_update_cell(table, i, 2, s.get('bidding_score', 0.0), numeric_val=s.get('bidding_score', 0.0))
                
                type_str = s.get('sector_type', '跟随')
                res_tag = s.get('resonance_tag', '')
                merged_type = f"{type_str} | {res_tag}" if res_tag else type_str
                t_color = "#FF4500" if res_tag else ("#ff4444" if '强攻' in type_str else ("#ffaa00" if '蓄势' in type_str else "#ffffff"))
                t_bg = "alert_bg" if res_tag else None
                self._fast_update_cell(table, i, 3, merged_type, color_key=t_color, bg_key=t_bg, bold=bool(res_tag))

                leader_code = s.get('leader_code', '')
                self._fast_update_cell(table, i, 4, leader_code)
                
                leader_name = s.get('leader_name', '')
                if leader_code in fav_mgr.favorite_stocks:
                    leader_name = f"⭐ {leader_name}"
                self._fast_update_cell(table, i, 5, leader_name)
                
                l_pct = s.get('leader_change_pct', 0.0)
                lp_color = "#ff4444" if l_pct > 0 else "#ffffff"
                self._fast_update_cell(table, i, 6, f"{l_pct:+.2f}%", color_key=lp_color, numeric_val=l_pct)

                self._fast_update_cell(table, i, 7, s.get('follow_ratio', 0.0), numeric_val=s.get('follow_ratio', 0.0))
                self._fast_update_cell(table, i, 8, s.get('follower_detail', ''), data=s)
                self._fast_update_cell(table, i, 9, s.get('updated_at', ''))

            if current_selection:
                for r in range(table.rowCount()):
                    it = table.item(r, 0)
                    if it and it.data(self._ROLE_TEXT) == current_selection:
                        table.selectRow(r)
                        break
        finally:
            vp.setUpdatesEnabled(True)
            vp.update()
            table.horizontalHeader().setUpdatesEnabled(True)
            table.verticalHeader().setUpdatesEnabled(True)
            table.setSortingEnabled(was_sorting)
            table.blockSignals(False)
            table.setUpdatesEnabled(True)

    def _refresh_strategic_table(self, trends: List[dict], force=False):
        table = self.tables.get("🌐 战略趋势")
        if not table: return
        self._last_trends = trends
        
        # [🚀 ZERO-CPU DATA-SIGNATURE GATE] 极速指纹脏检查，数据不变瞬间秒退，彻底切断一切 Tab 切换卡顿与假死
        sig = self._compute_data_signature(trends)
        if not force and getattr(table, '_last_sig', None) == sig:
            return
        table._last_sig = sig

        # [PERF] 强制显示上限，防止数据爆炸导致 GUI 卡死
        trends = trends[:100]
        
        if getattr(self, '_engine_ctrl', None):
            table._render_version = getattr(self._engine_ctrl, '_strategic_render_version', 0)

        current_selection = None
        sel_items = table.selectedItems()
        if sel_items:
            it = table.item(sel_items[0].row(), 1)
            if it: current_selection = it.data(self._ROLE_TEXT)

        sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
        sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())

        def _get_sort_key(t):
            if sort_col == 0: return t.get('trend_type', '')
            if sort_col == 1: return t.get('code', '')
            if sort_col == 2: return t.get('name', '')
            if sort_col == 3: return str(t.get('stage_label', '')) # 使用 label 排序
            if sort_col == 4: return t.get('sector', '')
            if sort_col == 5: return t.get('score', 0.0)
            if sort_col == 6: return t.get('upper_score', 0.0)
            if sort_col == 7: return t.get('resonance', 0.0)
            if sort_col == 8: return t.get('updated_at', '')
            if sort_col == 9: return t.get('reason', '')
        trends = sorted(trends, key=_get_sort_key, reverse=(sort_order == Qt.SortOrder.DescendingOrder))

        # 稳定二次排序：确保重点关注的个股在任何情况下都在最顶层优先展示
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()
        is_fav = lambda x: 1 if x.get('code', '') in fav_mgr.favorite_stocks else 0
        trends.sort(key=is_fav, reverse=True)

        # [PERF] 极致锁定：停止一切布局重绘
        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        table.verticalHeader().setUpdatesEnabled(False)
        table.horizontalHeader().setUpdatesEnabled(False)
        vp = table.viewport()
        vp.setUpdatesEnabled(False)

        try:
            if table.rowCount() != len(trends):
                table.setRowCount(len(trends))

            # [PERF] 建立快速索引
            code_to_row = {}
            for i, t in enumerate(trends):
                self._fast_update_cell(table, i, 0, t.get('trend_type', ''))

                code = t.get('code', '')
                code_to_row[code] = i
                c_color = "#00ffff" if not code.startswith('30') else "#ffff00"
                self._fast_update_cell(table, i, 1, code, color_key=c_color, bold=True)

                stock_name = t.get('name', '')
                is_fav_stock = code in fav_mgr.favorite_stocks
                display_name = f"⭐ {stock_name}" if is_fav_stock else stock_name
                self._fast_update_cell(table, i, 2, display_name, bold=is_fav_stock)

                self._fast_update_cell(table, i, 3, t.get('stage', ''))

                sec_name = t.get('sector', '')
                is_fav_sec = sec_name in fav_mgr.favorite_sectors
                display_sec = f"⭐ {sec_name}" if is_fav_sec else sec_name
                self._fast_update_cell(table, i, 4, display_sec, bold=is_fav_sec)

                sc = t.get('score', 0.0)
                sc_color = "#ff0000" if sc > 80 else ("#ffaa00" if sc > 60 else "#ffffff")
                self._fast_update_cell(table, i, 5, sc, color_key=sc_color, numeric_val=sc)
                self._fast_update_cell(table, i, 6, t.get('upper_score', 0.0), numeric_val=t.get('upper_score', 0.0))
                self._fast_update_cell(table, i, 7, t.get('resonance', 0.0), numeric_val=t.get('resonance', 0.0))

                self._fast_update_cell(table, i, 8, t.get('updated_at', ''))
                # [PERF] 限制长文本长度，防止渲染卡顿
                reason_str = str(t.get('reason', ''))
                if len(reason_str) > 100: reason_str = reason_str[:100] + "..."
                self._fast_update_cell(table, i, 9, reason_str)

            # [PERF] O(1) 快速恢复选中态
            if current_selection and current_selection in code_to_row:
                target_row = code_to_row[current_selection]
                table.selectRow(target_row)
                    
        finally:
            # [PERF] 恢复布局并触发一次性刷新
            vp.setUpdatesEnabled(True)
            table.verticalHeader().setUpdatesEnabled(True)
            table.horizontalHeader().setUpdatesEnabled(True)
            table.setSortingEnabled(was_sorting)
            table.blockSignals(False)
            table.setUpdatesEnabled(True)
            table.viewport().update()

    def _on_signal_received(self, event: BusEvent):
        """[BACKGROUND THREAD] state overwrite + dirty keys set"""
        if not event or not event.payload: 
            return # 🛡️ 防御空事件
        
        code = event.payload.get('code')
        if code:
            # 细粒度 State-Key：以 (事件类型, 个股代码, 形态子类型) 为唯一键，绝对防止误覆盖不同形态的信号！
            p = str(event.payload.get('pattern', event.payload.get('subtype', '')) or '').lower()
            key = (event.event_type, code, p)
        else:
            # 兜底键值防止无股码的通知类信号被物理覆盖
            key = (event.event_type, id(event), '')

        now = time.time()
        with self._state_lock:
            if not self._accept_events:
                return
            self._event_state[key] = event
            self._dirty_keys.add(key)
            self._state_timestamps[key] = now
            self._state_timestamps.move_to_end(key)

    def _consume_incoming_events(self):
        """Bounded eviction runs even when no new signals arrive."""
        now = time.time()
        events = []
        with self._state_lock:
            for _ in range(64):
                if not self._state_timestamps:
                    break
                key, timestamp = next(iter(self._state_timestamps.items()))
                if now - timestamp <= self._state_ttl_seconds:
                    break
                self._state_timestamps.pop(key, None)
                self._event_state.pop(key, None)
                self._dirty_keys.discard(key)
            for _ in range(min(self._max_render_per_frame, len(self._dirty_keys))):
                key = self._dirty_keys.pop()
                event = self._event_state.get(key)
                if event is not None:
                    events.append(event)
        for event in events:
            try:
                self._safe_process_event(event)
            except Exception:
                logger.exception('[GUI] render error')
        # 低功耗或无事件空闲时动态降频，有事件到达时维持 100ms 瞬时消费
        try:
            if events or self._dirty_keys:
                desired_ev_ms = 100
            else:
                from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                desired_ev_ms = int(_pmb_ms(100, 1000, 5000))
                if not self.isVisible():
                    desired_ev_ms = max(desired_ev_ms, 2000)
            if self._event_consume_timer.interval() != desired_ev_ms:
                self._event_consume_timer.setInterval(desired_ev_ms)
        except Exception:
            pass

    @property
    def _incoming_event_queue(self):
        """[COMPATIBILITY] 完美将背压监控映射到有序脏字典长度，实现跨模块物理解耦与安全自愈"""
        return self._dirty_keys


    def _show_alert_banner(self, msg):
        """[GUI THREAD] 显示滚动横幅"""
        self.alert_banner.setText(f" 🔔 {msg} ")
        self.alert_banner.setVisible(True)
        self._banner_timer.start(10000) # 10秒后消失
        
        # [NEW] 语音预警 - 针对止损破位类高风险预警，使用合规 send_alert 避免非法 force 参数与 priority=0 挤爆队列
        try:
            code_match = re.search(r'(?<!\d)(\d{6})(?!\d)', str(msg or ""))
            code_key = code_match.group(1) if code_match else None
            if any(kw in msg for kw in ["止损", "平仓", "破位", "跌破", "崩溃", "极速离场"]):
                get_alert_manager().send_alert(
                    f"警告！{msg}！请立即果断卖出止损离场！",
                    priority=1,
                    key=code_key or "BANNER_RISK",
                    cooldown=60,
                )
            else:
                get_alert_manager().send_alert(
                    msg,
                    priority=2,
                    key=code_key or "BANNER",
                    cooldown=120,
                )
        except Exception as e:
            logger.debug(f"Speak failed: {e}")

    def _categorize_and_count(self, event: BusEvent, increment: bool = True):
        delta = 1 if increment else -1
        payload = event.payload
        if not payload: return
        
        # [🛡️ FIX] 增加防御性，确保 p 和 d 始终是有效字符串
        p = str(payload.get('pattern', payload.get('subtype', '')) or '').lower()
        d = str(payload.get('detail', payload.get('message', '')) or '').lower()
        
        if not hasattr(event, '_cached_cats'):
            cats = set()
            # [REVERTED] 恢复重叠多重标签
            for cat_key, keywords in CATEGORY_MAP.items():
                if not keywords: continue
                if any(str(x).lower() in p or str(x).lower() in d for x in keywords):
                    # 映射内部 key
                    if cat_key == "突破加速": cats.add("breakout")
                    elif cat_key == "卖点预警": cats.add("risk")
                    elif cat_key == "结构破位": cats.add("breakdown")
                    elif cat_key == "跟单信号": cats.add("follow")
                    elif cat_key == "买入机会": cats.add("bull")
                    elif cat_key == "V型反转": cats.add("v_reversal")
            
            if not cats: cats.add("other")
            event._cached_cats = cats
            
        for cat in event._cached_cats:
            if self._stats_counters and cat in self._stats_counters: 
                self._stats_counters[cat] += delta
        
        if self._stats_counters:
            if "breakout" in event._cached_cats: self._stats_counters["bull"] += delta
            if "risk" in event._cached_cats or "breakdown" in event._cached_cats: self._stats_counters["bear"] += delta

        # [NEW] 统计信号类型用于下拉框
        raw_type = str(payload.get('pattern', payload.get('subtype', 'ALERT')) or 'ALERT').lower()
        matched_type = "ALERT"
        if SIGNAL_TYPE_KEYWORDS:
            for eng_key, keywords in SIGNAL_TYPE_KEYWORDS.items():
                if not keywords: continue
                if any(str(kw).lower() in raw_type for kw in keywords):
                    matched_type = eng_key
                    break
        
        self._signal_type_counts[matched_type] = max(0, self._signal_type_counts.get(matched_type, 0) + delta)
        self._signal_type_counts["ALL"] = max(0, self._signal_type_counts["ALL"] + delta)
        
        # One pending scan per batch, including removals; never one timer per signal.
        if self._accept_events and not self._type_filter_timer.isActive():
            self._type_filter_timer.start(100)

    def _safe_process_event(self, event: BusEvent):
        """[GUI THREAD] 线程安全地接管总线事件，先更新内存统计，再将 UI 更新推入缓冲"""
        try:
            if hasattr(self, '_event_consume_timer') and self._event_consume_timer.interval() > 100:
                self._event_consume_timer.setInterval(100)
            # [GUI THREAD] 处理市场预警事件的所有 UI 逻辑、数据去重及定时器，彻底消除跨线程 QTimer 冲突与数据竞争
            if event.event_type == SignalBus.EVENT_MARKET_ALERT:
                payload = event.payload
                content = payload.get('content') or payload.get('message', '')
                metadata = payload.get('metadata', {})
                codes = sorted(metadata.get('codes', []))
                
                # 聚合去重逻辑：如果“内容”和“个股名单”完全一致，则剔除旧的，只保留最新的（置顶）
                idx_to_remove = -1
                for i, old in enumerate(self._hub_alerts):
                    if (old.get('content') or old.get('message', '')) == content:
                        old_metadata = old.get('metadata', {})
                        old_codes = sorted(old_metadata.get('codes', []) or [])
                        if old_codes == codes:
                            idx_to_remove = i
                            break
                
                if idx_to_remove != -1:
                    self._hub_alerts.pop(idx_to_remove)

                self._hub_alerts.insert(0, payload)
                if len(self._hub_alerts) > 100: 
                    self._hub_alerts.pop()
                
                # 驱动横幅播报
                grade = payload.get('grade', 'B')
                # logger.info(f"🔔 [DASHBOARD] Received Market Alert: {content} (Grade={grade})")
                
                if grade in ['S', 'A'] and content:
                    self.sig_show_banner.emit(str(content))
                
                # 记录历史 (使用 QTimer 1.5s 防抖节流定时器进行合并写入，防范高频 IO 冲突与无效写盘)
                self._alert_save_timer.start(1500)

                # 如果当前就驻留在“📡 市场预警”标签页，则立即刷新该表实现秒级即时反馈
                if self.tabs.tabText(self.tabs.currentIndex()) == "📡 市场预警":
                    self._refresh_alert_hub_table()

                # 联动全部：将预警消息转化为“虚拟信号”注入主表
                codes_str = f" | {','.join(codes)}" if codes else ""
                virtual_payload = {
                    "code": "MARKET",
                    "name": "📊 市场预警",
                    "price": payload.get('temp', 0.0),
                    "action": grade,
                    "pattern": str(content),
                    "grade": grade,
                    "detail": f"Type: {payload.get('type', 'HUB')}{codes_str}"
                }
                # 物理重新发布到 UI 队列，确保出现在“全部信号”表中 (直接同步处理)
                self._safe_process_event(BusEvent(
                    event_type=SignalBus.EVENT_PATTERN,
                    timestamp=datetime.now(),
                    source="MarketHub",
                    payload=virtual_payload
                ))

            # 1. 立即更新内存统计与计数 (满足实时性)
            self._process_event(event, update_ui=False)
            
            # 2. 推入 UI 更新缓冲 (满足稳定性)
            with self._data_lock: # ⭐ [FIX] 使用锁保护缓冲区写入
                self._table_update_buffer.append(event)
            
            # 3. 动态触发 200ms 微批处理，切断大量信号堆积导致的 3s 卡顿
            if not getattr(self, '_batch_timer', None) or not self._batch_timer.isActive():
                self._batch_timer.start(200)
        except Exception as e:
            logger.error(f"Error in _safe_process_event: {e}")

    def _process_batch_signals(self):
        """批量处理 UI 更新，确保滚动条稳定"""
        if self._dashboard_refresh_running:
            # 保留缓冲区，重建结束后再按原有微批次追加。
            return
        if not self._table_update_buffer:
            return
        
        # [🚀 极致性能] 非阻塞锁获取，避免 UI 线程在重负载期间因等待锁而产生丢帧
        if not self._data_lock.acquire(blocking=False):
            # 如果背景线程正在大量写入缓冲区，UI 线程避让并推迟 500ms 重试
            QTimer.singleShot(500, self._process_batch_signals)
            return

        try:
            events_raw = self._table_update_buffer[:32]
            del self._table_update_buffer[:len(events_raw)]
        finally:
            self._data_lock.release()
        
        if not events_raw: return
        
        # ⚡ [FIX] 移除此处的批次内按股票代码去重！
        # 如果同一个股票在3秒内同时触发"跟单"与"破位"，较早的跨分类信号若被去重丢弃，会导致某分类卡片统计增加了但表格中永远不出现该行的严重Bug。
        # 去重下放至 _insert_row 内部，针对每个子分类表格进行精准的独立覆盖更新。
        events_to_process = events_raw

        # 记录当前各表格的滚动状态
        scroll_states = {}
        for name, table in self.tables.items():
            # ⚡ [PERF] 批量禁用更新、信号和排序全家桶，提升性能
            table.setUpdatesEnabled(False)
            table.blockSignals(True)
            
            scroll_states[name] = {
                'value': table.verticalScrollBar().value(),
                'at_top': table.verticalScrollBar().value() == 0,
                'selected': [(r.topRow(), r.bottomRow()) for r in table.selectedRanges()],
                'sorting': table.isSortingEnabled() # 记录排序状态
            }
            # [FIX] 在大批量插入期间，必须全局禁用排序，否则在 setItem 时仍然有 O(N*logN) 的触发或者布局更新
            table.setSortingEnabled(False)
        
        # 批量插入
        self._is_updating_ui = True
        batch_start = time.perf_counter()
        processed_count = 0
            
        try:
            for event in events_to_process:
                self._append_to_tables(event)
                processed_count += 1
                if time.perf_counter() - batch_start >= 0.02:
                    break
        finally:
            with self._data_lock:
                self._table_update_buffer[:0] = events_to_process[processed_count:]
                has_pending = bool(self._table_update_buffer)
            current_tab_text = self.tabs.tabText(self.tabs.currentIndex())
            for name, table in self.tables.items():
                state = scroll_states.get(name)
                # [PERF] ENGINE TABS 不接收信号插入，自有一套排序刷新逻辑
                if name not in ["🌟 决策队列", "🐉 龙头追踪", "🔥 板块热力", "🌐 战略趋势"]:
                    # [STEP-2 FIX] 仅对当前可见的 Tab 执行实时排序，不可见 Tab 标记为“需要排序”
                    if name == current_tab_text and (not has_pending or time.monotonic() - getattr(self, '_last_signal_sort_ts', 0) >= 0.25):
                        sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
                        sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())
                        self._queue_visible_sort(table)
                        self._last_signal_sort_ts = time.monotonic()
                        table._needs_sort = True
                    else:
                        table._needs_sort = True # 标记脏位，切回来时再排
                    
                    table.horizontalHeader().setSectionsClickable(True)
                        
                table.blockSignals(False)
                table.setUpdatesEnabled(True)
                # [PERF] Interactive 模式下不再需要每次限制列宽
                table.viewport().update()
                
            self._is_updating_ui = False
            
        # 恢复/修正滚动位置
        for name, table in self.tables.items():
            state = scroll_states.get(name)
            if not state: continue
            
            # [MOD] 逻辑：
            # 1. 如果用户之前就在顶部(at_top=True)，则继续保持在顶部(0位置)，此时能看到最新冒出来的信号
            # 2. 如果用户之前正在往下翻看旧数据(at_top=False)，则向下偏移新插入的行数，以保持视窗内原来的内容不动
            if state['at_top']:
                table.verticalScrollBar().setValue(0)
            else:
                new_val = state['value'] + processed_count
                table.verticalScrollBar().setValue(new_val)

        # [NEW] 批量插入后立即触发统计重算，消除统计更新滞后的体感
        self._update_stats_display()
        if has_pending:
            self._batch_timer.start(16)

    def _process_event(self, event: BusEvent, update_ui=True):
        payload = event.payload

        if event.event_type == SignalBus.EVENT_STRATEGIC_TREND:
            self._cached_strategic_trends = payload.get('trends', [])
            _st_table = self.tables.get("🌐 战略趋势")
            if _st_table: _st_table._render_version = -1
            return

        # [MOD] 处理市场预警事件
        if event.event_type == SignalBus.EVENT_MARKET_ALERT:
            if update_ui and self.tabs.tabText(self.tabs.currentIndex()) == "📡 市场预警":
                self._refresh_alert_hub_table()
            return


        code = payload.get('code', '')
        # 🛡️ [GUARD] 必须有有效的股票代码才处理，防止空信号进入列表 (放行虚拟代码 MARKET)
        if not (isinstance(code, str) and (code.isdigit() and len(code) == 6 or code == "MARKET")): return
        
        self._all_events.append(event)
        # At the 5,000-event limit append+pop keeps the length unchanged.
        self._cached_signal_query_counts = None
        self._categorize_and_count(event, increment=True)
        if len(self._all_events) > 5000:
            self._categorize_and_count(self._all_events.pop(0), increment=False)
        
        sector = payload.get('sector', '其它')
        with self._data_lock: # ⭐ [FIX] 使用锁保护统计数据更新
            if sector: self._sector_heat[sector] = self._sector_heat.get(sector, 0) + 1
            if code not in self._stock_stats: self._stock_stats[code] = {"count": 0, "name": payload.get('name', '')}
            self._stock_stats[code]["count"] += 1

        if update_ui: self._append_to_tables(event)

    def _append_to_tables(self, event: BusEvent):
        if self._dashboard_refresh_running:
            # 全量重建期间不与尚未完成的表格写入交错；本事件已进入 _all_events。
            self._dashboard_refresh_pending = True
            return

        self._refresh_signal_dates(event.timestamp.date().isoformat())
        if not self._signal_matches_query(event):
            return
        payload = event.payload
        code = payload.get('code', '')
        name = payload.get('name', '')
        
        # 🛡️ [FIX] 核心 code 必须有，name 缺失则兜底，不再暴力 return 阻断显示
        if not code:
            return 
        if not name:
            name = code

        pattern = payload.get('pattern', payload.get('subtype', 'ALERT'))
        detail = payload.get('detail', payload.get('message', ''))
        score = payload.get('score', 0.0)
        if pd.isna(score) or score is None:
            score = 0.0
            
        grade = str(payload.get('grade', '') or '')
        time_str = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
        count = self._stock_stats.get(code, {}).get("count", 1)
        
        # 1. 全部信号
        self._insert_row(self.tables["全部信号"], time_str, code, name, pattern, detail, count, score, grade, payload)
        
        # 2. 分类信号 
        matched_cats = 0
        for cat, patterns in CATEGORY_MAP.items():
            if any(p.lower() in pattern.lower() or p.lower() in detail.lower() for p in patterns):
                self._insert_row(self.tables[cat], time_str, code, name, pattern, detail, count, score, grade, payload)
                matched_cats += 1
        
        # 3. 未命中任何关键分类的归入其它
        if matched_cats == 0:
            self._insert_row(self.tables["其它信号"], time_str, code, name, pattern, detail, count, score, grade, payload)
        

    def _get_pattern_color(self, pattern, detail, grade=""):
        if grade == "极高":
            if "⚠️" in pattern or "SELL" in pattern or "破位" in detail: 
                return "#ff00ff"
            return "#FFD700"
            
        if "BUY2" in detail or "黄金坑" in detail:
            return "#FFD700"  # 金色高亮黄金坑回调买点
            
        if "[重点]" in detail or "[重点]" in pattern: 
            return "#FFD700"
        if "SELL" in pattern or "风险" in detail or "破位" in detail: 
            return "#00ff00"
        if "BUY" in pattern or "突破" in detail or any(kw in detail for kw in ["上涨", "反转", "抢筹"]): 
            return "#ff4444"
        if "跟单" in detail: 
            return "#FFD700"
        return "#ffffff"

    def _get_item_color(self, pattern, detail, grade=""):
        color_str = self._get_pattern_color(pattern, detail, grade)
        return self._colors.get(color_str, self._colors["#ffffff"])

    def _insert_row(self, table, time_str, code, name, pattern, detail, count, score, grade='', payload=None):
        was_sorting = table.isSortingEnabled()
        if was_sorting:
            table.setSortingEnabled(False)
        try:
            # 🔍 [PERF] O(1) 查找现有行索引
            table_cache = self._row_cache.setdefault(table, {})
            cache_key = (time_str[:10], code)
            existing_row = -1
            if self.fold_check.isChecked():
                old_meta = table_cache.get(cache_key)
                if old_meta:
                    try:
                        # 兼容旧版本直接存 Item 的情况
                        old_item = old_meta['item'] if isinstance(old_meta, dict) else old_meta
                        existing_row = table.row(old_item)
                    except (RuntimeError, Exception): 
                        pass 
            if existing_row >= 0:
                previous_time = table.item(existing_row, 0)
                if previous_time and previous_time.text() > time_str:
                    return
            
            # [A1] insertRow(0) → appendRow (O(1) 尾部追加)
            new_row = existing_row
            if new_row < 0:
                new_row = table.rowCount()
                table.insertRow(new_row)
            
            # 🛡️ [CAPPING] 限制表格总长度
            max_rows = 5000
            if table.rowCount() > max_rows:
                # 始终移除物理上的第一行
                rem_row_idx = 0
                rem_item = table.item(rem_row_idx, 2)
                if rem_item:
                    rem_time = table.item(rem_row_idx, 0)
                    table_cache.pop((rem_time.text()[:10] if rem_time else '', rem_item.text()), None)
                table.removeRow(rem_row_idx)
                new_row = table.rowCount() - 1 

            # 形态/信号 (中文化展示)
            display_pattern = pattern
            for eng_key, keywords in SIGNAL_TYPE_KEYWORDS.items():
                if any(kw.lower() in pattern.lower() for kw in keywords):
                    display_pattern = SIGNAL_TYPE_MAP.get(eng_key, pattern)
                    break
            
            p_item = QTableWidgetItem(display_pattern)
            p_item.setData(Qt.ItemDataRole.UserRole, pattern)
            
            grade_item = QTableWidgetItem(grade)
            grade_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if grade in ['S', 'A']:
                color_key = "#ff0000" if grade=='S' else "#ffaa00"
                grade_item.setForeground(self._brushes.get(color_key, QBrush(self._colors.get(color_key))))
                f = grade_item.font(); f.setBold(True); grade_item.setFont(f)

            # 核心列 (存入缓存)
            from global_favorites import GlobalFavoriteManager
            fav_mgr = GlobalFavoriteManager()
            is_fav_stock = code in fav_mgr.favorite_stocks
            
            is_alerted = get_alert_manager().is_alerted(code)
            display_name = f"🔔{name}" if is_alerted else name
            if is_fav_stock and not display_name.startswith("⭐"):
                display_name = f"⭐ {display_name}"
            alert_bg = self._brushes.get("alert_bg", QBrush(QColor("#4B0082")))
            alert_fg = self._colors.get("#ffffff") if is_alerted else None
            
            code_item = QTableWidgetItem(code)
            
            # [A2] search_blob 预计算并存入 item
            sector = payload.get('sector', '') if payload else ''
            search_blob = f"{code} {name} {pattern} {display_pattern} {detail} {sector}".lower()
            code_item.setData(self._ROLE_SEARCH_BLOB, search_blob)
            
            table_cache[cache_key] = {
                'item': code_item, 
                'search_blob': search_blob,
                'pattern_raw': pattern
            }

            name_item = QTableWidgetItem(display_name)
            if payload:
                name_item.setData(Qt.ItemDataRole.UserRole, payload.get('sector', ''))

            table.setItem(new_row, 0, QTableWidgetItem(time_str))
            table.setItem(new_row, 1, grade_item)
            table.setItem(new_row, 2, code_item)
            table.setItem(new_row, 3, name_item)
            table.setItem(new_row, 4, p_item) 
            table.setItem(new_row, 5, QTableWidgetItem(detail))
            table.setItem(new_row, 6, NumericTableWidgetItem(str(count)))
            table.setItem(new_row, 7, NumericTableWidgetItem(str(int(score))))
            
            # 搜索隐藏逻辑 (使用 blob 代替逐个 item 访问)
            search_text = self.search_input.text().strip().lower()
            table.setRowHidden(new_row, bool(search_text and search_text not in search_blob))
            
            color = self._get_item_color(pattern, detail, grade)
            if is_alerted: color = alert_fg
            
            for i in [0, 2, 3, 4, 5, 6, 7]:
                it = table.item(new_row, i)
                if it: 
                    it.setForeground(color)
                    if is_alerted: it.setBackground(alert_bg)
            
            # [NEW] 重点信号行高亮与致命风控止损行特殊高亮
            is_risk_stop = False
            if any(kw in pattern or kw in detail for kw in ["止损", "平仓", "崩塌", "破位", "极速离场", "大周期崩溃", "跌破"]):
                is_risk_stop = True
                
            is_priority_bg = False
            priority_bg_brush = None
            
            if is_risk_stop:
                risk_bg = self._brushes.get("risk_bg", QBrush(QColor("#8B0000"))) # 深红底
                is_priority_bg = True
                priority_bg_brush = risk_bg
                for i in range(table.columnCount()):
                    it = table.item(new_row, i)
                    if it:
                        it.setBackground(risk_bg)
                        # 白字高亮加粗
                        it.setForeground(QColor("#ffffff"))
                        f = it.font()
                        f.setBold(True)
                        it.setFont(f)
            elif "[重点]" in detail or "[重点]" in pattern:
                highlight_bg = self._brushes.get("highlight_bg", QBrush(QColor(255, 127, 80, 50)))
                is_priority_bg = True
                priority_bg_brush = highlight_bg
                for i in range(table.columnCount()):
                    it = table.item(new_row, i)
                    if it: 
                        it.setBackground(highlight_bg)
                        if i in [2, 3]:
                            f = it.font()
                            f.setBold(True)
                            it.setFont(f)

            # [A4] 修复重复调用，闪烁新插入行
            self._flash_row(table, new_row, is_priority_bg, priority_bg_brush)
            
            # [FIX] 不要在这里执行 sortByColumn，这会导致每一行插入都重排一次
            # 如果是批量插入，排序会在 _process_batch_signals 恢复时进行一次全局排序
                
        finally: 
            if was_sorting and not table.isSortingEnabled():
                table.setSortingEnabled(True)

    def _flash_row(self, table, row, is_priority_bg=False, priority_bg_brush=None):
        try:
            if not table.isVisible():
                return
            items = [table.item(row, i) for i in range(table.columnCount())]
            if not items or not items[0]: return
            flash_bg = self._brushes.get("flash", QBrush(QColor(255, 255, 0, 60)))
            bg_brush = priority_bg_brush if is_priority_bg else self._brushes.get("transparent", QBrush(QColor(0, 0, 0, 0)))
            for item in items:
                if item:
                    item.setBackground(flash_bg)
                    self._pending_row_flashes[id(item)] = (item, bg_brush)
            if not self._row_flash_timer.isActive():
                self._row_flash_timer.start(800)
        except: pass

    def _reset_row_flashes(self):
        pending, self._pending_row_flashes = self._pending_row_flashes, {}
        for item, brush in pending.values():
            try:
                item.setBackground(brush)
            except RuntimeError:
                pass

    def _refresh_all_tables(self):
        """准备全量刷新；Qt 单元格填充分片执行，避免长时间占用 UI 事件循环。"""
        if self._dashboard_refresh_running:
            self._dashboard_refresh_pending = True
            return

        self._dashboard_refresh_running = True
        self._dashboard_refresh_pending = False
        active_sortings = {}
        self._dashboard_refresh_state = {
            'active_sortings': active_sortings,
            'jobs': [],
            'job_index': 0,
        }

        try:
            table_events = {name: [] for name in self.tables.keys()}
            fold_duplicates = self.fold_check.isChecked() if hasattr(self, 'fold_check') else False
            self._refresh_signal_dates()
            source_events = tuple(event for event in self._all_events if self._signal_matches_query(event))

            if fold_duplicates:
                table_events_map = {name: OrderedDict() for name in self.tables.keys()}
                for event in source_events:
                    payload = event.payload
                    code = payload.get('code', '')
                    if not code or event.event_type not in [SignalBus.EVENT_PATTERN, SignalBus.EVENT_ALERT, SignalBus.EVENT_RISK]:
                        continue

                    group_key = (event.timestamp.date().isoformat(), code)
                    previous = table_events_map["全部信号"].get(group_key)
                    if previous is None or previous.timestamp <= event.timestamp:
                        table_events_map["全部信号"].pop(group_key, None)
                        table_events_map["全部信号"][group_key] = event

                    pattern = str(payload.get('pattern', payload.get('subtype', 'ALERT')) or '').lower()
                    detail = str(payload.get('detail', payload.get('message', '')) or '').lower()
                    matched_cats = 0
                    for cat, keywords in CATEGORY_MAP.items():
                        if not keywords or cat not in table_events_map:
                            continue
                        if any(kw.lower() in pattern or kw.lower() in detail for kw in keywords):
                            previous = table_events_map[cat].get(group_key)
                            if previous is None or previous.timestamp <= event.timestamp:
                                table_events_map[cat].pop(group_key, None)
                                table_events_map[cat][group_key] = event
                            matched_cats += 1

                    if matched_cats == 0 and "其它信号" in table_events_map:
                        previous = table_events_map["其它信号"].get(group_key)
                        if previous is None or previous.timestamp <= event.timestamp:
                            table_events_map["其它信号"].pop(group_key, None)
                            table_events_map["其它信号"][group_key] = event

                for name in table_events:
                    if name in table_events_map:
                        table_events[name] = list(table_events_map[name].values())
            else:
                for event in source_events:
                    payload = event.payload
                    if event.event_type not in [SignalBus.EVENT_PATTERN, SignalBus.EVENT_ALERT, SignalBus.EVENT_RISK]:
                        continue
                    table_events["全部信号"].append(event)

                    pattern = str(payload.get('pattern', payload.get('subtype', 'ALERT')) or '').lower()
                    detail = str(payload.get('detail', payload.get('message', '')) or '').lower()
                    matched_cats = 0
                    for cat, keywords in CATEGORY_MAP.items():
                        if not keywords:
                            continue
                        if any(kw.lower() in pattern or kw.lower() in detail for kw in keywords):
                            if cat in table_events:
                                table_events[cat].append(event)
                                matched_cats += 1
                    if matched_cats == 0 and "其它信号" in table_events:
                        table_events["其它信号"].append(event)

            # 先准备行数与任务队列；实际创建 QTableWidgetItem 的工作留给短时分片。
            engine_tables = ["📋 每日操作指南", "🌟 决策队列", "🐉 龙头追踪", "🔥 板块热力", "🌐 战略趋势", "📡 市场预警"]
            for name, table in self.tables.items():
                active_sortings[name] = table.isSortingEnabled()
                table.setUpdatesEnabled(False)
                table.blockSignals(True)
                table.setSortingEnabled(False)
                if name in engine_tables:
                    continue

                self._row_cache[table] = {}
                events = table_events.get(name, [])
                table._chunked_rendering = True
                table.setRowCount(len(events))
                self._dashboard_refresh_state['jobs'].append([name, table, events, 0])

            self._dashboard_refresh_timer.start(0)
        except Exception:
            logger.exception("[Dashboard] Failed to prepare full table refresh")
            self._finish_all_tables_refresh()

    def _process_all_tables_refresh_chunk(self):
        """每轮最多填充 16 行或约 12ms，再让 Tk/Qt 处理其他事件。"""
        state = self._dashboard_refresh_state
        if not self._dashboard_refresh_running or state is None:
            return

        jobs = state['jobs']
        job_index = state['job_index']
        deadline = time.perf_counter() + 0.012
        processed = 0
        try:
            while job_index < len(jobs) and processed < 16:
                job = jobs[job_index]
                name, table, events, row_idx = job
                if row_idx >= len(events):
                    job_index += 1
                    continue

                event = events[row_idx]
                self._fill_row_data(table, row_idx, event.payload, timestamp=event.timestamp)
                job[3] += 1
                processed += 1
                if processed and time.perf_counter() >= deadline:
                    break

            state['job_index'] = job_index
            if job_index < len(jobs):
                self._dashboard_refresh_timer.start(0)
            else:
                self._finish_all_tables_refresh()
        except Exception:
            logger.exception("[Dashboard] Failed while filling a table refresh chunk")
            self._finish_all_tables_refresh()

    def _finish_all_tables_refresh(self):
        """恢复表格交互状态并合并刷新期间到达的重绘请求。"""
        state = self._dashboard_refresh_state or {}
        active_sortings = state.get('active_sortings', {})
        engine_tables = ["🌟 决策队列", "🐉 龙头追踪", "🔥 板块热力", "🌐 战略趋势"]

        for name, table in self.tables.items():
            try:
                table.blockSignals(False)
                table.setUpdatesEnabled(True)
                table._chunked_rendering = False
                if active_sortings.get(name, False) and name not in engine_tables:
                    table.setSortingEnabled(True)
                    if table.isVisible():
                        sort_col = getattr(table, '_sort_col', 0)
                        sort_order = getattr(table, '_sort_order', Qt.SortOrder.DescendingOrder)
                        self._sort_table_python(table, sort_col, sort_order)
                self._limit_table_column_widths(table)
                if name not in engine_tables and name not in ("📋 每日操作指南", "📡 市场预警"):
                    table._needs_sort = True
                    if table is self.tabs.currentWidget():
                        self._queue_visible_sort(table)
                table.viewport().update()
            except Exception:
                logger.exception("[Dashboard] Failed to restore table state: %s", name)

        self._dashboard_refresh_state = None
        self._dashboard_refresh_running = False
        self._apply_filter()
        self._update_stats_display()
        refresh_again = self._dashboard_refresh_pending
        self._dashboard_refresh_pending = False
        if refresh_again:
            QTimer.singleShot(0, self._refresh_all_tables)
        elif self._table_update_buffer and getattr(self, '_batch_timer', None):
            self._batch_timer.start(16)

    def _fill_row_data(self, table, row_idx, p, timestamp=None):
        """纯粹的数据填充逻辑，不触发任何布局改变信号"""
        if timestamp:
            time_str = timestamp.strftime('%Y-%m-%d %H:%M:%S')
        else:
            time_str = p.get('time', datetime.now().strftime('%H:%M:%S'))
        code = p.get('code', '')
        name = p.get('name', '')
        pattern = p.get('pattern', '')
        detail = p.get('detail', p.get('message', ''))
        grade = p.get('grade', '')
        score = p.get('score', 0.0)
        if pd.isna(score) or score is None:
            score = 0.0

        # 获取次数统计和报警状态
        count = self._stock_stats.get(code, {}).get("count", 1)
        
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()
        is_fav_stock = code in fav_mgr.favorite_stocks
        
        is_alerted = get_alert_manager().is_alerted(code)
        display_name = f"🔔{name}" if is_alerted else name
        if is_fav_stock and not display_name.startswith("⭐"):
            display_name = f"⭐ {display_name}"

        # 转换中文化形态/信号展示
        display_pattern = pattern
        for eng_key, keywords in SIGNAL_TYPE_KEYWORDS.items():
            if any(kw.lower() in pattern.lower() for kw in keywords):
                display_pattern = SIGNAL_TYPE_MAP.get(eng_key, pattern)
                break

        # 判断高亮和前景色
        is_highlight = "[重点]" in detail or "[重点]" in pattern
        default_color_key = self._get_pattern_color(pattern, detail, grade)
        
        # 确定常规列的前景色和背景色
        if is_alerted:
            cur_color_key = "#ffffff"
            cur_bg_key = "alert_bg"
        else:
            cur_color_key = default_color_key
            cur_bg_key = "highlight_bg" if is_highlight else None

        # 0. 时间
        self._fast_update_cell(table, row_idx, 0, time_str, color_key=cur_color_key, bg_key=cur_bg_key)

        # 1. 评级
        grade_bg = "alert_bg" if is_alerted else ("highlight_bg" if is_highlight else None)
        if grade in ['S', 'A']:
            grade_color = "#ff0000" if grade == 'S' else "#ffaa00"
            self._fast_update_cell(table, row_idx, 1, grade, color_key=grade_color, bold=True, bg_key=grade_bg)
        else:
            self._fast_update_cell(table, row_idx, 1, grade, bg_key=grade_bg)

        # 2. 代码 (预计算 search_blob)
        sector = p.get('sector', '')
        search_blob = f"{code} {name} {pattern} {display_pattern} {detail} {sector}".lower()
        
        self._fast_update_cell(table, row_idx, 2, code, bold=True, color_key=cur_color_key, bg_key=cur_bg_key)
        it2 = table.item(row_idx, 2)
        if it2:
            it2.setData(self._ROLE_SEARCH_BLOB, search_blob)
            
            # 更新缓存
            table_cache = self._row_cache.setdefault(table, {})
            table_cache[(time_str[:10], code)] = {
                'item': it2,
                'search_blob': search_blob,
                'pattern_raw': pattern
            }

        # 3. 名称
        self._fast_update_cell(table, row_idx, 3, display_name, bold=is_highlight, color_key=cur_color_key, bg_key=cur_bg_key)
        it3 = table.item(row_idx, 3)
        if it3:
            it3.setData(Qt.ItemDataRole.UserRole, sector)

        # 4. 形态与信号
        self._fast_update_cell(table, row_idx, 4, display_pattern, color_key=cur_color_key, bg_key=cur_bg_key)
        it4 = table.item(row_idx, 4)
        if it4:
            it4.setData(Qt.ItemDataRole.UserRole, pattern)

        # 5. 详情
        self._fast_update_cell(table, row_idx, 5, detail, color_key=cur_color_key, bg_key=cur_bg_key)

        # 6. 次数
        self._fast_update_cell(table, row_idx, 6, str(count), color_key=cur_color_key, bg_key=cur_bg_key, numeric_val=count)

        # 7. 得分
        self._fast_update_cell(table, row_idx, 7, str(int(score)), color_key=cur_color_key, bg_key=cur_bg_key, numeric_val=int(score))

    def _signal_query_counts(self):
        """从查询结果统计，避免分片渲染或增量插入造成卡片计数失真。具备脏检查缓存，防止主线程20s卡死。"""
        folded = self.fold_check.isChecked() if hasattr(self, 'fold_check') else False
        search = getattr(self, 'search_input', None)
        query_text = search.text().strip().lower() if search is not None else ''
        date_filter = getattr(self, 'date_filter', None)
        selected_date = date_filter.currentData() if date_filter is not None else 'ALL'
        type_filter = getattr(self, 'type_filter', None)
        selected_type = (type_filter.currentData() or 'ALL') if type_filter is not None else 'ALL'
        today = datetime.now().date().isoformat() if selected_date == 'TODAY' else None
        cache_key = (id(self._all_events), len(self._all_events), query_text,
                     selected_date, selected_type, today, folded)
        cached = getattr(self, '_cached_signal_query_counts', None)
        if cached and cached[0] == cache_key:
            return cached[1]

        raw = {name: 0 for name in ('全部信号', *CATEGORY_MAP)}
        groups = {name: set() for name in raw}
        stocks = set()
        days = set()
        for index, event in enumerate(self._all_events):
            if event.event_type not in (SignalBus.EVENT_PATTERN, SignalBus.EVENT_ALERT, SignalBus.EVENT_RISK):
                continue
            if not self._signal_matches_query(event):
                continue
            payload = event.payload
            code = payload.get('code', '')
            day = event.timestamp.date().isoformat()
            # 无代码记录不应被错误归并为同一只股票。
            group = (day, code) if code else (day, None, index)
            if code:
                stocks.add(code)
            days.add(day)
            pattern = str(payload.get('pattern', payload.get('subtype', 'ALERT')) or '').lower()
            detail = str(payload.get('detail', payload.get('message', '')) or '').lower()
            categories = [name for name, keywords in CATEGORY_MAP.items()
                          if keywords and any(kw.lower() in pattern or kw.lower() in detail for kw in keywords)]
            for name in ['全部信号', *(categories or ['其它信号'])]:
                raw[name] += 1
                groups[name].add(group)
        res = {'raw': raw, 'counts': {name: len(groups[name]) if folded else count
                                      for name, count in raw.items()},
                'stocks': len(stocks), 'unit': ('股次' if len(days) > 1 else '股') if folded else '条'}
        self._cached_signal_query_counts = (cache_key, res)
        return res

    def _update_stats_display(self):
        total = len(self._all_events)
        
        # [FIX] 提前获取市场统计，确保无论是否有信号，后续逻辑都能安全访问
        market_up = self._market_stats.get('up', 0)
        market_down = self._market_stats.get('down', 0)
        prof_temp = self._market_stats.get('temperature')

        # [FIX] 不要因为没有信号就退出！市场温度和指数需要更新
        # [FIX] 无论当前窗口是否有新信号，都必须更新统计（确保清空或低频时 UI 准确）
        with self._data_lock: # ⭐ [FIX] 使用锁保护统计刷新
            query_counts = self._signal_query_counts()
            def get_row_count(tab_name):
                if tab_name in query_counts['counts']:
                    return query_counts['counts'][tab_name]
                tbl = self.tables.get(tab_name)
                return tbl.rowCount() if tbl else 0

            breakdown_count = get_row_count("结构破位")
            self.cards["follow"].setText(str(get_row_count("跟单信号")))
            self.cards["breakout"].setText(str(get_row_count("突破加速")))
            self.cards["risk"].setText(str(get_row_count("卖点预警")))
            self.cards["breakdown"].setText(str(breakdown_count))
            self.cards["v_reversal"].setText(str(get_row_count("V型反转")))
            self.cards["other"].setText(str(get_row_count("其它信号")))
            for key, name in {'follow': '跟单信号', 'breakout': '突破加速',
                              'risk': '卖点预警', 'breakdown': '结构破位',
                              'v_reversal': 'V型反转', 'other': '其它信号'}.items():
                self.cards[key].setToolTip(
                    f"当前查询：{get_row_count(name)}{query_counts['unit']}；"
                    f"原始触发：{query_counts['raw'][name]}条。各分类可交叉，同股跨日分别统计。")
            if hasattr(self, 'total_stat_label'):
                self.total_stat_label.setText(f"全部: {get_row_count('全部信号')}{query_counts['unit']}")

            
            # [NEW] 更新聚合预警统计 (展示全量预警条数以便观察系统活性)
            total_hub_count = len(self._hub_alerts)
            self.cards["alert_hub"].setText(str(total_hub_count))
            if total_hub_count > 0:
                # 如果有 S/A 级，显示深红警示，否则显示深蓝活跃色
                has_critical = any(a.get('grade') in ['S', 'A'] for a in self._hub_alerts)
                if has_critical:
                    self.cards["alert_hub"].setStyleSheet("background: #4B0000; color: #fff; border: 1px solid #ff4444;")
                else:
                    self.cards["alert_hub"].setStyleSheet("background: #001a33; color: #fff; border: 1px solid #00aaff;")
            else:
                self.cards["alert_hub"].setStyleSheet("background: #1a1c2c; color: #ddd; border: 1px solid #333;")

            # [Dragon] 更新龙头统计
            if self._engine_ctrl:
                d_counts = self._engine_ctrl.get_dragon_count()
                d_total = d_counts.get('dragon', 0)
                c_total = d_counts.get('candidate', 0)
                w_total = d_counts.get('warning', 0)
                self.cards["dragon"].setText(str(d_total + c_total + w_total))
                
                # [MOD] 准备轮播消息池 (在这里更新变量，UI由定时器切换显示)
                self._carousel_messages = [
                    f"🕒 同步: {datetime.now().strftime('%H:%M:%S')} | 下次扫描: {self._get_next_scan_time()} |🐉: 真龙 {d_total} | 候选 {c_total} | 预警 {w_total}",
                    f"🔥 市场信号: F:{get_row_count('跟单信号')} | B:{get_row_count('突破加速')} | V:{get_row_count('V型反转')} | R:{get_row_count('卖点预警')} | S:{get_row_count('结构破位')}",
                    f"🌡️ 盘中概况: 涨 {market_up} | 跌 {market_down} | 均温 {f'{prof_temp:.1f}' if prof_temp is not None else 'N/A'}℃"
                ]
                
                # [MOD] 动态获取各 Tab 行数用于状态栏展示
                counts_parts = []
                tab_to_count = ["🌟 决策队列", "全部信号", "跟单信号", "突破加速", "V型反转", "买入机会", "卖点预警", "结构破位"]
                for t_name in tab_to_count:
                    tbl = self.tables.get(t_name)
                    if tbl:
                        # 简写映射
                        short_name = t_name.replace("信号", "").replace("🌟 ", "").replace("🔥 ", "").replace("🐉 ", "")
                        counts_parts.append(f"{short_name}: {tbl.rowCount()}")
                
                self.stats_info_label.setText(" | ".join(counts_parts))
                if hasattr(self, 'total_stat_label'):
                    self.total_stat_label.setText(f"全部: {get_row_count('全部信号')}{query_counts['unit']}")

        # 1. 通用计算多空比
        total_bull = self._stats_counters.get("bull", 0)
        total_bear = self._stats_counters.get("bear", 0)
        
        # 优先使用全市场涨跌比，因为它更稳定且反映大盘真实深度
        if market_up + market_down > 100:
            ratio = market_up / max(1, market_down)
        elif total_bull + total_bear > 0:
            ratio = total_bull / max(1, total_bear)
        else:
            ratio = 0.0 # 默认修正为0更符合逻辑
            
        # 2. 优先使用从 monitor 传来的专业市场温度评分
        if prof_temp is not None:
            temp_val = float(prof_temp)
            status = "冷清"
            if temp_val > 80: status = "火热"
            elif temp_val > 60: status = "活跃"
            elif temp_val > 40: status = "平淡"
            elif temp_val > 22.0: status = "低迷"
            else: status = "冰点"
            
            # [MOD] 状态栏综合显示：🌡️ 冰点 (15℃) | tab当前点击查看的视图的统计信息 | 🕒 21:33:59
            # 1. 获取当前 Tab 统计信息
            current_tab_name = self.tabs.tabText(self.tabs.currentIndex())
            tab_stat_info = ""
            if "🐉 龙头追踪" in current_tab_name:
                if self._engine_ctrl:
                    d_counts = self._engine_ctrl.get_dragon_count()
                    tab_stat_info = f"🐉 真龙:{d_counts.get('dragon', 0)} 候选:{d_counts.get('candidate', 0)} 预警:{d_counts.get('warning', 0)}"
            else:
                table = self.tabs.currentWidget()
                if table is not None and table is getattr(self, "unified_ledger_tab", None):
                    tab_stat_info = f"📊 {current_tab_name.strip()}: {table.tbl_cards.rowCount()}只"
                elif isinstance(table, QTableWidget):
                    tab_stat_info = f"📊 {current_tab_name.strip()}: {table.rowCount()}条"

            # 2. 组装展示文本 (固定模式，不再跳变)
            status_text = f"🌡️ {status} ({temp_val:.1f}°C) | {tab_stat_info} | 🕒 {datetime.now().strftime('%H:%M:%S')}"
            
            self.temp_label.setText(f"市场温度: {status} ({temp_val:.1f}°C)")
            self.ls_ratio_label.setText(f"多空比: {ratio:.2f}")
            
            summary = self._market_stats.get('summary', '')
            if summary:
                self.temp_label.setToolTip(summary)
            
            # [FIX] 更新状态栏显示
            self.status_label.setText(status_text)
            self.status_label.setToolTip(f"市场指数概况: {market_up}涨 / {market_down}跌")
            
            # 动态改色
            color = "#ddd"
            if temp_val > 80: color = "#ff4444" 
            elif temp_val > 60: color = "#ff8c00" 
            elif temp_val < 30: color = "#5bc0de" 
            self.temp_label.setStyleSheet(f"color: {color}; font-weight: bold;")
            
            if hasattr(self, 'temp_bar'):
                self.temp_bar.setValue(int(temp_val))
            handle_summary = f"信号·{status}{temp_val:.1f}°C · 破位{breakdown_count}"
        else:
            # 3. 降级使用信号比例计算 (修正以匹配专业风格)
            temp_status = "冰点"
            color = "#5bc0de" # 蓝色
            if ratio > 1.5: 
                temp_status = "活跃"; color = "#ff8c00"
            elif ratio > 0.8: 
                temp_status = "平淡"; color = "#ddd"
            elif ratio > 0.3: 
                temp_status = "低迷"; color = "#6c757d"
                
            self.temp_label.setText(f"市场温度: {temp_status}")
            self.ls_ratio_label.setText(f"多空比: {ratio:.2f} (采样比例)")
            
            self.temp_label.setStyleSheet(f"color: {color}; font-weight: bold;")
            if hasattr(self, 'temp_bar'): 
                self.temp_bar.setValue(min(100, int(ratio * 40)))
            handle_summary = (
                f"信号·{temp_status} · 破位{breakdown_count}"
                if (ratio > 0 or breakdown_count > 0 or total > 0)
                else ""
            )

        self._update_dock_window_title(handle_summary)

        # 更新指数网格 (独立于信号数)
        indices_data = self._market_stats.get('indices', [])
        if indices_data and hasattr(self, 'idx_labels'):
            for idx_info in indices_data:
                name = idx_info.get('name', '')
                pct = idx_info.get('percent', 0.0)
                # 寻找匹配的标签 (简单匹配即可)
                name_key = name.replace("指数", "")
                for label_key, label_widget in self.idx_labels.items():
                    if label_key in name_key or name_key in label_key:
                        color = "#ff4444" if pct > 0 else "#44ff44" if pct < 0 else "#aaa"
                        label_widget.setText(f"{pct:+.2f}%")
                        label_widget.setStyleSheet(f"color: {color}; font-family: 'Consolas'; font-size: 10pt; font-weight: bold;")
                        break

        sorted_sectors = sorted(self._sector_heat.items(), key=lambda x: x[1], reverse=True)
        top_3 = []
        for s, c in sorted_sectors[:3]:
            if s == "其它":
                top_3.append(f'<a href="全部" style="color: #00FFCC; text-decoration: none;">全部: {c}</a>')
            else:
                top_3.append(f'<a href="{s}" style="color: #00FFCC; text-decoration: none;">{s}: {c}</a>')
        self.hot_sectors_label.setText(" | ".join(top_3) if top_3 else "暂无数据")
        self.hot_sectors_label.setTextFormat(Qt.TextFormat.RichText)
        
        # 更新底部统计信息 - 用于对比校验真实显示的表格行数结构
        follow_cnt = self.tables["跟单信号"].rowCount() if "跟单信号" in self.tables else 0
        breakout_cnt = self.tables["突破加速"].rowCount() if "突破加速" in self.tables else 0
        risk_cnt = self.tables["卖点预警"].rowCount() if "卖点预警" in self.tables else 0
        breakdown_cnt = self.tables["结构破位"].rowCount() if "结构破位" in self.tables else 0
        other_cnt = self.tables["其它信号"].rowCount() if "其它信号" in self.tables else 0
        total_cnt = self.tables["全部信号"].rowCount() if "全部信号" in self.tables else 0
        
        self.stats_info_label.setText(
            f"查询:{query_counts['raw']['全部信号']}条/{query_counts['stocks']}股 "
            f"卡片:{query_counts['counts']['全部信号']}{query_counts['unit']} 显示:{total_cnt}行 | "
            f"保留:{len(self._all_events)}/5000条（次数为累计触发）")

    def _update_dock_window_title(self, summary: str = "") -> None:
        """同步窗口标题与磁吸把手展示，突出市场温度与结构破位数据。"""
        base_title = "📊 策略信号仪表盘"
        new_title = f"{base_title} | {summary}" if summary else base_title
        if new_title != getattr(self, "_last_window_title", None):
            self._last_window_title = new_title
            self.setWindowTitle(new_title)

    def update_market_stats(self, stats: dict):
        try:
            # from PyQt6 import QtWidgets
            # app = QtWidgets.QApplication.instance()
            # if app: app.processEvents() # ⚡ [MINIMAL HEARTBEAT] 每次接收统计时驱动一次循环，确保 UI 活跃
            
            self._market_stats.update(stats)
            try:
                if getattr(self, '_vol_dialog', None) and self._vol_dialog.isVisible():
                    self._vol_dialog.update_data(stats.get("vol_details", []))
            except RuntimeError:
                self._vol_dialog = None
            self.market_breadth_label.setText(f"📊 上涨:{stats.get('up', 0)} 下跌:{stats.get('down', 0)}")
            self.vol_stat_label.setText(f"🚀 放量:{stats.get('vol_up', 0)}")
            
            # [FIX] 显式触发全局统计刷新，确保温度计和指数网格即时更新
            self._update_stats_display()
        except Exception as e:
            logger.debug(f"Update market stats failed: {e}")

    def _on_fold_check_changed(self, state):
        """[GUI] 折叠重复状态改变时，触发全表刷新"""
        self._refresh_all_tables()
        self._save_ui_timer.start() # 触发防抖保存

    def _on_card_clicked(self, key):
        # 1. 映射表定义
        mapping = {
            "alert_hub": "📡 市场预警", # [RESTORED] 联动新中枢
            "dragon": "🐉 龙头追踪",
            "follow": "跟单信号", 
            "breakout": "突破加速", 
            "v_reversal": "V型反转",
            "risk": "卖点预警", 
            "breakdown": "结构破位", 
            "other": "其它信号",
            "ALL": "全部信号"
        }
        
        tab_name = mapping.get(key)
        if tab_name:
            # 跳转到对应页签
            for i in range(self.tabs.count()):
                if self.tabs.tabText(i) == tab_name:
                    self.tabs.setCurrentIndex(i)
                    break
            
            # 点击顶部卡片或右侧“全部”时，重置过滤器状态，确保看到完整数据
            if hasattr(self, 'type_filter'):
                idx = self.type_filter.findData("ALL")
                if idx >= 0:
                    self.type_filter.setCurrentIndex(idx)
            if hasattr(self, 'search_input'):
                self.search_input.clear()
            if hasattr(self, 'search_input'):
                self.search_input.clear()

    def _on_market_breadth_clicked(self, event):
        # ⭐ [FIX] 物理销毁 C++ 句柄检测与激活置顶
        try:
            if getattr(self, '_vol_dialog', None):
                self._vol_dialog.isVisible()
        except RuntimeError:
            self._vol_dialog = None

        if self._vol_dialog is None:
            self._vol_dialog = VolumeDetailsDialog(None)
            self._vol_dialog.code_clicked.connect(self._on_vol_code_clicked)

        self._vol_dialog.update_data(self._market_stats.get("vol_details", []))
        self._vol_dialog.show()
        self._vol_dialog.raise_()
        self._vol_dialog.activateWindow()

    def _on_market_temp_clicked(self, event):
        """点击温度计弹出温度与指标趋势折线图"""
        try:
            from market_temp_chart import MarketTempChartDialog
            if not hasattr(self, '_temp_chart_dialog') or self._temp_chart_dialog is None:
                self._temp_chart_dialog = MarketTempChartDialog(self)
            self._temp_chart_dialog.update_chart()
            self._temp_chart_dialog.show()
            self._temp_chart_dialog.raise_()
            self._temp_chart_dialog.activateWindow()
            logger.info("📡 [UI] MarketTempChartDialog opened successfully")
        except Exception as e:
            logger.exception(f"Failed to open market temp chart: {e}")

    def _on_vol_code_clicked(self, code, name):
        """处理异动放量窗口代码点击联动"""
        # 1. 触发仪表盘对外的主联动信号 (代码与名称)
        self.code_clicked.emit(code, name)
        # 2. 发送内部总线事件，直接在 GUI 线程同步处理
        self._safe_process_event(BusEvent(SignalBus.EVENT_PATTERN, datetime.now(), "VolDialog", {"code": code, "name": name}))

    def _emit_test_signal(self):
        """[SELF-TEST] 发送一个模拟的 Fast-Track 信号用于自检"""
        try:
            from signal_bus import get_signal_bus, SignalBus
            bus = get_signal_bus()
            bus.publish(
                event_type=SignalBus.EVENT_ALERT,
                source="SelfTest",
                payload={
                    "code": "000001", "name": "自检样本", "action": "突破/跟单", 
                    "pattern": "Fast-Track", "detail": "这是一条自检测试信号，验证总线与看板连通性",
                    "score": 99.0, "grade": "S"
                }
            )
            self.status_label.setText("✅ 自检信号已发出，请检查 [极速跟单] 分类")
        except Exception as e:
            self.status_label.setText(f"❌ 自检失败: {e}")

    def _on_hot_sectors_clicked(self, event):
        pass # Discarded, using linkActivated instead

    def _filter_by_sector(self, sector_name):
        self.tabs.setCurrentIndex(0)
        if sector_name == "全部":
            self.search_input.clear()
        else:
            self.search_input.setText(sector_name)
        self.status_label.setText(f"当前筛选板块: {sector_name}")

    def _on_cell_clicked(self, row, col):
        table = self.sender()
        # 动态获取列
        code_col, name_col = -1, -1
        for i in range(table.columnCount()):
            header = table.horizontalHeaderItem(i)
            if header:
                t = header.text()
                if t in ["代码", "龙头"]: code_col = i
                elif t in ["名称", "龙头名称"]: name_col = i
        
        if code_col >= 0:
            c_it = table.item(row, code_col)
            n_it = table.item(row, name_col) if name_col >= 0 else None
            if c_it:
                self.code_clicked.emit(c_it.text(), n_it.text() if n_it else "")

    def _on_selection_changed(self):
        """处理键盘上下键切换时的联动 - 带更新锁保护版"""
        if getattr(self, '_is_updating_ui', False): return
        table = self.sender()
        if not isinstance(table, QTableWidget): return
        
        # 获取当前选中的行（取第一个）
        items = table.selectedItems()
        if not items: return
        row = items[0].row()
        
        # 动态查找当前表格的【代码】和【名称】所在列索引
        code_col, name_col = -1, -1
        for i in range(table.columnCount()):
            header = table.horizontalHeaderItem(i)
            if header:
                text = header.text()
                if text in ["代码", "龙头"]: code_col = i
                elif text in ["名称", "龙头名称"]: name_col = i
        
        if code_col >= 0:
            c_it = table.item(row, code_col)
            n_it = table.item(row, name_col) if name_col >= 0 else None
            if c_it and c_it.text():
                self.code_clicked.emit(c_it.text(), n_it.text() if n_it else "")

    def _show_context_menu_for_table(self, table: QTableWidget, pos):
        """显式指定源表弹出信号面板标准右键菜单（供组合控件子表复用）。"""
        self._override_menu_table = table
        try:
            self._show_context_menu(pos)
        finally:
            self._override_menu_table = None

    def _show_context_menu(self, pos):
        """通用右键菜单"""
        table = getattr(self, "_override_menu_table", None) or self.sender()
        if not isinstance(table, QTableWidget): return
        
        index = table.indexAt(pos)
        if not index.isValid(): return
        
        row = index.row()
        item = table.item(row, 0)
        if not item: return

        # 发现选中行
        sel_rows = sorted(list(set(i.row() for i in table.selectedItems())))
        if row not in sel_rows:
            table.selectRow(row)
            sel_rows = [row]

        # 动态获取代码与名称列
        code_col = -1
        name_col = -1
        for i in range(table.columnCount()):
            h = table.horizontalHeaderItem(i)
            if h:
                if h.text() in ["代码", "龙头"]: code_col = i
                elif h.text() in ["名称", "龙头名称", "板块名称"]: name_col = i
        
        # 动态寻找所属板块名称列
        sector_col = -1
        for i in range(table.columnCount()):
            h = table.horizontalHeaderItem(i)
            if h and h.text() in ["板块名称", "所属板块", "板块/内容"]:
                sector_col = i
                break

        code = ""
        name = ""
        sector = ""

        if code_col != -1 and table.item(row, code_col):
            code = table.item(row, code_col).text().strip()
            for icon in ['⭐', '🔔']:
                code = code.replace(icon, '').strip()

        if name_col != -1 and table.item(row, name_col):
            name = table.item(row, name_col).text().strip()
            for icon in ['⭐', '🔔']:
                name = name.replace(icon, '').strip()

        if sector_col != -1 and table.item(row, sector_col):
            sector = table.item(row, sector_col).text().strip()
            for icon in ['⭐', '★重点', '[★重点]']:
                sector = sector.replace(icon, '').strip()

        if not code and not sector:
            return

        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #1a1c2c; color: white; border: 1px solid #444; } QMenu::item:selected { background-color: #2a2d42; }")
        
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()

        # 1. 复制代码与股票重点关注
        if code:
            detail_action = menu.addAction(f"查看 {code} 信号明细（当前日期范围）")
            detail_action.triggered.connect(lambda: self._show_stock_signal_details(code))
            copy_action = menu.addAction(f"📋 复制代码: {code}")
            copy_action.triggered.connect(lambda: QApplication.clipboard().setText(code))
            from ats.ui.favorite_actions import submit_favorite_action
            
            menu.addSeparator()
            
            is_fav_stock = code in fav_mgr.favorite_stocks
            if is_fav_stock:
                fav_action = menu.addAction(f"❌ 取消重点个股: {name} ({code})")
                fav_action.triggered.connect(lambda _checked=False, c=code: submit_favorite_action(
                    self, "remove_favorite_stock_result", c,
                    on_complete=lambda owner, result, error: owner._refresh_ui_for_favorites()
                    if error is None else None,
                ))
            else:
                fav_action = menu.addAction(f"⭐ 设为重点个股: {name} ({code})")
                fav_action.triggered.connect(lambda _checked=False, c=code: submit_favorite_action(
                    self, "add_favorite_stock_result", c,
                    on_complete=lambda owner, result, error: owner._refresh_ui_for_favorites()
                    if error is None else None,
                ))
                
            menu.addSeparator()

        # 2. 板块重点关注
        if sector:
            from ats.ui.favorite_actions import submit_favorite_action
            is_fav_sec = sector in fav_mgr.favorite_sectors
            if is_fav_sec:
                sec_fav_action = menu.addAction(f"❌ 取消重点板块: {sector}")
                sec_fav_action.triggered.connect(lambda _checked=False, s=sector: submit_favorite_action(
                    self, "remove_favorite_sector_result", s,
                    on_complete=lambda owner, result, error: owner._refresh_ui_for_favorites()
                    if error is None else None,
                ))
            else:
                sec_fav_action = menu.addAction(f"⭐ 设为重点板块: {sector}")
                sec_fav_action.triggered.connect(lambda _checked=False, s=sector: submit_favorite_action(
                    self, "add_favorite_sector_result", s,
                    on_complete=lambda owner, result, error: owner._refresh_ui_for_favorites()
                    if error is None else None,
                ))
                
            menu.addSeparator()

        # 3. DNA 审计与大格局战略关注 (如果包含个股代码)
        if code:
            title = f"🧬 执行 DNA 审计 ({len(sel_rows)}只...)" if len(sel_rows) > 1 else f"🧬 执行 DNA 审计"
            dna_action = menu.addAction(title)
            dna_action.triggered.connect(lambda: self._run_dna_audit_selected(table))

            menu.addSeparator()

            # ⭐ [FIX] 即使初始化时没连上，右键点击时也尝试重新连接一次
            if self._engine_ctrl is None:
                self._engine_ctrl = get_engine_controller()

            if self._engine_ctrl:
                try:
                    m_watchlist = self._engine_ctrl.get_macro_watchlist()
                    if code in m_watchlist:
                        macro_action = menu.addAction(f"🛡️ 移除战略关注: {code}")
                        macro_action.triggered.connect(lambda: self._engine_ctrl.remove_from_macro_watchlist(code))
                    else:
                        macro_action = menu.addAction(f"🌐 战略趋势重点关注: {code}")
                        macro_action.triggered.connect(lambda: self._engine_ctrl.add_to_macro_watchlist(code, name))
                except Exception as e:
                    logger.error(f"❌ [Dashboard] Menu logic failed: {e}")

            current_tab_text = self.tabs.tabText(self.tabs.currentIndex())
            if current_tab_text == "📋 每日操作指南":
                menu.addSeparator()
                delete_action = menu.addAction(f"🗑 删除此操作指南: {code}")
                
                def _delete_gui_guidance():
                    from PyQt6.QtWidgets import QMessageBox
                    res = QMessageBox.question(
                        self, "确认删除", f"是否确定从每日操作指南中删除股票 {code} 的记录？",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No
                    )
                    if res != QMessageBox.StandardButton.Yes:
                        return
                    import os
                    import json
                    filepath = os.path.join(get_app_root(), "logs", "premarket_diagnose.json")
                    if not os.path.exists(filepath):
                        return
                    try:
                        with open(filepath, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        if isinstance(data, list):
                            new_data = [d for d in data if d.get('code') != code]
                            with open(filepath, "w", encoding="utf-8") as f:
                                json.dump(new_data, f, ensure_ascii=False, indent=2)
                        self._refresh_guidance_table(new_data)
                        self.status_label.setText(f"🗑 已从操作指南中成功删除 {code}")
                    except Exception as ex:
                        QMessageBox.critical(self, "错误", f"删除失败: {ex}")
                
                delete_action.triggered.connect(_delete_gui_guidance)

        menu.exec(table.viewport().mapToGlobal(pos))

    def _run_dna_audit_selected(self, source_table=None):
        """🚀 [DNA-BATCH] 极限审计：当前 Tab 选区 / Top20"""
        table = source_table if source_table else self.tabs.currentWidget()
        if table is not None and table is getattr(self, "unified_ledger_tab", None):
            table = table.tbl_cards
        if not isinstance(table, QTableWidget): 
            # 兜底：如果是按钮触发且当前Tab没有Table（绝大多数Tab都有），则尝试获取当前
            table = self.tabs.currentWidget()
            if table is not None and table is getattr(self, "unified_ledger_tab", None):
                table = table.tbl_cards
        
        if not isinstance(table, QTableWidget): return
        
        rowCount = table.rowCount()
        if rowCount == 0: return

        # 动态找出代码和名称列
        code_col, name_col = -1, -1
        for i in range(table.columnCount()):
            h = table.horizontalHeaderItem(i)
            if h:
                if h.text() in ["代码", "龙头"]: code_col = i
                elif h.text() in ["名称", "龙头名称"]: name_col = i
        
        if code_col == -1: return

        sel_rows = sorted(list(set(i.row() for i in table.selectedItems())))
        target_rows = []
        
        if len(sel_rows) > 1:
            target_rows = sel_rows[:50]
        elif len(sel_rows) == 1:
            start = sel_rows[0]
            target_rows = list(range(start, min(start + 20, rowCount)))
        else:
            target_rows = list(range(min(20, rowCount)))
            
        code_to_name = {}
        for r in target_rows:
            c_it = table.item(r, code_col)
            n_it = table.item(r, name_col) if name_col != -1 else None
            if c_it and c_it.text():
                c = c_it.text().strip()
                n = n_it.text().strip() if n_it else ""
                if c and c != "N/A":
                    code_to_name[c] = n
                    
        if code_to_name:
            # 这里的 SignalDashboard 一般被 MainWindow 挂载了 .parent_app
            main_app = getattr(self, 'parent_app', None)
            if main_app and hasattr(main_app, '_run_dna_audit_batch'):
                if hasattr(main_app, 'tk_dispatch_queue'):
                    # 🚀 [THREAD-SAFE] 通过 Tk 调度队列跨进程/线程安全调用
                    _cn = dict(code_to_name)  # 捕获闭包副本
                    main_app.tk_dispatch_queue.put(lambda: main_app._run_dna_audit_batch(_cn))
                else:
                    # 兜底：直接调用 (仅在缺失队列时)
                    main_app._run_dna_audit_batch(code_to_name)
            else:
                logger.info("📍 [SignalDashboardPanel] Main monitor app DNA audit not available. Falling back to local Qt DNA Audit...")
                try:
                    from PyQt6.QtWidgets import QMessageBox
                    from PyQt6.QtCore import Qt
                    from backtest_feature_auditor import audit_multiple_codes
                    from ats.ui.multi_period_dialog import QtDnaAuditReportWindow
                    
                    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                    QApplication.processEvents()
                    
                    _period_data = None
                    try:
                        p = self.parent() or self.window()
                        while p:
                            for attr in ('_last_flat_df', 'last_result_df', 'flat_df', 'result_df', 'df_all', 'current_df', 'top_now'):
                                df_cand = getattr(p, attr, None)
                                if df_cand is not None and not df_cand.empty:
                                    _period_data = df_cand
                                    break
                            if _period_data is not None:
                                break
                            p = p.parent() if hasattr(p, 'parent') and callable(p.parent) else None
                    except Exception:
                        pass

                    summaries = audit_multiple_codes(
                        list(code_to_name.keys()),
                        end_date=None,
                        code_to_name=code_to_name,
                        progress_callback=None,
                        resample='d',
                        period_data=_period_data
                    )
                    
                    if summaries:
                        # 挂载到 self 实例上，防止被 GC 释放窗口
                        self._dna_audit_win = QtDnaAuditReportWindow(summaries, parent=self, end_date=None, resample='d')
                        self._dna_audit_win.show()
                    else:
                        QMessageBox.warning(self, "DNA 审计", "没有找到符合审计要求的个股数据。")
                except Exception as ex:
                    logger.error(f"Failed to run local DNA audit from SignalDashboardPanel: {ex}", exc_info=True)
                    QMessageBox.critical(self, "错误", f"调起 DNA 报告窗口失败: {ex}")
                finally:
                    QApplication.restoreOverrideCursor()

    def link_stock(self, code, name=None):
        """DNA 审计列表点击个股时，回传以触发联动"""
        self.code_clicked.emit(code, name or "")

    def _on_cell_double_clicked(self, row, col):
        table = self.sender()
        
        # 自动探测 代码 和 名称 列的位置
        code_col, name_col = 1, 2 # 默认值
        for i in range(table.columnCount()):
            header = table.horizontalHeaderItem(i)
            if header:
                txt = header.text()
                if "代码" in txt: code_col = i
                elif "名称" in txt: name_col = i

        it_code = table.item(row, code_col)
        it_name = table.item(row, name_col)
        if not it_code or not it_name: return
        
        code, name = it_code.text().strip(), it_name.text().strip()
        clipboard = QApplication.clipboard()
        header = table.horizontalHeaderItem(col).text() if table.horizontalHeaderItem(col) else ""
        
        if header in ["详情", "理由", "所属板块", "捕捉理由", "核心理由", "形态/信号"]:
            detail_item = table.item(row, col)
            detail = detail_item.text().strip() if detail_item else ""
            
            # 动态生成模式描述作为标题中的信号种类展示
            pattern_desc = header
            if header in ["详情", "形态/信号"]:
                # 尝试取当前行可能存在的形态/信号列文本作为 pattern
                sig_col = -1
                for i in range(table.columnCount()):
                    h = table.horizontalHeaderItem(i)
                    if h and h.text() in ["形态/信号", "信号", "形态"]:
                        sig_col = i
                        break
                if sig_col != -1 and table.item(row, sig_col):
                    pattern_desc = table.item(row, sig_col).text().strip()
                    
            try:
                from signal_dashboard_panel import SignalDetailDialog
                dialog = SignalDetailDialog(code, name, pattern_desc, detail, self)
                dialog.exec()
            except Exception as e:
                logger.error(f"Failed to open SignalDetailDialog: {e}")
            return
            
        if header == "代码": clipboard.setText(code)
        elif header == "名称": clipboard.setText(name)
        else: clipboard.setText(code)
        
        self.status_label.setText(f"📋 已复制: {clipboard.text()}")
        self.code_clicked.emit(code, name)

    def _get_snapshot_df(self):
        """[DATA] 尝试从宿主窗口或父应用获取最新的行情快照"""
        # 1. 尝试从父应用 (MonitorTK) 获取
        if hasattr(self, 'parent_app') and self.parent_app and hasattr(self.parent_app, 'df_all'):
            return self.parent_app.df_all
            
        # 2. 尝试从 Qt 窗口层级 (Visualizer MainWindow) 获取
        main_win = self.window()
        if hasattr(main_win, 'df_all'):
            return main_win.df_all
            
        return None

    def _get_unified_ledger_live_df(self):
        """[DATA] 无锁只读获取当前最新内存行情 df（优先 df_all_realtime，回退 df_all）。"""
        df_rt = self._get_df_all_realtime()
        if df_rt is not None and not getattr(df_rt, 'empty', True):
            return df_rt
        df_snap = self._get_snapshot_df()
        if df_snap is not None and not getattr(df_snap, 'empty', True):
            return df_snap
        return None

    def _refresh_signal_dates(self, new_date=None):
        combo = getattr(self, 'date_filter', None)
        if combo is None:
            return
        if new_date is not None:
            dates = set(getattr(self, '_query_dates', ()))
            dates.add(new_date)
        else:
            dates = {event.timestamp.date().isoformat() for event in self._all_events}
        if dates == getattr(self, '_query_dates', None):
            return
        selected = combo.currentData() or 'TODAY'
        # 即使该日记录已被保留上限淘汰，也保持用户选择，显示空结果而非跳到今日。
        if selected not in ('TODAY', 'ALL'):
            dates.add(selected)
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem('今日', 'TODAY')
            combo.addItem('全部日期', 'ALL')
            for day in sorted(dates, reverse=True):
                combo.addItem(day, day)
            combo.setCurrentIndex(max(0, combo.findData(selected)))
        finally:
            combo.blockSignals(False)
        self._query_dates = dates

    def _signal_matches_query(self, event):
        date_filter = getattr(self, 'date_filter', None)
        selected = date_filter.currentData() if date_filter is not None else 'ALL'
        day = event.timestamp.date().isoformat()
        if selected == 'TODAY':
            selected = datetime.now().date().isoformat()
        if selected and selected != 'ALL' and day != selected:
            return False
        payload = event.payload
        pattern = str(payload.get('pattern', payload.get('subtype', 'ALERT')) or '')
        detail = str(payload.get('detail', payload.get('message', '')) or '')
        type_filter = getattr(self, 'type_filter', None)
        target = type_filter.currentData() if type_filter is not None else 'ALL'
        if target and target != 'ALL':
            matched = 'ALERT'
            for key, keywords in SIGNAL_TYPE_KEYWORDS.items():
                if any(kw.lower() in pattern.lower() for kw in keywords):
                    matched = key
                    break
            if matched != target:
                return False
        search = getattr(self, 'search_input', None)
        text = search.text().strip().lower() if search is not None else ''
        display_pattern = pattern
        for key, keywords in SIGNAL_TYPE_KEYWORDS.items():
            if any(kw.lower() in pattern.lower() for kw in keywords):
                display_pattern = SIGNAL_TYPE_MAP.get(key, pattern)
                break
        blob = f"{payload.get('code', '')} {payload.get('name', '')} {pattern} {display_pattern} {detail} {payload.get('sector', '')}"
        return not text or text in blob.lower()

    def _refresh_signal_query(self, *_):
        if hasattr(self, 'tabs') and self.tabs.currentWidget() is getattr(self, 'unified_ledger_tab', None):
            kw = self.search_input.text() if hasattr(self, 'search_input') else ""
            matched = self.unified_ledger_tab.apply_text_filter(kw)
            if hasattr(self, 'status_label'):
                self.status_label.setText(f"🎯 统一主卡筛选命中: {matched} 只")
            return
        if not hasattr(self, 'tables'):
            return
        self._refresh_all_tables()

    def _show_all_signal_details(self):
        for widget in (self.date_filter, self.type_filter, self.search_input, self.fold_check):
            widget.blockSignals(True)
        try:
            self.date_filter.setCurrentIndex(self.date_filter.findData('ALL'))
            self.type_filter.setCurrentIndex(self.type_filter.findData('ALL'))
            self.search_input.clear()
            self.fold_check.setChecked(False)
        finally:
            for widget in (self.date_filter, self.type_filter, self.search_input, self.fold_check):
                widget.blockSignals(False)
        self.tabs.setCurrentWidget(self.tables['全部信号'])
        self._refresh_signal_query()
        self._save_ui_timer.start()

    def _show_stock_signal_details(self, code):
        for widget in (self.type_filter, self.search_input, self.fold_check):
            widget.blockSignals(True)
        try:
            self.type_filter.setCurrentIndex(self.type_filter.findData('ALL'))
            self.search_input.setText(code)
            self.fold_check.setChecked(False)
        finally:
            for widget in (self.type_filter, self.search_input, self.fold_check):
                widget.blockSignals(False)
        self.tabs.setCurrentWidget(self.tables['全部信号'])
        self._refresh_signal_query()
        self._save_ui_timer.start()

    def _on_search_text_changed(self, text):
        if not hasattr(self, '_search_timer'):
            self._search_timer = QTimer(self)
            self._search_timer.setSingleShot(True)
            self._search_timer.timeout.connect(self._refresh_signal_query)
        self._search_timer.start(200)

    def _apply_filter(self):
        search_text = self.search_input.text().strip().lower()
        target_type_key = self.type_filter.currentData() or "ALL"
        
        # [FIX] 如果使用了下拉过滤且当前不在"全部信号"标签，则自动切到"全部信号"以防止交叉过滤导致全空
        if target_type_key != "ALL" and self.tabs.tabText(self.tabs.currentIndex()) != "全部信号":
            for i in range(self.tabs.count()):
                if self.tabs.tabText(i) == "全部信号":
                    self.tabs.blockSignals(True)
                    self.tabs.setCurrentIndex(i)
                    self.tabs.blockSignals(False)
                    break
                    
        table = self.tabs.currentWidget()
        if table is not None and table is getattr(self, "unified_ledger_tab", None):
            table.apply_text_filter(search_text)
            return
        if not isinstance(table, QTableWidget): return

        # [PERF] 锁定渲染，防止 setRowHidden 触发联排重算
        table.setUpdatesEnabled(False)
        table.viewport().setUpdatesEnabled(False)
        try:
            visible_count = 0
            # [PERF] A3: 使用预缓存的列映射
            col_map = getattr(table, '_col_map', {})
            code_col = col_map.get("代码", col_map.get("龙头", -1))
            name_col = col_map.get("名称", col_map.get("龙头名称", -1))
            pattern_col = col_map.get("形态类别", col_map.get("形态/信号", -1))
            sector_col = col_map.get("所属板块", -1)

            for row in range(table.rowCount()):
                row_visible = True
                code_item = table.item(row, code_col) if code_col >= 0 else None
                
                # 1. 文本搜索 (使用 A2 预计算的 blob)
                if search_text:
                    if code_item:
                        blob = str(code_item.data(self._ROLE_SEARCH_BLOB) or "").lower()
                        if not blob:
                            # 兼容性兜底：如果没 blob，则回退到拼接几个关键列
                            n_text = table.item(row, name_col).text().lower() if name_col >= 0 and table.item(row, name_col) else ""
                            s_text = table.item(row, sector_col).text().lower() if sector_col >= 0 and table.item(row, sector_col) else ""
                            blob = f"{code_item.text()} {n_text} {s_text}".lower()
                        
                        if search_text not in blob:
                            row_visible = False
                    else:
                        pass
                
                # 2. 类型下拉过滤 (保证逻辑与下拉框计数完全一致)
                if row_visible and target_type_key != "ALL" and pattern_col >= 0:
                    pattern_item = table.item(row, pattern_col)
                    if pattern_item:
                        raw_pattern = str(pattern_item.data(Qt.ItemDataRole.UserRole) or pattern_item.text())
                        matched_type = "ALERT"
                        for eng_key, keywords in SIGNAL_TYPE_KEYWORDS.items():
                            if any(kw.lower() in raw_pattern.lower() for kw in keywords):
                                matched_type = eng_key
                                break
                        row_visible = (matched_type == target_type_key)
                
                table.setRowHidden(row, not row_visible)
                if row_visible: visible_count += 1
            
            # [NEW] 搜索反馈：在状态栏显示匹配数
            if search_text or target_type_key != "ALL":
                self.status_label.setText(f"🔍 搜索/过滤结果: 在「{self.tabs.tabText(self.tabs.currentIndex())}」中找到 {visible_count} 条匹配")
            
            # [NEW] 手动搜索过滤后，自动滚动到顶部显示最新信号
            table.verticalScrollBar().setValue(0)
        finally:
            # [PERF] 恢复渲染
            table.viewport().setUpdatesEnabled(True)
            table.setUpdatesEnabled(True)
        if getattr(table, '_needs_sort', False) and not getattr(self, '_dashboard_refresh_running', False):
            self._queue_visible_sort(table)

    def _on_tab_changed(self, index):
        """[MANUAL] 手动切换 Tab 时，应用搜索并回到顶部，同时检查是否需要补做延迟排序"""
        widget = self.tabs.widget(index)
        if widget is not None and widget is getattr(self, "unified_ledger_tab", None):
            widget.refresh_async(ingest=True)
            return
        self._apply_filter() # 先根据搜索框内容过滤
        table = self.tabs.widget(index)
        if isinstance(table, QTableWidget):
            # [GUARD] 仅在无分块渲染进行中时做补排序，避免 blockSignals 冲突
            if getattr(table, '_needs_sort', False) and not getattr(table, '_chunked_rendering', False):
                sort_col = getattr(table, '_sort_col', table.horizontalHeader().sortIndicatorSection())
                sort_order = getattr(table, '_sort_order', table.horizontalHeader().sortIndicatorOrder())
                self._sort_table_python(table, sort_col, sort_order)
                table._needs_sort = False
                
            table.verticalScrollBar().setValue(0) # 回到顶部
            
        # [🚀 防抖门控] 复用类成员单例 Timer，每次切 Tab 都 restart(300ms)。
        # 频繁切换时中间所有触发均被丢弃，只有用户停在某个 Tab 超过 300ms 后才真正刷新，
        # 彻底防止多条分块渲染定时器链并发导致的主线程雪崩。
        if not hasattr(self, '_tab_debounce_timer') or self._tab_debounce_timer is None:
            self._tab_debounce_timer = QTimer(self)
            self._tab_debounce_timer.setSingleShot(True)
            self._tab_debounce_timer.timeout.connect(self._update_engine_views)
        self._tab_debounce_timer.start(300)  # restart 会自动取消上次未到期的计时

    def _on_search_context_menu(self, pos):
        """合并版：支持粘贴、清除、及测试信号"""
        from PyQt6.QtWidgets import QMenu, QApplication
        menu = QMenu()
        paste_act = menu.addAction("📋 粘贴并搜索")
        clear_act = menu.addAction("🧹 清除内容")
        menu.addSeparator()
        test_act = menu.addAction("🚀 发送并验证自检信号 (Fast-Track)")
        
        action = menu.exec(self.search_input.mapToGlobal(pos))
        if action == paste_act:
            self.search_input.setText(QApplication.clipboard().text().strip())
        elif action == clear_act:
            self.search_input.clear()
        elif action == test_act:
            self._emit_test_signal()

    def _clear_filters(self):
        """一键清空搜索框和下拉过滤状态"""
        self.search_input.clear()
        if self.type_filter.count() > 0:
            self.type_filter.setCurrentIndex(0)

    def _on_auto_fit_columns(self):
        """
        [GUI] 手动触发：对当前 Tab 自动根据内容测量并调整列宽。
        执行步骤：
          1. resizeColumnsToContents() — 按内容测量最优宽度
          2. 对过宽列施加上限保护（Stretch 列除外）
          3. 重新应用 Stretch 模式，确保末列铺满整个表格宽度
          4. 触发持久化写盘，保存本次调整结果
        """
        tab_name = self.tabs.tabText(self.tabs.currentIndex())
        table = self.tables.get(tab_name)
        if not table:
            return

        header = table.horizontalHeader()
        ncols = table.columnCount()

        # 1. 确定哪一列是 Stretch（不参与 resizeToContents 测量上限）
        stretch_col = ncols - 1

        # 2. 执行内容自动测量
        table.resizeColumnsToContents()

        # 4. 对非 Stretch 列施加合理上限（防止长文本列撑得过宽）
        MAX_COL_WIDTHS = {
            "代码": 70, "名称": 80, "成本": 65, "数量": 65,
            "时间": 75, "日期时间": 180, "评级": 50, "次数": 55, "得分": 55,
            "级别": 60, "类型": 110, "活跃度": 90,
            "状态": 70, "Kernel": 80, "仓位": 60, "置信": 60, "风控": 60,
            "优先级": 65, "现价": 65, "建议价": 70, "周期涨变": 75, "DFF动量": 75,
            "形态/信号": 120, "形态类别": 120,
            "所属板块": 130, "板块名称": 130, "板块/内容": 160,
            "5日线": 65, "上轨": 60, "SWS线": 65, "防守价": 65,
            "涨幅": 60, "DFF": 55, "分支": 85, "建议": 60,
            "现点%": 65, "累计涨%": 75, "追踪天": 65, "新高天": 65,
            "VWAP": 65, "更新时间": 80, "标签": 120,
            "趋势类型": 90, "阶段": 70, "战略分": 65, "结构分": 65, "共振分": 65,
            "热度": 60, "竞分": 60, "龙头": 70, "龙头名称": 80,
            "龙头涨幅": 75, "跟涨%": 65,
        }
        DEFAULT_MAX = 200
        for col in range(ncols):
            if col == stretch_col:
                continue
            h_item = table.horizontalHeaderItem(col)
            col_name = h_item.text() if h_item else ""
            max_w = MAX_COL_WIDTHS.get(col_name, DEFAULT_MAX)
            cur_w = table.columnWidth(col)
            if cur_w > max_w:
                table.setColumnWidth(col, max_w)

        # 5. 重新应用 Stretch，确保末列铺满窗口
        self._reapply_table_stretch_mode(tab_name, table)

        # 6. 触发持久化写盘
        if not getattr(self, '_is_initializing', True):
            self._save_ui_timer.start()

        logger.debug(f"[AutoFit] '{tab_name}' columns auto-fitted and saved.")

    def _reset_signals(self):
        """重置所有信号数据与统计，开始新监控周期"""
        # 1. 清空基础数据结构
        self._all_events.clear()
        self._cached_signal_query_counts = None
        self._table_update_buffer.clear()
        self._stock_stats.clear()
        self._sector_heat.clear()
        
        # 2. 重置计数器
        for k in self._stats_counters: self._stats_counters[k] = 0
        for k in self._signal_type_counts: self._signal_type_counts[k] = 0
        self._market_stats = {"up": 0, "down": 0, "flat": 0, "vol_up": 0, "vol_down": 0, "vol_details": []}
        
        # 3. 清空 UI 表格。异步重建期间由后续空数据刷新负责清空，避免与分片回调交错。
        if self._dashboard_refresh_running:
            self._dashboard_refresh_pending = True
        else:
            for table in self.tables.values():
                table.setRowCount(0)
            
        # 4. 重置 UI 标签与卡片 (进入“等待同步”状态)
        for key, lbl in self.cards.items():
            lbl.setText("0")
            
        self.temp_label.setText("市场温度: 等待数据...")
        self.temp_bar.setValue(0)
        self.market_breadth_label.setText("📊 上涨:-- 下跌:--")
        self.vol_stat_label.setText("🚀 放量:--")
        self.ls_ratio_label.setText("多空比: --")
        self.hot_sectors_label.setText("等待数据...")
        self.stats_info_label.setText("跟单: 0 | 突破: 0 | 尾盘: 0 | 风险: 0 | 破位: 0 | 全部: 0")
        
        # 5. 刷新下拉框计数
        self._refresh_type_filter_items()
        self._update_dock_window_title("")
        self.status_label.setText("📊 信号面板已重置，等待新行情数据流入...")
        logger.info("SignalDashboard: User manual reset triggered.")

    def _on_engine_manual_run(self):
        """手动触发引擎全链路逻辑验证 (后台线程异步执行防卡死)"""
        self.status_label.setText("⚡ 正在执行引擎全链路重算...")
        self.manual_run_btn.setEnabled(False)
        
        def _worker():
            try:
                # 1. 触发引擎层强制重算
                from sector_focus_engine import get_focus_controller
                ctrl = get_focus_controller()
                if ctrl:
                    ctrl.manual_run()
                
                # 2. 触发信号中枢手动审计
                from signal_grading_hub import get_signal_grading_hub
                hub = get_signal_grading_hub()
                hub.force_report()
                
                # 3. 触发盘前诊断计算，更新每日操作计划
                try:
                    from premarket_analyzer import run_premarket_diagnose
                    run_premarket_diagnose()
                    logger.info("📡 [UI] 盘前个股诊断手动重算成功！")
                except Exception as diag_err:
                    logger.error(f"Failed to manually run premarket diagnose: {diag_err}")
                
                # 3. [EFFECT] 发射一条强视觉反馈信号，展示中枢效果
                from signal_bus import get_signal_bus, SignalBus
                bus = get_signal_bus()
                
                # [🛡️ FIX] 修正 publish 调用方式，直接传递 payload 而不是 BusEvent 对象
                bus.publish(
                    SignalBus.EVENT_MARKET_ALERT,
                    source="ManualTest",
                    payload={
                        'timestamp': datetime.now().strftime("%H:%M:%S"),
                        'type': "系统手动审计",
                        'grade': "S",
                        'content': "🚀 引擎全链路验证成功！中枢预警已激活，当前处于实时监控状态。",
                        'temp': 50.0
                    }
                )

                # 4. [FIX] 摒弃在后台线程调用 QTimer 的危险操作，改用跨线程信号回调主 UI
                self.sig_manual_run_done.emit(True, "")
                
            except Exception as e:
                logger.error(f"📡 [UI] Manual run FAILED: {e}")
                import traceback
                traceback.print_exc()
                
                self.sig_manual_run_done.emit(False, str(e))

        import threading
        threading.Thread(target=_worker, daemon=True).start()

    def _on_manual_run_done(self, success: bool, msg: str):
        """[GUI THREAD] 手动重算完成后的 UI 恢复逻辑"""
        if success:
            self._update_engine_views(force=True)
            self.status_label.setText("✅ 引擎重算与预警激活完成")
            logger.info("📡 [UI] 仪表盘已通过手动触发完成引擎数据刷新与预警播报演示")
        else:
            self.status_label.setText(f"❌ 重算失败: {msg}")
            
        QTimer.singleShot(1500, lambda: self.manual_run_btn.setEnabled(True))

    def _on_engine_data_fetched(self, tab_name: str, data: list):
        """[GUI THREAD] 异步拉取引擎数据成功后的主线程回调渲染逻辑，确保线程安全"""
        if tab_name == "📋 每日操作指南":
            self._refresh_guidance_table(data)
        elif tab_name == "🌟 决策队列":
            self._refresh_decision_table(data)
        elif tab_name == "🐉 龙头追踪":
            self._refresh_dragon_table(data)
        elif tab_name == "🌐 战略趋势":
            self._refresh_strategic_table(data)
        elif tab_name == "🔥 板块热力":
            self._refresh_sector_table(data)

    def _get_df_all_realtime(self):
        """[DATA] 尝试从 selector 或父应用获取最新的实时行情表 (df_all_realtime)"""
        # 1. 尝试从 parent_app.selector 获取
        if hasattr(self, 'parent_app') and self.parent_app:
            if hasattr(self.parent_app, 'selector') and self.parent_app.selector is not None:
                if hasattr(self.parent_app.selector, 'df_all_realtime'):
                    return self.parent_app.selector.df_all_realtime
            if hasattr(self.parent_app, 'df_all_realtime'):
                return self.parent_app.df_all_realtime
            if hasattr(self.parent_app, 'df_all'):
                return self.parent_app.df_all

        # 2. 尝试从 MainWindow 获取
        main_win = self.window()
        if hasattr(main_win, 'selector') and main_win.selector is not None:
            if hasattr(main_win.selector, 'df_all_realtime'):
                return main_win.selector.df_all_realtime
        if hasattr(main_win, 'df_all'):
            return main_win.df_all
            
        return None

    def _refresh_guidance_table(self, data: list):
        """[PERF] 渲染每日操作指南表，采用 _fast_update_cell 进行极致性能渲染"""
        table = self.tables.get("📋 每日操作指南")
        if not table: return

        # 备份当前选中状态与滚动位置
        selected_code = None
        sel_ranges = table.selectedRanges()
        if sel_ranges and table.rowCount() > 0:
            it = table.item(sel_ranges[0].topRow(), 0)
            if it: selected_code = it.text()

        # 👑 在排序之前，利用实时内存大表，富化并合入每只个股的当日涨幅 (percent) 和资金 dff，提供内存兜底名字自愈！
        rt = self._get_df_all_realtime()
        import pandas as pd
        for d in data:
            code = d.get('code') or ''
            code_clean = str(code).strip()
            # 物理剥离表情符号
            for icon in ['🔴', '🟢', '📊', '⚠️', '🚀', '🟡', '🛡', '🛡️', '🚨', '⚠', '👑']:
                code_clean = code_clean.replace(icon, '').strip()
            code_clean = code_clean.zfill(6)
            
            name = d.get('name') or ''
            name_clean = str(name).strip()
            for icon in ['🔴', '🟢', '📊', '⚠️', '🚀', '🟡', '🛡', '🛡️', '🚨', '⚠', '👑']:
                name_clean = name_clean.replace(icon, '').strip()
                
            is_backtest_prefix = name_clean.startswith("回测_")
            if is_backtest_prefix:
                name_clean = name_clean[3:].strip()
            
            pct = 0.0
            dff_val = 0.0
            has_rt = False
            realtime_name = None
            if rt is not None and not rt.empty:
                if code_clean in rt.index:
                    row = rt.loc[code_clean]
                    if isinstance(row, pd.Series):
                        pct = row.get('percent', row.get('pct', row.get('pct_diff', 0.0)))
                        dff_val = row.get('dff', 0.0)
                        realtime_name = row.get('name')
                        has_rt = True
            
            if not has_rt:
                pct = d.get('percent', d.get('pct', d.get('pct_diff', 0.0)))
                dff_val = d.get('dff', 0.0)
                
            d['percent'] = float(pct or 0.0)
            d['dff'] = float(dff_val or 0.0)

            # 主线程渲染前强力名字自愈拦截，仅修改内存属性用于显示，不向文件落盘
            if not name_clean or name_clean.isdigit() or name_clean == code_clean or name_clean.startswith("个股_"):
                healed_name = None
                if realtime_name and not str(realtime_name).startswith("个股_") and not str(realtime_name).isdigit() and realtime_name != code_clean:
                    healed_name = str(realtime_name)
                
                # 从决策引擎中查找
                if not healed_name and self._engine_ctrl:
                    name_cand = self._engine_ctrl._get_stock_name(code_clean)
                    if name_cand and name_cand != code_clean and not name_cand.startswith("个股_") and not name_cand.isdigit():
                        healed_name = name_cand
                
                # 终极多通道联网兜底
                if not healed_name:
                    from sys_utils import resolve_stock_name
                    healed_name = resolve_stock_name(code_clean)
                
                if healed_name:
                    if is_backtest_prefix:
                        d['name'] = f"回测_{healed_name}"
                    else:
                        d['name'] = healed_name

        # 排序处理
        sort_col = getattr(table, '_sort_col', 0)
        sort_order = getattr(table, '_sort_order', Qt.SortOrder.AscendingOrder)

        def _get_sort_key(d):
            cols = [
                "代码", "名称", "时间", "成本", "数量", "昨收", 
                "涨幅", "DFF", 
                "5日线", "上轨", "SWS线", "防守价", 
                "分支", "建议", "仓位", "理由"
            ]
            col_name = cols[sort_col] if sort_col < len(cols) else "代码"
            
            main_key = ""
            if col_name == "代码": main_key = d.get('code', '')
            elif col_name == "名称": main_key = d.get('name', '')
            elif col_name == "时间": main_key = d.get('timestamp', '')
            elif col_name == "成本": main_key = float(d.get('entry_price', 0.0) or 0.0)
            elif col_name == "数量": main_key = float(d.get('volume', 0.0) or 0.0)
            elif col_name == "昨收": main_key = float(d.get('close', 0.0) or 0.0)
            elif col_name == "涨幅": main_key = float(d.get('percent', 0.0) or 0.0)
            elif col_name == "DFF": main_key = float(d.get('dff', 0.0) or 0.0)
            elif col_name == "5日线": main_key = float(d.get('predicted_ma5', 0.0) or 0.0)
            elif col_name == "上轨": main_key = float(d.get('upper_boll', 0.0) or 0.0)
            elif col_name == "SWS线": main_key = float(d.get('sws_support', 0.0) or 0.0)
            elif col_name == "防守价": main_key = float(d.get('hard_stop', 0.0) or 0.0)
            elif col_name == "分支":
                branch_name = d.get('branch_cn', d.get('active_branch', ''))
                priority_map = {
                    "5日线主升浪": 1,
                    "5日线极速支撑": 1,
                    "10日线反转": 2,
                    "10日线趋势": 2,
                    "SWS盈利线低吸": 3,
                    "SWS防守支撑": 3,
                    "60日线生死防守": 4,
                    "破位高位防震": 5
                }
                main_key = priority_map.get(branch_name, 99)
            elif col_name == "建议": main_key = d.get('action_cn', d.get('suggest_action', ''))
            elif col_name == "仓位": main_key = float(d.get('size_pct', 0.0) or 0.0)
            elif col_name == "理由": main_key = d.get('reason', '')
            
            # 使用元组隔离，主键相同时用代码排序
            # 主键为数值返回 0，主键为字符串返回 1，防止不同数据类型之间发生 Python 排序报错 (TypeError)
            is_num = 0 if isinstance(main_key, (int, float)) else 1
            return (is_num, main_key, d.get('code', ''))

        self._last_guidance_data = data
        data_sorted = sorted(data, key=_get_sort_key, reverse=(sort_order == Qt.SortOrder.DescendingOrder))
        
        # 稳定二次排序：确保重点关注的个股在任何情况下都在最顶层优先展示
        from global_favorites import GlobalFavoriteManager
        fav_mgr = GlobalFavoriteManager()
        is_fav = lambda x: 1 if x.get('code', '') in fav_mgr.favorite_stocks else 0
        data_sorted.sort(key=is_fav, reverse=True)

        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.blockSignals(True)
        table.setUpdatesEnabled(False)

        try:
            table.setRowCount(len(data_sorted))
            color_map = {
                "建仓": "#FF3333",
                "补仓": "#FFFF33",
                "回补": "#FFFF33",
                "分批大止盈": "#33FF33",
                "大止盈": "#33FF33",
                "止损": "#FF3399",
                "保持观察": "#A0A5B0",
                "观察": "#A0A5B0"
            }
            
            for i, d in enumerate(data_sorted):
                suggest_action = d.get('action_cn', d.get('suggest_action', '保持观察'))
                act_color = color_map.get(suggest_action, "#ffffff")
                
                # 填充各单元格
                self._fast_update_cell(table, i, 0, d.get('code', ''), data=d)
                
                stock_name = d.get('name', '')
                is_fav_stock = d.get('code', '') in fav_mgr.favorite_stocks
                display_name = f"⭐ {stock_name}" if is_fav_stock else stock_name
                self._fast_update_cell(table, i, 1, display_name, data=d, bold=is_fav_stock)
                self._fast_update_cell(table, i, 2, d.get('timestamp', '--'), data=d)
                self._fast_update_cell(table, i, 3, f"{d.get('entry_price', 0.0):.2f}", numeric_val=d.get('entry_price', 0.0), data=d)
                self._fast_update_cell(table, i, 4, f"{int(d.get('volume', 0)):,}", numeric_val=d.get('volume', 0), data=d)
                self._fast_update_cell(table, i, 5, f"{d.get('close', 0.0):.2f}", numeric_val=d.get('close', 0.0), data=d)
                
                # 当日涨幅与资金 DFF
                pct_val = d.get('percent', 0.0)
                pct_str = f"{pct_val:+.2f}%" if pct_val != 0.0 else "0.00%"
                pct_color = "#ff4444" if pct_val > 0 else ("#00ff88" if pct_val < 0 else "#ffffff")
                self._fast_update_cell(table, i, 6, pct_str, color_key=pct_color, numeric_val=pct_val, data=d)

                dff_val = d.get('dff', 0.0)
                dff_str = f"{dff_val:+.2f}" if dff_val != 0.0 else "0.00"
                dff_color = "#ffaa00" if dff_val > 0.5 else ("#ff4444" if dff_val > 0 else ("#00ff88" if dff_val < 0 else "#ffffff"))
                self._fast_update_cell(table, i, 7, dff_str, color_key=dff_color, numeric_val=dff_val, data=d)
                
                # 其他指标顺延
                self._fast_update_cell(table, i, 8, f"{d.get('predicted_ma5', 0.0):.2f}", numeric_val=d.get('predicted_ma5', 0.0), data=d)
                self._fast_update_cell(table, i, 9, f"{d.get('upper_boll', 0.0):.2f}", numeric_val=d.get('upper_boll', 0.0), data=d)
                self._fast_update_cell(table, i, 10, f"{d.get('sws_support', 0.0):.2f}", numeric_val=d.get('sws_support', 0.0), data=d)
                self._fast_update_cell(table, i, 11, f"{d.get('hard_stop', 0.0):.2f}", numeric_val=d.get('hard_stop', 0.0), data=d)
                
                branch_raw = d.get('branch_cn', d.get('active_branch', ''))
                branch_color_map = {
                    "5日线主升浪": "#00ffff",
                    "5日线极速支撑": "#00ffff",
                    "10日线反转": "#00ff88",
                    "10日线趋势": "#00ff88",
                    "SWS盈利线低吸": "#FFD700",
                    "SWS防守支撑": "#FFD700",
                    "60日线生死防守": "#ff00ff",
                    "破位高位防震": "#ff4444"
                }
                branch_emoji_map = {
                    "5日线主升浪": "🚀 5日线主升浪",
                    "5日线极速支撑": "🚀 5日线极速支撑",
                    "10日线反转": "🟢 10日线反转",
                    "10日线趋势": "🟢 10日线趋势",
                    "SWS盈利线低吸": "🟡 SWS盈利线低吸",
                    "SWS防守支撑": "🟡 SWS防守支撑",
                    "60日线生死防守": "🛡 60日线生死防守",
                    "破位高位防震": "🚨 破位高位防震"
                }
                branch_cn = branch_emoji_map.get(branch_raw, branch_raw)
                branch_color = branch_color_map.get(branch_raw, "#ffffff")
                self._fast_update_cell(table, i, 12, branch_cn, color_key=branch_color, bold=True, data=d)
                self._fast_update_cell(table, i, 13, suggest_action, color_key=act_color, bold=True, data=d)
                
                size_pct = d.get('size_pct', 0.0)
                self._fast_update_cell(table, i, 14, f"{size_pct*100:.1f}%", numeric_val=size_pct, data=d)
                self._fast_update_cell(table, i, 15, d.get('reason', ''), data=d)

            # 恢复选中状态
            if selected_code is not None:
                for row in range(table.rowCount()):
                    it = table.item(row, 0)
                    if it and it.text() == selected_code:
                        table.selectRow(row)
                        break
        finally:
            table.setSortingEnabled(was_sorting)
            # ⭐ [NEW] 每次重载数据重写单元格后，必须强制同步 Qt 标头小三角指示器的朝向，彻底消除指示状态丢失的 Bug
            table.horizontalHeader().setSortIndicator(sort_col, sort_order)
            table.blockSignals(False)
            table.setUpdatesEnabled(True)
            self._limit_table_column_widths(table)
            table.viewport().update()


    def _get_next_scan_time(self):
        """[Dragon] 计算下一个 30 分钟扫描节点"""
        now = datetime.now()
        cur_min_total = now.hour * 60 + now.minute
        # 交易节拍节点 (相对于 9:30 的偏移量)
        slots = [0, 30, 60, 90, 120, 240, 270, 300, 330] # 9:30, 10:00, 10:30...
        for s in slots:
            target_min = 570 + s
            if target_min > cur_min_total:
                h, m = target_min // 60, target_min % 60
                return f"{h:02d}:{m:02d}"
        return "15:00"

    def _update_status_carousel(self):
        """[MOD] 底部状态栏轮播逻辑"""
        if not self._carousel_messages:
            self.status_label.setText("⌛ 系统初始化中...")
            return
        self._carousel_idx = (self._carousel_idx + 1) % len(self._carousel_messages)
        self.status_label.setText(self._carousel_messages[self._carousel_idx])

    def _get_history_file_path(self):
        """获取预警历史存储路径"""
        config_dir = os.path.dirname(WINDOW_CONFIG_FILE)
        return os.path.join(config_dir, "market_alerts_history.json")

    def _load_alert_history(self):
        """[DATA] 从磁盘加载历史预警 (优先从 RAMDisk 加载，若无则从物理 SSD 加载并同步到 RAMDisk)"""
        ram_path = cct.get_ramdisk_path("market_alerts_history.json")
        path = None
        
        # 1. 优先尝试 RAMDisk
        if ram_path:
            ram_path_abs = os.path.abspath(ram_path)
            if os.path.exists(ram_path_abs):
                path = ram_path_abs
                logger.info(f"💾 [Dashboard] Found alert history in RAMDisk: {path}")
                
        # 2. 如果 RAMDisk 没有，fallback 到物理 SSD 路径
        if not path:
            ssd_path = self._get_history_file_path()
            if os.path.exists(ssd_path):
                path = ssd_path
                logger.info(f"💾 [Dashboard] Falling back to SSD for alert history: {path}")
                
        if not path or not os.path.exists(path):
            return
        
        try:
            # 🚀 [ROBUST] 优先尝试 utf-8，失败则尝试 gbk (兼容 Windows 可能存在的历史遗留编码)
            content = None
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    content = f.read()
            except UnicodeDecodeError:
                logger.warning(f"⚠️ [Dashboard] Alert history encoding issue, falling back to GBK...")
                try:
                    with open(path, 'r', encoding='gbk', errors='ignore') as f:
                        content = f.read()
                except Exception as gbk_err:
                    logger.error(f"❌ [Dashboard] Failed to read alert history with GBK fallback: {gbk_err}")
            
            if content:
                try:
                    history = json.loads(content)
                except json.JSONDecodeError as jde:
                    logger.error(f"❌ [Dashboard] Alert history JSON corrupted: {jde}. Backing up and resetting...")
                    bak_path = path + ".bak"
                    try:
                        import shutil
                        if os.path.exists(bak_path):
                            os.remove(bak_path)
                        shutil.copy2(path, bak_path)
                        logger.info(f"💾 [Dashboard] Corrupted alert history backed up to {bak_path}")
                    except Exception as backup_err:
                        logger.error(f"⚠️ [Dashboard] Failed to backup corrupted alert history: {backup_err}")
                    
                    try:
                        os.remove(path)
                        logger.info(f"🧹 [Dashboard] Removed corrupted alert history file to force self-healing.")
                    except Exception as rm_err:
                        logger.error(f"⚠️ [Dashboard] Failed to remove corrupted alert history: {rm_err}")
                    history = []
                
                if isinstance(history, list):
                    # [FIX] 启动时物理去重：仅保留每个事件（内容+个股）的最顶层记录
                    unique_alerts = []
                    seen_keys = set()
                    # 假定文件存储顺序是 [Newest -> Oldest]
                    for alert in history:
                        content = alert.get('content') or alert.get('message', '')
                        metadata = alert.get('metadata', {})
                        codes = sorted(metadata.get('codes', []) or [])
                        key = f"{content}_{','.join(codes)}"
                        if key not in seen_keys:
                            unique_alerts.append(alert)
                            seen_keys.add(key)
                    
                    self._hub_alerts = unique_alerts[:500] # 最多保留 500 条
                    
                    # 💡 [HASH-INIT] 初始化读取内容后的历史指纹哈希，防止刚启动时的冗余写入
                    loaded_fingerprint = tuple((x.get("time", ""), x.get("code", ""), x.get("message", "")) for x in self._hub_alerts)
                    self._last_saved_hash = hash(loaded_fingerprint)
                    
                    logger.info(f"✅ [Dashboard] Loaded {len(self._hub_alerts)} unique alert history records.")
                    
                    # 如果是从 SSD 加载的，且 RAMDisk 可用，同步一份到 RAMDisk 以便实盘写入
                    if path == self._get_history_file_path() and ram_path:
                        try:
                            ram_path_abs = os.path.abspath(ram_path)
                            ram_dir = os.path.dirname(ram_path_abs)
                            if not os.path.exists(ram_dir):
                                os.makedirs(ram_dir, exist_ok=True)
                            import shutil
                            if os.path.exists(ram_path_abs):
                                os.remove(ram_path_abs)
                            shutil.copy2(path, ram_path_abs)
                            logger.info(f"🔄 [Dashboard] Initialized and synced SSD history to RAMDisk: {ram_path_abs}")
                        except Exception as sync_err:
                            logger.error(f"⚠️ [Dashboard] Failed to sync SSD history to RAMDisk: {sync_err}")
                            
        except Exception as e:
            logger.error(f"❌ [Dashboard] Failed to load alert history: {e}")

    def _save_alert_history(self, force_ssd=False):
        """[DATA] 将当前预警持久化到磁盘 (原子替换写盘，保障文件不损坏，引入专属锁与 Windows 重试退避防 WinError 32)
        - 实盘高频阶段：优先写入 RAMDisk (防止 SSD 物理损耗)
        - 退出/强制阶段 (force_ssd=True)：写入物理 SSD 固态硬盘
        """
        ram_path = cct.get_ramdisk_path("market_alerts_history.json")
        if ram_path and not force_ssd:
            path = os.path.abspath(ram_path)
        else:
            path = self._get_history_file_path()
            
        tmp_path = path + ".tmp"
        
        # 确保父目录存在
        config_dir = os.path.dirname(path)
        if config_dir and not os.path.exists(config_dir):
            try:
                os.makedirs(config_dir, exist_ok=True)
            except Exception as d_err:
                logger.warning(f"⚠️ [Dashboard] Failed to create folder {config_dir}: {d_err}")
        
        # 🛡️ [LOCK] 临界区上锁保护，彻底排除本进程多线程下的写冲突
        with self._history_write_lock:
            try:
                # [FIX] 只保存最近 500 条 (Newest at front)
                to_save = self._hub_alerts[:500]
                
                # 💡 [HASH-DEDUP] 计算当前数据的指纹哈希，防范无变动的重复写盘
                # 提取关键字段生成不可变特征元组以防 value dict 无法直接 hash
                current_fingerprint = tuple((x.get("time", ""), x.get("code", ""), x.get("message", "")) for x in to_save)
                current_hash = hash(current_fingerprint)
                
                if current_hash == self._last_saved_hash:
                    # 内容指纹完全一致，短路返回，零 IO 损耗！
                    return
                
                # 先写入临时文件，确保中途被切断时原文件完好无损
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    json.dump(to_save, f, ensure_ascii=False, indent=2)
                
                # Windows 原子替换文件路径 (加入重试退避，抗御杀毒软件扫描及瞬间 IO 冲突)
                if os.path.exists(tmp_path):
                    for attempt in range(5):
                        try:
                            if os.path.exists(path):
                                os.remove(path)
                            os.rename(tmp_path, path)
                            self._last_saved_hash = current_hash # 成功写入，更新哈希标记
                            if force_ssd:
                                logger.info(f"💾 [Dashboard] Alert history successfully flushed to SSD: {path}")
                            else:
                                logger.debug(f"💾 [Dashboard] Alert history successfully written to RAMDisk: {path}")
                            break
                        except Exception as rename_err:
                            if attempt == 4:
                                raise rename_err
                            time.sleep(0.05) # 50ms 优雅回退
                        
            except Exception as e:
                logger.error(f"❌ [Dashboard] Failed to save alert history (force_ssd={force_ssd}): {e}")
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except:
                        pass

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = SignalDashboardPanel()
    window.show()
    sys.exit(app.exec())

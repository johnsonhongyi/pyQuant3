# -*- coding: utf-8 -*-
"""
ATS v2 QSS Stylesheet and Palette definitions.
Provides a premium dark mode, glassmorphism-inspired theme for the Qt6 terminal.
"""

DARK_THEME_QSS = """
/* Global Style */
QWidget {
    background-color: #121214;
    color: #e2e2e5;
    font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 9pt;
}

/* GroupBox styling */
QGroupBox {
    border: 1px solid #2e2e36;
    border-radius: 6px;
    margin-top: 1.2em;
    font-weight: bold;
    color: #aad4ff;
    padding: 10px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 5px;
}

/* Table and Tree Views */
QHeaderView::section {
    background-color: #1a1a1f;
    color: #aad4ff;
    padding: 2px 4px;
    border: 1px solid #2e2e36;
    font-weight: bold;
}
QTableWidget, QTreeView, QTreeWidget, QTableView {
    background-color: #18181c;
    alternate-background-color: #1f1f24;
    border: 1px solid #2e2e36;
    gridline-color: #2e2e36;
    selection-background-color: #1e334d;
}
QTableCornerButton::section {
    background-color: #1a1a1f;
    border: 1px solid #2e2e36;
}

/* TabWidget */
QTabWidget::pane {
    border: 1px solid #2e2e36;
    background-color: #18181c;
    top: -1px;
}
QTabBar::tab {
    background-color: #1a1a1f;
    color: #888899;
    border: 1px solid #2e2e36;
    border-bottom: none;
    padding: 6px 12px;
    margin-right: 2px;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
}
QTabBar::tab:selected {
    background-color: #18181c;
    color: #00ff88;
    font-weight: bold;
    border-bottom: 2px solid #00ff88;
}
QTabBar::tab:hover {
    color: #ffffff;
    background-color: #23232a;
}

/* ScrollBar styling */
QScrollBar:vertical {
    border: none;
    background-color: #121214;
    width: 10px;
    margin: 0px;
}
QScrollBar::handle:vertical {
    background-color: #2e2e36;
    min-height: 20px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background-color: #3e3e4a;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

/* PushButtons */
QPushButton {
    background-color: #222228;
    border: 1px solid #3e3e4a;
    color: #e2e2e5;
    padding: 5px 12px;
    border-radius: 4px;
    min-width: 60px;
}
QPushButton:hover {
    background-color: #2c2c35;
    border-color: #aad4ff;
    color: #ffffff;
}
QPushButton:pressed {
    background-color: #18181c;
}

/* ComboBox */
QComboBox {
    background-color: #1c1c22;
    border: 1px solid #3e3e4a;
    border-radius: 4px;
    padding: 4px;
    min-width: 80px;
}
QComboBox:hover {
    border-color: #aad4ff;
}
QComboBox QAbstractItemView {
    background-color: #1c1c22;
    border: 1px solid #3e3e4a;
    selection-background-color: #1e334d;
    selection-color: #ffffff;
}

/* CheckBox */
QCheckBox {
    spacing: 5px;
    color: #e2e2e5;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
}
QCheckBox::indicator:unchecked {
    border: 1px solid #3e3e4a;
    background-color: #1c1c22;
    border-radius: 3px;
}
QCheckBox::indicator:checked {
    border: 1px solid #00ff88;
    background-color: #1c1c22;
    image: url(dummy_checked); /* Fallback to styled marker if not found */
    border-radius: 3px;
}

/* ToolBar styling */
QToolBar {
    background-color: #1a1a1f;
    border-bottom: 1px solid #2e2e36;
    spacing: 6px;
    padding: 4px;
}

/* Status Bar */
QStatusBar {
    background-color: #1a1a1f;
    border-top: 1px solid #2e2e36;
    color: #ff9900;
    font-weight: bold;
}

/* ToolTip Styling (高对比暗黑金融质感，防 Windows 原生黑字看不清) */
QToolTip {
    background-color: #1a1a24;
    color: #f1f5f9;
    border: 1px solid #3e3e4a;
    border-radius: 4px;
    padding: 6px 8px;
    font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 9pt;
}
"""

COLOR_UP = "#ff4444"       # A-Share Up (Red)
COLOR_DOWN = "#33cc5a"     # A-Share Down (Green)
COLOR_STABLE = "#8e8e93"   # Stable (Grey)
COLOR_ACCENT = "#00ff88"   # Cyber Green / Active
COLOR_WARN = "#ff9900"     # Warning (Orange)
COLOR_INFO = "#aad4ff"     # Light Blue / Cyan

TOOLTIP_STYLE = """
/* ToolTip Styling (高对比暗黑金融质感，彻底消除 Windows 原生白底或黑字看不清) */
QToolTip {
    background-color: #1a1a24;
    color: #f1f5f9;
    border: 1px solid #3e3e4a;
    border-radius: 4px;
    padding: 6px 8px;
    font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 9pt;
}
"""


def apply_dark_tooltip_palette(widget_or_app=None):
    """
    初始化暗色 ToolTip 配色；传窗口时仅修改该窗口，传 app/None 时初始化应用。
    相同配色不重复设置，避免运行中的弹窗触发所有顶层窗口重新绘制。
    """
    try:
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtGui import QPalette, QColor
        app = widget_or_app if isinstance(widget_or_app, QApplication) else QApplication.instance()
        # 弹窗只改自己的 palette；全局初始化必须显式传 app 或不传参数。
        target = app if widget_or_app is None or widget_or_app is app else widget_or_app
        if target is not None:
            pal = target.palette()
            original = QPalette(pal)
            pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#1a1a24"))
            pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#f1f5f9"))
            if pal != original:
                target.setPalette(pal)
    except Exception:
        pass


def _insert_soft_breaks_for_long_tokens(text: str, threshold: int = 28) -> str:
    """对连续超长的无空白 ASCII 片段插入零宽空格，防止撑宽 ToolTip 卡片。"""
    if not text:
        return ""
    import re as _re

    def _break_token(match: "_re.Match[str]") -> str:
        tok = match.group(0)
        out: List[str] = []
        run = 0
        for ch in tok:
            out.append(ch)
            run += 1
            if ch in "_/,;]" and run >= 8:
                out.append("\u200b")
                run = 0
            elif run >= threshold:
                out.append("\u200b")
                run = 0
        return "".join(out)

    return _re.sub(rf"[A-Za-z0-9_./,:;=\[\]<>+\-]{{{threshold + 1},}}", _break_token, text)


def format_dark_tooltip_html(raw_text: str) -> str:
    """将纯文本或富文本提示转换为与融合梯度监视器一致的深色卡片 HTML。"""
    from html import escape as _escape
    import re as _re

    raw_text = str(raw_text or "").strip()
    if not raw_text:
        return ""
    base_wrap = (
        '<div style="color:#eceff4;'
        'font-family:&quot;Microsoft YaHei&quot;,&quot;Segoe UI&quot;,sans-serif;'
        'font-size:12px;line-height:150%;">'
    )
    if _re.match(r"<(?:div|html|table|p|span)\b", raw_text, _re.IGNORECASE):
        return base_wrap + raw_text + "</div>"

    _red_words = ("否决", "止损", "破位", "主杀", "诱多封禁", "不可买", "🚫")
    _red_prefixes = ("结构状态：", "动作指引：", "判断依据：", "依据：", "触发依据：", "可买度：", "否决：")
    _green_prefixes = ("判断依据：", "依据：", "触发依据：", "动作指引：")
    _yellow_prefixes = ("说明：", "提示：", "注意：", "结构状态：", "可买度：", "共振源：")

    lines = raw_text.splitlines()
    html_parts = [base_wrap]
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            html_parts.append('<div style="height:4px;"></div>')
            continue
        escaped = _escape(_insert_soft_breaks_for_long_tokens(line))
        if idx == 0 and ("|" in line or ("：" not in line and len(line) <= 36)):
            html_parts.append(
                f'<div style="font-size:13px;font-weight:600;color:#4dd0e1;margin-bottom:4px;">{escaped}</div>'
            )
        elif line.startswith("否决：") or (
            any(w in line for w in _red_words)
            and any(line.startswith(p) for p in _red_prefixes)
        ):
            html_parts.append(f'<div style="color:#ff8080;margin-top:3px;">{escaped}</div>')
        elif any(line.startswith(p) for p in _green_prefixes):
            html_parts.append(f'<div style="color:#c3e88d;margin-top:3px;">{escaped}</div>')
        elif any(line.startswith(p) for p in _yellow_prefixes):
            html_parts.append(f'<div style="color:#ffd75e;margin-top:3px;">{escaped}</div>')
        else:
            html_parts.append(f'<div style="color:#eceff4;margin-top:2px;">{escaped}</div>')
    html_parts.append("</div>")
    return "".join(html_parts)


def _build_dark_tooltip_classes():
    """惰性构建 PyQt6 DarkTipCard 与 DarkToolTipFilter，避免非 GUI 环境导入报错。"""
    from PyQt6.QtCore import QEvent, QObject, QRect, Qt
    from PyQt6.QtGui import QColor, QPainter, QPen, QTextDocument, QTextOption
    from PyQt6.QtWidgets import (
        QAbstractItemView,
        QApplication,
        QHeaderView,
        QLabel,
        QToolTip,
        QVBoxLayout,
        QWidget,
    )

    class _DarkTipCard(QWidget):
        """自绘深色圆角卡片 ToolTip：彻底绕开 Windows 原生 QTipLabel 白底浅字缺陷。"""

        def __init__(self) -> None:
            super().__init__(
                None,
                Qt.WindowType.ToolTip
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint,
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self._body = QLabel(self)
            self._body.setTextFormat(Qt.TextFormat.RichText)
            self._body.setWordWrap(True)
            self._body.setStyleSheet(
                "background:transparent;border:none;color:#eceff4;"
                "font-family:'Microsoft YaHei','Segoe UI',sans-serif;font-size:9pt;"
            )
            lay = QVBoxLayout(self)
            lay.setContentsMargins(14, 10, 14, 10)
            lay.addWidget(self._body)

        def set_html(self, html: str, max_width: int = 440) -> None:
            doc = QTextDocument()
            doc.setDefaultFont(self._body.font())
            opt = QTextOption()
            opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            doc.setDefaultTextOption(opt)
            doc.setDocumentMargin(0)
            doc.setHtml(html)
            doc.setTextWidth(-1)
            natural_w = math.ceil(doc.idealWidth())
            target_w = min(int(max_width), max(120, natural_w + 8))
            doc.setTextWidth(float(target_w))
            target_h = max(18, math.ceil(doc.size().height()) + 4)
            self._body.setFixedSize(target_w, target_h)
            self._body.setText(html)
            self.setFixedSize(target_w + 28, target_h + 20)

        def paintEvent(self, event) -> None:  # noqa: N802
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setBrush(QColor("#1e1f24"))
            p.setPen(QPen(QColor("#3d4048"), 1))
            p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 8, 8)

    class _DarkToolTipFilter(QObject):
        """窗口级深色卡片 ToolTip 拦截器（仅安装于目标窗口及其子控件，不污染 QApplication）。"""

        def __init__(self, parent_window: QWidget, max_width: int = 440) -> None:
            super().__init__(parent_window)
            self.window = parent_window
            self._max_width = max(160, int(max_width))
            self._tip_card = _DarkTipCard()
            self._installed_objs: List[Any] = []
            self._installed_ids = set()
            self._install_recursive(parent_window)

        def _install_one(self, target: Any) -> None:
            if target is None:
                return
            oid = id(target)
            if oid in self._installed_ids:
                return
            try:
                target.installEventFilter(self)
                self._installed_ids.add(oid)
                self._installed_objs.append(target)
            except Exception:
                pass

        def _install_recursive(self, root: QWidget) -> None:
            self._install_one(root)
            try:
                for child in root.findChildren(QWidget):
                    self._install_one(child)
                    if isinstance(child, QAbstractItemView):
                        vp = child.viewport()
                        if vp is not None:
                            self._install_one(vp)
                    if isinstance(child, QHeaderView):
                        vp = child.viewport()
                        if vp is not None:
                            self._install_one(vp)
            except Exception:
                pass

        def refresh_children(self) -> None:
            if self.window is not None:
                self._install_recursive(self.window)

        def hide_card(self) -> None:
            try:
                if self._tip_card is not None and self._tip_card.isVisible():
                    self._tip_card.hide()
            except RuntimeError:
                self._tip_card = None
            except Exception:
                pass

        def cleanup(self) -> None:
            for obj in self._installed_objs:
                try:
                    obj.removeEventFilter(self)
                except Exception:
                    pass
            self._installed_objs.clear()
            self._installed_ids.clear()
            try:
                if self._tip_card is not None:
                    self._tip_card.hide()
                    self._tip_card.close()
            except RuntimeError:
                pass
            except Exception:
                pass
            self._tip_card = None

        def _resolve_tip_text(self, obj: QWidget, event) -> str:
            pos = event.pos()
            if isinstance(obj, QHeaderView):
                header = obj
                idx = header.logicalIndexAt(pos)
                if idx >= 0 and header.model() is not None:
                    t = str(header.model().headerData(idx, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole) or "").strip()
                    if t:
                        return t
                return str(header.toolTip() or "").strip()

            parent = obj.parentWidget()
            if isinstance(parent, QHeaderView):
                header = parent
                idx = header.logicalIndexAt(pos)
                if idx >= 0 and header.model() is not None:
                    t = str(header.model().headerData(idx, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole) or "").strip()
                    if t:
                        return t
                return str(header.toolTip() or "").strip()

            view: Optional[QAbstractItemView] = None
            vpos = pos
            if isinstance(obj, QAbstractItemView):
                view = obj
                vp = view.viewport()
                if vp is not None:
                    vpos = vp.mapFrom(obj, pos)
            elif isinstance(parent, QAbstractItemView):
                view = parent
                vpos = pos

            if view is not None:
                index = view.indexAt(vpos)
                if index.isValid():
                    tip_text = str(index.data(Qt.ItemDataRole.ToolTipRole) or "").strip()
                    if tip_text:
                        if "\n" not in tip_text and not re.match(r"^\s*<", tip_text):
                            col_title = ""
                            if view.model() is not None:
                                col_title = str(
                                    view.model().headerData(index.column(), Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or ""
                                ).strip()
                            if col_title:
                                tip_text = f"{col_title}\n{tip_text}"
                        return tip_text
                return str(obj.toolTip() or "").strip()

            return str(obj.toolTip() or "").strip()

        def eventFilter(self, obj, event):  # noqa: N802
            try:
                if self._tip_card is None or not isinstance(obj, QWidget):
                    return False
                et = event.type()
                if et == QEvent.Type.ToolTip:
                    if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
                        self.hide_card()
                        return False
                    tip_text = self._resolve_tip_text(obj, event)
                    if not tip_text:
                        return False
                    try:
                        QToolTip.hideText()
                    except Exception:
                        pass
                    html = format_dark_tooltip_html(tip_text)
                    gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
                    screen = QApplication.screenAt(gpos) or QApplication.primaryScreen()
                    geo = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
                    max_w = max(120, min(self._max_width, geo.width() - 44))
                    self._tip_card.set_html(html, max_width=max_w)
                    card_w = self._tip_card.width()
                    card_h = self._tip_card.height()

                    target_x = gpos.x() + 14
                    target_y = gpos.y() + 18
                    if target_x + card_w > geo.right() - 8:
                        target_x = max(geo.left() + 8, gpos.x() - card_w - 6)
                    if target_y + card_h > geo.bottom() - 8:
                        target_y = max(geo.top() + 8, gpos.y() - card_h - 6)
                    target_x = max(geo.left() + 8, min(target_x, geo.right() - card_w - 8))
                    target_y = max(geo.top() + 8, min(target_y, geo.bottom() - card_h - 8))

                    self._tip_card.move(target_x, target_y)
                    self._tip_card.show()
                    self._tip_card.raise_()
                    return True
                if et in (
                    QEvent.Type.Leave,
                    QEvent.Type.MouseButtonPress,
                    QEvent.Type.MouseButtonDblClick,
                    QEvent.Type.KeyPress,
                    QEvent.Type.Wheel,
                    QEvent.Type.WindowDeactivate,
                    QEvent.Type.Hide,
                    QEvent.Type.Close,
                ):
                    self.hide_card()
                elif et == QEvent.Type.MouseMove and self._tip_card.isVisible():
                    self.hide_card()
            except Exception:
                pass
            try:
                return super().eventFilter(obj, event)
            except Exception:
                return False

    return _DarkTipCard, _DarkToolTipFilter


def install_dark_tooltip_card(window, max_width: int = 440):
    """在指定窗口及其所有子控件（含表格 viewport / 表头）安装深色圆角自动换行 ToolTip 卡片。"""
    _, filter_cls = _build_dark_tooltip_classes()
    flt = filter_cls(window, max_width=max_width)
    return flt


import math
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Optional, Union, List, Dict, Tuple


class _TimedRLock:
    """Reentrant process-local lock with a finite wait for UI/config callers."""
    def __init__(self, timeout_sec: float = 1.0):
        self._lock = threading.RLock()
        self._timeout_sec = max(0.0, float(timeout_sec))

    def __enter__(self):
        if not self._lock.acquire(timeout=self._timeout_sec):
            raise TimeoutError("Timed out waiting for the in-process config lock")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._lock.release()
        return False


CONFIG_FILE_LOCK = _TimedRLock()


@contextmanager
def _config_process_lock(config_path, timeout_ms=1000):
    """Serialize config read/merge/replace across ATS and its helper processes."""
    import hashlib
    import os
    import errno
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        normalized = os.path.normcase(os.path.abspath(config_path))
        mutex_name = "Local\\pyQuant3_config_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            wait_result = kernel32.WaitForSingleObject(handle, timeout_ms)
            if wait_result == 0x00000102:  # WAIT_TIMEOUT
                raise TimeoutError(f"Wait for config mutex {mutex_name} timed out after {timeout_ms}ms")
            if wait_result not in (0x00000000, 0x00000080):  # acquired / abandoned
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                # A named Local mutex is confined to one Windows logon session.
                # Byte locking a shared sidecar also serializes other sessions.
                import msvcrt
                lock_path = os.path.abspath(config_path) + ".lock"
                with open(lock_path, "a+b") as lock_file:
                    lock_file.seek(0, os.SEEK_END)
                    if lock_file.tell() == 0:
                        lock_file.write(b"0")
                        lock_file.flush()
                    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
                    while True:
                        lock_file.seek(0)
                        try:
                            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError as exc:
                            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                                raise
                            if time.monotonic() >= deadline:
                                raise TimeoutError(f"Wait for config file lock {lock_path} timed out") from exc
                            time.sleep(0.01)
                    try:
                        yield
                    finally:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                kernel32.ReleaseMutex(handle)
        finally:
            kernel32.CloseHandle(handle)
        return

    # Keep development runs on other platforms process-safe as well.
    import fcntl
    lock_file = open(config_path + ".lock", "a+b")
    try:
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for config lock after {timeout_ms}ms")
                time.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    finally:
        lock_file.close()

from PyQt6.QtWidgets import (
    QTableWidgetItem, QStyledItemDelegate, QStyleOptionViewItem, QStyle, 
    QApplication, QTabWidget, QToolButton, QTabBar
)
from PyQt6.QtCore import Qt, QModelIndex, QObject, QEvent
from PyQt6.QtGui import QColor, QPalette, QBrush

class ColorPreservingItemDelegate(QStyledItemDelegate):
    """
    量化金融终端专属 Delegate：
    当表格行被点击/选中 (Selected) 时，高亮背景正常呈现 (暗深蓝 #1e334d 或指定高亮背景)，
    但单元格自身的文字前景色 (红/绿/金/白/灰等) 100% 得到保留与保真渲染，绝不被白色/浅蓝覆盖！
    行为与左侧策略股票池 (QTreeWidget) 保持完全一致！
    """
    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex):
        super().initStyleOption(option, index)
        fg_data = index.data(Qt.ItemDataRole.ForegroundRole)
        if fg_data is not None:
            brush = fg_data if isinstance(fg_data, QBrush) else QBrush(QColor(fg_data))
            # 无论是否处于 Selected / Focused 状态，文本前景色均锁定为 item 显式指定的颜色
            option.palette.setBrush(QPalette.ColorGroup.Normal, QPalette.ColorRole.HighlightedText, brush)
            option.palette.setBrush(QPalette.ColorGroup.Active, QPalette.ColorRole.HighlightedText, brush)
            option.palette.setBrush(QPalette.ColorGroup.Inactive, QPalette.ColorRole.HighlightedText, brush)
            option.palette.setBrush(QPalette.ColorGroup.Disabled, QPalette.ColorRole.HighlightedText, brush)
            option.palette.setBrush(QPalette.ColorGroup.Normal, QPalette.ColorRole.Text, brush)
            option.palette.setBrush(QPalette.ColorGroup.Active, QPalette.ColorRole.Text, brush)


_CLEAN_TRANS = str.maketrans('', '', '⭐★🐉🔥⚡❄️💎👑🚀⚠️🔻⏳🔔🥇🥈🥉,%+￥$°')


class NumericTableWidgetItem(QTableWidgetItem):
    """
    量化金融终端增强型支持数值、日期与文本混合排序的表格项：
    1. 自动感知表头排序方向 (AscendingOrder / DescendingOrder)；
    2. 支持重点关注 (is_pinned=True) 置顶特权：无论升序降序，置顶行永远稳居表格最前，且置顶区内部与非置顶区内部均严格按所选列排序；
    3. 无论升序还是降序，有数据的单元格永远优先展示，无数据占位符 ('--', '', NaN, None) 永远沉底在区域最下方；
    4. 优先基于 UserRole 高精度浮点值与原始类型比较 (O(1))，支持千分位、百分比、正负号等混合文本解析；
    5. 智能区分日期 (YYYY-MM-DD) 与分类文本 (如 '前5日(C)')，杜绝正则误提取数字。
    """
    def __init__(self, value: Any = None, is_pinned: bool = False, raw_val: Any = None, pin_rank: int = 999):
        self.is_pinned = is_pinned or (pin_rank < 999)
        self.pin_rank = pin_rank if pin_rank < 999 else (0 if is_pinned else 999)
        self._raw_value = raw_val if raw_val is not None else value
        
        display_str = "--" if value is None else str(value)
        super().__init__(display_str)
        
        if raw_val is not None:
            self.set_raw_value(raw_val)
        elif isinstance(value, (int, float)) and not (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
            self.set_raw_value(value)
        else:
            self._reparse_raw_value(display_str)

    def setData(self, role: int, value: Any):
        """拦截 UserRole 写入，智能解析并清洗为真实数值或纯净数据，杜绝格式化字符串污染数值排序"""
        if role == Qt.ItemDataRole.UserRole:
            if value is None:
                self._raw_value = None
                super().setData(role, None)
                return
            if isinstance(value, (int, float)):
                if not (isinstance(value, float) and (math.isnan(value) or math.isinf(value))) and abs(value) < 99999900:
                    val_float = float(value)
                    self._raw_value = val_float
                    super().setData(role, val_float)
                else:
                    self._raw_value = None
                    super().setData(role, None)
                return
            # 传入的是字符串或其他对象，尝试解析出有效数值或数据
            parsed = self._extract_clean_value(value)
            self._raw_value = parsed
            super().setData(role, parsed)
            return

        super().setData(role, value)

    def setText(self, atext: str):
        if atext == super().text() and hasattr(self, '_raw_value') and self._raw_value is not None:
            return
        super().setText(atext)
        # 文本变更时重新解析并更新，杜绝复用 Item 时的历史脏数据残留
        self._reparse_raw_value(atext)

    def set_raw_value(self, raw_val: Any):
        """显式绑定真实数值/原始数据"""
        self._raw_value = raw_val
        if raw_val is not None:
            if isinstance(raw_val, (int, float)):
                if not (math.isnan(raw_val) or math.isinf(raw_val)) and abs(raw_val) < 99999900:
                    super().setData(Qt.ItemDataRole.UserRole, float(raw_val))
                else:
                    super().setData(Qt.ItemDataRole.UserRole, None)
            else:
                parsed = self._extract_clean_value(raw_val)
                self._raw_value = parsed
                super().setData(Qt.ItemDataRole.UserRole, parsed)
        else:
            super().setData(Qt.ItemDataRole.UserRole, None)

    def set_pin_status(self, is_pinned: bool, pin_rank: int = 999):
        """设置置顶状态与梯队"""
        self.is_pinned = is_pinned or (pin_rank < 999)
        self.pin_rank = pin_rank if pin_rank < 999 else (0 if is_pinned else 999)

    @staticmethod
    def _extract_clean_value(val_or_text: Any) -> Any:
        """从任意输入中提取用于排序的纯净浮点数、日期或文本 (微秒级高性能快速路径)"""
        if val_or_text is None:
            return None
        if isinstance(val_or_text, (int, float)):
            if not (isinstance(val_or_text, float) and (math.isnan(val_or_text) or math.isinf(val_or_text))) and abs(val_or_text) < 99999900:
                return float(val_or_text)
            return None

        t = str(val_or_text).strip()
        if not t or t in ("-", "--", "---", "null", "None", "nan", "NaN", "N/A", "未分类", "暂无") or t.lower() in ("nan", "none", "null", "n/a"):
            return None

        # ⚡ 快速路径 1：去除货币、百分比、正号后直接转 float
        s_clean = t.translate(_CLEAN_TRANS).strip()
        if s_clean:
            if '(' in s_clean and not any(k in t for k in ("前5日", "首日", "次新", "待上市", "N", "C")):
                s_clean = s_clean.split('(')[0].strip()
            try:
                val = float(s_clean)
                if not (math.isnan(val) or math.isinf(val)) and abs(val) < 99999900:
                    return val
            except (ValueError, TypeError):
                pass

        # 检查是否为日期格式 (YYYY-MM-DD 或 YYYY/MM/DD)
        if len(t) == 10 and (t[4] in ('-', '/') and t[7] in ('-', '/')) and t[:4].isdigit():
            return t

        return s_clean if s_clean else t

    def _reparse_raw_value(self, text_val: str):
        parsed = self._extract_clean_value(text_val)
        self._raw_value = parsed
        super().setData(Qt.ItemDataRole.UserRole, parsed)

    def _is_empty(self) -> bool:
        """判定当前单元格是否为无数据/缺失值占位符"""
        t = self.text().strip()
        t_clean = (
            t.replace('⭐', '').replace('★', '').replace('🐉', '').replace('🔥', '')
             .replace('⚡', '').replace('❄️', '').replace('💎', '').replace('👑', '')
             .replace('🚀', '').replace('⚠️', '').replace('🔻', '').strip()
        )
        if not t_clean or t_clean in ("-", "--", "---", "null", "None", "N/A", "未分类", "暂无", "nan", "NaN") or t_clean.lower() in ("nan", "none", "null", "n/a"):
            return True

        u = super().data(Qt.ItemDataRole.UserRole)
        if u is not None and isinstance(u, (int, float)):
            if math.isnan(u) or math.isinf(u) or abs(u) >= 99999900:
                return True
            return False

        if hasattr(self, '_raw_value') and isinstance(self._raw_value, (int, float)):
            if math.isnan(self._raw_value) or math.isinf(self._raw_value) or abs(self._raw_value) >= 99999900:
                return True
            return False

        return False

    def _get_sort_val(self, target=None):
        """提取用于精准比较的数值或规范化文本 (100% 确保数值型以 float 参与大小比较)"""
        item = target if target is not None else self
        if hasattr(item, '_is_empty') and item._is_empty():
            return None

        # 1. 优先使用 UserRole
        u = item.data(Qt.ItemDataRole.UserRole) if isinstance(item, QTableWidgetItem) else getattr(item, '_raw_value', None)
        if u is not None:
            if isinstance(u, (int, float)):
                if not (math.isnan(u) or math.isinf(u)) and abs(u) < 99999900:
                    return float(u)
                return None
            # 若 UserRole 为字符串，必须强制进行数值提取，绝不直接当作普通字符串返回
            parsed_u = self._extract_clean_value(u)
            if parsed_u is not None:
                return parsed_u

        # 2. 检查 _raw_value
        if hasattr(item, '_raw_value') and item._raw_value is not None:
            rv = item._raw_value
            if isinstance(rv, (int, float)):
                if not (math.isnan(rv) or math.isinf(rv)) and abs(rv) < 99999900:
                    return float(rv)
                return None
            parsed_rv = self._extract_clean_value(rv)
            if parsed_rv is not None:
                return parsed_rv

        # 3. 解析文本
        t = item.text().strip() if hasattr(item, 'text') else str(item).strip()
        return self._extract_clean_value(t)

    def __lt__(self, other):
        if not isinstance(other, QTableWidgetItem):
            return super().__lt__(other)

        # 检查所属表格的表头排序方向
        is_descending = False
        t = self.tableWidget() or (other.tableWidget() if isinstance(other, QTableWidgetItem) else None)
        if t is not None:
            header = t.horizontalHeader()
            if header is not None and hasattr(header, 'sortIndicatorOrder'):
                is_descending = (header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder)

        pinned_self = getattr(self, 'is_pinned', False)
        pinned_other = getattr(other, 'is_pinned', False)

        # 1. 置顶梯队 pin_rank 控制 (小 rank 永远排在前面，0: 今日事件 > 1: 重点关注 > 999: 普通项)
        r1 = getattr(self, 'pin_rank', (0 if getattr(self, 'is_pinned', False) else 999))
        r2 = getattr(other, 'pin_rank', (0 if getattr(other, 'is_pinned', False) else 999))

        if r1 != r2:
            if is_descending:
                # 降序模式下：排在前面的项判定为“更大” => self < other 为 (r1 > r2)
                return r1 > r2
            else:
                # 升序模式下：排在前面的项判定为“更小” => self < other 为 (r1 < r2)
                return r1 < r2

        # 2. 空值/缺失值沉底控制 (空值永远沉底在各自区域的最下方)
        empty_self = self._is_empty() if hasattr(self, '_is_empty') else (not self.text().strip() or self.text().strip() in ("-", "--", "---", "null", "None", "N/A"))
        empty_other = other._is_empty() if hasattr(other, '_is_empty') else (not other.text().strip() or other.text().strip() in ("-", "--", "---", "null", "None", "N/A"))

        if empty_self != empty_other:
            if is_descending:
                # 降序模式下：空值判定为“更小” => empty < non_empty 为 True (沉底)
                return empty_self
            else:
                # 升序模式下：空值判定为“更大” => empty < non_empty 为 False (沉底)
                return not empty_self

        # 两者都是空值：保持文本字典序
        if empty_self and empty_other:
            return self.text() < other.text()

        # 3. 提取排序值进行比较 (严格区分 float 数值与纯文本)
        v1 = self._get_sort_val(self)
        v2 = self._get_sort_val(other) if hasattr(other, '_get_sort_val') else self._get_sort_val(other)

        if v1 is not None and v2 is not None:
            # 纯数值比较 (float vs float, int vs float 等)
            if isinstance(v1, (int, float)) and isinstance(v2, (int, float)):
                if v1 != v2:
                    return float(v1) < float(v2)
                return self.text() < other.text()

            # 纯字符串比较
            if isinstance(v1, str) and isinstance(v2, str):
                if v1 != v2:
                    return v1 < v2
                return self.text() < other.text()

            # 混合类型：转为字符串比较
            s1 = str(v1)
            s2 = str(v2)
            if s1 != s2:
                return s1 < s2
            return self.text() < other.text()

        return self.text() < other.text()


class PinnedNumericTableWidgetItem(NumericTableWidgetItem):
    """
    带优先置顶 (Pinned) 感知与 pin_rank 次序保护的 QTableWidgetItem。
    完全继承统一的 NumericTableWidgetItem 高性能多梯队排序引擎。
    """
    def __init__(self, text: Any, is_pinned: bool = False, pin_rank: int = 999, header_view=None, raw_val: Any = None):
        super().__init__(value=text, is_pinned=is_pinned, raw_val=raw_val, pin_rank=pin_rank)
        self.header_view = header_view


from PyQt6.QtCore import QObject, QEvent

class ShowEventFilter(QObject):
    def __init__(self, target, restore_callback=None):
        super().__init__(target)
        self.target = target
        self.restore_callback = restore_callback
        
    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Paint):
            self.target._has_been_visible = True
            if self.restore_callback and not getattr(self.target, "_has_been_restored", False):
                self.target._has_been_restored = True
                self.restore_callback()
        return False


def auto_fit_columns_once(table_or_tree, config_key, max_widths=None):
    """
    Auto-adjusts columns to contents only once (when data is first loaded),
    but only if no saved state exists in window_config.json.
    """
    import os
    import json
    from sys_utils import get_app_root, get_conf_path
    from PyQt6.QtWidgets import QApplication
    
    # If we are currently changing font size, do not auto-adjust
    app = QApplication.instance()
    if app and getattr(app, "_is_updating_font", False):
        return
        
    # If already auto-adjusted in this session, skip
    if getattr(table_or_tree, "_auto_adjusted", False):
        return

    # If there is a saved configuration state for this table/tree, do not auto-adjust
    # because we want to respect the user's saved manual adjustments!
    config_path = get_conf_path("window_config.json", get_app_root())
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
                if config_key in config_data:
                    table_or_tree._auto_adjusted = True
                    return
        except Exception:
            pass

    # Block signals to prevent triggering saveState while we auto-adjust
    header = table_or_tree.horizontalHeader() if hasattr(table_or_tree, "horizontalHeader") else table_or_tree.header()
    if header:
        header.blockSignals(True)

    # Perform auto-fit
    if hasattr(table_or_tree, "resizeColumnsToContents"):
        table_or_tree.resizeColumnsToContents()
    else:
        # For QTreeWidget, resizeColumnToContents for each column
        for col in range(table_or_tree.columnCount()):
            table_or_tree.resizeColumnToContents(col)

    # Apply digital/numeric column extra narrow spacing and maximum width limits
    col_count = table_or_tree.columnCount()
    for col in range(col_count):
        header_text = ""
        if hasattr(table_or_tree, "horizontalHeaderItem"):
            item = table_or_tree.horizontalHeaderItem(col)
            if item:
                header_text = item.text()
        elif hasattr(table_or_tree, "headerItem"):
            item = table_or_tree.headerItem()
            if item:
                header_text = item.text(col)

        is_numeric = any(k in header_text for k in ["代码", "价格", "价", "数量", "股", "额", "市值", "盈亏", "偏离", "比例", "占仓", "连板", "序号"])
        
        curr_w = table_or_tree.columnWidth(col)
        if is_numeric:
            # For numeric columns, make them tight: fit content tightly (reduce default padding)
            table_or_tree.setColumnWidth(col, max(55, curr_w - 6))
        
        # Apply max widths if specified
        if max_widths and col in max_widths:
            max_w = max_widths[col]
            if table_or_tree.columnWidth(col) > max_w:
                table_or_tree.setColumnWidth(col, max_w)

    if header:
        header.blockSignals(False)

    table_or_tree._auto_adjusted = True


def apply_dark_theme(widget):
    """为指定 Widget/Dialog 应用与 ATS 100% 绝对一致的极致暗黑高质主题 QSS"""
    if widget:
        if widget.styleSheet() != DARK_THEME_QSS:
            widget.setStyleSheet(DARK_THEME_QSS)
        apply_dark_tooltip_palette(widget)


def setup_header_persistence(table_or_tree, config_key, default_widths=None, max_widths=None, storage_path=None,
                             *, save_on_change=True):
    """
    为 QTableWidget、QTableView 或 QTreeWidget 的水平 header 绑定跨会话自动保存与恢复状态，
    并实现列宽合理拉伸与最大宽度限制。
    save_on_change=False 时由窗口关闭或应用退出触发保存。
    """
    from PyQt6.QtCore import QByteArray, QTimer, Qt
    from PyQt6.QtWidgets import QHeaderView

    header = table_or_tree.horizontalHeader() if hasattr(table_or_tree, "horizontalHeader") else table_or_tree.header()
    if not header:
        return

    layout_config_key = f"{config_key}_layout_v1"
    missing = object()

    def load_node(key, default=None):
        if storage_path:
            value = load_config_node(key, missing, config_path=storage_path)
            if value is not missing:
                return value
        # One-time migration fallback for layouts saved before dedicated files.
        return load_config_node(key, default)

    def section_ids():
        ids = []
        occurrences = {}
        for logical in range(header.count()):
            item = table_or_tree.horizontalHeaderItem(logical) if hasattr(table_or_tree, "horizontalHeaderItem") else None
            if item is None and hasattr(table_or_tree, "headerItem"):
                item = table_or_tree.headerItem()
            label = item.text(logical) if item is not None and hasattr(item, "text") and not hasattr(table_or_tree, "horizontalHeaderItem") else (
                item.text() if item is not None else ""
            )
            if not label and not hasattr(table_or_tree, "columnCount"):
                label = table_or_tree.model().headerData(logical, Qt.Orientation.Horizontal)
            label = str(label or f"#{logical}").strip()
            occurrence = occurrences.get(label, 0)
            occurrences[label] = occurrence + 1
            ids.append(f"{label}|{occurrence}")
        return ids

    # Enable interactive resizing for all columns
    header.blockSignals(True)
    for col in range(header.count()):
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
    header.blockSignals(False)

    table_or_tree._is_restoring_header = True
    saved_header_state = None

    def save_action(sync=False):
        nonlocal saved_header_state
        if getattr(table_or_tree, "_is_restoring_header", False) is True:
            return
        # 门禁 1: 表格必须已成功完成过至少一次恢复，杜绝未恢复前的脏状态落盘
        if not getattr(table_or_tree, "_has_been_restored", False):
            return
        # 门禁 2: 表格必须真实展现过或当前物理可见
        if not getattr(table_or_tree, "_has_been_visible", False) and not table_or_tree.isVisible():
            return
        try:
            header_state = header.saveState()
            if not save_on_change and header_state == saved_header_state:
                return
            state_hex = header_state.toHex().data().decode("utf-8")
            layout = [
                {
                    "id": section_id,
                    "visual": header.visualIndex(logical),
                    "width": header.sectionSize(logical),
                    "hidden": header.isSectionHidden(logical),
                }
                for logical, section_id in enumerate(section_ids())
            ]
            queued = save_config_nodes_async(
                {config_key: state_hex, layout_config_key: layout},
                config_path=storage_path,
            )
            if not queued:
                print(f"[HeaderPersistence] Config write queue full; update rejected for {config_key}")
            else:
                if not save_on_change:
                    saved_header_state = header_state
                if sync and not flush_config_writer(timeout_sec=1.0):
                    print(f"[HeaderPersistence] Config write flush timed out for {config_key}")
        except RuntimeError:
            pass
        except Exception as e:
            if "has been deleted" not in str(e):
                print(f"[HeaderPersistence] Failed to save state for {config_key}: {e}")

    def apply_max_width_limits():
        if max_widths:
            header.blockSignals(True)
            for col, max_w in max_widths.items():
                if col < header.count():
                    curr_w = table_or_tree.columnWidth(col)
                    if curr_w > max_w:
                        table_or_tree.setColumnWidth(col, max_w)
            header.blockSignals(False)

    def apply_default_widths():
        if not default_widths:
            return
        header.blockSignals(True)
        if isinstance(default_widths, dict):
            for col, width in default_widths.items():
                col_idx = None
                if isinstance(col, int):
                    col_idx = col
                elif isinstance(col, str):
                    if col.isdigit():
                        col_idx = int(col)
                    else:
                        for i in range(header.count()):
                            item = table_or_tree.horizontalHeaderItem(i) if hasattr(table_or_tree, "horizontalHeaderItem") else None
                            if item and item.text() == col:
                                col_idx = i
                                break
                if col_idx is not None and col_idx < header.count():
                    table_or_tree.setColumnWidth(col_idx, width)
        elif isinstance(default_widths, list):
            for col, width in enumerate(default_widths):
                if col < header.count():
                    table_or_tree.setColumnWidth(col, width)
        header.blockSignals(False)

    def restore_action():
        nonlocal saved_header_state
        table_or_tree._is_restoring_header = True
        col_count = header.count()
        # Model-backed tables read the last atomically committed snapshot without waiting on a writer.
        read_node = load_node
        if not hasattr(table_or_tree, "columnCount"):
            snapshot = load_config_snapshot()
            if storage_path:
                snapshot.update(load_config_snapshot(storage_path))
            read_node = snapshot.get
        restored = False
        try:
            state_hex = read_node(config_key)
            if state_hex and isinstance(state_hex, str):
                header.blockSignals(True)
                restored = bool(header.restoreState(QByteArray.fromHex(state_hex.encode("utf-8"))))
                header.blockSignals(False)
        except Exception as e:
            print(f"[HeaderPersistence] Failed to restore state for {config_key}: {e}")

        # QHeaderView.saveState is all-or-nothing when dynamic columns are added
        # or removed. Restore matching sections by stable header label as a fallback.
        # 🛡️ 核心门禁：只有当二进制 saveState 无法恢复 (例如列数发生变化) 时才执行 fallback layout 恢复！
        layout_restored = False
        if not restored:
            try:
                saved_layout = read_node(layout_config_key, [])
                current_ids = section_ids()
                saved_by_id = {entry.get("id"): entry for entry in saved_layout if isinstance(entry, dict)}
                matched = [(logical, saved_by_id[section_id]) for logical, section_id in enumerate(current_ids) if section_id in saved_by_id]
                if matched:
                    header.blockSignals(True)
                    for logical, entry in matched:
                        width = entry.get("width")
                        # 过滤掉被污染的 100 默认占位宽度，如有 default_widths 则优先使用
                        if isinstance(width, int) and width > 0:
                            header.resizeSection(logical, width)
                        header.setSectionHidden(logical, bool(entry.get("hidden", False)))
                    ordered = sorted(matched, key=lambda pair: int(pair[1].get("visual", pair[0])))
                    for target_visual, (logical, _entry) in enumerate(ordered):
                        current_visual = header.visualIndex(logical)
                        if current_visual != target_visual:
                            header.moveSection(current_visual, target_visual)
                    header.blockSignals(False)
                    layout_restored = True
            except Exception as e:
                header.blockSignals(False)
                print(f"[HeaderPersistence] Failed to restore named layout for {config_key}: {e}")

        # 无论是否恢复成功，强制把所有列设回 Interactive 拖拽模式，防止 restoreState 恢复了历史配置中其他非交互的 resizeMode
        header.blockSignals(True)
        for col in range(col_count):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        header.blockSignals(False)

        if not restored and not layout_restored:
            apply_default_widths()

        # Repair only an unmistakable legacy placeholder snapshot; preserve
        # mixed widths because they may represent deliberate user choices.
        elif restored and default_widths and col_count >= 3 and all(
            table_or_tree.columnWidth(col) == 100 for col in range(col_count)
        ):
            apply_default_widths()

        apply_max_width_limits()
        if not save_on_change:
            saved_header_state = header.saveState()
        table_or_tree._is_restoring_header = False
        table_or_tree._has_been_restored = True

    table_or_tree.save_header_state = lambda sync=True: save_action(sync=sync)
    table_or_tree.restore_header_state = restore_action

    table_or_tree._has_been_visible = table_or_tree.isVisible()
    table_or_tree._has_been_restored = False
    
    event_filter = ShowEventFilter(table_or_tree, restore_action)
    table_or_tree.installEventFilter(event_filter)
    table_or_tree._show_event_filter = event_filter

    if table_or_tree._has_been_visible:
        restore_action()
    else:
        apply_max_width_limits()
        table_or_tree._is_restoring_header = False

    save_timer = None
    if save_on_change:
        save_timer = QTimer(table_or_tree)
        save_timer.setSingleShot(True)
        save_timer.setInterval(300)
        save_timer.timeout.connect(save_action)

    def schedule_save(*_signal_args):
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app and getattr(app, "_is_updating_font", False):
            return
        # 若当前正处于初始化/恢复过程，强行剥离落盘响应，防止重置配置！
        if getattr(table_or_tree, "_is_restoring_header", False) is True:
            return
        # 严格门禁：未成功完成过恢复或从未可见，绝对禁止启动落盘定时器！
        if not getattr(table_or_tree, "_has_been_restored", False):
            return
        if not table_or_tree.isVisible() and not getattr(table_or_tree, "_has_been_visible", False):
            return

        table_or_tree._has_been_visible = True
        if save_timer is not None:
            save_timer.start()

    def on_section_resized(logical_index, _old_size, new_size):
        if getattr(table_or_tree, "_is_restoring_header", False) is True:
            return
        if not getattr(table_or_tree, "_has_been_restored", False):
            return
        if max_widths and logical_index in max_widths and new_size > max_widths[logical_index]:
            header.blockSignals(True)
            table_or_tree.setColumnWidth(logical_index, max_widths[logical_index])
            header.blockSignals(False)
        schedule_save()

    header.sectionResized.connect(on_section_resized)
    header.sectionMoved.connect(schedule_save)

    # Flush debounced changes when the application exits; otherwise a quick
    # restart can close the window before the delayed write reaches disk.
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance()
    if app:
        import weakref
        save_registry = getattr(app, "_header_persistence_save_registry", None)
        if save_registry is None:
            save_registry = []
            app._header_persistence_save_registry = save_registry
        if not any(widget_ref() is table_or_tree for widget_ref in save_registry):
            save_registry.append(weakref.ref(table_or_tree))
        table_or_tree._header_persistence_save_action = save_action
        if not getattr(app, "_header_persistence_flush_hooked", False):
            app.aboutToQuit.connect(_flush_registered_header_states)
            app._header_persistence_flush_hooked = True


    # Protect callback reference from garbage collection
    if not hasattr(table_or_tree, "_persistence_callbacks"):
        table_or_tree._persistence_callbacks = {}
    table_or_tree._persistence_callbacks[config_key] = schedule_save


def parse_bool_config(val, default: bool = False) -> bool:
    """稳健解析各类配置值为布尔值 (支持 bool, str, int 等)"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    val_str = str(val).strip().lower()
    if val_str in ("true", "1", "yes", "on"):
        return True
    if val_str in ("false", "0", "no", "off", ""):
        return False
    return default


def load_config_snapshot(config_path=None):
    """Read the atomically published config once without waiting on a writer."""
    import json
    import logging
    from sys_utils import get_app_root, get_conf_path

    path = config_path or get_conf_path("window_config.json", get_app_root())
    try:
        with open(path, 'r', encoding='utf-8') as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("读取窗口配置失败: %s", path, exc_info=True)
        return {}


def load_config_node(key: str, default=None, config_path=None):
    """线程安全读取持久化配置节点，支持默认窗口配置或独立配置文件。"""
    import os
    import json
    import time
    from sys_utils import get_app_root, get_conf_path
    
    cfg_path = config_path or get_conf_path("window_config.json", get_app_root())
    
    for attempt in range(5):
        try:
            with CONFIG_FILE_LOCK:
                if os.path.exists(cfg_path):
                    with open(cfg_path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    if isinstance(data, dict) and key in data:
                        return data[key]
            return default
        except (PermissionError, OSError, json.JSONDecodeError):
            # 遇到 Windows 瞬时文件锁竞争或正在原子替换，微休眠退避后重试
            time.sleep(0.03 * (attempt + 1))
        except Exception as ex:
            if attempt == 4:
                print(f"[ConfigHelper] 读取节点 {key} 异常: {ex}")
            time.sleep(0.03)
    return default


def save_config_nodes(key_val_dict: dict, config_path=None) -> bool:
    """线程及进程安全地增量原子保存配置节点，避免 ATS/辅助进程互相覆盖配置。
    具备重试与防覆盖保护，绝不使用空字典覆盖已有物理配置。
    """
    if not key_val_dict or not isinstance(key_val_dict, dict):
        return False

    import os
    import json
    import time
    import tempfile
    from sys_utils import get_app_root, get_conf_path

    cfg_path = config_path or get_conf_path("window_config.json", get_app_root())
    os.makedirs(os.path.dirname(os.path.abspath(cfg_path)), exist_ok=True)
    
    try:
        with CONFIG_FILE_LOCK:
            with _config_process_lock(cfg_path):
                for attempt in range(5):
                    data = {}
                    file_existed_and_valid = False
                    if os.path.exists(cfg_path):
                        try:
                            with open(cfg_path, 'r', encoding='utf-8') as f:
                                loaded = json.load(f)
                                if isinstance(loaded, dict):
                                    data = loaded
                                    file_existed_and_valid = True
                        except Exception:
                            time.sleep(0.03 * (attempt + 1))
                            continue
                    else:
                        file_existed_and_valid = True

                    # 如果文件存在但读取解析失败，避免直接用 {} 抹掉整盘配置，在第 3 次重试失败前不盲目覆写
                    if not file_existed_and_valid:
                        time.sleep(0.03 * (attempt + 1))
                        continue

                    # 增量合并字典
                    for k, v in key_val_dict.items():
                        data[k] = v

                    tmp_path = None
                    try:
                        temp_dir = os.path.dirname(cfg_path) or "."
                        fd, tmp_path = tempfile.mkstemp(dir=temp_dir, prefix="win_cfg_", suffix=".tmp", text=True)
                        with os.fdopen(fd, 'w', encoding='utf-8') as f:
                            json.dump(data, f, ensure_ascii=False, indent=2)

                        # Windows 下 os.replace 遇到并发读时重试
                        replaced = False
                        for rep_attempt in range(3):
                            try:
                                os.replace(tmp_path, cfg_path)
                                replaced = True
                                break
                            except (PermissionError, OSError):
                                time.sleep(0.03)
                        if replaced:
                            return True
                    except Exception:
                        pass
                    finally:
                        if tmp_path and os.path.exists(tmp_path):
                            try:
                                os.remove(tmp_path)
                            except Exception:
                                pass
                    time.sleep(0.03 * (attempt + 1))
    except Exception as ex:
        print(f"[ConfigHelper] 配置跨进程锁获取/写入失败: {ex}")

    print(f"[ConfigHelper] 警告: 写入节点 {list(key_val_dict.keys())} 失败")
    return False


def save_config_nested_nodes(key: str, updates: dict, config_path: str) -> bool:
    """Merge a dictionary node under the same lock as other config writers."""
    import json
    import os
    import tempfile
    import time
    tmp_path = None
    try:
        cfg_dir = os.path.dirname(os.path.abspath(config_path))
        if cfg_dir:
            os.makedirs(cfg_dir, exist_ok=True)
        with CONFIG_FILE_LOCK, _config_process_lock(config_path):
            data = {}
            if os.path.exists(config_path):
                with open(config_path, encoding="utf-8") as stream:
                    data = json.load(stream)
            if not isinstance(data, dict):
                raise ValueError("configuration root must be an object")
            node = data.get(key, {})
            if not isinstance(node, dict):
                raise ValueError("configuration node must be an object")
            node.update(updates)
            data[key] = node
            fd, tmp_path = tempfile.mkstemp(dir=cfg_dir, prefix="win_cfg_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            for rep_attempt in range(3):
                try:
                    os.replace(tmp_path, config_path)
                    tmp_path = None
                    break
                except (PermissionError, OSError):
                    if rep_attempt == 2:
                        raise
                    time.sleep(0.03)
        return True
    except (OSError, ValueError, TypeError, TimeoutError) as exc:
        print(f"[ConfigHelper] 更新配置节点 {key} 失败: {exc}")
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def save_config_node(key: str, val, config_path=None) -> bool:
    """线程安全地原子保存指定配置节点。"""
    return save_config_nodes({key: val}, config_path=config_path)


class BoundedConfigWriter:
    """有界合并异步配置写入器，将主线程同步磁盘 I/O 剥离至后台，支持超时控制与退出 Flush。"""
    _instance: Optional['BoundedConfigWriter'] = None
    _lock = threading.Lock()

    def __init__(self, max_capacity: int = 500):
        self._max_capacity = max(1, int(max_capacity))
        self._pending: Dict[Tuple[str, str], Any] = {}
        self._inflight: Dict[Tuple[str, str], Any] = {}
        self._cv = threading.Condition(threading.Lock())
        self._running = True
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="BoundedConfigWriter")
        self._worker_thread.start()

    @classmethod
    def get_instance(cls) -> 'BoundedConfigWriter':
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def enqueue(self, key_val_dict: dict, config_path: Optional[str] = None,
                timeout_sec: float = 0.05) -> bool:
        if not key_val_dict or not isinstance(key_val_dict, dict):
            return False
        cfg_path = config_path or ""
        updates = {(cfg_path, key): value for key, value in key_val_dict.items()}
        if len(updates) > self._max_capacity:
            return False
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        with self._cv:
            while True:
                occupied = set(self._pending).union(self._inflight)
                additions = set(updates).difference(occupied)
                if len(occupied) + len(additions) <= self._max_capacity:
                    self._pending.update(updates)
                    self._cv.notify_all()
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cv.wait(timeout=remaining)

    def flush(self, timeout_sec: float = 1.0) -> bool:
        """带超时门禁的同步 Flush，应用退出时等待落盘，超时强制退出绝不卡死。"""
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        with self._cv:
            while self._pending or self._inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cv.wait(timeout=remaining)
            return True

    def _worker_loop(self):
        while self._running:
            batch_by_file: Dict[Optional[str], dict] = {}
            with self._cv:
                while not self._pending and self._running:
                    self._cv.wait(timeout=0.2)
                if not self._running and not self._pending:
                    break
                batch = self._pending
                self._inflight = dict(batch)
                for (cfg_path, k), v in batch.items():
                    path_key = cfg_path if cfg_path else None
                    batch_by_file.setdefault(path_key, {})[k] = v
                self._pending.clear()

            failed = set()
            for path_key, kvs in batch_by_file.items():
                try:
                    if not save_config_nodes(kvs, config_path=path_key):
                        failed.update((path_key or "", key) for key in kvs)
                except Exception as ex:
                    print(f"[BoundedConfigWriter] 写入节点 {list(kvs.keys())} 异常: {ex}")
                    failed.update((path_key or "", key) for key in kvs)

            with self._cv:
                for key in failed:
                    if key not in self._pending:
                        self._pending[key] = self._inflight[key]
                self._inflight.clear()
                self._cv.notify_all()
            if failed:
                time.sleep(0.05)


def save_config_nodes_async(key_val_dict: dict, config_path=None) -> bool:
    """非阻塞有界异步写入配置节点，保护主线程零卡顿。"""
    return BoundedConfigWriter.get_instance().enqueue(key_val_dict, config_path=config_path)


def save_config_node_async(key: str, val, config_path=None) -> bool:
    """Use the shared bounded writer for GUI configuration changes."""
    accepted = save_config_nodes_async({key: val}, config_path=config_path)
    if not accepted:
        print(f"[ConfigWriter] Could not enqueue config key: {key}")
    return accepted


def flush_config_writer(timeout_sec: float = 1.0) -> bool:
    """带超时门禁同步 Flush 待保存配置。"""
    return BoundedConfigWriter.get_instance().flush(timeout_sec=timeout_sec)


def _flush_registered_header_states():
    """Queue every live table state before spending one shared shutdown deadline."""
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance()
    registry = getattr(app, "_header_persistence_save_registry", []) if app else []
    live_refs = []
    for widget_ref in registry:
        widget = widget_ref()
        if widget is None:
            continue
        live_refs.append(widget_ref)
        try:
            save_action = getattr(widget, "_header_persistence_save_action", None)
            if save_action:
                save_action()
        except RuntimeError:
            continue
        except Exception as exc:
            print(f"[HeaderPersistence] Shutdown enqueue failed: {exc}")
    if app:
        app._header_persistence_save_registry = live_refs
    if not flush_config_writer(timeout_sec=1.0):
        print("[HeaderPersistence] Shutdown config flush timed out after 1000ms")



class TabDirectSwitchEventFilter(QObject):
    """
    当 QTabWidget 的 QTabBar 因空间狭小出现左右滚动箭头 (QToolButton) 或鼠标在 TabBar 上滚动时，
    直接在 Tab 之间切换页面，而不是仅仅微调滚动像素，极大提升用户体验。
    """
    def __init__(self, tab_widget: QTabWidget):
        super().__init__(tab_widget)
        self.tab_widget = tab_widget
        self._installed_buttons = set()
        tb = self.tab_widget.tabBar()
        if tb:
            tb.installEventFilter(self)
            self._scan_and_install_buttons()

    def _scan_and_install_buttons(self):
        tb = self.tab_widget.tabBar()
        if not tb:
            return
        from PyQt6.QtWidgets import QToolButton
        for btn in tb.findChildren(QToolButton):
            if btn not in self._installed_buttons:
                btn.installEventFilter(self)
                self._installed_buttons.add(btn)

    def eventFilter(self, obj, event):
        from PyQt6.QtWidgets import QToolButton, QTabBar
        from PyQt6.QtCore import QEvent, Qt
        
        # 1. 动态监听新生成的子按钮或尺寸变化
        if event.type() in (QEvent.Type.ChildAdded, QEvent.Type.Show, QEvent.Type.Resize):
            self._scan_and_install_buttons()

        # 2. 滚轮在 TabBar 上直接循环切页
        if isinstance(obj, QTabBar) and event.type() == QEvent.Type.Wheel:
            count = self.tab_widget.count()
            if count > 1:
                cur = self.tab_widget.currentIndex()
                if event.angleDelta().y() < 0:
                    self.tab_widget.setCurrentIndex((cur + 1) % count)
                else:
                    self.tab_widget.setCurrentIndex((cur - 1 + count) % count)
                return True

        # 3. 拦截 QToolButton 点击并直接切页
        if isinstance(obj, QToolButton) and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            if event.type() == QEvent.Type.MouseButtonRelease:
                count = self.tab_widget.count()
                if count > 1:
                    cur = self.tab_widget.currentIndex()
                    arrow = obj.arrowType()
                    if arrow == Qt.ArrowType.LeftArrow:
                        self.tab_widget.setCurrentIndex((cur - 1 + count) % count)
                    elif arrow == Qt.ArrowType.RightArrow:
                        self.tab_widget.setCurrentIndex((cur + 1) % count)
                    else:
                        tb = self.tab_widget.tabBar()
                        btns = sorted([b for b in tb.findChildren(QToolButton) if b.isVisible()], key=lambda x: x.x())
                        if btns and obj == btns[0]:
                            self.tab_widget.setCurrentIndex((cur - 1 + count) % count)
                        else:
                            self.tab_widget.setCurrentIndex((cur + 1) % count)
            return True
            
        return super().eventFilter(obj, event)


def enable_tab_direct_switch(tab_widget: QTabWidget) -> TabDirectSwitchEventFilter:
    """为指定 QTabWidget 开启箭头点击与滚轮直接切换 Tab 的事件过滤器"""
    flt = TabDirectSwitchEventFilter(tab_widget)
    setattr(tab_widget, "_tab_direct_switch_filter", flt)
    return flt


def is_editing_text(target_widget=None) -> bool:
    """检查当前获得焦点的控件是否为可输入文本的编辑框（防快捷键误触）"""
    try:
        from PyQt6.QtWidgets import QApplication, QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox
        # 若传入的控件本身即为可编辑文本框，直接返回 True
        if target_widget is not None and isinstance(target_widget, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
            return True

        focus_w = QApplication.focusWidget()
        if focus_w is not None and isinstance(focus_w, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
            if target_widget is None:
                return True
            if focus_w is target_widget or (hasattr(target_widget, 'isAncestorOf') and target_widget.isAncestorOf(focus_w)):
                return True

        # 保底支持：无头/非活动测试环境下由 widget 及其子级 hasFocus 判定
        if target_widget is not None and hasattr(target_widget, 'findChildren'):
            for child in target_widget.findChildren((QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
                if child.hasFocus():
                    return True
        return False
    except Exception:
        return False


def bind_top_shortcut(widget, toggle_callable=None):
    """
    为指定窗口注册全局级 QShortcut(T)，解决子控件获得焦点时 keyPressEvent 无法穿透捕获问题。
    激活时自动检查 is_editing_text，若在打字则安全跳过，否则调用 toggle_callable。
    """
    try:
        from PyQt6.QtGui import QKeySequence, QShortcut
        from PyQt6.QtCore import Qt

        def _on_activated():
            if is_editing_text(widget):
                return
            if toggle_callable is not None and callable(toggle_callable):
                toggle_callable()
            elif hasattr(widget, 'chk_ontop'):
                widget.chk_ontop.toggle()
            elif hasattr(widget, 'chk_on_top'):
                widget.chk_on_top.toggle()
            elif hasattr(widget, 'on_top_chk'):
                widget.on_top_chk.toggle()
            elif hasattr(widget, '_toggle_stay_on_top'):
                widget._toggle_stay_on_top()

        shortcut = QShortcut(QKeySequence(Qt.Key.Key_T), widget)
        shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        shortcut.activated.connect(_on_activated)
        setattr(widget, "_top_shortcut_t", shortcut)
        return shortcut
    except Exception:
        return None


def set_seamless_stay_on_top(widget, on_top: bool) -> bool:
    """
    【✨ 无缝置顶与彻底取消置顶，0 闪屏 0 重复刷新 0 焦点丢失】
    在 Windows 平台下直接通过 Win32 SetWindowLongPtr + SetWindowPos 原地切换置顶与取消置顶：
    1. 置顶时添加 WS_EX_TOPMOST 并设置 HWND_TOPMOST；
    2. 取消置顶时彻底剥离 WS_EX_TOPMOST 并设置 HWND_NOTOPMOST，使其他外部程序窗口可正常覆盖在当前窗口上方；
    3. 纯 Win32 原地操作，完全避免 setWindowFlags() 销毁并重建 HWND 产生的剧烈闪烁、showEvent 重复刷新及子控件焦点丢失；
    4. 同步更新 widget.stays_on_top 属性状态。
    非 Windows 平台平滑回退。
    """
    if widget is None:
        return False

    is_top = bool(on_top)
    setattr(widget, "stays_on_top", is_top)
    setattr(widget, "_is_stay_on_top", is_top)

    # Windows 原生 Win32 API 工业级无缝修改
    import sys
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(widget.winId())
            if hwnd:
                user32 = ctypes.windll.user32

                GWL_EXSTYLE = -20
                WS_EX_TOPMOST = 0x00000008

                is_64bit = sys.maxsize > 2**32
                if is_64bit:
                    GetWindowLong = user32.GetWindowLongPtrW
                    SetWindowLong = user32.SetWindowLongPtrW
                    GetWindowLong.argtypes = [wintypes.HWND, ctypes.c_int]
                    GetWindowLong.restype = ctypes.c_ssize_t
                    SetWindowLong.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
                    SetWindowLong.restype = ctypes.c_ssize_t
                else:
                    GetWindowLong = user32.GetWindowLongW
                    SetWindowLong = user32.SetWindowLongW
                    GetWindowLong.argtypes = [wintypes.HWND, ctypes.c_int]
                    GetWindowLong.restype = wintypes.LONG
                    SetWindowLong.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
                    SetWindowLong.restype = wintypes.LONG

                user32.SetWindowPos.argtypes = [
                    wintypes.HWND, wintypes.HWND,
                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                    wintypes.UINT
                ]
                user32.SetWindowPos.restype = wintypes.BOOL

                HWND_TOPMOST = wintypes.HWND(-1)
                HWND_NOTOPMOST = wintypes.HWND(-2)

                SWP_NOMOVE = 0x0002
                SWP_NOSIZE = 0x0001
                SWP_NOACTIVATE = 0x0010
                SWP_FRAMECHANGED = 0x0020
                SWP_SHOWWINDOW = 0x0040
                flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW

                # 显式更新 GWL_EXSTYLE 扩展样式并重排 Z-Order
                ex_style = GetWindowLong(hwnd, GWL_EXSTYLE)
                if is_top:
                    ex_style |= WS_EX_TOPMOST
                    target_hwnd = HWND_TOPMOST
                else:
                    ex_style &= ~WS_EX_TOPMOST
                    target_hwnd = HWND_NOTOPMOST

                SetWindowLong(hwnd, GWL_EXSTYLE, ex_style)
                user32.SetWindowPos(hwnd, target_hwnd, 0, 0, 0, 0, flags)
                return True
        except Exception:
            pass

    # 回退机制（非 Windows 平台）
    try:
        from PyQt6.QtCore import Qt
        flags = widget.windowFlags()
        if is_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        widget.setWindowFlags(flags)
        widget.show()
        return True
    except Exception:
        return False

def compute_base_day_percent(row: Any, base_day: int = 1, current_price: Optional[float] = None) -> float:
    """
    【📈 动态多日累计涨跌幅计算】
    根据指定的基准日 (base_day, 1~N) 从行情行中计算最新价格相对于 lastp{N}d 的涨幅(%)：
    - base_day <= 1 时：优先返回原始 percent / dff，或 (price - lastp1d) / lastp1d * 100；
    - base_day > 1 时：优先读取 lastp{base_day}d 计算累计涨幅；若缺失则优雅回退。
    - 纯数值计算，0 外部依赖，耗时 < 1 微秒，绝不上抛异常。
    """
    if row is None:
        return 0.0

    # 1. 提取最新现价
    p = current_price
    if p is None or p <= 0:
        if isinstance(row, dict):
            for k in ('close', 'price', 'buy', 'trade', 'now'):
                if k in row:
                    try:
                        v = float(row[k])
                        if v > 0:
                            p = v
                            break
                    except Exception:
                        pass
        elif hasattr(row, 'get'):
            for k in ('close', 'price', 'buy', 'trade', 'now'):
                try:
                    v = float(row.get(k, 0.0) or 0.0)
                    if v > 0:
                        p = v
                        break
                except Exception:
                    pass

    # 2. 若 base_day <= 1，直接优先使用行内原始当日 dff / percent
    if base_day <= 1:
        if isinstance(row, dict) or hasattr(row, 'get'):
            for k in ('dff', 'percent'):
                val = row.get(k) if hasattr(row, 'get') else None
                if val is not None:
                    try:
                        return float(val)
                    except Exception:
                        pass

    # 3. 若 base_day > 1 或无法提取当日 dff/percent，根据 lastp{base_day}d 计算
    base_col = f"lastp{base_day}d"
    base_p = 0.0
    if isinstance(row, dict) or hasattr(row, 'get'):
        try:
            base_p = float(row.get(base_col, 0.0) or 0.0)
        except Exception:
            base_p = 0.0

    if p and p > 0 and base_p and base_p > 0:
        return round((p - base_p) / base_p * 100.0, 2)

    # 4. 兜底回退 (优先使用原始当日 dff / percent)
    if isinstance(row, dict) or hasattr(row, 'get'):
        for k in ('dff', 'percent'):
            val = row.get(k) if hasattr(row, 'get') else None
            if val is not None:
                try:
                    return float(val)
                except Exception:
                    pass
        # 再次兜底尝试 lastp1d
        try:
            lp1 = float(row.get('lastp1d', row.get('lastp', 0.0)) or 0.0)
            if p and p > 0 and lp1 > 0:
                return round((p - lp1) / lp1 * 100.0, 2)
        except Exception:
            pass

    return 0.0


_ATS_LINK_OPTS_CACHE = {"cfg_path": None, "sig": None, "opts": None}


def get_ats_linkage_options(widget=None, config_path=None):
    """获取 ATS 全局多端联动选项 (tdx / ths / vis)。
    同进程优先读取 ATSMainWindow 实时复选框；跨进程则按文件 mtime_ns+size 缓存读取 window_config.json。
    """
    defaults = {"tdx": True, "ths": True, "vis": True}

    try:
        from PyQt6.QtWidgets import QApplication
        from PyQt6.sip import isdeleted

        candidates = []
        if widget is not None:
            try:
                win = widget.window() if hasattr(widget, "window") else widget
                if win is not None:
                    candidates.append(win)
            except Exception:
                pass
        app = QApplication.instance()
        if app is not None:
            candidates.extend(QApplication.topLevelWidgets())

        def _safe_isdeleted(obj) -> bool:
            try:
                return bool(isdeleted(obj))
            except TypeError:
                return False
            except Exception:
                return True

        for cand in candidates:
            if cand is None or _safe_isdeleted(cand):
                continue
            if hasattr(cand, "cb_tdx") and hasattr(cand, "cb_ths"):
                return {
                    "tdx": bool(cand.cb_tdx.isChecked()),
                    "ths": bool(cand.cb_ths.isChecked()),
                    "vis": bool(cand.cb_vis.isChecked()) if hasattr(cand, "cb_vis") else True,
                }
    except Exception:
        pass

    import os
    import json
    import time
    from sys_utils import get_app_root, get_conf_path

    cfg_path = config_path or get_conf_path("window_config.json", get_app_root())
    sig = None
    try:
        if os.path.exists(cfg_path):
            st = os.stat(cfg_path)
            sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None

    if (
        _ATS_LINK_OPTS_CACHE["cfg_path"] == cfg_path
        and _ATS_LINK_OPTS_CACHE["sig"] == sig
        and _ATS_LINK_OPTS_CACHE["opts"] is not None
    ):
        return dict(_ATS_LINK_OPTS_CACHE["opts"])

    opts = dict(defaults)
    if sig is not None:
        for attempt in range(3):
            try:
                with CONFIG_FILE_LOCK:
                    if os.path.exists(cfg_path):
                        with open(cfg_path, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        if isinstance(data, dict):
                            if data.get("ats_link_tdx") is not None:
                                opts["tdx"] = bool(data["ats_link_tdx"])
                            if data.get("ats_link_ths") is not None:
                                opts["ths"] = bool(data["ats_link_ths"])
                            if data.get("ats_link_vis") is not None:
                                opts["vis"] = bool(data["ats_link_vis"])
                break
            except (PermissionError, OSError, json.JSONDecodeError):
                time.sleep(0.02 * (attempt + 1))
            except Exception:
                break

    _ATS_LINK_OPTS_CACHE["cfg_path"] = cfg_path
    _ATS_LINK_OPTS_CACHE["sig"] = sig
    _ATS_LINK_OPTS_CACHE["opts"] = dict(opts)
    return opts


def format_ats_linkage_targets(flags: dict) -> str:
    """格式化已启用的联动目标标签（如 'TDX/THS' 或 '未开启'）"""
    if not isinstance(flags, dict):
        return "TDX/THS"
    active = []
    if flags.get("tdx"):
        active.append("TDX")
    if flags.get("ths"):
        active.append("THS")
    if flags.get("vis"):
        active.append("VIS")
    return "/".join(active) if active else "未开启"


def dispatch_ats_external_linkage(
    code: str,
    widget=None,
    config_path=None,
    link_manager_getter=None,
    vis_sender=None,
    *,
    tdx_block_code=False,
):
    """按 ATS 全局 TDX/THS/VIS 联动开关向外部终端派发个股切换指令。"""
    if tdx_block_code:
        clean_c = str(code).strip()
        valid = (len(clean_c) == 7 and clean_c[0] in '012' and clean_c.isascii()
                 and clean_c.isdigit() and clean_c[1:] != '000000')
    else:
        clean_c = "".join(c for c in str(code) if c.isdigit()).zfill(6)
        valid = len(clean_c) == 6 and clean_c != "000000"
    if not valid:
        return {"tdx": False, "ths": False, "vis": False}

    opts = get_ats_linkage_options(widget=widget, config_path=config_path)
    is_tdx = bool(opts.get("tdx", True))
    is_ths = not tdx_block_code and bool(opts.get("ths", True))
    is_vis = not tdx_block_code and bool(opts.get("vis", True))

    if is_tdx or is_ths:
        try:
            getter = link_manager_getter
            if getter is None:
                from linkage_service import get_link_manager as getter
            lm = getter()
            if lm:
                lm.push(clean_c, flags={"tdx": is_tdx, "ths": is_ths, "dfcf": False}, auto=False)
        except Exception:
            pass

    if is_vis:
        if vis_sender is not None:
            try:
                vis_sender(clean_c)
            except Exception:
                pass
        else:
            try:
                import socket
                import threading

                def _send_vis(c: str):
                    try:
                        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                            s.settimeout(0.1)
                            s.connect(("127.0.0.1", 26668))
                            s.sendall(f"CODE|{c}".encode("utf-8"))
                    except Exception:
                        pass

                threading.Thread(target=_send_vis, args=(clean_c,), daemon=True).start()
            except Exception:
                pass

    return {"tdx": is_tdx, "ths": is_ths, "vis": is_vis}



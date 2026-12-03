# -*- coding: utf-8 -*-
from safe_copy import safe_deepcopy
import sys
import os
# # 🚀 [IPC/FIXED] 智能兼容 Nuitka / PyInstaller 编译环境，物理提取真实软件根目录加入 sys.path，彻底根治跨进程/多进程运行时 scratch 导入失败
# try:
#     from sys_utils import get_app_root
#     current_dir = get_app_root()
# except Exception:
#     current_dir = os.path.dirname(os.path.abspath(__file__))

# if current_dir not in sys.path:
#     sys.path.insert(0, current_dir)
import time
import pickle
import struct
import json
import socket
import logging
import platform
import threading
import queue
import hashlib
import weakref
from collections import OrderedDict
from queue import Queue, Empty, Full
from datetime import datetime
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Union, Callable
from functools import partial
import signal
import pandas as pd
import numpy as np
from concurrent.futures import ThreadPoolExecutor
import pyqtgraph as pg # ⚡ 已移至局部作用域 (修复：由于类定义需要，恢复至全局但保持 lazy)
# Patch pyqtgraph compiled_method disconnect issue in Nuitka
try:
    import pyqtgraph.graphicsItems.AxisItem as axis_item
    _original_unlinkFromView = axis_item.AxisItem.unlinkFromView
    def _patched_unlinkFromView(self):
        try:
            _original_unlinkFromView(self)
        except TypeError as e:
            if "compiled_method" in str(e):
                pass
            else:
                raise
    axis_item.AxisItem.unlinkFromView = _patched_unlinkFromView
except Exception as e:
    print(f"Failed to patch pyqtgraph AxisItem.unlinkFromView: {e}")

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QTableWidget, QTableWidgetItem, QHeaderView, QLabel, QSplitter, 
    QFrame, QMessageBox, QAbstractItemView, QPushButton, QComboBox, 
    QToolBar, QMenu, QSizePolicy, QStyle, QLineEdit, QCheckBox,
    QTreeWidget, QTreeWidgetItem, QWidgetAction, QGraphicsRectItem,
    QDateEdit, QCalendarWidget, QGraphicsOpacityEffect, QTableView
)
from PyQt6.QtCore import (
    QObject, Qt, pyqtSignal, QThread, QTimer, QPoint, QMutex, QMutexLocker, 
    QRect, QPointF, QRectF, QDate
)
import time
from PyQt6.QtGui import (
    QAction, QColor, QPainter, QPicture, QFont, QPen, QBrush, 
    QActionGroup, QShortcut, QKeySequence, QFontMetrics, QTextCharFormat, QPalette
)
from PyQt6.QtWidgets import QGraphicsItem
from PyQt6 import sip
from PyQt6 import QtGui
# # 确保当前目录在路径中，防止 ModuleNotFoundError
# current_dir = os.path.dirname(os.path.abspath(__file__))
# if current_dir not in sys.path:
#     sys.path.insert(0, current_dir)

import stock_logic_utils
from stock_logic_utils import ensure_parentheses_balanced, remove_invalid_conditions
from JohnsonUtil import LoggerFactory
from JohnsonUtil.stock_sender import StockSender
from JohnsonUtil import commonTips as cct
from JohnsonUtil.commonTips import timed_ctx, print_timing_summary
from JohnsonUtil import johnson_cons as ct
from strategy_controller import StrategyController
from signal_types import SignalPoint, SignalType, SignalSource
from StrongPullbackMA5Strategy import StrongPullbackMA5Strategy
from strong_consolidation_strategy import StrongConsolidationStrategy
from data_utils import (
    calc_compute_volume, calc_indicators, fetch_and_process, send_code_via_pipe,PIPE_NAME_TK)
from hotlist_panel import HotlistPanel
from alert_manager import get_alert_manager
from signal_log_panel import SignalLogPanel
from hotspot_popup import HotSpotPopup
from signal_message_queue import SignalMessage, SignalMessageQueue
from trading_hub import get_trading_hub, TrackedSignal
from realtime_data_service import IntradayEmotionTracker, DailyEmotionBaseline
import sbc_core
from stock_visual_utils import PercentAxisItem
from sys_utils import get_base_path, get_conf_path, get_app_root
BASE_DIR = get_app_root()
visualizer_config = get_conf_path("visualizer_layout.json", base_dir=BASE_DIR)
intraday_pattern_config = get_conf_path("intraday_pattern_config.json", base_dir=BASE_DIR)
from data_utils import (
    calc_cycle_stage_vect
)

import re
try:
    import pythoncom
except ImportError:
    pythoncom = None

# System-wide hotkey support
# [REMOVED] lib keyboard dependency to avoid sleep/wake conflict and resource waste.
# Using QShortcut locally and Pipe for cross-process communication instead.
# KEYBOARD_AVAILABLE = False
# keyboard = None
# System-wide hotkey support
# 延迟加载 keyboard，防止多进程启动时产生无关的 Win32 Hook 冲突
KEYBOARD_AVAILABLE = True  # 假设可用，具体在注册时检查
    
# Configuration
IPC_PORT = 26668
IPC_HOST = '127.0.0.1'
logger = LoggerFactory.getLogger()

def _to_date_str_safe(d):
    """
    [SAFETY] 鲁棒日期格式化解析器，防止混合、空或整型时间戳导致 strftime 崩溃
    """
    if d is None or pd.isnull(d):
        return ""
    if isinstance(d, str):
        return d
    if isinstance(d, (int, float, np.integer, np.floating)):
        try:
            val = int(d)
            if val > 5 * 10**9:
                if val > 5 * 10**14:
                    val = val // 10**9
                elif val > 5 * 10**11:
                    val = val // 10**6
                else:
                    val = val // 10**3
            import datetime as dt_module
            return dt_module.datetime.fromtimestamp(val).strftime('%Y-%m-%d')
        except Exception:
            return str(d)
    try:
        return d.strftime('%Y-%m-%d')
    except Exception:
        return str(d)

# Ensure project root is in path
current_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(current_dir)
from multiprocessing import Process, Event
import multiprocessing as mp
import my_chan2
# 全局或窗口属性
stop_event = Event()
try:
    from trading_logger import TradingLogger
    from JSONData import tdx_data_Day as tdd
    from JSONData import sina_data
    from tk_gui_modules.window_mixin import WindowMixin
    from dpi_utils import get_windows_dpi_scale_factor
    from tdx_indicator_logic import calc_tdx_indicators
except ImportError as e:
    print(f"Import Error: {e}. Please run this script from the stock_standalone directory.")
    sys.exit(1)
    
# Integrated Query Engine
try:
    from query_engine_util import query_engine
    if query_engine:
        query_engine.set_logger(logger)
except ImportError:
    query_engine = None

# Configuration for pyqtgraph
pg.setConfigOptions(antialias=True)
# pg.setConfigOption('background', 'w')
# pg.setConfigOption('foreground', 'k')

PERIOD_COL_PATTERN = re.compile(r'per\d+d', re.IGNORECASE)

def get_compact_width(col_name: str):
    """根据列名自动返回紧凑列宽，None 表示不使用紧凑模式"""

    base_map = {
        'code': 60,
        'name': 65,  # 名称列默认紧凑宽度为 65
        'rank': 40,
        'win': 20,
        'percent': 45,
        'dff': 40,
        'dff2': 40,
    }

    key = col_name.lower()

    # 1️⃣ 固定列
    if key in base_map:
        return base_map[key]

    # 2️⃣ perXd 动态涨幅列（per1d/per2d/...）
    if PERIOD_COL_PATTERN.fullmatch(key):
        return 40   # 所有 N 日涨幅统一列宽
    return None


class IntradayAxis(pg.DateAxisItem):
    def tickStrings(self, values, scale, spacing):
        return [time.strftime('%H:%M', time.localtime(v)) for v in values]

def normalize_speech_text(text: str) -> str:
    """将数值符号转换为适合中文语音播报的表达"""
    # 百分号
    text = text.replace('%', '百分之')
    # 负数
    text = re.sub(r'(?<!\d)-(\d+(\.\d+)?)', r'负\1', text)
    # 正号
    text = re.sub(r'(?<!\d)\+(\d+(\.\d+)?)', r'正\1', text)
    # 小数点
    text = re.sub(r'(\d+)\.(\d+)', r'\1点\2', text)
    return text


def _speak_sapi_worker(speaker, text: str, stop_flag, abort_event=None, pause_event=None, max_timeout: float = 30.0) -> str:
    """使用 Win32 SAPI.SpVoice 异步播报，支持实时响应 stop/abort/pause。"""
    speaker.Speak(text, 1)  # SVSFlagsAsync
    deadline = time.monotonic() + max_timeout
    while not speaker.WaitUntilDone(50):
        aborted = (
            (not stop_flag.value)
            or (abort_event is not None and abort_event.is_set())
            or (pause_event is not None and not pause_event.is_set())
        )
        if aborted or time.monotonic() > deadline:
            try:
                speaker.Speak('', 3)  # SVSFlagsAsync | SVSFPurgeBeforeSpeak
                speaker.WaitUntilDone(150)
            except Exception:
                pass
            return 'CANCELLED' if aborted else 'TIMEOUT'
    return 'SUCCESS'


def _clear_stale_comtypes_gen_cache() -> bool:
    """清理损坏或跨系统版本残留的 comtypes.gen 缓存，供 pyttsx3 兜底重试使用。"""
    try:
        import glob
        import comtypes.gen
        gen_dir = os.path.dirname(comtypes.gen.__file__)
        removed = False
        for pattern in ('_C866CA3A_*.py', '*SpeechLib*.py'):
            for path in glob.glob(os.path.join(gen_dir, pattern)):
                try:
                    os.remove(path)
                    removed = True
                except OSError:
                    pass
        return removed
    except Exception:
        return False


def _voice_worker(queue, stop_flag, feedback_queue=None, abort_event=None, pause_event=None):
    """语音播报工作者 (优先复用 Win32 SAPI.SpVoice 绕开 comtypes TypeLib 缓存冲突，pyttsx3 兜底)"""
    import time

    # 延迟加载，防止进程初始化时卡顿
    try:
        import pythoncom
    except ImportError:
        pythoncom = None

    try:
        import win32com.client as win32_client
    except ImportError:
        win32_client = None

    pyttsx3 = None

    logger.debug("[VoiceProcess] Worker started")

    com_initialized = False
    if pythoncom:
        try:
            pythoncom.CoInitialize()
            com_initialized = True
        except Exception as e:
            logger.error(f"[VoiceProcess] CoInitialize error: {e}")

    speaker = None
    last_sp_rate = None
    last_sp_vol = None
    cached_audio_idx = None
    sapi_unavailable = win32_client is None or not com_initialized
    engine = None
    last_speech_end_ts = 0.0  # [FIX] Timestamp filtering
    pyttsx3_cache_cleaned = False

    while stop_flag.value:
        try:
            # ⚡ [NEW] 检查暂停状态 (阻塞直到恢复)
            if pause_event:
                pause_event.wait()

            # 获取消息（阻塞等待 1s）
            data = None
            try:
                data = queue.get(timeout=1)
            except Exception:
                continue

            if not data or not stop_flag.value:
                continue

            # 兼容处理
            msg_ts = 0.0
            if isinstance(data, dict):
                msg = data.get('text', '')
                meta = data.get('meta', None)
                msg_ts = data.get('timestamp', 0.0)
            else:
                msg = str(data)
                meta = None
                msg_ts = time.time()

            if msg_ts > 0 and time.time() - msg_ts > 300:  # 超过5分钟的才视为陈旧
                continue

            # 执行播报
            speech_text = normalize_speech_text(msg)
            logger.debug(f"[VoiceProcess] 🔊 播报: {speech_text}")

            # --- [NEW] 播报前最后一次中止/暂停检查 ---
            if not stop_flag.value or (abort_event is not None and abort_event.is_set()):
                continue
            if pause_event is not None and not pause_event.is_set():
                continue

            # 1. 优先路径：Win32 SAPI.SpVoice（线程内持久化复用，完全绕过 comtypes.gen Typelib 校验）
            sapi_spoken = False
            feedback_sent = False
            if not sapi_unavailable:
                try:
                    if speaker is None:
                        speaker = win32_client.Dispatch("SAPI.SpVoice")
                        last_sp_rate = None
                        last_sp_vol = None
                        if cached_audio_idx is not None:
                            try:
                                outputs = speaker.GetAudioOutputs()
                                if cached_audio_idx < outputs.Count:
                                    speaker.AudioOutput = outputs.Item(cached_audio_idx)
                            except Exception:
                                pass

                    v_rate = getattr(cct, 'voice_rate', 220)
                    sp_rate = max(-10, min(10, int((v_rate - 200) // 20)))
                    if sp_rate != last_sp_rate:
                        speaker.Rate = sp_rate
                        last_sp_rate = sp_rate

                    v_vol = getattr(cct, 'voice_volume', 1.2)
                    sp_vol = max(0, min(100, int(v_vol * 100)))
                    if sp_vol != last_sp_vol:
                        speaker.Volume = sp_vol
                        last_sp_vol = sp_vol

                    if feedback_queue and meta and not feedback_sent:
                        try:
                            feedback_queue.put(meta)
                            feedback_sent = True
                        except Exception:
                            pass

                    try:
                        _speak_sapi_worker(speaker, speech_text, stop_flag, abort_event, pause_event)
                        sapi_spoken = True
                    except Exception as ex_dev:
                        logger.warning(f"[VoiceProcess] SAPI default audio output failed ({ex_dev}), scanning outputs...")
                        try:
                            speaker = win32_client.Dispatch("SAPI.SpVoice")
                            speaker.Rate = sp_rate
                            speaker.Volume = sp_vol
                            outputs = speaker.GetAudioOutputs()
                            for idx in range(outputs.Count):
                                if idx == cached_audio_idx:
                                    continue
                                try:
                                    speaker.AudioOutput = outputs.Item(idx)
                                    _speak_sapi_worker(speaker, speech_text, stop_flag, abort_event, pause_event)
                                    cached_audio_idx = idx
                                    sapi_spoken = True
                                    break
                                except Exception:
                                    continue
                        except Exception:
                            speaker = None

                    if sapi_spoken:
                        last_speech_end_ts = time.time()
                        time.sleep(0.05)
                        continue
                except Exception as e:
                    logger.warning(f"[VoiceProcess] SAPI.SpVoice error, falling back to pyttsx3: {e}")
                    speaker = None

            # 2. 兜底路径：pyttsx3（仅当 SAPI.SpVoice 不可用或失败时启用）
            engine = None
            try:
                if pyttsx3 is None:
                    import pyttsx3 as _pyttsx3
                    pyttsx3 = _pyttsx3

                if hasattr(pyttsx3, '_activeEngines'):
                    pyttsx3._activeEngines.clear()
                try:
                    engine = pyttsx3.init()
                except Exception as init_err:
                    if 'Typelib different than module' in str(init_err) and not pyttsx3_cache_cleaned:
                        pyttsx3_cache_cleaned = True
                        if _clear_stale_comtypes_gen_cache():
                            if hasattr(pyttsx3, '_activeEngines'):
                                pyttsx3._activeEngines.clear()
                            engine = pyttsx3.init()
                        else:
                            raise
                    else:
                        raise

                rate = engine.getProperty('rate')
                logger.debug(f'rate:{rate}')
                if isinstance(rate, (int, float)):
                    engine.setProperty('rate', getattr(cct, 'voice_rate', 220))
                    engine.setProperty('volume', getattr(cct, 'voice_volume', 1.2))

                def check_abort(name=None, location=None, length=None):
                    if not stop_flag.value or (abort_event is not None and abort_event.is_set()):
                        try:
                            engine.stop()
                        except Exception:
                            pass

                engine.connect('started-utterance', check_abort)
                engine.connect('started-word', check_abort)

                if stop_flag.value:
                    if feedback_queue and meta and not feedback_sent:
                        try:
                            feedback_queue.put(meta)
                            feedback_sent = True
                        except Exception:
                            pass
                    engine.say(speech_text)
                    engine.runAndWait()

                last_speech_end_ts = time.time()
                time.sleep(0.1)
            except Exception as e:
                logger.error(f"[VoiceProcess] Engine error: {e}")
            finally:
                if engine:
                    try:
                        engine.stop()
                    except Exception:
                        pass
                    del engine
                    engine = None

        except Exception as e:
            logger.debug(f"[VoiceProcess] Loop error: {e}")

    if speaker is not None:
        try:
            speaker.Speak('', 3)
        except Exception:
            pass
        del speaker
        speaker = None
    if engine:
        try:
            engine.stop()
            del engine
        except Exception:
            pass
    if com_initialized and pythoncom:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass

    logger.info("✅ Voice worker process exited cleanly")
    logger.debug("[VoiceProcess] Worker stopped")


class VoiceProcess:
    """
    语音播报进程管理器 (多进程完全隔离，不干扰主进程)
    
    使用 multiprocessing 而非 QThread，完全隔离 COM 调用，
    避免与 Qt 事件循环产生冲突导致卡死。
    """
    def __init__(self, parent=None):  # 接受 parent 参数保持兼容性
        import multiprocessing as mp
        from queue import Queue
        self.queue = Queue()
        self.feedback_queue = Queue() # 新增反馈队列
        self.stop_flag = mp.Value('b', True)  # boolean, True = running (using mp.Value for compatibility)
        self.abort_event = threading.Event() # 改为 threading.Event
        self.pause_event = threading.Event() # 改为 threading.Event
        self.pause_event.set()        # 初始为非暂停状态
        self.process = None
        self.pause_for_sync = False  # 保留接口兼容性（但多进程下无需使用）

    def start(self):
        """启动语音播报线程 (Resolved mp.Queue GIL Crash)"""
        if self.process is None or not self.process.is_alive():
            self.stop_flag.value = True
            self.abort_event.clear()
            self.pause_event.set() # 确保不处于暂停
            self.process = threading.Thread(
                target=_voice_worker, 
                args=(self.queue, self.stop_flag, self.feedback_queue, self.abort_event, self.pause_event),
                name="VoiceWorkerThread",
                daemon=True
            )
            self.process.start()
            logger.info("✅ 语音播报线程已启动")

    def speak(self, text, meta=None):
        """添加文本及元数据到播报队列"""
        if self.stop_flag.value:
            # 推送新消息时，确保中止事件是清除的
            self.abort_event.clear()
            # [FIX] Always include timestamp for deduplication
            t_now = time.time()
            if meta:
                self.queue.put({'text': text, 'meta': meta, 'timestamp': t_now})
            else:
                self.queue.put({'text': text, 'meta': None, 'timestamp': t_now})

    def abort(self):
        """立即中止当前所有播报"""
        # 1. 设置中止事件，让 worker 停止当前播放
        self.abort_event.set()
        # 2. 清空队列中剩余的消息
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except:
                break
        
        # 3. 如果处于暂停，强制恢复以便处理中止
        self.pause_event.set()
        
        logger.debug("🛑 Voice broadcast aborted and queue cleared")

    def pause(self, clear_queue=False):
        """暂停播报"""
        self.pause_event.clear()
        # 同时触发 abort_event 中止当前正在说的
        self.abort_event.set()
        if clear_queue:
            self.abort() # 内部包含 clear queue 逻辑
        logger.debug(f"⏸ Voice broadcast paused (clear_queue={clear_queue})")

    def resume(self):
        """恢复播报"""
        self.abort_event.clear()
        self.pause_event.set()
        logger.debug("▶ Voice broadcast resumed")

    def stop(self):
        """停止语音播报进程 (强化退出版)"""
        logger.debug("Stopping voice worker process...")
        
        # ⚡ [NEW] 显式中止当前播报流 (防止其卡在 runAndWait)
        self.abort() 
        
        self.stop_flag.value = False
        self.abort_event.set() # 立即中止当前播报
        
        # ⚡ [FIX] 如果处于暂停状态，必须恢复，否则线程会死在 pause_event.wait()
        if hasattr(self, 'pause_event'):
            self.pause_event.set()
        
        # 清空队列，防止线程卡在 put/get 上
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except:
                break
                
        if self.process and self.process.is_alive():
            # 给予更充分的等待时间，确保 COM 资源释放 (从 1.0 调至 3.0s)
            self.process.join(timeout=2.0)
            if self.process.is_alive():
                logger.warning("⚠️ Voice worker thread still alive, will be collected by daemon")
        
        # ⚡ [NEW] 彻底清理
        self.process = None
        logger.info("✅ Voice worker thread shutdown signal sent")

    def wait(self, timeout_ms=2000):
        """等待进程完成（兼容旧接口）"""
        if self.process and self.process.is_alive():
            self.process.join(timeout=timeout_ms / 1000)


# 保留旧名称作为别名，确保兼容性
VoiceThread = VoiceProcess


class _ChartCurve(pg.PlotDataItem):
    def getViewBox(self):
        # pyqtgraph 0.13.3 may return GraphicsView while attaching/removing an item.
        view = super().getViewBox()
        return view if isinstance(view, pg.ViewBox) else None


class CandlestickItem(pg.GraphicsObject):
    # ⚡ [PERF] 静态 Pen / Brush 缓存池，彻底消除千级 K 线绘制时的重复对象构造
    _pen_cache = OrderedDict()
    _brush_cache = {}
    _chunk_size = 128

    def __init__(self, data=None, theme='dark'):
        super().__init__()
        self.data = np.empty((0, 5), dtype=float)
        self.bar_colors = None
        self.theme = theme
        self._chunks = []
        self._bounds = QRectF()
        self._picture = None
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemUsesExtendedStyleOption)
        self._gen_colors()
        self.setData(data)

    def _gen_colors(self):
        if self.theme == 'dark':
            self.up_pen = pg.mkPen(QColor(220, 80, 80))
            self.up_brush = pg.mkBrush(QColor(220, 80, 80))
            self.down_pen = pg.mkPen(QColor(80, 200, 120))
            self.down_brush = pg.mkBrush(QColor(80, 200, 120))
            self.wick_pen = pg.mkPen(QColor(200, 200, 200))
        else:
            self.up_pen = pg.mkPen(QColor(200, 0, 0))
            self.up_brush = pg.mkBrush(QColor(200, 0, 0))
            self.down_pen = pg.mkPen(QColor(0, 150, 0))
            self.down_brush = pg.mkBrush(QColor(0, 150, 0))
            self.wick_pen = pg.mkPen(QColor(80, 80, 80))

    def setData(self, data, colors=None):
        values = np.asarray(data, dtype=float) if data is not None else np.empty((0, 5))
        values = values[:, :5] if values.size else np.empty((0, 5), dtype=float)
        color_keys = tuple(self._color_key(c) for c in colors) if colors is not None and len(colors) == len(values) else None
        if np.array_equal(values, self.data, equal_nan=True) and color_keys == self.bar_colors:
            return
        # 独立快照保证上游原地修改 OHLC/颜色时仍能识别变化。
        self.data = values.copy()
        self.bar_colors = color_keys
        self.generatePicture()
        self.update()

    @staticmethod
    def _color_key(color_spec):
        if isinstance(color_spec, QColor):
            return ('rgba', color_spec.rgba())
        return tuple(color_spec) if isinstance(color_spec, list) else color_spec

    def _get_cached_pen_brush(self, color_spec):
        """极速获取缓存的 Pen 与 Brush"""
        if color_spec not in self._pen_cache:
            col = QColor.fromRgba(color_spec[1]) if isinstance(color_spec, tuple) and color_spec[0] == 'rgba' else pg.mkColor(color_spec)
            pen, brush = pg.mkPen(col), pg.mkBrush(col)
            if len(self._pen_cache) >= 256:
                expired, _ = self._pen_cache.popitem(last=False)
                self._brush_cache.pop(expired, None)
            self._pen_cache[color_spec] = pen
            self._brush_cache[color_spec] = brush
        else:
            self._pen_cache.move_to_end(color_spec)
        return self._pen_cache[color_spec], self._brush_cache[color_spec]

    def generatePicture(self):
        chunks = []
        bounds = QRectF()
        for start in range(0, len(self.data), self._chunk_size):
            rows = self.data[start:start + self._chunk_size]
            colors = self.bar_colors[start:start + self._chunk_size] if self.bar_colors is not None else None
            pos = start // self._chunk_size
            old = self._chunks[pos] if pos < len(self._chunks) else None
            if old is not None and old[1] == colors and np.array_equal(old[0], rows, equal_nan=True):
                chunk = old
            else:
                picture = self._draw_picture(rows, colors)
                chunk = (rows.copy(), colors, picture, QRectF(picture.boundingRect()))
            chunks.append(chunk)
            bounds = bounds.united(chunk[3])
        if bounds != self._bounds:
            self.prepareGeometryChange()
            self._bounds = bounds
            self.informViewBoundsChanged()
        self._chunks = chunks
        self._picture = None

    def _draw_picture(self, rows, bar_colors):
        picture = pg.QtGui.QPicture()
        p = pg.QtGui.QPainter(picture)
        w = 0.4
        up_pen, up_brush = self.up_pen, self.up_brush
        down_pen, down_brush = self.down_pen, self.down_brush
        wick_pen = self.wick_pen
        get_cached = self._get_cached_pen_brush

        for i, row in enumerate(rows):
            if not np.isfinite(row).all():
                continue
            t, open_, close, low, high = row[:5]
            custom_c = bar_colors[i] if bar_colors is not None else None
            
            if custom_c is not None:
                pen, brush = get_cached(custom_c)
                p.setPen(pen)
                p.setBrush(brush)
            else:
                if close >= open_:
                    pen = up_pen
                    brush = up_brush
                else:
                    pen = down_pen
                    brush = down_brush
                p.setPen(wick_pen)

            # wick
            p.drawLine(pg.QtCore.QPointF(t, low), pg.QtCore.QPointF(t, high))

            # body
            p.setPen(pen)
            p.setBrush(brush)
            p.drawRect(pg.QtCore.QRectF(t - w, open_, w * 2, close - open_))

        p.end()
        return picture

    @property
    def picture(self):
        """兼容旧调用者，整幅 QPicture 仅在显式读取时合成。"""
        if self._picture is None:
            self._picture = pg.QtGui.QPicture()
            painter = pg.QtGui.QPainter(self._picture)
            for _, _, picture, _ in self._chunks:
                painter.drawPicture(0, 0, picture)
            painter.end()
        return self._picture

    def setTheme(self, theme):
        if theme != self.theme:
            self.theme = theme
            self._gen_colors()
            self._chunks = []
            self.generatePicture()
            self.update()

    def paint(self, p, *args):
        exposed = getattr(args[0], 'exposedRect', None) if args else None
        for _, _, picture, bounds in self._chunks:
            if exposed is None or bounds.intersects(exposed):
                p.drawPicture(0, 0, picture)

    def boundingRect(self):
        return QRectF(self._bounds)

class DateAxis(pg.AxisItem):
    def __init__(self, dates, orientation='bottom'):
        super().__init__(orientation=orientation)
        self._dates_index = pd.Index(dates).copy()
        self.dates = list(dates)

    def updateDates(self, dates):
        dates_index = pd.Index(dates)
        if self._dates_index.equals(dates_index):
            return
        self._dates_index = dates_index.copy()
        self.dates = list(dates)
        self.picture = None
        self.update()

    def tickStrings(self, values, scale, spacing):
        """把整数索引映射成日期字符串，仅在有效数据索引范围内显示日期，越界留白区域显示空字符串"""
        strs = []
        n = len(self.dates)
        if n == 0:
            return [str(v) for v in values]

        for val in values:
            try:
                idx = int(round(val))
                if 0 <= idx < n:
                    strs.append(str(self.dates[idx])[5:10])  # MM-DD
                else:
                    strs.append("")  # 越界留白区域彻底显示为空，杜绝 09-11 连续重复打印
            except Exception:
                strs.append("")
        return strs


class TimeAxis(pg.AxisItem):
    def __init__(self, times, orientation='bottom'):
        super().__init__(orientation=orientation)
        self.times = list(times)
        # [FIX] tickTextAnchor 不在 style keys 中，暂时移除以修复崩溃。
        # 依靠精简后的日期格式 (%d %H:%M) 节省空间。

    def updateTimes(self, times):
        new_times = list(times)
        if self.times == new_times:
            return
        self.times = new_times
        self.picture = None
        self.update()

    # def tickStrings(self, values, scale, spacing):
    #     strs = []
    #     n = len(self.times)

    #     if n == 0:
    #         return [""] * len(values)

    #     for v in values:
    #         try:
    #             idx = int(round(v))
    #             if idx < 0 or idx >= n:
    #                 strs.append("")
    #                 continue

    #             ts = int(self.times[idx])  # Unix 秒
    #             strs.append(time.strftime('%H:%M', time.localtime(ts)))
    #         except Exception:
    #             strs.append("")
    #     return strs

    def tickStrings(self, values, scale, spacing):
        """把整数索引映射成时间字符串"""
        strs = []
        n = len(self.times)
        if n == 0:
            return [str(v) for v in values]

        for val in values:
            try:
                idx = int(round(val))
                if idx < 0:
                    idx = 0
                elif idx >= n:
                    idx = n - 1
                
                t_str = str(self.times[idx])
                # [REFINED] 如果包含日期信息（检测空格或 '-' 且长度较大），则完整显示
                if (' ' in t_str or '-' in t_str) and len(t_str) > 5:
                    strs.append(t_str)
                elif len(t_str) >= 5:
                    strs.append(t_str[:5])
                else:
                    strs.append(t_str)
            except Exception:
                strs.append("")
        return strs


class SignalOverlay:
    """[UPGRADE] 信号覆盖层管理器：负责在 K 线和分时图上绘制标准化信号"""
    def __init__(self, kline_plot, tick_plot):
        self.kline_plot = kline_plot
        self.tick_plot = tick_plot

        # [FIX] 针对极速切换导致的“信号对象覆盖残留”：主动搜寻并移除带有特征标记的旧散点
        for item in list(kline_plot.items):
             if isinstance(item, pg.ScatterPlotItem) and getattr(item, '_is_signal_overlay', False):
                 kline_plot.removeItem(item)
        for item in list(tick_plot.items):
             if isinstance(item, pg.ScatterPlotItem) and getattr(item, '_is_signal_overlay', False):
                tick_plot.removeItem(item)

        # K线信号散点 (pxMode=True 保证缩放时图标大小不变)
        self.kline_scatter = pg.ScatterPlotItem(pxMode=True, zValue=100)
        self.kline_scatter._is_signal_overlay = True # 特征标记用于清理
        self.kline_plot.addItem(self.kline_scatter)

        # 分时图信号散点
        self.tick_scatter = pg.ScatterPlotItem(pxMode=True, zValue=101)
        self.tick_scatter._is_signal_overlay = True # 特征标记用于清理
        self.tick_plot.addItem(self.tick_scatter)

        # 按图表分开管理文本，防止跨图表覆盖
        self.text_items = {'kline': [], 'tick': []}
        self._text_pool = {'kline': [], 'tick': []}
        self._label_font = QFont('Arial', 12, QFont.Weight.Bold)
        self._transparent_brush = pg.mkBrush((0, 0, 0, 0))
        self._transparent_pen = pg.mkPen((0, 0, 0, 0))
        self._no_pen = pg.mkPen(None)
        self._signal_brushes = {}

    def _get_text_item(self, target='kline') -> pg.TextItem:
        """从对应池中获取或新建 TextItem"""
        if self._text_pool[target]:
            t = self._text_pool[target].pop()
            plot = self.kline_plot if target == 'kline' else self.tick_plot
            if t not in plot.items:
                plot.addItem(t)
            t.show()
            return t
        
        t = pg.TextItem('', anchor=(0.5, 1))
        plot = self.kline_plot if target == 'kline' else self.tick_plot
        plot.addItem(t)
        return t

    def clear(self, target='all'):
        """清理信号标记 (回收对象到池)
        :param target: 'all', 'kline', 'tick'
        """
        if target in ('all', 'kline'):
            self.kline_scatter.clear()
            if not isinstance(self.text_items, list):
                for item in self.text_items['kline']:
                    item.hide()
                    self._text_pool['kline'].append(item)
                self.text_items['kline'].clear()

        if target in ('all', 'tick'):
            self.tick_scatter.clear()
            if not isinstance(self.text_items, list):
                for item in self.text_items['tick']:
                    item.hide()
                    self._text_pool['tick'].append(item)
                self.text_items['tick'].clear()

        # 兼容旧版 list 模式
        if isinstance(self.text_items, list) and target == 'all':
            for item in self.text_items:
                item.hide()
            self.text_items.clear()

    # def update_signals_old(self, signals: list[SignalPoint], target='kline', y_visuals=None):
    #     """
    #     更新信号显示
    #     :param signals: SignalPoint 列表
    #     :param target: 'kline' 或 'tick'
    #     :param y_visuals: 可选的视觉 Y 坐标列表 (用于对齐 K 线上下方)
    #     """
    #     plot = self.kline_plot if target == 'kline' else self.tick_plot
    #     scatter = self.kline_scatter if target == 'kline' else self.tick_scatter

    #     if not signals:
    #         scatter.clear()
    #         # 立即清理旧文本并回收入池
    #         for item in self.text_items:
    #             item.hide()
    #             self._text_pool.append(item)
    #         self.text_items.clear()
    #         return

    #     xs, ys, brushes, symbols, sizes, data = [], [], [], [], [], []

    #     # 先将当前显示的文本回收入池
    #     for item in self.text_items:
    #         item.hide()
    #         self._text_pool.append(item)
    #     self.text_items.clear()

    #     for i, sig in enumerate(signals):
    #         y_pos = y_visuals[i] if y_visuals is not None else sig.price
            
    #         xs.append(sig.bar_index)
    #         ys.append(y_pos)
    #         brushes.append(pg.mkBrush(sig.color))
    #         symbols.append(sig.symbol)
    #         sizes.append(sig.size)
    #         # data 存储 meta 信息供点击回调使用
    #         data.append(sig.to_visual_hit()['meta'])

    #         # 添加价格文字标签
    #         is_buy = sig.signal_type in (SignalType.BUY, SignalType.ADD, SignalType.SHADOW_BUY)
    #         # anchor (x, y): (0.5, 1) means center-bottom of text is at pos
    #         # If is_buy, text should be BELOW the marker
    #         anchor = (0.5, -0.5) if is_buy else (0.5, 1.5)
    #         # 颜色适配主题
    #         text_color = (255, 120, 120) if is_buy else (120, 255, 120)

    #         txt = self._get_text_item()
    #         txt.setText(f"{sig.price:.2f}")
    #         txt.setAnchor(anchor)
    #         txt.setColor(text_color)
    #         txt.setPos(sig.bar_index, y_pos)
    #         self.text_items.append(txt)

    #     scatter.setData(x=xs, y=ys, brush=brushes, symbol=symbols, size=sizes, data=data)

    def update_signals(self, signals: list[SignalPoint], target='kline', y_visuals=None, day_df=None, linkage_date=None):
        """
        更新信号显示
        :param signals: SignalPoint 列表
        :param target: 'kline' 或 'tick'
        :param y_visuals: 可选的视觉 Y 坐标列表 (用于对齐 K 线上下方)
        :param day_df: [NEW] K线数据，用于计算距今时间
        :param linkage_date: [REFINED] 只有当信号匹配此日期时才显示 D+N 标签
        """
        import math

        plot = self.kline_plot if target == 'kline' else self.tick_plot
        scatter = self.kline_scatter if target == 'kline' else self.tick_scatter

        if not signals:
            scatter.clear()
            for item in self.text_items[target]:
                item.hide()
                self._text_pool[target].append(item)
            self.text_items[target].clear()
            return

        xs, ys, brushes, symbols, sizes, data, pens = [], [], [], [], [], [], []

        # 回收旧文本
        for item in self.text_items[target]:
            item.hide()
            self._text_pool[target].append(item)
        self.text_items[target].clear()

        for i, sig in enumerate(signals):
            y_pos = y_visuals[i] if y_visuals is not None else sig.price
            x_pos = sig.bar_index

            # === NaN / None / Slice 保护 ===
            # [FIX] math.isnan cannot handle slice objects. Must convert or skip.
            if isinstance(x_pos, slice):
                x_pos = x_pos.start if x_pos.start is not None else 0
            if isinstance(y_pos, slice):
                y_pos = y_pos.start if y_pos.start is not None else 0

            if x_pos is None or y_pos is None:
                continue
                
            try:
                # Convert to float to ensure math.isnan works and check for validity
                fx = float(x_pos)
                fy = float(y_pos)
                if math.isnan(fx) or math.isnan(fy):
                    continue
                x_pos, y_pos = fx, fy
            except (TypeError, ValueError):
                continue

            # [UPGRADE] Special handling for Emoji Markers
            is_emoji = isinstance(sig.symbol, str) and len(sig.symbol) == 1 and ord(sig.symbol) > 127
            if is_emoji:
                marker = self._get_text_item(target)
                marker.setHtml(f'<div style="font-size: {sig.size}pt; color: #FFD700; font-weight: bold;">{sig.symbol}</div>')
                marker.setAnchor((0.5, 0.5))
                marker.setPos(x_pos, y_pos)
                marker.show()
                self.text_items[target].append(marker)
                
                xs.append(x_pos)
                ys.append(y_pos)
                brushes.append(self._transparent_brush)
                symbols.append('o') 
                sizes.append(sig.size)
                pens.append(self._transparent_pen)
                data.append(sig.to_visual_hit()['meta'])
            else:
                xs.append(x_pos)
                ys.append(y_pos)
                color = pg.mkColor(sig.color)
                color_key = color.rgba()
                if color_key not in self._signal_brushes:
                    if len(self._signal_brushes) >= 128:
                        self._signal_brushes.clear()
                    self._signal_brushes[color_key] = pg.mkBrush(color)
                brushes.append(self._signal_brushes[color_key])
                symbols.append(sig.symbol)
                sizes.append(sig.size)
                pens.append(self._no_pen)
                data.append(sig.to_visual_hit()['meta'])

            if target == 'kline':
                label_text = None
                text_color = (255, 255, 255)
                
                # 如果是 Emoji 标记（如火箭 🚀），则不额外画 B / S 标签以防重叠
                if not is_emoji:
                    if sig.signal_type in (SignalType.BUY, SignalType.SHADOW_BUY):
                        label_text = "B"
                        text_color = (255, 0, 0)      # 极其醒目的绝对纯红色，提供高亮对比
                    elif sig.signal_type == SignalType.ADD:
                        label_text = "A"
                        text_color = (255, 215, 0)    # 亮金黄色，标识加仓
                    elif sig.signal_type in (SignalType.SELL, SignalType.STOP_LOSS, SignalType.TAKE_PROFIT, SignalType.SHADOW_SELL):
                        label_text = "S"
                        text_color = (0, 255, 0)      # 纯绿色，清晰显示卖出/止损/止盈
                
                if label_text:
                    txt = self._get_text_item(target)
                    anchor = (0.5, 1.4)           # 物理位置置于点上方
                    
                    txt.setText(label_text)
                    txt.setAnchor(anchor)
                    txt.setColor(text_color)
                    txt.setFont(self._label_font)
                    txt.setPos(x_pos, y_pos)
                    self.text_items[target].append(txt)
            else:
                # [UPGRADE] 分时图信号高质感富文本气泡展示
                if getattr(sig, 'is_kline', False):
                    continue # 过滤 K 线层投影信号，防止错位到分时图

                sig_type_str = str(getattr(sig, 'signal_type', '')).upper()
                is_buy = any(kw in sig_type_str for kw in ["BUY", "FOLLOW", "买入", "加仓"]) and "EXIT" not in sig_type_str
                label_color = QColor(255, 120, 120) if is_buy else QColor(120, 255, 120)
                anchor_val = (0.5, -0.4) if is_buy else (0.5, 1.4)
                
                reason = str(getattr(sig, 'reason', ''))
                symbol = getattr(sig, 'symbol_override', None) or getattr(sig, 'symbol', 'o')
                if symbol not in ('B', 'S') and symbol == 'o':
                    if "🔥" in reason or "趋势加速" in reason: symbol = "🔥"
                    elif "🚀" in reason or "强势结构" in reason: symbol = "🚀"
                    elif "🎯" in reason or "买入" in reason: symbol = "🎯"
                
                action_name = "买" if is_buy else "卖"
                if symbol in ('B', 'S'):
                    action_name = symbol
                
                reason_clean = reason.replace("强势结构", "强势").replace("趋势加速", "加速") \
                                     .replace("超跌企稳", "企稳").replace("买入", "").replace("卖出", "") \
                                     .replace("引擎", "").replace("[", "").replace("]", "").strip()
                if len(reason_clean) > 8:
                    reason_clean = reason_clean[:8]
                
                symbol_disp = f"{symbol} " if symbol in ("🚀", "🔥", "🎯", "B", "S") else ""
                reason_disp = f" {reason_clean}" if reason_clean else ""
                
                bg_brush = pg.mkBrush(20, 20, 20, 220)
                border_pen = pg.mkPen(label_color, width=1)
                
                txt = self._get_text_item(target)
                txt.setAnchor(anchor_val)
                txt.border = border_pen
                txt.fill = bg_brush
                
                html_text = f'<div style="color: {label_color.name()}; font-size: 9pt; font-weight: bold; padding: 2px;">{symbol_disp}{action_name}:{y_pos:.2f}{reason_disp}</div>'
                txt.setHtml(html_text)
                txt.setPos(x_pos, y_pos)
                self.text_items[target].append(txt)

        scatter.setData(x=xs, y=ys, brush=brushes, symbol=symbols, size=sizes, pen=pens, data=data)

    def set_on_click_handler(self, handler):
        """设置信号点击回调"""
        self.kline_scatter.sigClicked.connect(handler)
        self.tick_scatter.sigClicked.connect(handler)


def recv_exact(sock: socket.socket, size: int, running_cb: Optional[Callable[[], bool]] = None) -> bytes:
    buf = b""
    # ⚡ [FIX] 获取原始超时，并使用短超时循环以支持 running_cb 检查
    original_timeout = sock.gettimeout()
    start_time = time.time()
    effective_timeout = original_timeout if original_timeout is not None else 30.0
    
    try:
        sock.settimeout(1.0) # ⚡ [PERF] 进入循环前只设置一次短超时，避免在循环内频繁调用
        while len(buf) < size:
            if running_cb and not running_cb():
                raise RuntimeError("Listener stopped")
            
            # 检查总超时，防止死循环
            if time.time() - start_time > effective_timeout:
                raise socket.timeout("recv_exact timeout")

            try:
                chunk = sock.recv(size - len(buf))
                if not chunk:
                    raise ConnectionError("Socket closed")
                buf += chunk
            except socket.timeout:
                continue
    finally:
        # 恢复原始超时设置
        sock.settimeout(original_timeout)
    return buf


class CommandListenerThread(QThread):
    command_received = pyqtSignal(str)
    dataframe_received = pyqtSignal(object, str)

    def __init__(self, server_socket):
        super().__init__()
        self.server_socket = server_socket
        self.running = True

    def stop(self):
        self.running = False
        try:
            if self.server_socket:
                try:
                    self.server_socket.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                self.server_socket.close()
        except Exception as e:
            logger.debug(f"[IPC] Error closing server socket: {e}")
        self.quit()
        if not self.wait(1000):
            self.terminate()

    def run(self):
        self.server_socket.settimeout(1.0)
        if not hasattr(self, 'executor') or not self.executor:
            self.executor = ThreadPoolExecutor(max_workers=2)
            logger.debug(f"ℹ️ Viz: 独立创建私有线程池 (Workers: 2)")
        while self.running:
            try:
                client_socket, addr = self.server_socket.accept()
                self.executor.submit(self._handle_client, client_socket, addr)
            except socket.timeout:
                continue
            except Exception as e:
                if self.running:
                    logger.error(f"[IPC] Accept error: {e}")
                break
        self.executor.shutdown(wait=False)

    def _handle_client(self, client_socket: socket.socket, addr):
        """处理单个客户端的长连接或短连接 (工业级 Server 端模式)"""
        try:
            client_socket.settimeout(30.0) # 长连接默认超时
            while self.running:
                # 1. 精确读取 4 字节协议头
                try:
                    prefix = recv_exact(client_socket, 4, lambda: self.running)
                except (ConnectionError, RuntimeError, socket.timeout):
                    break # 退出循环，关闭此连接
                
                if not prefix:
                    break

                if prefix == b"DATA":
                    # --- DATA 模式：二进制大数据包 ---
                    try:
                        header = recv_exact(client_socket, 4, lambda: self.running)
                        if not header: break
                        size = struct.unpack("!I", header)[0]
                        if size > 200 * 1024 * 1024:
                            logger.error(f"[IPC] Packet too large ({size} bytes).")
                            break
                        payload = recv_exact(client_socket, size, lambda: self.running)
                        if not payload: break
                        raw_data = pickle.loads(payload)
                        if isinstance(raw_data, tuple) and len(raw_data) == 2:
                            msg_type, df_obj = raw_data
                            self.dataframe_received.emit(df_obj, msg_type)
                    except Exception as e:
                        logger.error(f"[IPC] DATA Packet process error: {e}")
                        break

                elif prefix in (b"CODE", b"TIME", b"SIGN"):
                    # --- CODE 模式：文本指令流 ---
                    try:
                        # 🚀 [FIX] 使用定界符模式读取。直到读取到 \n，解决粘包解析失败。
                        line_bytes = [prefix]
                        # ⚡ [REFINED] 为指令流读取增加超时控制和退出检查，防止关闭窗口时阻塞
                        read_start = time.time()
                        client_socket.settimeout(1.0) # ⚡ [PERF] 循环外设置一次即可
                        while self.running:
                            if time.time() - read_start > 30.0: # 指令流最大等待 30s
                                break
                            try:
                                char = client_socket.recv(1)
                                if not char or char == b"\n":
                                    break
                                line_bytes.append(char)
                            except socket.timeout:
                                continue
                        
                        cmd = b"".join(line_bytes).decode("utf-8", errors='ignore').strip()
                        if "|" in cmd:
                            self.command_received.emit(cmd)
                        
                        client_socket.settimeout(30.0) # 重新进入长连接等待
                    except Exception as e:
                        logger.error(f"[IPC] Command process error: {e}")
                        break
                else:
                    logger.warning(f"[IPC] Unknown protocol prefix: {prefix}. Discarding connection.")
                    break
        except Exception as e:
            if self.running:
                logger.debug(f"[IPC] Client handler error: {e}")
        finally:
            try:
                client_socket.close()
            except:
                pass


duration_date_day = 120
duration_date_2d = 250      #
duration_date_up = 250      #
# duration_date_up = 190
# duration_date_up = 120
duration_date_week = 500    #3-ma60d
# duration_date_month = 300
duration_date_month = 1000    #3-ma20d
#m : 510 ma26

Resample_LABELS_Days = {'d':duration_date_day,'2d':duration_date_2d,'3d':duration_date_up,
                      '5d':300, '45d':3000,
                      'w':duration_date_week,'m':duration_date_month, '3M':4000}

class DataLoaderThread(QThread):
    data_loaded: pyqtSignal = pyqtSignal(object, object, object, object) # code, day_df, tick_df, signal_history_df
    code: str
    resample: str
    mutex_lock: QMutex
    fastohlc: bool
    _search_code: Optional[str]
    _resample: Optional[str]

    # [NEW] 极简极限性能缓存模式
    # _df_cache: {(code, resample, fastohlc): (df, timestamp, size)}
    _df_cache: Dict[tuple, tuple] = {}  
    _df_cache_keys: List[tuple] = []    # FIFO 队列
    _total_cache_memory: int = 0        # 当前总内存占用 (bytes)
    
    # _tick_cache: {code: (df, timestamp, size)}
    _tick_cache: Dict[str, tuple] = {}  
    _tick_cache_keys: List[str] = []    # FIFO 队列
    _total_tick_memory: int = 0         # 当前分时总内存占用
    
    _cache_lock = threading.Lock()
    MAX_CACHE_COUNT = 100
    MAX_CACHE_MEMORY = 5 * 1024 * 1024       # 5MB 限制
    MAX_TICK_CACHE_MEMORY = 5 * 1024 * 1024  # 5MB 限制

    def __init__(self, code: str, mutex_lock: QMutex, resample: str = 'd', fastohlc: bool = True, sina=None, parent_win=None) -> None:
        super().__init__()
        self.code = code
        self.resample = resample
        self.mutex_lock = mutex_lock # 存储锁对象
        self.fastohlc = fastohlc
        self.sina = sina # [NEW] Use shared Sina instance
        self.parent_win = parent_win # [NEW] Store parent window for logger access
        self._search_code = None
        self._resample = None
        self._is_interrupted = False  # [NEW] 中断标志位

    def stop_logic(self):
        """[NEW] 外部调用以标记该线程已陈旧，应尽快停止"""
        self._is_interrupted = True
        logger.debug(f"[DataLoaderThread] Thread for {self.code} flagged as interrupted.")

    def stop(self):
        """退出数据加载线程"""
        if self.isRunning():
            self.quit()
            if not self.wait(1000):
                self.terminate()

    def run(self) -> None:
        try:
            # 使用 QMutexLocker 自动管理锁定和解锁
            if self._search_code == self.code and self._resample == self.resample:
                return  # 数据已经加载过，不重复
            
            day_df = pd.DataFrame()
            tick_df = pd.DataFrame()

            is_work_time = cct.get_work_time()

            # 1. Fetch Daily Data (Historical) with Session Awareness
            cache_key = (self.code, self.resample, self.fastohlc)
            # day_ttl = 10 # 交易时间 10 分钟 TTL，非交易时间永久有效
            
            with DataLoaderThread._cache_lock:
                if cache_key in DataLoaderThread._df_cache:
                    val = DataLoaderThread._df_cache[cache_key]
                    if len(val) == 3:
                        cached_df, ts, _ = val
                    else:
                        cached_df, ts = val # 兼容旧结构
                    # 智能 TTL 判断：
                    # 1. 如果当前日期不同于缓存产生日期 -> 必须重新获取 (交易日变化)
                    # 2. 如果在交易时间 -> 检查 10 分钟 TTL
                    # 3. 如果在非交易时间 -> 永久有效 (直至日期变化)
                    cache_date = datetime.fromtimestamp(ts).date()
                    current_date = datetime.now().date()
                    if cache_date == current_date:
                        # if not is_work_time or (time.time() - ts < day_ttl):
                        day_df = cached_df
                        logger.debug(f"[DataLoaderThread] Day Cache Hit: {self.code} (Work:{is_work_time})")
            
            if day_df.empty:
                for attempt in range(3):
                    if self._is_interrupted: return # ⭐ 循环内检查
                    try:
                        with timed_ctx(f"get_tdx_Exp_day_to_df_att{attempt} {self.code}", warn_ms=800):
                            day_df = tdd.get_tdx_Exp_day_to_df(
                                self.code, 
                                dl=Resample_LABELS_Days[self.resample], 
                                resample=self.resample, 
                                fastohlc=self.fastohlc
                            )
                        if not day_df.empty:
                            # [NEW] 存入缓存并执行 FIFO 驱逐 (极限性能模式)
                            df_size = day_df.memory_usage().sum()
                            with DataLoaderThread._cache_lock:
                                # 处理重复 Key (虽然概率低)
                                if cache_key in DataLoaderThread._df_cache:
                                    val = DataLoaderThread._df_cache.pop(cache_key)
                                    old_size = val[2] if len(val) == 3 else 0
                                    DataLoaderThread._total_cache_memory -= old_size
                                    if cache_key in DataLoaderThread._df_cache_keys:
                                        DataLoaderThread._df_cache_keys.remove(cache_key)

                                DataLoaderThread._df_cache[cache_key] = (day_df, time.time(), df_size)
                                DataLoaderThread._df_cache_keys.append(cache_key)
                                DataLoaderThread._total_cache_memory += df_size
                                
                                # FIFO 驱逐逻辑 (数量或内存超限)
                                while len(DataLoaderThread._df_cache_keys) > DataLoaderThread.MAX_CACHE_COUNT or \
                                      DataLoaderThread._total_cache_memory > DataLoaderThread.MAX_CACHE_MEMORY:
                                    old_key = DataLoaderThread._df_cache_keys.pop(0)
                                    val = DataLoaderThread._df_cache.pop(old_key)
                                    old_size = val[2] if len(val) == 3 else 0
                                    DataLoaderThread._total_cache_memory -= old_size
                                    logger.debug(f"[DataLoaderThread] Cache Evicted: {old_key} size: {old_size/1024:.1f}KB, remaining: {DataLoaderThread._total_cache_memory/1024/1024:.2f}MB")

                            if 'ma60d' in day_df.columns:
                                with timed_ctx(f"get_tdx_Exp_day_to_df_att_cycle_stage{attempt}", warn_ms=300):
                                    day_df['cycle_stage'] = calc_cycle_stage_vect(day_df)
                            break
                    except Exception as e:
                        import traceback;traceback.print_exc()
                        if attempt == 2:
                            logger.warning(f"Final attempt failed for day_df {self.code}: {e}")
                        else:
                            time.sleep(0.05 * (attempt + 1))
            
            # ⭐ [NEW] 阶段间检查
            if self._is_interrupted: return

            # 2. Fetch Realtime/Tick Data (Intraday) with Cache (5s Interval)
            # [NEW] 极限性能分时缓存逻辑
            tick_key = self.code
            tick_interval = getattr(cct.CFG, 'duration_sleep_time', 5)
            is_work_time = cct.get_work_time()
            
            with DataLoaderThread._cache_lock:
                if tick_key in DataLoaderThread._tick_cache:
                    val = DataLoaderThread._tick_cache[tick_key]
                    if len(val) == 3:
                        cached_tick_df, ts, _ = val
                    else:
                        cached_tick_df, ts = val
                    # 智能判断：日期变更或超时则失效
                    cache_date = datetime.fromtimestamp(ts).date()
                    current_date = datetime.now().date()
                    if cache_date == current_date:
                        # 判断是否过有效期 (若不在交易时间，缓存永不过期直到次日)
                        if not is_work_time or (time.time() - ts < tick_interval):
                            tick_df = cached_tick_df
                            logger.debug(f"[DataLoaderThread] Tick Cache Hit: {self.code} (WorkTime:{is_work_time})")
            
            if tick_df.empty:
                for attempt in range(3):
                    if self._is_interrupted: return # ⭐ 循环内检查
                    try:
                        with timed_ctx(f"get_real_time_tick_att{attempt}", warn_ms=800):
                            # tick_df = sina_data.Sina().get_real_time_tick(self.code, enrich_data=True)
                            s = self.sina if self.sina else sina_data.Sina(readonly=True)
                            tick_df = s.get_real_time_tick(self.code, enrich_data=True)
                            # logger.debug(f'get_real_time_tick_att{attempt} get_real_time_tick : {tick_df[:3]}')
                        if not tick_df.empty:
                            # 存入缓存
                            df_size = tick_df.memory_usage().sum()
                            with DataLoaderThread._cache_lock:
                                if tick_key in DataLoaderThread._tick_cache:
                                    val = DataLoaderThread._tick_cache.pop(tick_key)
                                    old_size = val[2] if len(val) == 3 else 0
                                    DataLoaderThread._total_tick_memory -= old_size
                                    if tick_key in DataLoaderThread._tick_cache_keys:
                                        DataLoaderThread._tick_cache_keys.remove(tick_key)
                                
                                DataLoaderThread._tick_cache[tick_key] = (tick_df, time.time(), df_size)
                                DataLoaderThread._tick_cache_keys.append(tick_key)
                                DataLoaderThread._total_tick_memory += df_size
                                
                                # Tick FIFO
                                while len(DataLoaderThread._tick_cache_keys) > DataLoaderThread.MAX_CACHE_COUNT or \
                                      DataLoaderThread._total_tick_memory > DataLoaderThread.MAX_TICK_CACHE_MEMORY:
                                    old_key = DataLoaderThread._tick_cache_keys.pop(0)
                                    val = DataLoaderThread._tick_cache.pop(old_key)
                                    old_size = val[2] if len(val) == 3 else 0
                                    DataLoaderThread._total_tick_memory -= old_size
                            break
                    except Exception as e:
                        if attempt == 2:
                            logger.warning(f"Final attempt failed for tick_df {self.code}: {e}")
                        else:
                            time.sleep(0.05 * (attempt + 1))

            if day_df.empty and tick_df.empty:
                logger.error(f"Failed to load any data for {self.code} after retries")

            # 3. Fetch Signal History (Historical Trades)
            signal_history_df = pd.DataFrame()
            if hasattr(self, 'parent_win') and self.parent_win and getattr(self.parent_win, 'show_signals', False):
                try:
                    # 即使 day_df/tick_df 成功，信号历史也应顺带加载，防止 UI 线程读取 CSV 导致闪烁
                    signal_history_df = self.parent_win.logger.get_signal_history_df()
                except: pass

            self._search_code = self.code
            self._resample = self.resample
            with timed_ctx("emit", warn_ms=1800):
                self.data_loaded.emit(self.code, day_df, tick_df, signal_history_df)

        except Exception:
            logger.exception(f"DataLoaderThread Critical Error for {self.code}")
            # 注意：即便出错也 emit，否则 UI 线程可能一直处于等待状态
            self.data_loaded.emit(self.code, pd.DataFrame(), pd.DataFrame())
        finally:
            logger.debug(f"[DataLoaderThread] Thread for {self.code} is exiting run().")

class SBCTestThread(QThread):
    """SBC 模式验证后台线程，防止 GUI 卡死"""

    finished_data = pyqtSignal(dict, object)
    error_occurred = pyqtSignal(str)

    def __init__(self, code: str, use_live: bool, hdf5_lock=None, extra_lines=None, realtime=False, win_ref=None, concise: bool = True):
        super().__init__()
        self.code = code
        self.use_live = use_live
        self.hdf5_lock = hdf5_lock
        self.extra_lines = extra_lines
        self.realtime = realtime
        self.win_ref = win_ref
        self.concise = concise

    def run(self):
        try:
            try:
                import verify_sbc_pattern
            except ImportError:
                from stock_standalone import verify_sbc_pattern

            result = verify_sbc_pattern.verify_with_real_data(
                self.code,
                use_live=self.use_live,
                show_viz=False,
                hdf5_lock=self.hdf5_lock,
                extra_lines=self.extra_lines,
                concise=self.concise
            )

            if result and isinstance(result, dict):
                result["_realtime"] = self.realtime   # 带回GUI
                result["_use_live"] = self.use_live   # 带回GUI
                result["code"] = self.code           # 增加 code 标识
                self.finished_data.emit(result, self.win_ref)
            else:
                self.error_occurred.emit(f"未能获取 {self.code} 的验证数据")

        except Exception as e:
            import traceback
            error_msg = f"SBC 线程执行失败: {str(e)}"
            logger.error(f"{error_msg}\n{traceback.format_exc()}")
            self.error_occurred.emit(error_msg)

class ReentryBacktestThread(QThread):
    """Re-entry 历史回测后台异步线程，防止主线程假死"""
    finished_sig = pyqtSignal(str, str) # code, report_text
    
    def __init__(self, code: str, name: str, resample: str = "d", parent=None):
        super().__init__(parent)
        self.code = code
        self.name = name
        self.resample = resample
        
    def run(self):
        try:
            # 引入我们的历史回测主入口
            from scratch.test_reentry_backtest import run_backtest_and_get_report
            
            # Clean emojis from code
            code_clean = self.code.strip()
            for icon in ['🔴', '🟢', '📊', '⚠️']:
                code_clean = code_clean.replace(icon, '').strip()
            code_clean = code_clean.zfill(6)
            
            # Clean emojis from name
            name_clean = str(self.name).strip() if self.name else ""
            for icon in ['🔴', '🟢', '📊', '⚠️']:
                name_clean = name_clean.replace(icon, '').strip()
                
            report = run_backtest_and_get_report(code_clean, name_clean, only_report=True, resample=self.resample)
            self.finished_sig.emit(code_clean, report)
        except Exception as e:
            import traceback
            err_msg = f"Re-entry 回测执行失败: {e}\n{traceback.format_exc()}"
            self.finished_sig.emit(self.code, err_msg)

def tick_to_daily_bar(tick_df: pd.DataFrame) -> pd.DataFrame:
    """
    极限性能版：将 tick_df 聚合成“今天的一根日 K”
    输出和原 tick_to_daily_bar 逻辑完全一致
    """
    if tick_df is None or tick_df.empty:
        return pd.DataFrame()

    df = tick_df

    # --- 1. 取 ticktime ---
    if isinstance(df.index, pd.MultiIndex) and 'ticktime' in df.index.names:
        tick_time = pd.to_datetime(df.index.get_level_values('ticktime').values)
    elif 'ticktime' in df.columns:
        tick_time = pd.to_datetime(df['ticktime'].values)
    else:
        return pd.DataFrame()

    dates = tick_time.normalize()
    latest_date = dates.max()
    mask = dates == latest_date
    df = df.loc[mask]

    if df.empty:
        return pd.DataFrame()

    # --- 2. 确定价格列 ---
    price_col = 'close'
    if price_col not in df.columns:
        for c in ['price', 'trade']:
            if c in df.columns:
                price_col = c
                break

    # --- 3. 获取 OHLC ---
    def get_val(keys, fallback_func, use_last=True):
        for k in keys:
            if k in df.columns:
                valid = df[k].to_numpy()
                valid = valid[valid > 0]
                if valid.size > 0:
                    return valid[-1] if use_last else valid[0]
        return fallback_func()

    open_p = get_val(['open', 'nopen'], lambda: df[price_col].to_numpy()[0], use_last=False)
    high_p = get_val(['high', 'nhigh'], lambda: df[price_col].to_numpy().max())
    low_p = get_val(['low', 'nlow'], lambda: df[price_col].to_numpy().min())
    close_p = df[price_col].to_numpy()[-1]

    # --- 4. 修正 High/Low 包络 Open/Close ---
    high_p = max(high_p, open_p, close_p)
    low_p = min(low_p, open_p, close_p)

    volume = df['volume'].to_numpy()[-1] if 'volume' in df.columns else 0

    bar = pd.DataFrame(
        {
            'open': [open_p],
            'high': [high_p],
            'low': [low_p],
            'close': [close_p],
            'volume': [volume]
        },
        index=[latest_date.strftime('%Y-%m-%d')]
    )

    logger.debug(f'Generated bar for {latest_date.strftime("%Y-%m-%d")}, close={close_p}')
    return bar


def tick_to_daily_bar_slow(tick_df: pd.DataFrame) -> pd.DataFrame:
    """
    将 tick_df（MultiIndex: code, ticktime）聚合成“今天的一根日 K”
    返回：
        index: DatetimeIndex([today])
        columns: open, high, low, close, volume
    """
    if tick_df is None or tick_df.empty:
        return pd.DataFrame()

    df = tick_df
    # === 1. 取 ticktime ===
    if isinstance(df.index, pd.MultiIndex) and 'ticktime' in df.index.names:
        tick_time = pd.to_datetime(df.index.get_level_values('ticktime'))
    elif 'ticktime' in df.columns:
        tick_time = pd.to_datetime(df['ticktime'])
    else:
        return pd.DataFrame()

    df['_dt'] = tick_time
    df['_date'] = df['_dt'].dt.normalize()

    # [FIX] 不要强制使用系统日期的“今天”，因为在凌晨或非交易日，数据实际上是上一个交易日的。
    # 应该使用数据中的最新日期。
    if df.empty:
        return pd.DataFrame()
        
    latest_date = df['_date'].max()
    df = df[df['_date'] == latest_date]
    today_str = latest_date.strftime('%Y-%m-%d')
    
    if df.empty:
        return pd.DataFrame()

    # === 2. 价格列统一与 OHLC 获取 ===
    # 优先使用官方字段 (open, high, low)，因为它们通常代表全天的累进值
    # 如果缺失，再降级到价格列统计
    price_col = 'close'
    if price_col not in df.columns:
        for c in ['price', 'trade']:
            if c in df.columns:
                price_col = c
                break
    
    # 查找官方 OHLC 列
    def get_val(df, keys, fallback_func, use_last=True):
        for k in keys:
            if k in df.columns:
                valid = df[k][df[k] > 0]
                if not valid.empty:
                    return valid.iloc[-1] if use_last else valid.iloc[0]
        return fallback_func()

    try:
        # Open: 优先官方 open，其次第一笔价
        open_p = get_val(df, ['open', 'nopen'], lambda: df[price_col].iloc[0], use_last=False)
        # High: 优先官方 high，其次统计最高价
        high_p = get_val(df, ['high', 'nhigh'], lambda: df[price_col].max())
        # Low: 优先官方 low，其次统计最低价
        low_p = get_val(df, ['low', 'nlow'], lambda: df[price_col].min())
        # Close: 最后一笔价
        close_p = df[price_col].iloc[-1]
        
        # 修正逻辑：High/Low 必须包络 Open/Close
        high_p = max(high_p, open_p, close_p)
        low_p = min(low_p, open_p, close_p)

        bar = pd.DataFrame(
            {
                'open':   [open_p],
                'high':   [high_p],
                'low':    [low_p],
                'close':  [close_p],
                'volume': [df['volume'].iloc[-1] if 'volume' in df.columns else 0],
            },
            index=[today_str],
        )
        logger.debug(f'Generated bar for {today_str}, close={bar["close"].values[0]}')
        return bar
    except Exception as e:
        logger.error(f"tick_to_daily_bar error: {e}")
        return pd.DataFrame()


def test_tick_df():
    s = sina_data.Sina(readonly=True)
    tick_df = s.get_real_time_tick('000603')
    today_bar = tick_to_daily_bar(tick_df)
    print(f'today_bar: {today_bar}')
    import ipdb;ipdb.set_trace()

    # test_tick_df()

def drop_tick_all_zero(df: pd.DataFrame) -> pd.DataFrame:
    """
    删除 tick 中 OHLC + volume 全为 0 的脏行
    - 不 reset index
    - 保留 MultiIndex
    - 适用于 tick / 分时
    """
    if df.empty:
        return df

    cols = [c for c in ('close', 'high', 'low', 'volume') if c in df.columns]
    if not cols:
        return df

    mask_valid = df[cols].ne(0).any(axis=1)
    return df.loc[mask_valid]


def realtime_worker_process(task_queue, queue, stop_flag, log_level=None, debug_realtime=False, interval=None, sina_instance=None):
    """多进程常驻拉取实时数据"""
    if interval is None:
        interval = getattr(cct.CFG, 'duration_sleep_time', 5)
    
    s = sina_instance if sina_instance else sina_data.Sina(readonly=True)
    current_code = None
    force_fetch = False
    
    while stop_flag.value:
        # 1. 检查是否有新任务（切换股票，不阻塞）
        try:
            new_code = task_queue.get_nowait()
            if new_code:
                current_code = new_code
                force_fetch = True
        except Empty:
            pass

        if not current_code:
            try:
                # 只在空闲时阻塞等待第一个任务，提升响应速度并利于退出 (1s)
                current_code = task_queue.get(timeout=1.0)
                force_fetch = True
            except Empty:
                pass
            continue

        try:
            code = current_code
            # ⭐ 核心逻辑：如果是切股后的第一笔，或者处于交易时间，则执行抓取
            is_work_time = (cct.get_work_time() and cct.get_now_time_int() > 925)
            if is_work_time or debug_realtime or force_fetch:
                with timed_ctx("realtime_worker_process", warn_ms=1800):
                    tick_df = s.get_real_time_tick(code, enrich_data=True)
                    # logger.debug(f'realtime_worker_process tick_df: {tick_df[:3]}')
                    # tick_df = drop_tick_all_zero(tick_df)
                if tick_df is not None and not tick_df.empty:
                    with timed_ctx("realtime_worker_tick_to_daily_bar", warn_ms=1800):
                        today_bar = tick_to_daily_bar(tick_df)
                        # print(f'today_bar:{today_bar}')
                        try:
                            queue.put_nowait((code, tick_df, today_bar))
                            force_fetch = False # 成功抓取一次后清除强制标记
                        except Full:
                            pass
        except Exception as e:
            import traceback
            traceback.print_exc()
            # 异常发生时也检查 stop_flag
            if stop_flag and stop_flag.value:
                # 细化异常冷却等待，支持提前退出
                err_backoff = time.time() + interval
                while time.time() < err_backoff and stop_flag.value:
                    time.sleep(0.5)
        if stop_flag.value:
            # 优化冷却机制：更频繁地检查停止标志和新任务，增强退出响应性 (KISS)
            end_wait_time = time.time() + interval
            while time.time() < end_wait_time and stop_flag.value:
                try:
                    nc = task_queue.get_nowait()
                    if nc:
                        current_code = nc
                        break # 立即切股
                except Empty:
                    pass
                time.sleep(0.2) # 将原来的 1s sleep 细化为 0.2s，确保退出时能快速响应

    print("[IPC] realtime_worker_process exited cleanly")

def calc_auto_channel(day_df, ur=6, lr=6):
    """
    根据通达信原版公式计算自动回归通道线 (委托 TDXChannelFactory 统一权威工厂)
    """
    if day_df is None or len(day_df) < 5:
        n = len(day_df) if day_df is not None else 0
        return np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan), 0.0, 0
    from JSONData.tdx_channel_factory import TDXChannelFactory
    return TDXChannelFactory.get_visualizer_channel(day_df)


def calc_kx_trend_lines_list(day_df, limit_low, limit_high, idx_far=0):
    """
    计算每条 KX 趋势线数据 (委托 TDXChannelFactory 统一权威工厂)
    严格遵照通达信 DRAWLINE(LOW<=LLV(LOW,20), LOW, HIGH>=HHV(HIGH,20), LLV(LOW,4), 1) 动态连续对齐机制
    """
    if day_df is None or len(day_df) < 5:
        return []
    from JSONData.tdx_channel_factory import TDXChannelFactory
    return TDXChannelFactory.get_kx_trend_lines(day_df, limit_low, limit_high, idx_far)

def _normalize_dataframe(df: pd.DataFrame, normalize: bool = True) -> pd.DataFrame:
    """
    统一 DataFrame 结构（最终稳定版）：

    输出保证：
    - 存在列：code, date
    - date 类型：datetime64[ns]，根据参数决定是否 normalize 至 YYYY-MM-DD
    - 不混用 str / Timestamp
    - 可直接 set_index('date') + sort_index()

    处理逻辑：
    - MultiIndex(code, ticktime/date/...) → 列
    - 单层 index → 兜底转列
    - 所有时间统一 → datetime → normalize
    """
    df = df.copy()

    # ---------- 1. 统一抽取 code / time ----------
    ts = None

    if isinstance(df.index, pd.MultiIndex):
        idx_names = df.index.names

        # code
        if 'code' in idx_names:
            df['code'] = df.index.get_level_values('code')
        else:
            df['code'] = df.index.get_level_values(0)

        # time / date
        time_level = None
        for name in idx_names:
            if name and name.lower() in ('ticktime', 'time', 'datetime', 'date'):
                time_level = name
                break

        ts = (
            df.index.get_level_values(time_level)
            if time_level
            else df.index.get_level_values(1)
        )

        df.reset_index(drop=True, inplace=True)

    else:
        # 单层 index
        if 'ticktime' in df.columns:
            ts = df['ticktime']
        elif 'date' in df.columns:
            ts = df['date']
        else:
            # index 当时间兜底
            ts = df.index

        # code 兜底
        if 'code' not in df.columns:
            df = df.reset_index(drop=False)
            df.rename(columns={df.columns[0]: 'code'}, inplace=True)

    # ---------- 2. 时间统一转 datetime ----------
    ts = pd.to_datetime(ts, errors='coerce')

    # ---------- 3. 统一成“日粒度 YYYY-MM-DD” ----------
    if ts is not None:
        if hasattr(ts, 'dt'):
            df['date'] = ts.dt.normalize() if normalize else ts
        elif hasattr(ts, 'normalize'):
            df['date'] = ts.normalize() if normalize else ts
        else:
            df['date'] = ts

        # ---------- 4. 清洗非法数据 ----------
        df = df.dropna(subset=['date'])

    # ---------- 5. 删除旧时间字段，避免污染 ----------
    for col in ('ticktime',):
        if col in df.columns:
            df.drop(columns=col, inplace=True)

    return df


def _prepare_chart_dataframe(df, normalize=True):
    """标准索引只复制一次，保留加载缓存与原始历史快照的隔离。"""
    index = df.index
    if (isinstance(index, pd.DatetimeIndex) and not index.hasnans
            and index.is_monotonic_increasing and 'code' in df.columns
            and 'date' not in df.columns and 'ticktime' not in df.columns
            and (not normalize or index.equals(index.normalize()))):
        result = df.copy()
        result.index = index.rename('date')
        return result
    result = _normalize_dataframe(df, normalize=normalize).set_index('date')
    return result if result.index.is_monotonic_increasing else result.sort_index()


def _frame_signature(df):
    """覆盖全部行与列的内容签名，防止同长度历史/分时修订命中旧缓存。"""
    if df is None:
        return None
    try:
        values = pd.util.hash_pandas_object(df, index=True).values
    except TypeError:
        # 可选元数据含 list/dict 时仍覆盖内容，避免中断 GUI 刷新。
        values = pd.util.hash_pandas_object(df.astype(str), index=True).values
    return (tuple(df.columns), tuple(str(t) for t in df.dtypes),
            tuple(df.index.names), str(df.index.dtype),
            hashlib.blake2b(values.tobytes(), digest_size=16).digest())


def _tick_plot_arrays(tick_df):
    """均价在原始行上计算，绘图和光标分别使用同一坐标体系。"""
    prices = pd.to_numeric(tick_df['close'], errors='coerce').to_numpy(dtype=float)
    if 'amount' in tick_df.columns and 'volume' in tick_df.columns:
        amount = pd.to_numeric(tick_df['amount'], errors='coerce').cumsum().to_numpy(dtype=float)
        volume = pd.to_numeric(tick_df['volume'], errors='coerce').cumsum().to_numpy(dtype=float)
        average = prices.copy()
        np.divide(amount, volume, out=average,
                  where=(volume > 0) & np.isfinite(volume) & np.isfinite(amount))
    else:
        average = pd.Series(prices).replace([np.inf, -np.inf], np.nan).expanding().mean().to_numpy()
    return prices, average, np.isfinite(prices)


from PyQt6 import QtCore, QtWidgets
from PyQt6.QtCore import Qt
from PyQt6 import sip


class NumericTreeWidgetItem(QtWidgets.QTreeWidgetItem):
    """支持数值排序的 QTreeWidgetItem

    使用 UserRole 存储的数值进行排序,而非文本
    对于没有 UserRole 数据的列,回退到字符串比较
    """
    def __lt__(self, other):
        if not isinstance(other, QtWidgets.QTreeWidgetItem):
            return super().__lt__(other)

        tree = self.treeWidget()
        if tree is None:
            return super().__lt__(other)

        col = tree.sortColumn()

        # 尝试获取 UserRole 存储的数值
        my_data = self.data(col, Qt.ItemDataRole.UserRole)
        other_data = other.data(col, Qt.ItemDataRole.UserRole)

        # 如果两者都是数值,则数值比较
        if my_data is not None and other_data is not None:
            try:
                return float(my_data) < float(other_data)
            except (ValueError, TypeError):
                pass

        # 回退到字符串比较
        return self.text(col) < other.text(col)

# ----------------- 信号消息盒子 -----------------
from typing import List
SIGNAL_QUEUE_AVAILABLE = True

class NumericTableWidgetItem(QtWidgets.QTableWidgetItem):
    """支持数值排序的 TableWidgetItem"""
    def __lt__(self, other):
        try:
            # 处理 '-' 等非数字字符为 0 或最小
            val1 = self.text().replace(',', '').strip()
            val2 = other.text().replace(',', '').strip()
            
            f1 = float(val1) if val1 and val1 != '-' else -999999.0
            f2 = float(val2) if val2 and val2 != '-' else -999999.0
            
            return f1 < f2
        except ValueError:
            return super().__lt__(other)


class SignalBoxDialog(QtWidgets.QDialog, WindowMixin):
    """信号消息盒子弹窗 (分级显示)"""
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("策略信号队列 (Top 60)")
        self.resize(850, 550)
        self.parent_window = parent
        
        # WindowMixin requirement
        self.scale_factor = get_windows_dpi_scale_factor()
        
        try:
            self.load_window_position_qt(self, "signal_box_dialog")
        except Exception as e:
            print(f"Failed to load signal box position: {e}")

        self._queue_mgr = SignalMessageQueue() if SIGNAL_QUEUE_AVAILABLE else None

        self.tables = {} # type: Dict[str, QtWidgets.QTableWidget]

        self._init_ui()
        
        # Apply initial theme from parent if available
        current_theme = getattr(parent, 'qt_theme', 'dark')
        self.apply_theme(current_theme)
        
        self.refresh()

    def apply_theme(self, theme_name):
        """应用主题样式"""
        if theme_name == 'dark':
            self.setStyleSheet("""
                QDialog {
                    background-color: #1E1E1E;
                    color: #DDDDDD;
                }
                QLabel {
                    color: #DDDDDD;
                }
                QTabWidget::pane {
                    border: 1px solid #333333;
                    background-color: #1E1E1E;
                }
                QTabBar::tab {
                    background: #2D2D2D;
                    color: #BBBBBB;
                    padding: 5px 10px;
                    border: 1px solid #333333;
                    border-bottom: none;
                    border-top-left-radius: 4px;
                    border-top-right-radius: 4px;
                }
                QTabBar::tab:selected {
                    background: #3D3D3D;
                    color: #FFFFFF;
                    border-bottom: 2px solid #007ACC;
                }
                QTabBar::tab:hover {
                    background: #333333;
                }
                QTableWidget {
                    background-color: #252526;
                    color: #DDDDDD;
                    gridline-color: #333333;
                    border: none;
                }
                QTableWidget QTableCornerButton::section {
                    background-color: #2D2D2D;
                    border: 1px solid #333333;
                }
                QTableWidget::item:selected {
                    background-color: #094771;
                    color: #FFFFFF;
                }
                QHeaderView::section {
                    background-color: #2D2D2D;
                    color: #DDDDDD;
                    padding: 4px;
                    border: 1px solid #333333;
                }
                QPushButton {
                    background-color: #333333;
                    color: #DDDDDD;
                    border: 1px solid #555555;
                    padding: 4px 8px;
                    border-radius: 3px;
                }
                QPushButton:hover {
                    background-color: #444444;
                }
                QCheckBox {
                    color: #DDDDDD;
                }
                QScrollBar:vertical {
                    border: none;
                    background: #2D2D2D;
                    width: 10px;
                    margin: 0px 0px 0px 0px;
                }
                QScrollBar::handle:vertical {
                    background: #555555;
                    min-height: 20px;
                    border-radius: 5px;
                }
                QScrollBar::handle:vertical:hover {
                    background: #666666;
                }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                    height: 0px;
                }
                QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                    background: none;
                }
                QHeaderView {
                    background-color: #2D2D2D;
                }
            """)
            self.help_label.setStyleSheet("color: #AAAAAA;")
        else:
            # Light theme (default or specific)
            self.setStyleSheet("") # Clear to use system default
            self.help_label.setStyleSheet("color: gray;")

    def _init_ui(self):
        layout = QtWidgets.QVBoxLayout(self)

        # 1. 顶部统计与工具栏
        top_layout = QtWidgets.QHBoxLayout()
        self.status_label = QtWidgets.QLabel("暂无信号")
        top_layout.addWidget(self.status_label)
        top_layout.addStretch()

        # 热度周期控制
        top_layout.addWidget(QtWidgets.QLabel("🔥热度(分):"))
        self.heat_spin = QtWidgets.QSpinBox()
        self.heat_spin.setRange(5, 240) # 5分钟 ~ 4小时
        self.heat_spin.setValue(30)     # 默认30分钟
        self.heat_spin.setSingleStep(5)
        self.heat_spin.valueChanged.connect(self.on_heat_period_changed)
        top_layout.addWidget(self.heat_spin)

        # 清理重复
        btn_clean = QtWidgets.QPushButton("🧹清理")
        btn_clean.setToolTip("清理历史重复数据 (保留最新)")
        btn_clean.clicked.connect(self.on_clean_duplicates)
        top_layout.addWidget(btn_clean)

        btn_refresh = QtWidgets.QPushButton("🔄 刷新")
        btn_refresh.clicked.connect(self.refresh)
        top_layout.addWidget(btn_refresh)

        # 强势整理扫描按钮
        btn_scan = QtWidgets.QPushButton("🛡️ 强势整理扫描")
        btn_scan.setToolTip("全市场实时扫描强势阶段整理突破潜伏股 (需 df_all 完整)")
        btn_scan.clicked.connect(self.on_scan_consolidation)
        top_layout.addWidget(btn_scan)

        layout.addLayout(top_layout)

        # 2. 分类标签页
        self.tabs = QtWidgets.QTabWidget()

        # 创建各分类表格
        self.tables['all'] = self._create_table()
        self.tables['main'] = self._create_table()
        self.tables['conso'] = self._create_table() # 强势整理
        self.tables['startup'] = self._create_table()
        self.tables['sudden'] = self._create_table()

        self.tabs.addTab(self.tables['all'], "全部 (All)")
        self.tabs.addTab(self.tables['main'], "🔥 主升浪 (Hot)")
        self.tabs.addTab(self.tables['conso'], "🛡️ 强势整理 (Conso)")
        self.tabs.addTab(self.tables['startup'], "🚀 启动蓄势 (Startup)")
        self.tabs.addTab(self.tables['sudden'], "⚡ 突发 (Sudden)")

        layout.addWidget(self.tabs)

        # 3. 底部说明
        self.help_label = QtWidgets.QLabel("双击跳转K线 | 勾选 '跟单' 自动记录到数据库(限5只) | Alt+T 快速唤起")
        layout.addWidget(self.help_label)
        
        # Theme is applied via apply_theme() called in __init__

    def _create_table(self):
        """创建统一格式的信号表格"""
        table = QtWidgets.QTableWidget()
        cols = ["时间", "代码", "名称", "类型", "理由", "评分", "热度", "天数", "Rank", "操作"]
        table.setColumnCount(len(cols))
        table.setHorizontalHeaderLabels(cols)
        
        # [FIX] 更好的列宽适配策略
        header = table.horizontalHeader()
        # 1. 大部分列自动适配内容
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        # 2. 理由/类型 占据剩余空间
        header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Stretch) # 理由列拉伸
        # header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Interactive) # 类型列

        # 定宽列
        table.setColumnWidth(6, 40)  # 热度
        table.setColumnWidth(7, 40)  # 天数
        table.setColumnWidth(8, 45)  # Rank
        
        # [MODIFIED] 单选模式 & 信号连接
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        
        # 允许键盘获得焦点
        table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        
        # 单击联动
        table.cellClicked.connect(self._on_table_clicked)
        # 键盘导航联动
        table.currentCellChanged.connect(self._on_current_cell_changed)
        
        # 启用右键菜单
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(lambda pos, t=table: self._on_table_right_click(t, pos))
        
        # ⭐ 启用列排序功能
        table.setSortingEnabled(True)
        # [NEW] 排序后自动滚动到顶部
        table.horizontalHeader().sortIndicatorChanged.connect(lambda: table.scrollToTop())
        return table

    def _on_table_clicked(self, row, col):
        """单击行联动"""
        self._link_signal(row, self.sender())

    def _on_current_cell_changed(self, current_row, current_col, previous_row, previous_col):
        """键盘导航联动"""
        if current_row >= 0:
            self._link_signal(current_row, self.sender())

    def _on_table_right_click(self, table, pos):
        """[NEW] 策略信号队列右键菜单：支持发送到通达信异动联动等快捷操作"""
        item = table.itemAt(pos)
        if not item:
            return
            
        row = table.row(item)
        code_item = table.item(row, 1)
        if not code_item:
            return
            
        code = code_item.text()
        
        # 尝试提取附加数据
        name_item = table.item(row, 2)
        name = name_item.text() if name_item else ""
        
        menu = QtWidgets.QMenu(self)
        
        # 1. 发送到通达信
        send_action = menu.addAction("📤 发送到通达信")
        send_action.triggered.connect(lambda: self._send_to_tdx(code, name))
        
        # 2. 发送到异动联动
        send_linkage_action = menu.addAction("📤 发送到异动联动")
        send_linkage_action.triggered.connect(lambda: self._send_to_linkage(code))
        
        menu.exec(table.mapToGlobal(pos))
        
    def _send_to_linkage(self, code):
        """调用主窗口的异动联动功能"""
        try:
            if hasattr(self.parent_window, '_on_send_to_signal_linkage'):
                # 尝试获取该股票的完整数据行
                row_data = None
                if hasattr(self.parent_window, 'df_all') and not self.parent_window.df_all.empty and code in self.parent_window.df_all.index:
                    row_data = self.parent_window.df_all.loc[code]
                self.parent_window._on_send_to_signal_linkage(code, row_data)
                logger.info(f"SignalBoxDialog: Called _on_send_to_signal_linkage for {code}")
            else:
                logger.warning("SignalBoxDialog: Main window has no _on_send_to_signal_linkage method.")
        except Exception as e:
            logger.error(f"SignalBoxDialog: Error sending to linkage: {e}")
        
    def _send_to_tdx(self, code, name=""):
        """调用主窗口的 sender 实例发送股票到通达信"""
        try:
            if hasattr(self.parent_window, "sender") and hasattr(self.parent_window.sender, "send"):
                self.parent_window.sender.send(code)
                logger.info(f"SignalBoxDialog: Sent {code} {name} to Tdx Link via sender.send()")
            else:
                logger.warning("SignalBoxDialog: Main window has no sender/send method initialized.")
        except Exception as e:
            logger.error(f"SignalBoxDialog: Error sending to Tdx: {e}")

    def _link_signal(self, row, table):
        """执行联动逻辑"""
        if not table or row < 0: return

        code_item = table.item(row, 1)
        if code_item:
            code = code_item.text()
            name_item = table.item(row, 2)
            name = name_item.text() if name_item else ""

            # 1. 联动主窗口
            self.parent_window.load_stock_by_code(code, name=name)
            # [FIX] Do NOT activate main window, keep focus on this dialog for keyboard nav
            # self.parent_window.showNormal()
            # self.parent_window.activateWindow()
            
            # 2. 标记已读 (Evaluated)
            if self._queue_mgr:
                self._queue_mgr.mark_evaluated(code)
                # [OPTIMIZATION] 不调用 refresh()，而是直接置灰当前行，避免破坏焦点
                self._mark_row_evaluated_ui(table, row)

    def _mark_row_evaluated_ui(self, table, row):
        """原地更新行的样式为已读 (灰色)"""
        try:
            for c in range(table.columnCount()):
                item = table.item(row, c)
                if item:
                    item.setBackground(QColor("#333333")) # 深灰色背景
                    item.setForeground(QColor("#555555")) # 更暗的灰色
                    # font = item.font()
                    # item.setFont(font)
        except Exception:
            pass

    def refresh(self):
        if not self._queue_mgr:
            self.status_label.setText("信号队列服务不可用")
            return

        signals = self._queue_mgr.get_top()
        self.status_label.setText(f"总信号: {len(signals)} 条")

        # ⭐ 暂时禁用排序，加快数据填充
        for t in self.tables.values():
            t.setSortingEnabled(False)

        # 此时可以检查是否需要执行扫描
        # (通常 refresh 只是显示 queue, 扫描是主动触发的)

        # 清空所有表格
        for t in self.tables.values():
            t.setRowCount(0)

        # 分发信号到各 Tab
        for msg in signals:
            # 1. 全部
            self._add_row(self.tables['all'], msg)

            # 2. 主升浪 (热榜)
            if msg.signal_type == 'HOT_WATCH':
                self._add_row(self.tables['main'], msg)

            # 3. 强势整理 (Conso)
            elif msg.signal_type == 'CONSOLIDATION':
                self._add_row(self.tables['conso'], msg)

            # 4. 启动蓄势
            elif msg.signal_type == 'STARTUP':
                self._add_row(self.tables['startup'], msg)

            # 5. 突发 (Sudden / Alert)
            elif msg.signal_type in ['SUDDEN_LAUNCH', 'ALERT']:
                self._add_row(self.tables['sudden'], msg)

            # USER_SELECT 默认只在全部显示，或可视情况加到 main

        # ⭐ 数据填充完成，重新启用排序
        for t in self.tables.values():
            t.setSortingEnabled(True)

    def _add_row(self, table: QtWidgets.QTableWidget, msg):
        """向指定表格添加一行"""
        row_idx = table.rowCount()
        table.insertRow(row_idx)

        # 存储 msg 对象，便于事件处理
        # 注意: 这里的 UserRole 存在 Item 上，可以用于后续获取 full msg, 但目前主要用到 code
        # 简单起见，我们重新构建 Item

        # 时间
        ts_str = msg.timestamp[11:] if len(msg.timestamp) > 10 else msg.timestamp
        table.setItem(row_idx, 0, QtWidgets.QTableWidgetItem(ts_str))

        # 1. 代码
        table.setItem(row_idx, 1, QtWidgets.QTableWidgetItem(msg.code))

        # 2. 名称 (带名称传递逻辑，ItemDataRole 存储 name 用于 retrieve)
        name_item = QtWidgets.QTableWidgetItem(msg.name)
        table.setItem(row_idx, 2, name_item)

        # 3. 类型
        type_item = QtWidgets.QTableWidgetItem(msg.signal_type)
        if msg.signal_type == "HOT_WATCH":
            type_item.setForeground(Qt.GlobalColor.red)
        elif msg.signal_type == "USER_SELECT":
            type_item.setForeground(Qt.GlobalColor.blue)
        elif msg.signal_type == "SUDDEN_LAUNCH":
            type_item.setForeground(Qt.GlobalColor.darkMagenta)
        elif msg.signal_type == "CONSOLIDATION":
            type_item.setForeground(QColor("#00CCFF")) # 天蓝色
        table.setItem(row_idx, 3, type_item)

        # 4. 理由
        table.setItem(row_idx, 4, QtWidgets.QTableWidgetItem(msg.reason))

        # 5. 评分
        score_item = NumericTableWidgetItem(f"{msg.score:.2f}")
        table.setItem(row_idx, 5, score_item)

        # 6. 热度 (count)
        count = getattr(msg, 'count', 1)
        count_item = NumericTableWidgetItem(str(count))
        count_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setItem(row_idx, 6, count_item)
        
        # 7. 连续天数 (consecutive_days)
        consecutive_days = getattr(msg, 'consecutive_days', 1)
        days_item = NumericTableWidgetItem(str(consecutive_days))
        days_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setItem(row_idx, 7, days_item)

        # 8. Rank (当日排名)
        rank_val = getattr(msg, 'rank', 0)
        # 如果 rank 为 0/None，尝试从 df_all 获取实时排名
        if not rank_val and hasattr(self, 'parent_window') and hasattr(self.parent_window, 'df_all'):
             df = self.parent_window.df_all
             code = msg.code[-6:] if len(msg.code) > 6 else msg.code
             if not df.empty and code in df.index:
                 # 从 df_all 获取 rank (通常为 int)
                 rank_val =  int(df.loc[code].get('Rank', 0))
                 # [NEW] 补全并回写数据库
                 if rank_val > 0 and self._queue_mgr:
                     msg.rank = rank_val
                     self._queue_mgr.update_signal_rank(msg.code, msg.signal_type, rank_val)
        
        rank_item = NumericTableWidgetItem(str(rank_val) if rank_val else "-")
        rank_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setItem(row_idx, 8, rank_item)

        # 热度染色逻辑 (基于 self.heat_spin.value())
        # 如果 now - msg.timestamp > heat_period, 则视为冷却 (变灰)
        try:
            heat_min = self.heat_spin.value()
            msg_time = datetime.strptime(msg.timestamp, "%Y-%m-%d %H:%M:%S")
            diff_min = (datetime.now() - msg_time).total_seconds() / 60
            
            is_cool = diff_min > heat_min
            
            if is_cool:
                # 冷却样式: 全行灰色/斜体
                for c in range(9): # Adjusted for new column
                    item = table.item(row_idx, c)
                    if item:
                        item.setForeground(QColor("#777777"))
                        font = item.font()
                        font.setItalic(True)
                        item.setFont(font)
            else:
                # 活跃样式: 计数高亮
                # count_item.setBackground(QColor("#330000")) # 微红背景
                count_item.setForeground(QColor("#FF4444"))
                font = count_item.font()
                font.setBold(True)
                count_item.setFont(font)
                
        except Exception as e:
            pass

        # 9. 操作 (跟单 checkbox)
        follow_widget = QtWidgets.QWidget()
        follow_layout = QtWidgets.QHBoxLayout(follow_widget)
        follow_layout.setContentsMargins(0, 0, 0, 0)
        follow_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        
        follow_cb = QtWidgets.QCheckBox("跟单")
        followed = getattr(msg, 'followed', False)
        follow_cb.setChecked(followed)
        follow_cb.stateChanged.connect(lambda checked, m=msg: self._on_follow_toggled(m, checked))
        follow_layout.addWidget(follow_cb)
        table.setCellWidget(row_idx, 9, follow_widget)
        
        # 10. 已评估标记 (灰化)
        evaluated = getattr(msg, 'evaluated', False)
        if evaluated:
            for c in range(10):  # Updated to 9 columns
                item = table.item(row_idx, c)
                if item: 
                    item.setBackground(QColor("#333333")) # 深灰色背景
                    item.setForeground(QColor("#555555")) # 更暗的灰色
                    font = item.font()
                    font.setItalic(False) # 取消斜体? 或者保持
                    item.setFont(font)

    def on_clean_duplicates(self):
        """清理重复数据"""
        if not self._queue_mgr: return
        reply = QMessageBox.question(self, "清理重复", "确定要清理数据库中的历史重复信号吗？\n(同一天/同代码/同类型只保留最后一条)",
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            deleted = self._queue_mgr.clean_duplicates_in_db()
            QMessageBox.information(self, "完成", f"清理了 {deleted} 条重复记录。")
            self.refresh()

    def _on_table_double_clicked(self, index):
        """双击行跳转 (通用)"""
        # 获取触发信号的表格
        sender_table = self.sender() # QTableWidget
        if not sender_table: return

        row = index.row()
        code_item = sender_table.item(row, 1)
        if code_item:
            code = code_item.text()
            name_item = sender_table.item(row, 2)
            name = name_item.text() if name_item else ""

            self.parent_window.load_stock_by_code(code, name=name)
            self.parent_window.showNormal()
            self.parent_window.activateWindow()

            if self._queue_mgr:
                self._queue_mgr.mark_evaluated(code)
                self.refresh()

    def _on_follow_toggled(self, msg, checked):
        """跟单状态切换"""
        if not checked: return

        if self._queue_mgr:
            active = self._queue_mgr.get_active_follows()
            if len(active) >= self._queue_mgr.FOLLOW_LIMIT and not msg.followed:
                QtWidgets.QMessageBox.warning(self, "限制", f"当前跟单已达上限 ({self._queue_mgr.FOLLOW_LIMIT}只)!")
                self.refresh()
                return

            # 获取当前 close 价格作为默认值
            default_price = 0.0
            if hasattr(self, 'parent_window') and hasattr(self.parent_window, 'df_all'):
                df_all = self.parent_window.df_all
                code = msg.code[-6:] if len(msg.code) > 6 else msg.code
                if not df_all.empty and code in df_all.index:
                    default_price = float(df_all.loc[code].get('trade', 0) or df_all.loc[code].get('close', 0))
            
            price, ok = QtWidgets.QInputDialog.getDouble(self, "跟单确认",
                                                       f"确认跟踪 {msg.name}({msg.code})?\n输入当前价格:",
                                                       value=default_price, decimals=2)
            if ok:
                # 默认止损 -3%
                default_stop_loss = price * 0.97
                stop_loss, ok2 = QtWidgets.QInputDialog.getDouble(self, "设置止损",
                                                                "输入止损价格 (默认-3%):",
                                                                value=default_stop_loss, decimals=2)
                if ok2:
                    self._queue_mgr.add_follow(msg, price, stop_loss)
                    self.refresh()
            else:
                self.refresh()

    def on_scan_consolidation(self):
        """执行强势整理全市场扫描"""
        if not hasattr(self.parent_window, 'df_all') or self.parent_window.df_all.empty:
            _ = QtWidgets.QMessageBox.warning(self, "扫描提示", "当前市场数据(df_all)为空，无法进行扫描。\n请确保已开启'实时数据'接收全场快照。")
            return

        if not hasattr(self.parent_window, 'consolidation_strat'):
            _ = QtWidgets.QMessageBox.warning(self, "扫描提示", "策略引擎未就绪。")
            return

        # 禁用按钮防止重复点击
        btn = self.sender()
        if btn and isinstance(btn, QtWidgets.QPushButton): 
            btn.setEnabled(False)
            
        self.status_label.setText("正在执行全市场扫描 (强势整理)...")
        QtWidgets.QApplication.processEvents()

        try:
            # 执行扫描 (默认 parallel=True)
            resample = getattr(self.parent_window, 'resample', 'd')
            
            # 从 MainWindow 获取 df_all
            df_all = self.parent_window.df_all
            
            results = self.parent_window.consolidation_strat.execute_scan(
                df_all, 
                resample=resample,
                parallel=True
            )

            # 将结果推送到信号 queue
            if results:
                # 直接使用全局导入的 SignalMessage
                for item in results:
                    msg = SignalMessage(
                        priority=30, # 扫描出的信号优先级稍低于实时监控
                        timestamp=item['timestamp'],
                        code=item['code'],
                        name=item['name'],
                        signal_type='CONSOLIDATION',
                        source='SCANNER', # 新的来源标识
                        reason=item['reason'],
                        score=item['score']
                    )
                    if self._queue_mgr:
                        self._queue_mgr.push(msg)

                _ = QtWidgets.QMessageBox.information(self, "扫描完成", 
                    f"扫描完毕，共发现 {len(results)} 个潜在信号。\n已同步至'强势整理'标签页。")
            else:
                _ = QtWidgets.QMessageBox.information(self, "扫描完成", "全市场扫描完毕，未发现符合特征的股票。")
            
            self.refresh()
            # 切换到 conso 标签页 (索引 2)
            self.tabs.setCurrentIndex(2)
            
        except Exception as e:
            logger.error(f"Scan execution error: {e}")
            _ = QtWidgets.QMessageBox.critical(self, "扫描失败", f"扫描过程中发生错误: {e}")
        finally:
            if btn and isinstance(btn, QtWidgets.QPushButton): 
                btn.setEnabled(True)
            if self._queue_mgr:
                self.status_label.setText(f"总信号: {len(self._queue_mgr.get_top())} 条")

    def on_heat_period_changed(self, val):
        self.refresh()

    def closeEvent(self, event):
        """窗口关闭时保存位置"""
        try:
            self.save_window_position_qt_visual(self, "signal_box_dialog")
        except Exception as e:
            print(f"Failed to save signal box position: {e}")
        event.accept()


class ScrollableMsgBox(QtWidgets.QDialog, WindowMixin):

    """可滚动的详细信息弹窗，用于显示高密度决策日志"""
    def __init__(self, title, content, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(500, 400)
        self.resize(600, 500)

        # WindowMixin requirement
        self.scale_factor = get_windows_dpi_scale_factor()
        self.is_briefing = "综合简报" in title or "实战简报" in title or "briefing" in title.lower()
        self.is_backtest = "回测" in title or "re-entry" in title.lower()

        # 默认从 parent 读取持久化状态，若无 parent 则 fallback
        self.theme_color = getattr(parent, '_backtest_theme_color', 'silver')
        self.stay_on_top = getattr(parent, '_backtest_stay_on_top', False)

        if self.is_briefing:
            try:
                self.load_window_position_qt(self, "comprehensive_briefing_dialog")
            except Exception as e:
                print(f"Failed to load comprehensive briefing position: {e}")

        layout = QtWidgets.QVBoxLayout(self)

        # 滚动区域
        self.scroll_area = QtWidgets.QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)

        content_widget = QtWidgets.QWidget()
        content_layout = QtWidgets.QVBoxLayout(content_widget)

        self.label = QtWidgets.QLabel()
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.RichText)  # [FIX] 修改为 RichText 以正确渲染 HTML 信号透视信息
        self.label.setOpenExternalLinks(True)
        self.label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | 
            Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.label.setAlignment(Qt.AlignmentFlag.AlignTop)
        content_layout.addWidget(self.label)
        self.scroll_area.setWidget(content_widget)

        layout.addWidget(self.scroll_area)
        
        # 补全别名引用，防止外部更新 content_label 时 AttributeError
        self.content_label = self.label

        # 缓存内容并初始渲染
        self.raw_content = content
        self.refresh_display()

        # 按钮控制栏
        btn_box = QtWidgets.QHBoxLayout()
        
        # 1. 置顶复选框
        self.pin_cb = QtWidgets.QCheckBox("置顶")
        self.pin_cb.setChecked(self.stay_on_top)
        self.pin_cb.toggled.connect(self.on_pin_toggled)
        btn_box.addWidget(self.pin_cb)
        
        # 2. 配色选择框 (仅限回测报告弹窗)
        if self.is_backtest:
            btn_box.addWidget(QtWidgets.QLabel(" 配色:"))
            self.theme_combo = QtWidgets.QComboBox()
            self.theme_combo.addItems(["柔和银灰", "科技淡绿", "护眼浅黄", "高对比白"])
            
            self.theme_map = {
                "柔和银灰": "silver",
                "科技淡绿": "green",
                "护眼浅黄": "yellow",
                "高对比白": "white"
            }
            self.theme_map_reverse = {v: k for k, v in self.theme_map.items()}
            
            combo_text = self.theme_map_reverse.get(self.theme_color, "柔和银灰")
            self.theme_combo.setCurrentText(combo_text)
            self.theme_combo.currentTextChanged.connect(self.on_theme_changed)
            btn_box.addWidget(self.theme_combo)

            # 📌 手动导出按钮
            import re
            m = re.search(r'-\s*(.*?)\s*\(([0-9]{6})\)', title)
            if m:
                self.backtest_name = m.group(1).strip()
                self.backtest_code = m.group(2).strip()
            else:
                self.backtest_name = ""
                self.backtest_code = ""

            self.export_btn = QtWidgets.QPushButton("📌 导出至操作指南")
            self.export_btn.setToolTip("手动将当前个股的回测战术计划保存至每日操作指南中")
            self.export_btn.clicked.connect(self.on_export_clicked)
            btn_box.addWidget(self.export_btn)
        
        btn_box.addStretch()
        close_btn = QtWidgets.QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btn_box.addWidget(close_btn)
        layout.addLayout(btn_box)

        # 初始应用置顶状态
        if self.stay_on_top:
            self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)

    def on_pin_toggled(self, checked):
        """动态切换窗口是否置顶，并立即同步至持久化配置 (无缝 0 闪屏 0 重建句柄)"""
        self.stay_on_top = checked
        try:
            from ats.ui.styles import set_seamless_stay_on_top
            set_seamless_stay_on_top(self, checked)
        except Exception:
            flags = self.windowFlags()
            if checked:
                self.setWindowFlags(flags | Qt.WindowType.WindowStaysOnTopHint)
            else:
                self.setWindowFlags(flags & ~Qt.WindowType.WindowStaysOnTopHint)
            self.show()

        # 同步回主窗口成员变量并保存
        if self.parent():
            self.parent()._backtest_stay_on_top = checked
            if hasattr(self.parent(), '_save_visualizer_config'):
                self.parent()._save_visualizer_config()


    def on_theme_changed(self, text):
        """动态切换配色，并立即重绘和持久化"""
        theme_key = self.theme_map.get(text, "silver")
        self.theme_color = theme_key
        self.refresh_display()

        # 同步回主窗口成员变量并保存
        if self.parent():
            self.parent()._backtest_theme_color = theme_key
            if hasattr(self.parent(), '_save_visualizer_config'):
                self.parent()._save_visualizer_config()

    def on_export_clicked(self):
        """手动将回测的战术决策计划写入 premarket_diagnose.json"""
        if not hasattr(self, 'backtest_code') or not self.backtest_code:
            import re
            m = re.search(r'-\s*(.*?)\s*\(([0-9]{6})\)', self.windowTitle())
            if m:
                self.backtest_name = m.group(1).strip()
                self.backtest_code = m.group(2).strip()
                
        parent = self.parent()
        if not self.backtest_code:
            if parent and hasattr(parent, 'show_status_message'):
                parent.show_status_message("❌ 导出失败: 未能从标题解析出有效的个股代码", 4000)
            return
            
        resample = "d"
        if parent:
            if hasattr(parent, 'resample') and parent.resample:
                resample = parent.resample
            elif hasattr(parent, '_resample') and parent._resample:
                resample = parent._resample
                
        try:
            from scratch.test_reentry_backtest import run_backtest_and_get_report
            self.export_btn.setEnabled(False)
            self.export_btn.setText("正在导出...")
            
            def _execute_export():
                try:
                    run_backtest_and_get_report(
                        code=self.backtest_code,
                        name=self.backtest_name,
                        only_report=True,
                        resample=resample,
                        force_save=True
                    )
                    if parent and hasattr(parent, 'show_status_message'):
                        parent.show_status_message(f"📡 [手动导出] 成功将 {self.backtest_name} ({self.backtest_code}) 战术计划写入每日指南！", 4000)
                    self.export_btn.setText("已成功导出 ✔")
                    QtCore.QTimer.singleShot(3000, lambda: self.export_btn.setText("📌 导出至操作指南"))
                except Exception as e:
                    self.export_btn.setText("❌ 导出失败")
                    QtCore.QTimer.singleShot(3000, lambda: self.export_btn.setText("📌 导出至操作指南"))
                    if parent and hasattr(parent, 'show_status_message'):
                        parent.show_status_message(f"❌ 导出失败: {e}", 5000)
                finally:
                    self.export_btn.setEnabled(True)
                    
            QtCore.QTimer.singleShot(100, _execute_export)
        except Exception as e:
            self.export_btn.setText("❌ 加载模块失败")
            QtCore.QTimer.singleShot(3000, lambda: self.export_btn.setText("📌 导出至操作指南"))
            if parent and hasattr(parent, 'show_status_message'):
                parent.show_status_message(f"❌ 导出失败: {e}", 5000)

    def refresh_display(self):
        """根据当前配色渲染富文本内容"""
        if not self.is_backtest:
            self.label.setText(self.raw_content)
            return

        hex_colors = {
            "silver": "#B8B8B8",  # 柔和银灰
            "green": "#8CD867",   # 护眼淡绿
            "yellow": "#F5E6C8",  # 温暖浅黄
            "white": "#E0E0E0"    # 高对比白
        }
        color = hex_colors.get(self.theme_color, "#B8B8B8")
        
        # 将原始报告包裹在 pre 标签内，应用自适应折行 and 选定前景色
        formatted = f"<pre style='font-family: Consolas, \"Microsoft YaHei UI\", monospace; color: {color}; line-height: 1.4; font-size: 14px; white-space: pre-wrap; word-wrap: break-word;'>{self.raw_content}</pre>"
        self.label.setText(formatted)

    def update_content(self, title, content):
        """[UX] 更新窗口标题和内容并重新触发置底滚动以复用窗口"""
        self.setWindowTitle(title)
        self.raw_content = content
        self.refresh_display()
        
        # 📌 复用窗口时同步更新解析的代码和名称
        if self.is_backtest:
            import re
            m = re.search(r'-\s*(.*?)\s*\(([0-9]{6})\)', title)
            if m:
                self.backtest_name = m.group(1).strip()
                self.backtest_code = m.group(2).strip()
            else:
                self.backtest_name = ""
                self.backtest_code = ""

        if self.is_backtest:
            QtCore.QTimer.singleShot(100, lambda: self.scroll_area.verticalScrollBar().setValue(self.scroll_area.verticalScrollBar().maximum()))

    def closeEvent(self, event):
        """关闭时自动持久化综合简报的位置与大小"""
        if getattr(self, 'is_briefing', False):
            try:
                self.save_window_position_qt_visual(self, "comprehensive_briefing_dialog")
            except Exception as e:
                print(f"Failed to save comprehensive briefing position: {e}")
        event.accept()


class MarqueeLabel(QLabel):
    """
    跑马灯滚动 QLabel 控件，防止超长状态栏文本撑开/放宽窗口。
    当文本像素宽度大于控件本身的实际宽度时，自动循环横向滚动显示。
    """
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._text = text
        self._offset = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_marquee)
        self.timer.start(50)  # 50ms 流畅定时滚动
        
        # 尺寸限制：允许被无限缩水压缩，永远不要撑爆 layout 宽度
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(50)
        
    def sizeHint(self):
        if not self._text:
            return QtCore.QSize(100, 20)
        fm = self.fontMetrics()
        text_width = fm.horizontalAdvance(self._text)
        return QtCore.QSize(text_width + 15, 20)

    def minimumSizeHint(self):
        return QtCore.QSize(50, 20)
        
    def setText(self, text):
        self._text = text
        self._offset = 0
        self.updateGeometry()  # 核心：通知 Qt 重新计算布局尺寸以获取足够宽度
        self.update()
        
    def text(self):
        return self._text
        
    def clear(self):
        self._text = ""
        self._offset = 0
        self.updateGeometry()  # 核心：通知 Qt 重新计算布局尺寸
        self.update()
        
    def update_marquee(self):
        if not self.isVisible() or not self._text:
            return
            
        fm = self.fontMetrics()
        text_width = fm.horizontalAdvance(self._text)
        widget_width = self.width()
        
        if text_width > widget_width:
            self._offset -= 1
            if abs(self._offset) > text_width + 40:
                self._offset = widget_width
            self.update()
        else:
            if self._offset != 0:
                self._offset = 0
                self.update()

    def paintEvent(self, event):
        if not self._text:
            super().paintEvent(event)
            return
            
        painter = QPainter(self)
        painter.setFont(self.font())
        
        # 提取当前 QLabel 样式表或 QPalette 文本前景色
        color = self.palette().color(QtGui.QPalette.ColorRole.WindowText)
        painter.setPen(color)
        
        fm = self.fontMetrics()
        text_width = fm.horizontalAdvance(self._text)
        widget_width = self.width()
        
        # 垂直居中
        y_pos = (self.height() + fm.ascent() - fm.descent()) // 2
        
        if text_width > widget_width:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setClipRect(self.rect())
            painter.drawText(self._offset, y_pos, self._text)
        else:
            # 居中对齐绘制
            x_pos = (widget_width - text_width) // 2
            painter.drawText(x_pos, y_pos, self._text)
            
        painter.end()


class GlobalInputFilter(QtCore.QObject):
    """
    捕捉全窗口鼠标侧键和键盘按键 (App-wide)
    默认在应用程序内任何窗口都有效
    """
    def __init__(self, main_window):
        super().__init__(main_window)
        self.main_window = main_window
        # 注册终端信号处理（Ctrl+C 或 kill）
        signal.signal(signal.SIGINT, self._handle_exit)
        signal.signal(signal.SIGTERM, self._handle_exit)

    def _handle_exit(self, signum, frame):
        logger.info(f"⚡ Received signal {signum}, exiting...")
        QtWidgets.QApplication.quit()
        sys.exit(0)

    def eventFilter(self, obj, event):
        # 检查主窗口是否还存在
        if not hasattr(self, 'main_window') or sip.isdeleted(self.main_window):
            return False

        # ⚡ [PERF 核心优化]: 高频 MouseMove 事件绝不进入 Python 逻辑，以 O(1) 立即放行，杜绝全系统鼠标移动时的 GIL 争抢与迟滞
        if event.type() == QtCore.QEvent.Type.MouseMove:
            return False

        # App-wide 模式: 不检查窗口激活状态，只要应用程序有焦点即可
        # 注意: Qt 不支持真正的系统级快捷键，这是应用程序级别的最大范围

        # 鼠标按键
        if event.type() in (QtCore.QEvent.Type.MouseButtonPress, 
                            QtCore.QEvent.Type.MouseButtonRelease,
                            QtCore.QEvent.Type.MouseButtonDblClick):
            if event.button() in (Qt.MouseButton.XButton1, Qt.MouseButton.XButton2):
                # 仅在按下时触发切换
                if event.type() == QtCore.QEvent.Type.MouseButtonPress:
                    if event.button() == Qt.MouseButton.XButton1:  # 侧键后退 -> 上一个周期
                        self.main_window.switch_resample_prev()
                    elif event.button() == Qt.MouseButton.XButton2:  # 侧键前进 -> 下一个周期
                        self.main_window.switch_resample_next()
                return True # 彻底拦截，防止 pyqtgraph 看到这些侧键导致 KeyError

        # 键盘按键
        elif event.type() == QtCore.QEvent.Type.KeyPress:
            # ⭐ 安全防护：仅当主窗口是当前激活窗口时，才拦截处理其定义的全局快捷键
            # 否则会干扰其他独立窗口（如 TradingGUI、SignalBox）的正常输入
            # 特例：若当前活动窗口是综合简报窗口，需允许拦截以响应空格键关闭
            active_win = QtWidgets.QApplication.activeWindow()
            is_briefing_active = False
            if hasattr(self.main_window, '_briefing_dlg') and self.main_window._briefing_dlg is not None:
                try:
                    if self.main_window._briefing_dlg.isVisible() and self.main_window._briefing_dlg == active_win:
                        is_briefing_active = True
                except RuntimeError:
                    pass

            if not self.main_window.isActiveWindow() and not is_briefing_active:
                return False

            # ⭐ 关键防护：如果当前焦点在文本输入控件中（如板块过滤框、代码搜索框、各类文本编辑框等），
            # 必须放行所有键盘事件（左右方向键光标移动、空格、字符输入、退格删除等），严禁全局快捷键抢占！
            focus_widget = QtWidgets.QApplication.focusWidget()
            if focus_widget:
                if isinstance(focus_widget, (
                    QtWidgets.QLineEdit,
                    QtWidgets.QTextEdit,
                    QtWidgets.QPlainTextEdit,
                    QtWidgets.QAbstractSpinBox,
                    QtWidgets.QComboBox,
                )):
                    return False
                if hasattr(self.main_window, 'cat_filter_input') and (
                    focus_widget == self.main_window.cat_filter_input or 
                    focus_widget == self.main_window.cat_filter_input.lineEdit()
                ):
                    return False
                if hasattr(self.main_window, 'code_search_input') and focus_widget == self.main_window.code_search_input:
                    return False

            # ⭐ 避开组合键(Alt/Ctrl)，交给 QShortcut 或系统处理，防止重复响应
            modifiers = event.modifiers()
            if modifiers & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.ControlModifier):
                return False
                
            key = event.key()
            # --- 通达信模式: 上下键缩放，左右键移动十字光标 ---
            if key == Qt.Key.Key_Up:
                # 1.1: 如果左侧列表或过滤器树有焦点，交给控件处理翻页
                if self.main_window.stock_table.hasFocus() or \
                   (hasattr(self.main_window, 'filter_tree') and self.main_window.filter_tree.hasFocus()):
                    return False
                # 1.2: 如果鼠标明确在分时图内部，切换至上一只股票；否则默认进入通达信 K 线缩放模式 (无论鼠标在何处均可缩放)
                if self.main_window.is_mouse_in_tick_plot():
                    self.main_window.switch_stock_prev()
                    return True
                else:
                    self.main_window.zoom_kline(in_=True)
                    return True
            elif key == Qt.Key.Key_Down:
                if self.main_window.stock_table.hasFocus() or \
                   (hasattr(self.main_window, 'filter_tree') and self.main_window.filter_tree.hasFocus()):
                    return False
                if self.main_window.is_mouse_in_tick_plot():
                    self.main_window.switch_stock_next()
                    return True
                else:
                    self.main_window.zoom_kline(in_=False)
                    return True
            elif key == Qt.Key.Key_Left:
                # 1.2: 根据当前鼠标所在位置，决定是移动 K 线光标还是分时图光标
                if self.main_window.is_mouse_in_tick_plot():
                    self.main_window.move_tick_crosshair(-1)
                else:
                    self.main_window.move_crosshair(-1)
                return True
            elif key == Qt.Key.Key_Right:
                if self.main_window.is_mouse_in_tick_plot():
                    self.main_window.move_tick_crosshair(1)
                else:
                    self.main_window.move_crosshair(1)
                return True
            
            # --- 原有快捷键 ---
            # elif key == Qt.Key.Key_1:
            #     self.main_window.on_resample_changed('d')
            #     return True
            # elif key == Qt.Key.Key_2:
            #     self.main_window.on_resample_changed('3d')
            #     return True
            # elif key == Qt.Key.Key_3:
            #     self.main_window.on_resample_changed('w')
            #     return True
            # elif key == Qt.Key.Key_4:
            #     self.main_window.on_resample_changed('m')
            #     return True
            elif key == Qt.Key.Key_Space:
                self.main_window.show_comprehensive_briefing()
                return True
            elif key == Qt.Key.Key_F:
                if self.main_window.current_code:
                    self.main_window.sender.send(self.main_window.current_code)
                return True
            elif key == Qt.Key.Key_R:
                self.main_window._reset_kline_view()
                self.main_window._reset_tick_view() # ⭐ [NEW] R 键联动重置分时图
                return True
            elif key == Qt.Key.Key_S:
                self.main_window.show_supervision_details()
                return True
            elif key == Qt.Key.Key_T:
                # 切换模拟显示
                btn = next((a for a in self.main_window.toolbar.actions() if a.text() == "模拟信号"), None)
                if btn:
                    btn.trigger()
                return True

        return super().eventFilter(obj, event)

class RealtimeWorker(QObject):
    data_updated = pyqtSignal(object, object, object)  # code, tick_df, today_bar

    def __init__(self, mutex, interval_ms=3000, sina=None):
        super().__init__()
        self._mutex = mutex
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._poll)
        self._code = None
        self._running = False
        self._sina = sina if sina else sina_data.Sina(readonly=True)

    def start(self, code):
        self._code = code
        self._running = True
        self._timer.start()

    def stop(self):
        self._timer.stop()
        self._running = False
        self._code = None

    def _poll(self):
        if not self._running or not self._code:
            return
        try:
            with timed_ctx("_sina.get_real_time_tick", warn_ms=800):
                tick_df = self._sina.get_real_time_tick(self._code, enrich_data=True)
            with timed_ctx("_sina.get_real_time_tick_to_daily_bar", warn_ms=800):
                today_bar = tick_to_daily_bar(tick_df)
            if today_bar.empty:
                return
            self.data_updated.emit(self._code, tick_df, today_bar)
        except Exception as e:
            print(f"[RealtimeWorker] {e}")


class SliceCalendarPopup(QFrame):
    """
    历史切片日历下拉窗口 (独立浮窗模式，避免常驻占用工具栏空间)
    """
    date_selected = pyqtSignal(str)  # 选定历史日期信号 'YYYY-MM-DD'
    reset_requested = pyqtSignal()   # 恢复全量最新信号

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setStyleSheet("""
            SliceCalendarPopup {
                background-color: #1a1a22;
                border: 1.5px solid #00ffcc;
                border-radius: 6px;
                padding: 4px;
            }
            QLabel {
                color: #00ffcc;
                font-weight: bold;
                font-size: 8.5pt;
            }
            QPushButton {
                background-color: #2e2e36;
                color: #ffffaa;
                border: 1px solid #44444f;
                border-radius: 3px;
                padding: 2px 5px;
                font-size: 8pt;
            }
            QPushButton:hover {
                background-color: #3e3e4a;
                border-color: #00ffcc;
                color: #ffffff;
            }
            QCalendarWidget {
                background-color: #1a1a22;
                color: #ffffff;
            }
            QCalendarWidget QWidget#qt_calendar_navigationbar {
                background-color: #24242e;
                border-bottom: 1px solid #3e3e4a;
            }
            QCalendarWidget QToolButton {
                color: #00ffcc;
                background-color: transparent;
                font-weight: bold;
                border: none;
                border-radius: 3px;
                padding: 3px;
                font-size: 9pt;
            }
            QCalendarWidget QToolButton:hover {
                background-color: #383846;
                color: #ffffff;
            }
            QCalendarWidget QMenu {
                background-color: #24242e;
                color: #ffffff;
                border: 1px solid #44444f;
            }
            QCalendarWidget QMenu::item:selected {
                background-color: #008877;
                color: #ffffff;
            }
            QCalendarWidget QSpinBox {
                background-color: #1e1e24;
                color: #ffffff;
                border: 1px solid #44444f;
            }
            QCalendarWidget QTableView {
                background-color: #1a1a22;
                alternate-background-color: #20202a;
                selection-background-color: #008877;
                selection-color: #ffffff;
                gridline-color: #2c2c38;
            }
            QCalendarWidget QAbstractItemView:enabled {
                background-color: #1a1a22;
                color: #ffffff;
                selection-background-color: #008877;
                selection-color: #ffffff;
            }
            QCalendarWidget QAbstractItemView:disabled {
                color: #555555;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # 1. 顶部状态与快速恢复
        header_layout = QHBoxLayout()
        self.lbl_title = QLabel("📅 历史切片日历 (点击即切片)")
        self.lbl_title.setStyleSheet("color: #00ffcc; font-weight: bold; font-size: 8.5pt;")
        header_layout.addWidget(self.lbl_title)
        header_layout.addStretch()

        btn_today = QPushButton("恢复最新")
        btn_today.setStyleSheet("background-color: #2e2e36; color: #00ff88; border: 1px solid #44444f; border-radius: 3px; padding: 2px 6px; font-size: 8pt;")
        btn_today.clicked.connect(self._on_reset_clicked)
        header_layout.addWidget(btn_today)
        layout.addLayout(header_layout)

        # 2. 日历主体控件
        self.calendar = QCalendarWidget()
        # 彻底隐藏不必要的垂直周序号列 (36, 37...)，根治左侧白色色块与空间浪费
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        self.calendar.setGridVisible(True)

        # 设置暗黑调色板，彻底根除 Windows 原生浅色表头/白色方块
        pal = QPalette()
        pal.setColor(QPalette.ColorRole.Window, QColor("#1a1a22"))
        pal.setColor(QPalette.ColorRole.WindowText, QColor("#e0e0e0"))
        pal.setColor(QPalette.ColorRole.Base, QColor("#1a1a22"))
        pal.setColor(QPalette.ColorRole.AlternateBase, QColor("#20202a"))
        pal.setColor(QPalette.ColorRole.Text, QColor("#ffffff"))
        pal.setColor(QPalette.ColorRole.Button, QColor("#24242e"))
        pal.setColor(QPalette.ColorRole.ButtonText, QColor("#00ffcc"))
        pal.setColor(QPalette.ColorRole.Highlight, QColor("#008877"))
        pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
        pal.setColor(QPalette.ColorRole.Light, QColor("#2e2e3a"))
        pal.setColor(QPalette.ColorRole.Midlight, QColor("#282834"))
        pal.setColor(QPalette.ColorRole.Dark, QColor("#14141a"))
        self.calendar.setPalette(pal)

        self._apply_dark_palette_to_children()

        # 工作日表头与文字：高对比清爽冰青蓝
        fmt_weekday = QTextCharFormat()
        fmt_weekday.setForeground(QColor("#a0e6ff"))
        for day in [Qt.DayOfWeek.Monday, Qt.DayOfWeek.Tuesday, Qt.DayOfWeek.Wednesday, Qt.DayOfWeek.Thursday, Qt.DayOfWeek.Friday]:
            self.calendar.setWeekdayTextFormat(day, fmt_weekday)

        # 周末表头与文字：柔和醒目珊瑚红
        fmt_weekend = QTextCharFormat()
        fmt_weekend.setForeground(QColor("#ff7777"))
        self.calendar.setWeekdayTextFormat(Qt.DayOfWeek.Saturday, fmt_weekend)
        self.calendar.setWeekdayTextFormat(Qt.DayOfWeek.Sunday, fmt_weekend)

        self.calendar.clicked.connect(self._on_calendar_clicked)
        layout.addWidget(self.calendar)

        # 3. 底部快捷按钮行 (最近交易日快捷切片)
        self.quick_widget = QWidget()
        self.quick_layout = QHBoxLayout(self.quick_widget)
        self.quick_layout.setContentsMargins(0, 0, 0, 0)
        self.quick_layout.setSpacing(4)
        layout.addWidget(self.quick_widget)

    def _apply_dark_palette_to_children(self):
        """递归确保内部 QTableView 和 QHeaderView 继承暗黑调色板"""
        pal = self.calendar.palette()
        for tv in self.calendar.findChildren(QTableView):
            tv.setPalette(pal)
            if tv.horizontalHeader():
                tv.horizontalHeader().setPalette(pal)

    def _on_calendar_clicked(self, qdate: QDate):
        date_str = qdate.toString("yyyy-MM-dd")
        self.date_selected.emit(date_str)
        self.close()

    def _on_reset_clicked(self):
        self.reset_requested.emit()
        self.close()

    def show_under(self, anchor_widget, current_date_str: str, recent_dates: list = None):
        """在指定锚点控件正下方弹出日历下拉窗口，并动态填充快捷节点，支持屏幕边缘碰撞保护"""
        self._apply_dark_palette_to_children()
        if current_date_str:
            qdate = QDate.fromString(current_date_str, "yyyy-MM-dd")
            if qdate.isValid():
                self.calendar.setSelectedDate(qdate)
        
        # 刷新底部快捷按钮
        while self.quick_layout.count() > 0:
            item = self.quick_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if recent_dates:
            lbl_quick = QLabel("快捷:")
            lbl_quick.setStyleSheet("color: #888888; font-size: 8pt;")
            self.quick_layout.addWidget(lbl_quick)
            # 取最近 4 个历史日
            for i, d in enumerate(recent_dates[:4]):
                btn = QPushButton(f"T-{i+1} {d[-5:]}")
                btn.setToolTip(f"快速切片至 {d}")
                btn.setStyleSheet("background-color: #2e2e36; color: #ffffaa; border: 1px solid #44444f; border-radius: 3px; padding: 2px 4px; font-size: 7.5pt;")
                btn.clicked.connect(lambda checked, dt=d: self._on_quick_date_clicked(dt))
                self.quick_layout.addWidget(btn)
            self.quick_layout.addStretch()

        # 计算屏幕全局位置 (边缘碰撞保护：若靠屏幕右边缘则向左对齐，防止溢出屏幕)
        self.adjustSize()
        popup_width = max(self.width(), 310)
        global_pos = anchor_widget.mapToGlobal(QPoint(0, anchor_widget.height() + 2))
        screen = anchor_widget.screen() or QApplication.primaryScreen()
        if screen:
            screen_geo = screen.availableGeometry()
            if global_pos.x() + popup_width > screen_geo.right():
                target_x = anchor_widget.mapToGlobal(QPoint(anchor_widget.width() - popup_width, anchor_widget.height() + 2)).x()
                global_pos.setX(max(screen_geo.left() + 10, target_x))
        self.move(global_pos)
        self.show()

    def _on_quick_date_clicked(self, date_str):
        self.date_selected.emit(date_str)
        self.close()


class SliceFloatingBar(QFrame):
    """
    悬浮在 K 线图右上角的数据切片工具条，支持自动隐藏与下拉日历
    """
    def __init__(self, parent_kline_widget, main_window):
        super().__init__(parent_kline_widget)
        self.kline_widget = parent_kline_widget
        self.main_window = main_window
        self.setObjectName("SliceFloatingBar")
        
        # 内部水平紧凑布局
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(4)
        
        # 1. 启停切片复选框
        self.cb_slice_enable = QCheckBox("")
        self.cb_slice_enable.setToolTip("开启/关闭历史数据切片回溯 (截止选定日期，重算并展示当时通道与支撑位)")
        self.cb_slice_enable.setStyleSheet("QCheckBox { color: #00ffcc; font-size: 8.5pt; font-weight: bold; } QCheckBox::indicator { width: 12px; height: 12px; }")
        self.cb_slice_enable.toggled.connect(self.main_window._on_history_slice_toggled)
        layout.addWidget(self.cb_slice_enable)
        
        # 2. 📅 下拉日历按钮 (放置在左右箭头之前，避免干扰左右箭头的连续步退/步进点击)
        self.btn_slice_calendar = QPushButton("📅")
        self.btn_slice_calendar.setToolTip("点击打开历史切片日历下拉窗口 (选择任意历史日期或快捷日期)")
        self.btn_slice_calendar.setFixedHeight(20)
        self.btn_slice_calendar.setStyleSheet("QPushButton { background-color: #2e2e36; color: #ffffaa; border: 1px solid #44444f; border-radius: 3px; font-size: 8pt; padding: 1px 4px; } QPushButton:hover { background-color: #3e3e4a; border-color: #00ffcc; color: #ffffff; }")
        self.btn_slice_calendar.clicked.connect(self.main_window._show_slice_calendar_popup)
        layout.addWidget(self.btn_slice_calendar)

        # 3. ◀ 步退按钮
        self.btn_slice_prev = QPushButton("◀")
        self.btn_slice_prev.setToolTip("回退到上一个交易日 (快捷倒带)")
        self.btn_slice_prev.setFixedSize(16, 20)
        self.btn_slice_prev.setStyleSheet("QPushButton { background-color: #2e2e36; color: #ffffff; border: 1px solid #44444f; border-radius: 3px; font-size: 8pt; padding: 0px; } QPushButton:hover { background-color: #3e3e4a; border-color: #00ffcc; }")
        self.btn_slice_prev.clicked.connect(self.main_window._on_slice_prev_clicked)
        layout.addWidget(self.btn_slice_prev)
        
        # 4. ▶ 步进按钮
        self.btn_slice_next = QPushButton("▶")
        self.btn_slice_next.setToolTip("前进到下一个交易日 (快捷快进)")
        self.btn_slice_next.setFixedSize(16, 20)
        self.btn_slice_next.setStyleSheet("QPushButton { background-color: #2e2e36; color: #ffffff; border: 1px solid #44444f; border-radius: 3px; font-size: 8pt; padding: 0px; } QPushButton:hover { background-color: #3e3e4a; border-color: #00ffcc; }")
        self.btn_slice_next.clicked.connect(self.main_window._on_slice_next_clicked)
        layout.addWidget(self.btn_slice_next)
        
        # 5. 最新按钮
        self.btn_slice_reset = QPushButton("最新")
        self.btn_slice_reset.setToolTip("恢复全量实时最新数据 (一键清除切片)")
        self.btn_slice_reset.setFixedSize(30, 20)
        self.btn_slice_reset.setStyleSheet("QPushButton { background-color: #2e2e36; color: #00ff88; border: 1px solid #44444f; border-radius: 3px; font-size: 8pt; padding: 0px; } QPushButton:hover { background-color: #3e3e4a; border-color: #00ff88; }")
        self.btn_slice_reset.clicked.connect(self.main_window._on_slice_reset_clicked)
        layout.addWidget(self.btn_slice_reset)
        
        self.adjustSize()
        
        # 自动隐藏/半透明定时器
        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self._on_auto_hide_timeout)

        # 初始半透明状态
        self._update_style(is_sliced=False, is_hovered=False)

    def _update_style(self, is_sliced: bool, is_hovered: bool):
        opacity = 1.0 if is_hovered else (0.85 if is_sliced else 0.35)
        border_color = "#ff5555" if is_sliced else ("#00ffcc" if is_hovered else "#44444f")
        bg_color = "rgba(45, 20, 20, 230)" if is_sliced else "rgba(26, 26, 32, 210)"
        self.setStyleSheet(f"""
            QFrame#SliceFloatingBar {{
                background-color: {bg_color};
                border: 1px solid {border_color};
                border-radius: 4px;
            }}
        """)
        effect = QGraphicsOpacityEffect(self)
        effect.setOpacity(opacity)
        self.setGraphicsEffect(effect)

    def enterEvent(self, event):
        self.hide_timer.stop()
        is_sliced = self.cb_slice_enable.isChecked()
        self._update_style(is_sliced=is_sliced, is_hovered=True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hide_timer.start(1200)  # 离开 1.2 秒后平滑半透明淡出
        super().leaveEvent(event)

    def _on_auto_hide_timeout(self):
        is_sliced = self.cb_slice_enable.isChecked()
        self._update_style(is_sliced=is_sliced, is_hovered=False)

    def showEvent(self, event):
        super().showEvent(event)
        self.reposition()

    def reposition(self):
        """重新计算右上角位置 (悬浮在 K 线图内部右上角)"""
        if self.kline_widget:
            self.adjustSize()
            x = self.kline_widget.width() - self.width() - 15
            y = 10
            self.move(max(10, x), y)
            self.raise_()


class KLineDetailWindow(QtWidgets.QFrame):
    """
    K 线十字光标/鼠标 hover 的独立悬浮详情窗口，支持手动拖拽、复用和位置持久化。
    """
    def __init__(self, parent=None):
        # 兼容单元测试与非纯原生对象：仅当 parent 为已完成底层初始化的有效 QWidget 时作为 Qt 父窗口传入
        valid_parent = None
        if parent is not None and isinstance(parent, QtWidgets.QWidget):
            try:
                parent.windowFlags()
                valid_parent = parent
            except Exception:
                valid_parent = None
        super().__init__(parent=valid_parent)
        self.main_window = parent
        self.auto_close_disabled = False
        self.is_custom_positioned = False
        self.is_hovered = False
        self.hover_activation_delay = 1000
        
        # [NEW] 窗口大小调节与持久化状态
        self.is_resizing = False
        self.resize_edge = None
        self.resize_start_pos = None
        self.resize_start_geometry = None
        self.is_custom_sized = False
        self.custom_width = 240
        self.custom_height = 280
        
        # 窗口属性：工具窗口（不占任务栏）、无边框
        # 设为 Tool 窗口并归属主窗口，操作系统确保其仅在主程序激活时浮动在主图上方，绝不跨屏幕置顶干扰其他应用（如通达信）
        self.setWindowFlags(
            Qt.WindowType.Tool | 
            Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setObjectName("DetailContainer")
        
        # 内部布局
        self.main_layout = QtWidgets.QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)
        
        # 顶部拖拽把手栏 (平时隐藏，hover或锁定时显示)
        self.handle_bar = QtWidgets.QFrame(self)
        self.handle_bar.setFixedHeight(18)
        self.handle_bar.setObjectName("HandleBar")
        self.handle_layout = QtWidgets.QHBoxLayout(self.handle_bar)
        self.handle_layout.setContentsMargins(6, 0, 6, 0)
        
        self.handle_label = QtWidgets.QLabel("⠿ 拖动位置/边缘调大小", self.handle_bar)
        self.handle_label.setStyleSheet("color: #00f0ff; font-family: monospace; font-size: 10px; font-weight: bold; border: none; background: transparent;")
        self.handle_layout.addWidget(self.handle_label)
        self.handle_bar.setVisible(False)
        
        self.main_layout.addWidget(self.handle_bar)
        
        # 内容区域
        self.content_frame = QtWidgets.QFrame(self)
        self.content_frame.setObjectName("ContentFrame")
        self.content_layout = QtWidgets.QVBoxLayout(self.content_frame)
        self.content_layout.setContentsMargins(8, 8, 8, 8)
        
        # 富文本标签展示详情
        self.label = QtWidgets.QLabel(self.content_frame)
        self.label.setTextFormat(Qt.TextFormat.RichText)
        self.label.setObjectName("ContentLabel")
        self.label.setStyleSheet("font-family: monospace; font-size: 12px; line-height: 1.3;")
        self.label.setWordWrap(True)  # 开启自动换行，结合 HTML style 控制特定部分不换行
        self.label.setMinimumWidth(180)  # 限制最小宽度，防止文字过窄导致高度无限拉长
        self.label.setMaximumWidth(280)  # 默认最大宽度，自定义拉伸时随窗口同步放宽
        self.content_layout.addWidget(self.label)
        
        self.main_layout.addWidget(self.content_frame)
        
        # 应用样式表
        self._update_stylesheets()
        
        self.drag_position = None
        self.is_dragging = False
        
        # 开启鼠标悬停跟踪并安装子部件事件过滤，确保边缘拉伸无死角
        self.setMouseTracking(True)
        self.content_frame.setMouseTracking(True)
        self.label.setMouseTracking(True)
        self.content_frame.installEventFilter(self)
        self.label.installEventFilter(self)
        
        # 1秒静止悬停定时器
        self.hover_timer = QtCore.QTimer(self)
        self.hover_timer.setSingleShot(True)
        self.hover_timer.timeout.connect(self._on_hover_timeout)
        
        # 6秒无操作自动隐藏定时器
        self.auto_hide_timer = QtCore.QTimer(self)
        self.auto_hide_timer.setSingleShot(True)
        self.auto_hide_timer.setInterval(6000)
        self.auto_hide_timer.timeout.connect(self._on_auto_hide_timeout)
        
        # 放宽尺寸限制，允许用户在 200~800 宽、150~800 高之间自由拖拽拉伸
        self.setMinimumWidth(200)
        self.setMinimumHeight(150)
        self.setMaximumWidth(800)
        self.setMaximumHeight(800)

    def _update_stylesheets(self):
        if self.is_hovered or self.auto_close_disabled:
            # 鼠标悬停或锁定状态：高反差显示边框和把手背景
            self.setStyleSheet("""
                QFrame#DetailContainer {
                    background: transparent;
                    border: none;
                }
                QFrame#HandleBar {
                    background-color: rgba(0, 240, 255, 35);
                    border-bottom: 1px solid rgba(0, 240, 255, 100);
                    border-top-left-radius: 3px;
                    border-top-right-radius: 3px;
                }
                QLabel#ContentLabel {
                    color: #FFFFFF;
                    border: none;
                    background-color: transparent;
                }
            """)
        else:
            # 平时状态：完全没有边框，背景透明，由 paintEvent 自行绘制半透明黑
            self.setStyleSheet("""
                QFrame#DetailContainer {
                    background: transparent;
                    border: none;
                }
                QFrame#HandleBar {
                    background: transparent;
                    border: none;
                }
                QLabel#ContentLabel {
                    color: #FFFFFF;
                    border: none;
                    background-color: transparent;
                }
            """)

    def set_persisted_size(self, w: int, h: int):
        """恢复持久化保存的窗口大小"""
        w = max(200, min(int(w), 800))
        h = max(150, min(int(h), 800))
        self.custom_width = w
        self.custom_height = h
        self.is_custom_sized = True
        self.resize(w, h)
        if hasattr(self, 'label'):
            self.label.setMaximumWidth(max(180, w - 24))

    def reset_to_default_size(self):
        """重置窗口大小为默认自适应紧凑尺寸"""
        self.is_custom_sized = False
        self.custom_width = 240
        self.custom_height = 280
        if hasattr(self, 'label'):
            self.label.setMaximumWidth(280)
        self.adjustSize()
        if self.main_window:
            try:
                import json, os
                scale = self.main_window._get_dpi_scale_factor()
                cfg_path = self.main_window._get_config_file_path(None, scale)
                if os.path.exists(cfg_path):
                    with open(cfg_path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    if "kline_detail_window" in data:
                        data["kline_detail_window"]["custom_sized"] = False
                        with open(cfg_path + '.tmp', 'w', encoding='utf-8') as f:
                            json.dump(data, f, ensure_ascii=False, indent=4)
                        os.replace(cfg_path + '.tmp', cfg_path)
            except Exception as e:
                logger.error(f"Failed to reset detail window size in config: {e}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 联动更新 label 最大宽度，使富文本与理由文字自动依据新宽度自适应换行折行
        if hasattr(self, 'label'):
            self.label.setMaximumWidth(max(180, self.width() - 24))

    def _detect_resize_edge(self, pos):
        """检测光标是否落在窗口右下角或边缘拉伸区域 (仅在悬停或锁定调整模式下生效)"""
        if not (self.is_hovered or self.auto_close_disabled):
            return None
        r = self.rect()
        x = pos.x()
        y = pos.y()
        edge_margin = 8
        corner_margin = 16

        in_corner = (x >= r.width() - corner_margin and x <= r.width() and
                     y >= r.height() - corner_margin and y <= r.height())
        in_right = (x >= r.width() - edge_margin and x <= r.width())
        in_bottom = (y >= r.height() - edge_margin and y <= r.height())

        if in_corner:
            return 'bottom_right'
        elif in_right:
            return 'right'
        elif in_bottom:
            return 'bottom'
        return None

    def _update_cursor_for_pos(self, pos):
        """根据光标所在物理区域动态切换光标手势"""
        if not (self.is_hovered or self.auto_close_disabled):
            self.unsetCursor()
            return
        edge = self._detect_resize_edge(pos)
        if edge == 'bottom_right':
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edge == 'right':
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edge == 'bottom':
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        elif self.is_hovered:
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.unsetCursor()

    def eventFilter(self, obj, event):
        """过滤子部件事件，避免子部件吞噬边缘拉伸的光标变形与点击事件"""
        if obj in (getattr(self, 'content_frame', None), getattr(self, 'label', None)):
            ev_type = event.type()
            if ev_type == QtCore.QEvent.Type.MouseMove:
                if not self.is_resizing and not self.is_dragging:
                    pos = self.mapFromGlobal(event.globalPosition().toPoint())
                    self._update_cursor_for_pos(pos)
            elif ev_type == QtCore.QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                pos = self.mapFromGlobal(event.globalPosition().toPoint())
                edge = self._detect_resize_edge(pos)
                if edge:
                    self.is_resizing = True
                    self.resize_edge = edge
                    self.resize_start_pos = event.globalPosition().toPoint()
                    self.resize_start_geometry = self.geometry()
                    try:
                        self.grabMouse()
                    except Exception:
                        pass
                    return True
        return super().eventFilter(obj, event)

    def paintEvent(self, event):
        """重写绘图事件以正确绘制半透明背景、边框及右下角拉伸把手图案"""
        from PyQt6.QtGui import QPainter, QBrush, QColor, QPen
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        if self.is_hovered or self.auto_close_disabled:
            # 鼠标悬停或锁定状态：高反差显示暗黑蓝背景 (#111224, 235) 和亮青边框 (#00f0ff)
            painter.setBrush(QBrush(QColor(17, 18, 36, 235)))
            painter.setPen(QPen(QColor("#00f0ff"), 1))
        else:
            # 平时状态：采用跟原TextItem一样的 rgba(0, 0, 0, 180) 半透明黑，无边框
            painter.setBrush(QBrush(QColor(0, 0, 0, 180)))
            painter.setPen(Qt.PenStyle.NoPen)
            
        # 绘制圆角矩形
        rect = self.rect().adjusted(0, 0, -1, -1)
        painter.drawRoundedRect(rect, 4, 4)

        # 悬停或锁定模式下，在右下角绘制精致的拉伸斜纹把手 (Resize Grip)
        if self.is_hovered or self.auto_close_disabled:
            grip_color = QColor(0, 240, 255, 180) if self.is_hovered else QColor(0, 240, 255, 100)
            painter.setPen(QPen(grip_color, 1.5))
            w = self.width()
            h = self.height()
            for offset in [4, 8, 12]:
                painter.drawLine(w - offset, h - 2, w - 2, h - offset)

    def lock_and_disable_auto_close(self):
        """双击 K 线触发：锁定详情窗口，关闭自动关闭，以便自由拖动调整位置与大小"""
        self.auto_close_disabled = True
        self.is_custom_positioned = True
        self.auto_hide_timer.stop()
        self.is_hovered = False
        # 顶部锁定信息自动隐藏，平时保持紧凑纯净，鼠标移入浮窗时才显现
        self.handle_bar.setVisible(False)
        self.handle_label.setText("⠿ [已锁定] 拖动位置/边缘调大小 | 右键恢复")
        self.unsetCursor()
        self._update_stylesheets()
        if not self.is_custom_sized:
            self.adjustSize()

    def reset_to_auto_follow(self):
        """右键触发：重置为自动跟随光标模式，恢复自动关闭"""
        self.auto_close_disabled = False
        self.is_custom_positioned = False
        self.is_hovered = False
        self.handle_bar.setVisible(False)
        self.handle_label.setText("⠿ 拖动位置/边缘调大小")
        self.unsetCursor()
        self._update_stylesheets()
        if not self.is_custom_sized:
            self.adjustSize()
        
        # 联动主窗口：若鼠标在视口内则恢复跟随，否则按通达信规则自动隐藏
        if self.main_window:
            is_in_viewport = False
            if hasattr(self.main_window, '_is_cursor_in_kline_viewport'):
                try:
                    is_in_viewport = self.main_window._is_cursor_in_kline_viewport()
                except Exception:
                    is_in_viewport = False
            
            idx = self.main_window.__dict__.get('current_crosshair_idx', -1)
            if is_in_viewport and idx >= 0:
                self.main_window._show_kline_detail_window(idx)
                self.auto_hide_timer.start(6000)
            else:
                self.hide()
                if hasattr(self.main_window, '_hide_crosshair'):
                    self.main_window._hide_crosshair()

    def _on_hover_timeout(self):
        """在窗口悬停达到延时后，才触发显示拖动调整框与拉伸把手"""
        self.is_hovered = True
        self.handle_bar.setVisible(True)
        if self.auto_close_disabled:
            self.handle_label.setText("⠿ [已锁定] 拖动位置/边缘调大小 | 右键恢复")
        else:
            self.handle_label.setText("⠿ 拖动位置/边缘调大小")
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self._update_stylesheets()
        if not self.is_custom_sized:
            self.adjustSize()

    def _on_auto_hide_timeout(self):
        """6秒无操作超时，自动隐藏详情窗口 (锁定模式下绝不自动隐藏)"""
        if not self.auto_close_disabled and not self.is_hovered and not self.is_dragging and not self.is_resizing:
            self.hide()

    def setVisible(self, visible):
        super().setVisible(visible)
        if visible:
            # 锁定模式下关闭自动隐藏；普通跟随模式下开启 6 秒倒计时
            if not self.auto_close_disabled:
                self.auto_hide_timer.start(6000)
            else:
                self.auto_hide_timer.stop()
        else:
            self.auto_hide_timer.stop()

    def moveEvent(self, event):
        super().moveEvent(event)
        # 非锁定/非悬停/非拖拽/非拉伸状态下跟随光标移动时重置 6 秒自动隐藏
        if self.isVisible() and not self.auto_close_disabled and not self.is_hovered and not self.is_dragging and not self.is_resizing:
            self.auto_hide_timer.start(6000)

    def enterEvent(self, event):
        # 无论是否锁定模式：移入时均不直接显示把手，启动延时定时器，在窗口静止悬停后才触发显示拖动调整框
        if not self.is_hovered:
            self.hover_timer.start(self.hover_activation_delay)
        self.auto_hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hover_timer.stop()
        # 核心防护：拖拽或拉伸中绝不打断
        if self.is_dragging or self.is_resizing:
            super().leaveEvent(event)
            return

        # 鼠标离开浮窗，拖动调整框立即自动隐藏
        self.is_hovered = False
        self.handle_bar.setVisible(False)
        self.unsetCursor()
        self._update_stylesheets()
        if not self.is_custom_sized:
            self.adjustSize()

        if self.auto_close_disabled:
            # 锁定模式下浮窗本身绝不隐藏！继续常驻在屏幕上
            super().leaveEvent(event)
            return

        if self.isVisible():
            self.auto_hide_timer.start(6000)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            # 1. 优先检测是否命中拉伸边缘 (右边缘/下边缘/右下角)
            edge = self._detect_resize_edge(event.pos())
            if edge:
                self.is_resizing = True
                self.resize_edge = edge
                self.resize_start_pos = event.globalPosition().toPoint()
                self.resize_start_geometry = self.geometry()
                try:
                    self.grabMouse() # 捕获全局鼠标，杜绝甩动丢事件
                except Exception:
                    pass
                event.accept()
                return

            # 2. 只要点击在把手栏区域、或者处于锁定模式、或者处于 hover 状态，均立即可拖动位置
            click_in_handle = self.handle_bar.isVisible() and self.handle_bar.geometry().contains(event.pos())
            can_drag = click_in_handle or self.auto_close_disabled or self.is_hovered
            if can_drag:
                self.is_dragging = True
                self.drag_position = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                try:
                    self.grabMouse() # 捕获全局鼠标，杜绝甩动丢事件
                except Exception:
                    pass
                event.accept()
                return
        elif event.button() == Qt.MouseButton.RightButton:
            # 右键点击：立即重置为自动跟随光标模式，恢复自动关闭
            self.reset_to_auto_follow()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        # 1. 正在拉伸尺寸，平滑更新窗口高宽
        if self.is_resizing and (event.buttons() & Qt.MouseButton.LeftButton):
            if self.resize_start_pos and self.resize_start_geometry:
                delta = event.globalPosition().toPoint() - self.resize_start_pos
                start_geo = self.resize_start_geometry
                new_w = start_geo.width()
                new_h = start_geo.height()
                if self.resize_edge in ('right', 'bottom_right'):
                    new_w = max(200, min(start_geo.width() + delta.x(), 800))
                if self.resize_edge in ('bottom', 'bottom_right'):
                    new_h = max(150, min(start_geo.height() + delta.y(), 800))
                self.resize(new_w, new_h)
                self.custom_width = new_w
                self.custom_height = new_h
                self.is_custom_sized = True
                if hasattr(self, 'label'):
                    self.label.setMaximumWidth(max(180, new_w - 24))
                self.update()
            event.accept()
            return

        # 2. 如果正在拖拽位置，平滑更新窗口位置
        if self.is_dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            if self.drag_position:
                self.move(event.globalPosition().toPoint() - self.drag_position)
            event.accept()
            return

        # 3. 悬停/锁定状态下微移检测拉伸边缘光标变形
        if self.is_hovered or self.auto_close_disabled:
            self._update_cursor_for_pos(event.pos())

        # 未悬停前鼠标在浮窗微移，重置悬停定时器（必须静止悬停后才显示把手）
        if not self.is_hovered:
            self.hover_timer.start(self.hover_activation_delay)
            if self.auto_close_disabled:
                event.accept()
                return
            else:
                self.auto_hide_timer.start(6000)
                if self.main_window and hasattr(self.main_window, 'kline_plot'):
                    try:
                        global_pos = event.globalPosition().toPoint()
                        local_pos = self.main_window.kline_plot.mapFromGlobal(global_pos)
                        scene_pos = self.main_window.kline_plot.mapToScene(local_pos)
                        if self.main_window.kline_plot.rect().contains(local_pos):
                            self.main_window._on_kline_mouse_moved(scene_pos)
                    except Exception:
                        pass
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        # 1. 完成拉伸调节并自动持久化大小
        if event.button() == Qt.MouseButton.LeftButton and self.is_resizing:
            self.is_resizing = False
            self.resize_edge = None
            try:
                self.releaseMouse()
            except Exception:
                pass
            self.is_custom_sized = True
            self.custom_width = self.width()
            self.custom_height = self.height()
            if self.main_window:
                self.main_window.save_detail_window_position()
            self.unsetCursor()
            event.accept()
            return

        # 2. 完成位置拖动并自动持久化位置
        if event.button() == Qt.MouseButton.LeftButton and self.is_dragging:
            self.is_dragging = False
            try:
                self.releaseMouse()
            except Exception:
                pass
            self.is_custom_positioned = True
            if self.main_window:
                self.main_window.save_detail_window_position()
            
            # 拖动移动完成后自动隐藏拖动调整框
            self.is_hovered = False
            self.handle_bar.setVisible(False)
            self.unsetCursor()
            self._update_stylesheets()
            if not self.is_custom_sized:
                self.adjustSize()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        """右键快捷菜单：提供重置为自动跟随光标模式、重置大小选项"""
        menu = QtWidgets.QMenu(self)
        action_reset = menu.addAction("🔄 重置为自动跟随光标模式 (恢复自动关闭)")
        action_reset.triggered.connect(self.reset_to_auto_follow)
        if self.is_custom_sized:
            action_reset_size = menu.addAction("📐 重置窗口大小为默认自适应")
            action_reset_size.triggered.connect(self.reset_to_default_size)
        if not self.auto_close_disabled:
            action_lock = menu.addAction("📌 锁定当前位置 (关闭自动关闭)")
            action_lock.triggered.connect(self.lock_and_disable_auto_close)
        else:
            action_unlock = menu.addAction("🔓 解除锁定 (恢复自动关闭)")
            action_unlock.triggered.connect(self.reset_to_auto_follow)
        menu.exec(event.globalPos())
        event.accept()


class MainWindow(QMainWindow, WindowMixin):
    _chart_analysis_ready = pyqtSignal(object)

    def __init__(self, stop_flag=None, log_level=None, debug_realtime=False, command_conn=None):
        super().__init__()
        # 初始化语音线程
        self.voice_thread = VoiceThread(self)
        self.voice_thread.start()
        self.last_voice_ts = "" # 记录最后一次播报的信号时间
        self._voice_paused = False # [NEW] 独立的语音暂停标志
        self.verbose_log_enabled = False # [NEW] 控制台详细日志开关
        self.sina = sina_data.Sina(readonly=True) # [NEW] Centralized Sina instance for the main process
        
        # 🚀 [NEW] Centralized Thread Pool for Visualizer background tasks
        self.executor = ThreadPoolExecutor(max_workers=cct.livestrategy_max_workers)
        logger.info(f"[Visualizer] Shared ThreadPoolExecutor initialized with {cct.livestrategy_max_workers} workers.")
        
        # [FIX] 内部实时进程专用的停止标志，避免污染全局 stop_flag
        self.rt_worker_stop_flag = mp.Value('b', True)
        
        # 统一快捷键注册
        self._init_global_shortcuts()

        # 1. 窗口基本设置
        self.setWindowTitle("PyQuant Stock Visualizer (Qt6 + PyQtGraph)")
        
        # 信号上下文 (用于 K线图标注和详情弹窗)
        self.active_signal_context = None
        # -------------------------
        # SBC 多窗口管理容器
        # -------------------------
        self._sbc_windows = {}  # win -> {"code":..., "extra_lines":..., "timer":..., "thread":...}

        # === Qt 版 BooleanVar 包装器，用于兼容 StockSender ===
        class QtBoolVar:
            """模拟 tk.BooleanVar 接口，用于 Qt 环境"""
            def __init__(self, value=False):
                self._value = value
            def get(self):
                return self._value
            def set(self, value):
                self._value = bool(value)
        
        # === TDX / THS 独立联动开关 ===
        self.tdx_var = QtBoolVar(True)  # 默认开启
        self.ths_var = QtBoolVar(True)  # 默认开启
        self.dfcf_var = QtBoolVar(False)  # 东方财富默认关闭
        
        # 使用独立开关初始化 StockSender
        self.sender = StockSender(self.tdx_var, self.ths_var, self.dfcf_var, callback=None)
        self.command_conn = command_conn    # ⭐ 使用 Pipe 代替 Queue，避免 GIL 崩溃
        # WindowMixin 要求: scale_factor
        self._debug_realtime = debug_realtime   # 临时调试用
        self.scale_factor = get_windows_dpi_scale_factor()
        self.hdf5_mutex = QMutex()
        self.stop_flag = stop_flag
        self.log_level = log_level
        self.resample = 'd'
        self.qt_theme = 'dark'  # 默认使用黑色主题
        self.active_time_linkage = {}  # 🚀 [NEW] 存储外部 IPC 联动的时间标记数据 {"code":..., "timestamp":..., "label":..., "price":...}
        self.custom_bg_app = None    # 用户自定义界面背景色
        self.custom_bg_chart = None  # 用户自定义图表背景色
        self.show_bollinger = True
        # === 回测报告窗口默认配置 ===
        self._backtest_theme_color = "silver"
        self._backtest_stay_on_top = False
        self.tdx_enabled = True  # 保留兼容，同步到 tdx_var
        self.ths_enabled = True  # THS 开关状态
        self.show_td_sequential = True  # 神奇九转默认开启
        self.tk_linkage_auto_display = True # [NEW] 联动自动显示开关 (用户需求：停止接收tk的联动不自动显示的功能)
        self.realtime = True  # 默认开启
        self.render_mode_atomic = True # [NEW] 渲染模式：True 为标准原子模式（等数据），False 为极速性能模式 (GhostBar)
        # 缓存 df_all
        self.df_cache = pd.DataFrame()
        self.day_df = pd.DataFrame()
        self.tick_df = pd.DataFrame()
        self.garbage_threads = []         # ⭐ 线程回收站：防止 QThread 被提前 GC 导致崩溃 (1.6)
        # self.realtime_worker = None
        self.last_initialized_trade_day = None  # 记录最后一次初始化的交易日
        self._closing = False
        self.current_day_df_code = None  # ⭐ 追踪当前 day_df 实际对应哪个股票 (1.5)
        self.expected_sync_version = -1  # ⭐ 初始化同步版本 (1.4)
        self._table_item_map = {}        # ⭐ 初始化表映射 (1.4)
        self.follow_marker_items = []    # ⭐ [NEW] 跟单信号标记容器
        self._sbc_test_windows = []      # ⭐ [NEW] SBC 测试窗口引用容器

        self.realtime_queue = Queue()
        self.realtime_task_queue = Queue() # ⭐ 新增：任务队列 (1.3)
        self.realtime_process = None
        self._tick_cache = {}  # ⭐ 新增：实时数据缓存 (code -> {tick_df, today_bar, ts}) (1.3)
        self._signal_dedup_cache = {} # 信号去重缓存

        # --- ⚡ [NEW] 缠论分析状态与渲染对象 ---
        self.show_chan = True
        self.show_auto_channel = True
        self.show_fib = True  # ⭐ [NEW] 默认开启黄金分割 (Fibonacci) 动态支撑阻力坐标系
        self.fib_lines = []   # 存储 InfiniteLine 列表 (对象池复用)
        self.fib_labels = []  # 存储 TextItem 列表 (保留兼容)
        self.fib_labels_data = []  # 存储 (txt_item, price_val) 列表 (保留兼容)
        self._fib_last_range = None  # 黄金分割脏检查缓存 (min_p, max_p, len)
        self._fib_visible = False   # 黄金分割当前显示状态
        self._fib_font = QFont("Consolas", 8, QFont.Weight.Bold)
        self.chan_bi_pen = pg.mkPen(color='#00FFFF', width=1.5)  # 青色分笔
        # self.chan_bi_curve = pg.PlotDataItem(pen=self.chan_bi_pen, connect='finite', zValue=80)
        # self.kline_plot.addItem(self.chan_bi_curve)

        # ⚡ [OPTIMIZATION] Signal calculation caches for extreme performance
        self._strategy_cache = {} # code -> (input_key, signals)
        self._sbc_cache = {}      # code -> (input_key, signals)
        self._chart_value_cache = {}
        self._sbc_future = None
        self._sbc_inflight_key = None
        self._sbc_pending_request = None
        self._chart_analysis_ready.connect(self._on_chart_analysis_ready, Qt.ConnectionType.QueuedConnection)
        self._pending_chart_render = None
        self._chart_render_timer = QTimer(self)
        self._chart_render_timer.setSingleShot(True)
        self._chart_render_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._chart_render_timer.timeout.connect(self._flush_chart_render)
        
        # 加载形态检测配置
        self.pattern_config = self._load_pattern_config()

        # ⚡ [NEW] 表格更新节流器
        self._table_refresh_timer = QTimer(self)
        self._table_refresh_timer.setSingleShot(True)
        self._table_refresh_timer.timeout.connect(self._flush_table_updates)
        self._pending_changed_codes = set()
        self._filter_refresh_timer = QTimer(self)
        self._filter_refresh_timer.setSingleShot(True)
        self._filter_refresh_timer.timeout.connect(self._flush_filter_refresh)
        self._filter_query_timer = QTimer(self)
        self._filter_query_timer.setSingleShot(True)
        self._filter_query_timer.timeout.connect(self._flush_filter_query)

        # ⚡ [NEW] 列宽变动防抖定时器，用于异步持久化列宽配置
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._save_visualizer_config)
        self._last_table_update_time = 0
        self._table_update_interval = 1.5  # 秒；使用 monotonic 避免系统时间调整影响节流

        # ⚡ [NEW] 用户交互锁定计时：记录用户最后一次操作界面的时间
        # 用于播报反馈同步时判断是否强行滚动 (避免“拉回”效应)
        self._last_ui_interaction_time = 0
        
        # ⚡ [NEW] IPC Signal Debouncing Buffer
        self._ipc_signal_buffer = []
        self._ipc_signal_timer = QTimer(self)
        self._ipc_signal_timer.setSingleShot(True)
        self._ipc_signal_timer.timeout.connect(self._flush_ipc_signals)

        # ⚡ [NEW] IPC Code Debouncing (防止 Monitor 快速翻页拉死 Visualizer)
        self._ipc_code_debounce_ms = 50       # [NEW] 联动代码切股防抖 (毫秒)，原 100
        self._ipc_signal_debounce_ms = 200    # [NEW] 信号批量处理防抖 (毫秒)
        self._pending_ipc_code = None
        self._ipc_code_debounce_timer = QTimer(self)
        self._ipc_code_debounce_timer.setSingleShot(True)
        self._ipc_code_debounce_timer.timeout.connect(self._flush_ipc_code_load)
        
        # ⚡ [NEW] Resample切换防抖 (防止快速点击 Resample 按钮导致渲染队列堆积)
        self._resample_debounce_timer = QTimer(self)
        self._resample_debounce_timer.setSingleShot(True)
        self._resample_debounce_timer.timeout.connect(self._on_resample_debounce_timeout)
        self._pending_resample_key = None

        # ⭐ [FIX] 线程持有引用，确保 closeEvent 可停
        self.loader: Optional[DataLoaderThread] = None
        self.command_listener_thread: Optional[CommandListenerThread] = None
        self.garbage_threads: List[DataLoaderThread] = []  # 垃圾回收站,存放待清理的线程

        # ⚡ [NEW] DataLoaderThread 防抖计时器 (解决快速预览卡顿)
        self._data_load_debounce_ms = 50 
        self._data_load_timer = QTimer(self)

        # 🚀 [NEW] 焦点感知追踪 (用于 DNA 审计等)
        self._last_focused_view = None
        QApplication.instance().focusChanged.connect(self._on_focus_changed)
        self._data_load_timer.setSingleShot(True)
        self._data_load_timer.timeout.connect(self._execute_delayed_load)
        self._pending_load_params = None

        # 定时检查队列 - 使用配置的数据更新频率
        refresh_interval_ms = int(cct.CFG.duration_sleep_time * 1000)  # 秒转毫秒
        self.refresh_interval_ms = max(refresh_interval_ms, 30000)  # 最小 2 秒，避免过于频繁
        # ⚡ 修正：GUI 轮询队列的频率应保持高频 (如 1s)，
        # 而抓取频率 (duration_sleep_time) 由后台进程控制。
        self.realtime_timer = QTimer()
        self.realtime_timer.timeout.connect(self._poll_realtime_queue)
        self.realtime_timer.start(1000)  # 1秒轮询一次，保证响应速度
        
        # # ⚡ [NEW] 盘后策略自动分析定时器 (16:00 触发)
        # self.backtest_timer = QTimer(self)
        # self.backtest_timer.timeout.connect(self._check_and_run_backtest_analysis)
        # self.backtest_timer.start(60000) # 每分钟检查一次
        # self._last_backtest_date = None

        logger.debug(f"[Visualizer] Realtime UI poll timer started at 1000ms")
        logger.debug(f"[Visualizer] Realtime timer interval: {refresh_interval_ms}ms (from CFG.duration_sleep_time={cct.CFG.duration_sleep_time}s)")

        # ⭐ 新增：指令 Pipe 轮询 (处理来自 MonitorTK 的直连指令)
        if hasattr(self, 'command_conn') and self.command_conn:
            logger.debug(f"[Visualizer] Command Pipe connection detected.")
            self.command_timer = QTimer()
            self.command_timer.timeout.connect(self._poll_command_queue)
            self.command_timer.start(200)  # 200ms 轮询一次，保证响应速度
        else:
            logger.warning("[Visualizer] No command Pipe detected! Sync from MonitorTK may fail.")

        # 🎤 [NEW] 语音反馈监听定时器：实现声画同步定位
        self.voice_feedback_timer = QTimer()
        self.voice_feedback_timer.timeout.connect(self._poll_voice_feedback)
        self.voice_feedback_timer.start(200) # [REFINED] 提高频率至 200ms，确保同步丝滑

        # ⚡ [NEW] Lifecycle check (Self-terminate if parent signals exit)
        self.lifecycle_timer = QTimer(self)
        self.lifecycle_timer.timeout.connect(self._check_lifecycle)
        self.lifecycle_timer.start(2000) # 每 2s 检查一次生命周期标志
        self.day_df = pd.DataFrame()
        self.daily_df_raw = pd.DataFrame() # [NEW] 专门存储原始日线(Daily)数据供 SBC 核心分析使用，不受 Resample 影响
        self.df_all = pd.DataFrame()
        self._render_seq = 0 # [NEW] 渲染任务序列号，用于在耗时阶段检测并中断过时的渲染任务

        # ---- resample state ----
        self.resample_keys = ['d','2d', '3d', 'w', 'm', '45d','3M']

        if self.resample in self.resample_keys:
            self.current_resample_idx = self.resample_keys.index(self.resample)
        else:
            self.current_resample_idx = 0
            self.resample = self.resample_keys[0]

        self.select_resample = None
        # ⭐ 先初始化策略相关属性，再创建工具栏，防止 AttributeError
        # Initialize Logger with default path to ensure consistency with main program
        self.logger = TradingLogger()
        from intraday_decision_engine import IntradayDecisionEngine
        from StrongPullbackMA5Strategy import StrongPullbackMA5Strategy
        from strong_consolidation_strategy import StrongConsolidationStrategy
        from strategy_controller import StrategyController

        self.decision_engine = IntradayDecisionEngine() # ⭐ 内部决策引擎
        self.pullback_strat = StrongPullbackMA5Strategy(min_score=60) # ⭐ 强力回撤策略
        self.consolidation_strat = StrongConsolidationStrategy()     # ⭐ 强势整理策略
        self.strategy_controller = StrategyController(self) # ⭐ 新增：统一策略控制器
        
        # ⚡ [NEW] SBC Strategy Components (Structural Breakout Champion)
        self.sbc_tracker = IntradayEmotionTracker()
        self.sbc_baseline_loader = DailyEmotionBaseline()

        # 策略模拟开关
        self.show_strategy_simulation = True
        
        # 自动历史回测开关，默认不选中
        self.auto_run_backtest = False
        
        # ⭐ 性能优化缓存
        self._hist_df_cache = pd.DataFrame()
        self._hist_df_last_load = 0  # 上次加载时间
        self._cache_code_info = {}   # 标题信息缓存
        self._last_stock_switch_time = 0
        self._last_rendered_code = ""
        self._last_rendered_resample = ""
        
        # ⚡ [OPTIMIZATION] 信号历史缓存：锁定当前股票的预过滤信号列表
        self._current_stock_signals = []
        self._last_signals_stock_code = ""
        self._cached_date_map = {}
        
        # ⚡ [OPTIMIZATION] 图表渲染节流控制器
        # code -> last_render_timestamp
        self._last_kline_render_time = {}
        # 实时数据更新时的最小渲染间隔 (秒)
        self._render_throttle_interval = 0.1 

        # --- 1. 创建工具栏 ---
        self._init_toolbar()
        self._init_resample_toolbar()
        self._init_theme_selector()
        self._init_tdx()
        self._init_real_time()
        self._init_layout_menu()  # ⭐ 新增：布局预设菜单
        self._init_theme_menu()   # ⭐ 新增：主题背景菜单
        self._init_voice_toolbar() # ⭐ 新增：语音控制栏
        self._init_strategy_analysis_menu() # ⭐ 新增：策略分析菜单


        # ⭐ 数据同步序列号 (用于防重发、防漏发、防乱序)
        self.expected_sync_version = -1

        # ⭐ 新增：图表交互状态
        self.tick_prices = np.array([])
        self.tick_avg_prices = np.array([])
        self.tick_times = []
        self.current_kline_signals = []
        self.current_tick_crosshair_idx = -1
        self.mouse_last_pos = QPointF(0, 0)
        self.mouse_last_scene = None # ⭐ 记录鼠标最后所在的场景 ('kline' or 'tick') (1.1/1.2)

        self.current_code = None
        self.df_all = pd.DataFrame()  # Store real-time data from MonitorTK
        self.code_name_map = {}
        self.code_info_map = {}   # ⭐ 新增
        self.current_crosshair_idx = -1  # ⭐ 新增：通达信模式焦点索引

        # 主布局
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Create a horizontal splitter for the main layout
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(self.main_splitter)

        # --- 决策面板 (第 7 阶段) ---
        self.decision_panel = QFrame()
        self.decision_panel.setFixedHeight(40)  # 恢复为固定高度40，只有一行
        self.decision_panel.setObjectName("DecisionPanel")
        self.decision_panel.setStyleSheet("""
            #DecisionPanel {
                background-color: transparent;
                border-top: 1px solid #b3d7ff;
            }
            QLabel {
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 10pt;
            }
            QComboBox {
                background-color: #2a2a2a;
                color: #00FF00;
                border: 1px solid #444;
                border-radius: 3px;
                padding: 2px 5px;
                min-width: 100px;
            }
            QComboBox::drop-down {
                border: none;
            }
            QComboBox QAbstractItemView {
                background-color: #2a2a2a;
                color: #00FF00;
                selection-background-color: #444;
            }
        """)
        self.decision_layout = QHBoxLayout(self.decision_panel)
        self.decision_layout.setContentsMargins(15, 0, 15, 0)  # 恢复边距

        # --- 策略选择器 (Phase 25) ---
        from PyQt6.QtWidgets import QComboBox
        self.strategy_combo = QComboBox()
        self.strategy_combo.addItems([
            "📊 回调MA5",
            "🎯 决策引擎",
            "🛡️ 全策略(含监理)",
        ])
        self.strategy_combo.setCurrentIndex(2)  # 默认全策略
        self.strategy_combo.currentIndexChanged.connect(self._on_strategy_changed)
        self.decision_layout.addWidget(self.strategy_combo)

        self.decision_label = QLabel("实时决策中心: 等待策略信号...")
        self.decision_label.setStyleSheet("color: #00FF00; font-weight: bold;")
        self.decision_layout.addWidget(self.decision_label)

        self.supervision_label = QLabel("🛡️ 流程监理: 就绪")
        self.supervision_label.setStyleSheet("color: #FFD700; margin-left: 20px;")
        self.decision_layout.addWidget(self.supervision_label)

        self.decision_layout.addStretch(1)

        # [NEW] 中间状态消息 (替代原 StatusBar)
        self.center_msg_label = MarqueeLabel("")
        self.center_msg_label.setStyleSheet("color: #00FF00; font-weight: bold;") 
        self.decision_layout.addWidget(self.center_msg_label)

        self.decision_layout.addStretch(1)

        # [NEW] 统计信息标签 (左侧列表/热点/跟单)
        self.stats_label = QLabel("📊 市场: 0 | 🔥 热股: 0 | 📋 跟单: 0")
        self.stats_label.setStyleSheet("color: #aaa; margin-right: 15px; font-weight: normal;")
        self.decision_layout.addWidget(self.stats_label)

        # 💓 心跳标签 (策略运行指示器)
        self.hb_label = QLabel("💓")
        self.decision_layout.addWidget(self.hb_label)

        main_layout.addWidget(self.decision_panel)


        # 1. Left Sidebar: Stock Table
        self.stock_table = QTableWidget()


        self.stock_table.setStyleSheet("""
            QTableWidget {
                background-color: transparent;
            }

            /* 垂直滚动条 */
            QTableWidget QScrollBar:vertical {
                width: 4px;
                background: transparent;
                margin: 0px;
            }

            QTableWidget QScrollBar::handle:vertical {
                background: #3A3A3C;
                min-height: 20px;
                border-radius: 2px;
            }

            QTableWidget QScrollBar::handle:vertical:hover {
                background: #555555;
            }

            QTableWidget QScrollBar::add-line:vertical,
            QTableWidget QScrollBar::sub-line:vertical {
                height: 0px;
            }

            QTableWidget QScrollBar::add-page:vertical,
            QTableWidget QScrollBar::sub-page:vertical {
                background: transparent;
            }

            /* 水平滚动条 */
            QTableWidget QScrollBar:horizontal {
                height: 4px;
                background: transparent;
                margin: 0px;
            }

            QTableWidget QScrollBar::handle:horizontal {
                background: #3A3A3C;
                min-width: 20px;
                border-radius: 2px;
            }

            QTableWidget QScrollBar::handle:horizontal:hover {
                background: #555555;
            }

            QTableWidget QScrollBar::add-line:horizontal,
            QTableWidget QScrollBar::sub-line:horizontal {
                width: 0px;
            }

            QTableWidget QScrollBar::add-page:horizontal,
            QTableWidget QScrollBar::sub-page:horizontal {
                background: transparent;
            }

            /* 鼠标悬停 & 选中效果 */
            QTableWidget::item:hover {
                background: rgba(255, 255, 255, 30);
            }

            QTableWidget::item:selected {
                background: rgba(255, 215, 0, 80);
                color: white;
                font-weight: bold;
            }
        """)

        # 设置滚动条固定大小
        self.stock_table.verticalScrollBar().setFixedWidth(4)
        self.stock_table.horizontalScrollBar().setFixedHeight(4)


        # 禁止编辑：防止误触发覆盖 Code/Name 等关键信息，只允许选择和复制
        self.stock_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.stock_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.stock_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        # self.stock_table.setHorizontalHeaderLabels(['Code', 'Name', 'Rank', 'Percent'])
        # # 列名中英文映射
        # self.column_map = {
        #     'code': '代码', 'name': '名称', 'percent': '涨幅%', 'Rank': '排名',
        #     'dff': 'DFF', 'per1d': 'per1d','win': '连阳', 'slope': '斜率', 'volume': '虚拟量', 'power_idx': '爆发力',
        #     'last_action': '策略动作', 'last_reason': '决策理由', 'shadow_info': '影子比对',
        #     'market_win_rate': '全场胜率', 'loss_streak': '连亏次数', 'vwap_bias': '均价偏离'
        # }
        # ===== 1. 内置默认列名映射（永远作为兜底）=====
        default_column_map = {
            'code': '代码', 'name': '名称', 'Rank': '排名','percent': '涨幅%', 
            'dff': 'DFF', 'per1d': 'per1d', 'win': '连阳', 'slope': '斜率',
            'volume': '虚拟量', 'power_idx': '爆发力',
            'last_action': '策略动作', 'last_reason': '决策理由', 'shadow_info': '影子比对',
            'market_win_rate': '全场胜率', 'loss_streak': '连亏次数', 'vwap_bias': '均价偏离'
        }
        # ===== 2. 从配置读取（可能为空或被用户删坏）=====
        cfg_map = getattr(cct, "vis_column_map", None)
        
        # ===== 3. 生成最终 column_map =====
        if isinstance(cfg_map, dict) and cfg_map:
            # 用配置覆盖默认，但不允许删掉默认字段
            self.column_map = {**default_column_map, **cfg_map}
        else:
            self.column_map = default_column_map.copy()


        # 1️⃣ 原始 real_time_cols 顺序保持不变
        real_time_cols = list(cct.real_time_cols)
        strategy_cols = ['last_action', 'last_reason', 'shadow_info', 'market_win_rate', 'loss_streak', 'vwap_bias']
        visualizer_core_cols = ['code', 'name', 'percent', 'dff', 'Rank', 'win', 'slope', 'volume', 'power_idx']

        # 使用去重的方式合并列
        source_cols = real_time_cols if len(real_time_cols) > 4 and 'percent' in real_time_cols else visualizer_core_cols
        all_candidate_cols = source_cols + visualizer_core_cols + strategy_cols

        # 2️⃣ 保持 real_time_cols 顺序，其他列按 column_map 排序
        combined_header_cols = []

        # 先把 real_time_cols 加进去，顺序不变
        for c in source_cols:
            if c not in combined_header_cols:
                combined_header_cols.append(c)

        # 然后按 column_map 的顺序加入剩余已知列
        for c in self.column_map.keys():
            if c in all_candidate_cols and c not in combined_header_cols:
                combined_header_cols.append(c)

        # 最后补漏：所有还没在 combined_header_cols 的列，按原顺序加上
        for c in all_candidate_cols:
            if c not in combined_header_cols:
                combined_header_cols.append(c)

        self.headers = combined_header_cols

        self.stock_table.setColumnCount(len(self.headers))

        display_headers = [self.column_map.get(h, h) for h in self.headers]
        self.stock_table.setHorizontalHeaderLabels(display_headers)
        self.stock_table.setSortingEnabled(True)
        headers = self.stock_table.horizontalHeader()
        # [CRITICAL] 监听排序信号，确保物理行索引变动后立即重建映射，防止跳转错误
        headers.sortIndicatorChanged.connect(self._rebuild_item_map_from_table)
        
        # 设置表格列自适应
        # [RESTORE] 恢复内容自适应模式，并在数据填充后通过 _limit_table_column_widths 统一调优
        for col in range(len(self.headers)):
            headers.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        
        headers.setStretchLastSection(True)

        # 在 MainWindow.__init__ 中修改
        self.stock_table.cellClicked.connect(self.on_table_cell_clicked) # 保留点击
        self.stock_table.cellDoubleClicked.connect(self.on_table_cell_double_clicked) # 新增双击复制
        self.stock_table.currentItemChanged.connect(self.on_current_item_changed) # 新增键盘支持
        # 排序后自动滚动到顶部
        self.stock_table.horizontalHeader().sectionClicked.connect(self.on_header_section_clicked)

        # 1️⃣ 启用自定义上下文菜单
        self.stock_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.stock_table.customContextMenuRequested.connect(self.on_table_right_click)

        self.stock_table.verticalHeader().setVisible(False)
        self.main_splitter.addWidget(self.stock_table)

        # 2. 右侧区域: 分离器 (日 K 线 + 分时图)
        self.right_splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter.addWidget(self.right_splitter)

        # 3. 初始状态：面板会在后面通过 _init_hotlist_and_signal_log 统一初始化
        # 我们在这里保留布局结构，但不反复实例化面板对象


        # Set initial sizes for the main splitter (left table: 200, right charts: remaining)
        self.main_splitter.setSizes([200, 900])
        self.main_splitter.setCollapsible(0, False)  # Prevent table from being completely hidden


        # -- 顶部图表: 日 K 线
        self.kline_widget = pg.GraphicsLayoutWidget()
        self.kline_plot = self.kline_widget.addPlot(title="日线 K 线")
        # [NEW] 双击标题复制板块信息
        self.kline_plot.titleLabel.mouseDoubleClickEvent = self._on_title_double_clicked
        self.kline_plot.showGrid(x=True, y=True)
        self.kline_plot.setLabel('bottom', '日期索引')
        self.kline_plot.setLabel('left', '价格')
        # ⭐ 禁用自动范围，防止鼠标悬停时视图跳动
        self.right_splitter.addWidget(self.kline_widget)

        # ⏱️ [NEW] 历史切片悬浮工具条 (悬浮在 K 线图右上角，支持自动隐藏与下拉日历)
        self.slice_floating_bar = SliceFloatingBar(self.kline_widget, self)
        self.cb_slice_enable = self.slice_floating_bar.cb_slice_enable
        self.btn_slice_prev = self.slice_floating_bar.btn_slice_prev
        self.btn_slice_calendar = self.slice_floating_bar.btn_slice_calendar
        self.btn_slice_next = self.slice_floating_bar.btn_slice_next
        self.btn_slice_reset = self.slice_floating_bar.btn_slice_reset

        # 保持 date_cutoff_edit 作为底层兼容代理 (隐藏，不占用工具栏空间)
        self.date_cutoff_edit = QDateEdit(self)
        self.date_cutoff_edit.setVisible(False)
        self.date_cutoff_edit.setDisplayFormat("yyyy-MM-dd")
        self.date_cutoff_edit.setDate(QDate.currentDate())
        self.date_cutoff_edit.dateChanged.connect(self._on_slice_date_changed)

        # 历史切片日历下拉浮窗实例 (延迟展示)
        self.calendar_popup = SliceCalendarPopup(self)
        self.calendar_popup.date_selected.connect(self._on_popup_date_selected)
        self.calendar_popup.reset_requested.connect(self._on_slice_reset_clicked)

        # 挂钩 kline_widget 的 resize 事件以自动对齐右上角
        orig_kline_resize = self.kline_widget.resizeEvent
        def _kline_resized(ev):
            orig_kline_resize(ev)
            if hasattr(self, 'slice_floating_bar'):
                self.slice_floating_bar.reposition()
        self.kline_widget.resizeEvent = _kline_resized

        # ⭐ [NEW] 双击 K 线打开十字星详情并锁定关闭自动关闭；右键恢复自动跟随并恢复自动关闭
        if hasattr(self.kline_widget, 'viewport') and self.kline_widget.viewport():
            self.kline_widget.viewport().installEventFilter(self)
        # 保护 ViewBox：双击不触发原生 autoRange 破坏缩放
        if hasattr(self.kline_plot, 'vb') and hasattr(self.kline_plot.vb, 'mouseDoubleClickEvent'):
            self.kline_plot.vb.mouseDoubleClickEvent = lambda ev: ev.accept()

        # Scene mouseClickEvent only receives clicks, not right-button drags.
        original_kline_click = self.kline_plot.vb.mouseClickEvent
        def _kline_click(event):
            if not self._handle_kline_reset_click(event):
                original_kline_click(event)
        self.kline_plot.vb.mouseClickEvent = _kline_click
        self.kline_widget.setToolTip("右键单击：还原100%默认视图；Shift+右键：图表菜单；右键拖拽：保留原缩放操作")

        # ⭐ 安装 ViewBox 守护钩子 (锁定 X 轴, Y 轴自动)
        # self._install_viewbox_guard(self.kline_plot)
        # --- 添加重置按钮 (只添加一次) ---
        # self._add_reset_button()

        # -- 底部图表: 分时图
        self.tick_widget = pg.GraphicsLayoutWidget()
        # [FIX] 使用自定义时间轴
        self.tick_axis = TimeAxis([], orientation='bottom')
        self.tick_pct_axis = PercentAxisItem(None, orientation='right')
        self.tick_plot = self.tick_widget.addPlot(title="实时 / 分时图", axisItems={'bottom': self.tick_axis, 'right': self.tick_pct_axis})
        self.tick_plot.showAxis('right')
        self.tick_plot.getAxis('right').linkToView(self.tick_plot.getViewBox())
        self.tick_plot.showGrid(x=True, y=True)
        # ⭐ 禁用自动范围，防止鼠标悬停时视图跳动
        self.tick_plot.disableAutoRange()
        self.right_splitter.addWidget(self.tick_widget)

        # ⭐ 安装分时图的 ViewBox 守护钩子
        # self._install_viewbox_guard(self.tick_plot)

        # ⭐ [UPGRADE] 初始化信号覆盖层管理器
        self.signal_overlay = SignalOverlay(self.kline_plot, self.tick_plot)
        self.signal_overlay.set_on_click_handler(self.on_signal_clicked)

        # ⭐ [NEW] 初始化十字光标组件
        self.crosshair_enabled = True  # 默认开启十字光标

        # 创建十字线 (虚线样式)
        crosshair_pen = pg.mkPen(color=(128, 128, 128), width=1, style=Qt.PenStyle.DashLine)
        self.vline = pg.InfiniteLine(angle=90, movable=False, pen=crosshair_pen)
        self.hline = pg.InfiniteLine(angle=0, movable=False, pen=crosshair_pen)
        self.vline.setZValue(50)  # 确保在 K 线之上,但在信号点之下
        self.hline.setZValue(50)

        # 创建数据浮窗
        self.crosshair_label = pg.TextItem(anchor=(0, 1), color=(255, 255, 255), fill=(0, 0, 0, 180))
        self.crosshair_label.setZValue(100)  # 最上层

        # ⭐ [NEW] 创建 MA 等指标的顶部显示标签 (通达信样式，固定在 ViewBox 左上角)
        self.ma_legend_label = pg.TextItem(anchor=(0, 0))
        self.ma_legend_label.setParentItem(self.kline_plot.getViewBox())
        self.ma_legend_label.setPos(10, 5) # 固定在 ViewBox 左上角 10px, 5px 位置
        self.ma_legend_label.setZValue(99)  # 保证在最上层
        self.ma_legend_label.setVisible(False)

        # 初始隐藏
        self.vline.setVisible(False)
        self.hline.setVisible(False)
        self.crosshair_label.setVisible(False)

        # ⭐ [NEW] 通达信同款线位浮动标签 (显示当前鼠标所指线条名称与价格)
        self.crosshair_line_tag = pg.TextItem(anchor=(-0.05, 0.5))
        self.crosshair_line_tag.setZValue(120)
        self.crosshair_line_tag.setVisible(False)
        self.kline_plot.addItem(self.crosshair_line_tag, ignoreBounds=True)

        # ⭐ [NEW] 通达信同款 Y 轴实时价格高亮游标
        self.crosshair_y_cursor = pg.TextItem(anchor=(1.0, 0.5))
        self.crosshair_y_cursor.setZValue(120)
        self.crosshair_y_cursor.setVisible(False)
        self.kline_plot.addItem(self.crosshair_y_cursor, ignoreBounds=True)

        # ⭐ [NEW] 鼠标在 K 线上悬停 180ms 延时定时器 (快速划动不弹窗，悬停才显示，离开立即隐藏)
        self.kline_hover_timer = QtCore.QTimer(self)
        self.kline_hover_timer.setSingleShot(True)
        self.kline_hover_timer.setInterval(180)
        self.kline_hover_timer.timeout.connect(self._on_kline_hover_timeout)

        # 将十字线和浮窗添加到 K 线图 (全部忽略边界，防止触发autoRange)
        self.kline_plot.addItem(self.vline, ignoreBounds=True)
        self.kline_plot.addItem(self.hline, ignoreBounds=True)
        self.kline_plot.addItem(self.crosshair_label, ignoreBounds=True)

        # 创建可手动拖拽和复用的 K 线悬浮详情窗
        self.kline_detail_win = KLineDetailWindow(self)

        # 连接鼠标移动事件
        self.kline_plot.scene().sigMouseMoved.connect(self._on_kline_mouse_moved)

        # ⭐ [NEW] 初始化分时图十字光标
        self.tick_vline = pg.InfiniteLine(angle=90, movable=False, pen=crosshair_pen)
        self.tick_hline = pg.InfiniteLine(angle=0, movable=False, pen=crosshair_pen)
        self.tick_vline.setZValue(50)
        self.tick_hline.setZValue(50)
        self.tick_crosshair_label = pg.TextItem(anchor=(0, 1), color=(255, 255, 255), fill=(0, 0, 0, 180))
        self.tick_crosshair_label.setZValue(100)
        
        self.tick_plot.addItem(self.tick_vline, ignoreBounds=True)
        self.tick_plot.addItem(self.tick_hline, ignoreBounds=True)
        self.tick_plot.addItem(self.tick_crosshair_label, ignoreBounds=True)
        self.tick_plot.scene().sigMouseMoved.connect(self._on_tick_mouse_moved)

        # 初始隐藏分时十字线
        self.tick_vline.setVisible(False)
        self.tick_hline.setVisible(False)
        self.tick_crosshair_label.setVisible(False)

        # 设置分割器大小与拉伸权重 (通达信专业比例: 顶部 K 线区约 80%, 底部区约 20%)
        self.right_splitter.setSizes([750, 200])
        self.right_splitter.setStretchFactor(0, 4)
        self.right_splitter.setStretchFactor(1, 1)

        # 3. Filter Panel (Initially Hidden)
        self.filter_panel = QWidget()
        filter_layout = QVBoxLayout(self.filter_panel)
        filter_layout.setContentsMargins(0, 0, 0, 0)

        # Top Controls - 按钮行
        button_row = QHBoxLayout()

        # ⭐ History Selector ComboBox (恢复充足宽度 100px，杜绝截断为 histo)
        self.history_selector = QComboBox()
        self.history_selector.addItems(["history1", "history2", "history3", "history4", "history5"])
        self.history_selector.setCurrentIndex(4)  # 默认选 history5
        self.history_selector.setMinimumWidth(88)
        self.history_selector.setMaximumWidth(102)
        self.history_selector.currentIndexChanged.connect(self.load_history_filters)
        button_row.addWidget(self.history_selector)

        btn_manage = QPushButton("Manage")
        btn_manage.setMaximumWidth(60)
        btn_manage.clicked.connect(self.open_history_manager)
        button_row.addWidget(btn_manage)

        btn_refresh = QPushButton("R") # Refresh
        btn_refresh.setMaximumWidth(30)
        btn_refresh.clicked.connect(self.load_history_filters)
        button_row.addWidget(btn_refresh)

        # ⭐ 新增: 面板折叠切换按钮
        self.toggle_filter_btn = QPushButton("▶")
        self.toggle_filter_btn.setToolTip("收起筛选面板")
        self.toggle_filter_btn.setMaximumWidth(30)
        self.toggle_filter_btn.setCheckable(True) # 让它可以保持按下状态? 不需要，只是触发
        self.toggle_filter_btn.clicked.connect(self._on_toggle_filter_clicked)
        button_row.addWidget(self.toggle_filter_btn)

        button_row.addStretch()
        filter_layout.addLayout(button_row)


        # 信号消息盒子初始化
        self._init_signal_message_box()
        # 过滤初始化
        self._init_filter_toolbar()

        # ComboBox - 过滤条件选择
        self.filter_combo = QComboBox()
        self.filter_combo.currentIndexChanged.connect(self.on_filter_combo_changed)
        filter_layout.addWidget(self.filter_combo)

        # Filter Tree - 过滤结果
        self.filter_tree = QTreeWidget()
        self.filter_tree.setHeaderLabels(["Filtered Results"])
        self.filter_tree.setColumnCount(1)
        self.filter_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.filter_tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.filter_tree.itemClicked.connect(self.on_filter_tree_item_clicked)
        self.filter_tree.itemDoubleClicked.connect(self._on_filter_tree_item_double_clicked)

        # 添加键盘导航支持
        self.filter_tree.currentItemChanged.connect(self.on_filter_tree_current_changed)
        
        # ⭐ 确保点击 filter_tree 任意位置都能获得键盘焦点
        self.filter_tree.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.filter_tree.viewport().installEventFilter(self)

        # 应用窄边滚动条样式，与左侧列表一致
        filter_tree_scrollbar_style = """
            QScrollBar:vertical {
                border: none;
                background: transparent;
                width: 4px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: #3A3A3C;
                min-height: 20px;
                border-radius: 2px;
            }
            QScrollBar::handle:vertical:hover {
                background: #555555;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
            
            QScrollBar:horizontal {
                border: none;
                background: transparent;
                height: 4px;
                margin: 0px;
            }
            QScrollBar::handle:horizontal {
                background: #3A3A3C;
                min-width: 20px;
                border-radius: 2px;
            }
            QScrollBar::handle:horizontal:hover {
                background: #555555;
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
                background: transparent;
            }
        """
        self.filter_tree.setStyleSheet(filter_tree_scrollbar_style)
        
        # [NEW] Enable Context Menu for Filter Tree
        self.filter_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.filter_tree.customContextMenuRequested.connect(self.on_filter_tree_right_click)
        
        filter_layout.addWidget(self.filter_tree)

        # self.filter_panel.setVisible(False)
        self.main_splitter.addWidget(self.filter_panel)

        # 设置默认分割比例
        self.main_splitter.setSizes([350, 800, 160])
        self.filter_panel.setMinimumWidth(150)
        self.filter_panel.setMaximumWidth(400)
        self.main_splitter.setStretchFactor(0, 0) # 左侧列表：不自动拉伸
        self.main_splitter.setStretchFactor(1, 1) # 中间图表：自动占满空间
        self.main_splitter.setStretchFactor(2, 0) # 右侧过滤：不自动拉伸

        # ⭐ [SYNC] 监听 Splitter 移动，实时更新按钮状态
        self.main_splitter.splitterMoved.connect(self.on_main_splitter_moved)

        # 安装全局事件过滤器（单例保护，杜绝重复安装）
        if getattr(self, 'input_filter', None) is None:
            self.input_filter = GlobalInputFilter(self)
            QApplication.instance().installEventFilter(self.input_filter)
        # Apply initial theme [MOVED AFTER PANELS INIT]
        # self.apply_qt_theme()

        # Load Stock List
        self.load_stock_list()

        # ⭐ Load saved window position (Restores size and location)
        self._window_pos_loaded = False   # ⭐ 必须加
        self.load_splitter_state()
        self._init_tick_signal_pool()
        self._init_custom_tdx_indicators_pool()
        
        self._init_hotlist_and_signal_log()

        # [FIX] Apply Theme AFTER panels are initialized
        self.apply_qt_theme()

        self.stock_table.horizontalHeader().sectionResized.connect(self._on_column_resized_debounced)
        if hasattr(self, 'filter_tree'):
            self.filter_tree.header().sectionResized.connect(self._on_column_resized_debounced)

    def _check_lifecycle(self):
        """定期检查父进程设置的生命周期标志，若为 False 则自毁 (防止进程残留)"""
        if hasattr(self, 'stop_flag') and self.stop_flag is not None:
            if not self.stop_flag.value:
                logger.info("[Lifecycle] 检测到 stop_flag 为 False，Visualizer 正在自启退出程序...")
                try:
                    self.save_splitter_state()
                    self.save_window_position_qt_visual(self, "trade_visualizer")
                    if hasattr(self, 'kline_detail_win') and self.kline_detail_win:
                        self.save_window_position_qt(self.kline_detail_win, "kline_detail_window")
                    logger.info("[Lifecycle] 自毁前同步保存窗口及分割器状态成功。")
                except Exception as e:
                    logger.error(f"[Lifecycle] 自毁保存状态失败: {e}")
                self.close()
                # 保险：3秒后若还没关，强制退出
                QTimer.singleShot(3000, lambda: sys.exit(0))

    def _load_pattern_config(self) -> Dict[str, Any]:
        """加载形态检测配置"""
        # config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "intraday_pattern_config.json")
        config_path = intraday_pattern_config
        default_config = {
            "low_open_high_walk": {
                "gain_threshold": 3.0,
                "open_low_tolerance": 0.002,
                "open_low_abs_tolerance": 0.01
            }
        }
        if os.path.exists(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if "low_open_high_walk" in loaded:
                        default_config["low_open_high_walk"].update(loaded["low_open_high_walk"])
                logger.info(f"Visualizer loaded pattern config from {config_path}")
            except Exception as e:
                logger.error(f"Visualizer failed to load pattern config: {e}")
        return default_config
        
    def showEvent(self, event):
        super().showEvent(event)

        if not self._window_pos_loaded:
            self._window_pos_loaded = True
            main_w, main_h, main_x, main_y = self.load_window_position_qt(
                self, "trade_visualizer", default_width=1400, default_height=900)
            
            # 加载悬浮详情窗的位置
            if hasattr(self, 'kline_detail_win') and self.kline_detail_win:
                detail_w, detail_h, detail_x, detail_y = self.load_window_position_qt(
                    self.kline_detail_win, "kline_detail_window", default_width=200, default_height=270)
                
                # 通达信模式：十字详情窗口默认采用智能跟随避让光标，绝不死锁在左下角遮挡 K 线走势
                # 仅当用户在当次运行中主动拖动把手栏时，才由 mouseReleaseEvent 激活自定义位置
                self.kline_detail_win.is_custom_positioned = False
                logger.info("kline_detail_win initialized with dynamic cursor-following mode (aligning with TDX).")
            
            # ⭐ [SYNC] 重启后主动向主 TK 请求全量同步，确保数据第一时间到位
            QtCore.QTimer.singleShot(2000, self._request_full_sync)


    def _init_global_shortcuts(self):
        """统一注册全局快捷键"""
        self.shortcuts = {}
        
        # 帮助信息配置 (Key, Desc, Handler)
        self.shortcut_map = [
            ("Alt+T", "显示/隐藏信号盒子 / 切换模拟信号(T)", self._show_signal_box),
            ("Alt+F", "显示快捷键帮助 (此弹窗)", self._show_filter_panel),
            ("Alt+H", "显示/隐藏热点自选面板 (Global)", self._toggle_hotlist_panel),
            ("Alt+L", "显示/隐藏信号日志面板 (Global)", self._toggle_signal_log),
            ("Alt+O", "开启/关闭热点语音播报 (Voice)", self._toggle_hotlist_voice),
            ("Alt+W", "紧凑自适应列宽 (当前焦点表格)", self._on_shortcut_autofit),
            ("Alt+G", "一键执行 Re-entry 历史回测", self._on_shortcut_reentry_backtest),
            ("Ctrl+/", "显示快捷键帮助 (此弹窗)", self.show_shortcut_help),
            ("H", "添加当前股票到热点自选", self._add_to_hotlist),
            ("F", "按联动设置发送当前股票", None),
            # [NEW] 转发到 MonitorTK 的宏命令快捷键 (Local QShortcut)
            ("Alt+V", "触发信号扫描/策略执行", lambda: self._send_macro("RUN_STRATEGY")),
            ("Alt+K", "打开每日复盘面板", lambda: self._send_macro("SHOW_MARKET_PULSE")),
            ("Alt+B", "关闭所有报警弹窗", lambda: self._send_macro("CLOSE_ALERTS")),
            ("Alt+S", "打开策略管理器", lambda: self._send_macro("SHOW_STRATEGY_MANAGER")),
            ("Alt+E", "打开语音预警中心", lambda: self._send_macro("SHOW_VOICE_MANAGER")),

            ("Space", "显示综合研报 / 弹窗详情 (K线图内生效)", None),
            ("R", "重置 K 线视图 (全览模式)", None),
            ("S", "显示策略监理 & 风控详情", None),
            ("1 / 2 / 3", "切换周期: 日线 / 3日 / 周线", None),
            ("4", "切换周期: 月线", None),
        ]
        
        # 注册非事件捕获型快捷键
        for key_seq, desc, handler in self.shortcut_map:
            if handler and key_seq != "Space": # Space in keyPressEvent
                # ⭐ [FIX] 如果该按键已经作为 Menu Action (Alt+H/L/V) 注册过，则跳过 QShortcut
                # 防止在 ApplicationShortcut 上下文中触发两次导致逻辑失效
                if key_seq in ["Alt+H", "Alt+L", "Alt+O"]:
                    logger.debug(f"[Shortcut] Skip redundant QShortcut for {key_seq}, handled by QAction")
                    continue
                    
                sc = QShortcut(QKeySequence(key_seq), self)
                # 所有组合键默认为 App-wide（应用程序级别）
                # 即使子窗口（信号盒子、帮助窗口）激活时也能响应
                if "+" in key_seq:  # 检测组合键 (Alt+T, Ctrl+/ 等)
                    sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
                sc.activated.connect(handler)
                self.shortcuts[key_seq] = sc
        
        # 提示：可视化器现在优先使用本地 QShortcut + 指令转发模式，
        # 不再独立监听全局系统热键，以避免多进程冲突及休眠失效问题。
        pass

    def _send_macro(self, macro_name):
        """向主程序 MonitorTK 发送宏指令"""
        logger.info(f"[Shortcut] Forwarding macro {macro_name} to MonitorTK")
        cmd = {"cmd": "EXEC_MACRO", "macro": macro_name, "source": "visualizer"}
        send_code_via_pipe(cmd, logger, pipe_name=PIPE_NAME_TK)

    def show_shortcut_help(self):
        """显示/隐藏快捷键帮助弹窗 (Toggle)"""
        # 如果帮助对话框已存在且可见，则隐藏
        if hasattr(self, 'help_dialog') and self.help_dialog and self.help_dialog.isVisible():
            self.help_dialog.hide()
            return
        
        # 创建或显示帮助对话框
        content = "<h3>⌨️ 快捷键说明 (Shortcuts)</h3><table border='1' cellspacing='0' cellpadding='4' style='border-collapse: collapse;'>"
        content += "<tr style='background-color: #333; color: white;'><th>按键</th><th>功能说明</th></tr>"
        
        for key, desc, _ in self.shortcut_map:
            content += f"<tr><td><b>{key}</b></td><td>{desc}</td></tr>"
        content += "</table>"
        
        if not hasattr(self, 'help_dialog') or not self.help_dialog:
            self.help_dialog = ScrollableMsgBox("快捷键帮助", content, self)
        
        self.help_dialog.show()
        self.help_dialog.raise_()
        self.help_dialog.activateWindow()

    # ================== 热点面板 & 信号日志 ==================
    def _init_hotlist_and_signal_log(self):
        """初始化热点自选面板和信号日志面板"""
        from hotlist_panel import HotlistPanel
        from signal_log_panel import SignalLogPanel
        # 1. 热点自选面板 (集中初始化，防止重复)
        if not hasattr(self, 'hotlist_panel'):
            # ⭐ [Independent Window] 设置为 None，允许面板掉到主窗口后面
            self.hotlist_panel = HotlistPanel(None)
            self.hotlist_panel.stock_selected.connect(self._on_hotlist_stock_selected)
            self.hotlist_panel.item_double_clicked.connect(self._on_hotlist_double_click)
            self.hotlist_panel.voice_alert.connect(self._on_hotlist_voice_alert)
            self.hotlist_panel.signal_log.connect(self._on_signal_log)
            self.hotlist_panel.hide()
            
            # 恢复保存的语音状态 (应对 Config 加载早于 Init 的情况)
            if hasattr(self, '_pending_hotlist_voice_paused'):
                self.hotlist_panel._voice_paused = self._pending_hotlist_voice_paused
        
        # 2. 信号日志面板
        # ⭐ [Independent Window] 设置为 None，允许面板掉到主窗口后面
        self.signal_log_panel = SignalLogPanel(None)
        self.signal_log_panel.log_clicked.connect(self._on_signal_log_clicked)
        # ⚡ [NEW] 连接日志添加信号，用于同步语音播报 (所见即所播)
        self.signal_log_panel.log_added.connect(self._on_signal_log_added)
        # ⚡ [NEW] 连接清理信号：清理日志时同步清理播报队列
        self.signal_log_panel.cleared.connect(self.voice_thread.abort)
        # ⚡ [NEW] 连接暂停信号：信号日志面板的暂停按钮 -> 控制全局语音
        self.signal_log_panel.pause_toggled.connect(self._on_signal_log_pause_toggled)
        # ⚡ [NEW] 交互监控：任何手动选择操作都视为用户交互，激活防夺权锁定 (5秒)
        self.signal_log_panel.log_table.itemSelectionChanged.connect(self._on_signal_log_user_interaction)

        # [FIX] Force Apply Pending Voice State (Override any earlier reset)
        if hasattr(self, 'hotlist_panel'):
            if hasattr(self, '_pending_hotlist_voice_paused'):
                self.hotlist_panel._voice_paused = self._pending_hotlist_voice_paused
                logger.info(f"StartUp: Final Voice State Enforced: {self._pending_hotlist_voice_paused}")
            # [NEW] Sync Linkage Toggle State
            if hasattr(self, 'tk_linkage_auto_display'):
                self.hotlist_panel.sync_linkage_state(self.tk_linkage_auto_display)
        
        # 3. 热点检测：不再使用独立定时器，由主数据刷新周期驱动
        #    在 IPC 数据包接收后或手动调用 _check_hotlist_patterns()
        #    避免与 StockLiveStrategy 的形态检测重复
        
        # 4. ⚡ [NEW] 语音播报缓冲池与定时器 (防并发刷屏)
        self.voice_batch_buffer = {} # {code: {'name': name, 'messages': set(), 'meta': meta}}
        self.voice_batch_timer = QtCore.QTimer(self)
        self.voice_batch_timer.setInterval(2500) # 每2.5秒统一播报一次
        self.voice_batch_timer.timeout.connect(self._process_voice_batch)
        self.voice_batch_timer.start()
        
        logger.info("✅ 热点面板和信号日志面板已初始化")

    def _process_voice_batch(self):
        """统一处理并在固定窗口内播报累积的信号语音 (去重、合并)"""
        if not hasattr(self, 'voice_thread') or not self.voice_thread:
            return
            
        # ⚡ [NEW] 检查全局播报使能 (总阀门 + 局部暂停)
        if not self._is_voice_globally_enabled():
            self.voice_batch_buffer.clear()
            return
            
        if not self.voice_batch_buffer:
            return
            
        # 复制并清空缓冲池
        batch = self.voice_batch_buffer.copy()
        self.voice_batch_buffer.clear()
        
        # --- [NEW] 按优先级定义 ---
        PRIORITY_MAP = {
            '跑路': 100,
            '止损': 100,
            '诱多': 95,
            '买入': 90,
            '强势': 80,
            '突破': 80,
            '涨停': 80,
            '高开': 70,
            '主升': 70,
            '动量': 60,
            '底部': 60
        }
        
        def get_msg_priority(msg_str):
            score = 0
            for kw, w in PRIORITY_MAP.items():
                if kw in msg_str:
                    score = max(score, w)
            return score
            
        # 1. 对批量内的股票按最高优先级排序
        batch_list = []
        for code, data in batch.items():
            max_prio = 0
            for m in data['messages']:
                max_prio = max(max_prio, get_msg_priority(m))
            data['priority'] = max_prio
            batch_list.append((code, data))
            
        batch_list.sort(key=lambda x: x[1]['priority'], reverse=True)
        
        # 2. 依次发音
        for code, data in batch_list:
            name = data['name']
            messages = data['messages']
            meta = data['meta']
            
            # 组合消息
            stock_id = f"{name} {code}" if name else code
            
            # 去除包含相同子串的冗余消息 (比如: "低开走高", "(2次) 低开走高")
            filtered_msgs = []
            for m in messages:
                # 把带计数的 `(x次)` 去掉进行比对
                core_m = re.sub(r'^\(\d+次\)\s*', '', m)
                if not any(core_m in existing and core_m != existing for existing in filtered_msgs):
                     filtered_msgs.append(m)

            # 内部消息也按优先级排序，确保重点短语在前
            filtered_msgs.sort(key=get_msg_priority, reverse=True)
            
            combined_msg = "。".join(filtered_msgs)
            
            # 去除一些常见重叠
            combined_msg = combined_msg.replace('->', '转').replace('ACCUMULATE', '蓄势').replace('SURGE', '冲击')
            speak_msg = f"{stock_id}, {combined_msg}"
            
            self.voice_thread.speak(speak_msg, meta=meta)

    def _on_signal_log_clicked(self, code: str, pattern: str = '', message: str = ''):
        """处理信号日志中的代码点击：一键直达"""
        if not code: return
        
        # ⚡ [NEW] 更新用户交互时间，防止语音播报立即强行滚回
        self._last_ui_interaction_time = time.time()
        
        # 保存信号上下文
        self.active_signal_context = {
            'code': code,
            'pattern': pattern,
            'message': message,
            'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        
        # 1. 联动 K 线视图与基础数据
        self.load_stock_by_code(code)
        
        # 2. 联动左侧主表格 (Treeview)
        self._select_stock_in_main_table(code)
        
        # 3. 联动热点自选面板 (如果存在且可见)
        if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
            self.hotlist_panel.select_stock(code)
            
        # 4. 激活主窗口，确保在顶层
        # [FIX] Do NOT steal focus! allow user to keep using Up/Down in Signal Log Panel
        # self.showNormal()
        # self.raise_()
        # self.activateWindow()
        logger.debug(f"[LINK] Signal Log clicked: {code}, linked to all views. Ctx: {pattern}")
    
    
    def _toggle_signal_log(self):
        """切换信号日志面板显示 (Toggle)"""
        if not hasattr(self, "signal_log_panel"):
            return

        if self.signal_log_panel.isVisible():
            self.signal_log_panel.hide()
        else:
            self.signal_log_panel.show()
            self.signal_log_panel.raise_()
            self.signal_log_panel.activateWindow()

    def _toggle_hotlist_panel(self):
        """显示/隐藏热点自选面板 (Toggle)"""
        if not hasattr(self, "hotlist_panel"):
            return

        if self.hotlist_panel.isVisible():
            self.hotlist_panel.show()
            self.hotlist_panel.raise_()
            self.hotlist_panel.activateWindow()
        else:
            self.hotlist_panel.show()
            self.hotlist_panel.raise_()
            self.hotlist_panel.activateWindow()
            
    # def _open_sector_bidding_panel(self):
    #     """打开并显示竞价板块联动监控面板"""
    #     if not hasattr(self, 'sector_bidding_panel') or self.sector_bidding_panel is None:
    #         # 延迟初始化导入，避免循环引用
    #         try:
    #             from sector_bidding_panel import SectorBiddingPanel
    #             self.sector_bidding_panel = SectorBiddingPanel(main_window=self)
    #             logger.info("📡 Sector Bidding Panel Initialized")
    #         except Exception as e:
    #             logger.error(f"Failed to initialize Sector Bidding Panel: {e}")
    #             return

    #     if self.sector_bidding_panel.isVisible():
    #         self.sector_bidding_panel.raise_()
    #         self.sector_bidding_panel.activateWindow()
    #     else:
    #         self.sector_bidding_panel.show()
    #         self.sector_bidding_panel.raise_()
    #         self.sector_bidding_panel.activateWindow()
            
    #     # 主动推一次最新的 df_all 数据进去 (防止刚打开时空白)
    #     if hasattr(self, 'df_all') and not self.df_all.empty:
    #         self.sector_bidding_panel.on_realtime_data_arrived(self.df_all)
    
    def _add_to_hotlist(self):
        """添加当前股票到热点自选"""
        if not hasattr(self, 'hotlist_panel') or not self.current_code:
            return
        
        name = self.code_name_map.get(self.current_code, self.current_code)
        price = 0.0
        
        # 尝试从 df_all 获取当前价格
        if not self.df_all.empty and self.current_code in self.df_all.index:
            row = self.df_all.loc[self.current_code]
            price = float(row.get('close', row.get('price', 0)))
        elif not self.day_df.empty:
            price = float(self.day_df['close'].iloc[-1]) if 'close' in self.day_df.columns else 0.0
            
        # [NEW] 从 K 线获取最新的最后交易时间，用于复盘添加自选时精准记录该交易时刻
        add_time = None
        if not self.day_df.empty:
            try:
                last_dt = str(self.day_df.index[-1]).strip()
                if len(last_dt) == 10:
                    add_time = f"{last_dt} {datetime.now().strftime('%H:%M:%S')}"
                elif len(last_dt) > 10:
                    add_time = last_dt
            except Exception as e:
                logger.error(f"Error calculating K-line add_time: {e}")
        
        if self.hotlist_panel.add_stock(self.current_code, name, price, "手动添加", add_time=add_time):
            if hasattr(self, 'voice_thread') and self.voice_thread:
                self.voice_thread.speak(f"已添加 {name}")
            logger.info(f"✅ 已添加到热点: {self.current_code} {name} at {add_time or '当前时间'}")
            
            # 立即在图表上绘制标记
            self._draw_hotspot_markers(self.current_code, getattr(self, 'x_axis', None), self.day_df)
            
            # [NEW] 同时也通知 MonitorTK 重点监控该股 (实时队列)
            self._notify_monitor_add(self.current_code)
    
    def _notify_monitor_add(self, code: str):
        """通知 MonitorTK (通过命名管道) 增加重点监控股票"""
        try:
            from data_utils import send_code_via_pipe, PIPE_NAME_TK
            payload = {"cmd": "ADD_MONITOR", "code": code}
            send_code_via_pipe(payload, logger=logger, pipe_name=PIPE_NAME_TK)
            logger.info(f"[Pipe] Sent ADD_MONITOR for {code}")
        except Exception as e:
            logger.error(f"[Pipe] Failed to send ADD_MONITOR: {e}")
    



    





    
    def _on_signal_log(self, code: str, name: str, pattern: str, message: str, is_high_priority: bool = False):
        """信号日志回调 - 追加到日志面板并写入数据库"""
        try:
            # ⚡ [FIX] 信号过滤:扩充白名单,确保更多关键信号能被记录和播报
            valid_patterns = [
                'BUY', 'SELL', 'MOMENTUM', 'ALERT', 'STATUS', 'PATTERN',
                # 形态信号 - 完整列表
                'auction_high_open', 'gap_up', 'low_open_high_walk', 'open_is_low',
                'open_is_low_volume', 'nlow_is_low_volume', 'low_open_breakout',
                'instant_pullback', 'shrink_sideways', 'pullback_upper',
                'high_drop', 'top_signal', 'master_momentum', 'open_low_retest',
                'high_sideways_break', 'bull_trap_exit', 'momentum_failure',
                'strong_auction_open'
            ]
            if not (pattern in valid_patterns or is_high_priority):
                logger.debug(f"ℹ️ [SIGNAL SKIP] {code} {pattern} - Not in valid_patterns")
                return

            # ⚡ [NEW] 细化过滤：低开走高模型 仅捕捉 开盘即最低 且 涨幅 > 3% 的个股 (强势意图)
            if pattern == 'low_open_high_walk' and not is_high_priority:
                if hasattr(self, 'df_all') and not self.df_all.empty and code in self.df_all.index:
                    row = self.df_all.loc[code]
                    o = row.get('open', 0)
                    l = row.get('low', 0)
                    p = row.get('percent', 0)
                    
                    conf = self.pattern_config.get("low_open_high_walk", {})
                    # 1. 开盘即最低 (使用配置的容错)
                    tol_rel = conf.get("open_low_tolerance", 0.002)
                    tol_abs = conf.get("open_low_abs_tolerance", 0.01)
                    gain_thresh = conf.get("gain_threshold", 3.0)
                    
                    is_open_low = (o > 0 and l > 0 and (abs(o - l) < tol_abs or abs(o - l) / o < tol_rel)) or (o == l and o > 0)
                    
                    # 2. 涨幅条件: 使用配置的阈值
                    if not (is_open_low and p > gain_thresh):
                        return


            # ⚡ [FIX] 信号去重：同一股票同一信号类型 5 秒内不重复推送
            dedup_key = f"{code}_{pattern}"
            if not hasattr(self, '_signal_dedup_cache'):
                self._signal_dedup_cache = {}
            
            now = time.time()
            last_time = self._signal_dedup_cache.get(dedup_key, 0)
            if now - last_time < 5.0:  # 5 秒内重复不推送
                return
            self._signal_dedup_cache[dedup_key] = now
            
            # ⚡ [FIX] 详细日志显示
            timestamp = datetime.now().strftime('%H:%M:%S')

            # 信号名称中文映射
            PATTERN_NAMES = {
                'auction_high_open': '竞价高开',
                'gap_up': '跳空高开',
                'low_open_high_walk': '低开走高',
                'open_is_low': '开盘最低',
                'open_is_low_volume': '开盘最低带量',
                'nlow_is_low_volume': '日低反转带量',
                'low_open_breakout': '低开突破',
                'instant_pullback': '回踩支撑',
                'shrink_sideways': '缩量横盘',
                'pullback_upper': '回踩上轨',
                'high_drop': '冲高回落',
                'top_signal': '顶部信号',
                'master_momentum': '核心主升',
                'open_low_retest': '开盘回踩',
                'high_sideways_break': '横盘突破',
                'bull_trap_exit': '诱多跑路',
                'momentum_failure': '主升转弱',
                'strong_auction_open': '强力竞价',
                # 策略信号
                'ALERT': '报警触发',
                'MOMENTUM': '动量信号',
                'BUY': '买入信号',
                'SELL': '卖出信号',
                'HOLD': '持有',
                'EXIT': '离场',
            }

            pattern_cn = PATTERN_NAMES.get(pattern, pattern)
            # 切回详细信息格式
            detailed_msg = f"[{timestamp}] {name}({code}) {pattern_cn}: {message}"
            
            logger.debug(f"⚡ [SIGNAL LOG] {code} {name} {pattern_cn}")

            # 1. 播报语音 - ⚠️ 已重构：改为由 signal_log_panel.log_added 驱动
            # 此处不再执行 speak，确保只有成功记录到日志的信息才会被播报。

            # 2. 显示到信号日志面板（传递高优先级标志以触发闪屏）
            if hasattr(self, 'signal_log_panel'):
                # [REFINED] 连接已在 _init_hotlist_and_signal_log 中建立，此处无需动态判断
                
                if not self.signal_log_panel.isVisible():
                    self.signal_log_panel.show()
                    self.signal_log_panel.raise_()
                self.signal_log_panel.append_log(code, name, pattern, detailed_msg, is_high_priority=is_high_priority)
            
            # 3. 推送到 SignalMessageQueue (静默处理，不影响日志面板)
            if hasattr(self, '_queue_mgr') and self._queue_mgr:
                from signal_message_queue import SignalMessage
                
                # 构建 SignalMessage 对象
                msg = SignalMessage(
                    priority=100 if is_high_priority else 50,
                    timestamp=timestamp,
                    code=code,
                    name=name,
                    signal_type=pattern,
                    source='hotlist_panel',
                    reason=detailed_msg,  # 使用详细消息
                    score=0.0
                )
                if hasattr(self, 'signal_box_dialog') and self.signal_box_dialog._queue_mgr:
                    self.signal_box_dialog._queue_mgr.push(msg)
                
                    # 触发 UI 刷新及显示
                    if not self.signal_box_dialog.isVisible() and is_high_priority:
                         self.signal_box_dialog.show()
                    if self.signal_box_dialog.isVisible():
                        self.signal_box_dialog.refresh()

        except Exception as e:
            logger.error(f"Failed to process signal log: {e}")

    # --- ⚡ [NEW] 策略自动化分析相关方法 ---
    def _init_strategy_analysis_menu(self):
        """初始化策略分析菜单"""
        strategy_menu = self.menuBar().addMenu("策略分析(&A)")
        
        # 1. 手动运行当日分析
        act_run_today = strategy_menu.addAction("运行今日策略复盘评估")
        act_run_today.triggered.connect(lambda: self.run_strategy_backtest_analysis())
        
        # 2. 查看历史修正建议
        act_view_log = strategy_menu.addAction("查看策略修正日志")
        act_view_log.triggered.connect(self._view_strategy_correction_log)
        
        # # 3. 竞价及尾盘板块联动监控
        # strategy_menu.addSeparator()
        # act_sector_bidding = strategy_menu.addAction("竞价及尾盘板块联动监控(一点带面)🚀")
        # act_sector_bidding.triggered.connect(self._open_sector_bidding_panel)
        
        # 3. 自动分析开关 (可选)
        strategy_menu.addSeparator()
        self.act_auto_analysis = strategy_menu.addAction("收盘后自动分析")
        self.act_auto_analysis.setCheckable(True)
        self.act_auto_analysis.setChecked(True)

    def run_strategy_backtest_analysis(self, date_str=None):
        """执行策略回测分析 (支持手动触发)"""
        from strategy_backtest_analyzer import StrategyBacktestAnalyzer
        analyzer = StrategyBacktestAnalyzer()
        
        if date_str is None:
            date_str = datetime.now().strftime('%Y-%m-%d')
            
        # self.statusBar().showMessage(f"正在执行策略分析: {date_str}...")
        self.show_status_message(f"正在执行策略分析: {date_str}...")
        try:
            analyzer.run_daily_analysis(target_date=date_str)
            self.show_status_message(f"策略分析完成，结果已存入修正日志。", 5000)
            
            # 如果是手动触发，弹窗确认
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.information(self, "策略分析完成", f"{date_str} 的策略复盘已完成。\n建议已存入: strategy_self_correction.log")
        except Exception as e:
            logger.error(f"Strategy Analysis Failed: {e}")
            self.show_status_message(f"策略分析失败: {e}", 5000)

    def _check_and_run_backtest_analysis(self):
        """定时检查是否需要运行盘后分析 (16:00)"""
        if not hasattr(self, 'act_auto_analysis') or not self.act_auto_analysis.isChecked():
            return
            
        now = datetime.now()
        # 如果当前时间在 16:00 - 16:05 之间且今天还没跑过
        if now.hour == 16 and 0 <= now.minute <= 5:
            date_today = now.strftime('%Y-%m-%d')
            if getattr(self, '_last_backtest_date', None) != date_today:
                logger.info(f"Market closed. Running automated strategy backtest for {date_today}")
                self._last_backtest_date = date_today
                # 异步运行，避免阻塞 UI
                QtCore.QTimer.singleShot(1000, lambda: self.run_strategy_backtest_analysis(date_today))

    def _view_strategy_correction_log(self):
        """查看策略修正日志内容"""
        log_path = "./strategy_self_correction.log"
        if not os.path.exists(log_path):
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.information(self, "提示", "尚未生成策略修正日志。")
            return
            
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                content = f.read()
            
            # 使用 ScrollableMsgBox 显示
            msg_box = ScrollableMsgBox("策略自修正日志 (Strategy Self-Correction)", content, self)
            msg_box.show()
        except Exception as e:
            logger.error(f"Failed to view correction log: {e}")

    def _on_signal_log_added(self, code: str, name: str, pattern: str, message: str):
        """同步播报信号日志中新增的内容 (所见即所播)
        注：message 已是 signal_log_panel.append_log 清理后的 clean_msg，无需再次处理。
        """
        try:
            # 1. 状态环境检查
            if not hasattr(self, 'voice_thread') or not self.voice_thread:
                return
            
            # ⚡ [NEW] 遵循总阀门分层逻辑
            if not self._is_voice_globally_enabled():
                return

            # 2. message 已经是 clean_msg，直接使用
            speak_msg = message.strip() if message else ''
            
            # 仅去除可能残留的 (N次) 前缀和开头冒号/空白
            speak_msg = re.sub(r'^\(\d+次\)\s*', '', speak_msg).strip()
            speak_msg = re.sub(r'^[：:\s]+', '', speak_msg).strip()

            if not speak_msg:
                return

            # 3. match_snippet 直接取 speak_msg 前 20 字符，与表格 display_msg 内容对齐
            #    这确保 highlight_row_by_content 能准确定位到对应行，修复同步滚动失效问题
            match_snippet = speak_msg[:20]

            # 4. 放入缓冲池，等待定时器统一处理 (去重合并)
            if code not in self.voice_batch_buffer:
                self.voice_batch_buffer[code] = {
                    'name': name,
                    'messages': set(),
                    'meta': {'code': code, 'snippet': match_snippet}
                }
            else:
                # 已存在该代码时，用最新 meta 更新 snippet，确保匹配最新消息
                self.voice_batch_buffer[code]['meta'] = {'code': code, 'snippet': match_snippet}
            
            self.voice_batch_buffer[code]['messages'].add(speak_msg)
            
        except Exception as e:
            logger.error(f"Error in signal log sync broadcast: {e}")



    def _poll_voice_feedback(self):
        """轮询语音进程的反馈队列，同步 UI 位置 (高频统一版)"""
        if not hasattr(self, 'voice_thread') or not self.voice_thread:
            return
            
        try:
            # 获取所有待处理的反馈 (非阻塞)
            while not self.voice_thread.feedback_queue.empty():
                meta = self.voice_thread.feedback_queue.get_nowait()
                if isinstance(meta, dict):
                    code = meta.get('code')
                    snippet = meta.get('snippet')
                    if code and hasattr(self, 'signal_log_panel'):
                        # ⭐ [UI LINKAGE LOCK] 用户交互锁定：如果用户刚才点击或滚动过，暂不强行同步
                        man_diff = time.time() - getattr(self, '_last_ui_interaction_time', 0)
                        
                        # 联动 1: 日志面板自动定位与高亮 (仅在用户超过 3.0 秒未交互时自动滚动)
                        self.signal_log_panel.highlight_row_by_content(code, snippet, force_scroll=(man_diff > 3.0))

                    # 联动 2: 实现自发联动标记 (从 _poll_command_queue 整合至此)
                    if code:
                        clean_target_code = re.sub(r'[^\d]', '', str(code)).zfill(6)
                        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        self.active_time_linkage = {
                            'code': clean_target_code,
                            'timestamp': timestamp,
                            'label': "实时监控播报",
                            'price': None
                        }
                        # 🚀 [NEW] 程序内联联动优化：如果当前显示的正是该个股，立即刷新以显示联动白线
                        if self.current_code == clean_target_code:
                            self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', pd.DataFrame()))

        except Exception as e:
            pass # 队列空或读取异常不影响主程

    def _on_signal_log_user_interaction(self):
        """处理信号日志面板的用户交互回调"""
        # 仅处理非程序性选择 (即真实用户操作)
        if hasattr(self, 'signal_log_panel') and not getattr(self.signal_log_panel, '_is_programmatic_selection', False):
            self._last_ui_interaction_time = time.time()
            # logger.debug("👤 User interaction detected in signal log, locking auto-scroll for 5s")

    def process_ipc_command(self, cmd_str: str):
        """处理 IPC 命令分发"""
        # ⭐ [NEW] 批量处理期间禁用向外发送 TDX 联动，防止信号洪水
        self._is_processing_ipc = True
        start_t = time.perf_counter()
        try:
            if not cmd_str: return
            
            # 🚀 [UPGRADE] 鲁棒的前缀处理
            # 兼容多种格式: "CODE|SIGNAL|...", "SIGNAL|...", "CODESIGNAL|..."
            content = cmd_str
            for prefix in ["CODE|", "SIGN|", "TIME|"]:
                if content.startswith(prefix):
                    content = content[len(prefix):]
                    break
            
            # 特殊处理：如果由于协议粘连导致出现 "CODESIGNAL|" 或 "SIGNSIGNAL|"
            if content.startswith("CODESIGNAL|"):
                content = content[4:]
            elif content.startswith("SIGNSIGNAL|"):
                content = content[4:]
                
            # 1. 信号推送命令: SIGNAL|{json_str}
            content = content.strip()
            # logger.debug(f"[IPC RAW] process_ipc_command content: {content[:50]}...")
            if content.startswith("SIGNAL|"):
                json_start = time.perf_counter()
                try:
                    json_str = content[7:]
                    data = json.loads(json_str)
                    
                    # 🚀 [PERF] 统计 JSON 解析耗时
                    json_dur = (time.perf_counter() - json_start) * 1000
                    if json_dur > 20: 
                         logger.warning(f"⚠️ [PERF] Signal JSON parsing too slow: {json_dur:.1f}ms")
                    
                    # ⚡ [DEBOUNCE] 加入缓冲区并启动定时器
                    if isinstance(data, dict):
                        self._ipc_signal_buffer.append(data)
                        code = data.get('code', 'N/A')
                    elif isinstance(data, list):
                        self._ipc_signal_buffer.extend(data)
                        code = "BATCH"
                    
                    # 200ms 防抖，批量处理密集信号
                    self._ipc_signal_timer.start(self._ipc_signal_debounce_ms)
                    
                    # total_dur = (time.perf_counter() - start_t) * 1000 if 'start_t' in locals() else 0
                    # logger.debug(f"📩 [IPC_RECV] Received signal for {code} - JSON:{json_dur:.1f} ms, WaitDebounce: {self._ipc_signal_debounce_ms}ms")
                    
                except Exception as e:
                    logger.error(f"Failed to parse IPC SIGNAL: {e}")
            
            # [NEW] 1.5 联动指令: TIME_LINK|code|timestamp|resample=...
            elif content.startswith("TIME_LINK|"):
                parts = content.split("|")
                if len(parts) >= 3:
                     link_code = parts[1].zfill(6)
                     timestamp = parts[2]
                     res = 'd'
                     for p in parts[3:]:
                         if p.startswith("resample="):
                             res = p.split("=")[1]
                     
                     # ⭐ [DEBOUNCE] IPC 级别去重：相同代码 + 相同时间戳 + 已在显示中 = 忽略
                     last_link = getattr(self, '_last_ipc_link_id', None)
                     curr_link = f"{link_code}_{timestamp}"
                     if last_link == curr_link and self.current_code == link_code:
                         # logger.debug(f"[IPC] Linkage {curr_link} already processed, skipping.")
                         return
                     
                     # ⚡ [DEBOUNCE] 映射到统一的联动处理逻辑 (将 Socket 指令放入防抖队列)
                     self.active_time_linkage = {
                         'code': link_code,
                         'timestamp': timestamp,
                         'label': 'Socket 联动',
                         'price': None,
                         'auto_scroll': True
                     }
                     self._last_ipc_link_id = curr_link
                     logger.debug(f"[IPC/Socket] Buffered TIME_LINK for {link_code} at {timestamp}")
                     
                     if getattr(self, 'tk_linkage_auto_display', True):
                         # ⭐ 使用统一的防抖计时器，避免 Socket 洪水导致卡顿
                         self._pending_ipc_code = content 
                         self._ipc_code_debounce_timer.start(self._ipc_code_debounce_ms)
            
            # 2. 普通股票代码: 6位数字
            elif len(content) == 6 and content.isdigit():
                if getattr(self, 'tk_linkage_auto_display', True):
                    # ⭐ [DEBOUNCE] 代码切换防抖控制
                    self._pending_ipc_code = content
                    self._ipc_code_debounce_timer.start(self._ipc_code_debounce_ms) 
                else:
                    logger.debug(f"[IPC] Linkage auto-display disabled, skipped: {content}")
            
            # 2.5 带有参数管道符的格式: 600598|resample=d
            elif "|" in content and content.split('|')[0].strip().isdigit() and len(content.split('|')[0].strip()) == 6:
                if getattr(self, 'tk_linkage_auto_display', True):
                    # ⭐ [DEBOUNCE] 代码切换防抖控制
                    self._pending_ipc_code = content
                    self._ipc_code_debounce_timer.start(self._ipc_code_debounce_ms)
                else:
                    logger.debug(f"[IPC] Linkage auto-display disabled, skipped: {content}")
                
            # 3. 带名称的股票代码: 000001,平安银行 (兼容旧格式)
            elif "," in content:
                parts = content.split(",")
                if len(parts) >= 1 and len(parts[0]) == 6:
                    if getattr(self, 'tk_linkage_auto_display', True):
                        # ⭐ [DEBOUNCE] 代码切换防抖控制
                        self._pending_ipc_code = parts[0]
                        self._ipc_code_debounce_timer.start(self._ipc_code_debounce_ms)
                    else:
                        logger.debug(f"[IPC] Linkage auto-display disabled, skipped: {parts[0]}")
            
            # 4. 特殊功能开关
            elif content == "TOGGLE_HOTLIST":
                logger.debug("[IPC] Command TOGGLE_HOTLIST received")
                if hasattr(self, "_toggle_hotlist_panel"):
                    QtCore.QTimer.singleShot(0, self._toggle_hotlist_panel)

            elif content == "TOGGLE_LOG":
                logger.debug("[IPC] Command TOGGLE_LOG received")
                if hasattr(self, "_toggle_signal_log"):
                    QtCore.QTimer.singleShot(0, self._toggle_signal_log)

            elif content.startswith("QUERY|"):
                query_str = content[6:].strip()
                logger.info(f"[IPC] Command QUERY received: {query_str}")
                if hasattr(self, 'cat_filter_input') and self.cat_filter_input:
                    self.cat_filter_input.setCurrentText(query_str)
                    if hasattr(self, '_on_cat_filter_apply'):
                        QtCore.QTimer.singleShot(0, self._on_cat_filter_apply)

            else:
                logger.warning(f"Unknown IPC command content: {content}")
                
        except Exception as e:
            logger.error(f"Error processing IPC command: {e}")
        finally:
            self._is_processing_ipc = False

    def _flush_ipc_code_load(self):
        """[NEW] 批量/降频后的代码加载执行 (支持常规切换与联动解析)"""
        if self._pending_ipc_code:
            payload = self._pending_ipc_code
            self._pending_ipc_code = None
            # 解析可能的复合指令 (如 TIME_LINK|000001|2023-10-27)
            target_code = payload
            target_ts = None
            target_res = None
            if '|' in payload:
                parts = payload.split('|')
                # 情况 A: TIME_LINK|code|ts|res=...
                if payload.startswith("TIME_LINK|") and len(parts) >= 3:
                    target_code = parts[1].zfill(6)
                    target_ts = parts[2]
                    for p in parts[3:]:
                         if p.startswith("resample="): target_res = p.split('=')[1]
                # 情况 B: code|res=...
                elif parts[0].strip().isdigit() and len(parts[0].strip()) == 6:
                    target_code = parts[0].strip()
                    for p in parts[1:]:
                         if p.startswith("resample="): target_res = p.split('=')[1]

            logger.debug(f"[IPC] Debounced loading target: {target_code} (res={target_res}, ts={target_ts})")
            # 🚀 [FIX] 如果是通过 Socket 传递的普通代码切换（无时间戳），则明确触发历史状态重置
            self.load_stock_by_code(target_code, resample=target_res, timestamp=target_ts, reset_history=(target_ts is None))

    def _flush_ipc_signals(self):
        """批量处理缓冲区中的 IPC 信号"""
        self._is_processing_ipc = True
        try:
            if not self._ipc_signal_buffer:
                return
                
            signals_to_process = self._ipc_signal_buffer.copy()
            self._ipc_signal_buffer.clear()
            
            # logger.debug(f"[IPC] Flushing {len(signals_to_process)} buffered signals")
            self._update_signal_log_from_ipc(signals_to_process)
        finally:
            self._is_processing_ipc = False

    def _update_signal_log_from_ipc(self, data_list: list):
        from signal_message_queue import SignalMessage
        from signal_log_panel import SignalLogPanel
        """处理通过 IPC 推送的信号数据列表 (供测试套件或外部程序使用)"""
        logger.debug(f"[IPC] Processing {len(data_list)} signals from IPC")
        for data in data_list:
            try:
                # 提取核心参数，兼容 PatternEvent, StandardSignal 和 SignalMessage 格式
                code = data.get('code', '')
                name = data.get('name', '')
                
                # 优先级: subtype (StandardSignal) > pattern (PatternEvent) > signal_type (SignalMessage)
                pattern = data.get('subtype', data.get('pattern', data.get('signal_type', 'UNKNOWN')))
                
                # 特殊处理：如果 type 是 'pattern'，subtype 才是具体形态
                if data.get('type') == 'pattern' and 'subtype' in data:
                    pattern = data['subtype']
                
                # 兼容 detail (StandardSignal) / reason (PatternEvent) / message (SignalMessage)
                message = data.get('detail', data.get('reason', data.get('message', '')))
                
                is_high_priority = data.get('is_high_priority', False)
                
                # 直接调用现有的信号处理逻辑
                self._on_signal_log(code, name, pattern, message, is_high_priority)
            except Exception as e:
                logger.error(f"[IPC] Error processing signal item: {e}")
    
    def _check_hotlist_patterns(self):
        """定时检测热点股票形态"""
        if not hasattr(self, 'hotlist_panel') or self.df_all.empty:
            return
        try:
            self.hotlist_panel.check_patterns(self.df_all)
        except Exception as e:
            logger.debug(f"Hotlist pattern check error: {e}")



    def _init_tick_signal_pool(self, max_items=50):
        """
        初始化分时图影子信号对象池，用于复用 TextItem 避免频繁 add/remove。
        """
        # [FIX] 自清理旧池数据，防止残留
        if hasattr(self, 'tick_signal_pool') and self.tick_signal_pool:
            for t in self.tick_signal_pool:
                try: self.kline_plot.removeItem(t)
                except: pass
        self.tick_signal_pool = []

        # 字体缓存
        self.tick_font_bold = QtGui.QFont('Arial', 12, QtGui.QFont.Weight.Bold)
        self.tick_font_normal = QtGui.QFont('Arial', 11, QtGui.QFont.Weight.Normal)

        for _ in range(max_items):
            t = pg.TextItem('', anchor=(0.5, 1))
            t.hide()
            self.kline_plot.addItem(t)
            self.tick_signal_pool.append(t)

    def _init_custom_tdx_indicators_pool(self, max_items=100):
        """
        初始化自定义通达信指标（九转、买卖）的对象池。
        """
        # [FIX] 彻底移除旧池对象，防止幽灵重影残留 (针对极速刷新导致的对象失联)
        if hasattr(self, 'custom_indicator_pool') and self.custom_indicator_pool:
            for t in self.custom_indicator_pool:
                try: self.kline_plot.removeItem(t)
                except: pass
        self.custom_indicator_pool = []
        
        # --- ⚡ [NEW] 缠论对象池初始化 ---
        if not hasattr(self, 'chan_bi_curve'):
            self.chan_bi_curve = pg.PlotDataItem(pen=self.chan_bi_pen, connect='finite', zValue=80)
            self.kline_plot.addItem(self.chan_bi_curve)
        
        if not hasattr(self, 'chan_xd_curve'):
            self.chan_xd_curve = pg.PlotDataItem(connect='finite', zValue=90) # 线段层级更高
            self.kline_plot.addItem(self.chan_xd_curve)

        # 中枢矩形池
        if hasattr(self, 'chan_zs_pool'):
             for item in self.chan_zs_pool:
                 try: self.kline_plot.removeItem(item)
                 except: pass
        self.chan_zs_pool = []
        for _ in range(30): # 预分配 30 个中枢
            item = QGraphicsRectItem()
            item.setPen(pg.mkPen(color=(0, 255, 255, 100), width=1))
            item.setBrush(pg.mkBrush(color=(0, 255, 255, 30)))
            item.setZValue(70)
            item.hide()
            self.kline_plot.addItem(item)
            self.chan_zs_pool.append(item)

        # 字体预设
        self.custom_font_signal = QtGui.QFont('Arial', 12, QtGui.QFont.Weight.Bold)
        self.custom_font_9 = QtGui.QFont('Arial', 14, QtGui.QFont.Weight.Bold)
        
        for _ in range(max_items):
            t = pg.TextItem('', anchor=(0.5, 1))
            t.hide()
            self.kline_plot.addItem(t)
            self.custom_indicator_pool.append(t)
            
        # 初始化翻转线曲线
        if not hasattr(self, 'reversal_line_curve'):
            self.reversal_line_curve = self._plot_chart_curve(self.kline_plot, pen=pg.mkPen(QColor(255, 255, 0), width=1.5),
                                                             connect='finite', name="Reversal Line")
            self.reversal_line_curve.hide() # 默认隐藏，由渲染逻辑控制

    def _update_tick_shadow_signal(self, code, tick_df, shadow_decision, x_axis=None):
        """
        高速绘制分时影子信号，复用对象池，显示最近 N 个信号
        """
        if not shadow_decision or 'action' not in shadow_decision:
            return

        action = shadow_decision['action']
        if action not in ("买入", "卖出", "止损", "止盈", "ADD"):
            return

        # 最新价格和索引 - 优先使用 close, 其次 trade
        price_col = 'close' if 'close' in tick_df.columns else ('trade' if 'trade' in tick_df.columns else 'price')
        y_p = float(tick_df[price_col].iloc[-1]) if price_col in tick_df.columns else 0
        idx = len(tick_df) - 1
        x = x_axis[idx] if x_axis is not None else idx

        # 获取对象池元素
        if not hasattr(self, 'tick_signal_pool') or len(self.tick_signal_pool) == 0:
            return  # 对象池耗尽，可扩容或丢弃
        t = self.tick_signal_pool.pop(0)

        # 设置文本和样式
        text = '买入' if action in ('买入', 'ADD') else action
        t.setText(text)

        if action in ('止损', '止盈'):
            t.setColor('#FF4500')   # 红橙色
            t.setFont(self.tick_font_bold)
        elif action in ('买入', 'ADD'):
            t.setColor('#00FF00')   # 绿色
            t.setFont(self.tick_font_bold)
        else:
            t.setColor('#FFD700')   # 金黄色
            t.setFont(self.tick_font_normal)

        # 设置位置并显示
        t.setPos(x, y_p)
        t.show()

        # 回收对象池（末尾追加，实现循环复用）
        self.tick_signal_pool.append(t)


    def _init_toolbar(self):
        self.toolbar = QToolBar("Settings", self)
        self.toolbar.setObjectName("ResampleToolbar")
        # action = QAction("模拟信号", self)
        # action.setCheckable(True)
        # action.setChecked(self.show_strategy_simulation)
        # action.triggered.connect(self.on_toggle_simulation)
        # self.toolbar.addAction(action)
        # self.toolbar.addSeparator()

        # 模拟信号 Action
        self.sim_action = QAction("模拟信号", self)
        self.sim_action.setCheckable(True)
        self.sim_action.setChecked(self.show_strategy_simulation)
        self.sim_action.triggered.connect(self.on_toggle_simulation)
        self.toolbar.addAction(self.sim_action)

        # 自动历史回测 Action
        self.backtest_action = QAction("回测", self)
        self.backtest_action.setCheckable(True)
        self.backtest_action.setChecked(self.auto_run_backtest)
        self.backtest_action.setToolTip("选中后：切换股票或数据刷新时，K线视图将自动执行并弹出 Re-entry 历史回测")
        self.backtest_action.triggered.connect(self.on_toggle_auto_backtest)
        self.toolbar.addAction(self.backtest_action)

        # 神奇九转 Action
        self.td_action = QAction("九转", self)
        self.td_action.setCheckable(True)
        self.td_action.setChecked(self.show_td_sequential)
        self.td_action.setToolTip("显示/隐藏神奇九转指标")
        self.td_action.triggered.connect(self.on_toggle_td_sequential)
        self.toolbar.addAction(self.td_action)

        # [NEW] 缠论分析 Action
        self.chan_action = QAction("缠论", self)
        self.chan_action.setCheckable(True)
        self.chan_action.setChecked(self.show_chan)
        self.chan_action.setToolTip("显示/隐藏缠论分析（分笔、中枢）")
        self.chan_action.triggered.connect(self.on_toggle_chan)
        self.toolbar.addAction(self.chan_action)

        # [NEW] 自动通道 Action
        self.auto_channel_action = QAction("通道", self)
        self.auto_channel_action.setCheckable(True)
        self.auto_channel_action.setChecked(self.show_auto_channel)
        self.auto_channel_action.setToolTip("显示/隐藏自动画通道指标")
        self.auto_channel_action.triggered.connect(self.on_toggle_auto_channel)
        self.toolbar.addAction(self.auto_channel_action)

        # [NEW] 黄金分割 (Fibonacci) Action
        self.fib_action = QAction("FIB", self)
        self.fib_action.setCheckable(True)
        self.fib_action.setChecked(getattr(self, 'show_fib', True))
        self.fib_action.setToolTip("显示/隐藏黄金分割 (Fibonacci Ratios) 动态支撑阻力坐标系")
        self.fib_action.triggered.connect(self.on_toggle_fib)
        self.toolbar.addAction(self.fib_action)

        # [NEW] SBC 回放 Action
        self.sbc_replay_action = QAction("SBC", self)
        self.sbc_replay_action.setToolTip("使用本地缓存/日线数据执行SBC逻辑验证 (跟随全局实时开关)")
        self.sbc_replay_action.triggered.connect(lambda: self._run_sbc_test(None))
        self.toolbar.addAction(self.sbc_replay_action)

        # [NEW] Rearrange Action
        self.rearrange_action = QAction("重排", self)
        self.rearrange_action.setToolTip("自动平铺所有打开的监控窗口")
        self.rearrange_action.triggered.connect(self._on_rearrange_clicked)
        self.toolbar.addAction(self.rearrange_action)

        # # [RESTORE] 测试信号按钮
        # test_action = QAction("测试信号", self)
        # test_action.triggered.connect(self._test_send_signal)
        # self.toolbar.addAction(test_action)
        
        # self.toolbar.addSeparator()

        # [REMOVED] GlobalKeys toggle since keyboard lib is removed for stability.
        # Shortcuts are now local (QShortcut) and focused on reliability.
        
        # 系统级全局快捷键开关 (初始化状态)
        self.global_shortcuts_enabled = False  # 默认关闭（仅 App-wide）
        self.system_hotkeys_registered = False

        if KEYBOARD_AVAILABLE:
            self.gs_action = QAction("G-Keys", self)
            self.gs_action.setCheckable(True)
            self.gs_action.setToolTip("开启后快捷键为系统级（即使应用失去焦点也有效）")
            self.gs_action.setChecked(self.global_shortcuts_enabled)
            self.gs_action.triggered.connect(self.on_toggle_global_keys)
            self.toolbar.addAction(self.gs_action)
        else:
            # keyboard 库不可用，添加提示
            label = QLabel(" [系统快捷键不可用] ")
            label.setStyleSheet("color: gray; font-size: 10px;")
            self.toolbar.addWidget(label)

        self.toolbar.addSeparator()

        # # [NEW] 信号日志 Action (移至工具栏，更便捷)
        # self.log_action = QAction("📋 日志", self)
        # self.log_action.setToolTip("显示/隐藏信号日志窗口 (Alt+L)")
        # self.log_action.triggered.connect(self._toggle_signal_log)
        # self.toolbar.addAction(self.log_action)

        # [NEW] 联动自动显示 Action (集中放置在日志右边)
        self.linkage_action = QAction("🔗 联动", self)
        self.linkage_action.setCheckable(True)
        self.linkage_action.setToolTip("开启/关闭跟通达信等软件联动跳转 (开启=显示, 停止=不跳)")
        self.linkage_action.setChecked(self.tk_linkage_auto_display)
        self.linkage_action.triggered.connect(self.on_toggle_linkage)
        self.toolbar.addAction(self.linkage_action)

        # 🧬 [NEW] DNA 专项审计 (一键透视)
        self.dna_action = QAction("🧬 DNA", self)
        self.dna_action.setToolTip("🚀 [DNA-BATCH] 对当前焦点视图执行基因审计 (顺延前20只)")
        self.dna_action.triggered.connect(self._run_dna_audit_focused)
        self.toolbar.addAction(self.dna_action)

        self.miner_action = QAction("🔄 轮动深挖", self)
        self.miner_action.setToolTip("打开板块轮动前排引导与资金主线回踩启动深挖工作台 (纯点击入口)")
        self.miner_action.triggered.connect(self._open_sector_rotation_miner)
        self.toolbar.addAction(self.miner_action)

        # # [NEW] 渲染模式切换
        # self.toolbar.addSeparator()
        # self.render_mode_cb = QCheckBox("标准")
        # self.render_mode_cb.setToolTip("Checked: Standard Mode (Wait for data, No Flicker)\nUnchecked: Performance Mode (GhostBar, Fast but Flicker)")
        # self.render_mode_cb.setChecked(self.render_mode_atomic)
        # self.render_mode_cb.stateChanged.connect(self._on_render_mode_changed)
        # self.toolbar.addWidget(self.render_mode_cb)

        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.toolbar)

        self.toolbar.setStyleSheet("""
        QToolBar#ResampleToolbar QToolButton {
            padding: 2px 4px;
            margin: 1px;
            font-size: 11px;
        }

        QToolBar#ResampleToolbar QToolButton:checked {
            background-color: #ffd700;
            color: black;
            font-weight: bold;
            border-radius: 3px;
        }
        """)

    # def _test_send_signal(self):
    #     """测试发送信号 (Restored)"""
    #     if hasattr(self, 'signal_log_panel'):
    #         import random
    #         patterns = ['上升三法', '老鸭头', '蚂蚁上树', '出水芙蓉', '均线金叉']
    #         code = f"{random.randint(600000, 603000):06d}"
    #         pattern = random.choice(patterns)
    #         self.signal_log_panel.append_log(code, "测试股票", pattern, f"测试信号: {pattern} 出现", is_high_priority=True)
    #         logger.info(f"Test signal sent: {code} - {pattern}")
    #     else:
    #         QMessageBox.warning(self, "错误", "信号面板未初始化")
    
    # def _on_render_mode_changed(self, state):
    #     self.render_mode_atomic = (state == Qt.CheckState.Checked.value)
    #     logger.info(f"Render mode changed to: {'Standard' if self.render_mode_atomic else 'Performance'}")

    def on_toggle_simulation(self, checked):
        self.show_strategy_simulation = checked
        if self.current_code:
            self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', pd.DataFrame()))

    def on_toggle_auto_backtest(self, checked):
        """自动历史回测开关触发"""
        self.auto_run_backtest = checked
        if self.current_code and checked:
            self._on_shortcut_reentry_backtest()
        self._save_visualizer_config()

    def on_toggle_linkage(self, checked):
        """切换联动不自动显示开关 (同步全系统状态)"""
        self.tk_linkage_auto_display = checked
        msg = "开启" if checked else "停止"
        logger.info(f"🔄 Linkage auto-display {msg}")
        
        # 1. 同步工具栏按钮状态
        if hasattr(self, 'linkage_action'):
            self.linkage_action.blockSignals(True)
            self.linkage_action.setChecked(checked)
            self.linkage_action.blockSignals(False)
            
        # 2. 同步热点面板状态
        if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
            self.hotlist_panel.sync_linkage_state(checked)
            
        # 3. 持久化存储
        self._save_visualizer_config()

    def _on_rearrange_clicked(self):
        """Trigger global window tiling across all PyQuant windows."""
        try:
            try:
                from .qt_window_utils import tile_all_windows
            except ImportError:
                from qt_window_utils import tile_all_windows
            tile_all_windows()
        except Exception as e:
            logger.error(f"Rearrange error: {e}")

    # def on_toggle_td_sequential(self, checked):
    #     """切换神奇九转显示"""
    #     self.show_td_sequential = checked
    #     # 清除现有的 TD 标记
    #     if not checked and hasattr(self, 'td_text_items'):
    #         for item in self.td_text_items:
    #             if hasattr(self, 'kline_plot') and item in self.kline_plot.items:
    #                 self.kline_plot.removeItem(item)
    #         self.td_text_items = []
    #     # 如果开启，重新渲染图表
    #     elif checked and self.current_code:
    #         self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', pd.DataFrame()))

    def on_toggle_td_sequential(self, checked):
        """切换神奇九转显示（对象池安全版）"""
        self.show_td_sequential = checked

        # TD 图层还没初始化，直接返回
        if not hasattr(self, 'custom_indicator_pool'):
            return

        if not checked:
            # ❗ 隐藏所有标记
            for t in self.custom_indicator_pool:
                t.hide()
            
            # ❗ 隐藏翻转线
            if hasattr(self, 'reversal_line_curve'):
                self.reversal_line_curve.hide()

            # ❗ 触发重新渲染以恢复 K 线默认颜色
            if self.current_code:
                self.render_charts(
                    self.current_code,
                    self.day_df,
                    getattr(self, 'tick_df', pd.DataFrame())
                )
        else:
            # 开启时，重新渲染（会复用对象池，并计算指标）
            if self.current_code:
                self.render_charts(
                    self.current_code,
                    self.day_df,
                    getattr(self, 'tick_df', pd.DataFrame())
                )

    def on_toggle_chan(self, checked):
        """切换缠论分析显示"""
        self.show_chan = checked
        if not checked:
            if hasattr(self, 'chan_bi_curve'):
                self.chan_bi_curve.clear()
            if hasattr(self, 'chan_xd_curve'):
                self.chan_xd_curve.clear()
            if hasattr(self, 'chan_zs_pool'):
                for item in self.chan_zs_pool:
                    item.hide()
        
        if self.current_code:
            self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', pd.DataFrame()))

    def on_toggle_auto_channel(self, checked):
        """切换自动画通道显示"""
        self.show_auto_channel = checked
        if not checked:
            if hasattr(self, 'mid_curve'):
                self.mid_curve.hide()
            if hasattr(self, 'up_curve'):
                self.up_curve.hide()
            if hasattr(self, 'dn_curve'):
                self.dn_curve.hide()
        
        if self.current_code:
            self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', pd.DataFrame()))

    def on_toggle_fib(self, checked: bool):
        """切换 FIB 黄金分割坐标系的显隐"""
        self.show_fib = checked
        if hasattr(self, 'fib_action') and self.fib_action.isChecked() != checked:
            self.fib_action.setChecked(checked)

        if not checked:
            self._clear_fib_levels()
        else:
            self._fib_last_range = None  # 重置脏标记以触发刷新显示

        self._save_visualizer_config()

        if getattr(self, 'current_code', None):
            self.render_charts(self.current_code, getattr(self, 'day_df', pd.DataFrame()), getattr(self, 'tick_df', pd.DataFrame()))

    def _clear_fib_levels(self):
        """清理/隐藏已绘制的 FIB 黄金分割水平线 (零 GC / 极速隐藏)"""
        if hasattr(self, 'fib_lines') and self.fib_lines:
            for item in self.fib_lines:
                try:
                    line = item[1] if isinstance(item, tuple) else item
                    line.hide()
                except Exception:
                    pass
        self._fib_visible = False
        self._fib_last_range = None

    def _update_fib_label_positions(self):
        """兼容保留：原生 InfLineLabel 自动在视区右侧对齐，无需频繁循环 setPos"""
        pass

    def _draw_fibonacci_levels(self, day_df):
        """
        在 K 线主画板上高精度绘制 0%, 23.6%, 38.2%, 50.0%, 61.8%, 80.9%, 100% 
        黄金分割 (Fibonacci Ratios) 动态支撑阻力坐标系水平线与右侧价格标签
        [极限性能优化]:
        1. 采用对象池常驻 + 就地更新 (In-place Update)，避免频繁 removeItem/addItem 引起的场景重构。
        2. 原生利用 InfiniteLine.label 与 format="{value:.2f}" 自动跟随 ViewBox 视区，彻底移除 sigXRangeChanged 监听与高频 setPos 带来的主线程抖动。
        3. 脏检查机制 (Dirty Checking)，同一数据或同区间仅需微秒级直接返回。
        4. 性能耗时由 timed_ctx 监控，确保平滑无感知。
        """
        with timed_ctx("_draw_fibonacci_levels", warn_ms=10):
            if not getattr(self, 'show_fib', True) or day_df is None or day_df.empty:
                self._clear_fib_levels()
                return

            try:
                if 'high' not in day_df.columns or 'low' not in day_df.columns:
                    self._clear_fib_levels()
                    return

                highs = day_df['high'].values
                lows = day_df['low'].values
                if len(highs) == 0 or len(lows) == 0:
                    self._clear_fib_levels()
                    return

                valid_lows = lows[lows > 0]
                valid_highs = highs[highs > 0]
                if len(valid_lows) == 0 or len(valid_highs) == 0:
                    self._clear_fib_levels()
                    return

                min_p = float(np.min(valid_lows))
                max_p = float(np.max(valid_highs))
                diff = max_p - min_p
                if diff <= 0:
                    self._clear_fib_levels()
                    return

                current_range = (round(min_p, 4), round(max_p, 4), len(day_df))
                # ⚡ [脏检查]: 若区间与上一次一致且线已在显示中，直接 0 开销返回
                if getattr(self, '_fib_last_range', None) == current_range and getattr(self, '_fib_visible', False):
                    return

                if not hasattr(self, 'kline_plot') or self.kline_plot is None:
                    return

                # 7 大黄金分割核心比率位 (与外盘 100% 完全一致)
                fib_ratios = [
                    (1.000, "100.0% (顶峰)", "#F6465D", QtCore.Qt.PenStyle.DashLine),
                    (0.809, "80.9% (强阻)", "#FF7700", QtCore.Qt.PenStyle.DotLine),
                    (0.618, "61.8% (黄金位)", "#FFD700", QtCore.Qt.PenStyle.DashLine),
                    (0.500, "50.0% (中枢)", "#00E5FF", QtCore.Qt.PenStyle.SolidLine),
                    (0.382, "38.2% (黄金位)", "#FFD700", QtCore.Qt.PenStyle.DashLine),
                    (0.236, "23.6% (强撑)", "#00FF88", QtCore.Qt.PenStyle.DotLine),
                    (0.000, "0.0% (谷底)", "#089981", QtCore.Qt.PenStyle.DashLine)
                ]

                # 检查对象池是否需要初始化 (首次或 kline_plot 发生 clear 导致图元不在 items 中)
                needs_init = False
                if not hasattr(self, 'fib_lines') or not self.fib_lines or len(self.fib_lines) != len(fib_ratios):
                    needs_init = True
                else:
                    first_line = self.fib_lines[0][1] if isinstance(self.fib_lines[0], tuple) else self.fib_lines[0]
                    if first_line not in self.kline_plot.items:
                        needs_init = True

                if needs_init:
                    # ⚡ [BUGFIX] 清理旧图元防止泄漏到场景中
                    for old_item in getattr(self, 'fib_lines', []):
                        old_line = old_item[1] if isinstance(old_item, tuple) else old_item
                        if old_line in self.kline_plot.items:
                            self.kline_plot.removeItem(old_line)
                    self.fib_lines = []
                    font = getattr(self, '_fib_font', None)
                    if font is None:
                        font = QFont("Consolas", 8, QFont.Weight.Bold)
                        self._fib_font = font

                    for ratio, ratio_label, color_hex, line_style in fib_ratios:
                        pen = pg.mkPen(color_hex, width=1.0, style=line_style)
                        price_val = min_p + diff * ratio
                        line = pg.InfiniteLine(
                            pos=price_val,
                            angle=0,
                            pen=pen,
                            movable=False,
                            label=f" Fib {ratio_label}: {{value:.2f}}",
                            labelOpts={
                                'position': 0.98,
                                'color': color_hex,
                                'anchors': [(1.0, 0.5), (1.0, 0.5)]
                            }
                        )
                        line.setZValue(80)
                        if hasattr(line, 'label') and line.label:
                            line.label.setFont(font)
                        self.kline_plot.addItem(line)
                        self.fib_lines.append((ratio, line))
                else:
                    # ⚡ [就地极速更新]: 仅更新 line 的 value，零场景树增删开销
                    for item in self.fib_lines:
                        ratio, line = item if isinstance(item, tuple) else (0.0, item)
                        price_val = min_p + diff * ratio
                        line.setValue(price_val)
                        line.show()

                self._fib_last_range = current_range
                self._fib_visible = True
            except Exception as e:
                logger.error(f"[Fibonacci] 绘制黄金分割线失败: {e}")

    def _on_sbc_window_destroyed(self, win):
        """窗口关闭时自动清理资源"""
        if win in self._sbc_windows:
            state = self._sbc_windows.pop(win)
            if 'timer' in state and state['timer']:
                state['timer'].stop()
            if 'thread' in state and state['thread'] and state['thread'].isRunning():
                state['thread'].quit()
            logger.info(f"🗑️ SBC 窗口已关闭，自动停止刷新: {state.get('code')}")

    def _start_sbc_realtime_refresh(self, data, win):
        """启动特定窗口的实时刷新"""
        if win in self._sbc_windows:
             return
             
        code = data.get("code") or re.search(r"\[(\d+)\]", data.get("title", "")).group(1) if re.search(r"\[(\d+)\]", data.get("title", "")) else None
        if not code: return

        # 每 180 秒运行一次刷新 跟随duration_sleep_time
        # [MODIFIED] 每隔一段时间运行一次刷新，跟随 duration_sleep_time
        # 并增加随机偏移 (Jitter)，防止多个窗口同时触发导致 HDF5 锁竞争
        timer = QTimer(win)
        timer.timeout.connect(partial(self._refresh_sbc_data, win))
        
        import random
        jitter = random.randint(-2000, 2000)
        interval = max(5000, self.refresh_interval_ms + jitter)
        timer.start(interval)

        self._sbc_windows[win] = {
            "code": code,
            "extra_lines": data.get("extra_lines"),
            "timer": timer,
            "thread": None,
            "use_live": data.get("_use_live", False),
            "realtime": data.get("_realtime", True),
            "concise": data.get("concise", True)
        }

        # 窗口关闭自动清理
        win.destroyed.connect(lambda: self._on_sbc_window_destroyed(win))

    def _refresh_sbc_data(self, win):
        """针对特定窗口刷新数据"""
        try:
            if sip.isdeleted(win) or not win.isVisible():
                return

            state = self._sbc_windows.get(win)
            if not state: return

            # 防止针对同一窗口的并发刷新
            if state['thread'] and state['thread'].isRunning():
                return

            thread = SBCTestThread(
                state['code'],
                use_live=state.get('use_live', False),
                hdf5_lock=getattr(self, "hdf5_mutex", None),
                extra_lines=state['extra_lines'],
                realtime=state.get('realtime', True),
                win_ref=win,
                concise=state.get('concise', True)
            )

            thread.finished_data.connect(self._on_sbc_test_finished)
            thread.error_occurred.connect(partial(self._on_sbc_test_error, win_ref=win))
            state['thread'] = thread
            thread.start()

        except Exception as e:
            logger.error(f"SBC 自动刷新失败: {e}")

    def _run_sbc_test(self, use_live: bool, code: Optional[str] = None):
        """
        [NEW] 调用 verify_sbc_pattern.py 逻辑验证指定或当前个股 of SBC 信号
        使用线程异步执行，防止 GUI 卡死
        """
        target_code = code or self.current_code
        if not target_code:
            QMessageBox.warning(self, "未选中个股", "请先在主图或列表中选中/加载一只个股再执行测试。")
            return

        # 检查是否该代码已有线程正在运行 (允许不同代码并发)
        active_threads = []
        if hasattr(self, '_sbc_test_windows'):
             for win in self._sbc_test_windows:
                 state = self._sbc_windows.get(win)
                 if state and state.get('code') == target_code and state.get('thread') and state['thread'].isRunning():
                     active_threads.append(state['thread'])
        
        if not active_threads:
            # 同时也检查主请求线程
            if hasattr(self, '_sbc_req_thread') and self._sbc_req_thread and self._sbc_req_thread.isRunning() and self._sbc_req_thread.code == target_code:
                active_threads.append(self._sbc_req_thread)

        if active_threads:
            toast_message(self, f"后台正在对 {target_code} 进行验证，请等待完成后再试。")
            return

        target_code = code or self.current_code
        if not target_code:
            toast_message(self, "请先在主图或列表中选中/加载一只个股再执行测试。")
            return
            
        from PyQt6.QtGui import QGuiApplication
        from PyQt6.QtCore import Qt
        modifiers = QGuiApplication.keyboardModifiers()
        is_multi_window = bool(modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier))
        self._sbc_test_is_multi = is_multi_window

        # 尝试获取 HDF5 锁
        hdf5_lock = getattr(self, 'hdf5_mutex', None)
        
        # 发送开始日志
        logger.info(f"⏳ SBC 信号测试已启动后台线程: {target_code} (Live Mode: {use_live})")
        
        # [NEW DATA EXTRACTION] 从 df_all 提取最新数据透传给 SBC 验证逻辑
        extra_lines = {}
        if hasattr(self, 'df_all') and not self.df_all.empty and target_code in self.df_all.index:
            try:
                row = self.df_all.loc[target_code]
                row_dict = row.to_dict() if hasattr(row, 'to_dict') else dict(row)
                extra_lines = {
                    'last_close': float(row_dict.get('lastp1d', 0)),
                    'last_high':  float(row_dict.get('lasth1d', 0)),
                    'last_low':   float(row_dict.get('lastl1d', 0)),
                    'high4':      float(row_dict.get('high4', 0)),
                    'df_all_row': row_dict  # 完整透传给 verify_sbc_pattern
                }
            except Exception as e:
                logger.warning(f"Failed to extract extra_lines for SBC test in GUI: {e}")

        # [FIX] 解耦 SBC 基础数据加载与 realtime 强绑定：
        # SBC 查看与定时刷新使用稳定基础/缓存数据源 (use_live=False)，保证秒开 240 分钟完整轨迹；
        # 只有在显式指定 use_live=True 时才走实时库。
        is_realtime_req = self.realtime
        use_live_req = False if use_live is None else bool(use_live)
        
        # 创建并启动后台线程 (使用独立属性避免阻塞)
        # [MODIFIED] 默认极简模式 (True)
        concise_mode = getattr(self, 'concise_mode', True)
        
        # Alt 键进入“全显示”模式 (False)
        if bool(modifiers & Qt.KeyboardModifier.AltModifier):
            concise_mode = False
            logger.info("SBC Test: Alt detected, switching to FULL display mode.")
            
        self._sbc_req_thread = SBCTestThread(target_code, use_live_req, hdf5_lock=hdf5_lock, extra_lines=extra_lines, realtime=is_realtime_req, concise=concise_mode)
        self._sbc_req_thread.finished_data.connect(self._on_sbc_test_finished)
        self._sbc_req_thread.error_occurred.connect(self._on_sbc_test_error)
        self._sbc_req_thread.start()




    def _on_sbc_test_finished(self, data: dict, win_ref=None):
        """线程完成后的回调，在 GUI 线程显示图表"""
        try:
            if win_ref and sip.isdeleted(win_ref):
                return

            realtime = data.get("_realtime", False)
            
            # 动态导入可视化函数
            try:
                from stock_visual_utils import show_chart_with_signals
            except ImportError:
                from stock_standalone.stock_visual_utils import show_chart_with_signals

            # 管理窗口引用，防止被回收
            if not hasattr(self, '_sbc_test_windows'):
                self._sbc_test_windows = []

            self._sbc_test_windows = [
                w for w in self._sbc_test_windows if not sip.isdeleted(w) and w.isVisible()
            ]

            is_multi = getattr(self, '_sbc_test_is_multi', False)
            
            # 确定要更新的窗口
            existing_win = win_ref
            if not existing_win and not is_multi and self._sbc_test_windows:
                existing_win = self._sbc_test_windows[-1]

            # 使用返回的结果包调用可视化
            win = show_chart_with_signals(
                data["viz_df"],
                data["signals"],
                data["title"],
                avg_series=data.get("avg_series"),
                time_labels=data.get("time_labels"),
                use_line=data.get("use_line", False) if realtime else False,
                extra_lines=data.get("extra_lines"),
                existing_win=existing_win,
                skip_focus=bool(win_ref), # 如果是自动刷新，不抢焦点
                concise=data.get("concise", True)
            )

            if win and win not in self._sbc_test_windows:
                self._sbc_test_windows.append(win)
                logger.info(f"✅ SBC 可视化窗口已创建并激活: {data['title']}")
                
                # [NEW] 自动平铺窗口
                try:
                    from .qt_window_utils import tile_all_windows
                    QTimer.singleShot(1000, tile_all_windows)
                except Exception:
                    pass

            # ★ 启动或更新自动刷新管理
            if realtime and win:
                self._start_sbc_realtime_refresh(data, win)

        except Exception as e:
            import traceback
            logger.error(f"SBC 可视化显示失败: {e}\n{traceback.format_exc()}")
            self._on_sbc_test_error(f"渲染图表失败: {str(e)}", win_ref=win_ref)

    def _on_sbc_test_error(self, err_msg: str, win_ref=None):
        """线程出错回调"""
        logger.error(f"❌ SBC 测试线程出错: {err_msg}")
        # 如果是后台自动刷新发起的，仅输出 log 不弹出阻塞对话框，防止打断用户
        if not win_ref:
            QMessageBox.critical(self, "SBC 测试错误", err_msg)



    # [REMOVED] system hotkey registration methods to ensure KISS and avoid conflicts.
    # Logic moved to local QShortcuts with pipe-command-forwarding in _init_global_shortcuts.
    def on_toggle_global_keys(self, checked):
        """切换系统级全局快捷键"""
        self.global_shortcuts_enabled = checked
        
        # 1. 注销/注册系统热键 (keyboard)
        if checked:
            self._register_system_hotkeys()
        else:
            self._unregister_system_hotkeys()
            
        # 2. 动态启用/禁用冲突的 App-wide 快捷键 (防止双重触发)
        # 包含所有的核心全局热键，确保系统模式开启时，App 内部的 Shortcut 被屏蔽
        # conflict_keys = ["Alt+T", "Alt+F", "Ctrl+/", "Alt+H", "Alt+L"]
        conflict_keys = ["Alt+T", "Alt+F",  "Alt+H", "Alt+L"]
        # conflict_keys = ["Alt+T", "Alt+F",  "Alt+H"]
        if hasattr(self, 'shortcuts'):
            for key in conflict_keys:
                if key in self.shortcuts:
                    self.shortcuts[key].setEnabled(not checked)
        
        state = "全局模式 (System Wide)" if checked else "窗口模式 (App Wide)"
        logger.info(f"Shortcut mode changed to: {state}")

    def _register_system_hotkeys(self):
        """注册系统级全局快捷键"""
        if not KEYBOARD_AVAILABLE or self.system_hotkeys_registered:
            return
            
        try:
            import keyboard
        except ImportError:
            logger.warning("Keyboard library not found, global hotkeys disabled.")
            return

        try:
            # 注册系统全局快捷键 (使用 QTimer 确保主线程执行)
            keyboard.add_hotkey('alt+t', lambda: QTimer.singleShot(0, self._show_signal_box))
            keyboard.add_hotkey('alt+f', lambda: QTimer.singleShot(0, self._show_filter_panel))
            # keyboard.add_hotkey('ctrl+/', lambda: QTimer.singleShot(0, self.show_shortcut_help))
            keyboard.add_hotkey('alt+h', lambda: QTimer.singleShot(0, self._toggle_hotlist_panel))
            keyboard.add_hotkey('alt+l', lambda: QTimer.singleShot(0, self._toggle_signal_log))
            
            self.system_hotkeys_registered = True
            logger.info("✅ 系统级全局快捷键已注册 (Alt+T, Alt+H)")
        except Exception as e:
            logger.error(f"❌ 系统快捷键注册失败: {e}")
            self.global_shortcuts_enabled = False
    
    def _unregister_system_hotkeys(self):
        """注销系统级全局快捷键"""
        if not self.system_hotkeys_registered:
            return
        
        try:
            import keyboard
        except ImportError:
            return

        try:
            keyboard.remove_hotkey('alt+t')
            keyboard.remove_hotkey('alt+f')
            keyboard.remove_hotkey('alt+h')
            keyboard.remove_hotkey('alt+l')
            self.system_hotkeys_registered = False
            logger.info("✅ 系统级全局快捷键已注销")
        except Exception as e:
            logger.warning(f"⚠️ 系统快捷键注销失败: {e}")

    def _safe_len(self, df, fallback=150):
        """
        安全获取数据长度：
        1. 优先 df
        2. 其次 self.df_all
        3. 最后 fallback
        """
        if isinstance(df, pd.DataFrame) and not df.empty:
            return len(df)

        day_df = getattr(self, 'day_df', None)
        if isinstance(day_df, pd.DataFrame) and not day_df.empty:
            return len(day_df)

        return fallback

    # def _reset_kline_view(self, df=None):
    #     """重置 K 线图视图：始终优先显示右侧最新的 120-150 根（不压缩全览）
        
    #     [FIX] 自适应 filter 面板宽度：当 filter 面板打开时，动态计算额外的右侧边距，
    #           防止 K 线最新数据被 filter 面板遮挡。
    #     """
    #     if not isinstance(df, pd.DataFrame):
    #         df = getattr(self, 'day_df', pd.DataFrame())

    #     if not hasattr(self, 'kline_plot') or df.empty:
    #         return

    #     vb = self.kline_plot.getViewBox()
    #     n = len(df) 
        
    #     # 设定默认显示根数 ( trader 视角: 120-150 根最舒适)
    #     display_n = self._safe_len(df, fallback=150)
    #     logger.debug(f'display_n:{display_n}')
    #     # 1. 暂时启用全局自动缩放，让 pyqtgraph 找到 Y 数据边界
    #     vb.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)
    #     vb.setAutoVisible(y=True)

    #     # 2. X 轴：右对齐，显示最新的 display_n 根
    #     vb.enableAutoRange(axis=pg.ViewBox.XAxis, enable=False)
        
    #     # ⭐ [FIX] 计算 filter 面板占用的像素宽度，转换为需要额外留出的 K 线根数
    #     extra_right_margin = 0.0
    #     try:
    #         if hasattr(self, 'main_splitter'):
    #             sizes = self.main_splitter.sizes()
    #             if len(sizes) >= 3 and sizes[2] > 0:
    #                 filter_width_px = sizes[2]  # filter 面板像素宽度
    #                 chart_width_px = sizes[1]   # K 线图区域像素宽度（直接从 splitter 获取，更准确）
                    
    #                 if chart_width_px > 0 and display_n > 0:
    #                     # 计算每根 K 线占用的像素宽度
    #                     bar_width_px = chart_width_px / display_n
                        
    #                     # filter 面板虽然不会直接遮挡 K 线图（它们是并列的），
    #                     # 但当 filter 面板打开时，K 线图区域变窄，每根 K 线占用的像素更少，
    #                     # 导致原来的 3.5 根缓冲空间可能不够。
    #                     # 额外边距 = filter 宽度占 K 线区域宽度的比例 * 显示根数的一定比例
    #                     ratio = filter_width_px / chart_width_px
    #                     extra_right_margin = ratio * display_n * 0.02  # 取 2% 作为安全边距
    #                     extra_right_margin = min(max(extra_right_margin, 1.0), 8.0)  # 限制在 1-8 根之间
    #     except Exception as e:
    #         logger.debug(f"_reset_kline_view filter margin calc error: {e}")
        
    #     # 右侧留 3.5 根缓冲空间（给信号箭头和最新 ghost 留位置），确保不被右侧边界遮挡
    #     base_right_margin = 3.5
    #     x_max = n + base_right_margin + extra_right_margin
    #     x_min = max(-1.5, x_max - display_n)
        
    #     # 核心：使用 setRange 并确保 padding 为 0，精准控制
    #     vb.setRange(xRange=(x_min, x_max), padding=0)

    #     # 3. 强制刷新 Y 轴到当前可见 X 范围的最佳高度
    #     vb.autoRange()
    #     # logger.debug(f"[VIEW] Reset to TraderView: {x_min:.1f} to {x_max:.1f} (total {n})")
    #     # logger.debug(f"[VIEW] Reset to FullView: 0-{n} (Range: {x_min}-{x_max})")

    def _init_resample_toolbar(self):
        self.toolbar.addSeparator()
        # self.toolbar.addWidget(QLabel("Resample:"))

        self.resample_combo = QComboBox()
        self.resample_combo.setToolTip("选择周期 (1D/2D/3D/W/M)")
        self.resample_combo.setFixedWidth(55)
        self.resample_combo.setObjectName("resampleCombo")
        self.resample_combo.setStyleSheet("""
            QComboBox#resampleCombo {
                background-color: #2a2a2a;
                color: #FFD700;
                border: 1px solid #555;
                font-weight: bold;
                border-radius: 2px;
            }
        """)
        
        self.resample_label_map = {
            'd': '1D',
            '2d': '2D',
            '3d': '3D',
            'w': '1W',
            'm': '1M',
            '45d': '45D',
            '3M': '3M',
        }

        for key in self.resample_keys:
            label = self.resample_label_map.get(key, key)
            self.resample_combo.addItem(label, key)

        # Set current index
        if self.resample in self.resample_keys:
            idx = self.resample_keys.index(self.resample)
            self.resample_combo.setCurrentIndex(idx)
        
        self.resample_combo.currentIndexChanged.connect(self._on_resample_combo_changed)
        self.toolbar.addWidget(self.resample_combo)

        # 分隔符并添加监理详情按钮
        self.toolbar.addSeparator()
        self.supervision_action = QAction("🛡️监理", self) # Shorter
        self.supervision_action.triggered.connect(self.show_supervision_details)
        self.toolbar.addAction(self.supervision_action)

    def switch_resample_prev(self):
        self.current_resample_idx = (self.current_resample_idx - 1) % len(self.resample_keys)
        key = self.resample_keys[self.current_resample_idx]
        self.on_resample_changed(key)

    def switch_resample_next(self):
        self.current_resample_idx = (self.current_resample_idx + 1) % len(self.resample_keys)
        key = self.resample_keys[self.current_resample_idx]
        self.on_resample_changed(key)

    def _on_resample_combo_changed(self, index):
        key = self.resample_combo.itemData(index)
        if key:
            self.on_resample_changed(key)

    def on_resample_changed(self, key):
        if key not in self.resample_keys:
            return

        if key == self.resample:
            return

        # ① 更新内部状态并同步同步 UI（立即执行以保证交互即时性）
        self.resample = key
        self.current_resample_idx = self.resample_keys.index(key)

        # 同步更新 ComboBox (如果是通过快捷键等外部方式触发的)
        if hasattr(self, 'resample_combo'):
            self.resample_combo.blockSignals(True)
            self.resample_combo.setCurrentIndex(self.current_resample_idx)
            self.resample_combo.blockSignals(False)

        # ② 启动延迟加载（防抖核心）
        self._pending_resample_key = key
        self._resample_debounce_timer.start(50) # 50ms 防抖

    def _on_resample_debounce_timeout(self):
        """防抖超时后触发真实加载"""
        if self.current_code and self._pending_resample_key:
            logger.info(f"[Resample] Debounced load triggered: {self.current_code} -> {self._pending_resample_key}")
            self.load_stock_by_code(self.current_code)
            self._pending_resample_key = None

    def _init_tdx(self):
        """Initialize TDX / THS independent link toggles"""
        self.toolbar.addSeparator()
        
        # 简洁样式：只增大指示器
        checkbox_style = """
            QCheckBox { font-weight: bold; spacing: 5px; }
            QCheckBox::indicator { width: 16px; height: 16px; }
        """
        
        # TDX 开关
        self.tdx_btn = QCheckBox("📡 TDX")
        self.tdx_btn.setChecked(self.tdx_enabled)
        self.tdx_btn.stateChanged.connect(self._on_tdx_toggled)
        self.tdx_btn.setStyleSheet(checkbox_style)
        self.toolbar.addWidget(self.tdx_btn)
        
        # THS 开关
        self.ths_btn = QCheckBox("📡 THS")
        self.ths_btn.setChecked(self.ths_enabled)
        self.ths_btn.stateChanged.connect(self._on_ths_toggled)
        self.ths_btn.setStyleSheet(checkbox_style)
        self.toolbar.addWidget(self.ths_btn)

    def _on_tdx_toggled(self, state):
        """TDX 联动开关切换"""
        self.tdx_enabled = bool(state)
        if hasattr(self, 'tdx_var'):
            self.tdx_var.set(self.tdx_enabled)
        logger.info(f'TDX 联动: {"已开启" if self.tdx_enabled else "已关闭"}')
        # 刷新 sender 句柄
        if hasattr(self, 'sender') and hasattr(self.sender, 'reload'):
            self.sender.reload()

    def _on_ths_toggled(self, state):
        """THS 联动开关切换"""
        self.ths_enabled = bool(state)
        if hasattr(self, 'ths_var'):
            self.ths_var.set(self.ths_enabled)
        logger.info(f'THS 联动: {"已开启" if self.ths_enabled else "已关闭"}')
        # 刷新 sender 句柄
        if hasattr(self, 'sender') and hasattr(self.sender, 'reload'):
            self.sender.reload()

    # 保留旧方法作为兼容
    def on_tdx_toggled(self, state):
        """Enable or disable code sending via sender (legacy compatibility)"""
        self._on_tdx_toggled(state)

    def _init_real_time(self):
        """Initialize TDX / code link toggle"""
        self.real_time_cb = QCheckBox("实时")
        self.real_time_cb.setChecked(self.realtime)  # 默认联动
        self.real_time_cb.stateChanged.connect(self.on_real_time_toggled)
        self.toolbar.addSeparator()
        self.toolbar.addWidget(self.real_time_cb)

        # --- 添加股票代码搜索框 ---
        self.toolbar.addSeparator()
        search_label = QLabel("🔍")
        self.toolbar.addWidget(search_label)
        
        self.code_search_input = QLineEdit()
        self.code_search_input.setPlaceholderText("输入代码...")
        self.code_search_input.setFixedWidth(80)
        self.code_search_input.setMaxLength(6)
        self.code_search_input.returnPressed.connect(self._on_search_code_jump)
        # 输入后延迟2秒自动执行
        self._search_debounce_timer = QTimer()
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.timeout.connect(self._on_search_code_jump)
        self.code_search_input.textChanged.connect(self._on_search_text_changed)
        # 右键菜单：自动粘贴并提取6位数字
        self.code_search_input.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.code_search_input.customContextMenuRequested.connect(self._on_search_input_right_click)
        self.code_search_input.setStyleSheet("""
            QLineEdit {
                background-color: rgba(40, 40, 40, 200);
                color: #00FF00;
                border: 1px solid #555;
                border-radius: 3px;
                padding: 2px 5px;
            }
            QLineEdit:focus {
                border: 1px solid #00BFFF;
            }
        """)
        self.toolbar.addWidget(self.code_search_input)

        # --- [NEW] 板块过滤框 ---
        self.toolbar.addSeparator()
        cat_label = QLabel("🏷️")
        cat_label.setToolTip("过滤板块: 双击 K 线图标题中的板块词复制，再右键此框粘贴过滤")
        self.toolbar.addWidget(cat_label)

        self.cat_filter_input = QComboBox()
        self.cat_filter_input.setEditable(True)
        self.cat_filter_input.lineEdit().setPlaceholderText("板块过滤...")
        self.cat_filter_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.cat_filter_input.setMinimumWidth(100)
        self.cat_filter_input.setMaximumWidth(550)
        if self.cat_filter_input.view():
            self.cat_filter_input.view().setMinimumWidth(350)
        self.cat_filter_input.setToolTip("选择 history5 记录或输入名称过滤 (支持右键粘贴自动智能格式化)")
        self.cat_filter_input.setStyleSheet("""
            QComboBox {
                background-color: rgba(40, 40, 40, 200);
                color: #FFCC00;
                border: 1px solid #555;
                border-radius: 3px;
                padding: 2px 5px;
            }
            QComboBox:focus {
                border: 1px solid #FFCC00;
            }
            QComboBox QAbstractItemView {
                background-color: rgba(30, 30, 30, 240);
                color: #FFCC00;
                selection-background-color: #555;
            }
        """)
        self.cat_filter_input.lineEdit().returnPressed.connect(self._on_cat_filter_apply)
        self.cat_filter_input.activated.connect(self._on_cat_filter_activated)
        
        # 右键菜单：自动粘贴并智能格式化
        self.cat_filter_input.lineEdit().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.cat_filter_input.lineEdit().customContextMenuRequested.connect(self._on_cat_filter_right_click)
        self.toolbar.addWidget(self.cat_filter_input)

        cat_query_btn = QPushButton("过滤")
        cat_query_btn.setToolTip("按板块名称过滤左侧股票列表")
        cat_query_btn.setFixedWidth(40)
        cat_query_btn.clicked.connect(self._on_cat_filter_apply)
        self.toolbar.addWidget(cat_query_btn)

        cat_clear_btn = QPushButton("清空")
        cat_clear_btn.setToolTip("清空板块过滤，还原列表")
        cat_clear_btn.setFixedWidth(40)
        cat_clear_btn.clicked.connect(self._on_cat_filter_clear)
        self.toolbar.addWidget(cat_clear_btn)


        # --- 添加右侧 Reset 按钮 ---
        # spacer = QWidget()        # 占位伸缩
        # spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        # self.toolbar.addWidget(spacer)  # 占满中间空间，把后面的按钮推到右边

        spacer = QWidget()
        spacer.setFixedWidth(20)
        self.toolbar.addWidget(spacer)

        self.cb_show_signals = QCheckBox("信号")
        self.cb_show_signals.setToolTip("显示后台交易日志的买卖信号标记")
        self.show_signals = getattr(self, 'show_signals', False)
        self.cb_show_signals.setChecked(self.show_signals)
        self.cb_show_signals.stateChanged.connect(self._on_toggle_signals)
        self.toolbar.addWidget(self.cb_show_signals)

        self.cb_show_pdays = QCheckBox("突破")  #突破天数
        self.cb_show_pdays.setToolTip("显示平台突破的主升天数标记")
        self.cb_show_pdays.setChecked(getattr(self, 'show_pdays', True))
        self.cb_show_pdays.stateChanged.connect(self._on_toggle_pdays)
        self.toolbar.addWidget(self.cb_show_pdays)

        self.cb_show_breakout_lines = QCheckBox("支撑线")
        self.cb_show_breakout_lines.setToolTip("显示突破收盘价的水平延长支撑压力线及最右侧价格标签")
        self.cb_show_breakout_lines.setChecked(getattr(self, 'show_breakout_lines', True))
        self.cb_show_breakout_lines.stateChanged.connect(self._on_toggle_breakout_lines)
        self.toolbar.addWidget(self.cb_show_breakout_lines)

        reset_btn = QPushButton("Reset")
        reset_btn.clicked.connect(self._reset_kline_view)
        self.toolbar.addWidget(reset_btn)

    def _on_toggle_signals(self, state):
        self.show_signals = self.cb_show_signals.isChecked()
        self._save_visualizer_config()
        if not self.show_signals:
            if hasattr(self, 'signal_overlay'):
                self.signal_overlay.clear(target='kline')
                self.signal_overlay.clear(target='tick')
        else:
            try:
                self._hist_df_cache = self.logger.get_signal_history_df()
                self._hist_df_last_load = time.time()
            except Exception as e:
                logger.error(f"Failed to load signal history on toggle: {e}")
                
        if hasattr(self, 'current_code') and hasattr(self, 'day_df') and not self.day_df.empty:
            self._capture_view_state()
            self._force_keep_view_state = True
            try:
                self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', None), force=True)
            finally:
                if hasattr(self, '_force_keep_view_state'):
                    delattr(self, '_force_keep_view_state')

    def _on_toggle_pdays(self, state):
        self.show_pdays = self.cb_show_pdays.isChecked()
        self._save_visualizer_config()
        if hasattr(self, 'current_code') and hasattr(self, 'day_df') and not self.day_df.empty:
            self._capture_view_state()
            self._force_keep_view_state = True
            try:
                self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', None), force=True)
            finally:
                if hasattr(self, '_force_keep_view_state'):
                    delattr(self, '_force_keep_view_state')

    def _on_toggle_breakout_lines(self, state):
        self.show_breakout_lines = self.cb_show_breakout_lines.isChecked()
        self._save_visualizer_config()
        if hasattr(self, 'current_code') and hasattr(self, 'day_df') and not self.day_df.empty:
            self._capture_view_state()
            self._force_keep_view_state = True
            try:
                self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', None), force=True)
            finally:
                if hasattr(self, '_force_keep_view_state'):
                    delattr(self, '_force_keep_view_state')

    def on_real_time_toggled(self, state):
        self.realtime = bool(state)
        # 当前时间是否在交易时段
        is_work_time = cct.get_work_time_duration()

        if self.realtime and self.current_code and is_work_time or self._debug_realtime:
            self._start_realtime_process(self.current_code)
        else:
            self._stop_realtime_process()
            # 清理今天的数据（保留历史日 K）
            if not self.day_df.empty and cct.get_work_time_duration():
                today_str = pd.Timestamp.today().strftime('%Y-%m-%d')
                self.day_df = self.day_df[self.day_df.index < today_str]
                logger.info(f"[INFO] Real-time stopped, cleared today's:{today_str} data for {self.current_code}")

    def _on_search_code_jump(self):
        """处理搜索框回车：支持 6 位代码或中文名称跳转"""
        raw_input = self.code_search_input.text().strip()
        if not raw_input:
            return
        
        self._search_code = raw_input
        # 判断是否包含中文
        is_name_search = any('\u4e00' <= char <= '\u9fa5' for char in raw_input)
        
        found_row = -1
        target_code = ""
        
        if is_name_search:
            # --- 1. 名称搜索模式 ---
            # [OPTIMIZE] 采用字典反查
            target_code = ""
            if hasattr(self, 'code_name_map'):
                # 建立反向映射 (缓存策略)
                if not hasattr(self, '_name_to_code_map') or len(self._name_to_code_map) != len(self.code_name_map):
                    self._name_to_code_map = {v: k for k, v in self.code_name_map.items()}
                
                target_code = self._name_to_code_map.get(raw_input, "")
                
                if not target_code:
                    # 🚀 [NEW] 支持模糊搜索 (例如 "天智航" -> "天智航U")
                    # 优先匹配以 raw_input 开头的名称
                    for c, n in self.code_name_map.items():
                        if n.startswith(raw_input):
                            target_code = c
                            break
                    # 兜底匹配包含 raw_input 的名称
                    if not target_code:
                        for c, n in self.code_name_map.items():
                            if raw_input in n:
                                target_code = c
                                break
            
            # 尝试定位行
            if target_code and hasattr(self, '_table_item_map'):
                temp_row = self._table_item_map.get(target_code, -1)
                if temp_row >= 0:
                    # [FIX] 验证索引有效性 (防止由于排序导致的映射过期)
                    check_item = self.stock_table.item(temp_row, 0)
                    if check_item:
                        check_code = check_item.data(Qt.ItemDataRole.UserRole) or check_item.text()
                        if str(check_code).zfill(6) == target_code:
                            found_row = temp_row
            
            # 如果字典没查到，降级到线性搜索
            if found_row == -1 and not target_code:
                name_col = -1
                if hasattr(self, 'headers'):
                    try: name_col = self.headers.index('name')
                    except ValueError: pass
                
                if name_col >= 0:
                    for row in range(self.stock_table.rowCount()):
                        name_item = self.stock_table.item(row, name_col)
                        if name_item:
                            text = name_item.text().strip()
                            if raw_input in text: # [NEW] 支持模糊匹配
                                found_row = row
                                break
        else:
            # --- 2. 代码搜索模式 ---
            code = raw_input.zfill(6)
            target_code = code
            # [OPTIMIZE] 直接使用 1.4 版本的 _table_item_map 索引
            if hasattr(self, '_table_item_map'):
                temp_row = self._table_item_map.get(code, -1)
                if temp_row >= 0:
                    # [FIX] 验证索引有效性 (防止由于排序导致的映射过期)
                    check_item = self.stock_table.item(temp_row, 0)
                    if check_item:
                        check_code = check_item.data(Qt.ItemDataRole.UserRole) or check_item.text()
                        if str(check_code).zfill(6) == code:
                            found_row = temp_row
            
            # 兜底线性搜索
            if found_row == -1:
                for row in range(self.stock_table.rowCount()):
                    item = self.stock_table.item(row, 0)
                    if item:
                        item_code = item.data(Qt.ItemDataRole.UserRole) or item.text()
                        if str(item_code).zfill(6) == code:
                            found_row = row
                            break
        
        # 执行跳转或直接加载
        if found_row >= 0:
            # 找到匹配行 - 选中并滚动到可见
            self.stock_table.setCurrentCell(found_row, 0)
            self.stock_table.scrollToItem(self.stock_table.item(found_row, 0))
            # 提取真实代码加载
            code_item = self.stock_table.item(found_row, 0)
            final_code = code_item.data(Qt.ItemDataRole.UserRole) or code_item.text()
            self.load_stock_by_code(str(final_code).zfill(6))
            self.show_status_message(f"✅ 跳转到: {raw_input}", 3000)
        elif target_code:
            # 表中未找到，但有目标代码，直接加载
            self.load_stock_by_code(str(target_code).zfill(6))
            self.show_status_message(f"🚀 直接加载: {raw_input} ({target_code})", 3000)
        else:
            self.show_status_message(f"❌ 未找到匹配: {raw_input[:10]}", 3000)
            logger.error(f"❌ 未找到匹配: {raw_input}")

    def _on_search_input_right_click(self, pos):
        """搜索框右键菜单：自动粘贴并智能提取代码或名称"""
        
        # 获取剪贴板内容
        clipboard = QApplication.clipboard()
        text = clipboard.text().strip()
        
        if not text:
            self.show_status_message("📋 剪贴板为空", 2000)
            return
        
        # 1. 优先提取 6 位连续数字（股票代码标准格式）
        matches = re.findall(r'\d{6}', text)
        if matches:
            result = matches[0]
        else:
            # 2. [NEW] 尝试提取中文名称（例如从“天智航(301106)”或单独的“天智航”中提取）
            name_matches = re.findall(r'[\u4e00-\u9fa5]+', text)
            if name_matches:
                result = name_matches[0]
            else:
                # 3. 尝试提取所有数字并取前6位（非标格式代码兜底）
                digits = re.sub(r'\D', '', text)[:6]
                if len(digits) >= 1:
                    result = digits.zfill(6)
                else:
                    # 4. 最终兜底：原样截取前10位（可能是拼音缩写等）
                    result = text[:10]
        
        # 设置到输入框（textChanged 会触发 2 秒延迟自动执行）
        self.code_search_input.setText(result)
        self.code_search_input.setFocus()  # 获取焦点，方便用户立即按 Enter 或查看结果

    def _on_search_text_changed(self, text):
        """输入框文本变化时重启延迟定时器（2秒后自动执行）"""
        # 如果输入为空，停止定时器
        if not text.strip():
            self._search_debounce_timer.stop()
            return
        # 重启2秒定时器（每次输入都重置）
        self._search_debounce_timer.stop()
        self._search_debounce_timer.start(2000)  # 2秒延迟

    def _on_cat_filter_right_click(self, pos):
        """板块过滤框右键：自动粘贴剪贴板内容并智能格式化为 category.str.contains("xxx") 查询"""
        clipboard = QApplication.clipboard()
        text = clipboard.text().strip()
        if not text:
            self.show_status_message("📋 剪贴板为空", 2000)
            return

        # 1. 如果本身已经是完整的查询表达式或包含 contains / 查询操作符，直接原样使用
        query_ops = ['.str.contains', 'category.', 'index.', '>', '<', '==', '!=', '>=', '<=', ' and ', ' or ', ' & ', ' | ']
        if any(op in text for op in query_ops):
            fmt = text
        # 2. 如果是6位数字，转为代码过滤
        elif text.isdigit() and len(text) == 6:
            fmt = f'index.str.contains("^{text}")'
        else:
            # 3. 剥离外层包裹符号和前缀，提取板块/概念词（允许数字/英文开头，如 "6G概念", "5G", "CPO概念", "AI手机"）
            cleaned = re.sub(r'^[【\["“\'`\s]+|[】\]"”\'`\s]+$', '', text)
            cleaned = re.sub(r'^(?:所属)?(?:概念|板块|行业)[:：\s]+', '', cleaned).strip()
            matches = re.findall(r'[\u4e00-\u9fa5A-Za-z0-9\-\(\)（）/]+', cleaned)
            if matches:
                fmt = f'category.str.contains("{matches[0]}")'
            else:
                fmt = text  # 原样

        self.cat_filter_input.setCurrentText(fmt)
        self.cat_filter_input.setFocus()
        # 立即触发过滤
        self._on_cat_filter_apply()

    def _scroll_cat_filter_to_left(self):
        """确保板块过滤输入框优先显示最左侧内容，光标归零"""
        if hasattr(self, 'cat_filter_input') and self.cat_filter_input:
            le = self.cat_filter_input.lineEdit()
            if le:
                le.setCursorPosition(0)
                le.deselect()

    def _on_cat_filter_activated(self, index):
        """用户在板块过滤下拉框选择了某一项"""
        q = self.cat_filter_input.itemData(index)
        if q:
            self.cat_filter_input.setCurrentText(q)
            # self._scroll_cat_filter_to_left()
            self._on_cat_filter_apply()

    def _on_cat_filter_apply(self):
        """执行板块过滤：快速路径用 setRowHidden，不重建行"""
        keyword = self.cat_filter_input.currentText().strip()
        if not keyword:
            self._on_cat_filter_clear()
            return
        try:
            df = self.df_all if hasattr(self, 'df_all') and not self.df_all.empty else pd.DataFrame()
            if df.empty:
                self.show_status_message("⚠️ 当前无数据", 2000)
                return

            # 构建过滤条件
            if '.str.contains' in keyword or '==' in keyword or '>' in keyword or '<' in keyword:
                query_str = keyword
            else:
                if 'category' in df.columns:
                    query_str = f'category.str.contains("{keyword}", case=False, regex=False, na=False)'
                else:
                    query_str = keyword

            # [ROBUSTNESS] 自动为 contains 注入 case=False, regex=False, na=False，根治带括号/空格概念过滤失败的问题
            if '.str.contains(' in query_str and 'regex=' not in query_str:
                query_str = re.sub(r'\.str\.contains\((["\'])(.*?)\1\s*\)', r'.str.contains(\1\2\1, case=False, regex=False, na=False)', query_str)

            from stock_logic_utils import ensure_parentheses_balanced
            final_query = ensure_parentheses_balanced(query_str)
            
            if query_engine:
                matched = query_engine.execute(df, final_query)
            else:
                matched = df.query(final_query)
            if matched.empty:
                self.show_status_message(f"❌ 未找到匹配: {len(matched)}", 3000)
                logger.error(f"❌ 未找到匹配: {keyword}")
                return

            # ⚡ 快速路径：使用 setRowHidden 而非完整重建
            col_key = 'code' if 'code' in matched.columns else None
            matched_codes = set(matched[col_key].astype(str)) if col_key else set(matched.index.astype(str))
            self._cat_filter_visible_codes = matched_codes

            if hasattr(self, '_table_item_map') and self._table_item_map:
                self.stock_table.setUpdatesEnabled(False)
                for code, row_idx in self._table_item_map.items():
                    self.stock_table.setRowHidden(row_idx, code not in matched_codes)
                self.stock_table.setUpdatesEnabled(True)

            self.update_bottom_stats()
            self.show_status_message(f"🏷️ 过滤成功: 共 {len(matched)} 只", 5000)

            # ⭐ [NEW] 自动保存成功的查询到 history5 (如果不在列表中)
            try:
                exists = False
                for i in range(self.cat_filter_input.count()):
                    if self.cat_filter_input.itemData(i) == keyword:
                        exists = True
                        break
                if not exists:
                    from history_manager import quick_save_specific_history
                    if quick_save_specific_history(keyword, "history5"):
                        self.load_cat_filter_history5()
            except Exception as e:
                logger.debug(f"自动保存过滤历史失败: {e}")

        except Exception as e:
            logger.error(f"板块过滤失败: {e}")
            self.show_status_message(f"❌ 过滤出错: {e}", 3000)
        # finally:
        #     self._scroll_cat_filter_to_left()

    def _on_cat_filter_clear(self):
        """清空板块过滤，快速路径：un-hide 所有行"""
        if hasattr(self, 'cat_filter_input'):
            self.cat_filter_input.clearEditText()
        self._cat_filter_visible_codes = None
        # ⚡ 只 un-hide，不重建，O(n) 极速
        if hasattr(self, 'stock_table') and self.stock_table:
            self.stock_table.setUpdatesEnabled(False)
            for row_idx in range(self.stock_table.rowCount()):
                self.stock_table.setRowHidden(row_idx, False)
            self.stock_table.setUpdatesEnabled(True)
        self.update_bottom_stats()
        self.show_status_message("✅ 已清空板块过滤", 2000)



    def _init_signal_message_box(self):
        """初始化信号消息盒子"""
        if not SIGNAL_QUEUE_AVAILABLE:
            return

        # 添加到工具栏 (放在"实时数据" toggle 后面)
        # 找到包含 '实时数据' 的工具栏
        # 注意: self.toolbar_actions 包含 action 对象

        # 这里创建一个新的工具栏按钮
        self.signal_badge_action = QAction("📬 信号(0)", self)
        self.signal_badge_action.triggered.connect(self._show_signal_box)
        # self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.toolbar) # 已经在 _init_toolbar 中添加
        self.toolbar.addAction(self.signal_badge_action)

        self.signal_box_dialog = SignalBoxDialog(self)

        # 快捷键 Alt+Q 已在 _init_global_shortcuts 中统一注册
        # self.signal_shortcut = QShortcut(QKeySequence("Alt+Q"), self)
        # self.signal_shortcut.activated.connect(self._show_signal_box)
        
        # 定时更新徽章 (可选,或者在 push 时触发信号)
        self.signal_timer = QTimer(self)
        self.signal_timer.timeout.connect(self._update_signal_badge)
        self.signal_timer.start(2000) # 每2秒检查一次

    def _show_signal_box(self):
        if hasattr(self, 'signal_box_dialog'):
            if self.signal_box_dialog.isVisible():
                self.signal_box_dialog.hide()
            else:
                # 同步主题
                self.signal_box_dialog.apply_theme(self.qt_theme)
                self.signal_box_dialog.refresh()
                self.signal_box_dialog.show()
                self.signal_box_dialog.raise_()
                self.signal_box_dialog.activateWindow()

     # 安全折叠 filter
    # def collapse_filter(self):
    #     sizes = self.main_splitter.sizes()
    #     logger.info(f'collapse_filter sizes: {len(sizes)}')
    #     # if len(sizes) > 2:
    #     sizes[2] = 0
    #     self.main_splitter.setSizes(sizes)

    # 安全展开 filter
    # def expand_filter(self, width=250):
    #     sizes = self.main_splitter.sizes()
    #     logger.info(f'expand_filter sizes: {len(sizes)}')
    #     sizes[2] = width
    #     self.main_splitter.setSizes(sizes)

    # def toggle_filter(self):
    #     sizes = self.main_splitter.sizes()
    #     if sizes[2] == 0:
    #         self.expand_filter(250)
    #     else:
    #         self.collapse_filter()

    def _show_filter_panel(self):
        """
        切换 Filter 面板显示状态：
        - 如果当前可见，则关闭
        - 如果当前隐藏，则打开
        - 内部通过 toggle_filter_panel 控制实际显示/隐藏
        """
        if not hasattr(self, 'filter_panel'):
            return

        sizes = self.main_splitter.sizes()
        # 当前是否可见
        is_presently_visible = True if sizes[2] > 0 else False

        # 切换状态
        if is_presently_visible:
            # 隐藏 Filter
            self.toggle_filter_panel(False)
            self.filter_action.setChecked(False)
        else:
            # 打开 Filter
            self.toggle_filter_panel(True)
            self.filter_action.setChecked(True)

    def _update_signal_badge(self):
        if hasattr(self, 'signal_box_dialog') and self.signal_box_dialog._queue_mgr:
            signals = self.signal_box_dialog._queue_mgr.get_top()
            count = len(signals)
            self.signal_badge_action.setText(f"📬 信号({count})")

            # 检查是否有新信号并播报 (语音播报逻辑)
            if not signals: return

            # ⭐ CHECK MUTE STATE (Global / Hotlist Control)
            if hasattr(self, 'hotlist_panel') and self.hotlist_panel._voice_paused:
                return

            # ⚡ [OPTIMIZATION] 语音去重缓存，避免重复播报
            if not hasattr(self, '_spoken_cache'): 
                self._spoken_cache = set()
                self._last_spoken_clean_time = 0
            
            now = time.time()
            if now - self._last_spoken_clean_time > 300: # 每5分钟清理一次缓存
                self._spoken_cache.clear()
                self._last_spoken_clean_time = now

            count_spoken = 0
            for msg in signals[:5]: # 前5条
                # 仅播报 High Priority (<100)
                if msg.priority < 100: # 放宽限制
                    # 去重键: 代码 + 类型 + 分钟级时间戳 (同一分钟内不重复报)
                    dedup_key = (msg.code, msg.signal_type, msg.timestamp[:16]) 
                    if dedup_key in self._spoken_cache:
                        continue
                        
                    strategy_name = msg.signal_type
                    if strategy_name == "HOT_WATCH": strategy_name = "热点"
                    elif strategy_name == "CONSOLIDATION": strategy_name = "蓄势"
                    elif strategy_name == "SUDDEN_LAUNCH": strategy_name = "突发"
                    
                    # ⚡ [REMOVED] 已重构：统一由信号日志面板 log_added 驱动语音播报
                    # 避免重复播报
                    pass
                    # if hasattr(self, 'voice_thread') and self.voice_thread:
                    #     self.voice_thread.speak(text)
                    
                    self._spoken_cache.add(dedup_key)
                    count_spoken += 1
            
            if count_spoken > 0:
                logger.debug(f"Voice broadcast {count_spoken} signals (deduplicated)")

    def _on_strategy_changed(self, index: int) -> None:
        """
        处理策略选择器变更

        策略组合:
        - 0: 回调MA5策略
        - 1: 决策引擎
        - 2: 全策略(含监理)
        """
        from strategy_controller import StrategyController
        strategy_map = {
            0: [StrategyController.STRATEGY_PULLBACK_MA5],
            1: [StrategyController.STRATEGY_DECISION_ENGINE],
            2: [StrategyController.STRATEGY_PULLBACK_MA5,
                StrategyController.STRATEGY_DECISION_ENGINE,
                StrategyController.STRATEGY_SUPERVISOR,
                StrategyController.STRATEGY_STRONG_CONSOLIDATION,
                StrategyController.STRATEGY_SUDDEN_LAUNCH],
        }

        selected_strategies = strategy_map.get(index, [])

        # 更新策略控制器的启用状态
        all_strategies = [
            StrategyController.STRATEGY_PULLBACK_MA5,
            StrategyController.STRATEGY_DECISION_ENGINE,
            StrategyController.STRATEGY_SUPERVISOR,
            StrategyController.STRATEGY_STRONG_CONSOLIDATION,
            StrategyController.STRATEGY_SUDDEN_LAUNCH,
        ]

        for strat in all_strategies:
            if strat in selected_strategies:
                self.strategy_controller.enable_strategy(strat)
            else:
                self.strategy_controller.disable_strategy(strat)

        # 更新决策面板状态显示
        enabled_list = self.strategy_controller.get_enabled_strategies()
        status_text = f"策略: {', '.join(enabled_list)}"
        self.decision_label.setText(f"🎯 {status_text}")

        # 如果当前有加载的股票,自动刷新信号
        if self.current_code and not self.day_df.empty:
            self._refresh_strategy_signals()

        logger.info(f"[策略选择器] 切换到组合 {index}, 启用策略: {enabled_list}")

    def _refresh_strategy_signals(self) -> None:
        """刷新当前股票的策略信号显示"""
        if not self.current_code or self.day_df.empty:
            return

        try:
            # 重新生成信号
            signals = self.strategy_controller.evaluate_historical_signals(
                self.current_code, self.day_df
            )

            # 更新信号覆盖层
            if hasattr(self, 'signal_overlay') and self.signal_overlay:
                link_date = self.active_time_linkage.get('timestamp') if hasattr(self, 'active_time_linkage') else None
                self.signal_overlay.update_signals(signals, target='kline', day_df=self.day_df, linkage_date=link_date)

            logger.info(f"[刷新信号] {self.current_code} 生成 {len(signals)} 个信号")
        except Exception as e:
            logger.error(f"[刷新信号] 失败: {e}")


    def show_supervision_details(self):
        """显示监理详细信息"""
        if not hasattr(self, 'current_supervision_data') or not self.current_supervision_data:
            QMessageBox.information(self, "监理详情", "暂无监理数据。请稍候或检查策略服务是否运行。")
            return

        data = self.current_supervision_data

        # 优先显示点击的信号详情
        if hasattr(self, 'active_signal_context') and self.active_signal_context:
            ctx = self.active_signal_context
            if ctx.get('code') == self.current_code:
                # 覆盖或追加最近信号详情
                data['last_action'] = "SIGNAL LOG"
                data['last_reason'] = ctx.get('message', 'N/A')
                data['shadow_info'] = ctx.get('pattern', 'N/A')

        # 构建 HTML 内容
        content = f"""
        <h3>🛡️ 实时策略监理报告</h3>
        <hr>
        <p><b>股票代码:</b> {self.current_code}</p>
        <br>
        <table border="0" cellpadding="4">
            <tr>
                <td><b>市场胜率 (Win Rate):</b></td>
                <td><span style="color: {'red' if data.get('market_win_rate',0) > 50 else 'green'};">{data.get('market_win_rate', 0):.1f}%</span></td>
            </tr>
            <tr>
                <td><b>当前连亏 (Loss Streak):</b></td>
                <td>{data.get('loss_streak', 0)}</td>
            </tr>
            <tr>
                <td><b>VWAP 偏离:</b></td>
                <td>{data.get('vwap_bias', 0):+.2f}%</td>
            </tr>
        </table>
        <hr>
        <h4>🔎 信号详情 (点击来源)</h4>
        <p><b>模式:</b> {data.get('shadow_info', 'N/A')}</p>
        <p><b>消息:</b> {data.get('last_reason', 'N/A')}</p>
        """

        msg = QMessageBox(self)
        msg.setWindowTitle(f"监理详情 - {self.current_code}")
        msg.setTextFormat(Qt.TextFormat.RichText)
        msg.setText(content)
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.exec()

    def show_comprehensive_briefing(self):
        """[⭐极限弹窗] 一键显示综合研报信息 (复用模式)"""
        if not self.current_code: return

        # 窗口复用与空格键关闭逻辑
        if hasattr(self, '_briefing_dlg') and self._briefing_dlg is not None:
            try:
                if self._briefing_dlg.isVisible():
                    # 如果当前可见且是同一只股票，则关闭它（实现空格键开关Toggle）
                    if self.current_code in self._briefing_dlg.windowTitle():
                        self._briefing_dlg.close()
                        return
                    else:
                        # 换了股票，则更新内容并置顶
                        self._briefing_dlg.raise_()
                        self._briefing_dlg.activateWindow()
                        self._update_briefing_content(self._briefing_dlg)
                        return
            except RuntimeError:
                pass  # 窗口已被删除

        # 创建新窗口
        briefing = self._generate_briefing_html()
        dlg = ScrollableMsgBox(f"📈 综合简报 - {self.current_code}", briefing, self)
        self._briefing_dlg = dlg
        dlg.show()  # 使用 show() 而不是 exec() 以允许复用

    def _update_briefing_content(self, dlg):
        """更新简报窗口内容"""
        briefing = self._generate_briefing_html()
        dlg.setWindowTitle(f"📈 综合简报 - {self.current_code}")
        if hasattr(dlg, 'content_label'):
            dlg.content_label.setText(briefing)

    def _generate_briefing_html(self):
        """生成简报HTML内容"""
        # 1. 基础个股信息并用 df_all 补齐
        info = self.code_info_map.get(self.current_code)
        if info is None and len(self.current_code) > 6:
            info = self.code_info_map.get(self.current_code[-6:])
        info = dict(info or {})

        # 从 df_all 寻找对应个股数据行进行补全对齐
        crow = None
        if not self.df_all.empty:
            search_code = self.current_code
            if search_code in self.df_all.index:
                crow = self.df_all.loc[search_code]
            else:
                sc = search_code[-6:] if len(search_code) > 6 else search_code
                if sc in self.df_all.index:
                    crow = self.df_all.loc[sc]
                elif 'code' in self.df_all.columns:
                    mask = self.df_all['code'] == sc
                    if mask.any():
                        crow = self.df_all[mask].iloc[0]

        if crow is not None:
            # 补全股票名称
            if 'name' in crow and pd.notna(crow['name']) and not info.get('name'):
                info['name'] = str(crow['name'])
            # 补全全场排名
            for rank_k in ['Rank', 'rank', '排名']:
                if rank_k in crow and pd.notna(crow[rank_k]):
                    info['Rank'] = str(crow[rank_k])
                    break
            # 补全昨日胜率
            for win_k in ['win', 'win_rate', '胜率']:
                if win_k in crow and pd.notna(crow[win_k]):
                    info['win'] = str(crow[win_k])
                    break
            # 补全涨幅 (percent)
            for pct_k in ['percent', 'pct', '涨幅', 'change_percent']:
                if pct_k in crow and pd.notna(crow[pct_k]):
                    try:
                        info['percent'] = f"{float(crow[pct_k]):.2f}"
                    except ValueError:
                        info['percent'] = str(crow[pct_k])
                    break

        # 进一步地，如果 percent 未能获得或为0，可通过 day_df/tick_df 计算当日实时涨幅
        if 'percent' not in info or not info['percent'] or info['percent'] == '0.00':
            last_price = None
            pre_close = None
            if hasattr(self, 'tick_df') and self.tick_df is not None and not self.tick_df.empty:
                last_price = float(self.tick_df['close'].iloc[-1])
                if 'llastp' in self.tick_df.columns and self.tick_df['llastp'].iloc[-1] > 0:
                    pre_close = self.tick_df['llastp'].iloc[-1]
                elif 'pre_close' in self.tick_df.columns and self.tick_df['pre_close'].iloc[-1] > 0:
                    pre_close = self.tick_df['pre_close'].iloc[-1]
            
            if pre_close is None and hasattr(self, 'day_df') and self.day_df is not None and len(self.day_df) >= 2:
                pre_close = float(self.day_df['close'].iloc[-2])
            
            if last_price is None and hasattr(self, 'day_df') and self.day_df is not None and not self.day_df.empty:
                last_price = float(self.day_df['close'].iloc[-1])
                
            if last_price is not None and pre_close is not None and pre_close > 0:
                pct = (last_price - pre_close) / pre_close * 100
                info['percent'] = f"{pct:.2f}"

        # 确定涨幅百分比颜色和格式
        pct_str = "0.00"
        pct_color = "white"
        if 'percent' in info and info['percent'] != 'N/A':
            try:
                pct_float = float(info['percent'])
                pct_str = f"{pct_float:+.2f}"
                pct_color = '#FF4444' if pct_float > 0 else ('#00FF00' if pct_float < 0 else 'white')
            except ValueError:
                pct_str = str(info['percent'])
                pct_color = 'white'

        # 2. 策略监理信息
        sup = getattr(self, 'current_supervision_data', {})

        # 3. 影子决策 (优先使用已缓存的最新决策，其次即时计算)
        shadow = getattr(self, 'last_shadow_decision', None)
        if shadow is None and hasattr(self, 'day_df') and hasattr(self, 'tick_df') and self.tick_df is not None and not self.tick_df.empty:
            shadow = self._run_realtime_strategy(self.current_code, self.day_df, self.tick_df)

        mwr = sup.get('market_win_rate', 0)
        m_color = "#FF4500" if mwr > 50 else "#32CD32"

        briefing = f"""
        <div style='font-family: Microsoft YaHei;'>
            <h2 style='color: #FFD700;'>📊 {self.current_code} 综合实战简报</h2>
            <hr>
            <table width='100%' border='0'>
                <tr>
                    <td><b>个股名称:</b> {info.get('name','N/A')}</td>
                    <td><b>全场排名:</b> <span style='color: yellow;'>{info.get('Rank','N/A')}</span></td>
                </tr>
                <tr>
                    <td><b>当日涨幅:</b> <span style='color: {pct_color}; font-weight: bold;'>{pct_str}%</span></td>
                    <td><b>昨日胜率:</b> <span style='color: yellow;'>{info.get('win','N/A')}</span></td>
                </tr>
            </table>

            <h3 style='border-bottom: 1px solid #555;'>🛡️ 监理与风控</h3>
            <p><b>市场热度:</b> <span style='color: {m_color}; font-weight: bold;'>{mwr:.1f}% Win Rate</span></p>
            <p><b>账户连亏:</b> <span style='color: orange;'>{sup.get('loss_streak', 0)} 次</span></p>
            <p><b>价量偏离:</b> {sup.get('vwap_bias', 0):+.2f}% (VWAP Bias)</p>

            <h3 style='border-bottom: 1px solid #555;'>🤖 实时策略影子评分</h3>
        """

        if shadow:
            briefing += f"""
            <p><b>影子动作:</b> <span style='color: red; font-size: 14pt; font-weight: bold;'>{shadow.get('action', '持仓待定')}</span></p>
            <p><b>逻辑考量:</b> <span style='color: red;'>{shadow.get('reason', '无明确触发')}</span></p>
            <div style='background: #333; padding: 5px; border-radius: 3px;'>
                <b>核心指标快照:</b><br>
                {" ".join([f"• {k}: {v if not isinstance(v,float) else f'{v:.2f}'}" for k,v in shadow.get('debug',{}).items() if k!='indicators'])}
            </div>
            """
        else:
            briefing += "<p>暂无影子决策数据 (等待行情更新或检查数据源)</p>"

        briefing += """
            <hr>
            <p style='font-size: 9pt; color: #888;'>[快捷键提示] Space: 综述 | S: 监理 | R: 重置视图 | T: 模拟开关</p>
        </div>
        """
        return briefing

    # def _start_realtime_process(self, code):
    #     # 停止旧进程
    #     if self.realtime_process and self.realtime_process.is_alive():
    #         self.realtime_process.terminate()
    #         self.realtime_process.join()

    #     # 启动新进程
    #     self.realtime_process = Process(
    #         target=realtime_worker_process,
    #         args=(code, self.realtime_queue,self.stop_flag,self.log_level,self._debug_realtime),
    #         daemon=False
    #     )
    #     self.realtime_process.start()

    def _start_realtime_process(self, code):
        """常驻进程模式启动/更新实时任务"""
        # 1. 检查缓存 (超过 duration_sleep_time 就获取一次新的)
        now = time.time()
        limit = getattr(cct.CFG, 'duration_sleep_time', 10)
        cached = self._tick_cache.get(code)
        
        if cached and (now - cached['ts']) < limit:
            logger.debug(f"[RT] Cache HIT for {code} (age: {now - cached['ts']:.1f}s)")
            
            # ⭐ [NEW] 如果已经有 tick 但没有 bar，先生成并补齐，为 DataLoader 后续原子渲染做准备
            if cached.get('tick_df') is not None and cached.get('today_bar') is None:
                today_bar = tick_to_daily_bar(cached['tick_df'])
                cached['today_bar'] = today_bar
                self._tick_cache[code] = cached
                logger.debug(f"[RT] Pre-calculated today_bar for {code} from cache.")

            # 虽然有缓存，但如果常驻进程没跑，还是得启动它以便后续更新
            if self.realtime_process and self.realtime_process.is_alive():
                 # 发送到任务队列，让进程在后台慢慢更新
                 self.realtime_task_queue.put(code)
                 return

        # 2. 确保常驻进程在运行
        if not self.realtime_process or not self.realtime_process.is_alive():
            logger.info("[RealtimeProcess] Starting persistent worker...")
            # 重置 stop_flag (专用)
            self.rt_worker_stop_flag.value = True
            # 清空旧任务
            while not self.realtime_task_queue.empty():
                try: self.realtime_task_queue.get_nowait()
                except: break
                
            self.realtime_process = threading.Thread(
                target=realtime_worker_process,
                args=(self.realtime_task_queue, self.realtime_queue, self.rt_worker_stop_flag, self.log_level, self._debug_realtime, None, self.sina),
                name="RealtimeUpdateWorkerThread",
                daemon=True
            )
            self.realtime_process.start()
            logger.info("✅ 实时数据更新线程已启动 (Resolved mp.Queue GIL Crash)")

        # 3. 发送新任务
        logger.debug(f"[RealtimeProcess] Switching task to {code}")
        self.realtime_task_queue.put(code)
        
        # ⭐ 4. 立即触发一次 UI 轮询，尝试捕捉随后产生的第一笔数据
        # QTimer.singleShot(1000, self._poll_realtime_queue)
        QTimer.singleShot(3000, self._poll_realtime_queue)  # 双重保险，由于 network 可能有延迟


    def _stop_realtime_process(self, timeout=2.0):
        """[STABILITY] 安全停止实时数据线程，确保 Join 成功，防止退出时 Access Violation"""
        if self.realtime_process and self.realtime_process.is_alive():
            logger.debug("Stopping [RealtimeUpdateWorkerThread]...")
            self.rt_worker_stop_flag.value = False
            # 增加等待时间到 2s 以上，因为 worker 内部有 sleep(1) 或类似逻辑
            self.realtime_process.join(timeout=timeout)
            if self.realtime_process.is_alive():
                logger.warning(f"realtime_process still alive after {timeout}s, will be collected by daemon")
        self.realtime_process = None

    def _poll_realtime_queue(self):
        # 顺便清理不再运行的旧线程
        self._cleanup_garbage_threads()
        
        if not hasattr(self, "_closing") or getattr(self, "_closing", False):
            return  # 窗口正在关闭，不再处理队列

        updates_batch = {}  # key: code, value: (tick_df, today_bar)
        
        # 🔄 聚合本周轮所有更新，只保留最新的
        drain_deadline = time.perf_counter() + 0.004
        for _ in range(256):
            try:
                code, tick_df, today_bar = self.realtime_queue.get_nowait()
                updates_batch[code] = (tick_df, today_bar)
                if time.perf_counter() >= drain_deadline:
                    break
            except Empty:
                break
            except (EOFError, OSError):
                logger.warning("Realtime queue closed unexpectedly")
                break
            except Exception:
                logger.exception("Unexpected error in realtime queue")
                break

        # ⚡ 批量处理 GUI 更新
        if self.isVisible():
            for code, (tick_df, today_bar) in updates_batch.items():
                try:
                    self.on_realtime_update(code, tick_df, today_bar)
                    # 更新缓存
                    self._tick_cache[code] = {
                        'tick_df': tick_df,
                        'today_bar': today_bar,
                        'ts': time.time()
                    }
                except RuntimeError as e:
                    logger.warning(f"GUI update skipped: {e}")
                except Exception:
                    logger.exception(f"Error in on_realtime_update for {code}")
        
        # [NEW] 定时更新底部统计信息
        if self.isVisible():
            self.update_bottom_stats()
            
        # [NEW] 联动板块监控面板，推送最新 df_all
        if hasattr(self, 'sector_bidding_panel') and self.sector_bidding_panel is not None:
            if self.sector_bidding_panel.isVisible():
                if hasattr(self, "df_all") and not self.df_all.empty:
                    self.sector_bidding_panel.on_realtime_data_arrived(self.df_all)

    def update_bottom_stats(self):
        """[NEW] 汇总更新底部状态栏统计信息 (支持热点与跟单同步)"""
        try:
            # 1. 主列表计数 (左侧 df_all)
            market_count = len(self.df_all) if hasattr(self, 'df_all') else 0
            
            # 2. 热点与跟单计数 (从 HotlistPanel 获取)
            hot_count = 0
            follow_count = 0
            if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
                hot_count = len(self.hotlist_panel.items)
                follow_count = getattr(self.hotlist_panel, 'follow_count', 0)
            
            # 3. 筛选计数 (Filter Panel)
            filter_count = 0
            if hasattr(self, 'filter_tree') and self.filter_tree:
                filter_count = self.filter_tree.topLevelItemCount()
            
            # 4. 板块过滤计数 (新增)
            cat_filter_active = False
            filtered_count = 0
            if hasattr(self, 'cat_filter_input') and self.cat_filter_input:
                cat_filter_text = self.cat_filter_input.currentText().strip()
                if cat_filter_text:
                    cat_filter_active = True
                    # ⚡ 直接读取可见 code 集合，避免 rowCount() 含隐藏行
                    active_codes = getattr(self, '_cat_filter_visible_codes', None)
                    filtered_count = len(active_codes) if active_codes else 0

            # 5. 构造并更新文本
            # 仅显示非零项，或紧凑显示
            display_parts = []
            display_parts.append(f"📊 市场: {market_count}")
            # 热股大于0才显示醒目
            if hot_count > 0: display_parts.append(f"🔥 热股: {hot_count}")
            else: display_parts.append(f"热股: 0")
            
            if follow_count > 0: display_parts.append(f"📋 跟单: {follow_count}")
            
            # 筛选数 > 0 才显示
            if filter_count > 0: 
                display_parts.append(f"🔍 筛选: {filter_count}")

            # 过滤数激活才显示
            if cat_filter_active:
                display_parts.append(f"🏷️ 过滤: {filtered_count}")

            stats_txt = " | ".join(display_parts)
            
            if hasattr(self, 'stats_label'):
                # 只有在内容变化时才刷新 UI，减少绘图开销
                if self.stats_label.text() != stats_txt:
                    self.stats_label.setText(stats_txt)
        except Exception:
            # 这里的异常通常发生窗口关闭时，静默处理
            pass


    def show_status_message(self, message: str, timeout: int = 0):
        if not hasattr(self, "center_msg_label"):
            return

        if not message:
            self.center_msg_label.clear()
            self.center_msg_label.setVisible(False)
            return

        self.center_msg_label.setText(message)
        self.center_msg_label.setVisible(True)

        if timeout > 0:
            QTimer.singleShot(timeout, lambda: self.show_status_message(""))

    def show_status_message_nolimit(self, message, timeout=0):
        """
        ⭐ [NEW] 在底部中间显示状态消息 (替代原 StatusBar)
        Args:
            message (str): 要显示的消息内容。如果为空，则清空显示。
            timeout (int): 消息显示的持续时间（毫秒）。0 表示一直显示。
        """
        if not hasattr(self, 'center_msg_label'):
            return
            
        if not message:
            self.center_msg_label.clear()
            self.center_msg_label.setVisible(False) # Hiding it completely if empty
            return

        self.center_msg_label.setText(message)
        self.center_msg_label.setVisible(True)
        
        # 如果设置了超时，使用 QTimer 清除
        if timeout > 0:
            QTimer.singleShot(timeout, lambda: self.show_status_message(""))

    def _cleanup_garbage_threads(self):
        """清理线程回收站中已经结束运行的线程"""
        if not self.garbage_threads:
            return
            
        remaining = []
        for t in self.garbage_threads:
            if t.isFinished():
                # 线程已结束，可以安全释放 (由 Python GC 处理)
                logger.debug(f"[DataLoaderThread] Scavenged finished thread: {id(t)}")
                continue
            remaining.append(t)
        self.garbage_threads = remaining

    def apply_df_diff(self, df_diff, skip_table_request=False):
        """安全地应用增量更新到 df_all"""
        try:
            if df_diff is None or df_diff.empty:
                return False
            if self.df_all is None or self.df_all.empty:
                self.df_all = pd.DataFrame()
                self.df_cache = self.df_all
                threading.Thread(target=self._request_full_sync, daemon=True).start()
                return False
            
            # 💥 支持 MultiIndex 格式列 (如由 df.compare 产出)
            if isinstance(df_diff.columns, pd.MultiIndex):
                new_cols = {}
                for col in df_diff.columns:
                    if isinstance(col, tuple) and len(col) >= 2:
                        base_col, val_type = col[0], col[1]
                        if val_type == 'self':
                            new_cols[base_col] = df_diff[col]
                df_diff = pd.DataFrame(new_cols, index=df_diff.index)

            # 增删行列由全量包重建；差分不能安全补齐新行的慢字段。
            if (not df_diff.index.isin(self.df_all.index).all()
                    or not df_diff.columns.isin(self.df_all.columns).all()):
                self.df_all = pd.DataFrame()
                self.df_cache = self.df_all
                threading.Thread(target=self._request_full_sync, daemon=True).start()
                return False

            # 获取两个 DataFrame 共有的索引
            common_idx = self.df_all.index.intersection(df_diff.index)
            if len(common_idx) == 0:
                self.df_all = pd.DataFrame()
                self.df_cache = self.df_all
                threading.Thread(target=self._request_full_sync, daemon=True).start()
                return False
            
            for col in df_diff.columns:
                try:
                    # 只处理共有索引上的有效值
                    col_data = df_diff.loc[common_idx, col]
                    valid_mask = col_data.notna()
                    valid_indices = valid_mask[valid_mask].index
                    
                    if len(valid_indices) > 0:
                        self.df_all.loc[valid_indices, col] = df_diff.loc[valid_indices, col]
                except Exception as e:
                    raise ValueError(f"Column {col} update failed") from e
                    
            # ⚡ [OPTIMIZATION] 记录变更代码，交给节流器异步刷新
            changed_codes = set(df_diff.index.tolist())
            if skip_table_request:
                if not hasattr(self, '_pending_changed_codes') or self._pending_changed_codes is None:
                    self._pending_changed_codes = set()
                self._pending_changed_codes.update(changed_codes)
            else:
                self.update_df_all(self.df_all, changed_codes=changed_codes)

            # ⚡ [NEW] 推送数据给 Hotlist 后台线程 (Worker)
            if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
                self.hotlist_panel.push_market_data(self.df_all)
            return True
        except Exception as e:
            logger.error(f"[apply_df_diff] Error: {e}")
            self.df_all = pd.DataFrame()
            self.df_cache = self.df_all
            threading.Thread(target=self._request_full_sync, daemon=True).start()
            return False

    def _poll_command_queue(self):
        """轮询内部指令 Pipe (优化版：合并同轮重复切换)"""
        if hasattr(self, 'stop_flag') and self.stop_flag and not self.stop_flag.value:
            logger.info("[Visualizer] Stop flag detected (False), initiating self-destruct...")
            try:
                self.save_splitter_state()
                self.save_window_position_qt_visual(self, "trade_visualizer")
                if hasattr(self, 'kline_detail_win') and self.kline_detail_win:
                    self.save_window_position_qt(self.kline_detail_win, "kline_detail_window")
                logger.info("[Visualizer] 自毁前同步保存窗口及分割器状态成功。")
            except Exception as e:
                logger.error(f"[Visualizer] 自毁保存状态失败: {e}")
            self.close()
            QApplication.quit()
            return

        if not hasattr(self, 'command_conn') or not self.command_conn:
            return

        # ⭐ [BATCH] 本轮 poll 周期内的指令暂存：只保留最后一条生效的切换类指令
        last_switch_payload = None
        last_link_payload = None

        # ⭐ [ANTIGRAVITY FIX] 防止指令风暴导致 UI 挂起：单次轮询最多处理 N 条指令，确保 UI 线程呼吸
        max_commands_per_poll = 15
        commands_count = 0
        
        self._is_processing_ipc = True
        try:
            while commands_count < max_commands_per_poll and self.command_conn.poll():
                commands_count += 1
                cmd_data = self.command_conn.recv()
                if not cmd_data: break
                
                cmd_type, payload = cmd_data
                
                if cmd_type == 'SWITCH_CODE':
                    last_switch_payload = payload
                    last_link_payload = None 
                elif cmd_type == 'TIME_LINK':
                    last_link_payload = payload
                elif cmd_type == 'UPDATE_DF_DATA':
                    # 🚀 [OPTIMIZATION] 数据同步仅存入内存，不准在循环内触发耗时的 TableUpdate!
                    p_type = payload.get('type')
                    
                    # 1️⃣ 【核心数据物理入池】：优先接收并载入内存核心，确立高阶状态事实
                    data_updated = False
                    if p_type == 'UPDATE_DF_ALL':
                        df_new = payload.get('data')
                        if df_new is not None and not df_new.empty:
                            self.df_all = df_new
                            self.df_cache = self.df_all
                            self._pending_table_refresh = True
                            self._pending_changed_codes.add('ALL')
                            data_updated = True
                    elif p_type == 'UPDATE_DF_DIFF':
                        diff_data = payload.get('data')
                        if diff_data is not None and not diff_data.empty:
                            data_updated = self.apply_df_diff(diff_data, skip_table_request=True)
                            self._pending_table_refresh = getattr(self, '_pending_table_refresh', False) or data_updated
                    elif 'code' in payload and 'data' in payload:
                        self._handle_update_df_data(payload)
                        data_updated = True
                        
                    # 2️⃣ 【状态自适应联动】：唯有确认底层内存数据链已有效刷写后，才放开对齐 UI 周期显示的闸门
                    if data_updated:
                        target_resample = payload.get('resample')
                        if target_resample and hasattr(self, 'on_resample_changed'):
                            current_resample = str(getattr(self, 'resample', 'd') or 'd').lower().strip()
                            target_res_clean = str(target_resample).lower().strip()
                            if current_resample != target_res_clean:
                                logger.info(f"[Pipe] Memory data successfully ingested, auto-syncing Visualizer resample to '{target_res_clean}'.")
                                self.on_resample_changed(target_res_clean)
                elif cmd_type == 'CMD_SCAN_CONSOLIDATION':
                    if hasattr(self, 'on_scan_triggered'):
                        self.on_scan_triggered()

                elif cmd_type == 'VOICE_STATE':
                    # ✅ Tk 主程序通知可视化器同步语音状态
                    enabled = payload.get('enabled', True) if isinstance(payload, dict) else bool(payload)
                    logger.debug(f"[IPC] Recv VOICE_STATE: enabled={enabled}")
                    self._voice_paused = not enabled
                    # 同步菜单文本
                    if hasattr(self, 'voice_action'):
                        txt = "🔇 热点播报: 关(Alt+O)" if not enabled else "🔊 热点播报: 开(Alt+O)"
                        self.voice_action.setText(txt)
                    if hasattr(self, 'hotlist_panel'):
                        self.hotlist_panel._voice_paused = not enabled
                        if hasattr(self.hotlist_panel, '_update_voice_button_style'):
                            self.hotlist_panel._update_voice_button_style()
                    self._sync_voice_thread_state()
                


            # --- 统一执行本轮最后的有效切换意图 ---
            
            # 🚀 [Batch UI Update] 处理完所有指令后，统一触发一次表格刷新
            if getattr(self, '_pending_table_refresh', False):
                self.request_table_update(changed_codes=self._pending_changed_codes.copy())
                self._pending_table_refresh = False

            # --- 统一执行本轮最后的有效切换意图 ---
            if last_link_payload:
                code = last_link_payload.get('code')
                timestamp = last_link_payload.get('timestamp')
                logger.debug(f"📥 [IPC] Recv TIME_LINK: {code} at {timestamp}")
                if code and timestamp:
                    self.active_time_linkage = {
                        'code': str(code).zfill(6),
                        'timestamp': str(timestamp),
                        'label': '联动标记',
                        'price': None,
                        'auto_scroll': True
                    }
                    if getattr(self, 'tk_linkage_auto_display', True):
                        res = last_link_payload.get('resample')
                        self.load_stock_by_code(code, skip_tdx=True, timestamp=timestamp, resample=res)
            
            elif last_switch_payload:
                code = last_switch_payload.get('code')
                res = last_switch_payload.get('resample', 'd')
                logger.debug(f"📥 [IPC] Recv SWITCH_CODE: {code} (res={res})")
                if code:
                    if getattr(self, 'tk_linkage_auto_display', True):
                        # 🚀 [FIX] 从 IPC 队列来的普通切换，明确触发历史重置
                        self.load_stock_by_code(code, resample=res, reset_history=True)

            # [REMOVED] 语音反馈队列轮询逻辑已迁移至 _poll_voice_feedback，根治 QTimer 竞争导致的同步失效。
            pass

        except (EOFError, BrokenPipeError, ConnectionResetError):
            logger.warning("[Visualizer] Command pipe closed.")
            self.command_conn = None
        except Exception as e:
            logger.exception(f"[Visualizer] Failed to poll command pipe: {e}")
        finally:
            self._is_processing_ipc = False

    def _handle_update_df_data(self, payload):
        """内部助手：处理行情数据包更新"""
        if not isinstance(payload, dict): return
        p_type = payload.get('type')
        if p_type == 'UPDATE_DF_ALL':
            self.update_df_all(payload.get('data'))
        elif p_type == 'UPDATE_DF_DIFF':
            self.apply_df_diff(payload.get('data'))
        elif 'code' in payload and 'data' in payload:
            tick_df, today_bar = payload['data'], payload.get('today_bar')
            if today_bar is None and tick_df is not None and not tick_df.empty:
                today_bar = tick_to_daily_bar(tick_df)
            self.on_realtime_update(payload['code'], tick_df, today_bar)

    def push_stock_info(self, stock_code, row):
        """推送个股信息到 IPC 管道"""
        try:
            stock_info = {
                "code": str(stock_code), "name": str(row["name"]),
                "high": str(row["high"]), "lastp1d": str(row["lastp1d"]),
                "percent": float(row.get("percent", 0)),
                "price": float(row.get("close", 0)), "volume": int(row.get("volume", 0))
            }
            send_code_via_pipe(json.dumps(stock_info, ensure_ascii=False), logger=logger)
            return True
        except Exception as e:
            logger.error(f"推送 stock_info 出错: {e}")
            return False



    def on_signal_clicked(self, plot, points):
        """点击 K 线信号图标时触发，显示详细决策理由与指标"""
        # 终极健壮性保障：使用 try-except 规避所有 numpy 数组或 PySide 对象的布尔判定异常
        try:
            if points is None or len(points) == 0:
                return
        except Exception:
            # 如果发生 truth value 歧义或其他评估错误，跳过信号处理
            return

        point = points[0]
        data = point.data()
        if not data:
            return

        # 构造信息
        date = data.get("date", "Unknown")
        action = data.get("action", "Unknown")
        reason = data.get("reason", "No reason")
        price = data.get("price", 0.0)
        indicators_raw = data.get("indicators", "{}")

        # 尝试从日线数据补充涨幅和振幅
        ratio_str = "N/A"
        amplitude_str = "N/A"
        if not self.day_df.empty:
            dt_key = date[:10] if len(date) >= 10 else date
            if dt_key in self.day_df.index:
                # 获取所在索引
                try:
                    idx = self.day_df.index.get_loc(dt_key)
                    if isinstance(idx, slice):
                        idx = idx.start
                    elif hasattr(idx, '__iter__'):
                        idx = idx[0]
                    
                    day_row = self.day_df.iloc[idx]
                    ratio = day_row.get('p_change', day_row.get('percent', 0.0))
                    high_p = day_row.get('high', 0)
                    low_p = day_row.get('low', 0)
                    close_p = day_row.get('close', 0)
                    
                    # 尝试寻找前一收盘价以计算准确振幅
                    prev_close = 0
                    if idx > 0:
                        prev_close = self.day_df.iloc[idx-1].get('close', 0)
                    
                    if prev_close > 0:
                        calc_ratio = (close_p / prev_close - 1) * 100
                        if abs(ratio) < 0.001 and abs(calc_ratio) > 0.001:
                            ratio = calc_ratio
                        amplitude = (high_p - low_p) / prev_close * 100
                    else:
                        # 兜底反推
                        p_c = close_p / (1 + ratio/100) if ratio != -100 else close_p
                        amplitude = (high_p - low_p) / p_c * 100 if p_c > 0 else 0
                        
                    ratio_str = f"{ratio:+.2f}%"
                    amplitude_str = f"{amplitude:.2f}%"
                except:
                    pass

        # 处理指标 JSON
        try:
            if isinstance(indicators_raw, str):
                indicators = json.loads(indicators_raw)
            else:
                indicators = indicators_raw

            # 提取关键指标美化显示
            ind_text = ""
            for k, v in indicators.items():
                if isinstance(v, float):
                    ind_text += f"• {k}: {v:.2f}\n"
                else:
                    ind_text += f"• {k}: {v}\n"
        except:
            ind_text = str(indicators_raw)

        # 颜色逻辑
        r_color = "#FF3333" if ratio > 2 else ("#00FF00" if ratio < 0 else "#FFFF00")
        a_color = "#FF3333" if amplitude > 5 else "#FFFF00"

        # msg = (
        #     f"<b>日期:</b> {date}<br>"
        #     f"<b>动作:</b> <span style='color:red;'>{action}</span><br>"
        #     f"<b>价格:</b> {price:.2f}<br>"
        #     f"<b>理由:</b> {reason}<br><br>"
        #     f"<b>📊 决策指标快照:</b><br>{ind_text.replace('\n', '<br>')}"
        # )
        ind_html = ind_text.replace('\n', '<br>')
        msg = (
            f"<div style='font-family: Microsoft YaHei; font-size: 10pt;'>"
            f"<p><b>📅 日期:</b> {date}</p>"
            f"<p><b>📈 涨幅:</b> <span style='color:{r_color}; font-weight: bold;'>{ratio_str}</span>&nbsp;&nbsp;&nbsp;<b>🎢 振幅:</b> <span style='color:{a_color}; font-weight: bold;'>{amplitude_str}</span></p>"
            f"<p><b>🎬 动作:</b> <span style='color:red; font-size: 12pt;'>{action}</span></p>"
            f"<p><b>💰 价格:</b> <span style='color:#00FF00;'>{price:.2f}</span></p>"
            f"<p><b>📝 理由:</b> {reason}</p>"
            f"<hr>"
            f"<p><b>📊 决策指标快照 (可滚动查看):</b><br>{ind_html}</p>"
            f"</div>"
        )

        dlg = ScrollableMsgBox(f"🔍 信号透视: {self.current_code} ({date})", msg, self)
        dlg.exec()

    def _on_kline_mouse_moved(self, pos):
        """
        K 线图鼠标移动事件处理器 - 通达信同款交互设计
        1. 快速滑动中：微秒级实时更新十字线、通达信线位价格标签与 Y 轴游标，保持详情弹窗隐藏防遮挡；
        2. 悬停停留 180ms：自适应弹出 K 线详情浮窗 (通达信智能跟随避让)；
        3. 鼠标不在有效 K 线或移出视口：立即自动隐藏所有十字线、线位标签与详情浮窗。
        """
        if not self.crosshair_enabled or self.day_df.empty:
            self._hide_crosshair()
            return
        
        self.mouse_last_pos = pos
        self.mouse_last_scene = 'kline'

        # 严格判断是否在 K 线图的 ViewBox 视口区域内 (移入副图或边缘空白立即隐藏)
        if not hasattr(self.kline_plot, 'vb') or not self.kline_plot.vb.sceneBoundingRect().contains(pos):
            self._hide_crosshair()
            return

        mouse_point = self.kline_plot.vb.mapSceneToView(pos)
        x, y = mouse_point.x(), mouse_point.y()
        idx = int(round(x))

        # 严格判断是否在有效 K 线柱范围内 (超出有效 K 线立即隐藏)
        if idx < 0 or idx >= len(self.day_df):
            self._hide_crosshair()
            return

        # 鼠标处于有效 K 线柱上
        idx_changed = (idx != self.__dict__.get('current_crosshair_idx', -1))
        self.current_crosshair_idx = idx
        self._last_crosshair_idx = idx

        # 微秒级更新十字虚线
        self.vline.setPos(idx)
        self.hline.setPos(y)
        self.vline.setVisible(True)
        self.hline.setVisible(True)

        # 实时更新通达信同款线位价格标签与 Y 轴价格高亮游标
        self._update_line_price_tag(idx, y)
        self._update_ma_legend(idx)

        # 跨 K 线滑动过程中保持详情窗隐藏防遮挡；同一 K 线微移保持显示不闪烁
        k_detail_win = self.__dict__.get('kline_detail_win', None)
        if k_detail_win:
            # ⭐ 用户需求 1：锁定后鼠标移动到对应 K 线，数据实时自动更新（位置保持固定不乱跳）！
            if getattr(k_detail_win, 'auto_close_disabled', False) is True:
                if idx_changed or not k_detail_win.isVisible():
                    self._show_kline_detail_window(idx, force=True)
            elif not getattr(k_detail_win, 'is_dragging', False):
                hover_timer = self.__dict__.get('kline_hover_timer', None)
                if idx_changed:
                    k_detail_win.hide()
                    if hover_timer:
                        hover_timer.start(180)
                else:
                    # 同一根 K 线柱内部微移：若详情窗尚未显示，保持或启动 180ms 计时；若已显示，保持显示绝不闪烁隐藏
                    if not k_detail_win.isVisible() and hover_timer:
                        if hasattr(hover_timer, 'isActive') and not hover_timer.isActive():
                            hover_timer.start(180)

    def _get_global_cursor_pos(self):
        """安全获取物理鼠标全局坐标，优先测试Mock/Win32 API，回退至 scene 映射，彻底免疫 PyQt6 QCursor.pos 内存溢出 Bug"""
        # 1. 单元测试或受限环境：若 QCursor.pos() 为 Mock 对象或处于合理屏幕像素范围 (-5000 ~ 50000) 则采纳
        try:
            q_pos = QtGui.QCursor.pos()
            if -5000 < q_pos.x() < 50000 and -5000 < q_pos.y() < 50000:
                return q_pos
        except Exception:
            pass

        # 2. 优先使用 Win32 物理鼠标坐标 (Windows 桌面原生 API，高精度且绝对免疫 PyQt 内存越界)
        try:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return QtCore.QPoint(pt.x, pt.y)
        except Exception:
            pass

        # 3. 回退方案：基于当前 K 线鼠标最后有效场景坐标映射到全局
        try:
            target_w = self.__dict__.get('kline_widget', None) or self.__dict__.get('kline_plot', None)
            mouse_pos = self.__dict__.get('mouse_last_pos', None)
            if target_w and mouse_pos and hasattr(target_w, 'mapFromScene') and hasattr(target_w, 'mapToGlobal'):
                view_pt = target_w.mapFromScene(mouse_pos)
                return target_w.mapToGlobal(view_pt)
        except Exception:
            pass

        return QtCore.QPoint(0, 0)

    def _is_cursor_in_kline_viewport(self):
        """物理级检测鼠标光标当前是否真实处于 K 线主图 ViewBox 视口内 (杜绝向副屏或外部程序漂移误触发)"""
        try:
            # 0. 检验主窗口是否处于系统激活状态（如果用户切换到副屏通达信，activeWindow() 为 None 或非本窗口，严禁显示）
            try:
                active_w = QtWidgets.QApplication.activeWindow()
                if active_w is None:
                    return False
                if active_w != self:
                    detail_win = self.__dict__.get('kline_detail_win', None)
                    if detail_win and (active_w == detail_win or detail_win.isAncestorOf(active_w)):
                        pass
                    elif hasattr(self, 'isAncestorOf') and self.isAncestorOf(active_w):
                        pass
                    else:
                        return False
            except Exception:
                pass

            target_w = self.__dict__.get('kline_widget', None) or self.__dict__.get('kline_plot', None)
            k_plot = self.__dict__.get('kline_plot', None)
            if not target_w or not k_plot or not hasattr(k_plot, 'vb'):
                return False

            cursor_pos = self._get_global_cursor_pos()

            # 1. 物理检查光标是否在 target_w 窗口矩形内 (副屏通达信时必然超出 rect)
            if hasattr(target_w, 'mapFromGlobal'):
                local_pos = target_w.mapFromGlobal(cursor_pos)
                if hasattr(target_w, 'rect') and not target_w.rect().contains(local_pos):
                    return False
                # 2. 检查是否在 ViewBox 视口矩形内 (排查移入指标副图或边缘留白)
                if hasattr(target_w, 'mapToScene') and hasattr(k_plot.vb, 'sceneBoundingRect'):
                    scene_pos = target_w.mapToScene(local_pos)
                    if hasattr(k_plot.vb.sceneBoundingRect(), 'contains'):
                        if not k_plot.vb.sceneBoundingRect().contains(scene_pos):
                            return False

            return True
        except Exception:
            return False

    def _on_kline_hover_timeout(self):
        """鼠标在有效 K 线上悬停停留 180ms 后，才弹出十字详情窗口 (对齐通达信)"""
        if not self.crosshair_enabled or self.day_df.empty:
            return

        # 严格核验物理鼠标当前真实坐标：必须精确落在本窗口 K 线图视口内部 (杜绝鼠标移到其他屏幕或第三方应用误触发)
        if not self._is_cursor_in_kline_viewport():
            self._hide_crosshair()
            return

        idx = self.__dict__.get('current_crosshair_idx', -1)
        if idx < 0 or idx >= len(self.day_df):
            return

        self._show_kline_detail_window(idx)

    def _on_tick_mouse_moved(self, pos):
        """分时图鼠标移动回调 (1.2) - [PERF] 索引级脏检查节流"""
        if not self.crosshair_enabled: return
        self.mouse_last_pos = pos
        self.mouse_last_scene = 'tick'
        
        if self.tick_plot.sceneBoundingRect().contains(pos):
            mouse_point = self.tick_plot.vb.mapSceneToView(pos)
            x, y = mouse_point.x(), mouse_point.y()
            idx = int(round(x))
            
            if 0 <= idx < len(self.tick_prices):
                self.current_tick_crosshair_idx = idx
                last_tick_idx = getattr(self, '_last_tick_crosshair_idx', -1)
                if idx == last_tick_idx:
                    self.tick_hline.setPos(y)
                else:
                    self._last_tick_crosshair_idx = idx
                    self._update_tick_crosshair_ui(idx, y)
            else:
                self._hide_tick_crosshair()
        else:
            self._hide_tick_crosshair()

    def is_mouse_in_tick_plot(self):
        """判断鼠标是否在分时图范围内"""
        if self.mouse_last_scene != 'tick': return False
        return self.tick_plot.sceneBoundingRect().contains(self.mouse_last_pos)

    def is_mouse_in_kline_plot(self):
        """判断鼠标是否在 K 线图或成交量图范围内"""
        if self.mouse_last_scene != 'kline': return False
        in_kline = self.kline_plot.sceneBoundingRect().contains(self.mouse_last_pos)
        in_vol = False
        if hasattr(self, 'volume_plot'):
            in_vol = self.volume_plot.sceneBoundingRect().contains(self.mouse_last_pos)
        return in_kline or in_vol

    def move_tick_crosshair(self, step):
        """左右键移动分时图十字光标"""
        if len(self.tick_prices) == 0: return
        if self.current_tick_crosshair_idx < 0:
            self.current_tick_crosshair_idx = len(self.tick_prices) - 1
        
        new_idx = self.current_tick_crosshair_idx + step
        if 0 <= new_idx < len(self.tick_prices):
            self.current_tick_crosshair_idx = new_idx
            self._update_tick_crosshair_ui(new_idx)
            self.tick_vline.setVisible(True)
            self.tick_hline.setVisible(True)
            self.tick_crosshair_label.setVisible(True)

    def _update_tick_crosshair_ui(self, idx, y_price=None):
        """更新分时图十字光标 UI (1.2)"""
        if len(self.tick_prices) == 0 or idx < 0 or idx >= len(self.tick_prices) or not np.isfinite(self.tick_prices[idx]):
            self._hide_tick_crosshair()
            return
        
        price = self.tick_prices[idx]
        avg_price = self.tick_avg_prices[idx] if idx < len(self.tick_avg_prices) else 0
        if y_price is None: y_price = price
        
        self.tick_vline.setPos(idx)
        self.tick_hline.setPos(y_price)
        self.tick_vline.setVisible(True)
        self.tick_hline.setVisible(True)
        
        time_str = self.tick_times[idx] if idx < len(self.tick_times) else ""
        
        pre_close = getattr(self, 'current_pre_close', 0)
        pct = (price / pre_close - 1) * 100 if pre_close > 0 else 0
        
        # 获取当日分时累计振幅
        y_max = getattr(self, 'tick_high_max', None)
        y_min = getattr(self, 'tick_low_min', None)
        if y_max is None: y_max = float(np.nanmax(self.tick_prices))
        if y_min is None: y_min = float(np.nanmin(self.tick_prices))
        amplitude = (y_max - y_min) / pre_close * 100 if pre_close > 0 else 0

        # 颜色逻辑
        p_color = "#FF3333" if pct > 2 else ("#00FF00" if pct < 0 else "#FFFF00")
        a_color = "#FF3333" if amplitude > 5 else "#FFFF00"

        text = f"""
        <div style='color:#FFFFFF; font-family:monospace;'>
        P: <span style='color:#FF3333;'>{price:.2f}</span><br>
        A: <span style='color:#FFFF00;'>{avg_price:.2f}</span><br>
        <span style='color:{p_color};'>涨: {pct:+.2f}%</span><br>
        <span style='color:{a_color};'>振: {amplitude:.2f}%</span><br>
        T: {time_str}
        </div>
        """
        self.tick_crosshair_label.setHtml(text)
        self.tick_crosshair_label.setVisible(True)
        
        # 自动调整位置，防止右边缘遮挡
        view_range = self.tick_plot.vb.viewRange()
        x_range, y_range = view_range[0], view_range[1]

        # 阈值：如果索引接近右边缘 (最后 20% 区域)
        boundary_x_right = x_range[0] + (x_range[1] - x_range[0]) * 0.8
        
        if idx > boundary_x_right:
            self.tick_crosshair_label.setAnchor((1.1, 1.1)) # 靠右显示在左下
        else:
            self.tick_crosshair_label.setAnchor((-0.1, 1.1)) # 靠左显示在右下

        # 统一设置坐标跟随鼠标
        self.tick_crosshair_label.setPos(idx, y_price)

    def _hide_tick_crosshair(self):
        self._last_tick_crosshair_idx = -1
        self.tick_vline.setVisible(False)
        self.tick_hline.setVisible(False)
        self.tick_crosshair_label.setVisible(False)

    def _hide_crosshair(self):
        """隐藏十字光标及其标签与详情窗口 (鼠标不在有效 K 线或离开视口时自动调用)"""
        try:
            self._last_crosshair_idx = -1
            if hasattr(self, 'kline_hover_timer'):
                self.kline_hover_timer.stop()
            if hasattr(self, 'vline'):
                self.vline.setVisible(False)
            if hasattr(self, 'hline'):
                self.hline.setVisible(False)
            if hasattr(self, 'crosshair_label'):
                self.crosshair_label.setVisible(False)
            if hasattr(self, 'crosshair_line_tag') and self.crosshair_line_tag:
                self.crosshair_line_tag.setVisible(False)
            if hasattr(self, 'crosshair_y_cursor') and self.crosshair_y_cursor:
                self.crosshair_y_cursor.setVisible(False)
            if hasattr(self, 'kline_detail_win') and self.kline_detail_win:
                if getattr(self.kline_detail_win, 'auto_close_disabled', False) is not True:
                    self.kline_detail_win.hide()
            self._last_legend_idx = None
            self._update_ma_legend() # ⚡ [NEW] 鼠标离开时，MA 顶栏指标恢复显示最新一根 K 线的值
        except Exception:
            pass

    def _update_ma_legend(self, idx=None):
        """
        更新 K 线图顶部的 MA 和布林带等指标数值显示 (与通达信一致) - [PERF] 索引级脏检查
        """
        if not hasattr(self, 'ma_legend_label') or not self.ma_legend_label:
            return

        if self.day_df.empty:
            self.ma_legend_label.setVisible(False)
            return

        # 如果没有指定 idx，或者 idx 超出范围，默认显示最新的数据 (最右侧一根 K 线)
        if idx is None or idx < 0 or idx >= len(self.day_df):
            idx = len(self.day_df) - 1

        last_leg_idx = getattr(self, '_last_legend_idx', None)
        if idx == last_leg_idx:
            return
        self._last_legend_idx = idx

        row = self.day_df.iloc[idx]
        
        # 提取各个均线与布林带数值
        ma5_v = row.get('ma5', np.nan)
        ma10_v = row.get('ma10', np.nan)
        ma20_v = row.get('ma20', np.nan)
        ma60_v = row.get('ma60', np.nan)
        boll_up_v = row.get('boll_upper', np.nan)
        boll_dn_v = row.get('boll_lower', np.nan)

        # 根据当前主题获取指标名称的匹配颜色 (保证与画线颜色一致)
        is_dark = self.__dict__.get('qt_theme', 'dark') == 'dark'
        if is_dark:
            c_ma5 = "#00FF00"   # Bright Green
            c_ma10 = "#FFA500"  # Orange
            c_ma20 = "#FFFF00"  # Yellow
            c_ma60 = "#00B4FF"  # Cyan-blue
            c_up = "#DC143C"    # Crimson Red
            c_dn = "#00C878"    # Bright Greenish-cyan
        else:
            c_ma5 = "#00C800"   # Darker Green
            c_ma10 = "#FF8C00"  # Dark Orange
            c_ma20 = "#FFA500"  # Orange
            c_ma60 = "#0078FF"  # Royal Blue
            c_up = "#C80000"    # Pure Red
            c_dn = "#009600"    # Dark Green

        # 提取当前收盘价格
        close_p = row.get('close', np.nan)

        def format_indicator_with_icon(val):
            if pd.isna(val) or val <= 0:
                return "-"
            base_str = f"{val:.2f}"
            if pd.isna(close_p) or close_p <= 0:
                return base_str
            
            # 对比当前收盘价格与指标价格
            ratio = close_p / val
            if ratio > 1.01:
                # 大于指标101% -> 红色上箭头
                return f"{base_str}<span style='color:#FF3333; font-weight:bold; font-family:sans-serif;'>▲</span>"
            elif ratio < 0.99:
                # 小于指标99% -> 绿色下箭头
                return f"{base_str}<span style='color:#00FF00; font-weight:bold; font-family:sans-serif;'>▼</span>"
            else:
                # 在99%-101%之间 -> 明黄色红心图标
                return f"{base_str}<span style='color:#FFD700; font-family:sans-serif;'>💛</span>"

        # 格式化指标值，并加入红绿心/箭头对比提示
        ma5_str = format_indicator_with_icon(ma5_v)
        ma10_str = format_indicator_with_icon(ma10_v)
        ma20_str = format_indicator_with_icon(ma20_v)
        ma60_str = format_indicator_with_icon(ma60_v)
        up_str = format_indicator_with_icon(boll_up_v)
        dn_str = format_indicator_with_icon(boll_dn_v)

        # 整理成 HTML 文本 (半透明暗色背景板，提升图上文字可读性)
        html_text = (
            f"<div style='font-family:monospace; font-size:9pt; background-color:rgba(0,0,0,140); padding:3px 8px; border-radius:4px;'>"
            f"<span style='color:#FFFFFF; font-weight:bold;'>均线: </span>"
            f"<span style='color:{c_ma5}; font-weight:bold;'>MA5:{ma5_str}</span>&nbsp;&nbsp;"
            f"<span style='color:{c_ma10}; font-weight:bold;'>MA10:{ma10_str}</span>&nbsp;&nbsp;"
            f"<span style='color:{c_ma20}; font-weight:bold;'>MA20:{ma20_str}</span>&nbsp;&nbsp;"
            f"<span style='color:{c_ma60}; font-weight:bold;'>MA60:{ma60_str}</span>"
            f"<span style='color:#FFFFFF; font-weight:bold; padding-left:14px;'> BOLL: </span>"
            f"<span style='color:{c_up}; font-weight:bold;'>UP:{up_str}</span>&nbsp;&nbsp;"
            f"<span style='color:{c_dn}; font-weight:bold;'>DN:{dn_str}</span>"
        )
        
        # ⚡ [NEW] 如果翻转线 (Reversal Line) 当前处于显示状态，动态把数值也绘制 in 顶部
        if hasattr(self, 'reversal_line_curve') and self.reversal_line_curve.isVisible():
            rev_v = row.get('reversal_line', np.nan)
            rev_str = format_indicator_with_icon(rev_v)
            html_text += f"<span style='color:#FFFFFF; font-weight:bold; padding-left:14px;'> 翻转线: </span>" \
                         f"<span style='color:#FFFF00; font-weight:bold;'>REV:{rev_str}</span>"

        # ⚡ [NEW] 如果自动画通道当前处于显示状态，动态把数值也绘制在顶部 (完全对齐通达信)
        if getattr(self, 'show_auto_channel', True):
            chan_mid_v = row.get('chan_mid', row.get('ch_mid', np.nan))
            chan_up_v = row.get('chan_up', row.get('ch_upper', np.nan))
            chan_dn_v = row.get('chan_dn', row.get('ch_lower', np.nan))
            chan_kx_v = row.get('chan_kx', row.get('ch_supp_price', np.nan))
            supp_price_v = row.get('ch_supp_price', chan_kx_v)
            supp_slope_deg_v = row.get('ch_supp_slope_deg', np.nan)
            
            mid_str = format_indicator_with_icon(chan_mid_v)
            up_str = format_indicator_with_icon(chan_up_v)
            dn_str = format_indicator_with_icon(chan_dn_v)
            supp_str = format_indicator_with_icon(supp_price_v)
            
            c_mid = "#A0A0A0" if is_dark else "#646464"
            c_up_dn = "#C8C8C8" if is_dark else "#646464"
            
            html_text += (
                f"<span style='color:#FFFFFF; font-weight:bold; padding-left:14px;'> 通道: </span>"
                f"<span style='color:{c_mid}; font-weight:bold;'>MID:{mid_str}</span>&nbsp;&nbsp;"
                f"<span style='color:{c_up_dn}; font-weight:bold;'>UP:{up_str}</span>&nbsp;&nbsp;"
                f"<span style='color:{c_up_dn}; font-weight:bold;'>DN:{dn_str}</span>"
            )
            if not pd.isna(supp_price_v) and float(supp_price_v) > 0:
                html_text += f"&nbsp;&nbsp;<span style='color:#FF3333; font-weight:bold;'>线支:{supp_str}</span>"
            if not pd.isna(supp_slope_deg_v):
                c_slope = "#00FF88" if supp_slope_deg_v > 0 else "#FF7700"
                html_text += f"&nbsp;&nbsp;<span style='color:{c_slope}; font-weight:bold;'>角:{supp_slope_deg_v:+.1f}°</span>"
                
            # 通达信原版 CDP 支撑与反转价 (完全对齐通达信右下角红黄字)
            h_val = row.get('high', np.nan)
            l_val = row.get('low', np.nan)
            o_val = row.get('open', np.nan)
            c_val = row.get('close', np.nan)
            if pd.notna(h_val) and pd.notna(l_val) and pd.notna(o_val) and pd.notna(c_val) and float(c_val) > 0:
                e_val = (float(h_val) + float(l_val) + float(o_val) + 2.0 * float(c_val)) / 5.0
                cdp_supp = 2.0 * e_val - float(h_val)
                cdp_rev = e_val - (float(h_val) - float(l_val))
                html_text += f"&nbsp;&nbsp;<span style='color:#FF4444; font-weight:bold;'>支撑:{cdp_supp:.2f}</span>&nbsp;&nbsp;<span style='color:#FFFF00; font-weight:bold;'>反转:{cdp_rev:.2f}</span>"

        # 👑 [NEW] 如果在 Re-entry 历史回测中检测到了最佳/适合的分支策略，在均线下方新起一行展示
        if hasattr(self, 'current_code') and self.current_code:
            code_clean_t = self.current_code.strip()
            for icon in ['🔴', '🟢', '📊', '⚠️']:
                code_clean_t = code_clean_t.replace(icon, '').strip()
                
            # 优先使用 (code, resample) 双主键获取回测最佳分支，防止周期缓存错位
            best_branch_dict = getattr(self, 'reentry_backtest_best_branch', {})
            best_branch = best_branch_dict.get((code_clean_t, self.resample), best_branch_dict.get(code_clean_t))
            
            # 提取实时影子决策
            sd_action = None
            sd_reason_zh = None
            rt_color = "#FFD700"
            
            if hasattr(self, 'last_shadow_decision') and self.last_shadow_decision:
                sd = self.last_shadow_decision
                sd_resample = sd.get('resample', 'd')
                
                # 仅当周期 resample 完全对齐时才提取展示，防止残留周期缓存
                if sd_resample == self.resample:
                    # 获取决策动作和理由
                    sd_action = sd.get('action', '无')
                    sd_reason = sd.get('reason', '')
                    
                    # 校验是否为当前个股的实时决策
                    sd_code = sd.get('code', '')
                    sd_code_clean = sd_code.strip()
                    for icon in ['🔴', '🟢', '📊', '⚠️']:
                        sd_code_clean = sd_code_clean.replace(icon, '').strip()
                    
                    # 如果没有 code，或者 code 匹配，且 sd_action 不为无，则提取并展示
                    if (not sd_code_clean or sd_code_clean in code_clean_t or code_clean_t in sd_code_clean) and (sd_action and sd_action != "无"):
                        # 对理由和动作做精美中文转译
                        sd_reason_zh = str(sd_reason)
                        rt_abbrev_map = {
                            "SuperTrendMA5Branch": "5日线主升浪",
                            "SuperTrendMA10Branch": "10日线趋势",
                            "SwsPullbackBranch": "SWS盈利线低吸",
                            "TrendMA60Branch": "60日线生死防守",
                            "OscillatingBreakdownBranch": "破位高位防震",
                            "pullback_ma5": "强势回调MA5",
                            "SuddenLaunchStrategy": "突发启动",
                            "StrongConsolidationStrategy": "强势整理",
                            "strong_consolidation_strategy": "强势整理",
                        }
                        for eng, cn in rt_abbrev_map.items():
                            sd_reason_zh = sd_reason_zh.replace(eng, cn)
                        
                        if "买" in sd_action or "ADD" in sd_action:
                            rt_color = "#00FF00"  # 绿色
                        elif "卖" in sd_action or "止" in sd_action or "损" in sd_action:
                            rt_color = "#FF4444"  # 红色
            
            # 拼装渲染文本
            line_parts = []
            has_realtime = False
            
            if sd_action and sd_action != "无":
                has_realtime = True
                sd_reason_part = f" <span style='color:#FF9900; font-size:10pt;'>(理由: {sd_reason_zh})</span>" if sd_reason_zh else ""
                line_parts.append(
                    f"<span style='color:#FFFFFF; font-weight:bold;'>💡 实时决策: </span>"
                    f"<span style='color:{rt_color}; font-weight:bold;'>{sd_action}</span>"
                    f"{sd_reason_part}"
                )
                
            if best_branch:
                BRANCH_CHINESE_MAP = {
                    "SuperTrendMA5Branch": "5日线主升浪",
                    "SuperTrendMA10Branch": "10日线趋势",
                    "SwsPullbackBranch": "SWS盈利线低吸",
                    "TrendMA60Branch": "60日线生死防守",
                    "OscillatingBreakdownBranch": "破位高位防震",
                    
                    # 扩展回测兼容分支
                    "break_low": "破底捞反弹策略",
                    "ma20_reentry": "MA20线回踩二开策略",
                    "boll_low": "布林下轨超跌重入策略",
                    "volume_up": "缩量企稳重入策略",
                    "hma_cross": "HMA趋势金叉策略",
                    "hma_up": "HMA多头强攻重入策略",
                    "k_reentry": "K线形态重入策略",
                    "boll_mid": "布林中轨支撑重入策略",
                    "red_three": "红三兵强势启动策略",
                }
                branch_zh = BRANCH_CHINESE_MAP.get(best_branch, best_branch)
                prefix = " | 回测策略: " if has_realtime else "💡 回测策略: "
                line_parts.append(
                    f"<span style='color:#FFFFFF; font-weight:bold;'>{prefix}</span>"
                    f"<span style='color:#00FFCC; font-weight:bold;'>{branch_zh} [{best_branch}]</span>"
                )
            
            if line_parts:
                html_text += "<br/>" + "".join(line_parts)

        html_text += "</div>"

        self.ma_legend_label.setHtml(html_text)
        self.ma_legend_label.setVisible(True)

    def _detect_crosshair_nearest_line(self, idx, y_price):
        """
        通达信同款线位吸附检测：根据当前 K 线 idx 和光标 Y 价格，
        智能匹配最靠近的指标线（KX支撑线、自动通道三轨、均线、CDP等）或光标价格。
        返回: (name, price_val, color_hex, display_str, priority)
        """
        if self.day_df.empty or idx < 0 or idx >= len(self.day_df):
            return ("光标价", y_price, "#00F0FF", f"价格: {y_price:.2f}", 99)

        row = self.day_df.iloc[idx]
        candidates = []

        # 1. 通达信 KX 上涨支撑线 (通达信原名: GG通道线走势(KX))
        # 优先读取该 K 线所在坐标的真实白线价格 chan_kx；无坐标时回退至最新基准价 ch_supp_price
        chan_kx_point = row.get('chan_kx', np.nan)
        kx_val = chan_kx_point if pd.notna(chan_kx_point) and float(chan_kx_point) > 0 else row.get('ch_supp_price', np.nan)
        if pd.notna(kx_val) and float(kx_val) > 0:
            supp_f = float(kx_val)
            deg = row.get('ch_supp_slope_deg', np.nan)
            deg_str = f" (角:{deg:+.1f}°)" if pd.notna(deg) else ""
            candidates.append(("GG通道线走势(KX)", supp_f, "#00FF88", f"GG通道线走势(KX): {supp_f:.2f}{deg_str}", 1))

        # 2. 通达信自动通道三轨
        c_up = row.get('chan_up', row.get('ch_upper', np.nan))
        if pd.notna(c_up) and float(c_up) > 0:
            candidates.append(("通道上轨", float(c_up), "#00B4FF", f"通道上轨: {float(c_up):.2f}", 2))
            
        c_mid = row.get('chan_mid', row.get('ch_mid', np.nan))
        if pd.notna(c_mid) and float(c_mid) > 0:
            candidates.append(("通道中轨", float(c_mid), "#E0E0E0", f"通道中轨: {float(c_mid):.2f}", 2))
            
        c_dn = row.get('chan_dn', row.get('ch_lower', np.nan))
        if pd.notna(c_dn) and float(c_dn) > 0:
            candidates.append(("通道下轨", float(c_dn), "#FF9900", f"通道下轨: {float(c_dn):.2f}", 2))

        # 3. 经典均线组
        ma5 = row.get('ma5', np.nan)
        if pd.notna(ma5) and float(ma5) > 0:
            candidates.append(("MA5", float(ma5), "#00FF00", f"MA5: {float(ma5):.2f}", 3))
        ma10 = row.get('ma10', np.nan)
        if pd.notna(ma10) and float(ma10) > 0:
            candidates.append(("MA10", float(ma10), "#FFA500", f"MA10: {float(ma10):.2f}", 3))
        ma20 = row.get('ma20', np.nan)
        if pd.notna(ma20) and float(ma20) > 0:
            candidates.append(("MA20", float(ma20), "#FFFF00", f"MA20: {float(ma20):.2f}", 3))
        ma60 = row.get('ma60', np.nan)
        if pd.notna(ma60) and float(ma60) > 0:
            candidates.append(("MA60", float(ma60), "#00B4FF", f"MA60: {float(ma60):.2f}", 3))

        # 4. 通达信 CDP 支撑与反转价
        open_p = row.get('open', 0)
        high_p = row.get('high', 0)
        low_p = row.get('low', 0)
        close_p = row.get('close', 0)
        cdp_e = (open_p + high_p + low_p + 2.0 * close_p) / 5.0 if close_p > 0 else 0.0
        if cdp_e > 0:
            cdp_supp = 2.0 * cdp_e - high_p
            cdp_rev = cdp_e - (high_p - low_p)
            candidates.append(("TDX支撑", cdp_supp, "#FF4444", f"TDX支撑: {cdp_supp:.2f}", 4))
            candidates.append(("TDX反转", cdp_rev, "#FFFF00", f"TDX反转: {cdp_rev:.2f}", 4))

        # 5. K 线关键极值 (高/低/收/开)
        if high_p > 0:
            candidates.append(("最高价", high_p, "#FF5555", f"最高: {high_p:.2f}", 5))
        if close_p > 0:
            candidates.append(("收盘价", close_p, "#FFFFFF", f"收盘: {close_p:.2f}", 5))
        if low_p > 0:
            candidates.append(("最低价", low_p, "#00FF88", f"最低: {low_p:.2f}", 5))

        # 计算视口垂直容差阈值 (约为视口垂直高度的 3.8%)
        threshold = 0.5
        try:
            view_range = self.kline_plot.vb.viewRange()
            y_span = abs(view_range[1][1] - view_range[1][0])
            if y_span > 0:
                threshold = y_span * 0.038
        except Exception:
            pass

        # 找出垂直价差最小的候选线条
        best_cand = None
        min_diff = float('inf')
        for cand in candidates:
            diff = abs(y_price - cand[1])
            if diff < min_diff:
                min_diff = diff
                best_cand = cand

        if best_cand and min_diff <= threshold:
            return best_cand
        
        # 未靠近任何线，返回光标物理价格
        return ("光标价", y_price, "#00F0FF", f"价格: {y_price:.2f}", 99)

    def _update_line_price_tag(self, idx, y_price):
        """更新十字光标处的线位浮动标签与 Y 轴价格高亮游标 (通达信同款)"""
        if not hasattr(self, 'crosshair_line_tag') or not self.crosshair_line_tag:
            return

        tag_info = self._detect_crosshair_nearest_line(idx, y_price)
        name, target_p, color, disp_text, prio = tag_info

        # 标签 HTML：半透明深暗黑底色 + 对应线条的高亮边框与字体
        html = (
            f"<div style='background-color:rgba(18, 18, 24, 225); "
            f"border:1px solid {color}; border-radius:3px; padding:2px 6px; "
            f"font-family:monospace; font-size:11px; color:{color}; "
            f"white-space:nowrap; font-weight:bold;'>"
            f"{disp_text}</div>"
        )
        self.crosshair_line_tag.setHtml(html)

        # 智能调整水平方向 anchor，防止贴近右边缘被视口裁切
        view_range = self.kline_plot.vb.viewRange()
        x_range = view_range[0]
        x_span = x_range[1] - x_range[0]
        if x_span > 0 and idx > x_range[0] + x_span * 0.78:
            self.crosshair_line_tag.setAnchor((1.08, 0.5))  # 靠近右侧时显示在光标左方
        else:
            self.crosshair_line_tag.setAnchor((-0.08, 0.5)) # 正常显示在光标右方

        # 如果吸附到了线条，垂直锚点紧贴该线条价格，否则跟随鼠标 y_price
        line_anchor_y = target_p if prio < 50 else y_price
        self.crosshair_line_tag.setPos(idx, line_anchor_y)
        self.crosshair_line_tag.setVisible(True)

        # 同步更新 Y 轴边缘的实时价格高亮游标 (通达信同款暗红底白字小方块)
        if hasattr(self, 'crosshair_y_cursor') and self.crosshair_y_cursor:
            y_html = (
                f"<div style='background-color:rgba(210, 40, 40, 240); "
                f"border:1px solid #FFFFFF; border-radius:2px; padding:1px 4px; "
                f"font-family:monospace; font-size:11px; color:#FFFFFF; "
                f"white-space:nowrap; font-weight:bold;'>"
                f"{y_price:.2f}</div>"
            )
            self.crosshair_y_cursor.setHtml(y_html)
            self.crosshair_y_cursor.setAnchor((1.0, 0.5))
            self.crosshair_y_cursor.setPos(x_range[1], y_price)
            self.crosshair_y_cursor.setVisible(True)

    def _build_crosshair_detail_html(self, idx, row):
        """构建十字光标详情窗口的富文本 HTML (解耦与高复用)"""
        date_str = row.name.strftime('%Y-%m-%d') if hasattr(row.name, 'strftime') else str(row.name)
        open_p = row.get('open', 0)
        high_p = row.get('high', 0)
        low_p = row.get('low', 0)
        close_p = row.get('close', 0)
        volume = row.get('amount', 0)
        volume_yi = volume / 100000000

        ratio = row.get('p_change', row.get('percent', 0.0))
        prev_close = 0
        if idx > 0:
            prev_row = self.day_df.iloc[idx - 1]
            prev_close = prev_row.get('close', 0)
        
        if prev_close > 0:
            calc_ratio = (close_p / prev_close - 1) * 100
            if abs(ratio) < 0.001 and abs(calc_ratio) > 0.001:
                ratio = calc_ratio
            amplitude = (high_p - low_p) / prev_close * 100
        else:
            if abs(ratio) > 0:
                p_c = close_p / (1 + ratio/100)
                amplitude = (high_p - low_p) / p_c * 100 if p_c > 0 else 0
            else:
                amplitude = 0

        RED, WHITE = "#FF3333", "#FFFFFF"
        ratio_color = RED if ratio > 2 else ("#00FF00" if ratio < 0 else "#FFFF00")
        amplitude_color = RED if amplitude > 5 else "#FFFF00"
        
        is_bullish = close_p > open_p
        open_color = RED if is_bullish else WHITE
        close_color = RED if (abs(close_p - high_p) < 0.01 or is_bullish) else WHITE
        low_color = RED if abs(open_p - low_p) < 0.01 else WHITE
        high_color = RED if is_bullish else WHITE

        C_MA5, C_MA10, C_MA20, C_MA60 = "#00FF00", "#FFA500", "#FFFF00", "#00B4FF"
        ma5_v, ma10_v, ma20_v, ma60_v = row.get('ma5', 0), row.get('ma10', 0), row.get('ma20', 0), row.get('ma60', 0)

        c_mid_v = row.get('chan_mid', row.get('ch_mid', np.nan))
        c_up_v = row.get('chan_up', row.get('ch_upper', np.nan))
        c_dn_v = row.get('chan_dn', row.get('ch_lower', np.nan))
        # 上涨支撑线：优先取当根 K 线在 KX 白线上的坐标 chan_kx，无坐标时回退至最新 ch_supp_price
        chan_kx_point = row.get('chan_kx', np.nan)
        c_supp_v = chan_kx_point if pd.notna(chan_kx_point) and float(chan_kx_point) > 0 else row.get('ch_supp_price', np.nan)
        c_supp_deg_v = row.get('ch_supp_slope_deg', np.nan)
        c_mid_s = f"{c_mid_v:.2f}" if pd.notna(c_mid_v) and float(c_mid_v) > 0 else "-"
        c_up_s = f"{c_up_v:.2f}" if pd.notna(c_up_v) and float(c_up_v) > 0 else "-"
        c_dn_s = f"{c_dn_v:.2f}" if pd.notna(c_dn_v) and float(c_dn_v) > 0 else "-"

        cdp_e = (open_p + high_p + low_p + 2.0 * close_p) / 5.0 if close_p > 0 else 0.0
        cdp_supp_val = 2.0 * cdp_e - high_p if cdp_e > 0 else 0.0
        cdp_rev_val = cdp_e - (high_p - low_p) if cdp_e > 0 else 0.0

        supp_line_html = ""
        if pd.notna(c_supp_v) and float(c_supp_v) > 0:
            deg_part = f" (角:{c_supp_deg_v:+.1f}°)" if pd.notna(c_supp_deg_v) else ""
            supp_color = "#00FF88" if close_p >= float(c_supp_v) else "#FF4444"
            supp_line_html = f"<div style='font-family:monospace; white-space:nowrap; color:{supp_color};'>上涨支撑线: {float(c_supp_v):.2f}{deg_part}</div>"

        text = f"""
        <table style='font-family:monospace; border-collapse:collapse; width:100%; white-space:nowrap;'>
        <tr><td style='color:{WHITE}'>开:</td><td style='text-align:right;color:{open_color}'>{open_p:.2f}</td><td style='padding-left:8px;color:{WHITE}'>收:</td><td style='text-align:right;color:{close_color}'>{close_p:.2f}</td></tr>
        <tr><td style='color:{WHITE}'>低:</td><td style='text-align:right;color:{low_color}'>{low_p:.2f}</td><td style='padding-left:8px;color:{WHITE}'>高:</td><td style='text-align:right;color:{high_color}'>{high_p:.2f}</td></tr>
        </table>
        <div style='color:#FFFFFF; font-family:monospace; white-space:nowrap;'>成交:{volume_yi:6.2f}亿</div>
        <div style='font-family:monospace; white-space:nowrap;'>
            <span style='color:{WHITE}'>涨:</span><span style='color:{ratio_color}'>{ratio:+.2f}%</span>
            <span style='color:{WHITE}; padding-left:8px;'>振:</span><span style='color:{amplitude_color}'>{amplitude:6.2f}%</span>
        </div>
        <hr style='margin:2px 0;'>
        <div style='font-family:monospace; white-space:nowrap;'>
            <span style='color:{C_MA5}'>M5:{ma5_v:.2f}</span>
            <span style='color:{C_MA10}; padding-left:8px;'>M10:{ma10_v:.2f}</span><br>
            <span style='color:{C_MA20}'>M20:{ma20_v:.2f}</span>
            <span style='color:{C_MA60}; padding-left:8px;'>M60:{ma60_v:.2f}</span>
        </div>
        <hr style='margin:2px 0;'>
        <div style='font-family:monospace; white-space:nowrap;'>
            <span style='color:#00E5FF; font-weight:bold;'>通道:</span> <span style='color:#A0A0A0;'>中:{c_mid_s}</span> <span style='color:#00B4FF;'>上:{c_up_s}</span> <span style='color:#FF9900;'>下:{c_dn_s}</span><br>
            <span style='color:#FF4444;'>TDX量化支撑:</span> <span style='color:#FF4444; font-weight:bold;'>{cdp_supp_val:.2f}</span>&nbsp;&nbsp;<span style='color:#FFFF00;'>反转:</span> <span style='color:#FFFF00; font-weight:bold;'>{cdp_rev_val:.2f}</span>
        </div>
        {supp_line_html}
        <div style='color:#FFFFFF; font-family:monospace; margin-top:2px; white-space:nowrap;'>{date_str}</div>
        """
        
        signal = next((s for s in self.current_kline_signals if s.bar_index == idx), None)
        if signal:
            text += f"""
            <hr>
            <div style='color:#FFD700; font-family:monospace; white-space:nowrap;'><b>动作:</b> {signal.signal_type.value}</div>
            <div style='color:#FFD700; font-family:monospace; white-space:normal; word-break:break-all;'><b>理由:</b> {signal.reason}</div>
            """
        return text

    def _show_kline_detail_window(self, idx, force=False):
        """显示指定 K 线的悬浮详情窗 (悬停后才显示，通达信智能跟随避让光标；force=True 为双击主动锁定唤起)"""
        if not hasattr(self, 'kline_detail_win') or not self.kline_detail_win:
            return
        if self.day_df.empty or idx < 0 or idx >= len(self.day_df):
            return

        # 校验物理光标是否在 K 线图内，若非强制模式且不在视口内，严禁弹到其他屏幕或外部应用
        if not force and not self._is_cursor_in_kline_viewport():
            self.kline_detail_win.hide()
            return

        row = self.day_df.iloc[idx]
        text = self._build_crosshair_detail_html(idx, row)

        self.kline_detail_win.label.setText(text)
        self.kline_detail_win.label.adjustSize()
        self.kline_detail_win.adjustSize()

        # 通达信同款智能跟随避让：光标在右半侧显示在左边，在左半侧显示在右边，杜绝遮挡当前 K 线
        if not getattr(self.kline_detail_win, 'is_custom_positioned', False):
            cursor_pos = self._get_global_cursor_pos()
            win_w = self.kline_detail_win.width()
            win_h = self.kline_detail_win.height()

            try:
                target_w = getattr(self, 'kline_widget', None) or getattr(self, 'kline_plot', None)
                plot_rect = target_w.mapToGlobal(QtCore.QPoint(0, 0))
                plot_w = target_w.width()
                if cursor_pos.x() > plot_rect.x() + plot_w * 0.5:
                    target_x = cursor_pos.x() - win_w - 20
                else:
                    target_x = cursor_pos.x() + 20
                
                target_y = cursor_pos.y() - win_h // 2
                # ⭐ 严格绑定主窗口所在的屏幕，绝不向通达信或其他屏幕漂移
                screen = None
                if hasattr(target_w, 'screen'):
                    screen = target_w.screen()
                if not screen:
                    screen = QtGui.QGuiApplication.screenAt(plot_rect) or QtGui.QGuiApplication.primaryScreen()
                if screen:
                    scr_geo = screen.availableGeometry()
                    target_x = max(scr_geo.left() + 10, min(target_x, scr_geo.right() - win_w - 10))
                    target_y = max(scr_geo.top() + 10, min(target_y, scr_geo.bottom() - win_h - 10))
                self.kline_detail_win.move(int(target_x), int(target_y))
            except Exception:
                self.kline_detail_win.move(cursor_pos.x() + 20, cursor_pos.y() + 20)

        self.kline_detail_win.show()

    def _update_crosshair_ui(self, idx, y_price=None):
        """
        核心 UI 更新逻辑：更新十字交叉线、通达信线位价格标签、顶部指标
        """
        if self.day_df.empty or idx < 0 or idx >= len(self.day_df):
            self._hide_crosshair()
            return

        row = self.day_df.iloc[idx]
        if y_price is None:
            y_price = row.get('close', 0)

        # 更新十字线位置
        self.vline.setPos(idx)
        self.hline.setPos(y_price)
        self.vline.setVisible(True)
        self.hline.setVisible(True)

        # 实时更新通达信同款线位浮动标签与 Y 轴游标
        self._update_line_price_tag(idx, y_price)

        # 动态更新 K 线顶部 MA/布林等指标值
        self._update_ma_legend(idx)

    def zoom_kline(self, in_=True):
        """
        通达信模式：上下键缩放
        通达信权威法则：当前显示的 K 线数据位置始终保持最右侧不变，下放大左侧（显示更多历史），上缩小左侧（向右收缩看近期）
        """
        if not hasattr(self, 'day_df') or self.day_df is None or self.day_df.empty:
            return

        total_bars = len(self.day_df)
        RIGHT_MARGIN = 2  # 与 _reset_kline_view 统一的右侧呼吸边距 (2根)
        x_fixed_max = float(total_bars + RIGHT_MARGIN)

        vb = self.kline_plot.vb
        cur_range = vb.viewRange()[0]
        cur_min = float(cur_range[0])
        cur_max = float(cur_range[1])
        cur_span = max(10.0, cur_max - cur_min)

        # 通达信手感缩放步长因子 (每次增减约 25% 的 K 线跨度)
        factor = 1.25

        # 下放大左侧（显示更多历史，跨度增大），上缩小左侧（向右收缩看近期，跨度缩小）
        new_span = cur_span / factor if in_ else cur_span * factor
        min_span = min(15.0, float(total_bars + RIGHT_MARGIN))
        max_span = float(total_bars + RIGHT_MARGIN + 1)
        new_span = max(min_span, min(max_span, new_span))

        # ⭐ 通达信权威核心法则：始终保持最右侧的数据显示不变！
        new_max = x_fixed_max
        new_min = new_max - new_span

        # 更新 X 轴视口
        vb.setXRange(new_min, new_max, padding=0)

        # 如果十字光标超出新的可视范围，优雅隐藏
        cur_cross_idx = getattr(self, 'current_crosshair_idx', -1)
        if cur_cross_idx >= 0 and (cur_cross_idx < new_min or cur_cross_idx > new_max):
            self._hide_crosshair()

        # 联动自适应当前可视范围的 Y 轴高低点 (包络视野内所有历史波段极值)
        self._auto_fit_visible_y_range(new_min, new_max)

    def _auto_fit_visible_y_range(self, x_min, x_max):
        """自适应调整当前可视区域内的 Y 轴价格范围，确保露出历史高低点完全包络"""
        if not hasattr(self, 'day_df') or self.day_df is None or self.day_df.empty:
            return

        total_bars = len(self.day_df)
        vis_start = int(max(0, x_min))
        vis_end = int(min(total_bars, x_max + 1))

        if vis_start < vis_end and vis_start < len(self.day_df):
            sub_df = self.day_df.iloc[vis_start:vis_end]
            if not sub_df.empty and 'high' in sub_df.columns and 'low' in sub_df.columns:
                high_max = float(sub_df['high'].max())
                low_min = float(sub_df['low'].min())
                if high_max > low_min > 0:
                    span_y = high_max - low_min
                    margin = span_y * 0.06  # 6% 上下留白
                    self.kline_plot.vb.setYRange(low_min - margin, high_max + margin, padding=0)

    def move_crosshair(self, step):
        """通达信模式：左右键移动十字光标并显示信息"""
        if self.day_df.empty:
            return
        
        if self.current_crosshair_idx < 0:
            self.current_crosshair_idx = len(self.day_df) - 1
            
        new_idx = self.current_crosshair_idx + step
        if 0 <= new_idx < len(self.day_df):
            self.current_crosshair_idx = new_idx
            self._update_crosshair_ui(new_idx)
            self._show_kline_detail_window(new_idx)
            self.hline.setVisible(True)
            self.crosshair_label.setVisible(False)
            
            # 自动调整视图范围，确保当前焦点可见
            self._ensure_idx_visible(new_idx)

    def _ensure_idx_visible(self, idx):
        """确保索引 idx 在 K 线图中可见"""
        vb = self.kline_plot.vb
        x_range = vb.viewRange()[0]
        margin = 5 # 边缘留白
        
        if idx < x_range[0] + margin:
            vb.setXRange(idx - margin, idx - margin + (x_range[1] - x_range[0]), padding=0)
        elif idx > x_range[1] - margin:
            vb.setXRange(idx + margin - (x_range[1] - x_range[0]), idx + margin, padding=0)

    def _refresh_stock_signal_cache(self, code):
        """[PERF/NEW] 预过滤并缓存当前股票的历史信号点 (SignalPoint 列表)"""
        from signal_types import SignalPoint, SignalType, SignalSource
        
        if not hasattr(self, '_hist_df_cache') or self._hist_df_cache.empty:
            self._current_stock_signals = []
            return

        # 锁定当前过滤代码
        self._last_signals_stock_code = code

        # 1. 过滤当前代码
        stock_signals_df = self._hist_df_cache[self._hist_df_cache['code'] == str(code)]
        if stock_signals_df.empty:
            self._current_stock_signals = []
            return

        # 2. 构建日期映射 (用于获取 bar_index)
        dates = self.day_df.index
        # 优化：使用类属性缓存好的 date_map，如果没有则动态创建
        date_map = getattr(self, '_cached_date_map', {})
        if not date_map or len(date_map) != len(dates):
            date_map = {_to_date_str_safe(d): i for i, d in enumerate(dates)}
            self._cached_date_map = date_map
        
        new_signals = []
        for row in stock_signals_df.itertuples(index=False):
            sig_date = str(row.date).split()[0]
            if sig_date in date_map:
                idx = date_map[sig_date]
                y_p = row.price if pd.notnull(row.price) else self.day_df.iloc[idx]['close']
                action = str(row.action)
                
                is_buy = 'Buy' in action or '买' in action or 'ADD' in action
                stype = SignalType.BUY if is_buy else SignalType.SELL
                if "VETO" in action: stype = SignalType.VETO
                source = SignalSource.SHADOW_ENGINE if "SHADOW" in action else SignalSource.STRATEGY_ENGINE

                new_signals.append(SignalPoint(
                    code=code, timestamp=sig_date, bar_index=idx, price=y_p,
                    signal_type=stype, source=source, reason=str(row.reason),
                    debug_info=getattr(row, 'indicators', {})
                ))
        
        self._current_stock_signals = new_signals
        # logger.debug(f"[PERF] Refreshed signal cache for {code}: {len(new_signals)} points")

    def _on_initial_loaded(self, code, day_df, tick_df, signal_history_df=None):
        # ⭐ [ATOMIC RENDER] 锁定 UI 更新，合而为一，防止碎片化闪烁
        was_enabled = self.updatesEnabled()
        if was_enabled: self.setUpdatesEnabled(False)
        try:
            self._on_initial_loaded_logic(code, day_df, tick_df, signal_history_df)
        finally:
            if was_enabled:
                self.setUpdatesEnabled(True)
                self.update() # 强制最后合成为完整一帧渲染

    def _on_initial_loaded_logic(self, code, day_df, tick_df, signal_history_df=None):
        # 0. ⚡ 数据合法性检查
        if code != self.current_code:
            logger.debug(f"[Rapid Browse] Discarding outdated result for {code}")
            return

        # 1. ⚡ 信号/基准数据初始化 (必须先构建一个干净特 local_day_df)
        local_day_df = pd.DataFrame()
        is_intraday = self.realtime and cct.get_work_time_duration()

        if day_df is not None and not day_df.empty:
            local_day_df = day_df.copy()
            # [FIX] 按照用户要求：无论何种模式，索引格式都统一为 %Y-%m-%d (KISS)
            local_day_df.index = pd.to_datetime(local_day_df.index).strftime('%Y-%m-%d')

            # 统一列名: volume -> vol
            if 'volume' in local_day_df.columns and 'vol' not in local_day_df.columns:
                local_day_df['vol'] = local_day_df['volume']

            # 盘中剥离今日（如有），由后续实时 Tick 重新构建，确保极值精度
            # [FIX] 仅针对日线周期执行剥离。非日线周期（如周线、分时）保留最后一行以便“幽灵K”模式更新最后一根 Bar
            today_str = pd.Timestamp.today().strftime('%Y-%m-%d')
            if (is_intraday or self._debug_realtime) and self.resample == 'd':
                local_day_df = local_day_df[local_day_df.index < today_str]

        # 2. ⚡ 信号缓存刷新 (依赖 local_day_df 的索引)
        if signal_history_df is not None and not signal_history_df.empty:
            self._hist_df_cache = signal_history_df
            self._hist_df_last_load = time.time()

        # 3. ⚡ 实时数据捕获 (Ghost Bar Source)
        effective_tick_df = None
        if tick_df is not None and not tick_df.empty:
            effective_tick_df = tick_df
        elif self._tick_cache.get(code):
            effective_tick_df = self._tick_cache[code].get("tick_df")
        
        # [REMOVED] Sync Fetch for {code} in Standard Mode -> Moved to background thread
        # The background DataLoaderThread already performs this fetch.
        # Doing it here again synchronously blocks the UI thread for 1-3 seconds.

        # 4. ⚡ 数据整合 (原子合成)
        if effective_tick_df is not None and not effective_tick_df.empty:
            today_bar = tick_to_daily_bar(effective_tick_df)
            if not today_bar.empty:
                # 统一今日 Bar 指标与日期
                today_idx = pd.to_datetime(today_bar.index[0]).strftime('%Y-%m-%d')
                today_bar['vol'] = today_bar['volume'] if 'volume' in today_bar.columns else 0
                
                # 合并逻辑：即使没有历史数据，也至少要显示今日这一根 K
                if local_day_df.empty:
                    local_day_df = today_bar.copy()
                    local_day_df.index = [today_idx]
                else:
                    today_bar_aligned = today_bar.reindex(columns=local_day_df.columns, fill_value=0)
                    
                    # [FIX] 幽灵K整合逻辑增强：支持周/月等非日线周期的“智能末尾更新”
                    # 检查最后一行是否属于同一个周期（如同一周、同一月）
                    last_idx = local_day_df.index[-1]
                    if self._check_is_same_period(last_idx, today_idx):
                        # 属于同一个周期，执行融合 (补到最后一周/月上)
                        target_idx = last_idx
                        new_row = today_bar_aligned.iloc[0]
                        self._update_day_df_row_with_ghost_logic(local_day_df, target_idx, new_row)
                    else:
                        # 不同周期则追加 (如周一新起一根周线，或者日线下切换到新的一天)
                        # 注意：索引依然遵循统一要求的 %Y-%m-%d
                        local_day_df.loc[today_idx] = today_bar_aligned.iloc[0]

        # 5. ⚡ 统一状态赋值并执行唯一渲染
        if not local_day_df.empty:
            self.raw_day_df = local_day_df.copy()  # ⭐ 备份全量原始日线数据供历史切片回溯使用
            self.day_df = local_day_df 
            self.current_day_df_code = code

            # [NEW] 专门备份原始日线数据供 SBC/策略分析使用（仅在 resample='d' 时更新）
            if self.resample == 'd':
                self.daily_df_raw = self.day_df.copy()
            
            # ⏱️ [HISTORY SLICE] 历史切片联动同步
            latest_date_str = str(local_day_df.index[-1]).split()[0]
            if hasattr(self, 'date_cutoff_edit') and hasattr(self, 'cb_slice_enable'):
                if not self.cb_slice_enable.isChecked():
                    self.date_cutoff_edit.blockSignals(True)
                    self.date_cutoff_edit.setDate(QDate.fromString(latest_date_str, "yyyy-MM-dd"))
                    self.date_cutoff_edit.blockSignals(False)
                else:
                    cutoff_str = self.date_cutoff_edit.date().toString("yyyy-MM-dd")
                    sliced = local_day_df[local_day_df.index <= cutoff_str]
                    if len(sliced) >= 5:
                        self.day_df = sliced.copy()
                        if cutoff_str < latest_date_str:
                            effective_tick_df = None

            if hasattr(self, 'btn_slice_calendar'):
                if hasattr(self, 'cb_slice_enable') and self.cb_slice_enable.isChecked():
                    cutoff_str = self.date_cutoff_edit.date().toString("MM-dd")
                    self.btn_slice_calendar.setText(f"📅{cutoff_str}")
                else:
                    self.btn_slice_calendar.setText("📅")
            if hasattr(self, 'slice_floating_bar') and self.slice_floating_bar:
                self.slice_floating_bar.reposition()

            # 刷新信号坐标系
            self._refresh_stock_signal_cache(code)
            # 更新标题
            self._update_plot_title(code, self.day_df, effective_tick_df)

            # --- 最终原子渲染 ---
            with timed_ctx(f"AtomicRender:{code}", warn_ms=800):
                self.render_charts(code, self.day_df, effective_tick_df, force=True)
            
            self._last_kline_render_time[code] = time.time()
        else:
            logger.warning(f"[InitialLoad] No displayable data for {code}")

    def _need_ghost_bar(self,day_df):
        if day_df is None or day_df.empty:
            return False

        last_hist_date = _to_date_str_safe(day_df.index[-1]).split()[0]
        today_str = pd.Timestamp.now().strftime('%Y-%m-%d')
        last_trade_date = cct.get_last_trade_date()

        now = pd.Timestamp.now()
        today = now.date()
        last_hist_dt = pd.to_datetime(day_df.index[-1]).date()
        is_trade_day = cct.get_trade_date_status()
        # 是否在交易时段
        t = now.time()
        in_session = (
            (t >= pd.to_datetime("09:30").time() and t <= pd.to_datetime("11:30").time()) or
            (t >= pd.to_datetime("13:00").time() and t <= pd.to_datetime("15:00").time())
        )
        # ===============================
        # ① 历史数据是否缺失最近交易日
        # ===============================
        missing_last_trade_bar = last_hist_date < last_trade_date
        if missing_last_trade_bar:
            logger.warning(
                f"[KLINE DATA MISSING] Last hist date {last_hist_date} "
                f"< last trade date {last_trade_date} — 日线缺失最近交易日数据 (个股可能处于停牌、数据断档或已退市状态)"
            )

        # ===============================
        # ② 是否需要画“临时K线”
        # ===============================
        # 两种情况要画：
        # A. 正常盘中今日K
        # B. 历史数据断档，需要补偿K

        need_ghost_bar = (
            (is_trade_day and in_session and last_hist_dt < today)  # 正常今日实时K
            or
            missing_last_trade_bar  # 数据缺失补偿K
        )

        # free_time_resample = cct.get_work_time() and self.resample not in ['d']
        return need_ghost_bar 


    def on_realtime_update(self, code, tick_df, today_bar, skip_render=False):
        """实时更新（高水位保护合并策略）"""
        now_ts = time.time()
        
        # 0. ⚡ 缓存新鲜度校验
        cached = self._tick_cache.get(code)
        if cached and cached.get('ts', 0) > now_ts + 0.1: # 异常未来包或略旧于当前的直接略过
             # 如果已经有更新的缓存，则不再接受 Pipe 中延迟的旧包
             if tick_df is not None and len(tick_df) < len(cached.get('tick_df', [])):
                 return

        self._tick_cache[code] = {
            'tick_df': tick_df, 'today_bar': today_bar, 'ts': now_ts
        }

        if today_bar is None or today_bar.empty:
            if tick_df is not None and not tick_df.empty:
                today_bar = tick_to_daily_bar(tick_df)
                self._tick_cache[code]['today_bar'] = today_bar
            else: return

        # 1. ⚡ 状态匹配校验
        if code != self.current_day_df_code: return
        if not self._debug_realtime and (not self.realtime or code != self.current_code): return
        if skip_render: return

        # 2. ⚡ 索引与列名对齐
        today_idx = pd.to_datetime(today_bar.index[0]).strftime('%Y-%m-%d')
        today_bar.index = [today_idx]
        today_bar['vol'] = today_bar['volume'] if 'volume' in today_bar.columns else 0

        # 数值列精度
        for col in ['open', 'high', 'low', 'close']:
            if col in today_bar.columns:
                today_bar[col] = pd.to_numeric(today_bar[col], errors='coerce').round(2)

        # 3. ⚡ 补全实时指标
        if not self.df_all.empty:
            stock_row = self.df_all.loc[code] if code in self.df_all.index else None
            if stock_row is not None:
                for col in ['ma5d','ma10d','ma20d','ma60d','Rank','win','slope','macddif','macddea','macd']:
                    if col in stock_row.index and col not in today_bar.columns:
                        today_bar[col] = stock_row[col]

        # 4. ⚡ “高水位”合并机制 (High-water mark merger)
        is_existing = False
        target_idx = today_idx
        
        if not self.day_df.empty:
            last_idx = self.day_df.index[-1]
            if self._check_is_same_period(last_idx, today_idx):
                is_existing = True
                target_idx = last_idx
            else:
                is_existing = False
                target_idx = today_idx
        else:
            is_existing = False
            target_idx = today_idx

        if is_existing:
            new_row = today_bar.iloc[0]
            self._update_day_df_row_with_ghost_logic(self.day_df, target_idx, new_row)
        else:
            # 索引对齐追加 (遵循统一的 %Y-%m-%d 格式)
            today_bar_aligned = today_bar.reindex(columns=self.day_df.columns, fill_value=0)
            self.day_df.loc[target_idx] = today_bar_aligned.iloc[0]

        # 统一入口合并请求并补发末包，避免双层节流丢失最后一次更新。
        self.render_charts(code, self.day_df, tick_df)
        self._last_kline_render_time[code] = time.time()

    def on_realtime_update_slow(self, code, tick_df, today_bar):
        """处理实时分时与幽灵 K 线更新"""
        # 0. 永远缓存最新数据
        self._tick_cache[code] = {
            'tick_df': tick_df,
            'today_bar': today_bar,
            'ts': time.time()
        }

        if today_bar is None or today_bar.empty:
            return

        # 1. 严格检查：如果当前加载的历史 K 线不是这只股票，则不合并，防止“串号”
        if code != self.current_day_df_code:
             return

        # ⭐ 允许休盘期间的“首笔”或强制更新。抓取是否继续由后台 worker 控制。
        if not self._debug_realtime and (not self.realtime or code != self.current_code):
            return

        # --- 2. 统一索引与格式化 ---
        today_bar = today_bar.copy()
        datetime_index = pd.to_datetime(today_bar.index)
        today_idx = datetime_index.strftime('%Y-%m-%d')[0]
        today_bar.index = [today_idx]
        today_bar['vol'] = today_bar['volume']  # 统一列名

        # 数值列精度处理
        num_cols = ['open', 'high', 'low', 'close']
        for col in num_cols:
            if col in today_bar.columns:
                today_bar[col] = round(pd.to_numeric(today_bar[col], errors='coerce'), 2)

        # --- 3. 补全实时指标 (Rank, win 等) ---
        if not self.df_all.empty:
            stock_row = pd.DataFrame()
            if code in self.df_all.index:
                stock_row = self.df_all.loc[[code]]
            elif 'code' in self.df_all.columns:
                stock_row = self.df_all[self.df_all['code'] == code]

            if not stock_row.empty:
                for col in ['ma5d', 'ma10d', 'ma20d', 'ma60d', 'Rank', 'win', 'slope', 'macddif', 'macddea', 'macd']:
                    if col in stock_row.columns:
                        today_bar[col] = stock_row[col].iloc[0]

        # --- 4. 合并到主数据集 ---
        # ⭐ [FIX] 前置去重：确保主数据集索引唯一
        if self.day_df.index.duplicated().any():
            self.day_df = self.day_df[~self.day_df.index.duplicated(keep='last')]

        # [FIX] 考虑周线/月线等非日线周期的合并逻辑 (同周期判定)
        is_existing = False
        target_idx = today_idx
        if not self.day_df.empty:
            last_idx = self.day_df.index[-1]
            if self._check_is_same_period(last_idx, today_idx):
                is_existing = True
                target_idx = last_idx
            else:
                is_existing = False
                target_idx = today_idx
        else:
            is_existing = False
            target_idx = today_idx

        if is_existing:
            # 覆盖/更新最后一行 (属于同一个周/月周期)
            today_row = today_bar.iloc[0]
            self._update_day_df_row_with_ghost_logic(self.day_df, target_idx, today_row)
            logger.debug(f"[RT] Updated period bar for {code} (resample:{self.resample})")
        else:
            # 新增一行 (新的一天或新的一周)
            today_bar_aligned = today_bar.reindex(columns=self.day_df.columns)
            today_bar_aligned.index = [target_idx]
            self.day_df = pd.concat([self.day_df, today_bar_aligned])
            logger.debug(f"[RT] Appended new period bar for {code} (resample:{self.resample})")

        # --- 5. 渲染图表 (节流优化) ---
        now = time.time()
        last_render = self._last_kline_render_time.get(code, 0)
        
        # ⚡ 如果距离上次渲染不足 1s，且不是由于切换股票引发的强制刷新，则跳过
        # 注意: 手动切换股票(render_charts)会更新 _last_kline_render_time，所以这里主要限制高频 tick 带来的重绘
        if now - last_render < self._render_throttle_interval:
            # logger.debug(f"[Throttle] Skipping render for {code} (Interval: {now-last_render:.2f}s)")
            return

        with timed_ctx("render_charts_realtime_slow", warn_ms=200):
            self.render_charts(code, self.day_df, tick_df)
            # 更新最后渲染时间
            self._last_kline_render_time[code] = time.time()




    def _check_is_same_period(self, date1, date2):
        """[HELPER] 判断两个日期是否属于 self.resample 定义下的同一个周期"""
        if not date1 or not date2: return False
        try:
            d1 = pd.to_datetime(date1).date()
            d2 = pd.to_datetime(date2).date()
            
            if self.resample == 'd':
                return d1 == d2
                
            # 兼容 45d, 3M, 3m, w, m 等所有使用 label='right' 的 pandas resample 周期
            # 因为 day_df 的最后一个 index (d1) 往往是该周期（如月末、季末、周五）的【结束边界】。
            # 如果实时日期 (d2) 小于等于这个结束边界（d2 <= d1），说明实时行情仍属于这个未走完的 K 线。
            return d2 <= d1
                
        except Exception as e:
            logger.error(f"[PeriodCheck] Error comparing {date1} and {date2}: {e}")
            return False

    def _update_day_df_row_with_ghost_logic(self, df, idx, new_row):
        """[HELPER] 统一的高水位合并逻辑 (Ghost K 线专用)"""
        # --- 极值保护核心逻辑 ---
        if pd.notna(new_row.get('high')):
            df.at[idx, 'high'] = max(df.at[idx, 'high'], new_row['high'])
        if pd.notna(new_row.get('low')):
            # 如果原先是 0，则直接用 new_row
            old_low = df.at[idx, 'low']
            df.at[idx, 'low'] = min(old_low, new_row['low']) if old_low > 0 else new_row['low']
        
        # Open 只在原先为空或 0 时更新
        if pd.isna(df.at[idx, 'open']) or df.at[idx, 'open'] <= 0:
            df.at[idx, 'open'] = new_row.get('open', 0)
            
        # Close 和 Volume 始终相信最新包
        df.at[idx, 'close'] = new_row.get('close', df.at[idx, 'close'])
        
        # 对于 Volume，由于 today_bar 是当日累计，这里根据 resample 决定是累加还是替换
        if self.resample == 'd':
            df.at[idx, 'vol'] = max(df.at[idx, 'vol'], new_row.get('vol', 0))
        else:
            # 非日线模式下，我们这里的 new_row 依然是当日累计
            # 实际上对于周线月线，我们需要的是累加。
            # 这里简单起见，依然取 max，因为 new_row 的 vol 会随时间增长
            df.at[idx, 'vol'] = max(df.at[idx, 'vol'], new_row.get('vol', 0))

    def _init_theme_selector(self):
        self.toolbar.addSeparator()
        self.toolbar.addWidget(QLabel("Theme:"))

        self.theme_cb = QComboBox()
        self.theme_cb.addItems(['light', 'dark'])
        self.theme_cb.setCurrentText(self.qt_theme)
        self.theme_cb.currentTextChanged.connect(self.on_theme_changed)

        self.toolbar.addWidget(self.theme_cb)


    def on_theme_changed(self, text):
        self.qt_theme = text
        self.apply_qt_theme()

    def _apply_pg_theme_to_plot(self, plot):
        """为单个 PlotItem 应用主题（坐标轴、标题、背景等）"""
        vb = plot.getViewBox()

        # 1. 确定图表亮度与背景色
        if getattr(self, 'custom_bg_chart', None):
            bg_color = self.custom_bg_chart
            chart_text_color = self._get_contrast_color(bg_color)
            is_dark = (chart_text_color == "#F0F0F0")
        else:
            is_dark = (self.qt_theme == 'dark')
            bg_color = '#111111' if is_dark else '#FFFFFF'

        # 2. 根据亮度配置辅助色
        if is_dark:
            axis_color = '#CCCCCC'
            border_color = '#555555'
            title_color = '#EEEEEE'
        else:
            axis_color = '#000000'
            border_color = '#BBBBBB'
            title_color = '#000000'

        # 应用背景与边框
        vb.setBackgroundColor(bg_color)
        vb.setBorder(pg.mkPen(border_color, width=1))

        # 3. 设置坐标轴与文字颜色
        for ax_name in ('left', 'bottom', 'right', 'top'):
            ax = plot.getAxis(ax_name)
            if ax is not None:
                ax.setPen(pg.mkPen(axis_color, width=1))
                ax.setTextPen(pg.mkPen(axis_color))

        if hasattr(plot, 'titleLabel'):
            plot.titleLabel.item.setDefaultTextColor(QColor(title_color))

        # 网格
        plot.showGrid(x=True, y=True, alpha=0.3)

    def _get_contrast_color(self, bg_hex):
        """根据背景色亮度返回黑色或白色的前景文字色"""
        if not bg_hex or bg_hex == 'transparent':
            return "#e6e6e6" if self.qt_theme == 'dark' else "#000000"
        try:
            bg_hex = bg_hex.lstrip('#')
            if len(bg_hex) == 3:
                bg_hex = ''.join([c*2 for c in bg_hex])
            r, g, b = int(bg_hex[0:2], 16), int(bg_hex[2:4], 16), int(bg_hex[4:6], 16)
            luminance = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255
            return "#000000" if luminance > 0.5 else "#F0F0F0"
        except:
            return "#000000"

    def _apply_widget_theme(self, widget):
        """Apply theme to GraphicsLayoutWidget (Enhanced)"""
        if self.custom_bg_chart:
            bg = self.custom_bg_chart
        else:
            bg = '#111111' if self.qt_theme == 'dark' else '#FFFFFF'
            
        widget.setBackground(bg)
        border = "#555555" if self.qt_theme == 'dark' else "#d0e5f5"
        widget.setStyleSheet(f"""
            QGraphicsView {{
                border: 1px solid {border};
                background-color: {bg};
            }}
        """)



    def apply_qt_theme(self):
        """Apply Qt theme / color scheme (Enhanced for dynamic backgrounds)"""
        current_sizes = self.main_splitter.sizes()
        
        # 1. 确定背景色与前景文字色
        if self.custom_bg_app:
            bg_main = self.custom_bg_app
            color_text = self._get_contrast_color(bg_main)
            is_dark = (color_text == "#F0F0F0")
        else:
            is_dark = (self.qt_theme == 'dark')
            # [THEME UPDATE] Match Hotlist/SignalLog Panel (Darker #1e1e1e)
            bg_main = "#1e1e1e" if is_dark else "#f2faff"
            color_text = "#e6e6e6" if is_dark else "#000000"

        # 2. 生成全局样式表
        if is_dark:
            # 深色基调 (Premium Dark)
            border_color = "#333333"
            # Gold Selection
            item_selected = "rgba(255, 215, 0, 80)"
            header_bg = "#2a2a2a"
            decision_bg = "#1a1a1a"
        else:
            # 浅色基调 (Trader Blue 风格)
            border_color = "#b3d7ff"
            item_selected = "#cce8ff"
            header_bg = "#eef7ff"
            decision_bg = "#e1f3ff"

        self.setStyleSheet(f"""
            QWidget {{
                background-color: {bg_main};
                color: {color_text};
            }}
            #DecisionPanel {{
                background-color: {decision_bg if not self.custom_bg_app else 'transparent'};
                border-top: 1px solid {border_color};
            }}
            QMenuBar {{
                background-color: {bg_main};
                color: {color_text};
                border-bottom: 1px solid {border_color};
            }}
            QMenuBar::item:selected {{
                background-color: {item_selected};
            }}
            QMenu {{
                background-color: {bg_main if is_dark else '#ffffff'};
                color: {color_text};
                border: 1px solid {border_color};
            }}
            QMenu::item:selected {{
                background-color: #0078d4;
                color: #ffffff;
            }}
            QTableWidget, QTreeWidget, QHeaderView::section {{
                background-color: {bg_main if not is_dark else '#1e1e1e'};
                color: {color_text};
                gridline-color: {border_color};
            }}
            QHeaderView::section {{
                background-color: {header_bg};
                border: 1px solid {border_color};
                padding: 4px;
            }}
            /* Unified Gold Selection */
            QTableWidget::item:selected, QTreeWidget::item:selected {{
                background-color: {item_selected};
                color: #FFFFFF;
                font-weight: bold;
            }}
            QComboBox, QPushButton {{
                background-color: {decision_bg if not self.custom_bg_app else 'rgba(255,255,255,50)'};
                border: 1px solid {border_color};
                border-radius: 4px;
                padding: 4px;
                color: {color_text};
            }}
            QComboBox::drop-down, QPushButton:hover {{
                background-color: {item_selected};
            }}
            QSplitter::handle {{
                background-color: {border_color};
            }}
        """)

        # 2.1 更新标签颜色（处理“看不清”的问题）
        if hasattr(self, 'decision_label'):
            label_color = "#00FF00" if is_dark else "#006400" # 深绿或翠绿
            self.decision_label.setStyleSheet(f"color: {label_color}; font-weight: bold; background: transparent;")
        if hasattr(self, 'supervision_label'):
            super_color = "#FFD700" if is_dark else "#B8860B" # 金色或暗金
            self.supervision_label.setStyleSheet(f"color: {super_color}; background: transparent;")

        # 3. 确定图表亮度（独立于界面亮度，确保坐标轴可见）
        if self.custom_bg_chart:
            # 根据图表背色计算图表文字色
            chart_text_color = self._get_contrast_color(self.custom_bg_chart)
            is_chart_dark = (chart_text_color == "#F0F0F0")
        else:
            is_chart_dark = is_dark

        # 4. 应用图表全局配置
        pg.setConfigOption('background', self.custom_bg_chart if self.custom_bg_chart else ('k' if is_dark else 'w'))
        pg.setConfigOption('foreground', 'w' if is_chart_dark else 'k')

        self._apply_widget_theme(self.kline_widget)
        self._apply_widget_theme(self.tick_widget)

        self._apply_pg_theme_to_plot(self.kline_plot)
        self._apply_pg_theme_to_plot(self.tick_plot)
        if hasattr(self, 'volume_plot'):
             self._apply_pg_theme_to_plot(self.volume_plot)

        # 4. 刷新渲染
        if self.current_code:
            self.render_charts(self.current_code, self.day_df, getattr(self, 'tick_df', pd.DataFrame()))

        # 5. 恢复分割器手柄样式与尺寸
        handle_color = border_color
        self.main_splitter.setStyleSheet(f"QSplitter::handle {{ background-color: {handle_color}; width: 4px; }}")
        
        if any(current_sizes):
            logger.debug(f'load_layout_preset current_sizes: {current_sizes}')
            self.main_splitter.setSizes(current_sizes)

        # [THEME PROPAGATION] Sync theme with child panels
        if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
            self.hotlist_panel.apply_theme(is_dark)
        
        if hasattr(self, 'signal_log_panel') and self.signal_log_panel:
            self.signal_log_panel.apply_theme(is_dark)

        # [NEW] Init Hotspot Menu
        self._init_hotspot_menu()

    def _init_hotspot_menu(self):
        """初始化热点跟踪与信号日志菜单 (优化版：集成了快捷键逻辑)"""
        if hasattr(self, '_hotspot_action'):
            return

        menubar = self.menuBar()
        # 1. 热点跟踪
        self._hotspot_action = QAction("🔥 热点跟踪(Alt+H)", self)
        self._hotspot_action.setShortcut(QKeySequence("Alt+H")) 
        self._hotspot_action.triggered.connect(self._toggle_hotlist_panel)
        # 即使窗口在前台，也允许全局生效 (Application-level)
        self._hotspot_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        menubar.addAction(self._hotspot_action)
 
        # 2. 信号日志
        self._signal_log_action = QAction("📋 信号日志(Alt+L)", self)
        self._signal_log_action.setShortcut(QKeySequence("Alt+L"))
        self._signal_log_action.triggered.connect(self._toggle_signal_log)
        self._signal_log_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        menubar.addAction(self._signal_log_action)
        
        # 3. 语音播报
        is_paused = getattr(self, '_voice_paused', False)
        
        # 补齐已存在的面板状态
        if hasattr(self, 'hotlist_panel'):
             self.hotlist_panel._voice_paused = is_paused
        
        if is_paused and hasattr(self, 'voice_thread') and self.voice_thread:
            self.voice_thread.pause()
            logger.info("StartUp: Voice system initialized to PAUSED state.")
        elif not is_paused:
            # 🚀 [NEW] 如果启动时状态为开启，同步通知主程序静音，维持双端互斥
            # 避免出现 Visualizer 播报时，主程序也在后台“偷跑”播报的情况
            self._send_voice_state_to_main_app(enabled=False)
            logger.info("StartUp: Voice system ACTIVE. Requesting Monitor silence.")
             
        text = "🔇 热点播报: 关(Alt+O)" if is_paused else "🔊 热点播报: 开(Alt+O)"
        self.voice_action = QAction(text, self)
        self.voice_action.setShortcut(QKeySequence("Alt+O"))
        self.voice_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self.voice_action.setStatusTip("点击开启/关闭热点信号语音播报")
        self.voice_action.triggered.connect(self._toggle_hotlist_voice)
        menubar.addAction(self.voice_action)

        # [NEW] 📜 日志开关 (记忆加载)
        is_log_on = getattr(self, 'verbose_log_enabled', False)
        log_text = "📜 日志: 开" if is_log_on else "📜 日志: 关"
        self.log_toggle_action = QAction(log_text, self)
        self.log_toggle_action.setStatusTip("开启/关闭控制台详细信号计算日志")
        self.log_toggle_action.triggered.connect(self._toggle_verbose_log)
        menubar.addAction(self.log_toggle_action)

        # --- [NEW] 指数快捷按钮 (使用标准 Action 以确保在菜单栏顶层可见) ---
        # index_map = {"999999": " 上证", "399001": " 深证", "399006": " 创业","899050": " 北证50" ,"159915": " 创ETF","588930":"科创ETF"}
        index_map = {"999999": " 上证", "399001": " 深证", "399006": " 创业","899050": " 北证50" ,"159915": " 创ETF","999688":"科创50"}

        for i, (code, name) in enumerate(index_map.items()):
            shortcut_str = f"F{3 + i}"
            display_name = f"{name}({shortcut_str})"
            act = QAction(display_name, self)
            act.setShortcut(QKeySequence(shortcut_str))
            act.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
            act.setToolTip(f"一键直达 {name.strip()} ({code}) [{shortcut_str}]")
            # 使用 partial 或 lambda 绑定 code
            act.triggered.connect(partial(self.load_stock_by_code, code))
            menubar.addAction(act)


    def _apply_widget_theme(self, widget: pg.GraphicsLayoutWidget):
        """应用主题到 GraphicsLayoutWidget"""
        if not widget: return
        
        # 0. 决定背景色
        if self.custom_bg_chart:
            # 优先使用自定义背色
            bg_color = self.custom_bg_chart
        else:
            # 否则根据整体主题暗/亮决定
            is_dark = (self.qt_theme == 'dark') 
            bg_color = 'k' if is_dark else 'w'
        
        # 1. 设置 Widget 背景
        widget.setBackground(bg_color)
        
        # 2. 遍历所有 PlotItem 应用主题
        # 注意: ci.items 是个列表，包含了布局里的所有 Item
        is_chart_dark = True
        
        # 如果是自定义背景，计算反差色
        if self.custom_bg_chart:
             contrast = self._get_contrast_color(self.custom_bg_chart)
             is_chart_dark = (contrast == "#F0F0F0")
        else:
             is_chart_dark = (self.qt_theme == 'dark')

        fg_color = 'w' if is_chart_dark else 'k'
        axis_pen = pg.mkPen(color=fg_color, width=1)
        
        # 显式更新已知图表
        if hasattr(self, 'kline_plot'):
             self._apply_pg_theme_to_plot(self.kline_plot)
        if hasattr(self, 'tick_plot'):
             self._apply_pg_theme_to_plot(self.tick_plot)
        if hasattr(self, 'volume_plot'):
             self._apply_pg_theme_to_plot(self.volume_plot)

    def _init_layout_menu(self):
        """初始化布局预设菜单 (优化版：分层明确，防误触)"""
        if not hasattr(self, '_layout_menu'):
            menubar = self.menuBar()
            self._layout_menu = menubar.addMenu("布局(Layout)")
        
        self._layout_menu.clear() # 每次刷新前先清空旧项

        # 1. 加载预设 (放在最外层，方便快速切换)
        for i in range(1, 4):
            # 尝试获取描述信息
            desc = ""
            if hasattr(self, 'layout_presets'):
                preset = self.layout_presets.get(str(i))
                if preset:
                    # 兼容新旧格式: 新格式是 dict，旧格式是 list
                    if isinstance(preset, dict):
                        sizes = preset.get('sizes', [])
                    else:
                        sizes = preset  # 旧格式直接是 list
                    if sizes and len(sizes) >= 3:
                        desc = f" ({sizes[0]}:{sizes[1]}:{sizes[2]})"
            
            action = QAction(f"加载 布局预设 {i}{desc}", self)
            action.triggered.connect(lambda checked, idx=i: self.load_layout_preset(idx))
            self._layout_menu.addAction(action)
            
        self._layout_menu.addSeparator()
            
        # 2. 保存预设 (放入子菜单，并明确提示“保存此布局”)
        save_menu = self._layout_menu.addMenu("⚙️ 保存当前布局为...")
        for i in range(1, 4):
            action = QAction(f"保存为 预设 {i}", self)
            action.triggered.connect(lambda checked, idx=i: self.save_layout_preset(idx))
            save_menu.addAction(action)

    def _init_theme_menu(self):
        """初始化自定义背景颜色菜单"""
        menubar = self.menuBar()
        theme_menu = menubar.addMenu("主题(Theme)")
        
        # 常见颜色选项
        colors = [
            ("默认方案", None),
            ("纯白 (Classic)", "#FFFFFF"),
            ("淡蓝 (Trader Blue)", "#F2FAFF"),
            ("浅灰 (Soft Gray)", "#F0F0F0"),
            ("中灰 (Medium)", "#DCDCDC"),
            ("深灰 (Deep Gray)", "#333333"),
            ("纯黑 (Dark)", "#000000"),
        ]
        
        # 1. 界面背景
        app_bg_menu = theme_menu.addMenu("🖼️ 界面背景颜色")
        for name, code in colors:
            action = QAction(name, self)
            action.triggered.connect(lambda checked, c=code: self._update_app_bg(c))
            app_bg_menu.addAction(action)
            
        # 2. 图表背景
        chart_bg_menu = theme_menu.addMenu("📈 K线/分时背景颜色")
        for name, code in colors:
            action = QAction(name, self)
            action.triggered.connect(lambda checked, c=code: self._update_chart_bg(c))
            chart_bg_menu.addAction(action)

    def _init_voice_toolbar(self):
        """语音控制已集成到 MenuBar (_init_hotspot_menu)，此处保留空方法以兼容旧调用"""
        pass

    def _toggle_hotlist_voice(self, checked=False):
        """切换语音播报状态 (总阀门控制)"""
        new_is_paused = not getattr(self, '_voice_paused', False)
        self._voice_paused = new_is_paused
        
        # 1. 同步 UI 状态 (菜单 Action)
        text = "🔇 热点播报: 关(Alt+O)" if new_is_paused else "🔊 热点播报: 开(Alt+O)"
        if hasattr(self, 'voice_action'):
            self.voice_action.setText(text)
            
        # 2. 同步 UI 状态 (HotlistPanel 内部状态)
        if hasattr(self, 'hotlist_panel'):
            self.hotlist_panel._voice_paused = new_is_paused
            if hasattr(self.hotlist_panel, '_update_voice_button_style'):
                self.hotlist_panel._update_voice_button_style()
            
        # 3. ⚡ 执行物理中止与状态同步
        self._sync_voice_thread_state()
        
        # 4. 同步 UI 状态 (SignalLogPanel 状态记录)
        if hasattr(self, 'signal_log_panel') and self.signal_log_panel:
            slp = self.signal_log_panel
            # 如果主开关关闭，同步更新日志面板的按钮显示 (虽然逻辑上由 _sync_voice_thread_state 统一管控)
            if hasattr(slp, 'pause_btn'):
                # 如果主开关关闭，日志面板应显示“待恢复”状态(逻辑上)，但通常保持原样
                # 我们这里不做强制修改，以免用户混淆，但确保物理上无声
                pass

        # 5. 清理正在积压的批处理缓冲
        if new_is_paused and hasattr(self, 'voice_batch_buffer'):
            self.voice_batch_buffer.clear()
            
        # 6. [IPC/Persistence]
        QTimer.singleShot(1000, self._save_visualizer_config)

        # ⚡ 互斥逻辑：打开可视化器语音 → 通知 Tk 关闭其 AlertManager 语音
        # 关闭时不通知 Tk（不强制打开 Tk 端语音）
        if not new_is_paused:
            # 可视化器语音刚被打开，通知 Tk 端关闭
            self._send_voice_state_to_main_app(enabled=False)

        logger.info(f"📢 Global Voice Broadcast: {'OFF' if new_is_paused else 'ON'}")

    def _on_signal_log_pause_toggled(self, paused):
        """信号日志面板暂停状态切换回调"""
        self._sync_voice_thread_state()
        logger.info(f"📋 Signal Log Voice Toggle: {'PAUSED' if paused else 'RESUMED'}")

    def _is_voice_globally_enabled(self) -> bool:
        """检查全系统语音是否应该处于开启状态 (分层逻辑)"""
        # 1. 总阀门：热点播报开关 (MainWindow._voice_paused)
        master_paused = getattr(self, '_voice_paused', False)
        if master_paused:
            return False
            
        # 2. 局部阀门：信号日志暂停开关 (SignalLogPanel._paused)
        if hasattr(self, 'signal_log_panel') and self.signal_log_panel:
            log_paused = getattr(self.signal_log_panel, '_paused', False)
            if log_paused:
                return False
                
        return True

    def _sync_voice_thread_state(self):
        # NOTE: This method only controls the visualizer process's own voice_thread.
        # Tk main process AlertManager is in a SEPARATE process; its singleton is NOT shared.
        # Cross-process communication must use IPC protocols:
        #   Visualizer -> Tk: _send_voice_state_to_main_app() via Named Pipe
        #   Tk -> Visualizer: viz_conn[0].send(('VOICE_STATE', {'enabled': ...})) via mp.Pipe
        if not hasattr(self, 'voice_thread') or not self.voice_thread:
            return

        enabled = self._is_voice_globally_enabled()

        if not enabled:
            is_master_off = getattr(self, '_voice_paused', False)
            if is_master_off:
                # Master switch OFF: flush queue + stop current utterance immediately
                self.voice_thread.abort()
                self.voice_thread.pause()
            else:
                # Local pause (signal log pause button): stop current, keep queue
                self.voice_thread.pause(clear_queue=False)
        else:
            # Resume playback
            was_paused = getattr(self.voice_thread, 'pause_event', None) and not self.voice_thread.pause_event.is_set()
            self.voice_thread.resume()
            
            # ⭐ [NEW] 如果是从暂停恢复且当前没有任何播报，尝试播报当前选中的信号
            if was_paused and hasattr(self, 'signal_log_panel') and self.signal_log_panel:
                # 给予 200ms 缓冲，让 resume 指令先触达并稳定
                QTimer.singleShot(200, self._speak_current_signal_log_selection)

    def _toggle_verbose_log(self):
        """切换详细计算日志显示并触发延迟持久化 (避免主线程卡死)"""
        self.verbose_log_enabled = not self.verbose_log_enabled
        log_text = "📜 日志: 开" if self.verbose_log_enabled else "📜 日志: 关"
        if hasattr(self, 'log_toggle_action'):
             self.log_toggle_action.setText(log_text)
        
        # 立即记录日志，但延迟保存文件
        logger.info(f"SBC Verbose Log: {'ENABLED' if self.verbose_log_enabled else 'DISABLED'}")
        
        # 使用定时器延迟保存，防止连续点击造成 IO 阻塞
        QTimer.singleShot(1000, self._save_visualizer_config)

    def _speak_current_signal_log_selection(self):
        """[NEW] 尝试播报信号日志中当前选中的行 (用于恢复播放时的自动补偿)"""
        if not self._is_voice_globally_enabled():
            return
            
        if not hasattr(self, 'signal_log_panel') or not self.signal_log_panel:
            return
            
        # 检查队列是否为空，如果队列里已经有东西在排队了，就不必强插
        if hasattr(self, 'voice_thread') and self.voice_thread:
            if not self.voice_thread.queue.empty():
                return
                
        table = self.signal_log_panel.log_table
        # 优先取 currentRow，如果没有选中，取第 0 行 (最新的)
        row = table.currentRow()
        if row < 0 and table.rowCount() > 0:
            row = 0
            
        if row >= 0:
            try:
                # 列索引需对应 append_log 中的定义: 2:pattern, 3:code, 4:name, 5:message
                code = table.item(row, 3).text()
                name = table.item(row, 4).text()
                pattern = table.item(row, 2).text()
                message = table.item(row, 5).text()
                
                voice_text = f"{name}，{pattern}，{message}"
                # 使用 voice_thread.speak (会自动加入时间戳和去重逻辑)
                self.voice_thread.speak(voice_text)
                logger.info(f"▶ Resumed: Speaking current selection: {code} {name}")
            except Exception as e:
                logger.error(f"Error speaking selection: {e}")

    def _send_voice_state_to_main_app(self, enabled=True):
        """[ASYNC SAFE] 将语音状态同步给主监控，绝不阻塞 UI 主线程"""
        # 使用闭包逻辑，在 QTimer.singleShot 中执行
        def do_sync():
            import win32pipe, win32file, pywintypes, json, win32event
            pipe_name = r'\\.\pipe\instock_tk_pipe'
            try:
                # 设定极短超时 10ms，如果管道忙或不响应，直接放弃，绝不等待
                try:
                    win32pipe.WaitNamedPipe(pipe_name, 10)
                except pywintypes.error:
                    return # 管道不存在或忙，不阻塞主线程
                
                handle = win32file.CreateFile(
                    pipe_name,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0, None, win32file.OPEN_EXISTING, 0, None
                )
                
                payload = json.dumps({
                    "cmd": "SET_VOICE_STATE",
                    "enabled": enabled,
                    "source": "Visualizer"
                })
                
                win32file.WriteFile(handle, payload.encode('utf-8'))
                win32file.CloseHandle(handle)
                # logger.debug(f"IPC: Sent SET_VOICE_STATE({enabled})")
            except Exception:
                pass # 任何异常都不报，确保主线程安全性
        
        # 核心：通过 0ms 定时器将任务推送到事件循环末尾，实现事实上的异步
        QTimer.singleShot(0, do_sync)

    def _update_app_bg(self, color):
        self.custom_bg_app = color
        self.apply_qt_theme()
        # self._save_visualizer_config()
        logger.info(f"App background updated to: {color}")
        
    def _update_chart_bg(self, color):
        self.custom_bg_chart = color
        self.apply_qt_theme()
        # self._save_visualizer_config()
        logger.info(f"Chart background updated to: {color}")

    def save_layout_preset(self, index):
        """保存当前布局到指定预设 (1-3) - 包含背景色设置"""
        try:
            from PyQt6.QtWidgets import QMessageBox
            if not hasattr(self, 'layout_presets'):
                self.layout_presets = {}

            # sizes = self.main_splitter.sizes()
            # is_visible = sizes[2] > 0
            # if is_visible:
            #     self.toggle_filter_panel(False)


            # 二次确认
            reply = QMessageBox.question(
                self, '确认保存', 
                f"确定要将当前布局（包含界面颜色、K线颜色）覆盖到 预设 {index} 吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, 
                QMessageBox.StandardButton.No
            )
            
            if reply == QMessageBox.StandardButton.Yes:
                sizes = self.main_splitter.sizes()
                # 保存尺寸与主题色
                # 'sizes': [sizes[0], sizes[1]], # 只记录 Table + Chart
                self.layout_presets[str(index)] = {
                    'sizes': sizes,
                    'bg_app': getattr(self, 'custom_bg_app', None),
                    'bg_chart': getattr(self, 'custom_bg_chart', None),
                    'theme': getattr(self, 'qt_theme', 'dark')
                }
                # 刷新菜单显示新的尺寸描述
                self._init_layout_menu()
                # if is_visible:
                #     self.toggle_filter_panel(True)
                
                self._save_visualizer_config()
                logger.info(f"Layout preset {index} saved (with theme): {self.layout_presets[str(index)]}")
                QMessageBox.information(self, "布局保存", f"布局预设 {index}（含环境色）已保存成功。")
        except Exception as e:
            logger.error(f"Failed to save layout preset {index}: {e}")

    def load_stock_list(self):
        """Load stocks from df_all if available, otherwise from signal history"""
        if not self.df_all.empty:
            self.update_stock_table(self.df_all)
        elif not self.df_cache.empty:
            self.update_stock_table(self.df_cache)
        else:
            # Fallback to signal history (always read once on startup/fallback to populate the code list)
            df = self.logger.get_signal_history_df()
            if not df.empty and 'code' in df.columns:
                df['date'] = pd.to_datetime(df['date'])
                df = df.sort_values(by='date', ascending=False)
                unique_stocks = df[['code', 'name']].drop_duplicates()
                # Create a minimal df_all structure
                fallback_df = unique_stocks.copy()
                for col in self.headers:
                    if col not in ['code' , 'name']:
                        fallback_df[col] = 0
                self.update_stock_table(fallback_df)

    def update_stock_table(self, df, force_full=False, changed_codes=None):
        """Update table with df_all data (增量更新优化版 - 参考TK性能优化)
        
        Args:
            df: DataFrame 数据
            force_full: 是否强制全量刷新 (默认 False)
            changed_codes: 仅更新这些代码的行 (优化点)
        """
        start_time = time.time()

        if df is None or df.empty:
            sorting = (self._table_sorting_enabled if getattr(self, '_table_update_active', False)
                       else self.stock_table.isSortingEnabled())
            self._chunk_seq = getattr(self, '_chunk_seq', 0) + 1
            self._table_update_active = False
            self.stock_table.setRowCount(0)
            self._table_item_map = {}  # 重置映射
            self.stock_table.setSortingEnabled(sorting)
            return
        
        n_rows = len(df)
        if not force_full and changed_codes is not None and self._update_stock_table_incremental(df, changed_codes):
            return
        
        # 🚀 [CRITICAL] 凡是大规模更新，强制进入 V4 异步渲染引擎，消灭主线程阻塞感
        if (n_rows > 300 or force_full or not getattr(self, '_table_item_map', {})
                or n_rows != self.stock_table.rowCount() or getattr(self, '_table_update_active', False)):
            self._update_table_in_chunks_v4(df, force_full=force_full)
            return

        # --- 300行以下小量更新：同步路径 ---
        was_blocked = self.stock_table.signalsBlocked()
        was_enabled = self.stock_table.updatesEnabled()
        was_sorting = self.stock_table.isSortingEnabled()
        self.stock_table.blockSignals(True)
        self.stock_table.setUpdatesEnabled(False) 
        self.stock_table.setSortingEnabled(False)
        
        try:
            cols_in_df = {c.lower(): c for c in df.columns}
            optional_cols = [col for col in self.headers if col.lower() not in ['code', 'name']]
            optional_cols_real = [(col, cols_in_df.get(col.lower())) for col in optional_cols]
            codes = df[cols_in_df['code']].values if 'code' in cols_in_df else df.index.values
            names = df[cols_in_df['name']].values if 'name' in cols_in_df else [''] * n_rows
            
            optional_data = {}
            for col_name, real_col in optional_cols_real:
                optional_data[col_name] = df[real_col].values if real_col else [0] * n_rows

            self._ensure_table_item_pool(n_rows)
            
            for i in range(n_rows):
                s_code = str(codes[i])
                s_name = str(names[i]) if pd.notnull(names[i]) else ''
                # 即使同步路径也强制使用脏检测 Setter (Fast-Path)
                self._set_table_row_fast(i, s_code, s_name, optional_cols_real, optional_data)
                self._table_item_map[s_code] = i
                
            duration = time.time() - start_time
            logger.info(f"[TableUpdate] Synchronous Fast update: {n_rows} rows in {duration:.3f}s")
            
        finally:
            self.stock_table.setSortingEnabled(was_sorting)
            # [CRITICAL] 排序可能导致物理行变动，必须在排序后重建映射
            self._rebuild_item_map_from_table()
            self._apply_cat_filter_logic()
            self.stock_table.setUpdatesEnabled(was_enabled)
            self.stock_table.blockSignals(was_blocked)

    def _update_stock_table_incremental(self, df, changed_codes):
        """仅触及变更行；股票集合或来源索引不匹配时交由全量路径处理。"""
        table = self.stock_table
        item_map = self._table_item_map
        if (getattr(self, '_table_update_active', False) or table.rowCount() != len(df)
                or len(item_map) != len(df)):
            return False
        codes = list(dict.fromkeys(str(code) for code in changed_codes))
        if not codes:
            return True
        if any(code not in item_map for code in codes):
            return False
        cols_in_df = {str(c).lower(): c for c in df.columns}
        source_index = pd.Index(df[cols_in_df['code']]) if 'code' in cols_in_df else df.index
        if not source_index.is_unique:
            return False
        positions = source_index.get_indexer(codes)
        if np.any(positions < 0):
            return False
        selected = df.iloc[positions]
        optional_cols_real = [(col, cols_in_df.get(col.lower()))
                              for col in self.headers if col.lower() not in ('code', 'name')]
        optional_data = {col: selected[real].values if real is not None else np.zeros(len(codes))
                         for col, real in optional_cols_real}
        names = selected[cols_in_df['name']].values if 'name' in cols_in_df else [''] * len(codes)
        was_blocked = table.signalsBlocked()
        was_enabled = table.updatesEnabled()
        was_sorting = table.isSortingEnabled()
        sort_col = table.horizontalHeader().sortIndicatorSection()
        sort_changed = False
        if was_sorting and sort_col >= 1:
            for i, code in enumerate(codes):
                if sort_col == 1:
                    name = str(names[i]) if pd.notnull(names[i]) else ''
                    value = f"🔔{name}" if get_alert_manager().is_alerted(code) else name
                elif sort_col - 2 < len(optional_cols_real):
                    value = self._table_display_value(optional_data[optional_cols_real[sort_col - 2][0]][i])
                else:
                    sort_changed = True
                    break
                item = table.item(item_map[code], sort_col)
                if item is None or item.data(Qt.ItemDataRole.DisplayRole) != value:
                    sort_changed = True
                    break
        saved_v = table.verticalScrollBar().value()
        saved_h = table.horizontalScrollBar().value()
        table.blockSignals(True)
        table.setUpdatesEnabled(False)
        if sort_changed:
            table.setSortingEnabled(False)
        color_cache = (QColor('red'), QColor('green'), QColor('black'))
        succeeded = True
        try:
            for i, code in enumerate(codes):
                name = str(names[i]) if pd.notnull(names[i]) else ''
                self._set_table_row_fast(item_map[code], code, name, optional_cols_real,
                                         optional_data, data_idx=i, color_cache=color_cache)
        except Exception as exc:
            succeeded = False
            logger.warning(f"[TableUpdate] Incremental update failed, rebuilding: {exc}")
        finally:
            if sort_changed:
                table.setSortingEnabled(was_sorting)
                self._rebuild_item_map_from_table()
            table.verticalScrollBar().setValue(saved_v)
            table.horizontalScrollBar().setValue(saved_h)
            table.setUpdatesEnabled(was_enabled)
            table.blockSignals(was_blocked)
        self._apply_cat_filter_logic()
        return succeeded

    def _limit_table_column_widths(self):
        """限制表格列宽，防止过宽列挤压其他内容"""
        headers = self.stock_table.horizontalHeader()
        saved_widths = getattr(self, 'saved_col_widths', {}).get('stock_table', {})
        try:
            for i, h in enumerate(self.headers):
                h_low = h.lower()
                
                # 获取列头文本，用于匹配用户手动调整并持久化的宽度
                col_name = ""
                h_item = self.stock_table.horizontalHeaderItem(i)
                if h_item:
                    col_name = h_item.text()
                
                # 寻找最匹配的 saved_widths 宽度
                target_w = None
                if col_name in saved_widths:
                    target_w = saved_widths[col_name]
                else:
                    candidates = [h]
                    if hasattr(self, 'column_map') and h in self.column_map:
                        candidates.append(self.column_map[h])
                    if h_low == 'percent':
                        candidates.extend(['涨幅', '涨幅%'])
                    elif h_low == 'code':
                        candidates.append('代码')
                    elif h_low == 'name':
                        candidates.append('名称')
                    elif h_low == 'rank':
                        candidates.append('排名')
                        
                    for cand in candidates:
                        if cand in saved_widths:
                            target_w = saved_widths[cand]
                            break
                
                # 如果用户手动调整过且有持久化数据，则完全尊重手动数据，不再自动限制宽度
                if target_w is not None:
                    headers.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
                    self.stock_table.setColumnWidth(i, target_w)
                    continue

                # 1. 尝试使用 get_compact_width 获取紧凑预设
                cw = get_compact_width(h_low)
                
                # 2. 如果当前列宽超过预设或特定大文本列超过上限
                if cw and self.stock_table.columnWidth(i) > cw:
                    headers.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
                    self.stock_table.setColumnWidth(i, cw)
                # elif h_low in ('code', 'name'):
                #     headers.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
                elif h_low in ('last_reason', 'shadow_info'):
                    # 大文本列限制在 200
                    if self.stock_table.columnWidth(i) > 200:
                        headers.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
                        self.stock_table.setColumnWidth(i, 200)
        except Exception:
            pass

    def _get_or_create_item(self, r, c):
        """[STABILITY] 获取或原子创建 Item，防止 NoneType 崩溃"""
        table = self.stock_table
        item = table.item(r, c)
        if item is None:
            item = QTableWidgetItem()
            # 默认禁止编辑（与主风格对齐）
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(r, c, item)
        return item

    def _ensure_table_item_pool(self, n_rows):
        """[PERF] 极致优化：预填充 Item 池，消灭运行时对象创建开销"""
        n_cols = self.stock_table.columnCount()
        
        # 只要有一行没填满，就全量检测填充一次（通常仅在容量扩张时发生）
        # 这种 O(N) 的探测只在 FULL UPDATE 初始执行一次
        for r in range(n_rows):
            for c in range(n_cols):
                self._get_or_create_item(r, c)

    @staticmethod
    def _table_display_value(raw_val):
        if not pd.notnull(raw_val):
            return 0.0
        if isinstance(raw_val, (int, float, np.integer, np.floating)):
            return float(raw_val)
        return str(raw_val)

    def _set_table_row_fast(self, row_idx, stock_code, stock_name, 
                           optional_cols_real, optional_data_arrays, data_idx=None,
                           color_cache=None):
        """[PERF] 极致脏检测 Setter。核心优化：使用预处理过的 Typed Arrays"""
        if data_idx is None: data_idx = row_idx
        table = self.stock_table
        
        # 使用传入的缓存，规避对象创建开销
        RED, GREEN, BLACK = color_cache if color_cache else (QColor('red'), QColor('green'), QColor('black'))

        # 1. Code & Name 列 (脏检测，使用安全获取助手)
        is_alerted = get_alert_manager().is_alerted(stock_code)
        display_name = f"🔔{stock_name}" if is_alerted else stock_name
        if not hasattr(self, '_table_alert_colors'):
            self._table_alert_colors = (QColor("#4B0082"), QColor("#FFFFFF"), QColor(0, 0, 0, 0))
        alert_bg, alert_fg, clear_bg = self._table_alert_colors

        item0 = self._get_or_create_item(row_idx, 0)
        # 强制更新 alerted 状态下的背景，即使代码没变也可能 alert 状态变了
        if getattr(item0, '_visualizer_alerted', None) != is_alerted:
            item0.setBackground(alert_bg if is_alerted else clear_bg)
            item0.setForeground(alert_fg)
            item0._visualizer_alerted = is_alerted

        if item0.text() != stock_code: 
            item0.setText(stock_code)
            item0.setData(Qt.ItemDataRole.UserRole, stock_code)

        item1 = self._get_or_create_item(row_idx, 1)
        if getattr(item1, '_visualizer_alerted', None) != is_alerted:
            item1.setBackground(alert_bg if is_alerted else clear_bg)
            item1.setForeground(alert_fg)
            item1._visualizer_alerted = is_alerted

        if item1.text() != display_name:
            item1.setText(display_name)

        # 3. 可选列 (Column 2+)
        # 🚀 [OPTIMIZATION] 预取 columns 数组提高局部性
        DisplayRole = Qt.ItemDataRole.DisplayRole
        for col_idx, (col_name, _) in enumerate(optional_cols_real, start=2):
            raw_val = optional_data_arrays[col_name][data_idx]
            
            # 兼容 PyQt6：确保 numpy 类型被转换为 Python 原生类型
            new_val = self._table_display_value(raw_val)
                
            item = self._get_or_create_item(row_idx, col_idx)
            
            # 🚀 脏检测：值未变则跳过所有逻辑（含颜色）
            if item.data(DisplayRole) != new_val:
                item.setData(DisplayRole, new_val)
                
                # 只有产生异动（红绿）时，才强制设置颜色，其余时间使用主题默认色
                target_color = None
                if col_name in ('percent', 'dff') or (col_name.startswith('per') and 'd' in col_name):
                    try:
                        v_float = float(new_val)
                        if v_float > 0: target_color = RED
                        elif v_float < 0: target_color = GREEN
                    except: pass
                
                if target_color:
                    item.setForeground(target_color)
                else:
                    item.setData(Qt.ItemDataRole.ForegroundRole, None)

        # 4. 内存映射同步 (主线程操作)
        self.code_name_map[stock_code] = stock_name
        self.code_info_map[stock_code] = {"name": stock_name}

    def _do_sync_update_logic(self, df, n_rows, codes, names, optional_cols_real, optional_data, no_edit_flag):
        """同步更新的核心逻辑块 (用于小数据量或全量刷新)"""
        new_codes = set(str(c) for c in codes)
        old_codes = set(self._table_item_map.keys())
        codes_to_delete = old_codes - new_codes
        
        # 1. 删除不存在的行 (从后往前删除避免索引错乱)
        if codes_to_delete:
            rows_to_delete = sorted([self._table_item_map[c] for c in codes_to_delete if c in self._table_item_map], reverse=True)
            for ridx in rows_to_delete: self.stock_table.removeRow(ridx)
            # 更新映射
            for c in codes_to_delete: self._table_item_map.pop(c, None)
            self._rebuild_item_map_from_table()
        
        # 2. 更新或新增
        for row_idx in range(n_rows):
            stock_code = str(codes[row_idx])
            stock_name = str(names[row_idx]) if pd.notnull(names[row_idx]) else ''
            if stock_code in self._table_item_map:
                # 更新现有行
                self._update_table_row(self._table_item_map[stock_code], stock_code, stock_name,
                                      optional_cols_real, optional_data, row_idx)
            else:
                # 新增行
                new_idx = self.stock_table.rowCount()
                self.stock_table.insertRow(new_idx)
                self._set_table_row(new_idx, stock_code, stock_name,
                                   optional_cols_real, optional_data, no_edit_flag, row_idx)
                self._table_item_map[stock_code] = new_idx

    def _update_table_in_chunks_v4(self, df, force_full=True):
        """分块异步更新表格 V4 — 工业级极限优化版

        1. [结构复用] 废弃 setRowCount(0)，只在长度变化时进行物理扩容（性能分水岭）。
        2. [Item复用] 每批按需创建 QTableWidgetItem，后续只改 Text/Data。
        3. [预算刷新] 每批最多 200 行，CPU 时间预算约 8ms。
        4. [脏检测] 仅在数据真实变化时触发 UI 设置（setData）。
        """
        n_rows = len(df)
        
        if not hasattr(self, '_chunk_seq'): self._chunk_seq = 0
        self._chunk_seq += 1
        current_seq = self._chunk_seq
        if not getattr(self, '_table_update_active', False):
            self._table_sorting_enabled = self.stock_table.isSortingEnabled()
            self._table_signals_blocked = self.stock_table.signalsBlocked()
            self._table_updates_enabled = self.stock_table.updatesEnabled()
        self._table_update_active = True
        
        # 0. 预存 UI 状态
        saved_v_scroll = self.stock_table.verticalScrollBar().value()
        saved_h_scroll = self.stock_table.horizontalScrollBar().value()
        header = self.stock_table.horizontalHeader()
        saved_sort_col = header.sortIndicatorSection()
        saved_sort_order = header.sortIndicatorOrder()

        # 1. 内存数据准备 (规避主线程 CPU Spike)
        cols_in_df = {c.lower(): c for c in df.columns}
        optional_cols = [col for col in self.headers if col.lower() not in ['code', 'name']]
        optional_cols_real = [(col, cols_in_df.get(col.lower())) for col in optional_cols]
        codes = (df[cols_in_df['code']].values if 'code' in cols_in_df else df.index.values).copy()
        names = df[cols_in_df['name']].values.copy() if 'name' in cols_in_df else [''] * n_rows
        
        optional_data_arrays = {}
        for col_name, real_col in optional_cols_real:
            if real_col:
                col_vals = df[real_col]
                # 🚀 向量化推断类型：如果是数值且包含 None，提前处理为 float64
                if pd.api.types.is_numeric_dtype(col_vals):
                    optional_data_arrays[col_name] = col_vals.fillna(0.0).values.copy()
                else:
                    optional_data_arrays[col_name] = col_vals.values.copy()
            else:
                optional_data_arrays[col_name] = [0.0] * n_rows
        
        # 0. 预存渲染资源与计时器
        color_cache = (QColor('red'), QColor('green'), QColor('black'))
        net_render_time = 0.0
        start_time_all = time.time()

        def _deferred_setup():
            nonlocal net_render_time
            setup_start = time.time()
            if self._chunk_seq != current_seq or self._closing: return
            try: _ = self.stock_table.rowCount()
            except RuntimeError: return

            try:
                self.stock_table.blockSignals(True)
                self.stock_table.setUpdatesEnabled(False)
                self.stock_table.setSortingEnabled(False)

                _h = self.stock_table.horizontalHeader()
                for i in range(self.stock_table.columnCount()):
                    _h.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
                if self.stock_table.rowCount() != n_rows:
                    self.stock_table.setRowCount(n_rows)
                self._table_item_map = {}
            except Exception as exc:
                logger.warning(f"[TableUpdate] Setup failed: {exc}")
                self.stock_table.setSortingEnabled(self._table_sorting_enabled)
                self._table_update_active = False
                return
            finally:
                self.stock_table.setUpdatesEnabled(self._table_updates_enabled)
                self.stock_table.blockSignals(self._table_signals_blocked)
            
            net_render_time += (time.time() - setup_start)
            QtCore.QTimer.singleShot(0, lambda: _process_chunk(0, is_first=True))

        def _process_chunk(start_idx, is_first=False):
            """分块渲染核心 logic (快门模式)"""
            nonlocal net_render_time
            chunk_start = time.time()
            if self._chunk_seq != current_seq or self._closing: return
            try: _ = self.stock_table.rowCount()
            except RuntimeError: return

            # 每批最多 200 行且 CPU 时间约 8ms，单元格按本批创建。
            chunk_size = 50 if is_first else 200
            limit_idx = min(start_idx + chunk_size, n_rows)
            deadline = time.perf_counter() + 0.008
            end_idx = start_idx
            
            self.stock_table.blockSignals(True)
            self.stock_table.setUpdatesEnabled(False)
            
            for i in range(start_idx, limit_idx):
                try:
                    s_code = str(codes[i])
                    s_name = str(names[i]) if pd.notnull(names[i]) else ''
                    self._set_table_row_fast(i, s_code, s_name, optional_cols_real, optional_data_arrays, color_cache=color_cache)
                    self._table_item_map[s_code] = i
                except Exception as exc:
                    logger.debug(f"[TableUpdate] Row {i} skipped: {exc}")
                end_idx = i + 1
                if (end_idx - start_idx) % 8 == 0 and time.perf_counter() >= deadline:
                    break
                
            self.stock_table.setUpdatesEnabled(self._table_updates_enabled)
            self.stock_table.viewport().update()
            self.stock_table.blockSignals(self._table_signals_blocked)
            
            net_render_time += (time.time() - chunk_start)

            if end_idx < n_rows:
                QtCore.QTimer.singleShot(1, lambda: _process_chunk(end_idx, is_first=False))
            else:
                _finalize()

        def _finalize():
            """所有分块完成后一次性收尾"""
            if self._chunk_seq != current_seq or self._closing:
                return
            try:
                self.stock_table.blockSignals(True)
                _h = self.stock_table.horizontalHeader()
                for i in range(self.stock_table.columnCount()):
                    # [PERF] 极致优化：不要启动 ResizeToContents，这会引发 Qt 全量布局计算。
                    # 保持 Interactive，让 _limit_table_column_widths 处理即可。
                    # 只有 code 采用 ResizeToContents 自适应；name 列和其他列都采用 Interactive，
                    # 避免个别长名称导致整列无限撑宽，其列宽由 _limit_table_column_widths 智能限制。
                    h_low = self.headers[i].lower() if i < len(self.headers) else ""
                    if h_low == 'code':
                        _h.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
                    else: 
                        _h.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
                _h.setStretchLastSection(True)
                
                self.stock_table.horizontalHeader().setSortIndicator(saved_sort_col, saved_sort_order)
                self.stock_table.setSortingEnabled(self._table_sorting_enabled)
                # [CRITICAL] 必须在设置排序指示器（触发排序）后再重建映射
                self._rebuild_item_map_from_table()
                
                if self.current_code:
                    c_str = str(self.current_code)
                    if c_str in self._table_item_map:
                        self.stock_table.setCurrentCell(self._table_item_map[c_str], 0)
                
                self.stock_table.verticalScrollBar().setValue(saved_v_scroll)
                self.stock_table.horizontalScrollBar().setValue(saved_h_scroll)
                
                # self.stock_table.resizeColumnsToContents()  # [PERF] 移除全量测量耗时
                self._limit_table_column_widths()

                # [FIX] 冷启动首次数据加载后，_limit_table_column_widths 使用紧凑预设覆盖了
                # 用户已持久化的 name/code 列宽（因为 saved_col_widths 此时刚刚被修复）。
                # 在 _finalize 末尾额外调用一次持久化恢复，确保用户设定的列宽优先生效。
                saved_sw = getattr(self, 'saved_col_widths', {}).get('stock_table', {})
                if saved_sw:
                    self._apply_saved_column_widths(self.stock_table, saved_sw)

                # 最后一次性精准应用板块过滤
                self._apply_cat_filter_logic()
                
                # [CRITICAL] 整个流程唯一的一次重绘：开启 updates 并强制触发一次 repaint
                self.stock_table.setUpdatesEnabled(self._table_updates_enabled)
                self.stock_table.viewport().update()
                
                wall_time = time.time() - start_time_all
                # 对齐用户之前的感官：这里 Net 代表 CPU 纯渲染耗时，Wall 代表包含异步间隔的总耗时
                logger.warning(f"[TableUpdate] V4 Extreme finished: {n_rows} rows. [Net: {net_render_time:.3f}s, Wall: {wall_time:.3f}s]")
            except Exception as e:
                logger.error(f"[TableUpdate] V4 Finalize Error: {e}")
            finally:
                self.stock_table.setSortingEnabled(self._table_sorting_enabled)
                self.stock_table.setUpdatesEnabled(self._table_updates_enabled)
                self.stock_table.blockSignals(self._table_signals_blocked)
                self._table_update_active = False

        QtCore.QTimer.singleShot(0, _deferred_setup)

    def _apply_cat_filter_logic(self):
        """[PERF] 板块可见性过滤脏检测版"""
        active_codes = getattr(self, '_cat_filter_visible_codes', None)
        if active_codes is not None and hasattr(self, '_table_item_map'):
            was_enabled = self.stock_table.updatesEnabled()
            self.stock_table.setUpdatesEnabled(False)
            try:
                for code, row_idx in self._table_item_map.items():
                    should_hide = code not in active_codes
                    if self.stock_table.isRowHidden(row_idx) != should_hide:
                        self.stock_table.setRowHidden(row_idx, should_hide)
            finally:
                self.stock_table.setUpdatesEnabled(was_enabled)

    def _update_table_in_chunks_v3(self, df, force_full=True):
        """[重定向] 使用工业级极限优化 V4 版"""
        self._update_table_in_chunks_v4(df, force_full=force_full)

    def _update_table_in_chunks_v2(self, df, chunk_size=500, force_full=True):
        """[重定向] 使用 V4 版"""
        self._update_table_in_chunks_v4(df, force_full=force_full)

    def _update_table_in_chunks_full_async(self, df, chunk_size=100, force_full=True):
        """[重定向] 使用 V4 版"""
        self._update_table_in_chunks_v4(df, force_full=force_full)

    def _rebuild_item_map_from_table(self):
        """从表格重建 item_map（优化版：直读模型数据）"""
        self._table_item_map = {}
        model = self.stock_table.model()
        for row_idx in range(self.stock_table.rowCount()):
            # 尝试从模型索引获取数据，避开 QTableWidgetItem 对象访问
            code_data = model.index(row_idx, 0).data(Qt.ItemDataRole.UserRole)
            if code_data:
                self._table_item_map[str(code_data)] = row_idx

    # 2️⃣ 处理右键事件
    def on_table_right_click(self, pos):
        logger.info(f"on_table_right_click at {pos}")
        item = self.stock_table.itemAt(pos)
        if not item:
            logger.info("No item at pos")
            return

        # 尝试从当前单元格获取 UserRole (通常是 code)
        stock_code = item.data(Qt.ItemDataRole.UserRole)
        
        # [NEW] 如果当前单元格没有 code (比如点击了名称列)，则从同行的第 0 列获取
        if not stock_code:
            row_idx = self.stock_table.row(item)
            code_item = self.stock_table.item(row_idx, 0)
            if code_item:
                stock_code = code_item.data(Qt.ItemDataRole.UserRole)
        
        logger.info(f"Right click stock_code: {stock_code}")
        
        if not stock_code:
            return

        # 获取股票信息 (允许 df_all 为空时尝试从 item 获取基础信息)
        if hasattr(self, 'df_all') and not self.df_all.empty and stock_code in self.df_all.index:
            row = self.df_all.loc[stock_code]
        else:
            row = None
        
        stock_name = row.get('name', '') if row is not None else ''
        
        # 创建右键菜单
        menu = QMenu(self)
        
        # [NEW] SBC 回放分析
        sbc_action = menu.addAction("📊 SBC 回放分析")
        sbc_action.triggered.connect(lambda: self._run_sbc_test(False, stock_code))

        # [NEW] DNA 专项审计
        dna_action = menu.addAction("🧬 DNA 专项审计")
        dna_action.triggered.connect(self._run_dna_audit_focused)
        
        menu.addSeparator()
        
        # 发送到异动联动
        send_action = menu.addAction("📤 发送到异动联动")
        send_action.triggered.connect(lambda: self._on_send_to_signal_linkage(stock_code, row))
        
        menu.addSeparator()
        
        # 添加到热点
        hotlist_action = menu.addAction("🔥 添加到热点自选")
        hotlist_action.triggered.connect(lambda: self._on_add_to_hotlist_from_menu(stock_code, stock_name, row))
        
        # [NEW] 复制功能
        menu.addSeparator()
        copy_code_action = menu.addAction("📋 复制代码")
        copy_code_action.triggered.connect(lambda: QApplication.clipboard().setText(stock_code))
        
        copy_name_action = menu.addAction("📝 复制名称")
        copy_name_action.triggered.connect(lambda: QApplication.clipboard().setText(stock_name))

        menu.exec(self.stock_table.mapToGlobal(pos))

    def on_filter_tree_right_click(self, pos):
        """Filter Tree 右键菜单"""
        logger.info(f"on_filter_tree_right_click at {pos}")
        item = self.filter_tree.itemAt(pos)
        if not item: 
            logger.info("No filter item at pos")
            return
        
        # 假设第一列是 Code
        stock_code = item.text(0)
        stock_name = item.text(1) if item.columnCount() > 1 else ""
        logger.info(f"Filter tree code: {stock_code}")
        
        if not stock_code: return
        
        menu = QMenu(self)
        
        # [NEW] SBC 回放分析
        sbc_action = menu.addAction("📊 SBC 回放分析")
        sbc_action.triggered.connect(lambda: self._run_sbc_test(False, stock_code))

        # [NEW] DNA 专项审计
        dna_action = menu.addAction("🧬 DNA 专项审计")
        dna_action.triggered.connect(self._run_dna_audit_focused)
        
        menu.addSeparator()
        
        # 添加到热点
        hotlist_action = menu.addAction("🔥 添加到热点自选")
        row = self.df_all.loc[stock_code] if (hasattr(self, 'df_all') and not self.df_all.empty and stock_code in self.df_all.index) else None
        hotlist_action.triggered.connect(lambda: self._on_add_to_hotlist_from_menu(stock_code, stock_name, row))
        
        # 发送到异动联动
        send_action = menu.addAction("📤 发送到异动联动")
        send_action.triggered.connect(lambda: self._on_send_to_signal_linkage(stock_code, row))

        # [NEW] 复制功能
        menu.addSeparator()
        copy_code_action = menu.addAction("📋 复制代码")
        copy_code_action.triggered.connect(lambda: QApplication.clipboard().setText(stock_code))
        
        copy_name_action = menu.addAction("📝 复制名称")
        copy_name_action.triggered.connect(lambda: QApplication.clipboard().setText(stock_name))

        menu.exec(self.filter_tree.mapToGlobal(pos))

    def _on_send_to_signal_linkage(self, stock_code, row):
        """发送到异动联动"""
        if row is not None:
            success = self.push_stock_info(stock_code, row)
            if success:
                self.show_status_message(f"发送成功: {stock_code}")
            else:
                self.show_status_message(f"发送失败: {stock_code}")

    def _on_add_to_hotlist_from_menu(self, code: str, name: str, row):
        """从右键菜单添加到热点"""
        self.add_to_hotlist(code, name, row)

    def _open_sector_rotation_miner(self):
        """调起【板块轮动前排引导与资金主线回踩启动深挖工作台】(纯点击入口，绝不抢占 Alt+R)"""
        try:
            from ats.ui.sector_rotation_miner_dialog import open_sector_rotation_miner_dialog
            current_df = getattr(self, 'full_data_df', None)
            if current_df is None or (hasattr(current_df, 'empty') and current_df.empty):
                current_df = getattr(self, 'day_df', None)
            dialog = open_sector_rotation_miner_dialog(parent_window=self, current_df=current_df)
            if dialog and not getattr(dialog, '_code_clicked_connected_vis', False):
                dialog.code_clicked.connect(lambda c: self.load_stock_by_code(c))
                dialog._code_clicked_connected_vis = True
        except Exception as e:
            logger.error(f"Failed to open sector rotation miner dialog: {e}")

    def _on_focus_changed(self, old, new):
        """记录最后一次获得焦点的表格或树"""
        if isinstance(new, (QTableWidget, QTreeWidget)):
            self._last_focused_view = new

    def _run_dna_audit_focused(self):
        """🚀 [DNA-BATCH] 针对当前焦点视图执行审计 (同步发送至主进程)"""
        f_widget = self.focusWidget()
        # 如果当前焦点不是表，或者正在点击工具栏按钮，则使用最后记录的视图
        if not f_widget or not isinstance(f_widget, (QTableWidget, QTreeWidget)):
            f_widget = self._last_focused_view
            
        # 兜底机制：如果还是没有，则寻找当前活动的视图
        if not f_widget:
            # 优先检查最常用的 stock_table
            if hasattr(self, 'stock_table') and self.stock_table.rowCount() > 0:
                f_widget = self.stock_table
            elif hasattr(self, 'filter_tree') and self.filter_tree.topLevelItemCount() > 0:
                f_widget = self.filter_tree
            else:
                return

        code_to_name = {}
        limit = 20
        
        if isinstance(f_widget, QTableWidget):
            table = f_widget
            items_count = table.rowCount()
            selection = table.selectedItems()
            selected_rows = sorted(list(set(i.row() for i in selection)))
            
            # 列索引探测
            idx_code, idx_name = 0, 1
            for c in range(table.columnCount()):
                txt = table.horizontalHeaderItem(c).text() if table.horizontalHeaderItem(c) else ""
                if "代码" in txt or "code" in txt.lower(): idx_code = c
                if "名称" in txt or "name" in txt.lower(): idx_name = c
            
            rows_to_audit = []
            if len(selected_rows) > 1:
                rows_to_audit = selected_rows[:limit]
            elif len(selected_rows) == 1:
                start_row = selected_rows[0]
                rows_to_audit = list(range(start_row, min(start_row + limit, items_count)))
            else:
                rows_to_audit = list(range(min(limit, items_count)))
                
            for r in rows_to_audit:
                c_item = table.item(r, idx_code)
                n_item = table.item(r, idx_name)
                c_val = c_item.text() if c_item else ""
                n_val = n_item.text() if n_item else ""
                
                # 预处理代码
                c_val = re.sub(r'[^\d]', '', c_val)
                if len(c_val) < 6 and c_val.isdigit(): c_val = c_val.zfill(6)
                if n_val.startswith("🔔"): n_val = n_val.replace("🔔", "").strip()
                
                if len(c_val) == 6:
                    code_to_name[c_val] = n_val

        elif isinstance(f_widget, QTreeWidget):
            tree = f_widget
            selection = tree.selectedItems()
            
            # 获取所有项 (扁平化)
            all_items = []
            root = tree.invisibleRootItem()
            for i in range(root.childCount()):
                all_items.append(root.child(i))
            
            items_to_audit = []
            if len(selection) > 1:
                items_to_audit = selection[:limit]
            elif len(selection) == 1:
                try:
                    start_idx = all_items.index(selection[0])
                except ValueError: start_idx = 0
                items_to_audit = all_items[start_idx : start_idx + limit]
            else:
                items_to_audit = all_items[:limit]
                
            for it in items_to_audit:
                c_val = it.text(0)
                n_val = it.text(1) if it.columnCount() > 1 else ""
                
                c_val = re.sub(r'[^\d]', '', c_val)
                if len(c_val) < 6 and c_val.isdigit(): c_val = c_val.zfill(6)
                if n_val.startswith("🔔"): n_val = n_val.replace("🔔", "").strip()
                
                if len(c_val) == 6:
                    code_to_name[c_val] = n_val

        if code_to_name:
            # 🚀 [NEW] 支持历史截止日期审计 (如果当前处于时间联动模式)
            end_date = None
            if hasattr(self, 'active_time_linkage') and self.active_time_linkage.get('timestamp'):
                # 🚀 [UPGRADE] 全局历史审计：只要当前处于历史联动状态（无论代码是否对齐），都使用该日期进行复盘
                t_str = str(self.active_time_linkage.get('timestamp')).replace("-", "")
                last_td = str(cct.get_last_trade_date()).replace("-", "")
                if t_str < last_td:
                    end_date = self.active_time_linkage.get('timestamp')
                
            # 🚀 发送到主进程执行审计
            cmd = {"cmd": "DNA_AUDIT", "codes": code_to_name, "end_date": end_date}
            send_code_via_pipe(cmd, logger, pipe_name=PIPE_NAME_TK)
            self.show_status_message(f"🧬 已请求 DNA 审计 ({len(code_to_name)}只)...")

    def on_header_section_clicked(self, _logicalIndex):
        """
        排序后逻辑：
        仅保留滚动位置恢复，防止视图跳动。
        不再自动调整列宽，完全保留用户的微调记忆。
        """
        # [CRITICAL] 排序后物理行索引已变，必须立即重建映射，否则会导致跳转错误或实时更新错位
        self._rebuild_item_map_from_table()
        
        scroll_state = self._save_h_scroll_state(self.stock_table)
        
        # 恢复水平位置，防止排序导致的选择项偏移
        self._restore_h_scroll_state(self.stock_table, scroll_state)
        # [UX] 排序后自动滚动到顶部
        QTimer.singleShot(100, self.stock_table.scrollToTop)

    def on_filter_tree_header_clicked(self, _logicalIndex):
        """Filter Tree: 排序时保留手动列宽"""
        scroll_state = self._save_h_scroll_state(self.filter_tree)
        self._restore_h_scroll_state(self.filter_tree, scroll_state)
        # [UX] 排序后自动滚动到顶部
        self.filter_tree.scrollToTop()

    def _on_shortcut_autofit(self):
        """Alt+W 触发：紧凑型自适应"""
        widget = self.focusWidget()
        target = None
        if isinstance(widget, (QTableWidget, QTreeWidget)):
            target = widget
        elif hasattr(self, 'stock_table') and self.stock_table.hasFocus():
            target = self.stock_table
        elif hasattr(self, 'filter_tree') and self.filter_tree.hasFocus():
            target = self.filter_tree
            
        if target:
            self._resize_columns_tightly(target)
            self.show_status_message(f"Layout Optimized: {target.objectName() or 'Table'}", 2000)

    def _on_shortcut_reentry_backtest(self, checked=False, show_report=True):
        """Alt+X 一键触发 Re-entry 历史回测"""
        if not hasattr(self, 'current_code') or not self.current_code:
            self.show_status_message("⚠️ 未选择股票，无法执行回测", 2000)
            return
            
        code = self.current_code
        name = self.code_name_map.get(code, code)
        
        # 提取当前的 resample 周期，多重防线兜底
        resample = "d"
        if hasattr(self, 'resample') and self.resample:
            resample = self.resample
        elif hasattr(self, '_resample') and self._resample:
            resample = self._resample
        else:
            try:
                import cct
                resample = cct.GlobalValues().getkey("resample") or "d"
            except:
                pass
                
        self._last_backtest_auto_key = (code, resample)  # 同步更新包含周期的双主键，防止重复并对齐周期切换
        
        if show_report:
            self.show_status_message(f"🚀 正在后台执行 {name} ({code}) 的 Re-entry 历史回测... [周期: {resample}]", 3000)
        else:
            logger.info(f"⏳ [Auto-Backtest] Running silent backtest for {name} ({code}) with period {resample}...")
        
        # 启动后台线程执行回测
        self._backtest_thread = ReentryBacktestThread(code, name, resample=resample, parent=self)
        self._backtest_thread.show_report = show_report  # 动态注入显示开关
        self._backtest_thread.finished_sig.connect(self._show_backtest_result)
        self._backtest_thread.start()
        
    def _show_backtest_result(self, code, report):
        """以 RichText 渲染等宽格式展示回测报告"""
        name = self.code_name_map.get(code, code)
        # [UX] 显式命名为“综合简报”，使 ScrollableMsgBox 自动识别并完美复用“综合简报”的位置与大小设置
        title = f"👑 Re-entry 历史回测综合简报 - {name} ({code})"
        
        # 1. 物理捕获回测的结构化信号 and 最佳策略分支
        sender_thread = super(MainWindow, self).sender()
        resample = "d"
        show_report = True
        if sender_thread:
            if hasattr(sender_thread, 'resample') and sender_thread.resample:
                resample = sender_thread.resample
            if hasattr(sender_thread, 'show_report'):
                show_report = sender_thread.show_report

        try:
            from scratch.test_reentry_backtest import get_last_backtest_signals, get_last_backtest_best_branch
            code_clean = code.strip()
            for icon in ['🔴', '🟢', '📊', '⚠️']:
                code_clean = code_clean.replace(icon, '').strip()
                
            signals_list = get_last_backtest_signals(code_clean, resample=resample)
            best_branch = get_last_backtest_best_branch(code_clean, resample=resample)
            
            if not hasattr(self, 'reentry_backtest_signals'):
                self.reentry_backtest_signals = {}
            if not hasattr(self, 'reentry_backtest_best_branch'):
                self.reentry_backtest_best_branch = {}
                
            # 强力双主键缓存记录，彻底根治周期缓存冲突
            self.reentry_backtest_signals[(code_clean, resample)] = signals_list
            self.reentry_backtest_best_branch[(code_clean, resample)] = best_branch
            
            # 同时保留单主键以向下兼容
            self.reentry_backtest_signals[code_clean] = signals_list
            self.reentry_backtest_best_branch[code_clean] = best_branch
            # 2. 物理强制触发重绘，使新标记瞬间在 K 线图上浮现！
            day_df = getattr(self, 'day_df', None)
            tick_df = getattr(self, 'tick_df', None)
            
            # 仅在当前股票与回测股票匹配且主日线数据已加载时才触发重绘
            if day_df is not None and not day_df.empty and getattr(self, 'current_code', '') == code_clean:
                self.render_charts(code_clean, day_df, tick_df, force=True)
                self.show_status_message(f"✅ 回测完成！已将 {len(signals_list)} 个买卖点物理标记在 K 线图上，并识别出适合策略: {best_branch}", 4000)
            else:
                logger.debug(f"[Backtest] Data for {code_clean} not fully loaded or mismatched. Backtest signals cached, will render upon data arrival.")
        except Exception as e:
            logger.error(f"❌ 提取回测信号并重绘图表失败: {e}")
            
        if not show_report:
            return
            
        # [UX] 复用窗口：若窗口实例已存在，则直接更新其标题与内容并展现，实现多窗口分开与零新建
        if hasattr(self, '_backtest_report_dlg') and self._backtest_report_dlg is not None:
            try:
                self._backtest_report_dlg.update_content(title, report)
                self._backtest_report_dlg.show()
                self._backtest_report_dlg.raise_()
                self._backtest_report_dlg.activateWindow()
                return
            except RuntimeError:
                # 捕获 C/C++ 实例已被销毁的情况，重新实例化
                self._backtest_report_dlg = None

        self._backtest_report_dlg = ScrollableMsgBox(title, report, self)
        # [UX] 使用 show() 非模态展现，不影响用户在父窗口上查看和操作可视化图表，支持并排或分开查看
        self._backtest_report_dlg.show()
        self._backtest_report_dlg.raise_()
        self._backtest_report_dlg.activateWindow()

    def _on_column_resized_debounced(self, index, old_size, new_size):
        """列宽变动防抖保存"""
        if abs(new_size - old_size) <= 2: return  # 忽略微小变动

        # [FIX] 通过 sender() 精确区分事件来源，而不是凭 filter_tree 是否存在来猜测
        # 原代码只要 filter_tree 存在就把所有 resize 事件都写进 filter_tree，导致
        # stock_table 的 name/code 列宽永远无法正确持久化。
        sender_obj = super(MainWindow, self).sender()
        is_tree = (
            hasattr(self, 'filter_tree')
            and sender_obj is not None
            and sender_obj is self.filter_tree.header()
        )

        if not hasattr(self, 'saved_col_widths') or self.saved_col_widths is None:
            self.saved_col_widths = {}

        if is_tree:
            tree_widths = self.saved_col_widths.setdefault('filter_tree', {})
            h_item = self.filter_tree.headerItem()
            if h_item:
                col_name = h_item.text(index)
                if col_name:
                    tree_widths[col_name] = new_size
        else:
            stock_widths = self.saved_col_widths.setdefault('stock_table', {})
            h_item = self.stock_table.horizontalHeaderItem(index)
            if h_item:
                stock_widths[h_item.text()] = new_size

        if hasattr(self, '_resize_timer'):
            self._resize_timer.start(2000)  # 2秒后执行 _save_visualizer_config

    def on_table_cell_clicked(self, row, column):
        code_item = self.stock_table.item(row, 0)
        if code_item:
            code = code_item.data(Qt.ItemDataRole.UserRole)
            if code:
                self._clicked_change = True
                if code == self.current_code: 
                    # 如果 code 没变，说明 currentItemChanged 不会触发，手动同步一次 (强制同步)
                    # ⭐ [FIX] 如果是由 IPC 驱动的点击 (极罕见) 或处于处理中，跳过外部工具联动
                    if (self.tdx_enabled or self.ths_enabled) and not getattr(self, '_is_processing_ipc', False):
                        try:
                            self.sender.send(code)
                        except Exception:
                            pass
                # 如果 code 变了，currentItemChanged 会处理加载和同步

    def on_table_cell_double_clicked(self, row, column):
        """双击事件：如果是代码列则复制到剪贴板"""
        if column == 0:  # 代码列
            code_item = self.stock_table.item(row, column)
            if code_item:
                code = code_item.data(Qt.ItemDataRole.UserRole) or code_item.text()
                if code:
                    # 获取剪贴板并设置文本
                    cb = QApplication.clipboard()
                    if cb:
                        cb.setText(code)
                        # self.statusBar().showMessage(f"📋 已复制代码: {code}", 3000)
                        self.show_status_message(f"📋 已复制代码: {code}", 3000)
                    logger.info(f"[Table] Copied to clipboard: {code}")
                
        if column == 1:  # Name列
            code_item = self.stock_table.item(row, 0)
            if code_item:
                code = code_item.data(Qt.ItemDataRole.UserRole) or code_item.text()
                if code:
                    # [NEW] 双击代码列同时执行 SBC 回放分析
                    self._run_sbc_test(False, code)
        if column == 2:  # 涨幅列
            code_item = self.stock_table.item(row, 0)
            if code_item:
                code = code_item.data(Qt.ItemDataRole.UserRole) or code_item.text()
                if code:
                    # [NEW] 双击代码列同时执行 SBC 回放分析
                    self._run_sbc_test(True, code)

    def switch_stock_prev(self):
        """切换至上一只股票 (1.1/1.2 Context navigation)"""
        curr_row = self.stock_table.currentRow()
        if curr_row > 0:
            self.stock_table.setCurrentCell(curr_row - 1, 0)

    def switch_stock_next(self):
        """切换至下一只股票 (1.1/1.2 Context navigation)"""
        curr_row = self.stock_table.currentRow()
        if curr_row < self.stock_table.rowCount() - 1:
            self.stock_table.setCurrentCell(curr_row + 1, 0)

    def on_current_item_changed(self, current, previous):
        """处理键盘上下键引起的行切换"""
        if current:
            row = current.row()
            code_item = self.stock_table.item(row, 0)
            if code_item:
                code = code_item.data(Qt.ItemDataRole.UserRole)
                if code != self.current_code:
                    self.load_stock_by_code(code)
                    
                    # 1.1: 无论是键盘还是点击，只要切换了代码，且开启了同步，就发送给外部工具
                    # ⭐ [FIX] 如果是由 IPC 驱动的切换 (如自动信号)，则跳过外部工具联动，由主程序统一控制
                    if (self.tdx_enabled or self.ths_enabled) and not getattr(self, '_is_processing_ipc', False):
                        try:
                            self.sender.send(code)
                        except Exception as e:
                            print(f"Error sending stock code: {e}")
                    
                    # 消费掉点击标记
                    if getattr(self, "_clicked_change", False):
                        self._clicked_change = False

    def _check_hotspot_alerts(self, df):
        """检查热点股票的实时信号并语音播报"""
        if not hasattr(self, 'hotlist_panel') or not self.hotlist_panel.items:
            return
            
        # 如果传入的是 dict (新协议)，尝试提取 data 部分
        if isinstance(df, dict):
            df = df.get('data', getattr(self, 'df_all', None))
            
        if not isinstance(df, pd.DataFrame):
            return

        # 简单的频率控制 (每5秒最多一次播报)
        now = time.time()
        if not hasattr(self, '_last_alert_time'):
            self._last_alert_time = 0
            self._alerted_signals = {}  # {code: last_action_str}
        
        # 遍历热点股
        alerts = []
        for item in self.hotlist_panel.items:
            if item.code in df.index:
                row = df.loc[item.code]
                # [FIX] 数据保护：当 index 重复时，df.loc 返回 DataFrame，需取第一行
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[0]
                
                # [NEW] 顺便更新热点面板中的现价和盈亏
                # [FIX] 安全获取价格，防止 Series 类型错误
                try:
                    price_val = row.get('close', row.get('price', 0))
                    # 处理可能的 Series 或 NaN
                    if isinstance(price_val, pd.Series):
                        price_val = price_val.iloc[0] if len(price_val) > 0 else 0
                    curr_price = float(price_val) if pd.notnull(price_val) else 0.0
                except (TypeError, ValueError, IndexError):
                    curr_price = 0.0
                if curr_price > 0:
                    item.current_price = curr_price
                    if item.add_price > 0:
                        item.pnl_percent = (curr_price - item.add_price) / item.add_price * 100
                
                # 检查 last_action 列 (策略信号)
                try:
                    action_val = row.get('last_action', '')
                    if isinstance(action_val, pd.Series):
                        action_val = action_val.iloc[0] if len(action_val) > 0 else ''
                    action = str(action_val) if pd.notnull(action_val) else ''
                except (TypeError, ValueError, IndexError):
                    action = ''
                
                if action and ('买' in action or '卖' in action):
                    # 检查是否是新信号
                    last_val = self._alerted_signals.get(item.code, '')
                    if str(action) != last_val:
                        self._alerted_signals[item.code] = str(action)
                        alerts.append(f"{item.name}({action})")
                        # ⚡ [SYNC] 转给 _on_signal_log，确保同步记录后再播报
                        self._on_signal_log(item.code, item.name, 'ALERT', action, is_high_priority=True)
        
        # 刷新热点面板表格
        if hasattr(self, 'hotlist_panel'):
            self.hotlist_panel._refresh_table()

        if alerts:
            alert_msg = " | ".join(alerts)
            # 状态栏提示 (如果界面存在)
            if self.isVisible():
                self.show_status_message(f"🔔 热点股异动: {alert_msg}", 10000)
            
            self._last_alert_time = now

    def on_dataframe_received(self, df, msg_type):
        """接收 DataFrame 更新 (优化: 避免阻塞主线程)
        
        [CRITICAL FIX] 防重复处理：
        - 当正在处理全量同步时，忽略后续的重复 ver=0 请求
        - 避免多个全量同步并发执行导致卡死
        
        [NEW] 实时热点监控
        """
        # [NEW] 实时热点监控
        self._check_hotspot_alerts(df)

        # ⚡ [CRITICAL] 初始化/检查防重复标志
        if not hasattr(self, '_is_processing_full_sync'):
            self._is_processing_full_sync = False
        if not hasattr(self, '_last_full_sync_time'):
            self._last_full_sync_time = 0
            
        if msg_type == 'UPDATE_DF_DATA' and isinstance(df, dict):
            # 新版字典协议
            m_type = df.get('type')
            payload = df.get('data')
            ver = df.get('ver', 0)
            
            # [NEW] 预先提取推送数据包中的 resample 周期，但并不在此处触发，需等待数据链物理渲染通过后执行
            target_resample = df.get('resample')
            
            # 版本校验逻辑
            # ⭐ [SYNC FIX] 如果 ver == 0，视为全量强制覆盖，无视之前的所有版本记录
            actual_type = df.get('type')
            
            # ⚡ [CRITICAL] 检测是否为全量同步请求
            is_full_sync = (m_type == 'UPDATE_DF_ALL' or ver == 0 or 
                           (m_type == 'UPDATE_DF_DATA' and actual_type == 'UPDATE_DF_ALL'))
            
            if is_full_sync:
                now = time.time()
                # ⚡ [CRITICAL] 防重复：如果正在处理或距离上次同步不到2秒，忽略
                if self._is_processing_full_sync:
                    logger.warning(f"[IPC] Ignoring duplicate full sync (already processing)")
                    return
                if now - self._last_full_sync_time < 2.0:
                    logger.warning(f"[IPC] Ignoring full sync request (too frequent, last: {now - self._last_full_sync_time:.2f}s ago)")
                    return
                    
                self._is_processing_full_sync = True
                self._last_full_sync_time = now
                self.expected_sync_version = ver
                logger.info(f"[IPC] Received Full Sync (ver={ver}, rows={len(payload)})")
                
                # ⚡ [CRITICAL] 暂停语音播报，防止 COM 冲突导致卡死
                if hasattr(self, 'voice_thread') and self.voice_thread:
                    # ⚡ [OPTIMIZATION] 使用真正的 pause() 挂起语音，避免 COM 冲突
                    self.voice_thread.pause()
                    self.voice_thread.pause_for_sync = True
                    logger.debug("[IPC] Voice thread PAUSED for full sync")
                
                def _safe_process():
                    logger.debug("[_safe_process] START")
                    try:
                        self._process_df_all_update(payload)
                        logger.debug("[_safe_process] _process_df_all_update completed")
                        
                        # [NEW] 🌟【物理对齐屏障】：确认全量数据物理应用与渲染全部成功后，才安全联动对齐最新的显示周期
                        if target_resample and hasattr(self, 'on_resample_changed'):
                            current_resample = str(getattr(self, 'resample', 'd') or 'd').lower().strip()
                            target_res_clean = str(target_resample).lower().strip()
                            if current_resample != target_res_clean:
                                logger.info(f"[IPC] Full sync completed successfully, auto-syncing Visualizer resample to '{target_res_clean}'.")
                                self.on_resample_changed(target_res_clean)
                    except Exception as e:
                        import traceback
                        logger.error(f"[_safe_process] Error: {e}")
                        logger.error(f"[_safe_process] Traceback: {traceback.format_exc()}")
                    finally:
                        self._is_processing_full_sync = False
                        # ⚡ [CRITICAL] 恢复语音播报（已弃用分块，直接恢复）
                        if hasattr(self, 'voice_thread') and self.voice_thread:
                            # ⚡ [OPTIMIZATION] 恢复语音
                            self.voice_thread.pause_for_sync = False
                            self.voice_thread.resume()
                            logger.debug("[IPC] Voice thread RESUMED after full sync")
                        logger.debug("[_safe_process] END, _is_processing_full_sync reset to False")
                        
                QtCore.QTimer.singleShot(50, _safe_process)
                return
                
            if m_type == 'UPDATE_DF_DIFF':
                if self.expected_sync_version != -1 and ver == self.expected_sync_version + 1:
                    self.expected_sync_version = ver
                    logger.info(f"[IPC] Received DF_DIFF (ver={ver}, rows={len(payload)})")
                    
                    # ⚡ [OPTIMIZATION] 大数据量 Diff 也需要暂停语音，防止卡顿
                    is_large_diff = len(payload) > 1000
                    if is_large_diff:
                        if hasattr(self, 'voice_thread') and self.voice_thread:
                            self.voice_thread.pause()
                            self.voice_thread.pause_for_sync = True
                            logger.debug(f"[IPC] Voice thread PAUSED for large DIFF ({len(payload)} rows)")

                    def _safe_apply_diff():
                        try:
                            self.apply_df_diff(payload)
                            
                            # [NEW] 🌟【物理对齐屏障】：确认差异数据补丁合并成功后，才安全联动对齐最新的显示周期
                            if target_resample and hasattr(self, 'on_resample_changed'):
                                current_resample = str(getattr(self, 'resample', 'd') or 'd').lower().strip()
                                target_res_clean = str(target_resample).lower().strip()
                                if current_resample != target_res_clean:
                                    logger.info(f"[IPC] Diff sync completed successfully, auto-syncing Visualizer resample to '{target_res_clean}'.")
                                    self.on_resample_changed(target_res_clean)
                        finally:
                            if is_large_diff:
                                if hasattr(self, 'voice_thread') and self.voice_thread:
                                    self.voice_thread.pause_for_sync = False
                                    self.voice_thread.resume()
                                    logger.debug("[IPC] Voice thread RESUMED after large DIFF")

                    QtCore.QTimer.singleShot(50, _safe_apply_diff)
                else:
                    logger.warning(f"[IPC] Version mismatch! Got {ver}, expected {self.expected_sync_version + 1}. Requesting full sync.")
                    self._request_full_sync()
            return

        if msg_type == "UPDATE_DF_ALL":
            # 同样应用防重复逻辑
            now = time.time()
            if self._is_processing_full_sync or (now - self._last_full_sync_time < 2.0):
                logger.warning(f"[IPC] Ignoring duplicate UPDATE_DF_ALL")
                return
            self._is_processing_full_sync = True
            self._last_full_sync_time = now
            
            # ⚡ [CRITICAL] 暂停语音播报
            if hasattr(self, 'voice_thread') and self.voice_thread:
                # ⚡ [OPTIMIZATION] 同样处理 UPDATE_DF_ALL
                self.voice_thread.pause()
                self.voice_thread.pause_for_sync = True
                logger.debug("[IPC] Voice thread PAUSED for UPDATE_DF_ALL")
            
            def _safe_process():
                try:
                    self._process_df_all_update(df)
                finally:
                    self._is_processing_full_sync = False
                    # ⚡ [CRITICAL] 恢复语音播报（已弃用分块，直接恢复）
                    if hasattr(self, 'voice_thread') and self.voice_thread:
                        self.voice_thread.pause_for_sync = False
                        self.voice_thread.resume()
                        logger.debug("[IPC] Voice thread RESUMED (UPDATE_DF_ALL)")
            QtCore.QTimer.singleShot(50, _safe_process)
        elif msg_type == "UPDATE_DF_DIFF":
            # diff 更新通常较小，可以直接处理
            QtCore.QTimer.singleShot(0, lambda: self.apply_df_diff(df))
        else:
            logger.warning(f"Unknown msg_type: {msg_type}")
    
    def _process_df_all_update(self, df):
        """处理完整 DataFrame 更新 (优化: 分块处理避免 UI 冻结)
        
        [OPTIMIZATION] 修复全量数据卡死问题：
        - 移除同步的 df.copy() 操作
        - 直接引用 DataFrame，避免大数据量时的内存复制阻塞
        """
        logger.debug(f"[_process_df_all_update] START: df type={type(df)}, rows={len(df) if df is not None else 'None'}")
        try:
            # ⚡ [CRITICAL FIX] 直接引用 DataFrame，不做 copy() 避免阻塞
            # copy() 在大数据量（5000+行）时可能需要数秒
            if df is not None and not df.empty:
                self.df_cache = df  # 直接引用，不复制
                self.df_all = df
                logger.debug(f"[_process_df_all_update] df_all updated, rows={len(self.df_all)}")
                
                # ⚡ [NEW] 推送数据给 Hotlist 后台线程 (Worker)
                if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
                    self.hotlist_panel.push_market_data(self.df_all)
            elif df is not None:
                self.df_cache = pd.DataFrame()
                self.df_all = self.df_cache
                logger.debug("[_process_df_all_update] df is empty, reset df_all")
            
            # ⚡ 更新表格 (完全异步)
            # ⭐ [SYNC FIX] 全量包 ver=0 必须强制刷新表格
            is_full = True # 默认全量
            logger.debug(f"[_process_df_all_update] Calling update_stock_table, force_full={is_full}")
            self.update_stock_table(self.df_all, force_full=is_full)
            logger.debug("[_process_df_all_update] update_stock_table dispatched")
            
            # ⭐ [STABILITY FIX] 移除了强制 processEvents，防止在大规模同步期间产生危险的逻辑重入
            
            # ⚡ 刷新监理看板 (延迟执行，避免阻塞)
            def _delayed_refresh():
                try:
                    logger.debug("[_delayed_refresh] Executing...")
                    if getattr(self, 'current_code', None) and hasattr(self, 'kline_plot'):
                        self._refresh_sensing_bar(self.current_code)
                    logger.debug("[_delayed_refresh] Done")
                except Exception as e:
                    logger.error(f"[_delayed_refresh] Error: {e}")
            QtCore.QTimer.singleShot(100, _delayed_refresh)
            
            # ⭐ [SYNC FIX] 确保 IPC 数据导致的布局剧烈变化后，K 线图能自适应感知新的几何尺寸
            if hasattr(self, 'kline_plot'):
                def _force_sync_geometry():
                    try:
                        logger.debug("[_force_sync_geometry] Executing...")
                        if not hasattr(self.kline_plot, 'vb'): return
                        vb = self.kline_plot.vb
                        # 1. 强力刷新坐标映射
                        vb.sigResized.emit(vb)
                        vb.update()
                        # 2. 如果当前处于全览模式，则自动重置一次以校准范围
                        self.kline_plot.update()
                        logger.debug("[_force_sync_geometry] Done")
                    except Exception as e:
                        logger.error(f"[_force_sync_geometry] Error: {e}")
                    
                # 稍微多等一会儿，确保表格渲染完毕且 QSplitter 动作结束
                QtCore.QTimer.singleShot(350, _force_sync_geometry)
            
            # ⚡ 处理热榜信号 (延迟执行，轻量操作)
            if SIGNAL_QUEUE_AVAILABLE:
                def _delayed_hot_signals():
                    try:
                        logger.debug("[_delayed_hot_signals] Executing...")
                        self._process_hot_signals(df if df is not None else self.df_all)
                        logger.debug("[_delayed_hot_signals] Done")
                    except Exception as e:
                        logger.error(f"[_delayed_hot_signals] Error: {e}")
                QtCore.QTimer.singleShot(200, _delayed_hot_signals)
            
            # ⚡ [FIX] 热点形态检测 - 驱动信号日志面板
            def _delayed_hotlist_check():
                try:
                    # 如果 self._check_hotlist_patterns 存在则调用，否则降级到 _check_hotspot_alerts
                    if hasattr(self, '_check_hotlist_patterns'):
                        self._check_hotlist_patterns()
                    else:
                        self._check_hotspot_alerts(df if df is not None else self.df_all)
                except Exception as e:
                    logger.error(f"[_delayed_hotlist_check] Error: {e}")
            QtCore.QTimer.singleShot(300, _delayed_hotlist_check)
            
            # ⚡ [NEW] 全市场缺口探测
            def _delayed_gap_check():
                try:
                    self._check_market_gaps()
                except Exception as e:
                    logger.debug(f"[_delayed_gap_check] Error: {e}")
            QtCore.QTimer.singleShot(500, _delayed_gap_check)

            self._schedule_filter_refresh(400)
            
            logger.debug("[_process_df_all_update] END: All tasks dispatched successfully")
                
        except Exception as e:
            import traceback
            logger.error(f"Error processing df_all update: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")

    def _request_full_sync(self):
        """向 Monitor 发送全量同步请求 (带重试)"""
        max_retries = 3
        for i in range(max_retries):
            try:
                success = send_code_via_pipe({"cmd": "REQ_FULL_SYNC", "port": 26668}, logger=logger,pipe_name=PIPE_NAME_TK)
                if success:
                    logger.info(f"[Sync] Requested full sync via Pipe (Attempt {i+1})")
                    # 暂时将版本设为无效，防止在收到全量包前继续处理碎片增量
                    self.expected_sync_version = -1
                    return
                else:
                    logger.warning(f"[Sync] Failed to send sync request via Pipe (Attempt {i+1})")
                    time.sleep(0.5) # Wait before retry
            except Exception as e:
                logger.error(f"[Sync] Request full sync error (Attempt {i+1}): {e}")
                time.sleep(0.5)
        
        logger.error("[Sync] Gave up requesting full sync after retries")

    def _process_hot_signals(self, df):
        """从df中提取热榜Top5推送到信号队列"""
        if not SIGNAL_QUEUE_AVAILABLE: return

        try:
            queue = SignalMessageQueue()
            # 确保有 Rank 列
            if 'Rank' not in df.columns:
                return

            # 转 numeric
            df_temp = df.copy()
            df_temp['Rank'] = pd.to_numeric(df_temp['Rank'], errors='coerce')

            # 取 Rank 前 5 (Rank > 0)
            top5 = df_temp[df_temp['Rank'] > 0].nsmallest(5, 'Rank')

            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            for _, row in top5.iterrows():
                code = row['code'] if 'code' in row else row.name
                if not isinstance(code, str): code = str(code)
                code = code.zfill(6)

                # 检查是否已经在队列Top中且未评估？避免重复刷屏?
                # SignalMessageQueue 会自动处理排序，但不会自动去重(相同timestamp)。
                # 作为一个简单策略，我们每次都推送最新的状态

                rank_val = int(row['Rank'])
                cat = row.get('category', '')

                msg = SignalMessage(
                    priority=rank_val,
                    timestamp=timestamp,
                    code=code,
                    name=row.get('name', ''),
                    signal_type='HOT_WATCH',
                    source='HOT_LIST',
                    reason=f"Rank#{rank_val}: {cat}",
                    score=100 - rank_val * 10
                )
                queue.push(msg)

            self._update_signal_badge()

        except Exception as e:
            logger.error(f"Error processing hot signals: {e}")

    def _flush_table_updates(self):
        """节流器回调：正式执行缓存的表格更新"""
        if self._closing or self.df_all is None or self.df_all.empty or not self._pending_changed_codes:
            return

        # 完成现有分块后再消费增量，避免高频请求使全量批次一直重启。
        if getattr(self, '_table_update_active', False):
            self._table_refresh_timer.start(50)
            return
        now = time.monotonic()
        remaining = 0.8 - (now - self._last_table_update_time)
        if remaining > 0:
            self._table_refresh_timer.start(max(1, int(remaining * 1000) + 1))
            return

        codes = self._pending_changed_codes.copy()
        self._pending_changed_codes.clear()
        
        logger.debug(f"[TableThrottle] Flushing {len(codes)} updates...")
        force_full = "ALL" in codes
        if force_full:
            codes.remove("ALL")
            
        # 如果 codes 为空且没有 ALL，说明没啥好更新的
        if not codes and not force_full:
            return
            
        self._table_refresh_timer.stop()
        try:
            self.update_stock_table(self.df_all, force_full=force_full, changed_codes=None if force_full else codes)
        except Exception as exc:
            self._pending_changed_codes.update(codes)
            if force_full:
                self._pending_changed_codes.add('ALL')
            self._table_refresh_timer.start(500)
            logger.warning(f"[TableThrottle] Update failed, retrying: {exc}")
            return
        self._last_table_update_time = now
        self._schedule_filter_refresh()

    def _is_filter_panel_visible(self):
        if self._closing or not hasattr(self, 'filter_panel') or not hasattr(self, 'main_splitter'):
            return False
        try:
            sizes = self.main_splitter.sizes()
            return len(sizes) > 2 and sizes[2] > 0
        except RuntimeError:
            return False

    def _schedule_filter_refresh(self, delay=200):
        if self._is_filter_panel_visible():
            # 各入口共享最早期限，持续行情不能把过滤刷新一直推迟。
            if not self._filter_refresh_timer.isActive() or self._filter_refresh_timer.remainingTime() > delay:
                self._filter_refresh_timer.start(delay)

    def _flush_filter_refresh(self):
        if not self._is_filter_panel_visible():
            return
        try:
            self.load_history_filters()
        except Exception as exc:
            logger.warning(f"[FilterRefresh] History reload failed: {exc}")

    def _flush_filter_query(self):
        if not self._is_filter_panel_visible():
            return
        try:
            self.on_filter_combo_changed(self.filter_combo.currentIndex())
        except Exception as exc:
            logger.warning(f"[FilterRefresh] Query refresh failed: {exc}")

    def update_df_all(self, df=None, changed_codes=None):
        """
        更新 df_all 数据并请求表格刷新 (节流)
        """
        if df is not None:
            self.df_all = df
            self.df_cache = df
            
        self.request_table_update(changed_codes)

    def request_table_update(self, changed_codes=None):
        """请求刷新表格 (带节流)"""
        if self._closing:
            return
        if changed_codes is None:
            self._pending_changed_codes.add("ALL")
        else:
            self._pending_changed_codes.update(changed_codes)
        if not self._pending_changed_codes:
            return
            
        now = time.monotonic()
        
        # ⚡ [OPTIMIZATION] 针对 5000+ 行的大数据列表，强行拉长刷新间隔
        actual_interval = self._table_update_interval
        n_rows = len(self.df_all) if self.df_all is not None else 0
        sparse_update = ("ALL" not in self._pending_changed_codes
                         and len(self._pending_changed_codes) <= 200
                         and bool(self._table_item_map))
        if sparse_update:
            actual_interval = min(actual_interval, 0.8)
        elif n_rows > 3000:
            # 极大数据量下，刷新频率降低到 10s 一次，优先保证 K 线渲染和 UI 响应
            actual_interval = max(actual_interval, 10.0) 
        elif n_rows > 1000:
            actual_interval = max(actual_interval, 3.0)
            
        # 立即更新或延迟
        elapsed = now - self._last_table_update_time
        if elapsed >= actual_interval:
            self._flush_table_updates()
        else:
            delay = max(1, int((actual_interval - elapsed) * 1000) + 1)
            if not self._table_refresh_timer.isActive() or self._table_refresh_timer.remainingTime() > delay:
                self._table_refresh_timer.start(delay)

    def _capture_view_state(self):
        """在切换数据前，精准捕获当前的可见窗口"""
        if not hasattr(self, 'day_df') or self.day_df.empty:
            self._prev_kline_too_short = False
            self._prev_total_bars = 0
            self._prev_is_very_short = False
            return
        try:
            total = len(self.day_df)
            self._prev_total_bars = total
            self._prev_is_very_short = (total < 35)
            self._prev_kline_too_short = (total < 35)

            if total < 35:
                # 🚀 [CRITICAL] 如果当前股票是极短数据，必须清理之前缓存的全部切片视口属性，防止干扰下一次切换后的新正常股！
                for attr in ['_prev_dist_left', '_prev_dist_right', '_prev_y_zoom', '_prev_y_center_rel', '_prev_is_full_view', '_prev_absolute_x', '_prev_absolute_y']:
                    if hasattr(self, attr):
                        delattr(self, attr)
                return

            vb = self.kline_plot.getViewBox()
            view_rect = vb.viewRect()

            # 1. 检测是否处于“全览”状态（即当前已经看完了绝大部分数据）
            # 如果左边缘接近 0 且右边缘接近末尾，则标记为 FullView
            self._prev_is_full_view = (view_rect.left() <= 15 and view_rect.right() >= total - 5)
            logger.debug(f'total: {total} _prev_is_full_view: { self._prev_is_full_view }')
            # 2. 捕获两端相对于末尾的偏移根数
            self._prev_dist_left = total - view_rect.left()
            self._prev_dist_right = total - view_rect.right()

            # 3. 捕获价格比例关系
            v_start, v_end = int(max(0, view_rect.left())), int(min(total, view_rect.right()))
            visible_old = self.day_df.iloc[v_start:v_end]
            if not visible_old.empty:
                old_h, old_l = visible_old['high'].max(), visible_old['low'].min()
                old_rng = old_h - old_l if old_h > old_l else 1.0
                self._prev_y_zoom = view_rect.height() / old_rng
                self._prev_y_center_rel = (view_rect.center().y() - old_l) / old_rng
            else:
                self._prev_y_zoom = None

            # 4. 捕获绝对 X 轴和 Y 轴区间，供 force 局部刷新（如支撑线切换）时 100% 精准还原
            self._prev_absolute_x = (view_rect.left(), view_rect.right())
            self._prev_absolute_y = (view_rect.bottom(), view_rect.top())

            # logger.debug(f"[VIEW] Capture: is_full={self._prev_is_full_view}, left_d={self._prev_dist_left:.1f}")
        except Exception as e:
            logger.debug(f"Capture state failed: {e}")

    def _reset_kline_view(self, df=None, force=False, target_width=None):
        """
        ⭐ [极限性能版] 重置 K 线视图范围 (仅重设显示视角，不重置或清理任何底层数据和曲线)
        
        Args:
            df: DataFrame，用于计算 Y 轴范围，默认使用 self.day_df
            force: 是否强制重置，忽略手动调整状态
            target_width: 强制使用的图表宽度（像素），用于布局加载时的预计算
        """
        try:
            is_from_button = isinstance(df, bool)
            
            # 如果是手动点击 Reset 按钮，解除视角锁定
            if is_from_button:
                self._manual_view_lock = False
                logger.debug("Manual viewport reset triggered (Button Click), resetting display range only...")

            # 1. 净化 df 参数
            if df is None or isinstance(df, bool):
                df = getattr(self, 'day_df', None)
            
            # 2. 确保 df 是 DataFrame 且不为空
            if df is None or not isinstance(df, pd.DataFrame) or df.empty:
                return
            
            total_bars = len(df)
            vb = self.kline_plot.getViewBox()
            
            # ========== 1. 计算图表区域的实际像素宽度 ==========
            chart_pixel_width = 800  # 默认值
            sizes = []
            if target_width is not None and isinstance(target_width, (int, float)) and target_width > 0:
                chart_pixel_width = int(target_width)
            elif hasattr(self, 'kline_widget') and self.kline_widget.width() > 100:
                chart_pixel_width = self.kline_widget.width()
            elif hasattr(self, 'main_splitter'):
                try:
                    sizes = self.main_splitter.sizes()
                    if len(sizes) >= 2:
                        chart_pixel_width = max(sizes[1], 200)
                except Exception:
                    pass
            
            if chart_pixel_width <= 200: # 最后的兜底
                try:
                    vb_width = vb.width()
                    if vb_width and vb_width > 100:
                        chart_pixel_width = vb_width
                except Exception:
                    pass
            
            # ========== 2. 计算可见 K 线数 ==========
            # 增加单根 K 线宽度，减少可见根数，使显示不那么“拥挤”
            BAR_PIXEL_WIDTH = 18
            visible_bars = max(35, int(chart_pixel_width / BAR_PIXEL_WIDTH))
            visible_bars = min(visible_bars, 120) 
            
            # ========== 3. 计算 X 轴范围 ==========
            # 始终让最新数据在右侧可见，预留极少量的 K 线位置确保右侧紧凑
            RIGHT_MARGIN = 2 
            x_max = total_bars + RIGHT_MARGIN
            x_min = max(-1, total_bars - visible_bars)
            
            # ========== 4. 设置 X 轴范围 ==========
            vb.setRange(xRange=(x_min, x_max), padding=0)
            
            # ========== 5. 自适应 Y 轴 ==========
            visible_start = int(max(0, x_min))
            visible_end = int(min(total_bars, x_max))
            
            if visible_start < visible_end and visible_start < len(df):
                visible_df = df.iloc[visible_start:visible_end]
                if visible_df is not None and not visible_df.empty and 'high' in visible_df.columns and 'low' in visible_df.columns:
                    y_high = visible_df['high'].max()
                    y_low = visible_df['low'].min()
                    y_margin = (y_high - y_low) * 0.05  # 5% 边距
                    vb.setRange(yRange=(y_low - y_margin, y_high + y_margin), padding=0)
            
            # ========== 6. 启用 Y 轴自动范围 ==========
            vb.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)
            vb.setAutoVisible(y=True)
            
            logger.debug(f"[_reset_kline_view] Viewport reset completed instantaneously: bars={total_bars}, visible={visible_bars}")

        except Exception as e:
            logger.warning(f"[_reset_kline_view] Failed: {e}")
            import traceback
            traceback.print_exc()
            try:
                vb = self.kline_plot.getViewBox()
                vb.enableAutoRange(enable=True)
            except Exception:
                pass

    def _reset_tick_view(self, tick_df=None, pre_close=None):
        """
        ⭐ [NEW] 重置分时图 (Tick Plot) 视图范围
        支持在 render_charts 中自动调用，或通过 R 键手动触发。
        """
        try:
            # 1. 确定数据源与极限值
            if tick_df is not None and not tick_df.empty:
                prices = pd.to_numeric(tick_df['close'], errors='coerce').to_numpy(dtype=float)
                prices = prices[np.isfinite(prices)]
                if not len(prices):
                    return
                high = pd.to_numeric(tick_df.get('high', tick_df['close']), errors='coerce').to_numpy(dtype=float)
                low = pd.to_numeric(tick_df.get('low', tick_df['close']), errors='coerce').to_numpy(dtype=float)
                valid_high = high[np.isfinite(high)]
                valid_low = low[np.isfinite(low)]
                if len(valid_high) and len(valid_low):
                    y_max = float(valid_high.max())
                    y_min = float(valid_low.min())
                else:
                    y_max = prices.max() if prices.size > 0 else 0
                    y_min = prices.min() if prices.size > 0 else 0
                
                x_count = len(tick_df)
                
                # 缓存状态供 R 键重置使用
                self.tick_high_max = y_max
                self.tick_low_min = y_min
                self.tick_x_max = x_count - 1
            else:
                # 如果没传 df，使用缓存
                y_max = getattr(self, 'tick_high_max', 0)
                y_min = getattr(self, 'tick_low_min', 0)
                x_max_idx = getattr(self, 'tick_x_max', 0)
                x_count = x_max_idx + 1
                if y_max == 0 and y_min == 0:
                    return # 无数据可重置
            
            # 2. 确定昨日收盘价 (基准线)
            if pre_close is None:
                pre_close = getattr(self, 'current_pre_close', 0)
            
            if not np.isfinite(pre_close) or pre_close <= 0:
                # 最后的兜底：如果完全没数据，不重置
                if x_count == 0: return
                pre_close = y_max if y_max > 0 else 1.0

            # 3. 计算 Y 轴自适应范围
            view_y_max = max(y_max, pre_close)
            view_y_min = min(y_min, pre_close)
            y_range = view_y_max - view_y_min
            
            if y_range <= 0: 
                y_range = pre_close * 0.01
            
            padding = y_range * 0.1
            
            vb = self.tick_plot.getViewBox()
            # 设置 Y 轴范围 (确保基准线和成交价都在视野内)
            vb.setYRange(view_y_min - padding, view_y_max + padding, padding=0)
            
            # 4. 设置 X 轴范围 (时间轴)
            if x_count > 0:
                x_min = 0
                x_max = x_count - 1
                # [FIX] 回归标准对齐后，恢复适度边距 (0.02)
                x_pad_left = (x_max - x_min) * 0.04 if x_max > x_min else 1
                x_pad_right = (x_max - x_min) * 0.01 if x_max > x_min else 1
                vb.setXRange(x_min - x_pad_left, x_max + x_pad_right, padding=0)
            
        except Exception as e:
            logger.debug(f"[_reset_tick_view] Failed: {e}")

    def load_stock_by_code(self, code, name=None, **kwargs):
        """
        加载股票数据并渲染。支持可扩展参数模式：
        1. 字符串模式: "CODE|代码|key1=val1|key2=val2" (来自 IPC)
        2. 字典模式: 通过 **kwargs 传入 (来自 Queue)
        """
        # [FIX] 强制类型安全，防止 Queue 传递非标字符串导致的底层库查询失败
        if code is not None:
            code = str(code).strip()
            
        # [UPGRADE] 始终捕获当前视角，以便切换股票或周期时能尽可能保持缩放习惯
        self._capture_view_state()

        if isinstance(code, str):
            # 1. 清理可能的空白和前缀
            code = code.strip()
            if code.startswith("CODE|"):
                code = code[5:] # 移除 "CODE|"
            # 2. 解析可能的参数管道符 (code|key=val)
            if "|" in code:
                parts = code.split('|')
                real_code = parts[0]
                
                # 解析后续参数
                for p in parts[1:]:
                    if "=" in p:
                        try:
                            k, v = p.split("=", 1)
                            kwargs[k.strip()] = v.strip()
                        except ValueError:
                            pass
                code = real_code
        
        # [NEW] Capture signal metadata for marking
        self.current_signal_date = kwargs.get('signal_date')
        self.current_signal_type = kwargs.get('signal_type', 'Follow')
        
        # [NEW] Handle specific commands from Monitor (e.g. key bindings)
        if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
            if code == 'TOGGLE_HOTLIST':
                if self.hotlist_panel.isVisible():
                    self.hotlist_panel.hide()
                else:
                    self.hotlist_panel.show()
                    self.hotlist_panel.raise_()
                    self.hotlist_panel.activateWindow()
                return

        logger.debug(f'code: {code} :kwargs :{kwargs}')
        # --- 解析可扩展参数 ---
        params = kwargs.copy()
        # --- 处理周期同步 (resample) ---
        target_resample = params.get('resample')
        if target_resample and target_resample in self.resample_keys:
            if target_resample != self.resample:
                logger.info(f"Syncing resample to {target_resample}")
                # 调用 on_resample_changed 会触发递归调用 load_stock_by_code，
                # 但内部有相同 code/resample 的拦截逻辑
                self.on_resample_changed(target_resample)

        # 🚀 [UPGRADE] 智能时间会话管理：支持历史会话“漂移”与实时状态自动重置
        has_reset_linkage = False
        # ⭐ 核心补强：如果外部显式要求重置历史（reset_history=True），则直接清理
        if kwargs.get('reset_history') and hasattr(self, 'active_time_linkage'):
             self.active_time_linkage = {}
             has_reset_linkage = True
             logger.debug(f"[Linkage] Explicitly reset due to reset_history=True")

        # [NEW] 针对重点关注股，自动注入其关注日作为 active_time_linkage 联动日期
        is_fav_linkage = False
        try:
            from global_favorites import GlobalFavoriteManager
            fav_mgr = GlobalFavoriteManager()
            norm_code = str(code).strip().zfill(6) if code else ""
            fav_stocks = fav_mgr.get_favorite_stocks()
            if norm_code in fav_stocks or str(code) in fav_stocks:
                add_date = fav_mgr.get_favorite_stock_date(norm_code)
                if add_date and not kwargs.get('timestamp') and not kwargs.get('signal_date'):
                    self.active_time_linkage = {
                        'code': code,
                        'timestamp': add_date,
                        'label': '重点关注',
                        'price': None,
                        'auto_scroll': True
                    }
                    has_reset_linkage = False
                    is_fav_linkage = True
                    logger.debug(f"[Linkage] Favorited stock {code} automatically mapped to its add_date: {add_date}")
        except Exception as e:
            logger.debug(f"Failed to auto-apply favorite add_date: {e}")

        if not has_reset_linkage and hasattr(self, 'active_time_linkage') and self.active_time_linkage.get('timestamp'):
            # 如果当前 linkage 是重点关注个股且代码匹配，则保留该联动属性，防范被下方通用 IPC 逻辑误清空
            if not is_fav_linkage and self.active_time_linkage.get('label') == '重点关注' and self.active_time_linkage.get('code') == code:
                is_fav_linkage = True

            if not is_fav_linkage:
                t_str = str(self.active_time_linkage.get('timestamp')).replace("-", "")
                last_td = str(cct.get_last_trade_date()).replace("-", "")
                
                if t_str < last_td:
                    # 🚀 [HISTORY SESSION] 处于历史回放会话中
                    if self.active_time_linkage.get('code') != code:
                        # 如果是普通代码切换（内部点击或搜索，未带新时间戳），则让历史会话“漂移”到新代码上
                        if not kwargs.get('timestamp') and not kwargs.get('signal_date'):
                            self.active_time_linkage['code'] = code
                            # 重置 auto_scroll 以便于新图表能自动定位到该历史点
                            self.active_time_linkage['auto_scroll'] = True 
                            logger.debug(f"[Linkage] History session drifted to {code} at {self.active_time_linkage.get('timestamp')}")
                    elif not kwargs.get('timestamp') and not kwargs.get('signal_date'):
                        # 🚀 [ALIGNED] 同代码重复点击时，保持当前历史会话，不再意外退出回归实时
                        logger.debug(f"[Linkage] Staying in history session for {code}")
                else:
                    # 🚀 [REALTIME] 如果是今天的联动（实时联动不具备“会话持续性”），代码不匹配时清理
                    if self.active_time_linkage.get('code') != code or (not kwargs.get('timestamp') and not kwargs.get('signal_date')):
                        self.active_time_linkage = {}
                        has_reset_linkage = True
                        logger.debug(f"[Linkage] Realtime linkage reset due to code switch/refresh for {code}")

        # --- 周期同步拦截 ---
        if self.current_code == code and self.select_resample == self.resample and not self.day_df.empty:
            # 如果仅仅是重置了联动状态，我们需要强制重新渲染一次以抹除标记
            if has_reset_linkage:
                self.render_charts(code, self.day_df, None, force=True)
                return

            # 🚀 [IPC OPTIMIZATION] 如果代码没变但是有待处理的联动信号
            if hasattr(self, 'active_time_linkage') and self.active_time_linkage.get('code') == code:
                current_ts = self.active_time_linkage.get('timestamp')
                last_processed_ts = getattr(self, '_last_ipc_linkage_ts', None)
                if current_ts != last_processed_ts:
                    logger.info(f"[IPC] New linkage timestamp ({current_ts}) for {code}, triggering redraw.")
                    self.render_charts(code, self.day_df, None, force=True)
                    self._last_ipc_linkage_ts = current_ts
                else:
                    logger.debug(f"[IPC] Duplicate linkage ({current_ts}) for {code}, skipping redraw.")
            return
        
        # ⭐ 清理交互状态，防止数据残留 (1.2/1.3)
        self.current_code = code
        self._render_seq += 1 # [NEW] 递增渲染序列号
        self._last_stock_switch_time = time.time()  # 记录切股时间
        self.select_resample = self.resample
        self.tick_prices = np.array([])
        self.tick_avg_prices = np.array([])
        self.tick_times = []
        self.current_kline_signals = []
        self.current_tick_crosshair_idx = -1
        
        # [NEW] Main View Linkage -> Signal Log Panel (Reverse Linkage)
        # Highlight the stock in Signal Log Panel if visible, but DO NOT steal focus
        if hasattr(self, 'signal_log_panel') and self.signal_log_panel and self.signal_log_panel.isVisible():
            self.signal_log_panel.highlight_row_by_content(code, "")
        self._hide_crosshair()
        self._hide_tick_crosshair()


        current_row = self.stock_table.currentRow()
        found_in_list = False

        for row in range(self.stock_table.rowCount()):
            item = self.stock_table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == str(code):

                if row != current_row:
                    self.stock_table.blockSignals(True)
                    self.stock_table.setCurrentCell(row, 0)
                    self.stock_table.blockSignals(False)

                    self.stock_table.scrollToItem(
                        item, QAbstractItemView.ScrollHint.EnsureVisible
                    )
                found_in_list = True
                break

        # 如果列表中没找到且提供了名称，则临时添加到列表并选中 (解决信号联动问题)
        if not found_in_list and name:
            row = 0 # 插入到顶部
            self.stock_table.insertRow(row)

            # Code
            is_alerted = get_alert_manager().is_alerted(code)
            display_name = f"🔔{name}" if is_alerted else name
            alert_bg = QColor("#4B0082") if is_alerted else None
            alert_fg = QColor("#FFFFFF") if is_alerted else None

            code_item = QTableWidgetItem(str(code))
            code_item.setData(Qt.ItemDataRole.UserRole, str(code))
            code_item.setFlags(code_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if is_alerted:
                code_item.setBackground(alert_bg)
                code_item.setForeground(alert_fg)
            self.stock_table.setItem(row, 0, code_item)

            # Name
            name_item = QTableWidgetItem(str(display_name))
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if is_alerted:
                name_item.setBackground(alert_bg)
                name_item.setForeground(alert_fg)
            self.stock_table.setItem(row, 1, name_item)

            # Update maps
            self.code_name_map[str(code)] = str(name)
            if str(code) not in self.code_info_map:
                self.code_info_map[str(code)] = {"name": str(name)}

            # Select and Scroll
            self.stock_table.clearSelection() # 清除之前的选择
            self.stock_table.setCurrentCell(row, 0)
            self.stock_table.scrollToItem(code_item, QAbstractItemView.ScrollHint.EnsureVisible)
        
        if getattr(self, "_last_rendered_code", None) != code:
            self.kline_plot.setTitle(f"Loading {code}...")
            self._last_title_cache_key = None # 强制失效缓存，确保加载完能刷回正式标题
            self._last_full_title = None      # 强制失效全标题缓存
        
        # ⭐ [DEBOUNCE] 关键：将后续耗时的加载任务推入防抖队列
        self._pending_load_params = {
            'code': code,
            'name': name,
            'kwargs': kwargs
        }
        self._data_load_timer.start(self._data_load_debounce_ms)

    def _execute_delayed_load(self):
        """[NEW] 执行防抖后的真实异步加载逻辑"""
        if not self._pending_load_params:
            return
            
        params = self._pending_load_params
        code = params['code']
        name = params.get('name')
        kwargs = params.get('kwargs', {})
        
        # 释放负载，防止重复执行
        self._pending_load_params = None

        # ⭐ [NEW] 加载守卫 (Loading Guard)
        # 如果当前 loader 已经在加载这一只股票且周期相同，则无需重复开启新线程
        if hasattr(self, 'loader') and self.loader is not None and self.loader.isRunning():
            if self.loader.code == code and self.loader.resample == self.resample:
                logger.debug(f"[DataLoaderThread] Guard: Already loading {code} ({self.resample}), skipped.")
                return

        # ⭐ 清理旧的 DataLoaderThread，使用回收站机制防止闪推
        if hasattr(self, 'loader') and self.loader is not None:
            if self.loader.isRunning():
                # [NEW] 显式中断旧线程逻辑，释放 HDF5 锁
                self.loader.stop_logic()
                
                logger.debug(f"[DataLoaderThread] Moving active thread to scavenger: {id(self.loader)}")
                try:
                    self.loader.data_loaded.disconnect()  # 重要：断开信号，防止旧数据乱跳
                except Exception:
                    pass
                # 将运行中的线程移入回收站
                self.garbage_threads.append(self.loader)
            self.loader = None

        # ② 加载历史
        with timed_ctx("DataLoaderThreadloader", warn_ms=30):
            # 如果开启策略模拟，则需要加载完整日线指标 (fastohlc=False)
            fastohlc_val = not getattr(self, 'show_strategy_simulation', False)
            self.loader = DataLoaderThread(
                code,
                self.hdf5_mutex,
                resample=self.resample,
                fastohlc=fastohlc_val,
                sina=self.sina, # Pass shared instance
                parent_win=self
            )
        with timed_ctx(f"data_loaded {code}", warn_ms=50):
            self.loader.data_loaded.connect(self._on_initial_loaded)
        with timed_ctx("start", warn_ms=80):
            self.loader.start()

        # ---- 3. 如果开启 realtime，则确保推送任务 ----
        with timed_ctx("start_realtime_worker", warn_ms=80):
            if self.realtime:
                # 不再检查时间，让 worker 进程自己决定是休眠还是强制抓取一次
                self._start_realtime_process(code)
        if logger.level == LoggerFactory.DEBUG:
            print_timing_summary(top_n=6)

    def show_stock(self, code, name=None, **kwargs):
        """ Alias for load_stock_by_code for backward compatibility """
        return self.load_stock_by_code(code, name, **kwargs)

    def _draw_hotspot_markers(self, code, x_axis, day_df):
        """在 K 线图上绘制热点加入标记 - 复用对象版"""
        self._clear_hotspot_markers() # [FIX] 先清理，防止切股残留
        
        if not hasattr(self, 'hotlist_panel'):
            return
            
        # 1. 初始化持久项 (只运行一次)
        if not hasattr(self, 'hotspot_line_p'):
            self.hotspot_line_p = pg.PlotCurveItem(pen=pg.mkPen('#FF4500', width=1, style=Qt.PenStyle.DashLine))
            self.hotspot_label_p = pg.TextItem(anchor=(0, 1))
            self.hotspot_marker_p = pg.TextItem(html='<div style="font-size: 14pt;">🔥</div>', anchor=(0, 0))
            self.kline_plot.addItem(self.hotspot_line_p)
            self.kline_plot.addItem(self.hotspot_label_p)
            self.kline_plot.addItem(self.hotspot_marker_p)
            
        # 默认隐藏
        self.hotspot_line_p.hide()
        self.hotspot_label_p.hide()
        self.hotspot_marker_p.hide()

        # 尝试匹配：直接匹配 or 6位代码匹配
        target_item = None
        
        # 1. 直接匹配
        if self.hotlist_panel.contains(code):
            for it in self.hotlist_panel.items:
                if it.code == code:
                    target_item = it
                    break
        
        # 2. 如果没找到，尝试模糊匹配 (6位代码)
        if not target_item:
            short_code = code[:6]
            for it in self.hotlist_panel.items:
                if it.code[:6] == short_code:
                    target_item = it
                    break
                    
        if not target_item: 
            return
        
        item = target_item
        
        try:
            # 解析日期
            add_time_str = item.add_time
            if len(add_time_str) >= 10:
                add_date = add_time_str[:10]
            else:
                add_date = add_time_str
            
            # 查找对应的 K 线索引
            idx = -1
            if add_date in day_df.index:
                idx_res = day_df.index.get_loc(add_date)
                if isinstance(idx_res, slice):
                    idx = idx_res.start
                elif hasattr(idx_res, '__iter__'): 
                    idx = idx_res[0]
                else:
                    idx = idx_res
            
            # Fallback: 如果是今天但 index 里还没刷出来，强制用最后一根
            if idx == -1:
                today_str = datetime.now().strftime("%Y-%m-%d")
                if add_date == today_str:
                    idx = len(day_df) - 1
            
            if idx != -1:
                # 获取坐标
                try: 
                    x_pos = x_axis[idx] 
                except:
                    x_pos = idx
                
                price = item.add_price
                
                # 更新位置并显示
                line_len = 12
                x_end = x_pos + line_len
                self.hotspot_line_p.setData(x=[x_pos, x_end], y=[price, price])
                self.hotspot_line_p.show()

                msg = f'<div style="color: #FF4500; font-weight: bold; font-size: 9pt;">¥{price:.2f}</div>'
                self.hotspot_label_p.setHtml(msg)
                self.hotspot_label_p.setPos(x_pos, price)
                self.hotspot_label_p.show()

                self.hotspot_marker_p.setPos(x_pos, price)
                self.hotspot_marker_p.show()
                
        except Exception as e:
            logger.debug(f"Draw hotspot marker error: {e}")


    def _draw_signal_annotation(self, code, x_axis, day_df):
        """在 K 线图上绘制被点击的信号标注 - 复用对象版"""
        # 1. 初始化持久项
        if not hasattr(self, 'anno_arrow_p'):
            self.anno_arrow_p = pg.ArrowItem(angle=90, tipAngle=30, baseAngle=20, headLen=15, tailLen=10, tailWidth=5, pen={'color': 'w', 'width': 1})
            self.anno_label_p = pg.TextItem(anchor=(0.5, 0))
            self.kline_plot.addItem(self.anno_arrow_p)
            self.kline_plot.addItem(self.anno_label_p)
            
            def on_click(event):
                self.show_supervision_details()
            self.anno_arrow_p.mouseClickEvent = on_click
            self.anno_label_p.mouseClickEvent = on_click
            
        # 默认隐藏
        self.anno_arrow_p.hide()
        self.anno_label_p.hide()
        
        # 检查是否有激活的信号上下文，并且代码匹配
        if not hasattr(self, 'active_signal_context') or not self.active_signal_context:
            return
            
        ctx = self.active_signal_context
        if ctx.get('code') != code:
            return
            
        try:
            # 定位到最后一根 K 线
            idx = len(day_df) - 1
            if idx < 0: return
            
            # 获取坐标
            try:
                x_pos = x_axis[idx]
            except:
                x_pos = idx
                
            row = day_df.iloc[idx]
            high_val = row['high']
            low_val = row['low']
            
            pattern = ctx.get('pattern', 'SIGNAL')
            message = ctx.get('message', '')
            
            short_msg = pattern
            if "卖出" in message:
                short_msg = "卖出"
            elif "买入" in message:
                short_msg = "买入"
            
            is_sell = "卖出" in message or "高开" in pattern or "回落" in pattern
            
            if is_sell:
                anchor_y = high_val
                self.anno_arrow_p.setStyle(angle=-90, brush='g')
                self.anno_arrow_p.setPos(x_pos, anchor_y)
                
                label_html = f'<div style="color: #00FF00; font-weight: bold; font-size: 10pt;">{short_msg}</div>'
                self.anno_label_p.setHtml(label_html)
                self.anno_label_p.setAnchor((0.5, 1))
                self.anno_label_p.setPos(x_pos, anchor_y + (high_val * 0.01))
            else:
                anchor_y = low_val
                self.anno_arrow_p.setStyle(angle=90, brush='r')
                self.anno_arrow_p.setPos(x_pos, anchor_y)
                
                label_html = f'<div style="color: #FF0000; font-weight: bold; font-size: 10pt;">{short_msg}</div>'
                self.anno_label_p.setHtml(label_html)
                self.anno_label_p.setAnchor((0.5, 0))
                self.anno_label_p.setPos(x_pos, anchor_y - (low_val * 0.01))

            self.anno_arrow_p.show()
            self.anno_label_p.show()
            logger.debug(f"[Annotation] Updated signal annotation for {code}: {short_msg}")
        except Exception as e:
            logger.error(f"Failed to draw signal annotation: {e}")

    def _query_sqlite_cached(self, db_path: str, query: str, params: tuple = (), ttl: float = 5.0):
        """
        [PERF] 集中式 SQLite 内存只读缓存与并发保护池
        1. 基于内存 TTL (默认 5s) 拦截高频重复查询，杜绝主渲染线程高频磁盘 I/O
        2. 多模块间 (如 _get_follow_signals 与 _draw_follow_lines) 共享查询结果
        3. 只读连接 + 短超时，安全降级不阻断主流程
        """
        if not hasattr(self, '_db_query_cache'):
            self._db_query_cache = {}

        now = time.time()
        cache_key = (db_path, query, params)
        cached_entry = self._db_query_cache.get(cache_key)

        if cached_entry is not None and (now - cached_entry[0] < ttl):
            return cached_entry[1]

        # 检查数据库文件是否存在
        if not os.path.exists(db_path):
            self._db_query_cache[cache_key] = (now, None)
            return None

        try:
            try:
                from db_utils import SQLiteConnectionManager
                manager = SQLiteConnectionManager.get_instance(db_path)
                with manager.execute_query(query, params) as cursor:
                    row = cursor.fetchone()
                self._db_query_cache[cache_key] = (now, row)
                return row
            except Exception:
                import sqlite3
                # 使用 URI 只读模式与极速超时
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
                c = conn.cursor()
                c.execute(query, params)
                row = c.fetchone()
                conn.close()
                self._db_query_cache[cache_key] = (now, row)
                return row
        except Exception:
            # 降级尝试普通连接
            try:
                import sqlite3
                conn = sqlite3.connect(db_path, timeout=2)
                c = conn.cursor()
                c.execute(query, params)
                row = c.fetchone()
                conn.close()
                self._db_query_cache[cache_key] = (now, row)
                return row
            except Exception as e:
                logger.debug(f"[DBPool] SQLite query error on {db_path}: {e}")
                self._db_query_cache[cache_key] = (now, None)
                return None

    def _clear_hotspot_markers(self):
        """清理旧的热点标记 - [SAFETY] 独立属性安全隐藏"""
        for attr in ['hotspot_line_p', 'hotspot_label_p', 'hotspot_marker_p']:
            if hasattr(self, attr):
                getattr(self, attr).hide()


    def _clear_follow_markers(self):
        """清理旧的跟单标记 - [SAFETY] 独立属性安全隐藏"""
        for attr in ['follow_line_p', 'follow_label_p', 'follow_marker_p', 'exit_line_p', 'exit_label_p', 'exit_marker_p']:
            if hasattr(self, attr):
                getattr(self, attr).hide()


    def _get_follow_signals(self, code, day_df) -> list[SignalPoint]:
        """获取跟单信号点列表 (Follow/Exit) - [PERF] 数据库内存只读池"""
        signals = []
        try:
            # 1. 优先处理显式传递的上下文 (来自双击/联动)
            if getattr(self, 'current_signal_type', None) == 'follow' and getattr(self, 'current_signal_date', None):
                t_date = self.current_signal_date
                idx = self._find_date_index(day_df, t_date)
                if idx != -1:
                    price = day_df['close'].iloc[idx]
                    signals.append(SignalPoint(
                        code=code, timestamp=t_date, bar_index=idx, price=price,
                        signal_type=SignalType.FOLLOW, reason="Follow Entry (Manual)"
                    ))
                return signals

            # 2. 查询 follow_queue (共享 _query_sqlite_cached 5s TTL 缓存)
            row = self._query_sqlite_cached(
                "signal_strategy.db",
                "SELECT detected_date, exit_date, detected_price, exit_price, status FROM follow_queue WHERE code = ? ORDER BY detected_date DESC LIMIT 1",
                (code[:6],),
                ttl=5.0
            )
            if not row:
                return signals

            detected_date, exit_date, detected_price, exit_price, status = row
            
            # 1. Follow Entry
            if detected_date:
                idx = self._find_date_index(day_df, detected_date)
                if idx != -1:
                    price = detected_price if detected_price else day_df['close'].iloc[idx]
                    signals.append(SignalPoint(
                        code=code, timestamp=detected_date, bar_index=idx, price=price,
                        signal_type=SignalType.FOLLOW, reason="Follow Entry"
                    ))

            # 2. Exit
            if exit_date and status == "EXITED":
                idx = self._find_date_index(day_df, exit_date)
                if idx != -1:
                    price = exit_price if exit_price else day_df['close'].iloc[idx]
                    signals.append(SignalPoint(
                        code=code, timestamp=exit_date, bar_index=idx, price=price,
                        signal_type=SignalType.EXIT_FOLLOW, reason="Follow Exit"
                    ))
                    
        except Exception as e:
            logger.debug(f"Get follow signals error: {e}")
            
        return signals

    def _draw_follow_lines(self, code, day_df):
        """仅绘制跟单的价格参考线 (虚线) - [PERF] 数据库内存只读池"""
        self._clear_follow_markers()
        
        row = self._query_sqlite_cached(
            "signal_strategy.db",
            "SELECT detected_date, exit_date, detected_price, exit_price, status FROM follow_queue WHERE code = ? ORDER BY detected_date DESC LIMIT 1",
            (code[:6],),
            ttl=5.0
        )
        if not row:
            return

        try:
            detected_date, exit_date, detected_price, exit_price, status = row
            
            # Entry Line
            if detected_date:
                self._draw_single_line(day_df, detected_date, detected_price, 'follow', '#FFD700')
            
            # Exit Line
            if exit_date and status == "EXITED":
                self._draw_single_line(day_df, exit_date, exit_price, 'exit', '#FF4500')
        except Exception:
            pass

    def _get_watchlist_signals(self, code, day_df) -> list[SignalPoint]:
        """获取观察池信号标记 (WATCH) - [PERF] 数据库内存只读池"""
        signals = []
        try:
            # 1. 优先处理显式传递的上下文 (来自双击/联动)
            if getattr(self, 'current_signal_type', None) == 'watchlist' and getattr(self, 'current_signal_date', None):
                t_date = self.current_signal_date
                idx = self._find_date_index(day_df, t_date)
                if idx != -1:
                    price = day_df['close'].iloc[idx]
                    signals.append(SignalPoint(
                        code=code, timestamp=t_date, bar_index=idx, price=price,
                        signal_type=SignalType.WATCH, reason="Watchlist Trigger (Context)"
                    ))
                return signals

            # 2. 数据库回溯 (共享 _query_sqlite_cached 5s TTL 缓存)
            row = self._query_sqlite_cached(
                "signal_strategy.db",
                "SELECT discover_date, discover_price FROM hot_stock_watchlist WHERE code = ? AND validation_status != 'DROPPED' ORDER BY discover_date DESC LIMIT 1",
                (code[:6],),
                ttl=5.0
            )
            if row:
                d_date, d_price = row
                if d_date:
                    idx = self._find_date_index(day_df, d_date)
                    if idx != -1:
                        price = d_price if d_price else day_df['close'].iloc[idx]
                        signals.append(SignalPoint(
                            code=code, timestamp=d_date, bar_index=idx, price=price,
                            signal_type=SignalType.WATCH, reason="Watchlist Discovery"
                        ))
        except Exception as e:
            logger.debug(f"Error getting watchlist signals: {e}")
        return signals

    def _draw_single_line(self, day_df, target_date, price, prefix, color):
        idx = self._find_date_index(day_df, target_date)
        if idx == -1: return
        
        if not price: price = day_df['close'].iloc[idx]
        
        attr_line = f'{prefix}_line_p'
        if not hasattr(self, attr_line):
            setattr(self, attr_line, pg.PlotCurveItem(pen=pg.mkPen(color, width=1, style=Qt.PenStyle.DashLine)))
            self.kline_plot.addItem(getattr(self, attr_line))
            
        line_item = getattr(self, attr_line)
        line_item.setData(x=[idx, idx + 15], y=[price, price])
        line_item.show()

    def _find_date_index(self, day_df, target_date):
        """Helper to find date index - [PERF] O(1) 优先快速映射"""
        if ' ' in target_date: target_date = target_date.split(' ')[0]
        
        # ⚡ [PERF] 优先利用权威的 _cached_date_map 执行 O(1) 字典查找
        if hasattr(self, '_cached_date_map') and self._cached_date_map and target_date in self._cached_date_map:
            return self._cached_date_map[target_date]

        # Optimize: Check exact match in index
        if target_date in day_df.index:
            res = day_df.index.get_loc(target_date)
            if isinstance(res, slice):
                return int(res.start) if res.start is not None else 0
            elif isinstance(res, (np.ndarray, list)):
                # 如果是 array, 返回第一个索引
                if len(res) > 0:
                    if hasattr(res, 'dtype') and res.dtype == bool:
                        return int(np.flatnonzero(res)[0]) if np.any(res) else -1
                    return int(res[0])
                return -1
            return int(res)
            
        # Fallback to string search
        for i, d_str in enumerate(day_df.index):
            if target_date in str(d_str):
                return i
        
        # Current day fallback
        if target_date == datetime.now().strftime("%Y-%m-%d"):
            return len(day_df) - 1
        return -1


    def _clear_platform_breakout(self):
        """清理平台突破相关的渲染项目 - [PERF] 精准隐藏版"""
        if hasattr(self, 'pbottom_curve'):
            self.pbottom_curve.hide()
        if hasattr(self, 'ptop_curve'):
            self.ptop_curve.hide()
        if hasattr(self, 'platform_fill'):
            self.platform_fill.hide()
            
        if hasattr(self, 'pbreak_items_pool'):
            last_cnt = getattr(self, '_last_pbreak_pool_count', len(self.pbreak_items_pool))
            for k in range(min(last_cnt, len(self.pbreak_items_pool))):
                self.pbreak_items_pool[k].setVisible(False)
            self._last_pbreak_pool_count = 0
            
        # 清理新增的突破价格水平线与标记
        if hasattr(self, 'pbreak_price_lines_pool'):
            last_p_cnt = getattr(self, '_last_pbreak_price_lines_count', len(self.pbreak_price_lines_pool))
            for k in range(min(last_p_cnt, len(self.pbreak_price_lines_pool))):
                self.pbreak_price_lines_pool[k].setVisible(False)
                self.pbreak_price_labels_pool[k].setVisible(False)
            self._last_pbreak_price_lines_count = 0
            
        if hasattr(self, 'ptop_price_label'):
            self.ptop_price_label.setVisible(False)
        if hasattr(self, 'pbottom_price_label'):
            self.pbottom_price_label.setVisible(False)

    def _draw_platform_breakout(self, x_axis, day_df):
        """在 K 线图上绘制基于收盘价的多维平台顶底曲线以及突破信号"""
        # 🛡️ [BUGFIX] 实盘中由于追加了实时K线行，原本的 ptop/pbottom 等列被默认填充为 0 或 NaN。
        # 故不论列是否存在，均强制对其进行实时重算，保证最新的一根实时K线得到 100% 准确的平台顶底与突破计算
        try:
            import stock_logic_utils
            dynamic_lookback = max(15, int(len(day_df) * 0.4))
            inputs = day_df[[c for c in day_df.columns
                             if c.lower() in ('high', 'low', 'close', 'vol', 'volume', 'ma5d', 'ma20d')]]
            cache_key = (_frame_signature(inputs), dynamic_lookback)

            def calculate_platform():
                calc_df = stock_logic_utils.calc_platform_breakout(day_df, lookback=dynamic_lookback)
                return tuple(calc_df[c].to_numpy(copy=True) for c in ('ptop', 'pbottom', 'pbreak', 'pdays'))

            values = self._cached_chart_value('platform', cache_key, calculate_platform)
            day_df['ptop'], day_df['pbottom'], day_df['pbreak'], day_df['pdays'] = values
        except Exception as e:
            logger.error(f"Error calculating platform breakout for visualization: {e}")
            return
                
        if 'ptop' not in day_df.columns:
            return
            
        self._clear_platform_breakout()
        
        # 🛡️ [BUGFIX] 提取并替换 0.0 与 NaN 值，前向填充以防断条
        ptop_series = pd.Series(day_df['ptop']).replace(0.0, np.nan).ffill().bfill()
        pbottom_series = pd.Series(day_df['pbottom']).replace(0.0, np.nan).ffill().bfill()
        
        ptop_vals = ptop_series.values
        pbottom_vals = pbottom_series.values
        
        ptop_pen = pg.mkPen(color=(255, 0, 255, 180), width=1.5, style=QtCore.Qt.PenStyle.DashLine)
        pbottom_pen = pg.mkPen(color=(0, 255, 255, 180), width=1.5, style=QtCore.Qt.PenStyle.DashLine)
        
        if not hasattr(self, 'ptop_curve') or self.ptop_curve not in self.kline_plot.items:
            self.ptop_curve = self._plot_chart_curve(self.kline_plot, x_axis, ptop_vals, pen=ptop_pen, connect='finite', name="Platform_Top")
        else:
            self.ptop_curve.setData(x_axis, ptop_vals)
            self.ptop_curve.setPen(ptop_pen)
            self.ptop_curve.show()
            
        if not hasattr(self, 'pbottom_curve') or self.pbottom_curve not in self.kline_plot.items:
            self.pbottom_curve = self._plot_chart_curve(self.kline_plot, x_axis, pbottom_vals, pen=pbottom_pen, connect='finite', name="Platform_Bottom")
        else:
            self.pbottom_curve.setData(x_axis, pbottom_vals)
            self.pbottom_curve.setPen(pbottom_pen)
            self.pbottom_curve.show()
            
        # 🚀 绘制半透明中枢通道
        if not hasattr(self, 'platform_fill') or self.platform_fill not in self.kline_plot.items:
            tunnel_brush = pg.mkBrush(color=(138, 43, 226, 35)) 
            self.platform_fill = pg.FillBetweenItem(self.pbottom_curve, self.ptop_curve, brush=tunnel_brush)
            self.kline_plot.addItem(self.platform_fill)
        else:
            self.platform_fill.setCurves(self.pbottom_curve, self.ptop_curve)
            self.platform_fill.show()
            
        # 初始化文字渲染池
        if not hasattr(self, 'pbreak_items_pool'):
            self.pbreak_items_pool = []
            for _ in range(80):
                text_item = pg.TextItem(anchor=(0.5, 0))
                self.kline_plot.addItem(text_item)
                text_item.setVisible(False)
                self.pbreak_items_pool.append(text_item)
                
        # 绘制 pbreak / pdays 突破日标记
        pool_idx = 0
        pool_len = len(self.pbreak_items_pool)
        
        pbreak_vals = day_df['pbreak'].values
        pdays_vals = day_df['pdays'].values
        low_vals = day_df['low'].values
        
        safe_offset = (day_df['high'].max() - day_df['low'].min()) * 0.015
        total = len(day_df)
        scan_start = max(0, total - 150)
        
        for i in range(scan_start, total):
            if pool_idx >= pool_len:
                break
                
            pbreak = pbreak_vals[i]
            pdays = pdays_vals[i]
            
            if getattr(self, 'show_pdays', True) and pbreak == 1 and not pd.isna(pdays) and pdays > 0:
                text_item = self.pbreak_items_pool[pool_idx]
                if pdays == 1:
                    text_item.setHtml('<div style="background-color:rgba(255,215,0,60); border: 1px solid #FFD700; color: #FFD700; padding: 2px;"><b>🎯突破</b></div>')
                else:
                    text_item.setHtml(f'<div style="color: #00FFFF;">T+{int(pdays)}</div>')
                    
                text_item.setFont(self.custom_font_signal)
                text_item.setPos(x_axis[i], low_vals[i] - safe_offset)
                text_item.show()
                pool_idx += 1

        self._last_pbreak_pool_count = pool_idx

        # 🚀 绘制所有突破收盘价的支撑/压力水平线以及最右侧价格标记
        self._draw_breakout_price_lines(x_axis, day_df, ptop_vals, pbottom_vals)

    def _draw_breakout_price_lines(self, x_axis, day_df, ptop_vals, pbottom_vals):
        """绘制所有突破收盘价的支撑/压力线，并在最右侧标注价格 - [PERF] 精准复用版"""
        try:
            total = len(day_df)
            if total == 0:
                return

            # 1. 初始化池子
            if not hasattr(self, 'pbreak_price_lines_pool'):
                self.pbreak_price_lines_pool = []
                self.pbreak_price_labels_pool = []
                for _ in range(50):
                    line_item = pg.PlotCurveItem()
                    self.kline_plot.addItem(line_item)
                    line_item.setVisible(False)
                    self.pbreak_price_lines_pool.append(line_item)
                    
                    label_item = pg.TextItem(anchor=(0, 0.5))
                    self.kline_plot.addItem(label_item)
                    label_item.setVisible(False)
                    self.pbreak_price_labels_pool.append(label_item)
                    
            if not hasattr(self, 'ptop_price_label'):
                self.ptop_price_label = pg.TextItem(anchor=(0, 0.5))
                self.kline_plot.addItem(self.ptop_price_label)
                self.ptop_price_label.setVisible(False)
                
            if not hasattr(self, 'pbottom_price_label'):
                self.pbottom_price_label = pg.TextItem(anchor=(0, 0.5))
                self.kline_plot.addItem(self.pbottom_price_label)
                self.pbottom_price_label.setVisible(False)

            # 2. ⚡ [PERF] 仅隐藏上次使用过的池子项，避免盲目遍历 100+ 个项目
            last_cnt = getattr(self, '_last_pbreak_price_lines_count', len(self.pbreak_price_lines_pool))
            for k in range(min(last_cnt, len(self.pbreak_price_lines_pool))):
                self.pbreak_price_lines_pool[k].setVisible(False)
                self.pbreak_price_labels_pool[k].setVisible(False)

            self.ptop_price_label.setVisible(False)
            self.pbottom_price_label.setVisible(False)

            if not getattr(self, 'show_breakout_lines', True):
                self._last_pbreak_price_lines_count = 0
                return

            # 3. 绘制 ptop/pbottom 最右侧价格标记
            if len(ptop_vals) > 0 and len(pbottom_vals) > 0:
                ptop_curr = ptop_vals[-1]
                pbottom_curr = pbottom_vals[-1]
                
                self.ptop_price_label.setHtml(f'<div style="color: #FF00FF; background-color: rgba(20, 20, 20, 230); border: 1.5px solid #FF00FF; padding: 2px 4px; font-size: 11px; font-weight: bold; border-radius: 3px;">阻力: {ptop_curr:.2f}</div>')
                self.ptop_price_label.setFont(self.custom_font_signal)
                self.ptop_price_label.setPos(total - 1, ptop_curr)
                self.ptop_price_label.setVisible(True)
                
                self.pbottom_price_label.setHtml(f'<div style="color: #00FFFF; background-color: rgba(20, 20, 20, 230); border: 1.5px solid #00FFFF; padding: 2px 4px; font-size: 11px; font-weight: bold; border-radius: 3px;">支撑: {pbottom_curr:.2f}</div>')
                self.pbottom_price_label.setFont(self.custom_font_signal)
                self.pbottom_price_label.setPos(total - 1, pbottom_curr)
                self.pbottom_price_label.setVisible(True)

            # 4. 扫描最近 150 根 K 线寻找突破日
            pbreak_vals = day_df['pbreak'].values
            pdays_vals = day_df['pdays'].values
            close_vals = day_df['close'].values
            
            scan_start = max(0, total - 150)
            line_idx = 0
            line_pen = pg.mkPen(color=(255, 215, 0, 240), width=1.5, style=QtCore.Qt.PenStyle.DashLine)
            
            for i in range(scan_start, total):
                if line_idx >= len(self.pbreak_price_lines_pool):
                    break
                    
                pbreak = pbreak_vals[i]
                pdays = pdays_vals[i]
                
                if pbreak == 1 and pdays == 1:
                    price = close_vals[i]
                    
                    line_item = self.pbreak_price_lines_pool[line_idx]
                    line_item.setData([x_axis[i], total - 1], [price, price])
                    line_item.setPen(line_pen)
                    line_item.setVisible(True)
                    
                    label_item = self.pbreak_price_labels_pool[line_idx]
                    label_item.setHtml(f'<div style="color: #FFD700; background-color: rgba(20, 20, 20, 230); border: 1.5px solid #FFD700; padding: 2px 4px; font-size: 11px; font-weight: bold; border-radius: 3px;">🎯 {price:.2f}</div>')
                    label_item.setFont(self.custom_font_signal)
                    label_item.setPos(total - 1, price)
                    label_item.setVisible(True)
                    
                    line_idx += 1
                    
            self._last_pbreak_price_lines_count = line_idx
        except Exception as e:
            logger.error(f"Error drawing breakout price lines: {e}")

    def _draw_channel_extrema_labels(self, x_axis, day_df):
        """
        绘制通达信同款自动通道极值点最低价标注 (如 8.650) 与垂直引导虚线，
        以及最高价极值标注 (如 13.670)。
        """
        try:
            n = len(day_df)
            if n < 10 or not hasattr(self, 'kline_plot') or self.kline_plot is None:
                return

            lows = day_df['low'].values
            highs = day_df['high'].values

            # 初始化对象池
            if not hasattr(self, 'extrema_low_label'):
                self.extrema_low_label = pg.TextItem(anchor=(0.5, 0))
                self.kline_plot.addItem(self.extrema_low_label)
                self.extrema_low_label.setVisible(False)

            if not hasattr(self, 'extrema_high_label'):
                self.extrema_high_label = pg.TextItem(anchor=(0.5, 1))
                self.kline_plot.addItem(self.extrema_high_label)
                self.extrema_high_label.setVisible(False)

            if not hasattr(self, 'extrema_v_line'):
                self.extrema_v_line = pg.PlotCurveItem()
                self.kline_plot.addItem(self.extrema_v_line)
                self.extrema_v_line.setVisible(False)

            # 寻找最近符合 LLV(36) 的低点和 HHV(36) 的高点
            w = 36
            llv = day_df['low'].rolling(w, min_periods=1).min().values
            hhv = day_df['high'].rolling(w, min_periods=1).max().values
            
            low_matches = np.where(lows == llv)[0]
            high_matches = np.where(highs == hhv)[0]

            if len(low_matches) > 0:
                idx_low = low_matches[-1]
                p_low = float(lows[idx_low])
                x_pos = float(x_axis[idx_low])

                # 通达信同款黄色垂直引导线
                v_pen = pg.mkPen(color=QColor(255, 215, 0, 200), width=1.5, style=QtCore.Qt.PenStyle.DashLine)
                p_min_all = float(np.min(lows))
                p_max_all = float(np.max(highs))
                self.extrema_v_line.setData([x_pos, x_pos], [p_min_all, p_max_all])
                self.extrema_v_line.setPen(v_pen)
                self.extrema_v_line.show()

                # 通达信同款最低价文本标注
                self.extrema_low_label.setHtml(
                    f'<div style="color: #00FFFF; background-color: rgba(10, 10, 10, 220); '
                    f'border: 1px solid #00FFFF; padding: 1px 4px; font-size: 11px; font-weight: bold; '
                    f'border-radius: 3px;">{p_low:.3f}</div>'
                )
                self.extrema_low_label.setPos(x_pos, p_low * 0.985)
                self.extrema_low_label.show()
            else:
                self.extrema_low_label.hide()
                self.extrema_v_line.hide()

            if len(high_matches) > 0:
                idx_high = high_matches[-1]
                p_high = float(highs[idx_high])
                x_pos_h = float(x_axis[idx_high])

                self.extrema_high_label.setHtml(
                    f'<div style="color: #FF5555; background-color: rgba(10, 10, 10, 220); '
                    f'border: 1px solid #FF5555; padding: 1px 4px; font-size: 11px; font-weight: bold; '
                    f'border-radius: 3px;">{p_high:.3f}</div>'
                )
                self.extrema_high_label.setPos(x_pos_h, p_high * 1.015)
                self.extrema_high_label.show()
            else:
                self.extrema_high_label.hide()

        except Exception as e:
            logger.error(f"[AutoChannel] 绘制极值标注失败: {e}")

    def _clear_price_gaps(self):
        """清理价格缺口 - 仅隐藏版本"""
        if hasattr(self, 'gap_items_pool'):
            for item in self.gap_items_pool:
                item.setVisible(False)


    def _draw_price_gaps(self, x_axis, day_df):
        """在 K 线图上绘制最近 5 个跳空缺口 - 带有回补计算过滤"""
        if not hasattr(self, 'gap_items_pool'):
            self.gap_items_pool = []
            for _ in range(10):
                item = pg.QtWidgets.QGraphicsRectItem()
                item.setPen(pg.mkPen(None))
                item.setBrush(pg.mkBrush(pg.mkColor(190, 190, 190, 90)))
                item.setVisible(False)
                self.kline_plot.addItem(item)
                self.gap_items_pool.append(item)
        
        self._clear_price_gaps()

        if len(day_df) < 2: return

        try:
            highs, lows = day_df['high'].values, day_df['low'].values
            total = len(day_df)
            found_gaps = []
            
            # [UPGRADE] 根据用户反馈，仅扫描最近 30 根 K 线
            scan_start = max(1, total - 30)

            for i in range(scan_start, total):
                prev_high, prev_low = highs[i-1], lows[i-1]
                curr_high, curr_low = highs[i], lows[i]
                
                # 1. 向上跳空 (Jump-Up)
                if curr_low > prev_high:
                    # 计算未回补区间：后续所有最低价的最小值作为上沿
                    sub_lows = lows[i+1:]
                    # 逻辑：如果后续有更低的价格，缺口上沿会下移；如果跌破 prev_high，缺口完全回补
                    current_unfilled_top = np.min(sub_lows) if sub_lows.size > 0 else curr_low
                    gap_bottom = prev_high
                    
                    if current_unfilled_top > gap_bottom:
                        found_gaps.append((i, gap_bottom, current_unfilled_top))
                
                # 2. 向下跳空 (Jump-Down)
                elif curr_high < prev_low:
                    # 计算未回补区间：后续所有最高价的最大值作为下沿
                    sub_highs = highs[i+1:]
                    current_unfilled_bottom = np.max(sub_highs) if sub_highs.size > 0 else curr_high
                    gap_top = prev_low

                    if gap_top > current_unfilled_bottom:
                        found_gaps.append((i, current_unfilled_bottom, gap_top))
            
            # 仅显示最近 5 个有效（未完全回补）的缺口
            targets = found_gaps[-5:]
            for i, (idx, low, high) in enumerate(targets):
                if i >= len(self.gap_items_pool): break
                x_start = x_axis[idx] - 0.4
                x_end = len(day_df) + 500 
                item = self.gap_items_pool[i]
                
                # [SELF-HEALING] 确保 Item 在绘制前处于场景中
                if item not in self.kline_plot.items:
                    self.kline_plot.addItem(item)
                
                item.setRect(x_start, low, x_end - x_start, high - low)
                item.setVisible(True)

        except Exception as e:
            logger.error(f"Draw price gaps error: {e}")


    def _install_viewbox_guard(self, plot: pg.PlotItem):
        vb = plot.getViewBox()
        
        def on_manual_range_changed(vb_self, extents):
            # [VIEW LOCK] 当用户通过鼠标/滚轮手动改变视口时，施加锁定，抵御后续的数据 tick 更新带来的强制重绘
            if not getattr(self, '_is_resetting_charts', False):
                self._manual_view_lock = True
        
        try:
            # 断开旧的强制干预机制，因为它会不断强制恢复 Y 轴 AutoRange（与用户意图冲突）
            # 新增手动缩放监听，一旦用户缩放，就阻止实时数据刷新的 ViewBox 强制跳转
            vb.sigRangeChangedManually.connect(on_manual_range_changed)
        except Exception as e:
            logger.debug(f"[_install_viewbox_guard] Hook setup failed: {e}")

    def _check_market_gaps(self):
        """
        全市场跳空缺口探测 (向量化优化)
        """
        try:
            if not hasattr(self, 'df_all') or self.df_all.empty:
                return
            # 仅检查当天产生缺口的股票
            # 需要遍历 df_all 中的股票，但在主线程全量遍历太慢
            # 策略：
            # 1. 仅对 "关注" 或 "持仓" 列表里的？不行，用户要求自动加入热点
            # 2. 既然是增量检测，能否只检测最近更新的？
            #    Monitor 传来的 df_all 通常是全量的。
            # 3. 简化方案：遍历 df_all，但只对前 N 个活跃股？或者只对涨跌幅较大的？
            #    跳空通常伴随较大幅度。
            #    或者：直接 iterate all，只要逻辑够快。
            
            # --- 阶段 1: 向量化筛选 ---
            df = self.df_all.copy()
            if not all(col in df.columns for col in ['low', 'high', 'pre_close']):
                return

            # 疑似跳空高开 (启动动能)
            mask_up = (df['low'] > df['pre_close'] * 1.005) & (df['pct_chg'] > 0)
            # 疑似跳空低开 (卖出动能/风险)
            mask_down = (df['high'] < df['pre_close'] * 0.995) & (df['pct_chg'] < 0)

            up_candidates = df[mask_up]
            down_candidates = df[mask_down]

            if up_candidates.empty and down_candidates.empty:
                return

            # --- 阶段 2: 逻辑处理与自动跟进 ---
            hub = get_trading_hub()
            sig_queue = SignalMessageQueue()
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            date_today = datetime.now().strftime("%Y-%m-%d")

            # 处理高开 (启动动能)
            for code, row in up_candidates.iterrows():
                code_str = str(code).zfill(6)
                name = str(row.get('name', ''))
                price = float(row.get('price', 0))
                
                # 1. 加入热点面板 (缺口跟踪组)
                if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
                    self.hotlist_panel.add_stock(code_str, name, price, signal_type="跳空高开", group="缺口跟踪")
                
                # 2. 自动加入跟单队列 (Follow Queue)
                follow_sig = TrackedSignal(
                    code=code_str,
                    name=name,
                    signal_type="跳空启动",
                    detected_date=date_today,
                    detected_price=price,
                    entry_strategy="竞价买入",
                    priority=9,
                    source="GAP_SCAN",
                    notes=f"向量化扫描: 跳空启动 Low:{row['low']} > Pre:{row['pre_close']}"
                )
                hub.add_to_follow_queue(follow_sig)

                # 3. 推送高优先级报警消息
                msg = SignalMessage(
                    priority=20, 
                    timestamp=timestamp,
                    code=code_str,
                    name=name,
                    signal_type="向上跳空",
                    source="LiveStrategy",
                    reason=f"启动动能强劲 (涨幅:{row['pct_chg']:.1f}%)",
                    score=90
                )
                sig_queue.push(msg)

            # 处理低开 (风险/卖出动能)
            for code, row in down_candidates.iterrows():
                code_str = str(code).zfill(6)
                name = str(row.get('name', ''))
                price = float(row.get('price', 0))

                # 1. 推送卖出动能报警
                msg = SignalMessage(
                    priority=15, 
                    timestamp=timestamp,
                    code=code_str,
                    name=name,
                    signal_type="向下跳空",
                    source="LiveStrategy",
                    reason=f"卖出动能! 向下跳空风险 (跌幅:{row['pct_chg']:.1f}%)",
                    score=95
                )
                sig_queue.push(msg)

            self._update_signal_badge()

        except Exception as e:
            logger.error(f"[_check_market_gaps] Error: {e}")

    def _plot_chart_curve(self, plot, *args, **kwargs):
        curve = _ChartCurve(*args, **kwargs)
        plot.addItem(curve)
        # PlotItem.addItem applies its menu defaults, so enable these afterwards.
        # Explicit finite connections contain intentional gaps; keep their points.
        curve.setDownsampling(auto=kwargs.get('connect') != 'finite', method='peak')
        curve.setClipToView(True)
        return curve

    def _cached_chart_value(self, name, key, calculate):
        cached = self._chart_value_cache.get(name)
        if cached is None or cached[0] != key:
            cached = (key, calculate())
            self._chart_value_cache[name] = cached
        return cached[1]

    def _clear_tick_data(self, title='No Tick Data'):
        self.tick_prices = np.array([])
        self.tick_avg_prices = np.array([])
        self.tick_times = []
        self.tick_high_max = self.tick_low_min = self.current_pre_close = 0
        for attr in ('tick_curve', 'avg_curve', 'vwap_press_curve'):
            if hasattr(self, attr): getattr(self, attr).clear()
        for attr in ('pre_close_line', 'ppre_avg_line'):
            if hasattr(self, attr): getattr(self, attr).hide()
        if hasattr(self, 'tick_axis'):
            self.tick_axis.updateTimes([])
            self.tick_axis.setTicks([[], []])
        self.signal_overlay.clear(target='tick')
        self._hide_tick_crosshair()
        self.tick_plot.setTitle(title)

    def _flush_chart_render(self):
        request = self._pending_chart_render
        self._pending_chart_render = None
        if request is None or self._closing:
            return
        key, day_df, tick_df = request
        if key != (self.current_code, self.resample, self._render_seq):
            return
        self.render_charts(key[0], day_df, tick_df)

    def _request_sbc_analysis(self, code, day_df, tick_df):
        key = (code, self.resample, self._render_seq,
               _frame_signature(day_df), _frame_signature(tick_df))
        cached = self._sbc_cache.get(code)
        if cached is not None and cached[0] == key:
            self._sbc_pending_request = None
            return cached[1]
        if key == self._sbc_inflight_key:
            self._sbc_pending_request = None
        elif self._sbc_pending_request is None or self._sbc_pending_request[0] != key:
            request = (key, code, day_df.copy(), tick_df.copy())
            if self._sbc_future is None:
                self._submit_sbc_analysis(request)
            else:
                self._sbc_pending_request = request
        return cached[1] if cached is not None and cached[0][:3] == key[:3] else []

    def _submit_sbc_analysis(self, request):
        key, code, day_df, tick_df = request
        if self._closing:
            return
        try:
            future = self.executor.submit(sbc_core.run_sbc_analysis_core, code, day_df, tick_df,
                                          verbose=self.verbose_log_enabled)
        except Exception as exc:
            logger.warning(f"[SBC] Background submission failed: {exc}")
            return
        self._sbc_future = future
        self._sbc_inflight_key = key
        window_ref = weakref.ref(self)

        def deliver(result):
            try:
                payload = {'key': key, 'signals': result.result().get('signals', []), 'error': None}
            except Exception as exc:
                payload = {'key': key, 'signals': [], 'error': f'{type(exc).__name__}: {exc}'}
            window = window_ref()
            if window is not None:
                try:
                    window._chart_analysis_ready.emit(payload)
                except RuntimeError:
                    pass  # Qt 窗口已销毁；回调不操作任何 QWidget。

        future.add_done_callback(deliver)

    def _on_chart_analysis_ready(self, payload):
        if self._closing or payload['key'] != self._sbc_inflight_key:
            return
        self._sbc_future = None
        self._sbc_inflight_key = None
        key = payload['key']
        is_current = key[:3] == (self.current_code, self.resample, self._render_seq)
        if payload['error']:
            logger.warning(f"[SBC] Background analysis failed: {payload['error']}")
        elif is_current:
            self._sbc_cache[key[0]] = (key, payload['signals'])
            while len(self._sbc_cache) > 16:
                self._sbc_cache.pop(next(iter(self._sbc_cache)))
        pending = self._sbc_pending_request
        self._sbc_pending_request = None
        if pending is not None and pending[0][:3] == (self.current_code, self.resample, self._render_seq):
            self._submit_sbc_analysis(pending)
        elif is_current and not payload['error'] and not self.day_df.empty:
            self.render_charts(self.current_code, self.day_df, self.tick_df)

    def render_charts(self, code, day_df, tick_df, force=False):
        if self._closing:
            return
        key = (code, self.resample, self._render_seq)
        now = time.monotonic()
        remaining = 0.150 - (now - getattr(self, '_last_render_time', 0))
        if not force and remaining > 0 and getattr(self, '_last_render_key', None) == key:
            self._pending_chart_render = (key, day_df, tick_df)
            if not self._chart_render_timer.isActive():
                self._chart_render_timer.start(max(1, int(remaining * 1000) + 1))
            return
        self._chart_render_timer.stop()
        self._pending_chart_render = None
        self._last_render_time = now
        self._last_render_key = key
        # 🚀 [ATOMIC] 开启原子渲染模式，采用嵌套感应锁定
        was_enabled = self.updatesEnabled()
        if was_enabled: self.setUpdatesEnabled(False)
        try:
            self._render_charts_impl(code, day_df, tick_df, force)
        finally:
            if was_enabled:
                self.setUpdatesEnabled(True)
                
        # [NEW] 当回测选中后，k线视图自动执行历史回测
        if getattr(self, 'auto_run_backtest', False) and code:
            # 提取当前的 resample 周期，多重防线兜底
            resample = "d"
            if hasattr(self, 'resample') and self.resample:
                resample = self.resample
            elif hasattr(self, '_resample') and self._resample:
                resample = self._resample
            else:
                try:
                    import cct
                    resample = cct.GlobalValues().getkey("resample") or "d"
                except:
                    pass
            
            current_key = (code, resample)
            if not hasattr(self, '_last_backtest_auto_key') or self._last_backtest_auto_key != current_key:
                self._last_backtest_auto_key = current_key
                QtCore.QTimer.singleShot(200, lambda: self._on_shortcut_reentry_backtest(show_report=False))

    def _render_charts_impl(self, code, day_df, tick_df, force=False):
        # 🚀 [ATOMIC RENDER] 锁定 UI 更新，确保 K线->均线->信号 一体化计算与呈现
        was_enabled = self.updatesEnabled()
        if was_enabled: self.setUpdatesEnabled(False)
        try:
            self._render_charts_logic(code, day_df, tick_df, force)
        finally:
            if was_enabled:
                self.setUpdatesEnabled(True)

    def _render_charts_logic(self, code, day_df, tick_df, force=False):
        """
        渲染完整图表；入口统一合并刷新请求，图元与计算结果按输入复用。
        """
        # ⚡ [NEW] 渲染任务保护序列号 (Sequence Protection)
        current_seq = self._render_seq

        now = time.time()
        # ⚡ [PERF] 缓存容量管理：防止长时间运行内存泄露
        if len(self._sbc_cache) > 100:
            self._sbc_cache.clear()
            self._strategy_cache.clear()

        # print(f'self.right_splitter.count():{self.right_splitter.count()}\n')
        
        if day_df.empty:
            # [FIX] 只有当 code 发生变化且数据为空时才彻底清理。
            if self.current_day_df_code != code:
                self.kline_plot.setTitle(f"{code} - No Data")
                self.tick_plot.setTitle("No Tick Data")
                self.kline_plot.clear()
            self.tick_plot.clear()
            if hasattr(self, 'volume_plot'):
                self.volume_plot.clear()
            return

        # ⚡ [CRITICAL] 提前数据标准化与排序，确保后续所有逻辑基于一致的坐标系
        day_df = _prepare_chart_dataframe(day_df, normalize=(self.resample == 'd'))
        if day_df.empty:
            return

        # ----------------- 0. 数据同步与视角处理 (🛡️ 提前至渲染前，解决重置擦除问题) -----------------
        is_resetting = getattr(self, '_is_resetting_charts', False)
        is_new_stock = getattr(self, '_chart_stock_code', None) != code
        
        # 同步归一化后的数据
        self.day_df = day_df
        # 🚀 [IPC/FIXED] 强制构建当前股票的最权威日期索引映射，彻底根治无历史信号股票的联动缺失 Bug
        dates = day_df.index
        if not dates.equals(getattr(self, '_date_map_index', None)):
            self._cached_date_map = {_to_date_str_safe(d): i for i, d in enumerate(dates)}
            self._date_map_index = dates.copy()
        self._last_rendered_code = code
        self._chart_stock_code = code
        self.tick_df = tick_df
        if is_new_stock:
            self.last_shadow_decision = None
            self._last_crosshair_idx = -1
            self._last_legend_idx = None
            self._last_tick_crosshair_idx = -1
            # ⚡ [PERF] 切股清理缓存，防 24x7 挂机内存膨胀
            if hasattr(self, '_db_query_cache'):
                self._db_query_cache.clear()
            if hasattr(self, '_platform_breakout_cache'):
                self._platform_breakout_cache.clear()
            if hasattr(self, '_archived_strat_cache'):
                self._archived_strat_cache.clear()
            self._fib_last_range = None
            if tick_df is None or tick_df.empty:
                self._clear_tick_data()

        # [UPGRADE] 精细化视口重置与恢复 (右侧对齐优先)
        last_resample = getattr(self, "_last_resample", None)
        is_resample_change = last_resample != self.resample
        if is_resample_change:
            self._last_resample = self.resample
            logger.debug(f"[VIEW] Resample changed detected: {last_resample} -> {self.resample}")

        # 辅助状态判定
        has_captured_state = hasattr(self, '_prev_dist_left') and getattr(self, '_prev_y_zoom', None) is not None
        was_full_view = getattr(self, '_prev_is_full_view', False)

        # 只有在非递归渲染时才执行 Reset 逻辑
        if not is_resetting:
            # ⭐ [FIX] 如果前序个股长度太短，切换到正常个股时，强制执行重置视图 (防止视口错位)
            prev_too_short = getattr(self, '_prev_kline_too_short', False)
            if prev_too_short and len(day_df) >= 35:
                self._prev_kline_too_short = False # 清除标记防止重复触发
                logger.info(f"[VIEW] Prev stock was too short, forcing reset view for normal stock.")
                self._is_painting = True
                try:
                    self._reset_kline_view(df=day_df, force=False)
                finally:
                    self._is_painting = False
            elif is_new_stock or is_resample_change or has_captured_state:
                vb = self.kline_plot.getViewBox()
                new_total = len(day_df)

                # 判定：是否应该应用记忆状态 (切换股票或周期时通常强制重置)
                is_prev_short = getattr(self, '_prev_is_very_short', False) or getattr(self, '_prev_total_bars', 100) < 35 or prev_too_short
                is_new_short = new_total < 35

                # ⭐ 如果开启了 _force_keep_view_state 强力强制保持视角，我们直接跳过所有重置判定条件
                if getattr(self, '_force_keep_view_state', False):
                    should_apply_memory = True
                else:
                    should_apply_memory = has_captured_state and not was_full_view and not is_resample_change and not is_new_stock and not is_prev_short and not is_new_short

                if should_apply_memory and not getattr(self, '_force_keep_view_state', False):
                    prev_width = self._prev_dist_left - self._prev_dist_right
                    if new_total < prev_width:
                        should_apply_memory = False
                        logger.debug(f"[VIEW] New data ({new_total}) cannot accommodate memorized width ({prev_width}), forcing reset.")

                if not should_apply_memory:
                    # ⭐ [FIX] 新股切换时强制执行物理重置，且不执行 return！
                    # 保证后续绘图逻辑（均线、九转等）能完整跑完流程，且此时坐标系已由 _reset_kline_view 设置就位
                    self._is_painting = True # 标记防止重置函数内再次触发递归
                    try:
                        # 🚀 [PERF] 此处不再强制 destructive reset，仅对齐视口
                        self._reset_kline_view(df=day_df, force=False)
                    finally:
                        self._is_painting = False
                    # 👈 注意：此处不再 return，流程继续走完
                else:
                    # 处于“记忆”状态：以右侧为基准还原视口
                    # ⭐ [NEW] 如果是强行保持当前视口，我们优先采用 100% 绝对视口还原，防止任何坐标系抖动
                    if getattr(self, '_force_keep_view_state', False) and hasattr(self, '_prev_absolute_x') and hasattr(self, '_prev_absolute_y'):
                        vb.setRange(xRange=self._prev_absolute_x, padding=0)
                        vb.setRange(yRange=self._prev_absolute_y, padding=0)
                    else:
                        is_at_end = getattr(self, '_prev_dist_right', 0) <= 2
                        
                        if is_at_end:
                             current_margin = 2 # 与 _reset_kline_view 保持一致
                             target_right = new_total + current_margin
                             prev_width = self._prev_dist_left - self._prev_dist_right
                             target_left = target_right - prev_width
                        else:
                             target_left = max(-1, new_total - self._prev_dist_left)
                             target_right = new_total - self._prev_dist_right

                        # 设置 X 轴范围
                        vb.setRange(xRange=(target_left, target_right), padding=0)

                        # 适配 Y 轴
                        visible_new = day_df.iloc[int(max(0, target_left)):int(min(new_total, target_right+1))]
                        if not visible_new.empty:
                            new_h, new_l = visible_new['high'].max(), visible_new['low'].min()
                            if is_new_stock:
                                y_margin = (new_h - new_l) * 0.05 if new_h > new_l else 1.0
                                vb.setRange(yRange=(new_l - y_margin, new_h + y_margin), padding=0)
                            else:
                                new_rng = new_h - new_l if new_h > new_l else 1.0
                                p_zoom, p_center_rel = float(self._prev_y_zoom), float(self._prev_y_center_rel)
                                target_h = new_rng * p_zoom
                                target_y_center = new_l + (new_rng * p_center_rel)
                                vb.setRange(yRange=(target_y_center - target_h/2, target_y_center + target_h/2), padding=0)

                # 统一清理临时的捕获状态
                for attr in ['_prev_dist_left', '_prev_dist_right', '_prev_y_zoom', '_prev_y_center_rel', '_prev_is_full_view', '_prev_absolute_x', '_prev_absolute_y']:
                    if hasattr(self, attr): delattr(self, attr)

                # 保持自适应开启
                vb.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)
                vb.setAutoVisible(y=True)
            # ----------------- 5.1 数据自适应安全检查 (FIX) -----------------
            # [UPGRADE] 智能判定：仅当用户处于“观测最新行情”状态时，且不在切股冷却期，才在价格出圈时自动纠偏
            current_time = time.time()
            is_cooling_down = (current_time - getattr(self, '_last_stock_switch_time', 0)) < 1.0

            # [VIEW LOCK] 如果处于用户手动缩放锁定期，则不再执行自适应纠偏，直到主动 reset
            is_user_locked = getattr(self, '_manual_view_lock', False)

            if not (is_new_stock or is_resample_change or has_captured_state or is_cooling_down or is_user_locked):
                 if not day_df.empty:
                     last_c = day_df['close'].iloc[-1]
                     total_bars = len(day_df)
                     vb = self.kline_plot.getViewBox()
                     view_range = vb.viewRange() # [[x_min, x_max], [y_min, y_max]]
                     
                     if len(view_range) > 1:
                         x_min, x_max = view_range[0]
                         y_min, y_max = view_range[1]
                         height = y_max - y_min
                         
                         # 判定是否正在看历史：如果视口右边距距离最新 K 线超过 15 根，判定为“查看历史”
                         is_looking_history = x_max < (total_bars - 15)
                         
                         # 如果不是在看历史，且价格出圈了，才执行自适应
                         if not is_looking_history:
                             if height <= 0 or last_c < (y_min - height*0.2) or last_c > (y_max + height*0.2):
                                 logger.info(f"[AutoRange] Price {last_c:.2f} out of view, forcing Y-AutoRange/Reset")
                                 vb.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)
                                 vb.setAutoVisible(y=True)
                                 # 极端出圈（比如突然跳空翻倍）则彻底重置，小幅出圈则 autoRange 即可
                                 if height > 0 and (last_c > y_max + height*2 or last_c < y_min - height*2):
                                     logger.warning(f"[AutoRange] Extreme price gap, forcing full reset")
                                     self._reset_kline_view(df=day_df)
                                 else:
                                     vb.autoRange()

        # --- 标题 (含监理看板) ---
        self._update_plot_title(code, day_df, tick_df)

        # --- 主题颜色 ---
        if self.qt_theme == 'dark':
            # ma_colors = {'ma5':'b','ma10':'orange','ma20':QColor(255,255,0),'ma60':QColor(0, 180, 255)}
            ma_colors = {
                   'ma5': QColor(0, 255, 0),          # ✅ 亮绿色（改这里）
                   'ma10': QColor(255, 165, 0),        # orange
                   'ma20': QColor(255, 255, 0),        # yellow
                   'ma60': QColor(0, 180, 255)         # cyan-blue
               }
            # bollinger_colors = {'upper':QColor(139,0,0),'lower':QColor(0,128,0)}
            bollinger_colors = {
                    'upper': QColor(220, 20, 60),       # Crimson Red（比 139,0,0 更清晰）
                    'lower': QColor(0, 200, 120)        # 明亮绿
               }

            vol_ma_color = QColor(255,255,0)
            tick_curve_color = 'w'
            tick_avg_color = QColor(255,255,0)
            # pre_close_color = '#FF0000' # Bright Red for Yesterday's Close
            pre_close_color = '#FF4040'             # 柔亮红（不刺眼）
        else:
            ma_colors = {
                'ma5': QColor(0, 200, 0),            # ✅ 亮绿但不刺眼
                'ma10': QColor(255, 140, 0),          # Dark Orange
                'ma20': QColor(255, 165, 0),          # Orange
                'ma60': QColor(0, 120, 255)           # 深蓝
            }

            bollinger_colors = {
                'upper': QColor(200, 0, 0),
                'lower': QColor(0, 150, 0)
            }

            vol_ma_color = QColor(255, 140, 0)
            tick_curve_color = 'k'
            tick_avg_color = QColor(255, 140, 0)
            pre_close_color = '#FF0000'

        pre_close_color = '#FF0000'
        
        # 调试输出仅在 DEBUG 开启时构造，避免每轮格式化 DataFrame。
        try:
            if not day_df.empty:
                cols_to_check = [c for c in ['open', 'close', 'high', 'low'] if c in day_df.columns]
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug("[RT] day_df OHLC tail:\n%s", day_df[cols_to_check].tail(2))
                if day_df[cols_to_check].isnull().values.any():
                    logger.warning(f"[RT] day_df contains NaNs:\n{day_df[cols_to_check].isnull().sum()}")
        except Exception as e:
            logger.error(f"[RT] Error inspecting day_df: {e}")
        # day_df.index = day_df.index.normalize()   # 去掉时间
        dates = day_df.index
        x_axis = np.arange(len(day_df))

        # ----------------- 设置底部轴 -----------------
        if not hasattr(self, 'date_axis'):
            self.date_axis = DateAxis(day_df.index, orientation='bottom')
            self.kline_plot.setAxisItems({'bottom': self.date_axis})
        else:
            self.date_axis.updateDates(day_df.index)

        # --- Candlestick ---
        ohlc_data = np.column_stack((
            x_axis,
            day_df['open'].values,
            day_df['close'].values,
            day_df['low'].values,
            day_df['high'].values
        ))

        if not hasattr(self, 'candle_item') or self.candle_item not in self.kline_plot.items:
            self.candle_item = CandlestickItem(theme=self.qt_theme)
            self.kline_plot.addItem(self.candle_item)
        else:
            self.candle_item.setTheme(self.qt_theme)

        # --- MA5 / MA10 / MA20 / MA60 ---
        price_df = day_df[['open', 'close', 'low', 'high']]
        price_key = _frame_signature(price_df)

        def calculate_ma():
            close = day_df['close']
            return (close.rolling(5).mean().values, close.rolling(10).mean().values,
                    tdd.ema_tdx_numpy(close, timeperiod=20), tdd.ema_tdx_numpy(close, timeperiod=60),
                    close.rolling(20).std().values)

        ma5, ma10, ma20, ma60, std20 = self._cached_chart_value('ma', price_key, calculate_ma)
        
        # 保存指标到 day_df 以便十字光标获取 (跟通达信一致)
        day_df['ma5'] = ma5
        day_df['ma10'] = ma10
        day_df['ma20'] = ma20
        day_df['ma60'] = ma60
        # MA60 颜色：亮蓝色（深浅主题都清晰）
        # ma60_color = QColor(0, 180, 255)

        ma_defs = [
            ('ma5_curve',  ma5,  ma_colors['ma5'],  QtCore.Qt.PenStyle.SolidLine),
            ('ma10_curve', ma10, ma_colors['ma10'], QtCore.Qt.PenStyle.SolidLine),
            ('ma20_curve', ma20, ma_colors['ma20'], QtCore.Qt.PenStyle.SolidLine),
            ('ma60_curve', ma60, ma_colors['ma60'], QtCore.Qt.PenStyle.DashLine),
        ]

        for attr, series, color, style in ma_defs:
            pen = pg.mkPen(color, width=1, style=style)

            if not hasattr(self, attr) or getattr(self, attr) not in self.kline_plot.items:
                setattr(self, attr, self._plot_chart_curve(self.kline_plot, x_axis, series, pen=pen))
            else:
                curve = getattr(self, attr)
                curve.setData(x_axis, series)
                curve.setPen(pen)

        # --- Trend-Colored EMA20 (A:EMA(C,20) COLORGREEN,LINETHICK3; ...) ---
        try:
            # Ensure pure numpy arrays for safe computation and rolling
            # close_arr = np.asarray(day_df['close'].values, dtype=np.float64)
            # ema20_trend = np.asarray(tdd.ema_tdx_numpy(close_arr, timeperiod=20), dtype=np.float64)
            ema20_trend = ma20

            # B:=A<REF(A,1); IF(B-1,A,DRAWNULL) COLORYELLOW,LINETHICK3;
            # 解释：下跌为绿色，上涨(或持平)为黄色
            ema20_prev = np.roll(ema20_trend, 1)
            if len(ema20_prev) > 0:
                ema20_prev[0] = ema20_trend[0]
            # B 是 A < REF(A, 1) (即正在下跌)
            # 所以上涨时绘制黄色 overlay
            is_up = ema20_trend >= ema20_prev

            # 为了保证线段连续性，在上涨的第一根点，需要向前连接一个点。
            is_up_shifted = np.roll(is_up, -1)
            if len(is_up_shifted) > 0:
                is_up_shifted[-1] = False  # 最后一根点不需要位移
            is_up_inc = is_up | is_up_shifted

            ema20_up = np.where(is_up_inc, ema20_trend, np.nan)

            green_pen_w3 = pg.mkPen(QColor(0, 255, 0), width=3)
            yellow_pen_w3 = pg.mkPen(QColor(255, 255, 0), width=3)

            # 1. Base Green Line
            if not hasattr(self, 'ema20_trend_curve') or self.ema20_trend_curve not in self.kline_plot.items:
                self.ema20_trend_curve = self._plot_chart_curve(self.kline_plot, x_axis, ema20_trend, pen=green_pen_w3, name="EMA20_Trend")
            else:
                self.ema20_trend_curve.setData(x_axis, ema20_trend)
                self.ema20_trend_curve.setPen(green_pen_w3)

            # 2. Yellow Overlay (Up-trend)
            # 使用 connect='finite' 自动处理 NaN
            if not hasattr(self, 'ema20_up_curve') or self.ema20_up_curve not in self.kline_plot.items:
                self.ema20_up_curve = self._plot_chart_curve(self.kline_plot, x_axis, ema20_up, pen=yellow_pen_w3, connect='finite', name="EMA20_Up")
            else:
                self.ema20_up_curve.setData(x_axis, ema20_up)
                self.ema20_up_curve.setPen(yellow_pen_w3)
        except Exception as e:
            logger.error(f"[EMA20_Trend] 绘制失败，跳过: {e}")



        # --- Bollinger ---
        upper_band = ma20 + 2*std20
        lower_band = ma20 - 2*std20
        
        # 保存布林带指标到 day_df 以便十字光标获取 (跟通达信一致)
        day_df['boll_upper'] = upper_band
        day_df['boll_lower'] = lower_band

        for attr, series, color in [('upper_curve', upper_band, bollinger_colors['upper']),
                                    ('lower_curve', lower_band, bollinger_colors['lower'])]:
            if not hasattr(self, attr) or getattr(self, attr) not in self.kline_plot.items:
                setattr(self, attr, self._plot_chart_curve(self.kline_plot, x_axis, series, pen=pg.mkPen(color, width=2)))
            else:
                getattr(self, attr).setData(x_axis, series)
                getattr(self, attr).setPen(pg.mkPen(color, width=2))

        # --- Upgraded Tdx Indicators (九转, 买卖, 翻转线, K线染色) ---
        custom_colors = None
        if getattr(self, 'show_td_sequential', True):
            try:
                # 1. 计算核心指标
                df_custom = self._cached_chart_value('tdx', price_key, lambda: calc_tdx_indicators(price_df))
                
                if df_custom.empty:
                    logger.warning(f"[INDICATOR] calc_tdx_indicators returned empty for {code}")
                    return
                
                # 2. K 线染色 (VAR1:Red, VARD:Silver, 主力买:Yellow, 主力卖:Magenta)
                is_red = df_custom['is_red_hold'].values
                is_cyan = df_custom['is_cyan_watch'].values
                main_buy = df_custom['main_buy'].values
                main_sell = df_custom['main_sell'].values
                
                # 获取价格数据用于判定阴阳线
                open_vals = day_df['open'].values
                close_vals = day_df['close'].values

                custom_colors = np.select(
                    [main_buy, main_sell, is_red & (close_vals >= open_vals), is_cyan & ~is_red],
                    ['#00FFFF', '#FF00FF', '#FF0000', '#C0C0C0'], default=None).tolist()
                
                # 3. 绘制翻转线 (Reversal Line)
                rev_data = df_custom['reversal_line'].values
                if not hasattr(self, 'reversal_line_curve') or self.reversal_line_curve not in self.kline_plot.items:
                    self.reversal_line_curve = self._plot_chart_curve(
                        self.kline_plot, x_axis, rev_data, pen=pg.mkPen(QColor(255, 255, 0), width=1.5),
                        connect='finite', name="Reversal Line")
                else:
                    self.reversal_line_curve.setData(x_axis, rev_data)
                self.reversal_line_curve.show()
                # 保存翻转线指标到 day_df
                day_df['reversal_line'] = rev_data
                
                # 4. 绘制标签 (九转序列 1-9, 主力买卖文字)
                # 使用专门的对象池 custom_indicator_pool
                # ⚡ [PERF] 仅隐藏上次实际使用过的池子项，避免盲目遍历 500 个项目
                pool = self.custom_indicator_pool
                scene_items = set(self.kline_plot.items)
                last_cnt = getattr(self, '_last_custom_indicator_count', len(pool))
                for k in range(min(last_cnt, len(pool))):
                    t = pool[k]
                    if t not in scene_items:
                        self.kline_plot.addItem(t)
                    t.hide()
                
                pool_idx = 0
                N_view = 500 # ⚡ [FIX] 由 120 扩容至 500，确保全览模式下九转不消失
                start_i = max(0, len(df_custom) - N_view)
                
                highs = day_df['high'].values
                lows = day_df['low'].values
                
                up_labels = df_custom['td_up_label'].values
                up_9 = df_custom['td_up_9'].values
                dn_labels = df_custom['td_dn_label'].values
                dn_9 = df_custom['td_dn_9'].values
                
                for i in range(start_i, len(df_custom)):
                    if pool_idx >= len(pool): break
                    
                    # --- 九转标签 (1-9) ---
                    # 放在 H * 1.05 或 L * 0.95 以免与买卖点重叠
                    if up_labels[i] > 0:
                        t = pool[pool_idx]
                        t.setText(str(int(up_labels[i])))
                        t.setColor(QColor(0, 255, 0) if up_9[i] else QColor(255, 255, 0))
                        t.setFont(self.custom_font_9 if up_9[i] else self.custom_font_signal)
                        t.setPos(x_axis[i], highs[i] * 1.05)
                        t.show()
                        pool_idx += 1
                    elif dn_labels[i] > 0:
                        t = pool[pool_idx]
                        t.setText(str(int(dn_labels[i])))
                        t.setColor(QColor(255, 255, 0) if dn_9[i] else QColor(0, 255, 0))
                        t.setFont(self.custom_font_9 if dn_9[i] else self.custom_font_signal)
                        t.setPos(x_axis[i], lows[i] * 0.95)
                        t.show()
                        pool_idx += 1
                    
                    if pool_idx >= len(pool): break
                    
                    # --- 主力买卖文字 (带斜向箭头) ---
                    # 靠近 K 线: 买 L * 0.985, 卖 H * 1.015
                    if main_buy[i]:
                        t = pool[pool_idx]
                        t.setText('↗主买') # 使用斜向上箭头
                        t.setColor(QColor(0, 255, 255)) # Cyan
                        t.setFont(self.custom_font_signal)
                        t.setPos(x_axis[i], lows[i] * 0.95) # 稍微再下移一点
                        t.show()
                        pool_idx += 1
                    elif main_sell[i]:
                        t = pool[pool_idx]
                        t.setText('主卖↘') # 使用斜向下箭头
                        t.setColor(QColor(255, 0, 255)) # Magenta
                        t.setFont(self.custom_font_signal)
                        t.setPos(x_axis[i], highs[i] * 1.015) # 稍微再上移一点
                        t.show()
                        pool_idx += 1
                
                self._last_custom_indicator_count = pool_idx

            except Exception as e:
                logger.error(f"Upgraded Tdx Indicators display error: {e}")
                # logger.debug(traceback.format_exc())
        else:
            # --- [BUGFIX] 当九转开关关闭时，执行彻底清理 ---
            # 1. 隐藏池中所有 TextItem
            if hasattr(self, 'custom_indicator_pool'):
                last_cnt = getattr(self, '_last_custom_indicator_count', len(self.custom_indicator_pool))
                for k in range(min(last_cnt, len(self.custom_indicator_pool))):
                    self.custom_indicator_pool[k].hide()
                self._last_custom_indicator_count = 0
            
            # 2. 隐藏翻转线
            if hasattr(self, 'reversal_line_curve'):
                self.reversal_line_curve.hide()
            
        # 每轮仅提交一次最终 OHLC/颜色，避免默认色与指标色重复生成。
        self.candle_item.setData(ohlc_data, colors=custom_colors)

        # [NEW] 绘制跳空缺口 (最近 5 个)
        self._draw_price_gaps(x_axis, day_df)

        # ⚡ [NEW] 绘制平台突破的顶底和天数 (Platform Breakout)
        self._draw_platform_breakout(x_axis, day_df)

        # --- ⚡ [NEW] 自动画通道绘制 ---
        if getattr(self, 'show_auto_channel', True):
            try:
                mid_data, up_data, dn_data, chan_k, idx_far = self._cached_chart_value(
                    'channel', price_key, lambda: calc_auto_channel(day_df))
                
                # 写入 day_df 以便十字光标获取值 (跟通达信一致)
                day_df['chan_mid'] = mid_data
                day_df['chan_up'] = up_data
                day_df['chan_dn'] = dn_data
                
                # 计算最高与最低限制
                n = len(day_df)
                highs = day_df['high'].values
                lows = day_df['low'].values
                limit_high = np.max(highs[-100:]) * 1.10 if n >= 100 else np.max(highs) * 1.10
                limit_low = np.min(lows[-100:]) * 0.90 if n >= 100 else np.min(lows) * 0.90
                
                # 计算多条独立的 KX 趋势线
                kx_lines_data = self._cached_chart_value(
                    'kx', (price_key, float(limit_low), float(limit_high), idx_far),
                    lambda: calc_kx_trend_lines_list(day_df, limit_low, limit_high, idx_far))
                
                # 回填 day_df 叠加缓存以便十字光标能读取数值
                kx_combined = np.full(n, np.nan)
                for item in kx_lines_data:
                    x_idx = item['x']
                    y_val = item['y']
                    kx_combined[x_idx] = y_val
                day_df['chan_kx'] = kx_combined
                
                # 确定画线颜色和宽度
                is_dark = self.qt_theme == 'dark'
                # 中轨线：通达信风格暗白/虚线，避免与 KX 上涨支撑线混淆
                mid_color = QColor(160, 160, 160, 180) if is_dark else QColor(100, 100, 100, 180)
                
                # 默认颜色
                up_color = QColor(200, 200, 200) if is_dark else QColor(100, 100, 100)
                dn_color = QColor(200, 200, 200) if is_dark else QColor(100, 100, 100)
                
                if chan_k > 0:
                    # 上升通道：下轨用明橙（买），上轨用亮青（压力）
                    dn_color = QColor(255, 150, 0) if is_dark else QColor(210, 80, 0)
                    up_color = QColor(0, 210, 255) if is_dark else QColor(0, 110, 220)
                elif chan_k < 0:
                    # 下降通道：上轨用明橙（压力），下轨用亮青
                    up_color = QColor(255, 150, 0) if is_dark else QColor(210, 80, 0)
                    dn_color = QColor(0, 210, 255) if is_dark else QColor(0, 110, 220)
                    
                mid_pen = pg.mkPen(mid_color, width=1.5, style=QtCore.Qt.PenStyle.DashLine)
                up_pen = pg.mkPen(up_color, width=2)
                dn_pen = pg.mkPen(dn_color, width=2)
                
                # KX 上涨支撑线画笔：通达信同款亮白色粗实线
                kx_color = QColor(255, 255, 255)
                kx_pen = pg.mkPen(kx_color, width=2.5)
                
                # 绘制或更新中轨线
                if not hasattr(self, 'mid_curve') or self.mid_curve not in self.kline_plot.items:
                    self.mid_curve = self._plot_chart_curve(self.kline_plot, x_axis, mid_data, pen=mid_pen, name="Channel_Mid", connect='finite')
                else:
                    self.mid_curve.setData(x_axis, mid_data)
                    self.mid_curve.setPen(mid_pen)
                    self.mid_curve.show()
                    
                # 绘制或更新上轨线
                if not hasattr(self, 'up_curve') or self.up_curve not in self.kline_plot.items:
                    self.up_curve = self._plot_chart_curve(self.kline_plot, x_axis, up_data, pen=up_pen, name="Channel_Up", connect='finite')
                else:
                    self.up_curve.setData(x_axis, up_data)
                    self.up_curve.setPen(up_pen)
                    self.up_curve.show()
                    
                # 绘制或更新下轨线
                if not hasattr(self, 'dn_curve') or self.dn_curve not in self.kline_plot.items:
                    self.dn_curve = self._plot_chart_curve(self.kline_plot, x_axis, dn_data, pen=dn_pen, name="Channel_Dn", connect='finite')
                else:
                    self.dn_curve.setData(x_axis, dn_data)
                    self.dn_curve.setPen(dn_pen)
                    self.dn_curve.show()
                    
                # ⚡ [PERF] 合并多条 KX 趋势线为常驻单曲线复用 (使用 NaN 隔离多段线)，零场景增删
                kx_x_all = []
                kx_y_all = []
                for item in kx_lines_data:
                    if kx_x_all:
                        kx_x_all.append(np.nan)
                        kx_y_all.append(np.nan)
                    kx_x_all.extend(x_axis[item['x']])
                    kx_y_all.extend(item['y'])

                kx_x_arr = np.array(kx_x_all, dtype=float) if kx_x_all else np.array([], dtype=float)
                kx_y_arr = np.array(kx_y_all, dtype=float) if kx_y_all else np.array([], dtype=float)

                if not hasattr(self, 'kx_curve') or self.kx_curve not in self.kline_plot.items:
                    self.kx_curve = self.kline_plot.plot(kx_x_arr, kx_y_arr, pen=kx_pen, connect='finite', name="Channel_KX")
                else:
                    self.kx_curve.setData(kx_x_arr, kx_y_arr)
                    self.kx_curve.setPen(kx_pen)
                    self.kx_curve.show()

                # ⚡ [NEW] 绘制通达信同款极值点最低价标注 (如 8.650) 与垂直引导线
                self._draw_channel_extrema_labels(x_axis, day_df)
            except Exception as e:
                logger.error(f"[AutoChannel] 绘制失败: {e}")
        else:
            if hasattr(self, 'mid_curve'): self.mid_curve.hide()
            if hasattr(self, 'up_curve'): self.up_curve.hide()
            if hasattr(self, 'dn_curve'): self.dn_curve.hide()
            if hasattr(self, 'kx_curve'): self.kx_curve.hide()
            if hasattr(self, 'extrema_v_line'): self.extrema_v_line.hide()
            if hasattr(self, 'extrema_low_label'): self.extrema_low_label.hide()
            if hasattr(self, 'extrema_high_label'): self.extrema_high_label.hide()

        # --- ⚡ [NEW] 缠论分析展示 ---
        if getattr(self, 'show_chan', True):
            try:
                # 1. 核心计算 (Numba 加速) - 返回 (chanK, results) 元组
                # [FIX] 部分数据源（如纯日线缓存/指数）没有 amount 列，直接切片会抛
                # KeyError "['amount'] not in index" 并中断整个缠论渲染。改为按实际存在的列取签名。
                _sig_cols = [c for c in ('vol', 'amount') if c in getattr(day_df, 'columns', [])]
                _sig = _frame_signature(day_df[_sig_cols]) if _sig_cols else len(day_df)
                chan_key = (price_key, _sig)
                chanK, results = self._cached_chart_value('chan', chan_key, lambda: my_chan2.get_chan_analysis_fast(day_df))
                
                # 0. 准备 X 轴日期映射
                date_to_x = {d: i for i, d in enumerate(day_df.index)}
                
                # ⚡ [NEW] 主题感知配色方案 - 缠论组件
                is_dark = getattr(self, 'qt_theme', 'dark') == 'dark'
                if is_dark:
                    bi_pen = pg.mkPen(color=(0, 255, 255), width=1.5)         # Cyan (分笔)
                    xd_pen = pg.mkPen(color=(255, 255, 0), width=3.5)         # Bright Yellow (线段 - 加宽)
                    zs_pen = pg.mkPen(color=(0, 255, 255, 220), width=2.0)    # Cyan (中枢边框)
                    zs_brush = pg.mkBrush(color=(0, 255, 255, 40))           # Cyan (中枢填充)
                else:
                    bi_pen = pg.mkPen(color=(0, 100, 255), width=2.0)        # Dark Blue
                    xd_pen = pg.mkPen(color=(255, 140, 0), width=4.0)        # Deep Orange/Gold (亮色模式下纯黄太淡，改用深金黄)
                    zs_pen = pg.mkPen(color=(0, 100, 255, 230), width=2.5)   # Light Blue
                    zs_brush = pg.mkBrush(color=(0, 100, 255, 35))           # Light Blue

                # ⚡ [SELF-HEALING] 确保绘图项在场景中且 zValue 置顶
                scene_items = set(self.kline_plot.items)
                if hasattr(self, 'chan_bi_curve'):
                    if self.chan_bi_curve not in scene_items:
                        self.kline_plot.addItem(self.chan_bi_curve)
                    self.chan_bi_curve.setZValue(100)
                
                if hasattr(self, 'chan_xd_curve'):
                    if self.chan_xd_curve not in scene_items:
                        self.kline_plot.addItem(self.chan_xd_curve)
                    self.chan_xd_curve.setZValue(110) # 线段最顶
                
                # 2. 渲染分笔 (Bi)
                bi_idxs = results.get('biIdx', [])
                if bi_idxs and hasattr(self, 'chan_bi_curve'):
                    bi_x, bi_y = [], []
                    first_bi_type = results.get('frsBiType', 0)
                    curr_type = -first_bi_type if first_bi_type != 0 else -1 
                    
                    for idx in bi_idxs:
                        dt = chanK.index[idx]
                        if dt in date_to_x:
                            bi_x.append(date_to_x[dt])
                            val = chanK['high'].iloc[idx] if curr_type == 1 else chanK['low'].iloc[idx]
                            bi_y.append(val)
                            curr_type = -curr_type
                    
                    self.chan_bi_curve.setData(x=bi_x, y=bi_y)
                    self.chan_bi_curve.setPen(bi_pen)
                    self.chan_bi_curve.show()
                elif hasattr(self, 'chan_bi_curve'):
                    self.chan_bi_curve.hide()

                # 2.1 渲染线段 (Xianduan) [DISABLED: 效果不好，按用户需求取消显示]
                if hasattr(self, 'chan_xd_curve'):
                    self.chan_xd_curve.hide()
                    
                # 3. 渲染中枢 (Zhongshu) - 复用对象池
                zs_list = results.get('zs_list', [])
                if hasattr(self, 'chan_zs_pool'):
                    for i, item in enumerate(self.chan_zs_pool):
                        if item not in scene_items:
                            self.kline_plot.addItem(item)
                        item.setZValue(90) # 中枢放在线条下方
                        
                        if i < len(zs_list):
                            zs = zs_list[i]
                            x_s = date_to_x.get(chanK.index[zs['start']], zs['start'])
                            x_e = date_to_x.get(chanK.index[zs['end']], zs['end'])
                            
                            rect_x = x_s - 0.4
                            rect_w = (x_e - x_s) + 0.8
                            item.setRect(pg.QtCore.QRectF(rect_x, zs['zd'], rect_w, zs['zg'] - zs['zd']))
                            item.setPen(zs_pen)
                            item.setBrush(zs_brush)
                            item.show()
                        else:
                            item.hide()
            except Exception as e:
                logger.error(f"Chan analysis rendering error: {e}")
        else:
            if hasattr(self, 'chan_bi_curve'): self.chan_bi_curve.hide()
            if hasattr(self, 'chan_xd_curve'): self.chan_xd_curve.hide()
            if hasattr(self, 'chan_zs_pool'):
                for item in self.chan_zs_pool: item.hide()

        # --- ⚡ [NEW] 黄金分割 (Fibonacci Ratios) 动态支撑阻力坐标系 ---
        if getattr(self, 'show_fib', True):
            self._draw_fibonacci_levels(day_df)
        else:
            self._clear_fib_levels()


        # ----------------- 绘制 Volume -----------------
        if 'amount' in day_df.columns:
            if not hasattr(self, 'volume_plot'):
                # [FIX] Volume 使用 DateAxis
                self.vol_date_axis = DateAxis(day_df.index, orientation='bottom')
                self.volume_plot = self.kline_widget.addPlot(row=1, col=0, axisItems={'bottom': self.vol_date_axis})
                self.volume_plot.setXLink(self.kline_plot)
                self.volume_plot.setMinimumHeight(70)
                self.volume_plot.setMaximumHeight(120)
                try:
                    self.kline_widget.ci.layout.setRowStretchFactor(0, 4)
                    self.kline_widget.ci.layout.setRowStretchFactor(1, 1)
                except Exception:
                    pass
                self.volume_plot.setLabel('left', 'Volume')
                self.volume_plot.showGrid(x=True, y=True)
                self.volume_plot.setMenuEnabled(False)
            else:
                # 更新 Volume 的日期轴
                if hasattr(self, 'vol_date_axis'):
                    self.vol_date_axis.updateDates(day_df.index)

            # 重要：不使用 clear()，而是复用 BarGraphItem
            amounts = day_df['amount'].values
            up_idx = day_df['close'] >= day_df['open']
            down_idx = day_df['close'] < day_df['open']

            x_vol = x_axis

            # 处理上涨柱
            if up_idx.any():
                if not hasattr(self, 'vol_up_item') or self.vol_up_item not in self.volume_plot.items:
                    self.vol_up_item = pg.BarGraphItem(x=x_vol[up_idx], height=amounts[up_idx], width=0.6, brush='r')
                    self.volume_plot.addItem(self.vol_up_item)
                else:
                    self.vol_up_item.setOpts(x=x_vol[up_idx], height=amounts[up_idx], width=0.6, brush='r')
            elif hasattr(self, 'vol_up_item'):
                self.vol_up_item.setOpts(x=[], height=[], width=0.6)

            # 处理下跌柱
            if down_idx.any():
                if not hasattr(self, 'vol_down_item') or self.vol_down_item not in self.volume_plot.items:
                    self.vol_down_item = pg.BarGraphItem(x=x_vol[down_idx], height=amounts[down_idx], width=0.6, brush='g')
                    self.volume_plot.addItem(self.vol_down_item)
                else:
                    self.vol_down_item.setOpts(x=x_vol[down_idx], height=amounts[down_idx], width=0.6, brush='g')
            elif hasattr(self, 'vol_down_item'):
                self.vol_down_item.setOpts(x=[], height=[], width=0.6)

            # 5日均量线
            ma5_vol = pd.Series(amounts).rolling(5).mean().values
            if not hasattr(self, 'vol_ma5_curve') or self.vol_ma5_curve not in self.volume_plot.items:
                self.vol_ma5_curve = self._plot_chart_curve(self.volume_plot, x_axis, ma5_vol, pen=pg.mkPen(vol_ma_color, width=1.5))
            else:
                self.vol_ma5_curve.setData(x_axis, ma5_vol)
                self.vol_ma5_curve.setPen(pg.mkPen(vol_ma_color, width=1.5))

        # --- [升级] 信号标记渲染 ---
        # ⚡ [SAFETY CHECK] 确保 SignalOverlay 的 ScatterItem 确实在 Plot 的 Items 中
        if hasattr(self, 'signal_overlay'):
            s_items = set(self.kline_plot.items)
            if self.signal_overlay.kline_scatter not in s_items:
                self.kline_plot.addItem(self.signal_overlay.kline_scatter)
            
            t_items = set(self.tick_plot.items)
            if self.signal_overlay.tick_scatter not in t_items:
                self.tick_plot.addItem(self.signal_overlay.tick_scatter)
                
        kline_signals = []

        # 1. 历史模拟信号 (优化版：只处理最近 50 行)
        if self.show_strategy_simulation:
            # ⚡ [PROTECTION] 中断判定
            if self._render_seq != current_seq: return

            # ⚡ [LIMIT PERF v4] 双轨策略模拟逻辑
            # 将信号分为“历史沉淀(Archived)”和“当日动态(Live)”
            
            # A. 处理历史信号 (除今日外)
            # hist_key 这里排除正在变动的最后一根 Bar
            hist_key = (code, self.resample, tuple(sorted(self.strategy_controller.get_enabled_strategies())),
                        _frame_signature(day_df.iloc[:-1]))
            
            if not hasattr(self, '_archived_strat_cache'):
                self._archived_strat_cache = {}
            
            cached_hist_signals = self._archived_strat_cache.get(hist_key)
            if cached_hist_signals is not None:
                kline_signals = list(cached_hist_signals)
            else:
                with timed_ctx("_run_strategy_simulation_signal_hist", warn_ms=100):
                    # 仅回测到昨日收盘
                    hist_signals = self.strategy_controller.evaluate_historical_signals(code, day_df.iloc[:-1])
                    self._archived_strat_cache[hist_key] = hist_signals
                    while len(self._archived_strat_cache) > 8:
                        self._archived_strat_cache.pop(next(iter(self._archived_strat_cache)))
                    kline_signals = list(hist_signals)
            
            # B. 处理当日实时决策 (Live Signal)
            if not day_df.empty and tick_df is not None:
                try:
                    # 获取当日行情快照并单点评估 (O(1))
                    row_today = day_df.iloc[-1].to_dict()
                    row_today['trade'] = float(tick_df['close'].iloc[-1]) if not tick_df.empty else row_today['close']
                    
                    snapshot = {
                         'code': code,
                         'nclose': row_today.get('avg_price', row_today.get('close')),
                         'last_close': day_df['close'].iloc[-2] if len(day_df) > 1 else row_today['close'],
                         'score': getattr(self, 'current_selection_score', 0)
                    }
                    
                    # 仅针对最后一点进行决策 (极速路径)
                    decision = self.strategy_controller.get_realtime_decision(code, row_today, snapshot)
                    if decision and decision.get('action') in ("买入", "卖出", "止损", "止盈", "加仓", "减仓"):
                         live_sig = self.strategy_controller._create_signal_point(
                             code=code, timestamp=day_df.index[-1], idx=len(day_df)-1,
                             price=row_today['trade'],
                             stype=self.strategy_controller._map_action_to_signal_type(decision['action']),
                             source=SignalSource.STRATEGY_ENGINE, reason=decision.get('reason', '')
                         )
                         kline_signals.append(live_sig)
                except Exception:
                    pass

        # 2. 实盘日志历史信号 (CSV)
        # ⭐ [OPTIMIZATION] 信号历史由 DataLoaderThread 统一加载交付，不再在此处同步读取文件
        # if now - getattr(self, '_hist_df_last_load', 0) > 30:
        #     self._hist_df_cache = self.logger.get_signal_history_df()
        
        if getattr(self, 'show_signals', False):
            # 兜底刷新当股信号缓存
            if self._last_signals_stock_code != code:
                self._refresh_stock_signal_cache(code)
                
            kline_signals.extend(self._current_stock_signals)

        # ----------------- 🚀 [IPC/FIXED] 恢复联动信息富文本看板展示 -----------------
        has_valid_linkage = hasattr(self, 'active_time_linkage') and self.active_time_linkage.get('code') == code
        is_fav_label = has_valid_linkage and self.active_time_linkage.get('label') == '重点关注'
        
        # [🚀 NEW] 如果联动日期是最后一个交易日及以后，且非重点关注，则判定为“实时查看”，不显示特殊的黄色竖线标记
        if has_valid_linkage and not is_fav_label:
            t_ts = self.active_time_linkage.get('timestamp')
            if t_ts:
                t_str = str(t_ts).replace("-", "")
                last_td = str(cct.get_last_trade_date()).replace("-", "")
                if t_str > last_td:
                    has_valid_linkage = False # 降低标记权重，隐藏竖线和 Label
        
        if not has_valid_linkage:
            if hasattr(self, 'linkage_v_line'): self.linkage_v_line.hide()
            if hasattr(self, 'linkage_label'): self.linkage_label.hide()
        else:
            try:
                target_ts = self.active_time_linkage.get('timestamp')
                # 0. 格式标准化
                if target_ts:
                    t_str_raw = str(target_ts).strip()[:10].replace("/", "-")
                    if len(t_str_raw) == 8 and t_str_raw.isdigit():
                        t_str_raw = f"{t_str_raw[:4]}-{t_str_raw[4:6]}-{t_str_raw[6:]}"
                    target_ts = t_str_raw
                
                # 1. 寻找 X 轴坐标 (利用已缓存的 date_map，并增加非交易日/假日智能 fallback 查找)
                found_idx = -1
                target_str_date = str(target_ts)[:10] if target_ts else ""
                date_map = getattr(self, '_cached_date_map', {})
                
                if target_str_date in date_map:
                    found_idx = date_map[target_str_date]
                elif day_df is not None and not day_df.empty:
                    # 💡 [SMART FALLBACK] 如果日期是非交易日(如周末/节假日)或盘前，回退查找 <= target_str_date 的最近交易日
                    dates_str_list = list(date_map.keys())
                    if dates_str_list:
                        if target_str_date >= dates_str_list[-1]:
                            found_idx = len(day_df) - 1
                        else:
                            valid_past_dates = [d for d in dates_str_list if d <= target_str_date]
                            if valid_past_dates:
                                found_idx = date_map[valid_past_dates[-1]]
                            else:
                                found_idx = 0

                if found_idx != -1:
                    # 🚀 [IPC/FIXED] 视角动态对齐：右侧紧贴最新行情，确保联动点可见且不出现大片空白
                    if self.active_time_linkage.get('auto_scroll'):
                        last_idx = len(day_df) - 1
                        # 1. 视口右边界：数据末尾再多给 8 根 K 线的空隙，确保“右侧永远在画面内”
                        x_max = last_idx + 2
                        # 2. 视口左边界：确保联动点可见 (左侧预留 30 根)，且至少显示 150 根以维持常规缩放
                        x_min = min(found_idx - 30, x_max - 150)
                        
                        self.kline_plot.setXRange(max(0, x_min), x_max)
                        self.active_time_linkage['auto_scroll'] = False
                        logger.debug(f"[IPC] View scrolled: last_idx={last_idx}, found_idx={found_idx}")
                        

                    # 2. 绘制黄色分段竖线 (不再一线贯穿)
                    if not hasattr(self, 'linkage_v_line'):
                        self.linkage_v_line = pg.PlotCurveItem(pen=pg.mkPen('#FFFF00', width=3, style=Qt.PenStyle.DashLine))
                        self.kline_plot.addItem(self.linkage_v_line)
                    
                    row = day_df.iloc[found_idx]
                    y_min = row['low'] * 0.9
                    y_max = row['high'] * 1.1
                    self.linkage_v_line.setData(x=[found_idx, found_idx], y=[y_min, y_max])
                    self.linkage_v_line.show()
                    self.linkage_v_line.setZValue(150)

                    # 3. 绘制高位信息看板
                    if not hasattr(self, 'linkage_label'):
                        self.linkage_label = pg.TextItem(anchor=(0.5, 1), fill=(0, 0, 0, 180)) # 背景遮罩
                        self.kline_plot.addItem(self.linkage_label)
                    
                    # 基准价与涨跌幅 (由 D+N 相对时间增强)
                    total_len = len(day_df)
                    days_ago = total_len - 1 - found_idx
                    d_plus_n = f"D+{int(days_ago)}" if days_ago > 0 else "Today"
                    base_p = self.active_time_linkage.get('price') or row['close']
                    curr_p = day_df.iloc[-1]['close']
                    pct = (curr_p / base_p - 1) * 100
                    label = self.active_time_linkage.get('label', '联动')
                    
                    full_text = f"<span style='color:#FFFF00; font-weight:bold; font-size:11pt;'>[{label} : {d_plus_n}]</span><br/>" \
                                f"<span style='color:#BBBBBB;'>基准价: {base_p:.2f}</span><br/>" \
                                f"<span style='color:{'#FF4444' if pct>=0 else '#44FF44'}; font-size:12pt; font-weight:bold;'>距今涨跌: {pct:+.2f}%</span>"
                    
                    self.linkage_label.setHtml(full_text)
                    # 🚀 [FIX] 放置在更高位置，不挡 K 线
                    y_pos = row['high'] * 1.15
                    self.linkage_label.setPos(found_idx, y_pos)
                    self.linkage_label.setZValue(151)
                    self.linkage_label.show()
                else:
                    if hasattr(self, 'linkage_v_line'): self.linkage_v_line.hide()
                    if hasattr(self, 'linkage_label'): self.linkage_label.hide()
            except Exception as e:
                logger.debug(f"[IPC] Linkage rendering error: {e}")

        # 3. 实时影子信号 (K线占位图标)
        # [UPGRADE] 允许在非交易时段或者 tick_df 为空时，通过当前 day_df 的最后一根 K 线进行降级评估，实现全天候周期对齐与即切换即重算
        effective_tick = tick_df
        is_mock_tick = False
        if (effective_tick is None or effective_tick.empty) and day_df is not None and not day_df.empty:
            last_row = day_df.iloc[-1]
            effective_tick = pd.DataFrame([{
                'close': float(last_row.get('close', 0)),
                'high': float(last_row.get('high', 0)),
                'low': float(last_row.get('low', 0)),
                'open': float(last_row.get('open', 0)),
                'vol': float(last_row.get('vol', last_row.get('volume', 0))),
                'volume': float(last_row.get('volume', last_row.get('vol', 0))),
                'amount': float(last_row.get('amount', 0)),
                'ratio': 1.0
            }])
            is_mock_tick = True

        # 只要有 day_df 且有有效的 tick，我们就运行实时影子决策
        if day_df is not None and not day_df.empty and effective_tick is not None and not effective_tick.empty:
            with timed_ctx("_run_realtime_strategy", warn_ms=300):
                shadow_decision = self._run_realtime_strategy(code, day_df, effective_tick)
                if shadow_decision:
                    # 强注入当前重采样周期信息，防止切换周期时产生缓存错位
                    shadow_decision['resample'] = self.resample
                    self.last_shadow_decision = shadow_decision  # 无论什么动作都存储供简报使用，保证两端绝对对齐
                    
                    # 仅在真实实时数据模式下，且满足动作条件，才画占位图标
                    if not is_mock_tick and (self.realtime or cct.get_work_time_duration() or self._debug_realtime):
                        if shadow_decision.get('action') in ("买入", "卖出", "止损", "止盈", "ADD"):
                            price_col = 'close' if 'close' in effective_tick.columns else ('trade' if 'trade' in effective_tick.columns else 'price')
                            y_p = float(effective_tick[price_col].iloc[-1]) if price_col in effective_tick.columns else 0
                            kline_signals.append(SignalPoint(
                                code=code, timestamp="REALTIME", bar_index=len(dates), price=y_p,
                                signal_type=SignalType.BUY if '买' in shadow_decision['action'] or 'ADD' in shadow_decision['action'] else SignalType.SELL,
                                source=SignalSource.SHADOW_ENGINE,
                                reason=shadow_decision['reason'],
                                debug_info=shadow_decision.get('debug', {})
                            ))

        # 4. Follow Queue Signals (Integrated)
        follow_signals = self._get_follow_signals(code, day_df)
        if follow_signals:
             kline_signals.extend(follow_signals)
             
        # 5. Watchlist Discovery Signals (Integrated)
        watch_signals = self._get_watchlist_signals(code, day_df)
        if watch_signals:
            kline_signals.extend(watch_signals)

        # 5.5. ⚡ [NEW] Re-entry 历史回测信号渲染 (可视化买卖点)
        code_clean_re = code.strip()
        for icon in ['🔴', '🟢', '📊', '⚠️']:
            code_clean_re = code_clean_re.replace(icon, '').strip()
            
        # 优先使用 (code, resample) 双主键获取回测信号，防止周期缓存错位
        backtest_signals_dict = getattr(self, 'reentry_backtest_signals', {})
        reentry_backtest_list = backtest_signals_dict.get((code_clean_re, self.resample), backtest_signals_dict.get(code_clean_re, []))
        for sig_item in reentry_backtest_list:
            s_date = sig_item.get("date")
            s_action = sig_item.get("action")
            s_price = sig_item.get("price")
            s_branch = sig_item.get("branch", "SuperTrendMA5Branch")
            s_desc = sig_item.get("desc", "回测交易")
            
            k_idx = self._find_date_index(day_df, s_date)
            if k_idx != -1:
                symbol_override_val = ""
                size_override_val = 18
                if s_action == "DRAGON" or s_desc == "大结构启动确认":
                    sig_type = SignalType.BUY
                    symbol_override_val = "🚀"
                    size_override_val = 24
                else:
                    is_buy = (s_action == "BUY")
                    if is_buy:
                        if "回补" in s_desc or "加仓" in s_desc:
                            sig_type = SignalType.ADD  # 加仓/回补：五角星 ('p')，颜色 (255, 100, 100)
                        else:
                            sig_type = SignalType.BUY  # 建仓：朝上三角 ('t1')，颜色 (255, 0, 0)
                    else:
                        if "止损" in s_desc or "防守" in s_desc:
                            sig_type = SignalType.STOP_LOSS  # 止损：绿色叉号 ('x')，颜色 (0, 255, 0)
                        elif "止盈" in s_desc or "减仓" in s_desc:
                            sig_type = SignalType.TAKE_PROFIT  # 止盈/减仓：金色星型 ('star')，颜色 (255, 215, 0)
                        else:
                            sig_type = SignalType.SELL  # 普通卖出：朝下三角 ('t')，颜色 (0, 255, 0)
                    size_override_val = 25 if sig_type == SignalType.STOP_LOSS else (22 if sig_type == SignalType.TAKE_PROFIT else 18)
                
                kline_signals.append(SignalPoint(
                    code=code, 
                    timestamp=s_date,
                    bar_index=k_idx,
                    price=s_price if s_price else day_df['close'].iloc[k_idx],
                    signal_type=sig_type,
                    reason=f"[{s_branch}] {s_desc}",
                    source=SignalSource.STRATEGY_ENGINE,
                    symbol_override=symbol_override_val,
                    size_override=size_override_val
                ))

        # 6. ⚡ [NEW] Structural Breakout Champion (SBC) Signals
        self.all_today_sbc_signals = []
        if tick_df is not None and not tick_df.empty and self.show_strategy_simulation:
            # ⚡ [PROTECTION] 中断判定
            if self._render_seq != current_seq: return

            # 使用原始日线作为 SBC 基准
            day_df_for_sbc = self.daily_df_raw if not self.daily_df_raw.empty else day_df
            self.all_today_sbc_signals = self._request_sbc_analysis(code, day_df_for_sbc, tick_df)

            # [SYNC] 将分点转换为当前视图的 K 线坐标
            for s in self.all_today_sbc_signals:
                s_date = s.timestamp[:10] if isinstance(s.timestamp, str) else datetime.fromtimestamp(s.timestamp).strftime('%Y-%m-%d')
                k_idx = self._find_date_index(day_df, s_date)
                if k_idx != -1 and s.signal_type in (SignalType.BUY, SignalType.FOLLOW):
                    kline_signals.append(SignalPoint(
                        code=s.code, timestamp=s.timestamp, 
                        bar_index=k_idx, price=day_df['close'].iloc[k_idx],
                        signal_type=s.signal_type, reason=s.reason,
                        source=s.source, debug_info=s.debug_info
                    ))
            
        # ⚡ [PROTECTION] 最终渲染前再次检查中断
        if self._render_seq != current_seq: return
        
        # 7. 执行 K 线标注 (计算视觉偏移)
        self.current_kline_signals = kline_signals # ⭐ 保存信号供十字光标显示 (1.3)
        
        y_visuals = []
        for sig in kline_signals:
            is_buy = sig.signal_type in (SignalType.BUY, SignalType.ADD, SignalType.SHADOW_BUY, SignalType.FOLLOW, SignalType.WATCH)
            
            # 保护:确保 bar_index 是整数而不是 slice
            bar_idx = sig.bar_index
            if isinstance(bar_idx, slice):
                bar_idx = int(bar_idx.start) if bar_idx.start is not None else 0
                sig.bar_index = bar_idx # ⚡ [FIX] 同步修正对象内的索引，防止下游 update_signals 崩溃
            else:
                bar_idx = int(bar_idx)
                sig.bar_index = bar_idx
            
            # 1. 历史 K 线信号
            if bar_idx < len(day_df):
                row = day_df.iloc[bar_idx]
                y_low = row['low']
                y_high = row['high']
                if is_buy:
                    if sig.symbol_override == "🚀":
                        y_v = y_low * 0.955  # 🚀火箭更靠下方，与常规买入三角错开
                    else:
                        # 价格标签在低价下方 1.5%，防止悬空
                        y_v = y_low * 0.985
                else:
                    # 价格标签在高价上方 1.5%
                    y_v = y_high * 1.015
            else:
                # 2. 实时幽灵 K 线信号 (Ghost Candle)
                if not tick_df.empty:
                    # [FIX] Use safe column access
                    p_col = 'close' if 'close' in tick_df.columns else ('trade' if 'trade' in tick_df.columns else 'price')
                    current_p = float(tick_df[p_col].iloc[-1]) if p_col in tick_df.columns else sig.price
                    
                    h_col = 'high' if 'high' in tick_df.columns else p_col
                    l_col = 'low' if 'low' in tick_df.columns else p_col
                    
                    high_p = tick_df[h_col].max() if h_col in tick_df.columns else current_p
                    low_p = tick_df[l_col].min() if l_col in tick_df.columns else current_p
                else:
                    current_p = sig.price
                    high_p = sig.price
                    low_p = sig.price
                
                if is_buy:
                    y_v = low_p * 0.985
                else:
                    y_v = high_p * 1.015
            y_visuals.append(y_v)

        # 🚀 [REFINED] 最终更新信号覆盖层，仅在匹配 linkage_date 时显示 D+N 标签，防止视线干扰
        link_date = self.active_time_linkage.get('timestamp') if hasattr(self, 'active_time_linkage') else None
        self.signal_overlay.update_signals(kline_signals, target='kline', y_visuals=y_visuals, day_df=day_df, linkage_date=link_date)

        # -------------------------
        # 移除此处的 sensing_bar 设置，改到 intraday 内容设置之后
        # -------------------------
        # --- Ghost Candle (实时占位) ---
        is_realtime_active = (self.realtime or cct.get_work_time_duration() or self._debug_realtime) and tick_df is not None and not tick_df.empty
        logger.debug(f'is_realtime_active: {is_realtime_active} tick_df keys:{tick_df.keys()[:10] if tick_df is not None and not tick_df.empty else "None"}')
        if is_realtime_active:
            # [FIX] Safe column choice
            price_col = 'close' if 'close' in tick_df.columns else ('trade' if 'trade' in tick_df.columns else 'price')
            
            if price_col not in tick_df.columns:
                logger.error(f"Tick DF missing price column. Columns: {tick_df.columns}")
                return # Abort drawing ghost candle if no data
                
            current_price = float(tick_df[price_col].iloc[-1])

            last_hist_date = str(day_df.index[-1]).split()[0]
            today_str = pd.Timestamp.now().strftime('%Y-%m-%d')
            last_trade_date = cct.get_last_trade_date()

            # [FIX] strict check for trading day
            # If not a trading day, do not draw ghost candle
            # is_trade_day = cct.get_trade_date_status()

            # 是否需要画“幽灵K线”（今日尚未入库）
            # last_hist_dt = pd.to_datetime(day_df.index[-1]).date()
            # last_trade_dt= pd.to_datetime(cct.get_last_trade_date()).date()
            # need_ghost_bar = last_hist_dt < last_trade_dt

            need_ghost_bar = self._need_ghost_bar(day_df)
            if not need_ghost_bar:
                if hasattr(self, 'ghost_candle'):
                    self.kline_plot.removeItem(self.ghost_candle)
                    delattr(self, 'ghost_candle')
            elif today_str > last_hist_date:
                new_x = len(day_df)
                
                # [FIX] 增强实时 OHLC 字段获取，防止 T 字形 K 线 (Open=Close)
                # 统一从 tick_df 获取日线级别的 OHLC（如果存在官方列）
                
                def get_tick_val(df, keys, fallback_func, use_last=True):
                    for k in keys:
                        if k in df.columns:
                            valid = df[k][df[k] > 0]
                            if not valid.empty:
                                return valid.iloc[-1] if use_last else valid.iloc[0]
                    return fallback_func()

                # 1. Open
                open_p = get_tick_val(tick_df, ['open', 'nopen'], lambda: tick_df[price_col].iloc[0], use_last=False)
                
                # 2. High
                high_p = get_tick_val(tick_df, ['high', 'nhigh'], lambda: tick_df[price_col].max())
                
                # 3. Low
                low_p = get_tick_val(tick_df, ['low', 'nlow'], lambda: tick_df[price_col].min())
                
                # 修正 High/Low 必须包含 Current/Open
                high_p = max(high_p, current_price, open_p)
                low_p = min(low_p, current_price, open_p)

                ghost_ohlc = np.array([[new_x, open_p, current_price, low_p, high_p]], dtype=float)

                if not hasattr(self, 'ghost_candle') or self.ghost_candle not in self.kline_plot.items:
                    self.ghost_candle = CandlestickItem(ghost_ohlc, theme=self.qt_theme)
                    self.kline_plot.addItem(self.ghost_candle)
                else:
                    self.ghost_candle.setTheme(self.qt_theme)
                    self.ghost_candle.setData(ghost_ohlc)
            elif hasattr(self, 'ghost_candle'):
                self.kline_plot.removeItem(self.ghost_candle)
                delattr(self, 'ghost_candle')
        else:
            if hasattr(self, 'ghost_candle'):
                self.kline_plot.removeItem(self.ghost_candle)
                delattr(self, 'ghost_candle')

        # --- Tick Plot (Intraday) ---
        if tick_df is not None and not tick_df.empty:

            # 取收盘价和索引
            _prices, _avg_prices, valid_mask = _tick_plot_arrays(tick_df)
            _x_ticks = np.arange(len(_prices))

            # 找到非 NaN 的位置
            prices = _prices[valid_mask]
            x_ticks = _x_ticks[valid_mask]
            avg_prices = _avg_prices[valid_mask]
            if not len(prices):
                self._clear_tick_data('No Valid Tick Data')
                return

            # ⭐ 准确获取昨日收盘价作为百分比基准 (解决百分比不对齐问题)
            pre_close = 0
            if 'llastp' in tick_df.columns and tick_df['llastp'].iloc[-1] > 0:
                pre_close = tick_df['llastp'].iloc[-1]
            elif 'pre_close' in tick_df.columns and tick_df['pre_close'].iloc[-1] > 0:
                pre_close = tick_df['pre_close'].iloc[-1]
            
            if not np.isfinite(pre_close):
                pre_close = 0.0
            # 如果 tick_df 里没有，从历史日线 day_df 获取
            if pre_close <= 0 and day_df is not None and not day_df.empty:
                # 判断最后一行是否是今天
                today_str = pd.Timestamp.now().strftime('%Y-%m-%d')
                last_dt_str = str(day_df.index[-1]).split()[0]
                if last_dt_str == today_str and len(day_df) >= 2:
                    pre_close = float(day_df.iloc[-2]['close'])
                else:
                    pre_close = float(day_df.iloc[-1]['close'])
            
            # 最终兜底
            if not np.isfinite(pre_close) or pre_close <= 0:
                pre_close = prices[0] if len(prices) > 0 else 1.0

            if hasattr(self, 'tick_pct_axis'):
                self.tick_pct_axis.set_base_price(pre_close)

            if not hasattr(self, 'tick_curve') or self.tick_curve not in self.tick_plot.items:
                self.tick_curve = self._plot_chart_curve(self.tick_plot, x_ticks, prices, pen=pg.mkPen(tick_curve_color, width=2))
            else:
                self.tick_curve.setData(x_ticks, prices)
                self.tick_curve.setPen(pg.mkPen(tick_curve_color, width=2))
                self.tick_curve.show()

            if not hasattr(self, 'avg_curve') or self.avg_curve not in self.tick_plot.items:
                self.avg_curve = self._plot_chart_curve(self.tick_plot, x_ticks, avg_prices, pen=pg.mkPen(tick_avg_color, width=1.5))
            else:
                self.avg_curve.setData(x_ticks, avg_prices)
                self.avg_curve.setPen(pg.mkPen(tick_avg_color, width=1.5))
                self.avg_curve.show()

            # ----- ⚡ [NEW] 绘制反弹不上 VWAP 红色压制段 -----
            vwap_break_ts = 0.0
            if 'shadow_decision' in locals() and shadow_decision:
                vwap_break_ts = shadow_decision.get('debug', {}).get('vwap_break_ts', 0.0)

            # 如果有跌破均线的时间戳，且最新价低于今日均线
            if vwap_break_ts > 0 and len(prices) > 0 and prices[-1] < avg_prices[-1]:
                try:
                    # 1. 提取时间序列
                    if 'time' in tick_df.columns:
                        raw_t = tick_df['time'].tolist()
                    elif 'ticktime' in tick_df.index.names:
                        raw_t = tick_df.index.get_level_values('ticktime').tolist()
                    else:
                        raw_t = tick_df.index.tolist()

                    # 2. 对齐 Unix 时间戳 (处理带时分秒或 Timestamp 格式)
                    today_str = pd.Timestamp.now().strftime('%Y-%m-%d')
                    ts_list = []
                    for t in raw_t:
                        t_str = str(t)
                        if len(t_str) <= 8 and ":" in t_str:
                            full_dt_str = f"{today_str} {t_str}"
                        else:
                            full_dt_str = t_str
                        ts_list.append(pd.to_datetime(full_dt_str).timestamp())
                    ts_arr = np.array(ts_list)

                    # 3. 筛选并重叠绘制受均线压制下跌的价格线
                    press_mask = ts_arr[valid_mask] >= vwap_break_ts
                    if np.any(press_mask):
                        press_x = x_ticks[press_mask]
                        press_y = prices[press_mask]
                        if not hasattr(self, 'vwap_press_curve') or self.vwap_press_curve not in self.tick_plot.items:
                            self.vwap_press_curve = self.tick_plot.plot(press_x, press_y, pen=pg.mkPen('#FF3333', width=2.5))
                        else:
                            self.vwap_press_curve.setData(press_x, press_y)
                            self.vwap_press_curve.setPen(pg.mkPen('#FF3333', width=2.5))
                        self.vwap_press_curve.setVisible(True)
                    else:
                        if hasattr(self, 'vwap_press_curve'):
                            self.vwap_press_curve.hide()
                except Exception as ex:
                    logger.debug(f"Draw vwap_press_curve failed: {ex}")
                    if hasattr(self, 'vwap_press_curve'):
                        self.vwap_press_curve.hide()
            else:
                if hasattr(self, 'vwap_press_curve'):
                    self.vwap_press_curve.hide()

            # ⭐ 保存分时数据供十字光标使用 (1.2)
            self.tick_prices = _prices
            self.tick_avg_prices = _avg_prices
            self.tick_times = tick_df['time'].tolist() if 'time' in tick_df.columns else []

            # --- 分时图参考线 ---
            # 1. 昨日收盘
            if not hasattr(self, 'pre_close_line') or self.pre_close_line not in self.tick_plot.items:
                self.pre_close_line = self.tick_plot.addLine(y=pre_close, pen=pg.mkPen(pre_close_color, width=2, style=Qt.PenStyle.DashLine))
            else:
                self.pre_close_line.setValue(pre_close)
                self.pre_close_line.setPen(pg.mkPen(pre_close_color, width=2, style=Qt.PenStyle.DashLine))
                self.pre_close_line.show()

            # 2. 前日均价
            ppre_drawn = False
            if len(day_df) >= 2:
                ppre_row = day_df.iloc[-2]
                ppre_vol = ppre_row.get('volume', ppre_row.get('vol', 0))
                if ppre_vol > 0:
                    ppre_avg = ppre_row.get('amount', 0) / ppre_vol
                    # 防止前日均价过远撑爆图表，做个限制
                    y_max_temp = float(tick_df['high'].dropna().max()) if 'high' in tick_df.columns and not tick_df['high'].dropna().empty else prices.max()
                    y_min_temp = float(tick_df['low'].dropna().min()) if 'low' in tick_df.columns and not tick_df['low'].dropna().empty else prices.min()
                    max_dev = max(abs(y_max_temp - pre_close), abs(pre_close - y_min_temp))
                    
                    if abs(ppre_avg - pre_close) <= max_dev * 1.5:
                        if not hasattr(self, 'ppre_avg_line') or self.ppre_avg_line not in self.tick_plot.items:
                            self.ppre_avg_line = self.tick_plot.addLine(y=ppre_avg, pen=pg.mkPen('#00FF00', width=2, style=Qt.PenStyle.DashLine))
                        else:
                            self.ppre_avg_line.setValue(ppre_avg)
                            self.ppre_avg_line.setPen(pg.mkPen('#00FF00', width=2, style=Qt.PenStyle.DashLine))
                        self.ppre_avg_line.setVisible(True)
                        ppre_drawn = True

            # 兜底：如果没拿到 ppre 数据，隐藏线条
            if not ppre_drawn and hasattr(self, 'ppre_avg_line'):
                self.ppre_avg_line.hide()

            pct_change = (prices[-1]-pre_close)/pre_close*100 if pre_close!=0 else 0

            self.current_pre_close = pre_close # ⭐ 保存基准价供 R 键使用

            # ⭐ 使用统一的自适应方法调整视图，确保逻辑一致
            self._reset_tick_view(tick_df=tick_df, pre_close=pre_close)


            # ⭐ 构建分时图标题（显式包含当日最高/最低及其涨幅）
            y_max = getattr(self, 'tick_high_max', prices.max() if prices.size > 0 else 0)
            y_min = getattr(self, 'tick_low_min', prices.min() if prices.size > 0 else 0)
            
            high_pct = (y_max - pre_close) / pre_close * 100 if pre_close > 0 else 0
            low_pct = (y_min - pre_close) / pre_close * 100 if pre_close > 0 else 0
            
            tick_title = f"Intraday: {prices[-1]:.2f} ({pct_change:+.2f}%)  H:{y_max:.2f} ({high_pct:+.2f}%) L:{y_min:.2f} ({low_pct:+.2f}%)"
            
            # [NEW] 追加反弹不上均线压制提示到标题上
            if vwap_break_ts > 0 and prices[-1] < avg_prices[-1]:
                duration_sec = int(time.time() - vwap_break_ts)
                if duration_sec > 0:
                    tick_title += f"  |  <span style='color: #FF3333; font-weight: bold;'>⚠️ 均线压制杀跌中 ({duration_sec}s)</span>"

            # 追加监理看板信息
            if not self.df_all.empty:
                crow = None
                # 尝试多种匹配方式：原样匹配、去掉市场前缀匹配
                search_codes = [code]
                if len(code) > 6:
                    search_codes.append(code[-6:])

                for sc in search_codes:
                    if sc in self.df_all.index:
                        crow = self.df_all.loc[sc]
                        break
                    elif 'code' in self.df_all.columns:
                        mask = self.df_all['code'] == sc
                        if mask.any():
                            crow = self.df_all[mask].iloc[0]
                            break

                if crow is not None:
                    mwr = crow.get('market_win_rate', 0)
                    ls = crow.get('loss_streak', 0)
                    vwap_bias = crow.get('vwap_bias', 0)

                    # 保存数据供详情弹窗使用
                    self.current_supervision_data = {
                        'market_win_rate': mwr,
                        'loss_streak': ls,
                        'vwap_bias': vwap_bias,
                        'last_action': crow.get('last_action', ''),
                        'last_reason': crow.get('last_reason', ''),
                        'shadow_info': crow.get('shadow_info', '')
                    }
                    tick_title += f"  |  <span style='color: #FFD700; font-weight: bold;'>🛡️监理: 偏离{vwap_bias:+.1%} 胜率{mwr:.1%} 连亏{ls}</span>"
                else:
                    # 尝试自主计算
                    auto_data = self._get_autonomous_supervision_data(code)
                    if auto_data:
                        mwr = auto_data.get('market_win_rate', 0.5)
                        ls = auto_data.get('loss_streak', 0)
                        vwap_bias = auto_data.get('vwap_bias', 0)

                        # ⭐ 重点：补齐自主模式下的详情数据分配
                        has_sh = 'shadow_decision' in locals() and shadow_decision is not None
                        shadow_act = shadow_decision.get('action', 'N/A') if has_sh else 'N/A'
                        shadow_res = shadow_decision.get('reason', 'N/A') if has_sh else 'N/A'

                        self.current_supervision_data = {
                            'market_win_rate': mwr,
                            'loss_streak': ls,
                            'vwap_bias': vwap_bias,
                            'last_action': f"自主检测({shadow_act})",
                            'last_reason': shadow_res,
                            'shadow_info': 'AUTONOMOUS'
                        }
                        tick_title += f"  |  <span style='color: #FFD700; font-weight: bold;'>🛡️监理(自): 偏离{vwap_bias:+.1%} 胜率{mwr:.1%} 连亏{ls}</span>"
            else:
                # df_all 为空，直接自主计算
                auto_data = self._get_autonomous_supervision_data(code)
                if auto_data:
                    mwr = auto_data.get('market_win_rate', 0.5)
                    ls = auto_data.get('loss_streak', 0)
                    vwap_bias = auto_data.get('vwap_bias', 0)

                    has_sh = 'shadow_decision' in locals() and shadow_decision is not None
                    shadow_act = shadow_decision.get('action', 'N/A') if has_sh else 'N/A'
                    shadow_res = shadow_decision.get('reason', 'N/A') if has_sh else 'N/A'

                    self.current_supervision_data = {
                        'market_win_rate': mwr,
                        'loss_streak': ls,
                        'vwap_bias': vwap_bias,
                        'last_action': f"直接启动模式({shadow_act})",
                        'last_reason': shadow_res,
                        'shadow_info': 'DIRECT_LAUNCH'
                    }
                    tick_title += f"  |  <span style='color: #FFD700; font-weight: bold;'>🛡️监理(自): 偏离{vwap_bias:+.1%} 胜率{mwr:.1%} 连亏{ls}</span>"

            # [FIX] 更新分时图时间轴 (支持多日日期前缀)
            if hasattr(self, 'tick_axis'):
                t_list = []
                try:
                    # 1. 获取原始时间序列
                    raw_times = []
                    if hasattr(self, 'tick_times') and self.tick_times:
                        raw_times = self.tick_times
                    elif 'ticktime' in tick_df.index.names:
                        raw_times = tick_df.index.get_level_values('ticktime').tolist()
                    else:
                        raw_times = tick_df.index.tolist()

                    # 2. 转换为 DatetimeIndex 以便检测日期变化
                    ts_objs = pd.to_datetime(raw_times)
                    if len(ts_objs) > 1 and ts_objs[0].date() != ts_objs[-1].date():
                        # 多日模式：首根 K 线或日期变换时显示日期前缀
                        last_date = None
                        for t in ts_objs:
                            if t.date() != last_date:
                                t_list.append(t.strftime("%d %H:%M"))
                                last_date = t.date()
                            else:
                                t_list.append(t.strftime("%H:%M"))
                    else:
                        # 单日模式：仅显示时间
                        t_list = []
                        for t in ts_objs:
                            if hasattr(t, 'strftime'):
                                t_list.append(t.strftime("%H:%M"))
                            else:
                                t_list.append(str(t)[:5])
                except Exception as te:
                    logger.debug(f"Failed to extract extra tick times: {te}")
                    t_list = list(map(str, range(len(tick_df))))

                self.tick_axis.updateTimes(t_list)

                # [NEW] 强制显示第一个和中间均匀分布的刻度，确保开盘时间始终可见 (1.0)
                total_t = len(t_list)
                if total_t > 0:
                    # 动态估算步数，保持界面整洁 (约 6-8 个刻度)
                    step = max(1, total_t // 8)
                    ticks = []
                    for i in range(0, total_t, step):
                        ticks.append((i, t_list[i]))
                    # 确保包含最后一个数据点
                    if (total_t - 1) not in [t[0] for t in ticks]:
                        ticks.append((total_t - 1, t_list[-1]))
                    
                    self.tick_axis.setTicks([ticks, []])

            self.tick_plot.setTitle(tick_title)
            self.tick_plot.showGrid(x=False, y=True, alpha=0.5)

            # --- [UPGRADE] Intraday Tick Signals (Shadow/Realtime) ---
            # 直接在分时图上标记影子信号
            tick_signals_to_draw = []

            if tick_df is not None and not tick_df.empty and self.show_strategy_simulation:
                # 复用刚才计算好的实时影子决策
                if 'shadow_decision' in locals() and shadow_decision and shadow_decision.get('action') in ("买入", "卖出", "止损", "止盈", "ADD"):
                    y_p = float(tick_df['close'].iloc[-1])
                    idx = len(tick_df) - 1
                    tick_signals_to_draw.append(SignalPoint(
                        code=code, timestamp="TICK_LIVE", bar_index=idx, price=y_p,
                        signal_type=SignalType.BUY if '买' in shadow_decision['action'] or 'ADD' in shadow_decision['action'] else SignalType.SELL,
                        source=SignalSource.SHADOW_ENGINE,
                        reason=shadow_decision['reason'],
                        debug_info=shadow_decision.get('debug', {})
                    ))
                
                # [NEW] 提取 SBC 实时信号展示在分时图，并进行 timestamp 精确对齐
                if hasattr(self, 'all_today_sbc_signals') and getattr(self, 'all_today_sbc_signals'):
                    # 建立分时图 timestamp -> index 索引映射
                    time_to_idx = {}
                    if tick_df is not None and not tick_df.empty:
                        t_col = 'ticktime' if 'ticktime' in tick_df.columns else ('time' if 'time' in tick_df.columns else None)
                        if t_col:
                            for idx_i, t_val in enumerate(tick_df[t_col]):
                                ts_str = str(t_val)
                                time_to_idx[ts_str] = idx_i
                                if len(ts_str) >= 16: time_to_idx[ts_str[:16]] = idx_i
                                if len(ts_str) >= 19: time_to_idx[ts_str[11:19]] = idx_i
                                if len(ts_str) >= 16 and ' ' in ts_str: time_to_idx[ts_str.split(' ')[1][:5]] = idx_i

                    for sig in getattr(self, 'all_today_sbc_signals'):
                        if getattr(sig, 'is_kline', False):
                            continue # 避开 K线层投影信号
                        tick_sig = safe_deepcopy(sig)
                        s_ts = str(getattr(tick_sig, 'timestamp', ''))
                        matched_idx = -1
                        if s_ts in time_to_idx: matched_idx = time_to_idx[s_ts]
                        elif len(s_ts) >= 16 and s_ts[:16] in time_to_idx: matched_idx = time_to_idx[s_ts[:16]]
                        elif len(s_ts) >= 19 and s_ts[11:19] in time_to_idx: matched_idx = time_to_idx[s_ts[11:19]]
                        elif ' ' in s_ts and s_ts.split(' ')[1][:5] in time_to_idx: matched_idx = time_to_idx[s_ts.split(' ')[1][:5]]

                        if matched_idx != -1:
                            tick_sig.bar_index = matched_idx

                        tick_signals_to_draw.append(tick_sig)

            self.signal_overlay.update_signals(tick_signals_to_draw, target='tick')

        else:
            self.signal_overlay.clear('tick')

        # --- 绘制热点/跟单标记 ---
        self._draw_hotspot_markers(code, x_axis, day_df)
        
        # Draw Follow Lines separately (Markers are now handled by SignalOverlay)
        self._draw_follow_lines(code, day_df)
        
        self._draw_signal_annotation(code, x_axis, day_df)

        # (已移动至函数起始部分)

        # ----------------- 6. 更新实时决策面板 (Phase 7) -----------------
        if is_realtime_active and 'shadow_decision' in locals() and shadow_decision:
            action = shadow_decision.get('action', '无')
            reason = str(shadow_decision.get('reason', '运行中'))
            # 缩写替换字典，为了省空间，将冗长的策略名替换为超短的缩写
            abbrev_map = {
                "pullback_ma5": "MA5",
                "decision_engine": "DE",
                "SuddenLaunchStrategy": "Sudden",
                "StrongConsolidationStrategy": "Consol",
                "StrongPullbackMA5Strategy": "MA5",
                "strong_consolidation_strategy": "Consol",
                "supervisor": "SV"
            }
            for full_name, abbrev in abbrev_map.items():
                reason = reason.replace(full_name, abbrev)
            
            # 移除任何可能存在的换行符，确保只有一行
            reason = reason.replace("<br/>", " ").replace("\n", " ").replace("\r", "")
            
            # 限制最终的 reason 长度，如果还是超长则截断，且不允许换行
            if len(reason) > 50:
                reason = reason[:47] + "..."

            # 颜色逻辑
            color_hex = "#00FF00" if "买" in action or "ADD" in action else "#FF4444" if ("卖" in action or "止" in action) else "#CCCCCC"

            self.decision_label.setText(
                f"实时决策中心: <span style='color:{color_hex}; font-weight: bold;'>{action}</span> "
                f"<span style='color:#888; font-size: 9pt;'>(理由: {reason})</span>"
            )

            # 更新心跳状态
            current_hb = self.hb_label.text()
            self.hb_label.setText("💗" if current_hb == "💓" else "💓")

            # 同步更新监理看板
            if hasattr(self, 'current_supervision_data'):
                sd = self.current_supervision_data
                self.supervision_label.setText(
                    f"🛡️ 流程监理: <span style='color:#FFD700;'>偏离{sd['vwap_bias']:+.1%} | "
                    f"胜率{sd['market_win_rate']:.1%} | 连亏{sd['loss_streak']}</span>"
                )
        else:
            self.decision_label.setText("实时决策中心: <span style='color:#666;'>未开启实时监控或等待信号...</span>")
            self.supervision_label.setText("🛡️ 流程监理: <span style='color:#666;'>就绪</span>")
            self.hb_label.setText("💤")
            
        # ----------------- 7. 更新顶部 MA / BOLL / REV 指标显示 -----------------
        self._update_ma_legend()

        # 联动更新综合简报窗口内容（如果打开的话）
        if hasattr(self, '_briefing_dlg') and self._briefing_dlg is not None:
            try:
                if self._briefing_dlg.isVisible():
                    self._update_briefing_content(self._briefing_dlg)
            except RuntimeError:
                pass
        
    def _update_plot_title(self, code, day_df, tick_df):
        """仅更新 K 线图基础信息（代码、名称、排名、板块等） - 极限性能版"""
        if not hasattr(self, 'kline_plot'):
            return

        # 1. 快速检查代码基本信息 (从缓存获取)
        info = self.code_info_map.get(code)
        if info is None and len(code) > 6:
            info = self.code_info_map.get(code[-6:])
        if info is None:
            info = {}

        # 2. 构建主标题 (只有在 info/code 改变或强制更新时才重新构建)
        # 使用 tuple 作为缓存键提高效率
        cache_key = (code, info.get('name'), info.get('Rank'), info.get('percent'), self.resample)
        main_title = getattr(self, "_cached_main_title_str", "")
        
        if getattr(self, "_last_title_cache_key", None) != cache_key:
            title_parts = [code]
            for k, fmt in [('name', '{}'), ('Rank', 'Rank: {}'), ('percent', '{:+.2f}%'),
                           ('win', 'win: {}'), ('slope', 'slope: {:.1f}%'), ('volume', 'vol: {:.1f}')]:
                v = info.get(k)
                if v is not None:
                    title_parts.append(fmt.format(v))

            main_title = " | ".join(title_parts)
            self._cached_main_title_str = main_title
            self._last_title_cache_key = cache_key

        # 3. 获取板块信息 (category)
        category_text = getattr(self, "_cached_category_text", "")
        if self._last_rendered_code != code:
            category_text = ""
            if not self.df_all.empty:
                # 提前进行 numpy 掩码查找比 iterrows 快
                if code in self.df_all.index:
                    crow = self.df_all.loc[code]
                else:
                    sc = code[-6:] if len(code) > 6 else code
                    if sc in self.df_all.index:
                        crow = self.df_all.loc[sc]
                    else:
                        # [FIX] 增加列存在性校验，防止 KeyError: 'code'
                        if 'code' in self.df_all.columns:
                            mask = self.df_all['code'].to_numpy() == sc
                            idx = np.flatnonzero(mask)
                            crow = self.df_all.iloc[idx[-1]] if len(idx) > 0 else None
                        else:
                            crow = None
                
                if crow is not None:
                    raw_cat = crow.get('category', '')
                    if pd.notna(raw_cat) and str(raw_cat).lower() != 'nan':
                        cats = [c.strip() for c in str(raw_cat).split(';') if c.strip() and c.strip() != '0']
                        if cats:
                            category_text = " | ".join(cats[:5])
            
            self._cached_category_text = category_text
            self._last_rendered_code = code

        # 4. 组合最终标题并设置
        full_title = f"{main_title}\n<span style='color: #FFCC00; font-size: 10pt;'>{category_text}</span>" if category_text else main_title
        if getattr(self, 'cb_slice_enable', None) and self.cb_slice_enable.isChecked():
            slice_date_str = self.date_cutoff_edit.date().toString("yyyy-MM-dd")
            full_title = f"<span style='color: #ff5555; font-weight: bold;'>[⏱️历史: {slice_date_str}]</span> " + full_title
        
        # # 👑 动态对齐：如果在 Re-entry 历史回测中检测到了最佳/适合的分支策略，在标题最显眼位置展现！
        # code_clean_t = code.strip()
        # for icon in ['🔴', '🟢', '📊', '⚠️']:
        #     code_clean_t = code_clean_t.replace(icon, '').strip()
            
        # best_branch = getattr(self, 'reentry_backtest_best_branch', {}).get(code_clean_t)
        # if best_branch:
        #     branch_info = f" | <span style='color: #00FFCC; font-weight: bold;'>[{best_branch}]</span>"
        #     if "\n" in full_title:
        #         parts = full_title.split("\n")
        #         parts[0] = parts[0] + branch_info
        #         full_title = "\n".join(parts)
        #     else:
        #         full_title = full_title + branch_info
        
        if getattr(self, "_last_full_title", "") != full_title:
            self.kline_plot.setTitle(full_title)
            self._last_full_title = full_title

    def _on_title_double_clicked(self, ev):
        """双击标题复制板块信息 (category_text)"""
        category_text = getattr(self, "_cached_category_text", "")
        if category_text:
            try:
                # 分割板块文本，找到用户可能点击的那一个
                categories = [c.strip() for c in category_text.split("|")]
                target_copy = category_text # 默认
                
                # 尝试通过点击位置估算点击了哪个词
                if hasattr(ev, 'pos') and hasattr(self, 'kline_plot') and hasattr(self.kline_plot, 'titleLabel'):
                    label_item = self.kline_plot.titleLabel
                    text_item = label_item.item
                    
                    if text_item and hasattr(text_item, 'document'):
                        # 将坐标映射到 QTextItem 内
                        pos_in_text = label_item.mapToItem(text_item, ev.pos())
                        
                        doc = text_item.document()
                        layout = doc.documentLayout()
                        hit_idx = layout.hitTest(pos_in_text, Qt.HitTestAccuracy.FuzzyHit)
                        plain_text = doc.toPlainText()
                        
                        if 0 <= hit_idx < len(plain_text) and len(plain_text) > 0:
                            # 终极修复：不再手工算左右边界（防各种隐藏字符、换行越位）
                            # 直接暴力查找各版块词在 plain_text 中的绝对坐标区间
                            best_match = None
                            min_dist = 9999
                            for cat in categories:
                                start_idx = 0
                                while True:
                                    idx = plain_text.find(cat, start_idx)
                                    if idx == -1:
                                        break
                                    end_idx = idx + len(cat)
                                    
                                    # 放宽容差：前后3个字符内都算作点击了这个板块（包含 | 的距离）
                                    if idx - 3 <= hit_idx <= end_idx + 3:
                                        # 计算距离
                                        dist = 0 if idx <= hit_idx <= end_idx else min(abs(idx - hit_idx), abs(end_idx - hit_idx))
                                        if dist < min_dist:
                                            min_dist = dist
                                            best_match = cat
                                    start_idx = idx + len(cat)
                            
                            if best_match:
                                target_copy = best_match

                clipboard = QApplication.clipboard()
                clipboard.setText(target_copy)
                logger.info(f"✅ 已复制特定板块信息到剪贴板: {target_copy}")
                # 使用状态栏反馈（如果存在）
                if hasattr(self, 'statusBar') and self.statusBar():
                    self.statusBar().showMessage(f"已复制板块: {target_copy}", 3000)
            except Exception as e:
                logger.error(f"复制板块信息失败: {e}")
        ev.accept()

    def _refresh_sensing_bar(self, code):
        """刷新分时图标题中的监理看板（避免刷新 K 线标题导致布局抖动）"""
        if not hasattr(self, 'tick_plot'):
            return

        # 1. 获取基础分时信息
        # 尝试从之前的标题中恢复基础部分，或者简单重构
        base_title = self.tick_plot.titleLabel.text
        if "🛡️监理" in base_title:
            # 剥离旧的监理部分
            base_title = base_title.split("  |  <span")[0]

        # 2. 追加最新的监理看板信息
        sensing_parts = []
        if not self.df_all.empty:
            crow = None
            search_codes = [code]
            if len(code) > 6:
                search_codes.append(code[-6:])

            for sc in search_codes:
                if sc in self.df_all.index:
                    crow = self.df_all.loc[sc]
                    break
                elif 'code' in self.df_all.columns:
                    mask = self.df_all['code'] == sc
                    if mask.any():
                        crow = self.df_all[mask].iloc[0]
                        break

            if crow is not None:
                mwr = crow.get('market_win_rate', 0)
                ls = crow.get('loss_streak', 0)
                vwap_bias = crow.get('vwap_bias', 0)
                sensing_parts.append(f"🛡️监理: 偏离{vwap_bias:+.1%} 胜率{mwr:.1%} 连亏{ls}")
            else:
                # ⭐ 备选方案：尝试自主计算（脱离主程序推送）
                auto_data = self._get_autonomous_supervision_data(code)
                if auto_data:
                    mwr = auto_data.get('market_win_rate', 0.5)
                    ls = auto_data.get('loss_streak', 0)
                    vwap_bias = auto_data.get('vwap_bias', 0)
                    sensing_parts.append(f"🛡️监理(自): 偏离{vwap_bias:+.1%} 胜率{mwr:.1%} 连亏{ls}")

        # [NEW] 实时决策信息显示
        decision_html = ""
        if hasattr(self, 'last_shadow_decision') and self.last_shadow_decision:
            d = self.last_shadow_decision
            action = d.get('action', '')
            reason = d.get('reason', '')
            if action:
                color = "#FF4500" if "买" in action or "ADD" in action else "#00CED1"
                decision_html = f"  |  🚀策略: <span style='color: {color}; font-weight: bold; font-size: 14pt;'>{action}</span> <span style='color: #AAA; font-size: 10pt;'>({reason})</span>"

        if sensing_parts:
            sensing_html = " ".join(sensing_parts)
            new_title = f"{base_title}  |  <span style='color: #FFD700; font-weight: bold;'>{sensing_html}</span>{decision_html}"
            self.tick_plot.setTitle(new_title)

    def _get_autonomous_supervision_data(self, code):
        """自主计算并获取监理数据（胜率、连亏、偏离度）"""
        try:
            # 1. 从数据库读取胜率和连亏
            mwr = self.logger.get_market_sentiment(days=10)
            ls = self.logger.get_consecutive_losses(code, days=15)

            # 2. 计算偏离度 (VWAP Bias)
            vwap_bias = 0
            if hasattr(self, 'tick_df') and not self.tick_df.empty:
                tick = self.tick_df
                if 'amount' in tick.columns and 'volume' in tick.columns:
                    cum_amount = tick['amount'].cumsum().iloc[-1]
                    cum_vol = tick['volume'].cumsum().iloc[-1]
                    if cum_vol > 0:
                        vwap = cum_amount / cum_vol
                        # 优先使用 close, 其次 trade, 最后 price
                        price_col = 'close' if 'close' in tick.columns else ('trade' if 'trade' in tick.columns else 'price')
                        current_price = tick[price_col].iloc[-1] if price_col in tick.columns else 0
                        if current_price > 0:
                            vwap_bias = (current_price - vwap) / vwap
            return {
                'market_win_rate': mwr,
                'loss_streak': ls,
                'vwap_bias': vwap_bias
            }
        except Exception as e:
            logger.debug(f"Autonomous supervision failed for {code}: {e}")
            return None


    def _run_realtime_strategy(self, code, day_df, tick_df):
        """
        [DEEP INTEGRATION v2] 实时策略决策
        直接调用 StrategyController 提供的实时决策接口
        """
        try:
            if day_df is None or day_df.empty or tick_df.empty:
                return None

            # 1. 准备行情行 (row)
            last_tick = tick_df.iloc[-1]
            # 优先使用 close, 其次 trade, 最后 price
            price_col = 'close' if 'close' in tick_df.columns else ('trade' if 'trade' in tick_df.columns else 'price')
            current_price = float(last_tick.get(price_col, last_tick.get('close', last_tick.get('trade', 0))))
            
            # 成交量：优先 vol, 其次 volume（注意：某些数据源 volume 是量比，vol 是成交量）
            vol_col = 'vol' if 'vol' in tick_df.columns else 'volume'
            # 成交额：优先 amount, 其次用 vol * close 估算
            amount_val = float(last_tick.get('amount', 0))
            if amount_val == 0 and vol_col in tick_df.columns and price_col in tick_df.columns:
                amount_val = float(tick_df[vol_col].sum() * current_price)
            
            vol_val = float(last_tick.get(vol_col, last_tick.get('vol', last_tick.get('volume', 0))))
            
            # 计算 nclose（均价）
            if vol_col in tick_df.columns and 'amount' in tick_df.columns:
                vol_sum = tick_df[vol_col].sum()
                nclose_val = float(tick_df['amount'].sum() / vol_sum) if vol_sum > 0 else current_price
            else:
                nclose_val = current_price
                
            row = {
                'code': code,
                'trade': current_price,
                'high': float(tick_df[price_col].max()) if price_col in tick_df.columns else current_price,
                'low': float(tick_df[price_col].min()) if price_col in tick_df.columns else current_price,
                'open': float(tick_df[price_col].iloc[0]) if price_col in tick_df.columns else current_price,
                'ratio': float(last_tick.get('ratio', last_tick.get('volume', 0))),  # volume 可能是量比
                'volume': vol_val,
                'amount': amount_val,
                'ma5d': float(day_df['close'].rolling(5).mean().iloc[-1]),
                'ma10d': float(day_df['close'].rolling(10).mean().iloc[-1]),
                'ma20d': float(day_df['close'].rolling(20).mean().iloc[-1]),
                'ma60d': float(day_df['close'].rolling(60).mean().iloc[-1]),
                'nclose': nclose_val
            }

            # 2. 准备快照 (snapshot)
            snapshot = {
                'last_close': float(day_df['close'].iloc[-2] if len(day_df) > 1 else day_df['close'].iloc[-1]),
                'market_win_rate': float(self.logger.get_market_sentiment(days=5)),
                'loss_streak': int(self.logger.get_consecutive_losses(code, days=10)),
                'highest_today': float(tick_df[price_col].max()) if price_col in tick_df.columns else current_price
            }

            # 3. 运行控制器评估
            decision = self.strategy_controller.get_realtime_decision(code, row, snapshot)
            return decision

        except Exception as e:
            logger.error(f"Realtime strategy evaluation failed: {e}")
            import traceback
            traceback.print_exc()
            return None

    def _run_strategy_simulation_new50(self, code, day_df, n_rows=50) -> list[SignalPoint]:
        """
        [极限性能版 v2] 历史策略模拟（保持结果一致）
        """
        try:
            if day_df is None or len(day_df) < 10:
                return []

            # --- slice 不 copy ---
            _df = day_df if n_rows == 0 else day_df.iloc[-n_rows:]

            cols = _df.columns
            col_idx_map = {c: i for i, c in enumerate(cols)}

            target_cols = (
                'ma5d','ma10d','ma20d','ma60d',
                'lastp1d','lastv1d',
                'macddif','macddea','macd',
                'rsi','upper','cycle_stage'
            )

            # --- df_all 回填 ---
            if not self.df_all.empty:

                if code in self.df_all.index:
                    stock_row = self.df_all.loc[code]
                else:
                    # [FIX] 增加列存在性校验
                    if 'code' in self.df_all.columns:
                        codes = self.df_all['code'].to_numpy()
                        idx = np.flatnonzero(codes == code)
                        stock_row = self.df_all.iloc[idx[-1]] if idx.size else None
                    else:
                        stock_row = None

                if stock_row is not None:

                    values = _df.values
                    last_row = values[-1]

                    row_values = stock_row.values
                    row_cols = stock_row.index

                    # 提前构建 set 加速判断
                    row_col_set = set(row_cols)

                    for col in target_cols:
                        if col in col_idx_map and col in row_col_set:
                            v = stock_row[col]
                            if pd.notnull(v):
                                last_row[col_idx_map[col]] = v

            # --- 策略计算 ---
            # with timed_ctx("evaluate_historical_signals", warn_ms=30):
            signals = self.strategy_controller.evaluate_historical_signals(code, _df)

            # --- bar_index 偏移 ---
            if n_rows and len(day_df) > n_rows:
                offset = len(day_df) - n_rows
                for sig in signals:
                    sig.bar_index += offset

            return signals

        except Exception:
            logger.exception(f"Strategy simulation failed for {code}")
            return []

    def _run_strategy_simulation_new50_slow(self, code, day_df, n_rows=50) -> list[SignalPoint]:
        """
        [极限性能版] 历史策略模拟（保持顺序，高速，最近 N 行）
        """
        try:
            if day_df is None or len(day_df) < 10:
                return []

            # --- 只保留最近 n_rows 行 ---
            if n_rows == 0:
                _df = day_df.copy()
            else:
                _df = day_df.iloc[-n_rows:].copy()
            cols = _df.columns.tolist()

            target_cols = ['ma5d', 'ma10d', 'ma20d', 'ma60d', 'lastp1d', 'lastv1d', 'macddif', 'macddea', 'macd', 'rsi', 'upper','cycle_stage']
            target_cols = [c for c in target_cols if c in cols]

            # --- 快速从 df_all 回填最新指标（只最后一行） ---
            if not self.df_all.empty:
                # 如果 df_all 已经以 code 为索引，直接 loc 获取
                if code in self.df_all.index:
                    stock_row = self.df_all.loc[code]
                else:
                    # [FIX] 增加列存在性校验
                    stock_row = None
                    if 'code' in self.df_all.columns:
                        mask = self.df_all['code'].to_numpy() == code
                        idx = np.flatnonzero(mask)
                        stock_row = self.df_all.iloc[idx[-1]] if len(idx) > 0 else None

                if stock_row is not None:
                    _df_values = _df.values
                    col_idx_map = {c:i for i,c in enumerate(cols)}
                    for col in target_cols:
                        if col in stock_row and pd.notnull(stock_row[col]):
                            _df_values[-1, col_idx_map[col]] = stock_row[col]
                    _df.iloc[:,:] = _df_values

            # --- 调用策略控制器 ---
            signals = self.strategy_controller.evaluate_historical_signals(code, _df)
            
            # --- 修正 bar_index 偏移：信号索引需对应原始 day_df ---
            if n_rows > 0 and len(day_df) > n_rows:
                offset = len(day_df) - n_rows
                for sig in signals:
                    sig.bar_index += offset
            
            return signals

        except Exception as e:
            logger.error(f"Strategy simulation failed for {code}: {e}", exc_info=True)
            return []



    def _run_strategy_simulation(self, code, day_df) -> list[SignalPoint]:
        """
        [DEEP INTEGRATION v2] 历史策略模拟
        直接调用 StrategyController 封装的完整策略规则
        """
        try:
            if day_df is None or len(day_df) < 10:
                return []

            # ⭐ 数据增强：如果 day_df 缺失指标，尝试从 df_all 回填最新的实时指标
            # 这样即使 K 线图加载的是基础 OHLC，也能利用推送池里的实时计算结果
            _df = day_df.copy()
            if 'ma5d' not in _df.columns and not self.df_all.empty:
                # 尝试从 df_all 获取当前股票的行
                stock_row = pd.DataFrame()
                if code in self.df_all.index:
                    stock_row = self.df_all.loc[[code]]
                elif 'code' in self.df_all.columns:
                    stock_row = self.df_all[self.df_all['code'] == code]

                if not stock_row.empty:
                    # 将 df_all 中的指标值更新到最新的一行
                    target_cols = ['ma5d', 'ma10d', 'ma20d', 'ma60d', 'lastp1d', 'lastv1d', 'macddif', 'macddea', 'macd', 'rsi', 'upper','cycle_stage']
                    for col in target_cols:
                        if col in stock_row.columns:
                            val = stock_row[col].iloc[0]
                            if pd.notnull(val):
                                # 仅更新最后一行，或者根据需要扩散（策略回放通常需要历史指标，这里仅作最新数据同步）
                                _df.loc[_df.index[-1], col] = val

            # 1. 调用统一控制器获取信号点
            signals = self.strategy_controller.evaluate_historical_signals(code, _df)
            return signals

        except Exception as e:
            logger.error(f"Strategy simulation failed for {code}: {e}", exc_info=True)
            return []

    def _init_filter_toolbar(self):
        # 查找或创建 Filter Action
        actions = self.toolbar.actions()
        has_filter = any(a.text() == "Filter" for a in actions)
        if not has_filter:
            filter_action = self.toolbar.addAction("Filter")
            filter_action.setCheckable(True)
            filter_action.triggered.connect(self.toggle_filter_panel)
            self.filter_action = filter_action

    def _init_filter_state(self):
        # 默认逻辑状态
        is_visible = not getattr(self, 'is_filter_collapsed', False)
        sizes = self.main_splitter.sizes()
        if is_visible:
            # 当前是“展开态”，需要构造一个“关闭态快照”
            self._filter_closed_sizes = [
                sizes[0] + sizes[2],
                sizes[1],
                0
            ]
        else:
            # 当前已经是关闭态
            self._filter_closed_sizes = sizes.copy()
        logger.debug(f'_filter_closed_sizes: {self._filter_closed_sizes} is_visible:{is_visible}')

    def on_main_splitter_moved(self, pos, index):
        """当 Splitter 被拖动时，实时同步 Filter 按钮状态"""
        # 只有当拖动的是右侧分割条 (index=2 ? check logic)
        # Splitter valid indices for moved signal are 1..count-1. 
        # For 3 widgets (0,1,2), moving the right handle is usually index 2 (between 1 and 2).
        
        sizes = self.main_splitter.sizes()
        if len(sizes) >= 3:
            filter_width = sizes[2]
            
            # 判断是否处于折叠状态
            is_collapsed = (filter_width <= 0)
            self.is_filter_collapsed = is_collapsed
            
            # 1. 更新 Toolbar Action
            if hasattr(self, 'filter_action'):
                self.filter_action.blockSignals(True)
                self.filter_action.setChecked(not is_collapsed)
                self.filter_action.blockSignals(False)
                
            # 2. 更新 Toggle 按钮图标
            if hasattr(self, 'toggle_filter_btn'):
                btn_text = "◀" if is_collapsed else "▶"
                self.toggle_filter_btn.setText(btn_text)
                tooltip = "展开筛选面板" if is_collapsed else "收起筛选面板"
                self.toggle_filter_btn.setToolTip(tooltip)

        # ⭐ [NEW] 当拖动 Splitter 时也需要触发 K 线视图重置，以自适应新尺寸
        if hasattr(self, 'day_df') and not self.day_df.empty:
            # 使用频率限制/简单延迟防抖，避免拖动时过于卡顿
            if not hasattr(self, '_splitter_reset_timer'):
                from PyQt6.QtCore import QTimer
                self._splitter_reset_timer = QTimer(self)
                self._splitter_reset_timer.setSingleShot(True)
                self._splitter_reset_timer.timeout.connect(lambda: self._reset_kline_view(force=True))
            
    # ---------------------------------------------------------
    # ⏱️ 历史切片全图回溯核心功能实现 (SSOT)
    # ---------------------------------------------------------
    def _show_slice_calendar_popup(self):
        """弹出历史切片下拉日历浮窗 (支持日历点选与快捷日期)"""
        if not hasattr(self, 'calendar_popup') or not hasattr(self, 'btn_slice_calendar'):
            return
        raw_df = getattr(self, 'raw_day_df', None)
        if raw_df is None or raw_df.empty:
            raw_df = getattr(self, 'day_df', None)
        
        recent_dates = []
        if raw_df is not None and not raw_df.empty:
            all_dates = sorted(list(set([str(d).split()[0] for d in raw_df.index])))
            recent_dates = all_dates[::-1][1:6] # 取最近 5 个交易日供快捷点选
            
        cur_date_str = self.date_cutoff_edit.date().toString("yyyy-MM-dd") if hasattr(self, 'date_cutoff_edit') else ""
        self.calendar_popup.show_under(self.btn_slice_calendar, cur_date_str, recent_dates)

    def _on_popup_date_selected(self, date_str: str):
        """从日历浮窗选定历史日期：自动开启切片并触发毫秒级重绘"""
        if not hasattr(self, 'date_cutoff_edit'):
            return
        qdate = QDate.fromString(date_str, "yyyy-MM-dd")
        if qdate.isValid():
            self.date_cutoff_edit.setDate(qdate)
            if hasattr(self, 'cb_slice_enable') and not self.cb_slice_enable.isChecked():
                self.cb_slice_enable.setChecked(True)
            else:
                self._apply_history_slice()

    def _on_history_slice_toggled(self, checked: bool):
        """切片复选框状态改变：开启或关闭历史数据切片截断"""
        if checked:
            self.cb_slice_enable.setStyleSheet("QCheckBox { color: #ff5555; font-size: 8.5pt; font-weight: bold; } QCheckBox::indicator { width: 12px; height: 12px; }")
            self.cb_slice_enable.setText("(开)")
        else:
            self.cb_slice_enable.setStyleSheet("QCheckBox { color: #00ffcc; font-size: 8.5pt; font-weight: bold; } QCheckBox::indicator { width: 12px; height: 12px; }")
            self.cb_slice_enable.setText("")
        self._apply_history_slice()

    def _on_slice_date_changed(self, qdate):
        """日期控件改变：如果处于切片状态则即时重绘"""
        if hasattr(self, 'cb_slice_enable') and self.cb_slice_enable.isChecked():
            self._apply_history_slice()

    def _on_slice_prev_clicked(self):
        """回退到上一个交易日 (快捷倒带)"""
        raw_df = getattr(self, 'raw_day_df', None)
        if raw_df is None or raw_df.empty:
            raw_df = getattr(self, 'day_df', None)
        if raw_df is None or raw_df.empty:
            return

        cur_date_str = self.date_cutoff_edit.date().toString("yyyy-MM-dd")
        all_dates = sorted(list(set([str(d).split()[0] for d in raw_df.index])))
        prev_dates = [d for d in all_dates if d < cur_date_str]
        
        if prev_dates:
            target_date_str = prev_dates[-1]
            qdate = QDate.fromString(target_date_str, "yyyy-MM-dd")
            self.date_cutoff_edit.setDate(qdate)
            if hasattr(self, 'cb_slice_enable') and not self.cb_slice_enable.isChecked():
                self.cb_slice_enable.setChecked(True)
            else:
                self._apply_history_slice()
        else:
            logger.info("[HistorySlice] 已经到达最早历史交易日，无法再倒退")

    def _on_slice_next_clicked(self):
        """前进到下一个交易日 (快捷快进)"""
        raw_df = getattr(self, 'raw_day_df', None)
        if raw_df is None or raw_df.empty:
            raw_df = getattr(self, 'day_df', None)
        if raw_df is None or raw_df.empty:
            return

        cur_date_str = self.date_cutoff_edit.date().toString("yyyy-MM-dd")
        all_dates = sorted(list(set([str(d).split()[0] for d in raw_df.index])))
        next_dates = [d for d in all_dates if d > cur_date_str]
        
        if next_dates:
            target_date_str = next_dates[0]
            qdate = QDate.fromString(target_date_str, "yyyy-MM-dd")
            self.date_cutoff_edit.setDate(qdate)
            if hasattr(self, 'cb_slice_enable') and not self.cb_slice_enable.isChecked():
                self.cb_slice_enable.setChecked(True)
            else:
                self._apply_history_slice()
        else:
            logger.info("[HistorySlice] 已经到达最新交易日")
            if hasattr(self, 'cb_slice_enable') and self.cb_slice_enable.isChecked():
                self.cb_slice_enable.setChecked(False)

    def _on_slice_reset_clicked(self):
        """恢复全量实时最新数据 (一键清除切片)"""
        raw_df = getattr(self, 'raw_day_df', None)
        if raw_df is not None and not raw_df.empty:
            latest_date_str = str(raw_df.index[-1]).split()[0]
            self.date_cutoff_edit.blockSignals(True)
            self.date_cutoff_edit.setDate(QDate.fromString(latest_date_str, "yyyy-MM-dd"))
            self.date_cutoff_edit.blockSignals(False)
        if hasattr(self, 'cb_slice_enable') and self.cb_slice_enable.isChecked():
            self.cb_slice_enable.setChecked(False)
        else:
            self._apply_history_slice()

    def _apply_history_slice(self):
        """执行历史切片重绘：截断数据截止选定日期，基于当时数据重算并渲染全部指标与支撑通道"""
        raw_df = getattr(self, 'raw_day_df', None)
        if raw_df is None or raw_df.empty:
            raw_df = getattr(self, 'day_df', None)
        if raw_df is None or raw_df.empty:
            return

        is_sliced = hasattr(self, 'cb_slice_enable') and self.cb_slice_enable.isChecked()
        latest_date_str = str(raw_df.index[-1]).split()[0]

        if not is_sliced:
            # 恢复全量数据
            self.day_df = raw_df.copy()
            effective_tick_df = getattr(self, 'tick_df', None)
        else:
            cutoff_date = self.date_cutoff_edit.date().toString("yyyy-MM-dd")
            # 截取截止历史日期的子集
            sliced = raw_df[raw_df.index <= cutoff_date]
            if len(sliced) < 5:
                logger.warning(f"[HistorySlice] 选定日期 {cutoff_date} 数据过少 ({len(sliced)} 根)，保留至少 5 根以供通道计算")
                sliced = raw_df.iloc[:min(len(raw_df), 5)]
            self.day_df = sliced.copy()
            # 历史回溯模式下，只有当日期是最新一天时才融合今日实时 tick
            if cutoff_date >= latest_date_str:
                effective_tick_df = getattr(self, 'tick_df', None)
            else:
                effective_tick_df = None

        # 动态同步日历按钮文本与悬浮条外观
        if hasattr(self, 'btn_slice_calendar'):
            if is_sliced:
                cutoff_str = self.date_cutoff_edit.date().toString("MM-dd")
                self.btn_slice_calendar.setText(f"📅{cutoff_str}")
                self.btn_slice_calendar.setStyleSheet("QPushButton { background-color: #4a2020; color: #ff9999; border: 1px solid #ff5555; border-radius: 3px; font-size: 8pt; padding: 1px 4px; font-weight: bold; } QPushButton:hover { background-color: #5e2828; border-color: #ff7777; color: #ffffff; }")
            else:
                self.btn_slice_calendar.setText("📅")
                self.btn_slice_calendar.setStyleSheet("QPushButton { background-color: #2e2e36; color: #ffffaa; border: 1px solid #44444f; border-radius: 3px; font-size: 8pt; padding: 1px 4px; } QPushButton:hover { background-color: #3e3e4a; border-color: #00ffcc; color: #ffffff; }")
        
        if hasattr(self, 'slice_floating_bar') and self.slice_floating_bar:
            self.slice_floating_bar._update_style(is_sliced=is_sliced, is_hovered=self.slice_floating_bar.underMouse())
            self.slice_floating_bar.adjustSize()
            self.slice_floating_bar.reposition()

        code = getattr(self, 'current_code', '')
        if code:
            self._refresh_stock_signal_cache(code)
            self._update_plot_title(code, self.day_df, effective_tick_df)
            self.render_charts(code, self.day_df, effective_tick_df, force=True)

    def _on_toggle_filter_clicked(self):
        """处理面板上的 Toggle 按钮点击"""
        # 获取当前状态
        sizes = self.main_splitter.sizes()
        if len(sizes) < 3: return
        
        is_collapsed = (sizes[2] <= 0)
        # 如果当前是折叠的，点击意味着展开 -> checked=True
        # 如果当前是展开的，点击意味着折叠 -> checked=False
        target_state = is_collapsed 
        
        self.toggle_filter_panel(target_state)

    def toggle_filter_panel(self, checked=False):
        """⭐ [UI OPTIMIZATION] 内部平移方案：开启 Filter 时压缩左侧列表，确保 K 线图不被挤压，且窗口不漂移"""
        # 1. 记录当前所有面板的宽度 [Table, Charts, Filter]
        sizes = self.main_splitter.sizes()
        is_visible = sizes[2] > 0

        if checked and not is_visible:
            # ⭐ 核心修复：记录关闭状态的原始 sizes
            self._filter_closed_sizes = sizes.copy()
        # 2. 记录当前可见性状态
        # is_presently_visible = self.filter_panel.isVisible()
        is_presently_visible = True if sizes[2] > 0 else False
        
        # 3. 确定 Filter 目标宽度 (若当前尺寸太小则设个保底值)
        # 如果即将开启
        if checked and not is_presently_visible:
            # target_f_width = 160
            # #尝试从历史配置获取用户习惯的宽度
            # try:
            #     # config_file = os.path.join(os.path.dirname(__file__), "visualizer_layout.json")
            #     config_file = visualizer_config
            #     if os.path.exists(config_file):
            #         with open(config_file, 'r', encoding='utf-8') as f:
            #             config = json.load(f)
            #             s_sizes = config.get('splitter_sizes', [])
            #             if len(s_sizes) == 3 and s_sizes[2] > 50:
            #                 target_f_width = s_sizes[2]
            # except Exception:
            #     pass

            # # 逻辑：从左侧列表(sizes[0])中借用宽度给右侧 Filter(sizes[2])
            # # 确保 K 线区域(sizes[1]) 宽度几乎不变
            # if sizes[0] > target_f_width + 100:
            #     new_sizes = [sizes[0] - target_f_width, sizes[1], target_f_width]
            # else:
            #     # 若列表太窄，则列表保留 100，剩余从图表扣
            #     available_from_table = max(0, sizes[0] - 100)
            #     from_charts = target_f_width - available_from_table
            #     new_sizes = [100, max(100, sizes[1] - from_charts), target_f_width]
            # self.main_splitter.setSizes(new_sizes)

            target_f_width = 160
            try:
                # config_file = os.path.join(os.path.dirname(__file__), "visualizer_layout.json")
                config_file = visualizer_config
                if os.path.exists(config_file):
                    with open(config_file, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                        s_sizes = config.get('splitter_sizes', [])
                        if len(s_sizes) == 3 and s_sizes[2] > 50:
                            target_f_width = s_sizes[2]
            except Exception:
                pass
            base = self._filter_closed_sizes
            # 从 table 借，不动 chart
            borrow = min(target_f_width, max(0, base[0] - 100))
            new_sizes = [
                base[0] - borrow,
                base[1],
                borrow
            ]
            self._close_auto_size()

            # self.filter_tree.setMinimumWidth(150)
            # self.filter_tree.setMaximumWidth(400)  # 根据你期望的最大宽度

            self.main_splitter.setSizes(new_sizes)
            self.load_history_filters()
            self._open_auto_size()
            logger.debug(f'new_sizes set : {new_sizes} base:{base} now:{self.main_splitter.sizes()}')
        elif not checked:
            if is_visible:
                if hasattr(self, '_filter_closed_sizes'):
                    self.main_splitter.setSizes(self._filter_closed_sizes)
                else:
                    sizes = self.main_splitter.sizes()
                    table_width = sizes[0] + sizes[2]  # 把 Filter 宽度加回 Table
                    chart_width = sizes[1]
                    filter_width = 0
                    self.main_splitter.setSizes([table_width, chart_width, filter_width])

        # elif not checked and is_presently_visible:
        #     # --- 动作：关闭 Filter ---
        #     # 逻辑：把 Filter 回收的宽度全部还给左侧列表，不影响 K 线图宽度
        #     f_w = sizes[2]
        #     new_sizes = [sizes[0] + f_w, sizes[1], 0]
        #     self.main_splitter.setSizes(new_sizes)
            # self.collapse_filter()
        
        # ⭐ [FIX] 面板切换后，延迟重置 K 线视图边距，确保最新数据不被遮挡
        # 使用双重延迟：50ms 等待 splitter 初步重排，150ms 等待渲染完成
        if hasattr(self, 'day_df') and not self.day_df.empty:
            from PyQt6.QtCore import QTimer
            def _delayed_reset():
                # ⭐ 传入当前 splitter 的准确宽度，确保计算结果立即可靠
                sizes = self.main_splitter.sizes()
                tw = sizes[1] if len(sizes) >= 2 else None
                self._reset_kline_view(df=self.day_df, force=True, target_width=tw)
            
            # 第一次延迟：等待 splitter 布局初始反应
            QTimer.singleShot(20, _delayed_reset)
            # 第二次延迟：确保布局完全稳定（比如动画结束或系统重排）
            QTimer.singleShot(150, _delayed_reset)


    def open_history_manager(self):
        try:
            import history_manager
            import multiprocessing
            import win32gui
            import win32con
            
            # --- 1. 优先尝试查找并置顶现有窗口 ---
            found_hwnd = None
            def check_window(hwnd, extra):
                nonlocal found_hwnd
                if win32gui.IsWindowVisible(hwnd):
                    title = win32gui.GetWindowText(hwnd)
                    if "Query History Manager" in title:
                        found_hwnd = hwnd
                        return False # Stop enumerating
                return True
                
            try:
                win32gui.EnumWindows(check_window, None)
            except Exception as e:
                logger.warning(f"Error enumerating windows: {e}")

            if found_hwnd:
                logger.info("History Manager window found, bringing to front.")
                try:
                    # 恢复最小化窗口
                    if win32gui.IsIconic(found_hwnd):
                        win32gui.ShowWindow(found_hwnd, win32con.SW_RESTORE)
                    else:
                        win32gui.ShowWindow(found_hwnd, win32con.SW_SHOW)
                    
                    # 尝试置顶
                    win32gui.SetForegroundWindow(found_hwnd)
                except Exception as e:
                    logger.warning(f"Failed to bring window to front: {e}")
                    # 有时 SetForegroundWindow 会因权限问题失败，尝试 AttachThreadInput 方法 (虽然有点复杂，先试简单的)
                    pass
                return

            # --- 2. 窗口未找到，检查进程状态 ---
            # 如果进程活着但没窗口，说明正在启动中，不要重复启动
            if hasattr(self, 'history_manager_process') and self.history_manager_process and self.history_manager_process.is_alive():
                logger.info("History Manager process is running (startup phase), please wait...")
                return

            # --- 3. 启动新进程 ---
            logger.info("Launching History Manager...")
            self.history_manager_process = multiprocessing.Process(target=history_manager.run_manager_process, kwargs={'df_all': getattr(self, 'df_all', None)})
            self.history_manager_process.daemon = False 
            self.history_manager_process.start()
            logger.info(f"History Manager launched (PID: {self.history_manager_process.pid})")
            
        except ImportError:
             QMessageBox.warning(self, "Error", f"Failed to import history_manager module or win32gui.")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to launch manager: {e}")


    def populate_tree_from_df(self, df: pd.DataFrame):
        """
        将 DataFrame 高速填充到 QTreeWidget
        - 支持列、颜色标记、图标
        - 左对齐、紧凑列宽、水平滚动
        """
        prep_start = time.time()
        self.filter_tree.clear()

        if df.empty:
            return

        # --- 配置列 ---
        columns = self._filter_columns  # 需要显示的列
        self.filter_tree.setColumnCount(len(columns))
        self.filter_tree.setHeaderLabels(columns)
        self.filter_tree.setSortingEnabled(True)
        self.filter_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.filter_tree.setHorizontalScrollMode(QTreeWidget.ScrollMode.ScrollPerPixel)
        # self.filter_tree.setSizeAdjustPolicy(QTreeWidget.SizeAdjustPolicy.AdjustToContents)  <-- REMOVED: Caused panel to force expansion

        n_rows = len(df)

        # --- 预提取列数据，避免循环内索引 ---
        col_arrays = []
        for col in columns:
            if col in df.columns:
                arr = df[col].fillna('').tolist()
            else:
                arr = [''] * n_rows
            col_arrays.append(arr)

        # --- 特征标记预提取 ---
        feature_data = None
        fm = getattr(self, 'feature_marker', None)
        if fm and fm.enable_colors:
            # 使用 close/trade 替代 price（数据中不存在 price 列）
            feature_cols = ['percent', 'volume', 'category', 'close', 'trade', 'high4',
                            'max5', 'max10', 'hmax', 'hmax60', 'low4', 'low10', 'low60',
                            'lmin', 'min5', 'cmean', 'hv', 'lv', 'llowvol', 'lastdu4']
            fd = {}
            for k in feature_cols:
                if k in df.columns:
                    if k == 'category':
                        fd[k] = df[k].fillna('').tolist()
                    else:
                        fd[k] = df[k].fillna(0).tolist()
                else:
                    fd[k] = None
            feature_data = fd

        name_idx = columns.index('name') if 'name' in columns else -1

        # --- 构建行 ---
        for i in range(n_rows):
            values = [col_arrays[j][i] for j in range(len(columns))]

            row_data = None
            if feature_data:
                try:
                    fd = feature_data
                    # 优先使用 close, 其次 trade
                    price_val = fd['close'][i] if fd.get('close') else 0
                    if price_val == 0 and fd.get('trade'):
                        price_val = fd['trade'][i]

                    row_data = {
                        'percent': fd['percent'][i] if fd['percent'] else 0,
                        'volume': fd['volume'][i] if fd['volume'] else 0,
                        'category': fd['category'][i] if fd['category'] else '',
                        'price': price_val,
                        'high4': fd['high4'][i] if fd['high4'] else 0,
                        'max5': fd['max5'][i] if fd['max5'] else 0,
                        'max10': fd['max10'][i] if fd['max10'] else 0,
                        'hmax': fd['hmax'][i] if fd['hmax'] else 0,
                        'hmax60': fd['hmax60'][i] if fd['hmax60'] else 0,
                        'low4': fd['low4'][i] if fd['low4'] else 0,
                        'low10': fd['low10'][i] if fd['low10'] else 0,
                        'low60': fd['low60'][i] if fd['low60'] else 0,
                        'lmin': fd['lmin'][i] if fd['lmin'] else 0,
                        'min5': fd['min5'][i] if fd['min5'] else 0,
                        'cmean': fd['cmean'][i] if fd['cmean'] else 0,
                        'hv': fd['hv'][i] if fd['hv'] else 0,
                        'lv': fd['lv'][i] if fd['lv'] else 0,
                        'llowvol': fd['llowvol'][i] if fd['llowvol'] else 0,
                        'lastdu4': fd['lastdu4'][i] if fd['lastdu4'] else 0
                    }

                    # 添加图标
                    if name_idx >= 0:
                        icon = fm.get_icon_for_row(row_data)
                        if icon:
                            values[name_idx] = f"{icon} {values[name_idx]}"
                except Exception:
                    row_data = None

            # --- 插入 QTreeWidgetItem ---
            item = QTreeWidgetItem(self.filter_tree)
            for col, val in enumerate(values):
                item.setText(col, str(val))
                item.setTextAlignment(col, Qt.AlignmentFlag.AlignLeft)

            # 设置 UserRole 保存 code
            code_col = df.columns.get_loc('code') if 'code' in df.columns else 0
            item.setData(0, Qt.ItemDataRole.UserRole, str(values[code_col]))

            # 上色 percent 列
            pct_idx = columns.index('percent') if 'percent' in columns else -1
            if feature_data and pct_idx >= 0:
                pct_val = row_data['percent'] if row_data else 0
                if pct_val > 0:
                    item.setForeground(pct_idx, QBrush(QColor("red")))
                elif pct_val < 0:
                    item.setForeground(pct_idx, QBrush(QColor("green")))

        # --- 调整列宽 ---
        header = self.filter_tree.header()
        for col in range(self.filter_tree.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(False)

        prep_time = time.time() - prep_start
        if prep_time > 0.1:
            logger.debug(f"[TreeviewUpdater] 填充 {n_rows} 行耗时 {prep_time:.3f}s")

    def load_history_filters(self):
        from tk_gui_modules.gui_config import SEARCH_HISTORY_FILE

        selected_query = self.filter_combo.currentData()
        self._filter_query_timer.stop()
        was_blocked = self.filter_combo.blockSignals(True)
        self.filter_combo.clear()
        try:
            self.load_cat_filter_history5() # ✅ 同步刷新左侧板块过滤下拉框
        except Exception as exc:
            logger.warning(f"[FilterRefresh] Category history reload failed: {exc}")

        history_path = SEARCH_HISTORY_FILE

        if not os.path.exists(history_path):
            self.filter_combo.addItem("History file not found")
            self.filter_combo.blockSignals(was_blocked)
            return

        try:
            with open(history_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            # 根据选择的 history 载入
            history_key = self.history_selector.currentText()  # "history1" / "history2" / ...
            self.history_items = data.get(history_key, [])

            for item in self.history_items:
                q = item.get("query", "")
                note = item.get("note", "")
                label = f"{note} ({q})" if note else q
                self.filter_combo.addItem(label, userData=q)  # Store query in UserData

            if not self.history_items:
                self.filter_combo.addItem("(No history)")

        except Exception as e:
            self.filter_combo.addItem(f"Error: {e}")

        if selected_query is not None:
            index = self.filter_combo.findData(selected_query)
            if index >= 0:
                self.filter_combo.setCurrentIndex(index)
        self.filter_combo.blockSignals(was_blocked)

        # ⭐ 延迟刷新 ComboBox 触发的 tree 填充
        if self.filter_combo.count() > 0:
            self._filter_query_timer.start(100)


    def load_cat_filter_history5(self):
        """[NEW] 为界面左侧的板块过滤框加载 history5 选项"""
        from tk_gui_modules.gui_config import SEARCH_HISTORY_FILE
        if not hasattr(self, 'cat_filter_input'): return
        
        self.cat_filter_input.blockSignals(True)
        # 保存用户当前可能输入的内容，防止重新加载清空正在打字的字
        cur_text = self.cat_filter_input.currentText()
        self.cat_filter_input.clear()
        
        history_path = SEARCH_HISTORY_FILE
        if os.path.exists(history_path):
            try:
                with open(history_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                history5_items = data.get("history5", [])
                for item in history5_items:
                    q = item.get("query", "")
                    note = item.get("note", "")
                    label = f"{note} | {q}" if note else q
                    self.cat_filter_input.addItem(label, userData=q)
            except Exception as e:
                pass
                
        self.cat_filter_input.setCurrentText(cur_text)
        self.cat_filter_input.blockSignals(False)

    def on_filter_combo_changed(self, index):
        query_str = self.filter_combo.currentData()
        self.filter_tree.clear()

        if not query_str or self.df_all.empty:
            return

        try:
            # --- 1. 准备数据 ---
            df_to_search = self.df_all.copy()
            if 'code' not in df_to_search.columns:
                df_to_search['code'] = df_to_search.index.astype(str)
            if 'volume' in df_to_search.columns and 'vol' not in df_to_search.columns:
                df_to_search['vol'] = df_to_search['volume']

            # --- 2. 执行查询 ---
            final_query = ensure_parentheses_balanced(query_str)
            if query_engine:
                matches = query_engine.execute(df_to_search, final_query)
            else:
                matches = df_to_search.query(final_query)
            if matches.empty:
                # # self.statusBar().showMessage("Results: 0")
                # self.show_status_message("Results: 0", 2000)
                # # 设置为红色更醒目
                # if hasattr(self, 'center_msg_label'):
                #     self.center_msg_label.setStyleSheet("color: red; font-weight: bold;")
                return

            # # 调用高速填充
            # self.populate_tree_from_df(matches)

            # --- 3. 设置列头 ---
            base_cols = ['Code', 'Name', 'Rank', 'win', 'Percent']
            extra_cols = []
            if 'dff' in matches.columns:
                extra_cols.append('dff')
            if 'dff2' in matches.columns:
                extra_cols.append('dff2')

            display_cols = base_cols + extra_cols
            count_col = len(display_cols)
            self.filter_tree.setColumnCount(count_col)
            self.filter_tree.setHeaderLabels(display_cols)
            self.filter_tree.setSortingEnabled(True)
            self.filter_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.filter_tree.setHorizontalScrollMode(QTreeWidget.ScrollMode.ScrollPerPixel)

            # --- 4. 填充数据 ---
            for idx, row in matches.iterrows():
                code = str(row['code'])
                name = str(row.get('name', ''))
                rank = row.get('Rank', 0)
                win = row.get('win', 0)
                pct = row.get('percent', 0)

                # 安全转换数值
                try:
                    rank_val = int(rank) if rank not in ('', None, 'nan') else float('inf')
                except (ValueError, TypeError):
                    rank_val = 0
                try:
                    pct_val = float(pct) if pct not in ('', None, 'nan') else 0.0
                except (ValueError, TypeError):
                    pct_val = 0.0

                try:
                    win_val = int(win) if win not in ('', None, 'nan') else 0
                except (ValueError, TypeError):
                    win_val = 0

                child = NumericTreeWidgetItem(self.filter_tree)
                child.setText(0, code)
                child.setText(1, name)
                child.setText(2, str(rank) if rank not in ('', None) else '')
                child.setText(3, f"{win_val}")
                child.setText(4, f"{pct_val:.2f}")
                
                # 填入额外列
                curr_col_idx = len(base_cols)
                for col_name in extra_cols:
                    val = row.get(col_name, '-')
                    child.setText(curr_col_idx, str(val))
                    try:
                        # 尝试为额外列也设置数值用于排序
                        num_val = float(val) if val not in ('', None, '-', 'nan') else 0.0
                        child.setData(curr_col_idx, Qt.ItemDataRole.UserRole, num_val)
                        
                        # 为 dff / dff2 增加红绿颜色
                        if col_name in ('dff', 'dff2'):
                            if num_val > 0:
                                child.setForeground(curr_col_idx, QBrush(QColor("red")))
                            elif num_val < 0:
                                child.setForeground(curr_col_idx, QBrush(QColor("green")))
                                
                    except:
                        pass
                    curr_col_idx += 1

                child.setData(0, Qt.ItemDataRole.UserRole, code)

                # ⭐ 关键修复：使用UserRole存储数值用于排序
                child.setData(2, Qt.ItemDataRole.UserRole, rank_val)  # Rank列数值
                child.setData(3, Qt.ItemDataRole.UserRole, win_val)   # Win列数值
                child.setData(4, Qt.ItemDataRole.UserRole, pct_val)   # Percent列数值

                # 对齐
                for col in range(count_col):
                    child.setTextAlignment(col, Qt.AlignmentFlag.AlignLeft)

                # 百分比上色
                if pct_val > 0:
                    child.setForeground(4, QBrush(QColor("red")))
                elif pct_val < 0:
                    child.setForeground(4, QBrush(QColor("green")))

            # --- 5. 调整列宽 ---
            # ⭐ [OPTIMIZE] 使用 Interactive 模式并预设紧凑宽度
            header = self.filter_tree.header()
            header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
            header.setStretchLastSection(True)

            # # 定义紧凑列宽配置 (列名 -> 宽度)
            # compact_map = {
            #     'Code': 60, 'Rank': 40, 'win': 35, 'Percent': 55,
            #     'dff': 45, 'dff2': 45
            # }
            # # 应用宽度
            # # headers are dynamic, check match
            # current_headers = [self.filter_tree.headerItem().text(i) for i in range(self.filter_tree.columnCount())]
            
            # for i, h_text in enumerate(current_headers):
            #     if h_text in compact_map:
            #         self.filter_tree.setColumnWidth(i, compact_map[h_text])
            #     elif h_text == 'Name':
            #         # Name 列自适应
            #         header.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)

            current_headers = [
                self.filter_tree.headerItem().text(i)
                for i in range(self.filter_tree.columnCount())
            ]

            self.filter_tree.setRootIsDecorated(False)  # ⭐ 关闭首列树形缩进
            for i, h_text in enumerate(current_headers):
                h = h_text.strip()
                h_low = h.lower()
                width = get_compact_width(h_low)
                # logger.info(f'h: {h} width: {width}')
                if h_low == 'name':
                    width = 65  # 名称列特殊兜底,并可以手动调整name列宽度,自动持久化宽度
                if width is not None:
                    self.filter_tree.setColumnWidth(i, width)
                    # 显式设为 Interactive 模式，支持手动拉伸
                    header.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
            
            # ⭐ 应用已保存过的筛选面板列宽
            if hasattr(self, 'saved_col_widths') and 'filter_tree' in self.saved_col_widths:
                self._apply_saved_column_widths(self.filter_tree, self.saved_col_widths.get('filter_tree', {}))


            # for i, h_text in enumerate(current_headers):
            #     h = h_text.strip()
            #     width = get_compact_width(h)
            #     # logger.info(f'h: {h} width: {width}')
            #     # ⭐ Code 列左对齐
            #     if h == 'Code':
            #         # logger.info(f'左对齐 h: {h} width: {width}')
            #         for row in range(self.filter_tree.topLevelItemCount()):
            #             item = self.filter_tree.topLevelItem(row)
            #             if item:
            #                 # 确保 Code 列没有图标
            #                 item.setTextAlignment(0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            #     if width is not None:
            #         self.filter_tree.setColumnWidth(i, width)
            #     elif h == 'Name':
            #         header.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)


            header.setStretchLastSection(True)

            # ⭐ 默认按Rank升序排序
            self.filter_tree.sortItems(2, Qt.SortOrder.AscendingOrder)

            # # self.statusBar().showMessage(f"Results: {len(matches)}")
            # if hasattr(self, 'center_msg_label'):
            #     self.center_msg_label.setStyleSheet("color: #00FF00; font-weight: bold;")
            # self.show_status_message(f"Results: {len(matches)}", 3000)

        except Exception as e:
            err_item = QTreeWidgetItem(self.filter_tree)
            err_item.setText(0, f"Error: {e}")


    def on_filter_tree_item_clicked(self, item, column):
        code = item.data(0, Qt.ItemDataRole.UserRole)
        if code:
            # 1. 触发图表加载
            self.load_stock_by_code(code)
            # 2. 联动左侧列表选中
            self._select_stock_in_main_table(code)
        
        # ⭐ 无论如何确保焦点留在 filter_tree，防止联动逻辑掠夺焦点
        self.filter_tree.setFocus()

    def _on_filter_tree_item_double_clicked(self, item, column):
        """Filter Tree 双击事件：执行 SBC 回放分析"""
        code = item.data(0, Qt.ItemDataRole.UserRole) or item.text(0)
        if code:
            self._run_sbc_test(False, code)


    def on_filter_tree_current_changed(self, current, previous):
        """处理键盘导航（上下键）"""
        if current:
            code = current.data(0, Qt.ItemDataRole.UserRole)
            if code:
                # 触发图表加载
                self.load_stock_by_code(code)
                # 联动左侧列表选中
                self._select_stock_in_main_table(code)
        
        # ⭐ 确保焦点留在 filter_tree，防止键盘连续上下切换失效
        self.filter_tree.setFocus()

    def eventFilter(self, watched, event):
        """处理全局或指定子控件的事件拦截"""
        from PyQt6.QtCore import QEvent
        if hasattr(self, 'filter_tree') and watched == self.filter_tree.viewport():
            if event.type() == QEvent.Type.MouseButtonPress:
                # ⭐ 点击 filter_tree 区域时强制获取焦点
                self.filter_tree.setFocus()

        # ⭐ [NEW] 双击 K 线图打开十字星详情并锁定关闭自动关闭；右键恢复自动跟随并恢复自动关闭
        if hasattr(self, 'kline_widget') and watched == self.kline_widget.viewport():
            if event.type() == QEvent.Type.MouseButtonDblClick:
                if event.button() == Qt.MouseButton.LeftButton:
                    pos = event.position().toPoint() if hasattr(event, 'position') else event.pos()
                    scene_pos = self.kline_widget.mapToScene(pos)
                    if self._on_kline_double_clicked(scene_pos):
                        return True

        return super().eventFilter(watched, event)

    def _handle_kline_reset_click(self, event):
        """Restore normal K-line zoom without reloading data; Shift keeps the native menu."""
        if (event.button() != Qt.MouseButton.RightButton
                or event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            return False
        self._manual_view_lock = False
        detail = getattr(self, 'kline_detail_win', None)
        if detail and getattr(detail, 'auto_close_disabled', False):
            detail.reset_to_auto_follow()
        self._reset_kline_view(force=True)
        event.accept()
        return True

    def _on_kline_double_clicked(self, scene_pos):
        """
        双击 K 线事件处理器：打开十字星详情并关闭自动关闭 (便于自由拖动调整位置)
        """
        if not hasattr(self, 'kline_plot') or not hasattr(self.kline_plot, 'vb'):
            return False
        if not self.kline_plot.vb.sceneBoundingRect().contains(scene_pos):
            return False
        if not hasattr(self, 'day_df') or self.day_df is None or self.day_df.empty:
            return False

        view_pt = self.kline_plot.vb.mapSceneToView(scene_pos)
        x, y = view_pt.x(), view_pt.y()
        idx = int(round(x))

        if 0 <= idx < len(self.day_df):
            self.current_crosshair_idx = idx
            self._last_crosshair_idx = idx
            # 更新十字虚线与通达信线位价格标签
            if hasattr(self, 'vline') and hasattr(self, 'hline'):
                self.vline.setPos(idx)
                self.hline.setPos(y)
                self.vline.setVisible(True)
                self.hline.setVisible(True)
            if hasattr(self, '_update_line_price_tag'):
                self._update_line_price_tag(idx, y)
            if hasattr(self, '_update_ma_legend'):
                self._update_ma_legend(idx)

            # 强制显示详情浮窗
            self._show_kline_detail_window(idx, force=True)

            # ⭐ 锁定详情窗并关闭自动关闭
            k_win = getattr(self, 'kline_detail_win', None)
            if k_win:
                k_win.lock_and_disable_auto_close()
            return True
        return False

    def _select_stock_in_main_table(self, target_code):
        """在左侧 stock_table 中查找并滚动到指定 code"""
        # 遍历查找 (假设数据量不大，几千行以内尚可)
        # 如果 self.stock_table 行数过多，建议维护 code -> row 映射
        row_count = self.stock_table.rowCount()
        for row in range(row_count):
            item = self.stock_table.item(row, 0) # 第0列通常是 Code? 需确认
            # get data from UserRole or text
            if item:
                code_data = item.data(Qt.ItemDataRole.UserRole)
                if not code_data:
                    code_data = item.text()

                if str(code_data) == str(target_code):
                    self.stock_table.selectRow(row)
                    self.stock_table.scrollToItem(item)
                    break

    def load_splitter_state(self):
        """加载保存的分割器状态 (兼容旧版调用)"""
        self._load_visualizer_config()

    def _load_visualizer_config(self):
        """
        统一加载可视化器配置 (支持未来扩展)
        配置文件: visualizer_layout.json
        """
        try:
            # config_file = os.path.join(os.path.dirname(__file__), "visualizer_layout.json")
            config_file = visualizer_config
            config = {}
            
            if os.path.exists(config_file):
                with open(config_file, 'r', encoding='utf-8') as f:
                    config = json.load(f)
            
            # --- 1. 分割器尺寸 ---
            # --- 1. 分割器尺寸 ---
            # --- 1. 分割器尺寸 ---
            sizes = config.get('splitter_sizes', [])
            if sizes and len(sizes) == 3:
                # 🛡️ [Self-Healing] 检查并修复异常尺寸 (修复 1110px 问题)
                table_w, chart_w, filter_w = sizes
                
                # 如果 Filter 异常大 (> 600) 或 Chart 异常小 (< 300)
                if filter_w > 600 or chart_w < 300:
                    logger.warning(f"Detected corrupted layout {sizes}, resetting to safe defaults.")
                    # 重置为更合理的比例，保留用户可能的 Table 宽度习惯
                    safe_table = max(150, min(table_w, 400))
                    safe_filter = 250
                    # Chart 自动填充剩余
                    self.main_splitter.setSizes([safe_table, 800, safe_filter])
                else:
                    self.main_splitter.setSizes(sizes)
                
                # 确保 Filter 宽度为 0 也能被正确识别为折叠
                # 确保 Filter 宽度为 0 也能被正确识别为折叠
                if sizes[2] == 0:
                    # 临时允许缩小至 0，防止 setMinimumWidth 阻挡
                    if hasattr(self, 'filter_panel_container'):
                        self.filter_panel_container.setMinimumWidth(0)
                        
                    f_w = 0 
                    new_sizes = [sizes[0], sizes[1], f_w]
                    # 强制应用
                    self.main_splitter.setSizes(new_sizes)
                    
                    # 更新 toggle 按钮状态
                    if hasattr(self, 'toggle_filter_btn'):
                        self.toggle_filter_btn.setText("◀")
                        self.toggle_filter_btn.setToolTip("展开筛选面板")
                    
                    self.is_filter_collapsed = True
                else:
                    self.is_filter_collapsed = False
                    if hasattr(self, 'toggle_filter_btn'):
                        self.toggle_filter_btn.setText("▶")
                    
            else:
                # 默认分割比例：股票列表:过滤面板:图表区域 = 1:1:4
                self.main_splitter.setSizes([200, 800, 200])
            
            # --- 1.1 加载布局预设 ---
            self.layout_presets = config.get('layout_presets', {})
            
            # --- 2. Filter 配置 ---
            filter_config = config.get('filter', {})
            
            # 2.1 历史文件选择 (history1-5)
            history_index = filter_config.get('history_index', 4)  # 默认 history5
            if hasattr(self, 'history_selector'):
                if 0 <= history_index < self.history_selector.count():
                    self.history_selector.blockSignals(True)
                    self.history_selector.setCurrentIndex(history_index)
                    self.history_selector.blockSignals(False)
            
            # 2.2 上次使用的查询规则索引 (延迟应用，等 filter_combo 加载完成后)
            self._pending_filter_query_index = filter_config.get('last_query_index', 0)
            
            # --- 3. 窗口配置 ---
            window_config = config.get('window', {})
            
            # 3.1 主题 (如果有)
            saved_theme = window_config.get('theme')
            if saved_theme and hasattr(self, 'qt_theme'):
                 self.qt_theme = saved_theme
            
            # 3.1.2 自定义背景色
            if 'custom_bg_app' in window_config:
                self.custom_bg_app = window_config.get('custom_bg_app')
            if 'custom_bg_chart' in window_config:
                self.custom_bg_chart = window_config.get('custom_bg_chart')
            
            # --- [NEW] 在应用主题前，先从配置中加载关键状态 ---
            # 3.7 热点语音播报状态 (提前恢复)
            if 'hotlist_voice_paused' in window_config:
                is_p = bool(window_config.get('hotlist_voice_paused', False))
                self._pending_hotlist_voice_paused = is_p
                # ⭐ [FIX] 立即同步给主变量，确保后续逻辑（如 _init_hotspot_menu）能拿到正确值
                self._voice_paused = is_p
                logger.info(f"StartUp: Pre-loaded Voice Config. Paused={is_p}")

            # [NEW] 3.7.2 📜 详细日志开关加载
            if 'verbose_log_enabled' in window_config:
                is_log = bool(window_config.get('verbose_log_enabled', False))
                self.verbose_log_enabled = is_log
                logger.info(f"StartUp: Pre-loaded Verbose Log Config. Enabled={is_log}")
                # 同步 UI 状态
                if hasattr(self, 'log_toggle_action'):
                    log_text = "📜 日志: 开(Alt+L)" if is_log else "📜 日志: 关(Alt+L)"
                    self.log_toggle_action.setText(log_text)

            # 3.9 联动自动显示状态 (提前恢复)
            if 'tk_linkage_auto_display' in window_config:
                self.tk_linkage_auto_display = bool(window_config.get('tk_linkage_auto_display', True))
                logger.debug(f"StartUp: Pre-loaded Linkage Config. AutoDisplay={self.tk_linkage_auto_display}")

            # 初始应用一次主题样式 (会调用 _init_hotspot_menu)
            self.apply_qt_theme()

            # --- [NEW] 同步 UI Action 状态（菜单项刚被创建，需根据恢复的状态同步文字/选中态） ---
            if hasattr(self, 'linkage_action'):
                self.linkage_action.blockSignals(True)
                self.linkage_action.setChecked(self.tk_linkage_auto_display)
                self.linkage_action.blockSignals(False)
            
            if hasattr(self, 'voice_action'):
                 is_p = getattr(self, '_pending_hotlist_voice_paused', False)
                 text = "🔇 热点播报: 关(Alt+O)" if is_p else "🔊 热点播报: 开(Alt+O)"
                 self.voice_action.setText(text)
            
            # --- 4. 列宽配置 ---
            self.saved_col_widths = config.get('column_widths', {})
            if 'stock_table' in self.saved_col_widths:
                # 延迟应用，确保表头和数据已初次加载完成 (主要针对独立运行模式)
                QTimer.singleShot(800, lambda: self._apply_saved_column_widths(
                    self.stock_table, self.saved_col_widths.get('stock_table', {})
                ))
            
            # # 3.2 全局快捷键开关
            # if 'global_shortcuts_enabled' in window_config:
            #     enabled = window_config.get('global_shortcuts_enabled', False)
            #     self.global_shortcuts_enabled = enabled
            #     if hasattr(self, 'gs_action'):
            #         self.gs_action.setChecked(enabled)
            #         if enabled:
            #             self.on_toggle_global_keys(enabled)

            # 3.2 全局快捷键开关
            if 'global_shortcuts_enabled' in window_config:
                enabled = bool(window_config.get('global_shortcuts_enabled', False))
                self.global_shortcuts_enabled = enabled

                if hasattr(self, 'gs_action'):
                    self.gs_action.blockSignals(True)
                    self.gs_action.setChecked(enabled)
                    self.gs_action.blockSignals(False)

                    # 主动执行一次逻辑（仅初始化）
                    self.on_toggle_global_keys(enabled)


            # 3.3 模拟信号开关（修复重点）
            if 'show_strategy_simulation' in window_config:
                enabled = bool(window_config.get('show_strategy_simulation', False))
                self.show_strategy_simulation = enabled

                if hasattr(self, 'sim_action'):
                    self.sim_action.blockSignals(True)
                    self.sim_action.setChecked(enabled)
                    self.sim_action.blockSignals(False)

                    # ❗ 调用正确的 slot
                    self.on_toggle_simulation(enabled)

            # 3.3.2 自动历史回测开关
            if 'auto_run_backtest' in window_config:
                enabled = bool(window_config.get('auto_run_backtest', False))
                self.auto_run_backtest = enabled

                if hasattr(self, 'backtest_action'):
                    self.backtest_action.blockSignals(True)
                    self.backtest_action.setChecked(enabled)
                    self.backtest_action.blockSignals(False)

            # 3.4 TDX 联动开关
            if 'tdx_enabled' in window_config:
                enabled = bool(window_config.get('tdx_enabled', True))
                self.tdx_enabled = enabled
                if hasattr(self, 'tdx_var'):
                    self.tdx_var.set(enabled)
                if hasattr(self, 'tdx_btn'):
                    self.tdx_btn.blockSignals(True)
                    self.tdx_btn.setChecked(enabled)
                    self.tdx_btn.blockSignals(False)

            # 3.4.1 THS 联动开关
            if 'ths_enabled' in window_config:
                enabled = bool(window_config.get('ths_enabled', True))
                self.ths_enabled = enabled
                if hasattr(self, 'ths_var'):
                    self.ths_var.set(enabled)
                if hasattr(self, 'ths_btn'):
                    self.ths_btn.blockSignals(True)
                    self.ths_btn.setChecked(enabled)
                    self.ths_btn.blockSignals(False)

            # 3.5 神奇九转开关
            if 'show_td_sequential' in window_config:
                enabled = bool(window_config.get('show_td_sequential', True))
                self.show_td_sequential = enabled
                if hasattr(self, 'td_action'):
                    self.td_action.setChecked(enabled)
                    self.td_action.blockSignals(False)

            # 3.5.0 FIB 黄金分割开关
            if 'show_fib' in window_config:
                enabled = bool(window_config.get('show_fib', True))
                self.show_fib = enabled
                if hasattr(self, 'fib_action'):
                    self.fib_action.blockSignals(True)
                    self.fib_action.setChecked(enabled)
                    self.fib_action.blockSignals(False)

            # 3.5.1 pdays 开关
            if 'show_pdays' in window_config:
                enabled = bool(window_config.get('show_pdays', True))
                self.show_pdays = enabled
                if hasattr(self, 'cb_show_pdays'):
                    self.cb_show_pdays.blockSignals(True)
                    self.cb_show_pdays.setChecked(enabled)
                    self.cb_show_pdays.blockSignals(False)

            # 3.5.1.2 signals 开关
            if 'show_signals' in window_config:
                enabled = bool(window_config.get('show_signals', False))
                self.show_signals = enabled
                if hasattr(self, 'cb_show_signals'):
                    self.cb_show_signals.blockSignals(True)
                    self.cb_show_signals.setChecked(enabled)
                    self.cb_show_signals.blockSignals(False)

            # 3.5.2 show_breakout_lines 开关
            if 'show_breakout_lines' in window_config:
                enabled = bool(window_config.get('show_breakout_lines', True))
                self.show_breakout_lines = enabled
                if hasattr(self, 'cb_show_breakout_lines'):
                    self.cb_show_breakout_lines.blockSignals(True)
                    self.cb_show_breakout_lines.setChecked(enabled)
                    self.cb_show_breakout_lines.blockSignals(False)

            # 3.6 顶部 Filter 按钮状态同步
            if hasattr(self, 'filter_action'):
                # 如果 collapsed=True, 则 visible=False -> checked=False
                is_filter_visible = not getattr(self, 'is_filter_collapsed', False)
                self.filter_action.blockSignals(True)
                self.filter_action.setChecked(is_filter_visible)
                self.filter_action.blockSignals(False)

            # --- 3.10 回测报告窗口配置 ---
            self._backtest_theme_color = config.get('backtest_theme_color', 'silver')
            self._backtest_stay_on_top = config.get('backtest_stay_on_top', False)

            # [REDUNDANT REMOVED] 3.7 & 3.9 逻辑已上移至 apply_qt_theme 之前
            logger.debug(f"[Config] Loaded: splitter={sizes}, filter={filter_config}, shortcuts={self.global_shortcuts_enabled}")
            
        except Exception as e:
            logger.warning(f"Failed to load visualizer config: {e}")
            # 使用默认值
            self.main_splitter.setSizes([200, 800, 200])

    def _apply_pending_filter_index(self):
        """应用待定的过滤规则索引 (在 filter_combo 加载完成后调用)"""
        if hasattr(self, '_pending_filter_query_index'):
            idx = self._pending_filter_query_index
            if hasattr(self, 'filter_combo') and 0 <= idx < self.filter_combo.count():
                self.filter_combo.setCurrentIndex(idx)
            delattr(self, '_pending_filter_query_index')


    def save_splitter_state(self):
        """保存分割器状态 (兼容旧版调用)"""
        self._save_visualizer_config()

    def _save_visualizer_config(self):
        """
        统一保存可视化器配置 (支持未来扩展)
        配置文件: visualizer_layout.json
        """
        try:
            # config_file = os.path.join(os.path.dirname(__file__), "visualizer_layout.json")
            # config_file = cct.get_resource_file("visualizer_layout.json")
            config_file = visualizer_config

            # --- 读取现有配置 (保留未知字段以支持向前兼容) ---
            old_config = {}
            if os.path.exists(config_file):
                try:
                    with open(config_file, 'r', encoding='utf-8') as f:
                        old_config = json.load(f)
                except Exception:
                    old_config = {}

            # --- 1. 分割器尺寸 ---
            sizes = self.main_splitter.sizes()
            fixed_sizes = list(sizes)

            # 🛡️ 安全上限：防止过滤器面板过宽导致渲染异常 (修复 1110)
            FILTER_INDEX = 2
            FILTER_MAX = 400 
            if hasattr(self, '_filter_closed_sizes'):
                _filter_size = self._filter_closed_sizes[2]
            if fixed_sizes[FILTER_INDEX] > FILTER_MAX:
                fixed_sizes[FILTER_INDEX] = min(_filter_size,FILTER_MAX)
                logger.warning(f"[SaveConfig] Detected huge filter width {fixed_sizes[FILTER_INDEX]}, capping to {FILTER_MAX} _filter_size:{_filter_size}")
            logger.debug('fixed_sizes: {fixed_sizes}')
            # --- 2. Filter 配置 ---
            filter_config = old_config.get('filter', {})
            
            # 2.1 历史文件选择
            if hasattr(self, 'history_selector'):
                filter_config['history_index'] = self.history_selector.currentIndex()
            
            # 2.2 上次使用的查询规则索引
            if hasattr(self, 'filter_combo'):
                filter_config['last_query_index'] = self.filter_combo.currentIndex()

            # --- 3. 窗口配置 ---
            window_config = old_config.get('window', {})
            
            # 3.1 主题
            if hasattr(self, 'qt_theme'):
                window_config['theme'] = self.qt_theme
            if hasattr(self, 'custom_bg_app'):
                window_config['custom_bg_app'] = self.custom_bg_app
            if hasattr(self, 'custom_bg_chart'):
                window_config['custom_bg_chart'] = self.custom_bg_chart

            # 3.2 全局快捷键开关
            if hasattr(self, 'global_shortcuts_enabled'):
                window_config['global_shortcuts_enabled'] = self.global_shortcuts_enabled
            # 3.3 模拟信号开关
            if hasattr(self, 'show_strategy_simulation'):
                window_config['show_strategy_simulation'] = self.show_strategy_simulation
            
            # 3.3.2 自动历史回测开关
            if hasattr(self, 'auto_run_backtest'):
                window_config['auto_run_backtest'] = self.auto_run_backtest
            
            # 3.4 TDX 联动开关
            if hasattr(self, 'tdx_enabled'):
                window_config['tdx_enabled'] = self.tdx_enabled
            
            # 3.4.1 THS 联动开关
            if hasattr(self, 'ths_enabled'):
                window_config['ths_enabled'] = self.ths_enabled
            
            if hasattr(self, 'show_td_sequential'):
                window_config['show_td_sequential'] = self.show_td_sequential

            if hasattr(self, 'show_fib'):
                window_config['show_fib'] = self.show_fib

            if hasattr(self, 'show_pdays'):
                window_config['show_pdays'] = self.show_pdays

            if hasattr(self, 'show_signals'):
                window_config['show_signals'] = self.show_signals

            if hasattr(self, 'show_breakout_lines'):
                window_config['show_breakout_lines'] = self.show_breakout_lines
            
            # 3.8 热点语音播报状态
            # 使用 MainWindow 自己的标志位作为第一优先级，它在整个生命周期最可靠
            # [FIX] 如果面板存在，先按面板的状态更新一次保证最后的操作被捕捉
            if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
                self._voice_paused = self.hotlist_panel._voice_paused
            
            is_p = getattr(self, '_voice_paused', False)
            window_config['hotlist_voice_paused'] = is_p
            
            # [NEW] 📜 详细日志开关保存
            window_config['verbose_log_enabled'] = getattr(self, 'verbose_log_enabled', False)
            logger.debug(f"[SaveConfig] Voice Paused: {is_p}")
            
            # 3.10 联动自动显示状态
            if hasattr(self, 'tk_linkage_auto_display'):
                window_config['tk_linkage_auto_display'] = self.tk_linkage_auto_display
                
            # --- 4. 列宽配置 ---
            col_widths = old_config.get('column_widths', {})
            
            # 4.1 主表宽度 (以表头显示文本为 Key 以保持语义一致性)
            stock_widths = {}
            for col in range(self.stock_table.columnCount()):
                h_item = self.stock_table.horizontalHeaderItem(col)
                if h_item:
                    stock_widths[h_item.text()] = self.stock_table.columnWidth(col)
            col_widths['stock_table'] = stock_widths

            # 4.2 筛选树宽度
            if hasattr(self, 'filter_tree'):
                tree_widths = {}
                h_item = self.filter_tree.headerItem()
                for col in range(self.filter_tree.columnCount()):
                    tree_widths[h_item.text(col)] = self.filter_tree.columnWidth(col)
                col_widths['filter_tree'] = tree_widths

            # ⭐ [FIX] 保存时同步更新运行时的内存缓存
            self.saved_col_widths = col_widths

            # --- 构建最终配置 ---
            config = {
                'splitter_sizes': fixed_sizes,
                'layout_presets': getattr(self, 'layout_presets', {}),
                'filter': filter_config,
                'window': window_config,
                'column_widths': col_widths,  # ⭐ 关键持久化：保存主表和筛选表的列宽配置
                'backtest_theme_color': getattr(self, '_backtest_theme_color', 'silver'),
                'backtest_stay_on_top': getattr(self, '_backtest_stay_on_top', False),
            }

            # --- 保存 ---
            with open(config_file, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=2, ensure_ascii=False)

            logger.debug(f'[Config] Saved: {config}')

        except Exception as e:
            logger.exception("Failed to save visualizer config")

    def _get_widget_header(self, widget):
        """兼容 QTableWidget 和 QTreeWidget 物理获取 header 对象的 Helper 方法"""
        if not widget: return None
        if hasattr(widget, 'horizontalHeader'):
            return widget.horizontalHeader()
        header = getattr(widget, 'header', None)
        if callable(header): header = header()
        return header

    def _save_h_scroll_state(self, widget):
        """保存水平滚动状态：记录最左侧可见列及其像素偏移"""
        if not widget: return None
        try:
            h_bar = widget.horizontalScrollBar()
            if not h_bar: return None
            
            left_pos = h_bar.value()
            first_col = widget.columnAt(0)
            if first_col < 0: return None
            
            # 检查是否有 header 对象
            header = self._get_widget_header(widget)
            if not header: return None
            
            col_pos = header.sectionPosition(first_col)
            offset = left_pos - col_pos
            return (first_col, offset)
        except:
            return None

    def _restore_h_scroll_state(self, widget, state):
        """恢复水平滚动状态：滚动到指定列并应用偏移 (防止视图跳动)"""
        if not widget or not state: return
        try:
            first_col, offset = state
            if first_col < 0 or first_col >= widget.columnCount(): return
            
            # 使用针对性方法
            if hasattr(widget, 'scrollToColumn'):
                widget.scrollToColumn(first_col)
            
            # header 对象获取
            header = self._get_widget_header(widget)
            if not header: return

            # 延时一点等待渲染完成
            QTimer.singleShot(10, lambda: widget.horizontalScrollBar().setValue(
                header.sectionPosition(first_col) + offset
            ))
        except:
            pass

    def _resize_columns_tightly(self, widget):
        """
        紧凑型自适应：
        1. 执行标准自适应
        2. 手动收缩 15px 去除 Qt 默认宽边距
        3. 强制限制最大宽度 380px，防止长文本霸屏
        """
        if not widget: return
        h_state = self._save_h_scroll_state(widget)
        
        # 关键：暂时关闭列宽变动的信号捕获，防止触发配置保存覆盖用户手动微调
        header = self._get_widget_header(widget)
        if header: header.blockSignals(True)
        
        try:
            for col in range(widget.columnCount()):
                widget.resizeColumnToContents(col)
                w = widget.columnWidth(col)
                # 策略: 原始宽度 - 15px (更紧凑), 但最小保留 35px, 最大限制 380px
                new_w = min(max(w - 15, 35), 380)
                widget.setColumnWidth(col, new_w)
        finally:
            if header: header.blockSignals(False)
            
        self._restore_h_scroll_state(widget, h_state)

    def _apply_saved_column_widths(self, widget, widths_dict):
        """应用保存过的列宽配置"""
        if not widget or not widths_dict: return
        header = self._get_widget_header(widget)
        if not header: return
        
        # 阻塞信号，防止恢复过程触发冗余保存
        header.blockSignals(True)
        try:
            is_table = isinstance(widget, QTableWidget)
            for col in range(widget.columnCount()):
                col_name = ""
                if is_table:
                    h_item = widget.horizontalHeaderItem(col)
                    if h_item: col_name = h_item.text()
                else: # QTreeWidget
                    col_name = widget.headerItem().text(col)
                    
                if col_name in widths_dict:
                    widget.setColumnWidth(col, widths_dict[col_name])
                    # 显式设为 Interactive 模式，防止后续被 ResizeToContents 覆盖
                    header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        finally:
            header.blockSignals(False)

    def _open_auto_size(self, delay=True):
        if delay:
            # 延迟到下一轮事件循环，避免影响 splitter / layout
            QTimer.singleShot(1, lambda: self._open_auto_size(delay=False))
            return

        if hasattr(self, 'stock_table'):
            header = self.stock_table.horizontalHeader()
            for c in range(header.count()):
                header.setSectionResizeMode(
                    c, QHeaderView.ResizeMode.ResizeToContents
                )
            self.stock_table.resizeColumnsToContents()

        if hasattr(self, 'filter_tree'):
            header = self.filter_tree.header()
            for c in range(header.count()):
                header.setSectionResizeMode(
                    c, QHeaderView.ResizeMode.ResizeToContents
                )
            self.filter_tree.resizeColumnToContents(0)
            # self.stock_table.resizeColumnsToContents()

    def _close_auto_size(self):
        if hasattr(self, 'stock_table'):
            header = self.stock_table.horizontalHeader()
            for c in range(header.count()):
                header.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)

        if hasattr(self, 'filter_tree'):
            header = self.filter_tree.header()
            for c in range(header.count()):
                header.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)


    def load_layout_preset(self, index):
        """从预设加载布局 (1-3) 并重新校准视角"""
        try:
            if hasattr(self, 'layout_presets'):
                preset = self.layout_presets.get(str(index))

                if preset:
                    # 兼容旧版本 (以前是 list，现在是 dict)
                    theme_changed = False
                    if isinstance(preset, list):
                        sizes = preset
                    else:
                        sizes = preset.get('sizes')
                        # 恢复主题设置
                        if 'bg_app' in preset:
                            self.custom_bg_app = preset['bg_app']
                            theme_changed = True
                        if 'bg_chart' in preset:
                            self.custom_bg_chart = preset['bg_chart']
                            theme_changed = True
                        if 'theme' in preset:
                            self.qt_theme = preset['theme']
                            theme_changed = True
                    
                    if sizes:
                        # ⭐ [FIX] 强制切换列宽模式为 Interactive，防止 ResizeToContents 撑大布局
                        # 左侧 Stock Table
                        self._close_auto_size()
                        # self.filter_panel.setVisible(True)
                        logger.debug(f'load_layout_preset sizes: {sizes} (Auto-resize disabled)')
                        self.main_splitter.setSizes(sizes)
                        self._open_auto_size()

                        # is_visible = not getattr(self, 'is_filter_collapsed', False)
                        # if is_visible:
                        #     self.toggle_filter_panel(True)
                        #     logger.debug(f'load_layout_preset toggle_filter_panel open')
                    
                    if theme_changed:
                        self.apply_qt_theme()
                        
                    # ⭐ 核心修复：布局切换后强制执行一次“智能重置”，校准 X 轴优先级至右侧
                    # 传入 target_width=sizes[1]，确保即使 Splitter 尚未物理调整，也按预设宽度计算可见 K 线
                    target_chart_width = sizes[1] if (sizes and len(sizes) >= 2) else None
                    if not self.day_df.empty:
                        self._reset_kline_view(target_width=target_chart_width)
                    logger.info(f"Layout preset {index} loaded. Theme changed: {theme_changed}")

                    # self._init_filter_state()

                else:
                    from PyQt6.QtWidgets import QMessageBox
                    QMessageBox.warning(self, "加载失败", f"尚未保存布局预设 {index}。")

        except Exception as e:
            logger.error(f"Failed to load layout preset {index}: {e}")
    
    def wait_all_threads(self, timeout=1.5):
        """
        优雅等待所有子线程结束。
        优化：降低超时时间，且对已知后台驻留线程不再报错为 ERROR。
        """
        import threading
        main = threading.current_thread()
        for t in threading.enumerate():
            if t is main:
                continue
            # ❗跳过 DummyThread 及已知的后台守护线程名
            if isinstance(t, threading._DummyThread) or t.name == "MainThread":
                continue
                
            if t.daemon:
                # 守护线程通常不需要显式 join，logger 降级为 debug
                logger.debug(f"[JOIN-DAEMON] {t.name}")
                t.join(0.2) # 给个极短时间
                continue

            logger.info(f"[WAIT] Joining thread: {t.name}")
            t.join(timeout)
            if t.is_alive():
                logger.warning(f"[STILL ALIVE] {t.name} - will be terminated by OS")

    def save_detail_window_position(self):
        """保存 K 线悬浮详情窗的位置"""
        if hasattr(self, 'kline_detail_win') and self.kline_detail_win:
            try:
                self.save_window_position_qt_visual(self.kline_detail_win, "kline_detail_window")
            except Exception as e:
                logger.error(f"Failed to save detail window position: {e}")

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QtCore.QEvent.Type.ActivationChange, QtCore.QEvent.Type.WindowStateChange):
            if not self.isActiveWindow() or self.isMinimized():
                self._hide_crosshair()

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, 'kline_detail_win') and self.kline_detail_win and self.kline_detail_win.isVisible():
            if not self.kline_detail_win.is_custom_positioned:
                # 默认跟随鼠标，在 moveEvent 中不做固定位置强移，以防冲突与 AttributeError
                pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'kline_detail_win') and self.kline_detail_win and self.kline_detail_win.isVisible():
            if not self.kline_detail_win.is_custom_positioned:
                # 默认跟随鼠标，在 resizeEvent 中不做固定位置强移，以防冲突与 AttributeError
                pass

    def closeEvent(self, event):
        """窗口关闭统一退出清理"""
        self._closing = True
        self._pending_chart_render = None
        self._sbc_pending_request = None
        self._chunk_seq = getattr(self, '_chunk_seq', 0) + 1
        if self._sbc_future is not None:
            self._sbc_future.cancel()
        self.executor.shutdown(wait=False, cancel_futures=True)

        # 0.0️⃣ ⭐ [FIX] 立即停止语音系统（最高优先级，防止退出过程中继续播报）
        # 必须在停止所有 QTimer 之前，确保 voice_batch_timer 不再触发新任务
        try:
            if hasattr(self, 'voice_batch_timer') and self.voice_batch_timer:
                self.voice_batch_timer.stop()
            if hasattr(self, 'voice_batch_buffer'):
                self.voice_batch_buffer.clear()
            if hasattr(self, 'voice_thread') and self.voice_thread:
                logger.debug("🛑 [closeEvent] Pre-stop voice system immediately...")
                self.voice_thread.stop()
                self.voice_thread = None
        except Exception as _ve:
            logger.debug(f"Voice pre-stop error (non-critical): {_ve}")
        
        # 0.15️⃣ 停止 SBC 自动刷新 Timer
        if hasattr(self, "_sbc_timer") and self._sbc_timer:
            try:
                self._sbc_timer.stop()
                self._sbc_timer.deleteLater()
            except:
                pass
            self._sbc_timer = None

        # 0.16️⃣ 停止所有 SBC 线程
        if hasattr(self, "_sbc_windows"):
            for win, state in list(self._sbc_windows.items()):
                thread = state.get('thread')
                if thread and thread.isRunning():
                    thread.quit()
                    thread.wait(500)
            self._sbc_windows.clear()
        
        if hasattr(self, "_sbc_req_thread") and self._sbc_req_thread and self._sbc_req_thread.isRunning():
            self._sbc_req_thread.quit()
            self._sbc_req_thread.wait(500)

        # 0.17️⃣ 反注册全局事件过滤器，彻底释放事件循环引用
        if hasattr(self, 'input_filter') and self.input_filter:
            try:
                QApplication.instance().removeEventFilter(self.input_filter)
            except Exception:
                pass
            self.input_filter = None

        # 0.25️⃣ 停止所有 Qt Timer
        for attr in dir(self):
            obj = getattr(self, attr)
            if isinstance(obj, QTimer):
                try:
                    obj.stop()
                except:
                    pass


        # 0.31️⃣ 清理打开的 SBC 回放窗口
        if hasattr(self, '_sbc_test_windows'):
            for win in self._sbc_test_windows:
                try:
                    if win.isVisible():
                        win.close()
                except:
                    pass
            self._sbc_test_windows.clear()

        # 0.️4 立即停止语音进程 (防止退出过程中继续播报噪音)

        if hasattr(self, 'voice_thread') and self.voice_thread:
            logger.debug("Closing Voice Broadcast system...")
            try:
                self.voice_thread.stop()
            except Exception as e:
                logger.error(f"Error stopping voice_thread: {e}")
        
        
        # [User Request] 退出时清理 History Manager
        if hasattr(self, 'history_manager_process') and self.history_manager_process and self.history_manager_process.is_alive():
            try:
                self.history_manager_process.terminate()
                self.history_manager_process.join(timeout=1)
                logger.info("History Manager process terminated on exit.")
            except Exception as e:
                logger.error(f"Error closing History Manager: {e}")
                
        # 保存分割器状态
        self.save_splitter_state()
        
        # 显式保存并关闭可手动拖拽和复用的 K 线悬浮详情窗
        if hasattr(self, 'kline_detail_win') and self.kline_detail_win:
            try:
                self.save_window_position_qt(self.kline_detail_win, "kline_detail_window")
                self.kline_detail_win.close()
                self.kline_detail_win.deleteLater()
            except Exception as e:
                logger.error(f"Failed to close/save kline_detail_win: {e}")

        try:
            self.save_window_position_qt_visual(self, "trade_visualizer")
        except Exception as e:
            logger.error(f"Failed to save window position: {e}")

        # 1️⃣ 停止实时数据进程
        if hasattr(self, 'stop_flag'):
            self.stop_flag.value = False
        logger.debug(f'stop_flag.value: {self.stop_flag.value}')

        # 2️⃣ 停止并关闭独立面板 (关键：防止 QThread Destroyed)
        if hasattr(self, 'hotlist_panel') and self.hotlist_panel:
            logger.debug("Closing HotlistPanel...")
            try:
                # 先停止工作线程
                if hasattr(self.hotlist_panel, 'data_worker') and self.hotlist_panel.data_worker:
                    if self.hotlist_panel.data_worker.isRunning():
                        logger.debug("Stopping HotlistPanel data_worker...")
                        self.hotlist_panel.data_worker.stop()
                        # 确保线程完全停止
                        if not self.hotlist_panel.data_worker.wait(3000):
                            logger.warning("HotlistPanel data_worker did not stop, terminating...")
                            self.hotlist_panel.data_worker.terminate()
                            self.hotlist_panel.data_worker.wait(500)
                # 然后关闭面板
                self.hotlist_panel.close()
            except Exception as e:
                logger.warning(f"Error closing hotlist_panel: {e}")

        if hasattr(self, 'signal_log_panel') and self.signal_log_panel:
            logger.debug("Closing SignalLogPanel...")
            try:
                self.signal_log_panel.close()
            except Exception as e:
                logger.warning(f"Error closing signal_log_panel: {e}")

        # 0.2️⃣ 停止所有定时器
        if hasattr(self, 'realtime_timer') and self.realtime_timer:
            self.realtime_timer.stop()
        if hasattr(self, 'command_timer') and self.command_timer:
            self.command_timer.stop()

        # [FIX] 通知 Monitor 进程已退出，以便重置句柄
        try:
            from data_utils import send_code_via_pipe, PIPE_NAME_TK
            # 使用 send_code_via_pipe 发送字典指令
            send_code_via_pipe({"cmd": "VIZ_EXIT"}, logger=logger, pipe_name=PIPE_NAME_TK)
            logger.debug("Sent VIZ_EXIT to Monitor.")
        except Exception as e:
            logger.warning(f"Failed to send VIZ_EXIT to Monitor: {e}")
        # 1.1️⃣ 停止实时数据处理线程 (集中管理)
        self._stop_realtime_process(timeout=3.0) # 退出时给予更充分的等待时间
        
        if hasattr(self, 'refresh_flag'):
            self.refresh_flag.value = False

        if hasattr(self, 'stop_flag'):
            self.stop_flag.value = False
        logger.debug(f'[FinalClean] exit status stop_flag: {self.stop_flag.value}')

        # 3️⃣ 停止 DataLoaderThread (避免 QThread Destroyed 崩溃)
        # 先清理垃圾回收站中的线程
        if hasattr(self, 'garbage_threads'):
            logger.debug(f"Cleaning up {len(self.garbage_threads)} garbage threads...")
            for thread in self.garbage_threads:
                if thread and thread.isRunning():
                    thread.stop()
                    if not thread.wait(1000):
                        thread.terminate()
                        thread.wait(500)
            self.garbage_threads.clear()
        
        # 然后停止主 loader
        if hasattr(self, 'loader') and self.loader:
            logger.debug("Stopping main DataLoaderThread...")
            self.loader.stop()          # 通知线程退出
            self.loader.wait()          # ⬅️ 阻塞直到 run() 结束（关键）
            # if not self.loader.wait(2000):
            #     logger.warning("Main DataLoaderThread did not stop, terminating...")
            #     self.loader.terminate()
            
            self.loader.deleteLater()   # 交给 Qt 事件循环安全释放
            self.loader = None
        
        # 3.4️⃣ 停止 CommandListenerThread (1110)
        if hasattr(self, 'command_listener_thread') and self.command_listener_thread:
            logger.debug("Stopping CommandListenerThread...")
            self.command_listener_thread.stop()
            self.command_listener_thread.wait()   # ⬅️ 同样必须等待
            # if not self.command_listener_thread.wait(2000):
            #     logger.warning("CommandListenerThread did not stop, terminating...")
            #     self.command_listener_thread.terminate()
            self.command_listener_thread.deleteLater()
            self.command_listener_thread = None
            
        # 3.5️⃣ 清理回收站中的线程
        if hasattr(self, 'garbage_threads'):
            while self.garbage_threads:
                t = self.garbage_threads.pop()
                if t.isRunning():
                    logger.debug(f"Stopping scavenger thread: {id(t)}")
                    try:
                        if hasattr(t, 'stop'):
                            t.stop()
                        else:
                            t.quit()
                        t.wait()   # ⬅️ 必须等待线程结束
                    except Exception as e:
                        logger.warning(f"Error stopping thread {id(t)}: {e}")
                t.deleteLater()
        
        # 5️⃣.pre 停止 AlertManager 语音系统 (必须在 wait_all_threads 前执行)
        # [FIX] AlertManager 的 _voice_worker 和 _feedback_loop 线程会阻塞在 queue.get() 上，
        # 如果不先 set stop_event，这些线程会在 sys.exit() 时因解释器拆解 Queue 内部对象而触发 Access Violation
        try:
            am = get_alert_manager()
            am.stop()
        except Exception as _am_err:
            print(f"AlertManager stop error (non-critical): {_am_err}")

        #0.5 5️⃣ 等线程全部结束（这一步必须提前）
        self.wait_all_threads()
        # 当 GUI 关闭时，触发 stop_event
        stop_event.set()

        # [🚀 GRACEFUL] 停止赛马探测器 (提前至 stopLogger 之前以完整打出日志)
        if hasattr(self, 'detector') and self.detector:
            try:
                logger.info("🛑 Stopping BiddingMomentumDetector in Visualizer...")
                self.detector.stop()
            except: pass
            
        # [🚀 GRACEFUL] 停止股票发送器 (提前至 stopLogger 之前以完整打出日志)
        if hasattr(self, 'sender') and self.sender:
            try:
                logger.info("🛑 Closing StockSender in Visualizer...")
                self.sender.close()
            except: pass

        # ⭐ [ROOT-FIX] 物理退出日志前置打入，防止日志模块关闭后信息丢失
        logger.info("👋 Visualizer Process Exiting via os._exit(0)")

        # 3.6️⃣ 停止日志，防止 BrokenPipeError (放在最后一步)
        try:
            from JohnsonUtil.LoggerFactory import stopLogger
            stopLogger()
        except:
            pass

        print(f'closeEvent: OK')
        # Accept the event to close
        event.accept()
        # 6️⃣ 调用父类 closeEvent
        super().closeEvent(event)

        # ⭐ [ROOT-FIX] 终极刹车：使用 os._exit(0) 强制物理退出进程
        # 彻底解决 pyttsx3/COM 句柄残留或 QThread 销毁异常导致的进程退出异常
        # 替换原来的 sys.exit(0) 以避免 SystemExit 异常穿透 PyQt/C++ 导致 access violation 崩溃
        os._exit(0)

    # # ================== 热点自选面板回调 ==================
    # def _toggle_hotlist_panel(self):
    #     """Alt+H: 切换热点面板显示/隐藏"""
    #     if hasattr(self, 'hotlist_panel'):
    #         if self.hotlist_panel.isVisible():
    #             self.hotlist_panel.hide()
    #             logger.info("隐藏热点面板")
    #         else:
    #             self.hotlist_panel.show()
    #             self.hotlist_panel.raise_()  # 确保在最前面
    #             logger.info("显示热点面板")

    def _add_to_hotlist(self):
        """快捷键H: 添加当前股票到热点列表"""
        if not self.current_code:
            logger.info("无当前股票，无法添加热点")
            return
        
        code = self.current_code
        name = self.code_name_map.get(code, "")
        
        # 获取当前价格
        price = 0.0
        if not self.df_all.empty and code in self.df_all.index:
            row = self.df_all.loc[code]
            price = row.get('close', row.get('price', 0))
        elif not self.day_df.empty:
            price = self.day_df['close'].iloc[-1] if 'close' in self.day_df.columns else 0
            
        # [NEW] 从 K 线获取最新的最后交易时间，用于复盘添加自选时精准记录该交易时刻
        add_time = None
        if not self.day_df.empty:
            try:
                last_dt = str(self.day_df.index[-1]).strip()
                if len(last_dt) == 10:
                    add_time = f"{last_dt} {datetime.now().strftime('%H:%M:%S')}"
                elif len(last_dt) > 10:
                    add_time = last_dt
            except Exception as e:
                logger.error(f"Error calculating K-line add_time: {e}")
        
        if hasattr(self, 'hotlist_panel'):
            if self.hotlist_panel.contains(code):
                logger.info(f"热点已存在: {code} {name}")
            else:
                success = self.hotlist_panel.add_stock(code, name, float(price), "手动添加", add_time=add_time)
                if success:
                    logger.info(f"🔥 添加热点: {code} {name} @ {float(price):.2f} at {add_time or '当前时间'}")
                    # 如果面板隐藏，自动显示
                    if not self.hotlist_panel.isVisible():
                        self.hotlist_panel.show()

    def _on_hotlist_stock_selected(self, code: str, name: str):
        """[UPGRADE] 热点列表联动: 切换股票并解析历史时间锚点"""
        if not code: return
        
        actual_code = code
        signal_date = None
        signal_price = 0.0
        label = "联动"
        
        # 1. 解析复合指令 code|realtime=false|signal_type=follow|signal_date=...|signal_price=...
        if "|" in code:
            parts = code.split("|")
            actual_code = parts[0]
            for p in parts[1:]:
                if p.startswith("signal_date="):
                    signal_date = p.split("=")[1]
                elif p.startswith("signal_type="):
                    st = p.split("=")[1]
                    # 文字精简：跟单, 观察, 热点
                    label = {"hotlist": "热点", "follow": "🎯 跟单", "watchlist": "📊 观察"}.get(st, "联动")
                elif p.startswith("signal_price="):
                    try: signal_price = float(p.split("=")[1])
                    except: pass

        # 🚀 [FIX] 必须包含 code 键且确保 timestamp 命名一致，否则 update_rendering 会判定联动无效
        if signal_date:
            self.active_time_linkage = {
                'code': actual_code,
                'timestamp': signal_date,
                'label': label,
                'price': signal_price if signal_price > 0 else None,
                'auto_scroll': True
            }
            logger.debug(f"[Linkage] High-precision linkage activated: {actual_code} @ {signal_date} (Type: {label}, Price: {signal_price})")
        else:
            # 清理旧联动（除非是显式的跨窗口联动，这里由于是 Hotlist 点击，我们希望清理上一次的状态）
            if hasattr(self, 'active_time_linkage'):
                self.active_time_linkage = {}

        # 3. 执行加载或刷新 (通过传参告知 load_stock_by_code 不要误清理联动状态)
        if actual_code != self.current_code:
            self.load_stock_by_code(actual_code, name, signal_date=signal_date, signal_price=signal_price)
        else:
            # 代码相同，仅刷新渲染层以更新标尺位置
            self.render_charts(actual_code, self.day_df, getattr(self, 'tick_df', None), force=True)
    
    def _on_hotlist_voice_alert(self, code: str, msg: str):
        """热点面板语音通知 - 同时更新信号日志面板"""
        try:
            # 1. 过滤逻辑：买卖、低开走高、强势
            is_valid = any(kw in msg for kw in ['买入', '卖出', '低开走高', '强势'])
            if not is_valid:
                return

            # ⚡ [NEW] 细化过滤：低开走高模型 只要 早盘最低点即开盘点 的个股
            # if '低开走高' in msg and not any(kw in msg for kw in ['强势', '买入', '卖出']):
            #     if hasattr(self, 'df_all') and not self.df_all.empty and code in self.df_all.index:
            #         row = self.df_all.loc[code]
            #         o = row.get('open', 0)
            #         l = row.get('low', 0)
            #         if o > l > 0:
            #             return

            is_muted = hasattr(self, 'hotlist_panel') and self.hotlist_panel._voice_paused
            
            # 2. 更新信号日志面板 (详尽信息模式)
            if hasattr(self, 'signal_log_panel'):
                timestamp = datetime.now().strftime('%H:%M:%S')
                name = self.code_name_map.get(code, code)
                pattern = 'ALERT'
                if '状态变更' in msg:
                    pattern = 'STATUS'
                
                full_detail = f"[{timestamp}] {name}({code}) {msg}"
                
                if not self.signal_log_panel.isVisible():
                    self.signal_log_panel.show()
                    self.signal_log_panel.raise_()
                self.signal_log_panel.append_log(code, name, pattern, full_detail, is_high_priority=False)
            
            # 3. 播放语音
            # ⚡ [REMOVED] 已重构，由 signal_log_panel.log_added 信号统一触发同步播报
            # if hasattr(self, 'voice_thread') and self.voice_thread:
            #     if not is_muted:
            #         self.voice_thread.speak(f"{msg}")
            else:
                logger.debug(f"Voice thread not available, skipping: {msg}")
        except Exception as e:
            logger.error(f"Hotlist voice alert error: {e}")


    def _on_hotlist_double_click(self, code: str, name: str, add_price: float):
        """[UPGRADE] 热点列表双击: 切换股票并打开详情弹窗 (支持跟单时间联动)"""
        if not code: return
        
        actual_code = code
        signal_date = None
        signal_price = add_price # 优先使用传入的 add_price
        
        # 1. 解析复合指令 (针对 跟单/观察 等带时间戳的信号)
        if "|" in code:
            parts = code.split("|")
            actual_code = parts[0]
            for p in parts[1:]:
                if p.startswith("signal_date="):
                    signal_date = p.split("=")[1]
                elif p.startswith("signal_price="):
                    try: 
                        parsed_price = float(p.split("=")[1])
                        if parsed_price > 0: signal_price = parsed_price
                    except: pass
        
        logger.info(f"打开热点详情: {actual_code} {name} (信号价: {signal_price:.2f}, 时间: {signal_date})")
        
        # 2. 执行联动切换 (如果是跟单信号，自动跳转到对应时间)
        if signal_date:
            self.active_time_linkage = {
                'code': actual_code,
                'timestamp': signal_date,
                'label': "跟单联动",
                'price': signal_price if signal_price > 0 else None,
                'auto_scroll': True
            }
        
        # 3. 先加载该股票数据（确保K线预览可用）
        if actual_code != self.current_code:
            self.load_stock_by_code(actual_code, name, signal_date=signal_date, signal_price=signal_price)
        else:
            self.render_charts(actual_code, self.day_df, getattr(self, 'tick_df', None), force=True)
        
        # 4. 打开详情弹窗
        popup = HotSpotPopup(actual_code, name, signal_price, self)
        
        # 连接弹窗信号
        popup.group_changed.connect(lambda c, g: self._on_popup_group_changed(c, g))
        popup.stop_loss_set.connect(lambda c, sl: self._on_popup_stop_loss(c, sl))
        popup.item_removed.connect(lambda c: self._on_popup_remove(c))
        
        # 更新弹窗中的当前价格
        if not self.df_all.empty and actual_code in self.df_all.index:
            row = self.df_all.loc[actual_code]
            current_price = float(row.get('close', row.get('price', signal_price)))
            popup.update_price(current_price)
        
        popup.exec()

    def _on_popup_group_changed(self, code: str, new_group: str):
        """弹窗分组变更回调"""
        if hasattr(self, 'hotlist_panel'):
            self.hotlist_panel._set_group(code, new_group)
            logger.info(f"更新分组: {code} -> {new_group}")

    def _on_popup_stop_loss(self, code: str, stop_loss: float):
        """弹窗止损设置回调"""
        # TODO: 将止损写入数据库并在实时监控中使用
        logger.info(f"设置止损: {code} @ {stop_loss:.2f}")

    def _on_popup_remove(self, code: str):
        """弹窗移除回调"""
        if hasattr(self, 'hotlist_panel'):
            self.hotlist_panel.remove_stock(code)
            logger.info(f"从热点移除: {code}")


def run_visualizer(initial_code=None, df_all=None):
    """
    启动 Visualizer GUI。
    - initial_code: optional str, 首次加载的股票 code
    - df_all: optional pd.DataFrame, 用于主程序同步数据
    """
    app = QApplication(sys.argv)
    window = MainWindow()
    
    # 如果有 df_all, 直接更新
    if df_all is not None:
        window.update_df_all(df_all)
    
    # Load initial code
    if initial_code:
        if len(initial_code) == 6 or len(initial_code) == 8:
            window.load_stock_by_code(initial_code)
    
    window.show()
    sys.exit(app.exec())

def main(initial_code='000002', stop_flag=None, log_level=None, debug_realtime=False, command_conn=None):
    # ------------------ Signal Ignoring ------------------
    try:
        import signal
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, signal.SIG_IGN)
        if sys.platform.startswith("win"):
            import ctypes
            try:
                ctypes.windll.kernel32.SetConsoleCtrlHandler(None, True)
            except Exception:
                pass
    except Exception:
        pass

    import pyqtgraph as pg
    pg.setConfigOptions(antialias=True)
    # ⭐ 启用底层故障捕捉，以便锁定 QThread Destroyed 等 C++ 报错
    try:
        import faulthandler
        if sys.stderr is not None:
            faulthandler.enable()
    except Exception:
        pass

    # ------------------ 1. Logger ------------------
    if log_level is not None:
        logger.setLevel(log_level.value)

    # ------------------ 2. Primary/Secondary ------------------
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1) # Windows 下不要开启 SO_REUSEADDR 否则可以重复绑定
    stop_flag = stop_flag if stop_flag else mp.Value('b', True)
    # import ipdb;ipdb.set_trace()
    
    try:
        server_socket.bind((IPC_HOST, IPC_PORT))
        server_socket.listen(5)  # backlog > 1
        is_primary_instance = True
        print(f"Listening on {IPC_HOST}:{IPC_PORT}")
    except OSError:
        is_primary_instance = False
        print(f"Listening 被占用 {IPC_HOST}:{IPC_PORT}")

    # ------------------ 3. Secondary ------------------
    if not is_primary_instance:
        code_to_send = initial_code if initial_code else (sys.argv[1] if len(sys.argv) > 1 else None)
        # ⭐ [FIX] 解析 "CODE|resample=X" 格式，只发送纯股票代码
        if code_to_send and '|' in str(code_to_send):
            code_to_send = str(code_to_send).split('|', 1)[0].strip()
        if code_to_send:
            # 尝试多次连接，保证 Primary 还没完全 accept 也能发
            for _ in range(5):
                try:
                    client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    client_socket.connect((IPC_HOST, IPC_PORT))
                    client_socket.send(f"CODE|{code_to_send}".encode("utf-8"))
                    client_socket.close()
                    break
                except Exception:
                    time.sleep(0.05)
            else:
                print(f"Failed to send command: {code_to_send}")
        sys.exit(0)

    # ------------------ 4. Primary: 启动 GUI ------------------
    ret = 1
    try:
        app = QApplication(sys.argv)
        window = MainWindow(stop_flag, log_level, debug_realtime, command_conn=command_conn)
        
        # ⭐ [Refactor] 将 ListenerThread 移入 window 内部管理，确保统一清理
        window.command_listener_thread = CommandListenerThread(server_socket)
        # ⭐ [FIX] 使用 process_ipc_command 处理所有 IPC 指令 (含 SIGNAL)
        window.command_listener_thread.command_received.connect(window.process_ipc_command)
        window.command_listener_thread.dataframe_received.connect(window.on_dataframe_received)
        window.command_listener_thread.start()

        start_code = initial_code
        # ⭐ [FIX] 解析 instock_MonitorTK 传入的 "CODE|resample=X" 格式
        start_resample = None
        if start_code and '|' in str(start_code):
            parts = str(start_code).split('|', 1)
            start_code = parts[0].strip()
            # 解析 resample 参数
            for p in parts[1:]:
                if p.startswith('resample='):
                    start_resample = p.split('=', 1)[1].strip()
            logger.info(f"[main] Parsed payload: code={start_code} resample={start_resample}")
        
        if start_resample:
            window.on_resample_changed(start_resample)
            # ⭐ [FIX] 立即停止因启动初始化时触发的 50ms 防抖计时器，防止与下方 singleShot 冲突导致二次冗余加载
            if hasattr(window, '_resample_debounce_timer'):
                window._resample_debounce_timer.stop()
            window._pending_resample_key = None

        # ------------------ 5. 显示 GUI ------------------
        window.show()
        # [FIX] 延迟加载确保窗口已经正确完成矩阵计算，防止初次启动时K线 Scatter 图标由于0x0视口丢失
        if start_code is not None:
            QTimer.singleShot(50, lambda: window.load_stock_by_code(start_code))
        elif len(sys.argv) > 1:
            start_code_cli = sys.argv[1]
            if len(start_code_cli) in (6, 8):
                QTimer.singleShot(50, lambda: window.load_stock_by_code(start_code_cli))

        # [FIX] Connect aboutToQuit to ensure cleanup happens while event loop is still running
        app.aboutToQuit.connect(window.close)

        ret = app.exec()  # 阻塞 Qt 主循环

    except Exception as e:
        logger.error(f"Error during GUI initialization or execution: {e}")
        import traceback
        traceback.print_exc()
        if stop_flag:
            stop_flag.value = False
        sys.exit(1)
    finally:
        if stop_flag:
            stop_flag.value = False
        sys.exit(ret)


def main_src(initial_code='000002', stop_flag=None, log_level=None, debug_realtime=False, command_conn=None):
    # ⭐ 启用底层故障捕捉
    try:
        import faulthandler
        if sys.stderr is not None:
            faulthandler.enable()
        import signal
        # Handle Ctrl+C (SIGINT) for clean exit
        signal.signal(signal.SIGINT, signal.SIG_DFL) 
    except Exception:
        pass

    # --- 1. 尝试成为 Primary Instance ---
        # logger = LoggerFactory.getLogger()
    if log_level is not None:
        logger.setLevel(log_level.value)

    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    stop_flag = stop_flag if stop_flag else mp.Value('b', True)   # 出厂运行
    try:
        server_socket.bind((IPC_HOST, IPC_PORT))
        server_socket.listen(1)
        is_primary_instance = True
        print(f"Listening on {IPC_HOST}:{IPC_PORT}")
    except OSError:
        is_primary_instance = False
        print(f"Listening 被占用 {IPC_HOST}:{IPC_PORT}")

    # --- 2. Secondary Instance: 发送 code 给 Primary Instance 后退出 ---
    if not is_primary_instance:
        if len(sys.argv) > 1 or initial_code is not None:
            code_to_send = initial_code if initial_code is not None else sys.argv[1]
            try:
                client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                client_socket.connect((IPC_HOST, IPC_PORT))
                client_socket.send(f"CODE|{code_to_send}".encode('utf-8'))
                client_socket.close()
                # print(f"Sent command: {code_to_send}")
            except Exception as e:
                print(f"Failed to send command: {e}")
        sys.exit(0)

    # --- 3. Primary Instance: 启动 GUI ---
    app = QApplication(sys.argv)
    window = MainWindow(stop_flag, log_level, debug_realtime, command_conn=command_conn)
    start_code = initial_code
    # 启动监听线程，处理 socket 消息
    listener = CommandListenerThread(server_socket)
    # ⭐ [FIX] 使用 process_ipc_command 分发指令
    listener.command_received.connect(window.process_ipc_command)
    # listener.dataframe_received.connect(window.update_df_all)
    listener.dataframe_received.connect(window.on_dataframe_received)
    # listener.command_received.connect(lambda: window.raise_())
    # listener.command_received.connect(lambda: window.activateWindow())
    listener.start()

    window.show()
    # 如果 exe 启动时带了参数
    # [FIX] 延迟加载确保窗口已经正确完成矩阵计算，防止初次启动时K线 Scatter 图标由于0x0视口丢失
    if start_code is not None:
        QTimer.singleShot(150, lambda: window.load_stock_by_code(start_code))
    elif len(sys.argv) > 1:
        start_code_cli = sys.argv[1]
        if len(start_code_cli) in (6, 8):
            QTimer.singleShot(150, lambda: window.load_stock_by_code(start_code_cli))
    ret = app.exec()  # 阻塞 Qt 主循环
    # 确保所有后台进程被杀
    stop_flag.value = False
    window.close()  # 触发 closeEvent
    sys.exit(ret)




                
if __name__ == "__main__":
    import multiprocessing as mp
    mp.freeze_support()
    # logger.setLevel(LoggerFactory.INFO)
    import argparse
    LOG_LEVEL_MAP = {
        "debug": LoggerFactory.DEBUG,
        "info": LoggerFactory.INFO,
        "warning": LoggerFactory.WARNING,
        "error": LoggerFactory.ERROR,
    }

    def parse_args():
        parser = argparse.ArgumentParser(description="Realtime Stock Visualizer")

        parser.add_argument(
            "-log",
            "--log-level",
            default="debug",
            choices=LOG_LEVEL_MAP.keys(),
            help="Log level: debug / info / warning / error"
        )

        parser.add_argument(
            "-realtime",
            action="store_true",
            help="Force realtime mode even outside trading hours"
        )

        parser.add_argument(
            "-code",
            default="000002",
            help="Initial stock code"
        )

        parser.add_argument(
            "-full",
            "--full",
            action="store_true",
            help="Show full signal reasons (don't truncate to 8 chars)"
        )

        return parser.parse_args()


    args = parse_args()

    # logger 本身
    logger.setLevel(LOG_LEVEL_MAP[args.log_level])

    # multiprocessing 共享变量
    stop_flag = mp.Value('b', True)
    log_level = mp.Value('i', LOG_LEVEL_MAP[args.log_level])

    realtime = args.realtime
    initial_code = args.code
    
    # [MODIFIED] 极简模式开关：默认开启 (True), 除非指定 --full
    full_mode = getattr(args, 'full', False)
    short_mode = not full_mode

    logger.info(
        f"Starting app | code={initial_code} "
        f"log={args.log_level} debug_realtime={realtime} short={short_mode}"
    )

    try:
        main_win_ref = main(
            initial_code=initial_code,
            stop_flag=stop_flag,
            log_level=log_level,
            debug_realtime=realtime,
            command_conn=None  # CLI 启动模式下暂无外部队列
        )
        if main_win_ref:
            main_win_ref.concise_mode = short_mode
    except KeyboardInterrupt:
        logger.info("Application terminated by user (Ctrl+C).")
        if stop_flag:
            stop_flag.value = False
        sys.exit(0)
    except Exception as e:
        logger.error(f"Critical error in main: {e}")
        import traceback
        traceback.print_exc()
        if stop_flag:
            stop_flag.value = False
        sys.exit(1)

    # logger.setLevel(LoggerFactory.DEBUG)
    # stop_flag =  mp.Value('b', True)   # 出厂运行
    # log_level = mp.Value('i', LoggerFactory.DEBUG)  # 'i' 表示整数
    # debug_realtime = False
    # main(initial_code='000002',stop_flag=stop_flag,log_level=log_level,debug_realtime=debug_realtime)



    # # 1. Try to become the Primary Instance
    # logger.setLevel(LoggerFactory.DEBUG)
    # server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # try:
    #     server_socket.bind((IPC_HOST, IPC_PORT))
    #     server_socket.listen(1)
    #     print(f"Listening on {IPC_HOST}:{IPC_PORT}")
    #     is_primary_instance = True
    # except OSError:
    #     # Port already in use -> Secondary Instance
    #     is_primary_instance = False
    
    # # 2. Secondary Instance Logic: Send args and exit
    # if not is_primary_instance:
    #     if len(sys.argv) > 1:
    #         code_to_send = sys.argv[1]
    #         try:
    #             client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    #             client_socket.connect((IPC_HOST, IPC_PORT))
    #             client_socket.send(code_to_send.encode('utf-8'))
    #             client_socket.close()
    #             print(f"Sent command: {code_to_send}")
    #         except Exception as e:
    #             print(f"Failed to send command: {e}")
    #     else:
    #         print("Visualizer is already running.")
    #         # Bring to front? context dependent.
        
    #     sys.exit(0)

    # # 3. Primary Instance Logic: Start GUI
    # app = QApplication(sys.argv)
    # window = MainWindow()
    
    # # Start Listener
    # listener = CommandListenerThread(server_socket)
    # listener.command_received.connect(window.load_stock_by_code)
    # listener.dataframe_received.connect(window.update_df_all)  # Handle df_all updates
    # listener.command_received.connect(lambda: window.raise_()) # Bring to front
    # listener.command_received.connect(lambda: window.activateWindow())
    # listener.start()

    # window.show()
    
    # # Check CLI args for initial load
    # if len(sys.argv) > 1:
    #     start_code = sys.argv[1]
    #     if len(start_code) == 6 or len(start_code) == 8:
    #          window.load_stock_by_code(start_code)

    # sys.exit(app.exec())


    # import socket

    # # 判断是否有参数
    # code_arg = sys.argv[1] if len(sys.argv) > 1 else None

    # # 单实例逻辑
    # server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # try:
    #     server_socket.bind((IPC_HOST, IPC_PORT))
    #     server_socket.listen(1)
    #     is_primary_instance = True
    # except OSError:
    #     is_primary_instance = False

    # if not is_primary_instance:
    #     if code_arg:
    #         try:
    #             client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    #             client_socket.connect((IPC_HOST, IPC_PORT))
    #             client_socket.send(code_arg.encode('utf-8'))
    #             client_socket.close()
    #             print(f"Sent command: {code_arg}")
    #         except Exception as e:
    #             print(f"Failed to send command: {e}")
    #     sys.exit(0)

    # # Primary Instance
    # open_visualizer(code=code_arg)

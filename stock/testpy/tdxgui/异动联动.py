import os
import sys
import traceback
import requests
import faulthandler
import signal
import pandas as pd
import numpy as np
from pandas import HDFStore
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import time
import json
from datetime import datetime, timedelta, date
from ctypes import wintypes
import ctypes
import shutil
import configparser
from pathlib import Path
from tkcalendar import DateEntry
import psutil
import re
import win32gui
import win32process
import win32api
import win32con
import threading
import multiprocessing
import concurrent.futures
import pyperclip
import random
import queue
import importlib.util
import win32pipe, win32file
import a_trade_calendar
import tkinter as tk
from stock_logic_utils import test_code_against_queries

try:
    import power_mode_client as _pmc
except Exception:
    _pmc = None


def _is_low_power_mode() -> bool:
    try:
        return bool(_pmc.is_low_power_mode()) if _pmc is not None else False
    except Exception:
        return False

# from filelock import FileLock, Timeout
# 全局变量
try:
    import tables
except ImportError:
    tables = None

# 全局锁与线程池
hdf_lock = threading.Lock()
ui_update_lock = threading.Lock()
# 限制后台任务并发数，防止踩内存
worker_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
from history_manager import QueryHistoryManager

from sys_utils import get_app_root, get_base_path, get_conf_path, is_packaged_env

BASE_DIR = get_base_path()
try:
    os.chdir(BASE_DIR)
except Exception:
    pass
monitor_windows = {}  # 存储监控窗口实例

WINDOW_GEOMETRIES = {}
COLUMN_WIDTHS = {}
rules_tree = None
GLOBAL_TOP_ALL = None
WINDOWS_BY_ID = {}
save_timer = None


alerts_rules = {}       # {code: [ {field, op, value}, ... ]}
alerts_enabled = {}   # 每个股票的报警开关状态
alerts_buffer = []      # 临时报警缓存
alerts_history = []
alert_window = None
alert_tree = None
alert_moniter_bring_front = False
# 报警中心排序记录
alert_sort_column = None
alert_sort_reverse = False

root = None
stock_tree = None
context_menu = None
code_entry = None  # 添加全局 Entry 变量

realdatadf = pd.DataFrame()  # 存储股票异动数据的DataFrame
last_updated_time = None # 记录上次更新时间
realdatadf_lock = threading.Lock() # 为 loaddf 创建一个全局锁
update_interval_minutes = 10

# --- [NEW] IPC 可视化联动全局状态 (VISUALIZER) ---
_vis_last_link_key = None
vis_var = None # 将在 __main__ 中初始化为 BooleanVar
alert_link_var = None # 报警中心联动开关变量
link_code_var = None  # 是否将联动代码填入主搜索框

start_init = 0
scheduled_task = None
viewdf = pd.DataFrame()
query_history_mgr = None
history_filter_var = None
history_filter_enabled = None
executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
result_queue = queue.Queue()
today_tdx_df = pd.DataFrame()
history_manager_process = None
history_manager_window = None # [NEW] 用于多线程/Toplevel 模式下的窗口去重

# 停止信号
stop_event = threading.Event()
worker_thread = None   # 保存后台线程
after_tasks = {}
screen_width = 0
screen_height = 0

ALERT_COOLDOWN = 5 * 60  # 冷却时间，单位秒
last_alert_times = {}  # 记录每个股票每条规则上次报警时间
sina_data_last_updated_time = None
sina_data_df = None
pytables_status = None
EnumWindows = ctypes.windll.user32.EnumWindows
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))
GetWindowText = ctypes.windll.user32.GetWindowTextW
GetWindowTextLength = ctypes.windll.user32.GetWindowTextLengthW
IsWindowVisible = ctypes.windll.user32.IsWindowVisible
date_entry = None
codelist = []
ths_code=[]
send_stock_code = None
PIPE_NAME = r"\\.\pipe\my_named_pipe"
# 保存每个 stock_code/item_id 的刷新状态
refresh_registry = {}  # {(tree, window_info, item_id): {"after_id": None}}
# 控制更新节流
UPDATE_INTERVAL = 30  # 秒，更新UI最小间隔
last_update_time = 0
message_cache = []  # 缓存队列
# -------------------------
# IPC 可视化联动全局变量
# -------------------------
_vis_last_linkage_data = None
_vis_select_code = None
_vis_debounce_sec = 0.5
qt_process = None

import argparse
import logging
from logging.handlers import RotatingFileHandler
class LoggerWriter:
    """将 print 输出重定向到 logger"""
    def __init__(self, level_func):
        self.level_func = level_func
        self._is_logging = False  # 防止递归

    def write(self, message):
        if not message.strip():
            return
        if self._is_logging:
            return
        try:
            self._is_logging = True
            for line in message.rstrip().splitlines():
                self.level_func(line)
        finally:
            self._is_logging = False

    def flush(self):
        pass

def init_logging(log_file="appTk.log", level=logging.INFO, redirect_print=True,show_detail=True):
    """初始化全局日志"""
    # logger\.info\((?!f)  查找没有f  loggger.info(
    # logger\.info\((?!f)[^,)]*,\s*\w+    查找没有f 加,
    #   ^(?!\s*#).*?logger\.info\((?!f)[^,)]*,\s*\w+   查找没有f 加, 排除#
    logger = logging.getLogger("MonitorDFCF")
    logger.setLevel(level)

    if not logger.handlers:
        formatter = logging.Formatter('[%(asctime)s] %(levelname)s:%(name)s: %(message)s')
        if show_detail:
            formatter = logging.Formatter("[%(asctime)s] %(levelname)s:%(filename)s(%(funcName)s:%(lineno)s): %(message)s")
            ch_formatter = logging.Formatter("[%(asctime)s] %(levelname)s:%(filename)s(%(funcName)s:%(lineno)s): %(message)s");
        else:
            formatter = logging.Formatter("(%(funcName)s:%(lineno)s): %(message)s")
            ch_formatter = logging.Formatter("(%(funcName)s:%(lineno)s): %(message)s");
        
        # handler.setFormatter(handler_logformat)
        # ch.setFormatter(ch_formatter)
        # logger.addHandler(ch)
        # logger.addHandler(handler)

        # fh = logging.FileHandler(log_file, encoding="utf-8")
        # ✅ 使用 RotatingFileHandler：超过 1MB 自动轮转
        fh = RotatingFileHandler(
            log_file, 
            maxBytes= 5 * 1024 * 1024,  # 1MB
            backupCount=3,         # 最多保留3个历史日志
            encoding="utf-8"
        )
        fh.setFormatter(formatter)
        logger.addHandler(fh)

        ch = logging.StreamHandler()
        ch.setFormatter(ch_formatter)
        logger.addHandler(ch)

    logger.propagate = False

    # ⚠️ 调试时禁用 print 重定向
    if redirect_print and multiprocessing.current_process().name == 'MainProcess':
        sys.stdout = LoggerWriter(logger.info)
        sys.stderr = LoggerWriter(logger.error)

    def handle_exception(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logger.error("未捕获异常:", exc_info=(exc_type, exc_value, exc_traceback))

    sys.excepthook = handle_exception

    logger.info("日志初始化完成")
    return logger

logger = init_logging(log_file=os.path.join(BASE_DIR, 'monitor_dfcf.log'), redirect_print=False)

# --- 故障诊断：faulthandler 与 SIGBREAK 注册 ---
if sys.stderr is not None:
    faulthandler.enable()
if sys.platform.startswith("win") and hasattr(signal, "SIGBREAK"):
    try:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGBREAK, lambda s, f: faulthandler.dump_traceback())
            logger.info("✅ SIGBREAK (Ctrl+Break) registered for stack dump")
        else:
            logger.warning("⚠️ SIGBREAK skipped: not main thread")
        
        # 2. keyboard 热键诊断（主力）
        if multiprocessing.current_process().name == "MainProcess":
            try:
                import keyboard
                keyboard.add_hotkey("ctrl+alt+d", lambda: faulthandler.dump_traceback())
                logger.info("✅ Keyboard hotkey 'ctrl+alt+d' registered for stack dump")
            except ImportError:
                logger.warning("⚠️ keyboard module not found, hotkey skipped")
    except Exception as e:
        logger.warning(f"⚠️ SIGBREAK/Hotkey register failed: {e}")

def pipe_server(update_callback):
    """
    命名管道服务器线程
    """
    pipe = win32pipe.CreateNamedPipe(
        PIPE_NAME,
        win32pipe.PIPE_ACCESS_DUPLEX,
        win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_WAIT,
        win32pipe.PIPE_UNLIMITED_INSTANCES,
        65536, 65536, 0, None
    )
    logger.info("管道服务器启动，等待连接...")

    while True:
        win32pipe.ConnectNamedPipe(pipe, None)
        try:
            while True:
                err, data = win32file.ReadFile(pipe, 65536)
                # logger.info(f'err : {err} data :{data}')
                # if err == 0 and data:
                #     code = data.decode("utf-8")
                #     update_callback(code)
                # else:
                #     # logger.info(f'err : {err} data :{data}')
                #     break
                # 1. 解码字符串
                # 1. bytes -> str
                text = data.decode("utf-8")  # 注意这里 decode
                # 2. str -> dict
                try:
                    stock_info = json.loads(text)
                except json.JSONDecodeError:
                    stock_info = text  # 如果不是 JSON 就原样使用
                # 3. 调用回调（异动联动 search）
                update_callback(stock_info)
        except Exception as e:
            # logger.info("读取数据异常:", e)
            pass
        finally:
            # logger.info("DisconnectNamedPipe:")
            win32pipe.DisconnectNamedPipe(pipe)

# logger.info(f'_get_win32_exe_path() : {_get_win32_exe_path()}')

# logger.info(f'_get_win32_exe_path() : {_get_win32_exe_path()}')

# --- 使用示例 ---
# base_dir = get_base_path()
# config_path = os.path.join(base_dir, "conf.ini") 
# # 确保 conf.ini 放在你的原始 .py 脚本所在的目录

# def get_base_path():
#     """
#     プログラム実行時のベースパスを取得する。
#     PyInstallerでexe化された場合でも、実行ファイルのディレクトリを返す。
#     """
#     if getattr(sys, 'frozen', False):
#         # PyInstallerでexe化された場合
#         return os.path.dirname(os.path.abspath(sys.executable))
#     else:
#         # 通常の.pyファイルとして実行された場合
#         return os.path.dirname(os.path.abspath(__file__))


def open_detailed_analysis(root):
    """打开详细系统分析窗口 (支持窗口复用与自动恢复位置)
    
    该窗口独立于 open_realtime_monitor 窗口，关闭实时监控窗口时不会一并关闭。
    """

    analysis_win = tk.Toplevel(root)  # 父窗口为主窗口，而非 log_win
    _detailed_analysis_win = analysis_win
    analysis_win.title("Realtime System Analysis (PID: %d)" % os.getpid())
    
    # 使用 WindowMixin 加载位置
    # window_id = "SystemAnalysis"
    # load_window_position(analysis_win, window_id, default_width=700, default_height=280)
    # Add scrollbar to text area
    analysis_win.geometry("700x280")
    atext_frame = tk.Frame(analysis_win)
    atext_frame.pack(fill="both", expand=True, padx=10, pady=10)
    
    analysis_text = tk.Text(atext_frame, font=("Consolas", 10), wrap="none")
    as_vsb = tk.Scrollbar(atext_frame, orient="vertical", command=analysis_text.yview)
    as_hsb = tk.Scrollbar(atext_frame, orient="horizontal", command=analysis_text.xview)
    analysis_text.configure(yscrollcommand=as_vsb.set, xscrollcommand=as_hsb.set)
    
    as_vsb.pack(side="right", fill="y")
    as_hsb.pack(side="bottom", fill="x")
    analysis_text.pack(side="left", fill="both", expand=True)
    
    def refresh_analysis():
        if not analysis_win.winfo_exists():
            return
        
        try:
            import psutil
            current_process = psutil.Process()
            children = current_process.children(recursive=True)
            
            report = [
                f"=== System Resource Report ({time.strftime('%Y-%m-%d %H:%M:%S')}) ===",
                f"OS: {sys.platform} | Main PID: {current_process.pid}",
                "-" * 60
            ]
            
            # Process breakdown
            procs = [(current_process, "Main UI Window")]
            for c in children:
                try:
                    cmdline = " ".join(c.cmdline())
                    role = "Sub-Process"
                    if "resource_tracker" in cmdline: role = "Resource Tracker"
                    elif "multiprocessing.managers" in cmdline: role = "SyncManager (Proxy Server)"
                    elif "fetch_and_process" in cmdline or any("data_utils" in arg for arg in c.cmdline()): role = "Data Fetcher Process"
                    procs.append((c, role))
                except: continue
                
            total_rss = 0
            total_uss = 0
            total_commit = 0
            for p, role in procs:
                try:
                    full_info = p.memory_full_info()
                    rss = full_info.rss / 1024 / 1024
                    uss = full_info.uss / 1024 / 1024  # Private Working Set
                    # 'private' in memory_full_info on Windows is the Commit Size (Total Requested)
                    commit = full_info.private / 1024 / 1024
                    
                    cpu = p.cpu_percent(interval=None)
                    p_name = p.name()
                    report.append(f"PID: {p.pid:<6} | {p_name:<10} | {uss:>6.1f} MB (RAM) | {rss:>6.1f} MB (Shared) | {cpu:>4.1f}% | {role:<20}")
                    total_rss += rss
                    total_uss += uss
                    total_commit += commit
                except: report.append(f"PID: {p.pid:<6} | Failed to read process info")
            
            report.append("-" * 75)
            report.append(f"TASK MANAGER ESTIMATE (ACTIVE RAM): {total_uss:.1f} MB")
            report.append(f"TOTAL PHYSICAL RESIDENT (RSS):     {total_rss:.1f} MB")
            report.append(f"SYSTEM COMMIT MEMORY (REQUESTED):  {total_commit:.1f} MB")
            report.append("\nℹ️ Note: 'RAM' is primary memory. 'Requested' (~1.5GB) is virtual reserved space.")
            report.append("=" * 75)
            
            
            analysis_text.delete(1.0, tk.END)
            analysis_text.insert(tk.END, "\n".join(report))
        except Exception as e:
            analysis_text.insert(tk.END, f"\nFatal Error in Analysis: {e}")
        
        analysis_win.after(30000 if _is_low_power_mode() else 5000, refresh_analysis)  # 低功耗降频至 30s
    
    def on_analysis_close():
        # save_window_position(analysis_win, "SystemAnalysis")
        _detailed_analysis_win = None
        analysis_win.destroy()

    analysis_win.protocol("WM_DELETE_WINDOW", on_analysis_close)
    analysis_win.bind("<Escape>", lambda e: on_analysis_close())
    refresh_analysis()

class SafeHDFStore(HDFStore):
    """
    精简只读版本的 SafeHDFStore：
    - 自动等待锁文件释放，避免读取冲突
    - 不做写入和压缩操作
    """
    def __init__(self, fname, mode='r', **kwargs):
        self.fname = fname
        self.mode = mode
        self._lock = self.fname + ".lock"
        logger.info(f'self._lock : {self._lock}')
        self._flock = None
        self.countlock = 0

        # 如果文件不存在，直接报错
        if not os.path.exists(self.fname):
            raise FileNotFoundError(f"HDF5 file not found: {self.fname}")

        # 等待锁释放
        if mode == 'r':
            self._wait_for_lock()

        # 调用父类初始化
        super().__init__(self.fname, mode='r', **kwargs)

    # ===== 锁等待 =====
    def _wait_for_lock(self):
        wait_count = 0
        while os.path.exists(self._lock):
            wait_count += 1
            logger.info(f"锁文件存在，读操作等待中... 已等待 {wait_count} 秒")
            time.sleep(1)
        logger.info("锁已释放，读操作继续。")

    # ===== 上下文管理 =====
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        super().__exit__(exc_type, exc_val, exc_tb)



BASE_DIR = get_base_path()
code_file_name = get_conf_path("code_ths_other.json", BASE_DIR)
MONITOR_LIST_FILE = get_conf_path("monitor_list.json", BASE_DIR)
CONFIG_FILE = get_conf_path("window_config.json", BASE_DIR)
ALERTS_FILE = get_conf_path("alerts.json", BASE_DIR)
CUSTOM_FOCUS_FILE = get_conf_path("custom_focus_stocks.json", BASE_DIR)
custom_focus_stocks = set()  # 专属关注的股票代码集合 (6位字符串)
ARCHIVE_DIR = os.path.join(BASE_DIR, "archives")
DARACSV_DIR = os.path.join(BASE_DIR, "datacsv")
SEARCH_HISTORY_FILE: str = get_conf_path("query_history.json", BASE_DIR)
filterCONFIG_FILE = get_conf_path("filter_stock_codes.json", BASE_DIR)  # 可以放开机自动加载的 code_list
os.makedirs(ARCHIVE_DIR, exist_ok=True)
os.makedirs(DARACSV_DIR, exist_ok=True)

def check_hdf5():
    # 检查 tables 是否可用
    global pytables_status
    # 检查 PyTables
    tables_available = importlib.util.find_spec("tables") is not None
    if not tables_available:
        logger.info("缺少 PyTables，HDFStore 功能将被禁用。")

    # 检查 MKL
    mkl_available = False
    pytables_status = True

    def detect_blas_backend():
        import numpy.__config__ as np_config
        config = {}
        for name in dir(np_config):
            if name.endswith("_info"):
                try:
                    value = getattr(np_config, name)
                    if value and "NOT AVAILABLE" not in str(value):
                        config[name] = value
                except Exception:
                    pass
        
        if any("mkl" in k.lower() for k in config.keys()):
            return "MKL"
        elif any("openblas" in k.lower() for k in config.keys()):
            return "OpenBLAS"
        elif any("blis" in k.lower() for k in config.keys()):
            return "BLIS"
        else:
            return "Unknown"

    # def list_blas_libraries():
    #     import numpy as np
    #     blas_libraries = []
    #     # 遍历 numpy.__config__ 的所有属性
    #     for attr in dir(np.__config__):
    #         if attr.endswith("_info"):
    #             try:
    #                 info = getattr(np.__config__, attr)
    #                 if isinstance(info, dict) and "libraries" in info:
    #                     blas_libraries.extend(info["libraries"])
    #             except Exception:
    #                 pass
    #     return blas_libraries

    # logger.info("BLAS/LAPACK libraries:", list_blas_libraries())
    # def check_blas():
    #     import numpy as np
    #     import ctypes.util 
    #     # for name in list(np.__config__.blas_opt_info.get("libraries", [])):
    #     #     logger.info("BLAS library:", name)

    #     # 进一步检查动态库
    #     for dll in ctypes.util.find_library("mkl_rt"), ctypes.util.find_library("openblas"):
    #         logger.info("Found DLL:", dll)
    # check_blas()


    if detect_blas_backend() == 'Unknown':
        logger.info("MKL 不可用，NumPy 可能会慢一些，但程序仍可运行。")
        # pytables_status = False
    # 使用条件判断执行后续代码
    if tables_available and mkl_available:
        pytables_status = True
        if tables:
            tables.parameters.MAX_NUMEXPR_THREADS = 1  # 限制线程数防止 hdf5.dll 冲突
    else:
        logger.info("跳过 HDFStore 操作")
    logger.info(f"BLAS backend:{detect_blas_backend()} pytables_status:{pytables_status}")


def get_ths_code():
    global ths_code,code_file_name
    try:
        if os.path.exists(code_file_name):
            logger.info(f"{code_file_name} exists, loading...")
            with open(code_file_name, "r", encoding="utf-8") as f:
                codelist = json.load(f)['stock']
                # ths_code = [co for co in codelist if co.startswith('60')]
                ths_code = [co for co in codelist]
            logger.info(f"Loaded:{len(ths_code)}")
        else:
            logger.info(f"{code_file_name} not found, creating...")
            data = {"stock": ths_code}
            with open(code_file_name, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception as e:
        import traceback
        logger.error(f"Failed in get_ths_code:\n{traceback.format_exc()}")

def load_code_file(filename):
    """读取 JSON 文件，没有则返回默认结构"""
    if not os.path.exists(filename):
        return {"stock": []}

    try:
        with open(filename, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        # 文件损坏也恢复默认
        return {"stock": []}


def save_code_file(store, filename):
    """写回 JSON 文件"""
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=4)


def load_keywords_from_config():
    """开机自动加载关键字列表，按优先顺序"""
    if os.path.exists(filterCONFIG_FILE):
        try:
            with open(filterCONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception as e:
            print(f"[WARN] load_keywords_from_config error: {e}")
    return []

def load_top_keyword_from_config():
    """读取最上面的关键字（优先级最高）"""
    keywords = load_keywords_from_config()
    if keywords:
        return keywords[0]
    return None

def save_keyword_to_config(new_keyword: str):
    """
    保存关键字到配置：
    - 如果已存在，删除原位置，放到最前面
    - 如果不存在，直接放到最前面
    """
    keywords = load_keywords_from_config()
    if new_keyword in keywords:
        if keywords != keywords[0]:
            keywords.remove(new_keyword)
        else:
            return 
    keywords.insert(0, new_keyword)  # 放到最前面
    try:
        with open(filterCONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(keywords, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[WARN] save_keyword_to_config error: {e}")


def delete_keyword_from_config(keyword: str):
    """从配置中删除关键字"""
    keywords = load_keywords_from_config()
    if keyword in keywords:
        keywords.remove(keyword)
        try:
            with open(filterCONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(keywords, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[WARN] delete_keyword_from_config error: {e}")


def add_code_to_file(code):
    """
    1. 读取文件
    2. 添加 code （自动去重）
    3. 保存文件
    """

    global ths_code,code_file_name
    filename = code_file_name
    store = load_code_file(filename)

    # 保证结构正确
    if "stock" not in store:
        store["stock"] = []

    if code not in store["stock"]:
        store["stock"].append(code)
        save_code_file(store, filename)
        get_ths_code()
        return True  # 成功添加
    else:
        return False  # 已存在，不写入

def get_monitors_info():
    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long)
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_long),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", ctypes.c_long)
        ]

    monitors = []

    def monitor_enum_proc(hMonitor, hdcMonitor, lprcMonitor, dwData):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(hMonitor, ctypes.byref(info))
        rc = info.rcMonitor
        monitors.append({
            "left": rc.left,
            "top": rc.top,
            "right": rc.right,
            "bottom": rc.bottom,
            "width": rc.right - rc.left,
            "height": rc.bottom - rc.top
        })
        return 1  # 继续枚举

    MonitorEnumProc = ctypes.WINFUNCTYPE(ctypes.c_int,
                                         ctypes.c_ulong,
                                         ctypes.c_ulong,
                                         ctypes.POINTER(RECT),
                                         ctypes.c_double)

    ctypes.windll.user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(monitor_enum_proc), 0)

    # 组合桌面
    if monitors:
        all_left = min(m['left'] for m in monitors)
        all_top = min(m['top'] for m in monitors)
        all_right = max(m['right'] for m in monitors)
        all_bottom = max(m['bottom'] for m in monitors)
        combined = {
            "left": all_left,
            "top": all_top,
            "right": all_right,
            "bottom": all_bottom,
            "width": all_right - all_left,
            "height": all_bottom - all_top
        }
    else:
        combined = None

    return combined['width'],combined['height']



def get_monitor_by_point(x, y):
    """返回包含坐标(x,y)的屏幕信息字典"""
    monitors = []
    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long)
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_long),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", ctypes.c_long)
        ]

    def monitor_enum_proc(hMonitor, hdcMonitor, lprcMonitor, dwData):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(hMonitor, ctypes.byref(info))
        rc = info.rcMonitor
        monitors.append({
            "left": rc.left,
            "top": rc.top,
            "right": rc.right,
            "bottom": rc.bottom,
            "width": rc.right - rc.left,
            "height": rc.bottom - rc.top
        })
        return 1

    MonitorEnumProc = ctypes.WINFUNCTYPE(ctypes.c_int,
                                         ctypes.c_ulong,
                                         ctypes.c_ulong,
                                         ctypes.POINTER(RECT),
                                         ctypes.c_double)
    ctypes.windll.user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(monitor_enum_proc), 0)

    for m in monitors:
        if m['left'] <= x < m['right'] and m['top'] <= y < m['bottom']:
            return m
    # 如果没有匹配，返回主屏幕
    if monitors:
        return monitors[0]
    else:
        # fallback
        width, height = get_monitors_info()
        return {"left": 0, "top": 0, "width": width, "height": height}


# 使用示例
screen_width,screen_height, = get_monitors_info()
logger.info(f'screen_width:{screen_width} {screen_height}')
def schedule_task(name, delay_ms, func, *args):
    """带唯一名称的任务调度（重复调度会覆盖旧任务）"""
    global root
    # 如果已存在同名任务 -> 先取消
    if name in after_tasks:
        root.after_cancel(after_tasks[name]["id"])
        after_tasks.pop(name, None)

    # def wrapper():
    #     try:
    #         func(*args)
    #     finally:
    #         # 执行完后清理
    #         after_tasks.pop(name, None)
    def wrapper():
        try:
            func(*args)
        except Exception as e:
            import traceback
            logger.error(f"❌ 任务 {name} 执行异常:\n{traceback.format_exc()}")
        finally:
            after_tasks.pop(name, None)

    task_id = root.after(delay_ms, wrapper)
    after_tasks[name] = {
        "id": task_id,
        "created": time.time(),
        "delay": delay_ms,
        "target": time.time() + delay_ms / 1000.0,
        "func": func,
        "args": args
    }
    return task_id

def cancel_task(name):
    if name in after_tasks:
        root.after_cancel(after_tasks[name]["id"])
        logger.info(f"任务 {name} 已取消")
        after_tasks.pop(name, None)

def show_tasks():
    logger.info("当前任务列表:")
    for name, info in after_tasks.items():
        logger.info(
            f"  Name={name}, ID={info['id']}, "
            f"目标时间={time.strftime('%H:%M:%S', time.localtime(info['target']))}, "
            f"函数={info['func'].__name__}"
        )
        remaining = max(0, info["target"] - time.time())
        logger.info(f"  Name={name}, ID={info['id']}, 剩余={remaining:.1f}s, 目标时间={...}")

    # root.after(2000, show_tasks)

# --------------------
# 启动线程
# --------------------
def start_worker(worker_task,param=None):
    global worker_thread, stop_event
    if worker_thread is not None and worker_thread.is_alive():
        logger.info("Worker running, stopping first...")
        # stop_worker(lambda: actually_start_worker(param))  # 停止完成后再启动
        stop_worker(lambda: actually_start_worker(worker_task,param))  # 停止完成后再启动
    else:
        actually_start_worker(worker_task,param)

def actually_start_worker(worker_task,param=None):
    global worker_thread, stop_event
    stop_event.clear()
    
    def thread_wrapper():
        try:
            worker_task(param)
        except Exception as e:
            import traceback
            logger.error(f"❌ Worker 线程执行异常:\n{traceback.format_exc()}")
            
    worker_thread = threading.Thread(target=thread_wrapper, daemon=True)
    worker_thread.start()
    logger.info("Worker started!")
    check_worker_done()
    return worker_task

def check_worker_done():
    # 检查任务结束更新视图
    global worker_thread, realdatadf
    if worker_thread and worker_thread.is_alive():
        # [🚀 优化] 降低轮询频率，从 2s 延长至 5s，减少无意义的线程状态检查
        root.after(5000, check_worker_done)  
    else:
        logger.info("Worker finished!")
        # [🚀 修复] 自动刷新后，应尊重当前的过滤条件
        quick_refresh_ui(is_auto=True)

# --------------------
# 停止线程
# --------------------
def stop_worker(callback=None):
    """
    停止线程，并在停止完成后执行 callback（可启动新任务）
    """
    global worker_thread, stop_event
    if worker_thread is None or not worker_thread.is_alive():
        if callback:
            callback()
        return

    stop_event.set()  # 通知线程退出
    time.sleep(0.2)

    # 使用 after 定时检查线程状态，不阻塞 GUI
    def check_stop():
        global worker_thread
        if worker_thread is not None and worker_thread.is_alive():
            root.after(100, check_stop)  # 每100ms检查一次
        else:
            logger.info("Worker stopped")
            worker_thread = None
            stop_event.clear()
            if callback:
                callback()

    check_stop()




def get_pids(pname):
    # logger.info(pname)
    # find AutoHotkeyU64.exe
    pids = []
    for proc in psutil.process_iter():
        if pname in proc.name():
            pids.append(proc.pid)
    # logger.info(pids)
    return pids


def get_handles(pid):
    def callback(hwnd, handles):
        if win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd):
            _, found_pid = win32process.GetWindowThreadProcessId(hwnd)

            if found_pid == pid:
                handles.append(hwnd)
            return True

    handles = []
    win32gui.EnumWindows(callback, handles)
    return handles


def get_handle(pname):
    #not find AutoHotkeyU64.exe ths-tdx-web.py
    hwnd = 0
    pids = get_pids(pname)
    for pid in pids:
        handles = get_handles(pid)
        # logger.info(handles)
        for hwnd in handles:
            if IsWindowVisible(hwnd):
                return hwnd
    return hwnd


def get_pids_values(pname):
    # logger.info(pname)
    # find AutoHotkeyU64.exe
    pids = 0
    for proc in psutil.process_iter():
        if pname in proc.name():
            # pids.append(proc.pid)
            pids = proc.pid
    # logger.info(pids)
    return pids


def find_window_by_title_safe(target_title: str):
    # find ths-tdx-web.py
    """
    通过对目标标题使用 re.escape()，安全地查找包含空格和括号的窗口。
    """
    found_windows = []
    # findhwnd = 0
    # 使用 re.escape() 自动转义所有特殊字符
    escaped_title = re.escape(target_title)
    # 使用正则表达式匹配，并忽略大小写
    title_pattern = re.compile(escaped_title, re.IGNORECASE)

    def enum_handler(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            window_title = win32gui.GetWindowText(hwnd)
            # 使用编译后的模式进行搜索
            if title_pattern.search(window_title):
                found_windows.append((hwnd, window_title))
    win32gui.EnumWindows(enum_handler, None)
    return found_windows


FAGE_READWRITE = 0x04  # 偏移地址：0x04的意思就是：在空间上偏移4个内存单元
PROCESS_ALL_ACCESS = 0x001F0FFF
VIRTUAL_MEN = (0x1000 | 0x2000)

kernel32 = ctypes.windll.kernel32
user32 = ctypes.windll.user32

def check_pid(pname,srcpid):
    pid = get_pids(pname)
    return pid == srcpid

def check_pids_all():
    # ['mainfree.exe','hexin.exe']
    tdxpname='tdxw.exe'
    thspname='hexin.exe'
    dfcfpname='mainfree.exe'
    global tdx_pid, ths_pid,dfcf_pid
    if not check_pid(tdxpname,tdx_pid):
        tdx_pid = get_pids(tdxpname)
        logger.info(f'tdx_pid:{tdx_pid}')
        find_tdx_window()
    if not check_pid(dfcfpname,dfcf_pid):
        global dfcf_process_hwnd
        dfcf_pid = get_pids('mainfree.exe')
        logger.info(f'dfcf_pid:{dfcf_pid}')
        dfcf_process_hwnd = get_handle('mainfree.exe')
    if not check_pid(thspname,ths_pid):
        global ths_process_hwnd,ths_prc_hwnd
        ths_pid = get_pids(thspname)
        logger.info(f'ths_pid:{ths_pid}')
        find_ths_window()

def ths_prc_hwnd(procname='hexin.exe'):
    global ths_process_hwnd
    pl = psutil.pids()
    for pid in pl:
        try:
            # 进程id 获取进程名 转化为小写
            if psutil.Process(pid).name().lower() == 'hexin.exe':
                # isinstance() 函数来判断一个对象是否是一个已知的类型 pid 是 int类型
                if isinstance(pid, int):
                    # 打开一个已存在的进程对象hexin.exe，并返回进程的句柄
                    ths_process_hwnd = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, int(pid))  # 申请内存所在的进程句柄
                    return ths_process_hwnd
        except psutil.NoSuchProcess:  # Catch the error caused by the process no longer existing
            logger.info(f"NoSuchProcess with pid: {pid}")
            # pass  # Ignore it
        else:
            pass
    return ths_process_hwnd

def bytes_16(dec_num, code):

    ascii_char = chr(dec_num)  # 将整数转换为对应的ASCII字符
    codex = ascii_char + str(code)
    # 将Python字符串转换为bytes类型
    bytes_codex = codex.encode('ascii', 'ignore')
    return bytes_codex

def ths_convert_code(code):

    # 上海，深圳股票判断;
    if str(code)[0] == '6':
        # 将16进制数转换为整数
        dec_num = int('11', 16)
        if code in ths_code:
            dec_num = 0x16
        bytes_codex = bytes_16(dec_num, code)
    # 11开头的可转债
    elif str(code).startswith('11'):
        # 将16进制数转换为整数
        dec_num = int('13', 16)
        bytes_codex = bytes_16(dec_num, code)
    # 12开头的可转债
    elif str(code).startswith('12'):
        # 将16进制数转换为整数
        dec_num = int('23', 16)
        bytes_codex = bytes_16(dec_num, code)
    # 12开头的可转债
    elif str(code).startswith('15'):
        # 将16进制数转换为整数
        dec_num = int('24', 16)
        bytes_codex = bytes_16(dec_num, code)

    elif str(code).startswith('90'):
        # 将16进制数转换为整数
        dec_num = int('12', 16)
        bytes_codex = bytes_16(dec_num, code)
    elif str(code).startswith('20'):
        # 将16进制数转换为整数
        dec_num = int('22', 16)
        bytes_codex = bytes_16(dec_num, code)
    else:
        # 将16进制数转换为整数
        dec_num = int('21', 16)
        bytes_codex = bytes_16(dec_num, code)

    return bytes_codex

def send_code_clipboard(stock_code,retry=True):
    global dfcf_process_hwnd,ahk_process_hwnd,thsweb_process_hwnd
    status = "未找到DC"
    if  dfcf_process_hwnd != 0 and (ahk_process_hwnd != 0 or thsweb_process_hwnd !=0):
        status = f" DC-> 成功"
        logger.info(f"已找到DFCF: {dfcf_process_hwnd} 发送成功")
        pyperclip.copy(stock_code)
        logger.info(f"hwnd:{dfcf_process_hwnd} Stock code {stock_code} copied to clipboard!")
    else:
        if retry:
            dfcf_process_hwnd = get_handle('mainfree.exe')
            ahk_process_hwnd = get_pids_values('AutoHotkey')
            result = find_window_by_title_safe('ths-tdx-web.py')
            if len(result) > 0:
                thsweb_process_hwnd,window_title = result[0]
            status = send_code_clipboard(stock_code,retry=False)

    return status

def send_code_message(code,retry=True):
    global ths_window_handle
    global ths_process_hwnd
    # # 同花顺进程句柄
    # ths_process_hwnd = ths_prc_hwnd()
    # # 用kerne132.VirtualAllocEx在目标进程开辟内存空间(用于存放数据)
    # 在指定进程的虚拟地址空间中保留、提交或更改内存区域的状态。 函数将它分配的内存初始化为零。
    status = "未找到THS"

    if ths_process_hwnd != 0 and ths_window_handle != 0:
        status = f"THS-> 成功"
        argv_address = kernel32.VirtualAllocEx(ths_process_hwnd, 0, 8, VIRTUAL_MEN, FAGE_READWRITE)
        bytes_str = ths_convert_code(code)
        # 用kerne132.WriteProcessMemory在目标进程内存空间写入数据
        kernel32.WriteProcessMemory(ths_process_hwnd, argv_address, bytes_str, 7, None)
    # # 同花顺窗口句柄
        logger.info(f"已找到THS: {ths_window_handle} process: {ths_process_hwnd} 发送成功 bytes_str:{bytes_str}")
        # ths_window_handle = get_handle(exe)
        result = win32api.SendMessage(ths_window_handle, int(1168), 0, argv_address)
    else:
        if retry:
            find_ths_window()
            status = send_code_message(code,retry=False)
    return status

# 导入通达信联动代码中的相关类和函数
# from 通达信联动代码 import TdxStockSenderApp, HistoryRecord
# 定义所需的Windows API函数和类型
user32 = ctypes.windll.user32

# 定义回调函数类型
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, ctypes.c_void_p)

# 定义所需的Windows API函数
EnumWindows = user32.EnumWindows
EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_void_p]
EnumWindows.restype = ctypes.c_bool

GetWindowTextW = user32.GetWindowTextW
GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
GetWindowTextW.restype = ctypes.c_int

GetClassNameW = user32.GetClassNameW
GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
GetClassNameW.restype = ctypes.c_int

# PostMessageW = user32.PostMessageW
# PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
# PostMessageW.restype = ctypes.c_int

# RegisterWindowMessageW = user32.RegisterWindowMessageW
# RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
# RegisterWindowMessageW.restype = ctypes.c_uint

# 全局变量，用于存储通达信窗口句柄
tdx_window_handle = 0
ths_window_handle = 0
ths_process_hwnd = 0
dfcf_process_hwnd = 0
tdx_pid = 0
dfcf_pid = 0
ths_pid = 0
thsweb_process_hwnd = 0
ahk_process_hwnd = 0
# 這個變數將用於存放載入的DataFrame
loaded_df = None
selected_date = None  # 全局历史日期参数，用于联动可视化
date_write_is_processed = False



def minutes_to_time(target_int):
    """
    target_int: 整数，HHMM格式，例如 1300 表示 13:00
    返回当前时间距离目标时间的分钟数（正数表示还没到，负数表示已过）
    """
    now = datetime.now()
    target_hour = target_int // 100
    target_minute = target_int % 100
    target_time = datetime.combine(now.date(), datetime.min.time()) + timedelta(hours=target_hour, minutes=target_minute)

    delta = target_time - now
    return delta.total_seconds() / 60  # 分钟数（浮点）
    

# 示例
# logger.info(minutes_to_time(1300))


def get_now_time_int():
    now_t = datetime.now().strftime("%H%M")
    return int(now_t)

def get_now_time_int_sec():
    now_t = datetime.now().strftime("%H:%M:%S")
    return (now_t)


def get_last_weekday_before_out(target_date=datetime.today().date()):
    """
    获取指定日期之前的最后一个工作日。
    """
    one_day = timedelta(days=1)
    # 从目标日期开始，向前回溯一天
    current_date = target_date - one_day
    
    # 持续向前回溯，直到找到一个工作日（周一至周五）
    # weekday() 返回 0（周一）到 6（周日）
    while current_date.weekday() >= 5: # 5是周六，6是周日
        current_date -= one_day
    
    return current_date.strftime("%Y-%m-%d")

def get_next_trade_date(dt=None):
    if dt is None:
        dt = datetime.today().date().strftime('%Y-%m-%d')
    return(a_trade_calendar.get_next_trade_date(dt))

def get_last_weekday_before(dt=None):
    if dt is None:
        dt = datetime.today().date().strftime('%Y-%m-%d')
    return(a_trade_calendar.get_pre_trade_date(dt))

def get_day_is_trade_day():
    sep='-'
    TODAY = datetime.today().date()
    fstr = "%Y" + sep + "%m" + sep + "%d"
    dt = TODAY.strftime(fstr)    
    is_trade_date = a_trade_calendar.is_trade_date(dt)
    return(is_trade_date)
    # day_n = int(today.strftime("%w"))
    # if day_n > 0 and day_n < 6:
    #     return True
    # else:
    #     return False

def get_trade_date_status(dt=None):
    sep='-'
    if dt is None:
        TODAY = datetime.today().date()
        fstr = "%Y" + sep + "%m" + sep + "%d"
        dt = TODAY.strftime(fstr)
    else:
        if isinstance(dt, date):
            dt = dt.strftime('%Y-%m-%d')
    is_trade_date = a_trade_calendar.is_trade_date(dt)

    return(is_trade_date)


def get_work_time(now_t = None):
    # if not get_day_is_trade_day():
    if not get_trade_date_status():
        return False
    if now_t == None:
        now_t = get_now_time_int()
    if (now_t > 1131 and now_t < 1300) or now_t < 915 or now_t > 1502:
        return False
    else:
        return True
def highlight_available_dates(de):
    """在日历上标记有数据的日期为红色"""
    try:
        data_dir = os.path.join(BASE_DIR, "datacsv")
        if not os.path.exists(data_dir):
            return
        
        # 扫描文件
        files = os.listdir(data_dir)
        available_dates = []
        for f in files:
            if f.startswith("dfcf_") and f.endswith(".csv.bz2"):
                # 提取日期 YYYY-MM-DD
                date_str = f[5:15]
                try:
                    d = datetime.strptime(date_str, "%Y-%m-%d").date()
                    available_dates.append(d)
                except:
                    continue
        
        # 获取 Calendar 实例
        cal = de._calendar
        
        # [关键修复] 获取日历当前显示的月份和年份（而不是 DateEntry 选中的月份）
        displayed_month, displayed_year = cal.get_displayed_month()
        
        # 清除旧事件
        cal.calevent_remove('all')
        
        # 创建标签：红色背景，白色文字
        cal.tag_config('has_data', background='red', foreground='white')
        
        # 核心逻辑：只高亮属于当前显示视图月份的日期，防止跨月干扰（解决点击4月填充位却选中5月的问题）
        highlight_count = 0
        for d in available_dates:
            if d.month == displayed_month and d.year == displayed_year:
                cal.calevent_create(d, 'Data Available', 'has_data')
                highlight_count += 1
            
        logger.info(f"已在日历视图（{displayed_year}-{displayed_month}）上标记 {highlight_count} 个有数据的日期")
    except Exception as e:
        logger.error(f"Highlighting calendar dates failed: {e}")

def update_calendar_highlights(event=None):
    """日历月份切换或状态更新时的回调"""
    global date_entry, root
    if date_entry:
        # 使用 after 确保 tkcalendar 内部状态（如 get_displayed_month）已更新
        root.after(10, lambda: highlight_available_dates(date_entry))



def find_ths_window(exe='hexin.exe'):
    global ths_window_handle
    global ths_process_hwnd
    # global ths_pid
    # ths_pid = get_pids('hexin.exe')
    # 同花顺进程句柄
    ths_process_hwnd = ths_prc_hwnd()
    # 用kerne132.VirtualAllocEx在目标进程开辟内存空间(用于存放数据)
    # 在指定进程的虚拟地址空间中保留、提交或更改内存区域的状态。 函数将它分配的内存初始化为零。

    # argv_address = kernel32.VirtualAllocEx(ths_process_hwnd, 0, 8, VIRTUAL_MEN, FAGE_READWRITE)
    # bytes_str = ths_convert_code(code)
    # # 用kerne132.WriteProcessMemory在目标进程内存空间写入数据
    # kernel32.WriteProcessMemory(ths_process_hwnd, argv_address, bytes_str, 7, None)

    # 同花顺窗口句柄
    ths_window_handle = get_handle(exe)
    if ths_process_hwnd != 0 and ths_window_handle != 0:
        status = True
    else:
        status = False
    return status

def find_tdx_window():
    """查找通达信窗口"""
    # global tdx_window_handle,tdx_pid
    global tdx_window_handle
    # tdx_pid = get_pids('tdxw.exe')
    def enum_windows_callback(hwnd, lparam):
        global tdx_window_handle

        # 获取窗口标题
        title_buffer = ctypes.create_unicode_buffer(256)
        GetWindowTextW(hwnd, title_buffer, 255)
        window_title = title_buffer.value

        # 获取窗口类名
        class_buffer = ctypes.create_unicode_buffer(256)
        GetClassNameW(hwnd, class_buffer, 255)
        window_class = class_buffer.value

        # 查找通达信窗口类名
        if "TdxW_MainFrame_Class" in window_class:
            tdx_window_handle = hwnd
            return False  # 找到后停止枚举

        return True

    # 将Python函数转换为C回调函数
    enum_proc = WNDENUMPROC(enum_windows_callback)

    # 重置通达信窗口句柄
    tdx_window_handle = 0

    # 枚举所有窗口
    EnumWindows(enum_proc, 0)

    if tdx_window_handle != 0:
        status = f"已找到通达信窗口，句柄: {tdx_window_handle}"
    else:
        status = "未找到通达信窗口，请确保通达信已打开"
    root.title(f"股票异动数据监控 + 通达信联动 - {status}")


def generate_stock_code(stock_code):
    """根据股票代码的第一位数字生成对应的代码"""
    if not stock_code:
        return None

    first_char = stock_code[0]

    if first_char in ['6','5']:
        return f"7{stock_code}"

    elif first_char in ['0','3','1']:
        
        return f"6{stock_code}"
    else:
        
        return f"4{stock_code}"


# =============================================================================
# ⭐ [NEW] 联动可视化 IPC 功能 (PyQt6 Visualizer Interaction)
# =============================================================================

def open_visualizer(code, timestamp=None):
    """
    联动可视化核心接口：
    1. 内部处理防抖与去重逻辑
    2. 异步通过 Thread 调用 Socket IPC
    3. 如果 Visualizer 进程未启动，则自动拉起
    """
    global _vis_select_code, _vis_last_linkage_data
    
    if not code:
        return

    # 1️⃣ 联动数据逻辑处理 (去重/防抖)
    is_linkage = timestamp is not None
    
    if is_linkage:
        link_key = (str(code), str(timestamp))
        if _vis_last_linkage_data == link_key:
            return
        _vis_last_linkage_data = link_key
    else:
        if _vis_select_code == code:
            return
        _vis_select_code = code
            
    # 2️⃣ 异步调用执行 (避免阻塞主 UI 线程)
    threading.Thread(target=_do_open_visualizer_thread, args=(code, timestamp), daemon=True).start()

def _do_open_visualizer_thread(code, timestamp):
    """
    后台线程执行 IPC 发送逻辑
    """
    global qt_process
    try:
        import socket
        ipc_host, ipc_port = '127.0.0.1', 26668
        # 默认 resample 级别，可从全局配置获取，暂设为 '1min'
        resample = "d" 
        is_linkage = timestamp is not None
        
        sent = False
        
        # --- 🚀 [IPC UPGRADE] 尝试 Socket 通道推送 ---
        try:
            client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client_socket.settimeout(0.3)  # 进一步缩短超时
            client_socket.connect((ipc_host, ipc_port))
            
            if is_linkage:
                # 适配联动协议：TIME_LINK|代码|时间点|参数
                ipc_msg = f"TIME_LINK|{code}|{timestamp}|resample={resample}"
                logger.debug(f"[IPC/Socket] Sent TIME_LINK for {code} at {timestamp}")
            else:
                # 适配基础切换协议：CODE|代码|参数
                ipc_msg = f"CODE|{code}|resample={resample}"
                logger.debug(f"[IPC/Socket] Sent CODE switch for {code}")
            
            client_socket.send(ipc_msg.encode('utf-8'))
            client_socket.close()
            sent = True
        except:
            pass

                
    except Exception as e:
        logger.error(f"Visualizer IPC processing error: {e}")


def link_to_visualizer(code, timestamp):
    """
    对外暴露的联动接口，支持快速调用
    """
    open_visualizer(code, timestamp)

def send_to_tdx(stock_code, timestamp=None):
    """发送股票代码到通达信及可视化联动"""
    global send_stock_code, selected_date
    
    # 防抖：避免重复发送同一代码
    if send_stock_code and send_stock_code == stock_code:
        return
    send_stock_code = stock_code

    # 获取联动状态
    tdx_state = tdx_var.get()
    ths_state = ths_var.get()
    dfcf_state = dfcf_var.get()
    vis_state = vis_var.get()

    # 🚀 [IPC UPGRADE] 自动补全历史日期联动 (针对可视化进程)
    if vis_state:
        try:
            today_str = get_today()
            is_today_trade = get_trade_date_status(today_str)
            
            # 判断是否为非实时监控模式 (加载了历史数据)
            # 用户规则：当 selected_date 不为今天且是交易日，则带上日期
            # print(f'timestamp1: {timestamp}')

            if selected_date and (selected_date != today_str or not is_today_trade):
                ts_str = str(timestamp) if timestamp else ""
                # 如果 timestamp 不包含日期信息 (无 '-')，则进行补全
                if '-' not in ts_str:
                    if not timestamp:
                        # 如果 timestamp 完全为空，直接使用历史日期
                        timestamp = selected_date
                    else:
                        # 如果 timestamp 是时间 HH:MM:SS，则拼接日期
                        timestamp = f"{selected_date} {timestamp}"

            # [🚀 修复] 非交易日对齐：如果日期不是交易日（如周末存档），自动回溯到上一个交易日
            # print(f'timestamp: {timestamp}')
            
            if timestamp:
                ts_parts = str(timestamp).split()
                date_part = ts_parts[0]
                if '-' in date_part and len(date_part) == 10:
                    if not get_trade_date_status(date_part):
                        # 获取最近的一个交易日
                        last_td = a_trade_calendar.get_pre_trade_date(date_part)
                        if last_td:
                            if len(ts_parts) > 1:
                                timestamp = f"{last_td} {' '.join(ts_parts[1:])}"
                            else:
                                timestamp = last_td
                            logger.info(f"[Linkage] Non-trade date {date_part} adjusted to {last_td}")
            # print(f'timestamp3: {timestamp}')
                
        except Exception as e:
            logger.exception(f"Historical date linkage processing failed: {e}")

    # 如果没有任何联动开启，仅更新标题
    if not (tdx_state or ths_state or dfcf_state or vis_state):
        root.title("股票异动数据监控")
        return

    # 代码格式预处理
    if len(stock_code.split()) == 2:
        stock_code, _ = stock_code.split()
    elif not stock_code or len(stock_code) != 6 or not stock_code.isdigit():
        logger.info(f"请输入有效的6位股票代码: {stock_code}")
        toast_message(root, f"请输入有效的6位股票代码: {stock_code}")
        return

    # 生成各平台适配的代码
    generated_code = generate_stock_code(stock_code)
    root.title(f"股票异动数据监控 + 通达信联动 - 正在发送: {stock_code}")

    # 1. 在新线程中执行传统终端发送操作 (避免 UI 卡顿)
    threading.Thread(target=_send_to_tdx_thread, args=(stock_code, generated_code)).start()
    
    # 2. 触发可视化进程联动
    if vis_state:
        open_visualizer(stock_code, timestamp)
            
def broadcast_stock_code(stock_code,message_type='stock'):
    if isinstance(stock_code, dict):
        stock_code = stock_code['content']
        stock_code = stock_code.strip()
    if len(stock_code) == 6:
        codex = int(stock_code)
        if str(message_type) == 'stock':
            if str(stock_code)[0] in ['0','3','1']:
                codex = '6' + str(stock_code)
            elif str(stock_code)[0] in ['6','5']:
                codex = '7' + str(stock_code)
            # elif str(stock_code)[0] == '9':
            #     codex = '2' + str(stock_code)
            else:
                codex = '4' + str(stock_code)
        else:
            codex = int(stock_code)
        UWM_STOCK = win32api.RegisterWindowMessage('stock')
        logger.info(f'{win32con.HWND_BROADCAST},{UWM_STOCK,str(codex)}')
        #系统广播
        status=win32gui.PostMessage( win32con.HWND_BROADCAST,UWM_STOCK,int(codex),0)

def _send_to_tdx_thread(stock_code, generated_code,retry=True):
    """在线程中执行发送操作"""
    global tdx_window_handle
    tdx_state = tdx_var.get()
    ths_state = ths_var.get()
    dfcf_state = dfcf_var.get()
    status = '成功'
    thsstatus = '成功'
    dfcfstatus = '成功'
    try:
        if tdx_state:
            # 发送消息
            broadcast_stock_code(stock_code)
            status = "发送成功"
        if ths_state:
            thsstatus = send_code_message(stock_code)
            logger.info(f"THS send Message posted:{thsstatus}")
            # root.after(3, _update_ui_after_send, status)
            status = f'{status} : {thsstatus}' 
        if dfcf_state:
            dfcfstatus = send_code_clipboard(stock_code)
            logger.info(f"DC Paste:{dfcfstatus}")
            if ths_state:
                status = f'{status} : {thsstatus} : {dfcfstatus}'
            else: 
                status = f'{status} : {dfcfstatus}' 

    except Exception as e:
        status = f"发送失败: {str(e)}"

    # 在主线程中更新UI
    root.after(0, _update_ui_after_send, status)

def _update_ui_after_send(status):
    """在发送操作完成后更新UI"""
    # 更新状态
    root.title(f"股票异动数据监控 + 通达信联动 - {status}")

#init map
symbol_map = {
    "火箭发射": "8201",
    "快速反弹": "8202",
    "大笔买入": "8193",
    "封涨停板": "4",
    "打开跌停板": "32",
    "有大买盘": "64",
    "竞价上涨": "8207",
    "高开5日线": "8209",
    "向上缺口": "8211",
    "60日新高": "8213",
    "60日大幅上涨": "8215",
    "加速下跌": "8204",
    "高台跳水": "8203",
    "大笔卖出": "8194",
    "封跌停板": "8",
    "打开涨停板": "16",
    "有大卖盘": "128",
    "竞价下跌": "8208",
    "低开5日线": "8210",
    "向下缺口": "8212",
    "60日新低": "8214",
    "60日大幅下跌": "8216",
}

# #获取全部数据
# def get_dfcf_all_data():

#     # if not (get_day_is_trade_day() and get_now_time_int() > 1505):
#     url = "https://push2ex.eastmoney.com/getAllStockChanges?"

#     reversed_symbol_map = {v: k for k, v in symbol_map.items()}

#     params = {
#         'ut': '7eea3edcaed734bea9cbfc24409ed989',
#         'pageindex': '0',
#         'pagesize': '50000',
#         'dpt': 'wzchanges',
#         '_': int(time.time() * 1000)
#     }

#     df = pd.DataFrame()

#     for sel_type in symbol_map:

#         params['type'] = symbol_map[sel_type]
    
#         try:
#             response = requests.get(url, params=params, timeout=15)
#             response.raise_for_status()
#             data_json = response.json()
            
#             if not data_json.get('data') or not data_json['data'].get('allstock'):
#                 messagebox.showinfo("提示", "未获取到数据")
#                 return pd.DataFrame()
            
#             temp_df = pd.DataFrame(data_json["data"]["allstock"])
#             if 'tm' not in temp_df.columns:
#                 return pd.DataFrame()
            
#             temp_df["tm"] = pd.to_datetime(temp_df["tm"], format="%H%M%S", errors='coerce').dt.time
#             temp_df.columns = ["时间", "代码", "_", "名称", "板块", "相关信息"]
#             temp_df = temp_df[["时间", "代码", "名称", "板块", "相关信息"]]
            
#             temp_df["板块"] = temp_df["板块"].astype(str).map(
#                 lambda x: reversed_symbol_map.get(x, f"未知类型({x})")
#             )

#             temp_df = temp_df.sort_values(by="时间", ascending=False)
#             df = pd.concat([df, temp_df], axis=0)

#         except requests.exceptions.Timeout:
#             messagebox.showerror("错误", "请求超时")
#             return pd.DataFrame()
#         except requests.exceptions.RequestException as e:
#             messagebox.showerror("错误", f"网络错误: {str(e)}")
#             return pd.DataFrame()
#         except Exception as e:
#             messagebox.showerror("错误", f"数据处理错误: {str(e)}")
#             return pd.DataFrame()

#     return df

def start_async_save(df=None):
    """启动一个新线程来保存DataFrame"""
    # 创建并启动新线程
    # logger.info("正在启动save_dataframe后台保存任务...")
    # # save_thread = executor.submit(save_dataframe)
    # save_thread = threading.Thread(target=save_dataframe)
    # save_thread.start()
    """后台线程保存 DataFrame"""
    logger.info("正在启动 save_dataframe 后台保存任务...")
    
    def save_wrapper():
        try:
            save_dataframe()  # 确保 save_dataframe 内部可以安全在后台线程运行
        except Exception as e:
            logger.info(f"保存出错:{e}")
    
    save_thread = threading.Thread(target=save_wrapper, daemon=True)
    save_thread.start()
    # save_wrapper()


def schedule_daily_archive(root, hour=15, minute=5, archive_file=None):
    """每日固定时间执行存档任务，仅工作日"""
    
    def archive_func():
        logger.info(f'archive_func datetime.now() : {datetime.now()}')
        start_async_save()
        # [🚀 修复] 自动归档监控数据与报警配置，确保每日历史监控备份不中断
        try:
            save_monitor_list()
        except Exception as e:
            logger.error(f"archive_func save_monitor_list failed: {e}")

    def next_archive_time():
        """计算下一次存档时间，跳过周末"""
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        
        # 如果已经过今天目标时间或今天是周末，则找下一个工作日
        while target <= now or target.weekday() >= 5:  # 5=周六,6=周日
            target =  get_next_weekday_time(hour, minute)
            # target += timedelta(days=1)
            # target = target.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return target

    def check_and_schedule():
        now = datetime.now()
        next_time = next_archive_time()
        delay = (next_time - now).total_seconds() * 1000  # 毫秒
        logger.info(f"下一次存档时间: {next_time}, 延迟 {int(delay)} ms")
        root.after(int(delay), run_archive)

    def run_archive():
        archive_func()
        # 执行完成后再次调度下一次
        check_and_schedule()

    # 启动时检查文件是否存在，不存在立即存档（仅工作日）
    # if not os.path.exists(archive_file) and datetime.datetime.now().weekday() < 5:
    #     archive_func()
    archive_func()

    # 第一次调度
    check_and_schedule()

# --- 儲存 DataFrame 的函數 ---
def save_dataframe(df=None):
    """獲取選取的日期，並將 DataFrame 儲存為以該日期命名的檔案。"""
    global date_write_is_processed
    global loaded_df,start_init
    now_time = get_now_time_int()

    if not get_day_is_trade_day():
        date_str = get_last_weekday_before()
    else:
        date_str = get_today() 
    # filename = f"datacsv\\dfcf_{date_str}.csv.bz2"
    filename =  os.path.join(BASE_DIR, "datacsv",f"dfcf_{date_str}.csv.bz2")
    # --- 核心檢查邏輯 ---
    if (now_time > 1505 and  os.path.exists(filename)) or now_time < 930:
        logger.info(f' workday:{date_str} {filename} exists,return')
        return

    init_start_time = time.time()
    while not start_init:
        is_trade_day = get_day_is_trade_day()
        work_time = get_work_time()

        # 条件判断
        in_trade_session = is_trade_day and 930 < now_time < 1505
        is_non_trade_day_with_file = (not is_trade_day) and os.path.exists(filename)

        if work_time or in_trade_session or is_non_trade_day_with_file:
            logger.info("条件满足，不执行 save_dataframe...")
            return

        # 等待逻辑
        count_time = int(time.time() - init_start_time)
        if is_trade_day and count_time < 90:
            logger.info(f'count_time : {count_time}，等待初始化完成...')
            time.sleep(5)
        else:
            break
    logger.info(f'start_init:{start_init}  will to save')    
    toast_message(None,f'start_init:{start_init} will to save')    
    try:
        # 1. 從 DateEntry 獲取日期物件
        # selected_date_obj = date_entry.get_date()
        # 2. 格式化日期為字串
        # 例如: 2025-09-03
        # date_str = selected_date_obj.strftime("%Y-%m-%d")
        # date_str = get_last_weekday_before()
        logger.info(f'save date_str : {date_str}')
        
        # 3. 建立檔名（這裡儲存為 CSV）
        # selected_type  = type_var.get()
        filename =  os.path.join(BASE_DIR, "datacsv",f"dfcf_{date_str}.csv.bz2")
        date_write_is_processed = True
        
        # --- 核心檢查邏輯 ---
        if os.path.exists(filename):
            logger.info(f"文件 '{filename}' 已存在，放棄寫入。")
            loaded_df = pd.read_csv(filename, encoding='utf-8-sig', compression="bz2")
        else:
            global realdatadf_lock
            logger.info(f'realdatadf_lock:{realdatadf_lock}')
            time.sleep(6)
            all_df = get_stock_changes_background()
            all_df.loc[:,'代码'] = all_df["代码"].astype(str).str.zfill(6)
            # 4. 儲存 DataFrame
            all_df.to_csv(filename, index=False, encoding='utf-8-sig', compression="bz2") 
            # messagebox.showinfo("成功", f"文件已儲存為: {filename}")
            logger.info(f"文件已儲存為: {filename}")
            toast_message(None,f"文件已儲存為: {filename}")
            loaded_df = all_df
        loaded_df.loc[:, "代码"] = loaded_df["代码"].astype(str).str.zfill(6)  # 改写简单赋值

        return loaded_df

    except Exception as e:
        messagebox.showerror("錯誤", f"save_data儲存文件時發生錯誤: {e}")
        logger.info(f"save_data儲存文件時發生錯誤: {e}")
        logger.info(f"save_data儲存文件時發生錯誤: {loaded_df[:5]}")



def process_full_dataframe(df):
    """
    處理原始 DataFrame，解析相關信息並計算出現次數（向量化優化）。
    """
    if df is None or df.empty:
        return df

    df = df.copy()
    
    # 1. 拆分相关信息
    # Handle cases where '相关信息' might not be a string
    info_str = df['相关信息'].astype(str)
    info_cols = info_str.str.split(',', expand=True)
    
    # Ensure at least 4 columns exist for easy indexing
    for i in range(info_cols.shape[1], 4):
        info_cols[i] = np.nan
        
    # Convert to float and fill NaN with 0.0
    for col in range(4):
        info_cols[col] = pd.to_numeric(info_cols[col], errors='coerce')

    # Initialize target columns
    df['涨幅'] = 0.0
    df['价格'] = 0.0
    df['量'] = 0.0

    # 2. 定义分类掩码 (并网合并相同逻辑的板块)
    # 类型 A: [涨幅(0), 价格(1)], 量=0
    mask_a = df['板块'].isin(['火箭发射', '快速反弹', '60日大幅上涨', '高台跳水', '竞价下跌'])
    
    # 类型 B: [量(0), 价格(1), 涨幅(2)], 量 = val/100/1000
    mask_b = df['板块'].isin(['大笔买入', '有大买盘', '有大卖盘'])
    
    # 类型 C: [价格(0), 量(1), _, 涨幅(3)], 量 = val/100/1000
    mask_c = df['板块'].isin(['封涨停板', '60日新高'])
    
    # 类型 D: [价格(0), 涨幅(1)], 量=0
    mask_d = df['板块'] == '打开涨停板'

    # 向量化赋值
    # Group A
    idx_a = mask_a & info_cols[1].notna()
    df.loc[idx_a, '涨幅'] = (info_cols.loc[idx_a, 0] * 100).round(1)
    df.loc[idx_a, '价格'] = info_cols.loc[idx_a, 1]

    # Group B
    idx_b = mask_b & info_cols[2].notna()
    df.loc[idx_b, '涨幅'] = (info_cols.loc[idx_b, 2] * 100).round(1)
    df.loc[idx_b, '价格'] = info_cols.loc[idx_b, 1]
    df.loc[idx_b, '量'] = (info_cols.loc[idx_b, 0] / 100000).round(1)

    # Group C
    idx_c = mask_c & info_cols[3].notna()
    df.loc[idx_c, '涨幅'] = (info_cols.loc[idx_c, 3] * 100).round(1)
    df.loc[idx_c, '价格'] = info_cols.loc[idx_c, 0]
    df.loc[idx_c, '量'] = (info_cols.loc[idx_c, 1] / 100000).round(1)

    # Group D
    idx_d = mask_d & info_cols[1].notna()
    df.loc[idx_d, '涨幅'] = (info_cols.loc[idx_d, 1] * 100).round(1)
    df.loc[idx_d, '价格'] = info_cols.loc[idx_d, 0]

    # 3. 計算每個“代码”出現的次數
    df.loc[:, 'count'] = df.groupby('代码')['代码'].transform('count')
    
    # 4. 排序字段输出 (保留所有自定义扩展列)
    base_cols = ['时间', '代码', '名称', 'count', '板块', '相关信息', '涨幅', '价格', '量']
    extra_cols = [c for c in df.columns if c not in base_cols]
    df = df[base_cols + extra_cols]
    return df


        
def get_stock_changes(selected_type=None, stock_code=None):
    """获取股票异动数据"""
    global realdatadf, last_updated_time,symbol_map
    current_time = datetime.now()
    url = "https://push2ex.eastmoney.com/getAllStockChanges?"
    reversed_symbol_map = {v: k for k, v in symbol_map.items()}
    params = {
        'ut': '7eea3edcaed734bea9cbfc24409ed989',
        'pageindex': '0',
        'pagesize': '50000',
        'dpt': 'wzchanges',
        '_': int(time.time() * 1000)
    }

    if selected_type:
        type_list = []
        if isinstance(selected_type, (list, tuple, set)):
            type_list = [str(t).strip() for t in selected_type if str(t).strip()]
        elif isinstance(selected_type, str) and selected_type.strip():
            raw = selected_type.replace('，', ',').replace(';', ',').replace('；', ',').replace('|', ',')
            type_list = [t.strip() for t in raw.split(',') if t.strip()]

        valid_codes = [symbol_map[t] for t in type_list if t in symbol_map]
        if valid_codes:
            params['type'] = ','.join(valid_codes)
        else:
            params['type'] = ','.join(symbol_map.values())
    else:
        params['type'] = ','.join(symbol_map.values())
    
    try:
        global loaded_df
        global date_write_is_processed

        if loaded_df is None:

            response = requests.get(url, params=params, timeout=15)
            response.raise_for_status()
            data_json = response.json()
            
            if not data_json.get('data') or not data_json['data'].get('allstock'):
                logger.info("提示: 未获取到数据")
                return pd.DataFrame()
            
            temp_df = pd.DataFrame(data_json["data"]["allstock"])
            if 'tm' not in temp_df.columns:
                return pd.DataFrame()
            
            # temp_df["tm"] = pd.to_datetime(temp_df["tm"], format="%H%M%S", errors='coerce').dt.time
            # temp_df["tm"] = temp_df["tm"].apply(lambda x: pd.to_datetime(x, format="%H%M%S", errors='coerce').time() if pd.notna(x) else pd.NaT)
            # temp_df["tm"] = temp_df["tm"].astype(object)
            # 转换时间字段
            # temp_df.loc[:, "tm"] = pd.to_datetime(temp_df["tm"], format="%H%M%S", errors='coerce').dt.time
            # temp_df.loc["tm"] = pd.to_datetime(temp_df["tm"], format="%H%M%S", errors="coerce").dt.time
            # 1. 计算新的 'tm' 列
            new_tm_series = pd.to_datetime(temp_df["tm"], format="%H%M%S", errors="coerce").dt.time
            # 2. 使用 assign 将计算结果添加到 DataFrame 中
            temp_df = temp_df.assign(tm=new_tm_series)

            temp_df.columns = ["时间", "代码", "_", "名称", "板块", "相关信息"]
            temp_df = temp_df[["时间", "代码", "名称", "板块", "相关信息"]]
            # temp_df["板块"] = temp_df["板块"].astype(str).map(
            #     lambda x: reversed_symbol_map.get(x, f"未知类型({x})")
            # ).astype(str)  # 或 .astype(object)
            # temp_df.loc[:, "板块"] = temp_df["板块"].astype(str).map(
            #     lambda x: reversed_symbol_map.get(x, f"未知类型({x})")
            # ).astype(str) 
            # 推荐修改方案：使用 .assign()
            temp_df = temp_df.assign(
                板块=temp_df["板块"]
                .astype(str)
                .map(lambda x: reversed_symbol_map.get(x, f"未知类型({x})"))
                .astype(str)
            )

            # 或者使用 lambda 表达式，让代码更清晰：
            # temp_df = temp_df.assign(
            #     板块=lambda df: df["板块"]
            #     .astype(str)
            #     .map(lambda x: reversed_symbol_map.get(x, f"未知类型({x})"))
            #     .astype(str)
            # )

            temp_df = temp_df.sort_values(by="时间", ascending=False)
        else:
            temp_df = loaded_df.copy() if loaded_df is not None else pd.DataFrame()
        temp_df = filter_stocks(temp_df,selected_type)
        
        if stock_code:
            stock_code = stock_code.zfill(6)
            temp_df = temp_df[temp_df["代码"].astype(str).str.zfill(6) == str(stock_code)]
        return temp_df
        
    except requests.exceptions.Timeout:
        # messagebox.showerror("错误", "请求超时")
        toast_message(None, "请求超时")
        return pd.DataFrame()
    except requests.exceptions.RequestException as e:
        # messagebox.showerror("错误", f"网络错误: {str(e)}")
        logger.info(f"网络错误: {str(e)}")
        toast_message(None, f"网络错误: {str(e)}")
        return pd.DataFrame()
    except Exception as e:
        # messagebox.showerror("错误", f"数据处理错误: {str(e)}")
        toast_message(None,f"数据处理错误: {str(e)}")
        return pd.DataFrame()


def filter_stocks(df, selected_type):
    """过滤股票数据，排除8开头的股票，支持单个或多个异动类型（列表/集合/逗号分隔分组）向量化过滤"""
    if df.empty:
        return df
    
    # 排除8开头的股票
    if '代码' in df.columns:
        df = df[~df["代码"].astype(str).str.startswith('8')]

    # 解析 target_types
    target_types = set()
    if selected_type is not None:
        if isinstance(selected_type, (list, tuple, set)):
            target_types = {str(t).strip() for t in selected_type if str(t).strip()}
        elif isinstance(selected_type, str) and selected_type.strip():
            raw = selected_type.replace('，', ',').replace(';', ',').replace('；', ',').replace('|', ',')
            target_types = {t.strip() for t in raw.split(',') if t.strip()}

    if target_types:
        col = '板块' if '板块' in df.columns else ('异动类型' if '异动类型' in df.columns else None)
        if col:
            df = df[df[col].isin(target_types)]

    if '时间' in df.columns and len(df) > 0:
        df = df.sort_values(by="时间", ascending=False)

    return df

def get_today(sep='-'):
    TODAY = datetime.today().date()
    fstr = "%Y" + sep + "%m" + sep + "%d"
    today = TODAY.strftime(fstr)
    return today

def _get_latest_trade_day():
    """获取系统认定的最近一个交易日 (具备降级兜底逻辑)"""
    try:
        today_str = get_today()
        # 1. 尝试 get_trade_days (部分环境支持)
        if hasattr(a_trade_calendar, 'get_trade_days'):
            return a_trade_calendar.get_trade_days(end=today_str, count=1)[-1]
        
        # 2. 降级：使用 is_trade_date 和 get_pre_trade_date
        if a_trade_calendar.is_trade_date(today_str):
            return today_str
        return a_trade_calendar.get_pre_trade_date(today_str)
    except Exception as e:
        logger.warning(f"[_get_latest_trade_day] 判定失败: {e}")
        return get_today()

def populate_treeview(data=None):
    """填充表格数据 (带 UI 线程安全锁，并自动对齐当前分组过滤与排序状态)"""
    with ui_update_lock:
        global viewdf, realdatadf, loaded_df

    tree.delete(*tree.get_children())
    
    # 统一获取当前选择的异动类型（支持多选与分组）
    current_type = type_var.get() if 'type_var' in globals() and type_var else ""

    if data is None:
        # [🚀 极速开屏保护] 优先使用已有内存数据源，若未加载调用轻量 get_stock_changes，绝不在主线程走耗时的 TDX 行情增强
        if loaded_df is not None and not loaded_df.empty:
            data = loaded_df.copy()
        elif realdatadf is not None and not realdatadf.empty:
            data = realdatadf.copy()
        else:
            data = get_stock_changes()

    if data is None or data.empty:
        status_var.set("无数据")
        tree.insert("", "end", values=("无数据", "", "", "", ""))
        return

    # [🚀 核心修复] 每次数据加载或刷新（含切换日期、极速刷新等）自动对齐当前分组过滤
    if current_type:
        data = filter_stocks(data, current_type)

    if data.empty:
        status_var.set("无数据")
        tree.insert("", "end", values=("无数据", "", "", "", ""))
        return

    if '涨幅' not in data.columns:
        data = process_full_dataframe(data)

    uniq_state = uniq_var.get() if 'uniq_var' in globals() and uniq_var else False
    if uniq_state:
        data = data.drop_duplicates(subset=['代码']).copy()
    else:
        data = data.copy()

    if 'count' not in data.columns and not data.empty:
        data['count'] = data.groupby('代码')['代码'].transform('count')

    fast_insert(tree, data)

def check_string_type(s: str) -> bool:
    """检查输入是否为文本/关键词查询（非空且非纯数字）"""
    if not s or not str(s).strip():
        return False
    return not str(s).strip().isdigit()

def parse_search_keywords(query: str):
    """
    解析多关键词查询表达式，支持 '商业航天|军工信息化', '商业航天 or 军工信息化', '商业航天|', 逗号分隔等
    返回: (keywords_list, regex_pattern)
    """
    if not query or not str(query).strip():
        return [], ""
    raw = str(query).strip()
    # 统一替换 ' or ', ' OR ', ',', '，' 为 '|'
    q = re.sub(r'\s+(?:or|OR)\s+', '|', raw)
    q = re.sub(r'[,，/]+', '|', q)
    # 按 | 分割，并过滤掉空段
    keywords = [k.strip() for k in q.split('|') if k.strip()]
    if not keywords:
        return [], ""
    # 转义正则特殊字符，构造安全 pattern
    escaped = [re.escape(k) for k in keywords]
    pattern = "|".join(escaped)
    return keywords, pattern

def contains_chinese(s: str) -> bool:
    return any('\u4e00' <= ch <= '\u9fff' for ch in s)

def is_all_chinese(s: str) -> bool:
    return all('\u4e00' <= ch <= '\u9fff' for ch in s)

last_searched_code = None
last_clear_time = 0   # 记录上一次点击清空按钮的时间

def clear_code_entry():
    """清空搜索框并执行搜索"""
    # 获取 code_entry 内容并记录（确保是6位数字）
    global last_searched_code,last_clear_time
    
    now = time.time()

    # -----------------------------
    # 1. 连续两次点击小于 2 秒 → 重置全局 code
    # -----------------------------
    if last_searched_code and now - last_clear_time < 1:
        logger.info("连续双击清空按钮，重置 last_searched_code = None")
        last_searched_code = None
    
    last_clear_time = now  # 更新上一次清空时间

    code = code_entry.get().strip()
    # selected_type = type_var.get()
    # logger.info(f"记录的代码: {code} selected_type:{selected_type}")

    # if not code and last_searched_code:
    #     logger.info(f"clear记录的代码: {last_searched_code}")
    #     last_searched_code = None
    
    # 清空搜索框内容并执行搜索
    code_entry.delete(0, tk.END)
    # [🚀 修复] 清空搜索框时，必须同步重置最后的搜索缓存，防止自动跳转回弹（自动添加 code 的根源）
    last_searched_code = None
    search_by_code()  # 恢复：清空后执行默认搜索（显示全量分类数据）

# def scroll_to_code_in_treeview(monitor_tree,stock_code):
#     """Helper function to scroll to a specific stock code in the treeview"""
#     for item in monitor_tree.get_children():
#         values = monitor_tree.item(item, 'values')
#         if values and values[1] == stock_code:
#             monitor_tree.selection_set(item)
#             monitor_tree.yview_scroll(1, 'units')  # Scroll to the selected row
#             break

def scroll_to_code_in_treeview(monitor_tree, stock_code):
    """Helper function to scroll to a specific stock code in the treeview"""
    for item in monitor_tree.get_children():
        values = monitor_tree.item(item, 'values')
        if values and values[1] == stock_code:
            monitor_tree.selection_set(item)
            monitor_tree.focus(item)
            monitor_tree.see(item)   # 确保该行滚动到可见
            break

def filter_df_by_contains(
    df: pd.DataFrame,
    column: str,
    keyword: str,
    case: bool = False,
    regex: bool = False,
):
    """
    按字符串包含过滤 DataFrame（支持中文，安全）

    :param df: 原始 DataFrame
    :param column: 列名
    :param keyword: 关键词（如 '航天'）
    :param case: 是否区分大小写
    :param regex: 是否启用正则（默认 False，更安全）
    """
    if df is None or df.empty:
        return df

    if column not in df.columns:
        raise KeyError(f"column not found: {column}")

    return df[
        df[column]
        .astype(str)
        .str.contains(keyword, case=case, regex=regex, na=False)
    ]

def loc_df_by_code_list(
    df: pd.DataFrame,
    code_list,
    code_col: str = '代码'
) -> pd.DataFrame:
    """
    根据 df[code_col] ∈ code_list 过滤 DataFrame
    """
    if not code_list:
        return df
        # return df.iloc[0:0]

    return df.loc[df[code_col].isin(code_list)]

# 保存防抖的 after_id
search_after_id = None

def search_by_code(event=None,onclick=False):
    """按代码搜索"""
    global last_searched_code,today_tdx_df,search_after_id
    code = code_entry.get().strip() if 'code_entry' in globals() and code_entry else ""
    selected_type = type_var.get() if 'type_var' in globals() and type_var else ""
    if search_after_id == code:
        return
    else:
        search_after_id = code

    data = pd.DataFrame()  # 🚀 [初始化] 确保任何异常或未命中分支不会触发 UnboundLocalError

    if code.isdigit():  # 输入是数字
        if len(code) == 6:
            data = _get_stock_changes(stock_code=code)
        else:
            # 其他长度模糊匹配前缀
            df = _get_stock_changes()
            if df is not None and not df.empty and '代码' in df.columns:
                data = df[df["代码"].astype(str).str.match(rf"^({code})")]

    else:
        # 非纯数字：支持单/多关键词、OR、板块概念与名称联合模糊匹配
        if check_string_type(code):
            keywords, regex_pat = parse_search_keywords(code)

            # 保存历史记录并更新下拉列表
            if code and code.strip():
                save_keyword_to_config(code)
            all_keywords = load_keywords_from_config()
            if code_entry:
                code_entry['values'] = all_keywords

            df = _get_stock_changes()
            if df is not None and not df.empty:
                _today_tdx_df_tm = _get_tdx_data_df()
                matched_codes = set()

                if regex_pat:
                    # ① 从 category (通达信概念/板块) 中匹配代码
                    if (
                        _today_tdx_df_tm is not None
                        and not _today_tdx_df_tm.empty
                        and 'category' in _today_tdx_df_tm.columns
                    ):
                        try:
                            cat_mask = _today_tdx_df_tm['category'].astype(str).str.contains(regex_pat, case=False, na=False, regex=True)
                            matched_codes.update(_today_tdx_df_tm.loc[cat_mask].index.astype(str).str.zfill(6).tolist())
                        except Exception as e:
                            logger.error(f"category 正则匹配异常: {e}")

                    # ② 从当前异动数据中的 '板块' 字段匹配
                    if '板块' in df.columns:
                        try:
                            bk_mask = df['板块'].astype(str).str.contains(regex_pat, case=False, na=False, regex=True)
                            matched_codes.update(df.loc[bk_mask, '代码'].astype(str).str.zfill(6).tolist())
                        except Exception:
                            pass

                    # ③ 从当前异动数据中的 '名称' 字段匹配
                    if '名称' in df.columns:
                        try:
                            name_mask = df['名称'].astype(str).str.contains(regex_pat, case=False, na=False, regex=True)
                            matched_codes.update(df.loc[name_mask, '代码'].astype(str).str.zfill(6).tolist())
                        except Exception:
                            pass

                if matched_codes:
                    data = df[df['代码'].astype(str).str.zfill(6).isin(matched_codes)]
                else:
                    data = pd.DataFrame()


    logger.info(f"将记录的代码: {code} onclick:{onclick}")

    if onclick and code.isdigit() and len(code) == 6:
        last_searched_code = code
        logger.info(f"onclick: {onclick} 记录的代码: {code}")

    if code:
        status_var.set(f"搜索代码: {code}")
        populate_treeview(data)
        
    else:
        # [恢复] 如果没有 code，则执行分类/全量搜索
        search_by_type()
        # 如果有找到 code，滚动到该条目
        # if onclick:


        # if last_searched_code:
        #     scroll_to_code_in_treeview(tree,last_searched_code)


            # for item in monitor_tree.get_children():
            #     if monitor_tree.item(item, "values")[1] == last_searched_code:
            #         monitor_tree.see(item)
            #         break



def search_by_code_old(event=None):
    """按代码搜索"""
    code = code_entry.get().strip()
    selected_type = type_var.get()

    if code.isdigit():  # 输入是数字
        if len(code) == 6:
            data = _get_stock_changes(stock_code=code)
        else:
            # 其他长度也可以模糊匹配
            df = _get_stock_changes()
            # data = df[df["代码"].str.contains(code)]
            data = df[df["代码"].str.match(rf"^({code})")]

    else:
        # 非数字，模糊匹配名称
        if check_string_type(code):
            df = _get_stock_changes()
            data = df[df["名称"].str.contains(code, case=False, na=False)]


    if code:
        status_var.set(f"搜索代码: {code}")
        populate_treeview(data)
    else:
        search_by_type()

def search_by_type():
    """按异动类型搜索 (优先复用全量内存数据源，耗时0.1ms，绝不重新打网络或跑耗时增强)"""
    global last_searched_code, realdatadf, loaded_df
    selected_type = type_var.get()
    safe_set_stock_code(code_entry)

    status_var.set(f"加载{selected_type if selected_type else '所有'}异动数据")
    source_df = loaded_df if (loaded_df is not None and not loaded_df.empty) else realdatadf
    if source_df is not None and not source_df.empty:
        data = filter_stocks(source_df.copy(), selected_type) if selected_type else source_df.copy()
    else:
        data = get_stock_changes()
        if selected_type and data is not None and not data.empty:
            data = filter_stocks(data, selected_type)
    populate_treeview(data)
    if last_searched_code:
        scroll_to_code_in_treeview(tree, last_searched_code)

def quick_refresh_ui(event=None, is_auto=False):
    """极速刷新 UI：仅应用当前过滤条件，不重新加载底层数据流"""
    # 仅保存状态，不触发全量 refresh_data()
    save_linkage_config()
    
    current_code = code_entry.get().strip()
    # [🚀 修复] 自动刷新模式下，如果开启了宏过滤，则屏蔽代码搜索，优先展示全量宏信号
    if current_code and not (is_auto and history_filter_enabled and history_filter_enabled.get()):
        search_by_code()
    else:
        search_by_type()
    
    # 极速模式下的状态栏反馈：保留统计信息并加上 (极速) 前缀
    current_status = status_var.get()
    if "(极速)" not in current_status:
        status_var.set(f"(极速) {current_status}")

def refresh_data():
    """全量刷新数据：重置所有状态并重新启动行情引擎"""
    save_linkage_config()

    global loaded_df,viewdf,realdatadf,start_init,scheduled_task, selected_date
    global date_write_is_processed,worker_thread,last_updated_time
    # logger.info(loaded_df is not None , loaded_df is not None and not loaded_df.empty,start_init)
    if loaded_df is not None and not loaded_df.empty:
        date_write_is_processed = False
        if date_entry.winfo_exists():
            try:
                date_entry.set_date(get_today())
            except Exception as e:
                logger.info(f"还不能设置:{e}")
        if scheduled_task:
            root.after_cancel(scheduled_task)
            time.sleep(0.1)
        show_tasks()
        loaded_df = None
        selected_date = None  # 刷新实时数据时重置历史日期
        start_init = 0
        viewdf = pd.DataFrame()
        realdatadf = pd.DataFrame()
        logger.info('start refresh_data get_stock_changes_background')
        start_worker(schedule_worktime_task,tree)
        last_updated_time = None

    status_var.set("刷新中...")
    current_type = type_var.get()
    current_code = code_entry.get().strip()
    
    if current_code:
        search_by_code()
    else:
        search_by_type()
    
    tree.focus_set()

def on_tree_select(event):
    """处理表格行选择事件"""
    global last_searched_code
    selected_item = tree.selection()
    if selected_item:
        stock_info = tree.item(selected_item, 'values')
        stock_code = stock_info[1]
        stock_code = stock_code.zfill(6)

        # 1. 推送代码到输入框
        if last_searched_code is None or  last_searched_code != stock_code:
            send_to_tdx(stock_code)
            # code_entry.delete(0, tk.END)
            # code_entry.insert(0, stock_code)
            if link_code_var and link_code_var.get():
                safe_set_stock_code(code_entry, stock_code)
            # 2. 更新其他数据（示例）
            logger.info(f"选中股票代码: {stock_code}")
        time.sleep(0.1)

def delete_current_keyword_ui():
    """删除当前选中的关键字并更新下拉列表"""
    code = code_entry.get().strip()
    if code:
        delete_keyword_from_config(code)
        all_keywords = load_keywords_from_config()
        if code_entry:
            code_entry['values'] = all_keywords
            if all_keywords:
                code_entry.set(all_keywords[0])
            else:
                code_entry.set("")
            search_by_code() # 刷新搜索结果


def on_code_entry_change(event=None):
    """处理代码输入框变化事件"""
    # 放行上下键 / 回车 / Esc
    if event.keysym in ("Up", "Down", "Return", "Escape"):
        return
    code = code_entry.get().strip()
    if not code:
        return

    # 自动保存历史记录并更新下拉列表
    if len(code) >= 2:  # 只有当长度大于等于2时才记录，避免单字符干扰
        save_keyword_to_config(code)
        all_keywords = load_keywords_from_config()
        if code_entry:
            code_entry['values'] = all_keywords

    if len(code) == 6 and code.isdigit():  # 仅当输入长度等于6时触发联动
        send_to_tdx(code)

# 1. 定义一个全局变量来存储最近的事件对象
last_event = None

def right_click_paste(event):
    global last_event
    last_event = event
    try:
        text = root.clipboard_get()   # 从系统剪贴板获取内容
    except tk.TclError:
        return  # 剪贴板为空或不是文本
    
    match = re.search(r"\d{6}", text)
    if match:
        stock_code = match.group(0)
        code_entry.delete(0, tk.END)       # 清空输入框
        code_entry.insert(0, stock_code)   # 插入股票代码
        # 如果需要自动回车，可以模拟触发回车事件
        code_entry.event_generate("<Return>")
    else:
        # 如果没有匹配，就按正常粘贴
        code_entry.delete(0, tk.END)       # 清空输入框
        code_entry.event_generate("<<Paste>>")

def delete_selected_records():
    """删除选中的记录"""
    selected_items = tree.selection()
    if selected_items:
        if messagebox.askyesno("确认", "确定要删除选中的记录吗？"):
            for item in selected_items:
                tree.delete(item)
            status_var.set(f"已删除 {len(selected_items)} 条记录")
    else:
        messagebox.showinfo("提示", "请先选择要删除的记录")


def on_date_selected(event):
    """处理日期选择事件"""
    selected_date_val = date_entry.get()
    logger.info(f"选择了日期: {selected_date_val}")
    global loaded_df,last_updated_time, selected_date
    
    try:
        # 1. 獲取日期並建立檔名
        selected_date_obj = date_entry.get_date()
        date_str = selected_date_obj.strftime("%Y-%m-%d")
        selected_type  = type_var.get()
        filename =  os.path.join(BASE_DIR, "datacsv",f"dfcf_{date_str}.csv.bz2")
        logger.info(f"嘗試載入文件: {filename}")

        # 2. 檢查檔案是否存在
        if os.path.exists(filename):
            stop_worker()
            last_updated_time = None
            # 檔案存在，載入到 DataFrame
            loaded_df = pd.read_csv(filename, encoding='utf-8-sig', compression="bz2")
            # [修复警告] 显式转换类型以避免 FutureWarning
            loaded_df['代码'] = loaded_df['代码'].astype(str).str.zfill(6)
            
            # [🚀 修复] 自动展开原始信息 (涨幅, 价格, 量)，确保存档模式下也能直接进行策略计算
            if '涨幅' not in loaded_df.columns and '相关信息' in loaded_df.columns:
                logger.info(f"📊 正在自动展开存档原始信息: {filename}")
                loaded_df = process_full_dataframe(loaded_df)
                
            # 這裡可以根據需要更新 Treeview 或其他UI
            populate_treeview(loaded_df)
            
            # 加载成功后更新全局 selected_date 参数
            selected_date = date_str
            logger.info(f"成功更新全局 selected_date: {selected_date}")
            
            # [🚀 修复] 加载历史数据时自动取消策略过滤，防止残留过滤导致首屏白屏
            if 'history_filter_enabled' in globals() and history_filter_enabled:
                history_filter_enabled.set(False)
            
            # messagebox.showinfo("成功", f"文件 '{filename}' 已成功載入。")
            
        else:
            # 檔案不存在
            messagebox.showinfo("文件不存在", f"文件 '{filename}' 不存在，請檢查。")
            
    except Exception as e:
        messagebox.showerror("錯誤", f"載入文件時發生錯誤: {e}")
        logger.info(f"載入文件時發生錯誤: {e}")

def update_linkage_status():
    tdx_state = tdx_var.get()
    ths_state = ths_var.get()
    dfcf_state = dfcf_var.get()
    vis_state = vis_var.get()

    if not tdx_state:
        global tdx_window_handle
        tdx_window_handle = 0
    if not ths_state:
        global ths_process_hwnd,ths_window_handle
        ths_process_hwnd = 0
        ths_window_handle = 0
    if not dfcf_state:
        global dfcf_process_hwnd
        dfcf_process_hwnd = 0
    
    # 持久化联动状态
    save_linkage_config()
    
    if uniq_var.get() or not uniq_var.get():
        show_tasks()
        # [🚀 修复] 联动 Uniq 状态：当去重状态改变时，自动重算命中数，保持全局一致
        try:
            # 检查函数是否存在（由于定义在 __main__ 中）
            func = globals().get('calculate_history_hits_ui')
            if func: func()
        except Exception as e:
            logger.debug(f"Auto-recalc hits on Uniq toggle failed: {e}")
    logger.info(f"TDX: {tdx_state}, THS: {ths_state}, VIS: {vis_state}, DC: {dfcf_state}, Uniq: {uniq_var.get()}, Sub: {sub_var.get()}, Win: {win_var.get()}")

def save_linkage_config():
    """保存联动开关状态到本地 JSON"""
    try:
        config_path = get_conf_path("linkage_config.json", BASE_DIR, is_user_save=True)
        config = {
            "tdx": tdx_var.get() if tdx_var else True,
            "ths": ths_var.get() if ths_var else True,
            "dfcf": dfcf_var.get() if dfcf_var else False,
            "vis": vis_var.get() if vis_var else False,
            "uniq": uniq_var.get() if uniq_var else False,
            "sub": sub_var.get() if sub_var else False,
            "win": win_var.get() if win_var else False,
            "alert_link": alert_link_var.get() if alert_link_var else True,
            "link_code": link_code_var.get() if link_code_var else False,
            "history_enabled": history_filter_enabled.get() if history_filter_enabled else False,
            "history_query": history_filter_var.get() if history_filter_var else ""
        }
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4)
    except Exception as e:
        logger.error(f"Failed to save linkage config: {e}")

def on_link_code_changed():
    """当联动代码开关改变时的处理"""
    save_linkage_config()
    # [🚀 优化] 如果关闭了联动，且当前搜索框内容为数字代码，则辅助清空一次，防止残留代码误导用户
    if link_code_var and not link_code_var.get():
        val = code_entry.get().strip()
        if val and val.isdigit():
            logger.info(f"联动代码已关闭，自动清空数字代码搜索框: {val}")
            clear_code_entry()

def load_linkage_config():
    """从本地 JSON 加载联动开关状态"""
    try:
        config_path = get_conf_path("linkage_config.json", BASE_DIR)
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
                if tdx_var: tdx_var.set(config.get("tdx", True))
                if ths_var: ths_var.set(config.get("ths", True))
                if dfcf_var: dfcf_var.set(config.get("dfcf", False))
                if vis_var: vis_var.set(config.get("vis", False))
                if uniq_var: uniq_var.set(config.get("uniq", False))
                if sub_var: sub_var.set(config.get("sub", False))
                if win_var: win_var.set(config.get("win", False))
                if alert_link_var: alert_link_var.set(config.get("alert_link", True))
                if link_code_var: link_code_var.set(config.get("link_code", False))
                
                # History 过滤状态恢复
                if history_filter_enabled:
                    history_filter_enabled.set(config.get("history_enabled", False))
                if history_filter_var:
                    h_query = config.get("history_query", "")
                    if h_query:
                        history_filter_var.set(h_query)
    except Exception as e:
        logger.error(f"Failed to load linkage config: {e}")

def daily_task():
    """
    这个函数包含了你希望每天执行的逻辑。
    """
    logger.info(f"daily_task每日定时任务执行了！当前时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    # save_dataframe()
    show_tasks()
    for name, info in after_tasks.items():
        if 'worksaveday_task' == name:
            logger.info('worksaveday_task is running ,return')
            return
    start_async_save()
    # [🚀 修复] 每日定时任务同步保存并归档监控数据
    try:
        save_monitor_list()
    except Exception as e:
        logger.error(f"daily_task save_monitor_list failed: {e}")
    # 在这里添加你的具体任务，例如：



def get_next_weekday_time(target_hour, target_minute):
    """
    获取下一次交易日的指定时间
    """
    now = datetime.now()
    
    # 今天的目标时间
    target_time_today = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    
    # 获取今天的日期字符串
    today_str = now.date().strftime('%Y-%m-%d')

    # 判断今天是否是交易日
    try:
        next_trade_str = a_trade_calendar.get_next_trade_date(today_str)
        # next_trade_str = a_trade_calendar.get_next_trade_date(today_str)
    except Exception:
        # 如果今天不在交易日历中，则获取下一个交易日
        next_trade_str = a_trade_calendar.get_next_trade_date(today_str)

    # 如果今天是交易日且还没到目标时间，则使用今天
    if (get_trade_date_status() or today_str == next_trade_str) and now < target_time_today:
        return target_time_today
    
    # 否则获取下一个交易日
    # next_day_str = a_trade_calendar.get_next_trade_date(today_str)
    next_day = datetime.strptime(next_trade_str, '%Y-%m-%d')
    
    # 返回下一交易日的目标时间
    next_trade_time = next_day.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    return next_trade_time


def get_next_trade_time_mod_notest(target_hour, target_minute):
    """
    获取下一个交易日的指定时间（未来时间）
    """
    now = datetime.now()
    today_str = now.date().strftime('%Y-%m-%d')
    
    # 今天的目标时间
    target_time_today = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    
    try:
        next_trade_str = a_trade_calendar.get_next_trade_date(today_str)
    except Exception:
        # 异常直接取今天之后的下一交易日
        next_trade_str = today_str  # 防止报错
    
    # 如果今天是交易日且还没到目标时间
    if get_trade_date_status() and now < target_time_today:
        return target_time_today
    
    # 否则使用下一个交易日
    next_day = datetime.strptime(next_trade_str, '%Y-%m-%d')
    next_trade_time = next_day.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    
    # 确保 next_trade_time > now，如果出现意外，顺延一天
    if next_trade_time <= now:
        next_trade_time += timedelta(days=1)
        while not is_trade_day(next_trade_time):
            next_trade_time += timedelta(days=1)
    
    return next_trade_time


def get_next_weekday_time_out(target_hour, target_minute):
    """
    计算下一次在工作日的指定时间。
    """
    now = datetime.now()
    
    # 获取今天在工作日内的目标时间
    target_time_today = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    
    # 如果今天已经过了目标时间，或者今天是周末，则从明天开始寻找下一个工作日
    if now >= target_time_today or now.weekday() >= 5: # 5是周六，6是周日
        next_day = now + timedelta(days=1)
    else:
        # 如果今天没过目标时间且是工作日，就在今天执行
        return target_time_today

    # 循环直到找到下一个工作日
    while next_day.weekday() >= 5:
        next_day += timedelta(days=1)

    # 结合找到的日期和目标时间
    next_weekday_time = next_day.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    return next_weekday_time

def check_readldf_exist():
    # selected_date_obj = date_entry.get_date()
    # # 2. 格式化日期為字串
    # # 例如: 2025-09-03
    # date_str = selected_date_obj.strftime("%Y-%m-%d")
    global loaded_df,realdatadf,date_entry,start_init
    date_str = get_today()

    if not get_day_is_trade_day() or (get_day_is_trade_day() and (get_now_time_int() < 923)):
        if  not get_day_is_trade_day() or (get_day_is_trade_day() and (get_now_time_int() >1530  or get_now_time_int() < 923)):
            date_str = get_last_weekday_before()
    # 3. 建立檔名（這裡儲存為 CSV）
    selected_type  = type_var.get()
    filename =  os.path.join(BASE_DIR, "datacsv",f"dfcf_{date_str}.csv.bz2")
    # --- 核心檢查邏輯 ---
    if (not get_day_is_trade_day() or (get_day_is_trade_day() and (get_now_time_int() >1505  or get_now_time_int() < 923))) and  os.path.exists(filename):
        if date_entry.winfo_exists():
            try:
                date_entry.set_date(date_str)
            except Exception as e:
                logger.info(f"还不能设置: {e}")
        logger.info(f"文件 '{filename}' 已存在，放棄寫入,已加载")
        loaded_df = pd.read_csv(filename, encoding='utf-8-sig', compression="bz2")
        # loaded_df["代码"] = loaded_df["代码"].astype(object)
        # loaded_df.loc[:, '代码'] = loaded_df['代码'].astype(str).str.zfill(6)
        # 推荐写法：使用字符串作为列名
        loaded_df = loaded_df.assign(
            代码 = loaded_df["代码"].astype(str).str.zfill(6)
        )
        realdatadf = loaded_df
        return True
    else:
        # start_async_save()
        if not get_day_is_trade_day(): 
            if date_entry.winfo_exists():
                try:
                    date_entry.set_date(date_str)
                except Exception as e:
                    logger.info(f"还不能设置:{e}")

        return False

def schedule_get_ths_code_task():
    """
    每隔5分钟执行一次的任务。
    """
    
    current_time = datetime.now().strftime("%H:%M:%S")
    logger.info(f"自动更新任务get_ths_code执行于: {current_time}")
    # 在这里添加你的具体任务逻辑

    save_thread = threading.Thread(target=get_ths_code)
    save_thread.start()
    # 5分钟后再次调用此函数
    # root.after(3 * 60 * 1000, schedule_checkpid_task)
    schedule_task('get_ths_code_task',5 * 60 * 1000,schedule_get_ths_code_task)

def schedule_checkpid_task():
    """
    每隔5分钟执行一次的任务。
    """
    
    current_time = datetime.now().strftime("%H:%M:%S")
    logger.info(f"自动更新任务checkpid_task执行于: {current_time}")
    # 在这里添加你的具体任务逻辑

    save_thread = threading.Thread(target=check_pids_all)
    save_thread.start()
    # 5分钟后再次调用此函数
    # root.after(3 * 60 * 1000, schedule_checkpid_task)
    schedule_task('checkpid_task',3 * 60 * 1000,lambda: schedule_checkpid_task)

# def daily_init_src():
#     global realdatadf, loaded_df, viewdf, date_write_is_processed, start_init, last_updated_time
#     realdatadf = pd.DataFrame()
#     loaded_df = None
#     viewdf = pd.DataFrame()
#     date_write_is_processed = False
#     start_init = 0
#     last_updated_time = None
#     if date_entry.winfo_exists():
#         try:
#             date_entry.set_date(get_today())
#         except Exception as e:
#             logger.info("还不能设置日期:", e)
#     logger.info("已执行每日开盘初始化")

#     global last_update_time, message_cache
#     # global refresh_registry
#     # # 保存每个 stock_code/item_id 的刷新状态
#     # refresh_registry = {}  # {(tree, window_info, item_id): {"after_id": None}}

#     # 控制更新节流
#     UPDATE_INTERVAL = 30  # 秒，更新UI最小间隔
#     last_update_time = 0
#     message_cache = []  # 缓存队列
#     #加入队列检测
#     process_queue(root)

#     # 自动注册下一天任务
#     schedule_daily_init(root)

# def daily_init():
#     """每日开盘初始化，重启所有监控窗口刷新"""
#     global realdatadf, loaded_df, viewdf
#     global date_write_is_processed, start_init, last_updated_time
#     global last_update_time, message_cache, refresh_registry, result_queue
#     global monitor_windows
#     global root
#     logger.info("🔄 [daily_init] 每日开盘初始化开始...")

#     # --- 1️⃣ 重置状态变量 ---
#     realdatadf = pd.DataFrame()
#     loaded_df = None
#     viewdf = pd.DataFrame()
#     date_write_is_processed = False
#     start_init = 0
#     last_updated_time = None

#     last_update_time = 0
#     message_cache = []
#     refresh_registry = {}
#     # refresh_registry.clear()
#     result_queue = queue.Queue()  # 清空旧队列

#     # --- 2️⃣ 恢复日期选择框 ---
#     if date_entry.winfo_exists():
#         try:
#             date_entry.set_date(get_today())
#         except Exception as e:
#             logger.info(f"[daily_init] 日期控件未就绪: {e}")

#     # --- 3️⃣ 启动主消息队列 ---
#     process_queue(root)

#     # --- 4️⃣ 重新启动所有监控窗口的刷新任务 ---
#     if monitor_windows:
#         for stock_code, window_info in monitor_windows.items():
#             win = window_info.get("toplevel")
#             tree = window_info.get("monitor_tree")
#             stock_info = window_info.get("stock_info")
#             logger.info(f'stock_info:{stock_info}')
#             if not win or not tree:
#                 logger.info(f'stock_info :{stock_info} not win not tree')
#                 continue
#             if not win.winfo_exists():
#                 logger.info(f'stock_info :{stock_info} not win.winfo_exists')
#                 continue
#             try:
#                 item_id = stock_info[0] if stock_info else stock_code
#                 refresh_stock_data(window_info, tree, item_id)
#                 logger.info(f"✅ [daily_init] 已重启监控任务: {stock_code}")
#             except Exception as e:
#                 logger.info(f"⚠️ [daily_init] 任务重启失败 {stock_code}: {e}")
#     else:
#         logger.info("⚠️ [daily_init] 没有检测到监控窗口，跳过刷新任务")

#     logger.info("✅ [daily_init] 每日初始化完成，监控刷新系统已恢复")

#     # --- 5️⃣ 安排下一次自动初始化 ---
#     schedule_daily_init(root)

# def daily_init(*args, **kwargs):
#     """每日开盘初始化，重启所有监控窗口刷新"""
#     global realdatadf, loaded_df, viewdf
#     global date_write_is_processed, start_init, last_updated_time
#     global last_update_time, message_cache, refresh_registry, result_queue
#     global monitor_windows
#     global root

#     logger.info(f"🔄 [daily_init] 每日初始化任务启动成功 (args接收={args if args else '无'})")

#     try:
#         # --- 1️⃣ 重置状态变量 ---
#         realdatadf = pd.DataFrame()
#         loaded_df = None
#         viewdf = pd.DataFrame()
#         date_write_is_processed = False
#         start_init = 0
#         last_updated_time = None
#         last_update_time = 0
#         message_cache = []
#         refresh_registry = {}
#         result_queue = queue.Queue()  # 清空旧队列

#         # --- 2️⃣ 恢复日期选择框 ---
#         try:
#             if date_entry.winfo_exists():
#                 date_entry.set_date(get_today())
#         except Exception as e:
#             logger.info(f"⚠️ [daily_init] 日期控件未就绪: {e}")

#         # --- 3️⃣ 启动主消息队列 ---
#         try:
#             process_queue(root)
#             logger.info("🟢 [daily_init] 已启动消息队列")
#         except Exception as e:
#             logger.info(f"❌ [daily_init] 启动消息队列失败: {e}")
#             import traceback
#             traceback.print_exc()

#         # --- 4️⃣ 重启所有监控窗口刷新任务 ---
#         if monitor_windows:
#             for stock_code, window_info in monitor_windows.items():
#                 try:
#                     win = window_info.get("toplevel")
#                     tree = window_info.get("monitor_tree")
#                     stock_info = window_info.get("stock_info")
#                     if not win or not tree or not win.winfo_exists():
#                         logger.info(f"⚠️ [daily_init] 跳过无效窗口: {stock_code}")
#                         continue
#                     item_id = stock_info[0] if stock_info else stock_code
#                     refresh_stock_data(window_info, tree, item_id)
#                     logger.info(f"✅ [daily_init] 已重启监控任务: {stock_code}")
#                 except Exception as e:
#                     logger.info(f"❌ [daily_init] 任务重启失败 {stock_code}: {e}")
#                     import traceback
#                     traceback.print_exc()
#         else:
#             logger.info("⚠️ [daily_init] 没有检测到监控窗口，跳过刷新任务")

#         logger.info("✅ [daily_init] 每日初始化完成，监控刷新系统已恢复")

#     except Exception as e:
#         logger.info(f"❌ [daily_init] 主流程异常: {e}")
#         import traceback
#         traceback.print_exc()

#     finally:
#         # --- 5️⃣ 安排下一次自动初始化 ---
#         try:
#             schedule_daily_init(root)
#             logger.info("🕒 [daily_init] 已安排下一次每日初始化任务")
#         except Exception as e:
#             logger.info(f"❌ [daily_init] 安排下一次任务失败: {e}")
#             import traceback
#             traceback.print_exc()


def run_daily_init_steps_two():
    # --- 3️⃣ 启动主消息队列 ---
    global message_cache, refresh_registry, result_queue
    global monitor_windows

    message_cache = []
    refresh_registry = {}
    result_queue = queue.Queue()
    process_queue(root)
    logger.info("✅ [daily_init] 核心初始化步骤run_daily_init_steps_two")


    # --- 4️⃣ 重启所有监控窗口 ---
    if monitor_windows:
        for stock_code, window_info in monitor_windows.items():
            try:
                win = window_info.get("toplevel")
                tree = window_info.get("monitor_tree")
                stock_info = window_info.get("stock_info")

                if not win or not tree or not win.winfo_exists():
                    logger.info(f"⚠️ [daily_init] 跳过无效窗口: {stock_code}")
                    continue

                item_id = stock_info[0] if stock_info else stock_code
                refresh_stock_data(window_info, tree, item_id)
                logger.info(f"✅ [daily_init] 已重启监控任务: {stock_code}")

            except Exception as e:
                logger.info(f"❌ [daily_init] 子窗口刷新失败 {stock_code}: {e}")
                import traceback
                traceback.print_exc()
    else:
        logger.info("⚠️ [daily_init] 无监控窗口，跳过刷新")
    logger.info("⚠️ [daily_init] monitor_windows 完成")


def run_daily_init_steps():
    """执行每日初始化的核心步骤（便于重试调用）"""
    global realdatadf, loaded_df, viewdf,today_tdx_df
    global date_write_is_processed, start_init, last_updated_time
    global last_update_time

    logger.info("🔄 [daily_init] 开始执行核心初始化步骤")

    # --- 1️⃣ 重置状态变量 ---
    realdatadf = pd.DataFrame()
    loaded_df = None
    viewdf = pd.DataFrame()
    date_write_is_processed = False
    start_init = 0
    last_updated_time = None
    last_update_time = 0
    today_tdx_df = None
    # --- 2️⃣ 恢复日期控件 ---
    try:
        if date_entry.winfo_exists():
            date_entry.set_date(get_today())
    except Exception as e:
        logger.info(f"⚠️ [daily_init] 日期控件未就绪: {e}")


    logger.info("✅ [daily_init] 核心初始化步骤执行完毕")
    root.after(13*60*1000,run_daily_init_steps_two)
    logger.info("✅ [daily_init] 核心初始化步骤5分钟后run_daily_init_steps_two")
    
def daily_init(*args, **kwargs):
    global root

    logger.info(f"🕒 [daily_init] 每日初始化任务启动 (args={args if args else '无'})")

    try:
        # 执行核心初始化步骤
        run_daily_init_steps()

    except Exception as e:
        logger.info(f"❌ [daily_init] 初始化异常: {e}")
        import traceback
        traceback.print_exc()

        # ⬇⬇⬇ 关键点：5 分钟后自动重试 daily_init ⬇⬇⬇
        logger.info("⏳ [daily_init] 5 分钟后将自动重试初始化...")
        root.after(5 * 60 * 1000, lambda: daily_init("retry"))

    finally:
        # 即使出错也要安排下一天的正常 schedule
        try:
            schedule_daily_init(root)
            logger.info("📅 [daily_init] 已安排下一次每日初始化")
        except Exception as e:
            # import traceback
            # traceback.print_exception(type(e), e, e.__traceback__)
            logger.exception("❌ [daily_init] 安排下一次初始化失败（堆栈如下）")
        # except Exception as e:
        #     logger.info(f"❌ [daily_init] 安排下一次初始化失败: {e}")
        #     import traceback
        #     traceback.print_exc()



# # 保存上次的任务ID
_scheduled_task_id = None

def schedule_daily_init(root):
    """
    每日定时初始化任务：
    - 若已有定时任务，取消旧的，仅保留最后一次注册。
    - 执行时间为每天 9:20（若当前时间已过，则安排到下一工作日）
    """
    global _scheduled_task_id

    now = datetime.now()
    today_925 = now.replace(hour=9, minute=20, second=0, microsecond=0)
    # today_925 = now.replace(hour=11, minute=28, second=0, microsecond=0)
    if now > today_925:
        today_925 = get_next_weekday_time(9, 20)

    delay_ms = int((today_925 - now).total_seconds() * 1000)

    # # --- 防重复：若存在旧任务，先取消 ---
    # if _scheduled_task_id is not None:
    #     try:
    #         root.after_cancel(_scheduled_task_id)
    #         logger.info("🧹 已取消旧的定时任务，准备注册新任务。")
    #     except Exception as e:
    #         logger.info("⚠️ 取消旧任务失败:", e)

    # --- 注册新任务 ---
    def scheduled_task():
        try:
            logger.info(f"🕒 [schedule_daily_init] 开始执行每日初始化任务: {datetime.now():%H:%M:%S}")
            start_worker(daily_init)
            # start_worker(lambda: daily_init())  # ✅ 显式调用，不传 root
        except Exception as e:
            logger.info(f"❌ [schedule_daily_init] 执行每日任务异常: {e}")
            import traceback
            traceback.print_exc()
        else:
            logger.info(f"✅ [schedule_daily_init] 任务执行完毕: {datetime.now():%H:%M:%S}")
        finally:
            logger.info("🔁 [schedule_daily_init] 准备注册下一次任务")
            schedule_daily_init(root)

    # _scheduled_task_id = schedule_task('daily_init',delay_ms,lambda: scheduled_task())
    _scheduled_task_id = schedule_task('daily_init', delay_ms, scheduled_task)

    logger.info(f"✅ 已注册每日开盘初始化任务: {today_925.strftime('%Y-%m-%d %H:%M')[5:]} (任务ID={_scheduled_task_id})")
    # _scheduled_process_queue_task_id = root.after(delay_ms, lambda: process_queue(root))
    delay_ms_queue = delay_ms+30000
    _scheduled_process_queue_task_id = schedule_task('process_queue',delay_ms_queue,lambda: process_queue(root))
    # logger.info(f"✅ 已注册每日开盘初始化任务: {today_925.strftime('%Y-%m-%d %H:%M')[5:]} (任务ID={_scheduled_process_queue_task_id})")
    logger.info(f"✅ 已注册每日queue_task初始化任务: {format_next_time(delay_ms_queue)} (任务ID={_scheduled_process_queue_task_id})")
    # --- 状态显示 ---
    try:
        status_label3.config(text=f"日初始化: {today_925.strftime('%Y-%m-%d %H:%M')[5:]}")
    except Exception:
        pass

def schedule_daily_init_debug(root, interval_minutes=5):
    """
    每 interval_minutes 分钟执行一次 daily_init，用于测试循环是否正常。
    - 执行 daily_init 后自动安排下一次执行。
    """
    global _scheduled_task_id

    delay_ms = interval_minutes * 60 * 1000  # 每 interval_minutes 分钟

    def scheduled_task():
        try:
            logger.info(f"🕒 [schedule_daily_init] 开始执行每日初始化任务: {datetime.now():%H:%M:%S}")
            start_worker(daily_init)
            # start_worker(lambda: daily_init())  # ✅ 显式调用，不传 root
        except Exception as e:
            logger.info(f"❌ [schedule_daily_init] 执行每日任务异常: {e}")
            import traceback
            traceback.print_exc()
        else:
            logger.info(f"✅ [schedule_daily_init] 任务执行完毕: {datetime.now():%H:%M:%S}")
        finally:
            logger.info("🔁 [schedule_daily_init] 准备注册下一次任务")
            schedule_daily_init(root)


    # ✅ 注册任务
    _scheduled_task_id = schedule_task('daily_init', delay_ms, scheduled_task)
    logger.info(f"✅ 已注册 {interval_minutes} 分钟循环任务: 下次执行 {format_next_time(delay_ms)} (任务ID={_scheduled_task_id})")

    # ✅ 注册延迟30秒的队列任务
    delay_ms_queue = delay_ms + 30000
    _scheduled_process_queue_task_id = schedule_task('process_queue', delay_ms_queue, lambda: process_queue(root))
    logger.info(f"✅ 已注册 queue_task 延迟任务: {format_next_time(delay_ms_queue)} (任务ID={_scheduled_process_queue_task_id})")

    # ✅ 更新UI状态
    try:
        status_label3.config(text=f"下次初始化: {format_next_time(delay_ms)}")
    except Exception:
        pass


# def schedule_daily_init(root):
#     """
#     每日定时初始化任务：
#     - 若已有同名任务，则自动覆盖
#     - 执行时间为每天 9:20（若当前时间已过，则安排到下一工作日）
#     """
#     global _scheduled_task_id

#     now = datetime.now()
#     today_925 = now.replace(hour=9, minute=20, second=0, microsecond=0)
#     if now > today_925:
#         today_925 = get_next_weekday_time(9, 20)

#     delay_ms = int((today_925 - now).total_seconds() * 1000)

#     def scheduled_task():
#         try:
#             logger.info(f"🕒 [schedule_daily_init] 开始执行每日初始化任务: {datetime.now():%H:%M:%S}")
#             start_worker(daily_init)
#         except Exception as e:
#             logger.info(f"❌ [schedule_daily_init] 执行每日任务异常: {e}")
#             import traceback
#             traceback.print_exc()
#         finally:
#             # 再次注册下一次
#             schedule_daily_init(root)

#     # ✅ 注册主任务
#     _scheduled_task_id = schedule_task('daily_init', delay_ms, scheduled_task)
#     logger.info(f"✅ 已注册每日开盘初始化任务: {today_925.strftime('%Y-%m-%d %H:%M')[5:]} (任务ID={_scheduled_task_id})")

#     # ✅ 注册延迟30秒的队列任务
#     delay_ms_queue = delay_ms + 30000
#     _scheduled_process_queue_task_id = schedule_task('process_queue', delay_ms_queue, lambda: process_queue(root))
#     logger.info(f"✅ 已注册每日queue_task初始化任务: {format_next_time(delay_ms_queue)} (任务ID={_scheduled_process_queue_task_id})")

#     # ✅ 更新UI状态
#     try:
#         status_label3.config(text=f"日初始化: {today_925.strftime('%m-%d %H:%M')}")
#     except Exception:
#         pass


# update_queue = queue.Queue()

# def background_worker():
#     while True:
#         df = get_stock_changes_background()
#         update_queue.put(df)
#         time.sleep(update_interval_minutes * 60)

# def process_updates():
#     try:
#         while True:
#             df = update_queue.get_nowait()
#             update_tree(df)
#     except queue.Empty:
#         pass
#     root.after(500, process_updates)



def schedule_worktime_task(tree,update_interval_minutes=update_interval_minutes):
    """
    每隔5分钟执行一次的任务。
    """
    global start_init,loaded_df,scheduled_task,last_updated_time
    next_execution_time = get_next_weekday_time(9, 25)
    now = datetime.now()
    delay_ms = int((next_execution_time - now).total_seconds() * 1000)

    # if get_day_is_trade_day() and 924 < get_now_time_int() < 930:
    #     loaded_df = None

    # 使用 root.after() 调度任务，在回调函数中使用 lambda 包装，
    # 确保在任务完成后再次调用自身进行重新调度。
    if loaded_df is None and (get_day_is_trade_day() or start_init == 0):
        if get_work_time() or 1130 < get_now_time_int() < 1300:
            current_time = datetime.now().strftime("%H:%M:%S")
            logger.info(f"bg更新任务get_stock_changes_background执行于: {current_time}")
            # 在这里添加你的具体任务逻辑
            status_label3.config(text=f"bg更新在{current_time[:-3]}执行")
            scheduled_task = actually_start_worker(get_stock_changes_background)
            # 5分钟后再次调用此函数
            schedule_task('worktime_task',5 * 60 * 1000,lambda: schedule_worktime_task(tree))
        else:
            # status_label3.config(text=f"更新在{next_execution_time.strftime('%Y-%m-%d %H:%M')[5:]}执行")
            status_label3.config(text=f"bg延迟在{next_execution_time.strftime('%Y-%m-%d %H:%M')[5:]}执行")
            schedule_task('worktime_task',delay_ms,lambda: schedule_worktime_task(tree))
    else:
        logger.info(f"下一次background任务将在 {next_execution_time.strftime('%Y-%m-%d %H:%M:%S')} 执行，还有 {delay_ms // 1000} 秒。")
        logger.info(f"自动更新任务get_stock_changes_background执行于:在{next_execution_time.strftime('%Y-%m-%d %H:%M')[5:]}执行")
        status_label3.config(text=f"日更新{next_execution_time.strftime('%Y-%m-%d %H:%M')[5:]}")
        schedule_task('worktime_task',delay_ms,lambda: schedule_worktime_task(tree))


# def schedule_workday_task(root, target_hour, target_minute):
#     """
#     调度任务在下一个工作日的指定时间执行。
#     """
#     next_execution_time = get_next_weekday_time(target_hour, target_minute)
#     now = datetime.now()
#     delay_ms = int((next_execution_time - now).total_seconds() * 1000)
#     logger.info(f"下一次保存任务将在 {next_execution_time.strftime('%Y-%m-%d %H:%M:%S')} 执行，还有 {delay_ms // 1000} 秒。")

#     status_label2.config(text=f"存档-{next_execution_time.strftime('%Y-%m-%d %H:%M')[5:]}")
#     schedule_task('worksaveday_task',delay_ms,lambda: [daily_task(), schedule_workday_task(root, target_hour, target_minute)])

def schedule_workday_task(root, target_hour, target_minute, immediate=False):
    """
    调度任务在下一个工作日的指定时间执行。
    """
    next_execution_time = get_next_weekday_time(target_hour, target_minute)
    now = datetime.now()
    delay_ms = int((next_execution_time - now).total_seconds() * 1000)

    if immediate:
        next_execution_time = now + timedelta(seconds=30)
        delay_ms = 30 * 1000

    logger.info(f"workday_task下一次保存任务将在 {next_execution_time.strftime('%Y-%m-%d %H:%M:%S')} 执行，还有 {delay_ms // 1000} 秒。")
    
    status_label2.config(text=f"存档-{next_execution_time.strftime('%Y-%m-%d %H:%M')[5:]}")
    
    # 调度任务，执行 daily_task 后再次安排下一个工作日任务
    schedule_task(
        'worksaveday_task',
        delay_ms,
        lambda: [daily_task(), schedule_workday_task(root, target_hour, target_minute)]
    )




def bring_all_monitors_to_front(event=None):
    """
    [🚀 新增] 按 Q 键把所有监控带到最前显示，不用置顶，不用重排
    """
    # 如果焦点在文本输入控件，放行按键输入，不触发窗口提升
    if event and getattr(event, "widget", None):
        try:
            cls_name = event.widget.winfo_class()
            if cls_name in ("Entry", "TEntry", "Text", "Combobox", "TCombobox"):
                return
        except Exception:
            pass

    global monitor_windows
    if not monitor_windows:
        return

    count = 0
    for code, info in list(monitor_windows.items()):
        try:
            win = info.get("toplevel") if isinstance(info, dict) else info
            if win and win.winfo_exists():
                if win.state() == "iconic":
                    win.deiconify()
                # 尺寸自愈防护：若检测到窗口尺寸异常偏小（被意外压扁或未初始化好），立即恢复为标准 300x160
                try:
                    w = win.winfo_width()
                    h = win.winfo_height()
                    if w < 100 or h < 100:
                        x = win.winfo_x()
                        y = win.winfo_y()
                        win.geometry(f"300x160+{x}+{y}")
                except Exception:
                    pass
                # 仅将窗口提升至最前，不加 attributes("-topmost", True)，不重排位置
                win.lift()
                count += 1
        except Exception as e:
            logger.debug(f"bring monitor {code} to front failed: {e}")

    if count > 0:
        logger.info(f"已将 {count} 个监控窗口带到最前显示 (无置顶/无重排)")


def trigger_rearrange_hotkey(event=None):
    """
    [🚀 新增] 按 Alt+F 快捷键执行监控小窗口智能重排
    """
    try:
        fn = globals().get("rearrange_monitors_per_screen")
        if callable(fn):
            fn()
            logger.info("🚀 已通过快捷键 Alt+F 触发监控小窗口重排")
            try:
                if 'root' in globals() and root and root.winfo_exists():
                    toast_message(root, "🚀 已通过 Alt+F 重新排列监控窗口")
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Alt+F 触发重排失败: {e}")


def rearrange_monitor_windows_grid():
    """一键自动网格排列所有监控窗口"""
    global monitor_windows

    if not monitor_windows:
        return

    # 获取屏幕大小
    screen_width = root.winfo_screenwidth()
    screen_height = root.winfo_screenheight()

    # 起始位置
    start_x, start_y = 50, 50
    margin_x, margin_y = 5, 5  # 窗口间隔

    # 当前放置位置
    x, y = start_x, start_y
    max_col_width = 0  # 记录当前列的最大宽度

    for idx, (code, win_info) in enumerate(monitor_windows.items()):
        win = win_info.get("toplevel")
        if win and win.winfo_exists():
            try:
                # 获取窗口的实际宽高
                win.update_idletasks()
                w = win.winfo_width() or 300
                h = win.winfo_height() or 250

                # 判断是否超出屏幕高度，换列
                if y + h + margin_y > screen_height:
                    x += max_col_width + margin_x  # 向右移动
                    y = start_y                   # 回到顶端
                    max_col_width = 0             # 重置列宽

                # 移动窗口
                win.geometry(f"+{x}+{y}")

                # 更新位置
                y += h + margin_y
                max_col_width = max(max_col_width, w)

            except Exception as e:
                logger.info(f"移动窗口失败 {code}: {e}")


        # margin_x = 30
        # margin_y = 5

        # if align == "left":
        #     current_x = l + 50
        # elif align == "right":
        #     current_x = r - 50
        # else:
        #     raise ValueError("align 参数必须是 'left' 或 'right'")

        # current_y = t + 50
        # max_col_width = 0
        # max_row_height = 0
# 1️⃣ 左上角横向优先排列（normal）
def layout_from_left_top(windows, l, t, r, b, margin_x=10, margin_y=5):
    """
    左上角开始，横向优先，满宽换行
    """
    current_x = l + margin_x
    current_y = t + margin_y
    max_row_height = 0

    for win_info in windows:
        win = win_info["toplevel"]
        if not win.winfo_exists():
            continue

        w = win.winfo_width()
        h = win.winfo_height()

        # 换行
        if current_x + w + margin_x > r:
            current_x = l + margin_x
            current_y += max_row_height + margin_y
            max_row_height = 0

        win.geometry(f"{w}x{h}+{current_x}+{current_y}")
        win.configure(bg="SystemButtonFace")

        current_x += w + margin_x
        max_row_height = max(max_row_height, h)
# 2️⃣ 右下角横向优先排列（alter）
def layout_from_right_bottom(windows, l, t, r, b, margin_x=10, margin_y=5):
    """
    右下角开始，横向优先（向左），满宽换行（向上）
    """
    current_x = r - margin_x
    current_y = b - margin_y
    max_row_height = 0

    for win_info in windows:
        win = win_info["toplevel"]
        if not win.winfo_exists():
            continue

        w = win.winfo_width()
        h = win.winfo_height()

        # 换行（向上）
        if current_x - w - margin_x < l:
            current_x = r - margin_x
            current_y -= max_row_height + margin_y
            max_row_height = 0

        win.geometry(f"{w}x{h}+{current_x - w}+{current_y - h}")
        win.configure(bg="red")

        if not hasattr(win, "_alter_tdx"):
            win._alter_tdx = True

        current_x -= w + margin_x
        max_row_height = max(max_row_height, h)

def get_work_area():
    SPI_GETWORKAREA = 0x0030
    rect = ctypes.wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(
        SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
    )
    return rect.left, rect.top, rect.right, rect.bottom

def _get_monitor_rect(m):
    """
    返回物理屏幕区域 (l, t, r, b)
    兼容:
      - (l, t, r, b)
      - {"monitor": (...), "work": (...)}
    """
    if isinstance(m, dict):
        return m.get("monitor", m.get("work"))
    return m


def _get_work_rect(m):
    """
    返回可用工作区 (l, t, r, b)
    若无 work，则退化为物理屏幕
    """
    if isinstance(m, dict):
        return m.get("work", m.get("monitor"))
    return m

def get_bottom_taskbar_height():
    """返回底部任务栏高度，如果任务栏在底部，否则返回0"""
    SPI_GETWORKAREA = 48
    rect = ctypes.wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    screen_height = ctypes.windll.user32.GetSystemMetrics(1)  # SM_CYSCREEN
    taskbar_height = screen_height - rect.bottom
    taskbar_height = taskbar_height*2 if taskbar_height < 50 else taskbar_height
    logger.info(f"⚠ taskbar_height: {taskbar_height} screen_height:{screen_height} rect.bottom:{rect.bottom}")
    return max(taskbar_height, 0)

# 🪟 重排策略与过滤规则管理 (支持自定义、右键配置与自动持久化)

DEFAULT_REARRANGE_POLICY = {
    "filter_expr": "close > high4",
    "filter_enabled": True,
    "sort_by": "create_time",
    "sort_reverse": True,
    "align": "left",
    "layout": "horizontal",
    "action_alter": "bottom_right_red",
    "auto_popup_enabled": True,
    "auto_popup_limit": 10,
    "multi_screen_mode": "balanced",
    "expr_history": [
        "close > high4",
        "close > high4 and 涨幅 > 3",
        "nclose > ma5d and per1d > 0 and nclose > lastp1d",
        "涨幅 > 5",
        "dff > 0",
        "close > 10"
    ]
}

# =========================================================================
# 📊 异动类型多选分组体系与持久化管理
# =========================================================================
DEFAULT_STOCK_TYPE_GROUPS = {
    "📈 上涨异动": [
        "火箭发射", "快速反弹", "大笔买入", "封涨停板", "打开跌停板",
        "有大买盘", "竞价上涨", "高开5日线", "向上缺口", "60日新高", "60日大幅上涨"
    ],
    "📉 下跌异动": [
        "加速下跌", "高台跳水", "大笔卖出", "封跌停板", "打开涨停板",
        "有大卖盘", "竞价下跌", "低开5日线", "向下缺口", "60日新低", "60日大幅下跌"
    ]
}

# =========================================================================
# 📊 激活视图状态（最后选中的分组、多选类型列表、排序列与顺序）统一持久化体系
# =========================================================================
def load_active_view_state():
    """从 window_config.json 读取最后激活的分组与排序状态"""
    state = {
        "selected_group": "【全部】",
        "is_multi": False,
        "selected_types": [],
        "sort_col": None,
        "sort_ascending": True,
        "sort_directions": {}
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "active_view_state" in data and isinstance(data["active_view_state"], dict):
                state.update(data["active_view_state"])
            elif "main_table_sort" in data and isinstance(data["main_table_sort"], dict):
                # 兼容历史 key
                state["sort_col"] = data["main_table_sort"].get("col")
                state["sort_ascending"] = data["main_table_sort"].get("ascending", True)
                if "sort_directions" in data["main_table_sort"]:
                    state["sort_directions"] = data["main_table_sort"]["sort_directions"]
        except Exception as e:
            logger.debug(f"load_active_view_state failed: {e}")
    return state

def save_active_view_state(group=None, is_multi=None, selected_types=None, sort_col=None, sort_ascending=None, sort_dirs=None):
    """保存当前激活的分组与排序状态到 window_config.json"""
    state = load_active_view_state()
    if group is not None:
        state["selected_group"] = str(group)
    if is_multi is not None:
        state["is_multi"] = bool(is_multi)
    if selected_types is not None:
        state["selected_types"] = [str(t) for t in selected_types]
    if sort_col is not None:
        state["sort_col"] = sort_col
    if sort_ascending is not None:
        state["sort_ascending"] = bool(sort_ascending)
    if sort_dirs is not None and isinstance(sort_dirs, dict):
        state["sort_directions"] = sort_dirs

    data = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    
    data["active_view_state"] = state
    # 保持对 main_table_sort 节点的兼容同步
    data["main_table_sort"] = {
        "col": state.get("sort_col"),
        "ascending": state.get("sort_ascending", True),
        "sort_directions": state.get("sort_directions", {}),
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        logger.info(f"✅ 视图状态已成功持久化: 分组[{state.get('selected_group')}], 排序[{state.get('sort_col')}:{state.get('sort_ascending')}]")
        return True
    except Exception as e:
        logger.error(f"保存视图状态失败: {e}")
        return False

def load_stock_type_groups():
    """从 window_config.json 读取异动类型分组配置，如果不存在则使用默认预设"""
    groups = {k: list(v) for k, v in DEFAULT_STOCK_TYPE_GROUPS.items()}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "stock_type_groups" in data and isinstance(data["stock_type_groups"], dict):
                user_groups = data["stock_type_groups"]
                for g_name, g_items in user_groups.items():
                    if isinstance(g_items, list):
                        groups[g_name] = [str(x) for x in g_items if str(x) in symbol_map]
        except Exception as e:
            logger.debug(f"load_stock_type_groups failed: {e}")
    return groups

def save_stock_type_groups(groups):
    """保存异动类型分组配置到 window_config.json"""
    if not isinstance(groups, dict):
        return False
    data = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    data["stock_type_groups"] = groups
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        logger.info(f"✅ 异动类型分组配置已成功持久化保存: {list(groups.keys())}")
        return True
    except Exception as e:
        logger.error(f"保存异动类型分组配置失败: {e}")
        return False

# =========================================================================
# 📊 主表格排序列及排序方向持久化与自动恢复体系
# =========================================================================
current_table_sort = {
    "col": None,
    "ascending": True
}
try:
    _init_view_cfg = load_active_view_state()
    if _init_view_cfg.get("sort_col"):
        current_table_sort["col"] = _init_view_cfg["sort_col"]
        current_table_sort["ascending"] = _init_view_cfg.get("sort_ascending", True)
    if "sort_directions" in _init_view_cfg and isinstance(_init_view_cfg["sort_directions"], dict):
        sort_directions.update(_init_view_cfg["sort_directions"])
except Exception:
    pass

def load_main_table_sort():
    """从 window_config.json 读取主表格上次的排序方式与顺序"""
    cfg = {"col": None, "ascending": True, "sort_directions": {}}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "main_table_sort" in data and isinstance(data["main_table_sort"], dict):
                saved = data["main_table_sort"]
                if "col" in saved:
                    cfg["col"] = saved["col"]
                if "ascending" in saved:
                    cfg["ascending"] = bool(saved["ascending"])
                if "sort_directions" in saved and isinstance(saved["sort_directions"], dict):
                    cfg["sort_directions"] = saved["sort_directions"]
        except Exception as e:
            logger.debug(f"load_main_table_sort failed: {e}")
    return cfg

def save_main_table_sort(col, ascending, sort_dirs=None):
    """保存主表格当前排序列及排序方向到 window_config.json"""
    global current_table_sort
    current_table_sort["col"] = col
    current_table_sort["ascending"] = ascending

    data = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    
    table_sort_cfg = {
        "col": col,
        "ascending": ascending,
        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }
    if sort_dirs and isinstance(sort_dirs, dict):
        table_sort_cfg["sort_directions"] = sort_dirs

    data["main_table_sort"] = table_sort_cfg
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        logger.info(f"✅ 主表格排序配置已持久化: col={col}, ascending={ascending}")
        return True
    except Exception as e:
        logger.error(f"保存主表格排序配置失败: {e}")
        return False

def apply_sort_to_dataframe(df, col, ascending=True):
    """将 DataFrame 按照指定的列和顺序进行安全排序（数值与文本感知，支持级联指标补齐）"""
    if df is None or df.empty or not col:
        return df
    data = df.copy()
    
    actual_col = col
    if col == '异动类型' and '异动类型' not in data.columns and '板块' in data.columns:
        actual_col = '板块'
    elif col == '板块' and '板块' not in data.columns and '异动类型' in data.columns:
        actual_col = '异动类型'

    # 若指标列暂未在 data 中（如 rank, dff 等），尝试从全局行情指标快照级联补全
    if actual_col not in data.columns and '代码' in data.columns:
        global GLOBAL_TOP_ALL
        if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty:
            target_lower = actual_col.lower()
            match_c = None
            for c in GLOBAL_TOP_ALL.columns:
                if str(c).lower() == target_lower:
                    match_c = c
                    break
            if match_c:
                codes_str = data['代码'].astype(str).str.zfill(6)
                data[actual_col] = codes_str.map(GLOBAL_TOP_ALL[match_c]).fillna("")

    if actual_col not in data.columns:
        return data

    numeric_cols = {'rank', 'cour', 'ch_bc', 'dff', 'dff2', 'dff3', '涨幅', '价格', '量', 'count', 'price', 'percent', 'vol', 'close'}
    if actual_col in numeric_cols:
        try:
            sort_series = pd.to_numeric(data[actual_col], errors='coerce')
            data['_sort_tmp'] = sort_series
            if '时间' in data.columns:
                data.sort_values(by=['_sort_tmp', '时间'], ascending=[ascending, True], inplace=True)
            else:
                data.sort_values(by='_sort_tmp', ascending=ascending, inplace=True)
            data.drop(columns=['_sort_tmp'], inplace=True)
        except Exception as e:
            logger.debug(f"数值列排序降级: {e}")
            if '时间' in data.columns:
                data.sort_values(by=[actual_col, '时间'], ascending=[ascending, True], inplace=True)
            else:
                data.sort_values(by=actual_col, ascending=ascending, inplace=True)
    elif actual_col == '时间':
        data.sort_values(by=actual_col, ascending=ascending, inplace=True)
    else:
        if '时间' in data.columns:
            data.sort_values(by=[actual_col, '时间'], ascending=[ascending, True], inplace=True)
        else:
            data.sort_values(by=actual_col, ascending=ascending, inplace=True)
    return data

def restore_last_table_sort(tree):
    """
    启动后延迟数据加载完成后，自动恢复持久化的主表格排序列与排序顺序
    """
    global viewdf, sort_directions, current_table_sort
    cfg = load_main_table_sort()
    col = cfg.get("col")
    if not col:
        return
    ascending = cfg.get("ascending", True)
    if "sort_directions" in cfg and isinstance(cfg["sort_directions"], dict):
        sort_directions.update(cfg["sort_directions"])
    sort_directions[col] = ascending
    if col == '异动类型':
        sort_directions['板块'] = ascending

    current_table_sort["col"] = col
    current_table_sort["ascending"] = ascending

    if viewdf is not None and not viewdf.empty:
        data = viewdf.copy()
        uniq_state = uniq_var.get() if 'uniq_var' in globals() and uniq_var else False
        if uniq_state:
            data = data.drop_duplicates(subset=['代码'])
        data = apply_sort_to_dataframe(data, col, ascending=ascending)
        if 'count' not in data.columns and not data.empty:
            data = process_full_dataframe(data)
            data['count'] = data.groupby('代码')['代码'].transform('count')
        load_df_to_treeview(tree, data)
        logger.info(f"✅ [启动自愈] 已成功恢复主表格持久化排序: 列[{col}], 顺序[{'升序(从小到大)' if ascending else '降序(从大到小)'}]")

def load_rearrange_policy():
    """从 window_config.json 读取持久化的重排策略"""
    policy = DEFAULT_REARRANGE_POLICY.copy()
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "rearrange_policy" in data and isinstance(data["rearrange_policy"], dict):
                policy.update(data["rearrange_policy"])
        except Exception as e:
            logger.debug(f"load_rearrange_policy failed: {e}")
    return policy

def save_rearrange_policy(policy):
    """保存重排策略到 window_config.json"""
    data = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    data["rearrange_policy"] = policy
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        logger.info(f"✅ 重排策略已持久化保存: {policy}")
        return True
    except Exception as e:
        logger.error(f"保存重排策略失败: {e}")
        return False

def get_filter_expr_history():
    """获取持久化的最近 20 个不同的过滤表达式"""
    policy = load_rearrange_policy()
    history = policy.get("expr_history", [])
    if not isinstance(history, list) or not history:
        history = [
            "close > high4",
            "close > high4 and 涨幅 > 3",
            "nclose > ma5d and per1d > 0 and nclose > lastp1d",
            "涨幅 > 5",
            "dff > 0",
            "close > 10"
        ]
    cleaned = []
    for h in history:
        if isinstance(h, str) and h.strip() and h.strip() not in cleaned:
            cleaned.append(h.strip())
    return cleaned[:20]

def record_filter_expr_history(expr):
    """
    [🚀 新增] 自动持久化过滤表达式，最多保留最近 20 个不同的表达式 (去重并前置)
    """
    if not expr or not isinstance(expr, str) or not expr.strip():
        return get_filter_expr_history()
    expr = expr.strip()

    policy = load_rearrange_policy()
    history = policy.get("expr_history", [])
    if not isinstance(history, list):
        history = []

    # 剔除已有相同项 (忽略首尾空格)
    history = [h.strip() for h in history if isinstance(h, str) and h.strip() and h.strip() != expr]
    # 将最新表达式插入首位
    history.insert(0, expr)
    # 严格限制最多 20 个不同表达式
    history = history[:20]

    policy["expr_history"] = history
    save_rearrange_policy(policy)
    return history

# =========================================================================
# 🚫 自动弹出黑名单 (持久化) 与 当日淘汰记忆池 (Daily Dismissed) 管理体系
# =========================================================================
_daily_dismissed_stocks = set()
_last_dismissed_date = ""

def get_daily_dismissed_stocks():
    """获取今日用户手动关闭淘汰的股票代码集合 (跨日自动清空重置)"""
    global _daily_dismissed_stocks, _last_dismissed_date
    today_str = datetime.now().strftime("%Y-%m-%d")
    if _last_dismissed_date != today_str:
        _daily_dismissed_stocks = set()
        _last_dismissed_date = today_str
    return _daily_dismissed_stocks

def record_daily_dismissed(code):
    """记录今日被手动关闭淘汰的股票，当日内后续后台挖掘和测试弹出绝不重复弹出"""
    global _daily_dismissed_stocks, _last_dismissed_date
    today_str = datetime.now().strftime("%Y-%m-%d")
    if _last_dismissed_date != today_str:
        _daily_dismissed_stocks = set()
        _last_dismissed_date = today_str
    c_str = str(code).strip().zfill(6)
    if c_str:
        _daily_dismissed_stocks.add(c_str)

def load_popup_blacklist():
    """从 CONFIG_FILE 中读取用户持久化的自动弹出黑名单 (永久不弹出)"""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "popup_blacklist" in data and isinstance(data["popup_blacklist"], dict):
                return data["popup_blacklist"]
        except Exception as e:
            logger.debug(f"load_popup_blacklist failed: {e}")
    return {}

_popup_blacklist_revision = 0


def save_popup_blacklist(bl_dict):
    """保存用户自动弹出黑名单到 CONFIG_FILE"""
    data = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    data["popup_blacklist"] = bl_dict
    global _popup_blacklist_revision
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        _popup_blacklist_revision += 1
        logger.info(f"✅ 自动弹出黑名单已持久化保存，共 {len(bl_dict)} 只股票")
        return True
    except Exception as e:
        logger.error(f"保存自动弹出黑名单失败: {e}")
        return False

def add_to_popup_blacklist(code, name="", reason="手动加入黑名单"):
    """将指定股票加入自动弹出黑名单并自动持久化写盘"""
    code_str = str(code).strip().zfill(6)
    if not code_str:
        return False
    bl = load_popup_blacklist()
    if not name:
        try:
            r_eval = get_stock_eval_dict(code_str)
            name = r_eval.get("name", r_eval.get("名称", code_str))
        except Exception:
            name = code_str
    bl[code_str] = {
        "code": code_str,
        "name": name,
        "add_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason
    }
    return save_popup_blacklist(bl)

def remove_from_popup_blacklist(code):
    """将指定股票移出自动弹出黑名单并写盘"""
    code_str = str(code).strip().zfill(6)
    bl = load_popup_blacklist()
    if code_str in bl:
        del bl[code_str]
        return save_popup_blacklist(bl)
    return False

def is_in_popup_blacklist(code):
    """判断指定股票是否处于自动弹出黑名单中"""
    code_str = str(code).strip().zfill(6)
    bl = load_popup_blacklist()
    return code_str in bl

_blacklist_manager_dialog_win = None

def open_blacklist_manager_dialog(parent_win=None):
    """
    [🚀 新增] 自动弹出与挖掘黑名单集中管理弹窗：
    - 独立无模态顶层窗口，支持多屏幕与窗口位置记忆
    - 集中查看、实时搜索、手动添加、一键批量移出
    - 支持双击行或按钮向通达信发送联动广播
    - 按 Esc 键一键安全退出并保存位置
    """
    global _blacklist_manager_dialog_win, WINDOW_GEOMETRIES
    if _blacklist_manager_dialog_win and hasattr(_blacklist_manager_dialog_win, "winfo_exists") and _blacklist_manager_dialog_win.winfo_exists():
        try:
            _blacklist_manager_dialog_win.deiconify()
            _blacklist_manager_dialog_win.lift()
            _blacklist_manager_dialog_win.focus_force()
            return
        except Exception:
            pass

    win = tk.Toplevel(parent_win if parent_win else root)
    _blacklist_manager_dialog_win = win
    win.title("🚫 自动弹出与挖掘黑名单集中管理")
    win.geometry("660x480")
    win.minsize(520, 360)

    # 尝试恢复历史窗口几何位置
    win_key = "blacklist_manager_dialog"
    if win_key in WINDOW_GEOMETRIES:
        try:
            win.geometry(WINDOW_GEOMETRIES[win_key])
        except Exception:
            pass

    def on_close_bl_dialog(event=None):
        global _blacklist_manager_dialog_win
        try:
            if win.winfo_exists():
                WINDOW_GEOMETRIES[win_key] = win.geometry()
                schedule_save_positions()
        except Exception:
            pass
        _blacklist_manager_dialog_win = None
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", on_close_bl_dialog)
    win.bind("<Escape>", on_close_bl_dialog)
    win.bind("<Key-Escape>", on_close_bl_dialog)

    main_frame = ttk.Frame(win, padding=10)
    main_frame.pack(fill=tk.BOTH, expand=True)

    # 1. 顶部操作栏（添加 + 搜索过滤）
    top_bar = ttk.Frame(main_frame)
    top_bar.pack(fill=tk.X, pady=(0, 8))

    ttk.Label(top_bar, text="股票代码:").pack(side=tk.LEFT)
    var_add_code = tk.StringVar()
    entry_add = ttk.Entry(top_bar, textvariable=var_add_code, width=10)
    entry_add.pack(side=tk.LEFT, padx=(4, 8))

    def do_add_from_entry():
        code = var_add_code.get().strip().zfill(6)
        if not code or len(code) != 6:
            toast_message(win, "请输入正确的 6 位股票代码")
            return
        add_to_popup_blacklist(code)
        var_add_code.set("")
        refresh_tree()
        toast_message(win, f"已将 {code} 加入自动弹出黑名单")

    btn_add = ttk.Button(top_bar, text="➕ 加入黑名单", command=do_add_from_entry)
    btn_add.pack(side=tk.LEFT, padx=(0, 15))
    entry_add.bind("<Return>", lambda e: do_add_from_entry())

    ttk.Label(top_bar, text="🔍 搜索:").pack(side=tk.LEFT)
    var_filter = tk.StringVar()
    entry_filter = ttk.Entry(top_bar, textvariable=var_filter, width=12)
    entry_filter.pack(side=tk.LEFT, padx=(4, 8))

    def on_filter_change(event=None):
        refresh_tree()
    entry_filter.bind("<KeyRelease>", on_filter_change)

    btn_refresh = ttk.Button(top_bar, text="🔄 刷新", command=lambda: refresh_tree())
    btn_refresh.pack(side=tk.RIGHT)

    # 2. 中部表格
    tree_frame = ttk.Frame(main_frame)
    tree_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

    cols = ("code", "name", "add_time", "reason")
    tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="extended")
    tree.heading("code", text="股票代码", anchor=tk.CENTER)
    tree.heading("name", text="股票名称", anchor=tk.W)
    tree.heading("add_time", text="添加时间", anchor=tk.CENTER)
    tree.heading("reason", text="备注/原因", anchor=tk.W)

    tree.column("code", width=80, anchor=tk.CENTER)
    tree.column("name", width=100, anchor=tk.W)
    tree.column("add_time", width=160, anchor=tk.CENTER)
    tree.column("reason", width=200, anchor=tk.W)

    vsb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    vsb.pack(side=tk.RIGHT, fill=tk.Y)

    # 双击行联动 TDX
    def on_tree_double_click(event=None):
        sel = tree.selection()
        if not sel:
            return
        item_vals = tree.item(sel[0], "values")
        if item_vals:
            c = item_vals[0]
            send_to_tdx(c)
            toast_message(win, f"已向行情终端联动: {c} {item_vals[1]}")

    tree.bind("<Double-1>", on_tree_double_click)

    # 刷新表格内容
    def refresh_tree():
        for it in tree.get_children():
            tree.delete(it)
        bl_data = load_popup_blacklist()
        q = var_filter.get().strip().lower()
        count = 0
        for code_str, info in sorted(bl_data.items(), key=lambda x: x[1].get("add_time", ""), reverse=True):
            name = info.get("name", code_str)
            t_str = info.get("add_time", "")
            r_str = info.get("reason", "手动加入")
            if q and (q not in code_str.lower() and q not in name.lower()):
                continue
            tree.insert("", tk.END, values=(code_str, name, t_str, r_str))
            count += 1
        lbl_status.config(text=f"当前黑名单共 {len(bl_data)} 只股票（当前展示 {count} 只）")

    # 移出选中项
    def do_remove_selected():
        sel = tree.selection()
        if not sel:
            toast_message(win, "请先在列表中选中要移出的股票")
            return
        del_codes = []
        for s in sel:
            vals = tree.item(s, "values")
            if vals:
                del_codes.append(vals[0])
        bl = load_popup_blacklist()
        removed = 0
        for c in del_codes:
            if c in bl:
                del bl[c]
                removed += 1
        save_popup_blacklist(bl)
        refresh_tree()
        toast_message(win, f"已移出 {removed} 只黑名单股票")

    def on_tree_delete_key(event=None):
        do_remove_selected()
    tree.bind("<Delete>", on_tree_delete_key)

    def do_link_selected():
        sel = tree.selection()
        if not sel:
            toast_message(win, "请先在列表中选中股票")
            return
        item_vals = tree.item(sel[0], "values")
        if item_vals:
            c = item_vals[0]
            send_to_tdx(c)
            toast_message(win, f"已向行情终端联动: {c} {item_vals[1]}")

    def do_clear_all():
        bl = load_popup_blacklist()
        if not bl:
            toast_message(win, "当前黑名单为空")
            return
        if messagebox.askyesno("清空确认", f"确定要清空全部 {len(bl)} 只黑名单股票吗？\n清空后系统将恢复对这些股票的自动弹出挖掘。"):
            save_popup_blacklist({})
            refresh_tree()
            toast_message(win, "已清空全部自动弹出黑名单")

    # 3. 底部操作栏
    bottom_bar = ttk.Frame(main_frame)
    bottom_bar.pack(fill=tk.X)

    lbl_status = ttk.Label(bottom_bar, text="当前黑名单共 0 只股票", foreground="#555555")
    lbl_status.pack(side=tk.LEFT)

    btn_close = ttk.Button(bottom_bar, text="关闭 (Esc)", command=on_close_bl_dialog)
    btn_close.pack(side=tk.RIGHT, padx=(4, 0))

    btn_clear = ttk.Button(bottom_bar, text="🗑 清空全部", command=do_clear_all)
    btn_clear.pack(side=tk.RIGHT, padx=(4, 0))

    btn_del = ttk.Button(bottom_bar, text="❌ 移出黑名单", command=do_remove_selected)
    btn_del.pack(side=tk.RIGHT, padx=(4, 0))

    btn_link = ttk.Button(bottom_bar, text="🔗 联动所选", command=do_link_selected)
    btn_link.pack(side=tk.RIGHT, padx=(4, 0))

    # 初始载入
    refresh_tree()


# =========================================================================
# ⚙️ 异动类型多选与分组配置集中管理窗口
# =========================================================================
_stock_type_group_dialog_win = None

def open_stock_type_group_manager(parent=None):
    """
    打开异动类型多选与分组配置管理独立顶层窗口
    支持查看、新建、重命名、删除分组，自由勾选异动类型并持久化保存
    """
    global _stock_type_group_dialog_win, symbol_map
    if _stock_type_group_dialog_win and _stock_type_group_dialog_win.winfo_exists():
        _stock_type_group_dialog_win.deiconify()
        _stock_type_group_dialog_win.lift()
        _stock_type_group_dialog_win.focus_force()
        return

    win = tk.Toplevel(parent if parent else root)
    _stock_type_group_dialog_win = win
    win.title("⚙️ 异动类型分组管理与自定义配置")
    win.geometry("640x520")
    win.minsize(580, 460)

    win_key = "stock_type_group_manager_dialog"
    if win_key in WINDOW_GEOMETRIES:
        try:
            win.geometry(WINDOW_GEOMETRIES[win_key])
        except Exception:
            pass

    def on_close_group_dialog(event=None):
        global _stock_type_group_dialog_win
        try:
            if win.winfo_exists():
                WINDOW_GEOMETRIES[win_key] = win.geometry()
                schedule_save_positions()
        except Exception:
            pass
        _stock_type_group_dialog_win = None
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", on_close_group_dialog)
    win.bind("<Escape>", on_close_group_dialog)
    win.bind("<Key-Escape>", on_close_group_dialog)

    # 全部异动类型清单
    all_types = list(symbol_map.keys())

    # 本地工作副本
    working_groups = load_stock_type_groups()

    main_f = ttk.Frame(win, padding=10)
    main_f.pack(fill=tk.BOTH, expand=True)

    # 1. 顶部操作栏（分组选择与新建、删除）
    top_f = ttk.LabelFrame(main_f, text="分组选择与管理", padding=8)
    top_f.pack(fill=tk.X, pady=(0, 8))

    ttk.Label(top_f, text="当前分组:").pack(side=tk.LEFT)
    var_cur_group = tk.StringVar()
    combo_grp = ttk.Combobox(top_f, textvariable=var_cur_group, state="readonly", width=18)
    combo_grp.pack(side=tk.LEFT, padx=(4, 8))

    # 复选框状态变量字典
    chk_vars = {t: tk.BooleanVar(value=False) for t in all_types}

    def on_group_switched(event=None):
        grp_name = var_cur_group.get()
        items = working_groups.get(grp_name, [])
        for t, var in chk_vars.items():
            var.set(t in items)

    def update_combo_list(sel_name=None):
        names = list(working_groups.keys())
        combo_grp["values"] = names
        if sel_name and sel_name in names:
            var_cur_group.set(sel_name)
        elif names:
            var_cur_group.set(names[0])
        on_group_switched()

    combo_grp.bind("<<ComboboxSelected>>", on_group_switched)

    def do_new_group():
        from tkinter import simpledialog
        new_name = simpledialog.askstring("新建分组", "请输入新分组名称:", parent=win)
        if new_name and new_name.strip():
            new_name = new_name.strip()
            if new_name in working_groups:
                messagebox.showwarning("提示", f"分组 [{new_name}] 已存在！", parent=win)
                return
            working_groups[new_name] = []
            update_combo_list(new_name)
            toast_message(win, f"已创建新分组: {new_name}")

    def do_rename_group():
        cur = var_cur_group.get()
        if not cur:
            return
        if cur in ["📈 上涨异动", "📉 下跌异动"]:
            messagebox.showinfo("提示", "预设核心分组不支持重命名！", parent=win)
            return
        from tkinter import simpledialog
        new_name = simpledialog.askstring("重命名分组", f"将 [{cur}] 重命名为:", initialvalue=cur, parent=win)
        if new_name and new_name.strip() and new_name.strip() != cur:
            new_name = new_name.strip()
            if new_name in working_groups:
                messagebox.showwarning("提示", f"分组 [{new_name}] 已存在！", parent=win)
                return
            working_groups[new_name] = working_groups.pop(cur)
            update_combo_list(new_name)
            toast_message(win, f"已重命名为: {new_name}")

    def do_delete_group():
        cur = var_cur_group.get()
        if not cur:
            return
        if cur in ["📈 上涨异动", "📉 下跌异动"]:
            messagebox.showwarning("提示", "预设核心分组不能删除！如需重置可点击【恢复默认】", parent=win)
            return
        if messagebox.askyesno("确认删除", f"确定要删除分组 [{cur}] 吗？", parent=win):
            working_groups.pop(cur, None)
            update_combo_list()
            toast_message(win, f"已删除分组: {cur}")

    def do_reset_default():
        if messagebox.askyesno("恢复默认", "确定要将预设分组恢复为系统初始状态吗？", parent=win):
            for k, v in DEFAULT_STOCK_TYPE_GROUPS.items():
                working_groups[k] = list(v)
            update_combo_list(var_cur_group.get())
            toast_message(win, "已恢复系统预设分组")

    btn_new = ttk.Button(top_f, text="➕ 新建分组", command=do_new_group)
    btn_new.pack(side=tk.LEFT, padx=3)

    btn_rename = ttk.Button(top_f, text="✏️ 重命名", command=do_rename_group)
    btn_rename.pack(side=tk.LEFT, padx=3)

    btn_del = ttk.Button(top_f, text="🗑️ 删除分组", command=do_delete_group)
    btn_del.pack(side=tk.LEFT, padx=3)

    btn_reset = ttk.Button(top_f, text="🔄 恢复默认", command=do_reset_default)
    btn_reset.pack(side=tk.RIGHT, padx=3)

    # 2. 中部包含的异动类型复选矩阵
    matrix_f = ttk.LabelFrame(main_f, text="组内包含的异动类型 (勾选即加入当前分组)", padding=8)
    matrix_f.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

    # 快捷操作行
    tool_row = ttk.Frame(matrix_f)
    tool_row.pack(fill=tk.X, pady=(0, 6))

    def sync_chk_to_working():
        cur = var_cur_group.get()
        if cur:
            working_groups[cur] = [t for t in all_types if chk_vars[t].get()]

    def set_all_up():
        up_items = set(DEFAULT_STOCK_TYPE_GROUPS["📈 上涨异动"])
        for t, v in chk_vars.items():
            v.set(t in up_items)
        sync_chk_to_working()

    def set_all_down():
        down_items = set(DEFAULT_STOCK_TYPE_GROUPS["📉 下跌异动"])
        for t, v in chk_vars.items():
            v.set(t in down_items)
        sync_chk_to_working()

    def set_all(state):
        for v in chk_vars.values():
            v.set(state)
        sync_chk_to_working()

    def invert_all():
        for v in chk_vars.values():
            v.set(not v.get())
        sync_chk_to_working()

    ttk.Button(tool_row, text="全选上涨", command=set_all_up).pack(side=tk.LEFT, padx=2)
    ttk.Button(tool_row, text="全选下跌", command=set_all_down).pack(side=tk.LEFT, padx=2)
    ttk.Button(tool_row, text="全选", command=lambda: set_all(True)).pack(side=tk.LEFT, padx=2)
    ttk.Button(tool_row, text="反选", command=invert_all).pack(side=tk.LEFT, padx=2)
    ttk.Button(tool_row, text="清空", command=lambda: set_all(False)).pack(side=tk.LEFT, padx=2)

    # 网格展示 22 个类型
    grid_f = ttk.Frame(matrix_f)
    grid_f.pack(fill=tk.BOTH, expand=True)

    def on_check_toggled():
        sync_chk_to_working()

    cols_count = 5
    for idx, t in enumerate(all_types):
        r, c = divmod(idx, cols_count)
        cb = tk.Checkbutton(grid_f, text=t, variable=chk_vars[t], command=on_check_toggled,
                            font=('Microsoft YaHei', 8), padx=2, pady=2)
        cb.grid(row=r, column=c, sticky=tk.W, padx=4, pady=2)

    for c in range(cols_count):
        grid_f.grid_columnconfigure(c, weight=1)

    # 3. 底部操作栏
    bot_f = ttk.Frame(main_f)
    bot_f.pack(fill=tk.X)

    ttk.Label(bot_f, text="提示: 修改后点击保存将持久化至 window_config.json", foreground="#666666").pack(side=tk.LEFT)

    def do_save(apply_to_main=False):
        sync_chk_to_working()
        ok = save_stock_type_groups(working_groups)
        if ok:
            cur = var_cur_group.get()
            if 'refresh_main_group_combo' in globals():
                refresh_main_group_combo()
            if apply_to_main and 'apply_group_to_main' in globals():
                apply_group_to_main(cur)
            toast_message(win, "✅ 分组配置已成功保存！")
        else:
            messagebox.showerror("错误", "保存分组配置失败！", parent=win)

    ttk.Button(bot_f, text="关闭 (Esc)", command=on_close_group_dialog).pack(side=tk.RIGHT, padx=(4, 0))
    ttk.Button(bot_f, text="💾 仅保存分组", command=lambda: do_save(False)).pack(side=tk.RIGHT, padx=(4, 0))
    ttk.Button(bot_f, text="🚀 保存并立即应用", command=lambda: do_save(True)).pack(side=tk.RIGHT, padx=(4, 0))

    # 初始加载列表
    update_combo_list()

def eval_rearrange_condition(expr, row_dict):
    """安全评估重排过滤策略表达式"""
    if not expr or not expr.strip():
        return False
    expr = expr.strip()
    aliases = {
        '涨幅': ['percent', 'pct_chg'],
        'percent': ['涨幅', 'pct_chg'],
        'pct_chg': ['涨幅', 'percent'],
        '现价': ['close', 'price', 'now', 'nclose'],
        '价格': ['close', 'price', 'now', 'nclose'],
        'close': ['现价', '价格', 'price', 'now', 'nclose'],
        'price': ['现价', '价格', 'close', 'now', 'nclose'],
        'now': ['close', '现价', '价格', 'price', 'nclose'],
        'nclose': ['close', '现价', '价格', 'now', 'price'],
        '量': ['vol', 'volume'],
        '成交量': ['vol', 'volume'],
        'vol': ['量', '成交量', 'volume'],
        'volume': ['量', '成交量', 'vol'],
        'high4': ['前高4', 'h4'],
    }
    eval_scope = {}
    for k, v in row_dict.items():
        if v is not None and not (isinstance(v, float) and np.isnan(v)):
            eval_scope[str(k)] = v
            if k in aliases:
                for target_alias in aliases[k]:
                    if target_alias not in eval_scope:
                        eval_scope[target_alias] = v
    for default_key in ('close', 'now', 'nclose', 'high4', 'percent', 'price', 'vol', 'dff', 'dff2', 'rank', '涨幅', '现价', '价格', '量', '成交量'):
        if default_key not in eval_scope:
            eval_scope[default_key] = 0.0

    try:
        return bool(eval(expr, {"__builtins__": {}}, eval_scope))
    except Exception as e:
        return False

def get_bulk_eval_context():
    """
    [🚀 极限性能引擎] 一次性预加载全市场数据源上下文快照与哈希索引
    在批量扫描与重排时彻底避免成百上千次重复查找与网络/磁盘I/O
    """
    ctx = {
        "global_top": None,
        "tdx_df": None,
        "sina_df": None,
        "realdatadf": None,
        "cache": {}  # 单批次评估缓存 code -> dict
    }
    try:
        global GLOBAL_TOP_ALL, today_tdx_df, sina_data_df, realdatadf
        if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty:
            ctx["global_top"] = GLOBAL_TOP_ALL
        if 'today_tdx_df' in globals() and today_tdx_df is not None and not today_tdx_df.empty:
            ctx["tdx_df"] = today_tdx_df
        if 'sina_data_df' in globals() and sina_data_df is not None and not sina_data_df.empty:
            ctx["sina_df"] = sina_data_df
        if 'realdatadf' in globals() and realdatadf is not None and isinstance(realdatadf, pd.DataFrame) and not realdatadf.empty:
            ctx["realdatadf"] = realdatadf
    except Exception:
        pass
    return ctx

def get_stock_eval_dict(code_str, context=None):
    """根据股票代码获取其用于评估和查看的全部可用字段数据字典 (支持多源级联、批量加速与单批次快照缓存)"""
    code_str = str(code_str).strip().zfill(6)
    if not code_str:
        return {}

    # 若提供了批量评估上下文且已缓存该股票，直接返回缓存快照拷贝（耗时 0.001ms）
    if context is not None and isinstance(context, dict):
        cache_map = context.setdefault("cache", {})
        if code_str in cache_map:
            return cache_map[code_str].copy()

    row_dict = {}
    
    # 1. 尝试从 GLOBAL_TOP_ALL 取
    global GLOBAL_TOP_ALL
    base_global = context.get("global_top") if context else (GLOBAL_TOP_ALL if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty else None)
    if base_global is not None and not base_global.empty:
        idx_match = code_str
        if idx_match not in base_global.index:
            try: idx_match = int(code_str)
            except Exception: pass
        if idx_match in base_global.index:
            try:
                row = base_global.loc[idx_match]
                if hasattr(row, "to_dict"):
                    row_dict.update(row.to_dict())
                elif isinstance(row, pd.DataFrame) and not row.empty:
                    row_dict.update(row.iloc[0].to_dict())
            except Exception:
                pass

    # 2. 尝试从全市场技术指标库补充 (补齐 ma5d, ma10d, high4, lastp1d, per1d 等)
    try:
        global today_tdx_df
        if context is not None:
            base_tdx = context.get("tdx_df")
        else:
            base_tdx = today_tdx_df if 'today_tdx_df' in globals() and today_tdx_df is not None and not today_tdx_df.empty else _get_tdx_data_df()
        
        if base_tdx is not None and not base_tdx.empty:
            idx_tdx = code_str
            if idx_tdx not in base_tdx.index:
                try: idx_tdx = int(code_str)
                except Exception: pass
            if idx_tdx in base_tdx.index:
                tdx_row = base_tdx.loc[idx_tdx]
                tdx_dict = tdx_row.to_dict() if hasattr(tdx_row, "to_dict") else (tdx_row.iloc[0].to_dict() if isinstance(tdx_row, pd.DataFrame) else {})
                for k, v in tdx_dict.items():
                    if k not in row_dict or row_dict[k] is None or (isinstance(row_dict[k], (int, float)) and row_dict[k] == 0):
                        row_dict[k] = v
    except Exception as e:
        logger.debug(f"从 TDX 数据补充指标失败: {e}")

    # 3. 尝试从全市场实时行情快照补充 (确保冷门/无异动的股票也能获取最新 close, now, open, high, low, volume)
    try:
        global sina_data_df
        if context is not None:
            sina_df = context.get("sina_df")
        else:
            sina_df = sina_data_df if 'sina_data_df' in globals() and sina_data_df is not None and not sina_data_df.empty else _get_sina_data_realtime(None)
            
        if sina_df is not None and not sina_df.empty:
            idx_sina = code_str
            if idx_sina not in sina_df.index:
                try: idx_sina = int(code_str)
                except Exception: pass
            if idx_sina in sina_df.index:
                sina_row = sina_df.loc[idx_sina]
                sina_dict = sina_row.to_dict() if hasattr(sina_row, "to_dict") else (sina_row.iloc[0].to_dict() if isinstance(sina_row, pd.DataFrame) else {})
                for k, v in sina_dict.items():
                    if k not in row_dict or row_dict[k] is None or (isinstance(row_dict[k], (int, float)) and row_dict[k] == 0):
                        row_dict[k] = v
    except Exception as e:
        logger.debug(f"从 SINA 实时数据补充行情失败: {e}")

    # 4. 尝试从 realdatadf (若有) 补充
    try:
        global realdatadf
        base_rd = context.get("realdatadf") if context else (realdatadf if 'realdatadf' in globals() and realdatadf is not None and isinstance(realdatadf, pd.DataFrame) and not realdatadf.empty else None)
        if base_rd is not None and not base_rd.empty:
            idx_rd = code_str
            if idx_rd not in base_rd.index:
                try: idx_rd = int(code_str)
                except Exception: pass
            if idx_rd in base_rd.index:
                rd_row = base_rd.loc[idx_rd]
                rd_dict = rd_row.to_dict() if hasattr(rd_row, "to_dict") else (rd_row.iloc[0].to_dict() if isinstance(rd_row, pd.DataFrame) else {})
                for k, v in rd_dict.items():
                    if k not in row_dict or row_dict[k] is None or (isinstance(row_dict[k], (int, float)) and row_dict[k] == 0):
                        row_dict[k] = v
    except Exception:
        pass

    # 5. 尝试从 monitor_windows 取实时窗口补充 (防 0 覆盖，优先取 tree 第一项)
    global monitor_windows
    eval_monitors = context.get("monitors", monitor_windows) if context is not None else monitor_windows
    if eval_monitors and code_str in eval_monitors:
        info = eval_monitors[code_str]
        # 5.1 尝试从小窗口 tree 提取最新一条已接收的异动
        try:
            m_tree = info.get("tree")
            if m_tree and hasattr(m_tree, "get_children"):
                items = m_tree.get_children()
                if items:
                    first_vals = m_tree.item(items[0], "values")
                    # 小窗口 columns: ('时间', '异动类型', '涨幅', '价格', '量')
                    if len(first_vals) >= 5:
                        p_str = float(first_vals[3]) if first_vals[3] else 0.0
                        pct_str = float(first_vals[2]) if first_vals[2] else 0.0
                        vol_str = float(first_vals[4]) if first_vals[4] else 0.0
                        if p_str > 0 and (row_dict.get("close", 0) <= 0):
                            row_dict["close"] = p_str
                            row_dict["price"] = p_str
                        if pct_str != 0 and (row_dict.get("percent", 0) == 0):
                            row_dict["percent"] = pct_str
                        if vol_str > 0 and (row_dict.get("vol", 0) <= 0):
                            row_dict["vol"] = vol_str
        except Exception:
            pass

        # 5.2 补充来自 stock_info 的元数据 (但严格不以 0 覆盖已有有效值)
        if "stock_info" in info and info["stock_info"]:
            s_info = info["stock_info"]
            try:
                if not row_dict.get("code"): row_dict["code"] = str(s_info[0])
                if not row_dict.get("name"): row_dict["name"] = str(s_info[1])
                if len(s_info) > 2 and float(s_info[2] or 0) > 0: row_dict["cour"] = float(s_info[2])
                if len(s_info) > 3 and float(s_info[3] or 0) > 0: row_dict["ch_bc"] = float(s_info[3])
                if len(s_info) > 4 and float(s_info[4] or 0) != 0 and (row_dict.get("percent", 0) == 0): row_dict["percent"] = float(s_info[4])
                if len(s_info) > 5 and float(s_info[5] or 0) > 0 and (row_dict.get("close", 0) <= 0):
                    row_dict["price"] = float(s_info[5])
                    row_dict["close"] = float(s_info[5])
                if len(s_info) > 6 and float(s_info[6] or 0) > 0 and (row_dict.get("vol", 0) <= 0): row_dict["vol"] = float(s_info[6])
                if "time" not in row_dict: row_dict["time"] = str(s_info[-1])
            except Exception:
                pass

    # 6. 核心指标归一化与自愈 (SSOT: close / price / 现价 / 价格 / percent / 涨幅)
    # 6.1 现价归一化: 按优先级在各个现价别名中寻找首个 > 0 的有效价格
    price_candidates = ['close', 'now', 'price', '现价', '价格', 'nclose', 'lastp']
    valid_price = 0.0
    for pc in price_candidates:
        if pc in row_dict and row_dict[pc] is not None:
            try:
                v_f = float(row_dict[pc])
                if v_f > 0:
                    valid_price = v_f
                    break
            except Exception:
                pass
    if valid_price > 0:
        row_dict['close'] = valid_price
        row_dict['now'] = valid_price
        row_dict['price'] = valid_price
        row_dict['现价'] = valid_price
        row_dict['价格'] = valid_price
        if 'nclose' not in row_dict or float(row_dict.get('nclose') or 0) <= 0:
            row_dict['nclose'] = valid_price

    # 6.2 涨幅计算自愈: 若 percent 为 0 但有 close 与昨收 (lastp1d 或 llastp)
    curr_pct = 0.0
    for pct_k in ['percent', '涨幅', 'pct_chg']:
        if pct_k in row_dict and row_dict[pct_k] is not None:
            try:
                p_f = float(row_dict[pct_k])
                if p_f != 0.0:
                    curr_pct = p_f
                    break
            except Exception:
                pass
    if curr_pct == 0.0 and valid_price > 0:
        prev_p = 0.0
        for prev_k in ['lastp1d', 'llastp', 'prev_close', 'preclose']:
            if prev_k in row_dict and row_dict[prev_k] is not None:
                try:
                    pv = float(row_dict[prev_k])
                    if pv > 0:
                        prev_p = pv
                        break
                except Exception:
                    pass
        if prev_p > 0:
            curr_pct = round((valid_price - prev_p) / prev_p * 100.0, 2)
    row_dict['percent'] = curr_pct
    row_dict['涨幅'] = curr_pct
    row_dict['pct_chg'] = curr_pct

    # 7. 注入双向别名
    aliases = {
        '涨幅': ['percent', 'pct_chg'],
        'percent': ['涨幅', 'pct_chg'],
        'pct_chg': ['涨幅', 'percent'],
        '现价': ['close', 'price', 'now', 'nclose'],
        '价格': ['close', 'price', 'now', 'nclose'],
        'close': ['现价', '价格', 'price', 'now', 'nclose'],
        'now': ['close', '现价', '价格', 'price', 'nclose'],
        'nclose': ['close', '现价', '价格', 'now', 'price'],
        'price': ['现价', '价格', 'close', 'now', 'nclose'],
        '量': ['vol', 'volume'],
        '成交量': ['vol', 'volume'],
        'vol': ['量', '成交量', 'volume'],
        'volume': ['量', '成交量', 'vol'],
        'high4': ['前高4', 'h4'],
    }
    for k, v in list(row_dict.items()):
        if k in aliases:
            for target_alias in aliases[k]:
                if target_alias not in row_dict:
                    row_dict[target_alias] = v

    return row_dict

def evaluate_condition_detail(expr, row_dict):
    """安全评估重排过滤策略表达式并返回详细测试报告"""
    if not expr or not expr.strip():
        return False, "❌ 过滤表达式为空", {}, []
    expr = expr.strip()
    aliases = {
        '涨幅': ['percent', 'pct_chg'],
        'percent': ['涨幅', 'pct_chg'],
        'pct_chg': ['涨幅', 'percent'],
        '现价': ['close', 'price', 'now', 'nclose'],
        '价格': ['close', 'price', 'now', 'nclose'],
        'close': ['现价', '价格', 'price', 'now', 'nclose'],
        'price': ['现价', '价格', 'close', 'now', 'nclose'],
        'now': ['close', '现价', '价格', 'price', 'nclose'],
        'nclose': ['close', '现价', '价格', 'now', 'price'],
        '量': ['vol', 'volume'],
        '成交量': ['vol', 'volume'],
        'vol': ['量', '成交量', 'volume'],
        'volume': ['量', '成交量', 'vol'],
        'high4': ['前高4', 'h4'],
    }
    eval_scope = {}
    for k, v in row_dict.items():
        if v is not None and not (isinstance(v, float) and np.isnan(v)):
            eval_scope[str(k)] = v
            if k in aliases:
                for target_alias in aliases[k]:
                    if target_alias not in eval_scope:
                        eval_scope[target_alias] = v
    for default_key in ('close', 'now', 'nclose', 'high4', 'percent', 'price', 'vol', 'dff', 'dff2', 'rank', '涨幅', '现价', '价格', '量', '成交量'):
        if default_key not in eval_scope:
            eval_scope[default_key] = 0.0

    import re
    # 提取涉及变量
    tokens = re.findall(r'[a-zA-Z_一-龥][a-zA-Z0-9_一-龥]*', expr)
    keywords = {'and', 'or', 'not', 'in', 'is', 'True', 'False', 'None'}
    involved_vars = {}
    for t in tokens:
        if t not in keywords and t in eval_scope:
            involved_vars[t] = eval_scope[t]

    # 子条件拆解
    sub_conditions = []
    parts = re.split(r'\s+(?:and|or)\s+', expr)
    for p in parts:
        p_clean = p.strip().strip("()")
        if p_clean:
            try:
                sub_res = bool(eval(p_clean, {"__builtins__": {}}, eval_scope))
                sub_conditions.append((p_clean, sub_res, None))
            except Exception as ex:
                sub_conditions.append((p_clean, False, str(ex)))

    try:
        total_res = bool(eval(expr, {"__builtins__": {}}, eval_scope))
        return total_res, None, involved_vars, sub_conditions
    except Exception as e:
        return False, str(e), involved_vars, sub_conditions

# 全局重排独立窗口句柄 (防重激活与非模态支持)
_rearrange_policy_dialog_win = None
_rearrange_test_dialog_win = None

def shake_window(win, shakes=8, distance=8, delay=30):
    """窗口左右微抖震动效果，增强视觉提示感 (纯位置位移，绝不压缩窗口尺寸)"""
    if not win or not hasattr(win, "winfo_exists") or not win.winfo_exists():
        return
    try:
        # 先刷新未决布局
        win.update_idletasks()
        orig_x = win.winfo_x()
        orig_y = win.winfo_y()
        w = win.winfo_width()
        h = win.winfo_height()

        # 尺寸硬防护：若窗口尚未渲染完成或尺寸异常偏小 (< 100)，自动恢复为 300x160
        if w < 100 or h < 100:
            w, h = 300, 160
            win.geometry(f"{w}x{h}+{orig_x}+{orig_y}")

        def _do_shake(step=0):
            if not win.winfo_exists() or step >= shakes * 2:
                try:
                    # 复位至原始位置（采用纯位置语法 +x+y，杜绝覆盖窗口宽高）
                    win.geometry(f"+{orig_x}+{orig_y}")
                except Exception:
                    pass
                return
            dx = distance if (step % 2 == 0) else -distance
            try:
                # 仅在 X 轴微移，绝不重设或修改宽和高
                win.geometry(f"+{orig_x + dx}+{orig_y}")
            except Exception:
                pass
            win.after(delay, _do_shake, step + 1)

        _do_shake(0)
    except Exception:
        pass

def trigger_stock_popup_and_shake(code_str, parent_win=None):
    """针对指定股票代码触发监控窗口弹出、置顶、闪红与震动测试"""
    global monitor_windows
    code_str = str(code_str).strip().zfill(6)
    if not code_str:
        return

    r_dict = get_stock_eval_dict(code_str)
    name_str = r_dict.get('name', r_dict.get('名称', code_str))
    pct_val = float(r_dict.get('percent', r_dict.get('涨幅', 0.0)))
    close_val = float(r_dict.get('close', r_dict.get('现价', 0.0)))
    vol_val = float(r_dict.get('vol', r_dict.get('量', 0.0)))
    c_time_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    win_info = monitor_windows.get(code_str) if monitor_windows else None
    is_new = False

    if not win_info or "toplevel" not in win_info or not win_info["toplevel"].winfo_exists():
        # 未打开窗口：创建并弹出
        new_s_info = [code_str, name_str, 1, 1.0, pct_val, close_val, vol_val, c_time_str]
        try:
            create_monitor_window(new_s_info)
            win_info = monitor_windows.get(code_str) if monitor_windows else None
            is_new = True
        except Exception as e:
            logger.error(f"创建监控窗口失败 ({code_str}): {e}")

    if win_info and "toplevel" in win_info:
        win = win_info["toplevel"]
        if win and win.winfo_exists():
            win._auto_popup = True
            win._alter_tdx = True
            win.deiconify()
            win.lift()
            win.attributes("-topmost", True)
            win.after(300, lambda: win.attributes("-topmost", False) if win.winfo_exists() else None)
            
            # 触发震动与高亮变红
            shake_window(win)
            highlight_window(win, alter_tdx=True)

            status_text = "新创建并自动弹出" if is_new else "已有窗口前置唤醒"
            msg = f"🔔 已对 [{code_str} {name_str}] {status_text}，已触发震动与闪红报警！"
            toast_message(parent_win or root, msg)
            logger.info(f"🎯 [SHAKE_TEST] {msg}")

def open_rearrange_test_dialog(parent_win=None, var_parent_expr=None):
    """
    [🚀 新增] 重排策略过滤测试与可用字段数据查看弹窗 (独立无模态窗口，支持窗口位置持久化)
    """
    global WINDOW_GEOMETRIES, _rearrange_test_dialog_win
    if _rearrange_test_dialog_win and hasattr(_rearrange_test_dialog_win, "winfo_exists") and _rearrange_test_dialog_win.winfo_exists():
        try:
            _rearrange_test_dialog_win.deiconify()
            _rearrange_test_dialog_win.lift()
            _rearrange_test_dialog_win.focus_force()
            return _rearrange_test_dialog_win
        except Exception:
            pass

    test_win = tk.Toplevel(root)
    _rearrange_test_dialog_win = test_win
    test_win.title("🧪 重排策略过滤测试与字段数据查看")
    
    # 窗口位置恢复与持久化
    saved_geo = WINDOW_GEOMETRIES.get("rearrange_test_dialog")
    if saved_geo:
        try:
            test_win.geometry(saved_geo)
        except Exception:
            test_win.geometry("700x560")
    else:
        test_win.geometry("700x560")
        try:
            test_win.update_idletasks()
            pw = root
            x = pw.winfo_x() + (pw.winfo_width() - 700) // 2
            y = pw.winfo_y() + (pw.winfo_height() - 560) // 2
            test_win.geometry(f"+{max(0, x)}+{max(0, y)}")
        except Exception:
            pass

    # [彻底独立无模态] 不调用 transient，不设置 grab_set，用户可自由切换操作主窗口和其他监控小窗口

    def on_close_test_win(event=None):
        global _rearrange_test_dialog_win
        try:
            WINDOW_GEOMETRIES["rearrange_test_dialog"] = test_win.geometry()
            schedule_save_positions()
        except Exception:
            pass
        _rearrange_test_dialog_win = None
        test_win.destroy()
        return "break"

    test_win.protocol("WM_DELETE_WINDOW", on_close_test_win)
    test_win.bind("<Escape>", on_close_test_win)
    test_win.bind("<Key-Escape>", on_close_test_win)

    # 顶层布局
    top_frame = ttk.Frame(test_win, padding=(10, 8, 10, 4))
    top_frame.pack(fill=tk.X)

    # 标的选择
    ttk.Label(top_frame, text="股票标的:").pack(side=tk.LEFT)
    stock_options = []
    global monitor_windows
    if monitor_windows:
        for c, info in monitor_windows.items():
            name = info.get("stock_info", ["", ""])[1] if "stock_info" in info else ""
            stock_options.append(f"{c} {name}".strip())
    if not stock_options:
        global GLOBAL_TOP_ALL
        if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty:
            for c in GLOBAL_TOP_ALL.index[:10]:
                stock_options.append(str(c).zfill(6))
    if not stock_options:
        stock_options = ["600688 上海石化", "002526 山东矿机", "000001 平安银行"]

    var_stock = tk.StringVar(value=stock_options[0] if stock_options else "")
    combo_stock = ttk.Combobox(top_frame, values=stock_options, textvariable=var_stock, width=22)
    combo_stock.pack(side=tk.LEFT, padx=(4, 8))

    ttk.Label(top_frame, text="或输入代码:").pack(side=tk.LEFT)
    var_custom_code = tk.StringVar()
    entry_code = ttk.Entry(top_frame, textvariable=var_custom_code, width=10)
    entry_code.pack(side=tk.LEFT, padx=(2, 6))

    btn_fetch = ttk.Button(top_frame, text="🔄 载入数据")
    btn_fetch.pack(side=tk.LEFT, padx=2)

    # [🚀 增强] 股票直接联动按钮
    def do_link_current_stock():
        code = get_selected_code()
        if code:
            try:
                send_to_tdx(code)
                toast_message(test_win, f"🔗 已联动股票: {code}")
            except Exception as e:
                logger.error(f"联动股票失败: {e}")

    btn_link = ttk.Button(top_frame, text="🔗 联动", width=8, command=do_link_current_stock)
    btn_link.pack(side=tk.LEFT, padx=(4, 2))

    # [🚀 增强] 弹出震动测试按钮 (针对指定股票代码触发弹出与窗口震动测试)
    def do_popup_shake_test():
        code = get_selected_code()
        if code:
            trigger_stock_popup_and_shake(code, test_win)

    btn_shake = ttk.Button(top_frame, text="🔔 弹出震动", width=11, command=do_popup_shake_test)
    btn_shake.pack(side=tk.LEFT, padx=(4, 2))

    # 测试表达式输入与控制
    expr_frame = ttk.Frame(test_win, padding=(10, 4, 10, 6))
    expr_frame.pack(fill=tk.X)

    ttk.Label(expr_frame, text="测试表达式:").pack(side=tk.LEFT)
    initial_expr = var_parent_expr.get() if var_parent_expr else "close > high4"
    var_test_expr = tk.StringVar(value=initial_expr)
    entry_test_expr = ttk.Entry(expr_frame, textvariable=var_test_expr, width=36)
    entry_test_expr.pack(side=tk.LEFT, padx=(4, 6), fill=tk.X, expand=True)

    btn_run = ttk.Button(expr_frame, text="▶ 执行测试")
    btn_run.pack(side=tk.LEFT, padx=3)

    def on_select_test_history(event=None):
        val = combo_test_history.get()
        if val:
            var_test_expr.set(val)
            run_test_eval()

    combo_test_history = ttk.Combobox(expr_frame, values=get_filter_expr_history(), state="readonly", width=16)
    combo_test_history.set("📜 历史规则 ▾")
    combo_test_history.bind("<<ComboboxSelected>>", on_select_test_history)
    combo_test_history.pack(side=tk.LEFT, padx=2)

    def sync_to_parent():
        t_val = var_test_expr.get().strip()
        if t_val:
            record_filter_expr_history(t_val)
            try:
                combo_test_history["values"] = get_filter_expr_history()
            except Exception:
                pass
        if var_parent_expr:
            var_parent_expr.set(t_val)
            toast_message(test_win, "已同步到重排策略过滤表达式！")

    btn_sync = ttk.Button(expr_frame, text="📥 同步至策略", command=sync_to_parent)
    btn_sync.pack(side=tk.LEFT, padx=3)

    # 中部 Tab 视图 (结果摘要 / 所有可用字段)
    nb = ttk.Notebook(test_win)
    nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)

    # Tab 1: 结果摘要
    tab_summary = ttk.Frame(nb)
    nb.add(tab_summary, text=" 📋 检查结果摘要 ")

    txt_summary = tk.Text(tab_summary, wrap=tk.WORD, bg="#12131a", fg="#e2e2e5",
                          insertbackground="#ffffff", selectbackground="#264f78",
                          font=("Consolas", 10))
    scroll_txt = ttk.Scrollbar(tab_summary, orient=tk.VERTICAL, command=txt_summary.yview)
    txt_summary.configure(yscrollcommand=scroll_txt.set)
    txt_summary.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scroll_txt.pack(side=tk.RIGHT, fill=tk.Y)

    # 配置高亮标签
    txt_summary.tag_config("title", foreground="#58a6ff", font=("Consolas", 10, "bold"))
    txt_summary.tag_config("pass", foreground="#3fb950", font=("Consolas", 10, "bold"))
    txt_summary.tag_config("fail", foreground="#f85149", font=("Consolas", 10, "bold"))
    txt_summary.tag_config("var_key", foreground="#d2a8ff")
    txt_summary.tag_config("var_val", foreground="#79c0ff")
    txt_summary.tag_config("sub_ok", foreground="#3fb950")
    txt_summary.tag_config("sub_fail", foreground="#f85149")

    # Tab 2: 字段与数据详情
    tab_cols = ttk.Frame(nb)
    nb.add(tab_cols, text=" 📊 可用字段与数据查看 (cols) ")

    col_filter_frame = ttk.Frame(tab_cols, padding=(4, 4, 4, 4))
    col_filter_frame.pack(fill=tk.X)
    ttk.Label(col_filter_frame, text="🔍 过滤字段名:").pack(side=tk.LEFT)
    var_col_filter = tk.StringVar()
    entry_col_filter = ttk.Entry(col_filter_frame, textvariable=var_col_filter, width=20)
    entry_col_filter.pack(side=tk.LEFT, padx=4)
    ttk.Label(col_filter_frame, text="💡 提示: 双击字段行可直接插入到测试表达式",
              foreground="#888888", font=("Microsoft YaHei", 8)).pack(side=tk.LEFT, padx=6)

    tree_cols = ttk.Treeview(tab_cols, columns=("col", "alias", "val", "type"), show="headings", height=12)
    tree_cols.heading("col", text="字段名 (col)")
    tree_cols.heading("alias", text="别名 / 描述")
    tree_cols.heading("val", text="当前数值 (value)")
    tree_cols.heading("type", text="数据类型")
    tree_cols.column("col", width=160, anchor="w")
    tree_cols.column("alias", width=140, anchor="w")
    tree_cols.column("val", width=160, anchor="w")
    tree_cols.column("type", width=90, anchor="center")

    scroll_tree = ttk.Scrollbar(tab_cols, orient=tk.VERTICAL, command=tree_cols.yview)
    tree_cols.configure(yscrollcommand=scroll_tree.set)
    tree_cols.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scroll_tree.pack(side=tk.RIGHT, fill=tk.Y)

    # 双击字段行插入到表达式
    def on_tree_double_click(event):
        sel = tree_cols.selection()
        if sel:
            item = tree_cols.item(sel[0])
            col_name = item["values"][0]
            current_text = var_test_expr.get()
            if current_text:
                var_test_expr.set(current_text + " " + col_name)
            else:
                var_test_expr.set(col_name)
            entry_test_expr.focus_set()
            entry_test_expr.icursor(tk.END)

    tree_cols.bind("<Double-Button-1>", on_tree_double_click)

    # 当前缓存的数据字典
    cached_row_dict = {}

    def get_selected_code():
        custom = var_custom_code.get().strip()
        if custom:
            return custom.zfill(6)
        combo_val = var_stock.get().strip()
        if combo_val:
            parts = combo_val.split()
            return parts[0].zfill(6)
        return "600688"

    def refresh_data_and_test(event=None):
        nonlocal cached_row_dict
        code = get_selected_code()
        cached_row_dict = get_stock_eval_dict(code)
        
        # 刷新 Tab 2 字段表格
        refresh_col_tree()
        # 执行测试并刷新 Tab 1
        run_test_eval()

    def refresh_col_tree(event=None):
        tree_cols.delete(*tree_cols.get_children())
        filter_str = var_col_filter.get().strip().lower()
        alias_map = {
            "percent": "涨幅(%)", "涨幅": "percent", "close": "现价/收盘价", "现价": "close",
            "price": "价格", "high4": "前高4日最高价", "vol": "成交量", "volume": "成交量",
            "cour": "异动次数", "ch_bc": "异动强度", "dff": "DFF差值", "dff2": "DFF2指标",
            "rank": "行业/板块排名", "time": "最新时间", "code": "股票代码", "name": "股票名称"
        }
        for k in sorted(cached_row_dict.keys(), key=lambda x: str(x)):
            k_str = str(k)
            if filter_str and (filter_str not in k_str.lower() and filter_str not in str(alias_map.get(k, "")).lower()):
                continue
            v = cached_row_dict[k]
            v_str = f"{v:.4f}" if isinstance(v, float) else str(v)
            t_str = type(v).__name__
            alias_desc = alias_map.get(k, "-")
            tree_cols.insert("", tk.END, values=(k_str, alias_desc, v_str, t_str))

    entry_col_filter.bind("<KeyRelease>", refresh_col_tree)

    def run_test_eval(event=None):
        expr = var_test_expr.get().strip()
        code = get_selected_code()
        name = cached_row_dict.get("name", "")
        close_val = cached_row_dict.get("close", cached_row_dict.get("现价", "-"))
        pct_val = cached_row_dict.get("percent", cached_row_dict.get("涨幅", "-"))

        total_pass, err_msg, inv_vars, sub_conds = evaluate_condition_detail(expr, cached_row_dict)

        txt_summary.delete("1.0", tk.END)
        txt_summary.insert(tk.END, "[ 检查结果摘要 ]\n", "title")
        txt_summary.insert(tk.END, f"股票: {code} {name}  (最新价: {close_val}, 涨幅: {pct_val}%)\n")
        txt_summary.insert(tk.END, "=" * 60 + "\n")
        txt_summary.insert(tk.END, f"测试表达式: {expr}\n")
        if err_msg:
            txt_summary.insert(tk.END, f"求值状态: {err_msg}\n", "fail")
        else:
            if total_pass:
                txt_summary.insert(tk.END, "是否通过: ✅ 是 (命中重排策略分流，排在右下角红底)\n", "pass")
            else:
                txt_summary.insert(tk.END, "是否通过: ❌ 否 (未命中过滤条件，按常规排布)\n", "fail")
        
        txt_summary.insert(tk.END, "-" * 60 + "\n")
        txt_summary.insert(tk.END, "当前涉及字段及数值:\n")
        if inv_vars:
            for vk, vv in inv_vars.items():
                txt_summary.insert(tk.END, f"  - ")
                txt_summary.insert(tk.END, f"{vk}: ", "var_key")
                txt_summary.insert(tk.END, f"{vv}\n", "var_val")
        else:
            txt_summary.insert(tk.END, "  (无涉及变量或变量未定义)\n")

        txt_summary.insert(tk.END, "\n子条件拆解求值明细:\n")
        if sub_conds:
            for sub_p, sub_ok, sub_err in sub_conds:
                if sub_err:
                    txt_summary.insert(tk.END, f"  ❌ {sub_p}  ->  {sub_err}\n", "sub_fail")
                elif sub_ok:
                    txt_summary.insert(tk.END, f"  ✔ {sub_p}  ->  [True]\n", "sub_ok")
                else:
                    txt_summary.insert(tk.END, f"  ✖ {sub_p}  ->  [False]\n", "sub_fail")
        else:
            txt_summary.insert(tk.END, "  (单项条件)\n")
        
        txt_summary.insert(tk.END, "=" * 60 + "\n")
        txt_summary.insert(tk.END, f"提示: 点击上方 [ 📊 可用字段与数据查看 ] 标签页可查看当前股票全部可用列\n")

    btn_fetch.config(command=refresh_data_and_test)
    btn_run.config(command=run_test_eval)
    combo_stock.bind("<<ComboboxSelected>>", refresh_data_and_test)
    entry_code.bind("<Return>", refresh_data_and_test)
    entry_test_expr.bind("<Return>", run_test_eval)
    entry_test_expr.bind("<Escape>", on_close_test_win)
    entry_code.bind("<Escape>", on_close_test_win)
    txt_summary.bind("<Escape>", on_close_test_win)

    # 底部操作栏
    bottom_frame = ttk.Frame(test_win, padding=(10, 6, 10, 8))
    bottom_frame.pack(fill=tk.X)

    btn_close = ttk.Button(bottom_frame, text="关闭窗口 (Esc)", command=on_close_test_win)
    btn_close.pack(side=tk.RIGHT, padx=4)

    btn_view_cols = ttk.Button(bottom_frame, text="📊 查看全部字段 (cols)", command=lambda: nb.select(tab_cols))
    btn_view_cols.pack(side=tk.LEFT, padx=4)

    btn_apply = ttk.Button(bottom_frame, text="📥 应用至策略并关闭", command=lambda: [sync_to_parent(), on_close_test_win()])
    btn_apply.pack(side=tk.RIGHT, padx=4)

    # 首次载入数据
    refresh_data_and_test()

def open_rearrange_policy_dialog(parent_win=None):
    """打开重排策略与过滤规则编辑配置弹窗 (独立无模态窗口，支持窗口位置记忆与测试功能)"""
    global WINDOW_GEOMETRIES, _rearrange_policy_dialog_win
    if _rearrange_policy_dialog_win and hasattr(_rearrange_policy_dialog_win, "winfo_exists") and _rearrange_policy_dialog_win.winfo_exists():
        try:
            _rearrange_policy_dialog_win.deiconify()
            _rearrange_policy_dialog_win.lift()
            _rearrange_policy_dialog_win.focus_force()
            return _rearrange_policy_dialog_win
        except Exception:
            pass

    policy = load_rearrange_policy()
    
    win = tk.Toplevel(root)
    _rearrange_policy_dialog_win = win
    win.title("⚙️ 重排策略与过滤规则配置")
    
    # [🚀 修复] 窗口位置恢复与持久化支持 (默认高度提升为 540，防止遮挡底部按钮)
    saved_geo = WINDOW_GEOMETRIES.get("rearrange_policy_dialog")
    target_w, target_h = 620, 540
    if saved_geo:
        try:
            # 检查持久化的高度，若历史高度过小 (<480)，自动提升到 540
            parts = saved_geo.split("+")
            w_h = parts[0].split("x")
            cur_w = max(int(w_h[0]), 560)
            cur_h = max(int(w_h[1]), 520)
            pos_x = int(parts[1]) if len(parts) > 1 else 100
            pos_y = int(parts[2]) if len(parts) > 2 else 100
            win.geometry(f"{cur_w}x{cur_h}+{pos_x}+{pos_y}")
        except Exception:
            win.geometry(f"{target_w}x{target_h}")
    else:
        win.geometry(f"{target_w}x{target_h}")
        try:
            win.update_idletasks()
            pw = root
            x = pw.winfo_x() + (pw.winfo_width() - target_w) // 2
            y = pw.winfo_y() + (pw.winfo_height() - target_h) // 2
            win.geometry(f"+{max(0, x)}+{max(0, y)}")
        except Exception:
            pass

    # [🚀 彻底修复] 支持自由拉伸调整大小，并设置最小安全尺寸，绝不截断底部按钮
    win.resizable(True, True)
    win.minsize(560, 480)
    # [彻底独立无模态] 不调用 transient，不设置 grab_set，避免锁定主界面与监控小窗口，用户可并行操作

    def on_close_policy_dialog(event=None):
        global _rearrange_policy_dialog_win
        try:
            WINDOW_GEOMETRIES["rearrange_policy_dialog"] = win.geometry()
            schedule_save_positions()
        except Exception:
            pass
        _rearrange_policy_dialog_win = None
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", on_close_policy_dialog)
    win.bind("<Escape>", on_close_policy_dialog)
    win.bind("<Key-Escape>", on_close_policy_dialog)

    # 先预留底部操作区，避免内容区耗尽 pack 的剩余空间。
    btn_frame = ttk.Frame(win, padding=(12, 6, 12, 10))
    btn_frame.pack(side=tk.BOTTOM, fill=tk.X)

    main_frame = ttk.Frame(win, padding=12)
    main_frame.pack(fill=tk.BOTH, expand=True)

    # 1. 过滤策略
    lbl_group = ttk.LabelFrame(main_frame, text="🎯 策略过滤规则 (分流至右下角高亮)", padding=8)
    lbl_group.pack(fill=tk.X, pady=(0, 10))

    var_enabled = tk.BooleanVar(value=policy.get("filter_enabled", True))
    chk_enable = ttk.Checkbutton(lbl_group, text="启用重排过滤策略 (命中条件的窗口在右下角排列)", variable=var_enabled)
    chk_enable.pack(anchor="w", pady=(0, 2))

    frame_popup = ttk.Frame(lbl_group)
    frame_popup.pack(fill=tk.X, pady=(0, 5))
    var_auto_popup = tk.BooleanVar(value=policy.get("auto_popup_enabled", True))
    chk_auto_popup = ttk.Checkbutton(frame_popup, text="🔔 盘中命中时自动弹出新监控小窗口 (限额可在 Luck 右键设置，收盘归档)", variable=var_auto_popup)
    chk_auto_popup.pack(side=tk.LEFT)

    def on_click_test_popup():
        # 同步界面当前的配置与表达式并记录到历史 20 个中
        curr_e = var_expr.get().strip() or "close > high4"
        policy["filter_expr"] = curr_e
        policy["filter_enabled"] = var_enabled.get()
        policy["auto_popup_enabled"] = var_auto_popup.get()
        hist = record_filter_expr_history(curr_e)
        policy["expr_history"] = hist
        save_rearrange_policy(policy)
        refresh_preset_combo()
        # [🚀 极限性能引擎] 传入触发按钮，自动启用后台 Worker 线程异步扫描，主线程 0 假死
        test_realtime_popup_scan(win, trigger_btn=btn_test_popup, is_async=True)

    btn_test_popup = ttk.Button(frame_popup, text="▶ 测试弹出/报警", width=14, command=on_click_test_popup)
    btn_test_popup.pack(side=tk.LEFT, padx=(8, 0))

    btn_bl_mgr = ttk.Button(frame_popup, text="📋 黑名单管理", width=12, command=lambda: open_blacklist_manager_dialog(win))
    btn_bl_mgr.pack(side=tk.LEFT, padx=(6, 0))

    frame_expr = ttk.Frame(lbl_group)
    frame_expr.pack(fill=tk.X, pady=3)
    ttk.Label(frame_expr, text="过滤表达式:").pack(side=tk.LEFT)

    var_expr = tk.StringVar(value=policy.get("filter_expr", "close > high4"))
    entry_expr = ttk.Entry(frame_expr, textvariable=var_expr, width=28)
    entry_expr.pack(side=tk.LEFT, padx=(6, 4), fill=tk.X, expand=True)
    entry_expr.bind("<Escape>", on_close_policy_dialog)

    # [🚀 增强] 过滤右侧添加测试功能与可用字段数据查看简化版弹窗
    btn_test = ttk.Button(frame_expr, text="🧪 测试/详情", width=11,
                          command=lambda: open_rearrange_test_dialog(win, var_expr))
    btn_test.pack(side=tk.LEFT, padx=(2, 0))

    # 常用预设与历史规则下拉 (持久化最近 20 个不同表达式)
    def refresh_preset_combo():
        history = get_filter_expr_history()
        combo_preset["values"] = history

    def on_select_preset(event=None):
        val = combo_preset.get()
        if val:
            var_expr.set(val)

    combo_preset = ttk.Combobox(lbl_group, values=get_filter_expr_history(), state="readonly", width=36)
    combo_preset.set("📜 常用规则与历史表达式 (最近20个) ▾")
    combo_preset.bind("<<ComboboxSelected>>", on_select_preset)
    combo_preset.pack(anchor="w", pady=3)

    ttk.Label(lbl_group, text="💡 提示: 支持 close, high4, 涨幅(percent), 价格, 量(vol), dff 等字段与 >,<,==,and,or",
              foreground="#666666", font=("Microsoft YaHei", 8)).pack(anchor="w", pady=(2, 0))

    # 2. 排序规则
    sort_group = ttk.LabelFrame(main_frame, text="📊 窗口排序规则", padding=8)
    sort_group.pack(fill=tk.X, pady=(0, 10))

    frame_sort = ttk.Frame(sort_group)
    frame_sort.pack(fill=tk.X, pady=3)

    ttk.Label(frame_sort, text="排序字段:").pack(side=tk.LEFT)
    sort_map = {
        "按创建时间": "create_time",
        "按涨幅排序": "percent",
        "按现价排序": "price",
        "按成交量排序": "vol",
        "按股票代码": "code"
    }
    sort_rev_map = {v: k for k, v in sort_map.items()}
    current_sort_name = sort_rev_map.get(policy.get("sort_by", "create_time"), "按创建时间")
    
    var_sort = tk.StringVar(value=current_sort_name)
    combo_sort = ttk.Combobox(frame_sort, values=list(sort_map.keys()), textvariable=var_sort, state="readonly", width=14)
    combo_sort.pack(side=tk.LEFT, padx=6)

    var_reverse = tk.BooleanVar(value=policy.get("sort_reverse", True))
    chk_rev = ttk.Checkbutton(frame_sort, text="倒序/从大到小", variable=var_reverse)
    chk_rev.pack(side=tk.LEFT, padx=10)

    # 3. 排列布局
    layout_group = ttk.LabelFrame(main_frame, text="📐 排列模式与对齐", padding=8)
    layout_group.pack(fill=tk.X, pady=(0, 10))

    frame_layout = ttk.Frame(layout_group)
    frame_layout.pack(fill=tk.X, pady=3)

    var_layout = tk.StringVar(value=policy.get("layout", "horizontal"))
    ttk.Radiobutton(frame_layout, text="↔ 横向并排 (满宽自动换行)", variable=var_layout, value="horizontal").pack(side=tk.LEFT, padx=(0, 15))
    ttk.Radiobutton(frame_layout, text="↕ 纵向并排 (满高自动换列)", variable=var_layout, value="vertical").pack(side=tk.LEFT)

    # 多显示器均匀分布控制 (完美解决远程 RDP 缩回单屏问题)
    init_monitors()
    cur_m_count = len(MONITORS) if MONITORS else 1
    var_multi_screen = tk.BooleanVar(value=policy.get("multi_screen_mode", "balanced") == "balanced")
    chk_multi_screen = ttk.Checkbutton(
        layout_group,
        text=f"🖥️ 自动识别多显示器并均匀分布 (当前识别到 {cur_m_count} 屏，解决RDP单屏问题)",
        variable=var_multi_screen
    )
    chk_multi_screen.pack(anchor="w", pady=(4, 0))

    # 4. 底部按钮

    def apply_and_save():
        curr_expr = var_expr.get().strip() or "close > high4"
        # 自动持久化当前过滤表达式 (最多保留最近 20 个不同表达式)
        updated_history = record_filter_expr_history(curr_expr)

        new_policy = {
            "filter_expr": curr_expr,
            "filter_enabled": var_enabled.get(),
            "sort_by": sort_map.get(var_sort.get(), "create_time"),
            "sort_reverse": var_reverse.get(),
            "align": "left",
            "layout": var_layout.get(),
            "action_alter": "bottom_right_red",
            "auto_popup_enabled": var_auto_popup.get(),
            "auto_popup_limit": policy.get("auto_popup_limit", 10),
            "multi_screen_mode": "balanced" if var_multi_screen.get() else "current",
            "expr_history": updated_history
        }
        save_rearrange_policy(new_policy)
        refresh_preset_combo()
        combo_preset.set("📜 常用规则与历史表达式 (最近20个) ▾")
        try:
            WINDOW_GEOMETRIES["rearrange_policy_dialog"] = win.geometry()
            schedule_save_positions()
        except Exception:
            pass
        try:
            rearrange_monitors_per_screen()
            toast_message(root, "✅ 策略已保存并完成重新排列！")
        except Exception as e:
            logger.error(f"重排执行异常: {e}")
        # [🚀 用户需求] 保存并立即重排后保持配置窗口打开，不自动关闭，方便连续调试与观察
        # on_close_policy_dialog()

    def reset_default():
        save_rearrange_policy(DEFAULT_REARRANGE_POLICY)
        var_expr.set(DEFAULT_REARRANGE_POLICY["filter_expr"])
        var_enabled.set(DEFAULT_REARRANGE_POLICY["filter_enabled"])
        var_auto_popup.set(DEFAULT_REARRANGE_POLICY.get("auto_popup_enabled", True))
        var_multi_screen.set(DEFAULT_REARRANGE_POLICY.get("multi_screen_mode", "balanced") == "balanced")
        var_sort.set("按创建时间")
        var_reverse.set(True)
        var_layout.set(DEFAULT_REARRANGE_POLICY["layout"])
        refresh_preset_combo()
        combo_preset.set("📜 常用规则与历史表达式 (最近20个) ▾")
        toast_message(win, "已恢复默认重排策略！")

    btn_save = ttk.Button(btn_frame, text="💾 保存并立即重排", command=apply_and_save)
    btn_save.pack(side=tk.RIGHT, padx=4)

    btn_reset = ttk.Button(btn_frame, text="🔄 恢复默认", command=reset_default)
    btn_reset.pack(side=tk.RIGHT, padx=4)

    btn_cancel = ttk.Button(btn_frame, text="关闭", command=on_close_policy_dialog)
    btn_cancel.pack(side=tk.LEFT, padx=4)

def show_rearrange_context_menu(event):
    """右键点击【重排】按钮弹出策略管理菜单"""
    init_monitors()
    policy = load_rearrange_policy()
    menu = tk.Menu(root, tearoff=0)
    menu.add_command(label="⚙️ 编辑重排过滤策略 (自定义)...", command=lambda: open_rearrange_policy_dialog(root))
    m_count_str = f" [已识别 {len(MONITORS)} 屏均匀分布]" if len(MONITORS) > 1 else ""
    menu.add_command(label=f"🚀 立即执行重排 (Alt+F / F6){m_count_str}", command=lambda: rearrange_monitors_per_screen())
    menu.add_command(label="🔔 测试实时弹出与报警 (模拟扫描)", command=lambda: test_realtime_popup_scan(root))
    menu.add_separator()

    # 快捷切换过滤开关
    curr_enabled = policy.get("filter_enabled", True)
    curr_expr = policy.get("filter_expr", "close > high4")
    toggle_label = f"🎯 过滤分流: {'[✔ 开启]' if curr_enabled else '[ 禁用]'} ({curr_expr})"
    def toggle_filter():
        policy["filter_enabled"] = not curr_enabled
        save_rearrange_policy(policy)
        rearrange_monitors_per_screen()
        toast_message(root, f"重排分流策略已{'开启' if policy['filter_enabled'] else '禁用'}")

    menu.add_command(label=toggle_label, command=toggle_filter)

    # 快捷切换排序方式
    curr_sort = policy.get("sort_by", "create_time")
    sort_sub = tk.Menu(menu, tearoff=0)
    for title, s_key in [("按创建时间", "create_time"), ("按涨幅高低", "percent"), ("按现价高低", "price"), ("按股票代码", "code")]:
        prefix = "✔ " if curr_sort == s_key else "   "
        def make_sort_cmd(k):
            return lambda: [policy.update({"sort_by": k}), save_rearrange_policy(policy), rearrange_monitors_per_screen()]
        sort_sub.add_command(label=f"{prefix}{title}", command=make_sort_cmd(s_key))
    menu.add_cascade(label="📊 排序方式切换", menu=sort_sub)

    # 快捷切换布局方向
    curr_layout = policy.get("layout", "horizontal")
    layout_sub = tk.Menu(menu, tearoff=0)
    for l_title, l_key in [("↔ 横向并排优先", "horizontal"), ("↕ 纵向并排优先", "vertical")]:
        prefix = "✔ " if curr_layout == l_key else "   "
        def make_layout_cmd(k):
            return lambda: [policy.update({"layout": k}), save_rearrange_policy(policy), rearrange_monitors_per_screen()]
        layout_sub.add_command(label=f"{prefix}{l_title}", command=make_layout_cmd(l_key))
    menu.add_cascade(label="📐 排列方向切换", menu=layout_sub)

    try:
        menu.tk_popup(event.x_root, event.y_root)
    finally:
        menu.grab_release()

def rearrange_monitors_per_screen(align=None, sort_by=None, layout=None):
    """
    多屏幕窗口重排（支持自定义策略、动态过滤分流、多屏幕自动识别与均匀分布）

    - 自动实时重新枚举显示器（完美自适应远程 RDP 缩回单屏与本地 3 屏切换）
    - 多屏幕均匀分布模式 (balanced)：将窗口均匀平分到所有检测到的可用屏幕上
    - 无 _alter_tdx：左上角排列（使用对应屏幕的工作区）
    - 有 _alter_tdx：右下角反向排列（使用对应屏幕的工作区，避开任务栏）
    """
    # 1. 每次重排前实时检测显示器（确保从远程 RDP 切回多屏时立即识别出所有屏幕）
    init_monitors()
    num_screens = len(MONITORS) if MONITORS else 1

    # 加载持久化策略
    policy = load_rearrange_policy()
    if align is None:
        align = policy.get("align", "left")
    if sort_by is None:
        sort_by = policy.get("sort_by", "create_time")
    if layout is None:
        layout = policy.get("layout", "horizontal")
    filter_enabled = policy.get("filter_enabled", True)
    filter_expr = policy.get("filter_expr", "close > high4")
    sort_reverse = policy.get("sort_reverse", True)
    multi_screen_mode = policy.get("multi_screen_mode", "balanced")

    # 取有效监控窗口
    windows = [
        info for info in monitor_windows.values()
        if "toplevel" in info and hasattr(info["toplevel"], "winfo_exists") and info["toplevel"].winfo_exists()
    ]
    if not windows:
        return

    # [🚀 增强] 依据自定义策略过滤规则评估所有窗口并动态标记 _alter_tdx (批量上下文极速快照加速)
    global GLOBAL_TOP_ALL, filterclose, filterhigh4
    eval_ctx = get_bulk_eval_context()
    for info in windows:
        win = info["toplevel"]
        is_auto_popup = getattr(win, "_auto_popup", False)

        # 先清除旧标记，确保策略实时响应
        if hasattr(win, "_alter_tdx"):
            delattr(win, "_alter_tdx")

        stock_code = ""
        if "stock_info" in info and info["stock_info"]:
            stock_code = str(info["stock_info"][0]).zfill(6)

        # [🚀 核心修复] 使用批量快照加速获取完整指标（含 nclose, ma5d, lastp1d 等，耗时 < 0.01ms）
        row_dict = get_stock_eval_dict(stock_code, context=eval_ctx) if stock_code else {}

        # 补充来自 stock_info 的基础字段作为兜底
        if "stock_info" in info and len(info["stock_info"]) >= 5:
            si = info["stock_info"]
            row_dict.setdefault("code", stock_code)
            row_dict.setdefault("name", si[1] if len(si) > 1 else "")
            pct_val = si[4] if len(si) > 4 else 0.0
            try: pct_val = float(pct_val)
            except Exception: pct_val = 0.0
            row_dict.setdefault("percent", pct_val)
            row_dict.setdefault("涨幅", pct_val)
            pr_val = si[5] if len(si) > 5 else 0.0
            try: pr_val = float(pr_val)
            except Exception: pr_val = 0.0
            row_dict.setdefault("price", pr_val)
            row_dict.setdefault("close", pr_val)
            v_val = si[6] if len(si) > 6 else 0.0
            try: v_val = float(v_val)
            except Exception: v_val = 0.0
            row_dict.setdefault("vol", v_val)

        is_hit = False
        if filter_enabled and filter_expr:
            # 兜底支持 filterclose > filterhigh4
            if filter_expr == "close > high4" and "high4" not in row_dict:
                c_v = row_dict.get(filterclose, row_dict.get("close", 0))
                h_v = row_dict.get(filterhigh4, 0)
                try:
                    if float(c_v) > float(h_v) and float(h_v) > 0:
                        is_hit = True
                except Exception:
                    pass
            elif eval_rearrange_condition(filter_expr, row_dict):
                is_hit = True

        # [🚀 核心修复] 若命中策略，或者该窗口本身是当天自动弹出的报警窗口，均归入右下角报警分流组
        if is_hit or is_auto_popup:
            win._alter_tdx = True

    # 分组
    group_alter = []
    group_normal = []
    for info in windows:
        win = info["toplevel"]
        if hasattr(win, "_alter_tdx"):
            group_alter.append(info)
        else:
            group_normal.append(info)

    # 自定义多维排序
    if sort_by == "percent":
        def key_func(w):
            try: return float(w["stock_info"][4])
            except Exception: return -999.0
    elif sort_by == "price":
        def key_func(w):
            try: return float(w["stock_info"][5])
            except Exception: return -999.0
    elif sort_by == "vol":
        def key_func(w):
            try: return float(w["stock_info"][6])
            except Exception: return -999.0
    elif sort_by == "code":
        def key_func(w):
            return str(w["stock_info"][0]) if w.get("stock_info") else ""
        sort_reverse = not sort_reverse
    else:  # create_time
        def key_func(w):
            return str(w["stock_info"][-1]) if w.get("stock_info") else ""

    group_normal.sort(key=key_func, reverse=sort_reverse)
    group_alter.sort(key=key_func, reverse=sort_reverse)

    # 2. 分配窗口到各个屏幕
    screen_groups = {i: [] for i in range(num_screens)}

    # 判定是否启用多屏幕均匀分布 (解决远程 RDP 缩回单屏后全部堆在一个屏幕的问题)
    use_balanced = (multi_screen_mode == "balanced")
    if not use_balanced and num_screens > 1:
        # 若所有窗口均落在同一个屏幕内（典型 RDP 现象），自动自愈为均匀分布
        occupied = set()
        for win_info in windows:
            try:
                wx, wy = win_info["toplevel"].winfo_x(), win_info["toplevel"].winfo_y()
                for s_i, m in enumerate(MONITORS):
                    l, t, r, b = _get_monitor_rect(m)
                    if l <= wx < r and t <= wy < b:
                        occupied.add(s_i)
                        break
            except Exception:
                pass
        if len(occupied) <= 1:
            use_balanced = True
            logger.info("🖥️ [RDP_HEAL] 检测到窗口全部堆积在单屏，已自动自愈为多屏幕均匀分布！")

    if use_balanced and num_screens > 1:
        # 多屏幕均匀切片分配 (Chunk Slicing)
        # 1. 常规窗口均匀平分到各个屏幕
        total_normal = len(group_normal)
        if total_normal > 0:
            base = total_normal // num_screens
            rem = total_normal % num_screens
            cur = 0
            for s_i in range(num_screens):
                count = base + (1 if s_i < rem else 0)
                screen_groups[s_i].extend(group_normal[cur : cur + count])
                cur += count

        # 2. 策略报警窗口均匀平分到各个屏幕
        total_alter = len(group_alter)
        if total_alter > 0:
            base = total_alter // num_screens
            rem = total_alter % num_screens
            cur = 0
            for s_i in range(num_screens):
                count = base + (1 if s_i < rem else 0)
                screen_groups[s_i].extend(group_alter[cur : cur + count])
                cur += count
    else:
        # 按窗口当前物理坐标归属分配
        for win_info in group_normal + group_alter:
            win = win_info["toplevel"]
            try:
                win.update_idletasks()
                x, y = win.winfo_x(), win.winfo_y()

                assigned = False
                for idx, m in enumerate(MONITORS):
                    l, t, r, b = _get_monitor_rect(m)
                    if l <= x < r and t <= y < b:
                        screen_groups[idx].append(win_info)
                        assigned = True
                        break
                if not assigned:
                    screen_groups[0].append(win_info)

            except Exception as e:
                logger.info(f"⚠ 获取窗口位置失败: {e}")

    # 3. 遍历每个屏幕执行排列
    for idx, group in screen_groups.items():
        if not group:
            continue

        # ✅ 关键修复：统一通过 helper 取工作区
        work_l, work_t, work_r, work_b = _get_work_rect(MONITORS[idx])

        margin_x, margin_y = 10, 5

        normal_group = [
            w for w in group
            if not hasattr(w["toplevel"], "_alter_tdx")
        ]
        alter_group = [
            w for w in group
            if hasattr(w["toplevel"], "_alter_tdx")
        ]

        # ======================
        # 左上角排列（normal）
        # ======================
        if layout == "vertical":
            # 纵向并排：自上而下，满高自动换列
            current_x = work_l + margin_x
            current_y = work_t + margin_y
            max_col_width = 0

            for win_info in normal_group:
                win = win_info["toplevel"]
                try:
                    win.update_idletasks()
                    w, h = win.winfo_width(), win.winfo_height()
                    if w < 100 or h < 100:
                        w, h = 300, 160

                    # 满高换列：如果超出工作区底部高度，则换到下一列
                    if current_y + h + margin_y > work_b:
                        current_x += max_col_width + margin_x
                        current_y = work_t + margin_y
                        max_col_width = 0

                    win.geometry(f"{w}x{h}+{current_x}+{current_y}")
                    win.configure(bg="SystemButtonFace")

                    current_y += h + margin_y
                    max_col_width = max(max_col_width, w)

                except Exception as e:
                    logger.info(f"⚠ 窗口排列失败: {e}")
        else:
            # 横向并排：自左向右，满宽自动换行
            current_x = work_l + margin_x
            current_y = work_t + margin_y
            max_row_height = 0

            for win_info in normal_group:
                win = win_info["toplevel"]
                try:
                    win.update_idletasks()
                    w, h = win.winfo_width(), win.winfo_height()
                    if w < 100 or h < 100:
                        w, h = 300, 160

                    if current_x + w + margin_x > work_r:
                        current_x = work_l + margin_x
                        current_y += max_row_height + margin_y
                        max_row_height = 0

                    win.geometry(f"{w}x{h}+{current_x}+{current_y}")
                    win.configure(bg="SystemButtonFace")

                    current_x += w + margin_x
                    max_row_height = max(max_row_height, h)

                except Exception as e:
                    logger.info(f"⚠ 窗口排列失败: {e}")

        # 右下角排列（alter_group）
        taskbar_height_bottom = get_bottom_taskbar_height()
        current_x = work_r - margin_x
        current_y = work_b - margin_y - taskbar_height_bottom  # 自动上移避开底部任务栏

        if layout == "vertical":
            # 纵向并排：从右下角自下向上排列，超出顶部则向左换列
            max_col_width = 0
            for win_info in alter_group:
                win = win_info["toplevel"]
                try:
                    win.update_idletasks()
                    w, h = win.winfo_width(), win.winfo_height()
                    if w < 100 or h < 100:
                        w, h = 300, 160

                    if current_y - h < work_t:
                        current_x -= max_col_width + margin_x
                        current_y = work_b - margin_y - taskbar_height_bottom
                        max_col_width = 0

                    if current_x - w < work_l:
                        break

                    win.geometry(f"{w}x{h}+{current_x - w}+{current_y - h}")
                    win.configure(bg="red")
                    win._alter_tdx = True

                    current_y -= h + margin_y
                    max_col_width = max(max_col_width, w)

                except Exception as e:
                    logger.info(f"⚠ 窗口排列失败: {e}")
        else:
            # 横向并排：从右下角自右向左排列，超出左边界则向上换行
            max_row_height = 0
            for win_info in alter_group:
                win = win_info["toplevel"]
                try:
                    win.update_idletasks()
                    w, h = win.winfo_width(), win.winfo_height()
                    if w < 100 or h < 100:
                        w, h = 300, 160

                    if current_x - w - margin_x < work_l:
                        current_x = work_r - margin_x
                        current_y -= max_row_height + margin_y
                        max_row_height = 0

                    if current_y - h < work_t:
                        break

                    win.geometry(f"{w}x{h}+{current_x - w}+{current_y - h}")
                    win.configure(bg="red")
                    win._alter_tdx = True

                    current_x -= w + margin_x
                    max_row_height = max(max_row_height, h)

                except Exception as e:
                    logger.info(f"⚠ 窗口排列失败: {e}")

    # 4. 持久化多屏幕排列后的所有窗口几何位置
    try:
        schedule_save_positions()
    except Exception:
        pass

    try:
        dist_info = f"已均匀分布到 {num_screens} 个显示器" if (use_balanced and num_screens > 1) else f"当前使用 {num_screens} 个显示器"
        toast_message(root, f"✅ 重排完成！{dist_info}，共重排 {len(windows)} 个窗口")
    except Exception:
        pass


def rearrange_monitors_per_screen_no_bar(align="left", sort_by="create_time", layout="horizontal"):
    """
    多屏幕窗口重排（自动换列/换行 + 左右对齐 + 屏幕内排序）
    
    有 _alter_tdx 的窗口从右下角开始反向排列，背景红色
    无 _alter_tdx 的窗口从左上角开始排列，背景默认
    """
    if not MONITORS:
        init_monitors()

    # 取监控窗口列表
    windows = [info for info in monitor_windows.values() if "toplevel" in info]

    # 自动根据最新的全局数据刷新所有窗口的 _alter_tdx 属性，避免由于窗口刚新建未打上标记导致重排失效
    global GLOBAL_TOP_ALL, filterclose, filterhigh4
    if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty:
        for info in windows:
            win = info["toplevel"]
            if "stock_info" in info and info["stock_info"]:
                stock_code = info["stock_info"][0].zfill(6)
                if stock_code in GLOBAL_TOP_ALL.index:
                    row = GLOBAL_TOP_ALL.loc[stock_code]
                    close_val = row.get(filterclose)
                    high4_val = row.get(filterhigh4)
                    if close_val is not None and high4_val is not None:
                        try:
                            if float(close_val) > float(high4_val):
                                win._alter_tdx = True
                        except Exception:
                            pass

    # 分组：有 _alter_tdx / 无 _alter_tdx
    group_alter = []
    group_normal = []
    for info in windows:
        win = info["toplevel"]
        if hasattr(win, "_alter_tdx"):
            group_alter.append(info)
        else:
            group_normal.append(info)

    # 排序
    key_func = lambda w: w["stock_info"][-1] if sort_by == "create_time" else w.get("title", "")
    group_alter.sort(key=key_func, reverse=True)
    group_normal.sort(key=key_func, reverse=True)

    # 屏幕分组
    screen_groups = {i: [] for i in range(len(MONITORS))}
    for win_info in group_normal + group_alter:  # 先正常窗口再 alter
        win = win_info["toplevel"]
        try:
            x, y = win.winfo_x(), win.winfo_y()
            assigned = False
            for idx, (l, t, r, b) in enumerate(MONITORS):
                if l <= x < r and t <= y < b:
                    screen_groups[idx].append(win_info)
                    assigned = True
                    break
            if not assigned:
                screen_groups[0].append(win_info)
        except Exception as e:
            logger.info(f"⚠ 获取窗口位置失败: {e}")

    # 遍历屏幕
    for idx, group in screen_groups.items():
        if not group:
            continue

        l, t, r, b = _get_work_rect(MONITORS[idx])
        screen_width = r - l
        screen_height = b - t
        margin_x, margin_y = 10, 5

        # 分开有 _alter_tdx 和无 _alter_tdx
        normal_group = [w for w in group if not hasattr(w["toplevel"], "_alter_tdx")]
        alter_group = [w for w in group if hasattr(w["toplevel"], "_alter_tdx")]

        # 左上角排列 normal_group
        current_x = l + margin_x
        current_y = t + margin_y
        max_row_height = 0
        for win_info in normal_group:
            win = win_info["toplevel"]
            try:
                win.update_idletasks()
                w, h = win.winfo_width(), win.winfo_height()
                if w < 100 or h < 100:
                    w, h = 300, 160
                # 换行逻辑
                if layout == "horizontal" and current_x + w + margin_x > r:
                    current_x = l + margin_x
                    current_y += max_row_height + margin_y
                    max_row_height = 0
                win.geometry(f"{w}x{h}+{current_x}+{current_y}")
                win.configure(bg="SystemButtonFace")  # 默认背景
                current_x += w + margin_x
                max_row_height = max(max_row_height, h)
            except Exception as e:
                logger.info(f"⚠ 窗口排列失败: {e}")

        
        # 右下角排列 alter_group 横向优先
        current_x = r - margin_x
        current_y = b - margin_y
        max_row_height = 0

        for win_info in alter_group:
            win = win_info["toplevel"]
            try:
                win.update_idletasks()
                w, h = win.winfo_width(), win.winfo_height()
                if w < 100 or h < 100:
                    w, h = 300, 160

                # 横向优先排列：右向左
                if current_x - w - margin_x < l:
                    # 换行向上
                    current_x = r - margin_x
                    current_y -= max_row_height + margin_y
                    max_row_height = 0

                win.geometry(f"{w}x{h}+{current_x - w}+{current_y - h}")
                win.configure(bg="red")  # alter 窗口背景红色
                if not hasattr(win, "_alter_tdx"):
                    win._alter_tdx = True

                # 更新位置
                current_x -= w + margin_x
                max_row_height = max(max_row_height, h)

            except Exception as e:
                logger.info(f"⚠ 窗口排列失败: {e}")

def rearrange_monitors_per_screen_noaltertdx(align="left", sort_by="create_time", layout="horizontal"):
    """
    多屏幕窗口重排（自动换列/换行 + 左右对齐 + 屏幕内排序）
    
    align: "left" 或 "right" 控制对齐方向
    sort_by: "id" 或 "title" 窗口排序依据
    layout: "vertical" -> 竖排 (上下叠加，满高换列)
            "horizontal" -> 横排 (左右并排，满宽换行)
    """
    if not MONITORS:
        init_monitors()

    # 取监控窗口列表
    windows = [info for info in monitor_windows.values() if "toplevel" in info]


    # ----------- 新增支持 createtime 排序 ----------
    if sort_by == "create_time":
        windows.sort(key=lambda w: w["stock_info"][-1], reverse=True)
    elif sort_by == "title":
        windows.sort(key=lambda w: w.get("title", ""))
    else:
        # 默认按 id 排序
        windows.sort(key=lambda w: w.get("id", 0))

    # 按屏幕分组
    screen_groups = {i: [] for i in range(len(MONITORS))}
    for win_info in windows:
        win = win_info["toplevel"]
        try:
            x, y = win.winfo_x(), win.winfo_y()
            assigned = False
            for idx, (l, t, r, b) in enumerate(MONITORS):
                if l <= x < r and t <= y < b:
                    screen_groups[idx].append(win_info)
                    assigned = True
                    break
            if not assigned:
                screen_groups[0].append(win_info)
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

        l, t, r, b = _get_work_rect(MONITORS[idx])
        screen_width = r - l
        screen_height = b - t



        margin_x = 10   # 距离边缘 30px
        margin_y = 5    # 距离顶部 5px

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
            win = win_info["toplevel"]
            try:
                win.update_idletasks()
                w = win.winfo_width()
                h = win.winfo_height()
                if w < 100 or h < 100:
                    w, h = 300, 160
                win_state = win_var.get()
                if layout == "vertical" or  win_state:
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

                        max_row_height = 0


                    win.geometry(f"{w}x{h}+{current_x}+{current_y}")

                    if align == "left":
                        current_x += w + margin_x
                    else:
                        current_x -= w + margin_x

                    max_row_height = max(max_row_height, h)

            except Exception as e:
                logger.info(f"⚠ 窗口排列失败: {e}")


def rearrange_monitors_per_screen_vertical(align="left", sort_by="id"):
    """
    多屏幕窗口重排（自动换列 + 左右对齐 + 屏幕内排序）
    
    align: "left" 或 "right" 控制对齐方向
    sort_by: "id" 或 "title" 窗口排序依据
    """
    if not MONITORS:
        init_monitors()

    #转换stock_info to dict for info.get("id", 0)
    def stock_info_to_dict(stock_info):
        stock_code, stock_name, *rest = stock_info
        return {
            "id": stock_code,
            "name": stock_name,
            "data": rest
        }

    # 取监控窗口列表
    windows = [info for info in monitor_windows.values() if "toplevel" in info]

    # 按屏幕分组
    screen_groups = {i: [] for i in range(len(MONITORS))}
    for win_info in windows:
        win = win_info["toplevel"]
        try:
            x, y = win.winfo_x(), win.winfo_y()
            assigned = False
            for idx, (l, t, r, b) in enumerate(MONITORS):
                if l <= x < r and t <= y < b:
                    screen_groups[idx].append(win_info)
                    assigned = True
                    break
            if not assigned:
                screen_groups[0].append(win_info)
        except Exception as e:
            logger.info(f"⚠ 获取窗口位置失败: {e}")

    # 每个屏幕内排序并排列
    for idx, group in screen_groups.items():
        if not group:
            continue

        # 排序
        if sort_by == "id":
            # group.sort(key=lambda info: info.get("id", 0))
            group.sort(key=lambda info:  info['stock_info'][0]) 
        elif sort_by == "title":
            # group.sort(key=lambda info: info.get("title", ""))
            group.sort(key=lambda info:  info['stock_info'][1]) 
        else:
            pass  # 保持原顺序

        l, t, r, b = _get_work_rect(MONITORS[idx])
        screen_height = b - t

        margin_y = 5
        col_margin_x = 30  # 列间隔

        if align == "left":
            current_x = l + 50
        elif align == "right":
            current_x = r - 50
        else:
            raise ValueError("align 参数必须是 'left' 或 'right'")

        current_y = t + 50
        max_col_width = 0

        for win_info in group:
            win = win_info["toplevel"]
            try:
                win.update_idletasks()
                w = win.winfo_width()
                h = win.winfo_height()
                if w < 100 or h < 100:
                    w, h = 300, 160

                if align == "right" and max_col_width == 0:
                    current_x -= w

                # 超出屏幕高度 -> 换列
                if current_y + h + margin_y > b:
                    if align == "left":
                        current_x += max_col_width + col_margin_x
                    else:
                        current_x -= max_col_width + col_margin_x
                    current_y = t + 50
                    max_col_width = 0
                    if align == "right":
                        current_x -= w

                win.geometry(f"{w}x{h}+{current_x}+{current_y}")
                current_y += h + margin_y
                max_col_width = max(max_col_width, w)

            except Exception as e:
                logger.info(f"⚠ 窗口排列失败: {e}")


#  窗口重排,出现一列一直排问题
# def rearrange_monitors_per_screen():
#     """基于窗口所在屏幕，重新垂直排列 monitor_windows 里的所有窗口"""
#     if not MONITORS:
#         init_monitors()

#     # 取监控窗口列表
#     windows = [info["toplevel"] for info in monitor_windows.values() if "toplevel" in info]

#     # 按屏幕分组
#     screen_groups = {i: [] for i in range(len(MONITORS))}
#     for win in windows:
#         try:
#             x, y = win.winfo_x(), win.winfo_y()
#             for idx, (l, t, r, b) in enumerate(MONITORS):
#                 if l <= x < r and t <= y < b:
#                     screen_groups[idx].append(win)
#                     break
#         except Exception as e:
#             logger.info(f"⚠ 获取窗口位置失败: {e}")

#     # 每个屏幕内重新排列
#     for idx, group in screen_groups.items():
#         if not group:
#             continue
#         l, t, r, b = _get_work_rect(MONITORS[idx])
#         current_x = l + 50  # 左上角偏移 50
#         current_y = t + 50  # 左上角偏移 50
#         margin_x = 5
#         for win in group:
#             try:
#                 w = win.winfo_width()
#                 h = win.winfo_height()
#                 win.geometry(f"{w}x{h}+{current_x}+{current_y}")
#                 current_y += h + margin_x  # 窗口间隔
#             except Exception as e:
#                 logger.info(f"⚠ 窗口排列失败: {e}")

MAX_KEEP = 60  # 每个前缀保留最近 60 个交易日文件（支持按日回溯）

def archive_file(src_file, prefix):
    """
    通用备份函数
    src_file: 需要备份的文件路径，如 "alerts.json"
    prefix  : 文件名前缀，如 "alerts", "monitor_list"
    """
    # [🚀 修复] 相对路径转换为绝对路径，避免 CWD 偏移导致找不到文件跳过存档
    if not os.path.isabs(src_file):
        src_file = os.path.join(BASE_DIR, src_file)

    if not os.path.exists(src_file):
        logger.info(f"⚠ {src_file} 不存在，跳过存档")
        return

    try:
        with open(src_file, "r", encoding="utf-8") as f:
            content = f.read().strip()
    except Exception as e:
        logger.info(f"⚠ 无法读取 {src_file}: {e}")
        return

    if not content or content in ("[]", "{}", ""):
        logger.info(f"⚠ {src_file} 内容为空，跳过存档")
        return

    # 确保存档目录存在
    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    # --- 生成今日存档文件名 ---
    today = datetime.now().strftime("%Y-%m-%d")
    filename = f"{prefix}_{today}.json"
    dest = os.path.join(ARCHIVE_DIR, filename)

    # 检查最近一个存档：
    # [🚀 修复] 仅当今日存档 dest 已经存在且内容完全相同时才跳过；
    # 若今日尚未归档（跨天新交易日），即使内容与上一日相同，也必须生成当天的独立历史快照
    files = sorted(
        [f for f in os.listdir(ARCHIVE_DIR) if f.startswith(prefix + "_") and not f.endswith(".tmp")],
        reverse=True
    )

    if files:
        last_file = os.path.join(ARCHIVE_DIR, files[0])
        try:
            with open(last_file, "r", encoding="utf-8") as f:
                last_content = f.read().strip()
            if os.path.exists(dest) and content == last_content:
                logger.info(f"⚠ {src_file} 今日已有相同 {prefix} 存档，跳过重复写入")
                return
        except Exception as e:
            logger.info(f"⚠ 无法读取最近存档: {e}")

    # 复制文件
    shutil.copy2(src_file, dest)
    rel_path = os.path.relpath(dest)
    logger.info(f"✅ 已归档：{rel_path}")

    # --- 清理旧备份，保留最近 MAX_KEEP 个 ---
    files = sorted(
        [os.path.join(ARCHIVE_DIR, f) for f in os.listdir(ARCHIVE_DIR) if f.startswith(prefix + "_") and not f.endswith(".tmp")],
        key=os.path.getmtime,
        reverse=True
    )
    for old_file in files[MAX_KEEP:]:
        try:
            os.remove(old_file)
            logger.info(f"🗑 删除旧归档: {os.path.basename(old_file)}")
        except Exception as e:
            logger.info(f"⚠ 删除失败 {old_file} -> {e}")

# def archive_file(src_file, prefix):
#     """
#     通用备份函数
#     src_file: 需要备份的文件路径，如 "alerts.json"
#     prefix  : 文件名前缀，如 "alerts", "monitor_list"
#     """

#     if not os.path.exists(src_file):
#         logger.info(f"⚠ {src_file} 不存在，跳过存档")
#         return

#     try:
#         with open(src_file, "r", encoding="utf-8") as f:
#             content = f.read().strip()
#     except Exception as e:
#         logger.info(f"⚠ 无法读取 {src_file}: {e}")
#         return

#     if not content or content in ("[]", "{}", ""):
#         logger.info(f"⚠ {src_file} 内容为空，跳过存档")
#         return

#     # 确保存档目录存在
#     os.makedirs(ARCHIVE_DIR, exist_ok=True)

#     # 找到同 prefix 的最近一个存档文件
#     files = sorted(
#         [f for f in os.listdir(ARCHIVE_DIR) if f.startswith(prefix + "_")],
#         reverse=True
#     )

#     if files:
#         last_file = os.path.join(ARCHIVE_DIR, files[0])
#         try:
#             with open(last_file, "r", encoding="utf-8") as f:
#                 last_content = f.read().strip()
#             # 完全一致 → 不备份
#             if content == last_content:
#                 logger.info(f"⚠ {src_file} 与上一次 {prefix} 存档相同，跳过存档")
#                 return
#         except Exception as e:
#             logger.info(f"⚠ 无法读取最近存档: {e}")

#     # --- 生成存档文件名 ---
#     today = datetime.now().strftime("%Y-%m-%d")
#     filename = f"{prefix}_{today}.json"
#     dest = os.path.join(ARCHIVE_DIR, filename)

#     # 如果同一天已有 → 加时间戳
#     if os.path.exists(dest):
#         timestamp = datetime.now().strftime("%H%M%S")
#         filename = f"{prefix}_{today}_{timestamp}.json"
#         dest = os.path.join(ARCHIVE_DIR, filename)

#     shutil.copy2(src_file, dest)
#     # logger.info(f"✅ 已归档：{dest}")
#     rel_path = os.path.relpath(dest)
#     logger.info(f"✅ 已归档：{rel_path}")



def archive_alerts_single():
    """归档 alerts.json，避免空内容或重复备份"""

    if not os.path.exists(ALERTS_FILE):
        logger.info("⚠ alerts.json 不存在，跳过归档")
        return

    try:
        with open(ALERTS_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
    except Exception as e:
        logger.info(f"⚠ 无法读取 alerts.json: {e}")
        return

    # 内容为空或无效
    if not content or content in ("[]", "{}", ""):
        logger.info("⚠ alerts.json 内容为空，跳过归档")
        return

    # 确保目录存在
    os.makedirs(ALERTS_ARCHIVE_DIR, exist_ok=True)

    # 最近一个存档是否相同
    files = sorted(os.listdir(ALERTS_ARCHIVE_DIR), reverse=True)
    if files:
        last_file = os.path.join(ALERTS_ARCHIVE_DIR, files[0])
        try:
            with open(last_file, "r", encoding="utf-8") as f:
                last_content = f.read().strip()
            if content == last_content:
                logger.info("⚠ 内容和上次存档一致，跳过归档")
                return
        except Exception as e:
            logger.info(f"⚠ 无法读取最近存档: {e}")

    # 生成存档文件名
    today = datetime.now().strftime("%Y-%m-%d")
    filename = f"alerts_{today}.json"
    dest = os.path.join(ALERTS_ARCHIVE_DIR, filename)

    # 当天已存在 → 加时间戳
    if os.path.exists(dest):
        timestamp = datetime.now().strftime("%H%M%S")
        filename = f"alerts_{today}_{timestamp}.json"
        dest = os.path.join(ALERTS_ARCHIVE_DIR, filename)

    # 执行复制
    shutil.copy2(ALERTS_FILE, dest)
    logger.info(f"✅ 已归档 alerts.json 到: {dest}")


def archive_monitor_list_single():
    """归档监控文件，避免空或重复存档"""

    if not os.path.exists(MONITOR_LIST_FILE):
        logger.info("⚠ monitor_list.json 不存在，跳过归档")
        return

    try:
        with open(MONITOR_LIST_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
    except Exception as e:
        logger.info(f"⚠ 无法读取监控文件: {e}")
        return

    if not content or content in ("[]", "{}"):
        logger.info("⚠ monitor_list.json 内容为空，跳过归档")
        return

    # 确保存档目录存在
    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    # 检查是否和最近一个存档内容相同
    files = sorted(list_archives(), reverse=True)
    if files:
        last_file = os.path.join(ARCHIVE_DIR, files[0])
        try:
            with open(last_file, "r", encoding="utf-8") as f:
                last_content = f.read().strip()
            if not content or content in ("[]", "{}") or content == last_content:
                logger.info("⚠ 内容与上一次存档相同，跳过归档")
                return
        except Exception as e:
            logger.info(f"⚠ 无法读取最近存档: {e}")

    # 生成带日期的存档文件名
    today = datetime.now().strftime("%Y-%m-%d")
    filename = f"monitor_list_{today}.json"
    dest = os.path.join(ARCHIVE_DIR, filename)

    # 如果当天已有存档，加时间戳避免覆盖
    if os.path.exists(dest):
        filename = f"monitor_list_{today}.json"
        dest = os.path.join(ARCHIVE_DIR, filename)

    # 复制文件
    shutil.copy2(MONITOR_LIST_FILE, dest)
    logger.info(f"✅ 已归档监控文件: {dest}")


def archive_monitor_list():
    logger.info(f'monitor_list.json archive')
    # [🚀 修复] 传绝对路径 MONITOR_LIST_FILE 与 ALERTS_FILE，根除相对路径工作目录漂移
    archive_file(MONITOR_LIST_FILE, "monitor_list")
    logger.info(f'alerts.json archive')
    archive_file(ALERTS_FILE, "alerts")
    # archive_file("rules.json", "rules")


def list_archives():
    """列出所有存档文件"""
    files = sorted(
        [f for f in os.listdir(ARCHIVE_DIR) if f.startswith("monitor_list_") and f.endswith(".json")],
        reverse=True
    )
    return files


def load_archive(selected_file,readfile=False):
    """加载选中的存档文件并刷新监控"""
    archive_file = os.path.join(ARCHIVE_DIR, selected_file)
    if not os.path.exists(archive_file):
        messagebox.showerror("错误", "存档文件不存在")
        return
    if readfile:
        initial_monitor_list = load_monitor_list(MONITOR_LIST_FILE=archive_file)
        logger.info(f'readfile:{archive_file}')
        return initial_monitor_list

    # 尝试从文件名解析历史日期，同步更新全局 selected_date 参数以支持历史行情过滤绕过
    import re
    date_match = re.search(r'\d{4}-\d{2}-\d{2}', selected_file)
    if not date_match:
        date_match = re.search(r'\d{8}', selected_file)
    
    global selected_date
    if date_match:
        raw_date = date_match.group(0)
        if '-' not in raw_date and len(raw_date) == 8:
            selected_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        else:
            selected_date = raw_date
        logger.info(f"📁 从历史监控存档中成功同步解析出全局 selected_date: {selected_date}")
    else:
        selected_date = None

    # 关闭所有已有监控窗口
    for code, info in list(monitor_windows.items()):
        try:
            if "toplevel" in info and info["toplevel"].winfo_exists():
                info["toplevel"].destroy()
        except Exception as e:
            logger.info(f"关闭窗口 {code} 失败: {e}")
    monitor_windows.clear()

    # 覆盖当前的监控文件
    shutil.copy2(archive_file, MONITOR_LIST_FILE)
    # messagebox.showinfo("成功", f"已加载存档: {selected_file}")
    toast_message(None,f"成功已加载存档: {selected_file}")

    # 重新加载监控数据
    initial_monitor_list = load_monitor_list()
    if initial_monitor_list:
        for stock_info in initial_monitor_list:
            if isinstance(stock_info, list) and stock_info:
                stock_code = stock_info[0]
                if stock_code not in monitor_windows:
                    monitor_win = create_monitor_window(stock_info)
                    monitor_windows[stock_code] = monitor_win

                    # load_window_position(monitor_win)
            elif isinstance(stock_info, str):
                stock_code = stock_info
                # 重新构造 stock_info，以便 create_monitor_window 使用
                # 注意：这里需要你自行获取完整信息或根据需要调整逻辑
                if stock_code not in monitor_windows:
                    monitor_win = create_monitor_window([stock_code, "未知", "未知", 0, 0])
                    monitor_windows[stock_code] = monitor_win






def open_archive_loader(prefix="monitor_list_"):
    """打开存档选择窗口"""
    win = tk.Toplevel(root)
    win.title("加载历史监控数据")
    win.geometry("400x300")
    window_id = "历史监控数据"   # <<< 每个窗口一个唯一 ID
    update_position_window(win, window_id)
    win.lift()
    win.focus_force()

    files = list_archives()
    if not files:
        tk.Label(win, text="没有历史存档文件").pack(pady=20)
        return

    selected_file = tk.StringVar(value=files[0])
    combo = ttk.Combobox(win, textvariable=selected_file, values=files, state="readonly")
    combo.pack(pady=10, fill="x", padx=20)

    # [🚀 修复] 增加立即存档当前监控按钮
    def save_current_monitor_now():
        try:
            save_monitor_list()
            new_files = list_archives()
            combo["values"] = new_files
            if new_files:
                selected_file.set(new_files[0])
            toast_message(win, "已成功备份当前监控数据！")
        except Exception as e:
            messagebox.showerror("错误", f"备份失败: {e}")

    ttk.Button(win, text="💾 立即存档当前监控", command=save_current_monitor_now).pack(pady=5)
    # 加载按钮
    ttk.Button(win, text="加载", command=lambda: load_archive(selected_file.get())).pack(pady=5)
    ttk.Button(win, text="显示选中", command=lambda: open_archive_view_window(selected_file.get())).pack(pady=5)
    ttk.Button(win, text="整合最近100预览", command=lambda: open_consolidated_archive_view(files[:100])).pack(pady=5)

    def delete_selected_archive():
        """删除物理文件并刷新 UI"""
        f = selected_file.get()
        if not f: return
        from tkinter import messagebox
        if messagebox.askyesno("物理删除确认", f"确定要从磁盘永久删除此存档文件吗？\n{f}"):
            try:
                path = os.path.join(ARCHIVE_DIR, f)
                if os.path.exists(path):
                    os.remove(path)
                    logger.info(f"已从物理磁盘删除存档: {path}")
                    # 刷新列表
                    new_files = list_archives()
                    combo["values"] = new_files
                    if new_files:
                        selected_file.set(new_files[0])
                    else:
                        selected_file.set("")
                        messagebox.showinfo("完成", "所有存档已清空。")
                else:
                    messagebox.showwarning("提示", "文件已不存在。")
            except Exception as e:
                messagebox.showerror("错误", f"删除失败: {e}")

    ttk.Button(win, text="❌ 删除选中存档", command=delete_selected_archive).pack(pady=5)
    def on_close(event=None):
        """
        统一关闭函数，ESC 和右上角 × 都能使用
        """
        # 在这里可以加任何关闭前的逻辑，比如保存数据或确认
        # if messagebox.askokcancel("关闭窗口", "确认要关闭吗？"):
        update_window_position(window_id)
        win.destroy()

    win.bind("<Escape>", on_close)
    win.protocol("WM_DELETE_WINDOW", lambda: on_close())
    win.after(60*1000, lambda: win.destroy())   # 自动关闭


def open_archive_view_window(filename=None, data_list=None, title_suffix=None):
    """
    从 filename 读取存档数据并显示，或者直接显示 data_list
    仅显示：code, name, percent, price, volume, time
    """

    if data_list is None:
        if filename is None:
            return
        try:
            data_list = load_archive(filename, readfile=True)
        except Exception as e:
            messagebox.showerror("读取失败", f"读取 {filename} 时发生错误:\n{e}")
            return

    if not data_list:
        msg = f"{filename} 中没有可显示的数据。" if filename else "没有可显示的数据。"
        messagebox.showwarning("无数据", msg)
        return

    win = tk.Toplevel(root)
    title = f"存档预览 — {filename}" if filename else f"存档预览 — {title_suffix}"
    win.title(title)
    win.geometry("600x480")
    window_id = "存档预览"   # <<< 每个窗口一个唯一 ID
    update_position_window(win, window_id)
    win.lift()
    win.focus_force()

    # update_window_position(window_id)  #保存位置在close

    # 只保留需要的列
    columns = ["code", "name", "percent", "price", "volume", "time"]
    col_names = {
        "code": "代码",
        "name": "名称",
        "percent": "percent",
        "price": "price",
        "volume": "volume",
        "time": "时间"
    }

    frame = ttk.Frame(win)
    frame.pack(fill="both", expand=True, padx=6, pady=6)

    tree = ttk.Treeview(frame, columns=columns, show="headings")
    vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    hsb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

    tree.grid(row=0, column=0, sticky="nsew")
    vsb.grid(row=0, column=1, sticky="ns")
    hsb.grid(row=1, column=0, sticky="ew")

    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)

    # 设置列标题
    # for col in columns:
    #     tree.heading(col, text=col_names[col], command=lambda c=col: sort_column_archive_view(tree, c, False))
    #     tree.column(col, width=60, anchor="center")
    for c in columns:
        if c in ( "time", "name"):
            width = 60 if c in ("条件", "规则名") else 60
            # tree.heading(c, text=c)
            tree.heading(c, text=c, anchor="center", 
                             command=lambda _c=c: sort_column_archive_view(tree, _c, False))
            tree.column(c, width=width, anchor="w" if c in ("条件", "规则名") else "center")
        else:
            # width = 220 if c in ("条件", "规则名") else 800
            # tree.heading(c, text=c)
            tree.heading(c, text=c, anchor="center", 
                             command=lambda _c=c: sort_column_archive_view(tree, _c, False))
            # tree.column(c, width=width, anchor="w" if c in ("条件", "规则名") else "center")
            tree.column(c, width=50 if c == "code" else 30, anchor="w" if c == "条件" else "center")

    # 插入数据
    for row in data_list:
        # 映射到新的列顺序
        # row 格式：code, name, v1, v2, v3, v4, v5, time
        new_row = [row[0], row[1], row[4], row[5], row[6], row[7]]
        tree.insert("", "end", values=new_row)

    # ===========================================================
    # 整合功能事件区域
    # ===========================================================

    def on_tree_select(event):
        """处理 Treeview 的选择事件"""
        tree_widget = event.widget
        selected_item = tree_widget.selection()
        if not selected_item:
            return

        stock_info = tree_widget.item(selected_item, 'values')
        if not stock_info:
            return
        _updated_time = stock_info[-1][:10]
        if len(_updated_time) == 10:
            timestamp = _updated_time
        else:
            timestamp = None
        stock_code = str(stock_info[0]).zfill(6)

        send_to_tdx(stock_code,timestamp)

        logger.info(f"选中股票代码: {stock_code}")
        time.sleep(0.1)

    def on_single_click(event):
        """单击选中行立即发送到 TDX"""
        tree_widget = event.widget
        row_id = tree_widget.identify_row(event.y)
        if not row_id:
            return

        vals = tree_widget.item(row_id, "values")
        if not vals:
            return
        _updated_time = vals[-1][:10]
        if len(_updated_time) == 10:
            timestamp = _updated_time
        else:
            timestamp = None
        code = str(vals[0]).zfill(6)

        send_to_tdx(code,timestamp)

    # 绑定事件
    # tree.bind("<Button-3>", show_menu)             # 右键菜单
    # tree.bind("<Double-1>", on_double_click_edit)  # 双击编辑
    tree.bind("<<TreeviewSelect>>", on_tree_select) # 选择事件
    tree.bind("<Button-1>", on_single_click)        # 单击事件
    win.lift()
    def on_close(event=None):
        """
        统一关闭函数，ESC 和右上角 × 都能使用
        """
        # 在这里可以加任何关闭前的逻辑，比如保存数据或确认
        # if messagebox.askokcancel("关闭窗口", "确认要关闭吗？"):
        update_window_position(window_id)
        win.destroy()

    win.bind("<Escape>", on_close)
    win.protocol("WM_DELETE_WINDOW", lambda: on_close())
    # --- 🔥 默认按时间倒序排序（最新在上） ---
    win.after(10, lambda: sort_column_archive_view(tree, "time", True))  # True = 倒序

def open_consolidated_archive_view(files_subset):
    """整合最近存档并显示"""
    consolidated = {}
    for filename in files_subset:
        try:
            data = load_archive(filename, readfile=True)
            if not data:
                continue
            for row in data:
                if not isinstance(row, (list, tuple)) or len(row) < 1:
                    continue
                code = str(row[0]).zfill(6)
                if code not in consolidated:
                    consolidated[code] = row
                else:
                    # 💡 [优化] 整合策略：优先保留有业务数据（涨幅/价格/成交量）的记录
                    def check_has_data(r):
                        try:
                            return any(float(r[i]) != 0 for i in range(4, 7) if i < len(r))
                        except: return False
                        
                    curr_has_data = check_has_data(row)
                    old_has_data = check_has_data(consolidated[code])
                    
                    if curr_has_data and not old_has_data:
                        consolidated[code] = row
                    elif not curr_has_data and old_has_data:
                        pass
                    else:
                        if len(row) >= 8 and len(consolidated[code]) >= 8:
                            if str(row[7]) > str(consolidated[code][7]):
                                consolidated[code] = row
        except Exception as e:
            logger.error(f"整合存档 {filename} 失败: {e}")
    
    if not consolidated:
        messagebox.showwarning("无数据", "整合后没有可显示的数据。")
        return
        
    final_list = list(consolidated.values())
    final_list.sort(key=lambda x: str(x[7]) if len(x) >= 8 else "", reverse=True)
    open_archive_view_window(data_list=final_list, title_suffix=f"整合最近{len(files_subset)}个存档")

def sort_column_archive_view(tree, col, reverse):
    """支持列排序，包括日期字符串排序。"""
    data = [(tree.set(k, col), k) for k in tree.get_children("")]

    # 时间列特殊处理
    if col == "time":
        from datetime import datetime
        data.sort(key=lambda t: datetime.strptime(t[0], "%Y-%m-%d %H"), reverse=reverse)

    else:
        # 尝试数字排序
        try:
            data.sort(key=lambda t: float(t[0]), reverse=reverse)
        except:
            data.sort(key=lambda t: t[0], reverse=reverse)

    # 重排
    for index, item in enumerate(data):
        tree.move(item[1], "", index)

    # 下次点击反向
    tree.heading(col, command=lambda: sort_column_archive_view(tree, col, not reverse))


# # --- 数据持久化函数 ---
# def save_monitor_list():
#     """保存当前的监控股票列表到文件"""
#     monitor_list = [win['stock_info'] for win in monitor_windows.values()]
#     mo_list = []
#     if len(monitor_list) > 0:
#         for m in monitor_list:
#             stock_code = m[0]
#             if stock_code:
#                 stock_code = stock_code.zfill(6)

#             if  not stock_code or len(stock_code) != 6 or not stock_code.isdigit():
#                 logger.info(f"错误请输入有效的6位股票代码:{m}")
#                 continue
#             mo_list.append(m)

#     else:
#         logger.info('no window find')

    # # 写入文件
    # with open(MONITOR_LIST_FILE, "w", encoding="utf-8") as f:
    #     json.dump(mo_list, f, ensure_ascii=False, indent=2)
#     logger.info(f"监控列表已保存到 {MONITOR_LIST_FILE}")

#     archive_monitor_list()

# def load_monitor_list():
#     """从文件加载监控股票列表"""
#     if os.path.exists(MONITOR_LIST_FILE):
#         with open(MONITOR_LIST_FILE, "r", encoding="utf-8") as f:
#             try:
#                 loaded_list = json.load(f)
#                 # 确保加载的数据是列表，并且包含列表/元组
#                 if isinstance(loaded_list, list) and all(isinstance(item, (list, tuple)) for item in loaded_list):
#                     return [list(item) for item in loaded_list]
#                 return []
#             except (json.JSONDecodeError, TypeError):
#                 return []
#     return []

# --- 数据持久化函数 ---
# def save_monitor_list():
#     """保存当前的监控股票列表到文件"""
#     monitor_list = [win['stock_info'] for win in monitor_windows.values()]
#     mo_list = []
#     if len(monitor_list) > 0:
#         for m in monitor_list:
#             stock_code = m[0]
#             if stock_code:
#                 stock_code = stock_code.zfill(6)

#             # 检查合法股票代码
#             if not stock_code or len(stock_code) != 6 or not stock_code.isdigit():
#                 logger.info(f"错误请输入有效的6位股票代码: {m}")
#                 continue
#             import ipdb;ipdb.set_trace()

#             # ✅ 确保结构升级：带 create_time
#             if len(m) < 8:
#                 create_time = datetime.now().strftime("%Y-%m-%d %H")
#                 m.append(create_time)
#             mo_list.append(m)
#     else:
#         logger.info('no window find')

#     # 写入文件
#     with open(MONITOR_LIST_FILE, "w", encoding="utf-8") as f:
#         json.dump(mo_list, f, ensure_ascii=False, indent=2)
#     logger.info(f"监控列表已保存到 {MONITOR_LIST_FILE}")

#     archive_monitor_list()

def save_monitor_list():
    """保存当前的监控股票列表到文件 (盘中带 _auto_popup 的临时窗口绝不写盘持久化)"""
    monitor_list = []
    is_after_market = (get_now_time_int() >= 1500)
    for win_item in monitor_windows.values():
        top = win_item.get("toplevel") if isinstance(win_item, dict) else None
        # [🚀 核心保护] 盘中带有 _auto_popup 标记的临时报警窗口绝对不持久化到自选股，杜绝污染
        if not is_after_market and top and hasattr(top, "_auto_popup") and getattr(top, "_auto_popup"):
            continue
        if "stock_info" in win_item and win_item["stock_info"]:
            monitor_list.append(win_item["stock_info"])

    mo_list = []

    if monitor_list:
        for m in monitor_list:
            stock_code = m[0]
            if stock_code:
                stock_code = stock_code.zfill(6)

            # 检查合法股票代码
            if not stock_code or len(stock_code) != 6 or not stock_code.isdigit():
                logger.info(f"错误请输入有效的6位股票代码: {m}")
                continue

            # ❗ 关键：使用拷贝，不修改原始 m
            new_m = m.copy()

            # ❗ 修正：如果结构不全，一次性补齐到 8 位，而不是每次补一个
            # 结构应为：[code, name, v1, v2, percent, price, volume, create_time]
            if len(new_m) < 8:
                create_time = datetime.now().strftime("%Y-%m-%d %H")
                while len(new_m) < 7:
                    new_m.append(0)  # 用 0 补齐中间的业务字段 (percent, price, vol 等)
                if len(new_m) == 7:
                    new_m.append(create_time)

            mo_list.append(new_m)
    else:
        logger.info('no window find')

    # 写入文件
    # with open(MONITOR_LIST_FILE, "w", encoding="utf-8") as f:
    #     json.dump(mo_list, f, ensure_ascii=False, indent=None)

    with open(MONITOR_LIST_FILE, "w", encoding="utf-8") as f:
        f.write('[\n' + ',\n'.join('  ' + json.dumps(item, ensure_ascii=False) for item in mo_list) + '\n]\n')


    logger.info(f"监控列表已保存到 {MONITOR_LIST_FILE}")

    archive_monitor_list()

    # [🚀 增强] 收盘自动归档后，清除所有窗口上的 _auto_popup 临时分组标记，使其归入常规监控并释放新交易日额度
    if get_now_time_int() >= 1500:
        for w_info in monitor_windows.values():
            try:
                win = w_info.get("toplevel") if isinstance(w_info, dict) else None
                if win and hasattr(win, "_auto_popup"):
                    delattr(win, "_auto_popup")
            except Exception:
                pass


def load_monitor_list(MONITOR_LIST_FILE=MONITOR_LIST_FILE):
    """
    从文件加载监控股票列表，并自动修复结构。
    规则：
    - 每条记录必须是长度≥7。
    - 第 8 个字段（索引 7）固定为 create_time。
    - 若存在多余的时间字段（索引>7），自动删除。
    - 若缺失 create_time，自动补齐。
    """
    if not os.path.exists(MONITOR_LIST_FILE):
        return []

    # 读取文件
    try:
        with open(MONITOR_LIST_FILE, "r", encoding="utf-8") as f:
            loaded_raw = json.load(f)
    except Exception as e:
        logger.info(f"⚠️ 读取监控列表失败: {e}")
        return []

    if not isinstance(loaded_raw, list):
        logger.info("⚠️ 文件内容不是列表，忽略。")
        return []

    upgraded = []
    changed = False
    now_str = datetime.now().strftime("%Y-%m-%d %H")
    
    # 💡 [关键修复] 尝试从文件名中提取日期 (例如 monitor_list_2026-04-25.json)
    # 如果是存档文件，应优先使用文件名的日期作为记录的回退时间，而不是当前系统时间
    file_date_fallback = None
    try:
        fname = os.path.basename(MONITOR_LIST_FILE)
        date_match = re.search(r"(\d{4}-\d{2}-\d{2})", fname)
        if date_match:
            file_date_fallback = date_match.group(1) + " 00"
    except:
        pass
    
    fallback_time = file_date_fallback if file_date_fallback else now_str

    for idx, item in enumerate(loaded_raw):
        if not isinstance(item, (list, tuple)):
            logger.info(f"⚠️ 跳过无效记录 index={idx}: {item!r}")
            continue

        row = list(item)
        original_len = len(row)

        # ----------------------------
        # ① 若长度 < 7，本身就是损坏数据，跳过
        # ----------------------------
        if original_len < 7:
            logger.info(f"⚠️ 跳过损坏记录 index={idx}: {row}")
            continue

        # ----------------------------
        # ② 处理 create_time 字段
        # ----------------------------
        if original_len == 7:
            row.append(fallback_time)
            changed = True
            logger.info(f"升级记录 index={idx}: 使用回退时间={fallback_time}")

        elif original_len > 8:
            extra = row[8:]
            row = row[:8]
            changed = True
            logger.info(f"修剪记录 index={idx}: 移除多余字段 {extra}")

        else:
            pass

        # 💡 [加固] 修复历史遗留 Bug：清理被错误填充为时间的中间字段
        for i in range(2, 7):
            if i < len(row) and isinstance(row[i], str) and re.match(r"\d{4}-\d{2}-\d{2}", row[i]):
                row[i] = 0
                changed = True

        # 💡 [加固] 修正时间逻辑：如果记录中的时间是今天，但文件名显示是过去，则强制修正
        if file_date_fallback and len(row) >= 8:
            record_date = str(row[7])[:10]
            filename_date = file_date_fallback[:10]
            if record_date > filename_date:
                row[7] = file_date_fallback
                changed = True
                logger.info(f"修复记录 index={idx} 时间偏差: {record_date} -> {filename_date}")

        upgraded.append(row)

    # ③ 若有修改 → 写回文件
    # ----------------------------
    if changed:
        try:
            with open(MONITOR_LIST_FILE, "w", encoding="utf-8") as f:
                json.dump(upgraded, f, ensure_ascii=False, indent=2)
            logger.info(f"✔ 已自动修复并写回文件: {MONITOR_LIST_FILE}")
        except Exception as e:
            logger.info(f"⚠️ 写入文件失败: {e}")

    # 返回规范化结果
    return upgraded



def get_stock_changes_background(selected_type=None, stock_code=None, update_interval_minutes=update_interval_minutes, initwork=False):
    """
    获取股票异动数据，优化后台抓取性能。
    """
    global realdatadf, last_updated_time
    global loaded_df, start_init
    global date_write_is_processed
    global viewdf, stop_event, date_entry
    
    current_time = datetime.now()
    start_time = time.time()
    
    need_update = (
        loaded_df is None
        or realdatadf.empty
        or get_work_time()
        or (not date_write_is_processed and get_now_time_int() > 1505)
    )

    if need_update:
        with realdatadf_lock:
            if last_updated_time is None or current_time - last_updated_time >= timedelta(minutes=update_interval_minutes):
                logger.info(f"时间间隔已到，正在从API获取新数据...")
                last_updated_time = current_time
                
                # 收集所有结果，最后统一 concat
                dfs = [realdatadf] if not realdatadf.empty else []
                
                for symbol in symbol_map.keys():
                    if not initwork and stop_event.is_set():
                        logger.info(f'backgroundworker线程停止运行')
                        last_updated_time = None
                        return pd.DataFrame() # 提前返回
                        
                    
                    temp_df = get_stock_changes(selected_type=symbol)
                    if temp_df is not None and not temp_df.empty:
                        dfs.append(temp_df)
                        logger.info(f"为 ({symbol}) 获取了新的异动数据，缓存中...")
                    
                    time.sleep(0.5) # 稍微减小间隔，提高整体效率，但仍保留礼貌间隔

                if dfs:
                    realdatadf = pd.concat(dfs, ignore_index=True)
                    # 去除重复数据，保留最新的数据
                    realdatadf.drop_duplicates(subset=['时间','代码', '板块'], keep='last', inplace=True)
                    logger.info(f"全部更新完成，共计 {len(realdatadf)} 条记录")
                
                if start_init == 0:
                    toast_message(None, f"数据更新完成: {len(realdatadf)} 条")
            else:
                logger.info(f"{current_time - last_updated_time}:未到更新时间，使用内存数据。")

    if start_init == 0:
        time.sleep(1) # 适当减少初始化等待
        start_init = 1
        
    return realdatadf

def get_stock_changes_time(selected_type=None, stock_code=None, update_interval_minutes=update_interval_minutes):
    """
    获取股票异动数据，根据时间间隔判断是否从API获取。
    """
    global realdatadf, last_updated_time
    global loaded_df
    global date_write_is_processed
    
    # 统一处理 selected_type: None 或 "" 都代表全选 (显示全部数据)
    is_all_selected = (selected_type is None or selected_type == '')

    # 1. 优先使用已加载的历史/存档数据 (如果存在)
    if loaded_df is not None and not loaded_df.empty:
        temp_df = loaded_df.copy()
        if not is_all_selected:
            temp_df = filter_stocks(temp_df, selected_type)
        if stock_code:
            stock_code = stock_code.zfill(6)
            temp_df = temp_df[temp_df["代码"].astype(str).str.zfill(6) == str(stock_code)]
        return temp_df

    # 2. 如果是交易时间段，或者是需要更新的情况
    if loaded_df is None and (len(realdatadf) == 0 or get_work_time() or (not date_write_is_processed and get_now_time_int() > 1505)):
        # 如果不是全选，且内存数据存在，则在内存数据中进行类型过滤
        if not is_all_selected and len(realdatadf) > 0:
            temp_df = filter_stocks(realdatadf, selected_type)
            if stock_code:
                stock_code = stock_code.zfill(6)
                temp_df = temp_df[temp_df["代码"].astype(str).str.zfill(6) == str(stock_code)]
        # 如果是全选，但内存数据不为空，直接返回全部内存数据 (按代码查询时直接切片，防止内存暴涨)
        elif is_all_selected and len(realdatadf) > 0:
            if stock_code:
                stock_code = str(stock_code).zfill(6)
                temp_df = realdatadf[realdatadf["代码"].astype(str).str.zfill(6) == stock_code].copy()
            else:
                temp_df = realdatadf.copy()
        # 否则 (内存数据为空，或者是要获取特定类型但内存没有)，再去请求网络
        else:
            temp_df = get_stock_changes(selected_type=selected_type, stock_code=stock_code)

        # 盘后非工作时间段，避免高频请求导致的异常，如果内存有数据且全选，直接复用内存
        if not get_work_time() and (get_now_time_int() > 1530 or get_now_time_int() < 923):
            if is_all_selected and not realdatadf.empty:
                temp_df = realdatadf.copy()

    # 3. 盘后或非工作时间段 (且 loaded_df 和大 if 条件不成立)
    else:
        # 如果是全选，直接使用已有的内存数据
        if is_all_selected:
            if not realdatadf.empty:
                temp_df = realdatadf.copy()
            else:
                temp_df = get_stock_changes(selected_type=selected_type, stock_code=stock_code)
        # 如果是特定类型，在内存中过滤
        elif not realdatadf.empty:
            temp_df = filter_stocks(realdatadf, selected_type)
        else:
            temp_df = get_stock_changes(selected_type=selected_type, stock_code=stock_code)

        if stock_code:
            stock_code = stock_code.zfill(6)
            temp_df = temp_df[temp_df["代码"].astype(str).str.zfill(6) == str(stock_code)]

    return temp_df


def get_resource_file(rel_path, out_name=None,BASE_DIR=None,spec=None,log=logger):
    """
    从 PyInstaller 内置资源释放文件到 EXE 同目录

    rel_path:   打包资源的相对路径
    out_name:   释放目标文件名
    """


    if BASE_DIR is None:
        BASE_DIR = get_base_path()
        # log.info(f"BASE_DIR配置文件: {BASE_DIR}")

    if out_name is None:
        out_name = os.path.basename(rel_path)

    # BASE_DIR = os.path.dirname(
    #     sys.executable if getattr(sys, "frozen", False)
    #     else os.path.abspath(__file__)    # ✅ 修复点
    # )
    target_path = os.path.join(BASE_DIR, out_name)
    log.info(f"target_path配置文件: {target_path}")

    # 已存在 → 直接返回
    if os.path.exists(target_path):
        return target_path

    # 从 MEIPASS 复制
    base = sys._MEIPASS if getattr(sys, "frozen", False) else os.path.abspath(".")
    src = os.path.join(base, rel_path)

    if not os.path.exists(src):
        src = os.path.join(BASE_DIR, rel_path)
        if os.path.exists(src):
            log.info(f"BASE_DIR/rel_path资源: {src}")
            return src
        elif rel_path.find('JohnsonUtil') >= 0:
            src = os.path.join(get_base_path(), rel_path.replace('JohnsonUtil/',''))
            if os.path.exists(src):
                return src
        log.error(f"内置资源缺失: {src}")
        return None

    try:
        shutil.copy(src, target_path)
        log.info(f"释放配置文件: {target_path}")
        return target_path
    except Exception as e:
        log.exception(f"释放资源失败: {e}")
        return None


# --------------------------------------
# STOCK_CODE_PATH 专用逻辑
# --------------------------------------
BASE_DIR = get_base_path()

def get_conf_path(fname, rel_path=None, log=logger, base_dir=None, is_user_save=False, *args, **kwargs):
    """
    获取并验证配置文件路径（兼容 sys_utils.get_conf_path 全签名）。
    """
    try:
        from sys_utils import get_conf_path as sys_get_conf_path
        target_base = base_dir if base_dir is not None else (rel_path if isinstance(rel_path, str) and os.path.isdir(rel_path) else BASE_DIR)
        return sys_get_conf_path(fname, base_dir=target_base, is_user_save=is_user_save)
    except Exception:
        pass

    target_base = base_dir if base_dir is not None else BASE_DIR
    default_path = os.path.join(target_base, fname)

    # --- 1. 直接存在 ---
    if os.path.exists(default_path):
        if os.path.getsize(default_path) > 0:
            log.info(f"使用本地配置: {default_path}")
            return default_path
        else:
            log.warning("配置文件存在但为空，将尝试重新释放")

    if rel_path is None:
        rel_path=f"{fname}"
    # --- 2. 释放默认资源 ---
    cfg_file = get_resource_file(
        rel_path=rel_path,
        out_name=fname,
        BASE_DIR=BASE_DIR
    )

    # --- 3. 校验释放结果 ---
    if not cfg_file:
        log.error(f"获取 {fname} 失败（释放阶段）")
        return None

    if not os.path.exists(cfg_file):
        log.error(f"释放后文件仍不存在: {cfg_file}")
        return None

    if os.path.getsize(cfg_file) == 0:
        log.error(f"配置文件为空: {cfg_file}")
        return None

    log.info(f"使用内置释放配置: {cfg_file}")
    return cfg_file

class GlobalConfig:
    def __init__(self, cfg_file=None, **updates):
        if not cfg_file:
            cfg_file = Path(__file__).parent / "global.ini"

        self.cfg_file = Path(cfg_file)
        self.cfg = configparser.ConfigParser(
            interpolation=None,
            inline_comment_prefixes=("#", ";")
        )
        self.cfg.read(self.cfg_file, encoding="utf-8")

        # ---- 读取原有参数（带 fallback 回写功能） ----
        self.init_value = self.get_with_writeback("general", "initGlobalValue", fallback=0, value_type="int")
        self.marketInit = self.get_with_writeback("general", "marketInit", fallback="all")
        self.marketblk = self.get_with_writeback("general", "marketblk", fallback="063.blk")
        self.scale_offset = self.get_with_writeback("general", "scale_offset", fallback="-0.45")
        self.resampleInit = self.get_with_writeback("general", "resampleInit", fallback="d")
        self.write_all_day_date = self.get_with_writeback("general", "write_all_day_date", fallback="20251208")
        self.detect_calc_support = self.get_with_writeback("general", "detect_calc_support", fallback=False, value_type="bool")
        self.duration_sleep_time = self.get_with_writeback("general", "duration_sleep_time", fallback=60, value_type="int")
        self.compute_lastdays = self.get_with_writeback("general", "compute_lastdays", fallback=5, value_type="int")
        self.win10_ramdisk  = self.get_with_writeback("general", "win10_ramdisk", fallback='G:', value_type="str")
        self.filterclose  = self.get_with_writeback("general", "filterclose", fallback='close', value_type="str")
        self.filterhigh4  = self.get_with_writeback("general", "filterhigh4", fallback='high4', value_type="str")
        self.duration_date_day  = self.get_with_writeback("general", "duration_date_day", fallback='120', value_type="int")
        self.custom_columns = self.get_with_writeback("general", "custom_columns", fallback="'时间', '代码', '名称','count','dff', 'dff2', 'rank','dff3','异动类型', '涨幅', '价格', '量'", value_type="str")
        self.loglevel = self.get_with_writeback("general", "loglevel", fallback='WARN', value_type="str")

        saved_wh_str = self.get_with_writeback("general", "saved_width_height", fallback="260x180")
        try:
            if "x" in saved_wh_str:
                self.saved_width, self.saved_height = map(int, saved_wh_str.split("x"))
            elif "," in saved_wh_str:
                self.saved_width, self.saved_height = map(int, saved_wh_str.split(","))
            else:
                self.saved_width, self.saved_height = 260, 180
        except Exception:
            self.saved_width, self.saved_height = 260, 180

        self.clean_terminal = self._split(
            self.get_with_writeback("terminal", "clean_terminal", fallback="")
        )

        self.expressions = dict(self.cfg.items("expressions")) if self.cfg.has_section("expressions") else {}
        self.paths = dict(self.cfg.items("path")) if self.cfg.has_section("path") else {}

        # ---- 支持构造时直接写入 ----
        if updates:
            for key, value in updates.items():
                self.set_value("general", key, value)
            self.save()

    # ===================== 新增 get_with_writeback =====================
    def get_with_writeback(self, section, option, fallback, value_type="str"):
        """
        读取配置，如果不存在则写入 fallback 到 ini
        value_type: "str", "int", "float", "bool"
        """
        if not self.cfg.has_option(section, option):
            # 写回默认值
            if value_type == "bool":
                val_str = "True" if fallback else "False"
            else:
                val_str = str(fallback)
            if not self.cfg.has_section(section):
                self.cfg.add_section(section)
            self.cfg.set(section, option, val_str)
            self.save()
            return fallback
        else:
            # 已存在，按类型返回
            if value_type == "int":
                return self.cfg.getint(section, option)
            elif value_type == "float":
                return self.cfg.getfloat(section, option)
            elif value_type == "bool":
                return self.cfg.getboolean(section, option)
            else:
                return self.cfg.get(section, option)
    # =====================================================================

    def _split(self, s):
        return [x.strip() for x in s.split(",") if x.strip()]

    def get_expr(self, name):
        return self.expressions.get(name)

    def get_path(self, key):
        return self.paths.get(key)

    # ===================== ✅ 写配置 API =====================
    def set_value(self, section, key, value):
        """设置配置项(内存中)"""
        if not self.cfg.has_section(section):
            self.cfg.add_section(section)
        self.cfg.set(section, key, str(value))
        # 如果是 general 区域，顺便更新实例字段
        if section == "general":
            setattr(self, key, value)

    def save(self):
        """写回 ini 文件"""
        with open(self.cfg_file, "w", encoding="utf-8") as f:
            self.cfg.write(f)

    def set_and_save(self, section, key, value):
        """一步完成 set + save"""
        self.set_value(section, key, value)
        self.save()
        logger.info(f"使用内置save: {section} {key} {value} ok")
    # ========================================================

    def __repr__(self):
        return f"<GlobalConfig {self.cfg_file}>"


conf_ini= get_conf_path('globalYD.ini')
if not conf_ini:
    logger.critical("globalYD.ini 加载失败，程序无法继续运行")

CFG = GlobalConfig(conf_ini)

# 自动应用 loglevel 到全局 logger
if hasattr(CFG, 'loglevel') and CFG.loglevel:
    level_name = CFG.loglevel.upper()
    # 建立常见缩写与标准级别的映射关系
    level_map = {
        'D': 'DEBUG', 'DEBUG': 'DEBUG',
        'I': 'INFO', 'INFO': 'INFO',
        'W': 'WARNING', 'WARN': 'WARNING', 'WARNING': 'WARNING',
        'E': 'ERROR', 'ERROR': 'ERROR',
        'C': 'CRITICAL', 'CRITICAL': 'CRITICAL'
    }
    mapped_level = level_map.get(level_name, level_name)
    numeric_level = getattr(logging, mapped_level, None)
    if isinstance(numeric_level, int):
        logger.setLevel(numeric_level)

initGlobalValue = CFG.init_value
clean_terminal = CFG.clean_terminal
win10_ramdisk = CFG.win10_ramdisk
filterclose = CFG.filterclose
filterhigh4 = CFG.filterhigh4
filterhigh4 = CFG.filterhigh4
duration_date_day = CFG.duration_date_day

# root_path = [
#     CFG.get_path("root_path_windows"),
#     CFG.get_path("root_path_mac"),
# ]

today_tdx_df_last_read_date = None
today_tdx_df_last_fail_time = None

def _get_tdx_data_df(stock_code=None):
    global sina_data_last_updated_time, sina_data_df
    global pytables_status, today_tdx_df
    global today_tdx_df_last_read_date
    global today_tdx_df_last_fail_time

    basedir = win10_ramdisk + os.sep
    ptype = 'low'
    resample = 'd'
    dl = 120
    filter = 'y'

    fname = os.path.join(basedir, "tdx_last_df.h5")
    table = f"{ptype}_{resample}_{dl}_{filter}_all"

    # 强制每天盘前或首次初始化时重新读取一次新数据，确认逻辑功能正常
    current_date = datetime.now().strftime("%Y-%m-%d")
    if today_tdx_df_last_read_date != current_date:
        logger.info(f"📅 检测到日期变更或首次初始化，重置并重新读取 TDX 数据：{today_tdx_df_last_read_date} -> {current_date}")
        today_tdx_df = None
        today_tdx_df_last_read_date = current_date
        today_tdx_df_last_fail_time = None

    current_time = time.time()
    
    # 限制高频重试：如果之前读取失败，并且距离上次失败不足 30 秒，则直接返回空 DataFrame
    if today_tdx_df is None:
        if today_tdx_df_last_fail_time is not None and (current_time - today_tdx_df_last_fail_time < 30):
            return pd.DataFrame()
            
        if pytables_status:
            logger.info(f"🔄 正在读取每日一次 of TDX 数据: fname={fname}, table={table}")
            # 限制写锁超时为 2 秒，防止主线程卡顿
            df_read = read_hdf_table(fname, table, timeout=2)
            if df_read is not None and not df_read.empty:
                today_tdx_df = df_read
                today_tdx_df_last_fail_time = None
            else:
                # 记录失败时间，但不将 today_tdx_df 设为 empty DataFrame，以便在 30 秒冷却后重试
                today_tdx_df_last_fail_time = current_time
                logger.warning(f"⚠️ 读取 TDX 数据失败，进入 30 秒重试冷却时间...")
                return pd.DataFrame()

    return today_tdx_df


def _get_sina_data_realtime(stock_code=None):
    """获取全量实时快照数据（带智能缓存与交易时段分级刷新）"""
    global sina_data_last_updated_time, sina_data_df
    global pytables_status, today_tdx_df, realdatadf
    
    current_time = datetime.now()
    now_int = get_now_time_int()
    is_trade_day = get_day_is_trade_day()
    # 交易时段定义：09:00 - 15:10
    is_trade_session = is_trade_day and 900 <= now_int <= 1510
    
    # 刷新间隔：交易期 5 分钟，非交易期 30 分钟
    refresh_interval = 5 if is_trade_session else 30
    
    should_reload = (
        sina_data_df is None or 
        sina_data_last_updated_time is None or 
        current_time - sina_data_last_updated_time >= timedelta(minutes=refresh_interval)
    )

    if pytables_status and should_reload:
        basedir = win10_ramdisk + os.sep
        fname = os.path.join(basedir, "sina_data.h5")
        table = "all"
        
        try:
            logger.info(f"🔄 刷新 sina_data 缓存 (时段: {'交易期' if is_trade_session else '非交易期'}, 间隔: {refresh_interval}m)")
            # 限制写锁超时为 1 秒，防止主线程卡顿
            sina_data = read_hdf_table(fname, table, timeout=1)
            if sina_data is not None and not sina_data.empty:
                # 确保代码列是索引且为字符串补齐格式
                if '代码' in sina_data.columns:
                    # 确保代码唯一，防止索引冲突导致 loc 返回 DataFrame
                    sina_data = sina_data.drop_duplicates(subset=['代码'])
                    sina_data = sina_data.set_index('代码')
                elif not isinstance(sina_data.index, pd.Index) or not str(sina_data.index[0]).isdigit():
                    # 如果索引不是代码，尝试重置
                    pass
                
                sina_data_df = sina_data
                sina_data_last_updated_time = current_time

                # --- [🚀 增强] 同步更新 today_tdx_df 实时数据 ---
                if today_tdx_df is not None and not today_tdx_df.empty:
                    try:
                        # 1. 准备实时 OHLC 数据 (从 sina_data_df 提取)
                        # 列名映射：中英文兼容处理
                        mapping = {'开盘': 'open', '最高': 'high', '最低': 'low', '现价': 'close', '成交量': 'volume'}
                        update_cols = {c: mapping[c] for c in sina_data_df.columns if c in mapping}
                        
                        if update_cols:
                            # 提取并重命名列
                            rt_updates = sina_data_df[list(update_cols.keys())].rename(columns=update_cols)
                            
                            # 2. 优化成交量 (Volume) 来源：优先 realdatadf (若带量)
                            if isinstance(realdatadf, pd.DataFrame) and not realdatadf.empty:
                                # 寻找 realdatadf 中的成交量列 (优先使用 "量"，兼容 volume, vol)
                                rd_vol_col = next((c for c in ['量', 'volume', 'vol'] if c in realdatadf.columns), None)
                                if rd_vol_col:
                                    # 提取 realdatadf 中的成交量，覆盖 sina_data 中的数据
                                    rd_vols = realdatadf[[rd_vol_col]].copy().rename(columns={rd_vol_col: 'volume'})
                                    # 确保索引对齐（字符串 zfill(6)）
                                    rd_vols.index = rd_vols.index.map(lambda x: str(x).zfill(6))
                                    rt_updates.update(rd_vols)
                            
                            # 3. 合并到 today_tdx_df
                            # 确保 today_tdx_df 索引也是标准 6 位字符串
                            if not today_tdx_df.empty:
                                today_tdx_df.index = today_tdx_df.index.map(lambda x: str(x).zfill(6))
                                
                            is_multi_tdx = isinstance(today_tdx_df.columns, pd.MultiIndex)
                            for col in rt_updates.columns:
                                if is_multi_tdx:
                                    # [🚀 修复] MultiIndex 下，更新所有匹配的 metric 列 (如 ('d', 'close'), ('5', 'close'))
                                    found_match = False
                                    # 遍历第一层级（周期），寻找匹配的第二层级（指标）
                                    for p in today_tdx_df.columns.levels[0]:
                                        if (p, col) in today_tdx_df.columns:
                                            # 使用 update 机制确保对齐
                                            # 构造一个带相同 MultiIndex 的临时 Series 进行更新
                                            temp_s = rt_updates[col].copy()
                                            temp_s.name = (p, col)
                                            today_tdx_df.update(pd.DataFrame(temp_s))
                                            found_match = True
                                    if not found_match:
                                        # 如果 MultiIndex 中没有，则作为平铺列添加 (通常会变成 (col, ''))
                                        today_tdx_df[col] = rt_updates[col]
                                else:
                                    if col in today_tdx_df.columns:
                                        today_tdx_df.update(rt_updates[[col]])
                                    else:
                                        today_tdx_df[col] = rt_updates[col]
                            
                            # 4. 计算实时量比 (vol_ratio)
                            # 兼容 MultiIndex 结构下的量比计算
                            if is_multi_tdx:
                                # 尝试在 'd' 周期下计算
                                if ('d', 'last6vol') in today_tdx_df.columns and ('d', 'volume') in today_tdx_df.columns:
                                    l6v = today_tdx_df[('d', 'last6vol')].replace(0, np.nan)
                                    today_tdx_df[('d', 'vol_ratio')] = (today_tdx_df[('d', 'volume')] / l6v).fillna(0)
                            else:
                                if 'last6vol' in today_tdx_df.columns and 'volume' in today_tdx_df.columns:
                                    l6v = today_tdx_df['last6vol'].replace(0, np.nan)
                                    today_tdx_df['vol_ratio'] = (today_tdx_df['volume'] / l6v).fillna(0)
                        
                        # [🚀 修复] 确保 is_multi_tdx 在 logger 调用前已定义
                        try:
                            _is_multi = is_multi_tdx
                        except NameError:
                            _is_multi = isinstance(today_tdx_df.columns, pd.MultiIndex) if today_tdx_df is not None else False

                        logger.info(f"📊 已同步更新 today_tdx_df 实时 OHLCV (n={len(today_tdx_df)}, multi={_is_multi})")
                    except Exception as ex:
                        logger.error(f"⚠️ 更新 today_tdx_df 实时数据失败: {ex}")
            else:
                # 失败时设置最后更新时间为 30 秒前的虚拟时间点，从而冷却限流 30 秒，避免高频反复读取
                sina_data_last_updated_time = current_time - timedelta(minutes=refresh_interval) + timedelta(seconds=30)
        except Exception as e:
            import traceback
            logger.error(f"❌ 刷新 sina_data 缓存失败:\n{traceback.format_exc()}")
            # 异常时同样冷却限流 30 秒，避免反复读取
            sina_data_last_updated_time = current_time - timedelta(minutes=refresh_interval) + timedelta(seconds=30)

    # --- 返回逻辑 ---
    if sina_data_df is None:
        return None
        
    if stock_code is not None:
        stock_code = str(stock_code).zfill(6)
        if stock_code in sina_data_df.index:
            # 兼容性处理：如果索引不唯一，loc 会返回 DataFrame 而不是 Series
            res = sina_data_df.loc[stock_code]
            if hasattr(res, 'iloc') and not isinstance(res, pd.Series):
                try:
                    res = res.iloc[0]
                except Exception:
                    pass
            # 返回 Series 拷贝，确保线程安全且属性（.close, .ticktime）可标量访问
            return res.copy()
        return None
    
    return sina_data_df.copy()

 
# --- [🚀 性能优化] 全局数据集缓存 ---
_global_enriched_cache = None
_last_cache_realdatadf_id = None
_last_cache_sina_ts = None

def _get_stock_changes(selected_type=None, stock_code=None, h_enabled=None, h_query=None):
    """获取股票异动数据（带安全检查）"""
    global realdatadf, loaded_df
    global last_updated_time

    # === 1) 数据源 ===
    if loaded_df is None:
        temp_df = get_stock_changes_time(selected_type=selected_type)
    else:
        temp_df = loaded_df.copy()

    # === 2) 空/None 直接返回空 DF ===
    if temp_df is None:
        logger.warning("_get_stock_changes: 数据为 None，返回空 DataFrame")
        return pd.DataFrame()

    if not isinstance(temp_df, pd.DataFrame):
        logger.error(f"_get_stock_changes: 数据类型异常 {type(temp_df)}，返回空 DF")
        return pd.DataFrame()

    if temp_df.empty:
        logger.info("_get_stock_changes: 数据为空，返回空 DataFrame")
        return temp_df

    # === 3) 必须包含 '代码' 字段 ===
    if '代码' not in temp_df.columns:
        logger.error("_get_stock_changes: 缺少字段 '代码'，返回空 DataFrame")
        return pd.DataFrame()

    # === 4) 执行过滤 ===
    temp_df = filter_stocks(temp_df, selected_type)

    if temp_df.empty:
        return temp_df

    # === 5) 按代码过滤 ===
    if stock_code:
        stock_code = str(stock_code).zfill(6)
        temp_df = temp_df[
            temp_df['代码']
            .astype(str)
            .str.zfill(6)
            == stock_code
        ]

    if temp_df.empty:
        return temp_df

    # [🚀 性能与内存极限优化] 如果只是按代码获取某单只股票异动列表，且无宏策略过滤，直接返回！
    # 彻底杜绝监控小窗口高频刷新时对全市场 5000+ 股票进行 TDX/Sina 大表 merge 与内存膨胀！
    if stock_code and not (h_enabled and h_query):
        return temp_df

    # === 6) Data Enrichment (Merge TDX & Sina) with Caching ===
    # [🚀 修复] 智能行情增强策略：
    # 1. 衔接模式 (Enrich)：只要加载的是“最新交易日”的存档，就执行增强逻辑，以补齐 TDX/Sina 等完整指标列。
    # 2. 纯历史模式 (Bypass)：如果是较早之前的存档（非最新交易日），则绕过增强，防止数据污染。
    
    do_enrich = True
    if selected_date is not None:
        do_enrich = False # 默认历史模式不增强
        try:
            # 获取系统认定的最新交易日（可能是今天，也可能是上一个周五）
            latest_td = _get_latest_trade_day()
            if selected_date == latest_td:
                do_enrich = True
        except Exception: 
            # 兜底：如果日期计算失败，且确实等于今天，也允许增强
            if selected_date == get_today():
                do_enrich = True

    if not do_enrich:
        logger.info(f"📊 历史回溯模式: 使用存档数据 [{selected_date}]，绕过实时增强层。")
        # 补齐字段映射，确保存档模式下 QueryEngine 能够工作
        if not temp_df.empty:
            mapping = {'价格': 'close', '现价': 'close', '涨幅': 'pct', '量': 'volume', '成交额': 'turnover'}
            for cn, en in mapping.items():
                if cn in temp_df.columns and en not in temp_df.columns:
                    temp_df[en] = temp_df[cn]
            # 进一步补齐缺少的核心字段，以防止 QueryEngine 条件过滤因字段缺失崩溃
            for col in ['open', 'high', 'low', 'close', 'volume']:
                if col not in temp_df.columns:
                    if col == 'close' and '价格' in temp_df.columns:
                        temp_df['close'] = temp_df['价格']
                    elif col in ['open', 'high', 'low'] and 'close' in temp_df.columns:
                        temp_df[col] = temp_df['close']
                    elif col == 'volume' and '量' in temp_df.columns:
                        temp_df['volume'] = temp_df['量']
                    else:
                        import numpy as np
                        temp_df[col] = np.nan
    else:
        global _global_enriched_cache, _last_cache_realdatadf_id, _last_cache_sina_ts
        global realdatadf, sina_data_df, sina_data_last_updated_time, GLOBAL_TOP_ALL
        
        use_fallback = True
        if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty:
            enriched = GLOBAL_TOP_ALL.copy()
            if '代码' not in enriched.columns:
                enriched['代码'] = enriched.index.astype(str).str.zfill(6)
            _global_enriched_cache = enriched
            _last_cache_realdatadf_id = id(realdatadf)
            _last_cache_sina_ts = sina_data_last_updated_time
            use_fallback = False

        if use_fallback:
            # 判定是否需要更新缓存
            current_realdatadf_id = id(realdatadf)
            current_sina_ts = sina_data_last_updated_time
            need_refresh_cache = (
                _global_enriched_cache is None or 
                current_realdatadf_id != _last_cache_realdatadf_id or 
                current_sina_ts != _last_cache_sina_ts
            )
        else:
            need_refresh_cache = False
        
        if need_refresh_cache:
            # 1. 基础框架 (从 realdatadf 克隆)
            enriched = realdatadf.copy()
            
            # [🚀 修复] 确保 '代码' 存在，否则 merge 会 KeyError: '代码'
            if not enriched.empty and '代码' in enriched.columns:
                # 2. TDX Data (Historical Daily OHLC)
                tdx_df = _get_tdx_data_df()
                if tdx_df is not None and not tdx_df.empty:
                    enriched = enriched.merge(tdx_df, left_on='代码', right_index=True, how='left')
                    
                # 3. Sina Data (Real-time OHLC)
                sina_df = _get_sina_data_realtime()
                if sina_df is not None and not sina_df.empty:
                    mapping = {'现价': 'close', '开盘': 'open', '最高': 'high', '最低': 'low', '成交量': 'volume', '成交额': 'turnover'}
                    for cn, en in mapping.items():
                        if cn in sina_df.columns and en not in sina_df.columns:
                            sina_df[en] = sina_df[cn]
                    enriched = enriched.merge(sina_df, left_on='代码', right_index=True, how='left', suffixes=('', '_sina'))
            else:
                if not enriched.empty:
                    logger.warning(f"⚠️ _get_stock_changes: realdatadf 缺少 '代码' 列")
                _global_enriched_cache = None 
                _last_cache_realdatadf_id = None
                return temp_df
            
            # 4. 补齐核心列
            for c in ['open', 'high', 'low', 'close', 'volume']:
                if c in enriched.columns:
                    s_col = f"{c}_sina"
                    if s_col in enriched.columns:
                        enriched[c] = enriched[s_col].fillna(enriched[c] if c in enriched.columns else np.nan)

            _global_enriched_cache = enriched
            _last_cache_realdatadf_id = current_realdatadf_id
            _last_cache_sina_ts = current_sina_ts

        # 从缓存中提取并合并行情列
        if temp_df is not None and _global_enriched_cache is not None and not _global_enriched_cache.empty:
            if '代码' in _global_enriched_cache.columns and '代码' in temp_df.columns:
                # 剔除 _global_enriched_cache 中与 temp_df 重名且不需要保留的重复列（代码除外），防止合并冲突
                cols_to_use = _global_enriched_cache.columns.difference(
                    temp_df.columns.difference(['代码'])
                )
                right_df = _global_enriched_cache[cols_to_use].copy()
                # [🚀 修复] 统一两边的'代码'列为 6 位字符串格式，彻底杜绝 int64 与 object 冲突导致的 ValueError
                try:
                    temp_df['代码'] = temp_df['代码'].astype(str).str.zfill(6)
                    right_df['代码'] = right_df['代码'].astype(str).str.zfill(6)
                except Exception:
                    pass
                # 合并最新的行情列到异动列表中，保留 temp_df 所有的异动事件列（时间、事件、相关信息等）
                temp_df = temp_df.merge(right_df, on='代码', how='left')
            else:
                logger.warning("_get_stock_changes: 缓存或temp_df中缺少 '代码' 列")
    
    # 彻底确保所有策略常用指标列都存在于 DataFrame 中以防御 PandasQueryEngine 的未定义报错
    if temp_df is not None and not temp_df.empty:
        import numpy as np
        # 如果有些列如 close、pct 不存在，先尝试映射或补充默认值
        if 'close' not in temp_df.columns:
            if '价格' in temp_df.columns: temp_df['close'] = temp_df['价格']
            elif '现价' in temp_df.columns: temp_df['close'] = temp_df['现价']
            else: temp_df['close'] = np.nan
        if 'pct' not in temp_df.columns:
            if '涨幅' in temp_df.columns: temp_df['pct'] = temp_df['涨幅']
            else: temp_df['pct'] = np.nan
            
        required_cols = ['high4', 'dff', 'dff2', 'dff3', 'Rank', 'open', 'high', 'low', 'volume']
        for col in required_cols:
            if col not in temp_df.columns:
                if col == 'Rank':
                    temp_df[col] = 999  # Rank 默认大值，代表靠后
                elif col in ['dff', 'dff2', 'dff3']:
                    temp_df[col] = 0.0  # dff 默认 0.0
                elif col in ['open', 'high', 'low'] and 'close' in temp_df.columns:
                    temp_df[col] = temp_df['close'] # 用 close 填充 OHLC
                else:
                    temp_df[col] = np.nan

    # === 7) History Strategy Filter ===
    # 注意：在子线程中调用 tk.Variable.get() 会触发 RuntimeError
    # 优先使用传入的参数
    global history_filter_enabled, history_filter_var
    
    # 判定最终使用的 enabled 状态
    final_enabled = False
    if h_enabled is not None:
        final_enabled = h_enabled
    elif history_filter_enabled:
        try:
            import threading
            if threading.current_thread() is threading.main_thread():
                final_enabled = history_filter_enabled.get()
            else:
                final_enabled = False # 子线程非法调用，且没传参数
        except Exception:
            final_enabled = False 
            
    if final_enabled:
        # 判定最终使用的 query 字符串
        final_query = ""
        if h_query is not None:
            final_query = h_query
        elif history_filter_var:
            try:
                # 最后的防线：如果还是没传，且在主线程，才调用 get()
                import threading
                if threading.current_thread() is threading.main_thread():
                    final_query = history_filter_var.get()
                else:
                    final_query = ""
            except Exception:
                final_query = ""

        query_str = final_query
        if query_str:
            # [🚀 修复] 宏观查询逻辑：支持 "备注 | [Hit: N] | 逻辑" 格式 (提取最后一段作为 query)
            if ' | ' in query_str:
                parts = query_str.split(' | ')
                actual_query = parts[-1].strip()
                # 校验是否为有效的逻辑表达式，如果不是（比如只有备注），则可能格式不符，保持原样
                if not any(op in actual_query.lower() for op in ['>', '<', '=', '&', '|', 'and', 'or', 'close', 'pct', 'score']):
                    actual_query = query_str
            else:
                actual_query = query_str

            # 2. 移除可能残留在 actual_query 中的 [Hit: N] 标签 (无论在何处)
            if '[Hit:' in actual_query:
                import re
                actual_query = re.sub(r'\s*\[Hit:\s*\d+\]\s*', '', actual_query).strip()
            
            # 3. 处理 "【备注】  逻辑" 格式
            if '】' in actual_query:
                parts = actual_query.split('】', 1)
                p2 = parts[1].strip()
                if any(op in p2.lower() for op in ['>', '<', '=', '&', '|', 'and', 'or', 'close', 'pct', 'score']):
                    actual_query = p2
            
            query_str = actual_query
            logger.info(f"🔍 Final Query String: {query_str}")
            
            # Apply filter using query_engine
            try:
                from query_engine_util import query_engine
                temp_df = query_engine.execute(temp_df, actual_query)
            except Exception as e:
                logger.error(f"History filter failed for [{actual_query}]: {e}")

    return temp_df
       
    

def build_hma_and_trendscore_local(
    df,
    close_col='close',
    ma_map=None,
    strong_cols=None,
    win_col='win',
    max_days=9,
    lastv_prefix='lastv',
    invalid_val=-101.0,
    status_callback=None
):
    """
    本地实现的 build_hma_and_trendscore，解耦外部 data_utils 依赖，确保打包后 rank 计算正常。
    """
    n = len(df)
    if n == 0:
        df['Rank'] = pd.Series(dtype=int)
        return df

    if ma_map is None:
        ma_map = {5: 'ma5d', 10: 'ma10d', 20: 'ma20d', 60: 'ma60d'}
    if strong_cols is None:
        strong_cols = ['sum_perc', 'slope', 'vol_ratio', 'power_idx']

    # ---------- 1️⃣ HMA & TrendS ----------
    close = df[close_col].values.astype('float32')
    score = np.zeros(n, dtype='float32')
    weight_sum = 0.0
    weights = {5: 0.35, 10: 0.30, 20: 0.20, 60: 0.15}

    for period, ma_col in ma_map.items():
        hma_col = f'Hma{period}d'
        if ma_col not in df.columns:
            df[hma_col] = invalid_val
            continue

        ma = df[ma_col].values.astype('float32')
        valid = ma > 0
        hma = np.full(n, invalid_val, dtype='float32')
        hma[valid] = (close[valid] - ma[valid]) / (ma[valid] + 0.01) * 100
        df[hma_col] = np.round(hma, 1)

        w = weights.get(period, 0)
        if w > 0:
            score[valid] += np.clip(hma[valid], -10, 10) * w
            weight_sum += w

    if weight_sum > 0:
        trend = (score / weight_sum + 10) * 5
        df['TrendS'] = np.clip(trend, 0, 100).round(1)
    else:
        df['TrendS'] = 0.0

    # ---------- 2️⃣ 强势因子 ----------
    strong_score = np.zeros(n, dtype='float32')
    for col in strong_cols:
        if col in df.columns:
            arr = df[col].fillna(0).values.astype('float32')
            arr_ptp = np.ptp(arr)
            if arr_ptp > 0:
                arr = (arr - arr.min()) / arr_ptp
            else:
                arr = np.zeros(n, dtype='float32')
            strong_score += arr
    strong_score /= max(1, len([c for c in strong_cols if c in df.columns]))

    # ---------- 3️⃣ 连阳加权 ----------
    if win_col in df.columns:
        win_vals = df[win_col].fillna(0).astype('float32')
    else:
        win_vals = np.zeros(n, dtype='float32')

    # ---------- 4️⃣ 最近 N 天成交量因子 ----------
    # 模拟 get_status 逻辑
    has_status = False
    if status_callback is not None:
        if hasattr(status_callback, "value"):
            has_status = int(status_callback.value) > 0
        elif callable(status_callback):
            try:
                has_status = int(status_callback()) > 0
            except Exception:
                has_status = False
        else:
            has_status = bool(status_callback)

    if has_status:
        vol_cols = [f'{lastv_prefix}{i}d' for i in range(1, max_days + 1)]
        vol_cols = [c for c in vol_cols if c in df.columns]

        if vol_cols:
            vol_arr = df[vol_cols].fillna(0).values.astype('float32')
            vol_max = np.log1p(vol_arr.max(axis=1))
            vol_mean = vol_arr.mean(axis=1)
            vol_ratio = np.clip(vol_arr[:, 0] / (vol_mean + 1e-6), 0.5, 5.0)
            vol_continuity = (vol_arr > vol_mean[:, None]).sum(axis=1) / vol_arr.shape[1]
            volume_factor = vol_max * vol_ratio * (1 + vol_continuity)
        else:
            volume_factor = np.zeros(n, dtype='float32')
        sort_score = df['TrendS'].values * 1000 + strong_score * 10 + win_vals * 1.0 + volume_factor * 50
    else:
        sort_score = df['TrendS'].values * 1000 + strong_score * 10 + win_vals * 1.0

    df['Rank'] = (-sort_score).argsort().argsort() + 1

    # ---------- 5️⃣ 最后统一格式化 .1f ----------
    for col in ['Hma5d', 'Hma10d', 'Hma20d', 'Hma60d', 'TrendS']:
        if col in df.columns:
            df[col] = df[col].apply(lambda x: f"{x:.1f}" if pd.notna(x) else "")

    return df


def fast_insert(tree, dataframe):
    global viewdf
    if dataframe is not None and not dataframe.empty:
        # [🚀 彻底修复 SettingWithCopyWarning] 强制断开切片引用副本
        dataframe = dataframe.copy()
        # 批量插入
        if 'count' in dataframe.columns and dataframe[dataframe['count'] > 0].empty:
            logger.info(f'fast_insert:count retry process_full_dataframe:{dataframe[:1]}')
            dataframe = process_full_dataframe(dataframe) 

        # 1. 确定当前 Tree 实例所使用的 columns
        try:
            tree_cols = tree["columns"]
        except Exception:
            tree_cols = ('时间', '代码', '名称', 'count', '异动类型', '涨幅', '价格', '量')

        # 2. 识别需要从 tdx_df 提取的定制列 (不在 dataframe 中，或者表头的 '量' 列需要从 TDX/Sina 行情增强为真正的量比)
        tdx_cols_to_fetch = []
        for col in tree_cols:
            if col != '异动类型':
                if col not in dataframe.columns or col == '量':
                    tdx_cols_to_fetch.append(col)

        # 3. 预先获取 tdx_df 并合并实时行情计算 dff, dff2, rank
        tdx_df = None
        tdx_col_mappings = {}
        if tdx_cols_to_fetch:
            try:
                base_tdx = _get_tdx_data_df()
                # 动态获取全量实时数据 DataFrame
                sina_df = _get_sina_data_realtime(None)
                
                if base_tdx is not None and not base_tdx.empty and sina_df is not None and not sina_df.empty:
                    # 确保索引唯一并转换为字符串
                    base_tdx.index = base_tdx.index.astype(str)
                    base_tdx = base_tdx[~base_tdx.index.duplicated(keep='first')]
                    
                    sina_df.index = sina_df.index.astype(str)
                    sina_df = sina_df[~sina_df.index.duplicated(keep='first')]
                    
                    # 展平 MultiIndex 列
                    top_all = base_tdx.copy()
                    if isinstance(top_all.columns, pd.MultiIndex):
                        new_cols = []
                        for col in top_all.columns:
                            if col[1]:
                                new_cols.append(col[1])
                            else:
                                new_cols.append(col[0])
                        top_all.columns = new_cols
                    
                    # 用 SINA 实时的列覆盖静态的列
                    conflict_cols = [c for c in sina_df.columns if c in top_all.columns]
                    if conflict_cols:
                        top_all = top_all.drop(columns=conflict_cols, errors='ignore')
                    
                    # 合并成 top_all
                    top_all = top_all.join(sina_df, how='inner')
                    
                    # ----------------- 计算 dff, dff2, dff3 -----------------
                    now_time = get_now_time_int()
                    
                    if 'lastbuy' in top_all.columns and 'llastp' in top_all.columns:
                        lastbuy_safe = top_all['lastbuy'].mask(top_all['lastbuy'] == 0, top_all['llastp'])
                    elif 'llastp' in top_all.columns:
                        lastbuy_safe = top_all['llastp']
                    else:
                        lastbuy_safe = 0
                        
                    if 'buy' not in top_all.columns and 'close' in top_all.columns:
                        top_all['buy'] = top_all['close']
                    elif 'buy' not in top_all.columns:
                        top_all['buy'] = 0
                        
                    if 'llastp' in top_all.columns:
                        llastp_val = top_all['llastp']
                    else:
                        llastp_val = 1.0
                        
                    llow_val = top_all['llow'] if 'llow' in top_all.columns else llastp_val
                    minclose_val = top_all['minclose'] if 'minclose' in top_all.columns else llastp_val
                    
                    if get_trade_date_status():
                        if 'lastbuy' in top_all.columns:
                            if 915 < now_time < 930:
                                top_all['dff'] = ((top_all['buy'] - llastp_val) / llastp_val * 100).round(1)
                                top_all['dff3'] = ((top_all['buy'] - minclose_val) / minclose_val * 100).round(1)
                                top_all['dff2'] = ((top_all['buy'] - llow_val) / llow_val * 100).round(1)
                            elif 926 < now_time < 1455:
                                top_all['dff'] = ((top_all['buy'] - lastbuy_safe) / lastbuy_safe * 100).round(1)
                                top_all['dff3'] = ((top_all['buy'] - minclose_val) / minclose_val * 100).round(1)
                                top_all['dff2'] = ((top_all['buy'] - llow_val) / llow_val * 100).round(1)
                            else:
                                top_all['dff'] = ((top_all['buy'] - lastbuy_safe) / lastbuy_safe * 100).round(1)
                                top_all['dff3'] = ((top_all['buy'] - minclose_val) / minclose_val * 100).round(1)
                                top_all['dff2'] = ((top_all['buy'] - llow_val) / llow_val * 100).round(1)
                        else:
                            top_all['dff'] = ((top_all['buy'] - llastp_val) / llastp_val * 100).round(1)
                            top_all['dff3'] = ((top_all['buy'] - minclose_val) / minclose_val * 100).round(1)
                            top_all['dff2'] = ((top_all['buy'] - llow_val) / llow_val * 100).round(1)
                    else:
                        top_all['dff'] = ((top_all['buy'] - llastp_val) / llastp_val * 100).round(1)
                        top_all['dff3'] = ((top_all['buy'] - minclose_val) / minclose_val * 100).round(1)
                        top_all['dff2'] = ((top_all['buy'] - llow_val) / llow_val * 100).round(1)
                        
                    top_all['dff'].replace([np.inf, -np.inf], np.nan, inplace=True)
                    top_all['dff'].fillna(0, inplace=True)
                    # [🚀 核心修复] 防御无有效现价股票计算出 -100.0% 的伪数据
                    if 'buy' in top_all.columns:
                        invalid_mask = (pd.to_numeric(top_all['buy'], errors='coerce').fillna(0) <= 0)
                        for dcol in ('dff', 'dff2', 'dff3'):
                            if dcol in top_all.columns:
                                top_all.loc[invalid_mask, dcol] = 0.0
                    
                    # ----------------- 计算实时量比 vol_ratio -----------------
                    try:
                        if 'vol_ratio' not in top_all.columns:
                            v_col = next((c for c in ['volume', 'vol', '成交量'] if c in top_all.columns), None)
                            l6_col = next((c for c in ['last6vol'] if c in top_all.columns), None)
                            if v_col and l6_col:
                                l6v = pd.to_numeric(top_all[l6_col], errors='coerce').where(lambda v: v > 0)
                                v_now = pd.to_numeric(top_all[v_col], errors='coerce')
                                top_all['vol_ratio'] = (v_now.where(v_now >= 0) / l6v).replace([np.inf, -np.inf], np.nan).round(1)
                            else:
                                top_all['vol_ratio'] = np.nan
                        else:
                            top_all['vol_ratio'] = pd.to_numeric(top_all['vol_ratio'], errors='coerce').replace([np.inf, -np.inf], np.nan).where(lambda v: v >= 0).round(1)
                    except Exception as e_vr:
                        logger.debug(f"计算 vol_ratio 失败: {e_vr}")

                    # ----------------- 计算 Rank -----------------
                    try:
                        top_all = build_hma_and_trendscore_local(top_all)
                    except Exception as e:
                        logger.error(f"调用 build_hma_and_trendscore_local 排序失败: {e}")
                        
                    tdx_df = top_all
                    global GLOBAL_TOP_ALL
                    GLOBAL_TOP_ALL = top_all.copy() if top_all is not None else None
                else:
                    tdx_df = base_tdx
                    
                if tdx_df is not None and not tdx_df.empty:
                    # 建立不区分大小写的列名映射
                    for target_col in tdx_cols_to_fetch:
                        if target_col == '量':
                            # [🚀 核心修复] 优先将表头的“量”映射为真实的量比指标 (vol_ratio)
                            match_vr = next((c for c in ['vol_ratio', 'volume_ratio', '量比'] if c in tdx_df.columns), None)
                            if match_vr:
                                tdx_col_mappings['量'] = match_vr
                                continue
                        target_lower = target_col.lower()
                        for c in tdx_df.columns:
                            if str(c).lower() == target_lower:
                                tdx_col_mappings[target_col] = c
                                break
            except Exception as e:
                logger.error(f"加载定制化 TDX 数据失败: {e}")

        # 原始异动成交量与量比单位不同，缺失行情时显示空值。
        if '量' in tree_cols:
            dataframe.loc[:, '量'] = ''

        # 3.5 将计算得到的自定义指标写回原 dataframe 容器中（用于界面点击表头排序防 KeyError）
        if tdx_df is not None and not tdx_df.empty and '代码' in dataframe.columns:
            codes_str = dataframe['代码'].astype(str).str.zfill(6)
            for target_col in tdx_cols_to_fetch:
                tdx_real_col = tdx_col_mappings.get(target_col)
                if tdx_real_col and tdx_real_col in tdx_df.columns:
                    mapped_series = codes_str.map(tdx_df[tdx_real_col])
                    if target_col == '量':
                        mapped_num = pd.to_numeric(mapped_series, errors='coerce').replace([np.inf, -np.inf], np.nan)
                        dataframe.loc[:, '量'] = mapped_num.where(mapped_num >= 0).round(1).fillna('')
                    else:
                        dataframe.loc[:, target_col] = mapped_series.fillna("")

        # [🚀 核心修复] 在指标补齐后，立即自动应用当前生效的主表格排序列与顺序 (例如 rank, 涨幅, dff 等)
        try:
            active_col = current_table_sort.get("col") or load_main_table_sort().get("col")
            if active_col:
                if current_table_sort.get("col"):
                    active_asc = current_table_sort.get("ascending", True)
                else:
                    active_asc = load_main_table_sort().get("ascending", True)
                dataframe = apply_sort_to_dataframe(dataframe, active_col, ascending=active_asc)
        except Exception as e_sort_fast:
            logger.debug(f"fast_insert 自动恢复持久化排序失败: {e_sort_fast}")

        # 同步更新全局 viewdf，确保包含所有指标列与排序状态
        global viewdf
        viewdf = dataframe.copy()

        # 4. 转换并批量插入数据
        df_cols_avail = dataframe.columns.tolist()
        for row in dataframe.itertuples(index=False):
            row_dict = dict(zip(df_cols_avail, row))
            row_values = []
            code = row_dict.get('代码', '')

            for col in tree_cols:
                if col in row_dict:
                    row_values.append(str(row_dict[col]))
                elif col == '异动类型':
                    val = row_dict.get('板块', row_dict.get('异动类型', ''))
                    row_values.append(str(val))
                elif col in tdx_col_mappings:
                    tdx_real_col = tdx_col_mappings[col]
                    val = ""
                    if tdx_df is not None and not tdx_df.empty:
                        cleaned_code = str(code).zfill(6)
                        if cleaned_code in tdx_df.index:
                            try:
                                tdx_row = tdx_df.loc[cleaned_code]
                                if isinstance(tdx_row, pd.DataFrame):
                                    tdx_row = tdx_row.iloc[0]
                                val = str(tdx_row[tdx_real_col])
                            except Exception:
                                pass
                    row_values.append(val)
                else:
                    row_values.append("")

            tree.tk.call(tree, "insert", "", "end", "-values", row_values)

        if dataframe is not None:
            status_var.set(f"已加载 {len(dataframe)} 条记录 | 更新于: {time.strftime('%H:%M:%S')}")
        else:
            status_var.set("无数据")
            tree.insert("", "end", values=("无数据", "", "", "", ""))
        # 强制刷新一次
        tree.update_idletasks()
        
        # 无论是否进行了提取合并，均在 fast_insert 退出前强行将最新的 dataframe 写回全局 viewdf
        if dataframe is not None:
            viewdf = dataframe.copy()



def get_monitor_next_delay_ms():
    """根据当前时间计算监控窗口的下一次刷新延时（毫秒）"""
    now = datetime.now()
    next_execution_time = get_next_weekday_time(9, 25)
    delay_ms = int((next_execution_time - now).total_seconds() * 1000)

    if get_work_time() or (get_day_is_trade_day() and 1130 < get_now_time_int() < 1300):
        if not 1130 < get_now_time_int() < 1300:
            delay_ms = 180000 if _is_low_power_mode() else 30000
        else:
            delay_ms = int(minutes_to_time(1300)) * 60 * 1000
    
    return delay_ms


def schedule_monitor_next_refresh(delay_ms, tree, window_info, item_id):
    """在全局注册并安排下一次监控刷新任务"""
    global refresh_registry
    key = (id(tree), id(window_info), item_id)
    now = time.time()
    reg = refresh_registry.setdefault(key, {"after_id": None, "execute_at": 0})

    # 如果已有任务且还没到期，直接返回
    if reg["execute_at"] > now:
        return

    execute_at = now + delay_ms / 1000
    reg["execute_at"] = execute_at

    # 取消旧任务
    if reg["after_id"]:
        try:
            tree.after_cancel(reg["after_id"])
        except Exception:
            pass

    # 安排下一次刷新
    def task():
        try:
            refresh_stock_data(window_info, tree, item_id)
        finally:
            reg["after_id"] = None
            reg["execute_at"] = 0

    reg["after_id"] = tree.after(delay_ms, task)

    # 打印日志并尝试更新状态栏
    try:
        stock_info = window_info['stock_info']
        stock_code = stock_info[0]
        stock_name = stock_info[1]
        
        if get_work_time() or (get_day_is_trade_day() and 1130 < get_now_time_int() < 1300):
            if not 1130 < get_now_time_int() < 1300:
                logger.debug(f'update_monitor_tree 交易时段刷新 {stock_code} {stock_name} :{format_next_time(delay_ms)}')
            else:
                logger.info(f'update_monitor_tree 非交易刷新 {stock_code} {stock_name} :{format_next_time(delay_ms)}')
        else:
            logger.info(f'update_monitor_tree 次日刷新 {stock_code} {stock_name} :{format_next_time(delay_ms)}')
            
        if 'status_label2' in globals() and status_label2.winfo_exists():
            status_label2.config(text=f"monitor刷新 {format_next_time(delay_ms)}")
    except Exception:
        pass


def refresh_stock_data(window_info, tree, item_id,debug=False):
    """提交后台任务"""
    stock_code = window_info['stock_info'][0]
    
    # === [FIX] 在主线程中提前获取 Tk 变量，避免子线程 RuntimeError ===
    global history_filter_enabled, history_filter_var
    h_enabled = history_filter_enabled.get() if history_filter_enabled else False
    h_query = history_filter_var.get() if history_filter_var else ""

    def task():
        try:
            # 传递捕获的变量值
            data = _get_stock_changes(None, stock_code, h_enabled=h_enabled, h_query=h_query)
            if debug:
                logger.info(f"refresh_stock_data data : {data}")
            result_queue.put(("data", data, tree, window_info, item_id))
        except Exception as e:
            import traceback
            logger.error(f"refresh_stock_data task error:\n{traceback.format_exc()}")
            result_queue.put(("error", e, tree, window_info, item_id))
            
    # 使用线程池替代 raw thread，防止并发重入踩内存
    worker_pool.submit(task)


def handle_error(payload, tree, window_info, item_id):
    """处理后台线程或消息队列中的错误（更强壮版本）"""
    logger.info(f"⚠️ 异步任务出错: {payload!r}")

    # ===== ① payload 是真正的异常对象 =====
    if isinstance(payload, BaseException):
        logger.error("异常类型: %s", type(payload).__name__)
        traceback.print_exception(type(payload), payload, payload.__traceback__)
    # ===== ② payload 不是异常对象 =====
    else:
        logger.error("⚠️ payload 不是异常对象，类型: %s", type(payload))
        logger.error("⚠️ payload 内容: %r", payload)

        # ===== ③ payload 是 dict → 尝试提取内部错误 =====
        if isinstance(payload, dict):
            error_fields = ["error", "exception", "exc", "msg", "message", "detail"]
            for key in error_fields:
                if key in payload:
                    logger.error("⚠️ payload[%s] = %r", key, payload[key])
                    inner = payload[key]
                    if isinstance(inner, BaseException):
                        traceback.print_exception(type(inner), inner, inner.__traceback__)

    # === [🚀 修复] 无论成功还是失败，都必须继续调度下一次刷新，确保刷新链不断 ===
    key = (id(tree), id(window_info), item_id)
    if key not in refresh_registry:
        refresh_registry[key] = {"after_id": None, "execute_at": 0}
    
    delay_ms = get_monitor_next_delay_ms()
    schedule_monitor_next_refresh(delay_ms, tree, window_info, item_id)


def process_queue(window):
    global last_update_time, message_cache
    global refresh_registry
    # 1. 收集队列中所有消息
    while True:
        try:
            msg = result_queue.get_nowait()
            message_cache.append(msg)
        except queue.Empty:
            break

    now = time.time()
    # 2. 如果达到更新间隔，批量处理缓存
    should_process = (now - last_update_time >= UPDATE_INTERVAL)
    
    # [🚀 增强] 若有监控窗口正处于加载中(loading)或数据为空，为了避免用户长时间等待，应当即时刷新，不受 UPDATE_INTERVAL 限制
    if message_cache and not should_process:
        has_loading_or_empty = False
        for msg_type, payload, tree, window_info, item_id in message_cache:
            try:
                if tree and tree.winfo_exists():
                    children = tree.get_children()
                    if not children:
                        has_loading_or_empty = True
                        break
                    else:
                        first_val = tree.item(children[0], "values")
                        if first_val and first_val[0] in ("加载ing...", "loading"):
                            has_loading_or_empty = True
                            break
            except Exception:
                pass
        if has_loading_or_empty:
            should_process = True

    if message_cache and should_process:
        for msg_type, payload, tree, window_info, item_id in message_cache:
            if msg_type == "data":
                update_monitor_tree(payload, tree, window_info, item_id)
            elif msg_type == "error":
                handle_error(payload, tree, window_info, item_id)

        message_cache.clear()
        last_update_time = now

    # 3. 定时再次轮询（低功耗且无待处理消息时放宽至 5s，降低 Tk 定时器唤醒）
    next_poll_ms = 5000 if (_is_low_power_mode() and not message_cache) else 500
    window.after(next_poll_ms, lambda: process_queue(window))


def parse_datetime(dt_str):
    """
    自动识别带日期或仅时分秒的字符串
    """
    try:
        # 尝试完整日期时间
        return datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            # 尝试仅时分秒，返回今天日期拼接
            today = datetime.today().strftime("%Y-%m-%d")
            return datetime.strptime(f"{today} {dt_str}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise ValueError(f"无法解析时间: {dt_str}")

def format_time(dt_val):
    """
    解析日期时间或仅时间字符串，统一返回 H:M:S 格式。
    增加了对 Pandas Series 的兼容性保护。
    """
    if dt_val is None or pd.isna(dt_val):
        return "--:--:--"
        
    # 如果误传了 Series，取第一个值
    if hasattr(dt_val, 'iloc') and not isinstance(dt_val, (str, bytes)):
        try:
            dt_val = dt_val.iloc[0]
        except Exception:
            pass

    dt_str = str(dt_val).strip()
    try:
        # 尝试完整日期时间
        if len(dt_str) > 8:
            dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
        else:
            # 尝试仅时分秒
            dt = datetime.strptime(dt_str, "%H:%M:%S")
        return dt.strftime("%H:%M:%S")
    except Exception:
        # 兜底返回，防止崩溃
        if len(dt_str) >= 8:
            potential_time = dt_str[-8:]
            if ":" in potential_time:
                return potential_time
        return dt_str


def insert_placeholder(tree, text="loading"):
    tree.delete(*tree.get_children())
    tree.insert("", "end", values=(text, "", "", "", ""))


# ---------------------------
# 主线程 UI 更新函数
# ---------------------------
def update_monitor_tree(data, tree, window_info, item_id):
    """更新子窗口的 Treeview"""
    global start_init,refresh_registry

    stock_info = window_info['stock_info']
    stock_code, stock_name, *rest = stock_info
    window = window_info['toplevel']


    def update_latest_row(new_row):
        children = tree.get_children()
        # 删除占位符行
        # 将 new_row 全部转成字符串，确保与 Treeview 的 values 类型一致
        new_row_str = tuple(str(x) for x in new_row)
        for item in children:
            vals = tree.item(item, "values")
            if vals and vals[0] in ("加载ing...", "loading"):  # 可根据占位符调整
                tree.delete(item)
        # 插入到最上面一行
        # Tree 有值，检查第一行是否相同
        first = tree.get_children()
        if first:
            first_values = tree.item(first[0], "values")
            if tuple(first_values) == new_row_str:
                return  # 重复则不插入
        tree.insert("", 0, values=new_row)


    if not window or not window.winfo_exists():
        return  # 窗口已关闭

    key = (id(tree), id(window_info), item_id)
    # 如果已经有刷新任务在调度中，就不再创建新的
    if key not in refresh_registry:
        refresh_registry[key] = {"after_id": None , "execute_at": 0 }

    dd  = _get_sina_data_realtime(stock_code)
    price,percent,amount = 0,0,0
    if dd is not None:
        price = getattr(dd, 'close', 0)
        # [🚀 修复] 增加对 dd.llastp 的非零检查，防止 RuntimeWarning: invalid value encountered in double_scalars
        llastp = getattr(dd, 'llastp', 0)
        if llastp != 0 and pd.notna(llastp):
            percent = round((price - llastp) / llastp * 100, 1)
        else:
            percent = 0
            
        turnover = getattr(dd, 'turnover', 0)
        amount = round(turnover/100/10000/100, 1) if pd.notna(turnover) else 0


    if data is not None and not data.empty:
        # 只保留当前股票
        data = data[data['代码'] == stock_code].set_index('时间').reset_index()
        if '涨幅' not in data.columns:
            data = process_full_dataframe(data)
        if not get_work_time():
            if dd is not None:
                logger.info(f'line 2921 sina_data:{stock_code}, {price},{percent},{amount}')
                check_alert(stock_code, price,percent,amount)
            else:
                _data = data[data['量'] > 0 ]
                if _data is not None and not _data.empty:   
                    check_alert(stock_code, _data[:1]['价格'].values[0], _data[:1]['涨幅'].values[0], _data[:1]['量'].values[0])
        else:
            if dd is not None:
                # logger.info(f'line 2929 sina_data:{stock_code}, {price},{percent},{amount}')
                check_alert(stock_code, price,percent,amount)
            else:
                check_alert(stock_code, data[:1]['价格'].values[0], data[:1]['涨幅'].values[0], data[:1]['量'].values[0])
        
        data = data[['时间', '板块', '涨幅', '价格', '量']]
        tree.delete(*tree.get_children())
        for _, row in data.iterrows():
            tree.insert("", "end", values=list(row))

        if dd is not None:
            time_str = format_time(dd.ticktime)
            row = [time_str,"新浪" , percent ,price,amount]
            update_latest_row(row)

    else:
        if dd is not None:
            # 虽然没有历史/今日异动数据，但有新浪实时数据，清空 loading 占位符并填入新浪数据
            tree.delete(*tree.get_children())
            time_str = format_time(getattr(dd, 'ticktime', ''))
            row = [time_str, "新浪", percent, price, amount]
            tree.insert("", "end", values=row)
            
            # 同时触发报警规则校验
            if not get_work_time():
                logger.info(f'update_monitor_tree (no changes) sina_data:{stock_code}, {price},{percent},{amount}')
            check_alert(stock_code, price, percent, amount)
        else:
            insert_placeholder(tree)

    # 统一调度下一次刷新任务
    delay_ms = get_monitor_next_delay_ms()
    schedule_monitor_next_refresh(delay_ms, tree, window_info, item_id)

# --- 主窗口逻辑 ---  (lag)
def add_selected_stock():
    """添加选中的股票到监控窗口"""
    try:
        selected_item = tree.selection()
        if selected_item:
            stock_info = tree.item(selected_item, 'values')
            stock_code = stock_info[1]
            stock_name = stock_info[2]
            stock_code = stock_code.zfill(6)
            send_to_tdx(stock_code)

            # 1. 推送代码到输入框
            # code_entry.delete(0, tk.END)
            # code_entry.insert(0, stock_code)
            if link_code_var and link_code_var.get():
                safe_set_stock_code(code_entry, stock_code)

            logger.info(f"选中监控股票代码: {stock_code}")
        else:
            messagebox.showwarning("警告", "请选择一个股票代码。")
            return


        if stock_code in monitor_windows.keys():
            messagebox.showwarning("警告", f"{stock_code} 的监控窗口已打开。")
            return

        monitor_win = create_monitor_window(stock_info)
        monitor_windows[stock_code] = monitor_win

    except IndexError:
        messagebox.showwarning("警告", "请选择一个股票代码。")

def add_code_to_file_tree():
    try:
        selected_item = tree.selection()
        if not selected_item:
            toast_message(root, "未选中任何股票")
            return

        stock_info = tree.item(selected_item, "values")
        if not stock_info:
            toast_message(root, "无法获取选中行数据")
            return

        # 假设 tree 列顺序：[时间, 代码, 名称, ...]
        stock_code = str(stock_info[1]).strip().zfill(6)
        stock_name = str(stock_info[2]).strip()

        added = add_code_to_file(stock_code)

        if added:
            toast_message(root, f"已添加: {stock_code} {stock_name}")
        else:
            toast_message(root, f"已存在: {stock_code} {stock_name}")

    except Exception as e:
        toast_message(root, f"添加失败: {e}")
        logger.exception("add_code_to_file_tree 失败")


# --- 主窗口逻辑 ---  (lag)
def add_selected_stock_popup_window():
    """添加选中的股票到监控窗口"""
    try:
        selected_item = tree.selection()
        if selected_item:
            stock_info = tree.item(selected_item, 'values')
            stock_code = stock_info[1]
            stock_name = stock_info[2]
            stock_code = stock_code.zfill(6)
            send_to_tdx(stock_code)

            # 1. 推送代码到输入框
            # code_entry.delete(0, tk.END)
            # code_entry.insert(0, stock_code)
            if link_code_var and link_code_var.get():
                safe_set_stock_code(code_entry, stock_code)

            logger.info(f"选中监控股票代码: {stock_code}")
        else:
            messagebox.showwarning("警告", "请选择一个股票代码。")
            return


        if stock_code in monitor_windows.keys():
            messagebox.showwarning("警告", f"{stock_code} 的监控窗口已打开。")
            return

        monitor_win = create_popup_window(stock_info)

    except IndexError:
        messagebox.showwarning("警告", "请选择一个股票代码。")

# def show_context_menu(event):
#     """显示右键菜单"""
#     try:
#         item = tree.identify_row(event.y)
#         if item:
#             tree.selection_set(item)
#             context_menu.post(event.x_root, event.y_root)
#     except Exception:
#         pass

def add_to_code_query(stock_code):
    """将选中的股票代码添加到代码查询框并触发搜索"""
    if 'code_entry' in globals() and code_entry:
        code_entry.delete(0, tk.END)
        code_entry.insert(0, stock_code)
        search_by_code()

def show_context_menu(event):
    """显示右键菜单（支持多选批量操作）"""
    parent_win = event.widget.winfo_toplevel()
    try:
        item = tree.identify_row(event.y)
        if not item:
            return

        # 🚀 [多选支持] 若点击项不在当前选区中则选中单项；若在选区中则保留用户的多选选区
        current_selection = tree.selection()
        if item not in current_selection:
            tree.selection_set(item)
            current_selection = (item,)

        # 收集选中项的数据
        selected_stocks = []
        for iid in current_selection:
            vals = tree.item(iid, "values")
            if vals and len(vals) > 2:
                c = str(vals[1]).strip().zfill(6)
                n = str(vals[2]).strip()
                try: p = float(vals[5]) if len(vals) > 5 else 0.0
                except Exception: p = 0.0
                try: pct = float(vals[4]) if len(vals) > 4 else 0.0
                except Exception: pct = 0.0
                try: vol = float(vals[6]) if len(vals) > 6 else 0.0
                except Exception: vol = 0.0
                selected_stocks.append({"code": c, "name": n, "price": p, "percent": pct, "vol": vol, "info": vals[1:]})

        if not selected_stocks:
            return

        sel_count = len(selected_stocks)
        first_stock = selected_stocks[0]
        stock_code = first_stock["code"]
        stock_name = first_stock["name"]
        stock_info = first_stock["info"]

        # 批量为选中的股票生成报警规则
        def batch_add_rules_for_selection():
            added_cnt = 0
            for s in selected_stocks:
                c = s["code"]
                try:
                    ensure_alert_rules(c, s["price"], s["percent"], s["vol"], alerts_rules, alerts_history, default_deltas, new=False)
                    added_cnt += 1
                except Exception as e:
                    logger.error(f"为选中股票添加规则失败 {c}: {e}")
            save_alerts()
            toast_message(root, f"✅ 已为选中的 {added_cnt} 只股票生成报警规则")
            if 'alert_window' in globals() and alert_window and alert_window.winfo_exists():
                refresh_alert_center()

        # 批量切换专属关注
        def batch_toggle_custom_focus():
            for s in selected_stocks:
                toggle_custom_focus_stock(s["code"], s["name"])

        context_menu = tk.Menu(root, tearoff=0)

        # 专属关注
        if sel_count == 1:
            is_focused = stock_code in custom_focus_stocks
            focus_label = "❌ 取消专属关注" if is_focused else "⭐ 添加专属关注"
        else:
            focus_label = f"⭐ 批量设置专属关注 ({sel_count}只)"
        context_menu.add_command(label=focus_label, command=batch_toggle_custom_focus)
        context_menu.add_separator()

        # 🚀 [严格基于所选] 批量生成报警规则
        batch_rule_label = f"⚡ 批量为选中股票生成规则 ({sel_count}只)" if sel_count > 1 else "⚡ 为选中股票添加报警规则"
        context_menu.add_command(label=batch_rule_label, command=batch_add_rules_for_selection)

        context_menu.add_command(label="添加到代码查询", command=lambda: add_to_code_query(stock_code))
        context_menu.add_command(label="添加到监控", command=add_selected_stock)
        context_menu.add_command(label="打开报警中心", command=open_alert_center)
        context_menu.add_command(label="编辑报警规则",
            command=lambda: open_alert_editor(stock_code, new=False, stock_info=stock_info, parent_win=parent_win,
                x_root=event.x_root,
                y_root=event.y_root))
        context_menu.add_command(label="添加异常Code", command=add_code_to_file_tree)
        context_menu.add_separator()

        # [🚀 新增] 自动弹出黑名单管理功能
        if sel_count == 1:
            in_bl = is_in_popup_blacklist(stock_code)
            bl_label = "✅ 从自动弹出黑名单移出" if in_bl else "🚫 加入自动弹出黑名单 (不再弹出)"
            def make_toggle_single_bl(c=stock_code, n=stock_name, already_in=in_bl):
                def _do():
                    if already_in:
                        remove_from_popup_blacklist(c)
                        toast_message(root, f"已将 {c} {n} 从黑名单移出")
                    else:
                        add_to_popup_blacklist(c, n)
                        toast_message(root, f"已将 {c} {n} 加入自动弹出黑名单")
                return _do
            context_menu.add_command(label=bl_label, command=make_toggle_single_bl())
        else:
            def batch_add_bl():
                for s in selected_stocks:
                    add_to_popup_blacklist(s["code"], s["name"])
                toast_message(root, f"已将选中的 {sel_count} 只股票加入自动弹出黑名单")
            context_menu.add_command(label=f"🚫 批量加入自动弹出黑名单 ({sel_count}只)", command=batch_add_bl)

        context_menu.add_command(label="📋 管理自动弹出黑名单...", command=lambda: open_blacklist_manager_dialog(root))

        context_menu.post(event.x_root, event.y_root)
    except Exception as e:
        logger.info(f"[右键菜单异常] {e}")

_last_time_on_monitor_double_click = 0
def on_monitor_double_click(event, stock_code,manual=False):
# def on_monitor_double_click(stock_code, tree=None, event=None):
    global _last_time_on_monitor_double_click

    # if tree is None:
    #     if event is not None:
    #         tree = event.widget
    #     else:
    #         raise ValueError("必须提供 tree 或 event")

    monitor_tree = event.widget
    if not isinstance(monitor_tree, ttk.Treeview):
        return
    now = time.time()
    if now - _last_time_on_monitor_double_click < 0.1:  # 50ms 防抖
        return
    _last_time_on_monitor_double_click = now
    # items = monitor_tree.get_children()
    needs_update = False
    for item in monitor_tree.get_children():
        vals = monitor_tree.item(item, "values")
        # vals 为 None 或空，或者第一列是 "加载ing..." / "loading"
        if not vals or len(vals) == 0 or vals[0] in ("加载ing...", "loading"):
            needs_update = True
            break

    logger.info(f'stock_code: {stock_code} needs_update :{needs_update} 加载ing')
    def fetch_and_insert(stock_code, monitor_tree, h_enabled=None, h_query=None):
        # 获取股票涨跌数据
        data = _get_stock_changes(stock_code=stock_code, h_enabled=h_enabled, h_query=h_query)
        # 删除占位符行
        def clean_placeholder():
            children = monitor_tree.get_children()
            for item in children:
                vals = monitor_tree.item(item, "values")
                if vals and vals[0] in ("加载ing...", "loading"):  # 可根据占位符调整
                    monitor_tree.delete(item)
        # 插入到最上面一行，保证列数一致
        # def update_latest_row_double_click(new_row):
        #     clean_placeholder()
        #     n_cols = len(monitor_tree["columns"])
        #     # 截断或补空，保证长度与列一致
        #     new_row = list(new_row)[:n_cols] + [""] * max(0, n_cols - len(new_row))
        #     monitor_tree.insert("", 0, values=new_row)
        def update_latest_row_double_click(new_row):
            clean_placeholder()
            # 将 new_row 全部转成字符串，确保与 Treeview 的 values 类型一致
            new_row_str = tuple(str(x) for x in new_row)
            # Tree 有值，检查第一行是否相同
            first = monitor_tree.get_children()
            if first:
                first_values = monitor_tree.item(first[0], "values")
                # logger.info(f'first_values: {tuple(first_values)}  new_row: {tuple(new_row)}')
                # logger.info(f'== {tuple(first_values) == new_row_str }')
                if tuple(first_values) == new_row_str:
                    return  # 重复则不插入

            n_cols = len(monitor_tree["columns"])
            new_row = list(new_row)[:n_cols] + [""] * max(0, n_cols - len(new_row))

            monitor_tree.insert("", 0, values=new_row)
        clean_placeholder()
        # 处理 DataFrame 并插入现有数据
        if data is not None and not data.empty:
            # 只保留当前股票
            data = data[data['代码'] == stock_code].set_index('时间').reset_index()
            if '涨幅' not in data.columns:
                data = process_full_dataframe(data)
            data = data[['时间', '板块', '涨幅', '价格', '量']]
            # 保留默认列顺序
            cols = ['时间', '板块', '涨幅', '价格', '量']
            for col in cols:
                if col not in data.columns:
                    data[col] = ""  # 缺失列补空

            data = data[cols]  # 按顺序
            n_cols = len(monitor_tree["columns"])
            for _, row in data.iterrows():
                values = list(row)[:n_cols] + [""] * max(0, n_cols - len(row))
                monitor_tree.insert("", "end", values=values)

        # 获取新浪实时数据
        dd = _get_sina_data_realtime(stock_code)
        if dd is not None:
            price = dd.close
            percent = round((dd.close - dd.llastp) / dd.llastp * 100, 1)
            amount = round(dd.turnover / 100 / 10000 / 100, 1)
            logger.info(f'double_click get sina_data: {stock_code}, {price}, {percent}, {amount}')
            check_alert(stock_code, price, percent, amount)
            time_str = format_time(dd.ticktime)
            alert_row = [time_str, "新浪", percent, price, amount]
            update_latest_row_double_click(alert_row)

    def fetch_and_insert_only(stock_code, monitor_tree):
        # 删除占位符行
        # def clean_placeholder():
        #     children = monitor_tree.get_children()
        #     for item in children:
        #         vals = monitor_tree.item(item, "values")
        #         if vals and vals[0] in ("加载ing...", "loading"):  # 可根据占位符调整
        #             monitor_tree.delete(item)
        def clean_last_placeholder():
            children = monitor_tree.get_children()
            if not children:
                return
            last_item = children[-1]
            vals = monitor_tree.item(last_item, "values")
            if vals and vals[0] in ("加载ing...", "loading"):
                monitor_tree.delete(last_item)

        def update_latest_row_double_click(new_row):
            clean_last_placeholder()
            # 将 new_row 全部转成字符串，确保与 Treeview 的 values 类型一致
            new_row_str = tuple(str(x) for x in new_row)
            # Tree 有值，检查第一行是否相同
            first = monitor_tree.get_children()
            if first:
                first_values = monitor_tree.item(first[0], "values")
                # logger.info(f'first_values: {tuple(first_values)}  new_row: {tuple(new_row)}')
                # logger.info(f'== {tuple(first_values) == new_row_str }')
                if tuple(first_values) == new_row_str:
                    return  # 重复则不插入

            n_cols = len(monitor_tree["columns"])
            new_row = list(new_row)[:n_cols] + [""] * max(0, n_cols - len(new_row))
            monitor_tree.insert("", 0, values=new_row)

        # clean_placeholder()
        clean_last_placeholder()
        # 获取新浪实时数据
        dd = _get_sina_data_realtime(stock_code)
        if dd is not None:
            price = dd.close
            percent = round((dd.close - dd.llastp) / dd.llastp * 100, 1)
            amount = round(dd.turnover / 100 / 10000 / 100, 1)
            logger.info(f'double_click get sina_data: {stock_code}, {price}, {percent}, {amount}')
            check_alert(stock_code, price, percent, amount)
            time_str = format_time(dd.ticktime)
            alert_row = [time_str, "新浪", percent, price, amount]
            update_latest_row_double_click(alert_row)

    # === [FIX] 在主线程中提前获取 Tk 变量，避免子线程 RuntimeError ===
    global history_filter_enabled, history_filter_var
    h_enabled = history_filter_enabled.get() if history_filter_enabled else False
    h_query = history_filter_var.get() if history_filter_var else ""

    if needs_update:
        threading.Thread(target=fetch_and_insert,args=(stock_code, monitor_tree, h_enabled, h_query), daemon=True).start()
    elif manual:
        threading.Thread(target=fetch_and_insert_only,args=(stock_code, monitor_tree), daemon=True).start()

    update_code_entry(stock_code)

        # 异步刷新
        # def fetch_and_insert():
        #     data = _get_stock_changes(stock_code=stock_code)

        #     def update_latest_row(new_row):
        #         children = monitor_tree.get_children()
        #         # 删除占位符行
        #         for item in children:
        #             vals = monitor_tree.item(item, "values")
        #             if vals and vals[0] in ("加载ing...", "loading"):  # 可根据占位符调整
        #                 monitor_tree.delete(item)
        #         # 插入到最上面一行
        #         monitor_tree.insert("", 0, values=new_row)

        #     if data is not None and not data.empty:
        #         # 只保留当前股票
        #         data = data[data['代码'] == stock_code].set_index('时间').reset_index()
        #         if '涨幅' not in data.columns:
        #             data = process_full_dataframe(data)
        #         data = data[['时间', '板块', '涨幅', '价格', '量']]
        #         monitor_tree.delete(*tree.get_children())
        #         for _, row in data.iterrows():
        #             monitor_tree.insert("", "end", values=list(row))
        #     dd  = _get_sina_data_realtime(stock_code)

        #     if dd is not None:
        #         price = dd.close
        #         percent = round((dd.close - dd.llastp) / dd.llastp *100,1)
        #         amount = round(dd.turnover/100/10000/100,1)
        #         logger.info(f'double_click get sina_data:{stock_code}, {price},{percent},{amount}')
        #         check_alert(stock_code, price,percent,amount)
        #         time_str = format_time(dd.ticktime)
        #         row = [time_str,"新浪" , percent ,price,amount]
        #         update_latest_row(row)
        # threading.Thread(target=fetch_and_insert, daemon=True).start()

    # update_code_entry(stock_code)



def update_code_entry(stock_code,timestamp=None):
    """更新主窗口的 Entry"""
    global code_entry
    logger.info(f'update_code_entry:{stock_code}')
    if not stock_code  or not stock_code.isdigit():
        logger.info(f"code_entry错误请输入有效的6位股票代码:{stock_code}")
        return
    if stock_code:
        stock_code = stock_code.zfill(6)
        selected_item = tree.selection()
        send_to_tdx(stock_code,timestamp)
    # safe_set_stock_code(code_entry, stock_code)
    # code_entry.delete(0, tk.END)
    # code_entry.insert(0, stock_code)

# 设置一个变量来追踪每列的排序方向
sort_directions = {}

def load_df_to_treeview(tree, dataframe):
    """
    将 DataFrame 的内容加载到 Treeview 中。
    """
    # 清空旧数据
    tree.delete(*tree.get_children())
    fast_insert(tree,dataframe)


def safe_drop_down(date_entry):
    # 只在没有弹出日历时才下拉
    logger.info( hasattr(date_entry, "_top_cal") , not date_entry._top_cal.winfo_exists())
    if  hasattr(date_entry, "_top_cal") or not date_entry._top_cal.winfo_exists():
        date_entry.drop_down()
        # 调整日历位置到 DateEntry 下方
        logger.info('没有下拉,正在打开')
        x = date_entry.winfo_rootx()
        y = date_entry.winfo_rooty() + date_entry.winfo_height()
        date_entry._top_cal.geometry(f"+{x}+{y}")


def on_monitor_window_focus(event):
    """
    当任意窗口获得焦点时，协调两个窗口到最前。
    """
    # 增加 Grab 保护：如果正在操作日历或其他弹出菜单，禁止同步置顶逻辑
    try:
        if root.grab_current():
            return
    except:
        pass

    sub_state = sub_var.get()
    if sub_state:
        bring_monitor_to_front(event)

def on_window_focus(event):
    """
    当任意窗口获得焦点时，协调两个窗口到最前。
    """
    # 1. 过滤：如果是子组件（如 DateEntry, Entry）触发的 FocusIn，不执行同步逻辑，防止抢占
    if event.widget != root:
        return

    # 2. 检查是否有日历弹出或任何模态抓取（Grab），如果有则严禁置顶操作，否则会导致日历瞬间关闭
    try:
        if root.grab_current():
            # logger.info("检测到 Grab 状态（日历或其他弹出），跳过同步")
            return
    except:
        pass

    sub_state = sub_var.get()
    if sub_state:
        bring_both_to_front(root)
    global alert_window
    if get_work_time()  and alert_window and alert_window.winfo_exists():
        # logger.info(f'bring_both_to_front alert_window')
        alert_window.lift()
        alert_window.attributes('-topmost', 1)
        alert_window.attributes('-topmost', 0)


is_already_triggered = False

def bring_both_to_front(main_window):
    # 增加 Grab 保护
    try:
        if root.grab_current():
            return
    except:
        pass

    if main_window and main_window.winfo_exists():
        logger.info(f'bring_both_to_front main')
        main_window.lift()
        main_window.attributes('-topmost', 1)
        main_window.attributes('-topmost', 0)
    monitor_list = [win['toplevel'] for win in monitor_windows.values()]

    # for win_info in list(monitor_windows.values()):

    #     if  win_info['toplevel'] and win_info['toplevel'].winfo_exists():
    #         win_info['toplevel'].lift()
    #         win_info['toplevel'].attributes('-topmost', 1)
    #         win_info['toplevel'].attributes('-topmost', 0)
    for win_id, win_info in monitor_windows.items():
        toplevel = win_info.get('toplevel')
        if toplevel and toplevel.winfo_exists():
            # 使用自定义标记记录是否已经在前台
            if not win_info.get('is_lifted', False):
                toplevel.lift()
                toplevel.attributes('-topmost', 1)
                toplevel.attributes('-topmost', 0)
                win_info['is_lifted'] = True  # 标记已提升
            else:
                # 窗口已经在前台，不再刷新
                pass



def get_monitor_index_for_window(window):
    """根据窗口位置找到所属显示器索引"""
    if not MONITORS:
        return 0
    try:
        geom = window.geometry()
        _, x_part, y_part = geom.split("+")
        x, y = int(x_part), int(y_part)
    except Exception:
        return 0

    for idx, (left, top, right, bottom) in enumerate(MONITORS):
        if left <= x <= right and top <= y <= bottom:
            return idx
    return 0  # 默认主屏
        

# 整体提升
# def bring_monitor_windows_to_front():
#     """
#     提升所有 monitor_windows 中的窗口到前台，
#     只有第一次不在前台时才会 lift，避免重复刷新。
#     """
#     for win_id, win_info in list(monitor_windows.items()):
#         toplevel = win_info.get('toplevel')
#         if toplevel and toplevel.winfo_exists():
#             # 如果窗口被最小化，则恢复
#             if toplevel.state() == 'iconic':  # 'iconic' 表示最小化
#                 toplevel.deiconify()
#                 win_info['is_lifted'] = False  # 重置状态，让窗口被提升

#             # 检查是否已经提升过
#             if not win_info.get('is_lifted', False):
#                 toplevel.lift()
#                 # 通过 topmost 确保窗口置顶一次，然后恢复普通状态
#                 toplevel.attributes('-topmost', 1)
#                 toplevel.attributes('-topmost', 0)
#                 win_info['is_lifted'] = True

# monitor_windows = {
#     'win1': {'toplevel': win1_toplevel, 'is_lifted': False},
#     'win2': {'toplevel': win2_toplevel, 'is_lifted': False},
# }

# def on_close_window(win_id):
#     win_info = monitor_windows.get(win_id)
#     if win_info:
#         win_info['toplevel'].destroy()
#         del monitor_windows[win_id]



def bring_monitor_to_front(active_window):
    """
    将 active_window 所在显示器上的窗口提升到前台，
    只在未提升过或被最小化时执行，避免闪烁。
    """
    target_monitor = get_monitor_index_for_window(active_window)

    for win_id, win_info in monitor_windows.items():
        toplevel = win_info.get("toplevel")
        if not (toplevel and toplevel.winfo_exists()):
            continue

        monitor_idx = get_monitor_index_for_window(toplevel)
        if monitor_idx != target_monitor:
            continue  # 只处理同一个显示器的窗口

        # 如果窗口被最小化，则恢复并重置标记
        if toplevel.state() == "iconic":
            toplevel.deiconify()
            win_info["is_lifted"] = False

        # 只有未提升过的才执行 lift
        if not win_info.get("is_lifted", False):
            # 增加 Grab 保护
            try:
                if root.grab_current():
                    return
            except:
                pass
            toplevel.lift()
            toplevel.attributes("-topmost", 1)
            toplevel.attributes("-topmost", 0)
            win_info["is_lifted"] = True

# def reset_lift_flags():
#     """
#     定时检测窗口状态，如果窗口失去焦点或被最小化，
#     自动清除 is_lifted 标记，以便下次 bring_windows_to_front 能生效。
#     """
#     for win_id, win_info in monitor_windows.items():
#         toplevel = win_info.get("toplevel")
#         if not (toplevel and toplevel.winfo_exists()):
#             continue

#         # 如果窗口不是最前的 或 被最小化，就重置标记
#         # logger.info(f'{win_id} toplevel.state() :{toplevel.state()} is_lifted : {win_info.keys()}')
#         if toplevel.state() == "iconic" or not toplevel.focus_displayof():
#             win_info["is_lifted"] = False

#     # 每 2 秒检测一次
#     root.after(2000, reset_lift_flags)

def reset_lift_flags():
    """
    定时检测窗口状态，如果窗口失去焦点或被最小化，
    自动清除 is_lifted 标记，以便下次 bring_windows_to_front 能生效。
    """
    for win_id, win_info in monitor_windows.items():
        toplevel = win_info.get("toplevel")

        # --- 窗口已销毁 ---
        if not (toplevel and toplevel.winfo_exists()):
            continue

        # --- 安全检测焦点 ---
        focused = False
        try:
            focused = bool(toplevel.focus_displayof())
        except Exception:
            # popdown 等子控件已销毁时会进入这里
            focused = False

        # --- 最小化 或 未聚焦 → 清除标记 ---
        if toplevel.state() == "iconic" or not focused:
            win_info["is_lifted"] = False

    # 每 2 秒检测一次
    root.after(2000, reset_lift_flags)


# # 在主程序初始化时调用一次
# reset_lift_flags()

def bring_monitor_to_front_old(active_window):
    """只把和 active_window 在同一屏幕的窗口带到前面"""
    # uniq_state =uniq_var.get()
    # dfcf_state = dfcf_var.get()
    sub_state = sub_var.get()
    global alert_moniter_bring_front
    #没有监控中心是开启多窗口级联
    #修改为默认不联动,
    if sub_state and not alert_moniter_bring_front :
        target_monitor = get_monitor_index_for_window(active_window)

        for win_info in monitor_windows.values():
            win = win_info.get("toplevel")
            if win and win.winfo_exists():
                monitor_idx = get_monitor_index_for_window(win)
                if monitor_idx == target_monitor:
                    win.lift()
                    win.attributes("-topmost", 1)
                    win.attributes("-topmost", 0)

        # for win_id, win_info in monitor_windows.items():
        #     toplevel = win_info.get('toplevel')
        #     if toplevel and toplevel.winfo_exists():
        #         # 使用自定义标记记录是否已经在前台
        #         if not win_info.get('is_lifted', False):
        #             toplevel.lift()
        #             toplevel.attributes('-topmost', 1)
        #             toplevel.attributes('-topmost', 0)
        #             win_info['is_lifted'] = True  # 标记已提升
        #         else:
        #             # 窗口已经在前台，不再刷新
        #             pass


    # else:
    #     if root and root.winfo_exists():
    #         logger.info(f'bring_both_to_front root')
    #         root.lift()
    #         root.attributes('-topmost', 1)
    #         root.attributes('-topmost', 0)

def sort_treeview(tree, col, reverse=False):
    """
    点击列标题时，对Treeview的内容进行排序并持久化最后的排序方式及顺序。
    """
    global viewdf, sort_directions, current_table_sort
    data = viewdf.copy()
    uniq_state = uniq_var.get() if 'uniq_var' in globals() and uniq_var else False
    if data is not None and not data.empty and uniq_state:
        data = data.drop_duplicates(subset=['代码'])

    actual_col = "板块" if (col == '异动类型' and '板块' in data.columns) else col

    # [🚀 核心修复] 彻底纠正排序方向语义：
    # 首次点击或切换列时，默认升序（从小到大，例如 rank 从 1.0 开始）；再次点击相同列时取反为降序
    if current_table_sort.get("col") == col and current_table_sort.get("ascending") is not None:
        target_ascending = not current_table_sort["ascending"]
    else:
        target_ascending = True

    current_table_sort["col"] = col
    current_table_sort["ascending"] = target_ascending
    sort_directions[actual_col] = target_ascending
    if col != actual_col:
        sort_directions[col] = target_ascending

    data = apply_sort_to_dataframe(data, col, ascending=target_ascending)
    viewdf = data.copy()

    if 'count' not in data.columns and not data.empty:
        data = process_full_dataframe(data)
        data['count'] = data.groupby('代码')['代码'].transform('count')
    load_df_to_treeview(tree, data)

    # 自动持久化最后的排序方式及顺序
    save_main_table_sort(col=col, ascending=target_ascending, sort_dirs=sort_directions)
    # 同步更新持久化视图状态，保证排序列与排序方向一致
    persist_current_ui_view_state()


def get_column_width(tree_name, col, default_w):
    """从全局 COLUMN_WIDTHS 读取已保存的列宽，否则返回默认值"""
    global COLUMN_WIDTHS
    if 'COLUMN_WIDTHS' in globals() and isinstance(COLUMN_WIDTHS, dict):
        if tree_name in COLUMN_WIDTHS and col in COLUMN_WIDTHS[tree_name]:
            try:
                saved_w = int(COLUMN_WIDTHS[tree_name][col])
                if saved_w > 0:
                    return saved_w
            except Exception:
                pass
    return default_w

def save_column_widths():
    """读取所有当前活动 Treeview 控件的列宽并保存到全局 COLUMN_WIDTHS"""
    global COLUMN_WIDTHS, tree, alert_tree, rules_tree, monitor_windows
    if not isinstance(COLUMN_WIDTHS, dict):
        COLUMN_WIDTHS = {}

    # 1. 保存主窗口 tree
    if 'tree' in globals() and tree and tree.winfo_exists():
        COLUMN_WIDTHS["main_tree"] = {}
        for col in tree["columns"]:
            w = tree.column(col, "width")
            COLUMN_WIDTHS["main_tree"][col] = w

    # 2. 保存预警中心 alert_tree
    if 'alert_tree' in globals() and alert_tree and alert_tree.winfo_exists():
        COLUMN_WIDTHS["alert_tree"] = {}
        for col in alert_tree["columns"]:
            w = alert_tree.column(col, "width")
            COLUMN_WIDTHS["alert_tree"][col] = w

    # 3. 保存规则概览 rules_tree
    if 'rules_tree' in globals() and rules_tree and rules_tree.winfo_exists():
        COLUMN_WIDTHS["rules_tree"] = {}
        for col in rules_tree["columns"]:
            w = rules_tree.column(col, "width")
            COLUMN_WIDTHS["rules_tree"][col] = w

    # 4. 保存监控子窗口 monitor_tree
    if 'monitor_windows' in globals() and monitor_windows:
        for m_win in monitor_windows.values():
            m_tree = m_win.get("monitor_tree")
            if m_tree and m_tree.winfo_exists():
                COLUMN_WIDTHS["monitor_tree"] = {}
                for col in m_tree["columns"]:
                    w = m_tree.column(col, "width")
                    COLUMN_WIDTHS["monitor_tree"][col] = w
                break # 只要存其中一个即可，因为它们具有完全相同的列名和用途

def load_window_positions():
    """从配置文件加载所有窗口的位置和列宽。"""
    global WINDOW_GEOMETRIES, COLUMN_WIDTHS
    data = None
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (UnicodeDecodeError, json.JSONDecodeError):
            try:
                with open(CONFIG_FILE, "r", encoding="gbk") as f:
                    data = json.load(f)
            except Exception as e:
                logger.info(f"配置文件损坏或解码失败(GBK/UTF-8): {e}，使用默认窗口位置。")
        except Exception as e:
            logger.info(f"读取配置文件出错: {e}，使用默认窗口位置。")

        if data and isinstance(data, dict):
            if "window_geometries" in data or "column_widths" in data:
                WINDOW_GEOMETRIES = data.get("window_geometries", {})
                COLUMN_WIDTHS = data.get("column_widths", {})
            else:
                WINDOW_GEOMETRIES = data
                COLUMN_WIDTHS = {}
            logger.info("所有窗口配置已加载。")
        else:
            WINDOW_GEOMETRIES = {}
            COLUMN_WIDTHS = {}
            logger.info("配置文件加载为空或非有效字典格式。")
    else:
        logger.info("未找到配置文件，使用默认位置。")

def save_window_positions():
    """将所有窗口的位置和列宽保存到配置文件。"""
    global WINDOW_GEOMETRIES, COLUMN_WIDTHS, save_timer
    if save_timer:
        save_timer.cancel()
    
    try:
        save_column_widths()
    except Exception as e:
        logger.info(f"保存列宽时出错: {e}")

    logger.info(f'save:{WINDOW_GEOMETRIES}')
    try:
        config_data = {}
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    config_data = json.load(f)
            except Exception:
                config_data = {}
        config_data["window_geometries"] = WINDOW_GEOMETRIES
        config_data["column_widths"] = COLUMN_WIDTHS
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config_data, f, ensure_ascii=False, indent=4)
        logger.info("所有窗口和列宽配置已保存。")
    except IOError as e:
        logger.info(f"写入配置文件时出错: {e}")

def schedule_save_positions():
    """安排一个延迟保存，避免过于频繁的写入。"""
    global save_timer
    if save_timer:
        save_timer.cancel()
    
    # [🚀 修复] 彻底解决 save_timer 变量同名二次赋值覆盖导致 save_monitor_list 从未运行的致命 Bug
    def _delayed_save_both():
        try:
            save_monitor_list()
        except Exception as e:
            logger.error(f"delayed save_monitor_list failed: {e}")
        try:
            save_window_positions()
        except Exception as e:
            logger.error(f"delayed save_window_positions failed: {e}")

    logger.info(f'schedule_save_positions: 调度监控与位置延迟持久化')
    save_timer = threading.Timer(1, _delayed_save_both)
    save_timer.start()

def update_window_position(window_id):
    """更新单个窗口的位置到全局字典。"""
    window = WINDOWS_BY_ID.get(window_id)
    if window and window.winfo_exists():
        WINDOW_GEOMETRIES[window_id] = window.geometry()




def on_close_alert_monitor(window):
    """处理子窗口关闭事件"""
    global alert_moniter_bring_front,alert_window,alert_tree
    alert_moniter_bring_front = False
    if alert_window and alert_window.winfo_exists():
        update_window_position("alert_center")  # 保存位置
        try:
            save_window_positions()  # 物理持久化位置与列宽
        except Exception as e:
            logger.info(f"保存报警窗口配置出错: {e}")

    try:
        if window and window.winfo_exists():
            window.destroy()
            # 立即处理待办事件，避免半销毁导致的白屏
            try:
                window.update_idletasks()
            except tk.TclError:
                # 某些平台上 destroy 后调用 update 可能抛错，忽略它
                pass
    except tk.TclError:
        # 只捕获 tkinter 相关错误
        pass
    finally:
        alert_window = None
        alert_tree = None


def on_close_monitor(window_info):
    """处理子窗口关闭事件"""

    stock_info = window_info['stock_info']
    stock_code = stock_info[0] # 使用 stock_info 中的第一个元素作为股票代码
    window = window_info['toplevel']

    # [🚀 挖掘与淘汰闭环] 若该窗口为自动弹出窗口（带 _auto_popup），手动关闭代表用户淘汰了该标的
    # 当日内自动挖掘和测试弹出绝对不再重复弹出该股票，从而能够持续挖掘后排未发现的标的！
    if (getattr(window, "_auto_popup", False)
            or getattr(window, "_auto_popup_date", None) == datetime.now().strftime("%Y-%m-%d")):
        record_daily_dismissed(stock_code)
        logger.info(f"🚫 [DAILY_DISMISSED] 用户手动关闭淘汰了自动弹出标的 {stock_code}，今日内不再重复弹出")

    if stock_code in monitor_windows.keys():
        del monitor_windows[stock_code]

    if window.winfo_exists() and stock_code in WINDOWS_BY_ID.keys() :
        del WINDOWS_BY_ID[stock_code]
        if stock_code in WINDOW_GEOMETRIES.keys():
            del WINDOW_GEOMETRIES[stock_code]
        window.destroy()
    # [🚀 修复] 关闭监控后触发延迟保存
    schedule_save_positions()

def on_closing(window, window_id):
    """在窗口关闭时调用。"""
    
    # 0. [🚀 修复] 优雅关闭历史管理器，防止后台 timer 残留导致 access violation
    if 'query_history_mgr' in globals() and query_history_mgr:
        try:
            query_history_mgr.close()
        except Exception as e:
            logger.info(f"关闭历史管理器失败:{e}")

    # save_alerts()
    # 1. 停止后台线程
    executor.shutdown(wait=False)  # 或 wait=True，根据线程安全性
    stop_worker()
    
    # [🚀 修复] 立即取消保存定时器，防止退出过程中触发后台写入
    global save_timer
    if save_timer:
        save_timer.cancel()
        save_timer = None

    time.sleep(1)
    # 2. 保存监控列表、窗口位置及主表格排序与分组视图状态（建议放线程里异步保存）
    try:
        if 'persist_current_ui_view_state' in globals():
            persist_current_ui_view_state()
        elif current_table_sort.get("col"):
            save_main_table_sort(current_table_sort["col"], current_table_sort["ascending"], sort_directions)
        save_monitor_list()
        for win_id in list(WINDOWS_BY_ID.keys()):
            win = WINDOWS_BY_ID.get(win_id) # 修复变量名错误: window_id -> win_id
            if win and hasattr(win, "_after_id"):
                win.after_cancel(win._after_id)
            update_window_position(win_id) # 确保保存最后的配置
        save_window_positions()
    except Exception as e:
        logger.info(f"保存失败:{e}")
    
    # 3. 取消定时器
    if hasattr(window, "_after_id"):
        window.after_cancel(window._after_id)
    
    # 4. 销毁窗口并移除记录
    if window.winfo_exists():
        del WINDOWS_BY_ID[window_id]
        window.destroy()
    
    # 5. 退出主循环
    root.quit()


# def on_closing(window, window_id):
#     """在窗口关闭时调用。"""
#     # executor.shutdown(wait=False)
#     executor.shutdown(wait=True)

#     save_monitor_list() # 确保在主程序关闭时保存列表
#     for win_id in WINDOWS_BY_ID.keys():
#         # logger.info(f'win_id:{win_id}')
#         win = WINDOWS_BY_ID.get(window_id)
#         if hasattr(win, "_after_id"):
#             win.after_cancel(win._after_id)
#         update_window_position(win_id) # 确保保存最后的配置

#     if hasattr(window, "_after_id"):
#         window.after_cancel(window._after_id)

#     if window.winfo_exists():
#         del WINDOWS_BY_ID[window_id]
#         window.destroy()

#     save_window_positions()
#     root.quit()

def init_screen_size(root):
    global screen_width, screen_height
    screen_width = root.winfo_screenwidth()
    screen_height = root.winfo_screenheight()


# def update_position_window(window, window_id, is_main=False):
#     """创建一个新窗口，并加载其位置（自动平铺）"""
#     global WINDOWS_BY_ID, WINDOW_GEOMETRIES, NEXT_OFFSET, OFFSET_STEP, screen_width, screen_height
#     WINDOWS_BY_ID[window_id] = window

#     if window_id in WINDOW_GEOMETRIES.keys():
#         # 有历史配置，直接使用
#         wsize = WINDOW_GEOMETRIES[window_id].split('+')
#         if len(wsize) == 3:
#             subw_width = int(wsize[1])
#             subw_height = int(wsize[2])
#             if subw_width > screen_width or subw_height > screen_height:
#                 place_new_window(window, window_id)
#             else:
#                 window.geometry(WINDOW_GEOMETRIES[window_id])
#         else:
#             place_new_window(window, window_id)
#     else:
#         # 没有配置，使用默认 + 自动平铺
#         place_new_window(window, window_id)

#     # window.bind("<Configure>", lambda event: update_window_position(window_id))
#     return window

def update_position_window(window, window_id, is_main=False):
    """创建一个新窗口，并加载其位置（自动平铺）"""
    global WINDOWS_BY_ID, WINDOW_GEOMETRIES, screen_width, screen_height
    WINDOWS_BY_ID[window_id] = window

    if window_id in WINDOW_GEOMETRIES:
        # 有历史配置，解析并限制到屏幕内
        geom = WINDOW_GEOMETRIES[window_id]
        # if window_id == 'alert_center':
        #     logger.info(f'alert_center geom : {geom}')
        try:
            size_part, x_part, y_part = geom.split('+')
            width, height = map(int, size_part.split('x'))
            x, y = int(x_part), int(y_part)
        except Exception:
            # 格式异常则使用默认放置
            place_new_window(window, window_id)
        else:
            # 限制在可见屏幕内
            monitors = MONITORS or [(0, 0, win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1))]
            x, y = clamp_window_to_screens(x, y, width, height, monitors)
            window.geometry(f"{width}x{height}+{x}+{y}")
    else:
        # 没有配置，使用默认 + 自动平铺
        place_new_window(window, window_id)

    return window

# -----------------------------
# 初始化显示器信息（支持多屏幕热检测与远程 RDP 动态自适应）
# -----------------------------
class MonitorItem(tuple):
    """
    兼具 4 元组与字典属性的显示器对象：
    - 解包为 (left, top, right, bottom) 4元组，彻底防御旧代码 left, top, r, b = monitors[0] 解包崩溃 (expected 4, got 3)
    - 支持 .monitor, .work, .flags 属性
    - 支持 .get('work'), .get('monitor'), m['work'], m['monitor']
    """
    def __new__(cls, monitor_rect, work_rect=None, flags=0):
        m_tup = tuple(monitor_rect) if isinstance(monitor_rect, (list, tuple)) else (0, 0, 1920, 1080)
        obj = super(MonitorItem, cls).__new__(cls, m_tup)
        obj.monitor = m_tup
        obj.work = tuple(work_rect) if isinstance(work_rect, (list, tuple)) else m_tup
        obj.flags = flags
        return obj

    def get(self, key, default=None):
        if key == "monitor":
            return self.monitor
        elif key == "work":
            return self.work
        elif key == "flags":
            return self.flags
        return default

    def __getitem__(self, item):
        if isinstance(item, str):
            val = self.get(item)
            if val is not None:
                return val
            raise KeyError(item)
        return super().__getitem__(item)

MONITORS = []  # 全局缓存

def get_all_monitors():
    """
    [🚀 升级] 动态扫描所有显示器并返回包含物理区域 (monitor) 与工作区 (work) 的 MonitorItem 列表
    按物理 left 坐标升序排列（从左到右：Screen 0, Screen 1, Screen 2），精准适配任务栏
    """
    monitors = []
    try:
        import win32api
        for handle_tuple in win32api.EnumDisplayMonitors():
            info = win32api.GetMonitorInfo(handle_tuple[0])
            m_rect = info.get("Monitor")
            w_rect = info.get("Work", m_rect)
            monitors.append(MonitorItem(
                monitor_rect=m_rect,
                work_rect=w_rect,
                flags=info.get("Flags", 0)
            ))
    except Exception as e:
        logger.debug(f"win32api.EnumDisplayMonitors 获取显示器失败: {e}")

    if not monitors:
        try:
            SPI_GETWORKAREA = 48
            rect = ctypes.wintypes.RECT()
            ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
            sw = ctypes.windll.user32.GetSystemMetrics(0)
            sh = ctypes.windll.user32.GetSystemMetrics(1)
            monitors.append(MonitorItem(
                monitor_rect=(0, 0, sw, sh),
                work_rect=(rect.left, rect.top, rect.right, rect.bottom),
                flags=1
            ))
        except Exception:
            monitors.append(MonitorItem(
                monitor_rect=(0, 0, 1920, 1080),
                work_rect=(0, 0, 1920, 1040),
                flags=1
            ))

    # 按物理左坐标从左向右排列显示器，确保多屏分布顺序清晰
    monitors.sort(key=lambda m: _get_monitor_rect(m)[0])
    return monitors

def init_monitors():
    """扫描所有显示器并缓存信息（支持多屏热插拔与远程 RDP 切换动态感知）"""
    global MONITORS
    MONITORS = get_all_monitors()
    logger.info(f"🖥️ [MONITOR_DETECT] 实时识别到 {len(MONITORS)} 个显示器: {[m.get('work', m.get('monitor')) if isinstance(m, dict) else m for m in MONITORS]}")
    return MONITORS

def clamp_window_to_screens(x, y, w, h, monitors):
    """保证窗口在可见显示器范围内"""
    for mon in monitors:
        left, top, right, bottom = _get_monitor_rect(mon)
        if left <= x < right and top <= y < bottom:
            x = max(left, min(x, right - w))
            y = max(top, min(y, bottom - h))
            return x, y
    # 如果完全不在任何显示器内，放到主屏幕左上角
    first_m = _get_monitor_rect(monitors[0]) if monitors else (0, 0, 1920, 1080)
    x, y = first_m[0], first_m[1]
    return x, y

# -----------------------------
# 修改 place_new_window 使用全局缓存
# -----------------------------
# def place_new_window(window, window_id, win_width=300, win_height=160, margin=10):
#     """放置窗口，如果已有存储位置就用，否则垂直平铺"""
#     global WINDOW_GEOMETRIES, WINDOWS_BY_ID, MONITORS
#     WINDOWS_BY_ID[window_id] = window  # 必须保留

#     monitors = MONITORS  # 使用全局缓存

#     if window_id in WINDOW_GEOMETRIES:
#         # 使用已有存储位置
#         geom = WINDOW_GEOMETRIES[window_id]
#         try:
#             _, x_part, y_part = geom.split('+')
#             x, y = int(x_part), int(y_part)
#         except Exception:
#             x, y = 100, 100
#         # 校正窗口位置到可见屏幕
#         x, y = clamp_window_to_screens(x, y, win_width, win_height, monitors)
#         WINDOWS_BY_ID[window_id] = window
#         window.geometry(f"{win_width}x{win_height}+{x}+{y}")
#     else:
#         # 垂直平铺
#         used_positions = []
#         for w in WINDOWS_BY_ID.values():
#             try:
#                 geom = w.geometry()
#                 parts = geom.split('+')
#                 if len(parts) == 3:
#                     used_positions.append((int(parts[1]), int(parts[2])))
#             except:
#                 continue

#         # 从主显示器左上角开始
#         left, top, right, bottom = monitors[0]
#         x, y = left + margin, top + margin
#         step_y = win_height + margin
#         step_x = win_width + margin
#         max_y = bottom - win_height - margin

#         while (x, y) in used_positions:
#             y += step_y
#             if y > max_y:
#                 y = top + margin
#                 x += step_x
#                 if x + win_width > right:
#                     x = left + margin

#         window.geometry(f"{win_width}x{win_height}+{x}+{y}")

def rects_overlap(r1, r2):
    """判断两个矩形是否重叠"""
    x1, y1, x2, y2 = r1
    a1, b1, a2, b2 = r2
    return not (x2 <= a1 or a2 <= x1 or y2 <= b1 or b2 <= y1)


def get_physical_resolution():
    """
    获取主显示器物理分辨率 (width, height)
    """
    try:
        monitors = win32api.EnumDisplayMonitors()
        if monitors:
            info = win32api.GetMonitorInfo(monitors[0][0])
            left, top, right, bottom = info["Monitor"]
            return right - left, bottom - top
    except Exception as e:
        logger.info(f"⚠️ 无法获取物理分辨率:{e}")
    return win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)


def print_tk_dpi_detail(root, scale_factor_holder):
    """
    打印 Tk 实际缩放和物理分辨率比较，返回逻辑与物理宽度。
    """
    # Tk 获取的逻辑分辨率（受系统缩放影响）
    logical_width = root.winfo_screenwidth()
    logical_height = root.winfo_screenheight()

    # 系统实际物理分辨率
    physical_width, physical_height = get_physical_resolution()

    # 当前缩放比（系统层面缩放因子）
    scale = round(physical_width / logical_width, 2)

    if abs(scale - scale_factor_holder["scale"]) > 0.01:
        logger.info("──────────────────────────────")
        logger.info(f"物理分辨率: {physical_width}×{physical_height}")
        logger.info(f"逻辑分辨率: {logical_width}×{logical_height}")
        logger.info(f"系统缩放比: {scale:.2f}×（物理/逻辑）")
        logger.info(f"上次记录: {scale_factor_holder['scale']}")
        scale_factor_holder["scale"] = scale
    # logger.info(f"物理分辨率: {physical_width}×{physical_height}")
    # logger.info(f"逻辑分辨率: {logical_width}×{logical_height}")
    # logger.info(f"系统缩放比: {scale:.2f}×（物理/逻辑）")
    return physical_width, logical_width


def check_dpi_change(root, scale_factor_holder, last_dpi_holder):
    """
    定期检测 DPI/缩放变化（5 秒），并自动应用 Tk scaling。
    """
    physical_width, logical_width = print_tk_dpi_detail(root, scale_factor_holder)

    current_scale = scale_factor_holder["scale"]

    # 检测缩放变化
    if abs(current_scale - last_dpi_holder["scale"]) > 0.05:
        logger.info(f"[缩放变化检测] 从 {last_dpi_holder['scale']:.2f} → {current_scale:.2f}")
        # root.tk.call('tk', 'scaling', current_scale)
        init_monitors()
        last_dpi_holder["scale"] = current_scale

    # 5 秒后继续检测（低功耗模式下放宽至 60s）
    root.after(60000 if _is_low_power_mode() else 5000, lambda: check_dpi_change(root, scale_factor_holder, last_dpi_holder))


def start_dpi_monitor(root):
    """
    启动 DPI / 缩放监测，基于真实物理分辨率。
    """
    scale_holder = {"scale": 1.0}
    last_holder = {"scale": 1.0}
    check_dpi_change(root, scale_holder, last_holder)
    return scale_holder

def place_new_window(window, window_id, win_width=300, win_height=160, margin=2):
    """放置窗口：避免重叠 + 在所属屏幕内自动排列"""
    global WINDOW_GEOMETRIES, WINDOWS_BY_ID, MONITORS
    WINDOWS_BY_ID[window_id] = window

    monitors = MONITORS or [(0, 0, win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1))]

    # if window_id in WINDOW_GEOMETRIES:
    #     # 使用已存储位置
    #     geom = WINDOW_GEOMETRIES[window_id]
    #     try:
    #         _, x_part, y_part = geom.split('+')
    #         x, y = int(x_part), int(y_part)
    #     except Exception:
    #         x, y = 100, 100
    #     x, y = clamp_window_to_screens(x, y, win_width, win_height, monitors)
    #     window.geometry(f"{win_width}x{win_height}+{x}+{y}")
    #     return

    # 如果已有历史 geometry
    if window_id in WINDOW_GEOMETRIES:
        geom = WINDOW_GEOMETRIES[window_id]
        try:
            size_part, x_part, y_part = geom.split('+')
            w_width, w_height = map(int, size_part.split('x'))
            x, y = int(x_part), int(y_part)
        except Exception:
            x, y = 100, 100
            w_width, w_height = win_width, win_height

        # 只调整超出屏幕的窗口
        x, y = clamp_window_to_screens(x, y, w_width, w_height, monitors)
        window.geometry(f"{w_width}x{w_height}+{x}+{y}")
        return

    # -------------------
    # 自动排列逻辑
    # -------------------
    # 1. 获取所有已占用的矩形
    used_rects = []
    for w in WINDOWS_BY_ID.values():
        try:
            geom = w.geometry()  # e.g. "300x160+100+200"
            size_part, x_part, y_part = geom.split('+')
            w_width, w_height = map(int, size_part.split('x'))
            x, y = int(x_part), int(y_part)
            used_rects.append((x, y, x + w_width, y + w_height))
        except:
            continue

    # 2. 默认放主屏幕（第一个），优先使用工作区
    first_m = monitors[0] if monitors else (0, 0, 1920, 1040)
    left, top, right, bottom = _get_work_rect(first_m)
    step_x, step_y = win_width + margin, win_height + margin
    max_x, max_y = right - win_width - margin, bottom - win_height - margin

    # 3. 尝试所有候选位置
    y = top + margin
    while y <= max_y:
        x = left + margin
        while x <= max_x:
            new_rect = (x, y, x + win_width, y + win_height)
            if not any(rects_overlap(new_rect, r) for r in used_rects):
                # 找到不重叠的位置
                window.geometry(f"{win_width}x{win_height}+{x}+{y}")
                return
            x += step_x
        y += step_y

    # 4. 如果全满，放在主屏幕左上角（兜底）
    window.geometry(f"{win_width}x{win_height}+{left+margin}+{top+margin}")


# import win32api
#窗口重排2
# def get_screen_bounds(hwnd):
#     """获取窗口所在屏幕的边界 (left, top, right, bottom)。"""
#     # 获取窗口矩形
#     rect = hwnd.winfo_geometry()  # "WxH+X+Y"
#     w, h, x, y = parse_geometry(rect)
#     center_x, center_y = x + w // 2, y + h // 2

#     # 遍历所有显示器，找到包含该点的屏幕
#     monitors = win32api.EnumDisplayMonitors()
#     for monitor in monitors:
#         (mx1, my1, mx2, my2) = monitor[2]
#         if mx1 <= center_x <= mx2 and my1 <= center_y <= my2:
#             return (mx1, my1, mx2, my2)

#     # 默认返回主屏幕
#     return win32api.GetSystemMetrics(0), 0, win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)


# def parse_geometry(geom_str):
#     """解析 Tk geometry: WxH+X+Y -> (w, h, x, y)"""
#     wh, xy = geom_str.split("+", 1)
#     w, h = map(int, wh.split("x"))
#     x, y = map(int, xy.split("+"))
#     return w, h, x, y


# def rearrange_windows_in_screens(windows, margin=10, col_width=400, row_height=300):
#     """
#     只在窗口所在的屏幕内重排窗口。
#     windows: {id: tk_window}
#     """
#     # 1. 按屏幕分组
#     screen_groups = {}
#     for win_id, win in windows.items():
#         bounds = get_screen_bounds(win)
#         screen_groups.setdefault(bounds, []).append(win)

#     # 2. 每个屏幕内独立重排
#     for bounds, group in screen_groups.items():
#         left, top, right, bottom = bounds
#         screen_w, screen_h = right - left, bottom - top

#         x, y = left + margin, top + margin
#         max_height_in_col = 0

#         for win in group:
#             w, h, _, _ = parse_geometry(win.winfo_geometry())

#             # 如果超出屏幕高度，换列
#             if y + h + margin > bottom:
#                 x += col_width + margin
#                 y = top + margin

#             win.geometry(f"{w}x{h}+{x}+{y}")
#             y += h + margin


# def create_monitor_window_notime(stock_info):
#     # stock_info 可能缺失部分数据
#     global monitor_windows
#     if stock_info[0].find(':') > 0 and len(stock_info) > 4:
#         stock_info = stock_info[1:]

#     # 默认值
#     default_values = {
#         "percent": 0.0,
#         "price": 0.0,
#         "vol": 0
#     }

#     try:
#         stock_code, stock_name, *rest = stock_info
#     except ValueError:
#         stock_code, stock_name = stock_info[0], stock_info[1]
#         rest = []

#     # 填充缺失数据
#     percent = rest[3] if len(rest) >= 4 else default_values["percent"]
#     price   = rest[4] if len(rest) >= 5 else default_values["price"]
#     vol     = rest[5] if len(rest) >= 6 else default_values["vol"]

#     # 构造 stock_info 完整列表
#     stock_info = [stock_code, stock_name, 0, 0 ,  percent , price ,vol]

#     monitor_win = tk.Toplevel(root)
#     monitor_win.resizable(True, True)
#     monitor_win.title(f"监控: {stock_name} ({stock_code})")

#     # === 警报开关 ===

#     alerts_enabled[stock_code] = tk.IntVar(value=1)
#     cb = tk.Checkbutton(monitor_win, text="报警开启", variable=alerts_enabled[stock_code])
#     cb.pack(anchor='w', padx=5, pady=5)

#     # 样式
#     style = ttk.Style()
#     style.configure('Thin.Vertical.TScrollbar', arrowsize=8)

#     tree_frame = ttk.Frame(monitor_win)
#     tree_frame.pack(expand=True, fill=tk.BOTH, padx=5, pady=5)


#     columns = ('时间', '异动类型', '涨幅', '价格', '量')
#     monitor_tree = ttk.Treeview(tree_frame, columns=columns, show="headings")
#     vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=monitor_tree.yview, style='Thin.Vertical.TScrollbar')
#     monitor_tree.configure(yscrollcommand=vsb.set)
#     vsb.pack(side=tk.RIGHT, fill=tk.Y)
#     monitor_tree.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)

#     for col in columns:
#         monitor_tree.heading(col, text=col)
#         if col in ['涨幅', '量']:
#             monitor_tree.column(col, width=30, anchor=tk.CENTER, minwidth=20)
#         elif col in ['异动类型']:
#             monitor_tree.column(col, width=60, anchor=tk.CENTER, minwidth=40)
#         else:
#             monitor_tree.column(col, width=40, anchor=tk.CENTER, minwidth=30)

#     monitor_tree.tag_configure("alert", background="yellow", foreground="red")
#     item_id = monitor_tree.insert("", "end", values=("加载ing...", "", "", "", ""))


#     # === 右键菜单加报警规则 ===
#     # def show_menu(event, stock_info):
#     #     menu = tk.Menu(monitor_win, tearoff=0)
#     #     menu.add_command(label="设置报警规则", command=lambda : open_alert_editor(stock_info))
#     #     menu.post(event.x_root, event.y_root)
#     def show_menu(event,stock_info):
#         """
#         在Treeview上處理右鍵點擊事件的函式。
#         """

#         # sel = alert_tree.selection()
#         # if not sel: return
#         # vals = alert_tree.item(sel[0], "values")
#         # code = vals[1]
#         # 1. 根據右鍵點擊的座標，找出對應的Treeview項目
#         parent_win = event.widget.winfo_toplevel()
#         iid = monitor_tree.identify_row(event.y)
        
#         # 2. 如果點擊在某個項目上
#         if iid:
#             # 3. 確保點擊的項目被選中
#             monitor_tree.selection_set(iid)
#             # 4. 取得當前選中的項目ID（此時它應該是iid）
#             selected_item_id = monitor_tree.selection()[0]
            
#             # # 5. 獲取該項目的值，例如股票代號
#             stock_info = monitor_tree.item(selected_item_id, "values")
#             # stock_code = item_values[0] # 假設股票代號是第一欄
#             # stock_info = stock_info[1:]
#             # logger.info(f'stock_info:{stock_info}')

#             if len(stock_info) == 5:
#                 _ ,_ , percent, price , vol = stock_info
#                 stock_info =  (stock_code,stock_name,0,0 , percent, price , vol) 
#             else:
#                 stock_info = (stock_code,) + stock_info[1:]
#             # 6. 建立右鍵選單
#             # logger.info(f'stock_info:{stock_info}')
#             menu = tk.Menu(root, tearoff=0)
            
#             # 7. 动态地為選單命令綁定函式和參數
#             menu.add_command(label="設定警報規則", command=lambda: open_alert_editor(stock_info,parent_win=parent_win,
#                 x_root=event.x_root,
#                 y_root=event.y_root))
#             # 8. 顯示選單
#             menu.post(event.x_root, event.y_root)
#         else:
#             # 如果點擊在空白處，清除選中狀態
#             # tree.selection_remove(tree.selection())
#             menu = tk.Menu(monitor_win, tearoff=0)
#             menu.add_command(label="設定警報規則", command=lambda: open_alert_editor(stock_infoparent_win=parent_win,
#                 x_root=event.x_root,
#                 y_root=event.y_root))
#             menu.post(event.x_root, event.y_root)


#     # === 保存窗口信息到全局字典 ===
#     monitor_windows[stock_code] = {
#         'toplevel': monitor_win,
#         'monitor_tree': monitor_tree,
#         'stock_info': stock_info  # 新增这一行
#     }

#     window_info = {'stock_info': stock_info, 'toplevel': monitor_win}

#     place_new_window(monitor_win, stock_code)
#     refresh_stock_data(window_info, monitor_tree, item_id)
#     monitor_win.protocol("WM_DELETE_WINDOW", lambda: on_close_monitor(window_info))
#     monitor_win.bind("<FocusIn>", lambda e, w=monitor_win: on_monitor_window_focus(w))
#     monitor_win.bind("<Button-1>", lambda event: update_code_entry(stock_code))
#     monitor_win.bind("<Double-1>", lambda event, code=stock_code: on_monitor_double_click(event,stock_code))
#     monitor_win.bind("<Button-3>", lambda event: show_menu(event, stock_info))
    
#     return window_info


def normalize_stock_info1(stock_info):
    """
    规范化 stock_info 结构，最终格式为 8 项：
    [code, name, 0, 0, percent, price, vol, create_time]
    """

    # ============================================
    # ① 修复你说的 Bug：某些 stock_info 前缀带 index:xxx
    # ============================================
    if isinstance(stock_info[0], str) and ":" in stock_info[0] and len(stock_info) > 4:
        stock_info = stock_info[1:]

    # ============================================
    # ② 拆解基本字段
    # ============================================
    try:
        stock_code, stock_name, *rest = stock_info
    except ValueError:
        stock_code = stock_info[0]
        stock_name = stock_info[1] if len(stock_info) > 1 else ""
        rest = []

    # 旧数据中的时间字段可能在 rest 中任何位置
    old_time = None
    for v in rest:
        if isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v.strip()):
            old_time = v.strip()
            break

    # ============================================
    # ③ 自动生成其余字段
    # ============================================
    default_values = {"percent": 0.0, "price": 0.0, "vol": 0}

    percent = rest[0] if len(rest) >= 1 else default_values["percent"]
    price   = rest[1] if len(rest) >= 2 else default_values["price"]
    vol     = rest[2] if len(rest) >= 3 else default_values["vol"]

    # ============================================
    # ④ 修复 create_time：保持旧的，不重复生成
    # ============================================
    if old_time:
        create_time = old_time  # 使用旧时间
    else:
        create_time = datetime.now().strftime("%Y-%m-%d %H")  # 新时间

    # ============================================
    # ⑤ 生成最终 8 项结构
    # ============================================
    return [stock_code, stock_name, 0, 0, percent, price, vol, create_time]

def normalize_stock_info2(stock_info):
    # 如果有带 ':' 的前缀就移除
    if stock_info[0].find(':') > 0 and len(stock_info) > 4:
        stock_info = stock_info[1:]

    # 统一确保长度至少 2
    stock_code = stock_info[0]
    stock_name = stock_info[1]

    # 默认值
    percent = 0.0
    price   = 0.0
    vol     = 0

    # 剩余部分
    rest = stock_info[2:]

    # ---- 判断最后一项是否是 create_time ----
    create_time = None
    if rest and isinstance(rest[-1], str) and len(rest[-1]) >= 10:
        # 是时间
        create_time = rest[-1]
        rest = rest[:-1]

    # ---- 按顺序提取 percent / price / vol ----
    if len(rest) >= 1: percent = rest[0]
    if len(rest) >= 2: price   = rest[1]
    if len(rest) >= 3: vol     = rest[2]

    # ---- 创建时间缺失就生成 ----
    if not create_time:
        create_time = datetime.now().strftime("%Y-%m-%d %H")

    # ---- 最终统一结构（6 项）----
    return [stock_code, stock_name, percent, price, vol, create_time]


def create_monitor_window(stock_info):
    global monitor_windows

    if stock_info[0].find(':') > 0 and len(stock_info) > 4:
        stock_info = stock_info[1:]


    # === 创建时间 ===
    create_time = datetime.now().strftime("%Y-%m-%d %H")
    # 默认值
    default_values = {"percent": 0.0, "price": 0.0, "vol": 0,'create_time':create_time}

    try:
        stock_code, stock_name, *rest = stock_info
    except ValueError:
        stock_code, stock_name = stock_info[0], stock_info[1]
        rest = []

    percent = rest[2] if len(rest) >= 3 else default_values["percent"]
    price   = rest[3] if len(rest) >= 4 else default_values["price"]
    vol     = rest[4] if len(rest) >= 5 else default_values["vol"]
    c_time     = rest[5] if len(rest) >= 6 else default_values["create_time"]
    # # 构造完整 stock_info
    # stock_info = [stock_code, stock_name, 0, 0, percent, price, vol,c_time]
    # ✅ 构造带时间的 stock_info（升级结构）
    stock_info = [stock_code, stock_name, 0, 0, percent, price, vol, c_time]

    # === 创建窗口 ===
    monitor_win = tk.Toplevel(root)
    monitor_win.resizable(True, True)
    monitor_win.title(f"监控: {stock_name} ({stock_code})")

    # === 顶部信息栏 ===
    top_frame = ttk.Frame(monitor_win)
    top_frame.pack(fill=tk.X, padx=5, pady=5)

    # 报警开关 (精简为“警”)
    alerts_enabled[stock_code] = tk.IntVar(value=1)
    cb = tk.Checkbutton(top_frame, text="警", variable=alerts_enabled[stock_code], font=('Microsoft YaHei', 8))
    cb.pack(side=tk.LEFT, anchor='w')

    # 添加：创建时间标签 (紧凑显示时分)
    disp_time = c_time[11:16] if len(c_time) >= 16 else c_time
    lbl_time = ttk.Label(top_frame, text=f"{disp_time}", foreground="gray", font=('Microsoft YaHei', 8))
    lbl_time.pack(side=tk.LEFT, padx=(2, 4))

    # 右侧联动与刷新按钮紧凑排布
    def do_monitor_link(c=stock_code, n=stock_name):
        send_to_tdx(c)
        try:
            toast_message(monitor_win, f"联动: {c} {n}")
        except Exception:
            pass

    btn_link = ttk.Button(top_frame, text="联", width=2, command=do_monitor_link)
    btn_link.pack(side=tk.RIGHT, padx=(1, 2))


    # === 样式 ===
    style = ttk.Style()
    style.configure('Thin.Vertical.TScrollbar', arrowsize=8)

    tree_frame = ttk.Frame(monitor_win)
    tree_frame.pack(expand=True, fill=tk.BOTH, padx=5, pady=5)

    columns = ('时间', '异动类型', '涨幅', '价格', '量')
    monitor_tree = ttk.Treeview(tree_frame, columns=columns, show="headings")
    vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=monitor_tree.yview, style='Thin.Vertical.TScrollbar')
    monitor_tree.configure(yscrollcommand=vsb.set)
    vsb.pack(side=tk.RIGHT, fill=tk.Y)
    monitor_tree.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)

    for col in columns:
        monitor_tree.heading(col, text=col)
        if col in ['涨幅', '量']:
            w = get_column_width("monitor_tree", col, 30)
            monitor_tree.column(col, width=w, anchor=tk.CENTER, minwidth=20)
        elif col in ['异动类型']:
            w = get_column_width("monitor_tree", col, 60)
            monitor_tree.column(col, width=w, anchor=tk.CENTER, minwidth=40)
        else:
            w = get_column_width("monitor_tree", col, 40)
            monitor_tree.column(col, width=w, anchor=tk.CENTER, minwidth=30)

    monitor_tree.tag_configure("alert", background="yellow", foreground="red")
    item_id = monitor_tree.insert("", "end", values=("加载ing...", "", "", "", ""))

    # === 右键菜单 ===
    def show_menu(event, stock_info):
        parent_win = event.widget.winfo_toplevel()
        iid = monitor_tree.identify_row(event.y)
        if iid:
            monitor_tree.selection_set(iid)
            selected_item_id = monitor_tree.selection()[0]
            item_values = monitor_tree.item(selected_item_id, "values")

            if len(item_values) == 5:
                _, _, percent, price, vol = item_values
                si = (stock_code, stock_name, 0, 0, percent, price, vol)
            else:
                si = (stock_code,) + item_values[1:]

            menu = tk.Menu(root, tearoff=0)
            menu.add_command(label="设置报警规则",
                             command=lambda: open_alert_editor(si,
                                 parent_win=parent_win,
                                 x_root=event.x_root,
                                 y_root=event.y_root))
            menu.add_separator()
            in_bl = is_in_popup_blacklist(stock_code)
            bl_label = "✅ 从自动弹出黑名单移出" if in_bl else "🚫 加入自动弹出黑名单 (不再弹出)"
            def do_toggle_monitor_bl(c=stock_code, n=stock_name, already_in=in_bl):
                if already_in:
                    remove_from_popup_blacklist(c)
                    toast_message(parent_win, f"已将 {c} 从黑名单移出")
                else:
                    add_to_popup_blacklist(c, n)
                    toast_message(parent_win, f"已将 {c} {n} 加入自动弹出黑名单")
            menu.add_command(label=bl_label, command=do_toggle_monitor_bl)
            menu.add_command(label="📋 管理自动弹出黑名单...", command=lambda: open_blacklist_manager_dialog(parent_win))
            menu.post(event.x_root, event.y_root)
        else:
            menu = tk.Menu(monitor_win, tearoff=0)
            menu.add_command(label="设置报警规则",
                             command=lambda: open_alert_editor(stock_info,
                                 parent_win=parent_win,
                                 x_root=event.x_root,
                                 y_root=event.y_root))
            menu.add_separator()
            in_bl = is_in_popup_blacklist(stock_code)
            bl_label = "✅ 从自动弹出黑名单移出" if in_bl else "🚫 加入自动弹出黑名单 (不再弹出)"
            def do_toggle_monitor_bl_bg(c=stock_code, n=stock_name, already_in=in_bl):
                if already_in:
                    remove_from_popup_blacklist(c)
                    toast_message(parent_win, f"已将 {c} 从黑名单移出")
                else:
                    add_to_popup_blacklist(c, n)
                    toast_message(parent_win, f"已将 {c} {n} 加入自动弹出黑名单")
            menu.add_command(label=bl_label, command=do_toggle_monitor_bl_bg)
            menu.add_command(label="📋 管理自动弹出黑名单...", command=lambda: open_blacklist_manager_dialog(parent_win))
            menu.post(event.x_root, event.y_root)

    # === 保存窗口信息 ===
    window_info = {
        'stock_info': stock_info,
        'toplevel': monitor_win,
        'monitor_tree': monitor_tree,
    }

    monitor_windows[stock_code] = {
        'toplevel': monitor_win,
        'monitor_tree': monitor_tree,
        'stock_info': stock_info,
    }


    # === 手动刷新函数（带日志） ===
    def refresh_manual(stock_code):
        try:
           start = time.time()
           logger.info(f"MonitorDFCF: 手动刷新触发 -> {stock_code}")

           refresh_stock_data(window_info, monitor_tree, item_id,True)
           # 手动触发双击逻辑（给一个虚拟 event）
           fake_event = type("FakeEvent", (), {"widget": monitor_tree})()
           on_monitor_double_click(fake_event, stock_code,manual=True)
           # used = (time.time() - start) * 1000
           # logger.info(f"MonitorDFCF: 手动刷新完成 -> {stock_code}, 耗时 {used:.1f} ms")

        except Exception as e:
           logger.error(f"MonitorDFCF: 手动刷新异常 -> {stock_code}: {e}", exc_info=True)

    # === 🔄 刷新按钮 (精简为“刷”，靠右排布在“联”左侧) ===
    btn_refresh = ttk.Button(
        top_frame,
        text="刷",
        width=2,
        command=lambda code=stock_code: refresh_manual(code)
    )
    btn_refresh.pack(side=tk.RIGHT, padx=(1, 1))
    date_str = c_time[:10]
    # === 注册事件 ===
    try:
        place_new_window(monitor_win, stock_code)
    except Exception as e_place:
        logger.warning(f"place_new_window 异常 ({stock_code}): {e_place}")
        monitor_win.geometry("300x160+100+100")
    refresh_stock_data(window_info, monitor_tree, item_id)
    monitor_win.protocol("WM_DELETE_WINDOW", lambda: on_close_monitor(window_info))
    monitor_win.bind("<FocusIn>", lambda e, w=monitor_win: on_monitor_window_focus(w))
    # monitor_tree.bind("<Button-1>", lambda event: update_code_entry(stock_code))
    monitor_tree.bind("<Button-1>", lambda event: update_code_entry(stock_code, date_str))
    monitor_tree.bind("<Double-1>", lambda event, code=stock_code: on_monitor_double_click(event, stock_code))
    monitor_win.bind("<Button-3>", lambda event: show_menu(event, stock_info))

    # [🚀 新增] 监控子窗口与表格绑定 Q 键：把所有监控带到最前显示（不用置顶，不用重排）
    monitor_win.bind("<Key-q>", bring_all_monitors_to_front)
    monitor_win.bind("<Key-Q>", bring_all_monitors_to_front)
    monitor_tree.bind("<Key-q>", bring_all_monitors_to_front)
    monitor_tree.bind("<Key-Q>", bring_all_monitors_to_front)

    # [🚀 新增] 监控子窗口与表格绑定 Alt+F 键：执行监控小窗口智能重排
    for seq in ("<Alt-f>", "<Alt-F>", "<Alt-Key-f>", "<Alt-Key-F>"):
        monitor_win.bind(seq, trigger_rearrange_hotkey)
        monitor_tree.bind(seq, trigger_rearrange_hotkey)

    # [🚀 修复] 成功创建监控窗口后触发延迟保存
    schedule_save_positions()

    return window_info


# ------------------------
# 报警规则加载/保存
# ------------------------
# def load_alerts():
#     global alerts_rules
#     try:
#         with open(ALERTS_FILE, "r") as f:
#             alerts_rules = json.load(f)
#     except:
#         alerts_rules = {}

# def save_alerts():
#     with open(ALERTS_FILE, "w") as f:
#         json.dump(alerts_rules, f, indent=2, ensure_ascii=False)


# def update_meta_info(alert_rules, code, price=None, percent=None, vol=None):
#     """
#     自动更新指定股票的 meta 信息（如价格、涨幅、成交量等），
#     并计算涨幅变化 delta_percent。
#     兼容旧格式（list → dict）。
#     """
#     if code not in alert_rules:
#         logger.info(f"⚠️ 未找到代码 {code} 的监控规则，跳过更新")
#         return alert_rules

#     entry = alert_rules[code]
#     now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

#     # --- 兼容旧格式（list → dict） ---
#     if isinstance(entry, list):
#         entry = {
#             "meta": {
#                 "created_at": now_str,
#                 "updated_at": now_str,
#                 "created_price": price,
#                 "created_percent": percent,
#                 "created_vol": vol,
#                 "updated_price": price,
#                 "updated_percent": percent,
#                 "updated_vol": vol,
#                 "delta_percent": 0.0,
#             },
#             "rules": entry,
#         }
#         alert_rules[code] = entry
#         return alert_rules

#     # --- 已是新版结构 ---
#     meta = entry.get("meta", {})

#     # 初始化 created 值
#     if meta.get("created_price") is None:
#         meta["created_price"] = price
#         meta["created_percent"] = percent
#         meta["created_vol"] = vol
#         meta["created_at"] = now_str

#     # 更新 updated 值
#     meta["updated_price"] = price
#     meta["updated_percent"] = percent
#     meta["updated_vol"] = vol
#     meta["updated_at"] = now_str

#     # --- 计算涨幅变化 ---
#     try:
#         if meta.get("created_percent") is not None and percent is not None:
#             meta["delta_percent"] = round(percent - meta["created_percent"], 2)
#     except Exception:
#         meta["delta_percent"] = None

#     entry["meta"] = meta
#     alert_rules[code] = entry
#     return alert_rules




def upgrade_alert_rules(data):
    """将旧版 list 结构升级为新版带 meta 的结构"""
    from datetime import datetime
    # now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now = datetime.now().strftime("%Y-%m-%d")
    new_data = {}
    for code, rules in data.items():
        if isinstance(rules, list):
            # 尝试取价格/涨幅/量
            price = next((r["value"] for r in rules if r["field"]=="价格"), 0)
            percent = next((r["value"] for r in rules if r["field"]=="涨幅"), 0)
            vol = next((r["value"] for r in rules if r["field"]=="量"), 0)
            new_data[code] = {
                "meta": {
                    "created_at": now,
                    "updated_at": now,
                    "created_price": price,
                    "created_percent": percent,
                    "created_vol": vol,
                    "updated_price": price,
                    "updated_percent": percent,
                    "updated_vol": vol,
                },
                "rules": rules
            }
        else:
            # 已经是新版，直接保留
            new_data[code] = rules
    return new_data

# def load_alerts():
#     """加载报警规则文件，若为旧格式则自动升级"""
#     global alerts_rules

#     if not os.path.exists(ALERTS_FILE):
#         alerts_rules = {}
#         return

#     try:
#         with open(ALERTS_FILE, "r", encoding="utf-8") as f:
#             data = json.load(f)
#     except UnicodeDecodeError:
#         # 尝试 gbk 编码
#         with open(ALERTS_FILE, "r", encoding="gbk") as f:
#             data = json.load(f)
#     except Exception as e:
#         logger.info(f"❌ 读取报警规则失败: {e}")
#         alerts_rules = {}
#         return

#     # 检测是否需要升级
#     needs_upgrade = any(isinstance(v, list) for v in data.values())
#     if needs_upgrade:
#         logger.info("⚙️ 检测到旧版报警规则格式，正在升级...")
#         data = upgrade_alert_rules(data)
#         with open(ALERTS_FILE, "w", encoding="utf-8") as f:
#             json.dump(data, f, indent=2, ensure_ascii=False)
#         logger.info("✅ 报警规则文件已自动升级为新版结构。")

#     alerts_rules = data

def load_alerts():
    """加载报警规则文件，若为旧格式则自动升级，同时补齐 meta 时间和创建字段"""
    global alerts_rules

    if not os.path.exists(ALERTS_FILE):
        alerts_rules = {}
        return

    try:
        with open(ALERTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except UnicodeDecodeError:
        with open(ALERTS_FILE, "r", encoding="gbk") as f:
            data = json.load(f)
    except Exception as e:
        logger.info(f"❌ 读取报警规则失败: {e}")
        alerts_rules = {}
        return

    # 升级旧版 list 格式
    needs_upgrade = any(isinstance(v, list) for v in data.values())
    if needs_upgrade:
        logger.info("⚙️ 检测到旧版报警规则格式，正在升级...")
        data = upgrade_alert_rules(data)
        with open(ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        logger.info("✅ 报警规则文件已自动升级为新版结构。")

    # ------------------ 补齐 meta ------------------
    for code, item in data.items():
        if isinstance(item, dict) and "rules" in item:
            meta = item.get("meta", {})

            # 补齐时间
            created_at = meta.get("created_at")
            updated_at = meta.get("updated_at")
            if not created_at and updated_at:
                meta["created_at"] = updated_at
            if not updated_at and created_at:
                meta["updated_at"] = created_at

            # 补齐价格/涨幅/量
            for field in ["price", "percent", "vol"]:
                created_key = f"created_{field}"
                updated_key = f"updated_{field}"
                if created_key not in meta or meta[created_key] is None:
                    if updated_key in meta:
                        meta[created_key] = meta[updated_key]
                if updated_key not in meta or meta[updated_key] is None:
                    if created_key in meta:
                        meta[updated_key] = meta[created_key]

            item["meta"] = meta
            data[code] = item

    alerts_rules = data
    load_custom_focus_stocks()



def save_alerts():
    """保存报警规则"""
    try:
        with open(ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump(alerts_rules, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.info(f"❌ 保存报警规则失败: {e}")


# ----------------------------------------------------
# 🌟 专属关注管理与持久化 (Custom Focus Stocks)
# ----------------------------------------------------
def load_custom_focus_stocks():
    """加载专属关注股票列表并与报警规则同步"""
    global custom_focus_stocks
    custom_focus_stocks = set()
    if os.path.exists(CUSTOM_FOCUS_FILE):
        try:
            with open(CUSTOM_FOCUS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    custom_focus_stocks = set(str(c).strip().zfill(6) for c in data)
        except Exception as e:
            logger.error(f"加载专属关注列表失败: {e}")

    # 同时扫描 alerts_rules 中的 meta.is_custom 标记
    if 'alerts_rules' in globals() and isinstance(alerts_rules, dict):
        for c, item in alerts_rules.items():
            if isinstance(item, dict) and item.get("meta", {}).get("is_custom"):
                custom_focus_stocks.add(str(c).strip().zfill(6))


def save_custom_focus_stocks():
    """持久化保存专属关注股票列表"""
    global custom_focus_stocks
    try:
        with open(CUSTOM_FOCUS_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(list(custom_focus_stocks)), f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"保存专属关注列表失败: {e}")


def toggle_custom_focus_stock(stock_code, stock_name=""):
    """切换股票的专属关注状态并自动持久化"""
    global custom_focus_stocks, alerts_rules, default_deltas, alerts_history
    code = str(stock_code).strip().zfill(6)
    if not code or code == "000000":
        return

    if code in custom_focus_stocks:
        custom_focus_stocks.remove(code)
        if code in alerts_rules and isinstance(alerts_rules[code], dict):
            alerts_rules[code].setdefault("meta", {})["is_custom"] = False
            save_alerts()
        save_custom_focus_stocks()
        toast_message(root, f"已取消专属关注: {code} {stock_name}")
    else:
        custom_focus_stocks.add(code)
        if code in alerts_rules and isinstance(alerts_rules[code], dict):
            alerts_rules[code].setdefault("meta", {})["is_custom"] = True
            save_alerts()
        else:
            # 尚无规则时，为其创建一条默认监控规则并标记专属
            try:
                ensure_alert_rules(code, 0.0, 0.0, 0, alerts_rules, alerts_history, default_deltas, new=False)
                if code in alerts_rules and isinstance(alerts_rules[code], dict):
                    alerts_rules[code].setdefault("meta", {})["is_custom"] = True
                    save_alerts()
            except Exception as e:
                logger.error(f"为专属关注股票创建规则失败: {e}")
        save_custom_focus_stocks()
        toast_message(root, f"⭐ 已添加专属关注: {code} {stock_name}")

    # 立即刷新报警中心（若打开着）
    if 'alert_window' in globals() and alert_window and alert_window.winfo_exists():
        refresh_alert_center()


def delete_selected_rules(tree_widget):
    """批量删除 Treeview 中选中的所有规则"""
    global alerts_rules, custom_focus_stocks
    selected = tree_widget.selection()
    if not selected:
        toast_message(root, "未选中任何规则")
        return

    codes_to_del = []
    for item in selected:
        vals = tree_widget.item(item, "values")
        if not vals:
            continue
        # 兼容 rules_tree (第1列为code) 与 alert_tree (第2列为code)
        c = ""
        if len(vals) > 1 and str(vals[1]).isdigit() and len(str(vals[1])) <= 6:
            c = str(vals[1]).zfill(6)
        elif str(vals[0]).isdigit() and len(str(vals[0])) <= 6:
            c = str(vals[0]).zfill(6)
        if c:
            codes_to_del.append(c)

    if not codes_to_del:
        return

    for c in codes_to_del:
        if c in alerts_rules:
            del alerts_rules[c]
        if c in custom_focus_stocks:
            custom_focus_stocks.remove(c)

    save_alerts()
    save_custom_focus_stocks()
    toast_message(root, f"🗑️ 已批量删除 {len(codes_to_del)} 只股票规则")

    # 刷新相关窗口
    if 'rules_tree' in globals() and rules_tree and rules_tree.winfo_exists():
        for item in selected:
            try: rules_tree.delete(item)
            except Exception: pass
    if 'alert_window' in globals() and alert_window and alert_window.winfo_exists():
        refresh_alert_center()


def clear_all_rules(parent_win=None):
    """清空所有报警规则（带二次防误触确认）"""
    global alerts_rules, custom_focus_stocks
    if not alerts_rules:
        toast_message(root, "当前规则列表已为空")
        return

    rule_count = len(alerts_rules)
    if not messagebox.askyesno("确认清空", f"确定要彻底清空当前所有的 {rule_count} 条报警规则吗？\n(此操作不可撤销)", parent=parent_win or root):
        return

    alerts_rules.clear()
    custom_focus_stocks.clear()
    save_alerts()
    save_custom_focus_stocks()
    toast_message(root, "🗑️ 所有报警规则已全部清空")

    if 'rules_tree' in globals() and rules_tree and rules_tree.winfo_exists():
        rules_tree.delete(*rules_tree.get_children())
    if 'alert_window' in globals() and alert_window and alert_window.winfo_exists():
        refresh_alert_center()
# ------------------------
# 报警添加/刷新
# ------------------------
# ============ 高亮函数 ============
# def highlight_window(win, times=10, delay=300):
#     """让窗口闪烁提示"""
#     def _flash(count):
#         if not win.winfo_exists():
#             return
#         color = "red" if count % 2 == 0 else "SystemButtonFace"
#         win.configure(bg=color)
#         if count < times:
#             win.after(delay, _flash, count + 1)
#         else:
#             win.configure(bg="SystemButtonFace")  # 恢复默认
#     _flash(0)

def highlight_window_nobg(win, times=10, delay=300, interval=60_000):
    """
    让窗口闪烁提示，并提前到最前端
    win: 要闪烁的窗口对象
    times: 每次闪烁次数
    delay: 每次闪烁间隔(ms)
    interval: 间隔多久再次闪烁(ms)，默认30秒
    """
    def _flash(count):
        if not win.winfo_exists():
            return
        # 低功耗闲置模式下暂停置顶闪烁动画，避免持续唤醒 DWM/GDI
        if _is_low_power_mode():
            try:
                win.configure(bg="SystemButtonFace")
            except Exception:
                pass
            win.after(max(interval, 60000), _flash, 0)
            return
        # 每次闪烁前把窗口提前
        if count == 0:
            win.lift()
            win.attributes("-topmost", True)
            win.after(1, lambda: win.attributes("-topmost", False))  # 立即取消 topmost 保持正常交互

        color = "red" if count % 2 == 0 else "SystemButtonFace"
        win.configure(bg=color)

        if count < times:
            win.after(delay, _flash, count + 1)
        else:
            win.configure(bg="SystemButtonFace")
            # 30秒后再次触发闪烁
            win.after(interval, _flash, 0)
    _flash(0)

# def highlight_window(win, times=10, delay=300, interval=60_000,alter_tdx=False):
#     """
#     让窗口闪烁提示，并提前到最前端
#     win: 要闪烁的窗口对象
#     times: 每次闪烁次数
#     delay: 每次闪烁间隔(ms)
#     interval: 间隔多久再次闪烁(ms)，默认60秒
#     """
#     def _flash(count):
#         if not win.winfo_exists():
#             return
#         # 每次闪烁前把窗口提前
#         if count == 0:
#             win.lift()
#             if alter_tdx:
#                 win.attributes("-topmost", True)
#                 win.after(1, lambda: win.attributes("-topmost", False))  # 立即取消 topmost 保持正常交互

#         color = "red" if count % 2 == 0 else "SystemButtonFace"
#         win.configure(bg=color)

#         if count < times:
#             win.after(delay, _flash, count + 1)
#         else:
#             # 🔴 闪烁结束后保持红色
#             if alter_tdx:
#                 win.configure(bg="red")
#                 if not hasattr(win, "_alter_tdx"):
#                     win._alter_tdx = True
#                 # 如果有 Treeview，也修改背景为红色
#                 # if hasattr(win, "monitor_tree") and win.monitor_tree.winfo_exists():
#                 #     style = ttk.Style()
#                 #     style.configure("Red.Treeview", background="red", fieldbackground="red")
#                 #     win.monitor_tree.configure(style="Red.Treeview")
#             else:
#                 if not hasattr(win, "_alter_tdx"):
#                     win.configure(bg="SystemButtonFace")
#             # 30秒后再次触发闪烁
#             win.after(interval, _flash, 0)

#     _flash(0)

def highlight_window(win, times=10, delay=300, interval=60_000, alter_tdx=False):
    """
    安全窗口高亮，不破坏 Combobox / 下拉控件
    """

    if alter_tdx and not hasattr(win, "_alter_tdx"):
        win._alter_tdx = True

        # 只在第一次设置 topmost
        win.attributes("-topmost", True)
        win.after(200, lambda: win.attributes("-topmost", False))
        win.lift()

    def _flash(count):
        if not win.winfo_exists():
            return

        color = "red" if alter_tdx else (
            "red" if count % 2 == 0 else "SystemButtonFace"
        )
        win.configure(bg=color)

        if count < times:
            win.after(delay, _flash, count + 1)
        else:
            if not alter_tdx:
                win.configure(bg="SystemButtonFace")

    _flash(0)

def highlight_window_bug(win, times=10, delay=300, interval=60_000, alter_tdx=False):
    """
    让窗口闪烁提示，并提前到最前端
    """
    # 提前标记 alter_tdx 属性
    if alter_tdx and not hasattr(win, "_alter_tdx"):
        win._alter_tdx = True

    def _flash(count):
        if not win.winfo_exists():
            return
        if count == 0:
            win.lift()
            if alter_tdx:
                win.attributes("-topmost", True)
                win.after(1, lambda: win.attributes("-topmost", False))

        # 闪烁颜色
        color = "red" if alter_tdx else ("red" if count % 2 == 0 else "SystemButtonFace")
        win.configure(bg=color)

        if count < times:
            win.after(delay, _flash, count + 1)
        else:
            # 闪烁结束后
            if alter_tdx:
                win.configure(bg="red")
                # 如果有 Treeview，也修改背景为红色
                # if hasattr(win, "monitor_tree") and win.monitor_tree.winfo_exists():
                #     style = ttk.Style()
                #     style.configure("Red.Treeview", background="red", fieldbackground="red")
                #     win.monitor_tree.configure(style="Red.Treeview")
            else:
                if not hasattr(win, "_alter_tdx"):
                    win.configure(bg="SystemButtonFace")

            # 间隔再次触发 无限闪屏
            # win.after(interval, _flash, 0)

    _flash(0)



def flash_title(win, code, name):
    """窗口标题加上 ⚠ 提示"""
    if not win.winfo_exists():
        return
    win.title(f"⚠监控: {name} ({code})")
    # 5 秒后恢复
    win.after(5000, lambda: win.title(f"监控: {name} ({code})"))

# def get_toast_parent(stock_code=None):
#     """
#     返回一个现有监控窗口作为 toast 的 parent。
#     如果指定 stock_code，优先返回对应窗口；
#     否则返回任意已打开的监控窗口。
#     如果没有监控窗口，返回 None。
#     """
#     # 如果指定股票代码，找对应窗口
#     if stock_code:
#         win = monitor_windows.get(stock_code)
#         if win:
#             return win['toplevel']

#     # 否则找任意窗口
#     for win in monitor_windows.values():
#         return win['toplevel']  # 返回第一个

#     # 没有任何窗口
#     return None


def safe_set_stock_code(entry: tk.Entry, stock_code: str=None):
    """
    安全写入股票代码：
    - 如果 entry 当前内容包含中文 → 不操作
    - 否则清空并写入 stock_code
    """

    if entry is None:
        return
    if stock_code is None:
        stock_code = entry.get().strip()
    try:
        current = entry.get().strip()

    except tk.TclError:
        return

    # 1️⃣ 如果包含中文，直接跳过
    if re.search(r'[\u4e00-\u9fff]', current):
        return

    # 2️⃣ 可选：只在当前不是同一个 code 时才更新
    if current == stock_code:
        return

    # 3️⃣ 清空并写入
    entry.delete(0, tk.END)
    entry.insert(0, stock_code)

# import threading

def toast_message2(parent=None, text="", duration=2000, bg="#333", fg="#fff"):
    """
    在主窗口右下角显示一条提示信息，自动淡出。
    parent: 可以是已有监控窗口或 root，如果为 None，会尝试使用已有 Toplevel，否则用 root。
    """
    global root, monitor_windows

    def _show():
        nonlocal parent
        # 如果没有传入 parent，尝试使用任意已打开的 Toplevel 监控窗口
        if parent is None:
            # parent = next((win for win in monitor_windows.values() if isinstance(win, tk.Toplevel)), None)
            parent_win = next((win['toplevel'] for win in monitor_windows.values() if isinstance(win.get('toplevel'), tk.Toplevel)), None)
            logger.info(parent_win)
        # 如果仍然没有 parent，则使用 root
        if parent is None:
            # parent = root
            parent = tk.Tk()
            parent.withdraw()

        # 创建 toast 窗口
        win = tk.Toplevel(parent)
        win.overrideredirect(True)
        win.config(bg=bg)

        # 文本标签
        label = tk.Label(win, text=text, bg=bg, fg=fg, font=("Microsoft YaHei", 11))
        label.pack(ipadx=15, ipady=8)

        # 放在 parent 窗口右下角
        parent.update_idletasks()
        x = parent.winfo_x() + parent.winfo_width() - win.winfo_reqwidth() - 20
        y = parent.winfo_y() + parent.winfo_height() - win.winfo_reqheight() - 40
        win.geometry(f"+{x}+{y}")

        # 窗口置顶
        win.attributes("-topmost", True)
        win.update()
        win.attributes("-topmost", False)

        # 自动淡出
        def fade(alpha=1.0):
            if alpha <= 0:
                win.destroy()
            else:
                win.attributes("-alpha", alpha)
                win.after(50, fade, alpha - 0.05)

        win.after(duration, fade)

    # 线程安全：后台线程调用时用 root.after 调回主线程
    if threading.current_thread() == threading.main_thread():
        _show()
    else:
        root.after(0, _show)


def toast_message(parent=None, text="", duration=2000, bg="#333", fg="#fff"):
    """在主窗口右下角显示一条提示信息，自动淡出（线程安全版）"""
    global root

    def _show():
        nonlocal parent
        # 如果没有传入 parent，尝试使用全局 root
        if parent is None:
            if 'root' in globals() and globals()['root'] is not None:
                parent = globals()['root']
        if parent is None:
            try:
                parent = tk.Tk()
                parent.withdraw()
            except:
                return

        win = tk.Toplevel(parent)
        win.overrideredirect(True)
        win.config(bg=bg)

        # 文本标签
        label = tk.Label(win, text=text, bg=bg, fg=fg, font=("Microsoft YaHei", 11))
        label.pack(ipadx=15, ipady=8)

        # 放在主窗口右下角
        parent.update_idletasks()
        x = parent.winfo_x() + parent.winfo_width() - win.winfo_reqwidth() - 20
        y = parent.winfo_y() + parent.winfo_height() - win.winfo_reqheight() - 40
        win.geometry(f"+{x}+{y}")

        # 窗口置顶
        win.attributes("-topmost", True)
        win.update()
        win.attributes("-topmost", False)

        # 自动淡出（用 after 循环，主线程安全）
        def fade(alpha=1.0):
            if alpha <= 0:
                win.destroy()
            else:
                win.attributes("-alpha", alpha)
                win.after(50, fade, alpha - 0.05)

        # 延迟 duration 毫秒后开始淡出
        win.after(duration, fade)

    # 线程安全：后台线程调用时用 root.after 调回主线程
    if threading.current_thread() == threading.main_thread():
        _show()
    else:
        if 'root' in globals() and globals()['root'] is not None:
            try:
                globals()['root'].after(0, _show)
            except:
                pass


def auto_close_message(title, message, timeout=2000):
    """显示提示窗口，timeout 毫秒后自动关闭"""
    win = tk.Toplevel()
    win.title(title)
    win.geometry("250x100+500+300")  # 可调整大小和位置
    win.resizable(False, False)
    tk.Label(win, text=message, padx=20, pady=20).pack(expand=True)

    # timeout 毫秒后关闭窗口
    win.after(timeout, win.destroy)

    # 窗口置顶
    win.attributes("-topmost", True)
    win.update()
    win.attributes("-topmost", False)


def open_editor_from_combobox(selected_code):
    """
    从 Combobox 获取选定的股票代码，并打开报警编辑器。
    """

    # 检查是否选择了有效的股票代码
    if selected_code:
        # 如果 Combobox 的值是 (代码, 名称) 形式的元组，需要提取代码
        if isinstance(selected_code, (list, tuple)) or len(selected_code.split()) == 2:
            code_to_edit = selected_code[0]
        # 如果 Combobox 的值已经是字符串代码
        else:
            code_to_edit = selected_code

        open_alert_editor(code_to_edit)
    else:
        # 提示用户选择一个股票代码
        auto_close_message("提示", "请先选择一个股票代码。")


def init_alert_window():
    width, height = 620,360
    screen_w = root.winfo_screenwidth()
    screen_h = root.winfo_screenheight()
    x = (screen_w - width) // 2
    y = (screen_h - height) // 2
    return width, height, x, y


default_deltas = {
    "价格": 1,   # 价格变动 0.1 元触发
    "涨幅": 1,   # 涨幅变动 0.2% 触发
    "量": 100      # 成交量增加 100 手触发
}


# def get_centered_window_position(win_width, win_height, x_root=None, y_root=None, parent_win=None):
#     """
#     计算窗口显示位置，优先考虑右键位置，其次父窗口，最后居中屏幕。
    
#     Args:
#         win_width (int): 窗口宽度
#         win_height (int): 窗口高度
#         x_root (int, optional): 鼠标点击 x 坐标
#         y_root (int, optional): 鼠标点击 y 坐标
#         parent_win (tk.Widget, optional): 父窗口对象

#     Returns:
#         tuple: (x, y) 窗口左上角位置
#     """
#     screen_width, screen_height = get_monitors_info()

#     # 默认居中
#     x = (screen_width - win_width) // 2
#     y = (screen_height - win_height) // 2

#     # --- 鼠标右键位置优先 ---
#     if x_root is not None and y_root is not None:
#         x, y = x_root, y_root
#         # 如果鼠标右侧空间不足，窗口翻到左侧
#         if x + win_width > screen_width:
#             x = max(0, x_root - win_width)

#     # --- 父窗口位置 ---
#     elif parent_win is not None:
#         parent_win.update_idletasks()
#         px, py = parent_win.winfo_x(), parent_win.winfo_y()
#         pw, ph = parent_win.winfo_width(), parent_win.winfo_height()

#         if px <= 1 or py <= 1:  # 父窗口未渲染，回退到居中
#             x = (screen_width - win_width) // 2
#             y = (screen_height - win_height) // 2
#         else:
#             x = px + pw // 2 - win_width // 2
#             y = py + ph // 2 - win_height // 2

#     # --- 边界检查 ---
#     x = max(0, min(x, screen_width - win_width))
#     y = max(0, min(y, screen_height - win_height))
#     logger.info(x,y)
#     return x, y

def get_centered_window_position_center(win_width, win_height, x_root=None, y_root=None, parent_win=None):
    """
   在多屏环境下，为新窗口选择合适位置，避免遮挡父窗口(root)。
   优先顺序：右侧 -> 下方 -> 左侧 -> 上方 -> 居中
   """
   # 默认取主屏幕
    screen = get_monitor_by_point(0, 0)
    x = (screen['width'] - win_width) // 2
    y = (screen['height'] - win_height) // 2

    if parent_win:
       parent_win.update_idletasks()
       px, py = parent_win.winfo_x(), parent_win.winfo_y()
       pw, ph = parent_win.winfo_width(), parent_win.winfo_height()
       screen = get_monitor_by_point(px, py)

       # --- 尝试放右侧 ---
       if px + pw + win_width <= screen['right']:
           x, y = px + pw + 10, py
       # --- 尝试放下方 ---
       elif py + ph + win_height <= screen['bottom']:
           x, y = px, py + ph + 10
       # --- 尝试放左侧 ---
       elif px - win_width >= screen['left']:
           x, y = px - win_width - 10, py
       # --- 尝试放上方 ---
       elif py - win_height >= screen['top']:
           x, y = px, py - win_height - 10
       # --- 实在不行，屏幕居中 ---
       else:
           x = (screen['width'] - win_width) // 2
           y = (screen['height'] - win_height) // 2
    elif x_root is not None and y_root is not None:
       # 鼠标点的屏幕
       screen = get_monitor_by_point(x_root, y_root)
       x, y = x_root, y_root
       if x + win_width > screen['right']:
           x = max(screen['left'], x_root - win_width)
       if y + win_height > screen['bottom']:
           y = max(screen['top'], y_root - win_height)

    # 边界检查
    x = max(screen['left'], min(x, screen['right'] - win_width))
    y = max(screen['top'], min(y, screen['bottom'] - win_height))

    logger.info(f"[定位] x={x}, y={y}, screen={screen}")
    return x, y

def get_centered_window_position(win_width, win_height, x_root=None, y_root=None, parent_win=None):
    """
    多屏环境下获取窗口显示位置
    """
    # 默认取主屏幕
    screen = get_monitor_by_point(0, 0)
    x = (screen['width'] - win_width) // 2
    y = (screen['height'] - win_height) // 2

    # 鼠标右键优先
    if x_root is not None and y_root is not None:
        screen = get_monitor_by_point(x_root, y_root)
        x, y = x_root, y_root
        if x + win_width > screen['right']:
            x = max(screen['left'], x_root - win_width)
        if y + win_height > screen['bottom']:
            y = max(screen['top'], y_root - win_height)

    # 父窗口位置
    elif parent_win is not None:
        parent_win.update_idletasks()
        px, py = parent_win.winfo_x(), parent_win.winfo_y()
        pw, ph = parent_win.winfo_width(), parent_win.winfo_height()
        screen = get_monitor_by_point(px, py)
        x = px + pw // 2 - win_width // 2
        y = py + ph // 2 - win_height // 2

    # 边界检查
    x = max(screen['left'], min(x, screen['right'] - win_width))
    y = max(screen['top'], min(y, screen['bottom'] - win_height))
    logger.info(f'{x},{y}')
    return x, y

def open_rules_overview_sort_column(tv, col, reverse):
    l = [(tv.set(k, col), k) for k in tv.get_children('')]
    # 获取当前排序方向，如果未设置则默认为 False (升序)
    reverse_sort = sort_directions.get(col, False)
    try:
        # 尝试按数字排序
        l.sort(key=lambda t: float(t[0].replace(',', '')), reverse=not reverse_sort)
        sort_directions[col] = not reverse_sort
    except ValueError:
        # 按字符串排序
        l.sort(reverse=not reverse_sort)
        sort_directions[col] = not reverse_sort
    # 重排 Treeview
    for index, (_, k) in enumerate(l):
        tv.move(k, '', index)
    
    # 再次绑定列头点击事件，实现切换升序/降序
    tv.heading(col, command=lambda _col=col: open_rules_overview_sort_column(tv, _col, not reverse))

# # 存储每列的排序状态
# sort_states = {}

# def open_rules_overview_sort_column(tv, col, reverse):

#     reverse = sort_states.get(col, False)  # 获取当前列的排序状态
#     l = [(tv.set(k, col), k) for k in tv.get_children('')]
    
#     try:
#         # 尝试按数字排序
#         l.sort(key=lambda t: float(str(t[0]).replace(',', '')), reverse=reverse)
#     except ValueError:
#         # 按字符串排序
#         l.sort(reverse=reverse)
    
#     # 重排 Treeview
#     for index, (_, k) in enumerate(l):
#         tv.move(k, '', index)
    
#     # 切换下一次点击的排序状态
#     sort_states[col] = not reverse

#     # 再次绑定列头点击事件
#     tv.heading(col, command=lambda: open_rules_overview_sort_column(tv, col))

def open_rules_overview(parent_win=None):
    """查看所有已存档的报警规则"""
    global sina_data_df

    # 使用局部变量 aw_rules
    aw_rules = tk.Toplevel(parent_win or root)
    aw_rules.title("报警规则总览")
    aw_rules.withdraw()  # 先隐藏，避免闪到默认(50,50)


    # 顶部快捷操作栏
    toolbar = ttk.Frame(aw_rules)
    toolbar.pack(side="top", fill="x", padx=8, pady=4)

    btn_batch_del = tk.Button(toolbar, text="🗑️ 批量删除 (Delete)", command=lambda: delete_selected_rules(tree),
                              bg="#ffebee", fg="#b71c1c", font=("Microsoft YaHei", 9, "bold"), relief="groove", padx=6, pady=2)
    btn_batch_del.pack(side="left", padx=4)

    btn_clear_all = tk.Button(toolbar, text="❌ 清空所有规则", command=lambda: clear_all_rules(aw_rules),
                              bg="#f5f5f5", fg="#555555", font=("Microsoft YaHei", 9), relief="groove", padx=6, pady=2)
    btn_clear_all.pack(side="left", padx=4)

    lbl_tips = ttk.Label(toolbar, text="💡 提示: 支持按住 Ctrl/Shift 鼠标多选，按 Delete 键批量删除", font=("Microsoft YaHei", 8))
    lbl_tips.pack(side="right", padx=6)

    frame = ttk.Frame(aw_rules)
    frame.pack(expand=True, fill="both")

    win_width, win_height = 760, 430
    x, y = get_centered_window_position(win_width, win_height, parent_win=parent_win)
    aw_rules.geometry(f"{win_width}x{win_height}+{x}+{y}")

    # 再显示出来
    aw_rules.deiconify()

    # 关键点：设置模态和焦点
    aw_rules.transient(parent_win)   # 父窗口关系
    aw_rules.lift()                  # 提升到顶层

    scrollbar = ttk.Scrollbar(frame)
    scrollbar.pack(side="right", fill="y")

    cols = ("代码", "名称", "规则名", "条件", "启用状态", "创建时间", "更新时间")
    tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended", yscrollcommand=scrollbar.set)
    scrollbar.config(command=tree.yview)

    global rules_tree
    rules_tree = tree

    for c in cols:
        if c in ( "创建时间", "更新时间"):
            w = get_column_width("rules_tree", c, 100)
            # tree.heading(c, text=c)
            tree.heading(c, text=c, anchor="center", 
                             command=lambda _c=c: open_rules_overview_sort_column(tree, _c, False))
            tree.column(c, width=w, anchor="w" if c in ("条件", "规则名") else "center")
        else:
            # width = 220 if c in ("条件", "规则名") else 800
            # tree.heading(c, text=c)
            tree.heading(c, text=c, anchor="center", 
                             command=lambda _c=c: open_rules_overview_sort_column(tree, _c, False))
            # tree.column(c, width=width, anchor="w" if c in ("条件", "规则名") else "center")
            w = get_column_width("rules_tree", c, 220 if c == "条件" else 60)
            tree.column(c, width=w, anchor="w" if c == "条件" else "center")
    tree.pack(expand=True, fill="both")
    scrollbar.config(command=tree.yview)

    # 读取规则文件
    try:
        with open(ALERTS_FILE, "r", encoding="utf-8") as f:
            alerts_rules_file = json.load(f)
    except:
        alerts_rules_file = {}

    tree.delete(*tree.get_children())

    # # 遍历规则，兼容旧版 list 和新版 dict

    # def iter_alerts(alerts):
    #     if isinstance(alerts, dict):
    #         for code, data in alerts.items():
    #             if isinstance(data, list):  # 旧版
    #                 yield code, data
    #             elif isinstance(data, dict):  # 新版
    #                 yield code, data.get("rules", [])
    #     elif isinstance(alerts, list):
    #         for item in alerts:
    #             code = item.get("stock_code", "UNKNOWN")
    #             rules = item.get("rules", [item])
    #             yield code, rules


    def iter_alerts(alerts):
        if isinstance(alerts, dict):
            for code, data in alerts.items():
                if isinstance(data, list):  # 旧版
                    yield code, data, {}
                elif isinstance(data, dict):  # 新版
                    yield code, data.get("rules", []), data.get("meta", {})
        elif isinstance(alerts, list):
            for item in alerts:
                code = item.get("stock_code", "UNKNOWN")
                rules = item.get("rules", [item])
                meta = item.get("meta", {})
                yield code, rules, meta


    # 遍历规则，兼容旧版 list 和新版 dict
    # for code, rule_list in iter_alerts(alerts_rules_file):
    for code, rule_list, meta in iter_alerts(alerts_rules_file):
        created_time_raw = meta.get("created_at", meta.get("updated_at", ""))
        updated_time_raw = meta.get("updated_at", meta.get("created_at", ""))

        # 转为 datetime 对象，再格式化为 "YYYY-MM-DD HH:MM"
        def format_time(t_str):
            try:
                dt = datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S")
                return dt.strftime("%Y-%m-%d:%H")
            except:
                return t_str  # 若格式不对，则原样返回
        created_time = format_time(created_time_raw)
        updated_time = format_time(updated_time_raw)

        if sina_data_df is not None and not sina_data_df.empty:
            stock_name = sina_data_df.get("name", pd.Series(dtype=object)).get(code, "未知")
        else:
            stock_name = monitor_windows.get(code, {}).get("stock_info", ["", "未知"])[1]

        if isinstance(rule_list, dict) and "rules" in rule_list:
            # meta = rule_list.get("meta", {})
            rules = rule_list.get("rules", [])
        else:
            # meta = {}
            rules = rule_list

        conditions = []
        enabled_states = []
        # created_times = []
        # updated_times = []

        # 只显示开启状态的规则名
        rule_names = []
        for rule in rules:
            field = rule.get("field")
            if field in ("价格", "量", "涨幅"):
                op = rule.get("op", "")
                value = rule.get("value", "")
                conditions.append(f"{field} {op} {value}")
                enabled = rule.get("enabled", False)
                enabled_states.append("开" if enabled else "关")
                # created_times.append(created_time)
                # updated_times.append(updated_time)
                if enabled:
                    rule_names.append(field)  # 仅加入已开启字段

        tree.insert("", "end", values=(
            code,
            stock_name,
            ", ".join(rule_names),                       # ✅ 显示已开启规则名
            ", ".join(conditions),
            "开" if all(e == "开" for e in enabled_states) else "关" if all(e=="关" for e in enabled_states) else "部分开",
            created_time,           # ✅ 直接使用字符串
            updated_time            # ✅ 直接使用字符串
        ))

            # ", ".join(created_time),
            # ", ".join(updated_time)


    # 右键菜单
    def show_menu(event):
        item = tree.identify_row(event.y)
        if not item:
            return

        # 若右键点击项不在选区中，则单独选中；否则保留多选选区
        cur_sel = tree.selection()
        if item not in cur_sel:
            tree.selection_set(item)
            cur_sel = (item,)

        sel_count = len(cur_sel)
        vals = tree.item(cur_sel[0], "values")
        code = vals[0]

        menu = tk.Menu(aw_rules, tearoff=0)
        menu.add_command(label="编辑规则", command=lambda: open_alert_editor(code, parent_win=aw_rules))
        menu.add_command(label="新增规则", command=lambda: open_alert_editor(code, new=True, parent_win=aw_rules))
        menu.add_separator()
        del_label = f"🗑️ 批量删除选中规则 ({sel_count}只) (Delete)" if sel_count > 1 else "🗑️ 删除选中规则 (Delete)"
        menu.add_command(label=del_label, command=lambda: delete_selected_rules(tree))
        menu.add_command(label="❌ 清空所有规则", command=lambda: clear_all_rules(aw_rules))
        menu.post(event.x_root, event.y_root)

    def on_double_click_edit(event):
        sel = tree.selection()
        if not sel:
            return
        vals = tree.item(sel[0], "values")
        code = vals[0]
        open_alert_editor(code, parent_win=aw_rules)

    def on_tree_select(event):
        """处理表格行选择事件"""
        tree = event.widget
        selected_item = tree.selection()
        if selected_item:
            stock_info = tree.item(selected_item[0], 'values')
            stock_code = stock_info[0]
            stock_code = stock_code.zfill(6)
            _updated_time = stock_info[-1]
            send_to_tdx(stock_code, _updated_time)
            logger.info(f"选中股票代码: {stock_code}")
    
    def on_single_click(event):
        tree = event.widget
        row_id = tree.identify_row(event.y)
        if not row_id:
            return
        vals = tree.item(row_id, "values")
        code = vals[0]
        _updated_time = vals[-1]
        send_to_tdx(code, _updated_time)

    # 绑定 Delete 按键直接批量删除
    tree.bind("<Delete>", lambda event: delete_selected_rules(tree))
    tree.bind("<Button-3>", show_menu)
    tree.bind("<Double-1>", on_double_click_edit)
    tree.bind("<<TreeviewSelect>>", on_tree_select)
    tree.bind("<Button-1>", on_single_click)
    # Esc 只关闭当前窗口
    aw_rules.bind("<Escape>", lambda event, w=aw_rules: w.destroy())

    return aw_rules




# ------------------------
# 报警中心窗口
# ------------------------
def alert_treeview_sort_column(col, reverse=False):
    global alert_tree, alert_sort_column, alert_sort_reverse

    try:
        # 记录排序规则
        alert_sort_column = col
        alert_sort_reverse = reverse

        # 取值并排序
        data_list = [(alert_tree.set(k, col), k) for k in alert_tree.get_children('')]

        # 数字优先排序
        try:
            if col in ('dff', 'dff2'):
                def extract_dff_val(v_str):
                    if not v_str or v_str == "-":
                        return -999.0
                    try:
                        return float(v_str.replace('%', ''))
                    except Exception:
                        pass
                    return -999.0
                data_list.sort(key=lambda t: extract_dff_val(t[0]), reverse=reverse)
            elif col == 'Rank':
                def extract_rank_val(v_str):
                    try:
                        return int(v_str)
                    except Exception:
                        pass
                    return 999999
                data_list.sort(key=lambda t: extract_rank_val(t[0]), reverse=reverse)
            else:
                data_list.sort(key=lambda t: float(t[0]), reverse=reverse)
        except ValueError:
            data_list.sort(key=lambda t: t[0], reverse=reverse)

        # 移动排序后的行
        for index, (_, k) in enumerate(data_list):
            alert_tree.move(k, '', index)

        # 更新表头点击回调
        alert_tree.heading(col, command=lambda: alert_treeview_sort_column(col, not reverse))

        # 排序后固定滚动到顶部
        alert_tree.after(10, lambda: alert_tree.yview_moveto(0))

    except Exception as e:
        print(f"[Alert] 排序失败: {e}")

def open_alert_center(is_auto=True):
    global alert_window, alert_tree
    global alert_moniter_bring_front,sina_data_df

    if alert_window and isinstance(alert_window, tk.Toplevel) and alert_window.winfo_exists():
        alert_window.lift()
        return



    alert_moniter_bring_front = True
    stock_code, stock_name, stock_info = None, None, None
    
    # [AL-LINK] 只有在手动打开且开启自动联动时，才在弹出时从主表同步当前选中的股票
    if not is_auto and alert_link_var and alert_link_var.get():
        selected_item = tree.selection()
        if selected_item:
            vals = tree.item(selected_item, 'values')
            if len(vals) >= 2:
                stock_code = vals[1]
                stock_name = vals[2]
                stock_info = vals[1:]

    # 改用局部变量 aw_win
    aw_win = tk.Toplevel(root)
    aw_win.title("报警中心")
    aw_win.withdraw()  # 先隐藏，避免闪到默认(50,50)
    # aw_win.geometry("720x300")
    # 🔹 使用和 monitor 一样的自动记忆位置函数
    window_id = "alert_center"   # <<< 每个窗口一个唯一 ID

    update_position_window(aw_win, window_id)

    # 关键点：设置模态和焦点
    # aw_win.transient(root)   # 父窗口关系
    # aw_win.grab_set()              # 模态，阻止父窗口操作
    # aw_win.focus_force()           # 强制获得焦点
    aw_win.lift()                  # 提升到顶层

    # win_width, win_height = 720 , 300
    # x, y = get_centered_window_position_center(win_width, win_height, parent_win=root)
    # aw_win.geometry(f"{win_width}x{win_height}+{x}+{y}")
    # 再显示出来
    aw_win.deiconify()
    # 保持全局变量引用
    alert_window = aw_win

    
    # 上方快速规则入口
    top_frame = ttk.Frame(aw_win)
    top_frame.pack(fill="x", padx=5, pady=5)
    tk.Label(top_frame, text="股票代码:").pack(side="left")

    # 股票选择 Combobox 初始化
    stock_var = tk.StringVar()
    # 存储股票选择变量供外部联动使用
    alert_window.alert_stock_var = stock_var
    vlist = list(monitor_windows.keys())
    # bug 
    # stock_list_for_combo = [f"{co} {monitor_windows[co]['stock_info'][1]}" for co in vlist]
    stock_list_for_combo = []
    for co in vlist:
        info = monitor_windows.get(co)
        if not info:
            logger.info(f"[DEBUG] monitor_windows 没有 entry: {co}")
            stock_list_for_combo.append(f"{co} 无数据")
            continue

        stock_info = info.get("stock_info")
        if not stock_info or len(stock_info) < 2:
            logger.info(f"[DEBUG] monitor_windows[{co}] 缺少 stock_info: {info}")
            stock_list_for_combo.append(f"{co} 未初始化")
            continue

        stock_list_for_combo.append(f"{co} {stock_info[1]}")


    #1:
    # stock_list_for_combo = [
    #     f"{co} {monitor_windows.get(co, {}).get('stock_info',[None,'未知'])[1]}"
    #     for co in vlist
    # ]

    #2
    # stock_list_for_combo = []
    # for co in vlist:
    #     info = monitor_windows.get(co, {}).get("stock_info", None)
    #     if info and len(info) > 1:
    #         stock_list_for_combo.append(f"{co} {info[1]}")
    #     else:
    #         # 如果缺失，显示 code + "未知"
    #         stock_list_for_combo.append(f"{co} 未知")

    if stock_code and stock_code not in monitor_windows.keys():
        stock_list_for_combo.append(f"{stock_code} {stock_name}")
    stock_entry = ttk.Combobox(top_frame, textvariable=stock_var, values=stock_list_for_combo, width=15)
    if stock_code:
        stock_var.set(f"{stock_code} {stock_name}")
    elif stock_list_for_combo:
        stock_var.set(stock_list_for_combo[0])
    stock_entry.pack(side="left", padx=5)

    # 按钮和规则管理
    tk.Button(top_frame, text="添加/编辑规则", command=lambda sv=stock_var: open_alert_editor(sv.get())).pack(side="left", padx=5)
    tk.Button(top_frame, text="规则管理", command=lambda w=aw_win: open_rules_overview(parent_win=w)).pack(side="left", padx=5)
    
    # [AL-LINK] 报警中心联动状态开关
    tk.Checkbutton(top_frame, text="自动联动", variable=alert_link_var, 
                   command=save_linkage_config, font=('Microsoft YaHei', 9)).pack(side="right", padx=5)
    
    # [LINK-CODE] 是否将代码填入主搜索框
    tk.Checkbutton(top_frame, text="联动代码", variable=link_code_var, 
                   command=on_link_code_changed, font=('Microsoft YaHei', 9)).pack(side="right", padx=5)

    # --- 🚀 [一目了然] 分类统计按键集成栏 (0 遮挡、纯按键分类展示) ---
    btn_bar = tk.Frame(aw_win, bg="#f0f0f0", padx=4, pady=2)
    btn_bar.pack(fill="x", padx=4, pady=(0, 2))

    alert_filter_var = tk.StringVar(value="all")
    aw_win.alert_filter_var = alert_filter_var

    def set_alert_filter(mode):
        alert_filter_var.set(mode)
        refresh_alert_center()

    btn_active = tk.Button(
        btn_bar, text="🔴 报警中 (0)", font=('Microsoft YaHei', 9, 'bold'),
        bg="#ffebee", fg="#b71c1c", activebackground="#ffcdd2", activeforeground="#b71c1c",
        relief="raised", bd=1, padx=8, pady=1, cursor="hand2",
        command=lambda: set_alert_filter("active")
    )
    btn_active.pack(side="left", padx=2)
    aw_win.btn_filter_active = btn_active

    btn_recent = tk.Button(
        btn_bar, text="🟠 近5分钟 (0)", font=('Microsoft YaHei', 9),
        bg="#fff8e1", fg="#e65100", activebackground="#ffe0b2", activeforeground="#e65100",
        relief="raised", bd=1, padx=8, pady=1, cursor="hand2",
        command=lambda: set_alert_filter("recent")
    )
    btn_recent.pack(side="left", padx=2)
    aw_win.btn_filter_recent = btn_recent

    btn_custom = tk.Button(
        btn_bar, text="⭐ 专属监控 (0)", font=('Microsoft YaHei', 9),
        bg="#e1f5fe", fg="#0277bd", activebackground="#b3e5fc", activeforeground="#0277bd",
        relief="raised", bd=1, padx=8, pady=1, cursor="hand2",
        command=lambda: set_alert_filter("custom")
    )
    btn_custom.pack(side="left", padx=2)
    aw_win.btn_filter_custom = btn_custom

    btn_all = tk.Button(
        btn_bar, text="📋 全部 (0)", font=('Microsoft YaHei', 9),
        bg="#ffffff", fg="#333333", activebackground="#e0e0e0", activeforeground="#000000",
        relief="raised", bd=1, padx=8, pady=1, cursor="hand2",
        command=lambda: set_alert_filter("all")
    )
    btn_all.pack(side="left", padx=2)
    aw_win.btn_filter_all = btn_all

    # 右侧快捷批量操作
    btn_clear_all = tk.Button(
        btn_bar, text="❌ 清空", font=('Microsoft YaHei', 9),
        bg="#f5f5f5", fg="#555555", activebackground="#e0e0e0",
        relief="groove", bd=1, padx=6, pady=1, cursor="hand2",
        command=lambda: clear_all_rules(aw_win)
    )
    btn_clear_all.pack(side="right", padx=2)

    btn_batch_del = tk.Button(
        btn_bar, text="🗑️ 批量删除", font=('Microsoft YaHei', 9, 'bold'),
        bg="#ffebee", fg="#b71c1c", activebackground="#ffcdd2", activeforeground="#b71c1c",
        relief="groove", bd=1, padx=6, pady=1, cursor="hand2",
        command=lambda: delete_selected_rules(alert_tree)
    )
    btn_batch_del.pack(side="right", padx=2)

    # 报警列表
    frame = ttk.Frame(aw_win)
    frame.pack(expand=True, fill="both")
    scrollbar = ttk.Scrollbar(frame)
    scrollbar.pack(side="right", fill="y")
    cols = ("时间", "代码", "名称", "次数", "规则(阈值)", "触发值", "dff", "dff2", "Rank", "状态")
    alert_tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended", yscrollcommand=scrollbar.set)
    scrollbar.config(command=alert_tree.yview)
    for c in cols:
        alert_tree.heading(c, text=c, command=lambda col=c: alert_treeview_sort_column(col, False))
        if c in ('触发值', '规则(阈值)'):
            w = get_column_width("alert_tree", c, 120)
            alert_tree.column(c, width=w, anchor="center")
        elif c in ('dff', 'dff2'):
            w = get_column_width("alert_tree", c, 65)
            alert_tree.column(c, width=w, anchor="center")
        elif c == 'Rank':
            w = get_column_width("alert_tree", c, 50)
            alert_tree.column(c, width=w, anchor="center")
        elif c in ('名称', '状态'):
            w = get_column_width("alert_tree", c, 60)
            alert_tree.column(c, width=w, anchor="center")
        else:
            w = get_column_width("alert_tree", c, 45)
            alert_tree.column(c, width=w, anchor="center")
    alert_tree.pack(expand=True, fill="both")
    global after_id

    def reset_timer(event=None):
        """重置倒计时"""
        global after_id
        if after_id is not None:
            # logger.info(f'after_id : {after_id}')
            aw_win.after_cancel(after_id)
        # 重新启动 120 秒倒计时
        after_id = aw_win.after(120*1000, lambda w=aw_win: on_close_alert_monitor(w))
        logger.info("Timer reset due to user action")

    def on_tree_select(event):
        """处理报警中心表格行选择事件"""
        # [AL-LINK] 如果设置了抑制标志（如窗口刚打开时），则跳过本次联动
        if hasattr(alert_tree, '_suppress_linkage') and alert_tree._suppress_linkage:
            alert_tree._suppress_linkage = False
            return
            
        tree = event.widget
        selected_item = tree.selection()
        if selected_item:
            stock_info = tree.item(selected_item, 'values')
            if stock_info and len(stock_info) > 1:
                timestamp = stock_info[0]  #提取时间戳
                stock_code = stock_info[1]
                stock_code = stock_code.zfill(6)
                # 🚀 [IPC UPGRADE] 联动转发时带上时间信息
                _updated_time = stock_info[0] if stock_info[0] else ""
                if isinstance(_updated_time, str) and len(_updated_time) >= 8:
                    timestamp = _updated_time
                else:
                    timestamp = None
                send_to_tdx(stock_code,timestamp)

            # 1. 推送代码到输入框
            # code_entry.delete(0, tk.END)
            # code_entry.insert(0, stock_code)
            if link_code_var and link_code_var.get():
                safe_set_stock_code(code_entry, stock_code)
            
            # 2. 更新其他数据（示例）
            logger.info(f"选中股票代码: {stock_code}")
            time.sleep(0.1)
    
    def on_single_click_alert_center(event):
        global code_entry
        row_id = alert_tree.identify_row(event.y)
        if not row_id:
            return
        vals = alert_tree.item(row_id, "values")
        if not vals or len(vals) < 3:
            return
        timestamp = vals[0]
        code = vals[1]
        name = vals[2]
        # 增加安全防护，防止使用未定义变量 stock_info 并处理时间
        _updated_time = vals[0] if vals[0] else ""
        if isinstance(_updated_time, str) and len(_updated_time) >= 8:
            timestamp = _updated_time
        else:
            timestamp = None
        send_to_tdx(code, timestamp)
        # code_entry.delete(0, tk.END)
        # code_entry.insert(0, code)
        if link_code_var and link_code_var.get():
            safe_set_stock_code(code_entry, code)
        reset_timer()

    # 双击报警 → 聚焦监控窗口
    def on_double_click(event):
        global code_entry
        sel = alert_tree.selection()
        if not sel: return
        vals = alert_tree.item(sel[0], "values")
        code = vals[1]
        name = vals[2]
        # logger.info(f'on_double_click sel : {sel} vals : {vals}')
        send_to_tdx(code)
        # code_entry.delete(0, tk.END)
        # code_entry.insert(0, code)
        if link_code_var and link_code_var.get():
            safe_set_stock_code(code_entry, code)


        if code in monitor_windows.keys():
            win = monitor_windows[code]['toplevel']
        else:
            percent,price, vol = 0.0 , 0.0 , 0
            if sina_data_df is not None and not sina_data_df.empty:
                stock_name = sina_data_df.get("name", pd.Series(dtype=object)).get(code, "未知")
                dd = sina_data_df.loc[code]
                if dd is not None:
                    price = dd.close
                    percent = round((dd.close - dd.llastp) / dd.llastp *100,1)
                    vol = round(dd.turnover/100/10000/100,1)
                    logger.info(f'监控窗口:{stock_code}, {price},{percent},{vol}')
                stock_info = [code, name, 0, 0, percent,price, vol]
            else:
                stock_info = [code, name, 0, 0, 0.0, 0.0, 0]
            win = create_monitor_window(stock_info)['toplevel']

        if win and win.winfo_exists():
            win.lift()
            win.attributes("-topmost", 1)
            win.attributes("-topmost", 0)
            highlight_window(win)


    # 右键菜单 → 专属关注 / 编辑 / 新增 / 批量删除规则
    def show_menu(event):
        item = alert_tree.identify_row(event.y)
        if not item: return

        # 若右键点击项不在选区中，则单独选中；否则保留多选选区
        cur_sel = alert_tree.selection()
        if item not in cur_sel:
            alert_tree.selection_set(item)
            cur_sel = (item,)

        sel_count = len(cur_sel)
        vals = alert_tree.item(cur_sel[0], "values")
        code = str(vals[1]).strip().zfill(6)
        name_val = str(vals[2]).replace("⭐ ", "").strip() if len(vals) > 2 else ""

        menu = tk.Menu(aw_win, tearoff=0)
        if sel_count == 1:
            is_focused = code in custom_focus_stocks
            focus_label = "❌ 取消专属关注" if is_focused else "⭐ 添加专属关注"
            menu.add_command(label=focus_label, command=lambda c=code, n=name_val: toggle_custom_focus_stock(c, n))
        else:
            def batch_toggle_alert_focus():
                for iid in cur_sel:
                    v = alert_tree.item(iid, "values")
                    if v and len(v) > 2:
                        c_item = str(v[1]).strip().zfill(6)
                        n_item = str(v[2]).replace("⭐ ", "").strip()
                        toggle_custom_focus_stock(c_item, n_item)
            menu.add_command(label=f"⭐ 批量设置专属关注 ({sel_count}只)", command=batch_toggle_alert_focus)

        menu.add_separator()
        menu.add_command(label="编辑规则", command=lambda: open_alert_editor(code, parent_win=aw_win, x_root=event.x_root, y_root=event.y_root))
        menu.add_command(label="新增规则", command=lambda: open_alert_editor(code, new=True, parent_win=aw_win, x_root=event.x_root, y_root=event.y_root))
        menu.add_separator()
        del_label = f"🗑️ 批量删除选中规则 ({sel_count}只) (Delete)" if sel_count > 1 else "🗑️ 删除选中规则 (Delete)"
        menu.add_command(label=del_label, command=lambda: delete_selected_rules(alert_tree))
        menu.add_command(label="❌ 清空所有规则", command=lambda: clear_all_rules(aw_win))
        menu.post(event.x_root, event.y_root)

    # 绑定 Delete 按键直接批量删除
    alert_tree.bind("<Delete>", lambda event: delete_selected_rules(alert_tree))
    alert_tree.bind("<<TreeviewSelect>>", on_tree_select)
    alert_tree.bind("<Double-1>", on_double_click)
    alert_tree.bind("<Button-3>", show_menu)
    alert_tree.bind("<Button-1>", on_single_click_alert_center)
    alert_tree.bind("<ButtonRelease-1>", lambda event: save_window_positions())

    # [AL-LINK] 如果是手动打开窗口，设置抑制标志，防止第一次刷新自动选中导致联动；
    # 如果是自动弹出（is_auto=True），则不设置抑制，以便在开启自动联动时能立即跳转。
    if not is_auto:
        alert_tree._suppress_linkage = True

    # Esc 只关闭当前 aw_win，不影响父窗口
    aw_win.bind("<Escape>", lambda e, w=aw_win: on_close_alert_monitor(w))
    aw_win.protocol("WM_DELETE_WINDOW", lambda w=aw_win: on_close_alert_monitor(w))
    # aw_win.after(120*1000,  lambda  w=aw_win: on_close_alert_monitor(w))
    # 启动初始倒计时
    after_id = aw_win.after(120*1000, lambda w=aw_win: on_close_alert_monitor(w))
    # 强制渲染
    aw_win.update_idletasks()
    aw_win.after(100, refresh_alert_center)


def get_alert_status(stock_code):
    rules = alerts_rules.get(stock_code, [])
    if not rules:
        return "未设计"  # 没有设计报警
    if any(rule.get("enabled", False) for rule in rules):
        return "开启"
    return "关闭"


def calc_alert_window_position(win_width, win_height, x_root=None, y_root=None, parent_win=None):
    """
    根据鼠标/父窗口位置，计算报警窗口在多屏环境下的显示位置
    """
    # 默认取主屏
    screen = get_monitor_by_point(0, 0)
    x = screen["left"] + (screen["width"] - win_width) // 2
    y = screen["top"] + (screen["height"] - win_height) // 2

    # --- 鼠标右键优先 ---
    if x_root is not None and y_root is not None:
        screen = get_monitor_by_point(x_root, y_root)
        x = x_root
        y = y_root
        if x + win_width > screen["right"]:
            x = max(screen["left"], x_root - win_width)
        if y + win_height > screen["bottom"]:
            y = max(screen["top"], y_root - win_height)

    # --- 父窗口位置 ---
    elif parent_win is not None:
        parent_win.update_idletasks()
        px = parent_win.winfo_x()
        py = parent_win.winfo_y()
        pw = parent_win.winfo_width()
        ph = parent_win.winfo_height()

        screen = get_monitor_by_point(px, py)
        if px <= 1 or py <= 1:  # 未渲染时 fallback
            x = screen["left"] + (screen["width"] - win_width) // 2
            y = screen["top"] + (screen["height"] - win_height) // 2
        else:
            x = px + pw // 2 - win_width // 2
            y = py + ph // 2 - win_height // 2

    # --- 边界检查 ---
    if x + win_width > screen["right"]:
        x = screen["right"] - win_width
    if y + win_height > screen["bottom"]:
        y = screen["bottom"] - win_height
    if x < screen["left"]:
        x = screen["left"]
    if y < screen["top"]:
        y = screen["top"]

    return x, y



def ensure_alert_rules(code, price, percent, vol, alerts_rules, alerts_history, default_deltas, new=False, master=None):
    """
    确保股票监控规则存在（新版结构支持 meta 信息）
    """
    # now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now = datetime.now().strftime("%Y-%m-%d")
    existing = alerts_rules.get(code, None)

    # 🟢 如果是旧格式（list）
    if isinstance(existing, list):
        rules = existing
        meta = {
            "created_at": now,
            "updated_at": now,
            "created_price": float(price),
            "created_percent": float(percent),
            "created_vol": float(vol),
            "updated_price": float(price),
            "updated_percent": float(percent),
            "updated_vol": float(vol)
        }
    # 🟢 新格式（dict，包含meta和rules）
    elif isinstance(existing, dict):
        rules = existing.get("rules", [])
        meta = existing.get("meta", {})
        meta.setdefault("created_at", now)
        meta.setdefault("created_price", float(price))
        meta.setdefault("created_percent", float(percent))
        meta.setdefault("created_vol", float(vol))
    else:
        rules, meta = [], {
            "created_at": now,
            "updated_at": now,
            "created_price": float(price),
            "created_percent": float(percent),
            "created_vol": float(vol),
            "updated_price": float(price),
            "updated_percent": float(percent),
            "updated_vol": float(vol)
        }

    # ========== 🟡 情况1：请求新建或重置 ==========
    if new:
        reset = True
        if rules:  # 仅在已有规则时才弹窗确认
            msg = f"是否重置股票 {code} 的监控规则？\n（将恢复为仅价格开启的默认配置）"
            reset = messagebox.askyesno("确认重置规则", msg, parent=master)

        if reset:
            rules = [
                {"field": "价格", "op": ">=", "value": float(price), "enabled": True,  "delta": default_deltas["价格"]},
                {"field": "涨幅", "op": ">=", "value": float(percent), "enabled": False, "delta": default_deltas["涨幅"]},
                {"field": "量",   "op": ">=", "value": float(vol),    "enabled": False, "delta": default_deltas["量"]},
            ]
            meta.update({
                "created_at": now,
                "updated_at": now,
                "created_price": float(price),
                "created_percent": float(percent),
                "created_vol": float(vol),
                "updated_price": float(price),
                "updated_percent": float(percent),
                "updated_vol": float(vol)
            })
            alerts_rules[code] = {"meta": meta, "rules": rules}
            return rules

    # ========== 🟢 情况2：没有旧规则 ==========
    if not rules:
        rules = [
            {"field": "价格", "op": ">=", "value": float(price), "enabled": True,  "delta": default_deltas["价格"]},
            {"field": "涨幅", "op": ">=", "value": float(percent), "enabled": False, "delta": default_deltas["涨幅"]},
            {"field": "量",   "op": ">=", "value": float(vol),    "enabled": False, "delta": default_deltas["量"]},
        ]
        alerts_rules[code] = {"meta": meta, "rules": rules}
        return rules

    # ========== 🟢 情况3：已有规则，仅更新值 ==========
    for rule in rules:
        f = rule["field"]
        if f == "价格":
            rule["value"] = float(price)
            rule["delta"] = default_deltas["价格"]
        elif f == "涨幅":
            rule["value"] = float(percent)
            rule["delta"] = default_deltas["涨幅"]
        elif f == "量":
            rule["value"] = float(vol)
            rule["delta"] = default_deltas["量"]

    meta.update({
        "updated_at": now,
        "updated_price": float(price),
        "updated_percent": float(percent),
        "updated_vol": float(vol)
    })

    alerts_rules[code] = {"meta": meta, "rules": rules}
    return rules

def parse_stock_list(info):
    """
    安全解析 stock_info：
    格式：[code, name, x, x, percent, price, vol, ...]
    并将 '', None 自动转换成 0
    """
    
    def safe_num(v):
        """把 '', ' ', None 转成 0，并确保能转成 float"""
        if v is None or v == '' or v == ' ':
            return 0
        try:
            return float(v)
        except:
            return 0

    code = info[0]
    name = info[1]

    percent = safe_num(info[4] if len(info) > 4 else 0)
    price   = safe_num(info[5] if len(info) > 5 else 0)
    vol     = safe_num(info[6] if len(info) > 6 else 0)

    return code, name, percent, price, vol



def open_alert_editor(stock_code, new=False,stock_info=None,parent_win=None, x_root=None, y_root=None):
    global alerts_rules,alert_window
    # ------------------ 数据处理 ------------------
    # 简化数据获取，使其能正常运行
    # --- 1. 准备规则 ---
    # orig_rules = alerts_rules.get(code, [])
    global sina_data_df
    orig_rules = alerts_rules.copy()

    def safe_float(v, default=0.0):
        if v is None or str(v).strip() in ('', '--', 'None'):
            return default
        try:
            return float(v)
        except Exception:
            return default

    price, percent, vol = 5.0, 1.0, 1
    if new and stock_info is not None:
        if stock_code in alerts_rules.keys():
            del alerts_rules[stock_code]
        logger.info(f'stock_info:{stock_info}')
        code, name, *_ , percent,price, vol = stock_info
        price = safe_float(price)
        percent = safe_float(percent)
        vol = safe_float(vol)
        if price < 0.1:
            # 优先从 sina_data_df 获取最新行情
            if sina_data_df is not None and not sina_data_df.empty and code in sina_data_df.index:
                # stock_name = sina_data_df.get("name", pd.Series(dtype=object)).get(code, "未知")
                dd = sina_data_df.loc[code]
                price = safe_float(dd.close)
                percent = round((price - safe_float(dd.llastp)) / safe_float(dd.llastp) * 100, 1) if safe_float(dd.llastp) != 0 else 0.0
                vol = round(safe_float(dd.turnover) / 100 / 10000 / 100, 1)
            # 如果 sina_data_df 无数据，则从 monitor_windows 获取已有 stock_info
            elif code in monitor_windows:
                stock_info = monitor_windows[code].get('stock_info', [code, name, 0, 0, 0.0, 0.0, 0])
                _, _, _, _, percent, price, vol = stock_info
                price = safe_float(price)
                percent = safe_float(percent)
                vol = safe_float(vol)
            # 如果都没有，使用默认值
        # code, name, *_ , percent,price, vol = stock_info

    elif not stock_code == '':
        try:
            # logger.info(f'2:{stock_info[-3]}')
            if stock_info is not None:
                code, name, *_ , percent,price, vol = stock_info
                price = safe_float(price)
                percent = safe_float(percent)
                vol = safe_float(vol)
            # 如果 stock_code 是字符串，格式 "CODE NAME"
            elif not isinstance(stock_code, (list, tuple)) and len(stock_code.split()) == 2:
                code, name = stock_code.split()
                # percent, price, vol = 0.0, 0.0, 0

                # 优先从 sina_data_df 获取最新行情
                if sina_data_df is not None and not sina_data_df.empty and code in sina_data_df.index:
                    # stock_name = sina_data_df.get("name", pd.Series(dtype=object)).get(code, "未知")
                    dd = sina_data_df.loc[code]
                    price = safe_float(dd.close)
                    percent = round((price - safe_float(dd.llastp)) / safe_float(dd.llastp) * 100, 1) if safe_float(dd.llastp) != 0 else 0.0
                    vol = round(safe_float(dd.turnover) / 100 / 10000 / 100, 1)

                # 如果 sina_data_df 无数据，则从 monitor_windows 获取已有 stock_info
                elif code in monitor_windows:
                    stock_info = monitor_windows[code].get('stock_info', [code, name, 0, 0, 0.0, 0.0, 0])
                    _, _, _, _, percent, price, vol = stock_info
                    price = safe_float(price)
                    percent = safe_float(percent)
                    vol = safe_float(vol)

                # 如果都没有，使用默认值
                else:
                    # stock_name = name
                    percent, price, vol = 0.0, 0.0, 0

            elif isinstance(stock_code, (list, tuple)) and len(stock_code) == 5:
                code, _ , percent,price, vol = stock_code
                price = safe_float(price)
                percent = safe_float(percent)
                vol = safe_float(vol)
                logger.info(f'price : {price},percent:{percent}, vol:{vol}')

            elif isinstance(stock_code, (list, tuple)) and len(stock_code) >= 7:
                code, name, percent, price, vol = parse_stock_list(stock_code)
                price = safe_float(price)
                percent = safe_float(percent)
                vol = safe_float(vol)
            else:
                code = stock_code
                stock_info = monitor_windows.get(code, {}).get('stock_info', [code, 0, 0, 0, 1, 5, 1])
                code, name, percent, price, vol = parse_stock_list(stock_info)
                price = safe_float(price)
                percent = safe_float(percent)
                vol = safe_float(vol)
                if percent == 0 or price == 0:
                    if code in monitor_windows.keys():
                        stock_info = monitor_windows.get(code, {}).get('stock_info', [code, 0, 0, 0, 1, 5, 1])
                        _, _, _, _, percent,price, vol = stock_info
                        price = safe_float(price)
                        percent = safe_float(percent)
                        vol = safe_float(vol)
            if safe_float(vol) == 0.0:
                vol = 0.8
        except (ValueError, IndexError):
            # 处理可能的解包错误
            code = stock_code
    else:
        toast_message(alert_window, "请先选择一个股票代码。")
        return
    # -------------------------------------------------------------
    logger.info(f'code: {code}')
    send_to_tdx(code)


    if parent_win is None:
        parent_win = root  # 默认主窗口


    editor = tk.Toplevel(root)
    editor.title(f"设置报警规则 -{name} {code}")
    editor.withdraw()  # 先隐藏，避免闪到默认(50,50)

    # 关键点：设置模态和焦点
    # editor.transient(parent_win)   # 父窗口关系
    # editor.grab_set()              # 模态，阻止父窗口操作
    # editor.focus_force()           # 强制获得焦点
    editor.lift()                  # 提升到顶层

    win_width, win_height = 500, 300
    x, y = get_centered_window_position_center(win_width, win_height, parent_win=parent_win)
    editor.geometry(f"{win_width}x{win_height}+{x}+{y}")
    # screen_width, screen_height = get_monitors_info()
    # 再显示出来
    editor.deiconify()

    editor.geometry(f"{win_width}x{win_height}+{x}+{y}")
    editor.title(f"设置报警规则 - {name} {code}")


    # 统一风格
    style = ttk.Style()
    style.configure("TButton", padding=5)
    style.configure("TLabel", padding=5)

    # rules = alerts_rules.get(code)
    rule_entry = alerts_rules.get(code, {})
    if isinstance(rule_entry, dict):
        rules = rule_entry.get("rules", [])
    else:
        rules = rule_entry or []


    if not rules or new:
        # now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now_str = datetime.now().strftime("%Y-%m-%d")
        # 创建默认规则
        rules = [
            {"field": "价格", "op": ">=", "value": float(price), "enabled": True,  "delta": default_deltas["价格"]},
            {"field": "涨幅", "op": ">=", "value": float(percent),"enabled": False, "delta": default_deltas["涨幅"]},
            {"field": "量",   "op": ">=", "value": float(vol),    "enabled": False, "delta": default_deltas["量"]},
        ]
        # 新版格式：同时添加 meta
        alerts_rules[code] = {
            "meta": {
                "created_at": now_str,
                "updated_at": now_str,
                "created_price": float(price),
                "created_percent": float(percent),
                "created_vol": float(vol),
                "updated_price": float(price),
                "updated_percent": float(percent),
                "updated_vol": float(vol)
            },
            "rules": rules
        }



    # 创建一个 Frame 来容纳规则列表
    rules_frame = ttk.Frame(editor, padding=10)
    rules_frame.pack(fill=tk.BOTH, expand=True)

    entries = []

    def validate_float(P):
        if P == "":  # 允许空
            return True
        # 允许类似 "-", "2.", "-3."
        P = P.replace("．", ".")  # 替换全角点
        try:
            float(P)
            return True
        except ValueError:
            return False

    vcmd = rules_frame.register(validate_float)

    def make_adjust_fn(val_var, pct):
        return lambda: val_var.set(round(val_var.get() * (1 + pct), 2))

    def add_rule(field="价格", op=">=", value=0.0, enabled=True, delta=1):
        if delta is None:
            delta = default_deltas.get(field, 0.5)

        row = len(entries)

        # 启用/禁用
        enabled_var = tk.BooleanVar(value=enabled)
        ttk.Checkbutton(rules_frame, variable=enabled_var).grid(row=row, column=0, padx=2)

        # 字段选择
        field_var = tk.StringVar(value=field)
        ttk.Combobox(rules_frame, textvariable=field_var,
                     values=["价格", "涨幅", "量"], width=10).grid(row=row, column=1, padx=2)

        # 操作符选择
        op_var = tk.StringVar(value=op)
        ttk.Combobox(rules_frame, textvariable=op_var,
                     values=[">=", "<="], width=5).grid(row=row, column=2, padx=2)



        # 值输入
        val_var = tk.DoubleVar(value=value)
        # val_var = tk.StringVar(value=value)
        ttk.Spinbox(rules_frame, textvariable=val_var, from_=-100, to=100,
                    increment=0.1, width=10,validate="key",validatecommand=(vcmd, "%P")).grid(row=row, column=3, padx=2)


        def get_limit_price(stock_code, last_close):
            """
            stock_code: '600001', '300123', '688888'
            last_close: 昨日收盘价
            返回 (涨停价, 跌停价)
            """
            code = str(stock_code)
            pct_up = 0.1  # 默认 10%
            
            if code.startswith('688') or code.startswith('8'):  # 科创板 / 8开头
                pct_up = 0.2
            elif code.startswith('300'):  # 创业板
                pct_up = 0.1
            elif code.startswith('430'):  # 北交所
                pct_up = 0.3

            # 计算涨跌停
            limit_up = round(last_close * (1 + pct_up), 2)
            limit_down = round(last_close * (1 - pct_up), 2)
            return limit_up, limit_down


        # 根据字段设置按钮文本和增量
        if field_var.get() == "价格":
            plus_delta, minus_delta = 0.01, -0.01  # 百分比
            plus_text, minus_text = "+1%", "-1%"
        elif field_var.get() == "涨幅":
            plus_delta, minus_delta = 1, -1
            plus_text, minus_text = "+1", "-1"
        elif field_var.get() == "量":
            plus_delta, minus_delta = 0.5, -0.5
            plus_text, minus_text = "+0.5", "-0.5"

        # 调整函数
        def make_adjust_fn(val_var, delta, is_percent=False):
            def fn():
                try:
                    val = float(val_var.get())
                    if is_percent:
                        val = round(val * (1 + delta), 2)
                    else:
                        val = round(val + delta, 2)
                    val_var.set(val)
                except:
                    pass
            return fn

        # 创建按钮
        ttk.Button(rules_frame, text=minus_text, width=5,
                   command=make_adjust_fn(val_var, minus_delta, field_var.get()=="价格")).grid(row=row, column=4)
        ttk.Button(rules_frame, text=plus_text, width=5,
                   command=make_adjust_fn(val_var, plus_delta, field_var.get()=="价格")).grid(row=row, column=5)

        # delta 输入
        delta_var = tk.DoubleVar(value=delta)
        # delta_var = tk.StringVar(value=delta)
        ttk.Spinbox(rules_frame, textvariable=delta_var, from_=-10.01, to=100,
                    increment=0.1, width=8,validate="key",validatecommand=(vcmd, "%P")).grid(row=row, column=6, padx=5)

        entries.append({
            "field_var": field_var,
            "op_var": op_var,
            "val_var": val_var,
            "enabled_var": enabled_var,
            "delta_var": delta_var
        })

    def save_rule():
        new_rules = []
        for entry in entries:
            new_rules.append({
                "field": entry["field_var"].get(),
                "op": entry["op_var"].get(),
                "value": entry["val_var"].get(),
                "enabled": entry["enabled_var"].get(),
                "delta": entry["delta_var"].get()
            })

        # now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now = datetime.now().strftime("%Y-%m-%d")
        meta = {
            "updated_at": now,
            "updated_price": float(price),
            "updated_percent": float(percent),
            "updated_vol": float(vol)
        }

        existing = alerts_rules.get(code, {})
        if isinstance(existing, dict) and "meta" in existing:
            meta = {**existing["meta"], **meta}

        alerts_rules[code] = {"meta": meta, "rules": new_rules}
        save_alerts()
        toast_message(alert_window, f"{code} 报警规则已保存")
        editor.destroy()


    def del_rule():

        if code in alerts_rules.keys():
            logger.info(f"删除规则: {alerts_rules[code]}")
            del alerts_rules[code]

        # 删除 entries 里的控件（逐一销毁 UI）
        for entry in entries:
            for widget in entry.get("widgets", []):  # widgets 存放该行的 Spinbox/Button/Checkbutton 等
                widget.destroy()
        entries.clear()
        save_alerts()
        toast_message(alert_window, f"{code} 所有规则已删除")
        # 关闭规则编辑窗口
        editor.destroy()

    # 渲染已有规则
    for rule in rules:
        add_rule(
            field=rule.get("field", "价格"),
            op=rule.get("op", ">="),
            value=rule.get("value", 0.0),
            enabled=rule.get("enabled", True),
            delta=rule.get("delta", default_deltas.get(rule.get("field", "价格"), 0.5))
        )

    def cancel_rule():
        global alerts_rules
        alerts_rules = orig_rules
        editor.destroy()
    # 控制按钮区域

    button_frame = ttk.Frame(editor, padding=(10, 5))
    button_frame.pack(fill=tk.X)
    
    ttk.Button(button_frame, text="保存", command=save_rule).pack(side=tk.LEFT, padx=5)
    ttk.Button(button_frame, text="添加规则", command=lambda: add_rule()).pack(side=tk.LEFT, padx=5)
    ttk.Button(button_frame, text="删除规则", command=lambda: del_rule()).pack(side=tk.RIGHT, padx=5)
    ttk.Button(button_frame, text="取消", command=lambda: cancel_rule()).pack(side=tk.RIGHT, padx=5)
    # 绑定 Delete 按键
    # editor.bind("<Delete>", lambda event: del_rule(tree))
    editor.protocol("WM_DELETE_WINDOW", lambda: cancel_rule())
    # 按 Esc 关闭窗口
    editor.bind("<Escape>", lambda event: cancel_rule())

    return editor

def refresh_alert_rules_ui(stock_code):
    """
    刷新监控中心规则显示，并在每条规则旁边添加开关，
    控制报警启用状态
    """
    rules = alerts_rules.get(stock_code, [])
    # 先清空树
    for item in alert_tree.get_children():
        alert_tree.delete(item)

    for i, rule in enumerate(rules):
        # 创建 BooleanVar 与 rule['enabled'] 绑定
        var = BooleanVar(value=rule.get('enabled', True))

        # 切换开关时更新 rule['enabled']
        def toggle_rule(var=var, rule=rule):
            rule['enabled'] = var.get()
            logger.info(f"{rule['field']} 开关状态: {rule['enabled']}")

        # 在 Treeview 中插入规则信息
        alert_tree.insert("", "end", iid=f"{stock_code}_{i}",
                          values=(rule['field'], rule['op'], rule['value']))

        # 在 Treeview 指定列添加 Checkbutton 控件
        chk = Checkbutton(alert_tree, variable=var, command=toggle_rule)
        # 假设 column=3 是开关列
        alert_tree.window_create(f"{stock_code}_{i}", column=3, window=chk)


def get_rules(code):
    r = alerts_rules.get(code)
    if not r:
        return []
    if isinstance(r, dict) and "rules" in r:
        return r["rules"]
    elif isinstance(r, list):
        return r
    return []
# -----------------------------
# 检查单只股票是否触发报警
# -----------------------------
# 全局 set，存放所有已经插入过的警报（防止重复插入）
inserted_alert_keys = set()

def check_alert(stock_code, price, change, volume, name=None):
    """
    检查股票是否触发报警规则，并使用冷却机制。
    delta 用于判断最小变化量触发报警。
    """
    global alerts_rules, alerts_history, alerts_buffer, monitor_windows, last_alert_times
    global inserted_alert_keys,ALERT_COOLDOWN
    if stock_code not in alerts_rules.keys():
        return  # 无规则直接返回

    # 有监控窗口才检查开关
    if stock_code in alerts_enabled and not alerts_enabled[stock_code].get():
        return

    if name is None:
        name = monitor_windows.get(stock_code, {}).get('stock_info', [stock_code, ''])[1]

    val_map = {'价格': price, '涨幅': change, '量': volume}
    
    # for rule in alerts_rules[stock_code]:
    for rule in get_rules(stock_code):
        if not rule.get('enabled', True):
            continue

        field = rule.get('field', '')
        raw_val = val_map.get(field)
        if raw_val is None:
            continue  # 数据缺失就跳过

        # 🚀 [类型安全] 将 raw_val 安全转换为标量 float (防御 ndarray / Series / str)
        try:
            if hasattr(raw_val, 'values'):
                raw_val = raw_val.values
            if isinstance(raw_val, np.ndarray):
                if raw_val.size == 0:
                    continue
                raw_val = raw_val.item(0)
            val = float(raw_val)
            if np.isnan(val):
                continue
        except (ValueError, TypeError):
            continue

        # 🚀 [类型安全] 将 rule['value'] 转换为 float
        try:
            target_val = float(rule.get('value', float('nan')))
            if np.isnan(target_val):
                continue
        except (ValueError, TypeError):
            continue

        # 🚀 [类型安全] 将 delta 转换为 float
        try:
            delta_threshold = float(rule.get('delta', 0.0))
        except (ValueError, TypeError):
            delta_threshold = 0.0

        # 计算变化量 delta
        last_val_key = (stock_code, field)
        last_val_entry = last_alert_times.get(last_val_key, {}).get('last_val', None)

        # 如果有上一次的值，检查变化量
        if last_val_entry is not None:
            try:
                last_val_f = float(last_val_entry)
                if abs(val - last_val_f) < delta_threshold:
                    continue  # 未达到变化量阈值，不触发
            except (ValueError, TypeError):
                pass

        # 计算触发状态
        op = rule.get('op', '>=')
        triggered = (op == '>=' and val >= target_val) or (op == '<=' and val <= target_val)
        status_text = f"{field} {op} {target_val}"

        key = (stock_code, field, rule['op'], rule['value'])
        now = datetime.now()
        last_time = last_alert_times.get(key, {}).get('time')

        # 冷却判断
        if last_time and (now - last_time).total_seconds() < ALERT_COOLDOWN:
            # alerts_buffer.append({
            #     'time': now.strftime('%H:%M:%S'),
            #     'stock_code': stock_code,
            #     'name': name,
            #     'field': field,
            #     'value': val,
            #     'delta': abs(val - last_val) if last_val is not None else 0,
            #     'status': status_text,
            #     'rule': rule
            # })
            continue

        if triggered:
            # 生成唯一键用于去重（你也可以加 name、delta 等）
            unique_key = f"{now.strftime('%H:%M:%S')}-{stock_code}-{status_text}"

            # --- 如果之前已经插入过，不再插入 ---
            if unique_key in inserted_alert_keys:
                continue  
            # logger.info(f'unique_key: {unique_key}')
            # --- 标记为已插入 ---
            inserted_alert_keys.add(unique_key)

            # 记录报警时间和最新值
            last_alert_times[key] = {'time': now, 'last_val': val}
            last_alert_times[last_val_key] = {'time': now, 'last_val': val}

            calc_delta = abs(val - last_val_f) if last_val_entry is not None else 0.0
            alert_entry = {
                'time': now.strftime('%H:%M:%S'),
                'stock_code': stock_code,
                'name': name,
                'field': field,
                'value': val,
                'delta': calc_delta,
                'status': status_text,
                'rule': rule
            }

            alerts_history.append(alert_entry)
            alerts_buffer.append(alert_entry)

            # 高亮监控窗口
            if stock_code in monitor_windows:
                win = monitor_windows[stock_code]['toplevel']
                flash_title(win, stock_code, name)
                highlight_window(win)


# -----------------------------
# 刷新报警中心
# -----------------------------
def refresh_alert_center():
    global alert_window, alert_tree, alerts_history, alerts_rules, sina_data_df, monitor_windows
    if not alert_window or not alert_window.winfo_exists() or alert_tree is None:
        return

    # 1. 记住当前选中的 stock_code 和 focused stock_code
    prev_selected_code = None
    selected_items = alert_tree.selection()
    if selected_items:
        vals = alert_tree.item(selected_items[0], "values")
        if vals and len(vals) > 1:
            prev_selected_code = vals[1]

    prev_focused_code = None
    focused_item = alert_tree.focus()
    if focused_item:
        vals = alert_tree.item(focused_item, "values")
        if vals and len(vals) > 1:
            prev_focused_code = vals[1]

    # 清空并设置现代分级 tag 配色（彻底告别全屏大黄底）
    alert_tree.delete(*alert_tree.get_children())
    alert_tree.tag_configure("active_alert", background="#FFEBEE", foreground="#C62828")   # 🔴 正在实时报警，浅粉红底深红字
    alert_tree.tag_configure("recent_alert", background="#FFF8E1", foreground="#E65100")   # 🟠 近5分钟刚触发，浅米黄底深橙字
    alert_tree.tag_configure("history_alert", background="#FFFFFF", foreground="#212121")  # ⚪ 历史记录/监控中，白底深灰字
    alert_tree.tag_configure("disabled_alert", background="#F5F5F5", foreground="#9E9E9E") # ⏸️ 已关闭，浅灰底灰字
    alert_tree.tag_configure("strong_up", background="#E8F5E9", foreground="#2E7D32")      # 强势拉升，浅清新绿
    alert_tree.tag_configure("strong_down", background="#ECEFF1", foreground="#455A64")    # 破位下杀，浅青灰

    # 取最近若干条记录（按时间倒序），按股票分组
    recent = alerts_history[-500:]
    grouped = {}
    for alert in reversed(recent):
        code = alert.get("stock_code", "")
        if not code:
            continue
        grouped.setdefault(code, []).append(alert)

    # 确保所有在 alerts_rules 中有规则的股票也能被呈现
    for r_code in alerts_rules.keys():
        if r_code not in grouped:
            grouped[r_code] = []

    now_dt = datetime.now()
    active_stocks_info = []
    recent_stocks_count = 0
    custom_stocks_count = 0
    total_monitored_count = 0

    processed_rows = []

    for code, alerts in grouped.items():
        # 获取规则列表与元数据
        rule_entry = alerts_rules.get(code, {})
        rule_list = rule_entry.get("rules", []) if isinstance(rule_entry, dict) else (rule_entry if isinstance(rule_entry, list) else [])
        if not rule_list:
            continue

        total_monitored_count += 1
        meta = rule_entry.get("meta", {}) if isinstance(rule_entry, dict) else {}
        is_custom = bool((code in custom_focus_stocks) or meta.get("is_custom", False))
        if is_custom:
            custom_stocks_count += 1

        # 股票名称与实时行情（多源兼容：新浪H5快照 / 监控小窗口）
        raw_name = "未知"
        cur_price = None
        cur_pct = None
        cur_vol = None
        if sina_data_df is not None and not sina_data_df.empty:
            # 1. 股票名称
            name_col = sina_data_df.get("name")
            if name_col is not None and code in name_col.index:
                raw_name = str(name_col.get(code, "未知"))
            
            # 2. 价格 (close / 现价 / price / trade / buy)
            for p_col in ("close", "现价", "price", "trade", "buy"):
                if p_col in sina_data_df.columns and code in sina_data_df.index:
                    try:
                        p_val = float(sina_data_df[p_col].get(code, float("nan")))
                        if not np.isnan(p_val) and p_val > 0:
                            cur_price = p_val
                            break
                    except Exception:
                        pass

            # 3. 涨幅 (涨幅 / percent / 由 close 与 llastp 实时精准计算)
            for pct_col in ("涨幅", "percent"):
                if pct_col in sina_data_df.columns and code in sina_data_df.index:
                    try:
                        pct_val = float(sina_data_df[pct_col].get(code, float("nan")))
                        if not np.isnan(pct_val):
                            cur_pct = pct_val
                            break
                    except Exception:
                        pass
            if cur_pct is None and cur_price is not None and "llastp" in sina_data_df.columns and code in sina_data_df.index:
                try:
                    lp = float(sina_data_df["llastp"].get(code, float("nan")))
                    if not np.isnan(lp) and lp > 0:
                        cur_pct = round((cur_price - lp) / lp * 100.0, 2)
                except Exception:
                    pass

            # 4. 成交量/额 (转换为与报警规则对齐的“亿元”标量)
            if "turnover" in sina_data_df.columns and code in sina_data_df.index:
                try:
                    to_val = float(sina_data_df["turnover"].get(code, float("nan")))
                    if not np.isnan(to_val):
                        cur_vol = round(to_val / 100.0 / 10000.0 / 100.0, 2)
                except Exception:
                    pass
            elif "volume" in sina_data_df.columns and code in sina_data_df.index:
                try:
                    v_val = float(sina_data_df["volume"].get(code, float("nan")))
                    if not np.isnan(v_val):
                        cur_vol = round(v_val / 100.0, 1)  # 手
                except Exception:
                    pass
        else:
            raw_name = monitor_windows.get(code, {}).get("stock_info", ["", "未知"])[1]

        # 专属特定股票展示 ⭐ 前缀
        disp_name = f"⭐ {raw_name}" if is_custom else raw_name

        # 计算时间差
        time_txt = alerts[0].get("time", "") if alerts else ""
        elapsed_sec = 999999
        if time_txt:
            try:
                t_parts = [int(p) for p in time_txt.split(":")]
                alert_dt = now_dt.replace(hour=t_parts[0], minute=t_parts[1], second=t_parts[2], microsecond=0)
                diff = (now_dt - alert_dt).total_seconds()
                elapsed_sec = diff if diff >= 0 else diff + 86400
            except Exception:
                elapsed_sec = 999999

        # 构造规则描述与实时满足度判定
        conds = []
        val_parts = []
        active_fields = []
        is_now_satisfy = False

        val_map = {"价格": cur_price, "涨幅": cur_pct, "量": cur_vol}

        for rule in rule_list:
            field = rule.get("field", "")
            if field in ("价格", "涨幅", "量"):
                op = rule.get("op", "")
                val = rule.get("value", "")
                conds.append(f"{field}{op}{val}")

                # 检查最新实时行情是否仍满足报警阈值
                rule_enabled = rule.get("enabled", False)
                if rule_enabled:
                    rt_val = val_map.get(field)
                    try:
                        target_f = float(val)
                        if rt_val is not None and not np.isnan(rt_val):
                            if (op == ">=" and rt_val >= target_f) or (op == "<=" and rt_val <= target_f):
                                is_now_satisfy = True
                                active_fields.append(f"{field}:{rt_val:.1f}")
                    except Exception:
                        pass

        rule_str = ", ".join(conds) if conds else "无规则"

        # 提取最近触发值显示
        for alert in alerts:
            f = alert.get("field", "")
            v = alert.get("value", "")
            if f and f not in [vp.split(":")[0] for vp in val_parts]:
                try:
                    val_parts.append(f"{f}:{float(v):.1f}")
                except Exception:
                    val_parts.append(f"{f}:{v}")
        val_str = ", ".join(val_parts) if val_parts else ("实时:" + ", ".join(active_fields) if active_fields else "-")

        # 状态判定 (4 级状态阶梯)
        is_enabled = any(rule.get("enabled", False) for rule in rule_list)
        is_all_enabled = all(rule.get("enabled", False) for rule in rule_list)
        
        is_active = is_enabled and (is_now_satisfy or elapsed_sec <= 90)
        is_recent = is_enabled and not is_active and (elapsed_sec <= 300)

        if is_active:
            active_stocks_info.append(raw_name)
        if is_recent or is_active:
            recent_stocks_count += 1

        if not is_enabled:
            status_text = "⏸️ 已关闭"
            tag = "disabled_alert"
        elif is_active:
            status_text = "🔴 报警中" + (f"({active_fields[0]})" if active_fields else "")
            tag = "active_alert"
        elif is_recent:
            status_text = "🟠 刚触发"
            tag = "recent_alert"
        elif len(alerts) > 0:
            status_text = f"⚪ 监控中({len(alerts)}次)"
            tag = "history_alert"
        else:
            status_text = "⚪ 监控中"
            tag = "history_alert"

        # --- 获取全局强度数据 ---
        dff_val = 0.0
        dff2_val = 0.0
        rank_val = 0.0
        if 'GLOBAL_TOP_ALL' in globals() and GLOBAL_TOP_ALL is not None and not GLOBAL_TOP_ALL.empty:
            idx_match = code
            if idx_match not in GLOBAL_TOP_ALL.index:
                try: idx_match = int(code)
                except ValueError: pass
            if idx_match in GLOBAL_TOP_ALL.index:
                row = GLOBAL_TOP_ALL.loc[idx_match]
                if isinstance(row, pd.Series):
                    dff_val = float(row.get('dff', 0.0))
                    dff2_val = float(row.get('dff2', 0.0))
                    rank_val = float(row.get('Rank', row.get('rank', 0.0)))
                elif isinstance(row, pd.DataFrame) and not row.empty:
                    dff_val = float(row.iloc[0].get('dff', 0.0))
                    dff2_val = float(row.iloc[0].get('dff2', 0.0))
                    rank_val = float(row.iloc[0].get('Rank', row.iloc[0].get('rank', 0.0)))

        dff_str = f"{dff_val:+.1f}%" if dff_val != 0 else "0.0%"
        dff2_str = f"{dff2_val:+.1f}%" if dff2_val != 0 else "0.0%"
        rank_str = str(int(rank_val))

        alert_count = len(alerts)
        vals = (
            time_txt,       # 时间
            code,           # 代码
            disp_name,      # 名称 (含 ⭐ 标识)
            alert_count,    # 次数
            rule_str,       # 规则(阈值)
            val_str,        # 触发值
            dff_str,        # dff
            dff2_str,       # dff2
            rank_str,       # Rank
            status_text     # 状态 (带清晰彩色图标)
        )

        # 智能优先级排序得分 (正在报警 > 刚触发 > 专属特定 > 频次 > dff强度)
        priority_score = (
            (2000.0 if is_active else 0.0) +
            (500.0 if is_recent else 0.0) +
            (100.0 if is_custom else 0.0) +
            (alert_count * 5.0) +
            (dff_val * 2.0) +
            (rank_val * 0.05)
        )

        processed_rows.append({
            "code": code,
            "vals": vals,
            "tag": tag,
            "is_active": is_active,
            "is_recent": is_recent,
            "is_custom": is_custom,
            "score": priority_score
        })

    # --- 🚀 [一目了然] 动态更新各分类按钮上的实时统计数值与选中高亮 ---
    filter_mode = getattr(alert_window, "alert_filter_var", tk.StringVar(value="all")).get()
    active_cnt = len(active_stocks_info)
    total_cnt = total_monitored_count

    if hasattr(alert_window, "btn_filter_active") and alert_window.btn_filter_active.winfo_exists():
        alert_window.btn_filter_active.config(
            text=f"🔴 报警中 ({active_cnt})",
            relief="sunken" if filter_mode == "active" else "raised",
            bd=2 if filter_mode == "active" else 1
        )
    if hasattr(alert_window, "btn_filter_recent") and alert_window.btn_filter_recent.winfo_exists():
        alert_window.btn_filter_recent.config(
            text=f"🟠 近5分钟 ({recent_stocks_count})",
            relief="sunken" if filter_mode == "recent" else "raised",
            bd=2 if filter_mode == "recent" else 1
        )
    if hasattr(alert_window, "btn_filter_custom") and alert_window.btn_filter_custom.winfo_exists():
        alert_window.btn_filter_custom.config(
            text=f"⭐ 专属监控 ({custom_stocks_count})",
            relief="sunken" if filter_mode == "custom" else "raised",
            bd=2 if filter_mode == "custom" else 1
        )
    if hasattr(alert_window, "btn_filter_all") and alert_window.btn_filter_all.winfo_exists():
        alert_window.btn_filter_all.config(
            text=f"📋 全部 ({total_cnt})",
            relief="sunken" if filter_mode == "all" else "raised",
            bd=2 if filter_mode == "all" else 1
        )

    # 按智能优先级排序
    processed_rows.sort(key=lambda r: r["score"], reverse=True)

    for item in processed_rows:
        # 筛选判定
        if filter_mode == "active" and not item["is_active"]:
            continue
        if filter_mode == "recent" and not (item["is_active"] or item["is_recent"]):
            continue
        if filter_mode == "custom" and not item["is_custom"]:
            continue

        alert_tree.insert("", "end", iid=item["code"], values=item["vals"], tags=(item["tag"],))

    # 如果有表头手动排序，则应用表头排序
    if alert_sort_column is not None:
        try:
            alert_treeview_sort_column(alert_sort_column, alert_sort_reverse)
        except Exception as e:
            logger.error(f"恢复排序失败: {e}")

    # 恢复选中的行与焦点行
    restored = False
    children = alert_tree.get_children()
    if prev_selected_code and prev_selected_code in children:
        alert_tree._suppress_linkage = True
        alert_tree.selection_set(prev_selected_code)
        alert_tree.focus(prev_selected_code)
        restored = True
    elif prev_focused_code and prev_focused_code in children:
        alert_tree.focus(prev_focused_code)
        restored = True

    if not restored and children:
        if alert_link_var and alert_link_var.get():
            first_item = children[0]
            alert_tree.selection_set(first_item)
            alert_tree.focus(first_item)
        else:
            first_item = children[0]
            alert_tree.focus(first_item)

    alert_window.update_idletasks()


# def refresh_alert_center_old_ok():
#     global alert_window, alert_tree, alerts_history
#     if not alert_window or not alert_window.winfo_exists() or alert_tree is None:
#         return

#     alert_tree.delete(*alert_tree.get_children())
#     alert_tree.tag_configure("triggered", background="yellow", foreground="red")
#     alert_tree.tag_configure("not_triggered", background="white", foreground="black")

#     # 确保最新在最后一行
#     rows = list(reversed(alerts_history[-200:]))

#     for alert in rows:
#         field = alert.get("field", "")
#         value = alert.get("value", 0)
#         rule = alert.get("rule", {}) or {}
#         delta = rule.get("delta", "")
#         op = rule.get("op", "")
#         rule_value = rule.get("value", "")

#         triggered = False
#         try:
#             if op == ">=" and value >= rule_value:
#                 triggered = True
#             elif op == "<=" and value <= rule_value:
#                 triggered = True
#         except Exception:
#             triggered = False

#         status = "触发" if triggered else "未触发"
#         vals = (
#             alert.get('time', ''),
#             alert.get('stock_code', ''),
#             alert.get('name', ''),
#             f"{field}{op}{rule_value} → {status}",
#             f"现值 {value}",
#             f"变化量 {delta}"
#         )
#         tag = "triggered" if triggered else "not_triggered"
#         alert_tree.insert("", "end", values=vals, tags=(tag,))

#     if alert_tree.get_children():
#         first_item = alert_tree.get_children()[0]
#         alert_tree.selection_set(first_item)
#         alert_tree.focus(first_item)

#     alert_window.update_idletasks()

    # children = alert_tree.get_children()
    # if children:
    #     last_item = children[-1]  # 真正的最后一行
    #     def _select_last():
    #         try:
    #             alert_tree.selection_set(last_item)
    #             alert_tree.focus(last_item)
    #             alert_tree.see(last_item)
    #         except Exception:
    #             pass
    #     # 延迟 50ms，保证滚动条和行索引同步
    #     alert_window.after(0, _select_last)


flush_alerts_after_id = None
flushing = False    # 全局变量，防止多次执行
# 全局 set，存放所有已经插入过的警报（防止重复插入）
# 全局：
# inserted_alert_keys = set()
# flushing = False

def flush_alerts():
    """定时刷新报警缓冲区，将 alerts_buffer 写入 alerts_history，然后用 refresh_alert_center 刷新 Treeview"""
    global alerts_buffer, alerts_history, alert_tree
    global flushing, inserted_alert_keys, flush_alerts_after_id

    # 1. 立即取消任何已经安排的定时调用，防止多重定时器循环并存
    if flush_alerts_after_id is not None:
        try:
            root.after_cancel(flush_alerts_after_id)
        except Exception:
            pass
        flush_alerts_after_id = None

    if flushing:
        return
    flushing = True

    try:
        # 计算下次执行时间
        next_execution_time = get_next_weekday_time(9, 20)
        now = datetime.now()
        delay_ms = int((next_execution_time - now).total_seconds() * 1000)

        if alerts_buffer:
            # [AL-LINK] 自动刷新触发的弹出设为 is_auto=True，避免自动联动
            open_alert_center(is_auto=True)

            # ---- 本批次写入历史（防重复） ----
            for alert in alerts_buffer:
                unique_key = f"{alert.get('time','')}-{alert.get('stock_code','')}-{alert.get('status','')}"
                if unique_key not in inserted_alert_keys:
                    inserted_alert_keys.add(unique_key)
                    alerts_history.append(alert)

            # 清空缓冲
            alerts_buffer = []

            # ---- 由 refresh_alert_center 统一负责刷新 Treeview（聚合/计数/排序） ----
            try:
                refresh_alert_center()
            except Exception as e:
                logger.exception(f"刷新报警中心失败: {e}")
        else:
            # 若没有新报警，但报警中心开着，仅非低功耗态自动刷新以保证 dff / dff2 / rank 实时变动
            if (not _is_low_power_mode()) and alert_window and alert_window.winfo_exists() and alert_tree is not None:
                try:
                    refresh_alert_center()
                except Exception:
                    pass

        # 安排下次执行（低功耗/午休无新报警时放宽至 120s，杜绝午休每 30s 重绘报警表）
        if (get_day_is_trade_day() and get_now_time_int() < 1505) or get_work_time():
            next_flush_ms = 120000 if (_is_low_power_mode() and not alerts_buffer) else 30000
            flush_alerts_after_id = root.after(next_flush_ms, flush_alerts)
        else:
            flush_alerts_after_id = root.after(delay_ms, flush_alerts)

    finally:
        flushing = False

# def flush_alerts():
#     """定时刷新报警缓冲区，将 alerts_buffer 写入报警中心"""
#     global alerts_buffer, alerts_history,alert_tree
#     global flushing,inserted_alert_keys

#     if flushing:
#         return  # 正在执行，不重复触发
#     flushing = True

#     try:
#         next_execution_time = get_next_weekday_time(9, 20)
#         now = datetime.now()
#         delay_ms = int((next_execution_time - now).total_seconds() * 1000)

#         # 打开窗口（必须确保不会重复创建 tree）
#         if alerts_buffer:

#             open_alert_center()  # 只打开，不创建新的 treeview

#             for alert in alerts_buffer:
#                 if alert_tree:
#                     delta = alert.get('rule', {}).get('delta', 0)
#                     tag = "triggered" if "触发" in alert.get("status", "") else "not_triggered"

#                     vals = (
#                         alert['time'],
#                         alert['stock_code'],
#                         alert['name'],
#                         alert['status'],
#                         f"现值 {alert.get('value', '')}",
#                         f"变化量 {delta}"
#                     )
#                     alert_tree.insert("", "end", values=vals, tags=(tag,))
#                 # 生成唯一键用于去重（你也可以加 name、delta 等）
#                 unique_key = f"{alert['time']}-{alert['stock_code']}-{alert['status']}"

#                 # --- 如果之前已经插入过，不再插入 ---
#                 if unique_key in inserted_alert_keys:
#                     continue  
#                 # logger.info(f'unique_key: {unique_key}')
#                 # --- 标记为已插入 ---
#                 alerts_history.append(alert)

#             alerts_buffer = []

#         # 下次调度
#         if (get_day_is_trade_day() and get_now_time_int() < 1505) or get_work_time():
#             root.after(30000, flush_alerts)
#         else:
#             root.after(delay_ms, flush_alerts)
#     finally:
#         flushing = False

def get_latest_valid_data(df):
    # 确保时间字段是可排序的
    df = df.copy()
    if "时间" in df.columns:
        df["时间"] = pd.to_datetime(df["时间"], format="%H:%M:%S", errors="coerce")

        # 过滤掉无效数据（价格=0 且 涨幅=0 且 量=0 的行）
        df_valid = df[~((df["价格"] == 0) & (df["涨幅"] == 0) & (df["量"] == 0))]

        # 每个股票取最后一条有效数据
        latest_df = df_valid.sort_values("时间").groupby("代码").tail(1)
        return latest_df
    else:
        return pd.dataframe()

def format_next_time(delay_ms):
    """把 root.after 的延迟时间转换成 %H:%M 格式"""
    delay_sec = delay_ms / 1000
    target_time = datetime.now() + timedelta(seconds=delay_sec)
    return target_time.strftime("%H:%M")

def trigger_monitor_flash(win_dict, flash_times=6, interval=300):
    """
    对 monitor 窗口执行闪屏报警
    """
    win = win_dict.get('toplevel')
    if not win or not win.winfo_exists():
        return
    # def _flash(count=0):
    #     if not win.winfo_exists() or count >= flash_times:
    #         try:
    #             win.configure(bg="SystemButtonFace")
    #         except Exception:
    #             pass
    #         return

    #     try:
    #         bg = win.cget("bg")
    #         win.configure(bg="red" if bg != "red" else "SystemButtonFace")
    #     except Exception:
    #         return

    #     win.after(interval, _flash, count + 1)
    logger.info(f'highlight_window : {win_dict.get("stock_info")[0]}')
    highlight_window(win,alter_tdx=True)
    # _flash()


_popup_scan_busy = False


def test_realtime_popup_scan(parent_win=None, trigger_btn=None, is_async=True):
    """Luck 与配置弹窗共用后台扫描入口；is_async 保留调用兼容性。"""
    if _popup_scan_busy:
        return
    old_text = trigger_btn.cget("text") if trigger_btn else None
    if trigger_btn:
        trigger_btn.config(text="⏳ 扫描中...", state="disabled")

    def completed(created, alive, limit, error):
        if trigger_btn and trigger_btn.winfo_exists():
            trigger_btn.config(text=old_text, state="normal")
        target = parent_win if parent_win and parent_win.winfo_exists() else root
        msg = f"扫描失败: {error}" if error else f"测试完成：新增 {created} 只，当日存活 {alive}/{limit} 只"
        toast_message(target, msg)

    check_monitor_break_high4(monitor_windows, None, logger, force_work_time=True,
                             _on_complete=completed)


def check_monitor_break_high4(monitor_windows: dict, df: pd.DataFrame, logger,
                              force_work_time=False, _on_complete=None):
    """后台求值，UI 分帧应用；测试与自动扫描共享当日存活额度。"""
    global _popup_scan_busy
    if _popup_scan_busy:
        return
    import queue
    import threading

    _popup_scan_busy = True
    scan_date = datetime.now().strftime("%Y-%m-%d")
    results = queue.Queue(maxsize=1)
    # 仅在 UI 线程读取窗口元数据，后台不得访问 Tk 控件。
    monitors = {c: {"stock_info": list(w.get("stock_info", []))}
                for c, w in monitor_windows.items()}
    sources = get_bulk_eval_context()
    sources["monitors"] = monitors
    source_data = df if df is not None else globals().get("loaded_df")
    popup_allowed = force_work_time or get_work_time()
    blacklist_revision = _popup_blacklist_revision

    def alive_codes():
        return {c for c, w in monitor_windows.items()
                if w.get("toplevel") is not None and w["toplevel"].winfo_exists()
                and (getattr(w["toplevel"], "_auto_popup_date", None) == scan_date
                     or (not hasattr(w["toplevel"], "_auto_popup_date")
                         and getattr(w["toplevel"], "_auto_popup", False)))}

    def worker():
        try:
            policy = load_rearrange_policy()
            limit = max(0, int(policy.get("auto_popup_limit", 10)))
            expr = policy.get("filter_expr", "close > high4")
            if not policy.get("filter_enabled", True) or not expr or not expr.strip():
                results.put(([], [], limit, None))
                return
            ctx = {k: v.copy(deep=True) if isinstance(v, pd.DataFrame) else v
                   for k, v in sources.items()}
            data = source_data.copy(deep=True) if source_data is not None else None
            if data is None or data.empty:
                data = _get_stock_changes(h_enabled=False, h_query="")
            if data is None or data.empty:
                data = ctx.get("global_top")
            if data is None or data.empty:
                data = ctx.get("realdatadf")
            events = {}
            if data is not None and not data.empty:
                key = next((c for c in ("代码", "code") if c in data.columns), None)
                rows = data.copy()
                rows.index = (rows[key] if key else rows.index).map(lambda c: str(c).strip().zfill(6))
                events = rows[~rows.index.duplicated(keep="first")].to_dict("index")
            blacklist = load_popup_blacklist()
            dismissed = get_daily_dismissed_stocks()
            candidates = [c for c in events if c not in monitors and c not in blacklist and c not in dismissed]
            if not force_work_time:
                candidates = candidates[:100]
            alerts, popups = [], []
            for code in list(monitors) + candidates:
                if code not in monitors and (not popup_allowed or not policy.get("auto_popup_enabled", True)):
                    continue
                values = get_stock_eval_dict(code, context=ctx)
                for k, v in events.get(code, {}).items():
                    if v is None or pd.isna(v):
                        continue
                    if k in ('close', '价格', '现价', 'now', 'nclose', 'percent', '涨幅', 'pct', 'pct_chg', 'vol', '量', 'volume'):
                        try:
                            if float(v) == 0 and float(values.get(k, 0)) > 0:
                                continue
                        except (ValueError, TypeError):
                            pass
                    values[k] = v
                if expr == "close > high4" and "high4" not in values:
                    hit = float(values.get(filterclose, values.get("close", 0))) > float(values.get(filterhigh4, 0)) > 0
                else:
                    hit = eval_rearrange_condition(expr, values)
                if not hit:
                    continue
                if code in monitors:
                    alerts.append(code)
                elif len(popups) < limit:
                    popups.append((code, values))
                if code not in monitors and len(popups) >= limit:
                    break
            results.put((alerts, popups, limit, None))
        except Exception as exc:
            logger.exception("后台异动扫描失败")
            results.put(([], [], 10, str(exc)))

    created = 0

    def finish(limit, error=None):
        global _popup_scan_busy
        _popup_scan_busy = False
        if created:
            root.after_idle(rearrange_monitors_per_screen)
        if _on_complete:
            _on_complete(created, len(alive_codes()), limit, error)

    def apply_next(actions, limit, error):
        nonlocal created
        try:
            if blacklist_revision != _popup_blacklist_revision:
                finish(limit, "黑名单已更改，请重新扫描")
                return
            if datetime.now().strftime("%Y-%m-%d") != scan_date:
                finish(limit, "扫描已跨日，请重新扫描")
                return
            if not actions:
                finish(limit, error)
                return
            code, values = actions.pop(0)
            if values is None:
                info = monitor_windows.get(code)
                win = info.get("toplevel") if info else None
                if win and win.winfo_exists() and (not getattr(win, "_alter_tdx", False) or win.cget("bg") != "red"):
                    win._alter_tdx = True
                    trigger_monitor_flash(info)
                    shake_window(win)
            elif (code not in monitor_windows and len(alive_codes()) < limit
                  and (force_work_time or get_work_time())
                  and code not in get_daily_dismissed_stocks()):
                info = [code, values.get('name', values.get('名称', code)), 1, 1.0,
                        float(values.get('percent', values.get('涨幅', 0)) or 0),
                        float(values.get('close', values.get('现价', 0)) or 0),
                        float(values.get('vol', values.get('量', 0)) or 0),
                        datetime.now().strftime("%Y-%m-%d %H:%M")]
                try:
                    create_monitor_window(info)
                    win_info = monitor_windows.get(code)
                    if win_info:
                        win = win_info['toplevel']
                        win._auto_popup_date = scan_date
                        win._auto_popup = True
                        win._alter_tdx = True
                        created += 1
                        trigger_monitor_flash(win_info)
                        shake_window(win)
                except Exception:
                    logger.exception("自动创建监控窗口失败: %s", code)
                    bad = monitor_windows.pop(code, None)
                    if bad and bad.get('toplevel'):
                        bad['toplevel'].destroy()
            root.after(20, lambda: apply_next(actions, limit, error))
        except Exception as exc:
            logger.exception("应用异动扫描结果失败")
            finish(limit, str(exc))

    def poll():
        try:
            alerts, popups, limit, error = results.get_nowait()
        except queue.Empty:
            root.after(50, poll)
            return
        apply_next([(c, None) for c in alerts] + popups, limit, error)

    try:
        threading.Thread(target=worker, daemon=True, name="PopupScanWorker").start()
        root.after(50, poll)
    except Exception as exc:
        logger.exception("启动异动扫描失败")
        finish(10, str(exc))


def refresh_all_stock_data():
    # 假设 get_all_stock_data 返回 DataFrame 或 dict
    global loaded_df,realdatadf
    global alerts_buffer,start_init,alerts_rules 
    next_execution_time = get_next_weekday_time(9, 20)
    now = datetime.now()
    delay_ms = int((next_execution_time - now).total_seconds() * 1000)
    sina_realtime_status = False
    df = _get_sina_data_realtime()
    
    if df is not None and not df.empty:
        data = df
        sina_realtime_status = True
        _tdx_df = _get_tdx_data_df()
        
        # ② 若有 TDX 数据，合并 high4 并执行突破判定
        if _tdx_df is not None and not _tdx_df.empty:
            if 'high4' in _tdx_df.columns:
                high4_df = _tdx_df[['high4']]
                if data is not None and not data.empty:
                    data = data.join(high4_df, how='left')
            else:
                logger.error(f'high4 not in _tdx_df count:{len(_tdx_df)}')
            check_monitor_break_high4(monitor_windows=monitor_windows, df=data, logger=logger)
        
        # ③ 核心报警检查（新浪实时行情驱动，坚决不依赖 TDX 均线表是否就绪）
        for stock_code, row in data.iterrows():
            code_str = str(stock_code).zfill(6)
            if code_str in alerts_rules.keys():
                try:
                    price = float(getattr(row, 'close', 0.0))
                    name = str(getattr(row, 'name', code_str))
                    llastp = float(getattr(row, 'llastp', 0.0))
                    percent = round((price - llastp) / llastp * 100.0, 1) if llastp > 0 else 0.0
                    turnover = float(getattr(row, 'turnover', 0.0))
                    amount = round(turnover / 100.0 / 10000.0 / 100.0, 1) if turnover > 0 else 0.0
                    check_alert(code_str, price, percent, amount, name)
                except Exception as e_row:
                    logger.debug(f"check_alert skip {code_str}: {e_row}")
                            
    elif loaded_df is not None and not loaded_df.empty:
        data = loaded_df.copy()  # 每只股票：code, price, change, volume
    elif realdatadf is not None and not realdatadf.empty:
        data = realdatadf.copy()
    else:
        data = _get_stock_changes()
        if data is not None and not data.empty:
            if '涨幅' not in data.columns:
                data = process_full_dataframe(data)
            data = get_latest_valid_data(data)
            for _, row in data.iterrows():
                stock_code = row["代码"]
                if stock_code  in alerts_rules.keys():
                    # if stock_code == '603083':
                    #     import ipdb;ipdb.set_trace()
                    name = row["名称"]
                    price = row["价格"]
                    change = row["涨幅"]
                    volume = row["量"]
                    # 调用你的报警检查
                    if not sina_realtime_status:
                        check_alert(stock_code, price, change, volume,name)

    # [🚀 增强] 若非新浪快照分支，统一在此对当前有效行情执行重排策略报警与自动弹出检查
    if data is not None and not data.empty and not sina_realtime_status:
        try:
            check_monitor_break_high4(monitor_windows=monitor_windows, df=data, logger=logger)
        except Exception as e_check:
            logger.error(f"check_monitor_break_high4 fallback failed: {e_check}")

    # 刷新报警中心显示
    flush_alerts()
    # [🚀 修复] 刷新数据后，同步更新主 UI 视图，确保启动和定期刷新能自动应用过滤条件
    quick_refresh_ui(is_auto=True)
    # 10 分钟后再次执行

    if get_work_time() or (get_day_is_trade_day() and 1130 < get_now_time_int() < 1300):
        if not 1130 < get_now_time_int() < 1300:
            delay_ms = (180 if _is_low_power_mode() else 60) * 1000
            root.after(delay_ms, refresh_all_stock_data)
            status_label2.config(text=f"alert刷新 {format_next_time(delay_ms)}")
        else:
            delay_ms = int(minutes_to_time(1300)) * 60 * 1000  # 单位：秒
            root.after(delay_ms , refresh_all_stock_data)
            status_label2.config(text=f"午休刷新 {format_next_time(delay_ms)}")
    else:
        root.after(delay_ms, refresh_all_stock_data)
        status_label2.config(text=f"非交易刷新 {format_next_time(delay_ms)}")


    # if (get_day_is_trade_day() and get_now_time_int() < 1505) or get_work_time() or (start_init == 0 ):
    #     root.after(60*1000, refresh_all_stock_data)
    # else:
    #     root.after(delay_ms, refresh_all_stock_data)

# def refresh_alert_centerlist():
#     """刷新报警中心UI"""
#     global alerts_buffer, alert_center_listbox

#     if not alert_center_listbox:
#         return

#     alert_center_listbox.delete(0, tk.END)

#     for alert in alerts_buffer[-100:]:  # 只显示最近 100 条
#         time_str = alert.get('time', '')
#         code = alert.get('stock_code', '')
#         name = alert.get('name', '')
        
#         # ✅ 优先用 status 字段（规则 + 当前值 + 触发/未触发）
#         status = alert.get('status')
#         if not status:
#             # 兼容旧数据
#             field = alert.get('field', '')
#             op = alert.get('rule', {}).get('op', '')
#             value = alert.get('rule', {}).get('value', '')
#             cur_val = alert.get('value', '')
#             if field and op and value != '':
#                 status = f"{field}{op}{value} (当前 {cur_val})"
#             else:
#                 status = "未知规则"

#         display_text = f"[{time_str}] {code} {name} → {status}"
#         alert_center_listbox.insert(tk.END, display_text)


# ------------------------
# 状态存储
# ------------------------
last_status = {}   # {(code, field, op): bool}
last_values = {}   # {(code, field, op): float}

def check_condition(code, field, op, threshold, current_val, delta):
    """
    判断是否触发报警
    - 阈值跨越触发
    - 持续满足但变化超过 delta 时触发
    """
    key = (code, field, op)

    satisfied = eval(f"{current_val} {op} {threshold}")
    prev = last_status.get(key, False)
    last_status[key] = satisfied

    if satisfied and not prev:
        last_values[key] = current_val
        return True

    if satisfied and prev:
        last_val = last_values.get(key, threshold)
        if abs(current_val - last_val) >= delta:
            last_values[key] = current_val
            return True

    return False



# def delete_alert_rule(code):
#     global alerts_rules
#     if code in alerts_rules.keys():
#         del alerts_rules[code]
#         save_alerts()
#         toast_message(None, f"{code} 所有规则已删除")
def on_delete_key(tree: ttk.Treeview):
    """
    支持按 Delete 键删除 Treeview 选中行
    """
    selected = tree.selection()
    if not selected:
        return  # 没有选中行

    # 循环处理每个选中行
    for iid in selected:
        # 假设 code 存在于第一列
        code = tree.item(iid, 'values')[0]
        delete_alert_rule(tree, code)
            
def delete_alert_rule(tree: ttk.Treeview, code: str):
    """
    删除指定 code 的业务规则和 Treeview 行，并自动选中下一行。
    """
    global alerts_rules

    # -----------------------------
    # 1️⃣ 删除业务规则
    # -----------------------------
    if code in alerts_rules:
        del alerts_rules[code]
        save_alerts()
        toast_message(None, f"{code} 所有规则已删除")

    # -----------------------------
    # 2️⃣ 删除 Treeview 行
    # -----------------------------
    # 找到 Treeview 中对应的 iid
    iids = tree.get_children()
    target_iid = None
    for iid in iids:
        # 假设 code 存在于第一列
        if tree.item(iid, 'values')[0] == code:
            target_iid = iid
            break

    if not target_iid:
        return  # Treeview 中没有找到，不再操作

    parent = tree.parent(target_iid)
    siblings = tree.get_children(parent)
    if not siblings:
        tree.delete(target_iid)
        return

    idx = siblings.index(target_iid)
    tree.delete(target_iid)

    # -----------------------------
    # 3️⃣ 自动选中下一行（或上一行）
    # -----------------------------
    if len(siblings) == 1:
        return  # 已经没有其他行
    # idx 仍然是删除前的索引
    if idx < len(siblings) - 1:
        next_iid = siblings[idx + 1]  # 选中下一行
    else:
        next_iid = siblings[idx - 1]  # 删除的是最后一行，选中上一行

    tree.selection_set(next_iid)
    tree.see(next_iid)


def bind_hotkeys(root):
    """绑定快捷键"""
    root.bind("<F6>", lambda e: rearrange_monitors_per_screen())
    logger.info("✅ 已绑定 F6：一键重排列窗口")

def wait_hdf_lock(fname, lock_timeout=120, probe_interval=0.5, log=None):
    lock_path = fname + ".lock"
    my_pid = os.getpid()
    start_time = time.time()
    
    while os.path.exists(lock_path):
        try:
            with open(lock_path, "r") as f:
                pid_str, ts_str = f.read().strip().split("|")
                lock_pid = int(pid_str)
                ts = float(ts_str)
        except Exception:
            lock_pid = None
            ts = 0

        elapsed = time.time() - ts
        total_wait = time.time() - start_time

        if elapsed > lock_timeout:
            try:
                os.remove(lock_path)
                if log:
                    log.warning(f"Force unlock stale lock {lock_path}, pid={lock_pid}")
                break
            except Exception as e:
                if log:
                    log.error(f"Force unlock failed: {e}")

        if log:
            log.info(
                f"[{my_pid}] Waiting for lock pid={lock_pid}, "
                f"elapsed={elapsed:.1f}s total_wait={total_wait:.1f}s"
            )
        time.sleep(probe_interval)

def read_hdf_table(fname, key='all', columns=None, timeout=10):
    """
    只读 HDF5 table，等待写锁释放
    """

    def safe_load_table(store, table_name, chunk_size=1000,MultiIndex=False,complib='blosc'):
        """
        尝试读取 HDF5 table，如果读取失败，则逐块读取。
        返回 DataFrame。
        """
        try:
            # 直接读取整个 table
            df = store[table_name]
            df = df[~df.index.duplicated(keep='first')]
            return df
        except (Exception if tables is None else tables.exceptions.HDF5ExtError) as e:
            logger.error(f"{table_name} read error: {e}, attempting chunked read...")
            # 逐块读取
            dfs = []
            start = 0
            while True:
                try:
                    storer = store.get_storer(table_name)
                    if not storer.is_table:
                        raise RuntimeError(f"{table_name} is not a table format")
                    df_chunk = store.select(table_name, start=start, stop=start+chunk_size)
                    if df_chunk.empty:
                        break
                    dfs.append(df_chunk)
                    start += chunk_size
                except (Exception if tables is None else tables.exceptions.HDF5ExtError):
                    # 跳过损坏块
                    logger.error(f"Skipping corrupted chunk {start}-{start+chunk_size}")
                    start += chunk_size
            if dfs:
                df = pd.concat(dfs)
                df = df[~df.index.duplicated(keep='first')]
                # rebuild_table(store, table_name, df, MultiIndex=MultiIndex, complib=complib)
                return df
            else:
                logger.error(f"All chunks of {table_name} are corrupted")
                return pd.DataFrame()
    
    # 1. 等待写锁
    wait_hdf_lock(fname, lock_timeout=timeout, log=logger)
    # 2. I/O 层 try
    try:
        if not os.path.exists(fname) or os.path.getsize(fname) == 0:
            logger.warning(f"HDF5 file missing or empty: {fname}")
            return None
            
        with hdf_lock:
            df = None
            try:
                with pd.HDFStore(fname, mode='r') as store:
                    keys = store.keys()
                    hdf_key = '/' + key if not key.startswith('/') else key
                    if hdf_key not in keys:
                        logger.warning(f"Table not found: {hdf_key}")
                        return None

                    df = safe_load_table(
                        store,
                        key,
                        chunk_size=5000,
                        MultiIndex=False,
                        complib='blosc'
                    )
            except Exception as e:
                import traceback
                logger.error(f"Failed to load table {key} from {fname}:\n{traceback.format_exc()}")
                return None


            if df is not None and not df.empty and columns:
                df = df[columns]
            return df

    except (IOError, OSError, (Exception if tables is None else tables.exceptions.HDF5ExtError)) as e:
        logger.error(f"HDF5 open/read failed: {fname}, err={e}")
        return None


# def read_hdf_table(fname, key='all', columns=None, timeout=10):
#     """
#     精简读取 PyTables HDF5 文件的表格数据，只读，返回 DataFrame，带文件锁。

#     Parameters
#     ----------
#     fname : str
#         HDF5 文件路径
#     key : str
#         表名（HDF5 group key）
#     columns : list, optional
#         指定列读取，默认读取全部
#     timeout : int
#         文件锁超时时间（秒）
    
#     Returns
#     -------
#     pd.DataFrame
#         表格数据
#     """

#     def safe_load_table(store, table_name, chunk_size=1000,MultiIndex=False,complib='blosc'):
#         """
#         尝试读取 HDF5 table，如果读取失败，则逐块读取。
#         返回 DataFrame。
#         """
#         try:
#             # 直接读取整个 table
#             df = store[table_name]
#             df = df[~df.index.duplicated(keep='first')]
#             return df
#         except tables.exceptions.HDF5ExtError as e:
#             log.error(f"{table_name} read error: {e}, attempting chunked read...")
#             # 逐块读取
#             dfs = []
#             start = 0
#             while True:
#                 try:
#                     storer = store.get_storer(table_name)
#                     if not storer.is_table:
#                         raise RuntimeError(f"{table_name} is not a table format")
#                     df_chunk = store.select(table_name, start=start, stop=start+chunk_size)
#                     if df_chunk.empty:
#                         break
#                     dfs.append(df_chunk)
#                     start += chunk_size
#                 except tables.exceptions.HDF5ExtError:
#                     # 跳过损坏块
#                     logger.error(f"Skipping corrupted chunk {start}-{start+chunk_size}")
#                     start += chunk_size
#             if dfs:
#                 df = pd.concat(dfs)
#                 df = df[~df.index.duplicated(keep='first')]
#                 # rebuild_table(store, table_name, df, MultiIndex=MultiIndex, complib=complib)
#                 return df
#             else:
#                 logger.error(f"All chunks of {table_name} are corrupted")
#                 return pd.DataFrame()

#     # if not key.startswith('/'):
#     #     key = '/' + key

#     # lock_path = fname + ".lock"
#     # lock = FileLock(lock_path, timeout=timeout)
#     df = None
#     try:
#         with lock:
#             # 使用 pandas 只读方式打开 HDF5
#             with pd.HDFStore(fname, mode='r') as store:
#                 if store is not None:
#                     logger.debug(f"fname: {(fname)} keys:{store.keys()}")
#                     print(f"fname: {(fname)} keys:{store.keys()}")
#                     if '/' + key in list(store.keys()):
#                         df = safe_load_table(store, key, chunk_size=5000,MultiIndex=False,complib='blosc')
#                         if df.empty:
#                             log.info(f"{key} : table is corrupted, will rebuild after fetching new data")
#                 # if key not in h5.keys():
#                 #     logger.info(f"表不存在: {key}")
#                 #     return None
#                 # df = h5[key]
#                 # if columns is not None:
#                 #     df = df[columns]
#                         return df

#     except Timeout:
#         logger.info(f"HDF 文件被占用，获取锁超时: {fname}")
#     except FileNotFoundError:
#         logger.info(f"文件不存在: {fname}")
#     except KeyError:
#         logger.info(f"表不存在: {key}")
#     except Exception as e:
#         logger.info(f"HDF 读取出错: {e}")
#     finally:
#         return df

# def read_hdf_table(fname, key='all', columns=None):
#     """
#     精简读取 PyTables HDF5 文件的表格数据，只读，返回 DataFrame。
    
#     Parameters
#     ----------
#     fname : str
#         HDF5 文件路径
#     key : str
#         表名（HDF5 group key）
#     columns : list, optional
#         指定列读取，默认读取全部
    
#     Returns
#     -------
#     pd.DataFrame
#         表格数据
#     """

#     # 自动确保 key 以 '/'
#     if not key.startswith('/'):
#         key = '/' + key

#     try:
#         _lock = fname + ".lock"
#         with SafeHDFStore(fname, mode='r') as h5:
#             if h5 is None:
#                 logger.info(f"HDF文件无法读取（锁定或不存在）: {fname}")
#                 return None
#             if key not in h5.keys():
#                 logger.info(f"表不存在: {key}")
#                 return None
#             df = h5[key]  # 读取整个表
#             if columns is not None:
#                 df = df[columns]

#             return df

#     except FileNotFoundError:
#         logger.info(f"文件不存在: {fname}")
#         return None
#     except KeyError:
#         logger.info(f"表不存在: {key}")
#         return None
#     except Exception as e:
#         logger.info(f"HDF读取出错: {e}")
#         return None

def parse_args():
    parser = argparse.ArgumentParser(description="Monitor Init Script")
    parser.add_argument(
        "--log",
        type=str,
        default=None,
        help="日志等级，可选：DEBUG, INFO, WARNING, ERROR, CRITICAL"
    )
    return parser.parse_args()

def setup_logger(level_name: str):
    level = getattr(logging, level_name.upper(), logging.INFO)

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("app.log", encoding="utf-8")
        ]
    )

# logger = init_logging(log_file='monitor_dfcf.log',redirect_print=True)
# # logger = init_logging(log_file='monitor_dfcf.log',redirect_print=False)
    # args = parse_args()
    # setup_logger(args.log)


    # parser = argparse.ArgumentParser()
    # parser.add_argument("--log", default="INFO", help="日志等级 DEBUG/INFO/WARNING/ERROR")
    # args = parser.parse_args()

    # # 转换等级
    # level = getattr(logging, args.log.upper(), logging.INFO)

    # # 使用你自定义的 init_logging
    # logger = init_logging(log_file='monitor_dfcf.log', redirect_print=False, level=level)




def safe_startup_self_check():
    """启动自检：确保环境就绪，防止首次启动崩溃"""
    try:
        logger.info("执行启动自检...")
        # 1. 检查关键目录
        critical_dirs = [ARCHIVE_DIR, DARACSV_DIR, os.path.dirname(CONFIG_FILE)]
        for d in critical_dirs:
            if d and not os.path.exists(d):
                os.makedirs(d, exist_ok=True)
                logger.info(f"创建缺失目录: {d}")

        # 2. 检查 RAMDisk (G:) 连通性
        basedir = win10_ramdisk + os.sep
        if not os.path.exists(basedir):
            logger.warning(f"⚠️ RAMDisk {win10_ramdisk} 未就绪，数据源可能受限")
        
        # 3. 检查并清理过期的 HDF5 锁文件
        fname = os.path.join(basedir, "sina_data.h5")
        lock_path = fname + ".lock"
        if os.path.exists(lock_path):
            try:
                # 如果锁文件超过 5 分钟，强制清除
                if time.time() - os.path.getmtime(lock_path) > 300:
                    os.remove(lock_path)
                    logger.info("清理过期的 HDF5 锁文件")
            except Exception:
                pass
        
        logger.info("✅ 启动自检完成")
        return True
    except Exception as e:
        logger.error(f"❌ 启动自检失败: {e}")
        return False

if __name__ == "__main__":
    # [🚀 修复] 针对打包 EXE 环境，显式设置可执行路径并支持多进程
    import sys, multiprocessing
    if getattr(sys, 'frozen', False):
        multiprocessing.set_executable(sys.executable)
    multiprocessing.freeze_support()
    
    args = parse_args()  # 解析命令行参数
    
    # 命令行参数优先级最高，只有在用户显式传入时才覆盖配置文件的配置
    if args.log is not None:
        level_name = args.log.upper()
        level_map = {
            'D': 'DEBUG', 'DEBUG': 'DEBUG',
            'I': 'INFO', 'INFO': 'INFO',
            'W': 'WARNING', 'WARN': 'WARNING', 'WARNING': 'WARNING',
            'E': 'ERROR', 'ERROR': 'ERROR',
            'C': 'CRITICAL', 'CRITICAL': 'CRITICAL'
        }
        mapped_level = level_map.get(level_name, level_name)
        level = getattr(logging, mapped_level, logging.INFO)
        logger.setLevel(level)
    

    logger.info("程序启动…")
    load_window_positions()  # 优先加载所有窗口位置和列宽配置，确保后续控件创建时能直接获取已保存的列宽
    safe_startup_self_check()  # 执行自检
    check_hdf5()
    init_monitors()
    root = tk.Tk()
    root.title("股票异动数据监控")
    root.minsize(300, 400)    # 恢复原有的最小尺寸限制

    # [🚀 核心修复] 优先从 window_config.json 恢复 root 主窗口的位置与尺寸，彻底解决跟随 runall.bat 启动位置丢失问题
    saved_root_geom = WINDOW_GEOMETRIES.get("root")
    if saved_root_geom and isinstance(saved_root_geom, str) and "+" in saved_root_geom:
        try:
            root.geometry(saved_root_geom)
            logger.info(f"🚀 已成功从配置恢复主窗口位置与尺寸: {saved_root_geom}")
        except Exception as e_geom:
            logger.warning(f"恢复主窗口 geometry 失败 ({saved_root_geom}): {e_geom}")
            root.geometry("500x600")
    else:
        root.geometry("500x600")

    _root_cfg_timer = None
    def _on_root_configure_save(event):
        global _root_cfg_timer, WINDOW_GEOMETRIES
        if event.widget != root:
            return
        try:
            if root.winfo_width() > 100 and root.winfo_height() > 100:
                cur_geom = root.geometry()
                if WINDOW_GEOMETRIES.get("root") != cur_geom:
                    WINDOW_GEOMETRIES["root"] = cur_geom
                    if _root_cfg_timer:
                        _root_cfg_timer.cancel()
                    _root_cfg_timer = threading.Timer(1.5, schedule_save_positions)
                    _root_cfg_timer.start()
        except Exception:
            pass
    root.bind("<Configure>", _on_root_configure_save, add="+")

    root.resizable(True, True)

    # 配置样式
    style = ttk.Style()
    style.theme_use('clam')
    style.configure("Treeview", 
        background="white", 
        foreground="black", 
        rowheight=25,
        fieldbackground="white",
        font=('Microsoft YaHei', 9)
    )
    style.configure("Treeview.Heading", 
        font=('Microsoft YaHei', 10, 'bold'),
        background="#4a6984",
        foreground="white",
        relief="flat"
    )
    style.map("Treeview", background=[('selected', '#3478bf')])

    style.configure('TCombobox', arrowsize=16)




    # Toolbar
    toolbar = tk.Frame(root, bg="#f0f0f0", padx=2, pady=2)
    toolbar.pack(fill=tk.X)

    # Left frame: Refresh + Date
    frame_left = tk.Frame(toolbar, bg="#f0f0f0")
    frame_left.pack(side=tk.LEFT, fill=tk.X, expand=True)

    refresh_btn = tk.Button(frame_left, text="↻ Refresh", command=refresh_data,
                            font=('Microsoft YaHei', 10), bg="#5b9bd5", fg="white",
                            padx=5, pady=2, relief="flat")
    refresh_btn.pack(side=tk.LEFT, padx=2)

    date_label = tk.Label(frame_left, text="Date:", font=('Microsoft YaHei', 10), bg="#f0f0f0")
    date_label.pack(side=tk.LEFT, padx=2)

    date_entry = DateEntry(frame_left, width=12, background='darkblue', foreground='white', borderwidth=1,
                           font=('Microsoft YaHei', 10))
    date_entry.pack(side=tk.LEFT, padx=2)
    date_entry.bind("<<DateEntrySelected>>", on_date_selected)
    
    # [极致修复] 包装下拉逻辑，展开时物理移除全局焦点同步，防止闪退
    def on_cal_drop_down(*args, **kwargs):
        try:
            # 1. 彻底解绑可能干扰的全局焦点事件
            root.unbind("<FocusIn>")
        except:
            pass
        
        # 2. 执行原生的下拉展示
        date_entry._original_drop_down(*args, **kwargs)
        
        # 3. 监听弹出层的销毁，销毁后延迟恢复绑定
        if hasattr(date_entry, "_top_cal"):
            def _on_cal_destroy(e):
                # 只有顶级对象销毁才触发
                if e.widget == date_entry._top_cal:
                    root.after(200, lambda: root.bind("<FocusIn>", on_window_focus, add="+"))
            
            date_entry._top_cal.bind("<Destroy>", _on_cal_destroy)
            
            # [NEW] 修复跨月显示错位：绑定月份切换事件
            date_entry._calendar.bind("<<CalendarMonthChanged>>", update_calendar_highlights)
            
            # [NEW] 首次展开时也触发一次准确的高亮
            update_calendar_highlights()

    # 替换原生方法
    date_entry._original_drop_down = date_entry.drop_down
    date_entry.drop_down = on_cal_drop_down

    # 强制刷新布局，确保 DateEntry 坐标计算准确
    root.update_idletasks()
    # [NEW] 标记有数据的日期
    highlight_available_dates(date_entry)

    # Right frame: Checkbuttons
    frame_right = tk.Frame(toolbar, bg="#f0f0f0")
    frame_right.pack(side=tk.RIGHT, padx=2, pady=2)

    # Variables
    global tdx_var, ths_var, dfcf_var, uniq_var, sub_var, win_var
    tdx_var = tk.BooleanVar(value=True)
    ths_var = tk.BooleanVar(value=True)
    vis_var = tk.BooleanVar(value=False)
    uniq_var = tk.BooleanVar(value=False)
    dfcf_var = tk.BooleanVar(value=False)
    sub_var = tk.BooleanVar(value=False)
    win_var = tk.BooleanVar(value=False)
    alert_link_var = tk.BooleanVar(value=True)
    link_code_var = tk.BooleanVar(value=False)
    
    # 尝试并恢复持久化状态 (Basics only for now)
    # load_linkage_config()

    checkbuttons_info = [
        ("TDX", tdx_var),
        ("THS", ths_var),
        ("VIS", vis_var),
        ("Uniq", uniq_var),
        ("DC", dfcf_var),
        ("Sub", sub_var),
        ("Win", win_var)
    ]

    for text, var in checkbuttons_info:
        cb = tk.Checkbutton(frame_right, text=text, variable=var, command=update_linkage_status,
                            bg="#f0f0f0", font=('Microsoft YaHei', 9),
                            padx=0, pady=0,  # 内部填充设为0
                            bd=0, highlightthickness=0)  # 边框也设为0
        cb.pack(side=tk.LEFT, padx=1)  # 外部间距减小到1像素
    # Frame
    type_frame = tk.LabelFrame(root, text="异动类型选择 (支持单选/多选/分组)", font=('Microsoft YaHei', 9),
                                padx=3, pady=3, bg="#f9f9f9")
    type_frame.pack(fill=tk.X, padx=3, pady=3)

    stock_types = [
        "火箭发射", "高开5日线", "向上缺口", "封涨停板", "60日新高", "快速反弹",   
        "大笔买入", "竞价上涨", "60日大幅上涨", "有大买盘", "加速下跌", "打开跌停板", 
        "高台跳水", "大笔卖出", "封跌停板", "打开涨停板", "有大卖盘", "竞价下跌", 
        "低开5日线", "向下缺口", "60日新低", "60日大幅下跌"
    ]

    global type_var, multi_select_var, type_bool_vars, type_checkbuttons, var_main_group, combo_main_group
    type_var = tk.StringVar(value="")
    multi_select_var = tk.BooleanVar(value=False)
    type_bool_vars = {st: tk.BooleanVar(value=False) for st in stock_types}
    type_checkbuttons = {}

    radio_container = tk.Frame(type_frame, bg="#f9f9f9")
    radio_container.pack(fill=tk.BOTH, expand=True)

    def get_selected_stock_types():
        """获取当前所有被选中的异动类型列表"""
        return [st for st in stock_types if type_bool_vars[st].get()]

    def persist_current_ui_view_state():
        """持久化当前 UI 的分组与排序状态到 window_config.json（保证排序列不被冲毁）"""
        grp = var_main_group.get() if 'var_main_group' in globals() else "【全部】"
        is_m = multi_select_var.get() if 'multi_select_var' in globals() else False
        sel_types = get_selected_stock_types()
        # 严格保护排序列：优先从 current_table_sort 取，若为空则从持久化读取，绝不置 None
        saved_v = load_active_view_state()
        s_col = current_table_sort.get("col") or saved_v.get("sort_col")
        if current_table_sort.get("col"):
            s_asc = current_table_sort.get("ascending", True)
        else:
            s_asc = saved_v.get("sort_ascending", True)
        s_dirs = sort_directions if 'sort_directions' in globals() else {}
        save_active_view_state(group=grp, is_multi=is_m, selected_types=sel_types, 
                               sort_col=s_col, sort_ascending=s_asc, sort_dirs=s_dirs)

    def on_stock_type_clicked(clicked_type):
        """处理异动类型复选框点击事件（智能兼容单选与多选，并自动持久化）"""
        is_multi = multi_select_var.get()
        if not is_multi:
            # 单选模式：互斥选中
            if type_bool_vars[clicked_type].get():
                for st, v in type_bool_vars.items():
                    if st != clicked_type:
                        v.set(False)
                type_var.set(clicked_type)
            else:
                type_var.set("")
        else:
            # 多选模式：自由勾选组合
            sel = get_selected_stock_types()
            type_var.set(",".join(sel) if sel else "")

        # 检查是否匹配某个预设分组
        sel_set = set(get_selected_stock_types())
        matched_group = "【全部】" if not sel_set else "【自定义选择】"
        all_groups = load_stock_type_groups()
        for g_name, g_items in all_groups.items():
            if set(g_items) == sel_set:
                matched_group = g_name
                break
        var_main_group.set(matched_group)

        # 立即持久化视图状态并刷新
        persist_current_ui_view_state()
        search_by_type()

    def on_multi_mode_toggle():
        """多选模式切换处理"""
        if not multi_select_var.get():
            sel = get_selected_stock_types()
            if len(sel) > 1:
                first = sel[0]
                for st, v in type_bool_vars.items():
                    v.set(st == first)
                type_var.set(first)
                search_by_type()
        persist_current_ui_view_state()

    def clear_stock_type_selection():
        """清空所有异动类型选择，显示全部并持久化"""
        for v in type_bool_vars.values():
            v.set(False)
        type_var.set("")
        var_main_group.set("【全部】")
        persist_current_ui_view_state()
        search_by_type()

    def invert_selected_types():
        """反向勾选异动类型，自动激活多选模式并持久化"""
        multi_select_var.set(True)
        for v in type_bool_vars.values():
            v.set(not v.get())
        sel = get_selected_stock_types()
        type_var.set(",".join(sel) if sel else "")
        var_main_group.set("【自定义选择】")
        persist_current_ui_view_state()
        search_by_type()

    def on_group_selected(event=None):
        """主界面分组下拉框选择处理并持久化"""
        grp = var_main_group.get()
        if not grp or grp == "【全部】":
            clear_stock_type_selection()
            return
        if grp == "【自定义选择】":
            return
        all_groups = load_stock_type_groups()
        if grp in all_groups:
            items = set(all_groups[grp])
            multi_select_var.set(True)
            for st, v in type_bool_vars.items():
                v.set(st in items)
            sel = get_selected_stock_types()
            type_var.set(",".join(sel) if sel else "")
            persist_current_ui_view_state()
            search_by_type()

    def refresh_main_group_combo():
        """供分组弹窗修改后实时刷新主界面下拉框"""
        all_groups = load_stock_type_groups()
        names = ["【全部】"] + list(all_groups.keys())
        combo_main_group["values"] = names

    def apply_group_to_main(grp_name):
        """供弹窗直接应用某分组到主界面"""
        refresh_main_group_combo()
        if grp_name:
            var_main_group.set(grp_name)
            on_group_selected()

    # 创建 22 个 Checkbutton
    for stock_type in stock_types:
        btn = tk.Checkbutton(
            radio_container, 
            text=stock_type, 
            variable=type_bool_vars[stock_type], 
            command=lambda st=stock_type: on_stock_type_clicked(st),
            font=('Microsoft YaHei', 8),
            bg="#f9f9f9",
            activebackground="#e6f3ff",
            padx=3, pady=2
        )
        type_checkbuttons[stock_type] = btn

    # 5 列网格布局
    cols = 5
    for i, stock_type in enumerate(stock_types):
        row, col = divmod(i, cols)
        type_checkbuttons[stock_type].grid(row=row, column=col, sticky=tk.W, padx=3, pady=2)

    # 第 5 行第 2 列~第 4 列嵌入分组控制栏
    group_ctrl_frame = tk.Frame(radio_container, bg="#f9f9f9")
    group_ctrl_frame.grid(row=4, column=2, columnspan=3, sticky="we", padx=(6, 2), pady=2)

    chk_multi = tk.Checkbutton(
        group_ctrl_frame, 
        text="多选", 
        variable=multi_select_var, 
        command=on_multi_mode_toggle,
        font=('Microsoft YaHei', 8, 'bold'), 
        bg="#f9f9f9", 
        activebackground="#e6f3ff"
    )
    chk_multi.pack(side=tk.LEFT, padx=(2, 4))

    tk.Label(group_ctrl_frame, text="分组:", font=('Microsoft YaHei', 8), bg="#f9f9f9").pack(side=tk.LEFT, padx=(2, 2))
    var_main_group = tk.StringVar(value="【全部】")
    all_init_groups = load_stock_type_groups()
    combo_main_group = ttk.Combobox(
        group_ctrl_frame, 
        textvariable=var_main_group, 
        values=["【全部】"] + list(all_init_groups.keys()), 
        state="readonly", 
        width=13, 
        font=('Microsoft YaHei', 8)
    )
    combo_main_group.pack(side=tk.LEFT, padx=(2, 4))
    combo_main_group.bind("<<ComboboxSelected>>", on_group_selected)

    btn_manage_group = tk.Button(
        group_ctrl_frame, 
        text="⚙️ 分组管理", 
        command=lambda: open_stock_type_group_manager(root),
        font=('Microsoft YaHei', 8), 
        bg="#e8f0fe", 
        relief="groove", 
        padx=4, pady=1
    )
    btn_manage_group.pack(side=tk.LEFT, padx=(2, 4))

    btn_invert = tk.Button(
        group_ctrl_frame, 
        text="反选", 
        command=invert_selected_types,
        font=('Microsoft YaHei', 8), 
        bg="#f5f5f5", 
        relief="groove", 
        padx=3, pady=1
    )
    btn_invert.pack(side=tk.LEFT, padx=(2, 2))

    btn_clear_type = tk.Button(
        group_ctrl_frame, 
        text="清空选择", 
        command=clear_stock_type_selection,
        font=('Microsoft YaHei', 8), 
        bg="#f5f5f5", 
        relief="groove", 
        padx=3, pady=1
    )
    btn_clear_type.pack(side=tk.LEFT, padx=(2, 2))

    for c in range(cols):
        radio_container.grid_columnconfigure(c, weight=1)

    # [🚀 核心功能：恢复最后持久化的分组与选择状态]
    def restore_last_active_group_state():
        saved_view = load_active_view_state()
        saved_group = saved_view.get("selected_group", "【全部】")
        saved_is_multi = saved_view.get("is_multi", False)
        saved_types = set(saved_view.get("selected_types", []))
        
        # 恢复多选模式开关
        multi_select_var.set(saved_is_multi)
        
        if saved_group != "【全部】" and saved_group in load_stock_type_groups():
            # 恢复预设/自定义分组
            var_main_group.set(saved_group)
            group_items = set(load_stock_type_groups()[saved_group])
            for st, v in type_bool_vars.items():
                v.set(st in group_items)
            type_var.set(",".join(load_stock_type_groups()[saved_group]))
            logger.info(f"✅ [启动自愈] 成功恢复持久化异动分组: [{saved_group}]")
        elif saved_types:
            # 恢复自定义勾选集合
            var_main_group.set("【自定义选择】")
            for st, v in type_bool_vars.items():
                v.set(st in saved_types)
            type_var.set(",".join([st for st in stock_types if st in saved_types]))
            logger.info(f"✅ [启动自愈] 成功恢复持久化多选异动类型: {len(saved_types)} 类")
        else:
            var_main_group.set("【全部】")
            type_var.set("")

    # 立即应用最后持久化的分组状态到 UI
    restore_last_active_group_state()
    # --- History Strategy Filter Section ---
    history_frame = tk.Frame(root, bg="#f0f0f0", padx=5, pady=2)
    history_frame.pack(fill=tk.X, padx=10)

    # global history_filter_enabled, history_filter_var, query_history_mgr
    def _get_current_active_dataframe():
        """获取当前处于激活/显示状态的最新数据源 DataFrame"""
        global _global_enriched_cache, realdatadf, loaded_df
        # 优先使用存档数据 (如果用户加载了历史存档)
        if loaded_df is not None and not loaded_df.empty:
            return loaded_df
        # 其次使用增强后的实时数据
        if _global_enriched_cache is not None and not _global_enriched_cache.empty:
            return _global_enriched_cache
        # 最后使用基础实时数据
        if realdatadf is not None and not realdatadf.empty:
            return realdatadf
        return None

    def open_history_manager_standalone():
        """
        以多线程（Toplevel 弹窗）方式打开历史管理器。
        这种方式在同一个进程内运行，彻底规避了多进程在打包 EXE 时的各种启动和序列化问题。
        """
        global history_manager_window
        try:
            from history_manager import QueryHistoryManager
            
            # --- 1. 优先尝试查找并置顶现有 Toplevel 窗口 ---
            if history_manager_window and history_manager_window.winfo_exists():
                logger.info("History Manager window already exists, bringing to front.")
                try:
                    active_df = _get_current_active_dataframe()
                    if active_df is not None and hasattr(history_manager_window, "_manager_instance"):
                        history_manager_window._manager_instance.df_all = active_df.copy()
                        logger.info("🔗 已向已有 history_manager 注入最新数据源")
                except Exception as e:
                    logger.warning(f"Failed to inject to existing manager: {e}")
                history_manager_window.deiconify() # 取消最小化
                history_manager_window.lift()      # 置顶
                history_manager_window.focus_force() # 强制焦点
                return

            logger.info(f"Opening History Manager as Toplevel (Path: {SEARCH_HISTORY_FILE})...")
            
            # --- 2. 创建 Toplevel 窗口 ---
            # 使用 Toplevel 而非单独的进程，性能更好且在 EXE 环境下最稳定
            history_manager_window = tk.Toplevel(root)
            history_manager_window.title("Query History Manager")
            
            # 设置图标
            try:
                if 'icon_path' in globals() and os.path.exists(globals()['icon_path']):
                    history_manager_window.iconbitmap(globals()['icon_path'])
            except:
                pass

            # --- 🚀 修复：使用主程序原生的全局位置配置与缓存管理，彻底解决 window_config.json 重写冲突引起的冷启动失效 ---
            window_id = "QueryHistoryManagerWindow"
            geom = WINDOW_GEOMETRIES.get(window_id, "")
            
            if geom:
                try:
                    # 根据几何字符串初始化 _last_valid_geo
                    size_pos = geom.split("+")
                    w_h = size_pos[0].split("x")
                    history_manager_window.geometry(geom)
                    history_manager_window._last_valid_geo = (int(w_h[0]), int(w_h[1]), int(size_pos[1]), int(size_pos[2]))
                except Exception:
                    geom = ""
            
            if not geom:
                w, h = 900, 500
                mx = root.winfo_pointerx()
                my = root.winfo_pointery()
                # 偏移一点防止挡住鼠标点击点，y轴尽量居中
                history_manager_window.geometry(f"{w}x{h}+{mx + 20}+{max(0, my - h // 2)}")
                history_manager_window._last_valid_geo = (w, h, mx + 20, max(0, my - h // 2))
                
            history_manager_window.minsize(800, 450) # 物理限制最小尺寸
            
            # 监听窗口几何改变，在内存中始终保持最新的 valid geometry 状态
            def record_manager_geometry(event):
                if event.widget == history_manager_window:
                    if event.width > 200 and event.height > 100:
                        history_manager_window._last_valid_geo = (
                            event.width, event.height, 
                            history_manager_window.winfo_x(), history_manager_window.winfo_y()
                        )
            history_manager_window.bind("<Configure>", record_manager_geometry, add="+")
            
            # 将管理器注册到主窗口位置管理器中，使主程序退出时也支持联动自动保存
            WINDOWS_BY_ID[window_id] = history_manager_window
            
            # 获取最新的数据源并作为 df_all 传入
            active_df = _get_current_active_dataframe()
            manager = QueryHistoryManager(
                root=history_manager_window, 
                auto_run=True, 
                history_file=SEARCH_HISTORY_FILE,
                df_all=active_df.copy() if active_df is not None else None
            )
            # 挂载到窗口句柄上方便后续注入
            history_manager_window._manager_instance = manager
            
            # --- 🚀 修复：绑定窗口关闭协议，保存位置到主程序配置并销毁 ---
            def on_manager_close():
                try:
                    if history_manager_window.winfo_exists():
                        # 从内存缓存中读取最近一次的有效位置，防止关闭瞬间的 1x1 脏数据
                        if hasattr(history_manager_window, "_last_valid_geo") and getattr(history_manager_window, "_last_valid_geo") is not None:
                            w_curr, h_curr, x_curr, y_curr = getattr(history_manager_window, "_last_valid_geo")
                            WINDOW_GEOMETRIES[window_id] = f"{w_curr}x{h_curr}+{x_curr}+{y_curr}"
                        else:
                            WINDOW_GEOMETRIES[window_id] = history_manager_window.geometry()
                    
                    # 安排一次保存（触发主程序的 schedule_save_positions 异步写盘）
                    schedule_save_positions()
                    manager.close()
                except Exception as e:
                    logger.error(f"Error during manager close position saving: {e}")
                finally:
                    try:
                        history_manager_window.destroy()
                    except:
                        pass
                    # 从全局 WINDOWS_BY_ID 移除，避免主程序退出重复处理已销毁窗口
                    if window_id in WINDOWS_BY_ID:
                        del WINDOWS_BY_ID[window_id]
            
            history_manager_window.protocol("WM_DELETE_WINDOW", on_manager_close)
            history_manager_window.bind("<Escape>", lambda event: on_manager_close())
            
            logger.info("History Manager (Toplevel) opened successfully.")
            
            # [🚀 修复] 确保新创建的窗口立即获得焦点并置顶
            history_manager_window.lift()
            history_manager_window.focus_force()
            
        except ImportError as e:
            logger.error(f"Import error in open_history_manager: {e}")
            messagebox.showwarning("Error", f"Failed to import history_manager: {e}")
        except Exception as e:
            logger.error(f"Failed to open history manager toplevel: {e}")
            messagebox.showwarning("Error", f"Failed to open manager: {e}")

    def _format_history_item_local(item):
        """[NEW] 异动联动专用格式化：备注 | [Hit: N] | 逻辑"""
        if not isinstance(item, dict): return str(item)
        q = item.get("query", "").strip()
        q = " ".join(q.split()) # 压缩空白
        note = item.get("note", "").strip()
        hit = item.get("hit", "")
        parts = []
        if note: parts.append(note)
        if hit != "" and hit is not None: parts.append(f"[Hit: {hit}]")
        parts.append(q)
        return "  |  ".join(parts)

    def reload_history_from_disk():
        """刷新历史记录（从磁盘重新加载）"""
        global query_history_mgr, history_entry, root
        if query_history_mgr:
            try:
                h1, h2, h3, h4, h5 = query_history_mgr.load_search_history()
                query_history_mgr.history1, query_history_mgr.history2 = h1, h2
                query_history_mgr.history3, query_history_mgr.history4, query_history_mgr.history5 = h3, h4, h5
                
                # 获取当前展示列表
                cur_key = query_history_mgr.current_key
                target = h1
                if cur_key == "history2": target = h2
                elif cur_key == "history3": target = h3
                elif cur_key == "history4": target = h4
                elif cur_key == "history5": target = h5
                
                # 更新 UI：采用 "备注 | [Hit: N] | 逻辑" 格式
                if 'history_combo' in globals():
                    history_combo['values'] = [_format_history_item_local(r) for r in target]
                from stock_logic_utils import toast_message
                toast_message(root, "✅ 历史记录已同步")
                logger.info(f"🔄 Reloaded {len(target)} queries from disk.")
            except Exception as e:
                logger.error(f"Reload history error: {e}")

    # [FIX] 缩小 Manage 按钮并添加刷新按钮
    tk.Button(history_frame, text="Manage", command=open_history_manager_standalone, 
              font=('Microsoft YaHei', 8), bg="#e1f5fe", padx=2, pady=0).pack(side=tk.LEFT, padx=1)
    
    tk.Button(history_frame, text="🔄", command=reload_history_from_disk, 
              font=('Microsoft YaHei', 8), bg="#f0f4c3", padx=2, pady=0).pack(side=tk.LEFT, padx=1)

    def calculate_history_hits_ui():
        """[NEW] 计算当前历史记录的命中数并更新下拉列表"""
        global query_history_mgr, history_entry, realdatadf, root, uniq_var, loaded_df, selected_date
        global _global_enriched_cache
        
        # [🚀 修复] 数据衔接：如果实时流为空但加载了最新交易日存档，则恢复实时流引用，以支持增强逻辑
        if realdatadf.empty and loaded_df is not None and not loaded_df.empty and selected_date:
            try:
                latest_td = _get_latest_trade_day()
                if selected_date == latest_td:
                    realdatadf = loaded_df
                    logger.info(f"🔗 已将存档数据 [{selected_date}] 衔接至 realdatadf 以支持实时增强计算")
            except Exception as e:
                logger.error(f"Data bridging failed: {e}")

        if not query_history_mgr or realdatadf.empty:
            from stock_logic_utils import toast_message
            toast_message(root, "⚠️ 数据未就绪或未加载历史")
            return

        # 获取当前历史组
        cur_key = query_history_mgr.current_key
        target = query_history_mgr.history1
        if cur_key == "history2": target = query_history_mgr.history2
        elif cur_key == "history3": target = query_history_mgr.history3
        elif cur_key == "history4": target = query_history_mgr.history4
        elif cur_key == "history5": target = query_history_mgr.history5
        
        if not target: return

        from query_engine_util import query_engine
        from stock_logic_utils import toast_message
        
        # [🚀 性能优化] 智能判定命中统计的数据源
        # 采用与 _get_stock_changes 一致的 do_enrich 逻辑
        do_enrich = True
        if selected_date is not None:
            do_enrich = False
            try:
                # 只要加载的是“最新交易日”的数据，无论现在是什么时间，都允许增强（衔接实时列）
                latest_td = _get_latest_trade_day()
                if selected_date == latest_td:
                    do_enrich = True
                logger.info(f"[🧪 Hit] selected_date={selected_date}, latest_td={latest_td}, do_enrich={do_enrich}")
            except Exception as e:
                logger.warning(f"[🧪 Hit] 日期判定异常: {e}")
                # 兜底：如果日期计算失败，且确实等于今天，也允许增强
                if selected_date == get_today():
                    do_enrich = True

        if not do_enrich and loaded_df is not None:
            # 纯历史模式：使用存档并对齐字段
            test_df = loaded_df.copy()
            
            # [🚀 修复] 如果存档未展开，手动触发展开
            if '涨幅' not in test_df.columns and '相关信息' in test_df.columns:
                test_df = process_full_dataframe(test_df)

            # 扩展映射表，兼容更多可能的列名
            mapping = {
                '价格': 'close', '最新价': 'close', '现价': 'close', 
                '涨幅': 'pct', 
                '量': 'volume', '成交量': 'volume',
                '成交额': 'turnover',
                '最高': 'high', '最低': 'low', '开盘': 'open',
                '板块': '异动类型'  # 兼容性映射：Query 可能使用 '异动类型'
            }
            for cn, en in mapping.items():
                if cn in test_df.columns and en not in test_df.columns:
                    test_df[en] = test_df[cn]
            
            # [🚀 修复] 兜底逻辑：如果 OHLC 字段依然缺失，则回退到 close，防止查询引擎报 name 'open' is not defined
            if 'close' in test_df.columns:
                for col in ['open', 'high', 'low']:
                    if col not in test_df.columns:
                        test_df[col] = test_df['close']
            else:
                logger.warning(f"[🧪 Hit] 警告: test_df 中缺少 'close' 核心列. Columns: {test_df.columns.tolist()}")
        else:
            # 实时/衔接模式：使用行情增强缓存
            if _global_enriched_cache is None:
                _get_stock_changes()
            test_df = _global_enriched_cache if _global_enriched_cache is not None else realdatadf
            
            # [🚀 修复] 衔接模式下也要确保 '异动类型' 这个别名可用（QueryEngine 偏好英文或标准化字段）
            if test_df is not None and '板块' in test_df.columns and '异动类型' not in test_df.columns:
                test_df['异动类型'] = test_df['板块']
                
            logger.debug(f"[🧪 Hit] 增强模式. Columns: {test_df.columns.tolist() if test_df is not None else 'None'}")
        
        # [🚀 修复] 如果打开了 Uniq 选项，测试命中数时也需要去重，以保持与显示数据一致
        if test_df is not None and not test_df.empty and uniq_var.get():
            test_df = test_df.drop_duplicates(subset=['代码'])
        new_values = []
        for item in target:
            q = item.get("query", "")
            note = item.get("note", "")
            
            hit_count = 0
            try:
                # 使用缓存后的数据执行，极大提升 🧪 点击响应速度
                res = query_engine.execute(test_df, q)
                if res is not None: hit_count = len(res)
            except Exception as e:
                logger.error(f"Hit calculation failed for {q}: {e}")
                
            # 保存命中数到内存
            item["hit"] = hit_count
            
            # 采用统一的显示格式化逻辑
            display = _format_history_item_local(item)
            new_values.append(display)
            
        if 'history_combo' in globals():
            history_combo['values'] = new_values
        
        # [NEW] 自动刷新当前选中的显示（以反映最新的命中数）
        current_val = history_filter_var.get()
        if current_val:
            # 在新列表中寻找对应的记录
            for idx, item in enumerate(target):
                # 通过逻辑内容匹配
                if item.get("query") in current_val:
                    new_display = _format_history_item_local(item)
                    history_filter_var.set(new_display)
                    # [🚀 修复] 确保长公式显示在最前面（视口回滚到 index 0）
                    history_combo.xview_moveto(0)
                    history_combo.icursor(0)
                    break

        toast_message(root, f"✅ 策略命中统计完成 (n={len(target)})")
        
        # 同步更新编辑器里的 Treeview（如果打开了）
        if query_history_mgr:
            query_history_mgr.refresh_tree()

    tk.Button(history_frame, text="Hit", command=calculate_history_hits_ui, 
              font=('Microsoft YaHei', 8), bg="#fff9c4", padx=2, pady=0).pack(side=tk.LEFT, padx=1)

    history_filter_enabled = tk.BooleanVar(value=False)
    tk.Checkbutton(history_frame, text="过滤", variable=history_filter_enabled, 
                   command=lambda: quick_refresh_ui(), bg="#f0f0f0", font=('Microsoft YaHei', 9)).pack(side=tk.LEFT)

    history_filter_var = tk.StringVar()
    # [🚀 恢复方案] 使用 state="normal" 的 Combobox，既是输入框也能下拉
    history_combo = ttk.Combobox(history_frame, textvariable=history_filter_var, state="normal", width=60, font=('Microsoft YaHei', 9))
    history_combo.pack(side=tk.LEFT, padx=5)

    def on_history_selected(event=None):
        """当选择历史或在框内按回车时触发"""
        quick_refresh_ui()
        # [🚀 修复] 确保长公式显示在最前面（从左侧开始显示）
        history_combo.xview_moveto(0)
        history_combo.icursor(0)

    history_combo.bind("<<ComboboxSelected>>", on_history_selected)
    history_combo.bind("<Return>", on_history_selected)

    # 初始化下拉列表数据
    def refresh_combo_list():
        if not query_history_mgr: return
        h = query_history_mgr.load_search_history()
        cur_key = query_history_mgr.current_key
        target = h[0]
        if cur_key == "history2": target = h[1]
        elif cur_key == "history3": target = h[2]
        elif cur_key == "history4": target = h[3]
        elif cur_key == "history5": target = h[4]
        history_combo['values'] = [_format_history_item_local(r) for r in target]

    # 在管理器初始化后刷新列表

    def open_history_editor():
        global query_history_mgr
        if query_history_mgr:
            active_df = _get_current_active_dataframe()
            if active_df is not None:
                query_history_mgr.df_all = active_df.copy()
                logger.info(f"🔗 已成功为 query_history_mgr 注入当前数据源 (len={len(active_df)})")
            query_history_mgr.open_editor()

    tk.Button(history_frame, text="⚙️ 策略编辑", command=open_history_editor, 
              font=('Microsoft YaHei', 9), padx=5).pack(side=tk.LEFT, padx=2)

    # Initialize History Manager
    query_history_mgr = QueryHistoryManager(
        root=root,
        search_combo1=history_combo,
        history_file=SEARCH_HISTORY_FILE
    )
    refresh_combo_list() # 初始化列表

    # [🚀 修复] 彻底解决高分屏与打包环境下 Combobox 第一次展开超级小、位置跑偏的问题
    try:
        root.tk.eval(r'''
        proc ttk::combobox::PlacePopdown {cb popdown} {
            update idletasks
            set x [winfo rootx $cb]
            set y [winfo rooty $cb]
            set w [winfo width $cb]
            set h [winfo height $cb]

            # 坐标防丢（若首次获取到异常的负数或0，尝试从顶级窗口换算）
            if {$x <= 0 && [winfo ismapped [winfo toplevel $cb]]} {
                set x [expr {[winfo rootx [winfo toplevel $cb]] + [winfo x $cb]}]
            }

            set reqw [winfo reqwidth $popdown]
            if {$w < $reqw} {
                set optw $reqw
            } else {
                set optw $w
            }

            set sw [winfo screenwidth $cb]
            set sh [winfo screenheight $cb]

            if {$optw > [expr {$sw - 40}]} {
                set optw [expr {$sw - 40}]
            }
            if {[expr {$x + $optw}] > $sw} {
                set x [expr {$sw - $optw - 10}]
            }
            if {$x < 10} { set x 10 }

            set postheight [winfo reqheight $popdown]
            # 关键：对首次渲染可能出现的未初始化极小高度（<60px）进行硬保底（防止第一次点击缩成一条细缝）
            if {$postheight < 60} {
                set postheight 200
            }

            if {[expr {$y + $h + $postheight}] > $sh} {
                set posty [expr {$y - $postheight}]
            } else {
                set posty [expr {$y + $h}]
            }

            wm geometry $popdown "${optw}x${postheight}+${x}+${posty}"
        }
        ''')
    except Exception as e:
        logger.warning(f"Combobox PlacePopdown hook 注入异常: {e}")

    # 静默预热 history_combo，确保初次点击前已完成物理测量
    def _prewarm_history_combo():
        try:
            history_combo.tk.call('ttk::combobox::PopdownWindow', history_combo._w)
            popdown_w = history_combo._w + '.popdown'
            history_combo.tk.call('wm', 'withdraw', popdown_w)
            history_combo.tk.call('update', 'idletasks')
        except Exception:
            pass

    root.after(300, _prewarm_history_combo)
    
    # [NEW] 默认使用最近一次策略（由持久化 load_linkage_config 处理）

    # --- 全量恢复持久化状态 (包含 History 状态) --- 已移动至 root.after 延迟执行
    # load_linkage_config()

    # # 创建搜索框和按钮
    # # 创建搜索框和按钮
    search_frame = tk.Frame(root, bg="#f0f0f0", padx=5, pady=5)
    search_frame.pack(fill=tk.X, padx=10)

    tk.Label(search_frame, text="代码:", font=('Microsoft YaHei', 9), 
            bg="#f0f0f0").pack(side=tk.LEFT, padx=(0, 2))

    # 加载历史记录
    all_keywords = load_keywords_from_config()
    code_entry = ttk.Combobox(search_frame, width=12, font=('Microsoft YaHei', 9), values=all_keywords)
    code_entry.pack(side=tk.LEFT, padx=5)
    
    # 默认选择第一个 (用户要求启动加载也是空的)
    # if all_keywords:
    #     code_entry.set(all_keywords[0])

    code_entry.bind("<KeyRelease>", on_code_entry_change)
    code_entry.bind("<<ComboboxSelected>>", lambda e: search_by_code())
    code_entry.bind("<Return>", search_by_code)
    code_entry.bind("<Button-3>", right_click_paste)

    search_btn = tk.Button(search_frame, text="搜索", command=lambda: search_by_code(onclick=True), 
                          font=('Microsoft YaHei', 9), bg="#5b9bd5", fg="white",
                          padx=5, pady=2, relief="flat")
    search_btn.pack(side=tk.LEFT, padx=2)

    delete_btn = tk.Button(search_frame, text="删除", command=delete_current_keyword_ui,
                          font=('Microsoft YaHei', 9), bg="#f44336", fg="white",
                          padx=5, pady=2, relief="flat")
    delete_btn.pack(side=tk.LEFT, padx=2)

    clear_btn = tk.Button(search_frame, text="清空", 
                         command=clear_code_entry,
                         font=('Microsoft YaHei', 9), 
                         padx=5, pady=2)
    clear_btn.pack(side=tk.LEFT, padx=2)

    archive_loader_btn = tk.Button(search_frame, text="存档", command=open_archive_loader,
                                  font=('Microsoft YaHei', 9), padx=5, pady=2)
    archive_loader_btn.pack(side=tk.RIGHT, padx=2)

    btn_rearrange = tk.Button(search_frame, text="重排", command=rearrange_monitors_per_screen,
                             font=('Microsoft YaHei', 9), padx=5, pady=2)
    btn_rearrange.pack(side=tk.RIGHT, padx=2)
    # [🚀 新增] 重排按钮绑定右键：弹出重排过滤策略菜单与自定义配置对话框
    btn_rearrange.bind("<Button-3>", show_rearrange_context_menu)

    analysi = tk.Button(search_frame, text="分析", 
                         command=lambda r=root: open_detailed_analysis(r),
                         font=('Microsoft YaHei', 9), 
                         padx=5, pady=2)
    analysi.pack(side=tk.RIGHT, padx=2)

    clear_all_btn = tk.Button(search_frame, text="清除", 
                         command=lambda: [type_var.set(""), search_by_type()],
                         font=('Microsoft YaHei', 9), 
                         padx=5, pady=2)
    clear_all_btn.pack(side=tk.RIGHT, padx=2)

    # [🚀 新增] Luck 挖掘与测试弹出快捷按钮 (左键异步挖掘弹出，右键快捷菜单)
    def show_luck_context_menu(event):
        try:
            m = tk.Menu(root, tearoff=0)
            m.add_command(label="🎯 立即执行 Luck 挖掘弹出", 
                          command=lambda: test_realtime_popup_scan(root, trigger_btn=btn_luck, is_async=True))
            m.add_separator()
            policy = load_rearrange_policy()
            auto_popup_var = tk.BooleanVar(master=root, value=policy.get("auto_popup_enabled", True))

            def toggle_auto_popup():
                current = load_rearrange_policy()
                current["auto_popup_enabled"] = auto_popup_var.get()
                if not save_rearrange_policy(current):
                    toast_message(root, "自动弹出设置保存失败")

            def set_popup_limit():
                from tkinter import simpledialog
                current = load_rearrange_policy()
                limit = simpledialog.askinteger(
                    "每日自动弹出限额", "请输入当日同时存活的自动弹窗上限（0 为不弹出）：",
                    parent=root, initialvalue=current.get("auto_popup_limit", 10), minvalue=0, maxvalue=999)
                if limit is not None:
                    current = load_rearrange_policy()
                    current["auto_popup_limit"] = limit
                    if not save_rearrange_policy(current):
                        toast_message(root, "自动弹出限额保存失败")

            m.add_checkbutton(label="🔔 盘中自动弹出", variable=auto_popup_var, command=toggle_auto_popup)
            m.add_command(label=f"🔢 每日弹出限额：{policy.get('auto_popup_limit', 10)} 只...", command=set_popup_limit)
            m.add_separator()
            m.add_command(label="⚙️ 配置重排与挖掘策略...", command=lambda: open_rearrange_policy_dialog(root))
            m.add_command(label="🚫 管理自动弹出黑名单...", command=lambda: open_blacklist_manager_dialog(root))
            m.post(event.x_root, event.y_root)
        except Exception as e_m:
            logger.debug(f"Luck 右键菜单异常: {e_m}")

    btn_luck = tk.Button(search_frame, text="Luck", 
                         command=lambda: test_realtime_popup_scan(root, trigger_btn=btn_luck, is_async=True),
                         font=('Microsoft YaHei', 9, 'bold'),
                         fg="#b71c1c",
                         padx=6, pady=2)
    btn_luck.pack(side=tk.RIGHT, padx=(2, 6))
    btn_luck.bind("<Button-3>", show_luck_context_menu)

    


    # 创建Treeview组件和滚动条
    default_columns = ('时间', '代码', '名称','count', '异动类型', '涨幅', '价格', '量')
    custom_cols_str = getattr(CFG, 'custom_columns', "")
    if custom_cols_str and custom_cols_str.strip():
        columns = tuple([x.strip().strip("'").strip('"') for x in custom_cols_str.split(",") if x.strip()])
    else:
        columns = default_columns
    tree_frame = tk.Frame(root)
    tree_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

    tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="extended")
    vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
    hsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

    for col in columns:
        tree.heading(col, text=col, command=lambda c=col: sort_treeview(tree, c, False))
        # if col in ['涨幅', '价格', '量','count']:
        if col in ['涨幅', '量','count']:
            w = get_column_width("main_tree", col, 30)
            tree.column(col, width=w, anchor=tk.CENTER, minwidth=20)
        elif col in ['价格']:
            w = get_column_width("main_tree", col, 40)
            tree.column(col, width=w, anchor=tk.CENTER, minwidth=30)
        elif col in ['异动类型', '板块']:
            w = get_column_width("main_tree", col, 100)
            tree.column(col, width=w, anchor=tk.CENTER, minwidth=60)
        elif col in ['dff', 'dff2', 'rank']:
            w = get_column_width("main_tree", col, 50)
            tree.column(col, width=w, anchor=tk.CENTER, minwidth=30)
        else:
            w = get_column_width("main_tree", col, 60)
            tree.column(col, width=w, anchor=tk.CENTER, minwidth=30)
        # tree.column(col, width=120, anchor=tk.CENTER)


    # 布局
    tree.grid(row=0, column=0, sticky="nsew")
    vsb.grid(row=0, column=1, sticky="ns")
    hsb.grid(row=1, column=0, sticky="ew")

    tree_frame.grid_rowconfigure(0, weight=1)
    tree_frame.grid_columnconfigure(0, weight=1)

    # 绑定选择事件
    def on_main_tree_select(event):
        selected = tree.selection()
        if selected:
            vals = tree.item(selected[0], "values")
            timestamp = vals[0]
            code = vals[1]
            # 🚀 [IPC UPGRADE] 监控主表联动
            send_to_tdx(code, timestamp)
    
    tree.bind("<<TreeviewSelect>>", on_main_tree_select)
    tree.bind("<ButtonRelease-1>", lambda event: save_window_positions())



    # 添加键盘快捷键
    root.bind("<F5>", lambda event: refresh_data())
    root.bind("<Control-r>", lambda event: refresh_data())

    # [🚀 新增] 主窗口与主表绑定 Q 键：把所有监控带到最前显示（不用置顶，不用重排）
    root.bind("<Key-q>", bring_all_monitors_to_front)
    root.bind("<Key-Q>", bring_all_monitors_to_front)
    tree.bind("<Key-q>", bring_all_monitors_to_front)
    tree.bind("<Key-Q>", bring_all_monitors_to_front)

    # [🚀 新增] 主窗口与主表绑定 Alt+F 键：执行监控小窗口智能重排
    for seq in ("<Alt-f>", "<Alt-F>", "<Alt-Key-f>", "<Alt-Key-F>"):
        root.bind(seq, trigger_rearrange_hotkey)
        tree.bind(seq, trigger_rearrange_hotkey)

    # 设置你希望任务每天执行的时间（例如：每天 23:00）
    target_hour = 15
    target_minute = 5


    # 底部容器
    bottom_frame = tk.Frame(root, bg="#f0f0f0")
    bottom_frame.pack(side=tk.BOTTOM, fill=tk.X)

    # 左边状态栏
    left_frame = tk.Frame(bottom_frame, bg="#f0f0f0")
    left_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)

    status_var = tk.StringVar(value="Ready | Waiting...")
    status_label1 = tk.Label(left_frame, textvariable=status_var, relief=tk.SUNKEN, anchor=tk.W, bg="#f0f0f0", padx=5, pady=2)
    status_label1.pack(fill=tk.X, expand=True)

    # 右边任务状态
    right_frame = tk.Frame(bottom_frame, bg="#f0f0f0")
    right_frame.pack(side=tk.RIGHT)

    status_label2 = tk.Label(right_frame, text=f"Daily task at {target_hour:02d}:{target_minute:02d}", font=('Microsoft YaHei', 10), bg="#f0f0f0")
    status_label2.pack(side=tk.LEFT, padx=5)

    status_label3 = tk.Label(right_frame, text="Update every 5 minutes", font=('Microsoft YaHei', 10), bg="#f0f0f0")
    status_label3.pack(side=tk.LEFT, padx=5)

    # 初始加载数据
    root.after(100, lambda: populate_treeview())
    # [🚀 启动自愈] 延迟数据加载完成后自动恢复主表格持久化排序方式与顺序
    root.after(600, lambda: restore_last_table_sort(tree))

    load_alerts()

    # 保存上次打开的股票和时间
    last_open_times = {}
    # 保存已经打开的编辑窗口引用
    open_editors = {}

    def update_gui(stock_info):
        global last_open_times, open_editors

        if not isinstance(stock_info, dict):
            return

        code = stock_info.get("code")
        if not code:
            return

        name = stock_info.get("name")
        percent = stock_info.get("percent")
        price = stock_info.get("price")
        vol = stock_info.get("volume")
        high = stock_info.get("high", None)
        lastp1d = stock_info.get("lastp1d", None)
        stock_tuple = (code, name, high, lastp1d, percent, price, vol)
        logger.info(f"stock_code : {code} name : {name} percent : {percent} price : {price} vol : {vol}")

        # --- ① 检查防抖（1秒内不重复打开） ---
        now = time.time()
        last_time = last_open_times.get(code, 0)
        if now - last_time < 1.0:
            logger.info(f"[防抖] 阻止重复打开: {code}")
            return
        last_open_times[code] = now

        # --- ② 检查是否已有打开窗口 ---
        if code in open_editors:
            win = open_editors[code]
            if win and win.winfo_exists():
                try:
                    # 联动聚焦前检查 Grab 状态（日历交互保护）
                    try:
                        if root.grab_current():
                            return
                    except:
                        pass
                    
                    if not (date_entry and hasattr(date_entry, "_top_cal") and date_entry._top_cal.winfo_exists()):
                        win.lift()
                        win.focus_force()
                    logger.info(f"[提示] 已存在编辑窗口，聚焦: {code}")
                except Exception as e:
                    logger.info(f"[警告] 聚焦失败: {e}")
                return
            else:
                # 如果记录存在但窗口已关闭，则清理
                open_editors.pop(code, None)

        # --- ③ 自动同步代码（根据开关决定是否自动切换主表过滤） ---
        if link_code_var and link_code_var.get():
            safe_set_stock_code(code_entry, code)
            search_by_code()

        win = open_alert_editor(code, new=True, stock_info=stock_tuple, parent_win=root)

        # --- ④ 保存窗口引用 ---
        if win and hasattr(win, "winfo_exists"):
            open_editors[code] = win

            # 当窗口关闭时自动清除记录
            def _on_close(c=code, w=win):
                if c in open_editors:
                    open_editors.pop(c, None)
                try:
                    w.destroy()
                except Exception:
                    pass

            win.protocol("WM_DELETE_WINDOW", _on_close)

    # # 定义回调函数，用于线程安全更新 GUI
    # def update_gui(stock_info):
    #     # label_main.config(text=f"已接收: {code}")
    #     # label_last.config(text=f"最后接收: {code}")
    #     # 1. 推送代码到输入框
    #     # logger.info(f'code : {stock_info}')
    #     # search_by_code()
    #     # if stock_info and stock_info is not None:
    #     global last_open_times
    #     if not isinstance(stock_info, dict):
    #         return

    #     code = stock_info.get("code")
    #     name = stock_info.get("name")
    #     percent = stock_info.get("percent")
    #     price = stock_info.get("price")
    #     vol = stock_info.get("volume")
    #     # 补齐 7 列
    #     high = stock_info.get("high", None)
    #     lastp1d = stock_info.get("lastp1d", None)
    #     stock_tuple = (code, name, high, lastp1d, percent, price, vol)
    #     logger.info(f'stock_code : {stock_code} name : {name} percent : {percent} price : {price} vol : {vol}')

    #     # --- 防抖逻辑 ---
    #     now = time.time()
    #     last_time = last_open_times.get(code, 0)
    #     if now - last_time < 3.0:  # 小于1秒不再重复打开
    #         logger.info(f"[防抖] 已阻止重复打开编辑器: {code}")
    #         return
    #     last_open_times[code] = now
    #     # 更新输入框
    #     code_entry.delete(0, tk.END)
    #     code_entry.insert(0, code)
    #     search_by_code()
    #     # code_entry.event_generate("<Return>")
    #     # 打开编辑器
    #     open_alert_editor(stock_code,new=True, stock_info=stock_tuple,parent_win=root)


    # 启动命名管道服务器线程
    t = threading.Thread(target=pipe_server, args=(lambda code: root.after(0, lambda: update_gui(code)),), daemon=True)
    t.start()

    # if get_now_time_int() > 1530 and not date_write_is_processed:
    #     start_async_save()

    tree.bind("<Button-3>", show_context_menu)

    context_menu = tk.Menu(root, tearoff=0)
    context_menu.add_command(label="添加到监控", command=add_selected_stock)
    context_menu.add_command(label="打开报警中心", command=lambda: open_alert_center())


    #初始化窗口位置
    root.after(2*1000, lambda: update_position_window(root, "main"))

    process_queue(root)

    # 自动加载并开启监控窗口 (分帧平滑异步创建，释放 Tkinter 事件泵，彻底杜绝白屏卡死)
    initial_monitor_list = load_monitor_list()
    if initial_monitor_list:
        def _schedule_create_monitor(idx=0):
            if idx >= len(initial_monitor_list):
                return
            stock_info = initial_monitor_list[idx]
            try:
                if isinstance(stock_info, list) and stock_info:
                    stock_code = stock_info[0]
                    if stock_code not in monitor_windows:
                        monitor_win = create_monitor_window(stock_info)
                        monitor_windows[stock_code] = monitor_win
                elif isinstance(stock_info, str):
                    stock_code = stock_info
                    if stock_code not in monitor_windows:
                        monitor_win = create_monitor_window([stock_code, "未知", "未知", 0, 0])
                        monitor_windows[stock_code] = monitor_win
            except Exception as e_m_create:
                logger.debug(f"创建监控窗口异常 ({stock_info}): {e_m_create}")
            root.after(35, lambda: _schedule_create_monitor(idx + 1))

        root.after(80, lambda: _schedule_create_monitor(0))

    # 主线程启动后
    # root.after(1000, process_ui_queue)
    # root.after(5000, process_data_queue)

    # 假设点击按钮触发后台保存
    #quene 模式
    # start_async_save_dataframe()
    #-----------------------------
    # 保存关键字（新关键字放最前面）
    # save_keyword_to_config("航天")
    # save_keyword_to_config("汽车")

    # 读取所有关键字
    all_keywords = load_keywords_from_config()
    print(all_keywords)  # ['汽车', '航天', ...]

    # 读取最优先关键字
    # top_kw = load_top_keyword_from_config()
    # if top_kw:
    #     code_entry.delete(0, tk.END)
    #     code_entry.insert(0, top_kw)
    #     root.after(10000, search_by_code)  # 调用搜索函数

    root.after(10000, flush_alerts)

    # 首次调用任务，启动定时循环
    check_file_status = check_readldf_exist()
    if not check_file_status:
        schedule_workday_task(root, target_hour, target_minute,immediate=True)
    else:
        # 启动定时任务调度
        schedule_workday_task(root, target_hour, target_minute)

    schedule_worktime_task(tree)

    #重复了schedule_workday_task
    schedule_daily_archive(root, hour=15, minute=5, archive_file=None)

    # 启动定时任务调度
    schedule_get_ths_code_task()

    #每日定时初始化
    schedule_daily_init(root)


    # 在主程序初始化时调用一次
    reset_lift_flags()

    # 延迟执行配置加载与重型刷新，彻底避开启动时的 IO/DLL 冲突
    root.after(500, load_linkage_config)
    root.after(1000, refresh_all_stock_data)
    # [🚀 修复] 启动后自动根据当前的 Uniq 状态计算一次命中数，确保首屏一致性
    root.after(2000, lambda: globals().get('calculate_history_hits_ui')() if globals().get('calculate_history_hits_ui') else None)
    bind_hotkeys(root)

    start_dpi_monitor(root)

    root.bind("<FocusIn>", on_window_focus, add="+")
    # root.bind("<Configure>", lambda event: update_window_position("main"))
    root.protocol("WM_DELETE_WINDOW", lambda: on_closing(root, "main"))
    root.mainloop()

# -*- coding: UTF-8 -*-
'''
Created on 2015-3-11
@author: Casey
'''
import logging
from logging.handlers import RotatingFileHandler, QueueHandler, QueueListener
import multiprocessing
import os
import atexit

# _GLOBAL_LOGGER = None
# _GLOBAL_LOG_NAME = None
# _GLOBAL_QUEUE = None
# _GLOBAL_LISTENER = None

import sys,os
# sys.path.append("..")
# from JohnsonUtil.LoggerFactoryMultiprocess import MultiprocessHandler
import configparser
# from config.loader import GlobalConfig

import ctypes
import shutil

# --- Win32 API 用于获取 EXE 原始路径 (仅限 Windows) ---
def _get_win32_exe_path():
    """
    使用 Win32 API 获取当前进程的主模块路径。
    这在 Nuitka/PyInstaller 的 Onefile 模式下能可靠地返回原始 EXE 路径。
    """
    # 假设是 32767 字符的路径长度是足够的
    MAX_PATH_LENGTH = 32767 
    buffer = ctypes.create_unicode_buffer(MAX_PATH_LENGTH)
    
    # 调用 GetModuleFileNameW(HMODULE hModule, LPWSTR lpFilename, DWORD nSize)
    # 传递 NULL 作为 hModule 获取当前进程的可执行文件路径
    ctypes.windll.kernel32.GetModuleFileNameW(
        None, buffer, MAX_PATH_LENGTH
    )
    return os.path.dirname(os.path.abspath(buffer.value))


def get_app_root() -> str:
    """Nuitka / PyInstaller / dev 统一兼容的物理可执行程序所在绝对根目录"""
    env_root = os.environ.get("INSTOCK_APP_ROOT")
    if env_root and os.path.exists(env_root):
        return env_root

    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY")
    if onefile_bin and os.path.exists(onefile_bin):
        calculated_root = os.path.dirname(os.path.abspath(onefile_bin))
        os.environ["INSTOCK_APP_ROOT"] = calculated_root
        return calculated_root

    def _is_inside_temp_dir(path: str) -> bool:
        if not path:
            return False
        path_norm = os.path.normpath(os.path.normcase(os.path.abspath(path)))
        for env_name in ("NUITKA_ONEFILE_DIRECTORY", "TEMP", "TMP", "SystemRoot"):
            env_val = os.environ.get(env_name)
            if env_val:
                try:
                    env_norm = os.path.normpath(os.path.normcase(os.path.abspath(env_val)))
                    if env_norm in path_norm:
                        return True
                except Exception:
                    pass
                try:
                    env_real = os.path.normpath(os.path.normcase(os.path.realpath(env_val)))
                    if env_real in path_norm:
                        return True
                except Exception:
                    pass
        for pattern in (
            "instock_nuitka", "ats_nuitka", "multiperiodtester_nuitka",
            "onefile_", "_meipass", "\\temp\\", "/temp/",
        ):
            if pattern in path_norm:
                return True
        return False

    is_nuitka = "__compiled__" in globals() or "NUITKA_ONEFILE_DIRECTORY" in os.environ or "NUITKA_ONEFILE_BINARY" in os.environ
    calculated_root = None
    if is_nuitka:
        if sys.argv and sys.argv[0]:
            argv0_abspath = os.path.abspath(sys.argv[0])
            if os.path.basename(argv0_abspath).lower() not in ('python.exe', 'pythonw.exe', 'python', 'pythonw'):
                if not _is_inside_temp_dir(argv0_abspath):
                    calculated_root = os.path.dirname(argv0_abspath)
    if not calculated_root:
        if getattr(sys, "frozen", False) or is_nuitka:
            exe_abspath = os.path.abspath(sys.executable)
            if not _is_inside_temp_dir(exe_abspath):
                calculated_root = os.path.dirname(exe_abspath)
    if not calculated_root:
        try:
            path = os.path.dirname(os.path.abspath(__file__))
            if os.path.basename(path) == 'JohnsonUtil':
                path = os.path.dirname(path)
            if _is_inside_temp_dir(path):
                for sp in sys.path:
                    if sp and not _is_inside_temp_dir(sp):
                        calculated_root = os.path.abspath(sp)
                        break
                if not calculated_root:
                    calculated_root = os.getcwd()
            else:
                calculated_root = path
        except Exception:
            calculated_root = os.getcwd()

    os.environ["INSTOCK_APP_ROOT"] = calculated_root
    return calculated_root


def get_base_path():
    """
    获取程序基准路径。在 Windows 打包环境 (Nuitka/PyInstaller) 中，
    使用 Win32 API 优先获取真实的 EXE 目录。
    """
    
    # 检查是否为 Python 解释器运行
    is_interpreter = os.path.basename(sys.executable).lower() in ('python.exe', 'pythonw.exe')
    
    # 🚀 Nuitka 专属定制局部修复：如果是由 Nuitka 打包编译，强行将 is_interpreter 设为 False，避免误入脚本模式
    if "__compiled__" in globals() or "NUITKA_ONEFILE_DIRECTORY" in os.environ:
        is_interpreter = False
        
    # 1. 普通 Python 脚本模式
    if is_interpreter and not getattr(sys, "frozen", False):
        # 只有当它是 python.exe 运行 且 没有 frozen 标志时，才进入脚本模式
        try:
            # 此时 __file__ 是可靠的
            path = os.path.dirname(os.path.abspath(__file__))
            if os.path.basename(path) == 'JohnsonUtil':
                path = os.path.dirname(path)
            # print(f"[DEBUG] Path Mode: Python Script (__file__). Path: {path}")
            return path
        except NameError:
             pass # 忽略交互模式
    
    # 2. Windows 打包模式 (Nuitka/PyInstaller EXE 模式)
    # 只要不是解释器运行，或者 sys.frozen 被设置，我们就认为是打包模式
    if sys.platform.startswith('win'):
        try:
            # 无论是否 Onefile，Win32 API 都会返回真实 EXE 路径
            real_path = _get_win32_exe_path()
            
            # 核心：确保我们返回的是 EXE 的真实目录
            if real_path != os.path.dirname(os.path.abspath(sys.executable)):
                 # 这是一个强烈信号：sys.executable 被欺骗了 (例如 Nuitka Onefile 启动器)，
                 # 或者程序被从其他地方调用，我们信任 Win32 API。
                 # print(f"[DEBUG] Path Mode: WinAPI (Override). Path: {real_path}")
                 return real_path
            
            # 如果 Win32 API 结果与 sys.executable 目录一致，且我们处于打包状态
            if not is_interpreter:
                 # print(f"[DEBUG] Path Mode: WinAPI (Standalone). Path: {real_path}")
                 return real_path

        except Exception:
            pass 

    # 3. 最终回退（适用于所有打包模式，包括 Linux/macOS）
    if getattr(sys, "frozen", False) or not is_interpreter:
        path = os.path.dirname(os.path.abspath(sys.executable))
        print(f"[DEBUG] Path Mode: Final Fallback. Path: {path}")
        return path

    # 4. 极端脚本回退
    print(f"[DEBUG] Path Mode: Final Script Fallback.")
    return os.path.dirname(os.path.abspath(sys.argv[0]))


# logger.info(f'_get_win32_exe_path() : {_get_win32_exe_path()}')
#print(f'_get_win32_exe_path() : {_get_win32_exe_path()}')
#print(f'get_base_path() : {get_base_path()}')

def get_resource_file(rel_path, out_name=None,BASE_DIR=None):
    """
    从 PyInstaller 内置资源释放文件到 EXE 同目录

    rel_path:   打包资源的相对路径
    out_name:   释放目标文件名
    """
    if BASE_DIR is None:
        BASE_DIR = get_app_root()
        # log.info(f"BASE_DIR配置文件: {BASE_DIR}")

    if out_name is None:
        out_name = os.path.basename(rel_path)

    # BASE_DIR = os.path.dirname(
    #     sys.executable if getattr(sys, "frozen", False)
    #     else os.path.abspath(__file__)    # ✅ 修复点
    # )

    target_path = os.path.join(BASE_DIR, out_name)
    print(f"target_path配置文件: {target_path}")

    # 已存在 → 直接返回
    if os.path.exists(target_path):
        return target_path

    # 从 MEIPASS 复制
    base = getattr(sys, "_MEIPASS", ".") if getattr(sys, "frozen", False) else os.path.abspath(".")
    if "NUITKA_ONEFILE_DIRECTORY" in os.environ:
        base = os.environ["NUITKA_ONEFILE_DIRECTORY"]
        
    # 🚀 Nuitka/PyInstaller 多进程包内自愈：如果在子进程下环境变量丢失，导致 base 指向了外部目录而不是临时解压目录
    # （检测外部 exe 目录下既没有 JohnsonUtil/global.ini 也没有 global.ini），则利用 __file__ 物理定位包内根目录
    if not os.path.exists(os.path.join(base, "JohnsonUtil", "global.ini")) and not os.path.exists(os.path.join(base, "global.ini")):
        this_dir = os.path.dirname(os.path.abspath(__file__))
        if os.path.basename(this_dir) == "JohnsonUtil":
            pkg_base = os.path.dirname(this_dir)
        else:
            pkg_base = this_dir
        
        # 如果通过代码定位的根目录下确实有 global.ini 模板
        if os.path.exists(os.path.join(pkg_base, "JohnsonUtil", "global.ini")) or os.path.exists(os.path.join(pkg_base, "global.ini")):
            base = pkg_base
            os.environ["NUITKA_ONEFILE_DIRECTORY"] = pkg_base
            print(f"[自愈] 子进程检测到环境变量丢失，已通过物理代码路径锁定临时资源根并还原环境变量: {base}")
        
    src = os.path.join(base, rel_path)

    # 🚀 Nuitka 专属定制局部修复：如果 src 在包内找不到，进行常见位置探测
    if not os.path.exists(src):
        nuitka_candidates = [
            os.path.join(base, "JohnsonUtil", rel_path),
            os.path.join(base, "JSONData", rel_path),
            os.path.join(base, "JohnsonUtil", "wencai", rel_path),
            os.path.join(base, "datacsv", rel_path),
            os.path.join(base, "JohnsonUtil", os.path.basename(rel_path)),
            os.path.join(base, "JSONData", os.path.basename(rel_path))
        ]
        for cand in nuitka_candidates:
            if os.path.exists(cand) and os.path.getsize(cand) > 0:
                src = cand
                break

    if not os.path.exists(src):
        print(f"内置资源缺失: {src}")
        return None

    try:
        shutil.copy(src, target_path)
        print(f"释放配置文件: {target_path}")
        return target_path
    except Exception as e:
        print(f"释放资源失败: {e}")
        return None


# --------------------------------------
# STOCK_CODE_PATH 专用逻辑
# --------------------------------------
BASE_DIR = get_app_root()

def get_conf_path(fname):
    """
    获取并验证 stock_codes.conf

    逻辑：
      1. 优先使用 BASE_DIR/stock_codes.conf
      2. 不存在 → 从 JSONData/stock_codes.conf 释放
      3. 校验文件
    """
    # default_path = os.path.join(BASE_DIR, "stock_codes.conf")
    default_path = os.path.join(BASE_DIR, fname)

    # --- 1. 直接存在 ---
    if os.path.exists(default_path):
        if os.path.getsize(default_path) > 0:
            # print(f"使用本地配置: {default_path}")
            return default_path
        else:
            print("配置文件存在但为空，将尝试重新释放")

    # --- 2. 释放默认资源 ---
    rel_path = f"JSONData/{fname}" if fname == "stock_codes.conf" else f"JohnsonUtil/{fname}"
    cfg_file = get_resource_file(
        rel_path=rel_path,
        out_name=fname,
        BASE_DIR=BASE_DIR
    )

    # --- 3. 校验释放结果 ---
    if not cfg_file:
        print(f"获取 {fname} 失败（释放阶段）")
        return None

    if not os.path.exists(cfg_file):
        print(f"释放后文件仍不存在: {cfg_file}")
        return None

    if os.path.getsize(cfg_file) == 0:
        print(f"配置文件为空: {cfg_file}")
        return None

    print(f"使用内置释放配置: {cfg_file}")
    return cfg_file

class GlobalConfig:
    def __init__(self, cfg_file=None):
        if not cfg_file:
            cfg_file = os.path.join(os.path.dirname(__file__), "global.ini")

        self.cfg_file = cfg_file

        # 禁用 % 插值
        self.cfg = configparser.ConfigParser(interpolation=None)
        self.cfg.read(self.cfg_file, encoding="utf-8")

        self.init_value = self.cfg.getint("general", "initGlobalValue")

        self.clean_terminal = self._split(
            self.cfg.get("terminal", "clean_terminal", fallback="")
        )
        self.loglevel = self.cfg.get("general", "loglevel", fallback="INFO").upper()

        self.expressions = dict(self.cfg.items("expressions"))
        self.paths = dict(self.cfg.items("path"))

    def _split(self, s):
        return [x.strip() for x in s.split(",") if x.strip()]

    def get_expr(self, name):
        return self.expressions.get(name)

    def get_path(self, key):
        return self.paths.get(key)

    def __repr__(self):
        return f"<GlobalConfig {self.cfg_file}>"


conf_ini= get_conf_path('global.ini')
if not conf_ini:
    print("global.ini 加载失败，程序无法继续运行")

CFG = GlobalConfig(conf_ini)

# win10_ramdisk_triton = r'G:'
# win10_ramdisk_root = r'R:'
# mac_ramdisk_root = r'/Volumes/RamDisk' 

win10_ramdisk_triton = CFG.get_path("win10_ramdisk_triton")
win10_ramdisk_root = CFG.get_path("win10_ramdisk_root")
mac_ramdisk_root = CFG.get_path("mac_ramdisk_root")

path_sep = os.path.sep
ramdisk_rootList = [win10_ramdisk_triton,win10_ramdisk_root, mac_ramdisk_root]

def get_log_file(log_n='stock.log'):
    basedir = None
    for root in ramdisk_rootList:
        if not root:
            continue
        basedir = root.replace('/', path_sep).replace('\\', path_sep)
        if os.path.exists(basedir):
            break
    if basedir is not None and os.path.exists(basedir):
        path = basedir + os.path.sep
        # print basedir,path
    else:
        # path = os.path.split(os.path.abspath(sys.argv[0]))[0]
        # alist = path.split('stock')
        # if len(alist) > 0:
        #     path = alist[0]
        #     # os_sep=get_os_path_sep()
        #     path = path + 'stock' + os.path.sep
        # else:
        #     print("error")
        #     raise TypeError('log path error.')
        # path = get_base_path()
        path = get_app_root() + os.path.sep
    path = path + log_n
    return path

'''
传入名称
'''
#global log_path
#print get_run_path()
# log_path = get_run_path() + 'stock.log'
#print log_path
CRITICAL = 50
FATAL = CRITICAL
ERROR = 40
WARNING = 30
WARN = WARNING
INFO = 20
DEBUG = 10
NOTSET = 0

# 获取全局配置中的 loglevel，并映射为 logging 的级别常数
_LOG_LEVEL_MAP = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "WARN": 30,
    "ERROR": 40,
    "CRITICAL": 50,
    "FATAL": 50,
    "NOTSET": 0,
}

def _detect_cmd_log_level():
    import sys
    try:
        args = sys.argv
        for i in range(len(args) - 1):
            if args[i] in ("-log", "--log", "--loglevel", "-log-level"):
                val = args[i+1].upper()
                if val in ("DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL", "FATAL"):
                    return val
    except Exception:
        pass
    return None

_CMD_LOGLEVEL = _detect_cmd_log_level()
_CFG_LOGLEVEL = getattr(CFG, 'loglevel', 'INFO').upper()
_FINAL_LOGLEVEL_STR = _CMD_LOGLEVEL if _CMD_LOGLEVEL else _CFG_LOGLEVEL
DEFAULT_LOG_LEVEL = _LOG_LEVEL_MAP.get(_FINAL_LOGLEVEL_STR, 20)


# http://blog.sina.com.cn/s/blog_411fed0c0100wkvj.html


def testlog():
    #logging.basicConfig(filename="test.log",level=logging.DEBUG)
    logger = logging.getLogger(__name__)
    logger.setLevel(logging.DEBUG)

    # create file handler which logs even debug messages
    fh = logging.FileHandler('test.log', encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    # create console handler with a higher log level
    ch = logging.StreamHandler()
    ch.setLevel(logging.ERROR)
    # create formatter and add it to the handlers
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    fh.setFormatter(formatter)
    ch.setFormatter(formatter)
    # add the handlers to the logger
    logger.addHandler(fh)
    logger.addHandler(ch)

import logging
from logging.handlers import RotatingFileHandler, QueueHandler, QueueListener
import multiprocessing
import os
import atexit
from colorama import Fore, Back, Style, init as colorama_init

colorama_init(autoreset=True)

class ColorFormatter(logging.Formatter):
    """仅给控制台日志加颜色，不影响文件日志"""

    def format(self, record):
        msg = super().format(record)

        if record.levelno >= logging.CRITICAL:
            return Back.RED + Fore.WHITE + Style.BRIGHT + msg
        elif record.levelno >= logging.ERROR:
            # banner = "█" * 70
            banner = "-" * 70
            # return Fore.RED + Style.BRIGHT + f"\n{banner}\n{msg}\n{banner}"
            # return Fore.RED + Style.BRIGHT + f"{banner}\n{msg}\n{banner}"
            return Fore.RED + Style.BRIGHT + f"{banner}\n{msg}"
        elif record.levelno >= logging.WARNING:
            return Fore.YELLOW + msg
        else:
            return msg

# ---------------- 全局变量 ----------------
_GLOBAL_LOGGER = None
_GLOBAL_QUEUE = None
_GLOBAL_LISTENER = None
_GLOBAL_LOG_NAME = None
_MAIN_PID = os.getpid()  # 父进程 PID，用于防止子进程重复启动 Listener

# ---------------- 辅助函数 ----------------
def stopLogger():
    """停止 QueueListener，在程序退出时调用"""
    global _GLOBAL_LISTENER
    if _GLOBAL_LISTENER:
        try:
            # ⭐ [FIX] 优雅停止，忽略退出时的 BrokenPipe/EOFError
            _GLOBAL_LISTENER.stop()
        except Exception:
            pass
        _GLOBAL_LISTENER = None


class RobustQueueListener(QueueListener):
    """
    ⭐ [FIX] 增强型 QueueListener
    在 Windows 多进程环境下，当主进程或 Pipe 关闭时，默认的 _monitor 会抛出 BrokenPipeError 或 EOFError。
    该类捕获并屏蔽这些异常，确保退出时不报红。
    """
    def _monitor(self):
        try:
            super()._monitor()
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass

import queue

class DropQueueHandler(QueueHandler):
    """
    丢弃式日志处理器 (P0-4)
    当 Queue 满载时，直接丢弃新日志，防止阻塞业务线程。

    [FIX] 原实现静默丢弃且无任何计数，导致生产上突发日志（如某标的 1 秒内 50 条
    DEBUG）在文件里凭空消失、无法判断是「没发生」还是「被丢了」。
    现在累计丢弃数，并每 30 秒尝试补一条带时间戳的告警记录。
    """

    _drop_count = 0
    _last_report = 0.0
    _report_interval = 30.0

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
            return
        except queue.Full:
            pass

        cls = type(self)
        cls._drop_count += 1
        import time as _time
        now = _time.monotonic()
        if now - cls._last_report < cls._report_interval:
            return
        dropped = cls._drop_count
        try:
            notice = logging.LogRecord(
                name='log.drop', level=logging.WARNING, pathname=__file__, lineno=0,
                msg='[log drop] queue full, %d records dropped before enqueue '
                    '(raise queue size or lower log level)', args=(dropped,), exc_info=None,
            )
            self.queue.put_nowait(notice)
            cls._last_report = now
            cls._drop_count = 0
        except queue.Full:
            # 队列仍满，保留计数，下一条记录时再试
            pass


def _ensure_listener_started(log_f, show_detail=True):
    global _GLOBAL_QUEUE, _GLOBAL_LISTENER

    # ⭐ [STABILITY] 在 Windows 混合 GUI 环境下，multiprocessing.Queue 的 feeder 线程会引发 GIL 崩溃。
    # 我们改为每个进程使用各自独立的 queue.Queue（线程安全且无后台 feeder 线程）。
    if _GLOBAL_QUEUE is None:
        # ⭐ [PERF] 限制队列长度，配合 DropQueueHandler 实现丢弃策略，防止 IO 阻塞业务
        # [FIX] 2000 → 20000：单条 record 很小，2 万条仅占几 MB，
        # 但原容量在行情快照/批量扫描的突发下极易打满并静默丢日志。
        _GLOBAL_QUEUE = queue.Queue(20000)


        # ================= Console handler（彩色） =================
        ch = logging.StreamHandler()

        fmt = (
            "[%(asctime)s] %(levelname)s:%(filename)s(%(funcName)s:%(lineno)s): %(message)s"
            if show_detail else
            "(%(funcName)s:%(lineno)s): %(message)s"
        )

        ch_formatter = ColorFormatter(fmt, datefmt="%m-%d %H:%M:%S")
        ch.setFormatter(ch_formatter)

        # ================= File handler（无颜色） =================
        import shutil
        os.makedirs(os.path.dirname(os.path.abspath(log_f)), exist_ok=True)

        from JohnsonUtil.buffered_log import BufferedRamLogHandler
        fh = BufferedRamLogHandler(
            log_f,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True
        )

        def win_safe_rotator(src, dst):
            shutil.copyfile(src, dst)
            with open(src, "w", encoding="utf-8"):
                pass

        fh.rotator = win_safe_rotator

        def underscore_namer(name):
            if name.endswith(".log"):
                return name
            base, idx = name.rsplit(".log.", 1)
            return f"{base}_{idx}.log"

        fh.namer = underscore_namer

        fh_formatter = logging.Formatter(
            "[%(asctime)s] %(levelname)s:%(filename)s(%(funcName)s:%(lineno)s): %(message)s"
            if show_detail else
            "(%(funcName)s:%(lineno)s): %(message)s",
            datefmt="%m-%d %H:%M:%S"
        )
        fh.setFormatter(fh_formatter)

        # ================= 启动监听器 =================
        _GLOBAL_LISTENER = RobustQueueListener(_GLOBAL_QUEUE, ch, fh)
        _GLOBAL_LISTENER.start()

        atexit.register(stopLogger)


# def _ensure_listener_started_nocolor(log_f, show_detail=True):
#     global _GLOBAL_QUEUE, _GLOBAL_LISTENER

#     if _GLOBAL_QUEUE is None and os.getpid() == _MAIN_PID:
#         _GLOBAL_QUEUE = multiprocessing.Queue(-1)

#         # Console handler
#         ch = logging.StreamHandler()
#         ch_formatter = logging.Formatter(
#             "[%(asctime)s] %(levelname)s:%(filename)s(%(funcName)s:%(lineno)s): %(message)s"
#             if show_detail else
#             "(%(funcName)s:%(lineno)s): %(message)s",
#             datefmt="%m-%d %H:%M:%S"
#         )
#         ch.setFormatter(ch_formatter)

#         # File handler
#         import shutil
#         os.makedirs(os.path.dirname(os.path.abspath(log_f)), exist_ok=True)
#         fh = RotatingFileHandler(
#             log_f,
#             maxBytes=5*1024*1024,
#             backupCount=3,
#             encoding="utf-8",
#             delay=True      # ✅ 必需
#         )

#         def win_safe_rotator(src, dst):
#             shutil.copyfile(src, dst)
#             with open(src, "w", encoding="utf-8"):
#                 pass

#         fh.rotator = win_safe_rotator

#         # ---------- Custom namer: instock_tk_1.log ----------
#         def underscore_namer(name):
#             """
#             logging 默认给的是:
#               instock_tk.log.1
#             这里改成:
#               instock_tk_1.log
#             """
#             if name.endswith(".log"):
#                 return name

#             base, idx = name.rsplit(".log.", 1)
#             return f"{base}_{idx}.log"

#         fh.namer = underscore_namer
        
#         fh_formatter = logging.Formatter(
#             "[%(asctime)s] %(levelname)s:%(filename)s(%(funcName)s:%(lineno)s): %(message)s"
#             if show_detail else
#             "(%(funcName)s:%(lineno)s): %(message)s",
#             datefmt="%m-%d %H:%M:%S"
#         )
#         fh.setFormatter(fh_formatter)

#         _GLOBAL_LISTENER = RobustQueueListener(_GLOBAL_QUEUE, ch, fh)
#         _GLOBAL_LISTENER.start()

#         atexit.register(stopLogger)

# _GLOBAL_LOGGER_PRINTED = False  # 全局标志
# 全局保存上一次 log_f
_GLOBAL_LAST_LOG_F = None

def _role_log_path(logpath):
    """按进程角色分流日志文件名，并将所有非显式自定义绝对路径统一锚定至 get_app_root()。"""
    raw = str(logpath or 'instock_tk.log').strip() or 'instock_tk.log'
    is_abs = os.path.isabs(raw)
    base_name = os.path.basename(raw)
    role_override = os.environ.get('ATS_ROLE_LOG', '').strip()

    if base_name in ('instock_tk.log', 'appTk.log') and (not is_abs or os.path.normcase(os.path.dirname(os.path.abspath(raw))) == os.path.normcase(os.path.abspath(get_app_root()))):
        entry = os.path.splitext(os.path.basename(sys.argv[0] if sys.argv else ''))[0].lower()
        args = sys.argv[1:]
        if role_override:
            filename = os.path.basename(role_override)
        elif '--snapshot-worker' in args or '--worker' in args or 'snapshot_codec' in entry:
            filename = 'instock_ats_snapshot.log'
        elif (entry == 'run_ipo_detector' or 'ipo_subnew_detector' in entry
              or os.environ.get('ATS_IPO_SUBPROCESS') == '1'
              or any(arg in ('--ipo-detector', '--subnew-detector', '--ipo', '--subnew') for arg in args)):
            filename = 'instock_ipo.log'
        elif (entry == 'run_sbc' or 'sbc_launcher' in entry
              or os.environ.get('ATS_SBC_SUBPROCESS') == '1'
              or any(arg in ('--sbc', '--sbc-hold', '--hold-sbc', '--hold') for arg in args)):
            filename = 'instock_sbc.log'
        elif (entry == 'run_ats' or entry == 'ats' or entry.startswith('ats_terminal')
              or os.environ.get('ATS_ROLE', '').lower() == 'ats'):
            filename = 'instock_ats.log'
        else:
            filename = 'instock_tk.log'
        return os.path.join(get_app_root(), filename)

    if is_abs:
        return raw
    return os.path.join(get_app_root(), raw)


def getLogger(name=None, logpath='instock_tk.log', show_detail=True, level=None):
    """
    获取全局 logger，支持多进程/多线程
    """
    global _GLOBAL_LOGGER, _GLOBAL_LOG_NAME, _GLOBAL_LAST_LOG_F

    # 已初始化，直接返回
    if _GLOBAL_LOGGER is not None:
        cmd_level_str = _detect_cmd_log_level()
        if cmd_level_str:
            _GLOBAL_LOGGER.setLevel(_LOG_LEVEL_MAP.get(cmd_level_str, 20))
        return _GLOBAL_LOGGER

    cmd_level_str = _detect_cmd_log_level()
    if cmd_level_str:
        level = _LOG_LEVEL_MAP.get(cmd_level_str, 20)
    elif level is None:
        level = DEFAULT_LOG_LEVEL

    # 设置全局 logger 名称
    if name:
        _GLOBAL_LOG_NAME = name
    elif not _GLOBAL_LOG_NAME:
        _GLOBAL_LOG_NAME = "instock_TK.log"

    # 确定 log 文件路径（统一通过 _role_log_path 锚定物理根目录，避免依赖 cwd 或直接落在 RamDisk 根目录触发 linkage_storage 拒写）
    log_f = _role_log_path(logpath or 'instock_tk.log')
    # log_f = get_log_file(logpath) if logpath else get_log_file(log_n=_GLOBAL_LOG_NAME)

    # print(f'log_f: {log_f}')
    # 只在 log_f 变化时打印
    # if _GLOBAL_LAST_LOG_F != log_f:
    #     print(f'log_f: {log_f}')
    #     _GLOBAL_LAST_LOG_F = log_f

    # 父进程初始化 QueueListener
    _ensure_listener_started(log_f, show_detail=show_detail)

    # 创建 logger
    logger = logging.getLogger(_GLOBAL_LOG_NAME)
    logger.setLevel(level)
    logger.propagate = False

    # # 添加 QueueHandler
    # logger.handlers = [h for h in logger.handlers if not isinstance(h, QueueHandler)]
    # logger.addHandler(QueueHandler(_GLOBAL_QUEUE))

    try:
        logger.handlers = [h for h in logger.handlers if not isinstance(h, (QueueHandler, DropQueueHandler))]
        logger.addHandler(DropQueueHandler(_GLOBAL_QUEUE))

    except Exception as e:
        print(f"Failed to add QueueHandler: {e}")

    # 保存单例
    _GLOBAL_LOGGER = logger
    return logger


# ---------------- 全局单例 ----------------
log = getLogger()

def set_log_file(console, level_s='DEBUG'):
    console = logging.StreamHandler()
    console.setLevel(eval('logging.%s' % level_s))
    formatter = logging.Formatter('%(name)-12s: %(levelname)-8s %(message)s')
    console.setFormatter(formatter)
    logging.getLogger('').addHandler(console)


if __name__ == '__main__':
    getLogger("www").debug("www")
    # log=JohnsonLoger("www").setLevel(DEBUG)
#   pass

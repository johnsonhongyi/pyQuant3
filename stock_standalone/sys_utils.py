# -*- coding:utf-8 -*-
import os
import sys
import json
import time
import configparser
import threading
from typing import Optional, Any, Dict, List
from JohnsonUtil import LoggerFactory
from JohnsonUtil import commonTips as cct

# 获取或创建日志记录器
logger = LoggerFactory.getLogger("instock_TK.Sys")

def setup_qt_clean_environment():
    """
    配置干净稳定的 Qt 运行环境 (Windows HighDPI + DirectWrite 位图字体静默过滤)
    1. 启用 HighDPI 缩放自适应与 PassThrough 四舍五入策略；
    2. 静默过滤 Windows DirectWrite 枚举老旧位图字体 (.fon, 如 Fixedsys, Terminal, Modern, MS Sans Serif) 时产生的非致命警告与乱码；
    3. 屏蔽底层字体回退探测的无用 debug/warning 日志。
    """
    os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"
    os.environ["QT_ENABLE_HIGHDPI_SCALING"] = "1"
    os.environ["QT_SCALE_FACTOR_ROUNDING_POLICY"] = "PassThrough"
    # 彻底封死 a_trade_calendar 启动时静默联网拉取导致的 10~16 秒主线程卡顿
    os.environ["A_TRADE_CALENDAR_NO_UPDATE"] = "1"
    # 统一终端编码为 UTF-8 避免 GBK 下 Emoji 报 UnicodeEncodeError
    if "PYTHONIOENCODING" not in os.environ:
        os.environ["PYTHONIOENCODING"] = "utf-8"


    font_logging_rules = (
        "qt.qpa.fonts.warning=false;"
        "qt.qpa.fonts.debug=false;"
        "qt.text.font.warning=false;"
        "qt.text.font.debug=false;"
        "qt.qpa.fonts=false"
    )
    existing_rules = os.environ.get("QT_LOGGING_RULES", "")
    if font_logging_rules not in existing_rules:
        os.environ["QT_LOGGING_RULES"] = (existing_rules + ";" + font_logging_rules).strip(";")

    try:
        from PyQt6.QtCore import qInstallMessageHandler, QtMsgType
        def _qt_clean_message_handler(mode, context, message):
            if any(k in message for k in ("DirectWrite", "CreateFontFaceFromHDC", "QFontDef", "Fixedsys", "Terminal")):
                return
            tag = "[Qt Warning]" if mode == QtMsgType.QtWarningMsg else (
                "[Qt Critical]" if mode == QtMsgType.QtCriticalMsg else (
                    "[Qt Fatal]" if mode == QtMsgType.QtFatalMsg else None
                )
            )
            if not tag:
                return
            line = f"{tag} {message}\n"
            if mode in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
                try:
                    crash_log_path = os.path.join(get_app_root(), "crash.log")
                    with open(crash_log_path, "a", encoding="utf-8", errors="replace") as f:
                        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}")
                except Exception:
                    pass
            if sys.stderr and hasattr(sys.stderr, "write"):
                try:
                    sys.stderr.write(line)
                except Exception:
                    pass

        qInstallMessageHandler(_qt_clean_message_handler)
    except Exception:
        pass

# 模块导入时自动配置一次
setup_qt_clean_environment()


def assert_main_thread(tag=""):
    """
    检查当前是否在主线程执行。如果不在，抛出 RuntimeError。
    用于定位可能导致 GUI 崩溃的后台线程 UI 操作。
    """
    if threading.current_thread() is not threading.main_thread():
        msg = f"[FATAL] {tag} called outside main thread: {threading.current_thread().name}"
        logger.error(msg)
        # 在开发模式下建议抛出异常以立即定位问题
        # 如果是生产环境，可以只打日志不抛异常
        raise RuntimeError(msg)

def is_packaged_env() -> bool:
    """判断当前运行环境是否为打包后的可执行程序 (PyInstaller / Nuitka)"""
    if getattr(sys, "frozen", False):
        return True
    if "NUITKA_ONEFILE_DIRECTORY" in os.environ or "NUITKA_ONEFILE_BINARY" in os.environ or "_MEIPASS" in os.environ:
        return True
    if hasattr(sys, "nuitka_version"):
        return True
    if "__compiled__" in globals():
        return True
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and (hasattr(main_mod, "__compiled__") or "__compiled__" in getattr(main_mod, "__dict__", {})):
        return True
    exe_name = os.path.basename(sys.executable or "").lower()
    if exe_name.endswith(".exe") and not (exe_name.startswith("python") or "pytest" in exe_name):
        return True
    return False


def safe_resolve_path(path: Any) -> Any:
    """安全解析路径，避免在 Windows 内存盘 (RamDisk) 或虚拟驱动器上因 GetFinalPathNameByHandle
    不支持而抛出 OSError: [WinError 1] 函数不正确。
    """
    from pathlib import Path
    p = Path(path) if not isinstance(path, Path) else path
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def get_app_root() -> str:
    """Nuitka / PyInstaller / dev 统一兼容的物理可执行程序所在绝对根目录 (直接返回 str 格式)"""
    # 优先从环境变量获取，确保子进程完美继承父进程定位的物理路径
    env_root = os.environ.get("INSTOCK_APP_ROOT")
    if env_root and os.path.exists(env_root):
        return env_root

    import sys
    
    # 0. Nuitka Onefile 模式官方权威环境变量：NUITKA_ONEFILE_BINARY
    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY")
    if onefile_bin and os.path.exists(onefile_bin):
        calculated_root = os.path.dirname(os.path.abspath(onefile_bin))
        os.environ["INSTOCK_APP_ROOT"] = calculated_root
        return calculated_root
    
    def _is_inside_temp_dir(path: str) -> bool:
        if not path:
            return False
        # 统一规范化为小写和标准斜杠
        path_norm = os.path.normpath(os.path.normcase(os.path.abspath(path)))
        
        # 1. 检查环境变量指向的所有可能临时目录，包含 realpath 解析以应对 C: 与 G: (RAMDISK) 映射
        for env_name in ("NUITKA_ONEFILE_DIRECTORY", "TEMP", "TMP", "SystemRoot"):
            env_val = os.environ.get(env_name)
            if env_val:
                try:
                    env_norm = os.path.normpath(os.path.normcase(os.path.abspath(env_val)))
                    if env_norm in path_norm:
                        return True
                except:
                    pass
                try:
                    env_real = os.path.normpath(os.path.normcase(os.path.realpath(env_val)))
                    if env_real in path_norm:
                        return True
                except:
                    pass
                    
        # 2. 物理规则模糊判定 (instock_nuitka, ats_nuitka, multiperiodtester_nuitka, onefile_, _meipass, \temp\)
        for pattern in (
            "instock_nuitka", "ats_nuitka", "multiperiodtester_nuitka",
            "onefile_", "_meipass", "\\temp\\", "/temp/",
        ):
            if pattern in path_norm:
                return True
                
        return False

    is_nuitka = "__compiled__" in globals() or "NUITKA_ONEFILE_DIRECTORY" in os.environ or "NUITKA_ONEFILE_BINARY" in os.environ
    calculated_root = None
    
    # 1. Nuitka Onefile 模式下，从 sys.argv[0] 获取真实物理 launcher 路径，排除解释器与临时目录
    if is_nuitka:
        if sys.argv and sys.argv[0]:
            argv0_abspath = os.path.abspath(sys.argv[0])
            if os.path.basename(argv0_abspath).lower() not in ('python.exe', 'pythonw.exe', 'python', 'pythonw'):
                if not _is_inside_temp_dir(argv0_abspath):
                    calculated_root = os.path.dirname(argv0_abspath)

    # 2. PyInstaller 或 Nuitka Standalone 模式，使用 sys.executable 的父目录，排除临时目录
    if not calculated_root:
        if getattr(sys, "frozen", False) or is_nuitka:
            exe_abspath = os.path.abspath(sys.executable)
            if not _is_inside_temp_dir(exe_abspath):
                calculated_root = os.path.dirname(exe_abspath)

    # 3. 源码开发环境 fallback
    if not calculated_root:
        try:
            path = os.path.dirname(os.path.abspath(__file__))
            if os.path.basename(path) == 'JohnsonUtil':
                path = os.path.dirname(path)
            # 如果 fallback 获取的 __file__ 路径依然被判定为临时目录，则绝不能采用它，改用 os.getcwd() 或 sys.path
            if _is_inside_temp_dir(path):
                # 尝试寻找非 temp_dir 的 sys.path 路径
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

    # 物理锁定并写入环境变量，保障多进程完美一致
    os.environ["INSTOCK_APP_ROOT"] = calculated_root
    return calculated_root


def get_app_root_two() -> str:
    """返回 EXE 或脚本所在目录（不依赖 CWD）"""
    return get_app_root()

def get_base_path() -> str:
    """获取包内静态只读资源解压目录 (PACKAGE_DIR)，用于读取内置资源。
    In Onefile mode, it is the Nuitka/PyInstaller temp directory; in source/dev mode, it fallback to the app root directory.
    """
    if hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS

    is_nuitka = "__compiled__" in globals() or hasattr(sys, "nuitka_version")
    app_root = get_app_root()
    app_root_norm = os.path.normpath(os.path.abspath(app_root)).lower()

    # 🚀 Nuitka 4.x Onefile 模式下 NUITKA_ONEFILE_DIRECTORY 指向外层 EXE 所在目录而非解压临时目录，
    # 必须优先通过当前模块 __file__ 锁定真实的临时解压根目录（如 %TEMP%\ATS_Nuitka）。
    if is_nuitka:
        try:
            this_dir = os.path.dirname(os.path.abspath(__file__))
            if os.path.basename(this_dir) in ("JohnsonUtil", "JSONData"):
                this_dir = os.path.dirname(this_dir)
            if os.path.exists(this_dir) and os.path.normpath(os.path.abspath(this_dir)).lower() != app_root_norm:
                return this_dir
        except Exception as e:
            logger.error(f"[get_base_path] Nuitka 通过 __file__ 还原解压目录失败: {e}")

    if "NUITKA_ONEFILE_DIRECTORY" in os.environ:
        val = os.environ["NUITKA_ONEFILE_DIRECTORY"]
        val_norm = os.path.normpath(os.path.abspath(val)).lower()
        onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY", "")
        bin_dir_norm = os.path.normpath(os.path.abspath(os.path.dirname(onefile_bin))).lower() if onefile_bin else ""
        if val_norm != app_root_norm and val_norm != bin_dir_norm and os.path.exists(val):
            return val

    return app_root

# "window_layout_config.json": {
#     "src": "webTools/window_manager/window_layout_config.json",
#     "dst": "window_layout_config.json"
# },
    
RESOURCE_MAP = {
    "system_linkage.key": {
        "src": "system_linkage.key",
        "dst": "system_linkage.key"
    },
    "MonitorTK.ico": {
        "src": "MonitorTK.ico",
        "dst": "MonitorTK.ico"
    },

    "window_config.json": {
        "src": "window_config.json",
        "dst": "window_config.json"
    },
    "favorite_stocks.json": {
        "src": "favorite_stocks.json",
        "dst": "favorite_stocks.json"
    },
    "scale2_window_config.json": {
        "src": "scale2_window_config.json",
        "dst": "scale2_window_config.json"
    },
    "monitor_category_list.json": {
        "src": "monitor_category_list.json",
        "dst": "monitor_category_list.json"
    },
    "visualizer_layout.json": {
        "src": "visualizer_layout.json",
        "dst": "visualizer_layout.json"
    },
    "global.ini": {
        "src": "JohnsonUtil/global.ini",
        "dst": "global.ini"
    },
    "stock_codes.conf": {
        "src": "JSONData/stock_codes.conf",
        "dst": "stock_codes.conf"
    },
    "voice_alert_config.json": {
        "src": "voice_alert_config.json",
        "dst": "voice_alert_config.json"
    },
    "macro_trends.json": {
        "src": "macro_trends.json",
        "dst": "macro_trends.json"
    },
    "intraday_pattern_config.json": {
        "src": "intraday_pattern_config.json",
        "dst": "intraday_pattern_config.json"
    },
    "strategy_config.json": {
        "src": "strategy_config.json",
        "dst": "strategy_config.json"
    },
    "display_cols.json": {
        "src": "display_cols.json",
        "dst": "display_cols.json"
    },
    "search_history.json": {
        "src": "search_history.json",
        "dst": "datacsv/search_history.json"
    },
    "minute_kline_viewer_history.json": {
        "src": "minute_kline_viewer_history.json",
        "dst": "datacsv/minute_kline_viewer_history.json"
    },
    "count.ini": {
        "src": "JSONData/count.ini",
        "dst": "count.ini"
    },
    "同花顺板块行业.xlsx": {
        "src": "JohnsonUtil/wencai/同花顺板块行业.xlsx",
        "dst": "同花顺板块行业.xlsx"
    },
    "multi_period_help.md": {
        "src": "config/multi_period_help.md",
        "dst": "config/multi_period_help.md"
    },
    "vwap_trading_rules.json": {
        "src": "config/vwap_trading_rules.json",
        "dst": "config/vwap_trading_rules.json"
    },
    "multi_period_strategies.json": {
        "src": "config/multi_period_strategies.json",
        "dst": "config/multi_period_strategies.json"
    },
    "next_day_watch_strategies.json": {
        "src": "config/next_day_watch_strategies.json",
        "dst": "config/next_day_watch_strategies.json"
    },
    "global_market_cache.json": {
        "src": "config/global_market_cache.json",
        "dst": "config/global_market_cache.json",
        "delay_release": True
    },
    "global_market_klines.json": {
        "src": "config/global_market_klines.json",
        "dst": "config/global_market_klines.json",
        "delay_release": True
    },
    "intraday_newstock_strategies.json": {
        "src": "config/intraday_newstock_strategies.json",
        "dst": "config/intraday_newstock_strategies.json"
    },
    "indicator_help_custom.json": {
        "src": "config/indicator_help_custom.json",
        "dst": "config/indicator_help_custom.json"
    },
    # -- 核心策略与规则配置 --
    "strategy_rules.json": {
        "src": "config/strategy_rules.json",
        "dst": "config/strategy_rules.json"
    },
    "subnew_real_market_deployment.json": {
        "src": "config/subnew_real_market_deployment.json",
        "dst": "config/subnew_real_market_deployment.json"
    },
    "new_stock_columns.json": {
        "src": "config/new_stock_columns.json",
        "dst": "config/new_stock_columns.json"
    },
    "next_day_watch_columns.json": {
        "src": "config/next_day_watch_columns.json",
        "dst": "config/next_day_watch_columns.json"
    },
    # -- IPO 检测配置 --
    "ipo_detector_columns.json": {
        "src": "config/ipo_detector_columns.json",
        "dst": "config/ipo_detector_columns.json"
    },
    "ipo_detector_layout.json": {
        "src": "config/ipo_detector_layout.json",
        "dst": "config/ipo_detector_layout.json"
    },
    "ipo_detector_ipc.json": {
        "src": "config/ipo_detector_ipc.json",
        "dst": "config/ipo_detector_ipc.json"
    },
    # -- ATS 情绪感知 & LLM 配置（R9，打包自恢复必须）--
    # llm_config.yaml: LLM 后端选择/熔断参数，enabled 默认 false (Fail-Closed)
    "llm_config.yaml": {
        "src": "config/llm_config.yaml",
        "dst": "config/llm_config.yaml"
    },
    # ipo_sentiment.yaml: 41 项数据契约/Gate 阈值/LRRM 参数，缺失则 IPO 模块 Fail-Closed
    "ipo_sentiment.yaml": {
        "src": "config/ipo_sentiment.yaml",
        "dst": "config/ipo_sentiment.yaml"
    },
    # -- 桌面 AI 桥只读证据层限额配置（打包自恢复必须，释放到程序根目录持久化）--
    "chat_evidence.ini": {
        "src": "stock-strategy/chat_evidence.ini",
        "dst": "chat_evidence.ini"
    },
}

def get_conf_path(fname, base_dir=None, is_user_save=False, **kwargs):
    """获取并验证配置文件路径，如果物理磁盘不存在，自动创建层级目录并从内置资源包中智能解压自愈"""
    get_base_path() # 提前触发自愈以防 is_onefile 判定被绕过
    if base_dir is None:
        base_dir = get_app_root()
        
    key = os.path.basename(fname)
    
    # 1. 判定是否为 Onefile 物理独立打包模式
    is_onefile = False
    if "NUITKA_ONEFILE_DIRECTORY" in os.environ:
        # Nuitka Onefile 打包模式
        is_onefile = (os.environ["NUITKA_ONEFILE_DIRECTORY"] != base_dir)
    elif getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        # PyInstaller Onefile 打包模式
        if hasattr(sys, "_MEIPASS"):
            is_onefile = (sys._MEIPASS != base_dir)
            
    # 2. 查找映射字典与路径防嵌套预处理
    mapping = RESOURCE_MAP.get(key)
    if mapping:
        src_rel = mapping["src"]
        # Onefile 模式下平铺在根目录（dst）；Onedir 或开发环境下维持在默认子目录（src）
        if is_onefile:
            dst_rel = mapping["dst"]
        else:
            dst_rel = mapping["src"]
    else:
        src_rel = fname
        dst_rel = fname

    # 💥 彻底防范并消除 `datacsv/datacsv` 等重复嵌套：
    # 如果传入的 `base_dir` 刚好是其对应的子目录（例如 base_dir 结尾是 `datacsv` ），
    # 且映射 dst 路径也以该子目录开头，说明发生了重复嵌套。
    # 我们应该自动将 `base_dir` 提升回退回根目录 `BASE_DIR`，并强制将 `dst_rel` 设为 `mapping["dst"]` 以保证能够正确拼出完整路径
    if mapping:
        for folder_name in ["datacsv", "wencai", "JSONData", "JohnsonUtil"]:
            dst_path_norm = mapping["dst"].replace("\\", "/")
            if dst_path_norm.startswith(f"{folder_name}/") and base_dir.replace("\\", "/").rstrip("/").endswith(folder_name):
                # 将 base_dir 回退到它的父目录
                base_dir = os.path.dirname(os.path.abspath(base_dir))
                # 既然 base_dir 已经提升，dst_rel 必须包含完整的相对路径以保证能够定位到子目录中
                dst_rel = mapping["dst"]
                break

    # 3. 🛡️ 优先探测物理根目录（dst）下的现有配置文件，避免在已有用户配置时通过备份文件（src）进行不必要的自愈/恢复或路径分流
    # 💥 这里必须使用已经经过防嵌套安全纠正后的 base_dir 重新计算 root_path，从源头上根除 Double Nesting
    if mapping:
        root_path = os.path.join(base_dir, mapping["dst"])
        if os.path.exists(root_path) and os.path.getsize(root_path) > 0:
            return root_path

    # 我们最终期待的物理磁盘目标路径
    default_path = os.path.join(base_dir, dst_rel)

    # 识别用户动态存盘文件
    user_data_keywords = ["window_config", "ui_state", "history", "monitor_category_list", "display_cols", "layout", "voice_alert", "macro_trends", "strategy"]
    is_user_save = any(k in fname.lower() for k in user_data_keywords)

    # --- 1. 直接存在且有效 -> 直接返回 ---
    if os.path.exists(default_path):
        if os.path.getsize(default_path) > 0:
            return default_path
        elif is_user_save:
            return default_path
        else:
            logger.warning(f"配置文件 {default_path} 存在但为空，尝试从资源包恢复...")

    # --- 2. 物理不存在，执行自愈释放 ---
    # 先确定内置解包临时根目录 (base)
    is_packaged = is_packaged_env()
    if is_packaged:
        # 打包模式下，由 get_base_path() 统一提供并负责环境变量丢失的逆向自愈
        base = get_base_path()
    else:
        # 源码开发环境下
        base = get_base_path()
        # 如果是 JohnsonUtil 子文件夹，往上退一级作为源码根
        if os.path.basename(base) == 'JohnsonUtil':
            base = os.path.dirname(base)

    # 拼接包内的源文件绝对路径
    src = os.path.join(base, src_rel)

    # 如果源文件在上述 base 目录下不存在，进行常见包内路径多重自愈探测
    if not os.path.exists(src):
        # 💥 多维自愈探测候选：兼容 Nuitka 在不同环境下可能发生平铺释放或路径斜杠错位的极端情况
        nuitka_candidates = [
            os.path.join(base, "JohnsonUtil", src_rel),
            os.path.join(base, "JSONData", src_rel),
            os.path.join(base, "JohnsonUtil", "wencai", src_rel),
            os.path.join(base, "datacsv", src_rel),
            os.path.join(base, os.path.basename(src_rel)),
            os.path.join(base, "JohnsonUtil", os.path.basename(src_rel)),
            os.path.join(base, "JSONData", os.path.basename(src_rel)),
            # 兼容 Windows/Unix 斜杠/反斜杠互换及平铺路径 (如 base\"JSONData\stock_codes.conf")
            os.path.join(base, src_rel.replace('/', '\\')),
            os.path.join(base, src_rel.replace('\\', '/')),
            os.path.join(base, os.path.dirname(src_rel).replace('/', '\\'), os.path.basename(src_rel)),
            os.path.join(base, os.path.dirname(src_rel).replace('\\', '/'), os.path.basename(src_rel))
        ]
        for cand in nuitka_candidates:
            if os.path.exists(cand) and os.path.getsize(cand) > 0:
                src = cand
                break

    # 如果包内确实有这个资源，执行流式复制与物理自愈释放！
    if os.path.exists(src) and os.path.getsize(src) > 0:
        try:
            # 💥 核心自愈：自动创建物理释放路径的父文件夹
            target_dir = os.path.dirname(default_path)
            if not os.path.exists(target_dir):
                os.makedirs(target_dir, exist_ok=True)
                
            # 执行物理复制
            import shutil
            shutil.copy(src, default_path)
            logger.warning(f"成功自愈释放配置文件并归位: {default_path}")
            return default_path
        except Exception as e:
            logger.exception(f"自愈释放配置文件失败: {e}")

    # 如果是非核心的、用户存盘类的 .json/.yaml 且包内确实没有内置模板，直接返回 default_path 由应用自发保存
    if is_user_save or fname.lower().endswith(".json") or fname.lower().endswith(".yaml"):
        try:
            target_dir = os.path.dirname(default_path)
            if not os.path.exists(target_dir):
                os.makedirs(target_dir, exist_ok=True)
        except:
            pass
        return default_path

    # 核心资源彻底丢失且无法解压，打印致命日志
    if "NUITKA_ONEFILE_DIRECTORY" in os.environ or hasattr(sys, "nuitka_version"):
        try:
            onefile_dir = os.environ.get("NUITKA_ONEFILE_DIRECTORY", "N/A")
            exists_base = os.path.exists(base)
            files_in_base = []
            if exists_base:
                files_in_base = os.listdir(base)[:30]
            logger.error(f"[Nuitka-Diag] base_dir={base} (exists={exists_base}), NUITKA_ONEFILE_DIRECTORY={onefile_dir}")
            logger.error(f"[Nuitka-Diag] Files in base: {files_in_base}")
            logger.error(f"[Nuitka-Diag] Expected src={src}, default_path={default_path}")
        except Exception as ex:
            logger.error(f"[Nuitka-Diag] 诊断信息收集失败: {ex}")

    logger.error(f"⚠️ [Config] 核心资源 {fname} 丢失且无法从包内释放")
    return default_path

def load_display_config_ini(config_file, stock_data, code, name, close, boll, signal_icon, breakthrough, strength):
    """根据自定义 ini 文件生成显示行和颜色"""
    config = configparser.ConfigParser()
    config.read(config_file, encoding="utf-8")

    lines = []
    colors = []

    placeholders = {
        'code': code,
        'name': name,
        'close': close,
        'ratio': stock_data.get('ratio', 'N/A'),
        'volume': stock_data.get('volume', 'N/A'),
        'red': stock_data.get('red', 'N/A'),
        'boll': boll,
        'signal_icon': signal_icon,
        'upper': stock_data.get('upper', 'N/A'),
        'lower': stock_data.get('lower', 'N/A'),
        'breakthrough': breakthrough,
        'strength': strength
    }

    if 'lines' in config:
        for key in sorted(config['lines'], key=lambda x: int(x.replace('line','')) if x.replace('line','').isdigit() else 0):
            line_template = config['lines'][key]
            try:
                line_text = line_template.format(**placeholders)
            except KeyError as e:
                line_text = line_template # 容错
                logger.warning(f"Format key missing: {e}")
            
            color_value = config['colors'].get(key, 'black') if 'colors' in config else 'black'
            lines.append(line_text)
            colors.append(color_value)

    return lines, colors

def load_display_config(config_file, default_cols):
    """加载显示列配置 JSON"""
    if os.path.exists(config_file):
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return {"current": default_cols, "sets": []}

def save_display_config(config_file, config):
    """保存显示列配置 JSON"""
    try:
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"保存配置失败: {e}")

HISTORICAL_DELISTED_STOCKS = {
    "600001": "邯郸钢铁",     # 已退市 (2010年吸收合并)
    "600002": "齐鲁石化",     # 已退市 (2006年私有化)
    "600003": "ST东北高",     # 已退市历史代码
    "600005": "武钢股份",     # 已退市 (2017年宝钢合并)
    "600013": "华能国电",     # 已退市历史死码
    "600024": "华能国际旧",   # 已退市历史旧代码 (现华能国际为 600011)
    "600087": "退市长油",     # 已退市
    "000003": "PT金田A",      # 已退市
    "000005": "ST星源",       # 已退市
    "000018": "神州长城",     # 已退市
    "300297": "退市蓝盾",     # 已退市 (*ST蓝盾)
    "000022": "深赤湾A",      # 已退市 (招商港口合并)
}

KNOWN_DELISTED_CODES = set(HISTORICAL_DELISTED_STOCKS.keys())

def is_delisted_stock(code: str) -> bool:
    """判定股票代码是否为已知的历史退市死码或僵尸代码"""
    if not code:
        return False
    import re
    c_clean = str(code).strip()
    m = re.search(r'(\d{6})', c_clean)
    if m:
        c_clean = m.group(1)
    else:
        c_clean = c_clean.zfill(6)
    return c_clean in KNOWN_DELISTED_CODES

def sanitize_delisted_stocks_from_list(codes):
    """从输入的代码列表或集合中剔除已知退市死码"""
    if not codes:
        return codes
    if isinstance(codes, set):
        return {c for c in codes if c and not is_delisted_stock(c)}
    elif isinstance(codes, list):
        return [c for c in codes if c and not is_delisted_stock(c)]
    return codes

def repair_system_configurations_and_delisted_stocks():
    """
    全系统通用数据与配置文件自动化抢占式检测与自愈修复引擎 (Self-Healing Engine)。
    无论在开发环境还是打包编译环境 (EXE / Nuitka / PyInstaller) 下运行，
    冷启动时自动校验并剥离磁盘上各类配置文件 (favorite_stocks.json, stock_name_cache.json, voice_alert_config.json 等)
    中的退市死码、僵尸代码以及乱码字符，实现 100% 打包自修复。
    """
    logger.info("🛡️ [Self-Healing Engine] 正在启动全系统配置文件与退市脏数据抢占式自动检测与自愈修复...")
    app_root = get_app_root()
    repaired_count = 0

    # 1. 自愈清洗 `favorite_stocks.json` 重点关注列表
    try:
        from global_favorites import FAVORITE_STOCKS_FILE, _favorite_storage_error
        fav_path = FAVORITE_STOCKS_FILE if not _favorite_storage_error else None
        if fav_path and os.path.exists(fav_path) and os.path.getsize(fav_path) > 0:
            from global_favorites import _favorites_file_lock
            import threading
            import time
            with _favorites_file_lock(fav_path):
                with open(fav_path, "r", encoding="utf-8") as f:
                    fav_data = json.load(f)

                need_save = False
                removed_codes = set()
                ui_state = fav_data.get("sector_bidding_panel_persistence_ui_state", fav_data)

                # 清洗 顶层 与 ui_state 内的 favorite_stocks 列表
                for target_dict in [fav_data, ui_state]:
                    stocks_list = target_dict.get("favorite_stocks", [])
                    if stocks_list:
                        clean_stocks = []
                        for code in stocks_list:
                            if not code:
                                continue
                            if is_delisted_stock(str(code)):
                                raw_code = str(code).strip()
                                if raw_code.isdigit() and 1 <= len(raw_code) <= 6:
                                    removed_codes.add(raw_code.zfill(6))
                                continue
                            clean_stocks.append(code)
                        if len(clean_stocks) != len(stocks_list):
                            removed_labels = set(stocks_list) - set(clean_stocks)
                            logger.warning(f"🧹 [Self-Healing] 从 {os.path.basename(fav_path)} 中剔除已退市死码: {removed_labels}")
                            target_dict["favorite_stocks"] = clean_stocks
                            need_save = True

                    dates_dict = target_dict.get("favorite_stocks_dates", {})
                    if dates_dict:
                        for code in dates_dict:
                            raw_code = str(code).strip()
                            if raw_code.isdigit() and 1 <= len(raw_code) <= 6 and is_delisted_stock(raw_code):
                                removed_codes.add(raw_code.zfill(6))
                        clean_dates = {k: v for k, v in dates_dict.items() if k and not is_delisted_stock(str(k))}
                        if len(clean_dates) != len(dates_dict):
                            target_dict["favorite_stocks_dates"] = clean_dates
                            need_save = True

                if need_save:
                    if removed_codes:
                        linkage = fav_data.get("system_linkage")
                        if not isinstance(linkage, dict):
                            linkage = {}
                        sources = linkage.get("favorite_sources")
                        if not isinstance(sources, dict):
                            sources = {}
                        tombstones = linkage.get("favorite_tombstones")
                        if not isinstance(tombstones, dict):
                            tombstones = {}
                        source_tombstones = linkage.get("favorite_source_tombstones")
                        if not isinstance(source_tombstones, dict):
                            source_tombstones = {}
                        operations = linkage.get("applied_operations")
                        if not isinstance(operations, dict):
                            operations = {}
                        try:
                            revision = max(0, int(linkage.get("favorites_revision", 0) or 0)) + 1
                        except (TypeError, ValueError):
                            revision = 1
                        recorded_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        for code in removed_codes:
                            sources.pop(code, None)
                            source_tombstones.pop(code, None)
                            operation_id = f"self-heal-delisted-{code}-{time.time_ns()}"
                            tombstones[code] = {
                                "operation_id": operation_id,
                                "local_revision": revision,
                                "recorded_at": recorded_at,
                            }
                            operations[operation_id] = {
                                "code": code,
                                "source": "manual",
                                "action": "remove_all",
                                "status": "removed",
                                "recorded_at": recorded_at,
                            }
                        linkage.update({
                            "favorites_revision": revision,
                            "favorite_sources": sources,
                            "favorite_tombstones": tombstones,
                            "favorite_source_tombstones": source_tombstones,
                            "applied_operations": operations,
                        })
                        fav_data["system_linkage"] = linkage
                    elif need_save:
                        linkage = fav_data.get("system_linkage")
                        if not isinstance(linkage, dict):
                            linkage = {}
                        try:
                            linkage["favorites_revision"] = max(
                                0, int(linkage.get("favorites_revision", 0) or 0)) + 1
                        except (TypeError, ValueError):
                            linkage["favorites_revision"] = 1
                        fav_data["system_linkage"] = linkage
                    tmp_fav = f"{fav_path}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
                    try:
                        with open(tmp_fav, "x", encoding="utf-8") as f_out:
                            json.dump(fav_data, f_out, ensure_ascii=False, indent=2)
                            f_out.flush()
                            os.fsync(f_out.fileno())
                        os.replace(tmp_fav, fav_path)
                    finally:
                        if os.path.exists(tmp_fav):
                            os.remove(tmp_fav)
                    logger.info(f"✅ [Self-Healing] 成功自愈修复并重写物理文件: {fav_path}")
                    repaired_count += 1
    except Exception as e:
        logger.error(f"❌ [Self-Healing] 修复 favorite_stocks.json 发生异常: {e}")

    # 2. 自愈清洗 `stock_name_cache.json` 名称缓存
    try:
        cache_path = os.path.join(app_root, "datacsv", "stock_name_cache.json")
        from ats.bounded_evaluation_store import evaluation_store
        name_data = evaluation_store.read(cache_path, {})
        if name_data:

            if isinstance(name_data, dict):
                need_save_cache = False
                clean_name_data = {}
                for k, v in name_data.items():
                    k_str = str(k).strip().zfill(6)
                    v_str = str(v).strip()
                    # 剔除已知退市死码与格式/占位异常
                    if is_delisted_stock(k_str):
                        need_save_cache = True
                        continue
                    # 剥离 GBK 误当 UTF-8 造成的乱码字符
                    if any(ord(c) in range(0xC0, 0x100) or ord(c) in range(0x80, 0xA0) for c in v_str):
                        need_save_cache = True
                        continue
                    clean_name_data[k_str] = v_str

                if need_save_cache:
                    from ats.storage_archive import write_json_gzip
                    evaluation_store.put(cache_path, clean_name_data, write_json_gzip)
                    logger.info(f"✅ [Self-Healing] 成功自愈清洗 stock_name_cache.json 中的退市/乱码条目: {cache_path}")
                    repaired_count += 1
    except Exception as e:
        logger.error(f"❌ [Self-Healing] 修复 stock_name_cache.json 发生异常: {e}")

    # 3. 自愈清洗 `voice_alert_config.json` 预警项
    try:
        voice_path = get_conf_path("voice_alert_config.json") or os.path.join(app_root, "voice_alert_config.json")
        if os.path.exists(voice_path) and os.path.getsize(voice_path) > 0:
            with open(voice_path, "r", encoding="utf-8") as f:
                voice_data = json.load(f)

            if isinstance(voice_data, dict):
                clean_voice = {}
                need_save_voice = False
                for key, val in voice_data.items():
                    code = key.split('_')[0] if '_' in key else key
                    if isinstance(val, dict):
                        code = val.get('code', code)
                    if is_delisted_stock(str(code)):
                        need_save_voice = True
                        continue
                    clean_voice[key] = val

                if need_save_voice:
                    tmp_voice = f"{voice_path}.tmp.{os.getpid()}"
                    with open(tmp_voice, "w", encoding="utf-8") as f_out:
                        json.dump(clean_voice, f_out, ensure_ascii=False, indent=2)
                    os.replace(tmp_voice, voice_path)
                    logger.info(f"✅ [Self-Healing] 成功自愈清洗 voice_alert_config.json 中的退市预警项: {voice_path}")
                    repaired_count += 1
    except Exception as e:
        logger.error(f"❌ [Self-Healing] 修复 voice_alert_config.json 发生异常: {e}")

    logger.info(f"✨ [Self-Healing Engine] 全系统抢占式检测与自愈完成，共自愈修复 {repaired_count} 个配置文件。")

def ensure_all_configs_released():
    """在主程序最早期抢占式预加载并释放所有注册的核心配置文件，建立全物理自愈安全屏障"""
    # 💥 彻底根治并自动清理历史遗留的 `datacsv/datacsv` 重复嵌套目录，迁移旧数据
    try:
        app_root = get_app_root()
        nested_dir = os.path.join(app_root, "datacsv", "datacsv")
        correct_dir = os.path.join(app_root, "datacsv")
        if os.path.exists(nested_dir) and os.path.isdir(nested_dir):
            logger.warning(f"发现历史遗留双层嵌套目录: {nested_dir}，正在启动自动数据合并与物理自愈...")
            for item in os.listdir(nested_dir):
                src_file = os.path.join(nested_dir, item)
                dst_file = os.path.join(correct_dir, item)
                if os.path.isfile(src_file):
                    # 如果目标文件不存在，或者源文件更大/更新，执行覆盖式物理迁移
                    should_move = True
                    if os.path.exists(dst_file):
                        if os.path.getsize(dst_file) >= os.path.getsize(src_file):
                            should_move = False
                    
                    if should_move:
                        import shutil
                        shutil.copy2(src_file, dst_file)
                        logger.info(f"[自愈迁移] 成功将数据由 {src_file} 迁移至 {dst_file}")
                    
                    try:
                        os.remove(src_file)
                    except Exception as ex:
                        logger.error(f"删除冗余源文件 {src_file} 失败: {ex}")
            
            try:
                os.rmdir(nested_dir)
                logger.info(f"✅ 成功物理清除冗余的双层嵌套目录: {nested_dir}")
            except Exception as ex:
                logger.error(f"清理双层嵌套目录 {nested_dir} 失败: {ex}")
    except Exception as e:
        logger.error(f"自愈合并双层嵌套目录异常: {e}")

    logger.info("📡 正在启动核心配置文件抢占式预加载自愈释放...")
    for fname in RESOURCE_MAP:
        if RESOURCE_MAP[fname].get("delay_release", False):
            continue
        try:
            get_conf_path(fname)
        except Exception as e:
            logger.error(f"预加载释放 {fname} 异常: {e}")
    logger.info("✅ 抢占式预加载自愈释放完成，全物理安全屏障已建立。")

    # 💥 挂载通用退市死码与脏配置抢占式自动自修复引擎
    repair_system_configurations_and_delisted_stocks()

_resolved_name_cache = {}
_name_resolution_retry_after = {}
_resolved_code_cache = {}          # 精确反查: name -> code
_resolved_code_normalized = {}     # 规整反查: normalized_name -> code
_resolved_code_strip_prefix = {}   # 去除ST等前缀反查: stripped_name -> code
_name_cache_lock = threading.Lock()
_SINA_ENGINE = None

def _normalize_stock_name(name: str) -> str:
    """去除名字内空格，全角转半角，转大写"""
    if not name:
        return ""
    res = ""
    for ch in str(name).strip():
        code = ord(ch)
        if code == 12288 or ch in (' ', '\t', '\r', '\n', '\u3000', '\xa0'):
            continue
        elif 65281 <= code <= 65374:
            res += chr(code - 65248)
        else:
            res += ch
    return res.upper()

def _strip_stock_prefix(name: str) -> str:
    """剥离 *ST, ST, S*ST, SST, S, N, C, DR, XD, XR 等前缀及 U/W 后缀"""
    norm = _normalize_stock_name(name)
    for pfx in ('*ST', 'S*ST', 'SST', 'ST', 'S', 'N', 'C', 'DR', 'XD', 'XR'):
        if norm.startswith(pfx):
            norm = norm[len(pfx):]
            break
    for sfx in ('-U', 'U', '-W', 'W'):
        if norm.endswith(sfx) and len(norm) > len(sfx):
            norm = norm[:-len(sfx)]
            break
    return norm

def _sync_reverse_name_cache(code: str, name: str):
    """原子同步单条反向映射到内存字典"""
    global _resolved_code_cache, _resolved_code_normalized, _resolved_code_strip_prefix
    c_clean = str(code).strip().zfill(6)
    n_clean = str(name).strip()
    if not n_clean or n_clean.startswith("个股_") or n_clean.isdigit() or n_clean == c_clean:
        return
    _resolved_code_cache[n_clean] = c_clean
    
    norm = _normalize_stock_name(n_clean)
    if norm:
        _resolved_code_normalized[norm] = c_clean
        
    stripped = _strip_stock_prefix(n_clean)
    if stripped and len(stripped) >= 2:
        if stripped not in _resolved_code_strip_prefix:
            _resolved_code_strip_prefix[stripped] = c_clean

def _rebuild_reverse_name_cache():
    """根据 _resolved_name_cache 全量重建反向映射"""
    global _resolved_name_cache, _resolved_code_cache, _resolved_code_normalized, _resolved_code_strip_prefix
    code_cache = {}
    norm_cache = {}
    strip_cache = {}
    for c, n in _resolved_name_cache.items():
        c_clean = str(c).strip().zfill(6)
        n_clean = str(n).strip()
        if not n_clean or n_clean.startswith("个股_") or n_clean.isdigit() or n_clean == c_clean:
            continue
        code_cache[n_clean] = c_clean
        norm = _normalize_stock_name(n_clean)
        if norm:
            norm_cache[norm] = c_clean
        stripped = _strip_stock_prefix(n_clean)
        if stripped and len(stripped) >= 2:
            if stripped not in strip_cache:
                strip_cache[stripped] = c_clean

    _resolved_code_cache = code_cache
    _resolved_code_normalized = norm_cache
    _resolved_code_strip_prefix = strip_cache

def get_name_to_code_map() -> dict:
    """获取全量股票中文名到6位代码映射字典"""
    global _resolved_code_cache
    if not _resolved_code_cache and _resolved_name_cache:
        _rebuild_reverse_name_cache()
    return _resolved_code_cache.copy()

def resolve_stock_code(name_or_text: str) -> Optional[str]:
    """
    智能将股票中文名（或包含股票代码/名称的文本）解析为标准 6 位股票代码。
    支持：
    1. 6 位标准代码直接通过 (如 '601988', '300245')
    2. 股票精确中文名 (如 '工商银行' -> '601398', 'ST天玑' -> '300245', '中国银行' -> '601988')
    3. 去空格与标准化 (如 '深赛格' -> '000058', '万科A' -> '000002')
    4. ST前缀容错 (如 '天玑' -> '300245', '*ST天玑' -> '300245')
    5. 复合文本分词/提取 (如 '300245  ST天玑    -14.29      95.00        0', '工商银行 4.36')
    """
    if not name_or_text:
        return None
        
    raw = str(name_or_text).strip()
    if not raw:
        return None
        
    # 0. 剥离常见表情符号与特殊标记
    for icon in ['🔴', '🟢', '📊', '⚠️', '🚀', '🟡', '🛡', '🛡️', '🚨', '⚠', '👑', '📋', '📝']:
        raw = raw.replace(icon, '').strip()

    # 确保反向字典已构建
    global _resolved_code_cache
    if not _resolved_code_cache and _resolved_name_cache:
        _rebuild_reverse_name_cache()

    # 1. 如果本身就是 6 位纯数字且以合规前缀开头
    if len(raw) == 6 and raw.isdigit() and raw.startswith(('00', '1', '3', '5', '6', '8', '9')):
        return raw

    # 2. 精确匹配中文名 (O(1))
    code = _resolved_code_cache.get(raw)
    if code:
        return code

    # 3. 规整名称匹配 (去掉空格、全角转半角、大小写)
    norm = _normalize_stock_name(raw)
    code = _resolved_code_normalized.get(norm)
    if code:
        return code

    # 4. 剥离/补齐 ST, *ST 等前缀容错
    stripped = _strip_stock_prefix(raw)
    if stripped:
        code = _resolved_code_strip_prefix.get(stripped)
        if code:
            return code

    # 5. 复合文本分词/正则扫描 (如 '300245 ST天玑 -14.29 95.00', '工商银行 4.36')
    parts = raw.split()
    if len(parts) > 1:
        # 先查首词是否为 6 位代码
        p0 = parts[0].strip()
        if len(p0) == 6 and p0.isdigit() and p0.startswith(('00', '1', '3', '5', '6', '8', '9')):
            return p0
        # 再查首词是否为名称
        c0 = resolve_stock_code(p0)
        if c0:
            return c0
        # 扫描文本中出现的 6 位数字代码
        import re
        code_matches = re.findall(r'\b([03689]\d{5}|1\d{5}|5\d{5})\b', raw)
        if code_matches:
            return code_matches[0]
        # 逐个 token 探测股票名
        for p in parts[1:]:
            token = p.strip()
            if 2 <= len(token) <= 8:
                c_token = _resolved_code_cache.get(token) or _resolved_code_normalized.get(_normalize_stock_name(token))
                if c_token:
                    return c_token

    return None

def _queue_name_cache():
    from ats.bounded_evaluation_store import evaluation_store
    from ats.storage_archive import write_json_gzip
    path = os.path.join(get_app_root(), "datacsv", "stock_name_cache.json")
    evaluation_store.put(path, _resolved_name_cache, write_json_gzip)
    globals()['_stock_names_cache_bytes'] = None


def _adaptive_top_all_paths() -> list:
    paths = []
    try:
        from JohnsonUtil import commonTips as cct
        for resolver in (
            lambda: cct.get_ramdisk_path("top_all.h5"),
            lambda: cct.get_run_path_tdx_Path("top_all"),
            lambda: cct.get_run_path_tdx("top_all"),
        ):
            try:
                p = resolver()
                if p and p not in paths:
                    paths.append(p)
            except Exception:
                continue
    except Exception:
        pass
    base_dir = get_app_root()
    for p in (os.path.join(base_dir, 'top_all.h5'), os.path.join(get_base_path(), 'top_all.h5'), os.path.join(os.getcwd(), 'top_all.h5'), r'g:\top_all.h5'):
        if p and p not in paths:
            paths.append(p)
    return paths


def _load_names_from_local_tdx() -> dict:
    """从自适应本地通达信 T0002/hq_cache/{sh,sz,bj}m.tnf 读取全市场证券名称。"""
    names = {}
    try:
        from JohnsonUtil import commonTips as cct
        dirs = cct.get_all_valid_tdx_dirs() if hasattr(cct, 'get_all_valid_tdx_dirs') else []
        if not dirs and hasattr(cct, 'get_tdx_dir'):
            d = cct.get_tdx_dir()
            if d:
                dirs = [d]
        header_size, record_size = 50, 314
        for root in dirs:
            hq = os.path.join(root, 'T0002', 'hq_cache')
            if not os.path.isdir(hq):
                continue
            market_prefixes = {
                'shm.tnf': ('60', '68', '50', '51', '52', '56', '58'),
                'szm.tnf': ('00', '30', '15', '16', '18'),
                'bjm.tnf': ('43', '83', '87', '88', '92'),
            }
            for fn, prefixes in market_prefixes.items():
                fp = os.path.join(hq, fn)
                if not os.path.isfile(fp):
                    continue
                try:
                    with open(fp, 'rb') as f:
                        data = f.read()
                    size = len(data)
                    if size < header_size or (size - header_size) % record_size:
                        continue
                    for offset in range(header_size, size, record_size):
                        raw_code = data[offset:offset + 6]
                        if raw_code.isdigit():
                            c_str = raw_code.decode('ascii', errors='ignore')
                            if not c_str.startswith(prefixes):
                                continue
                            nm = data[offset + 23:offset + 39].split(b'\0', 1)[0].decode('gbk', errors='ignore').strip()
                            if nm and not nm.isdigit() and not nm.startswith('个股_') and nm != c_str:
                                names.setdefault(c_str, nm)
                except Exception:
                    continue
            if len(names) >= 4000:
                break
    except Exception:
        pass
    return names


def _load_name_cache():
    global _resolved_name_cache
    try:
        from ats.bounded_evaluation_store import evaluation_store
        candidate_roots = []
        for r in (get_app_root(), get_base_path(), os.path.dirname(os.path.abspath(__file__)), os.getcwd()):
            if r and r not in candidate_roots:
                candidate_roots.append(r)
        for root in candidate_roots:
            path = os.path.join(root, "datacsv", "stock_name_cache.json")
            data = evaluation_store.read(path, {})
            if isinstance(data, dict) and data:
                for k, v in data.items():
                    v_str = str(v).strip()
                    k_str = str(k).strip().zfill(6)
                    if is_delisted_stock(k_str):
                        continue
                    if v_str and not v_str.startswith("个股_") and not v_str.isdigit() and v_str != k_str:
                        _resolved_name_cache.setdefault(k_str, v_str)
            if len(_resolved_name_cache) >= 4500:
                break
    except Exception as e:
        logger.error(f"Failed to load stock name cache: {e}")

    # 2. 如果发现缓存量过小（比如小于 4500 只，通常 A 股有 5000+），说明需要一次性灌入补齐，实现“一次干活终身受益”
    if os.environ.get("ATS_SYNTHETIC_QT_WORKLOAD") == "1":
        logger.info("[NameCache Bootstrap] Skipped live/history bootstrap for synthetic Qt workload")
        return
    if len(_resolved_name_cache) < 4500:
        logger.info(f"⚡ [NameCache Bootstrap] Current cache size ({len(_resolved_name_cache)}) is small. Initiating full stock name bootstrap...")
        boostrap_success = False
        
        # 尝试通过 Sina Engine 一次性读取并提取全量代码名字
        try:
            from JSONData import sina_data
            engine = sina_data.Sina(readonly=True)
            df = engine.all
            if df is not None and not df.empty and 'name' in df.columns:
                name_map = df['name'].to_dict()
                added_count = 0
                for k, v in name_map.items():
                    k_clean = str(k).strip().zfill(6)
                    v_clean = str(v).strip()
                    if is_delisted_stock(k_clean):
                        continue
                    if v_clean and not v_clean.startswith("个股_") and not v_clean.isdigit() and v_clean != k_clean:
                        if k_clean not in _resolved_name_cache:
                            _resolved_name_cache[k_clean] = v_clean
                            added_count += 1
                logger.info(f"✅ [NameCache Bootstrap] Successfully bootstrapped {added_count} names from Sina Engine (all). Total cached: {len(_resolved_name_cache)}")
                boostrap_success = True
        except Exception as e:
            logger.warning(f"⚠ [NameCache Bootstrap] Sina Engine bootstrap failed: {e}")
            
        # 如果 Sina Engine 失败了，尝试通过 top_all.h5 数据库一次性提取
        if not boostrap_success:
            try:
                import pandas as pd
                for path in _adaptive_top_all_paths():
                    if os.path.exists(path):
                        from JSONData.tdx_hdf5_api import read_hdf_safe
                        df_top = read_hdf_safe(path, 'top_all')
                        if not df_top.empty and 'name' in df_top.columns:
                            name_map = {}
                            if df_top.index.name == 'code':
                                name_map = df_top['name'].to_dict()
                            elif 'code' in df_top.columns:
                                name_map = dict(zip(df_top['code'].astype(str).str.zfill(6), df_top['name']))
                            else:
                                name_map = dict(zip(df_top.index.astype(str).str.zfill(6), df_top['name']))
                            
                            added_count = 0
                            for k, v in name_map.items():
                                k_clean = str(k).strip().zfill(6)
                                v_clean = str(v).strip()
                                if v_clean and not v_clean.startswith("个股_") and not v_clean.isdigit() and v_clean != k_clean:
                                    if k_clean not in _resolved_name_cache:
                                        _resolved_name_cache[k_clean] = v_clean
                                        added_count += 1
                            logger.info(f"✅ [NameCache Bootstrap] Successfully bootstrapped {added_count} names from top_all.h5 ({path}). Total cached: {len(_resolved_name_cache)}")
                            boostrap_success = True
                            break
            except Exception as e:
                logger.warning(f"⚠ [NameCache Bootstrap] top_all.h5 bootstrap failed: {e}")
                
        # 若仍不足，使用本地通达信 T0002/hq_cache/{sh,sz,bj}m.tnf 兜底灌入全市场名称
        if len(_resolved_name_cache) < 4500:
            tdx_names = _load_names_from_local_tdx()
            if tdx_names:
                for k_clean, v_clean in tdx_names.items():
                    if not is_delisted_stock(k_clean) and k_clean not in _resolved_name_cache:
                        _resolved_name_cache[k_clean] = v_clean
                boostrap_success = True

        # 3. 如果成功灌入了新名字，一次性把全部名字持久化写入 stock_name_cache.json
        if boostrap_success:
            try:
                _queue_name_cache()
                logger.info(f"💾 [NameCache Bootstrap] Saved complete stock name database ({len(_resolved_name_cache)} entries) to archive cache")
            except Exception as e:
                logger.error(f"Failed to save bootstrapped cache: {e}")

    # 重建反向股票代码索引
    try:
        _rebuild_reverse_name_cache()
    except Exception as e:
        logger.error(f"Failed to build reverse name cache: {e}")

def _save_to_name_cache(code: str, name: str, allow_placeholder: bool = False):
    global _resolved_name_cache
    # 提取纯 6 位数字代码以保证缓存 key 的规范性
    import re
    code_clean = str(code).strip()
    code_match = re.search(r'(\d{6})', code_clean)
    if code_match:
        code_clean = code_match.group(1)
    else:
        code_clean = code_clean.zfill(6)
        
    name_clean = str(name).strip()
    if not name_clean or (not allow_placeholder and name_clean.startswith("个股_")) or name_clean.isdigit() or name_clean == code_clean:
        return
    
    with _name_cache_lock:
        if _resolved_name_cache.get(code_clean) == name_clean:
            return
        _resolved_name_cache[code_clean] = name_clean
        _sync_reverse_name_cache(code_clean, name_clean)
        try:
            _queue_name_cache()
        except Exception as e:
            logger.error(f"Failed to save stock name cache: {e}")

# 执行初始化加载
_load_name_cache()

def get_cached_stock_name(code_clean: str) -> str:
    """UI 热路径只读内存名称，不触发本地扫描或联网。"""
    return resolve_stock_name(code_clean, cached_only=True)


def resolve_stock_name(code_clean: str, *, cached_only: bool = False, allow_heavy: bool = True) -> str:
    """
    高精度、多通道、带内存与磁盘高速持久化缓存的个股名字解析器。
    专门根治“个股_XXXXXX”或代码数字做名字等 placeholder 占位符问题。
    首次解析成功后写入磁盘，绝对防止二次重复解析和多余的网络 API 请求。
    """
    original_input = str(code_clean).strip()
    code_clean = original_input
    # 剥离表情
    for icon in ['🔴', '🟢', '📊', '⚠️', '🚀', '🟡', '🛡', '🛡️', '🚨', '⚠', '👑']:
        code_clean = code_clean.replace(icon, '').strip()

    # 💥 关键修复：从输入中通过正则表达式提取 6 位纯数字股票代码，彻底治愈“个股_XXXXXX”等占位符
    import re
    code_match = re.search(r'(\d{6})', code_clean)
    if code_match:
        code_clean = code_match.group(1)
    else:
        # 如果确实不包含 6 位数字，说明可能是单纯的中文字符串名字，直接返回
        if code_clean and not code_clean.startswith("个股_") and not code_clean.isdigit():
            logger.debug(f"[resolve_stock_name] Input {original_input!r} has no 6-digit code. Returning as is: {code_clean!r}")
            return code_clean
        code_clean = code_clean.zfill(6)

    # 0. 内存/磁盘高速缓存首位拦截，极速 O(1) 返回，避免无谓 of I/O 和网络请求
    global _resolved_name_cache
    if code_clean in _resolved_name_cache:
        cached_name = _resolved_name_cache[code_clean]
        if cached_name and not cached_name.startswith("个股_") and not cached_name.isdigit() and cached_name != code_clean:
            return cached_name

    import time
    if cached_only or time.monotonic() < _name_resolution_retry_after.get(code_clean, 0.0):
        return f"个股_{code_clean}"

    logger.info(f"[resolve_stock_name] Start multi-channel resolution for code: {code_clean} (original: {original_input!r})")

    # 0.5 优先使用本地内置 of sina_data 行情引擎极速解析
    try:
        global _SINA_ENGINE
        if allow_heavy:
            if _SINA_ENGINE is None:
                from JSONData import sina_data
                _SINA_ENGINE = sina_data.Sina(readonly=True)
            local_name = _SINA_ENGINE.get_code_cname(code_clean)
            if local_name and not local_name.startswith("个股_") and not local_name.isdigit() and local_name != code_clean:
                logger.info(f"[resolve_stock_name] Channel 0.5 (Sina Engine) resolved {code_clean} -> {local_name}")
                _save_to_name_cache(code_clean, local_name)
                return local_name
    except Exception as e:
        logger.warning(f"[resolve_stock_name] Sina local engine failed: {e}", exc_info=True)

    # 1. 优先从 top_all.h5 里面解析
    base_dir = get_app_root()
    import pandas as pd
    for path in (_adaptive_top_all_paths() if allow_heavy else ()):
        if os.path.exists(path):
            try:
                from JSONData.tdx_hdf5_api import read_hdf_safe
                df_top = read_hdf_safe(path, 'top_all')
                if not df_top.empty:
                    if 'name' in df_top.columns:
                        if df_top.index.name == 'code':
                            name_map = df_top['name'].to_dict()
                        elif 'code' in df_top.columns:
                            name_map = dict(zip(df_top['code'].astype(str).str.zfill(6), df_top['name']))
                        else:
                            name_map = dict(zip(df_top.index.astype(str).str.zfill(6), df_top['name']))
                        name = name_map.get(code_clean)
                        if name and not str(name).startswith("个股_") and not str(name).isdigit() and name != code_clean:
                            res_name = str(name).strip()
                            logger.info(f"[resolve_stock_name] Channel 1 (top_all.h5) resolved {code_clean} -> {res_name}")
                            _save_to_name_cache(code_clean, res_name)
                            return res_name
            except Exception as e:
                logger.warning(f"[resolve_stock_name] top_all.h5 reading failed ({path}): {e}", exc_info=True)

    # 2. 其次从最新的竞价赛马快照中提取
    try:
        snapshots_dir = os.path.join(base_dir, "snapshots")
        if os.path.exists(snapshots_dir):
            files = [f for f in os.listdir(snapshots_dir) if f.startswith("racing_") and f.endswith(".json")]
            if files:
                files.sort(reverse=True)
                for file in files[:3]:
                    filepath = os.path.join(snapshots_dir, file)
                    try:
                        with open(filepath, "r", encoding="utf-8") as f:
                            snap_data = json.load(f)
                            rows = []
                            if isinstance(snap_data, list):
                                rows = snap_data
                            elif isinstance(snap_data, dict):
                                for key in ["current_df", "data", "records"]:
                                    if key in snap_data and isinstance(snap_data[key], list):
                                        rows = snap_data[key]
                                        break
                            for r in rows:
                                if isinstance(r, dict):
                                    c = str(r.get("code") or "").strip().zfill(6)
                                    n = str(r.get("name") or "").strip()
                                    if c == code_clean and n and not n.startswith("个股_") and not n.isdigit() and n != code_clean:
                                        logger.info(f"[resolve_stock_name] Channel 2 (racing snapshot) resolved {code_clean} -> {n}")
                                        _save_to_name_cache(code_clean, n)
                                        return n
                    except Exception as e:
                        logger.warning(f"[resolve_stock_name] racing json failed ({file}): {e}", exc_info=True)
    except Exception as e:
        logger.warning(f"[resolve_stock_name] snapshots check failed: {e}", exc_info=True)

    # 3. 再其次从 logs/premarket_diagnose.json 中的历史记录中查找
    diagnose_file = os.path.join(base_dir, "logs", "premarket_diagnose.json")
    if os.path.exists(diagnose_file):
        try:
            with open(diagnose_file, "r", encoding="utf-8") as f:
                old_diagnoses = json.load(f)
                if isinstance(old_diagnoses, list):
                    for item in old_diagnoses:
                        h_code = item.get("code")
                        h_name = item.get("name")
                        if h_code and h_name:
                            h_code_clean = str(h_code).strip().zfill(6)
                            h_name_clean = str(h_name).strip()
                            for icon in ['🔴', '🟢', '📊', '⚠️', '🚀', '🟡', '🛡', '🛡️', '🚨', '⚠', '👑']:
                                h_name_clean = h_name_clean.replace(icon, '').strip()
                            if h_name_clean.startswith("回测_"):
                                h_name_clean = h_name_clean[3:].strip()
                            if h_code_clean == code_clean and h_name_clean and not h_name_clean.startswith("个股_") and not h_name_clean.isdigit():
                                logger.info(f"[resolve_stock_name] Channel 3 (premarket_diagnose.json) resolved {code_clean} -> {h_name_clean}")
                                _save_to_name_cache(code_clean, h_name_clean)
                                return h_name_clean
        except Exception as e:
            logger.warning(f"[resolve_stock_name] premarket_diagnose failed: {e}", exc_info=True)

    # 3.5 从本地通达信 .tnf 证券表快速兜底
    if code_clean.isdigit() and len(code_clean) == 6:
        tdx_names = _load_names_from_local_tdx()
        if code_clean in tdx_names:
            nm_tdx = tdx_names[code_clean]
            _save_to_name_cache(code_clean, nm_tdx)
            return nm_tdx

    # 4. 终极网络兜底：通过新浪 API 联网拉取 (使用纯 HTTPConnection 避开 urllib proxy_bypass/socket.getfqdn 死锁卡顿)
    if code_clean.isdigit() and len(code_clean) == 6:
        import http.client
        import re
        prefix = "sh" if code_clean.startswith(("6", "5")) else ("bj" if code_clean.startswith(("8", "4", "9")) else "sz")
        host = "hq.sinajs.cn"
        path = f"/list={prefix}{code_clean}"
        conn = None
        try:
            conn = http.client.HTTPConnection(host, timeout=0.8)
            conn.request("GET", path, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Referer': 'http://finance.sina.com.cn'
            })
            resp = conn.getresponse()
            if resp.status == 200:
                content = resp.read()
                try:
                    html = content.decode('gbk', errors='ignore')
                except Exception:
                    html = content.decode('utf-8', errors='ignore')
                match = re.search(r'="([^,"]+)', html)
                if match:
                    name = match.group(1).strip()
                    if name and not name.startswith("个股_") and not name.isdigit():
                        logger.warning(f"🌐 [NETWORK-RESOLVE] Successfully fetched stock name for {code_clean} from Sina API: {name}")
                        _save_to_name_cache(code_clean, name)
                        return name
        except Exception as e:
            logger.warning(f"[resolve_stock_name] HTTPConnection fetch failed for {code_clean}: {e}")
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    fallback_name = f"个股_{code_clean}"
    _name_resolution_retry_after[code_clean] = time.monotonic() + 60.0
    logger.warning(f"[resolve_stock_name] All channels failed to resolve name for {code_clean}. Fallback to placeholder.")
    _save_to_name_cache(code_clean, fallback_name, allow_placeholder=True)
    return fallback_name


def is_active_trading_hours(bypass: bool = False) -> bool:
    """
    统一的交易时间判定接口。
    判定当前是否在标准的 A 股连续竞价交易活跃时段（上午 09:30-11:30，下午 13:00-15:00）。
    
    参数:
        bypass: 若为 True，则直接豁免校验，返回 True。
        
    说明:
        如果检测到是自动化测试环境（如 pytest 或命令行参数含有 test），会自动豁免并返回 True。
    """
    if bypass:
        return True
        
    import sys
    is_test = 'pytest' in sys.modules or any('test' in arg.lower() for arg in sys.argv)
    if is_test:
        return True
        
    try:
        from JohnsonUtil import commonTips as cct
        is_trade_day = cct.get_trade_date_status()
        now_time = cct.get_now_time_int()
        return is_trade_day and ((930 <= now_time <= 1130) or (1300 <= now_time <= 1500))
    except Exception as e:
        logger.error(f"[sys_utils] Error checking trading hours: {e}")
        return True


def ensure_backend_tk_running():
    """
    检查主 Tk 后台数据推送进程是否已在运行。
    若未运行，则在后台以静默（隐藏窗口）方式拉起它。
    """
    import os
    import sys
    import subprocess
    
    # 1. 尝试使用 Windows 全局互斥量 (Mutex) 检测主 Tk 是否已经运行
    is_running = False
    if sys.platform == 'win32':
        try:
            import win32event
            import win32api
            import winerror
            # 尝试打开现有的 Mutex
            handle = win32event.OpenMutex(win32event.MUTEX_ALL_ACCESS, False, "Global\\StockMonitorAppMutex")
            if handle:
                win32api.CloseHandle(handle)
                is_running = True
                logger.info("[ATS] Detected existing instock_MonitorTK via Windows Mutex.")
        except Exception:
            pass
            
    # 2. Fallback: 使用 psutil 检测进程
    if not is_running:
        try:
            import psutil
            for proc in psutil.process_iter(['name', 'cmdline']):
                try:
                    cmd = proc.info.get('cmdline') or []
                    cmd_str = " ".join(cmd).lower()
                    if 'instock_monitortk' in cmd_str:
                        is_running = True
                        logger.info("[ATS] Detected existing instock_MonitorTK via psutil process scanning.")
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
        except Exception:
            # 如果没有 psutil，使用 tasklist 保底
            if sys.platform == 'win32':
                try:
                    out = subprocess.check_output('tasklist /FI "IMAGENAME eq instock_MonitorTK.exe"', shell=True)
                    if b'instock_MonitorTK.exe' in out:
                        is_running = True
                        logger.info("[ATS] Detected existing instock_MonitorTK.exe via tasklist.")
                except Exception:
                    pass

    # 3. 如果未运行，后台静默拉起
    if not is_running:
        app_root = get_app_root()
        
        if is_packaged_env():
            # 打包态下，寻找同目录的 instock_MonitorTK.exe
            exe_dir = os.path.dirname(sys.executable)
            backend_exe = os.path.join(exe_dir, "instock_MonitorTK.exe")
            if not os.path.exists(backend_exe):
                backend_exe = os.path.join(app_root, "instock_MonitorTK.exe")
                
            if os.path.exists(backend_exe):
                cmd = [backend_exe, "-background"]
                logger.info(f"[ATS] Spawning packaged backend: {cmd}")
            else:
                logger.warning("[ATS] Warning: instock_MonitorTK.exe not found in release directory.")
                return
        else:
            # 开发态下，使用当前 Python 解释器运行 instock_MonitorTK.py
            backend_py = os.path.join(app_root, "instock_MonitorTK.py")
            python_exe = sys.executable
            if python_exe.endswith("python.exe"):
                pyw = python_exe.replace("python.exe", "pythonw.exe")
                if os.path.exists(pyw):
                    python_exe = pyw
            cmd = [python_exe, backend_py, "-background"]
            logger.info(f"[ATS] Spawning dev backend: {cmd}")

        try:
            # 在 Windows 下隐藏子进程的命令行控制台窗口
            creation_flags = 0
            if sys.platform == 'win32':
                creation_flags = subprocess.CREATE_NO_WINDOW
                
            # 后台非阻塞式拉起
            subprocess.Popen(
                cmd,
                cwd=app_root,
                creationflags=creation_flags,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL
            )
            logger.info("[ATS] Background backend started successfully.")
        except Exception as e:
            logger.error(f"[ATS] Failed to auto-start backend: {e}")


# ----------------------------------------------------
# 本地微型 HTTP 服务，专门为油猴油猴网页联动脚本提供股票名字和代码映射
# ----------------------------------------------------
_link_callback = None

def register_link_callback(callback):
    global _link_callback
    _link_callback = callback

_stock_names_cache_bytes = None
_stock_names_cache_version = 0

def get_cached_stock_names():
    """
    为 HTTP 服务提供股票代码→名称映射 JSON bytes。
    优先从内存 _resolved_name_cache 序列化返回（包含 bootstrap + 实时 df 动态补入的全量名称），
    确保新上市股票（如 301717、688797 臻宝科技等）在 stock_name_cache.json 未收录时也能被正确推送。
    """
    global _stock_names_cache_bytes, _stock_names_cache_version, _resolved_name_cache
    try:
        # 内存缓存字典非空时，直接从内存序列化（比磁盘文件更完整）
        if _resolved_name_cache:
            current_version = len(_resolved_name_cache)
            if _stock_names_cache_bytes is not None and current_version == _stock_names_cache_version:
                return _stock_names_cache_bytes
            # 缓存失效或条目数变化：重新序列化
            data = json.dumps(_resolved_name_cache, ensure_ascii=False).encode('utf-8')
            _stock_names_cache_bytes = data
            _stock_names_cache_version = current_version
            return data
    except Exception:
        pass

    # 兜底：内存缓存为空时从磁盘文件读取
    try:
        path = os.path.join(get_app_root(), "datacsv", "stock_name_cache.json")
        from ats.bounded_evaluation_store import evaluation_store
        data = evaluation_store.read(path, {})
        return json.dumps(data, ensure_ascii=False).encode('utf-8')
    except Exception:
        pass
    return b"{}"


def bulk_update_name_cache_from_df(df):
    """
    从实时行情 DataFrame 中批量提取 code→name 映射，注入内存缓存 _resolved_name_cache。
    解决极新上市股票（如只有几天数据的 IPO 新股）不在 TDX/Sina/top_all.h5 底层数据中，
    导致 stock_name_cache.json 缺失、网页联动伴侣无法识别中文名称的问题。
    
    该函数设计为高频安全调用（轻量级，仅在发现新条目时才触发磁盘写入）。
    """
    global _resolved_name_cache
    if df is None or not hasattr(df, 'columns'):
        return
    if 'name' not in df.columns:
        return

    # 确定 code 列来源
    code_col = None
    if 'code' in df.columns:
        code_col = 'code'
    elif df.index.name == 'code':
        code_col = None  # 使用 index
    else:
        return

    added_count = 0
    try:
        if code_col:
            pairs = zip(df[code_col].astype(str), df['name'].astype(str))
        else:
            pairs = zip(df.index.astype(str), df['name'].astype(str))

        for raw_code, raw_name in pairs:
            k = raw_code.strip().zfill(6)
            v = raw_name.strip()
            if not v or v.startswith("个股_") or v.isdigit() or v == k or v == '-' or v == '--':
                continue
            existing = _resolved_name_cache.get(k)
            if existing:
                # 允许自动覆盖的场景：
                # 1. 新股"C"前缀到期去除（如 "C超纯" -> "超纯应材"）
                # 2. ST/退市风险警示摘帽（如 "*ST某某" -> "某某"）
                # 3. 名称确实发生了变更（如更名公告后）
                need_update = False
                if existing != v:
                    # 旧名以 C 开头（新股临时前缀）且新名不以 C 开头
                    if existing.startswith('C') and not v.startswith('C'):
                        need_update = True
                    # 旧名包含 ST 标记但新名不再包含
                    elif 'ST' in existing and 'ST' not in v:
                        need_update = True
                if not need_update:
                    continue
            _resolved_name_cache[k] = v
            _sync_reverse_name_cache(k, v)
            added_count += 1

        # 仅在有新增时才触发一次磁盘持久化（异步友好，不阻塞主线程）
        if added_count > 0:
            logger.info(f"📡 [NameCache] Bulk injected {added_count} new stock names from realtime df. Total: {len(_resolved_name_cache)}")
            try:
                _queue_name_cache()
            except Exception as e:
                logger.error(f"[NameCache] Failed to persist bulk update: {e}")
    except Exception as e:
        logger.error(f"[NameCache] bulk_update_name_cache_from_df error: {e}")

_server_started = False
_server_lock = threading.Lock()

def start_stock_name_server():
    global _server_started
    with _server_lock:
        if _server_started:
            return
        _server_started = True

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import os
    
    class StockNameHandler(BaseHTTPRequestHandler):
        def _safe_write(self, payload):
            """客户端超时/主动取消时静默结束响应，避免本机 HTTP 10053/10054 traceback 刷屏。"""
            try:
                self.wfile.write(payload)
                return True
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                return False
            except OSError as e:
                if getattr(e, 'winerror', None) in (10053, 10054):
                    return False
                raise

        def do_GET(self):
            if self.path == '/stock_names':
                self.send_response(200)
                self.send_header('Content-type', 'application/json; charset=utf-8')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
                self.send_header('Access-Control-Allow-Headers', 'X-Requested-With, Content-Type')
                self.end_headers()
                self._safe_write(get_cached_stock_names())
            elif self.path.startswith('/link'):
                from urllib.parse import urlparse, parse_qs, unquote
                query = urlparse(self.path).query
                params = parse_qs(query)
                code_param = params.get('code') or params.get('name')
                
                self.send_response(200)
                self.send_header('Content-type', 'application/json; charset=utf-8')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
                self.send_header('Access-Control-Allow-Headers', 'X-Requested-With, Content-Type')
                self.end_headers()
                
                raw_target = unquote(code_param[0]).strip() if code_param else ""
                code = resolve_stock_code(raw_target) if raw_target else None
                
                if code and len(code) == 6:
                    global _link_callback
                    if _link_callback is not None:
                        try:
                            _link_callback(code)
                            self._safe_write(f'{{"status": "ok", "message": "linked", "code": "{code}"}}'.encode('utf-8'))
                        except Exception as e:
                            self._safe_write(f'{{"status": "error", "message": "{str(e)}"}}'.encode('utf-8'))
                    else:
                        self._safe_write(b'{"status": "error", "message": "no callback registered"}')
                else:
                    self._safe_write(b'{"status": "error", "message": "invalid code or name"}')
            else:
                self.send_error(404)
                
        def do_OPTIONS(self):
            self.send_response(200)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'X-Requested-With, Content-Type')
            self.end_headers()
                
        def log_message(self, format, *args):
            pass

    def run_server():
        try:
            server = ThreadingHTTPServer(('127.0.0.1', 26672), StockNameHandler)
            try:
                server.socket.set_inheritable(False)
            except Exception:
                pass
            server.serve_forever()
        except Exception:
            pass
            
    import threading
    t = threading.Thread(target=run_server, daemon=True, name="StockNameHTTP")
    t.start()


def is_process_alive(pid: int) -> bool:
    """检查指定 PID 的进程是否存活且不是僵尸进程 (跨平台/Windows 原生双重校验)"""
    if pid is None or pid <= 0:
        return False
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return False
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except Exception:
        pass
    if sys.platform == 'win32':
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
            if not handle:
                return False
            WAIT_TIMEOUT = 258
            ret = kernel32.WaitForSingleObject(handle, 0)
            kernel32.CloseHandle(handle)
            return ret == WAIT_TIMEOUT
        except Exception:
            pass
    return False


def get_process_memory_mb() -> tuple:
    """获取当前进程 (WorkingSet_MB, PrivateBytes_MB)，失败时返回 (0.0, 0.0)。"""
    try:
        import psutil
        mem = psutil.Process(os.getpid()).memory_info()
        ws_mb = float(getattr(mem, "rss", 0) or 0) / (1024.0 * 1024.0)
        priv_raw = getattr(mem, "private", None)
        if priv_raw is None:
            priv_raw = getattr(mem, "vms", 0)
        priv_mb = float(priv_raw or 0) / (1024.0 * 1024.0)
        return round(ws_mb, 2), round(priv_mb, 2)
    except Exception:
        pass
    if sys.platform == 'win32':
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t),
                ]

            pmc = PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.argtypes = []
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            hproc = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
                ws_mb = float(pmc.WorkingSetSize) / (1024.0 * 1024.0)
                priv_mb = float(pmc.PrivateUsage or pmc.PagefileUsage) / (1024.0 * 1024.0)
                return round(ws_mb, 2), round(priv_mb, 2)
        except Exception:
            pass
    return 0.0, 0.0


def trim_process_working_set(collect_gc: bool = True, tag: str = "", trim_working_set: bool = True) -> dict:
    """
    执行 Python 全代 GC，并按需通过 Windows API 归还已释放的工作集物理内存页。
    盘中手动清理应传 trim_working_set=False，避免把活跃对象挤入 pagefile 引发换页顿卡。
    """
    ws_before, priv_before = get_process_memory_mb()
    collected = 0
    if collect_gc:
        try:
            import gc
            collected = int(gc.collect())
        except Exception:
            collected = 0

    trimmed = False
    if trim_working_set and sys.platform == 'win32':
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.argtypes = []
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
            kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL
            hproc = kernel32.GetCurrentProcess()
            try:
                if kernel32.SetProcessWorkingSetSize(hproc, ctypes.c_size_t(-1), ctypes.c_size_t(-1)):
                    trimmed = True
            except Exception:
                pass
            try:
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
                psapi.EmptyWorkingSet.restype = wintypes.BOOL
                if psapi.EmptyWorkingSet(hproc):
                    trimmed = True
            except Exception:
                try:
                    kernel32.K32EmptyWorkingSet.argtypes = [wintypes.HANDLE]
                    kernel32.K32EmptyWorkingSet.restype = wintypes.BOOL
                    if kernel32.K32EmptyWorkingSet(hproc):
                        trimmed = True
                except Exception:
                    pass
        except Exception:
            pass

    ws_after, priv_after = get_process_memory_mb()
    freed_ws = round(ws_before - ws_after, 2)
    freed_priv = round(priv_before - priv_after, 2)
    label = f"[{tag}]" if tag else "[MemTrim]"
    try:
        logger.info(
            f"🧹 {label} WorkingSet trim done (trimmed={trimmed}): "
            f"gc_collected={collected}, WS={ws_before:.1f}->{ws_after:.1f} MB "
            f"(freed {freed_ws:+.1f} MB), Private={priv_before:.1f}->{priv_after:.1f} MB "
            f"(freed {freed_priv:+.1f} MB)"
        )
    except Exception:
        pass
    return {
        "tag": tag,
        "collected": collected,
        "trimmed": trimmed,
        "ws_before_mb": ws_before,
        "ws_after_mb": ws_after,
        "priv_before_mb": priv_before,
        "priv_after_mb": priv_after,
        "freed_ws_mb": freed_ws,
        "freed_priv_mb": freed_priv,
    }


def format_memory_cleanup_report(
    tag: str,
    ws_before_mb: float,
    ws_after_mb: float,
    priv_before_mb: float,
    priv_after_mb: float,
    *,
    collected: int = 0,
    trimmed: bool = False,
    elapsed_ms: Optional[float] = None,
    mode: str = "",
    details: Optional[dict] = None,
    subprocesses: Optional[list] = None,
) -> dict:
    """
    统一构造手动/自动内存清理前后对比统计结构与中文日志摘要，供 TK 与 ATS 共用。
    若传入 subprocesses（各活跃子进程回报的统计列表），自动汇总主进程+全部活跃子进程前后对比与总释放量。
    """
    ws_b = round(float(ws_before_mb or 0.0), 2)
    ws_a = round(float(ws_after_mb or 0.0), 2)
    priv_b = round(float(priv_before_mb or 0.0), 2)
    priv_a = round(float(priv_after_mb or 0.0), 2)
    freed_ws = round(ws_b - ws_a, 2)
    freed_priv = round(priv_b - priv_a, 2)
    ws_pct = round((freed_ws / ws_b * 100.0), 1) if ws_b > 0 else 0.0
    priv_pct = round((freed_priv / priv_b * 100.0), 1) if priv_b > 0 else 0.0
    cost_ms = round(float(elapsed_ms), 1) if elapsed_ms is not None else None

    sub_list = []
    sub_ws_b = 0.0
    sub_ws_a = 0.0
    sub_priv_b = 0.0
    sub_priv_a = 0.0
    sub_desc_parts = []
    if isinstance(subprocesses, list):
        for item in subprocesses:
            if not isinstance(item, dict):
                continue
            sub_list.append(item)
            name = str(item.get("name") or item.get("tag") or "SubProc")
            pid = item.get("pid")
            pid_tag = f"(PID={pid})" if pid else ""
            if item.get("ok") is False:
                reason = str(item.get("reason") or item.get("error") or "failed")
                sub_desc_parts.append(f"{name}{pid_tag}:{reason}")
                continue
            sw_b = float(item.get("ws_before_mb") or 0.0)
            sw_a = float(item.get("ws_after_mb") or 0.0)
            sp_b = float(item.get("priv_before_mb") or 0.0)
            sp_a = float(item.get("priv_after_mb") or 0.0)
            sub_ws_b += sw_b
            sub_ws_a += sw_a
            sub_priv_b += sp_b
            sub_priv_a += sp_a
            sub_desc_parts.append(
                f"{name}{pid_tag}:WS {sw_b:.1f}->{sw_a:.1f}MB(释放{sw_b - sw_a:+.1f}MB)"
            )

    sub_ws_b = round(sub_ws_b, 2)
    sub_ws_a = round(sub_ws_a, 2)
    sub_priv_b = round(sub_priv_b, 2)
    sub_priv_a = round(sub_priv_a, 2)
    sub_freed_ws = round(sub_ws_b - sub_ws_a, 2)
    sub_freed_priv = round(sub_priv_b - sub_priv_a, 2)
    total_ws_before = round(ws_b + sub_ws_b, 2)
    total_ws_after = round(ws_a + sub_ws_a, 2)
    total_freed_ws = round(total_ws_before - total_ws_after, 2)
    total_priv_before = round(priv_b + sub_priv_b, 2)
    total_priv_after = round(priv_a + sub_priv_a, 2)
    total_freed_priv = round(total_priv_before - total_priv_after, 2)

    detail_parts = []
    if isinstance(details, dict):
        for k, v in details.items():
            if v is not None and v != "":
                detail_parts.append(f"{k}={v}")
    detail_str = ", ".join(detail_parts)
    mode_part = f" [{mode}]" if mode else ""
    cost_part = f" | 耗时 {cost_ms:.0f}ms" if cost_ms is not None else ""
    sub_short = (
        f" | 子进程({len(sub_list)}个)释放{sub_freed_ws:+.1f}MB | 总释放WS {total_freed_ws:+.1f}MB"
        if sub_list else ""
    )
    short_summary = (
        f"🧹 内存清理完成{mode_part}: "
        f"WS {ws_b:.1f}→{ws_a:.1f}MB (释放{freed_ws:+.1f}MB/{ws_pct:+.1f}%) | "
        f"Priv {priv_b:.1f}→{priv_a:.1f}MB (释放{freed_priv:+.1f}MB) | "
        f"GC={int(collected)}{sub_short}{cost_part}"
    )
    sub_log = (
        f" | 子进程({len(sub_list)}个活跃): WS {sub_ws_b:.1f}->{sub_ws_a:.1f}MB (释放 {sub_freed_ws:+.1f}MB) "
        f"[{'; '.join(sub_desc_parts)}] | 合计总WS: {total_ws_before:.1f}->{total_ws_after:.1f}MB (总释放 {total_freed_ws:+.1f}MB)"
        if sub_list else ""
    )
    log_line = (
        f"🧹 [{tag}]{mode_part} 清理前后统计 | "
        f"WS: {ws_b:.1f} -> {ws_a:.1f} MB (释放 {freed_ws:+.1f} MB / {ws_pct:+.1f}%) | "
        f"Private: {priv_b:.1f} -> {priv_a:.1f} MB (释放 {freed_priv:+.1f} MB / {priv_pct:+.1f}%) | "
        f"GC回收={int(collected)} | WorkingSetTrim={bool(trimmed)}"
        + (f" | 耗时={cost_ms:.1f}ms" if cost_ms is not None else "")
        + sub_log
        + (f" | 明细: {detail_str}" if detail_str else "")
    )
    return {
        "tag": tag,
        "mode": mode,
        "ws_before_mb": ws_b,
        "ws_after_mb": ws_a,
        "freed_ws_mb": freed_ws,
        "freed_ws_pct": ws_pct,
        "priv_before_mb": priv_b,
        "priv_after_mb": priv_a,
        "freed_priv_mb": freed_priv,
        "freed_priv_pct": priv_pct,
        "collected": int(collected),
        "trimmed": bool(trimmed),
        "elapsed_ms": cost_ms,
        "details": dict(details) if isinstance(details, dict) else {},
        "subprocesses": sub_list,
        "total_ws_before_mb": total_ws_before,
        "total_ws_after_mb": total_ws_after,
        "total_freed_ws_mb": total_freed_ws,
        "total_priv_before_mb": total_priv_before,
        "total_priv_after_mb": total_priv_after,
        "total_freed_priv_mb": total_freed_priv,
        "short_summary": short_summary,
        "log_line": log_line,
    }


def should_trigger_auto_eod_memory_cleanup(
    *,
    started_at_monotonic: float,
    saw_trading_session: bool = False,
    ws_threshold_mb: float = 600.0,
    priv_threshold_mb: float = 800.0,
    min_uptime_sec: float = 300.0,
) -> tuple:
    """
    自动盘后内存瘦身智能门禁（手动「🧹内存」不受此限制）：
    1. 经历过当日交易时段（saw_trading_session=True）-> 直接允许在盘后自动瘦身；
    2. 盘后冷启动且运行不足 min_uptime_sec（默认 5 分钟）-> 拒绝，避免刚启动复盘时误触发；
    3. 盘后长时间运行（>= min_uptime_sec）-> 按实际进程内存水位决定（WS >= ws_threshold_mb 或 Private >= priv_threshold_mb 才触发）。
    返回: (should_trigger: bool, reason: str)
    """
    if saw_trading_session:
        return True, "post_session"
    uptime = max(0.0, time.monotonic() - float(started_at_monotonic or 0.0))
    if uptime < float(min_uptime_sec):
        return False, f"cold_start_grace({uptime:.0f}s<{int(min_uptime_sec)}s)"
    ws_mb, priv_mb = get_process_memory_mb()
    if ws_mb >= float(ws_threshold_mb) or priv_mb >= float(priv_threshold_mb):
        return True, f"high_mem(WS={ws_mb:.0f}MB,Priv={priv_mb:.0f}MB)"
    return False, f"low_mem(WS={ws_mb:.0f}MB,Priv={priv_mb:.0f}MB)"


def clear_loaded_heavy_caches(
    *,
    include_sina: bool = True,
    include_tdx_static: bool = True,
    include_codec: bool = True,
    include_hot_pool: bool = True,
) -> dict:
    """
    【零反向导入】清理进程内已加载的重型模块缓存：
    仅当目标模块已在 sys.modules 中（真正被当前进程加载过）时才执行清理，
    绝不为了“清缓存”而首次 import 未加载的重模块或冷构造 Sina 实例导致 Private 内存倒涨。
    """
    details = {}

    if include_sina:
        sina_mod = sys.modules.get("JSONData.sina_data")
        if sina_mod is not None:
            try:
                sina_cls = getattr(sina_mod, "Sina", None)
                if sina_cls is not None:
                    # 若为真实 Sina 类，先检查 _MEM_CACHE / _LOADING_ST / h5a 缓存非空再清理，避免冷构造开销
                    h5a_mod = sys.modules.get("JSONData.tdx_hdf5_api")
                    h5a_has = bool(
                        h5a_mod is not None
                        and getattr(h5a_mod, "_SINA_MI_CACHE", None)
                    )
                    cls_has = bool(
                        getattr(sina_cls, "_MEM_CACHE", None)
                        or getattr(sina_cls, "_LOADING_ST", None)
                    )
                    is_mock_or_non_type = not isinstance(sina_cls, type)
                    if is_mock_or_non_type or cls_has or h5a_has:
                        sina_cls(readonly=True).clear_unified_cache(force_gc=True)
                        details["sina_cache"] = "cleared"
            except Exception:
                pass

    if include_tdx_static:
        tdd_mod = sys.modules.get("JSONData.tdx_data_Day")
        if tdd_mod is not None:
            try:
                clear_fn = getattr(tdd_mod, "clear_tdx_static_memory_cache", None)
                if callable(clear_fn):
                    cache_obj = getattr(tdd_mod, "_TDX_STATIC_MEMORY_CACHE", None)
                    if (not isinstance(cache_obj, dict)) or bool(cache_obj) or not hasattr(clear_fn, "__code__"):
                        clear_fn()
                        details["tdx_static"] = "cleared"
            except Exception:
                pass

    if include_codec:
        sc_mod = sys.modules.get("ats.snapshot_codec")
        if sc_mod is not None:
            try:
                clear_fn = getattr(sc_mod, "clear_module_caches", None)
                if callable(clear_fn):
                    details["codec_caches"] = int(clear_fn() or 0)
            except Exception:
                pass

    if include_hot_pool:
        hp_mod = sys.modules.get("ats.fusion.hot_pool")
        if hp_mod is not None:
            try:
                clear_fn = getattr(hp_mod, "clear_loaded_hot_pool_cache", None)
                if callable(clear_fn):
                    details["hot_pool"] = int(clear_fn() or 0)
            except Exception:
                pass

    mr_mod = sys.modules.get("ats.market_regime_and_trap_evaluator")
    if mr_mod is not None:
        try:
            clear_ohlc = getattr(mr_mod, "clear_minute_ohlc_cache", None)
            if callable(clear_ohlc):
                n_ohlc = int(clear_ohlc() or 0)
                if n_ohlc > 0:
                    details["minute_ohlc"] = n_ohlc
        except Exception:
            pass

    return details






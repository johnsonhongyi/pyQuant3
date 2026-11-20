# -*- coding: utf-8 -*-
"""
run_ipo_detector.py
-------------------
新股次新股超短检测工具独立启动器 (SBC 极限 10日 VWAP 预判与异动引擎)
- 独立进程运行：与 ATS 主系统彻底解耦，不拖累 ATS 主界面刷新与交易；
- 独立持久化：config/ipo_detector_layout.json 集中保存监控池与窗口位置；
- 父进程孤儿守护：检测 ATS_MAIN_PID，父进程退出后自动持久化并安全退出。
"""

import sys
import os
import time
import signal
import atexit
import multiprocessing
import argparse
from typing import Optional

if __name__ == "__main__":
    multiprocessing.freeze_support()

# 确保工作区根目录在 Python 路径中
try:
    from sys_utils import get_app_root, setup_qt_clean_environment
    current_dir = get_app_root()
    setup_qt_clean_environment()
except Exception:
    current_dir = os.path.dirname(os.path.abspath(__file__))

if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QTimer
from ats.ui.ipo_subnew_detector_dialog import IPOSubnewDetectorDialog
from sys_utils import ensure_backend_tk_running

# 全局屏蔽非致命的 SettingWithCopyWarning 与内存碎片 PerformanceWarning 刷屏提示
try:
    import warnings
    import pandas as pd
    pd.options.mode.chained_assignment = None
    if hasattr(pd, 'errors') and hasattr(pd.errors, 'PerformanceWarning'):
        warnings.filterwarnings('ignore', category=pd.errors.PerformanceWarning)
    warnings.filterwarnings('ignore', message='.*DataFrame is highly fragmented.*')
    warnings.filterwarnings('ignore', message='.*A value is trying to be set on a copy of a slice from a DataFrame.*')
except Exception:
    pass


_active_window = None

def quit_and_save_detector():
    """安全退出并集中持久化检测工具窗口 (对齐 run_sbc.quit_and_save_all_sbc_windows)"""
    global _active_window
    if _active_window:
        try:
            _active_window.save_persisted_state()
            _active_window.close()
        except Exception:
            pass


def main():
    global _active_window
    parser = argparse.ArgumentParser(
        description="新股次新股超短检测工具（独立窗口模式）",
        epilog=(
            "示例: python run_ipo_detector.py\n"
            "      python run_ipo_detector.py --code 301689\n"
            "      python run_ats.py --ipo-detector --code 301689"
        ),
    )
    parser.add_argument(
        "--ipo-detector", "--subnew-detector", "--ipo", "--subnew",
        dest="standalone", action="store_true", help="单独启动新股次新检测器，不启动 ATS 主界面",
    )
    parser.add_argument("--code", "-c", dest="code", help="启动时预选的 6 位股票代码")
    parser.add_argument("stock_code", nargs="?", help="可选的 6 位股票代码（兼容位置参数）")
    args = parser.parse_args(sys.argv[1:])
    initial_code = args.code or args.stock_code

    os.environ["ATS_IS_IPO_DETECTOR_PROCESS"] = "1"
    _keep_alive_timer = None

    # 自动检查并后台静默拉起主 Tk 行情进程
    try:
        ensure_backend_tk_running()
    except Exception as e:
        print(f"[IPO Detector] 检查行情服务警告: {e}")

    # 子模式标记与 --code 已由本启动器解析，避免 Qt 把 ATS 专用参数当作未知选项。
    app = QApplication.instance() or QApplication([sys.argv[0]])
    # Docking leaves a tool handle instead of a primary top-level window.
    app.setQuitOnLastWindowClosed(False)

    window = IPOSubnewDetectorDialog(initial_code=initial_code)
    _active_window = window
    window.show()

    # 退出集中持久化双重保险
    def _on_exit():
        try:
            if hasattr(_keep_alive_timer, "stop") and _keep_alive_timer.isActive():
                _keep_alive_timer.stop()
        except Exception:
            pass
        try:
            window.save_persisted_state()
        except Exception:
            pass

    def _on_window_closed(*args):
        try:
            if hasattr(_keep_alive_timer, "stop") and _keep_alive_timer.isActive():
                _keep_alive_timer.stop()
        except Exception:
            pass
        _on_exit()
        app_inst = QApplication.instance()
        if app_inst:
            app_inst.quit()

    window.destroyed.connect(_on_window_closed)
    app.aboutToQuit.connect(_on_exit)
    atexit.register(_on_exit)

    # 孤儿进程自动守护 (P0)：若通过 ATS 调起，检测父进程 PID 是否存活
    parent_pid_str = os.environ.get("ATS_MAIN_PID")
    _parent_pid = int(parent_pid_str) if (parent_pid_str and parent_pid_str.isdigit()) else None

    def _on_orphan_check():
        if _parent_pid:
            try:
                if sys.platform == "win32":
                    import ctypes
                    kernel32 = ctypes.windll.kernel32
                    SYNCHRONIZE = 0x00100000
                    h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, _parent_pid)
                    if h_proc:
                        kernel32.CloseHandle(h_proc)
                    else:
                        print(f"\n[IPO Detector] 探针检测到 ATS 父进程 (PID={_parent_pid}) 已关闭，自动保存并退出...")
                        window.save_persisted_state()
                        app_inst = QApplication.instance()
                        if app_inst:
                            app_inst.quit()
                else:
                    os.kill(_parent_pid, 0)
            except Exception:
                print(f"\n[IPO Detector] ATS 父进程已终止，自动安全保存并退出...")
                window.save_persisted_state()
                app_inst = QApplication.instance()
                if app_inst:
                    app_inst.quit()

    _keep_alive_timer = QTimer()
    _keep_alive_timer.timeout.connect(_on_orphan_check)
    _keep_alive_timer.start(500)

    exit_code = 0
    try:
        exit_code = app.exec()
    except KeyboardInterrupt:
        print("\n[IPO Detector] 捕获键盘中断，已安全退出。")
        _on_exit()
        exit_code = 0
    except (SystemExit, BaseException) as e:
        _on_exit()
        exit_code = e.code if isinstance(e, SystemExit) and isinstance(e.code, int) else 0

    sys.exit(exit_code)


if __name__ == "__main__":
    main()

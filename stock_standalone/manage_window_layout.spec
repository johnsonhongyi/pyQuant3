# -*- mode: python ; coding: utf-8 -*-
import os
import glob
import a_trade_calendar

_trade_cal_csv = os.path.join(os.path.dirname(a_trade_calendar.__file__), "a_trade_calendar.csv")

block_cipher = None

# --- 关键：定义需要剔除的冗余库和 DLL 关键词 ---
# 这些库通常是 PyQt6 自动带入但金融监控工具很少用到的，剔除它们能有效降低启动负载
trash_list = [
    'Qt6WebEngineCore', 'Qt6WebEngineWidgets', 'Qt6Pdf', 
    'Qt6Quick', 'Qt6Qml', 'Qt6VirtualKeyboard', 
    'Qt6Multimedia', 'Qt6Bluetooth',
    'Qt6Svg', 'Qt6Sql', 'Qt6Test', 'Qt6Xml',
    'opengl32sw'
]

a = Analysis(
    ['webTools/manage_window_layout.py'],
    pathex=['.', 'stock-strategy', 'stock-strategy/tools'],
    binaries=[],
    datas=[
        ("MonitorTK.ico", "."),
        (_trade_cal_csv, "a_trade_calendar"),
        ("webTools/window_manager/window_layout_config.json", "webTools/window_manager"),
        # AI 对话只读证据限额：冻结包无源码目录，必须显式随包携带，
        # 否则 EvidenceLimits 只能退回 DEFAULTS，现场改 ini 不生效。
        ("stock-strategy/chat_evidence.ini", "."),
        ("stock-strategy/chat_evidence.ini", "stock-strategy"),
    ] + [(f, ".") for f in glob.glob("*monitordisplay_config.json")],
    hiddenimports=[
        'webTools.window_manager.core', 
        'webTools.window_manager.ui',
        'webTools.window_manager.antigravity_manager',
        'webTools.window_manager.agent_hub_ui',
        'webTools.window_manager.codex_bridge_manager',
        'webTools.window_manager.antigravity_bridge_manager',
        'webTools.window_manager.clash_traffic_analyzer',
        'webTools.window_manager.power_plan_manager',
        'webTools.window_manager.display_eco_controller',
        'webTools.window_manager.process_eco_controller',
        'webTools.window_manager.legion_thermal_controller',
        'webTools.window_manager.manager_crash_diagnostics',
        'power_mode_bridge',
        'run_desktop_strategy_bridge',
        'run_desktop_antigravity_bridge',
        'desktop_bridge_thread_output',
        'desktop_strategy_agent',
        'desktop_antigravity_agent',
        'desktop_chat',
        'desktop_chat_evidence',
        'desktop_bridge_runtime',
        'desktop_runtime',
        'desktop_model_policy',
        'desktop_engine_policy',
        'desktop_sidebar',
        'follow_ai',
        'muse_research_threads',
        'system_linkage_gateway',
        'linkage_storage',
        'sys_utils',
        'ats.persistence_lock',
        'ats.archive_policy',
        'ats.storage_archive',
        'ats.bounded_evaluation_store',
        'ats.llm.cli_paths',
        'ats.llm.path_utils',
        'ats.llm.cli_process',
        'ats.llm.windows_cli_desktop',
        'ats.llm.codex_cli_backend',
        'sqlite3',
        'screeninfo', 
        'win32gui', 
        'win32con', 
        'win32cred',
        'win32crypt',
        'PyQt6',
        'PyQt6.QtNetwork',
        'configobj',
        'JohnsonUtil.johnson_cons',
        'JohnsonUtil.LoggerFactory',
        'JohnsonUtil.commonTips',
        'sys_performance_analyzer'
    ],
    excludes=[
        'tkinter',
        '_tkinter',
        'tcl',
        'a_trade_calendar',
        'db_utils',
        'JSONData',
        'pandas',
        'numpy',
        'pyqtgraph',
        'tables',
        'h5py',
        'tushare',
        'pandas_ta',
        'talib',
        'matplotlib',
        'scipy',
        'jedi',
        'IPython',
        'notebook',
        'lxml',
        'cryptography',
        'numba',
        'llvmlite',
        'botocore',
        'boto3',
        'PyQt5',
        'PySide2',
        'PySide6'
    ],
    noarchive=False,
    optimize=1,              # 相当于 -OO，保留文档字符串
)

# --- 核心优化：强制从 binaries 和 datas 中过滤掉垃圾文件与 Windows pip 残留脏文件 ---
filtered_binaries = []
removed_binaries = []
for x in a.binaries:
    # 判定是否命中垃圾列表，或者是否属于带有波浪号 '~' 的 Windows 升级残留脏路径/文件名
    is_trash = any(bad in x[0] for bad in trash_list)
    is_dirty_temp = ('~' in x[0] or '~' in x[1])
    if is_trash or is_dirty_temp:
        removed_binaries.append(x[0])
    else:
        filtered_binaries.append(x)

filtered_datas = []
removed_datas = []
for x in a.datas:
    is_trash = any(bad in x[0] for bad in trash_list)
    is_dirty_temp = ('~' in x[0] or '~' in x[1])
    # 同时排除 botocore/data 这样庞大的 AWS 配置数据文件 (无 AWS 需求)
    is_aws_data = ('botocore' in x[0] or 'botocore' in x[1])
    if is_trash or is_dirty_temp or is_aws_data:
        removed_datas.append(x[0])
    else:
        filtered_datas.append(x)

print(f"\n[WindowLayoutManager Spec Optimizer] Filtered out {len(removed_binaries)} binary files. Examples: {removed_binaries[:10]}")
print(f"[WindowLayoutManager Spec Optimizer] Filtered out {len(removed_datas)} data files. Examples: {removed_datas[:10]}\n")

a.binaries = filtered_binaries
a.datas = filtered_datas

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='manage_window_layout',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="MonitorTK32.ico",
)

# -*- mode: python ; coding: utf-8 -*-
import os
import runpy
import a_trade_calendar
from PyInstaller.utils.hooks import collect_submodules

spec_location = os.path.abspath(SPECPATH)
spec_dir = spec_location if os.path.isdir(spec_location) else os.path.dirname(spec_location)
linkage_key_path = runpy.run_path(
    os.path.join(spec_dir, "prepare_system_linkage_key.py")
)["ensure_linkage_key_file"](spec_dir)
csv_path = os.path.join(os.path.dirname(a_trade_calendar.__file__), "a_trade_calendar.csv")

block_cipher = None
tk_hiddenimports = collect_submodules('trading_kernel', filter=lambda name: '.tests' not in name)
os.environ['QT_API'] = 'pyqt6'

# --- 关键：定义需要剔除的冗余库和 DLL 关键词 ---
# 这些库通常是 PyQt6 自动带入但金融监控工具很少用到的，剔除它们能有效降低启动负载
trash_list = [
    'Qt6WebEngineCore', 'Qt6WebEngineWidgets', 'Qt6Pdf', 
    'Qt6Quick', 'Qt6Qml', 'Qt6VirtualKeyboard', 
    'Qt6Multimedia', 'Qt6Bluetooth', 'Qt6Network',
    'Qt6Svg', 'Qt6Sql', 'Qt6Test', 'Qt6Xml'
]

a = Analysis(
    ['instock_MonitorTK.py'],
    pathex=[],
    binaries=[],
    datas=[(csv_path, "a_trade_calendar"),
        ("MonitorTK.ico", "."),
        ("config/multi_period_help.md", "config"),
        ("config/multi_period_strategies.json", "config"),
        ("config/indicator_help_custom.json", "config"),
        ("config/vwap_trading_rules.json", "config"),
        ("config/next_day_watch_strategies.json", "config"),
        ("window_config.json", "."),
        ("scale2_window_config.json", "."),
        ("monitor_category_list.json", "."),
        ("visualizer_layout.json", "."),
        ("voice_alert_config.json", "."),
        ("macro_trends.json", "."),
        ("display_cols.json", "."),
        ("intraday_pattern_config.json", "."),
        ("datacsv/search_history.json", "."),
        ("datacsv/minute_kline_viewer_history.json", "."),
        ("JSONData/stock_codes.conf", "JSONData"),
        ("JSONData/count.ini", "JSONData"),
        ("JohnsonUtil/global.ini", "JohnsonUtil"),
        (linkage_key_path, "."),
        ("JohnsonUtil/wencai/同花顺板块行业.xlsx", "JohnsonUtil/wencai"),
        ("strategy_config.json", "."),
        ("webTools/window_manager/window_layout_config.json", "webTools/window_manager"),
         ],
    hiddenimports=['a_trade_calendar','JSONData.sina_data','JSONData.tdx_hdf5_api',  'JSONData.realdatajson',
                    'JSONData.wencaiData',  'JSONData.tdxbk', 'pandas','JohnsonUtil.johnson_cons', 'configobj',
                    'numpy', 'tushare',  'pandas_ta','talib.stream', 'talib.abstract', 'sys_performance_analyzer', 'ats.archive_policy', 'ats.bounded_evaluation_store',
                    'ats.storage_archive', 'tools.db_hygiene_and_settlement', 'ats.unified_signal_ledger', 'ats.resonance_funnel', 'ats.signal_convergence_hub', 'ats.ui.unified_ledger_tab', 'ats.fusion.market_tide', 'ats.fusion.tide_discovery', 'ats.ui.market_tide_dialog', 'ats.ui.market_tide_multiday', 'ats.ui.market_tide_stock_catch', 'zstandard', 'ramdisk_governor', 'power_mode_bridge', 'ats.fusion.shadow_compression'] + tk_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['PyQt5', 'PySide2', 'PySide6'],
    noarchive=False,
    optimize=1,              # 相当于 -OO，移除文档字符串和断言  optimize=1：移除 assert 语句，但保留文档字符串，这样 NumPy 就能正常运行。
)

# --- 核心优化：强制从 binaries 和 datas 中过滤掉垃圾文件 ---
a.binaries = [x for x in a.binaries if not any(bad in x[0] for bad in trash_list)
              and '~' not in x[0] and '~' not in x[1]]
a.datas = [x for x in a.datas if not any(bad in x[0] for bad in trash_list)]
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='instock_MonitorTK',
    manifest='instock_MonitorTK.manifest',  # PerMonitorV2 dpi aware at load
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="MonitorTK32.ico",    # ✅ 加这一行
)
#   icon="MonitorTK32.ico",    # ✅ 加这一行

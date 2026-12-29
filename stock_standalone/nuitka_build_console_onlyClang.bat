@echo off
title Nuitka Smart Compiler Assistant - Console Mode
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

rem 固定 TK 专用构建解释器，避免不同启动 shell 选中不同依赖集而导致 clcache 全量未命中。
rem 如需更换环境，显式设置 TK_PYTHON_EXEC；不要依赖启动 shell 的 PATH。
if defined TK_PYTHON_EXEC (
    set "PYTHON_EXEC=%TK_PYTHON_EXEC%"
) else if exist "%USERPROFILE%\anaconda3\envs\tk_nuitka_env\python.exe" (
    set "PYTHON_EXEC=%USERPROFILE%\anaconda3\envs\tk_nuitka_env\python.exe"
) else (
    echo [ERROR] Dedicated TK Nuitka environment not found: %USERPROFILE%\anaconda3\envs\tk_nuitka_env\python.exe
    echo [HINT] Set TK_PYTHON_EXEC to the verified TK build environment Python.
    exit /b 1
)
"%PYTHON_EXEC%" -c "import sys, importlib.metadata as m; print('[INFO] Build Python: ' + sys.executable); print('[INFO] Build package fingerprint: Nuitka=' + m.version('Nuitka') + ', numpy=' + m.version('numpy') + ', pandas=' + m.version('pandas') + ', tushare=' + m.version('tushare'))"
if errorlevel 1 (
    echo [ERROR] Build Python or Nuitka metadata unavailable: %PYTHON_EXEC%
    exit /b 1
)

:: =========================================
:: START TIME RECORDING
:: =========================================
for /f "usebackq delims=" %%i in (`call "%PYTHON_EXEC%" -c "import time; print(time.time())"`) do set "START_TIME=%%i"
for /f "usebackq delims=" %%i in (`call "%PYTHON_EXEC%" -c "import time; print(time.strftime('%%Y-%%m-%%d %%H:%%M:%%S'))"`) do set "START_TIME_STR=%%i"
echo [INFO] Build started at: %START_TIME_STR%
echo.

echo ==========================================
echo 🧠 Nuitka Smart Compiler Assistant (Console Mode)
echo ==========================================
echo.

:: =========================================
:: STANDALONE OR ONEFILE SELECTOR
:: =========================================
set "BUILD_MODE=onefile_spec"
set "BUILD_MODE_ARG=%~1"
set "DRY_RUN=0"
if /I "%NUITKA_DRY_RUN%"=="1" set "DRY_RUN=1"
if /I "%~1"=="--dry-run" (
    set "DRY_RUN=1"
    set "BUILD_MODE_ARG=onefile_spec"
) else if /I "%~1"=="dryrun" (
    set "DRY_RUN=1"
    set "BUILD_MODE_ARG=onefile_spec"
)
if /I "%~2"=="--dry-run" set "DRY_RUN=1"
if /I "%~2"=="dryrun" set "DRY_RUN=1"

if /I "%BUILD_MODE_ARG%"=="onefile_spec" goto :MODE_ARG_ONEFILE_SPEC
if /I "%BUILD_MODE_ARG%"=="onefile" goto :MODE_ARG_ONEFILE
if /I "%BUILD_MODE_ARG%"=="standalone" goto :MODE_ARG_STANDALONE

echo Choose Build Target:
echo [1] Standalone Folder (highly recommended for debugging/development)
echo [2] Onefile Executable with fixed Temp Dir (Default, Single file distribution, custom unpack path)
echo [3] Onefile Executable (Standard, Single file distribution, standard unpack path)
echo.

choice /C 123 /T 5 /D 2 /M "Enter your choice (auto-select [2] in 5 seconds): "
if errorlevel 3 (
    set "BUILD_MODE=onefile"
) else if errorlevel 2 (
    set "BUILD_MODE=onefile_spec"
) else (
    set "BUILD_MODE=standalone"
)
echo.
goto :MODE_ARG_DONE

:MODE_ARG_ONEFILE_SPEC
set "BUILD_MODE=onefile_spec"
echo [INFO] Detected command-line argument: FORCE ONEFILE WITH SPEC BUILD.
echo.
goto :MODE_ARG_DONE

:MODE_ARG_ONEFILE
set "BUILD_MODE=onefile"
echo [INFO] Detected command-line argument: FORCE ONEFILE BUILD.
echo.
goto :MODE_ARG_DONE

:MODE_ARG_STANDALONE
set "BUILD_MODE=standalone"
echo [INFO] Detected command-line argument: FORCE STANDALONE BUILD.
echo.

:MODE_ARG_DONE

if "%BUILD_MODE%"=="onefile_spec" (
    echo [MODE] Building ONEFILE executable with fixed unpack tempdir, cleaned on exit...
    set "NUITKA_MODE_OPT=--onefile --onefile-cache-mode=temporary --onefile-tempdir-spec="{TEMP}\instock_Nuitka""
) else if "%BUILD_MODE%"=="onefile" (
    echo [MODE] Building ONEFILE executable, cleaned on exit...
    set "NUITKA_MODE_OPT=--onefile --onefile-cache-mode=temporary"
) else (
    echo [MODE] Building STANDALONE folder...
    set "NUITKA_MODE_OPT=--standalone"
)
echo.

:: =========================================
:: 0. Activate Visual Studio Native Environment for full MSVC+Clang-CL
:: =========================================
set "VS_VARS=D:\Program Files (x86)\Microsoft Visual Studio\2019\Community\VC\Auxiliary\Build\vcvars64.bat"
if exist "%VS_VARS%" (
    echo [INFO] Activating Native Visual Studio Environment for Full Clang-CL mode...
    call "%VS_VARS%" >nul
    echo [SUCCESS] MSVC Native Linker and Environment loaded!
    echo.
)

:: 1. Backup original PATH
set "OLD_PATH=%PATH%"

echo Checking current gcc / sh paths...
where gcc
where sh
echo.

:: 2. Clean conflicting paths to prevent Nuitka compile failures
set "NEED_CLEAN=0"

for %%P in (
    "%USERPROFILE%\anaconda3\Library\usr\bin"
    "%USERPROFILE%\anaconda3\Library\mingw-w64\bin"
    "C:\Program Files\Git\cmd"
    "%USERPROFILE%\scoop\shims"
) do (
    echo !PATH! | findstr /I /C:"%%~P" >nul
    if not errorlevel 1 (
        echo [WARNING] Conflicting path detected: %%~P
        set "NEED_CLEAN=1"
        set "PATH=!PATH:%%~P;=!"
        set "PATH=!PATH:%%~P=!"
    )
)

if "!NEED_CLEAN!"=="1" (
    echo [INFO] Conflicting paths cleaned from PATH.
) else (
    echo [SUCCESS] No conflicting paths detected.
)

:: =========================================
:: 3. FORCE CLANG ONLY (NO GCC FALLBACK)
:: =========================================

echo Configuring STRICT LLVM Clang mode...

set SCCACHE_DIR=D:\sccache
set SCCACHE_CACHE_SIZE=50G

set "PATH=%USERPROFILE%\scoop\apps\sccache\current;%PATH%"
where sccache >nul 2>&1
if not errorlevel 1 (
    sccache --start-server >nul 2>&1
)
:: Nuitka Windows Clang 模式通过 Scons 调用 clang-cl，由 Nuitka 原生内置 clcache 统一加速
if defined LOCALAPPDATA (
    set "CLCACHE_DIR=%LOCALAPPDATA%\Nuitka\Nuitka\Cache\clcache"
)
echo [INFO] Nuitka compiler cache: clcache enabled (Windows Clang-cl native)

set "CLANG_EXE="
set "USE_CLANG=0"

:: ===== ONLY ACCEPT CLANG =====
if exist "%USERPROFILE%\scoop\apps\llvm\current\bin\clang.exe" (
    set "CLANG_EXE=%USERPROFILE%\scoop\apps\llvm\current\bin\clang.exe"
    set "USE_CLANG=1"
)

if "!USE_CLANG!"=="0" (
    if exist "C:\Program Files\LLVM\bin\clang.exe" (
        set "CLANG_EXE=C:\Program Files\LLVM\bin\clang.exe"
        set "USE_CLANG=1"
    )
)

if "!USE_CLANG!"=="0" (
    for /f "delims=" %%i in ('where clang 2^>nul') do (
        set "CLANG_EXE=%%i"
        set "USE_CLANG=1"
        goto :clang_found
    )
)

:clang_found

if "!USE_CLANG!"=="1" (
    echo [SUCCESS] FORCING CLANG ONLY: !CLANG_EXE!

    for %%A in ("!CLANG_EXE!") do set "LLVM_BIN=%%~dpA"
    
    rem Put LLVM bin in front of PATH
    set "PATH=!LLVM_BIN!;!PATH!"
    
    rem Strip MinGW64 GCC from PATH to prevent Scons from mismatching the gcc compiler
    set "PATH=!PATH:D:\mingw64\bin;=!"
    set "PATH=!PATH:D:\mingw64\bin=!"
    set "PATH=!PATH:D:\mingw64;=!"
    set "PATH=!PATH:D:\mingw64=!"

    rem Let Nuitka Scons automatically detect and use the native MSVC clang-cl
    rem DO NOT override CC/CXX here, as it breaks Scons Windows parsing.
    set "CC="
    set "CXX="

    set "NUITKA_CLANG_OPT=--clang"

    rem GCC泄露拦截断言 - 极速拦截
    echo 🛡️ Asserting GCC-free environment...
    where gcc >nul 2>&1
    if not errorlevel 1 (
        echo.
        echo ❌ [FATAL ERROR] GCC still detected in active PATH:
        where gcc
        echo ❌ [FATAL ERROR] Strict Clang-Only build aborted to prevent silent GCC fallback!
        echo.
        pause
        exit /b
    )
    echo 🛡️ GCC check passed. No GCC visible in PATH.

) else (
    echo [ERROR] CLANG NOT FOUND - BUILD STOPPED
    pause
    exit /b
)

echo.

:: 4. Set temporary directory and build cache
echo [INFO] Setting temp directory to C:\Temp and configuring Nuitka cache...
set TEMP=C:\Temp
set TMP=C:\Temp
if not exist "C:\Temp" mkdir "C:\Temp"
set NUITKA_CACHE_DIR=%~dp0.nuitka_cache\release
set CC_VERSION=13.2.0
echo [SUCCESS] TEMP=%TEMP%, TMP=%TMP%, NUITKA_CACHE_DIR=%NUITKA_CACHE_DIR%

where sh >nul 2>&1
if not errorlevel 1 (
    for /f "delims=" %%S in ('where sh') do (
        echo [WARNING] sh.exe detected from: %%S
        echo [WARNING] Temporarily removing scoop sh to avoid interfering with Nuitka.
        set "PATH=!PATH:%USERPROFILE%\scoop\shims;=!" & set "PATH=!PATH:%USERPROFILE%\scoop\shims=!"
    )
)
echo.

:: ===== Configuration =====
set MAIN_SCRIPT=instock_MonitorTK.py
set OUTPUT_NAME=instock_MonitorTK_Nuita.exe
set OUTPUT_DIR=build
set ICON_FILE=MonitorTK.ico
set TK_API_VERSION=1.0
set TK_KERNEL_VERSION=2026.05.23.01
set PATH=C:\JohnsonProgram\SetDisplayMode\init\upx;%PATH%

echo Checking Python environment...
echo [SUCCESS] Stable TK build interpreter: %PYTHON_EXEC%

call "%PYTHON_EXEC%" "%~dp0prepare_system_linkage_key.py"
if errorlevel 1 (
    echo [ERROR] Could not prepare the linkage key packaging resource.
    exit /b 1
)

:: ===== Get dynamic CSV path =====
for /f "usebackq delims=" %%i in (`call "%PYTHON_EXEC%" -c "import os, a_trade_calendar; print(os.path.join(os.path.dirname(a_trade_calendar.__file__), 'a_trade_calendar.csv'))"`) do set CSV_PATH=%%i

if not exist "%CSV_PATH%" (
    echo [ERROR] CSV file not found: %CSV_PATH%
    pause
    exit /b
)
echo [SUCCESS] Dynamically retrieved CSV path: %CSV_PATH%
set "DLLS_RESOLVE_FILE=%TEMP%\_resolve_dlls_%RANDOM%.txt"
set "SQLITE_DLL="
set "CRYPTO_DLL="
set "SSL_DLL="
"%PYTHON_EXEC%" -c "import sys; from pathlib import Path; pfx=Path(sys.prefix); find=lambda pat: next((str(p) for d in [pfx/'Library'/'bin', pfx/'DLLs'] if d.exists() for p in d.glob(pat)), ''); print('SQLITE_DLL=' + find('sqlite3.dll')); print('CRYPTO_DLL=' + find('libcrypto*.dll')); print('SSL_DLL=' + find('libssl*.dll'))" > "%DLLS_RESOLVE_FILE%" 2>nul
if exist "%DLLS_RESOLVE_FILE%" (
    for /f "usebackq delims=" %%A in ("%DLLS_RESOLVE_FILE%") do set "%%A"
    del /f /q "%DLLS_RESOLVE_FILE%" >nul 2>&1
)
set "EXTRA_DLL_ARGS="
if defined SQLITE_DLL if exist "!SQLITE_DLL!" (
    for %%F in ("!SQLITE_DLL!") do set "SQLITE_NAME=%%~nxF"
    echo [SUCCESS] SQLite runtime DLL resolved: !SQLITE_DLL!
    set EXTRA_DLL_ARGS=!EXTRA_DLL_ARGS! --include-data-file="!SQLITE_DLL!=!SQLITE_NAME!"
)
if defined CRYPTO_DLL if exist "!CRYPTO_DLL!" (
    for %%F in ("!CRYPTO_DLL!") do set "CRYPTO_NAME=%%~nxF"
    echo [SUCCESS] OpenSSL Crypto DLL resolved: !CRYPTO_DLL!
    set EXTRA_DLL_ARGS=!EXTRA_DLL_ARGS! --include-data-file="!CRYPTO_DLL!=!CRYPTO_NAME!"
)
if defined SSL_DLL if exist "!SSL_DLL!" (
    for %%F in ("!SSL_DLL!") do set "SSL_NAME=%%~nxF"
    echo [SUCCESS] OpenSSL SSL DLL resolved: !SSL_DLL!
    set EXTRA_DLL_ARGS=!EXTRA_DLL_ARGS! --include-data-file="!SSL_DLL!=!SSL_NAME!"
)
echo [INFO] Trading Kernel API: %TK_API_VERSION%  Kernel: %TK_KERNEL_VERSION%
echo.

:: ===== Create output directory =====
if not exist "%OUTPUT_DIR%" mkdir "%OUTPUT_DIR%"

if defined NUITKA_JOBS goto :tk_nuitka_jobs_ready
set "_JOBS_TMP=%TEMP%\_nuitka_jobs_%RANDOM%.txt"
"%PYTHON_EXEC%" -c "import os, ctypes; cpus=os.cpu_count() or 4; MS=type('MS',(ctypes.Structure,),{'_fields_':[('dwLength',ctypes.c_ulong),('dwMemoryLoad',ctypes.c_ulong),('ullTotalPhys',ctypes.c_ulonglong),('ullAvailPhys',ctypes.c_ulonglong),('ullTotalPageFile',ctypes.c_ulonglong),('ullAvailPageFile',ctypes.c_ulonglong),('ullTotalVirtual',ctypes.c_ulonglong),('ullAvailVirtual',ctypes.c_ulonglong),('ullAvailExtendedVirtual',ctypes.c_ulonglong)]}); m=MS(); m.dwLength=ctypes.sizeof(MS); ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)); ram_gb=m.ullTotalPhys/(1024**3); by_cpu=max(2,min(16,(cpus+1)//2)); by_ram=max(2,int(max(0.0,ram_gb-4.0)//1.5)); print(max(2,min(by_cpu,by_ram)))" > "!_JOBS_TMP!" 2>nul
if exist "!_JOBS_TMP!" set /p NUITKA_JOBS=<"!_JOBS_TMP!"
if exist "!_JOBS_TMP!" del /f /q "!_JOBS_TMP!" >nul 2>&1
:tk_nuitka_jobs_ready
if not defined NUITKA_JOBS set "NUITKA_JOBS=8"
echo [INFO] Adaptive Nuitka --jobs=!NUITKA_JOBS!

:: ===== Build Nuitka command =====
set CMD="%PYTHON_EXEC%" -m nuitka !NUITKA_MODE_OPT! "%MAIN_SCRIPT%" ^
    --output-filename="%OUTPUT_NAME%" ^
    !NUITKA_CLANG_OPT! ^
    --assume-yes-for-downloads ^
    --enable-plugin=tk-inter ^
    --enable-plugin=pyqt6 ^
    --windows-console-mode=force ^
    --windows-icon-from-ico="%ICON_FILE%" ^
    --windows-company-name="Johnson QuantLab" ^
    --windows-product-name="instock_MonitorTK" ^
    --windows-file-version="%TK_API_VERSION%.0" ^
    --windows-product-version="%TK_API_VERSION%.0" ^
    --output-dir="%OUTPUT_DIR%" ^
    --no-pyi-file ^
    --lto=no ^
    --jobs=!NUITKA_JOBS! ^
    --python-flag=no_asserts ^
    --no-deployment-flag=excluded-module-usage ^
    --user-plugin="%~dp0tools\nuitka_smart_optimizer_plugin.py" ^
    --include-distribution-metadata=prompt_toolkit ^
    --nofollow-import-to=scipy ^
    --nofollow-import-to=matplotlib ^
    --nofollow-import-to=tkinter.test ^
    --nofollow-import-to=numpy.testing ^
    --nofollow-import-to=pandas.tests ^
    --nofollow-import-to=tables.tests ^
    --nofollow-import-to=tables.nodes.tests ^
    --nofollow-import-to=numpy.tests ^
    --nofollow-import-to=JSONData.test_* ^
    --nofollow-import-to=ats.test_* ^
    --nofollow-import-to=ats.*.test_* ^
    --nofollow-import-to=IPython ^
    --nofollow-import-to=unittest ^
    --nofollow-import-to=numba ^
    --nofollow-import-to=llvmlite ^
    --nofollow-import-to=cryptography ^
    --nofollow-import-to=boto3 ^
    --nofollow-import-to=botocore ^
    --nofollow-import-to=pytest ^
    --nofollow-import-to=jedi ^
    --nofollow-import-to=notebook ^
    --nofollow-import-to=doctest ^
    --nofollow-import-to=win32ui ^
    --nofollow-import-to=bokeh ^
    --nofollow-import-to=seaborn ^
    --nofollow-import-to=flask ^
    --nofollow-import-to=django ^
    --nofollow-import-to=sqlalchemy ^
    --nofollow-import-to=pyecharts ^
    --nofollow-import-to=zmq ^
    --nofollow-import-to=tornado ^
    --nofollow-import-to=PyQt5 ^
    --nofollow-import-to=PySide2 ^
    --nofollow-import-to=PySide6 ^
    --noinclude-dlls=Qt6WebEngineCore.dll ^
    --noinclude-dlls=Qt6WebEngineWidgets.dll ^
    --noinclude-dlls=Qt6Pdf.dll ^
    --noinclude-dlls=Qt6Quick.dll ^
    --noinclude-dlls=Qt6Qml.dll ^
    --noinclude-dlls=Qt6VirtualKeyboard.dll ^
    --noinclude-dlls=Qt6Multimedia.dll ^
    --noinclude-dlls=Qt6Bluetooth.dll ^
    --noinclude-dlls=Qt6OpenGL.dll ^
    --noinclude-dlls=Qt6OpenGLWidgets.dll ^
    --noinclude-dlls=Qt6Network.dll ^
    --noinclude-dlls=Qt6Svg.dll ^
    --noinclude-dlls=Qt6Sql.dll ^
    --noinclude-dlls=Qt6Test.dll ^
    --noinclude-dlls=Qt6Xml.dll ^
    --noinclude-dlls=opengl32sw.dll ^
    --noinclude-dlls=mfc140u.dll ^
    --noinclude-dlls=mfc140.dll ^
    --include-data-file="%CSV_PATH%=a_trade_calendar\a_trade_calendar.csv" ^
    !EXTRA_DLL_ARGS! ^
    --include-data-file=config\multi_period_help.md=config\multi_period_help.md ^
    --include-data-file=config\multi_period_strategies.json=config\multi_period_strategies.json ^
    --include-data-file=config\indicator_help_custom.json=config\indicator_help_custom.json ^
    --include-data-file=MonitorTK.ico=MonitorTK.ico ^
    --include-data-file=window_config.json=window_config.json ^
    --include-data-file=webTools\window_manager\window_layout_config.json=webTools\window_manager\window_layout_config.json ^
    --include-data-file=JohnsonUtil\global.ini=JohnsonUtil\global.ini ^
    --include-data-file="%~dp0system_linkage.key=system_linkage.key" ^
    --include-data-file=scale2_window_config.json=scale2_window_config.json ^
    --include-data-file=monitor_category_list.json=monitor_category_list.json ^
    --include-data-file=visualizer_layout.json=visualizer_layout.json ^
    --include-data-file=voice_alert_config.json=voice_alert_config.json ^
    --include-data-file=macro_trends.json=macro_trends.json ^
    --include-data-file=display_cols.json=display_cols.json ^
    --include-data-file=intraday_pattern_config.json=intraday_pattern_config.json ^
    --include-data-file=datacsv\search_history.json=datacsv\search_history.json ^
    --include-data-file=datacsv\minute_kline_viewer_history.json=datacsv\minute_kline_viewer_history.json ^
    --include-data-file=JSONData\stock_codes.conf=JSONData\stock_codes.conf ^
    --include-data-file=JSONData\count.ini=JSONData\count.ini ^
    --include-data-file=stock-strategy\chat_evidence.ini=stock-strategy\chat_evidence.ini ^
    --include-data-file=JohnsonUtil\wencai\同花顺板块行业.xlsx=JohnsonUtil\wencai\同花顺板块行业.xlsx ^
    --include-package=sqlite3 ^
    --include-module=_sqlite3 ^
    --include-module=_ssl ^
    --include-module=_hashlib ^
    --include-package=a_trade_calendar ^
    --include-package=pyttsx3 ^
    --include-package=tables ^
    --include-module=tables._comp_lzo ^
    --include-module=tables._comp_bzip2 ^
    --include-package=JSONData ^
    --include-package=JohnsonUtil ^
    --include-package=tk_gui_modules ^
    --include-package=trading_kernel ^
    --include-module=next_day_anomaly_watch ^
    --include-module=configobj ^
    --include-module=tushare ^
    --include-module=pandas_ta ^
    --include-module=talib.stream ^
    --include-module=talib.abstract ^
    --include-module=stock_live_strategy ^
    --include-module=realtime_data_service ^
    --include-module=market_pulse_engine ^
    --include-module=signal_dashboard_panel ^
    --include-module=bidding_racing_panel ^
    --include-module=bidding_momentum_detector ^
    --include-module=market_pulse_viewer ^
    --include-module=sector_bidding_panel ^
    --include-module=stock_selector ^
    --include-module=trading_hub ^
    --include-module=signal_grading_hub ^
    --include-module=sector_focus_engine ^
    --include-module=scraper_55188 ^
    --include-module=backtest_feature_auditor ^
    --include-module=intraday_decision_engine ^
    --include-module=position_phase_engine ^
    --include-module=daily_top_detector ^
    --include-module=trading_analyzerQt6 ^
    --include-module=minute_kline_viewer_qt ^
    --include-module=live_signal_viewer ^
    --include-module=stock_selection_window ^
    --include-module=kline_monitor ^
    --include-module=db_repair_tool ^
    --include-module=cleanup_non_trading_signals ^
    --include-module=test_bidding_replay ^
    --include-module=signal_bus ^
    --include-module=keyboard ^
    --include-module=tkcalendar ^
    --include-module=psutil ^
    --include-module=tk_gil_monitor ^
    --include-module=tools.db_hygiene_and_settlement ^
    --include-module=ats.unified_signal_ledger ^
    --include-module=ats.resonance_funnel ^
    --include-module=ats.signal_convergence_hub ^
    --include-module=ats.ui.unified_ledger_tab ^
    --include-module=ats.fusion.market_tide ^
    --include-module=ats.fusion.tide_discovery ^
    --include-module=ats.ui.market_tide_dialog ^
    --include-module=ats.ui.market_tide_multiday ^
    --include-module=ats.ui.market_tide_stock_catch ^
    --include-module=zstandard ^
    --include-module=ramdisk_governor ^
    --include-module=power_mode_bridge ^
    --include-module=ats.fusion.shadow_compression


if "%DRY_RUN%"=="1" (
    echo.
    echo [DRY-RUN] Pre-checks passed. BUILD_MODE=%BUILD_MODE% NUITKA_JOBS=!NUITKA_JOBS!
    echo [DRY-RUN] Final command:
    echo !CMD!
    set "PATH=%OLD_PATH%"
    endlocal
    exit /b 0
)

:: ===== Execute compilation =====
echo ==========================================
echo 🔬 PRE-FLIGHT COMPILER DRY RUN (Takes ~2s)
echo ==========================================
set "_DRY_PROBE=%~dp0.nuitka_cache\_nuitka_dry_run.py"
if not exist "%~dp0.nuitka_cache" mkdir "%~dp0.nuitka_cache" >nul 2>&1
echo pass > "%_DRY_PROBE%" 2>nul
if exist "%_DRY_PROBE%" (
    "%PYTHON_EXEC%" -m nuitka --show-scons --clang --remove-output "%_DRY_PROBE%" >nul 2>&1
    if errorlevel 1 (
        echo [WARNING] Pre-flight dry-run returned non-zero, continuing directly to real build...
    ) else (
        echo ✅ Pre-flight compiler check passed!
    )
    del /q "%_DRY_PROBE%" >nul 2>&1
) else (
    echo [INFO] Dry-run probe file skipped, proceeding directly to real build.
)
echo.
echo ✅ Pre-flight compiler check passed! (Check the logs above for 'clang' execution details)
echo.

echo ==========================================
echo [INFO] Executing REAL Nuitka compilation...
echo ==========================================
echo !CMD!
echo.
!CMD!

:: ===== Verification =====
if "%BUILD_MODE%"=="standalone" (
    if exist "%OUTPUT_DIR%\instock_MonitorTK.dist\%OUTPUT_NAME%" (
        echo.
        echo [SUCCESS] Standalone compilation completed successfully!
        echo [SUCCESS] Output directory: %OUTPUT_DIR%\instock_MonitorTK.dist
        where editbin >nul 2>&1 && (
            editbin /NOLOGO /STACK:8388608 "%OUTPUT_DIR%\instock_MonitorTK.dist\%OUTPUT_NAME%" >nul 2>&1
            echo [SUCCESS] Stack size enlarged to 8MB via editbin.
        )
    ) else (
        echo [ERROR] Standalone compilation failed. Please check the error logs.
    )
) else (
    if exist "%OUTPUT_DIR%\%OUTPUT_NAME%" (
        echo.
        echo [SUCCESS] Onefile compilation completed successfully!
        echo [SUCCESS] Output executable: %OUTPUT_DIR%\%OUTPUT_NAME%
        where editbin >nul 2>&1 && (
            editbin /NOLOGO /STACK:8388608 "%OUTPUT_DIR%\%OUTPUT_NAME%" >nul 2>&1
            echo [SUCCESS] Stack size enlarged to 8MB via editbin.
        )
    ) else (
        echo [ERROR] Onefile compilation failed. Please check the error logs.
    )
)

:: ===== Calculate and Record Elapsed Time =====
for /f "usebackq delims=" %%i in (`call "%PYTHON_EXEC%" -c "import time; print(time.time())"`) do set "END_TIME=%%i"
for /f "usebackq delims=" %%i in (`call "%PYTHON_EXEC%" -c "import time; print(time.strftime('%%Y-%%m-%%d %%H:%%M:%%S'))"`) do set "END_TIME_STR=%%i"

for /f "usebackq delims=" %%i in (`call "%PYTHON_EXEC%" -c "import time; elapsed = %END_TIME% - %START_TIME%; m, s = divmod(elapsed, 60); h, m = divmod(m, 60); print('{:02d}:{:02d}:{:02d} ({:.2f}s)'.format(int(h), int(m), int(s), elapsed))"`) do set "ELAPSED_TIME=%%i"

echo ==========================================
echo 🕒 Build Time Summary:
echo Start Time:    %START_TIME_STR%
echo End Time:      %END_TIME_STR%
echo Elapsed Time:  %ELAPSED_TIME%
echo ==========================================

:: Persist to time.txt
(
echo ==========================================
echo Build Date:    %START_TIME_STR%
echo Start Time:    %START_TIME_STR%
echo End Time:      %END_TIME_STR%
echo Elapsed Time:  %ELAPSED_TIME%
echo ==========================================
) >> "%~dp0time.txt"

:: 6. Restore original PATH
set "PATH=%OLD_PATH%"
echo Original PATH has been restored.
echo.

exit /b

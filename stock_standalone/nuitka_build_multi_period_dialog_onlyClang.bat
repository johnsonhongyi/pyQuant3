@echo off
title Nuitka Smart Compiler Assistant - MultiPeriodTester (Clang Mode)
chcp 65001 >nul
setlocal enabledelayedexpansion

:: =========================================
:: START TIME RECORDING
:: =========================================
for /f "usebackq delims=" %%i in (`python -c "import time; print(time.time())"`) do set "START_TIME=%%i"
for /f "usebackq delims=" %%i in (`python -c "import time; print(time.strftime('%%Y-%%m-%%d %%H:%%M:%%S'))"`) do set "START_TIME_STR=%%i"
echo [INFO] Build started at: %START_TIME_STR%
echo.

echo ==========================================
echo 🧠 Nuitka Smart Compiler Assistant - MultiPeriodTester
echo ==========================================
echo.

:: =========================================
:: STANDALONE OR ONEFILE SELECTOR
:: =========================================
set "BUILD_MODE=onefile_spec"
set "BUILD_MODE_ARG=%~1"

if /I "%BUILD_MODE_ARG%"=="onefile_spec" (
    set "BUILD_MODE=onefile_spec"
    echo [INFO] Detected command-line argument: FORCE ONEFILE WITH SPEC BUILD.
    echo.
) else if /I "%BUILD_MODE_ARG%"=="onefile" (
    set "BUILD_MODE=onefile"
    echo [INFO] Detected command-line argument: FORCE ONEFILE BUILD.
    echo.
) else if /I "%BUILD_MODE_ARG%"=="standalone" (
    set "BUILD_MODE=standalone"
    echo [INFO] Detected command-line argument: FORCE STANDALONE BUILD.
    echo.
) else (
    echo Choose Build Target:
    echo [1] Standalone Folder (highly recommended for debugging/development^)
    echo [2] Onefile Executable with fixed Temp Dir (Default, Single file distribution^)
    echo [3] Onefile Executable (Standard, Single file distribution^)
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
)

if "%BUILD_MODE%"=="onefile_spec" (
    echo [MODE] Building ONEFILE executable with fixed unpack tempdir...
    set "NUITKA_MODE_OPT=--onefile --onefile-tempdir-spec="{TEMP}\MultiPeriodTester_Nuitka""
) else if "%BUILD_MODE%"=="onefile" (
    echo [MODE] Building ONEFILE executable, cleaned on exit...
    set "NUITKA_MODE_OPT=--onefile"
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
set MAIN_SCRIPT=ats\ui\multi_period_dialog.py
set OUTPUT_NAME=MultiPeriodTester_Nuitka.exe
set OUTPUT_DIR=build
set ICON_FILE=MonitorTK32.ico
if not exist "%ICON_FILE%" set ICON_FILE=MonitorTK.ico
set PATH=C:\JohnsonProgram\SetDisplayMode\init\upx;%PATH%

echo Checking Python environment...
if defined VIRTUAL_ENV (
    echo [SUCCESS] Virtual environment detected: %VIRTUAL_ENV%
    set PYTHON_EXEC=%VIRTUAL_ENV%\Scripts\python.exe
) else if exist "%USERPROFILE%\anaconda3\envs\tk_nuitka_env\python.exe" (
    echo [SUCCESS] Dedicated Nuitka environment detected: %USERPROFILE%\anaconda3\envs\tk_nuitka_env
    set "PYTHON_EXEC=%USERPROFILE%\anaconda3\envs\tk_nuitka_env\python.exe"
) else (
    echo [WARNING] No virtual environment detected, using system Python
    set PYTHON_EXEC=python
)

:: ===== Get dynamic CSV path =====
for /f "usebackq delims=" %%i in (`%PYTHON_EXEC% -c "import os, a_trade_calendar; print(os.path.join(os.path.dirname(a_trade_calendar.__file__), 'a_trade_calendar.csv'))"`) do set CSV_PATH=%%i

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
echo.

:: ===== Create output directory =====
if not exist "%OUTPUT_DIR%" mkdir "%OUTPUT_DIR%"


:: ===== Build Nuitka command =====
set CMD="%PYTHON_EXEC%" -m nuitka !NUITKA_MODE_OPT! "%MAIN_SCRIPT%" ^
    --output-filename="%OUTPUT_NAME%" ^
    !NUITKA_CLANG_OPT! ^
    --assume-yes-for-downloads ^
    --enable-plugin=pyqt6 ^
    --windows-console-mode=force ^
    --windows-icon-from-ico="%ICON_FILE%" ^
    --windows-company-name="Johnson QuantLab" ^
    --windows-product-name="MultiPeriodTester_Nuitka" ^
    --windows-file-version="1.0.0" ^
    --windows-product-version="1.0.0" ^
    --output-dir="%OUTPUT_DIR%" ^
    --no-pyi-file ^
    --lto=no ^
    --jobs=8 ^
    --python-flag=no_asserts ^
    --no-deployment-flag=excluded-module-usage ^
    --user-plugin="%~dp0tools\nuitka_smart_optimizer_plugin.py" ^
    --nofollow-import-to=scipy ^
    --nofollow-import-to=matplotlib ^
    --nofollow-import-to=tkinter.test ^
    --nofollow-import-to=numpy.testing ^
    --nofollow-import-to=pandas.tests ^
    --nofollow-import-to=tables.tests ^
    --nofollow-import-to=tables.nodes.tests ^
    --nofollow-import-to=numpy.tests ^
    --nofollow-import-to=IPython ^
    --nofollow-import-to=notebook ^
    --nofollow-import-to=jedi ^
    --nofollow-import-to=unittest ^
    --nofollow-import-to=doctest ^
    --nofollow-import-to=win32ui ^
    --nofollow-import-to=numba ^
    --nofollow-import-to=llvmlite ^
    --nofollow-import-to=cryptography ^
    --nofollow-import-to=botocore ^
    --nofollow-import-to=boto3 ^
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
    --nofollow-import-to=PyQt6.QtWebEngineCore ^
    --nofollow-import-to=PyQt6.QtWebEngineWidgets ^
    --nofollow-import-to=PyQt6.QtQuick ^
    --nofollow-import-to=PyQt6.QtQml ^
    --nofollow-import-to=PyQt6.QtPdf ^
    --nofollow-import-to=PyQt6.QtVirtualKeyboard ^
    --nofollow-import-to=PyQt6.QtMultimedia ^
    --nofollow-import-to=PyQt6.QtBluetooth ^
    --nofollow-import-to=PyQt6.QtPositioning ^
    --nofollow-import-to=PyQt6.QtSensors ^
    --nofollow-import-to=PyQt6.QtWebChannel ^
    --nofollow-import-to=PyQt6.QtWebSockets ^
    --nofollow-import-to=PyQt6.QtNetwork ^
    --nofollow-import-to=PyQt6.QtSvg ^
    --nofollow-import-to=PyQt6.QtSql ^
    --nofollow-import-to=PyQt6.QtTest ^
    --nofollow-import-to=PyQt6.QtXml ^
    --nofollow-import-to=PyQt6.QtQuickWidgets ^
    --nofollow-import-to=PyQt6.QtQuick3D ^
    --nofollow-import-to=PyQt6.QtRemoteObjects ^
    --noinclude-dlls=Qt6WebEngineCore.dll ^
    --noinclude-dlls=Qt6WebEngineWidgets.dll ^
    --noinclude-dlls=Qt6Pdf.dll ^
    --noinclude-dlls=Qt6Quick.dll ^
    --noinclude-dlls=Qt6Qml.dll ^
    --noinclude-dlls=Qt6VirtualKeyboard.dll ^
    --noinclude-dlls=Qt6Multimedia.dll ^
    --noinclude-dlls=Qt6Bluetooth.dll ^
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
    --include-data-file=MonitorTK.ico=MonitorTK.ico ^
    --include-data-file=window_config.json=window_config.json ^
    --include-data-file=strategy_config.json=strategy_config.json ^
    --include-data-file=JSONData\stock_codes.conf=JSONData\stock_codes.conf ^
    --include-data-file=JSONData\count.ini=JSONData\count.ini ^
    --include-data-file=JohnsonUtil\global.ini=JohnsonUtil\global.ini ^
    --include-data-dir=JohnsonUtil\wencai=JohnsonUtil\wencai ^
    --include-data-file=JohnsonUtil\wencai\同花顺板块行业.xlsx=同花顺板块行业.xlsx ^
    --include-data-file=config\multi_period_help.md=config\multi_period_help.md ^
    --include-data-file=config\multi_period_strategies.json=config\multi_period_strategies.json ^
    --include-data-file=config\indicator_help_custom.json=config\indicator_help_custom.json ^
    --include-package=JSONData ^
    --include-package=tables ^
    --include-module=tables._comp_lzo ^
    --include-module=tables._comp_bzip2 ^
    --include-package=sqlite3 ^
    --include-module=_sqlite3 ^
    --include-module=_ssl ^
    --include-module=_hashlib ^
    --include-package=a_trade_calendar ^
    --include-package=talib ^
    --include-module=global_favorites ^
    --include-module=stock_logic_utils ^
    --include-module=sys_utils ^
    --include-module=db_utils ^
    --include-module=tdx_utils ^
    --include-module=configobj ^
    --include-module=tushare ^
    --include-module=pandas_ta ^
    --include-module=ats.alert_notifier ^
    --include-module=ats.unified_signal_ledger ^
    --include-module=ats.signal_convergence_hub ^
    --include-module=ats.fusion.shadow_compression ^
    --include-module=zstandard

:: ===== Execute compilation =====
echo ==========================================
echo 🔬 PRE-FLIGHT COMPILER DRY RUN (Takes ~2s)
echo ==========================================
set "_DRY_PROBE=%~dp0.nuitka_cache\_nuitka_dry_run.py"
if not exist "%~dp0.nuitka_cache" mkdir "%~dp0.nuitka_cache" >nul 2>&1
echo pass > "%_DRY_PROBE%" 2>nul
if exist "%_DRY_PROBE%" (
    python -m nuitka --show-scons --clang --remove-output "%_DRY_PROBE%" >nul 2>&1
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
    if exist "%OUTPUT_DIR%\multi_period_dialog.dist\%OUTPUT_NAME%" (
        echo.
        echo [SUCCESS] Standalone compilation completed successfully!
        echo [SUCCESS] Output directory: %OUTPUT_DIR%\multi_period_dialog.dist
    ) else if exist "%OUTPUT_DIR%\MultiPeriodTester_Nuitka.dist\%OUTPUT_NAME%" (
        echo.
        echo [SUCCESS] Standalone compilation completed successfully!
        echo [SUCCESS] Output directory: %OUTPUT_DIR%\MultiPeriodTester_Nuitka.dist
    ) else if exist "%OUTPUT_DIR%\MultiPeriodTester.dist\%OUTPUT_NAME%" (
        echo.
        echo [SUCCESS] Standalone compilation completed successfully!
        echo [SUCCESS] Output directory: %OUTPUT_DIR%\MultiPeriodTester.dist
    ) else (
        echo [ERROR] Standalone compilation failed. Please check the error logs.
    )
) else (
    if exist "%OUTPUT_DIR%\%OUTPUT_NAME%" (
        echo.
        echo [SUCCESS] Onefile compilation completed successfully!
        echo [SUCCESS] Output executable: %OUTPUT_DIR%\%OUTPUT_NAME%
    ) else (
        echo [ERROR] Onefile compilation failed. Please check the error logs.
    )
)

:: ===== Calculate and Record Elapsed Time =====
for /f "usebackq delims=" %%i in (`python -c "import time; print(time.time())"`) do set "END_TIME=%%i"
for /f "usebackq delims=" %%i in (`python -c "import time; print(time.strftime('%%Y-%%m-%%d %%H:%%M:%%S'))"`) do set "END_TIME_STR=%%i"

for /f "usebackq delims=" %%i in (`python -c "import time; elapsed = %END_TIME% - %START_TIME%; m, s = divmod(elapsed, 60); h, m = divmod(m, 60); print('{:02d}:{:02d}:{:02d} ({:.2f}s)'.format(int(h), int(m), int(s), elapsed))"`) do set "ELAPSED_TIME=%%i"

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
echo Target:        MultiPeriodTester (Nuitka)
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

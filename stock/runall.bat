@echo off
chcp 65001 >nul
call C:\Users\Johnson\miniconda3\Scripts\activate.bat C:\Users\Johnson\miniconda3
echo 你好，世界

REM 默认启动方式: 0=传统 cmd 窗口(默认), 1=Windows Terminal(若存在 wt.exe)
set USE_TERMINAL=0
set HAS_WT=0
where wt >nul 2>&1 && if "%USE_TERMINAL%"=="1" set HAS_WT=1
REM ===================================================
REM pyQuant3 stock 启动脚本，保留原有逻辑，逐步运行
REM 第一个程序立即启动，后续依赖文件检测再顺序启动
REM ===================================================

REM 设置工作目录
D:



REM cd "D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock_standalone\dist"
cd  "D:\JohnsonProgram\instockMonitorTK"
set WORKDIRTK=%CD%
echo 当前目录: %WORKDIRTK%

rem if exist "%WORKDIRTK%\instock_MonitorTK.exe" (
if exist "%WORKDIRTK%\instock_MonitorTK_Nuita.exe" (
    echo 启动 EXE: instock_MonitorTK_Nuita.exe
    rem start cmd /k  "%WORKDIRTK%\instock_MonitorTK_Nuita.exe"
    rem start "" wt new-tab cmd /k "cd /d D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock_standalone\dist && instock_MonitorTK_Nuita.exe"
    rem start "" wt new-tab cmd /k "cd /d \"%WORKDIRTK%\" && instock_MonitorTK.exe"    
    start "" wt new-tab cmd /k "pushd \"%WORKDIRTK%\" && instock_MonitorTK_Nuita.exe"
) else if exist "%WORKDIRTK%\instock_MonitorTK.py" (
    echo 启动 Python: instock_MonitorTK
    call :LAUNCH "%WORKDIRTK%" "C:\Users\Johnson\miniconda3\python.exe instock_MonitorTK.py"
) else (
    echo ERROR: 找不到 instock_MonitorTK.exe 或 instock_MonitorTK.py
)


cd "D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock"
set WORKDIR=%CD%
echo 当前目录: %WORKDIR%

REM ============================
REM 启动第一个程序 sina_Monitor
REM ============================
if exist "%WORKDIR%\sina_Monitor1.exe" (
    echo 启动 EXE: sina_Monitor.exe
    call :LAUNCH "%WORKDIR%" "sina_Monitor.exe"
) else if exist "%WORKDIR%\sina_Monitor1.py" (
    echo 启动 Python: sina_Monitor.py
    call :LAUNCH "%WORKDIR%" "C:\Users\Johnson\miniconda3\python.exe sina_Monitor1.py"
) else (
    echo ERROR: 找不到 sina_Monitor1.exe 或 sina_Monitor1.py
)

REM ============================
REM 等待依赖文件准备好
REM ============================
set TDX=G:\tdx_last_df.h5

:WAIT_TDX
if not exist "%TDX%" (
    echo 等待文件生成: %TDX%
    timeout /t 10 /nobreak >nul
    goto WAIT_TDX
)

for %%i in ("%TDX%") do set indexdx=%%~zi
if "%indexdx%"=="" set indexdx=4096

if not "%indexdx%"=="" if %indexdx% LEQ 4096000 (
    echo 文件大小 %indexdx% 不足，等待...
    timeout /t 10 /nobreak >nul
    goto WAIT_TDX
)
echo 文件准备就绪，大小: %indexdx%

REM ============================
REM 启动后续程序
REM ============================


cd "D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock_standalone\"
set WORKDIR=%CD%
echo 当前目录: %WORKDIR%

REM 依次启动 exe 或 py 文件，保持延迟
rem set PROGRAMS=instock_Monitor singleAnalyseUtil sina_Market-DurationUP LinePower filter_resample_Monitor
rem set PROGRAMS= instock_MonitorTK singleAnalyseUtil  filter_resample_Monitor
set PROGRAMS= singleAnalyseUtil 
for %%P in (%PROGRAMS%) do (
    if exist "%WORKDIR%\%%P.exe" (
        echo 启动 EXE: %%P.exe
        call :LAUNCH "%WORKDIR%" "%%P.exe"
    ) else if exist "%WORKDIR%\%%P.py" (
        echo 启动 Python: %%P.py
        call :LAUNCH "%WORKDIR%" "C:\Users\Johnson\miniconda3\python.exe %%P.py"
    ) else (
        echo ERROR: 找不到 %%P.exe 或 %%P.py
    )
    timeout /t 15 /nobreak >nul
)


cd "D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock"
set WORKDIR=%CD%
echo 当前目录: %WORKDIR%

REM dataBarFeed 目录启动 chantdxpower
if exist "%WORKDIR%\dataBarFeed\chantdxpower.exe" (
    echo 启动 EXE: chantdxpower.exe
    call :LAUNCH "%WORKDIR%\dataBarFeed" "chantdxpower.exe"
) else if exist "%WORKDIR%\dataBarFeed\chantdxpower.py" (
    echo 启动 Python: chantdxpower.py
    call :LAUNCH "%WORKDIR%\dataBarFeed" "C:\Users\Johnson\miniconda3\python.exe chantdxpower.py"
) else (
    echo ERROR: 找不到 chantdxpower.exe 或 chantdxpower.py
)
timeout /t 5 /nobreak >nul

REM webTools 目录启动 ths-tdx-web
if exist "%WORKDIR%\webTools\ths-tdx-web.exe" (
    echo 启动 EXE: ths-tdx-web.exe
    call :LAUNCH "%WORKDIR%\webTools" "ths-tdx-web.exe"
) else if exist "%WORKDIR%\webTools\ths-tdx-web.py" (
    echo 启动 Python: ths-tdx-web.py
    call :LAUNCH "%WORKDIR%\webTools" "C:\Users\Johnson\miniconda3\python.exe ths-tdx-web.py"
) else (
    echo ERROR: 找不到 ths-tdx-web.exe 或 ths-tdx-web.py
)
timeout /t 5 /nobreak >nul

REM 最后启动 macRun.py
echo 启动 macRun.py
echo "python macRun.py"
timeout /t 2 /nobreak >nul

echo 所有程序启动完成
rem pause
goto :eof

:LAUNCH
if "%HAS_WT%"=="1" (
    start "" wt new-tab -d "%~1" %~2
) else (
    start "" /d "%~1" %~2
)
goto :eof

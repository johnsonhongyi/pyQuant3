@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

:: ================================================================================
:: PyInstaller 批量打包调度中心
:: 组合调用已有的各个独立打包批处理，绝不修改、覆盖或破坏原有脚本
:: 运行时自动绕过原有批处理末尾的 pause，实现无缝连续批处理
:: 编译前后自动归档保留最近 7 天的历史打包 exe，防止新版本异常无法回退排错
:: 最终显示全部打包的结果集统计时间、产物大小与清单报表 (支持追加模式与历史耗时对比)
:: ================================================================================

title PyInstaller 批量打包调度中心

:: 基础工程目录、产物目录与生产环境自动部署目录 (可在此随时快速变更)
set "ROOT_DIR=D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock_standalone"
set "DIST_DIR=%ROOT_DIR%\dist"
set "DEPLOY_DIR=D:\JohnsonProgram\instockMonitorTK"

:: 自动定位各个子批处理所在目录
set "CMD_BASE_DIR=%~dp0"
if not exist "!CMD_BASE_DIR!\instock-pyinstall-ats-exe.cmd" (
    if exist "%USERPROFILE%\instock-pyinstall-ats-exe.cmd" (
        set "CMD_BASE_DIR=%USERPROFILE%"
    ) else if exist "%ROOT_DIR%\instock-pyinstall-ats-exe.cmd" (
        set "CMD_BASE_DIR=%ROOT_DIR%"
    )
)

:: 去除末尾反斜杠
if "!CMD_BASE_DIR:~-1!"=="\" set "CMD_BASE_DIR=!CMD_BASE_DIR:~0,-1!"

:: 检查是否开启 --dry-run 演练模式
set "DRY_RUN=0"
set "USER_ARGS="
for %%A in (%*) do (
    if /i "%%~A"=="--dry-run" (
        set "DRY_RUN=1"
    ) else if /i "%%~A"=="-n" (
        set "DRY_RUN=1"
    ) else (
        if "!USER_ARGS!"=="" (
            set "USER_ARGS=%%~A"
        ) else (
            set "USER_ARGS=!USER_ARGS! %%~A"
        )
    )
)

if not "!USER_ARGS!"=="" goto :PARSE_ARGS

:SHOW_MENU
cls
echo ================================================================================
echo                         PyInstaller 批量打包调度中心
echo ================================================================================
echo   [独立单模块打包]
echo     [1] ats       - ATS 操盘终端 (instock-pyinstall-ats-exe.cmd)
echo     [2] tk        - 行情监控主程序 (instock-pyinstall-to-exe.cmd)
echo     [3] pop       - 人气共振 (instock-pyinstall-pop-exe.cmd)
echo     [4] multi     - 多周期策略 (instock-pyinstall-QT_multi_period_dialog.cmd)
echo.
echo   [快捷组合与全量打包]
echo     [5] tk,ats    - 常用双核组合 【先 TK，后 ATS】
echo     [6] all       - 核心全量打包 【TK + ATS + POP + MULTI】
echo.
echo   [扩展模块与完整打包]
echo     [7] manage    - 窗口管理器 (instock-pyinstall-manage-exe.cmd)
echo     [8] all+      - 完整全量打包 【TK + ATS + POP + MULTI + MANAGE】
echo     [10] migrator - Windows 目录迁移工具 (tools\directory_migrator\build.bat)
echo.
echo   [部署工具]
echo     [9] deploy    - 一键部署最新产物到生产环境 (!DEPLOY_DIR!)
echo.
echo     [0] exit      - 退出
echo ================================================================================
echo 提示: 支持直接输入序号[如 1 或 5 或 6]，也支持输入模块名称[如 ats 或 all]，
echo       或者多选组合[用空格或逗号分隔，如 1 3 或 tk,ats,pop]。
echo ================================================================================
set "INPUT_CHOICE="
set /p INPUT_CHOICE=请输入打包选择 [默认 6 全部核心]:
if "!INPUT_CHOICE!"=="" set "INPUT_CHOICE=6"

set "USER_ARGS=!INPUT_CHOICE!"

:PARSE_ARGS
:: 将用户参数规范化，替换逗号和分号为空格
set "NORMALIZED_ARGS=!USER_ARGS:,= !"
set "NORMALIZED_ARGS=!NORMALIZED_ARGS:;= !"

:: 展开所有输入项为标准的任务代号列表
set "RUN_LIST="
for %%A in (!NORMALIZED_ARGS!) do (
    set "ARG=%%A"
    set "ARG=!ARG:"=!"

    if /i "!ARG!"=="0" goto :QUIT
    if /i "!ARG!"=="exit" goto :QUIT
    if /i "!ARG!"=="quit" goto :QUIT
    if /i "!ARG!"=="q" goto :QUIT

    if /i "!ARG!"=="9" goto :DO_DEPLOY_LATEST
    if /i "!ARG!"=="deploy" goto :DO_DEPLOY_LATEST
    if /i "!ARG!"=="--deploy" goto :DO_DEPLOY_LATEST
    if /i "!ARG!"=="d" goto :DO_DEPLOY_LATEST

    if /i "!ARG!"=="1" set "RUN_LIST=!RUN_LIST! ats"
    if /i "!ARG!"=="ats" set "RUN_LIST=!RUN_LIST! ats"

    if /i "!ARG!"=="2" set "RUN_LIST=!RUN_LIST! tk"
    if /i "!ARG!"=="tk" set "RUN_LIST=!RUN_LIST! tk"

    if /i "!ARG!"=="3" set "RUN_LIST=!RUN_LIST! pop"
    if /i "!ARG!"=="pop" set "RUN_LIST=!RUN_LIST! pop"

    if /i "!ARG!"=="4" set "RUN_LIST=!RUN_LIST! multi"
    if /i "!ARG!"=="multi" set "RUN_LIST=!RUN_LIST! multi"
    if /i "!ARG!"=="qt" set "RUN_LIST=!RUN_LIST! multi"
    if /i "!ARG!"=="mp" set "RUN_LIST=!RUN_LIST! multi"

    if /i "!ARG!"=="5" set "RUN_LIST=!RUN_LIST! tk ats"
    if /i "!ARG!"=="tk_ats" set "RUN_LIST=!RUN_LIST! tk ats"
    if /i "!ARG!"=="tk-ats" set "RUN_LIST=!RUN_LIST! tk ats"

    if /i "!ARG!"=="6" set "RUN_LIST=!RUN_LIST! tk ats pop multi"
    if /i "!ARG!"=="all" set "RUN_LIST=!RUN_LIST! tk ats pop multi"

    if /i "!ARG!"=="7" set "RUN_LIST=!RUN_LIST! manage"
    if /i "!ARG!"=="manage" set "RUN_LIST=!RUN_LIST! manage"
    if /i "!ARG!"=="win" set "RUN_LIST=!RUN_LIST! manage"

    if /i "!ARG!"=="8" set "RUN_LIST=!RUN_LIST! tk ats pop multi manage"
    if /i "!ARG!"=="all+" set "RUN_LIST=!RUN_LIST! tk ats pop multi manage"
    if /i "!ARG!"=="full" set "RUN_LIST=!RUN_LIST! tk ats pop multi manage"

    if /i "!ARG!"=="10" set "RUN_LIST=!RUN_LIST! migrator"
    if /i "!ARG!"=="migrator" set "RUN_LIST=!RUN_LIST! migrator"
    if /i "!ARG!"=="migrate" set "RUN_LIST=!RUN_LIST! migrator"
    if /i "!ARG!"=="dir" set "RUN_LIST=!RUN_LIST! migrator"
)

if "!RUN_LIST!"=="" (
    echo [警告] 未识别到有效的打包目标代号: %USER_ARGS%
    echo 请重新输入。
    goto :SHOW_MENU
)

:: 计算任务总数
set "PLAN_COUNT=0"
for %%M in (!RUN_LIST!) do set /A "PLAN_COUNT+=1"

echo.
echo ================================================================================
if "!DRY_RUN!"=="1" (
    echo 【DRY-RUN 演练模式】 共 !PLAN_COUNT! 个任务: !RUN_LIST!
) else (
    echo 【计划开始批量打包】 共 !PLAN_COUNT! 个任务: !RUN_LIST!
)
echo 批处理基础目录: !CMD_BASE_DIR!
echo 构建产物目录  : !DIST_DIR!
echo ================================================================================

:: 记录整体开始时间戳与日期
set "GLOBAL_DATE=%DATE%"
set "GLOBAL_START_TIME=%TIME: =0%"
set "GLOBAL_START_TIMESTAMP=%DATE% %TIME%"

set "CURRENT_INDEX=0"
set "SUCCESS_COUNT=0"
set "FAIL_COUNT=0"

:: 循环执行各个模块打包
for %%M in (!RUN_LIST!) do (
    call :EXECUTE_MODULE "%%~M"
)

:: 记录整体结束时间
set "GLOBAL_END_TIME=%TIME: =0%"
set "GLOBAL_END_TIMESTAMP=%DATE% %TIME%"
call :CALC_TIME_DIFF "!GLOBAL_START_TIME!" "!GLOBAL_END_TIME!"
set "GLOBAL_DIFF_STR=!DIFF_FORMATTED!"
set "GLOBAL_DIFF_SEC=!DIFF_TOTAL_SEC!"

:: ================================================================================
:: 最终显示全部打包的结果集统计时间并以追加模式持久化到本地日志 (支持历次对比与缓存评估)
:: ================================================================================
if not exist "!DIST_DIR!" mkdir "!DIST_DIR!"
set "SUMMARY_LOG=!DIST_DIR!\batch_build_last_summary.txt"

:: 优先调用 Python 历史对比与缓存命中记录器 (追加模式)
if exist "%ROOT_DIR%\tools\log_build_summary.py" (
    set "MOD_ARGS="
    for /L %%I in (1,1,!PLAN_COUNT!) do (
        set "MOD_ARGS=!MOD_ARGS! --module "%%I#!RES_%%I_MOD!#!RES_%%I_TITLE!#!RES_%%I_STATUS!#!RES_%%I_TIME!#!RES_%%I_SIZE!#!RES_%%I_EXE!""
    )
    python "%ROOT_DIR%\tools\log_build_summary.py" --builder pyinstaller --summary-log "!SUMMARY_LOG!" --build-dir "!DIST_DIR!" --root-dir "%ROOT_DIR%" --build-mode "standard" --plan-count !PLAN_COUNT! --success-count !SUCCESS_COUNT! --fail-count !FAIL_COUNT! --start-timestamp "!GLOBAL_START_TIMESTAMP!" --end-timestamp "!GLOBAL_END_TIMESTAMP!" --diff-sec !GLOBAL_DIFF_SEC! --diff-str "!GLOBAL_DIFF_STR!" !MOD_ARGS!
    goto :AFTER_SUMMARY
)

:: 原生批处理兜底输出与追加记录 (追加模式)
set "TEMP_SUMMARY=!DIST_DIR!\batch_build_current_run.tmp"
(
    echo.
    echo ================================================================================
    echo          【PyInstaller 批量打包结果集汇总与时间统计】(追加模式)
    echo ================================================================================
    echo 序号  模块标识   执行状态   单项耗时       产物大小      目标产物文件
    echo --------------------------------------------------------------------------------
    for /L %%I in (1,1,!PLAN_COUNT!) do (
        echo   %%I.   !RES_%%I_MOD!	[!RES_%%I_STATUS!]	!RES_%%I_TIME!	!RES_%%I_SIZE!	!RES_%%I_EXE!
    )
    echo --------------------------------------------------------------------------------
    echo 构建任务汇总 : 总计 !PLAN_COUNT! 个 ｜ 成功: !SUCCESS_COUNT! 个 ｜ 失败: !FAIL_COUNT! 个
    echo 任务启动时间 : !GLOBAL_START_TIMESTAMP!
    echo 任务完成时间 : !GLOBAL_END_TIMESTAMP!
    echo 总体总计耗时 : !GLOBAL_DIFF_STR! [共 !GLOBAL_DIFF_SEC! 秒]
    echo 产物输出路径 : !DIST_DIR!
    echo 历史归档路径 : !DIST_DIR!\archive [保留最近 7 天版本]
    echo ================================================================================
) > "!TEMP_SUMMARY!" 2>nul
type "!TEMP_SUMMARY!"
type "!TEMP_SUMMARY!" >> "!SUMMARY_LOG!" 2>nul
if exist "!TEMP_SUMMARY!" del /f /q "!TEMP_SUMMARY!" >nul 2>&1

:AFTER_SUMMARY
echo 统计摘要已追加至历史日志: !SUMMARY_LOG!
echo.
if !SUCCESS_COUNT! LEQ 0 (
    echo [提示] 本次没有成功构建的产物，跳过自动部署。
    echo.
    pause
    goto :eof
)
call :PROMPT_AND_DEPLOY
echo.
pause
goto :eof

:: ================================================================================
:: 内部子例程: 15秒倒计时询问并自动部署到生产环境
:: ================================================================================
:PROMPT_AND_DEPLOY
echo ================================================================================
echo [自动部署] 生产环境目标目录: !DEPLOY_DIR!
echo [自动部署] 本次成功可部署产物: !SUCCESS_COUNT! 个
echo --------------------------------------------------------------------------------
if "!DRY_RUN!"=="1" (
    echo [DRY-RUN 演练] 跳过 15 秒等待及实际停用进程/覆盖部署。
    for /L %%I in (1,1,!PLAN_COUNT!) do (
        if "!RES_%%I_STATUS!"=="成功" (
            echo   [DRY-RUN] 模拟停用进程: !RES_%%I_EXE!
            echo   [DRY-RUN] 模拟复制: !DIST_DIR!\!RES_%%I_EXE! -^> !DEPLOY_DIR!\!RES_%%I_EXE!
        )
    )
    goto :eof
)
choice /c YN /n /t 15 /d N /m "是否在 15 秒内自动停用运行程序并部署到生产环境? [Y=部署 / N=退出, 15秒无操作自动退出]: "
if errorlevel 2 (
    echo [自动部署] 已取消部署 ^(用户选择退出或超时无操作^)。
    goto :eof
)
if not exist "!DEPLOY_DIR!" (
    echo [自动部署] 目标目录不存在，正在创建: !DEPLOY_DIR!
    mkdir "!DEPLOY_DIR!" >nul 2>&1
    if errorlevel 1 (
        echo [错误] 无法创建生产环境目录: !DEPLOY_DIR!
        goto :eof
    )
)
echo.
echo [自动部署] 开始停用运行中的程序并部署...
set "DEPLOY_OK=0"
set "DEPLOY_FAIL=0"
for /L %%I in (1,1,!PLAN_COUNT!) do (
    if "!RES_%%I_STATUS!"=="成功" (
        set "D_EXE=!RES_%%I_EXE!"
        set "D_SRC=!DIST_DIR!\!D_EXE!"
        set "D_DST=!DEPLOY_DIR!\!D_EXE!"
        if exist "!D_SRC!" (
            echo   [*] 正在检查并停用进程: !D_EXE! ...
            taskkill /f /im "!D_EXE!" >nul 2>&1
            timeout /t 2 /nobreak >nul
            echo   [*] 正在复制产物: !D_SRC! -^> !D_DST!
            copy /y "!D_SRC!" "!D_DST!" >nul
            if errorlevel 1 (
                echo   [失败] 部署失败 ^(请检查文件是否仍被占用^): !D_EXE!
                set /A "DEPLOY_FAIL+=1"
            ) else (
                echo   [成功] 已部署: !D_DST!
                set /A "DEPLOY_OK+=1"
            )
        ) else (
            echo   [跳过] 未找到构建产物: !D_SRC!
            set /A "DEPLOY_FAIL+=1"
        )
    )
)
echo --------------------------------------------------------------------------------
echo [自动部署完成] 成功: !DEPLOY_OK! 个 ｜ 失败: !DEPLOY_FAIL! 个 ｜ 目标: !DEPLOY_DIR!
echo ================================================================================
goto :eof

:: ================================================================================
:: 内部子例程: 执行单模块
:: ================================================================================
:EXECUTE_MODULE
set /A "CURRENT_INDEX+=1"
set "MOD=%~1"
set "MOD_OUTPUT_EXE="

:: 映射具体信息
if "!MOD!"=="tk" (
    set "TARGET_SCRIPT=!CMD_BASE_DIR!\instock-pyinstall-to-exe.cmd"
    set "MOD_TITLE=行情监控主程序[TK]"
    set "TARGET_EXE=instock_MonitorTK.exe"
)
if "!MOD!"=="ats" (
    set "TARGET_SCRIPT=!CMD_BASE_DIR!\instock-pyinstall-ats-exe.cmd"
    set "MOD_TITLE=ATS 操盘终端"
    set "TARGET_EXE=ATS_Terminal.exe"
)
if "!MOD!"=="pop" (
    set "TARGET_SCRIPT=!CMD_BASE_DIR!\instock-pyinstall-pop-exe.cmd"
    set "MOD_TITLE=人气共振同步"
    set "TARGET_EXE=人气共振2.22.exe"
)
if "!MOD!"=="multi" (
    set "TARGET_SCRIPT=!CMD_BASE_DIR!\instock-pyinstall-QT_multi_period_dialog.cmd"
    set "MOD_TITLE=多周期策略窗口"
    set "TARGET_EXE=MultiPeriodTester.exe"
)
if "!MOD!"=="manage" (
    set "TARGET_SCRIPT=!CMD_BASE_DIR!\instock-pyinstall-manage-exe.cmd"
    set "MOD_TITLE=窗口布局管理器"
    set "TARGET_EXE=manage_window_layout.exe"
)
if "!MOD!"=="migrator" (
    set "TARGET_SCRIPT=%ROOT_DIR%\tools\directory_migrator\build.bat"
    set "MOD_TITLE=Windows 目录迁移工具"
    set "TARGET_EXE=WindowsDirectoryMigrator.exe"
    set "MOD_OUTPUT_EXE=%ROOT_DIR%\tools\directory_migrator\dist\WindowsDirectoryMigrator.exe"
)

set "EXE_PATH=!DIST_DIR!\!TARGET_EXE!"

echo.
echo ================================================================================
echo [!CURRENT_INDEX!/!PLAN_COUNT!] 正在执行模块: !MOD_TITLE! [!MOD!]
echo 目标批处理: !TARGET_SCRIPT!
echo 预期产物  : !EXE_PATH!
echo ================================================================================

if not exist "!TARGET_SCRIPT!" (
    echo [错误] 找不到批处理文件: !TARGET_SCRIPT!
    set "STATUS=失败"
    set "TASK_DIFF_STR=0秒"
    set "EXE_SIZE_STR=缺失"
    set /A "FAIL_COUNT+=1"
    goto :RECORD_RESULT
)

:: 打包前自动归档：若已有旧版本，先备份到 dist\archive\ 并清理超过 7 天的历史版本
if exist "%ROOT_DIR%\tools\archive_build_exe.py" (
    if "!DRY_RUN!"=="1" (
        python "%ROOT_DIR%\tools\archive_build_exe.py" --target "!EXE_PATH!" --days 7 --stage pre-build --dry-run
    ) else (
        python "%ROOT_DIR%\tools\archive_build_exe.py" --target "!EXE_PATH!" --days 7 --stage pre-build
    )
)

:: 记录单项开始时间
set "TASK_START_TIME=%TIME: =0%"

if "!DRY_RUN!"=="1" (
    echo [DRY-RUN 演练] 模拟调用 "!TARGET_SCRIPT!" 成功完成 [不执行实际编译]
    set "TASK_EXIT_CODE=0"
    goto :AFTER_BUILD_RUN
)

:: 真实打包: 调用原批处理，利用 < nul 安全绕过子脚本末尾的 pause，绝不阻塞！
call "!TARGET_SCRIPT!" < nul
set "TASK_EXIT_CODE=!ERRORLEVEL!"
if "!TASK_EXIT_CODE!"=="0" if not "!MOD_OUTPUT_EXE!"=="" (
    if exist "!MOD_OUTPUT_EXE!" (
        if not exist "!DIST_DIR!" mkdir "!DIST_DIR!"
        copy /y "!MOD_OUTPUT_EXE!" "!EXE_PATH!" >nul
        if errorlevel 1 (
            echo [错误] 无法复制产物到统一目录: !EXE_PATH!
            set "TASK_EXIT_CODE=1"
        ) else (
            echo [同步] 已复制产物到统一目录: !EXE_PATH!
        )
    ) else (
        echo [错误] 未找到预期构建产物: !MOD_OUTPUT_EXE!
        set "TASK_EXIT_CODE=1"
    )
)

:AFTER_BUILD_RUN
:: 记录单项结束时间
set "TASK_END_TIME=%TIME: =0%"

:: 计算单项耗时
call :CALC_TIME_DIFF "!TASK_START_TIME!" "!TASK_END_TIME!"
set "TASK_DIFF_STR=!DIFF_FORMATTED!"

:: 检查产物状态与文件大小
call :CALC_FILE_SIZE "!EXE_PATH!"
set "EXE_SIZE_STR=!RET_FILE_SIZE!"

if "!TASK_EXIT_CODE!"=="0" (
    set "STATUS=成功"
    set /A "SUCCESS_COUNT+=1"
    if exist "%ROOT_DIR%\tools\archive_build_exe.py" (
        if "!DRY_RUN!"=="1" (
            python "%ROOT_DIR%\tools\archive_build_exe.py" --target "!EXE_PATH!" --days 7 --stage post-build --dry-run
        ) else (
            python "%ROOT_DIR%\tools\archive_build_exe.py" --target "!EXE_PATH!" --days 7 --stage post-build
        )
    )
    goto :RECORD_RESULT
)

set "STATUS=失败"
set /A "FAIL_COUNT+=1"
echo ================================================================================
echo [ERROR] 模块 !MOD_TITLE! 打包失败 (ExitCode: !TASK_EXIT_CODE!)
echo 提示: 如需紧急使用旧版，可前往 !DIST_DIR!\archive\ 提取最近 7 天内的历史备份
echo ================================================================================

:RECORD_RESULT
:: 记录结果到数组
set "RES_!CURRENT_INDEX!_MOD=!MOD!"
set "RES_!CURRENT_INDEX!_TITLE=!MOD_TITLE!"
set "RES_!CURRENT_INDEX!_STATUS=!STATUS!"
set "RES_!CURRENT_INDEX!_TIME=!TASK_DIFF_STR!"
set "RES_!CURRENT_INDEX!_SIZE=!EXE_SIZE_STR!"
set "RES_!CURRENT_INDEX!_EXE=!TARGET_EXE!"
goto :eof

:: ================================================================================
:: 内部辅助子例程: 时间差计算
:: ================================================================================
:CALC_TIME_DIFF
for /F "tokens=1-4 delims=:.," %%a in ("%~1") do (
   set /A "c_sh=1%%a-100", "c_sm=1%%b-100", "c_ss=1%%c-100", "c_sc=1%%d-100"
)
for /F "tokens=1-4 delims=:.," %%a in ("%~2") do (
   set /A "c_eh=1%%a-100", "c_em=1%%b-100", "c_es=1%%c-100", "c_ec=1%%d-100"
)
set /A "c_start_cs=(c_sh*360000)+(c_sm*6000)+(c_ss*100)+c_sc"
set /A "c_end_cs=(c_eh*360000)+(c_em*6000)+(c_es*100)+c_ec"
if !c_end_cs! LSS !c_start_cs! (
   set /A "c_end_cs+=8640000"
)
set /A "c_diff_cs=c_end_cs-c_start_cs"
set /A "DIFF_TOTAL_SEC=c_diff_cs/100"
set /A "DIFF_MIN=DIFF_TOTAL_SEC/60"
set /A "DIFF_SEC=DIFF_TOTAL_SEC%%60"
if !DIFF_MIN! GTR 0 (
    set "DIFF_FORMATTED=!DIFF_MIN!分!DIFF_SEC!秒"
) else (
    set "DIFF_FORMATTED=!DIFF_SEC!秒"
)
goto :eof

:: ================================================================================
:: 内部辅助子例程: 文件大小计算
:: ================================================================================
:CALC_FILE_SIZE
if not exist "%~1" (
    set "RET_FILE_SIZE=未生成"
    goto :eof
)
set "size_bytes=%~z1"
if !size_bytes! GTR 1048576 (
    set /A "size_mb=size_bytes/1048576"
    set /A "size_dec=(size_bytes%%1048576)*10/1048576"
    set "RET_FILE_SIZE=!size_mb!.!size_dec! MB"
) else if !size_bytes! GTR 1024 (
    set /A "size_kb=size_bytes/1024"
    set "RET_FILE_SIZE=!size_kb! KB"
) else (
    set "RET_FILE_SIZE=!size_bytes! B"
)
goto :eof

:QUIT
echo [已退出批量打包调度中心]
exit /b 0

:: ================================================================================
:: 内部子例程: 一键部署最新构建产物到生产环境
:: ================================================================================
:DO_DEPLOY_LATEST
echo.
echo ================================================================================
echo          【一键部署模式】部署最新 PyInstaller 构建产物到生产环境
echo ================================================================================
echo 源产物目录  : !DIST_DIR!
echo 目标生产目录: !DEPLOY_DIR!
echo --------------------------------------------------------------------------------
set "LATEST_LIST=instock_MonitorTK.exe ATS_Terminal.exe 人气共振2.22.exe MultiPeriodTester.exe manage_window_layout.exe WindowsDirectoryMigrator.exe"
set "FOUND_COUNT=0"
for %%F in (!LATEST_LIST!) do (
    if exist "!DIST_DIR!\%%F" (
        set /A "FOUND_COUNT+=1"
        set "DEPLOY_ITEM_!FOUND_COUNT!=%%F"
        call :CALC_FILE_SIZE "!DIST_DIR!\%%F"
        for %%T in ("!DIST_DIR!\%%F") do echo   [!FOUND_COUNT!] %%F  [!RET_FILE_SIZE!]  时间: %%~tT
    )
)
if !FOUND_COUNT! EQU 0 (
    echo [提示] 在 !DIST_DIR! 中未找到任何可部署的 exe 产物。
    echo.
    pause
    goto :eof
)
echo --------------------------------------------------------------------------------
if "!DRY_RUN!"=="1" (
    echo [DRY-RUN 演练] 跳过实际停用进程与覆盖部署。
    for /L %%I in (1,1,!FOUND_COUNT!) do (
        set "D_EXE=!DEPLOY_ITEM_%%I!"
        echo   [DRY-RUN] 模拟停用进程: !D_EXE!
        echo   [DRY-RUN] 模拟复制: !DIST_DIR!\!D_EXE! -^> !DEPLOY_DIR!\!D_EXE!
    )
    echo.
    pause
    goto :eof
)
set "DEPLOY_SEL="
set /p "DEPLOY_SEL=请输入要部署的序号 [如 1 或 1,2 或 1 2 3；Y/all=全部部署；回车/N=取消]: "
if "!DEPLOY_SEL!"=="" (
    echo [一键部署] 已取消部署 ^(未输入选择^)。
    goto :eof
)
set "DEPLOY_SEL=!DEPLOY_SEL:,= !"
set "DEPLOY_SEL=!DEPLOY_SEL:;= !"
set "DEPLOY_TARGETS="
for %%S in (!DEPLOY_SEL!) do (
    if /i "%%S"=="N" goto :CANCEL_DEPLOY_LATEST
    if /i "%%S"=="0" goto :CANCEL_DEPLOY_LATEST
    if /i "%%S"=="q" goto :CANCEL_DEPLOY_LATEST
    if /i "%%S"=="Y" (
        set "DEPLOY_TARGETS="
        for /L %%I in (1,1,!FOUND_COUNT!) do set "DEPLOY_TARGETS=!DEPLOY_TARGETS! %%I"
    ) else if /i "%%S"=="all" (
        set "DEPLOY_TARGETS="
        for /L %%I in (1,1,!FOUND_COUNT!) do set "DEPLOY_TARGETS=!DEPLOY_TARGETS! %%I"
    ) else (
        if defined DEPLOY_ITEM_%%S set "DEPLOY_TARGETS=!DEPLOY_TARGETS! %%S"
    )
)
if "!DEPLOY_TARGETS!"=="" (
    echo [一键部署] 未识别到有效的部署序号，已取消。
    goto :eof
)
if not exist "!DEPLOY_DIR!" (
    echo [一键部署] 目标目录不存在，正在创建: !DEPLOY_DIR!
    mkdir "!DEPLOY_DIR!" >nul 2>&1
    if errorlevel 1 (
        echo [错误] 无法创建生产环境目录: !DEPLOY_DIR!
        goto :eof
    )
)
set "DEPLOY_OK=0"
set "DEPLOY_FAIL=0"
for %%I in (!DEPLOY_TARGETS!) do (
    set "D_EXE=!DEPLOY_ITEM_%%I!"
    if exist "!DIST_DIR!\!D_EXE!" (
        echo   [*] 正在检查并停用进程: !D_EXE! ...
        taskkill /f /im "!D_EXE!" >nul 2>&1
        timeout /t 2 /nobreak >nul
        echo   [*] 正在复制产物: !DIST_DIR!\!D_EXE! -^> !DEPLOY_DIR!\!D_EXE!
        copy /y "!DIST_DIR!\!D_EXE!" "!DEPLOY_DIR!\!D_EXE!" >nul
        if errorlevel 1 (
            echo   [失败] 部署失败 ^(请检查文件是否仍被占用^): !D_EXE!
            set /A "DEPLOY_FAIL+=1"
        ) else (
            echo   [成功] 已部署: !DEPLOY_DIR!\!D_EXE!
            set /A "DEPLOY_OK+=1"
        )
    )
)
echo --------------------------------------------------------------------------------
echo [一键部署完成] 成功: !DEPLOY_OK! 个 ｜ 失败: !DEPLOY_FAIL! 个 ｜ 目标: !DEPLOY_DIR!
echo ================================================================================
echo.
pause
goto :eof
:CANCEL_DEPLOY_LATEST
echo [一键部署] 已取消部署。
goto :eof

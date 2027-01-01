# -*- coding: utf-8 -*-
"""
启动脚本：支持后台自动应用对齐或启动图形管理 UI
用法：
1. 默认静默对齐并退出 (兼容原有 BAT/后台自动调用)
   python manage_window_layout.py
2. 启动可视化配置管理界面
   python manage_window_layout.py --ui (或 -ui)
"""

import sys
import os
import ctypes
import json

# keyboard and commonTips probe Windows versions during their first import.
# Install the manager-only compatibility shim before either import can spawn CMD.
_startup_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _startup_root not in sys.path:
    sys.path.insert(0, _startup_root)
from webTools.startup_console import install_quiet_version_probe
install_quiet_version_probe()

# 针对 Windows 控制台环境，防止 GBK 编码输出特殊字符或 Emoji 导致 UnicodeEncodeError 崩溃
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

def get_app_root() -> str:
    """获取程序物理根目录。"""
    current_dir = os.path.dirname(os.path.abspath(__file__)) # webTools
    parent_dir = os.path.dirname(current_dir) # stock_standalone
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
        
    is_frozen = getattr(sys, "frozen", False)
    is_nuitka = "__compiled__" in globals() or "NUITKA_ONEFILE_DIRECTORY" in os.environ or hasattr(sys, "nuitka_version")

    if is_frozen or is_nuitka:
        # 🚀 打包 EXE 模式：物理根目录永远 100% 锁定为 EXE 自身所在目录，严禁被外部继承的环境变量带偏！
        calculated_root = os.path.dirname(os.path.abspath(sys.executable))
        # 兼容若打包 EXE 置于 webTools 或 window_manager 子目录时的物理根目录提升
        if os.path.basename(calculated_root).lower() in ('webtools', 'window_manager'):
            calculated_root = os.path.dirname(calculated_root)
            if os.path.basename(calculated_root).lower() == 'webtools':
                calculated_root = os.path.dirname(calculated_root)
    else:
        # 源码开发调试模式：优先遵循显式指定的 INSTOCK_APP_ROOT，否则回退到开发工程物理根目录
        env_root = os.environ.get("INSTOCK_APP_ROOT")
        if env_root and os.path.exists(env_root):
            calculated_root = env_root
        else:
            calculated_root = parent_dir

    # 强制将当前进程的工作目录切换为定位到的绝对物理根目录，防止通过右键快捷菜单或计划任务等启动时导致的 CWD 不对
    try:
        os.chdir(calculated_root)
    except Exception:
        pass

    return calculated_root

_startup_app_root = get_app_root()

# 🚀 底层打包环境自适应机制：启动时确保 AI 对话限额配置自动自愈释放到程序物理根目录以支持持久化
try:
    from sys_utils import get_conf_path
    get_conf_path("chat_evidence.ini", base_dir=_startup_app_root)
except Exception:
    pass
_is_desktop_bridge_worker = (
    os.environ.get('PYQUANT3_CODEX_BRIDGE_WORKER') == '1'
    or os.environ.get('PYQUANT3_ANTIGRAVITY_BRIDGE_WORKER') == '1'
    or '--codex-bridge-worker' in sys.argv[1:]
    or '--antigravity-bridge-worker' in sys.argv[1:]
)
if not _is_desktop_bridge_worker:
    try:
        from window_manager.manager_crash_diagnostics import ManagerDiagnostics
        ManagerDiagnostics.get_instance(_startup_app_root).install()
    except Exception:
        pass



def attach_to_parent_console() -> bool:
    """
    针对 Windows 下无控制台 (noconsole / GUI 模式) 打包的 EXE，
    当用户通过 CMD / PowerShell 运行并带 -h 或 -cli 参数时，
    自动附加到调用者的控制台，确保 print 输出能在终端窗口中清晰可见。
    """
    try:
        ATTACH_PARENT_PROCESS = -1
        kernel32 = ctypes.windll.kernel32
        if kernel32.AttachConsole(ATTACH_PARENT_PROCESS):
            # 重定向 sys.stdout / sys.stderr 到终端标准输出设备
            sys.stdout = open('CONOUT$', 'w', encoding='utf-8', buffering=1)
            sys.stderr = open('CONOUT$', 'w', encoding='utf-8', buffering=1)
            return True
    except Exception:
        pass
    return False


def _run_codex_bridge_worker(worker_args):
    try:
        from run_desktop_strategy_bridge import main as run_codex_bridge
        run_codex_bridge(worker_args)
    except Exception:
        if '--catalog-check' not in worker_args:
            raise
        import traceback
        output = worker_args[worker_args.index('--catalog-check') + 1]
        with open(output, 'w', encoding='utf-8') as report:
            json.dump({'status':'failed','error':traceback.format_exc()}, report, ensure_ascii=False)
        raise SystemExit(1)


if os.environ.pop('PYQUANT3_CODEX_BRIDGE_WORKER', '') == '1':
    get_app_root()
    worker_args = os.environ.pop('PYQUANT3_CODEX_BRIDGE_ARGS', '')
    _run_codex_bridge_worker(json.loads(worker_args) if worker_args else sys.argv[1:])
    raise SystemExit(0)

if os.environ.pop('PYQUANT3_ANTIGRAVITY_BRIDGE_WORKER', '') == '1':
    get_app_root()
    from run_desktop_antigravity_bridge import main as run_agv_bridge
    worker_args = os.environ.pop('PYQUANT3_ANTIGRAVITY_BRIDGE_ARGS', '')
    run_agv_bridge(json.loads(worker_args) if worker_args else sys.argv[1:])
    raise SystemExit(0)


if __name__ == '__main__':
    import multiprocessing as mp
    mp.freeze_support()
    try:
        mp.set_start_method('spawn', force=True)
    except RuntimeError:
        pass

    app_root = get_app_root()

    if '--codex-bridge-worker' in sys.argv[1:]:
        worker_args = sys.argv[1:]
        worker_args.remove('--codex-bridge-worker')
        if not getattr(sys, 'frozen', False):
            strategy_root = os.path.join(app_root, 'stock-strategy')
            if strategy_root not in sys.path:
                sys.path.insert(0, strategy_root)
        _run_codex_bridge_worker(worker_args)
        sys.exit(0)

    if '--antigravity-bridge-worker' in sys.argv[1:]:
        worker_args = sys.argv[1:]
        worker_args.remove('--antigravity-bridge-worker')
        if not getattr(sys, 'frozen', False):
            strategy_root = os.path.join(app_root, 'stock-strategy')
            if strategy_root not in sys.path:
                sys.path.insert(0, strategy_root)
        from run_desktop_antigravity_bridge import main as run_agv_bridge
        run_agv_bridge(worker_args)
        sys.exit(0)

    # 1. 前置解析命令行参数
    use_ui = True
    is_help = False
    debug_mode = False
    autostart_action = None
    sync_action = None
    ag_action = None
    ag_target = None

    hide_mode = False

    for i, arg in enumerate(sys.argv[1:], 1):
        arg_lower = arg.lower()
        if arg_lower in ['-h', '--help', '/?', '-help']:
            is_help = True
        elif arg_lower in ['--noui', '-noui', '--cli', '-cli', '--apply', '-apply', '-c']:
            use_ui = False
        elif arg_lower in ['-hide', '--hide', '-min', '--min', '-hidetray']:
            hide_mode = True
            use_ui = True
        elif arg_lower in ['--autostart-on', '-autostart-on']:
            autostart_action = 'on'
            use_ui = False
        elif arg_lower in ['--autostart-off', '-autostart-off']:
            autostart_action = 'off'
            use_ui = False
        elif arg_lower in ['--autostart-status', '-autostart-status']:
            autostart_action = 'status'
            use_ui = False
        elif arg_lower in ['--sync-now', '-sync-now', '--sync', '-sync']:
            sync_action = 'now'
            use_ui = False
        elif arg_lower in ['--sync-force', '-sync-force']:
            sync_action = 'force'
            use_ui = False
        elif arg_lower in ['--sync-daemon', '-sync-daemon']:
            sync_action = 'daemon'
            use_ui = False
        elif arg_lower in ['--sync-status', '-sync-status']:
            sync_action = 'status'
            use_ui = False
        elif arg_lower in ['--ag-list', '-ag-list', '--ag-accounts', '-ag-accounts']:
            ag_action = 'list'
            use_ui = False
        elif arg_lower in ['--ag-switch', '-ag-switch']:
            ag_action = 'switch'
            use_ui = False
            if i < len(sys.argv) - 1:
                ag_target = sys.argv[i + 1]
        elif arg_lower in ['--ag-backup', '-ag-backup']:
            ag_action = 'backup'
            use_ui = False
        elif arg_lower in ['--ag-sync', '-ag-sync']:
            ag_action = 'sync'
            use_ui = False
        elif arg_lower in ['--ag-daemon', '-ag-daemon']:
            ag_action = 'daemon'
            use_ui = False
        elif arg_lower in ['--agent-hub', '-agent-hub', '--agenthub', '-agenthub']:
            ag_action = 'hub'
            use_ui = False
        elif arg_lower in ['--ag-refresh', '-ag-refresh']:
            ag_action = 'refresh'
            use_ui = False
        elif arg_lower in ['--ag-refresh-dry-run', '-ag-refresh-dry-run']:
            ag_action = 'refresh-dry-run'
            use_ui = False
        elif arg_lower == '-log':
            debug_mode = True
            if i + 1 < len(sys.argv):
                os.environ["APP_DEBUG"] = sys.argv[i + 1]

    # 2. 如果是命令行模式、帮助说明或调试模式，强制附加到父进程终端控制台以输出文字
    if not use_ui or is_help or debug_mode:
        attach_to_parent_console()

    # 3. 如果是请求 -h 帮助，输出帮助信息后立即退出
    if is_help:
        print("\n==== 桌面窗口坐标布局配置管理器 ====")
        print("用法: manage_window_layout.exe [参数]")
        print("\n默认行为:")
        print("  不加任何参数双击运行时，启动完整的图形化操作界面 (UI)。")
        print("\n可选参数:")
        print("  -h, --help            显示此帮助信息并退出。")
        print("  -hide, --hide, -min   托盘后台模式。以不弹出主窗口的形式后台启动 UI 并在任务栏托盘常驻待命（不自动应用布局）。")
        print("  -cli, -noui, -apply   纯命令行模式。不启动 UI 界面与托盘，直接在后台自动探测屏幕并应用窗口对齐。")
        print("  --autostart-on        开启 Windows 注册表开机自启（默认附带 -hide 不弹窗模式）。")
        print("  --autostart-off       关闭 Windows 注册表开机自启。")
        print("  --autostart-status    查询当前 Windows 注册表开机自启状态。")
        print("  --sync-now            立即执行一次 RamDisk 数据增量安全备份并退出。")
        print("  --sync-force          强制全量备份 RamDisk 数据（忽略指纹比对）并退出。")
        print("  --sync-daemon         以纯命令行控制台守护进程模式运行 RamDisk 自动同步。")
        print("  --sync-status         查询当前 RamDisk 自动同步配置与运行状态。")
        print("  --ag-list             查询本地 Antigravity 账户列表及当前生效状态。")
        print("  --ag-switch <email>   一键切换 Antigravity 账户并自动同步至 IDE。")
        print("  --ag-sync             立即执行一次从 Antigravity 到 Antigravity IDE 状态同步。")
        print("  --ag-backup           备份当前活跃 Antigravity 账户配置到本地配置库。")
        print("  --ag-daemon           以命令行守护进程模式运行 Antigravity 变动监听与自动同步。")
        print("  --ag-refresh          按配置立即执行一次 Antigravity 账户自动刷新保鲜与自动备份。")
        print("  --ag-refresh-dry-run  只读预览 Antigravity 自动刷新配置与待刷新候选账户。")
        print("  -log <level>          开启调试模式并指定级别 (例如: -log debug)。\n")
        sys.exit(0)

    if debug_mode:
        print(f"[DEBUG] App root resolved to: {app_root}")
        print(f"[DEBUG] sys.path: {sys.path}")
        print(f"[DEBUG] Environment APP_DEBUG set to: {os.environ.get('APP_DEBUG')}")

    # 确保 webTools 目录在 sys.path 中，以便可以作为 package 导入 window_manager
    current_dir = os.path.dirname(os.path.abspath(__file__))
    if current_dir not in sys.path:
        sys.path.insert(0, current_dir)

    from window_manager import (
        run_ui, ConfigManager, apply_layout_config, detect_display_config_name, 
        check_and_add_route, check_and_activate_existing_instance,
        is_autostart_enabled, set_autostart_enabled,
        RamDiskSyncConfig, RamDiskSyncEngine, RamDiskSyncWorker
    )

    # 4. 如果是处理开机自启命令行逻辑
    if autostart_action == 'on':
        success, msg = set_autostart_enabled(True)
        print(f"[AutoStart] {'[OK] ' if success else '[FAIL] '}{msg}")
        sys.exit(0 if success else 1)
    elif autostart_action == 'off':
        success, msg = set_autostart_enabled(False)
        print(f"[AutoStart] {'[OK] ' if success else '[FAIL] '}{msg}")
        sys.exit(0 if success else 1)
    elif autostart_action == 'status':
        enabled = is_autostart_enabled()
        print(f"[AutoStart] 注册表开机自启状态: {'[开启]' if enabled else '[关闭]'}")
        sys.exit(0)

    # 5. 如果是处理 RamDisk 同步命令行逻辑
    if sync_action in ['now', 'force']:
        sync_cfg = RamDiskSyncConfig()
        sync_eng = RamDiskSyncEngine(sync_cfg)
        print(f"\n[RamDisk Sync] 正在执行 {'强制全量' if sync_action == 'force' else '智能增量'} 同步备份...")
        print(f"  源目录: {sync_cfg.source_dir}")
        print(f"  备份目标: {sync_cfg.target_dir}")
        res = sync_eng.sync_once(force=(sync_action == 'force'), ignore_time_filter=True)
        print(f"  结果状态: {res.get('status')}")
        print(f"  详细消息: {res.get('message')}")
        if res.get('synced_files'):
            for sf in res['synced_files']:
                print(f"    -> 写入文件: {sf}")
        if res.get('failed_files'):
            for ff, err in res['failed_files']:
                print(f"    ❌ 失败: {ff} ({err})")
        print("[RamDisk Sync] 同步完成。\n")
        sys.exit(0 if res.get('status') in ['ok', 'skipped'] else 1)
    elif sync_action == 'status':
        sync_cfg = RamDiskSyncConfig()
        print("\n==== RamDisk 自动同步配置与状态 ====")
        print(f"  启用状态: {'[已启用]' if sync_cfg.enabled else '[已停用]'}")
        print(f"  巡检间隔: 每 {sync_cfg.sync_interval_sec} 秒")
        print(f"  源目录: {sync_cfg.source_dir}")
        print(f"  备份目录: {sync_cfg.target_dir}")
        print(f"  交易时段限制: {'是' if sync_cfg.only_trading_hours else '否'}")
        print(f"  交易时段: {sync_cfg.trading_hours}")
        print(f"  工作日限制: {'是' if sync_cfg.only_workdays else '否'}")
        print(f"  匹配通配符: {sync_cfg.file_patterns}")
        print(f"  备份模式: {sync_cfg.backup_mode}\n")
        sys.exit(0)
    elif sync_action == 'daemon':
        sync_cfg = RamDiskSyncConfig()
        sync_eng = RamDiskSyncEngine(sync_cfg)
        sync_worker = RamDiskSyncWorker(sync_eng)
        sync_worker.set_callbacks(
            on_status=lambda txt: print(f"[{time.strftime('%H:%M:%S')}] {txt}"),
            on_result=lambda r: print(f"[{time.strftime('%H:%M:%S')}] {r.get('message')}")
        )
        print(f"\n[RamDisk Daemon] 正在以控制台守护进程模式启动 (每 {sync_cfg.sync_interval_sec} 秒巡检)... 按 Ctrl+C 退出。\n")
        try:
            sync_worker.run()
        except KeyboardInterrupt:
            print("\n[RamDisk Daemon] 收到终止信号，正在退出...")
            sync_worker.stop()
        sys.exit(0)

    # 6. 如果是处理 Antigravity 账户与同步命令行逻辑
    if ag_action:
        from window_manager import (
            list_antigravity_accounts, get_current_antigravity_account,
            backup_current_antigravity_account, switch_antigravity_account,
            sync_antigravity_ide
        )
        if ag_action == 'list':
            curr = get_current_antigravity_account()
            accounts = list_antigravity_accounts()
            print("\n" + "=" * 65)
            print("  [Antigravity 账户列表与状态中心]")
            print("=" * 65)
            print(f"当前活跃账户: {curr.get('summary', '未登录/无有效账户')}\n")
            if not accounts:
                print("  [空] 未找到任何已配置的账户文件。")
            else:
                for idx, acc in enumerate(accounts, 1):
                    flag = "[当前激活] => " if acc["is_current"] else "            "
                    print(f"  {idx}. {flag}{acc['name']} <{acc['email']}>")
                    print(f"      文件: {acc['filename']} (最后更新: {acc['mtime_str']})")
            print("=" * 65 + "\n")
            sys.exit(0)

        elif ag_action == 'switch':
            if not ag_target:
                print("\n[Antigravity Switch] [错误] 请指定要切换的目标账户邮箱或名称，例如: --ag-switch hongyi2008@gmail.com\n")
                sys.exit(1)
            print(f"\n[Antigravity Switch] 正在切换至账户: {ag_target} ...")
            success, msg = switch_antigravity_account(ag_target, auto_sync=True)
            print(f"[Antigravity Switch] {'[OK] ' if success else '[FAIL] '}{msg}\n")
            sys.exit(0 if success else 1)

        elif ag_action == 'backup':
            print("\n[Antigravity Backup] 正在备份当前活跃账户...")
            success, msg, path = backup_current_antigravity_account()
            print(f"[Antigravity Backup] {'[OK] ' if success else '[FAIL] '}{msg}\n")
            sys.exit(0 if success else 1)

        elif ag_action == 'sync':
            print("\n[Antigravity Sync] 正在执行状态同步至 Antigravity IDE...")
            changed, msg = sync_antigravity_ide()
            print(f"[Antigravity Sync] {msg}\n")
            sys.exit(0)

        elif ag_action == 'daemon':
            print("\n[Antigravity Daemon] 正在以控制台守护进程模式启动变动监听与自动同步... 按 Ctrl+C 退出。\n")
            from window_manager import AntigravitySyncWorker
            worker = AntigravitySyncWorker(
                check_interval_sec=1.0,
                on_sync_callback=lambda m: print(f"[{time.strftime('%H:%M:%S')}] 🔄 [AutoSync] {m}")
            )
            worker.start()
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                print("\n[Antigravity Daemon] 收到终止信号，正在退出...")
                worker.stop()
            sys.exit(0)

        elif ag_action == 'hub':
            from window_manager.agent_hub_ui import main as run_agent_hub
            # 打包后模块 __file__ 位于 _MEI 临时目录，必须把启动器已经解析的
            # 实际工程根目录显式传入 Agent Hub，避免 Path.resolve() 访问失效路径。
            run_agent_hub(project_root=app_root)
            sys.exit(0)

        elif ag_action in ('refresh', 'refresh-dry-run'):
            from window_manager import antigravity_manager
            cfg = antigravity_manager.get_auto_refresh_config()
            print(
                f"\n[Antigravity AutoRefresh] enabled={cfg.get('enabled')} "
                f"time={cfg.get('schedule_hour', 3):02d}:{cfg.get('schedule_minute', 0):02d} "
                f"stale_days={cfg.get('stale_days', 3.0)} accounts={cfg.get('accounts')}"
            )
            if ag_action == 'refresh-dry-run':
                candidates = antigravity_manager.get_account_refresh_candidates()
                print(f"[Antigravity AutoRefresh DryRun] 候选刷新账户 ({len(candidates)} 个):")
                for c in candidates:
                    print(
                        f"  - {c['email']} age_days={c['age_days']} "
                        f"is_expired={c['is_expired']} expired_days={c['expired_days']} "
                        f"has_refresh={c['has_refresh_token']}"
                    )
                sys.exit(0)
            res = antigravity_manager.run_auto_refresh_cycle(force=True)
            print(f"[Antigravity AutoRefresh] {res.get('summary') or res.get('reason')}")
            for item in (res.get("results") or []):
                print(f"  - {item.get('email')}: {item.get('status')} | {item.get('message') or ''}")
            print("")
            sys.exit(0 if res.get("ran") else 1)

    # 7. 关键隔离：只有在启动 UI 模式时才去检查单实例并唤醒已有 UI 视窗；
    # 纯命令行 CLI 模式 (-cli) 绝对不去唤醒/打开 UI 窗口！
    if use_ui:
        if check_and_activate_existing_instance():
            sys.exit(0)

        if hide_mode:
            print("正在以 [后台托盘隐藏不弹窗模式] 启动桌面窗口布局管理器 UI...")
        else:
            print("正在启动桌面窗口坐标布局配置管理器 UI...")
        config_mgr = ConfigManager()
        success, route_msg = check_and_add_route(config_mgr)
        print(f"[Route Check] {route_msg}")
        run_ui(hide_window=hide_mode)
    else:
        print("\n检测到 -cli 命令行参数，正在后台自动探测并应用窗口对齐...")
        
        # 1. 尝试自适应恢复已存的多屏幕物理拓扑布局
        from window_manager import restore_display_configuration
        restored, msg = restore_display_configuration()
        print(f"[Screen Layout] {msg}")
        
        # 2. 实例化配置并探测推荐的分辨率方案名
        config_mgr = ConfigManager()
        success, route_msg = check_and_add_route(config_mgr)
        print(f"[Route Check] {route_msg}")
        rec_name = detect_display_config_name(config_mgr)
        print(f"当前系统匹配的最佳配置方案为: {rec_name}")
        
        # 3. 尝试应用窗口布局位置
        success = apply_layout_config(config_mgr, rec_name)
        if success:
            print("[OK] 窗口坐标布局自动对齐应用完成！\n")
        else:
            print(f"[Tips] 提示: 方案 '{rec_name}' 暂无任何窗口移动规则。")
            print("如需添加新窗口或录入屏幕，请直接双击运行本程序（或不在命令行加任何参数）。\n")
        try:
            from window_manager.manager_crash_diagnostics import ManagerDiagnostics
            ManagerDiagnostics.get_instance().shutdown(exit_source="CLI_COMPLETE", exit_code=0 if success else 1)
        except Exception:
            pass

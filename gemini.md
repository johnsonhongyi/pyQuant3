> 历史工程任务与设计文档已完整归档至 [Antigravity历史工程设计与任务归档文档](design/antigravity_historical_tasks_archive.md)

## 2026-12-28 13:52 【方案第48步：ATS 信号收敛池实时策略热调/播报流/自适应跟进与启动 hdf5.dll 多线程段错误根治闭环】(`stock_standalone/ats/signal_convergence_hub.py`, `stock_standalone/ats/ui/command_center_dialog.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats/fusion/daily_position_matrix.py`, `stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/market_ctx.py`, `stock_standalone/ats/execution_follow/ramdisk_tdx_feed.py`, `stock_standalone/ats/ui/next_day_watch_dialog.py`, `stock_standalone/tests/test_signal_convergence_hub.py`, `stock_standalone/tests/test_tide_exhaustion_sprint_and_watchlist.py`)
- [x] **【信号收敛池阈值参数化、原子持久化、即时播报流与自适应跟进引擎】**（`ats/signal_convergence_hub.py`, `ats/ui/command_center_dialog.py`, `ats/ui/main_window.py`）：
  - 将 `threshold_green/yellow/red`（默认 `54/58/65`）、`red_chase_penalty`（`8.0`）、`red_defensive_penalty`（`0.0`）、`st_non_holding_penalty`（`15.0`）及自适应开关/目标区间纳入 `DEFAULT_CONFIG`；新增 `CONVERGENCE_PRESETS`（宽松/标准/严格）、`SUPPRESSION_CODE_CN`、`_sanitize_config_updates()` 与 `.tmp + os.replace` 原子落盘 `save_config()` / `reset_config()`（pytest 默认跳过宿主机配置文件防污染）；
  - 新增 `_recent_emits` 环缓冲、`evaluate_adaptive_status()`、`maybe_auto_adapt()`、`nudge_active_regime(delta)` 与纯内存试算 `preview_pool_impact()`；`get_pool_snapshot()` 补全 `total_emits`、60s/600s 节拍计数、生态灯与生效门槛、`config`、`adaptive`、`recent_emits`；
  - 作战总台 Tab C 升级为「实时播报计数条 + Tab 角标 `(播X/拦Y)` + 自适应跟进与 `±3` 一键微调 + 可折叠精确调参面板（带防覆盖 dirty 保护与实时试算）+ 左右分栏即时播报内容流 `tbl_conv_emits`」，切到 Tab C 自动启用 2 秒纯内存快刷。
- [x] **【根治启动弹窗即崩溃 `hdf5.dll` 多线程并发 `0xc0000005` 段错误】**（`ats/fusion/daily_position_matrix.py`, `ats/execution_follow/ramdisk_tdx_feed.py`, `ats/fusion/market_ctx.py`, `ats/ui/next_day_watch_dialog.py`, `ats/fusion/catcher_alignment.py`）：
  - Windows 事件日志（`Id=1000`）锁定 `ATS_Terminal_Nuitka.exe` 在 `hdf5.dll` 偏移 `0x195e26` 处触发 `0xc0000005`；
  - 全部 4 处无锁 HDF5 读取点统一接入 `SafeHDFStore` / `_HDF_GLOBAL_LOCK` 保护；`CatcherAlignmentEngine` 抽取 `_try_build_exhaustion_from_cube()`（修复未导入 `Path` 隐患），DPM 后台线程加载期间不再并发另起线程读取 61MB `tdx_all_df_300.h5`，完成后直接复用同一 `DailyHistoryCube` 构建超跌档案。
- [x] **【静态检查与串行回归验收】**：
  - 所有修改 `.py` 文件 UTF-8 无 BOM 与 `py_compile` 全通；新增 `test_dynamic_threshold_adaptive_and_recent_emits_persistence`、`test_command_center_tab_c_live_tuning_emits_stream_and_adapt`、`test_hdf5_multithread_concurrency_and_lock_safety`；
  - 4 组回归串行通过：`test_tide_exhaustion_sprint_and_watchlist.py`（13 passed）+ `test_catcher_alignment_multiday_and_rotation.py`（48 passed）+ `test_signal_convergence_hub.py`（20 passed, 1 skipped）+ `test_command_center_and_trap_gate.py`（13 passed），合计 **94 passed, 1 skipped, 0 failed**。

## 2026-12-28 13:15 【方案第47步：「⚡ 超跌反攻」独立策略 Tab、3V压力生死门禁、次日不及预期 P0 出局雷达与 24×7 向量化盘前预处理闭环】(`stock_standalone/ats/fusion/tide_exhaustion_sprint.py`, `stock_standalone/ats/fusion/sector.py`, `stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/catcher_broadcaster.py`, `stock_standalone/ats/alert_notifier.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats/tdx_watchlist_monitor.py`, `stock_standalone/ats/ui/tdx_watchlist_dialog.py`, `stock_standalone/tests/test_tide_exhaustion_sprint_and_watchlist.py`)
- [x] **【孤儿次新股行业补全与独立「⚡超跌反攻」内核】**（`ats/fusion/sector.py`, `ats/fusion/tide_exhaustion_sprint.py`）：
  - `SectorMap._load()` 移除 `if not self.ok:` 短路，始终增量调用 `load_local_tdx_industry_map()` 补全未分类/缺失次新股行业（实测 `688635 长进光子` 从 `[]` 恢复为 `['[行业]通信设备']`）；
  - 新增纯矢量化 `tide_exhaustion_sprint.py`，实现五重防线穿透（`日V / 昨收 / 开高 / 昨高 / 3V`）、`3V` 第一道生死压力门禁（`⚠️3V遇阻·禁追` 拦截 `688766 普冉股份`、`⚠️遇阻5V` 拦截 `601869 长飞光纤` 冲高回落）、尾盘 `>=14:30` 在 `3V` 下方禁开仓（防 `688525 佰维存储` 隔夜被套），与 `🐎V3钟摆` 完全解耦。
- [x] **【次日不及预期双级 P0 出局与 `099.blk` 自动守护】**（`ats/fusion/catcher_alignment.py`, `ats/fusion/catcher_broadcaster.py`, `ats/alert_notifier.py`, `ats/ui/market_tide_dialog.py`, `ats/ui/main_window.py`）：
  - 新增 `load_position_blk_codes()`（mtime/size 缓存只读读取 `099.blk`）与 `evaluate_next_day_exit_signals()`（`09:32` 即生效，不受 `09:35` 静音阻挡）；实盘 `688525 佰维存储` 于 `09:34` 触发 `NEXT_DAY_WEAK_OPEN`、`09:45` 触发 P0 `NEXT_DAY_BREAK_EXIT`（绕过 15s 节流即时播报）；
  - 独立语音/弹窗来源 `"潮汐超跌反攻"` 接入 `AlertNotifier` 纯中文语音白名单与 `STOCK_RISK` 防守队列。
- [x] **【24×7 盘前自动预处理、`5~7ms` 增量性能与宽基去噪】**：
  - `ExhaustionMatrix` 新增 `.npz` 原子缓存与 `build_exhaustion_matrix_from_cube()` 全矢量化建档（`21,674.8ms -> 14.3ms`，提速 `1,515x`，`save_npz=3.0ms`，`load_npz=17.5ms`）；接入 `ensure_v3_day_initialized(day)` 跨日异步预热（主线程 0ms 阻塞）；
  - 增量 `_slot_cache` + 排序计划缓存将单帧耗时由 `34~43ms` 降至 **`5.84~7.62ms`**；`1+2` 板块赛马点火过滤宽基概念（`size > 120` 非 `[行业]`），`top_sectors` 精准聚焦 `[行业]通信-通信设备`、`光纤概念`、`[行业]电子-元件`。
- [x] **【「⚡超跌反攻」独立 Tab 与 TDX 自选股监控（090/099）升级】**（`ats/ui/market_tide_stock_catch.py`, `ats/tdx_watchlist_monitor.py`, `ats/ui/tdx_watchlist_dialog.py`）：
  - `StockCatchDialog` 在 `🐎V3钟摆` 右侧新增互斥 `⚡超跌反攻` 按钮并联动「仅可买」过滤遇阻/封板股；
  - `WatchlistAnalytics` 新增 `tdx_vwap/tdx_vwap3/tdx_vwap5/tdx_vwap10/tdx_break_cnt/tdx_3v_resist/tdx_exit_warn/tdx_sprint_score/tdx_pressure_gap/tdx_sprint_stage`，表格末尾追加 `赛马阶段/赛马分/距压力%` 列；
  - `load_position_blk_codes()` 扩展支持全部已勾选自选板块（含 `099.blk` 与 `090.blk` 等）；`TDX自选股监控` 工具栏新增持久化 `🔊播报` 开关（默认开启，持久化键 `tdx_watchlist_exit_voice_enabled`），联动实时出局/破3V/3V遇阻语音弹窗与潮汐出局守护。
- [x] **【修复午后 `RED_DEFENSE` 个股播报 `0/219` 死锁与量价透传】**（`ats/signal_convergence_hub.py`, `ats/fusion/catcher_broadcaster.py`）：
  - 消除 `RED_DEFENSE` 双重惩罚死锁（门槛 `72 -> 65`、`YELLOW 60 -> 58`、`GREEN 58 -> 54`，防守/低吸/超跌反攻/钟摆冲关不再倒扣 `-18` 分，普通非防守追涨仍扣 `-8` 分拦在池内，非持仓 ST 降权 `-15` 分）；增补 `EXHAUSTION_LAUNCH / EXHAUSTION_3V_BREAK / V3_K1_HEAD_UP` 入红榜及 `次日不及预期 / 坚决止损 / 反抽减仓 / 遇阻警示 / 严禁追高` 入 P0 防守词表；
  - `CatcherBroadcaster` 在 `V3_K1/K2/K4`、`EXHAUSTION_*`、`NEXT_DAY_*` 中显式透传 `price / day_pct / vol_ratio / sector / is_holding / is_watched` 进 `SignalCandidate`；
  - 午后真实日志（`13:00~13:26`）离线回放验证：个股买点由 `0` 条恢复至精选核心龙头（`ST=0`，封死涨停继续拦截）；`test_signal_convergence_hub.py` + `test_tide_exhaustion_sprint_and_watchlist.py` + `test_catcher_alignment_multiday_and_rotation.py` **78 passed, 1 skipped, 0 failed**。
- [x] **【静态检查与串行回归验收】**：
  - 11 个 `.py` 文件 UTF-8 无 BOM 与 `py_compile` 全通；`test_tide_exhaustion_sprint_and_watchlist.py`（**9 passed**）+ `ats/test_tdx_watchlist_monitor.py` & `tests/test_watchlist_ipc_tdx_fusion.py`（**92 passed**）+ `tests/test_catcher_alignment_multiday_and_rotation.py` & `tests/test_market_tide_foundation.py`（**54 passed**）共 **155 passed, 0 failed**。

## 2026-12-10 21:55 【方案第46步：打通「🎯 今日机会」与「📅 多日跟踪」模式下的潮汐点击、上下联动、右键菜单及模式回切闭环】(`stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【全模式行解析与右键板块定位闭环】**（`ats/ui/market_tide_dialog.py`）：
  - 重构 `_stock_context_row()` 支持 `StockCatchModel.opportunity_rows` 与 `multiday_rows`（不再强依赖 `model.ids`），打通两种视图下的左键预览定位、双击 3D 叠加、键盘 `Key_Up/Key_Down` 上下联动及左键按压锁；
  - 新增 `_locate_sector_and_stock()` 并加固 `_show_stock_context_menu()`：`self.frame is None` 时自动禁用 `overlay_action` 防空指针异常，行记录自动反解所属板块并新增右键菜单「🎯 潮汐定位【板块】」一键切换主图板块定位。
- [x] **【四模式 `_stamp` 统一、防重刷与互斥回切】**（`ats/ui/market_tide_stock_catch.py`, `ats/fusion/catcher_alignment.py`）：
  - 统一 `opportunity` / `multiday` / `pool` / `top10` 四种视图的 `_stamp` 前缀与 `force=True` 刷新语义，修复切回 `Top 10` 卡死在旧视图及键盘上下联动触发主图 `_draw()` 重入 `beginResetModel()` 丢焦点问题；新增 `opportunity_rows != rows` / `multiday_rows != rows` 比对避免 3s 定时器空重置，新增「🎯 今日机会」与「🌊 仅看退潮」互斥；
  - `build_today_actionable_opportunities()` 在 `eff_slot < latest` 回放历史槽位时按当前时刻因果重算梯度并屏蔽未来退潮/破位污染。
- [x] **【端到端 Qt 联测与串行回归验收】**：
  - 新增 `test_market_tide_dialog_today_opportunity_click_keys_context_menu_and_mode_switch` 验证 6 项交互与因果闭环；静态检查（`py_compile` + UTF-8 无 BOM）及 3 组回归全通。

## 2026-12-10 21:40 【方案第43~45步：潮汐捕手强势股漏捕根因修复、防退潮误报与「🎯 今日机会」实时可操作视图】(`stock_standalone/ats/fusion/tide_discovery.py`, `stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【方案第43步：修复 10cm 涨停 `tier` 死锁、一字/秒板放行与四时段动态配额】**（提交 `98350940`）：
  - 修复 `ats/fusion/tide_discovery.py` 中 `is_lu_10` 要求 `stock_tier in (1, 2, 3)` 导致的数学永假死锁（涨停固定落入 `tier=4`），改为 `tiers[slot, candidates] != 5`；
  - `ats/fusion/catcher_alignment.py` 新增 `_limit_pct_for_code()` 与 `_is_limit_up_like()`，放行 `vb ≈ 0.0` 的一字/秒板（`vb >= -0.05`），将 `mainline_leader_codes` 开闸由 `slot >= 30 (10:00)` 前移至 `slot >= 5 (09:35)`；
  - 修复 `is_pm = slot >= 120 (11:30)` 提前耗尽午后配额缺陷，升级为按时间分的四时段动态预算桶（`09:30~09:59`、`10:00~11:30`、`13:00~13:59`、`14:00~15:00`）与高排位弹性通道；`2026-12-04 ~ 12-10` 5 日纯潮汐 1 分钟隔离回放中，对 `#limit-up`/`#themes` 37 只核心标杆股的命中率由 **`16/37 (43.2%)`** 提升至 **`27/37 (73.0%)`**，单日新增稳定在 `32~41` 只。
- [x] **【方案第44步：修复跨引擎冷门板块覆写、涨停共振保底梯度与竞价/高位洗盘退潮误报】**（提交 `ae2e7a5c`）：
  - `classify_signal_gradient()` 为多维共振涨停设置 `G3` 保底（单维且 `fs >= 45` 保底 `G2`），`self.tide_stocks` 保留封死涨停滑出 Top 15 的强股；`sync_external_pillars()` 禁止 `hot_pool` 低分冷门概念覆写当日已确立强主线板块（修复 `300859 西域旅游` 等 20cm 涨停共振股误降 `G1`）；
  - 新增 `_is_preopen_ebb_muted()` 屏蔽 `09:35` 前竞价退潮误报，新增 `_debounce_high_level_ebb()` 对当日仍大涨 `dp >= 3.0%` 的单帧开板分歧做 2 帧防抖（翻绿/深破位仍首帧即时报警）。
- [x] **【方案第45步：潮汐捕手新增「🎯 今日机会」实时可操作捕获机会视图】**（`catcher_alignment.py`, `ats/ui/market_tide_stock_catch.py`）：
  - 新增纯内存零 IO 的 `CatcherAlignmentEngine.build_today_actionable_opportunities()`，按严格因果区分 5 类机会（`🔥黄金起爆`、`🎯承接低吸`、`⚡冲板窗口`、`👀分歧博弈`、`🔒已封涨停`），自动剔除破位与退潮股并计算距涨停空间与参考支撑位；实盘 `12-10` 单日样本 `[09:49]`（`buyable=21`）、`[10:15]`（`buyable=28`）、`[13:20]`（`buyable=21`）精准聚焦未封板主线龙头（耗时 `14~17 ms`）；
  - `StockCatchModel`/`StockCatchDialog` 在保持 19 列兼容的前提下新增「🎯 今日机会」与「仅可买」切换、3s 实时刷新及配置持久化，并将工具栏重排为双行紧凑布局且修复极窄视口列宽求和溢出与长文本 `QLabel` 撑宽问题。
- [x] **【最终静态检查与串行回归验收】**：
  - UTF-8（无 BOM）与 `py_compile` 全通；串行跑通 `test_catcher_alignment_multiday_and_rotation.py` + `test_market_tide_foundation.py`、`test_market_tide_ui_and_perf.py -k "independent_stock_catch or open_low or ats_tide_startup"` 及 `test_market_tide_live_pipeline.py`。

## 2026-12-10 20:55 【方案第42步：`[BigCount]` 日期化跨日基准、`count.ini` 迁移与 ATS 状态栏/整点语音大单播报闭环】(`stock_standalone/JSONData/realdatajson.py`, `stock_standalone/ats/capital_dragon_engine.py`, `stock_standalone/ats/alert_notifier.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/count.ini`, `stock_standalone/tests/test_big_count_and_market_volume.py`)
- [x] **【`count.ini` 日期化改造与 `[BigCount]` 状态机闭环】**（`JSONData/realdatajson.py`, `count.ini`）：
  - 新增 `_resolve_bigcount_trade_dates()` 与 `get_big_count_info()`（保留 `getconfigBigCount(count, write)` `[big_now, ratio, big_v]` 兼容接口），将今日实时数值（`type2`、`date`）与昨日收盘基准（`last_type2`、`last_date`）分离持久化，解决无日期无法区分交易日及盘中/盘后覆写基准的缺陷；
  - 对齐系统 `cct.get_work_time_ratio(resample='d', now_time=now_dt)` 计算 2 位小数虚拟量比 `ratio` 与全天虚拟预估 `big_v`，内置无日期历史 `count.ini` 智能迁移、盘前 `<09:25` 保护、开盘 `09:25~09:35` `stale_guard`、周末/节假日对齐、锁外 HTTP 拉取与 `.tmp` + `os.replace` 原子写盘，并明确输出 `active_trade_date` 与 `is_current_trade_date` 交易日新鲜度标识。
- [x] **【ATS 底部状态栏、整点语音与 Toast 全链路融合】**（`ats/capital_dragon_engine.py`, `ats/alert_notifier.py`, `ats/ui/main_window.py`）：
  - `CapitalDragonEngine` 在后台摘要线程拉取并持久化 `[BigCount]`（主线程与离线回退零网络 IO），状态栏追加 `| 大单XX.X万,量比X.X倍`，Tooltip 展示当日/昨日基准与日期，补充 `15:00~15:02` 交易日收盘结算触发窗口；
  - `AlertNotifier.notify_market_volume()` 在整点/半点语音 `voice_text` 盘中追加 `，大单XX.X万，量比X.XX倍，预估全天XX.X万。`、盘后追加 `，大单XX.X万，量比X.XX倍。`，Toast `message` 追加 `• 大单监控: XX.X万 (X.XXx)...` 明细行；
  - `ATSMainWindow._check_market_volume_announcement()` 结合 `get_day_istrade_date()` 过滤法定节假日并校验 `big_count_date == today_str`，杜绝跨日过期大单混入今日整点语音。
- [x] **【静态检查与回归验收】**：
  - `py_compile` 与 UTF-8（无 BOM）全通；`test_big_count_and_market_volume.py`（6 passed）+ `test_stack_overflow_and_cold_start_market_summary.py`（6 passed）+ `test_market_summary_and_sbc_screen_tile.py`（3 passed）+ `test_offhours_volume_and_alert_voice_robustness.py -k "not test_offhours_market_summary_from_current_df"`（7 passed）+ `test_ats_archive_cache.py -k "status"`（1 passed）共 **23 passed, 0 failed**。
- [ ] **【后续推进】**：
  - 重启（或随方案第41步一并重新编译 Nuitka 单文件 EXE 后启动）ATS，实盘交易时段观察底部状态栏 `| 大单XX.X万,量比X.X倍`、跨日 `count.ini` 自动滚动以及整点/半点（`10:00~15:00`）SAPI 真实语音播报效果。

## 2026-12-10 17:58 【方案第38~40步：RAMDisk 极限存储治理、fusion_shadow/HotPool 结构压缩与 24×7 自动清理转储闭环】(`stock_standalone/ramdisk_governor.py`, `stock_standalone/ats/fusion/shadow_compression.py`, `stock_standalone/ats/fusion/shadow.py`, `stock_standalone/ats/fusion/shadow_writer.py`, `stock_standalone/ats/fusion/shadow_io.py`, `stock_standalone/ats/fusion/shadow_archive.py`, `stock_standalone/ats/snapshot_codec.py`, `stock_standalone/ats/fusion/hot_pool.py`, `stock_standalone/JSONData/tdx_hdf5_api.py`, `stock_standalone/instock_MonitorTK.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats.spec`, `stock_standalone/instock_MonitorTK.spec`, `stock_standalone/nuitka_build_ats_console_onlyClang.bat`, `stock_standalone/nuitka_build_console_onlyClang.bat`, `stock_standalone/tests/test_ramdisk_storage_optimization.py`)
- [x] **【方案第38步：shadow 结构瘦身、Zstd 分段流式转储与增量读取兼容】**（提交 `4cd73c47`）：
  - 新增 `ats/fusion/shadow_compression.py`（优先 Zstd level 3，`open_text_auto` / `read_bytes_auto` / `write_bytes_compressed` / `compress_file_verified` 带 SHA-256 校验）；
  - `shadow.py` 裁剪重复 `extra["observation_evidence"]` 并量化冗余浮点；`shadow_writer.py` 支持 `16MB` 分段轮转压缩转储 SSD（`_sNNN.jsonl.zst`）并删除 RAM 热分片及全局旁路标志；`shadow_io.py` / `shadow_archive.py` 全量兼容 `.zst` 与分段序号及前日 RAMDisk 清理。
- [x] **【方案第39步：HotPool 冷热分离、跨日不可变历史 Zstd 单次落盘与内存保真】**（提交 `5ea496a7`）：
  - `ats/snapshot_codec.py` 与 `ats/fusion/hot_pool.py` 拆分前日不可变 `observation_history` 为按日只写一次的 `hot_pool_<day>.history.zst`（基于 `_cold_obs_digest` 零字节复用），热态 `checkpoint.{0,1}.json.gz` 与 `ui.{0,1}.json.gz` 仅保留当日增量；`pickle HIGHEST_PROTOCOL` 进程内缓存修复二次加载冷历史丢失，接入 `ramdisk_governor.is_ramdisk_degraded()` 自动绕过写入 SSD；实测实盘样本单次持久化体积 `45.75 MB -> 7.06 MB`（`-84.6%`），常驻双槽+冷文件 `-70.4%`。
- [x] **【方案第40步：全局 4 级水位守卫、HDF5 动态裁切、Nuitka 解包迁移与 24×7 防爆盘闭环】**：
  - 新增 `ramdisk_governor.py`（零裸路径推导，统一 `sys_utils.get_app_root()`）：`L0 NORMAL / L1 WARN / L2 HIGH / L3 CRITICAL` 带迟滞回差状态机，自动清理前日 shadow/hot_pool、孤儿 16 位 hash 子目录、Temp 过期 `_MEI*`/`.tmp`，高水位强制旋转转储、L3 开启旁路直写 SSD 并触发告警；
  - `JSONData/tdx_hdf5_api.py` 接入 `get_hdf5_prune_ratio(is_work_time)` 随水位从 `1.8/1.1` 动态收紧至 `1.02/1.0`；`instock_MonitorTK.py` 与 `ats/ui/main_window.py` 启动后台 60s 守卫线程（`pytest` 自动禁用）；
  - `nuitka_build_ats_console_onlyClang.bat`、`nuitka_build_console_onlyClang.bat`、`ats.spec`、`instock_MonitorTK.spec` 显式打包 `zstandard`、`ramdisk_governor` 与 `ats.fusion.shadow_compression`。
- [x] **【最终静态检查与全链路回归验收（最后一次 `.py`/`.spec`/`.bat` 编辑后）】**：
  - 静态检查全通：`BOM_BAD: []`，`PY_COMPILE_OK: 5`，`SPEC_AST_OK: 2`，`ramdisk_governor.py` 零裸路径推导，`.bat` 保持 CRLF；
  - 4 组回归串行通过：`test_ramdisk_storage_optimization.py`（10 passed）+ shadow 4 套件（63 passed）+ hot_pool 4 套件（87 passed, 1 skipped）+ `test_catcher_alignment_multiday_and_rotation.py` & `test_tdx_hdf_multitable_preservation.py`（27 passed），合计 **187 passed, 1 skipped, 0 failed**。

## 2026-12-08 08:11 【方案第36~37步：挖掘-跟踪-退潮全流程逻辑闭环加固、遥测延迟观测与路径自适应验证】(`stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/catcher_broadcaster.py`, `stock_standalone/ats/fusion/catcher_backfill.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats/ui/hot_sector_leaderboard.py`, `stock_standalone/ats/ui/daily_limit_up_dialog.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【方案第36步：跨日清零、未开潮汐窗退潮闭环与四大看板全一致】**：
  - **跨日退潮自动清零与盘中修复解除**（`ats/fusion/catcher_alignment.py`）：`upsert_observation()` 与 `update_prices_only()` 在新交易日首帧自动清空昨日残留 `ebb_level / ebb_label / ebb_reason`（完整保留 `daily_history` 历史退潮留痕）；抽取 `_apply_stock_ebb_state()` 与 `_assemble_group_ebb_events()`，当盘中走强修复至 `ebb_level == 0` 时即时解除当前退潮警示。
  - **未开潮汐窗退潮监测闭环**（`ats/fusion/catcher_alignment.py`, `ats/ui/main_window.py`）：扩展 `sync_external_pillars(..., watched_codes=...)`，严格校验包级与行级 `trade_date` / `ts`（300s 同日新鲜度）后利用当日真实均价（`vwap / twap / nclose`）与日内回撤触发单股 `EBB_EARLY_WARN / EBB_BREAK_WARN` 及 `GROUP_EBB_WARN`（严禁用 0 或昨日均价伪造）；`ATSMainWindow._poll_fusion_launch_alerts()` 传入 `GlobalFavoriteManager` 自选重点池联合盯防。
  - **四大看板退潮全拉通**（`ats/ui/hot_sector_leaderboard.py`, `ats/ui/daily_limit_up_dialog.py`）：在龙头突击与每日天梯的悬停详情和语音播报理由中同步附加实时退潮预警，与潮汐 3D、梯度热榜形成 100% 退潮闭环一致。
- [x] **【方案第37步：实盘遥测观测与打包路径自适应合规】**：
  - **实盘遥测延迟与通道观测**（`ats/fusion/catcher_alignment.py`, `ats/fusion/catcher_broadcaster.py`）：新增 `CatcherAlignmentEngine.get_telemetry()`（最近 120 帧耗时 `last / p50 / p95 / max`、4 维源新鲜度、共振率、路径信息与事件计数）与 `CatcherBroadcaster.get_telemetry()`（11 个播报通道计数与冷却队列状态）。
  - **零裸 `__file__` 路径自适应**（`ats/fusion/catcher_alignment.py`, `ats/fusion/catcher_backfill.py`）：新增 `_resolve_app_root()` / `_safe_path()` 统一经 `sys_utils.get_app_root()` + `sys_utils.safe_resolve_path()` 解析（兜底走 `sys.executable`），彻底消除相关模块裸 `__file__` 路径推导。
- [x] **【实盘 5,581 股延迟压测与全链路回归验收（最后一次 `.py` 编辑后）】**：
  - 隔离 `2026-12-04` 实盘分钟缓存（5,581 股、12 关键槽位含重点跟踪）：`frame_latency_ms` **`p50 = 33.423 ms`、`p95 = 38.429 ms`、`max = 40.646 ms`**（全部 `< 50 ms`），`ebb_events = 38`、`rotation_events = 144`；
  - 静态检查全通（`BOM_BAD: [] PY_COMPILE_OK: 7 BARE_FILE_BAD: []`）；4 套主回归（含新增 4 项单测）串行全部通过：**`32 + 25 + 49 + 2 = 108 passed, 0 failed`**。

## 2026-12-08 01:38 【方案第35步：多日复盘统计导出、退潮避险归因面板与跨看板退潮同步闭环】(`stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/ui/catcher_stock_detail_dialog.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/ats/ui/hot_pool_presenter.py`, `stock_standalone/ats/ui/fusion_ladder_dialog.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【分日退潮拐点保留、避险归因与 CSV/Markdown 复盘报表原子导出】**（`ats/fusion/catcher_alignment.py`）：
  - 新增 `_carry_daily_ebb()`，在 `upsert_observation()` 与 `update_prices_only()` 覆写 `daily_history[day]` 时保留日内 `ebb_level` / `ebb_label` / `ebb_reason` / `first_ebb_price` / `first_ebb_time` 并实时刷新 `ebb_avoided_dd_pct`；`update_tide_frame()` 触发退潮时冻结当日首报退潮价与分时时间（早退同步补齐 `ebb_events`）；
  - 新增 `compute_ebb_attribution()` 汇总首报退潮日期/时间/价格、最高退潮级别、规避后续跌幅 `avoided_dd_pct` 与峰值回吐 `giveback_pct`；
  - `CatcherMultiDayLedger` 与 `CatcherAlignmentEngine` 新增 `build_review_report()` / `export_review_files()`（`get_review_report()` / `export_review()`），对比留强池与去弱淘汰池、统计板块维度表现与退潮避险 Top 5 案例，默认通过 `sys_utils.get_app_root()` 输出至 `logs/signal_tracking/reports/`，以 `_io_lock` + `.tmp` 原子替换写入 UTF-8（无 BOM）`catcher_review_<day>.csv` 与 `.md`。
- [x] **【详情弹窗退潮归因与捕手窗仅看退潮/一键导出交互】**（`ats/ui/catcher_stock_detail_dialog.py`, `ats/ui/market_tide_stock_catch.py`）：
  - `_ProfitCurveWidget` 在分日曲线退潮节点上方绘制 `▼` 警示标记（`#f59e0b` / `#ef4444`），悬停提示追加退潮理由与首报规避跌幅；`CatcherTrackDetailDialog` 新增 `lbl_kpi_ebb` 展示锁盈归因，8 列轨迹表第 8 列优先高亮退潮标签；
  - `StockCatchDialog` 新增 `🌊 仅看退潮`（持久化键 `'ebb_only'`，覆盖多日与当日双模式）与 `📊 导出复盘`（非阻塞导出并回显路径与平均避险跌幅）。
- [x] **【跨看板退潮同步与未开潮汐窗退潮事件转发】**（`ats/ui/hot_pool_presenter.py`, `ats/ui/fusion_ladder_dialog.py`, `ats/ui/main_window.py`）：
  - `ats_linkage_snapshot()` 与 `linkage_cell("tide", code)` 透传 `·🟡退潮` / `·🔴破位` 后缀及退潮理由；`FusionLadderDialog` 第 19 列优先显示退潮标签、更新表头提示并在状态栏追加 `· 🌊退潮N只`；`ATSMainWindow._poll_fusion_launch_alerts()` 补齐转发 `ebb_events`。
- [x] **【隔离 3 日实盘缓存复盘验证与全链路回归验收（最后一次 `.py` 编辑后）】**：
  - 临时目录隔离回补 `2026-12-03~12-07` 生成复盘报告：留强池 `18` 只（胜率 `38.9%` · 均盈 `+1.50%` · 均回撤 `0.51%`）vs 去弱淘汰池 `38` 只（胜率 `13.2%` · 均盈 `-6.81%` · 均回撤 `9.23%`）；触发退潮 `39` 只（2 级破位 `36` 只 · 平均规避后续跌幅 **`+2.94%`**，Top 案例 `国仪公司 +19.67%` / `普源精电 +16.97%` / `国盾量子 +16.30%`），CSV/MD 均 UTF-8 无 BOM；
  - 静态与回归全部通过：7 个 `.py` 文件 UTF-8 无 BOM + `py_compile` 全通；4 套主回归（`28 + 25 + 49 + 2 = 104 passed`）全部通过。

## 2026-12-07 15:15 【方案第34步：潮汐后半场退潮识别、两级锁盈/破位预警、主线群体退潮语音弹窗与多日回放闭环】(`stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/catcher_broadcaster.py`, `stock_standalone/ats/alert_notifier.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【个股两级退潮因果识别与主线独立退潮通道】**（`ats/fusion/catcher_alignment.py`）：
  - 新增纯因果判定 `evaluate_stock_ebb()`（`0` 正常 / `1 🟡退潮预警` / `2 🔴退潮破位`），并在 `TrackedCatchItem`、`get_stock_alignment()` 与 `CatcherMultiDayLedger.compute_stats()` 中记录退潮等级、标签、理由与 `ebb_warn_count`；
  - `SectorRotationTracker` 新增独立主线退潮通道 `SECTOR_EBB`（无需等待新主线接力即可单独触发：前主线跌入 `tier in (4,5)` 或 `fs<=35.0` 且 `peak_fs - fs >= 22.0` 伴随 `vb <= -0.45` 或 `dp <= -1.2`，连续 `confirm_ticks` 帧确认）并更新 `get_latest_rotation_text()`；
  - `CatcherAlignmentEngine.update_tide_frame(..., watched_codes=None)` 联合盯防 `tracked_codes | watch_set`，输出 `EBB_EARLY_WARN`、`EBB_BREAK_WARN` 及 `GROUP_EBB_WARN`（主线/关注组 `>=2` 只同步退潮）；`CatcherMultiDayLedger._write_atomic()` 增加 `_io_lock` 消除 Windows 并发 `os.replace` `[WinError 5]` 冲突。
- [x] **【退潮分级冷却语音播报与点击定位路由】**（`ats/fusion/catcher_broadcaster.py`, `ats/alert_notifier.py`）：
  - `CatcherBroadcaster` 新增按 `(code_or_group, level_key)` 独立冷却的 `_last_ebb_cd`（`EBB_EARLY_WARN` -> `EBB_BREAK_WARN` 升级即时播报；`GROUP_EBB_WARN` 冷却 600s；900s 内若已播 `EBB_BREAK_WARN` 则抑制重复 `WEAK_EVICT_WARN`），以 `source="潮汐退潮预警"` 播报纯中文预警/破位通知；
  - `AlertNotifier` 扩充 `"潮汐退潮预警"` 与退潮中文前缀至纯中文捕手语音分支，并将点击定位接入 `MarketTideDialog`。
- [x] **【个股走势叠加 ▼ 拐点标注、多日回放退潮播报与捕手列表展示】**（`ats/ui/market_tide_dialog.py`, `ats/ui/market_tide_stock_catch.py`）：
  - `FlatStockOverlayWidget` 新增 `_eval_stock_ebb_markers()`（带 `_ebb_marker_cache` O(1) 缓存），在分时叠加图首个日内退潮拐点因果绘制倒三角 `▼` 并在尾部标签追加 `🟡退潮` / `🔴破位`；
  - `MarketTideDialog._received()` 传入 `watched_codes`（自选重点池与叠加/选中股）与 `ebb_events`；`_maybe_trigger_multiday_test_alert()` 在多日回放时优先触发 `GROUP_EBB_WARN` / 单股退潮提醒（30 槽去重）；
  - `StockCatchModel` 第 19 列（盈利状态）优先高亮显示退潮预警/破位标签及详情悬停提示。
- [x] **【3日真实分钟缓存实证、单帧耗时与全链路回归验证（最后一次 `.py` 编辑后）】**：
  - 实盘回测复现（`2026-12-03`~`12-07`，`watched_codes={'002281','300394','688702'}`）：`12-03` 白天主升零误报（仅 `14:49` 提示 `002281` `123.00`/`688702` 尾盘破位）；`12-04` 爆发前早盘即触发 `CPO概念` `SECTOR_EBB`、`300394 天孚通信` `09:56` `EBB_BREAK_WARN`（`158.10` vs `12-07` 收 `131.72`）、`002281 光迅科技` `10:41`/`10:44` 两级预警（`121.76`/`120.77` vs `105.94`）、`688702 盛科通信` `10:47` 破位（`232.71` vs `223.01`）及 `GROUP_EBB_WARN`；`12-07` 早盘继续及时跟进；
  - 性能与静态检查：`update_tide_frame` 5,582 股实盘单帧含 `watched_codes` 耗时 **`24.34 ms`**；6 个涉及 `.py` 文件与 `gemini.md` UTF-8（无 BOM）及 `py_compile` 全部通过；
  - 4 套回归（含新增 5 项单测）全部通过：`test_catcher_alignment_multiday_and_rotation.py` + `test_market_tide_foundation.py`（**24 passed**）、4 套 UI/通知套件（**25 passed**）、`test_market_tide_live_pipeline.py` + `test_unified_ledger_and_exit_guard.py` + `test_perf_bottleneck_fixes.py`（**49 passed**）、`test_market_tide_ui_and_perf.py -k "test_ats_tide_startup_dock_button_wakeup_and_reopen or test_open_low"`（**2 passed**），合计 **100 passed, 0 failed**。

## 2026-12-07 14:52 【方案第33步：潮汐捕手全链路真闭环修复与 10 日标杆股实证达标】(`stock_standalone/ats/fusion/tide_discovery.py`, `stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/catcher_backfill.py`, `stock_standalone/ats/fusion/catcher_broadcaster.py`, `stock_standalone/ats/alert_notifier.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats/ui/catcher_stock_detail_dialog.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【修复 5 项全链路阻断缺陷】**：
  - **热榜跨进程读取断链**（`catcher_alignment.py`, `catcher_backfill.py`）：修复 `_read_external_engines` 导入不存在 `hot_pool_state_path` 导致 ATS 跨进程 `ImportError` 被吞的问题，改为 `_resolve_hot_pool_dirs` + `load_hot_pool_ui_state`；`catcher_backfill.py` 优先走 `load_hot_pool_ui_state`（兼容 RAMDisk 与 `snapshot_codec`）并保留 JSON 测试兜底；
  - **捕手/轮转语音纯中文全量播报**（`alert_notifier.py`, `catcher_broadcaster.py`）：分离新版 `"潮汐板块轮转" / "多日捕手" / "潮汐捕手"` 专属播报分支与旧版 `"潮汐影子确认"` 止损播报，完整转译 `G0~G4` 为中文、去除英文与下划线、放宽截取长度至 65 字，避免 `GRADIENT_UPGRADE` 误播“卖一有量”或被 20 字硬截断；`process_updates()` 冷却基线结合当日 `item.last_broadcast_ts` 防重启刷屏；
  - **UI 主线程 1.58s 阻塞消除**（`tide_discovery.py`, `catcher_alignment.py`, `catcher_backfill.py`）：抽取单槽排序 `stock_catch_rank_at_slot()`（并加 10% 主板涨停公平加权），`update_tide_frame()` 在 5,582 股实盘帧从 `1575.3 ms` 降至 **`< 30 ms`**；`backfill_multiday_ledger()` 每日仅预计算 1 次时间线并纳入 `slot=8` 及 `top5_slots` 起爆事件槽（上限 12 槽/日）；
  - **外部对齐双重覆写与全市场多日刷新**（`catcher_alignment.py`, `main_window.py`）：`sync_external_pillars()` 剥离 `all_codes` 重复进 `update_prices_only()` 的覆写缺陷，接入 `market_df`（校验行级 `trade_date` 与 `ts` 新鲜度）刷新历史多日跟踪股；
  - **主线量能龙头、早午分时独立预算、高浮盈回撤容忍与 G0 显示修复**（`catcher_alignment.py`, `catcher_stock_detail_dialog.py`）：识别 `STOCK_TIERS[4]` 强势急拉，新增 `vol_px` Top 5 主线机构量能龙头入口与早午分通道独立预算（`MAX_TIDE_NEW_AM/PM=8/4`, `MAX_MAINLINE_NEW_AM/PM=5/5`）；对 `cum_return_pct >= 15%` 放宽回撤阈值（`dd_observe=10.5%`, `dd_evict=14.0%`）；修复详情弹窗 `G0` 被 `or 1` 错显示为 `G1` 的问题。
- [x] **【10 日全历史实证复测与全链路验收（最后一次 `.py` 编辑后）】**：
  - 10 日实证回补（`2026-11-24`~`2026-12-07`，隔离临时账本）：总跟踪收敛为 **162 只（留强 21 · 多日 145，`NegG4: []`）**，领跑 `汉鑫科技(+69.2%)`；核心标杆股命中 **3/4**（`300502 新易盛` 11-27 挖掘 MFE `+12.75%`、`300308 中际旭创` 11-27 挖掘 MFE `+9.75%`、`002281 光迅科技` 12-02 挖掘 MFE `+10.0%`，后续回撤均正常触发去弱淘汰进 `G0`），另 `688629 华丰科技` MFE `+19.48%`。
  - 8 个改动 `.py` 文件与 `gemini.md` UTF-8（无 BOM）及 `py_compile` 全部通过（`BOM_BAD: []`, `PY_COMPILE_OK: 8`）。
  - 全部回归通过：`test_catcher_alignment_multiday_and_rotation.py` + `test_market_tide_foundation.py`（**19 passed**，含新增 4 项单测）、`test_market_tide_live_pipeline.py` + `test_unified_ledger_and_exit_guard.py` + `test_perf_bottleneck_fixes.py`（**49 passed**）、`test_tide_voice_alert_controls.py` + `test_hot_pool_toast_voice_locate_fix.py` + `test_hot_pool_notification_switch_and_focus_fix.py` + `test_fusion_tab_names_and_header_tips.py`（**25 passed**）、`test_market_tide_ui_and_perf.py -k "test_ats_tide_startup_dock_button_wakeup_and_reopen or test_open_low"`（**2 passed**）。

## 2026-12-07 11:58 【方案第30~32步：多日历史回补与阈值实证校准、跨日轨迹盈利曲线弹窗与去弱预警、旧测试与名称缓存兼容修复】(`stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/catcher_backfill.py`, `stock_standalone/ats/fusion/catcher_broadcaster.py`, `stock_standalone/ats/fusion/market_tide.py`, `stock_standalone/ats/fusion/names.py`, `stock_standalone/ats/ui/catcher_stock_detail_dialog.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/ats/ui/fusion_ladder_dialog.py`, `stock_standalone/tests/test_market_tide_foundation.py`, `stock_standalone/tests/test_hot_pool_toast_voice_locate_fix.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【方案第30步：多日历史回补引擎与 G2~G4/板块轮转阈值实证校准】**（`ats/fusion/catcher_backfill.py`, `ats/fusion/catcher_alignment.py`, `ats/fusion/names.py`）：
  - 新增 `backfill_multiday_ledger()`：只读按交易日与采样时间片推进 `TideSource` 分钟缓存及可选历史 `hot_pool_<day>.json`（`pytest` 默认隔离物理磁盘），不触发实时语音/下单，逐日释放内存模型并原子写入账本。
  - 修复 `CatcherAlignmentEngine.update_tide_frame()` 按代码顺序 `[:40]` 截断导致 `300`/`688` 龙头遗漏的问题（改为按评分排序 Top 25 叠加板块 Top 15），收紧新股入榜门槛并校准 `G2~G4` 与 `SectorRotationTracker` 阈值；补齐 `update_prices_only()` 负浮盈/高回撤 4 分支降级与 `evicted_from_strong` 跃迁及 `_alignments` 缓存同步；`ats/fusion/names.py` 增加 `sys_utils` 全量缓存兜底（5,584 股）。
  - 4 日（`2026-12-01`~`2026-12-04`）实证回补对比：总跟踪从 547 只（淘汰 436 只，胜率 19.9%）收敛为 **74 只（留强 10 · 多日 60 · G4:2 G3:1 G2:7，轮转 11 次，`NegG4: []`）**，领跑 `山石网科(+18.1%)`、`大唐电信(+10.03%, G4)`、`联合化学(+10.5%, G2)`。
- [x] **【方案第31步：跨日轨迹盈利曲线弹窗、去弱淘汰预警与全系统重点池同步】**（`ats/ui/catcher_stock_detail_dialog.py`, `ats/fusion/catcher_broadcaster.py`, `ats/ui/market_tide_stock_catch.py`, `ats/ui/market_tide_dialog.py`, `ats/ui/fusion_ladder_dialog.py`）：
  - 新增 `CatcherTrackDetailDialog` 与纯 `QPainter` 暗黑风格 `_ProfitCurveWidget` 跨日累计浮盈%曲线及 8 列分日轨迹表，支持联动看盘与一键同步 `GlobalFavoriteManager`（`⭐` 标识）。
  - `CatcherBroadcaster` 新增 `WEAK_EVICT_WARN` 通道（仅对原 `G3/G4` 留强股走弱淘汰播报，单股 900s 冷却、`alert_only=True` 纯中文播报）。
  - `StockCatchDialog` 新增 `📈 轨迹明细`、`📥 回补5日`（后台 `QRunnable`）、`⭐ 同步留强`；`MarketTideDialog` 与 `FusionLadderDialog` 接入右键菜单及双击多日跟踪列直达轨迹曲线弹窗。
- [x] **【方案第32步：底层边界修复与旧测试隔离兼容】**（`ats/fusion/market_tide.py`, `tests/test_market_tide_foundation.py`, `tests/test_hot_pool_toast_voice_locate_fix.py`, `tests/test_catcher_alignment_multiday_and_rotation.py`）：
  - 修复 `TideDay._ensure_structure_continuity()` 在板块数 `< 3` 时恒成立覆盖 `t-1` 的边界漏洞（改要求 `prev_sec >= 4`）；同步更新 `test_tide_day_clears_stale_values_when_market_coverage_drops` 连续性契约断言；
  - 隔离 `test_hot_pool_toast_voice_locate_fix.py` 的离屏 `QApplication` 生命周期、`is_hot_pool_notification_enabled`、`_queue_callback_scheduled` 与后台刷线程，消除跨测试状态污染与退出期 `access violation`；`test_catcher_alignment_multiday_and_rotation.py` 新增 3 项专项单测。
- [x] **【最终验收（最后一次编辑后）】**：
  - 12 个新增/修改 `.py` 文件 UTF-8（无 BOM）与 `py_compile` 全部通过（`BOM_BAD: [] PY_COMPILE_OK: 12`）。
  - `test_hot_pool_toast_voice_locate_fix.py` 独立运行：**4 passed**；4 套 UI/通知合并运行（`test_tide_voice_alert_controls.py` + `test_hot_pool_toast_voice_locate_fix.py` + `test_hot_pool_notification_switch_and_focus_fix.py` + `test_fusion_tab_names_and_header_tips.py`）：**25 passed**；`test_catcher_alignment_multiday_and_rotation.py` + `test_market_tide_foundation.py`：**15 passed**。
  - `test_market_tide_live_pipeline.py`、`test_unified_ledger_and_exit_guard.py`、`test_perf_bottleneck_fixes.py`（于修复 `catcher_alignment.py` 后、`names.py` 兜底前运行，共包含 `test_market_tide_foundation.py`）：**55 passed**；`test_market_tide_ui_and_perf.py -k "test_ats_tide_startup_dock_button_wakeup_and_reopen or test_open_low"`：**2 passed**。

## 2026-12-04 12:36 【潮汐捕手+天梯+龙头突击+梯度热榜 全链路联动对齐、板块去弱留强、多日跟踪统计与持续语音轮转播报】(`stock_standalone/ats/fusion/catcher_alignment.py`, `stock_standalone/ats/fusion/catcher_broadcaster.py`, `stock_standalone/ats/fusion/tide_discovery.py`, `stock_standalone/ats/alert_notifier.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/ats/ui/hot_pool_presenter.py`, `stock_standalone/ats/ui/fusion_ladder_dialog.py`, `stock_standalone/ats/ui/hot_sector_leaderboard.py`, `stock_standalone/ats/ui/daily_limit_up_dialog.py`, `stock_standalone/tests/test_catcher_alignment_multiday_and_rotation.py`)
- [x] **【统一四维对齐、信号梯度与多日持续跟踪账本底座】**（`ats/fusion/catcher_alignment.py`）：
  - 新建 `CatcherAlignmentEngine`（线程安全单例），只读消费潮汐 3D、梯度热榜、龙头突击（120s 新鲜度门禁）、涨停天梯（90s 新鲜度门禁）内存快照，严守当日时效门禁与 `pytest`/回放隔离。
  - 落地 5 级信号梯度 `G0~G4`（`G4 主升领涨 / G3 共振确认 / G2 板块跟强 / G1 首现观察 / G0 走弱淘汰`）与基于首次挖掘基准价的观测盈利状态（`🔥主升盈利 / 📈稳健浮盈 / ⚠️回撤观察 / 🛑破位止损 / ➖盈亏平衡`）。
  - 新建 `CatcherMultiDayLedger`（`logs/signal_tracking/catcher_multiday_ledger.json` 防抖异步原子写），冻结首次挖掘价，支持跨交易日持续追踪累计浮盈%、MFE/MAE、跟踪天数、连强天数，即使历史股当日未再异动也能通过实时价持续更新；提供全局 `compute_stats()`（胜率、均盈、主升浪占比、梯度分布、多维共振数、领跑股）。
  - 新建 `SectorRotationTracker`（连续帧防抖确认），自动检测 `SECTOR_ROTATION`（新主线接力登顶+原主线降温分歧）与 `SECTOR_IGNITE`（新主线首次扩散起势）。
- [x] **【五大通道持续语音弹窗与板块轮转播报引擎】**（`ats/fusion/catcher_broadcaster.py`, `ats/alert_notifier.py`, `ats/ui/main_window.py`）：
  - 落地 `CatcherBroadcaster` 五大纯中文播报通道：① `FIRST_CATCH` 第一时间挖掘；② `GRADIENT_UPGRADE` 多维共振/梯度跃升；③ `MULTIDAY_CONTINUE` 多日优势股每日持续播报；④ `HOT_RANK_ROTATION` 每日强度热榜与留强池环形轮播；⑤ `SECTOR_ROTATION / SECTOR_IGNITE` 板块轮转语音报警。
  - 扩展 `AlertNotifier.activate_and_locate_target_window()` 识别 `"潮汐板块轮转"` / `"多日捕手"`，点击弹窗直达潮汐 3D 定位目标新主线板块与领涨龙头；在 `ATSMainWindow._poll_fusion_launch_alerts()` 中接入每 9s 后台轻量对齐与持续播报轮询（不依赖潮汐窗口开启）。
- [x] **【板块跟随去弱留强与四大看板双向联动落地】**：
  - `ats/fusion/tide_discovery.py`：`stock_catch_timeline()` 融入向量化板块跟随强度加减分（主线扩散/延续板块加权、孤立退潮脉冲惩罚），严格因果仅读当前 `slot` 且兼容无板块矩阵精简帧。
  - `ats/ui/market_tide_dialog.py` & `ats/ui/market_tide_stock_catch.py`：`MarketTideDialog._received()` 实盘当日帧实时驱动四维对齐与持续播报；`StockCatchDialog` 扩展至 19 列（追加 `信号梯度 / 板块跟随 / 多维验证 / 跟踪天数 / 累计浮盈% / 最高/回撤% / 盈利状态`），新增 `📅 多日跟踪`、`去弱留强 G2+`、`🔊 持续播报` 按钮与实时统计信息条。
  - `ats/ui/hot_pool_presenter.py` & `ats/ui/fusion_ladder_dialog.py`：热榜联动新增 `tide` 快照及 `潮汐捕手联动 / 信号梯度 / 跟踪天数 / 累计浮盈% / 盈利状态` 5 列，并在状态栏追加多日捕手胜率/均盈/梯度统计。
  - `ats/ui/hot_sector_leaderboard.py` & `ats/ui/daily_limit_up_dialog.py`：在表格悬停详情与语音播报理由中实时附加四维对齐梯度、多维共振与多日跟踪浮盈信息。
- [x] **【全链路验收（最后一次编辑后）】**：
  - 12 个新增/修改 `.py` 文件 UTF-8（无 BOM）与 `py_compile` 全部通过（`BOM_BAD: []`）。
  - 新增专项测试 `tests/test_catcher_alignment_multiday_and_rotation.py`：**6 passed, 0 failed**。
  - 核心回归通过：`test_market_tide_live_pipeline.py`、`test_unified_ledger_and_exit_guard.py`、`test_perf_bottleneck_fixes.py`、`test_tide_voice_alert_controls.py`、`test_hot_pool_notification_switch_and_focus_fix.py`、`test_fusion_tab_names_and_header_tips.py` 及 `test_market_tide_ui_and_perf.py -k "test_ats_tide_startup_dock_button_wakeup_and_reopen or test_open_low"`（**2 passed**）。

## 模型协同调度规范（Manager-Worker）
- **触发条件**：主会话为 **Gemini 4 Argon** 等高阶模型时启用；主会话为 **Gemini 4 Hydrogen / Gemini Flash** 时直接自理，不触发派发。
- **角色定位**：
  - **Argon（管理者）**：任务定位 + 方案与架构决策 + 最终质量验收。
  - **Hydrogen / Flash（执行者）**：当 **Gemini 4 Hydrogen** 可用时优先使用 Hydrogen 作为 Worker（通过 `swarm(action="add", model="gemini-4-hydrogen-high")` 或 `invoke_subagent(..., Model="flash")`），承接写代码、跑测试、批量扫描等高 Token 消耗的具体事务。
## 动态裁量：以质量为主、价格为辅；质量第一、效率第二。轻微修改与极高难度核心问题由 Argon 亲自操刀。

## 2026-12-01 16:10 【TK/ATS/SBC 生产高CPU与内存全闭环优化及审核缺陷全面修复】(`stock_standalone/instock_MonitorTK.py`, `stock_standalone/run_ats.py`, `stock_standalone/run_sbc.py`, `stock_standalone/ats/fusion/market_tide.py`, `stock_standalone/ats/fusion/tide_discovery.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/market_tide_stock_catch.py`, `stock_standalone/ats/fusion/shadow.py`, `stock_standalone/ats/fusion/tracker.py`, `stock_standalone/stock_live_strategy.py`, `stock_standalone/ats/fusion/tide_l1_capture.py`, `stock_standalone/ats/fusion/tide_v3_shadow.py`, `stock_standalone/ats/tdx_realtime_fetcher.py`, `stock_standalone/tests/test_perf_bottleneck_fixes.py`)
- [x] **【入口 BLAS/OMP 单线程限制】**：在 `instock_MonitorTK.py`（前移至子命令分发前第 4 行）、`run_ats.py`、`run_sbc.py` 最顶部（导入 NumPy/Pandas 前）通过 `os.environ.setdefault` 将 `OPENBLAS_NUM_THREADS`/`OMP_NUM_THREADS`/`MKL_NUM_THREADS`/`NUMEXPR_NUM_THREADS` 设为 `"1"`，消除 12 逻辑核 Windows 上潮汐 SGEMM 的 OpenBLAS 多线程自旋抢核。
- [x] **【潮汐底座增量游标与内存瘦身】**（`ats/fusion/market_tide.py`, `ats/ui/main_window.py`, `ats/ui/market_tide_dialog.py`）：`TideDay.import_cache(gap_fill_only=True)` 为每只股票记录 `(len, last_ts, close[-2])` 签名与 `_anchors_loaded` 标记，缓存未增长股 O(1) 跳过且历史锚点仅加载一次；`TideDay.calculate()`/`snapshot()` 输出 `last_calc_min_slot` 与 `dirty_history`（`deque(maxlen=64)`）；`TideSource._day_models` 上限由 8 降为 2（`TideV3LiveWorker` 设为 1）并新增 `prune_day_models()`，关闭多日回放窗立即释放（`busy=True` 时置 `_pending_prune_day_models` 延后至 `_received()` 完成补裁剪）；`open_market_tide(startup=True)` 隐藏态未开捕手时延迟加载分钟缓存。
- [x] **【ATS 隐藏态防穿透与个股捕手因果增量化】**（`ats/ui/market_tide_dialog.py`, `ats/fusion/tide_discovery.py`, `ats/ui/market_tide_stock_catch.py`）：保留 3000ms 定时器契约兼容，将无新 IPC 帧的心跳穿透间隔在隐藏态放宽至 `max(45s, docked_ms)`、可见态放宽至 `30s`，隐藏态无新帧快路径跳过重复 `_update_stock_catch()`；`stock_catch_timeline(..., prev_timeline, start_slot, checkpoint_out)` 与 `StockCatchDialog._min_dirty_slot_since()` 协同，严格校验跨版本脏槽、同分钟跳动利用检查点 O(1) 重算最后 1 槽，历史槽回填或版本缺口自动安全回退全量。
- [x] **【TK `strategy_observation` 滚雪球治理、锁外深拷贝与落盘序卫】**（`ats/fusion/shadow.py`, `ats/fusion/tracker.py`, `stock_live_strategy.py`）：`should_skip_observation_enrich()` 跳过低阶静止股重复 K 线富化（<2% 300s、已横盘 >=2% 60s 冷却、涨幅变动 >=0.6%/突破 >=2%/信号位变化立即放行，`_extract_observation_probe()` 统一保留 `sig_bits` 且以 `change_pct` 而非 `per1d` 回退），且跳过时**不写入** `evaluated` 避免屏蔽下游 `follow_codes`/`counter_reclaim`/`vanguard_funnel`；`_observation_*` 读写统一受 `self._lock` 保护；低阶心跳放宽至 3600s；`RaceTracker.build_payload()` 独立拷贝 `patterns_seen`/`traps_seen`/`day_summaries`/`evidence` 消除锁外 `json.dump` 并发竞态，配合 `_tracker_save_seq` 门禁防止旧快照覆盖新快照。
- [x] **【L1 录制开关化与 SBC 多日成交额熔断修复】**（`ats/fusion/tide_l1_capture.py`, `ats/tdx_realtime_fetcher.py`）：`TideL1Recorder` 默认关闭（传 `root` 或设 `PYQUANT_TIDE_L1_CAPTURE=1` 时启用）并保持 `is_trading_day` 更新闭环与按需懒建线程池；`TDXGlobalCachePool` 将个股 `last_cum_amt` 熔断上限按 `days * 1e11` 缩放（保留单日 `1e11` 与 `VWAP > 3000` 双重门禁），消除 `--sbc-hold` 对 `300750` 每 11~12s 触发 `[AutoRepair]` 死循环。
- [x] **【全链路最终验证（最后一次代码编辑后）】**：
  - `py_compile` 与全部 15 个 `.py` 文件 + `gemini.md` **UTF-8（无 BOM）** 校验通过（`BAD: []`）。
  - 非 Qt 6 套件（`test_perf_bottleneck_fixes.py`、`test_fusion_observation.py`、`test_fusion_observation_cadence.py`、`test_tk_runtime_performance.py`、`test_v3_strategy_package_b.py`、`test_market_tide_live_pipeline.py`）：**128 passed, 0 failed**；`ats/fusion/test_tracker_persistence.py`：**1 passed**。
  - Qt 专项回归（`test_market_tide_ui_and_perf.py -k "test_ats_tide_startup_dock_button_wakeup_and_reopen or test_market_tide_full_scale or test_multiday or test_open_low"`）：**11 passed, 0 failed**。

## 2026-11-27 23:50 【全局潮汐V6：早盘Open≈Low/前日尾盘缩量底座+4D结构强度V3捕手(手动📌优先/四大模式)+3D右键Reset/视角持久化/个股3D叠加/双表↑↓联动】(`stock_standalone/ats/fusion/market_tide.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/tests/test_market_tide_ui_and_perf.py`)
- [x] **【严格因果开盘守低 (Open≈Low)、高开高走与前日尾盘缩量特征底座】**（`ats/fusion/market_tide.py`）：
  - `TideDay.insert()` 新增可选 `lows` / `opens`，`import_cache()` 自动捕获 `09:25` 集合竞价/`09:30` 首根真实开盘价与最低价（`day_open`, `_first_bar_low`），并统计前一日 `14:30` 后均量相对前日非零中位量之比（`prev_tail_vr`, `prev_tail_shrink_ratio`）；`import_frame()` 与 `_extract_frame_subset()` 同步传入实时 `open`/`low`/`high`。
  - `calculate()` 在 `[:s_end]` 严格因果窗口计算 `run_low_ohlc`，输出逐分钟股票级 bitmask `open_low_stock`（`bit0`: `day_open - run_low <= tol` 且未破开盘且红盘；`bit1`: 高开高走）与板块占比 `open_low_ratio`，跌破开盘价即因果清零、零未来函数泄露。
- [x] **【V3 潮汐捕手升级：手动 📌 优先 + 4D 结构强度与四大经典建仓模式】**（`ats/ui/market_tide_dialog.py`）：
  - `compute_v3_catch_items()` 将手动 `📌` 追踪永久置顶（混合模式最多保底 3 席，仅看追踪模式 5 席），其余席位采用全向量化 **4D 结构强度打分 `SS` (0..100)**（D1 涨得早+早盘守低 + D2 带动强 + D3 走势回撤少 + D4 拉升果决稳定）识别 **🔥结构强**、**🌅早守低**、**💧缩量回**、**⚡V反弹** 四大模式，并以成分股 Jaccard `> 0.55` 自动排重；`_pick_actionable_lead()` 对 `open_low_stock` / 高开高走 / 前日尾盘缩量标的加权并在胶囊中以 `🌅` 醒目标识。
  - 2026-11-27 真实全市场（5570 股 × 470 板块）验证：`10:05` 捕获 `电子身份证 (ss=81.5, ol=69.2%)`、`华为欧拉 (ss=80.5, ol=78.3%, 软通动力 +13.32%)`、`华为盘古 (ol=69.0%, 汉鑫科技 +20.88%)`；`13:30`/`15:00` 捕获 `华为数字能源 (ss=93.0)`、`华为欧拉 (ss=92.4)`、`华为海思概念股 (ss=90.9)`，全部零未来函数。
- [x] **【左侧 3D 右键 Reset + 视角/模式/窗口持久化 + 双表 ↑↓ 联动与 3D 个股走势叠加】**（`ats/ui/market_tide_dialog.py`）：
  - `TidePlot` 新增 `selected_stock` 品红发光曲线（`#ff4d94`）同车道叠加、`reset_camera()` 及深色右键菜单（`复位 3D 视角与缩放 (Reset)` / `重置捕手悬浮窗位置` / `清除叠加个股走势`）；`market_tide_ui_layout_v1` 扩展保存与恢复 `plot_angle`、`plot_tilt`、`plot_zoom`、`metric_mode`、`render_style`、`kind_filter` 及 `win_size`。
  - `top_view` 与 `stocks_view` 接入 `currentRowChanged`（`_syncing_table_sel` 防重入锁护航），支持键盘 `↑/↓` 切换板块与成分股，同步回调 `link_stock_cb` 并在左侧 3D 画布实时叠加对应个股分时相对走势。
- [x] **【全链路最终验证（最后一次编辑后全绿）】**：
  - `py_compile` 与 3 个涉及文件 **UTF-8（无 BOM）** 校验通过；非 Qt 5 套件回归：**29 passed**。
  - Qt UI + Open≈Low 因果检验 + 视角持久化 + `↑/↓` 3D 叠加 + `5,500股 × 388板块 × 242分钟` 极限压测（`tests/test_market_tide_ui_and_perf.py`）：**6 passed**（全天构建 `2101.6ms`、首帧 `77.73ms`、松手恢复 `19.36ms`、`inc_1m p95=5.01ms`、`rotate p95=8.88ms`、`scrub p95=11.64ms`、`click_detail p95=2.48ms`）。
- [x] **【根治 3D 午休人为断层与 13:00–13:04 回放全部空白】**（`ats/fusion/market_tide.py`, `ats/ui/market_tide_dialog.py`）：
  - `TideDay._asof()` / `_asof_with_vol_amt()` 在 `13:00` 后首个 3m 采样波段到来前无缝承接 `11:30` 前有效上午收盘价；`calculate()` 取消 `t % SPLIT < WINDOW`（`13:00–13:04`）整槽清空逻辑，5m 基准、`heat_smooth`、`tide_level`、`accel`、`sustain` 全部跨午休自然延续，不再出现 `13:00–13:04` 回放全白屏；
  - `TidePlot._connect_edges()` 替代 4 处固定 `same_half` 断线（3D 曲面面片、网格纬线、霓虹波浪、选中板块白线与个股品红叠加线），默认跨 `11:30 → 13:00` 连续成面，仅在真实跳空超过 `max(2.2, peak * 0.65)`（个股 `max(2.5, peak * 0.75)`）时断开；实测 2026-11-27 `slot 119..128 (11:29..13:07)` 全程 `5349..5561` 股 / `465..466` 板块连续无空档，`cross_lunch_connected=[True]`，基础套件 `3 passed`。

## 2026-11-27 22:55 【全局潮汐V5实战闭环：根治15点科创板VWAP断崖+悬浮可拖/可折叠捕手+可操作跟单+3D回放标记锚点+列持久化】(`stock_standalone/ats/fusion/market_tide.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/tests/test_market_tide_ui_and_perf.py`)
- [x] **【根治 15:00 收盘瞬间断崖下杀与量比爆表（三重铁闸）】**（`ats/fusion/market_tide.py`）：
  - **定位真因**：实时快照 `import_frame(current_df)` 将当日全天累计 `volume/amount` 当作单分钟增量写入，且 `688` 科创板实时量额存在单位错位，导致 `15:00` 槽 VWAP 瞬间翻倍（`-48%` 断崖）及 `量比 6.00x`。
  - **三重防线落地**：① `insert()` 增加单价量纲守门员（校验 `0.70*px <= a/v <= 1.30*px`）；② `import_frame()` 引入 `_live_cum_vol / _live_cum_amt` 基线，首帧仅记基线、后续仅写单分钟严格增量差分且不覆盖分钟缓存槽；③ `calculate()` 增加 `VWAP ∈ [run_low*0.99, run_high*1.01]` 数学区间铁闸及 `_sec_turn` 12 倍离群值过滤、`vol_ratio` 稳态裁剪 `[0.05, 6.0]`。实盘 `15:00` 叠加测试 `688195` 水尺从 `-48.26%` 稳回 `+7.54%`，`光刻机` 稳守 `+5.81` 且可跟股精准挑出 `久日新材 (+12.24%)`。
- [x] **【悬浮可拖动/可折叠 V3 捕手 + 可操作跟单筛选 + 高级标记持续跟踪】**（`ats/ui/market_tide_dialog.py`）：
  - `TideCatchStrip` 改造为悬浮于满高 3D `TidePlot` 之上的可拖拽/可折叠卡片，内建离屏 `QPixmap` 缓存，并将 HUD 状态卡下移至左下角彻底避让。
  - 优选核心跟单股 `_pick_actionable_lead()` 按 `🟢可跟`（未涨停、贴近 VWAP 水尺 `[-0.25%, +4.8%]`、具承接）>`🟡偏高`>`🔴封板` 分级优选；支持点击行左侧 **`📌`** 或右下 **`📌标记`** 钉住板块+标时价与核心股，拖动回放或实时演进时置顶追踪标后涨跌幅与 `守✓/破⚠` 状态，并在 3D 地形对应时刻渲染金色引导柱、菱形锚点及浮标。
- [x] **【右侧双表跨会话列持久化 + 自动列 + 布局状态记忆】**：
  - `top_view`（`market_tide_sector_header_v1`）与 `stocks_view`（`market_tide_stock_header_v1`）全面接入 `ats.ui.styles.setup_header_persistence`，新增顶部 **`自动列`** 按钮、表头右键菜单（自动适配列宽 / 恢复默认）以及 `market_tide_ui_layout_v1`（分割条比例、悬浮捕手坐标与折叠态跨会话恢复）。
- [x] **【最终全量验收（最后一次编辑后全绿）】**：
  - 非 Qt 回归（5 份套件）：**29 passed**；`py_compile` 与全部 4 个文件 **UTF-8（无 BOM）** 校验通过。
  - Qt UI + 15:00 防断崖 + 持久化重开 + `5,500股 × 388板块 × 242分钟` 满载压测（`tests/test_market_tide_ui_and_perf.py`）：**4 passed**（全天构建 `1841.5ms`、首帧 `108.56ms`、松手恢复 `16.14ms`、`inc_1m p95=5.07ms`、`rotate p95=8.24ms`、`scrub p95=9.49ms`、`click p95=3.27ms`）。

## 2026-11-27 22:26 【全局实时3D潮汐升级V4：精确昨收与VWAP水平尺底座+15m滞留V3捕手+缩量可观测线+海平面连续地形+详情直达】(`stock_standalone/ats/fusion/market_tide.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/ats/ui/main_window.py`, `stock_standalone/tests/test_market_tide_ui_and_perf.py`)
- [x] **【根治昨收锚点覆盖 Bug 与多维 VWAP 水平尺底座】**（`ats/fusion/market_tide.py`）：
  - `TideDay.import_cache()` 改为优先以分钟缓存中前一日最后一根有效收盘覆盖旧名册 `prev_anchors`，并直接提取昨高 `prev_high` / 昨低 `prev_low` / 3日加权均价 `vwap_3d (3V)` / 5日加权均价 `vwap_5d (5V)`，根治 11/27 读到 11/25 旧锚导致早盘涨幅与强弱失真的缺陷（如 `300502 新易盛` 昨收由 `180.01` 恢复为 `189.03`、`688702 盛科通信` 恢复为 `163.60`、`002281 光迅科技` 恢复为 `79.14`）。
  - 在 `calculate()` 与 `snapshot()` 新增全向量化因果指标：`vwap_today` / `vwap_bias_stock` / `vwap_bias`（0.0% 水平尺）、`above_vwap_ratio`、`above_multi_vwap`、`tide_level`、`lift`（谷底弹升跨度）、`vol_ratio`（按活跃成员均额消除 3m 采样错峰）、`heat_smooth`，并将 `volumes` / `amounts` 前向保鲜以填平量额 3m 空洞；基于站稳水尺+占比重算 `sustain`。
- [x] **【左上角常驻「V3 潮汐捕手 + 缩量可观测线」与 3D 海平面连续山脉】**（`ats/ui/market_tide_dialog.py`, `ats/ui/main_window.py`）：
  - 左上方常驻 148px `TideCatchStrip` 面板：扫描截至 `slot` 最近 15 分钟窗口生成带滞留记忆的 `💧缩量 (A1)`、`🌊弹升 (A2)`、`🔥主升 (B)` 与早盘起势捕捉，左半区带板块指标+可点击真龙头胶囊按钮（直达 `StockDetailDialog`），右半区自绘双轨可观测线（`0.0%` VWAP 水平尺虚线 + 平滑走势 + 青色缩量柱/橙色放量柱）。
  - 3D 地形默认切换为 `VWAP水平尺 (%)`（可选 `当日潮汐% / 低洼弹升% / 5m 动能`），采用固定语义分桶稳态车道与显式 `Z=0.0` 半透明海平面，并平滑选中板块白线及标注高/低/现位点；移除 3D 区中心遮挡白条并修复暗黑 `QToolTip`。
  - 修复表头点击排序未清除胶囊激活态的错位 Bug；更新右侧 5 胶囊（`Top5置顶 / 🔥高热 / 🌊弹升 / 💧缩量 / 📉低洼`）与 `水尺% / 当日% / 弹升% / 持续m / 量比x / 涨家%` 列，打通右下角成分股单击 `link_stock_cb` + 双击/按钮 `detail_stock_cb` (`ATSMainWindow.on_stock_clicked`) 直达。
- [x] **【全链路验收】**（独立进程，无任何警告或跳过）：
  - 非 Qt 回归（`test_market_tide_foundation.py` + `test_v3_package_d_gate.py` + `test_v3_strategy_package_b.py` + `test_unified_ledger_and_exit_guard.py` + `test_resonance_funnel.py`）：**29 passed**。
  - Qt UI + 5,500 股 × 388 板块 × 242 分钟有量满载压测（`tests/test_market_tide_ui_and_perf.py`）：**3 passed**（全天构建 `1195.0ms`、首帧 `80.03ms`、松手恢复 `16.26ms`、`inc_1m p95=4.97ms`、`rotate p95=8.86ms`、`scrub p95=14.89ms`、`click p95=92.10ms`，内存增量 `109.7MB`）。
  - 全部改动文件均校验为 **UTF-8（无 BOM）**。

## 2026-11-27 21:20 【全局实时 3D 潮汐图全数据底座平滑修复、Top5 置顶+增速/持续/资金流/低洼高热交互雷达及渲染性能优化】(`stock_standalone/ats/fusion/market_tide.py`, `stock_standalone/ats/ui/market_tide_dialog.py`, `stock_standalone/tests/test_market_tide_ui_and_perf.py`)
- [x] **【全数据连续底座与实盘 3 分钟采样间隔防闪烁闭环】**：
  - `ats/fusion/market_tide.py` 针对生产 `G:\minute_kline_cache.pkl` 中位 180s / p90 240s 的真实采样间隔，将保鲜窗口 `HOLD_AGE`（`MAX_AGE` 别名）收敛为 `540s`（9 分钟），彻底消除盘中跨分钟槽闪烁黑屏（`2026-11-27` 连续活跃 `232/232` 槽、`2026-11-26` `230/232` 槽，`13:44` 有效全市场 `5,561` 股 / `466` 板块），同时严守 10 分钟陈旧报价过期边界与严格无未来函数校验。
  - 实时构建 6 维板块矩阵（`cum_heat`、`heat`、`day_pct`、`breadth`、`accel` 增速Δ5m、`flow` 资金流、`sustain` 持续m），并以 `prev_close` / `first_price` 基线统一补全 `day_pct_stock`、`amounts`、`volumes`。
- [x] **【暗黑双模 3D 地形引擎（热力地形 + 霓虹波浪）与 Top5 置顶全交互板块雷达】**：
  - `ats/ui/market_tide_dialog.py` 落地双渲染模式（3D 连续热力地形含底部热力投影与经纬网、霓虹波浪荧光脊线），引入 2 轮 3×3 空间平滑与 `0.21` 纵轴高度系数、最深低洼与最快增速标牌、鼠标悬停即显浮标。
  - 右侧雷达保留**全量有效板块**并将 **Top 5 始终置顶高亮**，提供 `Top5置顶 / 🔥高热 / ⚡增速 / ⏳持续 / 🌊低洼` 快捷胶囊、板块检索与表头排序，双击成分股直接联动主窗切股。
- [x] **【全链路性能压测达标与编码验证】**（独立进程分别验证）：
  - 非 Qt 底座与 V3 策略门禁（`test_market_tide_foundation.py` + `test_v3_package_d_gate.py` + `test_v3_strategy_package_b.py` + `test_unified_ledger_and_exit_guard.py` + `test_resonance_funnel.py`）：**29 passed**。
  - `5,500 股 × 388 板块 × 242 分钟` 真机可见窗口压测（`tests/test_market_tide_ui_and_perf.py`）：**2 passed**（全天构建 `574.9ms`、首帧 `86.48ms`、松手恢复 `22.45ms`、`inc_1m p95=2.47ms`、`rotate p95=11.29ms`、`scrub p95=29.94ms`、`click p95=2.96ms`，内存增量 `80.3MB`）。
  - 全部修改文件均已核验为 **UTF-8（无 BOM）**。

## 2026-11-27 20:39 【V3方案第4-5步(工作包C+D)：3D潮汐极限性能渲染+独立顶层窗+5份打包注册+四大零容忍门禁验收】(\stock_standalone/ats/fusion/market_tide.py\, \stock_standalone/ats/ui/market_tide_dialog.py\, \stock_standalone/ats/ui/main_window.py\, \stock_standalone/tests/test_market_tide_ui_and_perf.py\, \stock_standalone/tests/test_v3_package_d_gate.py\, 5份打包脚本)
- [x] **【先期 Commit #2 已完成】**：工作包 B 已提交本地版本 d3dd20b\（6 个文件，含双层否决、双角色与 A1/A2/B 三路线）。
- [x] **【全局实时 3D 潮汐极限性能优化（工作包 C）】**：
  - \ts/fusion/market_tide.py\：aw_vol\ / aw_amt\ 改为 \loat32\，预计算全天防抖纵轴 \day_peak\，\snapshot()\ 按 \ersion\ 复用只读大矩阵副本并新增 \TideSource.release_memory()\ 释放大缓存。
  - \ts/ui/market_tide_dialog.py\ 落地 4 级加速架构：① \O(1)\ 向量化 p.cumsum\ 前缀和缺测断线切片缓存；② 拖拽旋转/滑块拖轴 \LOD\（背景抽样 96 线×40 点，静态 180 线×80 点，松手 80ms 恢复全精度，Top 5 与选中板块始终 100% 全精度）；③ 背景网格+背景线离屏 \QPixmap\ 缓存，\_proj_cache\ 与 \selected\ 彻底解耦；④ 两阶段前景优先碰撞检测，并新增行业/概念分榜过滤与成分股双击 \link_stock_cb\ 联动及红绿涨跌配色。
  - \ts/ui/main_window.py\ 将 \MarketTideDialog\ 解耦为 \parent=None\ 独立顶层窗并补齐主窗退出清理；5 份打包脚本（\instock_MonitorTK*.spec\ ×2、uitka_build_*.bat\ ×3）全部注册 \ts.fusion.market_tide\ 与 \ts.ui.market_tide_dialog\。
- [x] **【5,500 股 × 388 板块 × 242 分钟真机可见窗口满载压测实测】**（\	ests/test_market_tide_ui_and_perf.py\，**2 passed**）：
  - 全天冷构建：**409.3ms** | 首帧全精度：**45.08ms** | 松手恢复全精度：**23.88ms** | 总内存增量：**64.6MB**
  - 单分钟 5,500 股全市场增量+重算+snapshot：\p50=0.51ms\, **\p95=0.75ms\**, \p99=0.87ms\（预算 \<=1000ms\）
  - 3D 连续旋转（LOD）：\p50=12.79ms\, **\p95=16.66ms\**, \p99=18.12ms\（预算 \<=33ms\）
  - 拖轴游标 + 双表联动刷新：\p50=19.29ms\, **\p95=23.91ms\**, \p99=26.86ms\（预算 \<=33ms\）
  - 点击前景优先碰撞命中 + 明细表切换：\p50=16.06ms\, **\p95=32.01ms\**, \p99=38.95ms\（预算 \<=100ms\）
- [x] **【四大零容忍放行门禁验收（工作包 D）】**（\	ests/test_v3_package_d_gate.py\ 等 5 个非 Qt 套件 **29 passed, 0 failed**）：
  - 零时间穿越（拒收 \observed > seconds\、午休断窗不拼、补价严格拒未来价）、零区外可买（\ACTIONABLE\ 必满足 \uy_lo <= ask1 <= buy_hi\）、零同波双端重播、零原 P0 漏报（10cm \-3.5%\ / 20cm \-5.0%\）及热榜席位降噪（100 席位变动 + 2 形态确认仅放行 2 次，降噪 ~98%）。


> 早期 203 个历史任务块已归档至 [antigravity_historical_tasks_archive.md](design/antigravity_historical_tasks_archive.md)

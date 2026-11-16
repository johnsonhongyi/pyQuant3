# 生产环境 Nuitka 与 PyInstaller 实测性能报告

- **测试时间**：2026-11-16 20:45 ~ 20:47 (Asia/Hong_Kong，盘后非交易时段)
- **部署目录**：`D:\JohnsonProgram\instockMonitorTK`
- **关联落地报告**：[2026-11-16_1620_TK生产性能审计四轮收敛与分批落地.md](2026-11-16_1620_TK生产性能审计四轮收敛与分批落地.md)

## 1. 被测制品清单与哈希核验

| 版本标识 | 可执行文件 | 体积 (MiB) | 修改时间 | SHA-256 |
|---|---|---:|---|---|
| **新版 Nuitka** | `instock_MonitorTK_Nuita.exe` | 69.86 | 2026-11-16 19:19:50 | `9903F901D3926E618CA2E07E5B818824571F9B5C714AC582CEB0FED80DC58FC5` |
| **新版 PyInstaller** | `instock_MonitorTK.exe` | 96.36 | 2026-11-16 19:07:45 | `57D48A98BE7D73FDB1D397C63953017ED880105CE427AF6325A72F7346126B77` |
| **旧版 Nuitka (对照)** | `instock_MonitorTK_Nuita-1116.exe` | 69.80 | 2026-11-16 11:29:22 | `8E16B42ADBD5CFD4BA708935F6B8E7A6254E348008320299CC846F5169823B58` |
| **旧版 PyInstaller (对照)** | `instock_MonitorTK-1116.exe` | 96.34 | 2026-11-16 11:10:41 | `48D5E9EC0043A40E74FB2790C75B5CC5F91A79A717CD54733DA1D1864DD3E2CD` |

## 2. 测试方法与证据边界

1. **同机顺序隔离实测**：依次单独启动上述 4 个可执行文件，每次测试前确认无残留同名进程，测试结束后通过向主窗口 `TkTopLevel` 发送 `WM_CLOSE` 验证优雅退出并等待进程树完全销毁。
2. **采集指标**：
   - **冷启动到主窗口可见**：从 `Popen` 到检测到可见 `TkTopLevel` 主窗口的墙钟耗时；
   - **主线程响应性 (`WM_NULL`)**：窗口出现后静置 3 秒，随后执行 100 次 `SendMessageTimeoutW(WM_NULL, SMTO_ABORTIFHUNG, timeout=100ms)`（间隔 150ms，约 15 秒窗口），统计超时率、`p50`、`p95`、`p99`、`max`；
   - **进程树资源**：通过 `psutil` 采样完整进程树（onefile 引导 + 主进程 + 子进程）平均/峰值 CPU%（单核 100% 口径）、末次工作集（Working Set）、私有提交（Private Bytes）及线程数；
   - **日志增量**：对比启动前后 `instock_tk.log` 增量中的 `[SLOW]`、`[UI_BLOCK]`、`[WINDOW-SCAN-SLOW]` 与 `ERROR`。
3. **证据边界说明**：
   - 本次实测处于 **20:45~20:47 盘后非交易时段**，主要覆盖**冷启动、HDF5 历史加载 (`sina_MultiIndex_data/all_30`, 2,557,284 行)、全市场快照加载 (`fetch_market:all d`)、外部窗口扫描与优雅退出**路径。
   - **盘中高频路径**（Batch 1b 连续写入跳过 HDF 整表预检、Batch 2 策略池 30 股并发扫描、Batch 3 手动打开竞价面板/自选/概念详情、Batch 4 热榜 84 MiB 摘要跳过与 Worker 复用）在 30 秒盘后空闲窗口中未高频触发，需在下一个交易日盘中结合日志埋点继续采样核验。

## 3. 核心实测结果对比

### 3.1 启动、UI 响应性与退出汇总

| 指标 | 新版 Nuitka | 旧版 Nuitka | 新版 PyInstaller | 旧版 PyInstaller |
|---|---:|---:|---:|---:|
| **冷启动至主窗口就绪** | **2.599 s** | 2.172 s | **3.729 s** | 3.940 s |
| **`WM_NULL` 正常响应 `p50`** | **2.336 ms** | 5.563 ms | **32.808 ms** | 4.888 ms |
| **`WM_NULL` `p95`** | **77.336 ms** | 93.208 ms | 102.182 ms | 88.265 ms |
| **`WM_NULL` 100ms 超时率** | 68% (68/100) | 70% (70/100) | **44% (44/100)** | 68% (68/100) |
| **启动期 `[UI_BLOCK]` 告警** | 1 次 (5.36s) | 1 次 (5.18s) | **0 次** | 1 次 (5.35s) |
| **外部窗口扫描 `[WINDOW-SCAN-SLOW]`** | **5.59 s** | 7.75 s | **未触发** | 7.64 s |
| **优雅退出 (`WM_CLOSE`) 耗时** | **10.68 s** | 11.21 s | **5.27 s** | 11.19 s |
| **优雅退出完整性** | 全部干净退出 | 全部干净退出 | 全部干净退出 | 全部干净退出 |

### 3.2 进程树资源占用（采样窗口末次与均值）

| 指标 | 新版 Nuitka | 旧版 Nuitka | 新版 PyInstaller | 旧版 PyInstaller |
|---|---:|---:|---:|---:|
| **进程树进程数** | 6 | 6 | 6 | 6 |
| **总线程数** | 222 | 222 | 232 | 222 |
| **窗口平均 CPU% (单核=100%)** | 126.20% | 123.97% | 133.68% | 130.63% |
| **窗口峰值 CPU%** | 194.10% | 193.90% | 177.20% | 202.60% |
| **进程树总工作集 (MiB)** | 1989.5 | 1990.8 | 1653.7 | 1454.9 |
| **主进程工作集 (MiB)** | 878.8 | 879.1 | 979.2 | 780.5 |
| **进程树总私有提交 (MiB)** | 4228.4 | 4230.2 | 3788.9 | 3573.2 |

### 3.3 日志关键耗时样本对比

| 阶段 | 新版 Nuitka | 旧版 Nuitka | 新版 PyInstaller | 旧版 PyInstaller |
|---|---:|---:|---:|---:|
| `load_hdf_db(all_30)` 第1次 | 3.11 s | 3.03 s | 3.02 s | 3.04 s |
| `load_hdf_db(all_30)` 第2次 | 2.79 s | 2.62 s | 4.59 s | 2.74 s |
| `fetch_market:all d` | 4.01 s | 3.59 s | 4.78 s | 3.89 s |
| `save_kline_cache` | 1.37 s | 1.46 s | 1.01 s | — |

## 4. 实测结论与分析

1. **Nuitka vs PyInstaller 打包对比**：
   - **冷启动速度**：新版 Nuitka (`2.60s`) 比新版 PyInstaller (`3.73s`) 快 **30.3%**，体积更小（`69.86 MiB` vs `96.36 MiB`）。
   - **热态小消息响应**：新版 Nuitka 在未卡顿时的 `WM_NULL` 中位数响应仅 **2.336 ms**，优于旧版 Nuitka（`5.563 ms`，**-58.0%**）与新版 PyInstaller（`32.808 ms`）。
   - **内存占用差异**：Nuitka 进程树总工作集比 PyInstaller 高约 `335 MiB`（`1989.5 MiB` vs `1653.7 MiB`），与历史运行形态一致。
2. **新旧版本优化在冷启动期的实际体现**：
   - **Batch 1c 外部窗口扫描优化**：新版 Nuitka 的 `WINDOW-SCAN-SLOW` 从旧版 `7.75s` 降至 **`5.59s`（-27.9%）**，新版 PyInstaller 在采样窗口内未触发慢扫描告警。
   - **新版 PyInstaller 响应性提升**：`WM_NULL` 超时率从旧版 `68%` 降至 **`44%`**，冷启动期未触发 `[UI_BLOCK]`，优雅退出从 `11.19s` 缩短至 **`5.27s`**。
3. **实测暴露出的待改进问题**：
   - **启动第 3s~18s 首帧初始化主线程仍有明显阻塞**：新版 Nuitka 在启动期仍出现 1 次 `5.36s` `[UI_BLOCK]` 与 `68%` 的 `WM_NULL` 超时率（新版 PyInstaller 为 `44%`），根因在于冷启动首次 `load_h5_all_30` + `fetch_market` 后的首帧全表/窗口同步初始化。
   - **Nuitka 版控制台定位配置缺失提示**：启动日志出现 `ERROR:commonTips.py(set_console:3521): instock_MonitorTK_Nuita.exe not in terminal_positionKey_triton`（旧版亦有），建议在 `terminal_positionKey_triton` 中补齐 `instock_MonitorTK_Nuita.exe`。
   - **退出瞬间策略提交竞态（无害日志噪音）**：退出阶段偶发 `Failed to submit strategy wrap process to pool: cannot schedule new futures after shutdown`，可在 `_run_live_strategy_process` 提交前或 `on_close` 标志位上进一步静默。

## 5. 下一交易日盘中验收建议

1. 盘中交易时段开启新版 `instock_MonitorTK_Nuita.exe` 连续运行 15 分钟以上，重点检查以下新埋点指标是否达到预期：
   - `ui_category_summary` 与 `ui_concept_detail_update` 各自单段耗时；
   - `favorites_deliver_total` 与 `refresh_tree_*` 分段耗时；
   - 打开竞价面板时的 `bidding_panel_shell`、`bidding_panel_finalize_show`；
   - HDF5 连续写入是否明显减少 `load_hdf_db` 预检阻塞与 `[SLOW]` 频次；
   - 热榜快照编码是否触发 `content_digest` 跳过 IPC 与复用 `--snapshot-worker`。
2. 本次实测数据文件保留于会话临时目录 `bench_prod_tk_results.json`，未修改生产配置或历史 HDF5/SQLite 数据。

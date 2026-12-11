# TK 与 ATS 24×7 运行内存回收及次日交易日自动切换交接文档

**生成时间**：2026-12-11 17:04  
**目标项目**：`D:\MacTools\WorkFile\WorkSpace\pyQuant3\stock_standalone`（`instock_MonitorTK` & `ATS_Terminal`）  
**部署目录**：`D:\JohnsonProgram\instockMonitorTK`

---

## 1. 实测问题现象（2026-12-11 15:37 盘后采样）

收盘后 CPU 占用已基本归零（`0%`），但内存长期不释放，导致 31.19 GB 物理内存仅剩 5.20 GB 可用，目前必须手动全部关闭并重新启动：

| 程序 | 进程 / PID | Working Set (物理内存) | Private Bytes (私有提交) | 线程数 | 说明 |
| :--- | :--- | ---: | ---: | ---: | :--- |
| `ATS_Terminal_Nuitka.exe` | 主进程 `15848` | 5,303.4 MB | 6,325.4 MB | 38 | 核心内存驻留 |
| `ATS_Terminal_Nuitka.exe` | `--sbc-hold` `28944` | 965.7 MB | 812.0 MB | 10 | SBC 常驻子进程 |
| `ATS_Terminal_Nuitka.exe` | 其余子进程 (`26984` 等 4 个) | ~385.9 MB | ~362.0 MB | 12 | multiprocessing workers |
| `instock_MonitorTK_Nuita.exe` | 主进程 `17384` | 4,606.3 MB | 5,985.8 MB | 102 | 主界面与行情/策略总线 |
| `instock_MonitorTK_Nuita.exe` | `--snapshot-worker` `35748` | 591.6 MB | 640.6 MB | 3 | 快照工作进程 |
| `instock_MonitorTK_Nuita.exe` | 其余子进程 (`36608` 等 5 个) | ~1,130.0 MB | ~1,629.8 MB | 46 | multiprocessing workers |
| **合计** | — | **~12.98 GB** | **~15.76 GB** | **211** | 盘后常驻不释放 |

---

## 2. 已定位的代码根因

### 2.1 `instock_MonitorTK` 盘后 GC 缺环且未归还工作集
- **位置**：`instock_MonitorTK.py` 中 `controlled_gc_loop()`（约 `L8966-L9060`）与 `JSONData/sina_data.py` 中 `clear_unified_cache()`（约 `L2491-L2525`）。
- **问题**：
  1. `controlled_gc_loop()` 调度周期长达 **1 小时**（`self.after(3600000, self.controlled_gc_loop)`），无法在 15:30 收盘任务完成后及时回收。
  2. 非交易时段（`not cct.get_work_time()`）仅调用 `sina_data.Sina(readonly=True).clear_unified_cache(force_gc=False)`。该方法删除 `self._MEM_CACHE` 后打印 `GC deferred to unified loop.`，本意把 GC 交给外层循环，但 `controlled_gc_loop()` 内部**从未调用 `gc.collect()`**（注释保留了增量回收说明）。
  3. 收盘任务 `run_15_30_task()` 完成后未主动对 `self.df_all`、盘中缓存及子进程做瘦身，且未调用 Windows API `EmptyWorkingSet` / `SetProcessWorkingSetSize(-1, -1)` 将已释放页归还操作系统。
  4. 主进程存在 **102 个线程**，需核查是否存在盘中创建后未回收或空转的后台线程/定时器引用。

### 2.2 `ATS_Terminal` 缺乏盘后内存回收与瘦身机制
- **位置**：`ats/*.py` 与 `run_ats.py`。
- **问题**：
  1. 检索 `ats/*.py` 全目录，**没有任何** `clear_unified_cache`、`gc.collect()`、`EmptyWorkingSet` 或 `SetProcessWorkingSetSize` 调用。
  2. 盘中加载的行情快照、历史评估、Qt 表格模型缓存及 `--sbc-hold` 子进程内存，在 15:00/15:30 收盘后持续常驻，直到手动退出进程。

---

## 3. 改造目标与设计要点（24×7 连续运行）

### 3.1 盘后自动内存释放（不中断进程）
1. **盘后定时触发瘦身（如 15:35 / `run_15_30_task` 完成后）**：
   - `instock_MonitorTK`：在 `run_15_30_task` 全部持久化完成后（确认 `not cct.get_work_time()`），清理非必要盘中大表引用，调用 `clear_unified_cache(force_gc=True)`（或显式 `gc.collect()`）。
   - `ATS_Terminal`：新增盘后/非交易时段空闲内存清理槽函数，释放非必需的历史快照与大表缓存，执行 `gc.collect()`。
2. **操作系统工作集归还（Working Set Trim）**：
   - 封装统一的 `trim_process_working_set()`（调用 `psapi.EmptyWorkingSet` 或 `kernel32.SetProcessWorkingSetSize(-1, -1)`），在 `gc.collect()` 之后对主进程及常驻子进程（`--snapshot-worker`、`--sbc-hold` 等）执行一次物理页归还。
3. **内存膨胀点排查**：
   - 重点审计 `ATS_Terminal` 主进程（6.3 GB Private）与 `instock_MonitorTK` 主进程（6.0 GB Private / 102 线程）各自最大的内存持有对象（DataFrame 副本、HDF5/TDX 缓存、Matplotlib/Qt 控件对象、信号/日志缓存等），避免隔日叠加膨胀。

### 3.2 次日交易日自动切换与数据自动更新（免手动重启）
1. **跨日 / 新交易日自动探测（如 `08:30–09:15` 盘前窗口）**：
   - 监听自然日与交易日切换（`today_str` 变化 + 交易日判断），避免依赖“进程启动时初始化一次”的日期变量。
2. **隔夜残留状态安全重置**：
   - 自动重置前一日内存状态：清空/刷新 `df_all`、解除前一日冻结候选池（`next_day_watch`）、重置 `run_15_30_task` / `write_all_day_date` 等每日执行锁标记、刷新策略引擎与账本的当日日期上下文，防止昨日数据污染今日竞价与盘中信号。
3. **数据源与缓存盘前自动预热/重连**：
   - 盘前自动清理昨日积累的 TDX 失效节点黑名单，重连/健康检查 `TDX` 与 `Sina` 数据源。
   - 重新载入最新交易日基础数据、K 线与 RamDisk/HDF5 缓存（注意处理文件锁与并发安全）。
4. **长周期防碎片兜底（可选）**：
   - 如 Nuitka / C++ 内存分配器在跨多日运行后仍存在无法归还的堆碎片，可设计在盘前安全窗口（如 `08:30` 交易未开始前）对工作子进程（`--snapshot-worker`、`--sbc-hold`）执行一次平滑重启回收。

---

## 4. 验收标准
- **内存收益**：15:35 盘后清理完成后，`instock_MonitorTK` 与 `ATS_Terminal` 合计物理内存占用显著下降（目标从 ~13 GB 压降至合理空闲水位），系统可用内存恢复。
- **跨日连续性**：不关闭两个程序连续挂机跨交易日，次日 `09:15–09:30` 自动完成新交易日切换、行情与选股/策略数据正常更新，`15:30` 收盘任务正常触发，无隔日状态错乱或报错。
- **打包与回归**：修改后需针对 `instock_MonitorTK` 与 `ATS_Terminal` 补充内存回收与跨日切换单元测试/回归验证，并重新构建部署到 `D:\JohnsonProgram\instockMonitorTK` 验证。

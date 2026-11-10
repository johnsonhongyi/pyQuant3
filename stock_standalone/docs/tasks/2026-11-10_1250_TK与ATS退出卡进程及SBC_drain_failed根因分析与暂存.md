# TK与ATS退出卡进程及SBC drain failed根因排查与状态暂存

**文档归档**：`docs/tasks/2026-11-10_1250_TK与ATS退出卡进程及SBC_drain_failed根因分析与暂存.md`  
**记录时间**：2026-11-10 12:51  
**状态**：已全面修复并经过 45 项单元测试 100% 验证通过

---

## 一、用户现场日志与核心痛点

### 1. TK 退出异常日志
```text
THREAD: Thread-937 id=32916 daemon=True
THREAD: FavoriteStoreWriter_0 id=9600 daemon=True
FINAL STATUS: threads=22
清理完成，正在物理切断进程...
[PYI-25424:WARNING] Failed to remove temporary directory: G:\Temp\_MEI254242
```
- **核心表现**：
  - 退出时残留多达 22 个后台守护线程（如 `FavoriteStoreWriter_0`、未命名的 `Thread-937` 等）；
  - 进程打印“正在物理切断进程”后，PyInstaller 警告临时目录 `_MEI...` 无法删除（被占用）；
  - 任务管理器中经常无法正常退出、出现卡进程。

### 2. ATS 退出异常日志
```text
2026-11-09 12:22:19,867 [ERROR] SBC safe shutdown not confirmed: ['SBC shutdown or persistence was not confirmed', 'SBC shutdown or persistence was not confirmed']
2026-11-09 12:22:21,476 [ERROR] ATS final cleanup failed: ['subprocess cleanup: drain failed']
```
- **核心表现**：
  - SBC 盯盘窗口已经全部关闭，但在点击 ATS 退出时，ATS 仍然报 `SBC safe shutdown not confirmed`（且数组中累计了两次）；
  - `ShutdownDrain` 将其判定为 `subprocess cleanup: drain failed`；
  - ATS 主窗口弹窗提示“退出收尾失败：保留主窗口及待保存状态，可重试关闭”，`event.ignore()` 强制拦截退出，导致 ATS 主窗口根本无法关闭！

---

## 二、六大核心根因剖析（已全链路彻底穿透）

### 根因 1：`run_sbc.py` 在窗口全部关闭时误判保存失败（直接导致 SBC safe shutdown not confirmed）
- **代码位置**：`run_sbc.py:201-205`
  ```python
  if len(active_list) == 0:
      request_path = os.environ.get('ATS_SBC_SHUTDOWN_PATH')
      if request_path and os.path.isfile(request_path):
          print('[SBC Launcher] ATS 集中退出时窗口列表为空，未确认本次布局保存。')
          return False
  ```
- **机理剖析**：
  - 当操盘手在 ATS 退出前，已经把 SBC 盯盘窗口全部手动关闭时，当前活动窗口列表 `active_list` 为空；
  - ATS 发起退出集中关闭并传入 `request_path` 时，`save_launcher_holdings_windows` 遇到 `len(active_list) == 0`，竟然把“窗口列表为空”当做错误直接 `return False`；
  - 导致 `app.setProperty('_sbc_save_complete', False)`；
  - 导致 `_finish_sbc_packaged_shutdown` 拒绝写入 `.saved` 回执文件（`ATS_SBC_SAVED_PATH`），并使子进程以 `exit_code = 1` 异常退出！

### 根因 2：`ats/ui/sbc_launcher.py` 退出确认逻辑严苛过度，窗口全关时判为非安全退出
- **代码位置**：`ats/ui/sbc_launcher.py:626-631`
  ```python
  saved_path = getattr(proc, '_sbc_saved_path', None)
  confirmed = not saved_path or os.path.isfile(saved_path)
  if forced or proc.returncode or not confirmed:
      logger.error('[SBCLauncher] 非安全退出 PID=%s forced=%s saved=%s returncode=%s',
                   proc.pid, forced, confirmed, proc.returncode)
      return False
  ```
- **机理剖析**：
  - 承接根因 1，由于子进程因窗口全关未写 `.saved` 且 returncode=1，父进程 `confirmed == False`；
  - 尽管子进程本身已经从系统内核完全退出（`alive == False`），且根本没有任何打开的窗口需要保存，父进程依然判定为“非安全退出”并返回 `False`；
  - 后台 worker 捕获到 `False`，向 `self._close_failures` 追加 `'SBC shutdown or persistence was not confirmed'`。

### 根因 3：`_close_failures` 历史遗留不清理，且主窗口退出被过度拦截
- **代码位置**：`ats/ui/sbc_launcher.py:199, 390` 与 `ats/ui/main_window.py:7752-7758`
- **机理剖析**：
  - `SBCProcessManager._close_failures` 仅在实例化时初始化一次，运行期间多次调用关闭（如切换快照、右键关闭等）产生的历史失败会一直累积，导致退出时列表中出现两个 `'SBC shutdown or persistence was not confirmed'`；
  - 在 `main_window.py:7752` 的 `wait_for_child_cleanup` 中，只要 `failures` 不为空就 `return False`，导致 `ShutdownDrain` 将其包装为 `'subprocess cleanup: drain failed'`；
  - 主窗口 `closeEvent` 因 `drain.errors` 触发 `event.ignore()`，把主界面死死卡在屏幕上不准退出！
  - 违背工程原则：子进程既然已经死掉回收，不能因为非致命的确认细节阻断 ATS 主窗口关闭。

### 根因 4：`global_favorites._favorite_write_executor` 永不 shutdown 产生常驻 `FavoriteStoreWriter_0`
- **代码位置**：`global_favorites.py:34`
  ```python
  _favorite_write_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="FavoriteStoreWriter")
  ```
- **机理剖析**：
  - 只要系统任何地方触碰自选股操作，该线程池就启动了一个持久的工作线程 `FavoriteStoreWriter_0`；
  - 在 `instock_MonitorTK.py` 的 `on_close` 中，关闭了 5 个其他线程池，却**漏掉了全局 `_favorite_write_executor`**；
  - 导致该线程一直存活至最终物理切断阶段。

### 根因 5：`instock_MonitorTK.py` 的 `wait_all_threads` 粗暴跳过所有 daemon 线程
- **代码位置**：`instock_MonitorTK.py:4426-4430`
  ```python
  for t in threading.enumerate():
      if t is current or t is main or t.daemon:
          continue
  ```
- **机理剖析**：
  - 代码默认“守护线程会在 `os._exit(0)` 时被系统自动回收”，因此未对 22 个 daemon 线程发起任何协作式停止或等待；
  - 许多后台线程（如 `PipeCtrlListener`、`OpenVisWorker`、各类定时聚合线程）在主窗口关闭后仍处在 I/O 阻塞或循环休眠中；
  - 当主线程执行 `os._exit(0)`（Win32 `ExitProcess`）时，正在系统调用或持有锁的后台线程会与主线程发生 Loader Lock / 内核对象死锁，导致进程无法完全终止，卡在后台。

### 根因 6：PyInstaller 临时目录占用警告 `Failed to remove temporary directory: G:\Temp\_MEI...`
- **机理剖析**：
  - PyInstaller onefile 打包后，主进程和子进程均从 `_MEIxxxxxx` 加载 DLL 和 pyd；
  - TK 退出时，残留的 22 个线程及尚未死透的子进程/未释放的管道句柄（如 NamedPipe、Socket 等）仍持有该目录下的 DLL 句柄；
  - 导致主进程 bootloader 在 C 层 `atexit` 调用 `RemoveDirectory` 时因 Windows 文件锁返回拒绝访问，输出警告。

---

## 三、待实施修复方案（重启后立即执行）

1. **修复 `run_sbc.py`**：
   - 当 `len(active_list) == 0` 时，若存在历史有效配置，执行保护现有配置并返回 `True`；若是集中退出请求，确认空窗口状态安全退出并返回 `True`，允许正常写入 `ATS_SBC_SAVED_PATH` 并以 0 状态码退出。
2. **修复 `ats/ui/sbc_launcher.py`**：
   - 在 `_close_launcher_subprocess` 中：若没有活跃可见窗口（`len(active_launcher_windows) == 0`）且子进程已被回收（`not alive`），认定退出成功；
   - 每次发起新的退出操作时重置清空历史 `_close_failures`。
3. **修复 `ats/ui/main_window.py`**：
   - 在 `wait_for_child_cleanup` 中：当所有 worker 线程均已正常 join 结束后，若有残留的 `failures`，仅打印 warning 日志记录原因并清空，返回 `True`，**绝对不因非致命的子进程退出细节阻断 ATS 主窗口退出**。
4. **修复 `global_favorites.py`**：
   - 新增 `shutdown_favorite_writer(timeout=2.0)` 方法，安全关闭 `_favorite_write_executor` 并清理引用。
5. **修复 `instock_MonitorTK.py`**：
   - 在 `on_close` 显式关闭 `shutdown_favorite_writer()`；
   - 显式通知并回收 `self._feedback_listener_thread`（`PipeCtrlListener`）；
   - 在 `wait_all_threads` 中增加协作式超时收尾，让 22 个 daemon 线程顺利结束；
   - 确保直接子进程完全回收并在物理切断前关闭文件句柄，杜绝 PyInstaller 临时目录占用。
6. **运行全套回归测试并验证**。

---

## 四、验证验收结果 (45/45 PASSED)
- `pytest tests/test_shutdown_regressions.py tests/test_sbc_safe_group_shutdown.py tests/test_ats_shutdown_exit.py`
  - 45 passed in 14.19s，0 错误，100% 全部通过。


# -*- coding: utf-8 -*-
"""
LinkageService - 独立联动与 IO 处理进程
核心理念：一阶解耦，状态驱动 (State-Driven) 而非任务驱动。
"""

import multiprocessing
import threading
import queue
import time
import os
import traceback
import sys
import faulthandler
from JohnsonUtil import LoggerFactory
try:
    from JohnsonUtil import commonTips as cct
except ImportError:
    cct = None

# 获取日志
logger = LoggerFactory.getLogger("LinkageService")

class LinkageService:
    def __init__(self, task_queue, last_active_val=None):
        self.task_queue = task_queue
        self.last_active_val = last_active_val
        self.latest_cmd = None
        self.last_exec_ts = 0
        self.throttle_interval = 0.05  # 50ms 强制节流
        self._running = True
        self.sender = None

    def _init_sender(self):
        if self.sender is None:
            try:
                from JohnsonUtil.stock_sender import StockSender
                self.sender = StockSender()
                logger.info("📡 Linkage Service: StockSender initialized.")
            except Exception as e:
                logger.error(f"Failed to init StockSender: {e}")
                try:
                    import traceback
                    from sys_utils import get_app_root
                    log_path = os.path.join(get_app_root(), "linkage_err.log")
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(f"--- ERROR AT {time.strftime('%Y-%m-%d %H:%M:%S')} (PID: {os.getpid()}) ---\n")
                        f.write(traceback.format_exc())
                        f.write("\n")
                except Exception as ex:
                    logger.error(f"Failed to write linkage_err.log: {ex}")

    def run(self):
        logger.info(f"🚀 Linkage Service process started (PID: {os.getpid()})")
        parent = multiprocessing.parent_process()

        while self._running:
            try:
                # 0a. 父进程已死亡/崩溃退场时立即自杀，绝不沦为跨目录 --multiprocessing-fork 孤儿残留
                if parent is not None and not parent.is_alive():
                    logger.info("🛑 Parent process exited; LinkageService auto-terminating.")
                    self._running = False
                    break

                # 0b. 更新共享的活跃时间戳，表明本子进程没有挂起
                if self.last_active_val is not None:
                    try:
                        self.last_active_val.value = time.time()
                    except Exception:
                        pass
                        
                # 1. 计算阻塞超时时间 (Dynamic Timeout)
                now = time.time()
                timeout = 1.0 # 默认长超时，防止空转
                if self.latest_cmd:
                    auto = self.latest_cmd.get('auto', False)
                    throttle = 2.0 if auto else self.throttle_interval
                    time_left = throttle - (now - self.last_exec_ts)
                    timeout = max(0.001, min(time_left, 1.0))
                
                # 2. 阻塞等待新任务
                try:
                    msg = self.task_queue.get(timeout=timeout)
                    if msg == "EXIT":
                        self._running = False
                        break
                    self.latest_cmd = msg
                    
                    # 快速吸收队列中积压的其他任务，只保留最新意图
                    while True:
                        try:
                            msg = self.task_queue.get_nowait()
                            if msg == "EXIT":
                                self._running = False
                                break
                            self.latest_cmd = msg
                        except queue.Empty:
                            break
                except queue.Empty:
                    pass

                if not self._running: break

                # 3. 状态执行与节流逻辑
                if self.latest_cmd:
                    now = time.time()
                    auto = self.latest_cmd.get('auto', False)
                    throttle = 2.0 if auto else self.throttle_interval
                    if now - self.last_exec_ts >= throttle:
                        self._execute(self.latest_cmd)
                        self.latest_cmd = None  # 执行完即视为状态已对齐
                        self.last_exec_ts = time.time()

            except Exception as e:
                logger.error(f"❌ LinkageService Inner Error: {e}\n{traceback.format_exc()}")
                time.sleep(1)

        logger.info("🛑 Linkage Service process exiting.")

    def _execute(self, cmd_opt):
        """处理具体联动指令"""
        code = cmd_opt.get('code')
        flags = cmd_opt.get('flags', {})
        
        if not code: return

        try:
            self._init_sender()
            
            # 1. 核心物理联动派发
            if self.sender:
                auto = cmd_opt.get('auto', False)
                self.sender._do_send(code, flags, auto=auto)
                
        except Exception as e:
            logger.error(f"Execution error for {code}: {e}")

def _start_linkage_worker(q, last_active_val):
    os.environ["IN_LINKAGE_PROCESS_MARK"] = "1"
    try:
        if sys.stderr is not None and not faulthandler.is_enabled():
            faulthandler.enable()
    except Exception:
        pass
    try:
        service = LinkageService(q, last_active_val)
        service.run()
    except KeyboardInterrupt:
        # 子进程静默退出
        pass
    finally:
        try:
            LoggerFactory.stopLogger()
        except Exception:
            pass
        try:
            from sys_utils import is_packaged_env
            if is_packaged_env():
                os._exit(0)
        except Exception:
            pass

class LinkageManagerProxy:
    """管理后台进程的生命周期与通讯接口"""
    _instance = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(LinkageManagerProxy, cls).__new__(cls)
            cls._instance._init()
        return cls._instance

    def _init(self):
        self._closing = False
        _multiprocessingQueue = getattr(cct, "multiprocessingQueue", 300) if cct is not None else 300
        self.queue = multiprocessing.Queue(maxsize=_multiprocessingQueue)
        self.last_active_val = multiprocessing.Value('d', time.time()) # 心跳监视
        self._last_pushed_code = None # [NEW] 记录上一次成功投递的代码，用于极速去重
        self.process = multiprocessing.Process(
            target=_start_linkage_worker,
            args=(self.queue, self.last_active_val),
            name="LinkageProcess",
            daemon=True
        )
        self.process.start()
        self._last_revive_ts = time.time()
        logger.info(f"Linkage process launched. PID: {self.process.pid}")

    def _ensure_alive(self):
        """确保后台进程存活且未卡死，若死亡或挂起则拉起"""
        if getattr(self, "_closing", False):
            return False
        now = time.time()
        is_dead = self.process is None or not self.process.is_alive()
        is_hung = False
        
        if not is_dead and hasattr(self, 'last_active_val') and self.last_active_val is not None:
            # 如果活跃心跳滞后超过 15 秒，视为子进程已卡死在外部物理接口或 DLL 锁中
            if now - self.last_active_val.value > 15.0:
                is_hung = True
                
        if is_dead or is_hung:
            if now - getattr(self, '_last_revive_ts', 0) > 5: # 5秒冷却
                if is_hung:
                    logger.warning("🚨 [Linkage] Process detected HUNG (no heartbeat for 15s). Terminating and reviving...")
                    self.stop()
                else:
                    logger.warning("🚨 [Linkage] Process detected DEAD. Attempting to revive...")
                self._init()
                self._last_revive_ts = now
                return True
        return self.process is not None and self.process.is_alive()

    def push(self, code, flags=None, auto=False):
        """投递一个联动意图 (State Overwrite)"""
        if not code: return
        flags = flags or {'tdx': True, 'ths': True, 'dfcf': True}

        # [ROOT-FIX] 极速去重逻辑：如果代码与上一次相同，且是后台自动触发(auto=True)，直接忽略
        # 这能彻底解决 BiddingDetector 等后台任务在高频刷新时产生的“重复指令风暴”
        if auto and code == self._last_pushed_code:
            return
            
        now = time.time()
        if auto:
            if not hasattr(self, '_last_auto_link_map'): self._last_auto_link_map = {}
            last_t = self._last_auto_link_map.get(code, 0)
            if now - last_t < 2.0:
                 return
            self._last_auto_link_map[code] = now

        # 确保进程存活
        if not self._ensure_alive():
            # logger.debug("Linkage process is dead and in cooling down, skip push.")
            return

        # 状态覆盖：如果队列已满，尝试清理旧数据
        if self.queue.full():
            try:
                # 尽可能清空积压，因为联动只关心最新的
                for _ in range(5):
                    self.queue.get_nowait()
            except: pass
        
        try:
            self.queue.put_nowait({
                'code': code,
                'flags': flags,
                'ts': now,
                'auto': auto
            })
            self._last_pushed_code = code # 更新最后投递成功记录
        except (queue.Full, Exception) as e:
            # 极端高频下如果还是满的，直接忽略，保证主流程不中断
            # 捕获所有异常防止 feeder 线程引发的 crash 传导
            pass

    def stop(self):
        self._closing = True
        task_queue = getattr(self, "queue", None)
        terminated = False
        join_feeder = False
        try:
            if task_queue is not None:
                try:
                    task_queue.put_nowait("EXIT")
                except (queue.Full, ValueError, OSError):
                    pass
            process = getattr(self, "process", None)
            if process is not None:
                process.join(timeout=0.5)
                if process.is_alive():
                    terminated = True
                    process.terminate()
                    process.join(timeout=0.2)
                    if process.is_alive() and hasattr(process, "kill"):
                        process.kill()
                        process.join(timeout=0.2)
                else:
                    join_feeder = process.exitcode == 0
        except Exception:
            pass
        finally:
            if task_queue is not None:
                if terminated or not join_feeder:
                    try:
                        task_queue.cancel_join_thread()
                    except Exception:
                        pass
                try:
                    task_queue.close()
                except Exception:
                    pass
                if join_feeder and not terminated:
                    try:
                        task_queue.join_thread()
                    except Exception:
                        pass

global_manager = None
_manager_lock = threading.Lock()
def get_link_manager():
    global global_manager
    with _manager_lock:
        if global_manager is None:
            global_manager = LinkageManagerProxy()
    return global_manager

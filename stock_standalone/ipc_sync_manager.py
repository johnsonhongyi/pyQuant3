# -*- coding: utf-8 -*-
"""
Created At: 2026-06-26
Description: 通用实时行情数据同步管理器 (Generic Realtime Data Sync Manager)
             封装了底层 TCP Socket 数据监听、协议包反序列化、增量/全量合并以及命名管道同步反馈。
             可跨模块、跨窗口复用，并支持在非 Pandas 环境下的安全降级。

==============================================================================
📡 系统 IPC 静态端口注册与分配总表 (SYSTEM IPC STATIC PORTS REGISTRY)
------------------------------------------------------------------------------
所有接入量化平台的子进程、独立窗口、分析工具，请严格遵循以下静态端口分配规范，
严禁未经注册随意硬编码端口导致套接字冲突 (WinError 10048)！

端口 (Port) | 服务标识 (Service Name) | 作用与使用程序                               | 通信机制               | 常态流订阅
-----------+------------------------+--------------------------------------------+-----------------------+-----------
26668      | visualizer             | 交易可视化看板 (trade_visualizer_qt6.py)     | TCP Socket + NamedPipe| 是 (TK直连/管道兜底)
26670      | ats_terminal           | ATS 主操盘终端 (stock_live_strategy.py, v2) | TCP Socket + NamedPipe| 是 (常态增量/全量流)
26671      | multi_period           | 多周期策略引擎 / 人气共振 (MultiPeriod)      | TCP Socket + NamedPipe| 是 (常态增量/全量流)
26672      | stock_name_http        | 股票代码/简称本地微服务 (sys_utils.py)      | HTTP REST (GET /)     | 否 (单次查询)
26675      | ipo_detector           | 新股次新超短检测中心 & 集中交易指挥室        | TCP Socket + NamedPipe| 是 (常态增量/全量流)
==============================================================================
"""
import os
import sys
import time
import socket
import struct
import pickle
import threading
import json
from datetime import datetime
from typing import Dict, List, Optional, Any, Callable

# ── 官方静态端口常量定义 ──
PORT_VISUALIZER = 26668       # 交易可视化看板
PORT_ATS_TERMINAL = 26670     # ATS 主操盘终端
PORT_MULTI_PERIOD = 26671     # 多周期策略引擎 / 人气共振
PORT_STOCK_NAME_HTTP = 26672  # 股票代码/简称本地 HTTP 基础服务
PORT_IPO_DETECTOR = 26675     # 新股次新超短检测中心 & 集中交易指挥室

# ── 备用端口段分配 ──
FALLBACK_PORTS_MAP: Dict[str, List[int]] = {
    "multi_period": [PORT_MULTI_PERIOD, 26679, 26680, 26681],
    "ipo_detector": [PORT_IPO_DETECTOR, 26685, 26686, 26687],
}


class IPCSyncManager:
    """
    通用实时数据同步管理器，使用跟 ATS / 可视化器一致的协议与主程序通信
    支持全量数据 (UPDATE_DF_ALL) 与增量数据 (UPDATE_DF_DIFF) 的高效原地合入
    """
    def __init__(
        self,
        port: int = PORT_MULTI_PERIOD,
        service_name: str = "multi_period",
        data_callback: Optional[Callable] = None,
        logger: Optional[Any] = None,
        silent_bind_fail: bool = False,
        stale_sync_interval: Optional[float] = 600.0
    ):
        self.port = port
        self.service_name = service_name
        self.data_callback = data_callback
        self.callback_codes_provider = None
        self.logger = logger
        self.silent_bind_fail = silent_bind_fail
        self.stale_sync_interval = stale_sync_interval
        
        self.current_df = None
        self.df_lock = threading.Lock()
        
        self._listener_running = False
        self._stop_event = threading.Event()
        self.is_bound = False
        self._bind_event = threading.Event()
        self.server_socket = None
        self._listener_thread = None
        self._heartbeat_thread = None
        self.last_recv_t = time.time()
        
        self.pipe_name = r'\\.\pipe\instock_tk_pipe'
        
    def log_info(self, msg):
        if self.logger:
            self.logger.info(msg)
        else:
            print(f"[IPCSyncManager] {msg}")

    def log_error(self, msg):
        if self.logger:
            self.logger.error(msg)
        else:
            print(f"[IPCSyncManager] ERROR: {msg}")

    def start(self):
        """开启后台 TCP 监听服务，并向主进程请求初始数据"""
        self._listener_running = True
        self._stop_event.clear()
        self.is_bound = False
        self._bind_event.clear()
        self._listener_thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._listener_thread.start()
        
        # 启动心跳探测与自动重连同步线程
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._heartbeat_thread.start()
        
        self.log_info(f"启动同步管理器，监听本地端口: {self.port}")

    def stop(self):
        """安全停止监听并向主程序注销订阅"""
        try:
            self.unsubscribe_stream()
        except Exception:
            pass
        self._listener_running = False
        self._stop_event.set()
        self.is_bound = False
        self._bind_event.clear()
        with self.df_lock:
            self.current_df = None
        if self.server_socket:
            try:
                self.server_socket.close()
            except Exception:
                pass
        self.log_info("同步管理器已停止监听")

    def get_current_df(self, codes=None):
        """线程安全获取独立快照；可按代码取行，保留全部列与原始精度。"""
        with self.df_lock:
            if self.current_df is not None:
                if codes is not None:
                    return self.current_df.take(self.current_df.index.isin(codes).nonzero()[0])
                return self.current_df.copy()
            return None

    def request_full_sync(self, force=False, min_interval=10.0, subscribe=True):
        """
        通过 Windows 命名管道向主程序发送 REQ_FULL_SYNC，拉取全量行情快照并申请/维持常态流订阅
        :param force: 是否强制无视 10 秒防刷门控
        :param min_interval: 最小请求间隔秒数
        :param subscribe: 是否向 TK 注册为常态化流式推送订阅者 (支持全量与增量变动自动推送)
        """
        now = time.time()
        last_req = getattr(self, '_last_req_full_sync_t', 0.0)
        if not force and (now - last_req < min_interval):
            return True
        self._last_req_full_sync_t = now

        cmd_dict = {
            "cmd": "REQ_FULL_SYNC",
            "port": self.port,
            "service_name": self.service_name,
            "client_name": self.service_name,
            "subscribe": subscribe
        }
        payload = json.dumps(cmd_dict, ensure_ascii=False).encode("utf-8")
        
        for attempt in range(5):
            try:
                import win32file
                import win32pipe
                import winerror
                import pywintypes
                
                handle = win32file.CreateFile(
                    self.pipe_name, win32file.GENERIC_WRITE, 0, None,
                    win32file.OPEN_EXISTING, 0, None
                )
                win32file.WriteFile(handle, payload)
                win32file.CloseHandle(handle)
                self.log_info(f"成功发送同步/订阅请求 REQ_FULL_SYNC (Port={self.port}, sub={subscribe}, 第 {attempt+1} 次尝试)")
                return True
            except Exception as e:
                time.sleep(0.5)
        self.log_error("发送全量同步请求 REQ_FULL_SYNC 失败，主程序管道可能未准备就绪")
        return False

    def subscribe_stream(self) -> bool:
        """向 TK 主进程握手申请注册常态推送数据流 (支持全量与高频增量变动推送)"""
        cmd_dict = {
            "cmd": "SUBSCRIBE_STREAM",
            "port": self.port,
            "service_name": self.service_name,
            "client_name": self.service_name,
            "subscribe": True
        }
        payload = json.dumps(cmd_dict, ensure_ascii=False).encode("utf-8")
        try:
            import win32file
            handle = win32file.CreateFile(
                self.pipe_name, win32file.GENERIC_WRITE, 0, None,
                win32file.OPEN_EXISTING, 0, None
            )
            win32file.WriteFile(handle, payload)
            win32file.CloseHandle(handle)
            self.log_info(f"成功向主程序握手注册常态流订阅 SUBSCRIBE_STREAM (Port={self.port}, Service={self.service_name})")
            return True
        except Exception as e:
            self.log_error(f"握手注册常态流订阅失败: {e}")
            return False

    def unsubscribe_stream(self) -> bool:
        """通知 TK 释放当前端口的常态订阅，避免客户端退出后继续推送。"""
        cmd_dict = {
            "cmd": "UNSUBSCRIBE_STREAM",
            "port": self.port,
            "service_name": self.service_name,
            "client_name": self.service_name,
        }
        payload = json.dumps(cmd_dict, ensure_ascii=False).encode("utf-8")
        try:
            import win32file
            handle = win32file.CreateFile(
                self.pipe_name, win32file.GENERIC_WRITE, 0, None,
                win32file.OPEN_EXISTING, 0, None
            )
            win32file.WriteFile(handle, payload)
            win32file.CloseHandle(handle)
            self.log_info(f"已向主程序注销常态流订阅 (Port={self.port})")
            return True
        except Exception as e:
            self.log_error(f"注销常态流订阅失败: {e}")
            return False

    def _heartbeat_loop(self):
        """自动定时心跳，在需要时（冷启动或长时间未收到更新）自动向主程序发起同步请求"""
        last_request_t = 0
        
        while self._listener_running:
            if not getattr(self, 'is_bound', False):
                time.sleep(0.2)
                continue

            now = time.time()
            has_data = False
            with self.df_lock:
                if self.current_df is not None and not self.current_df.empty:
                    has_data = True
            
            should_sync = False
            if not has_data:
                # 首次冷启动立即请求；失败后的自动重试仅在交易时段进行。
                if last_request_t == 0:
                    should_sync = True
                elif now - last_request_t > 60:
                    last_request_t = now
                    try:
                        from JohnsonUtil import commonTips as cct
                        should_sync = cct.get_work_time()
                    except Exception:
                        should_sync = False
            else:
                # 可选：仅在交易时段内对长时间无更新的连接发起低频续期。
                try:
                    from JohnsonUtil import commonTips as cct
                    is_work_time = cct.get_work_time()
                except Exception:
                    is_work_time = False

                if (self.stale_sync_interval is not None and is_work_time
                        and now - self.last_recv_t > self.stale_sync_interval):
                    if now - last_request_t > 60:
                        should_sync = True
            
            if should_sync:
                last_request_t = now
                self.request_full_sync(subscribe=True)
            
            # 按电源模式自适应心跳间隔（Event.wait 退出 0ms 瞬时响应）
            try:
                from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                _hb_wait = _pmb_sec(3.0, 15.0, 45.0)
            except Exception:
                _hb_wait = 3.0
            if self._stop_event.wait(_hb_wait):
                break

    def _listen_loop(self):
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            try:
                self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except Exception:
                self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        else:
            self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        try:
            self.server_socket.bind(('127.0.0.1', self.port))
            self.server_socket.listen(5)
            self.is_bound = True
        except Exception as e:
            self.is_bound = False
            if self.silent_bind_fail:
                if self.logger:
                    self.logger.debug(f"[IPCSyncManager] 静默探测端口 {self.port} 暂不可用/被占用: {e}")
            else:
                self.log_error(f"绑定端口 {self.port} 失败: {e}")
            self._bind_event.set()
            return
        self._bind_event.set()

        while self._listener_running:
            try:
                conn, addr = self.server_socket.accept()
                if not self._listener_running:
                    try: conn.close()
                    except: pass
                    break
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
            except Exception as e:
                if self._listener_running:
                    self.log_error(f"Socket accept 异常: {e}")
                break

    def _handle_client(self, conn):
        try:
            conn.settimeout(2.0)
            prefix = conn.recv(4)
            if not prefix or prefix != b"DATA":
                return
            
            len_buf = conn.recv(4)
            if len(len_buf) < 4:
                return
            length = struct.unpack("!I", len_buf)[0]
            
            data = bytearray()
            while len(data) < length:
                packet = conn.recv(min(length - len(data), 65536))
                if not packet:
                    break
                data.extend(packet)
                
            if len(data) == length:
                payload = pickle.loads(data)
                del data, packet
                if isinstance(payload, tuple) and len(payload) >= 2:
                    cmd, body = payload[0], payload[1]
                    if cmd == 'UPDATE_DF_DATA':
                        self._process_data_package(body)
        except Exception as e:
            self.log_error(f"数据接收或解析异常: {e}")
        finally:
            try: conn.close()
            except: pass

    def _process_data_package(self, data_pkg):
        import pandas as pd
        self.last_recv_t = time.time()  # 记录最新一次行情接收的时间戳
        msg_type = 'UPDATE_DF_ALL'
        df_payload = None
        
        if isinstance(data_pkg, dict):
            msg_type = data_pkg.get('type', 'UPDATE_DF_ALL')
            df_payload = data_pkg.get('data')
            if df_payload is None:
                df_payload = data_pkg.get('full_snapshot')
        elif isinstance(data_pkg, pd.DataFrame):
            df_payload = data_pkg
        elif isinstance(data_pkg, tuple) and len(data_pkg) > 0:
            df_payload = data_pkg[0]
            
        if df_payload is None or not isinstance(df_payload, pd.DataFrame) or df_payload.empty:
            return

        # 1. 规整并对齐 DataFrame 索引 (规范为 6 位数字字符串)
        df_payload = df_payload.copy()
        if 'code' in df_payload.columns:
            df_payload['code'] = df_payload['code'].astype(str).str.strip().str.zfill(6)
            df_payload.set_index('code', inplace=True)
        else:
            df_payload.index = df_payload.index.astype(str).str.strip().str.zfill(6)
            df_payload.index.name = 'code'

        # 2. 合并更新 (全量/增量)
        # 冷启动/重连/次日跨日时绝不能把 UPDATE_DF_DIFF 当作全量底座。
        # 否则未变化的慢字段（如 ma20d/ma60d/category 等）会永久缺失，
        # 上层评分会退化为默认值，直到下一次真正的 UPDATE_DF_ALL。
        today_str = datetime.now().strftime("%Y-%m-%d")
        last_cache_date = getattr(self, '_last_cache_date', None)
        is_date_rollover = bool(last_cache_date is not None and last_cache_date != today_str)

        need_full_sync = False
        added_rows = False
        with self.df_lock:
            if msg_type == 'UPDATE_DF_DIFF' and (self.current_df is None or self.current_df.empty or is_date_rollover):
                need_full_sync = True
                if is_date_rollover:
                    self.current_df = None  # 跨日清空昨日旧底座
            elif msg_type == 'UPDATE_DF_DIFF':
                try:
                    df_diff = df_payload
                    # 💥 支持 MultiIndex 格式列 (如由 df.compare 产出)
                    if isinstance(df_diff.columns, pd.MultiIndex):
                        new_cols = {}
                        for col in df_diff.columns:
                            if isinstance(col, tuple) and len(col) >= 2:
                                base_col, val_type = col[0], col[1]
                                if val_type == 'self':
                                    new_cols[base_col] = df_diff[col]
                        df_diff = pd.DataFrame(new_cols, index=df_diff.index)
                    
                    # 🛡️【新列自动合入】：确保 diff 中新增加的特征列同步合入 self.current_df
                    for col in df_diff.columns:
                        if col not in self.current_df.columns:
                            self.current_df[col] = df_diff[col]

                    common_idx = self.current_df.index.intersection(df_diff.index)
                    if len(common_idx) > 0:
                        for col in df_diff.columns:
                            if col in self.current_df.columns:
                                try:
                                    col_data = df_diff.loc[common_idx, col]
                                    valid_mask = col_data.notna()
                                    valid_indices = valid_mask[valid_mask].index
                                    if len(valid_indices) > 0:
                                        self.current_df.loc[valid_indices, col] = df_diff.loc[valid_indices, col]
                                except Exception as column_err:
                                    raise ValueError(f"增量列 {col} 合并失败") from column_err
                    # 合并新增的个股并触发全量拉取
                    new_idx = df_diff.index.difference(self.current_df.index)
                    if len(new_idx) > 0:
                        self.current_df = pd.concat([self.current_df, df_diff.loc[new_idx]])
                        added_rows = True
                except Exception as merge_err:
                    self.log_error(f"合并增量数据失败，丢弃差分并请求全量: {merge_err}")
                    self.current_df = None
                    need_full_sync = True
            else:
                self.current_df = df_payload
                self._last_cache_date = today_str

        if need_full_sync:
            reason = "跨日交易日变更" if is_date_rollover else "无全量基线或合并失败"
            self.log_info(
                f"检测到 {reason} 的 UPDATE_DF_DIFF，拒绝以残缺 diff 初始化缓存；立即请求 UPDATE_DF_ALL"
            )
            self.request_full_sync(force=True, min_interval=0.0, subscribe=True)
            return
        if added_rows:
            self.request_full_sync(force=False)

        # 3. 及时通知主进程确认已接收，防止主进程重试造成带宽挤占
        if isinstance(data_pkg, dict) and data_pkg.get('source_version') is not None \
                and data_pkg.get('sync_session') is not None:
            self._send_received_feedback(data_pkg['source_version'], data_pkg['sync_session'])
        else:
            self._send_received_feedback()

        # 4. 触发外部 UI 渲染或业务处理回调
        if self.data_callback:
            try:
                provider = self.callback_codes_provider
                codes = provider() if provider is not None else None
                self.data_callback(self.get_current_df(codes))
            except Exception as cb_err:
                self.log_error(f"执行数据回调失败: {cb_err}")

    def _send_received_feedback(self, source_version=None, sync_session=None):
        """通过管道发送确认指令"""
        cmd_dict = {"cmd": "ATS_RECEIVED", "port": self.port}
        if source_version is not None and sync_session is not None:
            cmd_dict.update(source_version=source_version, sync_session=sync_session)
        payload = json.dumps(cmd_dict, ensure_ascii=False).encode("utf-8")
        try:
            import win32file
            handle = win32file.CreateFile(
                self.pipe_name, win32file.GENERIC_WRITE, 0, None,
                win32file.OPEN_EXISTING, 0, None
            )
            win32file.WriteFile(handle, payload)
            win32file.CloseHandle(handle)
        except Exception:
            pass


# =========================================================================
# 🏭 系统统一服务单例工厂 (Service-Oriented IPC Sync Manager Factory)
# ------------------------------------------------------------------------------
# 业务层统一通过以下工厂函数获取专属单例，彻底杜绝端口冲突与重复绑定。
# =========================================================================
_SERVICE_MANAGERS: Dict[str, IPCSyncManager] = {}
_MGR_LOCK = threading.Lock()


def get_ipc_sync_manager(
    service_name: str = "multi_period",
    candidate_ports: Optional[List[int]] = None,
    data_callback: Optional[Callable] = None,
    logger: Optional[Any] = None,
    auto_start: bool = True,
    stale_sync_interval: Optional[float] = 600.0
) -> Optional[IPCSyncManager]:
    """
    根据服务标识 (service_name) 获取或初始化专属 IPCSyncManager 单例。
    内部自动根据 FALLBACK_PORTS_MAP 尝试候选静态/备选端口，具备自适应静默探测防冲突能力。
    """
    global _SERVICE_MANAGERS
    with _MGR_LOCK:
        if service_name in _SERVICE_MANAGERS:
            mgr = _SERVICE_MANAGERS[service_name]
            if auto_start and not getattr(mgr, '_listener_running', False):
                mgr.start()
                if getattr(mgr, '_bind_event', None):
                    mgr._bind_event.wait(timeout=1.5)
            if auto_start and not getattr(mgr, 'is_bound', False):
                return None
            return mgr

        ports_to_try = candidate_ports or FALLBACK_PORTS_MAP.get(
            service_name,
            [PORT_IPO_DETECTOR if service_name == "ipo_detector" else PORT_MULTI_PERIOD]
        )

        for p in ports_to_try:
            try:
                # 候选探测时开启 silent_bind_fail，防止误报红字
                mgr = IPCSyncManager(
                    port=p,
                    service_name=service_name,
                    data_callback=data_callback,
                    logger=logger,
                    silent_bind_fail=True,
                    stale_sync_interval=stale_sync_interval
                )
                if auto_start:
                    mgr.start()
                    if getattr(mgr, '_bind_event', None):
                        mgr._bind_event.wait(timeout=1.5)
                    if getattr(mgr, 'is_bound', False):
                        _SERVICE_MANAGERS[service_name] = mgr
                        if logger:
                            logger.info(f"⚡ [IPC 单例] 服务 '{service_name}' 成功绑定并常态流订阅于端口 Port={p}")
                        return mgr
                    else:
                        mgr.stop()
                else:
                    _SERVICE_MANAGERS[service_name] = mgr
                    return mgr
            except Exception as e:
                if logger:
                    logger.debug(f"[IPC 工厂] 服务 '{service_name}' 探测端口 {p} 失败: {e}")

        # 所有候选端口探测失败，打出正式错误
        err_msg = f"[IPC 工厂] 服务 '{service_name}' 所有候选端口 {ports_to_try} 均无法绑定，系统降级无 IPC 模式！"
        if logger:
            logger.error(err_msg)
        else:
            print(f"ERROR: {err_msg}")
        return None


def get_ipo_detector_ipc_sync_manager(
    data_callback: Optional[Callable] = None,
    logger: Optional[Any] = None,
    auto_start: bool = True
) -> Optional[IPCSyncManager]:
    """
    新股次新超短检测中心 & 集中交易指挥室专属 IPC 同步管理器 (默认端口 26675)
    与多周期策略引擎 26671 彻底隔离，绝无端口冲突。
    """
    return get_ipc_sync_manager(
        service_name="ipo_detector",
        candidate_ports=FALLBACK_PORTS_MAP["ipo_detector"],
        data_callback=data_callback,
        logger=logger,
        auto_start=auto_start
    )


def get_multi_period_ipc_sync_manager(
    data_callback: Optional[Callable] = None,
    logger: Optional[Any] = None,
    auto_start: bool = True
) -> Optional[IPCSyncManager]:
    """
    多周期策略引擎 / 人气共振专属 IPC 同步管理器 (默认端口 26671)
    """
    return get_ipc_sync_manager(
        service_name="multi_period",
        candidate_ports=FALLBACK_PORTS_MAP["multi_period"],
        data_callback=data_callback,
        logger=logger,
        auto_start=auto_start
    )


def get_global_ipc_sync_manager() -> Optional[IPCSyncManager]:
    """
    向下兼容的全局通用接口，默认映射到多周期策略引擎专属单例
    """
    return get_multi_period_ipc_sync_manager()

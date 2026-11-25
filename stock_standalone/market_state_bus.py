# -*- coding: utf-8 -*-
from logger_utils import LoggerFactory
"""
MarketStateBus - 全局行情状态总线 (P0-3)
用于取代多进程/多线程之间的 Queue 传递，实现“覆盖式”发布与“拉取式”订阅。
核心优势：消除 Queue 堆积延迟，消费者永远读到最新快照。
"""

import threading
import time
import pandas as pd
import logging

logger = LoggerFactory.getLogger("MarketStateBus")

class MarketStateBus:
    """
    全局行情状态总线 - 单例模式
    """
    _instance = None
    _lock = threading.Lock()
    
    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance
    
    def __init__(self):
        if hasattr(self, '_initialized'): return
        self._data_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._df_all = pd.DataFrame()          # 完整行情 DataFrame
        self._df_filtered = pd.DataFrame()     # 过滤后的 UI DataFrame (用于展示)
        self._df_all_res = pd.DataFrame()      # 完整行情 DataFrame (Resampled)
        self._df_filtered_res = pd.DataFrame() # 过滤后的 UI DataFrame (Resampled, 用于展示)
        self._version = 0
        self._timestamp = 0
        self._resample_ui = None
        self._observers = []

    def register_observer(self, callback):
        """注册观察者回调，当有新数据发布时触发"""
        with self._lock:
            if callback not in self._observers:
                self._observers.append(callback)
        self._initialized = True
    
    def publish(self, df_all, df_filtered=None, df_all_res=None, df_filtered_res=None,
                copy_data=True, resample_ui=None):
        """
        生产者调用（通常在 update_tree 或 fetch_and_process 线程中）
        覆盖式发布。默认复制以隔离调用方；独占快照的生产者可转移所有权以避免重复深拷贝。
        """
        if df_all is None or df_all.empty:
            return
            
        # Serialize publishers while allowing readers to access the previous snapshot.
        with self._publish_lock:
            if copy_data:
                copies = {}
                def freeze(frame):
                    key = id(frame)
                    if key not in copies:
                        copies[key] = frame.copy()
                    return copies[key]
                frozen_all = freeze(df_all)
                frozen_filtered = freeze(df_filtered) if df_filtered is not None else frozen_all
                frozen_res = freeze(df_all_res) if df_all_res is not None else frozen_all
                frozen_filtered_res = freeze(df_filtered_res) if df_filtered_res is not None else frozen_filtered
            else:
                # The caller transfers exclusive ownership. Consumers must treat these frames as read-only.
                frozen_all = df_all
                frozen_filtered = df_filtered if df_filtered is not None else frozen_all
                frozen_res = df_all_res if df_all_res is not None else frozen_all
                frozen_filtered_res = (df_filtered_res if df_filtered_res is not None
                                       else frozen_filtered)
            with self._data_lock:
                self._df_all, self._df_filtered = frozen_all, frozen_filtered
                self._df_all_res, self._df_filtered_res = frozen_res, frozen_filtered_res
                self._version += 1
                self._timestamp = time.time()
                self._resample_ui = resample_ui
                current_version = self._version
            
        # ⚠️ 【死锁修复】将观察者回调移出 data_lock 锁范围 (AB-BA Deadlock Fix)
        # 观察者回调（如 _on_bus_data_ready）通常会调用 Tkinter 的 self.after 请求更新。
        # 如果在 _data_lock 块内调用，当主线程(持有Tk锁)试图读取最新行情(请求_data_lock)时，
        # 就会发生死锁：主线程等 _data_lock，后台线程等 Tk 锁。
        # 移出后打破此死锁循环。
        for obs in self._observers:
            try:
                obs(current_version)
            except Exception as e:
                logger.warning(f"总线观察者回调失败: {e}")
                
    def get_latest(self, since_version=0):
        """
        消费者调用 - 返回只读快照 (version, df_all, df_filtered, timestamp)
        如果 since_version 等于当前版本，返回 None (避免重复处理)
        """
        with self._data_lock:
            if self._version <= since_version:
                return None
            return (self._version, self._df_all, self._df_filtered, self._timestamp)

    def get_latest_dual(self, since_version=0):
        """
        消费者调用 - 返回包含 resampled 双轨的只读快照 (version, df_all, df_filtered, timestamp, df_all_res, df_filtered_res)
        如果 since_version 等于当前版本，返回 None (避免重复处理)
        """
        with self._data_lock:
            if self._version <= since_version:
                return None
            return (self._version, self._df_all, self._df_filtered, self._timestamp, self._df_all_res, self._df_filtered_res)

    def get_latest_version(self):
        with self._data_lock:
            return self._version

    def get_latest_dual_with_context(self, since_version=0):
        """Return both tracks and their producing period under the same lock."""
        with self._data_lock:
            if self._version <= since_version:
                return None
            return (self._version, self._df_all, self._df_filtered, self._timestamp,
                    self._df_all_res, self._df_filtered_res, self._resample_ui)

class AtomicStateStore:
    """
    UI 专用原子快照存储 (P0-2)
    用于解决 Tk 主线程刷新阻塞问题。
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._snapshot = None
        self._version = 0
        self._last_read_version = -1
    
    def update(self, data):
        """写入端：覆盖旧值"""
        with self._lock:
            self._snapshot = data
            self._version += 1
    
    def pull(self):
        """读取端：获取最新快照，如果没变化返回 None"""
        with self._lock:
            if self._version == self._last_read_version:
                return None
            self._last_read_version = self._version
            return self._snapshot

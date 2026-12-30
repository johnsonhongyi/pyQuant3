# -*- coding: utf-8 -*-
"""
ATS IPC Bridge
Provides read-only access to SQLite databases (trading_signals.db, signal_strategy.db)
for historical signals, transaction flows, and portfolio positions.
"""

import os
import json
import logging
import sqlite3
import socket
import threading
import queue
import pickle
import struct
import time
from datetime import datetime
import pandas as pd
from sys_utils import get_app_root
from db_utils import SQLiteConnectionManager

_MAX_IPC_CLIENTS = 2
_MAX_IPC_PAYLOAD_BYTES = 256 * 1024 * 1024
_IPC_FRAME_TIMEOUT_SEC = 30.0
_IPC_IDLE_TIMEOUT_SEC = 5.0

class IPCBridge:
    def expect_watchlist_full_snapshot(self, deadline):
        self._watchlist_full_until = deadline

    @staticmethod
    def _request_full_baseline():
        from data_utils import send_code_via_pipe, PIPE_NAME_TK
        import logging
        return send_code_via_pipe({
            "cmd": "REQ_FULL_SYNC", "port": 26670,
            "service_name": "ats_terminal", "client_name": "ats_terminal",
            "subscribe": True,
        }, logging.getLogger("ATS_Bridge"), PIPE_NAME_TK)

    def __init__(self):
        # Locate the default trading_signals.db
        self.db_path = os.path.join(get_app_root(), "trading_signals.db")
        if not os.path.exists(self.db_path):
            # Fallback to current directory for local testing
            self.db_path = "./trading_signals.db"
            
        self.db_manager = SQLiteConnectionManager.get_instance(self.db_path)

    def start_realtime_listener(self, port=26670, data_callback=None,
                                signal_callback=None, linkage_callback=None):
        """
        Starts a daemon TCP server thread on the specified port.
        Listens for real-time market data updates or signals from the main process.
        """
        self._listener_running = True
        self._client_lock = threading.Lock()
        self._active_client = None
        self.server_socket = None
        # One processor handles a client while at most one waits in the queue.
        self._client_queue = queue.Queue(maxsize=max(1, _MAX_IPC_CLIENTS - 1))

        def listen_loop():
            self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.server_socket.bind(('127.0.0.1', port))
                self.server_socket.listen(5)
                print(f"[IPCBridge] Realtime listener server started on 127.0.0.1:{port}")
            except Exception as e:
                print(f"[IPCBridge] Failed to bind realtime server to port {port}: {e}")
                return

            def process_clients():
                while self._listener_running or not self._client_queue.empty():
                    try:
                        client = self._client_queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    try:
                        with self._client_lock:
                            process = self._listener_running
                            if process:
                                self._active_client = client
                        if process:
                            self._handle_client(
                                client, data_callback, signal_callback, linkage_callback
                            )
                        else:
                            client.close()
                    finally:
                        with self._client_lock:
                            self._active_client = None
                        self._client_queue.task_done()

            threading.Thread(target=process_clients, daemon=True,
                             name="ATS_IPC_FrameProcessor").start()

            while self._listener_running:
                try:
                    conn, addr = self.server_socket.accept()
                    if not self._listener_running:
                        try:
                            conn.close()
                        except:
                            pass
                        break
                    try:
                        self._client_queue.put_nowait(conn)
                    except queue.Full:
                        conn.close()
                        continue
                except Exception as e:
                    if self._listener_running:
                        print(f"[IPCBridge] accept error: {e}")
                    break
        
        t = threading.Thread(target=listen_loop, daemon=True)
        t.start()
        return t

    def stop_listener(self):
        """
        Stops the realtime socket listener server cleanly by closing the socket.
        """
        self._listener_running = False
        if hasattr(self, '_client_lock'):
            with self._client_lock:
                active = self._active_client
                if active is not None:
                    try:
                        active.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    active.close()
                while True:
                    try:
                        waiting = self._client_queue.get_nowait()
                    except queue.Empty:
                        break
                    waiting.close()
                    self._client_queue.task_done()
        if hasattr(self, 'server_socket') and self.server_socket:
            try:
                self.server_socket.close()
            except Exception as e:
                print(f"[IPCBridge] Error closing server socket: {e}")

    @staticmethod
    def _recv_exact(conn, size, deadline):
        """Read a complete frame segment without allowing a slow peer to hold a worker forever."""
        chunks = bytearray()
        while len(chunks) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("IPC frame receive deadline exceeded")
            conn.settimeout(min(remaining, _IPC_IDLE_TIMEOUT_SEC))
            packet = conn.recv(min(size - len(chunks), 65536))
            if not packet:
                raise EOFError("incomplete IPC frame")
            chunks.extend(packet)
        return bytes(chunks)

    @staticmethod
    def _ack_data_frame(body):
        """Acknowledge accepted or intentionally ignored market frames to prevent retries."""
        try:
            import sys
            from sys_utils import get_app_root
            root = get_app_root()
            if root not in sys.path:
                sys.path.insert(0, root)
            from data_utils import send_code_via_pipe, PIPE_NAME_TK
            import logging
            feedback = {"cmd": "ATS_RECEIVED", "port": 26670}
            if isinstance(body, dict):
                feedback.update(
                    source_version=body.get("source_version"),
                    sync_session=body.get("sync_session"),
                )
            ack_logger = logging.getLogger("ATS_Bridge")
            if not send_code_via_pipe(feedback, ack_logger, pipe_name=PIPE_NAME_TK):
                ack_logger.warning("[IPC ACK] 回传TK失败 port=26670 source_version=%s；等待订阅保活/发送端超时恢复", feedback.get("source_version"))
        except Exception as exc:
            import logging
            logging.getLogger("ATS_Bridge").warning("[IPC ACK] 回传异常: %s", type(exc).__name__)

    def _handle_client(self, conn, data_callback, signal_callback,
                       linkage_callback=None):
        from ats.performance import ENABLED, measure, record
        perf_started = time.perf_counter()
        received_ns = time.monotonic_ns() if ENABLED else None
        receive_perf_ns = time.perf_counter_ns() if ENABLED else None
        trace = {}
        try:
            deadline = time.monotonic() + _IPC_FRAME_TIMEOUT_SEC
            try:
                prefix = self._recv_exact(conn, 4, deadline)
            except (EOFError, TimeoutError, socket.timeout):
                return
            if prefix == b"DATA":
                try:
                    len_buf = self._recv_exact(conn, 4, deadline)
                except (EOFError, TimeoutError, socket.timeout):
                    return
                length = struct.unpack("!I", len_buf)[0]
                if length <= 0 or length > _MAX_IPC_PAYLOAD_BYTES:
                    print(f"[IPCBridge] Rejected invalid payload size: {length}")
                    return
                try:
                    data = self._recv_exact(conn, length, deadline)
                except (EOFError, TimeoutError, socket.timeout):
                    return
                if len(data) == length:
                    deserialize_started = time.perf_counter()
                    payload = pickle.loads(data)
                    deserialize_ms = (time.perf_counter() - deserialize_started) * 1000
                    if isinstance(payload, tuple) and len(payload) >= 2:
                        cmd, body = payload[0], payload[1]
                        if ENABLED:
                            self._ats_receive_seq = getattr(self, '_ats_receive_seq', 0) + 1
                            trace = {
                                '_ats_receive_seq': self._ats_receive_seq,
                                '_ats_received_ns': received_ns,
                                '_ats_receive_perf_ns': receive_perf_ns,
                                'trade_date': datetime.now().strftime("%Y-%m-%d"),
                            }
                            if isinstance(body, dict):
                                trace.update({key: body[key] for key in (
                                    'sync_session', 'ver', 'source_version', 'trade_date',
                                    'source_wall_ns', 'source_clock_host', 'sector_version', 'type',
                                ) if body.get(key) is not None})
                                if body.get('source_clock_host') == socket.gethostname():
                                    try:
                                        peer = conn.getpeername()[0]
                                        trace['_ats_shared_wall_clock'] = peer.startswith('127.') or peer == '::1'
                                    except (AttributeError, OSError):
                                        pass
                            record('ipc.deserialize', deserialize_ms, trace, payload_bytes=length, command=cmd)
                        if cmd == 'UPDATE_DF_DATA' and isinstance(body, dict) and body.get('type') == 'UPDATE_LINKAGE_QUOTES':
                            if linkage_callback:
                                try:
                                    from system_linkage_quotes import normalize_supported_stock_code
                                    quote_frame = body.get('data')
                                    if not isinstance(quote_frame, pd.DataFrame):
                                        return
                                    if len(quote_frame) > 128:
                                        return
                                    quote_frame = quote_frame.copy()
                                    if 'code' in quote_frame.columns:
                                        codes = quote_frame['code'].astype(str).str.strip().map(
                                            normalize_supported_stock_code
                                        )
                                        quote_frame = quote_frame.loc[codes != ''].copy()
                                        quote_frame['code'] = codes.loc[codes != '']
                                        quote_frame.set_index('code', inplace=True, drop=False)
                                    else:
                                        codes = [normalize_supported_stock_code(code)
                                                 for code in quote_frame.index]
                                        quote_frame = quote_frame.loc[
                                            [index for index, code in zip(quote_frame.index, codes) if code]
                                        ].copy()
                                        quote_frame.index = [code for code in codes if code]
                                        quote_frame.index.name = 'code'
                                    raw_statuses = body.get('statuses', {})
                                    allowed_statuses = {
                                        'ready', 'stale', 'pending_fetch', 'quota_limited',
                                        'market_closed', 'unknown', 'unsupported',
                                    }
                                    statuses = {}
                                    if isinstance(raw_statuses, dict):
                                        for raw_code, raw_status in list(raw_statuses.items())[:512]:
                                            raw_code = str(raw_code or '').strip()
                                            code = normalize_supported_stock_code(raw_code)
                                            if not code and raw_code.isdigit() and 0 < len(raw_code) <= 6:
                                                code = raw_code.zfill(6)
                                            status = str(raw_status)
                                            if code and status in allowed_statuses:
                                                statuses[code] = status
                                    linkage_callback({
                                        'data': quote_frame,
                                        'statuses': statuses,
                                        'favorites_revision': int(body.get('favorites_revision', 0) or 0),
                                    })
                                except (TypeError, ValueError, OverflowError) as linkage_error:
                                    print(f"[IPCBridge] Rejected malformed linkage quotes: {linkage_error}")
                            return
                        if cmd == 'UPDATE_DF_DATA' and data_callback:
                            # 🚀【全量与增量双模解析】支持 dict 包装协议与裸 DataFrame
                            df_to_deliver = None
                            msg_type = 'UPDATE_DF_ALL'
                            if isinstance(body, dict):
                                msg_type = body.get('type', 'UPDATE_DF_ALL')
                                df_payload = body.get('data')
                            elif isinstance(body, pd.DataFrame):
                                df_payload = body
                            else:
                                df_payload = None

                            if isinstance(df_payload, pd.DataFrame) and not df_payload.empty:
                                off_hours_watchlist_full = False
                                # Keep the first cold-start baseline, then stop
                                # normalizing/merging repeated market frames while
                                # the TDX session is closed. ACK each dropped frame
                                # so TK does not retry it as unconfirmed work.
                                cached_df = getattr(self, "_cached_df", None)
                                if cached_df is not None and not cached_df.empty:
                                    try:
                                        from ats.tdx_realtime_fetcher import is_trading_time
                                        market_active = bool(is_trading_time()[0])
                                    except Exception:
                                        market_active = True
                                    if not market_active:
                                        # We keep the last good frame for off-hours UI,
                                        # but cannot advance its cursor without merging
                                        # this packet. Require a fresh full baseline at
                                        # the next active session before accepting diffs.
                                        self._cache_requires_full_baseline = True
                                        off_hours_watchlist_full = (
                                            msg_type == 'UPDATE_DF_ALL'
                                            and time.monotonic() < getattr(self, '_watchlist_full_until', 0)
                                        )
                                        if not off_hours_watchlist_full:
                                            self._ack_data_frame(body)
                                            return

                                try:
                                    # 规范化代码索引
                                    df_norm = df_payload.copy()
                                    if 'code' in df_norm.columns:
                                        df_norm['code'] = df_norm['code'].astype(str).str.strip().str.zfill(6)
                                        df_norm.set_index('code', inplace=True)
                                    else:
                                        df_norm.index = df_norm.index.astype(str).str.strip().str.zfill(6)
                                        df_norm.index.name = 'code'

                                    if off_hours_watchlist_full:
                                        # This snapshot is for the explicit watchlist request.
                                        # Keep the live baseline recovery requirement after lunch.
                                        if (body.get("sync_session") == getattr(self, '_cache_sync_session', None)
                                                and body.get("ver") is not None
                                                and getattr(self, '_cache_sync_version', None) is not None
                                                and int(body["ver"]) < self._cache_sync_version):
                                            return
                                        df_norm.attrs["_watchlist_off_hours_full"] = True
                                        self._watchlist_full_until = 0
                                        data_callback(df_norm)
                                        self._ack_data_frame(body)
                                        return

                                    # 增量合并 vs 全量覆盖
                                    # 冷启动/重连/次日跨日没有全量基线时，绝不能把 diff 当成完整行情。
                                    # 否则 ma20d/ma60d/category 等未变化列会直接缺失，评分层随之退化。
                                    today_str = datetime.now().strftime("%Y-%m-%d")
                                    versioned = (isinstance(body, dict) and body.get("sync_session") is not None
                                                 and body.get("ver") is not None)
                                    packet_session = str(body.get("sync_session")) if versioned else None
                                    packet_version = None
                                    if (
                                        msg_type == 'UPDATE_DF_DIFF'
                                        and getattr(self, '_cache_requires_full_baseline', False)
                                    ):
                                        self._cached_df = None
                                        self._cache_sync_session = None
                                        self._cache_sync_version = None
                                        now = time.monotonic()
                                        if now >= getattr(self, '_full_baseline_retry_at', 0):
                                            self._full_baseline_retry_at = now + 15.0
                                            try:
                                                self._request_full_baseline()
                                            except Exception:
                                                logging.getLogger('ATS_Bridge').exception('盘中全量行情基线请求失败')
                                        self._ack_data_frame(body)
                                        return
                                    if versioned:
                                        try:
                                            packet_version = int(body.get("ver"))
                                        except (TypeError, ValueError):
                                            self._cached_df = None
                                            self._request_full_baseline()
                                            return
                                    last_cache_date = getattr(self, '_last_cache_date', None)
                                    is_date_rollover = bool(last_cache_date is not None and last_cache_date != today_str)

                                    if versioned and msg_type == 'UPDATE_DF_DIFF':
                                        prior_session = getattr(self, '_cache_sync_session', None)
                                        prior_version = getattr(self, '_cache_sync_version', None)
                                        if (self._cached_df is None or prior_session != packet_session
                                                or prior_version is None):
                                            self._cached_df = None
                                            self._request_full_baseline()
                                            return
                                        if packet_version < prior_version:
                                            return
                                        if packet_version > prior_version + 1:
                                            self._cached_df = None
                                            self._request_full_baseline()
                                            return
                                    elif versioned and msg_type == 'UPDATE_DF_ALL':
                                        prior_session = getattr(self, '_cache_sync_session', None)
                                        prior_version = getattr(self, '_cache_sync_version', None)
                                        if (prior_session == packet_session and prior_version is not None
                                                and packet_version < prior_version):
                                            return

                                    if msg_type == 'UPDATE_DF_DIFF' and (
                                        not hasattr(self, '_cached_df')
                                        or self._cached_df is None
                                        or self._cached_df.empty
                                        or is_date_rollover
                                    ):
                                        if is_date_rollover:
                                            self._cached_df = None
                                        try:
                                            self._request_full_baseline()
                                            print(f"[IPCBridge] {'Date rollover' if is_date_rollover else 'Cold-start'} diff rejected; requested UPDATE_DF_ALL baseline")
                                        except Exception:
                                            pass
                                        return
                                    elif msg_type == 'UPDATE_DF_DIFF':
                                        try:
                                            df_diff = df_norm
                                            if isinstance(df_diff.columns, pd.MultiIndex):
                                                new_cols = {}
                                                for col in df_diff.columns:
                                                    if isinstance(col, tuple) and len(col) >= 2:
                                                        base_col, val_type = col[0], col[1]
                                                        if val_type == 'self':
                                                            new_cols[base_col] = df_diff[col]
                                                df_diff = pd.DataFrame(new_cols, index=df_diff.index)

                                            from ats.frame_merge import merge_sparse_frame
                                            with measure('ipc.merge', trace, rows=len(df_diff), columns=len(df_diff.columns)):
                                                self._cached_df = merge_sparse_frame(self._cached_df, df_diff)
                                            with measure('ipc.publish_copy', trace, rows=len(self._cached_df)):
                                                df_to_deliver = self._cached_df.copy()
                                        except Exception as merge_err:
                                            print(f"[IPCBridge] Diff merge failed; requesting full baseline: {merge_err}")
                                            self._cached_df = None
                                            self._request_full_baseline()
                                            return
                                    else:
                                        self._cached_df = df_norm.copy()
                                        self._last_cache_date = today_str
                                        # Transfer this private normalized frame to the receiver.
                                        # The bridge mutates only its separate cache on later diffs.
                                        df_to_deliver = df_norm
                                except Exception as preprocess_err:
                                    print(f"[IPCBridge] Background DataFrame preprocess error: {preprocess_err}")
                                    self._cached_df = None
                                    self._request_full_baseline()
                                    return

                            if df_to_deliver is not None:
                                if isinstance(body, dict):
                                    if msg_type == 'UPDATE_DF_DIFF':
                                        _cached_attrs = getattr(self._cached_df, "attrs", None) or {}
                                        _q_td = (
                                            body.get("trade_date")
                                            or df_payload.attrs.get("trade_date")
                                            or _cached_attrs.get("_ipc_quote_trade_date")
                                        )
                                    else:
                                        _q_td = body.get("trade_date") or df_payload.attrs.get("trade_date")
                                    df_to_deliver.attrs.update({
                                        "type": msg_type,
                                        "ver": body.get("ver"),
                                        "source_version": body.get("source_version"),
                                        "sync_session": body.get("sync_session"),
                                        "trade_date": _q_td or today_str,
                                        "_ipc_quote_trade_date": _q_td,
                                        "sector_version": body.get("sector_version"),
                                        "sector_data": body.get("sector_data"),
                                        "next_day_watch": body.get("next_day_watch"),
                                    })
                                    if getattr(self, "_cached_df", None) is not None:
                                        self._cached_df.attrs["_ipc_quote_trade_date"] = _q_td
                                if ENABLED:
                                    df_to_deliver.attrs.update(trace)
                                    record('ipc.publish', (time.perf_counter_ns() - receive_perf_ns) / 1e6,
                                           df_to_deliver, rows=len(df_to_deliver), columns=len(df_to_deliver.columns),
                                           packet_rows=len(df_payload), packet_columns=len(df_payload.columns),
                                           payload_bytes=length)
                                data_callback(df_to_deliver)
                                if isinstance(body, dict) and body.get("sync_session") is not None and body.get("ver") is not None:
                                    self._cache_sync_session = str(body.get("sync_session"))
                                    self._cache_sync_version = int(body.get("ver"))
                                else:
                                    # A legacy unversioned frame is a new base;
                                    # never let later versioned diffs inherit stale metadata.
                                    self._cache_sync_session = None
                                    self._cache_sync_version = None
                                if msg_type != 'UPDATE_DF_DIFF':
                                    self._cache_requires_full_baseline = False
                                    self._full_baseline_retry_at = 0
                                # ACK means the frame was validated, merged into the cache,
                                # and accepted by the receiver callback.
                                with measure('ipc.ack', trace):
                                    self._ack_data_frame(body)
                        elif cmd == 'SIGNAL' and signal_callback:
                            signal_callback(body)
                        elif cmd == 'SIGNALS' and signal_callback:
                            for item in body:
                                try:
                                    signal_callback(item)
                                except Exception as sig_err:
                                    print(f"[IPCBridge] Error in batched signal callback: {sig_err}")
        except Exception as e:
            print(f"[IPCBridge] _handle_client exception: {e}")
        finally:
            record('ipc.receive', (time.perf_counter() - perf_started) * 1000, trace)
            try:
                conn.close()
            except:
                pass

    def get_open_positions(self):
        """
        Query currently open positions from trade_records.
        """
        query = """
            SELECT code, name, buy_amount, buy_price, status, resample
            FROM trade_records
            WHERE status = 'OPEN'
        """
        try:
            with self.db_manager.execute_query(query) as cursor:
                columns = [col[0] for col in cursor.description]
                rows = cursor.fetchall()
                return pd.DataFrame(rows, columns=columns)
        except Exception as e:
            print(f"[IPCBridge] Failed to fetch open positions: {e}")
            return pd.DataFrame()

    def get_closed_positions(self, *, raise_on_error=False):
        """
        Query closed trade history from trade_records.
        """
        query = """
            SELECT code, name, buy_date, buy_price, buy_amount, sell_date, sell_price, profit, pnl_pct, status, buy_reason
            FROM trade_records
            WHERE status = 'CLOSED'
            ORDER BY sell_date DESC
        """
        try:
            with self.db_manager.execute_query(query) as cursor:
                columns = [col[0] for col in cursor.description]
                rows = cursor.fetchall()
                return pd.DataFrame(rows, columns=columns)
        except Exception as e:
            if raise_on_error:
                raise
            print(f"[IPCBridge] Failed to fetch closed positions: {e}")
            return pd.DataFrame()

    def get_all_trade_flows(self):
        """
        Queries all trade activities (buy/sell events).
        """
        query = """
            SELECT id, code, name, buy_date, buy_price, buy_amount, buy_reason, sell_date, sell_price, profit, status, action
            FROM trade_records
            ORDER BY id DESC
        """
        try:
            with self.db_manager.execute_query(query) as cursor:
                columns = [col[0] for col in cursor.description]
                rows = cursor.fetchall()
                return pd.DataFrame(rows, columns=columns)
        except Exception as e:
            print(f"[IPCBridge] Failed to fetch trade flows: {e}")
            return pd.DataFrame()

    def get_historical_signals(self, limit=1000):
        """
        Query historical decision signals from signal_history.
        """
        query = f"""
            SELECT date, code, name, price, action, position, reason, resample
            FROM signal_history
            ORDER BY date DESC
            LIMIT {limit}
        """
        try:
            with self.db_manager.execute_query(query) as cursor:
                columns = [col[0] for col in cursor.description]
                rows = cursor.fetchall()
                return pd.DataFrame(rows, columns=columns)
        except Exception as e:
            print(f"[IPCBridge] Failed to fetch signal history: {e}")
            return pd.DataFrame()

    def get_equity_curve_data(self, initial_capital=1000000.0, *, raise_on_error=False):
        """
        Constructs cumulative equity curve over time based on closed positions
        and available cash.
        """
        closed_df = (self.get_closed_positions(raise_on_error=True)
                     if raise_on_error else self.get_closed_positions())
        if closed_df.empty:
            # Empty means empty.  Fabricated curves make strategy validation
            # impossible and can be mistaken for real performance.
            return [], [], []

        # Sort by sell date to calculate running equity
        closed_df = closed_df.sort_values('sell_date')
        
        # Group profit by sell date
        daily_profits = closed_df.groupby('sell_date')['profit'].sum().reset_index()
        
        dates = daily_profits['sell_date'].tolist()
        profits = daily_profits['profit'].tolist()
        
        # Calculate cumulative returns
        strat_equity = []
        current = initial_capital
        for p in profits:
            current += p
            strat_equity.append(current)
            
        # Mock benchmark
        bench_equity = []
        bench_current = initial_capital
        for i in range(len(dates)):
            bench_current += (profits[i] * 0.4) # Benchmark performs 40% of our strategy's daily PnL
            bench_equity.append(bench_current)
            
        return dates, strat_equity, bench_equity

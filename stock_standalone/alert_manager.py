# -*- coding: utf-8 -*-
"""
Alert Manager - 混合终极版
1. 隔离周期：每条消息独立 COM/Engine 生命 (保证声音 100% 出来)
2. 响应循环：在隔离周期内使用 iterate() (保证点击删除/关闭秒级中断)
3. 多级 BEEP：高优先级报警带有显著蜂鸣提示
"""
import threading
import queue
from queue import Queue, Empty, Full
import time
from datetime import datetime
from typing import Optional, Any, Dict, List
import re
import os
from JohnsonUtil import commonTips as cct
# Fallback beep
try:
    import winsound
except ImportError:
    winsound = None

# Voice Engine Dependencies
# pyttsx3 and pythoncom are imported lazily in _voice_worker to save memory

from JohnsonUtil import LoggerFactory
logger = LoggerFactory.getLogger(name="AlertManager")
_VOICE_WORKER_DEBUG_ENABLED = False

def normalize_speech_text(text: str) -> str:
    """语音文本标准化：严格仅保留中英文、数字与安全标点，过滤所有 Emoji 与特殊符号，并将 6 位股票代码转为逐字朗读避免数值发音"""
    text = str(text)
    text = text.replace('%', '百分之')
    text = re.sub(r'(?<!\d)-(\d+(\.\d+)?)', r'负\1', text)
    text = re.sub(r'(?<!\d)\+(\d+(\.\d+)?)', r'正\1', text)
    text = re.sub(r'(\d+)\.(\d+)', r'\1点\2', text)
    
    # 🛡️ 股票代码转逐字朗读防数值化：如 "600137" 转换为 "六零零一三七"，绝不被 Windows SAPI 朗读为 "六十万零一百三十七"
    _DIGIT_MAP = {'0': '零', '1': '一', '2': '二', '3': '三', '4': '四', '5': '五', '6': '六', '7': '七', '8': '八', '9': '九'}
    def _code_to_cn_digits(match):
        code_digits = match.group(0)
        return ''.join(_DIGIT_MAP.get(ch, ch) for ch in code_digits)

    # 匹配独立的 6 位连续数字 (标准 A 股代码) 并转为汉字单个数字
    text = re.sub(r'(?<!\d)\d{6}(?!\d)', _code_to_cn_digits, text)

    # 白名单保留中文、字母、数字、常用标点
    text = re.sub(r'[^\w\s\u4e00-\u9fa5，。！、]', ' ', text)
    # 限制单条语音最多 60 个字符，避免长时间占用声卡
    text = ' '.join(text.split())[:60]
    return text

_cached_valid_audio_output_idx = None

def _speak_sapi(speaker, text, stop_event, interrupt_event=None, max_timeout=8.0, protect_from_interrupt=False):
    """Keep COM calls on the voice thread with a hard deadline to prevent deadlocks."""
    import time
    if stop_event.is_set():
        return 'CANCELLED'
    speaker.Speak(text, 1)  # SVSFlagsAsync
    deadline = time.monotonic() + max_timeout
    while not speaker.WaitUntilDone(50):
        interrupted = (not protect_from_interrupt) and (interrupt_event is not None and interrupt_event.is_set())
        cancelled = stop_event.is_set() or interrupted
        if cancelled or time.monotonic() > deadline:
            try:
                speaker.Speak('', 3)  # SVSFlagsAsync | SVSFPurgeBeforeSpeak
                speaker.WaitUntilDone(150)
            except Exception:
                pass
            return 'CANCELLED' if cancelled else 'TIMEOUT'
    return 'SUCCESS'


def _voice_receipt(queue, item, status, key=None, started=False, reason=None):
    receipt = item.get('receipt') if isinstance(item, dict) else None
    if queue is not None and (receipt or (key and (started or status == 'START'))):
        deadline = item.get('deadline') if isinstance(item, dict) else None
        queue.put((status, key, receipt, time.time(), started, deadline, reason))


def _voice_worker(q: Queue, stop_event: threading.Event, interrupt_event: threading.Event, cancel_q: Queue, current_state: dict, feedback_queue: Queue = None, debug_enabled: bool = False):
    """
    语音播报后台线程 (Resolved mp.Queue GIL Crash)
    支持通过 cancel_q 跳过队列，并通过 current_state 标记当前状态
    """
    try:
        import pyttsx3
    except ImportError:
        pyttsx3 = None
        logger.warning("pyttsx3 unavailable; voice worker will use SAPI only")
    try:
        import pythoncom
    except ImportError:
        pythoncom = None
        logger.exception("Voice worker cannot initialize COM: pythoncom unavailable")
    import time
    
    # 默认不创建独立语音日志；仅 TK 显式开启 debug 时写盘。
    import logging
    w_logger = logging.getLogger("VoiceWorkerThread")
    w_logger.propagate = False
    if debug_enabled:
        w_logger.setLevel(logging.DEBUG)
        handler = next((h for h in w_logger.handlers
                        if getattr(h, "_voice_worker_debug_handler", False)), None)
        if handler is None:
            handler = logging.FileHandler(
                "voice_worker_debug.log",
                mode='a',
                encoding='utf-8',
                delay=True,
            )
            handler._voice_worker_debug_handler = True
            handler.setFormatter(logging.Formatter(
                '[%(asctime)s] [ProcessWorker-%(process)d] %(message)s',
                '%Y-%m-%d %H:%M:%S',
            ))
            w_logger.addHandler(handler)
    else:
        w_logger = None

    def worker_log(msg):
        if w_logger is None:
            return
        try:
            w_logger.debug(msg)
        except Exception:
            pass

    worker_log("Voice worker process started.")
    
    cancelled_set = set()
    cancelled_before = 0.0

    def drain_cancellations():
        nonlocal cancelled_before
        while True:
            try:
                token = cancel_q.get_nowait()
            except Empty:
                break
            if isinstance(token, tuple) and len(token) == 2 and token[0] == '__ALL__':
                cancelled_before = max(cancelled_before, token[1])
            elif token == '__ALL__':
                cancelled_before = max(cancelled_before, time.time())
            elif token == '__CLEAR__':
                cancelled_set.clear()
                cancelled_before = 0.0
            else:
                cancelled_set.add(token)
    last_speech_end_ts = 0.0 # [FIX] Timestamp of last speech completion

    # [FIX] 线程级 COM 初始化
    # 避免每次消息都 Initialize/Uninitialize 导致 COM Apartment 崩塌和 Access Violation
    com_initialized = False
    if pythoncom:
        try:
            pythoncom.CoInitialize()
            com_initialized = True
        except Exception as e:
            worker_log(f"CoInitialize error: {e}")

    speaker = None
    last_sp_rate = None
    last_sp_vol = None
    audio_output_bound = False

    while not stop_event.is_set():
        try:
            drain_cancellations()

            # 2. 获取消息 (阻塞)
            try:
                try:
                    from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                    _vq_wait = _pmb_sec(1.0, 5.0, 15.0)
                except Exception:
                    _vq_wait = 1.0
                item = q.get(timeout=_vq_wait)
            except Empty:
                continue

            # 支持多种格式 (Dict 优先)
            if isinstance(item, dict):
                priority = item.get('priority', 2)
                message = item.get('message', '')
                key = item.get('key')
                msg_t = item.get('timestamp', 0)
            elif isinstance(item, (list, tuple)):
                if len(item) == 3:
                    priority, message, key = item
                else:
                    priority, message = item
                    key = None
                msg_t = time.time() # 降级：假定为刚产生
            else:
                continue

            if message == "STOP_COMMAND": break
            
            msg_s = str(message or "")
            is_protected = (str(key or "").strip() == "MARKET_VOLUME") or ("全市成交额" in msg_s) or ("全市收盘总成交额" in msg_s)

            # 3. 检查是否已被取消
            # ⚡ [FIX] 处理 __ALL__ 全局取消标记 (大盘整点播报豁免 __ALL__ 误杀)
            if (not is_protected) and msg_t <= cancelled_before:
                worker_log(f"Global cancel (__ALL__): skipping {key}")
                _voice_receipt(feedback_queue, item, 'CANCELLED', key, reason='global_cancel')
                # 只跳过关闭前入队的消息，下一轮无需等待队列空闲。
                continue
            if key and key in cancelled_set:
                worker_log(f"Skipping cancelled item: {key}")
                cancelled_set.discard(key)
                _voice_receipt(feedback_queue, item, 'CANCELLED', key, reason='key_cancel')
                continue

            # ⭐ JIT (Just-In-Time) Check: Drain again in case cancellation arrived while waiting
            drain_cancellations()
            # ⚡ [FIX] 再次检查 __ALL__
            if (not is_protected) and msg_t <= cancelled_before:
                worker_log(f"JIT Global cancel: skipping {key}")
                _voice_receipt(feedback_queue, item, 'CANCELLED', key, reason='jit_global_cancel')
                continue
            if key and key in cancelled_set:
                worker_log(f"JIT Skip: {key}")
                cancelled_set.discard(key)
                _voice_receipt(feedback_queue, item, 'CANCELLED', key, reason='jit_key_cancel')
                continue

            # 3.5 新鲜度 TTL 保护：积压过久的语音不再滞后播报，防止语音与盘面脱节
            now_ts = time.time()
            if msg_t > 0:
                max_age = 45.0 if priority <= 1 else 20.0
                deadline = item.get('deadline') if isinstance(item, dict) else None
                if (now_ts - msg_t) > max_age or (deadline is not None and now_ts > deadline):
                    worker_log(f"Stale voice skipped ({now_ts - msg_t:.1f}s): {key}")
                    _voice_receipt(feedback_queue, item, 'TIMEOUT', key, reason='queue_deadline')
                    continue

            safe_msg = normalize_speech_text(message)
            
            # [FIX] 如果 Key 为 None，尝试从消息中检测代码 (6位数字)
            if not key and message:
                code_match = re.search(r'(\d{6})', str(message))
                if code_match:
                    key = code_match.group(1)
                    
            worker_log(f"Handling: {safe_msg[:40]}... (Key: {key})")

            # 标记当前播报品种与保护状态
            if current_state is not None:
                current_state['key'] = str(key) if key else ""
                current_state['protected'] = bool(is_protected)

            # ⭐ Final JIT Check before Engine Start
            drain_cancellations()
            if (not is_protected) and msg_t <= cancelled_before:
                if current_state:
                    current_state['key'] = ""
                    current_state['protected'] = False
                _voice_receipt(feedback_queue, item, 'CANCELLED', key, reason='final_global_cancel')
                continue
            if key and key in cancelled_set:
                worker_log(f"Final JIT Skip: {key}")
                if current_state:
                    current_state['key'] = ""
                    current_state['protected'] = False
                cancelled_set.discard(key)
                _voice_receipt(feedback_queue, item, 'CANCELLED', key, reason='final_key_cancel')
                continue

            # ⭐ 联动核心 2：存在性核验 (若窗口同步明确晚于入队且该股已不在活跃窗口，跳过过期播报)
            if current_state and key and not (isinstance(item, dict) and item.get('receipt')):
                try:
                    active_str = current_state.get('active_codes', '')
                    last_sync_t = float(current_state.get('last_sync_time', 0.0) or 0.0)
                    if active_str and last_sync_t > (msg_t + 1.5):
                        if active_str == "NONE":
                            worker_log(f"Skipped closed-round alert: {key}")
                            current_state['key'] = ""
                            continue
                        active_list = active_str.split(',')
                        if str(key) not in active_list:
                            worker_log(f"Skipped closed-window alert: {key}")
                            current_state['key'] = ""
                            continue
                except Exception as e:
                    worker_log(f"Skip Check Error: {e}")

            status, started, reason = 'CANCELLED', False, None
            try:
                # 确保进入播放阶段时先清空中断标记，以免影响后续播放
                if interrupt_event.is_set():
                    interrupt_event.clear()

                # [NEW] 从 current_state 或其他途径感知 voice_enabled
                # 只有在明确需要播报时才初始化引擎
                is_voice_on = True # 默认开启，由 send_alert 过滤输入
                if current_state and not current_state.get('voice_active', True):
                    is_voice_on = False
                    worker_log("Voice disabled in state, skipping pyttsx3 init")

                global _cached_valid_audio_output_idx
                if is_voice_on:
                    status = 'FAILED'
                    try:
                        if not com_initialized:
                            reason = 'com_unavailable'
                            continue
                        import win32com.client
                        # 线程内持久化复用 SAPI.SpVoice COM 实例，消除每条语音重建/释放 COM 的开销
                        if speaker is None:
                            speaker = win32com.client.Dispatch("SAPI.SpVoice")
                            last_sp_rate = None
                            last_sp_vol = None
                            audio_output_bound = False

                        v_rate = getattr(cct, 'voice_rate', 220)
                        sp_rate = max(-10, min(10, (v_rate - 200) // 20))
                        if sp_rate != last_sp_rate:
                            speaker.Rate = sp_rate
                            last_sp_rate = sp_rate

                        v_vol = getattr(cct, 'voice_volume', 1.2)
                        sp_vol = max(0, min(100, int(v_vol * 100)))
                        if sp_vol != last_sp_vol:
                            speaker.Volume = sp_vol
                            last_sp_vol = sp_vol

                        # 优先绑定已知有效的音频输出设备
                        if not audio_output_bound and _cached_valid_audio_output_idx is not None:
                            try:
                                outputs = speaker.GetAudioOutputs()
                                if _cached_valid_audio_output_idx < outputs.Count:
                                    speaker.AudioOutput = outputs.Item(_cached_valid_audio_output_idx)
                                audio_output_bound = True
                            except Exception:
                                pass

                        if not stop_event.is_set():
                            _voice_receipt(feedback_queue, item, 'START', key)
                            started = True
                            speak_timeout = (
                                max(18.0, min(30.0, len(safe_msg) * 0.45 + 5.0))
                                if is_protected
                                else max(8.0, min(18.0, len(safe_msg) * 0.35 + 3.0))
                            )
                            try:
                                status = _speak_sapi(
                                    speaker, safe_msg, stop_event, interrupt_event,
                                    max_timeout=speak_timeout, protect_from_interrupt=is_protected
                                )
                            except Exception as ex_dev:
                                reason = str(ex_dev)
                                worker_log(f"SpVoice default audio output failed ({ex_dev}), auto-scanning outputs...")
                                try:
                                    speaker = win32com.client.Dispatch("SAPI.SpVoice")
                                    speaker.Rate = sp_rate
                                    speaker.Volume = sp_vol
                                    outputs = speaker.GetAudioOutputs()
                                    for idx in range(outputs.Count):
                                        if idx == _cached_valid_audio_output_idx:
                                            continue
                                        try:
                                            speaker.AudioOutput = outputs.Item(idx)
                                            status = _speak_sapi(
                                                speaker, safe_msg, stop_event, interrupt_event,
                                                max_timeout=speak_timeout, protect_from_interrupt=is_protected
                                            )
                                            _cached_valid_audio_output_idx = idx
                                            audio_output_bound = True
                                            worker_log(f"SpVoice switched to valid AudioOutput [{idx}]: {outputs.Item(idx).GetDescription()}")
                                            break
                                        except Exception as ex_try:
                                            reason = str(ex_try)
                                            worker_log(f"SpVoice AudioOutput [{idx}] failed: {ex_try}")
                                except Exception:
                                    speaker = None

                        last_speech_end_ts = time.time()

                        if status == 'SUCCESS':
                            worker_log("SpVoice Utterance finished successfully.")
                    except Exception as ex:
                        reason = str(ex)
                        worker_log(f"SpVoice cycle error: {ex}")
                        speaker = None
            except Exception as e:
                status = 'FAILED'
                reason = str(e)
                worker_log(f"Engine Cycle Error: {e}")
                logger.exception("Voice playback failed for %s", key)
            finally:
                if status == 'TIMEOUT':
                    reason = 'sapi_wait_timeout'
                _voice_receipt(feedback_queue, item, status, key, started, reason if status != 'SUCCESS' else None)
                if current_state:
                    try:
                        current_state['key'] = ""
                        current_state['protected'] = False
                    except: pass

        except Exception as e:
            worker_log(f"Fatal Worker Loop Error: {e}")
            logger.exception("Voice worker loop failed")
            speaker = None
            time.sleep(1)

    speaker = None
    if com_initialized and pythoncom:
        try: pythoncom.CoUninitialize()
        except: pass

    worker_log("Voice worker process exited.")
    if debug_enabled and w_logger is not None:
        for handler in list(w_logger.handlers):
            if getattr(handler, "_voice_worker_debug_handler", False):
                w_logger.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass

class AlertManager:
    _instance = None
    _lock = threading.Lock()
    _initialized = False

    @classmethod
    def set_worker_debug_enabled(cls, enabled):
        """Set voice worker file logging from the owning TK application's debug mode."""
        global _VOICE_WORKER_DEBUG_ENABLED
        _VOICE_WORKER_DEBUG_ENABLED = bool(enabled)
        if cls._instance is not None:
            cls._instance._worker_debug_enabled = _VOICE_WORKER_DEBUG_ENABLED

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(AlertManager, cls).__new__(cls)
            return cls._instance

    def __init__(self, voice_enabled=True):
        if self._initialized: return
        self._initialized = True
        self._worker_debug_enabled = _VOICE_WORKER_DEBUG_ENABLED
        
        self.enabled: bool = True
        self.voice_enabled: bool = voice_enabled
        
        # 通信原语 (Resolved mp.Queue GIL Crash)
        self.voice_queue: Queue = Queue() 
        self.cancel_queue: Queue = Queue() # [NEW] 用于取消排队中的
        self.feedback_queue: Queue = Queue() # [NEW] 用于反馈开始/结束事件
        self.stop_event: threading.Event = threading.Event()
        self.interrupt_event: threading.Event = threading.Event()
        
        # [NEW] 聚合报警缓冲区 (Industrial Standard Consolidation)
        self._batch_lock = threading.Lock()
        self._batch_data = {} # {key: [(priority, message, time)]}
        self._batch_timer = None
        self._batch_interval = 0.2 # 200ms 窗口，足够捕获同一扫描周期的所有引擎信号
        
        # Callbacks
        self.on_speak_start = None
        self.on_speak_end = None
        
        # [NEW] 共享状态 (Threading 下直接共享 dict)
        self.current_state = {'key': '', 'active_codes': '', 'last_sync_time': 0.0}
        
        self.process: Optional[threading.Thread] = None 
        self._worker_start_lock = threading.Lock()
        self.cooldowns: Dict[str, float] = {}
        self.message_cooldowns: Dict[str, float] = {}
        self.global_last_alert: float = 0
        self._voice_overflow_log_lock = threading.Lock()
        self._voice_overflow_log_time = float('-inf')
        self._voice_overflow_log_count = 0
        
        # [NEW] 会话中已报警代码列表 (Session-based highlights)
        self.session_alerted_codes = set()
        self._session_lock = threading.Lock()
        
        self.start()
        self._start_feedback_listener()

    def start(self):
        """启动或重启语音线程 (Resolved mp.Queue GIL Crash)"""
        with self._worker_start_lock:
            self._start_worker_locked()

    def _start_worker_locked(self):
        if self.process is None or not self.process.is_alive():
            self.stop_event.clear()
            self.interrupt_event.clear()
            
            self.process = threading.Thread(
                target=_voice_worker, 
                args=(self.voice_queue, self.stop_event, self.interrupt_event, self.cancel_queue,
                      self.current_state, self.feedback_queue, self._worker_debug_enabled),
                daemon=True,
                name="AlertVoiceWorkerThread"
            )
            logger.debug("Alert voice worker (Enhanced Linkage) started as THREAD.")
            self.process.start()

    def _start_feedback_listener(self):
        """启动反馈监听线程"""
        t = threading.Thread(target=self._feedback_loop, daemon=True, name="FeedbackListener")
        self._feedback_thread = t
        t.start()

    def _feedback_loop(self):
        """监听 worker 状态反馈"""
        logger.debug("Feedback loop started.")
        while not self.stop_event.is_set():
            try:
                try:
                    from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                    _fb_wait = _pmb_sec(1.0, 5.0, 15.0)
                except Exception:
                    _fb_wait = 1.0
                msg = self.feedback_queue.get(timeout=_fb_wait)
                if msg is None:
                    break
                etype, key, *meta = msg
                if meta and meta[0]:
                    meta[0](etype, meta[1], meta[3], meta[4])
                if etype == 'START':
                    if self.on_speak_start:
                        try: self.on_speak_start(key)
                        except Exception as e: logger.error(f"Callback Start Error: {e}")
                elif etype == 'END' or (meta and meta[2]):
                    if self.on_speak_end:
                        try: self.on_speak_end(key)
                        except Exception as e: logger.error(f"Callback End Error: {e}")
            except Empty:
                continue
            except Exception as e:
                logger.error(f"Feedback loop error: {e}")

    def sync_active_codes(self, codes_list):
        """同步 UI 端的活跃窗口代码列表"""
        if not hasattr(self, 'current_state'): return
        try:
            if not codes_list:
                codes_str = "NONE"
            else:
                codes_str = ",".join(map(str, codes_list))
            self.current_state['active_codes'] = codes_str
            self.current_state['last_sync_time'] = time.time()
            
            # ⚡ [NEW] 同时也自动汇入会话追踪列表 (Session-based highlights)
            if codes_list:
                with self._session_lock:
                    added_any = False
                    for c in codes_list:
                        sc = str(c)
                        if len(sc) == 6 and sc not in self.session_alerted_codes:
                            self.session_alerted_codes.add(sc)
                            added_any = True
                    if added_any:
                        logger.debug(f"AlertManager: Synced {len(codes_list)} codes from UI Alarm Pool.")
        except:
            pass

    def get_alerted_codes(self) -> List[str]:
        """获取本会话中已报警的所有代码"""
        if not hasattr(self, 'session_alerted_codes'): return []
        with self._session_lock:
            return list(self.session_alerted_codes)

    def is_alerted(self, code: str) -> bool:
        """检查特定代码是否在本会话中报警过"""
        if not hasattr(self, 'session_alerted_codes'): return False
        with self._session_lock:
            return str(code) in self.session_alerted_codes

    def clear_alert_history(self):
        """完全清空会话级别的新增报警记录"""
        with self._session_lock:
            if hasattr(self, 'session_alerted_codes'):
                self.session_alerted_codes.clear()
            if hasattr(self, 'cooldowns'):
                self.cooldowns.clear() # [FIX] 同时也清空冷却记录，允许复位后立即重报
            if hasattr(self, 'message_cooldowns'):
                self.message_cooldowns.clear()
            logger.debug("✅ AlertManager: 全局报警历史及冷却记录已清空")

    def speak(self, message: str, priority: int = 0, interrupt: bool = False, *,
              key=None, deadline=None, receipt=None):
        """
        [NEW] 便捷播报接口，支持插播与中断 (已关闭打断，自动完整播放)
        :param message: 播报文本
        :param priority: 优先级 (0=最高, 2=普通)
        :param interrupt: 忽略，不再支持打断
        """
        if not message:
            return
            
        if receipt is not None:
            if self.enabled and self.voice_enabled:
                self._track_session_code(message, key)
                self._do_send_alert(message, priority, key, deadline=deadline, receipt=receipt)
            else:
                try:
                    receipt('CANCELLED', time.time(), deadline, 'voice_disabled')
                except Exception:
                    pass
        else:
            self.send_alert(message, priority=priority)

    def stop_current_speech(self, key=None):
        """非破坏式中断"""
        if not self.process or not self.process.is_alive():
            return
        if key:
            self.cancel_queue.put(str(key))
        else:
            # Closing a round must discard its not-yet-flushed announcements.
            # Their fingerprints were recorded before playback; retaining them
            # would mute the next round even though the cancelled speech never ran.
            with self._batch_lock:
                self._batch_data.clear()
                timer, self._batch_timer = self._batch_timer, None
                self.message_cooldowns.clear()
            if timer is not None:
                timer.cancel()
            self.cancel_queue.put(("__ALL__", time.time()))
            if not (getattr(self, 'current_state', None) and self.current_state.get('protected')):
                self.interrupt_event.set() # 立即触发引擎中断 (大盘整点播报播完前不中断)

    def resume_voice(self):
        """恢复语音播报"""
        self.voice_enabled = True
        self.interrupt_event.clear() # 清除中断状态
        try:
            while not self.voice_queue.empty():
                try: self.voice_queue.get_nowait()
                except: break
            self.cancel_queue.put("__CLEAR__")
            logger.debug("AlertManager: Voice resumed and queue flushed.")
        except:
            pass

    def set_simulation_mode(self, mode: bool):
        """设置模拟/回测模式，自动开启/关闭警报及清空语音队列"""
        self.enabled = not mode
        if mode:
            self.stop_current_speech()
            try:
                while not self.voice_queue.empty():
                    try: self.voice_queue.get_nowait()
                    except: break
                self.cancel_queue.put("__CLEAR__")
            except:
                pass
            logger.debug("⚠️ AlertManager: 已进入模拟/回测模式，警报静默且已清理语音队列")
        else:
            logger.debug("📡 AlertManager: 已返回实盘模式")

    def stop(self):
        """系统完全退出"""
        self.enabled = False
        self.on_speak_start = None
        self.on_speak_end = None
        self.stop_event.set()
        self.interrupt_event.set()
        with self._batch_lock:
            timer, self._batch_timer = self._batch_timer, None
            self._batch_data.clear()
        if timer is not None:
            timer.cancel()
        self.voice_queue.put_nowait({'message': 'STOP_COMMAND'})
        try:
            self.feedback_queue.put_nowait(None)
        except Exception:
            pass
        deadline = time.monotonic() + 2.0
        workers = (self.process, getattr(self, '_feedback_thread', None), timer)
        pending = []
        for worker in workers:
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
                if worker.is_alive():
                    pending.append(worker.name)
        if pending:
            logger.warning('Alert shutdown incomplete; active workers: %s', pending)
        else:
            logger.debug('Alert system stopped.')

    def _flush_batch_alerts(self):
        """[CORE] 聚合报警刷新逻辑：将同一周期的多条报警合并为一条"""
        with self._batch_lock:
            if self.stop_event.is_set():
                return
            data_to_flush = self._batch_data
            self._batch_data = {}
            self._batch_timer = None
            
        if not data_to_flush: return

        for key, alerts in data_to_flush.items():
            try:
                # 1. 确定最高优先级
                min_priority = min(a[0] for a in alerts)
                
                # 2. 消息去重并智能合并
                unique_messages = []
                seen_snippets = set()
                
                # 寻找共通前缀 (通常到股票名称和代码为止)
                # 📢 [Alert] 注意卖出，北京科锐 002350 ，...
                header = ""
                for p, m, t in alerts:
                    parts = str(m).split("，")
                    if len(parts) >= 2 and not header:
                        # 尝试提取 "注意XX，名称 代码" 作为 Header
                        header = "，".join(parts[:2])
                
                body_parts = []
                for p, m, t in alerts:
                    m_str = str(m)
                    # 移除已有的 header 部分，提取差异化理由
                    if header and m_str.startswith(header):
                        diff = m_str[len(header):].lstrip("，").strip()
                    else:
                        diff = m_str
                    
                    if diff and diff not in seen_snippets:
                        body_parts.append(diff)
                        seen_snippets.add(diff)
                
                # 3. 组装最终消息
                if header:
                    merged_msg = f"{header}：{' | '.join(body_parts)}"
                else:
                    merged_msg = " | ".join(body_parts)
                
                # 4. 执行发送
                self._do_send_alert(merged_msg, min_priority, key, cooldown=0) # 已在入队前检查过 key cooldown
            except Exception as e:
                logger.error(f"Flush Alert Error for {key}: {e}")

    def _get_message_fingerprint(self, message: str) -> str:
        """提取消息内容的指纹，用于防抖比对 (消除价格、涨幅、时间等动态数字干扰)"""
        if not message:
            return ""
        # 替换所有的价格、涨幅等浮点数和百分比 (如 13.23%, 5.8%, +3.5%, 负2点5)
        text = re.sub(r'\d+(\.\d+)?%', '*', message)
        text = re.sub(r'[-+]?\d+(\.\d+)?', '*', text)
        text = text.replace('百分之', '').replace('点', '').replace('正', '').replace('负', '')
        text = re.sub(r'\s+', '', text)
        return text

    def send_alert(self, message: str, priority: int = 2, key: Optional[str] = None, cooldown: int = 0,
                   *, bypass_fingerprint_debounce: bool = False):
        """发送报警 (支持合并)"""
        if self.stop_event.is_set():
            return
        # ⚡ [NEW] 即使在全局报警禁用的情况下，也进行会话追踪 (用于同步赛马面板等可视化组件)
        self._track_session_code(message, key)

        if not self.enabled or not self.voice_enabled:
            return
        
        now = time.time()
        
        # 1. 30分钟相同信息防抖过滤
        # 🛡️【关键白名单豁免】：大盘全市成交额定时播报（属于全系统权威周期性播报，每 30 分钟一次），绝对不被 30 分钟文本结构指纹防抖误拦截！
        is_market_vol_alert = bool(("全市成交额" in message) or ("全市收盘总成交额" in message) or (priority == 0))
        if not is_market_vol_alert and not bypass_fingerprint_debounce:
            fingerprint = self._get_message_fingerprint(message)
            if fingerprint:
                last_time = self.message_cooldowns.get(fingerprint, 0)
                if now - last_time < 1800:  # 30分钟防抖
                    logger.debug(f"🔇 [Debounced] Ignored duplicate alert within 30m: {message} (Fingerprint: {fingerprint})")
                    return
                if len(self.message_cooldowns) > 500:
                    expired_fps = [fp for fp, ts in self.message_cooldowns.items() if now - ts >= 1800]
                    for fp in expired_fps:
                        self.message_cooldowns.pop(fp, None)
                self.message_cooldowns[fingerprint] = now
            
        # 2. 冷却检查
        if key and cooldown > 0:
            if now - self.cooldowns.get(key, 0) < cooldown:
                return
            self.cooldowns[key] = now
        
        # 3. 如果提供了 Key (股票代码)，进入聚合缓冲
        if key and len(str(key)) == 6:
            with self._batch_lock:
                if self.stop_event.is_set() or not self.voice_enabled:
                    return
                if key not in self._batch_data:
                    self._batch_data[key] = []
                self._batch_data[key].append((priority, message, now))
                
                if self._batch_timer is None:
                    self._batch_timer = threading.Timer(self._batch_interval, self._flush_batch_alerts)
                    self._batch_timer.daemon = True
                    self._batch_timer.start()
            return
        
        # 4. 全局/无 Key 消息：直接即时发送
        self._do_send_alert(message, priority, key, cooldown)

    def _track_session_code(self, message: str, key: Optional[str] = None):
        """
        [INTERNAL] 提取个股代码并记录到当前会话的已报警集合中
        这是竞价赛马面板同步个股信号的核心依据
        """
        actual_code = None
        # 1. 尝试从 key 提取 (处理 sz000001 等复杂格式)
        if key:
            code_match = re.search(r'(\d{6})', str(key))
            if code_match:
                actual_code = code_match.group(1)
        
        # 2. 如果 key 无效，尝试从 message 提取
        if not actual_code and message:
            code_match = re.search(r'(\d{6})', str(message))
            if code_match:
                actual_code = code_match.group(1)
                
        if actual_code:
            with self._session_lock:
                if actual_code not in self.session_alerted_codes:
                    self.session_alerted_codes.add(str(actual_code))
                    logger.debug(f"✅ [SessionTrack] Added {actual_code} to alerted codes")

    def _log_voice_overflow(self, action, key):
        now = time.monotonic()
        with self._voice_overflow_log_lock:
            self._voice_overflow_log_count += 1
            if now - self._voice_overflow_log_time < 30.0:
                return
            suppressed = self._voice_overflow_log_count - 1
            self._voice_overflow_log_count = 0
            self._voice_overflow_log_time = now
        logger.warning("Voice queue full; %s: %s; suppressed=%d in previous interval",
                       action, key, suppressed)

    def _do_send_alert(self, message: str, priority: int = 2, key: Optional[str] = None, cooldown: int = 0,
                       *, deadline=None, receipt=None):
        """实际的消息分发与记录逻辑"""
        now = time.time()
        if self.stop_event.is_set():
            if receipt is not None:
                try:
                    receipt('CANCELLED', now, deadline, 'manager_stopped')
                except Exception:
                    pass
            return
        if receipt is not None and deadline is not None and now > deadline:
            receipt('TIMEOUT', now, deadline, 'enqueue_deadline')
            return
        
        # 2. 日志记录
        is_high = (priority <= 1)
        log_allowed = True
        if not is_high:
            if now - self.global_last_alert < 0.1:
                log_allowed = False
        
        if log_allowed or is_high:
            self.global_last_alert = now
            prefix = "🔴" if priority == 0 else "📢" if priority == 1 else "ℹ️"
            # # [FIX] 完美跟随全局配置的 loglevel，忽略低于设定级别的警告输出
            # config_level_name = str(getattr(cct, 'loglevel', 'INFO')).upper()
            # config_level_num = getattr(LoggerFactory, config_level_name, LoggerFactory.INFO)
            # if logger.level != config_level_num:
            #     logger.setLevel(config_level_num)
            
            # if logging.WARNING >= config_level_num:
            #     logger.warning(f"{prefix} [Alert] {message}")
            # logger.warning(f"{prefix} [Alert] {message}")
        # 3. 语音队列分放
        if self.voice_enabled and (self.process is None or not self.process.is_alive()):
            logger.warning("Voice worker stopped unexpectedly; restarting before enqueue: %s", key)
            try:
                self.start()
            except Exception:
                logger.exception("Voice worker restart failed for %s", key)
                if receipt is not None:
                    receipt('FAILED', now, deadline, 'worker_restart')
                return
        if self.voice_enabled and self.process and self.process.is_alive():
            try:
                max_q = getattr(self, '_max_voice_queue_size', 12)
                q_size = self.voice_queue.qsize()
                if q_size >= max_q:
                    # 丢弃较旧的同级/低优先级待播报项，给新报警留出位置。
                    # 旧项优先级更高时保留旧项，避免普通信号挤掉风险报警。
                    try:
                        dropped = self.voice_queue.get_nowait()
                    except Empty:
                        dropped = None

                    dropped_priority = dropped.get('priority', 2) if isinstance(dropped, dict) else 2
                    if dropped is not None and dropped_priority < priority:
                        self.voice_queue.put_nowait(dropped)
                        self._log_voice_overflow("kept higher-priority alert; skipped new alert", key)
                        if receipt is not None:
                            try:
                                receipt('CANCELLED', now, deadline, 'queue_full_lower_priority')
                            except Exception:
                                pass
                        return
                    if isinstance(dropped, dict) and callable(dropped.get('receipt')):
                        try:
                            dropped['receipt']('CANCELLED', now, dropped.get('deadline'), 'queue_evicted')
                        except Exception:
                            pass
                    self._log_voice_overflow(f"replaced queued alert (priority={dropped_priority})", key)

                item = {
                    'priority': priority,
                    'message': message,
                    'key': key,
                    'timestamp': now
                }
                if receipt is not None:
                    item.update(receipt=receipt, deadline=deadline)
                    receipt('QUEUED', now, deadline, None)
                msg_s = str(message or "")
                is_protected = (str(key or "").strip() == "MARKET_VOLUME") or ("全市成交额" in msg_s) or ("全市收盘总成交额" in msg_s)
                if is_protected:
                    # 大盘整点播报优先置顶到待播报队首，避免被积压信号延后
                    pending = []
                    while True:
                        try:
                            pending.append(self.voice_queue.get_nowait())
                        except Empty:
                            break
                    self.voice_queue.put(item, block=False)
                    for old_item in pending:
                        try:
                            self.voice_queue.put_nowait(old_item)
                        except Exception:
                            break
                else:
                    self.voice_queue.put(item, block=False)
            except Exception:
                if receipt is not None:
                    receipt('FAILED', now, deadline, 'enqueue_error')
                logger.exception("Voice enqueue failed for %s", key)
        elif receipt is not None:
            try:
                receipt('CANCELLED', now, deadline, 'worker_unavailable')
            except Exception:
                pass

# 单例助手
def get_alert_manager():
    return AlertManager()

if __name__ == "__main__":
    mgr = get_alert_manager()
    print("Test: Critical Signal")
    mgr.send_alert("紧急买入！紧急买入12345678901234567890", priority=1, key="000001")
    time.sleep(1)
    print("Testing Surgical Stop...")
    mgr.stop_current_speech(key="000001")
    time.sleep(5)
    mgr.stop()

"""Isolated real Qt + loopback IPC + hot-pool checkpoint acceptance workload."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pickle
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time


def main(argv=None):
    import faulthandler
    faulthandler.dump_traceback_later(30, repeat=True)
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    if root not in sys.path:
        sys.path.insert(0, root)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--resources", required=True)
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--stocks", type=int, default=5500)
    args = parser.parse_args(argv)
    import sys_utils
    output = sys_utils.safe_resolve_path(args.output)
    source = sys_utils.safe_resolve_path(args.snapshot)
    if not source.exists():
        raise FileNotFoundError(str(source))
    resources = sys_utils.safe_resolve_path(args.resources)
    if not resources.exists():
        raise FileNotFoundError(str(resources))
    output.mkdir(parents=True, exist_ok=False)
    # Relative legacy database paths must resolve inside this isolated workspace.
    os.chdir(output)
    os.environ.update(INSTOCK_APP_ROOT=str(output), ATS_TEST_MODE="1", ATS_SYNTHETIC_QT_WORKLOAD="1",
                      QT_QPA_PLATFORM="offscreen", TEMP=str(output), TMP=str(output), PYTHONUTF8="1")
    tempfile.tempdir = str(output)
    if (resources / "config").exists():
        shutil.copytree(resources / "config", output / "config")
    elif (Path(sys_utils.get_base_path()) / "config").exists():
        shutil.copytree(Path(sys_utils.get_base_path()) / "config", output / "config")

    # 动态自适应探测并部署 stock_codes.conf, global.ini, MonitorTK.ico
    sc_src = None
    for cand in (resources / "stock_codes.conf", resources / "JSONData/stock_codes.conf",
                 Path(sys_utils.get_base_path()) / "stock_codes.conf",
                 Path(sys_utils.get_base_path()) / "JSONData/stock_codes.conf"):
        if cand.exists():
            sc_src = cand
            break
    if sc_src:
        (output / "JSONData").mkdir(parents=True, exist_ok=True)
        shutil.copy2(sc_src, output / "JSONData/stock_codes.conf")
        shutil.copy2(sc_src, output / "stock_codes.conf")

    ini_src = None
    for cand in (resources / "JohnsonUtil/global.ini", resources / "global.ini",
                 Path(sys_utils.get_base_path()) / "JohnsonUtil/global.ini",
                 Path(sys_utils.get_base_path()) / "global.ini"):
        if cand.exists():
            ini_src = cand
            break
    if ini_src:
        (output / "JohnsonUtil").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ini_src, output / "JohnsonUtil/global.ini")
        shutil.copy2(ini_src, output / "global.ini")

    ico_src = resources / "MonitorTK.ico"
    if not ico_src.exists():
        ico_src = Path(sys_utils.get_base_path()) / "MonitorTK.ico"
    if ico_src.exists():
        shutil.copy2(ico_src, output / "MonitorTK.ico")
    # Confine all legacy RAMDisk resolvers to the isolated directory.
    from configobj import ConfigObj
    config = ConfigObj(str(output / "JohnsonUtil/global.ini"), encoding="utf-8", list_values=False)
    config.setdefault("paths", {})
    for key in ("win10_ramdisk_triton", "win10_ramdisk_root", "mac_ramdisk_root"):
        config["paths"][key] = str(output)
    config.filename = str(output / "global.ini")
    config.write()
    (output / "datacsv").mkdir()
    names = {f"{600000+i:06d}": "synthetic-"+str(i) for i in range(args.stocks)}
    (output / "datacsv/stock_name_cache.json").write_text(json.dumps(names), encoding="utf-8")
    sqlite3.connect(str(output / "trading_signals.db")).close()
    import psutil
    listeners=[]
    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex
    def local_connect(stream, address, extended=False):
        allowed={bridge.server_socket.getsockname()[1] for bridge in listeners if getattr(bridge,"server_socket",None)}
        if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "localhost") or address[1] not in allowed:
            raise PermissionError("offline validation only connects to its own loopback listener")
        return (original_connect_ex if extended else original_connect)(stream, address)
    socket.socket.connect = lambda stream, address: local_connect(stream,address)
    socket.socket.connect_ex = lambda stream, address: local_connect(stream,address,True)
    output_key = os.path.normcase(str(output))
    source_key = os.path.normcase(str(source))
    blocked = []
    import sys_utils
    from JohnsonUtil import commonTips as cct
    ram_path = cct.get_ramdisk_dir()
    ram_root = os.path.normcase(os.path.abspath(ram_path)) if ram_path else ""
    app_root_dir = os.path.normcase(os.path.abspath(sys_utils.get_app_root()))
    base_res_dir = os.path.normcase(os.path.abspath(sys_utils.get_base_path()))
    # 动态生产数据目录黑名单 (严禁离线测试读取真实生产日志与行情缓存)
    prod_data_dirs = [
        os.path.normcase(os.path.join(app_root_dir, name))
        for name in ("logs", "tdx", "h5", "datacsv")
    ]

    def guard(event, values):
        if event not in ("open", "sqlite3.connect") or not isinstance(values[0], (str,bytes,os.PathLike)):
            return
        path = os.path.normcase(os.path.abspath(os.fsdecode(values[0])))
        if os.path.normcase(os.fsdecode(values[0])) == os.path.normcase(os.devnull) or path == os.path.normcase(os.path.abspath(os.devnull)) or values[0] == ":memory:":
            return
        try:
            inside = os.path.commonpath([output_key,path]) == output_key
        except ValueError:
            inside = False
        writing = event == "sqlite3.connect"
        if event == "open":
            writing = bool(values[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND))
        if writing and not inside:
            blocked.append("write_outside_root")
            raise PermissionError("offline writes must remain inside output")
        # 已经在独立隔离沙箱内部的所有读写，完全安全放行
        if inside:
            return
        # 只读放行：指定快照输入、包内只读运行库 (_MEIPASS / base_path) 与可执行文件本体
        if path == source_key or path == os.path.normcase(os.path.abspath(sys.executable)):
            return
        try:
            if base_res_dir and os.path.commonpath([base_res_dir, path]) == base_res_dir:
                return
        except ValueError:
            pass
        # 阻断：外部 RAMDisk 缓存 或 真实生产动态数据目录
        try:
            is_ram_hit = bool(ram_root) and os.path.commonpath([ram_root, path]) == ram_root
        except ValueError:
            is_ram_hit = False
        is_prod_cache = any(path.startswith(pdir + os.sep) or path == pdir for pdir in prod_data_dirs)
        if is_ram_hit or is_prod_cache:
            blocked.append("production_cache_read")
            raise PermissionError("production dynamic cache is excluded from offline validation")
    sys.addaudithook(guard)

    import sys_utils
    sys_utils.resolve_stock_name=lambda code,*a,**kw:names.get(str(code),str(code))
    from JohnsonUtil import LoggerFactory
    LoggerFactory.ramdisk_rootList = [str(output)]
    from JohnsonUtil import commonTips as cct
    cct.ramdisk_rootList = [str(output)]
    cct.RamBaseDir = str(output)
    from PyQt6.QtCore import QTimer, QSettings
    from PyQt6.QtWidgets import QApplication
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat,QSettings.Scope.UserScope,str(output / "qsettings"))
    from ats.ipc_bridge import IPCBridge
    import ats.tdx_realtime_fetcher as tdx
    from ats.capital_dragon_engine import CapitalDragonEngine
    from JSONData import tdx_hdf5_api
    import data_utils
    import system_linkage_context
    system_linkage_context.SystemLinkageContextClient.start = lambda self: None
    acknowledgments = []
    def feedback(payload,*a,**kw):
        if isinstance(payload,dict) and payload.get("cmd")=="ATS_RECEIVED":
            acknowledgments.append(payload.get("source_version"))
        return True
    data_utils.send_code_via_pipe = feedback
    tdx.is_trading_time = lambda *a: (True,"synthetic_offline")
    for name,replacement in (("_init_best_server",None),("connect",False),("get_security_quotes_safe",[]),("get_batch_finance_shares",{})):
        setattr(tdx.TDXRealtimeFetcher,name,lambda *a,_result=replacement,**kw:_result)
    tdx.TDXGlobalCachePool._load_from_ramdisk = lambda *a,**kw:None
    CapitalDragonEngine._fetch_tdx_index_data = lambda *a,**kw:{}
    CapitalDragonEngine._compute_market_summary_bg = lambda *a,**kw:None
    tdx_hdf5_api.load_hdf_db = lambda *a,**kw:None
    original_listener = IPCBridge.start_realtime_listener
    def listen(self,port=0,**kw):
        listeners.append(self)
        return original_listener(self,port=0,**kw)
    IPCBridge.start_realtime_listener=listen
    from ats.ui.main_window import ATSMainWindow
    for name in ("_maintain_ipc_subscription","_send_linkage_heartbeat","_reconcile_linkage_favorites","_poll_favorites_loop"):
        setattr(ATSMainWindow,name,lambda *a,**kw:None)
    ATSMainWindow._request_full_sync_async = lambda self:False
    def discard_prices(self):
        self._pending_price_codes.clear()
    def discard_history(self):
        self._pending_history_codes.clear()
    ATSMainWindow._flush_batch_stock_prices = discard_prices
    ATSMainWindow._flush_batch_stock_history = discard_history
    from ats.ui import fusion_ladder_dialog as ui
    from ats.ui.hot_pool_enrichment import LegacyEnricher
    LegacyEnricher.enrich = lambda self,state,now:state
    ui.FusionLadderDialog._startup_init_scan = lambda self:None
    ui.FusionLadderDialog._check_and_auto_settle_closing = lambda self:None
    ui.FusionLadderDialog._is_trading_window = lambda self:True
    def init_days(self):
        self._production_days=[pool.current_trade_date]
        self._replay_days=[]
        self.cmb_day.addItem(pool.current_trade_date)
    ui.FusionLadderDialog._init_days=init_days
    from ats.fusion import hot_pool as hp
    from ats.fusion.hot_pool_history import record_strength
    from ats.snapshot_codec import client
    hp._is_running_pytest=lambda:True
    hp._pytest_state_root=str(output)
    raw=source.read_bytes()
    source_digest=hashlib.sha256(raw).hexdigest()
    pool=hp.HotPoolState.from_dict(json.loads(raw))
    del raw
    pool.notifications_enabled=False
    codes=list(pool.observation_history)[:args.stocks]
    codes.extend(code for code in names if code not in codes)
    codes=codes[:args.stocks]
    original_first={code:[row.get("first_ts") for row in rows] for code,rows in pool.observation_history.items()}
    log_dir=output/"logs/fusion_shadow"
    log_dir.mkdir(parents=True)
    if not hp.save_hot_pool_state(pool,str(log_dir)):
        raise RuntimeError("initial checkpoint failed")
    from scripts.ats_architecture_perf_probe import make_frame
    frame=make_frame(args.stocks)
    frame.index=codes
    app=QApplication([])
    window=ATSMainWindow()
    window.show()
    ladder=ui.FusionLadderDialog(window)
    ladder.tabs.setCurrentIndex(1)
    ladder.show()
    stop=threading.Event()
    sent,failures,jitter,lock_ms,private_samples=[],[],[],[],[]
    checkpoint_count=[0]
    def sender():
        while not stop.wait(.25):
            try:
                server=getattr(window.bridge,"server_socket",None)
                if server is None:
                    continue
                version=len(sent)+1
                batch=frame.copy()
                batch["percent"] += version % 10 * .01
                payload=pickle.dumps(("UPDATE_DF_DATA",dict(type="UPDATE_DF_ALL",data=batch,
                    sync_session="isolated-validation",ver=version,source_version=version)),protocol=5)
                with socket.socket() as stream:
                    stream.settimeout(5)
                    stream.connect(("127.0.0.1",server.getsockname()[1]))
                    stream.sendall(b"DATA"+struct.pack("!I",len(payload))+payload)
                sent.append(version)
            except Exception as exc:
                failures.append(type(exc).__name__+": "+str(exc))
                return
    def producer():
        strength=dict(stage="TREND_HOLD",score=80.,qualified=True,vwap_supported=True)
        last_save=0
        while not stop.wait(1):
            stamp=time.time()
            with pool._state_lock:
                pool.last_valid_ts=stamp
                for code in codes:
                    record_strength(pool.observation_history,code,pool.current_trade_date,stamp,10.,strength,"synthetic_validation")
            if stamp-last_save>=15:
                hp.save_hot_pool_state_async(pool,str(log_dir))
                checkpoint_count[0]+=1
                last_save=stamp
            if hasattr(pool,"_snapshot_metrics"):
                lock_ms.append(pool._snapshot_metrics.get("lock_ms",0))
    workers=[threading.Thread(target=sender,daemon=True),threading.Thread(target=producer,daemon=True)]
    for worker in workers:
        worker.start()
    previous=[time.monotonic()]
    started=time.monotonic()
    finalized=threading.Event()
    first_preserved=[False]
    finalizing=[False]
    result={}
    def heartbeat():
        now = time.monotonic()
        lag = max(0.0, (now - previous[0]) * 1000 - 20)
        jitter.append(lag)
        if lag > 250:
            import inspect
            print(f"\n>>> [UI-STALL-DETECTED] lag={lag:.1f}ms at wall={now-started:.2f}s", flush=True)
        previous[0] = now
    def sample_memory():
        while not stop.wait(.1):
            processes=[psutil.Process()]
            child=client.process
            if child is not None and child.poll() is None:
                try:
                    codec_process=psutil.Process(child.pid)
                    processes.append(codec_process)
                    processes.extend(codec_process.children(recursive=True))
                except psutil.Error:
                    pass
            try:
                private_samples.append(sum(p.memory_info().private for p in processes))
            except psutil.Error:
                pass
    sampler=threading.Thread(target=sample_memory,daemon=True)
    sampler.start()
    def finalize_checkpoint():
        try:
            for worker in workers:
                worker.join(5)
            if not hp.flush_hot_pool_saves(timeout=30):
                failures.append("checkpoint flush failed")
            client.close()
            restored=hp.load_hot_pool_state(pool.current_trade_date,str(log_dir))
            first_preserved[0]=restored is not None and all(
                [row.get("first_ts") for row in restored.observation_history[c]][:len(values)]==values
                for c,values in original_first.items())
        except Exception as exc:
            failures.append("finalize: "+str(exc))
        finally:
            finalized.set()
    def percentile(values,p):
        return sorted(values)[min(len(values)-1,int((len(values)-1)*p))] if values else None
    def write_result():
        result.update(scope="synthetic real ATSMainWindow/SFL Qt and actual loopback IPC; external providers and names substituted; no live orders",
            runtime=sys.executable,frozen=bool(getattr(sys,"frozen",False) or "__compiled__" in globals()),
            source_sha256=source_digest,stocks=args.stocks,wall_seconds=time.monotonic()-started,
            frames_sent=len(sent),frames_acknowledged=len(acknowledgments),
            snapshot_lock_max_ms=max(lock_ms or [0]),checkpoint_jobs=checkpoint_count[0],first_signal_preserved=first_preserved[0],
            jitter_ms={"p95":percentile(jitter,.95),"p99":percentile(jitter,.99),"max":max(jitter or [0])},
            peak_tree_private_bytes=max(private_samples or [0]),errors=failures,blocked_io_count=len(blocked),
            shutdown_complete=bool(getattr(window,"_exit_cleanup_complete",False)))
        result["passed"]=bool(result["shutdown_complete"] and result.get("frame_applied") and len(sent)>2 and
            len(acknowledgments)>2 and result.get("projection_loaded") and first_preserved[0] and not failures and
            result["snapshot_lock_max_ms"]<200 and (result["jitter_ms"]["p99"] or 1e9)<250)
        (output/"result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
        faulthandler.cancel_dump_traceback_later()
        print(json.dumps(result,ensure_ascii=False),flush=True)
    def finish():
        if time.monotonic()-started<args.seconds:
            return
        if not finalizing[0]:
            finalizing[0]=True
            stop.set()
            pulse.stop()
            result.update(frame_applied=bool(window.current_df is not None and len(window.current_df)==args.stocks),
                hot_pool_rows=ladder.tbl_hot_pool.rowCount(),projection_loaded=bool(getattr(ladder,"_hot_pool_loaded_snapshot",None)))
            threading.Thread(target=finalize_checkpoint,daemon=True).start()
        if finalized.is_set() and not getattr(window,"_close_requested",False):
            ladder.close()
            window.close()
        if time.monotonic()-started>args.seconds+90:
            failures.append("validation shutdown deadline exceeded")
            ending.stop()
            app.quit()
    pulse=QTimer();pulse.timeout.connect(heartbeat);pulse.start(20)
    ending=QTimer();ending.timeout.connect(finish);ending.start(100)
    app.aboutToQuit.connect(write_result)
    code=app.exec()
    if "passed" not in result:
        write_result()
    return 0 if result["passed"] else 1


if __name__=="__main__":
    sys.exit(main())

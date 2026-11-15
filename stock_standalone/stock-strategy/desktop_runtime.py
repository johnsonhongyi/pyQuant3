"""Discover running packaged TK/ATS and their shared persisted IPC directory."""
try:
    from safe_copy import safe_deepcopy
except ModuleNotFoundError:
    import sys
    from pathlib import Path as _Path
    sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
    from safe_copy import safe_deepcopy
import json
import os
from pathlib import Path
import subprocess
import urllib.request
import hashlib
import sqlite3
import time
import threading
from contextlib import closing
import psutil


def desktop_cli():
    """Use the shared resolver so new install layouts supersede legacy bundles."""
    configured = os.environ.get('CODEX_CLI_PATH', '').strip()
    legacy_base=Path(os.environ.get('LOCALAPPDATA',''))/'OpenAI'/'Codex'/'bin'
    # The desktop app exports a versioned bundle in CODEX_CLI_PATH. Treat this
    # as a discovery hint, while preserving explicitly configured custom tools.
    codex_home=Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    bundled=bool(configured) and (Path(configured).parent.parent==legacy_base or any(
        Path(configured).is_relative_to(codex_home/'packages'/package)
        for package in ('app-server-daemon','standalone')))
    if configured and not bundled and Path(configured).is_file():
        try:
            return str(Path(configured).resolve())
        except (OSError, RuntimeError):
            return str(Path(configured).absolute())
    from ats.llm.cli_paths import resolve_cli_path
    return resolve_cli_path('','codex')


def live_store(root,name):
    """Resolve the existing RAMDisk contract without initializing or copying stores."""
    local=Path(os.path.abspath(Path(root)/name))
    from JohnsonUtil import LoggerFactory
    identity=hashlib.sha256(str(local).casefold().encode('utf-8')).hexdigest()[:16]
    for drive in LoggerFactory.ramdisk_rootList:
        if not drive:continue
        base=str(drive)
        if len(base)==2 and base[1]==':':base+='/'
        candidate=Path(base)/'instock_runtime'/identity/name
        if candidate.is_file():return candidate
    return local


def _discovery_output(script, stop_event):
    process = subprocess.Popen(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    deadline = time.monotonic()+15
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('desktop discovery stopped')
            try:
                stdout, _ = process.communicate(timeout=min(0.2,max(0.01,deadline-time.monotonic())))
                if process.returncode:raise ValueError('desktop discovery failed')
                return stdout
            except subprocess.TimeoutExpired:
                if time.monotonic()>=deadline:raise
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=2)


_TARGET_PROCESS_NAMES = frozenset({
    'ats_terminal.exe',
    'instock_monitortk_nuita.exe',
    'instock_monitortk.exe',
})
_TARGET_LISTEN_PORTS = frozenset({26670, 26676})


def _discover_processes_and_listeners(stop_event=None):
    """Collect target desktop processes and their listening ports without spawning PowerShell."""
    processes = []
    listeners = []
    for proc in psutil.process_iter(['pid', 'name', 'exe']):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError('desktop discovery stopped')
        try:
            info = proc.info
            name = (info.get('name') or '').strip()
            if name.lower() not in _TARGET_PROCESS_NAMES:
                continue
            pid = int(info['pid'])
            processes.append({
                'ProcessId': pid,
                'Name': name,
                'ExecutablePath': info.get('exe') or None,
            })
            conn_fn = getattr(proc, 'net_connections', None) or proc.connections
            for conn in conn_fn(kind='tcp'):
                if getattr(conn, 'status', None) != psutil.CONN_LISTEN:
                    continue
                laddr = getattr(conn, 'laddr', None)
                port = getattr(laddr, 'port', None)
                if port in _TARGET_LISTEN_PORTS:
                    ip = getattr(laddr, 'ip', '127.0.0.1') or '127.0.0.1'
                    if ip in ('0.0.0.0', '::'):
                        ip = '127.0.0.1'
                    listeners.append({
                        'LocalAddress': ip,
                        'LocalPort': int(port),
                        'OwningProcess': pid,
                    })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError, ValueError):
            continue
    return {'processes': processes, 'listeners': listeners}


def discover_runtime(stop_event=None):
    if os.name!='nt':return {'status':'unavailable','error':'Windows desktop required'}
    try:
        data=_discover_processes_and_listeners(stop_event)
        if stop_event is not None and stop_event.is_set():raise InterruptedError('desktop discovery stopped')
        processes=data.get('processes') or []
        roots={str(Path(p['ExecutablePath']).parent) for p in processes if p.get('ExecutablePath') and (Path(p['ExecutablePath']).parent/'global.ini').is_file() and (Path(p['ExecutablePath']).parent/'trading_signals.db').is_file()}
        if len(roots)!=1:raise ValueError('ambiguous or missing packaged desktop data root')
        root=next(iter(roots));listeners=data.get('listeners') or []
        names={p['ProcessId']:p['Name'] for p in processes}
        ats=next((c for c in listeners if c['LocalPort']==26670 and names.get(c['OwningProcess'])=='ATS_Terminal.exe'),None)
        tk=next((c for c in listeners if c['LocalPort']==26676 and names.get(c['OwningProcess'],'').startswith('instock_MonitorTK')),None)
        health=None
        if tk:
            url='http://'+tk['LocalAddress']+':26676/bridge/v1/health'
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url,timeout=3) as response:health=json.load(response)
        store=live_store(root,'system_linkage.sqlite3');ipc_health=[]
        if store.is_file():
            with closing(sqlite3.connect(store.as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                db.row_factory=sqlite3.Row
                ipc_health=[dict(r)|{'age_seconds':max(0,int(time.time()-r['last_seen']))} for r in db.execute('SELECT consumer,last_seen,favorites_revision,quote_status FROM linkage_consumer_health')]
        consumers_online=all(any(r['consumer']==name and r['age_seconds']<=30 for r in ipc_health) for name in ('TK','ATS'))
        return {'status':'connected' if ats and tk and health and health.get('status')=='ok' and consumers_online else 'degraded',
                'data_root':root,'ats_pid':ats['OwningProcess'] if ats else None,'tk_pid':tk['OwningProcess'] if tk else None,
                'ats_port':26670 if ats else None,'tk_port':26676 if tk else None,'tk_health':health,
                'linkage_db':str(store),'ipc_health':ipc_health}
    except (OSError,ValueError,KeyError,sqlite3.Error,subprocess.TimeoutExpired) as exc:
        return {'status':'unavailable','error':type(exc).__name__}


class DesktopRuntimeProbe:
    """One cancellable scan owner; task dispatch only reads its last snapshot."""
    def __init__(self, interval=60, probe=None):
        self.stop=threading.Event()
        self.lock=threading.Lock()
        self.value={'status':'discovering'}
        self.interval,self.probe=interval,probe or discover_runtime
        self.thread=threading.Thread(target=self._run,name='stock-codex-desktop-probe',daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            try:value=self.probe(self.stop)
            except Exception as exc:value={'status':'unavailable','error':type(exc).__name__}
            with self.lock:self.value={**value,'observed_at_epoch':time.time()}
            if self.stop.wait(self.interval):return

    def snapshot(self):
        with self.lock:return safe_deepcopy(self.value)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive():raise TimeoutError('desktop probe shutdown timeout')

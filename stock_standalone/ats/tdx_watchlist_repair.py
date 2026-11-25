"""对选中的 TDX 板块做可回滚、按记录的修复。"""

import ctypes
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ats.bse_2025_legacy_codes import BSE_2025_SWITCHED
from ats.tdx_delisted_snapshot import DELISTED_SNAPSHOT


_LINE = re.compile(rb'^([ \t]*)([012]?[0-9]{6})([ \t]*)(\r\n|\n|\r)?$')
_MUTATION_LOCK = threading.Lock()


@dataclass(frozen=True)
class BlockPlan:
    before: bytes
    after: bytes
    changes: tuple


def _record(line):
    match = _LINE.fullmatch(line)
    if not match:
        return None
    token = match.group(2).decode('ascii')
    return match, (token[0] if len(token) == 7 else None), token[-6:]


def _market_for(code):
    if code.startswith(('43', '82', '83', '87', '88', '89', '920')):
        return '2'
    return '1' if code.startswith('6') else '0'


def plan_block_change(data, *, remove_code=None, remove_raw=None, safe_delisted=(), today=None):
    """保留未知记录和原始换行；退市代码只能由已核实集合驱动删除。"""
    data.decode('utf-8-sig')
    bom = b'\xef\xbb\xbf' if data.startswith(b'\xef\xbb\xbf') else b''
    lines = data[len(bom):].splitlines(keepends=True)
    records = [_record(line) for line in lines]
    existing = {code for rec in records if rec for _, market, code in [rec]
                if code.startswith('920') and market in (None, '2')}
    today = (today or datetime.now().date()).strftime('%Y%m%d')
    terminated = {code for code in safe_delisted
                  if code in DELISTED_SNAPSHOT and DELISTED_SNAPSHOT[code] <= today}
    if remove_code is not None and not re.fullmatch(r'[012]?[0-9]{6}', str(remove_code)):
        raise ValueError('无效证券代码')
    if remove_raw is not None and (not isinstance(remove_raw, str) or not remove_raw.strip()
                                   or len(remove_raw) > 256 or any(c in remove_raw for c in '\r\n\x00')):
        raise ValueError('无效原始板块记录')
    if remove_raw is not None and remove_code is not None:
        raise ValueError('只能选择一种删除方式')
    explicit = str(remove_code) if remove_code is not None else None
    output, changes = [], []
    for line, record in zip(lines, records):
        if remove_raw is not None:
            if line.rstrip(b'\r\n').strip() == remove_raw.encode('utf-8'):
                changes.append(('删除', remove_raw, ''))
            else:
                output.append(line)
            continue
        if record is None:
            output.append(line)
            continue
        match, market, code = record
        expected = _market_for(code)
        if explicit:
            if len(explicit) == 7:
                from ats.tdx_watchlist_monitor import _fund_index_code
                matches = _fund_index_code(code, market) == explicit
            else:
                matches = code == explicit and market in (None, _market_for(explicit))
            if matches:
                changes.append(('删除', code, ''))
                continue
            output.append(line)
            continue
        if code in terminated and market in (None, expected):
            changes.append(('摘牌', code, ''))
            continue
        replacement = BSE_2025_SWITCHED.get(code) if market in (None, '0', '2') else None
        if replacement:
            if replacement in DELISTED_SNAPSHOT and DELISTED_SNAPSHOT[replacement] <= today:
                if replacement in terminated:
                    changes.append(('摘牌', code, ''))
                    continue
                # 不把已知摘牌股票转换成另一个失效代码。
                output.append(line)
                continue
            if replacement in existing:
                changes.append(('去重', code, replacement))
                continue
            existing.add(replacement)
            target = ('2' if market is not None else '') + replacement
            line = match.group(1) + target.encode('ascii') + match.group(3) + (match.group(4) or b'')
            changes.append(('换码', code, replacement))
        output.append(line)
    return BlockPlan(data, bom + b''.join(output), tuple(changes))


def _replace_locked_windows(source, target):
    """Windows 原子替换；旧文件仍由禁止写入的句柄保护。"""
    import ctypes.wintypes as wt
    import win32con
    import win32file

    class RenameInfo(ctypes.Structure):
        _fields_ = [('flags', wt.DWORD), ('root', wt.HANDLE),
                    ('length', wt.DWORD), ('name', wt.WCHAR * 1)]

    raw = os.path.abspath(target).encode('utf-16-le')
    size = RenameInfo.name.offset + len(raw) + 2
    buf = ctypes.create_string_buffer(size)
    info = ctypes.cast(buf, ctypes.POINTER(RenameInfo)).contents
    info.flags = 3  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
    info.length = len(raw)
    ctypes.memmove(ctypes.addressof(buf) + RenameInfo.name.offset, raw, len(raw))
    h = win32file.CreateFile(source, 0x10000, 7, None, win32con.OPEN_EXISTING, 0, None)
    try:
        fn = ctypes.WinDLL('kernel32', use_last_error=True).SetFileInformationByHandle
        fn.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        fn.restype = wt.BOOL
        if not fn(int(h), 22, buf, size):  # FileRenameInfoEx
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        h.Close()


def commit_block_plan(path, plan):
    """核对原文，保存原始备份，再原子替换；失败不覆盖板块。"""
    if not plan.changes or plan.before == plan.after:
        return None
    if os.name != 'nt':
        raise OSError('仅支持 Windows 安全写入 TDX 板块')
    import win32con
    import win32file

    path = os.path.abspath(os.fspath(path))
    with _MUTATION_LOCK:
        handle = win32file.CreateFile(path, win32con.GENERIC_READ,
                                      win32con.FILE_SHARE_READ | win32con.FILE_SHARE_DELETE,
                                      None, win32con.OPEN_EXISTING, 0, None)
        temporary = None
        try:
            original = Path(path).read_bytes()
            identity = os.stat(path)
            handle_info = win32file.GetFileInformationByHandle(handle)
            locked_file_id = (handle_info[-2] << 32) | handle_info[-1]
            if original != plan.before or identity.st_ino != locked_file_id:
                raise RuntimeError('板块已被其他程序修改，请重试')
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            backup = path + '.codex-backup-' + stamp
            with open(backup, 'xb') as out:
                out.write(original)
                out.flush()
                os.fsync(out.fileno())
            fd, temporary = tempfile.mkstemp(prefix='.tdx-watchlist-', suffix='.tmp', dir=os.path.dirname(path))
            with os.fdopen(fd, 'wb') as out:
                out.write(plan.after)
                out.flush()
                os.fsync(out.fileno())
            current = os.stat(path)
            if ((current.st_ino, current.st_mtime_ns, current.st_size) !=
                    (identity.st_ino, identity.st_mtime_ns, identity.st_size)
                    or Path(path).read_bytes() != original):
                raise RuntimeError('板块在修复期间发生变化，请重试')
            _replace_locked_windows(temporary, path)
            temporary = None
            return backup
        finally:
            handle.Close()
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass


def repair_block_file(path, *, remove_code=None, remove_raw=None, safe_delisted=()):
    plan = plan_block_change(Path(path).read_bytes(), remove_code=remove_code, remove_raw=remove_raw,
                             safe_delisted=safe_delisted)
    return plan, commit_block_plan(path, plan)


def verified_delisted_candidates(codes, full_frame, received_at, quotes, *, expected_day=None):
    """仅在完整 IPC 和 TDX 均可核实时，允许清除已摘牌且两边均无记录的代码。"""
    from system_linkage_quotes import frame_quote_row, quote_row_time

    if (full_frame is None or getattr(full_frame, 'empty', True) or len(full_frame) < 1000
            or not received_at or not 0 <= time.monotonic() - received_at <= 600):
        return set()
    returned, shared = set(), False
    for quote in quotes:
        code = str(quote.get('code', '')).strip().zfill(6)
        if not re.fullmatch(r'[0-9]{6}', code):
            continue
        returned.add(code)
        try:
            valid_price = float(quote.get('price') or 0) > 0
        except (TypeError, ValueError):
            valid_price = False
        if valid_price:
            row = frame_quote_row(full_frame, code)
            if row is not None and (expected_day is None or quote_row_time(row)[0] == expected_day):
                shared = True
    if not shared:
        return set()
    return {code for code in codes if code in DELISTED_SNAPSHOT and code not in returned
            and frame_quote_row(full_frame, code) is None}

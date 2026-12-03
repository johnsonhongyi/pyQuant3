"""通达信概念名册：异步采集、校验及严格按采集日读取历史版本。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

_CODE = re.compile(r'(?:00[0-3]|30[01]|60[0135]|68[89]|920)\d{3}$')
_MIN_GROUPS = 150
_MIN_EQUITIES = 3500
_LOCK = threading.Lock()
_WORKERS = {}


def _parse_block_dat(data: bytes):
    """解析通达信 block_gn.dat / block_fg.dat 二进制数据，返回 (groups, capped, sha256)。"""
    from pytdx.reader.block_reader import BlockReader, BlockReader_TYPE_GROUP

    rows = BlockReader().get_data(bytearray(data), BlockReader_TYPE_GROUP)
    groups, capped = {}, []
    for row in rows:
        sector = str(row['blockname']).strip()
        count = int(row['stock_count'])
        if not sector or sector in groups or sector in capped or not 0 <= count <= 400:
            raise ValueError('通达信板块名册结构异常')
        codes = [c for c in str(row['code_list']).split(',') if _CODE.fullmatch(c)]
        if count >= 400:
            capped.append(sector)
        elif codes:
            groups[sector] = sorted(set(codes))
    return groups, sorted(capped), hashlib.sha256(data).hexdigest()


def download_roster(api):
    """分块严格校验长度和服务端 MD5；400 股上限的板块不作为完整成分。"""
    name = 'block_gn.dat'
    meta = api.get_block_info_meta(name)
    if not meta:
        raise ValueError('通达信板块元数据为空')
    size = int(meta.get('size', 0))
    digest = bytes(meta.get('hash_value', b'')).decode('ascii', errors='ignore').lower()
    if not 386 <= size <= 8_000_000 or not re.fullmatch(r'[0-9a-f]{32}', digest):
        raise ValueError('通达信板块长度或摘要无效')
    pieces = []
    for offset in range(0, size, 0x7530):
        expected = min(0x7530, size - offset)
        piece = api.get_block_info(name, offset, expected)
        if piece is None or len(piece) != expected:
            raise ValueError('通达信板块分片不完整')
        pieces.append(piece)
    data = b''.join(pieces)
    if hashlib.md5(data).hexdigest() != digest:
        raise ValueError('通达信板块摘要不匹配')
    groups, capped, sha256_hex = _parse_block_dat(data)
    if len(groups) < _MIN_GROUPS or len({c for group in groups.values() for c in group}) < _MIN_EQUITIES:
        raise ValueError('通达信板块覆盖不足')
    return {'groups': groups, 'capped': capped, 'sha256': sha256_hex}


def _content_hash(groups, capped, captured_at, name_source):
    raw = json.dumps({'groups': groups, 'capped': capped, 'captured_at': captured_at, 'name_source': name_source}, ensure_ascii=False,
                     sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def apply_local_names(data, path, captured_at):
    """使用近期通达信名称表还原简称；冲突或时间不可信时保留原名。"""
    try:
        path = Path(path)
        st = path.stat()
        modified = datetime.fromtimestamp(st.st_mtime)
        if st.st_size > 5_000_000 or modified > captured_at or captured_at - modified > timedelta(days=14):
            return dict(data, name_source='通达信简称（名称表过期或时间异常）')
        aliases = {}
        for line in path.read_text(encoding='gbk').splitlines():
            parts = line.split('|')
            if len(parts) >= 6 and parts[2] == '4' and parts[0].strip() and parts[5].strip():
                aliases.setdefault(parts[5].strip(), set()).add(parts[0].strip())
        old_names = set(data['groups']) | set(data['capped'])
        proposed = {name: next(iter(aliases[name])) for name in old_names
                    if name in aliases and len(aliases[name]) == 1}
        reverse = {}
        for name in old_names:
            resolved = proposed.get(name, name)
            reverse.setdefault(resolved, []).append(name)
        resolved = {name: proposed.get(name, name) if len(reverse[proposed.get(name, name)]) == 1 else name
                    for name in old_names}
        return dict(data, groups={resolved[k]: v for k, v in data['groups'].items()},
                    capped=sorted(resolved[k] for k in data['capped']),
                    name_source=f'通达信本机名称表（文件时间 {modified.isoformat(timespec="seconds")}）')
    except (OSError, UnicodeError, ValueError):
        return dict(data, name_source='通达信简称（名称表不可用）')


def _write_snapshot(root, data, captured_at):
    folder = Path(root) / 'snapshots' / 'tdx_sector_rosters'
    folder.mkdir(parents=True, exist_ok=True)
    day = captured_at.strftime('%Y-%m-%d')
    stamp = captured_at.isoformat(timespec='seconds')
    payload = dict(data, captured_at=stamp, source='通达信行情服务器',
                   content_sha256=_content_hash(data['groups'], data['capped'], stamp, data.get('name_source', '')))
    target = folder / ('tdx_concept_' + day.replace('-', '') + '.json')
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, prefix='.tdx-', suffix='.tmp', delete=False) as handle:
            tmp = handle.name
            json.dump(payload, handle, ensure_ascii=False, separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def load_prior_roster(root, day):
    """仅采纳目标交易日前取得且七天内的完整快照，禁止回放穿越。"""
    target = datetime.strptime(day, '%Y-%m-%d').date()
    folder = Path(root) / 'snapshots' / 'tdx_sector_rosters'
    for path in sorted(folder.glob('tdx_concept_????????.json'), reverse=True):
        try:
            stamp = datetime.strptime(path.stem[-8:], '%Y%m%d').date()
            if stamp >= target or target - stamp > timedelta(days=7):
                continue
            with path.open(encoding='utf-8') as handle:
                data = json.load(handle)
            captured = datetime.fromisoformat(data['captured_at'])
            groups, capped = data['groups'], data['capped']
            if (captured.date() != stamp or not isinstance(groups, dict) or len(groups) < _MIN_GROUPS
                    or not isinstance(capped, list) or not re.fullmatch(r'[0-9a-f]{64}', data.get('sha256', ''))):
                continue
            if any(not isinstance(k, str) or not k or not isinstance(v, list) or len(v) >= 400
                   or not v or any(not isinstance(c, str) or not _CODE.fullmatch(c) for c in v)
                   for k, v in groups.items()):
                continue
            if (any(not isinstance(name, str) or not name or name in groups for name in capped)
                    or len(set(capped)) != len(capped)
                    or len({c for group in groups.values() for c in group}) < _MIN_EQUITIES
                    or data.get('content_sha256') != _content_hash(groups, capped, data['captured_at'], data.get('name_source', ''))):
                continue
            return data
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
    return None


def find_tdx_hq_cache_dir():
    """按 global.ini 自适应配置定位真实存在的通达信 T0002/hq_cache 目录。"""
    try:
        from JohnsonUtil import commonTips as cct
        candidates = []
        main_dir = cct.get_tdx_dir()
        if main_dir:
            candidates.append(main_dir)
        for d in cct.get_all_valid_tdx_dirs():
            if d and d not in candidates:
                candidates.append(d)
        for base in candidates:
            hq = Path(base) / 'T0002' / 'hq_cache'
            if hq.is_dir() and any((hq / fn).is_file() for fn in ('block_gn.dat', 'tdxzs3.cfg', 'tdxhy.cfg')):
                return hq
    except Exception:
        pass
    return None


def _resolve_names_from_cfg(data: dict, cfg_path: Path, source_label: str) -> dict:
    """使用本地 tdxzs3.cfg 还原板块简称（不强制 14 天时效，适用于迁移自愈重建）。"""
    try:
        aliases = {}
        for line in cfg_path.read_text(encoding='gbk', errors='ignore').splitlines():
            parts = line.split('|')
            if len(parts) >= 6 and parts[2] in ('4', '5') and parts[0].strip() and parts[5].strip():
                aliases.setdefault(parts[5].strip(), set()).add(parts[0].strip())
        old_names = set(data['groups']) | set(data['capped'])
        proposed = {name: next(iter(aliases[name])) for name in old_names
                    if name in aliases and len(aliases[name]) == 1}
        reverse = {}
        for name in old_names:
            resolved = proposed.get(name, name)
            reverse.setdefault(resolved, []).append(name)
        resolved = {name: proposed.get(name, name) if len(reverse[proposed.get(name, name)]) == 1 else name
                    for name in old_names}
        return dict(
            data,
            groups={resolved[k]: v for k, v in data['groups'].items()},
            capped=sorted(resolved[k] for k in data['capped']),
            name_source=source_label,
        )
    except (OSError, UnicodeError, ValueError):
        return dict(data, name_source=source_label)


def load_local_tdx_block_roster(hq_cache_dir=None):
    """直接从本地通达信 T0002/hq_cache/block_gn.dat（及 block_fg.dat）重建概念名册。"""
    hq = Path(hq_cache_dir) if hq_cache_dir else find_tdx_hq_cache_dir()
    if hq is None:
        return None
    gn_path = hq / 'block_gn.dat'
    if not gn_path.is_file():
        return None
    try:
        raw = gn_path.read_bytes()
        groups, capped, sha256_hex = _parse_block_dat(raw)
        fg_path = hq / 'block_fg.dat'
        if fg_path.is_file():
            try:
                fg_groups, fg_capped, _ = _parse_block_dat(fg_path.read_bytes())
                for k, v in fg_groups.items():
                    if k not in groups and v:
                        groups[k] = v
                for k in fg_capped:
                    if k not in capped and k not in groups:
                        capped.append(k)
                capped = sorted(set(capped))
            except Exception:
                pass
        if not groups:
            return None
        captured = datetime.fromtimestamp(gn_path.stat().st_mtime)
        data = {'groups': groups, 'capped': capped, 'sha256': sha256_hex}
        cfg_path = hq / 'tdxzs3.cfg'
        if cfg_path.is_file():
            data = _resolve_names_from_cfg(data, cfg_path, f'本地通达信板块 ({hq})')
        else:
            data['name_source'] = f'本地通达信板块 ({hq})'
        data['captured_at'] = captured.isoformat(timespec='seconds')
        return data
    except Exception:
        return None


def load_local_tdx_industry_map(hq_cache_dir=None) -> dict:
    """从本地通达信 tdxhy.cfg + tdxzs3.cfg 解析 {code: 行业名称}。"""
    hq = Path(hq_cache_dir) if hq_cache_dir else find_tdx_hq_cache_dir()
    if hq is None:
        return {}
    hy_path = hq / 'tdxhy.cfg'
    zs_path = hq / 'tdxzs3.cfg'
    if not hy_path.is_file() or not zs_path.is_file():
        return {}
    try:
        hy_names = {}
        for line in zs_path.read_text(encoding='gbk', errors='ignore').splitlines():
            parts = line.split('|')
            if len(parts) >= 6 and parts[2] == '2' and parts[0].strip() and parts[5].strip():
                hy_names[parts[5].strip()] = parts[0].strip()
        out = {}
        for line in hy_path.read_text(encoding='gbk', errors='ignore').splitlines():
            parts = line.split('|')
            if len(parts) < 3:
                continue
            code = str(parts[1]).strip().zfill(6)
            if not _CODE.fullmatch(code):
                continue
            hy_code = str(parts[2]).strip()
            if not hy_code:
                continue
            name = hy_names.get(hy_code) or hy_names.get(hy_code[:5]) or ''
            if name:
                out[code] = name
        return out
    except Exception:
        return {}


def _fetch_once(root):
    from pytdx.hq import TdxHq_API
    from ats.tdx_realtime_fetcher import FALLBACK_TDX_HOSTS, get_all_tdx_hosts

    try:
        hosts = get_all_tdx_hosts(include_full=False)[:6] or FALLBACK_TDX_HOSTS[:3]
    except Exception:
        hosts = FALLBACK_TDX_HOSTS[:3]
    last_error = None
    for _name, host, port in hosts:
        api = TdxHq_API(heartbeat=False, raise_exception=True)
        try:
            if api.connect(host, port, time_out=1.5):
                data = download_roster(api)
                captured = datetime.now()
                try:
                    hq_dir = find_tdx_hq_cache_dir()
                    if hq_dir is not None:
                        data = apply_local_names(data, hq_dir / 'tdxzs3.cfg', captured)
                    else:
                        data['name_source'] = '通达信简称（名称表不可用）'
                except Exception as exc:
                    import logging
                    logging.getLogger(__name__).debug('通达信名称表不可用: %s', exc)
                    data['name_source'] = '通达信简称（名称表不可用）'
                _write_snapshot(root, data, captured)
                return
        except Exception as exc:
            last_error = exc
        finally:
            try:
                api.disconnect()
            except Exception:
                pass
    if last_error:
        raise last_error
    raise ConnectionError('通达信板块主站不可用')


def ensure_prior_roster(root, day, *, allow_network: bool = True):
    """确保至少存在一份可用通达信概念名册：先查快照，再查本地 TDX 目录，最后按需联网拉取并落盘。"""
    existing = load_prior_roster(root, day)
    if existing:
        return existing
    local_data = load_local_tdx_block_roster()
    if local_data and len(local_data.get('groups') or {}) >= _MIN_GROUPS:
        return local_data
    if allow_network:
        try:
            _fetch_once(root)
            net_tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
            fetched = load_prior_roster(root, day) or load_prior_roster(root, net_tomorrow)
            if fetched:
                return fetched
        except Exception:
            pass
    return local_data


def schedule_refresh(root):
    """同进程每天成功一次，失败后 30 分钟重试；不阻塞行情或 UI 线程。"""
    key = str(Path(root))
    now = time.monotonic()
    today = datetime.now().strftime('%Y-%m-%d')
    with _LOCK:
        state = _WORKERS.setdefault(key, {'busy': False, 'day': '', 'retry_at': 0.0})
        if state['busy'] or state['day'] == today or now < state['retry_at']:
            return
        state['busy'] = True

    def run():
        try:
            from ats.persistence_lock import directory_write_lock
            folder = Path(root) / 'snapshots' / 'tdx_sector_rosters'
            with directory_write_lock(folder, timeout=0.1):
                tomorrow = (datetime.now().date() + timedelta(days=1)).isoformat()
                existing = load_prior_roster(root, tomorrow)
                if not existing or existing['captured_at'][:10] != today:
                    _fetch_once(root)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('通达信板块更新失败，继续使用已有名册: %s', exc)
            with _LOCK:
                state['retry_at'] = time.monotonic() + 1800.0
        else:
            with _LOCK:
                state['day'] = today
                state['retry_at'] = 0.0
        finally:
            with _LOCK:
                state['busy'] = False

    threading.Thread(target=run, name='tdx-sector-roster', daemon=True).start()

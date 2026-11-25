"""后台更新沪深交易所摘牌名录，不参与行情线程。"""

import logging
import re
import threading
import time
import warnings
from datetime import datetime
from io import BytesIO

from ats.tdx_delisted_snapshot import DELISTED_SNAPSHOT


logger = logging.getLogger(__name__)
_lock = threading.Lock()
_next_check = 0.0
_checking = False


def _date(value):
    digits = re.sub(r'[^0-9]', '', str(value))[:8]
    try:
        return datetime.strptime(digits, '%Y%m%d').strftime('%Y%m%d')
    except ValueError:
        return ''


def _fetch_sh(session):
    params = {'sqlId': 'COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L', 'isPagination': 'true',
              'STOCK_CODE': '', 'CSRC_CODE': '', 'REG_PROVINCE': '', 'STOCK_TYPE': '1,2',
              'COMPANY_STATUS': '3', 'type': 'inParams', 'pageHelp.cacheSize': '1',
              'pageHelp.beginPage': '1', 'pageHelp.pageSize': '500', 'pageHelp.pageNo': '1',
              'pageHelp.endPage': '1'}
    headers = {'Referer': 'https://www.sse.com.cn/', 'User-Agent': 'Mozilla/5.0'}
    rows, total, page = [], None, 1
    while total is None or len(rows) < total:
        params['pageHelp.pageNo'] = params['pageHelp.beginPage'] = params['pageHelp.endPage'] = str(page)
        response = session.get('https://query.sse.com.cn/commonQuery.do', params=params, headers=headers, timeout=8)
        response.raise_for_status()
        payload = response.json()
        expected = int(payload['pageHelp']['total'])
        batch = payload['result']
        if expected < 100 or (total is not None and expected != total) or not batch or len(rows) + len(batch) > expected:
            raise ValueError('上交所摘牌名录不完整')
        total = expected
        rows.extend(batch)
        page += 1
    result = {str(row.get('A_STOCK_CODE', '')): _date(row.get('DELIST_DATE', '')) for row in rows
              if re.fullmatch(r'6[0-9]{5}', str(row.get('A_STOCK_CODE', '')))}
    result = {code: day for code, day in result.items() if day}
    if len(result) < 100:
        raise ValueError('上交所摘牌名录代码或日期不完整')
    return result


def _fetch_sz(session):
    import pandas as pd

    response = session.get('https://www.szse.cn/api/report/ShowReport',
                           params={'SHOWTYPE': 'xlsx', 'CATALOGID': '1793_ssgs', 'TABKEY': 'tab2'},
                           headers={'Referer': 'https://www.szse.cn/', 'User-Agent': 'Mozilla/5.0'}, timeout=8)
    response.raise_for_status()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        frame = pd.read_excel(BytesIO(response.content), dtype=str)
    if len(frame) < 150 or not {'证券代码', '终止上市日期'}.issubset(frame.columns):
        raise ValueError('深交所摘牌名录不完整')
    result = {}
    for code, day in zip(frame['证券代码'], frame['终止上市日期']):
        code, day = str(code).zfill(6), _date(day)
        if re.fullmatch(r'[03][0-9]{5}', code) and day:
            result[code] = day
    if len(result) < 100:
        raise ValueError('深交所摘牌名录代码或日期不完整')
    return result


def refresh_exchange_delisted(session):
    updates, errors = {}, []
    for name, fetch in (('上交所', _fetch_sh), ('深交所', _fetch_sz)):
        try:
            updates.update(fetch(session))
        except Exception as exc:
            logger.info('%s 摘牌名录更新失败，保留已核实快照: %s', name, exc)
            errors.append(name)
    with _lock:
        changed = sum(DELISTED_SNAPSHOT.get(code) != day for code, day in updates.items())
        DELISTED_SNAPSHOT.update(updates)
    return changed, tuple(errors)


def request_delisted_refresh(callback):
    """每次成功后 24 小时再检查；失败 5 分钟后重试。"""
    global _checking, _next_check
    with _lock:
        if _checking or time.monotonic() < _next_check:
            return False
        _checking = True

    def work():
        global _checking, _next_check
        changed, errors = 0, ('上交所', '深交所')
        try:
            import requests
            with requests.Session() as session:
                changed, errors = refresh_exchange_delisted(session)
        except Exception:
            logger.exception('摘牌名录后台更新失败')
        finally:
            with _lock:
                _checking = False
                _next_check = time.monotonic() + (300 if errors else 86400)
            try:
                callback(changed, errors)
            except RuntimeError:
                pass
            except Exception:
                logger.exception('摘牌名录更新通知失败')

    try:
        threading.Thread(target=work, name='TdxDelistedDirectory', daemon=True).start()
    except RuntimeError:
        with _lock:
            _checking = False
            _next_check = time.monotonic() + 300
        logger.exception('摘牌名录更新线程启动失败')
        return False
    return True

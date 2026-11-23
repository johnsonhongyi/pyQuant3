"""TDX 自选股监控的数据筛选；不修改 IPC 行情或执行交易。"""

import logging
import math
import re
from datetime import datetime
from pathlib import Path

import pandas as pd


logger = logging.getLogger(__name__)


def read_watchlist(path):
    """读取 TDX 七位市场代码或六位股票代码，保留顺序并去重。"""
    content = Path(path).read_bytes().decode("utf-8-sig")
    result = []
    seen = set()
    for line in content.splitlines():
        text = line.strip()
        if re.fullmatch(r"[01]\d{6}", text):
            market = text[0]
            text = text[1:]
            if (market == '1') != text.startswith('6'):
                continue
        if text.startswith('399'):
            continue
        if re.fullmatch(r"(?:0|3|6|8|4)\d{5}", text) and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _positive(row, *keys):
    for key in keys:
        try:
            value = float(row.get(key))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def _quote_fields(row, source, *, require_previous=True):
    op = _positive(row, 'open')
    low = _positive(row, 'low')
    high = _positive(row, 'high')
    previous = _positive(row, 'last_close', 'lastp', 'pre_close')
    price = _positive(row, *('price', 'trade', 'now', 'close') if source.startswith('TDX')
                      else ('trade', 'price', 'now', 'close'))
    if None in (op, low, high, price) or (require_previous and previous is None):
        return None
    if low > high or op < low - 0.001 or op > high + 0.001 or price < low - 0.001 or price > high + 0.001:
        return None
    return op, low, high, previous, price


def _reference_date(row):
    from system_linkage_quotes import normalize_trade_date

    for key in ('trade_date', 'dt', 'date', 'datetime', 'ticktime'):
        day = normalize_trade_date(row.get(key))
        if day:
            return day
    return ''


def _local_daily_quote(code, today):
    from JohnsonUtil import commonTips as cct
    from JSONData import tdx_data_Day as tdd
    from system_linkage_quotes import normalize_trade_date

    symbol = cct.code_to_symbol(code)
    if not symbol:
        return None
    path = Path(tdd.basedir) / 'Vipdoc' / symbol[:2] / 'lday' / f'{symbol}.day'
    bars = (tdd.read_tdx_day_fast(path, 3) if path.is_file()
            else tdd.get_tdx_Exp_day_to_df(code, dl=3, fastohlc=True))
    if bars is None or bars.empty:
        return None
    valid = []
    for date, row in bars.iterrows():
        day = normalize_trade_date(date)
        if day and day <= today and _quote_fields(row, '本地日线', require_previous=False) is not None:
            valid.append((day, row))
    if not valid:
        return None
    day, row = valid[-1]
    previous = valid[-2][1].get('close') if len(valid) > 1 else None
    return dict(row, trade_date=day, last_close=previous)


def _reference_row(row, quote, day, source):
    fields = _quote_fields(quote, source, require_previous=False)
    if fields is None:
        return row
    op, low, high, previous, price = fields
    return dict(row, open=op, low=low, high=high, last_close=previous, price=price,
                pct=(price / previous - 1) * 100 if previous is not None else None,
                name=row.get('name') or quote.get('name', ''), source=source,
                trade_date=day or '未知', freshness='参考' if day else '日期未知')


def reference_watchlist(codes, frame, now):
    """只读初始化参考数据，逐只保留已知的报价交易日。"""
    from system_linkage_quotes import frame_quote_row

    today = now.date().isoformat()
    rows = []
    for code in codes:
        ipc = frame_quote_row(frame, code)
        row = dict(code=code, name=ipc.get('name', '') if ipc is not None else '',
                   freshness='待行情')
        ipc_day = _reference_date(ipc) if ipc is not None else ''
        if ipc_day and ipc_day <= today:
            row = _reference_row(row, ipc, ipc_day, 'IPC参考')
        if row.get('trade_date') != today:
            try:
                daily = _local_daily_quote(code, today)
            except (OSError, TypeError, ValueError) as exc:
                logger.debug('读取 %s 本地日线失败: %s', code, exc)
                daily = None
            if daily and daily['trade_date'] > row.get('trade_date', ''):
                row = _reference_row(row, daily, daily['trade_date'], '本地日线')
        rows.append(row)
    return rows


def merge_reference_quotes(rows, quotes, now):
    """以 TDX 快照补齐参考数据，抓取时间不用于推断交易日。"""
    today = now.date().isoformat()
    by_code = {str(q.get('code', '')).strip().zfill(6): q for q in quotes}
    for index, row in enumerate(rows):
        quote = by_code.get(row['code'])
        if quote is None:
            continue
        day = _reference_date(quote)
        if day <= today and ('price' not in row or (day and day > row['trade_date'])):
            rows[index] = _reference_row(row, quote, day, 'TDX参考')
    return rows


def filter_watchlist(codes, quotes, frame, frame_age, now, market_active,
                     expression="", max_quote_age=120):
    """策略仅计算 IPC 帧；每只股票优先使用有效 TDX 行情。"""
    from system_linkage_quotes import frame_quote_row, quote_row_status

    def ipc_ready(row):
        if frame_age < 0 or frame_age > max_quote_age:
            return False
        return quote_row_status(row, now.date().isoformat(), market_active,
                                0, now=now, max_age_seconds=max_quote_age) == 'ready'

    selected_codes = codes
    if expression:
        if frame is None or frame.empty:
            raise ValueError("策略需要 IPC 行情，当前数据未就绪")
        if frame_age < 0 or frame_age > max_quote_age:
            raise ValueError("策略 IPC 行情已过期")
        from query_engine_util import PandasQueryEngine
        engine = PandasQueryEngine()
        matched = engine.execute(frame.copy(), expression)
        if engine.last_error:
            raise ValueError(engine.last_error)
        if not isinstance(matched, pd.DataFrame):
            raise ValueError("策略没有返回股票表格")
        ids = matched['code'] if 'code' in matched.columns else matched.index
        allowed = {str(code).strip().zfill(6) for code in ids}
        codes = [code for code in codes if code in allowed]

    by_code = {str(q.get('code', '')).strip().zfill(6): q for q in quotes}
    rows = []
    unavailable = 0
    for code in codes:
        ipc = frame_quote_row(frame, code)
        has_ipc_quote = ipc_ready(ipc)
        if expression and not has_ipc_quote:
            unavailable += 1
            continue
        q = by_code.get(code)
        source = None
        if q is not None and market_active:
            try:
                stamp = float(getattr(q, 'source_ts', 0))
                age = now.timestamp() - stamp
                captured = datetime.fromtimestamp(stamp)
                clock = captured.hour * 10000 + captured.minute * 100 + captured.second
                qday = _reference_date(q) or captured.date().isoformat()
                if (qday == now.date().isoformat() and -30 <= age <= max_quote_age
                        and (93000 <= clock <= 113030 or 125930 <= clock <= 150000)):
                    source = 'TDX'
            except (ValueError, TypeError, OverflowError, OSError):
                pass
        fields = _quote_fields(q, 'TDX') if source else None
        if source and fields is None:
            source = None
        if source is None:
            if has_ipc_quote:
                q, source = ipc, 'IPC'
                fields = _quote_fields(q, source)
            else:
                unavailable += 1
                continue
        if fields is None:
            unavailable += 1
            continue
        op, low, high, previous, price = fields
        if round(op, 2) != round(low, 2) or high <= previous:
            continue
        # 静态名称允许回填；动态指标只能来自当前且有效的 IPC 行情。
        result = dict(ipc) if has_ipc_quote else {}
        if ipc is not None and 'name' not in result:
            result['name'] = ipc.get('name', '')
        result.update(code=code, open=op, low=low, high=high, last_close=previous,
                      price=price, pct=(price / previous - 1) * 100, source=source,
                      trade_date=now.date().isoformat(), freshness='实时')
        rows.append(result)
    rows.sort(key=lambda row: row['pct'], reverse=True)
    if expression and not rows and not any(ipc_ready(frame_quote_row(frame, code)) for code in selected_codes):
        unavailable = len(selected_codes)
    return rows, unavailable

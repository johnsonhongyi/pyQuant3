"""TDX 自选股监控的数据筛选；不修改 IPC 行情或执行交易。"""

import ast
import logging
import math
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from functools import lru_cache
from numbers import Real
from pathlib import Path
from struct import Struct
from time import monotonic

import pandas as pd
from query_engine_util import PandasQueryEngine
from ats.bse_2025_legacy_codes import BSE_2025_SWITCHED_CODES


logger = logging.getLogger(__name__)
DEFAULT_EXPRESSION = 'open == low and nhigh > lastp1d'
FUND_INDEX_EXPRESSION = 'open == low and high > lastp1d'
FUND_INDEX_TIMELINE_SOURCE = 'TDX分时参考'
VELOCITY_MODES = {'day_open': '开盘', '15m': '15分', '30m': '30分', '60m': '60分', '60s': '60秒', '': '关闭'}
_TDX_MARKETS = {'0': 'sz', '1': 'sh', '2': 'bj'}
_TDX_DAY_ROW = Struct('<5IfII')


def _fund_index_code(code, market):
    if code.startswith(('50', '51', '52', '56', '58')):
        expected = '1'
    elif code.startswith(('15', '16', '18', '399')):
        expected = '0'
    elif code.startswith('899'):
        expected = '2'
    elif code.startswith('999') or (market == '1' and code.startswith(('000', '88'))):
        expected = '1'
        code = {'999999': '000001', '999688': '000688'}.get(code, code)
    else:
        return ''
    return expected + code if market is None or market == expected else ''


def read_watchlist(path, *, rejected=None, nonstocks=False, legacy=None):
    """按市场保留有效代码；已换码旧记录单独返回，不自动添加新代码。"""
    content = Path(path).read_bytes().decode("utf-8-sig")
    result = []
    seen = set()
    for line in content.splitlines():
        text = line.strip()
        if not text:
            continue
        original = text
        market = None
        if re.fullmatch(r"[012][0-9]{6}", text):
            market = text[0]
            text = text[1:]
        if not re.fullmatch(r'[0-9]{6}', text):
            if rejected is not None:
                rejected.append(original)
            continue
        fund_index = _fund_index_code(text, market)
        if nonstocks or fund_index:
            if nonstocks and fund_index and fund_index not in seen:
                seen.add(fund_index)
                result.append(fund_index)
            continue
        beijing = text.startswith(('43', '82', '83', '87', '88', '89', '920'))
        expected = ('0', '2') if beijing else ('1',) if text.startswith('6') else ('0',)
        if (not re.fullmatch(r"(?:[03468][0-9]{5}|920[0-9]{3})", text)
                or text.startswith(('399', '899')) or (market is not None and market not in expected)):
            if rejected is not None:
                rejected.append(original)
        elif text in BSE_2025_SWITCHED_CODES:
            if legacy is not None:
                legacy.append(original)
        elif text not in seen:
            seen.add(text)
            result.append(text)
    return result


def fund_index_tdx_roots(block_paths):
    from JohnsonUtil import commonTips as cct

    roots = []
    for filename in block_paths:
        block_dir = Path(filename).parent
        if block_dir.name.lower() == 'blocknew' and block_dir.parent.name.lower() == 't0002':
            roots.append(block_dir.parent.parent)
    roots.extend(Path(root) for root in cct.get_all_valid_tdx_dirs())
    return tuple(dict.fromkeys(roots))


@lru_cache(maxsize=9)
def _read_tdx_name_cache(path, mtime_ns, size):
    # TDX 客户端的市场证券名录。缓存键包含文件签名，客户端更新后自动重读。
    header_size, record_size = 50, 314
    data = path.read_bytes()
    if len(data) != size or size < header_size or (size - header_size) % record_size:
        return {}
    names = {}
    for offset in range(header_size, size, record_size):
        code = data[offset:offset + 6]
        if code.isdigit():
            name = data[offset + 23:offset + 39].split(b'\0', 1)[0].decode('gbk', errors='ignore').strip()
            if name:
                names[code.decode('ascii')] = name
    return names


def fund_index_names(codes, roots):
    names = {}
    for market in _TDX_MARKETS:
        missing = {code[1:] for code in codes if code[0] == market}
        for root in roots:
            if not missing:
                break
            path = root / 'T0002' / 'hq_cache' / f'{_TDX_MARKETS[market]}m.tnf'
            try:
                stat = path.stat()
                directory = _read_tdx_name_cache(path, stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
            found = missing.intersection(directory)
            names.update((market + code, directory[code]) for code in found)
            missing.difference_update(found)
    return names


def fill_fund_index_daily(rows, roots, target_day, *, after_close=False, allow_older=False):
    """用本地 TDX 日线补充参考行情，休市预览可保留较早的实际交易日。"""
    if not target_day:
        return rows
    from ats.tdx_realtime_fetcher import is_fund_or_etf
    from system_linkage_quotes import normalize_trade_date

    target = int(target_day.replace('-', ''))
    result = []
    for row in rows:
        if (reference_is_current(row, target_day, after_close=after_close)
                and (not allow_older or row.get('source') != FUND_INDEX_TIMELINE_SOURCE)):
            result.append(row)
            continue
        market, code = _TDX_MARKETS[row['code'][0]], row['code'][1:]
        symbol = f'{market}{code}'
        scale = 1000 if is_fund_or_etf(code) else 100
        best_day = _reference_date(row) if allow_older else ''
        for root in roots:
            path = root / 'Vipdoc' / market / 'lday' / f'{symbol}.day'
            try:
                with path.open('rb') as stream:
                    size = stream.seek(0, 2)
                    if size < _TDX_DAY_ROW.size or size % _TDX_DAY_ROW.size:
                        continue
                    stream.seek(max(0, size - 3 * _TDX_DAY_ROW.size))
                    data = stream.read(3 * _TDX_DAY_ROW.size)
            except OSError:
                continue
            if len(data) % _TDX_DAY_ROW.size:
                continue
            records = list(_TDX_DAY_ROW.iter_unpack(data))
            for index in range(len(records) - 1, -1, -1):
                stamp, opening, high, low, close, amount, _, _ = records[index]
                if stamp > target or (not allow_older and stamp != target):
                    continue
                day = normalize_trade_date(stamp)
                if not day or day < best_day or (day == best_day and day != target_day):
                    continue
                previous = records[index - 1][4] / scale if index and records[index - 1][0] < stamp else None
                quote = dict(open=opening / scale, high=high / scale, low=low / scale, close=close / scale,
                             amount=amount if math.isfinite(amount) and amount >= 0 else None, last_close=previous)
                reference = _reference_row(row, quote, day, '本地日线')
                if reference is not row:
                    row, best_day = reference, day
                    break
            if best_day == target_day and row.get('source') == '本地日线':
                break
        result.append(row)
    return result


def fill_fund_index_timelines(rows, roots, now, previous_day, fetch_timeline, *, cancelled, after_close=False,
                              refresh=False):
    """Use dated TDX minute prices for display while full quotes are unavailable."""
    from ats.tdx_realtime_fetcher import is_fund_or_etf
    from system_linkage_quotes import quote_row_time

    today = now.date().isoformat()
    minute = now.hour * 60 + now.minute
    completed = min(120, max(0, minute - 570)) + min(120, max(0, minute - 780))

    def read_timeline(code, day):
        try:
            return fetch_timeline(code, day) or []
        except Exception as exc:
            logger.debug('读取 %s %s TDX 分时失败: %s', code, day, exc)
            return []

    result = []
    for row in rows:
        if cancelled():
            return rows
        refresh_timeline = after_close and refresh and row.get('source') == FUND_INDEX_TIMELINE_SOURCE
        if after_close and not refresh_timeline and reference_is_current(row, today, after_close=True):
            result.append(row)
            continue
        code = row['code']
        day, prior_tick = quote_row_time(row)
        previous = _positive(row, 'lastp1d') if day == today else None
        daily = None
        if day == previous_day and row.get('source') == '本地日线':
            previous = _positive(row, 'price')
        if previous is None and previous_day:
            daily = fill_fund_index_daily([dict(code=code)], roots, previous_day)[0]
            previous = _positive(daily, 'price')
        samples = read_timeline(code, today)[:completed] if completed else []
        prices = [(i, price) for i, sample in enumerate(samples) if (price := _positive(sample, 'price'))]
        if not prices:
            result.append({**row, **daily} if daily and 'price' in daily and 'price' not in row else row)
            continue

        index, price = prices[-1]
        start = datetime.combine(now.date(), time(9, 31) if index < 120 else time(13, 1))
        tick = start + timedelta(minutes=index if index < 120 else index - 120)
        if day == today and prior_tick is not None and (prior_tick > tick or (prior_tick == tick and not refresh_timeline)):
            result.append(row)
            continue

        # PyTDX decodes all historical minute prices with two decimal places.
        # Exchange-traded funds use a three-decimal price on this endpoint.
        price_scale = 10 if is_fund_or_etf(code[1:]) else 1
        price /= price_scale
        if previous is None and previous_day and not cancelled():
            previous_samples = read_timeline(code, previous_day)
            if len(previous_samples) == 240:
                raw_close = _positive(previous_samples[-1], 'price')
                if raw_close is not None:
                    previous = raw_close / price_scale
        volume = [sample.get('vol') for sample in samples[:index + 1]]
        total_volume = sum(volume) if all(isinstance(v, Real) and math.isfinite(v) and v >= 0 for v in volume) else None
        reference = {key: value for key, value in row.items()
                     if key not in ('open', 'low', 'high', 'amount', 'ticktime', 'source_display',
                                    '_quote_ts', '_expires_at')}
        reference.update(_display_quote((None, None, None, previous, price), precision=3))
        reference.update(source=FUND_INDEX_TIMELINE_SOURCE, freshness='参考', trade_date=today,
                         ticktime=tick.isoformat(sep=' '), vol=total_volume, volume=total_volume)
        result.append(reference)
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


def _quote_name(row):
    value = row.get('name')
    return value.strip() if isinstance(value, str) else ''


def _quote_fields(row, source, *, require_previous=True):
    op = _positive(row, 'open')
    low = _positive(row, 'low')
    high = _positive(row, 'high')
    previous = _positive(row, 'last_close', 'lastp1d', 'pre_close', 'lastp')
    price = _positive(row, *('price', 'trade', 'now', 'close') if source.startswith('TDX')
                      else ('trade', 'price', 'now', 'close'))
    if None in (op, low, high, price) or (require_previous and previous is None):
        return None
    if low > high or op < low - 0.001 or op > high + 0.001 or price < low - 0.001 or price > high + 0.001:
        return None
    return op, low, high, previous, price


def _reference_date(row):
    from system_linkage_quotes import normalize_trade_date

    for key in ('dt', 'trade_date', 'date', 'datetime', 'ticktime'):
        day = normalize_trade_date(row.get(key))
        if day:
            return day
    return ''


def _read_local_daily(code, count):
    from JohnsonUtil import commonTips as cct
    from JSONData import tdx_data_Day as tdd
    symbol = cct.code_to_symbol(code)
    if not symbol:
        return None
    path = Path(tdd.basedir) / 'Vipdoc' / symbol[:2] / 'lday' / f'{symbol}.day'
    try:
        return tdd.read_tdx_day_fast(path, count)
    except FileNotFoundError:
        return tdd.get_tdx_Exp_day_to_df(code, dl=count, fastohlc=True)


def _local_daily_quote(code, today):
    from system_linkage_quotes import normalize_trade_date

    bars = _read_local_daily(code, 3)
    if bars is None or bars.empty:
        return None

    valid = {}
    for date, row in bars.iterrows():
        day = normalize_trade_date(date)
        if day and day <= today and _quote_fields(row, '本地日线', require_previous=False) is not None:
            valid[day] = row
    if not valid:
        return None
    days = sorted(valid)
    day, row = days[-1], valid[days[-1]]
    previous = valid[days[-2]].get('close') if len(days) > 1 else None
    return dict(row, trade_date=day, last_close=previous)


def _reference_row(row, quote, day, source):
    fields = _quote_fields(quote, source, require_previous=False)
    if fields is None:
        return row
    # IPC 指标与报价同源。改用其他日期或来源的报价时只保留静态身份。
    result = dict(quote) if source == 'IPC参考' else {
        key: row[key] for key in ('sector', 'category', 'industry', 'concept') if key in row
    }
    result.update(code=row['code'], name=_quote_name(row) or _quote_name(quote), source=source,
                  trade_date=day or '未知', freshness='参考' if day else '日期未知')
    if source == 'TDX参考' and quote.get('ticktime'):
        result['ticktime'] = quote['ticktime']
    result.update(_display_quote(fields, precision=3 if len(row['code']) == 7 else 2))
    if len(row['code']) == 7:
        result.update(vol=quote.get('vol'), volume=quote.get('vol'), amount=quote.get('amount'))
    return result


def _display_quote(fields, *, precision=2):
    # 保留 IPC 生成的 nhigh / nlow，仅刷新原始报价字段。
    opening, low, high, previous, price = (
        round(value, precision) if value is not None else None for value in fields
    )
    pct = (price / previous - 1) * 100 if previous else None
    return dict(open=opening, low=low, high=high, close=price,
                last_close=previous, lastp1d=previous, price=price, now=price, trade=price, pct=pct, percent=pct)


def reference_watchlist(codes, frame, now, *, load_daily=True, ipc_cache=None):
    """只读初始化参考数据，逐只保留已知的报价交易日。"""
    from system_linkage_quotes import frame_quote_row, quote_row_time

    today = now.date().isoformat()
    rows = []
    for code in codes:
        ipc = frame_quote_row(frame, code)
        if ipc is None and ipc_cache and len(code) == 6:
            ipc = ipc_cache.get(code) or ipc_cache.get(code.zfill(6))
        row = dict(code=code, name=_quote_name(ipc) if ipc is not None else '',
                   freshness='待行情')
        ipc_day, tick = quote_row_time(ipc) if ipc is not None else ('', None)
        if tick and tick.date().isoformat() != ipc_day:
            ipc_day = ''
        if ipc_day and ipc_day <= today:
            row = _reference_row(row, ipc, ipc_day, 'IPC参考')
            if row.get('source') == 'IPC参考':
                row['ticktime'] = tick.isoformat(sep=' ') if tick else None
        rows.append(row)
    return fill_reference_daily(rows, now) if load_daily else rows


def reference_is_current(row, target_day, *, after_close=False):
    if not target_day or row.get('trade_date') != target_day:
        return False
    if not after_close or row.get('source') == '本地日线' or row.get('freshness') == '实时':
        return True
    from system_linkage_quotes import quote_row_time

    _, tick = quote_row_time(row)
    return tick is not None and tick.time() >= time(14, 59, 30)


def fill_reference_daily(rows, now, *, target_day=None, after_close=False):
    today = now.date().isoformat()
    result = []
    for row in rows:
        if not reference_is_current(row, target_day or today, after_close=after_close):
            code = row['code']
            try:
                daily = _local_daily_quote(code, today)
            except (OSError, TypeError, ValueError) as exc:
                logger.debug('读取 %s 本地日线失败: %s', code, exc)
                daily = None
            if daily and (daily['trade_date'] > _reference_date(row)
                          or (after_close and daily['trade_date'] == target_day == row.get('trade_date'))):
                row = _reference_row(row, daily, daily['trade_date'], '本地日线')
        result.append(row)
    return result


def merge_reference_quotes(rows, quotes, now, *, frame=None, ipc_cache=None, require_date=False):
    """以 TDX 报价合并同日 IPC 指标；无日期时仅借用同日 IPC 日期。"""
    today = now.date().isoformat()
    from system_linkage_quotes import frame_quote_row, quote_row_time

    by_code = {str(q.get('code', '')).strip().zfill(6): q for q in quotes}
    for index, row in enumerate(rows):
        quote = by_code.get(row['code'])
        if quote is None:
            continue
        prior_day, prior_tick = quote_row_time(row)
        ipc = frame_quote_row(frame, row['code'])
        if ipc is None and ipc_cache and len(row['code']) == 6:
            ipc = ipc_cache.get(row['code'])
        if ipc is None and row.get('source') == 'IPC参考':
            ipc = row
        ipc_day, ipc_tick = quote_row_time(ipc) if ipc is not None else ('', None)
        if not ipc_day or ipc_day > today or (ipc_tick and ipc_tick.date().isoformat() != ipc_day):
            ipc, ipc_day, ipc_tick = None, '', None
        day = _reference_date(quote)
        tick = _tdx_quote_time(quote, now)
        receipt = getattr(quote, 'received_ts', None)
        if not day and tick is not None:
            source_ts = getattr(quote, 'source_ts', 0)
            if receipt is not None and source_ts and source_ts != receipt:
                day = tick.date().isoformat()
            elif ipc_day == today and receipt is not None:
                try:
                    receipt_day = datetime.fromtimestamp(float(receipt)).date().isoformat()
                except (TypeError, ValueError, OverflowError, OSError):
                    receipt_day = ''
                if (receipt_day == today and tick.date().isoformat() == today
                        and tick <= now + timedelta(seconds=30)):
                    day = ipc_day
        if require_date and not day:
            continue
        if tick is not None and (day and tick.date().isoformat() != day or tick > now + timedelta(seconds=30)):
            continue
        if tick is not None:
            ticktime = tick.isoformat(sep=' ') if day else tick.time().isoformat()
            quote = dict(quote, ticktime=ticktime)
        newer_tick = (day == prior_day and row.get('source') != '本地日线'
                      and tick is not None and (prior_tick is None or tick > prior_tick))
        if day and day <= today and day == ipc_day and ipc is not None:
            fields = _quote_fields(quote, 'TDX')
            if fields is not None:
                merged = dict(ipc)
                merged.update(_display_quote(fields, precision=3 if len(row['code']) == 7 else 2))
                merged.update(code=row['code'], name=_quote_name(ipc) or _quote_name(row),
                              source='TDX参考', source_display='TDX+IPC参考', trade_date=day,
                              freshness='参考', ticktime=quote.get('ticktime'),
                              indicator_time=ipc_tick.isoformat(sep=' ') if ipc_tick else None,
                              vol=quote.get('vol'), volume=quote.get('vol'), amount=quote.get('amount'))
                rows[index] = merged
                continue
        if day <= today and ('price' not in row or day > prior_day or (day and newer_tick)):
            rows[index] = _reference_row(row, quote, day, 'TDX参考')
    return rows


def _tdx_quote_time(quote, now):
    """Prefer source time; a response receipt alone cannot establish a live tick."""
    try:
        stamp = float(getattr(quote, 'source_ts', 0))
        receipt = getattr(quote, 'received_ts', None)
        day = _reference_date(quote)
        if receipt is not None and stamp == receipt:
            from ats.tdx_realtime_fetcher import _quote_source_ts

            stamp = _quote_source_ts(quote, 0)
        if not stamp:
            captured = datetime.fromtimestamp(receipt) if receipt is not None else now
            date = datetime.fromisoformat(day).date() if day else captured.date()
            raw_clock = str(quote.get('servertime', '')).strip()
            try:
                clock = time.fromisoformat('0' + raw_clock if raw_clock[1:2] == ':' else raw_clock)
            except ValueError:
                # pytdx assumes eight digits; nine-digit ETF clocks have an extra
                # fractional digit, not a literal HHMMSSmmm timestamp.
                raw = quote.get('reversed_bytes0')
                digits = str(raw) if isinstance(raw, int) else ''
                if len(digits) != 9 or not digits.isdigit():
                    return None
                hour, minute = int(digits[:2]), int(digits[2:4])
                if hour > 23:
                    return None
                fraction = digits[4:] if minute < 60 else digits[2:]
                unit = 60_000_000 if minute < 60 else 3_600_000_000
                micros = (int(fraction) * unit + 10 ** len(fraction) // 2) // 10 ** len(fraction)
                base = datetime.combine(date, time(hour, minute if minute < 60 else 0))
                return base + timedelta(microseconds=micros)
            if clock.tzinfo is not None:
                return None
            return datetime.combine(date, clock)
        captured = datetime.fromtimestamp(stamp)
        if not day or captured.date().isoformat() == day:
            return captured
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def merge_tdx_quote_snapshots(codes, previous, incoming, now):
    """Keep each last usable TDX quote until a valid, non-older quote arrives."""
    targets = set(codes)
    merged = {}
    for quote in previous:
        code = str(quote.get('code', '')).strip().zfill(6)
        if code in targets:
            merged[code] = quote
    for quote in incoming:
        code = str(quote.get('code', '')).strip().zfill(6)
        if code not in targets:
            continue
        old = merged.get(code)
        if old is None:
            merged[code] = quote
            continue
        new_tick = _tdx_quote_time(quote, now)
        old_tick = _tdx_quote_time(old, now)
        old_valid = (_quote_fields(old, 'TDX') is not None and old_tick is not None
                     and old_tick <= now + timedelta(seconds=30))
        if (_quote_fields(quote, 'TDX') is not None and new_tick is not None
                and new_tick <= now + timedelta(seconds=30)
                and (not old_valid or new_tick >= old_tick)):
            merged[code] = quote
    return [merged[code] for code in codes if code in merged]


def quote_session(tick):
    clock = tick.hour * 10000 + tick.minute * 100 + tick.second
    return 1 if 93000 <= clock <= 113030 else 2 if 125930 <= clock <= 150000 else 0


def watchlist_quote_is_fresh(row, now, max_age, monotonic_now):
    """同交易日内只要已有有效时间戳（未远超当前未来时间），均视为持续有效，不再因未更新而过期。"""
    stamp = row.get('_quote_ts')
    return (stamp is not None and (stamp - now.timestamp()) <= 30
            and row.get('trade_date') == now.date().isoformat())


def _strategy_codes(frame, expression):
    engine = _WatchlistQueryEngine()
    if not engine._preprocess_query(expression):
        raise ValueError('策略没有有效条件')
    matched = engine.execute(frame.copy(), expression)
    if engine.last_error:
        raise ValueError(engine.last_error)
    if not isinstance(matched, pd.DataFrame):
        raise ValueError("策略没有返回股票表格")
    ids = matched['code'] if 'code' in matched.columns else matched.index
    return {str(code).strip().zfill(6) for code in ids}


class _WatchlistQueryEngine(PandasQueryEngine):
    def _wrap_result(self, df, result):
        if isinstance(result, pd.DataFrame) or pd.api.types.is_bool(result):
            return super()._wrap_result(df, result)
        if isinstance(result, pd.Series) and len(result) == len(df) and result.dtype == bool:
            return super()._wrap_result(df, result)
        raise ValueError('策略必须返回布尔条件或股票表格')

    def _extract_result(self, df, context):
        result = context.get('result')
        return self._wrap_result(df, context.get('signal') if result is None else result)


@dataclass
class StrategyEvaluation:
    matches: set = field(default_factory=set)
    reference_matches: set = field(default_factory=set)
    issues: dict = field(default_factory=dict)
    bases: dict = field(default_factory=dict)
    dependencies: object = None


def _watchlist_codes(frame):
    codes = frame['code'] if 'code' in frame.columns else frame.index
    return pd.Index(codes.astype(str).str.strip().str.zfill(6), name='watchlist_code')


def evaluate_watchlist(rows, frame, expression, *, live_only=False, now=None, max_quote_age=120):
    """以表格实际显示的行情字段计算策略，诊断时复用同一批输入。"""
    from system_linkage_quotes import normalize_trade_date, quote_row_time

    evaluation = StrategyEvaluation()
    try:
        expression_tree = ast.parse(expression, mode='eval')
        dependencies = {node.id for node in ast.walk(expression_tree) if isinstance(node, ast.Name)}
        evaluation.dependencies = dependencies
    except SyntaxError:
        dependencies = set()
    buckets = {}
    reference_codes = set()
    for row in rows:
        freshness = row.get('freshness')
        price = row.get('price')
        has_price = isinstance(price, Real) and math.isfinite(price) and price > 0
        if freshness not in ('实时', '参考', '日期未知', '已过期') or not has_price:
            evaluation.issues[row['code']] = '报价日期或行情未就绪'
            continue
        if freshness != '实时':
            reference_codes.add(row['code'])
        # 只要有数据就执行策略过滤；无更新时沿用旧数据，不以过期标志阻断评估与过滤。
        use_ipc = expression != DEFAULT_EXPRESSION and frame is not None and not frame.empty
        buckets.setdefault((use_ipc, row.get('trade_date', '')), []).append(row)
    dates = None
    if frame is not None and not frame.empty and any(use_ipc for use_ipc, _ in buckets):
        dates = pd.Series('', index=frame.index)
        parsed_dates = {}

        def parse_date(value):
            key = (type(value), str(value))
            if key not in parsed_dates:
                parsed_dates[key] = normalize_trade_date(value)
            return parsed_dates[key]

        for key in ('trade_date', 'dt', 'date', 'datetime', 'ticktime'):
            if key in frame.columns:
                missing = dates.eq('')
                if not missing.any():
                    break
                dates.loc[missing] = frame.loc[missing, key].map(parse_date)
    for (use_ipc, day), group in buckets.items():
        selected = pd.DataFrame(group).set_index('code', drop=False)
        selected.index.name = 'watchlist_code'
        basis = selected
        if use_ipc and dates is not None:
            peers = frame.loc[dates.eq(day)].copy(deep=False)
            peers.index = _watchlist_codes(peers)
            # 同日的其他股票均保留参与横截面计算（含未刷新沿用旧数据的股票），选中标的以展示快照为准。
            peers = peers.loc[~peers.index.isin(selected.index)]
            if not peers.empty:
                basis = pd.concat((peers, selected), sort=False)
                if 'code' not in peers.columns:
                    basis['code'] = basis.index
        evaluation.bases.update((row['code'], basis) for row in group)
        fields = sorted(dependencies.intersection(
            set(basis.columns) | {
                'nhigh', 'nlow', 'tdx_main_wave', 'tdx_velocity_pct',
                'tdx_vwap', 'tdx_vwap3', 'tdx_vwap5', 'tdx_vwap10',
                'tdx_last_high', 'tdx_open_high', 'tdx_break_cnt',
                'tdx_sprint_score', 'tdx_pressure_gap', 'tdx_3v_resist',
                'tdx_exit_warn',
            }
        ))
        rows_with_missing_fields = set()
        for row in group:
            missing = [key for key in fields
                       if pd.api.types.is_scalar(row.get(key)) and pd.isna(row.get(key))]
            if missing:
                evaluation.issues[row['code']] = '缺失策略字段 ' + ', '.join(missing)
                rows_with_missing_fields.add(row['code'])
        if all(row['code'] in rows_with_missing_fields for row in group):
            continue
        try:
            allowed = _strategy_codes(basis, expression)
        except ValueError as exc:
            evaluation.issues.update((row['code'], str(exc)) for row in group)
            continue
        for row in group:
            code = row['code']
            if code not in allowed or code in rows_with_missing_fields:
                continue
            if code in reference_codes:
                evaluation.reference_matches.add(code)
            if code not in evaluation.issues:
                evaluation.matches.add(code)
    return evaluation


def filter_reference_watchlist(rows, frame, expression):
    if not expression:
        return rows, ''
    evaluation = evaluate_watchlist(rows, frame, expression)
    filtered = [row for row in rows if row['code'] in evaluation.matches]
    status = f'参考策略命中 {len(filtered)} 只'
    if evaluation.issues:
        status += f' · {len(evaluation.issues)} 只待策略数据'
    return filtered, status


def diagnose_watchlist_row(row, expression, evaluation):
    from stock_logic_utils import extract_columns

    code = row['code']
    basis = evaluation.bases.get(code)
    issue = evaluation.issues.get(code, '')
    report = dict(name='自选监控策略', expr=expression, ok=code in evaluation.matches,
                  full_data=row, sub_conditions=[], pending=bool(issue))
    is_script = any(line.strip().startswith(('result =', 'signal =', 'import ', 'from '))
                    for line in expression.splitlines())
    if not is_script:
        if basis is None:
            basis = pd.DataFrame([row]).set_index('code', drop=False)
        engine = PandasQueryEngine()
        for condition in engine.split_sub_conditions(engine._preprocess_query(expression)):
            values = {field: row[field] for field in extract_columns(condition) if field in row}
            try:
                passed = code in _strategy_codes(basis, condition)
            except ValueError:
                continue
            report['sub_conditions'].append(dict(condition=condition, ok=passed, values=values))
    if not issue and report['sub_conditions'] and all(item['ok'] for item in report['sub_conditions']):
        report['ok'] = True
        report['pending'] = False
    return [report], issue


def live_watchlist(codes, quotes, frame, frame_age, now, market_active, max_quote_age=120, ipc_cache=None):
    """收集全部有效实时报价，每只股票优先使用当前 TDX 行情并深度整合 IPC 宽表指标。"""
    from system_linkage_quotes import frame_quote_row, quote_row_time

    if not market_active:
        return [], len(codes)

    today = now.date().isoformat()

    # 1. 索引 TDX 实时 Quotes：双向支持 6 位纯代码与 7 位市场代码
    by_code = {}
    for q in quotes:
        raw_c = str(q.get('code', '')).strip()
        if raw_c:
            by_code[raw_c] = q
            if len(raw_c) == 6:
                by_code[raw_c.zfill(6)] = q
            elif len(raw_c) == 7:
                by_code[raw_c[1:].zfill(6)] = q

    rows = []
    unavailable = 0
    for code in codes:
        nonstock = len(code) == 7
        ipc = frame_quote_row(frame, code)
        if ipc is None and ipc_cache and not nonstock:
            ipc = ipc_cache.get(code) or ipc_cache.get(code[-6:])

        ipc_time = None
        source_date = ""
        tick_ipc = None
        if ipc is not None:
            source_date, tick_ipc = quote_row_time(ipc)
            if source_date == today and (tick_ipc is None or tick_ipc.date().isoformat() == today):
                if _quote_fields(ipc, 'IPC') is not None:
                    ipc_time = tick_ipc or datetime.combine(now.date(), time(9, 30))
        ipc_today_valid = bool(ipc is not None and source_date == today
                               and (tick_ipc is None or tick_ipc.date().isoformat() == today))

        # 2. 匹配 TDX 实时行情：支持 7 位 ETF/指数与 6 位股票互查
        q = by_code.get(code)
        if q is None:
            if len(code) == 7:
                q = by_code.get(code[1:]) or by_code.get(code[-6:])
            elif len(code) == 6:
                for prefix in ('0', '1', '2'):
                    if prefix + code in by_code:
                        q = by_code[prefix + code]
                        break

        tick = _tdx_quote_time(q, now) if q is not None and market_active else None
        fields = None
        tdx_day = _reference_date(q) if q is not None else ''
        source_ts = getattr(q, 'source_ts', 0) if q is not None else 0
        receipt_ts = getattr(q, 'received_ts', None) if q is not None else None
        dated_tdx = bool(tdx_day == today or (not tdx_day and source_ts
                                               and (receipt_ts is None or source_ts != receipt_ts)))
        undated_but_reasonable = bool(
            not tdx_day and ipc_today_valid
            and (tick_ipc is None or tick is None or (tick_ipc - tick).total_seconds() <= max_quote_age)
        )
        # 同日有效实时报价永远保留，不再因超过 120s 未成交或跨午休时段而被判无效。
        if (tick is not None and tick.date() == now.date()
                and (tick - now).total_seconds() <= 30
                and (nonstock or dated_tdx or undated_but_reasonable)):
            fields = _quote_fields(q, 'TDX')
        source = 'TDX'
        if fields is None and ipc_time is not None:
            tick, fields, source = ipc_time, _quote_fields(ipc, 'IPC'), 'IPC'
        if fields is None or tick is None:
            unavailable += 1
            continue

        # 3. 核心数据融合与 Col 保护：
        # - 只要 IPC 是今日有效数据即保留全量指标，未更新时沿用旧数据，不标记为过期
        indicator_tick = tick_ipc if tick_ipc is not None and tick_ipc.date().isoformat() == today else None
        result = dict(ipc) if ipc_today_valid else {}

        result['name'] = (_quote_name(ipc) if ipc is not None else '') or (_quote_name(q) if q is not None else '')
        if source == 'TDX':
            result.update(vol=q.get('vol'), volume=q.get('vol'), amount=q.get('amount'),
                          indicator_time=ipc_time.isoformat(sep=' ') if ipc_time else (indicator_tick.isoformat(sep=' ') if indicator_tick else None))
        if nonstock:
            result['volume'] = result.get('vol')

        # 🛡️ 实时数据的 col 保护，数据优先 (TDX 实时行情优先覆盖 open/high/low/close/price/pct/last_close/lastp1d)
        display = _display_quote(fields, precision=3 if nonstock else 2)
        if source == 'TDX' and ipc_today_valid:
            static = {'code', 'name', 'dt', 'date', 'trade_date', 'ticktime', 'source', 'source_display', 'freshness',
                      'vol', 'volume', 'amount', 'indicator_time', 'sector', 'category', 'industry', 'concept'}
            result['_indicator_fields'] = set(result).difference(display, static)
            result['_indicator_ts'] = indicator_tick.timestamp() if indicator_tick else 0.0
            result['_indicator_stale'] = False
        result.update(display)

        source_display = 'TDX+IPC' if (source == 'TDX' and ipc_today_valid and not nonstock) else source
        result.update(code=code, source=source, source_display=source_display, trade_date=today, freshness='实时',
                      ticktime=tick.isoformat(sep=' '), _quote_ts=tick.timestamp())
        rows.append(result)
    rows.sort(key=lambda row: row['pct'] if row.get('pct') is not None else -999, reverse=True)
    return rows, unavailable


def _wave_context(bars, previous_day):
    from system_linkage_quotes import normalize_trade_date

    if bars is None or bars.empty or not {'close', 'high'}.issubset(bars.columns):
        return None
    dates = next((bars[name] for name in ('date', 'datetime') if name in bars.columns), bars.index)
    has_low = 'low' in bars.columns
    has_amt = 'amount' in bars.columns
    has_vol = 'vol' in bars.columns or 'volume' in bars.columns
    vol_col = 'vol' if 'vol' in bars.columns else 'volume'
    sessions = {}
    for idx_pos, (date, close, high) in enumerate(zip(dates, bars['close'], bars['high'])):
        day = normalize_trade_date(date)
        if not day or day > previous_day:
            continue
        low = bars['low'].iloc[idx_pos] if has_low else close
        amt = bars['amount'].iloc[idx_pos] if has_amt else 0.0
        vol = bars[vol_col].iloc[idx_pos] if has_vol else 0.0
        sessions[day] = (close, high, low, amt, vol)
    days = sorted(sessions)[-21:]
    if len(days) < 21 or days[-1] != previous_day:
        return None
    closes, highs, lows, amts, vols = zip(*(sessions[day] for day in days))
    if not all(isinstance(value, Real) and math.isfinite(value) and value > 0
               for value in (*closes, *highs)):
        return None
    lc = float(closes[-1])
    lh = float(highs[-1])
    ll = float(lows[-1]) if (isinstance(lows[-1], Real) and math.isfinite(lows[-1]) and lows[-1] > 0) else lc
    # 自适应校验 amount / vol 单位（手 vs 股）
    def _norm_av(k_cnt):
        sa = sum(float(x) for x in amts[-k_cnt:] if isinstance(x, Real) and math.isfinite(x) and x > 0)
        sv = sum(float(x) for x in vols[-k_cnt:] if isinstance(x, Real) and math.isfinite(x) and x > 0)
        if sa > 0 and sv > 0:
            r = sa / sv
            if lc * 0.25 <= r <= lc * 4.0:
                return sa, sv, r
            if lc * 0.25 <= r / 100.0 <= lc * 4.0:
                return sa, sv * 100.0, r / 100.0
        return 0.0, 0.0, float(sum(closes[-k_cnt:]) / k_cnt)

    p2_a, p2_v, _ = _norm_av(2)
    p4_a, p4_v, _ = _norm_av(4)
    p9_a, p9_v, _ = _norm_av(9)
    _, _, v3_prev = _norm_av(3)
    _, _, v5_prev = _norm_av(5)
    _, _, v10_prev = _norm_av(10)
    ret5d = (lc / float(closes[-6]) - 1.0) * 100.0 if closes[-6] > 0 else 0.0
    exhaustion_ok = bool(ret5d <= -3.0 or lc < v5_prev * 0.985 or lc < v3_prev * 0.985)
    return dict(
        ma5=sum(closes[-5:]) / 5, ma10=sum(closes[-10:]) / 10, ma20=sum(closes[-20:]) / 20,
        ret20d=(closes[-1] / closes[0] - 1) * 100,
        days_since_high=19 - highs[-20:].index(max(highs[-20:])),
        last_high=lh, last_low=ll,
        prev2_amt=p2_a, prev2_vol=p2_v,
        prev4_amt=p4_a, prev4_vol=p4_v,
        prev9_amt=p9_a, prev9_vol=p9_v,
        vwap_3d_prev=v3_prev, vwap_5d_prev=v5_prev, vwap_10d_prev=v10_prev,
        ret5d=ret5d, exhaustion_ok=exhaustion_ok,
    )


class WatchlistAnalytics:
    """TDX-only enrichment owned by the dialog's TDX worker."""

    def __init__(self):
        self.day = None
        self.history = {}
        self.segment_opens = {}
        self.samples = {}
        self.open_highs = {}
        self.retries = {}
        self.last_request = {}

    def update(self, rows, fetcher, mode, now, *, cancelled):
        from JohnsonUtil import commonTips as cct
        from ats.fusion.structure import MAIN_WAVE, classify
        from system_linkage_quotes import normalize_trade_date

        day = now.date().isoformat()
        if day != self.day:
            self.day = day
            self.history.clear()
            self.segment_opens.clear()
            self.samples.clear()
            self.open_highs.clear()
            self.retries.clear()
            self.last_request.clear()
        previous_day = normalize_trade_date(cct.get_last_trade_date(day))
        budget = 3
        monotonic_now = monotonic()
        # Give missing data on later stocks a chance if the shared connection is slow.
        target_rows = sorted(
            (row for row in rows if row.get('source') == 'TDX' or row.get('freshness') == '实时'),
            key=lambda row: (0 if row.get('source') == 'TDX' else 1, self.last_request.get(row['code'], 0)),
        )
        for row in target_rows:
            if cancelled():
                return
            code = row['code']
            is_tdx = (row.get('source') == 'TDX')
            context = self.history.get(code)
            ready = monotonic_now >= self.retries.get(code, -30) + 30
            try:
                if context is None and previous_day and ready:
                    context = _wave_context(_read_local_daily(code, 24), previous_day)
                    if context is None:
                        context = self._context_from_catcher_cache(code, day, previous_day)
                    if context is None and is_tdx and budget and hasattr(fetcher, 'fetch_kline_bars'):
                        budget -= 1
                        self.last_request[code] = monotonic()
                        daily = fetcher.fetch_kline_bars(code, 'day', count=24, source='tdx',
                                                        merge_today_snapshot=False)
                        context = _wave_context(daily, previous_day)
                    if context is not None:
                        self.history[code] = context
                    else:
                        self.retries[code] = monotonic_now
            except (OSError, TypeError, ValueError):
                logger.debug('读取 %s 主升浪日线失败', code, exc_info=True)
                self.retries[code] = monotonic_now
            if context is not None:
                row['tdx_main_wave'] = classify(context, row['price'], row['pct']) == MAIN_WAVE
            row['tdx_structure'] = ('待历史' if context is None else '主升浪' if row.get('tdx_main_wave') else '未形成')

            if is_tdx and fetcher is not None:
                try:
                    baseline, used_request = self._velocity_base(row, fetcher, mode, budget > 0)
                    budget -= int(used_request)
                except (OSError, TypeError, ValueError):
                    logger.debug('读取 %s 涨速基准失败', code, exc_info=True)
                    baseline = None
                if baseline is not None:
                    row['tdx_velocity_pct'] = round((row['price'] - baseline) / row['last_close'] * 100, 2)

            # 实时量价空间 × 3V/5V 压力防套牢赛马指标（零额外网络 IO，同时覆盖 TDX 与 IPC 实时行）
            self._enrich_sprint_metrics(row, context, now)

    @staticmethod
    def _context_from_catcher_cache(code, day, previous_day):
        """零 IO 从已加载的 CatcherAlignmentEngine 内存缓存读取 3V/5V/MA/昨低上下文。"""
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = getattr(CatcherAlignmentEngine, '_instance', None)
            if eng is None:
                return None
            c6 = str(code or '').strip().zfill(6)
            out = {}
            dpm = getattr(eng, '_v3_dpm', None)
            if dpm is not None and getattr(eng, '_v3_dpm_day', '') == day:
                src_d = str(getattr(dpm, 'source_last_date', '') or '')[:10]
                if not previous_day or (src_d and src_d >= previous_day):
                    idx = getattr(eng, '_v3_dpm_code_idx', {}).get(c6, -1)
                    if idx >= 0:
                        pc = float(dpm.prev_close[idx])
                        ph = float(dpm.prev_high[idx])
                        pl = float(dpm.prev_low[idx])
                        if math.isfinite(pc) and pc > 0:
                            out.update(
                                ma5=float(dpm.ma5_prev[idx]),
                                ma10=float(dpm.ma10_prev[idx]),
                                ma20=float(dpm.ma20_prev[idx]),
                                ret20d=0.0,
                                days_since_high=99,
                                last_high=ph if math.isfinite(ph) and ph > 0 else pc,
                                last_low=pl if math.isfinite(pl) and pl > 0 else pc,
                                prev2_amt=float(dpm.hist_pv_2[idx]),
                                prev2_vol=float(dpm.hist_vol_2[idx]),
                                prev4_amt=float(dpm.hist_pv_4[idx]),
                                prev4_vol=float(dpm.hist_vol_4[idx]),
                                prev9_amt=float(dpm.hist_pv_19[idx]) * (9.0 / 19.0) if float(dpm.hist_vol_19[idx]) > 0 else 0.0,
                                prev9_vol=float(dpm.hist_vol_19[idx]) * (9.0 / 19.0) if float(dpm.hist_vol_19[idx]) > 0 else 0.0,
                            )
            ex_ctx = getattr(eng, '_exhaustion_ctx', None)
            if ex_ctx is not None and getattr(eng, '_exhaustion_ctx_day', '') == day:
                src_d = str(getattr(ex_ctx, 'source_last_date', '') or '')[:10]
                if not previous_day or (src_d and src_d >= previous_day):
                    try:
                        ex_i = ex_ctx.codes.index(c6)
                    except ValueError:
                        ex_i = -1
                    if ex_i >= 0:
                        pc_e = float(ex_ctx.prev_close[ex_i])
                        if math.isfinite(pc_e) and pc_e > 0:
                            v3_e = float(ex_ctx.vwap_3d[ex_i])
                            v5_e = float(ex_ctx.vwap_5d[ex_i])
                            v10_e = float(ex_ctx.vwap_10d[ex_i])
                            r5_e = float(ex_ctx.ret5d[ex_i])
                            out.setdefault('ma5', pc_e)
                            out.setdefault('ma10', pc_e)
                            out.setdefault('ma20', pc_e)
                            out.setdefault('ret20d', 0.0)
                            out.setdefault('days_since_high', 99)
                            out.setdefault('last_high', float(ex_ctx.prev_high[ex_i]) if math.isfinite(float(ex_ctx.prev_high[ex_i])) else pc_e)
                            out.setdefault('last_low', float(ex_ctx.prev_low[ex_i]) if math.isfinite(float(ex_ctx.prev_low[ex_i])) else pc_e)
                            if math.isfinite(v3_e) and v3_e > 0:
                                out['vwap_3d_prev'] = v3_e
                            if math.isfinite(v5_e) and v5_e > 0:
                                out['vwap_5d_prev'] = v5_e
                            if math.isfinite(v10_e) and v10_e > 0:
                                out['vwap_10d_prev'] = v10_e
                            if math.isfinite(r5_e):
                                out['ret5d'] = r5_e
                            out['exhaustion_ok'] = bool(ex_ctx.exhaustion_ok[ex_i])
            if not out:
                return None
            out.setdefault('vwap_3d_prev', out.get('last_high', 0.0))
            out.setdefault('vwap_5d_prev', out.get('ma5', 0.0))
            out.setdefault('vwap_10d_prev', out.get('ma10', 0.0))
            out.setdefault('ret5d', 0.0)
            out.setdefault('exhaustion_ok', False)
            out.setdefault('prev2_amt', 0.0)
            out.setdefault('prev2_vol', 0.0)
            out.setdefault('prev4_amt', 0.0)
            out.setdefault('prev4_vol', 0.0)
            out.setdefault('prev9_amt', 0.0)
            out.setdefault('prev9_vol', 0.0)
            return out
        except Exception:
            return None

    def _enrich_sprint_metrics(self, row, context, now):
        code = row['code']
        px = float(row.get('price') or 0.0)
        op = float(row.get('open') or px)
        hi = float(row.get('high') or px)
        lc = float(row.get('last_close') or 0.0)
        if px <= 0 or lc <= 0:
            return
        # 自适应计算当日实时 VWAP（兼容 TDX vol 为手、amount 为元）
        amt = _positive(row, 'amount')
        vol = _positive(row, 'vol', 'volume')
        tdx_vwap = px
        today_shares = 0.0
        if amt is not None and vol is not None and vol > 0:
            ratio = amt / vol
            if px * 0.2 <= ratio <= px * 5.0:
                tdx_vwap = ratio
                today_shares = vol
            elif px * 0.2 <= ratio / 100.0 <= px * 5.0:
                tdx_vwap = ratio / 100.0
                today_shares = vol * 100.0
        row['tdx_vwap'] = round(tdx_vwap, 2)

        # 开盘初期高点 OH（09:35 前观测最高价，否则以 open 兜底）
        ts = row.get('_quote_ts')
        tick = datetime.fromtimestamp(ts) if isinstance(ts, Real) and ts > 0 else now
        prev_oh = self.open_highs.get(code, op)
        if tick.hour * 100 + tick.minute <= 935:
            prev_oh = max(prev_oh, px)
            self.open_highs[code] = prev_oh
        elif code not in self.open_highs:
            self.open_highs[code] = op
            prev_oh = op
        row['tdx_open_high'] = round(prev_oh, 2)

        lh = float(context.get('last_high') or lc) if context else lc
        ll = float(context.get('last_low') or 0.0) if context else 0.0
        row['tdx_last_high'] = round(lh, 2)

        v3 = float(context.get('vwap_3d_prev') or 0.0) if context else 0.0
        v5 = float(context.get('vwap_5d_prev') or 0.0) if context else 0.0
        v10 = float(context.get('vwap_10d_prev') or 0.0) if context else 0.0
        if context and amt and today_shares > 0:
            p2a, p2v = float(context.get('prev2_amt') or 0.0), float(context.get('prev2_vol') or 0.0)
            p4a, p4v = float(context.get('prev4_amt') or 0.0), float(context.get('prev4_vol') or 0.0)
            p9a, p9v = float(context.get('prev9_amt') or 0.0), float(context.get('prev9_vol') or 0.0)
            if p2v > 0:
                v3 = (p2a + amt) / (p2v + today_shares)
            if p4v > 0:
                v5 = (p4a + amt) / (p4v + today_shares)
            if p9v > 0:
                v10 = (p9a + amt) / (p9v + today_shares)
        row['tdx_vwap3'] = round(v3, 2) if v3 > 0 else None
        row['tdx_vwap5'] = round(v5, 2) if v5 > 0 else None
        row['tdx_vwap10'] = round(v10, 2) if v10 > 0 else None

        # 五重穿透计数：日V + 昨收 + 开高 + 昨高 + 3V
        b1 = px > tdx_vwap * 1.0005
        b2 = px > lc
        b3 = px > prev_oh and (tick.hour * 100 + tick.minute >= 933)
        b4 = px > lh
        b5 = v3 > 0 and px >= v3 * 1.003
        break_cnt = int(b1) + int(b2) + int(b3) + int(b4) + int(b5)
        row['tdx_break_cnt'] = break_cnt

        day_dd = (1.0 - px / hi) * 100.0 if hi > 0 else 0.0
        vel = float(row.get('tdx_velocity_pct') or 0.0)
        is_3v_resist = False
        if v3 > 0:
            dist_3v = (v3 / px - 1.0) * 100.0
            if (hi >= v3 * 0.992 and px < v3 * 1.002) or (0.0 <= dist_3v <= 1.8 and (day_dd >= 0.8 or vel <= 0.3)):
                is_3v_resist = True
        row['tdx_3v_resist'] = is_3v_resist

        # 计算上方最近压力空间%
        p_lbl, p_gap = '', None
        if is_3v_resist and v3 > 0:
            p_lbl, p_gap = '3V', (v3 / px - 1.0) * 100.0
        else:
            for lbl, pv in (('3V', v3), ('5V', v5), ('10V', v10)):
                if pv > px * 1.001:
                    p_lbl, p_gap = lbl, (pv / px - 1.0) * 100.0
                    break
        row['tdx_pressure_gap'] = round(p_gap, 2) if p_gap is not None else None

        # 次日不及预期出局检测（最高优先级覆盖普通观察/起跑标签）
        dp_now = (px / lc - 1.0) * 100.0
        is_break_low_exit = (
            (ll > 0 and px < ll * 0.998 and px < tdx_vwap)
            or (op > 0 and px < op * 0.990 and px < tdx_vwap * 0.995 and dp_now <= -1.2)
        )
        is_weak_open_exit = (
            op < lc * 0.996 and hi < lc
            and (px <= op * 1.001 or px < tdx_vwap * 0.9985)
            and (tick.hour * 100 + tick.minute >= 933)
        )
        row['tdx_exit_warn'] = bool(is_break_low_exit or is_weak_open_exit)

        # 赛马加速分 & 阶段标签
        ex_ok = bool(context.get('exhaustion_ok')) if context else False
        score = break_cnt * 15.0 + max(0.0, vel) * 6.0 + (10.0 if ex_ok else 0.0)
        if is_break_low_exit:
            stage = '🚨破昨低·止损'
        elif is_weak_open_exit:
            stage = '⚠️不及预期·出局'
        elif is_3v_resist:
            stage = '⚠️3V遇阻·禁追'
        elif b5 and day_dd <= 1.0:
            stage = f'🔥破3V·距{p_lbl}{p_gap:+.1f}%' if (p_lbl and p_gap is not None) else '🔥站稳3V'
        elif v5 > 0 and hi >= v5 * 0.992 and px < v5 * 1.003 and day_dd >= 1.2:
            stage = '⚠️5V遇阻'
        elif break_cnt >= 3 and b1 and b2:
            stage = f'⚡起跑{break_cnt}/5·距{p_lbl}{p_gap:+.1f}%' if (p_lbl and p_gap is not None) else f'⚡起跑{break_cnt}/5'
        elif row.get('tdx_main_wave'):
            stage = '🌊主升延续'
        else:
            stage = f'观察{break_cnt}/5'
        row['tdx_sprint_score'] = round(min(100.0, max(0.0, score)), 1)
        row['tdx_sprint_stage'] = stage

    def _velocity_base(self, row, fetcher, mode, allow_request):
        from ats.tdx_realtime_fetcher import get_trading_segment_info

        code, ts = row['code'], row['_quote_ts']
        tick = datetime.fromtimestamp(ts)
        session = quote_session(tick)
        samples = self.samples.get(code)
        if samples is None or samples[0] != session:
            samples = (session, deque(maxlen=90))
            self.samples[code] = samples
        history = samples[1]
        while history and ts - history[0][0] > 90:
            history.popleft()
        if not history or ts > history[-1][0]:
            history.append((ts, row['price']))
        if mode == '60s':
            ages = [(abs(ts - sample - 60), price) for sample, price in history if 45 <= ts - sample <= 90]
            return (min(ages, key=lambda pair: pair[0])[1] if ages else None), False
        if not mode:
            return None, False
        # 11:30 与 15:00 的端点仍属于各自的最后一个连续交易分段。
        segment_ts = ts
        if tick.time() >= time(15, 0) or (session == 1 and tick.time() >= time(11, 30)):
            edge = time(15, 0) if session == 2 else time(11, 30)
            segment_ts = datetime.combine(tick.date(), edge).timestamp() - 1
        key, _, start, end = get_trading_segment_info(segment_ts, mode)
        if key.startswith('09:30') or mode == 'day_open':
            return row['open'], False
        if not start <= ts <= end:
            return None, False
        cache_key = code, start
        if cache_key in self.segment_opens:
            return self.segment_opens[cache_key], False
        attempt = self.retries.get(cache_key, -30)
        if (not allow_request or ts < start + 300 or monotonic() < attempt + 30
                or not hasattr(fetcher, '_get_segment_open_from_tdx')):
            return None, False
        self.retries[cache_key] = monotonic()
        self.last_request[code] = self.retries[cache_key]
        baseline = fetcher._get_segment_open_from_tdx(code, start, end, ts, require_first_bar=True)
        if math.isfinite(baseline) and baseline > 0:
            self.segment_opens[cache_key] = baseline
            return baseline, True
        return None, True


def filter_watchlist(codes, quotes, frame, frame_age, now, market_active,
                     expression="", max_quote_age=120):
    if expression and (frame is None or frame.empty):
        raise ValueError("策略需要 IPC 行情，当前数据未就绪")
    skipped = 0
    if expression:
        from system_linkage_quotes import frame_quote_row, quote_row_time

        today = now.date().isoformat()
        ready_codes = []
        for code in codes:
            row = frame_quote_row(frame, code)
            if row is not None and _quote_fields(row, 'IPC') is not None:
                day, tick = quote_row_time(row)
                if not day or day == today or not market_active:
                    ready_codes.append(code)
        skipped = len(codes) - len(ready_codes)
        codes = ready_codes
    rows, missing = live_watchlist(codes, quotes, frame, frame_age, now, market_active, max_quote_age)
    evaluation = evaluate_watchlist(rows, frame, expression or DEFAULT_EXPRESSION, live_only=True)
    if expression and evaluation.issues:
        raise ValueError(next(iter(evaluation.issues.values())))
    return [row for row in rows if row['code'] in evaluation.matches], missing + skipped

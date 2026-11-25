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


def fill_fund_index_daily(rows, roots, target_day, *, after_close=False):
    """使用日期匹配的 TDX 日线补充休市参考行情。"""
    if not target_day:
        return rows
    from ats.tdx_realtime_fetcher import is_fund_or_etf

    target = int(target_day.replace('-', ''))
    result = []
    for row in rows:
        if reference_is_current(row, target_day, after_close=after_close):
            result.append(row)
            continue
        market, code = _TDX_MARKETS[row['code'][0]], row['code'][1:]
        symbol = f'{market}{code}'
        scale = 1000 if is_fund_or_etf(code) else 100
        for root in roots:
            path = root / 'Vipdoc' / market / 'lday' / f'{symbol}.day'
            try:
                with path.open('rb') as stream:
                    size = stream.seek(0, 2)
                    if size < _TDX_DAY_ROW.size or size % _TDX_DAY_ROW.size:
                        continue
                    stream.seek(max(0, size - 2 * _TDX_DAY_ROW.size))
                    data = stream.read(2 * _TDX_DAY_ROW.size)
            except OSError:
                continue
            if len(data) % _TDX_DAY_ROW.size:
                continue
            records = list(_TDX_DAY_ROW.iter_unpack(data))
            if not records or records[-1][0] != target:
                continue
            _, opening, high, low, close, amount, _, _ = records[-1]
            previous = records[0][4] / scale if len(records) == 2 and records[0][0] < target else None
            quote = dict(open=opening / scale, high=high / scale, low=low / scale, close=close / scale,
                         amount=amount if math.isfinite(amount) and amount >= 0 else None, last_close=previous)
            reference = _reference_row(row, quote, target_day, '本地日线')
            if reference is not row:
                row = reference
                break
        result.append(row)
    return result


def fill_fund_index_timelines(rows, roots, now, previous_day, fetch_timeline, *, cancelled):
    """Use dated TDX minute prices for display while full quotes are unavailable."""
    from ats.tdx_realtime_fetcher import is_fund_or_etf
    from system_linkage_quotes import quote_row_time

    today = now.date().isoformat()
    minute = now.hour * 60 + now.minute
    completed = min(120, max(0, minute - 570)) + min(120, max(0, minute - 780))
    result = []
    for row in rows:
        if cancelled():
            return rows
        code = row['code']
        day, prior_tick = quote_row_time(row)
        previous = _positive(row, 'lastp1d') if day == today else None
        daily = None
        if previous is None and previous_day:
            daily = fill_fund_index_daily([dict(code=code)], roots, previous_day)[0]
            previous = _positive(daily, 'price')
        samples = (fetch_timeline(code, today) or [])[:completed] if completed else []
        prices = [(i, price) for i, sample in enumerate(samples) if (price := _positive(sample, 'price'))]
        if not prices:
            result.append({**row, **daily} if daily and 'price' in daily and 'price' not in row else row)
            continue

        index, price = prices[-1]
        start = datetime.combine(now.date(), time(9, 31) if index < 120 else time(13, 1))
        tick = start + timedelta(minutes=index if index < 120 else index - 120)
        if day == today and prior_tick is not None and prior_tick >= tick:
            result.append(row)
            continue

        # PyTDX decodes all historical minute prices with two decimal places.
        # Exchange-traded funds use a three-decimal price on this endpoint.
        price_scale = 10 if is_fund_or_etf(code[1:]) else 1
        price /= price_scale
        if previous is None and previous_day:
            previous_samples = fetch_timeline(code, previous_day) or []
            if len(previous_samples) == 240:
                raw_close = _positive(previous_samples[-1], 'price')
                if raw_close is not None:
                    previous = raw_close / price_scale
        volume = [sample.get('vol') for sample in samples[:index + 1]]
        total_volume = sum(volume) if all(isinstance(v, Real) and math.isfinite(v) and v >= 0 for v in volume) else None
        reference = {key: value for key, value in row.items()
                     if key not in ('open', 'low', 'high', 'amount', 'ticktime')}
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
    if row.get('source') == FUND_INDEX_TIMELINE_SOURCE:
        return False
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


def merge_reference_quotes(rows, quotes, now, *, frame=None, ipc_cache=None):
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
    stamp = row.get('_quote_ts')
    deadline = row.get('_expires_at')
    return (stamp is not None and -30 <= now.timestamp() - stamp <= max_age
            and (deadline is None or monotonic_now <= deadline)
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
        unknown_tdx_reference = freshness == '日期未知' and row.get('source') == 'TDX参考'
        if freshness not in ('实时', '参考', '已过期') and not unknown_tdx_reference:
            evaluation.issues[row['code']] = '报价日期或行情未就绪'
            continue
        if unknown_tdx_reference:
            reference_codes.add(row['code'])
        if live_only and freshness != '实时':
            evaluation.issues[row['code']] = '实时报价已过期' if freshness == '已过期' else '连续交易时段等待有效实时行情'
            reference_codes.add(row['code'])
        if (live_only and row.get('_indicator_stale')
                and dependencies.intersection(row.get('_indicator_fields', ()))):
            evaluation.issues[row['code']] = 'IPC 策略字段已过期'
            reference_codes.add(row['code'])
        # 默认策略只比较当前行，诊断也可以直接复用同一批自选行情。
        use_ipc = expression != DEFAULT_EXPRESSION and (
            freshness == '实时' or row['source'] == 'IPC参考' or row.get('source_display') == 'TDX+IPC参考')
        buckets.setdefault((use_ipc, row['trade_date']), []).append(row)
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
            if live_only and now is not None and not peers.empty:
                if 'ticktime' not in peers.columns:
                    peers = peers.iloc[:0]
                else:
                    session = quote_session(now)
                    times = {}

                    def is_fresh(value):
                        key = str(value)
                        if key not in times:
                            _, tick = quote_row_time({'dt': day, 'ticktime': value})
                            times[key] = (tick is not None and tick.date() == now.date()
                                          and quote_session(tick) == session
                                          and -30 <= (now - tick).total_seconds() <= max_quote_age)
                        return times[key]

                    peers = peers.loc[peers['ticktime'].map(is_fresh)]
            peers.index = _watchlist_codes(peers)
            # 同日的其他股票仍可参与横截面计算，选中标的整行以展示快照为准。
            peers = peers.loc[~peers.index.isin(selected.index)]
            if not peers.empty:
                basis = pd.concat((peers, selected), sort=False)
                if 'code' not in peers.columns:
                    basis['code'] = basis.index
        evaluation.bases.update((row['code'], basis) for row in group)
        fields = sorted(dependencies.intersection(
            set(basis.columns) | {'nhigh', 'nlow', 'tdx_main_wave', 'tdx_velocity_pct'}))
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
            elif code not in evaluation.issues:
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
    from system_linkage_quotes import frame_quote_row, quote_row_status, quote_row_time

    today = now.date().isoformat()
    session = quote_session(now)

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
            if not (source_date and source_date != today):
                if 0 <= frame_age <= max_quote_age and quote_row_status(ipc, today, market_active, 0, now=now, max_age_seconds=max_quote_age) == 'ready':
                    if tick_ipc is not None and quote_session(tick_ipc) == session and _quote_fields(ipc, 'IPC') is not None:
                        ipc_time = tick_ipc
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
        if (tick is not None and tick.date() == now.date() and session and quote_session(tick) == session
                and -30 <= (now - tick).total_seconds() <= max_quote_age
                and (nonstock or dated_tdx or (not tdx_day and ipc_today_valid))):
            fields = _quote_fields(q, 'TDX')
        source = 'TDX'
        if fields is None and ipc_time is not None:
            tick, fields, source = ipc_time, _quote_fields(ipc, 'IPC'), 'IPC'
        if fields is None or tick is None:
            unavailable += 1
            continue

        # 3. 核心数据融合与 Col 保护：
        # - 仅当 IPC 是今日有效数据 (阻断跨日历史数据) 时才继承宽表全量指标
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
            result['_indicator_stale'] = not (indicator_tick is not None
                                               and quote_session(indicator_tick) == session
                                               and -30 <= (now - indicator_tick).total_seconds() <= max_quote_age
                                               and 0 <= frame_age <= max_quote_age)
        result.update(display)

        source_display = 'TDX+IPC' if (source == 'TDX' and ipc_today_valid and not nonstock) else source
        if source_display == 'TDX+IPC' and result.get('_indicator_stale'):
            source_display += '（指标过期）'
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
    sessions = {day: (close, high) for date, close, high in zip(dates, bars['close'], bars['high'])
                if (day := normalize_trade_date(date)) and day <= previous_day}
    days = sorted(sessions)[-21:]
    if len(days) < 21 or days[-1] != previous_day:
        return None
    closes, highs = zip(*(sessions[day] for day in days))
    if not all(isinstance(value, Real) and math.isfinite(value) and value > 0
               for value in (*closes, *highs)):
        return None
    return dict(ma5=sum(closes[-5:]) / 5, ma10=sum(closes[-10:]) / 10, ma20=sum(closes[-20:]) / 20,
                ret20d=(closes[-1] / closes[0] - 1) * 100,
                days_since_high=19 - highs[-20:].index(max(highs[-20:])))


class WatchlistAnalytics:
    """TDX-only enrichment owned by the dialog's TDX worker."""

    def __init__(self):
        self.day = None
        self.history = {}
        self.segment_opens = {}
        self.samples = {}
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
            self.retries.clear()
            self.last_request.clear()
        previous_day = normalize_trade_date(cct.get_last_trade_date(day))
        budget = 3
        monotonic_now = monotonic()
        # Give missing data on later stocks a chance if the shared connection is slow.
        tdx_rows = sorted((row for row in rows if row['source'] == 'TDX'),
                          key=lambda row: self.last_request.get(row['code'], 0))
        for row in tdx_rows:
            if cancelled():
                return
            code = row['code']
            context = self.history.get(code)
            ready = monotonic_now >= self.retries.get(code, -30) + 30
            try:
                if context is None and previous_day and ready:
                    context = _wave_context(_read_local_daily(code, 24), previous_day)
                    if context is None and budget and hasattr(fetcher, 'fetch_kline_bars'):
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
            row['tdx_structure'] = ('待历史' if context is None else '主升浪' if row['tdx_main_wave'] else '未形成')

            try:
                baseline, used_request = self._velocity_base(row, fetcher, mode, budget > 0)
                budget -= int(used_request)
            except (OSError, TypeError, ValueError):
                logger.debug('读取 %s 涨速基准失败', code, exc_info=True)
                baseline = None
            if baseline is not None:
                row['tdx_velocity_pct'] = round((row['price'] - baseline) / row['last_close'] * 100, 2)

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
    if expression and not 0 <= frame_age <= max_quote_age:
        raise ValueError("策略 IPC 行情已过期")
    skipped = 0
    if expression:
        from system_linkage_quotes import frame_quote_row, quote_row_status

        ready_codes = [code for code in codes
                       if quote_row_status(frame_quote_row(frame, code), now.date().isoformat(), market_active,
                                           0, now=now, max_age_seconds=max_quote_age) == 'ready']
        skipped = len(codes) - len(ready_codes)
        codes = ready_codes
    rows, missing = live_watchlist(codes, quotes, frame, frame_age, now, market_active, max_quote_age)
    evaluation = evaluate_watchlist(rows, frame, expression or DEFAULT_EXPRESSION, live_only=True)
    if expression and evaluation.issues:
        raise ValueError(next(iter(evaluation.issues.values())))
    return [row for row in rows if row['code'] in evaluation.matches], missing + skipped

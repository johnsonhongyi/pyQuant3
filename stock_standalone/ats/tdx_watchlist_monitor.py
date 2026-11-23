"""TDX 自选股监控的数据筛选；不修改 IPC 行情或执行交易。"""

import ast
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd
from query_engine_util import PandasQueryEngine


logger = logging.getLogger(__name__)
DEFAULT_EXPRESSION = 'open == low and nhigh > lastp1d'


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
    try:
        bars = tdd.read_tdx_day_fast(path, 3)
    except FileNotFoundError:
        bars = tdd.get_tdx_Exp_day_to_df(code, dl=3, fastohlc=True)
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
    # IPC 指标与报价同源。改用其他日期或来源的报价时只保留静态身份。
    result = dict(quote) if source == 'IPC参考' else {
        key: row[key] for key in ('sector', 'category', 'industry', 'concept') if key in row
    }
    result.update(code=row['code'], name=row.get('name') or quote.get('name', ''), source=source,
                  trade_date=day or '未知', freshness='参考' if day else '日期未知')
    result.update(_display_quote(fields))
    return result


def _display_quote(fields):
    # 保留 IPC 生成的 nhigh / nlow，仅刷新原始报价字段。
    opening, low, high, previous, price = (
        round(value, 2) if value is not None else None for value in fields
    )
    pct = (price / previous - 1) * 100 if previous else None
    return dict(open=opening, low=low, high=high, close=price,
                last_close=previous, lastp1d=previous, price=price, now=price, trade=price, pct=pct)


def reference_watchlist(codes, frame, now, *, load_daily=True):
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
        rows.append(row)
    return fill_reference_daily(rows, now) if load_daily else rows


def fill_reference_daily(rows, now):
    today = now.date().isoformat()
    result = []
    for row in rows:
        if row.get('trade_date') != today:
            code = row['code']
            try:
                daily = _local_daily_quote(code, today)
            except (OSError, TypeError, ValueError) as exc:
                logger.debug('读取 %s 本地日线失败: %s', code, exc)
                daily = None
            if daily and daily['trade_date'] > row.get('trade_date', ''):
                row = _reference_row(row, daily, daily['trade_date'], '本地日线')
        result.append(row)
    return result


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
    issues: dict = field(default_factory=dict)
    bases: dict = field(default_factory=dict)


def _watchlist_codes(frame):
    codes = frame['code'] if 'code' in frame.columns else frame.index
    return pd.Index(codes.astype(str).str.strip().str.zfill(6), name='watchlist_code')


def evaluate_watchlist(rows, frame, expression, *, live_only=False):
    """以表格实际显示的行情字段计算策略，诊断时复用同一批输入。"""
    from system_linkage_quotes import normalize_trade_date

    evaluation = StrategyEvaluation()
    try:
        expression_tree = ast.parse(expression, mode='eval')
        dependencies = {node.id for node in ast.walk(expression_tree) if isinstance(node, ast.Name)}
    except SyntaxError:
        dependencies = set()
    buckets = {}
    for row in rows:
        freshness = row.get('freshness')
        if freshness not in ('实时', '参考'):
            evaluation.issues[row['code']] = '报价日期或行情未就绪'
        elif live_only and freshness != '实时':
            evaluation.issues[row['code']] = '连续交易时段等待有效实时行情'
        else:
            # 默认策略只比较当前行，诊断也可以直接复用同一批自选行情。
            use_ipc = expression != DEFAULT_EXPRESSION and (freshness == '实时' or row['source'] == 'IPC参考')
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
            peers.index = _watchlist_codes(peers)
            # 同日的其他股票仍可参与横截面计算，选中标的整行以展示快照为准。
            peers = peers.loc[~peers.index.isin(selected.index)]
            if not peers.empty:
                basis = pd.concat((peers, selected), sort=False)
                if 'code' not in peers.columns:
                    basis['code'] = basis.index
        evaluation.bases.update((row['code'], basis) for row in group)
        fields = sorted(dependencies.intersection(set(basis.columns) | {'nhigh', 'nlow'}))
        for row in group:
            missing = [key for key in fields
                       if pd.api.types.is_scalar(row.get(key)) and pd.isna(row.get(key))]
            if missing:
                evaluation.issues[row['code']] = '缺失策略字段 ' + ', '.join(missing)
        if all(row['code'] in evaluation.issues for row in group):
            continue
        try:
            allowed = _strategy_codes(basis, expression)
        except ValueError as exc:
            evaluation.issues.update((row['code'], str(exc)) for row in group)
            continue
        evaluation.matches.update(row['code'] for row in group
                                  if row['code'] in allowed and row['code'] not in evaluation.issues)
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
                  full_data=row, sub_conditions=[])
    is_script = any(line.strip().startswith(('result =', 'signal =', 'import ', 'from '))
                    for line in expression.splitlines())
    if basis is not None and not issue and not is_script:
        engine = PandasQueryEngine()
        for condition in engine.split_sub_conditions(engine._preprocess_query(expression)):
            values = {field: row[field] for field in extract_columns(condition) if field in row}
            try:
                passed = code in _strategy_codes(basis, condition)
            except ValueError:
                continue
            report['sub_conditions'].append(dict(condition=condition, ok=passed, values=values))
    return [report], issue


def live_watchlist(codes, quotes, frame, frame_age, now, market_active, max_quote_age=120):
    """收集全部有效实时报价，每只股票优先使用当前 TDX 行情。"""
    from system_linkage_quotes import frame_quote_row, quote_row_status

    def ipc_ready(row):
        if frame_age < 0 or frame_age > max_quote_age:
            return False
        return quote_row_status(row, now.date().isoformat(), market_active,
                                0, now=now, max_age_seconds=max_quote_age) == 'ready'

    by_code = {str(q.get('code', '')).strip().zfill(6): q for q in quotes}
    rows = []
    unavailable = 0
    for code in codes:
        ipc = frame_quote_row(frame, code)
        has_ipc_quote = ipc_ready(ipc)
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
        # 静态名称允许回填；动态指标只能来自当前且有效的 IPC 行情。
        result = dict(ipc) if has_ipc_quote else {}
        if ipc is not None and 'name' not in result:
            result['name'] = ipc.get('name', '')
        result.update(_display_quote(fields))
        result.update(code=code, source=source,
                      trade_date=now.date().isoformat(), freshness='实时')
        rows.append(result)
    rows.sort(key=lambda row: row['pct'], reverse=True)
    return rows, unavailable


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

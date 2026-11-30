"""Capture observed TDX L1 or compare frozen quotes with two Tide workflows."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, time as clock_time
import hashlib
from pathlib import Path
import subprocess
import sys
import time
import types

import numpy as np
import pandas as pd

from ats.fusion.market_tide import TideDay, read_industry_map, read_roster_and_anchors
from ats.fusion.replay import MINUTE_PUBLICATION_LAG, load_minute_cache
from ats.fusion.tide_l1_capture import read_batch, write_batch
from ats.fusion.tide_v3_shadow import TideV3Workflow
from sys_utils import get_app_root


def capture(args):
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

    fetcher = TDXRealtimeFetcher()
    codes = list(dict.fromkeys(args.codes))
    fields = {'trade': 'price', 'open': 'open', 'high': 'high', 'low': 'low', 'last_close': 'last_close',
              'volume': 'vol', 'amount': 'amount', 'ask1': 'ask1', 'ask1_vol': 'ask_vol1',
              'bid1': 'bid1', 'bid1_vol': 'bid_vol1'}
    for index in range(args.samples):
        start = time.monotonic()
        quotes = fetcher.get_security_quotes_safe(codes, refresh=True)
        now = time.time()
        today = datetime.fromtimestamp(now).date()
        frame, book = {}, {}
        for quote in quotes:
            try:
                source_clock = clock_time.fromisoformat(str(quote.get('servertime', '')))
            except ValueError:
                continue
            stamp = datetime.combine(today, source_clock).timestamp()
            code = quote['code']
            frame[code] = {dst: quote.get(src) for dst, src in fields.items()}
            frame[code].update(ticktime=stamp, trade_date=str(today))
            if 0 <= now - stamp <= 25:
                book[code] = {key: frame[code][key] or 0 for key in ('ask1', 'ask1_vol', 'bid1', 'bid1_vol')}
                book[code]['ts'] = stamp
        path = write_batch(args.output, pd.DataFrame.from_dict(frame, orient='index'), now, str(today),
                           book, None, None, None, 'tdx-observed')
        print(f'{path.name} actual={len(frame)} fresh={len(book)} requested={len(codes)}', flush=True)
        if index + 1 < args.samples:
            time.sleep(max(0, 12 - (time.monotonic() - start)))


def baseline_workflow(ref):
    module = types.ModuleType('ats.fusion.tide_l1_baseline')
    sys.modules[module.__name__] = module
    repo = Path(get_app_root())
    prefix = subprocess.check_output(['git', 'rev-parse', '--show-prefix'], cwd=repo, text=True).strip()
    source = subprocess.check_output(
        ['git', 'show', f'{ref}:{prefix}ats/fusion/tide_v3_shadow.py'], cwd=repo,
    )
    exec(compile(source, f'{ref}:tide_v3_shadow.py', 'exec'), module.__dict__)
    return module.TideV3Workflow()


def observe_routes(workflow):
    observed = {}
    advance = workflow.lifecycle.advance

    def record(day, ts, decisions, quotes, breaks=()):
        observed.clear()
        observed.update(incoming={(item.code, item.wave_id): item for item in decisions},
                        quotes=quotes, breaks=set(breaks))
        return advance(day, ts, decisions, quotes, breaks)

    workflow.lifecycle.advance = record
    return observed


def replay(args):
    files = sorted(args.capture.glob('*.json.gz'))
    if not files:
        raise SystemExit('没有可回放的 L1 文件')
    first = read_batch(files[0])
    day = first['day']
    minute_digest = hashlib.sha256(args.minute_cache.read_bytes()).hexdigest()
    cache = load_minute_cache(str(args.minute_cache))
    if hashlib.sha256(args.minute_cache.read_bytes()).hexdigest() != minute_digest:
        raise ValueError('分钟缓存载入期间发生变化')
    root = get_app_root()
    members, roster, anchors = read_roster_and_anchors(root, day)
    tdx_roster = None
    if first['source'].startswith('tk-'):
        from ats.fusion.tdx_sector_roster import load_prior_roster

        tdx_roster = load_prior_roster(root, day)
        if tdx_roster:
            members = dict(members)
            for group in tdx_roster['groups'].values():
                for code in group:
                    members.setdefault(code, (code, ''))
    model = TideDay(day, members, roster, industry_map=read_industry_map(),
                    prev_anchors=anchors, tdx_roster=tdx_roster)
    workflows = (baseline_workflow(args.baseline), TideV3Workflow())
    routes = tuple(observe_routes(workflow) for workflow in workflows)
    observations = [defaultdict(dict), defaultdict(dict)]
    waves = [{}, {}]
    by_code = {code: index for index, code in enumerate(model.codes)}
    known, unique_quotes, fresh_quotes = set(), set(), set()
    last_cutoff = None
    for path in files:
        batch = read_batch(path)
        if batch['day'] != day or batch['source'] != first['source']:
            raise ValueError('回放必须使用单日、单来源的冻结文件')
        now, frame, book = batch['received_at'], batch['frame'], batch['book']
        known.update(frame.index)
        if 'ticktime' in frame:
            unique_quotes.update(zip(frame.index, frame['ticktime']))
        fresh_quotes.update((code, row['ts']) for code, row in book.items())
        cutoff = (int(now) - MINUTE_PUBLICATION_LAG) // 60 * 60
        if cutoff != last_cutoff:
            causal = {code: rows[:np.searchsorted(rows['time'], cutoff, side='right')]
                      for code, rows in cache.items()}
            model.import_cache(causal, gap_fill_only=last_cutoff is not None)
            last_cutoff = cutoff
        if not frame.empty:
            model.import_frame(frame, now)
        model.calculate()
        if model.latest < 0:
            continue
        stamp = datetime.fromtimestamp(now).strftime('%H:%M:%S')
        roles = {code: {'is_capacity_core': True} for code in batch['capacity_core']}
        for workflow, result, wave_log, route in zip(workflows, observations, waves, routes):
            active = dict(workflow.lifecycle.waves)
            events = workflow.step(model, causal, model.latest, now=now, book=book, roles=roles,
                                   regime={'stage': batch['regime']}, veto=batch['veto'])
            active.update(workflow.lifecycle.waves)
            for code, _ in workflow.lifecycle.waves:
                result[code].setdefault('seen', stamp)
            for key, wave in active.items():
                record = wave_log.setdefault(key, {'start': stamp, 'checks': Counter()})
                if wave.entered or now >= wave.expires or key[0] not in by_code:
                    continue
                depth = book.get(key[0])
                quote_clock = model.structure._seen[model.latest, by_code[key[0]]]
                if not depth or abs(depth['ts'] - model.start - quote_clock) >= 1:
                    reason = '无同刻盘口'
                elif depth['ask1'] <= 0 or depth['ask1_vol'] <= 0:
                    reason = '卖一无量或无价'
                elif not wave.decision.buy_lo <= depth['ask1'] <= wave.decision.buy_hi:
                    reason = '卖一在价带外'
                else:
                    decision = route.get('incoming', {}).get(key)
                    quote = route.get('quotes', {}).get(key[0], {})
                    if key[0] in route.get('breaks', ()) or not decision or decision.state not in ('ACTIONABLE', 'MISSED'):
                        reason = '卖一带内有量，路线未通过'
                    elif wave.decision.state == 'MISSED' and wave.decision.route_type == 'tide_launch':
                        if not wave.above_band:
                            reason = '卖一带内有量，未见带上价格'
                        elif not 0 < quote.get('sample_amount', 0) < wave.launch_amount:
                            reason = '卖一带内有量，缩量未通过'
                        else:
                            reason = '卖一带内有量，待复核'
                    else:
                        reason = '卖一带内有量，待复核'
                record['checks'][reason] += 1
            for event in events:
                detail = stamp
                depth = book.get(event.code, {})
                if event.state == 'SHADOW_ENTRY' and depth:
                    detail += f'（盘口龄 {now - depth["ts"]:.2f}s）'
                key = event.code, event.wave_id
                record = wave_log.setdefault(key, {'start': stamp, 'checks': Counter()})
                record.setdefault(event.state, detail)
                if event.state == 'PRICE_ONLY':
                    record.setdefault('touch_ts', now)
                if event.state == 'SHADOW_ENTRY':
                    inconsistent = (not depth or not 0 <= now - depth['ts'] <= 25
                                    or depth['ask1_vol'] <= 0
                                    or not event.buy_lo <= depth['ask1'] <= event.buy_hi)
                    record['证据冲突'] = inconsistent
                    if 'touch_ts' in record:
                        record['SHADOW_ENTRY'] += f'，距触带 {now - record["touch_ts"]:.2f}s'
                result[event.code].setdefault('seen', stamp)
                result[event.code].setdefault(event.state, detail)
                if event.state in ('EXPIRED', 'REVOKED'):
                    result[event.code].setdefault('invalid', f'{stamp} {event.state}')
    hashes = ''.join(hashlib.sha256(path.read_bytes()).hexdigest() for path in files)
    source_note = (
        'TK 行情总线实录提供原始市场行情，策略角色和融合否决上下文缺失。'
        if first['source'].startswith('tk-bus-')
        else 'TDX 定向采样仅覆盖采样列表，市场结构使用冻结分钟缓存和已采行情。'
        if first['source'] == 'tdx-observed'
        else 'TK 策略旁路实录包含该批策略角色和融合上下文。'
    )
    rows = ['# 潮汐 L1 对照', '',
            f'{day} · {first["source"]} · {len(files)} 批 · {len(known)} 只原始报价股 · '
            f'{len(unique_quotes)} 条去重后源报价 · {len(fresh_quotes)} 条合格时效盘口。',
            f'批次哈希汇总 {hashlib.sha256(hashes.encode()).hexdigest()}。', '',
            f'分钟缓存 SHA-256 {minute_digest}，工作流基线 {args.baseline}。', '',
            '首见为工作流首次建立或输出该股波次。误报和漏报需要全时段独立真值。',
            source_note, '',
            '|代码|首见 改前→改后|触带 改前→改后|盘口确认 改前→改后|失效 改前→改后|误报/漏报|',
            '|---|---|---|---|---|---|']
    for code in sorted(known.union(*observations)):
        before, after = (item.get(code, {}) for item in observations)
        fields = [' → '.join((before.get(key, '—'), after.get(key, '—')))
                  for key in ('seen', 'PRICE_ONLY', 'SHADOW_ENTRY', 'invalid')]
        rows.append('|'.join(['', code, *fields, '待定', '']))
    rows.extend(['', '## 观察波次和盘口证据', '',
                 '只统计采样帧。卖一带内有量仍需核对缩量、硬否决和路线有效期。'
                 '确认时检查盘口龄、卖一量和冻结价带，证据冲突可直接复核。', '',
                 '|版本|代码|波次|首见|触带|确认|超时或撤销|盘口检查计数|确认与证据冲突|',
                 '|---|---|---|---|---|---|---|---|---|'])
    for version, wave_log in zip(('改前', '改后'), waves):
        for (code, wave), record in sorted(wave_log.items()):
            expiry = record.get('EXPIRED') or record.get('REVOKED', '—')
            checks = '、'.join(f'{key} {n}' for key, n in record['checks'].items())
            inconsistency = record.get('证据冲突')
            rows.append('|'.join(['', version, code, wave, record['start'], record.get('PRICE_ONLY', '—'),
                                  record.get('SHADOW_ENTRY', '—'), expiry, checks or '—',
                                  '—' if inconsistency is None else ('有' if inconsistency else '无'), '']))
    args.output.write_text('\n'.join(rows) + '\n', encoding='utf-8')
    print(rows[2], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    recorder = sub.add_parser('capture')
    recorder.add_argument('--output', type=Path, required=True)
    recorder.add_argument('--samples', type=int, default=1)
    recorder.add_argument('codes', nargs='+')
    auditor = sub.add_parser('replay')
    auditor.add_argument('--capture', type=Path, required=True)
    auditor.add_argument('--minute-cache', type=Path, required=True)
    auditor.add_argument('--baseline', required=True)
    auditor.add_argument('--output', type=Path, required=True)
    coverage_parser = sub.add_parser('coverage')
    coverage_parser.add_argument('--capture', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'capture' and args.samples < 1:
        parser.error('--samples must be positive')
    {'capture': capture, 'replay': replay, 'coverage': coverage}[args.command](args)


def coverage(args):
    files = sorted(args.capture.glob('*.json.gz'))
    if not files:
        raise SystemExit('没有 L1 批次')
    by_minute = defaultdict(list)
    for path in files:
        batch = read_batch(path)
        local = time.localtime(batch['received_at'])
        minute = local.tm_hour * 60 + local.tm_min
        has_sell = any(row['ask1'] > 0 and row['ask1_vol'] > 0 for row in batch['book'].values())
        by_minute[minute].append((batch['received_at'], has_sell))
    for start, end in ((570, 690), (780, 900)):
        minutes = range(start, end + 1)
        rows = sorted(row for minute in minutes for row in by_minute.get(minute, ()))
        recorded = sum(minute in by_minute for minute in minutes)
        executable_evidence = sum(any(valid for _, valid in by_minute.get(minute, ())) for minute in minutes)
        max_gap = max((later[0] - prior[0] for prior, later in zip(rows, rows[1:])), default=0)
        span = ' → '.join(time.strftime('%H:%M:%S', time.localtime(row[0])) for row in (rows[0], rows[-1])) if rows else '—'
        print(f'{start // 60:02}:{start % 60:02}–{end // 60:02}:{end % 60:02} '
              f'录制分钟 {recorded}/{len(minutes)} · 正卖一价量分钟 {executable_evidence} · '
              f'批次 {len(rows)} · 最大相邻间隔 {max_gap:.1f}s · {span}')


if __name__ == '__main__':
    main()

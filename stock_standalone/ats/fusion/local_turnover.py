"""本地成交方向证据：涨跌方向分配成交额/量，不声称逐笔主动买卖或主力身份。"""
from __future__ import annotations

from ats.fusion.selection_evidence import number, trade_day


def advance(previous, quote, ts):
    """逐笔快照以累计成交额差分，分钟回放以已发布bar成交量；同戳幂等。"""
    previous = previous or {}
    stamp = number(quote.get("ts"))
    price = number(quote.get("price"))
    if stamp is None or stamp <= 0 or price is None or price <= 0 or abs(ts - stamp) > 60:
        return previous
    day = trade_day(stamp)
    if previous.get("trade_date") != day:
        previous = {}
    last_ts = previous.get("last_ts", 0)
    if stamp <= last_ts:
        return previous
    amount = number(quote.get("amount"))
    volume = number(quote.get("volume"))
    bar_volume = number(quote.get("bar_volume"))
    bar_amount = number(quote.get("bar_amount"))
    bar_open = number(quote.get("bar_open"))
    points = [list(p) for p in previous.get("points", []) if stamp - p[0] <= 900]
    delta_amount = delta_volume = direction = None
    method = "snapshot_price_direction"
    if bar_volume is not None and bar_volume >= 0 and bar_open is not None and bar_open > 0:
        delta_volume = bar_volume
        delta_amount = bar_amount if bar_amount is not None and bar_amount >= 0 else None
        reference = previous["last_price"] if last_ts and stamp - last_ts <= 360 else bar_open
        if last_ts and stamp - last_ts > 360:
            points = []
            direction = None
        else:
            direction = 1 if price > reference else -1 if price < reference else 0
        method = "published_close_direction"
    elif last_ts > 0 and 0 < stamp - last_ts <= 60:
        old_amount, old_volume = number(previous.get("last_amount")), number(previous.get("last_volume"))
        if amount is not None and old_amount is not None and amount >= old_amount >= 0:
            delta_amount = amount - old_amount
        if volume is not None and old_volume is not None and volume >= old_volume >= 0:
            delta_volume = volume - old_volume
        if ((amount is not None and old_amount is not None and amount < old_amount)
                or (volume is not None and old_volume is not None and volume < old_volume)):
            points = []  # 累计量回退不得生成负成交或跨缺口推断。
            delta_amount = delta_volume = None
        direction = 1 if price > previous["last_price"] else -1 if price < previous["last_price"] else 0
    elif last_ts:
        points = []  # 断档不把整段成交分配给最后一个价格方向。
    if direction is not None and (delta_amount is not None or delta_volume is not None):
        bucket = int(stamp // 180)
        if points and int(points[-1][0] // 180) == bucket:
            point = points[-1]
            point[0] = stamp
        else:
            point = [stamp, None, None, None, None, 0.0, 0.0]
            points.append(point)
        if delta_amount is not None:
            point[1] = (point[1] or 0) + direction * delta_amount
            point[2] = (point[2] or 0) + delta_amount
            point[5] += delta_amount if direction > 0 else 0
        if delta_volume is not None:
            point[3] = (point[3] or 0) + direction * delta_volume
            point[4] = (point[4] or 0) + delta_volume
            point[6] += delta_volume if direction > 0 else 0
    points = points[-6:]
    amounts = [p for p in points if p[2] is not None]
    volumes = [p for p in points if p[4] is not None]
    gross = sum(p[2] for p in amounts)
    directional = sum(p[1] for p in amounts)
    total_volume = sum(p[4] for p in volumes)
    signed_volume = sum(p[3] for p in volumes)
    recent = volumes[-3:]
    amount_basis = len(recent) == 3 and all(p[2] is not None and p[2] > 0 for p in recent)
    continuous = (len(recent) == 3 and int(recent[-1][0] // 180) - int(recent[0][0] // 180) == 2
                  and all(p[1 if amount_basis else 3] > 0 for p in recent))
    ratio = number(quote.get("ratio"))
    return dict(trade_date=day, last_ts=stamp, last_price=price, last_amount=amount,
        last_volume=volume, points=points, source=quote.get("source"), method=method,
        status="direction_estimate" if gross > 0 else "volume_only" if total_volume > 0 else "warming_up",
        window_seconds=900, samples=len(points), direction_amount_yuan=directional if gross > 0 else None,
        observed_amount_yuan=gross if amounts else None,
        direction_volume=signed_volume if total_volume > 0 else None,
        buy_direction_share=(sum(p[5] for p in amounts) / gross if gross > 0 else None),
        positive_volume_share=(sum(p[6] for p in volumes) / total_volume if total_volume > 0 else None),
        continuous_positive=continuous, volume_ratio=ratio,
        direction_basis="observed_amount_direction" if amount_basis else "volume_direction_proxy",
        expanding=(ratio >= 1) if ratio is not None and ratio > 0 else None,
        definition="按涨跌方向归属的成交额/量估算，平价成交不归属；不是逐笔主动买卖或主力净额")

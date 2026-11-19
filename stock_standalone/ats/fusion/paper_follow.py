"""只读交易中心 PAPER 账本，投影跨日买卖过程；不创建内核、不生成订单。"""
import json
from collections import defaultdict, deque
from concurrent.futures import CancelledError
from datetime import datetime
from pathlib import Path


def read_paper_account(root):
    path = Path(root) / "logs/paper_account_state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data.get("positions"), dict) or not isinstance(data.get("orders"), list):
            raise ValueError("PAPER快照缺少持仓/成交字段")
        from sys_utils import safe_resolve_path
        data["source_path"] = str(safe_resolve_path(path))
        data["source_mtime"] = path.stat().st_mtime
        data["read_status"] = "READY"
    except (OSError, ValueError, TypeError) as exc:
        return {"read_status": "UNAVAILABLE", "source_path": str(path), "error": str(exc)}
    ledger = Path(root) / "ats/config/ipo_trading_ledger.json"
    try:
        data["center"] = json.loads(ledger.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data["center"] = {}
    return data


def _stamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _shadow_files(root, asof_day, max_days=None):
    directory = Path(root) / "logs/fusion_shadow"
    from ats.fusion.shadow_io import day_paths, log_days, log_directories
    directories = log_directories(str(directory))
    days = [d for d in log_days(directories) if d <= asof_day]
    if max_days and max_days > 0:
        days = days[-int(max_days):]
    return [(day, day_paths(directories, day)) for day in days]


_PAPER_FIELDS = (
    "code", "name", "ts", "price", "trade_date", "writer_exe", "writer_pid", "source",
    "patterns", "price_only", "_evidence_reason", "_track_stage", "fusion", "track",
    "tracker", "observation_evidence",
)
_PAPER_INDEX = {name: i for i, name in enumerate(_PAPER_FIELDS)}
_MISSING = object()
_TRACK_WITHOUT_STAGE = {"stage": None}


class _PaperFusion:
    __slots__ = ("tier", "veto_reason")

    def __init__(self, fusion):
        self.tier = fusion.get("tier")
        self.veto_reason = fusion.get("veto_reason")

    def get(self, key):
        return getattr(self, key, None)


class _PaperInput:
    __slots__ = ("values",)

    def __init__(self, row):
        self.values = tuple(row.get(key, _MISSING) for key in _PAPER_FIELDS)

    def get(self, key, default=None):
        index = _PAPER_INDEX.get(key)
        if index is None:
            return default
        value = self.values[index]
        return default if value is _MISSING else value

    def __getitem__(self, key):
        value = self.get(key, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value


def _paper_input(row):
    fusion = row.get("fusion")
    if isinstance(fusion, dict):
        row["fusion"] = _PaperFusion(fusion)
    for key, fields in (
        ("track", ("stage",)),
        ("tracker", ("stage",)),
        ("observation_evidence", ("role", "freshness", "early_signals", "vwap")),
    ):
        value = row.get(key)
        if isinstance(value, dict) and value:
            projected = {field: value[field] for field in fields if field in value}
            # A truthy track without a stage suppresses the legacy tracker fallback.
            row[key] = projected or (_TRACK_WITHOUT_STAGE if key == "track" else None)
    return _PaperInput(row)


def _group_shadow_day(paths, limit=None, should_cancel=None, *, paper=False):
    from ats.fusion.shadow_io import _read_paths, record_ts
    rows, bad = _read_paths(paths, packed=True, should_cancel=should_cancel,
                            project=_paper_input if paper else None)
    errors = len(bad)
    if limit and limit > 0:
        rows = sorted(rows, key=lambda row: record_ts(row) or 0)[-int(limit):]
    by_code = defaultdict(list)
    for row in rows:
        try:
            code = str(row["code"]).split(".")[0].zfill(6)
            by_code[code].append(row)
        except (ValueError, TypeError, KeyError):
            errors += 1
    return dict(by_code), errors


def read_shadow_days(root, asof_day, max_days=None, max_records_per_day=None):
    series, errors = {}, 0
    for day, paths in _shadow_files(root, asof_day, max_days):
        series[day], bad = _group_shadow_day(paths, max_records_per_day)
        errors += bad
    return series, errors


def _read_paper_observations(root, days, should_cancel=None):
    """Fold full history one day at a time before replay, retaining only PAPER inputs."""
    from ats.fusion.cross_day import _summarize_days
    files = iter(_shadow_files(root, days[-1]))
    pending = next(files, None)
    errors, failure = 0, None
    first, observations = {}, {}
    for day in days:
        while pending is not None and pending[0] <= day:
            shadow_day, paths = pending
            pending = next(files, None)
            by_code, bad = _group_shadow_day(paths, should_cancel=should_cancel, paper=True)
            errors += bad
            if failure is None:
                try:
                    _summarize_days(((shadow_day, by_code),), day,
                                    should_cancel=should_cancel, first_observations=first)
                except CancelledError:
                    raise
                except Exception as exc:
                    # Re-raise at the original PAPER review phase, preserving failed manifests.
                    # Traceback frames would otherwise retain a whole raw day during replay.
                    failure = exc.with_traceback(None)
                    failure.__context__ = failure.__cause__ = None
            del by_code
        observations[day] = failure if failure is not None else list(first.values())
    return observations, errors


def read_cross_day_signals(root, asof_day, cache, should_cancel=None):
    """The live dialog retains summaries, never the entire multi-day input."""
    from ats.fusion.cross_day import _summarize_days
    from ats.fusion.shadow_io import file_signature
    files = _shadow_files(root, asof_day)
    past = [(day, paths) for day, paths in files if day < asof_day]
    selected = files[len(past):]
    past_key = (root, asof_day, tuple((d, file_signature(p)) for d, p in past))
    selected_key = tuple((d, file_signature(p)) for d, p in selected)
    errors = 0

    def groups(parts):
        nonlocal errors
        for day, paths in parts:
            by_code, bad = _group_shadow_day(paths, should_cancel=should_cancel)
            errors += bad
            yield day, by_code

    if cache.get("past_key") != past_key:
        cache.clear()
        history = _summarize_days(groups(past), asof_day, should_cancel=should_cancel)
        if not errors:
            cache.update(past_key=past_key, history=history)
    else:
        history = cache["history"]
        if cache.get("selected_key") == selected_key:
            return cache["signals"], 0
    signals = (_summarize_days(groups(selected), asof_day, history=history, should_cancel=should_cancel)
               if selected else list(history))
    signals.sort(key=lambda row: row["last_ts"], reverse=True)
    if not errors:
        cache.update(selected_key=selected_key, signals=signals)
    return signals, errors


def build_paper_follow(snapshot, observations, asof_day):
    """逐笔 FIFO 计算已实现收益；当前数量/可卖量始终服从原账户快照。"""
    if snapshot.get("read_status") != "READY":
        return {"rows": [], "account": snapshot}
    cutoff = datetime.strptime(asof_day, "%Y-%m-%d").replace(hour=23, minute=59, second=59).timestamp()
    historical = asof_day < str(snapshot.get("trade_date") or "")
    signals = {row["code"]: row for row in observations}
    center = snapshot.get("center") or {}
    directives = {}
    for entry in list(center.get("directive_history") or []) + list(center.get("signal_iteration_log") or []):
        key = entry.get("directive_id") or entry.get("request_id")
        if key:
            directives[str(key)] = entry
    pending = {str(p.get("code") or "").zfill(6): p for p in center.get("pending_exit_intents") or []}
    cycles, active, lots, seen = [], {}, defaultdict(deque), set()

    def new_cycle(code, order):
        row = {"code": code, "entry_time": order.get("timestamp", ""), "exit_time": "",
               "bought": 0.0, "sold": 0.0, "buy_value": 0.0, "remaining": 0.0,
               "realized": 0.0, "sold_cost": 0.0, "events": [], "issues": [],
               "last_price": None, "last_ts": 0.0, "directive": "", "exit_status": ""}
        cycles.append(row)
        return row

    orders = sorted(snapshot["orders"], key=lambda o: _stamp(o.get("timestamp")))
    for order in orders:
        ts = _stamp(order.get("timestamp"))
        code = str(order.get("code") or "").strip().zfill(6)
        action = str(order.get("action") or "").upper()
        price, volume = float(order.get("price") or 0), float(order.get("volume") or 0)
        if not 0 < ts <= cutoff or price <= 0 or volume <= 0 or action not in {"BUY", "ADD", "SELL", "REDUCE"}:
            continue
        identity = str(order.get("order_id") or "")
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        row = active.get(code)
        if row is None:
            row = new_cycle(code, order)
            active[code] = row
            if action not in {"BUY", "ADD"}:
                row["entry_time"] = ""
                row["issues"].append("缺少买入成本")
        fee = float(order.get("fee") or 0)
        row["events"].append(dict(order))
        row["last_price"], row["last_ts"] = price, ts
        request = str(order.get("request_id") or "")
        directive = directives.get(request) or directives.get(request.rsplit(":", 1)[0])
        if directive and str(directive.get("code") or "").zfill(6) == code:
            row["directive"] = str(directive.get("directive_id") or request)
        if action in {"BUY", "ADD"}:
            row["bought"] += volume
            row["buy_value"] += price * volume
            row["remaining"] += volume
            lots[code].append([volume, price, fee / volume])
            continue
        row["sold"] += volume
        remaining = volume
        while remaining > 1e-9 and lots[code]:
            lot = lots[code][0]
            matched = min(remaining, lot[0])
            row["realized"] += matched * (price - lot[1] - lot[2] - fee / volume)
            row["sold_cost"] += matched * lot[1]
            lot[0] -= matched
            remaining -= matched
            if lot[0] <= 1e-9:
                lots[code].popleft()
        if remaining > 1e-9:
            row["issues"].append("卖出数量缺少对应买入")
        row["remaining"] = max(0.0, row["remaining"] - volume)
        # 服从现有 PaperAdapter 的 SELL 整仓语义，异常旧数量不推算虚假利润。
        if action == "SELL" and row["remaining"] > 1e-9:
            row["issues"].append("SELL整仓记录数量不一致")
            row["remaining"] = 0.0
            lots[code].clear()
        if row["remaining"] <= 1e-9:
            row["exit_time"] = str(order.get("timestamp") or "")
            active.pop(code, None)

    positions = {str(c).zfill(6): p for c, p in snapshot["positions"].items()}
    if not historical:
        for code, position in positions.items():
            if code not in active:
                row = new_cycle(code, {"timestamp": position.get("entry_time") or ""})
                row["issues"].append("快照持仓未匹配买入流水")
                active[code] = row
        for code, row in active.items():
            position = positions.get(code, {})
            quantity = float(position.get("volume") or 0)
            if abs(quantity - row["remaining"]) > 1e-6:
                row["issues"].append("流水/持仓数量待对账")
            row["remaining"] = quantity
            row["sellable"] = position.get("sellable_qty", position.get("available_shares"))
            row["last_price"] = position.get("current_price")
            row["holding_cost"] = position.get("entry_price")
            intent = pending.get(code, {})
            if _stamp(intent.get("exit_requested_at")) >= _stamp(row["entry_time"]):
                row["exit_status"] = str(intent.get("exit_status") or "")
    for row in cycles:
        observation = signals.get(row["code"], {})
        entry_ts = _stamp(row["entry_time"])
        linked = observation and entry_ts and observation["first_ts"] <= entry_ts
        row["name"] = observation.get("name") or (center.get("name_snapshot") or {}).get(row["code"], "")
        row["signal_day"] = observation["first_day"] if linked else ""
        row["signal_price"] = observation["reference"] if linked else None
        row["association"] = "交易中心指令ID" if row["directive"] else "同码先于买入的观察参考（非归因）" if linked else "无已匹配信号"
        row["buy_price"] = row["buy_value"] / row["bought"] if row["bought"] else row.get("holding_cost")
        cost = float(row.get("holding_cost") or (lots[row["code"]][0][1] if active.get(row["code"]) is row and lots[row["code"]] else 0))
        if historical:
            cost = sum(v * p for v, p, f in lots[row["code"]]) / row["remaining"] if active.get(row["code"]) is row and row["remaining"] else 0
        row["floating_pct"] = (float(row["last_price"]) / cost - 1) * 100 if row["remaining"] and row["last_price"] and cost > 0 else None
        row["realized_pct"] = row["realized"] / row["sold_cost"] * 100 if row["sold_cost"] else None
        row["status"] = "账本待核" if row["issues"] else row["exit_status"] or ("持仓" if row["remaining"] else "已平仓")
        row["data_status"] = "历史成交投影" if historical else "持仓快照截至" + str(snapshot.get("trade_date") or "未知")
        if row["issues"]:
            row["realized"] = row["realized_pct"] = None
    return {"rows": sorted(cycles, key=lambda r: r["last_ts"] or _stamp(r["entry_time"]), reverse=True), "account": snapshot}

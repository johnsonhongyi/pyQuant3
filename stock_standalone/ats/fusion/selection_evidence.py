"""真实供应商资金/流通市值证据；外部热榜仅作后验，未知不补默认值。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ = timezone(timedelta(hours=8))
SOURCE = "eastmoney.push2.validation_only"
logger = logging.getLogger(__name__)


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def trade_day(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")


def evidence_directory(root=None):
    if root is None:
        from sys_utils import get_app_root
        root = get_app_root()
    return Path(root) / "logs" / "fusion_evidence"


def market_records(rows, observed_ts, available_ts):
    """输入必须来自fltt=2原始响应；不读取55188合并值，不将缺失值转成0。"""
    records = []
    for raw in rows:
        code = str(raw.get("f12", ""))
        source_ts = number(raw.get("f124"))
        if len(code) != 6 or not code.isdigit() or source_ts is None or source_ts <= 0:
            continue
        payload = {"net_amount_yuan": number(raw.get("f62")),
                   "net_ratio_pct": number(raw.get("f184")),
                   "float_cap_yuan": number(raw.get("f21")),
                   "deal_amount_yuan": number(raw.get("f6"))}
        records.append(dict(code=code, kind="market_flow", source=SOURCE,
            source_ts=source_ts, observed_ts=observed_ts, available_ts=available_ts,
            trade_date=trade_day(source_ts), units="CNY;percent", payload=payload))
    return records


def write_snapshot(directory, records, captured_ts, diagnostics=None):
    """只写新证据快照；原子替换，所有消费者按available_ts截断。"""
    payload = dict(schema_version=1, captured_ts=captured_ts, records=records,
                   diagnostics=diagnostics or {})
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    target = Path(directory) / trade_day(captured_ts)
    target.mkdir(parents=True, exist_ok=True)
    final = target / f"{int(captured_ts * 1000000)}_{digest[:16]}.json"
    temporary = None
    try:
        from ats.persistence_lock import replace_with_retry
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target, suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        replace_with_retry(temporary, str(final))
        temporary = None
        return final
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                logger.warning("[SelectionEvidence] 临时证据文件清理失败: %s", temporary)


class SelectionEvidence:
    def __init__(self):
        self.rows = {}
        self.loaded = set()
        self.diagnostics = dict(files=0, records=0, invalid=0, errors=[])

    def refresh(self, directory, ts):
        """按单调前进的事件时钟加载当日最近六批，禁止未来快照挤掉历史证据。"""
        day = trade_day(ts)
        if getattr(self, "day", None) != day:
            self.rows.clear()
            self.loaded.clear()
            self.day = day
        paths = sorted((Path(directory) / day).glob("*.json"))
        paths = [p for p in paths if p.name.split("_", 1)[0].isdigit()
                 and int(p.name.split("_", 1)[0]) <= ts * 1000000][-6:]
        for path in paths:
            key = str(path)
            if key in self.loaded:
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("schema_version") != 1:
                    raise ValueError("unsupported evidence schema")
                for row in payload.get("records", []):
                    if number(row.get("available_ts")) is not None and row["available_ts"] <= ts:
                        self.ingest(row)
                self.loaded.add(key)
                self.diagnostics["files"] += 1
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                self.diagnostics["errors"] = (self.diagnostics["errors"] + [f"{path.name}: {exc}"])[-10:]

    def ingest(self, row):
        try:
            code = row["code"]
            visible = number(row["available_ts"])
            observed = number(row["observed_ts"])
            if (len(code) != 6 or not code.isdigit() or visible is None or observed is None
                    or visible <= 0 or observed <= 0 or visible < observed):
                raise ValueError("invalid identity or visibility time")
            kind = row["kind"]
            if kind not in ("market_flow", "posthoc"):
                raise ValueError("unsupported evidence kind")
            records = self.rows.setdefault((code, kind), [])
            if not any(r == row for r in records[-3:]):
                records.append(dict(row))
                records.sort(key=lambda r: r["available_ts"])
                del records[:-12]
                self.diagnostics["records"] += 1
        except (KeyError, TypeError, ValueError, AttributeError):
            self.diagnostics["invalid"] += 1

    def view(self, code, ts, quote_amount=None, liquidity_source=None):
        records = self.rows.get((code, "market_flow"), [])
        visible = [r for r in records if r["available_ts"] <= ts]
        row = visible[-1] if visible else None
        status = "unknown"
        if row:
            stamp = number(row.get("source_ts"))
            if row.get("source") != SOURCE or row.get("units") != "CNY;percent":
                status = "unverified_source"
            elif stamp is None or stamp <= 0 or stamp > row["observed_ts"] or row["observed_ts"] > ts:
                status = "invalid_time"
            elif row.get("trade_date") != trade_day(stamp) or trade_day(stamp) != trade_day(ts):
                status = "cross_day"
            elif ts - stamp > 300 or ts - row["observed_ts"] > 300:
                status = "stale"
            else:
                status = "valid"
        payload = row.get("payload", {}) if row and status == "valid" else {}
        net = number(payload.get("net_amount_yuan"))
        cap = number(payload.get("float_cap_yuan"))
        cap = cap if cap is not None and cap > 0 else None
        amount = number(quote_amount) if liquidity_source in ("sina_observer_readonly", "live_snapshot") else None
        amount_source = liquidity_source if amount is not None and amount > 0 else None
        if amount is None or amount <= 0:
            amount = number(payload.get("deal_amount_yuan"))
            amount_source = SOURCE if amount is not None and amount > 0 else None
        amount = amount if amount is not None and amount > 0 else None
        # 连续性要求独立来源时点、三个有效快照的正净流入且两段净额都增加。
        samples = []
        for item in reversed(visible):
            if (item.get("source") != SOURCE or item.get("units") != "CNY;percent"
                    or item.get("trade_date") != trade_day(ts)):
                continue
            stamp = number(item.get("source_ts"))
            value = number(item.get("payload", {}).get("net_amount_yuan"))
            if (stamp is None or stamp <= 0 or stamp > item["observed_ts"] or value is None
                    or trade_day(stamp) != trade_day(ts) or ts - stamp > 300):
                continue
            if samples and stamp >= samples[-1][0]:
                continue
            samples.append((stamp, value))
            if len(samples) == 3:
                break
        samples.reverse()
        sustained = (status == "valid" and len(samples) == 3
                     and all(value > 0 for _, value in samples)
                     and samples[0][1] < samples[1][1] < samples[2][1])
        if status != "valid" or len(samples) < 3:
            sustained = None
        posthoc = [r for r in self.rows.get((code, "posthoc"), []) if r["available_ts"] <= ts]
        posthoc_record = posthoc[-1] if posthoc else None
        return dict(status=status, funds_status="valid" if status == "valid" and net is not None else "unknown",
            source=row.get("source") if row else None,
            available_ts=row.get("available_ts") if row else None, source_ts=row.get("source_ts") if row else None,
            net_amount_yuan=net, net_ratio_pct=number(payload.get("net_ratio_pct")),
            sustained_inflow=sustained, flow_samples=len(samples), float_cap_yuan=cap,
            preferred_cap=(5e9 <= cap <= 1e10) if cap is not None else None,
            liquidity_amount_yuan=amount, liquidity_source=amount_source,
            liquid=(amount >= 1e8) if amount is not None else None,
            large_cap_guide=(cap > 1e10) if cap is not None else None,
            posthoc=(posthoc_record.get("payload") if posthoc_record else None),
            posthoc_available_ts=(posthoc_record.get("available_ts") if posthoc_record else None),
            capital_definition="供应商主力净流入口径，不代表已识别机构身份")



def validate_market_flow(codes, directory=None, request=None, clock=None):
    """仅用于少量核验：单批最多5只，每日最多3次，间隔至少30分钟，失败也计次。

    预算在请求前跨进程持久化，重启不重置；不进行重试、翻页或全市场扫描。
    """
    import time
    from ats.persistence_lock import directory_write_lock, replace_with_retry
    from ats.strategy.ipo_eastmoney_sources import _request_json
    codes = list(dict.fromkeys(str(c) for c in codes))
    if (not codes or len(codes) > 5 or any(len(c) != 6 or not c.isdigit()
            or not c.startswith(("000", "001", "002", "003", "300", "301", "600", "601", "603", "605", "688", "689", "43", "83", "87", "920")) for c in codes)):
        raise ValueError("资金核验仅允许1至5只股票")
    clock = clock or time.time
    now = clock()
    directory = Path(directory or evidence_directory())
    budget_path = directory / "validation_budget.json"
    with directory_write_lock(str(directory)):
        budget = json.loads(budget_path.read_text(encoding="utf-8")) if budget_path.exists() else {}
        stamps = [float(t) for t in budget.get("requests", []) if trade_day(float(t)) == trade_day(now)]
        last = float(budget.get("last_request_ts", 0))
        if len(stamps) >= 3 or (last > 0 and now - last < 1800):
            raise ValueError("资金核验请求预算不足（每日3次、至少间隔30分钟）")
        temporary = directory / "validation_budget.tmp"
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(dict(requests=stamps + [now], last_request_ts=now), stream)
            stream.flush()
            os.fsync(stream.fileno())
        replace_with_retry(str(temporary), str(budget_path))
    request = request or _request_json
    secids = [f"{1 if c.startswith('6') else 0}.{c}" for c in codes]
    result = request("https://push2.eastmoney.com/api/qt/ulist.np/get",
        {"secids": ",".join(secids), "fltt": 2, "invt": 2,
         "fields": "f12,f14,f62,f184,f21,f6,f124"}, timeout=8)
    available = clock()
    raw = (result.get("data") or {}).get("diff") or []
    if isinstance(raw, dict):
        raw = list(raw.values())
    raw = [r for r in raw if str(r.get("f12")) in codes]
    records = market_records(raw, available, available)
    diagnostics = dict(scope="manual_validation_only", requested=len(codes), received=len(raw),
                       usable=len(records), available_ts=available)
    write_snapshot(directory, records, available, diagnostics)
    return records, diagnostics

# -*- coding: utf-8 -*-
"""
ats/holdings_sync_hub.py — 只读多源持仓同步与买后结构诊断引擎

严格合规说明：
- 所有通达信同步均为纯只读（导出文本/CSV/TSV 交割单与持仓表、.blk 板块、用户粘贴剪贴板）；
- 绝不做进程注入、内存读取或绕过券商加密；
- 合并优先级：TDX_EXPORT > MANUAL > TRADE_RECORDS > PAPER_ACCOUNT > SBC_WATCH；
- 手动持仓原子写盘至 sys_utils.get_conf_path("manual_holdings.json")。
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("ats.holdings_sync_hub")

_SOURCE_PRIORITY = {
    "TDX_EXPORT": 5,
    "MANUAL": 4,
    "TRADE_RECORDS": 3,
    "PAPER_ACCOUNT": 2,
    "SBC_WATCH": 1,
}

_SOURCE_LABEL_CN = {
    "TDX_EXPORT": "TDX导入",
    "MANUAL": "手动登记",
    "TRADE_RECORDS": "交易记录",
    "PAPER_ACCOUNT": "模拟账户",
    "SBC_WATCH": "SBC盯盘",
}

_INDEX_CODES = frozenset({"999999", "000001", "399001", "399006", "399005", "000300", "000688", "000016"})

_MANUAL_LOCK = threading.Lock()
_TDX_SCAN_CACHE: Dict[str, Tuple[Tuple[str, float, int], List["HoldingRecord"]]] = {}


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _norm_code6(raw: Any) -> str:
    s = str(raw or "").strip().split(".")[0]
    low = s.lower()
    if len(low) >= 8 and low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
        return low[2:].zfill(6)
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    if len(digits) == 7 and digits[0] in ("0", "1", "2"):
        return digits[1:].zfill(6)
    if len(digits) > 6:
        digits = digits[-6:]
    return digits.zfill(6)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        s = str(val).strip().replace(",", "").replace("%", "")
        if not s or s in ("-", "--", "nan", "NaN", "None"):
            return default
        fv = float(s)
        return fv if math.isfinite(fv) else default
    except (TypeError, ValueError):
        return default


def _norm_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def _resolve_manual_holdings_path(path: Optional[str | Path] = None) -> Path:
    if path is not None:
        return Path(path)
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("manual_holdings.json", get_app_root()))
    except Exception:
        import tempfile
        return Path(tempfile.gettempdir()) / "manual_holdings.json"


def _resolve_app_root(root_dir: Optional[str | Path] = None) -> Path:
    if root_dir:
        return Path(root_dir)
    try:
        from sys_utils import get_app_root
        return Path(get_app_root())
    except Exception:
        return Path(os.path.dirname(os.path.abspath(sys.executable)))


@dataclass
class HoldingRecord:
    code: str
    name: str = ""
    cost_price: float = 0.0
    shares: float = 0.0
    buy_date: str = ""
    sources: List[str] = field(default_factory=list)
    primary_source: str = "MANUAL"
    note: str = ""
    target_stop_price: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# 1. TDX 导出文本 / CSV / TSV / 固定列宽只读解析
# ---------------------------------------------------------------------------
def _decode_bytes_auto(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("gb18030", errors="ignore")


def _parse_rows_from_text(text: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """从文本自动识别表头行并解析为 [{col: val}]，兼容 Tab / CSV / 固定列宽文本。"""
    raw_lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("-")]
    if not raw_lines:
        return [], []

    header_idx = -1
    for i, ln in enumerate(raw_lines):
        if ("证券代码" in ln or "股票代码" in ln or re.search(r"(?:^|\s|,|\t)代码(?:$|\s|,|\t)", ln)):
            if any(
                k in ln
                for k in (
                    "成本价", "保本价", "买入均价", "股票余额", "持仓数量", "当前持仓", "可用余额",
                    "成交日期", "成交价格", "成交数量", "委托类别", "买卖标志", "操作",
                )
            ):
                header_idx = i
                break

    if header_idx < 0:
        return [], []

    header_line = raw_lines[header_idx]
    body_lines = raw_lines[header_idx + 1:]

    # 模式 A: Tab 分隔
    if "\t" in header_line:
        headers = [h.strip() for h in header_line.split("\t")]
        rows: List[Dict[str, str]] = []
        for ln in body_lines:
            parts = [p.strip() for p in ln.split("\t")]
            if len(parts) < 2:
                continue
            rows.append({headers[i]: (parts[i] if i < len(parts) else "") for i in range(len(headers)) if headers[i]})
        return headers, rows

    # 模式 B: CSV 逗号分隔
    if header_line.count(",") >= 3:
        reader = csv.reader(io.StringIO("\n".join([header_line] + body_lines)))
        all_rows = list(reader)
        if not all_rows:
            return [], []
        headers = [h.strip() for h in all_rows[0]]
        rows = []
        for parts in all_rows[1:]:
            if len(parts) < 2:
                continue
            rows.append({headers[i]: (parts[i].strip() if i < len(parts) else "") for i in range(len(headers)) if headers[i]})
        return headers, rows

    # 模式 C: 通达信经典固定列宽文本（按 GBK 字节偏移精确切片对齐中文宽字符）
    h_bytes = header_line.encode("gb18030", errors="ignore")
    matches = list(re.finditer(rb"[^\s]+", h_bytes))
    if len(matches) < 2:
        return [], []
    col_spans = [(m.group().decode("gb18030", errors="ignore").strip(), m.start()) for m in matches]
    slices = [
        (col_spans[i][0], col_spans[i][1], col_spans[i + 1][1] if i + 1 < len(col_spans) else None)
        for i in range(len(col_spans))
    ]
    headers = [s[0] for s in slices]
    rows = []
    for ln in body_lines:
        # 优先按字节切片，若列对齐失败且字段数一致则回退空白分割
        lb = ln.encode("gb18030", errors="ignore")
        row: Dict[str, str] = {}
        for name, start, end in slices:
            seg = lb[start:end] if end is not None else lb[start:]
            row[name] = seg.decode("gb18030", errors="ignore").strip()
        code_cand = _pick_field(row, ("证券代码", "股票代码", "代码"))
        if not _norm_code6(code_cand):
            parts = ln.split()
            if len(parts) >= len(headers):
                row = {headers[i]: parts[i].strip() for i in range(len(headers))}
        rows.append(row)
    return headers, rows


def _pick_field(row: Dict[str, str], keys: Tuple[str, ...]) -> str:
    for k in keys:
        if k in row and str(row[k]).strip() != "":
            return str(row[k]).strip()
    return ""


def parse_tdx_clipboard_text(text: str, source_tag: str = "TDX_EXPORT") -> List[HoldingRecord]:
    """解析用户从通达信持仓/成交/交割单表格复制或导出的文本。"""
    if not text or not str(text).strip():
        return []
    headers, rows = _parse_rows_from_text(str(text))
    if not headers or not rows:
        return []

    h_joined = " ".join(headers)
    is_trade_log = any(k in h_joined for k in ("成交日期", "委托类别", "买卖标志", "发生日期")) and any(
        k in h_joined for k in ("成交数量", "成交价格", "成交均价")
    )

    if is_trade_log:
        return _reduce_trades_to_holdings(rows, source_tag=source_tag)

    # 持仓快照表
    out: List[HoldingRecord] = []
    today_s = datetime.now().strftime("%Y-%m-%d")
    for r in rows:
        raw_code = _pick_field(r, ("证券代码", "股票代码", "代码"))
        code = _norm_code6(raw_code)
        if not code or len(code) != 6 or code in _INDEX_CODES:
            continue
        shares = _safe_float(_pick_field(r, ("股票余额", "持仓数量", "当前持仓", "证券数量", "股份余额", "数量", "可用余额")))
        if shares <= 0.0:
            continue
        cost = _safe_float(_pick_field(r, ("成本价", "保本价", "买入均价", "参考成本价", "持仓成本")))
        name = _pick_field(r, ("证券名称", "股票名称", "名称"))
        buy_date = _norm_date(_pick_field(r, ("买入日期", "建仓日期", "首买日期", "日期")))
        out.append(HoldingRecord(
            code=code,
            name=name or code,
            cost_price=round(cost, 4),
            shares=shares,
            buy_date=buy_date,
            sources=[source_tag],
            primary_source=source_tag,
        ))
    return out


def _reduce_trades_to_holdings(rows: List[Dict[str, str]], source_tag: str = "TDX_EXPORT") -> List[HoldingRecord]:
    """将成交/交割单明细按时间顺序归集为净持仓（加权平均成本 + 最近买入日）。"""
    events: List[Tuple[str, str, Dict[str, str]]] = []
    for r in rows:
        raw_code = _pick_field(r, ("证券代码", "股票代码", "代码"))
        code = _norm_code6(raw_code)
        if not code or len(code) != 6 or code in _INDEX_CODES:
            continue
        d = _norm_date(_pick_field(r, ("成交日期", "发生日期", "日期")))
        t = _pick_field(r, ("成交时间", "时间"))
        events.append((d, t, r))
    events.sort(key=lambda x: (x[0], x[1]))

    positions: Dict[str, Dict[str, Any]] = {}
    for d, _t, r in events:
        code = _norm_code6(_pick_field(r, ("证券代码", "股票代码", "代码")))
        name = _pick_field(r, ("证券名称", "股票名称", "名称"))
        act = _pick_field(r, ("委托类别", "买卖标志", "操作", "摘要", "业务名称"))
        qty = abs(_safe_float(_pick_field(r, ("成交数量", "发生数量", "数量"))))
        px = _safe_float(_pick_field(r, ("成交价格", "成交均价", "价格")))
        if qty <= 0.0:
            continue

        is_buy = any(k in act for k in ("买", "BUY", "买入", "证券买入", "申购中签"))
        is_sell = any(k in act for k in ("卖", "SELL", "卖出", "证券卖出"))
        if not is_buy and not is_sell:
            continue

        pos = positions.setdefault(code, {"name": name or code, "shares": 0.0, "cost_sum": 0.0, "buy_date": d})
        if name:
            pos["name"] = name
        if is_buy:
            pos["shares"] += qty
            if px > 0.0:
                pos["cost_sum"] += qty * px
            if d:
                pos["buy_date"] = d
        else:
            prev_sh = pos["shares"]
            if prev_sh <= 0.0:
                continue
            avg_c = pos["cost_sum"] / prev_sh if prev_sh > 0 else 0.0
            new_sh = max(0.0, prev_sh - qty)
            pos["shares"] = new_sh
            pos["cost_sum"] = new_sh * avg_c

    out: List[HoldingRecord] = []
    for code, pos in positions.items():
        sh = float(pos["shares"])
        if sh <= 0.5:
            continue
        cost = (pos["cost_sum"] / sh) if sh > 0 else 0.0
        out.append(HoldingRecord(
            code=code,
            name=str(pos["name"] or code),
            cost_price=round(cost, 4),
            shares=sh,
            buy_date=str(pos["buy_date"] or ""),
            sources=[source_tag],
            primary_source=source_tag,
        ))
    return out


def parse_tdx_export_file(file_path: str | Path) -> List[HoldingRecord]:
    """只读解析通达信导出的持仓/成交/交割单文件 (.txt/.csv/.tsv)。"""
    p = Path(file_path)
    if not p.is_file():
        return []
    try:
        raw = p.read_bytes()
        text = _decode_bytes_auto(raw)
        return parse_tdx_clipboard_text(text, source_tag="TDX_EXPORT")
    except Exception as exc:
        logger.debug("[HoldingsSyncHub] 解析 TDX 导出文件失败 (%s): %s", p, exc)
        return []


def read_tdx_blk_codes(blk_path: str | Path) -> List[str]:
    """只读解析通达信 .blk 板块文件为 6 位股票代码列表。"""
    p = Path(blk_path)
    if not p.is_file():
        return []
    codes: List[str] = []
    seen = set()
    try:
        for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = ln.strip()
            if not s:
                continue
            c = _norm_code6(s)
            if c and len(c) == 6 and c not in _INDEX_CODES and c not in seen:
                seen.add(c)
                codes.append(c)
    except Exception as exc:
        logger.debug("[HoldingsSyncHub] 读取 .blk 失败 (%s): %s", p, exc)
    return codes


def scan_tdx_export_dirs(dirs: Optional[List[str | Path]] = None) -> List[HoldingRecord]:
    """自动只读扫描常见目录下最新的持仓/成交/交割单导出文件（按 mtime 缓存）。"""
    scan_dirs: List[Path] = []
    if dirs:
        scan_dirs = [Path(d) for d in dirs]
    elif not _is_pytest():
        home_docs = Path(os.path.expanduser("~")) / "Documents"
        scan_dirs = [home_docs / "TDX", home_docs]

    keywords = ("持仓", "成交", "交割")
    best_file: Optional[Tuple[float, int, Path]] = None
    for d in scan_dirs:
        if not d.is_dir():
            continue
        try:
            for entry in d.iterdir():
                if not entry.is_file():
                    continue
                if entry.suffix.lower() not in (".txt", ".csv", ".tsv"):
                    continue
                if not any(kw in entry.name for kw in keywords):
                    continue
                st = entry.stat()
                cand = (float(st.st_mtime), int(st.st_size), entry)
                if best_file is None or cand[0] > best_file[0]:
                    best_file = cand
        except OSError:
            continue

    if best_file is None:
        return []

    mtime, size, fp = best_file
    cache_key = str(fp)
    sig = (cache_key, mtime, size)
    hit = _TDX_SCAN_CACHE.get(cache_key)
    if hit is not None and hit[0] == sig:
        return [HoldingRecord(**r.to_dict()) for r in hit[1]]

    recs = parse_tdx_export_file(fp)
    _TDX_SCAN_CACHE[cache_key] = (sig, recs)
    return [HoldingRecord(**r.to_dict()) for r in recs]


# ---------------------------------------------------------------------------
# 2. 手动实盘持仓原子持久化
# ---------------------------------------------------------------------------
def load_manual_holdings(path: Optional[str | Path] = None) -> List[HoldingRecord]:
    fp = _resolve_manual_holdings_path(path)
    if not fp.is_file():
        return []
    try:
        with _MANUAL_LOCK:
            data = json.loads(fp.read_text(encoding="utf-8"))
        items = data.get("holdings", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        out: List[HoldingRecord] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            code = _norm_code6(it.get("code"))
            if not code or len(code) != 6:
                continue
            out.append(HoldingRecord(
                code=code,
                name=str(it.get("name") or code),
                cost_price=_safe_float(it.get("cost_price")),
                shares=_safe_float(it.get("shares"), 100.0),
                buy_date=_norm_date(it.get("buy_date")),
                sources=list(it.get("sources") or ["MANUAL"]),
                primary_source=str(it.get("primary_source") or "MANUAL"),
                note=str(it.get("note") or ""),
                target_stop_price=_safe_float(it.get("target_stop_price")),
            ))
        return out
    except Exception as exc:
        logger.debug("[HoldingsSyncHub] 读取手动持仓失败: %s", exc)
        return []


def _save_manual_holdings(records: List[HoldingRecord], path: Optional[str | Path] = None) -> bool:
    fp = _resolve_manual_holdings_path(path)
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "holdings": [r.to_dict() for r in records],
        }
        tmp = fp.with_suffix(fp.suffix + ".tmp")
        with _MANUAL_LOCK:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(fp))
        return True
    except Exception as exc:
        logger.warning("[HoldingsSyncHub] 保存手动持仓失败: %s", exc)
        return False


def upsert_manual_holding(
    code: str,
    name: str = "",
    cost_price: float = 0.0,
    shares: float = 100.0,
    buy_date: str = "",
    note: str = "",
    target_stop_price: float = 0.0,
    source_tag: str = "MANUAL",
    path: Optional[str | Path] = None,
) -> bool:
    c = _norm_code6(code)
    if not c or len(c) != 6:
        return False
    records = load_manual_holdings(path)
    bdate = _norm_date(buy_date) or datetime.now().strftime("%Y-%m-%d")
    found = False
    for r in records:
        if r.code == c:
            if name:
                r.name = str(name)
            if cost_price > 0:
                r.cost_price = round(float(cost_price), 4)
            if shares > 0:
                r.shares = float(shares)
            r.buy_date = bdate
            if note:
                r.note = str(note)
            if target_stop_price >= 0:
                r.target_stop_price = round(float(target_stop_price), 4)
            if source_tag not in r.sources:
                r.sources.append(source_tag)
            r.primary_source = source_tag
            found = True
            break
    if not found:
        records.append(HoldingRecord(
            code=c,
            name=str(name or c),
            cost_price=round(float(cost_price or 0.0), 4),
            shares=float(shares or 100.0),
            buy_date=bdate,
            sources=[source_tag],
            primary_source=source_tag,
            note=str(note or ""),
            target_stop_price=round(float(target_stop_price or 0.0), 4),
        ))
    return _save_manual_holdings(records, path)


def remove_manual_holding(code: str, path: Optional[str | Path] = None) -> bool:
    c = _norm_code6(code)
    if not c:
        return False
    records = [r for r in load_manual_holdings(path) if r.code != c]
    return _save_manual_holdings(records, path)


# ---------------------------------------------------------------------------
# 3. 既有生产库只读聚合
# ---------------------------------------------------------------------------
def _load_trade_records_open(trading_signals_db: Path) -> List[HoldingRecord]:
    if not trading_signals_db.is_file():
        return []
    out: List[HoldingRecord] = []
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{trading_signals_db}?mode=ro", uri=True, timeout=2.0)
        rows = conn.execute(
            """
            SELECT code, name, buy_price, buy_amount, buy_date, buy_reason
            FROM trade_records
            WHERE status = 'OPEN'
            ORDER BY buy_date DESC
            """
        ).fetchall()
        for code, name, bpx, bamt, bdate, reason in rows:
            c = _norm_code6(code)
            if not c or len(c) != 6 or c in _INDEX_CODES:
                continue
            out.append(HoldingRecord(
                code=c,
                name=str(name or c),
                cost_price=_safe_float(bpx),
                shares=_safe_float(bamt, 100.0),
                buy_date=_norm_date(bdate),
                sources=["TRADE_RECORDS"],
                primary_source="TRADE_RECORDS",
                note=str(reason or "")[:80],
            ))
    except Exception as exc:
        logger.debug("[HoldingsSyncHub] 读取 trade_records 失败: %s", exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


def _load_paper_positions(paper_state_path: Path) -> List[HoldingRecord]:
    if not paper_state_path.is_file():
        return []
    try:
        data = json.loads(paper_state_path.read_text(encoding="utf-8"))
        pos_map = data.get("positions", {}) if isinstance(data, dict) else {}
        trade_date = _norm_date(data.get("trade_date")) if isinstance(data, dict) else ""
        out: List[HoldingRecord] = []
        for raw_code, v in (pos_map.items() if isinstance(pos_map, dict) else ()):
            if not isinstance(v, dict):
                continue
            c = _norm_code6(raw_code)
            if not c or len(c) != 6 or c in _INDEX_CODES:
                continue
            cost = _safe_float(v.get("entry_price") or v.get("avg_cost") or v.get("cost_price"))
            shares = _safe_float(v.get("shares") or v.get("qty") or v.get("quantity"), 100.0)
            bdate = _norm_date(v.get("entry_date") or v.get("buy_date"))
            out.append(HoldingRecord(
                code=c,
                name=str(v.get("name") or c),
                cost_price=round(cost, 4),
                shares=shares,
                buy_date=bdate,
                sources=["PAPER_ACCOUNT"],
                primary_source="PAPER_ACCOUNT",
                note=str(v.get("strategy") or v.get("source") or "模拟持仓"),
            ))
        return out
    except Exception as exc:
        logger.debug("[HoldingsSyncHub] 读取 paper_account_state.json 失败: %s", exc)
        return []


def _load_sbc_watch_codes(sbc_cfg_path: Path) -> List[HoldingRecord]:
    if not sbc_cfg_path.is_file():
        return []
    try:
        data = json.loads(sbc_cfg_path.read_text(encoding="utf-8"))
        wins = data.get("sbc_holdings_windows", []) if isinstance(data, dict) else []
        out: List[HoldingRecord] = []
        seen = set()
        for w in wins:
            if not isinstance(w, dict):
                continue
            c = _norm_code6(w.get("code"))
            if not c or len(c) != 6 or c in _INDEX_CODES or c in seen:
                continue
            seen.add(c)
            out.append(HoldingRecord(
                code=c,
                name=c,
                cost_price=0.0,
                shares=0.0,
                buy_date="",
                sources=["SBC_WATCH"],
                primary_source="SBC_WATCH",
                note="SBC持仓盯盘窗口",
            ))
        return out
    except Exception as exc:
        logger.debug("[HoldingsSyncHub] 读取 SBC 持仓配置失败: %s", exc)
        return []


def sync_all_holdings(
    *,
    root_dir: Optional[str | Path] = None,
    trading_signals_db: Optional[str | Path] = None,
    paper_state_path: Optional[str | Path] = None,
    sbc_config_path: Optional[str | Path] = None,
    manual_holdings_path: Optional[str | Path] = None,
    tdx_export_dirs: Optional[List[str | Path]] = None,
    tdx_records: Optional[List[HoldingRecord]] = None,
    include_sbc_watch: bool = True,
) -> List[HoldingRecord]:
    """按优先级 TDX_EXPORT > MANUAL > TRADE_RECORDS > PAPER_ACCOUNT > SBC_WATCH 合并多源持仓。"""
    root = _resolve_app_root(root_dir)
    ts_db = Path(trading_signals_db) if trading_signals_db else (root / "trading_signals.db")
    pp = Path(paper_state_path) if paper_state_path else (root / "logs" / "paper_account_state.json")
    sbc = Path(sbc_config_path) if sbc_config_path else (root / "config" / "sbc_launcher_holdings_layout.json")

    batches: List[HoldingRecord] = []
    if tdx_records:
        batches.extend(tdx_records)
    else:
        batches.extend(scan_tdx_export_dirs(tdx_export_dirs))
    batches.extend(load_manual_holdings(manual_holdings_path))
    batches.extend(_load_trade_records_open(ts_db))
    batches.extend(_load_paper_positions(pp))
    if include_sbc_watch:
        batches.extend(_load_sbc_watch_codes(sbc))

    merged: Dict[str, HoldingRecord] = {}
    for rec in batches:
        c = _norm_code6(rec.code)
        if not c or c in _INDEX_CODES:
            continue
        cur = merged.get(c)
        if cur is None:
            merged[c] = HoldingRecord(
                code=c,
                name=rec.name or c,
                cost_price=rec.cost_price,
                shares=rec.shares,
                buy_date=rec.buy_date,
                sources=list(dict.fromkeys(rec.sources or [rec.primary_source])),
                primary_source=rec.primary_source,
                note=rec.note,
                target_stop_price=rec.target_stop_price,
            )
            continue

        for s in (rec.sources or [rec.primary_source]):
            if s and s not in cur.sources:
                cur.sources.append(s)

        new_prio = _SOURCE_PRIORITY.get(rec.primary_source, 0)
        cur_prio = _SOURCE_PRIORITY.get(cur.primary_source, 0)
        if new_prio > cur_prio:
            if rec.cost_price > 0:
                cur.cost_price = rec.cost_price
            if rec.shares > 0:
                cur.shares = rec.shares
            if rec.buy_date:
                cur.buy_date = rec.buy_date
            if rec.name and rec.name != c:
                cur.name = rec.name
            if rec.note:
                cur.note = rec.note
            if rec.target_stop_price > 0:
                cur.target_stop_price = rec.target_stop_price
            cur.primary_source = rec.primary_source
        else:
            if cur.cost_price <= 0 and rec.cost_price > 0:
                cur.cost_price = rec.cost_price
            if (not cur.name or cur.name == c) and rec.name and rec.name != c:
                cur.name = rec.name
            if not cur.buy_date and rec.buy_date:
                cur.buy_date = rec.buy_date
            if cur.target_stop_price <= 0 and rec.target_stop_price > 0:
                cur.target_stop_price = rec.target_stop_price

    out = list(merged.values())
    out.sort(key=lambda r: (-_SOURCE_PRIORITY.get(r.primary_source, 0), r.buy_date or "0000-00-00", r.code), reverse=False)
    return out


# ---------------------------------------------------------------------------
# 4. 买后结构诊断（结合实时行情 + VWAP + 潮汐退潮 + T+1 约束）
# ---------------------------------------------------------------------------
def _extract_quote_row(live_df: Any, code: str) -> Dict[str, Any]:
    if live_df is None or getattr(live_df, "empty", True):
        return {}
    try:
        idx = live_df.index
        row = None
        if code in idx:
            row = live_df.loc[code]
            if hasattr(row, "iloc") and getattr(row, "ndim", 1) > 1:
                row = row.iloc[0]
        elif hasattr(live_df, "columns") and "code" in live_df.columns:
            col_s = live_df["code"].astype(str).str.strip().str.zfill(6)
            sub = live_df.loc[col_s == code]
            if not getattr(sub, "empty", True):
                row = sub.iloc[0]
        if row is None:
            return {}

        def _g(keys: Tuple[str, ...]) -> float:
            for k in keys:
                try:
                    v = row.get(k) if hasattr(row, "get") else row[k]
                except Exception:
                    v = None
                fv = _safe_float(v, 0.0)
                if fv != 0.0:
                    return fv
            return 0.0

        name = ""
        try:
            name = str(row.get("name", "") if hasattr(row, "get") else row["name"]).strip()
        except Exception:
            name = ""
        return {
            "name": name,
            "price": _g(("trade", "price", "close", "now")),
            "open": _g(("open",)),
            "high": _g(("high",)),
            "low": _g(("low",)),
            "vwap": _g(("vwap", "nclose", "twap")),
            "prev_close": _g(("llastp", "prev_close", "last_close")),
            "day_pct": _g(("percent", "pct", "change_pct", "chg", "day_pct")),
        }
    except Exception:
        return {}


def _calc_days_held(buy_date: str, today_s: str) -> int:
    if not buy_date:
        return 1
    bd = _norm_date(buy_date)
    if not bd:
        return 1
    if bd >= today_s:
        return 0
    try:
        d0 = datetime.strptime(bd, "%Y-%m-%d").date()
        d1 = datetime.strptime(today_s, "%Y-%m-%d").date()
        return max(1, (d1 - d0).days)
    except Exception:
        return 1


def evaluate_holdings_structure(
    holdings: List[HoldingRecord],
    *,
    live_df: Any = None,
    minute_day_ohlc: Optional[Dict[str, Tuple[List[str], Dict[str, Tuple[float, float, float, float]]]]] = None,
    catcher_engine: Any = None,
    today_str: Optional[str] = None,
    hhmm_int: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """对全部持仓计算实时结构四态、VWAP 位置、最高浮盈回吐及失效止损位。"""
    from ats.unified_signal_ledger import evaluate_post_entry_exit_advice, _is_wide_limit_board

    now_dt = datetime.now()
    today_s = today_str or now_dt.strftime("%Y-%m-%d")
    hhmm = int(hhmm_int if hhmm_int is not None else (now_dt.hour * 100 + now_dt.minute))

    results: List[Dict[str, Any]] = []
    for h in holdings:
        code = _norm_code6(h.code)
        q = _extract_quote_row(live_df, code)

        curr_px = float(q.get("price") or 0.0)
        open_px = float(q.get("open") or 0.0)
        hi_px = float(q.get("high") or 0.0)
        vwap_px = float(q.get("vwap") or 0.0)
        prev_c = float(q.get("prev_close") or 0.0)
        day_pct = float(q.get("day_pct") or 0.0)
        name = q.get("name") or h.name or code

        # 回退到分钟缓存补齐收盘价/昨收/买后最高价
        max_high_since = hi_px
        if minute_day_ohlc and code in minute_day_ohlc:
            ds_list, dm = minute_day_ohlc[code]
            if ds_list:
                last_bar = dm[ds_list[-1]]
                if curr_px <= 0.0:
                    curr_px = last_bar[3]
                if open_px <= 0.0:
                    open_px = last_bar[0]
                if hi_px <= 0.0:
                    hi_px = last_bar[1]
                if prev_c <= 0.0 and len(ds_list) >= 2:
                    prev_c = dm[ds_list[-2]][3]
                if day_pct == 0.0 and prev_c > 0.0 and curr_px > 0.0:
                    day_pct = round((curr_px / prev_c - 1.0) * 100.0, 2)
                for ds in ds_list:
                    if not h.buy_date or ds >= h.buy_date:
                        max_high_since = max(max_high_since, dm[ds][1])

        # 叠加潮汐退潮状态
        ebb_level = 0
        ebb_label = ""
        ebb_reason = ""
        sector_name = ""
        if catcher_engine is not None and hasattr(catcher_engine, "get_stock_alignment"):
            try:
                al = catcher_engine.get_stock_alignment(code) or {}
                ebb_level = int(al.get("ebb_level") or 0)
                ebb_label = str(al.get("ebb_label") or "")
                ebb_reason = str(al.get("ebb_reason") or "")
                sector_name = str(al.get("current_sector") or "")
            except Exception:
                pass

        cost = float(h.cost_price or 0.0)
        days_held = _calc_days_held(h.buy_date, today_s)
        hard_stop_pct = -5.0 if _is_wide_limit_board(code) else -3.5

        if cost > 0.0 and curr_px > 0.0:
            pnl_pct = round((curr_px / cost - 1.0) * 100.0, 2)
            peak = max(max_high_since, curr_px, cost)
            max_pnl_pct = round((peak / cost - 1.0) * 100.0, 2)
            giveback_pct = round(max(0.0, max_pnl_pct - pnl_pct), 2)
            adv = evaluate_post_entry_exit_advice(
                code=code,
                entry_price=cost,
                current_price=curr_px,
                open_price=open_px,
                vwap=vwap_px,
                max_high_since_entry=peak,
                days_held=days_held,
                hhmm_int=hhmm,
                prev_close=prev_c,
                hard_stop_pct=hard_stop_pct,
                sector_weakening=(ebb_level >= 1),
            )
            advice_action = str(adv.get("action") or "HOLD")
            advice_state = str(adv.get("holding_state") or "HOLD_INTACT")
            advice_reason = str(adv.get("reason") or "")
        else:
            pnl_pct = 0.0
            max_pnl_pct = 0.0
            giveback_pct = 0.0
            advice_action = "HOLD"
            advice_state = "WATCH_ONLY" if cost <= 0.0 else "NO_QUOTE"
            advice_reason = "无成本价仅盯结构" if cost <= 0.0 else "暂无实时报价"

        # 合成四态指令标签
        if days_held <= 0 and cost > 0.0:
            status_code = "T0_LOCKED"
            status_label = "🔒 今日T+0锁定"
            if curr_px > 0.0 and vwap_px > 0.0 and curr_px < vwap_px:
                action_hint = "偏弱:破VWAP,盯明日开盘"
            elif ebb_level >= 2:
                action_hint = "警示:退潮破位,明日优先防"
            else:
                action_hint = "持有观察,次日按VWAP分流"
        elif advice_state in ("HARD_STOP",) or advice_action == "STOP_LOSS" or ebb_level >= 2:
            status_code = "STOP_LOSS"
            status_label = "🔴 破位/主杀·立即止损"
            action_hint = ebb_reason or advice_reason or "触及风控/退潮破位"
        elif advice_action in ("TAKE_PROFIT", "TIME_STOP") or ebb_level == 1:
            status_code = "TAKE_PROFIT"
            status_label = "🟡 滞涨/回吐·锁盈减仓"
            action_hint = ebb_reason or advice_reason or "高位分歧/回吐保护"
        else:
            status_code = "HOLD"
            status_label = "🟢 结构完好·持有"
            action_hint = "站稳结构" if (vwap_px <= 0.0 or curr_px >= vwap_px) else "低于VWAP留意支撑"

        vwap_bias = round((curr_px / vwap_px - 1.0) * 100.0, 2) if (curr_px > 0.0 and vwap_px > 0.0) else 0.0
        invalid_candidates = []
        if h.target_stop_price > 0.0:
            invalid_candidates.append(h.target_stop_price)
        if cost > 0.0:
            invalid_candidates.append(round(cost * (1.0 + hard_stop_pct / 100.0), 2))
        if vwap_px > 0.0:
            invalid_candidates.append(round(vwap_px * 0.995, 2))
        invalid_px = max(invalid_candidates) if invalid_candidates else 0.0

        results.append({
            "code": code,
            "name": name,
            "primary_source": h.primary_source,
            "source_label": _SOURCE_LABEL_CN.get(h.primary_source, h.primary_source),
            "sources": list(h.sources),
            "buy_date": h.buy_date,
            "days_held": days_held,
            "cost_price": round(cost, 2),
            "shares": h.shares,
            "current_price": round(curr_px, 2),
            "day_pct": round(day_pct, 2),
            "vwap": round(vwap_px, 2),
            "vwap_bias_pct": vwap_bias,
            "pnl_pct": pnl_pct,
            "max_pnl_pct": max_pnl_pct,
            "giveback_pct": giveback_pct,
            "ebb_level": ebb_level,
            "ebb_label": ebb_label,
            "sector": sector_name,
            "status_code": status_code,
            "status_label": status_label,
            "action_hint": action_hint,
            "invalid_price": round(invalid_px, 2),
            "note": h.note,
        })

    # 排序: 止损 > 锁盈 > T0锁定 > 持有
    _ord = {"STOP_LOSS": 0, "TAKE_PROFIT": 1, "T0_LOCKED": 2, "HOLD": 3}
    results.sort(key=lambda x: (_ord.get(x["status_code"], 9), x["pnl_pct"]))
    return results

"""复用TDX已发生的原始财务响应；不发请求，不接收默认股本或总股本替代值。"""
from datetime import datetime, timezone, timedelta
import logging
import threading

from ats.fusion.selection_evidence import number

_CACHE = {}
_LOCK = threading.Lock()
_TZ = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


def publish_native_finance(code, raw, now=None):
    try:
        now = datetime.now(_TZ).timestamp() if now is None else now
        code = str(code)
        if not isinstance(raw, dict) or len(code) != 6 or not code.isdigit():
            return False
        shares = number(raw.get("liutongguben"))
        updated = number(raw.get("updated_date"))
        if shares is None or shares <= 0 or updated is None:
            return False
        date = datetime.strptime(str(int(updated)), "%Y%m%d").replace(tzinfo=_TZ)
        if date.timestamp() > now:
            return False
        record = dict(code=code, source="tdx.finance_info", units="shares", float_shares=shares,
                      source_ts=date.timestamp(), available_ts=now, updated_date=date.strftime("%Y-%m-%d"))
        with _LOCK:
            _CACHE[str(code)] = record
        return True
    except (ValueError, TypeError, OverflowError, OSError):
        logger.debug("[FinanceEvidence] 原始股本证据无效 code=%s", code, exc_info=True)
        return False


def merge_cap(view, code, price, quote_ts, now, retained=None):
    """用实际股本×当前有效价计算市值；证据有效24小时，绝不回填历史。"""
    result = dict(view)
    with _LOCK:
        proof = dict(_CACHE.get(str(code)) or retained or {})
    shares = number(proof.get("float_shares"))
    available, source_ts = number(proof.get("available_ts")), number(proof.get("source_ts"))
    price, quote_ts = number(price), number(quote_ts)
    if (proof.get("code") == str(code) and proof.get("source") == "tdx.finance_info" and proof.get("units") == "shares"
            and shares is not None and shares > 0 and available is not None and 0 <= now - available <= 86400
            and source_ts is not None and 0 < source_ts <= available
            and price is not None and price > 0 and quote_ts is not None and 0 <= now - quote_ts <= 60):
        cap = shares * price
        result.update(float_cap_yuan=cap, preferred_cap=5e9 <= cap <= 1e10, large_cap_guide=cap > 1e10,
                      cap_source="tdx.finance_info × same_day_quote", native_finance=proof)
    return result

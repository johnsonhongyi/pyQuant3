"""55188本地快照只读桥：只归档热点/原因用于后验展示，不请求网络、不删除缓存。"""
import logging
import pickle
import time
from pathlib import Path

from ats.fusion.selection_evidence import write_snapshot, trade_day, number

logger = logging.getLogger(__name__)


class PosthocCache:
    def __init__(self):
        self.signature = None
        self.last_error = -1e9

    def refresh(self, directory, ts, path=None):
        try:
            if path is None:
                from scraper_55188 import CACHE_FILE
                path = CACHE_FILE
            from sys_utils import safe_resolve_path
            path = Path(safe_resolve_path(path))
            if not path.is_file():
                return
            stat = path.stat()
            signature = (str(path), stat.st_mtime_ns, stat.st_size)
            if signature == self.signature or stat.st_mtime > ts:
                return
            import pandas as pd
            frame = pd.read_pickle(path)
            if not isinstance(frame, pd.DataFrame):
                raise ValueError("55188快照不是DataFrame")
            records = []
            for index, row in frame.iterrows():
                code = str(row.get("code", index)).split(".")[0].zfill(6)
                if len(code) != 6 or not code.isdigit():
                    continue
                payload = {key: str(row[key])[:500] for key in ("hot_tag", "hot_reason", "theme_name", "theme_logic", "theme_date")
                           if key in row and pd.notna(row[key])}
                payload.update(hot_rank=number(row.get("hot_rank")), cache_mtime=stat.st_mtime,
                               role="后验榜单，不能证明提前催化或真实资金流入")
                records.append(dict(code=code, kind="posthoc", source="55188.posthoc_snapshot",
                    observed_ts=ts, available_ts=ts, trade_date=trade_day(ts), payload=payload))
            if records:
                write_snapshot(directory, records, ts, dict(source="55188", role="posthoc_only"))
            self.signature = signature
        except (OSError, ValueError, TypeError, EOFError, pickle.UnpicklingError):
            if time.monotonic() - self.last_error >= 60:
                logger.warning("[PosthocEvidence] 后验缓存读取失败；保留原文件，等待重试", exc_info=True)
                self.last_error = time.monotonic()

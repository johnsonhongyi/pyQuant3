"""Pure market projections and cold archive preparation outside the GUI thread."""
import os
import shutil

import numpy as np
import pandas as pd
from PyQt6.QtCore import QThread, pyqtSignal


def distribution_projection(frame):
    if "percent" not in frame.columns:
        return None
    pcts = frame["percent"].dropna()
    bins = [-999, -8, -6, -4, -2, 0, 2, 4, 6, 8, 999]
    counts = pd.cut(pcts, bins=bins).value_counts().sort_index().tolist()
    up, down, flat = int((pcts > 0).sum()), int((pcts < 0).sum()), int((pcts == 0).sum())
    total = up + down + flat
    return counts, {"up": up, "down": down, "flat": flat,
                    "avg": float(pcts.mean()) if total else 0.0,
                    "temp": up / total * 100.0 if total else 0.0}


def distribution_formula_rows(frame, query_expr):
    if not query_expr or frame is None or frame.empty or "percent" not in frame:
        return pd.DataFrame()
    from stock_logic_utils import query_engine

    try:
        test_frame = frame.copy()
        aliases = {
            "价格": "close", "最新价": "close", "现价": "close", "涨幅": "pct",
            "量": "volume", "成交量": "volume", "成交额": "turnover",
            "最高": "high", "最低": "low", "开盘": "open",
            "板块": "category", "异动类型": "category", "hy": "category",
        }
        for source, target in aliases.items():
            if source in test_frame and target not in test_frame:
                test_frame[target] = test_frame[source]
        if "close" in test_frame:
            for column in ("open", "high", "low"):
                if column not in test_frame:
                    test_frame[column] = test_frame["close"]
        result = query_engine.execute(test_frame, query_expr)
        if isinstance(result, pd.DataFrame):
            return frame.loc[frame.index.intersection(result.index)]
        if isinstance(result, (pd.Series, np.ndarray, list)) and len(result) == len(frame):
            return frame[result]
    except Exception:
        import logging
        logging.getLogger(__name__).debug("Distribution formula evaluation failed", exc_info=True)
    return frame.iloc[:0]


def distribution_detail_frames(frame, buckets, query_expr):
    numeric_buckets = buckets - {999}
    if numeric_buckets and "percent" in frame:
        pct = frame["percent"]
        positions = np.flatnonzero(pct.notna().to_numpy())
        ids = np.searchsorted([-8, -6, -4, -2, 0, 2, 4, 6, 8], pct.iloc[positions], side="left")
        result = {idx: frame.iloc[positions[ids == idx]] for idx in numeric_buckets}
    else:
        result = {idx: frame.iloc[:0] for idx in numeric_buckets}
    if 999 in buckets:
        result[999] = distribution_formula_rows(frame, query_expr)
    return result


class DistributionWorker(QThread):
    ready = pyqtSignal(object, object)

    def __init__(self, frame, subscriptions=(), query_expr="", extra_cols=(), version=0):
        super().__init__()
        self.frame = frame
        self.subscriptions = set(subscriptions)
        self.query_expr = query_expr
        self.extra_cols = extra_cols
        self.version = version

    def run(self):
        import logging
        from ats.performance import measure
        from ats.ui.distribution_table import prepare_distribution_rows

        try:
            with measure('worker.distribution', self.frame, revision=self.version):
                summary = distribution_projection(self.frame)
                details = distribution_detail_frames(self.frame, self.subscriptions, self.query_expr)
                if details:
                    from global_favorites import GlobalFavoriteManager
                    favorites = GlobalFavoriteManager().get_favorite_stocks()
                    details = {idx: (df, prepare_distribution_rows(df, self.extra_cols, favorites), self.extra_cols)
                               for idx, df in details.items()}
            self.ready.emit(self.frame, (self.version, self.query_expr, summary, details))
        except Exception:
            logging.getLogger(__name__).exception("Distribution projection failed")
            self.ready.emit(self.frame, None)


class AlphaHistoryWorker(QThread):
    ready = pyqtSignal(str, object, str)

    def __init__(self, day, root):
        super().__init__()
        self.day, self.root = day, root

    def run(self):
        try:
            from ats.bounded_evaluation_store import evaluation_store
            data_dir = os.path.join(self.root, "datacsv")
            old_dir = os.path.join(self.root, "data")
            os.makedirs(data_dir, exist_ok=True)
            if os.path.isdir(old_dir) and old_dir != data_dir:
                for name in os.listdir(old_dir):
                    if name.startswith("ats_alpha_tracker_") and name.endswith(".json"):
                        target = os.path.join(data_dir, name)
                        if not os.path.exists(target):
                            shutil.copy2(os.path.join(old_dir, name), target)
            path = os.path.join(data_dir, f"ats_alpha_tracker_{self.day}.json")
            records = evaluation_store.read(path, None)
            self.ready.emit(self.day, records if isinstance(records, list) else [], "")
        except Exception as exc:
            self.ready.emit(self.day, [], str(exc))

# -*- coding: utf-8 -*-
"""四日冻结回放对比评估脚本：验证四维异动捕手 vs 旧版捕手的 15m/30m 命中率与先手提前量。"""
from __future__ import annotations

import os
import time
from typing import Dict, List, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from ats.fusion.market_tide import MINUTES, TideDay, read_industry_map, read_roster_and_anchors
from ats.fusion.replay import load_minute_cache
from ats.ui import market_tide_dialog as mtd
from ats.ui.market_tide_dialog import compute_v3_catch_items


DAYS = ("2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27")


def _eval_day(day: str, cache: dict, ind_map: dict) -> Dict[str, Dict[str, float]]:
    members, roster, anchors = read_roster_and_anchors(".", day)
    td = TideDay(day, members, roster, industry_map=ind_map, prev_anchors=anchors)
    td.import_cache(cache)
    td.calculate()
    snap = td.snapshot(include_heavy=True)
    snap_base = dict(snap)
    snap_base["stock_anomaly"] = None
    snap_base["sector_anomaly"] = None

    latest = int(snap["latest"])
    px_mat = snap["prices"]
    dp_mat = snap["day_pct_stock"]
    code_to_idx = {c: i for i, c in enumerate(snap["codes"])}

    # 仅看非ST/非极高位（当日涨幅 < 9.5% 10cm 或 < 18.5% 20cm）的可跟标的
    sample_slots = [s for s in range(10, min(latest - 15, 225), 5)]

    def _run_mode(frame_obj: dict) -> Dict[str, float]:
        hits_10 = 0
        hits_15 = 0
        hits_20 = 0
        end_rets: List[float] = []
        maes: List[float] = []
        first_seen: Dict[str, int] = {}
        n_picks = 0
        for s in sample_slots:
            items = compute_v3_catch_items(frame_obj, s)
            for it in items:
                code = it.get("lead_code", "")
                idx = code_to_idx.get(code)
                if idx is None:
                    continue
                p0 = float(px_mat[s, idx])
                if not np.isfinite(p0) or p0 <= 0.0:
                    continue
                n_picks += 1
                if code not in first_seen:
                    first_seen[code] = int(MINUTES[s])
                fwd = px_mat[s + 1:min(latest + 1, s + 16), idx]
                fin = fwd[np.isfinite(fwd) & (fwd > 0.0)]
                if not len(fin):
                    continue
                rets = (fin / p0 - 1.0) * 100.0
                mx = float(rets.max())
                mn = float(rets.min())
                if mx >= 1.0:
                    hits_10 += 1
                if mx >= 1.5:
                    hits_15 += 1
                if mx >= 2.0:
                    hits_20 += 1
                end_rets.append(float(rets[-1]))
                maes.append(mn)
        # 计算强势股（收盘 >= +5%）平均首次捕获时刻（分钟，越小越早）
        close_dp = dp_mat[latest]
        strong_indices = set(np.flatnonzero(np.isfinite(close_dp) & (close_dp >= 5.0)).tolist())
        strong_mins = [first_seen[snap["codes"][idx]] for idx in strong_indices if snap["codes"][idx] in first_seen]
        denom = max(1, len(end_rets))
        return {
            "picks": float(n_picks),
            "hit_1.0": 100.0 * hits_10 / denom,
            "hit_1.5": 100.0 * hits_15 / denom,
            "hit_2.0": 100.0 * hits_20 / denom,
            "end_ret": float(np.mean(end_rets)) if end_rets else 0.0,
            "mae": float(np.mean(maes)) if maes else 0.0,
            "strong_caught": float(len(strong_mins)),
            "avg_first_min": float(np.mean(strong_mins)) if strong_mins else 999.0,
        }

    res_base = _run_mode(snap_base)
    res_v6 = _run_mode(snap)
    return {"base": res_base, "v6": res_v6}


def main():
    t0 = time.perf_counter()
    cache = load_minute_cache(r"G:\minute_kline_cache.pkl")
    ind_map = read_industry_map()
    print(f"Loaded cache in {time.perf_counter() - t0:.2f}s")
    for day in DAYS:
        try:
            res = _eval_day(day, cache, ind_map)
        except Exception as exc:
            print(f"{day}: SKIP ({exc})")
            continue
        b, v = res["base"], res["v6"]
        lead_adv = b["avg_first_min"] - v["avg_first_min"] if (b["avg_first_min"] < 999 and v["avg_first_min"] < 999) else 0.0
        print(
            f"[{day}] BASE: hit1.0={b['hit_1.0']:.1f}% hit1.5={b['hit_1.5']:.1f}% hit2.0={b['hit_2.0']:.1f}% "
            f"end={b['end_ret']:+.2f}% mae={b['mae']:+.2f}% strong={int(b['strong_caught'])} first={b['avg_first_min']:.1f}m | "
            f"V6_4D: hit1.0={v['hit_1.0']:.1f}% hit1.5={v['hit_1.5']:.1f}% hit2.0={v['hit_2.0']:.1f}% "
            f"end={v['end_ret']:+.2f}% mae={v['mae']:+.2f}% strong={int(v['strong_caught'])} first={v['avg_first_min']:.1f}m "
            f"(提前 {lead_adv:+.1f}m)"
        )


if __name__ == "__main__":
    main()

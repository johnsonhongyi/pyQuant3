# -*- coding: utf-8 -*-
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication

from ats.fusion.market_tide import MINUTES, TideDay, TideSource
from ats.ui.market_tide_dialog import MarketTideDialog

_QAPP = None


def _get_qapp():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QAPP = app
    return app


def _build_full_scale_snapshot(n_stocks=5500, n_sectors=388):
    rng = np.random.default_rng(20261127)
    members = {}
    for i in range(n_stocks):
        code = f"{300000 + i:06d}"
        s1 = f"概念{i % (n_sectors - 40)}"
        s2 = f"概念{(i * 7 + 13) % (n_sectors - 40)}"
        members[code] = (f"股{i}", f"{s1};{s2}")
    ind_map = {f"{300000 + i:06d}": f"行业{(i % 40)}" for i in range(n_stocks)}

    t0 = time.perf_counter()
    td = TideDay("2026-11-26", members, "2026-11-25", industry_map=ind_map)
    n_t = len(MINUTES)
    base_px = rng.uniform(8.0, 60.0, size=(1, n_stocks)).astype(np.float32)
    drift = rng.normal(0.0002, 0.004, size=(n_t, n_stocks)).astype(np.float32)
    px_mat = np.cumprod(1.0 + drift, axis=0) * base_px
    idx_stocks = np.arange(n_stocks, dtype=np.int64)
    for t in range(n_t):
        sec = int(MINUTES[t]) * 60 + 59
        td.insert(idx_stocks, np.full(n_stocks, sec, dtype=np.int64), px_mat[t])
    td.calculate()
    build_ms = (time.perf_counter() - t0) * 1000.0
    return td, td.snapshot(), build_ms


def test_market_tide_dialog_interaction_and_lifecycle(tmp_path):
    _get_qapp()
    members = {f"300{i:03d}": (f"股{i}", "CPO" if i < 10 else "芯片") for i in range(20)}
    ind_map = {f"300{i:03d}": "通信-通信设备" for i in range(10)}
    td = TideDay("2026-11-26", members, "2026-11-25", industry_map=ind_map)
    s5 = int(MINUTES[5]) * 60 + 59
    s10 = int(MINUTES[10]) * 60 + 59
    idx = np.arange(20)
    td.insert(idx, np.full(20, s5), np.full(20, 10.0))
    td.insert(idx, np.full(20, s10), np.where(idx < 10, 10.4, 10.1))
    td.calculate()
    snap = td.snapshot()

    linked = []
    fake_host = object()
    src = TideSource(root=tmp_path, include_industry=False)
    dlg = MarketTideDialog(
        parent=fake_host,
        source=src,
        link_stock_cb=lambda c, n: linked.append((c, n)),
    )
    assert dlg.parent() is None

    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(max(0, snap["latest"]))
    dlg.slider.setValue(snap["latest"])
    dlg._draw()
    assert dlg.top.rowCount() >= 2

    dlg.kind_filter.setCurrentIndex(dlg.kind_filter.findData("industry"))
    assert dlg.top.rowCount() == 1
    assert "[行业]通信-通信设备" in str(dlg.top.data(dlg.top.index(0, 0)))

    dlg._on_stock_double_clicked(dlg.stocks.index(0, 0))
    assert len(linked) == 1 and linked[0][0].startswith("300")

    dlg.kind_filter.setCurrentIndex(0)
    dlg.plot.resize(700, 500)
    xx, yy, _ys, _c, _pr, _pk, _vi, _bi, top_ids, _lines = dlg.plot._geometry()
    assert len(top_ids) >= 1
    target_k = int(top_ids[0])
    pt = QPointF(float(xx[target_k, -1]), float(yy[target_k, -1]))
    picked = []
    dlg.plot.picked.connect(picked.append)
    ev_press = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    ev_rel = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
    )
    dlg.plot.mousePressEvent(ev_press)
    dlg.plot.mouseReleaseEvent(ev_rel)
    assert picked == [target_k]

    dlg.close()
    assert dlg._closing is True
    assert not dlg.timer.isActive()
    assert dlg.frame is None


def test_market_tide_5500_stocks_388_sectors_extreme_performance():
    app = _get_qapp()
    import psutil

    proc = psutil.Process()
    rss_before = proc.memory_info().rss

    td, snap, build_ms = _build_full_scale_snapshot(n_stocks=5500, n_sectors=388)
    n_sec = len(snap["sectors"])
    assert len(snap["codes"]) == 5500
    assert n_sec >= 380

    # 1. 后台单分钟全市场 5500 股增量更新 + 重算 + snapshot（严格递增 observed 确保每次真实计算）
    inc_times = []
    idx_stocks = np.arange(5500, dtype=np.int64)
    base_px = np.full(5500, 15.0, dtype=np.float64)
    for k in range(20):
        slot = 220 + (k % 20)
        sec = int(MINUTES[slot]) * 60 + 59
        obs = sec + k - 10
        t0 = time.perf_counter()
        td.insert(
            idx_stocks,
            np.full(5500, sec, dtype=np.int64),
            base_px * (1.0 + 0.001 * (k + 1)),
            observed=np.full(5500, obs, dtype=np.int64),
        )
        td.calculate()
        _ = td.snapshot()
        inc_times.append((time.perf_counter() - t0) * 1000.0)

    # 2. 真实显示 Qt 窗口（使用隔离空 TideSource 防止后台加载生产大缓存干扰帧率计时）
    iso_src = TideSource(include_industry=False)
    iso_src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(parent=None, source=iso_src)
    dlg.resize(1100, 660)
    dlg.show()
    app.processEvents()

    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(snap["latest"])
    dlg.slider.setValue(snap["latest"])
    dlg._draw()

    t_cold0 = time.perf_counter()
    dlg.plot.repaint()
    app.processEvents()
    cold_first_frame_ms = (time.perf_counter() - t_cold0) * 1000.0

    # 3. 拖拽旋转 30 帧（真实 LOD 投影 + QPixmap 背景光栅化 + 前景加亮）
    rot_times = []
    for i in range(30):
        t0 = time.perf_counter()
        dlg.plot.begin_lod_interaction()
        dlg.plot.angle += 0.025
        dlg.plot.tilt = 0.45 + 0.005 * (i % 10)
        dlg.plot._proj_cache = None
        dlg.plot.repaint()
        rot_times.append((time.perf_counter() - t0) * 1000.0)

    t_rest0 = time.perf_counter()
    dlg.plot._finish_lod_interaction()
    dlg.plot.repaint()
    restore_full_ms = (time.perf_counter() - t_rest0) * 1000.0

    # 4. 连续拖轴时间游标 25 帧（模拟滑块拖动 LOD 联动 + Top 5 + 成分股表重排 + 3D 绘制）
    scrub_times = []
    for slot in range(180, 205):
        t0 = time.perf_counter()
        dlg.plot.begin_lod_interaction()
        dlg.slider.setValue(slot)
        dlg.plot.repaint()
        app.processEvents()
        scrub_times.append((time.perf_counter() - t0) * 1000.0)

    # 5. 点击命中测试 + 切换板块成分股明细表 15 次
    click_times = []
    xx, yy, _ys, conn, _pr, _pk, _vi, _bi, top_ids, _lines = dlg.plot._geometry()
    target_pt = QPointF(float(xx[int(top_ids[0]), -1]), float(yy[int(top_ids[0]), -1]))
    for i in range(15):
        sec_id = (i * 19) % n_sec
        t0 = time.perf_counter()
        _ = dlg.plot._hit_test_indices(xx, yy, conn, np.arange(n_sec, dtype=np.int32), target_pt.x(), target_pt.y(), 81.0)
        dlg._select_sector_by_id(sec_id)
        dlg.plot.repaint()
        app.processEvents()
        click_times.append((time.perf_counter() - t0) * 1000.0)

    rss_delta_mb = (proc.memory_info().rss - rss_before) / (1024.0 * 1024.0)

    def _stats(arr):
        a = np.asarray(arr, dtype=np.float64)
        return float(np.percentile(a, 50)), float(np.percentile(a, 95)), float(np.percentile(a, 99))

    inc_p50, inc_p95, inc_p99 = _stats(inc_times)
    rot_p50, rot_p95, rot_p99 = _stats(rot_times)
    scr_p50, scr_p95, scr_p99 = _stats(scrub_times)
    clk_p50, clk_p95, clk_p99 = _stats(click_times)

    print(
        f"\n[MarketTide 实测基准 5500股x{n_sec}板块x242分钟] "
        f"全天构建={build_ms:.1f}ms | 首帧全精度={cold_first_frame_ms:.2f}ms | 松手恢复={restore_full_ms:.2f}ms | 内存增量={rss_delta_mb:.1f}MB\n"
        f"  inc_1m(5500股增量):   p50={inc_p50:.2f}ms, p95={inc_p95:.2f}ms, p99={inc_p99:.2f}ms\n"
        f"  rotate(LOD旋转):     p50={rot_p50:.2f}ms, p95={rot_p95:.2f}ms, p99={rot_p99:.2f}ms\n"
        f"  scrub(拖轴+双表):    p50={scr_p50:.2f}ms, p95={scr_p95:.2f}ms, p99={scr_p99:.2f}ms\n"
        f"  click_detail(命中):  p50={clk_p50:.2f}ms, p95={clk_p95:.2f}ms, p99={clk_p99:.2f}ms"
    )

    assert inc_p95 <= 1000.0
    assert rot_p95 <= 33.0
    assert scr_p95 <= 33.0
    assert clk_p95 <= 100.0
    dlg.close()

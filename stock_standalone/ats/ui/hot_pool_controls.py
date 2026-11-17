"""热榜过滤选项与有界展示；复用已有异步配置写入。"""
from contextlib import contextmanager
from PyQt6.QtCore import QSignalBlocker, Qt, QTimer
from PyQt6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QLineEdit, QPushButton, QSpinBox, QWidget

from ats.ui.hot_pool_presenter import QUICK_SIGNAL_SPECS

DEFAULTS = dict(quality="all", query="", min_score=0, limit=60, sort="priority",
                exclude_chasing=True, equity_only=True, cap_only=False, liquid_only=False,
                autosave=True, seat=0, pulse=None, quick_signals=[])

_QUALITY_ITEMS = (
    ("连续修复", "repair"),
    ("当前有效", "fresh"),
    ("成交承接优选", "preferred"),
    ("历史观察", "history"),
    ("全部标的", "all"),
)
_SEAT_BASE_ROLE = Qt.ItemDataRole.UserRole + 50
_QUICK_BTN_STYLE = (
    "QPushButton { background: rgba(30, 41, 59, 0.72); color: #94a3b8; "
    "border: 1px solid #334155; border-radius: 3px; padding: 2px 7px; font-size: 11px; }"
    "QPushButton:hover { border-color: #64748b; color: #e2e8f0; }"
    "QPushButton:checked { background: #163a5f; color: #7dd3fc; "
    "border: 1px solid #38bdf8; font-weight: bold; }"
    "QPushButton[hasHits=\"false\"]:!checked { color: #64748b; border-color: #1e293b; }"
)


def _normalize_quick_signals(raw):
    valid = {key for key, _, _ in QUICK_SIGNAL_SPECS}
    out = []
    for item in (raw or ()):
        if isinstance(item, str) and item in valid and item not in out:
            out.append(item)
    return out


def options(owner):
    return dict(getattr(owner, "_hp_options", {"quality": "all", "limit": 0, "quick_signals": []}))


def install_quick_buttons(owner, flow):
    """在指定流式布局中安装极简快捷信号筛选按钮（支持多选，再次点击取消）。"""
    buttons = getattr(owner, "_hp_quick_buttons", None)
    if not buttons:
        return {}
    for key, _, _ in QUICK_SIGNAL_SPECS:
        btn = buttons.get(key)
        if btn is not None:
            flow.addWidget(btn)
    owner._hp_quick_installed = True
    return buttons


def install(owner, layout, load, save, flow=None, defer_quick=False):
    saved = load("fusion_hot_pool_filters", {})
    owner._hp_options = dict(DEFAULTS)
    if isinstance(saved, dict):
        owner._hp_options.update({k: v for k, v in saved.items() if k in DEFAULTS})
    opts = owner._hp_options
    opts["quick_signals"] = _normalize_quick_signals(opts.get("quick_signals"))
    for key, maximum in (("min_score", 200), ("limit", 1000), ("seat", 6)):
        try:
            opts[key] = max(0, min(maximum, int(opts[key])))
        except (ValueError, TypeError, OverflowError):
            opts[key] = DEFAULTS[key]
    from ats.ui.responsive_flow import ResponsiveFlow
    row = flow if flow is not None else ResponsiveFlow(spacing=5)
    if flow is None:
        layout.addLayout(row)
    quality = QComboBox()
    for label, value in _QUALITY_ITEMS:
        quality.addItem(label, value)
    quality.setCurrentIndex(max(0, quality.findData(opts["quality"])))
    quality.setMaximumWidth(170)
    try:
        quality.view().setMinimumWidth(175)
    except Exception:
        pass
    query = QLineEdit(str(opts["query"]))
    query.setPlaceholderText("代码 / 名称 / 板块")
    query.setMaximumWidth(180)
    query.setFixedWidth(150)
    minimum, limit = QSpinBox(), QSpinBox()
    minimum.setRange(0, 200)
    limit.setRange(0, 1000)
    minimum.setValue(int(opts["min_score"]))
    limit.setValue(int(opts["limit"]))
    limit.setSpecialValueText("全部")
    minimum.setPrefix("分≥")
    limit.setPrefix("条数 ")
    minimum.setFixedWidth(72)
    limit.setFixedWidth(84)
    sort = QComboBox()
    for label, value in [("优先级", "priority"), ("结构强度", "score"), ("强度变化", "delta"), ("结构演变", "evolution"), ("最近更新", "newest")]:
        sort.addItem(label, value)
    sort.setCurrentIndex(max(0, sort.findData(opts["sort"])))
    checks = {}
    for key, label in [("exclude_chasing", "排除延伸"), ("equity_only", "个股"),
                       ("cap_only", "流通50–100亿"), ("liquid_only", "额≥1亿"), ("autosave", "自动保存")]:
        checkbox = QCheckBox(label)
        checkbox.setChecked(bool(opts[key]))
        checks[key] = checkbox
    for widget in (quality, query, minimum, limit, sort, *checks.values()):
        row.addWidget(widget)
    clear = QPushButton("清空筛选")
    row.addWidget(clear)

    selected_quick = set(opts["quick_signals"])
    quick_buttons = {}
    for key, label, tooltip in QUICK_SIGNAL_SPECS:
        btn = QPushButton(f"{label} 0")
        btn.setCheckable(True)
        btn.setChecked(key in selected_quick)
        btn.setProperty("hasHits", "false")
        btn.setStyleSheet(_QUICK_BTN_STYLE)
        btn.setToolTip(f"{tooltip}\n点击选中筛出，支持多选；再次点击取消该项，全部取消后恢复全量展示。")
        quick_buttons[key] = btn
    owner._hp_quick_buttons = quick_buttons
    owner._hp_quick_installed = False
    if not defer_quick:
        install_quick_buttons(owner, row)

    owner.cb_hp_seat.blockSignals(True)
    owner.cb_hp_seat.setCurrentIndex(max(0, min(owner.cb_hp_seat.count() - 1, int(opts["seat"]))))
    owner.cb_hp_seat.blockSignals(False)
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.setInterval(250)
    owner._hp_options_timer = timer

    def changed(*_):
        timer.start()

    def _current_quick_signals():
        return [key for key, _, _ in QUICK_SIGNAL_SPECS if quick_buttons[key].isChecked()]

    def apply():
        old_autosave = owner._hp_options.get("autosave", True)
        old_sort = owner._hp_options.get("sort")
        old_options = owner._hp_options
        owner._hp_options = dict(quality=quality.currentData(), query=query.text().strip(),
            min_score=minimum.value(), limit=limit.value(), sort=sort.currentData(),
            seat=owner.cb_hp_seat.currentIndex(), pulse=owner.cb_hp_pulse.currentData(),
            quick_signals=_current_quick_signals(),
            **{key: value.isChecked() for key, value in checks.items()})
        if owner._hp_options != old_options:
            owner._hp_page = 0
        if old_sort != owner._hp_options["sort"]:
            owner._hp_header_sort = None
            if hasattr(owner, "tbl_hot_pool"):
                owner.tbl_hot_pool.horizontalHeader().setSortIndicatorShown(False)
        owner._hp_render_signature = None
        if checks["autosave"].isChecked() or old_autosave != checks["autosave"].isChecked():
            save("fusion_hot_pool_filters", dict(owner._hp_options))
        if not getattr(owner, "_is_closing", False):
            owner.refresh_hot_pool()

    def flush():
        if timer.isActive():
            timer.stop()
            apply()

    owner._flush_hot_pool_options = flush
    owner._apply_hot_pool_options = apply
    owner._save_hot_pool_options = lambda: save("fusion_hot_pool_filters", dict(owner._hp_options)) if owner._hp_options.get("autosave") else None

    def clear_quick_signals(refresh=False):
        changed_any = False
        for btn in quick_buttons.values():
            if btn.isChecked():
                blocker = QSignalBlocker(btn)
                btn.setChecked(False)
                del blocker
                changed_any = True
        if changed_any:
            owner._hp_options["quick_signals"] = []
            owner._hp_render_signature = None
            if refresh:
                timer.stop()
                apply()
        return changed_any

    owner._clear_quick_signals = clear_quick_signals

    def reset():
        quality.setCurrentIndex(quality.findData("all"))
        query.clear()
        minimum.setValue(0)
        limit.setValue(0)
        owner.cb_hp_seat.setCurrentIndex(1 if owner.cb_hp_seat.count() > 1 else 0)
        owner.cb_hp_pulse.setCurrentIndex(0)
        for key, checkbox in checks.items():
            if key != "autosave":
                checkbox.setChecked(False)
        clear_quick_signals(refresh=False)
        if hasattr(owner, "ed_search"):
            search_blocker = QSignalBlocker(owner.ed_search)
            owner.ed_search.clear()
            del search_blocker
        timer.stop()
        apply()
    clear.clicked.connect(reset)
    owner._reset_hot_pool_filters = reset

    def on_quick_toggled(_checked):
        timer.stop()
        apply()

    for btn in quick_buttons.values():
        btn.toggled.connect(on_quick_toggled)

    def choose_sort(_index):
        owner._hp_header_sort = None
        owner._hp_page = 0
        if hasattr(owner, "tbl_hot_pool"):
            owner.tbl_hot_pool.horizontalHeader().setSortIndicatorShown(False)
        timer.stop()
        apply()

    sort.activated.connect(choose_sort)
    timer.timeout.connect(apply)
    for combo in (quality, sort, owner.cb_hp_seat, owner.cb_hp_pulse):
        combo.currentIndexChanged.connect(changed)
    for spin in (minimum, limit):
        spin.valueChanged.connect(changed)
    query.textChanged.connect(changed)
    for checkbox in checks.values():
        checkbox.toggled.connect(changed)
    owner._hp_filter_widgets = dict(quality=quality, query=query, minimum=minimum, limit=limit,
                                    sort=sort, **checks)



def install_pager(owner):
    """下一页、页码选择及返回首页。"""
    widget = QWidget()
    row = QHBoxLayout(widget)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(2)
    next_btn, page, home = QPushButton("下一页"), QComboBox(), QPushButton("首页")
    home.setToolTip("返回首页")
    next_btn.setToolTip("下一页")
    page.setToolTip("选择页码；展示条数为 0 时显示全部")
    page.setMinimumWidth(58)
    page.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
    for item in (next_btn, page, home):
        row.addWidget(item)
    owner._hp_pager = (next_btn, page, home)

    def go(value):
        target = max(0, min(int(value) - 1, getattr(owner, "_hp_page_count", 1) - 1))
        if target != getattr(owner, "_hp_page", 0):
            owner._hp_page = target
            owner._hp_render_signature = None
            owner.refresh_hot_pool()
            table = getattr(owner, "tbl_hot_pool", None)
            if table is not None:
                table.scrollToTop()

    home.clicked.connect(lambda: go(1))
    next_btn.clicked.connect(lambda: go(getattr(owner, "_hp_page", 0) + 2))
    page.currentIndexChanged.connect(lambda index: go(index + 1) if index >= 0 else None)
    update_pager(owner, 0, 1)
    return widget


def update_pager(owner, page, pages):
    controls = getattr(owner, "_hp_pager", None)
    if not controls:
        return
    next_btn, combo, home = controls
    blocker = QSignalBlocker(combo)
    if combo.count() != pages:
        combo.clear()
        combo.addItems([f"{i} / {pages}" for i in range(1, max(1, pages) + 1)])
    combo.setCurrentIndex(page)
    del blocker
    home.setEnabled(page > 0)
    next_btn.setEnabled(page + 1 < pages)


def _seat_base_label(combo, index):
    base = combo.itemData(index, _SEAT_BASE_ROLE)
    if not base:
        base = combo.itemText(index)
        combo.setItemData(index, base, _SEAT_BASE_ROLE)
    return base


def _seat_bucket_key(seat_label):
    if "核心领涨" in seat_label:
        return "core"
    if "趋势观察" in seat_label:
        return "trend"
    if "底部潜伏" in seat_label:
        return "bottom"
    if "候补持续" in seat_label:
        return "reserve"
    if "降级/淘汰" in seat_label:
        return "evicted"
    if "全部在池" in seat_label:
        return "in_pool"
    return "all"


def _seat_matches(seat_label, stock):
    reserve = bool(stock.evidence.get("tracking_reserve"))
    if "全部在池" in seat_label and not (stock.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH")
            or reserve or (stock.seat == "NONE" and stock.evidence.get("historical_observation"))):
        return False
    constraints = (("核心领涨", stock.seat == "CORE_LEADER"), ("趋势观察", stock.seat == "TREND_WATCH"),
                   ("底部潜伏", stock.seat == "BOTTOM_WATCH"), ("候补持续", reserve),
                   ("降级/淘汰", stock.seat == "EVICTED" and not reserve))
    return not any(label in seat_label and not valid for label, valid in constraints)


def evaluate_projection(owner, state, now, replay, all_rows=False):
    """单次遍历同步产出表格投影及席位/板块/质量/快捷信号实时统计。"""
    from ats.ui.hot_pool_presenter import (
        _rank_info, equity, matches_base, matches_quality, quick_signal_hits, sort_projected_pairs,
    )

    opts = options(owner)
    names = getattr(owner, "_hp_names", {})
    seat_widget = getattr(owner, "cb_hp_seat", None)
    seat_text = seat_widget.currentText() if seat_widget is not None else ""
    seat_bases = ([_seat_base_label(seat_widget, i) for i in range(seat_widget.count())]
                  if seat_widget is not None else [])
    seat_keys = [_seat_bucket_key(lbl) for lbl in seat_bases]
    pulse_widget = getattr(owner, "cb_hp_pulse", None)
    pulse_key = pulse_widget.currentData() if pulse_widget is not None else None
    if not pulse_key and not getattr(owner, "_hp_pulse_initialized", False):
        saved = opts.get("pulse")
        pulses = getattr(getattr(state, "sector_engine", None), "pulses", {})
        pulse_key = saved if saved in pulses and pulses[saved].is_confirmed else None

    pulses = getattr(getattr(state, "sector_engine", None), "pulses", {})
    if pulse_key and (pulse_key not in pulses or not pulses[pulse_key].is_confirmed):
        pulse_key = None
        owner._hp_page = 0

    search = getattr(owner, "ed_search", None)
    ed_query = search.text().strip().casefold() if search is not None else ""
    if ed_query[:2] in ("sh", "sz", "bj") and ed_query[2:].isdigit():
        ed_query = ed_query[2:]

    active_quality = opts.get("quality", "all")
    selected_quick = set(opts.get("quick_signals") or ())
    quality_values = tuple(val for _, val in _QUALITY_ITEMS)

    bucket_totals = {k: 0 for k in ("all", "in_pool", "core", "trend", "bottom", "reserve", "evicted")}
    quality_counts = {value: 0 for value in quality_values}
    pulse_counts = {}
    pulse_total = 0
    quick_counts = {key: 0 for key, _, _ in QUICK_SIGNAL_SPECS}
    matched_pairs = []

    for stock in state.seats.values():
        name = names.get(stock.code, "")
        if ed_query and ed_query not in f"{stock.code} {name}".casefold():
            continue
        if opts.get("equity_only") and not equity(stock.code):
            continue
        hist = state.observation_history.get(stock.code, [])
        info = _rank_info(stock, hist, now, replay)
        if opts.get("cap_only") and info["evidence"].get("preferred_cap") is not True:
            continue
        if opts.get("liquid_only") and info["evidence"].get("liquid") is not True:
            continue
        if not matches_base(info, opts, stock, name):
            continue

        q_hits = quick_signal_hits(stock, info, hist)
        reserve = bool(stock.evidence.get("tracking_reserve"))
        st_seat = stock.seat
        in_pool = st_seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH") or reserve or (
            st_seat == "NONE" and bool(stock.evidence.get("historical_observation"))
        )
        seat_ok = _seat_matches(seat_text, stock)
        pulse_ok = (not pulse_key) or (stock.primary_sector == pulse_key)
        quality_ok = matches_quality(info, active_quality)
        quick_ok = (not selected_quick) or bool(selected_quick & q_hits)

        if pulse_ok and quality_ok and quick_ok:
            bucket_totals["all"] += 1
            if in_pool:
                bucket_totals["in_pool"] += 1
            if st_seat == "CORE_LEADER":
                bucket_totals["core"] += 1
            elif st_seat == "TREND_WATCH":
                bucket_totals["trend"] += 1
            elif st_seat == "BOTTOM_WATCH":
                bucket_totals["bottom"] += 1
            elif st_seat == "EVICTED" and not reserve:
                bucket_totals["evicted"] += 1
            if reserve:
                bucket_totals["reserve"] += 1

        if seat_ok and pulse_ok and quick_ok:
            for q_val in quality_values:
                if matches_quality(info, q_val):
                    quality_counts[q_val] += 1

        if seat_ok and quality_ok and quick_ok:
            pulse_total += 1
            sec = stock.primary_sector
            if sec:
                pulse_counts[sec] = pulse_counts.get(sec, 0) + 1

        if seat_ok and pulse_ok and quality_ok:
            for q_key in q_hits:
                if q_key in quick_counts:
                    quick_counts[q_key] += 1

        if seat_ok and pulse_ok and quality_ok and quick_ok:
            info["quick_signals"] = q_hits
            matched_pairs.append((stock, info))

    seat_counts = [bucket_totals[k] for k in seat_keys]

    limit = opts.get("limit", 0)
    pages = max(1, (len(matched_pairs) + limit - 1) // limit) if limit else 1
    page = max(0, min(getattr(owner, "_hp_page", 0), pages - 1))
    owner._hp_page = page
    owner._hp_page_count = pages
    sort_opts = dict(opts, limit=0) if all_rows else opts
    rows = sort_projected_pairs(
        matched_pairs, state.observation_history, sort_opts,
        state.history_diagnostics.get("days"), state.current_trade_date, 0 if all_rows else page,
    )
    facets = {
        "seat_counts": seat_counts,
        "quality_counts": quality_counts,
        "pulse_total": pulse_total,
        "pulse_counts": pulse_counts,
        "quick_counts": quick_counts,
    }
    return rows, len(matched_pairs), facets


def update_facet_counts(owner, facets):
    """按脏检查结果静默刷新下拉统计与快捷信号计数，不触发二次筛选。"""
    facets = facets or {}
    seat_widget = getattr(owner, "cb_hp_seat", None)
    seat_counts = facets.get("seat_counts")
    if seat_counts is None and seat_widget is not None:
        seat_counts = [0] * seat_widget.count()
    if seat_widget is not None and len(seat_counts) == seat_widget.count():
        seat_sig = tuple(seat_counts)
        if getattr(owner, "_hp_seat_count_sig", None) != seat_sig:
            blocker = QSignalBlocker(seat_widget)
            for idx, cnt in enumerate(seat_counts):
                base = _seat_base_label(seat_widget, idx)
                seat_widget.setItemText(idx, f"{base} ({cnt})")
            del blocker
            owner._hp_seat_count_sig = seat_sig

    widgets = getattr(owner, "_hp_filter_widgets", None) or {}
    quality_widget = widgets.get("quality")
    q_counts = facets.get("quality_counts") or {}
    if quality_widget is not None:
        q_sig = tuple(q_counts.get(val, 0) for _, val in _QUALITY_ITEMS)
        if getattr(owner, "_hp_quality_count_sig", None) != q_sig:
            blocker = QSignalBlocker(quality_widget)
            for idx in range(quality_widget.count()):
                val = quality_widget.itemData(idx)
                base = next((lbl for lbl, v in _QUALITY_ITEMS if v == val), None)
                if base:
                    quality_widget.setItemText(idx, f"{base} ({q_counts.get(val, 0)})")
            del blocker
            owner._hp_quality_count_sig = q_sig

    quick_buttons = getattr(owner, "_hp_quick_buttons", None) or {}
    quick_counts = facets.get("quick_counts") or {}
    for key, label, _ in QUICK_SIGNAL_SPECS:
        btn = quick_buttons.get(key)
        if btn is None:
            continue
        cnt = int(quick_counts.get(key, 0) or 0)
        text = f"{label} {cnt}"
        has_hits = "true" if cnt > 0 else "false"
        if btn.text() != text:
            btn.setText(text)
        if btn.property("hasHits") != has_hits:
            btn.setProperty("hasHits", has_hits)
            st = btn.style()
            if st is not None:
                st.unpolish(btn)
                st.polish(btn)


def select_rows(owner, state, now, replay=False):
    projected, count = _select_projected(owner, state, now, replay)
    return [stock for stock, _ in projected], count


def _select_projected(owner, state, now, replay):
    rows, count, _ = evaluate_projection(owner, state, now, replay)
    return rows, count


@contextmanager
def preserve_table(table):
    """刷新不触发联动，不夺焦点；按股票代码恢复选择及视口。"""
    current = table.currentItem()
    code_item = table.item(current.row(), 1) if current else None
    code = code_item.text() if code_item else None
    column = current.column() if current else 0
    selected = {table.item(index.row(), 1).text() for index in table.selectionModel().selectedRows()
                if table.item(index.row(), 1)}
    vscroll, hscroll = table.verticalScrollBar().value(), table.horizontalScrollBar().value()
    blocker = QSignalBlocker(table)
    selection_blocker = QSignalBlocker(table.selectionModel())
    table.setUpdatesEnabled(False)
    try:
        yield
    finally:
        for row in range(table.rowCount()):
            item = table.item(row, 1)
            if item and item.text() == code:
                table.setCurrentCell(row, min(column, table.columnCount() - 1))
            if item and item.text() in selected:
                from PyQt6.QtCore import QItemSelectionModel
                table.selectionModel().select(table.model().index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        table.verticalScrollBar().setValue(vscroll)
        table.horizontalScrollBar().setValue(hscroll)
        table.setUpdatesEnabled(True)
        del selection_blocker, blocker

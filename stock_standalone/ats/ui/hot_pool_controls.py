"""热榜过滤选项与有界展示；复用已有异步配置写入。"""
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QHBoxLayout, QComboBox, QCheckBox, QSpinBox, QLineEdit, QLabel
from contextlib import contextmanager
from PyQt6.QtCore import QSignalBlocker

DEFAULTS = dict(quality="all", query="", min_score=0, limit=60, sort="priority",
                exclude_chasing=True, equity_only=True, cap_only=False, liquid_only=False,
                autosave=True, seat=0, pulse=None)


def options(owner):
    return dict(getattr(owner, "_hp_options", {"quality": "all", "limit": 0}))


def install(owner, layout, load, save):
    saved = load("fusion_hot_pool_filters", {})
    owner._hp_options = dict(DEFAULTS)
    if isinstance(saved, dict):
        owner._hp_options.update({k: v for k, v in saved.items() if k in DEFAULTS})
    opts = owner._hp_options
    for key, maximum in (("min_score", 200), ("limit", 1000), ("seat", 6)):
        try:
            opts[key] = max(0, min(maximum, int(opts[key])))
        except (ValueError, TypeError, OverflowError):
            opts[key] = DEFAULTS[key]
    row = QHBoxLayout()
    quality = QComboBox()
    for label, value in [("连续修复", "repair"), ("当前有效", "fresh"), ("成交承接优选", "preferred"),
                         ("历史观察", "history"), ("全部标的", "all")]:
        quality.addItem(label, value)
    quality.setCurrentIndex(max(0, quality.findData(opts["quality"])))
    query = QLineEdit(str(opts["query"]))
    query.setPlaceholderText("代码 / 名称 / 板块")
    query.setMaximumWidth(180)
    minimum, limit = QSpinBox(), QSpinBox()
    minimum.setRange(0, 200)
    limit.setRange(0, 1000)
    minimum.setValue(int(opts["min_score"]))
    limit.setValue(int(opts["limit"]))
    limit.setSpecialValueText("全部")
    sort = QComboBox()
    for label, value in [("优先级", "priority"), ("结构强度", "score"), ("最近更新", "newest")]:
        sort.addItem(label, value)
    sort.setCurrentIndex(max(0, sort.findData(opts["sort"])))
    checks = {}
    for key, label in [("exclude_chasing", "排除过度延伸"), ("equity_only", "仅个股"),
                       ("cap_only", "流通50–100亿"), ("liquid_only", "成交额≥1亿"), ("autosave", "自动保存选项")]:
        checkbox = QCheckBox(label)
        checkbox.setChecked(bool(opts[key]))
        checks[key] = checkbox
    for widget in (quality, query, QLabel("最低分"), minimum, QLabel("展示上限"), limit, sort):
        row.addWidget(widget)
    row.addStretch(1)
    layout.addLayout(row)
    row_checks = QHBoxLayout()
    for widget in checks.values():
        row_checks.addWidget(widget)
    row_checks.addStretch(1)
    layout.addLayout(row_checks)
    owner.cb_hp_seat.blockSignals(True)
    owner.cb_hp_seat.setCurrentIndex(max(0, min(owner.cb_hp_seat.count() - 1, int(opts["seat"]))))
    owner.cb_hp_seat.blockSignals(False)
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.setInterval(250)
    owner._hp_options_timer = timer

    def apply_sort(value):
        from PyQt6.QtCore import Qt
        if hasattr(owner, "tbl_hot_pool"):
            column = {"priority": 18, "score": 5, "newest": 20}.get(value, 18)
            if column < owner.tbl_hot_pool.columnCount():
                owner.tbl_hot_pool.sortItems(column, Qt.SortOrder.AscendingOrder if value == "priority" else Qt.SortOrder.DescendingOrder)
    apply_sort(opts["sort"])

    def changed(*_):
        timer.start()

    def apply():
        old_autosave = owner._hp_options.get("autosave", True)
        old_sort = owner._hp_options.get("sort")
        owner._hp_options = dict(quality=quality.currentData(), query=query.text().strip(),
            min_score=minimum.value(), limit=limit.value(), sort=sort.currentData(),
            seat=owner.cb_hp_seat.currentIndex(), pulse=owner.cb_hp_pulse.currentData(),
            **{key: value.isChecked() for key, value in checks.items()})
        if checks["autosave"].isChecked() or old_autosave != checks["autosave"].isChecked():
            save("fusion_hot_pool_filters", dict(owner._hp_options))
        if not getattr(owner, "_is_closing", False):
            owner.refresh_hot_pool()
            if old_sort != owner._hp_options["sort"]:
                with preserve_table(owner.tbl_hot_pool):
                    apply_sort(owner._hp_options["sort"])

    def flush():
        if timer.isActive():
            timer.stop()
            apply()

    owner._flush_hot_pool_options = flush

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


def select_rows(owner, state, now, replay=False):
    from ats.ui.hot_pool_presenter import project
    opts = options(owner)
    seat = owner.cb_hp_seat.currentText()
    pulse = owner.cb_hp_pulse.currentData()
    rows = []
    search = getattr(owner, "ed_search", None)
    query = search.text().strip().casefold() if search is not None else ""
    if query[:2] in ("sh", "sz", "bj") and query[2:].isdigit():
        query = query[2:]
    for stock in state.seats.values():
        reserve = bool(stock.evidence.get("tracking_reserve"))
        if "全部在池" in seat and not (stock.seat in ("CORE_LEADER", "TREND_WATCH", "BOTTOM_WATCH")
                or reserve or (stock.seat == "NONE" and stock.evidence.get("historical_observation"))):
            continue
        constraints = [("核心领涨", stock.seat == "CORE_LEADER"), ("趋势观察", stock.seat == "TREND_WATCH"),
                       ("底部潜伏", stock.seat == "BOTTOM_WATCH"), ("候补持续", reserve),
                       ("降级/淘汰", stock.seat == "EVICTED" and not reserve)]
        if any(label in seat and not valid for label, valid in constraints):
            continue
        if pulse and stock.primary_sector != pulse:
            continue
        if query and query not in f"{stock.code} {getattr(owner, '_hp_names', {}).get(stock.code, '')}".casefold():
            continue
        rows.append(stock)
    projected, count = project(rows, state.observation_history, now, opts,
                               getattr(owner, "_hp_names", {}), replay)
    return [stock for stock, _ in projected], count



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

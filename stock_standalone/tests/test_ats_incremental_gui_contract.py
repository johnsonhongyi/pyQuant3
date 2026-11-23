"""Real Qt item ownership and interaction checks without external transport."""
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def test_swing_incremental_refresh_preserves_items_and_interactions(monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtCore import Qt
    from ats.ui import swing_table as module
    from ats.ui.base_table import BaseATSTableWidget
    from global_favorites import GlobalFavoriteManager
    import sys_utils

    app = QApplication.instance() or QApplication(['incremental-contract'])
    monkeypatch.setattr(sys_utils, 'get_app_root', lambda: str(tmp_path))
    monkeypatch.setattr(module, 'load_config_node', lambda key, default=None: default)
    monkeypatch.setattr(module, 'auto_fit_columns_once', lambda *a, **k: None)
    monkeypatch.setattr(module, 'get_ats_extra_cols', lambda: [])
    monkeypatch.setattr(BaseATSTableWidget, 'setup_persistence', lambda *a, **k: None)
    monkeypatch.setattr(module.SwingStateTable, 'load_mock_data', lambda self: None)
    monkeypatch.setattr(module.SwingStateTable, '_load_show_favorite_config', lambda self: False)
    monkeypatch.setattr(module.SwingStateTable, '_apply_favorite_filter', lambda self: None)
    monkeypatch.setattr(GlobalFavoriteManager, 'get_favorite_stocks', lambda self: [])
    widget = module.SwingStateTable()
    table = widget.table
    def row(code, price):
        return (code, code, str(price), 'WATCH') + ('0',) * 11 + ('reason',)
    rows = [row('600001', 10), row('600002', 20), row('600003', 30)]
    widget.update_data_list(rows)
    table.sortItems(2, Qt.SortOrder.DescendingOrder)
    original = {table.item(i, 0).text(): table.item(i, 0) for i in range(3)}
    table.setCurrentItem(original['600002'])
    table.setColumnWidth(1, 177)
    widget.hide()
    changed = [rows[0], row('600002', 40), rows[2]]
    widget.update_data_list(changed)
    app.processEvents()
    assert [table.item(i, 0).text() for i in range(3)] == ['600002', '600003', '600001']
    assert table.currentItem().text() == '600002'
    assert table.columnWidth(1) == 177
    assert all(table.item(i, 0) is original[table.item(i, 0).text()] for i in range(3))
    identities = [table.item(i, 0) for i in range(3)]
    widget.update_data_list(changed)
    assert all(table.item(i, 0) is identities[i] for i in range(3))
    table._copy_to_clipboard('600002')
    assert app.clipboard().text() == '600002'
    widget.close()


def test_distribution_sparse_update_preserves_selection_and_sort():
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QTableView
    import pandas as pd
    from ats.ui.distribution_table import DistributionTableModel, prepare_distribution_rows

    app = QApplication.instance() or QApplication(['distribution-contract'])
    view = QTableView()
    model = DistributionTableModel(list(range(9)), lambda *args: "")
    view.setModel(model)
    view.setSortingEnabled(True)
    view.sortByColumn(3, Qt.SortOrder.DescendingOrder)
    frame = pd.DataFrame(
        {'name': ['A', 'B', 'C'], 'close': [30., 20., 10.], 'percent': [1., 1., 1.]},
        index=['600000', '600001', '600002'],
    )
    rows = prepare_distribution_rows(frame, (), set())
    model.replace(rows, "", None)
    view.setCurrentIndex(model.index(1, 0))
    changes = []
    model.dataChanged.connect(lambda start, end, roles: changes.append((start.column(), end.column())))
    assert model.replace(prepare_distribution_rows(frame, (), set()), "", None) == (0, 0)
    frame.loc['600001', 'close'] = 40.
    assert model.replace(prepare_distribution_rows(frame, (), set()), "", None) == (1, 1)
    assert changes == [(3, 3)]
    assert [key[0] for key in model.order] == ['600001', '600000', '600002']
    assert view.currentIndex().data() == '600001'
    assert model.index(0, 3).data() == "40.00"


def test_pool_quote_alias_duplicate_and_base_day(monkeypatch):
    from types import SimpleNamespace
    import pandas as pd
    from global_favorites import GlobalFavoriteManager
    from ats.ledger_update_service import LedgerUpdateService
    from ats.universe_manager import UniverseManager

    monkeypatch.setattr(GlobalFavoriteManager, 'get_favorite_stocks', lambda self: set())
    frame = pd.DataFrame(
        {'name': ['首行', '重复'], 'close': [10., 99.], 'percent': [1., 99.], 'lastp3d': [8., 1.]},
        index=['sh600000', 'sh600000'],
    )
    manager = UniverseManager()
    manager.trade_pool = {code: {'name': code, 'price': 8., 'pct': 0.}
                          for code in ('600000', '600001', '600002')}
    service = LedgerUpdateService(SimpleNamespace(entries={}))
    _, _, pools, missing = service.project_market_pools(manager, frame, {'600001': (12., 2.)}, {}, 3)
    assert pools[2][0][:4] == ('600000', '首行', '10.00', '+25.00%')
    assert pools[2][1][2:4] == ('12.00', '+2.00%')
    assert pools[2][2][2:4] == ('--', '0.00%')
    assert missing == ['600002']


def test_favorite_cold_fill_keeps_linkage_and_latest_frame(monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QSignalSpy, QTest
    from PyQt6.QtWidgets import QApplication
    from ats.ui import favorite_panel
    from ats.ui.base_table import BaseATSTableWidget

    app = QApplication.instance() or QApplication(['favorite-cold-contract'])
    monkeypatch.setattr(favorite_panel, 'get_ats_extra_cols', lambda: [])
    monkeypatch.setattr(favorite_panel, 'load_config_node', lambda key, default=None: default)
    monkeypatch.setattr(favorite_panel.FavoritePanel, 'load_initial_favorites', lambda self: None)
    monkeypatch.setattr(favorite_panel.FavoritePanel, '_build_temp_horse_badge', lambda self: "")
    monkeypatch.setattr(BaseATSTableWidget, 'setup_persistence', lambda *args, **kwargs: None)
    panel = favorite_panel.FavoritePanel()
    table = panel.table
    panel.show()
    app.processEvents()
    table.sortItems(2, Qt.SortOrder.DescendingOrder)
    rows = [(str(600000 + i), f"股票{i}", str(i + 10), 'WATCH') + ('0',) * 11 + ('reason',)
            for i in range(160)]
    panel.update_favorite_rows(rows)
    panel._continue_favorite_fill()
    assert 1 < table.rowCount() < len(rows)
    assert table.item(0, 0).text() == rows[-1][0]

    table.setFocus()
    table.setCurrentCell(0, 0)
    linkage = QSignalSpy(table.stock_activated)
    QTest.keyClick(table, Qt.Key.Key_Down)
    assert linkage.wait(500)
    assert linkage[-1][0] == rows[-2][0]
    selected = table.item(1, 0)

    panel.hide()
    hidden_count = table.rowCount()
    last = rows.copy()
    last[0] = (*rows[0][:2], '999', *rows[0][3:])
    panel.update_favorite_rows(rows)
    panel.update_favorite_rows(last)
    QTest.qWait(25)
    assert table.rowCount() == hidden_count
    panel.show()
    for _ in range(200):
        if panel._favorite_fill is None and panel._favorite_pending_rows is None:
            break
        QTest.qWait(10)
    assert table.rowCount() == len(rows)
    assert table.item(0, 0).text() == rows[0][0] and table.item(0, 2).text() == '999'
    assert table.currentItem() is selected
    assert [float(table.item(i, 2).text()) for i in range(len(rows))] == sorted(
        (float(row[2]) for row in last), reverse=True,
    )
    panel.update_favorite_rows([])
    assert table.rowCount() == 0
    panel.close()

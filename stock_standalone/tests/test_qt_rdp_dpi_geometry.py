from unittest.mock import patch

import pytest

pytest.importorskip('PyQt6')
from PyQt6.QtCore import QRect
from tk_gui_modules.window_mixin import WindowMixin


class Window:
    def __init__(self, rect=QRect(80, 90, 900, 600)):
        self.rect = rect

    def geometry(self):
        return self.rect

    def setGeometry(self, x, y, w, h):
        self.rect = QRect(x, y, w, h)


class Host(WindowMixin):
    def __init__(self, path):
        self.path = str(path)
        self.scale_factor = 1.0

    def _get_config_file_path(self, path, scale):
        return self.path


@pytest.mark.parametrize('save_method', ['save_window_position_qt', 'save_window_position_qt_visual'])
def test_ats_qt_geometry_survives_rdp_to_local_dpi_change(tmp_path, save_method):
    host = Host(tmp_path / 'geometry.json')
    win = Window()
    getattr(host, save_method)(win, 'ats_dialog')
    host.scale_factor = 2.0
    restored = Window(QRect(0, 0, 100, 100))
    with patch('tk_gui_modules.window_mixin.clamp_window_to_screens', side_effect=lambda x, y, w, h: (x, y)):
        host.load_window_position_qt(restored, 'ats_dialog')
    assert restored.rect == QRect(80, 90, 900, 600)


def test_manager_fit_does_not_expand_after_repeated_topology_changes():
    from webTools.window_manager.ui import WindowPosManagerUI

    class Screen:
        def availableGeometry(self):
            return QRect(0, 0, 1920, 1080)

    class App:
        def screenAt(self, point):
            return Screen()

    class Manager(Window):
        pass

    manager = Manager(QRect(80, 90, 980, 700))
    with patch('webTools.window_manager.ui.QApplication.instance', return_value=App()):
        for _ in range(3):
            WindowPosManagerUI._ensure_window_fits_screen(manager)
    assert manager.rect == QRect(80, 90, 980, 700)


def test_ats_toast_screen_switch_does_not_multiply_qt_geometry():
    from ats.alert_notifier import InAppToastWidget

    class Toast:
        _current_screen = object()
        _current_scale = 1.0

        def resize(self, *args):
            pytest.fail('Qt 逻辑尺寸不应因 DPI 变化而再次放大')

    toast = Toast()
    InAppToastWidget._adapt_to_screen_dpi(toast, object())
    assert toast._current_scale == 1.0

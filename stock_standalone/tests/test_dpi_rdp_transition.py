from unittest.mock import patch

from tk_gui_modules.dpi_mixin import DPIMixin


class Host(DPIMixin):
    scale_factor = 1.0
    last_dpi_scale = 1.0

    def __init__(self):
        self.changes = []

    def state(self):
        return 'normal'

    def winfo_width(self):
        return 1000

    def winfo_height(self):
        return 700

    def _apply_scale_dpi_change(self, scale, base_wh=None):
        self.changes.append((scale, self._dpi_preserve_live_geometry))
        self.scale_factor = scale

    def on_dpi_changed_qt(self, scale):
        pass

    def _adapt_unregistered_toplevels(self, scale):
        pass


def test_rdp_transition_is_applied_once_without_resizing_live_geometry():
    host = Host()
    with patch('tk_gui_modules.dpi_mixin.get_window_dpi_scale', side_effect=[None, 2.0, 2.0]), \
         patch('tk_gui_modules.dpi_mixin._virtual_screen_sig', return_value=(0, 0, 3840, 2160)), \
         patch('tk_gui_modules.dpi_mixin.log_dpi_awareness'):
        host._dpi_poll_once()
        assert host.last_dpi_scale == 1.0
        host._dpi_poll_once()
        host._dpi_poll_once()
    assert host.changes == [(2.0, True)]
    assert host.last_dpi_scale == 2.0
    assert not host._dpi_preserve_live_geometry

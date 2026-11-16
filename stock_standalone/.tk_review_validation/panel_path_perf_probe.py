"""Isolated real-widget comparison; no production configuration or market access."""
import ast
import builtins
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ['QT_QPA_PLATFORM'] = 'windows'
root = Path(sys.argv[1])
mode = sys.argv[2] if len(sys.argv) > 2 else 'warm'
sys.path.insert(0, str(root))
out = root / '.tk_review_validation' / 'panel_path_perf'
out.mkdir(exist_ok=True)
monkeypatch = pytest.MonkeyPatch()
tmp_path = out
# Reuse only the isolated configuration/service fixtures, not the test assertions.
source = (root / 'tests/test_tk_perf_batches_1_2.py').read_text(encoding='utf-8')
setup = source.split('    # Part B: SectorBiddingPanel preload_persistence_bundle')[1]
setup = setup[:setup.index('    bundle =')]
setup = '\n'.join(line[4:] if line.startswith('    ') else line for line in setup.splitlines()[1:])
tree = ast.parse(setup)
# Keep the real WindowMixin path resolver.
tree.body = [node for node in tree.body if '_get_config_file_path' not in ast.unparse(node)
             and 'QT_QPA_PLATFORM' not in ast.unparse(node)]
exec(compile(tree, '<isolated-fixtures>', 'exec'))
import dpi_utils
monkeypatch.setattr(dpi_utils, 'is_rdp_session', lambda: False)
scale_cfg = out / 'scale2_window_config.json'
scale_cfg.write_text(win_cfg.read_text(encoding='utf-8'), encoding='utf-8')
detector_setup = source[source.index('    fake_detector = SimpleNamespace(', source.index('    # Part B:')):]
detector_setup = detector_setup[:detector_setup.index('    import builtins')]
exec('\n'.join(line[4:] if line.startswith('    ') else line for line in detector_setup.splitlines()))
fake_detector.save_persistent_data = Mock()

baseline_source = subprocess.check_output(
    ['git', 'show', 'HEAD:stock_standalone/sector_bidding_panel.py'], cwd=root).decode('utf-8-sig')
baseline_cls = next(n for n in ast.parse(baseline_source).body
                    if isinstance(n, ast.ClassDef) and n.name == 'SectorBiddingPanel')
baseline_cls.name = 'BaselinePanel'
baseline_ns = dict(vars(sbp_mod))
exec(compile(ast.fix_missing_locations(ast.Module(body=[baseline_cls], type_ignores=[])),
             '<HEAD-panel>', 'exec'), baseline_ns)
BaselinePanel = baseline_ns['BaselinePanel']
CurrentPanel = sbp_mod.SectorBiddingPanel
from PyQt6.QtCore import QTimer

results = {'baseline_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root).decode().strip(),
           'environment': 'Qt windows; real widgets; isolated config; mocked detector/linkage/favorites; empty market; imports excluded',
           'paths': [], 'runs': []}
real_open = builtins.open
reads = []
def spy_open(file, *args, **kwargs):
    if str(file) in (str(win_cfg), str(scale_cfg), str(search_hist)):
        reads.append(str(file))
    return real_open(file, *args, **kwargs)
monkeypatch.setattr(builtins, 'open', spy_open)

def cleanup(panel):
    panel._favorites_poll_timer.stop()
    if panel._worker.isRunning():
        panel._worker.stop()
        panel._worker.quit()
        panel._worker.wait(3000)
    panel.close()
    panel.deleteLater()
    app.processEvents()

for cls in (BaselinePanel, CurrentPanel):
    for name in ('_save_geometry', '_save_ui_state', '_save_persistence'):
        if hasattr(cls, name):
            monkeypatch.setattr(cls, name, lambda self: None)

for scale, rdp in ([(1.0, False), (1.5, False), (1.5001, False), (2.0, False), (3.0, False), (1.0, True)] if mode == 'warm' else []):
    monkeypatch.setattr(dpi_utils, 'is_rdp_session', lambda value=rdp: value)
    monkeypatch.setattr(CurrentPanel, '_get_dpi_scale_factor', lambda self, value=scale: value)
    bundle = CurrentPanel.preload_persistence_bundle()
    expected = str(scale_cfg if rdp or scale > 1.5 else win_cfg)
    assert CurrentPanel._get_config_file_path(None, str(win_cfg), scale) == expected
    assert expected in bundle['configs_by_path']
    reads.clear()
    panel = CurrentPanel(fake_main_win, allow_real_close=True, defer_finalize=True, preloaded_bundle=bundle)
    panel.finalize_deferred_init()
    assert not reads, reads
    assert panel._search_history == ['AI']
    results['paths'].append({'scale': scale, 'rdp': rdp, 'path': expected, 'ui_config_reads': list(reads)})
    cleanup(panel)

monkeypatch.setattr(dpi_utils, 'is_rdp_session', lambda: False)
for cls in (BaselinePanel, CurrentPanel):
    monkeypatch.setattr(cls, '_get_dpi_scale_factor', lambda self: 2.0)

def phase(label, fn, row):
    ticks = []
    start = time.perf_counter()
    QTimer.singleShot(0, lambda: ticks.append((time.perf_counter() - start) * 1000))
    value = fn()
    row[label + '_ms'] = (time.perf_counter() - start) * 1000
    app.processEvents()
    row[label + '_timer_delay_ms'] = ticks[0]
    return value

results['mode'] = mode
for iteration in range(3 if mode == 'warm' else 1):
    for label, cls in [('before_HEAD', BaselinePanel), ('after_worktree', CurrentPanel)]:
        if mode != 'warm' and not label.startswith(mode):
            continue
        row = {'variant': label, 'iteration': iteration, 'scale': 2.0}
        reads.clear()
        if label == 'before_HEAD':
            def construct_show():
                value = cls(fake_main_win, allow_real_close=True)
                value.show()
                return value
            panel = phase('construct_show', construct_show, row)
        else:
            start = time.perf_counter()
            bundle = cls.preload_persistence_bundle()
            row['preload_ms'] = (time.perf_counter() - start) * 1000
            reads.clear()
            panel = phase('shell', lambda: cls(fake_main_win, allow_real_close=True,
                          defer_finalize=True, preloaded_bundle=bundle), row)
            phase('finalize_show', lambda: (panel.finalize_deferred_init(), panel.show()), row)
        row['ui_config_reads'] = list(reads)
        results['runs'].append(row)
        cleanup(panel)

(out / (mode + '_results.json')).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(results, ensure_ascii=False, indent=2))
monkeypatch.undo()

"""Isolated recovery and checkpoint tests; no production archive is opened."""
import gzip
import json

from ats import bounded_evaluation_store as cache
from ats.storage_archive import append_jsonl_gzip, iter_archive_lines, write_json_gzip


def _store():
    store = cache.EvaluationStore()
    store._started = True
    return store


def test_large_recovery_restores_and_flushes_complete_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    path = str(tmp_path / 'large.json')
    journal = str(tmp_path / 'recovery.json.gz')
    value = {'records': [{'blob': 'x' * (17 * 1024 * 1024), 'id': 1}]}
    original = _store()
    original.put(path, value, write_json_gzip)
    assert original.persist_recovery(journal)
    with gzip.open(journal, 'rt', encoding='utf-8') as source:
        assert json.load(source)['entries'][0]['value'] == value
    restored = _store()
    assert restored.restore_recovery(journal) == 1
    assert restored.read(path, {}) == value
    assert restored.flush(require_clean=True)
    with gzip.open(path + '.gz', 'rt', encoding='utf-8') as source:
        assert json.load(source) == value
    assert not (tmp_path / 'recovery.json.gz').exists()


def test_recovery_preserves_append_writer_and_coalescing(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    monkeypatch.setattr(cache.EvaluationStore, '_latest_write_ts', staticmethod(lambda path: 0))
    path = str(tmp_path / 'events.jsonl')
    journal = str(tmp_path / 'recovery.json.gz')
    append_jsonl_gzip(path, [{'id': 'previous'}])
    original = _store()
    original.append(path, {'id': 'pending', 'price': 1}, append_jsonl_gzip,
                    coalesce_key=('600000', 'signal', 'buy'))
    assert original.persist_recovery(journal)
    restored = _store()
    assert restored.restore_recovery(journal) == 1
    restored.append(path, {'id': 'pending', 'price': 2}, append_jsonl_gzip,
                    coalesce_key=('600000', 'signal', 'buy'))
    assert restored.buffered_records(path) == [{'id': 'pending', 'price': 2}]
    assert restored.flush(require_clean=True)
    assert [json.loads(line) for line in iter_archive_lines(path)] == [
        {'id': 'previous'}, {'id': 'pending', 'price': 2}]


def test_legacy_recovery_infers_jsonl_append(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    monkeypatch.setattr(cache.EvaluationStore, '_latest_write_ts', staticmethod(lambda path: 0))
    path = str(tmp_path / 'events.jsonl')
    journal = str(tmp_path / 'legacy.json.gz')
    append_jsonl_gzip(path, [{'id': 'previous'}])
    with gzip.open(journal, 'wt', encoding='utf-8') as target:
        json.dump({'format_version': 1, 'entries': [
            {'path': path, 'value': [{'id': 'recovered'}], 'base_version': None}]}, target)
    restored = _store()
    assert restored.restore_recovery(journal) == 1
    assert restored.flush(require_clean=True)
    assert [json.loads(line) for line in iter_archive_lines(path)] == [
        {'id': 'previous'}, {'id': 'recovered'}]


def test_large_append_recovery_survives_archive_size_retention(tmp_path, monkeypatch):
    from ats import storage_archive
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    monkeypatch.setattr(cache.EvaluationStore, '_latest_write_ts', staticmethod(lambda path: 0))
    monkeypatch.setattr(storage_archive, 'MAX_ARCHIVE_BYTES', 1)
    path = str(tmp_path / 'large.jsonl')
    journal = str(tmp_path / 'recovery.json.gz')
    value = {'blob': 'x' * (17 * 1024 * 1024)}
    original = _store()
    original.append(path, value, append_jsonl_gzip)
    assert original.persist_recovery(journal)
    restored = _store()
    assert restored.restore_recovery(journal) == 1
    assert restored.flush(require_clean=True)
    assert [json.loads(line) for line in iter_archive_lines(path)] == [value]


def test_failed_serialization_keeps_prior_journal(tmp_path):
    path = str(tmp_path / 'dirty.json')
    journal = tmp_path / 'recovery.json.gz'
    store = _store()
    store.put(path, {'value': 'valid'}, write_json_gzip)
    assert store.persist_recovery(str(journal))
    before = journal.read_bytes()
    store.put(path, {'value': float('nan')}, write_json_gzip)
    assert not store.persist_recovery(str(journal))
    assert journal.read_bytes() == before


def test_restored_next_day_evaluation_merges_concurrent_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    monkeypatch.setattr(cache.EvaluationStore, '_latest_write_ts', staticmethod(lambda path: 0))
    path = str(tmp_path / 'next_day_anomaly_eval_2026-11-23.json')
    journal = str(tmp_path / 'recovery.json.gz')
    def value(event_id):
        return {'config_hash': 'test', 'candidates': {'600000:x': {
            'checkpoints': [], 'candidate': {}, 'events': [{'event_id': event_id}]}}}
    write_json_gzip(path, value('baseline'))
    original = _store()
    original.put(path, value('pending'), write_json_gzip)
    assert original.persist_recovery(journal)
    restored = _store()
    assert restored.restore_recovery(journal) == 1
    write_json_gzip(path, value('concurrent'))
    assert restored.flush(require_clean=True)
    with gzip.open(path + '.gz', 'rt', encoding='utf-8') as source:
        saved = json.load(source)
    ids = {item['event_id'] for item in saved['candidates']['600000:x']['events']}
    assert ids == {'pending', 'concurrent'}


def test_concurrent_version_conflict_keeps_pending_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    monkeypatch.setattr(cache.EvaluationStore, '_latest_write_ts', staticmethod(lambda path: 0))
    path = str(tmp_path / 'state.json')
    journal = str(tmp_path / 'recovery.json.gz')
    # Dictionary conflicts are mergeable. Use a snapshot that cannot be merged.
    write_json_gzip(path, ['base'])
    original = _store()
    original.put(path, ['pending'], write_json_gzip)
    write_json_gzip(path, ['peer', 'other'])
    assert not original.flush(require_clean=True)
    assert original.persist_recovery(journal)
    restored = _store()
    assert restored.restore_recovery(journal) == 0
    assert restored.persist_recovery(journal)
    with gzip.open(journal, 'rt', encoding='utf-8') as source:
        assert json.load(source)['entries'][0]['value'] == ['pending']
    with gzip.open(path + '.gz', 'rt', encoding='utf-8') as source:
        assert json.load(source) == ['peer', 'other']


def test_invalid_recovery_entry_survives_other_entry_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'archive_window', lambda: ('close', '2026-11-23'))
    path = str(tmp_path / 'state.json')
    journal = str(tmp_path / 'recovery.json.gz')
    invalid = {'path': 'relative', 'value': {'must_keep': True}}
    with gzip.open(journal, 'wt', encoding='utf-8') as target:
        json.dump({'format_version': 1, 'entries': [
            {'path': path, 'value': {'valid': True}, 'base_version': None}, invalid]}, target)
    restored = _store()
    assert restored.restore_recovery(journal) == 1
    assert restored.flush(require_clean=True)
    with gzip.open(journal, 'rt', encoding='utf-8') as source:
        assert json.load(source)['entries'] == [invalid]


def test_unreadable_journal_is_not_overwritten(tmp_path):
    journal = tmp_path / 'recovery.json.gz'
    journal.write_bytes(b'corrupt-existing-journal')
    store = _store()
    assert store.restore_recovery(str(journal)) == 0
    store.put(str(tmp_path / 'state.json'), {'new': 1}, write_json_gzip)
    assert not store.persist_recovery(str(journal))
    assert journal.read_bytes() == b'corrupt-existing-journal'

"""Bundle-owned object-info views must be bounded to one publication."""
from __future__ import annotations

import contextvars
import hashlib
import sys
import json
import shutil
import threading
from pathlib import Path

import pytest

from vibecomfy import workflow_bundle as bundle
from vibecomfy.cli_loader import load_workflow_any
from vibecomfy.errors import ObjectInfoCacheCorruptError
from vibecomfy.porting.object_info import consume
from vibecomfy.workflow import VibeWorkflow, WorkflowSource


@pytest.fixture(autouse=True)
def reset_reader():
    consume.reset_cache()
    yield
    consume.reset_cache()


def sample():
    workflow = VibeWorkflow('sample', WorkflowSource('sample'))
    workflow.add_node('ImageResizeKJ', uid='one')
    return workflow


def cache_copy(tmp_path, monkeypatch):
    cache = shutil.copytree(consume.CACHE_DIR, tmp_path / 'cache')
    monkeypatch.setattr(consume, 'CACHE_DIR', cache)
    return cache


def test_warm_qwen_reader_hash_count_under_300(tmp_path, monkeypatch):
    workflow = load_workflow_any('image/qwen_image_2_1_turbo')
    bundle.emit_bundle(workflow, tmp_path / 'warm' / 'workflow.py', {})
    original_sha256 = hashlib.sha256
    count = 0
    def counted(*args, **kwargs):
        nonlocal count
        frame = sys._getframe(1)
        while frame is not None:
            if '/vibecomfy/porting/object_info/' in frame.f_code.co_filename:
                count += 1
                break
            frame = frame.f_back
        return original_sha256(*args, **kwargs)
    monkeypatch.setattr(hashlib, 'sha256', counted)
    bundle.emit_bundle(workflow, tmp_path / 'out' / 'workflow.py', {})
    assert 0 < count < 300, count


@pytest.mark.parametrize('candidate', [False, True])
def test_change_before_publication_refuses_without_publishing(tmp_path, monkeypatch, candidate):
    cache = cache_copy(tmp_path, monkeypatch)
    dest = tmp_path / 'out' / 'workflow.py'
    original_verify = consume.BundleReadSet.verify
    changed = []
    def mutate_then_verify(read_set):
        assert read_set.witnesses
        index = cache / 'index.json'
        index.write_text('[]', encoding='utf-8')
        changed.append(index)
        return original_verify(read_set)
    monkeypatch.setattr(consume.BundleReadSet, 'verify', mutate_then_verify)
    with pytest.raises(ObjectInfoCacheCorruptError):
        if candidate:
            bundle.emit_bundle_with_candidate(sample(), dest, {}, None)
        else:
            bundle.emit_bundle(sample(), dest, {})
    assert changed
    assert not dest.exists()
    assert not dest.with_suffix('.vibe.json').exists()


def test_overlapping_copied_context_keeps_inner_read_set_alive(tmp_path, monkeypatch):
    cache = cache_copy(tmp_path, monkeypatch)
    outer, inner = (tmp_path / name / 'workflow.py' for name in ('outer', 'inner'))
    reached, finished = threading.Event(), threading.Event()
    thread = None
    results = []
    original_lookup = consume._resolve_class_type
    original_read = Path.read_bytes
    swapped = []
    original_journal = bundle._write_publish_transaction
    count = 0
    # The count is where the swap lands inside the inner emission, not a
    # contract on how many lookups an emission makes: the published pair now
    # reuses the roster its own canonicalization derived, so an emission makes
    # fewer class lookups than it did before that reuse (Plan 54 SP-28).
    swap_at = 10
    def lookup(name, **kwargs):
        nonlocal count
        if threading.current_thread() is not thread:
            return original_lookup(name, **kwargs)
        count += 1
        try:
            return original_lookup(name, **kwargs)
        finally:
            if count == swap_at:
                reached.set()
                assert finished.wait(20)
    def read(path):
        value = original_read(path)
        # Swap the committed generation inside the inner emission, after the
        # outer one has published and released the inner thread; the inner read
        # set must still refuse rather than silently reuse the old generation.
        if (threading.current_thread() is thread and path == cache / 'index.json'
                and finished.is_set() and not swapped):
            path.write_text('[]', encoding='utf-8')
            swapped.append(True)
        return value
    def emit_inner():
        try:
            bundle.emit_bundle(sample(), inner, {})
            results.append(None)
        except Exception as exc:
            results.append(exc)
        finally:
            reached.set()
    def journal(path, record):
        nonlocal thread
        original_journal(path, record)
        if path == outer and record['state'] == 'prepared' and thread is None:
            thread = threading.Thread(target=contextvars.copy_context().run, args=(emit_inner,))
            thread.start()
            assert reached.wait(20)
    monkeypatch.setattr(Path, 'read_bytes', read)
    monkeypatch.setattr(consume, '_resolve_class_type', lookup)
    monkeypatch.setattr(bundle, '_write_publish_transaction', journal)
    try:
        bundle.emit_bundle(sample(), outer, {})
    finally:
        finished.set()
        if thread:
            thread.join(20)
    assert thread is not None and not thread.is_alive()
    assert count >= swap_at and swapped
    assert len(results) == 1 and isinstance(results[0], ObjectInfoCacheCorruptError)
    assert not inner.exists() and not inner.with_suffix('.vibe.json').exists()


def test_symlinked_cache_root_matches_scalar_checks(tmp_path, monkeypatch):
    cache = cache_copy(tmp_path, monkeypatch)
    link = tmp_path / 'linked-cache'
    link.symlink_to(cache, target_is_directory=True)
    monkeypatch.setattr(consume, 'CACHE_DIR', link)
    expected = consume.get_class('ImageResizeKJ')
    read_set = consume.BundleReadSet()
    assert consume.get_class('ImageResizeKJ', read_set=read_set) == expected
    index = cache / 'index.json'
    index.write_text('[]', encoding='utf-8')
    with pytest.raises(ObjectInfoCacheCorruptError):
        consume.get_class('ImageResizeKJ')
    with pytest.raises(ObjectInfoCacheCorruptError):
        consume.get_class('ImageResizeKJ', read_set=read_set)


def committed_cache(tmp_path, monkeypatch):
    from vibecomfy.porting.object_info.serialize import build_cache

    cache = tmp_path / 'committed'
    for class_type, pack in [('ImageResizeKJ', 'PackA'), ('OtherNodeForTest', 'PackB')]:
        source = tmp_path / f'{pack}.json'
        source.write_text(json.dumps({class_type: {
            'python_module': f'custom_nodes.{pack}.nodes',
            'input': {'required': {}},
            'input_order': {'required': []},
            'output': ['IMAGE'], 'output_name': ['IMAGE'],
            'output_is_list': [False],
        }}), encoding='utf-8')
        build_cache(source, version='v1', cache_dir=cache)
    monkeypatch.setattr(consume, 'CACHE_DIR', cache)
    monkeypatch.setattr(consume, 'INDEX_PATH', cache / 'index.json')
    consume.reset_cache()
    assert consume.get_class('ImageResizeKJ') is not None
    root = cache / 'generations' / (cache / 'CURRENT').read_text(encoding='utf-8').strip()
    index = json.loads((root / 'index.json').read_text(encoding='utf-8'))
    return cache, root, index


def test_warm_committed_missing_marker_refuses_bundle(tmp_path, monkeypatch):
    cache, _, _ = committed_cache(tmp_path, monkeypatch)
    (cache / 'CURRENT').unlink()
    with pytest.raises(ObjectInfoCacheCorruptError, match='marker disappeared'):
        consume.get_class('ImageResizeKJ')
    dest = tmp_path / 'output' / 'workflow.py'
    with pytest.raises(ObjectInfoCacheCorruptError):
        bundle.emit_bundle(sample(), dest, {})
    assert not dest.exists()
    assert not dest.with_suffix('.vibe.json').exists()


def test_warm_committed_changed_unread_pack_refuses_bundle(tmp_path, monkeypatch):
    _, root, index = committed_cache(tmp_path, monkeypatch)
    first, second = index['ImageResizeKJ'], index['OtherNodeForTest']
    original_pack = consume.BundleReadSet._pack
    changed = []

    def replace_after_first(read_set, filename):
        result = original_pack(read_set, filename)
        if filename == first and not changed:
            path = root / second
            value = json.loads(path.read_text(encoding='utf-8'))
            value['OtherNodeForTest']['description'] = 'changed after generation validation'
            path.write_text(json.dumps(value), encoding='utf-8')
            changed.append(True)
        return result

    monkeypatch.setattr(consume.BundleReadSet, '_pack', replace_after_first)
    workflow = sample()
    workflow.add_node('OtherNodeForTest', uid='two')
    dest = tmp_path / 'output' / 'workflow.py'
    with pytest.raises(ObjectInfoCacheCorruptError):
        bundle.emit_bundle(workflow, dest, {})
    assert changed
    assert not dest.exists()
    assert not dest.with_suffix('.vibe.json').exists()


def test_warm_committed_manifest_change_refuses_bundle(tmp_path, monkeypatch):
    _, root, _ = committed_cache(tmp_path, monkeypatch)
    original_verify = consume.BundleReadSet.verify
    changed = []

    def change_manifest_then_verify(read_set):
        manifest = root / 'manifest.json'
        manifest.write_text(manifest.read_text(encoding='utf-8') + ' ', encoding='utf-8')
        changed.append(True)
        return original_verify(read_set)

    monkeypatch.setattr(consume.BundleReadSet, 'verify', change_manifest_then_verify)
    dest = tmp_path / 'output' / 'workflow.py'
    with pytest.raises(ObjectInfoCacheCorruptError):
        bundle.emit_bundle(sample(), dest, {})
    assert changed
    assert not dest.exists()
    assert not dest.with_suffix('.vibe.json').exists()


def test_warm_committed_loaded_pack_changed_before_first_witness_refuses_bundle(tmp_path, monkeypatch):
    _, root, index = committed_cache(tmp_path, monkeypatch)
    first = index['ImageResizeKJ']
    original_pack = consume.BundleReadSet._pack
    changed = []

    def replace_before_first(read_set, filename):
        if filename == first and not changed:
            path = root / first
            value = json.loads(path.read_text(encoding='utf-8'))
            value['ImageResizeKJ']['description'] = 'changed before first bundle witness'
            path.write_text(json.dumps(value), encoding='utf-8')
            changed.append(True)
        return original_pack(read_set, filename)

    monkeypatch.setattr(consume.BundleReadSet, '_pack', replace_before_first)
    dest = tmp_path / 'output' / 'workflow.py'
    with pytest.raises(ObjectInfoCacheCorruptError):
        bundle.emit_bundle(sample(), dest, {})
    assert changed
    assert not dest.exists()
    assert not dest.with_suffix('.vibe.json').exists()

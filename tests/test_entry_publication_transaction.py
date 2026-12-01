"""RS1.10: a caller refusal must not publish an entry revision."""
import json
import multiprocessing
import os
from pathlib import Path

import pytest

from tests._cli_helpers import _write_port_node_index, _write_port_workflow
from vibecomfy.entries import discover_entries, import_as_entry, load_entry


def _tree(root):
    return {path.relative_to(root): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}


@pytest.mark.parametrize("replace", [False, True], ids=["new", "replacement"])
def test_refused_staged_revision_never_publishes(tmp_path, monkeypatch, replace):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    destination = root / "sample"
    original = import_as_entry(source, "sample", root) if replace else None
    if replace:
        (destination / "code-approvals.json").write_bytes(b'["previous-sidecar"]\n')
    else:
        root.mkdir()
    before = _tree(root)

    def refuse(staged, revision):
        assert Path(staged["bundle"]).is_relative_to(revision)
        assert Path(staged["bundle"], "workflow.py").is_file()
        assert load_entry(revision) == staged
        assert discover_entries(root) == ([original] if replace else [])
        (revision / "code-approvals.json").write_bytes(b'["unpublished"]\n')
        raise ValueError("staged actual nodes refused")

    with pytest.raises(ValueError, match="staged actual nodes refused"):
        import_as_entry(source, "sample", root, replace=replace, before_publish=refuse)
    assert _tree(root) == before
    assert discover_entries(root) == ([original] if replace else [])


@pytest.mark.parametrize("replace", [False, True], ids=["new", "replacement"])
def test_staged_attachments_are_published_with_selected_bundle(tmp_path, monkeypatch, replace):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    destination = root / "sample"
    original = import_as_entry(source, "sample", root) if replace else None
    previous = None
    if replace:
        (destination / "code-approvals.json").write_bytes(b'["previous"]\n')
        previous = _tree(destination)
    seen = []

    def attach(staged, revision):
        assert load_entry(revision) == staged
        assert discover_entries(root) == ([original] if replace else [])
        seen.append(Path(staged["bundle"], "workflow.py").read_bytes())
        (revision / "code-approvals.json").write_bytes(b'["approved"]\n')

    published = import_as_entry(source, "sample", root, replace=replace, before_publish=attach)
    revision = Path(published["bundle"]).parent
    assert len(seen) == 1
    assert Path(published["bundle"], "workflow.py").read_bytes() == seen[0]
    assert (revision / "code-approvals.json").read_bytes() == b'["approved"]\n'
    assert load_entry(revision) == published
    assert discover_entries(root) == [published]
    if replace:
        for path, value in previous.items():
            if path != Path("entry.json") and value is not None:
                assert (destination / path).read_bytes() == value


def test_direct_replacement_has_versioned_anchor_but_no_approval_inheritance(tmp_path, monkeypatch):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    first = import_as_entry(source, "sample", root)
    entry = root / "sample"
    root_sidecar = entry / "code-approvals.json"
    root_sidecar.write_bytes(b'["initial"]\n')

    def attach(staged, revision):
        assert load_entry(revision) == staged
        (revision / "code-approvals.json").write_bytes(b'["previous-revision"]\n')

    approved = import_as_entry(source, "sample", root, replace=True, before_publish=attach)
    old_revision = Path(approved["bundle"]).parent
    before = _tree(entry)
    direct = import_as_entry(source, "sample", root, replace=True)
    revision = Path(direct["bundle"]).parent
    assert revision != old_revision
    assert revision.name.startswith("revision-v2-")
    assert old_revision.name.startswith("revision-v2-")
    assert load_entry(revision) == direct
    assert load_entry(old_revision) == approved
    assert not (revision / "code-approvals.json").exists()
    assert discover_entries(root) == [direct]
    assert root_sidecar.read_bytes() == b'["initial"]\n'
    assert Path(first["bundle"], "workflow.py").is_file()
    for path, value in before.items():
        if path != Path("entry.json") and value is not None:
            assert (entry / path).read_bytes() == value


def _racing_import(source, root, replacing, explicit, expected, index,
                   staged, proceed, attempting, committing, finish_swap, results):
    """Run the actual publisher in a fresh process, pausing only its final swap."""
    from vibecomfy import entries

    destination = root / "sample"
    real_replace, real_rename = os.replace, os.rename

    def commit(operation, src, dst, *args, **kwargs):
        selected = destination / "entry.json" if replacing else destination
        if Path(dst) == selected:
            committing.set()
            if index == 0:
                assert finish_swap.wait(20), "first publisher was not released"
        return operation(src, dst, *args, **kwargs)

    def attach(entry, revision):
        for name in ("code-approvals.json", "requirements.lock", "action-receipt.json"):
            (revision / name).write_bytes(f"publisher-{index}:{name}\n".encode())
        staged.set()
        assert proceed.wait(20), "staged publisher was not released"
        attempting.set()

    os.replace = lambda src, dst, *a, **kw: commit(real_replace, src, dst, *a, **kw)
    os.rename = lambda src, dst, *a, **kw: commit(real_rename, src, dst, *a, **kw)
    try:
        options = {"expected_selection": expected} if explicit else {}
        entry = entries.import_as_entry(source, "sample", root, replace=replacing,
                                        before_publish=attach, **options)
        results.put((index, "published", entry, os.getpid()))
    except Exception as exc:
        results.put((index, type(exc).__name__, str(exc), os.getpid()))
    finally:
        os.replace, os.rename = real_replace, real_rename


@pytest.mark.parametrize("explicit", [False, True], ids=["legacy", "expected"])
@pytest.mark.parametrize("replacing", [True, False], ids=["replacement", "absent"])
def test_real_publishers_serialize_selection_and_preserve_winner(tmp_path, monkeypatch,
                                                               replacing, explicit):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    destination = root / "sample"
    original = import_as_entry(source, "sample", root) if replacing else None
    expected = (destination / "entry.json").read_bytes() if replacing else None
    if replacing:
        (destination / "code-approvals.json").write_bytes(b"original receipt\n")
    original_bytes = _tree(destination)

    # Spawn rather than fork: the two publishers share no Python lock/state.
    context = multiprocessing.get_context("spawn")
    staged = [context.Event(), context.Event()]
    proceed = [context.Event(), context.Event()]
    attempting = [context.Event(), context.Event()]
    committing = [context.Event(), context.Event()]
    finish_swap, results = context.Event(), context.Queue()
    publishers = [context.Process(target=_racing_import, args=(
        source, root, replacing, explicit, expected, index, staged[index],
        proceed[index], attempting[index], committing[index], finish_swap, results,
    )) for index in range(2)]
    try:
        for publisher in publishers:
            publisher.start()
        assert all(event.wait(20) for event in staged), "both real hooks must stage"
        assert discover_entries(root) == ([original] if replacing else [])
        proceed[0].set()
        assert committing[0].wait(20), "first publisher must reach its real swap"
        proceed[1].set()
        assert attempting[1].wait(20), "second publisher must attempt publication"
        second_entered_swap = committing[1].wait(0.5)
        finish_swap.set()
        outcomes = sorted([results.get(timeout=20), results.get(timeout=20)])
        for publisher in publishers:
            publisher.join(timeout=20)
            assert publisher.exitcode == 0
    finally:
        finish_swap.set()
        for event in proceed:
            event.set()
        for publisher in publishers:
            if publisher.pid is not None:
                publisher.join(timeout=2)
                if publisher.is_alive():
                    publisher.terminate()
                    publisher.join(timeout=2)
        results.close()
        results.join_thread()

    assert not second_entered_swap, "comparison and swap must share one lock"
    assert outcomes[0][1] == "published", outcomes
    assert outcomes[1][1] == "FileExistsError", outcomes
    assert "selection changed" in outcomes[1][2], outcomes
    assert len({outcome[3] for outcome in outcomes} | {os.getpid()}) == 3
    winner = outcomes[0][2]
    assert load_entry(destination) == winner
    assert discover_entries(root) == [winner]
    revision = Path(winner["bundle"]).parent
    assert load_entry(revision) == winner
    assert Path(winner["bundle"], "source.json").read_bytes() == source.read_bytes()
    for name in ("code-approvals.json", "requirements.lock", "action-receipt.json"):
        assert (revision / name).read_bytes() == f"publisher-0:{name}\n".encode()
    assert not list(root.glob(".entry-stage-*"))
    assert list(destination.glob("revision-v2-*")) == ([revision] if replacing else [])
    for path, value in original_bytes.items():
        if path != Path("entry.json") and value is not None:
            assert (destination / path).read_bytes() == value


@pytest.mark.parametrize("replacing", [False, True], ids=["absent", "replacement"])
def test_explicit_selection_preserves_failed_hook_and_can_retry(tmp_path, monkeypatch, replacing):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    root.mkdir()
    destination = root / "sample"
    original = import_as_entry(source, "sample", root) if replacing else None
    expected = (destination / "entry.json").read_bytes() if replacing else None
    before = _tree(root)

    def refuse(staged, revision):
        assert discover_entries(root) == ([original] if replacing else [])
        for name in ("code-approvals.json", "requirements.lock", "action-receipt.json"):
            (revision / name).write_bytes(b"not published\n")
        raise ValueError("actual staged validation refused")

    with pytest.raises(ValueError, match="actual staged validation refused"):
        import_as_entry(source, "sample", root, replace=True,
                        expected_selection=expected, before_publish=refuse)
    assert _tree(root) == before
    selected = import_as_entry(source, "sample", root, replace=True,
                               expected_selection=expected)
    assert load_entry(destination) == selected
    assert load_entry(Path(selected["bundle"]).parent) == selected
    assert not (Path(selected["bundle"]).parent / "action-receipt.json").exists()


@pytest.mark.parametrize("change", ["replacement", "manifest-bytes", "manifest-field", "absence"])
def test_explicit_stale_selection_refuses_before_staging(tmp_path, monkeypatch, change):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    destination = root / "sample"
    import_as_entry(source, "sample", root)
    entry_file = destination / "entry.json"
    expected = entry_file.read_bytes()
    if change == "replacement":
        import_as_entry(source, "sample", root, replace=True)
    elif change == "manifest-bytes":
        # Same parsed fields are still different exact manifest identity.
        entry_file.write_bytes(expected + b"\n")
    elif change == "manifest-field":
        manifest = json.loads(expected)
        manifest["defaults"] = {"image": "other.png"}
        entry_file.write_text(json.dumps(manifest), encoding="utf-8")
    else:
        destination.rename(root / "removed-entry")
    before = _tree(root)
    hooks = []
    with pytest.raises(FileExistsError, match="selection changed"):
        import_as_entry(source, "sample", root, replace=True, expected_selection=expected,
                        before_publish=lambda *args: hooks.append(args))
    assert hooks == []
    assert _tree(root) == before


@pytest.mark.parametrize("occupied", ["entry", "empty-directory", "foreign-directory", "file"])
def test_expected_absence_refuses_every_occupied_destination(tmp_path, monkeypatch, occupied):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    root.mkdir()
    destination = root / "sample"
    if occupied == "entry":
        import_as_entry(source, "sample", root)
    elif occupied == "file":
        destination.write_bytes(b"foreign file\n")
    else:
        destination.mkdir()
        if occupied == "foreign-directory":
            (destination / "receipt").write_bytes(b"foreign receipt\n")
    before = _tree(root)
    with pytest.raises(FileExistsError):
        import_as_entry(source, "sample", root, replace=True, expected_selection=None)
    assert _tree(root) == before


@pytest.mark.parametrize("replacing", [False, True], ids=["absent", "replacement"])
@pytest.mark.parametrize("refuse_hook", [False, True], ids=["stale-selection", "failed-hook"])
def test_hook_can_publish_competitor_without_lock_or_rollback(tmp_path, monkeypatch,
                                                           replacing, refuse_hook):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    destination = root / "sample"
    original = import_as_entry(source, "sample", root) if replacing else None
    expected = (destination / "entry.json").read_bytes() if replacing else None
    winner = {}

    def attach_winner(staged, revision):
        for name in ("code-approvals.json", "requirements.lock", "action-receipt.json"):
            (revision / name).write_bytes(b"winning receipt\n")

    def publish_competitor(staged, revision):
        assert discover_entries(root) == ([original] if replacing else [])
        (revision / "action-receipt.json").write_bytes(b"losing receipt\n")
        # This real nested publisher must finish while the outer hook is
        # still active: holding an entry lock across the hook would deadlock.
        winner["entry"] = import_as_entry(source, "sample", root, replace=True,
                                          expected_selection=expected,
                                          before_publish=attach_winner)
        winner["manifest"] = (destination / "entry.json").read_bytes()
        winner["revision"] = Path(winner["entry"]["bundle"]).parent
        winner["files"] = _tree(winner["revision"])
        if refuse_hook:
            raise ValueError("outer hook refused after winner published")

    error, message = ((ValueError, "outer hook refused") if refuse_hook
                      else (FileExistsError, "selection changed"))
    with pytest.raises(error, match=message):
        import_as_entry(source, "sample", root, replace=True, expected_selection=expected,
                        before_publish=publish_competitor)
    assert (destination / "entry.json").read_bytes() == winner["manifest"]
    assert load_entry(destination) == winner["entry"]
    assert _tree(winner["revision"]) == winner["files"]
    assert discover_entries(root) == [winner["entry"]]
    assert not list(root.glob(".entry-stage-*"))
    assert list(destination.glob("revision-v2-*")) == ([winner["revision"]] if replacing else [])


def test_selection_lock_is_stable_and_released_after_swap_failure(tmp_path, monkeypatch):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    original = import_as_entry(source, "sample", root)
    destination = root / "sample"
    expected = (destination / "entry.json").read_bytes()
    locks = list(root.glob(".entry-selection-*.lock"))
    assert len(locks) == 1
    lock_stat = locks[0].stat()
    before = _tree(root)
    real_replace = os.replace

    def fail(src, dst, *args, **kwargs):
        if Path(dst) == destination / "entry.json":
            raise OSError("selected manifest swap refused")
        return real_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match="selected manifest swap refused"):
            import_as_entry(source, "sample", root, replace=True, expected_selection=expected)
    assert _tree(root) == before
    assert load_entry(destination) == original
    selected = import_as_entry(source, "sample", root, replace=True, expected_selection=expected)
    assert load_entry(destination) == selected
    assert list(root.glob(".entry-selection-*.lock")) == locks
    assert os.path.samestat(lock_stat, locks[0].stat())
    assert locks[0].read_bytes() == b""


@pytest.mark.parametrize("replacing", [False, True], ids=["absent", "replacement"])
def test_unsupported_selection_lock_refuses_without_publication(tmp_path, monkeypatch, replacing):
    from vibecomfy import entries

    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    source = _write_port_workflow(tmp_path)
    root = tmp_path / "entries"
    root.mkdir()
    original = import_as_entry(source, "sample", root) if replacing else None
    expected = (root / "sample" / "entry.json").read_bytes() if replacing else None
    before = _tree(root)
    monkeypatch.setattr(entries, "_fcntl", None)
    monkeypatch.setattr(entries, "_msvcrt", None)
    with pytest.raises(OSError, match="requires a supported OS file lock"):
        import_as_entry(source, "sample", root, replace=True, expected_selection=expected)
    assert _tree(root) == before
    assert discover_entries(root) == ([original] if replacing else [])


@pytest.mark.parametrize("invalid", ["entry.json", {}, bytearray(b"manifest"), False])
def test_expected_selection_rejects_non_byte_tokens_without_writes(tmp_path, invalid):
    root = tmp_path / "entries"
    with pytest.raises(TypeError, match="exact entry.json bytes or None"):
        import_as_entry(tmp_path / "unused.json", "sample", root, expected_selection=invalid)
    assert not root.exists()


"""WS-12: observed fingerprints, not model authenticity or download grants."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest

from tests._cli_helpers import _write_port_node_index, _write_port_workflow
from vibecomfy import fetch
from vibecomfy.entries import discover_entries, import_as_entry, load_entry


ASSET = {
    "name": "sample.safetensors",
    "subdir": "checkpoints",
    "url": "https://example.test/sample.safetensors",
    "sha256": None,
    "size_bytes": None,
}
BODY = b"fake-model-bytes"


@pytest.fixture
def fake_client():
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=BODY)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        yield client, calls


def _bounds(root, *, max_bytes=64, allow=True):
    # This is deliberately a fake *caller* policy. Production must check
    # actual selected loader, target and grant, not infer safety from suffix.
    def authorize(asset, path, ceiling):
        return (allow and asset == ASSET
                and path == root / "checkpoints" / ASSET["name"]
                and ceiling == max_bytes)

    return fetch.FirstUseBounds(max_bytes, authorize)


@pytest.fixture
def entry_source(tmp_path, monkeypatch):
    _write_port_node_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    return _write_port_workflow(tmp_path)


def test_fake_download_to_entry_receipt_round_trip(tmp_path, fake_client, entry_source):
    models = tmp_path / "models"
    client, calls = fake_client
    bounds = _bounds(models)
    entry_root = tmp_path / "entries"
    previous = import_as_entry(entry_source, "sample", entry_root)
    path = fetch.download(ASSET, root=models, client=client, first_use=bounds)
    assert path.read_bytes() == BODY
    current = fetch.read_resolution_receipt(ASSET, root=models)
    assert current is not None
    assert current["observed_sha256"] == hashlib.sha256(BODY).hexdigest()
    assert current["size_bytes"] == len(BODY)

    def attach(staged, revision):
        assert load_entry(revision) == staged
        assert discover_entries(entry_root) == [previous]
        # An explicit plan's model declaration, passed by the authorized
        # caller; the fixture proves real entry publication, not plan admission.
        fetch.write_bundle_model_receipts(Path(staged["bundle"]), [(ASSET, bounds)], root=models)

    selected = import_as_entry(entry_source, "sample", entry_root, replace=True, before_publish=attach)
    assert discover_entries(entry_root) == [selected]
    assert fetch.read_bundle_model_receipts(Path(previous["bundle"]), [ASSET]) == [ASSET]
    pinned, = fetch.read_bundle_model_receipts(Path(selected["bundle"]), [ASSET])
    assert pinned == {**ASSET, "sha256": hashlib.sha256(BODY).hexdigest(), "size_bytes": len(BODY)}
    assert ASSET["sha256"] is None and ASSET["size_bytes"] is None
    assert fetch.read_resolution_receipt(ASSET, root=models) == current
    assert fetch.download(pinned, root=models, client=client) == path
    assert calls == [ASSET["url"]]
    # Same-size mutation must fail on next use; never silently repin.
    previous_stat = path.stat()
    path.write_bytes(b"x" * len(BODY))
    os.utime(path, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000_000))
    with pytest.raises(RuntimeError, match="sha256 mismatch"):
        fetch.download(pinned, root=models, client=client)
    assert calls == [ASSET["url"]]
    with pytest.raises(ValueError, match="does not match"):
        fetch.read_bundle_model_receipts(Path(selected["bundle"]), [{**ASSET, "url": ASSET["url"] + "?new=1"}])


def test_staged_receipt_carries_through_interrupted_publication(tmp_path, fake_client, monkeypatch):
    models = tmp_path / "models"
    client, calls = fake_client
    bounds = _bounds(models)
    published = fetch.local_path(ASSET, root=models)
    real_replace = os.replace

    class InterruptedSwap:
        """Swap the staged body into place, then fail like a crashed publisher."""

        def __getattr__(self, name):
            return getattr(os, name)

        @staticmethod
        def replace(source, destination):
            real_replace(source, destination)
            if Path(destination) == published:
                raise OSError("interrupted after model publication")

    monkeypatch.setattr(fetch, "os", InterruptedSwap())
    with pytest.raises(OSError, match="interrupted after model publication"):
        fetch.download(ASSET, root=models, client=client, first_use=bounds)
    assert published.read_bytes() == BODY
    # The staged body's identity is already published for the final path.
    receipt = fetch.read_resolution_receipt(ASSET, root=models)
    assert receipt is not None
    assert receipt["observed_sha256"] == hashlib.sha256(BODY).hexdigest()
    assert receipt["size_bytes"] == len(BODY)
    assert receipt["stat"] == fetch._model_stat_fingerprint(published)
    monkeypatch.setattr(fetch, "os", os)
    assert fetch.download(ASSET, root=models, client=client, first_use=bounds) == published
    assert calls == [ASSET["url"]]


def test_mutated_source_receipt_cannot_be_promoted(tmp_path, fake_client):
    client, calls = fake_client
    bounds = _bounds(tmp_path)
    path = fetch.download(ASSET, root=tmp_path, client=client, first_use=bounds)
    path.write_bytes(b"tampered")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(RuntimeError, match="no matching source receipt"):
        fetch.write_bundle_model_receipts(bundle, [(ASSET, bounds)], root=tmp_path)
    assert list(bundle.iterdir()) == []
    with pytest.raises(RuntimeError, match="no matching source receipt"):
        fetch.download(ASSET, root=tmp_path, client=client, first_use=bounds)
    assert calls == [ASSET["url"]]


def test_bounded_first_use_refuses_before_io_or_publication(tmp_path, fake_client):
    client, calls = fake_client
    with pytest.raises(PermissionError, match="authorization refused"):
        fetch.download(ASSET, root=tmp_path, client=client, first_use=_bounds(tmp_path, allow=False))
    assert calls == []
    with pytest.raises(ValueError, match="positive byte ceiling"):
        fetch.download(ASSET, root=tmp_path, client=client, first_use=_bounds(tmp_path, max_bytes=0))
    assert calls == []
    with pytest.raises(RuntimeError, match="byte ceiling"):
        fetch.download(ASSET, root=tmp_path, client=client, first_use=_bounds(tmp_path, max_bytes=4))
    assert not fetch.local_path(ASSET, root=tmp_path).exists()
    assert not list(tmp_path.rglob("*.tmp"))
    assert fetch.read_resolution_receipt(ASSET, root=tmp_path) is None


def test_declared_size_is_a_stricter_bound(tmp_path, fake_client):
    client, calls = fake_client
    sized = {**ASSET, "size_bytes": 4}
    bounds = fetch.FirstUseBounds(64, lambda asset, path, ceiling: asset == sized)
    with pytest.raises(RuntimeError, match="declared size"):
        fetch.download(sized, root=tmp_path, client=client, first_use=bounds)
    assert calls == [ASSET["url"]]
    assert not fetch.local_path(sized, root=tmp_path).exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_new_destination_bytes_are_not_replaced(tmp_path, fake_client):
    client, calls = fake_client
    path = fetch.local_path(ASSET, root=tmp_path)

    def authorize(asset, destination, ceiling):
        if calls:
            path.write_bytes(b"other-writer")
        return True

    with pytest.raises(RuntimeError, match="destination changed"):
        fetch.download(ASSET, root=tmp_path, client=client, first_use=fetch.FirstUseBounds(64, authorize))
    assert path.read_bytes() == b"other-writer"
    assert fetch.read_resolution_receipt(ASSET, root=tmp_path) is None
    assert not list(tmp_path.rglob("*.tmp"))


def test_cancellation_before_model_publish_removes_stage(tmp_path, fake_client):
    client, calls = fake_client

    class Cancelled(Exception):
        pass

    def authorize(asset, path, ceiling):
        # The second check occurs after the independently verified staged body.
        if calls:
            raise Cancelled("cancel before model publish")
        return True

    with pytest.raises(Cancelled, match="cancel before model publish"):
        fetch.download(ASSET, root=tmp_path, client=client, first_use=fetch.FirstUseBounds(64, authorize))
    assert calls == [ASSET["url"]]
    assert not fetch.local_path(ASSET, root=tmp_path).exists()
    assert not list(tmp_path.rglob("*.tmp"))
    assert fetch.read_resolution_receipt(ASSET, root=tmp_path) is None


def test_cancel_before_entry_publish_preserves_previous_revision(tmp_path, fake_client, entry_source):
    models = tmp_path / "models"
    client, _ = fake_client
    bounds = _bounds(models)
    root = tmp_path / "entries"
    previous = import_as_entry(entry_source, "sample", root)
    before = {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}
    fetch.download(ASSET, root=models, client=client, first_use=bounds)

    def cancel(staged, revision):
        assert load_entry(revision) == staged
        fetch.write_bundle_model_receipts(Path(staged["bundle"]), [(ASSET, bounds)], root=models)
        assert (Path(staged["bundle"]) / "observed-models.json").is_file()
        raise RuntimeError("cancel before entry publish")

    with pytest.raises(RuntimeError, match="cancel before entry publish"):
        import_as_entry(entry_source, "sample", root, replace=True, before_publish=cancel)
    assert discover_entries(root) == [previous]
    assert {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")} == before


def test_cancel_before_receipt_publication_removes_staging(tmp_path, fake_client):
    models = tmp_path / "models"
    client, _ = fake_client
    fetch.download(ASSET, root=models, client=client, first_use=_bounds(models))
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    checks = 0

    def authorize(asset, path, ceiling):
        nonlocal checks
        checks += 1
        if checks == 3:
            raise RuntimeError("cancel before receipt publication")
        return True

    with pytest.raises(RuntimeError, match="cancel before receipt publication"):
        fetch.write_bundle_model_receipts(
            bundle, [(ASSET, fetch.FirstUseBounds(64, authorize))], root=models
        )
    assert list(bundle.iterdir()) == []


def test_malformed_bundle_receipt_refuses(tmp_path):
    path = tmp_path / "observed-models.json"
    path.write_text(json.dumps({"schema_version": 1, "kind": "observed_model_fingerprints", "models": [
        {"declaration_sha256": "a" * 64, "observed_sha256": "not-a-hash", "size_bytes": 1}
    ]}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid or duplicate"):
        fetch.read_bundle_model_receipts(tmp_path, [ASSET])

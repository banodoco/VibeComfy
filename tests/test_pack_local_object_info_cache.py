"""CS-16: a separately captured, pack-owned object_info library.

No ComfyUI process, registry request or GPU is needed. The ordinary cache
writer produces the exact index and normalized capture bytes used by a pack.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from vibecomfy.errors import ObjectInfoCacheCorruptError
from vibecomfy.porting.object_info import consume
from vibecomfy.porting.object_info.index import CAPTURES
from vibecomfy.porting.object_info.serialize import CacheIdentity, build_cache

PIN = "a" * 40
SECOND_PIN = "b" * 40


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    root.mkdir()
    monkeypatch.setattr(consume, "CACHE_DIR", root)
    monkeypatch.setattr(consume, "INDEX_PATH", root / "index.json")
    consume.reset_cache()
    yield root
    consume.reset_cache()


def capture(tmp_path, destination, slug, classes, *, pin=PIN, select_default=True, published=False):
    """Use the real capture writer, optionally ship only its indexed artifacts."""
    source = tmp_path / f"{slug}-raw.json"
    source.write_text(json.dumps({
        name: {
            "python_module": f"custom_nodes.{slug}.nodes",
            "input": {"required": {"value": ["INT", {"default": number}]}},
            "input_order": {"required": ["value"]},
            "output": ["IMAGE"], "output_name": ["image"], "output_is_list": [False],
        }
        for name, number in classes.items()
    }), encoding="utf-8")
    staging = destination if published else tmp_path / f"{slug}-staging"
    assert build_cache(source, version="toy-cpu", cache_dir=staging,
        identity=CacheIdentity(pack_slug=slug, pack_version="toy-cpu",
            git_commit=pin, source_kind="runtime_object_info"),
        select_default=select_default) == (len(classes), 1)
    if not published:
        destination.mkdir(parents=True, exist_ok=True)
        index = json.loads((staging / "index.json").read_text(encoding="utf-8"))
        filenames = {filename for files in index[CAPTURES].values() for filename in files}
        for filename in {"index.json", *filenames}:
            shutil.copyfile(staging / filename, destination / filename)
    return destination / "index.json"


def by_id(name, slug, pin=PIN, **options):
    return consume.get_class_by_identity(name, pack_slug=slug, git_commit=pin, **options)


def test_toy_pack_admission_removal_and_shared_defaults(tmp_path, cache):
    shared_index = capture(tmp_path, cache, "ExistingPack", {"ExistingNode": 7})
    baseline = shared_index.read_bytes()
    existing = consume.get_class("ExistingNode")
    assert existing is not None
    local_root = cache / "packs" / "ToyLibrary"
    index = capture(tmp_path, local_root, "ToyLibrary", {"ToyLibraryNode": 13})
    data = json.loads(index.read_text(encoding="utf-8"))
    filename = data["ToyLibraryNode"]
    assert data[CAPTURES][json.dumps(["ToyLibrary", "git_commit", PIN], separators=(",", ":"))] == [filename]
    original_bytes = (local_root / filename).read_bytes()

    entry = consume.get_class("ToyLibraryNode")
    assert entry is not None and entry["pack_slug"] == "ToyLibrary"
    assert entry["git_commit"] == PIN
    assert consume.class_defaults("ToyLibraryNode") == {"value": 13}
    assert by_id("ToyLibraryNode", "ToyLibrary") == entry
    assert by_id("ToyLibraryNode", "ToyLibrary", SECOND_PIN) is None
    assert by_id("ToyLibraryNode", "ExistingPack") is None
    assert consume.get_classes(["ExistingNode", "ToyLibraryNode"]) == {
        "ExistingNode": existing, "ToyLibraryNode": entry,
    }
    assert consume.list_classes() == ["ExistingNode", "ToyLibraryNode"]
    read_set = consume.BundleReadSet()
    assert consume.get_class("ToyLibraryNode", read_set=read_set) == entry
    assert by_id("ToyLibraryNode", "ToyLibrary", read_set=read_set) == entry
    read_set.verify()

    # Removal is an index operation, not a scan of loose provider files.
    # Dropping just the class default holds its exact identity for reuse.
    data.pop("ToyLibraryNode")
    index.write_text(json.dumps(data), encoding="utf-8")
    assert consume.get_class("ToyLibraryNode") is None
    assert by_id("ToyLibraryNode", "ToyLibrary") == entry
    assert consume.list_classes() == ["ExistingNode"]
    with pytest.raises(ObjectInfoCacheCorruptError, match="changed"):
        read_set.verify()
    index.write_text("{}", encoding="utf-8")
    assert consume.get_class("ToyLibraryNode") is None
    assert by_id("ToyLibraryNode", "ToyLibrary") is None
    assert consume.get_classes(["ExistingNode", "ToyLibraryNode"]) == {"ExistingNode": existing}
    assert consume.list_classes() == ["ExistingNode"]
    assert consume.cache_stats()["total_classes"] == 1
    assert shared_index.read_bytes() == baseline
    assert consume.get_class("ExistingNode") == existing
    assert by_id("ExistingNode", "ExistingPack") == existing
    assert (local_root / filename).read_bytes() == original_bytes


def test_loose_capture_without_index_is_not_admitted(tmp_path, cache):
    local = cache / "packs" / "ToyLibrary"
    index = capture(tmp_path, local, "ToyLibrary", {"ToyLibraryNode": 4})
    index.unlink()
    assert consume.get_class("ToyLibraryNode") is None
    assert by_id("ToyLibraryNode", "ToyLibrary") is None
    assert "ToyLibraryNode" not in consume.get_classes(["ToyLibraryNode"])
    assert "ToyLibraryNode" not in consume.list_classes()


def test_explicit_identity_separates_pack_collisions(tmp_path, cache):
    capture(tmp_path, cache, "ExistingPack", {"ExistingNode": 7})
    capture(tmp_path, cache / "packs" / "ToyLibrary", "ToyLibrary",
            {"ExistingNode": 13, "ToyCollision": 11})
    capture(tmp_path, cache / "packs" / "SecondToy", "SecondToy",
            {"ToyCollision": 29}, pin=SECOND_PIN)
    assert consume.get_class("ExistingNode")["pack_slug"] == "ExistingPack"
    assert by_id("ExistingNode", "ToyLibrary")["pack_slug"] == "ToyLibrary"
    assert by_id("ExistingNode", "ExistingPack")["pack_slug"] == "ExistingPack"
    with pytest.raises(ObjectInfoCacheCorruptError, match="ambiguous pack-local defaults"):
        consume.get_class("ToyCollision")
    with pytest.raises(ObjectInfoCacheCorruptError, match="ambiguous pack-local defaults"):
        consume.get_classes(["ToyCollision"])
    assert by_id("ToyCollision", "ToyLibrary")["pack_slug"] == "ToyLibrary"
    assert by_id("ToyCollision", "SecondToy", SECOND_PIN)["pack_slug"] == "SecondToy"
    assert by_id("ToyCollision", "SecondToy") is None
    with pytest.raises(ObjectInfoCacheCorruptError, match="ambiguous pack-local defaults"):
        consume.get_class("ToyCollision", read_set=consume.BundleReadSet())


@pytest.mark.parametrize("defect", ["owner", "unheld", "entry", "path"])
def test_pack_local_index_refuses_wrong_owner_unheld_or_unsafe_bytes(tmp_path, cache, defect):
    local = cache / "packs" / "ToyLibrary"
    index = capture(tmp_path, local, "ToyLibrary", {"ToyLibraryNode": 4})
    data = json.loads(index.read_text(encoding="utf-8"))
    filename = data["ToyLibraryNode"]
    key = next(iter(data[CAPTURES]))
    if defect == "owner":
        data[CAPTURES][json.dumps(["OtherPack", "git_commit", PIN])] = data[CAPTURES].pop(key)
    elif defect == "unheld":
        data[CAPTURES] = {}
    elif defect == "entry":
        payload = json.loads((local / filename).read_text(encoding="utf-8"))
        payload["ToyLibraryNode"]["git_commit"] = SECOND_PIN
        (local / filename).write_text(json.dumps(payload), encoding="utf-8")
    else:
        data["ToyLibraryNode"] = "../outside.json"
    index.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ObjectInfoCacheCorruptError, match="pack-local|unsafe"):
        consume.get_class("ToyLibraryNode")
    with pytest.raises(ObjectInfoCacheCorruptError, match="pack-local|unsafe"):
        consume.get_class("ToyLibraryNode", read_set=consume.BundleReadSet())
    assert by_id("ToyLibraryNode", "OtherPack") is None


def test_bundle_read_set_notices_new_pack_after_miss(tmp_path, cache):
    read_set = consume.BundleReadSet()
    assert consume.get_class("ToyLibraryNode", read_set=read_set) is None
    read_set.verify()
    capture(tmp_path, cache / "packs" / "ToyLibrary", "ToyLibrary", {"ToyLibraryNode": 6})
    with pytest.raises(ObjectInfoCacheCorruptError, match="changed"):
        read_set.verify()
    assert consume.get_class("ToyLibraryNode")["pack_slug"] == "ToyLibrary"


def test_bulk_snapshot_and_committed_pack_local_capture(tmp_path, cache):
    local = cache / "packs" / "ToyLibrary"
    capture(tmp_path, local, "ToyLibrary", {"ToyLibraryNode": 5}, published=True)
    entry = by_id("ToyLibraryNode", "ToyLibrary")
    assert entry is not None
    assert consume.get_classes(["ToyLibraryNode"]) == {"ToyLibraryNode": entry}
    with consume.class_entry_snapshot(["ToyLibraryNode"]):
        assert consume.get_class("ToyLibraryNode") == entry
    # In a committed local cache the generation's hash, not the flat mirror,
    # authenticates the capture.
    marker = (local / "CURRENT").read_text(encoding="utf-8").strip()
    generation = local / "generations" / marker
    index = json.loads((generation / "index.json").read_text(encoding="utf-8"))
    (generation / index["ToyLibraryNode"]).write_text("{}", encoding="utf-8")
    with pytest.raises(ObjectInfoCacheCorruptError, match="hash check|changed"):
        consume.get_class("ToyLibraryNode")
    with pytest.raises(ObjectInfoCacheCorruptError, match="hash check|changed"):
        by_id("ToyLibraryNode", "ToyLibrary")

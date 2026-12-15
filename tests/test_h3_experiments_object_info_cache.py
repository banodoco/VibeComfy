"""Reproduce the four U4 schemas from exact real CPU capture #7340144285.

This is schema provenance, not node execution, worker installation or a CC-14
footprint pass. The original isolated CPU footprint verdict was refused.
"""
import hashlib
import json
import tomllib
from pathlib import Path

from vibecomfy.node_packs import compute_schema_hash
from vibecomfy.porting.object_info import consume
from vibecomfy.porting.object_info.serialize import CacheIdentity, build_cache

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "vibecomfy/porting/cache/object_info"
RAW = ROOT / "tests/fixtures/comfyui/h3-experiments-object-info.json"
SLUG = "ComfyUI-MiniMaxH3-Experiment"
PIN = "14cc4824d965f7c900b427b4d2d0241c8e7df58c"
FILE = "ComfyUI-MiniMaxH3-Experiment@cpu-runtime.json"
RAW_SHA = "e4bdd27f448aa5ff01a3488019b0bf8bad03520f3b96d81746328d87732e0273"
CACHE_SHA = "5148f7ef8a9fb39c17cdbbf4a241786544cd029649eb2206dc0fbd160413d8de"
SCHEMA_SHA = "3a33eb88ad8719288c54769dfe8676ac14a822dff2032a96706b999de277c441"
CLASSES = {
    "H3ExperimentsGeneratedTimelineOffset", "H3ExperimentsMaskProfile",
    "H3ExperimentsOmniReferenceBlend", "H3ExperimentsVirtualHeadStart",
}


def test_h3_experiments_capture_reproduces_shipped_cache(tmp_path):
    assert hashlib.sha256(RAW.read_bytes()).hexdigest() == RAW_SHA
    source = json.loads(RAW.read_bytes())
    assert set(source) == CLASSES
    assert build_cache(RAW, version="cpu-runtime", cache_dir=tmp_path, identity=CacheIdentity(
        pack_slug=SLUG, pack_version="cpu-runtime", git_commit=PIN,
        source_kind="runtime_object_info",
    )) == (4, 1)
    shipped = (CACHE / FILE).read_bytes()
    assert hashlib.sha256(shipped).hexdigest() == CACHE_SHA
    assert (tmp_path / FILE).read_bytes() == shipped
    lock = tomllib.loads((ROOT / "custom_nodes.lock").read_text())["nodepacks"][SLUG]
    assert lock["commit"] == lock["git_commit_sha"] == PIN
    assert lock["url"] == "https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment.git"
    assert set(lock["class_set"]) == CLASSES
    assert lock["schema_hash"] == lock["class_schema_sha256"] == compute_schema_hash(source) == SCHEMA_SHA
    index = json.loads((CACHE / "index.json").read_text())
    assert {cls for cls, filename in index.items() if filename == FILE} == CLASSES
    assert index["__object_info_captures__"][json.dumps([SLUG, "git_commit", PIN], separators=(",", ":"))] == [FILE]
    provenance = json.loads((CACHE / "provenance.json").read_text())
    assert provenance["class_count"] == len(index) - 1
    row = provenance["packs"][FILE]
    assert row["schema_sha256"] == CACHE_SHA
    assert row["capture_sha256"] == RAW_SHA
    assert row["capture_receipt"] == "https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7340144285"
    assert row["locked_commit"] == PIN
    assert row["source_kind"] == "runtime_object_info"
    assert row["license"] == "MIT"
    assert row["comfyui_commit"] == "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
    assert row["classes"] == 4


def test_h3_experiments_cache_consumer_preserves_runtime_node_contract():
    source = json.loads(RAW.read_bytes())
    for cls in CLASSES:
        entry = consume.get_class_by_identity(cls, pack_slug=SLUG, git_commit=PIN)
        assert entry is not None
        assert entry["git_commit"] == PIN and entry["schema_hash"] == SCHEMA_SHA
        assert consume.get_class(cls) == entry
        assert entry["inputs"] == source[cls]["input"]
        assert entry["input_order"] == source[cls]["input_order"]
        assert [row["type"] for row in entry["outputs"]] == source[cls]["output"]
        assert [row["name"] for row in entry["outputs"]] == source[cls]["output_name"]
        assert [row["is_list"] for row in entry["outputs"]] == source[cls]["output_is_list"]
        assert consume.get_class_by_identity(cls, pack_slug=SLUG, git_commit="0" * 40) is None
    mask = consume.get_class("H3ExperimentsMaskProfile")
    assert mask["input_order"]["required"] == ["mask", "mode", "transition_width", "outer_fade", "curve", "blur"]
    assert mask["inputs"]["required"]["mode"][0] == ["original", "gaussian", "interior_gradient", "average_inside"]
    assert [row["type"] for row in mask["outputs"]] == ["MASK", "MASK"]
    blend = consume.get_class("H3ExperimentsOmniReferenceBlend")
    assert blend["input_order"]["required"] == ["conditioning_a", "conditioning_b", "context_mix", "reference_latent_mix"]
    assert blend["input_order"]["optional"] == ["reference_curve", "curve_start", "curve_end", "curve_cycles", "curve_phase"]
    head = consume.get_class("H3ExperimentsVirtualHeadStart")
    assert head["input_order"]["required"] == ["conditioning", "head_start_seconds"]
    offset = consume.get_class("H3ExperimentsGeneratedTimelineOffset")
    assert offset["input_order"]["required"] == ["model", "forward_seconds"]
    assert offset["inputs"]["required"]["forward_seconds"][1]["default"] == 5.0
    assert offset["inputs"]["required"]["forward_seconds"][1]["max"] == 15.0
    assert consume.get_class_by_identity("H3ExperimentsRegionalAttentionGuider", pack_slug=SLUG, git_commit=PIN) is None
    assert consume.get_class_by_identity("H3ExperimentsUnknownClass", pack_slug=SLUG, git_commit=PIN) is None

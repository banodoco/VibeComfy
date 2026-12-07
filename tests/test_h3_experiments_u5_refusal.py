"""CS-12: static source receipt is NOT an admitted runtime object-info capture."""
import hashlib
import json
import tomllib
from pathlib import Path

from vibecomfy.node_packs._defs import resolve_node_packs, unresolved_class_types
from vibecomfy.porting.object_info import consume

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/comfyui/h3-experiments-u5-refusal.json"
SOURCE_PIN = "086cf3483d3c833d42810f014fa09745f5d89645"
SOURCE_BLOB = "86a5e9597a0f9cbace0383c6cbe758361a5aaf39"
SLUG = "ComfyUI-MiniMaxH3-Experiment"
REPO = "https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment.git"
PIN = "14cc4824d965f7c900b427b4d2d0241c8e7df58c"
U4 = {
    "H3ExperimentsGeneratedTimelineOffset", "H3ExperimentsMaskProfile",
    "H3ExperimentsOmniReferenceBlend", "H3ExperimentsVirtualHeadStart",
}
U5 = {
    "H3ExperimentsMaskedConditioningGuider", "H3ExperimentsRegionalAttentionGuider",
    "H3ExperimentsRegionalInteractionGuider", "H3ExperimentsContinuationSampler",
}


def test_u5_exact_static_refusal_receipt_and_no_cache_admission():
    raw = FIXTURE.read_bytes()
    assert hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() == SOURCE_BLOB
    receipt = json.loads(raw)
    assert receipt["repository"] == REPO and receipt["commit"] == PIN
    assert receipt["license"] == "MIT" and receipt["object_info_capture"] is None
    assert receipt["prior_four_class_capture"]["retained"] is True
    assert set(receipt["classes"]) == U5
    for cls, row in receipt["classes"].items():
        assert row["status"] == "refused_before_claim"
        assert PIN in row["source_ref"] and row["reason"] and row["live_only"]
        assert consume.get_class_by_identity(cls, pack_slug=SLUG, git_commit=PIN) is None
        assert consume.get_class(cls) is None
    continuation = receipt["classes"]["H3ExperimentsContinuationSampler"]
    assert "sole-writer contract" in continuation["reason"]
    assert "defaults to true" in continuation["reason"]


def test_u4_optional_lock_resolution_unchanged_u5_unresolved_and_nkd_independent():
    lockfile = ROOT / "custom_nodes.lock"
    lock = tomllib.loads(lockfile.read_text())["nodepacks"][SLUG]
    assert lock["commit"] == lock["git_commit_sha"] == PIN and lock["url"] == REPO
    assert set(lock["class_set"]) == U4
    assert resolve_node_packs(set(), lockfile_path=lockfile) == []
    packs = resolve_node_packs(U4, lockfile_path=lockfile)
    assert [(p.name, p.repo, p.classes) for p in packs] == [(SLUG, REPO, frozenset(U4))]
    assert unresolved_class_types(U4, lockfile_path=lockfile) == []
    assert resolve_node_packs(U5, lockfile_path=lockfile) == []
    assert unresolved_class_types(U5, lockfile_path=lockfile) == sorted(U5)
    nkd = resolve_node_packs({"NKDEventCurveAudio", "NKDMiniMaxGuides"}, lockfile_path=lockfile)
    assert [p.name for p in nkd] == ["ComfyUI-NKD-Basic-Tools"]
    assert not any(p.classes & (U4 | U5) for p in nkd)

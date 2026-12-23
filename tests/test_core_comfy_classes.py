"""Plan 146 ``DP-3`` — consent-safe generated ``CORE_COMFY_CLASSES`` provenance.

These tests are the executable contract for the generated
``vibecomfy/node_packs/_core_classes.py`` and the committed class-level upstream
manifest ``comfy_core_upstream_classes.json``:

* the split is exactly the pinned 668 core / 291 spend-bearing API classes;
* every admitted core class resolves at class granularity in the manifest;
* regeneration is deterministic (the committed module is reproducible);
* a non-core ``python_module`` (``custom_nodes.*``, empty, ``.``) fails closed;
* a class smuggled into the snapshot under a core module fails closed;
* VibeComfy refuses spend-bearing API classes before any dispatch.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from vibecomfy.commands import schemas as schemas_cmd
from vibecomfy.node_packs import _core_classes, _install

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = REPO_ROOT / schemas_cmd.CORE_CLASSES_SNAPSHOT_RELPATH
MANIFEST_PATH = REPO_ROOT / schemas_cmd.CORE_CLASSES_MANIFEST_RELPATH
MODULE_PATH = REPO_ROOT / schemas_cmd.CORE_CLASSES_MODULE_RELPATH

EXPECTED_CORE = 668
EXPECTED_SPEND_BEARING = 291


def _snapshot() -> dict:
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def _manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_pinned_snapshot_integrity() -> None:
    assert _sha256(SNAPSHOT_PATH) == _core_classes.CORE_SNAPSHOT_SHA256
    assert _sha256(MANIFEST_PATH) == _core_classes.UPSTREAM_MANIFEST_SHA256
    assert _manifest()["recorded_snapshot_sha256"] == _sha256(SNAPSHOT_PATH)
    assert _manifest()["comfyui_commit"] == schemas_cmd.PINNED_COMFYUI_COMMIT
    assert _core_classes.COMFYUI_COMMIT == schemas_cmd.PINNED_COMFYUI_COMMIT


def test_exact_core_and_spend_bearing_split() -> None:
    snapshot = _snapshot()
    assert len(_core_classes.CORE_COMFY_CLASSES) == EXPECTED_CORE
    assert len(_core_classes.SPEND_BEARING_API_CLASSES) == EXPECTED_SPEND_BEARING
    assert not (_core_classes.CORE_COMFY_CLASSES & _core_classes.SPEND_BEARING_API_CLASSES)
    assert _core_classes.CORE_COMFY_CLASSES | _core_classes.SPEND_BEARING_API_CLASSES == set(snapshot)
    assert _core_classes.CORE_COMFY_CLASSES == _install.CORE_COMFY_CLASSES
    assert _core_classes.SPEND_BEARING_API_CLASSES == _install.SPEND_BEARING_API_CLASSES


def test_every_core_class_resolves_in_upstream_manifest() -> None:
    snapshot = _snapshot()
    manifest_classes = _manifest()["classes"]
    for name in _core_classes.CORE_COMFY_CLASSES:
        origin = manifest_classes.get(name)
        assert origin is not None, f"{name} missing from upstream manifest"
        assert origin["python_module"] == snapshot[name]["python_module"]
        assert origin["source_path"].endswith(".py")
        assert origin["blob_sha"]


def test_spend_bearing_classes_are_comfy_api_nodes() -> None:
    snapshot = _snapshot()
    for name in _core_classes.SPEND_BEARING_API_CLASSES:
        assert snapshot[name]["python_module"].startswith("comfy_api_nodes.")


def test_generated_module_is_reproducible() -> None:
    source, core, spend_bearing = schemas_cmd.generate_core_classes_module(REPO_ROOT)
    assert source == MODULE_PATH.read_text(encoding="utf-8")
    assert len(core) == EXPECTED_CORE
    assert len(spend_bearing) == EXPECTED_SPEND_BEARING


def test_capture_script_is_reproducible_when_checkout_available() -> None:
    """Optional: prove the committed manifest from a local ComfyUI checkout."""
    import importlib.util
    import os

    checkout = os.environ.get("VIBECOMFY_COMFYUI_CHECKOUT")
    if not checkout:
        pytest.skip("set VIBECOMFY_COMFYUI_CHECKOUT to a ComfyUI checkout to prove the manifest")
    script = REPO_ROOT / schemas_cmd.CORE_CLASSES_CAPTURE_SCRIPT
    spec = importlib.util.spec_from_file_location("capture_core_upstream_classes", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rebuilt = module.build_manifest(Path(checkout), schemas_cmd.PINNED_COMFYUI_COMMIT, _sha256(SNAPSHOT_PATH))
    assert rebuilt == _manifest()


def test_non_core_module_fails_closed() -> None:
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    snapshot["TotallyCustomNode"] = {"python_module": "custom_nodes.some_pack"}
    with pytest.raises(schemas_cmd.CoreClassProvenanceError):
        schemas_cmd.classify_core_classes(
            snapshot, _manifest(), snapshot_sha256=_sha256(SNAPSHOT_PATH)
        )


def test_snapshot_laundering_fails_closed() -> None:
    """A class not registered upstream, smuggled under a core module, is refused."""
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    snapshot["SmuggledPartnerNode"] = {"python_module": "comfy_extras.nodes_sneaky"}
    with pytest.raises(schemas_cmd.CoreClassProvenanceError):
        schemas_cmd.classify_core_classes(
            snapshot, _manifest(), snapshot_sha256=_sha256(SNAPSHOT_PATH)
        )


def test_manifest_pin_mismatch_fails_closed() -> None:
    manifest = _manifest()
    manifest["recorded_snapshot_sha256"] = "0" * 64
    with pytest.raises(schemas_cmd.CoreClassProvenanceError):
        schemas_cmd.classify_core_classes(
            _snapshot(), manifest, snapshot_sha256=_sha256(SNAPSHOT_PATH)
        )


class _FakeNode:
    def __init__(self, class_type: str) -> None:
        self.class_type = class_type


class _FakeWorkflow:
    def __init__(self, classes: list[str]) -> None:
        self.nodes = {str(index): _FakeNode(cls) for index, cls in enumerate(classes)}


def test_vibecomfy_refuses_spend_bearing_api_classes() -> None:
    primary = next(iter(_install.SPEND_BEARING_API_CLASSES))
    workflow = _FakeWorkflow(["KSampler", primary])
    assert _install.spend_bearing_api_classes_for_workflow(workflow) == {primary}
    with pytest.raises(_install.SpendBearingApiClassError) as excinfo:
        _install.refuse_unapproved_spend_bearing_api_classes(workflow)
    assert excinfo.value.class_types == frozenset({primary})
    # An explicit approval lets the same workflow through.
    _install.refuse_unapproved_spend_bearing_api_classes(workflow, approved=[primary])


def test_vibecomfy_allows_pure_core_workflow() -> None:
    _install.refuse_unapproved_spend_bearing_api_classes(_FakeWorkflow(["KSampler", "VAEDecode"]))

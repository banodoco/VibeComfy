"""Reproduce the six SAM-Audio schemas from the recorded live object_info.

The capture is the ComfyUI 0.36.0 server dump for the h3_av Retake
separation workflow, sliced to the ComfyUI-SAM-Audio classes. This is
schema provenance only: it pins the pack so bundle approval can resolve
exact lock identities offline, without an installed checkout.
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
RAW = ROOT / "tests/fixtures/comfyui/sam-audio-object-info.json"
SLUG = "ComfyUI-SAM-Audio"
PIN = "3cfbd03da3019c7252ba13efd5694b1b2ff487e5"
FILE = "ComfyUI-SAM-Audio@live-3cfbd03.json"
RAW_SHA = "2b48eca2deca7531c3b9a4185b592f195a7d4baba29d347ce1c9911cc975a810"
CACHE_SHA = "28490e6f5f83a5bbd416622842b58b2ae8bd4ecd69c1dd96e5aa4809b6ad49a2"
SCHEMA_SHA = "c7827c24999693b6a9ebd73ddf30d9ce5621858813872c707ef83e27b166b6ea"
CLASSES = {
    "SAMAudioPipelineLoader", "SAMAudioSpanPrompt", "SAMAudioSpanSeparator",
    "SAMAudioTextSeparator", "SAMAudioVideoSeparator", "SAMAudioVisualSeparator",
}
PIP_NO_DEPS = [
    "dacvae @ git+https://github.com/facebookresearch/dacvae.git@414c20785fc3a28373073ea8ef7a1316eeeaca6e",
    "perception-models @ git+https://github.com/facebookresearch/perception_models.git@e72b6810b1133e1c879f2cc965d276eb73803f1f",
    "sam-audio @ git+https://github.com/facebookresearch/sam-audio.git@bb4c6999d2677c7402360e426afc01ddfad6dce0",
]


def test_sam_capture_reproduces_shipped_cache(tmp_path):
    assert hashlib.sha256(RAW.read_bytes()).hexdigest() == RAW_SHA
    source = json.loads(RAW.read_bytes())
    assert set(source) == CLASSES
    assert build_cache(RAW, version="live-3cfbd03", cache_dir=tmp_path, identity=CacheIdentity(
        pack_slug=SLUG, pack_version="live-3cfbd03", git_commit=PIN,
        source_kind="live_object_info",
    )) == (6, 1)
    shipped = (CACHE / FILE).read_bytes()
    assert hashlib.sha256(shipped).hexdigest() == CACHE_SHA
    assert (tmp_path / FILE).read_bytes() == shipped
    lock = tomllib.loads((ROOT / "custom_nodes.lock").read_text())["nodepacks"][SLUG]
    assert lock["commit"] == lock["git_commit_sha"] == PIN
    assert lock["url"] == "https://github.com/ethanfel/ComfyUI-SAM-Audio.git"
    assert set(lock["class_set"]) == CLASSES
    assert lock["schema_hash"] == lock["class_schema_sha256"] == compute_schema_hash(source) == SCHEMA_SHA
    assert lock["requirements_txt"] == "requirements.txt"
    assert lock["pip_no_deps"] == PIP_NO_DEPS
    assert lock["pip_packages"] == [
        "einops", "ftfy", "huggingface-hub", "regex", "safetensors",
        "timm", "torchdiffeq", "tqdm", "transformers>=4.54.0",
    ]
    index = json.loads((CACHE / "index.json").read_text())
    assert {cls for cls, filename in index.items() if filename == FILE} == CLASSES
    assert index["__object_info_captures__"][json.dumps([SLUG, "git_commit", PIN], separators=(",", ":"))] == [FILE]
    provenance = json.loads((CACHE / "provenance.json").read_text())
    assert provenance["class_count"] == len(index) - 1
    row = provenance["packs"][FILE]
    assert row["schema_sha256"] == CACHE_SHA
    assert row["capture_sha256"] == RAW_SHA
    assert row["locked_commit"] == PIN
    assert row["source_kind"] == "live_object_info"
    assert row["license"] == "MIT"
    assert row["comfyui_commit"] == "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
    assert row["classes"] == 6


def test_sam_cache_consumer_preserves_runtime_node_contract():
    source = json.loads(RAW.read_bytes())
    for cls in CLASSES:
        entry = consume.get_class_by_identity(cls, pack_slug=SLUG, git_commit=PIN)
        assert entry is not None
        assert entry["pack_slug"] == SLUG
        assert entry["git_commit"] == PIN and entry["schema_hash"] == SCHEMA_SHA
        assert consume.get_class(cls) == entry
        assert entry["inputs"] == source[cls]["input"]
        assert entry["input_order"] == source[cls]["input_order"]
        assert [row["type"] for row in entry["outputs"]] == source[cls]["output"]
        assert [row["name"] for row in entry["outputs"]] == source[cls]["output_name"]
        assert [row["is_list"] for row in entry["outputs"]] == source[cls]["output_is_list"]
        assert consume.get_class_by_identity(cls, pack_slug=SLUG, git_commit="0" * 40) is None
    loader = consume.get_class("SAMAudioPipelineLoader")
    assert loader["input_order"]["required"] == ["model_name", "attention_backend"]
    assert loader["input_order"]["optional"] == ["precision", "initial_device"]
    separator = consume.get_class("SAMAudioTextSeparator")
    assert [row["name"] for row in separator["outputs"]] == ["target", "residual"]
    assert consume.get_class_by_identity("SAMAudioUnknown", pack_slug=SLUG, git_commit=PIN) is None


def test_sam_workflow_approval_resolves_shipped_lock_identity():
    """Bundle approval reaches exact identity resolution from shipped files."""
    from vibecomfy.porting.object_info import resolve_class_entry
    from vibecomfy.workflow import VibeNode, VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import _approval_preconditions

    for cls in ("SAMAudioPipelineLoader", "SAMAudioTextSeparator"):
        result = resolve_class_entry(
            cls,
            identity={"pack_slug": SLUG, "git_commit": PIN},
            allow_class_fallback=False,
        )
        assert result.source == "identity"
        assert result.entry is not None

    workflow = VibeWorkflow("sam-separation", WorkflowSource("sam-separation"))
    workflow.nodes["1"] = VibeNode("1", "SAMAudioPipelineLoader")
    workflow.nodes["3"] = VibeNode("3", "SAMAudioTextSeparator")
    provider = type("Provider", (), {"get_schema": lambda _self, _class: object()})()
    assert _approval_preconditions(workflow, provider) == []

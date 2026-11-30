"""Reproduce the two real CPU schemas from the recorded exact capture."""
import hashlib
import json
import tomllib
from pathlib import Path

from vibecomfy.node_packs import compute_schema_hash
from vibecomfy.porting.object_info import consume
from vibecomfy.porting.object_info.serialize import CacheIdentity, build_cache

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "vibecomfy/porting/cache/object_info"
RAW = ROOT / "tests/fixtures/comfyui/nkd-object-info.json"
SLUG = "ComfyUI-NKD-Basic-Tools"
PIN = "c157722a2b484d80dee6b6d3f166c90d9ec197b8"
FILE = "ComfyUI-NKD-Basic-Tools@cpu-runtime.json"
RAW_SHA = "27d7fef46a5beed5bf2120d83121c2438f8e7042a0deceb897fd90ed74bbf277"
CLASSES = {"NKDEventCurveAudio", "NKDMiniMaxGuides"}


def test_nkd_capture_reproduces_shipped_cache(tmp_path):
    assert hashlib.sha256(RAW.read_bytes()).hexdigest() == RAW_SHA
    source = json.loads(RAW.read_bytes())
    assert set(source) == CLASSES
    assert build_cache(RAW, version="cpu-runtime", cache_dir=tmp_path, identity=CacheIdentity(
        pack_slug=SLUG, pack_version="cpu-runtime", git_commit=PIN,
        source_kind="runtime_object_info",
    )) == (2, 1)
    shipped = (CACHE / FILE).read_bytes()
    assert (tmp_path / FILE).read_bytes() == shipped
    lock = tomllib.loads((ROOT / "custom_nodes.lock").read_text())["nodepacks"][SLUG]
    assert lock["commit"] == lock["git_commit_sha"] == PIN
    assert lock["url"] == "https://github.com/Nekodificador/ComfyUI-NKD-Basic-Tools.git"
    assert set(lock["class_set"]) == CLASSES
    assert lock["schema_hash"] == lock["class_schema_sha256"] == compute_schema_hash(source)
    provenance = json.loads((CACHE / "provenance.json").read_text())["packs"][FILE]
    assert provenance["schema_sha256"] == hashlib.sha256(shipped).hexdigest()
    assert provenance["capture_sha256"] == RAW_SHA
    assert provenance["locked_commit"] == PIN
    assert provenance["source_kind"] == "runtime_object_info"
    assert provenance["license"] == "GPL-3.0"
    assert provenance["comfyui_commit"] == "6bfaacc67c2103481e5f0c84d75257cd0581d86a"


def test_nkd_cache_consumer_preserves_runtime_node_contract():
    for cls in CLASSES:
        entry = consume.get_class_by_identity(cls, pack_slug=SLUG, git_commit=PIN)
        assert entry is not None
        assert entry["git_commit"] == PIN
        assert consume.get_class(cls) == entry
    curve = consume.get_class("NKDEventCurveAudio")
    assert curve["input_order"]["required"] == ["guide", "shape", "cycles", "phase", "length", "fps", "strength"]
    assert curve["inputs"]["required"]["guide"][1]["options"] == ["P Guide", "F Guide", "M Guide", "B Guide", "U Guide", "W Guide"]
    assert [row["type"] for row in curve["outputs"]] == ["AUDIO", "IMAGE"]
    guides = consume.get_class("NKDMiniMaxGuides")
    assert guides["input_order"]["required"] == ["positive", "vae", "audio_vae", "latent", "snap_positions", "guides"]
    spec = guides["inputs"]["required"]["guides"]
    assert spec[0] == "COMFY_AUTOGROW_V3"
    assert spec[1]["template"]["names"] == [f"guide_{i}" for i in range(1, 13)]
    assert [row["type"] for row in guides["outputs"]] == ["CONDITIONING", "LATENT", "VAE", "VAE"]

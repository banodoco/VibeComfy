"""P90 WS-2a: supplied-data plan identity, not resolution or authorization."""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from vibecomfy.node_approvals import approval_record, validate_approval_record
from vibecomfy.node_recipes import RECIPE_FIELDS, recipe_sha256
from vibecomfy.requirements import PLAN_VERSION, Plan, plan


TARGET = {
    "placement_class": "local", "host_id": "host-1", "environment_id": "env-1",
    "root": "/srv/ComfyUI", "interpreter": "/srv/venv/bin/python",
    "models_root": "/srv/model-store",
}
PACK = {
    "kind": "node_pack", "repo": "https://example.test/pack.git", "commit": "a" * 40,
    "destination": "custom_nodes/pack", "requirements_txt": "deps/requirements.txt",
    "pip_no_deps": ["z-last==2", "a-first==1", "z-last==2"],
}
MODEL = {
    "kind": "model", "name": "nested/model.safetensors", "subdir": "checkpoints",
    "url": "https://example.test/model.safetensors", "sha256": "1" * 64,
    "size_bytes": 5, "hf_revision": "b" * 40,
}


@pytest.fixture
def supplied():
    return copy.deepcopy({
        "workflow": {"revision": "entry-revision-1", "inputs": {"seed": 7},
                     "graph": {"1": {"class_type": "Loader", "inputs": {"values": [1, 2]}}}},
        "target": TARGET,
        "requirements": [PACK, MODEL, {**MODEL, "name": "auxiliary.bin", "subdir": "aux",
                                     "url": "https://example.test/auxiliary.bin",
                                     "target_path": "custom_nodes/pack/weights/auxiliary.bin"}],
        "gaps": [],
    })


def test_canonical_roundtrip_and_hand_checked_payload():
    result = plan(workflow={"nodes": {}}, target=None, requirements=[{
        "kind": "model", "name": "m.bin", "subdir": "checkpoints",
        "url": "https://example.test/m", "sha256": "1" * 64, "size_bytes": 3,
    }])
    body = ('{"applicability":"not_applicable","bytes":3,"gaps":[{"code":"target_absent"}],'
            '"requirements":[{"hf_revision":null,"kind":"model","name":"m.bin",'
            '"sha256":"' + "1" * 64 + '","size_bytes":3,"subdir":"checkpoints",'
            '"url":"https://example.test/m"}],"target":null,"version":1,"workflow":{"nodes":{}}}')
    expected_digest = hashlib.sha256(b"vibecomfy.requirements.plan.v1\0" + body.encode("utf-8")).hexdigest()
    expected = json.loads(body)
    expected["digest"] = expected_digest
    assert PLAN_VERSION == 1
    assert result.to_dict() == expected
    assert result.digest == expected_digest
    assert result.to_json() == json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert result.canonical_bytes() == result.to_json().encode("utf-8")
    assert Plan.from_dict(expected) == result
    assert Plan.from_json(result.to_json()) == result


def _reverse_objects(value):
    if isinstance(value, dict):
        return {key: _reverse_objects(item) for key, item in reversed(list(value.items()))}
    if isinstance(value, list):
        return [_reverse_objects(item) for item in value]
    return value


def test_unordered_requirements_objects_and_gaps_are_stable(supplied):
    supplied["gaps"] = [{"code": "unknown_size", "subject": "external-a"},
                        {"code": "unknown_dependency", "subject": "external-b"}]
    original = plan(**supplied)
    reordered = _reverse_objects(supplied)
    reordered["requirements"].reverse()
    reordered["gaps"].reverse()
    assert plan(**reordered) == original
    serialized = original.to_dict()
    serialized["requirements"].reverse()
    serialized["gaps"].reverse()
    assert Plan.from_dict(serialized) == original


@pytest.mark.parametrize("path,value", [
    (("workflow", "revision"), "entry-revision-2"),
    (("workflow", "inputs", "seed"), 8),
    (("workflow", "graph", "1", "class_type"), "OtherLoader"),
    (("workflow", "graph", "1", "inputs", "values"), [2, 1]),
    (("target", "placement_class"), "attached"),
    (("target", "host_id"), "host-2"),
    (("target", "environment_id"), "env-2"),
    (("target", "root"), "/other/ComfyUI"),
    (("target", "interpreter"), "/other/venv/bin/python"),
    (("target", "models_root"), "/other/models"),
    (("requirements", 0, "repo"), "https://other.test/pack.git"),
    (("requirements", 0, "commit"), "c" * 40),
    (("requirements", 0, "destination"), "custom_nodes/other-pack"),
    (("requirements", 0, "requirements_txt"), "other/requirements.txt"),
    (("requirements", 0, "pip_no_deps"), ["z-last==3", "a-first==1", "z-last==2"]),
    (("requirements", 1, "name"), "other/model.safetensors"),
    (("requirements", 1, "subdir"), "other-checkpoints"),
    (("requirements", 1, "url"), "https://other.test/model.safetensors"),
    (("requirements", 1, "sha256"), "2" * 64),
    (("requirements", 1, "size_bytes"), 6),
    (("requirements", 1, "hf_revision"), "c" * 40),
    (("requirements", 2, "target_path"), "custom_nodes/pack/other/auxiliary.bin"),
    (("gaps",), [{"code": "unknown_dependency", "detail": "caller supplied evidence"}]),
])
def test_each_bound_field_changes_digest(supplied, path, value):
    before = plan(**supplied).digest
    parent = supplied
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    assert plan(**supplied).digest != before


def test_recipe_order_and_multiplicity_remain_meaningful(supplied):
    original = plan(**supplied)
    supplied["requirements"][0]["pip_no_deps"] = ["a-first==1", "z-last==2", "z-last==2"]
    assert plan(**supplied).digest != original.digest
    supplied["requirements"][0]["pip_no_deps"] = ["z-last==2", "a-first==1"]
    assert plan(**supplied).digest != original.digest
    row = next(row for row in original.requirements if row["kind"] == "node_pack")
    assert row["pip_no_deps"] == PACK["pip_no_deps"]


def test_existing_recipe_defaults_and_consent_identity_are_preserved():
    bare = {key: value for key, value in PACK.items() if key not in RECIPE_FIELDS}
    implicit = plan(workflow={}, target=TARGET, requirements=[bare])
    explicit = plan(workflow={}, target=TARGET, requirements=[{
        **bare, "requirements_txt": None, "pip_no_deps": (),
    }])
    assert implicit == explicit
    result = plan(workflow={}, target=TARGET, requirements=[PACK])
    node = {key: value for key, value in PACK.items() if key not in {"kind", "destination"}}
    approved = approval_record(node, placement_class="local")
    original = copy.deepcopy(approved)
    recipe = {key: result.requirements[0][key] for key in RECIPE_FIELDS}
    assert recipe_sha256(recipe) == approved["recipe_sha256"]
    assert validate_approval_record(approved) == original
    assert result.digest != approved["approval_sha256"]
    assert "approval" not in result.to_json()
    assert "consent" not in result.to_json()


@pytest.mark.parametrize("change", [
    {}, {"commit": "b" * 40}, {"repo": "https://other.test/pack.git"},
    {"destination": "custom_nodes/elsewhere"}, {"requirements_txt": None},
    {"pip_no_deps": ["other==1"]},
])
def test_duplicate_pack_pins_recipes_or_destinations_are_rejected(change):
    rows = [PACK, {**PACK, **change}]
    for ordered in (rows, list(reversed(rows))):
        with pytest.raises(ValueError, match="duplicate|conflict"):
            plan(workflow={}, target=TARGET, requirements=ordered)


@pytest.mark.parametrize("change", [
    {}, {"sha256": "2" * 64}, {"url": "https://other.test/model"},
    {"size_bytes": 10}, {"hf_revision": "c" * 40},
    {"target_path": "custom_nodes/pack/model.safetensors"},
    {"name": "model.safetensors", "subdir": "checkpoints/nested"},
])
def test_duplicate_model_pins_or_destinations_are_rejected(change):
    rows = [MODEL, {**MODEL, **change}]
    for ordered in (rows, list(reversed(rows))):
        with pytest.raises(ValueError, match="duplicate|conflict"):
            plan(workflow={}, target=TARGET, requirements=ordered)


@pytest.mark.parametrize("change", [{"sha256": "2" * 64}, {"size_bytes": 8}, {"hf_revision": "c" * 40}])
def test_same_model_source_cannot_claim_incompatible_pins_at_other_destinations(change):
    with pytest.raises(ValueError, match="conflict"):
        plan(workflow={}, target=TARGET, requirements=[MODEL, {**MODEL, "name": "other.bin", **change}])


def test_same_pinned_model_may_be_declared_for_distinct_destinations():
    result = plan(workflow={}, target=TARGET, requirements=[MODEL, {**MODEL, "name": "other.bin"}])
    assert len(result.requirements) == 2
    assert result.bytes == 10


@pytest.mark.parametrize("target", [None, TARGET])
def test_model_file_cannot_be_another_destination_directory(target):
    with pytest.raises(ValueError, match="conflict"):
        plan(workflow={}, target=target, requirements=[MODEL, {**MODEL, "name": "nested/model.safetensors/child"}])


def test_separate_destination_roots_remain_bound_and_cross_root_collisions_refuse():
    ordinary = {**MODEL, "subdir": "pack", "name": "weights.bin"}
    embedded = {**MODEL, "subdir": "aux", "name": "weights.bin",
                "target_path": "custom_nodes/pack/weights.bin"}
    assert len(plan(workflow={}, target=TARGET, requirements=[ordinary, embedded]).requirements) == 2
    with pytest.raises(ValueError, match="conflict"):
        plan(workflow={}, target={**TARGET, "models_root": "/srv/ComfyUI/custom_nodes"},
             requirements=[ordinary, embedded])


def test_absent_target_is_explicitly_non_applicable_and_never_defaults(supplied, monkeypatch):
    monkeypatch.setenv("COMFYUI_PATH", "/not/the/selected/target")
    supplied["target"] = None
    preview = plan(**supplied)
    assert preview.target is None
    assert preview.applicability == "not_applicable"
    assert {"code": "target_absent"} in preview.gaps
    assert Plan.from_json(preview.to_json()) == preview
    supplied["target"] = TARGET
    bound = plan(**supplied)
    assert bound.applicability == "target_bound"
    assert bound.digest != preview.digest
    assert {"code": "target_absent"} not in bound.gaps
    assert not hasattr(bound, "ready")
    assert not hasattr(bound, "apply")


def test_missing_model_values_stay_unknown_and_bytes_are_conservative():
    missing = {"kind": "model", "name": "m.bin", "subdir": "unknown-models"}
    implicit = plan(workflow={}, target=None, requirements=[missing])
    explicit = plan(workflow={}, target=None, requirements=[{
        **missing, "url": None, "sha256": None, "size_bytes": None, "hf_revision": None,
    }])
    assert implicit == explicit
    assert implicit.requirements[0]["sha256"] is None
    assert implicit.requirements[0]["size_bytes"] is None
    assert implicit.bytes is None
    assert plan(workflow={}, target=None, requirements=[]).bytes == 0
    assert plan(workflow={}, target=TARGET, requirements=[MODEL]).bytes == 5
    assert plan(workflow={}, target=TARGET, requirements=[PACK, MODEL]).bytes is None
    assert plan(workflow={}, target=TARGET, requirements=[MODEL],
                gaps=[{"code": "unknown_dependency"}]).bytes is None


def test_snapshots_do_not_alias_caller_or_exported_mutable_values(supplied):
    result = plan(**supplied)
    original = result.to_json()
    supplied["workflow"]["inputs"]["seed"] = 999
    supplied["requirements"][0]["pip_no_deps"].append("unexpected")
    supplied["target"]["root"] = "/changed"
    exported = result.to_dict()
    exported["workflow"]["inputs"]["seed"] = 1000
    exported["requirements"].clear()
    result.requirements.clear()
    result.workflow.clear()
    result.target.clear()
    result.gaps.append({"code": "changed"})
    assert result.to_json() == original
    assert Plan.from_json(original) == result
    with pytest.raises(AttributeError):
        result.digest = "0" * 64


@pytest.mark.parametrize("field,value", [
    ("version", 2), ("version", True), ("digest", "0" * 64),
    ("bytes", 0), ("bytes", False), ("applicability", "ready"),
    ("target", None), ("requirements", []),
])
def test_deserialization_rejects_stale_or_forged_derived_fields(supplied, field, value):
    payload = plan(**supplied).to_dict()
    payload[field] = value
    with pytest.raises(ValueError):
        Plan.from_dict(payload)


@pytest.mark.parametrize("field,value", [
    ("commit", "main"), ("commit", "a" * 39), ("commit", "A" * 40),
    ("repo", ""), ("repo", "https://user:secret@example.test/pack"),
    ("destination", "../pack"), ("destination", "custom_nodes/pack/subdir"),
    ("requirements_txt", "../requirements.txt"), ("pip_no_deps", ["--upgrade"]),
    ("consent", "code"), ("install_py", True),
])
def test_invalid_or_unrecognized_pack_data_is_not_silently_discarded(field, value):
    with pytest.raises(ValueError):
        plan(workflow={}, target=TARGET, requirements=[{**PACK, field: value}])


@pytest.mark.parametrize("field,value", [
    ("name", "../model"), ("name", r"C:\models\model"), ("name", r"nested\model"),
    ("subdir", None), ("subdir", "/models"), ("sha256", "bad"),
    ("size_bytes", True), ("size_bytes", -1), ("size_bytes", 1.5),
    ("hf_revision", "main"), ("target_path", None), ("target_path", "models/model"),
    ("filename", "model"), ("directory", "checkpoints"), ("url", ""),
])
def test_invalid_or_unrecognized_model_data_is_not_silently_discarded(field, value):
    with pytest.raises(ValueError):
        plan(workflow={}, target=TARGET, requirements=[{**MODEL, field: value}])


@pytest.mark.parametrize("field,value", [
    ("host_id", ""), ("root", "relative/root"), ("root", "/a/../b"),
    ("interpreter", None), ("models_root", "~/models"),
    ("environment_id", ""), ("placement_class", "default"), ("free_bytes", 42),
])
def test_partial_or_volatile_target_descriptors_are_rejected(field, value):
    with pytest.raises(ValueError):
        plan(workflow={}, target={**TARGET, field: value}, requirements=[])
    with pytest.raises(ValueError):
        plan(workflow={}, target={key: item for key, item in TARGET.items() if key != "root"}, requirements=[])


@pytest.mark.parametrize("value", [{1: "coerced key"}, {"x": {1, 2}}, {"x": float("nan")},
                                   {"x": float("inf")}, {"x": b"bytes"}, {"x": object()}])
def test_non_json_workflow_values_are_rejected(value):
    with pytest.raises(ValueError):
        plan(workflow=value, target=None, requirements=[])


def test_json_duplicate_keys_unknown_fields_and_nonfinite_constants_are_rejected(supplied):
    payload = plan(**supplied).to_dict()
    with pytest.raises(ValueError, match="duplicate"):
        Plan.from_json('{"version":1,' + json.dumps(payload)[1:])
    with pytest.raises(ValueError):
        Plan.from_json(json.dumps(payload).replace('"seed": 7', '"seed": NaN'))
    with pytest.raises(ValueError):
        Plan.from_dict({**payload, "approved": True})
    with pytest.raises(ValueError):
        plan(workflow={}, target=TARGET, requirements=[], gaps=[{"code": "target_absent"}])


def test_plan_and_roundtrip_perform_no_external_io_or_environment_mutation(supplied, monkeypatch):
    import builtins
    import io
    import os
    from pathlib import Path
    import socket
    import subprocess

    import httpx
    import vibecomfy.fetch as fetch
    import vibecomfy.node_approvals as approvals

    def forbidden(*args, **kwargs):
        raise AssertionError("requirements schema attempted external I/O or mutation")

    with monkeypatch.context() as patch:
        for owner, names in (
            (builtins, ("open",)), (io, ("open",)),
            (Path, ("resolve", "open", "mkdir", "stat")),
            (os, ("getenv", "putenv", "unsetenv")),
            (subprocess, ("run", "Popen")), (socket, ("create_connection",)),
            (httpx.Client, ("send",)),
            (fetch, ("resolve_asset_roots", "local_path")),
            (approvals, ("reviewed_lock_entry", "require_approved_nodes")),
        ):
            for name in names:
                patch.setattr(owner, name, forbidden)
        result = plan(**supplied)
        assert Plan.from_dict(result.to_dict()) == result
        assert Plan.from_json(result.to_json()) == result


@pytest.mark.parametrize("suffix", [
    "?token=EXAMPLE_SECRET", "?download=true&API_KEY=EXAMPLE_SECRET",
    "?%61ccess%5Ftoken=EXAMPLE_SECRET", "?x=1;password=EXAMPLE_SECRET",
    "?X-Amz-Credential=EXAMPLE_SECRET", "?X-Amz-Signature=EXAMPLE_SECRET",
    "?X-Goog-Signature=EXAMPLE_SECRET", "?sv=2026-01-01&sig=EXAMPLE_SECRET",
    "#token=EXAMPLE_SECRET", "#access_token=EXAMPLE_SECRET&token_type=bearer",
    "#route?client_secret=EXAMPLE_SECRET", "#api%2Dkey=EXAMPLE_SECRET",
    "#access_token%3DEXAMPLE_SECRET",
    "?redirect=https%3A%2F%2Fexample.test%2Fasset%3Ftoken%3DEXAMPLE_SECRET",
    "?redirect=https%3A%2F%2Fuser%3AEXAMPLE_SECRET%40example.test%2Fasset",
])
@pytest.mark.parametrize("template,field", [(PACK, "repo"), (MODEL, "url")], ids=["pack", "model"])
def test_credential_source_queries_and_fragments_are_refused_without_echo(template, field, suffix):
    source = "https://example.test/asset" + suffix
    declaration = {**template, field: source}
    before = copy.deepcopy(declaration)
    with pytest.raises(ValueError, match="credential") as caught:
        plan(workflow={}, target=TARGET, requirements=[declaration])
    assert declaration == before
    assert "EXAMPLE_SECRET" not in str(caught.value)
    assert source not in str(caught.value)


@pytest.mark.parametrize("source", [
    "https://example.test/asset",
    "https://example.test/asset?download=true&x=1",
    "https://example.test/asset?x=1&x=2&name=a%2Fb",
    "https://example.test/asset?tokenizer=public&token_count=12",
    "https://example.test/asset#weights",
    "https://example.test/asset#sha256=" + "1" * 64,
    "https://example.test/asset?download=true#subdirectory=models",
])
@pytest.mark.parametrize("template,field", [(PACK, "repo"), (MODEL, "url")], ids=["pack", "model"])
def test_nonsecret_source_query_and_fragment_identity_is_unchanged(template, field, source):
    result = plan(workflow={}, target=TARGET, requirements=[{**template, field: source}])
    assert result.requirements[0][field] == source
    assert Plan.from_json(result.to_json()) == result
    assert plan(workflow={}, target=TARGET,
                requirements=[{**template, field: source + "-changed"}]).digest != result.digest


@pytest.mark.parametrize("payload", [
    {"url": "https://example.test/asset?token=EXAMPLE_SECRET"},
    {"nested": [{"message": "Fetch https://example.test/asset#access_token=EXAMPLE_SECRET after approval"}]},
    {"https://example.test/asset?api_key=EXAMPLE_SECRET": "source used as a key"},
    {"inputs": {"OPENAI_API_KEY": "EXAMPLE_SECRET"}},
    {"headers": {"Authorization": "Bearer EXAMPLE_SECRET"}},
    {"credentials": {"provider": "EXAMPLE_SECRET"}},
    {"detail": "Request failed with Authorization: Bearer EXAMPLE_SECRET"},
])
@pytest.mark.parametrize("field", ["workflow", "gaps"])
def test_recognizable_credentials_in_workflow_or_gaps_are_refused(field, payload):
    supplied = {"workflow": {}, "target": TARGET, "requirements": [], "gaps": []}
    supplied[field] = payload if field == "workflow" else [{"code": "source_unknown", **payload}]
    before = copy.deepcopy(supplied)
    with pytest.raises(ValueError, match="credential") as caught:
        plan(**supplied)
    assert supplied == before
    assert "EXAMPLE_SECRET" not in str(caught.value)


def test_recipe_direct_reference_cannot_hide_credential_url():
    row = {**PACK, "pip_no_deps": ["package @ https://example.test/package.whl?token=EXAMPLE_SECRET"]}
    with pytest.raises(ValueError, match="credential") as caught:
        plan(workflow={}, target=TARGET, requirements=[row])
    assert "EXAMPLE_SECRET" not in str(caught.value)


def test_nonsecret_metadata_and_credential_references_are_preserved():
    workflow = {"inputs": {"tokenizer": "public/tokenizer", "max_tokens": 12,
                           "token_count": 4, "signature": "model(inputs)",
                           "credential_ref": "provider/account-1", "credential_scope": "model-read"},
                "note": "See https://example.test/model?download=true&x=1#weights"}
    gaps = [{"code": "source_unknown", "credential_ref": "provider/account-1",
             "detail": "No source selected; https://example.test/docs#token"}]
    result = plan(workflow=workflow, target=None, requirements=[], gaps=gaps)
    assert result.workflow == workflow
    assert gaps[0] in result.gaps
    assert Plan.from_json(result.to_json()) == result


@pytest.mark.parametrize("field", ["source", "workflow", "gaps"])
def test_deserialization_rejects_credentials_even_with_matching_digest(field):
    payload = plan(workflow={}, target=TARGET, requirements=[MODEL]).to_dict()
    credential_url = "https://example.test/model?token=EXAMPLE_SECRET"
    if field == "source":
        payload["requirements"][0]["url"] = credential_url
    elif field == "workflow":
        payload["workflow"] = {"inputs": {"url": credential_url}}
    else:
        payload["gaps"] = [{"code": "source_unknown", "detail": credential_url}]
        payload["bytes"] = None
    body = {key: value for key, value in payload.items() if key != "digest"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    payload["digest"] = hashlib.sha256(b"vibecomfy.requirements.plan.v1\0" + encoded).hexdigest()
    for read, value in ((Plan.from_dict, payload), (Plan.from_json, json.dumps(payload))):
        with pytest.raises(ValueError, match="credential") as caught:
            read(value)
        assert "EXAMPLE_SECRET" not in str(caught.value)


def test_credential_check_precedes_path_validation_that_could_echo_input():
    row = {**MODEL, "name": "https://example.test/model?token=EXAMPLE_SECRET"}
    with pytest.raises(ValueError, match="credential") as caught:
        plan(workflow={}, target=TARGET, requirements=[row])
    assert "EXAMPLE_SECRET" not in str(caught.value)


def test_invalid_source_port_does_not_echo_opaque_input():
    row = {**PACK, "repo": "https://example.test:EXAMPLE_SECRET/pack.git"}
    with pytest.raises(ValueError) as caught:
        plan(workflow={}, target=TARGET, requirements=[row])
    assert "EXAMPLE_SECRET" not in str(caught.value)

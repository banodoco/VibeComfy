"""WS-4 recorded, offline reconciliation; no target or approval effects."""
from __future__ import annotations

import builtins
import copy
import hashlib
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from vibecomfy import entries, fetch
from vibecomfy.model_assets import reconcile_model_requirements
from vibecomfy.node_packs import _install
from vibecomfy.registry import pack_resolver as resolver


# Exact missing class spellings and API graph from Plan 56's recorded owner
# sample (source blob 13895ffee92f7bd50e04ff5973253d961f18c87e).
SAM_API = {
    "1": {"class_type": "SAMAudioPipelineLoader", "_meta": {"title": "SAM-Audio Model Loader"},
          "inputs": {"model_name": "facebook/sam-audio-large", "attention_backend": "pytorch",
                     "precision": "auto", "initial_device": "cpu"}},
    "2": {"class_type": "LoadAudio", "_meta": {"title": "Load Audio (set to the clip's audio file)"},
          "inputs": {"audio": "input.wav"}},
    "3": {"class_type": "SAMAudioTextSeparator", "_meta": {"title": "SAM-Audio Text Separate (set description)"},
          "inputs": {"pipeline": ["1", 0], "audio": ["2", 0], "description": "man speaking",
                     "predict_spans": False, "seed": 0, "inference_steps": 32, "chunk_duration": 10.0,
                     "chunk_overlap": 1.0, "reranking_candidates": 1}},
    "4": {"class_type": "SaveAudio", "_meta": {"title": "Save target (the described sound)"},
          "inputs": {"audio": ["3", 0], "filename_prefix": "audio/sam_target"}},
    "5": {"class_type": "SaveAudio", "_meta": {"title": "Save residual (everything else)"},
          "inputs": {"audio": ["3", 1], "filename_prefix": "audio/sam_residual"}},
}
SAM_CLASSES = ["SAMAudioPipelineLoader", "SAMAudioTextSeparator"]
API = resolver.API_BASE_URL
REPO = "https://github.com/example/sam-audio"
COMMIT = "a" * 40
PAYLOAD = b"0123456789abcdefg"
HASH = hashlib.sha256(PAYLOAD).hexdigest()


def forbidden(*args, **kwargs):
    pytest.fail("reconciliation attempted an execution, download, or target write")


@pytest.fixture
def no_effects(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    present = target / "models/diffusion_models/nested/model.safetensors"
    present.parent.mkdir(parents=True)
    present.write_bytes(PAYLOAD)
    for name in ("approval.json", "entry.json", "source.json", "config.json", "lock.json"):
        (target / name).write_text(name, encoding="utf-8")
    before = {p.relative_to(target): p.read_bytes() if p.is_file() else None for p in target.rglob("*")}
    for name in ("Popen", "run", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbidden)
    for name in ("install_pack", "restore_pack", "install_required_packs",
                 "_install_pack_via_clone", "_checkout_ref_and_verify", "_install_pack_pip_packages"):
        monkeypatch.setattr(_install, name, forbidden)
    for name in ("download", "download_many", "_download_stream"):
        monkeypatch.setattr(fetch, name, forbidden)
    monkeypatch.setattr(entries, "import_as_entry", forbidden)

    def protect(path):
        if isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)).resolve().is_relative_to(target):
            forbidden(path)

    real_open = builtins.open
    real_path_open = Path.open
    real_os_open = os.open

    def open_file(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            protect(path)
        return real_open(path, mode, *args, **kwargs)

    def open_path(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            protect(path)
        return real_path_open(path, mode, *args, **kwargs)

    def os_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            protect(path)
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_file)
    monkeypatch.setattr(Path, "open", open_path)
    monkeypatch.setattr(os, "open", os_open)
    for name in ("mkdir", "unlink", "rmdir", "rename", "replace"):
        original = getattr(Path, name)

        def guarded(path, *args, _original=original, _name=name, **kwargs):
            protect(path)
            if _name in {"rename", "replace"} and args:
                protect(args[0])
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(Path, name, guarded)
    yield target
    assert {p.relative_to(target): p.read_bytes() if p.is_file() else None for p in target.rglob("*")} == before


def missing_sam():
    # The caller supplies unresolved classes after selected target/shipped
    # inventory checks; the repeated occurrence must not add another query.
    classes = [dict(node, node_id=node_id) for node_id, node in SAM_API.items()
               if node["class_type"] in SAM_CLASSES]
    return [*classes, copy.deepcopy(classes[0])]


def pack(slug, url=REPO, commit=COMMIT, version="1.2.3"):
    return {"id": slug, "name": slug, "repository": url,
            "latest_version": version, "commit": commit}


def replay(tmp_path, missing, *, exact=None, search=None, schema=None,
           manager_failure=None, deadline=None, clock=None):
    calls = []
    exact = exact or {}
    search = search or {}
    schema = schema or {}

    def handler(request):
        assert request.method == "GET"
        calls.append((request.url.host, request.url.path, dict(request.url.params), request.extensions["timeout"]))
        if clock is not None:
            clock[0] += 1
        url = str(request.url).split("?", 1)[0]
        if url in {resolver.MANAGER_NODE_MAP_URL, resolver.MANAGER_EXTENSION_MAP_URL,
                   resolver.MANAGER_NODE_LIST_URL}:
            value = manager_failure or (200, [] if url == resolver.MANAGER_NODE_LIST_URL else {})
        elif request.url.host == "api.comfy.org" and request.url.path.startswith("/comfy-nodes/"):
            name = request.url.path.split("/")[2]
            value = exact.get(name, (404, {}))
        elif request.url.host == "api.comfy.org" and request.url.path == "/nodes/search":
            assert set(request.url.params.keys()) == {"search"}, "no per-class fallback search"
            value = search.get(request.url.params["search"], (200, {"nodes": []}))
        elif request.url.host == "api.comfy.org" and request.url.path.endswith("/versions"):
            value = (200, [{"version": "1.2.3"}])
        elif request.url.host == "api.comfy.org" and request.url.path.endswith("/schema"):
            slug = request.url.path.split("/")[2]
            value = schema.get(slug, (200, {"nodes": {}}))
        else:
            pytest.fail(f"unexpected offline request {request.url}")
        if isinstance(value, type) and issubclass(value, httpx.RequestError):
            raise value("recorded transport failure", request=request)
        status, payload = value
        return httpx.Response(status, json=payload, request=request)

    class NoGitHub:
        get = staticmethod(forbidden)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = resolver.resolve_missing_nodes(
            missing, cache_root=tmp_path / "cache",
            registry_client=client, manager_client=client,
            github_client=NoGitHub(), deadline=deadline,
        )
    return result, calls


def test_sam_grouped_missing_classes_no_match_no_effects(tmp_path, no_effects):
    missing = missing_sam()
    original = copy.deepcopy(missing)
    result, calls = replay(tmp_path, missing)
    assert missing == original
    assert result["unresolved_classes"] == SAM_CLASSES
    assert result["logical_queries"] == 3
    assert result["http_requests"] == len(calls) == 5
    assert result["runnable"] is False
    group, = result["groups"]
    assert group["group"] == "SAM Audio"
    assert group["classes"] == SAM_CLASSES
    assert group["state"] == "no_match"
    assert group["candidates"] == []
    assert group["classes_without_exact_evidence"] == SAM_CLASSES
    assert all(row["source_tier_status"] == {
        "comfyui-manager": "no_match", "comfy-registry": "no_match", "github": "skipped",
    } for row in group["lookups"])
    assert [row[1] for row in calls if row[0] == "api.comfy.org"] == [
        f"/comfy-nodes/{name}/node" for name in SAM_CLASSES
    ] + ["/nodes/search"]


def test_name_only_ambiguous_candidates_keep_full_source_identity(tmp_path, no_effects):
    # Synthetic ambiguous recorded responses, not a claim about a live SAM registry.
    names = [pack("sam-audio", f"https://github.com/{owner}/sam-audio", commit)
             for owner, commit in (("one", "a" * 40), ("two", "b" * 40))]
    result, _ = replay(tmp_path, missing_sam(), search={"SAM Audio": (200, {"nodes": names})})
    group, = result["groups"]
    assert group["state"] == "partial"  # the same registry ID disagrees on repository identity
    assert group["unresolved_classes"] == SAM_CLASSES
    assert group["classes_without_exact_evidence"] == SAM_CLASSES
    assert len(group["candidates"]) == 2  # equal slug is not equal source
    for candidate, source in zip(group["candidates"], names):
        assert candidate["selection_required"] and not candidate["runnable"]
        assert candidate["class_evidence"] == {name: ["name_only"] for name in SAM_CLASSES}
        assert candidate["sources"][0]["pack"]["url"] == source["repository"]
        assert candidate["sources"][0]["pack"]["commit"] == source["commit"]
        assert candidate["pin_state"] == "conflicting"
        assert "new plan" in candidate["next_step"]
        assert "command" not in candidate and "approval" not in candidate


def test_exact_class_candidate_still_requires_explicit_choice_and_full_pin(tmp_path, no_effects):
    ref = pack("sam-audio", commit="a" * 7)
    result, calls = replay(tmp_path, missing_sam(),
        exact={SAM_CLASSES[0]: (200, {"node": ref})},
        search={"SAM Audio": (200, {"nodes": [ref]})},
        schema={"sam-audio": (200, {"nodes": {SAM_CLASSES[0]: {"input": {}}}})})
    candidate, = result["groups"][0]["candidates"]
    assert candidate["class_evidence"][SAM_CLASSES[0]] == ["registry_exact_class", "registry_schema"]
    assert candidate["class_evidence"][SAM_CLASSES[1]] == ["name_only"]
    assert candidate["pin_state"] == "needs_exact_pin"
    assert all(source["pack"]["commit"] == "a" * 7 for source in candidate["sources"])
    assert candidate["selection_required"] and not result["runnable"]
    assert sum(path.endswith("/versions") for _, path, _, _ in calls) == 1
    assert sum(path.endswith("/schema") for _, path, _, _ in calls) == 1


@pytest.mark.parametrize("failure", [(401, {}), (403, {}), httpx.ReadTimeout])
def test_unavailable_schema_retains_exact_mapping_without_claiming_schema(tmp_path, no_effects, failure):
    result, _ = replay(tmp_path, missing_sam(),
        exact={SAM_CLASSES[0]: (200, {"node": pack("sam-audio")})},
        schema={"sam-audio": failure})
    group, = result["groups"]
    candidate, = group["candidates"]
    assert group["state"] == "partial"
    assert group["lookups"][0]["source_tier_status"]["comfy-registry"] == "degraded"
    assert candidate["class_evidence"][SAM_CLASSES[0]] == ["registry_exact_class"]
    assert candidate["sources"][0]["warnings"]
    assert candidate["sources"][0]["pack"]["commit"] == COMMIT
    assert not candidate["runnable"]


def test_grouped_deadline_query_limits_and_unavailable_are_distinct(tmp_path, monkeypatch, no_effects):
    clock = [100.0]
    monkeypatch.setattr(resolver.time, "monotonic", lambda: clock[0])
    missing = [*missing_sam(), {"class_type": "OtherPackLoader"}]
    result, calls = replay(tmp_path, missing, manager_failure=httpx.ReadTimeout,
                           deadline=103.0, clock=clock)
    assert len(calls) == result["http_requests"] <= 3
    assert all(0 < values["read"] <= 5 for _, _, _, values in calls)
    assert result["unresolved_classes"] == ["OtherPackLoader", *SAM_CLASSES]
    assert all(group["state"] == "partial" for group in result["groups"])
    assert any(row["source_tier_status"]["comfyui-manager"] == "unavailable"
               for group in result["groups"] for row in group["lookups"])
    assert any(row["source_tier_status"]["comfy-registry"] == "skipped"
               for group in result["groups"] for row in group["lookups"])

    overflow = [{"class_type": f"Unknown{i:02d}Loader"} for i in range(40)]
    limited, no_calls = replay(tmp_path, overflow, deadline=0.0, clock=clock)
    assert limited["class_limit_overflow"] == [f"Unknown{i:02d}Loader" for i in range(32, 40)]
    assert limited["logical_queries"] == 0
    assert not no_calls
    assert not limited["runnable"]


def test_group_candidate_limit_and_conflicting_provenance(tmp_path, no_effects):
    records = [*missing_sam(), {"class_type": "OtherPackLoader", "cnr_id": "one"},
               {"class_type": "OtherPackLoader", "cnr_id": "two"}]
    options = [pack(f"candidate-{i}", f"https://github.com/example/candidate-{i}") for i in range(6)]
    result, calls = replay(tmp_path, records, search={"SAM Audio": (200, {"nodes": options})})
    assert result["conflicting_provenance"] == ["OtherPackLoader"]
    assert result["unresolved_classes"] == ["OtherPackLoader", *SAM_CLASSES]
    group, = result["groups"]
    assert group["state"] == "partial"
    assert len(group["candidates"]) == 3
    assert group["candidate_limit_reached"]
    assert sum(path.endswith("/schema") for _, path, _, _ in calls) == 3
    assert result["logical_queries"] == 3


def test_model_exact_destination_and_observation_no_writes(no_effects):
    target = {"placement_class": "attached", "location": "local",
              "models_root": str(no_effects / "models"), "comfyui_root": str(no_effects),
              "python": str(no_effects / "python")}
    model = {"subdir": "diffusion_models/nested", "name": "model.safetensors"}
    declared = {**model, "url": "https://example.invalid/model", "sha256": HASH,
                "size_bytes": 17, "hf_revision": "a" * 40}
    decoy = {**declared, "subdir": "diffusion_models/other"}
    destination = str(no_effects / "models/diffusion_models/nested/model.safetensors")
    from vibecomfy.requirements._observe import observe_model

    present = observe_model(destination, HASH, 17)
    assert present == {"state": "present", "sha256": HASH, "size_bytes": 17}
    receipt = {"target": target, "destination": destination, "observed": present}
    old = copy.deepcopy([declared, decoy, model, receipt])

    def check(receipts, selected=target):
        row, = reconcile_model_requirements(
            [declared, decoy], [model, model], evidence_only=True,
            target=selected, observations=receipts,
        )
        assert row["requirements"] == [model]
        assert row["sources"] == [declared]
        assert row["selection_required"] and not row["runnable"]
        assert row["source_status"] == "declared"
        return row

    row = check([receipt])
    assert row["destination"] == destination
    assert row["candidate"] == {"destination": destination, "sha256": HASH, "size_bytes": 17,
                               "identity": "observed_bytes", "runnable": False,
                               "selection_required": True}
    assert row["target_observation"] == present
    for alternative in [
        {**receipt, "destination": destination.replace("nested", "other")},
        {**receipt, "target": {**target, "python": "different"}},
        {**receipt, "observed": {"state": "present"}},
    ]:
        rejected = check([alternative])
        assert rejected["target_observation"]["state"] == "unknown"
        assert rejected["candidate"] is None
    remote = check([receipt], {**target, "location": "remote"})
    assert remote["destination"] is None and remote["candidate"] is None
    mismatch = check([{**receipt, "observed": {**present, "sha256": "2" * 64}}])
    assert mismatch["target_observation"]["state"] == "conflict"
    assert mismatch["candidate"] is None
    for state in ("missing", "timeout", "unavailable"):
        row = check([{**receipt, "observed": {"state": state}}])
        assert row["target_observation"]["state"] == state
        assert row["candidate"] is None
    assert [declared, decoy, model, receipt] == old


def test_model_unknown_role_unsafe_and_conflicting_sources_never_select(no_effects):
    target = {"placement_class": "local", "models_root": str(no_effects / "models")}
    model = {"name": "model.safetensors", "subdir": "checkpoints"}
    first = {**model, "url": "https://example.invalid/a", "sha256": HASH, "size_bytes": 17}
    second = {**first, "url": "https://example.invalid/b"}
    destination = str(no_effects / "models/checkpoints/model.safetensors")
    receipt = {"target": target, "destination": destination,
               "observed": {"state": "present", "sha256": HASH, "size_bytes": 17}}
    rows = reconcile_model_requirements(
        [first, second], [model, {"name": model["name"], "subdir": None},
                          {"name": model["name"], "subdir": "../checkpoints"}],
        evidence_only=True, target=target, observations=[receipt],
    )
    assert rows[0]["source_status"] == "conflict"
    assert rows[0]["sources"] == [first, second]
    assert all(row["candidate"] is None and not row["runnable"] for row in rows)
    assert all(row["destination"] is None and not row["sources"] for row in rows[1:])

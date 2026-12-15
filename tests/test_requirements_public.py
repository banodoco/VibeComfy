"""RS1.4 production JSON-FILE admission; paired Agent transport is a join gate."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import traceback

import pytest

from vibecomfy import requirements as producer
from vibecomfy.node_approvals import approval_record, consent_token
from vibecomfy.requirements._input import read_workflow
from tests.test_requirements_plan import _source_evidence, node_world, world


FIXTURES = Path(__file__).parent / "fixtures" / "requirements"
SEMANTIC_DOMAIN = b"vibecomfy.public-workflow-binding.v1\0"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def _digest(value):
    body = {key: item for key, item in value.items() if key != "digest"}
    return hashlib.sha256(b"vibecomfy.requirements-plan.v1\0" + _canonical(body)).hexdigest()


def _snapshot(root):
    return {path.relative_to(root).as_posix(): (
        path.lstat().st_mode, path.lstat().st_mtime_ns,
        path.read_bytes() if path.is_file() else None,
    ) for path in [root, *sorted(root.rglob("*"))]}


def _refused(call, code):
    with pytest.raises(producer.PublicPlanRefused) as caught:
        call()
    error = caught.value
    assert error.code == code
    assert error.__cause__ is error.__context__ is None
    assert "EXAMPLE_SECRET" not in str(error)
    assert "EXAMPLE_SECRET" not in repr(error.args)
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(error))
    assert not hasattr(error, "doc") and not hasattr(error, "filename")
    return error


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    import httpx
    from vibecomfy.node_packs import _install

    def forbidden(*args, **kwargs):
        pytest.fail("public preview must not execute a process or access HTTP")

    monkeypatch.setattr("subprocess.run", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(_install, "get_known_node_packs", lambda **kwargs: [])
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *args, **kwargs: [])


def test_public_file_view_binds_omitted_semantics_and_exact_returned_record(world, tmp_path):
    source, target, _ = world
    source.write_bytes((FIXTURES / "public-fields.workflow.api.json").read_bytes())
    before = _snapshot(tmp_path)
    internal = producer.plan(source, target=target)
    public = producer.public_plan(source, target=target)
    semantic = internal["workflow"]["semantic"]
    assert public["schema"] == "vibecomfy.requirements-plan.v1"
    assert public["workflow"]["semantic"] == {
        "schema": "vibecomfy.public-workflow-counts.v1",
        "source_semantic_sha256": hashlib.sha256(SEMANTIC_DOMAIN + _canonical(semantic)).hexdigest(),
        "node_count": 1,
        "nodes": [{"index": 0, "public_inputs": [
            {"name": "max_tokens", "kind": "nonnegative_integer", "value": 12},
            {"name": "token_count", "kind": "nonnegative_integer", "value": 4},
        ]}],
    }
    assert public["workflow"]["members"] == internal["workflow"]["members"]
    assert public["workflow"]["kind"] == "file"
    for field in set(internal) - {"workflow", "digest"}:
        assert public[field] == internal[field]
    assert public["digest"] == _digest(public) == producer.plan_digest(public)
    assert public["digest"] != internal["digest"]
    assert public == json.loads(json.dumps(public)) == producer.public_plan(source, target=target)
    for omitted in ("public/tokenizer", "provider/account-1", "model-read", "model(inputs)",
                    "UNCLASSIFIED_OPAQUE_VALUE", "https://example.test/docs?download=true#weights"):
        assert omitted not in json.dumps(public)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("count", [0, 1, 2**53 - 1])
def test_public_count_bounds_and_semantic_node_order(world, count):
    source, target, _ = world
    source.write_text(json.dumps({
        "20": {"class_type": "CheckpointLoaderSimple", "inputs": {"token_count": count, "max_tokens": 0}},
        "10": {"class_type": "CheckpointLoaderSimple", "inputs": {}},
    }))
    raw = producer.plan(source, target=target)
    value = producer.public_plan(source, target=target)
    expected = [{"index": index, "public_inputs": [
        {"name": name, "kind": "nonnegative_integer", "value": node["inputs"][name]}
        for name in ("max_tokens", "token_count") if name in node["inputs"]
    ]} for index, node in enumerate(raw["workflow"]["semantic"]["nodes"])]
    assert value["workflow"]["semantic"]["nodes"] == expected
    assert value["workflow"]["semantic"]["node_count"] == 2
    assert value["digest"] == _digest(value)


@pytest.mark.parametrize("name", ["max_tokens", "token_count"])
@pytest.mark.parametrize("bad", [True, False, -1, 1.0, 1.5, "12", 2**53, None, [], {}, ["2", 0]])
def test_public_counts_refuse_unsupported_values_before_normalization(world, tmp_path, monkeypatch, name, bad):
    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": {name: bad}}}))
    before = _snapshot(tmp_path)
    monkeypatch.setattr("vibecomfy.ingest.normalize._named_import",
                        lambda *a, **k: pytest.fail("invalid count reached normalization"))
    _refused(lambda: producer.public_plan(source, target=target), "public_plan_invalid_count")
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("field,value", [
    ("note", "DIFFERENT_OPAQUE_VALUE"), ("credential_ref", "provider/account-2"),
    ("tokenizer", "public/another"), ("max_tokens", 13),
])
def test_public_hash_binds_omitted_and_displayed_semantic_changes(world, field, value):
    source, target, _ = world
    original = json.loads((FIXTURES / "public-fields.workflow.api.json").read_text())
    source.write_text(json.dumps(original))
    before = producer.public_plan(source, target=target)
    original["1"]["inputs"][field] = value
    source.write_text(json.dumps(original))
    after = producer.public_plan(source, target=target)
    assert before["workflow"]["members"] != after["workflow"]["members"]
    assert before["workflow"]["semantic"]["source_semantic_sha256"] != after["workflow"]["semantic"]["source_semantic_sha256"]
    assert before["digest"] != after["digest"] == _digest(after)
    if field != "max_tokens":
        assert before["workflow"]["semantic"]["nodes"] == after["workflow"]["semantic"]["nodes"]
        assert value not in json.dumps(after)


def test_public_source_is_captured_once_before_normalization(world, monkeypatch):
    source, target, _ = world
    captured = source.read_bytes()
    original_read = Path.read_bytes
    reads = []

    def read(path):
        if path == source:
            reads.append(path)
            assert len(reads) == 1, "public source was reopened"
            return captured
        return original_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    result = producer.public_plan(source, target=target)
    assert reads == [source]
    assert result["workflow"]["members"] == [{
        "name": "workflow.json", "sha256": hashlib.sha256(captured).hexdigest(), "size_bytes": len(captured),
    }]
    assert result["digest"] == _digest(result)


@pytest.mark.parametrize("mode", [
    "python", "admitted-python", "memory", "mapping", "json-with-ir",
    "entry-manifest", "entry-directory", "entry-name", "renamed-entry", "bundle-directory",
])
def test_public_modes_refuse_clearly_without_lookup_execution_or_writes(world, tmp_path, monkeypatch, mode):
    source, target, _ = world
    built, _ = read_workflow(source)
    workflow = None
    if mode in {"python", "admitted-python", "bundle-directory"}:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('EXAMPLE_SECRET must never execute')\n")
        if mode == "admitted-python":
            workflow = built
        if mode == "bundle-directory":
            source = tmp_path
    elif mode == "memory":
        source = built
    elif mode == "mapping":
        source = {"note": "EXAMPLE_SECRET unsupported in-memory JSON"}
    elif mode == "json-with-ir":
        workflow = built
    else:
        entry = tmp_path / "entry"
        entry.mkdir()
        manifest = entry / ("renamed.json" if mode == "renamed-entry" else "entry.json")
        manifest.write_text(json.dumps({"id": "example", "kind": "image", "modes": ["t2i"],
            "bundle": "absent-bundle", "needs": [], "binds": {}, "defaults": {}}))
        source = entry if mode == "entry-directory" else "example" if mode == "entry-name" else manifest
    before = _snapshot(tmp_path)
    monkeypatch.setattr("vibecomfy.entries.entries_dir", lambda: pytest.fail("public ENTRY lookup"))
    monkeypatch.setattr("vibecomfy.workflow_bundle.load_bundle", lambda *a, **k: pytest.fail("Python admission"))
    error = _refused(lambda: producer.public_plan(source, target=target, workflow=workflow),
                     "public_plan_unsupported_mode")
    assert "JSON FILE" in str(error) and "Release 17" in str(error)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("inputs", [
    {"api_key": "EXAMPLE_SECRET"}, {"key": "EXAMPLE_SECRET"}, {"RUNPOD_KEY": "EXAMPLE_SECRET"},
    {"nested": [{"password": "EXAMPLE_SECRET"}]},
    {"note": "https://user:EXAMPLE_SECRET@example.test/file"},
    {"note": "https://example.test/file?token=EXAMPLE_SECRET"},
    {"note": "Authorization: Bearer EXAMPLE_SECRET"},
    {"note": "Bearer EXAMPLE_SECRET"}, {"note": "token=EXAMPLE_SECRET"},
    {"note": "sk-EXAMPLE_SECRET"}, {"note": "ghp_EXAMPLE_SECRET"},
    {"note": "hf_EXAMPLESECRET"}, {"note": "AIzaEXAMPLESECRET"},
])
def test_public_recognized_credentials_refuse_before_omission(world, tmp_path, monkeypatch, inputs):
    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": inputs}}))
    before = _snapshot(tmp_path)
    monkeypatch.setattr("vibecomfy.ingest.normalize._named_import",
                        lambda *a, **k: pytest.fail("secret reached normalization"))
    _refused(lambda: producer.public_plan(source, target=target), "public_plan_credentials")
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("carrier", ["target", "add", "add_models", "added_node_refs", "approvals", "workflow"])
def test_public_original_input_credentials_precede_unsupported_mode(world, tmp_path, carrier):
    source, target, _ = world
    built, _ = read_workflow(source)
    source = tmp_path / "absent.py"
    options = {"target": target}
    if carrier == "target":
        options["target"] = {**target, "facts": {"password": "EXAMPLE_SECRET"}}
    elif carrier == "workflow":
        built.metadata["note"] = "sk-EXAMPLE_SECRET"
        options["workflow"] = built
    elif carrier == "add":
        options[carrier] = ["https://example.test/pack?token=EXAMPLE_SECRET"]
    else:
        options[carrier] = [{"note": "token=EXAMPLE_SECRET"}]
    before = _snapshot(tmp_path)
    _refused(lambda: producer.public_plan(source, **options), "public_plan_credentials")
    assert _snapshot(tmp_path) == before


def test_public_retained_redactor_sensitive_keys_refuse_instead_of_rewriting(world, tmp_path):
    source, target, _ = world
    target = {**target, "facts": {"token_count": 4}}
    before = copy.deepcopy(target), _snapshot(tmp_path)
    _refused(lambda: producer.public_plan(source, target=target), "public_plan_nonpublic_data")
    assert (target, _snapshot(tmp_path)) == before


@pytest.mark.parametrize("carrier", ["missing", "malformed", "nonobject", "nonfinite", "duplicate", "normalizer"])
def test_public_invalid_data_errors_are_fixed_and_detached(world, tmp_path, monkeypatch, carrier):
    source, target, _ = world
    if carrier == "missing":
        source = tmp_path / "EXAMPLE_SECRET.json"
    elif carrier == "normalizer":
        def fail(*args, **kwargs):
            raise RuntimeError("EXAMPLE_SECRET")
        monkeypatch.setattr("vibecomfy.ingest.normalize._named_import", fail)
    else:
        source.write_text({
            "malformed": '{"note": "EXAMPLE_SECRET", invalid}',
            "nonobject": '["EXAMPLE_SECRET"]',
            "nonfinite": '{"1":{"class_type":"CheckpointLoaderSimple","inputs":{"note":NaN}}}',
            "duplicate": '{"1":{},"1":{"class_type":"CheckpointLoaderSimple","inputs":{}}}',
        }[carrier])
    before = _snapshot(tmp_path)
    _refused(lambda: producer.public_plan(source, target=target), "public_plan_invalid_data")
    assert _snapshot(tmp_path) == before


def test_public_initial_and_approval_retry_preserve_p56_and_other_plan_fields(node_world, tmp_path):
    source, target, ref = node_world
    supplied = {"target": target, "added_node_refs": [ref], "source_inspector": _source_evidence}
    before_files = _snapshot(tmp_path)
    before_inputs = copy.deepcopy((target, ref))
    initial = producer.public_plan(source, **supplied)
    internal = producer.plan(source, **supplied)
    node = initial["requirements"][0]
    record = approval_record(node["node"], placement_class=target["placement_class"])
    assert node["approval"]["record"] == record == internal["requirements"][0]["approval"]["record"]
    assert node["approval"]["consent_code"] == consent_token(record)
    assert node["approval"]["state"] == "needs_approval"
    assert node["action"]["install_py"] == "never"
    retry = producer.public_plan(source, approvals=[record], **supplied)
    internal_retry = producer.plan(source, approvals=[record], **supplied)
    assert retry["requirements"][0]["approval"] == {
        **node["approval"], "state": "record_matches",
    }
    assert retry["requirements"][0]["approval"]["runtime_grant"] == "not_observed"
    assert initial["workflow"] == retry["workflow"]
    assert initial["digest"] != retry["digest"]
    for public, raw in ((initial, internal), (retry, internal_retry)):
        for field in set(raw) - {"workflow", "digest"}:
            assert public[field] == raw[field]
        assert public["digest"] == _digest(public) == producer.plan_digest(public)
    assert (target, ref) == before_inputs
    assert _snapshot(tmp_path) == before_files


def test_public_inspected_source_credentials_are_not_exported_or_rehashed(node_world, tmp_path):
    source, target, ref = node_world
    evidence = _source_evidence()
    evidence["files"][0]["content"] += "# token=EXAMPLE_SECRET\n"
    before = _snapshot(tmp_path)
    _refused(lambda: producer.public_plan(source, target=target, added_node_refs=[ref],
        source_inspector=lambda *a, **k: evidence), "public_plan_credentials")
    assert _snapshot(tmp_path) == before

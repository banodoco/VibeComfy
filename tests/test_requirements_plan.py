"""Bound desired-state and read-only refusal contract for P90 WS-2."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from vibecomfy.requirements import plan, plan_digest
from vibecomfy.node_approvals import approval_record


PAYLOAD = b"local model fixture\n"
SHA = hashlib.sha256(PAYLOAD).hexdigest()
REPO = "https://example.test/owner/NodePack.git"
COMMIT = "a" * 40


def _snapshot(root):
    return {str(path.relative_to(root)): ("directory" if path.is_dir() else path.read_bytes())
            for path in root.rglob("*")}


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "engine"
    root.mkdir()
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple",
                                       "inputs": {"ckpt_name": "fixture.safetensors"}}}))
    target = {"root": str(root), "python": sys.executable, "placement_class": "local",
              "location": "local", "owner": "astrid", "layout": "managed",
              "comfyui_root": str(root / "runtime/ComfyUI"),
              "models_root": str(root / "shared-models"),
              "custom_nodes_root": str(root / "runtime/ComfyUI/custom_nodes")}
    model = {"name": "fixture.safetensors", "subdir": "checkpoints", "url": "https://example.test/model",
             "sha256": SHA, "size_bytes": len(PAYLOAD)}
    return source, target, model


def _model(result):
    rows = [row for row in result["requirements"] if row["kind"] == "model"]
    assert len(rows) == 1
    return rows[0]


def test_file_preview_binds_exact_bytes_and_does_not_create_target_paths(world, tmp_path):
    source, target, model = world
    before = _snapshot(tmp_path)
    result = plan(source, target=target, add_models=[model])
    assert _snapshot(tmp_path) == before
    assert result == plan(source, target=target, add_models=[model])
    assert plan_digest(result) == result["digest"]
    item = _model(result)
    assert item["destination"] == str(Path(target["models_root"]) / "checkpoints/fixture.safetensors")
    assert item["observed"]["state"] == "missing"
    assert item["action"]["kind"] == "download_model"
    assert result["bytes"] == {"download": len(PAYLOAD), "known_download": len(PAYLOAD), "unknown": [],
                               "additional_disk": None, "capacity": None}
    assert {gap["code"] for gap in result["gaps"]} == {"target_capacity_unknown", "required_disk_unknown"}
    source.write_text(source.read_text() + "\n")
    assert plan(source, target=target, add_models=[model])["digest"] != result["digest"]


def test_existing_local_model_is_observed_without_receipt_or_capacity_probe(world, tmp_path, monkeypatch):
    source, target, model = world
    destination = Path(target["models_root"]) / "checkpoints/fixture.safetensors"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(PAYLOAD)
    monkeypatch.setattr("vibecomfy.fetch.verify", lambda *a, **k: pytest.fail("verify writes receipts"))
    monkeypatch.setattr("shutil.disk_usage", lambda *a, **k: pytest.fail("no inherited capacity"))
    before = _snapshot(tmp_path)
    result = plan(source, target=target, add_models=[{**model, "url": None}])
    assert result["gaps"] == []
    assert result["actions"] == []
    assert _model(result)["observed"] == {"state": "present", "size_bytes": len(PAYLOAD), "sha256": SHA}
    assert result["bytes"]["download"] == result["bytes"]["additional_disk"] == 0
    assert _snapshot(tmp_path) == before
    destination.write_bytes(b"changed same target")
    changed = plan(source, target=target, add_models=[{**model, "url": None}])
    assert changed["digest"] != result["digest"]
    assert _model(changed)["observed"]["state"] == "conflict"
    assert _model(changed)["action"]["kind"] == "manual"


@pytest.mark.parametrize("field,value", [
    ("root", "different-engine"), ("python", "different-python"),
    ("comfyui_root", "different-comfy"), ("models_root", "different-models"),
    ("custom_nodes_root", "different-nodes"),
    ("capacity_bytes", 100), ("required_disk_bytes", 50),
    ("recipe", {"source": {"commit": "b" * 40}}),
    ("facts", {"selected_device": "cuda:1"}),
    ("owner", "human"), ("placement_class", "attached"),
])
def test_each_selected_target_binding_invalidates_digest(world, tmp_path, field, value):
    source, target, model = world
    first = plan(source, target=target, add_models=[model])
    if field.endswith("root") or field == "python":
        value = str(tmp_path / value)
    changed = plan(source, target={**target, field: value}, add_models=[model])
    assert changed["digest"] != first["digest"]


@pytest.mark.parametrize("field,value", [
    ("url", "https://example.test/new-source"), ("sha256", "b" * 64),
    ("size_bytes", 123), ("subdir", "other-models"), ("name", "renamed.safetensors"),
    ("revision", "c" * 40),
])
def test_each_model_binding_invalidates_digest(world, field, value):
    source, target, model = world
    first = plan(source, target=target, add_models=[model])
    second = plan(source, target=target, add_models=[{**model, field: value}])
    assert second["digest"] != first["digest"]


def test_dictionary_order_is_not_a_plan_change(world):
    source, target, model = world
    left = plan(source, target=target, add_models=[model])
    right = plan(source, target=dict(reversed(list(target.items()))),
                 add_models=[dict(reversed(list(model.items())))])
    assert left == right


def test_known_model_size_never_fills_unknown_capacity_or_total(world):
    source, target, model = world
    second = {**model, "name": "extra.safetensors", "size_bytes": None}
    result = plan(source, target=target, add_models=[model, second])
    assert result["bytes"]["known_download"] == len(PAYLOAD)
    assert result["bytes"]["download"] is None
    assert result["bytes"]["capacity"] is None
    assert result["bytes"]["additional_disk"] is None
    assert len(result["bytes"]["unknown"]) == 1


def test_explicit_disk_shortage_and_missing_selected_interpreter_are_blocked(world, tmp_path):
    source, target, model = world
    result = plan(source, target={**target, "capacity_bytes": 1, "required_disk_bytes": len(PAYLOAD),
                                  "python": str(tmp_path / "absent/python")}, add_models=[model])
    gaps = {gap["code"]: gap for gap in result["gaps"]}
    assert gaps["insufficient_capacity"]["state"] == "blocked"
    assert gaps["target_python_missing"]["state"] == "blocked"


def test_models_and_custom_node_model_paths_use_their_separate_explicit_roots(world, monkeypatch, tmp_path):
    source, target, model = world
    monkeypatch.setenv("COMFYUI_PATH", str(tmp_path / "wrong-host"))
    ordinary = plan(source, target={**target, "comfyui_root": None}, add_models=[model])
    assert _model(ordinary)["destination"].startswith(target["models_root"])
    custom = {**model, "subdir": None, "target_path": "custom_nodes/Example/weights/data.bin"}
    result = plan(source, target={**target, "models_root": None}, add_models=[custom])
    selected = next(row for row in result["requirements"] if row.get("model", {}).get("target_path"))
    assert selected["destination"] == str(Path(target["comfyui_root"]) / custom["target_path"])
    assert "wrong-host" not in json.dumps(result)


@pytest.mark.parametrize("overrides", [
    {"subdir": "../outside"}, {"name": "../../outside"},
    {"target_path": "models/checkpoints/bypass"}, {"target_path": None},
    {"target_path": "custom_nodes/Example/../../outside"},
])
def test_bad_model_destination_is_never_repaired_or_advertised_as_download(world, overrides):
    source, target, model = world
    result = plan(source, target=target, add_models=[{**model, **overrides}])
    invalid = [row for row in result["requirements"] if row.get("model", {}).items() >= overrides.items()]
    assert invalid
    assert all(row["destination"] is None and row["action"]["kind"] == "manual" for row in invalid)
    assert "model_destination_invalid" in {gap["code"] for gap in result["gaps"]}


def test_model_destination_collision_keeps_both_source_identities(world):
    source, target, model = world
    result = plan(source, target=target, add_models=[model, {**model, "url": "https://example.test/other"}])
    assert len(result["requirements"]) == 2
    assert "conflicting_destination" in {gap["code"] for gap in result["gaps"]}


def _source_evidence(repo=REPO, commit=COMMIT, **kwargs):
    text = "example==1\n"
    return {"repo": repo, "commit": commit, "tree": "b" * 40,
            "files": [{"path": "requirements.txt", "git_blob": "c" * 40,
                       "sha256": hashlib.sha256(text.encode()).hexdigest(), "content": text}],
            "recipe": {"requirements_txt": "requirements.txt", "pip_no_deps": []},
            "packages": ["example==1"], "class_names": ["FixtureNode"],
            "install_py": {"present": True, "git_blob": "d" * 40, "sha256": "e" * 64, "run": False},
            "checkout_bytes": 30, "submodules": [], "dynamic_dependencies": []}


@pytest.fixture
def node_world(tmp_path, world, monkeypatch):
    _, target, _ = world
    source = tmp_path / "node.json"
    source.write_text(json.dumps({"1": {"class_type": "FixtureNode", "inputs": {}}}))
    from vibecomfy.node_packs import _install
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *a, **k: [])
    monkeypatch.setattr(_install, "get_known_node_packs", lambda *a, **k: [])
    ref = {"slug": "NodePack", "url": REPO, "commit": COMMIT, "source": "git",
           "requirements_txt": "requirements.txt", "pip_no_deps": ["alpha @ git+https://example.test/a.git@" + "f" * 40]}
    return source, target, ref


def test_exact_node_tree_recipe_and_existing_p56_approval_shape(node_world, tmp_path):
    source, target, ref = node_world
    before = _snapshot(tmp_path)
    result = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence)
    item = result["requirements"][0]
    assert item["kind"] == "node"
    assert item["node"] == {"repo": REPO, "commit": COMMIT, "requirements_txt": "requirements.txt", "pip_no_deps": ref["pip_no_deps"]}
    assert item["approval"]["record"] == approval_record(item["node"], placement_class="local")
    assert item["approval"]["state"] == "needs_approval"
    assert item["source_tree"]["install_py"]["run"] is False
    assert item["action"]["install_py"] == "never"
    assert item["packages"][0]["immutable"] is False
    assert item["packages"][1]["immutable"] is True
    assert "node_class_unresolved" not in {gap["code"] for gap in result["gaps"]}
    assert _snapshot(tmp_path) == before
    accepted = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence,
                    approvals=[item["approval"]["record"]])
    assert accepted["digest"] != result["digest"]
    assert accepted["requirements"][0]["approval"]["state"] == "record_matches"
    assert accepted["requirements"][0]["approval"]["runtime_grant"] == "not_observed"


@pytest.mark.parametrize("field", ["repo", "commit", "recipe", "packages", "tree", "file_bytes", "install_py", "observed"])
def test_node_binding_changes_invalidate_and_stale_consent_does_not_match(node_world, field):
    source, target, ref = node_world
    initial = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence)
    approval = initial["requirements"][0]["approval"]["record"]
    original = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence, approvals=[approval])
    evidence = _source_evidence()
    changed_ref = copy.deepcopy(ref)
    if field == "repo":
        changed_ref["url"] = evidence["repo"] = "https://other.test/owner/NodePack.git"
    elif field == "commit":
        changed_ref["commit"] = evidence["commit"] = "f" * 40
    elif field == "recipe":
        changed_ref["requirements_txt"] = None
    elif field == "packages":
        changed_ref["pip_no_deps"].append("second @ git+https://example.test/b.git@" + "e" * 40)
    elif field == "tree":
        evidence["tree"] = "f" * 40
    elif field == "file_bytes":
        evidence["files"][0]["content"] += "new-package\n"
        evidence["files"][0]["sha256"] = hashlib.sha256(evidence["files"][0]["content"].encode()).hexdigest()
    elif field == "install_py":
        evidence["install_py"]["sha256"] = "f" * 64
    else:
        destination = Path(target["custom_nodes_root"]) / "NodePack"
        destination.mkdir(parents=True)
        (destination / "human.txt").write_text("human checkout")
    changed = plan(source, target=target, added_node_refs=[changed_ref], source_inspector=lambda *a, **k: evidence, approvals=[approval])
    assert changed["digest"] != original["digest"]
    if field in {"repo", "commit", "recipe", "packages"}:
        assert changed["requirements"][0]["approval"]["state"] == "needs_approval"


def test_source_timeout_is_a_typed_gap_with_no_install(node_world):
    source, target, ref = node_world
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1)
    result = plan(source, target=target, added_node_refs=[ref], source_inspector=timeout)
    assert any(gap["code"] == "source_tree_unavailable" and gap["state"] == "timeout" for gap in result["gaps"])
    assert result["requirements"][0]["source_tree"] is None


def test_changed_or_conflicting_source_pins_remain_blocked(node_world):
    source, target, ref = node_world
    result = plan(source, target=target, added_node_refs=[ref, {**ref, "commit": "e" * 40}], source_inspector=_source_evidence)
    assert any(gap["code"] == "conflicting_node_refs" and gap["state"] == "blocked" for gap in result["gaps"])


def test_unknown_root_does_not_use_host_defaults(world, monkeypatch, tmp_path):
    source, target, model = world
    monkeypatch.setenv("VIBECOMFY_MODELS_DIR", str(tmp_path / "host-models"))
    result = plan(source, target={**target, "models_root": None, "root": None, "python": None}, add_models=[model])
    assert _model(result)["destination"] is None
    assert {"model_destination_unknown", "target_root_unknown", "target_python_unknown"} <= {g["code"] for g in result["gaps"]}


def test_model_add_cli_form_is_bound_without_size_guess(world):
    source, target, _ = world
    arg = "checkpoints/fixture.safetensors=https://example.test/model#" + SHA
    result = plan(source, target=target, add_models=[arg])
    item = _model(result)
    assert item["source"] == {"url": "https://example.test/model", "sha256": SHA, "revision": None}
    assert item["size_bytes"] is None
    assert result["bytes"]["download"] is None
    assert result["inputs"]["add_models"] == [arg]


def test_unknown_model_name_never_invents_a_destination(tmp_path, world):
    _, target, _ = world
    source = tmp_path / "unknown-model.json"
    source.write_text(json.dumps({"1": {"class_type": "UnknownLoader", "inputs": {"model_name": "org/repo"}}}))
    result = plan(source, target=target)
    item = _model(result)
    assert item["model"]["subdir"] is None
    assert item["destination"] is None


def test_entry_plan_binds_manifest_and_actual_bundle_without_publishing(world, tmp_path, monkeypatch):
    source, target, model = world
    from vibecomfy.requirements._input import read_workflow
    built, _ = read_workflow(source)
    entry = tmp_path / "entry"
    bundle = entry / "revision/bundle"
    bundle.mkdir(parents=True)
    (bundle / "workflow.py").write_text("raise AssertionError('preview must use already admitted workflow')\n")
    manifest = {"id": "example", "kind": "image", "modes": ["t2i"], "bundle": "revision/bundle",
                "needs": [], "binds": {}, "defaults": {}}
    (entry / "entry.json").write_text(json.dumps(manifest))
    monkeypatch.setattr("vibecomfy.entries.import_as_entry", lambda *a, **k: pytest.fail("preview publication"))
    before = _snapshot(tmp_path)
    first = plan(entry, workflow=built, target=target, add_models=[model])
    assert first["workflow"]["kind"] == "entry"
    assert _snapshot(tmp_path) == before
    manifest["defaults"]["width"] = 256
    (entry / "entry.json").write_text(json.dumps(manifest))
    assert plan(entry, workflow=built, target=target, add_models=[model])["digest"] != first["digest"]


def test_python_and_entry_preview_never_executes_a_confirmed_workflow(world, tmp_path, monkeypatch):
    _, target, _ = world
    source = tmp_path / "workflow.py"
    marker = tmp_path / "SIDE_EFFECT"
    source.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('changed')\n")
    monkeypatch.setattr("vibecomfy.workflow_bundle.load_bundle", lambda *a, **k: pytest.fail("Python execution in preview"))
    before = _snapshot(tmp_path)
    result = plan(source, target=target)
    assert result["requirements"] == result["actions"] == []
    assert result["bytes"]["download"] is None
    assert any(gap["code"] == "workflow_code_not_admitted" and gap["state"] == "unapproved" for gap in result["gaps"])
    assert _snapshot(tmp_path) == before
    assert not marker.exists()


def test_shipped_restore_name_and_legacy_dependencies_are_bound(world, tmp_path, monkeypatch):
    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "FixtureNode", "inputs": {}}}))
    from vibecomfy.node_packs import CustomNodePack, LockEntry, _install
    from vibecomfy.node_packs._lockfile import DeclaredPatch
    locked = LockEntry(name="RegistryAlias", url=REPO, commit=COMMIT,
                       pip_packages=("legacy==1",), patches=(DeclaredPatch("patched.py", "d" * 64),))
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *a, **k: [CustomNodePack("RegistryAlias", REPO, frozenset({"FixtureNode"}))])
    monkeypatch.setattr(_install, "get_known_node_packs", lambda *a, **k: [])
    monkeypatch.setattr(_install, "_batch_restore_entry", lambda *a, **k: locked)
    def evidence(*args, **kwargs):
        assert kwargs == {"requirements_txt": None}
        return {**_source_evidence(), "recipe": {"requirements_txt": None, "pip_no_deps": []}, "packages": []}
    result = plan(source, target=target, source_inspector=evidence)
    item = result["requirements"][0]
    assert item["destination"] == str(Path(target["custom_nodes_root"]) / "RegistryAlias")
    assert item["restore_entry"]["name"] == "RegistryAlias"
    assert item["restore_entry"]["patches"] == [{"path": "patched.py", "sha256": "d" * 64}]
    assert item["packages"][0]["requirement"] == "legacy==1"
    assert item["packages"][0]["origin"] == "reviewed_pip_packages"
    assert "package_resolution_unknown" in {g["code"] for g in result["gaps"]}


def test_node_final_symlink_remains_a_conflict(node_world):
    source, target, ref = node_world
    root = Path(target["custom_nodes_root"])
    actual = root / "real-directory"
    actual.mkdir(parents=True)
    (root / "NodePack").symlink_to(actual, target_is_directory=True)
    result = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence)
    item = result["requirements"][0]
    assert item["destination"] == str(root / "NodePack")
    assert item["observed"]["state"] == "conflict"
    assert item["action"]["kind"] == "manual"


def test_explicit_same_shipped_pin_keeps_installers_legacy_packages(node_world, monkeypatch):
    source, target, ref = node_world
    from vibecomfy.node_packs import LockEntry
    import vibecomfy.node_approvals as authority
    ref = {**ref, "requirements_txt": None, "pip_no_deps": []}
    shipped = LockEntry(name="NodePack", url=REPO, commit=COMMIT, pip_packages=("legacy==1",))
    monkeypatch.setattr(authority, "reviewed_lock_entry", lambda node: shipped)
    def evidence(*args, **kwargs):
        return {**_source_evidence(), "packages": [], "recipe": {"requirements_txt": None, "pip_no_deps": []}}
    result = plan(source, target=target, added_node_refs=[ref], source_inspector=evidence)
    item = result["requirements"][0]
    assert item["approval"]["state"] == "reviewed"
    assert item["packages"][0]["requirement"] == "legacy==1"
    assert item["reviewed_lock_entry"]["pip_packages"] == ["legacy==1"]


@pytest.mark.parametrize("catalog_available", [True, False])
def test_schema_known_custom_class_is_required_on_empty_selected_target(
    world, tmp_path, monkeypatch, catalog_available,
):
    from vibecomfy.node_packs import _defs, _install
    from vibecomfy.requirements._input import read_workflow

    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "SAMAudioTextSeparator", "inputs": {}}}))
    monkeypatch.chdir(tmp_path)
    # This is authoring knowledge only. Nothing is installed in the target.
    (tmp_path / "node_index.json").write_text(json.dumps([{"class_type": "SAMAudioTextSeparator"}]))
    assert _install._known_schema_classes() == {"SAMAudioTextSeparator"}
    built, _ = read_workflow(source)
    assert not built.requirements.custom_nodes and not built.requirements.custom_node_refs
    assert _install.missing_class_types_for_workflow(built) == set()
    # Legacy callers retain their original authoring-schema semantics.
    assert _install.missing_packs_for_workflow(built) == ([], [])
    if not catalog_available:
        monkeypatch.setattr(_defs, "get_known_node_packs", lambda **kwargs: ())
        monkeypatch.setattr(_install, "get_known_node_packs", lambda **kwargs: ())
    before = _snapshot(tmp_path)
    result = plan(source, target=target)
    assert _snapshot(tmp_path) == before
    assert result["inputs"]["add"] == result["inputs"]["added_node_refs"] == []
    if catalog_available:
        node, = [row for row in result["requirements"] if row["kind"] == "node"]
        assert node["source"] == {"repo": "https://github.com/ethanfel/ComfyUI-SAM-Audio.git", "commit": None}
        assert node["destination"] == str(Path(target["custom_nodes_root"]) / "ComfyUI-SAM-Audio")
        assert node["observed"]["state"] == "missing"
        assert node["approval"]["state"] == "unknown"
        assert node["approval"]["consent_code"] is None and "token" not in node["approval"]
        assert any(gap["code"] == "node_identity_unresolved" for gap in result["gaps"])
    else:
        assert any(gap["code"] == "node_class_unresolved" and
                   gap["requirement"] == "SAMAudioTextSeparator" for gap in result["gaps"])


def test_shipped_core_audio_class_needs_no_custom_pack_or_authoring_schema(world, monkeypatch):
    from vibecomfy.node_packs import _install

    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "SaveAudio", "inputs": {}}}))
    evidence = Path(__file__).parents[1] / "vibecomfy/porting/cache/object_info/comfy_core@zz-official-426f5eea.json"
    row = json.loads(evidence.read_text())["SaveAudio"]
    assert row["pack"] == "comfy_core" and row["python_module"] == "comfy_extras.nodes_audio"
    assert row["source_commit"] == "426f5eea52a7ece1dd599fff4cb6cd1f352ddd24"
    monkeypatch.setattr(_install, "_known_schema_classes", lambda: set())
    result = plan(source, target=target)
    assert result["requirements"] == result["actions"] == []
    assert not any(gap["code"] == "node_class_unresolved" for gap in result["gaps"])


def _credential_refusal(call):
    import traceback
    with pytest.raises(ValueError, match="inline credentials") as caught:
        call()
    error = caught.value
    assert "EXAMPLE_SECRET" not in str(error)
    assert "EXAMPLE_SECRET" not in repr(error.args)
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(error))
    assert error.__cause__ is error.__context__ is None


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
@pytest.mark.parametrize("carrier", ["add", "add_models"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_credential_source_refusal_on_normal_and_early_return_paths(
    world, tmp_path, suffix, carrier, unadmitted,
):
    source, target, model = world
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('preview must not execute this file')\n")
    url = "https://example.test/pack.git" + suffix
    supplied = {carrier: [url] if carrier == "add" else [{**model, "url": url}]}
    before_inputs, before_files = copy.deepcopy(supplied), _snapshot(tmp_path)
    _credential_refusal(lambda: plan(source, target=target, **supplied))
    assert supplied == before_inputs
    assert _snapshot(tmp_path) == before_files


@pytest.mark.parametrize("carrier", ["add", "add_models_cli", "added_node_refs", "approvals", "target"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_credential_guard_covers_all_supplied_input_carriers(world, tmp_path, carrier, unadmitted):
    source, target, _ = world
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('not admitted')\n")
    url = "https://user:EXAMPLE_SECRET@example.test/pack.git"
    options = {}
    if carrier == "add":
        options["add"] = [url]
    elif carrier == "add_models_cli":
        options["add_models"] = ["checkpoints/m.bin=" + url + "#" + SHA]
    elif carrier == "added_node_refs":
        options[carrier] = [{"slug": "pack", "source": "git", "url": url, "commit": COMMIT}]
    elif carrier == "approvals":
        options[carrier] = [{"repo": url, "commit": COMMIT}]
    else:
        target = {**target, "facts": {"headers": {"Authorization": "Bearer EXAMPLE_SECRET"}}}
    _credential_refusal(lambda: plan(source, target=target, **options))


@pytest.mark.parametrize("payload", [
    {"url": "https://example.test/asset?token=EXAMPLE_SECRET"},
    {"nested": [{"message": "Fetch https://example.test/asset#access_token=EXAMPLE_SECRET after approval"}]},
    {"https://example.test/asset?api_key=EXAMPLE_SECRET": "source used as a key"},
    {"OPENAI_API_KEY": "EXAMPLE_SECRET"},
    {"headers": {"Authorization": "Bearer EXAMPLE_SECRET"}},
    {"credentials": {"provider": "EXAMPLE_SECRET"}},
    {"detail": "Request failed with Authorization: Bearer EXAMPLE_SECRET"},
])
@pytest.mark.parametrize("carrier", ["json", "admitted-workflow", "entry"])
def test_credential_workflow_data_refuses_before_import_or_semantic_projection(
    world, tmp_path, payload, carrier,
):
    source, target, _ = world
    if carrier == "json":
        source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": payload}}))
    elif carrier == "admitted-workflow":
        from vibecomfy.requirements._input import read_workflow
        source, _ = read_workflow(source)
        # Metadata is inspected even when semantic_projection would omit it.
        source.metadata["export_note"] = copy.deepcopy(payload)
    else:
        source = tmp_path / "entry.json"
        source.write_text(json.dumps({"id": "example", "kind": "image", "modes": ["t2i"],
                                     "bundle": "absent-bundle", "needs": [], "binds": {}, "defaults": payload}))
    before = _snapshot(tmp_path)
    _credential_refusal(lambda: plan(source, target=target))
    assert _snapshot(tmp_path) == before


def test_credential_checks_precede_normalization_and_other_errors(world, tmp_path):
    source, target, model = world
    secret_url = "https://example.test/model?token=EXAMPLE_SECRET"
    for options in (
        {"target": target, "add_models": [{**model, "name": secret_url}]},
        {"target": {**target, "root": str(tmp_path) + "/" + secret_url}},
        {"target": {**target, "capacity_bytes": -1}, "add": [secret_url]},
    ):
        _credential_refusal(lambda: plan(source, **options))
    class SelectedTarget:
        def as_dict(self):
            return {**target, "recipe": {"provider_secret": "EXAMPLE_SECRET"}}
    _credential_refusal(lambda: plan(source, target=SelectedTarget()))


@pytest.mark.parametrize("field", ["pip_no_deps", "source_evidence"])
def test_credential_recipe_and_inspected_dependency_data_are_not_downgraded_to_gaps(node_world, field):
    source, target, ref = node_world
    package = "package @ https://example.test/package.whl?token=EXAMPLE_SECRET"
    evidence = _source_evidence()
    if field == "pip_no_deps":
        ref["pip_no_deps"] = [package]
    else:
        # Even evidence not selected for installation is bound/exported.
        evidence["files"][0]["content"] += "# " + package + "\n"
    _credential_refusal(lambda: plan(source, target=target, added_node_refs=[ref],
                                    source_inspector=lambda *a, **k: evidence))


@pytest.mark.parametrize("field", ["source", "workflow", "gaps"])
def test_credential_digest_boundary_refuses_even_an_already_matching_digest(world, field):
    source, target, model = world
    result = plan(source, target=target, add_models=[model])
    url = "https://example.test/model?token=EXAMPLE_SECRET"
    if field == "source":
        result["requirements"][0]["source"]["url"] = url
    elif field == "workflow":
        result["workflow"]["semantic"]["nodes"][0]["inputs"]["url"] = url
    else:
        result["gaps"].append({"code": "source_unknown", "detail": url})
    body = {key: value for key, value in result.items() if key != "digest"}
    result["digest"] = hashlib.sha256(("vibecomfy.requirements-plan.v1\0" + json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)).encode()).hexdigest()
    _credential_refusal(lambda: plan_digest(result))


@pytest.mark.parametrize("url", [
    "https://example.test/asset", "http://example.test:8080/asset?download=true&x=1",
    "https://example.test/asset?x=1&x=2&name=a%2Fb",
    "https://example.test/asset?tokenizer=public&token_count=12",
    "https://example.test/asset?redirect=https%3A%2F%2Fexample.test%2Fpublic%3Fx%3D1",
])
def test_credential_guard_preserves_supported_nonsecret_model_urls_and_cli_hashes(world, url):
    source, target, model = world
    original = plan(source, target=target, add_models=[{**model, "url": url}])
    assert _model(original)["model"]["url"] == _model(original)["source"]["url"] == url
    assert original["inputs"]["add_models"][0]["url"] == url
    assert plan(source, target=target, add_models=[{**model, "url": url + "-changed"}])["digest"] != original["digest"]
    command = "checkpoints/fixture.safetensors=" + url + "#sha256=" + SHA
    cli = plan(source, target=target, add_models=[command])
    assert _model(cli)["source"]["url"] == url
    assert _model(cli)["source"]["sha256"] == SHA
    assert cli["inputs"]["add_models"] == [command]
    assert json.loads(json.dumps(cli)) == cli
    assert plan_digest(json.loads(json.dumps(cli))) == cli["digest"]


def test_credential_guard_preserves_supported_pinned_node_and_recipe_urls(node_world):
    source, target, ref = node_world
    package = "package @ https://example.test/package.whl?download=true#sha256=" + SHA
    ref["pip_no_deps"] = [package]
    result = plan(source, target=target, add=[REPO + "@" + COMMIT],
                  added_node_refs=[ref], source_inspector=_source_evidence)
    node, = result["requirements"]
    assert node["node"]["repo"] == REPO
    assert node["recipe"]["pip_no_deps"] == [package]
    assert result["inputs"]["add"] == [REPO + "@" + COMMIT]
    assert node["approval"]["record"] == approval_record(node["node"], placement_class="local")
    assert node["approval"]["runtime_grant"] == "not_observed"


def test_credential_guard_does_not_make_unsupported_node_queries_valid(world):
    source, target, _ = world
    url = REPO + "?download=true"
    result = plan(source, target=target, add=[url])
    assert result["inputs"]["add"] == [url]
    assert any(gap["code"] == "source_ref_unresolved" for gap in result["gaps"])


def test_credential_reference_and_bare_fragment_in_gap_metadata_are_preserved(world):
    source, target, _ = world
    result = plan(source, target=target)
    gap = {"code": "source_unknown", "credential_ref": "provider/account-1",
           "detail": "No source selected; https://example.test/docs#token"}
    result["gaps"].append(copy.deepcopy(gap))
    body = {key: value for key, value in result.items() if key != "digest"}
    expected = hashlib.sha256(("vibecomfy.requirements-plan.v1\0" + json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)).encode()).hexdigest()
    assert (plan_digest(result), result["gaps"][-1]) == (expected, gap)


def test_credential_reference_and_opaque_workflow_limit_remain_explicit(world):
    source, target, _ = world
    public = {"tokenizer": "public/tokenizer", "max_tokens": 12, "token_count": 4,
              "signature": "model(inputs)", "credential_ref": "provider/account-1",
              "credential_scope": "model-read", "note": "UNCLASSIFIED_OPAQUE_VALUE",
              "docs": "https://example.test/docs?download=true#weights"}
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": public}}))
    result = plan(source, target=target)
    assert result["workflow"]["semantic"]["nodes"][0]["inputs"] == public
    changed = copy.deepcopy(public)
    changed["credential_ref"] = "provider/account-2"
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": changed}}))
    assert plan(source, target=target)["digest"] != result["digest"]


@pytest.mark.parametrize("carrier", ["invalid-port", "missing-source", "invalid-json", "projection"])
def test_public_plan_errors_never_echo_supplied_opaque_values(world, tmp_path, carrier):
    import traceback
    source, target, model = world
    options = {}
    if carrier == "invalid-port":
        options["add_models"] = [{**model, "url": "https://example.test:EXAMPLE_SECRET/model"}]
    elif carrier == "missing-source":
        source = tmp_path / "EXAMPLE_SECRET.json"
    elif carrier == "invalid-json":
        source.write_bytes(b'{"note": "EXAMPLE_SECRET", invalid}')
    else:
        from vibecomfy.requirements._input import read_workflow
        source, _ = read_workflow(source)
        source.default_variant = "EXAMPLE_SECRET"
    with pytest.raises(ValueError) as caught:
        plan(source, target=target, **options)
    assert "EXAMPLE_SECRET" not in str(caught.value)
    assert "EXAMPLE_SECRET" not in repr(caught.value.args)
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__cause__ is caught.value.__context__ is None


def test_ws2a_roundtrip_digest_field_boundaries_and_detached_inputs(world):
    source, target, model = world
    supplied = copy.deepcopy(model)
    result = plan(source, target=target, add_models=[supplied])
    snapshot = json.loads(json.dumps(result))
    assert result == snapshot
    assert plan_digest(snapshot) == result["digest"]
    for field in ("workflow", "target", "inputs", "requirements", "gaps", "bytes", "actions", "target_observed"):
        changed = copy.deepcopy(snapshot)
        changed[field] = {"changed": True}
        assert plan_digest(changed) != result["digest"]
    supplied["url"] = "https://example.test/changed"
    target["owner"] = "human"
    assert result == snapshot
    result["requirements"].clear()
    assert snapshot["requirements"]


def test_ws2a_recipe_order_and_multiplicity_keep_p56_identity(node_world):
    source, target, ref = node_world
    ref["pip_no_deps"] = ["z-last==2", "a-first==1", "z-last==2"]
    first = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence)
    node, = first["requirements"]
    assert node["recipe"]["pip_no_deps"] == ref["pip_no_deps"]
    original_approval = node["approval"]["record"]
    for packages in (["a-first==1", "z-last==2", "z-last==2"], ["z-last==2", "a-first==1"]):
        changed = plan(source, target=target, added_node_refs=[{**ref, "pip_no_deps": packages}],
                       approvals=[original_approval], source_inspector=_source_evidence)
        assert changed["digest"] != first["digest"]
        assert changed["requirements"][0]["approval"]["state"] == "needs_approval"
        assert changed["requirements"][0]["approval"]["runtime_grant"] == "not_observed"


@pytest.mark.parametrize("change", [{"sha256": "2" * 64}, {"size_bytes": 8}, {"hf_revision": "c" * 40}])
def test_ws2a_same_model_source_incompatible_pins_stay_visible_and_blocked(world, change):
    source, target, model = world
    # A revision conflict needs two concrete claims; omission is unknown.
    if "hf_revision" in change:
        model = {**model, "hf_revision": "b" * 40}
    rows = [model, {**model, "name": "other.bin", **change}]
    for ordered in (rows, list(reversed(rows))):
        result = plan(source, target=target, add_models=ordered)
        assert len(result["requirements"]) == 2
        assert any(gap["code"] == "conflicting_model_source" and gap["state"] == "blocked" for gap in result["gaps"])


def test_ws2a_duplicate_and_distinct_model_destinations_preserve_producer_semantics(world):
    source, target, model = world
    single = plan(source, target=target, add_models=[model])
    duplicate = plan(source, target=target, add_models=[model, model])
    assert len(duplicate["requirements"]) == 1
    assert duplicate["inputs"]["add_models"] == [model, model]
    assert duplicate["digest"] != single["digest"]
    distinct = plan(source, target=target, add_models=[model, {**model, "name": "other.bin"}])
    assert len(distinct["requirements"]) == 2
    assert distinct["bytes"]["download"] == 2 * len(PAYLOAD)
    assert not any(gap["code"].startswith("conflicting_") for gap in distinct["gaps"])


def test_ws2a_model_file_ancestor_and_cross_root_collisions_are_blocked(world):
    source, target, model = world
    for changed, selected in (
        ({**model, "name": model["name"] + "/child"}, target),
        ({**model, "name": "embedded.bin", "subdir": "aux", "target_path": "custom_nodes/checkpoints/" + model["name"]},
         {**target, "models_root": target["custom_nodes_root"]}),
    ):
        result = plan(source, target=selected, add_models=[model, changed])
        assert len(result["requirements"]) == 2
        assert any(gap["code"] == "conflicting_destination" and gap["state"] == "blocked" for gap in result["gaps"])


def test_ws2a_missing_target_paths_remain_unknown_without_host_defaults(world, monkeypatch):
    source, _, model = world
    monkeypatch.setenv("COMFYUI_PATH", "/not/the/selected/target")
    monkeypatch.setenv("VIBECOMFY_MODELS_DIR", "/not/the/selected/models")
    result = plan(source, target={"placement_class": "local"}, add_models=[model])
    assert result["target"] == {"placement_class": "local"}
    assert _model(result)["destination"] is None
    assert _model(result)["action"]["kind"] == "manual"
    assert {"target_root_unknown", "target_python_unknown", "model_destination_unknown"} <= {gap["code"] for gap in result["gaps"]}
    assert "/not/the/selected" not in json.dumps(result)
    with pytest.raises(ValueError):
        plan(source, target=None)


@pytest.mark.parametrize("boundary,code", [
    ("vibecomfy.custom_node_refs.apply_added_node_refs", "conflicting_node_refs"),
    ("vibecomfy.fetch._authorized_destination", "model_destination_invalid"),
])
def test_public_plan_error_gaps_do_not_export_raw_validator_diagnostics(world, monkeypatch, boundary, code):
    source, target, model = world
    def private_failure(*args, **kwargs):
        raise ValueError("private diagnostic EXAMPLE_SECRET")
    monkeypatch.setattr(boundary, private_failure)
    result = plan(source, target=target, add_models=[model])
    assert any(gap["code"] == code and gap["state"] == "blocked" for gap in result["gaps"])
    assert "EXAMPLE_SECRET" not in json.dumps(result)


@pytest.mark.parametrize("suffix", [
    "?token=EXAMPLE_SECRET", "#access_token=EXAMPLE_SECRET",
    "?redirect=https%3A%2F%2Fexample.test%2Fbooks%2FO%27Reilly%3Ftoken%3DEXAMPLE_SECRET",
])
@pytest.mark.parametrize("carrier", ["record", "cli", "add"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_hold_r2_complete_apostrophe_urls_refuse_credentials(world, tmp_path, suffix, carrier, unadmitted):
    source, target, model = world
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    url = "https://example.test/books/O'Reilly.bin" + suffix
    options = ({"add": [url]} if carrier == "add" else
               {"add_models": [{**model, "url": url}] if carrier == "record" else
                ["checkpoints/fixture.safetensors=" + url + "#sha256=" + SHA]})
    before = _snapshot(tmp_path)
    _credential_refusal(lambda: plan(source, target=target, **options))
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("carrier", ["record", "cli"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_hold_r2_benign_apostrophe_url_identity_is_preserved(world, tmp_path, carrier, unadmitted):
    source, target, model = world
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    url = "https://example.test/books/O'Reilly.bin?download=true&name=a%2Fb"
    declarations = [{**model, "url": url}] if carrier == "record" else [
        "checkpoints/fixture.safetensors=" + url + "#sha256=" + SHA]
    result = plan(source, target=target, add_models=declarations)
    assert result["inputs"]["add_models"] == declarations
    assert result["digest"] == plan_digest(result)
    if unadmitted:
        assert result["requirements"] == result["actions"] == []
        assert any(gap["code"] == "workflow_code_not_admitted" for gap in result["gaps"])
    else:
        assert _model(result)["source"]["url"] == url


@pytest.mark.parametrize("path", [
    ("requirements", 0, "source", "url"), ("target", "endpoint"),
    ("inputs", "add_models"), ("inputs", "add"),
])
def test_hold_r2_digest_checks_complete_structured_source_values(world, path):
    source, target, model = world
    result = plan(source, target=target, add_models=[model])
    url = "https://example.test/books/O'Reilly.bin?token=EXAMPLE_SECRET"
    parent = result
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = (["checkpoints/m.bin=" + url + "#" + SHA] if path[-1] == "add_models"
                       else [url] if path[-1] == "add" else url)
    _credential_refusal(lambda: plan_digest(result))


def test_hold_r2_json_file_refuses_another_files_supplied_ir(world, tmp_path):
    from vibecomfy.requirements._input import read_workflow
    source, target, _ = world
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple",
                                      "inputs": {"ckpt_name": "other.safetensors"}}}))
    built, _ = read_workflow(other)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError):
        plan(source, target=target, workflow=built)
    selected = plan(source, target=target)
    assert _model(selected)["model"]["name"] == "fixture.safetensors"
    assert selected["workflow"]["members"][0]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert _snapshot(tmp_path) == before
    # The separately admitted Python route remains available and does not execute.
    python_source = tmp_path / "workflow.py"
    python_source.write_text("raise AssertionError('Python must not execute')\n")
    admitted = plan(python_source, target=target, workflow=built)
    assert _model(admitted)["model"]["name"] == "other.safetensors"
    assert admitted["workflow"]["members"][0]["sha256"] == hashlib.sha256(python_source.read_bytes()).hexdigest()


def test_hold_r2_supplied_ir_cannot_skip_raw_json_credential_check(world):
    from vibecomfy.requirements._input import read_workflow
    source, target, _ = world
    built, _ = read_workflow(source)
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": {
        "url": "https://example.test/books/O'Reilly.bin?token=EXAMPLE_SECRET"}}}))
    _credential_refusal(lambda: plan(source, target=target, workflow=built))


@pytest.mark.parametrize("spelling", ["manifest", "directory", "entry-id"])
@pytest.mark.parametrize("admitted", [False, True], ids=["unadmitted", "admitted"])
def test_hold_r2_entry_publication_binds_one_captured_manifest(world, tmp_path, monkeypatch, spelling, admitted):
    from vibecomfy.requirements._input import read_workflow
    source, target, _ = world
    built, _ = read_workflow(source)
    entry_dir = tmp_path / "entries" / "example"
    entry_dir.mkdir(parents=True)
    manifest_path = entry_dir / "entry.json"
    manifests, members = {}, {}
    for name in ("a", "b"):
        bundle = entry_dir / ("revision-" + name) / "bundle"
        bundle.mkdir(parents=True)
        payload = "raise AssertionError('Python revision " + name + " must not execute')\n"
        companion = json.dumps({"revision": name})
        (bundle / "workflow.py").write_text(payload)
        (bundle / "workflow.vibe.json").write_text(companion)
        manifest = {"id": "example", "kind": "image", "modes": ["t2i"],
                    "bundle": "revision-" + name + "/bundle", "needs": [], "binds": {},
                    "defaults": {"revision": name}}
        manifests[name] = (manifest, json.dumps(manifest).encode())
        members[name] = {"workflow.py": payload.encode(), "workflow.vibe.json": companion.encode()}
    manifest_path.write_bytes(manifests["a"][1])
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(entry_dir.parent))
    selected = {"manifest": manifest_path, "directory": entry_dir, "entry-id": "example"}[spelling]
    before = _snapshot(tmp_path)
    original_read = Path.read_bytes
    captured = []
    def publish_after_capture(path):
        payload = original_read(path)
        if path == manifest_path:
            captured.append(payload)
            manifest_path.write_bytes(manifests["b"][1])
        return payload
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", publish_after_capture)
        result = plan(selected, target=target, **({"workflow": built} if admitted else {}))
    assert captured == [manifests["a"][1]]
    assert manifest_path.read_bytes() == manifests["b"][1], "publication witness did not run"
    binding = result["workflow"]
    expected_entry = {**manifests["a"][0], "bundle": str(entry_dir / "revision-a/bundle")}
    assert binding["entry"] == expected_entry
    expected_members = {"entry.json": manifests["a"][1], **members["a"]}
    assert binding["members"] == [
        {"name": name, "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)}
        for name, payload in expected_members.items()]
    assert (binding["semantic"] is not None) == admitted
    if not admitted:
        assert result["requirements"] == result["actions"] == []
        assert any(gap["code"] == "workflow_code_not_admitted" for gap in result["gaps"])
    after = _snapshot(tmp_path)
    before.pop(str(manifest_path.relative_to(tmp_path)))
    after.pop(str(manifest_path.relative_to(tmp_path)))
    assert after == before


@pytest.mark.parametrize("reverse", [False, True])
def test_hold_r2_known_record_and_unknown_size_cli_are_compatible(world, reverse):
    _, target, _ = world
    fixtures = Path(__file__).parent / "fixtures" / "requirements"
    source = fixtures / "local.workflow.api.json"
    model = json.loads((fixtures / "local.model.json").read_text())
    cli = "checkpoints/second.safetensors=" + model["url"] + "#sha256=" + model["sha256"]
    declarations = [model, cli]
    result = plan(source, target=target, add_models=list(reversed(declarations)) if reverse else declarations)
    assert len(result["requirements"]) == 2
    by_name = {row["model"]["name"]: row for row in result["requirements"]}
    assert by_name[model["name"]]["size_bytes"] == 36
    assert by_name["second.safetensors"]["size_bytes"] is None
    assert not any(gap["code"] == "conflicting_model_source" for gap in result["gaps"])
    assert result["bytes"]["known_download"] == 36
    assert result["bytes"]["download"] is None
    assert result["bytes"]["unknown"] == [by_name["second.safetensors"]["id"]]
    assert result["inputs"]["add_models"] == (list(reversed(declarations)) if reverse else declarations)


@pytest.mark.parametrize("field,known", [
    ("sha256", SHA), ("size_bytes", 0), ("revision", "b" * 40), ("hf_revision", "b" * 40),
])
def test_hold_r2_unknown_model_facts_do_not_contradict_concrete_values(world, field, known):
    source, target, model = world
    declarations = [{**model, field: known}, {**model, "name": "second.safetensors", field: None}]
    result = plan(source, target=target, add_models=declarations)
    assert len(result["requirements"]) == 2
    by_name = {row["model"]["name"]: row["model"] for row in result["requirements"]}
    assert by_name[model["name"]][field] == known
    assert by_name["second.safetensors"][field] is None
    assert not any(gap["code"] == "conflicting_model_source" for gap in result["gaps"])


@pytest.mark.parametrize("field,first,second", [
    ("sha256", "a" * 64, "b" * 64), ("size_bytes", 0, 1),
    ("revision", "a" * 40, "b" * 40), ("hf_revision", "a" * 40, "b" * 40),
])
def test_hold_r2_unknown_model_row_cannot_hide_two_concrete_conflicts(world, field, first, second):
    from itertools import permutations
    source, target, model = world
    rows = [{**model, field: None}, {**model, "name": "second.safetensors", field: first},
            {**model, "name": "third.safetensors", field: second}]
    for declarations in permutations(rows):
        result = plan(source, target=target, add_models=declarations)
        assert len(result["requirements"]) == 3
        assert any(gap["code"] == "conflicting_model_source" and gap["state"] == "blocked"
                   for gap in result["gaps"])


@pytest.mark.parametrize("failure", [ImportError, RuntimeError, AssertionError])
def test_hold_r2_current_public_error_tradeoff_is_value_free(world, monkeypatch, failure):
    source, target, _ = world
    def fail(*args, **kwargs):
        raise failure("private diagnostic EXAMPLE_SECRET")
    monkeypatch.setattr("vibecomfy.requirements._input.read_workflow", fail)
    with pytest.raises(ValueError) as caught:
        plan(source, target=target)
    assert caught.value.args == ("requirements plan could not be produced from the supplied data",)
    assert caught.value.__cause__ is caught.value.__context__ is None


@pytest.mark.parametrize("prompt", [
    "Connect to 'http://127.0.0.1:8188' to see progress.",
    'Connect to "http://127.0.0.1:8188" to see progress.',
    "Connect to http://127.0.0.1:8188 to see progress.",
    "Connect to 'http://127.0.0.1:8188', then continue.",
    "Connect to 'http://[::1]:8188' to see progress.",
    "Read 'https://example.test/books/O'Reilly.bin?download=true&name=a%2Fb' for details.",
    "Read 'https://example.test/docs?source=http%3A%2F%2F127.0.0.1%3A8188' for details.",
], ids=["single-quoted-endpoint", "double-quoted-control", "unquoted-control",
        "quote-with-punctuation", "quoted-ipv6", "apostrophe-path", "nested-endpoint"])
def test_quoted_prose_public_json_file_preserves_prompt_and_binding(world, tmp_path, monkeypatch, prompt):
    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt}}}))
    payload = source.read_bytes()
    before = _snapshot(tmp_path)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("prose URL must not be contacted"))
    result = plan(source, target=target)
    node, = result["workflow"]["semantic"]["nodes"]
    assert node["class_type"] == "CLIPTextEncode"
    assert node["inputs"]["text"] == prompt
    assert result["workflow"]["members"] == [
        {"name": "workflow.json", "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)}]
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("quote", ["'", '"', ""], ids=["single-quoted", "double-quoted", "unquoted"])
@pytest.mark.parametrize("url", [
    "http://reader:EXAMPLE_SECRET@127.0.0.1:8188",
    "http://127.0.0.1:8188?token=EXAMPLE_SECRET",
    "http://127.0.0.1:8188#access_token=EXAMPLE_SECRET",
    "https://example.test/books/O'Reilly.bin?token=EXAMPLE_SECRET",
    "https://example.test/docs?redirect=http%3A%2F%2Freader%3AEXAMPLE_SECRET%40127.0.0.1%3A8188",
], ids=["userinfo", "query", "fragment", "apostrophe-path", "nested-userinfo"])
def test_quoted_prose_credentials_refuse_before_public_file_or_digest_export(world, tmp_path, quote, url):
    source, target, _ = world
    source.write_text(json.dumps({"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "Public prompt"}}}))
    clean = plan(source, target=target)
    prompt = "Connect to " + quote + url + quote + " to see progress."
    source.write_text(json.dumps({"1": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt}}}))
    before = _snapshot(tmp_path)
    _credential_refusal(lambda: plan(source, target=target))
    clean["workflow"]["semantic"]["nodes"][0]["inputs"]["text"] = prompt
    _credential_refusal(lambda: plan_digest(clean))
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("carrier", ["endpoint", "record", "cli"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_quoted_prose_does_not_relax_structured_url_ports(world, tmp_path, carrier, unadmitted):
    source, target, model = world
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    # This apostrophe is inside a complete declared URL, not surrounding prose.
    url = "http://127.0.0.1:8188'"
    options = {}
    if carrier == "endpoint":
        target = {**target, "endpoint": url}
    elif carrier == "record":
        options["add_models"] = [{**model, "url": url}]
    else:
        options["add_models"] = ["checkpoints/m.bin=" + url + "#sha256=" + SHA]
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target=target, **options)
    assert caught.value.args == ("requirements plan could not be produced from the supplied data",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port,valid", [("443", True), ("65535", True), ("70000", False), ("not-a-port", False)])
@pytest.mark.parametrize("form", ["named-wheel", "bare-wheel", "pinned-vcs"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_package_reference_ports_in_recipe_preserve_valid_or_refuse_invalid(node_world, tmp_path, monkeypatch,
                                                                         port, valid, form, unadmitted):
    source, target, ref = node_world
    url = "https://example.test:" + port + "/sample-1-py3-none-any.whl#sha256=" + SHA
    declaration = ("sample @ " + url if form == "named-wheel" else url if form == "bare-wheel" else
                   "sample @ git+https://example.test:" + port + "/sample.git@" + "f" * 40)
    declarations = [declaration, declaration]  # Recipe multiplicity stays bound.
    ref = {**ref, "requirements_txt": None, "pip_no_deps": declarations}
    calls = []
    def evidence(*args, **kwargs):
        calls.append((args, kwargs))
        return {**_source_evidence(*args, **kwargs), "packages": [],
                "recipe": {"requirements_txt": None, "pip_no_deps": []}}
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    if valid:
        result = plan(source, target=target, added_node_refs=[ref], source_inspector=evidence)
        assert result["inputs"]["added_node_refs"] == [ref]
        assert result["digest"] == plan_digest(json.loads(json.dumps(result)))
        if unadmitted:
            assert result["requirements"] == result["actions"] == []
            assert not calls
        else:
            node, = result["requirements"]
            assert node["recipe"]["pip_no_deps"] == declarations
            assert [row["requirement"] for row in node["packages"]] == declarations
            assert all(row["immutable"] and row["origin"] == "pip_no_deps" for row in node["packages"])
            assert "package_resolution_unknown" not in {gap["code"] for gap in result["gaps"]}
            assert node["approval"]["record"] == approval_record(node["node"], placement_class="local")
            assert node["approval"]["runtime_grant"] == "not_observed"
    else:
        with pytest.raises(ValueError) as caught:
            plan(source, target=target, added_node_refs=[ref], source_inspector=evidence)
        assert caught.value.args == ("requirements plan could not be produced from the supplied data",)
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert not calls, "invalid recipe must refuse before source inspection"
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port", ["70000", "not-a-port"])
@pytest.mark.parametrize("carrier", ["userinfo", "query"])
def test_package_reference_ports_do_not_hide_recipe_credentials(node_world, port, carrier):
    source, target, ref = node_world
    url = ("https://reader:EXAMPLE_SECRET@example.test:" + port + "/sample.whl" if carrier == "userinfo" else
           "https://example.test:" + port + "/sample.whl?token=EXAMPLE_SECRET")
    ref = {**ref, "pip_no_deps": ["sample @ " + url + "#sha256=" + SHA]}
    _credential_refusal(lambda: plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence))


def test_package_reference_ports_leave_workflow_prose_and_requirement_markers_unchanged(node_world):
    source, target, ref = node_world
    prompt = "Explain sample @ https://example.test:70000/sample.whl and 'http://127.0.0.1:8188'."
    supplied = {"text": prompt, "pip_no_deps": [prompt], "packages": [prompt]}
    source.write_text(json.dumps({"1": {"class_type": "FixtureNode", "inputs": supplied}}))
    marker = "sample ; platform_release == 'http://127.0.0.1:8188'"
    ref = {**ref, "requirements_txt": None, "pip_no_deps": [marker]}
    result = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence)
    assert result["workflow"]["semantic"]["nodes"][0]["inputs"] == supplied
    assert result["requirements"][0]["recipe"]["pip_no_deps"] == [marker]
    assert result["requirements"][0]["packages"][-1]["requirement"] == marker
    assert result["requirements"][0]["packages"][-1]["immutable"] is False
    assert plan_digest(result) == result["digest"]


@pytest.mark.parametrize("port,valid", [("443", True), ("70000", False), ("not-a-port", False)])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_package_line_options_inside_quoted_recipe_markers_are_not_options(node_world, tmp_path,
                                                                         port, valid, unadmitted):
    source, target, ref = node_world
    declaration = ("sample @ https://example.test:" + port + "/O'Reilly.whl#sha256=" + SHA
                   + " ; platform_release != 'public --flag=http://127.0.0.1:8188'")
    ref = {**ref, "requirements_txt": None, "pip_no_deps": [declaration]}
    calls = []
    def evidence(*args, **kwargs):
        calls.append((args, kwargs))
        return {**_source_evidence(*args, **kwargs), "packages": []}
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    before = _snapshot(tmp_path)
    if valid:
        result = plan(source, target=target, added_node_refs=[ref], source_inspector=evidence)
        assert result["inputs"]["added_node_refs"] == [ref]
        assert result["digest"] == plan_digest(result)
        if unadmitted:
            assert result["requirements"] == result["actions"] == []
            assert not calls
        else:
            node, = result["requirements"]
            assert node["recipe"]["pip_no_deps"] == [declaration]
            assert node["packages"][0]["requirement"] == declaration
            assert node["approval"]["record"] == approval_record(node["node"], placement_class="local")
    else:
        with pytest.raises(ValueError) as caught:
            plan(source, target=target, added_node_refs=[ref], source_inspector=evidence)
        assert caught.value.args == ("requirements plan could not be produced from the supplied data",)
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert not calls
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port", ["443", "70000"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "bare"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_package_identity_unsupported_recipe_refuses_before_either_return(node_world, tmp_path,
                                                                         port, named, unadmitted):
    source, target, ref = node_world
    declaration = (("sample @ " if named else "") + "https://example.test:" + port
                   + "/sample.whl#sha256=" + SHA + " ; python_version => '3.11'")
    ref = {**ref, "requirements_txt": None, "pip_no_deps": [declaration]}
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    calls = []
    def evidence(*args, **kwargs):
        calls.append((args, kwargs))
        return _source_evidence(*args, **kwargs)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target=target, added_node_refs=[ref], source_inspector=evidence)
    assert caught.value.args == ("requirements plan could not be produced from the supplied data",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert not calls
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("metadata", [
    "git+https://example.test/other.git@" + "b" * 40 + " metadata",
    "https://example.test/other.whl#sha256=" + "b" * 64 + " metadata",
], ids=["marker-commit", "marker-hash"])
@pytest.mark.parametrize("unadmitted", [False, True], ids=["json", "unadmitted-python"])
def test_package_identity_recipe_metadata_keeps_bytes_digest_and_consent(node_world, tmp_path,
                                                                       metadata, unadmitted):
    source, target, ref = node_world
    declaration = "sample>=1 ; platform_release != '" + metadata + "'"
    ref = {**ref, "requirements_txt": None, "pip_no_deps": [declaration, declaration]}
    if unadmitted:
        source = tmp_path / "workflow.py"
        source.write_text("raise AssertionError('Python must not execute')\n")
    before = _snapshot(tmp_path)
    result = plan(source, target=target, added_node_refs=[ref],
                  source_inspector=lambda *a, **k: {**_source_evidence(*a, **k), "packages": []})
    assert result["inputs"]["added_node_refs"] == [ref]
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    if unadmitted:
        assert result["requirements"] == result["actions"] == []
    else:
        node, = result["requirements"]
        assert node["recipe"]["pip_no_deps"] == [declaration, declaration]
        assert len(node["packages"]) == 2
        assert all(row["requirement"] == declaration and row["immutable"] is False
                   and row["sha256"] is None and row["commit"] is None for row in node["packages"])
        assert "package_resolution_unknown" in {gap["code"] for gap in result["gaps"]}
        assert node["approval"]["record"] == approval_record(node["node"], placement_class="local")
        assert node["approval"]["runtime_grant"] == "not_observed"
    assert _snapshot(tmp_path) == before


def test_rs1_2_disagreeing_source_selection_fails_closed(node_world):
    source, target, ref = node_world
    # Deliberately return stale root-file evidence for an explicit pip-only
    # recipe; the public producer must not disclose the excluded dependency.
    del ref["requirements_txt"]
    ref["pip_no_deps"] = ["extra==2"]
    result = plan(source, target=target, added_node_refs=[ref], source_inspector=_source_evidence)
    node, = result["requirements"]
    assert node["recipe"] == {"requirements_txt": None, "pip_no_deps": ["extra==2"]}
    assert node["source_tree"] is None
    assert [(row["origin"], row["requirement"]) for row in node["packages"]] == [
        ("pip_no_deps", "extra==2")]
    assert node["approval"]["record"] == approval_record(node["node"], placement_class="local")
    assert node["action"]["kind"] == "manual"
    assert any(gap["code"] == "source_tree_unavailable" and gap["state"] == "blocked"
               and gap["requirement"] == node["id"] for gap in result["gaps"])


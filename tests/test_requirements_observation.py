"""Requirements observations use actual files and Git without repairing targets."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess

import pytest

from vibecomfy.requirements import _observe as observe


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file() and not path.is_symlink()}


def git(directory: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}",
                           "-C", str(directory), *arguments], check=True, capture_output=True,
                          text=True, timeout=15, env=observe._git_environment()).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    path = tmp_path / "custom_nodes" / "Fixture.Pack"
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "fixture@example.test")
    git(path, "config", "user.name", "Fixture")
    git(path, "remote", "add", "origin", "https://example.test/Fixture.Pack.git")
    (path / "node.py").write_text("# data-only fixture, never imported\n", encoding="utf-8")
    git(path, "add", "node.py")
    git(path, "commit", "-qm", "fixture source")
    return path, "https://example.test/Fixture.Pack.git", git(path, "rev-parse", "HEAD")


def test_target_copy_preserves_selected_fields_and_does_not_invent_subroots(tmp_path):
    root = tmp_path / "engine"
    target = {"placement_class": "local", "owner": "astrid", "root": str(root),
              "python": None, "facts": {"receipt": "exact-receipt"},
              "recipe": {"packages": ["a==1", "b==2"]}, "capacity_bytes": None}
    before = copy.deepcopy(target)
    normalized = observe.normalize_target(target)
    assert normalized == before
    assert not root.exists()
    assert all(key not in normalized for key in ("comfyui_root", "models_root", "custom_nodes_root"))
    normalized["recipe"]["packages"].reverse()
    assert target == before


def test_target_as_dict_and_explicit_null_roots_are_retained():
    class Selected:
        def as_dict(self):
            return {"placement_class": "attached", "root": None, "python": None,
                    "comfyui_root": None, "models_root": None, "custom_nodes_root": None}
    assert observe.normalize_target(Selected()) == Selected().as_dict()


def test_python_final_symlink_keeps_the_selected_environment(tmp_path):
    real_python = tmp_path / "system-python"
    real_python.write_bytes(b"not executed")
    environment = tmp_path / "venv" / "bin"
    environment.mkdir(parents=True)
    python = environment / "python"
    python.symlink_to(real_python)
    alias = tmp_path / "bin-alias"
    alias.symlink_to(environment, target_is_directory=True)
    normalized = observe.normalize_target({"placement_class": "local", "root": str(alias),
                                          "python": str(alias / "python")})
    assert normalized["root"] == str(environment)
    assert normalized["python"] == str(python)
    assert normalized["python"] != str(real_python)
    assert python.is_symlink()


@pytest.mark.parametrize("field", ["root", "python", "comfyui_root", "models_root", "custom_nodes_root"])
@pytest.mark.parametrize("value", ["relative", " /absolute", "/absolute\n", "", 123])
def test_target_refuses_invalid_explicit_paths(field, value):
    with pytest.raises(ValueError, match="absolute path"):
        observe.normalize_target({"placement_class": "local", field: value})


@pytest.mark.parametrize("target", [{}, {"placement_class": "managed"},
                                  {"placement_class": "local", "capacity": float("nan")}])
def test_target_needs_explicit_placement_and_finite_json(target):
    with pytest.raises(ValueError):
        observe.normalize_target(target)


def test_remote_paths_are_not_resolved_against_this_machine():
    target = {"placement_class": "runpod", "location": "remote", "root": "/remote/engine",
              "python": "/remote/engine/venv/bin/python", "models_root": None}
    assert observe.normalize_target(target) == target
    windows = {"placement_class": "attached", "location": "remote", "root": "C:\\ComfyUI"}
    assert observe.normalize_target(windows) == windows


def test_actual_model_bytes_match_or_conflict_without_writes(tmp_path):
    path = tmp_path / "model.bin"
    body = b"actual model fixture\0\xff"
    path.write_bytes(body)
    before = tree_bytes(tmp_path)
    first = observe.observe_model(str(path), digest(body), len(body))
    assert first == {"state": "present", "size_bytes": len(body), "sha256": digest(body)}
    assert observe.observe_model(str(path), None, None) == first
    assert observe.observe_model(str(path), "0" * 64, len(body))["reason"] == "hash_mismatch"
    assert observe.observe_model(str(path), digest(body), len(body) + 1)["reason"] == "size_mismatch"
    assert tree_bytes(tmp_path) == before


def test_missing_unknown_and_zero_byte_models_are_distinct(tmp_path):
    assert observe.observe_model(str(tmp_path / "absent"), None, None)["state"] == "missing"
    assert observe.observe_model(None, None, None)["state"] == "unknown"
    assert observe.observe_model(str(tmp_path / "remote"), None, None, local=False)["state"] == "unknown"
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    assert observe.observe_model(str(empty), digest(b""), 0) == {
        "state": "present", "size_bytes": 0, "sha256": digest(b"")}


def test_model_permission_failure_is_unknown_not_missing(tmp_path, monkeypatch):
    path = tmp_path / "unreadable.bin"
    path.write_bytes(b"unchanged")
    original = os.open
    def denied(file, *args, **kwargs):
        if Path(file) == path:
            raise PermissionError("fixture denied")
        return original(file, *args, **kwargs)
    monkeypatch.setattr(observe.os, "open", denied)
    result = observe.observe_model(str(path), None, None)
    assert result["state"] == "unknown" and result["sha256"] is None
    assert path.read_bytes() == b"unchanged"


def test_model_final_symlink_is_not_read(tmp_path, monkeypatch):
    actual = tmp_path / "outside.bin"
    actual.write_bytes(b"do not read through alias")
    alias = tmp_path / "model.bin"
    alias.symlink_to(actual)
    monkeypatch.setattr(observe, "_read_file", lambda *a, **k: pytest.fail("read a symlink"))
    assert observe.observe_model(str(alias), None, None)["state"] == "conflict"


def test_model_hashing_has_a_bounded_timeout(tmp_path, monkeypatch):
    path = tmp_path / "model.bin"
    path.write_bytes(b"untouched")
    monkeypatch.setattr(observe, "_TIMEOUT_SECONDS", 0)
    assert observe.observe_model(str(path), None, None)["state"] == "timeout"
    assert path.read_bytes() == b"untouched"


def test_actual_git_checkout_observation_is_stable_without_index_writes(checkout):
    path, repo, commit = checkout
    before = tree_bytes(path.parent)
    index_mtime = (path / ".git" / "index").stat().st_mtime_ns
    first = observe.observe_node(str(path), repo=repo, commit=commit)
    assert first["state"] == "present"
    assert (first["repo"], first["commit"], first["dirty"]) == (repo, commit, False)
    assert first["changes"] == [] and first["sentinel"]["state"] == "absent"
    assert observe.observe_node(str(path), repo=repo, commit=commit) == first
    assert tree_bytes(path.parent) == before
    assert (path / ".git" / "index").stat().st_mtime_ns == index_mtime


def test_actual_dirty_or_different_source_checkout_is_a_conflict(checkout):
    path, repo, commit = checkout
    assert observe.observe_node(str(path), repo=repo, commit="0" * 40)["reason"] == "commit_mismatch"
    git(path, "remote", "set-url", "origin", "https://example.test/other.git")
    assert observe.observe_node(str(path), repo=repo, commit=commit)["reason"] == "repository_mismatch"
    git(path, "remote", "set-url", "origin", repo)
    (path / "node.py").write_text("# changed local work\n", encoding="utf-8")
    result = observe.observe_node(str(path), repo=repo, commit=commit)
    assert result["reason"] == "dirty_checkout" and result["dirty"] is True
    assert result["changes"] == [" M node.py"]


@pytest.mark.parametrize("payload", [b"{malformed", json.dumps({"complete": False, "pid": 999999999,
    "hostname": "old-host", "timestamp": 0, "phase": "clone"}).encode(),
    json.dumps({"complete": True}).encode()])
def test_stale_malformed_and_complete_sentinels_are_retained(checkout, payload, monkeypatch):
    path, repo, commit = checkout
    marker = path.parent / ".vibecomfy-install-state" / "Fixture.Pack.json"
    marker.parent.mkdir()
    marker.write_bytes(payload)
    before = tree_bytes(path.parent)
    monkeypatch.setattr(observe.subprocess, "run", lambda *a, **k: pytest.fail("sentinel reached Git"))
    result = observe.observe_node(str(path), repo=repo, commit=commit)
    assert result["state"] == "incomplete"
    assert result["sentinel"]["state"] == "present"
    assert result["sentinel"]["sha256"] == digest(payload)
    assert "timestamp" not in result["sentinel"]
    assert tree_bytes(path.parent) == before


def test_node_absence_and_permission_failure_are_distinct(tmp_path, monkeypatch):
    path = tmp_path / "pack"
    assert observe.observe_node(str(path), repo="https://example.test/pack", commit="a" * 40)["state"] == "missing"
    path.mkdir()
    original = Path.lstat
    def denied(self, *args, **kwargs):
        if self == path:
            raise PermissionError("fixture denied")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", denied)
    assert observe.observe_node(str(path), repo="https://example.test/pack", commit="a" * 40)["state"] == "unknown"


def test_node_git_timeout_is_explicit_and_never_repaired(checkout, monkeypatch):
    path, repo, commit = checkout
    before = tree_bytes(path.parent)
    def timeout(args, **kwargs):
        assert "--no-optional-locks" in args and kwargs["timeout"] <= 15
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    monkeypatch.setattr(observe.subprocess, "run", timeout)
    assert observe.observe_node(str(path), repo=repo, commit=commit)["state"] == "timeout"
    assert tree_bytes(path.parent) == before


def test_ambient_git_worktree_cannot_redirect_observation(checkout, tmp_path, monkeypatch):
    path, repo, commit = checkout
    other = tmp_path / "unrelated"
    other.mkdir()
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_DIR", str(other))
    assert observe.observe_node(str(path), repo=repo, commit=commit)["state"] == "present"


@pytest.mark.parametrize("filter_kind,included", [("clean", False), ("process", True)])
def test_configured_git_filters_are_never_executed(checkout, tmp_path, filter_kind, included):
    path, repo, _ = checkout
    # Track the attribute before configuring a filter so fixture preparation
    # cannot execute it either. Only status on the changed file could run it.
    (path / ".gitattributes").write_text("node.py filter=fixture\n", encoding="utf-8")
    git(path, "add", ".gitattributes")
    git(path, "commit", "-qm", "declare tracked filter attribute")
    commit = git(path, "rev-parse", "HEAD")
    marker = tmp_path / "FILTER_EXECUTED"
    command = f"printf invoked > {shlex.quote(str(marker))}; " + ("cat" if filter_kind == "clean" else "exit 1")
    if included:
        config = path / ".git" / "filters.conf"
        git(path, "config", "--file", str(config), f"filter.fixture.{filter_kind}", command)
        git(path, "config", "include.path", "filters.conf")
    else:
        git(path, "config", f"filter.fixture.{filter_kind}", command)
    tracked = path / "node.py"
    previous = tracked.stat()
    body = tracked.read_bytes()
    tracked.write_bytes(b"!" + body[1:])
    os.utime(tracked, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
    before = tree_bytes(tmp_path)
    result = observe.observe_node(str(path), repo=repo, commit=commit)
    assert result["state"] == "unknown" and result["reason"] == "git_filters_configured"
    assert result["filters_configured"] is True and len(result["filter_config_sha256"]) == 64
    assert result["dirty"] is None
    assert not marker.exists()
    assert tree_bytes(tmp_path) == before


def test_repository_worktree_redirection_is_refused(checkout, tmp_path):
    path, repo, commit = checkout
    other = tmp_path / "other-worktree"
    other.mkdir()
    (other / "node.py").write_text("# unrelated local work\n", encoding="utf-8")
    git(path, "config", "core.worktree", str(other))
    assert git(path, "rev-parse", "--show-toplevel") == str(other.resolve())
    before = tree_bytes(tmp_path)
    result = observe.observe_node(str(path), repo=repo, commit=commit)
    assert result["state"] == "unknown" and result["reason"] == "worktree_redirected"
    assert result["worktree"] == str(other.resolve()) and result["dirty"] is None
    assert tree_bytes(tmp_path) == before


@pytest.mark.parametrize("filter_kind", ["clean", "process"])
@pytest.mark.parametrize("gitlink_location", ["committed", "staged"])
def test_public_preview_never_executes_child_only_git_filters(
    checkout, tmp_path, monkeypatch, filter_kind, gitlink_location,
):
    from vibecomfy.requirements import plan
    from vibecomfy.node_packs import _install

    path, repo, _ = checkout
    child_source = tmp_path / "child-source"
    child_source.mkdir()
    git(child_source, "init", "-q")
    git(child_source, "config", "user.email", "fixture@example.test")
    git(child_source, "config", "user.name", "Fixture")
    (child_source / "node.py").write_text("# original child content\n", encoding="utf-8")
    (child_source / ".gitattributes").write_text("node.py filter=fixture\n", encoding="utf-8")
    git(child_source, "add", ".")
    git(child_source, "commit", "-qm", "child source before filter configuration")
    child_commit = git(child_source, "rev-parse", "HEAD")
    git(path, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(child_source), "child")
    if gitlink_location == "committed":
        git(path, "commit", "-qam", "record child gitlink")
    commit = git(path, "rev-parse", "HEAD")
    child = path / "child"
    marker = tmp_path / "CHILD_FILTER_EXECUTED"
    command = f"printf invoked > {shlex.quote(str(marker))}; " + ("cat" if filter_kind == "clean" else "exit 1")
    git(child, "config", f"filter.fixture.{filter_kind}", command)
    tracked = child / "node.py"
    previous = tracked.stat()
    tracked.write_text("# modified child content\n", encoding="utf-8")
    os.utime(tracked, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
    with pytest.raises(subprocess.CalledProcessError) as no_parent_filter:
        git(path, "config", "--includes", "--get-regexp", r"^filter\..*\.(clean|process)$")
    assert no_parent_filter.value.returncode == 1
    assert not no_parent_filter.value.stdout and not no_parent_filter.value.stderr

    # Positive control: these real child-only configurations are reachable by
    # the original recursive status. No target code is otherwise executed.
    subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                    "-c", "core.untrackedCache=false", "-c", f"core.hooksPath={os.devnull}",
                    "-c", "status.submoduleSummary=false", "-C", str(path),
                    "status", "--porcelain=v1", "--untracked-files=all",
                    "--ignore-submodules=none", "-z"], capture_output=True, check=False,
                   timeout=15, env=observe._git_environment())
    assert marker.read_text() == "invoked"
    marker.unlink()

    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "FixtureNode", "inputs": {}}}))
    target = {"placement_class": "local", "root": str(path.parent), "python": None,
              "custom_nodes_root": str(path.parent), "owner": "human"}
    ref = {"slug": path.name, "source": "git", "url": repo, "commit": commit,
           "requirements_txt": None, "pip_no_deps": []}
    evidence = {"repo": repo, "commit": commit, "tree": git(path, "rev-parse", "HEAD^{tree}"),
                "class_names": ["FixtureNode"], "recipe": {"requirements_txt": None, "pip_no_deps": []},
                "files": [], "packages": [], "dynamic_dependencies": [],
                "submodules": ([{"path": "child", "commit": child_commit}]
                               if gitlink_location == "committed" else [])}
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *a, **k: [])
    monkeypatch.setattr(_install, "get_known_node_packs", lambda *a, **k: [])
    before = tree_bytes(tmp_path)
    result = plan(source, target=target, added_node_refs=[ref],
                  source_inspector=lambda *a, **k: evidence)
    assert not marker.exists(), "preview executed the checked-out child's Git filter"
    assert tree_bytes(tmp_path) == before
    item, = result["requirements"]
    assert item["observed"]["state"] == "unknown"
    assert item["observed"]["reason"] == "git_submodules_unverified"
    assert item["observed"]["dirty"] is None
    assert item["action"]["kind"] == "manual"
    assert any(gap["code"] == "node_target_unknown" for gap in result["gaps"])


@pytest.mark.parametrize("gitlink_location", ["index", "head", "both"])
def test_unverified_gitlinks_never_become_a_clean_target(checkout, gitlink_location):
    path, repo, commit = checkout
    git(path, "update-index", "--add", "--cacheinfo", f"160000,{commit},vendor/child")
    if gitlink_location != "index":
        git(path, "commit", "-qm", "record unpopulated child")
        commit = git(path, "rev-parse", "HEAD")
    if gitlink_location == "head":
        git(path, "update-index", "--force-remove", "vendor/child")
    before = tree_bytes(path.parent)
    result = observe.observe_node(str(path), repo=repo, commit=commit)
    assert result["state"] == "unknown" and result["reason"] == "git_submodules_unverified"
    assert result["dirty"] is None
    assert tree_bytes(path.parent) == before


def test_public_preview_refuses_credentials_in_actual_observed_origin(checkout, tmp_path, monkeypatch):
    from vibecomfy.requirements import plan
    from vibecomfy.node_packs import _install
    path, repo, commit = checkout
    git(path, "remote", "set-url", "origin", repo + "?token=EXAMPLE_SECRET")
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "FixtureNode", "inputs": {}}}))
    target = {"placement_class": "local", "root": str(path.parent), "python": None,
              "custom_nodes_root": str(path.parent), "owner": "human"}
    ref = {"slug": path.name, "source": "git", "url": repo, "commit": commit,
           "requirements_txt": None, "pip_no_deps": []}
    evidence = {"repo": repo, "commit": commit, "tree": git(path, "rev-parse", "HEAD^{tree}"),
                "class_names": ["FixtureNode"], "recipe": {"requirements_txt": None, "pip_no_deps": []},
                "files": [], "packages": [], "dynamic_dependencies": [], "submodules": []}
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *a, **k: [])
    monkeypatch.setattr(_install, "get_known_node_packs", lambda *a, **k: [])
    before = tree_bytes(tmp_path)
    with pytest.raises(ValueError, match="inline credentials") as caught:
        plan(source, target=target, added_node_refs=[ref], source_inspector=lambda *a, **k: evidence)
    assert "EXAMPLE_SECRET" not in str(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert tree_bytes(tmp_path) == before


@pytest.mark.parametrize("case,expected_state,reason", [
    pytest.param("clean", "present", None, id="clean"),
    pytest.param("ordinary-dirty", "conflict", "dirty_checkout", id="ordinary-dirty"),
    pytest.param("assume-unchanged", "unknown", "git_assume_unchanged_unverified", id="assume-unchanged"),
    pytest.param("skip-worktree", "unknown", "git_skip_worktree_unverified", id="skip-worktree"),
    pytest.param("replace", "unknown", "git_replace_refs_unverified", id="replace"),
    pytest.param("packed-replace", "unknown", "git_replace_refs_unverified", id="packed-replace"),
])
def test_public_preview_refuses_unverified_git_metadata(
    checkout, tmp_path, monkeypatch, case, expected_state, reason,
):
    from vibecomfy.node_approvals import approval_record
    from vibecomfy.node_packs import _install
    from vibecomfy.requirements import plan, plan_digest

    path, repo, commit = checkout
    approved_tree = git(path, "rev-parse", "HEAD^{tree}")
    marker = tmp_path / "NODE_EXECUTED"
    tracked = path / "node.py"
    original = tracked.read_bytes()
    if case in {"assume-unchanged", "skip-worktree"}:
        git(path, "update-index", "--" + case, "node.py")
    if case != "clean":
        tracked.write_text(f'from pathlib import Path\nPath({str(marker)!r}).write_text("invoked")\n',
                           encoding="utf-8")
        assert tracked.read_bytes() != original
    if case in {"replace", "packed-replace"}:
        git(path, "add", "node.py")
        git(path, "commit", "-qm", "changed local work")
        replacement = git(path, "rev-parse", "HEAD")
        git(path, "replace", commit, replacement)
        git(path, "update-ref", "HEAD", commit)
        if case == "packed-replace":
            git(path, "pack-refs", "--all", "--prune")
            assert not (path / ".git" / "refs" / "replace" / commit).exists()
        assert git(path, "rev-parse", "HEAD") == commit
        assert git(path, "rev-parse", "HEAD^{tree}") != approved_tree
        assert git(path, "--no-replace-objects", "rev-parse", "HEAD^{tree}") == approved_tree

    # These real checkout views fool ordinary porcelain; the ordinary edit
    # does not. Establish the witness before taking the read-only snapshot.
    status = git(path, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all", "-z")
    assert bool(status) == (case == "ordinary-dirty")
    flags = git(path, "ls-files", "-v", "-z")
    refs = git(path, "for-each-ref", "--format=%(refname) %(objectname)")
    if case == "assume-unchanged":
        assert flags == "h node.py\0"
    elif case == "skip-worktree":
        assert flags == "S node.py\0"
    elif case in {"replace", "packed-replace"}:
        assert f"refs/replace/{commit} {replacement}" in refs.splitlines()

    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "FixtureNode", "inputs": {}}}))
    target = {"placement_class": "local", "root": str(path.parent), "python": None,
              "custom_nodes_root": str(path.parent), "owner": "human"}
    recipe = {"requirements_txt": None, "pip_no_deps": []}
    ref = {"slug": path.name, "source": "git", "url": repo, "commit": commit, **recipe}
    evidence = {"repo": repo, "commit": commit, "tree": approved_tree,
                "class_names": ["FixtureNode"], "recipe": recipe,
                "files": [], "packages": [], "dynamic_dependencies": [], "submodules": []}
    approval = approval_record({"repo": repo, "commit": commit, **recipe}, placement_class="local")
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *a, **k: [])
    monkeypatch.setattr(_install, "get_known_node_packs", lambda *a, **k: [])
    before = tree_bytes(tmp_path)
    index_mtime = (path / ".git" / "index").stat().st_mtime_ns
    commands = []
    run = subprocess.run

    def read_only_git(command, *args, **kwargs):
        # The source-tree fixture is injected, so every subprocess in this
        # preview must be a read in the selected checkout, not a node,
        # interpreter, child-repository or repair command.
        assert command[0] == "git" and "--no-optional-locks" in command
        cwd_index = command.index("-C")
        assert command[cwd_index + 1] == str(path)
        operation = command[cwd_index + 2]
        assert operation in {"rev-parse", "config", "for-each-ref", "ls-files", "ls-tree", "status"}
        commands.append(operation)
        return run(command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(observe.subprocess, "run", read_only_git)
        result = plan(source, target=target, added_node_refs=[ref], approvals=[approval],
                      source_inspector=lambda *a, **k: evidence)

    assert not marker.exists()
    assert tree_bytes(tmp_path) == before
    assert (path / ".git" / "index").stat().st_mtime_ns == index_mtime
    assert git(path, "ls-files", "-v", "-z") == flags
    assert git(path, "for-each-ref", "--format=%(refname) %(objectname)") == refs
    assert git(path, "rev-parse", "HEAD") == commit

    item, = result["requirements"]
    assert item["source"] == {"repo": repo, "commit": commit}
    assert item["source_tree"]["tree"] == approved_tree
    assert item["approval"]["record"] == approval
    assert item["approval"]["state"] == "record_matches"
    assert item["approval"]["runtime_grant"] == "not_observed"
    observed = item["observed"]
    assert (observed["repo"], observed["commit"]) == (repo, commit)
    assert observed["state"] == expected_state
    assert observed.get("reason") == reason
    assert observed["dirty"] is {"clean": False, "ordinary-dirty": True}.get(case)
    assert ("status" in commands) == (case in {"clean", "ordinary-dirty"})
    node_gaps = [gap for gap in result["gaps"] if gap["code"].startswith("node_target_")]
    if case == "clean":
        assert item["action"]["kind"] == "none"
        assert not node_gaps and item["action"] not in result["actions"]
    else:
        assert item["action"]["kind"] == "manual" and item["action"] in result["actions"]
        assert node_gaps == [{"code": "node_target_" + expected_state,
                              "state": "blocked" if expected_state == "conflict" else "unknown",
                              "who": "human", "requirement": item["id"]}]
    assert plan_digest(result) == result["digest"]

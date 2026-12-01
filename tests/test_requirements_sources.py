"""Exact-source inspection uses real Git objects through a local transport seam."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from vibecomfy.requirements._sources import inspect_source

REPO = "https://example.test/author/ExamplePack.git"


def _commit(tmp_path, files):
    root = tmp_path / "upstream"
    root.mkdir()
    for path, content in files.items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content.encode() if isinstance(content, str) else content)
    for argv in (["init", "--quiet"], ["config", "user.name", "Source fixture"],
                 ["config", "user.email", "source@example.test"], ["add", "."],
                 ["commit", "--quiet", "--allow-empty", "-m", "source fixture"]):
        subprocess.run(["git", "-C", str(root), *argv], check=True, capture_output=True)
    commit = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    return root, commit


class LocalGit:
    """Redirect only the fixture's HTTPS transport; retain actual Git reads."""

    def __init__(self, source):
        self.source = source
        self.calls = []
        self.temporary = None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.temporary = Path(kwargs["cwd"])
        assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        actual = list(argv)
        if "fetch" in actual:
            index = actual.index("--", actual.index("fetch")) + 1
            assert actual[index] == REPO
            actual[index] = str(self.source)
            actual[1:1] = ["-c", "protocol.file.allow=always"]
        return subprocess.run(actual, **kwargs)


def _snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts}


def test_reads_pinned_tree_dependencies_and_class_literals_without_execution(tmp_path, monkeypatch):
    marker = tmp_path / "code-executed"
    files = {
        "requirements.txt": "numpy>=1.26\n-r deps/runtime.txt\n-c constraints.txt\n",
        "deps/runtime.txt": "einops\ntransformers>=4.54.0\n",
        "constraints.txt": "numpy==2.0.0\n",
        "pyproject.toml": '[project]\nname="example"\ndependencies=["soundfile==0.14.0"]\n',
        "install.py": f'from pathlib import Path\nPath({str(marker)!r}).write_text("executed")\n',
        "nodes.py": f'from pathlib import Path\nPath({str(marker)!r}).write_text("imported")\nNODE_CLASS_MAPPINGS = {{"ExampleNode": UndefinedClass}}\n',
    }
    source, commit = _commit(tmp_path, files)
    before = _snapshot(source)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "must-not-use"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "must-not-write"))
    runner = LocalGit(source)
    result = inspect_source(REPO, commit, runner=runner)
    assert result["repo"] == REPO and result["commit"] == commit
    assert result["tree"] == subprocess.check_output(["git", "--git-dir", str(source / ".git"), "rev-parse", "HEAD^{tree}"], text=True).strip()
    assert result["recipe"] == {"requirements_txt": "requirements.txt", "pip_no_deps": []}
    assert result["packages"] == ["numpy>=1.26", "einops", "transformers>=4.54.0"]
    assert result["pyproject_packages"] == ["soundfile==0.14.0"]
    assert result["constraints"] == ["numpy==2.0.0"]
    assert result["dynamic_dependencies"] is False
    assert result["class_names"] == ["ExampleNode"]
    assert result["class_files"] == [{"path": "nodes.py", "git_blob": subprocess.check_output(["git", "--git-dir", str(source / ".git"), "rev-parse", "HEAD:nodes.py"], text=True).strip(), "classes": ["ExampleNode"]}]
    assert result["install_py"]["present"] is True and result["install_py"]["run"] is False
    assert result["install_py"]["sha256"] == hashlib.sha256(files["install.py"].encode()).hexdigest()
    assert result["checkout_bytes"] == sum(len(content.encode()) for content in files.values())
    assert [record["path"] for record in result["files"]] == ["constraints.txt", "deps/runtime.txt", "pyproject.toml", "requirements.txt"]
    for record in result["files"]:
        assert record["content"] == files[record["path"]]
        assert record["sha256"] == hashlib.sha256(record["content"].encode()).hexdigest()
    assert not marker.exists()
    assert _snapshot(source) == before
    assert not runner.temporary.exists()
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert not (tmp_path / "must-not-write").exists()
    assert inspect_source(REPO, commit, runner=LocalGit(source)) == result


@pytest.mark.parametrize("repo,commit", [
    ("file:///tmp/repo", "a" * 40),
    ("https://person:password@example.test/pack", "a" * 40),
    (REPO + "?token=private", "a" * 40),
    (REPO + "@main", "a" * 40),
    (REPO, "main"),
    (REPO, "A" * 40),
])
def test_refuses_noncanonical_sources_before_transport(repo, commit):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid source must not reach Git")

    with pytest.raises(ValueError):
        inspect_source(repo, commit, runner=forbidden)


@pytest.mark.parametrize("files,error", [
    ({"requirements.txt": "-r absent.txt\n"}, "missing"),
    ({"requirements.txt": "-r ../outside.txt\n"}, "escapes"),
    ({"requirements.txt": "-r requirements.txt\n"}, "cyclic"),
    ({"requirements.txt": "-r https://example.test/requirements.txt\n"}, "inside"),
    ({"requirements.txt": "--requirem deps.txt\n", "deps.txt": "numpy\n"}, "unsupported"),
    ({"requirements.txt": "--index-url https://example.test/packages\n"}, "unsupported"),
    ({"requirements.txt": "example @ ${PRIVATE_URL}\n"}, "substitutions"),
    ({"requirements.txt": b"\xff\n"}, "UTF-8"),
    ({"pyproject.toml": "[project]\ndependencies=7\n"}, "dependencies"),
])
def test_incomplete_dependency_evidence_refuses_instead_of_empty_success(tmp_path, files, error):
    source, commit = _commit(tmp_path, files)
    runner = LocalGit(source)
    with pytest.raises(ValueError, match=error):
        inspect_source(REPO, commit, runner=runner)
    assert not runner.temporary.exists()


def test_symlink_dependency_refuses_without_following_target(tmp_path):
    source, _ = _commit(tmp_path, {"deps.txt": "numpy==2\n"})
    (source / "requirements.txt").symlink_to("deps.txt")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "--quiet", "-m", "symlink"], check=True)
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    with pytest.raises(ValueError, match="regular blob"):
        inspect_source(REPO, commit, runner=LocalGit(source))


def test_unknown_dynamic_dependencies_and_classes_remain_explicit(tmp_path):
    source, commit = _commit(tmp_path, {
        "pyproject.toml": '[project]\nname="example"\ndynamic=["dependencies"]\n',
        "nodes.py": 'NODE_CLASS_MAPPINGS = build_mapping()\n',
    })
    result = inspect_source(REPO, commit, runner=LocalGit(source))
    assert result["dynamic_dependencies"] is True
    assert result["packages"] == []
    assert result["class_names"] == []
    assert result["incomplete_class_files"] == ["nodes.py"]
    assert result["install_py"] == {"present": False, "git_blob": None, "sha256": None, "run": False}


def test_timeout_remains_typed_and_cleans_scratch(tmp_path):
    temporary = []

    def timeout(argv, **kwargs):
        temporary.append(Path(kwargs["cwd"]))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(subprocess.TimeoutExpired):
        inspect_source(REPO, "a" * 40, runner=timeout)
    assert temporary and not temporary[0].exists()


def test_modified_blob_bytes_refuse_content_identity(tmp_path):
    source, commit = _commit(tmp_path, {"requirements.txt": "example==1\n"})
    transport = LocalGit(source)

    def corrupt(argv, **kwargs):
        result = transport(argv, **kwargs)
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, b"example==2\n", b"")
        return result

    with pytest.raises(ValueError, match="blob bytes"):
        inspect_source(REPO, commit, runner=corrupt)


def test_gitlink_size_stays_unknown_and_no_submodule_fetch_runs(tmp_path):
    source, child = _commit(tmp_path, {"nodes.py": "NODE_CLASS_MAPPINGS = {}\n"})
    subprocess.run(["git", "-C", str(source), "update-index", "--add", "--cacheinfo", "160000", child, "vendor/dependency"], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "--quiet", "-m", "gitlink"], check=True)
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    transport = LocalGit(source)
    result = inspect_source(REPO, commit, runner=transport)
    assert result["checkout_bytes"] is None
    assert result["submodules"] == [{"path": "vendor/dependency", "commit": child}]
    assert sum("fetch" in call for call in transport.calls) == 1
    assert all("submodule" not in call for call in transport.calls)


def test_recursive_long_form_includes_preserve_requirement_order(tmp_path):
    source, commit = _commit(tmp_path, {
        "requirements.txt": "--requirement=deps/base.txt\nlast==3\n",
        "deps/base.txt": "first==1\n--requirement ../second.txt\n--constraint=../constraints.txt\n",
        "second.txt": "second==2\n",
        "constraints.txt": "first==1\n-r extra.txt\n",
        "extra.txt": "extra==4\n",
    })
    result = inspect_source(REPO, commit, runner=LocalGit(source))
    assert result["packages"] == ["first==1", "second==2", "extra==4", "last==3"]
    assert result["constraints"] == ["first==1"]
    assert len(result["files"]) == 5


def test_wrong_fetched_commit_refuses_before_tree_read(tmp_path):
    source, commit = _commit(tmp_path, {"requirements.txt": "example==1\n"})
    transport = LocalGit(source)

    def substitute(argv, **kwargs):
        if "rev-parse" in argv and argv[-1].endswith("^{commit}"):
            return subprocess.CompletedProcess(argv, 0, b"0" * 40 + b"\n", b"")
        return transport(argv, **kwargs)

    with pytest.raises(ValueError, match="immutable commit/tree"):
        inspect_source(REPO, commit, runner=substitute)
    assert all("ls-tree" not in call for call in transport.calls)


@pytest.mark.parametrize("selected,packages,files", [
    (None, [], ["pyproject.toml"]),
    ("deps/selected.txt", ["selected==2", "included==3"],
     ["deps/selected.txt", "included.txt", "pyproject.toml"]),
])
def test_explicit_recipe_controls_selected_dependencies(tmp_path, selected, packages, files):
    source, commit = _commit(tmp_path, {
        "requirements.txt": "unselected==1\n",
        "deps/selected.txt": "selected==2\n-r ../included.txt\n",
        "included.txt": "included==3\n",
        "pyproject.toml": '[project]\nname="example"\ndependencies=["metadata-only==4"]\n',
    })
    result = inspect_source(REPO, commit, requirements_txt=selected, runner=LocalGit(source))
    assert result["recipe"] == {"requirements_txt": selected, "pip_no_deps": []}
    assert result["packages"] == packages
    assert result["pyproject_packages"] == ["metadata-only==4"]
    assert [record["path"] for record in result["files"]] == files


def test_explicit_missing_recipe_refuses_even_when_default_file_exists(tmp_path):
    source, commit = _commit(tmp_path, {"requirements.txt": "default==1\n"})
    with pytest.raises(ValueError, match="missing"):
        inspect_source(REPO, commit, requirements_txt="other.txt", runner=LocalGit(source))


@pytest.mark.parametrize("selected", ["../outside.txt", "/absolute.txt", "deps/../requirements.txt", "", 7])
def test_invalid_selected_recipe_refuses_before_transport(selected):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid selected recipe must not reach Git")

    with pytest.raises(ValueError, match="requirements_txt"):
        inspect_source(REPO, "a" * 40, requirements_txt=selected, runner=forbidden)


@pytest.mark.parametrize("filename,content", [
    ("requirements.txt", "package @ https://example.test/package.whl?token=EXAMPLE_SECRET\n"),
    ("pyproject.toml", '[project]\ndependencies = ["package @ https://example.test/package.whl#access_token=EXAMPLE_SECRET"]\n'),
])
def test_public_producer_refuses_credentials_from_actual_pinned_dependency_files(tmp_path, filename, content):
    import json
    from vibecomfy.requirements import plan
    upstream, commit = _commit(tmp_path, {filename: content,
        "__init__.py": "NODE_CLASS_MAPPINGS = {'CredentialFixture': object}\n"})
    runner = LocalGit(upstream)
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "CredentialFixture", "inputs": {}}}))
    ref = {"slug": "ExamplePack", "source": "git", "url": REPO, "commit": commit}
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match="inline credentials") as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert "EXAMPLE_SECRET" not in str(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert any("fetch" in argv for argv in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port,valid", [("443", True), ("65535", True), ("70000", False), ("not-a-port", False)])
@pytest.mark.parametrize("form", ["named-wheel", "bare-wheel", "hash-option"])
def test_package_reference_ports_from_real_requirements_tree(tmp_path, monkeypatch, port, valid, form):
    import json
    from vibecomfy.requirements import plan, plan_digest
    digest = "a" * 64
    url = "https://example.test:" + port + "/sample-1-py3-none-any.whl"
    declaration = ("sample @ " + url + "#sha256=" + digest if form == "named-wheel" else
                   url + "#sha256=" + digest if form == "bare-wheel" else url + " --hash=sha256:" + digest)
    # A quoted endpoint in a comment is prose, not a package source URL.
    content = "# Connect to 'http://127.0.0.1:8188' to see progress.\n" + declaration + "\n"
    upstream, commit = _commit(tmp_path, {"requirements.txt": content,
        "__init__.py": "raise AssertionError('source must not execute')\nNODE_CLASS_MAPPINGS = {'PackagePortFixture': object}\n",
        "install.py": "raise AssertionError('installer must not execute')\n"})
    runner = LocalGit(upstream)
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "PackagePortFixture", "inputs": {}}}))
    ref = {"slug": "ExamplePack", "source": "git", "url": REPO, "commit": commit,
           "requirements_txt": "requirements.txt", "pip_no_deps": []}
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("wheel must not be requested"))
    before = _snapshot(tmp_path)
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    codes = {gap["code"] for gap in result["gaps"]}
    if valid:
        package, = node["packages"]
        assert package == {"requirement": declaration, "origin": "requirements", "immutable": True,
                           "commit": None, "sha256": digest, "size_bytes": None, "observed": "unknown"}
        assert not {"source_tree_unavailable", "dependency_tree_incomplete", "package_resolution_unknown"} & codes
        assert "package_observation_unknown" in codes
        record, = node["source_tree"]["files"]
        assert record["content"] == content
        assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
        assert record["git_blob"] == subprocess.check_output(
            ["git", "-C", str(upstream), "rev-parse", "HEAD:requirements.txt"], text=True).strip()
        assert node["source_tree"]["commit"] == commit
        assert node["source_tree"]["install_py"]["run"] is False
    else:
        assert {"source_tree_unavailable", "dependency_tree_incomplete"} <= codes
        assert node["source_tree"] is None
        assert node["packages"] == []
    assert node["action"]["install_py"] == "never"
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert plan_digest(result) == result["digest"]
    assert any("fetch" in argv for argv in runner.calls)
    assert not runner.temporary.exists()
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port", ["70000", "not-a-port"])
@pytest.mark.parametrize("carrier", ["userinfo", "query"])
def test_package_reference_ports_do_not_downgrade_real_source_credentials(tmp_path, port, carrier):
    import json
    from vibecomfy.requirements import plan
    url = ("https://reader:EXAMPLE_SECRET@example.test:" + port + "/sample.whl" if carrier == "userinfo" else
           "https://example.test:" + port + "/sample.whl?token=EXAMPLE_SECRET")
    upstream, commit = _commit(tmp_path, {"requirements.txt": "sample @ " + url + "#sha256=" + "a" * 64 + "\n",
        "__init__.py": "NODE_CLASS_MAPPINGS = {'PackagePortFixture': object}\n"})
    runner = LocalGit(upstream)
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "PackagePortFixture", "inputs": {}}}))
    ref = {"slug": "ExamplePack", "source": "git", "url": REPO, "commit": commit}
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match="inline credentials") as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert "EXAMPLE_SECRET" not in str(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


def _package_line_world(tmp_path, declaration):
    import json
    content = ("# Connect to 'http://127.0.0.1:8188' to see progress.\n" + declaration
               + "\nordinary-dependency==2\n")
    upstream, commit = _commit(tmp_path, {"requirements.txt": content,
        "__init__.py": "raise AssertionError('source must not execute')\nNODE_CLASS_MAPPINGS = {'PackageLineFixture': object}\n",
        "install.py": "raise AssertionError('installer must not execute')\n"})
    runner = LocalGit(upstream)
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "PackageLineFixture", "inputs": {}}}))
    ref = {"slug": "ExamplePack", "source": "git", "url": REPO, "commit": commit,
           "requirements_txt": "requirements.txt", "pip_no_deps": []}
    return source, ref, runner, content


@pytest.mark.parametrize("declaration", [
    pytest.param("sample==1 ; platform_release != 'http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="reported-marker-hash"),
    pytest.param("sample==1 --config-settings=build_endpoint='http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="reported-build-hash"),
    pytest.param("sample==1 --hash=sha256:" + "a" * 64 + " --config-settings=build_endpoint='http://127.0.0.1:8188'",
                 id="hash-before-build"),
    pytest.param("sample[extra]==1 ; python_version >= '3.11' and platform_release != 'http://[::1]:8188' "
                 "--config-settings=build_endpoint='http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="extras-compound-marker-build-hash"),
    pytest.param('sample==1 ; platform_release != "http://127.0.0.1:8188" '
                 '--config-settings "build_endpoint=http://127.0.0.1:8188" --hash sha256:' + "a" * 64,
                 id="separate-option-values"),
    pytest.param("sample==1 ; platform_release != 'http://127.0.0.1:8188' "
                 "-Cbuild_endpoint=http://127.0.0.1:8188 --hash=sha256:" + "a" * 64,
                 id="attached-short-option"),
    pytest.param("sample==1 ; platform_release != 'http://127.0.0.1:8188' "
                 "-C 'build_endpoint=http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="separate-short-option"),
    pytest.param('sample==1 --config-settings=build_endpoint="http://127.0.0.1:8188" '
                 '--config-settings=mode=quiet --hash=sha256:' + "a" * 64 + " --hash=sha256:" + "b" * 64,
                 id="repeated-options"),
    pytest.param("sample==1 ; platform_release != 'http://127.0.0.1:8188'", id="marker-without-options"),
    pytest.param("sample==1 ; python_version >= '3.11' --hash=sha256:" + "a" * 64,
                 id="conventional-marker-hash"),
    pytest.param("sample==1 ; platform_release != '--hash=http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="quoted-option-like-marker"),
    pytest.param("sample[extra] @ https://[::1]:443/sample.whl ; python_version >= '3.11' "
                 "and platform_release != 'http://127.0.0.1:8188' "
                 "--config-settings=build_endpoint='http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="named-direct-with-marker-and-options"),
    pytest.param("https://example.test:443/sample.whl ; platform_release != 'http://127.0.0.1:8188' "
                 "--config-settings=build_endpoint='http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="bare-direct-with-marker-and-options"),
    pytest.param("sample @ https://example.test:443/O'Reilly.whl ; "
                 "platform_release != 'http://127.0.0.1:8188' --hash=sha256:" + "a" * 64,
                 id="apostrophe-in-direct-source"),
])
def test_package_line_options_preserve_real_pinned_declarations(tmp_path, monkeypatch, declaration):
    import json
    from vibecomfy.requirements import plan, plan_digest
    source, ref, runner, content = _package_line_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    codes = {gap["code"] for gap in result["gaps"]}
    assert not {"source_tree_unavailable", "dependency_tree_incomplete"} & codes
    assert [row["requirement"] for row in node["packages"]] == [declaration, "ordinary-dependency==2"]
    assert node["source_tree"]["packages"] == [declaration, "ordinary-dependency==2"]
    record, = node["source_tree"]["files"]
    assert record["content"] == content
    assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert record["git_blob"] == subprocess.check_output(
        ["git", "-C", str(runner.source), "rev-parse", "HEAD:requirements.txt"], text=True).strip()
    assert node["source_tree"]["commit"] == ref["commit"]
    assert node["source_tree"]["install_py"]["run"] is False
    assert node["action"]["install_py"] == "never"
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    assert any("fetch" in argv for argv in runner.calls)
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port,valid", [("443", True), ("70000", False), ("not-a-port", False)])
@pytest.mark.parametrize("form", ["named-wheel", "bare-wheel", "pinned-vcs"])
def test_package_line_options_keep_real_direct_source_port_validation(tmp_path, monkeypatch, port, valid, form):
    from vibecomfy.requirements import plan, plan_digest
    url = "https://example.test:" + port + "/sample.whl"
    requirement = ("sample[extra] @ " + url if form == "named-wheel" else url if form == "bare-wheel" else
                   "sample @ git+https://example.test:" + port + "/sample.git@" + "f" * 40)
    declaration = (requirement + " ; platform_release != 'http://127.0.0.1:8188' "
                   "--config-settings=build_endpoint='http://127.0.0.1:8188' --hash=sha256:" + "a" * 64)
    source, ref, runner, content = _package_line_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    codes = {gap["code"] for gap in result["gaps"]}
    if valid:
        assert not {"source_tree_unavailable", "dependency_tree_incomplete"} & codes
        assert node["packages"][0]["requirement"] == declaration
        assert node["packages"][0]["immutable"] is True
        assert node["source_tree"]["files"][0]["content"] == content
    else:
        assert {"source_tree_unavailable", "dependency_tree_incomplete"} <= codes
        assert node["source_tree"] is None
        assert node["packages"] == []
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert plan_digest(result) == result["digest"]
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("field", ["marker", "build-option"])
@pytest.mark.parametrize("url", [
    "http://reader:EXAMPLE_SECRET@127.0.0.1:8188",
    "http://127.0.0.1:8188?token=EXAMPLE_SECRET",
    "http://127.0.0.1:8188#access_token=EXAMPLE_SECRET",
], ids=["userinfo", "query", "fragment"])
def test_package_line_options_scan_credentials_in_all_real_file_metadata(tmp_path, field, url):
    import traceback
    from vibecomfy.requirements import plan
    declaration = ("sample==1 ; platform_release != '" + url + "'" if field == "marker" else
                   "sample==1 --config-settings=build_endpoint='" + url + "'")
    declaration += " --hash=sha256:" + "a" * 64
    source, ref, runner, _ = _package_line_world(tmp_path, declaration)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert caught.value.args == ("requirements plan data must not contain inline credentials",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(caught.value))
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


def _package_identity_world(tmp_path, declaration):
    import json
    content = declaration + "\n"
    upstream, commit = _commit(tmp_path, {"requirements.txt": content,
        "__init__.py": "raise AssertionError('source must not execute')\nNODE_CLASS_MAPPINGS = {'PackageIdentityFixture': object}\n",
        "install.py": "raise AssertionError('installer must not execute')\n"})
    source = tmp_path / "workflow.json"
    source.write_text(json.dumps({"1": {"class_type": "PackageIdentityFixture", "inputs": {}}}))
    ref = {"slug": "ExamplePack", "source": "git", "url": REPO, "commit": commit,
           "requirements_txt": "requirements.txt", "pip_no_deps": []}
    return source, ref, LocalGit(upstream), content


@pytest.mark.parametrize("declaration,commit,digest", [
    pytest.param("sample>=1 --config-settings=build_endpoint='http://127.0.0.1:8188' "
                 "--config-settings=generator_source=git+https://example.test/other.git@" + "b" * 40,
                 None, None, id="reported-build-metadata-commit"),
    pytest.param("sample>=1 --config-settings=build_endpoint='http://127.0.0.1:8188' "
                 "--config-settings=generator_source=https://example.test/other.whl#sha256=" + "b" * 64,
                 None, None, id="reported-build-metadata-hash"),
    pytest.param("sample>=1 --config-settings=build_endpoint='http://127.0.0.1:8188' "
                 "--config-settings=generator_source=https://example.test/other.whl",
                 None, None, id="unhashed-metadata-control"),
    pytest.param("sample>=1 ; platform_release != 'git+https://example.test/other.git@" + "b" * 40 + " metadata'",
                 None, None, id="marker-commit-is-not-source"),
    pytest.param("sample>=1 ; platform_release != 'https://example.test/other.whl#sha256=" + "b" * 64 + " metadata'",
                 None, None, id="marker-hash-is-not-source"),
    pytest.param('sample>=1 --config-settings "generator_source=--hash=sha256:' + "b" * 64 + ' metadata"',
                 None, None, id="hash-option-text-inside-setting"),
    pytest.param("sample>=1 --config-settings generator_source=git+https://example.test/other.git@" + "b" * 40,
                 None, None, id="separate-build-setting"),
    pytest.param("sample>=1 -Cgenerator_source=https://example.test/other.whl#sha256=" + "b" * 64,
                 None, None, id="short-build-setting"),
    pytest.param("sample>=1 --config-settings=generator_source=git+https://example.test/other.git@" + "b" * 40
                 + " --hash=sha256:" + "a" * 64, None, "a" * 64, id="own-hash-with-metadata-commit"),
    pytest.param("sample>=1 --config-settings=generator_source=https://example.test/other.whl#sha256=" + "b" * 64
                 + " --hash=sha256:" + "a" * 64, None, "a" * 64, id="own-hash-after-metadata-hash"),
    pytest.param("sample==1 --config-settings=mode=quiet --hash sha256:" + "a" * 64,
                 None, "a" * 64, id="own-separate-hash-option"),
    pytest.param('sample==1 --hash="sha256:' + "a" * 64 + '"',
                 None, "a" * 64, id="own-quoted-hash-option"),
    pytest.param("sample @ https://example.test/sample.whl#sha256=" + "a" * 64
                 + " --config-settings=generator_source=https://example.test/other.whl#sha256=" + "b" * 64,
                 None, "a" * 64, id="own-source-fragment"),
    pytest.param("sample @ git+https://example.test/sample.git@" + "a" * 40
                 + " --config-settings=generator_source=https://example.test/other.whl#sha256=" + "b" * 64,
                 "a" * 40, None, id="own-named-commit"),
    pytest.param("git+https://example.test/sample.git@" + "a" * 40
                 + " --config-settings=generator_source=https://example.test/other.whl#sha256=" + "b" * 64,
                 "a" * 40, None, id="own-bare-commit"),
    pytest.param("sample @ https://example.test/sample.whl?generator=git+https://example.test/other.git@" + "b" * 40,
                 None, None, id="query-url-is-not-source-commit"),
    pytest.param("sample @ https://example.test/sample.whl#generator=git+https://example.test/other.git@" + "b" * 40,
                 None, None, id="fragment-url-is-not-source-commit"),
    pytest.param("sample==1 --hash=sha256:" + "a" * 64 + " --hash=sha256:" + "a" * 64,
                 None, "a" * 64, id="repeated-same-own-hash"),
    pytest.param("sample==1 --hash=sha256:" + "a" * 64 + " --hash=sha256:" + "b" * 64,
                 None, None, id="multiple-artifacts-remain-unresolved"),
    pytest.param("sample==1 --unknown-option=opaque --hash=sha256:" + "a" * 64,
                 None, None, id="unsupported-option-cannot-gain-identity"),
    pytest.param("sample==1 --hash=sha512:" + "a" * 128,
                 None, None, id="unrepresented-hash-algorithm-remains-unresolved"),
    pytest.param("sample @ https://example.test/sample.whl#sha256=" + "a" * 64 + "&sha256=" + "b" * 64,
                 None, None, id="multiple-source-hashes-remain-unresolved"),
    pytest.param("sample @ git+https://example.test/sample.git@main --hash=sha256:" + "a" * 64,
                 None, None, id="artifact-hash-cannot-pin-floating-git"),
    pytest.param("sample @ git+https://example.test/sample.git@" + "a" * 40 + " --hash=sha256:" + "b" * 64,
                 "a" * 40, None, id="pinned-git-is-not-a-wheel-hash-claim"),
])
def test_package_identity_uses_own_parsed_source_and_hash_in_real_file(tmp_path, monkeypatch,
                                                                    declaration, commit, digest):
    import json
    from vibecomfy.requirements import plan, plan_digest
    source, ref, runner, content = _package_identity_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    codes = {gap["code"] for gap in result["gaps"]}
    package, = node["packages"]
    assert package == {"requirement": declaration, "origin": "requirements", "commit": commit,
                       "sha256": digest, "immutable": bool(commit or digest), "size_bytes": None,
                       "observed": "unknown"}
    assert ("package_resolution_unknown" in codes) is not bool(commit or digest)
    assert "package_observation_unknown" in codes
    assert not {"source_tree_unavailable", "dependency_tree_incomplete"} & codes
    record, = node["source_tree"]["files"]
    assert record["content"] == content
    assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert record["git_blob"] == subprocess.check_output(
        ["git", "-C", str(runner.source), "rev-parse", "HEAD:requirements.txt"], text=True).strip()
    assert node["source_tree"]["commit"] == ref["commit"]
    assert node["source_tree"]["packages"] == [declaration]
    assert node["source_tree"]["install_py"]["run"] is False
    assert node["action"]["install_py"] == "never"
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    assert any("fetch" in argv for argv in runner.calls)
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("port", ["443", "70000", "not-a-port"])
@pytest.mark.parametrize("marker", ["python_version >= '3.11'", "python_version => '3.11'"],
                         ids=["valid-marker", "unsupported-marker"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "bare"])
def test_package_identity_unsupported_real_declaration_never_becomes_immutable(tmp_path, port, marker, named):
    from vibecomfy.requirements import plan, plan_digest
    declaration = (("sample @ " if named else "") + "https://example.test:" + port + "/sample.whl ; "
                   + marker + " --hash=sha256:" + "a" * 64)
    source, ref, runner, content = _package_identity_world(tmp_path, declaration)
    before = _snapshot(tmp_path)
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    codes = {gap["code"] for gap in result["gaps"]}
    if port == "443" and ">=" in marker:
        assert node["packages"][0]["requirement"] == declaration
        assert node["packages"][0]["sha256"] == "a" * 64
        assert node["packages"][0]["immutable"] is True
        assert node["source_tree"]["files"][0]["content"] == content
        assert not {"source_tree_unavailable", "dependency_tree_incomplete", "package_resolution_unknown"} & codes
    else:
        assert {"source_tree_unavailable", "dependency_tree_incomplete"} <= codes
        assert node["source_tree"] is None
        assert node["packages"] == []
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert plan_digest(result) == result["digest"]
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("malformed", [False, True], ids=["valid", "unsupported-marker"])
@pytest.mark.parametrize("setting", [
    "generator_source=https://example.test/other.whl?token=EXAMPLE_SECRET",
    "generator_source=https://example.test/other.whl?to''ken=EXAMPLE_SECRET",
    "api_key=EXAMPLE_SECRET",
], ids=["url-credential", "quoted-option-credential", "named-setting-credential"])
def test_package_identity_complete_real_declaration_credential_refusal(tmp_path, malformed, setting):
    import traceback
    from vibecomfy.requirements import plan
    declaration = ("sample @ https://example.test:70000/sample.whl ; python_version "
                   + ("=>" if malformed else ">=") + " '3.11' --config-settings=" + setting
                   + " --hash=sha256:" + "a" * 64)
    source, ref, runner, _ = _package_identity_world(tmp_path, declaration)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert caught.value.args == ("requirements plan data must not contain inline credentials",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(caught.value))
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("suffix,pip_algorithm,represented", [
    *[pytest.param("#" + algorithm + "={" + algorithm + "}&sha256={sha256}", algorithm, False,
                   id=algorithm + "-before-sha256")
      for algorithm in ("sha512", "sha384", "sha224", "sha1", "md5")],
    *[pytest.param("#sha256={sha256}&" + algorithm + "={" + algorithm + "}", "sha256", False,
                   id="sha256-before-" + algorithm)
      for algorithm in ("sha512", "sha384", "sha224", "sha1", "md5")],
    pytest.param("#context=metadata#sha512={sha512}&sha256={sha256}", "sha512", False,
                 id="nested-hash-separator-before-sha256"),
    pytest.param("#sha256={sha256}&context=metadata#sha512={sha512}", "sha256", False,
                 id="nested-hash-separator-after-sha256"),
    pytest.param("?context=metadata&sha512={sha512}&trace=quiet#sha256={sha256}", "sha512", False,
                 id="pip-recognized-query-sha512-before-fragment-sha256"),
    pytest.param("?context=metadata&sha256={sha256}&trace=quiet#sha512={sha512}", "sha256", False,
                 id="pip-recognized-query-sha256-before-fragment-sha512"),
    pytest.param("#sha256={sha256}", "sha256", True, id="single-sha256"),
    pytest.param("#sha512={sha512}", "sha512", False, id="single-sha512"),
    pytest.param("#subdirectory=src&sha256={sha256}&build=release", "sha256", True,
                 id="unrelated-metadata-before-and-after"),
    pytest.param("#generator_sha512={sha512}&sha256={sha256}", "sha256", True,
                 id="unrelated-key-containing-algorithm"),
    pytest.param("#sha256={sha256}&note=sha512={sha512}", "sha256", True,
                 id="unrelated-value-containing-algorithm"),
    pytest.param("#subdirectory=src&build=release", None, False, id="metadata-without-hash"),
])
@pytest.mark.parametrize("named", [True, False], ids=["named", "bare"])
def test_package_fragment_hashes_match_pip_and_retain_real_source(tmp_path, monkeypatch,
                                                                suffix, pip_algorithm, represented, named):
    import json
    # The pinned Dev proof environment supplies pip. These are actual consumer
    # parsers, used only as an offline oracle; production never imports pip.
    from pip._internal.models.link import Link
    from pip._internal.req.constructors import install_req_from_line
    from vibecomfy.node_approvals import approval_record, consent_token
    from vibecomfy.requirements import plan, plan_digest
    payload = b"WS2 mixed-fragment source-binding witness\n"
    digests = {name: hashlib.new(name, payload).hexdigest()
               for name in ("sha512", "sha384", "sha256", "sha224", "sha1", "md5")}
    url = "https://example.test/sample-1.0-py3-none-any.whl" + suffix.format(**digests)
    declaration = ("sample @ " if named else "") + url
    source, ref, runner, content = _package_identity_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    expected_pip = {} if pip_algorithm is None else {pip_algorithm: [digests[pip_algorithm]]}
    assert Link(url).as_hashes()._allowed == expected_pip
    pip_requirement = install_req_from_line(declaration, user_supplied=True)
    assert pip_requirement.link.url == url
    assert pip_requirement.hashes(trust_internet=True)._allowed == expected_pip
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    codes = {gap["code"] for gap in result["gaps"]}
    package, = node["packages"]
    assert package == {"requirement": declaration, "origin": "requirements", "commit": None,
                       "sha256": digests["sha256"] if represented else None,
                       "immutable": represented, "size_bytes": None, "observed": "unknown"}
    assert ("package_resolution_unknown" in codes) is not represented
    assert "package_observation_unknown" in codes
    assert not {"source_tree_unavailable", "dependency_tree_incomplete"} & codes
    record, = node["source_tree"]["files"]
    assert record["content"] == content
    assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert record["git_blob"] == subprocess.check_output(
        ["git", "-C", str(runner.source), "rev-parse", "HEAD:requirements.txt"], text=True).strip()
    assert node["source_tree"]["commit"] == ref["commit"]
    assert node["source_tree"]["packages"] == [declaration]
    assert result["inputs"]["added_node_refs"] == [ref]
    approval = approval_record({"repo": ref["url"], "commit": ref["commit"],
                                "requirements_txt": "requirements.txt", "pip_no_deps": []},
                               placement_class="local")
    assert node["approval"]["record"] == approval
    assert node["approval"]["consent_code"] == consent_token(approval)
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert node["source_tree"]["install_py"]["run"] is False
    assert node["action"]["install_py"] == "never"
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    assert any("fetch" in argv for argv in runner.calls)
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("sha256_first", [False, True], ids=["sha512-first", "sha256-first"])
@pytest.mark.parametrize("credential_first", [False, True], ids=["credential-after", "credential-before"])
def test_package_fragment_hashes_still_refuse_credentials_in_real_file(tmp_path, sha256_first, credential_first):
    import traceback
    from vibecomfy.requirements import plan
    digests = ["sha512=" + hashlib.sha512(b"same harmless bytes").hexdigest(),
               "sha256=" + hashlib.sha256(b"same harmless bytes").hexdigest()]
    if sha256_first:
        digests.reverse()
    credential = "access_token=EXAMPLE_SECRET"
    fragment = "&".join([credential, *digests] if credential_first else [*digests, credential])
    declaration = "sample @ https://example.test/sample-1.0-py3-none-any.whl#" + fragment
    source, ref, runner, _ = _package_identity_world(tmp_path, declaration)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert caught.value.args == ("requirements plan data must not contain inline credentials",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(caught.value))
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("suffix,algorithm,pip_value,identity", [
    pytest.param("?context=metadata&sha256={A}&trace=quiet#sha256={B}", "sha256", "{A}", None,
                 id="reported-query-fragment-conflict"),
    pytest.param("#context=metadata#sha256={A}&sha256={B}", "sha256", "{A}", None,
                 id="reported-nested-fragment-conflict"),
    pytest.param("?context=metadata&sha256={B}&trace=quiet#sha256={A}", "sha256", "{B}", None,
                 id="reversed-query-fragment-conflict"),
    pytest.param("#context=metadata#sha256={B}&sha256={A}", "sha256", "{B}", None,
                 id="reversed-nested-fragment-conflict"),
    pytest.param("#sha256={A}&sha256={B}", "sha256", "{A}", None,
                 id="ordinary-fragment-conflict"),
    pytest.param("#sha256={A}&context=metadata#sha256={B}", "sha256", "{A}", None,
                 id="later-nested-fragment-conflict"),
    pytest.param("?context=metadata&sha256={A}&trace=quiet#sha256={A}", "sha256", "{A}", "A",
                 id="equal-query-fragment-values"),
    pytest.param("#context=metadata#sha256={A}&sha256={A}", "sha256", "{A}", "A",
                 id="equal-nested-fragment-values"),
    pytest.param("#sha256={A}&sha256={A}", "sha256", "{A}", "A",
                 id="equal-ordinary-fragment-values"),
    pytest.param("#sha256={A}", "sha256", "{A}", "A", id="single-fragment-value"),
    pytest.param("?context=metadata&sha256={A}&trace=quiet", "sha256", "{A}", "A",
                 id="single-pip-query-value"),
    pytest.param("#context=metadata#sha256={A}", "sha256", "{A}", "A",
                 id="single-nested-fragment-value"),
    pytest.param("#subdirectory=src&sha256={A}&build=release", "sha256", "{A}", "A",
                 id="unrelated-metadata-before-and-after"),
    pytest.param("#generator_sha256={B}&sha256={A}", "sha256", "{A}", "A",
                 id="unrelated-key-containing-algorithm"),
    pytest.param("#sha256={A}&note=sha256={B}", "sha256", "{A}", "A",
                 id="unrelated-value-containing-algorithm"),
    pytest.param("?sha256={B}#sha256={A}", "sha256", "{A}", "A",
                 id="question-mark-is-not-a-pip-hash-boundary"),
    pytest.param("#%73ha256={B}&sha256={A}", "sha256", "{A}", "A",
                 id="encoded-metadata-is-not-a-pip-hash-boundary"),
    pytest.param("#sha256={A}#sha256={A}", "sha256", "{A}#sha256={A}", None,
                 id="hash-character-inside-value-is-not-truncated"),
    pytest.param("?context=metadata&sha256=invalid&trace=quiet#sha256={A}", "sha256", "invalid", None,
                 id="malformed-earlier-value-cannot-be-replaced"),
    pytest.param("#context=metadata#sha256=&sha256={A}", "sha256", "", None,
                 id="empty-earlier-value-cannot-be-replaced"),
    pytest.param("#sha512={C}&sha256={A}", "sha512", "{C}", None, id="mixed-algorithm-sha512-first"),
    pytest.param("#sha256={A}&sha512={C}", "sha256", "{A}", None, id="mixed-algorithm-sha256-first"),
    pytest.param("#context=metadata&trace=quiet", None, None, None, id="metadata-without-hash"),
])
@pytest.mark.parametrize("named", [True, False], ids=["named", "bare"])
def test_package_link_hashes_use_same_pip_boundaries_for_all_source_values(tmp_path, monkeypatch,
                                                                          suffix, algorithm, pip_value, identity, named):
    import json
    from pip._internal.models.link import Link
    from pip._internal.network.session import PipSession
    from pip._internal.req.constructors import install_req_from_line, install_req_from_parsed_requirement
    from pip._internal.req.req_file import parse_requirements
    from vibecomfy.node_approvals import approval_record, consent_token
    from vibecomfy.requirements import plan, plan_digest
    digests = {name: hashlib.sha256(("harmless fixture revision " + name).encode()).hexdigest()
               for name in ("A", "B")}
    digests["C"] = hashlib.sha512(b"harmless fixture revision A").hexdigest()
    url = "https://example.test/sample-1.0-py3-none-any.whl" + suffix.format(**digests)
    declaration = ("sample @ " if named else "") + url
    source, ref, runner, content = _package_identity_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    value = None if pip_value is None else pip_value.format(**digests)
    expected_link = {} if algorithm is None else {algorithm: [value]}
    expected_install = expected_link if value else {}  # pip ignores an empty link.hash here.
    assert Link(url).as_hashes()._allowed == expected_link
    direct = install_req_from_line(declaration, user_supplied=True)
    assert direct.link.url == url
    assert direct.hashes(trust_internet=True)._allowed == expected_install
    with PipSession() as session:
        parsed, = parse_requirements(str(runner.source / "requirements.txt"), session=session)
    assert parsed.requirement == declaration
    from_file = install_req_from_parsed_requirement(parsed, user_supplied=True)
    assert from_file.link.url == url
    assert from_file.hashes(trust_internet=True)._allowed == expected_install
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    package, = node["packages"]
    codes = {gap["code"] for gap in result["gaps"]}
    expected_digest = None if identity is None else digests[identity]
    assert package == {"requirement": declaration, "origin": "requirements", "commit": None,
                       "sha256": expected_digest, "immutable": identity is not None,
                       "size_bytes": None, "observed": "unknown"}
    assert ("package_resolution_unknown" in codes) is (identity is None)
    assert "package_observation_unknown" in codes
    assert not {"source_tree_unavailable", "dependency_tree_incomplete"} & codes
    record, = node["source_tree"]["files"]
    assert record["content"] == content
    assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert record["git_blob"] == subprocess.check_output(
        ["git", "-C", str(runner.source), "rev-parse", "HEAD:requirements.txt"], text=True).strip()
    assert node["source_tree"]["commit"] == ref["commit"]
    assert node["source_tree"]["packages"] == [declaration]
    assert result["inputs"]["added_node_refs"] == [ref]
    approval = approval_record({"repo": ref["url"], "commit": ref["commit"],
                                "requirements_txt": "requirements.txt", "pip_no_deps": []},
                               placement_class="local")
    assert node["approval"]["record"] == approval
    assert node["approval"]["consent_code"] == consent_token(approval)
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert node["source_tree"]["install_py"]["run"] is False
    assert node["action"]["install_py"] == "never"
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    assert any("fetch" in argv for argv in runner.calls)
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("suffix", [
    "?context=metadata&sha256={A}&trace=quiet#sha256={B}",
    "#context=metadata#sha256={A}&sha256={B}",
], ids=["query-fragment", "nested-fragment"])
@pytest.mark.parametrize("credential_first", [False, True], ids=["credential-after", "credential-before"])
def test_package_link_hashes_preserve_credential_refusal_across_boundaries(tmp_path, suffix, credential_first):
    import traceback
    from vibecomfy.requirements import plan
    digests = {name: hashlib.sha256(("harmless fixture revision " + name).encode()).hexdigest()
               for name in ("A", "B")}
    if credential_first:
        suffix = suffix.replace("context=metadata", "context=metadata&access_token=EXAMPLE_SECRET")
    else:
        suffix += "&access_token=EXAMPLE_SECRET"
    declaration = "sample @ https://example.test/sample-1.0-py3-none-any.whl" + suffix.format(**digests)
    source, ref, runner, _ = _package_identity_world(tmp_path, declaration)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert caught.value.args == ("requirements plan data must not contain inline credentials",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(caught.value))
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("form,link_value,option_values,retained,identity", [
    pytest.param("bare-parent", "A", (), False, None, id="reported-bare-parent"),
    pytest.param("named-parent", "A", (), True, "A", id="named-file-control"),
    pytest.param("bare-no-parent", "A", (), True, "A", id="no-parent-control"),
    pytest.param("https-parent", "A", (), True, "A", id="https-control"),
    pytest.param("bare-parent", None, ("A",), False, "A", id="explicit-option-only"),
    pytest.param("bare-parent", "A", ("A",), False, "A", id="explicit-equal-option"),
    pytest.param("bare-parent", "B", ("A",), False, "A", id="explicit-distinct-option"),
    pytest.param("bare-parent", "A", ("A", "B"), False, None, id="multiple-effective-options"),
    pytest.param("bare-parent", "B", ("A", "A"), False, "A", id="repeated-effective-option"),
    pytest.param("named-parent", "B", ("A",), True, None, id="named-retained-conflict"),
    pytest.param("bare-no-parent", "B", ("A",), True, None, id="no-parent-retained-conflict"),
    pytest.param("https-parent", "B", ("A",), True, None, id="https-retained-conflict"),
    pytest.param("bare-metadata-parent", "A", (), False, None, id="normalization-trigger-in-metadata"),
    pytest.param("named-metadata-parent", "A", (), True, "A", id="named-metadata-control"),
    pytest.param("bare-encoded-parent", "A", (), True, "A", id="encoded-parent-is-not-trigger"),
    pytest.param("bare-parent", "C", ("A",), False, "A", id="discarded-other-algorithm-with-option"),
    pytest.param("named-parent", "C", ("A",), True, None, id="retained-other-algorithm-with-option"),
    pytest.param("bare-parent", "invalid", ("A",), False, "A", id="discarded-malformed-hash-with-option"),
    pytest.param("named-parent", "invalid", ("A",), True, None, id="retained-malformed-hash-with-option"),
])
@pytest.mark.parametrize("boundary", ["query", "fragment"])
def test_package_consumer_normalization_retains_only_effective_hashes_in_real_file(
        tmp_path, monkeypatch, form, link_value, option_values, retained, identity, boundary):
    import json
    from pip._internal.models.link import Link
    from pip._internal.network.session import PipSession
    from pip._internal.req.constructors import install_req_from_line, install_req_from_parsed_requirement
    from pip._internal.req.req_file import parse_requirements
    from vibecomfy.node_approvals import approval_record, consent_token
    from vibecomfy.node_packs._install import _requirements_tree_error
    from vibecomfy.requirements import plan, plan_digest
    payload = b"WS2 harmless local-wheel normalization witness\n"
    wheel = tmp_path / "sample-1.0-py3-none-any.whl"
    wheel.write_bytes(payload)
    (tmp_path / "stage").mkdir()
    digests = {"A": hashlib.sha256(payload).hexdigest(),
               "B": hashlib.sha256(payload + b"other bytes\n").hexdigest(),
               "C": hashlib.sha512(payload).hexdigest(), "invalid": "invalid"}
    url = (tmp_path / "stage" / ".." / wheel.name).as_uri()
    if form in {"bare-no-parent", "bare-metadata-parent", "named-metadata-parent"}:
        url = wheel.as_uri()
    elif form == "https-parent":
        url = "https://example.test/fixture/stage/../" + wheel.name
    elif form == "bare-encoded-parent":
        url = url.replace("/stage/../", "/stage/%2E%2E/")
    algorithm = "sha512" if link_value == "C" else "sha256"
    fields = []
    if boundary == "query" or link_value is None or "metadata-parent" in form:
        fields.append("context=" + ("../metadata" if "metadata-parent" in form else "metadata"))
    if link_value is not None:
        fields.append(algorithm + "=" + digests[link_value])
    if boundary == "query" or link_value is None or "metadata-parent" in form:
        fields.append("trace=quiet")
    url += ("?" if boundary == "query" else "#") + "&".join(fields)
    requirement = ("sample @ " if form.startswith("named-") else "") + url
    declaration = requirement + "".join(" --hash=sha256:" + digests[value] for value in option_values)
    source, ref, runner, content = _package_identity_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("package source must not be contacted"))
    before = _snapshot(tmp_path)
    requirements_file = runner.source / "requirements.txt"
    assert _requirements_tree_error(requirements_file, runner.source) is None
    expected_raw = {} if link_value is None else {algorithm: [digests[link_value]]}
    assert Link(url).as_hashes()._allowed == expected_raw
    expected_options = {"sha256": [digests[value] for value in option_values]} if option_values else {}
    expected_effective = {key: list(values) for key, values in expected_options.items()}
    if retained and link_value is not None:
        expected_effective.setdefault(algorithm, []).append(digests[link_value])
    expected_effective = {key: sorted(values) for key, values in expected_effective.items()}
    with PipSession() as session:
        parsed, = parse_requirements(str(requirements_file), session=session)
    assert parsed.requirement == requirement
    assert parsed.options.get("hashes", {}) == expected_options
    direct = install_req_from_line(requirement, user_supplied=True,
                                   hash_options={key: list(values) for key, values in expected_options.items()})
    from_file = install_req_from_parsed_requirement(parsed, user_supplied=True)
    for installed_requirement in (direct, from_file):
        assert installed_requirement.link.url == (url if retained else wheel.as_uri())
        assert installed_requirement.hashes(trust_internet=True)._allowed == expected_effective
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    package, = node["packages"]
    codes = {gap["code"] for gap in result["gaps"]}
    assert package == {"requirement": declaration, "origin": "requirements", "commit": None,
                       "sha256": None if identity is None else digests[identity],
                       "immutable": identity is not None, "size_bytes": None, "observed": "unknown"}
    assert ("package_resolution_unknown" in codes) is (identity is None)
    assert "package_observation_unknown" in codes
    assert not {"source_tree_unavailable", "dependency_tree_incomplete"} & codes
    record, = node["source_tree"]["files"]
    assert record["content"] == content
    assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert record["git_blob"] == subprocess.check_output(
        ["git", "-C", str(runner.source), "rev-parse", "HEAD:requirements.txt"], text=True).strip()
    assert node["source_tree"]["commit"] == ref["commit"]
    assert node["source_tree"]["packages"] == [declaration]
    assert result["inputs"]["added_node_refs"] == [ref]
    approval = approval_record({"repo": ref["url"], "commit": ref["commit"],
                                "requirements_txt": "requirements.txt", "pip_no_deps": []},
                               placement_class="local")
    assert node["approval"]["record"] == approval
    assert node["approval"]["consent_code"] == consent_token(approval)
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert node["source_tree"]["install_py"]["run"] is False
    assert node["action"]["install_py"] == "never"
    assert plan_digest(json.loads(json.dumps(result))) == result["digest"]
    assert wheel.read_bytes() == payload
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == digests["A"]
    assert any("fetch" in argv for argv in runner.calls)
    assert all(call[0] == "git" and "checkout" not in call for call in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("boundary", ["query", "fragment"])
@pytest.mark.parametrize("credential_first", [False, True], ids=["credential-after", "credential-before"])
def test_package_consumer_normalization_never_hides_credentials(tmp_path, boundary, credential_first):
    import traceback
    from vibecomfy.requirements import plan
    digest = hashlib.sha256(b"harmless fixture bytes").hexdigest()
    url = (tmp_path / "stage" / ".." / "sample-1.0-py3-none-any.whl").as_uri()
    fields = ["context=metadata", "sha256=" + digest]
    credential = "access_token=EXAMPLE_SECRET"
    fields.insert(1 if credential_first else len(fields), credential)
    declaration = url + ("?" if boundary == "query" else "#") + "&".join(fields)
    declaration += " --hash=sha256:" + digest
    source, ref, runner, _ = _package_identity_world(tmp_path, declaration)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
             source_inspector=lambda repo, pin, **options: inspect_source(repo, pin, runner=runner, **options))
    assert caught.value.args == ("requirements plan data must not contain inline credentials",)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "EXAMPLE_SECRET" not in "".join(traceback.format_exception(caught.value))
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("fields,selected,requirements,extra,root_file", [
    pytest.param({}, "requirements.txt", ["requirements-only==1"], [], True, id="omitted"),
    pytest.param({"pip_no_deps": []}, None, [], [], True, id="pip-only-empty"),
    pytest.param({"pip_no_deps": ["extra==2"]}, None, [], ["extra==2"], True, id="pip-only"),
    pytest.param({"requirements_txt": None, "pip_no_deps": []}, None, [], [], True, id="explicit-null"),
    pytest.param({"requirements_txt": "requirements.txt", "pip_no_deps": []},
                 "requirements.txt", ["requirements-only==1"], [], True, id="explicit-root"),
    pytest.param({"pip_no_deps": ["z-last==2", "a-first==1", "z-last==2"]},
                 None, [], ["z-last==2", "a-first==1", "z-last==2"], True, id="pip-only-ordered"),
    pytest.param({"requirements_txt": "deps/selected.txt",
                  "pip_no_deps": ["z-last==2", "a-first==1", "z-last==2"]},
                 "deps/selected.txt", ["selected-only==3"],
                 ["z-last==2", "a-first==1", "z-last==2"], True, id="alternate-ordered"),
    pytest.param({}, None, [], [], False, id="omitted-no-root"),
])
def test_rs1_2_recipe_agrees_with_pinned_source_and_installer(
        tmp_path, monkeypatch, fields, selected, requirements, extra, root_file):
    import json
    import sys

    from vibecomfy.node_approvals import approval_record, consent_token, require_approved_nodes
    from vibecomfy.node_packs import LockEntry, _install
    from vibecomfy.node_recipes import recipe_sha256
    from vibecomfy.requirements import plan, plan_digest

    files = {
        "deps/selected.txt": "selected-only==3\n",
        "__init__.py": "raise AssertionError('source must not execute')\n"
                       "NODE_CLASS_MAPPINGS = {'RecipeSelectionFixture': object}\n",
        "install.py": "raise AssertionError('install.py must not execute')\n",
    }
    if root_file:
        files["requirements.txt"] = "requirements-only==1\n"
    upstream, commit = _commit(tmp_path, files)
    tree = subprocess.check_output(
        ["git", "-C", str(upstream), "rev-parse", "HEAD^{tree}"], text=True).strip()
    workflow = tmp_path / "workflow.json"
    workflow.write_text(json.dumps({"1": {"class_type": "RecipeSelectionFixture", "inputs": {}}}))
    root = tmp_path / "selected-target"
    root.mkdir()
    target = {"root": str(root), "python": sys.executable, "placement_class": "local",
              "location": "local", "owner": "astrid", "layout": "managed",
              "comfyui_root": str(root / "ComfyUI"), "models_root": str(root / "models"),
              "custom_nodes_root": str(root / "ComfyUI/custom_nodes")}
    ref = {"slug": "ExamplePack", "source": "git", "url": REPO, "commit": commit, **fields}
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *a, **k: [])
    monkeypatch.setattr(_install, "get_known_node_packs", lambda *a, **k: [])
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("network not allowed"))
    git_runner = LocalGit(upstream)
    options_seen = []

    def source_reader(repo, pin, **options):
        options_seen.append(options)
        return inspect_source(repo, pin, runner=git_runner, **options)

    # The pip runner writes only synthetic reports in the installer's scratch
    # directory; no command is executed and the selected target is untouched.
    constraint = tmp_path / "fixture-constraints.txt"
    constraint.write_text("")
    monkeypatch.setattr(_install, "_protected_runtime_packages", lambda *a, **k: {})
    before = _snapshot(tmp_path)
    result = plan(workflow, target=target, added_node_refs=[ref], source_inspector=source_reader)
    item, = [row for row in result["requirements"] if row["kind"] == "node"]
    expected_recipe = {"requirements_txt": selected, "pip_no_deps": extra}
    expected_node = {"repo": REPO, "commit": commit, **expected_recipe}
    expected_record = approval_record(expected_node, placement_class="local")
    assert result["inputs"]["added_node_refs"] == [ref]
    assert item["recipe"] == expected_recipe
    assert item["node"] == expected_node
    assert item["recipe_sha256"] == recipe_sha256(expected_recipe) == expected_record["recipe_sha256"]
    if selected is None and not extra:
        assert item["recipe_sha256"] == "ca251b9b0b6bf9d50fd6c8cedf80489d8cf28e49806dfd028eee12d2e008c340"
    assert item["approval"]["record"] == expected_record
    assert item["approval"]["consent_code"] == consent_token(expected_record)
    assert item["approval"]["state"] == "needs_approval"
    assert item["approval"]["runtime_grant"] == "not_observed"
    evidence = item["source_tree"]
    assert evidence["commit"] == commit and evidence["tree"] == tree
    assert evidence["recipe"] == {"requirements_txt": selected, "pip_no_deps": []}
    assert evidence["packages"] == requirements
    assert [row["path"] for row in evidence["files"]] == ([selected] if selected else [])
    if selected is not None:
        observed, = evidence["files"]
        assert observed["content"] == files[selected]
        assert observed["sha256"] == hashlib.sha256(files[selected].encode()).hexdigest()
    assert evidence["install_py"]["run"] is False
    assert [(row["origin"], row["requirement"]) for row in item["packages"]] == (
        [("requirements", value) for value in requirements]
        + [("pip_no_deps", value) for value in extra])
    assert not {"source_tree_unavailable", "dependency_tree_incomplete",
                "recipe_file_unobserved", "node_class_unresolved"} & {g["code"] for g in result["gaps"]}
    assert item["action"]["install_py"] == "never"
    assert result["digest"] == plan_digest(result)
    accepted = plan(workflow, target=target, added_node_refs=[ref],
                    source_inspector=source_reader, approvals=[expected_record])
    approved_item, = [row for row in accepted["requirements"] if row["kind"] == "node"]
    assert approved_item["approval"]["state"] == "record_matches"
    assert approved_item["approval"]["record"] == expected_record
    assert approved_item["recipe"] == item["recipe"]
    assert approved_item["source_tree"] == evidence
    assert approved_item["packages"] == item["packages"]
    assert accepted["digest"] == plan_digest(accepted) != result["digest"]
    assert options_seen == ([{"requirements_txt": selected}] if fields else [{}]) * 2
    assert require_approved_nodes([approved_item["node"]], [expected_record],
                                  placement_class="local") == [expected_record]

    # Reconstruct the existing installer's LockEntry from the approved node,
    # never from the source inspector's dependency-file discovery.
    node = approved_item["node"]
    entry = LockEntry(name=ref["slug"], url=node["repo"], commit=node["commit"],
                      requirements_txt=node["requirements_txt"],
                      pip_no_deps=tuple(node["pip_no_deps"]))
    calls = []

    def record_pip(argv, **kwargs):
        assert argv[:5] == [sys.executable, "-I", "-m", "pip", "install"]
        assert not Path(kwargs["cwd"]).is_relative_to(upstream)
        arguments = list(argv[5:])
        dry_run = arguments[:1] == ["--dry-run"]
        if dry_run:
            assert arguments[1] == "--report"
            Path(arguments[2]).write_text('{"install":[]}')
            arguments = arguments[3:]
        assert arguments[:2] == ["--constraint", str(constraint)]
        calls.append((dry_run, arguments[2:]))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    constraint_token = _install._ACTIVE_PIP_CONSTRAINT.set(constraint)
    runtime_token = _install._ACTIVE_RUNTIME_REQUIREMENTS.set(())
    try:
        assert _install._install_pack_pip_packages(
            entry.name, None, record_pip, restore_entry=entry, install_dir=upstream) is None
    finally:
        _install._ACTIVE_RUNTIME_REQUIREMENTS.reset(runtime_token)
        _install._ACTIVE_PIP_CONSTRAINT.reset(constraint_token)
    steps = ([["-r", str((upstream / selected).resolve())]] if selected else [])
    steps.extend(["--no-deps", value] for value in extra)
    assert calls == ([(True, step) for step in steps]
                     + [(dry_run, step) for step in steps for dry_run in (True, False)])
    assert all(call[0] == "git" and "checkout" not in call for call in git_runner.calls)
    assert not git_runner.temporary.exists()
    assert _snapshot(tmp_path) == before
    assert not list(root.iterdir())


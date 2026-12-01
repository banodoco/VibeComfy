"""RS1.3: match dependency identity to pip's actual consumption mode."""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from tests.test_requirements_sources import _package_identity_world, _snapshot
from vibecomfy.node_approvals import approval_record, consent_token
from vibecomfy.requirements import plan, plan_digest
from vibecomfy.requirements._plan import _package, _validate_recipe_packages
from vibecomfy.requirements._sources import inspect_source


SHA = "a" * 64
WHEEL = "sample @ https://example.test/sample-1-py3-none-any.whl"


@pytest.mark.parametrize("declaration,requirement,options,digest,individual_valid", [
    pytest.param("sample==1 --hash=sha256:" + SHA, "sample==1",
                 {"hashes": {"sha256": [SHA]}}, SHA, False, id="named-hash"),
    pytest.param(WHEEL + " --hash=sha256:" + SHA, WHEEL,
                 {"hashes": {"sha256": [SHA]}}, SHA, False, id="direct-hash"),
    pytest.param("sample==1 --config-settings=build=fast", "sample==1",
                 {"config_settings": {"build": "fast"}}, None, False, id="config-setting"),
    pytest.param(WHEEL + "#sha256=" + SHA, WHEEL + "#sha256=" + SHA,
                 {}, SHA, True, id="fragment-control"),
])
@pytest.mark.parametrize("origin", ["requirements", "pip_no_deps"])
def test_rs1_3_package_consumption_matches_pip(
        tmp_path, monkeypatch, declaration, requirement, options, digest, individual_valid, origin):
    from pip._internal.exceptions import InstallationError
    from pip._internal.network.session import PipSession
    from pip._internal.req.constructors import install_req_from_line, install_req_from_parsed_requirement
    from pip._internal.req.req_file import parse_requirements

    source, ref, runner, content = _package_identity_world(tmp_path, declaration)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("no package downloads"))
    # Bind the original ordered arguments, including duplicate entries.
    args = ["z-last==2", "a-first==1", "z-last==2"]
    if origin == "pip_no_deps":
        ref["requirements_txt"] = None
        args = [args[0], declaration, args[1], declaration, args[2]]
    ref["pip_no_deps"] = args
    recipe = {"requirements_txt": ref["requirements_txt"], "pip_no_deps": args}
    node_identity = {"repo": ref["url"], "commit": ref["commit"], **recipe}
    original_ref = copy.deepcopy(ref)
    approved = approval_record(node_identity, placement_class="local")
    original_approved = copy.deepcopy(approved)
    expected_recipe_hash = hashlib.sha256(
        json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()
    assert approved["recipe_sha256"] == expected_recipe_hash
    before = _snapshot(tmp_path)

    if origin == "requirements":
        with PipSession() as session:
            parsed, = parse_requirements(str(runner.source / "requirements.txt"), session=session)
        assert parsed.requirement == requirement
        assert parsed.options == options
        consumed = install_req_from_parsed_requirement(parsed, user_supplied=True)
    elif not individual_valid:
        # The real installer supplies the whole original string as one argv
        # element, not the requirements-file parser's separated requirement.
        with pytest.raises(InstallationError):
            install_req_from_line(declaration, user_supplied=True)
        with pytest.raises(ValueError, match="individual pip requirement"):
            _validate_recipe_packages(recipe)
        with pytest.raises(ValueError, match="individual pip requirement"):
            _package(declaration, origin)
        with pytest.raises(ValueError, match="requirements plan could not be produced"):
            plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                 approvals=[approved], source_inspector=lambda *a, **k: pytest.fail("must refuse before source lookup"))
        assert not runner.calls
        assert ref == original_ref
        assert approved == original_approved
        assert _snapshot(tmp_path) == before
        return
    else:
        consumed = install_req_from_line(declaration, user_supplied=True)

    assert consumed.hashes(trust_internet=True)._allowed == ({"sha256": [digest]} if digest else {})
    result = plan(source, target={"placement_class": "local"}, added_node_refs=[ref],
                  approvals=[approved],
                  source_inspector=lambda repo, pin, **kw: inspect_source(repo, pin, runner=runner, **kw))
    node, = [item for item in result["requirements"] if item["kind"] == "node"]
    expected = [(value, "pip_no_deps") for value in args]
    if origin == "requirements":
        expected.insert(0, (declaration, "requirements"))
        record, = node["source_tree"]["files"]
        assert record["content"] == content
        assert record["sha256"] == hashlib.sha256(content.encode()).hexdigest()
        assert node["source_tree"]["packages"] == [declaration]
    else:
        assert node["source_tree"]["packages"] == node["source_tree"]["files"] == []
    assert [(row["requirement"], row["origin"]) for row in node["packages"]] == expected
    selected = [row for row in node["packages"] if row["requirement"] == declaration]
    assert len(selected) == (1 if origin == "requirements" else 2)
    assert all(row == {"requirement": declaration, "origin": origin, "commit": None,
                       "sha256": digest, "immutable": bool(digest), "size_bytes": None,
                       "observed": "unknown"} for row in selected)
    assert node["recipe"] == recipe
    assert node["node"] == node_identity
    assert node["recipe_sha256"] == expected_recipe_hash
    assert node["approval"]["record"] == approved == original_approved
    assert node["approval"]["consent_code"] == consent_token(approved)
    assert node["approval"]["state"] == "record_matches"
    assert node["approval"]["runtime_grant"] == "not_observed"
    assert node["action"]["install_py"] == "never"
    assert ref == original_ref
    assert result["inputs"]["added_node_refs"] == [original_ref]
    assert plan_digest(result) == result["digest"]
    assert "source_tree_unavailable" not in {gap["code"] for gap in result["gaps"]}
    assert any("fetch" in argv for argv in runner.calls)
    assert not runner.temporary.exists()
    assert _snapshot(tmp_path) == before


def test_rs1_3_quoted_marker_is_not_an_individual_option(monkeypatch):
    from pip._internal.req.constructors import install_req_from_line

    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("no package downloads"))
    declaration = "sample==1 ; platform_release != 'public --hash=sha256:" + SHA + "'"
    recipe = {"pip_no_deps": [declaration, declaration]}
    consumed = install_req_from_line(declaration, user_supplied=True)
    assert str(consumed.markers) == 'platform_release != "public --hash=sha256:' + SHA + '"'
    assert consumed.hashes(trust_internet=True)._allowed == {}
    _validate_recipe_packages(recipe)
    assert recipe["pip_no_deps"] == [declaration, declaration]
    assert _package(declaration, "pip_no_deps") == {
        "requirement": declaration, "origin": "pip_no_deps", "commit": None,
        "sha256": None, "immutable": False, "size_bytes": None, "observed": "unknown",
    }

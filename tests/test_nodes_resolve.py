"""`vibecomfy nodes resolve`: read-only candidate proposals, proved offline."""
from __future__ import annotations

import json
from dataclasses import dataclass

from vibecomfy.node_packs._resolver import (
    GIT_SHA_LENGTH,
    LFS_OID_LENGTH,
    UNVERIFIED_DIGEST,
    resolve_candidates,
)

COMMIT = "a" * GIT_SHA_LENGTH
LFS_OID = "b" * LFS_OID_LENGTH
SHA1_BLOB = "c" * GIT_SHA_LENGTH
HF_URL = "https://huggingface.co/example/models"
PACK = "https://github.com/example/pack"


@dataclass(frozen=True)
class FakeRef:
    source: str
    commit: str | None


@dataclass(frozen=True)
class FakeResolution:
    ref: FakeRef


def ref_for(mapping):
    def resolve_pack(class_type: str) -> FakeResolution:
        if class_type not in mapping:
            raise LookupError(f"no pack for {class_type}")
        return FakeResolution(mapping[class_type])

    return resolve_pack


def test_classes_sharing_a_source_collapse_to_one_proposal():
    report = resolve_candidates(
        classes=["UnknownA", "UnknownB", "UnknownC"],
        resolve_pack=ref_for({
            "UnknownA": FakeRef(PACK, COMMIT),
            "UnknownB": FakeRef(PACK, COMMIT),
            "UnknownC": FakeRef("https://github.com/example/other", COMMIT),
        }),
        ls_remote=lambda repo, ref: ref,
    )
    assert [(p.repo, p.classes) for p in report.classes] == [
        (PACK, ("UnknownA", "UnknownB")),
        ("https://github.com/example/other", ("UnknownC",)),
    ]
    assert all(len(p.commit) == GIT_SHA_LENGTH for p in report.classes)
    assert report.refused == ()


def test_a_commit_git_ls_remote_does_not_confirm_is_refused():
    report = resolve_candidates(
        classes=["UnknownA"],
        resolve_pack=ref_for({"UnknownA": FakeRef(PACK, COMMIT)}),
        ls_remote=lambda repo, ref: None,
    )
    assert report.classes == ()
    assert [r.reason for r in report.refused] == [f"git ls-remote does not confirm commit {COMMIT}"]


def test_a_class_with_no_commit_is_refused():
    report = resolve_candidates(
        classes=["UnknownA"],
        resolve_pack=ref_for({"UnknownA": FakeRef(PACK, None)}),
        ls_remote=lambda repo, ref: ref,
    )
    assert report.classes == ()
    assert report.refused[0].reason == "resolved pack names no 40-hex commit"


def test_an_unresolvable_class_is_refused_not_raised():
    report = resolve_candidates(classes=["Mystery"], resolve_pack=ref_for({}))
    assert report.classes == ()
    assert report.refused[0].kind == "class"
    assert report.refused[0].reason.startswith("unresolved:")


def test_a_non_lfs_sha1_blob_entry_is_refused_explicitly():
    report = resolve_candidates(
        models=[HF_URL],
        hf_tree=lambda _url: [{"type": "file", "path": "weights.bin", "oid": SHA1_BLOB}],
    )
    assert report.models == ()
    assert report.refused[0].kind == "model"
    assert report.refused[0].reason.startswith("non-LFS SHA-1 blob entry")


def test_an_lfs_entry_becomes_an_unverified_digest_proposal():
    report = resolve_candidates(
        models=[HF_URL],
        hf_tree=lambda _url: [
            {"type": "directory", "path": "nested"},
            {"type": "file", "path": "model.safetensors", "lfs": {"oid": LFS_OID, "size": 10}},
        ],
    )
    assert report.refused == ()
    proposal = report.models[0]
    assert proposal.hf_url == f"{HF_URL}/model.safetensors"
    assert proposal.lfs_oid == LFS_OID
    assert proposal.digest_status == UNVERIFIED_DIGEST
    assert proposal.to_dict()["digest_status"] == "unverified remote digest"


def test_a_failed_hugging_face_lookup_is_refused():
    def hf_tree(_url: str):
        raise RuntimeError("offline")

    report = resolve_candidates(models=[HF_URL], hf_tree=hf_tree)
    assert report.models == ()
    assert report.refused[0].reason.startswith("Hugging Face tree lookup failed:")


def test_resolution_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    resolve_candidates(
        classes=["UnknownA"],
        models=[HF_URL],
        resolve_pack=ref_for({"UnknownA": FakeRef(PACK, COMMIT)}),
        ls_remote=lambda repo, ref: ref,
        hf_tree=lambda _url: [{"type": "file", "path": "w.bin", "lfs": {"oid": LFS_OID}}],
    )
    assert list(tmp_path.rglob("*")) == []


def test_json_payload_shape_is_stable():
    report = resolve_candidates(
        classes=["UnknownA"],
        models=[HF_URL],
        resolve_pack=ref_for({"UnknownA": FakeRef(PACK, COMMIT)}),
        ls_remote=lambda repo, ref: ref,
        hf_tree=lambda _url: [{"type": "file", "path": "w.bin", "lfs": {"oid": LFS_OID}}],
    )
    payload = json.loads(json.dumps(report.to_dict()))
    assert set(payload) == {"classes", "models", "refused"}
    assert payload["classes"][0] == {"repo": PACK, "commit": COMMIT, "classes": ["UnknownA"]}
    assert payload["models"][0] == {
        "hf_url": f"{HF_URL}/w.bin",
        "lfs_oid": LFS_OID,
        "digest_status": UNVERIFIED_DIGEST,
    }


def test_the_cli_registers_a_read_only_resolve_subcommand():
    import argparse

    from vibecomfy.commands.nodes import register

    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["nodes", "resolve", "--class", "UnknownA", "--model", HF_URL, "--json"])
    assert args.func.__name__ == "_cmd_nodes_resolve"
    assert args.class_type == ["UnknownA"]
    assert args.model == [HF_URL]
    assert args.json is True


def test_the_cli_prints_the_report(monkeypatch, capsys):
    import argparse

    import vibecomfy.commands.nodes as nodes
    import vibecomfy.node_packs._resolver as resolver

    monkeypatch.setattr(
        resolver,
        "resolve_candidates",
        lambda **_: resolver.ResolveReport(
            classes=(resolver.ClassProposal(PACK, COMMIT, ("UnknownA",)),),
        ),
    )
    parser = argparse.ArgumentParser()
    nodes.register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["nodes", "resolve", "--class", "UnknownA"])
    assert args.func(args) == 0
    assert f"{PACK}@{COMMIT} -> UnknownA" in capsys.readouterr().out

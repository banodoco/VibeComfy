"""Read-only HOLD-5 boundary evidence; no Agent dependency or public API added.

Run with the VibeComfy test interpreter and --agent-source pointing to a clean
complete checkout of AGENT_HEAD. The typed projection below is a proposal
demonstrator only: plan() does not expose it. It makes a distinct plan/digest
before transport; it never rehashes Agent's redacted output. Only two declared
integer inputs are public; other workflow metadata is omitted but stays bound
by source/semantic hashes. Approval fields and the full golden contracts are
preserved. No CLI, target, grant or apply runs.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile


AGENT_HEAD = "5c0bb641d0ec6320e0306657d09798fa7fff6e19"
ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).resolve().parent
PUBLIC_INPUT_NAMES = {"tokenizer", "max_tokens", "token_count", "credential_ref", "credential_scope"}
PUBLIC_COUNTS = ("max_tokens", "token_count")
PROJECTION_SCHEMA = "vibecomfy.public-workflow-counts.proposal.v1"
BINDING_DOMAIN = b"vibecomfy.public-workflow-binding.proposal.v1\0"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def proposed_input_projection(value, digest):
    """Evidence for an opt-in, versioned projection; NOT a production entrypoint."""
    assert digest(value) == value["digest"]  # Validate the unencoded input first.
    binding = value["workflow"]
    # This proposal covers JSON FILE only. ENTRY metadata, Python admission and
    # in-memory IR need their own agreed projection; do not silently flatten them.
    if (binding["kind"] != "file" or set(binding) != {"kind", "members", "semantic"}
            or len(binding["members"]) != 1 or binding["members"][0]["name"] != "workflow.json"):
        raise ValueError("proposal requires a bound JSON workflow file")
    semantic = binding["semantic"]
    if not isinstance(semantic, dict) or not isinstance(semantic.get("nodes"), list):
        raise ValueError("proposal requires admitted JSON semantics")
    nodes = []
    for index, node in enumerate(semantic["nodes"]):
        public = []
        supplied = node.get("inputs", {})
        for name in PUBLIC_COUNTS:
            if name not in supplied:
                continue
            count = supplied[name]
            if type(count) is not int or not 0 <= count <= 2**53 - 1:
                raise ValueError("public count input requires a nonnegative JSON-safe integer")
            public.append({"name": name, "kind": "nonnegative_integer", "value": count})
        nodes.append({"index": index, "public_inputs": public})
    result = copy.deepcopy(value)
    result["workflow"]["semantic"] = {
        "schema": PROJECTION_SCHEMA,
        "source_semantic_sha256": hashlib.sha256(BINDING_DOMAIN + canonical(semantic)).hexdigest(),
        "node_count": len(nodes), "nodes": nodes,
    }
    result["digest"] = digest(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-source", required=True, type=Path)
    parser.add_argument("--vibe-head", help="Require this exact clean published producer checkout")
    args = parser.parse_args()
    agent = args.agent_source.resolve()
    assert git(agent, "rev-parse", "HEAD") == AGENT_HEAD
    assert not git(agent, "status", "--porcelain"), "Agent evidence checkout must be clean"
    if args.vibe_head:
        assert git(ROOT, "rev-parse", "HEAD") == args.vibe_head
        assert not git(ROOT, "status", "--porcelain"), "Producer checkout must be clean"
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(ROOT), str(agent)]
    import vibecomfy.requirements as producer
    import astrid.core.contracts.errors as errors
    import astrid.core.generation.requirements as consumer
    from astrid.core.generation.preflight import (
        GenerationReadinessError, generation_error, readiness_envelope,
    )
    assert Path(producer.__file__).resolve().is_relative_to(ROOT)
    assert Path(consumer.__file__).resolve().is_relative_to(agent)
    assert Path(errors.__file__).resolve().is_relative_to(agent)

    issue = {"code": "unknown_input", "severity": "error",
             "message": "Blocked transport witness", "details": {},
             "fix_ids": ["review_public_input"]}
    fix = {"id": "review_public_input", "who": "human", "scope": "read_only",
           "instruction": {"step": "Review the selected public workflow input.",
                           "then_argv": ["astrid", "generate", "preview", "public-fields.workflow.api.json"]},
           "details": {}}

    def transport(value):
        before = copy.deepcopy(value)
        assert producer.plan_digest(value) == value["digest"]
        assert errors.redact_credential_data(value) == value
        assert consumer._public_plan(value, producer.plan_digest) == value
        normal = consumer.preview_envelope(value, entry=None, target=value["target"])
        assert json.loads(json.dumps(normal))["plan"] == before
        assert errors.redact_credential_data(normal)["plan"] == before
        try:
            consumer.preview_envelope(value, entry=None, target=value["target"], issues=[issue], fixes=[fix])
        except GenerationReadinessError as blocked:
            serialized = blocked.to_envelope()
        else:
            raise AssertionError("blocked transport did not refuse")
        assert serialized["plan"] == before
        assert producer.plan_digest(serialized["plan"]) == before["digest"]
        assert generation_error(serialized).to_envelope()["plan"] == before
        assert value == before

    raw = producer.plan(FIXTURES / "public-fields.workflow.api.json", target={"placement_class": "local"})
    redacted = errors.redact_credential_data(raw)
    original_inputs = raw["workflow"]["semantic"]["nodes"][0]["inputs"]
    redacted_inputs = redacted["workflow"]["semantic"]["nodes"][0]["inputs"]
    changed_names = sorted(name for name in original_inputs if original_inputs[name] != redacted_inputs[name])
    assert changed_names == sorted(PUBLIC_INPUT_NAMES)
    for call in (
        lambda: consumer._public_plan(raw, producer.plan_digest),
        lambda: consumer.preview_envelope(raw, entry=None, target=raw["target"]),
    ):
        try:
            call()
        except ValueError as exc:
            assert str(exc) == "requirements producer returned non-public plan data"
        else:
            raise AssertionError("current ordinary-field contract unexpectedly accepted")
    unvalidated = readiness_envelope(entry=None, target=raw["target"], issues=[issue], fixes=[fix], plan=raw)
    changed_error = GenerationReadinessError(unvalidated).to_envelope()["plan"]
    assert changed_error != raw
    assert producer.plan_digest(changed_error) != raw["digest"]

    proposal = proposed_input_projection(raw, producer.plan_digest)
    assert proposal == json.loads((FIXTURES / "public-fields.expected-proposal.json").read_text())
    assert proposal["digest"] != raw["digest"]
    assert proposal["workflow"]["members"] == raw["workflow"]["members"]
    for field in set(raw) - {"workflow", "digest"}:
        assert proposal[field] == raw[field]
    projected_semantic = proposal["workflow"]["semantic"]
    assert projected_semantic["nodes"] == [{"index": 0, "public_inputs": [
        {"name": "max_tokens", "kind": "nonnegative_integer", "value": 12},
        {"name": "token_count", "kind": "nonnegative_integer", "value": 4},
    ]}]
    public_json = json.dumps(proposal)
    for omitted in ("public/tokenizer", "provider/account-1", "model-read", "model(inputs)",
                    "UNCLASSIFIED_OPAQUE_VALUE", "https://example.test/docs?download=true#weights"):
        assert omitted not in public_json
    independent_digest = hashlib.sha256(b"vibecomfy.requirements-plan.v1\0" + canonical(
        {key: item for key, item in proposal.items() if key != "digest"})).hexdigest()
    assert proposal["digest"] == independent_digest
    transport(proposal)
    for name in ("sam.expected-plan.json", "local.expected-plan.json"):
        golden = json.loads((FIXTURES / name).read_text())
        transport(golden)
        projected = proposed_input_projection(golden, producer.plan_digest)
        for field in set(golden) - {"workflow", "digest"}:
            assert projected[field] == golden[field]  # Includes all P56 records/codes.
        assert projected["workflow"]["members"] == golden["workflow"]["members"]
        transport(projected)

    # Named credentials still refuse BEFORE a projection can move their keys.
    negatives = [{"api_key": "EXAMPLE_SECRET"},
                 {"url": "https://example.test/books/O'Reilly.bin?token=EXAMPLE_SECRET"}]
    with tempfile.TemporaryDirectory(prefix="ws2-public-field-witness-") as temporary:
        source = Path(temporary) / "workflow.json"
        for inputs in negatives:
            source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": inputs}}))
            try:
                producer.plan(source, target={"placement_class": "local"})
            except ValueError as exc:
                assert "EXAMPLE_SECRET" not in str(exc)
            else:
                raise AssertionError("credential source was admitted")
        # A nonpublic value stays omitted, but changing it still changes both
        # the source binding and producer digest. This is not a loss of identity.
        changed = json.loads((FIXTURES / "public-fields.workflow.api.json").read_text())
        changed["1"]["inputs"]["note"] = "DIFFERENT_UNCLASSIFIED_VALUE"
        source.write_text(json.dumps(changed))
        second = proposed_input_projection(producer.plan(source, target=raw["target"]), producer.plan_digest)
        assert second["workflow"]["semantic"]["nodes"] == projected_semantic["nodes"]
        assert second["workflow"]["members"] != proposal["workflow"]["members"]
        assert second["workflow"]["semantic"]["source_semantic_sha256"] != projected_semantic["source_semantic_sha256"]
        assert second["digest"] != proposal["digest"]
        assert "DIFFERENT_UNCLASSIFIED_VALUE" not in json.dumps(second)
        transport(second)
        for bad_count in (True, -1, 1.5, "12", 2**53):
            changed["1"]["inputs"]["max_tokens"] = bad_count
            source.write_text(json.dumps(changed))
            actual = producer.plan(source, target=raw["target"])
            try:
                proposed_input_projection(actual, producer.plan_digest)
            except ValueError as exc:
                assert str(exc) == "public count input requires a nonnegative JSON-safe integer"
            else:
                raise AssertionError("untyped public count was admitted")
    assert errors.redact_credential_data(negatives[0]) != negatives[0]
    assert not git(agent, "status", "--porcelain")
    if args.vibe_head:
        assert not git(ROOT, "status", "--porcelain")
    print(json.dumps({
        "agent_head": AGENT_HEAD, "producer_head": git(ROOT, "rev-parse", "HEAD"),
        "producer_dirty": bool(git(ROOT, "status", "--porcelain")),
        "current_public_plan": "refused", "current_preview_envelope": "refused",
        "redacted_public_input_names": changed_names,
        "unvalidated_blocked_serialization": "changes_plan_and_invalidates_digest",
        "proposal_only": PROJECTION_SCHEMA,
        "public_count_names": list(PUBLIC_COUNTS),
        "proposal_digest": proposal["digest"],
        "proposal_normal_and_blocked_transport": "exact_content_and_producer_digest_preserved",
        "full_golden_replays": 2, "projected_golden_replays": 2,
        "credential_refusals": 2, "invalid_public_count_refusals": 5,
        "unclassified_workflow_values": "omitted_from_proposal_but_bound_by_source_and_semantic_hashes",
        "claims_left": "workflow.semantic representation/opt-in contract, credential references, non-JSON inputs, actual CLI join and current-base hosted proof",
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

"""Attribution for workflows whose final sinks share one class.

A workflow with two ``SaveVideo`` sinks (Mozart's dual SaveVideo + H3
FunControl graph: nodes 16 and 18) reports two artifacts under one
``output_type``.  Nothing about the artifact path then identifies the declared
output, so attribution is keyed on the Comfy node that produced the artifact
and the reported port has to stay distinct per output.
"""

from __future__ import annotations

import importlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Mapping

import pytest

import vibecomfy.runtime.session as session_module
from tests.test_runtime_run import _approved, _successful_history
from vibecomfy.porting.import_service import import_workflow_bytes
from vibecomfy.security.provenance import Provenance
from vibecomfy.workflow import VibeNode, VibeOutput, VibeWorkflow, WorkflowSource
from vibecomfy.workflow_bundle import load_bundle

runtime_run_module = importlib.import_module("vibecomfy.runtime.run")

# The live graph the failure was observed on.  The test is skipped where that
# repository is not checked out; the hermetic fixtures above cover the same
# shape.
MOZART_POSE_ONLY_API = Path(
    "/Users/peteromalley/Documents/2nd-Renaissance-Man/projects/"
    "mozart-facial-choreography/workflows/mozart_exp1_pose_only.api.json"
)

_SINKS = (("16", "pose.mp4"), ("18", "overlay.mp4"))


def _comfy_history(output_directory: Path, filenames: Mapping[str, str]) -> dict[str, Any]:
    """Return Comfy history outputs keyed by sink node, as the server reports them."""
    return {
        node_id: {
            "gifs": [
                {
                    "filename": filename,
                    "subfolder": "",
                    "type": "output",
                    "format": "video/h264-mp4",
                }
            ]
        }
        for node_id, filename in filenames.items()
    }


def _write_sinks(root: Path, filenames: Mapping[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for filename in filenames.values():
        (root / filename).write_bytes(f"{filename}-bytes".encode())


def _unnamed_declarations() -> list[dict[str, Any]]:
    """Declarations exactly as API ingest derives them: no authored name."""
    return [
        {
            "declaration_ordinal": ordinal,
            "node_id": node_id,
            "output_type": "SaveVideo",
            "name": None,
            "artifact_kind": None,
            "mime_type": None,
            "filename_prefix": None,
            "expected_cardinality": None,
        }
        for ordinal, (node_id, _filename) in enumerate(_SINKS)
    ]


def _managed_fixture(tmp_path: Path) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build run metadata whose artifacts come from the real Comfy-history reader."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    comfy_output = tmp_path / "comfy-output"
    filenames = {node_id: filename for node_id, filename in _SINKS}
    _write_sinks(comfy_output, filenames)
    history = _comfy_history(comfy_output, filenames)
    artifacts = session_module._artifact_records(
        history,
        adapter_kind="managed",
        adapter_endpoint=None,
        output_directory=comfy_output,
    )
    metadata: dict[str, Any] = {
        "run_id": "producer-run-multi-output",
        "task_id": "task-multi-output",
        "attempt_id": "attempt-multi-output",
        "workflow_id": "mozart-exp1-pose-only",
        "inputs": {"prompt": "two sinks"},
        "created": "2026-12-18T00:00:00+00:00",
        "prompt_id": "prompt-multi-output",
        "queued": {"prompt_id": "prompt-multi-output"},
        "comfy_outputs": history,
        "declared_outputs": _unnamed_declarations(),
        # A graph-derived manifest has no name to attribute to: both artifacts
        # stay unmapped, which is what made attribution fall over.
        "artifact_manifest": {"schema_version": 1, "by_output": {}, "unmapped": list(filenames.values()), "attribution": []},
        "artifacts": artifacts,
        "media_validation": {"status": "not_required"},
        "log_provenance": {"available": True, "path": "comfy.log"},
        "runtime_dependency": {"status": "matching"},
    }
    attempt = {"run_id": metadata["run_id"], "prompt_id": metadata["prompt_id"]}
    evidence = {"queue_acceptance": {"status": "accepted", "prompt_id": metadata["prompt_id"]}}
    return run_dir, metadata, attempt, evidence


def test_managed_result_attributes_two_savevideo_sinks_by_node_id(tmp_path: Path) -> None:
    run_dir, metadata, attempt, evidence = _managed_fixture(tmp_path)
    assert [artifact["node_id"] for artifact in metadata["artifacts"]] == ["16", "18"]

    payload, unavailable = session_module._build_managed_generation_result(
        run_dir=run_dir,
        metadata=metadata,
        attempt_bundle=attempt,
        evidence=evidence,
    )

    assert unavailable == {}
    assert payload is not None
    rows = payload["outputs"]
    assert [row["ordinal"] for row in rows] == [0, 1]
    assert [row["output_port"] for row in rows] == ["SaveVideo_16", "SaveVideo_18"]
    assert [row["producer_output_id"] for row in rows] == [
        "vibecomfy:SaveVideo_16:0",
        "vibecomfy:SaveVideo_18:1",
    ]
    assert [row["media_type"] for row in rows] == ["video/mp4", "video/mp4"]
    assert [row["path"] for row in rows] == ["outputs/pose.mp4", "outputs/overlay.mp4"]
    assert rows[0]["sha256"] == session_module.hashlib.sha256(b"pose.mp4-bytes").hexdigest()
    assert rows[1]["sha256"] == session_module.hashlib.sha256(b"overlay.mp4-bytes").hexdigest()
    assert payload["outcomes"] == {
        "execution": {"status": "succeeded"},
        "retrieval": {"status": "succeeded"},
        "verification": {"status": "succeeded"},
        "publication": {"status": "not_started"},
    }


def test_managed_result_refuses_two_declarations_on_one_node(tmp_path: Path) -> None:
    """An unresolved collision is refused, never silently attributed to the first."""
    run_dir, metadata, attempt, evidence = _managed_fixture(tmp_path)
    duplicated = dict(metadata["declared_outputs"][1])
    metadata["declared_outputs"] = [
        metadata["declared_outputs"][0],
        {**duplicated, "node_id": "16", "declaration_ordinal": 1},
    ]

    payload, unavailable = session_module._build_managed_generation_result(
        run_dir=run_dir,
        metadata=metadata,
        attempt_bundle=attempt,
        evidence=evidence,
    )

    assert payload is None
    assert unavailable["reason"] == "artifact attribution did not resolve to one declared VibeOutput"


def test_managed_result_still_attributes_name_only_records(tmp_path: Path) -> None:
    """Records written before artifacts carried a node keep the name-based path."""
    run_dir, metadata, attempt, evidence = _managed_fixture(tmp_path)
    for artifact in metadata["artifacts"]:
        artifact.pop("node_id", None)
        artifact["descriptor"].pop("node_id", None)
    metadata["artifact_manifest"]["attribution"] = [
        {"path": artifact["reported_path"], "output": name, "method": "filename_prefix"}
        for artifact, name in zip(metadata["artifacts"], ("pose", "overlay"), strict=True)
    ]
    for declaration, name in zip(metadata["declared_outputs"], ("pose", "overlay"), strict=True):
        declaration["name"] = name

    payload, unavailable = session_module._build_managed_generation_result(
        run_dir=run_dir,
        metadata=metadata,
        attempt_bundle=attempt,
        evidence=evidence,
    )

    assert unavailable == {}
    assert payload is not None
    assert [row["output_port"] for row in payload["outputs"]] == ["pose", "overlay"]


def test_run_external_server_reports_two_distinct_sinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: the run records the managed result as ``available``."""
    output_root = tmp_path / "comfy-output"
    filenames = {node_id: filename for node_id, filename in _SINKS}
    _write_sinks(output_root, filenames)

    workflow = VibeWorkflow("multi-output-test", WorkflowSource("multi-output-test"))
    for node_id, filename in filenames.items():
        workflow.nodes[node_id] = VibeNode(
            node_id,
            "SaveVideo",
            inputs={"filename_prefix": Path(filename).stem, "video": f"video-{node_id}"},
        )
    workflow.outputs = [VibeOutput(node_id, "SaveVideo") for node_id in filenames]
    workflow.metadata["comfy_configuration"] = {
        "output_directory": str(output_root),
        "task_id": "task-multi-output",
        "attempt_id": "attempt-multi-output",
    }

    @asynccontextmanager
    async def fake_server(*, server_url=None, log_path=None, config=None):
        yield server_url

    class FakeClient:
        def __init__(self, server_url: str) -> None:
            self.server_url = server_url

        async def _post_prompt(self, prompt: dict) -> dict:
            return {"prompt_id": "prompt-multi-output"}

        async def history(self, prompt_id: str) -> dict:
            return _successful_history(
                prompt_id, _comfy_history(output_root, filenames)
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime_run_module, "comfy_server", fake_server)
    monkeypatch.setattr(runtime_run_module, "ComfyClient", FakeClient)
    monkeypatch.setattr(session_module, "ComfyClient", FakeClient)
    monkeypatch.setattr(runtime_run_module, "_build_schema_provider", lambda active_url: None)

    result = runtime_run_module.run_sync(
        *_approved(workflow), server_url="http://external.test"
    )

    metadata = json.loads(Path(result.metadata_path).read_text(encoding="utf-8"))
    assert metadata["managed_generation_result"]["status"] == "available"
    payload = json.loads(Path(result.managed_generation_result_path).read_text(encoding="utf-8"))
    rows = payload["outputs"]
    assert len(rows) == 2
    assert len({row["producer_output_id"] for row in rows}) == 2
    assert len({row["output_port"] for row in rows}) == 2
    assert {row["media_type"] for row in rows} == {"video/mp4"}
    assert all(row["sha256"] for row in rows)
    staged = Path(result.metadata_path).parent
    assert sorted((staged / row["path"]).read_bytes() for row in rows) == sorted(
        f"{filename}-bytes".encode() for filename in filenames.values()
    )


def _publish(source: bytes, root: Path, workflow_id: str) -> VibeWorkflow:
    artifacts = import_workflow_bytes(source, workflow_id=workflow_id)
    root.mkdir()
    (root / "workflow.py").write_bytes(artifacts.python_bytes)
    (root / "workflow.vibe.json").write_bytes(artifacts.companion_bytes)
    return load_bundle(root / "workflow.py", trust=Provenance.USER_CONFIRMED).workflow


def test_api_import_names_colliding_output_sinks(tmp_path: Path) -> None:
    source = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "pose.png"}},
        "2": {"class_type": "CreateVideo", "inputs": {"images": ["1", 0], "fps": 8}},
        "16": {"class_type": "SaveVideo", "inputs": {"video": ["2", 0], "filename_prefix": "pose"}},
        "18": {"class_type": "SaveVideo", "inputs": {"video": ["2", 0], "filename_prefix": "overlay"}},
    }
    workflow = _publish(json.dumps(source).encode(), tmp_path / "bundle", "two-sinks")

    assert [(output.node_id, output.name) for output in workflow.outputs] == [
        ("16", "savevideo_16"),
        ("18", "savevideo_18"),
    ]


def test_single_sink_import_keeps_its_compact_declaration(tmp_path: Path) -> None:
    """A lone sink is not named: its declaration stays the compact form."""
    source = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "pose.png"}},
        "2": {"class_type": "CreateVideo", "inputs": {"images": ["1", 0], "fps": 8}},
        "16": {"class_type": "SaveVideo", "inputs": {"video": ["2", 0], "filename_prefix": "pose"}},
    }
    root = tmp_path / "bundle"
    artifacts = import_workflow_bytes(json.dumps(source).encode(), workflow_id="one-sink")
    root.mkdir()
    (root / "workflow.py").write_bytes(artifacts.python_bytes)
    (root / "workflow.vibe.json").write_bytes(artifacts.companion_bytes)

    workflow = load_bundle(root / "workflow.py", trust=Provenance.USER_CONFIRMED).workflow

    assert [(output.node_id, output.name) for output in workflow.outputs] == [("16", None)]
    assert "outputs=[OutputSpec(node=savevideo)]" in artifacts.python_bytes.decode()


@pytest.mark.skipif(
    not MOZART_POSE_ONLY_API.is_file(),
    reason="mozart-facial-choreography project is not checked out",
)
def test_mozart_pose_only_import_keeps_distinct_output_identities(tmp_path: Path) -> None:
    workflow = _publish(
        MOZART_POSE_ONLY_API.read_bytes(), tmp_path / "bundle", "mozart-pose-only"
    )

    assert [(output.node_id, output.output_type, output.name) for output in workflow.outputs] == [
        ("16", "SaveVideo", "savevideo_16"),
        ("18", "SaveVideo", "savevideo_18"),
    ]

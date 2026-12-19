"""A Comfy prompt (API) JSON carries no LiteGraph socket rows.

Its native input roster must come from the schema the workflow is ingested
against, otherwise the canonical bundle cannot resolve an inbound edge's port.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vibecomfy import node_packs
from vibecomfy.node_packs import CustomNodePack, LockEntry
from vibecomfy.porting import object_info
from vibecomfy.porting.import_service import import_workflow_bytes
from vibecomfy.schema.provider import ObjectInfoSchemaProvider
from vibecomfy.security.provenance import Provenance
from vibecomfy.workflow_bundle import WorkflowBundleError, load_bundle, materialize_ui_json

FIXTURES = Path(__file__).parent / "fixtures" / "sam_audio"
PACK_COMMIT = "3cfbd03da3019c7252ba13efd5694b1b2ff487e5"


class _LiveTargetProvider:
    """The selected ComfyUI server's fresh /object_info, as Astrid supplies it."""

    requires_fresh_target = True
    schema_authority = "live_target"
    server_url = "http://127.0.0.1:8188"

    def __init__(self, object_info_path: Path) -> None:
        self._provider = ObjectInfoSchemaProvider(object_info_path)

    def get_schema(self, class_type: str):
        return self._provider.get_schema(class_type)


def _import_bundle(tmp_path: Path, provider) -> tuple:
    source = (FIXTURES / "sam-audio-separation.api.json").read_bytes()
    artifacts = import_workflow_bytes(
        source, workflow_id="sam-audio-separation.api", schema_provider=provider, infer_inputs=True
    )
    (tmp_path / "workflow.py").write_bytes(artifacts.python_bytes)
    (tmp_path / "workflow.vibe.json").write_bytes(artifacts.companion_bytes)
    (tmp_path / "source.json").write_bytes(source)
    return load_bundle(tmp_path / "workflow.py", trust=Provenance.USER_CONFIRMED), source


@pytest.fixture
def sam_pack_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pack is pinned, but its commit is not in the offline identity cache."""
    pack = CustomNodePack(
        "ComfyUI-SAM-Audio",
        "https://github.com/ethanfel/ComfyUI-SAM-Audio.git",
        frozenset({"SAMAudioPipelineLoader", "SAMAudioTextSeparator"}),
    )
    lock = LockEntry(name=pack.name, commit=PACK_COMMIT, url=pack.repo, class_set=tuple(pack.classes))
    monkeypatch.setattr(node_packs, "get_known_node_packs", lambda _path=None: (pack,))
    monkeypatch.setattr(node_packs, "read_lockfile", lambda _path=None: [lock])
    monkeypatch.setattr(
        object_info,
        "resolve_class_entry",
        lambda *_args, **_kwargs: type("Result", (), {"entry": None, "source": "identity_miss"})(),
    )


def test_api_ingest_takes_native_input_roster_from_schema(tmp_path: Path) -> None:
    bundle, _ = _import_bundle(tmp_path, _LiveTargetProvider(FIXTURES / "object_info.json"))
    separator = bundle.workflow.nodes["3"]

    assert separator.class_type == "SAMAudioTextSeparator"
    assert separator.native_input_names == [
        "pipeline", "audio", "description", "predict_spans", "seed",
        "inference_steps", "chunk_duration", "chunk_overlap", "reranking_candidates",
    ]
    assert separator.native_input_types[:2] == ["SAM_AUDIO_PIPELINE", "AUDIO"]


def test_api_bundle_compiles_against_live_target(tmp_path: Path, sam_pack_pins: None) -> None:
    del sam_pack_pins  # fixture: a pinned pack absent from the offline identity cache
    provider = _LiveTargetProvider(FIXTURES / "object_info.json")
    bundle, _ = _import_bundle(tmp_path, provider)

    record = bundle.compile(run_inputs={}, schema_provider=provider)

    assert tuple(record.api_projection["3"]["inputs"]["audio"]) == ("2", 0)
    assert tuple(record.api_projection["3"]["inputs"]["pipeline"]) == ("1", 0)
    separator = next(node for node in record.ui_projection["nodes"] if node["type"] == "SAMAudioTextSeparator")
    assert [socket["name"] for socket in separator["inputs"]] == ["pipeline", "audio"]
    assert [(link[1], link[3], link[4]) for link in record.ui_projection["links"]] == [
        (1, 3, 0), (2, 3, 1), (3, 4, 0), (3, 5, 0),
    ]


def test_api_ingest_keeps_roster_absent_without_schema(tmp_path: Path) -> None:
    class _Schemaless:
        def get_schema(self, _class_type: str):
            return None

    bundle, _ = _import_bundle(tmp_path, _Schemaless())

    assert bundle.workflow.nodes["3"].native_input_names is None
    with pytest.raises(WorkflowBundleError) as error:
        materialize_ui_json(bundle.workflow, bundle.ui_sidecar)
    message = str(error.value)
    assert "cannot derive input port 'audio': native input roster is missing" in message
    assert "for SAMAudioTextSeparator (node 3)" in message
    assert "vibecomfy schemas refresh --server-url" in message

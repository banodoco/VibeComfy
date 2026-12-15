"""Shared ComfyUI workflow import and origin artifact builder.

This is the package-owned import boundary used by both the local CLI and
Astrid's already-admitted ``vibecomfy.import`` task.  It owns conversion and
the initial canonical bundle identity, but never writes runtime events or
creates a task.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from vibecomfy.porting.convert import (
    _build_emitted_workflow_from_text,
    port_convert_workflow,
)
from vibecomfy.porting.workbench import analyze_source, load_port_source
from vibecomfy.porting.provenance import extract_provenance
from vibecomfy.schema import ConversionSchemaProvider
from vibecomfy.porting.widgets.schema import WIDGET_SCHEMA
from vibecomfy.workflow_bundle import emit_bundle_with_candidate, load_bundle
from vibecomfy.security.provenance import Provenance


@dataclass(frozen=True, slots=True)
class ImportArtifacts:
    """Exact immutable member bytes plus the JSON origin receipt."""

    source_bytes: bytes
    python_bytes: bytes
    companion_bytes: bytes
    report: dict[str, Any]


def _sha256(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _conversion_provider() -> ConversionSchemaProvider:
    """Build the bounded, offline provider used by the import service."""
    package_root = Path(__file__).resolve().parents[1]
    repository_root = package_root.parent
    local_node_index = Path.cwd() / "node_index.json"
    return ConversionSchemaProvider(
        node_index_path=local_node_index if local_node_index.is_file() else repository_root / "node_index.json",
        object_info_index_root=package_root / "porting" / "cache" / "object_info",
        widget_schema=WIDGET_SCHEMA,
        enable_runtime=False,
    )


def _member_digests(source: bytes, python: bytes, companion: bytes) -> dict[str, str]:
    return {
        "workflow.py": _sha256(python),
        "workflow.vibe.json": _sha256(companion),
        "source.json": _sha256(source),
    }



def pack_version_evidence(
    source_report: Mapping[str, Any],
    selected_refs: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Compare source-authored version evidence with *selected* exact refs.

    Neither a source version nor a registry name authorizes a checkout. The
    caller supplies the refs it actually selected, not a list of candidates.
    A version label and a Git SHA are different kinds of evidence: without
    a witnessed mapping, equality or inequality cannot be inferred from them.
    The result never changes a pin or claims the target has installed it.
    """
    records = source_report.get("records")
    if not isinstance(records, (list, tuple)):
        return []
    refs = list(selected_refs)
    # A registry identity is matched only when there is one selected pack
    # with that name. An unrelated same-class or same-basename repository
    # is not evidence of the authored identity.
    by_name: dict[str, list[int]] = {}
    for index, ref in enumerate(refs):
        for name in (ref.get("slug"), ref.get("name")):
            if isinstance(name, str) and name:
                by_name.setdefault(name.casefold(), []).append(index)
    authored: dict[int, set[str]] = {}
    matched: set[int] = set()
    for record in records:
        if not isinstance(record, Mapping) or record.get("execution_looking") is not True:
            continue
        name = record.get("cnr_id")
        if not isinstance(name, str) or name == "comfy-core":
            continue
        candidates = set(by_name.get(name.casefold(), ()))
        if len(candidates) != 1:
            continue
        index = next(iter(candidates))
        matched.add(index)
        version = record.get("ver")
        if isinstance(version, str) and version:
            authored.setdefault(index, set()).add(version)

    evidence = []
    for index, ref in enumerate(refs):
        commit, slug, repo = ref.get("commit"), ref.get("slug"), ref.get("url")
        if (not isinstance(commit, str) or len(commit) != 40
                or any(char not in "0123456789abcdefABCDEF" for char in commit)
                or not isinstance(slug, str) or not slug
                or not isinstance(repo, str) or not repo):
            continue
        explicit = ref.get("entry_add") is True
        versions = sorted(authored.get(index, ()))
        if index not in matched and not (explicit and not records):
            # Don't invent a source-to-pack association from a class name or
            # describe a mismatched/ambiguous UI record as unrecorded.
            continue
        lock_label = ref.get("version")
        if not isinstance(lock_label, str) or lock_label in ("", "unknown"):
            lock_label = None
        if not versions:
            relation = "not_recorded"
        elif all(len(v) == 40 and all(c in "0123456789abcdefABCDEF" for c in v)
                 for v in versions):
            relation = ("same_commit" if all(v.lower() == commit.lower() for v in versions)
                        else "different_commit")
        else:
            # A human-readable version on a ref might be source annotation,
            # not a verified tag-to-commit mapping. Expose it as a label only.
            relation = ("same_version_label" if versions == [lock_label]
                        else "different_version_label" if lock_label is not None
                        else "unverified")
        evidence.append({
            "pack": slug,
            "repository": repo,
            "recorded_versions": versions,
            "selected_commit": commit,
            "selected_version_label": lock_label,
            "user_selected": explicit,
            "relation": relation,
        })
    return evidence


def import_workflow_bytes(
    source_bytes: bytes,
    *,
    workflow_id: str,
    schema_provider: Any | None = None,
    source_provenance: Mapping[str, Any] | None = None,
    infer_inputs: bool = False,
    added_node_refs: Iterable[Mapping[str, Any]] = (),
) -> ImportArtifacts:
    """Convert source JSON bytes into an inspectable canonical workflow pair.

    The original input is returned without decoding/re-encoding.  Conversion
    is performed against a temporary ``source.json`` path so generated Python
    and its companion refer to the stable bundle member name rather than a
    temporary directory. ``source_provenance`` carries the external origin
    (for example a Hivemind evidence ID and revision) into the bundle's closed
    provenance. The caller owns publication of all returned files.
    """
    if not isinstance(source_bytes, bytes):
        raise TypeError("source_bytes must be bytes")
    if not isinstance(workflow_id, str) or not workflow_id.strip():
        raise ValueError("workflow_id must be a non-empty string")
    if workflow_id != workflow_id.strip():
        raise ValueError("workflow_id must not have leading or trailing whitespace")

    try:
        decoded = json.loads(source_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"source workflow must be UTF-8 JSON: {exc}") from exc
    if not isinstance(decoded, Mapping):
        raise ValueError("source workflow JSON must be an object")

    provider = schema_provider or _conversion_provider()
    with tempfile.TemporaryDirectory(prefix="vibecomfy-import-") as temporary:
        root = Path(temporary)
        source_path = root / "source.json"
        python_path = root / "workflow.py"
        source_path.write_bytes(source_bytes)

        loaded = load_port_source(str(source_path), schema_provider=provider)
        loaded.source_ref = "source.json"
        loaded.source_path = "source.json"
        loaded.workflow.id = workflow_id
        loaded.workflow.source.id = workflow_id
        loaded.workflow.source.path = "source.json"
        for key in ("source_ref", "source_path", "source_workflow_path", "source_workflow"):
            if key in loaded.workflow.source.provenance:
                loaded.workflow.source.provenance[key] = "source.json"

        analysis = analyze_source(
            "source.json",
            schema_provider=provider,
            loaded_source=loaded,
        )
        # ``source.json`` is the local bundle member; these fields preserve
        # where that member came from (for example a pinned Hivemind record).
        # They are closed by the bundle writer and do not put local paths into
        # generated Python.
        if source_provenance:
            # External callers may annotate the source origin, but this
            # boundary owns the digest of the bytes it actually imported.
            allowed_origin_fields = {
                "origin_kind",
                "origin_uri",
                "origin_pin",
                "origin_revision",
                "source_digest",
                "title",
            }
            unknown_fields = set(source_provenance) - allowed_origin_fields
            if unknown_fields:
                raise ValueError(
                    "unsupported source provenance fields: "
                    + ", ".join(sorted(str(field) for field in unknown_fields))
                )
            supplied_digest = source_provenance.get("source_digest")
            actual_digest = _sha256(source_bytes)
            if supplied_digest is not None and supplied_digest != actual_digest:
                raise ValueError(
                    "source provenance digest does not match the admitted source bytes"
                )
            analysis.provenance.update(dict(source_provenance))
            analysis.provenance["source_digest"] = actual_digest
        # Preserve authored node evidence independently from runtime pins.
        # Mixed/conflicting versions must remain observable after re-emission.
        embedded_source_provenance = extract_provenance(loaded.raw_workflow or decoded).to_json()
        conversion_provenance = dict(analysis.provenance)
        conversion_provenance["source_provenance"] = embedded_source_provenance
        input_ambiguities: dict[str, list[dict[str, str]]] = {}
        if infer_inputs:
            from vibecomfy.porting.emit.emit_ready import _infer_public_input_bindings, _resolved_field_values
            from vibecomfy.workflow import VibeInput

            edges_in: dict[str, list[Any]] = {}
            for edge in loaded.workflow.edges:
                edges_in.setdefault(str(edge.to_node), []).append(edge)
            existing = loaded.workflow.inputs
            candidates: dict[str, set[tuple[str, str]]] = {}
            for node_id, node in loaded.workflow.nodes.items():
                for candidate in _infer_public_input_bindings({node_id: node}, edges_in, connected_prompt_roles=True):
                    candidates.setdefault(candidate.name, set()).add((candidate.node_id, candidate.field))
            # UI/API ingest has already registered convenience controls such
            # as the first prompt or seed.  Only serialized Vibe envelopes
            # carry explicitly authored public input descriptors.
            authored = decoded.get("inputs", {}) if isinstance(decoded.get("inputs"), dict) else {}
            input_ambiguities = {
                name: [{"node": node, "field": field} for node, field in sorted(targets)]
                for name, targets in candidates.items() if len(targets) > 1 and name not in authored
            }
            for name in input_ambiguities:
                existing.pop(name, None)
            inferred = _infer_public_input_bindings(
                loaded.workflow.nodes, edges_in,
                reserved_names={name for name, item in existing.items() for name in (name, *item.aliases)},
                reserved_targets={(str(item.node_id), item.field) for item in existing.values()},
                connected_prompt_roles=True,
            )
            for binding in inferred:
                if binding.name in input_ambiguities:
                    continue
                value = _resolved_field_values(loaded.workflow.nodes[binding.node_id])[binding.field]
                existing[binding.name] = VibeInput(
                    name=binding.name, node_id=binding.node_id, field=binding.field,
                    # LoadImage.image is a file-picker socket (often CHOICE),
                    # while its semantic media type is image, not an IMAGE socket.
                    value=value, default=value, type=None if binding.media_semantics == "image" else binding.type, required=binding.required,
                    aliases=binding.aliases, media_semantics=binding.media_semantics,
                )
        else:
            # Even without full input inference, an imported workflow must
            # expose its media-loader file picker (image/audio_ref/video_ref)
            # or there is no way to upload a local file to it.  A loader kind
            # backed by more than one node stays unbound, as in the
            # infer_inputs path above.
            from vibecomfy.porting.emit.emit_ready import _infer_public_input_bindings, _resolved_field_values
            from vibecomfy.workflow import VibeInput

            edges_in: dict[str, list[Any]] = {}
            for edge in loaded.workflow.edges:
                edges_in.setdefault(str(edge.to_node), []).append(edge)
            existing = loaded.workflow.inputs
            candidates: dict[str, set[tuple[str, str]]] = {}
            for node_id, node in loaded.workflow.nodes.items():
                for candidate in _infer_public_input_bindings({node_id: node}, edges_in, connected_prompt_roles=True):
                    if candidate.media_semantics in {"image", "audio", "video"}:
                        candidates.setdefault(candidate.name, set()).add((candidate.node_id, candidate.field))
            ambiguous = {name for name, targets in candidates.items() if len(targets) > 1}
            for name in ambiguous:
                existing.pop(name, None)
            inferred = _infer_public_input_bindings(
                loaded.workflow.nodes, edges_in,
                reserved_names={name for name, item in existing.items() for name in (name, *item.aliases)},
                reserved_targets={(str(item.node_id), item.field) for item in existing.values()},
                connected_prompt_roles=True,
            )
            for binding in inferred:
                if binding.media_semantics not in {"image", "audio", "video"} or binding.name in ambiguous:
                    continue
                value = _resolved_field_values(loaded.workflow.nodes[binding.node_id])[binding.field]
                existing[binding.name] = VibeInput(
                    name=binding.name, node_id=binding.node_id, field=binding.field,
                    value=value, default=value, type=None if binding.media_semantics == "image" else binding.type, required=binding.required,
                    aliases=binding.aliases, media_semantics=binding.media_semantics,
                )
        registered_inputs = {
            str(name): (str(item.node_id), str(item.field))
            for name, item in loaded.workflow.inputs.items()
        }
        converted = port_convert_workflow(
            loaded.workflow,
            source_path="source.json",
            provenance=conversion_provenance,
            source_hash=analysis.source_hash,
            workflow_shape=analysis.workflow_shape,
            registered_inputs=registered_inputs,
            # Source evidence is carried above. Do not re-enter native
            # boundary normalization with raw JSON after load_port_source.
            # Draft imports retain unresolved-schema evidence. Runtime schema
            # access remains opt-in and is never booted by origin creation.
            schema_provider=None,
            preserve_node_ids=True,
        )
        if converted.validation is None or not converted.validation.ok:
            details = converted.validation.error if converted.validation is not None else "validation was not produced"
            raise ValueError(f"workflow conversion did not pass its structural/parity gate: {details}")

        from vibecomfy.porting.emit.ui import is_litegraph_candidate

        candidate = (
            loaded.raw_workflow
            if isinstance(loaded.raw_workflow, dict) and is_litegraph_candidate(loaded.raw_workflow)
            else None
        )
        emitted_workflow = _build_emitted_workflow_from_text(converted.text)
        # The legacy converter also infers prompt/seed controls.  It cannot
        # know which roles were ambiguous in the source, so remove those
        # speculative controls before the canonical bundle is emitted.
        for name in input_ambiguities:
            emitted_workflow.inputs.pop(name, None)
        # Add only explicit resolved declarations to the canonical IR, not
        # the original JSON or the authored source evidence.
        from vibecomfy.custom_node_refs import apply_added_node_refs

        apply_added_node_refs(emitted_workflow, added_node_refs)
        bundle = emit_bundle_with_candidate(
            emitted_workflow,
            python_path,
            conversion_provenance,
            candidate,
            operation="imported",
            source_provenance={
                "operation": "imported",
                **{
                    key: analysis.provenance[key]
                    for key in ("source_kind", "ready_id")
                    if key in analysis.provenance
                },
            }
            | {
                "source_hash": analysis.source_hash,
                "workflow_shape": analysis.workflow_shape,
                "output_mode": "scratchpad",
                "source_type": str(loaded.workflow.source.source_type),
                "source_provenance": embedded_source_provenance,
            },
            source_format="scratchpad",
        )

        python_bytes = python_path.read_bytes()
        companion_bytes = python_path.with_suffix(".vibe.json").read_bytes()
        # The generated source is the canonical import artifact. Re-open that
        # exact source/companion pair before reporting its identity, so report
        # revision and digests describe what a later CLI/Astrid consumer loads
        # rather than only the pre-render IR used to emit it.
        bundle = load_bundle(python_path, trust=Provenance.USER_CONFIRMED)
        members = _member_digests(source_bytes, python_bytes, companion_bytes)
        validation = converted.validation.to_json()
        diagnostics = [issue.to_json() for issue in analysis.diagnostics]
        readiness = {
            "status": "conversion_validated" if validation.get("ok") else "conversion_needs_attention",
            "run_readiness": "not_assessed",
            "note": "Import validates conversion structure and parity; run readiness is checked separately with `vibecomfy validate <bundle>`.",
        }
        after = {
            "revision_id": bundle.revision_id,
            "parent_revision": None,
            "semantic_digest": bundle.semantic_digest,
            "ui_digest": bundle.ui_digest,
            "members": members,
        }
        origin_report = {
            "schema_version": 1,
            "transition_kind": "origin",
            "workflow_id": workflow_id,
            "workflow_identity": bundle.workflow_identity,
            "revision_id": bundle.revision_id,
            "parent_revision": None,
            "parent_task_id": None,
            "origin_task_id": None,
            "before": None,
            "after": after,
            "members": members,
            "source": {
                "member": "source.json",
                "sha256": members["source.json"],
                "source_hash": analysis.source_hash,
                "workflow_shape": analysis.workflow_shape,
            },
            "validation": {
                "structural_and_parity": validation,
                "analysis_ok": analysis.ok,
            },
            "readiness": readiness,
            "diagnostics": diagnostics,
            "provenance": conversion_provenance,
            "pack_version_evidence": pack_version_evidence(
                embedded_source_provenance, bundle.workflow.requirements.custom_node_refs,
            ),
        }
        if infer_inputs:
            origin_report["input_ambiguities"] = input_ambiguities
        # Assert the service's byte-level custody promise before returning.
        if members["source.json"] != _sha256(source_bytes):
            raise AssertionError("origin report source digest does not match source bytes")
        if hashlib.sha256(python_bytes).hexdigest() != members["workflow.py"][7:]:
            raise AssertionError("origin report Python digest does not match emitted bytes")
        if hashlib.sha256(companion_bytes).hexdigest() != members["workflow.vibe.json"][7:]:
            raise AssertionError("origin report companion digest does not match emitted bytes")

    return ImportArtifacts(
        source_bytes=source_bytes,
        python_bytes=python_bytes,
        companion_bytes=companion_bytes,
        report=origin_report,
    )


__all__ = ["ImportArtifacts", "import_workflow_bytes", "pack_version_evidence"]

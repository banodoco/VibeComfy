from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from vibecomfy._compile._graph import node_id_sort_key
_OPTIONAL_MODEL_RECORD_DEFAULTS = {"sha256": None, "size_bytes": None}

HF_SPLIT_FILES_DIRS = {
    "text_encoders",
    "diffusion_models",
    "vae",
    "clip_vision",
    "loras",
    "latent_upscale_models",
    "controlnet",
    "checkpoints",
    "unet",
}

_CLASS_TYPE_SUBDIRS = {
    "CheckpointLoaderSimple": "checkpoints",
    "CLIPLoader": "text_encoders",
    "DualCLIPLoaderGGUF": "text_encoders",
    "VAELoader": "vae",
    "VAELoaderKJ": "vae",
    "LoraLoader": "loras",
    "LoraLoaderModelOnly": "loras",
    "ControlNetLoader": "controlnet",
    "UNETLoader": "diffusion_models",
    "UnetLoaderGGUF": "diffusion_models",
}

_MODEL_INPUT_SUBDIRS = {
    "ckpt_name": "checkpoints",
    "clip_name": "text_encoders",
    "clip_name1": "text_encoders",
    "clip_name2": "text_encoders",
    "lora_name": "loras",
    "text_encoder": "text_encoders",
    "unet_name": "diffusion_models",
    "upscale_model": "upscale_models",
    "vae_name": "vae",
    "control_net_name": "controlnet",
}

_CLASS_FIELD_SUBDIRS = {
    ("HunyuanFoleyModelLoader", "foley_checkpoint_name"): "hunyuan_foley",
    ("LoadDACHunyuanVAE", "vae_name"): "hunyuan_foley",
    ("CLIPVisionLoader", "clip_name"): "clip_vision",
    ("LatentUpscaleModelLoader", "model_name"): "latent_upscale_models",
    ("UpscaleModelLoader", "model_name"): "upscale_models",
    ("LoadWanVideoT5TextEncoder", "model_name"): "text_encoders",
    ("WanVideoTextEncodeCached", "model_name"): "text_encoders",
    ("WanVideoVAELoader", "model_name"): "vae",
    ("WanVideoModelLoader", "model_name"): "diffusion_models",
    ("WanVideoModelLoader", "model"): "diffusion_models",
    ("WanVideoLoraSelect", "lora"): "loras",
    ("WanVideoLoraSelectMulti", "lora"): "loras",
}

if TYPE_CHECKING:
    from vibecomfy.registry.models_loader import ModelEntry
    from vibecomfy.workflow import VibeWorkflow

_HF_SPLIT_FILES_RE = re.compile(r"/split_files/([^/]+)/[^/]+$")


def extract_from_raw_workflow(
    raw: Mapping[str, Any], *, allow_authoring_derivation: bool = True,
) -> list[dict[str, Any]]:
    """Extract assets, translating source hints only during authoring/porting.

    Preparation callers must disable derivation and supply canonical records.
    """

    if not isinstance(raw, Mapping):
        return []
    from vibecomfy.ingest.normalize import door_get_nodes
    has_nodes = bool(door_get_nodes(raw))
    has_subgraphs = bool(_subgraphs(raw))
    if not has_nodes and not has_subgraphs:
        return []

    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for node in _iter_workflow_nodes(raw):
        for entry in _entries_from_node(node, allow_authoring_derivation=allow_authoring_derivation):
            key = _asset_entry_key(entry)
            if key in seen:
                continue
            seen.add(key)
            entries.append(entry)
    return entries


def entries_from_scratchpad_path(path: str | Path) -> list[dict[str, Any]]:
    """Read structured model assets from a materialized ready scratchpad."""

    module_ast = ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))
    constants: dict[str, Any] = {}
    for node in module_ast.body:
        if not isinstance(node, ast.Assign):
            continue
        names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        try:
            value = _literal_eval_with_constants(node.value, constants)
        except (ValueError, TypeError):
            continue
        for name in names:
            constants[name] = value
        if "READY_REQUIREMENTS" not in names:
            continue
        requirements = value
        if not isinstance(requirements, Mapping):
            return []
        models = requirements.get("models", [])
        if not isinstance(models, list):
            return []
        return _normalise_requirement_entries(models)
    return []


def resolve_referenced_assets(
    workflow: VibeWorkflow,
    *,
    registry: Sequence[ModelEntry] | None = None,
    models_root: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve model-picker inputs in a built workflow to downloadable assets.

    Authored ``model_assets`` is still the preferred place for bespoke URLs, but
    runtime workflows can patch model picker fields dynamically. This resolver
    prevents those final values from drifting away from the files staged by
    ``--ensure-models``.
    """
    authored_raw = getattr(workflow, "metadata", {}).get("model_assets", [])
    # Reconcile before normalization/deduplication: those operations can erase
    # competing declarations with different hashes, URLs or destinations.
    authored = validate_authored_asset_declarations(
        authored_raw if isinstance(authored_raw, (list, tuple)) else (), root=models_root,
    )
    entries: tuple[ModelEntry, ...] = tuple(registry) if registry is not None else ()
    registry_loaded = registry is not None

    def registry_entries() -> tuple[ModelEntry, ...]:
        nonlocal entries, registry_loaded
        if not registry_loaded:
            from vibecomfy.registry.models_loader import load_registry

            entries = tuple(load_registry())
            registry_loaded = True
        return entries

    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for reference in _referenced_model_values(workflow):
        try:
            validate_model_reference(reference["value"])
        except ValueError:
            unresolved.append(_unresolved_asset_for_reference(reference))
            continue
        asset = _asset_for_authored_reference(reference, authored, models_root=models_root)
        if asset is None:
            asset = _asset_for_reference(reference, registry=registry_entries())
        if asset is None:
            unresolved.append(_unresolved_asset_for_reference(reference))
            continue
        key = _asset_entry_key(asset)
        if key in seen:
            continue
        seen.add(key)
        resolved.append(asset)
    return resolved, unresolved


def _literal_eval_with_constants(node: ast.AST, constants: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id]
    if isinstance(node, ast.Dict):
        return {
            _literal_eval_with_constants(key, constants): _literal_eval_with_constants(value, constants)
            for key, value in zip(node.keys, node.values)
            if key is not None
        }
    if isinstance(node, ast.List):
        return [_literal_eval_with_constants(element, constants) for element in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_literal_eval_with_constants(element, constants) for element in node.elts)
    return ast.literal_eval(node)


def _asset_entry_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    """Deduplicate equivalent assets without erasing target_path presence."""
    target_marker = repr(entry.get("target_path")) if "target_path" in entry else "<absent>"
    return (str(entry["name"]), str(entry["subdir"]), target_marker)


def _entries_from_node(
    node: Mapping[str, Any], *, allow_authoring_derivation: bool = True,
) -> Iterable[dict[str, Any]]:
    properties = node.get("properties", {})
    if not isinstance(properties, Mapping):
        return []
    models = properties.get("models", [])
    if not isinstance(models, list):
        return []
    if not allow_authoring_derivation:
        return _normalise_requirement_entries(models)
    class_type = _node_class_type(node)
    entries: list[dict[str, Any]] = []
    for model in models:
        # URL-less UI hints cannot declare a downloadable requirement.
        if not isinstance(model, Mapping) or not isinstance(model.get("url"), str) or not model["url"].strip():
            continue
        entry = _normalise_model_entry(model, class_type=class_type)
        # Raw UI ``properties.models`` is a discovery hint, not an authored
        # local-asset declaration. Keep URL-less entries in the canonical
        # Python ModelAsset path, but do not make an incomplete UI hint look
        # like a downloadable requirement.
        if entry is not None and isinstance(entry.get("url"), str) and entry["url"].strip():
            entries.append(entry)
    return entries


def _referenced_model_values(
    workflow: VibeWorkflow, *, include_unresolved: bool = False,
) -> list[dict[str, Any]]:
    """Collect model pickers with proven directories; optionally retain unknown labels.

    Unknown model_name values have no filesystem destination. Entry readiness
    needs that evidence, while asset installation/compilation consumes only
    references with a known model directory.
    """
    references: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for node in workflow.runtime_nodes().values():
        # Most generated nodes retain model pickers in execution inputs, but
        # patch-owned nodes may intentionally keep a named widget value until
        # their custom-node schema is available. Both stores are canonical;
        # inspect only recognized model fields so ordinary presentation
        # widgets never become model references.
        for store in (node.inputs, node.widgets):
            for field, value in store.items():
                subdir = _subdir_for_model_reference(node.class_type, field)
                if not isinstance(value, str) or not value:
                    continue
                unknown_model_name = subdir is None and field == "model_name"
                if subdir is None and not (include_unresolved and unknown_model_name):
                    continue
                if _is_none_model_value(value):
                    continue
                key = (node.id, node.class_type, field, value)
                if key in seen:
                    continue
                seen.add(key)
                references.append(
                    {
                        "node_id": node.id,
                        "class_type": node.class_type,
                        "field": field,
                        "value": value,
                        **({"subdir": subdir} if subdir is not None else {"unresolved": True}),
                    }
                )
    return references


_MODEL_REFERENCE_FIELDS = frozenset({
    "node_id", "class_type", "field", "value", "reference_type", "downloadable", "unresolved",
})


def referenced_model_requirements(
    workflow: VibeWorkflow, *, require_resolved: bool = False,
    registry: Sequence[ModelEntry] | None = None,
    models_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Build structured picker requirements at the authoring boundary.

    Resolution and identity belong here, shared by template reconstruction,
    bundle publication and ready-manifest emission. Unresolved references stay
    explicit local records; manifest emission separately refuses them.
    """
    # Preview callers can explicitly select an offline registry and actual
    # destination roots instead of inheriting host catalog/root defaults.
    resolved, unresolved = resolve_referenced_assets(workflow, registry=registry, models_root=models_root)
    if require_resolved and unresolved:
        labels = ", ".join(
            f"{item.get('class_type', 'model')} {item.get('node_id', '?')}.{item.get('field', '?')}={item.get('value')!r}"
            for item in unresolved
        )
        raise ValueError(f"cannot emit ready requirements for unresolved model references: {labels}")
    records = []
    for asset in [*resolved, *unresolved]:
        record = canonical_model_requirement({
            key: value for key, value in asset.items() if key not in _MODEL_REFERENCE_FIELDS
        })
        # An unresolved draft still has the same record shape as a declared
        # local ModelAsset, including its explicit lack of a download source.
        record.setdefault("url", None)
        records.append(record)
    return records


@dataclass(frozen=True)
class ModelPickerReference:
    """A wire spelling and its models-relative destination, without losing either."""

    value: str
    folder_type: str
    subdir: str
    name: str
    key: str

    def require_local(self) -> None:
        """Apply the local spelling restriction to an already safe reference."""
        if "\\" in self.value:
            from vibecomfy.fetch import _relative_asset_path

            _relative_asset_path(self.value, field="reference")

    @property
    def logical_key(self) -> str:
        """The registry's canonical logical key, which also forbids dot segments."""
        if "." in self.key.split("/"):
            raise ValueError(f"invalid logical model path: {self.value!r}")
        return f"{self.subdir}/{self.name}" if self.subdir else self.name

    def advertised_value(self, choices: Iterable[Any]) -> str | None:
        """Select the target's own spelling, preferring an exact witness.

        Separator equivalence never permits basename matching, case folding,
        or choosing between ambiguous advertised spellings.
        """
        matches: list[str] = []
        for choice in choices:
            if not isinstance(choice, str):
                continue
            if choice == self.value:
                return choice
            try:
                candidate = model_picker_reference(choice, self.folder_type, allow_backslash=True)
            except ValueError:
                continue
            if candidate.key == self.key and choice not in matches:
                matches.append(choice)
        return matches[0] if len(matches) == 1 else None


def model_picker_reference(
    value: str | Mapping[str, Any], folder_type: str = "", *,
    qualified: bool = False, allow_backslash: bool = False,
) -> ModelPickerReference:
    """Map a picker to (folder type, subdir, name), or a declaration back.

    ``subdir`` includes the Comfy folder type and any nested directories;
    a picker retains its original wire value. Only comparison keys use portable
    separators. Portable comparison alone never authorizes a picker: approval
    requires target authority for backslashes. Authored destinations always go
    through fetch's unchanged filesystem validation.
    """
    from vibecomfy.fetch import _relative_asset_path

    folder = _relative_asset_path(folder_type, field="folder_type") if folder_type else Path()
    if isinstance(value, Mapping):
        name = _relative_asset_path(value["name"], field="name")
        subdir = _relative_asset_path(value["subdir"], field="subdir")
        destination = subdir / name
        relative = destination.relative_to(folder) if folder_type else name
        value = (destination if qualified else relative).as_posix()
    # Validate the portable interpretation before consulting target authority:
    # drive paths, roots and traversal are forbidden even when advertised.
    portable = value.replace("\\", "/") if isinstance(value, str) else value
    path = _relative_asset_path(portable if allow_backslash else value, field="reference")
    if urlsplit(portable).scheme:
        raise ValueError(f"model asset reference must be a relative path: {value!r}")
    destination = path if folder_type and path.is_relative_to(folder) else folder / path
    parent = destination.parent.as_posix()
    return ModelPickerReference(value, folder_type, "" if parent == "." else parent,
                                destination.name, portable)


def model_picker_value(asset: Mapping[str, Any], folder_type: str = "", *, qualified: bool = False) -> str:
    """Return the picker spelling for one strictly validated authored asset."""
    return model_picker_reference(asset, folder_type, qualified=qualified).value


def canonical_model_requirement(value: Any) -> Any:
    """Copy a requirement with the optional defaults used by model records.

    Omitted hash and size fields have the same meaning as explicit nulls.
    Keep every other field and leave the authored declaration untouched.
    """
    if not isinstance(value, Mapping):
        return copy.deepcopy(value)
    record = copy.deepcopy(dict(value))
    for field, default in _OPTIONAL_MODEL_RECORD_DEFAULTS.items():
        record.setdefault(field, default)
    return record


def reconcile_model_requirements(
    authored: Sequence[Any] | None,
    inferred: Sequence[Any],
    *,
    evidence_only: bool = False,
    target: Mapping[str, Any] | None = None,
    observations: Sequence[Mapping[str, Any]] = (),
) -> list[Any]:
    """Refresh inferred requirements without erasing authored multiplicity.

    Entries whose destinations are no longer referenced are removed;
    matching authored entries keep their original order and multiplicity,
    while each newly referenced destination is appended once with its rich metadata.

    WS-4 evidence_only returns advisory rows instead of editing declarations.
    Supply the exact selected target and its already verified observations
    ({target, destination, observed} using the requirements observation shape).
    This path neither searches for nor hashes model files, never accepts a
    basename match, and requires explicit selection even for present bytes.
    """
    if evidence_only:
        from vibecomfy.fetch import _authorized_destination, _relative_asset_path

        selected = copy.deepcopy(dict(target)) if target is not None else None
        same_machine = bool(selected and (
            (selected.get("placement_class") == "local" and selected.get("location", "local") == "local")
            or (selected.get("placement_class") == "attached" and selected.get("location") == "local")
        ))

        def logical_destination(raw: Any) -> tuple[str, str] | None:
            if not isinstance(raw, Mapping):
                return None
            try:
                if "filename" in raw or "directory" in raw:
                    raise ValueError("legacy model destination alias")
                if "target_path" in raw:
                    path = _relative_asset_path(raw["target_path"], field="target_path")
                    if len(path.parts) < 3 or path.parts[0] != "custom_nodes":
                        raise ValueError("invalid custom node destination")
                    return "comfyui_root", path.as_posix()
                path = (_relative_asset_path(raw.get("subdir"), field="subdir") /
                        _relative_asset_path(raw.get("name"), field="name"))
                return "models_root", path.as_posix()
            except (KeyError, ValueError):
                return None

        def actual_destination(key: tuple[str, str] | None) -> str | None:
            if not same_machine or selected is None or key is None:
                return None
            root = selected.get(key[0])
            if not isinstance(root, str) or not Path(root).is_absolute():
                return None
            try:
                # The existing fetch boundary owns containment and symlinks.
                return str(_authorized_destination(Path(root), Path(key[1]), field=key[0])[1])
            except (OSError, ValueError):
                return None

        def valid_hash(value: Any) -> bool:
            return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

        def valid_size(value: Any) -> bool:
            return type(value) is int and value >= 0

        def source_status(raw: Mapping[str, Any]) -> str:
            url, digest, size = raw.get("url"), raw.get("sha256"), raw.get("size_bytes")
            if digest is not None and not valid_hash(digest) or size is not None and not valid_size(size):
                return "conflict"
            if url is None:
                return "unknown"
            try:
                parsed = urlsplit(url) if isinstance(url, str) else None
                if (parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname
                        or parsed.username or parsed.password or parsed.fragment):
                    return "conflict"
            except ValueError:
                return "conflict"
            return "declared" if valid_hash(digest) and valid_size(size) else "incomplete"

        rows: list[dict[str, Any]] = []
        # Preserve every requirement and declaration; group only the exact
        # destination. Unplaced/unsafe rows never inherit a source by name.
        by_destination: dict[tuple[str, str], dict[str, Any]] = {}
        for raw in inferred:
            key = logical_destination(raw)
            if key is not None and key in by_destination:
                row = by_destination[key]
                if raw not in row["requirements"]:
                    row["requirements"].append(copy.deepcopy(raw))
                continue
            row = {
                "requirements": [copy.deepcopy(raw)],
                "destination": actual_destination(key),
                "relative_destination": key[1] if key else None,
                "destination_root": key[0] if key else None,
                "sources": [], "target_observation": {"state": "unknown"},
                "candidate": None, "runnable": False, "selection_required": True,
                "source_status": "unknown",
                "next_step": "Identify the exact model destination and source, then replan.",
            }
            rows.append(row)
            if key is not None:
                by_destination[key] = row

        # An alternative spelling that resolves through a symlink to the
        # same bytes is not independent destination authority.
        destinations: dict[str, int] = {}
        for row in rows:
            if row["destination"] is not None:
                path = row["destination"]
                destinations[path] = destinations.get(path, 0) + 1

        for key, row in by_destination.items():
            sources: list[dict[str, Any]] = []
            for raw in [*(authored or []), *row["requirements"]]:
                if (not isinstance(raw, Mapping) or logical_destination(raw) != key
                        or not any(raw.get(field) is not None for field in ("url", "sha256", "size_bytes"))):
                    continue
                declaration = copy.deepcopy(dict(raw))
                if declaration not in sources:
                    sources.append(declaration)
            row["sources"] = sources
            # Repeated picker references can carry different node metadata;
            # they must not invent conflicting sources or discard full source
            # declarations. Compare their binding fields, not display labels.
            identities: list[tuple[Any, ...]] = []
            for raw in sources:
                identity = tuple(raw.get(field) for field in (
                    "url", "sha256", "size_bytes", "hf_revision", "revision", "gated",
                ))
                if identity not in identities:
                    identities.append(identity)
            statuses = {source_status(raw) for raw in sources}
            conflict = len(identities) > 1 or "conflict" in statuses
            row["source_status"] = ("conflict" if conflict else next(iter(statuses)) if statuses else "unknown")
            destination = row["destination"]
            if destination is None:
                row["target_observation"] = {"state": "unknown", "reason": "selected_destination_unavailable"}
                continue
            if destinations[destination] > 1:
                row["target_observation"] = {"state": "conflict", "reason": "ambiguous_destination"}
                continue
            matches: list[Mapping[str, Any]] = []
            for receipt in observations:
                if (receipt.get("target") == selected and receipt.get("destination") == destination
                        and isinstance(receipt.get("observed"), Mapping)):
                    observed = receipt["observed"]
                    if observed not in matches:
                        matches.append(observed)
            if len(matches) != 1:
                row["target_observation"] = {
                    "state": "conflict" if matches else "unknown",
                    "reason": "conflicting_observations" if matches else "selected_target_not_observed",
                }
                continue
            observed = copy.deepcopy(dict(matches[0]))
            state = observed.get("state")
            if state not in {"present", "missing", "unknown", "conflict", "timeout", "unavailable"}:
                observed = {"state": "unknown", "reason": "invalid_observation"}
            elif state == "present":
                digest, size = observed.get("sha256"), observed.get("size_bytes")
                if not valid_hash(digest) or not valid_size(size):
                    observed = {"state": "unknown", "reason": "unverified_present_bytes"}
                elif any(
                    (raw.get("sha256") is not None and raw["sha256"] != digest)
                    or (raw.get("size_bytes") is not None and raw["size_bytes"] != size)
                    for raw in sources
                ):
                    observed = {**observed, "state": "conflict", "reason": "observed_identity_mismatch"}
                elif not conflict:
                    row["candidate"] = {
                        "destination": destination, "sha256": digest, "size_bytes": size,
                        "identity": "observed_bytes", "runnable": False, "selection_required": True,
                    }
                    row["next_step"] = "Select the exact observed destination explicitly and replan; bytes are not approval."
            row["target_observation"] = observed
            if observed.get("state") == "missing" and row["source_status"] == "declared":
                row["next_step"] = "Choose the exact declared destination and source in a new plan; no download was authorized."
        return rows

    if target is not None or observations:
        raise ValueError("selected target observations require evidence_only reconciliation")
    authored_entries = list(authored or [])
    if authored_entries == []:
        return []

    def identity(item: Any) -> tuple[str, ...]:
        if isinstance(item, Mapping):
            return ("asset", *_asset_entry_key(item))
        # Open scratchpads may still carry draft labels. They never identify
        # a structured asset, even when their spelling equals its filename.
        return ("draft", str(item))

    inferred_names: list[tuple[str, ...]] = []
    inferred_by_name: dict[tuple[str, ...], Any] = {}
    for item in inferred:
        name = identity(item)
        if name not in inferred_by_name:
            inferred_names.append(name)
            inferred_by_name[name] = item

    result = [item for item in authored_entries if identity(item) in inferred_names]
    retained_names = {identity(item) for item in result}
    for name in inferred_names:
        if name not in retained_names:
            result.append(inferred_by_name[name])
            retained_names.add(name)
    return result


def _subdir_for_model_reference(class_type: str, field: str) -> str | None:
    specific = _CLASS_FIELD_SUBDIRS.get((class_type, field))
    if specific is not None:
        return specific
    # A generic model_name is not evidence of a diffusion model. Only a
    # known loader class can give this otherwise untyped label a directory.
    if field == "model_name":
        return _CLASS_TYPE_SUBDIRS.get(class_type)
    return _MODEL_INPUT_SUBDIRS.get(field)


def _asset_for_reference(
    reference: Mapping[str, str],
    *,
    registry: Sequence[ModelEntry],
) -> dict[str, Any] | None:
    from vibecomfy.registry.models_loader import resolve_model_entry

    value = reference["value"]
    subdir = reference["subdir"]
    validate_model_reference(value)
    validate_model_reference(subdir)
    entry = resolve_model_entry(value, registry=registry, subdir=subdir)
    if entry is None:
        return None
    # A logical alias may intentionally differ from the registry target's
    # filename.  Ensure it is still requested in a directory served by one of
    # the entry's targets, then install at the exact workflow spelling.
    url = _url_for_registry_entry(entry)
    if not url:
        return None
    asset: dict[str, Any] = {
        "name": value, "url": url, "subdir": subdir,
        "sha256": getattr(entry, "sha256", None),
        "size_bytes": getattr(entry, "size_bytes", None),
    }
    revision = getattr(entry.source, "revision", None)
    if revision:
        asset["hf_revision"] = revision
    asset.update(_reference_metadata(reference, reference_type="registry-backed", downloadable=True))
    return asset


def _asset_for_authored_reference(
    reference: Mapping[str, str], authored: Sequence[Mapping[str, Any]],
    *, models_root: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve a picker value against workflow-local ModelAsset declarations.

    A local declaration is authoritative even when it has no URL and therefore
    does not belong in the global registry. Matching is path-aware so nested
    model names and category/subdirectory custody survive the runtime pass.
    """
    raw = resolve_authored_asset_reference(
        reference["value"], reference["subdir"], authored, root=models_root,
    )
    if raw is None:
        return None
    asset = dict(raw)
    asset.update(
        _reference_metadata(
            reference,
            reference_type="workflow-local",
            downloadable=isinstance(asset.get("url"), str) and bool(asset["url"].strip()),
        )
    )
    return asset


def validate_model_reference(value: str) -> None:
    """Validate a local model spelling without repairing or changing it."""
    model_picker_reference(value)


def resolve_authored_asset_reference(
    value: str, subdir: str, authored: Sequence[Mapping[str, Any]], *, root: Path | None = None,
) -> dict[str, Any] | None:
    """Bind a folder-relative or models-relative picker to one authored asset.

    Picker spelling never changes destination custody. Reject competing
    declarations before any caller can discard their identity fields.
    An empty folder type must still select exactly one declaration across all
    subdirectories. Only model_picker_value defines accepted path spellings.
    """
    reference = model_picker_reference(value, subdir)
    matches: list[dict[str, Any]] = []
    for raw in validate_authored_asset_declarations(authored, root=root):
        try:
            spellings = (
                model_picker_reference(raw, subdir).key,
                model_picker_reference(raw, subdir, qualified=True).key,
            )
        except ValueError:
            # The declaration is held by a different model folder type.
            continue
        if reference.key in spellings:
            matches.append(dict(raw))
    if len(matches) > 1:
        raise ValueError(f"ambiguous workflow model asset reference: {value!r} (subdir={subdir!r})")
    return matches[0] if matches else None


def validate_authored_asset_declarations(
    authored: Sequence[Mapping[str, Any]], *, root: Path | None = None,
) -> list[dict[str, Any]]:
    """Validate every declaration before normalization can erase custody.

    Fetch owns destination authorization, including target_path's different
    root and symlinks. Use its canonical destination for collision checks.
    """
    from vibecomfy.fetch import _relative_asset_path, local_path

    identities: set[tuple[str, str]] = set()
    destinations: set[Path] = set()
    assets: list[dict[str, Any]] = []
    for raw in authored:
        if not isinstance(raw, Mapping):
            raise ValueError("workflow model asset is malformed")
        asset = dict(raw)
        if "filename" in raw or "directory" in raw:
            raise ValueError("workflow model assets require name and subdir; filename/directory aliases are not supported")
        for field in ("name", "subdir"):
            _relative_asset_path(raw.get(field), field=field)
        identity = (
            _relative_asset_path(asset["subdir"], field="subdir").as_posix(),
            _relative_asset_path(asset["name"], field="name").as_posix(),
        )
        destination = local_path(asset, root=root)
        if identity in identities or destination in destinations:
            raise ValueError(f"ambiguous workflow model asset declaration: {asset['name']!r}")
        identities.add(identity)
        destinations.add(destination)
        assets.append(asset)
    return assets


def _url_for_registry_entry(entry: ModelEntry) -> str | None:
    source = entry.source
    if source.url:
        return source.url
    if source.kind == "huggingface" and source.repo and source.filename:
        revision = getattr(source, "revision", None) or "main"
        return f"https://huggingface.co/{source.repo}/resolve/{revision}/{source.filename}"
    return None


def _is_none_model_value(value: str) -> bool:
    return value in {"none", "None"}


def _unresolved_asset_for_reference(reference: Mapping[str, str]) -> dict[str, str | bool]:
    value = reference["value"]
    # An imported picker is evidence, not an authored filesystem destination.
    # Derive a safe local placeholder through the same mapping, retaining the
    # wire spelling separately in reference metadata. Approval still requires
    # target authority before a backslash picker may run.
    try:
        picker = model_picker_reference(value, reference["subdir"], allow_backslash=True)
        name, subdir = ((picker.name, picker.subdir) if "\\" in value
                        else (value, reference["subdir"]))
    except ValueError:
        name, subdir = value, reference["subdir"]
    return {
        "name": name,
        "subdir": subdir,
        **_reference_metadata(
            reference,
            reference_type=_model_reference_type(value),
            downloadable=False,
        ),
        "unresolved": True,
    }


def _reference_metadata(
    reference: Mapping[str, str],
    *,
    reference_type: str,
    downloadable: bool,
) -> dict[str, str | bool]:
    return {
        "node_id": reference["node_id"],
        "class_type": reference["class_type"],
        "field": reference["field"],
        "value": reference["value"],
        "reference_type": reference_type,
        "downloadable": downloadable,
    }


def _model_reference_type(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return "external-url"
    if value.startswith("/") or value.startswith("\\\\") or re.match(r"^[A-Za-z]:[\\/]", value):
        return "absolute-path"
    return "relative-path"


def _normalise_requirement_entries(models: Iterable[Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for model in models:
        if not isinstance(model, Mapping):
            raise ValueError("model declarations must be records with explicit name and subdir; bare filenames are not supported")
        if "directory" in model or "filename" in model:
            raise ValueError("model declarations require name and subdir, not filename/directory aliases")
        if not isinstance(model.get("subdir"), str) or not model["subdir"]:
            raise ValueError("model declaration requires an explicit non-empty subdir")
        entry = _normalise_model_entry(model, class_type="")
        if entry is None:
            raise ValueError("model declaration requires a non-empty name and a valid url or None")
        key = _asset_entry_key(entry)
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries


def _normalise_model_entry(model: Any, *, class_type: str) -> dict[str, Any] | None:
    if not isinstance(model, Mapping):
        return None
    name = model.get("name")
    url = model.get("url")
    if not isinstance(name, str) or not name:
        return None
    if url is not None and (not isinstance(url, str) or not url):
        return None
    subdir = _subdir_for_model(model, class_type=class_type, url=url or "")
    if subdir is not None and (not isinstance(subdir, str) or not subdir):
        return None
    entry: dict[str, Any] = {
        "name": name,
        "url": _strip_download_true(url) if isinstance(url, str) else None,
        "subdir": subdir,
        **_OPTIONAL_MODEL_RECORD_DEFAULTS,
    }
    if subdir is None:
        entry.update(class_type=class_type, placement_reason=_unknown_placement_reason(class_type))
    if url is None:
        entry["unresolved"] = True
    if "target_path" in model:
        # Preserve presence, including malformed values, so the fetch owner
        # can reject them rather than silently falling back to subdir/name.
        entry["target_path"] = model["target_path"]
    sha256 = model.get("sha256")
    if isinstance(sha256, str) and sha256:
        entry["sha256"] = sha256
    hf_revision = model.get("hf_revision") or model.get("revision")
    if isinstance(hf_revision, str) and hf_revision:
        entry["hf_revision"] = hf_revision
    size_bytes = model.get("size_bytes")
    if isinstance(size_bytes, int) and size_bytes >= 0:
        entry["size_bytes"] = size_bytes
    if model.get("gated") is True:
        entry["gated"] = True
    return entry


def _subdir_for_model(model: Mapping[str, Any], *, class_type: str, url: str) -> Any:
    # Preserve explicit presence, including malformed values, so the fetch
    # owner can reject them rather than silently selecting another directory.
    if "directory" in model:
        return model["directory"]
    if "subdir" in model:
        return model["subdir"]
    split_subdir = _hf_split_files_subdir(url)
    if split_subdir is not None:
        return split_subdir
    return _CLASS_TYPE_SUBDIRS.get(class_type)


def _unknown_placement_reason(class_type: str) -> str:
    return f"no known directory for loader class {class_type!r}" if class_type else "no loader class"


def require_model_placement(model: Mapping[str, Any]) -> str:
    """Require a destination only when an owner needs to locate/place a file.

    Analysis may carry an unknown directory. No consumer may turn that fact
    into an implicit destination.
    """
    subdir = model.get("subdir")
    if subdir is None:
        class_type = model.get("class_type") or ""
        raise ValueError(f"model {model.get('name')!r}: unknown placement for {class_type!r}; declare subdir explicitly")
    return subdir


def _hf_split_files_subdir(url: str) -> str | None:
    path = urlsplit(url).path
    match = _HF_SPLIT_FILES_RE.search(path)
    if not match:
        return None
    subdir = match.group(1)
    if subdir not in HF_SPLIT_FILES_DIRS:
        return None
    return subdir


def _strip_download_true(url: str) -> str:
    parsed = urlsplit(url)
    params = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if not (key == "download" and value == "true")]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query and urlencode(params), parsed.fragment))


def _iter_workflow_nodes(raw: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    from vibecomfy.ingest.normalize import door_get_nodes
    yield from _sorted_nodes(door_get_nodes(raw))
    for subgraph in _subgraphs(raw):
        yield from _iter_workflow_nodes(subgraph)


def _subgraphs(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    definitions = raw.get("definitions", {})
    if not isinstance(definitions, Mapping):
        return []
    subgraphs = definitions.get("subgraphs", [])
    if not isinstance(subgraphs, list):
        return []
    return [subgraph for subgraph in subgraphs if isinstance(subgraph, Mapping)]


def _sorted_nodes(nodes: Any) -> list[Mapping[str, Any]]:
    if isinstance(nodes, Mapping):
        values = nodes.values()
    elif isinstance(nodes, list):
        values = nodes
    else:
        return []
    return sorted(
        [node for node in values if isinstance(node, Mapping)],
        key=lambda node: node_id_sort_key(node.get("id"), allow_compound=False),
    )


def _node_class_type(node: Mapping[str, Any]) -> str:
    for key in ("class_type", "type"):
        value = node.get(key)
        if isinstance(value, str) and value:
            return value
    properties = node.get("properties", {})
    if isinstance(properties, Mapping):
        value = properties.get("Node name for S&R")
        if isinstance(value, str) and value:
            return value
    return ""


__all__ = [
    "HF_SPLIT_FILES_DIRS",
    "entries_from_scratchpad_path",
    "extract_from_raw_workflow",
    "resolve_authored_asset_reference",
    "resolve_referenced_assets",
    "validate_model_reference",
    "validate_authored_asset_declarations",
]

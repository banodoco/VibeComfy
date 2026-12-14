"""Thin user entries over canonical imported workflow bundles."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Iterable, Iterator, Mapping

try:
    import fcntl as _fcntl
except ImportError:  # Windows uses a byte-range lock instead.
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:  # POSIX uses flock instead.
    _msvcrt = None

_ENTRY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENTRY_SELECTION_UNSET = object()
_OUTPUT_KINDS = {
    "SaveImage": "image", "PreviewImage": "image", "SaveVideo": "video",
    "VHS_VideoCombine": "video", "SaveAudio": "audio", "SaveAudioMP3": "audio",
    "PreviewAudio": "audio", "VibeComfySaveTranscript": "audio", "SaveAnimatedWEBP": "video", "SaveWEBM": "video",
}
# Roles describe the loader, not an inferred catalog model. Target-side model
# resolution remains the generation backend's responsibility.
LOADER_ROLES = {
    "HunyuanFoleyModelLoader": "checkpoint", "LoadDACHunyuanVAE": "vae",
    "CheckpointLoaderSimple": "checkpoint", "UNETLoader": "diffusion_model",
    "UnetLoaderGGUF": "diffusion_model", "WanVideoModelLoader": "diffusion_model",
    "CLIPLoader": "text_encoder", "DualCLIPLoader": "text_encoder",
    "DualCLIPLoaderGGUF": "text_encoder", "LoadWanVideoT5TextEncoder": "text_encoder",
    "VAELoader": "vae", "VAELoaderKJ": "vae", "WanVideoVAELoader": "vae",
    "LoraLoader": "lora", "LoraLoaderModelOnly": "lora", "ControlNetLoader": "controlnet",
    "CLIPVisionLoader": "vision_encoder", "LatentUpscaleModelLoader": "upscaler",
}

_MEDIA_LOADER_FIELDS = {
    ("LoadImage", "image"): "image",
    ("LoadAudio", "audio"): "audio",
    ("LoadVideo", "file"): "video",
    ("VHS_LoadVideo", "video"): "video",
    ("VHS_LoadVideoFFmpeg", "video"): "video",
}


def media_loader_kind(class_type: str, field: str) -> str | None:
    """Return the media kind of a known filename picker."""
    return _MEDIA_LOADER_FIELDS.get((class_type, field))


def entries_dir() -> Path:
    return Path(os.environ.get("VIBECOMFY_ENTRIES_DIR", "~/.vibecomfy/entries")).expanduser()


def _validate(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict) or set(manifest) != {"id", "kind", "modes", "bundle", "needs", "binds", "defaults"}:
        raise ValueError("entry must contain exactly id, kind, modes, bundle, needs, binds and defaults")
    if not isinstance(manifest["id"], str) or not _ENTRY_ID.fullmatch(manifest["id"]):
        raise ValueError("invalid entry id")
    if manifest["kind"] not in {"image", "video", "audio"}:
        raise ValueError("invalid entry kind")
    modes = manifest["modes"]
    allowed = {"image": {"t2i", "i2i", "edit", "inpaint", "outpaint", "upscale"}, "video": {"t2v", "i2v", "flf", "v2v", "video-edit"}, "audio": {"tts", "music", "sfx", "transcribe"}}
    if not isinstance(modes, list) or any(not isinstance(m, str) or m not in allowed[manifest["kind"]] for m in modes) or len(set(modes)) != len(modes):
        raise ValueError("invalid entry modes")
    if not isinstance(manifest["bundle"], str) or not manifest["bundle"].strip():
        raise ValueError("entry bundle must be a path")
    if not isinstance(manifest["needs"], list) or not all(isinstance(n, dict) for n in manifest["needs"]):
        raise ValueError("entry needs must be a list of objects")
    if not isinstance(manifest["binds"], dict) or not all(isinstance(k, str) and k and ((isinstance(v, str) and v) or (isinstance(v, dict) and set(v) == {"node", "field"} and all(isinstance(x, str) and x for x in v.values()))) for k, v in manifest["binds"].items()):
        raise ValueError("entry binds must map names to public inputs or node/field targets")
    if not isinstance(manifest["defaults"], dict):
        raise ValueError("entry defaults must be an object")
    return manifest


def load_entry(path: str | Path) -> dict[str, Any]:
    path = Path(path).expanduser()
    if path.is_dir():
        path = path / "entry.json"
    manifest = _validate(json.loads(path.read_text(encoding="utf-8"))).copy()
    bundle = Path(manifest["bundle"]).expanduser()
    manifest["bundle"] = str((path.parent / bundle).resolve())
    return manifest


def discover_entries(directory: str | Path | None = None) -> list[dict[str, Any]]:
    root = Path(directory).expanduser() if directory is not None else entries_dir()
    return [load_entry(path) for path in sorted(root.glob("*/entry.json"))]


def infer_output_kind(workflow: Any) -> str:
    """Infer the artifact kind from output nodes, ignoring auxiliary previews."""
    nodes = list(workflow.runtime_nodes().values())
    kinds = {_OUTPUT_KINDS[node.class_type] for node in nodes if node.class_type in _OUTPUT_KINDS and not node.class_type.startswith("Preview")}
    if not kinds:
        kinds = {_OUTPUT_KINDS[node.class_type] for node in nodes if node.class_type in _OUTPUT_KINDS}
    if len(kinds) != 1:
        raise ValueError(f"workflow output kind is ambiguous or unknown: {sorted(kinds)}")
    return kinds.pop()


def draft_entry(workflow: Any, entry_id: str, *, bundle: str = "bundle", input_ambiguities: dict[str, list[dict[str, str]]] | None = None) -> dict[str, Any]:
    kind = infer_output_kind(workflow)
    # InputSpec and its aliases are the source of binding names; translation
    # to catalog options is owned by the generation catalog.
    binds = {name: name for name, item in workflow.inputs.items() if name == item.name}
    for name in input_ambiguities or {}:
        binds.pop(name, None)
    has_image = "image" in (input_ambiguities or {}) or any(name in binds or any(name in i.aliases for i in workflow.inputs.values()) for name in ("image", "input_image"))
    has_video = "video" in (input_ambiguities or {}) or "video_ref" in (input_ambiguities or {}) or any(name in binds or any(name in i.aliases for i in workflow.inputs.values()) for name in ("video", "video_ref", "input_video"))
    transcribe = any(node.class_type == "VibeComfySaveTranscript" for node in workflow.runtime_nodes().values())
    modes = (["transcribe"] if transcribe else []) if kind == "audio" else [{"image": "edit" if has_image else "t2i", "video": "v2v" if has_video else "i2v" if has_image else "t2v"}[kind]]
    from vibecomfy.model_assets import _referenced_model_values
    needs = []
    if kind == "audio" and not transcribe:
        needs.append({"role": None, "code": "audio_mode_unknown",
                      "ambiguity": "audio mode is unknown; choose tts, music, sfx, or transcribe"})
    needs.extend({"role": None, "ambiguity": f"multiple targets for {name}", "candidates": candidates} for name, candidates in (input_ambiguities or {}).items())
    for reference in _referenced_model_values(workflow, include_unresolved=True):
        role = LOADER_ROLES.get(reference["class_type"])
        if reference.get("unresolved") or (role is None and reference["field"] == "model_name"):
            needs.append({**reference, "role": role, "unresolved": True})
        else:
            needs.append({**reference, "role": role, **({"ambiguity": "unknown loader role"} if role is None else {})})
    return _validate({"id": entry_id, "kind": kind, "modes": modes, "bundle": bundle, "needs": needs, "binds": binds, "defaults": {}})


def entry_added_node_refs(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read earlier explicit --add declarations from the current canonical entry.

    These rows are source requirements, never evidence of consent. The Agent
    uses this same read boundary for replacement preflight and publication.
    Do not copy every inferred pack from the old graph into a new graph.
    """
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    workflow = load_bundle(Path(entry["bundle"]) / "workflow.py",
                           trust=Provenance.USER_CONFIRMED).workflow
    return [dict(ref) for ref in workflow.requirements.custom_node_refs
            if ref.get("entry_add") is True]


def merge_entry_added_node_refs(
    retained: Iterable[Mapping[str, Any]], additions: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """An explicit replacement supersedes only matching retained declarations.

    Both entry publication and Agent preflight use this selection. New
    declarations are never merged with each other here: the canonical ref
    validator still rejects conflicting new pins or conflicts with authored
    source requirements. This is selection of source intent, not approval.
    """
    incoming = [dict(ref) for ref in additions]

    def repository(ref: Mapping[str, Any]) -> str:
        url = ref.get("url")
        return url.rstrip("/").removesuffix(".git") if isinstance(url, str) else ""

    slugs = {ref.get("slug") for ref in incoming if ref.get("slug")}
    repositories = {repo for ref in incoming if (repo := repository(ref))}
    return [
        dict(ref) for ref in retained
        if ref.get("slug") not in slugs and repository(ref) not in repositories
    ] + incoming


def _entry_selection(destination: Path) -> bytes | None:
    """Read exact selection bytes; an occupied invalid entry is not absence."""
    if not destination.exists() and not destination.is_symlink():
        return None
    entry_file = destination / "entry.json"
    if destination.is_symlink() or not destination.is_dir() or entry_file.is_symlink() or not entry_file.is_file():
        raise FileExistsError(f"not a replaceable entry: {destination}")
    return entry_file.read_bytes()


def _check_entry_selection(destination: Path, selected: bytes | None,
                           expected: bytes | None) -> None:
    if selected != expected:
        raise FileExistsError(f"entry selection changed; read the current entry before retrying: {destination}")


@contextmanager
def _entry_selection_lock(destination: Path) -> Iterator[None]:
    """One stable OS lock for new and existing selections, never a stage lock.

    Keep the lock file: unlinking it could let waiters lock different inodes.
    It is created only at publication, outside discovery's */entry.json scan.
    Case/trailing-dot aliases share a lock on case-insensitive filesystems;
    extra serialization of distinct POSIX names is harmless. Hashing avoids
    adding a filename-length restriction to valid entry ids.
    """
    if _fcntl is None and _msvcrt is None:
        raise OSError("entry selection requires a supported OS file lock")
    key = hashlib.sha256(destination.name.rstrip(".").casefold().encode("ascii")).hexdigest()
    lock_path = destination.parent / f".entry-selection-{key}.lock"
    if lock_path.is_symlink():
        raise FileExistsError(f"not a stable entry selection lock: {lock_path}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise FileExistsError(f"not a regular entry selection lock: {lock_path}")
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
        else:
            # Windows permits locking beyond EOF. Do not write/truncate the
            # shared file; LK_LOCK refuses after its bounded contention retry.
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
        try:
            if not os.path.samestat(opened, lock_path.lstat()):
                raise FileExistsError(f"entry selection lock changed: {lock_path}")
            yield
        finally:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            else:
                os.lseek(fd, 0, os.SEEK_SET)
                _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


class StagedEntryRevision:
    """One complete, unpublished entry revision and its selection token.

    Staging writes the bundle and manifest outside discovery. A caller may
    then perform actions and write revision-local sidecars before
    :meth:`finalize`. The exact ``entry.json`` bytes observed at staging are
    the compare-and-swap token: publication refuses a selection another
    writer changed in between, without altering that winner.

    ``expected_selection`` is only a comparison condition, never consent or
    grant authority; it does not hash or revalidate the contents of the
    previously selected bundle.
    """

    def __init__(self, *, root: Path, destination: Path, staging: Path,
                 staging_parent: Path | None, expected_selection: bytes | None,
                 replacing: bool) -> None:
        self.root = root
        self.destination = destination
        self.staging = staging
        self.staging_parent = staging_parent
        self.expected_selection = expected_selection
        self.replacing = replacing
        self._finalized = False
        self._discarded = False

    @property
    def revision(self) -> Path:
        """The staged revision directory, including its local entry.json."""
        return self.staging

    @property
    def entry(self) -> dict[str, Any]:
        """The staged manifest, resolved against the staged revision."""
        return load_entry(self.staging)

    def verify(self) -> dict[str, Any]:
        """Return the staged entry; refuse a damaged stage or moved selection."""
        if self._finalized or self._discarded:
            raise RuntimeError("staged entry revision is no longer available")
        entry = self.entry
        if self.replacing and not (self.staging / ".publish-entry.json").is_file():
            raise ValueError("staged entry revision lost its publication manifest")
        _check_entry_selection(self.destination, _entry_selection(self.destination),
                               self.expected_selection)
        return entry

    def finalize(self) -> dict[str, Any]:
        """Publish this revision by compare-and-swap; it is the only commit point.

        The complete immutable revision, including revision-local sidecars,
        becomes visible at one rename or replace. On any refusal or failure the
        staged revision is removed and the previous selection stays intact.
        """
        if self._finalized or self._discarded:
            raise RuntimeError("staged entry revision is no longer available")
        try:
            self.verify()
            # Refuse a moved selection before creating a publication lock.
            # The authoritative comparison still runs under that lock.
            _check_entry_selection(self.destination, _entry_selection(self.destination),
                                   self.expected_selection)
            with _entry_selection_lock(self.destination):
                _check_entry_selection(self.destination, _entry_selection(self.destination),
                                       self.expected_selection)
                if self.replacing:
                    os.replace(self.staging / ".publish-entry.json", self.destination / "entry.json")
                else:
                    os.rename(self.staging, self.destination)
                self._finalized = True
            # Capture our own successful selection before another publisher
            # can replace it; its immutable revision remains available later.
            return load_entry(self.destination)
        except BaseException:
            self.discard()
            raise

    def discard(self) -> None:
        """Remove the unpublished staged revision; a published revision stays."""
        if self._finalized or self._discarded:
            return
        self._discarded = True
        if self.staging_parent is not None:
            shutil.rmtree(self.staging_parent, ignore_errors=True)
        else:
            shutil.rmtree(self.staging, ignore_errors=True)


_SOURCE_MEMBER_KEYS = ("source_ref", "source_workflow_path", "source_path", "source_workflow")
_SOURCE_DIGEST_KEYS = ("source_hash", "source_digest")


def _provenance_mappings(workflow: Any, bundle_provenance: Any = None) -> list[Mapping[str, Any]]:
    mappings: list[Mapping[str, Any]] = []
    metadata = getattr(workflow, "metadata", None)
    if isinstance(metadata, Mapping):
        mappings.append(metadata)
        nested = metadata.get("provenance")
        if isinstance(nested, Mapping):
            mappings.append(nested)
    source_provenance = getattr(getattr(workflow, "source", None), "provenance", None)
    if isinstance(source_provenance, Mapping):
        mappings.append(source_provenance)
    if isinstance(bundle_provenance, Mapping):
        mappings.append(bundle_provenance)
    return mappings


def _declared_member_name(value: Any) -> str | None:
    """Return a bare bundle-member name, or None for a provenance path."""
    if not isinstance(value, str) or not value:
        return None
    if value in {".", ".."}:
        raise ValueError(f"declared bundle member {value!r} is invalid")
    if "/" in value or "\\" in value or Path(value).is_absolute():
        if ".." in PurePosixPath(value).parts or ".." in PureWindowsPath(value).parts:
            raise ValueError(f"declared bundle member {value!r} escapes the bundle directory")
        return None
    return value


def _declared_source_members(mappings: Iterable[Mapping[str, Any]]) -> set[str]:
    members: set[str] = set()
    for mapping in mappings:
        for key in _SOURCE_MEMBER_KEYS:
            name = _declared_member_name(mapping.get(key))
            if name is not None:
                members.add(name)
    return members


def _recorded_source_digests(mappings: Iterable[Mapping[str, Any]]) -> set[str]:
    digests: set[str] = set()
    for mapping in mappings:
        for key in _SOURCE_DIGEST_KEYS:
            value = mapping.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if not isinstance(value, str):
                raise ValueError(f"recorded source digest {value!r} is malformed")
            text = value.strip()
            hexpart = text[7:] if text[:7].lower() == "sha256:" else text
            hexpart = hexpart.lower()
            if len(hexpart) != 64 or any(char not in "0123456789abcdef" for char in hexpart):
                raise ValueError(f"recorded source digest {value!r} is malformed")
            digests.add(hexpart)
    return digests


def _bundle_source_members(canonical: Any) -> dict[str, bytes]:
    """Read the sibling members the bundle declares, verifying any digest."""
    workflow = canonical.workflow
    mappings = _provenance_mappings(workflow, canonical.provenance)
    names = _declared_source_members(mappings)
    if not names:
        return {}
    python_path = canonical.python_path
    if python_path is None:
        source_path = getattr(workflow.source, "path", None)
        if isinstance(source_path, (str, Path)) and Path(source_path).suffix.lower() == ".py":
            python_path = Path(source_path)
    if python_path is None:
        raise ValueError(
            f"source bundle declares {sorted(names)} but has no local Python source "
            "to carry them from; refusing to publish an incomplete entry"
        )
    source_dir = Path(python_path).resolve().parent
    members: dict[str, bytes] = {}
    for name in sorted(names):
        candidate = source_dir / name
        if not candidate.is_file():
            raise ValueError(
                f"source bundle declares {name!r} but {candidate} is missing; "
                "refusing to publish an incomplete entry"
            )
        if candidate.resolve().parent != source_dir:
            raise ValueError(
                f"declared bundle member {name!r} escapes the source bundle directory: {candidate}"
            )
        members[name] = candidate.read_bytes()
    digests = _recorded_source_digests(mappings)
    if len(digests) > 1:
        raise ValueError(
            f"source bundle records conflicting source digests {sorted(digests)}; "
            "refusing to publish an incomplete entry"
        )
    if digests:
        digest = next(iter(digests))
        if "source.json" in members:
            targets = ("source.json",)
        elif len(members) == 1:
            targets = tuple(members)
        else:
            raise ValueError(
                "source bundle records a source digest but declares multiple members "
                f"without source.json: {sorted(members)}; refusing to publish an incomplete entry"
            )
        for name in targets:
            actual = hashlib.sha256(members[name]).hexdigest()
            if actual != digest:
                raise ValueError(
                    f"declared bundle member {name!r} digest mismatch: "
                    f"recorded sha256:{digest}, actual sha256:{actual}; "
                    "refusing to publish an incomplete entry"
                )
    return members


def stage_entry_revision(source: str | Path, entry_id: str, directory: str | Path | None = None, *,
                         replace: bool = False, add: Iterable[str] = (),
                         added_node_refs: Iterable[Mapping[str, Any]] = (),
                         expected_selection: bytes | None | object = _ENTRY_SELECTION_UNSET,
                         ) -> StagedEntryRevision:
    """Stage a complete entry revision without publishing it.

    A Python source bundle's declared sibling members (such as ``source.json``)
    are carried into the staged revision; a missing or digest-mismatched
    member aborts publication before the commit point.
    Every new replacement uses revision-v2-* and retains its local entry.json,
    including imports with no hook. Historical revisions are never migrated.
    The entry directory and older bundle paths stay intact for readers that
    already loaded the old manifest. Retiring those bundles requires separate
    reader-aware cleanup; never remove them during publication.

    ``expected_selection`` is the exact previously observed root entry.json
    bytes (including id and selected bundle/revision path), or None for
    expected absence of the entire destination. Omission captures this call's
    starting selection, preserving sequential legacy calls.
    """
    from vibecomfy.custom_node_refs import apply_added_node_refs, resolve_added_node_refs
    from vibecomfy.porting.import_service import import_workflow_bytes
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle, load_bundle

    if not isinstance(entry_id, str) or not _ENTRY_ID.fullmatch(entry_id):
        raise ValueError("invalid entry id")
    if expected_selection is not _ENTRY_SELECTION_UNSET and expected_selection is not None and not isinstance(expected_selection, bytes):
        raise TypeError("expected_selection must be exact entry.json bytes or None for absence")
    root = Path(directory).expanduser() if directory is not None else entries_dir()
    destination = root / entry_id
    if not replace and (destination.exists() or destination.is_symlink()):
        raise FileExistsError(f"entry already exists: {destination}")
    selection = _entry_selection(destination)
    if expected_selection is _ENTRY_SELECTION_UNSET:
        expected_selection = selection
    _check_entry_selection(destination, selection, expected_selection)
    replacing = selection is not None
    retained_refs = []
    if replacing:
        if not replace:
            raise FileExistsError(f"entry already exists: {destination}")
        # Parse the same bytes as the comparison token, not a second selection
        # that could have changed since that read.
        previous = _validate(json.loads(selection.decode("utf-8"))).copy()
        previous["bundle"] = str((destination / Path(previous["bundle"]).expanduser()).resolve())
        if previous["id"] != entry_id:
            raise ValueError(f"entry id does not match destination: {destination}")
        retained_refs = entry_added_node_refs(previous)
    source_path = Path(source).expanduser()
    is_json = source_path.is_file() and source_path.suffix.lower() == ".json"
    # Agent preflight may supply its already-resolved declarations so the
    # approved identity is exactly the one written, even if a branch moved.
    refs = merge_entry_added_node_refs(retained_refs, [*added_node_refs, *resolve_added_node_refs(add)])
    artifacts = import_workflow_bytes(source_path.read_bytes(), workflow_id=entry_id, infer_inputs=True,
                                      added_node_refs=refs) if is_json else None
    root.mkdir(parents=True, exist_ok=True)
    # Keep a new revision's entry.json out of discover_entries' */entry.json
    # scan until the entire directory is published. Replacements are already
    # one level below the discovered entry directory.
    staging_parent = None if replacing else Path(tempfile.mkdtemp(prefix=".entry-stage-", dir=root))
    staging = (Path(tempfile.mkdtemp(prefix="revision-v2-", dir=destination))
               if replacing else staging_parent / entry_id)
    try:
        if not replacing:
            staging.mkdir()
        folder = staging / "bundle"
        folder.mkdir()
        if artifacts is not None:
            (folder / "workflow.py").write_bytes(artifacts.python_bytes)
            (folder / "workflow.vibe.json").write_bytes(artifacts.companion_bytes)
            (folder / "source.json").write_bytes(artifacts.source_bytes)
        else:
            canonical = load_bundle(source_path, trust=Provenance.USER_CONFIRMED)
            apply_added_node_refs(canonical.workflow, refs)
            extra_members = {
                folder / name: payload for name, payload in _bundle_source_members(canonical).items()
            }
            emit_bundle(
                canonical.workflow, folder / "workflow.py", canonical.provenance,
                extra_members=extra_members or None,
            )
        workflow = load_bundle(folder / "workflow.py", trust=Provenance.USER_CONFIRMED).workflow
        if artifacts is None:
            for name in sorted(_declared_source_members(_provenance_mappings(workflow))):
                if not (folder / name).is_file():
                    raise ValueError(
                        f"emitted bundle declares {name!r} but it was not carried into "
                        "the staged revision; refusing to publish an incomplete entry"
                    )
        manifest = draft_entry(workflow, entry_id, bundle="bundle", input_ambiguities=artifacts.report.get("input_ambiguities") if artifacts else None)
        (staging / "entry.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if replacing:
            # Every new v2 revision retains its local manifest as the sidecar
            # anchor. Direct callers write no approvals; they must not inherit
            # the root or any earlier revision's approvals. The publication
            # manifest is prepared now; finalize only swaps it in.
            manifest["bundle"] = f"{staging.name}/bundle"
            publication = staging / ".publish-entry.json"
            publication.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        if staging_parent is not None:
            shutil.rmtree(staging_parent, ignore_errors=True)
        else:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    return StagedEntryRevision(root=root, destination=destination, staging=staging,
                               staging_parent=staging_parent,
                               expected_selection=expected_selection, replacing=replacing)


def import_as_entry(source: str | Path, entry_id: str, directory: str | Path | None = None, *, replace: bool = False, add: Iterable[str] = (),
                    added_node_refs: Iterable[Mapping[str, Any]] = (),
                    before_publish: Callable[[dict[str, Any], Path], None] | None = None,
                    expected_selection: bytes | None | object = _ENTRY_SELECTION_UNSET) -> dict[str, Any]:
    """Import a complete bundle; explicitly replace an entry by swapping its manifest.

    The optional caller hook receives the loaded, unpublished entry and its
    revision directory (including entry.json). It may validate the actual
    bundle and write revision-local sidecars. Any exception aborts publication.
    ``expected_selection`` is the exact previously observed root entry.json
    bytes, or None for expected absence; omission captures this call's starting
    selection. A stale selection raises FileExistsError, without selecting this
    stage or altering the winner.
    """
    staged = stage_entry_revision(source, entry_id, directory, replace=replace, add=add,
                                  added_node_refs=added_node_refs,
                                  expected_selection=expected_selection)
    try:
        if before_publish is not None:
            before_publish(load_entry(staged.staging), staged.staging)
        return staged.finalize()
    finally:
        staged.discard()

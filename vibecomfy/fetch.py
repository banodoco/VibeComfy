"""Model download resolution and verification.

Destination authorization covers hostile/malformed metadata and pre-existing
symlinks.  Concurrent same-user hostile filesystem mutation between the
authorization and mutation rechecks is explicitly outside this owner's frozen
threat model; descriptor-relative ``openat`` protection is not required here.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx


def _configured_models_root() -> Path | None:
    for env_name in ("VIBECOMFY_MODELS_ROOT", "COMFY_MODELS_ROOT"):
        value = os.environ.get(env_name)
        if value:
            return Path(value)
    extra_model_paths = os.environ.get("COMFYUI_EXTRA_MODEL_PATHS_PATH")
    if extra_model_paths:
        path = Path(extra_model_paths)
        if path.suffix.lower() not in {".yaml", ".yml"}:
            return path
    # Consult local-library TOML config AFTER all env-var overrides (including
    # COMFYUI_EXTRA_MODEL_PATHS_PATH) but BEFORE the ComfyUI/models hardcoded
    # fallback — this lets a persistent repo/global config act as a default
    # without requiring an env var on every invocation.
    try:
        from vibecomfy.local_library import Slot
        from vibecomfy.local_library import resolved_path as _ll_resolved_path

        config_path = _ll_resolved_path(Slot.models)
        if config_path is not None:
            return config_path
    except Exception:
        pass
    return None


def models_root() -> Path:
    configured = _configured_models_root()
    if configured is not None:
        return configured
    try:
        from comfy.cmd.folder_paths import folder_names_and_paths

        return Path(folder_names_and_paths["checkpoints"][0][0]).parent
    except Exception:
        return Path("ComfyUI/models")


@dataclass(frozen=True)
class AssetRoots:
    models: Path
    comfyui: Path


def resolve_asset_roots(
    *, runtime_root: Path | None = None, root: Path | AssetRoots | None = None
) -> AssetRoots:
    """Resolve the separate authorization roots for model and target paths."""
    if isinstance(root, AssetRoots):
        return root
    comfy_path = (
        Path(runtime_root).expanduser() / "ComfyUI" if runtime_root is not None
        else Path(os.environ["COMFYUI_PATH"]).expanduser() if os.environ.get("COMFYUI_PATH")
        else None
    )
    if root is not None:
        models = Path(root)
    elif runtime_root is not None:
        models = _configured_models_root() or comfy_path / "models"
    else:
        models = models_root()
    models = models.expanduser()
    return AssetRoots(models=models, comfyui=comfy_path or models.parent)


def _relative_asset_path(value: Any, *, field: str) -> Path:
    """Reject platform-specific absolute paths and traversal before joining."""
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"model asset {field} must be a non-empty relative path")
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or bool(windows.root)
        or ".." in posix.parts
        or ".." in windows.parts
        or "\\" in value
        or value.endswith(("/", "\\"))
        or value.rstrip("/").rsplit("/", 1)[-1] == "."
        or (not posix.parts and not windows.parts)
    ):
        raise ValueError(
            f"model asset {field} must be a relative path without '..' segments: {value!r}"
        )
    return Path(value)


def _authorized_destination(root: Path, relative: Path, *, field: str) -> tuple[Path, Path]:
    """Return a stable authorization root and destination after resolving symlinks."""
    candidate = root / relative
    try:
        resolved_root = root.resolve(strict=False)
        resolved_candidate = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"model asset {field} could not be resolved safely: {relative!s}") from exc
    if resolved_candidate == resolved_root or not resolved_candidate.is_relative_to(resolved_root):
        raise ValueError(
            f"model asset {field} resolves outside its authorized root {resolved_root}: {relative!s}"
        )
    return resolved_root, resolved_candidate


def _destination_for_entry(
    entry: Mapping[str, Any], *, root: Path | AssetRoots | None = None
) -> tuple[Path, Path, str]:
    if "filename" in entry or "directory" in entry:
        raise ValueError("model assets require name and subdir; filename/directory aliases are not supported")
    roots = resolve_asset_roots(root=root)
    base = roots.models
    if "target_path" in entry:
        target_path = entry["target_path"]
        target = _relative_asset_path(target_path, field="target_path")
        if len(target.parts) < 3 or target.parts[0] != "custom_nodes":
            raise ValueError("model asset target_path is only for files inside a custom-node pack (custom_nodes/<pack>/...)")
        authorized_root, destination = _authorized_destination(
            roots.comfyui, target, field="target_path"
        )
        return authorized_root, destination, "target_path"
    from vibecomfy.model_assets import require_model_placement

    subdir = require_model_placement(entry)
    if not isinstance(subdir, str) or not subdir:
        raise KeyError("model asset entry requires explicit 'subdir'; directory aliases are not supported")
    relative_subdir = _relative_asset_path(subdir, field="subdir")
    relative_name = _relative_asset_path(entry["name"], field="name")
    authorized_root, destination = _authorized_destination(
        base, relative_subdir / relative_name, field="subdir/name"
    )
    return authorized_root, destination, "subdir/name"


def _assert_destination_stable(root: Path, destination: Path, *, field: str) -> None:
    """Reject a destination whose resolution changed after authorization."""
    try:
        current = destination.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"model asset {field} destination could not be re-authorized: {destination}"
        ) from exc
    if current != destination or not current.is_relative_to(root):
        raise ValueError(
            f"model asset {field} destination changed after authorization: "
            f"expected {destination}, resolved {current}"
        )


def _temp_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def _unlink_owned_temp(path: Path | None, identity: tuple[int, int] | None) -> None:
    if path is None or identity is None or _temp_identity(path) != identity:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _open_owned_temp(parent: Path) -> tuple[Path, Any, tuple[int, int]]:
    fd, tmp_name = tempfile.mkstemp(prefix=".vibecomfy-download-", suffix=".tmp", dir=parent)
    tmp = Path(tmp_name)
    identity: tuple[int, int] | None = None
    try:
        opened = os.fstat(fd)
        identity = (opened.st_dev, opened.st_ino)
        handle = os.fdopen(fd, "wb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        _unlink_owned_temp(tmp, identity)
        raise
    assert identity is not None
    return tmp, handle, identity


def local_path(entry: Mapping[str, Any], *, root: Path | AssetRoots | None = None) -> Path:
    _authorized_root, destination, _field = _destination_for_entry(entry, root=root)
    return destination


def is_present(entry: Mapping[str, Any], *, root: Path | AssetRoots | None = None) -> bool:
    path = local_path(entry, root=root)
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    if entry.get("gated") is True:
        return True
    return True


def verify(
    entry: Mapping[str, Any],
    path: Path | None = None,
    *,
    root: Path | AssetRoots | None = None,
    force: bool = False,
) -> bool:
    """Verify an asset, returning whether a durable receipt was reused.

    Receipts are only accepted when the expected digest, canonical path, and
    complete ``stat`` fingerprint all match. A false return means the file
    body was streamed and a fresh receipt was attempted.
    """
    resolved = path or local_path(entry, root=root)
    expected_size = entry.get("size_bytes")
    if isinstance(expected_size, int) and resolved.stat().st_size != expected_size:
        raise RuntimeError(
            f"size mismatch for {entry['name']}: expected {expected_size} bytes, got {resolved.stat().st_size}"
        )
    expected_sha = entry.get("sha256")
    if entry.get("gated") is True:
        return False
    if isinstance(expected_sha, str) and expected_sha:
        expected_sha = expected_sha.lower()
        fingerprint = _model_stat_fingerprint(resolved)
        receipt_path = _verification_receipt_path(resolved, root=root)
        if not force and _receipt_matches(
            receipt_path,
            path=resolved,
            expected_sha=expected_sha,
            expected_size=expected_size,
            fingerprint=fingerprint,
        ):
            return True
        digest = hashlib.sha256()
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
        actual_sha = digest.hexdigest()
        if actual_sha.lower() != expected_sha:
            raise RuntimeError(f"sha256 mismatch for {entry['name']}: expected {expected_sha}, got {actual_sha}")
        after = _model_stat_fingerprint(resolved)
        if after != fingerprint:
            raise RuntimeError(f"model changed while hashing {entry['name']}; retry verification")
        _write_verification_receipt(
            receipt_path,
            {
                "schema_version": 1,
                "path": str(resolved.resolve(strict=False)),
                "expected_sha256": expected_sha,
                "expected_size_bytes": expected_size,
                "stat": fingerprint,
                "actual_sha256": actual_sha.lower(),
            },
        )
    return False


def _source_receipt_matches(
    receipt_path: Path,
    *,
    path: Path,
    requested_url: str,
    requested_revision: str | None,
    fetch_url: str,
    fingerprint: dict[str, int],
) -> bool:
    """Return whether a URL resolution receipt still witnesses this file."""
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    stat_data = receipt.get("stat") if isinstance(receipt, dict) else None
    return (
        isinstance(receipt, dict)
        and receipt.get("schema_version") == 1
        and receipt.get("kind") == "model_url_resolution"
        and receipt.get("path") == str(path.resolve(strict=False))
        and receipt.get("requested_url") == requested_url
        and receipt.get("fetch_url", receipt.get("effective_url")) == fetch_url
        and receipt.get("hf_revision") == requested_revision
        and isinstance(stat_data, dict)
        and all(stat_data.get(field) == fingerprint.get(field) for field in ("inode", "size", "mtime_ns"))
        and isinstance(receipt.get("observed_sha256"), str)
        and len(receipt["observed_sha256"]) == 64
        and receipt.get("size_bytes") == fingerprint.get("size")
    )


def _write_source_receipt(
    receipt_path: Path,
    *,
    path: Path,
    requested_url: str,
    requested_revision: str | None,
    fetch_url: str,
    effective_url: str,
    fingerprint: dict[str, int],
    observed_sha256: str,
) -> None:
    """Persist URL, effective redirect, bytes identity, and stat evidence."""
    _write_verification_receipt(
        receipt_path,
        {
            "schema_version": 1,
            "kind": "model_url_resolution",
            "path": str(path.resolve(strict=False)),
            "requested_url": requested_url,
            "fetch_url": fetch_url,
            **(
                {"hf_revision": requested_revision}
                if requested_revision is not None
                else {}
            ),
            "effective_url": effective_url,
            "observed_sha256": observed_sha256.lower(),
            # Keep the source witness compatible with ``verify``'s existing
            # digest cache so a pinned entry can reuse the same receipt.
            "expected_sha256": observed_sha256.lower(),
            "actual_sha256": observed_sha256.lower(),
            "expected_size_bytes": fingerprint["size"],
            "size_bytes": fingerprint["size"],
            "stat": fingerprint,
        },
    )


def _refresh_source_receipt(
    receipt_path: Path,
    *,
    path: Path,
    requested_url: str,
    requested_revision: str | None,
    fetch_url: str,
    effective_url: str,
    fingerprint: dict[str, int],
) -> None:
    """Reattach URL fields after the legacy verification writer runs."""
    try:
        verification = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    observed = verification.get("actual_sha256") if isinstance(verification, dict) else None
    if isinstance(observed, str) and len(observed) == 64:
        _write_source_receipt(
            receipt_path,
            path=path,
            requested_url=requested_url,
            requested_revision=requested_revision,
            fetch_url=fetch_url,
            effective_url=effective_url,
            fingerprint=fingerprint,
            observed_sha256=observed,
        )


def read_resolution_receipt(
    entry: Mapping[str, Any], *, root: Path | AssetRoots | None = None
) -> dict[str, Any] | None:
    """Read the verified URL-resolution witness for a model entry, if valid."""
    path = local_path(entry, root=root)
    receipt_path = _verification_receipt_path(path, root=root)
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    requested_url = _strip_download_true(str(entry.get("url", "")))
    requested_revision = entry.get("hf_revision") or entry.get("revision")
    if not isinstance(requested_revision, str) or not requested_revision:
        requested_revision = None
    fetch_url = _effective_fetch_url(requested_url, requested_revision)
    if not path.is_file() or not _source_receipt_matches(
        receipt_path,
        path=path,
        requested_url=requested_url,
        requested_revision=requested_revision,
        fetch_url=fetch_url,
        fingerprint=_model_stat_fingerprint(path),
    ):
        return None
    return dict(receipt)


@dataclass(frozen=True)
class FirstUseBounds:
    """Caller-owned constraints, NOT a grant or an authenticity assertion.

    authorize must recheck the selected plan, current consent, exact source,
    destination, byte ceiling and actual loader policy. It may raise to
    cancel/refuse. Receipt helpers cannot decide any of those permissions.
    """

    max_bytes: int
    authorize: Callable[[Mapping[str, Any], Path, int], bool]


def _check_first_use(entry: Mapping[str, Any], path: Path, bounds: FirstUseBounds) -> None:
    if entry.get("sha256") not in (None, "") or entry.get("gated") is True:
        raise ValueError("first-use receipts require an ungated unknown-hash model")
    if type(bounds.max_bytes) is not int or bounds.max_bytes <= 0:
        raise ValueError("first-use model requires a positive byte ceiling")
    size = entry.get("size_bytes")
    if size is not None and (type(size) is not int or not 0 < size <= bounds.max_bytes):
        raise ValueError("declared model size is outside the first-use byte ceiling")
    url = entry.get("url")
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or parsed.fragment):
        raise ValueError("first-use model requires an explicit HTTP(S) source without credentials or fragment")
    if bounds.authorize(entry, path, bounds.max_bytes) is not True:
        raise PermissionError("bounded first-use model authorization refused")


def _check_observed_bytes(path: Path, sha: str, size: int) -> None:
    """Independently verify a staged or witnessed body without rewriting its receipt."""
    before = _model_stat_fingerprint(path)
    if before["size"] != size:
        raise RuntimeError("observed model size mismatch")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != sha or _model_stat_fingerprint(path) != before:
        raise RuntimeError("observed model bytes changed during verification")


def _check_observed_size(entry: Mapping[str, Any], size: int, bounds: FirstUseBounds) -> None:
    if type(size) is not int or not 0 < size <= bounds.max_bytes:
        raise RuntimeError("observed model size exceeds the first-use byte ceiling or is empty")
    if entry.get("size_bytes") is not None and entry["size_bytes"] != size:
        raise RuntimeError("observed model size differs from the declared size")


def _observed_pin(
    entry: Mapping[str, Any], bounds: FirstUseBounds, *, root: Path | AssetRoots | None,
) -> tuple[str, int]:
    path = local_path(entry, root=root)
    _check_first_use(entry, path, bounds)
    receipt = read_resolution_receipt(entry, root=root)
    if receipt is None:
        raise RuntimeError("no matching source receipt for the observed model")
    sha, size = receipt.get("observed_sha256"), receipt.get("size_bytes")
    if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{64}", sha) is None:
        raise RuntimeError("invalid observed model SHA-256")
    _check_observed_size(entry, size, bounds)
    _check_observed_bytes(path, sha, size)
    _check_first_use(entry, path, bounds)
    return sha, size


_BUNDLE_MODEL_RECEIPT = "observed-models.json"


def _model_declaration_sha256(entry: Mapping[str, Any]) -> str:
    from vibecomfy.model_assets import canonical_model_requirement

    # Omitted optional fields and explicit null have the same canonical meaning.
    # Everything else, including source, revision and placement, remains bound.
    body = json.dumps(canonical_model_requirement(entry), sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def write_bundle_model_receipts(
    bundle: Path,
    approved: Iterable[tuple[Mapping[str, Any], FirstUseBounds]],
    *,
    root: Path | AssetRoots | None = None,
) -> None:
    """Write observed fingerprints into a NEW, unpublished bundle revision.

    The caller owns entry publication (import_as_entry's before_publish hook)
    and must recheck authorization/cancellation at its final commit point.
    This is not a cache writer: receipt publication errors must abort the
    revision. A fingerprint never authorizes a download or a loader.
    """
    bundle = Path(bundle)
    if bundle.is_symlink() or not bundle.is_dir():
        raise ValueError("observed model receipt requires a staged bundle directory")
    path = bundle / _BUNDLE_MODEL_RECEIPT
    if path.exists() or path.is_symlink():
        raise FileExistsError("observed model receipt already exists in this revision")
    records: dict[str, dict[str, Any]] = {}
    checks = []
    for entry, bounds in approved:
        declaration = _model_declaration_sha256(entry)
        if declaration in records:
            raise ValueError("duplicate observed model declaration")
        sha, size = _observed_pin(entry, bounds, root=root)
        records[declaration] = {
            "declaration_sha256": declaration, "observed_sha256": sha, "size_bytes": size,
        }
        checks.append((entry, bounds))
    if not records:
        raise ValueError("observed model receipt requires at least one approved declaration")
    payload = {
        "schema_version": 1,
        "kind": "observed_model_fingerprints",
        "models": [records[key] for key in sorted(records)],
    }
    fd, temporary = tempfile.mkstemp(prefix=".observed-models-", dir=bundle)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for entry, bounds in checks:
            # Do not publish a stale witness if bytes or authority changed
            # while preparing the revision.
            sha, size = _observed_pin(entry, bounds, root=root)
            if records[_model_declaration_sha256(entry)] != {
                "declaration_sha256": _model_declaration_sha256(entry),
                "observed_sha256": sha, "size_bytes": size,
            }:
                raise RuntimeError("observed model changed before receipt publication")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_bundle_model_receipts(
    bundle: Path, entries: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Project saved hash/size onto exact declarations for the next plan.

    The selected bundle is supplied by the entry reader. Missing receipts
    supply no pins; malformed or unmatched receipts refuse rather than
    silently re-fingerprint another source. Keep all other declaration fields
    and the caller's existing download/loader/target policy intact.
    """
    result = [dict(entry) for entry in entries]
    path = Path(bundle) / _BUNDLE_MODEL_RECEIPT
    if path.is_symlink():
        raise ValueError("observed model receipt must not be a symlink")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return result
    if (not isinstance(payload, dict) or set(payload) != {"schema_version", "kind", "models"}
            or type(payload["schema_version"]) is not int or payload["schema_version"] != 1
            or payload["kind"] != "observed_model_fingerprints"
            or not isinstance(payload["models"], list) or not payload["models"]):
        raise ValueError("invalid bundle observed model receipt")
    records = {}
    for record in payload["models"]:
        if (not isinstance(record, dict)
                or set(record) != {"declaration_sha256", "observed_sha256", "size_bytes"}
                or any(not isinstance(record[key], str) or re.fullmatch(r"[0-9a-f]{64}", record[key]) is None
                       for key in ("declaration_sha256", "observed_sha256"))
                or type(record["size_bytes"]) is not int or record["size_bytes"] <= 0
                or record["declaration_sha256"] in records):
            raise ValueError("invalid or duplicate bundle observed model fingerprint")
        records[record["declaration_sha256"]] = record
    matched = set()
    for entry in result:
        declaration = _model_declaration_sha256(entry)
        record = records.get(declaration)
        if record is None:
            continue
        if entry.get("sha256") not in (None, "") or entry.get("gated") is True:
            raise ValueError("observed fingerprint cannot override a pinned or gated model")
        if entry.get("size_bytes") is not None and (
            type(entry["size_bytes"]) is not int or entry["size_bytes"] != record["size_bytes"]
        ):
            raise ValueError("observed fingerprint conflicts with declared size")
        entry["sha256"] = record["observed_sha256"]
        entry["size_bytes"] = record["size_bytes"]
        matched.add(declaration)
    if matched != set(records):
        raise ValueError("observed model receipt does not match the selected declarations")
    return result


def _model_stat_fingerprint(path: Path) -> dict[str, int]:
    stat = path.stat()
    return {
        "dev": int(stat.st_dev),
        "inode": int(stat.st_ino),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _verification_receipt_path(path: Path, *, root: Path | AssetRoots | None = None) -> Path:
    canonical = str(path.resolve(strict=False))
    cache_root = resolve_asset_roots(root=root).models.expanduser().resolve(strict=False)
    key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return cache_root / ".vibecomfy" / "model-verification" / f"{key}.json"


def _receipt_matches(
    receipt_path: Path,
    *,
    path: Path,
    expected_sha: str,
    expected_size: Any,
    fingerprint: dict[str, int],
) -> bool:
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    receipt_stat = receipt.get("stat") if isinstance(receipt, dict) else None
    # ``st_dev`` is not stable for persistent volumes across container/pod
    # remounts (the same file can report a different device number).  Keep it
    # in receipts for diagnostics, but use the stable identity fields below
    # for cache validity so a remount does not trigger a multi-GB rehash.
    stat_matches = isinstance(receipt_stat, dict) and all(
        receipt_stat.get(field) == fingerprint.get(field)
        for field in ("inode", "size", "mtime_ns")
    )
    receipt_size = receipt.get("expected_size_bytes") if isinstance(receipt, dict) else None
    # ``size_bytes`` is optional on workflow/attempt assets.  A receipt made
    # by model ensure may have it while a later attempt manifest omits it;
    # the current stat size (and the pre-check above when an expected size is
    # supplied) still provides the size/mutation guard in either direction.
    size_metadata_matches = receipt_size is None or receipt_size == fingerprint.get("size")
    if expected_size is not None and receipt_size is not None:
        size_metadata_matches = size_metadata_matches and receipt_size == expected_size
    return (
        isinstance(receipt, dict)
        and receipt.get("schema_version") == 1
        and receipt.get("path") == str(path.resolve(strict=False))
        and str(receipt.get("expected_sha256", "")).lower() == expected_sha
        and size_metadata_matches
        and stat_matches
        and str(receipt.get("actual_sha256", "")).lower() == expected_sha
    )


def _write_verification_receipt(path: Path, receipt: dict[str, Any]) -> None:
    """Atomically publish a receipt; verification remains valid if caching fails."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(receipt, handle, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except OSError:
        # A read-only/shared model mount must not turn a successful hash check
        # into a failed model ensure merely because its cache is unwritable.
        return


def _hf_credential_host(url: str) -> bool:
    """Allow credentials only over HTTPS to Hugging Face's DNS namespaces."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (
        host in {"huggingface.co", "hf.co"}
        or host.endswith((".huggingface.co", ".hf.co"))
    )


@contextmanager
def _download_stream(url: str, *, client: Any, timeout: httpx.Timeout):
    """Rebuild credentials on each hop instead of trusting client redirects."""
    stream = client.stream if client is not None else httpx.stream
    for redirect_count in range(21):
        headers: dict[str, str] = {}
        if _hf_credential_host(url):
            token = os.environ.get("HF_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token}"
        with stream("GET", url, follow_redirects=False, headers=headers, timeout=timeout) as response:
            # The Agent's resuming wrapper exposes the underlying response
            # rather than forwarding its redirect headers.
            raw_response = getattr(response, "_response", response)
            location = httpx.Headers(getattr(raw_response, "headers", {})).get("location")
            if response.status_code not in {301, 302, 303, 307, 308} or not location:
                yield response
                return
            if redirect_count == 20:
                raise httpx.TooManyRedirects(
                    "Exceeded maximum allowed redirects.", request=httpx.Request("GET", url)
                )
            response_url = str(getattr(response, "url", None) or url)
            url = str(httpx.URL(response_url).join(location))


def download(
    entry: Mapping[str, Any],
    *,
    force: bool = False,
    force_verify: bool = False,
    client: Any = None,
    root: Path | AssetRoots | None = None,
    quiet: bool = False,
    first_use: FirstUseBounds | None = None,
) -> Path:
    authorized_root, path, destination_field = _destination_for_entry(entry, root=root)
    first_use_destination = None
    if first_use is not None:
        if force:
            raise ValueError("bounded first-use cannot force-replace a model")
        _check_first_use(entry, path, first_use)
        if path.is_file():
            first_use_destination = _model_stat_fingerprint(path)
    name = str(entry["name"])
    requested_url = _strip_download_true(str(entry.get("url", "")))
    requested_revision = entry.get("hf_revision") or entry.get("revision")
    if not isinstance(requested_revision, str) or not requested_revision:
        requested_revision = None
    fetch_url = _effective_fetch_url(requested_url, requested_revision)
    receipt_path = _verification_receipt_path(path, root=root)
    if path.is_file() and path.stat().st_size > 0 and not force:
        fingerprint = _model_stat_fingerprint(path)
        if _source_receipt_matches(
            receipt_path,
            path=path,
            requested_url=requested_url,
            requested_revision=requested_revision,
            fetch_url=fetch_url,
            fingerprint=fingerprint,
        ):
            if first_use is not None:
                _observed_pin(entry, first_use, root=root)
                return path
            prior_source = None
            try:
                prior_source = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                pass
            cached = verify(entry, path, root=root, force=force_verify)
            if force_verify:
                _refresh_source_receipt(
                    receipt_path,
                    path=path,
                    requested_url=requested_url,
                    requested_revision=requested_revision,
                    fetch_url=fetch_url,
                    effective_url=(
                        str(prior_source.get("effective_url", requested_url))
                        if isinstance(prior_source, dict)
                        else requested_url
                    ),
                    fingerprint=_model_stat_fingerprint(path),
                )
            if not quiet:
                print(f"skipped {name}" + (" (cached sha256)" if cached else " (cached URL resolution)"))
            return path
        if first_use is not None:
            raise RuntimeError("existing model has no matching source receipt; refusing first-use replacement")
        # A URL-only asset has no safe local identity until either its source
        # receipt matches or its authored checksum has been verified below.
        # Never turn arbitrary pre-existing bytes into a URL receipt: they may
        # belong to an unrelated source with the same destination filename.
        try:
            prior_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            prior_receipt = None
        source_url_changed = (
            isinstance(prior_receipt, dict)
            and prior_receipt.get("kind") == "model_url_resolution"
            and prior_receipt.get("requested_url") != requested_url
        )
        source_revision_changed = (
            isinstance(prior_receipt, dict)
            and prior_receipt.get("kind") == "model_url_resolution"
            and requested_revision is not None
            and prior_receipt.get("hf_revision") != requested_revision
        )
        if (
            not source_url_changed
            and not source_revision_changed
            and isinstance(entry.get("sha256"), str)
            and entry.get("sha256")
            and entry.get("gated") is not True
        ):
            # A pinned model can validate a changed stat without downloading
            # again.  Refresh the URL witness from the verification receipt.
            verify(entry, path, root=root, force=force_verify)
            _refresh_source_receipt(
                receipt_path,
                path=path,
                requested_url=requested_url,
                requested_revision=requested_revision,
                fetch_url=fetch_url,
                effective_url=(
                    str(prior_receipt.get("effective_url", fetch_url))
                    if isinstance(prior_receipt, dict)
                    else fetch_url
                ),
                fingerprint=_model_stat_fingerprint(path),
            )
            if not quiet:
                print(f"skipped {name} (cached sha256)")
            return path
    url = fetch_url
    timeout = httpx.Timeout(60, read=None)
    stream_context = _download_stream(url, client=client, timeout=timeout)

    _assert_destination_stable(authorized_root, path, field=destination_field)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    tmp_identity: tuple[int, int] | None = None
    effective_url = url
    digest = hashlib.sha256()
    size_bytes = 0
    try:
        with stream_context as response:
            _raise_for_status(response.status_code, url)
            effective_url = str(getattr(response, "url", url))
            _assert_destination_stable(authorized_root, path, field=destination_field)
            tmp, handle, tmp_identity = _open_owned_temp(path.parent)
            with handle:
                for chunk in response.iter_bytes():
                    if chunk:
                        if first_use is not None:
                            ceiling = min(first_use.max_bytes, entry.get("size_bytes") or first_use.max_bytes)
                            if size_bytes + len(chunk) > ceiling:
                                raise RuntimeError("download exceeds the first-use byte ceiling or declared size")
                        handle.write(chunk)
                        digest.update(chunk)
                        size_bytes += len(chunk)
        _assert_destination_stable(authorized_root, path, field=destination_field)
        if tmp is None or tmp_identity is None or _temp_identity(tmp) != tmp_identity:
            raise RuntimeError("download temporary file changed before final replace")
        if first_use is not None:
            _check_observed_size(entry, size_bytes, first_use)
            _check_observed_bytes(tmp, digest.hexdigest(), size_bytes)
            _check_first_use(entry, path, first_use)
            current_destination = _model_stat_fingerprint(path) if path.is_file() else None
            if current_destination != first_use_destination:
                raise RuntimeError("model destination changed before first-use publication")
            if _temp_identity(tmp) != tmp_identity:
                raise RuntimeError("download temporary file changed before final replace")
            # The staged body is the witnessed bytes.  Publish its receipt at
            # the final path before the swap: os.replace preserves the inode,
            # size and mtime, so the receipt already describes the published
            # file if publication is interrupted after the replace.
            _write_source_receipt(
                receipt_path,
                path=path,
                requested_url=requested_url,
                requested_revision=requested_revision,
                fetch_url=fetch_url,
                effective_url=effective_url,
                fingerprint=_model_stat_fingerprint(tmp),
                observed_sha256=digest.hexdigest(),
            )
        _assert_destination_stable(authorized_root, path, field=destination_field)
        os.replace(tmp, path)
        _assert_destination_stable(authorized_root, path, field=destination_field)
    except BaseException:
        _unlink_owned_temp(tmp, tmp_identity)
        raise
    fingerprint = _model_stat_fingerprint(path)
    if fingerprint["size"] != size_bytes:
        raise RuntimeError(f"downloaded size changed while publishing {name}")
    verify(entry, path, root=root, force=True)
    _write_source_receipt(
        receipt_path,
        path=path,
        requested_url=requested_url,
        requested_revision=requested_revision,
        fetch_url=fetch_url,
        effective_url=effective_url,
        fingerprint=fingerprint,
        observed_sha256=digest.hexdigest(),
    )
    return path


def _effective_fetch_url(url: str, revision: str | None) -> str:
    """Apply the supported Hugging Face revision selector to an asset URL.

    ``hf_revision`` is meaningful for Hugging Face ``resolve``/``blob`` asset
    URLs. Other URL authorities remain unchanged because a generic rewrite
    could change their API semantics.
    """
    if not revision:
        return url
    parsed = urlsplit(url)
    if (parsed.hostname or "").lower() not in {
        "huggingface.co",
        "www.huggingface.co",
        "hf.co",
        "www.hf.co",
    }:
        raise ValueError(
            "unsupported hf_revision selector: only Hugging Face resolve/blob "
            "URLs support revision pinning; use a supported URL or remove hf_revision"
        )
    parts = parsed.path.split("/")
    for marker in ("resolve", "blob"):
        try:
            marker_index = parts.index(marker)
        except ValueError:
            continue
        if marker_index + 1 >= len(parts) or not parts[marker_index + 1]:
            continue
        parts[marker_index + 1] = quote(revision, safe="")
        return urlunsplit((parsed.scheme, parsed.netloc, "/".join(parts), parsed.query, parsed.fragment))
    raise ValueError(
        "unsupported hf_revision selector: Hugging Face URL must contain a "
        "resolve/<revision>/... or blob/<revision>/... path"
    )


def download_many(
    entries: list[dict],
    *,
    force: bool = False,
    force_verify: bool = False,
    root: Path | AssetRoots | None = None,
    max_workers: int = 2,
    quiet: bool = False,
) -> list[Path]:
    if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
        raise ValueError("max_workers must be a positive integer")

    def download_one(entry: dict) -> tuple[dict, Path, bool]:
        name = str(entry.get("name", "<unknown>"))
        was_present = is_present(entry, root=root) and not force
        path = download(
            entry, force=force, force_verify=force_verify, root=root, quiet=quiet
        )
        return entry, path, was_present

    paths: list[Path] = []
    failures = 0
    pool: ThreadPoolExecutor | None = None
    try:
        if max_workers > 1 and len(entries) >= 2:
            pool = ThreadPoolExecutor(
                max_workers=min(max_workers, len(entries)),
                thread_name_prefix="vibecomfy-fetch",
            )
            pending = [(entry, pool.submit(download_one, entry)) for entry in entries]
        else:
            pending = [(entry, None) for entry in entries]
        for entry, future in pending:
            name = str(entry.get("name", "<unknown>"))
            try:
                _entry, path, was_present = (
                    download_one(entry) if future is None else future.result()
                )
            except Exception as exc:
                failures += 1
                if not quiet:
                    print(f"failed {name}: {exc}")
                continue
            paths.append(path)
            if not quiet and not was_present:
                print(f"downloaded {name} -> {path}")
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    if failures:
        raise RuntimeError(f"{failures} failures")
    return paths


def _raise_for_status(status_code: int, url: str) -> None:
    if status_code in {401, 403}:
        raise PermissionError(f"License-gated download blocked for {url} — set HF_TOKEN or accept the license at the source URL.")
    if status_code == 404:
        raise FileNotFoundError(f"Asset not found at {url}")
    if not 200 <= status_code < 300:
        raise RuntimeError(f"HTTP {status_code} fetching {url}")


from vibecomfy.model_assets import _strip_download_true as _strip_download_true  # noqa: E402,F401


__all__ = [
    "FirstUseBounds",
    "download",
    "download_many",
    "is_present",
    "local_path",
    "models_root",
    "read_bundle_model_receipts",
    "read_resolution_receipt",
    "verify",
    "write_bundle_model_receipts",
]

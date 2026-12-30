"""Read-only candidate proposals for unknown node classes and model files.

`vibecomfy nodes resolve` composes the existing pack resolver, a no-clone
``git ls-remote`` and the Hugging Face tree API into *proposals* a reviewer can
approve later. Nothing here is an approval: no file is written, no lockfile or
approval record is mutated, and no repository is cloned.

A proposal is emitted only for evidence that can be named exactly:

* a node pack: the source repository plus its 40-hex Git commit, and the
  unknown class types that resolve to it;
* a model file: the Hugging Face URL plus its 64-hex LFS object id, marked
  ``digest_status: "unverified remote digest"``.

Anything else — an unresolvable class, a commit ``git ls-remote`` does not
confirm, or a non-LFS SHA-1 blob entry — becomes a refusal carrying the reason,
never a silent proposal. Real SHA-256 verification stays in ``sync_models``.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

GIT_SHA_LENGTH = 40
LFS_OID_LENGTH = 64
UNVERIFIED_DIGEST = "unverified remote digest"

_HEX = frozenset("0123456789abcdef")

ResolvePack = Callable[[str], Any]
LsRemote = Callable[[str, str], str | None]
HfTree = Callable[[str], Iterable[Mapping[str, Any]]]


def _is_hex(value: Any, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and set(value.lower()) <= _HEX


@dataclass(frozen=True)
class ClassProposal:
    """An unapproved node-pack candidate for one or more unknown class types."""

    repo: str
    commit: str
    classes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "commit": self.commit, "classes": list(self.classes)}


@dataclass(frozen=True)
class ModelProposal:
    """An unapproved model-file candidate identified by its remote LFS object."""

    hf_url: str
    lfs_oid: str
    digest_status: str = UNVERIFIED_DIGEST

    def to_dict(self) -> dict[str, Any]:
        return {"hf_url": self.hf_url, "lfs_oid": self.lfs_oid, "digest_status": self.digest_status}


@dataclass(frozen=True)
class Refusal:
    """An input that could not become an exact proposal, with its reason."""

    kind: str
    input: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "input": self.input, "reason": self.reason}


@dataclass(frozen=True)
class ResolveReport:
    classes: tuple[ClassProposal, ...] = ()
    models: tuple[ModelProposal, ...] = ()
    refused: tuple[Refusal, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "classes": [proposal.to_dict() for proposal in self.classes],
            "models": [proposal.to_dict() for proposal in self.models],
            "refused": [refusal.to_dict() for refusal in self.refused],
        }


def _ref(source: Any) -> Any:
    """The pack ref inside a resolution object, tolerating a bare ref."""
    return getattr(source, "ref", source)


def _repo_of(ref: Any) -> str | None:
    # PackRef.source identifies the provider. Legacy adapters put a URL there.
    value = getattr(ref, "url", None) or getattr(ref, "source", None)
    if isinstance(value, str) and value.strip().startswith("https://"):
        return value.strip()
    return None


def resolve_candidates(
    *,
    classes: Sequence[str] = (),
    models: Sequence[str] = (),
    resolve_pack: ResolvePack | None = None,
    ls_remote: LsRemote | None = None,
    hf_tree: HfTree | None = None,
) -> ResolveReport:
    """Compose read-only transports into at most one proposal per exact source.

    ``resolve_pack``, ``ls_remote`` and ``hf_tree`` default to the real
    transports and are injectable so tests run fully offline.
    """
    resolve_pack = resolve_pack or _default_resolve_pack
    ls_remote = ls_remote or _default_ls_remote
    hf_tree = hf_tree or _default_hf_tree

    grouped: dict[tuple[str, str], list[str]] = {}
    order: list[tuple[str, str]] = []
    refused: list[Refusal] = []

    for class_type in classes:
        try:
            ref = _ref(resolve_pack(class_type))
        except Exception as exc:  # resolution failure is a refusal, not a crash
            refused.append(Refusal("class", class_type, f"unresolved: {exc}"))
            continue
        repo = _repo_of(ref)
        commit = getattr(ref, "commit", None)
        if not repo:
            refused.append(Refusal("class", class_type, "resolved pack names no source repository"))
            continue
        if not _is_hex(commit, GIT_SHA_LENGTH):
            refused.append(Refusal("class", class_type, "resolved pack names no 40-hex commit"))
            continue
        try:
            confirmed = ls_remote(repo, commit)
        except Exception as exc:
            refused.append(Refusal("class", class_type, f"git ls-remote failed: {exc}"))
            continue
        if confirmed != commit:
            refused.append(Refusal("class", class_type, f"git ls-remote does not confirm commit {commit}"))
            continue
        key = (repo, commit)
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(class_type)

    proposals = tuple(ClassProposal(repo, commit, tuple(grouped[(repo, commit)])) for repo, commit in order)

    model_proposals: list[ModelProposal] = []
    for hf_url in models:
        try:
            entries = list(hf_tree(hf_url))
        except Exception as exc:
            refused.append(Refusal("model", hf_url, f"Hugging Face tree lookup failed: {exc}"))
            continue
        for entry in entries:
            if str(entry.get("type", "")) == "directory":
                continue
            path = str(entry.get("path", ""))
            lfs = entry.get("lfs") if isinstance(entry.get("lfs"), Mapping) else None
            oid = lfs.get("oid") if lfs else None
            if _is_hex(oid, LFS_OID_LENGTH):
                model_proposals.append(ModelProposal(f"{hf_url.rstrip('/')}/{path}", str(oid)))
                continue
            blob = entry.get("oid")
            if _is_hex(blob, GIT_SHA_LENGTH):
                refused.append(Refusal("model", f"{hf_url.rstrip('/')}/{path}",
                                       "non-LFS SHA-1 blob entry; real verification stays in sync_models"))
            else:
                refused.append(Refusal("model", f"{hf_url.rstrip('/')}/{path}",
                                       "remote entry carries no LFS object id"))

    return ResolveReport(classes=proposals, models=tuple(model_proposals), refused=tuple(refused))


def _default_resolve_pack(class_type: str) -> Any:
    from vibecomfy.registry.pack_resolver import resolve_pack

    return resolve_pack(class_type, write_cache=False)


def _default_ls_remote(repo: str, commit: str) -> str | None:
    """Check advertised object IDs. A commit is not a ref-name pattern."""
    parsed = urlsplit(repo)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or "\\" in repo or any(c.isspace() for c in repo)):
        return None
    process = subprocess.run(
        ["git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
         "-c", "credential.helper=", "ls-remote", "--exit-code", "--", repo],
        capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )
    if process.returncode != 0:
        return None
    for line in process.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if sha.lower() == commit.lower() and (name == "HEAD" or name.startswith("refs/")):
            return commit
    return None


def _default_hf_tree(hf_url: str) -> Iterable[Mapping[str, Any]]:
    """List a Hugging Face repository tree (metadata only, no download)."""
    import httpx

    from urllib.parse import urlparse

    parsed = urlparse(hf_url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or "huggingface.co" not in parsed.netloc:
        raise ValueError(f"not a Hugging Face repository URL: {hf_url}")
    model_id = "/".join(parts[:2])
    response = httpx.get(
        f"https://huggingface.co/api/models/{model_id}/tree/main",
        params={"recursive": "true"}, timeout=15.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError(f"unexpected Hugging Face tree payload for {hf_url}")
    return payload


__all__ = [
    "ClassProposal",
    "ModelProposal",
    "Refusal",
    "ResolveReport",
    "resolve_candidates",
    "GIT_SHA_LENGTH",
    "LFS_OID_LENGTH",
    "UNVERIFIED_DIGEST",
]

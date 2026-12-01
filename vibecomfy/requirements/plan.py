"""P90 WS-2a: snapshot explicitly supplied requirements, without observing a target.

Version 1 accepts a normalized JSON workflow and a caller-selected Linux target
descriptor, or ``None``. A descriptor supplies ``placement_class``, ``host_id``,
``environment_id``, ``root``, ``interpreter`` and the separate ``models_root``.
Requirements use the existing manifest node fields
(``repo``, full ``commit``, ``requirements_txt``, ordered ``pip_no_deps``), plus
``kind='node_pack'`` and a ComfyUI-relative ``destination``. Models use existing
asset fields (``name``, ``subdir``, ``url``, ``sha256``, ``size_bytes``, optional
``hf_revision``/``target_path``), plus ``kind='model'``. No source or pin is inferred.

Object keys, requirements and caller-supplied gaps are unordered; every other
array, especially recipes and workflow inputs, retains order and multiplicity.
Duplicate node sources, model identities and destinations are rejected before
sorting. Missing model source/hash/size/revision remain explicit nulls. ``bytes``
is the sum of declared model sizes, or unknown if any size, node-code dependency
size, or caller-reported gap is unknown. It is not a measured transfer/disk cost.

Only lexical paths are compared. The caller must supply normalized absolute
target roots; symlinks, availability, capacity and identity are not observed.
``target_bound`` means a descriptor was supplied, never ready or authorized.
An absent target is explicitly ``not_applicable`` with a ``target_absent`` gap.
There is no consent field: existing approval records remain separately owned.
Recognizable inline credentials are refused, including URL query/fragment
carriers and named credential fields anywhere in supplied JSON. Accepted data
is never redacted or rewritten for this check. Arbitrary strings are not proven
secret-free: callers still need a non-secret workflow/gap projection, including
an agreed credential-reference contract, before consumers display or save it.

The digest is SHA-256 of ``b'vibecomfy.requirements.plan.v1\\0'`` followed by the
UTF-8 canonical JSON of every field except ``digest``. JSON uses sorted keys,
compact separators, ASCII escapes and finite numbers. Deserialization validates
the version, schema, derived fields and digest; this proves consistency only.
No lookup, registry read, file I/O, environment access, installer or writer runs.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from vibecomfy.fetch import _relative_asset_path
from vibecomfy.model_assets import canonical_model_requirement
from vibecomfy.node_approvals import PLACEMENT_CLASSES
from vibecomfy.node_recipes import RECIPE_FIELDS, canonical_recipe

from ._credentials import reject_credential_field, reject_credential_text, reject_url_credentials


PLAN_VERSION = 1
_CONTEXT = b"vibecomfy.requirements.plan.v1\0"
_TARGET_FIELDS = frozenset({"placement_class", "host_id", "environment_id", "root", "interpreter", "models_root"})
_PLAN_FIELDS = frozenset({"version", "workflow", "target", "requirements", "gaps", "bytes", "applicability", "digest"})


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _copy_json(value: Any, ancestors: frozenset[int] = frozenset()) -> Any:
    """Copy JSON without coercing keys, nonfinite numbers or arbitrary objects."""
    if type(value) is str:
        reject_credential_text(value)
        return value
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if id(value) in ancestors:
        raise ValueError("plan data must be acyclic JSON")
    parents = ancestors | {id(value)}
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("plan JSON object keys must be strings")
        for key, item in value.items():
            reject_credential_text(key)
            reject_credential_field(key, item)
        return {key: _copy_json(item, parents) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_copy_json(item, parents) for item in value]
    raise ValueError("plan data must contain only finite JSON values")


def _object(value: Any, *, required: set[str] | frozenset[str],
            optional: set[str] | frozenset[str] = frozenset(), label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not required <= value.keys() or value.keys() - (required | optional):
        raise ValueError(f"invalid {label} fields")
    return dict(value)


def _text(value: Any, label: str) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"{label} must be a nonempty normalized string")
    return value


def _hash(value: Any, length: int, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is None:
        raise ValueError(f"{label} must be a full lowercase {length}-hex digest")
    return value


def _source(value: Any, label: str) -> str:
    value = _text(value, label)
    reject_url_credentials(value)
    try:
        parsed = urlsplit(value)
        # Validate a supplied port without resolving or rewriting the URI.
        _ = parsed.port
    except ValueError:
        raise ValueError(f"{label} must be a valid absolute source URI") from None
    if not parsed.scheme:
        raise ValueError(f"{label} must be an absolute source URI without embedded credentials")
    return value


def _relative(value: Any, label: str) -> str:
    return _relative_asset_path(_text(value, label), field=label).as_posix()


def _absolute(value: Any, label: str) -> str:
    value = _text(value, label)
    path = PurePosixPath(value)
    if not path.is_absolute() or value.startswith("//") or ".." in path.parts or "\\" in value:
        raise ValueError(f"{label} must be an absolute Linux path without traversal")
    return path.as_posix()


def _target(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    row = _object(value, required=_TARGET_FIELDS, label="target descriptor")
    result = {key: _text(item, f"target.{key}") for key, item in row.items()}
    if result["placement_class"] not in PLACEMENT_CLASSES:
        raise ValueError("target placement_class must be local, attached or runpod")
    for key in ("root", "interpreter", "models_root"):
        result[key] = _absolute(result[key], f"target.{key}")
    return result


def _requirement(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("requirement must be an object")
    if value.get("kind") == "node_pack":
        row = _object(value, required={"kind", "repo", "commit", "destination"},
                      optional=RECIPE_FIELDS, label="node pack requirement")
        row["repo"] = _source(row["repo"], "repo")
        row["commit"] = _hash(row["commit"], 40, "commit")
        row["destination"] = _relative(row["destination"], "destination")
        parts = row["destination"].split("/")
        if len(parts) != 2 or parts[0] != "custom_nodes":
            raise ValueError("node destination must be custom_nodes/<pack>")
        row.update(canonical_recipe({key: row[key] for key in RECIPE_FIELDS if key in row}))
        return row
    if value.get("kind") != "model":
        raise ValueError("requirement kind must be node_pack or model")
    row = _object(value, required={"kind", "name", "subdir"},
                  optional={"url", "sha256", "size_bytes", "hf_revision", "target_path"}, label="model requirement")
    row = canonical_model_requirement(row)
    row.setdefault("url", None)
    row.setdefault("hf_revision", None)
    for key in ("name", "subdir"):
        row[key] = _relative(row[key], key)
    if row["url"] is not None:
        row["url"] = _source(row["url"], "model url")
    if row["sha256"] is not None:
        row["sha256"] = _hash(row["sha256"], 64, "model sha256")
    if row["hf_revision"] is not None:
        row["hf_revision"] = _hash(row["hf_revision"], 40, "hf_revision")
    size = row["size_bytes"]
    if size is not None and (type(size) is not int or size < 0):
        raise ValueError("size_bytes must be a nonnegative integer or null")
    if "target_path" in row:
        row["target_path"] = _relative(row["target_path"], "target_path")
        parts = row["target_path"].split("/")
        if len(parts) < 3 or parts[0] != "custom_nodes":
            raise ValueError("model target_path must be custom_nodes/<pack>/<file>")
    return row


def _destination(row: Mapping[str, Any], target: Mapping[str, str] | None) -> tuple[str, PurePosixPath]:
    if row["kind"] == "node_pack":
        root, relative = "root", row["destination"]
    elif "target_path" in row:
        root, relative = "root", row["target_path"]
    else:
        root, relative = "models_root", f"{row['subdir']}/{row['name']}"
    # A missing target leaves distinct symbolic roots; never use this process's
    # working directory, environment or filesystem as the selected target.
    return ("absolute", PurePosixPath(target[root]) / relative) if target else (root, PurePosixPath(relative))


def _requirements(value: Any, target: Mapping[str, str] | None) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("requirements must be an array")
    rows = [_requirement(row) for row in value]
    identities: set[tuple[str, ...]] = set()
    model_pins: dict[str, tuple[Any, ...]] = {}
    destinations: list[tuple[str, PurePosixPath, bool]] = []
    for row in rows:
        is_file = row["kind"] == "model"
        identity = ("model", row["subdir"], row["name"]) if is_file else ("node_pack", row["repo"])
        if identity in identities:
            raise ValueError("duplicate or conflicting requirement identity/pin")
        identities.add(identity)
        if is_file and row["url"] is not None:
            pin = (row["sha256"], row["size_bytes"], row["hf_revision"])
            previous = model_pins.setdefault(row["url"], pin)
            if previous != pin:
                raise ValueError("conflicting pins for the same model source")
        namespace, path = _destination(row, target)
        for other_namespace, other_path, other_is_file in destinations:
            if namespace == other_namespace and (
                path == other_path
                or (other_is_file and other_path in path.parents)
                or (is_file and path in other_path.parents)
            ):
                raise ValueError("duplicate or conflicting requirement destination")
        destinations.append((namespace, path, is_file))
    return sorted(rows, key=_json)


def _gaps(value: Any, target: Mapping[str, str] | None) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("gaps must be an array")
    unique = {}
    for item in value:
        if not isinstance(item, Mapping) or "code" not in item:
            raise ValueError("each supplied gap must be a JSON object with a code")
        row = _copy_json(item)
        _text(row["code"], "gap code")
        if row["code"] == "target_absent" and (target is not None or row != {"code": "target_absent"}):
            raise ValueError("target_absent is reserved for an absent target")
        unique[_json(row)] = row
    if target is None:
        unique[_json({"code": "target_absent"})] = {"code": "target_absent"}
    return [unique[key] for key in sorted(unique)]


@dataclass(frozen=True, init=False)
class Plan:
    """Immutable canonical snapshot; exported mappings/arrays are detached copies."""

    _payload_json: str

    def __init__(self, *, workflow: Mapping[str, Any], target: Mapping[str, str] | None,
                 requirements: list[Mapping[str, Any]] | tuple = (),
                 gaps: list[Mapping[str, Any]] | tuple = ()):
        if not isinstance(workflow, Mapping):
            raise ValueError("workflow must be a supplied normalized JSON object")
        # Refuse known credential carriers before a downstream path/URI
        # validator can include supplied text in its own error message.
        supplied = _copy_json({"workflow": workflow, "target": target,
                               "requirements": requirements, "gaps": gaps})
        selected = _target(supplied["target"])
        rows = _requirements(supplied["requirements"], selected)
        missing = _gaps(supplied["gaps"], selected)
        known_sizes = all(row["kind"] == "model" and row["size_bytes"] is not None for row in rows)
        known_sizes = known_sizes and all(row == {"code": "target_absent"} for row in missing)
        body = {"version": PLAN_VERSION, "workflow": supplied["workflow"], "target": selected,
                "requirements": rows, "gaps": missing,
                "bytes": sum(row["size_bytes"] for row in rows) if known_sizes else None,
                "applicability": "not_applicable" if selected is None else "target_bound"}
        digest = hashlib.sha256(_CONTEXT + _json(body).encode("utf-8")).hexdigest()
        object.__setattr__(self, "_payload_json", _json({**body, "digest": digest}))

    def to_dict(self) -> dict[str, Any]:
        return json.loads(self._payload_json)

    def to_json(self) -> str:
        return self._payload_json

    def canonical_bytes(self) -> bytes:
        return self._payload_json.encode("utf-8")

    @property
    def digest(self) -> str:
        return self.to_dict()["digest"]

    @property
    def workflow(self) -> dict[str, Any]:
        return self.to_dict()["workflow"]

    @property
    def target(self) -> dict[str, str] | None:
        return self.to_dict()["target"]

    @property
    def requirements(self) -> list[dict[str, Any]]:
        return self.to_dict()["requirements"]

    @property
    def gaps(self) -> list[dict[str, Any]]:
        return self.to_dict()["gaps"]

    @property
    def bytes(self) -> int | None:
        return self.to_dict()["bytes"]

    @property
    def applicability(self) -> str:
        return self.to_dict()["applicability"]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Plan:
        value = _object(value, required=_PLAN_FIELDS, label="requirements plan")
        if type(value["version"]) is not int or value["version"] != PLAN_VERSION:
            raise ValueError("unsupported requirements plan version")
        result = cls(workflow=value["workflow"], target=value["target"],
                     requirements=value["requirements"], gaps=value["gaps"])
        expected = result.to_dict()
        for key in ("digest", "bytes", "applicability"):
            if _json(_copy_json(value[key])) != _json(expected[key]):
                raise ValueError(f"requirements plan {key} does not match canonical content")
        return result

    @classmethod
    def from_json(cls, value: str) -> Plan:
        def object_pairs(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("duplicate JSON object key in requirements plan")
                result[key] = item
            return result

        def nonfinite(_value):
            raise ValueError("requirements plan JSON contains a nonfinite number")

        if not isinstance(value, str):
            raise ValueError("requirements plan JSON must be a string")
        return cls.from_dict(json.loads(value, object_pairs_hook=object_pairs, parse_constant=nonfinite))


def plan(*, workflow: Mapping[str, Any], target: Mapping[str, str] | None,
         requirements: list[Mapping[str, Any]] | tuple = (),
         gaps: list[Mapping[str, Any]] | tuple = ()) -> Plan:
    """Canonicalize supplied declarations; perform no resolution or authorization."""
    return Plan(workflow=workflow, target=target, requirements=requirements, gaps=gaps)

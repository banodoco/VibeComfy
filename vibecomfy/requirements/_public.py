"""RS1.4 JSON-FILE public view, selected before either planning or retry.

This is admission, not redaction: unsupported public records are refused and
accepted values are never rewritten. Omitted workflow semantics remain bound
by their domain-separated hash and the captured source-member hashes/sizes.
Opaque text is not generally classifiable as secret-free. Agent must still
refuse any redactor change and carry the producer's original digest unchanged.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass
import hashlib
import json
from pathlib import Path, PurePath
import re
from typing import Any, Callable

from ._credentials import UnsafePlanData, reject_inline_credentials


_COUNTS = ("max_tokens", "token_count")
_SEMANTIC_SCHEMA = "vibecomfy.public-workflow-counts.v1"
_SEMANTIC_DOMAIN = b"vibecomfy.public-workflow-binding.v1\0"
# Public admission mirrors the unchanged Agent transport's recognized forms.
# Ordinary workflow labels may be omitted, but their values are still scanned.
_WORKFLOW_LABELS = frozenset((*_COUNTS, "tokenizer", "credential_ref", "credential_scope"))
_SENSITIVE_KEY = re.compile(
    r"(?i)(?:api[_-]?key|(?:^|[_-])(?:access|secret|private)[_-]key$|^key$|token|secret|password|authorization|credential|bearer)"
    r"|(?-i:^[A-Z][A-Z0-9_]*[_-]KEY$)"
)
_SECRET_VALUE = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|hf_[A-Za-z0-9]{12,}|AIza[0-9A-Za-z_-]{12,}"
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?i)(\b(?:(?:[a-z0-9]+[_-])*api[_-]?key|(?:access|secret|private)[_-]key|key|(?-i:[A-Z][A-Z0-9]*)[_-]key|token|secret|password|authorization|credential)\b["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|(?:bearer\s+)?[^\s,;&}]+)"""
)
_BEARER = re.compile(r"""(?i)\bbearer\s+[^\s,;"'&}]+""")
_REFUSALS = {
    "public_plan_unsupported_mode": (
        "public requirements preview supports JSON FILE only; ENTRY, Python and "
        "in-memory workflows remain unqualified Release 17 modes"
    ),
    "public_plan_invalid_count": "public count inputs must be nonnegative JSON-safe integers (0..9007199254740991)",
    "public_plan_credentials": "public requirements plan data must not contain recognized inline credentials",
    "public_plan_nonpublic_data": "requirements plan contains data unsupported by unchanged public transport",
    "public_plan_invalid_data": "public requirements plan could not be produced from the supplied data",
}


class PublicPlanRefused(ValueError):
    """Fixed, value-free public refusal; code is safe for normal/error transport."""

    def __init__(self, code: str):
        self.code = code if code in _REFUSALS else "public_plan_invalid_data"
        super().__init__(_REFUSALS[self.code])


def _scan(value, *, retained=False, ancestors=frozenset()):
    if isinstance(value, (str, PurePath)):
        text = str(value)
        if _SECRET_VALUE.search(text) or _CREDENTIAL_ASSIGNMENT.search(text) or _BEARER.search(text):
            raise UnsafePlanData()
        return
    if isinstance(value, Mapping):
        items = value.items()
    elif is_dataclass(value) and not isinstance(value, type):
        items = ((field.name, getattr(value, field.name)) for field in fields(value)
                 if not field.name.startswith("_"))
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = ((None, item) for item in value)
    else:
        return
    if id(value) in ancestors:
        raise PublicPlanRefused("public_plan_invalid_data")
    parents = ancestors | {id(value)}
    for key, item in items:
        if isinstance(key, str):
            _scan(key)
            if _SENSITIVE_KEY.search(key):
                if retained:
                    raise PublicPlanRefused("public_plan_nonpublic_data")
                if key not in _WORKFLOW_LABELS and item is not None and item != "":
                    raise UnsafePlanData()
        _scan(item, retained=retained, ancestors=parents)


def reject_public_credentials(value):
    reject_inline_credentials(value)
    _scan(value)


def admit_public_source(source, *, workflow):
    # Do not resolve an entry name or read/admit Python to discover its mode.
    if workflow is not None or not isinstance(source, (str, Path)):
        raise PublicPlanRefused("public_plan_unsupported_mode")
    path = Path(source).expanduser()
    if (path.name == "entry.json" or path.suffix.lower() != ".json" or path.is_dir()
            or path.resolve().name == "entry.json"):
        raise PublicPlanRefused("public_plan_unsupported_mode")
    if not path.is_file():
        raise PublicPlanRefused("public_plan_invalid_data")
    return path


def _count_rows(inputs):
    rows = []
    for name in _COUNTS:
        if name in inputs:
            value = inputs[name]
            if type(value) is not int or not 0 <= value <= 2**53 - 1:
                raise PublicPlanRefused("public_plan_invalid_count")
            rows.append({"name": name, "kind": "nonnegative_integer", "value": value})
    return rows


def _check_raw_counts(value):
    if isinstance(value, dict):
        if isinstance(value.get("inputs"), dict):
            # A link/unsupported value must not disappear during normalization.
            _count_rows(value["inputs"])
        for item in value.values():
            _check_raw_counts(item)
    elif isinstance(value, list):
        for item in value:
            _check_raw_counts(item)


def read_public_json(payload):
    def unique_object(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise PublicPlanRefused("public_plan_invalid_data")
            result[name] = value
        return result

    raw = json.loads(payload, object_pairs_hook=unique_object)
    reject_public_credentials(raw)
    # Also refuse non-finite data which normalization could otherwise omit.
    json.dumps(raw, allow_nan=False)
    if not isinstance(raw, dict):
        raise PublicPlanRefused("public_plan_invalid_data")
    if isinstance(raw.get("bundle"), str) and {"id", "kind", "modes"} <= raw.keys():
        raise PublicPlanRefused("public_plan_unsupported_mode")
    _check_raw_counts(raw)
    return raw


def public_semantic(semantic):
    from vibecomfy.ingest.normalize import door_nodes

    from ._plan import _json

    reject_public_credentials(semantic)
    nodes = [{"index": index, "public_inputs": _count_rows(node.get("inputs", {}))}
             for index, node in enumerate(door_nodes(semantic))]
    return {"schema": _SEMANTIC_SCHEMA,
            "source_semantic_sha256": hashlib.sha256(_SEMANTIC_DOMAIN + _json(semantic).encode("ascii")).hexdigest(),
            "node_count": len(nodes), "nodes": nodes}


def public_plan(
    source,
    *,
    target,
    add: Sequence[str] = (),
    add_models: Sequence[str | Mapping[str, Any]] = (),
    added_node_refs: Sequence[Mapping[str, Any]] = (),
    approvals: Sequence[Mapping[str, Any]] = (),
    workflow=None,
    source_inspector: Callable[[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce the agreed typed JSON-FILE view with its original exact digest.

    Select this same callable and source/options on initial and consent-retry
    calls (only the supplied approval records change). Target/source/recipe,
    P56 records/codes, gaps and actions use the existing producer unchanged.
    No credentials are redacted, no authority is created, and nothing is
    installed or persisted. Unsupported modes are explicit Release 17 limits.
    """
    from ._plan import _json, _produce_plan

    code = "public_plan_invalid_data"
    try:
        result = _produce_plan(source, target=target, add=add, add_models=add_models,
                               added_node_refs=added_node_refs, approvals=approvals,
                               workflow=workflow, source_inspector=source_inspector,
                               public_view=True)
        reject_public_credentials(result)
        _scan(result, retained=True)
        if json.loads(_json(result)) != result:
            raise PublicPlanRefused("public_plan_nonpublic_data")
        return result  # Already digested over this exact view; never rehash transport.
    except UnsafePlanData:
        code = "public_plan_credentials"
    except PublicPlanRefused as exc:
        code = exc.code
    except Exception:
        pass
    # Leave handlers before raising: parser/OS/reader context cannot escape.
    raise PublicPlanRefused(code) from None

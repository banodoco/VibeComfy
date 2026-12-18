"""Plan 133: placement classes have one authority that includes modal custody."""
from __future__ import annotations

from typing import get_args

import pytest

from vibecomfy.cli import build_parser
from vibecomfy.node_approvals import (
    PLACEMENT_CLASSES,
    PlacementClass,
    approval_record,
    consent_token,
    placement_class,
    validate_approval_record,
)
from vibecomfy.requirements import _observe as observe

NODE = {"repo": "https://example.test/Recipe.Pack.git", "commit": "a" * 40,
        "requirements_txt": "requirements.txt", "pip_no_deps": ["torch"]}
REFUSAL = "approval needs a resolved placement class: attached, local, modal, runpod"


def test_placement_classes_are_derived_from_the_annotation():
    assert PLACEMENT_CLASSES == frozenset(get_args(PlacementClass))
    assert "modal" in PLACEMENT_CLASSES


def test_placement_class_returns_every_resolved_name():
    for name in sorted(PLACEMENT_CLASSES):
        assert placement_class(name) == name


def test_modal_approval_is_distinct_from_every_other_class():
    records = {name: approval_record(NODE, placement_class=name) for name in sorted(PLACEMENT_CLASSES)}
    assert len({record["approval_sha256"] for record in records.values()}) == len(PLACEMENT_CLASSES)
    assert len({consent_token(record) for record in records.values()}) == len(PLACEMENT_CLASSES)
    modal = records["modal"]
    assert validate_approval_record(modal) == modal
    assert consent_token(modal) == modal["approval_sha256"][:12]


def test_modal_record_never_validates_as_another_class():
    modal = approval_record(NODE, placement_class="modal")
    with pytest.raises(ValueError, match="does not match its identity, recipe and placement"):
        validate_approval_record({**modal, "placement_class": "runpod"})


@pytest.mark.parametrize("value", [None, "", "auto", "managed", "MODAL", "k8s", 7])
def test_unresolved_placement_classes_fail_closed(value):
    with pytest.raises(ValueError) as resolved:
        placement_class(value)
    assert str(resolved.value) == REFUSAL
    with pytest.raises(ValueError) as described:
        approval_record(NODE, placement_class=value)
    assert str(described.value) == REFUSAL
    stored = {**approval_record(NODE, placement_class="local"), "placement_class": value}
    with pytest.raises(ValueError) as validated:
        validate_approval_record(stored)
    assert str(validated.value) == REFUSAL


def test_nodes_restore_parses_every_placement_class():
    parser = build_parser()
    for name in sorted(PLACEMENT_CLASSES):
        args = parser.parse_args(["nodes", "restore", "--placement-class", name])
        assert args.placement_class == name


def test_nodes_restore_rejects_an_unknown_placement_class():
    with pytest.raises(SystemExit) as refused:
        build_parser().parse_args(["nodes", "restore", "--placement-class", "k8s"])
    assert refused.value.code == 2


def test_target_accepts_modal_and_refuses_unknown_placement_classes():
    assert observe.normalize_target({"placement_class": "modal"}) == {"placement_class": "modal"}
    for value in ("k8s", "managed", "MODAL", None, ""):
        with pytest.raises(ValueError, match="explicit resolved placement_class"):
            observe.normalize_target({"placement_class": value})

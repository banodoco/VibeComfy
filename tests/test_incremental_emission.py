"""A job's several emits derive the shared constructor roster once (Plan 54 SP-28).

The approval emit, the live emit and the child's emit publish different bundles
(the public-input registration and the values differ), but they share one
constructor roster.  The published pair reuses the roster the destination's
companion already carries while it still describes the emitted workflow, so a
job derives that shared part once and re-derives only what differs.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from vibecomfy import workflow_bundle as bundle
from vibecomfy.cli_loader import load_workflow_any

READY_ID = "image/qwen_image_2_1_turbo"


def _pair(path: Path) -> tuple[bytes, bytes]:
    return path.read_bytes(), path.with_suffix(".vibe.json").read_bytes()


def _workflow(kind: str):
    workflow = load_workflow_any(READY_ID)
    if kind == "live":
        workflow.set_input("prompt", "a different prompt")
    if kind == "child":
        workflow.set_input("seed", 4242)
    return workflow


def _emit(workflow, destination: Path) -> tuple[bytes, bytes]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    bundle.emit_bundle(workflow, destination, {"operation": "authored"})
    return _pair(destination)


def test_a_jobs_three_emits_derive_the_shared_roster_once(tmp_path):
    job = tmp_path / "job" / "workflow.py"
    bundle.reset_emission_cache()
    # The three emits run against one destination, as a job's do: the first
    # writes the pair, the later two publish beside it.
    emitted = [_emit(_workflow(kind), job) for kind in ("approval", "live", "child")]
    assert bundle.emission_shared_builds() == 1
    # The bundles are different by design, so the counter is not counting one
    # bundle returned three times.
    assert len({hashlib.sha256(python).digest() for python, _ in emitted}) == 3
    assert len({hashlib.sha256(companion).digest() for _, companion in emitted}) == 3


def test_reuse_publishes_exactly_what_a_derivation_publishes(tmp_path):
    for index, kind in enumerate(("approval", "live", "child")):
        job = tmp_path / f"job{index}" / "workflow.py"
        bundle.reset_emission_cache()
        first = _emit(_workflow(kind), job)
        reused = _emit(_workflow(kind), job)
        derived = _emit(_workflow(kind), tmp_path / f"fresh{index}" / "workflow.py")
        assert reused == first == derived


def test_a_changed_graph_re_derives_the_roster(tmp_path):
    job = tmp_path / "changed" / "workflow.py"
    _emit(load_workflow_any(READY_ID), job)
    grown = load_workflow_any(READY_ID)
    grown.add_node("ImageResizeKJ", uid="sp28_extra_node")
    bundle.reset_emission_cache()
    reused = _emit(grown, job)
    # The companion beside the job's destination describes the smaller graph,
    # so the roster is derived again rather than reused.
    assert bundle.emission_shared_builds() == 1
    assert reused == _emit(grown, tmp_path / "changed-fresh" / "workflow.py")

"""Plan 146 ``DP-3`` — the advisory ``CORE_COMFY_CLASSES`` must not mask a live schema.

``CORE_COMFY_CLASSES`` is a generated, advisory inventory of the pinned ComfyUI
revision.  Plan 133 ``M9``'s sealed target ``/object_info`` remains the runtime
authority, so once a schema provider answers, a class it does not advertise (and
no genuine local pack witnesses) is genuinely absent and must be refused.  The
generated set only stands in when no provider can answer at all.

Regression: ``EmptyLatentImage`` was added to the generated advisory set, which
silently emptied ``missing_classes`` for a sealed target whose ``/object_info``
omitted the class, so the doctor reported ``workflow_validation_failed`` instead
of ``schema_reconciliation_failed``.
"""

from __future__ import annotations

import pytest

from vibecomfy.node_packs import CORE_COMFY_CLASSES
from vibecomfy.workflow import VibeWorkflow, WorkflowSource


def _workflow(workflow_id: str) -> VibeWorkflow:
    return VibeWorkflow(workflow_id, WorkflowSource(workflow_id))


def test_authoritative_provider_not_masked_by_advisory_core_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A core-looking class the sealed target omits is genuinely missing."""
    import vibecomfy.node_packs as node_packs
    from vibecomfy.schema.provider import TargetSchemaProvider
    from vibecomfy.workflow_bundle import WorkflowReconciliationError, _approval_preconditions

    missing_class = "EmptyLatentImage"
    assert missing_class in CORE_COMFY_CLASSES
    workflow = _workflow("sealed-target-missing-core-class")
    workflow.add_node(missing_class, uid="latent", width=16, height=16, batch_size=1)
    monkeypatch.setattr(node_packs, "read_lockfile", lambda _path: [])
    monkeypatch.setattr(node_packs, "get_known_node_packs", lambda _path: ())

    # The sealed target answered for its own classes but omits ``missing_class``.
    provider = TargetSchemaProvider.from_object_info(
        {"SaveLatent": {"input": {"required": {}}, "output": ["LATENT"]}},
        server_url="http://127.0.0.1:8188",
    )
    assert provider.get_schema(missing_class) is None
    assert provider.get_schema("SaveLatent") is not None

    with pytest.raises(WorkflowReconciliationError) as error:
        _approval_preconditions(workflow, provider)
    assert error.value.missing_classes == (missing_class,)


def test_advisory_core_classes_stand_in_without_an_answering_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generated core set still resolves classes when no provider answers."""
    import vibecomfy.node_packs as node_packs
    from vibecomfy.workflow_bundle import _approval_preconditions

    missing_class = "EmptyLatentImage"
    assert missing_class in CORE_COMFY_CLASSES
    workflow = _workflow("advisory-core-fallback")
    workflow.add_node(missing_class, uid="latent", width=16, height=16, batch_size=1)
    monkeypatch.setattr(node_packs, "read_lockfile", lambda _path: [])
    monkeypatch.setattr(node_packs, "get_known_node_packs", lambda _path: ())

    provider = type("AdvisoryProvider", (), {})()
    assert _approval_preconditions(workflow, provider) == []

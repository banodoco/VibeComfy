"""LS-20 (astrid-dev#855) reproduction harness: compile each VibeComfy default
against a ``TargetSchemaProvider`` built from the recorded ``object_info``
captures, and print ``OK`` / ``REFUSED`` / ``ERROR`` per default.

The acceptance for LS-20 is LS-4's per-default cell,
``tests/test_prepared_default_target_compile.py::test_default_full_bundle_compile``
(VibeComfy#175 / p55/ls-4). This harness is the same selected-target compile
without the prepared API, so it also runs on a base that has no LS-4 code, which
is how the pre-fix and post-fix behaviour of the five LS-20 defaults is compared.

It refuses to report a hollow pass: a node class with no recorded ``object_info``
row is never validated, so the run fails if any default has one. Exits non-zero
on a refusal, an error, or missing schema coverage.

Usage (from the repo root, with the repo venv):

    .venv/bin/python tools/ls20_repro_default_target_compile.py

`release/19/plan-55` @ 979e1b93: 8 OK, 5 REFUSED (the five LS-20 defaults).
`release/19/plan-55` @ 2d4d0dd0 (the five stale-default fixes, LS-4 forward-ported):
13 OK, 0 refused, 0 unrecorded classes. See
``docs/handover/ls20-five-defaults-record.md``.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vibecomfy.model_assets import _subdir_for_model_reference  # noqa: E402
from vibecomfy.schema.provider import TargetSchemaProvider  # noqa: E402
from vibecomfy.security.provenance import Provenance  # noqa: E402
from vibecomfy.workflow_bundle import WorkflowBundleError, load_bundle  # noqa: E402

INVENTORY_PATH = ROOT / "tests/fixtures/prepared_default_target_inventory.json"
TARGET_URL = "http://ls4-fixture-target.invalid:8188"
SCHEMA_CAPTURES = (
    "comfy_core@cpu-runtime.json",
    "ComfyUI-QwenTTS@cpu-runtime.json",
    "ComfyUI-KJNodes@cpu-runtime.json",
    "ComfyUI-VideoHelperSuite@cpu-runtime.json",
    "rgthree-comfy@cpu-runtime.json",
    "ComfyUI-HunyuanVideo_Foley@source-b94f7ac.json",
    "ComfyUI-LTXVideo@runpod-snapshot.json",
)


def _rows() -> dict:
    rows: dict = {}
    for filename in SCHEMA_CAPTURES:
        capture = json.loads((ROOT / "vibecomfy/porting/cache/object_info" / filename).read_text())
        for name, row in capture.items():
            if isinstance(row, dict):
                rows.setdefault(name, row)
    return rows


def selected_target(bundle, rows, inventory):
    object_info = {}
    for node in bundle.workflow.nodes.values():
        if node.class_type not in rows:
            continue
        row = copy.deepcopy(rows[node.class_type])
        for fields in row.get("inputs", {}).values():
            if not isinstance(fields, dict):
                continue
            for name, declaration in fields.items():
                folder = _subdir_for_model_reference(node.class_type, name)
                override = inventory["picker_overrides"].get(f"{node.class_type}.{name}")
                if override is not None:
                    declaration[0] = list(override)
                elif folder in inventory["picker_choices"] and isinstance(declaration, list):
                    declaration[0] = list(inventory["picker_choices"][folder])
                elif (node.class_type, name) == ("LoadImage", "image"):
                    declaration[0] = [inventory["input_files"]["image"]]
        object_info[node.class_type] = row
    provider = TargetSchemaProvider.from_object_info(
        object_info, server_url=TARGET_URL, model_availability="target",
        auxiliary_model_custody="target", target_model_assets=inventory["target_model_assets"],
    )
    for node in bundle.workflow.nodes.values():
        schema = provider.get_schema(node.class_type)
        if schema is not None:
            node.metadata["schema"] = schema
    return provider


def unrecorded_classes(bundle, rows) -> list[str]:
    """Node classes the recorded captures say nothing about.

    Such a node is never schema-validated, so a compile that succeeds while one
    exists is not evidence that the default matches its recorded target.
    """
    return sorted({node.class_type for node in bundle.workflow.nodes.values()
                   if node.class_type not in rows})


def main() -> int:
    inventory = json.loads(INVENTORY_PATH.read_text())
    rows = _rows()
    failed = 0
    uncovered = 0
    for template_id in inventory["defaults"]:
        bundle = load_bundle(template_id, trust=Provenance.USER_CONFIRMED)
        provider = selected_target(bundle, rows, inventory)
        missing = unrecorded_classes(bundle, rows)
        if missing:
            uncovered += 1
            print(f"NO-SCHEMA {template_id}: no recorded object_info for {missing}")
            continue
        values = {}
        for name, spec in bundle.workflow.inputs.items():
            value = spec.value if spec.value is not None else spec.default
            if spec.media_semantics in inventory["input_files"]:
                value = inventory["input_files"][spec.media_semantics]
            if value is not None:
                values[name] = value
        with tempfile.TemporaryDirectory() as td:
            try:
                bundle.compile(run_inputs=values, schema_provider=provider, models_root=Path(td))
                print(f"OK      {template_id}")
            except WorkflowBundleError as exc:
                failed += 1
                print(f"REFUSED {template_id}: {type(exc).__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"ERROR   {template_id}: {type(exc).__name__}: {exc}")
                traceback.print_exc()
    total = len(inventory["defaults"])
    print(f"\n{total - failed - uncovered} OK, {failed} refused, {uncovered} unrecorded-classes")
    return 1 if failed or uncovered else 0


if __name__ == "__main__":
    raise SystemExit(main())

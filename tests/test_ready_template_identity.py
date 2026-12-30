"""A ready template's identity must not depend on where its file is loaded from.

banodoco/astrid-dev#6717: astrid stages a snapshot of a ready template under a scratch
directory using only the file's basename (``astrid/sdk/generation.py``
``_snapshot_generation_workflow``), so the path-derived ``image/`` prefix is lost. A template
that declares ``provenance['ready_id']`` keeps one identity wherever it is loaded from
(``_declared_template_id``); ``z_image_turbo`` declared none, so the real-path load gave
``image/z_image_turbo`` while the flattened staged copy gave ``z_image_turbo`` and
``workflow_bundle`` refused the pair ("staged Python identity differs from intended bundle").
"""
from __future__ import annotations

import shutil
from pathlib import Path

from vibecomfy.cli_loader import load_workflow_any

REPO_ROOT = Path(__file__).resolve().parents[1]
Z_IMAGE_TURBO = REPO_ROOT / "ready_templates" / "image" / "z_image_turbo.py"


def test_z_image_turbo_keeps_its_category_identity_when_staged_flat(tmp_path: Path) -> None:
    assert load_workflow_any(str(Z_IMAGE_TURBO)).id == "image/z_image_turbo"

    flattened = tmp_path / "z_image_turbo.py"
    shutil.copyfile(Z_IMAGE_TURBO, flattened)
    assert load_workflow_any(str(flattened)).id == "image/z_image_turbo"

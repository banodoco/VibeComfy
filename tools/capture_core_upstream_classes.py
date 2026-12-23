#!/usr/bin/env python3
"""Reproducible capture of the class-level upstream ComfyUI core-node manifest.

``DP-3`` (plan 146) commits a class-level manifest of the *upstream* ComfyUI
node ids at a pinned commit so the generated ``CORE_COMFY_CLASSES`` set can be
proven to resolve at class granularity, closing both module-level and
snapshot-level laundering (a custom node or partner-API node copied into a core
module, or a core class smuggled into the object_info snapshot).

This script is the manifest's single reproducible home. Given an **unpatched**
``Comfy-Org/ComfyUI`` checkout, it walks every core node module and records each
registered node id with the source file it is registered in and that file's git
blob SHA-1::

    {"comfyui_commit": "<40-hex>",
     "recorded_snapshot_sha256": "<sha256 of comfy_core@cpu-runtime.json>",
     "capture_method": "ast-node-id-extraction",
     "classes": {"<class_name>": {"python_module": "...",
                                  "source_path": "...",
                                  "blob_sha": "<git blob sha1>"}}}

Reproduce exactly (CPU only, no ComfyUI import, no network at run time)::

    python tools/capture_core_upstream_classes.py \
        --comfyui-root /path/to/ComfyUI@6bfaacc6 \
        --commit 6bfaacc67c2103481e5f0c84d75257cd0581d86a \
        --snapshot vibecomfy/porting/cache/object_info/comfy_core@cpu-runtime.json \
        --out vibecomfy/porting/cache/object_info/comfy_core_upstream_classes.json

The extractor is deliberately static — the checkout is parsed with :mod:`ast`,
never imported — and recognises every registration style 6bfaacc6 ships:

* ``comfy_api.latest`` schema style with a ``node_id="X"`` keyword argument.
* ``define_schema`` bodies that assign ``schema.node_id = "X"``.
* legacy ``ComfyNodeABC`` classes carrying a ``NodeId = "X"`` class attribute.
* legacy ``node_id = "X"`` class attributes.
* literal ``NODE_CLASS_MAPPINGS = {"X": ...}`` dict keys.

It does **not** guess: a node id is recorded only when the source text
registers it by one of the above. The generator then fails closed if the
snapshot admits a class this manifest does not carry.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

NODE_ID_ATTRS = frozenset({"NodeId", "node_id"})
CORE_SOURCE_FILE = "nodes.py"
CORE_SOURCE_PACKAGE = "comfy_extras"
CAPTURE_METHOD = "ast-node-id-extraction"


def _as_str(node: ast.AST) -> str | None:
    """Return the string value of a ``Constant`` node, else ``None``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def extract_node_ids(source: str) -> set[str]:
    """Return every node id ``source`` registers, statically.

    Parses with :mod:`ast` and never imports upstream code. A ``SyntaxError``
    (e.g. a version-specific construct) yields the empty set for that module
    only; the caller fails closed because the manifest then misses the class.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()

    ids: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "node_id":
                    value = _as_str(keyword.value)
                    if value:
                        ids.add(value)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                name = (
                    target.id
                    if isinstance(target, ast.Name)
                    else target.attr if isinstance(target, ast.Attribute) else None
                )
                if name in NODE_ID_ATTRS:
                    value = _as_str(node.value)
                    if value:
                        ids.add(value)

    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if (
                isinstance(target, ast.Name)
                and target.id == "NODE_CLASS_MAPPINGS"
                and isinstance(node.value, ast.Dict)
            ):
                for key in node.value.keys:
                    value = _as_str(key)
                    if value:
                        ids.add(value)

    return ids


def _python_module(rel_path: str) -> str:
    """``comfy_extras/nodes_foo.py`` -> ``comfy_extras.nodes_foo``."""
    return rel_path[: -len(".py")].replace("/", ".")


def _git_blob_sha(path: Path) -> str:
    """Git blob SHA-1 of ``path`` — identical to GitHub's blob ``sha``."""
    data = path.read_bytes()
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def _core_source_files(comfyui_root: Path) -> list[Path]:
    files = [comfyui_root / CORE_SOURCE_FILE]
    package_root = comfyui_root / CORE_SOURCE_PACKAGE
    if package_root.is_dir():
        files.extend(sorted(package_root.rglob("*.py")))
    return [path for path in files if path.is_file()]


def build_manifest(comfyui_root: Path, commit: str, snapshot_sha256: str) -> dict[str, Any]:
    """Walk ``comfyui_root`` and return the deterministic manifest mapping."""
    classes: dict[str, dict[str, str]] = {}
    for path in _core_source_files(comfyui_root):
        rel = path.relative_to(comfyui_root).as_posix()
        module = _python_module(rel)
        blob_sha = _git_blob_sha(path)
        source = path.read_text(encoding="utf-8-sig", errors="replace")
        for node_id in extract_node_ids(source):
            # First registration wins; upstream never registers one id twice, so
            # this only guards against a stray duplicate in a test module.
            classes.setdefault(
                node_id,
                {"python_module": module, "source_path": rel, "blob_sha": blob_sha},
            )
    return {
        "comfyui_commit": commit,
        "recorded_snapshot_sha256": snapshot_sha256,
        "capture_method": CAPTURE_METHOD,
        "capture_script": "tools/capture_core_upstream_classes.py",
        "classes": {name: classes[name] for name in sorted(classes)},
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _resolve_commit(comfyui_root: Path, commit: str | None) -> str:
    if commit:
        return commit
    try:
        out = subprocess.run(
            ["git", "-C", str(comfyui_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:  # pragma: no cover - CLI guard
        raise SystemExit(f"could not resolve ComfyUI commit: pass --commit ({exc})") from exc
    return out.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--comfyui-root", required=True, type=Path, help="unpatched ComfyUI checkout")
    parser.add_argument("--commit", default=None, help="pinned ComfyUI commit (defaults to HEAD)")
    parser.add_argument("--snapshot", required=True, type=Path, help="comfy_core@cpu-runtime.json")
    parser.add_argument("--out", required=True, type=Path, help="manifest JSON destination")
    parser.add_argument("--check", action="store_true", help="exit non-zero if --out is not byte-identical")
    args = parser.parse_args(argv)

    manifest = build_manifest(
        args.comfyui_root, _resolve_commit(args.comfyui_root, args.commit), _sha256(args.snapshot)
    )
    rendered = json.dumps(manifest, indent=2, sort_keys=True) + "\n"

    if args.check:
        if not args.out.is_file() or args.out.read_text(encoding="utf-8") != rendered:
            print(f"manifest drift: {args.out} is not reproducible", file=sys.stderr)
            return 1
        print(f"manifest reproducible: {args.out} ({len(manifest['classes'])} classes)")
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")
    print(f"wrote {args.out} ({len(manifest['classes'])} classes)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

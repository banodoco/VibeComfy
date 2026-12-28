# LS-20 — five VibeComfy defaults did not compile against their recorded target schemas

Card: `plans/55-local-speed/tasks.md` row `LS-20`; issue
[astrid-dev#855](https://github.com/banodoco/astrid-dev/issues/855).
Branch: `task/55/LS-20`. Base: VibeComfy `release/19/plan-55` @
`2d4d0dd06df01675b69742fc6b64f005eb3ce9b5`.
Status: **complete — all five causes are `stale-default`; the fixes are on the base and
verified green on it.**

## 1. Verdict

Every one of the five is a **stale default**, not a stale fixture. The recorded
`object_info` captures and the lock-pinned upstream node sources already declare the
schemas; the generated ready templates (and, for the runexx default, its `.vibe.json`
companion) authored inputs the pinned source does not have, or omitted required ones.

The five fixes landed on `release/19/plan-55` before this branch was cut, by

| Commit | Content |
| --- | --- |
| `43c2a9c97ef4` | forward-port of LS-4 product files + stale-default fixes for `qwen_image_edit`, `qwen_image_2512`, `ltx2_3_i2v`, `ltx2_3_t2v` |
| `4ab833c0` | the sixth defect the runexx fix exposed: `LTXVImgToVideoInplaceKJ` nodes `210`/`2105` authored bare widget aliases instead of the pinned `num_images.*` ports, plus the matching `.vibe.json` port index |
| `62643a54` | LS-4's cell drops its pre-fix `REFUSED_DEFAULTS` allowance: all 13 defaults must compile, and prepared and full projections must be byte-identical |

No fixture, capture or assertion was loosened: `62643a54` only *removes* the branch that
tolerated a refusal, and `43c2a9c9` touched no `vibecomfy/porting/cache/object_info/*`
file and no `tests/fixtures/prepared_default_target_inventory.json` content (this branch's
copy of that fixture is byte-identical to the base's, `git diff` empty).

## 2. Cause and primary evidence per default

| Default | Cause | Evidence |
| --- | --- | --- |
| `edit/qwen_image_edit` | stale-default | Pinned source `ready_templates/sources/official/edit/qwen_image_edit.json`, subgraph `74a8e1e2`: `UNETLoader(37)` widgets `['qwen_image_edit_fp8_e4m3fn.safetensors','default']`, `LoraLoaderModelOnly(89)` `[lora,1]`, `CFGNorm(75)` `[1]`, `KSampler(3)` `[344147753686358,'randomize',4,1,'euler','simple',1]`. The template had dropped `weight_dtype`/`strength_model`, mapped `CFGNorm.strength` to `widget_0`, and omitted `scheduler`/`denoise`; the fix proposes exactly the source values. |
| `image/qwen_image_2512` | stale-default | Pinned source is API form: `238:226` `weight_dtype:"default"`, `238:232` `batch_size:1`, `238:221` `strength_model:1`, `238:230` `scheduler:"simple"` `denoise:1`; the three `ComfySwitchNode`s read `PrimitiveBoolean(238:229)=false`, `PrimitiveInt(238:224)=50`, `PrimitiveInt(238:225)=4`, `PrimitiveFloat(238:223)=4`, `PrimitiveFloat(238:218)=1`, which the fix inlines as `switch=False, on_false=50, on_true=4` / `on_false=4, on_true=1` — value-identical to the source primitives. |
| `video/ltx2_3_i2v` | stale-default | Lock pin `custom_nodes.lock` `ComfyUI-LTXVideo` = `229437c6b65796d6a7a63ae34be2bd5ba31fa543`. At that commit `utiltily_nodes.py` has `class FloatToInt: INPUT_TYPES() -> {"required": {"a": ("FLOAT", {"default": 0.0})}}` — no `rounding`. The recorded capture `ComfyUI-LTXVideo@runpod-snapshot.json` `LTXFloatToInt` also declares only `a` (`input_order_all == ["a"]`). The template authored `rounding=0`; the fix removes it and drops `'rounding'` from the node's native port roster. |
| `video/ltx2_3_t2v` | stale-default | Same node class and same pin as `ltx2_3_i2v` (`LTXFloatToInt` `_id='4985'`). |
| `video/ltx2_3_runexx_first_last_frame` | stale-default | Pinned source `ready_templates/sources/custom_nodes/ltxvideo/runexx/LTX-2.3_FLF2V_First_Last_Frame.json`: `LTXVImgToVideoInplaceKJ(210)` widgets `["2",0.7,0.7,0,-1]` with `num_images.image_1`/`image_2` edges — the fix authors `num_images.strength_1/strength_2/index_1/index_2 = 0.7/0.7/0/-1`; `LTXVImgToVideoInplaceKJ(2105)` widgets `["1",1,0]` with its `num_images.strength_1` fed by `GetNode('firstframe_strength')`, exposed by the template as the public input `firstframe_strength` (`default=0.5`) — the fix authors `num_images.strength_1=0.5`, `num_images.index_1=0`. The pinned `ComfyUI-KJNodes` schema declares those slots only as `num_images.<field>_<n>`. |

## 3. Focused proof on the base

Run from the repo root with the test venv (`Python 3.13`):

```
pytest -q tests/test_prepared_default_target_compile.py
-> 26 passed   (13 test_default_full_bundle_compile + 13
                test_default_matches_real_bundle_compile_with_selected_target)
```

The 13 cells are the defaults in `tests/fixtures/prepared_default_target_inventory.json`.
`test_default_matches_real_bundle_compile_with_selected_target` asserts
`canonical_bytes(record.api_projection) == canonical_bytes(full_job.api_projection)` and
`record.api_digest == full_job.api_digest`, i.e. exact equality, not a weakened check.

Adjacent focused cells, all green on the same base:

| Command | Result |
| --- | --- |
| `pytest -q tests/test_vc7_ltx_i2v_digest.py tests/test_v26_canonical_parity.py tests/test_snapshot_api_workflows.py` | 25 passed |
| `PYTHONHASHSEED=0 pytest -q tests/characterization/test_compile_api_snapshots.py` | 11 passed (covers the `ltx2_3_i2v`, `ltx2_3_t2v`, `qwen_image_edit` sidecars) |
| `python -m tools.check_canonical_parity` | `canonical parity passed: 51 templates`, rc 0 |

All five are recorded in `tests/fixtures/canonical_parity_baseline.json` (`template_count`
51), so the parity run re-compiles each of them and compares the result to its recorded
canonical form. The five defaults' own sidecars are
`tests/snapshots/{ltx2_3_i2v,ltx2_3_t2v,qwen_image_edit}.{api,class_types,widget_values}.json`.

### The pass is not vacuous

`tools/ls20_repro_default_target_compile.py` now fails if any node class of any default has
no recorded `object_info` row, because a missing row silently removes that node from schema
validation. Measured on this base: **13 defaults, 0 unrecorded classes** — every node of
every default was validated against the recorded target schema.

Nodes whose lock identity the offline cache cannot resolve are resolved against the
*selected target* with an explicit `live_target_schema_override` warning
(`vibecomfy/workflow_bundle.py`); that is the intent of the LS-4 cell ("Both paths use this
same selected target"), and it still validates against the recorded capture, not a default.

## 4. Pre-existing red left untouched

`tests/test_patches.py::test_ltx_lowvram_generated_ready_template_applies_before_metadata_policy`
fails with `KeyError: '4981'`. It fails identically on `release/19/main` @ `5a6885d4`, so it
predates LS-20 and is not absorbed here.

`tests/test_prepared_default_workflows.py::test_thousand_fills_are_private_and_under_five_milliseconds`
is a wall-clock assertion (`max_ms < 5` over 1000 fills, median ~1 ms) and flakes under load,
on templates LS-20 never touched. Base-diffed at LS-4's own head, which is where the cell
comes from: `d8e61a50`, same node id, whole 13-template parametrization → **8 failed, 5
passed**. Nothing was skipped, xfailed or loosened for it.

## 5. Not redone

`LS-20.1` (digest pin `7b938187`→`48a43002`, snapshot sidecars via
`tools.regenerate_snapshots --write`, `a32204f2`) and `LS-20.2` (the 34 reviewed
canonical-parity discrepancies, `5456fdb2`/`57bdcb52`/`2dae727f`/`087d62b2`) were already
landed and were not rerun. No repo-wide `tools.check_canonical_parity --update` was run.

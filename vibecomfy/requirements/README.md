# Canonical workflow requirements plan

`vibecomfy.requirements.plan` is the P90 desired-state producer used by Agent
preview and apply orchestration. It returns ordinary JSON data and does not
install anything, publish an entry, save approval records or create grants.

```python
from vibecomfy.requirements import plan, plan_digest

preview = plan(
    workflow_file_or_entry,
    target={
        "root": selected_engine_root,
        "python": selected_python,
        "comfyui_root": selected_comfyui_root,
        "models_root": selected_models_root,
        "custom_nodes_root": selected_custom_nodes_root,
        "placement_class": "local",  # local, attached, runpod or modal
        "location": "local",
        "owner": "astrid",
        "capacity_bytes": None,
    },
    add=["https://github.com/owner/pack.git@ref"],
    add_models=["checkpoints/model.safetensors=https://host/model#<64-hex-sha256>"],
    added_node_refs=[],
    approvals=[],
)
assert preview["digest"] == plan_digest(preview)
```

## Input ownership

The Agent selects the target through its existing authority. `root` can be an
engine root and is not assumed to be the ComfyUI checkout. Pass actual resolved
subdirectories from the selected recipe/receipt. Unknown paths stay absent or
null. The planner never substitutes its own model directory, interpreter or
`COMFYUI_PATH`. The final Python symlink is retained, so a venv remains distinct
from the system interpreter; executable bytes are observed separately.

FILE accepts JSON or an already built `VibeWorkflow`. A JSON FILE is parsed from
its captured bytes and refuses an additional `workflow=` IR; it cannot bind one
file's hash to another workflow's requirements or skip the raw-JSON credential
check. ENTRY accepts an entry directory, `entry.json`, or an existing entry ID.
Its manifest is read once: validation, the resolved descriptor, bundle selection
and the manifest hash all use that same capture. A later manifest publication
cannot switch the bundle within that plan. **The planner never executes
Python workflow code.** For Python files and Python-backed entries, a consumer
that has already admitted and built that exact bundle through the existing
workflow authority passes `workflow=that_workflow`. The plan binds both its
semantic projection and the actual source/companion/entry bytes. Without that
admitted object it returns `workflow_code_not_admitted`, an unapproved gap,
with no requirements/actions. It does not grant confirmation or use entry
publication as a loader. The consumer must not load arbitrary Python as a
side effect of an otherwise read-only preview.

`added_node_refs` accepts the existing resolved `--add` shape (`slug`, `source`,
`url`, full `commit`, optional `requirements_txt` and ordered `pip_no_deps`).
The existing resolver freezes branch/tag declarations to a full commit. A
source's exact Git tree supplies class/dependency evidence; a repository name
alone is not evidence of implemented classes. No catalog entry is created.

Every workflow-required non-core class participates in resolution, including
classes known to the authoring schema provider or `node_index.json`. Schema
knowledge cannot establish installation in the selected target. Catalog/source
evidence resolves the required pack; target observation determines its state.
Without source resolution, `node_class_unresolved` remains an explicit gap.

`add_models` also accepts canonical model records with `name`, `subdir`, `url`,
`sha256` and `size_bytes`. `target_path` retains its existing, distinct meaning:
a file under `custom_nodes/<pack>/...` relative to the selected ComfyUI root.
It is not an alias for a path under the models root. Invalid or conflicting
destinations are explicit blocked gaps.

## Public data and credential refusal

The producer accepts public, non-secret planning data. It refuses recognized
inline credentials before normalization or source resolution, including on the
unadmitted-Python early return. The guard checks supplied options, selected
target data, workflow IR, raw workflow/entry JSON before import, source-tree
evidence, and the complete result before its digest is made. The final check
also covers derived observations, such as a checkout's Git origin, and gaps.
`plan_digest` applies the same check to a supplied plan; a matching hash does
not exempt unsafe data.

Recognized carriers include URL userinfo, conventional credential query or
fragment names (case and percent-encoded variants, signed URL fields and nested
source URLs), named credential fields and authorization headers. Structured
`url`, `repo` and `endpoint` values and CLI `add`/`add_models` declarations are
inspected as complete URLs, including on early returns and in `plan_digest`.
An apostrophe in a supported HTTP path cannot end the credential inspection;
benign apostrophe URLs retain their exact identity. Prose captures are inspected
in full for userinfo, query and fragment credentials without interpreting a
closing quote or punctuation as part of a numeric port. Complete declared URLs
still receive port validation without trimming or rewriting. Ordinary quoted
endpoint text, including in a JSON workflow prompt, stays byte-for-byte intact.
Package sources in `pip_no_deps` recipes and parsed dependency evidence receive
complete URL port validation before immutability classification. Named direct
references, bare artifact/VCS URLs and pip hash options retain their exact
declarations. PEP 508 marker strings and dependency-file comments remain prose.
For requirement-file lines, trailing pip options are separated only for direct
source inspection, outside quoted marker strings. A metadata URL in a marker
or build setting is not a package source. Bare artifact/VCS detection requires
the URL at the beginning of the requirement. The credential scan still covers
the complete original line, including all option values; the plan retains that
line unchanged. No option is applied or marker evaluated during preview.
One internal parsed declaration now supplies both source validation and package
identity. Only its actual Git source revision, source-link hash fields and own
`--hash` options can identify that package. Pins in markers, build settings or
nested metadata URLs do not transfer to it. Git sources need their own complete
commit; an artifact hash cannot pin a floating Git revision. Hash options are
tokenized separately from the requirement, and decoded option values and named
build-setting credential fields receive the credential checks too.
Unsupported named or bare-marker syntax refuses before acquiring an identity.
Unknown options, unrepresented hash algorithms and multiple distinct artifact
hashes retain their declarations with unresolved identity rather than selecting
an arbitrary hash for the existing scalar field. Source fragments containing
another pip-recognized hash algorithm also remain unresolved, including both
SHA-512/SHA-256 orders: pip selects the first recognized link hash. The original
declaration and source evidence remain available; a single SHA-256 with unrelated
fragment metadata remains supported. The check respects pip's literal `#`/`&`
hash boundaries on the actual source link, including within metadata or a query;
an algorithm name in an unrelated key or value is not itself a hash constraint.
The same boundary rule collects represented SHA-256 values across query,
fragment and nested-fragment spellings. Distinct values keep null identity and
the resolution gap; equal repeated values can retain their single identity.
Captured hash values end at `&`, not at a nested `#`; malformed or empty earlier
values stay unresolved instead of being replaced by a later valid digest.
Only link hashes retained by the supported consumer can supply identity. Pip
rebuilds a bare `file:` URL containing literal `../` from its normalized path,
discarding its query and fragment (even when that trigger occurs in metadata).
Those discarded hashes cannot supply identity or override independently
effective `--hash` options. Without such an option the scalar stays null and
the resolution gap remains. Named file references, bare file links without
the trigger, and HTTPS references retain their link constraints. This producer
keeps the original declaration and source evidence, without normalizing the
public URL, opening the artifact or changing credential scans.
This adds no public schema or package-resolution/install behavior.
An invalid supplied recipe refuses before source inspection, including on the
unadmitted-Python path. Invalid ports in inspected dependency evidence retain
the existing `source_tree_unavailable` and `dependency_tree_incomplete` gaps;
they cannot become immutable package records. Credential-bearing evidence still
refuses the whole plan before those gaps can hide it.
Dictionary keys and recipe/dependency strings are inspected too. Refusal raises a
`ValueError` with the fixed message `requirements plan data must not contain
inline credentials`. No partial plan is returned, and unsafe source evidence
is not converted into a successful plan with an unavailable-source gap.
Other producer failures have a fixed value-free `ValueError`; raw parser
documents, file paths, validator diagnostics, transport stderr and exception
chains are not public error payloads. Existing typed observation/timeout gaps
remain available.

This fixed-error boundary also hides the distinction between an invalid input,
an unavailable import and an implementation defect. Focused producer tests
demonstrate the same safe error for `ImportError`, `RuntimeError` and
`AssertionError`. Keep that confidentiality behavior for this bounded API;
WS9's future typed-error contract should agree finite, value-free categories
and fixed messages for invalid input, unavailable producer and internal failure.
Restoring raw causes, parser payloads or stderr would undo the error guarantee.

The check never redacts or rewrites an accepted source, recomputes consent to
fit redacted data, or permits a previously unsupported URL. Node sources still
require the existing HTTPS repository form without queries/fragments. Supported
HTTP(S) model query selectors retain their exact spelling, order, duplicate
parameters and escapes. The existing `--add-model` SHA-256 fragment remains an
explicit hash binding; non-secret dependency artifact/hash references are
preserved. Existing P56 records, `consent_code` computation and Runtime grant
distinctions are unchanged. Agent credential redaction is still required and
has no new exception.

**Bounded guarantee:** conventional-carrier checks cannot classify every
arbitrary string. Workflow inputs, metadata and source declarations can contain
opaque prose, custom URL/path tokens or encoded payloads that this check cannot
identify as secrets. A regression deliberately retains an unclassified opaque
value so this limitation is not mistaken for secrecy proof. Callers must supply
non-secret data before display or persistence; this producer does not silently
project or redact arbitrary workflow semantics. Python/companion source bytes
are hashed, not exported as source text.

An ordinary non-secret `credential_ref` label is retained and bound when it is
part of exported semantics. That is not a new credential-reference schema,
lookup, authorization or promise that the referenced value is safe. An agreed
workflow/export projection and credential-reference contract remain with RS1
and the Agent consumer. Do not pass an actual credential as an opaque reference.

### Open Agent projection contract

The actual Agent redactor also matches ordinary input names such as `tokenizer`,
`max_tokens`, `token_count`, `credential_ref` and `credential_scope`. The producer
preserves these non-secret inputs, but the WS9 donor's `_public_plan` and
`preview_envelope` refuse the resulting plan because redaction would change it.
Passing that plan directly to the common blocked-error serializer changes its
content and invalidates its digest. Neither preservation of these inputs by the
producer nor passing the two golden fixtures establishes the wider WS9 join.

`tests/fixtures/requirements/replay_agent_public_fields.py` reproduces this
boundary with the complete real Agent donor at
`5c0bb641d0ec6320e0306657d09798fa7fff6e19`. Under the orchestrator's scoped
finding-5 ruling it also demonstrates a **proposal only**, for JSON FILE inputs:
replace `workflow.semantic` with a versioned typed summary. Its only public
input values are `max_tokens` and `token_count`, admitted as nonnegative JSON-safe
integers and represented by fixed name/kind/value records. Other workflow
semantics, including tokenizer strings, credential references, prose, widgets
and unclassified metadata, are omitted from this public summary. Original
source members remain unchanged; a domain-separated semantic hash additionally
binds the omitted semantics. All other plan fields, including P56 records and
codes, stay equal. The existing producer digest function computes a distinct
digest before transport. The fixture README enumerates every proposed field.

This demonstration first validates the original data and replays normal and
blocked serializers without modifying Agent or rehashing its output. Named
credentials still refuse; the general redactor and its refusal stay intact.
It does not expose a production projection option or change either golden.

The recommended adjacent decision is an agreed opt-in projection on the existing
producer API plus explicit selection/interpretation by the WS9 caller. Replacing
`workflow.semantic` removes its current full node/input/metadata representation;
this needs a separate RS1/WS9 contract decision even though the actual opaque
transport accepts the proposal unchanged. The Agent WS9 consumer owner must
select the agreed representation on both producer calls in
`astrid/core/generation/requirements.py:main`, including the consent retry.
Keep the current default and both golden contracts, and agree additional typed
fields, credential-reference semantics and non-JSON input treatment before
claiming broader support. The actual CLI join stays open. No redactor exception,
Agent pin change or second public plan API is introduced here.

## Returned JSON

The required keys are `requirements`, `gaps`, `bytes`, and `digest`. Additional
`schema`, `workflow`, `target`, `target_observed`, `inputs`, and `actions` make
every bound input reviewable. Each item has its source identity, size,
destination, actual observation, approval state and intended action.

Node items retain the exact closed P56 `node` shape alongside the canonical
recipe hash, selected dependency declarations, source-tree records and
`install_py` evidence. Shipped lock rows and effective legacy pip dependencies
remain bound; installer directory names are preserved even when they differ
from the repository basename. The controlled installer remains the apply
owner. Finding an `install.py` always produces `run: false`/`install_py: never`.

Dependencies selected by `requirements_txt` are separate from pyproject
metadata. Floating or unresolved package artifacts remain
`package_resolution_unknown`. Repository commits and artifact hashes are not
guessed. Installed code is not proof that its interpreter dependencies are
ready: until the consumer supplies its qualified dependency path, the plan
reports `package_observation_unknown`. A plan containing those gaps must not
be offered as executable. This producer does not introduce a package solver.

`gaps` use `blocked`, `unknown`, `timeout` or `unapproved`, with `who` and the
affected requirement. They are not successful readiness states. `actions`
describe intent for the existing consumer; their presence never authorizes
execution or means a public apply command has landed.

Competing model declarations remain inspectable. Two different concrete facts
(hash, size or revision) for the same source URL produce
`conflicting_model_source`. An omitted fact does not contradict a known one:
a record with size 36 and a same-source CLI declaration with unknown size retain
their separate values and destinations. The planner neither fills the unknown
fact nor lets it hide a contradiction between other concrete declarations. Exact
destination collisions and a model file used as another destination's parent
produce `conflicting_destination`. Separate roots are compared after selection,
so cross-root aliases cannot hide a collision. A pack directory may still
contain a declared model file. Exact duplicate model requirements retain the
existing deduplication behavior, while original input multiplicity stays bound.

`bytes.download` is null if any pending requirement has unknown transfer size;
`known_download` is only a subtotal. `checkout_bytes` is source blob bytes,
not clone traffic, wheel expansion, disk peak or a capacity estimate. Actual
target `capacity_bytes` and measured `required_disk_bytes`, if supplied by the
transfer owner, are separately bound. No hard-link probe or disk-write test is
performed. Missing capacity/peak information stays unknown. Model-only no-ops
need zero additional bytes but do not fabricate available capacity.

## Approval and digest

`approvals` contains existing P56 records supplied through the Agent authority.
The existing `approval_record`, `approval_matches` and `consent_token` functions
remain canonical. The planner reports `needs_approval`, `reviewed`, or
`record_matches`. Node `approval.consent_code` holds the unchanged public P56
`consent_token(record)` value, or null for an unresolved identity. The existing
`code=<value>` warning and approval-record hashes are unchanged. This field is
not named `token`: Agent's general credential redaction must preserve the
complete public plan and its producer digest without any exception or rehash. A matching record proves consistency, not
current actor authorization;
`runtime_grant: not_observed` is explicit. The planner has no grant API,
transport, ledger or persistence path.

The digest is SHA-256 of `vibecomfy.requirements-plan.v1`, a NUL byte, and the
sorted compact ASCII JSON of the entire returned object excluding `digest`.
It binds exact workflow members and semantics, selected roots/interpreter and
recipe, source/commit/tree/dependency files, ordered package recipe, item
destinations, observations, approval inputs and planned actions. Dictionary
insertion order is irrelevant. There are no current timestamps or temp paths.
Identical bound state produces identical bytes/digest. A changed bound field
invalidates the previous digest.

Apply must obtain fresh selected-target/source/approval observations, recompute
this same producer, compare the requested digest, and re-read the existing
actor-scoped Runtime grant authority before writing. It must not treat this
preview, its record match, a cached hash, or a generic app-state write as a
grant. P90 WS3 owns that orchestration; P94 owns transfer/environment checks.
Paid/remote application is outside this producer closure.

## Proof and golden fixtures

The production Git reader fetches into an isolated temporary bare repository,
verifies commit/tree/blob identities and reads declarations without checking
out or importing source. Local target observers hash real model/executable
bytes and read Git state with optional locks, hooks and fsmonitor disabled.
Configured content filters or redirected worktrees refuse observation before
status can execute them. Gitlinks in either HEAD or the index return
`git_submodules_unverified` with unknown state, including staged, deleted or
unpopulated children. Status never recurses into child repositories; ignoring
recursion is not accepted as evidence that a pack with gitlinks is clean.
Release 17 limits for selected local node checkouts (RS1.1): before status,
the observer refuses any assume-unchanged index entry
(`git_assume_unchanged_unverified`), any skip-worktree index entry
(`git_skip_worktree_unverified`, including sparse/combined flags), and any
`git replace` ref (`git_replace_refs_unverified`, loose or packed, even if
disabled or unrelated). Replacement objects are disabled for observation
commands, and an unreadable metadata listing is unknown, never clean.
These forms remain unverified even if the actual bytes happen to match;
the plan reports unknown with a manual action rather than present/none.
Preview does not clear flags, alter refs, rewrite or refresh the index, run
node code or remove human work. Safe positive verification of each of these
three forms is deferred to Release 17.
Installer sentinels are bound without cleanup.

`tests/fixtures/requirements/README.md` identifies the canonical SAM and local
model fixtures, source provenance, complete expected JSON and portable review
digests. The latter are not real-target apply tokens. `source_inspector` is an
injected read seam used by recorded tests; its callable accepts `repo`, full
`commit` and optional keyword `requirements_txt`. Production uses the real
exact-tree reader.

The credential continuation adapts defensive work from WS-2a
`53fdfb9cd42eda7b7dd1789354ffb1a45bec1fe2` to this producer:

| WS-2a case or contract | Disposition in this producer |
| --- | --- |
| Credential query/fragment/userinfo, named fields, headers, keys, nested URLs, recipe references and validation ordering | Carried into real `plan(...)` regressions for normal and early-return paths; extended to raw FILE/ENTRY data, actual pinned dependency blobs, actual observed Git origins and public errors. |
| Non-secret source identity and credential-reference labels | Carried for supported model, pinned-node and package URL forms; bytes and digest identity are retained. The opaque-data/reference limit remains explicit. |
| Canonical JSON roundtrip, bound-field sensitivity, detached inputs and recipe order/multiplicity | Carried using returned dictionaries and the existing digest/P56 functions. Complete SAM/local golden assertions remain unchanged. |
| Duplicate/source/destination conflicts | Carried as explicit blocked gaps that preserve declarations, adding incompatible same-URL model pins and file-ancestor/cross-root collisions. Exact duplicate deduplication and same pinned model at distinct destinations remain supported. Existing node conflict assertions are retained. |
| Missing target never defaults to the host | Carried with the existing selected descriptor and explicit unknown-path gaps. The alternate `target=None`/`not_applicable` schema is declined; this API requires explicit placement. |
| Immutable `Plan`, alternate version/digest, `from_json`/`from_dict`, forged derived-field checks and closed field sets | Declined as a second public API. This producer returns ordinary mutable JSON and binds its full existing field set; credential-bearing rehashed data is refused by `plan_digest`. It does not add a general deserializer or an approval verifier. |
| Broad URI acceptance and globally forbidden I/O | Declined because the source contracts differ: this producer keeps its existing URL rules and performs read-only source/target observation. Existing no-execution/no-mutation regressions remain, including the RS1 child-filter cases. |

Focused continuation selectors are the existing eight-file selection below.
Within the three changed test modules, `-k 'credential or public_plan_error or
ws2a'` selects the additional defensive cases. Local author results are candidate
evidence; current-base integration, hosted proof and review remain separate.

The independent HOLD return adds `test_requirements_plan.py -k
'hold_r2 or ws2a_same_model_source'`: complete structured URL refusal and benign
identity, JSON FILE/IR binding, concurrent entry publication, mixed model-size
declarations, concrete contradictions and the fixed-error tradeoff. All prior
assertions and golden JSON remain. The prior revision-conflict case now supplies
two concrete revisions in its setup; its assertions still require visible,
blocked conflicting declarations. Unknown-versus-known revisions have their own
positive regression.

The successor HOLD adds `test_requirements_plan.py` and
`test_requirements_sources.py -k package_reference_ports`: recipe declarations
on both normal and unadmitted-Python paths, and actual committed requirements
files read by the real Git inspector. Valid ports 443/65535 and invalid ports
70000/nonnumeric exercise named/bare artifacts, pinned VCS recipes and pip hash
options, with credential-refusal and quoted-prose/marker controls. No package
source is contacted or installed. The `quoted_prose`, `hold_r2` and
`ws2a_same_model_source` selections retain the prior independent repairs.

The next successor HOLD adds `-k package_line_options` in those same two test
modules: real pinned files containing URL-valued markers/build settings with
hash options, option ordering/repetition/short and separate-value forms,
compound markers, extras and an unrelated dependency. Named/bare/VCS direct
source controls retain strict port checks; metadata credentials still refuse
the whole plan. Quoted option-like marker text and source-path apostrophes also
exercise recipe validation on normal and unadmitted-Python paths. These checks
preserve declaration/file bytes, source identity and all earlier assertions.

The combined parsing/identity return adds `-k package_identity` in the same test
modules. Real pinned files reproduce floating packages borrowing generator
commits/hashes and malformed named markers acquiring hash identities. Controls
cover actual package pins, source/marker/build metadata, hash option ownership,
unsupported syntax/options, multiple artifact hashes, credential precedence,
normal/early-return recipes, and exact byte/digest/consent preservation.

The source-test selector `-k package_fragment_hashes` exercises both mixed-hash
orders in real pinned files, single hashes, unrelated fragment metadata and
credential refusal. It compares with the installed pip `Link.as_hashes()` and
`InstallRequirement.hashes(trust_internet=True)` without downloading or installing
anything. These oracle checks require pip, supplied by the pinned Dev setup
below; pip is not imported by the production producer. Record its actual version
with the proof rather than attributing the result to another pip environment.

The additional `-k package_link_hashes` source tests reproduce conflicting
SHA-256 values at those same boundaries, with named/bare, equal/single-value,
mixed-algorithm, metadata and credential controls. They also feed the real
pinned requirements file through pip's offline reader and install-requirement
constructor, preserving exact source/consent/digest assertions.

The source-test selector `-k package_consumer_normalization` reproduces the
bare local-wheel parent-segment witness with harmless fixture bytes and the
existing P56 requirements guard. Actual pip direct and requirements-file
install-requirement construction demonstrate which query/fragment hashes are
discarded. Named file, no-parent, HTTPS, metadata/encoded-parent, explicit hash
option, conflicting/unrepresented hash and credential controls preserve the
same byte/source/digest/consent assertions. No artifact is installed or fetched.

Run from the complete checkout with the pinned Dev runner:

```sh
bash "$DEV/env/vc-setup.sh"
bash "$DEV/env/vc-pytest.sh" \
  tests/test_pack_resolver.py tests/test_model_assets.py \
  tests/test_node_restore_approval.py tests/test_entry_publication_transaction.py \
  tests/test_requirements_plan.py tests/test_requirements_plan_golden.py \
  tests/test_requirements_sources.py tests/test_requirements_observation.py
```

Run the original four files on the exact accepted base as well. Record complete
source identities, import origins, frozen dependencies, full diff, collected
counts and exits. Author CPU proof does not replace the assigned native
custodian or RS1 acceptance, packaged-tuple proof, or physical SAM execution.

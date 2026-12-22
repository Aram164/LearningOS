# Generated values that depend on the code of their tree

- **Written by:** the Phase 1 session, on 2026-12-22, for Stage 1A, step 1A-3.
- **Question:** which values that a tree generates change when a file under `tools/learning_os/` changes, and which rule of the equivalence policy explains each one.
- **Method:** reading the code. No code was changed and no tree was rebuilt for this file.
- **Trees read:** Core at `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` (production code equal to `86124cfe8c33845ce9495f8f74c069b4fc8a430d`). Core paths are relative to `tools/learning_os/`.
- **The policy:** `verification/equivalence-policy.json`, revision 3, in the folder of Phase 0. The tool that applies it is `tools/diff_outputs.py` in the same folder.

## 1. The answer in four sentences

Of all the values that name their tree, only one follows a change to the code: `code_identity` in the identity file. Revision 3 of the policy explains that value: each side recomputes it from its own tree before it generates anything. The values that depend on the data and the contracts, `source_fingerprint` and `snapshot_id`, and the declared values `closure_sha256`, `contract_version` and `schema_sha256` do not change with code, and no rule may explain a difference in them. Phase 2 therefore needs no new rule, on one condition: it does not change the version of the package.

## 2. The values of `_generated` in `generated/manifest.json`

The block is built at `projection/manifest.py:250-268`.

| Value | Built from | Changes with a file under `tools/learning_os/` | Rule of revision 3 |
| --- | --- | --- | --- |
| `source_revision` | The commit of the tree | No. It changes with every new commit, whatever that commit touches. | `source_revision_is_the_side_own_commit` explains it. |
| `source_dirty` | Whether the tree has uncommitted changes | No | No rule explains it. A difference blocks. |
| `source_fingerprint` | The canonical roots of the tree: `knowledge`, `sources`, `records`, `work`, `curriculum`, `projects`, `system/schema` and `system/contracts` (`store/fingerprint.py:48-57`) | No. Code is not among the roots. | No rule explains it. A difference means that data or contracts differ. It blocks. |
| `snapshot_id` | `sha256:` and the same fingerprint | No | No rule explains it. The policy names a differing `snapshot_id` as blocking. |
| `closure_sha256` | The value that `system/contracts/manifest-contract.yaml` declares (`store/contracts/manifest_contract.py:131-140`) | No | No rule explains it. |
| `contract_version` and `schema_sha256` | The same contract and the schema file that it names | No | No rule explains them. |
| `generator` | `learning_os v` and the version of the package (`tools/learning_os/__init__.py:52`) | Only when the version of the package changes | No rule explains it. |
| `generated_at` | The time of the build | No. The comparison tool fixes the time for both sides. | None is needed. |
| `warning` | A constant text | No | None is needed. |

## 3. The values of `generated/manifest.identity.json`

The file is built at `store/manifest_identity.py:168-200`.

| Value | Built from | Changes with a file under `tools/learning_os/` | Rule of revision 3 |
| --- | --- | --- | --- |
| `code_identity` | The digest of every file with the extension `.py` under `tools/learning_os/`, in the target tree and in the tree that runs (`store/derived/identity.py:225-237`) | Yes. Every such change moves it. | `identity_file_is_verified_on_each_side` explains it when it equals the code identity that the process of the same side recomputed from its own tree. |
| `manifest_sha256` | The bytes of the manifest of the same side | Only when a value of the manifest changed and a rule explained that value | The same rule explains it under the same condition. |
| `runtime_digest` | The version of Python and of four distributions (`store/derived/identity.py:244-265`) | No | The same rule requires that it equal the value that the side recomputed. |
| `snapshot_id` | The manifest of the same side | No | The rule requires it on every comparison. |
| `closure_sha256`, `contract_version`, `schema_sha256`, `generator` | The same sources as in section 2 | No, except `generator` when the version changes | No rule explains a difference. |
| `operations_digest` and `materials_digest` | State under `operations/` and under the materials | No | No rule explains a difference. The policy says that a phase which needs one adds a rule that recomputes the value. |
| `built_date` | The date of the build | No | No rule explains a difference. |
| `format` | A constant | No | None is needed. |

## 4. How a derived identity change is told from a regression in behavior

The comparison tool separates the two by what differs.

- **A change that is correctly derived.** Phase 2 changes production code. On each side the identity file then carries the `code_identity` of that side, and the process of that side has recomputed the same value. The tool explains the difference. The manifest differs in `source_revision`, so `manifest_sha256` differs as well, and the rule explains that too. Every other file has the same bytes on both sides.
- **A regression in behavior.** A refactoring that changes what the code generates changes at least one generated body, or a value of the manifest that no rule explains. The tool finds a difference that no rule explains, reports it as blocking and exits with status 1.

The two rules never explain a whole object. They never explain a value of a body.

## 5. What Phase 2 must do

1. Keep the version of the package unchanged. If a phase changes it, that phase adds a rule that recomputes `generator` from the package that runs.
2. Change no canonical data and no contract. A difference in `source_fingerprint`, in `snapshot_id` or in a declared value blocks the comparison, and no rule may explain it away.
3. Run the comparison between the production baseline and the tip of Phase 2 with the tool and the policy of Phase 0. Each side must record the `code_identity` that it recomputed, as the tool does today.

## 6. Limits of this table

- The code identity is recomputed by the code of the same side. A change to the function that computes it is not a difference that the comparison reports. Phase 2 does not plan to change `store/derived/identity.py`.
- This file is the result of reading the code. The comparison between the production baseline and the commit of R1, which changes a test file only, is the single run of Phase 1 that shows the tool at work. That run is described in `REPORT.md`.

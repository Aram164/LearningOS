# materials

## Purpose

Resolve and observe registered material bytes, exact spans and evidence bindings.

## Owned paths

- `tools/learning_os/store/materials/*`
- `tools/learning_os/store/material_analysis.py`
- `tools/learning_os/store/material_observations.py`
- `tools/learning_os/store/observations.py`
- `tools/learning_os/store/private_journal.py`
- `tools/learning_os/store/study_store.py`
- `tools/learning_os/store/chat_questions.py`

## Entry points

- `tools/learning_os/store/materials/resolution.py::resolve_material_target`
- `tools/learning_os/store/materials/slices.py::build_unit_slices`
- `tools/learning_os/store/materials/search_index.py::execute_search`
- `tools/learning_os/store/materials/reading_cards.py::ReadingStore`
- `tools/learning_os/store/study_store.py::StudyStore`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `contracts`, `domain`, `loading`, `transactions`.

Used by: `ai-action-store`, `ai-delivery`, `backup`, `cli-adapter`, `contracts`, `derived-store`, `learner-derivations`, `legacy-archive`, `masters-planning`, `operation-handlers`, `operation-pipeline`, `plan-gate`, `practice`, `projection`, `search`, `semantics`, `session-ledger`, `transactions`, `validation`.
<!-- system-map:end -->

## Invariants

- Search hits carry up to three layout blocks (table, figure, algorithm, statement, heading) on the best page with layout-heuristic attribution. Successful answers report structure coverage over the searched documents. Block labels never feed claim admission or evidence status. Pinning: `tests/test_document_blocks.py`.
- Both material search channels apply source eligibility and live byte freshness before ranking. Semantic and hybrid requests fall back to lexical retrieval when the local index, model or runtime is unavailable. Successful answers name the effective mode and semantic index status. Pinning: `tests/test_semantic_index.py`.
- Both material retrieval entry points disclose the requested non-lexical mode. When the semantic index is current, the answer reports nominal embedded coverage over live lexical-indexed documents in scope, candidate checks, page and document rejections, and prior offline verification. Pages below the chunk policy's token minimum normally have no vectors. A failed candidate page hash or document hash-list binding drops that document from the dense channel for the answer. An applicable failed offline verification or invalid query embedding produces lexical fallback with the reason. Lexical hits use the text already stored in the FTS index. Pinning: `tests/test_semantic_index.py`, `tests/test_research_context.py`.
- A generation is `verified` only while its sidecar's identity, verifier policy and every recorded filesystem stat field still match the file on disk; `--status` exits 1 unless the generation is current and verified. A normal build proves an `unverified` generation in place under the build lock before reporting it unchanged (`verified_on_reuse: true`) and falls through to a rebuild when that proof fails; the rebuild re-embeds only the documents whose rows `reusable_rows` rejects. Dense retrieval still scores an `unverified` generation and discloses it in `integrity.offline`, because every dense candidate page is re-checked against the text cache before use. Pinning: `tests/test_semantic_index.py`.
- Verification proves SQLite integrity, table and row layout against the pinned text cache, document membership, vector length, finiteness and unit-length, and the recorded identity. It does not prove that each vector was embedded from the passage text it belongs to: rows reused from a previous generation keep their old vectors, and only documents a rebuild re-embeds are re-encoded. Pinning: `tests/test_semantic_index.py`.
- The dense channel scores one fixed top-k candidate set, then drops every candidate page whose text-cache digest no longer matches its document; dropped pages are not replenished, and the answer discloses `candidates_checked`, `candidates_rejected` and `documents_rejected`. It stays conservative under a stale text cache rather than widening the scan. Pinning: `tests/test_semantic_index.py`.
- A locator must bind its own source bytes; never widen an invalid requested window. Pinning: `tests/test_material_span.py`.
- A PDF span reports fully delivered, partially delivered and unreadable pages for the flattened excerpt. Layout extraction renders the selected physical pages and verifies the form-feed page boundaries of every run. Its separate delivery lists are based on the layout text. Material and route spans disclose any part of an explicit or locator-derived request that exceeds the file or the page ceiling. Pinning: `tests/test_material_span.py`.
- The page-text cache that `tools/material_text.py` writes lives in `generated/.text-cache/`, a dot-folder so Obsidian neither loads nor watches its page files (ADR-020, 2026-11-20). The writer, every reader, the search index, the study fence and the validation cache take the name from `TEXT_CACHE_TOP_DIR` (`learning_os.domain.validation`). Pinning: `tests/test_arch_caches.py`.
- The full-text material search index is a self-describing, disposable read-only artifact under `generated/material-search/` that validates live material bytes and reports text-cache freshness and corpus coverage on every query. Pinning: `tests/test_material_search.py`.
- Scoped search resolves `--source` from a registered source's declared material (never its route bindings) and `--material` through the shared `open_material_relpath` boundary, intersects every supplied scope by live digest inside SQL before LIMIT, and answers an empty intersection as an explained empty result. One bounded optional `scope` object reports what the scope contained; `coverage` keeps global totals and `scope_complete` speaks for the scope. Pinning: `tests/test_material_search.py`.
- Search hits are section groups. A page belongs to the PDF outline section that owns it, read from the digest-keyed `generated/material-outlines/` cache that `tools/material_outline.py` harvests; a page without a section stands for itself, as a group of one with its reason. `limit` and `offset` count groups over one fixed candidate scan. A question asked in two languages is ranked once: every language keeps its own order, and of their next hits the one whose page holds more of its question, counted by the rarity of the words found, goes first. Slides of the open lecture lead only when they hold the whole question. A query equal to a registered concept label or alias also searches the concept's other names. Building the page index first lets macOS read the pages that hold fewer than eight words of text: scans, and slides that are one picture (`store/materials/machine_read.py`). The words stand in `machine-read.json` beside the cached page texts, are read once per page, and only help to find it. Such a hit carries `machine_read`, the reply says so, and `material-span` never delivers the words, so no quote rests on them. Without the recogniser or Poppler nothing is read and the search stays as it was. Pinning: `tests/test_material_search.py`.
- A hit reports the registered identity of the PDF verified for its digest, including the surviving copy when the index path is stale. `material_binding` says `exact-file`, `folder` or `multiple-sources`, and only `exact-file` projects title, authors, year and organization. The registry identity and alternate verified paths participate in the observations digest. Pinning: `tests/test_material_search.py`, `tests/test_research_context.py`.
- Search observes the source registry once per request. Research context uses those same claims for all registered owners of the hit path, including any folder owners when an exact-file owner supplies its bibliography. Pinning: `tests/test_research_context.py`.
- `--compact` selects the `material-search-compact-v1` presentation (`store/materials/presentation.py`): the same ordered hits, material identities and physical pages, without curriculum bindings, route references, matched-page lists or block annotations. Retrieval is untouched; the compact form is a re-shaping of one answer, and it never drops study cards or the study summary a session attached. Pinning: `tests/test_material_search.py`.
- `material-span --compact` and `material-study-span --compact` keep pinned file identity, text and delivery disclosures for evidence reading. Study compacts the span after gating and any covered-text omission, and serves the full study block. Pinning: `tests/test_material_span.py` and `tests/test_material_reading_cards.py`. `material-span FILE:PAGE --picture` shows one page as a picture, for formulas, tables, figures and scans whose text is lost. The reply is one data URI, which a chat's command tool hands to the model as a picture; the Gemini reader returns it as image content. It carries no text and never counts as a delivered page. Pinning: `tests/test_material_span.py`, `tests/test_obsidian_chat_gemini.py`.

- The private reading memory (ADR-021) lives in `LearningOS/reading-memory/`, beside the checkout and outside Core Git, the materials inventory and the manifest. `reading_cards.py` owns it: owner-only files, every record validated against `system/schema/material-reading-card.schema.json` (version 1, kept readable) or the additive `system/schema/material-reading-card-v2.schema.json` (new saves write version 2 with optional structured fields and inline claims; revisions keep immutable older versions and supersedes lineage), every write under one lock and a journal. A study read persists an open entry before returning text for any PDF span no current card or settled dismissal of the same digest contains; a session holds at most four open entries, and overdue or adoptable entries refuse new spans while pending and covered spans stay readable. `study_store.py` adds the private study folder (`study/marks/understood.json`, `study/exercises/<id>.json`, schemas `study-marks` and `study-exercise`) on the same journal and backup allowlist. Pinning: `tests/test_material_reading_cards.py`, `tests/test_study_hooks.py`, `tests/test_study_store.py`.

Plain Markdown and text quotations use `line_start` and `line_end`, one-based
and inclusive, on the exact `material://` file. A declared locator line span
also bounds the quote. PDF evidence keeps its page fields; timestamped
transcripts keep their window, video identity and grid checks and cannot use
line ranges. All forms bind the registered digest and reject changed bytes.
- The owned embedding batch path (`tools/learning_os/store/materials/embedding_cache.py`, consumed by query embedding and private record embedding) validates bounded requests (`MAX_CHARS=8192`, `2048`-row/`4 MiB` client splits, `4096`-row server cap), deduplicates content keys, snapshots cache hits before any mutation, assembles output in request order with duplicates preserved, and updates the bounded LRU only afterwards; `LOS_NO_CACHE=1` bypasses cache reads/writes with numerically equal vectors. Private record vectors persist only under the owner-only `reading-memory/derived/embeddings/` boundary partitioned by store root and profile, store only digests/policy/shape/counters/float32 bytes (never prose), verify `0700`/`0600` and symlink safety on open with fail-closed memory-only fallback, bind model/encoder/schema/representation/semantic-generation/record digests into keys, remain bounded by entries/bytes, and are excluded from backups. Pinning: `tests/test_embedding_cache.py`.
- The owned retrieval foundation (`tools/learning_os/store/materials/record_sections.py`, `retrieval_state.py`) owns one deterministic record-section builder (including the eight optional v2 card trigger fields), one shared upstream hygiene pass (index/TOC/catalog suppression, per-document cap and overflow backfill before pagination) and one completeness/result envelope vocabulary shared by full/compact search JSON and text/UI surfaces (known `total_hits` only, explicit unknown bounds, bounded span windows and a prominent continuation notice); prepared derived state lives only owner-only and partitioned under `reading-memory/derived/prepared/` (or an explicit `LOS_PREPARED_STATE_ROOT`, disabled by `LOS_NO_PREPARED_STATE=1`), hashes authoritative bytes rather than mtime, and is disposable; Option A uses prepared search context and the prose-free prepared reading index per request with identical cache-disabled results, while metadata/help never initializes the model. Pinning: `tests/test_retrieval_foundation.py`, `tests/test_retrieval_lifecycle.py`, `tests/test_retrieval_completeness.py`.
- Verified material byte digests may be cached only in the owner-only `reading-memory/derived/material-proofs/` boundary after a full successful hash, keyed by the exact `(device, inode, mode, size, mtime_ns, ctime_ns)` instance and fail-closed on corruption, symlinks, permission problems or `LOS_NO_CACHE=1`; any stat change re-hashes and the index's ctime/size/mtime freshness check remains authoritative. Pinning: `tests/test_material_observation_port.py`.
- The pinned model/tokenizer verification proof cache (`semantic_model.py`) is owner-only under `~/.local/state/learningos/model-verification/`, bounded to the exact artifact path, full stat identity and pinned expected SHA-256; any stat change, `full=True`, corruption, permission failure or `LOS_NO_CACHE=1` forces full SHA-256. Pinning: `tests/test_semantic_index.py`.
- The owned T4 PDF link index (`tools/learning_os/store/materials/pdf_links.py`) builds `generated/material-search/references.sqlite3` atomically with integer-keyed compact `docs`/`doc_anchors`/`page_links` tables, reuses unchanged digests, prunes removed/retryable documents, isolates PDFs above `LOS_PDF_LINK_LARGE_BYTES` (default 30 MB) in a subprocess, and records build identity matching the active material index; deterministic `links`/`chapters`/`orientation` navigation (`material-search --navigation`) verifies live source bytes first, extracts invoking sentences only for inspected pages, checks index freshness and falls back to the bounded 24-page scan with an explicit non-exhaustive scope notice. Pinning: `tests/test_pdf_links.py`.
**Semantic index maintenance**
Use `.venv/bin/python tools/build_material_semantic_index.py --status` to see the generation path, size, counts, identity freshness and offline verification. It loads no model and does no SQLite integrity check. Exit 0 means current and verified, 1 means stale, unverified or failed verification, and 2 means missing or invalid usage.

Run `--verify` to check the newest generation against the verified page-text cache with the pinned tokenizer. It checks SQLite integrity, model and chunk identity, document membership, chunk layout, orphan rows, counts and vector validity without ONNX inference. Verification holds the build lock through sidecar publication and returns 3 when another operation holds it. The sidecar records the database SHA-256, verifier-policy version, Core SHA, generation identity, filesystem device and inode, file size, and modification and change times. Status reports the prior verification while the file stats and policy still match. Run `--verify` again to check the current database bytes.

For a stale generation, refresh the text cache if needed, then run the ordinary build to reuse valid rows and embed changed documents. A build that finds an unchanged but unverified generation proves it in place under the build lock before reusing it, and rebuilds only when that proof fails; `--verify` remains the explicit check. `--force` republishes even when the generation is current and still reuses verified rows. Use `--clean` when you need to re-embed every document. Every new generation must pass verification before publication. Search never rebuilds an index automatically.
## Pinning tests

- `tests/test_material_span.py`
- `tests/test_material_search.py`
- `tests/test_material_reading_cards.py`
- `tests/test_study_hooks.py`, `tests/test_study_launch.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
- `system/adr/ADR-020-derived-material-search-index-2026-11-08.md`
- `system/adr/ADR-021-private-reading-memory-2026-11-12.md`
- `system/adr/ADR-022-sandboxed-study-isolation-2026-11-13.md`

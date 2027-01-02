# cli-adapter

## Purpose

Parse CLI requests and render operation outcomes without owning semantic rules.

## Owned paths

- `tools/learning_os/adapters/*`

## Entry points

- `tools/learning_os/adapters/cli_entry.py::run`
- `tools/learning_os/adapters/study_broker.py::StudyBroker`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `contracts`, `derived-store`, `diagnostics`, `domain`, `evidence`, `learner-derivations`, `loading`, `materials`, `operation-handlers`, `operation-pipeline`, `private-memory`, `projection`, `search`, `semantics`, `session-ledger`, `transactions`.

Used by: none.
<!-- system-map:end -->

## Invariants

- Schema metadata in `x-los-help` supplies categories and parseable argument examples. The broker filters root help by the calling profile. Only successful parser help exits short-circuit dispatch. A literal help token in an argument is data. Pinning: `tests/test_study_broker.py`.
- The direct parser specializes only exact subcommands. The complete parser remains authoritative for discovery, broker policy and validation. Pinning: `tests/test_arch_cli_parity.py`.

- Keep parsing separate from canonical writes. Pinning: `tests/test_cli.py`.
<!-- los:reference {"kind": "command", "text": "los capability"} -->
- Keep the study broker (`StudyBroker`) strictly default-deny on `ALLOWED_LOS_COMMANDS` and `ALLOWED_CAPABILITIES`, pinning `--root`, `LOS_OBSERVATIONS`, and authoritative study sessions and refusing UI or non-`operator-approval` envelopes across both `los capability` and `seal_envelope`. Pinning: `tests/test_study_broker.py`.
- Run every chat and study child as its own process group and end the whole group once the leader exits, times out or is cancelled (`process_group.py`). Residual (H-03, #127): a descendant that calls `setsid()` or `setpgid()` leaves the group and outlives it; accepted under single-user host trust. Pinning: `tests/test_study_launch.py`, `tests/test_obsidian_chat_security.py`.
- Read child output, broker requests and private artifacts within explicit byte budgets, and parse JSON that crosses a trust boundary with `store/strict_json.py::loads_strict` (no duplicate keys, no NaN or Infinity). Pinning: `tests/test_study_broker.py`, `tests/test_obsidian_chat_security.py`.
- Hand Claude Code its token through an inherited pipe, never the environment: its own start-up environment is readable by its tool children (#125, ADR-022 §3). Pinning: `tests/test_claude_token_delivery.py`.
- Admit a provider CLI only at a verified version or after its own protection tests pass once for an unknown version; the proof runs the exact expected test manifest with a sanitized environment under the candidate executable's binary variable, bootstraps the fence without the production gate, and leaves admission only when program bytes, test files, transitive fence/test dependencies and macOS version stay identical before and after the check. An entry in `~/.config/learningos/admitted-agents.json` (0600) counts only while all of those are unchanged and cannot be written from inside any provider fence. Codex page evidence additionally requires the strict evidence half to pass. Residual (H-05, #127): the in-code version check is cached by (real path, mtime, size), not cryptographic provenance; accepted because whoever can replace it can already edit Core. Pinning: `tests/test_obsidian_chat_providers.py`, `tests/test_agent_admission.py`.
- The plugin installer may write only `main.js` and its two `.learningos-pristine` files in `.obsidian/plugins/agentic-copilot`, including inside a Core checkout; `install --put-back` restores the adjusted add-on from the checked pristine copy, and a message without `open_view` prints the once-a-day `add-on-updated` line. Pinning: `tests/test_obsidian_chat_plugin.py`, `tests/test_agent_admission.py`.
- Confine the managed research MCP server and its descendants with an explicit Seatbelt read allowlist, scratch-only writes, no network and Python-only exec; refuse broad runtime read roots and any scratch directory overlapping protected data or containing hard links. Pinning: `tests/test_research_confinement.py`.

### Codex research guidance

- The opt-in `codex_research` setting and scoped `research-context --page-guide` projection are described in [ADR-027](../../adr/ADR-027-codex-research-navigation-2026-12-19.md). Pinning: `tests/test_obsidian_chat_sessions.py` and `tests/test_research_context.py`.
- `obsidian_chat_citations.py::resolve_citations` is the pure shared citation boundary: it verifies recognized inline Markdown citation destinations against controller-supplied `(digest, page)` identities, rewrites only eligible destinations to canonical `material_open_url` links, keeps labels, marks recognized-but-unresolved references `page not verified`, and leaves code, quotes, images, comments, ordinary URLs and unsupported syntax unchanged. Its work is bounded: scans are memoized per start, and an answer past `MAX_MARKDOWN_CHARACTERS`, its label nesting or its step budget raises `CitationLimitExceeded` rather than rendering. Pinning: `tests/test_obsidian_chat_citations.py`.

### Managed PDF reads

- The opt-in macOS Codex chat setting `managed_pdf` uses the per-turn server and validated evidence-v1 response. See [configuration and delivery](../../adr/ADR-026-managed-chat-pdf-reads-2026-12-18.md#configuration-and-delivery). The study broker keeps its separate session authority. Pinning: `tests/test_obsidian_chat_sessions.py`.
- With both settings on and a probed Codex build (`CODEX_EVIDENCE_VERSIONS`), `obsidian_chat_evidence.py::ManagedReadCollector` pairs this turn's started and completed `material_span` items by id and arguments, admits a completed item only as one validated evidence-v1 text that corresponds to its request, and supplies the pages it delivered in full; anything else supplies none, and a turn it cannot follow is unchecked. The controller resolves the decoded answer once, after decoding and before printing. A completed item proves the server's reply reached Codex, not the model's context. Pinning: `tests/test_obsidian_chat_evidence.py`.

## Pinning tests

- `tests/test_cli.py`
- `tests/test_study_broker.py`
- `tests/test_study_launch.py`
- `tests/test_obsidian_chat_security.py`
- `tests/test_obsidian_chat_providers.py`
- `tests/test_claude_token_delivery.py`
- `tests/test_research_confinement.py`
- `tests/test_research_executor.py`
- `tests/test_research_tool_server.py`
- `tests/test_obsidian_chat_sessions.py`
- `tests/test_obsidian_chat_citations.py`
- `tests/test_obsidian_chat_evidence.py`

Boundary regression corpus (#127): one deterministic refusal per trust boundary.

- Proposal spoofing: `tests/test_obsidian_chat_security.py::test_marker_in_note_text_or_selection_is_ignored`, `tests/test_obsidian_chat_proposals.py::test_plain_yes_cannot_approve_checked_stdout`
- Indirect paths: `tests/test_study_broker.py::test_privileged_output_paths_cannot_overwrite_or_escape_via_symlinks`, `tests/test_study_launch.py::test_seatbelt_adversarial_read_write_symlink_hardlink_and_grep_boundaries`
- Research-view isolation: `tests/test_obsidian_chat_research.py::test_codex_sandbox_research_view_confinement`, `tests/test_obsidian_chat_research.py::test_resumed_chat_refuses_when_research_scope_narrows`
- Strict JSON and budgets: `tests/test_study_broker.py::test_ingress_refuses_duplicate_key_requests`, `tests/test_obsidian_chat_security.py::test_private_artifact_reads_are_bounded`
- Turn outcome: `tests/test_obsidian_chat_status.py::test_brief_advances_only_on_a_completed_turn_with_an_answer`
- Process groups: `tests/test_study_launch.py::test_descendants_end_when_the_launcher_child_exits_first`, `tests/test_obsidian_chat_security.py::test_legacy_model_turn_ends_descendants_and_bounds_output`
- Token and confinement on the admitted builds (macOS CI): `tests/test_claude_token_delivery.py::test_study_tool_children_cannot_read_the_token_from_claude`, `tests/test_obsidian_chat_security.py::test_d14_codex_sandbox_effect_denies_tmp_and_network_allows_roots`, `tests/test_obsidian_chat_evidence.py::test_runtime_witness_real_codex_launcher_and_collector`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
- `system/adr/ADR-022-sandboxed-study-isolation-2026-11-13.md`
- `system/adr/ADR-026-managed-chat-pdf-reads-2026-12-18.md`

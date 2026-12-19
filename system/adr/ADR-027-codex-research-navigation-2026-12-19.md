# ADR-027. Scoped research navigation inside Codex chat

Decision date 2026-12-19. Applies to Core's research context query and the
experimental Codex guidance. Other providers retain their existing routes.

## Decision

Set the optional Boolean `codex_research` in `learningos-chat-config/2` to
enable guidance for linked records, private observations and primary sources.
The default is false. Use `/status` to see the configured guidance. Switching
it replaces the brief on resume. This is independent of `managed_pdf` in
[ADR-026](ADR-026-managed-chat-pdf-reads-2026-12-18.md). Scope checks,
proposal review and study isolation remain unchanged. The stopping cue
reserves attention for an answer with gaps. It imposes no hard spend limit.

## Page navigation

A search can find the right document while ranking another page in the same
section first. The ordinary matched-page list loses retrieval order. Use
`los research-context QUERY --page-guide --include passages --budget-chars 12000`
to request [research-context-v3](../schema/research-context-v3.schema.json).
It retains qualified statements and owner selection. It uses the same scoped
search, adding up to three ranked alternatives per retained group. Without
the flag, v1 and v2 remain unchanged.

Join each guide row's rank to the primary passage rank. Reuse its section,
source IDs, verified material, digest and heuristic block attribution. When
there is no verified path, the page selector is null. A snippet is for
navigation. Open the exact page through the active PDF route before citing
it. Preserve all delivery and freshness warnings. A group can be unsectioned.
An omitted count covers additional matched pages in that scanned group,
including pages removed to fit the budget. The main budget reports omitted
groups separately. The guide sheds lower choices before evicting whole
evidence units. Scan truncation and unavailable coverage remain visible.

## Verification

Run the page-guide tests in `tests/test_research_context.py` and the opt-in
and resume cases in `tests/test_obsidian_chat_sessions.py`. Check unchanged
ordinary read contracts, the UI capability mirror and exact paired CI.
Only matched evaluations can establish a change in cost or answer quality.

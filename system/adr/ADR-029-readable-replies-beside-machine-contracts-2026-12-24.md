# ADR-029: Readable Replies Beside Machine Contracts

**Date:** 2026-12-24. **Status:** accepted. **Supersedes nothing.**

> **Amended by ADR-034 (2027-01-01):** Decision 2 (opt-in) and Decision 3: the
> readable reply is the answer without an option, and the machine form is asked
> for. Decisions 1 and 4 stand.

## Context

Agents reading LearningOS records through `tools/los.py` receive 5–20 KB JSON
payloads to answer short study questions, while the sibling Obsidian UI and
more than 240 tests and call sites rely on those exact machine outputs.

## Decision

1. **Readable replies stand beside the machine contract and never replace it.**
   An operation may register a pure `text` renderer alongside `human` and
   default JSON output (`Operation.text`, `Result.text_view`).
2. **Opt-in boundary.** `--text` (`reply="text"`) or environment `LOS_REPLY=text`
   (`reply="chat"`) selects the readable reply when the operation registers a
   `text` renderer; `--json` always wins. Without `--text` or `LOS_REPLY=text`,
   every existing output stays unchanged.
3. **Names count only in readable mode.** Name-based topic/lecture resolution
   and readable reply formatting apply only when `reply` is active; machine IDs
   remain strict everywhere else.
4. **Pure renderers.** Every `text` renderer is invoked through
   `app/render.py::call_renderer` under `LOS_ARCH_RENDER_CHECK=1`, with no file
   reads, clock access, or input mutation.

## Verification

Run `tests/test_text_replies.py`, `tests/test_cli.py`,
`tests/test_ops_pipeline.py`, `tests/test_arch_request_schemas.py`,
`tests/test_arch_surface.py`, `tools/generate_capability_schemas.py --check`,
and `tools/doc_blocks.py --check`.

# ADR-033 · Explicit page lookup

**Date** 2026-12-29. **Status** accepted.

## Decision

`material.search` accepts the optional boolean `pages_only` through the
existing operation. The CLI exposes it as `--pages-only`. The default remains
integrated discovery. The lookup branch uses the same page candidates, modes,
bounds, scope and projection as the corresponding discovery request. Its
execution excludes knowledge ranking, private card reads, attachments and
optional lead expansion. The existing session and path validation applies.

A lookup answer carries `pages_only: true`, including a compact answer, an
unavailable answer and a successful hypothesis item. Its batch envelope
carries the same flag. Text answers explain which work was omitted. The
request rejects explicit memory exploration, navigation, association and
complementary leads when lookup is selected.

Continuation binds lookup intent and the page observations. The text merge
adds its lane inputs and order to the guard. Compare a supplied lookup guard
even at offset zero. A lookup can reuse the page index and its own permitted
semantic page reader without opening corpus frequencies or record embeddings.

The frozen discovery workload retains its original requests and acceptance
threshold.

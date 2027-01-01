# ADR-026. Managed PDF reads in Codex chat

Decision date 2026-12-18. Applies to the opt-in macOS route.

## Decision and reason

Use one independently confined stdio server per configured Codex chat turn.
It exposes only `material_span`. A tool call owns a bounded read through cleanup
so a client never has to keep a shell session ID and poll it for the evidence.
The objective is reliable collection. A cap on child processes does not establish
a speed, memory, or token advantage over a client using the same cap.

The server runs the existing `material.span` query through the isolated Core
interpreter. The ordinary CLI still owns resolution, extraction and disclosure.
The server has no authority to settle reading debt, submit a proposal or write
learner state. Study sessions retain the broker and session rules of ADR-022.
Chat proposals keep the ordinary review and gateway path.

## Boundary

The launcher resolves the in-checkout Git directory and prepares the shared
operator lock before entering Seatbelt. The child checks the canonical paths
and takes the same lock read-only. Linked worktrees and symbolic Git anchors
are refused by this launcher. A fixture with no Git anchor retains its temporary
lock. The profile admits the checkout, data and materials, approved runtime
dependencies and private scratch for reads. It confines writes to scratch and
the null device, denies network access and permits only Python execution.
The launch environment discards delegated authority. The chat shell marker
prevents accidental native extraction. It is removable by shell code and is
not an access control boundary.

Chat explicitly selects eight active children per server and
[evidence-v1](../schema/research-evidence-v1.schema.json). Other clients keep
the legacy envelope by default. The wire contract adds no stored learner
record, capability verb or manifest field.

## Consequences

Opt-in requires macOS and a working checkout-local Python environment.
There is no Linux confinement fallback or machine-wide scheduler. The server
is required for the configured turn. A new turn starts a new server. No
automatic retry hides a failed read. A passing fixture does not establish that
a model will use this route on an unprompted question.

## Configuration and delivery

In the existing `learningos-chat-config/2` file at
`~/.config/learningos/obsidian-chat.json`, set the Boolean `managed_pdf` to
`true` for macOS Codex chat. Omission or `false` preserves ordinary behavior.
When the controller has an explicit chat state directory it reads that
directory's `config.json` instead. The setting preserves the model and effort.
An invalid setting refuses model turns. Check configuration with `/status`.
It reports configuration only. Changing the setting replaces the PDF directions
even when resuming a thread. Other providers and the study launcher are unaffected.

`obsidian_chat_provider.mre_flags` configures one required
`learningos_research` MCP server in code mode for the turn. It uses
`.venv/bin/python` and `tools/research_confined_server.py` from the vault.
The controller creates fresh private scratch and cleans it up on return.
The launcher discovers Python and linked runtime roots.
For a separate manual launch, only pass specific dependency directories via
`--runtime-read-root`. A missing dependency should fail the read. Never grant
an entire home or filesystem root. No plugin install or long-running service
is required for this server.

### Calls and delivery

Use `tools/list` for the request schema. The single tool `material_span` takes
a materials-relative PDF path in `material` with explicit `pages` (for example
`pdf pp. 2-3`), or `unit` and `route` with optional pages. Optional
`file_sha256` pins one file. `compact` defaults to true. There is no shell,
layout, session or write parameter. The server starts a direct, read-only
`material-span --extract` child without the chat shell marker.
With `picture` and one `FILE:PAGE` in `place` (2026-12-25) the answer is that page as
one MCP image item. It delivers no text, so it proves no quote. The box stays closed:
no program starts, macOS draws the page inside Python
([page_drawing.py](../../tools/learning_os/store/materials/page_drawing.py)).
The study broker retains its own rewriting and reading memory.

For `--response-format evidence-v1`, decode the JSON in MCP `content[0].text`
against [research-evidence-v1](../schema/research-evidence-v1.schema.json).
A completed call has `isError=false`. Its result preserves the full or compact
Core span, including identity, selected pages, unreadable and partial delivery,
cache disclosures and citation links. Check these fields before quoting.
Completion alone does not establish readable text. Failed and cancelled calls
have `isError=true`, a typed failure and a bounded machine reason or null.
They expose no child stderr, request echo, counters or cleanup internals.
Protocol errors (including duplicate live IDs and pending overflow) and
impossible envelopes use JSON-RPC errors.

Up to 64 calls may be pending, including eight running in this server.
The 30-second deadline includes queue time. Cleanup uncertainty stops further
admission until a fresh server starts. EOF and termination cancel outstanding
work with a shared 10-second shutdown budget. A blocked stdout deadline closes
the connection with an error. Reconnect on a fresh turn and check missing
evidence before retrying. No delivery is guaranteed across transport loss.

### Verification

Run the focused `test_research_executor.py`, `test_research_tool_server.py`,
`test_research_confinement.py` and `test_obsidian_chat_sessions.py` files in
`tests/`. Seatbelt effects require an unsandboxed macOS host. Linux checks
portable behavior only. Keep `tests/mre/` as historical experiment evidence,
outside the runtime and default pytest collection. Do not run paid trials as
a development gate. Verify adoption separately on a fresh vault copy with an
ordinary question, at least one managed tool call and no native span command.

Amended by [ADR-035](ADR-035-one-page-text-and-page-cards-2027-01-01.md) for private readings of page pictures in study chat.

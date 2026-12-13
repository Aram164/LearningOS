# Phase A macOS chat acceptance needs a compatible confinement boundary

Phase A chat remains blocked before deployment. The controller must keep its read-only policy, prevent external application actions and retain useful academic reads on first and resumed turns. See `tools/learning_os/adapters/obsidian_chat_provider.py` on Core `def3625b000307f9a38252d257a1f570ddfdf75b`. The provider was unchanged by local launcher work.

On macOS arm64 with Codex CLI 0.177.4, compare a harmless `/usr/bin/true` in a disposable workspace under the native read-only profile, an outer Seatbelt policy alone, then the nested combination. The first two returned 0. The combination exited 71 with `sandbox_apply: Operation not permitted`, even with a permissive outer control. A named profile blocked an explicit synthetic file read and direct write but failed an external application denial check. Synthetic file hashes stayed unchanged. No model turn or canonical write was involved in this check. These observations apply to the tested configuration only.

Keep release acceptance blocked. Check for supported platform controls that pass both the no-op and denial checks before attempting further model tests. Require isolated evidence for direct and indirect refusal, network and web restrictions, and successful grounding and PDF extraction on first and resumed turns. Preserve the existing read-only configuration and receipt checks.

Tracked in [LearningOS #112](https://github.com/Aram164/LearningOS/issues/112).

# Managed research comparison

This local experiment compares the opt-in evidence-v1 response with native polling on synthetic pages. Legacy responses and the default worker limit remain unchanged. The runner is manual. No pytest job starts a benchmark or a paid model.

Use the existing macOS worktree on branch `experiment/mre-evidence-2026-12-17`. It relies on the retained scripts, sealed protocol and historical traces under `~/Desktop/semestercontext/outputs/2026-12-16-managed-research-executor`. Keep that directory private. See its `MRE-REMEDIATION-PLAN.md` for the decision rules. The two checkouts, Python 3.14.4 and Codex CLI 0.177.4 are checked before profiling. A portable checkout alone is insufficient.

## Offline checks

Run in macOS Terminal with working Seatbelt, loopback and process inspection. The final command runs all confinement probes. Rerun this block only before starting profiles. A fresh gate file after profiling invalidates the run.

```bash
(
set -eu
cd /private/tmp/los-mre-2026-12-16/repository
py="$PWD/.venv/bin/python"
"$py" -B tests/mre/verify_mre_repair.py --historical
"$py" -B tests/mre/replay_mre_repair.py --check
"$py" -B tests/mre/verify_mre_repair.py --self-test
"$py" -B tests/mre/verify_runner.py
"$py" -B tests/mre/run_mre_repair.py --focused
)
```

## Local benchmark

Only run after approving the local CPU and memory load. The direct MCP measurements use up to 24 active workers. Freeze once after all scheduled measurements pass. This prepares the private B answers and seals both prompts and inputs.

```bash
(
set -eu
cd /private/tmp/los-mre-2026-12-16/repository
py="$PWD/.venv/bin/python"
"$py" -B tests/mre/run_mre_repair.py --profile-caps 8 16 24
"$py" -B tests/mre/run_mre_repair.py --freeze
)
```

## Live comparison

The following command spends Codex credits. It requires separate approval. It launches up to four sessions, with up to 52 native children. Each started attempt is retained. Resuming verifies completed attempts and never submits a started attempt again. An interrupted or unsafe trial blocks further launches. A failed managed answer on A stops the comparison after the safe A comparator.

```bash
cd /private/tmp/los-mre-2026-12-16/repository && .venv/bin/python -B tests/mre/run_mre_repair.py --live --resume
```

After freezing, the following offline command rebuilds the decision and results from retained attempts, including partial runs.

```bash
cd /private/tmp/los-mre-2026-12-16/repository && .venv/bin/python -B tests/mre/verify_mre_repair.py --final
```

Review `raw/mre-repair/checks/`, `MRE-REPAIR-RESULTS.json` and `MRE-REPAIR-DECISION.md` in the output directory. If anything fails, keep the evidence and inspect the failing checkpoint. Never clear a trial directory to retry. Native polling handles are inferred when the provider omits individual poll events. Memory samples can miss short peaks and count shared pages more than once. No result authorizes deployment or proves recovery across restarts.

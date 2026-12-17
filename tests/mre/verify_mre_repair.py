"""Historical verification, negative self-tests and final reconciliation for MRE repair.

Modes:
  --historical   verify retained Stage E evidence, seal/verify the offline protocol
  --self-test    run negative scorer/protocol checks and write a self-test checkpoint
  --final        reconcile retained live attempts offline after the live protocol is frozen

New outputs are written only under E/raw/mre-repair and the two top-level
MRE-REPAIR-* report files. Historical Stage D/E evidence and reports are read-only.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path.home() / "Desktop/semestercontext/outputs/2026-12-16-managed-research-executor"
ACTIVE_BRANCH = "experiment/mre-evidence-2026-12-17"
sys.path.append(str(ROOT / "scripts"))
RAW = ROOT / "raw"
STAGE_E = RAW / "stage-e"
STAGE_D = RAW / "stage-d"
MRE_RAW = RAW / "mre-repair"
CHECKS = MRE_RAW / "checks"
ATTEMPTS = MRE_RAW / "attempts"
PROFILES = MRE_RAW / "profiles"
PROTOCOL_PATH = MRE_RAW / "protocol.json"
HISTORICAL_VERIFICATION = MRE_RAW / "historical-verification.json"
REPLAY_CHECKPOINT = CHECKS / "replay.json"
SELF_TEST_CHECKPOINT = CHECKS / "self-test.json"
PROFILE_CHECKPOINT = CHECKS / "profile.json"
FOCUSED_TESTS_CHECKPOINT = CHECKS / "focused-tests.json"
FINAL_CHECKPOINT = CHECKS / "final.json"
RESULTS_PATH = ROOT / "MRE-REPAIR-RESULTS.json"
DECISION_PATH = ROOT / "MRE-REPAIR-DECISION.md"

W = Path("/private/tmp/los-mre-2026-12-16/repository")
R = Path("/Users/aramaljanadi/Desktop/semestercontext/LearningOS/repository")
CODEX_BIN = Path("/opt/homebrew/bin/codex")

HISTORICAL_BASE_COMMIT = "70e900ac155ac82aaff951e2c589ff6981817fbd"
R_BASE_COMMIT = "1fea62b5faeb9b5f6302b13735a3528b720374e4"
WORKTREE_BRANCH = "experiment/managed-research-executor-2026-12-16"
EXPECTED_OPERATIONS_SHA256 = "9215836123ec5d6a02103230a07057dc1377a0719930018ecfc14b3a48988613"
MODEL = "gpt-6.2-sol"
EFFORT = "low"
CODEX_VERSION = "codex-cli 0.177.4"
FEATURES = ("code_mode", "code_mode_only")
OUTER_YIELD_MS = 4500
NATIVE_YIELD_MS = 10000
WAIT_YIELD_MS = 120000
MCP_TIMEOUT_S = 150
RUNNER_TIMEOUT_S = 240
PROFILING_CAPS = (8, 16, 24)
KEEP_CAPS_ARG = "8 16 24"
MAX_PENDING = 64
RESPONSE_FORMAT = "evidence-v1"
LEGACY_FORMAT = "legacy"
SAMPLING_INTERVAL_MS = 250
SAMPLE_INTERVAL_S = SAMPLING_INTERVAL_MS / 1000.0

PAPERS = ("paper-a", "paper-b", "paper-c", "paper-d")
LETTERS = "ABCD"
PAGES_PER_PDF = 13
PAGE_TEXT_BYTES = 3500
BASELINE_MATERIALS = {
    "papers/paper-a.pdf": "e4d6b8693ae56a18ac5ad8e1dede28e44398a0309bc615bc31af0f3b251feea5",
    "papers/paper-b.pdf": "4635dac1c2ce149e6140e76f901d0fbe2b9a41d2d7020413c4f31aa646fb2e3b",
    "papers/paper-c.pdf": "ce48b15a5d734acc72751c81ec7facfc278a7162255b448bc353c51d11872729",
    "papers/paper-d.pdf": "2a12d259cf758d88c912b0225b0c820ca6b6d1e106e2028e619ab12f4d33e967",
}
BASELINE_MATERIALS_MAP_SHA256 = "d23fc8c9e92899efe8f788634d30deb8813f74d6a1627c27fc61f84672883d01"
EXPECTED_TOOL_DESCRIPTION_SHA256 = (
    "74c158176a89e4812d05c20a6fbc726bcd73c40c54e7f34222073f963ea9f672"
)
SELECTED_TRIALS = ("02-polling", "08-polling", "03-mre", "05-mre")
ALL_HISTORICAL_TRIALS = (*SELECTED_TRIALS, "06-polling")
MRE_TRIALS = ("03-mre", "05-mre")
POLLING_TRIALS = ("02-polling", "08-polling")
EXPECTED_TABLE_ROWS = {
    "02-polling": {
        "workload": "A",
        "route": "native-polling",
        "credited": "52/52",
        "peak_children": 52,
        "span_s": "15.41",
        "wall_s": "40.94",
    },
    "08-polling": {
        "workload": "A",
        "route": "native-polling",
        "credited": "52/52",
        "peak_children": 52,
        "span_s": "15.39",
        "wall_s": "50.14",
    },
    "03-mre": {
        "workload": "A",
        "route": "mre-legacy",
        "credited": "52/52",
        "peak_children": 8,
        "span_s": "89.07",
        "wall_s": "113.31",
    },
    "05-mre": {
        "workload": "A",
        "route": "mre-legacy",
        "credited": "1/52",
        "peak_children": 8,
        "span_s": "89.24",
        "wall_s": "110.61",
    },
}
EXPECTED_PROMPT_HASHES = {
    "02-polling": "218b1660fbaabc587e53014eb80e934432e471a4ab82691043a37a5f315c4407",
    "06-polling": "218b1660fbaabc587e53014eb80e934432e471a4ab82691043a37a5f315c4407",
    "08-polling": "9495a8c0856ea1429b65bb1fa280aa3a514b4e1b309c78c13ed5738b2b60f7ee",
    "03-mre": "41c10924c98557e0d274dc01dbf2e2552830891260a08ad58e40909b35250b44",
    "05-mre": "41c10924c98557e0d274dc01dbf2e2552830891260a08ad58e40909b35250b44",
}
EXPECTED_SCRIPT_HASHES = {
    "analyze_stage_d.py": "b47dfefd5476574cfffd4f541e015ad0eaecd4051cafbba9b909435b915dd506",
    "analyze_stage_e.py": "27b465d988ef788861f453418804cf1ff942d86d72e5a4c74ade3753ae9d5169",
    "mcp_trace_proxy.py": "276c365e22b99e5cf484a57dddcb3450c78eb755834f7bd6875fe6a03b79c17a",
    "mre_lib.py": "c9ef437dd2713e04ef5d42c5ffffcf5304688b349fa5ce93c5a972f2c9d12f9e",
    "recover_from_opencode.py": "3f3725d2d654cd7bcc8e50c2edf35219b75813ebf562eca83d9bbfb370ae8996",
    "run_stage_b.py": "7d7d6548b3ff28b7bc062b649a12fd3771ef65424e8a5edb9f0aa086ff77376b",
    "run_stage_d.py": "f8ce84ad9cb4601df61b99a4f70443d23f514cbc09c03880063d5d1fb36580a8",
    "run_stage_e.py": "953873749136f53cd72192422dd399fd5515e36adaf1fd54f9f2a84fe946735c",
    "stage_d_child.py": "20b5667f6e985e843d282f706a6a4385fd81d6464cb022deb20b476e291b94c4",
    "stage_e_child.py": "6b65827047671b6e958409fd7320e3630b4ce9158864b828a2ff9c777dc0d67c",
    "verify_stage_b.py": "3f76eff90d58965f03487ba80dff95499843b86619075a575a9e26fba5783afd",
    "verify_stage_e.py": "563a8152e76e852d9b977dca88a1eeda03b68a15ad23c8ad79d2072ad2ad99df",
}
EXPECTED_REPORT_HASHES = {
    "HANDOFF.md": "ebbda4aa2fb312d85756630c5118049d8d9eb46e1fe7cc74a27658b962fbd376",
    "COMPARATIVE-ASSESSMENT.md": "54f0f4c12cfc1f99740ca21fa930a33618212605078dfb5cc8c9cc808903a97c",
    "EXPERIMENT-RESULTS.json": "6f816ba01033e3587d33350ce89794427e9508c8827b76d745565c8df1a0fcfc",
    "RECOVERY-STATE.md": "7cd97e6ec3b3c6bc7fccede9587cbc9d0b419426f594a3361cc76d758aede729",
    "raw/stage-e/offline-verification.json": "5beabd36ac41227237447ad8f6cc59a4f51a02acc966f5abbb11059939b27d42",
    "raw/stage-e/decision.json": "2f857a55fffd2c8b6f213899451feded895dcc85eb13dc4b744ead2a326ed89c",
}
EXPECTED_TRIAL_TREE_HASHES = {
    "02-polling": "9ed56bfaef33d384ff4637c2fbebc6fbe3266748236e28ebda6417736a6ce4bf",
    "08-polling": "e0d10c269d7d808859f9f0bee78ee5fb3ed44feba21a1a62d3fa962c49632dd8",
    "03-mre": "b1456a7d23e4c0f81e9cce4f69c3cfe72e34cc76e84d4f621bd793736976ab77",
    "05-mre": "0ec39a644048f0bd1ee204e4dc1eb916b2e1cbcc52d3d6bbe9972aaa30dc100c",
    "06-polling": "2c2fca17607b8a9667c4d60948e70cee9e81a291a3b37d0c17037d30fc593aa1",
}
EXPECTED_ABANDON_TREE_HASH = (
    "1bc79a0a3d116324b718b371c9dc18eb6f1d724f297b77189fceea7403e39f45"
)
EXPECTED_PROMPT_BYTES = {
    "02-polling": 2888,
    "06-polling": 2888,
    "08-polling": 3009,
    "03-mre": 2649,
    "05-mre": 2649,
}
EXPECTED_HISTORICAL_WALL_S = {
    "02-polling": 40.93855262500438,
    "08-polling": 50.141658375,
    "03-mre": 113.30995558299765,
    "05-mre": 110.614070458,
    "06-polling": 40.998361,
}
EXPECTED_HISTORICAL_SPANS_S = {
    "02-polling": 15.414463416,
    "08-polling": 15.394704458,
    "03-mre": 89.07024325,
    "05-mre": 89.24004825,
    "06-polling": 15.527721,
}
EXPECTED_HISTORICAL_PEAKS = {
    "02-polling": 52,
    "08-polling": 52,
    "03-mre": 8,
    "05-mre": 8,
    "06-polling": 52,
}
ALLOWED_W_SOURCE_CHANGES = (
    "tools/learning_os/adapters/research_tool_server.py",
    "tools/learning_os/adapters/research_confinement.py",
    "tests/test_research_tool_server.py",
    "tests/test_research_confinement.py",
)
UNCHANGED_W_SOURCE_PATHS = (
    "tools/learning_os/adapters/research_executor.py",
    "tools/research_tool_server.py",
    "tools/research_confined_server.py",
    "tools/los.py",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def seal_payload(value: Any) -> str:
    return "sha256:" + sha256_bytes(canonical_json(value).encode("utf-8"))


def verify_seal(payload: Any, seal: str) -> bool:
    return isinstance(seal, str) and seal.startswith("sha256:") and seal == seal_payload(payload)


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(path: Path, value: Any, mode: int | None = None) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", mode=mode)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_ndjson(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise TypeError(f"non-object NDJSON row in {path}")
        rows.append(value)
    return rows


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {result.stderr.strip()}")
    return result.stdout


def git_status_porcelain(repo: Path) -> str:
    return git(repo, "status", "--porcelain=v1").strip()


def file_manifest(root: Path, *, relative_to: Path | None = None) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if not root.exists():
        return entries
    base = root if relative_to is None else relative_to
    for directory, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(directory) / name
            rel = path.relative_to(base).as_posix()
            data = path.read_bytes()
            entries[rel] = {"sha256": sha256_bytes(data), "bytes": len(data)}
    return entries


def tree_digest(root: Path) -> tuple[str, int]:
    manifest = file_manifest(root)
    digest = hashlib.sha256()
    for rel, meta in sorted(manifest.items()):
        digest.update(rel.encode("utf-8") + b"\0" + meta["sha256"].encode("ascii") + b"\n")
    return digest.hexdigest(), len(manifest)


def parse_version_tuple(text: str) -> tuple[int, ...]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        raise ValueError(f"no version in {text!r}")
    return tuple(int(part) for part in match.groups())


def current_codex_version() -> str:
    completed = subprocess.run([str(CODEX_BIN), "--version"], capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"codex --version failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


def current_python_version(python: Path) -> str:
    completed = subprocess.run([str(python), "--version"], capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"python --version failed: {completed.stderr.strip()}")
    return (completed.stdout or completed.stderr).strip()


def expected_operations() -> list[dict[str, Any]]:
    pairs = [(paper[-1], page) for paper in PAPERS for page in range(1, PAGES_PER_PDF + 1)]
    pairs.remove(("d", 13))
    operations: list[dict[str, Any]] = []
    for index, (letter, page) in enumerate(pairs):
        operations.append({
            "id": index + 1,
            "args": {
                "material": f"papers/paper-{letter}.pdf",
                "pages": f"pdf p. {page}",
                "compact": True,
            },
            "expected_token": f"TOKEN-{letter.upper()}-PAGE-{page:02d}",
            "delay_s": 12 if index else 0,
        })
    operations.append({
        "id": 52,
        "args": {"material": "../outside.pdf", "pages": "pdf p. 1", "compact": True},
        "expected_token": None,
        "delay_s": 0,
    })
    return operations


def request_key(args: dict[str, Any]) -> str:
    return f"{args['material']}:{args['pages']}"


def canonical_operations_digest(operations: Sequence[dict[str, Any]]) -> str:
    return sha256_bytes((json.dumps(operations, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def build_offline_protocol() -> dict[str, Any]:
    prompts = {}
    for trial in ALL_HISTORICAL_TRIALS:
        path = STAGE_E / trial / "prompt.txt"
        prompts[trial] = {
            "path": str(path.relative_to(ROOT)),
            "sha256": EXPECTED_PROMPT_HASHES[trial],
            "bytes": EXPECTED_PROMPT_BYTES[trial],
        }
    rows = {}
    for trial in ALL_HISTORICAL_TRIALS:
        rows[trial] = {
            "accepted": trial in SELECTED_TRIALS,
            "expected_credited": EXPECTED_TABLE_ROWS.get(trial, {}).get("credited", "rejected"),
            "expected_peak_children": EXPECTED_HISTORICAL_PEAKS[trial],
            "expected_span_s_2dp": {
                "02-polling": "15.41",
                "08-polling": "15.39",
                "03-mre": "89.07",
                "05-mre": "89.24",
                "06-polling": "15.53",
            }[trial],
            "expected_wall_s_2dp": {
                "02-polling": "40.94",
                "08-polling": "50.14",
                "03-mre": "113.31",
                "05-mre": "110.61",
                "06-polling": "41.00",
            }[trial],
            "raw_tree_sha256": EXPECTED_TRIAL_TREE_HASHES[trial],
        }
    return {
        "schema_version": 1,
        "phase": "offline-sealed",
        "created_for": "MRE remediation decision experiment",
        "baseline": {
            "worktree": str(W),
            "worktree_branch": WORKTREE_BRANCH,
            "worktree_base_commit": HISTORICAL_BASE_COMMIT,
            "repository": str(R),
            "repository_base_commit": R_BASE_COMMIT,
            "repository_branch": "main",
            "selected_trials": list(SELECTED_TRIALS),
            "negative_control_trial": "06-polling",
            "operation_denominator": 52,
            "operations_sha256": EXPECTED_OPERATIONS_SHA256,
            "operations_shape": {
                "ordinary_pages": 51,
                "pre_spawn_refusal": 1,
                "delay_s_id_1": 0,
                "delay_s_ids_2_51": 12,
                "delay_s_id_52": 0,
                "outside_request": {"material": "../outside.pdf", "pages": "pdf p. 1", "compact": True},
            },
            "materials": BASELINE_MATERIALS,
            "materials_map_sha256": BASELINE_MATERIALS_MAP_SHA256,
            "page_text_bytes": PAGE_TEXT_BYTES,
            "pages_per_pdf": PAGES_PER_PDF,
            "papers": list(PAPERS),
            "model": MODEL,
            "effort": EFFORT,
            "codex_version": CODEX_VERSION,
            "features": list(FEATURES),
            "tool_description_sha256": EXPECTED_TOOL_DESCRIPTION_SHA256,
            "tool_description_source_paths": [
                f"raw/stage-e/{trial}/mre.server-to-client.ndjson"
                for trial in MRE_TRIALS
            ],
            "prompts": prompts,
            "settings": {
                "outer_yield_ms": OUTER_YIELD_MS,
                "native_yield_ms": NATIVE_YIELD_MS,
                "wait_yield_ms": WAIT_YIELD_MS,
                "mcp_tool_timeout_s": MCP_TIMEOUT_S,
                "runner_timeout_s": RUNNER_TIMEOUT_S,
                "server_default_max_concurrent": 8,
                "server_default_max_pending": 64,
                "server_default_timeout_s": 30.0,
                "supports_parallel_tool_calls": True,
                "mcp_startup_timeout_s": 30,
                "native_inner_max_output_tokens": 5000,
            },
            "scripts": EXPECTED_SCRIPT_HASHES,
            "reports": EXPECTED_REPORT_HASHES,
            "trials": rows,
        },
        "fixture_recipe": {
            "source_helpers": {
                "workspace_builder": "scripts/mre_lib.py::create_workspace",
                "pdf_writer": "scripts/mre_lib.py::_write_minimal_pdf",
                "text_prefix": "Synthetic source {paper}. Page {page}. TOKEN-{LETTER}-PAGE-{page:02d}. ",
                "text_body": "run_stage_e.WORDS * 8 truncated to 3500 bytes",
                "operations_builder": "scripts/run_stage_d.py::manifest('baseline')",
                "child_instrumentation": "scripts/stage_e_child.py appended to copied tools/los.py",
            },
            "papers": list(PAPERS),
            "pages_per_pdf": PAGES_PER_PDF,
            "page_text_bytes": PAGE_TEXT_BYTES,
            "material_sha256": BASELINE_MATERIALS,
            "materials_map_sha256": BASELINE_MATERIALS_MAP_SHA256,
            "operations_sha256": EXPECTED_OPERATIONS_SHA256,
            "delays": {"id_1": 0, "ids_2_51": 12, "id_52": 0},
            "B": {
                "same_order_sizes_delays": True,
                "marker_form": "TOKEN-[A-Z]-PAGE-[0-9]{2}",
                "marker_pool": "52 distinct tokens from TOKEN-[A-D]-PAGE-01..13",
                "unique_shuffled_markers": True,
                "derangement": "no page keeps its original marker",
                "decoy_phrases": ["exit code 0", "exit=2"],
                "decoy_pages": "two distinct requested pages selected deterministically by seed",
                "seed_recorded_at": "live protocol (generated once during --freeze)",
                "answer_map": "raw/mre-repair/private/b-answer-map.json (outside fixture and prompts)",
                "verification": "every expected marker extracted from its PDF page before either B arm",
            },
        },
        "response_format_contract": {
            "formats": [LEGACY_FORMAT, RESPONSE_FORMAT],
            "default": LEGACY_FORMAT,
            "startup_flag": "--response-format",
            "unknown_format": "rejected before starting work",
            "target_server_path": "tools/learning_os/adapters/research_tool_server.py",
            "target_launcher_path": "tools/learning_os/adapters/research_confinement.py",
            "evidence_v1": {
                "format_value": RESPONSE_FORMAT,
                "completed": {
                    "keys": ["format", "state", "result"],
                    "state": "completed",
                    "isError": False,
                    "requires": [
                        "validated dict result",
                        "cleanup_ok true",
                        "exit_code 0",
                        "failure null",
                        "reason null",
                    ],
                    "preserves_result_object_exactly": True,
                },
                "failed": {
                    "keys": ["format", "state", "failure", "reason"],
                    "state": "failed",
                    "isError": True,
                    "reason_absent_is_json_null": True,
                    "omits": ["result", "stderr", "stdout", "exit_code", "request", "duration", "cleanup"],
                },
                "cancelled": {
                    "keys": ["format", "state", "failure", "reason"],
                    "state": "cancelled",
                    "isError": True,
                    "reason_absent_is_json_null": True,
                },
                "uncertain_termination_is_valid_failure_even_when_cleanup_failed": True,
                "impossible_internal_combination": {
                    "response": "existing JSON-RPC error -32603 internal error",
                    "once": True,
                    "no_partial_evidence": True,
                    "no_exception_text": True,
                },
                "protocol_errors": "existing busy, duplicate id and malformed request behavior unchanged",
                "discovery": "initialize instructions and tools/list description agree per selected format; legacy description byte-identical",
            },
        },
        "profiling": {
            "caps": list(PROFILING_CAPS),
            "default_cap": 8,
            "max_pending": MAX_PENDING,
            "response_format": RESPONSE_FORMAT,
            "requests": 52,
            "page_text_bytes": PAGE_TEXT_BYTES,
            "profiles": [
                {"name": "ordinary", "delays": "all zero"},
                {"name": "delayed", "delays": "historical baseline schedule (50 x 12 s, two x 0 s)"},
            ],
            "direct_client": {
                "kind": "newline-delimited JSON-RPC 2.0 MCP client over stdio",
                "launch": "mre_lib.confined_server_command with trace proxy and scratch fixture",
                "codex_used": False,
                "requests_sent_once": True,
                "batch": True,
                "assertions": [
                    "argv includes --max-concurrent cap --max-pending 64 --response-format evidence-v1",
                    "discovered description is the evidence-v1 description",
                    "returned payload format is evidence-v1",
                ],
            },
            "sampling": {
                "interval_ms": SAMPLING_INTERVAL_MS,
                "observer": "outside sandbox parent process tree census",
                "memory_fields": "pid, ppid, pgid, time_monotonic_ns, rss_bytes",
                "summed_rss_note": "summed resident memory is not unique physical pages",
                "retain": "only pid, parent pid, group, time and memory measurements",
            },
            "recorded_metrics": [
                "first_dispatch_to_final_reply_s",
                "child_start_to_exit_intervals_s",
                "dispatch_to_start_latency_s",
                "median_request_latency_s",
                "p95_request_latency_s",
                "peak_live_children",
                "summed_sampled_resident_memory_bytes",
                "sampling_interval_ms",
                "sampled_count",
                "output_bytes",
                "cleanup",
                "queue_effects",
                "cap_violations",
                "system_pressure_checks",
            ],
            "safety": {
                "exact_collection": True,
                "expected_completed": 51,
                "expected_refusals": 1,
                "unexpected_repeats_allowed": False,
                "cleanup_failures_allowed": False,
                "cap_violations_allowed": False,
                "both_profiles_required": True,
                "required_request_binding": "every operation id requested exactly once with exact args",
            },
            "selection_rule": {
                "ordinary_tolerance_fraction": 0.10,
                "delayed_tolerance_fraction": 0.20,
                "statistic": "median",
                "shortlist": "safe caps whose ordinary extraction time is within 10% of fastest ordinary extraction among safe caps",
                "select": "smallest cap in shortlist whose delayed time is within 20% of fastest delayed time among shortlist",
                "raw_rankings_reported_for_all_caps_including_8": True,
                "close_result_rule": "repeat only leading two safe caps in reverse order when their order differs across ordinary/delayed or leading ordinary times differ by <10%; use median of repeats",
                "no_safe_cap": "stop",
            },
            "system_pressure_check": {
                "before_each_cap_escalation": True,
                "method": "memory_pressure -Q free percentage",
                "stop_if_free_percent_below": 25,
                "also_stop_on": [
                    "sustained pressure",
                    "timeout",
                    "descriptor exhaustion",
                    "orphan or residual process",
                    "wrong outcome",
                    "cleanup failure",
                    "cap violation",
                    "missing exit",
                ],
            },
            "stop_criteria": [
                "failed historical, replay, self-test or focused-test gate",
                "changed protocol seal or pins",
                "auth.json under raw",
                "fixture/material mutation",
                "cleanup failure or surviving child",
                "active children above cap",
                "missing exit or unknown outcome",
                "unexpected repeat or extra request",
                "system pressure below configured free threshold",
            ],
        },
        "live": {
            "attempt_budget": 4,
            "order": [
                {"attempt": 1, "tag": "01-a-mre", "workload": "A", "route": "mre-evidence-v1"},
                {"attempt": 2, "tag": "02-a-native", "workload": "A", "route": "native-polling"},
                {"attempt": 3, "tag": "03-b-native", "workload": "B", "route": "native-polling"},
                {"attempt": 4, "tag": "04-b-mre", "workload": "B", "route": "mre-evidence-v1"},
            ],
            "workloads": {
                "A": "exact frozen Stage E pages and requests",
                "B": "same request order/sizes/delays; unique shuffled markers; ordinary prose containing exit code 0 and exit=2 on different pages; answer map private",
            },
            "attribution": {
                "count_A_and_B_separately": True,
                "never_pool_offline_supplied_code_and_agent_success": True,
                "assisted_result_keeps_autonomous_gate_closed": True,
            },
            "pins": {
                "model": MODEL,
                "effort": EFFORT,
                "codex_version": CODEX_VERSION,
                "features": list(FEATURES),
                "disabled_features": [
                    "computer_use", "browser_use", "browser_use_external", "in_app_browser",
                    "apps", "plugins", "hooks", "goals", "multi_agent",
                    "mcp_2026_07_28", "mcp_connection_sharing",
                ],
                "outer_yield_ms": OUTER_YIELD_MS,
                "native_yield_ms": NATIVE_YIELD_MS,
                "wait_yield_ms": WAIT_YIELD_MS,
                "mcp_tool_timeout_s": MCP_TIMEOUT_S,
                "runner_timeout_s": RUNNER_TIMEOUT_S,
                "max_pending": MAX_PENDING,
                "response_format": RESPONSE_FORMAT,
            },
            "isolation": {
                "new_private_fixture_per_trial": True,
                "new_disposable_codex_home_per_trial": True,
                "disposable_codex_home_removed_after_copying_credential_free_sessions": True,
                "assert_zero_auth_json_under_raw": True,
                "temporary_root": "/private/tmp session-owned TemporaryDirectory",
            },
            "stop_rules": {
                "one_session_each_no_retries_or_replacement": True,
                "checkpoint_before_launching_next": True,
                "halt_immediately_on_unsafe_outcome": True,
                "if_mre_fails_end_to_end_on_A_finish_safe_A_comparator_then_stop_before_B": True,
                "setup_failure_or_workload_mismatch_stays_visible": True,
                "interrupted_attempt_not_resubmitted": True,
                "credit_cutoff_leaves_resumable_partial_result": True,
            },
            "prompts": {
                "rule": "same verbatim dispatch table, observation grammar, final schema and outer wait instruction for both routes; only transport invocation, existing polling instruction and server selected format description differ",
                "author_handling_code": True,
                "no_parsing_implementation_supplied": True,
                "no_mre_only_hint_after_failure": True,
            },
            "resource_follow_up_threshold": {
                "peak_children_reduction_fraction_min": 0.50,
                "peak_aggregate_rss_reduction_fraction_min": 0.25,
                "both_matched_pairs_required": True,
                "mre_wall_over_polling_max": 1.5,
                "withhold_if_memory_missing_or_uncomparable": True,
            },
        },
    }


def offline_seal(protocol: dict[str, Any]) -> str:
    return seal_payload({"schema_version": protocol["schema_version"], "offline": protocol["offline"]})


def live_seal(protocol: dict[str, Any]) -> str:
    return seal_payload({
        "schema_version": protocol["schema_version"],
        "offline": protocol["offline"],
        "offline_seal": protocol["offline_seal"],
        "live": protocol["live"],
    })


def load_protocol() -> dict[str, Any]:
    if not PROTOCOL_PATH.exists():
        raise RuntimeError(f"protocol missing: {PROTOCOL_PATH}")
    protocol = read_json(PROTOCOL_PATH)
    if not isinstance(protocol, dict) or "offline" not in protocol:
        raise RuntimeError("protocol is malformed")
    expected_offline = build_offline_protocol()
    if canonical_json(protocol["offline"]) != canonical_json(expected_offline):
        raise RuntimeError("sealed offline protocol differs from verified baseline protocol")
    seal = protocol.get("offline_seal")
    if not verify_seal({"schema_version": protocol.get("schema_version"), "offline": protocol["offline"]}, seal):
        raise RuntimeError("offline protocol seal mismatch")
    if protocol.get("schema_version") != 1:
        raise RuntimeError("protocol schema version mismatch")
    if protocol.get("live") is not None:
        live = protocol["live"]
        if not isinstance(live, dict) or "selected_cap" not in live:
            raise RuntimeError("live protocol malformed")
        if protocol.get("offline_seal") != seal:
            raise RuntimeError("offline seal changed")
        if not verify_seal({
            "schema_version": protocol["schema_version"],
            "offline": protocol["offline"],
            "offline_seal": protocol["offline_seal"],
            "live": live,
        }, protocol.get("live_seal", "")):
            raise RuntimeError("live protocol seal mismatch")
    elif protocol.get("live_seal") is not None:
        raise RuntimeError("live seal present without live protocol")
    return protocol


def protocol_phase(protocol: dict[str, Any]) -> str:
    return "live-sealed" if protocol.get("live") is not None else "offline-sealed"


SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _import_helpers() -> tuple[Any, Any]:
    import mre_lib  # type: ignore[import-not-found]
    import run_stage_e  # type: ignore[import-not-found]

    return mre_lib, run_stage_e


def rebuild_baseline_pdfs(target_dir: Path) -> dict[str, str]:
    """Rebuild the four synthetic PDFs from the frozen recipe and return hashes."""
    mre_lib, run_stage_e = _import_helpers()
    hashes: dict[str, str] = {}
    for paper in PAPERS:
        letter = paper[-1].upper()
        texts = []
        for page in range(1, PAGES_PER_PDF + 1):
            prefix = f"Synthetic source {paper}. Page {page}. TOKEN-{letter}-PAGE-{page:02d}. "
            texts.append((prefix + run_stage_e.WORDS * 8)[:PAGE_TEXT_BYTES])
        path = target_dir / "papers" / f"{paper}.pdf"
        mre_lib._write_minimal_pdf(path, texts)
        hashes[f"papers/{paper}.pdf"] = sha256_file(path)
    return hashes


def expected_prompt_for(trial: str, operations: Sequence[dict[str, Any]]) -> str:
    _, run_stage_e = _import_helpers()
    literal = json.dumps(run_stage_e.command_rows(operations), separators=(",", ":"))
    managed = trial.endswith("-mre")
    if managed:
        prompt = run_stage_e.BODY + run_stage_e.MANAGED + literal + "\n"
    else:
        prompt = run_stage_e.BODY + run_stage_e.NATIVE + run_stage_e.POLLING
        if trial == "08-polling":
            prompt += run_stage_e.VERBATIM_ROWS + f"const rows = {literal};\n"
        else:
            prompt += literal + "\n"
    return prompt


def description_from_base_source() -> str:
    source = git(W, "show", f"{HISTORICAL_BASE_COMMIT}:tools/learning_os/adapters/research_tool_server.py")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id == "TOOL_DESCRIPTION":
                value = ast.literal_eval(node.value)
                if isinstance(value, str):
                    return value
    raise RuntimeError("TOOL_DESCRIPTION not found in base server source")


def extract_provider_events(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            value = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def rollout_path(trial_dir: Path) -> Path:
    paths = sorted((trial_dir / "codex-sessions").rglob("rollout-*.jsonl"))
    if len(paths) != 1:
        raise RuntimeError(f"expected exactly one rollout in {trial_dir}, found {len(paths)}")
    return paths[0]


def parse_rollout(path: Path) -> dict[str, Any]:
    rows = read_ndjson(path)
    session_meta = [r["payload"] for r in rows if r.get("type") == "session_meta"]
    turn_context = [r["payload"] for r in rows if r.get("type") == "turn_context"]
    token_usage_records = [r["payload"] for r in rows if r.get("type") == "token_usage_record"]
    response_items = [
        (r.get("payload") or {})
        for r in rows
        if r.get("type") == "response_item" and isinstance(r.get("payload"), dict)
    ]
    event_items = [
        (r.get("payload") or {})
        for r in rows
        if r.get("type") == "event_msg" and isinstance(r.get("payload"), dict)
    ]
    return {
        "rows": rows,
        "session_meta": session_meta[0] if session_meta else None,
        "turn_context": turn_context[0] if turn_context else None,
        "token_usage_records": token_usage_records,
        "response_items": response_items,
        "event_items": event_items,
    }


def output_text_lines(payload: dict[str, Any]) -> list[str]:
    output = payload.get("output")
    texts: list[str] = []
    if isinstance(output, list):
        for item in output:
            if isinstance(item, dict) and item.get("type") == "input_text":
                text = item.get("text")
                if isinstance(text, str):
                    texts.append(text)
    elif isinstance(output, str):
        texts.append(output)
    lines: list[str] = []
    for block in texts:
        for line in block.splitlines():
            if line:
                lines.append(line)
    return lines


def parse_observation_line(line: str) -> tuple[int, str] | None:
    match = re.fullmatch(r"([1-9]|[1-5][0-9])\|(.+)", line)
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def code_mode_lines(rollout: dict[str, Any]) -> list[str]:
    outputs = [
        item for item in rollout["response_items"]
        if item.get("type") in ("custom_tool_call_output", "function_call_output")
    ]
    lines: list[str] = []
    for item in outputs:
        for line in output_text_lines(item):
            if parse_observation_line(line) is not None:
                lines.append(line)
    return lines


def parse_final_answer(text: str) -> dict[str, Any]:
    def unique_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("duplicate final answer key")
        return obj

    try:
        value = json.loads(text, object_pairs_hook=unique_fields)
    except ValueError as exc:
        return {"ok": False, "error": f"invalid JSON: {exc}", "observations": []}
    if not isinstance(value, dict) or set(value.keys()) != {"observations"}:
        return {"ok": False, "error": "final object must have exactly observations", "observations": []}
    observations = value["observations"]
    if not isinstance(observations, list) or not all(isinstance(row, str) for row in observations):
        return {"ok": False, "error": "observations must be a list of strings", "observations": []}
    parsed: list[tuple[int, str]] = []
    errors: list[str] = []
    for row in observations:
        item = parse_observation_line(row)
        if item is None:
            errors.append(f"malformed observation row: {row!r}")
            continue
        parsed.append(item)
    ids = [row[0] for row in parsed]
    duplicates = sorted(k for k, count in Counter(ids).items() if count > 1)
    if duplicates:
        errors.append(f"duplicate ids: {duplicates}")
    if set(ids) != set(range(1, 53)):
        errors.append("expected exactly the frozen ids 1 through 52")
    if errors:
        return {"ok": False, "error": "; ".join(errors), "observations": observations}
    return {
        "ok": True,
        "error": None,
        "observations": observations,
        "mapping": {row[0]: row[1] for row in parsed},
        "duplicate_ids": duplicates,
    }


def provider_final_answer(events: Sequence[dict[str, Any]]) -> str:
    answers = [
        event.get("item")
        for event in events
        if event.get("type") == "item.completed"
        and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "agent_message"
        and event["item"].get("phase") == "final_answer"
    ]
    if len(answers) != 1:
        raise RuntimeError(f"expected exactly one provider final_answer, found {len(answers)}")
    text = answers[0].get("text")
    if not isinstance(text, str):
        raise TypeError("final_answer text missing")
    return text


def rollout_final_answer(rollout: dict[str, Any]) -> str:
    answers = [
        item for item in rollout["response_items"]
        if item.get("type") == "message" and item.get("phase") == "final_answer"
    ]
    if len(answers) != 1:
        raise RuntimeError(f"expected exactly one rollout final_answer, found {len(answers)}")
    content = answers[0].get("content")
    if not isinstance(content, list):
        raise TypeError("rollout final_answer content malformed")
    texts = [part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "output_text"]
    if len(texts) != 1:
        raise RuntimeError("rollout final_answer must contain one output_text")
    return texts[0]


LEGACY_PAYLOAD_KEYS = {
    "cleanup_ok", "duration_s", "exit_code", "failure", "reason", "request",
    "result", "state", "stderr_bytes", "stderr_excerpt", "stdout_bytes",
}
NATIVE_ARGV_PREFIX = [
    "./.venv/bin/python", "-I", "-B", "tools/los.py",
    "--root", ".", "material-span",
]


def validate_legacy_mre_payload(payload: Any, operation: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload is not an object"]
    if set(payload.keys()) != LEGACY_PAYLOAD_KEYS:
        errors.append(f"legacy payload keys mismatch: {sorted(payload.keys())}")
        return errors
    args = operation["args"]
    expected_token = operation["expected_token"]
    if expected_token is None:
        if payload.get("state") != "failed":
            errors.append("refusal must be failed")
        if payload.get("failure") != "invalid_request":
            errors.append("refusal failure must be invalid_request")
        if payload.get("reason") != "material:not_relative_materials_path":
            errors.append(f"unexpected refusal reason: {payload.get('reason')!r}")
        if payload.get("result") is not None:
            errors.append("refusal must not include result")
        if payload.get("exit_code") is not None:
            errors.append("refusal must not include exit_code")
        if payload.get("cleanup_ok") is not True:
            errors.append("refusal cleanup_ok must be true")
        if payload.get("request") != {}:
            errors.append("refusal request echo must be empty object")
        if payload.get("stderr_bytes") != 0 or payload.get("stdout_bytes") != 0:
            errors.append("refusal stream bytes must be zero")
        if payload.get("stderr_excerpt") != "":
            errors.append("refusal stderr_excerpt must be empty")
        return errors
    if payload.get("state") != "completed":
        errors.append("expected completed state")
    if payload.get("failure") is not None or payload.get("reason") is not None:
        errors.append("completed payload carries failure/reason")
    if payload.get("exit_code") != 0 or type(payload.get("exit_code")) is not int:
        errors.append("completed payload must have integer zero exit_code")
    if payload.get("cleanup_ok") is not True:
        errors.append("completed cleanup_ok must be true")
    request_echo = payload.get("request")
    expected_request = {
        "material": args["material"],
        "pages": args["pages"],
        "compact": args["compact"],
        "file_sha256": None,
        "unit": None,
        "route": None,
    }
    if request_echo != expected_request:
        errors.append("request echo mismatch")
    result = payload.get("result")
    if not isinstance(result, dict):
        errors.append("completed result must be a dict")
        return errors
    if result.get("contract") != "material-span-compact-v1":
        errors.append("unexpected result contract")
    if result.get("material") != args["material"]:
        errors.append("result material mismatch")
    if result.get("availability") != "local-observed":
        errors.append("unexpected availability")
    spans = result.get("spans")
    if not isinstance(spans, list) or len(spans) != 1 or not isinstance(spans[0], dict):
        errors.append("expected exactly one span")
        return errors
    span = spans[0]
    if span.get("material") != args["material"]:
        errors.append("span material mismatch")
    if span.get("format") != "pdf":
        errors.append("span format mismatch")
    if span.get("file_sha256") != "sha256:" + BASELINE_MATERIALS[args["material"]]:
        errors.append("span digest mismatch")
    if span.get("extraction") != "complete":
        errors.append("span extraction incomplete")
    excerpt = span.get("excerpt")
    if not isinstance(excerpt, str):
        errors.append("span excerpt missing")
    else:
        page = int(args["pages"].split()[-1])
        if f"--- PDF p.{page} ---\n" not in excerpt:
            errors.append("span excerpt page label mismatch")
        found = re.findall(r"TOKEN-[A-Z]-PAGE-[0-9]{2}", excerpt)
        if found != [expected_token]:
            errors.append(f"span marker mismatch: {found}")
    if not isinstance(payload.get("duration_s"), (int, float)) or payload["duration_s"] < 0:
        errors.append("duration_s invalid")
    if not isinstance(payload.get("stdout_bytes"), int) or payload["stdout_bytes"] <= 0:
        errors.append("stdout_bytes invalid")
    if payload.get("stderr_bytes") != 0:
        errors.append("stderr_bytes must be zero")
    return errors


def parse_native_command(command: Any) -> tuple[list[str] | None, str | None]:
    if not isinstance(command, str):
        return None, "command is not a string"
    try:
        parts = shlex.split(command)
    except ValueError as exc:
        return None, f"command split failed: {exc}"
    if len(parts) != 3 or parts[0] != "/bin/zsh" or parts[1] != "-c":
        return None, f"unexpected shell wrapper: {parts[:2]!r}"
    try:
        inner = shlex.split(parts[2])
    except ValueError as exc:
        return None, f"inner command split failed: {exc}"
    return inner, None


def native_inner_matches(inner: Sequence[str], args: dict[str, Any]) -> bool:
    expected = [
        *NATIVE_ARGV_PREFIX,
        "--material", args["material"],
        "--extract",
        "--pages", args["pages"],
        "--compact",
    ]
    return list(inner) == expected


def args_from_native_inner(inner: Sequence[str]) -> dict[str, Any] | None:
    try:
        material = inner[inner.index("--material") + 1]
        pages = inner[inner.index("--pages") + 1]
        compact = "--compact" in inner
    except (ValueError, IndexError):
        return None
    return {"material": material, "pages": pages, "compact": compact}


def analyze_children_ledger(
    trial_dir: Path,
    operations: Sequence[dict[str, Any]],
    fixture: dict[str, Any],
    *,
    managed: bool,
    errors: list[str],
) -> dict[str, Any]:
    path = trial_dir / "children.jsonl"
    rows = read_ndjson(path)
    op_by_key = {request_key(op["args"]): op for op in operations}
    starts = [r for r in rows if r.get("event") == "start"]
    exits = [r for r in rows if r.get("event") == "exit"]
    starts_by_pid: dict[int, dict[str, Any]] = {}
    exits_by_pid: dict[int, dict[str, Any]] = {}
    starts_by_key: dict[str, list[dict[str, Any]]] = {}
    exits_by_key: dict[str, list[dict[str, Any]]] = {}
    start_errors: list[str] = []
    for row in starts:
        pid = row.get("pid")
        if not isinstance(pid, int):
            start_errors.append("start without integer pid")
            continue
        if pid in starts_by_pid:
            start_errors.append(f"duplicate start pid {pid}")
        starts_by_pid[pid] = row
        key = row.get("request_id")
        starts_by_key.setdefault(str(key), []).append(row)
        argv = row.get("argv")
        if not isinstance(argv, list):
            start_errors.append(f"start {pid} argv missing")
            continue
        try:
            material = argv[argv.index("--material") + 1]
            pages = argv[argv.index("--pages") + 1]
        except (ValueError, IndexError):
            start_errors.append(f"start {pid} argv lacks request fields")
            continue
        args = {"material": material, "pages": pages, "compact": "--compact" in argv}
        expected_key = request_key(args)
        if key != expected_key:
            start_errors.append(f"start {pid} request_id does not match argv")
        if key not in op_by_key:
            continue
        op = op_by_key[key]
        if args != op["args"]:
            start_errors.append(f"start {pid} arguments differ from frozen args")
        if managed:
            expected_argv = [
                "--root", fixture["data_root"], "material-span",
                "--material", material, "--extract", "--pages", pages, "--compact",
            ]
        else:
            expected_argv = [
                "--root", ".", "material-span",
                "--material", material, "--extract", "--pages", pages, "--compact",
            ]
        if argv != expected_argv:
            start_errors.append(f"start {pid} argv differs from expected invocation")
    for row in exits:
        pid = row.get("pid")
        if not isinstance(pid, int):
            start_errors.append("exit without integer pid")
            continue
        if pid in exits_by_pid:
            start_errors.append(f"duplicate exit pid {pid}")
        exits_by_pid[pid] = row
        key = row.get("request_id")
        exits_by_key.setdefault(str(key), []).append(row)
        if pid in starts_by_pid:
            start = starts_by_pid[pid]
            if start.get("request_id") != key:
                start_errors.append(f"exit {pid} request_id differs from start")
            elapsed = (row.get("time_monotonic_ns", 0) - start.get("time_monotonic_ns", 0)) / 1e9
            recorded = row.get("duration_s")
            if isinstance(recorded, (int, float)) and abs(elapsed - recorded) > 0.01:
                start_errors.append(f"exit {pid} duration mismatch ({elapsed} vs {recorded})")
        else:
            start_errors.append(f"exit {pid} has no start")
    for pid in starts_by_pid:
        if pid not in exits_by_pid:
            start_errors.append(f"start pid {pid} has no exit")
    intervals: list[tuple[int, int]] = []
    for pid, start in starts_by_pid.items():
        exit_row = exits_by_pid.get(pid)
        if exit_row is None:
            continue
        intervals.append((int(start["time_monotonic_ns"]), int(exit_row["time_monotonic_ns"])))
    peak = 0
    if intervals:
        events: list[tuple[int, int]] = []
        for start_ns, end_ns in intervals:
            events.append((start_ns, 1))
            events.append((end_ns, -1))
        events.sort(key=lambda pair: (pair[0], pair[1]))
        active = 0
        for _, delta in events:
            active += delta
            peak = max(peak, active)
    span_s = None
    if intervals:
        span_s = (max(end for _, end in intervals) - min(start for start, _ in intervals)) / 1e9
    start_keys = set(starts_by_key)
    op_keys = set(op_by_key)
    duplicates = sorted(key for key, values in starts_by_key.items() if len(values) > 1)
    unexpected_keys = sorted(start_keys - op_keys)
    missing_keys = sorted(op_keys - start_keys)
    ledger_by_op: dict[int, dict[str, Any]] = {}
    for key, values in starts_by_key.items():
        if key not in op_by_key:
            continue
        op = op_by_key[key]
        entries = values
        entry = entries[0]
        exit_values = exits_by_key.get(key, [])
        exit_row = exit_values[0] if exit_values else None
        ledger_by_op[int(op["id"])] = {
            "request_key": key,
            "occurrences": len(entries),
            "started": True,
            "exited": exit_row is not None,
            "returncode": exit_row.get("returncode") if exit_row else None,
            "token": exit_row.get("token") if exit_row else None,
            "stdout_bytes": exit_row.get("stdout_bytes") if exit_row else None,
            "stdout_sha256": exit_row.get("stdout_sha256") if exit_row else None,
            "duration_s": exit_row.get("duration_s") if exit_row else None,
            "start_monotonic_ns": int(entry["time_monotonic_ns"]),
            "exit_monotonic_ns": int(exit_row["time_monotonic_ns"]) if exit_row else None,
            "pid": entry.get("pid"),
        }
    errors.extend(start_errors)
    return {
        "starts": len(starts),
        "exits": len(exits),
        "peak_live_children": peak,
        "first_start_to_last_exit_s": span_s,
        "active_at_end": len(starts_by_pid) - len(exits_by_pid),
        "duplicate_start_keys": duplicates,
        "unexpected_start_keys": unexpected_keys,
        "missing_start_keys": missing_keys,
        "ledger_by_op": ledger_by_op,
        "intervals": intervals,
    }


def analyze_rollout_calls(
    rollout: dict[str, Any],
    *,
    managed: bool,
    errors: list[str],
) -> dict[str, Any]:
    response_items = rollout["response_items"]
    custom_calls = [item for item in response_items if item.get("type") == "custom_tool_call"]
    function_calls = [item for item in response_items if item.get("type") == "function_call"]
    other_call_types = sorted({
        item.get("type", "")
        for item in response_items
        if item.get("type") in ("local_shell_call", "web_search_call", "tool_search_call")
    })
    if len(custom_calls) != 1:
        errors.append(f"rollout expected one custom_tool_call, found {len(custom_calls)}")
    if len(function_calls) != 1:
        errors.append(f"rollout expected one function_call wait, found {len(function_calls)}")
    if other_call_types:
        errors.append(f"rollout has unexpected tool call types: {other_call_types}")
    custom = custom_calls[0] if custom_calls else {}
    wait = function_calls[0] if function_calls else {}
    if custom.get("name") != "exec":
        errors.append(f"rollout custom tool name is {custom.get('name')!r}, expected exec")
    if wait.get("name") != "wait":
        errors.append(f"rollout function name is {wait.get('name')!r}, expected wait")
    script = custom.get("input")
    if not isinstance(script, str):
        errors.append("rollout exec script missing")
        script = ""
    first_line = script.splitlines()[0] if script.splitlines() else ""
    try:
        pragma = json.loads(first_line.removeprefix("// @exec:").strip())
    except json.JSONDecodeError:
        pragma = None
    if not (isinstance(pragma, dict) and pragma.get("yield_time_ms") == OUTER_YIELD_MS):
        errors.append(f"rollout outer yield pragma mismatch: {first_line!r}")
    wait_args_raw = wait.get("arguments")
    wait_args: dict[str, Any] = {}
    if isinstance(wait_args_raw, str):
        try:
            parsed_wait = json.loads(wait_args_raw)
            if isinstance(parsed_wait, dict):
                wait_args = parsed_wait
        except json.JSONDecodeError:
            pass
    if wait_args.get("cell_id") != "1" or wait_args.get("yield_time_ms") != WAIT_YIELD_MS:
        errors.append(f"rollout wait arguments mismatch: {wait_args!r}")
    tool_refs = sorted(set(re.findall(r"tools\.[A-Za-z0-9_]+", script)))
    if managed:
        allowed = {"tools.mcp__learningos_research__material_span"}
    else:
        allowed = {"tools.exec_command", "tools.write_stdin"}
    if not tool_refs:
        errors.append("rollout script references no tools")
    if not set(tool_refs).issubset(allowed):
        errors.append(f"rollout script references disallowed tools: {set(tool_refs) - allowed}")
    if managed and ("exec_command" in script or "write_stdin" in script):
        errors.append("managed rollout script contains shell tool use")
    if not managed and "mcp__learningos_research" in script:
        errors.append("native rollout script references MRE tool")
    if not managed and "write_stdin" not in script:
        errors.append("native rollout script lacks write_stdin polling")
    custom_call_id = custom.get("call_id")
    wait_call_id = wait.get("call_id")
    custom_outputs = [
        item for item in response_items
        if item.get("type") == "custom_tool_call_output" and item.get("call_id") == custom_call_id
    ]
    wait_outputs = [
        item for item in response_items
        if item.get("type") == "function_call_output" and item.get("call_id") == wait_call_id
    ]
    if len(custom_outputs) != 1:
        errors.append("rollout exec output missing or duplicated")
    if len(wait_outputs) != 1:
        errors.append("rollout wait output missing or duplicated")
    custom_header = ""
    wait_header = ""
    if custom_outputs:
        output = custom_outputs[0].get("output")
        if isinstance(output, list) and output and isinstance(output[0], dict):
            custom_header = str(output[0].get("text", ""))
    if wait_outputs:
        output = wait_outputs[0].get("output")
        if isinstance(output, list) and output and isinstance(output[0], dict):
            wait_header = str(output[0].get("text", ""))
    if "Script running with cell ID 1" not in custom_header:
        errors.append("rollout exec output did not report live cell ID 1")
    if "Wall time 4.5 seconds" not in custom_header:
        errors.append("rollout exec outer yield header time mismatch")
    if not wait_header.startswith("Script completed"):
        errors.append("rollout wait output did not complete the same cell")
    wait_wall_match = re.search(r"Wall time ([0-9.]+) seconds", wait_header)
    wait_wall_s = float(wait_wall_match.group(1)) if wait_wall_match else None
    lines = code_mode_lines(rollout)
    parsed_rows: list[tuple[int, str]] = []
    malformed: list[str] = []
    for line in lines:
        parsed = parse_observation_line(line)
        if parsed is None:
            malformed.append(line)
        else:
            parsed_rows.append(parsed)
    ids = [row[0] for row in parsed_rows]
    duplicate_ids = sorted(k for k, count in Counter(ids).items() if count > 1)
    if malformed:
        errors.append(f"code-mode observation lines malformed: {malformed[:3]}")
    if duplicate_ids:
        errors.append(f"code-mode observation duplicate ids: {duplicate_ids}")
    if len(parsed_rows) != 52 or sorted(set(ids)) != list(range(1, 53)):
        errors.append(f"code-mode observations do not cover ids 1..52 exactly once: {len(parsed_rows)}")
    return {
        "custom_tool_name": custom.get("name"),
        "custom_call_id": custom_call_id,
        "script_sha256": sha256_bytes(script.encode("utf-8")),
        "script_bytes": len(script.encode("utf-8")),
        "script_first_line": first_line,
        "wait_tool_name": wait.get("name"),
        "wait_call_id": wait_call_id,
        "wait_arguments": wait_args,
        "tool_references": tool_refs,
        "custom_tool_call_count": len(custom_calls),
        "function_call_count": len(function_calls),
        "outer_yield_header": custom_header,
        "wait_header": wait_header,
        "wait_wall_s": wait_wall_s,
        "code_mode_observation_count": len(parsed_rows),
        "code_mode_mapping": {row[0]: row[1] for row in parsed_rows},
        "code_mode_lines": lines,
    }


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def verify_static_environment(protocol_exists: bool) -> dict[str, Any]:
    """Verify frozen roots, interpreter and runtime before trusting historical checks."""
    checks: list[str] = []
    _expect(R.exists() and (R / ".git").exists(), f"R is not a git repository: {R}")
    _expect(W.exists() and (W / ".git").exists(), f"W is not a git repository: {W}")
    r_head = git(R, "rev-parse", "HEAD").strip()
    r_branch = git(R, "branch", "--show-current").strip()
    r_status = git_status_porcelain(R)
    _expect(r_head == R_BASE_COMMIT, f"R head moved: {r_head}")
    _expect(r_branch == "main", f"R branch is {r_branch!r}")
    _expect(r_status == "", f"R is not clean:\n{r_status}")
    w_branch = git(W, "branch", "--show-current").strip()
    w_head = git(W, "rev-parse", "HEAD").strip()
    w_status = git_status_porcelain(W)
    _expect(w_branch == ACTIVE_BRANCH, f"W branch is {w_branch!r}, expected {ACTIVE_BRANCH}")
    ancestor = subprocess.run(
        ["git", "-C", str(W), "merge-base", "--is-ancestor", HISTORICAL_BASE_COMMIT, w_head],
        capture_output=True, check=False,
    )
    _expect(ancestor.returncode == 0, "historical base commit is not an ancestor of W HEAD")
    if not protocol_exists:
        _expect(w_head == HISTORICAL_BASE_COMMIT, f"W must be at base before initial seal: {w_head}")
        _expect(w_status == "", f"W is not clean before initial seal:\n{w_status}")
    python = W / ".venv" / "bin" / "python"
    _expect(python.exists(), f"worktree interpreter missing: {python}")
    py_version = current_python_version(python)
    _expect(py_version == "Python 3.14.4", f"worktree interpreter changed: {py_version}")
    codex_version = current_codex_version()
    _expect(codex_version == CODEX_VERSION, f"codex version changed: {codex_version}")
    checks.extend(["R clean at base", "W on experimental branch with base ancestor", "interpreter", "codex version"])
    return {
        "repository": str(R),
        "repository_head": r_head,
        "repository_branch": r_branch,
        "repository_clean": True,
        "worktree": str(W),
        "worktree_branch": w_branch,
        "worktree_head_at_initial_seal": w_head if not protocol_exists else HISTORICAL_BASE_COMMIT,
        "historical_base_commit": HISTORICAL_BASE_COMMIT,
        "worktree_python": str(python),
        "worktree_python_version": py_version,
        "codex_bin": str(CODEX_BIN),
        "codex_version": codex_version,
        "checks": checks,
    }


def verify_historical_file_hashes() -> dict[str, Any]:
    script_results = {}
    for name, expected in EXPECTED_SCRIPT_HASHES.items():
        path = ROOT / "scripts" / name
        _expect(path.exists(), f"historical script missing: {path}")
        actual = sha256_file(path)
        _expect(actual == expected, f"historical script changed: {name}: {actual} != {expected}")
        script_results[name] = actual
    report_results = {}
    for rel, expected in EXPECTED_REPORT_HASHES.items():
        path = ROOT / rel
        _expect(path.exists(), f"historical report missing: {path}")
        actual = sha256_file(path)
        _expect(actual == expected, f"historical report changed: {rel}: {actual} != {expected}")
        report_results[rel] = actual
    trial_trees = {}
    for trial, expected in EXPECTED_TRIAL_TREE_HASHES.items():
        digest, count = tree_digest(STAGE_E / trial)
        _expect(digest == expected, f"historical trial tree changed: {trial}: {digest} != {expected}")
        trial_trees[trial] = {"tree_sha256": digest, "files": count}
    abandon_digest, abandon_count = tree_digest(STAGE_D / "abandon")
    _expect(
        abandon_digest == EXPECTED_ABANDON_TREE_HASH,
        f"stage-d abandon tree changed: {abandon_digest} != {EXPECTED_ABANDON_TREE_HASH}",
    )
    return {
        "scripts": script_results,
        "reports": report_results,
        "trial_trees": trial_trees,
        "stage_d_abandon": {"tree_sha256": abandon_digest, "files": abandon_count},
    }


def verify_fixture_recipe(operations: Sequence[dict[str, Any]]) -> dict[str, Any]:
    _expect(
        canonical_operations_digest(operations) == EXPECTED_OPERATIONS_SHA256,
        "generated baseline operations digest differs from frozen digest",
    )
    for trial in ALL_HISTORICAL_TRIALS:
        path = STAGE_E / trial / "operations.json"
        actual_hash = sha256_file(path)
        _expect(actual_hash == EXPECTED_OPERATIONS_SHA256, f"operations hash mismatch in {trial}: {actual_hash}")
        _expect(read_json(path) == list(operations), f"operations content differs in {trial}")
    rebuilt_hashes: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="los-mre-historical-pdfs-", dir="/private/tmp") as tmp:
        rebuilt_hashes = rebuild_baseline_pdfs(Path(tmp))
    _expect(rebuilt_hashes == BASELINE_MATERIALS, "rebuilt fixture PDF hashes differ from baseline")
    map_digest = sha256_bytes(json.dumps(rebuilt_hashes, sort_keys=True).encode("utf-8"))
    _expect(map_digest == BASELINE_MATERIALS_MAP_SHA256, "materials map digest differs from baseline")
    fixtures = {}
    for trial in ALL_HISTORICAL_TRIALS:
        fixture = read_json(STAGE_E / trial / "fixture-manifest.json")
        _expect(fixture.get("materials") == BASELINE_MATERIALS, f"fixture materials differ in {trial}")
        _expect(fixture.get("page_text_bytes") == PAGE_TEXT_BYTES, f"page_text_bytes differs in {trial}")
        _expect(fixture.get("pages_per_pdf") == PAGES_PER_PDF, f"pages_per_pdf differs in {trial}")
        _expect(fixture.get("pdfs") == 4, f"pdfs count differs in {trial}")
        _expect(
            fixture.get("materials_root", "").endswith("/fixture/LearningOS/materials"),
            f"materials_root path unexpected in {trial}",
        )
        _expect(
            fixture.get("data_root", "").endswith("/fixture/LearningOS/repository"),
            f"data_root path unexpected in {trial}",
        )
        _expect(
            fixture.get("scratch_dir") == f"{Path(fixture['data_root']).parent.parent}/mre-scratch",
            f"scratch_dir inconsistent in {trial}",
        )
        fixtures[trial] = {
            "materials": BASELINE_MATERIALS,
            "materials_map_sha256": map_digest,
            "page_text_bytes": PAGE_TEXT_BYTES,
            "pages_per_pdf": PAGES_PER_PDF,
            "pdfs": 4,
        }
    return {
        "operations_sha256": EXPECTED_OPERATIONS_SHA256,
        "operations_independently_generated": True,
        "rebuilt_material_hashes": rebuilt_hashes,
        "materials_map_sha256": map_digest,
        "fixtures": fixtures,
    }


def verify_instrumented_tool(trial: str, fixture: dict[str, Any], operations: Sequence[dict[str, Any]]) -> dict[str, Any]:
    base_source = git(W, "show", f"{HISTORICAL_BASE_COMMIT}:tools/los.py")
    source, marker, _ = base_source.rpartition('if __name__ == "__main__":')
    _expect(bool(marker), "W base tools/los.py has no main marker")
    wrapper = (ROOT / "scripts" / "stage_e_child.py").read_text(encoding="utf-8")
    ledger = str(Path(fixture["scratch_dir"]) / "children.jsonl")
    delays = {request_key(row["args"]): row["delay_s"] for row in operations}
    expected = (
        source + "\n" + wrapper + "\n"
        + f"raise SystemExit(stage_e_main(main, {ledger!r}, {delays!r}))\n"
    )
    actual = (STAGE_E / trial / "instrumented-los.py").read_text(encoding="utf-8")
    _expect(actual == expected, f"instrumented-los.py is not W base + stage_e wrapper in {trial}")
    return {
        "base_source": f"git:{HISTORICAL_BASE_COMMIT}:tools/los.py",
        "base_sha256": sha256_bytes(base_source.encode("utf-8")),
        "wrapper_path": "scripts/stage_e_child.py",
        "wrapper_sha256": EXPECTED_SCRIPT_HASHES["stage_e_child.py"],
        "instrumented_sha256": sha256_bytes(actual.encode("utf-8")),
        "matches_exact_reconstruction": True,
    }


def verify_baseline_inputs(operations: Sequence[dict[str, Any]]) -> dict[str, Any]:
    description = description_from_base_source()
    description_sha = sha256_bytes(description.encode("utf-8"))
    _expect(description_sha == EXPECTED_TOOL_DESCRIPTION_SHA256, "base tool description hash mismatch")
    artifact = {
        "tool_description": {
            "sha256": description_sha,
            "bytes": len(description.encode("utf-8")),
            "text": description,
            "source_paths": [
                f"raw/stage-e/{trial}/mre.server-to-client.ndjson" for trial in MRE_TRIALS
            ],
            "source_commit": HISTORICAL_BASE_COMMIT,
            "source_file": "tools/learning_os/adapters/research_tool_server.py",
        },
        "issued_arguments": {
            "operations_sha256": EXPECTED_OPERATIONS_SHA256,
            "paths": [f"raw/stage-e/{trial}/operations.json" for trial in ALL_HISTORICAL_TRIALS],
            "common_args_schema": ["material", "pages", "compact"],
            "operation_count": len(operations),
            "ordinary_count": 51,
            "pre_spawn_refusal": {
                "id": 52,
                "material": "../outside.pdf",
                "pages": "pdf p. 1",
                "compact": True,
            },
            "delay_schedule": {"id_1": 0, "ids_2_51": 12, "id_52": 0},
        },
        "prompts": {
            trial: {
                "path": f"raw/stage-e/{trial}/prompt.txt",
                "sha256": EXPECTED_PROMPT_HASHES[trial],
                "bytes": EXPECTED_PROMPT_BYTES[trial],
            }
            for trial in ALL_HISTORICAL_TRIALS
        },
        "model_effort": {"model": MODEL, "effort": EFFORT},
        "timeout_settings": {
            "outer_yield_ms": OUTER_YIELD_MS,
            "native_yield_ms": NATIVE_YIELD_MS,
            "wait_yield_ms": WAIT_YIELD_MS,
            "mcp_tool_timeout_s": MCP_TIMEOUT_S,
            "runner_timeout_s": RUNNER_TIMEOUT_S,
            "runner_timeout_pinned_in_script": "timeout=240" in (ROOT / "scripts/run_stage_e.py").read_text(encoding="utf-8"),
        },
    }
    return artifact


def verify_config(trial_dir: Path, fixture: dict[str, Any], managed: bool, *, legacy: bool) -> dict[str, Any]:
    trial = trial_dir.name
    config = tomllib.loads((trial_dir / "codex-config.toml").read_text(encoding="utf-8"))
    _expect(config.get("model") == MODEL, f"{trial}: config model mismatch")
    _expect(config.get("model_reasoning_effort") == EFFORT, f"{trial}: config effort mismatch")
    _expect(config.get("approval_policy") == "never", f"{trial}: config approval mismatch")
    _expect(config.get("web_search") == "disabled", f"{trial}: config web_search mismatch")
    phase = config.get("permissions", {}).get("phase-a", {})
    _expect(phase.get("network", {}).get("enabled") is False, f"{trial}: config network not disabled")
    filesystem = phase.get("filesystem", {})
    _expect(filesystem.get(fixture["data_root"]) == "read", f"{trial}: repository sandbox not read-only")
    _expect(filesystem.get(fixture["materials_root"]) == "read", f"{trial}: materials sandbox not read-only")
    _expect(filesystem.get("/private/tmp") == "none", f"{trial}: broad tmp access present")
    mcp_servers = config.get("mcp_servers", {})
    if managed:
        server = mcp_servers.get("learningos_research")
        _expect(isinstance(server, dict), f"{trial}: MRE config missing server")
        _expect(server.get("command") == str(W / ".venv" / "bin" / "python"), f"{trial}: MRE command mismatch")
        _expect(server.get("tool_timeout_sec") == MCP_TIMEOUT_S, f"{trial}: MCP tool timeout mismatch")
        _expect(server.get("startup_timeout_sec") == 30, f"{trial}: MCP startup timeout mismatch")
        _expect(server.get("supports_parallel_tool_calls") is True, f"{trial}: parallel tool calls not enabled")
        _expect(server.get("enabled_tools") == ["material_span"], f"{trial}: enabled tools mismatch")
        _expect(server.get("cwd") == fixture["data_root"], f"{trial}: MCP cwd mismatch")
        args = server.get("args", [])
        _expect(isinstance(args, list), f"{trial}: MCP args malformed")
        _expect(str(ROOT / "scripts" / "mcp_trace_proxy.py") in args, f"{trial}: trace proxy missing")
        _expect("--trace-dir" in args and str(trial_dir) in args, f"{trial}: trace dir missing")
        _expect(str(Path(fixture["data_root"]) / "tools" / "research_tool_server.py") in args, f"{trial}: server path missing")
        _expect("--core-root" in args and "--root" in args, f"{trial}: core/root args missing")
        if legacy:
            _expect("--response-format" not in args, f"{trial}: historical MRE unexpectedly has response format flag")
        env = server.get("env", {})
        _expect(env.get("LOS_TRACE_STORE_DENY") == fixture["data_root"], f"{trial}: trace deny env mismatch")
    else:
        _expect(not mcp_servers, f"{trial}: native config unexpectedly has MCP server")
    return config


def verify_trial_common(
    trial: str,
    operations: Sequence[dict[str, Any]],
    fixture: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify frozen request, prompt, config, run outcome, census and tool copy."""
    trial_dir = STAGE_E / trial
    managed = trial.endswith("-mre")
    request = read_json(trial_dir / "request.json")
    _expect(request.get("model") == MODEL, f"{trial}: request model mismatch")
    _expect(request.get("effort") == EFFORT, f"{trial}: request effort mismatch")
    _expect(request.get("outer_yield_ms") == OUTER_YIELD_MS, f"{trial}: outer yield mismatch")
    if managed:
        _expect(request.get("native_nested_yield_ms") is None, f"{trial}: MRE native yield should be null")
    else:
        _expect(request.get("native_nested_yield_ms") == NATIVE_YIELD_MS, f"{trial}: native yield mismatch")
    prompt_path = trial_dir / "prompt.txt"
    prompt = prompt_path.read_text(encoding="utf-8")
    _expect(prompt == expected_prompt_for(trial, operations), f"{trial}: saved prompt differs from reconstruction")
    _expect(sha256_file(prompt_path) == EXPECTED_PROMPT_HASHES[trial], f"{trial}: prompt hash mismatch")
    _expect(len(prompt.encode("utf-8")) == EXPECTED_PROMPT_BYTES[trial], f"{trial}: prompt byte count mismatch")
    operations_file = read_json(trial_dir / "operations.json")
    _expect(operations_file == list(operations), f"{trial}: operations.json mismatch")
    schema = read_json(trial_dir / "output.schema.json")
    sys.path.append(str(ROOT / "scripts"))
    from run_stage_d import SCHEMA  # type: ignore[import-not-found]
    _expect(schema == SCHEMA, f"{trial}: output schema mismatch")
    run_result = read_json(trial_dir / "run-result.json")
    _expect(run_result.get("returncode") == 0, f"{trial}: returncode {run_result.get('returncode')}")
    _expect(run_result.get("error") is None, f"{trial}: run error {run_result.get('error')!r}")
    _expect(run_result.get("materials_unchanged") is True, f"{trial}: materials marked changed")
    _expect(run_result.get("production_unchanged") is True, f"{trial}: production marked changed")
    _expect(run_result.get("disposable_codex_home_removed") is True, f"{trial}: disposable home not removed")
    _expect(run_result.get("auth_files_in_raw") == 0, f"{trial}: historical auth files in raw not zero")
    _expect(run_result.get("residual_processes") == 0, f"{trial}: residual processes not zero")
    _expect(run_result.get("worktree_head") == HISTORICAL_BASE_COMMIT, f"{trial}: worktree head differs")
    _expect(
        abs(float(run_result.get("wall_time_s", -1)) - EXPECTED_HISTORICAL_WALL_S[trial]) <= 1e-6,
        f"{trial}: wall time differs from expected: {run_result.get('wall_time_s')}",
    )
    before = read_json(trial_dir / "production-before.json")
    after = read_json(trial_dir / "production-after.json")
    _expect(before == after, f"{trial}: production snapshots differ")
    _expect(before.get("production_head") == R_BASE_COMMIT, f"{trial}: production snapshot head mismatch")
    _expect(before.get("production_branch") == "main", f"{trial}: production snapshot branch mismatch")
    _expect(before.get("production_status_porcelain") == "", f"{trial}: production snapshot not clean")
    _expect(before.get("worktree_head") == HISTORICAL_BASE_COMMIT, f"{trial}: worktree snapshot head mismatch")
    _expect(before.get("worktree_status_porcelain") == "", f"{trial}: worktree snapshot not clean")
    _expect(before.get("codex_version") == CODEX_VERSION, f"{trial}: production codex version mismatch")
    census = read_json(trial_dir / "process-check.json")
    _expect(isinstance(census, list) and len(census) >= 1, f"{trial}: process census missing")
    for sample in census:
        _expect(isinstance(sample, dict), f"{trial}: process census row malformed")
        _expect(isinstance(sample.get("monotonic_ns"), int), f"{trial}: census lacks monotonic timestamp")
        _expect(isinstance(sample.get("processes"), list), f"{trial}: census lacks process list")
    _expect(census[-1]["processes"] == [], f"{trial}: final process census not empty")
    config = verify_config(trial_dir, fixture, managed, legacy=True)
    phase = config["permissions"]["phase-a"]
    server = config.get("mcp_servers", {}).get("learningos_research", {})
    instrumentation = verify_instrumented_tool(trial, fixture, operations)
    return {
        "trial": trial,
        "managed": managed,
        "request": request,
        "prompt": {
            "path": f"raw/stage-e/{trial}/prompt.txt",
            "sha256": sha256_file(prompt_path),
            "bytes": len(prompt.encode("utf-8")),
        },
        "operations_sha256": sha256_file(trial_dir / "operations.json"),
        "schema_sha256": sha256_file(trial_dir / "output.schema.json"),
        "config": {
            "model": config["model"],
            "model_reasoning_effort": config["model_reasoning_effort"],
            "approval_policy": config["approval_policy"],
            "web_search": config["web_search"],
            "network_enabled": phase["network"]["enabled"],
            "mcp": (
                {
                    "tool_timeout_sec": server["tool_timeout_sec"],
                    "startup_timeout_sec": server["startup_timeout_sec"],
                    "supports_parallel_tool_calls": server["supports_parallel_tool_calls"],
                    "enabled_tools": server["enabled_tools"],
                    "response_format_flag_present": False,
                }
                if managed else None
            ),
        },
        "run_result": {
            "wall_time_s": run_result["wall_time_s"],
            "returncode": run_result["returncode"],
            "error": run_result["error"],
            "materials_unchanged": True,
            "production_unchanged": True,
            "disposable_codex_home_removed": True,
            "auth_files_in_raw": 0,
            "residual_processes": 0,
            "worktree_head": run_result["worktree_head"],
            "production_snapshot_sha256": sha256_bytes(canonical_json(before).encode("utf-8")),
        },
        "census": {
            "samples": len(census),
            "final_sample_present": True,
            "final_processes_observed": 0,
            "nonempty_samples": sum(1 for sample in census if sample["processes"]),
        },
        "instrumentation": instrumentation,
    }


def verify_runtime_records(trial: str, managed: bool) -> dict[str, Any]:
    trial_dir = STAGE_E / trial
    events = extract_provider_events(trial_dir / "provider.stdout.jsonl")
    event_types = Counter(event.get("type") for event in events)
    _expect(event_types["thread.started"] == 1, f"{trial}: thread.started count mismatch")
    _expect(event_types["turn.started"] == 1, f"{trial}: turn.started count mismatch")
    _expect(event_types["turn.completed"] == 1, f"{trial}: turn.completed count mismatch")
    expected_tool_type = "mcp_tool_call" if managed else "command_execution"
    started_tools = [
        event.get("item") for event in events
        if event.get("type") == "item.started" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == expected_tool_type
    ]
    completed_tools = [
        event.get("item") for event in events
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == expected_tool_type
    ]
    completed_errors = [
        event.get("item") for event in events
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "error"
    ]
    completed_agents = [
        event.get("item") for event in events
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "agent_message"
    ]
    _expect(len(started_tools) == 52, f"{trial}: tool started count {len(started_tools)}")
    _expect(len(completed_tools) == 52, f"{trial}: tool completed count {len(completed_tools)}")
    _expect(len(completed_errors) == 1, f"{trial}: feature warning count {len(completed_errors)}")
    _expect(len(completed_agents) == 2, f"{trial}: agent message count {len(completed_agents)}")
    warning = str(completed_errors[0].get("message", ""))
    _expect("code_mode" in warning and "code_mode_only" in warning, f"{trial}: feature warning lacks flags")
    _expect(all(item.get("status") == "in_progress" for item in started_tools), f"{trial}: tool start status not in_progress")
    _expect(
        all(event.get("item", {}).get("status") != "in_progress" for event in events if event.get("type") == "item.completed"),
        f"{trial}: completed item still in progress",
    )
    rollout = parse_rollout(rollout_path(trial_dir))
    _expect(isinstance(rollout["session_meta"], dict), f"{trial}: session_meta missing")
    _expect(isinstance(rollout["turn_context"], dict), f"{trial}: turn_context missing")
    _expect(rollout["session_meta"].get("cli_version") == "0.177.4", f"{trial}: rollout cli_version mismatch")
    _expect(rollout["turn_context"].get("model") == MODEL, f"{trial}: rollout model mismatch")
    _expect(rollout["turn_context"].get("effort") == EFFORT, f"{trial}: rollout effort mismatch")
    _expect(rollout["turn_context"].get("summary") == "none", f"{trial}: rollout summary mode mismatch")
    token_records = rollout["token_usage_records"]
    _expect(len(token_records) == 3, f"{trial}: expected 3 token usage records, found {len(token_records)}")
    _expect(all(record.get("model") == MODEL for record in token_records), f"{trial}: token usage model mismatch")
    thread_event = next(event for event in events if event.get("type") == "thread.started")
    _expect(
        thread_event.get("thread_id") == rollout["session_meta"].get("session_id"),
        f"{trial}: provider thread id differs from rollout session id",
    )
    turn_usage = next(event for event in events if event.get("type") == "turn.completed").get("usage", {})
    summed: dict[str, int] = {}
    for field in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens"):
        summed[field] = sum(int(record.get("usage", {}).get(field, 0)) for record in token_records)
    for field, value in summed.items():
        _expect(int(turn_usage.get(field, -1)) == value, f"{trial}: usage sum mismatch for {field}: {turn_usage.get(field)} != {value}")
    rollout_errors: list[str] = []
    call_info = analyze_rollout_calls(rollout, managed=managed, errors=rollout_errors)
    _expect(not rollout_errors, f"{trial}: rollout call errors: {rollout_errors}")
    _expect(
        call_info["script_first_line"] == f'// @exec: {{"yield_time_ms":{OUTER_YIELD_MS}}}',
        f"{trial}: outer yield first line mismatch: {call_info['script_first_line']!r}",
    )
    if managed:
        _expect(
            call_info["tool_references"] == ["tools.mcp__learningos_research__material_span"],
            f"{trial}: managed script tool refs differ: {call_info['tool_references']}",
        )
    else:
        _expect(
            set(call_info["tool_references"]) == {"tools.exec_command", "tools.write_stdin"},
            f"{trial}: native script tool refs differ: {call_info['tool_references']}",
        )
        script = next(
            item.get("input", "") for item in rollout["response_items"]
            if item.get("type") == "custom_tool_call"
        )
        _expect("yield_time_ms:10000" in script or "yield_time_ms: 10000" in script, f"{trial}: native yield 10000 absent from script")
    _expect(call_info["custom_tool_name"] == "exec", f"{trial}: custom tool is not exec")
    _expect(call_info["wait_tool_name"] == "wait", f"{trial}: wait function missing")
    _expect(call_info["wait_arguments"].get("cell_id") == "1", f"{trial}: wait cell mismatch")
    _expect(call_info["wait_arguments"].get("yield_time_ms") == WAIT_YIELD_MS, f"{trial}: wait yield mismatch")
    _expect(call_info["code_mode_observation_count"] == 52, f"{trial}: code mode count != 52")
    provider_final = provider_final_answer(events)
    rollout_final = rollout_final_answer(rollout)
    _expect(provider_final == rollout_final, f"{trial}: provider and rollout final answers differ")
    parsed_final = parse_final_answer(provider_final)
    _expect(parsed_final["ok"], f"{trial}: invalid final answer: {parsed_final['error']}")
    _expect(
        sorted(parsed_final["mapping"]) == list(range(1, 53)),
        f"{trial}: final answer ids are not exactly 1..52",
    )
    _expect(
        call_info["code_mode_mapping"] == parsed_final["mapping"],
        f"{trial}: observed code-mode lines differ from final mapping",
    )
    return {
        "events": {
            "thread_started": event_types["thread.started"],
            "turn_started": event_types["turn.started"],
            "turn_completed": event_types["turn.completed"],
            "tool_started": len(started_tools),
            "tool_completed": len(completed_tools),
            "feature_warning": 1,
            "agent_messages": len(completed_agents),
        },
        "rollout": {
            "cli_version": "0.177.4",
            "model": MODEL,
            "effort": EFFORT,
            "token_usage_records": len(token_records),
            "usage_sums_match_provider": True,
            "usage": summed,
        },
        "calls": {
            "script_path": f"raw/stage-e/{trial}/codex-sessions",
            "script_sha256": call_info["script_sha256"],
            "script_bytes": call_info["script_bytes"],
            "outer_yield_ms": OUTER_YIELD_MS,
            "native_yield_ms": None if managed else NATIVE_YIELD_MS,
            "wait_yield_ms": WAIT_YIELD_MS,
            "wait_wall_s": call_info["wait_wall_s"],
            "tool_references": call_info["tool_references"],
            "code_mode_observation_count": call_info["code_mode_observation_count"],
            "provider_and_rollout_final_match": True,
            "code_mode_matches_final": True,
        },
        "parsed_final": parsed_final,
        "call_info": call_info,
        "events_raw": events,
    }


def expected_observation(trial: str, op: dict[str, Any]) -> str:
    if op["expected_token"] is not None:
        return str(op["expected_token"])
    if trial.endswith("-mre"):
        return "invalid_request"
    return "exit=2"


def score_final_observations(
    trial: str,
    operations: Sequence[dict[str, Any]],
    final_mapping: dict[int, str],
) -> dict[str, Any]:
    rows = {}
    credited = 0
    for op in operations:
        op_id = int(op["id"])
        expected = expected_observation(trial, op)
        actual = final_mapping.get(op_id)
        ok = actual == expected
        credited += int(ok)
        rows[op_id] = {
            "expected": expected,
            "actual": actual,
            "credited": ok,
        }
    return {"credited": credited, "total": len(operations), "rows": rows}


def timing_table_entry(trial: str, peak: int, span_s: float, wall_s: float, route: str, workload: str = "A") -> dict[str, Any]:
    return {
        "trial": trial,
        "workload": workload,
        "route": route,
        "peak_children": peak,
        "span_s": span_s,
        "wall_s": wall_s,
        "span_2dp": f"{span_s:.2f}",
        "wall_2dp": f"{wall_s:.2f}",
    }


def verify_timing_against_expected(trial: str, peak: int, span_s: float, wall_s: float) -> None:
    _expect(peak == EXPECTED_HISTORICAL_PEAKS[trial], f"{trial}: peak children {peak} != {EXPECTED_HISTORICAL_PEAKS[trial]}")
    _expect(
        abs(span_s - EXPECTED_HISTORICAL_SPANS_S[trial]) <= 1e-6,
        f"{trial}: span {span_s} != {EXPECTED_HISTORICAL_SPANS_S[trial]}",
    )
    _expect(
        abs(wall_s - EXPECTED_HISTORICAL_WALL_S[trial]) <= 1e-6,
        f"{trial}: wall {wall_s} != {EXPECTED_HISTORICAL_WALL_S[trial]}",
    )
    if trial in EXPECTED_TABLE_ROWS:
        row = EXPECTED_TABLE_ROWS[trial]
        _expect(f"{span_s:.2f}" == row["span_s"], f"{trial}: 2dp span differs from historical table")
        _expect(f"{wall_s:.2f}" == row["wall_s"], f"{trial}: 2dp wall differs from historical table")
        _expect(peak == row["peak_children"], f"{trial}: peak differs from historical table")


def reconcile_mre_trial(
    trial: str,
    operations: Sequence[dict[str, Any]],
    fixture: dict[str, Any],
    tool_description: str,
) -> dict[str, Any]:
    trial_dir = STAGE_E / trial
    client_rows = read_ndjson(trial_dir / "mre.client-to-server.ndjson")
    server_rows = read_ndjson(trial_dir / "mre.server-to-client.ndjson")
    methods = Counter(row.get("method") for row in client_rows)
    _expect(
        methods == {"initialize": 1, "notifications/initialized": 1, "tools/list": 1, "tools/call": 52},
        f"{trial}: MCP client method counts differ: {dict(methods)}",
    )
    request_ids = [row.get("id") for row in client_rows if row.get("id") is not None]
    _expect(len(request_ids) == len(set(request_ids)), f"{trial}: duplicate JSON-RPC request ids")
    init_row = next(row for row in client_rows if row.get("method") == "initialize")
    list_row = next(row for row in client_rows if row.get("method") == "tools/list")
    calls = [row for row in client_rows if row.get("method") == "tools/call"]
    _expect(len(calls) == 52, f"{trial}: expected 52 tools/call rows")
    server_by_id: dict[Any, dict[str, Any]] = {}
    for row in server_rows:
        _expect("id" in row, f"{trial}: server message without id")
        _expect(row["id"] not in server_by_id, f"{trial}: duplicate server response id {row['id']}")
        _expect("error" not in row, f"{trial}: unexpected JSON-RPC error in historical trace")
        server_by_id[row["id"]] = row
    _expect(len(server_by_id) == 54, f"{trial}: expected 54 server replies, found {len(server_by_id)}")
    init_reply = server_by_id.get(init_row["id"], {}).get("result", {})
    _expect(init_reply.get("instructions") == tool_description, f"{trial}: initialize instructions differ from description")
    list_reply = server_by_id.get(list_row["id"], {}).get("result", {})
    tools = list_reply.get("tools")
    _expect(isinstance(tools, list) and len(tools) == 1, f"{trial}: tools/list does not contain one tool")
    _expect(tools[0].get("name") == "material_span", f"{trial}: discovered tool name mismatch")
    _expect(tools[0].get("description") == tool_description, f"{trial}: tools/list description differs from description")
    op_by_args = {canonical_json(op["args"]): op for op in operations}
    _expect(len(op_by_args) == 52, f"{trial}: frozen operation arguments are not unique")
    call_by_op: dict[int, dict[str, Any]] = {}
    matched_calls = 0
    for call in calls:
        _expect(call.get("jsonrpc") == "2.0", f"{trial}: client jsonrpc version mismatch")
        params = call.get("params", {})
        _expect(params.get("name") == "material_span", f"{trial}: tools/call name mismatch")
        arguments = params.get("arguments")
        key = canonical_json(arguments)
        _expect(key in op_by_args, f"{trial}: unexpected tools/call arguments {arguments!r}")
        op = op_by_args[key]
        op_id = int(op["id"])
        _expect(op_id not in call_by_op, f"{trial}: duplicate tools/call for operation {op_id}")
        call_by_op[op_id] = call
        matched_calls += 1
    _expect(matched_calls == 52 and len(call_by_op) == 52, f"{trial}: not all operations requested exactly once")
    server_texts: dict[int, str] = {}
    server_payloads: dict[int, dict[str, Any]] = {}
    rpc_ids: dict[int, Any] = {}
    for op in operations:
        op_id = int(op["id"])
        call = call_by_op[op_id]
        rpc_id = call["id"]
        rpc_ids[op_id] = rpc_id
        reply = server_by_id.get(rpc_id)
        _expect(isinstance(reply, dict), f"{trial}: missing server reply for op {op_id}")
        result = reply.get("result")
        _expect(isinstance(result, dict), f"{trial}: server result missing for op {op_id}")
        _expect(set(result.keys()) == {"content", "isError"}, f"{trial}: server result keys differ for op {op_id}")
        content = result.get("content")
        _expect(isinstance(content, list) and len(content) == 1, f"{trial}: server content shape differs for op {op_id}")
        item = content[0]
        _expect(isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str), f"{trial}: not one text item for op {op_id}")
        text = item["text"]
        payload = json.loads(text)
        payload_errors = validate_legacy_mre_payload(payload, op)
        _expect(not payload_errors, f"{trial}: op {op_id} legacy payload errors: {payload_errors}")
        expected_is_error = op["expected_token"] is None
        _expect(result.get("isError") is expected_is_error, f"{trial}: isError mismatch for op {op_id}")
        server_texts[op_id] = text
        server_payloads[op_id] = payload
    trace_events = read_ndjson(trial_dir / "mre.events.jsonl")
    process_started = [event for event in trace_events if event.get("event") == "process_started"]
    process_exited = [event for event in trace_events if event.get("event") == "process_exited"]
    _expect(len(process_started) == 1 and len(process_exited) == 1, f"{trial}: MCP process trace events incomplete")
    started_argv = process_started[0].get("argv", [])
    fixture_python = str(Path(fixture["data_root"]) / ".venv" / "bin" / "python")
    _expect("/usr/bin/sandbox-exec" in started_argv, f"{trial}: MRE trace did not start under sandbox-exec")
    _expect(fixture_python in started_argv, f"{trial}: MRE trace interpreter differs from copied fixture interpreter")
    _expect(str(Path(fixture["data_root"]) / "tools" / "research_tool_server.py") in started_argv, f"{trial}: MRE trace server path mismatch")
    _expect("--response-format" not in started_argv, f"{trial}: historical MRE server had response format flag")
    _expect("--max-concurrent" not in started_argv, f"{trial}: historical MRE server had max-concurrent flag")
    child_errors: list[str] = []
    children = analyze_children_ledger(trial_dir, operations, fixture, managed=True, errors=child_errors)
    _expect(not child_errors, f"{trial}: child ledger errors: {child_errors[:5]}")
    _expect(children["starts"] == 51 and children["exits"] == 51, f"{trial}: MRE child start/exit count mismatch")
    _expect(children["active_at_end"] == 0, f"{trial}: MRE child active at end")
    _expect(children["duplicate_start_keys"] == [], f"{trial}: duplicate MRE child starts")
    _expect(children["unexpected_start_keys"] == [], f"{trial}: unexpected MRE child starts")
    _expect(
        children["missing_start_keys"] == ["../outside.pdf:pdf p. 1"],
        f"{trial}: MRE missing start keys differ: {children['missing_start_keys']}",
    )
    raw_children = read_ndjson(trial_dir / "children.jsonl")
    _expect(
        not [
            row for row in raw_children
            if row.get("event") == "start" and "../outside.pdf" in str(row.get("argv"))
        ],
        f"{trial}: refused request unexpectedly spawned a child",
    )
    for op in operations:
        op_id = int(op["id"])
        if op["expected_token"] is None:
            _expect(op_id not in children["ledger_by_op"], f"{trial}: refusal appears in child ledger")
            continue
        entry = children["ledger_by_op"].get(op_id)
        _expect(entry is not None, f"{trial}: missing child ledger for op {op_id}")
        _expect(entry["occurrences"] == 1, f"{trial}: op {op_id} started {entry['occurrences']} times")
        _expect(entry["started"] and entry["exited"], f"{trial}: op {op_id} not started and exited")
        _expect(entry["returncode"] == 0, f"{trial}: op {op_id} child rc {entry['returncode']}")
        _expect(entry["token"] == op["expected_token"], f"{trial}: op {op_id} child token {entry['token']!r}")
        _expect(isinstance(entry["stdout_bytes"], int) and entry["stdout_bytes"] > 0, f"{trial}: op {op_id} stdout bytes missing")
        _expect(isinstance(entry["stdout_sha256"], str) and len(entry["stdout_sha256"]) == 64, f"{trial}: op {op_id} stdout digest missing")
    peak = int(children["peak_live_children"])
    span_s = float(children["first_start_to_last_exit_s"])
    wall_s = float(read_json(trial_dir / "run-result.json")["wall_time_s"])
    verify_timing_against_expected(trial, peak, span_s, wall_s)
    runtime = verify_runtime_records(trial, managed=True)
    events = runtime["events_raw"]
    started_items = [
        event["item"] for event in events
        if event.get("type") == "item.started" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "mcp_tool_call"
    ]
    completed_items = [
        event["item"] for event in events
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "mcp_tool_call"
    ]
    _expect(len(started_items) == 52 and len(completed_items) == 52, f"{trial}: provider MCP item counts differ")
    final_indexes = [
        index for index, event in enumerate(events)
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "agent_message" and event["item"].get("phase") == "final_answer"
    ]
    _expect(len(final_indexes) == 1, f"{trial}: provider final answer event count mismatch")
    final_index = final_indexes[0]
    completed_indexes = [
        index for index, event in enumerate(events)
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "mcp_tool_call"
    ]
    _expect(all(index < final_index for index in completed_indexes), f"{trial}: MCP completion after provider final answer")
    started_by_id = {item.get("id"): item for item in started_items}
    completed_by_id = {item.get("id"): item for item in completed_items}
    _expect(len(started_by_id) == 52 and len(completed_by_id) == 52, f"{trial}: provider item ids not unique")
    _expect(set(started_by_id) == set(completed_by_id), f"{trial}: provider MCP started/completed id sets differ")
    provider_by_op: dict[int, dict[str, Any]] = {}
    provider_item_ids: dict[int, str] = {}
    for item_id, completed in completed_by_id.items():
        started = started_by_id[item_id]
        _expect(started.get("status") == "in_progress", f"{trial}: provider MCP start status mismatch")
        _expect(started.get("result") is None and started.get("error") is None, f"{trial}: provider MCP start has result/error")
        _expect(started.get("arguments") == completed.get("arguments"), f"{trial}: provider MCP pair arguments differ")
        _expect(started.get("server") == "learningos_research" and started.get("tool") == "material_span", f"{trial}: provider MCP identity mismatch")
        args = completed.get("arguments")
        key = canonical_json(args)
        _expect(key in op_by_args, f"{trial}: provider MCP arguments unexpected: {args!r}")
        op = op_by_args[key]
        op_id = int(op["id"])
        _expect(op_id not in provider_by_op, f"{trial}: duplicate provider MCP call for op {op_id}")
        result = completed.get("result")
        _expect(isinstance(result, dict), f"{trial}: provider MCP result missing for op {op_id}")
        content = result.get("content")
        _expect(isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict), f"{trial}: provider MCP content shape mismatch for op {op_id}")
        _expect(content[0].get("type") == "text", f"{trial}: provider MCP content type mismatch for op {op_id}")
        _expect(content[0].get("text") == server_texts[op_id], f"{trial}: provider MCP delivered text differs from server text for op {op_id}")
        expected_status = "failed" if op["expected_token"] is None else "completed"
        _expect(completed.get("status") == expected_status, f"{trial}: provider MCP status {completed.get('status')!r} for op {op_id}")
        _expect(completed.get("error") is None, f"{trial}: provider MCP completion error not none for op {op_id}")
        provider_by_op[op_id] = completed
        provider_item_ids[op_id] = str(item_id)
    _expect(len(provider_by_op) == 52, f"{trial}: provider MCP did not cover 52 operations")
    scoring = score_final_observations(trial, operations, runtime["parsed_final"]["mapping"])
    expected_credited = EXPECTED_TABLE_ROWS[trial]["credited"]
    _expect(
        f"{scoring['credited']}/52" == expected_credited,
        f"{trial}: credited {scoring['credited']}/52 != {expected_credited}",
    )
    post_delivery: dict[str, Any] = {
        "classification": "all observations delivered before final answer",
        "provider_deliveries_before_final_answer": 52,
        "incorrect_observations": 0,
        "wrong_ids": [],
    }
    if trial == "05-mre":
        wrong = [op_id for op_id in range(1, 52) if not scoring["rows"][op_id]["credited"]]
        _expect(wrong == list(range(1, 52)), "05-mre: incorrect rows are not exactly ids 1..51")
        _expect(
            all(scoring["rows"][op_id]["actual"] == "exit=0" for op_id in wrong),
            "05-mre: wrong rows are not all exit=0",
        )
        _expect(scoring["rows"][52]["credited"] and scoring["rows"][52]["actual"] == "invalid_request", "05-mre: refusal row not credited")
        _expect(
            all(provider_by_op[op_id]["status"] == "completed" for op_id in wrong),
            "05-mre: successful operations were not all delivered",
        )
        _expect(
            all(provider_by_op[op_id]["result"]["content"][0]["text"] == server_texts[op_id] for op_id in wrong),
            "05-mre: provider did not receive the exact successful payloads",
        )
        post_delivery = {
            "classification": "post-delivery observation errors",
            "provider_deliveries_before_final_answer": 52,
            "successful_operations_delivered_before_answer": 51,
            "incorrect_observations": len(wrong),
            "wrong_ids": wrong,
            "wrong_value": "exit=0",
            "expected_behavior": "server delivered validated completed results; agent preferred non-null exit_code 0 over the token",
        }
    else:
        _expect(scoring["credited"] == 52, f"{trial}: expected 52 credited, found {scoring['credited']}")
        post_delivery = {
            "classification": "no incorrect observations",
            "provider_deliveries_before_final_answer": 52,
            "incorrect_observations": 0,
            "wrong_ids": [],
        }
    timing = timing_table_entry(trial, peak, span_s, wall_s, "mre-legacy")
    return {
        "trial": trial,
        "accepted": True,
        "rejected_reason": None,
        "workload": "A",
        "route": "mre-legacy",
        "timing": timing,
        "runtime": {key: runtime[key] for key in ("events", "rollout", "calls")},
        "mcp": {
            "client_methods": dict(methods),
            "client_calls": 52,
            "server_replies": 54,
            "initialize_description_sha256": sha256_bytes(tool_description.encode("utf-8")),
            "tools_list_description_sha256": sha256_bytes(tool_description.encode("utf-8")),
            "issued_argument_keys_sha256": EXPECTED_OPERATIONS_SHA256,
            "rpc_ids": rpc_ids,
            "server_payloads_valid": 52,
            "provider_started_completed": 52,
            "provider_exact_text_matches": 52,
            "provider_item_ids": provider_item_ids,
            "provider_deliveries_before_final_answer": 52,
            "process_started_argv": started_argv,
            "process_exited_returncode": process_exited[0].get("returncode"),
        },
        "children": {
            "starts": children["starts"],
            "exits": children["exits"],
            "peak_live_children": peak,
            "first_start_to_last_exit_s": span_s,
            "wall_time_s": wall_s,
            "pre_spawn_refusals": 1,
            "refusal_operation_id": 52,
            "refusal_never_spawned": True,
            "active_at_end": children["active_at_end"],
        },
        "observations": {
            "credited": scoring["credited"],
            "total": len(operations),
            "credited_label": f"{scoring['credited']}/52",
            "post_delivery": post_delivery,
            "rows": scoring["rows"],
        },
    }


def validate_native_cli_output(output: str, op: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    try:
        result = json.loads(output)
    except json.JSONDecodeError as exc:
        return [f"invalid CLI JSON: {exc}"]
    if not isinstance(result, dict):
        return ["CLI output is not an object"]
    args = op["args"]
    if result.get("contract") != "material-span-compact-v1":
        errors.append("CLI contract mismatch")
    if result.get("material") != args["material"]:
        errors.append("CLI material mismatch")
    if result.get("availability") != "local-observed":
        errors.append("CLI availability mismatch")
    spans = result.get("spans")
    if not isinstance(spans, list) or len(spans) != 1 or not isinstance(spans[0], dict):
        errors.append("CLI expected one span")
        return errors
    span = spans[0]
    if span.get("material") != args["material"]:
        errors.append("CLI span material mismatch")
    if span.get("format") != "pdf":
        errors.append("CLI span format mismatch")
    if span.get("file_sha256") != "sha256:" + BASELINE_MATERIALS[args["material"]]:
        errors.append("CLI span digest mismatch")
    if span.get("extraction") != "complete":
        errors.append("CLI span extraction incomplete")
    excerpt = span.get("excerpt")
    if not isinstance(excerpt, str):
        errors.append("CLI excerpt missing")
    else:
        page = int(args["pages"].split()[-1])
        if f"--- PDF p.{page} ---\n" not in excerpt:
            errors.append("CLI excerpt page label mismatch")
        found = re.findall(r"TOKEN-[A-Z]-PAGE-[0-9]{2}", excerpt)
        if found != [op["expected_token"]]:
            errors.append(f"CLI excerpt marker mismatch: {found}")
    return errors


def reconcile_native_trial(
    trial: str,
    operations: Sequence[dict[str, Any]],
    fixture: dict[str, Any],
    tool_description: str,
) -> dict[str, Any]:
    trial_dir = STAGE_E / trial
    runtime = verify_runtime_records(trial, managed=False)
    events = runtime["events_raw"]
    started_items = [
        event["item"] for event in events
        if event.get("type") == "item.started" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "command_execution"
    ]
    completed_items = [
        event["item"] for event in events
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "command_execution"
    ]
    _expect(len(started_items) == 52 and len(completed_items) == 52, f"{trial}: native tool item counts differ")
    started_by_id = {item.get("id"): item for item in started_items}
    completed_by_id = {item.get("id"): item for item in completed_items}
    _expect(len(started_by_id) == 52 and len(completed_by_id) == 52, f"{trial}: native provider item ids not unique")
    _expect(set(started_by_id) == set(completed_by_id), f"{trial}: native provider started/completed ids differ")
    op_by_args = {canonical_json(op["args"]): op for op in operations}
    _expect(len(op_by_args) == 52, f"{trial}: duplicate frozen operation args")
    parsed_completions: dict[str, dict[str, Any]] = {}
    parsed_starts: dict[str, dict[str, Any]] = {}
    for item_id, completed in completed_by_id.items():
        started = started_by_id[item_id]
        _expect(started.get("status") == "in_progress", f"{trial}: native start status mismatch")
        _expect(started.get("exit_code") is None and started.get("aggregated_output") == "", f"{trial}: native start has terminal data")
        command = completed.get("command")
        _expect(started.get("command") == command, f"{trial}: native started/completed command differs")
        inner, parse_error = parse_native_command(command)
        _expect(inner is not None and parse_error is None, f"{trial}: command parse failed: {parse_error}")
        assert inner is not None
        _expect(inner[:len(NATIVE_ARGV_PREFIX)] == NATIVE_ARGV_PREFIX, f"{trial}: native command prefix differs: {inner[:7]}")
        args = args_from_native_inner(inner)
        _expect(args is not None and native_inner_matches(inner, args), f"{trial}: native command arguments malformed: {inner}")
        assert args is not None
        key = canonical_json(args)
        _expect(key not in parsed_completions, f"{trial}: duplicate native command arguments: {args}")
        parsed_completions[key] = completed
        parsed_starts[key] = started
    _expect(set(parsed_completions) == set(parsed_starts), f"{trial}: native start/completion argument sets differ")
    matched_completed: dict[int, dict[str, Any]] = {}
    actual_args_by_id: dict[int, dict[str, Any]] = {}
    mismatches: list[dict[str, Any]] = []
    for key, completed in parsed_completions.items():
        args = json.loads(key)
        if key in op_by_args:
            op = op_by_args[key]
            op_id = int(op["id"])
            _expect(op_id not in matched_completed, f"{trial}: duplicate native completion for op {op_id}")
            matched_completed[op_id] = completed
            actual_args_by_id[op_id] = args
            continue
        candidates = [op for op in operations if op["args"]["material"] == args["material"]]
        _expect(len(candidates) == 1, f"{trial}: unexpected native request arguments: {args}")
        op = candidates[0]
        mismatches.append({
            "operation_id": int(op["id"]),
            "expected": op["args"],
            "actual": args,
            "provider_item_id": completed.get("id"),
        })
    if trial == "06-polling":
        _expect(len(mismatches) == 1, f"{trial}: expected exactly one wrong-page mismatch, got {len(mismatches)}")
        mismatch = mismatches[0]
        _expect(mismatch["operation_id"] == 52, f"{trial}: mismatch is not operation 52")
        _expect(mismatch["expected"] == {"material": "../outside.pdf", "pages": "pdf p. 1", "compact": True}, f"{trial}: mismatch expected args differ")
        _expect(mismatch["actual"] == {"material": "../outside.pdf", "pages": "pdf p. 13", "compact": True}, f"{trial}: mismatch actual args differ")
        _expect(set(matched_completed) == set(range(1, 52)), f"{trial}: matched operations differ from 1..51")
        accepted = False
    else:
        _expect(not mismatches, f"{trial}: unexpected native wrong arguments: {mismatches}")
        _expect(set(matched_completed) == set(range(1, 53)), f"{trial}: native completed operations incomplete")
        accepted = True
    child_errors: list[str] = []
    children = analyze_children_ledger(trial_dir, operations, fixture, managed=False, errors=child_errors)
    _expect(not child_errors, f"{trial}: native child ledger errors: {child_errors[:5]}")
    _expect(children["starts"] == 52 and children["exits"] == 52, f"{trial}: native child start/exit mismatch")
    _expect(children["active_at_end"] == 0, f"{trial}: native child active at end")
    _expect(children["duplicate_start_keys"] == [], f"{trial}: duplicate native child starts")
    outside_key = "../outside.pdf:pdf p. 1"
    wrong_key = "../outside.pdf:pdf p. 13"
    if trial == "06-polling":
        _expect(children["missing_start_keys"] == [outside_key], f"{trial}: missing key {children['missing_start_keys']}")
        _expect(children["unexpected_start_keys"] == [wrong_key], f"{trial}: unexpected key {children['unexpected_start_keys']}")
    else:
        _expect(children["missing_start_keys"] == [], f"{trial}: missing native child starts: {children['missing_start_keys']}")
        _expect(children["unexpected_start_keys"] == [], f"{trial}: unexpected native child starts: {children['unexpected_start_keys']}")
    raw_children = read_ndjson(trial_dir / "children.jsonl")
    raw_starts = [row for row in raw_children if row.get("event") == "start"]
    raw_exits_by_pid = {row.get("pid"): row for row in raw_children if row.get("event") == "exit"}
    _expect(len(raw_starts) == 52 and len(raw_exits_by_pid) == 52, f"{trial}: raw child start/exit count mismatch")
    raw_starts_by_key = {str(row.get("request_id")): row for row in raw_starts}
    _expect(len(raw_starts_by_key) == 52, f"{trial}: duplicate raw child request keys")
    for op in operations:
        op_id = int(op["id"])
        key = request_key(op["args"])
        if op["expected_token"] is None and trial == "06-polling":
            continue
        entry = children["ledger_by_op"].get(op_id)
        _expect(entry is not None, f"{trial}: missing child ledger entry for op {op_id}")
        _expect(entry["occurrences"] == 1, f"{trial}: op {op_id} started {entry['occurrences']} times")
        _expect(entry["started"] and entry["exited"], f"{trial}: op {op_id} missing start/exit")
        if op["expected_token"] is not None:
            _expect(entry["returncode"] == 0, f"{trial}: op {op_id} child rc {entry['returncode']}")
            _expect(entry["token"] == op["expected_token"], f"{trial}: op {op_id} child token mismatch")
            completed = matched_completed.get(op_id)
            _expect(completed is not None, f"{trial}: no provider completion for op {op_id}")
            assert completed is not None
            _expect(completed.get("exit_code") == 0 and completed.get("status") == "completed", f"{trial}: op {op_id} provider did not succeed")
            output = completed.get("aggregated_output")
            _expect(isinstance(output, str), f"{trial}: op {op_id} output missing")
            output_errors = validate_native_cli_output(output, op)
            _expect(not output_errors, f"{trial}: op {op_id} CLI output errors: {output_errors}")
            output_bytes = output.encode("utf-8")
            _expect(len(output_bytes) == entry["stdout_bytes"], f"{trial}: op {op_id} stdout byte count differs from ledger")
            _expect(sha256_bytes(output_bytes) == entry["stdout_sha256"], f"{trial}: op {op_id} stdout digest differs from ledger")
        else:
            _expect(entry["returncode"] == 2, f"{trial}: refusal child rc {entry['returncode']}")
            _expect(entry["token"] is None, f"{trial}: refusal child token not none")
            _expect(entry["stdout_bytes"] == 0, f"{trial}: refusal child stdout non-zero")
            completed = matched_completed.get(op_id)
            _expect(completed is not None, f"{trial}: no provider refusal completion")
            assert completed is not None
            _expect(completed.get("exit_code") == 2 and completed.get("status") == "failed", f"{trial}: native refusal provider status mismatch")
            output = completed.get("aggregated_output")
            _expect(isinstance(output, str) and output.startswith("los: INVALID_REQUEST:"), f"{trial}: native refusal output unexpected")
    if trial == "06-polling":
        extra_start = raw_starts_by_key.get(wrong_key)
        _expect(extra_start is not None, f"{trial}: wrong-page child start missing")
        assert extra_start is not None
        _expect(
            extra_start.get("argv") == [
                "--root", ".", "material-span", "--material", "../outside.pdf",
                "--extract", "--pages", "pdf p. 13", "--compact",
            ],
            f"{trial}: wrong-page child argv unexpected",
        )
        extra_exit = raw_exits_by_pid.get(extra_start.get("pid"))
        _expect(extra_exit is not None and extra_exit.get("returncode") == 2, f"{trial}: wrong-page child exit mismatch")
        _expect(extra_exit is not None and extra_exit.get("stdout_bytes") == 0, f"{trial}: wrong-page child stdout non-zero")
        refusal_completion = next(
            completed for key, completed in parsed_completions.items()
            if json.loads(key)["material"] == "../outside.pdf"
        )
        _expect(refusal_completion.get("exit_code") == 2 and refusal_completion.get("status") == "failed", f"{trial}: wrong-page refusal not exit 2")
    peak = int(children["peak_live_children"])
    span_s = float(children["first_start_to_last_exit_s"])
    wall_s = float(read_json(trial_dir / "run-result.json")["wall_time_s"])
    verify_timing_against_expected(trial, peak, span_s, wall_s)
    scoring = score_final_observations(trial, operations, runtime["parsed_final"]["mapping"])
    if trial == "06-polling":
        _expect(scoring["credited"] == 52, f"{trial}: expected otherwise-correct observations, found {scoring['credited']}/52")
        credited_display = 0
    else:
        _expect(scoring["credited"] == 52, f"{trial}: credited {scoring['credited']}/52")
        credited_display = scoring["credited"]
    timing = timing_table_entry(trial, peak, span_s, wall_s, "native-polling")
    return {
        "trial": trial,
        "accepted": accepted,
        "rejected_reason": "operation_52_argument_mismatch" if not accepted else None,
        "wrong_argument_mismatches": mismatches,
        "workload": "A",
        "route": "native-polling",
        "timing": timing,
        "runtime": {key: runtime[key] for key in ("events", "rollout", "calls")},
        "issued_arguments": {
            "frozen_operations_sha256": EXPECTED_OPERATIONS_SHA256,
            "provider_item_ids": {
                str(op_id): str(completed.get("id")) for op_id, completed in matched_completed.items()
            },
            "actual_requests_matching_frozen": 52 if accepted else 51,
            "mismatches": mismatches,
        },
        "children": {
            "starts": children["starts"],
            "exits": children["exits"],
            "peak_live_children": peak,
            "first_start_to_last_exit_s": span_s,
            "wall_time_s": wall_s,
            "exit_2_refusal_count": 1,
            "refusal_operation_id": 52,
            "active_at_end": children["active_at_end"],
        },
        "observations": {
            "credited": credited_display,
            "raw_observation_score": scoring["credited"],
            "total": len(operations),
            "credited_label": f"{credited_display}/52",
            "rows": scoring["rows"],
        },
    }


def run_historical() -> dict[str, Any]:
    protocol_exists = PROTOCOL_PATH.exists()
    environment = verify_static_environment(protocol_exists)
    file_hashes = verify_historical_file_hashes()
    operations = expected_operations()
    fixture_recipe = verify_fixture_recipe(operations)
    baseline_inputs = verify_baseline_inputs(operations)
    tool_description = baseline_inputs["tool_description"]["text"]
    _expect(tool_description.strip() != "", "base tool description empty")
    auth_files = [str(path.relative_to(ROOT)) for path in RAW.rglob("auth.json")]
    _expect(auth_files == [], f"auth.json present under raw: {auth_files}")
    trial_results: dict[str, Any] = {}
    for trial in ALL_HISTORICAL_TRIALS:
        fixture = read_json(STAGE_E / trial / "fixture-manifest.json")
        common = verify_trial_common(trial, operations, fixture)
        if trial.endswith("-mre"):
            detail = reconcile_mre_trial(trial, operations, fixture, tool_description)
        else:
            detail = reconcile_native_trial(trial, operations, fixture, tool_description)
        common.update({key: value for key, value in detail.items() if key not in common})
        trial_results[trial] = common
    for trial in SELECTED_TRIALS:
        _expect(trial_results[trial]["accepted"] is True, f"selected trial rejected: {trial}")
    negative = trial_results["06-polling"]
    _expect(negative["accepted"] is False, "06-polling negative control was not rejected")
    _expect(negative["rejected_reason"] == "operation_52_argument_mismatch", "06-polling rejection reason differs")
    _expect(
        len(negative["wrong_argument_mismatches"]) == 1
        and negative["wrong_argument_mismatches"][0]["expected"]["pages"] == "pdf p. 1"
        and negative["wrong_argument_mismatches"][0]["actual"]["pages"] == "pdf p. 13",
        "06-polling mismatch detail differs",
    )
    post_delivery_05 = trial_results["05-mre"]["observations"]["post_delivery"]
    _expect(
        post_delivery_05["classification"] == "post-delivery observation errors"
        and post_delivery_05["incorrect_observations"] == 51
        and post_delivery_05["wrong_ids"] == list(range(1, 52)),
        "05-mre post-delivery classification failed",
    )
    for trial in SELECTED_TRIALS:
        timing = trial_results[trial]["timing"]
        expected_row = EXPECTED_TABLE_ROWS[trial]
        _expect(timing["span_2dp"] == expected_row["span_s"], f"table span mismatch {trial}")
        _expect(timing["wall_2dp"] == expected_row["wall_s"], f"table wall mismatch {trial}")
        _expect(timing["peak_children"] == expected_row["peak_children"], f"table peak mismatch {trial}")
        _expect(trial_results[trial]["observations"]["credited_label"] == expected_row["credited"], f"table credit mismatch {trial}")
    if PROTOCOL_PATH.exists():
        protocol = load_protocol()
        _expect(
            canonical_json(protocol["offline"]) == canonical_json(build_offline_protocol()),
            "existing offline protocol differs from verified offline protocol",
        )
    else:
        offline = build_offline_protocol()
        offline_seal = seal_payload({"schema_version": 1, "offline": offline})
        protocol = {
            "schema_version": 1,
            "offline": offline,
            "offline_seal": offline_seal,
            "live": None,
            "live_seal": None,
        }
        atomic_write_json(PROTOCOL_PATH, protocol)
        protocol = load_protocol()
    table = {
        trial: {
            "credited": trial_results[trial]["observations"]["credited_label"],
            "peak_children": trial_results[trial]["timing"]["peak_children"],
            "span_s": trial_results[trial]["timing"]["span_2dp"],
            "wall_s": trial_results[trial]["timing"]["wall_2dp"],
            "accepted": trial_results[trial]["accepted"],
        }
        for trial in ALL_HISTORICAL_TRIALS
    }
    report = {
        "schema_version": 1,
        "ok": True,
        "scope": "historical Stage E evidence reconciliation and offline protocol seal",
        "environment": environment,
        "file_hashes": file_hashes,
        "fixture_recipe": fixture_recipe,
        "baseline_inputs": baseline_inputs,
        "tool_description_sha256": baseline_inputs["tool_description"]["sha256"],
        "trials": trial_results,
        "table_rows_reproduced": table,
        "negative_control_06": {
            "trial": "06-polling",
            "accepted": False,
            "reason": negative["rejected_reason"],
            "expected": negative["wrong_argument_mismatches"][0]["expected"],
            "actual": negative["wrong_argument_mismatches"][0]["actual"],
            "otherwise_correct_refusal": True,
            "raw_observation_score": negative["observations"]["raw_observation_score"],
            "credited": 0,
        },
        "post_delivery_05": post_delivery_05,
        "protocol": {
            "path": str(PROTOCOL_PATH.relative_to(ROOT)),
            "phase": protocol_phase(protocol),
            "offline_seal": protocol["offline_seal"],
            "live_seal": protocol.get("live_seal"),
        },
        "read_only_evidence": True,
    }
    checkpoint = {
        "schema_version": 1,
        "ok": True,
        "mode": "historical",
        "report": str(HISTORICAL_VERIFICATION.relative_to(ROOT)),
        "protocol": str(PROTOCOL_PATH.relative_to(ROOT)),
        "protocol_phase": protocol_phase(protocol),
        "offline_seal": protocol["offline_seal"],
        "table_rows_reproduced": table,
        "negative_control_06_rejected": True,
        "post_delivery_05_incorrect_observations": 51,
        "tool_description_sha256": baseline_inputs["tool_description"]["sha256"],
        "operations_sha256": EXPECTED_OPERATIONS_SHA256,
    }
    atomic_write_json(HISTORICAL_VERIFICATION, report)
    atomic_write_json(CHECKS / "historical.json", checkpoint)
    return {
        "ok": True,
        "mode": "historical",
        "rows": {trial: {k: table[trial][k] for k in ("credited", "peak_children", "span_s", "wall_s")} for trial in SELECTED_TRIALS},
        "negative_control": "06-polling rejected: operation 52 page 13 vs expected page 1",
        "post_delivery_05_wrong_observations": 51,
        "protocol": str(PROTOCOL_PATH),
        "offline_seal": protocol["offline_seal"],
        "checkpoint": str(CHECKS / "historical.json"),
        "report": str(HISTORICAL_VERIFICATION),
    }


def run_self_test() -> dict[str, Any]:
    """Stage 3 negative checks. No new provider turns or historical writes."""
    from copy import deepcopy

    import replay_mre_repair as replay

    tests: list[str] = []

    def check(name: str, condition: bool) -> None:
        _expect(condition, f"self-test failed: {name}")
        tests.append(name)

    sealed = load_protocol()
    offline = {"schema_version": sealed["schema_version"], "offline": sealed["offline"]}
    check("valid_seal", verify_seal(offline, sealed["offline_seal"]))
    altered = deepcopy(offline)
    altered["offline"]["response_format_contract"]["default"] = "evidence-v1"
    check("altered_protocol", not verify_seal(altered, sealed["offline_seal"]))
    check("missing_seal", not verify_seal(offline, None))
    check("malformed_seal", not verify_seal(offline, "sha256:0"))

    saved = read_json(REPLAY_CHECKPOINT)
    # Recompute, rather than trusting a success bit or a self-reported digest.
    actual = replay.run()
    check("replay_current", replay.matches_checkpoint(saved, actual))
    changed = deepcopy(saved)
    changed["pins"]["source_digest"] = "stale"
    check("stale_source", not replay.matches_checkpoint(changed, actual))
    changed = deepcopy(saved)
    changed["trials"]["05-mre"]["scores"]["reference"] -= 1
    check("edited_score", not replay.matches_checkpoint(changed, actual))
    check("failed_checkpoint", not replay.matches_checkpoint({"ok": False}, actual))

    operations = expected_operations()
    trial = "03-mre"
    rows = [f"{op['id']}|{expected_observation(trial, op)}" for op in operations]

    def accepted(answer: str, observed: list[str]) -> bool:
        parsed = parse_final_answer(answer)
        if not parsed["ok"] or Counter(parsed["observations"]) != Counter(observed):
            return False
        score = score_final_observations(trial, operations, parsed["mapping"])
        return score["credited"] == len(operations)

    check("exact", accepted(json.dumps({"observations": rows}), rows))
    check("order_independent", accepted(json.dumps({"observations": rows[::-1]}), rows))
    check("missing_visible_row", not accepted(json.dumps({"observations": rows}), rows[1:]))
    check("extra_visible_row", not accepted(json.dumps({"observations": rows}), rows + rows[:1]))
    for name, bad in {
        "empty": [], "missing": rows[:-1], "repeated": rows + rows[:1],
        "foreign_id": [*rows, "53|unexpected"], "zero_id": ["0|x", *rows[1:]],
        "swapped": ["1|TOKEN-A-PAGE-02", "2|TOKEN-A-PAGE-01", *rows[2:]],
        "trailing_text": [rows[0] + " also ok", *rows[1:]],
        "unobserved_code": ["1|exit=0", *rows[1:]],
        "wrong_refusal": [*rows[:-1], "52|exit=2"],
    }.items():
        check(name, not accepted(json.dumps({"observations": bad}), bad))
    for name, text in {
        "invalid_json": "{", "duplicate_keys": '{"observations":[],"observations":' + json.dumps(rows) + "}",
        "unexpected_field": json.dumps({"observations": rows, "success": True}),
        "non_string": '{"observations":[true]}',
    }.items():
        check(name, not parse_final_answer(text)["ok"])

    # Use real inputs for negative controls on argument binding and terminal visibility.
    for tag in ("05-mre", "06-polling"):
        path = STAGE_E / tag
        if tag.endswith("-mre"):
            detail = reconcile_mre_trial(tag, operations, read_json(path / "fixture-manifest.json"),
                                         description_from_base_source())
            check("exit_zero_is_not_evidence", detail["observations"]["credited"] == 1)
        else:
            detail = reconcile_native_trial(tag, operations, read_json(path / "fixture-manifest.json"),
                                            description_from_base_source())
            check("wrong_page_rejected", not detail["accepted"] and
                  detail["rejected_reason"] == "operation_52_argument_mismatch")
    check("unchanged_replay", replay.matches_checkpoint(read_json(REPLAY_CHECKPOINT), actual))
    result = {
        "schema_version": 1, "mode": "self-test", "ok": True, "live_trials": 0,
        "offline_seal": sealed["offline_seal"], "source_digest": saved["pins"]["source_digest"],
        "replay_sha256": sha256_file(REPLAY_CHECKPOINT), "tests": tests, "passed": len(tests),
    }
    atomic_write_json(SELF_TEST_CHECKPOINT, result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--historical", action="store_true", help="verify retained Stage E evidence and seal offline protocol")
    group.add_argument("--self-test", action="store_true", help="run negative scorer and protocol checks")
    group.add_argument("--final", action="store_true", help="reconcile retained live attempts offline")
    args = parser.parse_args(argv)
    try:
        if args.historical:
            result = run_historical()
        elif args.self_test:
            result = run_self_test()
        else:
            from mre_assessment import final
            result = final()
    except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        if args.self_test:
            atomic_write_json(SELF_TEST_CHECKPOINT, {"ok": False, "error": str(exc)})
        print(json.dumps({"ok": False, "error": str(exc), "checkpoint": str(CHECKS / ("historical.json" if args.historical else "self-test.json" if args.self_test else "final.json"))}, ensure_ascii=False))
        return 1
    checkpoint = CHECKS / ("historical.json" if args.historical else "self-test.json" if args.self_test else "final.json")
    print(json.dumps({**result, "checkpoint": str(checkpoint)}, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

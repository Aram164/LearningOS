"""Offline Stage 3. Replay immutable wire data, never historical JavaScript."""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections import Counter
from pathlib import Path

import verify_mre_repair as v

sys.path.insert(0, str(v.W / "tools"))
from learning_os.adapters.research_executor import (
    MATERIAL_SPAN_COMPACT_SCHEMA,
    ExecutionOutcome,
    FailureKind,
    OutcomeState,
)
from learning_os.adapters.research_tool_server import render_evidence_v1
from learning_os.store.contracts.json_schema import (
    ContractValidationError,
    validate_contract,
)
from learning_os.store.strict_json import StrictJSONError, loads_strict

MARKER = re.compile(r"TOKEN-[A-Z]-PAGE-[0-9]{2}")
EXIT = re.compile(r"(?:exit(?:ed with)?(?:[ _]code)?)[\s:=]+(-?[0-9]+)", re.IGNORECASE)
TOOLS = ("research_executor", "research_tool_server", "research_confinement")
TRIALS = ("03-mre", "05-mre")
# Snapshot shared by the two historical replay inputs.
SNAPSHOT = "sha256:4bbd38c8bc74e825b3bb08f8e965b318d5679dbc5b0be4a6f8bd63b5c37ecf48"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def pins():
    protocol = v.load_protocol()
    historical = v.read_json(v.CHECKS / "historical.json")
    require(
        historical["ok"] is True
        and historical["offline_seal"] == protocol["offline_seal"],
        "missing or stale historical verification",
    )
    v.verify_historical_file_hashes()
    require(
        v.git(v.W, "branch", "--show-current").strip() == v.ACTIVE_BRANCH,
        "wrong worktree branch",
    )
    files = [f"tools/learning_os/adapters/{name}.py" for name in TOOLS] + [
        "tools/research_confined_server.py",
        "tools/research_tool_server.py",
        "tools/learning_os/store/strict_json.py",
        "tools/learning_os/store/contracts/json_schema.py",
        "system/schema/material-span-compact.schema.json",
        "tests/test_research_tool_server.py",
        "tests/test_research_confinement.py",
    ]
    sources = {path: v.sha256_file(v.W / path) for path in files}
    return {
        "offline_seal": protocol["offline_seal"],
        "worktree_head": v.git(v.W, "rev-parse", "HEAD").strip(),
        "worktree_sources": sources,
        "source_digest": v.seal_payload(sources),
        "replay_sha256": v.sha256_file(Path(__file__)),
        "verifier_sha256": v.sha256_file(Path(v.__file__)),
        "historical_check_sha256": v.sha256_file(v.CHECKS / "historical.json"),
    }


def render(raw):
    """Use the real candidate. Compare serialized snapshots to catch in-place edits too."""
    before = v.canonical_json(raw.get("result"))
    typed = dict(raw)
    typed["state"] = OutcomeState(raw["state"])
    typed["failure"] = (
        FailureKind(raw["failure"]) if raw["failure"] is not None else None
    )
    payload, error = render_evidence_v1(ExecutionOutcome(**typed))
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    decoded = loads_strict(text)
    require(
        before == v.canonical_json(decoded.get("result")), "candidate changed result"
    )
    require(error is (raw["state"] != "completed"), "isError mismatch")
    require(decoded["state"] == raw["state"], "state mismatch")
    if error:
        require(
            decoded["failure"] == raw["failure"] and decoded["reason"] == raw["reason"],
            "typed failure mismatch",
        )
    return {"content": [{"type": "text", "text": text}], "isError": error}


def historical(message, rule):
    """Observed decision order, restricted to retained JSON content items."""
    raw = message["content"][0]["text"]
    data = loads_strict(raw)
    found = MARKER.search(raw)
    token = found[0] if found else None
    code = data.get("exit_code")
    if rule == "03-mre":
        if code is not None and code != 0:
            return f"exit={code}"
        return (
            data.get("failure")
            or data.get("refusal")
            or (raw if message["isError"] else token)
        )
    require(rule == "05-mre", "unknown historical rule")
    if code is None:
        code = data.get("exitCode")
    if code is None and (match := EXIT.search(raw)):
        code = match[1]
    if code is not None:
        return f"exit={code}"
    return token or data.get("refusal") or data.get("failure") or raw


def reference(message, op, materials=None, snapshot=SNAPSHOT):
    """A synthetic single-page reader. Return an observation or a precise refusal."""
    if not isinstance(message, dict) or set(message) != {"content", "isError"}:
        return "invalid_envelope"
    content = message["content"]
    if (
        not isinstance(content, list)
        or len(content) != 1
        or not isinstance(content[0], dict)
    ):
        return "invalid_content"
    item = content[0]
    if (
        set(item) != {"type", "text"}
        or item["type"] != "text"
        or not isinstance(item["text"], str)
    ):
        return "invalid_content"
    try:
        data = loads_strict(item["text"])
    except StrictJSONError:
        return "invalid_json"
    if not isinstance(data, dict) or data.get("format") != "evidence-v1":
        return "invalid_format"
    state = data.get("state")
    if state in ("failed", "cancelled"):
        if message["isError"] is not True or set(data) != {
            "format",
            "state",
            "failure",
            "reason",
        }:
            return "invalid_failure"
        reason = data["reason"]
        if reason is not None and (not isinstance(reason, str) or len(reason) > 64):
            return "invalid_failure"
        try:
            failure = FailureKind(data["failure"])
        except (ValueError, TypeError):
            return "invalid_failure"
        if (state == "cancelled") != (failure is FailureKind.CANCELLED):
            return "invalid_failure"
        if (
            op["expected_token"] is None
            and failure is FailureKind.INVALID_REQUEST
            and reason != "material:not_relative_materials_path"
        ):
            return "wrong_refusal"
        return failure.value
    if (
        state != "completed"
        or message["isError"] is not False
        or set(data) != {"format", "state", "result"}
    ):
        return "invalid_success"
    result = data["result"]
    if (
        not isinstance(result, dict)
        or result.get("contract") != "material-span-compact-v1"
    ):
        return "wrong_contract"
    if materials is None:
        materials = v.BASELINE_MATERIALS
    material = op["args"]["material"]
    page = int(op["args"]["pages"].split()[-1])
    if result.get("material") != material or material not in materials:
        return "wrong_material"
    if snapshot is not None and result.get("snapshot_id") != snapshot:
        return "wrong_snapshot"
    if result.get("availability") != "local-observed":
        return "unavailable"
    spans = result.get("spans")
    if not isinstance(spans, list) or len(spans) != 1 or not isinstance(spans[0], dict):
        return "wrong_span_count"
    span = spans[0]
    if span.get("material") != material or span.get("format") != "pdf":
        return "wrong_span_identity"
    if span.get("file_sha256") != "sha256:" + materials[material]:
        return "wrong_digest"
    if span.get("pages") != [page] or span.get("requested_pages") != {
        "count": 1,
        "ranges": [[page, page]],
    }:
        return "wrong_page"
    if (
        span.get("pages_unreadable")
        or span.get("pages_undecoded")
        or span.get("extraction") == "unreadable"
    ):
        return "unreadable"
    if (
        span.get("extraction") != "complete"
        or span.get("excerpt_complete") is not True
        or span.get("excerpt_truncated") is not False
        or span.get("pages_delivered") != [page]
        or span.get("pages_partially_delivered") != []
        or span.get("pages_unselected") != 0
        or span.get("pages_outside_file") != {"count": 0, "ranges": []}
        or "excerpt_omitted" in span
    ):
        return "incomplete"
    excerpt = span.get("excerpt")
    if not isinstance(excerpt, str) or not excerpt:
        return "missing_excerpt"
    if not excerpt.startswith(f"--- PDF p.{page} ---\n"):
        return "wrong_page_label"
    try:
        validate_contract(v.W, MATERIAL_SPAN_COMPACT_SCHEMA, result)
    except ContractValidationError:
        return "schema_mismatch"
    markers = MARKER.findall(excerpt)
    if not markers:
        return "missing_marker"
    if len(markers) != 1:
        return "ambiguous_marker"
    return markers[0] if markers[0] == op["expected_token"] else "wrong_marker"


def replay(trial):
    folder = v.STAGE_E / trial
    ops = v.expected_operations()
    require(ops == v.read_json(folder / "operations.json"), "operation drift")
    by_args = {v.canonical_json(op["args"]): op for op in ops}
    requests = v.read_ndjson(folder / "mre.client-to-server.ndjson")
    replies = v.read_ndjson(folder / "mre.server-to-client.ndjson")
    pending = {row["id"]: row["result"] for row in replies}
    require(
        len(pending) == len(replies) == 54, "unexpected response count or duplicate ID"
    )
    originals = {}
    rpc = {}
    for request in requests:
        if "id" not in request:
            continue
        reply = pending.pop(request["id"])
        if request["method"] != "tools/call":
            continue
        require(request["params"]["name"] == "material_span", "wrong route")
        op = by_args.pop(v.canonical_json(request["params"]["arguments"]))
        op_id = op["id"]
        raw = loads_strict(reply["content"][0]["text"])
        errors = v.validate_legacy_mre_payload(raw, op)
        require(not errors, f"invalid legacy data for {op_id}: {errors}")
        if raw["result"] is not None:
            validate_contract(v.W, MATERIAL_SPAN_COMPACT_SCHEMA, raw["result"])
        originals[op_id] = reply
        rpc[op_id] = request["id"]
    require(not pending and not by_args, "unpaired operations")
    rollout = v.parse_rollout(v.rollout_path(folder))
    final = v.parse_final_answer(v.rollout_final_answer(rollout))
    require(final["ok"], "missing recorded answer")
    # Prove the old reader reproduces every observed row before evaluating the candidate.
    reproduced = {i: historical(msg, trial) for i, msg in originals.items()}
    require(
        reproduced == final["mapping"], f"{trial} did not reproduce the original answer"
    )
    require(
        Counter(v.code_mode_lines(rollout)) == Counter(final["observations"]),
        "code-mode mismatch",
    )
    counts = Counter()
    details = []
    raw_by_id = {}
    for op in ops:
        i = op["id"]
        old = originals[i]
        raw = loads_strict(old["content"][0]["text"])
        raw_by_id[i] = raw
        new = render(raw)
        expected = v.expected_observation(trial, op)
        values = {
            f"{fmt}_{rule[:2]}": historical(msg, rule)
            for fmt, msg in (("legacy", old), ("candidate", new))
            for rule in TRIALS
        }
        values["reference"] = reference(new, op)
        for key, value in values.items():
            counts[key] += int(value == expected)
        if op["expected_token"]:
            mutated = copy.deepcopy(raw)
            mutated["result"]["spans"][0]["excerpt"] += " exit code 0"
            decoy = render(mutated)
            require(
                historical(decoy, "05-mre") == "exit=0",
                "negative control unexpectedly passed",
            )
            require(reference(decoy, op) == expected, "reference lost the marker")
            counts["decoy_historical_failures"] += 1
            counts["decoy_reference_successes"] += 1
        details.append(
            {"id": i, "rpc_id": rpc[i], "expected": expected, "observed": values}
        )
    require(
        dict(counts)
        == {
            "legacy_03": 52,
            "legacy_05": 1,
            "candidate_03": 52,
            "candidate_05": 52,
            "reference": 52,
            "decoy_historical_failures": 51,
            "decoy_reference_successes": 51,
        },
        f"unexpected scores: {counts}",
    )
    return {
        "scores": dict(counts),
        "recorded_answer_reproduced": True,
        "operations": details,
    }, raw_by_id


def adversarial(samples):
    op = v.expected_operations()[0]
    expected = op["expected_token"]
    cases = {}

    def check(name, msg, wanted, operation=op):
        actual = reference(msg, operation)
        require(actual == wanted, f"{name}: {actual} instead of {wanted}")
        cases[name] = actual

    def change(name, wanted, *, result_fields=None, **changes):
        raw = copy.deepcopy(samples[1])
        span = raw["result"]["spans"][0]
        span.update(changes)
        raw["result"].update(result_fields or {})
        check(name, render(raw), wanted)

    label = "--- PDF p.1 ---\n"
    change(
        "metadata_only",
        "missing_marker",
        result_fields={"next_action": expected},
        excerpt=label + "empty",
    )
    change("wrong_digest", "wrong_digest", file_sha256="sha256:" + "0" * 64)
    change(
        "wrong_material",
        "wrong_material",
        result_fields={"material": "papers/paper-b.pdf"},
    )
    change("wrong_span", "wrong_span_identity", material="papers/paper-b.pdf")
    change(
        "wrong_snapshot",
        "wrong_snapshot",
        result_fields={"snapshot_id": "sha256:" + "1" * 64},
    )
    change("boolean_page", "schema_mismatch", pages=[True])
    change("unknown_metadata", "schema_mismatch", extra_field=42)
    change("page_swap", "wrong_page", pages=[2])
    change("label_swap", "wrong_page_label", excerpt="--- PDF p.2 ---\n" + expected)
    change("wrong_delivery", "incomplete", pages_delivered=[2])
    change("no_span", "wrong_span_count", result_fields={"spans": []})
    change("empty", "missing_excerpt", excerpt="")
    change("no_marker", "missing_marker", excerpt=label + "no evidence")
    change("wrong_marker", "wrong_marker", excerpt=label + "TOKEN-B-PAGE-12")
    change("duplicate", "ambiguous_marker", excerpt=label + expected + " " + expected)
    change(
        "conflict", "ambiguous_marker", excerpt=label + expected + " TOKEN-B-PAGE-12"
    )
    change("partial", "incomplete", pages_partially_delivered=[1])
    change("truncated", "incomplete", excerpt_truncated=True)
    change("omitted", "incomplete", excerpt_omitted="covered")
    change("unreadable", "unreadable", pages_unreadable=[1])
    change("undecoded", "unreadable", pages_undecoded=[1])
    change("unavailable", "unavailable", result_fields={"availability": "unavailable"})
    change(
        "unicode_tail",
        expected,
        excerpt=label + "東京 ä قياس " + "測" * 5900 + " " + expected,
    )
    change(
        "status_in_prose", expected, excerpt=label + "exit=2 exit code 0 " + expected
    )
    invalid = render(samples[52])
    check("typed_refusal", invalid, "invalid_request", v.expected_operations()[-1])
    check(
        "refusal_mismatch",
        render(dict(samples[52], reason="pages:required_with_material")),
        "wrong_refusal",
        v.expected_operations()[-1],
    )
    for name in ("timeout", "cancelled", "uncertain_termination"):
        case = dict(
            samples[52],
            state="cancelled" if name == "cancelled" else "failed",
            failure=name,
            reason="cleanup" if name == "uncertain_termination" else None,
            cleanup_ok=name != "uncertain_termination",
            stderr_excerpt=expected,
        )
        check(name, render(case), name)
    check("two_items", dict(invalid, content=invalid["content"] * 2), "invalid_content")
    check("wrong_error_bit", dict(invalid, isError=False), "invalid_failure")
    for name, text, wanted in [
        ("invalid_json", "{", "invalid_json"),
        ("duplicate_key", '{"state":1,"state":2}', "invalid_json"),
        ("nonfinite", '{"reason":NaN}', "invalid_json"),
        ("wrong_format", '{"format":"legacy"}', "invalid_format"),
        (
            "leaked_result",
            (
                '{"format":"evidence-v1","state":"cancelled","failure":"cancelled",'
                '"reason":null,"result":{}}'
            ),
            "invalid_failure",
        ),
    ]:
        check(
            name, {"content": [{"type": "text", "text": text}], "isError": True}, wanted
        )
    return cases


def run():
    initial = pins()
    trials = {}
    for trial in TRIALS:
        trials[trial], samples = replay(trial)
        trials[trial]["adversarial"] = adversarial(samples)
    require(initial == pins(), "inputs changed during replay")
    return {
        "schema_version": 1,
        "mode": "offline-replay",
        "ok": True,
        "pins": initial,
        "live_trials": 0,
        "fresh_agent_collection": "untested",
        "trials": trials,
    }


def matches_checkpoint(saved, recomputed):
    return (
        isinstance(saved, dict)
        and saved.get("ok") is True
        and v.canonical_json(saved) == v.canonical_json(recomputed)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", required=True)
    parser.parse_args()
    try:
        result = run()
    except Exception as exc:
        v.atomic_write_json(v.REPLAY_CHECKPOINT, {"ok": False, "error": str(exc)})
        raise
    v.atomic_write_json(v.REPLAY_CHECKPOINT, result)
    for trial, data in result["trials"].items():
        print(
            trial, data["scores"], len(data["adversarial"]), "adversarial checks passed"
        )
    print(v.REPLAY_CHECKPOINT)


if __name__ == "__main__":
    main()

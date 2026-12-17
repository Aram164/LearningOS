"""Independent, read-only reconstruction of every attempt before writing the two reports."""

from __future__ import annotations

import contextlib
import json
import re
from collections import Counter

import mre_measure as m
import mre_protocol as p
import verify_mre_repair as v
from run_mre_repair import intact

require = p.require


def usage(events, rollout):
    records = [row["usage"] for row in rollout["token_usage_records"]]
    (totals,) = [e["usage"] for e in events if e["type"] == "turn.completed"]
    require(
        records
        and rollout["turn_context"]
        and rollout["turn_context"].get("model") == v.MODEL
        and rollout["turn_context"].get("effort") == v.EFFORT
        and rollout["session_meta"]["cli_version"] == "0.177.4",
        "runtime pins",
    )
    values = {}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
        values[key] = sum(row[key] for row in records)
        require(values[key] == totals[key], "token usage mismatch")
    values["uncached_input_tokens"] = values["input_tokens"] - values["cached_input_tokens"]
    return dict(values, inferences=len(records), per_inference=records)


def outer(rollout, managed):
    items = rollout["response_items"]
    errors = []
    calls = [i for i in items if i["type"] in ("custom_tool_call", "function_call")]
    require(
        calls and calls[0]["name"] == "exec" and all(c["name"] == "wait" for c in calls[1:]),
        "unexpected outer call",
    )
    script = calls[0]["input"]
    first = script.splitlines()[0]
    if (
        not first.startswith("// @exec:")
        or json.loads(first.split(":", 1)[1]).get("yield_time_ms") != 4500
    ):
        errors.append("outer yield setting")
    refs = set(re.findall(r"tools\.[A-Za-z0-9_]+", script))
    allowed = (
        {"tools.mcp__learningos_research__material_span"}
        if managed
        else {"tools.exec_command", "tools.write_stdin"}
    )
    require(refs <= allowed, "unexpected nested tool")
    if refs != allowed or (
        not managed and not re.search(r"yield_time_ms[\"']?\s*:\s*10000\b", script)
    ):
        errors.append("dispatch or polling instructions")
    outputs = [i for i in items if i["type"] in ("custom_tool_call_output", "function_call_output")]
    require(len(outputs) == len(calls), "missing or duplicate cell output")
    cell = None
    observations = []
    for i, (call, reply) in enumerate(zip(calls, outputs, strict=True)):
        require(call["call_id"] == reply["call_id"], "cell correlation")
        if i:
            args = json.loads(call["arguments"])
            if (
                not cell
                or args.get("cell_id") != cell
                or args.get("yield_time_ms") != 120000
                or args.get("terminate")
            ):
                errors.append("wrong wait target or timeout")
        lines = v.output_text_lines(reply)
        header = lines[0] if lines else ""
        if i < len(calls) - 1:
            match = re.fullmatch(r"Script running with cell ID (\S+)", header)
            if not match or (cell and cell != match[1]):
                errors.append("wrong yielded cell")
            elif match:
                cell = match[1]
        elif header != "Script completed":
            errors.append("unfinished cell")
        if "Output:" in lines:
            observations.extend(lines[lines.index("Output:") + 1 :])
        else:
            errors.append("missing code output")
    if not cell:
        errors.append("outer yield not observed")
    return (
        observations,
        errors,
        {
            "cell_id": cell,
            "waits": len(calls) - 1,
            "script_sha256": v.sha256_bytes(script.encode()),
            "native_handle_basis": None
            if managed
            else "polling source and delivered delayed results, no complete handle map",
        },
    )


def delivered(events, ops, ledger, materials, wire):
    managed = wire is not None
    kind = "mcp_tool_call" if managed else "command_execution"
    lookup = {v.canonical_json(op["args"]): op for op in ops}
    active = {}
    observed = {}
    for event in events:
        item = event.get("item", {})
        if not item or item.get("type") in ("agent_message", "reasoning", "error"):
            continue
        require(item["type"] == kind, "unexpected provider tool")
        identity = item["id"]
        if event["type"] == "item.started":
            require(identity not in active and item["status"] == "in_progress", "duplicate start")
            active[identity] = item
            continue
        require(event["type"] == "item.completed" and identity in active, "unpaired completion")
        started = active.pop(identity)
        if managed:
            require(
                item["server"] == "learningos_research"
                and item["tool"] == "material_span"
                and item["arguments"] == started["arguments"],
                "MCP arguments",
            )
            args = item["arguments"]
        else:
            require(started["command"] == item["command"], "changed native command")
            command, error = v.parse_native_command(item["command"])
            require(not error, error)
            args = v.args_from_native_inner(command)
            require(args and v.native_inner_matches(command, args), "native arguments")
        op = lookup.pop(v.canonical_json(args))
        i = op["id"]
        expected = op["expected_token"]
        require(item["status"] == ("completed" if expected else "failed"), "wrong terminal status")
        if managed:
            content = item["result"]["content"]
            require(
                item["error"] is None
                and len(content) == 1
                and content[0]["type"] == "text"
                and content[0]["text"] == wire[i]["text"],
                "MCP wire vs provider disagreement",
            )
        else:
            stdout = item["aggregated_output"]
            if expected:
                require(
                    item["exit_code"] == 0
                    and v.sha256_bytes(stdout.encode()) == ledger[i]["stdout_sha256"],
                    "native child vs provider disagreement",
                )
                payload = {
                    "format": "evidence-v1",
                    "state": "completed",
                    "result": p.replay.loads_strict(stdout),
                }
                message = {
                    "isError": False,
                    "content": [{"type": "text", "text": v.canonical_json(payload)}],
                }
                require(
                    p.replay.reference(message, op, materials, snapshot=None) == expected,
                    "native evidence mismatch",
                )
            else:
                require(
                    item["exit_code"] == 2 and stdout.startswith("los: INVALID_REQUEST:"),
                    "wrong CLI refusal",
                )
        observed[i] = identity
    require(
        not lookup and not active and len(observed) == len(set(observed.values())) == 52,
        "delivery incomplete",
    )
    return observed


def score(ops, managed, visible, answer):
    parsed = v.parse_final_answer(answer)
    mapping = parsed.get("mapping", {})
    errors = []
    if not parsed["ok"]:
        errors.append("malformed or incomplete final answer")
    if len(visible) != 52 or Counter(visible) != Counter(parsed["observations"]):
        errors.append("visible and final rows differ")
    labels = {}
    for op in ops:
        ident = op["id"]
        expected = v.expected_observation("trial-mre" if managed else "trial-native", op)
        label = f"{ident}|{expected}"
        labels[ident] = {
            "expected": expected,
            "actual": mapping.get(ident),
            "visible": visible.count(label) == 1,
            "collected": visible.count(label) == 1 and mapping.get(ident) == expected,
        }
    count = sum(row["collected"] for row in labels.values())
    if count != 52:
        errors.append("evidence projection or copy failure")
    return labels, count, errors


def assess(out, spec, protocol):
    live = protocol["live"]
    cap = live["selected_cap"]
    managed = p.managed(spec)
    intact(out, {"spec": spec, "cap": cap, "seal": protocol["live_seal"]})
    require(v.sha256_file(out / "prompt.txt") == live["prompt_sha256"][spec["tag"]], "prompt drift")
    p.verify_launch(out, p.load(out / "startup.json")["argv"], managed, cap)
    fixture = p.load(out / "fixture-manifest.json")
    recipe = p.load(p.ANSWER) if spec["workload"] == "B" else p.recipe()
    require(
        v.seal_payload(recipe) == live["fixtures"][spec["workload"]]
        and fixture["materials"] == recipe["materials"],
        "fixture drift",
    )
    ops = recipe["operations"]
    info = m.ledger(out, ops, managed, cap if managed else 52)
    wire = m.wire(out, ops, fixture["materials"], cap) if managed else None
    events = v.read_ndjson(out / "provider.stdout.jsonl")
    rollout = v.parse_rollout(v.rollout_path(out))
    totals = usage(events, rollout)
    ids = delivered(events, ops, info["ledger_by_op"], fixture["materials"], wire)
    visible, errors, cell = outer(rollout, managed)
    answer = v.provider_final_answer(events)
    require(v.rollout_final_answer(rollout) == answer, "rollout vs provider answer mismatch")
    rows, count, issues = score(ops, managed, visible, answer)
    errors.extend(issues)
    for i, row in rows.items():
        row.update(
            provider_id=ids[i],
            rpc_id=wire[i]["rpc_id"] if managed else None,
            child=info["ledger_by_op"].get(i),
        )
    return dict(
        spec,
        complete=not errors,
        errors=errors,
        collected=count,
        requested=len(ops),
        launched=info["starts"],
        terminal=len(ids),
        delivered=len(ids),
        duplicate_starts=0,
        peak=info["peak_live_children"],
        unaccounted=[i for i, r in rows.items() if not r["collected"]],
        observations=rows,
        usage=totals,
        resources=m.resources(out),
        outer=cell,
    )


def decision(results):
    if any("blocked" in r for r in results):
        return "HOLD — incomplete or unsafe evidence", []
    if len(results) < 4:
        if len(results) == 2 and not results[0]["complete"]:
            return "HOLD — MRE failed on A. Stop before B", []
        return "INCOMPLETE — no adoption decision", []
    if not all(r["complete"] for r in results if p.managed(r)):
        return "HOLD — keep polling and archive the failed managed case", []
    if not all(r["complete"] for r in results):
        return "REVIEW — reproduce the polling failure on a separately approved matched pair", []
    pairs = []
    for managed, native in ((results[0], results[1]), (results[3], results[2])):
        a, b = managed["resources"], native["resources"]
        memory = (
            a["peak_rss_bytes"] / b["peak_rss_bytes"]
            if a["rss_comparable"] and b["rss_comparable"]
            else None
        )
        wall = a["wall_s"] / b["wall_s"]
        children = managed["peak"] / native["peak"]
        pairs.append(
            {
                "workload": managed["workload"],
                "rss_ratio": memory,
                "wall_ratio": wall,
                "child_ratio": children,
                "qualifies": memory is not None
                and memory <= 0.75
                and wall <= 1.5
                and children <= 0.5,
            }
        )
    if all(pair["qualifies"] for pair in pairs):
        return "REVIEW — measured resource benefits merit follow-up", pairs
    return "HOLD — prefer native polling for routine use", pairs


def final():
    protocol = p.verify_live()
    planned = p.order()
    results = []
    extra = (
        {d.name for d in v.ATTEMPTS.iterdir()} - {s["tag"] for s in planned}
        if v.ATTEMPTS.exists()
        else set()
    )
    require(not extra, "unplanned attempt directories")
    for spec in planned:
        out = v.ATTEMPTS / spec["tag"]
        if not out.exists():
            continue
        try:
            require(
                spec["attempt"] == len(results) + 1 and not any("blocked" in r for r in results),
                "invalid order",
            )
            require(spec["attempt"] < 3 or results[0]["complete"], "stop rule violated")
            row = assess(out, spec, protocol)
        except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError) as exc:
            row = dict(spec, complete=False, blocked=str(exc)[:500])
            row["reported_usage"] = []
            with contextlib.suppress(ValueError, OSError):
                for event in v.read_ndjson(out / "provider.stdout.jsonl"):
                    if event.get("type") == "turn.completed":
                        row["reported_usage"].append(event.get("usage"))
            row["recorded_starts"] = None
            with contextlib.suppress(ValueError, OSError):
                if (out / "children.jsonl").exists():
                    row["recorded_starts"] = sum(
                        x.get("event") == "start" for x in v.read_ndjson(out / "children.jsonl")
                    )
        results.append(row)
    verdict, pairs = decision(results)
    costs = {}
    for route in ("mre-evidence-v1", "native-polling"):
        group = [r for r in results if r["route"] == route]
        n = sum(r["complete"] for r in group)
        known = all("usage" in r for r in group)
        totals = (
            {
                k: sum(r["usage"][k] for r in group)
                for k in (
                    "cached_input_tokens",
                    "uncached_input_tokens",
                    "output_tokens",
                    "reasoning_output_tokens",
                    "inferences",
                )
            }
            if known
            else None
        )
        costs[route] = {
            "attempts": len(group),
            "completed": n,
            "total": totals,
            "per_complete": {k: x / n for k, x in totals.items()} if n and known else None,
        }
    report = {
        "decision": verdict,
        "pairs": pairs,
        "cost": costs,
        "attempts": results,
        "planned": 4,
        "live_seal": protocol["live_seal"],
        "deployment_authorized": False,
    }
    p.save(v.RESULTS_PATH, report)
    lines = [
        "# MRE comparison",
        "",
        verdict,
        "",
        f"{len(results)} of 4 attempts recorded. Deployment remains closed.",
        "",
        "| Trial | Collected | Peak children | Wall seconds | Peak sampled RSS MiB |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in results:
        stats = row.get("resources")
        if stats:
            lines.append(
                f"| {row['tag']} | {row['collected']}/52 | {row['peak']} | {stats['wall_s']:.2f} | {stats['peak_rss_bytes'] / 2**20:.1f} |"
            )
        else:
            lines.append(f"| {row['tag']} | Blocked | — | — | — |")
    lines += [
        "",
        "A and B are distinct synthetic challenges. Summed RSS can double-count shared pages. "
        "These runs cannot establish crash recovery, production reliability or a monetary cost.",
        "",
        "[Per-operation evidence, errors and token accounting](MRE-REPAIR-RESULTS.json)",
        "",
    ]
    for row in results:
        for reason in [row["blocked"]] if "blocked" in row else row["errors"]:
            lines.append(f"- {row['tag']} — {reason}")
    lines.extend(
        [
            "",
            "The managed route caps child processes and refuses invalid paths before launch. "
            "Native polling remains the comparison route. A completed transport response only earns credit "
            "when the same observation appears in code mode and in the final answer.",
            "",
        ]
    )
    v.atomic_write_text(v.DECISION_PATH, "\n".join(lines))
    checkpoint = {
        "ok": not any("blocked" in r for r in results),
        "live_seal": protocol["live_seal"],
        "results_sha256": v.sha256_file(v.RESULTS_PATH),
        "decision_sha256": v.sha256_file(v.DECISION_PATH),
        "attempts": len(results),
        "decision": verdict,
    }
    p.save(v.FINAL_CHECKPOINT, checkpoint)
    return checkpoint

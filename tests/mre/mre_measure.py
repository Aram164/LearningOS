"""Bounded observation of one disposable process tree and direct MCP transport."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import selectors
import signal
import subprocess
import threading
import time
from collections import Counter
from statistics import median

import mre_protocol as p
import verify_mre_repair as v

from learning_os.adapters.research_tool_server import EVIDENCE_V1_TOOL_DESCRIPTION

require = p.require
clock = time.monotonic_ns


def pressure():
    raw = subprocess.check_output(["/usr/bin/memory_pressure", "-Q"], text=True, timeout=5)
    match = re.search(r"free percentage:\s*(\d+)%", raw, re.I)
    require(match and 25 <= int(match[1]) <= 100, "memory pressure unsafe or unreadable")
    return {"time_monotonic_ns": clock(), "free_percent": int(match[1])}


def census():
    text = subprocess.check_output(
        ["/bin/ps", "-axo", "pid=,ppid=,pgid=,rss="], text=True, timeout=4
    )
    rows = {}
    for line in text.splitlines():
        if line.strip():
            pid, parent, group, kib = map(int, line.split())
            rows[pid] = {"pid": pid, "ppid": parent, "pgid": group, "rss_bytes": kib * 1024}
    require(os.getpid() in rows, "process census incomplete")
    return rows


def descendants(rows, tracked, group):
    owned = {pid for pid, row in rows.items() if pid in tracked or row["pgid"] == group}
    while True:
        extra = {pid for pid, row in rows.items() if row["ppid"] in owned} - owned
        if not extra:
            return [rows[pid] for pid in sorted(owned)]
        owned.update(extra)


class Monitor:
    def __init__(self, proc, ledger, cap):
        self.proc = proc
        self.ledger = ledger
        self.cap = cap
        self.seen = {proc.pid}
        self.samples = []
        self.pressures = []
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.worker, daemon=True)

    def sample(self):
        rows = census()
        active = set()
        for line in self.ledger.read_bytes().splitlines(keepends=True):
            if not line.endswith(b"\n"):
                continue
            row = json.loads(line)
            self.seen.add(row["pid"])
            if row["event"] == "start":
                active.add(row["pid"])
            elif row["event"] == "exit":
                active.discard(row["pid"])
        require(len(active) <= self.cap, "observed process cap breach")
        members = descendants(rows, self.seen, self.proc.pid)
        self.seen.update(m["pid"] for m in members)
        return {"time_monotonic_ns": clock(), "members": members}

    def worker(self):
        try:
            while not self.stop.is_set():
                tick = time.monotonic()
                self.samples.append(self.sample())
                if len(self.samples) % 20 == 1:
                    self.pressures.append(pressure())
                self.stop.wait(max(0, 0.25 - (time.monotonic() - tick)))
        except Exception as exc:
            self.error = str(exc)
            if self.proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, signal.SIGTERM)

    def finish(self, out):
        self.stop.set()
        self.thread.join(timeout=12)
        require(not self.thread.is_alive(), "process sampler did not stop")
        p.save(out / "samples.json", self.samples)
        p.save(out / "pressure.json", self.pressures)
        residual = []
        for _ in range(16):
            residual.append(self.sample())
            if not residual[-1]["members"]:
                break
            time.sleep(0.25)
        p.save(out / "cleanup.json", residual)
        require(not residual[-1]["members"], "residual processes")
        require(self.error is None, self.error)
        require(any(s["members"] for s in self.samples), "no live census")


@contextlib.contextmanager
def measured(argv, env, ws, ledger, out, cap, direct):
    before = pressure()
    census()
    p.save(out / "startup.json", {"pressure": before, "argv": argv})
    start = clock()
    with (
        (out / "provider.stderr.log").open("xb") as err,
        (out / "provider.stdout.jsonl").open("xb") as stdout,
    ):
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if direct else stdout,
            stderr=err,
            env=env,
            cwd=ws.data_root,
            start_new_session=True,
            bufsize=0,
        )
        monitor = Monitor(proc, ledger, cap)
        try:
            monitor.thread.start()
            yield proc
            require(proc.wait(timeout=15) == 0, "abnormal process exit")
        finally:
            if proc.poll() is None:
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, sig)
                    try:
                        proc.wait(timeout=6)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    pipe.close()
            p.save(
                out / "process.json",
                {
                    "returncode": proc.returncode,
                    "root_pid": proc.pid,
                    "wall_s": (clock() - start) / 1e9,
                },
            )
            monitor.finish(out)


def resources(out):
    samples = p.load(out / "samples.json")
    cleanup = p.load(out / "cleanup.json")
    process = p.load(out / "process.json")
    checks = p.load(out / "pressure.json")
    require(
        process["returncode"] == 0 and cleanup and cleanup[-1]["members"] == [], "cleanup or exit"
    )
    require(checks and all(s["free_percent"] >= 25 for s in checks), "pressure evidence")
    require(samples and any(s["members"] for s in samples), "no process samples")
    totals = [sum(m["rss_bytes"] for m in s["members"]) for s in samples]
    gaps = [
        (b["time_monotonic_ns"] - a["time_monotonic_ns"]) / 1e9
        for a, b in zip(samples, samples[1:], strict=False)
    ]
    require(all(g > 0 for g in gaps), "nonmonotonic samples")
    root = process["root_pid"]
    children = {r["pid"] for r in v.read_ndjson(out / "children.jsonl") if r["event"] == "start"}
    child_peak = max(
        sum(m["rss_bytes"] for m in s["members"] if m["pid"] in children) for s in samples
    )
    comparable = (
        max(gaps, default=10) <= 1
        and len(samples) * 0.25 >= process["wall_s"] * 0.8
        and any(m["pid"] == root for s in samples for m in s["members"])
        and child_peak > 0
    )
    return {
        "sample_count": len(samples),
        "sampling_ms": 250,
        "peak_rss_bytes": max(totals),
        "peak_observed_child_rss_bytes": child_peak,
        "rss_comparable": comparable,
        "wall_s": process["wall_s"],
        "residual": 0,
        "min_free_percent": min(s["free_percent"] for s in checks),
    }


class Client:
    def __init__(self, proc):
        self.proc = proc
        self.buf = bytearray()
        self.deadline = time.monotonic() + 180

    def send(self, method, params, rpc_id=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if rpc_id is not None:
            msg["id"] = rpc_id
        data = memoryview((v.canonical_json(msg) + "\n").encode())
        while data:
            written = self.proc.stdin.write(data)
            require(written, "short write")
            data = data[written:]

    def receive(self):
        while b"\n" not in self.buf:
            left = self.deadline - time.monotonic()
            require(left > 0, "MCP deadline")
            with selectors.DefaultSelector() as selector:
                selector.register(self.proc.stdout, selectors.EVENT_READ)
                require(selector.select(left), "timed out waiting for MCP")
            block = os.read(self.proc.stdout.fileno(), 65536)
            require(block, "MCP closed before reply")
            self.buf.extend(block)
            require(len(self.buf) <= 1048576, "oversized MCP reply")
        line, _, self.buf = self.buf.partition(b"\n")
        msg = p.replay.loads_strict(line)
        require(msg["jsonrpc"] == "2.0" and "result" in msg and "error" not in msg, "MCP error")
        return msg["id"], msg["result"]


def discovery(init, listing):
    require(init["instructions"] == EVIDENCE_V1_TOOL_DESCRIPTION, "wrong MCP format instructions")
    tools = listing["tools"]
    require(
        len(tools) == 1
        and tools[0]["name"] == "material_span"
        and tools[0]["description"] == init["instructions"]
        and tools[0]["annotations"]
        == {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "MCP discovery or annotations changed",
    )


def direct_batch(proc, ops, out):
    client = Client(proc)
    client.send(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "offline-profile", "version": "1"},
        },
        0,
    )
    key, init = client.receive()
    require(key == 0, "initialization id")
    client.send("notifications/initialized", {})
    client.send("tools/list", {}, 1)
    key, listing = client.receive()
    require(key == 1, "discovery id")
    discovery(init, listing)
    sent = {}
    done = {}
    for op in ops:
        ident = op["id"]
        sent[ident] = clock()
        client.send("tools/call", {"name": "material_span", "arguments": op["args"]}, ident + 1)
    for _ in ops:
        key, reply = client.receive()
        ident = key - 1
        require(ident in sent and ident not in done, "unpaired profile reply")
        done[ident] = clock()
        op = ops[ident - 1]
        require(
            p.replay.reference(reply, op, snapshot=None)
            == v.expected_observation("profile-mre", op),
            "incorrect direct result",
        )
    proc.stdin.close()
    p.save(out / "timings.json", {"sent": sent, "done": done})


def wire(out, ops, materials, cap):
    (start,) = [
        e for e in v.read_ndjson(out / "mre.events.jsonl") if e["event"] == "process_started"
    ]
    p.check_argv(start["argv"], cap)
    outgoing = v.read_ndjson(out / "mre.server-to-client.ndjson")
    replies = {r["id"]: r["result"] for r in outgoing}
    require(len(replies) == len(outgoing) == 54, "missing/duplicate MCP responses")
    incoming = v.read_ndjson(out / "mre.client-to-server.ndjson")
    require(
        Counter(m["method"] for m in incoming)
        == {"initialize": 1, "notifications/initialized": 1, "tools/list": 1, "tools/call": 52},
        "MCP methods",
    )
    lookup = {v.canonical_json(o["args"]): o for o in ops}
    observed = {}
    setup = {}
    for msg in incoming:
        if msg["method"] == "notifications/initialized":
            continue
        result = replies.pop(msg["id"])
        if msg["method"] != "tools/call":
            setup[msg["method"]] = result
            continue
        require(msg["params"]["name"] == "material_span", "wrong tool")
        op = lookup.pop(v.canonical_json(msg["params"]["arguments"]))
        value = p.replay.reference(result, op, materials, snapshot=None)
        require(value == v.expected_observation("trial-mre", op), "bad evidence or refusal")
        observed[op["id"]] = {"rpc_id": msg["id"], "text": result["content"][0]["text"]}
    discovery(setup["initialize"], setup["tools/list"])
    require(not lookup and not replies, "missing calls")
    return observed


def ledger(out, ops, managed, cap):
    errors = []
    info = v.analyze_children_ledger(
        out, ops, p.load(out / "fixture-manifest.json"), managed=managed, errors=errors
    )
    entries = info["ledger_by_op"]
    require(
        not errors
        and not info["duplicate_start_keys"]
        and not info["unexpected_start_keys"]
        and info["starts"] == info["exits"] == len(entries) == (51 if managed else 52)
        and info["peak_live_children"] <= cap,
        f"invalid child ledger: {errors[:2]}",
    )
    for op in ops:
        if managed and op["expected_token"] is None:
            require(op["id"] not in entries, "MRE must refuse before launch")
            continue
        entry = entries[op["id"]]
        require(
            entry["returncode"] == (0 if op["expected_token"] else 2)
            and entry["token"] == op["expected_token"]
            and entry["duration_s"] >= op["delay_s"],
            "exit status, marker or delay differs",
        )
    return info


def profile_score(out, spec):
    name, cap = spec["name"], spec["cap"]
    ops = v.expected_operations()
    if name == "ordinary":
        for op in ops:
            op["delay_s"] = 0
    replies = wire(out, ops, v.BASELINE_MATERIALS, cap)
    info = ledger(out, ops, True, cap)
    times = p.load(out / "timings.json")
    sent, done = times["sent"], times["done"]
    require(set(sent) == set(done) == {str(i) for i in range(1, 53)}, "incomplete timings")
    require(all(replies[i]["rpc_id"] == i + 1 for i in replies), "profile id mismatch")
    delays = sorted((done[k] - sent[k]) / 1e9 for k in sent)
    queue = {
        str(i): (row["start_monotonic_ns"] - sent[str(i)]) / 1e9
        for i, row in info["ledger_by_op"].items()
    }
    require(min(delays) > 0 and min(queue.values()) >= 0, "inconsistent profile times")
    require(
        all(row["exit_monotonic_ns"] <= done[str(i)] for i, row in info["ledger_by_op"].items()),
        "reply preceded child exit",
    )
    stats = resources(out)
    return {
        "ok": True,
        "name": name,
        "cap": cap,
        "wall_s": (max(done.values()) - min(sent.values())) / 1e9,
        "p50_s": median(delays),
        "p95_s": delays[math.ceil(0.95 * len(delays)) - 1],
        "dispatch_to_child_start_s": queue,
        "intervals_ns": info["intervals"],
        "peak": info["peak_live_children"],
        "output_bytes": sum(row["stdout_bytes"] for row in info["ledger_by_op"].values()),
        "cap_violations": 0,
        "verified": 52,
        "resources": stats,
    }

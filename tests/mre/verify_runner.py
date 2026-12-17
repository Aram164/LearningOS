"""Offline driver checks. No process launches, Codex requests or live evidence writes."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mre_assessment as a
import mre_measure as m
import mre_protocol as p
import run_mre_repair as runner
import verify_mre_repair as v


class DriverChecks(unittest.TestCase):
    def test_live_config_without_provider(self):
        mre, stage = p.helpers()
        with tempfile.TemporaryDirectory(dir="/private/tmp") as tmp:
            base = Path(tmp)
            (base / ".codex").mkdir()
            (base / ".codex/auth.json").write_text("{}")
            for managed in (True, False):
                out = base / str(managed)
                out.mkdir()
                ws, manifest, ledger, _ = p.fixture(out, None)
                p.save(out / "fixture-manifest.json", manifest)
                schema = out / "output.schema.json"
                p.save(schema, stage.SCHEMA)
                with patch.object(Path, "home", return_value=base):
                    mre.write_codex_home(
                        out / "home",
                        ws,
                        model=v.MODEL,
                        effort=v.EFFORT,
                        with_mre=managed,
                        server_extra_args=p.flags(16) if managed else (),
                        trace_dir=out,
                        tool_timeout_sec=v.MCP_TIMEOUT_S,
                    )
                (out / "home/config.toml").rename(out / "codex-config.toml")
                argv = stage.codex_command(ws, ledger, ws.scratch / "native-tmp", managed, schema)
                p.verify_launch(out, argv, managed, 16)
                argv.remove("code_mode_only")
                with self.assertRaises((IndexError, ValueError)):
                    p.verify_launch(out, argv, managed, 16)

    def test_derangement(self):
        a, b = p.recipe(), p.recipe(42)
        self.assertEqual(a["materials"], v.BASELINE_MATERIALS)
        self.assertEqual(b, p.recipe(42))
        self.assertEqual(len(set(b["materials"].values())), 4)
        for old, new in zip(a["operations"][:-1], b["operations"][:-1], strict=True):
            self.assertNotEqual(old["expected_token"], new["expected_token"])
            self.assertEqual(old["args"], new["args"])
        self.assertEqual(b["operations"][-1], a["operations"][-1])
        for spec in p.order():
            self.assertNotIn("TOKEN-A-PAGE-01", p.prompt(spec))

    def test_profile_selection(self):
        metrics = [
            dict(name=n, cap=c, ok=True, wall_s=t)
            for n, times in [("ordinary", [5, 5.25, 8]), ("delayed", [89, 52, 40])]
            for c, t in zip(p.CAPS, times, strict=True)
        ]
        self.assertEqual(p.extra_caps(metrics), (16, 8))
        with self.assertRaises(ValueError):
            p.select_cap(metrics)
        metrics.extend([metrics[i].copy() for i in [1, 0, 4, 3]])
        self.assertEqual(p.select_cap(metrics)["selected_cap"], 16)
        metrics[-1]["ok"] = False
        with self.assertRaises(ValueError):
            p.select_cap(metrics)

    def test_profile_roundtrip_and_freeze(self):
        def fake_profile(out, spec):
            return dict(
                spec, ok=True, wall_s={8: 8, 16: 5, 24: 7}[spec["cap"]], intervals_ns=[(1, 2)]
            )

        def fake_execute(out, spec, cap):
            out.mkdir(parents=True)
            for name in ("before", "after"):
                p.save(out / (name + ".json"), {})
            p.save(
                out / "request.json",
                dict(spec=spec, cap=cap, seal=v.load_protocol()["offline_seal"]),
            )
            p.save(out / "status.json", dict(state="finished", digest=runner.evidence_digest(out)))

        protocol = v.load_protocol()
        protocol.update(live=None, live_seal=None)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(v, "PROTOCOL_PATH", Path(tmp) / "protocol.json"),
            patch.object(v, "PROFILE_CHECKPOINT", Path(tmp) / "profile.json"),
            patch.object(v, "PROFILES", Path(tmp) / "profiles"),
            patch.object(v, "ATTEMPTS", Path(tmp) / "attempts"),
            patch.object(p, "PINS", Path(tmp) / "pins.json"),
            patch.object(p, "ANSWER", Path(tmp) / "private" / "answer.json"),
            patch.object(p, "verify_offline", return_value={"source_digest": "fixture"}),
            patch.object(m, "pressure"),
            patch.object(m, "census"),
            patch.object(m, "profile_score", side_effect=fake_profile),
            patch.object(runner, "execute", side_effect=fake_execute) as submit,
        ):
            p.save(v.PROTOCOL_PATH, protocol)
            self.assertEqual(runner.profiles(True)["selected_cap"], 16)
            self.assertEqual(runner.freeze()["cap"], 16)
            self.assertEqual(submit.call_count, 6)
            self.assertEqual(p.verify_live()["live"]["selected_cap"], 16)
            with self.assertRaises(ValueError):
                runner.freeze()
            p.save(p.ANSWER, {})
            with self.assertRaises(ValueError):
                p.verify_live()

    def test_tree(self):
        rows = {i: dict(pid=i, ppid=i - 1, pgid=i) for i in (1, 9, 10, 11, 45)}
        self.assertEqual([x["pid"] for x in m.descendants(rows, {9}, 9)], [9, 10, 11])

    def test_replay_historical_scoring(self):
        ops = v.expected_operations()
        for trial, count in (("02-polling", 52), ("08-polling", 52), ("03-mre", 52), ("05-mre", 1)):
            path = v.STAGE_E / trial
            managed = trial.endswith("mre")
            led = m.ledger(path, ops, managed, 8 if managed else 52)
            events = v.read_ndjson(path / "provider.stdout.jsonl")
            rollout = v.parse_rollout(v.rollout_path(path))
            self.assertEqual(a.usage(events, rollout)["inferences"], 3)
            visible, errors, cell = a.outer(rollout, managed)
            self.assertEqual(errors, [])
            self.assertEqual(cell["waits"], 1)
            answer = v.rollout_final_answer(rollout)
            self.assertEqual(a.score(ops, managed, visible, answer)[1], count)
            if not managed:
                self.assertEqual(
                    len(a.delivered(events, ops, led["ledger_by_op"], v.BASELINE_MATERIALS, None)),
                    52,
                )
        with self.assertRaises(ValueError):
            m.ledger(v.STAGE_E / "06-polling", ops, False, 52)

    def test_transformed_mcp_correlation(self):
        # Recreate candidate envelopes in private scratch. Never alter historical evidence.
        source = v.STAGE_E / "03-mre"
        ops = v.expected_operations()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in (
                "mre.client-to-server.ndjson",
                "mre.server-to-client.ndjson",
                "mre.events.jsonl",
                "provider.stdout.jsonl",
            ):
                rows = v.read_ndjson(source / name)
                for row in rows:
                    if row.get("event") == "process_started":
                        row["argv"].extend(p.flags(8))
                    result = row.get("result")
                    if result and "instructions" in result:
                        result["instructions"] = m.EVIDENCE_V1_TOOL_DESCRIPTION
                    if result and "tools" in result:
                        result["tools"][0]["description"] = m.EVIDENCE_V1_TOOL_DESCRIPTION
                    if result and "content" in result:
                        row["result"] = p.replay.render(json.loads(result["content"][0]["text"]))
                    item = row.get("item", {})
                    if item.get("result") and item["type"] == "mcp_tool_call":
                        content = item["result"]["content"]
                        item["result"]["content"] = p.replay.render(json.loads(content[0]["text"]))[
                            "content"
                        ]
                (out / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
            wire = m.wire(out, ops, v.BASELINE_MATERIALS, 8)
            events = v.read_ndjson(out / "provider.stdout.jsonl")
            self.assertEqual(len(a.delivered(events, ops, {}, v.BASELINE_MATERIALS, wire)), 52)
            wire[1]["text"] = "wrong"
            with self.assertRaises(ValueError):
                a.delivered(events, ops, {}, v.BASELINE_MATERIALS, wire)

    def test_resume_and_stop(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(v, "ATTEMPTS", Path(tmp)),
            patch.object(p, "verify_live", return_value={"live": {"selected_cap": 8}}),
            patch.object(runner, "profiles"),
            patch.object(m, "pressure"),
            patch.object(m, "census"),
            patch.object(a, "final", return_value={"ok": True}),
            patch.object(a, "assess", return_value={"complete": False, "collected": 1}),
            patch.object(runner, "execute", side_effect=lambda path, *args: path.mkdir()) as submit,
        ):
            runner.launch()
            self.assertEqual(submit.call_count, 2)
            runner.launch()
            self.assertEqual(submit.call_count, 2)
            (Path(tmp) / "alien").mkdir()
            with self.assertRaises(ValueError):
                runner.launch()

    def test_abort_tampered(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            p.save(out / "status.json", {"state": "started"})
            with self.assertRaises(ValueError):
                runner.intact(out, {})
            for name in ("before", "after", "request"):
                p.save(out / (name + ".json"), {})
            p.save(
                out / "status.json", {"state": "finished", "digest": runner.evidence_digest(out)}
            )
            runner.intact(out, {})
            p.save(out / "request.json", {"new": 1})
            with self.assertRaises(ValueError):
                runner.intact(out, {"new": 1})

    def test_decision_and_reports(self):
        rows = [
            dict(
                spec,
                complete=True,
                errors=[],
                collected=52,
                peak=8 if p.managed(spec) else 52,
                resources={
                    "peak_rss_bytes": 50 if p.managed(spec) else 100,
                    "rss_comparable": True,
                    "wall_s": 40,
                },
                usage=dict(
                    cached_input_tokens=20,
                    uncached_input_tokens=10,
                    output_tokens=3,
                    reasoning_output_tokens=1,
                    inferences=3,
                ),
            )
            for spec in p.order()
        ]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(v, "ATTEMPTS", Path(tmp) / "attempts"),
            patch.object(v, "RESULTS_PATH", Path(tmp) / "result.json"),
            patch.object(v, "FINAL_CHECKPOINT", Path(tmp) / "final.json"),
            patch.object(v, "DECISION_PATH", Path(tmp) / "decision.md"),
            patch.object(p, "verify_live", return_value={"live_seal": "fixture"}),
            patch.object(a, "assess", side_effect=rows),
        ):
            for spec in p.order():
                (v.ATTEMPTS / spec["tag"]).mkdir(parents=True)
            self.assertEqual(a.final()["attempts"], 4)
            self.assertEqual(
                p.load(v.RESULTS_PATH)["cost"]["native-polling"]["per_complete"]["output_tokens"], 3
            )
            self.assertTrue(v.DECISION_PATH.exists())
        self.assertTrue(a.decision(rows)[0].startswith("REVIEW"))
        rows[0]["resources"]["rss_comparable"] = False
        self.assertTrue(a.decision(rows)[0].startswith("HOLD"))
        rows[0]["complete"] = False
        self.assertIn("Stop before B", a.decision(rows[:2])[0])


if __name__ == "__main__":
    unittest.main()

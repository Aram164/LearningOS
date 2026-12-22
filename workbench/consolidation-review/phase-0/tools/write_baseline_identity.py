#!/usr/bin/python3
"""Phase 0, step 0A: write the identity and protection record from measured values.

Standard library only. Reads: Git references and status, saved before-images,
the installed plugin's files and the baseline pair's manifest identity. Writes one
file, the record. Stops without writing if a protected value has moved.
"""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
LIVE = HOME / "Desktop/semestercontext/LearningOS"
FINAL = HOME / "Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAMPAIGN = HOME / "Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
CANDIDATE = Path("/private/tmp/los-consolidation-2026-12-21")
EXPECTED = {"core": "86124cfe8c33845ce9495f8f74c069b4fc8a430d",
            "ui": "91b8ff80fdbdce21cd517fc1bfafa4de3ce46645"}
EXPECTED_PLUGIN = {"main.js": "6ddd4122", "styles.css": "30b679b6", "manifest.json": "972d09e5",
                   "build-info.json": "b0cc941a"}
EXPECTED_COPILOT = "84aa750e"


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))}
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True, env=env).stdout.strip()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def worktrees(repo: Path) -> list[str]:
    return git(repo, "worktree", "list", "--porcelain").splitlines()


def hook_settings(repo: Path) -> dict:
    config = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), "config", "--get", "core.hooksPath"],
                            capture_output=True, text=True)
    installed = sorted(p.name for p in (repo / ".git/hooks").glob("*") if not p.name.endswith(".sample")) \
        if (repo / ".git/hooks").is_dir() else []
    return {"core.hooksPath": config.stdout.strip() or None, "hooks_dir_entries_non_sample": installed}


problems = []
record = {
    "schema": "architecture-consolidation/baseline-identity/1",
    "recorded_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    "purpose": "The protected baseline of the architecture-consolidation campaign, measured in Phase 0.",
    "core": {
        "sha": EXPECTED["core"], "origin_main": git(LIVE / "repository", "rev-parse", "origin/main"),
        "live_checkout": {"path": str(LIVE / "repository"), "head": git(LIVE / "repository", "rev-parse", "HEAD"),
                          "role": "live Obsidian vault, Git common directory of every Core worktree"},
        "baseline_pair": {"path": str(FINAL / "repository"), "branch": "integration/final-2026-12-21",
                          "head": git(FINAL / "repository", "rev-parse", "HEAD"),
                          "status_porcelain": git(FINAL / "repository", "status", "--porcelain", "-uall"),
                          "treatment": "read-only: Git read commands, reading files and hashing files only"},
        "candidate": {"path": str(CANDIDATE / "repository"), "branch": "consolidation/knowledge-centric",
                      "base": EXPECTED["core"]},
    },
    "ui": {
        "sha": EXPECTED["ui"], "origin_main": git(LIVE / "obsidian-ui", "rev-parse", "origin/main"),
        "live_checkout": {"path": str(LIVE / "obsidian-ui"), "head": git(LIVE / "obsidian-ui", "rev-parse", "HEAD")},
        "baseline_pair": {"path": str(FINAL / "obsidian-ui"), "branch": "integration/final-2026-12-21",
                          "head": git(FINAL / "obsidian-ui", "rev-parse", "HEAD"),
                          "status_porcelain": git(FINAL / "obsidian-ui", "status", "--porcelain", "-uall"),
                          "treatment": "read-only: Git read commands, reading files and hashing files only"},
        "candidate": {"path": str(CANDIDATE / "obsidian-ui"), "branch": "consolidation/knowledge-centric",
                      "base": EXPECTED["ui"]},
    },
    "live_checkout_revisions_note": (
        "PLAN.md, PHASE-0.md step 0A and PHASE-3.md name the live checkouts as 736c4efb and ce685c20. "
        "That was true before the installation. The installed and protected revisions are the two above."),
    "canonical_snapshot": {"snapshot_id": None, "contract_version": None, "source": None},
    "contracts": {"data": 74, "manifest": 25,
                  "source": "release-pair receipt of run 50737472704, as recorded in "
                            "outputs/2026-12-21-architecture-consolidation-review/evidence/hosted.json"},
    "lock_digests": {
        "requirements.lock": "sha256:" + digest(FINAL / "repository/requirements.lock"),
        "obsidian-ui/package-lock.json": "sha256:" + digest(FINAL / "obsidian-ui/package-lock.json")},
    "execution_environment": {
        "python": sys.argv[1], "pytest": sys.argv[2], "node_homebrew": sys.argv[3], "node_bundled_with_the_agent": sys.argv[4],
        "os": sys.argv[5], "architecture": os.uname().machine,
        "interpreter": str(FINAL / "repository/.venv/bin/python"),
        "interpreter_rule": "The baseline environment's editable install imports learning_os from the baseline tools/ "
                            "directory. A process meant to run candidate code must prove which package it imported."},
    "materials": {
        "private_material_scope": "FIXTURES_ONLY",
        "verification_worlds": "synthetic fixtures only: the tests' mini_repo and rich_fixture builders, with seeded "
                               "topics and concepts and one synthetic practice record",
        "private_materials_read": False, "live_learner_records_copied_into_a_world": False,
        "live_values_recorded": "digests and path lists only, each labelled as an observation at a stated time"},
    "hooks": {"core": hook_settings(LIVE / "repository"), "ui": hook_settings(LIVE / "obsidian-ui"),
              "rule": "Do not change either setting. Do not run make hooks."},
    "installed_plugin": {"path": str(LIVE / "repository/.obsidian/plugins"), "learningos-ui": {}, "agentic-copilot": {}},
    "open_items": [{
        "id": "agentic-copilot-patch", "status": "open", "scope": "separate workstream, outside this campaign",
        "installed_digest_prefix": None,
        "note": "The installed agentic-copilot stays as it is. The installer refuses to write into the live vault's "
                "plugin directory, and that refusal is correct. The newer patch is not installed.",
        "hosted_evidence": "one Linux case skips with 'the real Agentic Copilot 1.5.3 bundle is not installed here' "
                           "(evidence/qualification/skip-register.json)"}],
    "before_images": {p.name: "evidence/protection/" + p.name
                      for p in sorted((CAMPAIGN / "evidence/protection").glob("*-before.txt"))},
    "worktree_rule": "Only the candidate pair, session-owned temporary worktrees, and pruning of the stale "
                     "/private/tmp/los-mre-2026-12-16/repository entry may change the worktree lists.",
}

core, ui = record["core"], record["ui"]
checks = [
    ("core origin/main", core["origin_main"], EXPECTED["core"]),
    ("core live checkout HEAD", core["live_checkout"]["head"], EXPECTED["core"]),
    ("core baseline pair HEAD", core["baseline_pair"]["head"], EXPECTED["core"]),
    ("core baseline pair clean", core["baseline_pair"]["status_porcelain"], ""),
    ("ui origin/main", ui["origin_main"], EXPECTED["ui"]),
    ("ui live checkout HEAD", ui["live_checkout"]["head"], EXPECTED["ui"]),
    ("ui baseline pair HEAD", ui["baseline_pair"]["head"], EXPECTED["ui"]),
    ("ui baseline pair clean", ui["baseline_pair"]["status_porcelain"], ""),
]
for label, observed, expected in checks:
    if observed != expected:
        problems.append(f"{label}: observed {observed[:64]!r}, expected {expected[:64]!r}")

identity = json.loads((FINAL / "repository/generated/manifest.identity.json").read_text(encoding="utf-8"))
record["canonical_snapshot"] = {
    "snapshot_id": identity["snapshot_id"], "contract_version": identity["contract_version"],
    "expected": "sha256:cde36cb8e5bc47ecc7398ff9171e3ee1a6553cc842f005b8a48af46d680dee36",
    "source": "generated/manifest.identity.json of the baseline pair",
    "live_checkout_observation": json.loads(
        (LIVE / "repository/generated/manifest.identity.json").read_text(encoding="utf-8"))["snapshot_id"]
    + " (an observation; live academic data may change it)"}
if identity["snapshot_id"] != record["canonical_snapshot"]["expected"]:
    problems.append(f"canonical snapshot: observed {identity['snapshot_id']}")

plugins = LIVE / "repository/.obsidian/plugins"
for name in (*EXPECTED_PLUGIN,):
    value = digest(plugins / "learningos-ui" / name)
    record["installed_plugin"]["learningos-ui"][name] = value
    if not value.startswith(EXPECTED_PLUGIN[name]):
        problems.append(f"installed learningos-ui {name}: observed {value[:12]}")
record["installed_plugin"]["learningos-ui"]["data.json"] = "not pinned: Aram's plugin settings change in normal use"
copilot = digest(plugins / "agentic-copilot/main.js")
record["installed_plugin"]["agentic-copilot"]["main.js"] = copilot
record["open_items"][0]["installed_digest_prefix"] = copilot[:8]
if not copilot.startswith(EXPECTED_COPILOT):
    problems.append(f"installed agentic-copilot main.js: observed {copilot[:12]}")

record["verified_without_problems"] = not problems
record["problems"] = problems
if problems:
    print("NOT WRITTEN. Protected values moved:"); [print("  -", p) for p in problems]
    raise SystemExit(1)
out = CAMPAIGN / "evidence/protection/baseline-identity.json"
out.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
print(f"written {out} ({out.stat().st_size} bytes); all {len(checks) + 6} protected values match")
print("canonical snapshot", record["canonical_snapshot"]["snapshot_id"][:19],
      "| live observation", record["canonical_snapshot"]["live_checkout_observation"][:19])

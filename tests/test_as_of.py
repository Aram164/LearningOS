"""Tests for H4 read-only historical time-travel (``--as-of`` and ``tools/as_of.py``)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from learning_os.adapters.cli_parser import build_parser as build_los_parser  # noqa: E402
from learning_os.app.as_of_read import run_as_of_cli  # noqa: E402
from learning_os.store.as_of import (  # noqa: E402
    AsOfError,
    audit_receipts_and_days,
    materialized_as_of,
    resolve_as_of,
)
from learning_os.store.fingerprint import (  # noqa: E402
    canonical_fingerprint,
    data_roots_fingerprint,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def _init_mini_git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a minimal Git repo with two dated commits and two committed receipts."""
    repo = tmp_path / "repo"
    (repo / "knowledge").mkdir(parents=True)
    (repo / "sources").mkdir(parents=True)
    (repo / "curriculum").mkdir(parents=True)
    (repo / "operations/transactions").mkdir(parents=True)
    (repo / "system/schema").mkdir(parents=True)
    (repo / "system/contracts").mkdir(parents=True)

    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    # Day 1: 2026-11-10
    c1_path = repo / "knowledge/concepts.yaml"
    c1_path.write_text("concepts:\n- id: concept-alpha\n  name: Alpha v1\n", encoding="utf-8")
    before1 = canonical_fingerprint(repo)
    data1 = data_roots_fingerprint(repo)
    r1_id = "transaction-20261110-100000-001"
    r1 = {
        "schema_version": 2,
        "id": r1_id,
        "type": "transaction-receipt",
        "status": "committed",
        "capability": "concept.create",
        "committed_at": "2026-11-10T10:00:00+01:00",
        "snapshot_before": f"sha256:{before1}",
        "snapshot_after": f"sha256:{before1}",
        "writes": [
            {
                "path": "knowledge/concepts.yaml",
                "sha256_before": None,
                "sha256_after": __import__("hashlib").sha256(c1_path.read_bytes()).hexdigest(),
                "created": True,
            }
        ],
        "metadata": {"data_roots_sha256": f"sha256:{data1}", "fingerprint_definition": 2},
    }
    (repo / f"operations/transactions/{r1_id}.yaml").write_text(yaml.safe_dump(r1), encoding="utf-8")
    _git(repo, "add", "-A")
    env1 = {
        "GIT_AUTHOR_DATE": "2026-11-10T10:05:00+01:00",
        "GIT_COMMITTER_DATE": "2026-11-10T10:05:00+01:00",
        "PATH": __import__("os").environ.get("PATH", ""),
    }
    subprocess.check_call(["git", "-C", str(repo), "commit", "-m", "day1"], env=env1, stdout=subprocess.DEVNULL)

    # Day 2 (2026-11-12): two disjoint receipts committed together on 2026-11-14!
    h_alpha_before = __import__("hashlib").sha256(c1_path.read_bytes()).hexdigest()
    snap_b2 = canonical_fingerprint(repo)
    c1_path.write_text("concepts:\n- id: concept-alpha\n  name: Alpha v2\n", encoding="utf-8")
    h_alpha_after = __import__("hashlib").sha256(c1_path.read_bytes()).hexdigest()
    snap_a2 = canonical_fingerprint(repo)
    data_a2 = data_roots_fingerprint(repo)
    r2_id = "transaction-20261112-120000-001"
    r2 = {
        "schema_version": 2,
        "id": r2_id,
        "type": "transaction-receipt",
        "status": "committed",
        "capability": "concept.revise",
        "committed_at": "2026-11-12T12:00:00+01:00",
        "snapshot_before": f"sha256:{snap_b2}",
        "snapshot_after": f"sha256:{snap_a2}",
        "writes": [
            {
                "path": "knowledge/concepts.yaml",
                "sha256_before": h_alpha_before,
                "sha256_after": h_alpha_after,
                "created": False,
            }
        ],
        "metadata": {"data_roots_sha256": f"sha256:{data_a2}", "fingerprint_definition": 2},
    }
    (repo / f"operations/transactions/{r2_id}.yaml").write_text(yaml.safe_dump(r2), encoding="utf-8")

    # Second receipt on 2026-11-14 modifying a DIFFERENT file (sources/sources.yaml)
    s_path = repo / "sources/sources.yaml"
    s_path.write_text("sources:\n- id: source-s1\n", encoding="utf-8")
    h_s_after = __import__("hashlib").sha256(s_path.read_bytes()).hexdigest()
    snap_a3 = canonical_fingerprint(repo)
    data_a3 = data_roots_fingerprint(repo)
    r3_id = "transaction-20261114-090000-001"
    r3 = {
        "schema_version": 2,
        "id": r3_id,
        "type": "transaction-receipt",
        "status": "committed",
        "capability": "source.intake",
        "committed_at": "2026-11-14T09:00:00+01:00",
        "snapshot_before": f"sha256:{snap_a2}",
        "snapshot_after": f"sha256:{snap_a3}",
        "writes": [
            {
                "path": "sources/sources.yaml",
                "sha256_before": None,
                "sha256_after": h_s_after,
                "created": True,
            }
        ],
        "metadata": {"data_roots_sha256": f"sha256:{data_a3}", "fingerprint_definition": 2},
    }
    (repo / f"operations/transactions/{r3_id}.yaml").write_text(yaml.safe_dump(r3), encoding="utf-8")
    _git(repo, "add", "-A")
    env2 = {
        "GIT_AUTHOR_DATE": "2026-11-14T09:05:00+01:00",
        "GIT_COMMITTER_DATE": "2026-11-14T09:05:00+01:00",
        "PATH": __import__("os").environ.get("PATH", ""),
    }
    subprocess.check_call(["git", "-C", str(repo), "commit", "-m", "day2+3"], env=env2, stdout=subprocess.DEVNULL)
    return repo, r2_id, r3_id


def test_as_of_splices_intermediate_receipt_and_date_on_synthetic_repo(tmp_path: Path) -> None:
    repo, r2_id, r3_id = _init_mini_git_repo(tmp_path)

    # 2026-11-12 was committed to Git on 2026-11-14 alongside r3, yet r2 rebuilds cryptographically!
    res_day = resolve_as_of(repo, "2026-11-12")
    assert res_day.receipt_id == r2_id
    assert res_day.verified_fingerprint == "canonical"

    with materialized_as_of(repo, res_day, overlay_current_contracts=False) as snap_dir:
        assert "Alpha v2" in (snap_dir / "knowledge/concepts.yaml").read_text(encoding="utf-8")
        assert not (snap_dir / "sources/sources.yaml").exists()

    # Exact receipt lookup for r3 matches direct commit
    res_r3 = resolve_as_of(repo, r3_id)
    assert res_r3.method == "git-commit-receipt-verified"
    assert res_r3.verified_fingerprint == "canonical"

    # Audit confirms 3/3 receipts rebuilt and 5/5 days (Nov 10..Nov 14) exact vs 3/5 naive Git-only
    audit = audit_receipts_and_days(repo, since="2026-11-10", until="2026-11-14")
    assert audit.committed_receipts == 3
    assert audit.rebuilt_receipts == 3
    assert audit.total_days == 5
    assert audit.rebuilt_days == 5
    assert audit.naive_git_only_days == 3


def test_as_of_refuses_pre_history_future_unknown_and_tampered_fingerprint(tmp_path: Path) -> None:
    repo, r2_id, _r3_id = _init_mini_git_repo(tmp_path)

    with pytest.raises(AsOfError) as exc_pre:
        resolve_as_of(repo, "2026-11-01")
    assert exc_pre.value.code == "pre_history"

    with pytest.raises(AsOfError) as exc_fut:
        resolve_as_of(repo, "2026-11-20")
    assert exc_fut.value.code == "future_date"

    with pytest.raises(AsOfError) as exc_unk:
        resolve_as_of(repo, "transaction-20261110-999999-001")
    assert exc_unk.value.code == "unknown_receipt"

    with pytest.raises(AsOfError) as exc_bad:
        resolve_as_of(repo, "not-a-date")
    assert exc_bad.value.code == "invalid_target"

    # Tamper with r2's snapshot_after in a new commit and verify refusal (never guesses!)
    r2_path = repo / f"operations/transactions/{r2_id}.yaml"
    data = yaml.safe_load(r2_path.read_text(encoding="utf-8"))
    data["snapshot_after"] = "sha256:" + "0" * 64
    data["metadata"]["data_roots_sha256"] = "sha256:" + "0" * 64
    r2_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    # Note: resolve_as_of reads from disk when base_ref=="HEAD", or from commit batch when verifying!
    # Commit the tampered receipt as a brand-new receipt ID whose fingerprint does not match the commit.
    r4_id = "transaction-20261114-100000-001"
    data["id"] = r4_id
    data["committed_at"] = "2026-11-14T10:00:00+01:00"
    (repo / f"operations/transactions/{r4_id}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    _git(repo, "add", f"operations/transactions/{r4_id}.yaml")
    env3 = {
        "GIT_AUTHOR_DATE": "2026-11-14T10:05:00+01:00",
        "GIT_COMMITTER_DATE": "2026-11-14T10:05:00+01:00",
        "PATH": __import__("os").environ.get("PATH", ""),
    }
    subprocess.check_call(["git", "-C", str(repo), "commit", "-m", "tampered"], env=env3, stdout=subprocess.DEVNULL)
    with pytest.raises(AsOfError) as exc_tamp:
        resolve_as_of(repo, r4_id)
    assert exc_tamp.value.code == "unverifiable_receipt"


@pytest.mark.full_repo
def test_as_of_real_repo_reads_and_refusals() -> None:
    # 1. Historical read on 1 December uses the exact same los inspect command
    parser = build_los_parser()
    args = parser.parse_args(["--as-of", "2026-12-01", "inspect", "concept-bayes-theorem", "--json"])
    outcome = run_as_of_cli(REPO_ROOT, "2026-12-01", args._operation, args)
    assert outcome.exit_code == 0, outcome.stderr
    payload = json.loads(outcome.stdout)
    assert payload["id"] == "concept-bayes-theorem"

    # 2. Historical read on 2026-12-01 shows 138 concepts (fewer than today's 172)
    args_units = parser.parse_args(["--as-of", "2026-12-01", "bootstrap", "--compact", "--json"])
    out_boot = run_as_of_cli(REPO_ROOT, "2026-12-01", args_units._operation, args_units)
    assert out_boot.exit_code == 0, out_boot.stderr
    boot = json.loads(out_boot.stdout)
    assert boot["counts"]["concepts"] == 138

    # 3. Non-read operations are refused cleanly
    args_write = parser.parse_args([
        "--as-of", "2026-12-01", "concept-create",
        "--record", '{"id":"concept-nope","name":"Nope","domain":"mathematics"}', "--check",
    ])
    out_write = run_as_of_cli(REPO_ROOT, "2026-12-01", args_write._operation, args_write)
    assert out_write.exit_code == 2
    assert "read-only" in out_write.stderr

    # 4. Known real gap day (2026-11-06), pre-history (2026-10-01), and future (2099-01-01) fail honestly
    for bad_target in ("2026-10-01", "2026-11-06", "2099-01-01"):
        out_bad = run_as_of_cli(REPO_ROOT, bad_target, args._operation, args)
        assert out_bad.exit_code == 2
        assert "refusing to guess" in out_bad.stderr or "precedes" in out_bad.stderr or "after" in out_bad.stderr

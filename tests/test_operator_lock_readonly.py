"""Read-only operator locks preserve projection freshness and writer exclusion."""

import contextlib
import hashlib
import json
import select
import subprocess
import sys
from pathlib import Path

import pytest
from repo_builders import LOS, add_curriculum, run_los

from learning_os.app import lock
from learning_os.app.lock import (
    LOS_DEFER_RECOVERY_ENV,
    LOS_PROJECTION_REFRESH_ENV,
    _operator_lock_path,
)
from learning_os.app.projection import fresh_manifest_and_repo
from learning_os.domain.failures import WriteRefused


@pytest.fixture
def published_repo(mini_repo):
    add_curriculum(mini_repo)
    subprocess.run(["git", "init", "-q"], cwd=mini_repo, check=True)
    result = run_los(mini_repo, "generate")
    assert result.returncode == 0, result.stderr
    return mini_repo


@contextlib.contextmanager
def _read_only_lock(root):
    lock = _operator_lock_path(root)
    lock.chmod(0o444)
    lock.parent.chmod(0o555)
    try:
        yield
    finally:
        lock.parent.chmod(0o755)
        lock.chmod(0o644)


def _tree_digests(root):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


def test_shared_read_on_readonly_lock_file_succeeds(published_repo):
    with _read_only_lock(published_repo):
        before = _tree_digests(published_repo)
        result = run_los(published_repo, "inspect", "stage-demo")
        assert result.returncode == 0, result.stderr
        assert _tree_digests(published_repo) == before


def _assert_readonly_refusal(root):
    with _read_only_lock(root):
        before = _tree_digests(root)
        result = run_los(root, "inspect", "stage-demo")
        assert result.returncode == 2, result.stderr
        prefixes = ("los: read-only-reader:", "los: INVALID_REQUEST: read-only-reader:")
        assert any(line.startswith(prefixes) for line in result.stderr.splitlines()), result.stderr
        assert _tree_digests(root) == before


def test_stale_projection_refuses_with_read_only_reader(published_repo):
    with (published_repo / "records" / "modules.yaml").open("a") as record:
        record.write("\n")
    _assert_readonly_refusal(published_repo)


def test_armed_inflight_refuses_with_read_only_reader(published_repo):
    journal = published_repo / "operations" / "transactions" / ".inflight" / "tx-crashed"
    journal.mkdir(parents=True)
    (journal / "intent.json").write_text('{"paths": []}', encoding="utf-8")
    _assert_readonly_refusal(published_repo)


def test_chat_preflight_publishes_stale_projection_but_defers_recovery(published_repo, monkeypatch):
    root = published_repo
    with (root / "records" / "modules.yaml").open("a") as record:
        record.write("\n")
    manifest = root / "generated" / "manifest.json"
    before = manifest.read_bytes()
    monkeypatch.setenv(LOS_DEFER_RECOVERY_ENV, "1")
    monkeypatch.setenv(LOS_PROJECTION_REFRESH_ENV, "1")
    result = run_los(root, "inspect", "stage-demo")
    assert result.returncode == 0, result.stderr
    assert manifest.read_bytes() != before
    journal = root / "operations" / "transactions" / ".inflight" / "tx-crashed"
    journal.mkdir(parents=True)
    (journal / "intent.json").write_text('{"paths": []}')
    tree = _tree_digests(root)
    result = run_los(root, "inspect", "stage-demo")
    assert result.returncode == 2, result.stderr
    assert "recovery-required:" in result.stderr
    assert _tree_digests(root) == tree


def test_chat_preflight_rechecks_for_journal_after_lock_escalation(published_repo, monkeypatch):
    root = published_repo
    with (root / "records" / "modules.yaml").open("a") as record:
        record.write("\n")
    monkeypatch.setenv(LOS_DEFER_RECOVERY_ENV, "1")
    monkeypatch.setenv(LOS_PROJECTION_REFRESH_ENV, "1")
    journal = root / "operations" / "transactions" / ".inflight" / "tx-race" / "intent.json"
    acquire = lock._acquire_flock

    def publish_during_escalation(fd, *, exclusive, lock_path, timeout):
        if exclusive:
            journal.parent.mkdir(parents=True)
            journal.write_text('{"paths": []}')
        return acquire(fd, exclusive=exclusive, lock_path=lock_path, timeout=timeout)

    before = _tree_digests(root)
    monkeypatch.setattr(lock, "_acquire_flock", publish_during_escalation)
    with pytest.raises(WriteRefused, match="recovery-required"):
        fresh_manifest_and_repo(root)
    after = _tree_digests(root)
    assert journal.read_text() == '{"paths": []}'
    assert after.pop(journal.relative_to(root))
    assert after == before


def test_write_on_readonly_lock_still_refuses(published_repo, tmp_path):
    envelope = tmp_path / "capture.json"
    sealed = subprocess.run(
        [sys.executable, str(LOS.with_name("seal_envelope.py")), "--root", str(published_repo),
         "--capability", "capture.create", "--payload", '{"text":"Synthetic lock test"}',
         "--key", "readonly-lock-test", "--guards", "auto", "--out", str(envelope)],
        capture_output=True, text=True, timeout=30,
    )
    assert sealed.returncode == 0, sealed.stderr
    with _read_only_lock(published_repo):
        before = _tree_digests(published_repo)
        result = run_los(published_repo, "capability", "capture.create", "--payload-file", str(envelope))
        assert result.returncode == 2, result.stderr
        assert "operator lock is not writable" in json.loads(result.stdout)["error"]["message"]
        after = _tree_digests(published_repo)
        # A refused gateway call may still emit its diagnostic trace.
        trace = Path("operations/diagnostics/traces.jsonl")
        before.pop(trace, None)
        after.pop(trace, None)
        assert after == before


def test_readonly_reader_waits_for_writer(published_repo):
    hold = (
        "import fcntl, sys\n"
        "with open(sys.argv[1], 'r+') as lock:\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", hold, str(_operator_lock_path(published_repo))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as writer:
        assert writer.stdout is not None
        assert writer.stdin is not None
        try:
            assert select.select([writer.stdout], [], [], 5)[0]
            assert writer.stdout.readline() == "locked\n"
            with _read_only_lock(published_repo):
                result = run_los(published_repo, "--lock-timeout", "1", "inspect", "stage-demo")
                assert result.returncode == 2, result.stderr
                assert "timed out after 1s waiting for the operator lock" in result.stderr
        finally:
            writer.stdin.close()
            writer.wait(timeout=5)

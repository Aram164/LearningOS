"""Effect-scenario harness: run a case in a fresh world, record, normalize, compare.

Implements SPEC §5.3 (PLAN D15/A12a). Each case builds a fresh ``rich_world``
fixture in its own directory, runs every step as a ``los`` child process with
controlled observations (SPEC §4), and records exit/stdout/stderr, the
canonical delta, new receipts, ledger deltas and a derived outcome.

Case-file fields beyond SPEC §5.2 (all documented in REPORT.md of the
introducing session): ``artifact_ids`` (default: the capability's
request-scoped id, else ``[]``), ``approval_kind`` (default
``"operator-approval"``), ``channel`` (default ``"operator"``; ``ui`` for
Aram's click, ``system-task`` for the Atlas keeper), ``replay_only``, ``same_envelope_as`` (a step index
whose envelope file is resubmitted verbatim), ``git``
(``{failing_pre_commit, origin}`` fixture setup for session-end sequences),
and ``fixture_mtime`` (a file-level ISO 8601 instant, default
:data:`FIXTURE_MTIME_DEFAULT`). A case may carry its own ``observations``
object, which replaces the file-level one for that case. Every case's
override also carries ``"mtimes"``: every file directly under the fixture's
``work/inbox/``, mapped to ``fixture_mtime``.
``<ROOT>`` in request/argv strings is substituted with the fixture root;
prefer plain relative paths, which resolve against the fixture (children
run with cwd=root). ``<CASEDATA>`` substitutes the relative path to a copy
of the case's committed data directory
(``tests/scenarios/files/<operation>/<case-id>/``).

The caller merges file-level context into each case before calling
:func:`run_case`/:func:`run_sequence`: the case dict must carry the file's
``observations`` mapping and ``fixture_mtime`` value.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import copy
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import yaml

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
LOS = REPO_ROOT / "tools" / "los.py"
ARCH_SITE = TESTS_DIR / "arch_site"
CASES_DIR = TESTS_DIR / "scenarios" / "cases"
RECORDED_DIR = TESTS_DIR / "scenarios" / "recorded"
CASEDATA_DIR = TESTS_DIR / "scenarios" / "files"

FIXTURE_IDENTITY = ("Fixture", "fixture@local")
FIXTURE_COMMIT_MESSAGE = "fixture"
FIXTURE_MTIME_DEFAULT = "2026-09-28T09:00:00+02:00"

# Transaction ids are discovered only from declared keys (SPEC §5.3 rule 2,
# amendment (z) C8): never by pattern, never over free text.
_TX_KEY_NAMES = frozenset({"transaction_id", "receipt_id"})
_TX_KEY_SUFFIX = "_transaction_id"
_KEY_NAMES = frozenset({"request_id", "idempotency_key", "request_key"})
_STALE_SNAPSHOT = "STALE_SNAPSHOT"
_SHA256_RE = re.compile(r"sha256:[a-f0-9]{64}")
# D7 commit-SHA family (Task 77 kickoff): the v3 ledger records the real git
# commit SHA on failed push, covering real-time commit dates no fixture
# pins (production behavior, never forced for the recorder). A commit_sha
# qualifies only as the stored value of a recorded v3 envelope in
# committed_unpushed state that git proves names a commit in this
# fixture; numbering mirrors C5 (SHA<n> by first appearance), but
# application is deliberately narrower than C2's wherever-occurs: only
# qualifying ledger positions and the refusal template naming the same
# SHA. Every other 40-hex string is preserved byte-exact.
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_COMMITTED_REFUSAL_TEMPLATE = "already committed as "
# D16 stderr rule (SPEC §5.3.4): present from S05, a no-op until S14 adds
# the `los: CODE: message` prefix.
_D16_RE = re.compile(r"^los: ([A-Z][A-Z0-9_]{2,}): ", re.MULTILINE)
# Elapsed-time redaction (SPEC §5.3 rule 3a, amendments (w) and (z) C8):
# validate.py --compact prints its own elapsed time, which session-end
# embeds in its payload. No observation seam covers monotonic(), so the
# harness redacts the operational timing instead of pinning the machine —
# but only in the validator's summary form, the one place it occurs.
_ELAPSED_RE = re.compile(
    r"(\d+ error\(s\), \d+ warning\(s\) — \S+ )\(\d+\.\ds\)")


_CASE_FILE_CACHE: dict[tuple[str, int], dict] = {}


def load_case_file(path: str | Path) -> dict:
    """Parse one ``tests/scenarios/cases/<operation>.yaml`` file."""
    resolved = Path(path).resolve()
    key = (str(resolved), resolved.stat().st_mtime_ns)
    cached = _CASE_FILE_CACHE.get(key)
    if cached is None:
        cached = yaml.safe_load(resolved.read_text(encoding="utf-8"))
        _CASE_FILE_CACHE[key] = cached
    return copy.deepcopy(cached)


def pretty(recording: dict) -> str:
    """Canonical pretty JSON for recordings and diffs."""
    return json.dumps(recording, indent=2, sort_keys=True,
                      ensure_ascii=False) + "\n"


def compare(recorded: dict, actual: dict) -> str | None:
    """A unified diff of the pretty JSON, or None when equal."""
    if recorded == actual:
        return None
    diff = difflib.unified_diff(
        pretty(recorded).splitlines(), pretty(actual).splitlines(),
        fromfile="recorded", tofile="actual", lineterm="")
    return "\n".join(diff) + "\n"


# --------------------------------------------------------------------------
# fixture
# --------------------------------------------------------------------------

_TEMPLATE_ROOT: Path | None = None


def _template_root() -> Path:
    """The rich world built once per process, copied for each case.

    Building the world layers ~25 fixture steps over 241 files (~0.25s);
    copying the finished tree costs ~0.035s. The builders are
    deterministic (fixed ids, dates and manifest capture), record no
    absolute paths, and the per-case git commit happens after the copy,
    so a copy is indistinguishable from a fresh build in every recording.
    """
    global _TEMPLATE_ROOT
    if _TEMPLATE_ROOT is None:
        container = Path(tempfile.mkdtemp(prefix="los-rich-world-"))
        sys.path.insert(0, str(TESTS_DIR))
        try:
            from conftest import build_mini_repo
            from scenario_fixtures import rich_world
        finally:
            del sys.path[0]
        root = build_mini_repo(container)
        rich_world(root)
        atexit.register(shutil.rmtree, container, ignore_errors=True)
        _TEMPLATE_ROOT = root
    return _TEMPLATE_ROOT


def _build_fixture(name: str, container: Path) -> Path:
    if name not in {
        "rich_world", "rich_world_warning_debt", "rich_world_structural",
        "rich_world_duplicate_shelving", "rich_world_practice",
        "rich_world_topics", "rich_world_research",
        "rich_world_research_pending", "rich_world_claims",
        "rich_world_study_damaged",
    }:
        raise ValueError(f"unknown scenario fixture: {name}")
    # The world spans the repository root and its sibling materials tree
    # (the fixture book lives there), so the copy unit is LearningOS/.
    template = _template_root()
    shutil.copytree(template.parent, Path(container) / "LearningOS")
    root = Path(container) / "LearningOS" / "repository"
    if name == "rich_world_practice":
        # Practice witnesses (ADR-024 P6): one clean exercise-bank note and one
        # with a duplicate label (ambiguous extraction). The bank cites
        # source-demo-book, whose fixture book.pdf is byte-deterministic, so
        # cases bind its digest and quote directly.
        meta = {
            "type": "note", "role": "exercise-bank", "created": "2026-09-21",
            "concepts": ["concept-expected-value"],
            "sources": ["source-demo-book"],
        }
        body = ("**A1. What is 2+2?**\n<details>\n<summary>Solution</summary>\n4\n"
                "</details>\n\n**A2. What is 3+3?**\n<details>\n"
                "<summary>Solution</summary>\n6\n</details>\n")
        clean = dict(meta, id="note-practice-bank", title="Practice bank")
        path = root / "knowledge/notes/mathematics/note-practice-bank.md"
        path.write_text("---\n" + yaml.safe_dump(clean, sort_keys=False).rstrip()
                        + "\n---\n\n" + body, encoding="utf-8")
        dup = dict(meta, id="note-practice-dup", title="Ambiguous practice bank")
        path = root / "knowledge/notes/mathematics/note-practice-dup.md"
        path.write_text("---\n" + yaml.safe_dump(dup, sort_keys=False).rstrip()
                        + "\n---\n\n" + body + body, encoding="utf-8")
    if name == "rich_world_warning_debt":
        target = root / "projects/registry/project-scenario-new.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((TESTS_DIR / "fixtures/unbaselined-project.yaml").read_bytes())
    if name == "rich_world_structural":
        # Only this variant starts with a current-template map. The historical
        # rich world stays byte-identical for all existing characterizations.
        target = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
        target.write_bytes((TESTS_DIR / "scenarios/files/unit.map.import/check-replace/map.yaml").read_bytes())
    if name == "rich_world_duplicate_shelving":
        # A historical packet can predate prepare's duplicate-ID check.
        target = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
        study_map = yaml.safe_load(target.read_text(encoding="utf-8"))
        source = CASEDATA_DIR / "review.prepare" / "duplicate-item-id" / "items.json"
        items = json.loads(source.read_text(encoding="utf-8"))["items"]
        study_map["shelving"] = {"state": "proposed", "items": items}
        target.write_text(yaml.safe_dump(study_map, sort_keys=False), encoding="utf-8")
    if name == "rich_world_topics":
        (root / "curriculum" / "thematic-groups.yaml").write_text(
            yaml.safe_dump({
                "thematic_groups": [
                    {"id": "thematic-group-mathematics", "title": "Mathematics", "order": 1},
                ]
            }, sort_keys=False),
            encoding="utf-8",
        )
        (root / "sources" / "topics.yaml").write_text(
            yaml.safe_dump({
                "topics": [
                    {"id": "topic-probability", "title": "Probability", "domain": "thematic-group-mathematics"},
                    {"id": "topic-statistics", "title": "Statistics", "domain": "thematic-group-mathematics"},
                ]
            }, sort_keys=False),
            encoding="utf-8",
        )
    if name in {"rich_world_research", "rich_world_research_pending", "rich_world_claims"}:
        ws = root / "work/active/workspace-thesis-mle-medical"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "CONTEXT.md").write_text(
            "---\n"
            "id: workspace-thesis-mle-medical\n"
            "type: workspace\n"
            "title: Thesis MLE medical research workspace\n"
            "created: 2026-12-11\n"
            "status: active\n"
            "concepts: [concept-expected-value]\n"
            "notes: [note-demo]\n"
            "---\n\n"
            "# Thesis MLE medical research workspace\n",
            encoding="utf-8",
        )
    if name == "rich_world_claims":
        _add_claim_notes(root)
    if name == "rich_world_study_damaged":
        # A private study folder whose files are cut off mid-write. Reading or
        # marking must refuse and leave both files as they are.
        store = root.parent / "reading-memory" / "study"
        for rel in ("marks/understood.json", "exercises/exercise-demo-a1.json"):
            path = store / rel
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text('{"schema_version": 1,', encoding="utf-8")
            os.chmod(path, 0o600)
        for folder in (store.parent, store, store / "marks", store / "exercises"):
            os.chmod(folder, 0o700)
    if name == "rich_world_research_pending":
        # An interrupted research transaction that fails whole-transaction
        # validation: a delete, which research journals never carry. Recovery
        # must refuse it and leave it on disk for the operator (R1 C05).
        store = root.parent / "reading-memory" / "research"
        for sub in ("anchors", "observations", "lifecycle", "occurrences",
                    "idempotency", "sessions", ".journal"):
            (store / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(store.parent, 0o700)
        os.chmod(store, 0o700)
        journal = store / ".journal" / "tx-scenario-corrupt.json"
        journal.write_text(json.dumps({"operations": [{
            "op": "delete",
            "path": "observations/obs-000000000000000000000000.json",
        }]}), encoding="utf-8")
        os.chmod(journal, 0o600)
    return root


def _add_claim_notes(root: Path) -> None:
    """Canonical claim notes (R2) over the byte-deterministic fixture book.

    ``note-claims-fixture`` is a reference analysis owning two claims on the
    book's page 1, built through the same domain functions the writers use.
    ``note-claims-stale`` is an editable note whose one claim pins bytes of
    ``lecture-01.pdf`` that are no longer the inventoried ones, so its
    material is stale and a review must acknowledge that.
    """
    tools_dir = str(REPO_ROOT / "tools")
    sys.path.insert(0, tools_dir)
    try:
        from learning_os.derive.claim_epistemics import build_anchor
        from learning_os.domain import note_claims as claim_rules
        from learning_os.store.codec import render_exact_note
        from learning_os.store.loader import load_repo
    finally:
        sys.path.remove(tools_dir)
    # Canonical writes run whole-world validation; the research workspace this
    # variant shares carries the sections a canonical write requires.
    context = root / "work/active/workspace-thesis-mle-medical/CONTEXT.md"
    context.write_text(context.read_text(encoding="utf-8") + "".join(
        f"\n## {heading}\n\nFixture {heading.lower()}.\n"
        for heading in ("Objective", "Current Scope", "Open Questions", "Next Action")),
        encoding="utf-8")
    repo = load_repo(root)
    book = "source-demo-book/book.pdf"
    anchor = build_anchor(
        repo, source_id="source-demo-book", material_relpath=book,
        evidence_type="text-quote",
        spec={"page_start": 1, "page_end": 1,
              "exact_quote": "Fixture book for source-demo-book"},
        checked_at="2026-12-11T11:00:00Z")
    claims = []
    for claim_id, statement in (
            ("claim-fixture-names-source", "The fixture book names its source."),
            ("claim-fixture-is-demo", "The fixture book is a demonstration text.")):
        claim = {"claim_id": claim_id, "statement": statement,
                 "evidence_anchors": [anchor], "assessments": []}
        claim["claim_sha256"] = claim_rules.claim_digest(claim)
        claims.append(claim)
    body = claim_rules.append_claims_section(
        "# Fixture book, page 1\n\nWhat the page says.\n", claims).encode("utf-8")
    digest = hashlib.sha256((root.parent / "materials" / book).read_bytes()).hexdigest()
    meta = {
        "id": "note-claims-fixture", "type": "note", "role": "reference",
        "title": "Fixture book, page 1", "created": "2026-12-11", "state": "rough",
        "authorship": "operator-drafted", "semantic_review": "unreviewed",
        "material_analysis": {
            "resolution": "resolved", "material": book, "source_id": "source-demo-book",
            "recorded_source_digest": digest, "live_source_digest": digest,
            "inspected_range": {"start": 1, "end": 1},
            "frozen_input_sha256": hashlib.sha256(body).hexdigest(),
            "frozen_input_bytes": len(body)},
        "claims": claims,
    }
    (root / "knowledge/notes/mathematics/note-claims-fixture.md").write_bytes(
        render_exact_note(meta, body))

    old_bytes = "a" * 64
    stale = dict(anchor, material_relpath="source-demo-book/lecture-01.pdf",
                 material_sha256=old_bytes)
    stale["anchor_sha256"] = claim_rules.anchor_digest(stale)
    stale["anchor_id"] = claim_rules.anchor_id_for(stale["anchor_sha256"])
    claim = {"claim_id": "claim-stale-lecture", "statement": "The lecture pins older bytes.",
             "evidence_anchors": [stale], "assessments": []}
    claim["claim_sha256"] = claim_rules.claim_digest(claim)
    body = ("# Stale lecture claim\n\n" + claim_rules.render_claim_block(claim) + "\n").encode()
    meta = {"id": "note-claims-stale", "type": "note", "role": "synthesis",
            "title": "Stale lecture claim", "created": "2026-12-11", "state": "rough",
            "authorship": "operator-drafted", "semantic_review": "unreviewed",
            "claims": [claim]}
    (root / "knowledge/notes/mathematics/note-claims-stale.md").write_bytes(
        render_exact_note(meta, body))


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    tools_dir = str(REPO_ROOT / "tools")
    inserted = False
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
        inserted = True
    try:
        from learning_os.store.fs import clean_git_env
    finally:
        if inserted and tools_dir in sys.path:
            sys.path.remove(tools_dir)
    return clean_git_env(extra=extra)


def _git(root: Path, *args: str, env: dict | None = None) -> None:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, timeout=120,
                          env=env if env is not None else _clean_git_env())
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed: {proc.stderr[-1000:]}")


def _apply_git_setup(root: Path, git_setup: dict | None) -> None:
    git_setup = git_setup or {}
    if git_setup.get("failing_pre_commit"):
        hook = root / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    if git_setup.get("origin"):
        _git(root, "remote", "add", "origin", str(git_setup["origin"]))


def _commit_fixture(root: Path, now_iso: str, git_setup: dict | None) -> None:
    # An explicit branch: the default branch name is environment-dependent
    # and leaks into session-end push output.
    _git(root, "init", "-q", "-b", "main")
    name, email = FIXTURE_IDENTITY
    _git(root, "config", "user.name", name)
    _git(root, "config", "user.email", email)
    # A repo-local identity lets session-end sequences commit; the dates of
    # those commits stay real time (git reads no seam) but no recording
    # observes .git, so they are invisible.
    _git(root, "add", "-A")
    env = _clean_git_env(extra={
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_AUTHOR_DATE": now_iso,
        "GIT_COMMITTER_DATE": now_iso,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    _git(root, "commit", "-qm", FIXTURE_COMMIT_MESSAGE, env=env)
    _apply_git_setup(root, git_setup)


_COMMITTED_TEMPLATES: dict[tuple[str, str], tuple[Path, str]] = {}


def _committed_template(fixture_name: str, now_iso: str) -> tuple[Path, str]:
    key = (fixture_name, now_iso)
    cached = _COMMITTED_TEMPLATES.get(key)
    if cached is not None:
        return cached
    container = Path(tempfile.mkdtemp(prefix=f"los-committed-{fixture_name}-"))
    atexit.register(shutil.rmtree, container, ignore_errors=True)
    root = _build_fixture(fixture_name, container)
    _commit_fixture(root, now_iso, None)
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from learning_os.store.fingerprint import snapshot
    finally:
        del sys.path[0]
    snap = snapshot(root)
    _COMMITTED_TEMPLATES[key] = (root, snap)
    return root, snap


def _materialize_committed_fixture(
    fixture_name: str,
    now_iso: str,
    container: Path,
    git_setup: dict | None = None,
    *,
    with_git: bool = True,
) -> tuple[Path, str]:
    template_root, snap = _committed_template(fixture_name, now_iso)
    ignore = None if with_git else shutil.ignore_patterns(".git")
    shutil.copytree(template_root.parent, Path(container) / "LearningOS", ignore=ignore)
    root = Path(container) / "LearningOS" / "repository"
    if with_git and git_setup:
        _apply_git_setup(root, git_setup)
    return root, snap


def _inbox_mtimes(root: Path, fixture_mtime: str) -> dict:
    """Every file directly under the fixture's inbox, mapped to one instant."""
    inbox = root / "work" / "inbox"
    if not inbox.is_dir():
        return {}
    return {path.relative_to(root).as_posix(): fixture_mtime
            for path in sorted(inbox.iterdir()) if path.is_file()}


def _write_observations(workdir: Path, file_observations: dict,
                        operation: str, case_id: str, root: Path,
                        fixture_mtime: str) -> Path:
    observations = copy.deepcopy(file_observations)
    observations["ids"] = {
        "seed": f"{operation}/{case_id}",
        "counter_file": str(workdir / "ids.counter"),
    }
    observations["mtimes"] = _inbox_mtimes(root, fixture_mtime)
    path = workdir / "observations.json"
    path.write_text(json.dumps(observations, indent=2, sort_keys=True)
                    + "\n", encoding="utf-8")
    return path


def prepare_transcript_fixture(fixture_name: str, container: str | Path, *,
                               seed: str,
                               now_iso: str = "2026-10-01T09:00:00+02:00"
                               ) -> dict:
    """Build the world one procedure transcript runs in (SPEC §7.1, PLAN D11).

    The one shared function behind ``los-fixture`` (Candidate A, Scrut) and
    the in-repo runner's built-in first block (Candidate B): amendment (o)
    items 1–3 plus the ``"mtimes"`` of amendment (z) item 5. Item 4 (the
    ``LOS_FX``/``LOS_OBSERVATIONS``/``TZ`` exports) is caller-side: shell
    output for Scrut, process env for the runner.

    ``container`` is an existing fresh directory; the fixture root is built
    inside it and ``observations.json``/``ids.counter`` sit next to it.
    ``seed`` is the transcript file name. Returns ``{"root", "observations"}``.
    """
    container = Path(container)
    root, _ = _materialize_committed_fixture(fixture_name, now_iso, container)
    observations = {
        "now": now_iso,
        "ids": {"seed": seed,
                "counter_file": str(container / "ids.counter")},
        "mtimes": _inbox_mtimes(root, FIXTURE_MTIME_DEFAULT),
    }
    observations_path = container / "observations.json"
    observations_path.write_text(json.dumps(observations, indent=2,
                                            sort_keys=True) + "\n",
                                 encoding="utf-8")
    return {"root": root, "observations": observations_path}


# --------------------------------------------------------------------------
# launching (SPEC amendment (m))
# --------------------------------------------------------------------------

class _CaseContext:
    def __init__(self, *, root: Path, workdir: Path, observations_path: Path,
                 operation: str, case_id: str,
                 fixture_snapshot: str | None = None):
        self.root = root
        self.workdir = workdir
        self.observations_path = observations_path
        self.operation = operation
        self.case_id = case_id
        self.log_path = workdir / "audit.jsonl"
        self.tokens: list[str] = []
        self.casedata = CASEDATA_DIR / operation / case_id
        if fixture_snapshot is None:
            from learning_os.store.fingerprint import snapshot
            fixture_snapshot = snapshot(root)
        self.fixture_snapshot = fixture_snapshot
        self.fixture_digests: dict[str, str] = {}


#: Scenario operations whose children observe a controlled Time Machine
#: input (SPEC (bm), disposition 3): exactly the two health-report
#: operations, nothing else.
_HEALTH_SCENARIO_OPERATIONS = frozenset({"health.report"})

#: The controlled `tmutil` the health scenarios observe: exit 1 with the
#: no-destination report on stderr, the external input producing the
#: already recorded backup row. Production health code is untouched.
_TMUTIL_SHIM = "#!/bin/sh\necho 'No destinations configured' >&2\nexit 1\n"


def _health_command_dir(ctx: _CaseContext) -> Path:
    """The directory holding one health case's controlled `tmutil`.

    It lives directly under the case workdir — outside the fixture root,
    never on any live path — and holds only the shim, so prepending it to
    the child's PATH can shadow nothing else.
    """
    bindir = ctx.workdir / "health-bin"
    bindir.mkdir(parents=True, exist_ok=True)
    shim = bindir / "tmutil"
    shim.write_text(_TMUTIL_SHIM, encoding="utf-8")
    shim.chmod(0o755)
    return bindir


def _launch_env(ctx, token: str, extra_env: dict | None) -> dict:
    env = dict(os.environ)
    env["LOS_ARCH_LAUNCH_TOKEN"] = token
    env["LOS_ARCH_AUDIT_LOG"] = str(ctx.log_path)
    env["LOS_OBSERVATIONS"] = str(ctx.observations_path)
    env["LOS_ARCH_RENDER_CHECK"] = "1"
    env["TZ"] = "Europe/Berlin"
    env["PYTHONPATH"] = str(ARCH_SITE) + os.pathsep + env.get("PYTHONPATH", "")
    if extra_env:
        env.update(extra_env)
    # A recovery context carries no operation and is never a health case.
    if getattr(ctx, "operation", None) in _HEALTH_SCENARIO_OPERATIONS:
        # Scoped after extras: the health observation must not depend on
        # whether the host carries macOS backup tooling or a configured
        # backup, so the controlled input is never dropped.
        bindir = _health_command_dir(ctx)
        path = env.get("PATH")
        env["PATH"] = (str(bindir) if not path
                       else str(bindir) + os.pathsep + path)
    return env


def launch(ctx: _CaseContext, argv: list[str],
           extra_env: dict | None = None, *, stdin: str | None = None) -> subprocess.CompletedProcess:
    """Run one child with its own audit window and a fresh launch token."""
    import arch_audit_hook

    token = f"scenario-{uuid.uuid4().hex}"
    ctx.tokens.append(token)
    env = _launch_env(ctx, token, extra_env)
    arch_audit_hook.install(str(ctx.log_path))
    try:
        # cwd=root: case-relative file references resolve inside the
        # fixture, so payloads (and the intent hashes covering them) hold
        # no per-run absolute path.
        if stdin is None:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=120, env=env, cwd=ctx.root)
        else:
            proc = _run_with_stdin_pipe(argv, stdin, env=env, cwd=ctx.root,
                                        timeout=120)
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    return proc


def _run_with_stdin_pipe(argv: list[str], data: str, *, env: dict, cwd: Path,
                         timeout: int) -> subprocess.CompletedProcess:
    """Feed a child's stdin through a raw pipe written with ``os.write``.

    ``subprocess.run(input=...)`` opens the pipe's write end with ``io.open``
    inside the audit window, which A19 reads as an unowned write by the
    harness process itself. A raw pipe gives the child the same FIFO stdin
    (the Keeper ingress requires one) and records no write at all.
    """
    read_fd, write_fd = os.pipe()
    try:
        handle = subprocess.Popen(argv, stdin=read_fd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=env,
                                  cwd=cwd)
    except BaseException:
        os.close(write_fd)
        raise
    finally:
        os.close(read_fd)
    try:
        view = memoryview(data.encode("utf-8"))
        while view:
            view = view[os.write(write_fd, view):]
    except BrokenPipeError:
        pass  # the child exited early; its own refusal is the outcome
    finally:
        os.close(write_fd)
    try:
        stdout, stderr = handle.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        handle.kill()
        handle.communicate()
        raise
    return subprocess.CompletedProcess(argv, handle.returncode, stdout, stderr)


def launch_many(ctx, argvs: list[list[str]],
                extra_envs: list[dict | None] | None = None,
                timeout: int = 300) -> list[subprocess.CompletedProcess]:
    """Run children concurrently under one shared audit window.

    Each child gets its own fresh launch token; ``check_witnesses`` still
    requires exactly one ``subprocess.Popen`` record per token. Used by the
    recovery scenarios (SPEC A16); the effect scenarios keep ``launch``.
    """
    import arch_audit_hook

    if extra_envs is None:
        extra_envs = [None] * len(argvs)
    assert len(extra_envs) == len(argvs)
    arch_audit_hook.install(str(ctx.log_path))
    try:
        handles = []
        for argv, extra in zip(argvs, extra_envs, strict=True):
            token = f"scenario-{uuid.uuid4().hex}"
            ctx.tokens.append(token)
            handles.append(subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=_launch_env(ctx, token, extra), cwd=ctx.root))
        results = []
        for argv, handle in zip(argvs, handles, strict=True):
            try:
                stdout, stderr = handle.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                handle.kill()
                stdout, stderr = handle.communicate()
            results.append(subprocess.CompletedProcess(
                argv, handle.returncode, stdout, stderr))
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    return results


def check_witnesses(ctx: _CaseContext) -> None:
    """Fail unless every issued token launched exactly once and fully witnessed."""
    import arch_audit_hook
    from arch_writes_fixtures import witness_failures

    records = arch_audit_hook.read_log(ctx.log_path)
    popens = [rec for rec in records if rec.get("event") == "subprocess.Popen"]
    problems = []
    for token in ctx.tokens:
        count = sum(1 for rec in popens if rec.get("token") == token)
        if count != 1:
            problems.append(
                f"token {token!r} has {count} subprocess.Popen records, want 1")
    problems.extend(witness_failures(records))
    problems.extend(render_violations(records))
    if problems:
        raise AssertionError("audit witness failure:\n" + "\n".join(problems))


def render_violations(records: list[dict]) -> list[str]:
    """A18 violations: audited I/O while a renderer ran (SPEC §3.5b).

    Every record whose ``render`` marker is not null fails the case as
    ``<operation>::<callback>::<event>``. Records without the field
    (install/completion witnesses) count as unmarked.
    """
    problems = []
    for rec in records:
        render = rec.get("render")
        if render is None:
            continue
        try:
            operation, callback = render
        except (TypeError, ValueError):
            problems.append(f"A18 malformed render marker: {render!r}")
            continue
        problems.append(
            f"A18 {operation}::{callback}::{rec.get('event')}: "
            f"renderer performed audited I/O")
    return problems


def check_render_purity_error(stderr: str) -> None:
    """Fail as an A18 violation when a child raised RenderPurityError."""
    import re

    if "RenderPurityError" not in stderr:
        return
    match = re.search(r"RenderPurityError: (\S+)", stderr)
    if match:
        try:
            operation, callback, _reason = match.group(1).split("::")
        except ValueError:
            operation, callback = "unknown", "unknown"
    else:
        operation, callback = "unknown", "unknown"
    raise AssertionError(
        f"A18 {operation}::{callback}::RenderPurityError: "
        f"renderer failed the purity check")


# --------------------------------------------------------------------------
# envelopes and argv
# --------------------------------------------------------------------------

def _substitute(value, ctx: _CaseContext):
    import os.path as _osp

    casedata_rel = _osp.relpath(ctx.workdir / "casedata", ctx.root)
    if isinstance(value, str):
        digest_token = re.fullmatch(r"<CASEDATA_SHA256:([^<>]+)>", value)
        if digest_token:
            if value not in ctx.fixture_digests:
                import hashlib

                base = (ctx.workdir / "casedata").resolve()
                path = (base / digest_token[1]).resolve()
                path.relative_to(base)  # Refuse a token that escapes its fixture inputs.
                ctx.fixture_digests[value] = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
            return ctx.fixture_digests[value]
        return (value.replace("<ROOT>", str(ctx.root))
                .replace("<FIXTURE_SNAPSHOT>", ctx.fixture_snapshot)
                .replace("<CASEDATA>", casedata_rel))
    if isinstance(value, list):
        return [_substitute(item, ctx) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, ctx) for key, item in value.items()}
    return value


def _default_artifact_ids(capability: str, key: str) -> list[str]:
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from learning_os.store.contracts.gateway import request_artifact_id
    finally:
        del sys.path[0]
    try:
        return [request_artifact_id(capability, key)]
    except ValueError:
        return []


def build_envelope(ctx: _CaseContext, operation: str, step: dict,
                   step_index: int) -> Path:
    """Seal the step's envelope with guards from the live fixture (SPEC §5.2)."""
    sys.path.insert(0, str(TESTS_DIR))
    try:
        from gateway_helpers import approved_v2_envelope
    finally:
        del sys.path[0]
    reuse = step.get("same_envelope_as")
    path = ctx.workdir / f"envelope-s{step_index}.json"
    if reuse is not None:
        source = ctx.workdir / f"envelope-s{reuse}.json"
        path.write_bytes(source.read_bytes())
        return path
    key = f"scenario-{operation}-{ctx.case_id}-s{step_index}"
    payload = _substitute(copy.deepcopy(step.get("request", {})), ctx)
    if "artifact_ids" in step:
        artifact_ids = list(step["artifact_ids"])
    else:
        artifact_ids = _default_artifact_ids(operation, key)
    envelope = approved_v2_envelope(
        ctx.root, capability=operation, payload=payload,
        artifact_ids=artifact_ids, idempotency_key=key)
    approval_kind = step.get("approval_kind", "operator-approval")
    if approval_kind != "operator-approval":
        # intent_sha256 covers no approval kind, so the binding survives.
        envelope["approval"]["kind"] = approval_kind
    channel = step.get("channel")
    if channel is not None:
        # The channel is part of the intent, so the approval is re-bound.
        from learning_os.store.contracts.gateway import intent_sha256

        envelope["channel"] = channel
        envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    path.write_text(json.dumps(envelope, indent=2, sort_keys=True)
                    + "\n", encoding="utf-8")
    return path


def _cli_command_for(operation: str, root: Path) -> str:
    if operation.startswith("cli."):
        return operation[len("cli."):]
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from learning_os.store.contracts.capability_catalog import command_definitions
    finally:
        del sys.path[0]
    definitions = command_definitions(root)
    if operation in definitions:
        return definitions[operation].cli_command
    # A relocated former ``cli.*`` operation (tests/architecture/
    # operation-moves.json) names its command in cli-operations.yaml.
    rows = yaml.safe_load((root / "system/contracts/cli-operations.yaml")
                          .read_text(encoding="utf-8"))["operations"]
    return rows[operation]["cli_command"]


def request_to_argv(operation: str, request: dict, root: Path) -> list[str]:
    """Render a gateway request to CLI flags for a capability command.

    Each field is rendered by its own argparse action in the operation's
    subparser (SPEC §5.2 "CLI transport", amendment (x) C3).
    """
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        import los
        from learning_os.store.contracts.payloads import subparsers
    finally:
        del sys.path[0]
    parser = subparsers(los.build_parser())[_cli_command_for(operation, root)]
    remaining = dict(request)
    argv: list[str] = []
    for action in parser._actions:
        if action.dest in ("help", "func"):
            continue
        if action.option_strings or action.dest not in remaining:
            continue
        value = remaining.pop(action.dest)
        argv.extend(_render_positional(action, value))
    for action in parser._actions:
        if not action.option_strings or action.dest not in remaining:
            continue
        value = remaining.pop(action.dest)
        argv.extend(_render_option(action, value))
    if remaining:
        raise ValueError(
            f"request keys have no CLI flag for {operation}: "
            f"{sorted(remaining)}")
    return argv


def _is_json_object_action(action) -> bool:
    """Whether the action converts with the shared ``json_object`` callable."""
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from learning_os.store.contracts.payloads import json_object
    finally:
        del sys.path[0]
    return action.type is json_object


def _is_json_array_action(action) -> bool:
    """Whether the action converts with the shared ``json_array`` callable."""
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from learning_os.store.contracts.payloads import json_array
    finally:
        del sys.path[0]
    return action.type is json_array


def _scalar_text(action, value) -> str:
    """One value as one argv word: a JSON string only for ``json_object``."""
    if isinstance(value, (dict, list)):
        if _is_json_object_action(action) or (isinstance(value, list) and _is_json_array_action(action)):
            return json.dumps(value, sort_keys=True)
        return str(value)
    return str(value)


def _takes_values(action) -> bool:
    """A list-valued action: ``nargs`` of ``+``, ``*`` or a positive int."""
    return action.nargs in ("+", "*") or (
        isinstance(action.nargs, int) and action.nargs > 0)


def _render_positional(action, value) -> list[str]:
    if _takes_values(action) and isinstance(value, list):
        return [_scalar_text(action, item) for item in value]
    if isinstance(value, bool):
        return [str(value)]
    if isinstance(value, (dict, list)):
        if _is_json_object_action(action) or (isinstance(value, list) and _is_json_array_action(action)):
            return [json.dumps(value, sort_keys=True)]
        return [str(value)]
    return [str(value)]


def _render_option(action, value) -> list[str]:
    flag = action.option_strings[0]
    if isinstance(action, (argparse._StoreTrueAction,
                           argparse._StoreFalseAction)):
        if value is None:
            return []
        return [flag] if value != action.default else []
    if isinstance(action, argparse._AppendAction) and isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend([flag, _scalar_text(action, item)])
        return out
    if _takes_values(action):
        items = value if isinstance(value, list) else [value]
        return [flag, *[_scalar_text(action, item) for item in items]]
    if value is None or value is False:
        return []
    if value is True:
        return [flag]
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_render_option(action, item))
        return out
    if isinstance(value, dict):
        return [flag, _scalar_text(action, value)]
    return [flag, str(value)]


def step_argv(ctx: _CaseContext, operation: str, step: dict,
              step_index: int) -> list[str]:
    """The child argv for one step (SPEC §5.2 transports)."""
    transport = step["transport"]
    if transport == "gateway":
        envelope_path = build_envelope(ctx, operation, step, step_index)
        channel = json.loads(envelope_path.read_text(encoding="utf-8"))["channel"]
        command = "ui-capability" if channel == "ui" else "capability"
        argv = ["--root", str(ctx.root), command, operation,
               "--payload-file", str(envelope_path)]
        if step.get("replay_only"):
            argv.append("--replay-only")
        return [sys.executable, str(LOS), *argv]
    if transport == "cli":
        if "argv" in step:
            rest = [str(item) for item in
                    _substitute(list(step["argv"]), ctx)]
        else:
            request = _substitute(copy.deepcopy(step.get("request", {})), ctx)
            rest = [_cli_command_for(operation, ctx.root),
                    *request_to_argv(operation, request, ctx.root)]
        return [sys.executable, str(LOS), "--root", str(ctx.root), *rest]
    raise ValueError(f"unknown transport: {transport}")


# --------------------------------------------------------------------------
# recording
# --------------------------------------------------------------------------

def _read_ledger_file(root: Path, *parts: str):
    path = root.joinpath(*parts)
    if not path.is_file():
        return None
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _session_ledger_path(root: Path):
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        from learning_os.store.session_ledger import session_ledger as _session_ledger
    finally:
        del sys.path[0]
    return _session_ledger(root)


def _snapshot_ledgers(root: Path) -> dict:
    ledgers = {
        "revisions": _read_ledger_file(
            root, "operations", "transactions", "revisions.yaml"),
        "idempotency": _read_ledger_file(
            root, "operations", "transactions", "idempotency.yaml"),
        "session": None,
    }
    ledger_path = _session_ledger_path(root)
    if ledger_path.is_file():
        ledgers["session"] = json.loads(ledger_path.read_text(
            encoding="utf-8"))
    return ledgers


def derive_outcome(exit_code: int, stdout: str, stderr: str,
                   stdout_json, new_receipts: list) -> str:
    """Classify one step's outcome for the recording."""
    if exit_code != 0 and new_receipts:
        return "committed-with-failure"
    if exit_code == 0:
        return "ok"
    if isinstance(stdout_json, dict) and isinstance(
            stdout_json.get("error"), dict):
        code = stdout_json["error"].get("code")
        if code == "INTERNAL_FAILURE":
            return "diagnostic-failure"
        return "refused"
    if "Traceback (most recent call last)" in stderr:
        return "diagnostic-failure"
    if exit_code in (2, 3):
        return "refused"
    if exit_code > 0:
        # A nonzero, non-refusal exit is a failed external step (git, the
        # validator): session-end passes those codes through.
        return "diagnostic-failure"
    return "unknown"


def uses_keeper_worker(step: dict, argv: list[str]) -> bool:
    if step["transport"] != "gateway":
        return False
    path = Path(argv[argv.index("--payload-file") + 1])
    return json.loads(path.read_text(encoding="utf-8"))["channel"] == "system-task"


def launch_step(ctx: _CaseContext, step: dict, argv: list[str]) -> subprocess.CompletedProcess:
    if not uses_keeper_worker(step, argv):
        return launch(ctx, argv)
    from learning_os.adapters import keeper_ingress

    # Keep the scenario audit hook active in the worker process. The broker
    # suite separately exercises the production isolated subprocess.
    argv = argv[2:]
    payload_index = argv.index("--payload-file") + 1
    envelope = Path(argv[payload_index]).read_text(encoding="utf-8")
    argv[payload_index] = "-"
    token, digest = keeper_ingress.new_handshake()
    # The worker's own argv carries no --root (it arrives on the pipe), so
    # LOS_FX binds its audit population to this case's world.
    return launch(
        ctx, [sys.executable, "-m", keeper_ingress.MODULE],
        extra_env={keeper_ingress.HANDSHAKE_ENV: digest, "LOS_FX": str(ctx.root)},
        stdin=keeper_ingress.request_text(token, "capability", argv, envelope),
    )


def _run_step(ctx: _CaseContext, file_operation: str, step: dict,
              step_index: int) -> dict:
    import arch_effects

    operation = step.get("operation", file_operation)
    before_tree = arch_effects.capture_tree(ctx.root)
    receipts_dir = ctx.root / "operations" / "transactions"
    before_receipts = [p.name for p in receipts_dir.glob("transaction-*.yaml")
                       ] if receipts_dir.is_dir() else []
    before_ledgers = _snapshot_ledgers(ctx.root)
    argv = step_argv(ctx, operation, step, step_index)
    proc = launch_step(ctx, step, argv)
    check_render_purity_error(proc.stderr)
    after_tree = arch_effects.capture_tree(ctx.root)
    after_ledgers = _snapshot_ledgers(ctx.root)
    receipts = arch_effects.new_receipts(before_receipts, ctx.root)
    changed = {}
    for path in sorted(set(before_tree) | set(after_tree)):
        if before_tree.get(path) != after_tree.get(path):
            changed[path] = after_tree.get(path)
    try:
        stdout_json = json.loads(proc.stdout) if proc.stdout.strip() else None
    except json.JSONDecodeError:
        stdout_json = None
    revisions = {}
    if before_ledgers["revisions"] != after_ledgers["revisions"]:
        revisions = {"before": before_ledgers["revisions"],
                     "after": after_ledgers["revisions"]}
    idempotency = {}
    if before_ledgers["idempotency"] != after_ledgers["idempotency"]:
        idempotency = {"before": before_ledgers["idempotency"],
                       "after": after_ledgers["idempotency"]}
    session_changed = None
    if not (before_ledgers["session"] is None
            and after_ledgers["session"] is None):
        session_changed = {"before": before_ledgers["session"],
                           "after": after_ledgers["session"]}
    return {
        "exit": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "stdout_json": stdout_json,
        "canonical_changed": changed,
        "receipts": receipts,
        "revisions_changed": revisions,
        "idempotency_changed": idempotency,
        "session_ledger_changed": session_changed,
        "outcome": derive_outcome(proc.returncode, proc.stdout, proc.stderr,
                                  stdout_json, receipts),
    }


# --------------------------------------------------------------------------
# normalize (SPEC §5.3)
# --------------------------------------------------------------------------

def _walk_strings(node, func):
    if isinstance(node, str):
        return func(node)
    if isinstance(node, list):
        return [_walk_strings(item, func) for item in node]
    if isinstance(node, dict):
        return {func(key) if isinstance(key, str) else key:
                _walk_strings(value, func)
                for key, value in node.items()}
    return node


def _is_tx_key(name) -> bool:
    return (isinstance(name, str)
            and (name in _TX_KEY_NAMES or name.endswith(_TX_KEY_SUFFIX)))


_INTENT_KEY_NAMES = frozenset(
    {"intent_sha256", "subject_sha256", "approval_subject_sha256", "record_sha256"})
_BARE_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _discover_identities(steps: list) -> tuple[set, set, set, set, set]:
    """Identity values per SPEC §5.3 rule 2 (amendments (x) C2 and (z) C8).

    A value under a JSON key named ``transaction_id``, ending in
    ``_transaction_id`` or named ``receipt_id``, plus each recorded
    receipt's own transaction id (its ``id`` field); a value under a JSON
    key named ``request_id``, ``idempotency_key`` or ``request_key``; or a
    ``sha256:`` value under a JSON key whose name contains ``snapshot``
    (or under ``expected``/``actual`` in a ``STALE_SNAPSHOT`` error's
    details). Parsed stdout JSON, receipts and ledgers are walked; nothing
    is discovered by regex over free text, and no string is classified by
    pattern alone.

    Two derived-digest families follow the same rule: approval and review
    digests hash already-tokenized snapshots and requests, so their literal
    bytes only cascade fixture changes. The other family is
    the ``sha256`` of a session-ledger ``paths`` row whose path lies under
    ``operations/`` (that file's content is recorded field-by-field in the
    receipts and ledgers, so its hash only repeats it). Canonical hashes
    are never discovered here.
    """
    tx: set[str] = set()
    keys: set[str] = set()
    snaps: set[str] = set()
    intents: set[str] = set()
    ledgers: set[str] = set()

    def visit(node) -> None:
        if isinstance(node, str):
            return
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("code") == _STALE_SNAPSHOT and isinstance(
                node.get("details"), dict):
            details = node["details"]
            for leaf in ("expected", "actual"):
                value = details.get(leaf)
                if (isinstance(value, str)
                        and _SHA256_RE.fullmatch(value) is not None):
                    snaps.add(value)
        for name, value in node.items():
            if _is_tx_key(name):
                if isinstance(value, str) and value:
                    tx.add(value)
            elif isinstance(name, str) and name in _KEY_NAMES:
                if isinstance(value, str) and value:
                    keys.add(value)
            elif (isinstance(name, str) and "snapshot" in name
                    and isinstance(value, str)
                    and _SHA256_RE.fullmatch(value) is not None):
                snaps.add(value)
            elif isinstance(name, str) and name in _INTENT_KEY_NAMES:
                # Only a well-formed digest is derived evidence; a
                # malformed value stays literal so it can never be
                # tokenized into looking valid.
                if (isinstance(value, str)
                        and _SHA256_RE.fullmatch(value) is not None):
                    intents.add(value)
            visit(value)

    for step in steps:
        for section in ("stdout_json", "receipts", "revisions_changed",
                        "idempotency_changed", "session_ledger_changed"):
            visit(step.get(section))
        for receipt in step.get("receipts") or []:
            if isinstance(receipt, dict):
                own = receipt.get("id")
                if isinstance(own, str) and own:
                    tx.add(own)
        changed = step.get("session_ledger_changed")
        if isinstance(changed, dict):
            for side in ("before", "after"):
                envelope = changed.get(side)
                if not isinstance(envelope, dict):
                    continue
                paths = envelope.get("paths")
                if not isinstance(paths, dict):
                    continue
                for row_path, row in paths.items():
                    if (isinstance(row_path, str)
                            and row_path.startswith("operations/")
                            and isinstance(row, dict)
                            and isinstance(row.get("sha256"), str)
                            and _BARE_SHA256_RE.fullmatch(row["sha256"])):
                        ledgers.add(row["sha256"])
    return tx, keys, snaps, intents, ledgers


def _ledger_strings(node) -> list[str]:
    """Every string in a recorded ledger, in sorted JSON-path order."""
    out: list[str] = []

    def visit(node) -> None:
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, dict):
            for name in sorted(node, key=str):
                visit(name)
                visit(node[name])
        elif isinstance(node, list):
            for item in node:
                visit(item)

    visit(node)
    return out


def _number_family(values: set, texts: list, ledger_runs: list,
                   prefix: str) -> dict:
    """Number one token family by first appearance (amendment (x) C5).

    Across stdout, stderr and receipts first (every step, in order), then
    across the recorded ledgers in walk order. The value itself breaks ties,
    so the numbering is total.
    """
    def rank(value: str):
        for index, text in enumerate(texts):
            at = text.find(value)
            if at >= 0:
                return (0, index, at)
        for index, run in enumerate(ledger_runs):
            if value in run:
                return (1, index, run.index(value))
        return (2, 0, 0)

    return {value: f"{prefix}{n + 1}"
            for n, value in enumerate(sorted(values, key=lambda v: (rank(v), v)))}


def _single_steps(recording: dict) -> list:
    if isinstance(recording.get("steps"), list):
        return recording["steps"]
    return [recording]


def _git_commit_exists(root: str, sha: str) -> bool:
    """Whether git proves sha names a commit in the fixture (D7 binding)."""
    try:
        proc = subprocess.run(
            ["git", "-C", root, "rev-parse", "--verify", "--quiet",
             f"{sha}^{{commit}}"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _qualifying_commit_sha(envelope) -> str | None:
    """The stored SHA iff the envelope is a v3 committed_unpushed identity.

    Anything else — another state, another version, a missing, null or
    malformed SHA — is not the declared D7 identity and never seeds the
    SHA family.
    """
    if not isinstance(envelope, dict):
        return None
    if envelope.get("schema_version") != 3:
        return None
    if envelope.get("state") != "committed_unpushed":
        return None
    sha = envelope.get("commit_sha")
    if not isinstance(sha, str) or _SHA40_RE.fullmatch(sha) is None:
        return None
    return sha


def _discover_commit_shas(steps: list, root: str) -> dict[str, str]:
    """Evidence-bound commit_sha value -> SHA<n> token (D7).

    Candidates come only from commit_sha keys of recorded v3
    committed_unpushed envelopes (before then after, in step order);
    each must then identify an existing commit in the fixture.
    Unbacked or malformed values never map; distinct commits number
    distinctly.
    """
    ordered: list[str] = []
    for step in steps:
        changed = step.get("session_ledger_changed")
        if not isinstance(changed, dict):
            continue
        for side in ("before", "after"):
            sha = _qualifying_commit_sha(changed.get(side))
            if sha is not None and sha not in ordered:
                ordered.append(sha)
    mapping: dict[str, str] = {}
    for sha in ordered:
        if _git_commit_exists(root, sha):
            mapping[sha] = f"SHA{len(mapping) + 1}"
    return mapping


def _apply_commit_shas(recording: dict, mapping: dict[str, str]) -> dict:
    """Normalize only the bound ledger positions and refusal stream (D7).

    Qualifying commit_sha values map in place; stderr maps only inside
    the exact `already committed as <sha>;` refusal naming a bound SHA.
    stdout, other keys, other streams and other hex are untouched.
    """
    for step in _single_steps(recording):
        changed = step.get("session_ledger_changed")
        if isinstance(changed, dict):
            for side in ("before", "after"):
                envelope = changed.get(side)
                sha = _qualifying_commit_sha(envelope)
                if sha in mapping:
                    envelope["commit_sha"] = mapping[sha]
        stderr = step.get("stderr", "")
        if _COMMITTED_REFUSAL_TEMPLATE in stderr:
            for sha, token in mapping.items():
                stderr = stderr.replace(
                    f"{_COMMITTED_REFUSAL_TEMPLATE}{sha};",
                    f"{_COMMITTED_REFUSAL_TEMPLATE}{token};")
            step["stderr"] = stderr
    return recording


def normalize(recording: dict, root: str | Path, *, fixture_snapshot: str | None = None,
              fixture_digests: dict[str, str] | None = None) -> dict:
    """Apply the SPEC §5.3 rules; returns a new recording.

    For sequences the TX/KEY/SNAP mapping is shared across steps so that
    cross-references (exact replay, snapshot chains) keep one token.
    """
    root = str(root)
    materials = str(Path(root).parent / "materials")
    learningos = str(Path(root).parent)
    recording = _walk_strings(
        copy.deepcopy(recording),
        lambda text: text.replace(root, "<ROOT>").replace(
            materials, "<MATERIALS>").replace(
            learningos, "<LEARNINGOS>"))
    if fixture_snapshot is not None:
        recording = _walk_strings(recording, lambda text: text.replace(
            fixture_snapshot, "<FIXTURE_SNAPSHOT>"))
    for token, digest in (fixture_digests or {}).items():
        recording = _walk_strings(recording, lambda text, digest=digest, token=token:
                                  text.replace(digest, token))
    steps = _single_steps(recording)
    tx_values, key_values, snap_values, _, _ = _discover_identities(steps)

    def _texts_and_runs(units: list) -> tuple[list, list]:
        texts: list = []
        runs: list = []
        for step in units:
            texts.append(step.get("stdout", ""))
            texts.append(step.get("stderr", ""))
            texts.append(json.dumps(step.get("receipts", []), sort_keys=True))
        for step in units:
            for section in ("revisions_changed", "idempotency_changed",
                            "session_ledger_changed"):
                runs.append(_ledger_strings(step.get(section)))
        return texts, runs

    def _apply(mapping: dict, node: dict) -> dict:
        def _map(text: str) -> str:
            # Longest first, so `request-<key>` maps as a unit before `<key>`.
            for original in sorted(mapping, key=len, reverse=True):
                if original in text:
                    text = text.replace(original, mapping[original])
            return text

        return _walk_strings(node, _map)

    texts, ledger_runs = _texts_and_runs(steps)
    mapping = {}
    mapping.update(_number_family(tx_values, texts, ledger_runs, "TX"))
    mapping.update(_number_family(key_values, texts, ledger_runs, "KEY"))
    mapping.update(_number_family(snap_values, texts, ledger_runs, "SNAP"))
    recording = _apply(mapping, recording)
    # Derived digests are discovered and numbered only after the identity
    # families above are applied: ledger numbering follows first appearance
    # among session-ledger paths, whose names the TX family rewrites, so
    # numbering on the raw form would order a live run differently from a
    # recording that already carries TX tokens. A value already claimed as
    # an identity is gone by now and keeps that family's token.
    steps = _single_steps(recording)
    _, _, _, intent_values, ledger_values = _discover_identities(steps)
    texts, ledger_runs = _texts_and_runs(steps)
    derived = {}
    derived.update(_number_family(intent_values, texts, ledger_runs, "INTENT"))
    derived.update(_number_family(ledger_values, texts, ledger_runs, "LEDGER"))

    def _derived_walk(node):
        # Position-aware: canonical digests stay exact even when the same
        # value is also a derived digest elsewhere in the recording.
        if isinstance(node, dict):
            out = {}
            for name, value in node.items():
                if name == "canonical_changed" or name in (
                        "sha256_after", "sha256_before"):
                    out[name] = value
                else:
                    out[name] = _derived_walk(value)
            return out
        if isinstance(node, list):
            return [_derived_walk(item) for item in node]
        if isinstance(node, str):
            for original in sorted(derived, key=len, reverse=True):
                if original in node:
                    node = node.replace(original, derived[original])
            return node
        return node

    recording = _derived_walk(recording)
    # D7 SHA family, after the TX/KEY/SNAP map (disjoint values) and
    # before the stream-agnostic elapsed redaction.
    sha_mapping = _discover_commit_shas(_single_steps(recording), root)
    if sha_mapping:
        recording = _apply_commit_shas(recording, sha_mapping)
    recording = _walk_strings(
        recording, lambda text: _ELAPSED_RE.sub(r"\1(Xs)", text))
    # D16 stderr rule, last. A no-op until S14 introduces the prefix.
    for step in _single_steps(recording):
        step["stderr"] = _D16_RE.sub("los: ", step.get("stderr", ""))
        # Stage 6 adds one approved read verb. Old usage recordings retain
        # their bytes; normalize exactly that extra root choice, no behavior.
        if "usage: los" in step["stderr"] or "choose from" in step["stderr"]:
            for added in ("study-sequence", "workspace-complete", "module-status-update"):
                step["stderr"] = (
                    step["stderr"]
                    .replace(f",{added}", "")
                    .replace(f", '{added}'", "")
                    .replace(f", {added}", "")
                )
    return recording


def reconcile_recorded(recording: dict) -> list[str]:
    """A2 report-mode check over a recording: every recorded canonical change
    must have an owning receipt entry. Prints nothing; returns violations."""
    violations = []
    steps = recording.get("steps")
    units = ([(index, step) for index, step in enumerate(steps)]
             if isinstance(steps, list) else [(None, recording)])
    for index, unit in units:
        entries = []
        for receipt in unit.get("receipts", []):
            writes = receipt.get("writes") if isinstance(receipt, dict) else None
            if isinstance(writes, list):
                entries.extend(
                    (row.get("path"), row.get("sha256_after"))
                    for row in writes if isinstance(row, dict))
        for path, after in sorted(unit.get("canonical_changed", {}).items()):
            if not any(entry_path == path and sha_after == after
                       for entry_path, sha_after in entries):
                where = f"step {index} " if index is not None else ""
                violations.append(
                    f"{where}unaccounted canonical change: {path}")
    return violations


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------

def _prepare_world(case: dict, operation: str, workdir: Path,
                   *, with_git: bool = True) -> _CaseContext:
    workdir = Path(workdir)
    container = workdir / "fx"
    now_iso = case["observations"]["now"]
    root, snap = _materialize_committed_fixture(
        case.get("fixture", "rich_world"), now_iso, container,
        case.get("git"), with_git=with_git)
    observations_path = _write_observations(
        workdir, case["observations"], operation, case["id"], root,
        case.get("fixture_mtime", FIXTURE_MTIME_DEFAULT))
    # The case's data directory, copied to a stable depth beside the
    # fixture so <CASEDATA> substitutes a relative path: an absolute
    # committed path would leak the checkout location into intent hashes.
    ctx = _CaseContext(root=root, workdir=workdir,
                       observations_path=observations_path,
                       operation=operation, case_id=case["id"],
                       fixture_snapshot=snap)
    committed = CASEDATA_DIR / operation / case["id"]
    if committed.is_dir():
        import shutil

        shutil.copytree(committed, workdir / "casedata")
        for path in (workdir / "casedata").rglob("*"):
            if not path.is_file():
                continue
            content = path.read_bytes()
            if b"<FIXTURE_SNAPSHOT>" not in content:
                continue
            # Re-seal only a declaration explicitly asking for a live approval.
            # Intentional corrupt subjects remain literal and are never healed.
            text = content.decode("utf-8").replace("<FIXTURE_SNAPSHOT>", ctx.fixture_snapshot)
            if "<FIXTURE_INTENT>" in text:
                from learning_os.store.contracts.gateway import intent_sha256
                envelope = json.loads(text)
                approval = envelope.get("approval") if isinstance(envelope, dict) else None
                if isinstance(approval, dict) and approval.get("subject_sha256") == "<FIXTURE_INTENT>":
                    approval["subject_sha256"] = intent_sha256(envelope)
                    text = json.dumps(envelope, indent=2, sort_keys=True) + "\n"
            path.write_text(text, encoding="utf-8")
    return ctx


#: ``(witness file, "<operation>:<case-id>")`` -> the ``(operation, site)``
#: pairs that case's own run witnessed, for every case this process ran
#: through :func:`run_case`/:func:`run_sequence` while
#: ``LOS_SITE_WITNESS_FILE`` was set (SPEC (bh)). A9 attributes a declared
#: site to a case that declares it from this map, not from the shared
#: session file alone.
CASE_SITE_WITNESSES: dict[tuple[str, str], set[tuple[str, str]]] = {}


@contextlib.contextmanager
def _case_site_witnesses(operation: str, case_id: str):
    """Collect one case's witness lines privately, then hand them on (bh).

    The case runs against a private witness file, so its children write
    only that case's lines there. Afterwards the lines are appended
    unchanged, in order, to the witness file that was set, and only then
    are their non-null sites attributed to the case. A failed append is
    swallowed, as the hook swallows one (SPEC (bf) item 10.2): the case
    stays unattributed and the missing line fails the A9 match.
    """
    from arch_audit_hook import SITE_WITNESS_ENV

    dest = os.environ.get(SITE_WITNESS_ENV)
    if not dest:
        yield
        return
    fd, private = tempfile.mkstemp(prefix="los-case-sites-", suffix=".jsonl")
    os.close(fd)
    os.environ[SITE_WITNESS_ENV] = private
    try:
        yield
    finally:
        os.environ[SITE_WITNESS_ENV] = dest
        data = Path(private).read_bytes()
        Path(private).unlink()
        try:
            with open(dest, "ab") as handle:
                handle.write(data)
        except OSError:
            pass
        else:
            sites = CASE_SITE_WITNESSES.setdefault(
                (dest, f"{operation}:{case_id}"), set())
            for line in data.decode("utf-8", "replace").splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) \
                        and isinstance(record.get("site"), str):
                    sites.add((record.get("operation"), record["site"]))


def persist_case_audit(ctx: _CaseContext) -> None:
    """Append one case's audit log to the A19 population (SPEC §3.6).

    Copies ``ctx.log_path`` to ``<audit-dir>/<operation>__<case>.jsonl``
    with a leading case header (world root for same-run receipt lookup)
    and appends the case name to ``cases.txt``. A missing audit
    directory (runs outside pytest) is a no-op; a failed copy leaves
    the population incomplete and the zz test fails closed.
    """
    audit_dir = os.environ.get("LOS_ARCH_AUDIT_DIR")
    if not audit_dir:
        return
    dest_dir = Path(audit_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{ctx.operation}__{ctx.case_id}"
    import uuid

    dest = dest_dir / f"{name}--{uuid.uuid4().hex}.jsonl"
    header = {"event": "case", "operation": ctx.operation,
              "case": ctx.case_id, "root": str(ctx.root)}
    with open(dest, "x", encoding="utf-8") as out:
        out.write(json.dumps(header) + "\n")
        # Missing evidence must raise rather than create a header-only log.
        out.write(ctx.log_path.read_text(encoding="utf-8"))
    with open(dest_dir / "cases.txt", "a", encoding="utf-8") as cases:
        cases.write(name + "\n")


def run_case(case: dict, operation: str, workdir: str | Path) -> dict:
    """Run one non-sequence case; returns the normalized §5.3 recording."""
    if case.get("kind") == "sequence":
        raise ValueError("use run_sequence for sequence cases")
    with _case_site_witnesses(operation, case["id"]):
        ctx = _prepare_world(case, operation, Path(workdir))
        recording = _run_step(ctx, operation, case, 0)
        check_witnesses(ctx)
        persist_case_audit(ctx)
    return normalize(recording, ctx.root, fixture_snapshot=ctx.fixture_snapshot,
                     fixture_digests=ctx.fixture_digests)


def run_sequence(case: dict, operation: str, workdir: str | Path) -> dict:
    """Run one sequence case in a single world; returns {"steps": [...]}."""
    with _case_site_witnesses(operation, case["id"]):
        ctx = _prepare_world(case, operation, Path(workdir))
        steps = []
        for index, step in enumerate(case.get("steps", [])):
            full = {"operation": operation, **step}
            result = _run_step(ctx, operation, full, index)
            result["step"] = index
            result["transport"] = step["transport"]
            if step["transport"] == "gateway":
                result["operation"] = full["operation"]
            elif "argv" in step:
                result["argv"] = [str(item) for item in step["argv"]]
            else:
                request = _substitute(
                    copy.deepcopy(step.get("request", {})), ctx)
                result["argv"] = [
                    _cli_command_for(full["operation"], ctx.root),
                    *request_to_argv(full["operation"], request, ctx.root)]
            steps.append(result)
        check_witnesses(ctx)
        persist_case_audit(ctx)
    return normalize({"steps": steps}, ctx.root, fixture_snapshot=ctx.fixture_snapshot,
                     fixture_digests=ctx.fixture_digests)

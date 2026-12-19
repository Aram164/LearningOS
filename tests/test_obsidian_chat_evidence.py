"""Phase 4: current-turn managed-read evidence and the controller's one citation pass.

Envelopes come from the real executor and the server's own renderer on a synthetic
repository. Item events have the shape Codex 0.179.0 emitted when it was probed with
a scripted server: ``status`` is ``"failed"`` for ``isError: true``, JSON-RPC errors
and timeouts, and the completed result is ``{content, structured_content}``. The
runtime witness at the end drives an installed Codex CLI, the confined launcher and
a loopback model stub; it needs macOS Seatbelt and runs in the hosted macOS job.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

import pytest
import yaml
from conftest import build_mini_repo
from repo_builders import _add_material_overview, add_curriculum, write_minimal_pdf, write_yaml

from learning_os.adapters import obsidian_chat, obsidian_chat_evidence
from learning_os.adapters.obsidian_chat import (
    CITE_ALIASES,
    CITE_LINKS,
    ChatContext,
    ChatRequest,
    advertise_aliases,
    citation_checks,
    render_brief,
    verify_citations,
)
from learning_os.adapters.obsidian_chat_citations import resolve_citations
from learning_os.adapters.obsidian_chat_evidence import (
    CODEX_EVIDENCE_VERSIONS,
    MAX_TOOL_TEXT_BYTES,
    REASONS,
    ManagedReadCollector,
    TurnEvidence,
    delivered_pages,
)
from learning_os.adapters.obsidian_chat_provider import (
    TURN_COMPLETED,
    TURN_EVIDENCE,
    TURN_OUTCOME,
    ProviderConfig,
    codex_argv,
    codex_binary,
    codex_env,
    read_codex_events,
)
from learning_os.adapters.research_executor import ResearchExecutor
from learning_os.adapters.research_tool_server import render_evidence_v1
from learning_os.store.materials.presentation import material_open_url

REPO_ROOT = Path(__file__).resolve().parent.parent
DARWIN_SEATBELT = sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file()
LECTURE = {"material": "demo/lecture-01.pdf", "pages": "pdf p. 1"}
RANGE = {"material": "demo/lecture-01.pdf", "pages": "pdf pp. 1-2"}
CLIPPED = {"material": "demo/long.pdf", "pages": "pdf p. 1"}
OUTSIDE = {"material": "../outside.pdf", "pages": "pdf p. 1"}


def _demo_root(base: Path) -> Path:
    root = build_mini_repo(base)
    add_curriculum(root)
    _add_material_overview(root)
    sources_path = root / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(sources_path, sources)
    materials = root.parent / "materials/demo"
    write_minimal_pdf(materials / "lecture-01.pdf", [
        "Managed research span evidence", "Second page about index structures", "Third page",
    ])
    write_minimal_pdf(materials / "long.pdf", [" ".join(["clipped"] * 1100)])
    return root


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def genuine(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    """Replies the managed server renders for real executions on synthetic PDFs."""
    root = _demo_root(tmp_path_factory.mktemp("evidence"))
    executor = ResearchExecutor(root, core_root=REPO_ROOT)
    texts: dict[str, object] = {}
    for name, arguments in (("lecture", LECTURE), ("range", RANGE), ("clipped", CLIPPED),
                            ("outside", OUTSIDE)):
        payload, is_error = render_evidence_v1(executor.execute(dict(arguments)))
        texts[name] = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        texts[name + "_error"] = is_error
    texts["digest"] = _digest(root.parent / "materials/demo/lecture-01.pdf")
    texts["root"] = root
    return texts


def _started(item_id: str, arguments: object, *, server: str = "learningos_research",
             tool: str = "material_span") -> dict[str, object]:
    return {"id": item_id, "type": "mcp_tool_call", "server": server, "tool": tool,
            "arguments": copy.deepcopy(arguments), "result": None, "error": None,
            "status": "in_progress"}


def _completed(item_id: str, arguments: object, text: str, *, status: str = "completed",
               error: object = None, server: str = "learningos_research",
               tool: str = "material_span") -> dict[str, object]:
    return {"id": item_id, "type": "mcp_tool_call", "server": server, "tool": tool,
            "arguments": copy.deepcopy(arguments),
            "result": {"content": [{"type": "text", "text": text}], "structured_content": None},
            "error": error, "status": status}


def _collect(*events: tuple[str, dict[str, object]], turn: bool = True) -> TurnEvidence:
    collector = ManagedReadCollector()
    if turn:
        collector.observe("turn.started", {})
    for kind, item in events:
        collector.observe(kind, item)
    return collector.snapshot()


def _read(item_id: str, arguments: object, text: str, **completed: object
          ) -> tuple[tuple[str, dict[str, object]], tuple[str, dict[str, object]]]:
    return (("item.started", _started(item_id, arguments)),
            ("item.completed", _completed(item_id, arguments, text, **completed)))  # type: ignore[arg-type]


def _edited(text: str, edit) -> str:
    envelope = json.loads(text)
    edit(envelope["result"]["spans"][0])
    return json.dumps(envelope, ensure_ascii=False, sort_keys=True)


# --- the collector on genuine envelopes ---


def test_genuine_reads_yield_exactly_their_delivered_pages(genuine):
    digest = genuine["digest"]
    assert genuine["lecture_error"] is False and genuine["outside_error"] is True
    one = _collect(*_read("item_1", LECTURE, genuine["lecture"]))
    assert one.reliable and one.pages == {(digest, 1)}
    assert dict(one.counts) == {"completed": 1, "pages": 1, "started": 1, "validated": 1}
    both = _collect(*_read("item_1", RANGE, genuine["range"]))
    assert both.pages == {(digest, 1), (digest, 2)}


def test_a_clipped_page_validates_but_is_not_delivered(genuine):
    span = json.loads(genuine["clipped"])["result"]["spans"][0]
    assert span["pages_partially_delivered"] == [1] and span["pages_delivered"] == []
    clipped = _collect(*_read("item_1", CLIPPED, genuine["clipped"]))
    assert clipped.reliable and clipped.pages == frozenset()
    assert clipped.counts["validated"] == 1 and "pages" not in clipped.counts


@pytest.mark.parametrize(("status", "error", "reason"), [
    ("failed", None, "not_completed"),           # isError: true with convincing content
    ("failed", {"message": "tool call error"}, "not_completed"),  # JSON-RPC error, timeout
    ("completed", {"message": "late error"}, "not_completed"),
    ("in_progress", None, "not_completed"),
], ids=["is-error-convincing", "protocol-error", "error-set", "not-terminal"])
def test_only_a_completed_status_without_error_counts(genuine, status, error, reason):
    evidence = _collect(*_read("item_1", LECTURE, genuine["lecture"], status=status, error=error))
    assert evidence.pages == frozenset() and evidence.counts[reason] == 1


def test_an_absent_status_is_never_success(genuine):
    started, (kind, item) = _read("item_1", LECTURE, genuine["lecture"])
    del item["status"]
    evidence = _collect(started, (kind, item))
    assert evidence.pages == frozenset() and evidence.counts["not_completed"] == 1


def test_typed_failure_and_cancellation_envelopes_yield_nothing(genuine):
    cancelled = json.dumps({"failure": "cancelled", "format": "evidence-v1", "reason": None,
                            "state": "cancelled"}, sort_keys=True)
    for arguments, text in ((OUTSIDE, genuine["outside"]), (LECTURE, cancelled)):
        evidence = _collect(*_read("item_1", arguments, text))
        assert evidence.pages == frozenset()
        assert set(evidence.counts) & {"not_completed_envelope", "request_refused"}


def test_a_protocol_error_item_without_result_yields_nothing():
    item = _completed("item_1", LECTURE, "", status="failed", error={"message": "Mcp error"})
    item["result"] = None
    evidence = _collect(("item.started", _started("item_1", LECTURE)), ("item.completed", item))
    assert evidence.pages == frozenset() and evidence.counts["not_completed"] == 1


def test_interrupted_unpaired_and_out_of_turn_items_yield_nothing(genuine):
    started, completed = _read("item_1", LECTURE, genuine["lecture"])
    assert _collect(started).pages == frozenset()
    unjoined = _collect(completed)
    assert unjoined.pages == frozenset() and unjoined.counts["unjoined"] == 1
    early = _collect(started, completed, turn=False)
    assert early.pages == frozenset() and early.counts["before_turn"] == 2
    assert not early.reliable


def test_a_second_turn_start_makes_the_turn_unreliable(genuine):
    collector = ManagedReadCollector()
    collector.observe("turn.started", {})
    for kind, item in _read("item_1", LECTURE, genuine["lecture"]):
        collector.observe(kind, item)
    collector.observe("turn.started", {})
    snapshot = collector.snapshot()
    assert not snapshot.reliable and snapshot.counts["repeated_turn"] == 1


def test_other_servers_tools_and_malformed_ids_are_excluded(genuine):
    for server, tool in (("other_server", "material_span"), ("learningos_research", "shell")):
        events = (("item.started", _started("item_1", LECTURE, server=server, tool=tool)),
                  ("item.completed", _completed("item_1", LECTURE, genuine["lecture"],
                                                server=server, tool=tool)))
        evidence = _collect(*events)
        assert evidence.pages == frozenset() and evidence.counts["other_tool"] == 2
    for bad_id in (None, "", 7, "x" * 129):
        item = _started("item_1", LECTURE)
        item["id"] = bad_id
        assert _collect(("item.started", item)).counts["malformed_item"] == 1


def test_exact_duplicates_are_ignored_and_conflicting_reuse_drops_the_item(genuine):
    started, completed = _read("item_1", LECTURE, genuine["lecture"])
    twice = _collect(started, started, completed, completed)
    assert twice.pages == {(genuine["digest"], 1)} and twice.counts["duplicate"] == 2
    other = _completed("item_1", LECTURE, genuine["range"])
    reused = _collect(started, completed, ("item.completed", other))
    assert reused.pages == frozenset() and reused.counts["conflicting_reuse"] == 1
    restarted = _collect(started, completed, ("item.started", _started("item_1", RANGE)))
    assert restarted.pages == frozenset()
    mismatch = _collect(started, ("item.completed", _completed("item_1", RANGE, genuine["range"])))
    assert mismatch.pages == frozenset() and mismatch.counts["conflicting_reuse"] == 1


@pytest.mark.parametrize("conflict", ["other-before", "other-after", "early-terminal", "changed-start"])
def test_ambiguous_item_id_never_supplies_a_page(genuine, conflict):
    started, completed = _read("item_1", LECTURE, genuine["lecture"])
    other = ("item.started", _started("item_1", LECTURE, server="other_server"))
    events = {
        "other-before": (other, started, completed),
        "other-after": (started, completed, other),
        "early-terminal": (completed, started, completed),
        "changed-start": (started, completed, ("item.started", started[1] | {"status": "failed"})),
    }
    evidence = _collect(*events[conflict])
    assert not evidence.pages and not evidence.counts.get("pages")


@pytest.mark.parametrize("shape", ["two-items", "structured", "extra-key", "not-text", "no-result"])
def test_the_result_must_be_one_text_item(genuine, shape):
    started, (kind, item) = _read("item_1", LECTURE, genuine["lecture"])
    result = item["result"]
    assert isinstance(result, dict)
    if shape == "two-items":
        result["content"].append({"type": "text", "text": "more"})
    elif shape == "structured":
        result["structured_content"] = json.loads(genuine["lecture"])
    elif shape == "extra-key":
        result["content"][0]["annotations"] = None
    elif shape == "not-text":
        result["content"][0]["type"] = "image"
    else:
        item["result"] = None
    evidence = _collect(started, (kind, item))
    assert evidence.pages == frozenset() and evidence.counts["result_shape"] == 1


def test_broken_or_oversized_text_is_never_salvaged(genuine):
    text = genuine["lecture"]
    assert "open_url" in text
    for broken in (text[: len(text) // 2], text.replace('"format"', '"state": "completed", "format"')):
        evidence = _collect(*_read("item_1", LECTURE, broken))
        assert evidence.pages == frozenset() and evidence.counts["undecodable"] == 1
    huge = _edited(text, lambda span: span.update(reason="x" * MAX_TOOL_TEXT_BYTES))
    evidence = _collect(*_read("item_1", LECTURE, huge))
    assert evidence.pages == frozenset() and evidence.counts["oversized"] == 1


def test_request_result_and_contract_must_correspond(genuine):
    cases = [
        ({"material": "demo/lecture-01.pdf", "pages": "pdf p. 2"}, "no_correspondence"),
        ({"material": "demo/long.pdf", "pages": "pdf p. 1"}, "no_correspondence"),
        (LECTURE | {"file_sha256": "sha256:" + "0" * 64}, "no_correspondence"),
        (LECTURE | {"compact": False}, "contract_mismatch"),
        (LECTURE | {"pages": 1}, "request_refused"),
        ({"material": "/etc/passwd.pdf", "pages": "pdf p. 1"}, "request_refused"),
    ]
    for arguments, reason in cases:
        evidence = _collect(*_read("item_1", arguments, genuine["lecture"]))
        assert evidence.pages == frozenset() and evidence.counts[reason] == 1, arguments


@pytest.mark.parametrize("edit", [
    lambda span: span.update(pages_partially_delivered=[1]),
    lambda span: span.update(pages_unreadable=[1]),
    lambda span: span.update(pages_undecoded=[1]),
    lambda span: span.update(excerpt=span["excerpt"].replace("--- PDF p.1 ---\n", "")),
    lambda span: span.update(pages_delivered=[1, 1]),
], ids=["also-partial", "also-unreadable", "also-undecoded", "header-missing", "repeated"])
def test_contradictory_delivery_yields_nothing(genuine, edit):
    text = _edited(genuine["lecture"], edit)
    evidence = _collect(*_read("item_1", LECTURE, text))
    assert evidence.pages == frozenset()
    assert set(evidence.counts) & {"contradictory_delivery", "schema", "no_correspondence"}


@pytest.mark.parametrize("excerpt", [
    "--- PDF p.1 ---\n",
    "--- PDF p.1 ---\n \n--- PDF p.2 ---\nOnly the second page\n",
    "--- PDF p.1 ---\nFirst\n--- PDF p.2 ---\nSecond without its terminator",
])
def test_missing_page_body_or_uncertain_end_declines_delivery(genuine, excerpt):
    args, name = (RANGE, "range") if "p.2" in excerpt else (LECTURE, "lecture")
    text = _edited(genuine[name], lambda span: span.update(excerpt=excerpt))
    evidence = _collect(*_read("item_1", args, text))
    assert not evidence.pages


def test_delivered_pages_reads_only_pages_delivered(genuine):
    result = json.loads(genuine["range"])["result"]
    digest = genuine["digest"]
    assert delivered_pages(result) == {(digest, 1), (digest, 2)}
    span = result["spans"][0]
    span["excerpt_omitted"] = "covered"
    assert delivered_pages(result) is None
    del span["excerpt_omitted"]
    span["cached_text_fallback"] = {"extractor": "pdftotext+pypdf", "file_sha256": digest,
                                   "pages": [3], "text": "cached", "truncated": False}
    assert delivered_pages(result) == {(digest, 1), (digest, 2)}
    span["pages_delivered"] = []
    assert delivered_pages(result) == frozenset()


def test_limits_decline_instead_of_growing(genuine, monkeypatch):
    monkeypatch.setattr(obsidian_chat_evidence, "MAX_TRACKED_ITEMS", 1)
    first = _read("item_1", LECTURE, genuine["lecture"])
    second = _read("item_2", RANGE, genuine["range"])
    evidence = _collect(*first, *second)
    assert evidence.pages == {(genuine["digest"], 1)} and evidence.counts["item_limit"] == 1
    monkeypatch.setattr(obsidian_chat_evidence, "MAX_TRACKED_ITEMS", 512)
    monkeypatch.setattr(obsidian_chat_evidence, "MAX_PAGE_IDENTITIES", 1)
    evidence = _collect(*second)
    assert evidence.pages == frozenset() and evidence.counts["page_limit"] == 1


def test_hostile_items_never_raise_and_counts_stay_in_vocabulary(genuine):
    collector = ManagedReadCollector()
    collector.observe("turn.started", {})
    hostile: list[object] = [
        {}, {"id": "a"}, {"id": "a", "server": "learningos_research", "tool": "material_span"},
        _started("b", {"material": [1, {"x": None}]}),
        _completed("b", {"material": [1, {"x": None}]}, "[" * 5000),
        _started("c", float("inf")), _started("d", "\ud800"),
        _completed("d", "\ud800", "\ud800"),
        _started("e", LECTURE) | {"result": "not a dict"},
        _completed("e", LECTURE, genuine["lecture"]) | {"result": ["x"]},
        _completed("e", LECTURE, genuine["lecture"]) | {"status": None},
    ]
    for item in hostile:
        for kind in ("item.started", "item.completed", "item.updated"):
            collector.observe(kind, item)  # type: ignore[arg-type]
    snapshot = collector.snapshot()
    assert snapshot.pages == frozenset()
    assert set(snapshot.counts) <= REASONS
    assert isinstance(snapshot.counts, MappingProxyType)


def test_a_missing_schema_makes_the_turn_unreliable(genuine, tmp_path):
    collector = ManagedReadCollector(tmp_path)
    collector.observe("turn.started", {})
    for kind, item in _read("item_1", LECTURE, genuine["lecture"]):
        collector.observe(kind, item)
    snapshot = collector.snapshot()
    assert not snapshot.reliable and snapshot.pages == frozenset()


# --- the Codex reader forwards only what the collector may use ---


def test_codex_reader_forwards_only_turn_starts_and_managed_tool_items(tmp_path, genuine):
    started, completed = _read("item_2", LECTURE, genuine["lecture"])
    answer = json.dumps({"answer_markdown": "see [x](los:abcdefabcdef:1)", "proposal": None})
    lines = [
        {"type": "thread.started", "thread_id": str(uuid4())},
        {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "w"}},
        {"type": "turn.started"},
        {"type": "item.started", "item": {"id": "item_1", "type": "command_execution",
                                          "command": "los material-span x"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
                                            "aggregated_output": genuine["lecture"]}},
        {"type": started[0], "item": started[1]},
        {"type": completed[0], "item": completed[1]},
        {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": answer}},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    ]
    data = "".join(json.dumps(line) + "\n" for line in lines).encode()

    def read() -> str:
        reader, writer = os.pipe()
        os.write(writer, data)
        os.close(writer)
        with os.fdopen(reader, "rb") as handle:
            return read_codex_events(handle, time.monotonic() + 30, lambda _thread: None)

    seen: list[tuple[str, object]] = []
    token = TURN_EVIDENCE.set(lambda kind, item: seen.append((kind, item.get("id"))))
    outcome = TURN_OUTCOME.set(None)
    try:
        text = read()
        assert TURN_OUTCOME.get() == TURN_COMPLETED
    finally:
        TURN_OUTCOME.reset(outcome)
        TURN_EVIDENCE.reset(token)
    assert text == answer
    assert seen == [("turn.started", None), ("item.started", "item_2"), ("item.completed", "item_2")]
    outcome = TURN_OUTCOME.set(None)
    try:
        assert read() == answer
    finally:
        TURN_OUTCOME.reset(outcome)


# --- activation, guidance and the single post-decode pass ---


def test_the_default_citation_sentence_is_unchanged():
    root = Path("/vault/LearningOS/repository")
    inputs = {"scope": "s", "web": "w", "preflight": "p"}
    brief = render_brief(root, inputs)
    assert "{cite}" not in brief
    assert ("gaps. Cite inspected excerpts as `[short title, p. N](open_url)` with the span's "
            "link; for a multi-page span, you may adjust `page=N` to the exact cited physical "
            "page inside `pages`. Quote briefly when wording matters.") in brief
    assert render_brief(root, inputs | {"cite": CITE_LINKS}) == brief
    assert CITE_ALIASES in render_brief(root, inputs | {"cite": CITE_ALIASES})


def test_alias_guidance_fits_or_falls_back_to_full_links():
    inputs = {"scope": "界" * 420, "web": "Web search is OFF.", "preflight": "long" * 60,
              "research": "1", "pdf": "Use only the learningos_research MCP tool `material_span`."}
    fits = dict(inputs)
    assert advertise_aliases(Path("/" + "d" * 203) / "LearningOS" / "repository", fits)
    assert fits["cite"] == CITE_ALIASES
    assert len(render_brief(Path("/" + "d" * 203) / "LearningOS" / "repository", fits).encode()) <= 4096
    depth = next(n for n in range(200, 4000, 8)
                 if not advertise_aliases(Path("/" + "d" * n) / "LearningOS" / "repository",
                                          dict(inputs)))
    root = Path("/" + "d" * depth) / "LearningOS" / "repository"
    fallback = dict(inputs)
    try:
        brief = render_brief(root, fallback)
    except obsidian_chat.ChatRefusal:
        pytest.skip("this path is too long for any brief")
    assert not advertise_aliases(root, fallback) and "cite" not in fallback
    assert CITE_LINKS in brief and len(brief.encode()) <= 4096


@pytest.mark.parametrize(("provider", "managed", "research", "version", "expected"), [
    ("codex", True, True, "0.179.0", True),
    ("codex", True, False, "0.179.0", False),
    ("codex", False, True, "0.179.0", False),
    ("codex", False, False, "0.179.0", False),
    ("codex", True, True, "0.177.4", False),
    ("claude", True, True, "0.179.0", False),
])
def test_checks_need_codex_both_flags_and_a_probed_binary(monkeypatch, provider, managed,
                                                          research, version, expected):
    monkeypatch.setattr(obsidian_chat, "codex_version", lambda binary, env: version)
    assert citation_checks(provider, managed, research, "/bin/codex", {}) is expected
    assert CODEX_EVIDENCE_VERSIONS == {"0.179.0"}


def test_an_unreadable_version_keeps_ordinary_links(monkeypatch):
    def refuse(binary, env):
        raise obsidian_chat.ProviderConfigError("no version")

    monkeypatch.setattr(obsidian_chat, "codex_version", refuse)
    assert citation_checks("codex", True, True, "/bin/codex", {}) is False


def test_verify_citations_resolves_once_or_keeps_the_answer(tmp_path, genuine):
    digest = genuine["digest"]
    alias = f"los:{digest[7:19]}:1"
    answer = (f"A [Lecture, p. 1]({alias}) and [Lecture, p. 2](los:{digest[7:19]}:2), "
              f"[old]({material_open_url(digest, 3)}) and `[code]({alias})`.")
    evidence = TurnEvidence(frozenset({(digest, 1)}))
    shown = verify_citations(tmp_path, "k", answer, evidence, allow_aliases=True)
    assert shown == resolve_citations(answer, {(digest, 1)}, frozenset(), True).rendered
    assert f"[Lecture, p. 1]({material_open_url(digest, 1)})" in shown
    assert shown.count("(page not verified)") == 2 and f"`[code]({alias})`" in shown
    assert verify_citations(tmp_path, "k", shown, evidence, allow_aliases=True) == shown
    unreliable = TurnEvidence(frozenset({(digest, 1)}), reliable=False)
    assert verify_citations(tmp_path, "k", answer, unreliable, allow_aliases=True) == answer
    huge = answer + " " * 300_000
    assert verify_citations(tmp_path, "k", huge, evidence, allow_aliases=True) == huge
    log = (tmp_path / "log.jsonl").read_text()
    assert "Managed research span evidence" not in log and "citations-unchecked" in log


# --- the controller end to end with a Codex stand-in ---


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    config = root / ".codex"
    config.mkdir(parents=True)
    (config / "config.toml").write_text('model = "fixture"\nmodel_reasoning_effort = "high"\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root.resolve()


@pytest.fixture
def standins(tmp_path: Path) -> tuple[dict[str, Path], Path, Path]:
    script = tmp_path / "script.json"
    log = tmp_path / "calls.jsonl"
    binaries = {}
    for version in ("0.179.0", "0.177.4"):
        binary = tmp_path / f"codex-{version}"
        binary.write_text(f"""#!{sys.executable}
import json, sys, uuid
argv = sys.argv[1:]
if argv == ["--version"]:
    print("codex-cli {version}")
    sys.exit(0)
prompt = sys.stdin.read()
spec = json.loads(open({str(script)!r}).read())
thread = argv[-2] if argv[1] == "resume" else str(uuid.uuid4())
thread = spec.get("thread") or thread
with open({str(log)!r}, "a") as out:
    out.write(json.dumps({{"argv": argv, "prompt": prompt}}) + "\\n")
def emit(event):
    print(json.dumps(event), flush=True)
emit({{"type": "thread.started", "thread_id": thread}})
emit({{"type": "turn.started"}})
for event in spec.get("events", []):
    emit(event)
text = json.dumps({{"answer_markdown": spec["answer"], "proposal": spec.get("proposal")}})
emit({{"type": "item.completed", "item": {{"id": "item_9", "type": "agent_message", "text": text}}}})
if spec.get("complete", True):
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 1}}}})
""")
        binary.chmod(0o700)
        binaries[version] = binary
    return binaries, script, log


def _turn(vault: Path, state: Path, binary: Path, script: Path, spec: dict[str, object], *,
          managed: bool, research: bool, monkeypatch, chat_id: str | None = None,
          resume: bool = False) -> int:
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2", "managed_pdf": managed, "codex_research": research,
    }))
    script.write_text(json.dumps(spec))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    request = ChatRequest(chat_id or str(uuid4()), resume, "n" * 43, "Explain this",
                          ChatContext(vault, None, None, None, None))
    return obsidian_chat.handle_chat(vault, request, lambda: str(binary))


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "chat-state"
    path.mkdir(mode=0o700)
    return path


def _spec(genuine, answer: str, **extra: object) -> dict[str, object]:
    started, completed = _read("item_2", LECTURE, genuine["lecture"])
    events = [{"type": kind, "item": item} for kind, item in (started, completed)]
    return {"events": events, "answer": answer} | extra


def _answer(genuine) -> str:
    digest = genuine["digest"]
    return (f"Indexes [Lecture, p. 1](los:{digest[7:19]}:1); "
            f"[Lecture, p. 2](los:{digest[7:19]}:2); [Old]({material_open_url(digest, 3)}).")


def test_a_checked_turn_links_delivered_pages_and_marks_the_rest(
        vault, state, standins, genuine, monkeypatch, capsys):
    binaries, script, log = standins
    answer = _answer(genuine)
    assert _turn(vault, state, binaries["0.179.0"], script, _spec(genuine, answer),
                 managed=True, research=True, monkeypatch=monkeypatch) == 0
    out = capsys.readouterr().out
    digest = genuine["digest"]
    expected = resolve_citations(answer, {(digest, 1)}, frozenset(), True).rendered
    assert expected in out and f"[Lecture, p. 1]({material_open_url(digest, 1)})" in out
    assert out.count("(page not verified)") == 2
    prompt = json.loads(log.read_text().splitlines()[-1])["prompt"]
    assert CITE_ALIASES in prompt and CITE_LINKS not in prompt
    events = [json.loads(line) for line in (state / "log.jsonl").read_text().splitlines()]
    names = {event["event"]: event["detail"] for event in events}
    assert names["citations"] == "resolved=1 unverified=2"
    assert "validated=1" in names["citation-evidence"]
    assert "Managed research span evidence" not in (state / "log.jsonl").read_text()


@pytest.mark.parametrize(("version", "managed", "research"), [
    ("0.179.0", False, False), ("0.179.0", True, False), ("0.179.0", False, True),
    ("0.177.4", True, True),
], ids=["no-flags", "pdf-only", "research-only", "unprobed-version"])
def test_unchecked_turns_print_the_decoded_answer_byte_for_byte(
        vault, state, standins, genuine, monkeypatch, capsys, version, managed, research):
    binaries, script, log = standins
    answer = _answer(genuine)
    assert _turn(vault, state, binaries[version], script, _spec(genuine, answer),
                 managed=managed, research=research, monkeypatch=monkeypatch) == 0
    out = capsys.readouterr().out
    assert answer + "\n" in out and "(page not verified)" not in out
    prompt = json.loads(log.read_text().splitlines()[-1])["prompt"]
    assert CITE_LINKS in prompt and CITE_ALIASES not in prompt
    assert "citation" not in (state / "log.jsonl").read_text()


def test_a_version_change_on_resume_replaces_the_citation_sentence(
        vault, state, standins, genuine, monkeypatch, capsys):
    binaries, script, log = standins
    chat_id = str(uuid4())
    spec = _spec(genuine, "Answer")
    for index, version in enumerate(("0.179.0", "0.177.4", "0.177.4", "0.179.0")):
        assert _turn(vault, state, binaries[version], script, spec, managed=True, research=True,
                     monkeypatch=monkeypatch, chat_id=chat_id, resume=index > 0) == 0
    capsys.readouterr()
    prompts = [json.loads(line)["prompt"] for line in log.read_text().splitlines()]
    assert CITE_ALIASES in prompts[0]
    assert CITE_LINKS in prompts[1] and CITE_ALIASES not in prompts[1]
    assert CITE_LINKS not in prompts[2] and CITE_ALIASES not in prompts[2]
    assert CITE_ALIASES in prompts[3]


def test_incomplete_and_mismatched_turns_drop_their_evidence(
        vault, state, standins, genuine, monkeypatch, capsys):
    binaries, script, log = standins
    answer = _answer(genuine)
    assert _turn(vault, state, binaries["0.179.0"], script, _spec(genuine, answer, complete=False),
                 managed=True, research=True, monkeypatch=monkeypatch) == 2
    out = capsys.readouterr().out
    assert "did not complete" in out and "Indexes" not in out

    def citation_events() -> list[str]:
        return [event["event"] for event in map(json.loads, (state / "log.jsonl").read_text()
                                                .splitlines()) if event["event"] == "citations"]

    assert citation_events() == []
    chat_id = str(uuid4())
    assert _turn(vault, state, binaries["0.179.0"], script, _spec(genuine, "first"),
                 managed=True, research=True, monkeypatch=monkeypatch, chat_id=chat_id) == 0
    assert citation_events() == ["citations"]
    other = _spec(genuine, answer, thread="44444444-4444-4444-8444-444444444444")
    _turn(vault, state, binaries["0.179.0"], script, other, managed=True, research=True,
          monkeypatch=monkeypatch, chat_id=chat_id, resume=True)
    out = capsys.readouterr().out
    assert "withheld" in out and "Indexes" not in out
    assert citation_events() == ["citations"]


def test_empty_and_proposal_answers_pass_through_unchanged(
        vault, state, standins, genuine, monkeypatch, capsys):
    binaries, script, _log = standins
    captured: list[tuple[str, object]] = []

    def record(root, state_dir, request, chat, scope, raw, *, provider, decoded):
        captured.append((raw, decoded))

    monkeypatch.setattr(obsidian_chat, "finish_answer", record)
    proposal = {"capability": "research.capture", "payload_json": "{\"x\": 1}"}
    for answer, proposed in (("", None), ("", proposal), (_answer(genuine), proposal)):
        spec = _spec(genuine, answer, proposal=proposed)
        assert _turn(vault, state, binaries["0.179.0"], script, spec, managed=True,
                     research=True, monkeypatch=monkeypatch) == 0
    capsys.readouterr()
    (raw0, decoded0), (raw1, decoded1), (raw2, decoded2) = captured
    assert decoded0 == ("", None) and decoded1 == ("", proposal)
    assert json.loads(raw2)["answer_markdown"] == _answer(genuine)
    assert decoded2[1] == proposal and decoded2[0] != _answer(genuine)


# --- runtime witness: installed Codex, confined launcher, loopback model ---


class _ModelStub(BaseHTTPRequestHandler):
    """Two scripted Responses turns: one code-mode call, then the final answer."""

    calls = 0
    code = ""
    answer = ""

    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        if self.headers.get("content-encoding") == "zstd":
            from compression import zstd  # type: ignore[import-not-found]
            body = zstd.decompress(body)
        del body
        type(self).calls += 1
        if type(self).calls == 1:
            item: dict[str, object] = {"type": "custom_tool_call", "call_id": "call-1",
                                       "name": "exec", "input": type(self).code}
        else:
            item = {"type": "message", "id": "msg-1", "role": "assistant",
                    "content": [{"type": "output_text", "text": type(self).answer}]}
        rid = f"resp_{type(self).calls}"
        events = [{"type": "response.created", "response": {"id": rid}},
                  {"type": "response.output_item.done", "item": item},
                  {"type": "response.completed", "response": {"id": rid, "usage": {
                      "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}]
        out = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def model_stub() -> Iterator[tuple[type[_ModelStub], int]]:
    handler = type("Stub", (_ModelStub,), {"calls": 0})
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield handler, server.server_port
        finally:
            server.shutdown()


def _files(root: Path) -> dict[str, str]:
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*"))
            if path.is_file() and ".git" not in path.relative_to(root).parts}


@pytest.mark.skipif(not DARWIN_SEATBELT, reason="macOS /usr/bin/sandbox-exec required")
def test_runtime_witness_real_codex_launcher_and_collector(tmp_path, model_stub, record_property):
    """Production argv, environment and reader; the Seatbelt launcher on an ordinary Git root.

    Only the model is a loopback stub, and HOME and CODEX_HOME are disposable. Every
    admitted build must complete the turn without claiming an unread page; a probed
    build (``CODEX_EVIDENCE_VERSIONS``) must also yield exactly the delivered page.
    """
    binary = codex_binary()
    if binary is None:
        pytest.skip("no Codex CLI on this machine")
    handler, port = model_stub
    data_root = _demo_root(tmp_path / "world")
    subprocess.run(["git", "init", "-q", str(data_root)], check=True)
    digest = _digest(data_root.parent / "materials/demo/lecture-01.pdf")
    handler.code = (
        "const a=await tools.mcp__learningos_research__material_span("
        + json.dumps(LECTURE) + ");"
        "const b=await tools.mcp__learningos_research__material_span("
        + json.dumps(OUTSIDE) + ");"
        "text(a.content[0].text); text(b.content[0].text);"
    )
    alias = f"los:{digest[7:19]}"
    handler.answer = json.dumps({"answer_markdown": f"[p1]({alias}:1) [p2]({alias}:2)",
                                 "proposal": None})
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    scratch = tmp_path / "mre-scratch"
    scratch.mkdir(mode=0o700)
    schema = tmp_path / "answer.schema.json"
    schema.write_bytes((REPO_ROOT / "tools/learning_os/adapters/obsidian_chat_answer.schema.json")
                       .read_bytes())
    argv = codex_argv(binary, data_root, None, schema, config=ProviderConfig("gpt-6.2-sol", "low"),
                      mre_scratch=scratch)
    python = REPO_ROOT / ".venv/bin/python"
    python = python if python.is_file() else Path(sys.executable)
    for index, value in enumerate(argv):
        if value.startswith("mcp_servers.learningos_research.args="):
            args = json.loads(value.partition("=")[2])
            args[2] = str(REPO_ROOT / "tools/research_confined_server.py")
            args[args.index("--core-root") + 1] = str(REPO_ROOT)
            args[args.index("--python") + 1] = str(python)
            assert args[args.index("--root") + 1] == str(data_root)
            argv[index] = "mcp_servers.learningos_research.args=" + json.dumps(args)
        elif value.startswith("mcp_servers.learningos_research.command="):
            argv[index] = "mcp_servers.learningos_research.command=" + json.dumps(str(python))
        elif value.startswith("mcp_servers.learningos_research.cwd="):
            argv[index] = "mcp_servers.learningos_research.cwd=" + json.dumps(str(REPO_ROOT))
    provider = {"model_provider": "fixture", "model_providers.fixture.name": "Local fixture",
                "model_providers.fixture.base_url": f"http://127.0.0.1:{port}/v1",
                "model_providers.fixture.wire_api": "responses",
                "model_providers.fixture.requires_openai_auth": False}
    for key, value in provider.items():
        argv[2:2] = ["-c", f"{key}={json.dumps(value)}"]
    env = codex_env(binary) | {"HOME": str(home), "CODEX_HOME": str(home / ".codex")}
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, env=env,
                             stdin=subprocess.DEVNULL, check=True).stdout.strip()
    probed = version.removeprefix("codex-cli ") in CODEX_EVIDENCE_VERSIONS
    before = _files(data_root)
    collector = ManagedReadCollector()
    stderr = (tmp_path / "codex.stderr").open("wb")
    process = subprocess.Popen(argv, cwd=data_root, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=stderr)
    evidence_token = TURN_EVIDENCE.set(collector.observe)
    outcome_token = TURN_OUTCOME.set(None)
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(b"Synthetic fixture. No user information.")
        process.stdin.close()
        answer = read_codex_events(process.stdout, time.monotonic() + 180, lambda _t: None,
                                   timeout=180)
        outcome = TURN_OUTCOME.get()
    finally:
        TURN_OUTCOME.reset(outcome_token)
        TURN_EVIDENCE.reset(evidence_token)
        if process.poll() is None:
            process.wait(timeout=60)
        stderr.close()
    tail = (tmp_path / "codex.stderr").read_text(errors="replace")[-2000:]
    snapshot = collector.snapshot()
    counts = dict(snapshot.counts)
    record_property("codex_version", version)
    record_property("turn_outcome", str(outcome))
    record_property("evidence_counts", json.dumps(counts, sort_keys=True))
    # Any build: the refused read and the unread page never become identities, and the
    # data root is untouched.
    assert snapshot.pages <= {(digest, 1)}, (version, counts)
    assert _files(data_root) == before
    assert not list(data_root.rglob("__pycache__"))
    # Code mode reached the managed tool natively on 0.177.4 too (MRE, 2026-12-16).
    assert process.returncode == 0 and outcome == TURN_COMPLETED, (version, tail)
    rendered = resolve_citations(json.loads(answer)["answer_markdown"], snapshot.pages,
                                 frozenset(), True)
    assert rendered.unverified >= 1, (version, counts)
    if probed:
        # A probed build must also prove the positive case end to end.
        assert snapshot.reliable and snapshot.pages == {(digest, 1)}, (version, counts)
        assert counts["started"] == 2 and counts["completed"] == 2 and counts["validated"] == 1
        assert (rendered.resolved, rendered.unverified) == (1, 1), version

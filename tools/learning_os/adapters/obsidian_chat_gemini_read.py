"""Read-only stdio MCP endpoint for the confined Gemini chat provider."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import IO

try:
    from learning_os.adapters.process_group import OutputLimitExceeded, communicate_bounded
    from learning_os.domain.material_inventory import manifest_handle_lookup
    from learning_os.store.materials.search_index import resolve_doc_prefix
    from learning_os.store.strict_json import loads_strict
except ModuleNotFoundError:
    # Under `python -B -I` without an editable install, resolve only this worker's own
    # trusted `tools/` ancestor — never ambient PYTHONPATH or the vault CLI argument.
    _TOOLS_DIR = str(Path(__file__).resolve().parents[2])
    if _TOOLS_DIR not in sys.path:
        sys.path.insert(0, _TOOLS_DIR)
    from learning_os.adapters.process_group import OutputLimitExceeded, communicate_bounded
    from learning_os.domain.material_inventory import manifest_handle_lookup
    from learning_os.store.materials.search_index import resolve_doc_prefix
    from learning_os.store.strict_json import loads_strict

TOOL_NAME = "los_read"
OPERATIONS = (
    "bootstrap",
    "claim-check",
    "dossier",
    "related",
    "inspect",
    "material-search",
    "material-span",
    "practice-context",
    "research-context",
    "research-inspect",
    "resume",
    "search",
    "note-read",
    "proposal-schema",
)


def _operation_description() -> str:
    from learning_os.adapters.cli_parser import operation_summary

    return "Read scoped LearningOS evidence. " + " ".join(
        f"{name} ({operation_summary(name) if name != 'proposal-schema' else 'read an allowed proposal schema'})."
        for name in OPERATIONS
    )


DESCRIPTION = _operation_description()
INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "operation": {"type": "string", "enum": list(OPERATIONS)},
        "argument": {"type": "string", "maxLength": 500},
        "also": {"type": "string", "maxLength": 500},
        "mode": {"type": "string", "enum": ["lexical", "hybrid"]},
        "pages": {"type": "string", "maxLength": 64},
        "layout": {"type": "boolean"},
        "picture": {"type": "boolean"},
        "include": {"type": "string", "maxLength": 64},
        "offset": {"type": "integer", "minimum": 0, "maximum": 500000},
        "expected_observations": {"type": "string", "maxLength": 64},
        "hypotheses": {"type": "array", "minItems": 1, "maxItems": 4,
                       "items": {"type": "string", "minLength": 1, "maxLength": 500},
                       "description": "material-search: extra questions without also or continuation."},
        "associate": {"type": "boolean", "description": "material-search: connected leads"},
        "alternatives": {"type": "boolean", "description": "material-search: complementary leads"},
        "budget_chars": {"type": "integer", "minimum": 1000, "maximum": 20000,
                         "description": "research-context UTF-8 bytes. Retry one category at 20000."},
        "pages_only": {"type": "boolean", "description": "Locate passages without searching knowledge or reading memory."},
        "toc": {"type": "boolean", "description": "note-read: heading table of contents with ranges and digests, no body prose."},
        "section": {"type": "string", "maxLength": 64, "description": "note-read: heading section index(es) or heading text."},
        "query": {"type": "string", "maxLength": 500, "description": "note-read: most query-relevant heading sections."},
        "context_sections": {"type": "integer", "minimum": 0, "maximum": 5, "description": "note-read: adjacent sections around a section or query match."},
        "omit_frontmatter": {"type": "boolean", "description": "note-read: omit raw YAML frontmatter from a full note read."},
        "expected_snapshot": {"type": "string", "maxLength": 128, "description": "note-read continuation token from the previous response."},
        "projection": {"type": "string", "enum": ["full", "agent"], "description": "note-read and search: agent projection adds term_hits and routing guidance."},
    },
    "required": ["operation"],
    "additionalProperties": False,
}
_ALLOWED_ARG_KEYS = frozenset({
    "operation", "argument", "also", "mode", "pages", "layout", "picture", "include", "offset",
    "expected_observations", "pages_only", "toc", "section", "query", "context_sections",
    "omit_frontmatter", "expected_snapshot", "projection", "associate", "alternatives", "budget_chars", "hypotheses",
})
_ALLOWED_INCLUDES = frozenset({"passages", "observations", "claims", "concepts"})
_MAX_MESSAGE = 16_384
_MAX_REPLY = 65_536
#: A page picture is 50 to 150 KB as a data URI.
_MAX_PICTURE = 512 * 1024
_PICTURE_PREFIX = "data:image/jpeg;base64,"
_MAX_STDERR = 65_536
_READ_TIMEOUT_S = 30.0
_TERMINATE_GRACE_S = 1.0
_KILL_WAIT_S = 2.0
_MAX_DRAIN_AFTER_KILL = 256 * 1024
UNCERTAIN_CLEANUP_MARKER = "uncertain-cleanup.flag"
_MAX_READS = 32
_NOTE_READ_LIMIT = 12_000
_RESEARCH_BUDGET_CHARS = 8_000
_ALLOWED_PROPOSALS = frozenset({
    "stage.progress.update",
    "learner.stage-result.append",
    "unit.note.append",
    "research.capture",
    "note.create",
    "module.attempt.record",
    "module.status.update",
    "module.sitting.update",
    "program.semester.update",
    "workspace.next-action.update",
    "study.save",
    "study.take-back",
    "unit.plan.revise",
})
_SPAN_HANDLE_RE = re.compile(r"^[0-9a-f]{12}:[1-9][0-9]*(?:-[1-9][0-9]*)?$")
_ROUTE_ID_RE = re.compile(r"^route-[a-z0-9][a-z0-9-]{0,120}$")
_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_OBS_ID_RE = re.compile(r"^obs-[a-f0-9]{24}$")
_PAGES_RE = re.compile(r"^pdf pp?\. \d+(?:-\d+)?(?:,\s*\d+(?:-\d+)?)*$")
_SHA256_RE = re.compile(r"^(?:sha256:)?[a-f0-9]{64}$")


class ReadRefusal(Exception):
    """A malformed, out-of-scope, or over-budget read request."""


class UncertainCleanupError(Exception):
    """An owned read child or pipe-retaining descendant could not be confirmed terminated."""


def _loads_strict_utf8(raw: bytes) -> object:
    """Decode strict UTF-8 JSON, rejecting duplicate keys and non-finite numbers."""
    return loads_strict(raw.decode("utf-8"))


def _pipe_at_eof(stream: IO[bytes] | None) -> bool:
    """Return True only when no process still holds ``stream``'s write end open."""
    if stream is None:
        return True
    try:
        fd = stream.fileno()
        os.set_blocking(fd, False)
        drained = 0
        while drained < _MAX_DRAIN_AFTER_KILL:
            chunk = os.read(fd, 65_536)
            if not chunk:
                return True
            drained += len(chunk)
    except (BlockingIOError, OSError, ValueError):
        return False
    return False


def _arm_cleanup_marker() -> None:
    """Create the uncertain-cleanup marker exclusively inside the configured TMPDIR."""
    temp_root = Path(tempfile.gettempdir())
    configured = os.environ.get("TMPDIR")
    if configured and temp_root.resolve() != Path(configured).resolve():
        raise OSError("configured TMPDIR is unavailable")
    marker = temp_root / UNCERTAIN_CLEANUP_MARKER
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, b"read-in-flight\n")
    finally:
        os.close(fd)


def _disarm_cleanup_marker() -> None:
    """Remove the armed marker only after child exit and pipe EOF are confirmed."""
    temp_root = Path(tempfile.gettempdir())
    configured = os.environ.get("TMPDIR")
    if configured and temp_root.resolve() != Path(configured).resolve():
        raise OSError("configured TMPDIR is unavailable")
    marker = temp_root / UNCERTAIN_CLEANUP_MARKER
    try:
        marker.unlink()
    except FileNotFoundError:
        with suppress(OSError):
            fd = os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, b"uncertain-cleanup\n")
            finally:
                os.close(fd)
        raise


def _validate_include(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > 64:
        raise ReadRefusal("include must be a comma-separated subset of passages,observations,claims,concepts.")
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(part not in _ALLOWED_INCLUDES for part in parts):
        raise ReadRefusal("include must name only passages, observations, claims, or concepts.")
    return ",".join(dict.fromkeys(parts))


class ReadEndpoint:
    """Invoke fixed Core read commands for one controller-verified turn scope."""

    def __init__(
        self,
        root: Path,
        module_id: str,
        unit_id: str,
        workspace_id: str,
        stage_id: str = "",
        has_research: bool | None = None,
        *,
        timeout_s: float = _READ_TIMEOUT_S,
        grace_s: float = _TERMINATE_GRACE_S,
        kill_wait_s: float = _KILL_WAIT_S,
    ) -> None:
        self.root = root
        self.module = module_id
        self.unit = unit_id
        self.workspace = workspace_id
        self.stage = stage_id
        self.has_research = bool(workspace_id) if has_research is None else has_research
        self.remaining = _MAX_READS
        self.lookups: dict[str, tuple[str, str]] = {}
        self.digests: dict[str, str] = {}
        self._timeout_s = timeout_s
        self._grace_s = grace_s
        self._kill_wait_s = kill_wait_s
        self._cleanup_uncertain = False

    def _record_material(self, material: object, digest: object, pages: object) -> None:
        if (
            isinstance(material, str)
            and material
            and "\0" not in material
            and isinstance(digest, str)
            and _SHA256_RE.fullmatch(digest) is not None
        ):
            if self.digests.get(material) != digest:
                self.lookups.pop(material, None)
            self.digests[material] = digest
            if isinstance(pages, str) and _PAGES_RE.fullmatch(pages.strip()):
                self.lookups[material] = (pages.strip(), digest)

    def _harvest_material_refs(self, payload: object) -> None:
        """Record verified material paths and digests returned by Core reads in this turn."""
        if not isinstance(payload, dict):
            return
        hits = payload.get("hits")
        if isinstance(hits, list):
            for hit in hits:
                ref = hit.get("material_reference") if isinstance(hit, dict) else None
                if isinstance(ref, dict):
                    self._record_material(ref.get("material"), ref.get("file_sha256"), ref.get("pages"))
        # Never grant a display path or a lead-only dictionary entry.
        sources = payload.get("sources")
        if (payload.get("contract") == "material-search-agent-v1"
                and isinstance(sources, dict) and isinstance(hits, list)):
            for hit in reversed(hits):
                if not isinstance(hit, dict) or not isinstance(hit.get("src"), str):
                    continue
                source = sources.get(hit["src"])
                if isinstance(source, dict) and type(hit.get("page")) is int:
                    pages = hit.get("span_pages", f"pdf p. {hit['page']}")
                    self._record_material(source.get("verified_material"), source.get("sha256"), pages)
        # research-context-v3 distinguishes display paths from verified PDF paths.
        primary = payload.get("primary_material_passages")
        items = primary.get("items") if isinstance(primary, dict) else None
        if payload.get("contract") == "research-context-v3" and isinstance(items, list):
            for row in items:
                if isinstance(row, dict) and row.get("navigation") == "verified-path":
                    self._record_material(row.get("verified_material"), row.get("sha256"), row.get("span_pages"))

    def _invoke(self, args: list[str], *, expect_json: bool = True) -> str:
        if self._cleanup_uncertain:
            raise UncertainCleanupError("Previous read cleanup could not be verified.")
        cmd = [sys.executable, "-B", str(self.root / "tools/los.py"), "--root", str(self.root), *args]
        try:
            _arm_cleanup_marker()
        except OSError as exc:
            self._cleanup_uncertain = True
            raise UncertainCleanupError("The scoped LearningOS read could not arm cleanup verification.") from exc
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=self.root,
                env=os.environ | {"LOS_PICTURE_FORMAT": "data-uri", "LOS_REPLY": "json" if expect_json else "text"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            try:
                _disarm_cleanup_marker()
            except OSError:
                self._cleanup_uncertain = True
                raise UncertainCleanupError("The scoped LearningOS read could not confirm child cleanup.") from exc
            raise ReadRefusal("The LearningOS read could not start.") from exc
        stdout_bytes = b""
        failure: ReadRefusal | None = None
        cleanup_uncertain = False
        try:
            try:
                stdout_bytes, _stderr_bytes = communicate_bounded(
                    proc,
                    None,
                    timeout_s=self._timeout_s,
                    max_stdout=_MAX_PICTURE if "--picture" in args else _MAX_REPLY,
                    max_stderr=_MAX_STDERR,
                )
            except OutputLimitExceeded as exc:
                if exc.stream == "stdout":
                    failure = ReadRefusal(
                        "The LearningOS read exceeded the bounded reply limit. Narrow the query or range."
                    )
                else:
                    failure = ReadRefusal("The scoped LearningOS read was refused.")
            except subprocess.TimeoutExpired:
                failure = ReadRefusal("The LearningOS read timed out.")
            except OSError:
                failure = ReadRefusal("The scoped LearningOS read was refused.")
        finally:
            if failure is not None or proc.poll() is None:
                if proc.poll() is None:
                    with suppress(OSError):
                        proc.terminate()
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=self._grace_s)
                if proc.poll() is None:
                    with suppress(OSError):
                        proc.kill()
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=self._kill_wait_s)
                if proc.poll() is None:
                    cleanup_uncertain = True
                elif not (_pipe_at_eof(proc.stdout) and _pipe_at_eof(proc.stderr)):
                    cleanup_uncertain = True
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()
        if not cleanup_uncertain:
            try:
                _disarm_cleanup_marker()
            except OSError:
                cleanup_uncertain = True
        if cleanup_uncertain:
            self._cleanup_uncertain = True
            raise UncertainCleanupError("The scoped LearningOS read could not confirm child cleanup.")
        if failure is not None:
            raise failure
        if proc.returncode != 0:
            raise ReadRefusal("The scoped LearningOS read was refused.")
        try:
            text = stdout_bytes.decode("utf-8")
            if expect_json:
                loads_strict(text)
        except (ValueError, RecursionError) as exc:
            raise ReadRefusal("The scoped LearningOS read returned invalid output.") from exc
        return text

    def read(self, arguments: object) -> str:
        if not isinstance(arguments, dict) or set(arguments) - _ALLOWED_ARG_KEYS:
            raise ReadRefusal("Expected operation with only declared optional parameters.")
        operation = arguments.get("operation")
        argument = arguments.get("argument", "")
        also = arguments.get("also")
        mode = arguments.get("mode", "lexical")
        pages = arguments.get("pages")
        layout = arguments.get("layout", False)
        picture = arguments.get("picture", False)
        include = arguments.get("include")
        offset = arguments.get("offset", 0)
        expected_observations = arguments.get("expected_observations")
        pages_only = arguments.get("pages_only", False)
        toc = arguments.get("toc", False)
        section = arguments.get("section")
        query = arguments.get("query")
        context_sections = arguments.get("context_sections")
        omit_frontmatter = arguments.get("omit_frontmatter", False)
        expected_snapshot = arguments.get("expected_snapshot")
        projection = arguments.get("projection")
        budget = arguments.get("budget_chars", _RESEARCH_BUDGET_CHARS)
        if type(budget) is not int or not 1000 <= budget <= 20000:
            raise ReadRefusal("budget_chars must be an integer between 1000 and 20000.")
        if "budget_chars" in arguments and operation != "research-context":
            raise ReadRefusal("Only research-context accepts budget_chars.")
        for flag in ("associate", "alternatives"):
            if flag in arguments and (operation != "material-search" or type(arguments[flag]) is not bool):
                raise ReadRefusal(f"{flag} must be a boolean for material-search.")
        if "projection" in arguments and operation not in ("search", "note-read", "material-search"):
            raise ReadRefusal(f"{operation} does not accept projection.")
        if "mode" in arguments and operation not in ("research-context", "material-search"):
            raise ReadRefusal(f"{operation} does not accept mode.")
        if any(value is None for value in arguments.values()):
            raise ReadRefusal("Optional arguments must be omitted rather than null.")
        if not isinstance(pages_only, bool):
            raise ReadRefusal("pages_only must be a boolean.")
        if pages_only and operation != "material-search":
            raise ReadRefusal(f"{operation} does not accept pages_only.")
        if type(toc) is not bool or type(omit_frontmatter) is not bool:
            raise ReadRefusal("toc and omit_frontmatter must be booleans.")
        if section is not None and (
            not isinstance(section, str) or not section.strip() or len(section) > 64 or "\0" in section
        ):
            raise ReadRefusal("section must name a heading index or heading text of at most 64 characters.")
        if query is not None and (
            not isinstance(query, str) or not query.strip() or len(query) > 500 or "\0" in query
        ):
            raise ReadRefusal("query must be a non-empty heading query of at most 500 characters.")
        if context_sections is not None and (
            type(context_sections) is not int or context_sections < 0 or context_sections > 5
        ):
            raise ReadRefusal("context_sections must be an integer between 0 and 5.")
        if expected_snapshot is not None and (
            not isinstance(expected_snapshot, str) or not expected_snapshot
            or len(expected_snapshot) > 128 or "\0" in expected_snapshot
        ):
            raise ReadRefusal("expected_snapshot must be the snapshot token from the previous response.")
        if projection is not None and projection not in ("full", "agent"):
            raise ReadRefusal("projection must be full or agent.")
        uses_note_options = (
            toc or section is not None or query is not None or context_sections is not None
            or omit_frontmatter or (expected_snapshot is not None and operation not in ("related", "research-context"))
        )
        if operation not in ("note-read", "search") and uses_note_options:
            raise ReadRefusal(f"{operation} does not accept note-read options.")
        if operation != "note-read" and (toc or omit_frontmatter or section is not None
                                         or query is not None or context_sections is not None):
            raise ReadRefusal(f"{operation} does not accept note-read selectors.")
        if operation == "search" and expected_snapshot is not None:
            raise ReadRefusal("search does not accept expected_snapshot.")

        if operation not in OPERATIONS or mode not in ("lexical", "hybrid"):
            raise ReadRefusal("Unknown read operation or retrieval mode.")
        if expected_observations is not None and (
            not isinstance(expected_observations, str)
            or not expected_observations
            or expected_observations.startswith("-") or len(expected_observations) > 64
            or "\0" in expected_observations
        ):
            raise ReadRefusal(
                "expected_observations must be the observations_sha256 value from the previous response."
            )
        if operation != "material-search" and expected_observations is not None:
            raise ReadRefusal(f"{operation} does not accept expected_observations.")
        if not isinstance(argument, str) or len(argument) > 500 or "\0" in argument:
            raise ReadRefusal("Expected a text argument of at most 500 characters.")
        if also is not None and (not isinstance(also, str) or len(also) > 500 or "\0" in also):
            raise ReadRefusal("Expected an also query of at most 500 characters.")
        if operation != "material-search" and also is not None:
            raise ReadRefusal(f"{operation} does not accept also.")
        if type(layout) is not bool:
            raise ReadRefusal("layout must be a boolean.")
        if type(picture) is not bool:
            raise ReadRefusal("picture must be a boolean.")
        if picture and (operation != "material-span" or layout or not _SPAN_HANDLE_RE.fullmatch(argument)):
            raise ReadRefusal("picture shows one page: material-span with FILE:PAGE.")
        if type(offset) is not int or offset < 0 or offset > 500_000:
            raise ReadRefusal("offset must be an integer between 0 and 500000.")
        if pages is not None and (not isinstance(pages, str) or len(pages) > 64 or not _PAGES_RE.fullmatch(pages.strip())):
            raise ReadRefusal('pages must match "pdf p. N" or "pdf pp. A-B".')
        fields = {
            "note-read": {"toc", "section", "query", "context_sections", "omit_frontmatter", "projection", "offset", "expected_snapshot"},
            "search": {"projection"},
            "related": {"offset", "expected_snapshot"},
            "material-search": {"also", "mode", "pages_only", "offset", "expected_observations", "projection", "associate", "alternatives", "hypotheses"},
            "research-context": {"include", "mode", "budget_chars", "expected_snapshot"},
            "material-span": {"pages", "layout", "picture"},
        }
        extras = set(arguments) - {"operation", "argument"} - fields.get(operation, set())
        if extras:
            raise ReadRefusal(f"{operation} does not accept {sorted(extras)[0]}.")
        if self.remaining <= 0:
            raise ReadRefusal("Read limit reached for this turn.")
        self.remaining -= 1

        if operation == "bootstrap":
            if argument or pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("bootstrap takes no arguments.")
            return self._invoke(["bootstrap", "--brief", "--json"])

        if operation == "resume":
            if argument or pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("resume takes no arguments.")
            return self._invoke(["resume", "--text"], expect_json=False)

        if operation == "inspect":
            if pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("inspect accepts only an optional record id or topic/lecture name.")
            if argument:
                clean = argument.strip()
                if not clean or clean.startswith("-"):
                    raise ReadRefusal("Expected a valid LearningOS record id or name for inspect.")
                target = clean
            else:
                target = self.stage or self.unit or self.workspace or self.module
                if not target:
                    raise ReadRefusal("No curriculum or workspace scope is active; use bootstrap or pass a record id.")
            cmd = ["inspect", "--text"]
            if self.unit:
                cmd.extend(("--lecture", self.unit))
            cmd.extend(("--", target))
            return self._invoke(cmd, expect_json=False)

        if operation == "practice-context":
            if pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("practice-context accepts only a topic, lecture, or exercise note id.")
            clean = argument.strip()
            if clean:
                if clean.startswith("-"):
                    raise ReadRefusal("Expected a valid topic or record id for practice-context.")
                target = clean
            elif self.unit:
                target = self.unit
            else:
                raise ReadRefusal("Specify a topic or open a lecture for practice-context.")
            cmd = ["practice-context", "--text"]
            if self.unit:
                cmd.extend(("--lecture", self.unit))
            cmd.extend(("--", target))
            return self._invoke(cmd, expect_json=False)

        if operation == "search":
            if pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("search accepts only a query argument.")
            cmd = ["search", "--json", "--type", "note", "--content", "--limit", "10"]
            if projection is not None:
                cmd.extend(["--projection", projection])
            cmd.extend(["--", argument.strip()])
            return self._invoke(cmd)

        if operation == "proposal-schema":
            if argument not in _ALLOWED_PROPOSALS or pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("Unknown chat proposal capability.")
            return (
                self.root / "tools/learning_os/adapters/obsidian_chat_proposals" / f"{argument}.schema.json"
            ).read_text(encoding="utf-8")

        if operation == "dossier":
            if not self.unit or (argument and argument != self.unit):
                raise ReadRefusal("Dossier requires the open unit.")
            return self._invoke(["dossier", "--projection", "agent", "--json", "--", self.unit])

        if operation == "related":
            if not _NOTE_ID_RE.fullmatch(argument) or (offset and not expected_snapshot):
                raise ReadRefusal("Related requires a record id and a pinned continuation.")
            cmd = ["related", "--json", "--limit", "10", "--offset", str(offset)]
            if expected_snapshot:
                cmd.append(f"--expected-snapshot={expected_snapshot}")
            return self._invoke([*cmd, "--", argument])

        if operation == "claim-check":
            if (not re.fullmatch(r"note-[a-z0-9]+(?:-[a-z0-9]+)*", argument) or pages is not None or layout or include is not None
                    or offset != 0 or projection is not None):
                raise ReadRefusal("Expected a valid canonical note id for claim-check.")
            return self._invoke(["claim-check", "--note", argument, "--json"])

        if operation == "note-read":
            if not _NOTE_ID_RE.fullmatch(argument) or pages is not None or layout or include is not None:
                raise ReadRefusal("Expected a valid note or Garden seed id for note-read.")
            if offset and (not expected_snapshot or toc or section is not None or query is not None):
                raise ReadRefusal("Offset requires expected_snapshot on a windowed note-read.")
            if toc and (section is not None or query is not None):
                raise ReadRefusal("note-read accepts only one of toc, section or query.")
            if section is not None and query is not None:
                raise ReadRefusal("note-read accepts only one of toc, section or query.")
            if context_sections and section is None and query is None:
                raise ReadRefusal("context_sections requires section or query.")
            cmd = ["note-read", "--json", "--limit", str(_NOTE_READ_LIMIT)]
            if offset:
                cmd.extend(["--offset", str(offset)])
            if expected_snapshot is not None:
                cmd.append(f"--expected-snapshot={expected_snapshot}")
            if toc:
                cmd.append("--toc")
            if section is not None:
                cmd.append(f"--section={section.strip()}")
            if query is not None:
                cmd.append(f"--query={query.strip()}")
            if context_sections:
                cmd.extend(["--context-sections", str(context_sections)])
            if omit_frontmatter:
                cmd.append("--omit-frontmatter")
            if projection is not None:
                cmd.extend(["--projection", projection])
            cmd.extend(["--", argument])
            return self._invoke(cmd)

        if operation == "research-inspect":
            if not self.has_research or not _OBS_ID_RE.fullmatch(argument) or pages is not None or layout or include is not None or offset != 0:
                raise ReadRefusal("Expected an observation id within the current research workspace.")
            return self._invoke(["research-inspect", "--compact", "--json", "--", argument])

        if operation == "material-span":
            if include is not None or offset != 0:
                raise ReadRefusal("material-span does not accept include or offset.")
            if _SPAN_HANDLE_RE.fullmatch(argument):
                if pages is not None:
                    raise ReadRefusal("Specify pages only with a verified material path or route id.")
                prefix = argument.split(":", 1)[0]
                found = resolve_doc_prefix(self.root, prefix)
                if found is None:
                    manifest_info = manifest_handle_lookup(self.root, prefix)
                    if manifest_info is None:
                        raise ReadRefusal(
                            "The page handle could not be verified against the current search index."
                        )
                    digest = f"sha256:{manifest_info['current_sha256']}"
                else:
                    digest = found[0] if found[0].startswith("sha256:") else f"sha256:{found[0]}"
                cmd = ["material-span", "--text", argument, "--file-sha256", digest]
                if layout:
                    cmd.append("--layout")
                if picture:
                    cmd.append("--picture")
                return self._invoke(cmd, expect_json=False)
            if _ROUTE_ID_RE.fullmatch(argument):
                cmd = ["material-span", "--text", argument]
                if pages is not None:
                    cmd.extend(("--pages", pages.strip()))
                if layout:
                    cmd.append("--layout")
                return self._invoke(cmd, expect_json=False)
            material_digest = self.digests.get(argument)
            if material_digest is None:
                raise ReadRefusal(
                    "Use a FILE:PAGE handle, a route id, or a verified material path returned this turn."
                )
            if pages is not None:
                selected_pages = pages.strip()
            else:
                locator = self.lookups.get(argument)
                if locator is None:
                    raise ReadRefusal('Specify pages (for example "pdf p. 1") for this material.')
                selected_pages = locator[0]
            cmd = [
                "material-span",
                "--compact",
                "--extract",
                f"--material={argument}",
                f"--pages={selected_pages}",
                f"--file-sha256={material_digest}",
            ]
            if layout:
                cmd.append("--layout")
            return self._invoke(cmd)

        if not argument.strip():
            raise ReadRefusal("A search query is required.")
        if pages is not None or layout:
            raise ReadRefusal(f"{operation} does not accept pages or layout.")
        if operation != "material-search" and offset != 0:
            raise ReadRefusal(f"{operation} does not accept offset.")

        query_args = ["--mode", str(mode)]
        if operation == "research-context" and self.unit:
            query_args.extend(("--unit", self.unit))

        if operation == "research-context":
            if self.module and not self.unit and not self.workspace:
                raise ReadRefusal("Research context cannot narrow primary passages to a module. Use material-search.")
            if self.workspace:
                query_args.extend(("--workspace", self.workspace))
            validated_include = _validate_include(include)
            if not self.has_research:
                if validated_include is None:
                    validated_include = "passages,claims,concepts"
                elif "observations" in validated_include.split(","):
                    raise ReadRefusal("Private observations require an authorized research view.")
            if validated_include is not None:
                query_args.extend(("--include", validated_include))
            response = self._invoke([
                "research-context",
                "--qualified",
                "--page-guide",
                "--budget-chars",
                str(budget),
                *query_args,
                "--",
                argument,
            ])
            try:
                payload = _loads_strict_utf8(response.encode("utf-8"))
            except (ValueError, RecursionError) as exc:
                raise ReadRefusal("The scoped LearningOS read returned invalid output.") from exc
            if expected_snapshot and (not isinstance(payload, dict) or payload.get("snapshot_id") != expected_snapshot):
                raise ReadRefusal("Research snapshot changed. Restart discovery.")
            self._harvest_material_refs(payload)
            return response

        if include is not None:
            raise ReadRefusal("material-search does not accept include.")
        if self.module and not self.unit:
            query_args.extend(("--module", self.module))
        also_clean = also.strip() if isinstance(also, str) and also.strip() else None
        if offset and expected_observations is None:
            raise ReadRefusal(
                "continuation requires expected_observations from the previous response."
            )
        hypotheses = arguments.get("hypotheses")
        if hypotheses is not None:
            if (not isinstance(hypotheses, list) or not 1 <= len(hypotheses) <= 4
                    or any(not isinstance(q, str) or not q.strip() or len(q) > 500 or "\0" in q for q in hypotheses)
                    or also is not None or offset or expected_observations or projection is not None):
                raise ReadRefusal("Use 1-4 hypotheses without also, projection or continuation.")
            fmt = ["--json", "--hypotheses", json.dumps(hypotheses, ensure_ascii=False)]
        else:
            fmt = ["--json", "--projection", projection] if projection else ["--text", "--compact"]
        cmd = ["material-search", *fmt, "--limit", "5", *query_args]
        for flag in ("associate", "alternatives"):
            if arguments.get(flag):
                if pages_only:
                    raise ReadRefusal("pages_only excludes associative and complementary leads.")
                cmd.append("--" + flag)
        if pages_only:
            cmd.append("--pages-only")
        if offset:
            cmd.extend(("--offset", str(offset)))
        if expected_observations is not None:
            cmd.extend(("--expected-observations", expected_observations))
        if self.unit:
            cmd.extend(("--lecture", self.unit))
        if also_clean is not None:
            cmd.extend([f"--also={also_clean}"] if also_clean.startswith("-") else ["--also", also_clean])
        cmd.extend(("--", argument))
        if hypotheses:
            response = self._invoke(cmd)
            batch = _loads_strict_utf8(response.encode("utf-8"))
            if isinstance(batch, dict) and isinstance(batch.get("items"), list):
                for answer in batch["items"]:
                    if isinstance(answer, dict):
                        self._harvest_material_refs(answer.get("result"))
            return response
        if projection:
            response = self._invoke(cmd)
            self._harvest_material_refs(_loads_strict_utf8(response.encode("utf-8")))
            return response
        return self._invoke(cmd, expect_json=False)

    def dispatch(self, method: object, params: object) -> dict[str, object]:
        if method == "initialize":
            protocol = "2024-11-05"
            if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str):
                protocol = params["protocolVersion"]
            return {
                "protocolVersion": protocol,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "learningos", "version": "1"},
            }
        if method == "ping":
            return {}
        from learning_os.adapters.research_tool_server import PAGE_CARD_TOOL, page_card_reply

        if method == "tools/list":
            return {"tools": [{"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA},
                              PAGE_CARD_TOOL]}
        if method == "tools/call" and isinstance(params, dict) and params.get("name") == "page_card":
            if self._cleanup_uncertain:
                raise UncertainCleanupError("Previous read cleanup could not be verified.")
            return page_card_reply(self.root, params.get("arguments"))
        if method != "tools/call" or not isinstance(params, dict) or params.get("name") != TOOL_NAME:
            raise ReadRefusal("Unknown endpoint method or tool.")
        try:
            text = self.read(params.get("arguments"))
            is_error = False
        except ReadRefusal as exc:
            text, is_error = str(exc), True
        except (OSError, ValueError):
            text, is_error = "The trusted read could not be completed.", True
        content: dict[str, object] = {"type": "text", "text": text}
        if not is_error and text.startswith(_PICTURE_PREFIX):
            content = {"type": "image", "mimeType": "image/jpeg",
                       "data": text.removeprefix(_PICTURE_PREFIX).strip()}
        return {"content": [content], "isError": is_error}


def serve(endpoint: ReadEndpoint, stdin: IO[bytes], stdout: IO[str]) -> None:
    while line := stdin.readline(_MAX_MESSAGE + 1):
        if len(line) > _MAX_MESSAGE or not line.endswith(b"\n"):
            return
        try:
            request = _loads_strict_utf8(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return
        if "id" not in request:
            continue
        reply: dict[str, object] = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            reply["result"] = endpoint.dispatch(request.get("method"), request.get("params"))
        except ReadRefusal:
            reply["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(reply, ensure_ascii=False, allow_nan=False), file=stdout, flush=True)


if __name__ == "__main__":
    if len(sys.argv) not in (5, 6, 7):
        raise SystemExit(2)
    core_root = Path(sys.argv[1])
    module_id, unit_id, workspace_id = sys.argv[2], sys.argv[3], sys.argv[4]
    stage_id = sys.argv[5] if len(sys.argv) >= 6 else ""
    has_research_arg: bool | None = None
    if len(sys.argv) == 7:
        has_research_arg = sys.argv[6] == "1"
    try:
        serve(
            ReadEndpoint(core_root, module_id, unit_id, workspace_id, stage_id, has_research=has_research_arg),
            sys.stdin.buffer,
            sys.stdout,
        )
    except UncertainCleanupError:
        raise SystemExit(70) from None

"""Deterministic practice-item extraction (P6 step 33).

Lives in the domain layer so the store (sidecar eligibility) and the
derive projection can both parse without a layer violation.

Only `exercise-bank` and `mock-exam` notes yield items, and only in the four
dialects the saved X3 parser exercised (`parse_practice.py`): labeled details
with a Solution header, labeled details with an answer header, a mock-exam
question section with a separately keyed answer section, and timed/optional
exam keys. Item IDs are `<note-id>#<label>`; duplicate labels, ambiguous
pairings, orphan answers and unsupported markup produce deterministic
diagnostics and stay ineligible. There is no ordinal fallback and no
wholesale note conversion.

In the details dialects a question starts only at a bold label outside every
`<details>` block: answer text such as a line-leading `**L1 (Lasso)**` is part
of its answer, never another question. A mock exam may head its key
`# Solutions` instead of `# ANSWER KEY`; the heading names the same keyed
dialect and is recognised only in `mock-exam` notes.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field

PRACTICE_ROLES = ("exercise-bank", "mock-exam")
LABEL = r"[A-Z]+[1-9][0-9]*"
_KEY_DIALECTS = {
    "# ANSWER KEY": "mock-keyed",
    "## Solutions and marking guide": "timed-exam",
}
#: Key headings a `mock-exam` note may use in place of `# ANSWER KEY`.
_MOCK_KEY_ALIASES = {"# Solutions": "mock-keyed"}

_BOLD = re.compile(rf"^\*\*({LABEL})(?=[.)\s])", re.MULTILINE)
_AML_KEY = re.compile(rf"^(?:#{{2,4}}\s+|\*\*)({LABEL})(?=[.)\s])", re.MULTILINE)
_TIMED = re.compile(r"^### (Q[1-5])(?:\.| solution)", re.MULTILINE)
_FOLLOWUP_Q = re.compile(r"^([1-7])\. \*\*", re.MULTILINE)
_FOLLOWUP_A = re.compile(r"^([1-7])\. ", re.MULTILINE)
_DETAILS_OPEN = re.compile(r"<details(?:\s[^>]*)?>", re.IGNORECASE)
_DETAILS_CLOSE = re.compile(r"</details\s*>", re.IGNORECASE)
_DETAILS_SUMMARY = re.compile(
    r"^\s*<summary>\s*(solution|answer)\s*</summary>\s*",
    re.IGNORECASE | re.DOTALL,
)
_DETAILS_ANY_TAG = re.compile(r"<details(?:\s[^>]*)?>|</details\s*>", re.IGNORECASE)
_CALLOUT_HEADER = re.compile(
    r"^>[ \t]*\[!success\]-[ \t]*(solution|answer)[ \t]*$",
    re.IGNORECASE,
)
_FENCE_OPEN = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class _DetailsSpan:
    outer_start: int
    outer_end: int
    inner_start: int
    inner_end: int


@dataclass(frozen=True)
class _CalloutSpan:
    outer_start: int
    outer_end: int
    kind_header: str
    solution: str


@dataclass(frozen=True)
class PracticeItem:
    item_id: str
    note_id: str
    label: str
    prompt: str
    solution: str
    kind: str  # 'flashcard' | 'worked'
    dialect: str
    offset: int | None = None


@dataclass(frozen=True)
class PracticeDiagnostic:
    note_id: str
    label: str | None
    reason: str
    offset: int | None = None


@dataclass
class Extraction:
    items: list[PracticeItem] = field(default_factory=list)
    diagnostics: list[PracticeDiagnostic] = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return not self.diagnostics


def normalize_field(text: str) -> str:
    """NFC, LF endings, outer whitespace trimmed; interior preserved."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


def content_sha256(item_id: str, prompt: str, solution: str) -> str:
    """The sidecar hash recipe (step 34): canonical JSON array, no spaces."""
    payload = json.dumps(
        [item_id, normalize_field(prompt), normalize_field(solution)],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _kind(prompt: str, solution: str) -> str:
    collapsed_prompt = " ".join(normalize_field(prompt).split())
    collapsed_solution = " ".join(normalize_field(solution).split())
    return "flashcard" if "\n" not in normalize_field(prompt) \
        and "\n" not in normalize_field(solution) \
        and collapsed_prompt and collapsed_solution else "worked"


def exercise_label(number: object) -> str:
    """The label one exercise task shows: A1 when no usable number was given."""
    if number is None:
        return "A1"
    value = str(number).strip()
    if re.fullmatch(r"[A-Z]+[1-9][0-9]*", value):
        return value
    if re.fullmatch(r"[1-9][0-9]*", value):
        return f"A{value}"
    if re.fullmatch(r"[a-z]+[1-9][0-9]*", value):
        return value.upper()
    return "A1"


def exercise_title(number: object, task: str) -> str:
    """Short display name for a private exercise: label and the task words."""
    label = exercise_label(number)
    words = " ".join(normalize_field(task).split()).rstrip(".")
    if not words:
        return label
    title = f"{label}: {words}"
    return title if len(title) <= 80 else title[:79].rstrip() + "…"


def private_practice_item(record: dict[str, object]) -> PracticeItem:
    """Read one private study exercise with the same item shape as a note task."""
    task = str(record.get("task") or "")
    solution = str(record.get("solution") or "")
    return PracticeItem(
        item_id=str(record.get("id") or ""),
        note_id=str(record.get("id") or ""),
        label=exercise_label(record.get("number")),
        prompt=task,
        solution=solution,
        kind=_kind(task, solution),
        dialect="private",
    )


def _fenced_code_spans(text: str) -> list[tuple[int, int]]:
    """Character ranges covered by fenced code blocks in ``text``."""
    spans: list[tuple[int, int]] = []
    pos = 0
    fence_char: str | None = None
    fence_len = 0
    fence_start = 0
    for line in text.splitlines(keepends=True):
        line_end = pos + len(line)
        stripped_eol = line.rstrip("\r\n")
        if fence_char is None:
            m = _FENCE_OPEN.match(stripped_eol)
            if m and not (m.group(1).startswith("`") and "`" in m.group(2)):
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                fence_start = pos
        else:
            close_m = re.match(
                rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$",
                stripped_eol,
            )
            if close_m:
                spans.append((fence_start, line_end))
                fence_char = None
                fence_len = 0
        pos = line_end
    if fence_char is not None:
        spans.append((fence_start, len(text)))
    return spans


def _slice_spans(
    spans: list[tuple[int, int]],
    start: int,
    length: int,
) -> list[tuple[int, int]]:
    end = start + length
    return [
        (max(0, s - start), min(length, e - start))
        for s, e in spans
        if e > start and s < end
    ]


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _scan_details(
    text: str,
    code_spans: list[tuple[int, int]],
) -> tuple[list[_DetailsSpan], list[int]]:
    """Return balanced top-level `<details>` spans and unclosed opener offsets.

    Uses a balanced stack outside fenced code blocks so nested `<details>`
    blocks keep their full outer span for both label exclusion and solution
    extraction, while an unclosed opener in an earlier block stays isolated
    and never steals a valid `<details>` block later in the note.
    """
    stack: list[tuple[int, int]] = []
    closed_pairs: list[_DetailsSpan] = []
    for match in _DETAILS_ANY_TAG.finditer(text):
        if _in_spans(match.start(), code_spans):
            continue
        if _DETAILS_OPEN.fullmatch(match.group(0)):
            stack.append((match.start(), match.end()))
        elif stack:
            outer_start, inner_start = stack.pop()
            closed_pairs.append(
                _DetailsSpan(
                    outer_start=outer_start,
                    outer_end=match.end(),
                    inner_start=inner_start,
                    inner_end=match.start(),
                )
            )
    unclosed_starts = [start for start, _end in stack]
    closed_pairs.sort(key=lambda span: span.outer_start)
    top_level: list[_DetailsSpan] = []
    covered_end = -1
    for span in closed_pairs:
        if span.outer_start < covered_end:
            continue
        top_level.append(span)
        covered_end = span.outer_end
    return top_level, unclosed_starts


def _scan_callouts(
    text: str,
    code_spans: list[tuple[int, int]],
    details_spans: list[_DetailsSpan],
) -> list[_CalloutSpan]:
    """Scan top-level foldable Obsidian callouts (`> [!success]- Solution|Answer`)."""
    details_ranges = [(span.outer_start, span.outer_end) for span in details_spans]
    lines = text.splitlines(keepends=True)
    callouts: list[_CalloutSpan] = []
    pos = 0
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        stripped_eol = raw_line.rstrip("\r\n")
        if not _in_spans(pos, code_spans) and not _in_spans(pos, details_ranges):
            header_m = _CALLOUT_HEADER.match(stripped_eol)
            if header_m:
                outer_start = pos
                kind_header = header_m.group(1).lower()
                end_pos = pos + len(stripped_eol)
                scan_pos = pos + len(raw_line)
                body_lines: list[str] = []
                j = idx + 1
                while j < len(lines):
                    nxt = lines[j]
                    nxt_no_eol = nxt.rstrip("\r\n")
                    if not nxt_no_eol.startswith(">"):
                        break
                    if nxt_no_eol.startswith("> "):
                        body_lines.append(nxt_no_eol[2:])
                    elif nxt_no_eol == ">":
                        body_lines.append("")
                    else:
                        body_lines.append(nxt_no_eol[1:])
                    end_pos = scan_pos + len(nxt_no_eol)
                    scan_pos += len(nxt)
                    j += 1
                callouts.append(
                    _CalloutSpan(
                        outer_start=outer_start,
                        outer_end=end_pos,
                        kind_header=kind_header,
                        solution="\n".join(body_lines).strip(),
                    )
                )
                pos = scan_pos
                idx = j
                continue
        pos += len(raw_line)
        idx += 1
    return callouts


def _label_matches(
    text: str,
    pattern: re.Pattern[str],
    outside_details: bool = False,
    *,
    code_spans: list[tuple[int, int]] | None = None,
    details_spans: list[_DetailsSpan] | None = None,
    callout_spans: list[_CalloutSpan] | None = None,
) -> list[re.Match[str]]:
    """Label matches, skipping fenced code and optionally fold spans."""
    fences = _fenced_code_spans(text) if code_spans is None else code_spans
    matches = [m for m in pattern.finditer(text) if not _in_spans(m.start(), fences)]
    if not outside_details:
        return matches
    if details_spans is None:
        details_spans, _ = _scan_details(text, fences)
    if callout_spans is None:
        callout_spans = _scan_callouts(text, fences, details_spans)
    ranges = [(span.outer_start, span.outer_end) for span in details_spans] + [
        (span.outer_start, span.outer_end) for span in callout_spans
    ]
    return [m for m in matches if not any(start <= m.start() < end for start, end in ranges)]


def _split_blocks(
    text: str,
    pattern: re.Pattern[str],
    prefix: str = "",
    outside_details: bool = False,
    base_offset: int = 0,
    *,
    code_spans: list[tuple[int, int]] | None = None,
    details_spans: list[_DetailsSpan] | None = None,
    callout_spans: list[_CalloutSpan] | None = None,
) -> dict[str, tuple[str, int, int]]:
    matches = _label_matches(
        text,
        pattern,
        outside_details,
        code_spans=code_spans,
        details_spans=details_spans,
        callout_spans=callout_spans,
    )
    result: dict[str, tuple[str, int, int]] = {}
    for i, match in enumerate(matches):
        label = prefix + match.group(1)
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        raw_block = re.split(
            r"^#{1,2} |^---\s*$", text[match.start():end], maxsplit=1, flags=re.MULTILINE,
        )[0]
        block = raw_block.strip()
        block_end = match.start() + len(raw_block)
        result[label] = (block, base_offset + match.start(), block_end)
    return result


def _label_counts(
    text: str,
    pattern: re.Pattern[str],
    outside_details: bool = False,
    base_offset: int = 0,
    *,
    code_spans: list[tuple[int, int]] | None = None,
    details_spans: list[_DetailsSpan] | None = None,
    callout_spans: list[_CalloutSpan] | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    counts: dict[str, int] = {}
    first_offsets: dict[str, int] = {}
    for match in _label_matches(
        text,
        pattern,
        outside_details,
        code_spans=code_spans,
        details_spans=details_spans,
        callout_spans=callout_spans,
    ):
        label = match.group(1)
        counts[label] = counts.get(label, 0) + 1
        first_offsets.setdefault(label, base_offset + match.start())
    return counts, first_offsets


def _join_pairs(
    note_id: str,
    dialect: str,
    questions: dict[str, tuple[str, int]],
    solutions: dict[str, tuple[str, int]],
    out: Extraction,
) -> None:
    for label in sorted(set(questions) | set(solutions)):
        if label not in questions:
            _sol_text, sol_off = solutions[label]
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "orphan answer with no question", offset=sol_off))
            continue
        prompt, q_off = questions[label]
        if label not in solutions:
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "question with no keyed answer", offset=q_off))
            continue
        solution, _sol_off = solutions[label]
        if not prompt.strip() or not solution.strip():
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "empty prompt or solution", offset=q_off))
            continue
        out.items.append(PracticeItem(
            item_id=f"{note_id}#{label}", note_id=note_id, label=label,
            prompt=prompt.strip(), solution=solution.strip(),
            kind=_kind(prompt, solution), dialect=dialect, offset=q_off))


def _details(
    note_id: str,
    text: str,
    out: Extraction,
    *,
    code_spans: list[tuple[int, int]],
    details_spans: list[_DetailsSpan],
    callout_spans: list[_CalloutSpan],
    unclosed_starts: list[int],
) -> None:
    counts, first_offsets = _label_counts(
        text,
        _BOLD,
        outside_details=True,
        code_spans=code_spans,
        details_spans=details_spans,
        callout_spans=callout_spans,
    )
    blocks = _split_blocks(
        text,
        _BOLD,
        outside_details=True,
        code_spans=code_spans,
        details_spans=details_spans,
        callout_spans=callout_spans,
    )
    for label, count in sorted(counts.items()):
        if count > 1:
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "duplicate label", offset=first_offsets[label]))
    for label, (block, block_start, block_end) in sorted(blocks.items()):
        if counts.get(label, 0) > 1:
            continue
        if any(block_start <= opener < block_end for opener in unclosed_starts):
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "malformed question or key", offset=block_start))
            continue
        block_spans = [
            span for span in details_spans
            if block_start <= span.outer_start and span.outer_end <= block_end
        ]
        block_callouts = [
            span for span in callout_spans
            if block_start <= span.outer_start and span.outer_end <= block_end
        ]
        answer_matches: list[tuple[int, str, str]] = []
        for span in block_spans:
            inner = text[span.inner_start:span.inner_end]
            summary_m = _DETAILS_SUMMARY.match(inner)
            if summary_m:
                answer_matches.append(
                    (span.outer_start, summary_m.group(1).lower(), inner[summary_m.end():].strip()),
                )
        for cspan in block_callouts:
            answer_matches.append((cspan.outer_start, cspan.kind_header, cspan.solution))
        if not answer_matches:
            if "[open]" not in block.splitlines()[0]:
                out.diagnostics.append(PracticeDiagnostic(
                    note_id, label, "labeled item has no details answer", offset=block_start))
            continue
        if len(answer_matches) != 1:
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "multiple details answers", offset=block_start))
            continue
        ans_start, kind_header, solution = answer_matches[0]
        prompt = text[block_start:ans_start].strip()
        prior_details = any(other.outer_start < ans_start for other in block_spans)
        if not prompt or not solution or prior_details:
            out.diagnostics.append(PracticeDiagnostic(
                note_id, label, "malformed question or key", offset=block_start))
            continue
        dialect = ("details-solution" if kind_header == "solution"
                   else "details-answer")
        out.items.append(PracticeItem(
            item_id=f"{note_id}#{label}", note_id=note_id, label=label,
            prompt=prompt, solution=solution,
            kind=_kind(prompt, solution), dialect=dialect, offset=block_start))


def _unique_blocks(
    note_id: str,
    text: str,
    pattern: re.Pattern[str],
    out: Extraction,
    prefix: str = "",
    base_offset: int = 0,
    *,
    code_spans: list[tuple[int, int]] | None = None,
) -> dict[str, tuple[str, int]]:
    raw_blocks = _split_blocks(
        text, pattern, prefix, base_offset=base_offset,
        code_spans=_slice_spans(code_spans, base_offset, len(text)) if code_spans is not None else None,
    )
    blocks: dict[str, tuple[str, int]] = {
        label: (block, offset) for label, (block, offset, _end) in raw_blocks.items()
    }
    counts, first_offsets = _label_counts(
        text, pattern, base_offset=base_offset,
        code_spans=_slice_spans(code_spans, base_offset, len(text)) if code_spans is not None else None,
    )
    for label, count in counts.items():
        if count > 1:
            out.diagnostics.append(PracticeDiagnostic(
                note_id, prefix + label, "duplicate label", offset=first_offsets[label]))
            blocks.pop(prefix + label, None)
    return blocks


def _aml(
    note_id: str,
    text: str,
    out: Extraction,
    heading: str,
    *,
    code_spans: list[tuple[int, int]],
) -> None:
    before, after = text.split(heading, 1)
    after_base = len(before) + len(heading)
    _join_pairs(note_id, "mock-keyed",
                _unique_blocks(note_id, before, _AML_KEY, out, base_offset=0, code_spans=code_spans),
                _unique_blocks(note_id, after, _AML_KEY, out, base_offset=after_base, code_spans=code_spans),
                out)


def _icop(
    note_id: str,
    text: str,
    out: Extraction,
    *,
    code_spans: list[tuple[int, int]],
) -> None:
    heading = "## Solutions and marking guide"
    before, after = text.split(heading, 1)
    after_base = len(before) + len(heading)
    timed, optional, follow = before.partition("## Optional examiner follow-ups")
    follow_base = len(timed) + len(optional)
    scored, follow_key, sketches = after.partition("## Follow-up solution sketches")
    sketches_base = after_base + len(scored) + len(follow_key)
    if bool(optional) != bool(follow_key):
        out.diagnostics.append(PracticeDiagnostic(note_id, None, "incomplete optional exam sections"))
        return
    questions = {
        **_unique_blocks(note_id, timed, _TIMED, out, base_offset=0, code_spans=code_spans),
        **_unique_blocks(note_id, follow, _FOLLOWUP_Q, out, "F", base_offset=follow_base, code_spans=code_spans),
    }
    solutions = {
        **_unique_blocks(note_id, scored, _TIMED, out, base_offset=after_base, code_spans=code_spans),
        **_unique_blocks(note_id, sketches, _FOLLOWUP_A, out, "F", base_offset=sketches_base, code_spans=code_spans),
    }
    _join_pairs(note_id, "timed-exam", questions, solutions, out)


def extract_items(note_id: str, role: str | None, body: str) -> Extraction:
    """Extract one note's items; roles outside the practice set yield none."""
    out = Extraction()
    if role not in PRACTICE_ROLES:
        return out
    text = body or ""
    code_spans = _fenced_code_spans(text)
    headings = dict(_KEY_DIALECTS)
    if role == "mock-exam":
        headings.update(_MOCK_KEY_ALIASES)
    key_headings: list[str] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if not _in_spans(pos, code_spans) and stripped in headings:
            key_headings.append(stripped)
        pos += len(line)
    key_dialects = {headings[line] for line in key_headings}
    if len(key_dialects) > 1 or len(set(key_headings)) > 1:
        out.diagnostics.append(PracticeDiagnostic(note_id, None, "multiple key formats"))
    elif key_dialects == {"mock-keyed"}:
        _aml(note_id, text, out, key_headings[0], code_spans=code_spans)
    elif key_dialects == {"timed-exam"}:
        _icop(note_id, text, out, code_spans=code_spans)
    else:
        details_spans, unclosed_starts = _scan_details(text, code_spans)
        callout_spans = _scan_callouts(text, code_spans, details_spans)
        if _label_matches(
            text,
            _BOLD,
            outside_details=True,
            code_spans=code_spans,
            details_spans=details_spans,
            callout_spans=callout_spans,
        ):
            _details(
                note_id,
                text,
                out,
                code_spans=code_spans,
                details_spans=details_spans,
                callout_spans=callout_spans,
                unclosed_starts=unclosed_starts,
            )
        else:
            out.diagnostics.append(PracticeDiagnostic(
                note_id, None, "unsupported markup"))
    out.items.sort(key=lambda item: item.item_id.encode("utf-8"))
    out.diagnostics.sort(key=lambda d: (d.label or "", d.reason))
    return out


# ------------------------------------------------- study-saved exercise helpers
# Step 3 saves one-task exercise-bank notes.  Its provenance marker carries
# only the structured facts the visible note form cannot express; the task
# text has exactly one owner: the visible Markdown that ``extract_items``
# reads.  Older exercise-bank notes without a marker participate in duplicate
# and rejection checks through the same extractor.

EXERCISE_MARKER_RE = re.compile(r"<!-- learningos-exercise: (\{.*?\}) -->")
EXERCISE_PROVENANCE_KEYS = frozenset({"about", "place", "origin", "solution_by"})


def task_identity(text: str) -> str:
    """Whitespace-collapsed task text used for duplicate/rejection identity."""
    return " ".join(normalize_field(text).split())


def _prompt_task_text(prompt: str, label: str) -> str:
    """The extracted prompt without its leading **A7.** label markup."""
    text = normalize_field(prompt)
    text = re.sub(
        rf"^\*\*{re.escape(label)}(?:[.)])?\*\*\s*|^\*{re.escape(label)}(?:[.)])?\*\s*",
        "",
        text,
    )
    text = re.sub(
        rf"^{re.escape(label)}(?:[.)])\s*", "", text,
    )
    return text


def exercise_provenance(body: str | None) -> dict[str, object]:
    """The structured provenance stored beside a saved exercise, or {}."""
    match = EXERCISE_MARKER_RE.search(body or "")
    if match is None:
        return {}
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: data.get(key) for key in EXERCISE_PROVENANCE_KEYS if key in data}


def exercise_marker(
    *, about: object, place: object, origin: object, solution_by: object,
) -> str:
    payload = json.dumps(
        {
            "about": about,
            "place": place,
            "origin": origin,
            "solution_by": solution_by,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"<!-- learningos-exercise: {payload} -->"


def extracted_tasks(note_id: str, role: str | None, body: str) -> list[tuple[str, str]]:
    """(label, whitespace-collapsed prompt) for every extracted practice item."""
    return [
        (item.label, task_identity(_prompt_task_text(item.prompt, item.label)))
        for item in extract_items(note_id, role, body).items
    ]

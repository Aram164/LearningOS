"""Pure Markdown citation resolution for Obsidian chat answers.

Only the chat controller supplies the authorized page identities.  The resolver
performs no I/O and reads no global ledger, environment variable, stored
material or provider module: it verifies recognized inline Markdown citation
destinations against the supplied immutable identity sets, keeps the authored
label, and returns rendered Markdown with exact counts and bounded reason
codes.

Resolved destinations become the canonical deep link from
``material_open_url``.  A recognized but unresolved reference loses its active
destination and renders as ``label (page not verified)``, counted once per
affected reference.  Full material links resolve against current-turn and
prior identities; ``los:<12 lowercase hex>:<page>`` aliases resolve only when
``allow_aliases`` is true, only against exactly one current-turn digest sharing
the prefix, and only for a page present in that digest's current-turn
identities.

Code spans, fenced and indented code, blockquotes, HTML comments, escaped
examples, images, ordinary URLs, reference-style links, autolinks and other
unsupported syntax stay byte-for-byte unchanged.  Removing an unresolved nested
link neutralizes rather than activates any enclosing inactive link opener.  A
second pass over the rendered text returns the same text.

Work is bounded.  Each scan is memoized per start, so nested or unmatched
brackets cost amortized constant work, and a deterministic step budget
proportional to the answer length backs that up.  An answer longer than
``MAX_MARKDOWN_CHARACTERS``, nested deeper than the label bound, or past the
budget raises ``CitationLimitExceeded`` instead of rendering anything; the
caller keeps its fallback.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import Literal, NamedTuple

from learning_os.store.materials.presentation import material_open_url

NOT_VERIFIED_LABEL = "page not verified"

#: Bounded reason vocabulary; destination text is never echoed in a reason.
ALIASES_DISABLED = "aliases_disabled"
AMBIGUOUS_PREFIX = "ambiguous_prefix"
INVALID_PAGE = "invalid_page"
MALFORMED_REFERENCE = "malformed_reference"
UNKNOWN_DIGEST = "unknown_digest"
UNKNOWN_PAGE = "unknown_page"
UNKNOWN_PREFIX = "unknown_prefix"

REASON_CODES: frozenset[str] = frozenset({
    ALIASES_DISABLED,
    AMBIGUOUS_PREFIX,
    INVALID_PAGE,
    MALFORMED_REFERENCE,
    UNKNOWN_DIGEST,
    UNKNOWN_PAGE,
    UNKNOWN_PREFIX,
})

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_PREFIX_RE = re.compile(r"[0-9a-f]{12}")
_PAGE_RE = re.compile(r"[1-9][0-9]{0,17}")
_MATERIAL_PREFIX = "obsidian://learningos-material"
_WHITESPACE = " \t\r\n"
_DESTINATION_TITLE_OPENERS = "\"'("

#: Bounds on one call: input size, inline scanning steps per character (plus a
#: floor), and links nested inside link labels.
MAX_MARKDOWN_CHARACTERS = 262_144
_WORK_PER_CHARACTER = 16
_WORK_FLOOR = 65_536
_MAX_LABEL_NESTING = 32

# Where an unbracketed destination scan stops.
_STOP_CLOSE = 0
_STOP_BREAK = 1
_STOP_ANGLE = 2
_STOP_END = 3
_STOP_PAST_END = 4


@dataclass(frozen=True)
class CitationResolution:
    """Rendered Markdown with exact counts and bounded reason codes.

    ``resolved`` counts links rewritten to their canonical destination;
    ``unverified`` counts references that lost their destination, once per
    affected reference; ``reasons`` holds each distinct code once, sorted.
    """

    rendered: str
    resolved: int
    unverified: int
    reasons: tuple[str, ...]


class CitationLimitExceeded(Exception):
    """The answer exceeds a size, work or nesting bound; nothing was rendered."""


@dataclass(frozen=True)
class _Resolver:
    current: frozenset[tuple[str, int]]
    eligible: frozenset[tuple[str, int]]
    known_digests: frozenset[str]
    current_by_prefix: Mapping[str, frozenset[str]]
    allow_aliases: bool

    def resolve(
        self, destination: str, kind: Literal["alias", "full"]
    ) -> tuple[str | None, str | None]:
        if kind == "alias":
            return self._resolve_alias(destination)
        return self._resolve_full(destination)

    def _resolve_alias(self, destination: str) -> tuple[str | None, str | None]:
        prefix, separator, page_digits = destination[4:].partition(":")
        if not separator or ":" in page_digits:
            return None, MALFORMED_REFERENCE
        if _PREFIX_RE.fullmatch(prefix) is None:
            return None, MALFORMED_REFERENCE
        if _PAGE_RE.fullmatch(page_digits) is None:
            return None, INVALID_PAGE
        if not self.allow_aliases:
            return None, ALIASES_DISABLED
        page = int(page_digits)
        candidates = self.current_by_prefix.get(prefix)
        if not candidates:
            return None, UNKNOWN_PREFIX
        if len(candidates) > 1:
            return None, AMBIGUOUS_PREFIX
        digest = next(iter(candidates))
        if (digest, page) not in self.current:
            return None, UNKNOWN_PAGE
        return material_open_url(digest, page), None

    def _resolve_full(self, destination: str) -> tuple[str | None, str | None]:
        query_prefix = _MATERIAL_PREFIX + "?"
        if destination[:len(query_prefix)].lower() != query_prefix:
            return None, MALFORMED_REFERENCE
        body = destination[len(query_prefix):]
        if not body.startswith("sha256="):
            return None, MALFORMED_REFERENCE
        digest_hex, separator, page_digits = body[len("sha256="):].partition("&page=")
        if not separator or "&" in page_digits:
            return None, MALFORMED_REFERENCE
        if _HEX64_RE.fullmatch(digest_hex) is None:
            return None, MALFORMED_REFERENCE
        if _PAGE_RE.fullmatch(page_digits) is None:
            return None, INVALID_PAGE
        page = int(page_digits)
        digest = "sha256:" + digest_hex
        if (digest, page) in self.eligible:
            return material_open_url(digest, page), None
        if digest in self.known_digests:
            return None, UNKNOWN_PAGE
        return None, UNKNOWN_DIGEST


def _canonical_pages(
    pages: Set[tuple[str, int]], label: str
) -> frozenset[tuple[str, int]]:
    if not isinstance(pages, Set):
        raise TypeError(f"{label} must be a set of (digest, page) pairs")
    canonical: set[tuple[str, int]] = set()
    for item in pages:
        if not isinstance(item, tuple) or len(item) != 2:
            raise ValueError(f"{label} entries must be (digest, page) pairs")
        digest, page = item
        if not isinstance(digest, str):
            raise TypeError(f"{label} digests must be strings")
        if _DIGEST_RE.fullmatch(digest) is None:
            raise ValueError(f"{label} digests must be sha256:<64 lowercase hex>")
        if isinstance(page, bool) or not isinstance(page, int):
            raise TypeError(f"{label} pages must be integers")
        if page < 1:
            raise ValueError(f"{label} pages must be positive integers")
        canonical.add((digest, page))
    return frozenset(canonical)


def _citation_kind(destination: str) -> Literal["alias", "full"] | None:
    lowered = destination.lower()
    if lowered.startswith("los:"):
        return "alias"
    if lowered.startswith(_MATERIAL_PREFIX):
        rest = destination[len(_MATERIAL_PREFIX):]
        if not rest or rest[0] in "?#/":
            return "full"
    return None


def _run_length(text: str, start: int, char: str) -> int:
    end = start
    while end < len(text) and text[end] == char:
        end += 1
    return end - start


class _Budget:
    """Deterministic step counter shared by every inline scan of one call."""

    __slots__ = ("remaining",)

    def __init__(self, steps: int) -> None:
        self.remaining = steps

    def spend(self, steps: int = 1) -> None:
        self.remaining -= steps
        if self.remaining < 0:
            raise CitationLimitExceeded("citation resolution exceeded its work bound")


class _Destination(NamedTuple):
    start: int
    end: int
    title_start: int  # -1 when the link has no title
    title_end: int
    close: int  # index just past the closing parenthesis


class _InlineLink(NamedTuple):
    closing: int  # the label is source[opener + 1:closing]
    destination: _Destination


class _Scanner:
    """Exact, memoized forms of the inline scans over one paragraph chunk.

    Every scan returns what a fresh left-to-right scan from its start over
    ``source[:limit]`` would return; a link label is scanned with ``limit`` at
    its closing bracket.  Bracket matches, parenthesized destination runs,
    destinations and label verdicts are memoized per start, code spans and
    comment ends are looked up in precomputed tables, so nested or unmatched
    brackets cost amortized constant work instead of a new forward scan each.
    """

    def __init__(self, source: str, budget: _Budget) -> None:
        self.source = source
        self.length = len(source)
        self.budget = budget
        self.nesting = 0
        self._run_starts: list[int] = []
        self._run_ends: list[int] = []
        self._runs_by_size: dict[int, list[int]] = {}
        index = source.find("`")
        while index != -1:
            end = index + _run_length(source, index, "`")
            self._run_starts.append(index)
            self._run_ends.append(end)
            self._runs_by_size.setdefault(end - index, []).append(index)
            index = source.find("`", end)
        self._comment_ends: list[int] = []
        index = source.find("-->")
        while index != -1:
            self._comment_ends.append(index)
            index = source.find("-->", index + 1)
        self._matches: dict[tuple[int, int], int | None] = {}
        self._closes: dict[int, int | None] = {}
        self._stops: dict[int, tuple[int, int]] = {}
        self._destinations: dict[int, _Destination | None] = {}
        self._labels: dict[tuple[int, int], bool] = {}

    def skip_code(self, index: int, limit: int) -> int:
        """Index after the code span, or bare backtick run, opening at ``index``."""
        run_end = self._run_ends[bisect_right(self._run_starts, index) - 1]
        size = run_end - index
        starts = self._runs_by_size.get(size, [])
        position = bisect_left(starts, run_end)
        if position < len(starts) and starts[position] < limit:
            return starts[position] + size
        return run_end

    def comment_end(self, start: int) -> int:
        """``source.find("-->", start)`` without rescanning the source."""
        position = bisect_left(self._comment_ends, start)
        if position == len(self._comment_ends):
            return -1
        return self._comment_ends[position]

    def _known_match(self, start: int, limit: int) -> tuple[bool, int | None]:
        key = (start, limit)
        if key in self._matches:
            return True, self._matches[key]
        if limit != self.length:
            # An opener that closes before ``limit`` in the whole source closes
            # at the same bracket in the shorter label.
            full = self._matches.get((start, self.length))
            if full is not None and full < limit:
                self._matches[key] = full
                return True, full
        return False, None

    def match(self, start: int, limit: int) -> int | None:
        """Closing bracket for the opener at ``start`` within ``source[:limit]``."""
        found, closing = self._known_match(start, limit)
        if found:
            return closing
        source = self.source
        memo = self._matches
        openers = [start]
        index = start + 1
        while True:
            self.budget.spend()
            if index >= limit:
                for opener in openers:
                    memo[(opener, limit)] = None
                return None
            char = source[index]
            if char == "\\":
                index += 2
            elif char == "`":
                index = self.skip_code(index, limit)
            elif char == "[":
                found, closing = self._known_match(index, limit)
                if not found:
                    openers.append(index)
                    index += 1
                elif closing is None:
                    for opener in openers:
                        memo[(opener, limit)] = None
                    return None
                else:
                    index = closing + 1
            elif char == "]":
                opener = openers.pop()
                memo[(opener, limit)] = index
                if not openers:
                    return index
                index += 1
            else:
                index += 1

    def has_close(self, start: int) -> bool:
        """Whether the opener at ``start`` has a balanced closing bracket.

        Unlike link matching, this scan also steps over HTML comments.
        """
        memo = self._closes
        if start in memo:
            return memo[start] is not None
        source = self.source
        length = self.length
        openers = [start]
        index = start + 1
        while True:
            self.budget.spend()
            if index >= length:
                for opener in openers:
                    memo[opener] = None
                return False
            char = source[index]
            if char == "\\":
                index += 2
            elif char == "`":
                index = self.skip_code(index, length)
            elif char == "<" and source.startswith("<!--", index):
                end = self.comment_end(index + 4)
                index = index + 4 if end == -1 else end + 3
            elif char == "[":
                if index not in memo:
                    openers.append(index)
                    index += 1
                    continue
                closing = memo[index]
                if closing is None:
                    for opener in openers:
                        memo[opener] = None
                    return False
                index = closing + 1
            elif char == "]":
                opener = openers.pop()
                memo[opener] = index
                if not openers:
                    return True
                index += 1
            else:
                index += 1

    def destination_stop(self, start: int) -> tuple[int, int]:
        """Where the unbracketed destination scan from ``start`` stops.

        Returns ``(kind, index)`` for the first unmatched ``)``, whitespace or
        control character, ``<``, the end of the source, or an escape past it.
        Each parenthesized group is matched once and memoized by its start.
        """
        stops = self._stops
        if start in stops:
            return stops[start]
        source = self.source
        length = self.length
        levels = [start]
        index = start
        while True:
            self.budget.spend()
            if index > length:
                stop = (_STOP_PAST_END, index)
            elif index == length:
                stop = (_STOP_END, index)
            else:
                char = source[index]
                if char == "\\":
                    index += 2
                    continue
                if char == "(":
                    inner = stops.get(index + 1)
                    if inner is None:
                        levels.append(index + 1)
                        index += 1
                        continue
                    if inner[0] == _STOP_CLOSE:
                        index = inner[1] + 1
                        continue
                    stop = inner
                elif char == ")":
                    stop = (_STOP_CLOSE, index)
                elif char == "<":
                    stop = (_STOP_ANGLE, index)
                elif char in _WHITESPACE or ord(char) < 0x20 or ord(char) == 0x7F:
                    stop = (_STOP_BREAK, index)
                else:
                    index += 1
                    continue
            stops[levels.pop()] = stop
            if stop[0] == _STOP_CLOSE and levels:
                index = stop[1] + 1
                continue
            for level in levels:
                stops[level] = stop
            return stops[start]

    def destination(self, index: int) -> _Destination | None:
        """The destination and optional title that open at ``index``."""
        if index not in self._destinations:
            self._destinations[index] = self._scan_destination(index)
        return self._destinations[index]

    def _scan_destination(self, index: int) -> _Destination | None:
        source = self.source
        length = self.length
        spend = self.budget.spend
        while index < length and source[index] in _WHITESPACE:
            spend()
            index += 1
        if index >= length:
            return None
        if source[index] == "<":
            index += 1
            start = index
            while True:
                if index >= length:
                    return None
                spend()
                char = source[index]
                if char == "\\":
                    index += 2
                    continue
                if char == ">":
                    break
                if char in "<\r\n" or ord(char) < 0x20 or ord(char) == 0x7F:
                    return None
                index += 1
            end = index
            index += 1
        else:
            start = index
            kind, index = self.destination_stop(index)
            if kind in (_STOP_ANGLE, _STOP_PAST_END):
                return None
            end = index
            if end == start:
                return None
        whitespace_start = index
        while index < length and source[index] in _WHITESPACE:
            spend()
            index += 1
        if index >= length:
            return None
        if source[index] == ")":
            return _Destination(start, end, -1, -1, index + 1)
        if index == whitespace_start:
            return None
        title_end = self._title_end(index)
        if title_end is None:
            return None
        title_start = index
        index = title_end
        while index < length and source[index] in _WHITESPACE:
            spend()
            index += 1
        if index >= length or source[index] != ")":
            return None
        return _Destination(start, end, title_start, title_end, index + 1)

    def _title_end(self, index: int) -> int | None:
        source = self.source
        opener = source[index]
        if opener not in _DESTINATION_TITLE_OPENERS:
            return None
        closer = ")" if opener == "(" else opener
        scan = index + 1
        while scan < self.length:
            self.budget.spend()
            char = source[scan]
            if char == "\\":
                scan += 2
                continue
            if char == closer:
                return scan + 1
            if opener == "(" and char == "(":
                return None
            scan += 1
        return None

    def link(
        self, start: int, limit: int, *, reject_label_link: bool = True
    ) -> _InlineLink | None:
        """The inline link, or image body, whose label opens at ``start``."""
        closing = self.match(start, limit)
        if closing is None or closing + 1 >= limit or self.source[closing + 1] != "(":
            return None
        if reject_label_link and self.label_has_link(start + 1, closing):
            return None
        destination = self.destination(closing + 2)
        # A destination that ends past ``limit`` does not fit inside the label.
        if destination is None or destination.close > limit:
            return None
        return _InlineLink(closing, destination)

    def label_has_link(self, start: int, limit: int) -> bool:
        """True when an inline link sits inside a link label (CommonMark precedence)."""
        key = (start, limit)
        if key in self._labels:
            return self._labels[key]
        if self.nesting >= _MAX_LABEL_NESTING:
            raise CitationLimitExceeded("citation resolution exceeded its nesting bound")
        self.nesting += 1
        try:
            found = self._scan_label(start, limit)
        finally:
            self.nesting -= 1
        self._labels[key] = found
        return found

    def _scan_label(self, index: int, limit: int) -> bool:
        source = self.source
        while index < limit:
            self.budget.spend()
            char = source[index]
            if char == "\\":
                index += 2
                continue
            if char == "`":
                index = self.skip_code(index, limit)
                continue
            if char == "!" and index + 1 < limit and source[index + 1] == "[":
                image = self.link(index + 1, limit, reject_label_link=False)
                if image is not None:
                    index = image.destination.close
                    continue
            if char == "[" and self.link(index, limit) is not None:
                return True
            index += 1
        return False


def _render_inline(
    chunk: str, resolver: _Resolver, budget: _Budget
) -> tuple[str, int, int, set[str]]:
    scanner = _Scanner(chunk, budget)
    output: list[str] = []
    pending: list[tuple[int, int]] = []
    resolved = 0
    unverified = 0
    reasons: set[str] = set()
    index = 0
    length = len(chunk)
    while index < length:
        budget.spend()
        char = chunk[index]
        if char == "\\":
            output.append(chunk[index:index + 2])
            index += 2
            continue
        if char == "`":
            end = scanner.skip_code(index, length)
            output.append(chunk[index:end])
            index = end
            continue
        if char == "<" and chunk.startswith("<!--", index):
            end = scanner.comment_end(index + 4)
            if end == -1:
                output.append("<!--")
                index += 4
                continue
            output.append(chunk[index:end + 3])
            index = end + 3
            continue
        if char == "!" and index + 1 < length and chunk[index + 1] == "[":
            image = scanner.link(index + 1, length, reject_label_link=False)
            if image is not None:
                output.append(chunk[index:image.destination.close])
                index = image.destination.close
                continue
        if char == "[":
            parsed = scanner.link(index, length)
            if parsed is None:
                output.append(char)
                pending.append((len(output) - 1, index))
                index += 1
                continue
            target = parsed.destination
            destination = chunk[target.start:target.end]
            kind = _citation_kind(destination)
            if kind is None:
                output.append(chunk[index:target.close])
                index = target.close
                continue
            label = chunk[index + 1:parsed.closing]
            canonical, reason = resolver.resolve(destination, kind)
            if canonical is not None:
                title = ""
                if target.title_start >= 0:
                    title = " " + chunk[target.title_start:target.title_end]
                output.append(f"[{label}]({canonical}{title})")
                resolved += 1
            else:
                assert reason is not None
                if pending:
                    for output_index, text_index in pending:
                        if scanner.has_close(text_index):
                            output[output_index] = "\\["
                    pending.clear()
                output.append(f"{label} ({NOT_VERIFIED_LABEL})")
                unverified += 1
                reasons.add(reason)
            index = target.close
            continue
        if char == "]":
            if pending:
                pending.pop()
            output.append(char)
            index += 1
            continue
        output.append(char)
        index += 1
    return "".join(output), resolved, unverified, reasons


def _split_lines(markdown: str) -> list[str]:
    """Split on Markdown line endings only, keeping each ending attached."""
    lines: list[str] = []
    start = 0
    index = 0
    length = len(markdown)
    while index < length:
        char = markdown[index]
        if char == "\n":
            lines.append(markdown[start:index + 1])
            start = index + 1
        elif char == "\r":
            if index + 1 < length and markdown[index + 1] == "\n":
                index += 1
            lines.append(markdown[start:index + 1])
            start = index + 1
        index += 1
    if start < length:
        lines.append(markdown[start:])
    return lines


def _split_ending(raw: str) -> tuple[str, str]:
    if raw.endswith("\r\n"):
        return raw[:-2], "\r\n"
    if raw.endswith(("\n", "\r")):
        return raw[:-1], raw[-1]
    return raw, ""


def _indent_end(text: str, start: int = 0) -> tuple[int, int]:
    index = start
    width = 0
    while index < len(text):
        char = text[index]
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4 - (width % 4)
        else:
            break
        index += 1
    return index, width


def _indent_width(text: str) -> int:
    return _indent_end(text)[1]


def _is_comment_block_start(body: str) -> bool:
    index, width = _indent_end(body)
    return width <= 3 and body.startswith("<!--", index)


def _is_blockquote_line(body: str) -> bool:
    index, width = _indent_end(body)
    return width <= 3 and body.startswith(">", index)


def _strip_blockquotes(body: str) -> str:
    start = 0
    while True:
        index, width = _indent_end(body, start)
        if width > 3 or index >= len(body) or body[index] != ">":
            return body[start:]
        start = index + 1
        if body.startswith(" ", start):
            start += 1


def _fence_at_start(text: str) -> tuple[str, int] | None:
    if not text or text[0] not in "`~":
        return None
    marker = text[0]
    run = _run_length(text, 0, marker)
    if run < 3:
        return None
    if marker == "`" and "`" in text[run:]:
        return None
    return marker, run


def _fence_opening(body: str) -> tuple[str, int] | None:
    index, width = _indent_end(body)
    if width > 3 or index >= len(body):
        return None
    return _fence_at_start(body[index:])


class _ListMarker(NamedTuple):
    content_index: int
    content_column: int


class _LineScan(NamedTuple):
    bases: list[int]
    after_blank: bool
    fence: tuple[str, int, int] | None
    content_index: int
    content_indent: int


def _list_marker_at(
    body: str, index: int, column: int
) -> _ListMarker | None:
    if index >= len(body):
        return None
    char = body[index]
    if char in "-+*":
        marker_width = 1
    elif "0" <= char <= "9":
        scan = index
        while (scan < len(body) and "0" <= body[scan] <= "9"
               and scan - index < 9):
            scan += 1
        if scan >= len(body) or body[scan] not in ".)":
            return None
        marker_width = scan - index + 1
    else:
        return None
    after_marker = index + marker_width
    if after_marker >= len(body):
        return _ListMarker(after_marker, column + marker_width + 1)
    if body[after_marker] not in " \t":
        return None
    scan = after_marker
    scan_column = column + marker_width
    padding = 0
    while scan < len(body) and body[scan] in " \t":
        step = 1 if body[scan] == " " else 4 - (scan_column % 4)
        if padding + step > 4:
            break
        padding += step
        scan_column += step
        scan += 1
    if scan < len(body) and body[scan] in " \t":
        if body[after_marker] == " ":
            return _ListMarker(
                after_marker + 1, column + marker_width + 1
            )
        tab_step = 4 - ((column + marker_width) % 4)
        return _ListMarker(
            after_marker + 1, column + marker_width + tab_step
        )
    return _ListMarker(scan, scan_column)


def _starts_list_marker(body: str) -> bool:
    index, width = _indent_end(body)
    if width > 3:
        return False
    return _list_marker_at(body, index, width) is not None


def _marker_interrupts_paragraph(
    body: str, index: int, marker: _ListMarker
) -> bool:
    if not body[marker.content_index:].strip():
        return False
    if body[index] in "-+*":
        return True
    scan = index
    while scan < len(body) and "0" <= body[scan] <= "9":
        scan += 1
    return int(body[index:scan]) == 1


def _scan_line(
    body: str,
    bases: list[int],
    after_blank: bool,
    *,
    paragraph_open: bool = False,
) -> _LineScan:
    lead_index, lead_col = _indent_end(body)
    if lead_index >= len(body):
        return _LineScan(bases, True, None, lead_index, 0)
    first = body[lead_index:]
    first_marker = _list_marker_at(body, lead_index, lead_col)
    block_like = (
        first_marker is not None
        or _fence_at_start(first) is not None
        or _is_atx_heading(body)
        or _is_thematic_break(body)
        or first.startswith(">")
        or first.startswith("<!--")
    )
    # The stack is copied only when this line changes it, so a long run of
    # lines under deep nesting costs no per-line copy.
    keep = len(bases)
    popped = False
    if keep and lead_col < bases[-1] and (after_blank or block_like):
        while keep and lead_col < bases[keep - 1]:
            keep -= 1
            popped = True
    new_bases = bases if keep == len(bases) else bases[:keep]
    parent = new_bases[-1] if new_bases else 0
    fences: tuple[str, int, int] | None = None
    content_index = lead_index
    content_indent = lead_col
    if lead_col >= parent:
        relative_indent = lead_col - parent
        content_indent = relative_indent
        if relative_indent <= 3:
            markers_allowed = not (
                paragraph_open
                and not popped
                and first_marker is not None
                and not _marker_interrupts_paragraph(
                    body, lead_index, first_marker
                )
            )
            cursor_index = lead_index
            cursor_col = lead_col
            markers: list[int] = []
            while markers_allowed and cursor_index < len(body):
                marker = _list_marker_at(body, cursor_index, cursor_col)
                if marker is None:
                    break
                markers.append(marker.content_column)
                cursor_index = marker.content_index
                cursor_col = marker.content_column
            if markers:
                new_bases = new_bases + markers
                content_index = cursor_index
                extra_index, extra_width = _indent_end(
                    body[content_index:]
                )
                content_index += extra_index
                content_indent = extra_width
                if extra_width <= 3:
                    opener = _fence_at_start(body[content_index:])
                    if opener is not None:
                        fences = (opener[0], opener[1], cursor_col)
            else:
                opener = _fence_at_start(first)
                if opener is not None:
                    fences = (opener[0], opener[1], parent)
    return _LineScan(
        new_bases, False, fences, content_index, content_indent
    )


def _closes_fence(
    body: str, fence_char: str, fence_length: int, base_indent: int = 0
) -> bool:
    index, width = _indent_end(body)
    if width < base_indent or width > base_indent + 3:
        return False
    run = _run_length(body, index, fence_char)
    if run < fence_length:
        return False
    return body[index + run:].strip(" \t") == ""


def _is_atx_heading(text: str) -> bool:
    index, width = _indent_end(text)
    if width > 3 or index >= len(text) or text[index] != "#":
        return False
    run = _run_length(text, index, "#")
    return run <= 6 and (
        index + run == len(text) or text[index + run] in " \t"
    )


def _is_thematic_break(text: str) -> bool:
    index, width = _indent_end(text)
    if width > 3 or index >= len(text) or text[index] not in "*-_":
        return False
    char = text[index]
    count = 0
    for item in text[index:]:
        if item == char:
            count += 1
        elif item not in " \t":
            return False
    return count >= 3


def _content_opens_paragraph(
    body: str, content_index: int, content_indent: int
) -> bool:
    if content_indent >= 4 or content_index >= len(body):
        return False
    rest = body[content_index:]
    if not rest.strip():
        return False
    if rest.startswith((">", "<!--")):
        return False
    if _is_atx_heading(rest) or _is_thematic_break(rest):
        return False
    return _fence_opening(rest) is None


def _is_lazy_continuation(body: str) -> bool:
    if not body.strip():
        return False
    if _indent_width(body) >= 4:
        return True
    if _fence_opening(body) is not None:
        return False
    if _is_blockquote_line(body) or _is_comment_block_start(body):
        return False
    if _is_atx_heading(body) or _is_thematic_break(body):
        return False
    return not _starts_list_marker(body)


def _consume_blockquote(
    lines: list[str], index: int, output: list[str]
) -> int:
    total = len(lines)
    paragraph_open = False
    fence: tuple[str, int, int] | None = None
    bases: list[int] = []
    after_blank = False
    while index < total:
        raw = lines[index]
        body, _ending = _split_ending(raw)
        if _is_blockquote_line(body):
            output.append(raw)
            content = _strip_blockquotes(body)
            index += 1
            if fence is not None:
                _indent_index, content_indent = _indent_end(content)
                if content.strip() and content_indent < fence[2]:
                    while bases and bases[-1] > content_indent:
                        bases.pop()
                    fence = None
                elif _closes_fence(
                    content, fence[0], fence[1], fence[2]
                ):
                    fence = None
                    paragraph_open = False
                    after_blank = True
                    continue
                else:
                    paragraph_open = False
                    after_blank = False
                    continue
            if not content.strip():
                paragraph_open = False
                after_blank = True
                continue
            lead_index, lead_col = _indent_end(content)
            parent_before = bases[-1] if bases else 0
            indented_continuation = (
                paragraph_open and lead_col >= parent_before + 4
            )
            scan = _scan_line(
                content, bases, after_blank, paragraph_open=paragraph_open
            )
            bases = scan.bases
            if scan.fence is not None:
                fence = scan.fence
                paragraph_open = False
                after_blank = False
                continue
            if indented_continuation:
                paragraph_open = True
            else:
                paragraph_open = _content_opens_paragraph(
                    content, scan.content_index, scan.content_indent
                )
            after_blank = False
            continue
        if (paragraph_open and fence is None
                and _is_lazy_continuation(body)):
            output.append(raw)
            index += 1
            continue
        break
    return index


def _render_markdown(
    resolver: _Resolver, markdown: str, budget: _Budget
) -> tuple[str, int, int, tuple[str, ...]]:
    lines = _split_lines(markdown)
    output: list[str] = []
    resolved = 0
    unverified = 0
    reasons: set[str] = set()
    bases: list[int] = []
    after_blank = False
    index = 0
    total = len(lines)
    while index < total:
        raw = lines[index]
        body, _ending = _split_ending(raw)
        if not body.strip():
            output.append(raw)
            index += 1
            after_blank = True
            continue
        scan = _scan_line(body, bases, after_blank)
        bases = scan.bases
        after_blank = False
        if _is_comment_block_start(body):
            while index < total:
                output.append(lines[index])
                if "-->" in lines[index]:
                    index += 1
                    break
                index += 1
            after_blank = True
            continue
        if scan.fence is not None:
            fence_char, fence_length, base_indent = scan.fence
            output.append(raw)
            index += 1
            while index < total:
                raw2 = lines[index]
                body2, _ending2 = _split_ending(raw2)
                _indent_index, indent = _indent_end(body2)
                if (base_indent and body2.strip()
                        and indent < base_indent):
                    while bases and bases[-1] > indent:
                        bases.pop()
                    break
                output.append(raw2)
                index += 1
                if _closes_fence(
                    body2, fence_char, fence_length, base_indent
                ):
                    break
            after_blank = True
            continue
        _indent_index, indent = _indent_end(body)
        relative_indent = indent
        code_base = 0
        if bases and indent >= bases[-1]:
            code_base = bases[-1]
            relative_indent = indent - code_base
        if scan.content_indent >= 4 or relative_indent >= 4:
            if scan.content_indent >= 4:
                code_base = bases[-1] if bases else 0
            output.append(raw)
            index += 1
            while index < total:
                raw2 = lines[index]
                body2, _ending2 = _split_ending(raw2)
                if (body2.strip()
                        and _indent_width(body2) < code_base + 4):
                    break
                output.append(raw2)
                index += 1
            after_blank = True
            continue
        if _is_blockquote_line(body):
            index = _consume_blockquote(lines, index, output)
            after_blank = True
            continue
        start = index
        index += 1
        paragraph_open = _content_opens_paragraph(
            body, scan.content_index, scan.content_indent
        )
        while index < total:
            body2, _ending2 = _split_ending(lines[index])
            if not body2.strip():
                break
            prior_bases = bases[-1] if bases else 0
            _lead_index, lead_col = _indent_end(body2)
            indented_continuation = (
                paragraph_open and lead_col >= prior_bases + 4
            )
            candidate = _scan_line(
                body2, bases, False, paragraph_open=paragraph_open
            )
            if (_is_comment_block_start(body2)
                    or candidate.fence is not None
                    or _is_blockquote_line(body2)):
                break
            bases = candidate.bases
            if indented_continuation:
                paragraph_open = True
            else:
                paragraph_open = _content_opens_paragraph(
                    body2, candidate.content_index,
                    candidate.content_indent,
                )
            index += 1
        chunk = "".join(lines[start:index])
        rendered, chunk_resolved, chunk_unverified, chunk_reasons = _render_inline(
            chunk, resolver, budget
        )
        output.append(rendered)
        resolved += chunk_resolved
        unverified += chunk_unverified
        reasons.update(chunk_reasons)
    return "".join(output), resolved, unverified, tuple(sorted(reasons))


def resolve_citations(
    markdown: str,
    current_pages: Set[tuple[str, int]],
    prior_pages: Set[tuple[str, int]],
    allow_aliases: bool,
) -> CitationResolution:
    """Resolve eligible inline citation destinations in decoded Markdown.

    ``markdown`` is the decoded answer.  ``current_pages`` and ``prior_pages``
    are sets of canonical ``("sha256:<64 lowercase hex>", positive page)``
    pairs supplied only by the chat controller.  Aliases resolve only against
    an unambiguous current-turn digest prefix and only when ``allow_aliases``
    is true; prior identities permit full material links only.

    Raises ``CitationLimitExceeded`` when the answer is longer than
    ``MAX_MARKDOWN_CHARACTERS``, nests links in link labels deeper than the
    label bound, or needs more inline scanning than its step budget.
    """
    if not isinstance(markdown, str):
        raise TypeError("markdown must be a string")
    if not isinstance(allow_aliases, bool):
        raise TypeError("allow_aliases must be a bool")
    current = _canonical_pages(current_pages, "current_pages")
    prior = _canonical_pages(prior_pages, "prior_pages")
    if len(markdown) > MAX_MARKDOWN_CHARACTERS:
        raise CitationLimitExceeded("answer exceeds the citation resolution size bound")
    eligible = current | prior
    known_digests = frozenset(digest for digest, _page in eligible)
    grouped: dict[str, set[str]] = {}
    for digest, _page in current:
        prefix = digest.removeprefix("sha256:")[:12]
        grouped.setdefault(prefix, set()).add(digest)
    current_by_prefix = {
        prefix: frozenset(digests) for prefix, digests in grouped.items()
    }
    resolver = _Resolver(
        current=current,
        eligible=eligible,
        known_digests=known_digests,
        current_by_prefix=current_by_prefix,
        allow_aliases=allow_aliases,
    )
    budget = _Budget(_WORK_PER_CHARACTER * len(markdown) + _WORK_FLOOR)
    rendered, resolved, unverified, reasons = _render_markdown(
        resolver, markdown, budget
    )
    return CitationResolution(
        rendered=rendered,
        resolved=resolved,
        unverified=unverified,
        reasons=reasons,
    )

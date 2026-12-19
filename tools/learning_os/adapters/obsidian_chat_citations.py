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
unsupported syntax stay byte-for-byte unchanged.  A second pass over the
rendered text returns the same text.
"""

from __future__ import annotations

import re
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


class _InlineLink(NamedTuple):
    label: str
    destination: str
    title: str | None
    end: int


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
        prefix, separator, page_text = destination[4:].partition(":")
        if not separator or ":" in page_text:
            return None, MALFORMED_REFERENCE
        if _PREFIX_RE.fullmatch(prefix) is None:
            return None, MALFORMED_REFERENCE
        if _PAGE_RE.fullmatch(page_text) is None:
            return None, INVALID_PAGE
        if not self.allow_aliases:
            return None, ALIASES_DISABLED
        page = int(page_text)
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
        digest_hex, separator, page_text = body[len("sha256="):].partition("&page=")
        if not separator or "&" in page_text:
            return None, MALFORMED_REFERENCE
        if _HEX64_RE.fullmatch(digest_hex) is None:
            return None, MALFORMED_REFERENCE
        if _PAGE_RE.fullmatch(page_text) is None:
            return None, INVALID_PAGE
        page = int(page_text)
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


def _find_code_span_close(text: str, start: int, run: int) -> int | None:
    index = start
    while index < len(text):
        if text[index] == "`":
            size = _run_length(text, index, "`")
            if size == run:
                return index + size
            index += size
        else:
            index += 1
    return None


def _parse_title(text: str, index: int) -> tuple[str, int] | None:
    opener = text[index]
    if opener not in _DESTINATION_TITLE_OPENERS:
        return None
    if opener == "(":
        scan = index + 1
        while scan < len(text):
            char = text[scan]
            if char == "\\":
                scan += 2
                continue
            if char == "(":
                return None
            if char == ")":
                return text[index:scan + 1], scan + 1
            scan += 1
        return None
    closer = opener
    scan = index + 1
    while scan < len(text):
        char = text[scan]
        if char == "\\":
            scan += 2
            continue
        if char == closer:
            return text[index:scan + 1], scan + 1
        scan += 1
    return None


def _parse_destination_and_title(
    text: str, index: int
) -> tuple[str, str | None, int] | None:
    length = len(text)
    while index < length and text[index] in _WHITESPACE:
        index += 1
    if index >= length:
        return None
    if text[index] == "<":
        index += 1
        start = index
        while index < length:
            char = text[index]
            if char == "\\":
                index += 2
                continue
            if char == ">":
                destination = text[start:index]
                index += 1
                break
            if char in "<\r\n" or ord(char) < 0x20 or ord(char) == 0x7F:
                return None
            index += 1
        else:
            return None
    else:
        start = index
        depth = 0
        while index < length:
            char = text[index]
            if char == "\\":
                index += 2
                continue
            if char == "(":
                depth += 1
                index += 1
                continue
            if char == ")":
                if depth == 0:
                    break
                depth -= 1
                index += 1
                continue
            if char == "<":
                return None
            if char in _WHITESPACE or ord(char) < 0x20 or ord(char) == 0x7F:
                break
            index += 1
        if index > length:
            return None
        destination = text[start:index]
        if not destination:
            return None
    whitespace_start = index
    while index < length and text[index] in _WHITESPACE:
        index += 1
    if index >= length:
        return None
    if text[index] == ")":
        return destination, None, index + 1
    if index == whitespace_start:
        return None
    parsed_title = _parse_title(text, index)
    if parsed_title is None:
        return None
    title, index = parsed_title
    while index < length and text[index] in _WHITESPACE:
        index += 1
    if index >= length or text[index] != ")":
        return None
    return destination, title, index + 1


def _label_has_link(label: str) -> bool:
    """True when an inline link sits inside a link label (CommonMark precedence)."""
    index = 0
    length = len(label)
    while index < length:
        char = label[index]
        if char == "\\":
            index += 2
            continue
        if char == "`":
            run = _run_length(label, index, "`")
            end = _find_code_span_close(label, index + run, run)
            index = index + run if end is None else end
            continue
        if char == "!" and index + 1 < length and label[index + 1] == "[":
            image = _parse_inline_link(label, index + 1)
            if image is not None:
                index = image.end
                continue
        if char == "[" and _parse_inline_link(label, index) is not None:
            return True
        index += 1
    return False


def _parse_inline_link(text: str, start: int) -> _InlineLink | None:
    if start >= len(text) or text[start] != "[":
        return None
    depth = 0
    index = start
    closing = -1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "`":
            run = _run_length(text, index, "`")
            end = _find_code_span_close(text, index + run, run)
            index = index + run if end is None else end
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                closing = index
                break
        index += 1
    if closing == -1 or closing + 1 >= len(text) or text[closing + 1] != "(":
        return None
    label = text[start + 1:closing]
    if _label_has_link(label):
        return None
    parsed = _parse_destination_and_title(text, closing + 2)
    if parsed is None:
        return None
    destination, title, end = parsed
    return _InlineLink(label, destination, title, end)


def _render_inline(
    text: str, resolver: _Resolver
) -> tuple[str, int, int, set[str]]:
    output: list[str] = []
    resolved = 0
    unverified = 0
    reasons: set[str] = set()
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            output.append(text[index:index + 2])
            index += 2
            continue
        if char == "`":
            run = _run_length(text, index, "`")
            end = _find_code_span_close(text, index + run, run)
            if end is None:
                output.append(text[index:index + run])
                index += run
            else:
                output.append(text[index:end])
                index = end
            continue
        if char == "<" and text.startswith("<!--", index):
            end = text.find("-->", index + 4)
            if end == -1:
                output.append("<!--")
                index += 4
                continue
            output.append(text[index:end + 3])
            index = end + 3
            continue
        if char == "!" and index + 1 < length and text[index + 1] == "[":
            parsed_image = _parse_inline_link(text, index + 1)
            if parsed_image is not None:
                output.append(text[index:parsed_image.end])
                index = parsed_image.end
                continue
        if char == "[":
            parsed = _parse_inline_link(text, index)
            if parsed is None:
                output.append(char)
                index += 1
                continue
            kind = _citation_kind(parsed.destination)
            if kind is None:
                output.append(text[index:parsed.end])
                index = parsed.end
                continue
            canonical, reason = resolver.resolve(parsed.destination, kind)
            if canonical is not None:
                title = "" if parsed.title is None else f" {parsed.title}"
                output.append(f"[{parsed.label}]({canonical}{title})")
                resolved += 1
            else:
                assert reason is not None
                output.append(f"{parsed.label} ({NOT_VERIFIED_LABEL})")
                unverified += 1
                reasons.add(reason)
            index = parsed.end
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


def _indent_width(text: str) -> int:
    width = 0
    for char in text:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4 - (width % 4)
        else:
            break
    return width


def _is_comment_block_start(body: str) -> bool:
    return _indent_width(body) <= 3 and body.lstrip(" ").startswith("<!--")


def _is_blockquote_line(body: str) -> bool:
    return _indent_width(body) <= 3 and body.lstrip(" ").startswith(">")


def _leading_spaces(body: str) -> int:
    spaces = 0
    while spaces < len(body) and spaces <= 3 and body[spaces] == " ":
        spaces += 1
    return spaces


def _fence_opening(body: str) -> tuple[str, int] | None:
    spaces = _leading_spaces(body)
    if spaces > 3 or spaces >= len(body):
        return None
    marker = body[spaces]
    if marker not in "`~":
        return None
    run = _run_length(body, spaces, marker)
    if run < 3:
        return None
    if marker == "`" and "`" in body[spaces + run:]:
        return None
    return marker, run


def _closes_fence(body: str, fence_char: str, fence_length: int) -> bool:
    spaces = _leading_spaces(body)
    if spaces > 3:
        return False
    run = _run_length(body, spaces, fence_char)
    if run < fence_length:
        return False
    return body[spaces + run:].strip(" \t") == ""


def _render_markdown(
    resolver: _Resolver, markdown: str
) -> tuple[str, int, int, tuple[str, ...]]:
    lines = _split_lines(markdown)
    output: list[str] = []
    resolved = 0
    unverified = 0
    reasons: set[str] = set()
    index = 0
    total = len(lines)
    while index < total:
        raw = lines[index]
        body, _ending = _split_ending(raw)
        if not body.strip():
            output.append(raw)
            index += 1
            continue
        if _is_comment_block_start(body):
            while index < total:
                output.append(lines[index])
                if "-->" in lines[index]:
                    index += 1
                    break
                index += 1
            continue
        opening = _fence_opening(body)
        if opening is not None:
            fence_char, fence_length = opening
            output.append(raw)
            index += 1
            while index < total:
                raw2 = lines[index]
                body2, _ending2 = _split_ending(raw2)
                output.append(raw2)
                index += 1
                if _closes_fence(body2, fence_char, fence_length):
                    break
            continue
        if _indent_width(body) >= 4:
            output.append(raw)
            index += 1
            while index < total:
                raw2 = lines[index]
                body2, _ending2 = _split_ending(raw2)
                if body2.strip() and _indent_width(body2) < 4:
                    break
                output.append(raw2)
                index += 1
            continue
        if _is_blockquote_line(body):
            output.append(raw)
            index += 1
            continue
        start = index
        index += 1
        while index < total:
            body2, _ending2 = _split_ending(lines[index])
            if (not body2.strip()
                    or _is_comment_block_start(body2)
                    or _fence_opening(body2) is not None
                    or _is_blockquote_line(body2)):
                break
            index += 1
        chunk = "".join(lines[start:index])
        rendered, chunk_resolved, chunk_unverified, chunk_reasons = _render_inline(
            chunk, resolver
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
    """
    if not isinstance(markdown, str):
        raise TypeError("markdown must be a string")
    if not isinstance(allow_aliases, bool):
        raise TypeError("allow_aliases must be a bool")
    current = _canonical_pages(current_pages, "current_pages")
    prior = _canonical_pages(prior_pages, "prior_pages")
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
    rendered, resolved, unverified, reasons = _render_markdown(resolver, markdown)
    return CitationResolution(
        rendered=rendered,
        resolved=resolved,
        unverified=unverified,
        reasons=reasons,
    )

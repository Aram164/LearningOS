"""Layout blocks of PDF pages for the document-aware search index (R3.1).

A block is a labelled region of one physical page, found in ``pdftotext
-layout`` text: a table, figure or algorithm caption, a numbered statement
(``Satz 6.12``, ``Lemma 2``, ``Exercise 2.6.5``) or a numbered heading
(``3.2 Method``). Each block keeps its label line and the lines under it up
to the next blank line.

Labels are layout heuristics (D-R3-5): a caption says where a label is
printed, never which values belong to it (a "Table 6" block can hold Table
5's numbers, R1 C10). A search hit that carries blocks is marked
``"block_attribution": "layout-heuristic"``, and nothing here may feed claim
admission or a mechanical evidence status.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Bump with SCHEMA_VERSION in search_index.py whenever parsing changes: the
# index stores parsed blocks and reuses them by digest across generations.
BLOCK_PARSER = "layout-blocks-1"
BLOCK_ATTRIBUTION = "layout-heuristic"
BLOCK_KINDS = ("table", "figure", "algorithm", "statement", "heading")
MAX_BLOCKS_PER_PAGE = 40
MAX_BLOCK_LINES = 12
MAX_SNIPPET_CHARS = 600
MAX_HIT_BLOCKS = 3

_NUMBER = r"[A-Z]?\d+(?:\.\d+)*[a-z]?"
_CAPTION_RE = re.compile(
    rf"^\s*(?P<word>Table|Tab\.|Tabelle|Figure|Fig\.|Abbildung|Abb\.|Algorithm|Algorithmus)"
    rf"(?:\s+|(?<=\.))(?P<num>{_NUMBER})(?!\w)")
_STATEMENT_RE = re.compile(
    r"^\s*(?P<word>Satz|Lemma|Korollar|Folgerung|Definition|Theorem|Proposition|Corollary"
    r"|Bemerkung|Remark|Beispiel|Example|Exercise|Aufgabe|Übung)"
    r"\s+(?P<num>\d+(?:\.\d+)*)(?![\w])")
_HEADING_RE = re.compile(
    r"^\s*(?P<num>\d+(?:\.\d+){1,3})\.?\s{1,4}(?P<title>[A-ZÄÖÜ][\wÄÖÜäöüß-]+(?:\s+\S+){0,9})\s*$")
_KIND_BY_WORD = {
    "table": "table", "tab.": "table", "tabelle": "table",
    "figure": "figure", "fig.": "figure", "abbildung": "figure", "abb.": "figure",
    "algorithm": "algorithm", "algorithmus": "algorithm",
}
_CANONICAL_WORD = {"tab.": "Table", "fig.": "Figure", "abb.": "Abbildung"}
_SPACES = re.compile(r"\s+")
_TOKEN = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class Block:
    page_no: int
    block_id: str
    kind: str
    label: str
    snippet: str


def _label_line(line: str) -> tuple[str, str] | None:
    """``(kind, label)`` when ``line`` opens a block, else ``None``."""
    if (match := _CAPTION_RE.match(line)) is not None:
        word = match.group("word")
        word = _CANONICAL_WORD.get(word.lower(), word)
        return _KIND_BY_WORD[match.group("word").lower()], f"{word} {match.group('num')}"
    if (match := _STATEMENT_RE.match(line)) is not None:
        return "statement", f"{match.group('word')} {match.group('num')}"
    if len(line.strip()) <= 90 and (match := _HEADING_RE.match(line)) is not None:
        title = _SPACES.sub(" ", match.group("title")).strip()
        letters = sum(ch.isalpha() for ch in title)
        if letters >= 0.6 * len(title.replace(" ", "")):
            return "heading", f"{match.group('num')} {title[:60]}"
    return None


def parse_page_blocks(text: str, page_no: int) -> list[Block]:
    """The blocks one page's layout text opens, in reading order."""
    lines = text.replace("\f", "").splitlines()
    blocks: list[Block] = []
    index = 0
    while index < len(lines) and len(blocks) < MAX_BLOCKS_PER_PAGE:
        opened = _label_line(lines[index])
        if opened is None:
            index += 1
            continue
        kind, label = opened
        body = [lines[index]]
        follow = index + 1
        while (follow < len(lines) and len(body) < MAX_BLOCK_LINES
               and lines[follow].strip() and _label_line(lines[follow]) is None):
            body.append(lines[follow])
            follow += 1
        snippet = _SPACES.sub(" ", " ".join(body)).strip()[:MAX_SNIPPET_CHARS]
        # Zero-padded so that ordering by id is reading order (at most 40).
        blocks.append(Block(page_no, f"p{page_no}-b{len(blocks) + 1:02d}", kind, label, snippet))
        index = follow
    return blocks


def parse_document_blocks(pages: Sequence[str]) -> list[Block]:
    """Every page's blocks; ``pages[0]`` is physical page 1."""
    return [block for page_no, text in enumerate(pages, start=1)
            for block in parse_page_blocks(text, page_no)]


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _contains_run(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    width = len(needle)
    return width > 0 and any(
        list(haystack[i : i + width]) == list(needle) for i in range(len(haystack) - width + 1))


def hit_blocks(blocks: Iterable[Block], terms: Sequence[str]) -> list[dict[str, object]]:
    """The page's blocks that a query points at, strongest first, at most three.

    ``terms`` are the query's normalized content words, in order. A block
    whose label the query names ("table 5") ranks first; then blocks by how
    many query words of two or more characters they hold (a lone digit, such
    as the "0" of "0.0591", would match nearly every numeric block).
    """
    query = [_norm(term) for term in terms if term.strip()]
    wanted = {term for term in query if len(term) >= 2}
    scored: list[tuple[int, int, str, Block]] = []
    for block in blocks:
        named = _contains_run(query, _TOKEN.findall(_norm(block.label)))
        matched = len(wanted & set(_TOKEN.findall(_norm(block.snippet))))
        if named or matched:
            scored.append((-int(named), -matched, block.block_id, block))
    scored.sort()
    return [{"block_id": block.block_id, "kind": block.kind, "label": block.label}
            for _, _, _, block in scored[:MAX_HIT_BLOCKS]]

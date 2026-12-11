"""Versioned page-local chunking over offsets from the pinned tokenizer."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

CHUNK_POLICY_VERSION = 1
WINDOW = 450
STRIDE = 400
MIN_PAGE_TOKENS = 8
WHITESPACE = "collapse"


class TokenCounter(Protocol):
    def encode(self, text: str) -> tuple[list[int], list[tuple[int, int]]]: ...


@dataclass(frozen=True)
class Chunk:
    char_start: int
    char_end: int
    text: str


def collapse_page(text: str) -> str:
    return " ".join(text.split())


def chunks_in_page(text: str, counter: TokenCounter) -> Iterator[Chunk]:
    page = collapse_page(text)
    ids, offsets = counter.encode(page)
    if len(ids) < MIN_PAGE_TOKENS:
        return
    for start in range(0, len(ids), STRIDE):
        end = min(start + WINDOW, len(ids))
        char_start, char_end = offsets[start][0], offsets[end - 1][1]
        yield Chunk(char_start, char_end, page[char_start:char_end])
        if end == len(ids):
            break

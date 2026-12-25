"""Exercises in the registered PDFs, found by what they ask for.

A page counts when a verb that opens a task ("Show that", "Berechnen Sie") stands close to
a name of the topic, on a sheet or a page of exercises. The page index is asked each time
and nothing is stored. The line helps to choose; the page itself is the source.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from learning_os.domain.topic_names import names_topic
from learning_os.store.materials.search_index import GenerationError, IndexReader, open_index

#: A topic's names as `TopicNameIndex.patterns` holds them: name, whether it is too common
#: a word to stand for the topic alone, and its pattern.
Names = Sequence[tuple[str, bool, re.Pattern[str]]]

#: What a task asks for, by the words that open it.
ASKS = {
    "prove": (
        "Show that", "Prove", "Derive",
        "Zeigen Sie", "Zeige", "Beweisen Sie", "Beweise", "Leiten Sie",
    ),
    "compute": (
        "Compute the", "Compute a", "Calculate", "Determine", "Find the", "Find a", "Evaluate",
        "Berechnen Sie", "Berechne", "Bestimmen Sie", "Bestimme",
    ),
    "explain": (
        "Explain", "Describe", "Discuss", "Give an example",
        "Erklären Sie", "Erläutern Sie", "Begründen Sie", "Beschreiben Sie", "Geben Sie ein",
    ),
    "build": (
        "Implement", "Write a", "Design a", "Design an", "Construct", "Give an algorithm",
        "Implementieren Sie", "Entwerfen Sie", "Konstruieren Sie", "Schreiben Sie",
    ),
}
#: The topic is named this many words from the verb, and among this many words after it.
NEAR, OPENING = 12, 24
#: Pages of one query that are looked at, and tasks given back.
PAGES, SHOWN = 60, 6
_SHEET = re.compile(
    r"exercise|übung|uebung|blatt|homework|(?<![a-z])(?:hw|ue)\d|exam|klausur|aufgabe|problem", re.I)
_TASK_PAGE = re.compile(
    r"\b(?:Exercises?|Problems?|Ex\.|Aufgaben?|Übung(?:en|saufgaben)?|Task|Homework)(?!\w)")
_MARK = (
    r"(?:(?:Ex\.|Exercise|Problem|Aufgabe|Übung)\s*)?"
    r"(?:\d+(?:[.-]\d+)*[.:)]?\*?|\(?\b[a-z][.)]|\((?:i|v)+\)|[•∗*])")
_LABEL = re.compile(_MARK + r"\s*$")
_NEXT_TASK = re.compile(r"(?<=[.!?:)])\s+" + _MARK + r"\s+(?=[A-ZÄÖÜ])")
_SENTENCE_END = re.compile(r"[.;:!?)\]]\s*$")
_SOLUTION = re.compile(r"\b(?:Lösung|Solution)", re.I)


def _found(
    index: IndexReader, verbs: Sequence[str], names: Names
) -> Iterator[tuple[str, int, str]]:
    """Tasks as (digest, page, words from the task's label on), best page first."""
    def phrase(words: str) -> str:
        return '"' + " ".join(re.findall(r"\w+", words)) + '"'

    query = " OR ".join(
        f"NEAR({phrase(verb)} {phrase(name)}, {NEAR})"
        for verb in verbs for name, common, _ in names if not common)
    if not query:
        return
    opens = re.compile(rf"\b(?:{'|'.join(verbs)})(?!\w)")
    rows = index.connect().execute(
        "select sha256, page_no, body from material_fts where material_fts match ? "
        "order by bm25(material_fts) limit ?", (query, PAGES))
    for digest, page, body in rows:
        words = " ".join(str(body).split())
        sheet = _SHEET.search(index.docs[digest].material or "")
        if not sheet and not _TASK_PAGE.search(words):
            continue
        for verb in (re.compile(opens.pattern, re.I) if sheet else opens).finditer(words):
            before = words[max(0, verb.start() - 26):verb.start()]
            label = _LABEL.search(before)
            if not (sheet or label or _SENTENCE_END.search(before)):
                continue
            task = _NEXT_TASK.split(_SOLUTION.split(words[verb.start():verb.start() + 240])[0])[0]
            if names_topic(names, " ".join(task.split()[:OPENING])):
                yield digest, page, f"{label[0].strip()} {task}" if label else task
                break


def page_tasks(repo_root: Path, names: Names) -> list[dict[str, object]] | None:
    """Up to two tasks of each kind for the topic that goes by *names*; None without an index."""
    out: list[dict[str, object]] = []
    second: list[dict[str, object]] = []
    seen: set[str] = set()
    try:
        index = open_index(repo_root)
    except GenerationError:
        return None
    try:
        for asks, verbs in ASKS.items():
            into = [out, second]
            for digest, page, task in _found(index, verbs, names):
                material = index.docs[digest].material or ""
                words = re.sub(r"\W+", "", task).casefold()[8:60]
                if words not in seen and _unchanged(repo_root, index, material, digest):
                    seen.add(words)
                    into.pop(0).append({
                        "asks": asks, "task": task, "material": material, "page": page,
                        "handle": f"{digest[:12]}:{page}"})
                    if not into:
                        break
    finally:
        index.close()
    return sorted((out + second)[:SHOWN], key=lambda row: list(ASKS).index(str(row["asks"])))


def _unchanged(repo_root: Path, index: IndexReader, material: str, digest: str) -> bool:
    """Whether the file still is the one that was indexed."""
    known = index.files.get(material)
    try:
        now = (repo_root.parent / "materials" / material).lstat()
    except OSError:
        return False
    return known is not None and known.sha256 == digest and (
        known.size, known.mtime_ns, known.ctime_ns) == (now.st_size, now.st_mtime_ns, now.st_ctime_ns)

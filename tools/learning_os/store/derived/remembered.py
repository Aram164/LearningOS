"""Many small answers in one file, each under the content it was worked out from.

``engine.py`` keeps one blob per answer, which suits a few large ones. This is
its small sibling, for the thousands of tiny questions behind one save: does
this record satisfy its schema, what does this file parse to, which materials
does this note name. Each costs a fraction of a millisecond to look up and
together they cost seconds to work out again.

The rule is the engine's rule. An answer is reused only when the content it was
worked out from, the code that worked it out and the runtime are the same.
An entry can therefore be missing, never out of date, and nothing has to know
which change touches which question. A missing, damaged or foreign file is an
empty memory; ``LOS_NO_CACHE=1`` neither reads nor writes.

Only good news belongs here: a passed check, a parsed file. Whatever fails is
worked out again each time, so its message is always the fresh one.

Looking up never writes. A command that writes anyway calls :func:`keep` when
its work is done. Deleting ``generated/derived-state/`` resets everything.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path

from learning_os.domain.failures import TransactionFailure
from learning_os.store.derived.cache_registry import register_cache_clear as _register_cache_clear
from learning_os.store.derived.code_files import (
    digest_code_behind,
    digest_executing_code_tree,
    runtime_digest,
    validator_runtime_digest,
)
from learning_os.store.derived.store import derived_dir, write_derived_file

_FORMAT = "1"
_MAX_IN_MEMORY_ANSWERS = 4096


def content_key(*parts: str) -> str:
    """The key of one question: everything its answer depends on, in order."""
    digest = hashlib.sha256()
    for part in parts:
        raw = part.encode("utf-8", "surrogatepass")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def survives_json(value: object) -> bool:
    """Whether ``value`` comes back from JSON exactly as it went in."""
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(survives_json(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and survives_json(item) for key, item in value.items())
    return False


class Remembered:
    """The answers to one kind of question."""

    def __init__(self, name: str, pin: str | None = None) -> None:
        self._name = name
        self._pin: str | None = pin
        self._answers: OrderedDict[str, str] = OrderedDict()
        self._used: set[str] = set()
        #: What each repository's file is known to hold; also "already read".
        self._on_disk: dict[Path, set[str]] = {}

    def _ensure_pin(self, root: Path | None) -> str:
        if self._pin is None:
            self._pin = _pin(self._name, root)
        return self._pin

    def _trim(self) -> None:
        while len(self._answers) > _MAX_IN_MEMORY_ANSWERS:
            evicted, _ = self._answers.popitem(last=False)
            self._used.discard(evicted)

    def knows(self, key: str) -> bool:
        """Whether this question was answered before."""
        if key not in self._answers:
            return False
        self._answers.move_to_end(key)
        self._used.add(key)
        return True

    def get(self, key: str) -> object | None:
        """The answer, a fresh copy each time, or None when it is not known."""
        return json.loads(self._answers[key]) if self.knows(key) else None

    def put(self, key: str, answer: object) -> None:
        """Remember ``answer``, unless JSON would change it."""
        if survives_json(answer):
            self._answers[key] = json.dumps(answer, separators=(",", ":"), ensure_ascii=False)
            self._answers.move_to_end(key)
            self._used.add(key)
            self._trim()

    def used(self) -> dict[str, str]:
        """Every answer this command asked for, as it is stored."""
        return {key: self._answers[key] for key in self._used if key in self._answers}

    def add(self, answers: Mapping[str, str]) -> None:
        """Count ``answers``, from another process's :meth:`used`, as used here too."""
        self._answers.update(answers)
        self._used.update(answers)
        self._trim()

    def read(self, root: Path) -> None:
        """Take in what an earlier command kept under ``root``, once."""
        if root in self._on_disk:
            return
        self._on_disk[root] = set()
        path = _file(root, self._name)
        try:
            st = os.lstat(path)
        except OSError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        try:
            head, _, body = path.read_bytes().decode("utf-8").partition("\n")
        except (OSError, UnicodeError):
            return
        if head != self._head(body, root):
            return
        answers = dict(line.split("\t", 1) for line in body.split("\n"))
        for k, v in answers.items():
            self._answers[k] = v
            self._answers.move_to_end(k)
        self._trim()
        self._on_disk[root] = set(answers)

    def keep(self, root: Path) -> None:
        """Write what this command used, when the file lacks some of it."""
        used = self.used()
        if used.keys() <= self._on_disk.get(root, set()):
            return
        # JSON spells a line break or a tab inside a string as an escape, so
        # one line is one answer and the first tab ends its key.
        body = "\n".join(f"{key}\t{answer}" for key, answer in sorted(used.items()))
        try:
            write_derived_file(root, _file(root, self._name).name,
                               f"{self._head(body, root)}\n{body}".encode())
        except (OSError, TransactionFailure, UnicodeError):
            return  # Only speed is lost.
        self._on_disk[root] = set(used)

    def _head(self, body: str, root: Path | None = None) -> str:
        pin = self._ensure_pin(root)
        return ("GENERATED by learning_os.store.derived.remembered, safe to delete "
                f"{pin} {hashlib.sha256(body.encode()).hexdigest()}")


def _file(root: Path, name: str) -> Path:
    return derived_dir(root) / f"{name}.memory"


#: One memory per kind of question and process. The key is the content, so a
#: staged copy of the repository shares what the real one already answered.
_OPEN: OrderedDict[str, Remembered] = OrderedDict()
_MAX_OPEN_MEMORIES = 64


def clear_in_memory() -> None:
    """Drop in-memory remembered tables (used on LOS_NO_CACHE=1 inside workers)."""
    _OPEN.clear()


_register_cache_clear("remembered", clear_in_memory)


#: The program file each kind of question is answered by. An answer outlives a
#: change to any file that neither this one nor anything it imports is.
_ANSWERED_BY = {
    "clean-receipts": ("derive/validation/core.py",),
    "ledger-text": ("derive/semantics/lineage.py",),
    "passage-terms": ("derive/retention.py",),
    "note-leads": ("derive/projection/projection/records_knowledge.py",),
    "material-names": ("derive/validation/materials.py",),
    "parsed-yaml": ("store/loading/yamlio.py",),
    "satisfied": ("store/contracts/by_parts.py", "store/contracts/json_schema.py"),
    "satisfied-view": ("store/contracts/by_parts.py", "store/contracts/json_schema.py"),
}
#: The memory of which program files those are, worked out once per program.
_PROGRAM = "program"


def _pin(name: str, root: Path | None) -> str:
    runtime = content_key(_FORMAT, runtime_digest(), validator_runtime_digest())
    if name == _PROGRAM:
        return content_key(runtime, digest_executing_code_tree())
    program = remembered(_PROGRAM, root)
    behind = program.get(name)
    if not isinstance(behind, str):
        behind = digest_code_behind(_ANSWERED_BY[name])
        program.put(name, behind)
    return content_key(runtime, name, behind)


def remembered(name: str, root: Path | None = None) -> Remembered:
    """The memory for one kind of question, with what ``root`` has kept."""
    if os.environ.get("LOS_NO_CACHE") == "1":
        return Remembered(name, "off")
    memory = _OPEN.get(name)
    if memory is None:
        memory = _OPEN[name] = Remembered(name, None)
        while len(_OPEN) > _MAX_OPEN_MEMORIES:
            _OPEN.popitem(last=False)
    else:
        _OPEN.move_to_end(name)
    if root is not None:
        memory.read(root)
    return memory


def used() -> dict[str, dict[str, str]]:
    """What this command has asked for so far, by kind of question."""
    return {name: memory.used() for name, memory in _OPEN.items()}


def add(root: Path, answers: Mapping[str, Mapping[str, str]]) -> None:
    """Take in what a child of this command used, or :func:`keep` would forget it."""
    for name, found in answers.items():
        remembered(name, root).add(found)


def keep(root: Path) -> None:
    """Write down what this command learned. Called once, when its work is done."""
    if os.environ.get("LOS_NO_CACHE") == "1":
        return
    # Snapshot values because keep() may lazily resolve _PROGRAM via remembered().
    for memory in list(_OPEN.values()):
        memory.keep(root)
    program = _OPEN.get(_PROGRAM)
    if program is not None:
        program.keep(root)

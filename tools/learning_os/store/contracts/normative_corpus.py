"""The bindingness and supersession index over the normative corpus.

CRITIQUE-POINTS §3 diagnosed the failure precisely: the rules do not
contradict each other, but nothing says which of them are rules. The prose
under ``system/`` carries contracts, adapters, procedures, reasoning, frozen
history and dated reviews in one undifferentiated pile, so every agent reads a
different subset and returns a different picture. ``summary()`` reports how
much there is; no count is written down here, because a written count drifts.

``system/contracts/normative-corpus.yaml`` is that missing statement. This
module makes it executable, which is the whole difference between an index and
a promise: an index nobody checks drifts exactly the way the corpus did.

What is enforced, and why each check exists
-------------------------------------------
``MISSING``      a ``system/*.md`` / ``system/adr/*.md`` file nobody indexed.
                 Without this the corpus can grow silently again, which is how
                 it reached 7,800 lines in the first place.
``ORPHAN``       an index entry naming a file that does not exist.
``DUPLICATE``    one path indexed twice, so two rows could disagree.
``EDGE``         a supersession edge to a path outside the index; the retired
                 document would keep reading as current.
``CYCLE``        A supersedes B supersedes A — no resolvable current rule.
``STATUS``       a document retired by an edge but still marked ``current``,
                 or marked ``superseded`` with nothing retiring it.
``AUTHORITY``    a retired or frozen document still marked ``binding``.
``NO-NOTICE``    the audit CP §3 said the review owed: a retired document that
                 does not say so in its own text. ADR-010 and ADR-012 carry
                 such a notice; whether every retired document did was
                 unmeasured. It is measured here, on every run, because an
                 agent that opens the file directly never sees this index.
``ENTRYPOINT``   the declared entry point missing, retired, or non-binding.
``ORDER``        an entry indexed out of the order its own path declares. ADR
                 numbers and trailing ISO dates are ordinals the filename
                 already carries; when the index contradicts one, the reader
                 loses the only affordance a flat list of forty documents has.
                 Prose whose path declares no ordinal keeps its authored
                 reading order, which is the point of the section comments.

Edge direction follows the repository's own convention for canonical notes
(ARCHITECTURE, note identity): the forward edge is authored on the successor
and the reverse link is derived, never stored.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from learning_os.store.loading.yamlio import safe_load

CORPUS_RELATIVE = "system/contracts/normative-corpus.yaml"
SCHEMA_RELATIVE = "system/contracts/normative-corpus.schema.json"

#: The globs that define the corpus. A document under ``system/`` outside these
#: is not normative prose (schemas, templates, contracts).
#:
#: Operator skills joined the corpus after the 2026-09-05 audit (F14). They are
#: runbooks an operator follows instead of the spine, and being unclassified is
#: exactly how one came to call a non-entrypoint "the operating contract",
#: demand a warning gate the contract does not set, and drop the qualification
#: on which units owe a study map. Covering only the top-level documents left
#: the drift where nothing was looking.
CORPUS_GLOBS = ("AGENTS.md", "README.md", "system/*.md", "system/adr/*.md", "system/skills/*/SKILL.md", "system/procedures/*.md",
                "system/developer/*.md", "system/developer/components/*.md")

RETIRED_STATUSES = frozenset({"superseded", "frozen"})


class NormativeCorpusError(ValueError):
    """The index itself cannot be read."""


@dataclass(frozen=True)
class Document:
    path: str
    doc_class: str
    status: str
    authority: str
    owner: str
    summary: str
    audience: str
    supersedes: tuple[str, ...] = ()
    amends: tuple[str, ...] = ()
    applies_to: tuple[str, ...] | None = None


@dataclass
class Corpus:
    corpus_version: int
    entrypoint: str
    documents: tuple[Document, ...]
    developer_entrypoint: str

    #: Derived, never stored — see the module docstring.
    superseded_by: dict[str, tuple[str, ...]] = field(default_factory=dict)
    amended_by: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def by_path(self) -> dict[str, Document]:
        return {doc.path: doc for doc in self.documents}

    def retired_by(self, path: str) -> tuple[str, ...]:
        """Every document that retires ``path``, wholly or in part."""
        return self.superseded_by.get(path, ()) + self.amended_by.get(path, ())


@dataclass(frozen=True)
class CorpusIssue:
    code: str
    message: str
    path: str = ""

    def __str__(self) -> str:
        location = f" [{self.path}]" if self.path else ""
        return f"NORMATIVE-CORPUS-{self.code}: {self.message}{location}"


def load(root: Path) -> Corpus:
    """Read and schema-validate the index. Raises rather than guessing.

    Four checks of one validation ask for it, so equal text is parsed once.
    Callers read the result and never change it.
    """
    corpus_path = root / CORPUS_RELATIVE
    if not corpus_path.is_file():
        raise NormativeCorpusError(
            f"no {CORPUS_RELATIVE} — nothing declares which documents under "
            "system/ bind and which are retired"
        )
    try:
        text = corpus_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise NormativeCorpusError(f"cannot read {CORPUS_RELATIVE}: {exc}") from exc
    schema_path = root / SCHEMA_RELATIVE
    try:
        schema = schema_path.read_text(encoding="utf-8") if schema_path.is_file() else None
    except OSError as exc:
        raise NormativeCorpusError(f"cannot read {SCHEMA_RELATIVE}: {exc}") from exc
    return _parsed(text, schema)


@lru_cache(maxsize=2)
def _parsed(text: str, schema: str | None) -> Corpus:
    try:
        raw = safe_load(text)
    except yaml.YAMLError as exc:
        raise NormativeCorpusError(f"cannot read {CORPUS_RELATIVE}: {exc}") from exc
    if not isinstance(raw, dict):
        raise NormativeCorpusError(f"{CORPUS_RELATIVE} is not a mapping")

    _schema_check(schema, raw)

    documents = tuple(
        Document(
            path=str(entry["path"]),
            doc_class=str(entry["class"]),
            status=str(entry["status"]),
            authority=str(entry["authority"]),
            owner=str(entry["owner"]),
            summary=str(entry["summary"]).strip(),
            audience=str(entry["audience"]),
            supersedes=tuple(entry.get("supersedes") or ()),
            amends=tuple(entry.get("amends") or ()),
            applies_to=tuple(entry["applies_to"]) if "applies_to" in entry else None,
        )
        for entry in raw.get("documents") or ()
    )
    corpus_version = raw.get("corpus_version")
    if isinstance(corpus_version, bool) or not isinstance(corpus_version, int):
        raise NormativeCorpusError(f"{CORPUS_RELATIVE}: corpus_version must be an integer")
    corpus = Corpus(
        corpus_version=corpus_version,
        entrypoint=str(raw["entrypoint"]),
        documents=documents,
        developer_entrypoint=str(raw["developer_entrypoint"]),
    )
    corpus.superseded_by = _reverse(documents, "supersedes")
    corpus.amended_by = _reverse(documents, "amends")
    return corpus


def _schema_check(schema_text: str | None, raw: dict) -> None:
    """Validate against the sibling schema. A missing schema is a closed door.

    The schema lives beside the index under ``system/contracts/`` rather than
    in ``system/schema/`` on purpose: the data contract fingerprints
    ``system/schema/*.schema.json`` and would read a prose-governing schema as
    a change to the stored record format.
    """
    if schema_text is None:
        raise NormativeCorpusError(
            f"missing {SCHEMA_RELATIVE} — the index has no declared shape"
        )
    try:
        schema = json.loads(schema_text)
    except json.JSONDecodeError as exc:
        raise NormativeCorpusError(f"cannot read {SCHEMA_RELATIVE}: {exc}") from exc

    errors = sorted(
        Draft202012Validator(schema).iter_errors(raw),
        key=lambda error: [str(part) for part in error.absolute_path],
    )
    if not errors:
        return
    details = [
        f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in errors[:8]
    ]
    raise NormativeCorpusError(
        f"{CORPUS_RELATIVE} contract violation: {'; '.join(details)}")


def _reverse(documents: tuple[Document, ...], edge: str) -> dict[str, tuple[str, ...]]:
    reverse: dict[str, list[str]] = {}
    for doc in documents:
        for target in getattr(doc, edge):
            reverse.setdefault(target, []).append(doc.path)
    return {target: tuple(sorted(sources)) for target, sources in reverse.items()}


def corpus_files(root: Path) -> list[str]:
    """Every file the index must account for, repository-relative and sorted."""
    found: set[str] = set()
    for glob in CORPUS_GLOBS:
        for path in root.glob(glob):
            if path.is_file():
                found.add(path.relative_to(root).as_posix())
    return sorted(found)


def _mentions(root: Path, path: str, others: tuple[str, ...]) -> list[str]:
    """Which of ``others`` the text of ``path`` names. Stem match, case-blind.

    An ADR names its successor as "ADR-013", never by full path, so the stem's
    identifying prefix is what a notice actually contains.
    """
    try:
        text = (root / path).read_text(encoding="utf-8")
    except OSError:
        return []
    unnamed = []
    for other in others:
        stem = Path(other).stem
        adr = re.match(r"^(ADR-\d+)", stem)
        needle = adr.group(1) if adr else stem
        if needle.lower() not in text.lower():
            unnamed.append(other)
    return unnamed


def check(root: Path) -> list[CorpusIssue]:
    """Every way the index and the corpus can disagree. Empty list = agreed.

    A repository with no normative prose at all has no corpus to govern, and
    the check does not apply. That is a synthetic fixture — the mini-repos the
    test suite and `module.plan.import --check` build to validate a proposed
    change in isolation — never the system:
    `test_every_system_document_on_disk_is_classified` pins that the real
    repository is not silently in the empty state, and `summary()` is where
    its size is read from rather than declared.
    """
    if not corpus_files(root):
        return []
    try:
        corpus = load(root)
    except NormativeCorpusError as exc:
        return [CorpusIssue("UNREADABLE", str(exc), CORPUS_RELATIVE)]

    issues: list[CorpusIssue] = []
    indexed = [doc.path for doc in corpus.documents]
    by_path = corpus.by_path()

    for path in sorted({p for p in indexed if indexed.count(p) > 1}):
        issues.append(CorpusIssue(
            "DUPLICATE",
            f"'{path}' is indexed {indexed.count(path)} times; two rows can "
            "disagree about what binds",
            CORPUS_RELATIVE,
        ))

    on_disk = corpus_files(root)
    for path in on_disk:
        if path not in by_path:
            issues.append(CorpusIssue(
                "MISSING",
                "normative prose that nothing classifies — add it to "
                f"{CORPUS_RELATIVE} with its class, status, authority and owner",
                path,
            ))
    for path in indexed:
        if path not in set(on_disk):
            issues.append(CorpusIssue(
                "ORPHAN",
                f"indexed but not on disk: '{path}'",
                CORPUS_RELATIVE,
            ))

    for doc in corpus.documents:
        for edge_name, targets in (("supersedes", doc.supersedes), ("amends", doc.amends)):
            for target in targets:
                if target not in by_path:
                    issues.append(CorpusIssue(
                        "EDGE",
                        f"{edge_name} '{target}', which is not indexed; the "
                        "retired document would keep reading as current",
                        doc.path,
                    ))
                elif target == doc.path:
                    issues.append(CorpusIssue(
                        "CYCLE", f"{edge_name} itself", doc.path))

    issues.extend(_cycles(corpus))
    issues.extend(_order(corpus))

    for doc in corpus.documents:
        retired_by = corpus.superseded_by.get(doc.path, ())
        if retired_by and doc.status == "current":
            issues.append(CorpusIssue(
                "STATUS",
                f"retired whole by {', '.join(retired_by)} but still marked "
                "'current'",
                doc.path,
            ))
        if doc.status == "superseded" and not retired_by:
            issues.append(CorpusIssue(
                "STATUS",
                "marked 'superseded' but no indexed document supersedes it; "
                "name the successor's `supersedes:` edge",
                doc.path,
            ))
        if doc.status in RETIRED_STATUSES and doc.authority == "binding":
            issues.append(CorpusIssue(
                "AUTHORITY",
                f"status '{doc.status}' cannot carry authority 'binding' — a "
                "retired document is never a current rule",
                doc.path,
            ))

        # The audit CP §3 said the review owed. An agent that opens a document
        # directly never sees this index, so the notice has to be in the text.
        retiring = corpus.retired_by(doc.path)
        if retiring:
            unnamed = _mentions(root, doc.path, retiring)
            if unnamed:
                issues.append(CorpusIssue(
                    "NO-NOTICE",
                    "retired by " + ", ".join(unnamed) + " but its own text "
                    "never names it; a reader who opens this file directly "
                    "reads a retired rule as current",
                    doc.path,
                ))

    for audience, declared in (("operator", corpus.entrypoint),
                               ("developer", corpus.developer_entrypoint)):
        entry = by_path.get(declared)
        if entry is None:
            issues.append(CorpusIssue(
                "ENTRYPOINT", f"declared {audience} entry point '{declared}' is not indexed",
                CORPUS_RELATIVE))
            continue
        if entry.status != "current":
            issues.append(CorpusIssue(
                "ENTRYPOINT", f"{audience} entry point is '{entry.status}', not 'current'",
                entry.path))
        if entry.authority != "binding":
            issues.append(CorpusIssue(
                "ENTRYPOINT", f"{audience} entry point has authority '{entry.authority}'; "
                "the entry document must bind", entry.path))
        if entry.audience not in {audience, "both"}:
            issues.append(CorpusIssue(
                "ENTRYPOINT", f"{audience} entry point has incompatible audience "
                f"'{entry.audience}'", entry.path))

    return issues


#: A filename that carries its own ordinal — an ADR number, or the ISO date a
#: dated review is named for. Where one exists the index may not contradict it;
#: where none does, the authored reading order stands untouched.
_ADR_ORDINAL = re.compile(r"^ADR-(\d+)")
_DATE_ORDINAL = re.compile(r"(\d{4}-\d{2}-\d{2})$")


def _ordinal(path: str) -> tuple[str, object] | None:
    """The family and ordinal ``path`` declares, or None if it declares none."""
    stem = Path(path).stem
    adr = _ADR_ORDINAL.match(stem)
    if adr:
        return ("adr", int(adr.group(1)))
    dated = _DATE_ORDINAL.search(stem)
    if dated:
        return ("dated", dated.group(1))
    return None


def _order(corpus: Corpus) -> list[CorpusIssue]:
    """Within each family, the index must not contradict the declared ordinal.

    Families are compared as independent subsequences, so a numbered ADR and a
    dated review never constrain each other, and prose that declares no ordinal
    — the binding spine, in the reading order somebody chose — constrains
    nothing at all. Sorting the whole list instead would be simpler and wrong:
    it would put PHILOSOPHY before OPERATOR and call that an improvement.

    A displaced entry is reported once. The last in-order entry stays the
    comparison point, so one document in the wrong place does not cascade into
    an error for every document after it.
    """
    issues: list[CorpusIssue] = []
    previous: dict[str, tuple[object, str]] = {}
    for doc in corpus.documents:
        declared = _ordinal(doc.path)
        if declared is None:
            continue
        family, ordinal = declared
        prior = previous.get(family)
        if prior is not None and ordinal < prior[0]:
            issues.append(CorpusIssue(
                "ORDER",
                f"indexed after '{prior[1]}', which its own filename orders it "
                "before; reading order is the only affordance a flat index of "
                "this length has",
                doc.path,
            ))
            continue
        previous[family] = (ordinal, doc.path)
    return issues


def _cycles(corpus: Corpus) -> list[CorpusIssue]:
    """Depth-first search over both edge kinds; report each cycle once."""
    graph: dict[str, list[str]] = {}
    for doc in corpus.documents:
        graph[doc.path] = sorted(set(doc.supersedes) | set(doc.amends))

    issues: list[CorpusIssue] = []
    seen: set[str] = set()
    reported: set[frozenset[str]] = set()

    def walk(node: str, stack: list[str]) -> None:
        if node in stack:
            cycle = stack[stack.index(node):] + [node]
            key = frozenset(cycle)
            if key not in reported:
                reported.add(key)
                issues.append(CorpusIssue(
                    "CYCLE",
                    "supersession cycle " + " → ".join(cycle) +
                    "; no rule in it can be resolved as current",
                    cycle[0],
                ))
            return
        if node in seen:
            return
        seen.add(node)
        for nxt in graph.get(node, ()):
            walk(nxt, stack + [node])

    for path in sorted(graph):
        walk(path, [])
    return issues


def summary(root: Path) -> dict[str, int]:
    """Counts for a release report. Never used to decide anything."""
    corpus = load(root)
    counts: dict[str, int] = {"documents": len(corpus.documents)}
    for doc in corpus.documents:
        counts[f"authority:{doc.authority}"] = counts.get(f"authority:{doc.authority}", 0) + 1
        counts[f"status:{doc.status}"] = counts.get(f"status:{doc.status}", 0) + 1
    return counts

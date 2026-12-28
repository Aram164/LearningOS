"""Finite retrieval oracle. All authority is supplied as synthetic relations.

No production imports. Byte proofs, extracted pages and lexical/section scores
are inputs. This module models their admissibility and composition.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, fields, is_dataclass, replace
from enum import IntEnum
from hashlib import sha256
from json import dumps
from math import log1p
from pathlib import PurePosixPath
from statistics import median


def digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Partition:
    repository: str
    store: str
    profile: str
    study: bool


@dataclass(frozen=True)
class Authorization:
    partition: Partition
    actor: str
    ingress: str
    epoch: int
    operation: str = "material.search"
    allowed: bool = True


@dataclass(frozen=True, order=True)
class File:
    # Normalized path including its authorized root, e.g. materials/book.pdf.
    path: str
    sha: str


@dataclass(frozen=True)
class Source:
    id: str
    paths: frozenset[str]


@dataclass(frozen=True)
class Route:
    id: str
    owner: str
    module: str
    source: str
    members: tuple[File, ...]

    @property
    def token(self) -> tuple:
        # Abstract equality of typed tokens, including URI ordering for aggregates.
        if len(self.members) == 1:
            return ("file", self.members[0].sha)
        if self.members:
            return ("aggregate", self.members)
        return ("description", self.id)


@dataclass(frozen=True)
class Evidence:
    route: str
    file: File
    start: int = 1
    end: int = 1
    anchor: str = "excerpt"
    policy: str = "extract-v1"
    indexed_pdf: bool = True


@dataclass(frozen=True)
class Assessment:
    route: str
    source: str
    citations: tuple[Evidence, ...]


@dataclass(frozen=True)
class Approval:
    id: str
    revision: str
    owner: str
    basis: tuple[tuple[str, tuple], ...]
    deep: tuple[Assessment, ...]
    comparisons: tuple[tuple[Evidence, Evidence], ...] = ()
    absence_bounds: tuple[Evidence, ...] = ()
    analysis_refs: tuple[tuple[str, str, Evidence], ...] = ()

    @property
    def obligations(self) -> tuple[Evidence, ...]:
        """Approval alone supplies ordered occurrences, including duplicates."""
        return (tuple(e for row in self.deep for e in row.citations)
                + tuple(e for pair in self.comparisons for e in pair)
                + self.absence_bounds
                + tuple(e for _, _, e in self.analysis_refs))


@dataclass(frozen=True)
class Record:
    id: str
    revision: str
    text: str
    concepts: tuple[str, ...] = ()
    evidence: Evidence | None = None
    private: Partition | None = None
    superseded_by: str | None = None


@dataclass(frozen=True)
class Generation:
    instance: str
    text: str
    inventory: str
    policy: str = "pages-v1"


@dataclass(frozen=True)
class Doc:
    sha: str
    index_path: str
    pages: int = 1


@dataclass(frozen=True)
class World:
    repository: str
    locations: tuple[File, ...] = ()
    sources: tuple[Source, ...] = ()
    routes: tuple[Route, ...] = ()
    approvals: tuple[Approval, ...] = ()
    notes: tuple[Record, ...] = ()
    cards: tuple[Record, ...] = ()
    concepts: tuple[tuple[str, str], ...] = ()
    generation: Generation | None = None
    docs: tuple[Doc, ...] = ()
    roots: frozenset[str] = frozenset({"materials", "other"})
    cards_available: bool = True
    lexical_policy: str = "lex-v1"
    dense_policy: str = "dense-v1"
    evidence_policy: str = "extract-v1"


@dataclass(frozen=True)
class Scope:
    material: str | None = None
    source: str | None = None
    unit: str | None = None
    module: str | None = None
    paths: frozenset[str] | None = None
    preferred: str | None = None

    @property
    def restricted(self) -> bool:
        return any(v is not None for v in (self.material, self.source, self.unit,
                                            self.module, self.paths))


def source_paths(world: World, source: str) -> frozenset[str]:
    return next((row.paths for row in world.sources if row.id == source), frozenset())


def physical_member(world: World, scope: Scope, file: File) -> bool:
    return (
        (scope.material is None or file.path == scope.material)
        and (scope.paths is None or file.path in scope.paths)
        and (scope.source is None or file.path in source_paths(world, scope.source))
        and (
            (scope.unit is None and scope.module is None)
            or any(file in route.members and file.path in source_paths(world, route.source)
                   and (scope.unit is None or route.owner == scope.unit)
                   and (scope.module is None or route.module == scope.module)
                   for route in world.routes)
        )
    )


def observed_files(world: World) -> frozenset[File]:
    return frozenset(f for f in world.locations if f.path.split("/")[0] in world.roots)


def library(world: World) -> dict[str, tuple[File, ...]]:
    return {
        doc.sha: aliases
        for doc in world.docs if world.generation is not None
        if (aliases := tuple(sorted(f for f in observed_files(world) if f.sha == doc.sha)))
    }


UNRESTRICTED = Scope()


def select_locations(world: World, scope: Scope = UNRESTRICTED) -> dict[str, File]:
    selected = {}
    docs = {doc.sha: doc for doc in world.docs}
    for sha, aliases in library(world).items():
        by_path = {f.path: f for f in aliases if physical_member(world, scope, f)}
        if by_path:
            order = (scope.material, scope.preferred, docs[sha].index_path, min(by_path))
            selected[sha] = next(by_path[path] for path in order if path in by_path)
    return selected


def dossier_status(world: World, approval: Approval) -> str:
    routes = {route.id: route for route in world.routes if route.owner == approval.owner}
    basis = dict(approval.basis)
    live = observed_files(world)
    if (len(basis) != len(approval.basis) or not approval.deep
            or len({row.route for row in approval.deep}) != len(approval.deep)
            or any(not row.citations or row.route not in basis
                   or any(e.route != row.route for e in row.citations)
                   for row in approval.deep)):
        return "malformed"
    if basis != {rid: route.token for rid, route in routes.items()} or any(
        file not in live or file.path not in source_paths(world, route.source)
        for route in routes.values() for file in route.members
    ):
        return "stale-basis"
    if any(routes[row.route].source != row.source for row in approval.deep):
        return "malformed"
    for e in approval.obligations:
        route = routes.get(e.route)
        if (route is None or e.file not in route.members
                or e.policy != world.evidence_policy or not e.anchor or not 1 <= e.start <= e.end):
            return "unresolved"
    if any(not any(n.id == note and n.revision == revision and not n.superseded_by
                   and n.evidence == e for n in world.notes)
           for note, revision, e in approval.analysis_refs):
        return "stale-reference"
    required = [e for e in approval.obligations if e.indexed_pdf]
    if not required or not all(
        any(doc.sha == e.file.sha and e.end <= doc.pages for doc in world.docs)
        and e.file.sha in library(world) for e in required
    ):
        return "unavailable"
    return "current"


@dataclass(frozen=True)
class Member:
    kind: str
    id: str
    revision: str
    required: frozenset[str]
    representation: tuple
    private: Partition | None = None


def ordered_members(rows: list[Member]) -> tuple[Member, ...]:
    order = {"note": 0, "dossier": 1, "card": 2}
    return tuple(sorted(rows, key=lambda row: (order[row.kind], row.id)))


def population(world: World, auth: Authorization, *, memory: bool = False) -> tuple[Member, ...]:
    if not authorized(world, auth) or (memory and not auth.partition.study):
        raise ValueError("refused")
    rows = []
    docs = {doc.sha: doc for doc in world.docs}
    labels = dict(world.concepts)
    preferred = select_locations(world)
    cards = [c for c in world.cards if c.private == auth.partition and not c.superseded_by
             and c.evidence and c.evidence.file.sha in preferred
             and 1 <= c.evidence.start <= c.evidence.end <= docs[c.evidence.file.sha].pages
             ] if auth.partition.study and world.cards_available else []
    card_handles = Counter(c.id for c in cards)
    records = cards if memory else [*world.notes, *cards]
    for record in records:
        if record.superseded_by or (record.private and card_handles[record.id] != 1):
            continue
        evidence = record.evidence
        sha = evidence.file.sha if evidence else None
        if evidence and (sha not in preferred or not 1 <= evidence.start <= evidence.end <= docs[sha].pages):
            continue
        stem = PurePosixPath(preferred[sha].path).stem if record.private and sha else ""
        rows.append(Member(
            "card" if record.private else "note", record.id, record.revision,
            frozenset({sha}) if sha else frozenset(),
            (record.text, tuple((c, labels.get(c)) for c in record.concepts), stem, evidence),
            record.private,
        ))
    if not memory:
        for approval in world.approvals:
            if dossier_status(world, approval) == "current":
                rows.append(Member(
                    "dossier", approval.id, approval.revision,
                    frozenset(e.file.sha for e in approval.obligations if e.indexed_pdf),
                    (approval.deep, approval.comparisons, approval.absence_bounds, approval.analysis_refs),
                ))
    return ordered_members(rows)


def authorized(world: World, auth: Authorization) -> bool:
    return (auth.allowed and auth.partition.repository == world.repository
            and auth.operation == "material.search")


def returnable(world: World, scope: Scope, rows: tuple[Member, ...]) -> frozenset[str]:
    if not scope.restricted:
        return frozenset(row.id for row in rows)
    shas = select_locations(world, scope).keys()
    approvals = {approval.id: approval for approval in world.approvals}
    result = set()
    for row in rows:
        if not row.required or not row.required <= shas:
            continue
        if row.kind == "dossier":
            approval = approvals[row.id]
            if ((scope.unit is None and scope.source is None)
                    or (scope.unit is not None and approval.owner != scope.unit)
                    or (scope.source is not None and {d.source for d in approval.deep} != {scope.source})
                    or any(not physical_member(world, scope, e.file)
                           for e in approval.obligations if e.indexed_pdf)):
                continue
        result.add(row.id)
    return frozenset(result)


@dataclass(frozen=True)
class Score:
    lexical: float = 0
    sections: tuple[float, ...] = (0,)
    coverage: float = 1
    max_idf: float = 4
    background_hits: int = 0
    lexical_section: int = 0


def statistics(rows: tuple[Member, ...]) -> tuple:
    tokens = [set(row.representation[0].lower().split()) for row in rows if row.kind != "dossier"]
    return len(rows), tuple(sorted(Counter(word for fields in tokens for word in fields).items()))


def rank(rows, eligible, scores, *, hybrid=True, study=False, memory=False, limit=4):
    """Deterministic score fixture, with channel selection and gates after population scoring."""
    if not rows:
        return (), (), 0
    ids = tuple(row.id for row in rows)
    fixtures = {key: scores.get(key, Score()) for key in ids}
    maxima = {key: max(value.sections) for key, value in fixtures.items()}
    center = median(maxima.values())
    mad = median(abs(value - center) for value in maxima.values()) * 1.4826
    raw = {}
    for key, score in fixtures.items():
        z = (maxima[key] - center) / max(1e-4, mad) if hybrid else 0
        lexical = log1p(score.lexical) * (0.5 + 0.5 * score.coverage)
        fused = z + 1.2 * lexical if score.max_idf >= 4 or score.background_hits else z
        section = score.lexical_section if score.lexical > 0 else (
            score.sections.index(maxima[key]) if hybrid else 0
        )
        raw[key] = (fused if hybrid else score.lexical, z, section)
    lex = sorted((key for key in ids if key in eligible and fixtures[key].lexical > 0),
                 key=lambda key: -fixtures[key].lexical)
    semantic = sorted((key for key in ids if key in eligible), key=lambda key: -raw[key][1])
    if not hybrid:
        selected = lex
    elif memory:
        selected = semantic
    else:
        selected = dict.fromkeys(lex[:6] + semantic[:6])

    def passes(key):
        value = raw[key][0]
        if memory and hybrid:
            cos, score = maxima[key], fixtures[key]
            return ((value >= 4 and (cos >= .835 or (score.coverage >= .5 and score.max_idf >= 5)))
                    or (value >= 3 and cos >= .8425))
        if not hybrid:
            score = fixtures[key]
            return value >= 4 and (score.coverage >= (.3 if study else .4) or score.max_idf >= 6.5)
        return value >= (4.8 if study else 4.4)

    accepted = sorted((key for key in selected if passes(key)), key=lambda key: (-raw[key][0], key))
    total = len(accepted)
    if accepted and hybrid and not memory:
        accepted = [key for key in accepted if raw[key][0] >= raw[accepted[0]][0] - .8]
    return tuple(raw.items()), tuple(accepted[:max(1, min(10 if memory else 4, limit))]), total


def stamp(value) -> str:
    """Canonical identity for synthetic values, independent of hash seed."""
    def encode(item):
        if is_dataclass(item):
            return [type(item).__name__, *(encode(getattr(item, f.name)) for f in fields(item))]
        if isinstance(item, (set, frozenset)):
            return sorted((encode(entry) for entry in item), key=dumps)
        if isinstance(item, tuple):
            return [encode(entry) for entry in item]
        return item

    return digest(dumps(encode(value)))


class Strength(IntEnum):
    INDEX_MATCH = 1
    BYTE_DIGEST = 2
    PINNED_BYTES = 3


@dataclass(frozen=True)
class Subject:
    file: File
    instance: str
    boundary: str
    authorization: Authorization
    inventory: str


@dataclass(frozen=True)
class Proof:
    subject: Subject
    strength: Strength
    buffer_live: bool = False


def proves(proof: Proof, subject: Subject, minimum: Strength) -> bool:
    return (proof.subject == subject and proof.strength >= minimum
            and (minimum != Strength.PINNED_BYTES or proof.buffer_live))


def renew(consumed: frozenset, protected: frozenset, delivery: frozenset) -> frozenset:
    return (consumed - protected) | delivery


def final_disposition(*, shared_current: bool, guarded: bool, attempt: int) -> str:
    if shared_current:
        return "returned"
    return "retry" if not guarded and attempt == 0 else "stale-snapshot"


def compose_generation(page: Generation | None, frequencies: Generation | None) -> str:
    if page is None:
        return "unavailable"
    return "current" if page == frequencies else "stale-snapshot"


@dataclass(frozen=True)
class SemanticStep:
    pin: str | None
    available: str | None
    query_failed: bool = False

    def mode(self) -> tuple[str, str]:
        if self.pin is None:
            return "lexical-fallback", "missing"
        if self.pin != self.available:
            return "lexical-fallback", "stale"
        if self.query_failed:
            return "lexical-fallback", "encoder-failed"
        return "hybrid", "current"


@dataclass(frozen=True)
class Hit:
    sha: str
    page: int
    path: str
    bibliography: tuple[str, ...]
    routes: tuple[str, ...]

    @property
    def handle(self) -> tuple[str, int, str]:
        return self.sha, self.page, self.path


@dataclass(frozen=True)
class Request:
    query: str = "needle"
    scope: Scope = Scope()
    intent: str = "discovery"
    mode: str | None = None
    optional: tuple[str, ...] = ()
    offset: int = 0
    limit: int = 4
    guard: str | None = None


@dataclass(frozen=True)
class Answer:
    error: str | None = None
    hits: tuple[Hit, ...] = ()
    guard: str | None = None
    coverage: str = "unknown"
    page_state: str = "omitted"
    effective_mode: str | None = None
    semantic_status: str | None = None
    records_state: str = "omitted"
    leads: tuple[str, ...] = ()
    population_stats: tuple = ()
    scores: tuple = ()
    total: int = 0
    pages_only: bool | None = None
    disclosure: str | None = None

    def compact(self) -> tuple:
        return (self.error, tuple(hit.handle for hit in self.hits), self.guard, self.coverage,
                self.leads, self.pages_only, self.disclosure)


MISSING_SEMANTIC = SemanticStep(None, None)
LOOKUP_NOTICE = "Pages only. Knowledge and reading memory were not searched."


def answer(world, auth, request, *, postings=(), scores=None, semantic=MISSING_SEMANTIC,
           record_dense_available=True, prepared=None, work=None):
    """Project finite page postings (query, sha, page, lane) and record scores."""
    if work is None:
        work = []
    lookup = request.intent == "lookup"
    memory = request.intent == "memory"
    notice = LOOKUP_NOTICE if lookup else None
    if (not authorized(world, auth) or (memory and not auth.partition.study)
            or (lookup and request.optional) or not request.query.strip()):
        return Answer(error="refused")
    if world.generation is None:
        return Answer(error="unavailable" if memory else None,
                      page_state="omitted" if memory else "unavailable",
                      pages_only=True if lookup else None, disclosure=notice)
    if memory and not world.cards_available:
        work.append("cards")
        return Answer(error="unavailable", records_state="unavailable")
    paths = select_locations(world, request.scope)
    coverage = "partial" if library(world).keys() != {doc.sha for doc in world.docs} else "indexed"
    hits = ()
    guard = mode = status = None
    page_state = "omitted"
    if not memory:
        work.append("pages")
        mode = request.mode or "lexical"
        if mode in {"hybrid", "semantic"}:
            mode, status = semantic.mode()
            if mode == "hybrid":
                mode = request.mode
        lanes = {"lexical", "dense"} if mode == "hybrid" else (
            {"dense"} if mode == "semantic" else {"lexical"}
        )
        identities = dict.fromkeys((sha, page) for q, sha, page, lane in postings
                                   if q == request.query and sha in paths and lane in lanes)
        hits = tuple(
            Hit(sha, page, paths[sha].path,
                tuple(sorted(s.id for s in world.sources if paths[sha].path in s.paths)),
                tuple(sorted(r.id for r in world.routes if r.members == (paths[sha],))))
            for sha, page in identities
        )
        physical_scope = tuple(sorted(f for aliases in library(world).values() for f in aliases
                                      if physical_member(world, request.scope, f)))
        guard = stamp((request.intent, request.query, request.scope, world.generation,
                       physical_scope, tuple(sorted(paths.items())), request.mode, mode, status,
                       semantic.pin if status else None, hits, coverage))
        if (request.offset or (lookup and request.guard)) and request.guard != guard:
            return Answer(error="stale-snapshot")
        hits = hits[request.offset:request.offset + request.limit]
        page_state = "degraded" if mode == "lexical-fallback" else (
            "completed" if hits else "completed-empty"
        )
    result = Answer(hits=hits, guard=guard, coverage=coverage, page_state=page_state,
                    effective_mode=mode, semantic_status=status, pages_only=True if lookup else None, disclosure=notice)
    if lookup:
        return result
    if request.offset:
        return replace(result, records_state="inapplicable")

    if auth.partition.study:
        work.append("cards")
    work.append("memory-ranking" if memory else "knowledge-ranking")
    rows = (prepared.realize(world, auth, memory) if prepared is not None
            else population(world, auth, memory=memory))
    dense_requested = request.mode != "lexical"
    raw, leads, total = rank(rows, returnable(world, request.scope, rows), scores or {},
                             hybrid=dense_requested and record_dense_available,
                             memory=memory, study=auth.partition.study, limit=request.limit)
    if leads and not memory:
        work.extend(request.optional)
    return replace(result, leads=leads, scores=raw, population_stats=statistics(rows), total=total,
                   records_state="unavailable" if auth.partition.study and not world.cards_available else
                   "degraded" if dense_requested and not record_dense_available else
                   "completed" if leads else "completed-empty")


def batch(world, auth, requests, *, semantic_steps, frequencies=None, shared_current=True, attempt=0,
          **fixtures):
    requests = tuple(requests)
    if any(request.intent != "lookup" for request in requests):
        if compose_generation(world.generation, frequencies) != "current":
            return "stale-snapshot", (), ()
    steps = tuple(semantic_steps)
    pin = steps[0].pin if steps else None
    pin_lost = False
    items = []
    for request, step in zip(requests, steps, strict=True):
        pin_lost = pin_lost or (pin is not None and step.available != pin)
        observed = SemanticStep(pin, None if pin_lost else step.available, step.query_failed)
        items.append(answer(world, auth, request, semantic=observed, **fixtures))
    fate = final_disposition(shared_current=shared_current,
                             guarded=any(request.guard for request in requests), attempt=attempt)
    if fate != "returned":
        return fate, (), ()
    shared = {}
    for index, result in enumerate(items, start=1):
        for hit in result.hits:
            shared.setdefault((hit.sha, hit.page), []).append(index)
    return None, tuple(items), tuple((key, tuple(indices)) for key, indices in sorted(shared.items())
                              if len(indices) > 1)


@dataclass(frozen=True)
class Section:
    inputs: str
    rows: tuple[Member, ...]
    seal: str


class Prepared:
    """A small test double for maintained membership with whole-lane fallback."""

    def __init__(self):
        self.sections: dict[tuple[Partition, str], Section] = {}
        self.rebuilt: list[str] = []

    @staticmethod
    def inputs(world, auth, lane):
        common = (auth.partition, world.locations, world.roots, world.docs, world.generation,
                  world.concepts, world.lexical_policy, world.dense_policy)
        if lane == "cards":
            return stamp((common, world.cards_available,
                          tuple(card for card in world.cards if card.private == auth.partition)))
        return stamp((common, world.notes, world.sources, world.routes, world.approvals,
                      world.evidence_policy))

    def stage(self, world, auth, lane):
        if not authorized(world, auth) or (lane == "cards" and not auth.partition.study):
            raise ValueError("refused")
        key = (auth.partition, lane)
        inputs_world = world if lane == "cards" else replace(world, cards=())
        rows = population(inputs_world, auth, memory=lane == "cards")
        inputs = self.inputs(world, auth, lane)
        return key, self.sections.get(key), Section(inputs, rows, stamp((inputs, rows)))

    def publish(self, staged, world, auth, *, complete=True):
        key, parent, section = staged
        if (complete and authorized(world, auth) and key[0] == auth.partition
                and self.sections.get(key) == parent and self.inputs(world, auth, key[1]) == section.inputs
                and section.seal == stamp((section.inputs, section.rows))):
            self.sections[key] = section
            return True
        return False

    def realize(self, world, auth, memory=False):
        if not authorized(world, auth) or (memory and not auth.partition.study):
            raise ValueError("refused")
        lanes = ["cards"] if memory else ["canonical"]
        if not memory and auth.partition.study:
            lanes.append("cards")
        rows = []
        for lane in lanes:
            section = self.sections.get((auth.partition, lane))
            if (section is None or section.inputs != self.inputs(world, auth, lane)
                    or section.seal != stamp((section.inputs, section.rows))):
                self.rebuilt.append(lane)
                staged = self.stage(world, auth, lane)
                self.publish(staged, world, auth)
                section = staged[2]
            rows.extend(section.rows)
        return ordered_members(rows)

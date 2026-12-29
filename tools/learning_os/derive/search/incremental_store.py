"""Bounded, authority-partitioned in-memory caches for incremental T1 retrieval.

All structures in this module live strictly in process memory and are NEVER
serialized to disk. Every cache entry is keyed by complete content/dependency
identities, stores deeply immutable representations (frozen dataclasses,
``MappingProxyType``, ``frozenset``, tuples, and read-only NumPy arrays with
``writeable=False``), is partitioned by authority domain (public canonical vs.
private root-bound cards), registers with
:mod:`learning_os.store.derived.cache_registry`, and is completely bypassed
whenever ``LOS_NO_CACHE=1`` is set.

Numerical parity: pre-stacked per-record dense matrices preserve the exact row
layout of ``np.stack(vectors)`` so ``matrix @ query_vector`` executes the
identical per-record BLAS arithmetic with 0.0 ULP drift.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from learning_os.store.derived.cache_registry import (
    register_cache_clear as _register_cache_clear,
)
from learning_os.store.materials.record_sections import (
    RecordDocument,
    RecordKind,
    RecordSection,
    content_digest_value,
)

_MAX_NOTE_TEMPLATES = 2048
_MAX_RECORD_LEXICAL = 8192
_MAX_SECTION_TOKENS = 16384
_MAX_POPULATION_SNAPSHOTS = 32
_MAX_RECORD_DOCUMENTS = 4096

_LOCK = threading.Lock()


@dataclass(frozen=True)
class CanonicalNoteTemplate:
    """Immutable parsed template fields for one canonical note (never mutated)."""

    shows: str
    headings: str
    body: str
    sections: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class RecordLexicalFeatures:
    """Immutable content-addressed lexical features for one record."""

    key: str
    title_tf: Mapping[str, int]
    shows_tf: Mapping[str, int]
    body_tf: Mapping[str, int]
    title_len: int
    shows_len: int
    body_len: int
    bigrams: frozenset[str]
    note_token_set: frozenset[str]


@dataclass(frozen=True)
class PreparedLexicalPopulation:
    """Immutable ordered lexical snapshot for one exact admitted population."""

    features: tuple[RecordLexicalFeatures, ...]
    field_lens: Mapping[str, tuple[int, ...]]
    avg_len: Mapping[str, float]
    note_df: Mapping[str, int]
    note_doc_count: int


_NOTE_TEMPLATE_CACHE: OrderedDict[tuple[str, str, str, str, str, str], CanonicalNoteTemplate] = OrderedDict()
_RECORD_LEXICAL_CACHE: OrderedDict[tuple[str, str], RecordLexicalFeatures] = OrderedDict()
_SECTION_TOKENS_CACHE: OrderedDict[tuple[str, str], Mapping[str, int]] = OrderedDict()
_POPULATION_CACHE: OrderedDict[tuple[object, ...], PreparedLexicalPopulation] = OrderedDict()
_RECORD_DOC_CACHE: OrderedDict[tuple[object, ...], RecordDocument] = OrderedDict()

_STATS: dict[str, int] = {
    "note_template_hits": 0,
    "note_template_misses": 0,
    "record_lexical_hits": 0,
    "record_lexical_misses": 0,
    "section_tokens_hits": 0,
    "section_tokens_misses": 0,
    "population_hits": 0,
    "population_misses": 0,
    "record_doc_hits": 0,
    "record_doc_misses": 0,
}


def clear_incremental_search_caches() -> None:
    """Clear every bounded in-memory T1 incremental search representation cache."""
    with _LOCK:
        _NOTE_TEMPLATE_CACHE.clear()
        _RECORD_LEXICAL_CACHE.clear()
        _SECTION_TOKENS_CACHE.clear()
        _POPULATION_CACHE.clear()
        _RECORD_DOC_CACHE.clear()


def cache_stats(*, reset: bool = False) -> dict[str, int]:
    """Return a snapshot of hit/miss counters for telemetry and tests."""
    with _LOCK:
        out = dict(_STATS)
        if reset:
            for k in _STATS:
                _STATS[k] = 0
        return out


_register_cache_clear("t1_incremental_search", clear_incremental_search_caches)


def _no_cache() -> bool:
    return os.environ.get("LOS_NO_CACHE") == "1"


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def authority_domain_for(core_root: str, *, origin: str) -> str:
    """Authority partition tag: public canonical vs root-bound private cards."""
    if origin == "private_card":
        return f"private:{core_root}"
    return f"public:{core_root}"


def get_or_build_note_template(
    *,
    core_root: str,
    note_id: str,
    title: str,
    note_body: str,
    concept_labels: str,
    summary_text: str,
    builder: Callable[[], CanonicalNoteTemplate],
) -> CanonicalNoteTemplate:
    """Return immutable note template fields keyed by exact content digests."""
    if _no_cache():
        return builder()
    key = (
        core_root,
        note_id,
        title,
        _sha256_str(note_body),
        concept_labels,
        _sha256_str(summary_text) if summary_text else "",
    )
    with _LOCK:
        cached = _NOTE_TEMPLATE_CACHE.get(key)
        if cached is not None:
            _NOTE_TEMPLATE_CACHE.move_to_end(key)
            _STATS["note_template_hits"] += 1
            return cached
        _STATS["note_template_misses"] += 1
    built = builder()
    with _LOCK:
        _NOTE_TEMPLATE_CACHE[key] = built
        _NOTE_TEMPLATE_CACHE.move_to_end(key)
        while len(_NOTE_TEMPLATE_CACHE) > _MAX_NOTE_TEMPLATES:
            _NOTE_TEMPLATE_CACHE.popitem(last=False)
    return built


def _record_lexical_content_key(
    title: str,
    concept_text: str,
    shows: str,
    headings: str,
    body: str,
) -> str:
    # In-memory key only. Frame each UTF-8 field so boundaries, embedded
    # nulls and arbitrary punctuation cannot collapse distinct projections.
    digest = hashlib.sha256()
    for value in (title, concept_text, shows, headings, body):
        raw = value.encode("utf-8")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def get_or_build_record_lexical(
    *,
    authority_domain: str,
    title: str,
    concept_text: str,
    shows: str,
    headings: str,
    body: str,
    tokenize_fn: Callable[[str], list[str]],
    bigrams_fn: Callable[[Sequence[str]], list[str]],
) -> RecordLexicalFeatures:
    """Return immutable per-record lexical features keyed by exact field content."""
    content_hash = _record_lexical_content_key(title, concept_text, shows, headings, body)
    no_cache = _no_cache()
    cache_key = (authority_domain, content_hash)
    if not no_cache:
        with _LOCK:
            cached = _RECORD_LEXICAL_CACHE.get(cache_key)
            if cached is not None:
                _RECORD_LEXICAL_CACHE.move_to_end(cache_key)
                _STATS["record_lexical_hits"] += 1
                return cached
            _STATS["record_lexical_misses"] += 1

    t_toks = tokenize_fn(title + " " + concept_text)
    s_toks = tokenize_fn(shows + " " + headings)
    b_toks = tokenize_fn(body)
    title_only_toks = tokenize_fn(title)
    feat = RecordLexicalFeatures(
        key=content_hash,
        title_tf=MappingProxyType(Counter(t_toks)),
        shows_tf=MappingProxyType(Counter(s_toks)),
        body_tf=MappingProxyType(Counter(b_toks)),
        title_len=len(t_toks),
        shows_len=len(s_toks),
        body_len=len(b_toks),
        bigrams=frozenset(bigrams_fn(t_toks))
        | frozenset(bigrams_fn(s_toks))
        | frozenset(bigrams_fn(b_toks)),
        note_token_set=frozenset(title_only_toks) | frozenset(b_toks),
    )
    if not no_cache:
        with _LOCK:
            _RECORD_LEXICAL_CACHE[cache_key] = feat
            _RECORD_LEXICAL_CACHE.move_to_end(cache_key)
            while len(_RECORD_LEXICAL_CACHE) > _MAX_RECORD_LEXICAL:
                _RECORD_LEXICAL_CACHE.popitem(last=False)
    return feat


def get_or_build_section_tokens(
    *,
    authority_domain: str,
    section_text: str,
    tokenize_fn: Callable[[str], list[str]],
) -> Mapping[str, int]:
    """Return immutable token frequency map for one section text."""
    if _no_cache():
        return MappingProxyType(Counter(tokenize_fn(section_text)))
    cache_key = (authority_domain, _sha256_str(section_text))
    with _LOCK:
        cached = _SECTION_TOKENS_CACHE.get(cache_key)
        if cached is not None:
            _SECTION_TOKENS_CACHE.move_to_end(cache_key)
            _STATS["section_tokens_hits"] += 1
            return cached
        _STATS["section_tokens_misses"] += 1
    built: Mapping[str, int] = MappingProxyType(Counter(tokenize_fn(section_text)))
    with _LOCK:
        _SECTION_TOKENS_CACHE[cache_key] = built
        _SECTION_TOKENS_CACHE.move_to_end(cache_key)
        while len(_SECTION_TOKENS_CACHE) > _MAX_SECTION_TOKENS:
            _SECTION_TOKENS_CACHE.popitem(last=False)
    return built


def get_or_build_lexical_population(
    *,
    core_root: str,
    study: bool,
    cards_only: bool,
    records_fields: Sequence[tuple[str, str, str, str, str, str, str]],
    canonical_count: int,
    tokenize_fn: Callable[[str], list[str]],
    bigrams_fn: Callable[[Sequence[str]], list[str]],
) -> PreparedLexicalPopulation:
    """Assemble or reuse a complete ordered lexical population snapshot.

    ``records_fields`` supplies ``(record_id, origin, title, concept_text,
    shows, headings, body)`` in exact population order. Unchanged records reuse
    cached :class:`RecordLexicalFeatures`; unchanged populations reuse the
    entire aggregated ``note_df`` and field-length statistics without re-summing.
    """
    no_cache = _no_cache()
    features_list: list[RecordLexicalFeatures] = []
    pop_signature: list[tuple[str, str, str]] = []
    for rec_id, origin, title, concept_text, shows, headings, body in records_fields:
        domain = authority_domain_for(core_root, origin=origin)
        feat = get_or_build_record_lexical(
            authority_domain=domain,
            title=title,
            concept_text=concept_text,
            shows=shows,
            headings=headings,
            body=body,
            tokenize_fn=tokenize_fn,
            bigrams_fn=bigrams_fn,
        )
        features_list.append(feat)
        pop_signature.append((rec_id, domain, feat.key))

    pop_key: tuple[object, ...] = (
        core_root,
        study,
        cards_only,
        canonical_count,
        tuple(pop_signature),
    )
    if not no_cache:
        with _LOCK:
            cached = _POPULATION_CACHE.get(pop_key)
            if cached is not None:
                _POPULATION_CACHE.move_to_end(pop_key)
                _STATS["population_hits"] += 1
                return cached
            _STATS["population_misses"] += 1

    title_lens = tuple(f.title_len for f in features_list)
    shows_lens = tuple(f.shows_len for f in features_list)
    body_lens = tuple(f.body_len for f in features_list)
    field_lens: Mapping[str, tuple[int, ...]] = MappingProxyType({
        "title": title_lens,
        "shows": shows_lens,
        "body": body_lens,
    })
    avg_len: Mapping[str, float] = MappingProxyType({
        "title": max(1.0, sum(title_lens) / max(1, len(title_lens))),
        "shows": max(1.0, sum(shows_lens) / max(1, len(shows_lens))),
        "body": max(1.0, sum(body_lens) / max(1, len(body_lens))),
    })
    # Exact match for `canonical or records` in CorpusDF note_token_sets.
    df_features = features_list[:canonical_count] if canonical_count > 0 else features_list
    note_df_counter: Counter[str] = Counter()
    for feat in df_features:
        note_df_counter.update(feat.note_token_set)
    snapshot = PreparedLexicalPopulation(
        features=tuple(features_list),
        field_lens=field_lens,
        avg_len=avg_len,
        note_df=MappingProxyType(note_df_counter),
        note_doc_count=len(df_features),
    )
    if not no_cache:
        with _LOCK:
            _POPULATION_CACHE[pop_key] = snapshot
            _POPULATION_CACHE.move_to_end(pop_key)
            while len(_POPULATION_CACHE) > _MAX_POPULATION_SNAPSHOTS:
                _POPULATION_CACHE.popitem(last=False)
    return snapshot


def get_or_build_record_document(
    *,
    authority_domain: str,
    record_kind: RecordKind,
    record_id: str,
    version: int | None,
    title: str,
    concepts: tuple[str, ...],
    sections: Sequence[tuple[str, str]],
    fields: tuple[str, ...],
    material: str | None,
    source_digest: str | None,
) -> RecordDocument:
    """Return an immutable ``RecordDocument`` keyed by exact content."""
    # Snapshot the complete projection once. The existing bounded LRU
    # already owns these immutable strings. Only its process-local lookup
    # uses tuple equality. Durable content and embedding digests stay intact.
    section_rows = tuple(sections)
    cache_key = (
        authority_domain, record_kind, record_id, version, title, concepts,
        section_rows, fields, material, source_digest,
    )
    no_cache = _no_cache()
    if not no_cache:
        with _LOCK:
            cached = _RECORD_DOC_CACHE.get(cache_key)
            if cached is not None:
                _RECORD_DOC_CACHE.move_to_end(cache_key)
                _STATS["record_doc_hits"] += 1
                return cached
            _STATS["record_doc_misses"] += 1

    rec_sections = tuple(
        RecordSection(section_id=f"s{index}", heading=heading, text=text)
        for index, (heading, text) in enumerate(section_rows)
    )
    digest = content_digest_value({
        "id": record_id,
        "title": title,
        "concepts": list(concepts),
        "sections": [[heading, text] for heading, text in section_rows],
    })
    doc = RecordDocument(
        record_kind=record_kind,
        record_id=record_id,
        version=version,
        content_digest=digest,
        sections=rec_sections,
        fields=fields,
        material=material,
        page=None,
        source_digest=source_digest,
        metadata=MappingProxyType({}),
    )
    if not no_cache:
        with _LOCK:
            _RECORD_DOC_CACHE[cache_key] = doc
            _RECORD_DOC_CACHE.move_to_end(cache_key)
            while len(_RECORD_DOC_CACHE) > _MAX_RECORD_DOCUMENTS:
                _RECORD_DOC_CACHE.popitem(last=False)
    return doc

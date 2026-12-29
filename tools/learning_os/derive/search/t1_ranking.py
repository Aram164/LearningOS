"""Owned T1 unified retrieval ranker (lexical BM25F + field-split dense S2).

One owned representation and query-time consumer over all eligible notes,
promoted summaries, approved dossiers and (in an authorized study session)
active private cards.  The lexical channel is independent corpus-DF BM25F with
bigram proximity; the dense channel embeds every record section through the
content-addressed persistent embedding path (never a lexical shortlist).  The
frozen V1+ fusion/abstention policy is unchanged from the validated prototype:

* Stage-1 candidates: top-6 lexical union top-6 semantic (at most 12);
* score = semantic z-score + alpha * log1p(lex) * cov_factor, alpha=1.2,
  with the lexical term admitted only for non-trivial IDF or bigram hits;
* abstention floor 4.8 study / 4.4 public; top-1 margin 0.8; at most 4 leads;
* if the dense encoder is unavailable, the calibrated lexical-only gate
  (score >= 4.0 and cov >= 0.4 public / 0.3 study or max IDF >= 6.5) applies.

Private card text stays in owner-only local storage: only the authorized
study response excerpts are returned, and persistent vectors live in the
owner-only partitioned private derived cache.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from learning_os.derive.material_synthesis import (
    approved_dossier_membership,
    resolve_dossier_pdf_obligations,
)
from learning_os.derive.retention import STOPWORDS, comparable_notes, note_beliefs, note_pieces
from learning_os.derive.search.incremental_store import (
    CanonicalNoteTemplate,
    PreparedLexicalPopulation,
    authority_domain_for,
    get_or_build_lexical_population,
    get_or_build_note_template,
    get_or_build_record_document,
    get_or_build_section_tokens,
)
from learning_os.domain.failures import TransactionFailure
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.topic_names import names as concept_names
from learning_os.store import digests
from learning_os.store.layout import PathBoundaryError, read_bytes_inside
from learning_os.store.materials.embedding_cache import (
    CanonicalInputProvenance,
    EmbeddingCachePermissionError,
    ProvenanceFile,
)
from learning_os.store.materials.record_sections import (
    RecordDocument,
    RecordSection,
    card_trigger_fields,
    content_digest_value,
    enhanced_card_sections,
    natural_field_value,
)

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from learning_os.store.material_observations import LiveMaterialObservations
    from learning_os.store.materials.search_index import IndexReader

_QUALIFIERS = frozenset({
    "not", "if", "only", "kein", "keine", "keinen", "keiner", "nicht", "nur",
    "ohne", "wenn",
})
_EXTRA_STOP = frozenset({
    "chapter", "section", "pages", "page", "pdf", "definition", "material",
    "concept", "note", "also", "using", "used", "use", "one", "two", "three",
    "make", "makes", "made", "still", "even", "many", "much", "every", "each",
    "without", "within", "across", "between", "versus", "vs", "why", "how",
    "what", "when", "where", "which", "does", "do", "can",
})
_STOP = (STOPWORDS | _EXTRA_STOP) - _QUALIFIERS
_TOKEN_RE = re.compile(r"[A-Za-zÄÖÜäöüß0-9]+(?:-[A-Za-zÄÖÜäöüß0-9]+)?")

_FLOOR_STUDY = 4.8
_FLOOR_PUBLIC = 4.4
# Memory exploration gate.  Median/MAD normalisation over cards alone lets a weak
# absolute match look strong, so a fused score also needs absolute semantic
# evidence or strong exact-term evidence.  MEMORY_EXPLORE_COS is the midpoint of
# the calibration gap (negatives <= 0.829, semantic positives >= 0.840).
# MEMORY_EXPLORE_ALT_COS was placed using inspected held-out queries, so held-out
# numbers for this gate are regression evidence, not fresh validation.
MEMORY_EXPLORE_FLOOR = 4.0
MEMORY_EXPLORE_COS = 0.835
MEMORY_EXPLORE_LEX_COV = 0.5
MEMORY_EXPLORE_LEX_IDF = 5.0
MEMORY_EXPLORE_ALT_FLOOR = 3.0
MEMORY_EXPLORE_ALT_COS = 0.8425
_ALPHA = 1.2
_MARGIN = 0.8
_LEX_FLOOR = 4.0
_LEX_MIN_COV_STUDY = 0.3
_LEX_MIN_COV_PUBLIC = 0.4
_LEX_MAX_IDF = 6.5
_STAGE1_TOP = 6


def tokenize(text: str) -> list[str]:
    """Punctuation-clean bilingual tokenizer preserving compounds and umlauts."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall((text or "").casefold()):
        parts = [raw]
        if "-" in raw:
            parts.extend(part for part in raw.split("-") if len(part) >= 2)
        for tok in parts:
            if len(tok) < 2 or tok in _STOP:
                continue
            out.append(tok)
            if not tok.isascii():
                folded = (
                    tok.replace("ä", "ae").replace("ö", "oe")
                    .replace("ü", "ue").replace("ß", "ss")
                )
                if folded != tok and folded not in _STOP:
                    out.append(folded)
    return out


def bigrams(tokens: Sequence[str]) -> list[str]:
    return [f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)]


class CorpusDF:
    """Exact corpus-wide document frequency from the live PDF FTS5 + notes."""

    def __init__(
        self,
        repo_root: Path,
        note_token_sets: Sequence[set[str]] = (),
        *,
        reader: IndexReader | None = None,
        precomputed_note_df: Mapping[str, int] | None = None,
        note_doc_count: int | None = None,
    ) -> None:
        from learning_os.store.materials.search_index import GenerationError, open_index

        self.con: sqlite3.Connection | None = None
        self._owned_reader: IndexReader | None = None
        self.n_pdf_pages = 0
        if reader is None:
            try:
                self._owned_reader = reader = open_index(repo_root)
            except GenerationError:
                pass
        if reader is not None:
            try:
                opened_stat = getattr(reader, "_opened_stat", None)
                if opened_stat is not None:
                    # POSIX open-fd pin semantics: an already-opened IndexReader
                    # stays pinned to its open SQLite fd + BEGIN transaction
                    # across atomic path replacement (os.replace by a concurrent
                    # publisher). Only an in-place mutation of the SAME pinned
                    # inode (same dev+ino with changed size/mtime/ctime)
                    # compromises the pinned generation and fails closed.
                    try:
                        st = os.stat(reader.db_path)
                    except OSError:
                        st = None
                    if st is not None:
                        opened_dev, opened_ino = opened_stat[0], opened_stat[1]
                        current_stat = (
                            st.st_dev,
                            st.st_ino,
                            st.st_size,
                            st.st_mtime_ns,
                            st.st_ctime_ns,
                        )
                        if (
                            st.st_dev == opened_dev
                            and st.st_ino == opened_ino
                            and current_stat != opened_stat
                        ):
                            raise GenerationError(
                                "index_changed",
                                "Material search index generation mutated in place during observation",
                            )
                self.con = reader.connect()
                if "pages_indexed" in reader.meta:
                    try:
                        meta_pages = int(reader.meta["pages_indexed"])
                    except (TypeError, ValueError) as exc:
                        raise GenerationError(
                            "index_corrupt",
                            "Index meta pages_indexed is not a valid integer",
                        ) from exc
                    docs_pages = sum(doc.pages_indexed for doc in reader.docs.values())
                    if meta_pages < 0 or meta_pages != docs_pages:
                        raise GenerationError(
                            "index_corrupt",
                            f"Index meta pages_indexed ({meta_pages}) disagrees with docs table ({docs_pages})",
                        )
                    self.n_pdf_pages = meta_pages
                else:
                    # Narrow unit-test mock fallback only when reader.meta omits
                    # pages_indexed and the opened generation stat is unchanged.
                    self.n_pdf_pages = int(
                        self.con.execute("SELECT COUNT(*) FROM material_fts").fetchone()[0]
                    )
            except GenerationError:
                self.close()
                raise
            except sqlite3.Error:
                borrowed = self._owned_reader is None
                self.close()
                if borrowed:
                    raise
        if precomputed_note_df is not None and note_doc_count is not None:
            self.n_notes = note_doc_count
            self.n_total = self.n_pdf_pages + self.n_notes
            self.note_df: Mapping[str, int] = precomputed_note_df
        else:
            self.n_notes = len(note_token_sets)
            self.n_total = self.n_pdf_pages + self.n_notes
            self.note_df = Counter(
                word for token_set in note_token_sets for word in token_set
            )
        self._cache: dict[str, int] = {}

    def df(self, term: str) -> int:
        cached = self._cache.get(term)
        if cached is not None:
            return cached
        clean = re.sub(r"[^a-z0-9äöüß]+", " ", term.casefold()).strip()
        pdf_df = 0
        if clean and self.con is not None:
            fts_query = '"' + clean.replace('"', "") + '"'
            try:
                row = self.con.execute(
                    "SELECT COUNT(*) FROM material_fts WHERE material_fts MATCH ?",
                    (fts_query,),
                ).fetchone()
                pdf_df = int(row[0]) if row else 0
            except sqlite3.OperationalError:
                pdf_df = 0
        value = pdf_df + self.note_df.get(term, 0)
        self._cache[term] = value
        return value

    def idf(self, term: str) -> float:
        df = self.df(term)
        return math.log(1.0 + (self.n_total - df + 0.5) / (df + 0.5))

    def close(self) -> None:
        if self._owned_reader is not None:
            self._owned_reader.close()
            self._owned_reader = None
        self.con = None


@dataclass
class UnifiedRecord:
    id: str
    origin: str
    title: str
    shows: str
    headings: str
    concepts: tuple[str, ...]
    concept_text: str
    body: str
    sections: list[tuple[str, str]] = field(default_factory=list)
    material: str = ""
    sha: str = ""
    start: int = 0
    end: int = 0
    total_pages: int = 0
    version: int | None = None
    label: str = ""
    record_kind: str = "note"
    fields: tuple[str, ...] = ()
    dossier_owner: str = ""
    dossier_sources: frozenset[str] = frozenset()
    dossier_digests: frozenset[str] = frozenset()
    dossier_paths: frozenset[str] = frozenset()
    provenance: CanonicalInputProvenance | None = None
    dense_best_sec: int = 0
    dense_best_cos: float = 0.0
    dense_z: float = 0.0


@dataclass(frozen=True)
class RankedRecord:
    id: str
    score: float
    origin: str
    display_origin: str
    title: str
    label: str
    section_title: str
    excerpt: str
    reasons: str
    sha: str
    start: int
    end: int
    total_pages: int
    lexical_score: float
    semantic_z: float
    semantic_cos: float
    handle: str
    version: int | None = None
    section_index: int = 0


@dataclass(frozen=True)
class CandidateScore:
    """Request-local per-record scores exposed for associative/complementary passes."""

    record: UnifiedRecord
    lexical_score: float
    semantic_z: float | None
    semantic_cos: float | None
    fused_score: float


@dataclass(frozen=True)
class RankedPool:
    """Shared single-pass ranking pool consumed by I-6 and I-5 without rerunning retrieval."""

    candidates: tuple[CandidateScore, ...]
    by_id: Mapping[str, CandidateScore]
    margin_suppressed: tuple[RankedRecord, ...] = ()


@dataclass(frozen=True)
class RankOutcome:
    leads: tuple[RankedRecord, ...]
    dense_used: bool
    top_score: float | None
    floor: float
    reasons: tuple[str, ...] = ()
    pool: RankedPool | None = None
    total_above_floor: int = 0
    #: Every eligible record was gated, so ``total_above_floor`` is a true total.
    exhaustive_candidates: bool = False


@dataclass
class LexRow:
    idx: int
    id: str
    score: float
    matched: tuple[str, ...]
    max_idf: float
    cov: float
    bg_hits: int
    best_sec_idx: int


class LexicalEngine:
    """Corpus-wide DF + field-weighted BM25F + bigram proximity."""

    def __init__(
        self,
        records: Sequence[UnifiedRecord],
        corpus_df: CorpusDF,
        bodies: Mapping[str, list[str]] | None = None,
        *,
        snapshot: PreparedLexicalPopulation | None = None,
        core_root: str | None = None,
    ) -> None:
        self.records = list(records)
        self.cdf = corpus_df
        self._core_root = core_root
        self._snapshot = snapshot
        self.sec_toks: dict[int, list[Mapping[str, int]]] = {}
        self.field_tf: list[dict[str, Mapping[str, int]]] = []
        self.field_bg: list[set[str] | frozenset[str]] = []
        self.field_lens: Mapping[str, Sequence[int]]
        self.avg_len: Mapping[str, float]
        if snapshot is not None:
            self.field_lens = snapshot.field_lens
            self.avg_len = snapshot.avg_len
        else:
            lens_mut: dict[str, list[int]] = {"title": [], "shows": [], "body": []}
            for rec in self.records:
                t_toks = tokenize(rec.title + " " + rec.concept_text)
                s_toks = tokenize(rec.shows + " " + rec.headings)
                b_toks = bodies[rec.id] if bodies is not None else tokenize(rec.body)
                self.field_tf.append({
                    "title": Counter(t_toks),
                    "shows": Counter(s_toks),
                    "body": Counter(b_toks),
                })
                lens_mut["title"].append(len(t_toks))
                lens_mut["shows"].append(len(s_toks))
                lens_mut["body"].append(len(b_toks))
                self.field_bg.append(
                    set(bigrams(t_toks)) | set(bigrams(s_toks)) | set(bigrams(b_toks))
                )
            self.field_lens = lens_mut
            self.avg_len = {
                name: max(1.0, sum(lens) / max(1, len(lens)))
                for name, lens in lens_mut.items()
            }

    def score_all(self, query: str) -> list[LexRow]:
        q_toks = tokenize(query)
        q_unique = sorted(set(q_toks))
        if not q_unique:
            return []
        q_idfs = {word: self.cdf.idf(word) for word in q_unique}
        total_q_idf = sum(q_idfs.values())
        q_bgs = set(bigrams(q_toks))
        weights = (("title", 3.0, 0.4), ("shows", 2.0, 0.5), ("body", 1.0, 0.65))
        k1 = 1.5
        out: list[LexRow] = []
        snapshot = self._snapshot
        title_lens = self.field_lens["title"]
        shows_lens = self.field_lens["shows"]
        body_lens = self.field_lens["body"]
        avg_title = self.avg_len["title"]
        avg_shows = self.avg_len["shows"]
        avg_body = self.avg_len["body"]
        for idx, rec in enumerate(self.records):
            matched: list[str] = []
            bm25f = 0.0
            if snapshot is not None:
                feat = snapshot.features[idx]
                t_tf = feat.title_tf
                s_tf = feat.shows_tf
                b_tf = feat.body_tf
                t_norm = max(0.25, 0.6 + 0.4 * (title_lens[idx] / avg_title))
                s_norm = max(0.25, 0.5 + 0.5 * (shows_lens[idx] / avg_shows))
                b_norm = max(0.25, 0.35 + 0.65 * (body_lens[idx] / avg_body))
                for word, idf in q_idfs.items():
                    pseudo_tf = 0.0
                    c_t = t_tf.get(word, 0)
                    if c_t:
                        pseudo_tf += 3.0 * (c_t / t_norm)
                    c_s = s_tf.get(word, 0)
                    if c_s:
                        pseudo_tf += 2.0 * (c_s / s_norm)
                    c_b = b_tf.get(word, 0)
                    if c_b:
                        pseudo_tf += 1.0 * (c_b / b_norm)
                    if pseudo_tf > 0:
                        matched.append(word)
                        bm25f += idf * (pseudo_tf * (k1 + 1.0)) / (pseudo_tf + k1)
                rec_bgs: set[str] | frozenset[str] = feat.bigrams
            else:
                tfs = self.field_tf[idx]
                for word, idf in q_idfs.items():
                    pseudo_tf = 0.0
                    for name, weight, b_val in weights:
                        count = tfs[name].get(word, 0)
                        if count:
                            norm = (
                                1.0 - b_val
                                + b_val * (self.field_lens[name][idx] / self.avg_len[name])
                            )
                            pseudo_tf += weight * (count / max(0.25, norm))
                    if pseudo_tf > 0:
                        matched.append(word)
                        bm25f += idf * (pseudo_tf * (k1 + 1.0)) / (pseudo_tf + k1)
                rec_bgs = self.field_bg[idx]
            if not matched:
                out.append(LexRow(idx, rec.id, 0.0, (), 0.0, 0.0, 0, 0))
                continue
            bg_hits = len(q_bgs & rec_bgs)
            if bg_hits:
                bm25f += 1.5 * bg_hits * (
                    sum(q_idfs[word] for word in matched) / len(matched)
                )
            cov = sum(q_idfs[word] for word in matched) / max(1e-9, total_q_idf)
            max_idf = max(q_idfs[word] for word in matched)
            best_sec = 0
            best_val = -1.0
            if idx not in self.sec_toks:
                if self._core_root is not None:
                    domain = authority_domain_for(self._core_root, origin=rec.origin)
                    self.sec_toks[idx] = [
                        get_or_build_section_tokens(
                            authority_domain=domain,
                            section_text=text,
                            tokenize_fn=tokenize,
                        )
                        for _h, text in rec.sections
                    ]
                else:
                    self.sec_toks[idx] = [Counter(tokenize(text)) for _h, text in rec.sections]
            for sec_idx, counts in enumerate(self.sec_toks[idx]):
                val = 0.0
                for word in matched:
                    cnt = counts.get(word, 0)
                    if cnt:
                        val += q_idfs[word] * (cnt if cnt < 3 else 3)
                if val > best_val:
                    best_val = val
                    best_sec = sec_idx
            out.append(LexRow(
                idx, rec.id, bm25f, tuple(matched), max_idf, cov, bg_hits, best_sec,
            ))
        return out


def promoted_summaries(
    repo: Repo, documents: Mapping[str, tuple[str, int]],
) -> list[dict[str, object]]:
    """Map every promoted summary under knowledge/summaries to its note id."""
    by_anchor: dict[tuple[str, int, int], str] = {}
    for note in repo.notes.values():
        binding = note.meta.get("material_analysis")
        if isinstance(binding, dict):
            sha = str(binding.get("recorded_source_digest", "")).removeprefix("sha256:")
            rng = binding.get("inspected_range")
            if (
                isinstance(rng, dict)
                and isinstance(rng.get("start"), int)
                and isinstance(rng.get("end"), int)
            ):
                by_anchor[(sha, int(rng["start"]), int(rng["end"]))] = note.id
    parent = repo.root / "knowledge" / "summaries"
    results: list[dict[str, object]] = []
    if parent.parent.is_symlink() or parent.is_symlink() or not parent.is_dir():
        return results
    for folder in sorted(parent.iterdir()):
        if folder.name not in documents or folder.is_symlink() or not folder.is_dir():
            continue
        for leaf in sorted(folder.glob("pages-*-*")):
            meta_path, prose_path = leaf / "meta.json", leaf / "summary.md"
            if leaf.is_symlink() or meta_path.is_symlink() or prose_path.is_symlink():
                continue
            if not (meta_path.is_file() and prose_path.is_file()):
                continue
            try:
                if max(meta_path.stat().st_size, prose_path.stat().st_size) > 65536:
                    continue
                meta_raw = meta_path.read_bytes()
                data = json.loads(meta_raw.decode("utf-8"))
                if not isinstance(data, dict) or data.get("sha256") != folder.name:
                    continue
                first, last = data["page_range"]
                if (type(first) is not int or type(last) is not int
                        or not 1 <= first <= last <= documents[folder.name][1]
                        or leaf.name != f"pages-{first}-{last}"):
                    continue
                prose_raw = prose_path.read_bytes()
                prose = prose_raw.decode("utf-8")
                text = re.sub(r"<!--.*?-->", "", prose, flags=re.S).strip()
            except (OSError, ValueError, KeyError, TypeError):
                continue
            results.append({
                "sha": folder.name,
                "file12": folder.name[:12],
                "book_stem": Path(documents[folder.name][0]).stem,
                "start": first,
                "end": last,
                "leaf": leaf.name,
                "note_id": by_anchor.get((folder.name, first, last)),
                "text": text,
                "meta_path": meta_path,
                "prose_path": prose_path,
                "meta_sha256": hashlib.sha256(meta_raw).hexdigest(),
                "prose_sha256": hashlib.sha256(prose_raw).hexdigest(),
            })
    return results


def _concept_labels(repo: Repo, concept_ids: Sequence[str]) -> str:
    labels: list[str] = []
    for cid in concept_ids:
        concept = repo.concepts.get(cid)
        if concept is None:
            continue
        named = concept_names(concept)
        first = named[0] if named else ""
        second = named[1] if len(named) > 1 else ""
        labels.append(" ".join(part for part in (first, second or "") if part))
    return " ".join(label for label in labels if label)


def _note_binding(note: object) -> tuple[str, int, int] | None:
    meta = getattr(note, "meta", {}) or {}
    binding = meta.get("material_analysis")
    if not isinstance(binding, dict):
        return None
    sha = str(binding.get("recorded_source_digest", "")).removeprefix("sha256:")
    rng = binding.get("inspected_range")
    if (
        re.fullmatch(r"[a-f0-9]{64}", sha) is not None
        and isinstance(rng, dict)
        and type(rng.get("start")) is int
        and type(rng.get("end")) is int
    ):
        return sha, int(rng["start"]), int(rng["end"])
    return None


def _provenance_file_for_repo(root: Path, path: Path) -> ProvenanceFile | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        sha = digests.file_sha256(root, path, lambda: (read_bytes_inside(root, path),))
        return ProvenanceFile(path=str(path.resolve()), sha256=sha)
    except (OSError, PathBoundaryError):
        return None


def _note_provenance(
    repo: Repo,
    note: object,
    c_ids: Sequence[str],
    summary: Mapping[str, object] | None,
) -> CanonicalInputProvenance | None:
    note_path = getattr(note, "path", None)
    if not isinstance(note_path, Path):
        return None
    note_pf = _provenance_file_for_repo(repo.root, note_path)
    if note_pf is None:
        return None
    files: list[ProvenanceFile] = [note_pf]
    if summary is not None:
        for path_key, sha_key in (("meta_path", "meta_sha256"), ("prose_path", "prose_sha256")):
            raw_path = summary.get(path_key)
            raw_sha = summary.get(sha_key)
            if isinstance(raw_path, Path) and isinstance(raw_sha, str):
                files.append(ProvenanceFile(path=str(raw_path.resolve()), sha256=raw_sha))
            else:
                return None
    concept_paths: dict[str, ProvenanceFile] = {}
    concept_origins = getattr(repo, "concept_origins", {})
    for cid in c_ids:
        origin = concept_origins.get(cid) if isinstance(concept_origins, Mapping) else None
        if not isinstance(origin, Path):
            return None
        resolved = str(origin.resolve())
        if resolved not in concept_paths:
            pf = _provenance_file_for_repo(repo.root, origin)
            if pf is None:
                return None
            concept_paths[resolved] = pf
    return CanonicalInputProvenance(
        core_root=str(repo.root.resolve()),
        record_kind="note",
        record_id=str(getattr(note, "id", "")),
        version=None,
        files=tuple(files),
        concept_files=tuple(concept_paths[k] for k in sorted(concept_paths)),
    )


def _dossier_provenance(
    repo: Repo,
    synthesis_id: str,
    required: Sequence[tuple[str, str, int]],
) -> CanonicalInputProvenance | None:
    del required  # PDF obligations are checked by resolve_dossier_pdf_obligations; dossier text derives solely from material-synthesis.yaml.
    origin_map = getattr(repo, "unit_material_synthesis_origins", {})
    dossier_path = origin_map.get(synthesis_id) if isinstance(origin_map, Mapping) else None
    if not isinstance(dossier_path, Path):
        return None
    dossier_pf = _provenance_file_for_repo(repo.root, dossier_path)
    if dossier_pf is None:
        return None
    return CanonicalInputProvenance(
        core_root=str(repo.root.resolve()),
        record_kind="note",
        record_id=f"dossier:{synthesis_id}",
        version=None,
        files=(dossier_pf,),
        concept_files=(),
    )


def build_canonical_records(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    *,
    unit: str | None = None,
    source: str | None = None,
    scoped: bool = False,
    observations: LiveMaterialObservations | None = None,
) -> list[UnifiedRecord]:
    comp = comparable_notes(repo)
    summaries = {
        str(item["note_id"]): item for item in promoted_summaries(repo, documents)
        if item.get("note_id")
    }
    resolved_root = str(repo.root.resolve())
    canonical: list[UnifiedRecord] = []
    for note in comp:
        if note.meta.get("superseded_by"):
            continue
        summary = summaries.get(note.id)
        binding = _note_binding(note)
        if binding is None and note.meta.get("material_analysis") is not None:
            continue
        if binding is not None and (
            binding[0] not in documents
            or not 1 <= binding[1] <= binding[2] <= documents[binding[0]][1]
        ):
            continue
        if scoped and binding is None and summary is None:
            # Scoped search names materials; untethered synthesis notes cannot
            # cite an in-scope page.
            continue
        title = str(note.meta.get("title") or note.id)
        c_ids = [
            c for c in (note.meta.get("concepts") or [])
            if isinstance(c, str) and c in repo.concepts
        ]
        c_labels = _concept_labels(repo, c_ids)
        sum_text = str(summary["text"]) if summary else ""
        raw_body = note.body or ""

        def _build_note_template(
            _note: Note = note,
            _title: str = title,
            _raw_body: str = raw_body,
            _c_labels: str = c_labels,
            _sum_text: str = sum_text,
        ) -> CanonicalNoteTemplate:
            n_shows, n_needs, _leaves_out = note_beliefs(_raw_body)
            pieces = note_pieces(_note)
            n_headings = " ".join(
                str(piece["heading"]) for piece in pieces if piece["heading"]
            )
            header_text = (
                f"{_title}. {n_shows} {n_needs} {_c_labels} {_sum_text[:600]}".strip()
            )
            secs: list[tuple[str, str]] = [(_title, header_text[:1200])]
            for piece in pieces:
                sec_text = f"{_title} > {piece['heading']}: {piece['text']}".strip()
                secs.append((str(piece["heading"] or _title), sec_text[:1200]))
            full_body = _raw_body + (" " + _sum_text if _sum_text else "")
            return CanonicalNoteTemplate(
                shows=n_shows,
                headings=n_headings,
                body=full_body,
                sections=tuple(secs),
            )

        tpl = get_or_build_note_template(
            core_root=resolved_root,
            note_id=note.id,
            title=title,
            note_body=raw_body,
            concept_labels=c_labels,
            summary_text=sum_text,
            builder=_build_note_template,
        )
        sha = binding[0] if binding else ""
        start = binding[1] if binding else 0
        end = binding[2] if binding else 0
        if not sha and summary is not None:
            summary_start, summary_end = summary.get("start"), summary.get("end")
            if (
                isinstance(summary_start, int)
                and isinstance(summary_end, int)
                and not isinstance(summary_start, bool)
                and not isinstance(summary_end, bool)
            ):
                sha = str(summary["sha"])
                start = summary_start
                end = summary_end
        total_pages = documents.get(sha, ("", 0))[1] if sha else 0
        canonical.append(UnifiedRecord(
            id=note.id,
            origin="promoted_summary_note" if summary else "canonical_note",
            title=title,
            shows=tpl.shows,
            headings=tpl.headings,
            concepts=tuple(c_ids),
            concept_text=c_labels,
            body=tpl.body,
            sections=list(tpl.sections),
            material=str(note.meta.get("material_analysis", {}).get("material", ""))
            if isinstance(note.meta.get("material_analysis"), dict) else "",
            sha=sha,
            start=start,
            end=end,
            total_pages=total_pages,
            label=note.id,
            record_kind="note",
            provenance=_note_provenance(repo, note, c_ids, summary),
        ))
    if scoped and not (unit or source):
        return canonical
    for synthesis_id, dossier in sorted(repo.unit_material_syntheses.items()):
        if dossier.get("status") != "approved":
            continue
        owner = dossier.get("unit_id")
        if not isinstance(owner, str) or (unit and owner != unit):
            continue
        try:
            membership = approved_dossier_membership(repo.root, dossier)
            required = resolve_dossier_pdf_obligations(repo.root, repo, dossier, membership, obs=observations)
        except (OSError, ValueError, KeyError, TransactionFailure):
            continue
        if not required or any(sha not in documents or page > documents[sha][1]
                               for _, sha, page in required):
            continue
        chunks: list[str] = []
        sources = {row["source_id"] for row in membership.assessments}
        for row in membership.assessments:
            parts = [
                str(row.get(key) or "")
                for key in ("best_for", "assumptions", "limitations", "contribution", "notation")
            ]
            for evidence in row.get("evidence") or []:
                if isinstance(evidence, dict) and evidence.get("note"):
                    parts.append(str(evidence["note"]))
            chunks.append(
                f"{row.get('route_id', '')}: "
                + " · ".join(part for part in parts if part)
            )
        if not chunks or (source and sources != {source}):
            continue
        body = "\n".join(chunks)
        title = f"Approved Dossier {synthesis_id}"
        canonical.append(UnifiedRecord(
            id=f"dossier:{synthesis_id}",
            origin="approved_dossier",
            title=title,
            shows=body[:300],
            headings=synthesis_id,
            concepts=(),
            concept_text="",
            body=body,
            sections=[
                (title, f"{title}: {chunk}"[:1200]) for chunk in chunks[:6]
            ] or [(title, title)],
            label=synthesis_id,
            dossier_owner=owner,
            dossier_sources=frozenset(sources),
            dossier_digests=frozenset(sha for _, sha, _ in required),
            dossier_paths=frozenset(path for path, _, _ in required),
            record_kind="note",
            provenance=_dossier_provenance(repo, synthesis_id, required),
        ))
    return canonical


def _stored_card_rows(repo: Repo) -> Sequence[Mapping[str, object]]:
    from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError

    store = ReadingStore(repo.root)
    try:
        with store.locked(create=False) as exists:
            return store.all_cards() if exists else []
    except (OSError, ReadingStoreError):
        return []


def _card_records(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    *,
    card_rows: Sequence[Mapping[str, object]] | None = None,
) -> list[UnifiedRecord]:
    rows = card_rows if card_rows is not None else _stored_card_rows(repo)
    records: list[UnifiedRecord] = []
    for row in rows:
        digest = str(row.get("recorded_source_digest") or "")
        if digest not in documents:
            continue
        span = row.get("inspected_range")
        if not isinstance(span, Mapping):
            continue
        start, end = span.get("start"), span.get("end")
        if type(start) is not int or type(end) is not int:
            continue
        total_pages = documents[digest][1]
        if not 1 <= start <= end <= total_pages:
            continue
        book_stem = Path(documents[digest][0]).stem
        raw_concepts = row.get("concepts")
        c_ids = tuple(
            c for c in (raw_concepts if isinstance(raw_concepts, list) else [])
            if isinstance(c, str) and c in repo.concepts
        )
        c_labels = " ".join(
            concept_names(repo.concepts[cid])[0]
            for cid in c_ids if cid in repo.concepts
        )
        pointers = row.get("pointers")
        pointer_text = " ".join(
            f"p.{p.get('page')} {p.get('kind')} {p.get('label')}"
            for p in (pointers if isinstance(pointers, list) else [])
            if isinstance(p, Mapping)
        )
        paraphrase = str(row.get("paraphrase") or "")
        title = f"{book_stem} pp.{start}-{end}"
        sections: list[tuple[str, str]] = [
            (title, f"{book_stem} ({c_labels}): {paraphrase}"[:1200])
        ]
        if pointer_text:
            sections.append((
                f"{title} pointers",
                f"{book_stem} ({c_labels}): {pointer_text}"[:1200],
            ))
        body = f"{paraphrase} {pointer_text}".strip()
        shows = paraphrase
        for extra in enhanced_card_sections(row):
            sections.append((extra.heading, extra.text[:1200]))
            rendered = natural_field_value(row.get(extra.heading))
            body += " " + rendered
        if row.get("when_useful"):
            shows = (shows + " " + natural_field_value(row["when_useful"]))[:900]
        fields = card_trigger_fields(row)
        version = row.get("version")
        version_int = version if isinstance(version, int) and not isinstance(version, bool) else None
        handle = str(row.get("card") or "")
        records.append(UnifiedRecord(
            id=handle,
            origin="private_card",
            title=title,
            shows=shows,
            headings=pointer_text,
            concepts=c_ids,
            concept_text=c_labels,
            body=body,
            sections=sections,
            material=str(row.get("material") or ""),
            sha=digest,
            start=start,
            end=end,
            total_pages=total_pages,
            version=version_int,
            label=f"{handle} v{version_int if version_int is not None else '?'}",
            record_kind="card",
            fields=fields,
        ))
    return records


def build_unified_records(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    *,
    study: bool = False,
    cards_only: bool = False,
    card_rows: Sequence[Mapping[str, object]] | None = None,
    unit: str | None = None,
    source: str | None = None,
    scoped: bool = False,
    observations: LiveMaterialObservations | None = None,
) -> tuple[list[UnifiedRecord], list[UnifiedRecord]]:
    canonical = (
        []
        if cards_only
        else build_canonical_records(
            repo, documents, unit=unit, source=source, scoped=scoped, observations=observations,
        )
    )
    private = _card_records(repo, documents, card_rows=card_rows) if study else []
    # A short card selector must never resolve to two different digests.
    counts = Counter(rec.id for rec in private)
    return canonical, [rec for rec in private if counts[rec.id] == 1]


def _record_documents(
    records: Sequence[UnifiedRecord], *, core_root: str | None = None,
) -> dict[str, RecordDocument]:
    docs: dict[str, RecordDocument] = {}
    root_tag = core_root or ""
    for rec in records:
        kind: Literal["card", "note"] = "card" if rec.record_kind == "card" else "note"
        source_digest = (
            rec.sha if re.fullmatch(r"[0-9a-f]{64}", rec.sha or "") else None
        )
        if core_root is not None:
            docs[rec.id] = get_or_build_record_document(
                authority_domain=authority_domain_for(root_tag, origin=rec.origin),
                record_kind=kind,
                record_id=rec.id,
                version=rec.version,
                title=rec.title,
                concepts=rec.concepts,
                sections=rec.sections,
                fields=rec.fields,
                material=rec.material or None,
                source_digest=source_digest,
            )
            continue
        sections = tuple(
            RecordSection(
                section_id=f"s{index}",
                heading=heading,
                text=text,
            )
            for index, (heading, text) in enumerate(rec.sections)
        )
        digest = content_digest_value({
            "id": rec.id,
            "title": rec.title,
            "concepts": list(rec.concepts),
            "sections": [[heading, text] for heading, text in rec.sections],
        })
        docs[rec.id] = RecordDocument(
            record_kind=kind,
            record_id=rec.id,
            version=rec.version,
            content_digest=digest,
            sections=sections,
            fields=rec.fields,
            material=rec.material or None,
            page=None,
            source_digest=source_digest,
        )
    return docs


type RecordVectors = NDArray[np.float32] | Sequence[NDArray[np.float32]]
type DenseVectors = tuple[Sequence[RecordVectors], NDArray[np.float32]]


def _slice_or_stack_record_vectors(
    matrix: NDArray[np.float32],
    indices: list[int],
) -> NDArray[np.float32]:
    """Return a zero-copy contiguous float32 view when indices form a slice, else stack.

    Preserves the exact row layout of ``np.stack([matrix[i] for i in indices])``
    so per-record ``rec_matrix @ query_vector`` executes with 0.0 ULP drift.
    """
    import numpy as np

    start = indices[0]
    if len(indices) == 1:
        view = np.asarray(matrix[start : start + 1], dtype=np.float32)
        if view.flags.c_contiguous:
            return view
    elif indices == list(range(start, start + len(indices))):
        view = np.asarray(matrix[start : start + len(indices)], dtype=np.float32)
        if view.flags.c_contiguous:
            return view
    return np.stack([np.asarray(matrix[i], dtype=np.float32) for i in indices])


def _dense_vectors(
    repo: Repo, records: Sequence[UnifiedRecord], query: str,
) -> DenseVectors | None:
    return _dense_batch(repo, records, (query,)).get(query)


def _dense_batch(
    repo: Repo, records: Sequence[UnifiedRecord], queries: tuple[str, ...],
) -> dict[str, DenseVectors]:
    """Prepare canonical and private vectors in separate partitions, merge in order."""
    import numpy as np

    from learning_os.store.materials.embedding_cache import (
        EmbeddingRequestError,
        default_identity,
    )
    from learning_os.store.materials.retrieval_state import (
        prepare_canonical_records,
        prepare_private_card_records,
    )
    from learning_os.store.materials.semantic_model import (
        ModelUnavailable,
        model_dir,
    )
    from learning_os.store.materials.semantic_runtime import (
        RuntimeUnavailable,
        embed_batch,
        query_embedder,
    )

    if not records:
        return {}
    try:
        encoder = query_embedder(model_dir())
        doc_identity = replace(default_identity(), max_tokens=320)
        resolved_root = str(repo.root.resolve())
        canonical_recs = [r for r in records if r.origin != "private_card"]
        private_recs = [r for r in records if r.origin == "private_card"]
        vectors_by_id: dict[str, NDArray[np.float32]] = {}
        if canonical_recs:
            canonical_docs = _record_documents(canonical_recs, core_root=resolved_root)
            canonical_provenances: dict[str, CanonicalInputProvenance] = {}
            for rec in canonical_recs:
                if rec.provenance is None:
                    raise EmbeddingCachePermissionError(
                        f"canonical record {rec.id!r} lacks verified input provenance"
                    )
                canonical_provenances[rec.id] = rec.provenance
            canonical_outcome = prepare_canonical_records(
                repo.root,
                encoder,
                records=canonical_docs,
                provenances=canonical_provenances,
                text_prefix="passage: ",
                identity=doc_identity,
            )
            if (
                canonical_outcome.vectors is None
                or len(canonical_outcome.vector_order) != len(canonical_outcome.vectors)
            ):
                return {}
            canon_mat = np.asarray(canonical_outcome.vectors, dtype=np.float32)
            canon_idx = {key: i for i, key in enumerate(canonical_outcome.vector_order)}
            for rec in canonical_recs:
                keys = canonical_outcome.vectors_by_record.get(rec.id, ())
                indices = [canon_idx[key] for key in keys if key in canon_idx]
                if not indices:
                    return {}
                vectors_by_id[rec.id] = _slice_or_stack_record_vectors(canon_mat, indices)
        if private_recs:
            private_docs = _record_documents(private_recs, core_root=resolved_root)
            private_outcome = prepare_private_card_records(
                repo.root,
                encoder,
                profile="t1-study",
                section_name="records_memory" if not canonical_recs else "records",
                records=private_docs,
                text_prefix="passage: ",
                identity=doc_identity,
            )
            if (
                private_outcome.vectors is None
                or len(private_outcome.vector_order) != len(private_outcome.vectors)
            ):
                return {}
            priv_mat = np.asarray(private_outcome.vectors, dtype=np.float32)
            priv_idx = {key: i for i, key in enumerate(private_outcome.vector_order)}
            for rec in private_recs:
                keys = private_outcome.vectors_by_record.get(rec.id, ())
                indices = [priv_idx[key] for key in keys if key in priv_idx]
                if not indices:
                    return {}
                vectors_by_id[rec.id] = _slice_or_stack_record_vectors(priv_mat, indices)
        per_record: list[NDArray[np.float32]] = []
        for rec in records:
            rec_matrix = vectors_by_id.get(rec.id)
            if rec_matrix is None or len(rec_matrix) == 0:
                return {}
            per_record.append(rec_matrix)
        identity = replace(default_identity(), max_tokens=128)
        unique = list(dict.fromkeys(queries))
        try:
            vectors_q = embed_batch(
                encoder, ["query: " + q for q in unique], field="query", identity=identity,
            )
        except (EmbeddingRequestError, RuntimeUnavailable, ValueError):
            if len(unique) == 1:
                return {}
            result: dict[str, DenseVectors] = {}
            for q in unique:
                try:
                    vector = embed_batch(encoder, ["query: " + q], field="query", identity=identity)
                    result[q] = per_record, vector[0]
                except (EmbeddingRequestError, RuntimeUnavailable, ValueError):
                    continue
            return result
        return {q: (per_record, vector.astype(np.float32, copy=False))
                for q, vector in zip(unique, vectors_q, strict=True)}
    except (
        OSError, ModelUnavailable, RuntimeUnavailable, ImportError,
        EmbeddingRequestError, ValueError, sqlite3.Error,
    ):
        return {}


def _zscore(values: NDArray[np.float32]) -> NDArray[np.float32]:
    import numpy as np

    median = float(np.median(values))
    mad = float(np.median(np.abs(values - median))) * 1.4826
    return (values - median) / max(1e-4, mad)


def _section_choice(lex: LexRow, rec: UnifiedRecord) -> int:
    if lex.score > 0 and 0 <= lex.best_sec_idx < len(rec.sections):
        return lex.best_sec_idx
    if 0 <= rec.dense_best_sec < len(rec.sections):
        return rec.dense_best_sec
    return 0


def _ranked_record(
    rec: UnifiedRecord,
    *,
    score: float,
    lex: LexRow,
    dense_used: bool,
    query_terms: set[str],
    documents: Mapping[str, tuple[str, int]],
) -> RankedRecord:
    sec_idx = _section_choice(lex, rec)
    heading, text = rec.sections[sec_idx] if rec.sections else (rec.title, rec.title)
    excerpt = " ".join(text.split())[:190]
    reasons: list[str] = []
    matched = sorted(query_terms & set(lex.matched))[:3]
    if matched:
        reasons.append("words " + ", ".join(matched))
    if dense_used:
        reasons.append(f"E5 {rec.dense_best_cos:.2f}")
    if not reasons:
        reasons.append("bounded evidence")
    if rec.origin == "private_card":
        display = "private card"
    elif rec.origin == "approved_dossier":
        display = "approved dossier"
    elif rec.origin == "promoted_summary_note":
        display = "promoted summary note"
    else:
        display = "saved note" if rec.sha else "canonical note"
    total_pages = rec.total_pages
    if rec.sha and not total_pages:
        total_pages = documents.get(rec.sha, ("", 0))[1]
    handle = (
        f"{rec.sha[:12]}:{rec.start}"
        if rec.sha and 1 <= rec.start <= rec.end
        else ""
    )
    return RankedRecord(
        id=rec.id,
        score=round(float(score), 4),
        origin=rec.origin,
        display_origin=display,
        title=rec.title,
        label=rec.label or rec.id,
        section_title=heading,
        excerpt=excerpt,
        reasons=" · ".join(reasons),
        sha=rec.sha,
        start=rec.start,
        end=rec.end,
        total_pages=total_pages,
        lexical_score=round(float(lex.score), 4),
        semantic_z=round(float(rec.dense_z), 4),
        semantic_cos=round(float(rec.dense_best_cos), 4),
        handle=handle,
        version=rec.version,
        section_index=sec_idx,
    )


def passes_memory_gate(*, fused: float, cos: float, cov: float, max_idf: float) -> bool:
    """Admit one card for dense memory exploration (see ``MEMORY_EXPLORE_*``)."""
    if fused >= MEMORY_EXPLORE_FLOOR and (
        cos >= MEMORY_EXPLORE_COS
        or (cov >= MEMORY_EXPLORE_LEX_COV and max_idf >= MEMORY_EXPLORE_LEX_IDF)
    ):
        return True
    return fused >= MEMORY_EXPLORE_ALT_FLOOR and cos >= MEMORY_EXPLORE_ALT_COS


@dataclass
class RankingBatch:
    """Single request owned by the handler. No mutable scores survive a query."""

    queries: tuple[str, ...]
    records: list[UnifiedRecord] = field(default_factory=list)
    returnable: list[bool] = field(default_factory=list)
    lexical: LexicalEngine | None = None
    corpus: CorpusDF | None = None
    dense: dict[str, DenseVectors] = field(default_factory=dict)
    key: tuple[object, ...] | None = None

    def close(self) -> None:
        if self.corpus is not None:
            self.corpus.close()
        self.lexical = None
        self.dense.clear()
        self.key = ("closed",)


def rank_records(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    query: str,
    *,
    study: bool = False,
    cards_only: bool = False,
    card_rows: Sequence[Mapping[str, object]] | None = None,
    library: Mapping[str, tuple[str, int]] | None = None,
    capture_pool: bool = False,
    unit: str | None = None,
    source: str | None = None,
    scoped: bool = False,
    scope_paths: set[str] | None = None,
    page_reader: IndexReader | None = None,
    observations: LiveMaterialObservations | None = None,
    hybrid: bool = True,
    limit: int = 4,
    batch: RankingBatch | None = None,
) -> RankOutcome:
    """Rank owner-defined records with independent lexical + dense channels.

    ``hybrid`` enables the dense channel (field-split S2).  When it is false
    or the encoder is unavailable, the calibrated lexical-only gate applies.
    ``card_rows`` supplies the caller's already-validated card snapshot, so
    ranking and projection see one state; without it an unreadable store
    contributes no cards.  ``capture_pool=True`` attaches a request-local
    ``RankedPool`` for associative/complementary passes without rerunning
    retrieval.

    ``cards_only=True`` gates every eligible card before ``limit`` slices the
    stable order, so a smaller limit is always a prefix of a larger one.

    ``documents`` bounds what may be returned.  A narrowed search also passes
    the whole indexed ``library``: records are then scored among all of it, so
    a scope filters results without changing their scores.  Normalising over
    the one or two records inside a scope would hide good matches.
    """
    default_floor = MEMORY_EXPLORE_FLOOR if cards_only else (_FLOOR_STUDY if study else _FLOOR_PUBLIC)
    if not query or not query.strip():
        return RankOutcome((), False, None, default_floor)
    from learning_os.store.materials.retrieval_contract import timed_phase

    if batch is not None:
        key = (id(repo), study, cards_only, unit, source, scoped, hybrid,
               tuple(documents.items()), tuple((library or {}).items()),
               None if scope_paths is None else frozenset(scope_paths), id(page_reader))
        if query not in batch.queries or batch.key not in (None, key):
            raise ValueError("ranking batch crossed a request boundary")
        batch.key = key
    if batch is not None and batch.lexical is not None:
        lexical = batch.lexical
        records = [replace(rec) for rec in batch.records]
        returnable = batch.returnable
    else:
        with timed_phase("record_construction/serialization"):
            population = library if library is not None else documents
            canonical, private = build_unified_records(
                repo, population, study=study, cards_only=cards_only, card_rows=card_rows,
                observations=observations,
            )
            records = list(private) if cards_only else [*canonical, *private]

        narrowed = documents.keys() != population.keys()

        def eligible(record: UnifiedRecord) -> bool:
            if not scoped and not narrowed:
                return True
            if record.origin != "approved_dossier":
                return record.sha in documents
            # A comparative dossier is one intellectual record. Never substitute
            # a per-source fragment into the corpus or expose a partial dossier.
            return (
                bool(unit or source) and (not unit or record.dossier_owner == unit)
                and (not source or record.dossier_sources == {source})
                and bool(record.dossier_digests)
                and record.dossier_digests.issubset(documents)
                and (scope_paths is None or record.dossier_paths <= scope_paths)
            )

        returnable = [eligible(rec) for rec in records]
        if not any(returnable):
            return RankOutcome((), False, None, default_floor, exhaustive_candidates=cards_only)
        with timed_phase("lexical_index_prep"):
            resolved_root = str(repo.root.resolve())
            lex_snapshot = get_or_build_lexical_population(
                core_root=resolved_root,
                study=study,
                cards_only=cards_only,
                records_fields=[
                    (
                        rec.id,
                        rec.origin,
                        rec.title,
                        rec.concept_text,
                        rec.shows,
                        rec.headings,
                        rec.body,
                    )
                    for rec in records
                ],
                canonical_count=len(canonical) if not cards_only else 0,
                tokenize_fn=tokenize,
                bigrams_fn=bigrams,
            )
            cdf = CorpusDF(
                repo.root,
                reader=page_reader,
                precomputed_note_df=lex_snapshot.note_df,
                note_doc_count=lex_snapshot.note_doc_count,
            )
            lexical = LexicalEngine(
                records,
                cdf,
                snapshot=lex_snapshot,
                core_root=resolved_root,
            )
        if batch is not None:
            batch.corpus = cdf
            batch.records = records
            batch.returnable = returnable
            batch.lexical = lexical
            if hybrid:
                batch.dense = _dense_batch(repo, records, batch.queries)
            records = [replace(rec) for rec in records]
    try:
        rows = lexical.score_all(query)
        padded_zero = not rows
        if padded_zero:
            rows = [
                LexRow(index, rec.id, 0.0, (), 0.0, 0.0, 0, 0)
                for index, rec in enumerate(records)
            ]
        dense_result = (
            batch.dense.get(query) if batch is not None else
            _dense_vectors(repo, records, query) if hybrid else None
        )
        floor = default_floor
        query_terms = set(tokenize(query))
        max_out = max(1, min(10 if cards_only else 4, limit))
        if dense_result is not None:
            import numpy as np

            per_record, query_vector = dense_result
            cosine_rows: list[float] = []
            for rec, vectors in zip(records, per_record, strict=True):
                matrix = vectors if isinstance(vectors, np.ndarray) else np.stack(vectors)
                sims = matrix @ query_vector
                best_idx = int(np.argmax(sims))
                rec.dense_best_sec = best_idx
                rec.dense_best_cos = float(sims[best_idx])
                cosine_rows.append(rec.dense_best_cos)
            z = _zscore(np.asarray(cosine_rows, dtype=np.float32))
            for index, rec in enumerate(records):
                rec.dense_z = float(z[index])
            by_id = {row.id: row for row in rows}
            all_fused: list[float] = []
            for row in rows:
                rec = records[row.idx]
                lex_term = (
                    math.log1p(row.score) * (0.5 + 0.5 * row.cov)
                    if (row.max_idf >= 4.0 or row.bg_hits > 0)
                    else 0.0
                )
                all_fused.append(rec.dense_z + _ALPHA * lex_term)

            def _make_pool(suppressed: tuple[RankedRecord, ...] = ()) -> RankedPool | None:
                if not capture_pool:
                    return None
                cands = tuple(
                    CandidateScore(
                        record=records[row.idx],
                        lexical_score=round(float(row.score), 4),
                        semantic_z=round(float(records[row.idx].dense_z), 4),
                        semantic_cos=round(float(records[row.idx].dense_best_cos), 4),
                        fused_score=round(float(all_fused[row.idx]), 4),
                    )
                    for row in rows if returnable[row.idx]
                )
                return RankedPool(
                    candidates=cands,
                    by_id={cand.record.id: cand for cand in cands},
                    margin_suppressed=suppressed,
                )

            if cards_only:
                scored = [
                    (all_fused[row.idx], row.idx, row) for row in rows
                    if returnable[row.idx]
                ]
            else:
                lexical_top = sorted(
                    [row for row in rows if row.score > 0 and returnable[row.idx]],
                    key=lambda row: -row.score,
                )[:_STAGE1_TOP]
                semantic_top = [
                    records[int(index)].id
                    for index in np.argsort(-z, kind="stable")
                    if returnable[int(index)]
                ][:_STAGE1_TOP]
                candidate_ids = dict.fromkeys(
                    [row.id for row in lexical_top] + semantic_top
                )
                scored = [
                    (all_fused[by_id[cid].idx], by_id[cid].idx, by_id[cid])
                    for cid in candidate_ids
                ]
            scored.sort(key=lambda item: (-item[0], records[item[1]].id))
            above_floor = [
                item for item in scored
                if (
                    passes_memory_gate(
                        fused=item[0], cos=records[item[1]].dense_best_cos,
                        cov=item[2].cov, max_idf=item[2].max_idf,
                    )
                    if cards_only
                    else item[0] >= floor
                )
            ]
            if not above_floor:
                return RankOutcome(
                    (), True, scored[0][0] if scored else None, floor,
                    pool=_make_pool(), total_above_floor=0,
                    exhaustive_candidates=cards_only,
                )
            top_score = above_floor[0][0]
            if cards_only:
                kept = above_floor[:max_out]
                suppressed_items: list[tuple[float, int, LexRow]] = []
            else:
                kept = [
                    item for item in above_floor
                    if item[0] >= top_score - _MARGIN
                ][:max_out]
                kept_ids = {records[idx].id for _sc, idx, _lr in kept}
                suppressed_items = [
                    item for item in above_floor
                    if records[item[1]].id not in kept_ids
                ]
            leads = tuple(
                _ranked_record(
                    records[idx], score=sc, lex=lex_row, dense_used=True,
                    query_terms=query_terms, documents=documents,
                )
                for sc, idx, lex_row in kept
            )
            suppressed_records = (
                tuple(
                    _ranked_record(
                        records[idx], score=sc, lex=lex_row, dense_used=True,
                        query_terms=query_terms, documents=documents,
                    )
                    for sc, idx, lex_row in suppressed_items
                )
                if capture_pool and suppressed_items
                else ()
            )
            reasons_tag = (
                ("lexical-bm25f-bigram", "dense-s2", "memory-explore-gate")
                if cards_only
                else ("lexical-bm25f-bigram", "dense-s2", "margin-gate")
            )
            return RankOutcome(
                leads, True, round(float(top_score), 4), floor,
                reasons_tag, pool=_make_pool(suppressed_records),
                total_above_floor=len(above_floor),
                exhaustive_candidates=cards_only,
            )
        # Calibrated lexical-only fallback (no dense model / hybrid disabled).
        min_cov = _LEX_MIN_COV_STUDY if study else _LEX_MIN_COV_PUBLIC

        def _make_lex_pool(suppressed: tuple[RankedRecord, ...] = ()) -> RankedPool | None:
            if not capture_pool:
                return None
            cands = tuple(
                CandidateScore(
                    record=records[row.idx],
                    lexical_score=round(float(row.score), 4),
                    semantic_z=None,
                    semantic_cos=None,
                    fused_score=round(float(row.score), 4),
                )
                for row in rows if returnable[row.idx]
            )
            return RankedPool(
                candidates=cands,
                by_id={cand.record.id: cand for cand in cands},
                margin_suppressed=suppressed,
            )

        if padded_zero:
            return RankOutcome(
                (), False, None, floor, ("lexical-only",),
                pool=_make_lex_pool(), total_above_floor=0,
                exhaustive_candidates=cards_only,
            )
        gated = [
            row for row in rows
            if row.score >= _LEX_FLOOR and (row.cov >= min_cov or row.max_idf >= _LEX_MAX_IDF)
            and returnable[row.idx]
        ]
        gated.sort(key=lambda row: (-row.score, records[row.idx].id))
        kept_lex = gated[:max_out]
        suppressed_lex = gated[max_out:] if (capture_pool and not cards_only) else []
        leads = tuple(
            _ranked_record(
                records[row.idx], score=row.score, lex=row,
                dense_used=False, query_terms=query_terms, documents=documents,
            )
            for row in kept_lex
        )
        suppressed_lex_records = (
            tuple(
                _ranked_record(
                    records[row.idx], score=row.score, lex=row,
                    dense_used=False, query_terms=query_terms, documents=documents,
                )
                for row in suppressed_lex
            )
            if suppressed_lex
            else ()
        )
        return RankOutcome(
            leads, False,
            round(float(gated[0].score), 4) if gated else None,
            floor, ("lexical-bm25f-bigram", "calibrated-lexical-gate"),
            pool=_make_lex_pool(suppressed_lex_records),
            total_above_floor=len(gated),
            exhaustive_candidates=cards_only,
        )
    finally:
        if batch is None:
            cdf.close()


__all__ = [
    "CandidateScore",
    "CorpusDF",
    "LexicalEngine",
    "LexRow",
    "MEMORY_EXPLORE_FLOOR",
    "RankOutcome",
    "RankingBatch",
    "RankedPool",
    "RankedRecord",
    "UnifiedRecord",
    "bigrams",
    "build_canonical_records",
    "build_unified_records",
    "passes_memory_gate",
    "promoted_summaries",
    "rank_records",
    "tokenize",
]

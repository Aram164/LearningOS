"""Read-only claim staleness, condition-aware stance safeguards, and two-edition helper (II-2D).

Strictly read-only advisories:
- Semantic similarity is explicitly NEVER mathematical equivalence.
- Inline private card claims remain unreviewed provenance only, never canonical authority.
- Any output derived from private claims emits validated identifiers and structured
  status metadata only — never raw private claim prose.
- Two-edition conflict detection uses II-3 authoritative work/edition equivalence only
  (never folder-collection siblings, title matching, or filename heuristics) and keeps
  ``study.save`` suspended with zero canonical writes.
"""

from __future__ import annotations

import collections
import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.derive.claim_epistemics import ClaimEvidenceError, reverify_anchor
from learning_os.derive.retention import (
    comparable_notes,
    diversify_passages,
    evidence_overlap_bonus,
    extract_note_anchors,
    note_pieces,
)
from learning_os.derive.search.t1_ranking import CorpusDF, bigrams, tokenize
from learning_os.domain.snapshot import Note, Repo
from learning_os.store.materials.reading_cards import ReadingStore
from learning_os.store.materials.record_sections import natural_field_value
from learning_os.store.materials.registry import (
    MaterialIdentity,
    build_material_identity_index,
    resolve_material_identity,
    same_work_distinct_edition,
)
from learning_os.store.private_journal import PrivateJournalError, parse_strict_json_object

# Validated bilingual condition hint groups (ported from repaired integrated.py.in A8).
CONDITION_HINTS: tuple[tuple[str, ...], ...] = (
    ("non-negative", "nonnegative", "nichtnegativ", "nicht-negativ", ">= 0", "w >= 0"),
    ("compact", "kompakt", "closed and bounded", "abgeschlossen und beschränkt"),
    ("linearly independent", "linear unabhängig", "full rank", "full column rank", "vollen rang", "invertible"),
    ("bivariate normal", "jointly normal", "jointly gaussian", "gemeinsam normal"),
    ("independent", "unabhängig", "unabhaengig"),
    ("convex", "konvex"),
    ("slater", "strictly feasible"),
    ("unbiased", "erwartungstreu"),
    ("finite variance", "endliche varianz", "l2", "l^2"),
    ("equal variance", "homoscedastic", "gleiche varianz", "pooled"),
    ("< 0.5", "< 1/2", "below 0.5", "below 1/2", "under 0.5", "under 1/2", "unter 0.5", "unter 1/2", "threshold"),
    ("proposer", "receiver", "antragsteller"),
    ("representative", "unbiased sample", "sampling bias"),
)

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def note_content_sha256(repo: Repo, note_id: str) -> str | None:
    """Live ``sha256:<hex>`` digest of a canonical note file, or None if missing."""
    note = repo.notes.get(note_id)
    if note is None or not note.path.is_file():
        return None
    try:
        raw = note.path.read_bytes()
    except OSError:
        return None
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _normalize_digest(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    bare = raw.strip().removeprefix("sha256:").lower()
    if not _HEX_SHA256_RE.fullmatch(bare):
        return None
    return f"sha256:{bare}"


def stamp_card_claim_digests(repo: Repo, card_req: Mapping[str, object]) -> dict[str, object]:
    """Return a shallow copy of ``card_req`` with live ``source_sha256`` stamped on inline claims.

    Stamps only claims lacking ``source_sha256`` whose ``note_id`` resolves to an
    existing canonical note. Keeps any caller-provided valid digest unchanged and
    never modifies canonical notes.
    """
    raw_claims = card_req.get("claims")
    if not isinstance(raw_claims, list) or not raw_claims:
        return dict(card_req)
    updated_claims: list[object] = []
    for item in raw_claims:
        if not isinstance(item, Mapping):
            updated_claims.append(item)
            continue
        claim_copy = dict(item)
        if claim_copy.get("source_sha256") is None:
            note_id = claim_copy.get("note_id")
            if isinstance(note_id, str) and note_id.strip():
                digest = note_content_sha256(repo, note_id.strip())
                if digest is not None:
                    claim_copy["source_sha256"] = digest
        updated_claims.append(claim_copy)
    out = dict(card_req)
    out["claims"] = updated_claims
    return out


def check_inline_card_claim_staleness(
    repo: Repo,
    card: Mapping[str, object],
) -> list[dict[str, object]]:
    """Verify inline reading-card claim provenance against live note bytes (prose-free)."""
    raw_claims = card.get("claims")
    if not isinstance(raw_claims, list) or not raw_claims:
        return []
    card_handle = str(card.get("card") or "")
    raw_ver = card.get("version")
    card_version = (
        int(raw_ver) if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else None
    )
    rows: list[dict[str, object]] = []
    for item in raw_claims:
        if not isinstance(item, Mapping):
            continue
        claim_id = str(item.get("claim_id") or "")
        note_id = str(item.get("note_id") or "")
        recorded = _normalize_digest(item.get("source_sha256"))
        live = note_content_sha256(repo, note_id) if note_id else None
        if live is None:
            status = "note-missing"
        elif recorded is None:
            status = "unstamped"
        elif recorded == live:
            status = "current"
        else:
            status = "stale"
        rows.append({
            "card": card_handle,
            "card_version": card_version,
            "claim_id": claim_id,
            "note_id": note_id,
            "status": status,
            "recorded_source_sha256": recorded,
            "live_source_sha256": live,
            "advisory": True,
            "authority": "unreviewed-card-provenance",
        })
    return rows


def check_separate_private_claim_staleness(
    repo: Repo,
    store: ReadingStore,
) -> list[dict[str, object]]:
    """Verify any separate private ``claims/<id>/v*.json`` files against live comparable notes.

    Strictly prose-free metadata only; never admits stale rows as current.
    """
    claims_dir = store.root / "claims"
    if not claims_dir.is_dir():
        return []
    comparable_ids = {note.id for note in comparable_notes(repo)}
    latest: dict[str, tuple[int, dict[str, object]]] = {}
    for path in sorted(claims_dir.glob("*/v*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            row = parse_strict_json_object(path.read_bytes(), source_label="private claim")
        except (OSError, PrivateJournalError):
            continue
        value = row.get("value")
        version = row.get("version")
        if not isinstance(value, Mapping) or not isinstance(version, int) or isinstance(version, bool):
            continue
        cid = str(value.get("claim_id") or "")
        if not cid:
            continue
        prev = latest.get(cid)
        if prev is None or version > prev[0]:
            latest[cid] = (version, dict(row))

    rows: list[dict[str, object]] = []
    for cid in sorted(latest):
        ver, row = latest[cid]
        value = row.get("value")
        assert isinstance(value, Mapping)
        note_id = str(value.get("note_id") or "")
        recorded = _normalize_digest(row.get("source"))
        live = (
            note_content_sha256(repo, note_id)
            if note_id and note_id in comparable_ids
            else None
        )
        if live is None:
            status = "note-missing"
        elif recorded is None:
            status = "unstamped"
        elif recorded == live:
            status = "current"
        else:
            status = "stale"
        rows.append({
            "record_kind": "private-claim",
            "claim_id": cid,
            "version": ver,
            "note_id": note_id,
            "status": status,
            "recorded_source_sha256": recorded,
            "live_source_sha256": live,
            "advisory": True,
            "authority": "unreviewed-private-claim",
        })
    return rows


def check_canonical_note_claim_staleness(repo: Repo, note: Note) -> list[dict[str, object]]:
    """Summarize live anchor staleness for separate canonical note claims (read-only)."""
    raw_claims = note.meta.get("claims")
    if not isinstance(raw_claims, list) or not raw_claims:
        return []
    out: list[dict[str, object]] = []
    for item in raw_claims:
        if not isinstance(item, Mapping):
            continue
        claim_id = str(item.get("id") or item.get("claim_id") or "")
        anchors = item.get("evidence_anchors")
        anchor_list = anchors if isinstance(anchors, list) else []
        stale_reasons: list[str] = []
        for anc in anchor_list:
            if not isinstance(anc, Mapping):
                continue
            try:
                reverify_anchor(repo, anc)
            except ClaimEvidenceError as exc:
                stale_reasons.append(exc.reason)
        out.append({
            "note_id": note.id,
            "claim_id": claim_id,
            "anchors_checked": len(anchor_list),
            "status": "stale" if stale_reasons else "current",
            "reasons": sorted(set(stale_reasons)),
            "advisory": True,
            "authority": "canonical-note-claim",
        })
    return out


def _as_str_list(raw: object) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def classify_structured_stance(query: str, claim: Mapping[str, object]) -> dict[str, object]:
    """Deterministic SciFact-inspired stance/distinction diff between query and structured claim."""
    q_low = (query or "").casefold()
    c_dir = str(claim.get("logical_direction") or "").casefold()
    c_concl = str(claim.get("conclusion") or "").casefold()
    assumptions = _as_str_list(claim.get("assumptions"))
    c_assump = " ".join(assumptions).casefold()
    eq_sketch = str(claim.get("equation_sketch") or "")

    flags: list[str] = []
    claim_negates = any(
        tok in c_concl for tok in ("does not", "not ", "need not", "cannot", "never")
    )
    query_negates = any(
        tok in q_low
        for tok in ("does not", "not ", "need not", "cannot", "never", "nicht", "kein")
    )
    if claim_negates and not query_negates:
        flags.append("polarity_contradiction_or_overclaim")

    if any(
        word in q_low
        for word in (
            "every", "always", "all ", "any ", "jede", "immer",
            "beliebigen", "whenever", "unabhängig",
        )
    ):
        if any(
            word in f"{c_assump} {c_dir}"
            for word in ("only", "must", "requires", "unless", "not ", "iff", "convention")
        ):
            flags.append("assumption_or_quantifier_violation")

    if "converse" in c_dir or "!=>" in eq_sketch or "not converse" in c_dir:
        if any(
            word in q_low
            for word in ("implies", "guarantees", "must", "is a ", "requires", "ist ", "garantiert")
        ):
            flags.append("converse_or_direction_warning")

    if "convention" in c_assump or "convention" in c_concl:
        flags.append("convention_mismatch_risk")

    if not flags:
        stance = "needs_verification"
    elif "convention_mismatch_risk" in flags:
        stance = "convention_conflict"
    elif (
        "converse_or_direction_warning" in flags
        and "polarity_contradiction_or_overclaim" in flags
    ):
        stance = "contradicts_direction_or_assumption"
    elif (
        "assumption_or_quantifier_violation" in flags
        or "polarity_contradiction_or_overclaim" in flags
    ):
        stance = "assumption_or_quantifier_conflict"
    else:
        stance = "distinction_flagged"

    return {
        "stance": stance,
        "flags": flags,
        "stored_direction": str(claim.get("logical_direction") or ""),
        "stored_assumptions": assumptions,
    }


def advisory_stance(
    query: str,
    claim: Mapping[str, object],
    *,
    similarity: float | None = None,
    private_source: bool = False,
) -> dict[str, object]:
    """Condition-aware advisory stance safeguard (0/4 true-statement false alarms).

    Suppresses blanket negation/universal false alarms when the query already
    explicitly states every governing precondition of the claim.  Never asserts
    mathematical equivalence or contradiction proof.  When ``private_source=True``,
    emits validated identifiers and structured status metadata only (no prose).
    """
    base = classify_structured_stance(query, claim)
    q_low = (query or "").casefold()
    assumptions = _as_str_list(claim.get("assumptions"))
    a_low = " ".join(assumptions).casefold()

    matched_conds = 0
    required_conds = 0
    for group in CONDITION_HINTS:
        if any(tok in a_low for tok in group):
            required_conds += 1
            if any(tok in q_low for tok in group):
                matched_conds += 1

    raw_flags = base["flags"]
    flags = [str(f) for f in raw_flags] if isinstance(raw_flags, list) else []
    if required_conds > 0 and matched_conds >= required_conds:
        flags = [
            f for f in flags
            if f not in ("polarity_contradiction_or_overclaim", "assumption_or_quantifier_violation")
        ]

    if not flags:
        stance = "preconditions_present_verify_details" if matched_conds > 0 else "needs_verification"
    elif "convention_mismatch_risk" in flags:
        stance = "convention_conflict"
    elif (
        "converse_or_direction_warning" in flags
        and "polarity_contradiction_or_overclaim" in flags
    ):
        stance = "contradicts_direction_or_assumption"
    elif (
        "assumption_or_quantifier_violation" in flags
        or "polarity_contradiction_or_overclaim" in flags
    ):
        stance = "assumption_or_quantifier_conflict"
    else:
        stance = "distinction_flagged"

    flag_conflict = stance not in ("preconditions_present_verify_details", "needs_verification")
    result: dict[str, object] = {
        "advisory": True,
        "requires_primary_verification": True,
        "semantic_similarity_is_not_mathematical_equivalence": True,
        "semantic_similarity": round(float(similarity), 4) if similarity is not None else None,
        "claim_id": str(claim.get("claim_id") or claim.get("id") or ""),
        "note_id": str(claim.get("note_id") or ""),
        "stance": stance,
        "flag_conflict": flag_conflict,
        "flags": flags,
        "matched_conditions": matched_conds,
        "required_conditions": required_conds,
        "review": "unreviewed" if private_source else "canonical-advisory",
    }
    if not private_source:
        result["stored_direction"] = str(claim.get("logical_direction") or "")
        result["stored_quantifiers"] = claim.get("quantifiers")
        result["conditions_to_verify"] = assumptions
    return result


def _format_claim_text(claim: Mapping[str, object]) -> str:
    objects = ", ".join(_as_str_list(claim.get("objects")))
    quant = natural_field_value(claim.get("quantifiers")) if claim.get("quantifiers") else ""
    qpart = f" Quantifiers: {quant}." if quant else ""
    assumptions = "; ".join(_as_str_list(claim.get("assumptions")))
    direction = str(claim.get("logical_direction") or "")
    conclusion = str(claim.get("conclusion") or "")
    equation = str(claim.get("equation_sketch") or "")
    return (
        f"Objects: {objects}.{qpart} Assumptions: {assumptions}. "
        f"Direction: {direction}. Conclusion: {conclusion}. Equation: {equation}"
    )


def match_and_advise_claim(
    query: str,
    claims: Sequence[Mapping[str, object]],
    *,
    hybrid: bool = True,
    private_source: bool = False,
) -> dict[str, object] | None:
    """Match a query against structured claims using pinned E5 + lexical overlap (NO mMARCO).

    Applies A8 abstention so unrelated queries return ``None`` instead of forcing
    a random top-1 claim.
    """
    if not query or not query.strip() or not claims:
        return None
    texts = [_format_claim_text(cl) for cl in claims]
    q_words = set(tokenize(query))
    if not q_words:
        return None

    sims: list[float] | None = None
    z_vals: list[float] | None = None
    if hybrid:
        try:
            from dataclasses import replace

            import numpy as np

            from learning_os.store.materials.embedding_cache import (
                EmbeddingRequestError,
                default_identity,
            )
            from learning_os.store.materials.semantic_model import ModelUnavailable, model_dir
            from learning_os.store.materials.semantic_runtime import (
                RuntimeUnavailable,
                embed_batch,
                query_embedder,
            )

            encoder = query_embedder(model_dir())
            passage_vecs = embed_batch(
                encoder,
                ["passage: " + txt for txt in texts],
                field="passage",
                identity=replace(default_identity(), max_tokens=256),
            )
            q_vec = embed_batch(
                encoder,
                ["query: " + query],
                field="query",
                identity=replace(default_identity(), max_tokens=160),
            )[0]
            raw_sims = (passage_vecs @ q_vec).astype(np.float32, copy=False)
            sims = [float(x) for x in raw_sims]
            if len(raw_sims) > 1:
                med = float(np.median(raw_sims))
                mad = float(np.median(np.abs(raw_sims - med))) * 1.4826
                z_arr = (raw_sims - med) / max(1e-4, mad)
                z_vals = [float(x) for x in z_arr]
            else:
                z_vals = [0.0]
        except (
            OSError, ImportError, ValueError,
            ModelUnavailable, RuntimeUnavailable, EmbeddingRequestError,
        ):
            sims = None
            z_vals = None

    best_idx = -1
    best_score = -1e9
    best_any_overlap = 0
    best_obj_overlap = 0
    for idx, (cl, txt) in enumerate(zip(claims, texts, strict=True)):
        obj_words = set(tokenize(" ".join(_as_str_list(cl.get("objects")))))
        all_words = set(tokenize(txt))
        ov_obj = len(q_words & obj_words)
        ov_all = len(q_words & all_words)
        if sims is not None and z_vals is not None:
            score = z_vals[idx] + 0.9 * ov_obj + 0.25 * ov_all
        else:
            score = 1.5 * ov_obj + 0.6 * ov_all
        if score > best_score:
            best_score = score
            best_idx = idx
            best_any_overlap = ov_all
            best_obj_overlap = ov_obj

    if best_idx < 0:
        return None
    if sims is not None and z_vals is not None:
        if sims[best_idx] < 0.80:
            return None
        if best_any_overlap == 0 and z_vals[best_idx] < 2.5:
            return None
        sim_val: float | None = sims[best_idx]
    else:
        if best_obj_overlap == 0 and best_any_overlap < 2:
            return None
        sim_val = None

    return advisory_stance(
        query,
        claims[best_idx],
        similarity=sim_val,
        private_source=private_source,
    )


def _note_material_sha_and_path(note: Note) -> tuple[str | None, str | None]:
    binding = note.meta.get("material_analysis")
    if not isinstance(binding, Mapping):
        return None, None
    raw_sha = binding.get("recorded_source_digest")
    sha = (
        raw_sha.strip().removeprefix("sha256:").lower()
        if isinstance(raw_sha, str) else None
    )
    if sha is not None and not _HEX_SHA256_RE.fullmatch(sha):
        sha = None
    mat = binding.get("material")
    rel = mat.strip() if isinstance(mat, str) and mat.strip() else None
    return sha, rel


def _note_concepts(note: Note) -> set[str]:
    raw = note.meta.get("concepts")
    if not isinstance(raw, list):
        return set()
    return {str(c) for c in raw if isinstance(c, str) and c.strip()}


def _note_structured_claims(note: Note) -> list[dict[str, object]]:
    raw = note.meta.get("claims")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        statement = str(item.get("statement") or item.get("conclusion") or "").strip()
        if not statement:
            continue
        out.append({
            "claim_id": str(item.get("id") or item.get("claim_id") or ""),
            "note_id": note.id,
            "objects": _as_str_list(item.get("objects")) or list(_note_concepts(note)),
            "assumptions": _as_str_list(item.get("assumptions")),
            "quantifiers": item.get("quantifiers"),
            "logical_direction": str(item.get("logical_direction") or ""),
            "conclusion": statement,
            "equation_sketch": str(item.get("equation_sketch") or ""),
        })
    return out


def _study_save_status(root: Path) -> str:
    delegation = Path(root) / "system/contracts/delegations/study-agent.yaml"
    if not delegation.is_file():
        return "missing"
    try:
        for line in delegation.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("status:"):
                return line.split(":", 1)[1].strip()
    except OSError:
        return "unreadable"
    return "unknown"


def detect_two_edition_conflicts(
    repo: Repo,
    *,
    note_ids: Sequence[str] | None = None,
    workspace_id: str | None = None,
    documents: Mapping[str, tuple[str, int]] | None = None,
) -> dict[str, object]:
    """Read-only two-edition drift/conflict helper using II-3 authoritative work identity.

    Pairs two notes ONLY when ``same_work_distinct_edition(id_a, id_b)`` holds
    (authoritative exact-file source, recorded manifest replacement chain, or
    matching ``doi``/``arxiv``/``pmcid`` across distinct PDF byte digests).
    Folder collections, matching titles, and filename stems fail closed.
    """
    notes = comparable_notes(repo)
    if note_ids is not None:
        wanted = set(note_ids)
        notes = [note for note in notes if note.id in wanted]
    if workspace_id is not None:
        notes = [
            note for note in notes
            if workspace_id in (note.meta.get("contexts") or [])
        ]

    # Build authoritative identity index once
    ident_by_sha: dict[str, MaterialIdentity] = build_material_identity_index(repo, documents)
    note_identities: list[tuple[Note, MaterialIdentity]] = []
    for note in sorted(notes, key=lambda n: n.id):
        sha, rel = _note_material_sha_and_path(note)
        if sha is None:
            continue
        ident = ident_by_sha.get(sha)
        if ident is None:
            ident = resolve_material_identity(
                repo, sha256=sha, material_path=rel, documents=documents,
            )
            ident_by_sha[sha] = ident
        note_identities.append((note, ident))

    edition_pairs: list[dict[str, object]] = []
    for i in range(len(note_identities)):
        note_a, ident_a = note_identities[i]
        for j in range(i + 1, len(note_identities)):
            note_b, ident_b = note_identities[j]
            if not same_work_distinct_edition(ident_a, ident_b):
                continue
            concepts_a = _note_concepts(note_a)
            concepts_b = _note_concepts(note_b)
            shared_concepts = sorted(concepts_a & concepts_b)
            only_a = sorted(concepts_a - concepts_b)
            only_b = sorted(concepts_b - concepts_a)
            claims_a = _note_structured_claims(note_a)
            claims_b = _note_structured_claims(note_b)
            stances: list[dict[str, object]] = []
            for cl_a in claims_a:
                q_text = str(cl_a["conclusion"])
                for cl_b in claims_b:
                    obj_a = set(tokenize(" ".join(_as_str_list(cl_a.get("objects")))))
                    obj_b = set(tokenize(" ".join(_as_str_list(cl_b.get("objects")))))
                    if obj_a and obj_b and not (obj_a & obj_b):
                        continue
                    st = advisory_stance(q_text, cl_b, private_source=False)
                    if st["flag_conflict"]:
                        stances.append({
                            "claim_a": cl_a["claim_id"],
                            "claim_b": cl_b["claim_id"],
                            "stance": st["stance"],
                            "flags": st["flags"],
                            "advisory": True,
                        })
            edition_pairs.append({
                "note_a": note_a.id,
                "note_b": note_b.id,
                "sha256_a": ident_a.sha256,
                "sha256_b": ident_b.sha256,
                "work_basis_a": ident_a.work_basis,
                "work_basis_b": ident_b.work_basis,
                "work_key": ident_a.work_key or ident_b.work_key,
                "shared_concepts": shared_concepts,
                "concepts_only_in_a": only_a,
                "concepts_only_in_b": only_b,
                "topic_drift": bool(only_a or only_b),
                "claim_tensions": stances,
                "has_advisory_conflict": bool(only_a or only_b or stances),
                "advisory": True,
                "semantic_similarity_is_not_mathematical_equivalence": True,
            })

    return {
        "advisory": True,
        "writes_performed": 0,
        "study_save_status": _study_save_status(repo.root),
        "notes_inspected": len(note_identities),
        "edition_pairs": edition_pairs,
        "conflicts_found": sum(1 for row in edition_pairs if row["has_advisory_conflict"]),
    }


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Pure-Python cosine helper for small unit tests without requiring NumPy."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def compare_note_passages(
    repo: Repo,
    query: str,
    *,
    exclude_note: str | None = None,
    limit: int = 5,
    hybrid: bool = True,
) -> list[dict[str, object]]:
    """Multi-channel diversified read-only note comparison (validated C1–C3 pipeline).

    Combines punctuation-clean corpus-DF BM25F + bigrams, exact digest-pinned
    ``(sha256, page)`` evidence overlap, optional pinned E5 semantic passage
    z-scores (no mMARCO download; graceful lexical fallback when unavailable),
    and ``diversify_passages(..., max_per_note=2, reserved_distinct=2)``.
    """
    comp = comparable_notes(repo)
    if not comp or not query or not query.strip():
        return []
    anchors_by_id = {note.id: extract_note_anchors(note) for note in comp}
    holdout_anchors = anchors_by_id.get(exclude_note, []) if exclude_note else []

    note_tok_sets = [
        set(tokenize(f"{note.meta.get('title') or ''} {note.body or ''}"))
        for note in comp
    ]
    cdf = CorpusDF(repo.root, note_tok_sets)
    try:
        all_pieces: list[dict[str, object]] = []
        for note in comp:
            if exclude_note and note.id == exclude_note:
                continue
            title = str(note.meta.get("title") or note.id)
            for p_idx, piece in enumerate(note_pieces(note)):
                t_toks = tokenize(f"{title} {piece['heading']}")
                b_toks = tokenize(piece["text"])
                all_pieces.append({
                    "id": note.id,
                    "title": title,
                    "piece_idx": p_idx,
                    "section": piece["heading"] or title,
                    "text": piece["text"],
                    "t_tf": collections.Counter(t_toks),
                    "b_tf": collections.Counter(b_toks),
                    "t_len": len(t_toks),
                    "b_len": len(b_toks),
                    "bigrams": set(bigrams(t_toks)) | set(bigrams(b_toks)),
                    "e5_text": f"passage: {title} > {piece['heading']}: {piece['text'][:900]}",
                })
        if not all_pieces:
            return []

        avg_t_len = max(1.0, sum(int(cast(int, p["t_len"])) for p in all_pieces) / len(all_pieces))
        avg_b_len = max(1.0, sum(int(cast(int, p["b_len"])) for p in all_pieces) / len(all_pieces))

        q_toks = tokenize(query)
        q_unique = sorted(set(q_toks))
        q_idfs = {word: cdf.idf(word) for word in q_unique}
        q_bgs = set(bigrams(q_toks))

        sem_z: list[float] | None = None
        if hybrid:
            try:
                from dataclasses import replace

                import numpy as np

                from learning_os.store.materials.embedding_cache import (
                    EmbeddingRequestError,
                    default_identity,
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

                encoder = query_embedder(model_dir())
                p_vecs = embed_batch(
                    encoder,
                    [str(p["e5_text"]) for p in all_pieces],
                    field="passage",
                    identity=replace(default_identity(), max_tokens=320),
                )
                q_vec = embed_batch(
                    encoder,
                    ["query: " + query],
                    field="query",
                    identity=replace(default_identity(), max_tokens=160),
                )[0]
                sims = (p_vecs @ q_vec).astype(np.float32, copy=False)
                med = float(np.median(sims))
                mad = float(np.median(np.abs(sims - med))) * 1.4826
                z_arr = (sims - med) / max(1e-4, mad)
                sem_z = [float(x) for x in z_arr]
            except (
                OSError, ImportError, ValueError,
                ModelUnavailable, RuntimeUnavailable, EmbeddingRequestError,
            ):
                sem_z = None

        scored_rows: list[dict[str, object]] = []
        for idx, p in enumerate(all_pieces):
            t_tf = cast("collections.Counter[str]", p["t_tf"])
            b_tf = cast("collections.Counter[str]", p["b_tf"])
            t_len = int(cast(int, p["t_len"]))
            b_len = int(cast(int, p["b_len"]))
            p_bgs = cast("set[str]", p["bigrams"])
            lex = 0.0
            matched: list[str] = []
            for word, idf in q_idfs.items():
                ptf = 0.0
                if t_tf[word]:
                    ptf += 2.5 * t_tf[word] / max(0.3, 1.0 - 0.4 + 0.4 * (t_len / avg_t_len))
                if b_tf[word]:
                    ptf += 1.0 * b_tf[word] / max(0.3, 1.0 - 0.65 + 0.65 * (b_len / avg_b_len))
                if ptf > 0.0:
                    matched.append(word)
                    lex += idf * (ptf * 2.5) / (ptf + 1.5)
            bg_hits = len(q_bgs & p_bgs)
            if bg_hits and matched:
                lex += 1.8 * bg_hits * (sum(q_idfs[w] for w in matched) / len(matched))
            ev = evidence_overlap_bonus(
                holdout_anchors, anchors_by_id.get(str(p["id"]), []),
            )
            if sem_z is not None:
                sz = sem_z[idx]
                score = math.log1p(max(0.0, lex)) + 0.35 * ev + 0.85 * max(0.0, sz)
            else:
                sz = 0.0
                score = lex + ev
            scored_rows.append({
                "id": str(p["id"]),
                "title": str(p["title"]),
                "piece_idx": int(cast(int, p["piece_idx"])),
                "section": str(p["section"]),
                "text": str(p["text"])[:600],
                "lexical_score": round(lex, 4),
                "evidence_bonus": round(ev, 4),
                "semantic_z": round(sz, 4) if sem_z is not None else None,
                "score": round(score, 4),
            })

        positive = [row for row in scored_rows if float(cast(float, row["score"])) > 0.0]
        if not positive:
            return []
        return diversify_passages(
            positive, limit=limit, max_per_note=2, reserved_distinct=2,
        )
    finally:
        cdf.close()


__all__ = [
    "CONDITION_HINTS",
    "advisory_stance",
    "check_canonical_note_claim_staleness",
    "check_inline_card_claim_staleness",
    "check_separate_private_claim_staleness",
    "classify_structured_stance",
    "compare_note_passages",
    "detect_two_edition_conflicts",
    "match_and_advise_claim",
    "note_content_sha256",
    "stamp_card_claim_digests",
]

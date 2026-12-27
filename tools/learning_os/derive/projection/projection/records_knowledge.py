"""Record projection for knowledge/: notes and concepts."""

from __future__ import annotations

from collections.abc import Mapping

import yaml

from learning_os.derive.claim_epistemics import claim_status
from learning_os.derive.projection.atlas import note_domain_bucket
from learning_os.derive.projection.common import first_para as _first_para
from learning_os.derive.projection.common import strip_headings as _strip_headings
from learning_os.domain import note_claims as claim_rules
from learning_os.domain.note_form import lead as _note_lead
from learning_os.domain.snapshot import Repo
from learning_os.store.derived.remembered import content_key, remembered
from learning_os.store.loading.yamlio import UniqueKeySafeLoader


def _inventory(repo: Repo) -> dict[str, str]:
    """``{canonical material relpath: sha256}`` from the materials inventory record."""
    path = repo.root / "records" / "materials-manifest.yaml"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeySafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    files = data.get("files") if isinstance(data, Mapping) else None
    if not isinstance(files, Mapping):
        return {}
    return {str(rel): str(entry["sha256"]) for rel, entry in files.items()
            if isinstance(entry, Mapping) and isinstance(entry.get("sha256"), str)}


def _freshness(inventory: Mapping[str, str], anchor: Mapping[str, object]) -> str:
    recorded = inventory.get(str(anchor.get("material_relpath")))
    if recorded is None:
        return "unavailable"
    return "current" if recorded == anchor.get("material_sha256") else "stale"


def _project_claims(repo: Repo, meta: Mapping[str, object],
                    inventory: Mapping[str, str]) -> list[dict]:
    """Compact claims with their dimensions (R2); a function of Core records only.

    Freshness comes from the materials inventory, never from a material read:
    live verification belongs to claim-check and claim review.
    """
    rows = []
    for claim in claim_rules.note_claims(meta):
        anchors = claim_rules.claim_anchors(claim)
        status = claim_status(meta, claim,
                              freshness=[_freshness(inventory, a) for a in anchors])
        if any(str(a.get("source_id")) not in repo.sources for a in anchors):
            status["source_identity"] = "unregistered"
        row = {
            "claim_id": claim.get("claim_id"),
            "claim_sha256": claim.get("claim_sha256"),
            "statement": claim.get("statement"),
            "evidence_digests": claim_rules.evidence_digests(claim),
            "evidence_anchors": [dict(a) for a in anchors],
            "origin": claim.get("origin"),
            "supersedes_claim": claim.get("supersedes_claim"),
            "assessment_count": len(claim_rules.assessments(claim)),
            "status": {**status, "freshness_basis": "inventory"},
        }
        if claim.get("conditions"):
            row["conditions"] = claim["conditions"]
        if claim.get("limitations"):
            row["limitations"] = claim["limitations"]
        rows.append(row)
    return rows


def _project_claim_refs(repo: Repo, meta: Mapping[str, object]) -> list[dict]:
    rows = []
    for ref in meta.get("claim_refs") or []:
        if not isinstance(ref, Mapping):
            continue
        cited_note = repo.notes.get(str(ref.get("note_id")))
        cited = None
        if cited_note is not None:
            cited = next((c for c in claim_rules.note_claims(cited_note.meta)
                          if c.get("claim_id") == ref.get("claim_id")), None)
        if cited is None:
            state = "missing"
        elif cited.get("claim_sha256") == ref.get("claim_sha256"):
            state = "current"
        else:
            state = "changed"
        rows.append({**{key: ref.get(key) for key in (
            "note_id", "source_note_revision", "claim_id", "claim_sha256", "relation")},
            "status": state})
    return rows


def project_notes(repo: Repo) -> list[dict]:
    notes_dir = repo.root / "knowledge" / "notes"
    # No inventory observation is used by a claim-free projection. Keep the
    # mutable status dimensions and cross-note references outside the cache.
    inventory = _inventory(repo) if any(n.meta.get("claims") for n in repo.notes.values()) else {}
    leads = remembered("note-leads", repo.root)
    records = []
    for note in sorted(repo.notes.values(), key=lambda n: n.id):
        rel = note.path.relative_to(repo.root)
        key = content_key(note.body)
        summary = leads.get(key)
        if not isinstance(summary, str):
            summary = (_note_lead(note.body) or _first_para(_strip_headings(note.body)))[:400]
            leads.put(key, summary)
        records.append({
            "id": note.id, "type": "note",
            "title": note.meta.get("title", ""),
            "path": str(rel),
            "domain": rel.parent.name if rel.parent.name != "notes" else "",
            # The atlas bucket (first folder under knowledge/notes/) is the
            # published placement (D5): one rule shared with the domain
            # catalog, so no interface re-derives it from the path. The
            # deeper-subject ``domain`` above keeps its own semantics.
            "domain_bucket": note_domain_bucket(note.path, notes_dir),
            "summary": summary,
            "role": note.meta.get("role", "synthesis"),
            "state": note.meta.get("state"),
            "authorship": note.meta.get("authorship"),
            "concepts": sorted(note.meta.get("concepts", []) or []),
            "sources": sorted(note.meta.get("sources", []) or []),
            "contexts": sorted(note.meta.get("contexts", []) or []),
            "attachments": list(note.meta.get("attachments", []) or []),
            "evidence": list(note.meta.get("evidence", []) or []),
            "supersedes": sorted(note.meta.get("supersedes", []) or []),
            "reviewed": note.meta.get("reviewed"),
            # The note-life axis: how the text got here and whether its meaning
            # has been checked. Both are schema fields (v3) and both are
            # authored today; omitting them meant the provenance of a
            # transcribed note stopped at the repository boundary.
            "transcription": note.meta.get("transcription"),
            "semantic_review": note.meta.get("semantic_review"),
            # A question Aram has recorded against a concept or an authored
            # relation (ADR-017). It rides the note it is stored on rather than
            # becoming a second store, and it is projected for the same reason
            # the two fields above are: an interface cannot show a question it
            # never receives, and a question nobody can find is not persisted.
            "atlas_question": note.meta.get("atlas_question"),
            # The provenance binding of a durable source-chapter analysis.
            # Projected for the same reason: retrieval and review interfaces
            # cannot show bindings they never receive.
            "material_analysis": note.meta.get("material_analysis"),
            # Canonical claims (R2): the statement, its pinned evidence and its
            # separate epistemic dimensions, so an interface can show evidence
            # first and bind a review to exactly what it showed.
            "claims": _project_claims(repo, note.meta, inventory),
            "claim_refs": _project_claim_refs(repo, note.meta),
        })
    return records


def project_concepts(repo: Repo) -> list[dict]:
    """One row per registered concept: identity first, then what it can say.

    Identity, label, aliases and lifecycle are required and always present, so a
    consumer can render a concept it knows nothing else about. The four
    descriptive fields are optional in the registry, so they are emitted only
    when the registry actually holds them — a projected ``description: ""`` or
    an empty ``domain_hints`` list would be a claim the registry never made, and
    a consumer cannot tell it from one it did.

    The registry stays the authority: descriptions are bounded at 300
    characters by its own schema, evidence rows are its own ``evidence_binding``
    shape, and this projection adds a normalization (sorted, de-duplicated hints)
    but no fact. No explanation text, no second knowledge graph.
    """
    records = []
    for cid in sorted(repo.concepts):
        c = repo.concepts[cid]
        row = {
            "id": cid, "type": "concept", "title": c.get("label", ""),
            "path": str(repo.concept_origins.get(cid, "").relative_to(repo.root))
            if repo.concept_origins.get(cid) else "knowledge/concepts.yaml",
            # Authored order: the first one is the name German books use.
            "aliases": list(c.get("aliases", []) or []),
            "deprecated": bool(c.get("deprecated", False)),
        }
        description = c.get("description")
        if isinstance(description, str) and description.strip():
            row["description"] = description.strip()
        hints = c.get("domain_hints")
        if isinstance(hints, list):
            normalized = sorted({hint.strip() for hint in hints
                                 if isinstance(hint, str) and hint.strip()})
            if normalized:
                row["domain_hints"] = normalized
        raw_topics = c.get("topics")
        if isinstance(raw_topics, list):
            seen_topics: set[str] = set()
            ordered_topics: list[str] = []
            for tid in raw_topics:
                if isinstance(tid, str):
                    cleaned = tid.strip()
                    if cleaned and cleaned not in seen_topics:
                        seen_topics.add(cleaned)
                        ordered_topics.append(cleaned)
            if ordered_topics:
                row["topics"] = ordered_topics
        evidence = c.get("description_evidence")
        if isinstance(evidence, list) and evidence:
            row["description_evidence"] = [dict(item) for item in evidence]
        replaced_by = c.get("replaced_by")
        if isinstance(replaced_by, str) and replaced_by:
            row["replaced_by"] = replaced_by
        records.append(row)
    return records

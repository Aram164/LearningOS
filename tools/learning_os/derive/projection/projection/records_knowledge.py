"""Record projection for knowledge/: notes and concepts."""

from __future__ import annotations

from learning_os.derive.projection.atlas import note_domain_bucket
from learning_os.derive.projection.common import first_para as _first_para
from learning_os.derive.projection.common import strip_headings as _strip_headings
from learning_os.domain.snapshot import Repo


def project_notes(repo: Repo) -> list[dict]:
    notes_dir = repo.root / "knowledge" / "notes"
    records = []
    for note in sorted(repo.notes.values(), key=lambda n: n.id):
        rel = note.path.relative_to(repo.root)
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
            "summary": _first_para(_strip_headings(note.body))[:400],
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
            "aliases": sorted(c.get("aliases", []) or []),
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
        evidence = c.get("description_evidence")
        if isinstance(evidence, list) and evidence:
            row["description_evidence"] = [dict(item) for item in evidence]
        replaced_by = c.get("replaced_by")
        if isinstance(replaced_by, str) and replaced_by:
            row["replaced_by"] = replaced_by
        records.append(row)
    return records

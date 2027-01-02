"""Explicit study-mode permission policies (default deny).

Three independently declared policies govern the sandboxed study boundary.
They are declared separately because they answer different questions, and no
entry in one list implies anything about another:

- ``STUDY_READ_COMMANDS`` / ``STUDY_COMMANDS``: what a sandboxed agent may
  ask the broker to execute at all.
- ``STUDY_PREFLIGHT_COMMANDS``: read-only ``--check`` diagnostics the broker
  forwards even though the corresponding canonical write is refused in
  study mode (e.g. ``unit-plan-revise --check`` is allowed while the
  ``unit.plan.revise`` write capability is not).
- ``STUDY_WRITE_CAPABILITIES``: the canonical writes a study envelope may
  perform. Deliberately excludes durable note writes/revisions, unit plan
  revisions, concept graph edits, review/program/delivery mutations.
- ``REVIEWED_SEALING_CAPABILITIES``: writes that additionally require a
  reviewed check record (``--guards-from``) before one-call sealing.
"""

from __future__ import annotations

from learning_os.store.contracts.gateway import KEEPER_CAPABILITY

STUDY_READ_COMMANDS: frozenset[str] = frozenset({
    "status",
    "capabilities",
    "bootstrap",
    "resume",
    "dossier",
    # Restricted forms only. The broker checks parsed selectors before dispatch.
    "research-context",
    "claim-check",
    "inspect",
    "search",
    "semantic",
    "note-read",
    "inbox-read",
    "inbox-list",
    "related",
    "program-list",
    "plan-template",
    "module-list",
    "unit-list",
    "study-sequence",
    "ability-context",
    "runtime-session",
    "plan-edit-context",
    "atlas-context",
    "operations",
    "projection-observe",
})

STUDY_COMMANDS: frozenset[str] = frozenset({
    "material-search",
    "material-span",
    "material-study-span",
    "material-card",
    "material-cards",
    "material-card-settle",
    "page-card",
    "remember",
})

# Read-only `--check` preflights permitted without granting write capabilities.
STUDY_PREFLIGHT_COMMANDS: dict[str, str] = {
    "source-intake": "source.intake.record",
    "unit-plan-revise": "unit.plan.revise",
}

STUDY_ALLOWED_COMMANDS: frozenset[str] = (
    STUDY_READ_COMMANDS
    | STUDY_COMMANDS
    | frozenset({"capability", *STUDY_PREFLIGHT_COMMANDS})
)

SESSION_COMMANDS: frozenset[str] = frozenset({
    "material-study-span",
    "material-card",
    "material-cards",
    "material-card-settle",
    "material-search",
})

STUDY_WRITE_CAPABILITIES: frozenset[str] = frozenset({
    "capture.create",
    "inbox.resolve",
    "stage.progress.update",
    "stage.attachment.add",
    "unit.note.append",
    "unit.source-selection.set",
    "detour.create",
    "detour.resolve",
    "note.evidence.add",
    "note.analysis.save_batch",
    "source.feedback.record",
    "source.intake.record",
    "atlas.question.save",
    "garden.seed.create",
})

# The Atlas Keeper profile (2B, CL-30; ADR-024): a confined `system-task`
# run started with `study_launch.py --profile keeper`. Its own policy, beside
# the study one and sharing no write: read and quote commands only (no private
# reading memory, ADR-021, so no `material-study-span`, cards or settle), plus
# `capability` for its one write. The broker stamps `system-task` itself.
KEEPER_READ_COMMANDS: frozenset[str] = frozenset({
    "capabilities",
    "inspect",
    "material-span",
    "material-search",
    "atlas-context",
    "status",
})

KEEPER_ALLOWED_COMMANDS: frozenset[str] = KEEPER_READ_COMMANDS | frozenset({"capability"})

KEEPER_WRITE_CAPABILITIES: frozenset[str] = frozenset({KEEPER_CAPABILITY})

# Confined research observer profile (R1-F01): started with
# `study_launch.py --profile research`. Permits read/material context queries
# plus `research-{capture,search,inspect,recover}` routed through
# `research_ingress`, while denying Core canonical writes and reading-memory
# card settlement.
RESEARCH_READ_COMMANDS: frozenset[str] = frozenset({
    "bootstrap",
    "capabilities",
    "inspect",
    "related",
    "semantic",
    "note-read",
    "material-search",
    "material-span",
    "study-sequence",
    "status",
})

RESEARCH_INGRESS_COMMANDS: frozenset[str] = frozenset({
    "research-capture",
    "research-search",
    "research-context",
    "research-inspect",
    "research-recover",
})

RESEARCH_ALLOWED_COMMANDS: frozenset[str] = (
    RESEARCH_READ_COMMANDS | RESEARCH_INGRESS_COMMANDS
)

RESEARCH_WRITE_CAPABILITIES: frozenset[str] = frozenset()

# Capabilities whose sealing replaces/revises existing records and therefore
# require a reviewed check record before a one-call submit. The set is
# declared with the admission policies (app/admission.py), which the
# gateway enforces; re-exported here for the study boundary.
from learning_os.app.admission import (  # noqa: E402
    REVIEWED_SEALING_CAPABILITIES,
    requires_reviewed_seal,
)

__all__ = [
    "KEEPER_ALLOWED_COMMANDS",
    "KEEPER_READ_COMMANDS",
    "KEEPER_WRITE_CAPABILITIES",
    "RESEARCH_ALLOWED_COMMANDS",
    "RESEARCH_INGRESS_COMMANDS",
    "RESEARCH_READ_COMMANDS",
    "RESEARCH_WRITE_CAPABILITIES",
    "REVIEWED_SEALING_CAPABILITIES",
    "requires_reviewed_seal",
    "SESSION_COMMANDS",
    "STUDY_ALLOWED_COMMANDS",
    "STUDY_COMMANDS",
    "STUDY_PREFLIGHT_COMMANDS",
    "STUDY_READ_COMMANDS",
    "STUDY_WRITE_CAPABILITIES",
]

"""Converted operation handlers (PLAN D4).

Handler modules register their operations when imported.  The package keeps a
single explicit operation-to-module map so the CLI can import only the module
that owns the requested operation instead of the whole handler surface on every
process.  ``load_all`` preserves the historical full registration side effect
for tools and tests that need the complete registry.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "HANDLER_MODULES",
    "OPERATION_MODULES",
    "ensure_registered",
    "load_all",
]

#: Module import order when the complete registry is requested.
HANDLER_MODULES: tuple[str, ...] = (
    "admin",
    "ai",
    "atlas",
    "capture",
    "claims",
    "goals",
    "learner",
    "learner_observations",
    "maps",
    "materials",
    "note_analysis",
    "notes",
    "passthrough",
    "plan",
    "platform",
    "practice",
    "reads",
    "remember",
    "research",
    "research_context",
    "resume",
    "routes",
    "session",
    "sources",
    "study",
    "synthesis",
)

#: Operation name -> owning handler module (exactly one registration site).
OPERATION_MODULES: dict[str, str] = {
    "ability.candidate.append": "atlas",
    "ability.context": "atlas",
    "ai-action.append-slices": "ai",
    "ai-action.delivery.apply": "ai",
    "ai-action.delivery.import": "ai",
    "ai-action.delivery.preview": "ai",
    "ai-action.delivery.validate": "ai",
    "ai-action.list": "ai",
    "ai-action.prepare": "ai",
    "ai-action.status": "ai",
    "atlas.context": "atlas",
    "atlas.question.save": "atlas",
    "backup.manifest": "platform",
    "backup.verify": "platform",
    "capabilities.read": "reads",
    "capture.create": "capture",
    "claim.check": "claims",
    "claim.review.record": "claims",
    "collection.create": "sources",
    "collection.entry.revise": "sources",
    "concept.create": "atlas",
    "concept.relations.change": "atlas",
    "concept.topics.revise": "atlas",
    "coordination.section.revise": "admin",
    "detour.create": "learner",
    "detour.resolve": "learner",
    "dossier.read": "resume",
    "garden.seed.create": "capture",
    "goal.decide": "goals",
    "health.report": "platform",
    "inbox.content": "capture",
    "inbox.list": "capture",
    "inbox.resolve": "capture",
    "inspect": "platform",
    "intelligence.scan": "reads",
    "learner.ability-observation.append": "learner_observations",
    "learner.observation.append": "learner_observations",
    "learner.observe": "learner_observations",
    "learner.remember": "remember",
    "learner.stage-result.append": "learner_observations",
    "legacy.archive.inspect": "platform",
    "legacy.archive.lock.publish": "platform",
    "legacy.archive.status": "platform",
    "lineage.restamp": "synthesis",
    "masters-planning.catalog.update": "platform",
    "masters-planning.comparison.publish": "platform",
    "masters-planning.dashboard": "platform",
    "material.card.read": "materials",
    "material.card.settle": "materials",
    "material.cards.read": "materials",
    "material.page.card": "materials",
    "material.search": "materials",
    "material.span": "materials",
    "material.study-span": "materials",
    "materials.manifest.sync": "materials",
    "module.attempt.record": "admin",
    "module.create": "plan",
    "module.list": "reads",
    "module.materials.compact": "routes",
    "module.plan.import": "plan",
    "module.sitting.update": "admin",
    "module.status.update": "admin",
    "note.analysis.prepare": "note_analysis",
    "note.analysis.save_batch": "note_analysis",
    "note.content": "notes",
    "note.create": "notes",
    "note.evidence.add": "notes",
    "note.revise": "notes",
    "note.search": "notes",
    "operations.read": "platform",
    "operator.bootstrap": "reads",
    "overview.private": "reads",
    "plan.edit-context": "materials",
    "plan.template": "maps",
    "practice.context": "practice",
    "practice.verification.record": "practice",
    "program.list": "reads",
    "program.semester.update": "admin",
    "projection.generate": "passthrough",
    "projection.observe": "platform",
    "related.read": "reads",
    "repository.validate": "passthrough",
    "research.capture": "research",
    "research.context": "research_context",
    "research.inspect": "research",
    "research.recover": "research",
    "research.search": "research",
    "resume.read": "resume",
    "review.apply": "capture",
    "review.prepare": "capture",
    "route.patch": "routes",
    "runtime.session": "reads",
    "semantic.query": "reads",
    "session.end": "session",
    "source.feedback.record": "learner",
    "source.intake.record": "sources",
    "source.record.revise": "sources",
    "source.topics.revise": "sources",
    "stage.attachment.add": "learner",
    "stage.progress.update": "learner",
    "status.read": "reads",
    "study.kept": "study",
    "study.save": "study",
    "study.sequence": "reads",
    "study.take-back": "study",
    "understood.set": "study",
    "unit.list": "reads",
    "unit.map.import": "maps",
    "unit.map.import.preview": "maps",
    "unit.material-synthesis.publish": "synthesis",
    "unit.note.append": "learner",
    "unit.plan.revise": "plan",
    "unit.source-selection.set": "learner",
    "workspace.complete": "admin",
    "workspace.next-action.update": "admin",
}


def ensure_registered(operation: str) -> bool:
    """Import the owning handler module for ``operation`` if it is mapped.

    Returns whether ``operation`` is registered afterwards.  Unknown names are
    left alone so callers keep the same missing-operation behavior as before.
    """
    from learning_os.app.registry import REGISTRY

    if operation in REGISTRY:
        return True
    module = OPERATION_MODULES.get(operation)
    if module is None:
        return False
    importlib.import_module(f"learning_os.app.handlers.{module}")
    return operation in REGISTRY


def load_all() -> None:
    """Import every handler module, restoring the full registration surface."""
    for module in HANDLER_MODULES:
        importlib.import_module(f"learning_os.app.handlers.{module}")


def __getattr__(name: str) -> Any:
    if name in HANDLER_MODULES:
        return importlib.import_module(f"learning_os.app.handlers.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

"""Learner-owned stage fields: the shared preservation policy (Phase 1.3).

Both plan-editing paths — study-map replacement
(``app/handlers/maps.py``) and plan import (``app/_plan_gate.py``) —
previously maintained their own field tuples and drifted: map
replacement preserved ``detour_id`` but not ``progress``, while the
plan gate watched ``runtime_review`` but not ``progress`` or
``detour_id``. This module is the single owner of that list.

Semantics per field (not every field behaves identically):

- ``status``: preserved unless an authorized lifecycle change moves it.
- ``completed``: valid completion evidence is preserved.
- ``working_note``: the existing learner-work reference is preserved.
- ``progress``: the recorded summary, next step and update date are
  preserved.
- ``attachments``: recorded evidence is preserved.
- ``source_feedback``: recorded feedback is preserved.
- ``detour_id``: valid detour membership is preserved.
- ``runtime_review``: watched as learner state by plan import (a change
  needs acknowledgment, never silent), but NOT carried forward by map
  replacement: a structural edit may renew it with reviewed_by/reviewed_on
  and the renewal must win over the previous attestation.

Resource-level ``independent_evidence`` placements keep their own
per-occurrence preservation in both callers; these tuples cover
stage-level fields only.
"""

from __future__ import annotations

#: Stage fields that record learner state rather than plan content.
#: A revision that touches them must say so explicitly. Plan import
#: watches all of these for changes and refusals.
LEARNER_STAGE_FIELDS: tuple[str, ...] = (
    "status",
    "completed",
    "working_note",
    "progress",
    "attachments",
    "source_feedback",
    "detour_id",
    "runtime_review",
)

#: The subset map replacement carries forward from the replaced map.
#: ``runtime_review`` is deliberately excluded: the existing renewal
#: policy lets a structural edit renew it, and preservation would
#: clobber that renewal with the previous attestation.
MAP_PRESERVED_STAGE_FIELDS: tuple[str, ...] = tuple(
    field for field in LEARNER_STAGE_FIELDS if field != "runtime_review"
)


def is_learner_stage_field(name: str) -> bool:
    """Whether ``name`` is a learner-owned stage field."""
    return name in LEARNER_STAGE_FIELDS

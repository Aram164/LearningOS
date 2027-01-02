# learner-derivations

## Purpose

Derive learner runtime, ability, route, semester and freshness context.

## Owned paths

- `tools/learning_os/derive/concept_graph.py`

- `tools/learning_os/derive/__init__.py`
- `tools/learning_os/derive/abilities.py`
- `tools/learning_os/derive/learning_runtime.py`
- `tools/learning_os/derive/routes.py`
- `tools/learning_os/derive/semesters.py`
- `tools/learning_os/derive/surroundings.py`
- `tools/learning_os/derive/retention.py`
- `tools/learning_os/derive/witnesses.py`
- `tools/learning_os/derive/health.py`
- `tools/learning_os/derive/garden.py`
- `tools/learning_os/derive/masters_catalog.py`
- `tools/learning_os/derive/material_synthesis.py`
- `tools/learning_os/derive/claim_epistemics.py`
- `tools/learning_os/derive/claims_advisory.py`
- `tools/learning_os/derive/ai_actions.py`

## Entry points

- `tools/learning_os/derive/learning_runtime.py::compile_requirement`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `ai-action-store`, `contracts`, `derived-store`, `domain`, `legacy-archive`, `loading`, `materials`, `private-memory`, `projection`, `search`, `semantics`, `transactions`, `validation`.

Used by: `ai-delivery`, `cli-adapter`, `masters-planning`, `operation-handlers`, `operation-pipeline`, `plan-gate`, `projection`, `search`, `semantics`, `validation`.
<!-- system-map:end -->

## Invariants

- Derived proposals must never declare mastery or move recorded progress. Pinning: `tests/test_learning_plan_contract.py`.
- Read-only claim advisories (`derive/claims_advisory.py`, `derive/retention.py::diversify_passages`, `store/materials/pdf_text.py::glyph_advisory`) keep semantic similarity separate from mathematical equivalence, emit prose-free status metadata for private claims (`material-card`/`material-cards --check-claims` in study mode; `claim-check --cards` for operators), preserve diversified note comparison, and keep `study.save` suspended. Pinning: `tests/test_claims_advisory.py`.

## Pinning tests

- `tests/test_learning_plan_contract.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`

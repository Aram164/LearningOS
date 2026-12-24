"""The stage state machine as pure domain rules (H8, P6-06).

Dicts in, dicts out: the handlers refuse invalid actions first, so these
tests only exercise valid actions against a counting fake clock.
"""

from __future__ import annotations

import datetime as dt

from learning_os.domain.curriculum.stages import (
    apply_stage_action,
    progress_entry,
    stage_concepts,
)

FIXED = dt.date(2026, 10, 1)


class FakeClock:
    """A ``today`` callable that counts its own reads."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> dt.date:
        self.calls += 1
        return FIXED


def _stage(stage_id: str, status: str, **extra) -> dict:
    return {"id": stage_id, "status": status, **extra}


def _map(*stages: dict) -> tuple[dict, dict]:
    data = {"stages": list(stages), "status": "pending"}
    unit_data: dict = {"status": "pending"}
    return data, unit_data


def test_activate_resets_other_active_and_paused_stages():
    first = _stage("s1", "active")
    second = _stage("s2", "paused")
    target = _stage("s3", "pending", completed="2026-01-01")
    data, unit_data = _map(first, second, target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "active", clock)

    assert first["status"] == "pending"
    assert second["status"] == "pending"
    assert target["status"] == "active"
    assert "completed" not in target
    assert data["current_stage"] == "s3"
    assert data["status"] == "active"
    assert unit_data["status"] == "active"
    assert clock.calls == 0


def test_revisit_behaves_like_active():
    other = _stage("s1", "paused")
    target = _stage("s2", "complete", completed="2026-01-01")
    data, unit_data = _map(other, target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "revisit", clock)

    assert other["status"] == "pending"
    assert target["status"] == "active"
    assert "completed" not in target
    assert data["current_stage"] == "s2"
    assert data["status"] == "active"
    assert unit_data["status"] == "active"
    assert clock.calls == 0


def test_pause_pauses_stage_map_and_unit():
    target = _stage("s1", "active")
    data, unit_data = _map(target, _stage("s2", "pending"))
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "paused", clock)

    assert target["status"] == "paused"
    assert data["current_stage"] == "s1"
    assert data["status"] == "paused"
    assert unit_data["status"] == "paused"
    assert clock.calls == 0


def test_complete_stamps_and_activates_next_pending():
    target = _stage("s1", "active")
    following = _stage("s2", "pending")
    data, unit_data = _map(target, following)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "complete", clock)

    assert target["status"] == "complete"
    assert target["completed"] == "2026-10-01"
    assert clock.calls == 1
    assert following["status"] == "active"
    assert data["current_stage"] == "s2"
    assert data["status"] == "active"
    assert unit_data["status"] == "active"


def test_complete_on_last_stage_shelves_map_and_unit():
    target = _stage("s1", "active")
    data, unit_data = _map(_stage("s0", "complete"), target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "complete", clock)

    assert target["status"] == "complete"
    assert target["completed"] == "2026-10-01"
    assert clock.calls == 1
    assert data["status"] == "ready-to-shelve"
    assert data["shelving"]["state"] == "draft"
    assert unit_data["status"] == "ready-to-shelve"


def test_skipped_advances_without_stamping_or_clock():
    target = _stage("s1", "active")
    following = _stage("s2", "pending")
    data, unit_data = _map(target, following)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "skipped", clock)

    assert target["status"] == "skipped"
    assert "completed" not in target
    assert clock.calls == 0
    assert following["status"] == "active"
    assert data["current_stage"] == "s2"
    assert data["status"] == "active"
    assert unit_data["status"] == "active"


def test_complete_last_keeps_earlier_pending_available():
    earlier = _stage("s1", "complete", completed="2026-09-01")
    middle = _stage("s2", "pending")
    target = _stage("s3", "active")
    data, unit_data = _map(earlier, middle, target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "complete", clock)

    assert target["status"] == "complete"
    assert middle["status"] == "active"
    assert data["current_stage"] == "s2"
    assert data["status"] == "active"
    assert unit_data["status"] == "active"


def test_complete_last_preserves_paused_work():
    paused = _stage("s1", "paused")
    done = _stage("s2", "complete", completed="2026-09-01")
    target = _stage("s3", "active")
    data, unit_data = _map(paused, done, target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "complete", clock)

    assert paused["status"] == "paused"
    assert data["current_stage"] == "s1"
    assert data["status"] == "paused"
    assert unit_data["status"] == "paused"


def test_complete_last_with_only_closed_remainder_shelves():
    first = _stage("s1", "complete", completed="2026-09-01")
    second = _stage("s2", "skipped")
    target = _stage("s3", "active")
    data, unit_data = _map(first, second, target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "complete", clock)

    assert data["status"] == "ready-to-shelve"
    assert unit_data["status"] == "ready-to-shelve"


def test_complete_middle_progresses_forward():
    first = _stage("s1", "pending")
    target = _stage("s2", "active")
    following = _stage("s3", "pending")
    data, unit_data = _map(first, target, following)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "complete", clock)

    assert first["status"] == "pending"
    assert following["status"] == "active"
    assert data["current_stage"] == "s3"


def test_skip_last_keeps_earlier_pending_available():
    first = _stage("s1", "complete", completed="2026-09-01")
    middle = _stage("s2", "pending")
    target = _stage("s3", "active")
    data, unit_data = _map(first, middle, target)
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "skipped", clock)

    assert target["status"] == "skipped"
    assert middle["status"] == "active"
    assert data["status"] == "active"
    assert data["current_stage"] == "s2"


def test_skip_clears_stale_completion():
    target = _stage("s1", "complete", completed="2026-09-01")
    data, unit_data = _map(target, _stage("s2", "pending"))
    clock = FakeClock()

    apply_stage_action(data, unit_data, target, "skipped", clock)

    assert target["status"] == "skipped"
    assert "completed" not in target
    assert clock.calls == 0


def test_progress_entry_strips_and_includes_next_when_given():
    clock = FakeClock()

    entry = progress_entry("  did the reading  ", "  write notes  ", clock)

    assert entry == {
        "updated": "2026-10-01",
        "summary": "did the reading",
        "next": "write notes",
    }
    assert clock.calls == 1


def test_progress_entry_omits_next_when_not_given():
    clock = FakeClock()

    entry = progress_entry("  did the reading  ", None, clock)

    assert entry == {"updated": "2026-10-01", "summary": "did the reading"}
    assert "next" not in entry
    assert clock.calls == 1


def test_a_step_shows_the_topics_of_its_lecture_point_by_stable_identity():
    def unit(*nodes: dict) -> dict:
        return {"knowledge_map": {"nodes": list(nodes)}}

    looked_at = {
        "id": "knowledge-sample-mean",
        "title": "IID samples, the sample mean",
        "concept_ids": ["concept-sampling-distribution"],
    }
    explicit = {
        "id": "stage-other",
        "knowledge_node_id": "knowledge-sample-mean",
        "title": "A renamed step",
        "concepts": ["concept-variance"],
    }
    conventional = {
        "id": "stage-sample-mean",
        "title": "A renamed step too",
        "concepts": ["concept-variance"],
    }
    # Explicit key and the existing stage-/knowledge- convention both beat
    # the step's legacy list, even when titles change independently.
    assert stage_concepts(explicit, unit(looked_at)) == ["concept-sampling-distribution"]
    assert stage_concepts(conventional, unit(looked_at)) == ["concept-sampling-distribution"]
    # Looked at and nothing fits: the step shows nothing either.
    assert stage_concepts(explicit, unit({**looked_at, "concept_ids": []})) == []
    assert stage_concepts(conventional, unit({**looked_at, "concept_ids": []})) == []
    # Nobody has looked yet: the step's own list remains the fallback.
    assert stage_concepts(explicit, unit({"id": looked_at["id"], "title": looked_at["title"]})) == [
        "concept-variance"
    ]
    assert stage_concepts(conventional, unit({"id": looked_at["id"], "title": looked_at["title"]})) == [
        "concept-variance"
    ]
    # Duplicate titles never choose arbitrarily; stable ids still do.
    duplicate = {**looked_at, "id": "knowledge-other", "concept_ids": ["concept-other"]}
    assert stage_concepts(explicit, unit(looked_at, duplicate)) == ["concept-sampling-distribution"]
    assert stage_concepts(conventional, unit(looked_at, duplicate)) == ["concept-sampling-distribution"]
    assert stage_concepts(
        {"title": "IID samples, the sample mean", "concepts": ["concept-variance"]},
        unit(looked_at, duplicate),
    ) == ["concept-variance"]
    # A title alone is not a stable association, and a broken explicit key
    # does not fall back to the convention or the title.
    assert stage_concepts({"title": looked_at["title"], "concepts": ["concept-variance"]}, unit(looked_at)) == [
        "concept-variance"
    ]
    broken = {**conventional, "knowledge_node_id": "knowledge-missing"}
    assert stage_concepts(broken, unit(looked_at)) == ["concept-variance"]
    assert stage_concepts(conventional, None) == ["concept-variance"]
    assert stage_concepts({"id": "stage-other", "title": "Other"}, unit(looked_at)) is None
